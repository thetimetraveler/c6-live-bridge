"""Drive a Home Assistant light from a Lutron zone that the gateway presents as a Ketra lamp.

A gateway zone whose group is ``ha:<entity_id>`` has no Ketra lamp behind it.
The gateway pushes that zone's latest command on the live feed; this module
turns it into one light service call and tells the gateway when Home
Assistant accepted it, then separately reports a fresh Home Assistant reading.
"""
import http.client
import json
import logging
import re
import threading
import time

LOG = logging.getLogger(__name__)
HAS_LEVEL, COLOR_CCT, COLOR_XY = 0x01, 0x02, 0x04
ENTITY = re.compile(r"light\.[a-z0-9_]+\Z")
COLOUR_MODES = {"xy", "hs", "rgb", "rgbw", "rgbww"}
RETRIES, RETRY_S = 3, 1.0
# A command without a fade (touch-bar rules send none) gets a half-second fade, the one the
# app's N4 fallback gives Ketra lamps (TRANSITION_MS), so a Home Assistant bulb does not jump
# where a Ketra lamp glides. A command with its own fade keeps it.
DEFAULT_TRANSITION_MS = 500
FIELDS = {"zone_id": 0xffff, "generation": 1 << 53, "flags": 0xff, "level_x100": 10000, "cct": 0xffff,
          "x": 10000, "y": 10000, "transition_ms": 0xffffffff, "delay_ms": 0xffffffff, "age_ms": 0xffffffff}


def xy_to_kelvin(x, y):
    """Nearest white temperature to a chromaticity (McCamy's approximation)."""
    if abs(0.1858 - y) < 1e-6:
        return 6500
    n = (x - 0.3320) / (0.1858 - y)
    return round(449 * n ** 3 + 3525 * n ** 2 + 6823.3 * n + 5520.33)


def _kelvin(value, attributes):
    low, high = attributes.get("min_color_temp_kelvin"), attributes.get("max_color_temp_kelvin")
    low = low if type(low) in (int, float) else 1000
    high = high if type(high) in (int, float) else 20000
    return int(min(max(value, low), high))


def colour_data(command, attributes):
    """The colour part of a turn_on call, limited to what the light can show."""
    modes = attributes.get("supported_color_modes")
    modes = set(modes) if isinstance(modes, list) else set()
    full, white = bool(modes & COLOUR_MODES), "color_temp" in modes
    flags = command["flags"]
    if flags & COLOR_XY:
        x, y = command["x"] / 10000, command["y"] / 10000
        if full:
            return {"xy_color": [x, y]}
        if white:  # a tunable-white bulb shows the nearest white
            return {"color_temp_kelvin": _kelvin(xy_to_kelvin(x, y), attributes)}
    elif flags & COLOR_CCT and command["cct"] and (white or full):
        # Home Assistant renders a temperature on a colour-only light itself.
        return {"color_temp_kelvin": _kelvin(command["cct"], attributes) if white else command["cct"]}
    return {}


def brightness_byte(level):
    """The HA brightness byte corresponding to a level, preserving off."""
    return max(1, round(level * 255 / 10000)) if level > 0 else 0


def service_call(command, state, last_level, pending=None):
    """Return (service, data, level_x100, pending_colour) for one zone command.

    ``service`` is None when nothing is sent: a colour change for a zone that
    is off is kept in ``pending_colour`` and joins the next turn-on, as a
    genuine lamp keeps the colour it was given while dark.
    """
    attributes = state.get("attributes") if isinstance(state.get("attributes"), dict) else {}
    entity = command["entity"]
    transition = round((command["transition_ms"] or DEFAULT_TRANSITION_MS) / 1000, 2)
    colour = colour_data(command, attributes)
    if command["flags"] & HAS_LEVEL:
        level = command["level_x100"]
    elif last_level is not None:
        level = last_level
    else:  # first command since the app started: go by what the bulb is doing
        brightness = attributes.get("brightness")
        level = round(brightness * 10000 / 255) if state.get("state") == "on" and type(brightness) in (int, float) else 0
    if level <= 0:
        if command["flags"] & HAS_LEVEL:
            return "turn_off", {"entity_id": entity, "transition": transition}, 0, colour or pending
        return None, None, 0, colour or pending
    data = {"entity_id": entity, "transition": transition}
    if command["flags"] & HAS_LEVEL:
        data["brightness"] = brightness_byte(level)
    data.update(colour or pending or {})
    if len(data) == 2:
        return None, None, level, None
    return "turn_on", data, level, None


