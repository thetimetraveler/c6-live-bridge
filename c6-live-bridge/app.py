#!/usr/bin/env python3
"""Ingress-only, fixed-route management panel proxy for a C6 gateway."""
from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from collections import deque, OrderedDict
import hashlib
import http.client
import json
import logging
import math
import os
from datetime import datetime, timezone
from pathlib import Path
import re
import select
import socket
import sys
import threading
import time
from urllib.parse import parse_qsl, urlencode, urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
from ccx_events import CcxEventPublisher, CcxFeed
from cca import CcaError, CcaService, MAX_BODY as MAX_CCA_BODY, MAX_NODE_IMAGE
from cca_mqtt import CcaMqtt
import n4_fallback
import ha_lights

LOG = logging.getLogger("c6-management")
MAX_RESPONSE = 1_048_576
MAX_FIRMWARE = 786_432
MAX_ZIGBEE_FIRMWARE = 0x180000
MAX_SIDECAR_FIRMWARE = 720_896
MIN_SIDECAR_FIRMWARE = 8192
# Show sensors: one programming read per collector slot, each zone at most every two minutes.
PROGRAM_SLOT_S, PROGRAM_REFRESH_S, PROGRAM_STALE_S, PROGRAM_TIMEOUT_S = 30, 120, 600, 20
SNAPSHOT_STALE_S = 120
# Safety and dashboard comparisons require current gateway snapshots, even
# though longer-lived snapshots can still be useful to the show sensors.
MONITORING_FRESH_S = 5
LEVEL_FULL_ON = 0xFEFF
DAY_MS = 86_400_000
DEFAULT_TIME_ZONE = "America/Los_Angeles"
SHOW_TIME_ZONES = ("UTC", "America/Los_Angeles", "America/Denver", "America/Phoenix",
                   "America/Chicago", "America/New_York", "America/Anchorage", "Pacific/Honolulu")
# Older/newly installed gateways report the compiled POSIX rule until a zone is saved.
POSIX_SHOW_ZONES = {"UTC0": "UTC", "PST8PDT,M3.2.0,M11.1.0": "America/Los_Angeles",
                    "MST7MDT,M3.2.0,M11.1.0": "America/Denver", "MST7": "America/Phoenix",
                    "CST6CDT,M3.2.0,M11.1.0": "America/Chicago",
                    "EST5EDT,M3.2.0,M11.1.0": "America/New_York",
                    "AKST9AKDT,M3.2.0,M11.1.0": "America/Anchorage", "HST10": "Pacific/Honolulu"}

def show_timezone(value):
    if value in SHOW_TIME_ZONES:
        return value
    return POSIX_SHOW_ZONES.get(value) if isinstance(value, str) else None
SAFE_INT = re.compile(r"(?:0|[1-9][0-9]{0,9})\Z")
ROUTES = {"status": ("GET", "/api/status"), "devices": ("GET", "/api/devices"),
          "events": ("GET", "/api/events"), "program": ("GET", "/api/program"),
          "config": ("GET", "/api/config"), "config_put": ("PUT", "/api/config"),
          "timezone": ("GET", "/api/timezone"), "timezone_put": ("PUT", "/api/timezone"),
          "ketra": ("GET", "/api/ketra"), "ketra_put": ("PUT", "/api/ketra"),
          "ccx_status": ("GET", "/api/ccx/status"), "ccx_clock": ("GET", "/api/ccx/clock"),
          "ccx_rules": ("GET", "/api/ccx/rules"), "ccx_rules_put": ("PUT", "/api/ccx/rules"),
          "native": ("GET", "/api/ketra/native"),
          "update": ("POST", "/api/endpoint/update"),
          "zigbee_update": ("POST", "/api/zigbee/update"), "zigbee_enroll": ("POST", "/api/zigbee/enroll"),
          "sidecar_status": ("GET", "/api/sidecar/status"), "sidecar_update": ("POST", "/api/sidecar/update"),
          "maintenance": ("POST", "/api/maintenance"),
          "power_put": ("PUT", "/api/endpoint/power"),
          "safety_clear": ("POST", "/api/endpoint/safety/clear"),
          "zones_disabled_put": ("PUT", "/api/zones/disabled")}
# Operator safety actions reach the gateway even while monitoring is backing off.
SAFETY_ROUTES = ("maintenance", "power_put", "safety_clear")
SAFETY_CLEAR_CONFIRM = "clear-r1-latch"


INTEGRATION = re.compile(r"[a-z0-9_]{1,64}\Z")
DEFAULT_INTEGRATIONS = ["lutron_caseta", "lutron"]
# Rendered by Home Assistant with the integration list as a variable; never contains request data.
HA_TEMPLATE = """{%- set ns = namespace(lights=[]) -%}
{%- for integration in integrations -%}
{%- for eid in integration_entities(integration) if eid.startswith('light.') -%}
{%- set dev = device_id(eid) -%}
{%- set ns.lights = ns.lights + [{"entity_id": eid, "integration": integration,
  "name": state_attr(eid, 'friendly_name'), "state": states(eid),
  "brightness": state_attr(eid, 'brightness'), "color_temp_kelvin": state_attr(eid, 'color_temp_kelvin'),
  "color_mode": state_attr(eid, 'color_mode'), "hs_color": state_attr(eid, 'hs_color'), "xy_color": state_attr(eid, 'xy_color'),
  "area": area_name(eid), "device_id": dev, "zone_id": state_attr(eid, 'zone_id'),
  "device": (device_attr(dev, 'name_by_user') or device_attr(dev, 'name')) if dev else none,
  "serial": device_attr(dev, 'serial_number') if dev else none,
  "model": device_attr(dev, 'model') if dev else none, "entry": config_entry_id(eid)}] -%}
{%- endfor -%}
{%- endfor -%}
{{ {"lights": ns.lights, "sun": {"next_rising": state_attr('sun.sun', 'next_rising'),
    "next_setting": state_attr('sun.sun', 'next_setting')}} | tojson }}"""


def bounded_int(value, label, maximum=0xffffffff):
    if not isinstance(value, str) or not SAFE_INT.fullmatch(value) or int(value) > maximum:
        raise ValueError(f"invalid {label}")
    return int(value)


def validate_ccx_rules(payload):
    """Validate the public shape; the gateway owns persistence and rule semantics."""
    if not isinstance(payload, dict) or set(payload) != {"rules"} or not isinstance(payload["rules"], list) or len(payload["rules"]) > 16:
        raise ValueError("expected a list of at most 16 CCX rules")
    ids = set()
    for rule in payload["rules"]:
        if not isinstance(rule, dict) or set(rule) != {"id", "enabled", "match", "action"}:
            raise ValueError("each rule needs id, enabled, match and action")
        name, match, action = rule["id"], rule["match"], rule["action"]
        if not isinstance(name, str) or "\x00" in name or not 1 <= len(name.encode("utf-8")) <= 24 or name in ids or type(rule["enabled"]) is not bool:
            raise ValueError("invalid or duplicate rule ID or enabled state")
        ids.add(name)
        if not isinstance(match, dict) or set(match) - {"kind", "message_type", "serial", "zone_id"}:
            raise ValueError("invalid CCX rule match")
        if "kind" in match and (not isinstance(match["kind"], str) or "\x00" in match["kind"] or len(match["kind"].encode("utf-8")) >= 64):
            raise ValueError("invalid CCX event kind")
        for key, maximum in (("message_type", 65535), ("serial", 0xffffffff), ("zone_id", 65535)):
            if key in match and (type(match[key]) is not int or not 0 <= match[key] <= maximum):
                raise ValueError(f"invalid CCX match {key}")
        if not isinstance(action, dict) or action.get("type") not in ("set_level", "select_show"):
            raise ValueError("invalid CCX action")
        allowed = {"type", "target_zone", "level"} | ({"show_id"} if action["type"] == "select_show" else set())
        if set(action) - allowed or type(action.get("target_zone")) is not int or not 0 <= action["target_zone"] <= 65535:
            raise ValueError("invalid CCX target zone")
        if action["type"] == "select_show" and (type(action.get("show_id")) is not int or not 0 <= action["show_id"] <= 0xffffffff
                                                 or (action["show_id"] == 0 and "level" not in action)):
            raise ValueError("invalid CCX show ID")
        if action["type"] == "set_level" and "level" not in action:
            raise ValueError("set level requires a level")
        if "level" in action:
            level = action["level"]
            if level != "event" and (type(level) is not int or not 0 <= level <= 10000):
                raise ValueError("level must be event or 0–10000")
    return payload


class Gateway:
    def __init__(self, host, token, timeout=6):
        parts = urlsplit(host)
        if (parts.scheme not in ("http", "https") or not parts.hostname or parts.username or parts.password
                or parts.path not in ("", "/") or parts.query or parts.fragment):
            raise ValueError("gateway_host must be an HTTP(S) origin without credentials or path")
        _ = parts.port
        if not isinstance(token, str) or not token or len(token) > 512:
            raise ValueError("gateway_token is required")
        self.scheme, self.hostname, self.port = parts.scheme, parts.hostname, parts.port
        self.token, self.timeout = token, timeout
        self.retry_after = 0
        # Reachability observers (the N4 fallback): any HTTP response, or a request that got none.
        self.on_response = self.on_failure = None

    def request(self, path, method="GET", body=None, content_type=None, timeout=None):
        conn_cls = http.client.HTTPSConnection if self.scheme == "https" else http.client.HTTPConnection
        long_operation = path == "/api/endpoint/update" or path.startswith("/api/program?")
        # A node update streams the image over UART2 with the node's lease kept.
        timeout = timeout or (600 if path in ("/api/zigbee/update", "/api/sidecar/update") else 300 if long_operation else 60 if path == "/api/cca/node-update" else self.timeout)
        conn = conn_cls(self.hostname, self.port, timeout=timeout)
        headers = {"Authorization": "Bearer " + self.token, "Accept": "application/json"}
        if body is not None:
            headers["Content-Type"] = content_type or "application/octet-stream"
            headers["Content-Length"] = str(len(body))
            if path in ("/api/endpoint/update", "/api/zigbee/update", "/api/sidecar/update", "/api/cca/node-update"):
                headers["X-SHA256"] = hashlib.sha256(body).hexdigest()
        try:
            try:
                conn.request(method, path, body=body, headers=headers)
                response = conn.getresponse()
            except (OSError, http.client.HTTPException):
                if self.on_failure:
                    self.on_failure()
                raise
            if self.on_response:
                self.on_response(response.status)
            retry = response.getheader("Retry-After", "0")
            self.retry_after = min(300, int(retry)) if retry.isdecimal() else 0
            raw = response.read(MAX_RESPONSE + 1)
            if len(raw) > MAX_RESPONSE:
                raise ValueError("gateway response exceeds size limit")
            return response.status, response.getheader("Content-Type", "application/json"), raw
        finally:
            conn.close()


class SidecarMonitor:
    """One shared status reader and an independent, single-upload path."""
    def __init__(self, gateway, stop, upstream):
        self.gateway, self.stop, self.upstream = gateway, stop, upstream
        self.lock, self.upload_lock, self.poll_lock = threading.Lock(), threading.Lock(), threading.Lock()
        self.wake = threading.Event()
        self.data, self.at, self.error = None, 0, None
        self.poll_state = "not yet polled"
        self.in_flight, self.awaiting_status = False, False
        self.finished_at, self.watch_until = 0, 0
        self.feed, self.feed_paused = None, False

    def poll_once(self, timeout=None, wait_for_upstream=False):
        if not self.poll_lock.acquire(blocking=False):
            with self.lock:
                self.poll_state = "another sidecar poll in progress"
            return None
        with self.lock:
            self.poll_state = "waiting for gateway collector"
        if not self.upstream.acquire(blocking=wait_for_upstream):
            with self.lock:
                self.poll_state = "gateway collector busy"
            self.poll_lock.release()
            return None
        with self.lock:
            self.poll_state = "request in progress"
        started = time.monotonic()
        try:
            if timeout is None:
                code, _, raw = self.gateway.request("/api/sidecar/status")
            else:
                code, _, raw = self.gateway.request("/api/sidecar/status", timeout=timeout)
            if code in (404, 405):
                data = {"schema_version": 1, "supported": False, "gateway_unsupported": True}
            elif code == 200:
                data = json.loads(raw)
                if not isinstance(data, dict):
                    raise ValueError("invalid sidecar status")
            else:
                raise ValueError(f"sidecar status returned HTTP {code}")
            with self.lock:
                self.data, self.at, self.error = data, time.monotonic(), None
                if not self.in_flight and started > self.finished_at:
                    self.awaiting_status = False
                update = data.get("update") if isinstance(data.get("update"), dict) else {}
                resume = (self.feed_paused and not self.in_flight and not self.awaiting_status
                          and update.get("busy") is False and self.feed is not None)
            if resume and not self.stop.is_set() and self.feed.start():
                with self.lock:
                    self.feed_paused = False
            return code == 200
        except (OSError, http.client.HTTPException, ValueError, TypeError) as exc:
            with self.lock:
                self.error = str(exc)
                self.poll_state = "request failed"
            return False
        finally:
            self.upstream.release()
            self.poll_lock.release()

    def run(self):
        while not self.stop.is_set():
            self.wake.clear()
            polled = self.poll_once(wait_for_upstream=True)
            with self.lock:
                active = self.in_flight or self.feed_paused or time.monotonic() < self.watch_until
            self.wake.wait(1 if polled is None else 2 if active else 30)

    def status(self):
        with self.lock:
            if self.data is None:
                return Panel.result({"error": "Waiting for sidecar status", "reason": self.poll_state,
                                     "last_error": self.error}, 503)
            data = dict(self.data)
            data["monitoring"] = {"age_s": max(0, time.monotonic() - self.at),
                                  "delayed": self.error is not None,
                                  "upload_in_flight": self.in_flight,
                                  "awaiting_fresh_status": self.awaiting_status,
                                  "event_feed_paused": self.feed_paused}
            return Panel.result(data)

    def _ready(self, preflight=False):
        """Called with the monitor lock held; preflight already owns the upload."""
        s = self.data or {}
        u = s.get("update") if isinstance(s.get("update"), dict) else {}
        return (self.error is None and time.monotonic() - self.at <= 45
                and (preflight or (not self.awaiting_status and not self.feed_paused))
                and s.get("schema_version") == 1 and s.get("supported") is True and s.get("online") is True
                and isinstance(s.get("mac"), str) and re.fullmatch(r"[0-9a-f]{2}(:[0-9a-f]{2}){5}", s["mac"])
                and s["mac"] != "00:00:00:00:00:00" and not int(s["mac"][:2], 16) & 1
                and s.get("antenna") == "external" and s.get("pending_verify") is False
                and type(s.get("boot_id")) is int and 0 <= s["boot_id"] <= 0x1fffffffffffff
                and type(s.get("slot")) is int and s["slot"] in (0, 1)
                and isinstance(s.get("elf_sha256"), str) and re.fullmatch(r"[0-9a-fA-F]{64}", s["elf_sha256"])
                and u.get("busy") is False and u.get("retry_allowed") is True)

    def upload(self, body):
        if not self.upload_lock.acquire(blocking=False):
            return Panel.result({"error": "A sidecar upload is already in progress"}, 409)
        try:
            with self.lock:
                if not self._ready():
                    return Panel.result({"error": "Fresh sidecar status does not permit an update"}, 409)
                self.in_flight = self.awaiting_status = True
                self.feed_paused = self.feed is not None
            self.wake.set()
            try:
                if self.feed:
                    if not self.feed.pause():
                        return Panel.result({"error": "CCX event reader did not stop; no image was sent"}, 503)
                    # The gateway can need a moment to notice the closed SSE socket.
                    deadline = time.monotonic() + 8
                    while not self.stop.is_set() and time.monotonic() < deadline:
                        if self.poll_once(timeout=2):
                            break
                        self.stop.wait(.2)
                    else:
                        return Panel.result({"error": "Gateway status unavailable after closing CCX feed; no image was sent"}, 503)
                    with self.lock:
                        if not self._ready(preflight=True):
                            return Panel.result({"error": "Sidecar status changed; no image was sent"}, 409)
                return self.gateway.request("/api/sidecar/update", "POST", body, "application/octet-stream")
            finally:
                with self.lock:
                    self.in_flight = False
                    self.finished_at = time.monotonic()
                    self.watch_until = self.finished_at + 120
                self.wake.set()
        finally:
            self.upload_lock.release()