def parse(payload):
    """Validate one ``zone_commands`` frame; returns (boot_id, [command])."""
    if (not isinstance(payload, dict) or payload.get("schema_version") != 1 or type(payload.get("boot_id")) is not int
            or not isinstance(payload.get("commands"), list)):
        raise ValueError("invalid zone command frame")
    commands = []
    for item in payload["commands"]:
        if (not isinstance(item, dict) or not isinstance(item.get("entity"), str) or not ENTITY.match(item["entity"])
                or any(type(item.get(k)) is not int or not 0 <= item[k] <= top for k, top in FIELDS.items())
                or item["generation"] < 1):
            raise ValueError("invalid zone command")
        timing = ("level_delay_ms", "level_transition_ms", "color_delay_ms", "color_transition_ms")
        if any(k in item for k in timing) and any(type(item.get(k)) is not int or not 0 <= item[k] <= 0xffffffff for k in timing):
            raise ValueError("invalid independent command timing")
        commands.append({k: item[k] for k in ("entity", *FIELDS, *(k for k in timing if k in item))})
    return payload["boot_id"], commands



def parse_context(payload):
    """Validate a chunk; disabled is complete while zones may be a subset."""
    if (not isinstance(payload, dict) or payload.get("schema_version") != 1
            or type(payload.get("boot_id")) is not int or type(payload.get("ready")) is not bool
            or any(not isinstance(payload.get(k), str) or not payload[k].isascii() or not payload[k].isdecimal()
                   for k in ("gateway_boot", "epoch"))
            or not isinstance(payload.get("disabled"), list) or not isinstance(payload.get("zones"), list)
            or any(type(z) is not int or not 0 < z <= 65535 for z in payload["disabled"])):
        raise ValueError("invalid zone context")
    for z in payload["zones"]:
        if (not isinstance(z, dict) or type(z.get("zone_id")) is not int or not 0 < z["zone_id"] <= 65535
                or not isinstance(z.get("entity"), str) or not ENTITY.fullmatch(z["entity"])
                or type(z.get("generation")) is not int or not 0 <= z["generation"] <= FIELDS["generation"]
                or ("pending" in z and type(z["pending"]) is not bool)):
            raise ValueError("invalid context zone")
    return payload


def observed_level(state):
    if not isinstance(state, dict):
        return None
    if state.get("state") == "off":
        return 0
    attrs = state.get("attributes")
    brightness = attrs.get("brightness") if isinstance(attrs, dict) else None
    if state.get("state") == "on" and type(brightness) is int and 1 <= brightness <= 255:
        return round(brightness * 10000 / 255)
    return None


def command_parts(command, now):
    """Split only explicitly independent level and colour timing."""
    if ("level_delay_ms" in command and command["flags"] & HAS_LEVEL and command["level_x100"] > 0
            and command["flags"] & (COLOR_CCT | COLOR_XY)):
        parts = []
        for prefix, flags in (("level", HAS_LEVEL), ("color", COLOR_CCT | COLOR_XY)):
            part = dict(command, flags=command["flags"] & flags,
                        delay_ms=command[prefix + "_delay_ms"], transition_ms=command[prefix + "_transition_ms"])
            due = now + max(0, part["delay_ms"] - part["age_ms"]) / 1000
            parts.append((due, part))
        return sorted(parts, key=lambda item: item[0])
    return [(now + max(0, command["delay_ms"] - command["age_ms"]) / 1000, command)]


def merge_unfinished(previous, command):
    """Carry compatible unsent immediate fields without changing either fade or delay."""
    if (not previous or "level_delay_ms" in previous or "level_delay_ms" in command
            or previous["delay_ms"] or command["delay_ms"]
            or previous["transition_ms"] != command["transition_ms"]):
        return command
    merged = dict(command)
    if not command["flags"] & HAS_LEVEL and previous["flags"] & HAS_LEVEL:
        merged["flags"] |= HAS_LEVEL
        merged["level_x100"] = previous["level_x100"]
    if not command["flags"] & (COLOR_CCT | COLOR_XY):
        merged["flags"] |= previous["flags"] & (COLOR_CCT | COLOR_XY)
        for field in ("cct", "x", "y"):
            merged[field] = previous[field]
    return merged


class HaLights:
    """A sender and an independent, coalescing observation/feedback worker."""
    def __init__(self, gateway, ha, now=time.monotonic):
        self.gateway, self.ha, self.now = gateway, ha, now
        self.cond = threading.Condition()
        self.queue, self.aux, self.active = {}, {}, {}
        self.done, self.known, self.unfinished, self.versions = {}, {}, {}, {}
        self.levels, self.pending, self.results, self.read_after = {}, {}, {}, {}
        self.context, self.context_zones, self.context_pending, self.disabled = None, {}, {}, set()
        self.stream_zones = set()
        self.context_capable = False
        self.stop_event = threading.Event()
        self.thread = self.reader = None
        self.last_error = None

    def stream_start(self):
        with self.cond:
            self.stream_zones.clear()
            self.context_capable = False

    def accept_context(self, payload):
        try:
            payload = parse_context(payload)
        except ValueError as exc:
            LOG.warning("zone context ignored: %s", exc)
            return False
        with self.cond:
            identity = (payload["gateway_boot"], payload["epoch"])
            old = self.context
            changed = old is None or (old["gateway_boot"], old["epoch"]) != identity
            new_boot = old is not None and old["gateway_boot"] != identity[0]
            became_ready = old is not None and not old["ready"] and payload["ready"]
            invalidated = set(self.context_zones) if changed or (old and old["ready"] and not payload["ready"]) else set()
            invalidated.update(self.disabled ^ set(payload["disabled"]))
            for zone in invalidated: self.versions[zone] = self.versions.get(zone, 0) + 1
            if changed:
                self.context_zones.clear(); self.context_pending.clear()
                self.queue.clear()
                self.aux.clear()
                self.stream_zones.clear()
            if new_boot:
                self.done.clear(); self.known.clear(); self.unfinished.clear()
                self.levels.clear(); self.pending.clear(); self.read_after.clear()
            old_disabled = self.disabled
            self.context, self.disabled = payload, set(payload["disabled"])
            self.context_capable = True
            for zone in self.disabled:
                self.queue.pop(zone, None)
                for k in [(zone, "read"), (zone, "applied"), (zone, "observed")]: self.aux.pop(k, None)
            if not payload["ready"]:
                self.queue.clear(); self.aux.clear()
            for z in payload["zones"]:
                zone, generation = z["zone_id"], z["generation"]
                before = self.context_zones.get(zone)
                before_pending = self.context_pending.get(zone)
                self.context_zones[zone] = (z["entity"], generation)
                self.context_pending[zone] = z.get("pending")
                if ((before and before != self.context_zones[zone])
                        or (before_pending is False and z.get("pending") is True)):
                    self.versions[zone] = self.versions.get(zone, 0) + 1
                    self.queue.pop(zone, None)
                    for k in [(zone, "read"), (zone, "applied"), (zone, "observed")]: self.aux.pop(k, None)
                first = zone not in self.stream_zones
                self.stream_zones.add(zone)
                key = (identity[0], generation)
                # A positive generation whose command has not arrived yet must not be read early.
                if (payload["ready"] and zone not in self.disabled and (changed or became_ready or first or zone in old_disabled or (before_pending is True and z.get("pending") is False))
                        and (z.get("pending") is False or (z.get("pending") is None and generation == 0) or self.done.get(zone) == key)
                        and zone not in self.active and zone not in self.queue):
                    self._read_later(zone, z["entity"], generation, identity, max(self.now(), self.read_after.get(zone, 0)))
            self.cond.notify_all()
        return True

    def accept(self, payload):
        try:
            boot, commands = parse(payload)
        except ValueError as exc:
            LOG.warning("zone command frame ignored: %s", exc)
            return 0
        ident = (payload.get("gateway_boot"), payload.get("epoch"))
        modern = any(v is not None for v in ident)
        fresh = 0
        with self.cond:
            if self.context_capable and not modern:
                return 0
            if not modern and self.context is not None:
                self.context = None
                self.context_zones.clear(); self.context_pending.clear(); self.disabled.clear()
                self.aux = {k: v for k, v in self.aux.items() if v["identity"] is None}
            if modern and (self.context is None or not self.context["ready"] or boot != self.context["boot_id"]
                           or ident != (self.context["gateway_boot"], self.context["epoch"])):
                return 0
            for command in commands:
                zone, generation = command["zone_id"], command["generation"]
                key = (ident[0] if modern else boot, generation)
                if modern and (zone in self.disabled or self.context_zones.get(zone) != (command["entity"], generation)):
                    continue
                known = self.known.get(zone)
                if known and known[0] == key[0] and generation < known[1]:
                    continue
                queued, active = self.queue.get(zone), self.active.get(zone)
                if (self.done.get(zone) == key or (queued and queued["key"] == key)
                        or (active and active["key"] == key and (active["started"] or active["version"] == self.versions.get(zone, 0)))):
                    continue
                previous = self.unfinished.get(zone)
                if previous and previous[0][0] == key[0]:
                    command = merge_unfinished(previous[1], command)
                self.known[zone], self.unfinished[zone] = key, (key, command)
                parts = command_parts(command, self.now())
                due, first = parts.pop(0)
                self.queue[zone] = {"key": key, "identity": ident if modern else None, "command": first,
                                    "due": due, "parts": parts, "tries": 0, "sent_ok": False, "failed": False, "settle": self.now(),
                                    "version": self.versions.get(zone, 0), "started": False}
                for kind in ("read", "applied", "observed"): self.aux.pop((zone, kind), None)
                fresh += 1
            if fresh: self.cond.notify_all()
        return fresh

    def _current(self, zone, entry):
        if entry["version"] != self.versions.get(zone, 0): return False
        if entry["identity"] is None:
            return self.known.get(zone) == entry["key"]
        return (self.context_capable and self.context is not None and self.context["ready"] and zone not in self.disabled
                and entry["identity"] == (self.context["gateway_boot"], self.context["epoch"])
                and self.context_zones.get(zone) == (entry["command"]["entity"], entry["key"][1])
                and self.known.get(zone) == entry["key"])

    def _next(self):
        with self.cond:
            while not self.stop_event.is_set():
                if self.queue:
                    zone = min(self.queue, key=lambda z: self.queue[z]["due"])
                    wait = self.queue[zone]["due"] - self.now()
                    if wait <= 0:
                        entry = self.queue.pop(zone)
                        self.active[zone] = entry
                        return zone, entry
                    self.cond.wait(wait)
                else: self.cond.wait(30)
        return None

    def _read_later(self, zone, entity, generation, identity, due, expected=None):
        self.aux[(zone, "read")] = {"zone": zone, "entity": entity, "generation": generation,
                                     "identity": identity, "version": self.versions.get(zone, 0), "due": due, "expected": expected, "tries": 0}

    def _feedback_later(self, zone, entry, level, kind):
        self.aux[(zone, kind)] = {"zone": zone, "entity": entry["command"]["entity"], "generation": entry["key"][1],
                                  "identity": entry["identity"], "legacy_boot": entry["key"][0], "version": entry["version"],
                                  "due": self.now(), "level": level, "tries": 0}

    def step(self):
        item = self._next()
        if item is None: return False
        zone, entry = item
        command, key = entry["command"], entry["key"]
        row = {"entity": command["entity"], "generation": key[1], "service": None, "level_x100": None,
               "reported": False, "error": None, "at": time.time()}
        sent = processed = False
        try:
            state = json.loads(self.ha.request("GET", "/states/" + command["entity"]))
            if not isinstance(state, dict): raise ValueError("invalid Home Assistant state")
            with self.cond:
                if not self._current(zone, entry): return True
                last, pending = self.levels.get(zone), self.pending.get(zone)
            service, data, level, pending = service_call(command, state, last, pending)
            row.update(service=service, level_x100=level)
            with self.cond:
                if not self._current(zone, entry): return True
                processed = entry["started"] = True
            if service:
                sent = True  # a transport error after this point may have applied the request
                entry["settle"] = max(entry["settle"], self.now() + (command["transition_ms"] or DEFAULT_TRANSITION_MS) / 1000)
                self.ha.request("POST", "/services/light/" + service, data)
                entry["sent_ok"] = True
            with self.cond:
                if self._current(zone, entry):
                    self.levels[zone] = level
                    if pending: self.pending[zone] = pending
                    else: self.pending.pop(zone, None)
        except (OSError, http.client.HTTPException, ValueError, TypeError) as exc:
            row["error"] = f"{type(exc).__name__}: {exc}"[:160]
            if sent: entry["failed"] = True
            with self.cond:
                self.last_error = row["error"]
                if not sent and self._current(zone, entry) and entry["tries"] + 1 < RETRIES and zone not in self.queue:
                    entry["tries"] += 1
                    entry["due"] = self.now() + RETRY_S
                    self.queue[zone] = entry
            LOG.warning("zone %s -> %s failed: %s", zone, row["entity"], row["error"])
        finally:
            with self.cond:
                self.active.pop(zone, None)
                retrying = self.queue.get(zone) is entry
                if processed and not retrying and self._current(zone, entry) and entry["parts"] and zone not in self.queue:
                    entry["due"], entry["command"] = entry["parts"].pop(0)
                    entry["tries"], entry["started"] = 0, False
                    self.queue[zone] = entry
                    retrying = True
                if not retrying and processed:
                    if self.known.get(zone) == key:
                        self.done[zone] = key
                    if self.unfinished.get(zone, (None,))[0] == key:
                        self.unfinished.pop(zone, None)
                    if (entry["identity"] is not None and self.context and self.context["ready"]
                            and zone not in self.disabled and self.context["gateway_boot"] == key[0]
                            and self.context_zones.get(zone) == (command["entity"], key[1])
                            and self.known.get(zone) == key and zone not in self.queue):
                        identity = (self.context["gateway_boot"], self.context["epoch"])
                        if entry["sent_ok"] and not entry["failed"] and entry["identity"] == identity:
                            self._feedback_later(zone, entry, self.levels.get(zone, row["level_x100"]), "applied")
                        due = max(self.now(), entry["settle"]) + 2.0
                        self.read_after[zone] = due
                        self._read_later(zone, command["entity"], key[1], identity, due, row["level_x100"])
                    elif entry["identity"] is None and self._current(zone, entry) and entry["sent_ok"] and not entry["failed"]:
                        self._feedback_later(zone, entry, self.levels.get(zone, row["level_x100"]), "applied")
                if self.known.get(zone) == key and (processed or row["error"]): self.results[zone] = row
                self.cond.notify_all()
        return True

    def aux_step(self, block=True):
        with self.cond:
            while not self.stop_event.is_set():
                candidates = [(job["due"], key) for key, job in self.aux.items()
                              if (job["identity"] is None or self.context_capable)
                              and (key[1] != "read" or (key[0] not in self.queue and key[0] not in self.active))]
                if candidates:
                    due, key = min(candidates)
                    wait = due - self.now()
                    if wait <= 0:
                        job = self.aux.pop(key)
                        break
                else: wait = 30
                if not block: return False
                self.cond.wait(wait)
            else: return False
        zone, kind = key
        with self.cond:
            if not self._aux_current(job): return True
        try:
            if kind == "read":
                state = json.loads(self.ha.request("GET", "/states/" + job["entity"]))
                level = observed_level(state)
                if level is None: raise ValueError("Home Assistant state unavailable")
                with self.cond:
                    if not self._aux_current(job): return True
                    self.levels[zone] = level
                    row = self.results.setdefault(zone, {"entity": job["entity"], "generation": job["generation"]})
                    row["observed_x100"] = level
                    row["mismatch"] = job["expected"] is not None and brightness_byte(level) != brightness_byte(job["expected"])
                    self.aux[(zone, "observed")] = dict(job, level=level, due=self.now(), tries=0)
                    self.cond.notify_all()
            else:
                body = {"zone_id": zone, "generation": job["generation"], "level_x100": job["level"]}
                path = "/api/zones/applied"
                if job["identity"] is not None:
                    path = "/api/zones/feedback"
                    body.update(gateway_boot=job["identity"][0], epoch=job["identity"][1], kind=kind)
                code, _, _ = self.gateway.request(path, "POST", json.dumps(body).encode(), "application/json")
                if code != 200 and code != 409: raise OSError(f"gateway feedback HTTP {code}")
                with self.cond:
                    if self._aux_current(job):
                        row = self.results.setdefault(zone, {"entity": job["entity"], "generation": job["generation"]})
                        row["reported" if kind == "applied" else "observation_reported"] = code == 200
        except (OSError, http.client.HTTPException, ValueError, TypeError) as exc:
            with self.cond:
                self.last_error = f"{type(exc).__name__}: {exc}"[:160]
                if self._aux_current(job):
                    self.results.setdefault(zone, {"entity": job["entity"], "generation": job["generation"]})["error"] = self.last_error
                    if job["tries"] + 1 < RETRIES and key not in self.aux:
                        self.aux[key] = dict(job, tries=job["tries"] + 1, due=self.now() + RETRY_S)
                        self.cond.notify_all()
            LOG.warning("zone %s %s failed: %s", zone, kind, self.last_error)
        return True

    def _aux_current(self, job):
        zone, ident = job["zone"], job["identity"]
        if job["version"] != self.versions.get(zone, 0): return False
        if ident is None: return self.known.get(zone) == (job["legacy_boot"], job["generation"])
        return (self.context_capable and self.context is not None and self.context["ready"] and zone not in self.disabled
                and ident == (self.context["gateway_boot"], self.context["epoch"])
                and self.context_zones.get(zone) == (job["entity"], job["generation"]))

    def run_worker(self, step):
        while not self.stop_event.is_set():
            try:
                if not step(): break
            except Exception as exc:
                with self.cond: self.last_error = f"{type(exc).__name__}: {exc}"[:160]
                LOG.exception("HA light worker recovered from an unexpected failure")

    def start(self):
        self.stop_event.clear()
        for attr, target, name in (("thread", self.step, "ha-lights"), ("reader", self.aux_step, "ha-light-feedback")):
            thread = getattr(self, attr)
            if not thread or not thread.is_alive():
                thread = threading.Thread(target=self.run_worker, args=(target,), name=name, daemon=True)
                setattr(self, attr, thread)
                thread.start()

    def stop(self):
        self.stop_event.set()
        with self.cond: self.cond.notify_all()
        for thread in (self.thread, self.reader):
            if thread: thread.join(timeout=8)

    def status(self):
        with self.cond:
            return {"zones": {str(zone): dict(row) for zone, row in self.results.items()}, "queued": len(self.queue),
                    "feedback_queued": len(self.aux), "worker_alive": bool(self.thread and self.thread.is_alive()),
                    "feedback_worker_alive": bool(self.reader and self.reader.is_alive()), "last_error": self.last_error}