def clean_text(value, limit=200):
    return value[:limit] if isinstance(value, str) and value else None


class HomeAssistant:
    """Read-only Lutron light, area and sun lookups through the Supervisor's Core API proxy."""
    def __init__(self, token, integrations, host="supervisor", ttl=15, timeout=6):
        self.token, self.host, self.ttl, self.timeout = token or "", host, ttl, timeout
        self.integrations = [i for i in integrations if isinstance(i, str) and INTEGRATION.fullmatch(i)][:8]
        self.lock = threading.Lock()
        self.cached, self.cached_at, self.core_config = None, 0.0, None
        self.leap_cache, self.leap_at = None, 0.0

    def request(self, method, path, body=None):
        conn = http.client.HTTPConnection(self.host, timeout=self.timeout)
        headers = {"Authorization": "Bearer " + self.token, "Accept": "application/json"}
        data = None
        if body is not None:
            data = json.dumps(body).encode()
            headers["Content-Type"] = "application/json"
        try:
            conn.request(method, "/core/api" + path, body=data, headers=headers)
            response = conn.getresponse()
            raw = response.read(MAX_RESPONSE + 1)
        finally:
            conn.close()
        if len(raw) > MAX_RESPONSE:
            raise ValueError("Home Assistant response exceeds size limit")
        if response.status != 200:
            raise ValueError(f"Home Assistant returned HTTP {response.status}")
        return raw

    @staticmethod
    def light(item):
        if not isinstance(item, dict) or not isinstance(item.get("entity_id"), str):
            return None
        brightness, kelvin, serial = item.get("brightness"), item.get("color_temp_kelvin"), item.get("serial")
        zone = item.get("zone_id")
        def pair(value, maximum):
            ok = isinstance(value, (list, tuple)) and len(value) == 2 and all(type(v) in (int, float) and 0 <= v <= maximum for v in value)
            return [float(v) for v in value] if ok else None
        return {"entity_id": item["entity_id"][:255], "integration": clean_text(item.get("integration"), 64),
                "name": clean_text(item.get("name")), "state": clean_text(item.get("state"), 32),
                "brightness": brightness if type(brightness) is int and 0 <= brightness <= 255 else None,
                "color_temp_kelvin": kelvin if type(kelvin) in (int, float) and 1000 <= kelvin <= 20000 else None,
                # Lutron reports hs alongside a colour temperature; color_mode says which one was commanded.
                "color_mode": clean_text(item.get("color_mode"), 16), "hs_color": pair(item.get("hs_color"), 360),
                "xy_color": pair(item.get("xy_color"), 1),
                "area": clean_text(item.get("area")), "device_id": clean_text(item.get("device_id"), 64),
                "device": clean_text(item.get("device")), "model": clean_text(item.get("model")),
                "serial": clean_text(str(serial), 64) if type(serial) in (str, int) and serial != "" else None,
                "zone_id": str(zone) if type(zone) in (str, int) and SAFE_INT.match(str(zone)) else None}

    def snapshot(self):
        if not self.token:
            return {"available": False, "error": "Home Assistant API access is not enabled for this add-on"}
        with self.lock:
            if self.cached is not None and time.monotonic() - self.cached_at < self.ttl:
                return self.cached
            try:
                if self.core_config is None:
                    config = json.loads(self.request("GET", "/config"))
                    self.core_config = config if isinstance(config, dict) else {}
                data = json.loads(self.request("POST", "/template", {"template": HA_TEMPLATE,
                                                                      "variables": {"integrations": self.integrations}}))
                if not isinstance(data, dict) or not isinstance(data.get("lights"), list):
                    raise ValueError("unexpected template result")
                sun = data.get("sun") if isinstance(data.get("sun"), dict) else {}
                result = {"available": True, "integrations": self.integrations,
                          "time_zone": clean_text(self.core_config.get("time_zone"), 64),
                          "location_name": clean_text(self.core_config.get("location_name")),
                          "sun": {k: clean_text(sun.get(k), 64) for k in ("next_rising", "next_setting")},
                          "lights": [l for l in map(self.light, data["lights"][:500]) if l]}
                result["leap"] = self.leap(data["lights"][:500])
            except (OSError, http.client.HTTPException, ValueError, TypeError) as exc:
                LOG.warning("Home Assistant lookup failed: %s", exc)
                result = {"available": False, "error": f"Home Assistant lookup failed: {exc}"}
            self.cached, self.cached_at = result, time.monotonic()
            return result

    LEAP_TTL, LEAP_RETRY = 600, 1800
    ENTRY_ID = re.compile(r"[A-Za-z0-9]{1,64}\Z")

    @staticmethod
    def leap_data(diagnostics):
        """The Lutron processor's areas, zones and keypads from a lutron_caseta diagnostics dump."""
        bridge = ((diagnostics or {}).get("data") or {}).get("bridge_data") if isinstance(diagnostics, dict) else None
        if not isinstance(bridge, dict):
            raise ValueError("no Lutron bridge data in diagnostics")
        raw_areas = bridge.get("areas") if isinstance(bridge.get("areas"), dict) else {}
        areas = {}
        for key, area in list(raw_areas.items())[:500]:
            if not isinstance(area, dict) or not SAFE_INT.match(str(key)):
                continue
            names, seen, node = [], set(), area
            # Walk up to (not including) the top-level home; guard against loops.
            while isinstance(node, dict) and node.get("parent_id") and str(node.get("id")) not in seen and len(names) < 8:
                seen.add(str(node.get("id")))
                names.append(clean_text(node.get("name"), 64))
                node = raw_areas.get(str(node.get("parent_id")))
            areas[str(key)] = {"name": clean_text(area.get("name"), 64), "path": " › ".join(reversed([n for n in names if n]))}
        zones, keypads = {}, {}
        for key, dev in list((bridge.get("devices") or {}).items())[:1000] if isinstance(bridge.get("devices"), dict) else []:
            if not isinstance(dev, dict) or not SAFE_INT.match(str(key)):
                continue
            area = str(dev.get("area")) if SAFE_INT.match(str(dev.get("area"))) else None
            if dev.get("zone") is not None and SAFE_INT.match(str(dev.get("zone"))):
                tuning = dev.get("white_tuning_range") if isinstance(dev.get("white_tuning_range"), dict) else {}
                lo, hi = tuning.get("Min"), tuning.get("Max")
                zones[str(dev["zone"])] = {"name": clean_text(dev.get("device_name") or dev.get("name"), 64), "area": area,
                                           "type": clean_text(dev.get("type"), 32),
                                           "tuning": [lo, hi] if all(type(v) is int and 1000 <= v <= 20000 for v in (lo, hi)) else None,
                                           "warm_dim": dev.get("warm_dim") if type(dev.get("warm_dim")) is bool else None}
            elif dev.get("button_groups"):
                keypads[str(key)] = {"name": clean_text(dev.get("control_station_name") or dev.get("name"), 64),
                                     "device": clean_text(dev.get("device_name"), 64), "area": area,
                                     "model": clean_text(dev.get("model"), 32), "type": clean_text(dev.get("type"), 32),
                                     # The device serial is its CCA device ID, so a CCA target can be matched to its Pico.
                                     "serial": dev["serial"] if type(dev.get("serial")) is int and 0 < dev["serial"] <= 0xffffffff else None}
        return {"areas": areas, "zones": zones, "keypads": keypads}

    def leap(self, lights):
        """Lutron processor data for labels; read from the integration's diagnostics, cached for 10 minutes."""
        if self.leap_cache is not None and time.monotonic() - self.leap_at < (self.LEAP_TTL if "error" not in self.leap_cache else self.LEAP_RETRY):
            return self.leap_cache
        entries = sorted({l.get("entry") for l in lights if isinstance(l, dict) and l.get("integration") == "lutron_caseta"
                          and isinstance(l.get("entry"), str) and self.ENTRY_ID.match(l["entry"])})
        merged = {"areas": {}, "zones": {}, "keypads": {}}
        try:
            if not entries:
                raise ValueError("no Lutron Caséta/RA3 integration entry")
            for entry in entries[:4]:
                part = self.leap_data(json.loads(self.request("GET", f"/diagnostics/config_entry/{entry}")))
                for k in merged:
                    merged[k].update(part[k])
            result = merged
        except (OSError, http.client.HTTPException, ValueError, TypeError) as exc:
            LOG.info("Lutron processor data unavailable: %s", exc)
            result = {"error": clean_text(str(exc), 120)}
        self.leap_cache, self.leap_at = result, time.monotonic()
        return result

    def time_zone(self):
        """Home Assistant's time zone, read once; None while it cannot be read."""
        with self.lock:
            if self.core_config is None and self.token:
                try:
                    config = json.loads(self.request("GET", "/config"))
                    self.core_config = config if isinstance(config, dict) else {}
                except (OSError, http.client.HTTPException, ValueError, TypeError):
                    return None
            return clean_text((self.core_config or {}).get("time_zone"), 64)


PROGRAM_STAGES = ("program-installed", "program-rejected")


def note_program_event(latest, event):
    """Keep the newest programming event per zone, placed in time by wall_ms or archive receipt."""
    if not isinstance(event, dict) or event.get("stage") not in PROGRAM_STAGES or type(event.get("zone")) is not int or event["zone"] < 0:
        return
    at = event.get("wall_ms")
    if type(at) not in (int, float) or not math.isfinite(at):
        try:
            at = datetime.fromisoformat(str(event.get("ha_received_at"))).timestamp() * 1000
        except ValueError:
            at = time.time() * 1000
    previous = latest.get(event["zone"])
    if previous is None or at >= previous["wall_ms"]:
        latest[event["zone"]] = {"stage": event["stage"], "wall_ms": round(at)}


class EventArchive:
    """Best-effort append-only daily event snapshots with seven-day retention."""
    def __init__(self, root):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.lock = threading.Lock()
        self.seen = set()
        self.prune()

    def prune(self):
        cutoff = time.time() - 7 * 86400
        for path in self.root.glob("*.jsonl"):
            try:
                if path.stat().st_mtime < cutoff:
                    path.unlink()
            except OSError:
                LOG.warning("Could not prune event archive %s", path.name)

    def program_events(self):
        """The newest program-installed / program-rejected event per zone in the archive."""
        latest = {}
        for path in sorted(self.root.glob("*.jsonl")):
            try:
                with open(path, encoding="utf-8") as lines:
                    for line in lines:
                        if '"program-' not in line:
                            continue
                        try:
                            note_program_event(latest, json.loads(line))
                        except ValueError:
                            continue
            except OSError:
                continue
        return latest

    def record(self, payload):
        events = payload.get("events", []) if isinstance(payload, dict) else payload
        if not isinstance(events, list):
            return
        with self.lock:
            if isinstance(payload, dict) and type(payload.get("lost")) is int and payload["lost"] > 0:
                gap_key = f"gap:{payload.get('boot_id')}:{payload.get('oldest')}:{payload['lost']}"
                if gap_key not in self.seen:
                    self.seen.add(gap_key)
                    gap = {"type": "cursor_gap", "lost": payload["lost"],
                           "boot_id": payload.get("boot_id"),
                           "ha_received_at": datetime.now(timezone.utc).isoformat()}
                    marker = self.root / (time.strftime("%Y-%m-%d", time.gmtime()) + ".jsonl")
                    try:
                        fd = os.open(marker, os.O_APPEND | os.O_CREAT | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
                        with os.fdopen(fd, "a", encoding="utf-8") as out:
                            if os.fstat(out.fileno()).st_size < 8 * 1024 * 1024:
                                out.write(json.dumps(gap, separators=(",", ":")) + "\n")
                    except OSError:
                        LOG.warning("Could not append event gap marker %s", marker.name)
            for event in events[-2000:]:
                if isinstance(event, dict) and type(event.get("id")) is int:
                    boot = payload.get("boot_id", "") if isinstance(payload, dict) else ""
                    key = f"{boot}:{event['id']}"
                    if key in self.seen: continue
                    self.seen.add(key)
                    if len(self.seen) > 10000: self.seen = set(sorted(self.seen)[-5000:])
                archived = dict(event) if isinstance(event, dict) else {"event": event}
                if isinstance(payload, dict) and "boot_id" in payload:
                    archived["boot_id"] = payload["boot_id"]
                archived["ha_received_at"] = datetime.now(timezone.utc).isoformat()
                line = json.dumps(archived, separators=(",", ":"), ensure_ascii=False)
                if len(line) > 16384:
                    continue
                day = time.strftime("%Y-%m-%d", time.gmtime())
                target = self.root / (day + ".jsonl")
                try:
                    fd = os.open(target, os.O_APPEND | os.O_CREAT | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
                    with os.fdopen(fd, "a", encoding="utf-8") as out:
                        if os.fstat(out.fileno()).st_size < 8 * 1024 * 1024:
                            out.write(line + "\n")
                except OSError:
                    LOG.warning("Could not append event archive %s", target.name)
            self.prune()


def _interpolate(a, b, elapsed, duration):
    # The endpoint's integer interpolation, including C's rounding and truncating division.
    change = (b - a) * elapsed
    change += -(duration // 2) if change < 0 else duration // 2
    return a + (abs(change) // duration) * (1 if change >= 0 else -1)


def level16_to_x100(level):
    if level == 0:
        return 0
    if level >= LEVEL_FULL_ON:
        return 10000
    return 100 + (level * 9900 + LEVEL_FULL_ON // 2) // LEVEL_FULL_ON


def show_state(knots, local_ms):
    """Evaluate a show the way the endpoint does: knots in stored order, wrapping at midnight."""
    if not knots or not 0 <= local_ms < DAY_MS:
        return None
    left, right = knots[-1], knots[0]
    start, end = left["minute"] * 60000 - DAY_MS, right["minute"] * 60000
    for i, knot in enumerate(knots):
        if knot["minute"] * 60000 <= local_ms:
            left, right = knot, knots[(i + 1) % len(knots)]
            start = left["minute"] * 60000
            end = right["minute"] * 60000 + (DAY_MS if i + 1 == len(knots) else 0)
    elapsed, duration = local_ms - start, end - start
    if duration <= 0:
        return None
    state = {"level_x100": level16_to_x100(_interpolate(left["level"], right["level"], elapsed, duration)),
             "cct": _interpolate(left["cct"], right["cct"], elapsed, duration), "vibrancy": None}
    # Only a transferred vibrancy track is evaluated; a missing endpoint does not invent one.
    if left["field2"] is not None and right["field2"] is not None and left["field2"] <= 100 and right["field2"] <= 100:
        state["vibrancy"] = _interpolate(left["field2"], right["field2"], elapsed, duration)
    return state


def _u16(value):
    return type(value) is int and 0 <= value <= 0xffff


def show_program(data):
    """The selection, override and shows of a zone programming snapshot; None if it is not one."""
    if not isinstance(data, dict) or type(data.get("selected")) is not bool:
        return None
    shows = {}
    for show in data.get("shows") if isinstance(data.get("shows"), list) else []:
        knots = show.get("knots") if isinstance(show, dict) else None
        if type(show.get("id") if isinstance(show, dict) else None) is not int or not isinstance(knots, list) or not 0 < len(knots) <= 64:
            continue
        if all(isinstance(k, dict) and type(k.get("minute")) is int and 0 <= k["minute"] < 1440 and _u16(k.get("level"))
               and _u16(k.get("cct")) and (k.get("field2") is None or _u16(k.get("field2"))) for k in knots):
            shows[show["id"]] = [{key: k.get(key) for key in ("minute", "level", "cct", "field2")} for k in knots]
    show, override = data.get("show"), data.get("brightness_override_x100")
    return {"selected": data["selected"], "show": show if type(show) is int else 0, "shows": shows,
            "programmed": data.get("programmed") is True,
            "override_x100": override if type(override) is int and 0 <= override <= 10000 else None}


def _percent(value):
    return round(value / 100, 2) if type(value) is int and 0 <= value <= 10000 else None


def zone_show_state(zone, program, program_age_s, local_ms):
    """Sensor values for one zone: what its show calls for, what the bridge sent, what N4 confirmed."""
    requested = zone.get("requested") if isinstance(zone.get("requested"), dict) else {}
    confirmed = zone.get("confirmed") if isinstance(zone.get("confirmed"), dict) else {}
    flags = requested.get("flags") if type(requested.get("flags")) is int else 0
    cct = requested.get("cct")
    xy = (requested.get("x"), requested.get("y"))
    state = {"active_show": None, "target_cct": None, "target_brightness": None,
             "requested_cct": cct if flags & 0x02 and type(cct) is int and 1000 <= cct <= 20000 else None,
             "requested_brightness": _percent(requested.get("level_x100")) if flags & 0x01 else None,
             "confirmed_brightness": _percent(confirmed.get("level_x100"))}
    attributes = {"zone": zone.get("zone"), "zone_id": zone.get("zone_id"), "serial": zone.get("serial"),
                  "selected": None, "programmed": None, "installed_shows": [], "brightness_override": None,
                  "target_vibrancy": None,
                  "requested_vibrancy": requested.get("vibrancy") if flags & 0x08 else None,
                  "requested_xy": [v / 10000 for v in xy] if flags & 0x04 and all(type(v) is int and 0 <= v <= 10000 for v in xy) else None,
                  "requested_seq": requested.get("seq"), "confirmed_source": clean_text(confirmed.get("source"), 32)}
    if program is not None and program_age_s is not None and program_age_s <= PROGRAM_STALE_S:
        attributes.update(selected=program["selected"], programmed=program["programmed"],
                          installed_shows=sorted(program["shows"]),
                          brightness_override=_percent(program["override_x100"]))
        if program["selected"] and program["show"]:
            state["active_show"] = str(program["show"])
            sample = show_state(program["shows"].get(program["show"]), local_ms) if local_ms is not None else None
            if sample:
                # A brightness override is absolute; the show's colour keeps running beneath it.
                level = program["override_x100"] if program["override_x100"] is not None else sample["level_x100"]
                state.update(target_cct=sample["cct"], target_brightness=_percent(level))
                attributes["target_vibrancy"] = sample["vibrancy"]
        else:
            state["active_show"] = "not_selected"
    state["attributes"] = attributes
    return state


# Zone sync tolerances. A difference of 2 percentage points of brightness or 10 mired
# of colour temperature (about 70 K at 2700 K, 250 K at 5000 K) is hard to see on a
# single lamp, and covers Home Assistant's 0-255 brightness steps, Zigbee level
# rounding and show keyframe interpolation between readings.
SYNC_LEVEL_TOL = SHOW_LEVEL_TOL = 200
SYNC_MIRED_TOL = 10


def cct_close(a, b, tol=SYNC_MIRED_TOL):
    """True when two colour temperatures (K) are within tol mired of each other."""
    return abs(1_000_000 / a - 1_000_000 / b) <= tol
CONFIRM_STALE_MS = 120_000
# Direct Zigbee reads a steady lamp every 5 minutes (every 30 s during a Natural Show),
# so its readings stay current for the refresh period plus a margin.
DIRECT_STALE_MS = 420_000
# Lutron (LEAP, via Home Assistant) reports the processor's zone level: the level it last
# commanded. Lamp reports reach the processor's lamp record but never change that zone
# level, so Lutron is the reference and a difference is for the bridge to correct.
REFERENCE_NOTE = ("Lutron shows the zone level the processor last commanded. Lamp reports don't change it, "
                  "so Lutron won't follow the lamp; send the level from Lutron to bring them back in line.")
CHECK_ORDER = {"bad": 0, "warn": 1, "wait": 2, "unknown": 3, "info": 4, "good": 5}


def _level(value):
    return value if type(value) is int and 0 <= value <= 10000 else None


def _cct(value):
    return value if type(value) is int and 1000 <= value <= 20000 else None


def _pct_text(level):
    return "off" if level == 0 else f"{level / 100:g}%"


def _age(uptime_ms, at_ms):
    if type(uptime_ms) not in (int, float) or type(at_ms) not in (int, float) or not math.isfinite(uptime_ms) or not math.isfinite(at_ms) or at_ms < 0 or uptime_ms < at_ms:
        return None
    return int(uptime_ms - at_ms)


def _sent(zone, uptime_ms):
    """The last command the bridge sent to the N4, in display units; None before the first one."""
    requested = zone.get("requested")
    if type(requested) is int:  # gateways before the typed command record
        requested = {"flags": 1, "level_x100": requested} if _level(requested) is not None else None
    if not isinstance(requested, dict):
        return None
    flags = requested.get("flags") if type(requested.get("flags")) is int else 0
    xy = (requested.get("x"), requested.get("y"))
    vibrancy = requested.get("vibrancy")
    return {"level_x100": _level(requested.get("level_x100")) if flags & 0x01 else None,
            "cct": _cct(requested.get("cct")) if flags & 0x02 else None,
            "xy": [v / 10000 for v in xy] if flags & 0x04 and all(type(v) is int and 0 <= v <= 10000 for v in xy) else None,
            "vibrancy": vibrancy if flags & 0x08 and type(vibrancy) is int and 0 <= vibrancy <= 100 else None,
            "fade_ms": requested.get("transition_ms") if type(requested.get("transition_ms")) is int else 0,
            "delay_ms": requested.get("delay_ms") if type(requested.get("delay_ms")) is int else 0,
            "seq": requested.get("seq") if type(requested.get("seq")) is int else None,
            "age_ms": _age(uptime_ms, zone.get("last_command_ms"))}


def _lamp(zone, uptime_ms):
    """What the N4 last reported for the lamp; colour only from firmware that reports it."""
    confirmed = zone.get("confirmed")
    if not isinstance(confirmed, dict) or _level(confirmed.get("level_x100")) is None:
        return None
    lamp = {"level_x100": confirmed["level_x100"], "seq": confirmed.get("seq") if type(confirmed.get("seq")) is int else None,
            "source": confirmed.get("source") if confirmed.get("source") in ("applied", "observed", "correction") else None,
            "age_ms": _age(uptime_ms, confirmed.get("at_ms")), "cct": None, "xy": None, "vibrancy": None}
    color = confirmed.get("color")
    if isinstance(color, dict):
        xy = (color.get("x"), color.get("y"))
        lamp.update(cct=_cct(color.get("cct")),
                    xy=[v / 10000 for v in xy] if all(type(v) is int and 0 < v <= 10000 for v in xy) else None,
                    vibrancy=color.get("vibrancy") if type(color.get("vibrancy")) is int and 0 <= color["vibrancy"] <= 100 else None)
    return lamp


def match_light(zone, lights):
    """The Home Assistant Lutron light for a bridged zone: by zone ID, then serial, then name."""
    lights = [l for l in lights or [] if isinstance(l, dict)]
    zone_id, serial = zone.get("zone_id"), zone.get("serial")
    for key, value in (("zone_id", zone_id), ("serial", serial)):
        if type(value) is int and value > 0:
            hits = [l for l in lights if l.get(key) == str(value)]
            if hits:
                return hits[0] if len(hits) == 1 else None
    name = re.sub(r"[^a-z0-9]+", "", str(zone.get("name") or "").lower())
    hits = [l for l in lights if name and re.sub(r"[^a-z0-9]+", "", str(l.get("name") or "").lower()) == name]
    return hits[0] if len(hits) == 1 else None


def _lutron(light):
    if not light:
        return None
    state = light.get("state")
    on = True if state == "on" else False if state == "off" else None
    brightness = light.get("brightness")
    level = 0 if on is False else round(brightness * 10000 / 255) if on and type(brightness) is int else None
    return {"entity_id": light.get("entity_id"), "name": light.get("name"), "area": light.get("area"),
            "on": on, "state": state, "level_x100": level, "cct": _cct(light.get("color_temp_kelvin"))}


def _show(program, program_age_s, local_ms):
    if program is None or program_age_s is None or program_age_s > PROGRAM_STALE_S:
        return {"status": "unknown"}
    base = {"installed": sorted(program["shows"]), "override_x100": program["override_x100"]}
    if not (program["selected"] and program["show"]):
        return dict(base, status="not_selected")
    knots = program["shows"].get(program["show"])
    show = dict(base, status="running", id=program["show"])
    if not knots or local_ms is None:
        return dict(show, status="no_clock" if knots else "missing")
    sample = show_state(knots, local_ms)
    if not sample:
        return dict(show, status="missing")
    following = sorted(knots, key=lambda k: k["minute"])
    upcoming = next((k for k in following if k["minute"] * 60000 > local_ms), following[0])
    # Every 15 minutes plus the end of the day, for the dashboard's curve.
    curve = []
    for minute, ms in [(m, m * 60000) for m in range(0, 1440, 15)] + [(1440, DAY_MS - 1)]:
        point = show_state(knots, ms)
        if point:
            curve.append({"minute": minute, "level_x100": point["level_x100"], "cct": point["cct"]})
    show.update(now_ms=local_ms, curve=curve,
                target={"level_x100": program["override_x100"] if program["override_x100"] is not None else sample["level_x100"],
                        "show_level_x100": sample["level_x100"], "cct": sample["cct"], "vibrancy": sample["vibrancy"]},
                next={"minute": upcoming["minute"], "level_x100": level16_to_x100(upcoming["level"]), "cct": upcoming["cct"]})
    return show


def _check(key, status, title, detail=""):
    return {"key": key, "status": status, "title": title, "detail": detail}


N4_OUTPUT = {"backend": "n4", "admitted": True, "reason": None, "fallback": False}

BACKEND_ATTRIBUTES = ("session_ready", "admitted", "reason", "node_known", "joined", "lease_ok", "table_committed",
                      "lamps", "routed_zones", "resolved", "uncertain", "unreachable", "external_changes")


def output_state(status):
    """The gateway's lighting output backend and whether it admits commands.

    Gateways before the direct Zigbee option omit output_backend and always write to N4.
    The direct backend is admitted only when the gateway itself says so; its readiness
    flags are reported for display and never open admission here.
    """
    if not isinstance(status, dict):
        return {"backend": "unknown", "admitted": False, "reason": None, "fallback": False}
    backend = status.get("output_backend", "n4")
    selector = status.get("backend") if isinstance(status.get("backend"), dict) else {}
    direct = status.get("direct_zigbee") if isinstance(status.get("direct_zigbee"), dict) else {}
    if backend == "n4":
        # A hybrid gateway on N4 is falling back from direct Zigbee.
        out = dict(N4_OUTPUT)
        if selector.get("mode") == "hybrid":
            out.update(fallback=True, reason=clean_text(direct.get("reason"), 64))
        return out
    if backend == "direct_zigbee":
        return {"backend": backend, "admitted": direct.get("output_admitted") is True,
                "reason": clean_text(direct.get("reason"), 64), "fallback": False}
    return {"backend": "unknown", "admitted": False, "reason": clean_text(backend, 32), "fallback": False}


def zigbee_link_state(status):
    """The read-only Zigbee member UART link: not_enabled, online, offline or unknown."""
    link = status.get("zigbee_uart") if isinstance(status, dict) else None
    if not isinstance(link, dict) or type(link.get("enabled")) is not bool:
        return "unknown"
    if not link["enabled"]:
        return "not_enabled"
    return "online" if link.get("online") is True and link.get("bidirectional") is True else "offline"


def zone_summary(zone, program, program_age_s, local_ms, light, uptime_ms, output=N4_OUTPUT):
    """One bridged zone: what Lutron shows, what the bridge sent, what the lamp reports, and whether they agree."""
    sent, reported_lamp, lutron = _sent(zone, uptime_ms), _lamp(zone, uptime_ms), _lutron(light)
    # Without an admitted output the gateway records each command and holds it in the
    # zone's mailbox; nothing reaches a lamp, and N4 readings are never relabelled as Zigbee.
    held = not output["admitted"]
    if sent is not None:
        sent["held"] = held
    direct = output["backend"] == "direct_zigbee"
    # Held direct output reads no lamps, and an unknown backend's readings can't be
    # placed; a reading left over from N4 must not be shown as the lamp's state.
    if output["backend"] not in ("n4", "direct_zigbee") or (direct and held):
        reported_lamp = None
    stale_ms = DIRECT_STALE_MS if direct else CONFIRM_STALE_MS
    reader = "lamp" if direct else "hub"
    # APPLIED may be REST acceptance of the requested state, not a readback.
    # Retain it for display, but compare only fresh observed/corrected readings.
    lamp = (reported_lamp if reported_lamp and reported_lamp["source"] in ("observed", "correction")
            and reported_lamp["age_ms"] is not None and reported_lamp["age_ms"] <= stale_ms else None)
    show = _show(program, program_age_s, local_ms)
    running = show["status"] == "running" and "target" in show
    checks = []

    # 0. Can the bridge's commands reach the lamp at all?
    if output["backend"] == "direct_zigbee" and held:
        checks.append(_check("output", "bad", "Lighting output held: direct Zigbee not admitted",
                             "The gateway is built for direct Zigbee output, which does not admit commands yet. "
                             "Commands from Lutron are held at the bridge and not sent to the lamp."))
    elif output["backend"] == "unknown":
        checks.append(_check("output", "unknown", "Lighting output backend not recognised",
                             f"The gateway reports {output['reason'] or 'no recognised backend'}."))
    elif output["backend"] == "direct_zigbee":
        checks.append(_check("output", "info", "Direct Zigbee output",
                             "The gateway reads each lamp over Zigbee after a command and every 5 minutes "
                             "(every 30 s during a Natural Show)."))

    # 1. Lamp against Lutron: the question "is the light where Lutron thinks it is?"
    if lutron is None:
        checks.append(_check("lutron", "unknown", "No matching Lutron light in Home Assistant"))
    elif lamp is None:
        checks.append(_check("lutron", "wait", "Waiting for the lamp's first reading"))
    elif lutron["on"] is None:
        checks.append(_check("lutron", "unknown", f"Lutron state is {lutron['state'] or 'unknown'}"))
    elif not lutron["on"] and lamp["level_x100"] > 0:
        checks.append(_check("lutron", "bad", f"Lamp is on at {_pct_text(lamp['level_x100'])}, Lutron shows off",
                             "Changed outside Lutron, for example after a power cut or from the Ketra app. " + REFERENCE_NOTE))
    elif lutron["on"] and lamp["level_x100"] == 0:
        checks.append(_check("lutron", "bad", "Lutron shows on, lamp is off", REFERENCE_NOTE))
    elif not lutron["on"]:
        checks.append(_check("lutron", "good", "Lamp and Lutron are both off"))
    elif lutron["level_x100"] is None:
        checks.append(_check("lutron", "unknown", "Lutron brightness unavailable"))
    elif running:
        checks.append(_check("lutron", "info", "Lutron shows the show's next keyframe",
                             f"Lutron reports {_pct_text(lutron['level_x100'])} while the show fades the lamp there; see the show check."))
    elif lutron["level_x100"] is not None and abs(lutron["level_x100"] - lamp["level_x100"]) > SYNC_LEVEL_TOL:
        checks.append(_check("lutron", "warn", f"Lamp at {_pct_text(lamp['level_x100'])}, Lutron shows {_pct_text(lutron['level_x100'])}", REFERENCE_NOTE))
    elif lutron["cct"] and lamp["cct"] and not cct_close(lutron["cct"], lamp["cct"]):
        checks.append(_check("lutron", "warn", f"Lamp colour {lamp['cct']} K, Lutron shows {lutron['cct']} K", REFERENCE_NOTE))
    elif lutron["cct"] is None or lamp["cct"] is None:
        # Brightness is what Lutron commands everywhere; colour is compared only when both sides report it.
        missing = "Lutron doesn't report colour for this zone" if lutron["cct"] is None else f"the {reader} reading has no colour"
        checks.append(_check("lutron", "good", "Lamp matches Lutron",
                             f"Both on at about {_pct_text(lamp['level_x100'])}; colour not compared ({missing})."))
    else:
        checks.append(_check("lutron", "good", "Lamp matches Lutron", f"Both on at about {_pct_text(lamp['level_x100'])}."))

    # 2. Natural Show.
    if show["status"] == "unknown":
        checks.append(_check("show", "unknown", "Waiting for the zone's programming"))
    elif show["status"] == "not_selected":
        checks.append(_check("show", "info", "No Natural Show selected", "Any level, scene, colour or off command ends the show, as on a genuine A20; selecting it again resumes it."))
    elif not running:
        checks.append(_check("show", "warn", "Show selected but it can't be evaluated", show["status"].replace("_", " ")))
    else:
        target = show["target"]
        level = lamp["level_x100"] if lamp else None
        cct = lamp["cct"] if lamp else None
        if level is None:
            checks.append(_check("show", "wait", "Waiting for the lamp to report"))
        elif abs(level - target["level_x100"]) > SHOW_LEVEL_TOL:
            checks.append(_check("show", "warn", f"Show calls for {_pct_text(target['level_x100'])}, lamp at {_pct_text(level)}"))
        elif level and (cct is None or not target["cct"]):
            checks.append(_check("show", "good", f"Following Natural Show {show['id']}",
                                 f"The {reader} reading matches the show's brightness; colour not compared."))
        elif level and not cct_close(cct, target["cct"]):
            checks.append(_check("show", "warn", f"Show calls for {target['cct']} K, lamp at {cct} K"))
        else:
            what = "manual brightness override" if show["override_x100"] is not None else "the show's brightness"
            checks.append(_check("show", "good", f"Following Natural Show {show['id']}",
                                 f"The {reader} reading matches {what}{' and colour' if level else ''} for this minute."))

    # 3. Lamp against the bridge's last command.
    if output["backend"] not in ("n4", "direct_zigbee") or (direct and held):
        pass  # covered by the output check
    elif sent is None or sent["level_x100"] is None:
        checks.append(_check("hub", "info", "No brightness command since the gateway started"))
    elif lamp is None:
        checks.append(_check("hub", "wait", f"Waiting for the {reader} to confirm"))
    elif abs(lamp["level_x100"] - sent["level_x100"]) <= SHOW_LEVEL_TOL:
        checks.append(_check("hub", "good", f"{reader.capitalize()} reading matches the last command"))
    elif sent["age_ms"] is not None and sent["age_ms"] < sent["fade_ms"] + sent["delay_ms"] + 5000:
        checks.append(_check("hub", "wait", f"Fading to {_pct_text(sent['level_x100'])}"))
    else:
        checks.append(_check("hub", "warn", f"{reader.capitalize()} reads {_pct_text(lamp['level_x100'])}; last command was {_pct_text(sent['level_x100'])}",
                             "The lamp changed after the bridge's last command."))

    # 4. Freshness of the lamp reading.
    if reported_lamp and reported_lamp["source"] in ("observed", "correction") and (reported_lamp["age_ms"] is None or reported_lamp["age_ms"] > stale_ms):
        checks.append(_check("fresh", "warn", f"No recent reading from the {reader}",
                             "" if reported_lamp["age_ms"] is None else f"Last reading {reported_lamp['age_ms'] // 60000} min ago."))

    worst = min(checks, key=lambda c: CHECK_ORDER[c["status"]])
    if worst["status"] in ("bad", "warn"):
        verdict = {"tone": worst["status"], "title": worst["title"]}
    elif output["backend"] not in ("n4", "direct_zigbee"):
        verdict = {"tone": "wait", "title": "Lamp state unavailable on this output"}
    elif lamp is None:
        verdict = {"tone": "wait", "title": f"Waiting for a {reader} reading"}
    elif lutron is None or lutron["on"] is None:
        verdict = {"tone": "info", "title": "Lamp reporting; Lutron state unknown"}
    elif worst["status"] in ("wait", "unknown"):
        verdict = {"tone": "wait", "title": worst["title"]}
    else:
        verdict = {"tone": "good", "title": "In sync · following Natural Show" if running else "In sync"}
    disabled = zone.get("disabled") is True
    if disabled:
        # Switched off by the user: nothing is sent, so a mismatch with Lutron is expected, not a fault.
        checks = [_check("disabled", "info", "Disabled in the bridge",
                         "Lutron commands for this zone are recorded but not sent, and Lutron gets no lamp report. "
                         "Enabling it sends the latest command.")]
        verdict = {"tone": "info", "title": "Disabled · Lutron commands are held"}
    return {"zone": zone.get("zone"), "zone_id": zone.get("zone_id"), "name": zone.get("name"),
            "n4_group": zone.get("n4_group"), "serial": zone.get("serial"), "disabled": disabled,
            "lutron": lutron, "sent": sent, "lamp": reported_lamp, "show": show, "checks": checks, "verdict": verdict,
            "output": output["backend"], "stale_ms": stale_ms,
            # The gateway's latest programming read for the zone, for the Programming sync view.
            "program": None if program is None else {
                "programmed": program["programmed"], "selected": program["selected"], "shows": len(program["shows"]),
                "age_s": None if program_age_s is None else round(program_age_s, 1)}}


def fallback_status(panel):
    """The app-side N4 fallback's state; a fixed "not configured" shape when it isn't running."""
    fallback = getattr(panel, "fallback", None)
    if fallback is not None:
        return fallback.status()
    return {"mode": "off", "configured": False, "engaged": False, "since": None, "reason": None, "blocked": None,
            "n4": {"host": None, "reachable": None, "error": None, "checked_at": None, "hub": None},
            "last_write": None, "writes": 0, "failures": 0, "pending": 0, "zones": [], "history": []}


def fallback_zones(view, status, lights):
    """Say in the zone view when the app, not the gateway, is driving a lamp."""
    view["fallback"] = {k: status.get(k) for k in ("mode", "configured", "engaged", "since", "reason")}
    if not status["engaged"]:
        return view
    driven = {z["zone_id"]: z for z in status["zones"]}
    summaries = {s.get("zone_id"): s for s in view["zones"]}
    for zone_id, zone in driven.items():
        summary = summaries.get(zone_id)
        if summary is None:
            # After a restart with the gateway down there is no gateway zone list; show the cached or seeded zone.
            row = {"zone_id": zone_id, "name": zone["name"], "n4_group": zone["n4_group"]}
            summary = zone_summary(row, None, None, view.get("local_ms"), match_light(row, lights) if lights else None, None)
            view["zones"].append(summary)
        detail = (f"The gateway is unreachable, so the app is sending Lutron's state for this zone to N4 group {zone['n4_group']}."
                  + (" It is following the cached Natural Show." if zone["show"] else "")
                  + ("" if zone["entity_id"] else " No matching Lutron light was found in Home Assistant, so nothing is sent yet."))
        summary["checks"] = [_check("fallback", "warn", "App fallback is driving this lamp", detail)]
        summary["verdict"] = {"tone": "warn", "title": "App fallback: the app, not the gateway, is driving this lamp"}
        summary["driver"] = "app"
    return view


def show_clock(gateway_zone, ha_time_zone, now):
    """Milliseconds since local midnight in the gateway's show time zone, and that zone's name."""
    # A known gateway rule is authoritative. Unknown rules must not silently
    # produce a target in HA's potentially different timezone.
    if isinstance(gateway_zone, dict) and not gateway_zone.get("unsupported"):
        name = show_timezone(gateway_zone.get("timezone"))
        candidates = (name,) if name else ()
    else:
        candidates = (ha_time_zone(), DEFAULT_TIME_ZONE)
    for name in candidates:
        try:
            tz = ZoneInfo(name) if name else None
        except (ZoneInfoNotFoundError, ValueError):
            continue
        if tz:
            t = now(tz)
            return ((t.hour * 60 + t.minute) * 60 + t.second) * 1000 + t.microsecond // 1000, name
    return None, None


class Panel:
    """One upstream owner; browser reads never create gateway traffic."""
    def __init__(self, gateway, archive):
        self.gateway, self.archive = gateway, archive
        self.lock = threading.Lock()
        self.upstream = threading.Lock()
        self.cache = {}
        self.events = deque(maxlen=2048)
        self.programs = OrderedDict()
        # Newest programming event per zone, kept across gateway restarts.
        try:
            self.program_events = archive.program_events()
        except (AttributeError, OSError):
            self.program_events = {}
        self.cursor = self.archive_cursor = 0
        self.boot_id = self.archive_boot_id = None
        self.boot_epoch_ms = None
        self.last_error = self.last_contact = None
        self.online = False
        self.stop = threading.Event()
        self.sidecar = SidecarMonitor(gateway, self.stop, self.upstream)
        self.snapshot_supported = True
        self.snapshot_retry_at = 0
        self.failures = 0
        self.next_poll = 0
        self.config_due = 0
        self.timezone_due = 0
        self.ketra_due = 0
        self.ccx_status_due = time.monotonic() + 15
        self.ccx_clock_due = time.monotonic() + 20
        self.legacy_index = 0
        # Programming reads for show sensors; off unless sensors are publishing.
        self.track_programs = False
        # The N4 fallback caches programming for an outage, whoever else is asking.
        self.keep_programs = False
        # The dashboard's zone view also needs programming; reads continue briefly after it stops asking.
        self.programs_wanted_until = 0.0
        self.program_due = 0
        self.zone_programs = {}
        self.program_attempts = {}
        # The app-side N4 fallback, when configured.
        self.fallback = None

    @staticmethod
    def result(value, code=200):
        return code, "application/json", json.dumps(value, separators=(",", ":")).encode()

    @staticmethod
    def _millis(value):
        if type(value) not in (int, float) or not math.isfinite(value) or value < 0:
            return None
        return value

    def _anchor(self, status):
        # The gateway has no wall clock; its uptime plus the host clock places events in time.
        uptime = self._millis(status.get("gateway_uptime_ms")) if isinstance(status, dict) else None
        if uptime is not None:
            self.boot_epoch_ms = round(time.time() * 1000 - uptime)

    def _events(self, data, status=None):
        boot = data.get("boot_id")
        if boot != self.boot_id:
            self.boot_id = self.archive_boot_id = boot
            self.cursor = self.archive_cursor = 0
            self.boot_epoch_ms = None
            self.events.clear()
            self.programs.clear()
            self.zone_programs.clear()
            self.program_attempts.clear()
            self.config_due = 0
            self.timezone_due = time.monotonic() + 5
            self.ketra_due = time.monotonic() + 10
            self.ccx_status_due = time.monotonic() + 15
            self.ccx_clock_due = time.monotonic() + 20
            self.cache.pop("timezone", None)
            self.cache.pop("ketra", None)
            self.cache.pop("ccx_status", None)
            self.cache.pop("ccx_clock", None)
        if status is not None:
            self._anchor(status)
        for event in data["events"]:
            if isinstance(event, dict) and type(event.get("id")) is int and event["id"] > self.cursor:
                ts = self._millis(event.get("ts_ms"))
                if ts is not None and self.boot_epoch_ms is not None and "wall_ms" not in event:
                    event["wall_ms"] = round(self.boot_epoch_ms + ts)
                self.events.append(event)
                self.cursor = self.archive_cursor = event["id"]
                note_program_event(self.program_events, event)

    def _program_zone(self, now):
        """The bridged zone whose programming was read least recently, if one is due."""
        with self.lock:
            entry = self.cache.get("devices")
            zones = entry[0].get("zones") if entry and isinstance(entry[0], dict) else None
            due = [(self.program_attempts.get(z["zone"], -math.inf), z["zone"]) for z in zones or []
                   if isinstance(z, dict) and type(z.get("zone")) is int and type(z.get("serial")) is int and z["serial"] > 0]
            due = [d for d in due if now - d[0] >= PROGRAM_REFRESH_S]
            return min(due)[1] if due else None

    def show_inputs(self):
        """A consistent copy of what the show sensors need."""
        now = time.monotonic()
        with self.lock:
            entry = self.cache.get("devices")
            status = self.cache.get("status")
            zones = entry[0].get("zones") if entry and isinstance(entry[0], dict) else None
            return {"age_s": now - entry[1] if entry else None,
                    "config_hash": entry[0].get("config_hash") if entry and isinstance(entry[0], dict) else None,
                    "status_age_s": now - status[1] if status else None,
                    "status": dict(status[0]) if status and isinstance(status[0], dict) else None,
                    "delayed": bool(self.last_error),
                    "timezone": self.cache.get("timezone", (None, 0))[0],
                    "zones": [dict(z) for z in zones if isinstance(z, dict)] if isinstance(zones, list) else [],
                    "programs": {zone: (program, now - at) for zone, (program, at) in self.zone_programs.items()}}

    def zone_summaries(self, ha_snapshot, clock):
        """Per-zone sync summaries for the dashboard, from cached data only (never gateway traffic)."""
        self.programs_wanted_until = time.monotonic() + PROGRAM_REFRESH_S
        inputs = self.show_inputs()
        uptime = self._millis((inputs["status"] or {}).get("gateway_uptime_ms"))
        device_hash, status_hash = inputs["config_hash"], (inputs["status"] or {}).get("config_hash")
        status_age = inputs["status_age_s"]
        local_ms, tz_name = clock(inputs.get("timezone"))
        # Estimate current uptime rather than freezing ages at a cached snapshot.
        if uptime is not None and status_age is not None:
            uptime += max(0.0, status_age) * 1000
        current = (uptime is not None and status_age is not None and inputs["age_s"] is not None
                   and 0 <= status_age <= MONITORING_FRESH_S and 0 <= inputs["age_s"] <= MONITORING_FRESH_S
                   and inputs["age_s"] * 1000 <= uptime
                   and type(device_hash) is int and 0 <= device_hash <= 0xffffffff
                   and type(status_hash) is int and status_hash == device_hash and not inputs["delayed"])
        lights = ha_snapshot.get("lights") if isinstance(ha_snapshot, dict) and ha_snapshot.get("available") else None
        output = output_state(inputs["status"])
        zones = []
        for zone in inputs["zones"]:
            program, age = inputs["programs"].get(zone.get("zone"), (None, None))
            summary = zone_summary(zone, program, age, local_ms, match_light(zone, lights) if lights else None, uptime, output)
            if not current:
                summary["checks"] = [_check("monitoring", "unknown", "Current comparison unavailable", "Gateway monitoring is delayed or unavailable.")]
                summary["verdict"] = {"tone": "wait", "title": "Current comparison unavailable"}
            zones.append(summary)
        return {"zones": zones, "config_hash": device_hash, "time_zone": tz_name, "local_ms": local_ms,
                "home_assistant": lights is not None, "age_s": inputs["age_s"], "output": output,
                "programming": {"events": [{"zone": z, **e} for z, e in sorted(self.program_events.items())]},
                "monitoring": {"age_s": max(status_age, inputs["age_s"]) if status_age is not None and inputs["age_s"] is not None else None,
                               "status_age_s": status_age, "device_age_s": inputs["age_s"],
                               "delayed": inputs["delayed"] or not current}}

    def archive_poll_once(self):
        """Single collector step, also used during mixed-version rollout."""
        if time.monotonic() < self.next_poll or not self.upstream.acquire(blocking=False):
            return None
        try:
            now = time.monotonic()
            self.next_poll = now + 1
            wanted = self.track_programs or self.keep_programs or now < self.programs_wanted_until
            program_zone = self._program_zone(now) if wanted and now >= self.program_due else None
            if self.cache and now >= self.config_due:
                route, path = "config", "/api/config"
            elif self.cache and now >= self.timezone_due:
                route, path = "timezone", "/api/timezone"
            elif self.cache and now >= self.ketra_due:
                route, path = "ketra", "/api/ketra"
            elif self.cache and now >= self.ccx_status_due:
                route, path = "ccx_status", "/api/ccx/status"
            elif self.cache and now >= self.ccx_clock_due:
                route, path = "ccx_clock", "/api/ccx/clock"
            elif program_zone is not None:
                route, path = "program", "/api/program?" + urlencode({"zone": program_zone, "page": 0})
                with self.lock:
                    self.program_attempts[program_zone] = now
            elif self.snapshot_supported or now >= self.snapshot_retry_at:
                route = "snapshot"
                path = "/api/snapshot?" + urlencode({"after": self.cursor, "boot_id": self.boot_id or 0})
            else:
                route = ("status", "devices", "events")[self.legacy_index % 3]
                self.legacy_index += 1
                path = "/api/" + route
                if route == "events":
                    path += "?" + urlencode({"after": self.cursor, "boot_id": self.boot_id or 0})
            if route == "program":
                # A bounded wait: programming inspection must not hold the collector for minutes.
                code, ctype, raw = self.gateway.request(path, timeout=PROGRAM_TIMEOUT_S)
            else:
                code, ctype, raw = self.gateway.request(path)
            if route == "snapshot" and code in (404, 405):
                self.snapshot_supported = False
                self.snapshot_retry_at = now + 60
                return None
            if route == "config" and code != 200:
                self.config_due = now + max(30, getattr(self.gateway, "retry_after", 0))
                self.next_poll = now + max(1, getattr(self.gateway, "retry_after", 0))
                return None
            if route == "timezone" and code != 200:
                with self.lock:
                    if code in (404, 405):
                        self.cache["timezone"] = ({"unsupported": True}, now)
                    self.timezone_due = now + (300 if code in (404, 405) else max(30, getattr(self.gateway, "retry_after", 0)))
                    self.next_poll = now + max(1, getattr(self.gateway, "retry_after", 0))
                return None
            if route == "ketra" and code != 200:
                with self.lock:
                    if code in (404, 405):
                        self.cache["ketra"] = ({"unsupported": True}, now)
                    self.ketra_due = now + (300 if code in (404, 405) else max(30, getattr(self.gateway, "retry_after", 0)))
                    self.next_poll = now + max(1, getattr(self.gateway, "retry_after", 0))
                return None
            if route in ("ccx_status", "ccx_clock") and code != 200:
                with self.lock:
                    if code in (404, 405):
                        self.cache[route] = ({"unsupported": True}, now)
                    setattr(self, route + "_due", now + (300 if code in (404, 405) else max(30, getattr(self.gateway, "retry_after", 0))))
                    self.next_poll = now + max(1, getattr(self.gateway, "retry_after", 0))
                return None
            if route == "program" and code != 200:
                self.program_due = now + max(PROGRAM_SLOT_S, getattr(self.gateway, "retry_after", 0))
                self.next_poll = now + max(1, getattr(self.gateway, "retry_after", 0))
                return None
            if code != 200:
                raise ValueError(f"gateway {route} returned HTTP {code}")
            data = json.loads(raw)
            if not isinstance(data, dict):
                raise ValueError("invalid gateway response")
            if route == "timezone" and not isinstance(data.get("timezone"), str):
                raise ValueError("invalid gateway time zone")
            if route == "ketra" and not isinstance(data.get("zones"), list):
                raise ValueError("invalid gateway Ketra inventory")
            program = show_program(data) if route == "program" else None
            if route == "program" and program is None:
                raise ValueError("invalid gateway programming snapshot")
            events = data.get("events") if route == "snapshot" else data if route == "events" else None
            if events is not None and (not isinstance(events, dict) or not isinstance(events.get("events"), list)):
                raise ValueError("invalid gateway events")
            if route == "snapshot" and (events is None or not isinstance(data.get("status"), dict) or not isinstance(data.get("devices"), dict)):
                raise ValueError("invalid gateway snapshot")
            with self.lock:
                if route == "status":
                    self._anchor(data)
                if events is not None:
                    self._events(events, data["status"] if route == "snapshot" else None)
                if route == "snapshot":
                    self.snapshot_supported = True
                    for key in ("status", "devices"):
                        self.cache[key] = (data[key], now)
                elif route == "program":
                    self.zone_programs[program_zone] = (program, now)
                    # The dashboard reads the same snapshot without another gateway request.
                    self.programs[path] = (code, ctype, raw)
                    while len(self.programs) > 16:
                        self.programs.popitem(last=False)
                    self.program_due = now + PROGRAM_SLOT_S
                elif route != "events":
                    self.cache[route] = (data, now)
                if route == "timezone":
                    self.timezone_due = now + 30
                if route == "ketra":
                    self.ketra_due = now + 30
                if route in ("ccx_status", "ccx_clock"):
                    setattr(self, route + "_due", now + 30)
                if route == "config":
                    previous = self.program_generation if hasattr(self, "program_generation") else None
                    generation = (data.get("generation"), data.get("hash"))
                    if generation != previous:
                        self.programs.clear()
                        self.zone_programs.clear()
                        self.program_attempts.clear()
                    self.program_generation = generation
                    self.config_due = now + 30
                self.last_contact = time.time()
                self.last_error = None
                self.online = True
                self.failures = 0
                self.next_poll = now + 1
            if events is not None:
                self.archive.record(events)
            return events or data
        except (OSError, http.client.HTTPException, ValueError, TypeError) as exc:
            if route == "timezone":
                self.timezone_due = time.monotonic() + 30
                self.next_poll = time.monotonic() + 1
                LOG.warning("Optional time-zone snapshot deferred: %s", exc)
                return None
            if route == "ketra":
                self.ketra_due = time.monotonic() + 30
                self.next_poll = time.monotonic() + 1
                LOG.warning("Optional Ketra inventory snapshot deferred: %s", exc)
                return None
            if route in ("ccx_status", "ccx_clock"):
                setattr(self, route + "_due", time.monotonic() + 30)
                self.next_poll = time.monotonic() + 1
                LOG.warning("Optional CCX status snapshot deferred: %s", exc)
                return None
            if route == "config":
                self.config_due = time.monotonic() + 30
                self.next_poll = time.monotonic() + 1
                LOG.warning("Optional configuration snapshot deferred: %s", exc)
                return None
            if route == "program":
                self.program_due = time.monotonic() + PROGRAM_SLOT_S
                self.next_poll = time.monotonic() + 1
                LOG.warning("Show programming read deferred: %s", exc)
                return None
            with self.lock:
                self.failures += 1
                delay = max(min(30, 2 ** min(self.failures, 5)), getattr(self.gateway, "retry_after", 0))
                self.next_poll = time.monotonic() + delay
                self.last_error = f"{type(exc).__name__}: {exc}"
                self.online = False
            LOG.warning("Monitoring delayed; retrying in %s seconds: %s", delay, exc)
            return None
        finally:
            self.upstream.release()

    def run_event_archive(self):
        while not self.stop.is_set():
            self.archive_poll_once()
            self.stop.wait(max(0.1, self.next_poll - time.monotonic()))

    def proxy(self, route, query="", body=None, content_type=None):
        method, base = ROUTES[route]
        if route == "sidecar_status":
            return self.sidecar.status()
        if route == "sidecar_update":
            return self.sidecar.upload(body)
        params = dict(query)
        if route == "events":
            after = bounded_int(params.get("after", "0"), "event cursor")
            boot = params.get("boot_id")
            with self.lock:
                # A cursor from an old boot must be rewound at the cache, never upstream.
                reset = boot is not None and str(self.boot_id) != boot
                if reset or after > self.cursor:
                    after = 0
                oldest = self.events[0]["id"] if self.events else self.cursor + 1
                selected = [e for e in self.events if e["id"] > after]
                previous, lost = after, 0
                for event in selected:
                    lost += max(0, event["id"] - previous - 1)
                    previous = event["id"]
                return self.result({"boot_id": self.boot_id, "reset": reset, "after": after, "next": self.cursor + 1,
                                    "oldest": oldest, "lost": lost, "boot_epoch_ms": self.boot_epoch_ms,
                                    "events": selected})
        if route in ("status", "devices", "config", "timezone", "ketra", "ccx_status", "ccx_clock"):
            with self.lock:
                entry = self.cache.get(route)
                if entry is None:
                    return self.result({"error": "Monitoring is waiting for its first snapshot"}, 503)
                data, at = entry
                data = dict(data)
                data["monitoring"] = {"age_s": max(0, time.monotonic() - at),
                                      "delayed": bool(self.last_error), "error": self.last_error}
                return self.result(data)
        if route == "program":
            zone = bounded_int(params.get("zone", "0"), "zone", 65535)
            page = bounded_int(params.get("page", "0"), "page", 100000)
            refresh = params.get("refresh", "0")
            if refresh not in ("0", "1"):
                raise ValueError("invalid refresh flag")
            base += "?" + urlencode({"zone": zone, "page": page})
            with self.lock:
                if refresh != "1" and base in self.programs:
                    return self.programs[base]
        # Never accumulate a queue of browser work behind a slow operation.
        if route not in SAFETY_ROUTES and time.monotonic() < self.next_poll and self.last_error:
            return self.result({"error": "Monitoring backoff active; try again later"}, 503)
        if not self.upstream.acquire(blocking=False):
            return self.result({"error": "Gateway collector busy; try again later"}, 503)
        try:
            result = self.gateway.request(base, method, body, content_type)
            with self.lock:
                if route == "program" and result[0] == 200:
                    self.programs[base] = result
                    while len(self.programs) > 16:
                        self.programs.popitem(last=False)
                if route == "timezone_put" and result[0] == 200:
                    self.timezone_due = 0
                if route == "ketra_put" and result[0] == 200:
                    self.ketra_due = 0
                if route in ("config_put", "update") and result[0] == 202:
                    self.programs.clear()
                    self.config_due = 0
                if (route, result[0]) in (("power_put", 200), ("safety_clear", 202)):
                    # Show the gateway's new protection state on the next collector step.
                    self.next_poll = 0
            return result
        finally:
            self.upstream.release()


def _mqtt_string(value):
    data = value if isinstance(value, bytes) else value.encode()
    if len(data) > 0xffff:
        raise ValueError("MQTT string too long")
    return len(data).to_bytes(2, "big") + data


def _mqtt_packet(header, body):
    length, encoded = len(body), bytearray()
    if length > 268_435_455:
        raise ValueError("MQTT packet too long")
    while True:
        length, digit = divmod(length, 128)
        encoded.append(digit | (0x80 if length else 0))
        if not length:
            return bytes([header]) + bytes(encoded) + body


class MqttClient:
    """Minimal MQTT 3.1.1 client with bounded QoS 0 packet reception."""
    def __init__(self, host, port, username, password, client_id, will_topic, keepalive=60, timeout=10):
        self.host, self.port, self.username, self.password = host, port, username, password
        self.client_id, self.will_topic, self.keepalive, self.timeout = client_id, will_topic, keepalive, timeout
        self.sock, self.last_send = None, 0.0
        self.incoming, self.packet_id = bytearray(), 0

    def connect(self):
        flags = 0x02 | 0x04 | 0x20  # clean session, will flag, retained will (QoS 0)
        payload = _mqtt_string(self.client_id) + _mqtt_string(self.will_topic) + _mqtt_string(b"offline")
        if self.username:
            flags |= 0x80
            payload += _mqtt_string(self.username)
            if self.password:
                flags |= 0x40
                payload += _mqtt_string(self.password)
        header = _mqtt_string(b"MQTT") + bytes([4, flags]) + self.keepalive.to_bytes(2, "big")
        sock = socket.create_connection((self.host, self.port), timeout=self.timeout)
        try:
            sock.sendall(_mqtt_packet(0x10, header + payload))
            ack = b""
            while len(ack) < 4:
                chunk = sock.recv(4 - len(ack))
                if not chunk:
                    raise ConnectionError("MQTT broker closed the connection")
                ack += chunk
            if ack[:2] != b"\x20\x02" or ack[3] != 0:
                raise ConnectionError(f"MQTT broker refused the connection (code {ack[3]})")
        except BaseException:
            sock.close()
            raise
        self.sock, self.last_send = sock, time.monotonic()
        return self

    def _send(self, packet):
        self.sock.sendall(packet)
        self.last_send = time.monotonic()

    def publish(self, topic, payload, retain=False):
        data = payload if isinstance(payload, bytes) else payload.encode()
        self._send(_mqtt_packet(0x31 if retain else 0x30, _mqtt_string(topic) + data))

    def subscribe(self, topic):
        self.packet_id = self.packet_id % 65535 + 1
        self._send(_mqtt_packet(0x82, self.packet_id.to_bytes(2, "big") + _mqtt_string(topic) + b"\x00"))

    def service(self):
        """Return complete (topic, payload, retained) publishes; preserve partial packets."""
        if time.monotonic() - self.last_send >= self.keepalive / 2:
            self._send(b"\xc0\x00")
        while select.select([self.sock], [], [], 0)[0]:
            block = self.sock.recv(4096)
            if not block:
                raise ConnectionError("MQTT broker closed the connection")
            self.incoming.extend(block)
            if len(self.incoming) > 65541:
                raise ValueError("MQTT packet exceeds size limit")
        messages = []
        while len(self.incoming) >= 2:
            remaining, multiplier, index = 0, 1, 1
            while True:
                if index >= len(self.incoming): return messages
                digit = self.incoming[index]
                remaining += (digit & 127) * multiplier
                index += 1
                if not digit & 128: break
                if index > 4: raise ValueError("invalid MQTT remaining length")
                multiplier *= 128
            if remaining > 65536: raise ValueError("MQTT packet exceeds size limit")
            if len(self.incoming) < index + remaining: break
            header = self.incoming[0]
            body = bytes(self.incoming[index:index + remaining])
            del self.incoming[:index + remaining]
            if header >> 4 == 3:
                if header & 0x06 or len(body) < 2: raise ValueError("unsupported MQTT publish")
                length = int.from_bytes(body[:2], "big")
                if not length or length + 2 > len(body): raise ValueError("invalid MQTT topic")
                try: topic = body[2:2 + length].decode("utf-8")
                except UnicodeDecodeError: raise ValueError("invalid MQTT topic") from None
                messages.append((topic, body[2 + length:], bool(header & 1)))
            elif header >> 4 == 9 and (len(body) < 3 or any(code != 0 for code in body[2:])):
                raise ConnectionError("MQTT broker rejected a QoS 0 subscription")
        return messages

    def close(self):
        if self.sock:
            try: self._send(b"\xe0\x00")
            except OSError: pass
            self.sock.close()
            self.sock = None


def supervisor_mqtt(token, host="supervisor", timeout=6):
    """Broker settings the Supervisor provides to apps that declare the mqtt service."""
    conn = http.client.HTTPConnection(host, timeout=timeout)
    try:
        conn.request("GET", "/services/mqtt", headers={"Authorization": "Bearer " + token, "Accept": "application/json"})
        response = conn.getresponse()
        raw = response.read(65537)
    finally:
        conn.close()
    if response.status != 200 or len(raw) > 65536:
        raise ConnectionError(f"no MQTT broker is available (Supervisor HTTP {response.status})")
    body = json.loads(raw)
    data = body.get("data") if isinstance(body, dict) else None
    if not isinstance(data, dict) or not isinstance(data.get("host"), str):
        raise ConnectionError("Supervisor returned no MQTT broker")
    if data.get("ssl"):
        raise ConnectionError("TLS MQTT brokers are not supported")
    port = data.get("port", 1883)
    return {"host": data["host"], "port": port if type(port) is int and 0 < port < 65536 else 1883,
            "username": data.get("username") if isinstance(data.get("username"), str) else None,
            "password": data.get("password") if isinstance(data.get("password"), str) else None}


SHOW_SENSORS = (
    # key, name, unit, icon, display precision
    ("active_show", "Active show", None, "mdi:weather-sunset", None),
    ("target_cct", "Show target color temperature", "K", "mdi:sun-thermometer-outline", 0),
    ("requested_cct", "Requested color temperature", "K", "mdi:thermometer-lines", 0),
    ("target_brightness", "Show target brightness", "%", "mdi:brightness-percent", 1),
    ("requested_brightness", "Requested brightness", "%", "mdi:brightness-6", 1),
    ("confirmed_brightness", "Confirmed brightness", "%", "mdi:check-circle-outline", 1),
)


GATEWAY_SENSORS = (
    # key, name, icon
    ("lighting_output", "Lighting output", "mdi:lightbulb-on-outline"),
    ("zigbee_member_link", "Optional Zigbee UART monitor", "mdi:zigbee"),
)
# Read-only UART claims worth seeing in Home Assistant; none is identity or RF evidence.
ZIGBEE_LINK_ATTRIBUTES = ("state", "radio", "role", "role_verified_claim", "boot_id", "build_elf_sha256",
                          "requests", "valid_responses", "rejected_responses", "timeouts", "last_response_age_ms",
                          "identity_authenticated", "rf_membership_verified")


RESET_REASONS = ("unknown", "power_on", "external", "software", "panic", "interrupt_watchdog", "task_watchdog", "watchdog",
                 "deep_sleep", "brownout", "sdio", "usb", "jtag", "efuse", "power_glitch", "cpu_lockup")
THREAD_ROLES = ("disabled", "detached", "child", "router", "leader")
HEALTH_INTERVAL_S = 60
HEALTH_DEVICES = {
    # group: (device name, model); the gateway group joins the existing gateway device
    "gateway": ("CCX Bridge Gateway", "C6 bridge gateway"),
    "endpoint": ("CCX Bridge CCX endpoint", "Thread endpoint"),
    "sniffer": ("CCX Bridge CCX sniffer", "Passive CCX sniffer"),
    "zigbee": ("CCX Bridge Zigbee node", "Zigbee end device"),
    "cca": ("CCX Bridge CCA node", "CCA shade radio"),
}
# Kinds: count restarts from zero with its board (total_increasing); gauge, bytes and ms are measurements;
# uptime is milliseconds reported as seconds; reset, role, text, online and present are states without statistics.
HEALTH_KINDS = {
    "count": {"state_class": "total_increasing"},
    "gauge": {"state_class": "measurement"},
    "bytes": {"state_class": "measurement", "unit_of_measurement": "B", "device_class": "data_size"},
    "ms": {"state_class": "measurement", "unit_of_measurement": "ms", "device_class": "duration"},
    "uptime": {"state_class": "measurement", "unit_of_measurement": "s", "device_class": "duration"},
    "reset": {}, "role": {}, "text": {}, "online": {}, "present": {},
}
HEALTH_SENSORS = (
    # group, key, name, path into /api/status, kind
    ("gateway", "uptime", "Uptime", "gateway_uptime_ms", "uptime"),
    ("gateway", "reset_reason", "Last reset", "diagnostics.reset_reason", "reset"),
    ("gateway", "heap_free", "Free heap", "diagnostics.heap_free", "bytes"),
    ("gateway", "heap_largest", "Largest free heap block", "diagnostics.heap_largest", "bytes"),
    ("gateway", "heap_min", "Lowest free heap", "diagnostics.heap_min", "bytes"),
    ("gateway", "network_disconnects", "Network disconnects", "diagnostics.wifi_disconnects", "count"),
    ("gateway", "n4_failures", "N4 connection failures", "diagnostics.wss_failures", "count"),
    ("gateway", "socket_failures", "Socket failures", "diagnostics.socket_failures", "count"),
    ("gateway", "delivery_failed", "Commands not delivered", "diagnostics.delivery_failed", "count"),
    ("gateway", "acceptance_p95", "Command acceptance p95", "diagnostics.acceptance_p95_ms", "ms"),
    ("endpoint", "uptime", "Uptime", "endpoint_health.uptime_ms", "uptime"),
    ("endpoint", "reset_reason", "Last reset", "endpoint_health.reset_reason", "reset"),
    ("endpoint", "thread_role", "Thread role", "thread_role", "role"),
    ("endpoint", "safety_phase", "Safety phase", "endpoint_safety.phase", "text"),
    ("endpoint", "safety_faults", "Safety faults", "endpoint_safety.faults", "gauge"),
    ("endpoint", "thread_routers", "Thread routers heard", "endpoint_safety.router_count", "gauge"),
    ("endpoint", "tx_blocked", "Transmissions blocked", "endpoint_safety.tx_blocked", "count"),
    ("endpoint", "heap_min", "Lowest free heap", "endpoint_health.heap_min", "bytes"),
    ("endpoint", "commands", "Commands received", "endpoint_cmd_frames", "count"),
    ("endpoint", "commands_lost", "Commands lost on the link", "endpoint_cmd_lost", "count"),
    ("endpoint", "link_crc_errors", "Link CRC errors at the gateway", "uart_crc_errors", "count"),
    ("endpoint", "link_framing_errors", "Link framing errors at the gateway", "uart_framing_errors", "count"),
    ("endpoint", "link_overflows", "Link overflows at the gateway", "uart_overflows", "count"),
    ("endpoint", "rx_crc_errors", "Link CRC errors at the endpoint", "endpoint_health.link_rx_crc", "count"),
    ("endpoint", "rx_framing_errors", "Link framing errors at the endpoint", "endpoint_health.link_rx_framing", "count"),
    ("endpoint", "tx_drops", "Frames dropped before sending", "endpoint_health.tx_drops", "count"),
    ("endpoint", "clock_unanswered", "Clock requests unanswered", "endpoint_clock.unanswered", "count"),
    ("sniffer", "link", "Link", "passive_touchbar.online", "online"),
    ("sniffer", "uptime", "Uptime", "passive_touchbar.sidecar_health.uptime_ms", "uptime"),
    ("sniffer", "reset_reason", "Last reset", "passive_touchbar.sidecar_health.reset_reason", "reset"),
    ("sniffer", "heap_min", "Lowest free heap", "passive_touchbar.sidecar_health.heap_min", "bytes"),
    ("sniffer", "frames", "UART frames received", "passive_touchbar.wire_frames", "count"),
    ("sniffer", "crc_errors", "Link CRC errors at the gateway", "passive_touchbar.bad_crc", "count"),
    ("sniffer", "stream_errors", "Link stream errors at the gateway", "passive_touchbar.stream_errors", "count"),
    ("sniffer", "rejected_hellos", "HELLOs rejected", "passive_touchbar.hello_rejected", "count"),
    ("sniffer", "radio_drops", "Radio frames dropped", "passive_touchbar.b1_rx_drops", "count"),
    ("sniffer", "uart_drops", "Frames dropped before sending", "passive_touchbar.b1_uart_drops", "count"),
    ("sniffer", "decrypt_failures", "Decrypt failures", "passive_touchbar.b1_decrypt_failures", "count"),
    ("zigbee", "uptime", "Uptime", "zigbee_node_health.uptime_ms", "uptime"),
    ("zigbee", "reset_reason", "Last reset", "zigbee_node_health.reset_reason", "reset"),
    ("zigbee", "heap_min", "Lowest free heap", "zigbee_node_health.heap_min", "bytes"),
    ("zigbee", "restarts", "Restarts seen by the gateway", "zigbee_link.restart_count", "count"),
    ("zigbee", "link_crc_errors", "Link CRC errors at the gateway", "direct_zigbee.crc_errors", "count"),
    ("zigbee", "protocol_errors", "Protocol errors", "zigbee_node_health.protocol_errors", "count"),
    ("zigbee", "lamps_resolved", "Lamps resolved", "direct_routing.resolved", "gauge"),
    ("zigbee", "lamps_unreachable", "Lamps unreachable", "direct_routing.unreachable", "gauge"),
    ("zigbee", "external_changes", "Lamp changes made elsewhere", "direct_routing.external_changes", "count"),
    # The gateway's "cca" summary (gateway firmware with the CCA restart log); health fields are
    # null until the node's current boot answers its health request.
    ("cca", "link", "Link", "cca.online", "online"),
    ("cca", "uptime", "Uptime", "cca.uptime_ms", "uptime"),
    ("cca", "reset_reason", "Last reset", "cca.reset_reason", "reset"),
    ("cca", "heap_min", "Lowest free heap", "cca.heap_min", "bytes"),
    ("cca", "reads_failed", "Link reads failed at the gateway", "cca.reads_failed", "count"),
    ("cca", "restarts", "Restarts seen by the gateway", "cca.restarts", "count"),
    ("cca", "radio", "Radio", "cca.radio_present", "present"),
)


def health_value(status, path, kind):
    """One health reading from /api/status, or None when the gateway does not report it.

    A block that carries "present": false holds no reading, and the Thread role is the last
    HELLO's, so it counts only while the endpoint is online.
    """
    node = status
    for part in path.split("."):
        if not isinstance(node, dict) or node.get("present") is False:
            return None
        node = node.get(part)
    if kind == "online":
        return ("online" if node else "offline") if type(node) is bool else None
    if kind == "present":
        return ("present" if node else "absent") if type(node) is bool else None
    if kind == "text":
        return clean_text(node, 32)
    if type(node) is not int or not 0 <= node < 2 ** 53:
        return None
    if kind == "reset":
        return RESET_REASONS[node] if node < len(RESET_REASONS) else f"code_{node}"
    if kind == "role":
        if status.get("endpoint_online") is not True:
            return None
        return THREAD_ROLES[node] if node < len(THREAD_ROLES) else f"code_{node}"
    return node // 1000 if kind == "uptime" else node


def health_state(status):
    """Every health sensor's value by "<group>_<key>"; None where the gateway reports nothing."""
    if not isinstance(status, dict):
        return {}
    return {f"{group}_{key}": health_value(status, path, kind) for group, key, _, path, kind in HEALTH_SENSORS}


def gateway_state(status):
    """Gateway-wide sensor values: which output the bridge drives and whether the Zigbee member answers."""
    output = output_state(status) if isinstance(status, dict) else None
    if output is None:
        lighting = None
    elif output["backend"] == "direct_zigbee":
        lighting = "direct_zigbee" if output["admitted"] else "direct_zigbee_held"
    elif output["fallback"]:
        lighting = "n4_fallback"
    else:
        lighting = output["backend"]
    link = status.get("zigbee_uart") if isinstance(status, dict) and isinstance(status.get("zigbee_uart"), dict) else {}
    direct = status.get("direct_zigbee") if isinstance(status, dict) and isinstance(status.get("direct_zigbee"), dict) else {}
    selector = status.get("backend") if isinstance(status, dict) and isinstance(status.get("backend"), dict) else {}
    routing = status.get("direct_routing") if isinstance(status, dict) and isinstance(status.get("direct_routing"), dict) else {}
    return {"lighting_output": lighting,
            "zigbee_member_link": zigbee_link_state(status) if isinstance(status, dict) else None,
            "attributes": {"output_admitted": output["admitted"] if output else None,
                           "output_reason": output["reason"] if output else None,
                           "direct_zigbee": {k: direct[k] for k in ("qualified_for_deployment", "security_continuity_ready",
                                                                    "authenticated_readback_ready", "endpoint_cache_epoch_ready",
                                                                    "hello_online") if type(direct.get(k)) is bool},
                           "zigbee_member": {k: link[k] for k in ZIGBEE_LINK_ATTRIBUTES
                                             if type(link.get(k)) in (bool, int) or isinstance(link.get(k), str) and len(link[k]) <= 64},
                           "backend_mode": clean_text(selector.get("mode"), 16),
                           "backend_phase": clean_text(selector.get("phase"), 16),
                           "backend_switches": selector.get("switches") if type(selector.get("switches")) is int else None,
                           "backend_hold_reason": clean_text(selector.get("hold_reason"), 32),
                           "backend_output_owner": clean_text(selector.get("output_owner"), 16),
                           "backend_admission": clean_text(selector.get("admission"), 32),
                           "direct_routing": {k: routing[k] for k in BACKEND_ATTRIBUTES
                                              if type(routing.get(k)) in (bool, int) or isinstance(routing.get(k), str) and len(routing[k]) <= 32},
                           "zigbee_node": zigbee_node_state(routing)}}


def zigbee_node_state(routing):
    """The gateway-hosted node session (arming) and firmware transfer, when reported."""
    arming = routing.get("arming") if isinstance(routing.get("arming"), dict) else {}
    firmware = routing.get("firmware") if isinstance(routing.get("firmware"), dict) else {}
    state = {"arming": clean_text(arming.get("state"), 24), "enrolled": arming.get("enrolled") if type(arming.get("enrolled")) is bool else None,
             "node_resets": arming.get("node_resets") if type(arming.get("node_resets")) is int else None,
             "firmware_transfer": clean_text(firmware.get("transfer"), 16)}
    return {k: v for k, v in state.items() if v is not None} or None


class ShowSensors:
    """Per-zone Natural Show diagnostics, published to Home Assistant through MQTT discovery.

    The target is the show evaluated with the endpoint's arithmetic in the gateway's
    time zone when available. Requested values are what the bridge last sent to N4; N4 confirms brightness only.
    """
    PREFIX = "ccx_bridge"
    AVAILABILITY = PREFIX + "/status"

    def __init__(self, panel, ha, connect, now=None):
        self.panel, self.ha, self.connect = panel, ha, connect
        self.now = now or (lambda tz: datetime.now(tz))
        self.client, self.retry_at, self.failures = None, 0.0, 0
        self.discovered, self.published, self.available = {}, {}, None
        self.fallback_due = 0.0
        self.health_due = 0.0
        self.stop = threading.Event()

    FALLBACK_TOPIC = PREFIX + "/n4_fallback/state"

    def publish_fallback(self):
        """binary_sensor "CCX Bridge N4 fallback active": on while the app, not the gateway, drives the lamps.

        The shared availability topic goes offline exactly when the gateway does, so this
        sensor expires on its own instead and is refreshed every minute.
        """
        fallback = getattr(self.panel, "fallback", None)
        if fallback is None:
            return
        if "fallback" not in self.discovered:
            config = {"name": "N4 fallback active", "unique_id": f"{self.PREFIX}_n4_fallback_active", "state_topic": self.FALLBACK_TOPIC,
                      "value_template": "{{ value_json.active }}", "device_class": "problem", "expire_after": 180,
                      "json_attributes_topic": self.FALLBACK_TOPIC, "json_attributes_template": "{{ value_json.attributes | tojson }}",
                      "device": {"identifiers": [f"{self.PREFIX}_app"], "name": "CCX Bridge", "manufacturer": "CCX Bridge",
                                 "model": "Home Assistant app"},
                      "origin": {"name": "CCX Bridge", "support_url": "https://github.com/thetimetraveler/c6-live-bridge"}}
            self.client.publish(f"homeassistant/binary_sensor/{self.PREFIX}_app/n4_fallback_active/config",
                                json.dumps(config, separators=(",", ":")), retain=True)
            self.discovered["fallback"] = True
        status = fallback.status()
        since = datetime.fromtimestamp(status["since"], timezone.utc).isoformat(timespec="seconds") if status["since"] else None
        payload = json.dumps({"active": "ON" if status["engaged"] else "OFF",
                              "attributes": {"mode": status["mode"], "since": since, "reason": status["reason"],
                                             "not_engaging": status["blocked"], "n4_reachable": status["n4"]["reachable"],
                                             "zones": [z["name"] for z in status["zones"]]}},
                             separators=(",", ":"), sort_keys=True)
        if self.published.get("fallback") != payload or time.monotonic() >= self.fallback_due:
            self.client.publish(self.FALLBACK_TOPIC, payload, retain=True)
            self.published["fallback"] = payload
            self.fallback_due = time.monotonic() + 60

    def local_ms(self, gateway_zone=None):
        return show_clock(gateway_zone, self.ha.time_zone, self.now)

    def discovery(self, zone_id, zone):
        state_topic = f"{self.PREFIX}/zone/{zone_id}/state"
        name = clean_text(zone.get("name"), 64) or f"Zone {zone_id}"
        device = {"identifiers": [f"{self.PREFIX}_zone_{zone_id}"], "name": f"CCX Bridge {name}",
                  "manufacturer": "CCX Bridge", "model": "Bridged A20 zone"}
        if type(zone.get("serial")) is int:
            device["serial_number"] = str(zone["serial"])
        for key, label, unit, icon, precision in SHOW_SENSORS:
            config = {"name": label, "unique_id": f"{self.PREFIX}_{zone_id}_{key}", "state_topic": state_topic,
                      "value_template": "{{ value_json.%s }}" % key, "availability_topic": self.AVAILABILITY,
                      "icon": icon, "device": device,
                      "origin": {"name": "CCX Bridge", "support_url": "https://github.com/thetimetraveler/c6-live-bridge"}}
            if unit:
                config.update(unit_of_measurement=unit, state_class="measurement", suggested_display_precision=precision)
            if key == "active_show":
                config.update(json_attributes_topic=state_topic, json_attributes_template="{{ value_json.attributes | tojson }}")
            yield f"homeassistant/sensor/{self.PREFIX}_{zone_id}/{key}/config", json.dumps(config, separators=(",", ":"))

    def gateway_discovery(self):
        state_topic = f"{self.PREFIX}/gateway/state"
        device = {"identifiers": [f"{self.PREFIX}_gateway"], "name": "CCX Bridge Gateway",
                  "manufacturer": "CCX Bridge", "model": "C6 bridge gateway"}
        for key, label, icon in GATEWAY_SENSORS:
            config = {"name": label, "unique_id": f"{self.PREFIX}_gateway_{key}", "state_topic": state_topic,
                      "value_template": "{{ value_json.%s }}" % key, "availability_topic": self.AVAILABILITY,
                      "icon": icon, "device": device, "entity_category": "diagnostic",
                      "json_attributes_topic": state_topic, "json_attributes_template": "{{ value_json.attributes | tojson }}",
                      "origin": {"name": "CCX Bridge", "support_url": "https://github.com/thetimetraveler/c6-live-bridge"}}
            yield f"homeassistant/sensor/{self.PREFIX}_gateway/{key}/config", json.dumps(config, separators=(",", ":"))

    HEALTH_TOPIC = PREFIX + "/health/state"

    def health_discovery(self, group, key, name, kind):
        device_name, model = HEALTH_DEVICES[group]
        device = {"identifiers": [f"{self.PREFIX}_{group}"], "name": device_name, "manufacturer": "CCX Bridge", "model": model}
        if group != "gateway":
            device["via_device"] = f"{self.PREFIX}_gateway"
        config = {"name": name, "unique_id": f"{self.PREFIX}_health_{group}_{key}", "state_topic": self.HEALTH_TOPIC,
                  "value_template": "{{ value_json.%s_%s }}" % (group, key), "availability_topic": self.AVAILABILITY,
                  "entity_category": "diagnostic", "device": device,
                  "origin": {"name": "CCX Bridge", "support_url": "https://github.com/thetimetraveler/c6-live-bridge"}}
        config.update(HEALTH_KINDS[kind])
        return f"homeassistant/sensor/{self.PREFIX}_health_{group}/{key}/config", json.dumps(config, separators=(",", ":"))

    def publish_health(self, status):
        """Link and board health as sensors, so Home Assistant keeps their history.

        A sensor is announced the first time the gateway reports its value, so an older gateway
        shows fewer sensors. A Zigbee restart sensor is also announced when an older gateway
        reports only the reset diagnostic. Missing values are sent as null. Values are sent at
        most once a minute.
        """
        values = health_state(status)
        if not values:
            return
        known = self.discovered.setdefault("health", set())
        announced = False
        for group, key, name, _, kind in HEALTH_SENSORS:
            ident = f"{group}_{key}"
            legacy_restart = ident == "zigbee_restarts" and health_value(status, "direct_routing.arming.node_resets", "count") is not None
            if (values[ident] is not None or legacy_restart) and ident not in known:
                self.client.publish(*self.health_discovery(group, key, name, kind), retain=True)
                known.add(ident)
                announced = True
        payload = json.dumps(values, separators=(",", ":"), sort_keys=True)
        # Clear a retained health value after an app restart even if this gateway
        # reports none of the health fields (for example, older firmware).
        if self.published.get("health") == payload:
            return
        if announced or time.monotonic() >= self.health_due:
            self.client.publish(self.HEALTH_TOPIC, payload, retain=True)
            self.published["health"] = payload
            self.health_due = time.monotonic() + HEALTH_INTERVAL_S

    def remove(self, zone_id):
        for key, *_ in SHOW_SENSORS:
            self.client.publish(f"homeassistant/sensor/{self.PREFIX}_{zone_id}/{key}/config", b"", retain=True)
        self.client.publish(f"{self.PREFIX}/zone/{zone_id}/state", b"", retain=True)

    def publish(self):
        self.publish_fallback()
        inputs = self.panel.show_inputs()
        available = inputs["age_s"] is not None and inputs["age_s"] <= SNAPSHOT_STALE_S
        local_ms, tz_name = self.local_ms(inputs.get("timezone"))
        output = output_state(inputs["status"])
        if "gateway" not in self.discovered:
            for topic, config in self.gateway_discovery():
                self.client.publish(topic, config, retain=True)
            self.discovered["gateway"] = True
        gateway = json.dumps(gateway_state(inputs["status"]), separators=(",", ":"), sort_keys=True)
        if self.published.get("gateway") != gateway:
            self.client.publish(f"{self.PREFIX}/gateway/state", gateway, retain=True)
            self.published["gateway"] = gateway
        self.publish_health(inputs["status"])
        zones = {}
        for zone in inputs["zones"]:
            if type(zone.get("zone_id")) is int and zone["zone_id"] > 0 and type(zone.get("serial")) is int and zone["serial"] > 0:
                zones[zone["zone_id"]] = zone
        for zone_id in [z for z in self.discovered if z not in ("gateway", "fallback", "health") and z not in zones]:
            self.remove(zone_id)
            del self.discovered[zone_id]
            self.published.pop(zone_id, None)
        for zone_id, zone in zones.items():
            signature = json.dumps([zone.get("name"), zone.get("serial")])
            if self.discovered.get(zone_id) != signature:
                for topic, config in self.discovery(zone_id, zone):
                    self.client.publish(topic, config, retain=True)
                self.discovered[zone_id] = signature
            program, age = inputs["programs"].get(zone.get("zone"), (None, None))
            state = zone_show_state(zone, program, age, local_ms)
            state["attributes"]["time_zone"] = tz_name
            # Requested values are what Lutron asked the bridge for; while output is held they were not sent.
            state["attributes"].update(output_backend=output["backend"], output_held=not output["admitted"])
            payload = json.dumps(state, separators=(",", ":"), sort_keys=True)
            if self.published.get(zone_id) != payload:
                self.client.publish(f"{self.PREFIX}/zone/{zone_id}/state", payload, retain=True)
                self.published[zone_id] = payload
        if available != self.available:
            self.client.publish(self.AVAILABILITY, "online" if available else "offline", retain=True)
            self.available = available

    def step(self):
        if self.client is None:
            if time.monotonic() < self.retry_at:
                return
            try:
                self.client = self.connect()
                self.discovered, self.published, self.available = {}, {}, None
                self.failures = 0
                self.panel.track_programs = True  # programming reads only while someone consumes them
                LOG.info("Show sensors connected to MQTT")
            except (OSError, ConnectionError, ValueError, http.client.HTTPException) as exc:
                self.failures += 1
                self.retry_at = time.monotonic() + min(300, 15 * 2 ** min(self.failures, 4))
                if self.failures == 1 or self.failures % 10 == 0:
                    LOG.warning("Show sensors waiting for MQTT: %s", exc)
                return
        try:
            self.publish()
            self.client.service()
        except (OSError, ConnectionError, ValueError) as exc:
            LOG.warning("Show sensors lost MQTT; reconnecting: %s", exc)
            self.client.close()
            self.client, self.retry_at = None, time.monotonic() + 5
            self.panel.track_programs = False

    def run(self, interval=5):
        while not self.stop.is_set():
            self.step()
            self.stop.wait(interval)

    def close(self):
        self.stop.set()
        if self.client:
            try: self.client.publish(self.AVAILABILITY, "offline", retain=True)
            except OSError: pass
            self.client.close()
            self.client = None


class Server(ThreadingHTTPServer):
    daemon_threads = True
    def __init__(self, address, panel, ha=None, ccx=None):
        self.panel = panel
        self.ha = ha or HomeAssistant("", [])
        self.ccx = ccx
        self.cca = getattr(panel, "cca", None)
        self.html = Path(__file__).with_name("index.html").read_bytes()
        super().__init__(address, Handler)


class Handler(BaseHTTPRequestHandler):
    server_version = "C6Management/0.1"
    def setup(self):
        super().setup()
        self.connection.settimeout(12)

    def authenticated(self):
        return self.client_address[0] == "172.30.32.2"

    def send(self, code, body, content_type="application/json"):
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy", "default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; frame-ancestors 'self'")
        self.end_headers()
        self.wfile.write(body)

    def reply(self, code, value):
        self.send(code, json.dumps(value, separators=(",", ":")).encode())

    def authorized(self):
        if not self.authenticated():
            self.reply(403, {"error": "Home Assistant ingress required"})
            return False
        return True

    def do_GET(self):
        if not self.authorized(): return
        if self.path in ("/", "/index.html"):
            return self.send(200, self.server.html, "text/html; charset=utf-8")
        if self.path in ("/cca.js", "/live.js", "/cca-decoder.js"):
            try: return self.send(200, Path(__file__).with_name(self.path[1:]).read_bytes(), "text/javascript; charset=utf-8")
            except OSError: return self.reply(404, {"error": "unknown endpoint"})
        parts = urlsplit(self.path)
        if parts.path in ("/api/cca/capabilities", "/api/cca/status", "/api/cca/events", "/api/cca/config", "/api/cca/node-update"):
            cca = getattr(self.server, "cca", None)
            if cca is None: return self.reply(503, {"error": "CCA service unavailable"})
            try:
                query = parse_qsl(parts.query, keep_blank_values=True, max_num_fields=2)
                if parts.fragment or len(dict(query)) != len(query): raise ValueError("invalid query")
                if parts.path == "/api/cca/events":
                    if any(k not in ("after", "boot_id") for k, _ in query): raise ValueError("invalid query")
                    params = dict(query)
                    after = bounded_int(params.get("after", "0"), "CCA event cursor")
                    boot = bounded_int(params["boot_id"], "CCA boot ID") if "boot_id" in params else None
                    return self.reply(200, cca.read_events(after, boot))
                if query: raise ValueError("invalid query")
                if parts.path.endswith("/node-update"):
                    snapshot = cca.status_snapshot()
                    node = (snapshot.get("status") or {}).get("node_update")
                    value = dict(node) if isinstance(node, dict) else {"supported": False}
                    value["status_age_s"] = snapshot.get("status_age_s")
                    value["node_upload"] = snapshot.get("node_upload")
                    return self.reply(200, value)
                value = (cca.capabilities_snapshot() if parts.path.endswith("capabilities") else
                         cca.status_snapshot() if parts.path.endswith("status") else cca.get_config())
                return self.reply(200, value)
            except ValueError as exc: return self.reply(400, {"error": str(exc)})
        if parts.path == "/api/ha":
            if parts.query or parts.fragment: return self.reply(404, {"error": "unknown endpoint"})
            return self.reply(200, self.server.ha.snapshot())
        if parts.path == "/api/zones":
            if parts.query or parts.fragment: return self.reply(404, {"error": "unknown endpoint"})
            ha = self.server.ha
            snapshot = ha.snapshot()
            view = self.server.panel.zone_summaries(snapshot, lambda gz: show_clock(gz, ha.time_zone, datetime.now))
            lights = snapshot.get("lights") if isinstance(snapshot, dict) and snapshot.get("available") else None
            return self.reply(200, fallback_zones(view, fallback_status(self.server.panel), lights))
        if parts.path == "/api/n4":
            if parts.query or parts.fragment: return self.reply(404, {"error": "unknown endpoint"})
            return self.reply(200, fallback_status(self.server.panel))
        route = {"/api/status": "status", "/api/devices": "devices", "/api/config": "config", "/api/timezone": "timezone",
                 "/api/ketra": "ketra", "/api/ketra/native": "native", "/api/ccx/status": "ccx_status",
                 "/api/ccx/clock": "ccx_clock", "/api/ccx/rules": "ccx_rules", "/api/ccx/events": "ccx_events",
                 "/api/sidecar/status": "sidecar_status"}.get(parts.path)
        if parts.path == "/api/events": route = "events"
        if parts.path == "/api/program": route = "program"
        allowed = {"events": {"after", "boot_id"}, "ccx_events": {"after", "boot_id"}, "program": {"zone", "page", "refresh"}}
        if len(parts.query) > 256: return self.reply(400, {"error": "query is too long"})
        try: query = parse_qsl(parts.query, keep_blank_values=True, max_num_fields=3)
        except ValueError as exc: return self.reply(400, {"error": str(exc)})
        if route is None or parts.fragment or (route in allowed and any(k not in allowed[route] for k, _ in query)) or (route not in allowed and query):
            return self.reply(404, {"error": "unknown endpoint"})
        try:
            if route in allowed and len(dict(query)) != len(query): raise ValueError("duplicate query parameter")
            if route == "ccx_events":
                params = dict(query)
                after = bounded_int(params.get("after", "0"), "CCX event cursor")
                boot = bounded_int(params["boot_id"], "CCX boot ID") if "boot_id" in params else None
                if self.server.ccx is None:
                    return self.reply(503, {"error": "CCX event stream unavailable"})
                return self.reply(200, self.server.ccx.read(after, boot))
            code, ctype, raw = self.server.panel.proxy(route, query)
            return self.send(code, raw, ctype)
        except ValueError as exc: return self.reply(400, {"error": str(exc)})
        except (OSError, http.client.HTTPException) as exc: return self.reply(502, {"error": str(exc)})

    def read_body(self, maximum):
        length_text = self.headers.get("Content-Length", "")
        if self.headers.get("Transfer-Encoding") or not re.fullmatch(r"[0-9]{1,9}", length_text):
            raise ValueError("Content-Length is required")
        length = int(length_text)
        if not 1 <= length <= maximum: raise OverflowError("request body exceeds size limit")
        body = self.rfile.read(length)
        if len(body) != length: raise EOFError("incomplete request")
        return body

    def do_PUT(self):
        if not self.authorized(): return
        if self.path in ("/api/cca/config", "/api/cca/state"):
            cca = getattr(self.server, "cca", None)
            if cca is None: return self.reply(503, {"error": "CCA service unavailable"})
            try:
                if self.headers.get_content_type() != "application/json": raise ValueError("application/json required")
                value = json.loads(self.read_body(65536 if self.path.endswith("config") else 128))
                result = cca.put_config(value) if self.path.endswith("config") else cca.state(value)
                return self.reply(200 if self.path.endswith("config") else 202, result)
            except CcaError as exc: return self.reply(exc.status, {"error": str(exc)})
            except OverflowError as exc: return self.reply(413, {"error": str(exc)})
            except (ValueError, EOFError, UnicodeDecodeError) as exc: return self.reply(400, {"error": str(exc)})
            except OSError: return self.reply(500, {"error": "CCA configuration could not be saved"})
        route = {"/api/config": "config_put", "/api/timezone": "timezone_put", "/api/endpoint/power": "power_put",
                 "/api/ketra": "ketra_put", "/api/ccx/rules": "ccx_rules_put",
                 "/api/zones/disabled": "zones_disabled_put"}.get(self.path)
        if route is None: return self.reply(404, {"error": "unknown endpoint"})
        try:
            if self.headers.get_content_type() != "application/json": raise ValueError("application/json required")
            body = self.read_body(65536 if route == "config_put" else 16384 if route in ("ketra_put", "ccx_rules_put") else 1024 if route == "zones_disabled_put" else 128)
            payload = json.loads(body)
            if route == "ccx_rules_put":
                validate_ccx_rules(payload)
            elif route == "timezone_put":
                if not isinstance(payload, dict) or set(payload) != {"timezone"} or payload["timezone"] not in SHOW_TIME_ZONES:
                    raise ValueError("expected a supported time zone")
            elif route == "zones_disabled_put":
                # The complete list of zones the user has switched off; the gateway keeps it.
                ids = payload.get("zone_ids") if isinstance(payload, dict) and set(payload) == {"zone_ids"} else None
                if (not isinstance(ids, list) or len(ids) > 128 or len(set(map(repr, ids))) != len(ids)
                        or any(type(i) is not int or not 0 <= i <= 65535 for i in ids)):
                    raise ValueError("expected a list of unique zone IDs")
            elif route == "power_put":
                if not isinstance(payload, dict) or set(payload) != {"enabled"} or type(payload["enabled"]) is not bool:
                    raise ValueError("expected enabled boolean")
            elif route == "ketra_put":
                # The gateway validates addresses, uniqueness and the baseline.
                if (not isinstance(payload, dict) or set(payload) != {"generation", "hash", "source", "zones"}
                        or not isinstance(payload["zones"], list)
                        or not (payload["source"] is None or isinstance(payload["source"], dict))):
                    raise ValueError("expected generation, hash, source and zones")
            elif not isinstance(payload, dict) or set(payload) != {"generation", "hash", "zones"} or not isinstance(payload["zones"], list):
                raise ValueError("expected generation, hash, and zones")
            packed = json.dumps(payload, separators=(",", ":")).encode()
        except OverflowError as exc: return self.reply(413, {"error": str(exc)})
        except EOFError as exc: return self.reply(400, {"error": str(exc)})
        except (ValueError, UnicodeDecodeError) as exc: return self.reply(400, {"error": str(exc)})
        try:
            code, ctype, raw = self.server.panel.proxy(route, body=packed, content_type="application/json")
            return self.send(code, raw, ctype)
        except (OSError, http.client.HTTPException, ValueError) as exc: return self.reply(502, {"error": str(exc)})

    def do_POST(self):
        if not self.authorized(): return
        parts = urlsplit(self.path)
        if parts.path in ("/api/cca/command", "/api/cca/ota/file", "/api/cca/ota/action", "/api/cca/node-update"):
            cca = getattr(self.server, "cca", None)
            if cca is None: return self.reply(503, {"error": "CCA service unavailable"})
            try:
                if parts.fragment: raise ValueError("invalid query")
                if parts.path.endswith("/node-update"):
                    if parts.query: raise ValueError("invalid query")
                    if self.headers.get_content_type() != "application/octet-stream": raise ValueError("application/octet-stream required")
                    result = cca.node_update(self.read_body(MAX_NODE_IMAGE))
                elif parts.path.endswith("/file"):
                    query = parse_qsl(parts.query, keep_blank_values=True, max_num_fields=1)
                    if len(query) != 1 or query[0][0] != "format": raise ValueError("select file format")
                    if self.headers.get_content_type() != "application/octet-stream": raise ValueError("application/octet-stream required")
                    result = cca.file(query[0][1], self.read_body(MAX_CCA_BODY + 128))
                else:
                    if parts.query: raise ValueError("invalid query")
                    if self.headers.get_content_type() != "application/json": raise ValueError("application/json required")
                    value = json.loads(self.read_body(8192))
                    result = cca.command(value) if parts.path.endswith("/command") else cca.action(value)
                return self.reply(202, result)
            except CcaError as exc: return self.reply(exc.status, {"error": str(exc)})
            except OverflowError as exc: return self.reply(413, {"error": str(exc)})
            except (ValueError, EOFError, UnicodeDecodeError) as exc: return self.reply(400, {"error": str(exc)})
            except OSError: return self.reply(500, {"error": "CCA upload could not be saved"})
        if self.path == "/api/maintenance":
            try:
                value = json.loads(self.read_body(128))
                if not isinstance(value, dict) or set(value) != {"enabled"} or type(value["enabled"]) is not bool:
                    raise ValueError("expected enabled boolean")
                code, ctype, raw = self.server.panel.proxy("maintenance", body=json.dumps(value).encode(), content_type="application/json")
                return self.send(code, raw, ctype)
            except (ValueError, EOFError, OverflowError) as exc:
                return self.reply(400, {"error": str(exc)})
            except (OSError, http.client.HTTPException) as exc:
                return self.reply(502, {"error": str(exc)})
        if self.path == "/api/endpoint/safety/clear":
            try:
                if self.headers.get_content_type() != "application/json": raise ValueError("application/json required")
                value = json.loads(self.read_body(128))
                if not isinstance(value, dict) or value != {"confirm": SAFETY_CLEAR_CONFIRM}:
                    raise ValueError(f"expected confirm {SAFETY_CLEAR_CONFIRM}")
                code, ctype, raw = self.server.panel.proxy("safety_clear", body=json.dumps(value).encode(), content_type="application/json")
                return self.send(code, raw, ctype)
            except (ValueError, EOFError, OverflowError) as exc:
                return self.reply(400, {"error": str(exc)})
            except (OSError, http.client.HTTPException) as exc:
                return self.reply(502, {"error": str(exc)})
        if self.path == "/api/zigbee/enroll":
            try:
                if self.headers.get_content_type() != "application/json": raise ValueError("application/json required")
                if json.loads(self.read_body(16)) != {}: raise ValueError("expected an empty object")
                code, ctype, raw = self.server.panel.proxy("zigbee_enroll", body=b"{}", content_type="application/json")
                return self.send(code, raw, ctype)
            except (ValueError, EOFError, OverflowError) as exc:
                return self.reply(400, {"error": str(exc)})
            except (OSError, http.client.HTTPException) as exc:
                return self.reply(502, {"error": str(exc)})
        if self.path not in ("/api/endpoint/update", "/api/zigbee/update", "/api/sidecar/update"): return self.reply(404, {"error": "unknown endpoint"})
        zigbee = self.path == "/api/zigbee/update"
        sidecar = self.path == "/api/sidecar/update"
        ctype = self.headers.get("Content-Type", "application/octet-stream")
        if ctype.split(";", 1)[0].strip().lower() != "application/octet-stream":
            return self.reply(415, {"error": "application/octet-stream required"})
        try:
            body = self.read_body(MAX_SIDECAR_FIRMWARE if sidecar else MAX_ZIGBEE_FIRMWARE if zigbee else MAX_FIRMWARE)
        except OverflowError as exc: return self.reply(413, {"error": str(exc)})
        except EOFError as exc: return self.reply(400, {"error": str(exc)})
        except ValueError as exc: return self.reply(411, {"error": str(exc)})
        if sidecar and (len(body) < MIN_SIDECAR_FIRMWARE or len(body) % 4096 or body[0] != 0xe9):
            return self.reply(400, {"error": "Sidecar image must start with 0xE9 and be 8,192–720,896 bytes in 4,096-byte blocks"})
        try:
            code, out_type, raw = self.server.panel.proxy("sidecar_update" if sidecar else "zigbee_update" if zigbee else "update", body=body,
                                                          content_type="application/octet-stream")
            return self.send(code, raw, out_type)
        except (OSError, http.client.HTTPException, ValueError) as exc: return self.reply(502, {"error": str(exc)})

    def log_message(self, fmt, *args): LOG.info(fmt, *args)


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    options = json.loads(Path("/data/options.json").read_text())
    gateway = Gateway(options["gateway_host"], options["gateway_token"])
    panel = Panel(gateway, EventArchive("/share/c6-management/events"))
    integrations = options.get("lutron_integrations")
    supervisor_token = os.environ.get("SUPERVISOR_TOKEN", "")
    ha = HomeAssistant(supervisor_token, integrations if isinstance(integrations, list) else DEFAULT_INTEGRATIONS)
    def mqtt_connect(client_id, will_topic):
        broker = supervisor_mqtt(supervisor_token)
        return MqttClient(broker["host"], broker["port"], broker["username"], broker["password"],
                          client_id, will_topic).connect()

    ccx_publisher = CcxEventPublisher(lambda: mqtt_connect("ccx-bridge-ccx-events", CcxEventPublisher.AVAILABILITY)) if supervisor_token else None
    ccx = CcxFeed(gateway, ccx_publisher)
    cca = CcaService(gateway)
    cca_mqtt = CcaMqtt(cca, lambda: mqtt_connect("ccx-bridge-cca", CcaMqtt.AVAILABILITY)) if supervisor_token else None
    cca.publisher = cca_mqtt
    bridge = None
    if supervisor_token:
        import cca_occupancy_bridge
        def entity_state(entity_id):
            return json.loads(ha.request("GET", "/states/" + entity_id)).get("state")
        try:
            bridge = cca_occupancy_bridge.OccupancyBridge(cca, entity_state,
                cca_occupancy_bridge.mappings(options.get("occupancy_bridges")), Path("/data/cca-occupancy-bridge.json"),
                connect=lambda: mqtt_connect("ccx-bridge-occupancy", "ccx_bridge/occupancy_bridge/availability"))
        except ValueError as exc: logging.error("occupancy bridges disabled: %s", exc)
    cca.occupancy_bridge = bridge
    # App-side N4 fallback. A missing or invalid N4 setting leaves it unconfigured; it never engages on a config error.
    n4 = None
    mode = options.get("n4_fallback", "auto")
    if mode != "off" and options.get("n4_host") and options.get("n4_password"):
        try:
            n4 = n4_fallback.N4Client(options["n4_host"], options["n4_password"], options.get("n4_verify_tls", True) is not False)
        except ValueError as exc: logging.error("N4 fallback disabled: %s", exc)
    fallback = n4_fallback.N4Fallback(panel, ha, n4, mode, n4_fallback.seed_zones(options.get("n4_seed_zones")),
                                      n4_fallback.FallbackCache("/data/n4-fallback.json"), lib=sys.modules[__name__],
                                      clock=lambda gz: show_clock(gz, ha.time_zone, datetime.now), engage_after=SNAPSHOT_STALE_S)
    if n4 and supervisor_token:
        fallback.events = n4_fallback.HaEvents(supervisor_token, fallback.on_state, fallback.on_connect)
    panel.fallback = fallback
    gateway.on_response, gateway.on_failure = fallback.gateway_response, fallback.gateway_failure
    ccx.cca = cca
    panel.cca = cca
    # Zones the gateway maps to a Home Assistant light (group "ha:<entity_id>").
    lights = ha_lights.HaLights(gateway, ha) if supervisor_token else None
    ccx.ha_lights = lights
    ccx.fallback = fallback
    panel.sidecar.feed = ccx
    server = Server(("0.0.0.0", 8099), panel, ha, ccx)
    threading.Thread(target=panel.run_event_archive, name="event-archive", daemon=True).start()
    threading.Thread(target=panel.sidecar.run, name="sidecar-status", daemon=True).start()
    if ccx_publisher:
        ccx_publisher.start()
    if cca_mqtt:
        cca_mqtt.start()
    cca.start()
    if lights: lights.start()
    ccx.start()
    if bridge: bridge.start()
    fallback.start()
    sensors = sensor_thread = None
    if options.get("show_sensors", True) is True and supervisor_token:
        def connect():
            return mqtt_connect("ccx-bridge-show-sensors", ShowSensors.AVAILABILITY)
        sensors = ShowSensors(panel, ha, connect)
        sensor_thread = threading.Thread(target=sensors.run, name="show-sensors", daemon=True)
        sensor_thread.start()
    try: server.serve_forever()
    finally:
        panel.stop.set()
        fallback.close()
        ccx.stop()
        if lights: lights.stop()
        cca.stop()
        if bridge: bridge.stop()
        if cca_mqtt:
            cca_mqtt.stop()
        if ccx_publisher:
            ccx_publisher.stop()
        if sensors:
            sensors.stop.set()
            sensor_thread.join(timeout=10)
            sensors.close()
        server.server_close()


if __name__ == "__main__": main()
