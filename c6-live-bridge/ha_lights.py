"""Drive a Home Assistant light from a Lutron zone that the gateway presents as a Ketra lamp.

A gateway zone whose group is ``ha:<entity_id>`` has no Ketra lamp behind it.
The gateway pushes that zone's latest command on the live feed; this module
turns it into one light service call and tells the gateway when Home
Assistant accepted it, which releases the lamp report to Lutron.
"""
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
        data["brightness"] = max(1, round(level * 255 / 10000))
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
        commands.append({k: item[k] for k in ("entity", *FIELDS)})
    return payload["boot_id"], commands


class HaLights:
    """Latest command per zone wins; nothing is kept on disk."""
    def __init__(self, gateway, ha, now=time.monotonic):
        self.gateway, self.ha, self.now = gateway, ha, now
        self.cond = threading.Condition()
        self.queue = {}    # zone_id -> {"key", "command", "due", "tries"}
        self.done = {}     # zone_id -> (boot_id, generation) last handled
        self.levels = {}   # zone_id -> level_x100 after the last handled command
        self.pending = {}  # zone_id -> colour waiting for the next turn-on
        self.results = {}  # zone_id -> status row
        self.stop_event = threading.Event()
        self.thread = None

    def accept(self, payload):
        """Called on the feed thread. Never blocks on Home Assistant."""
        try:
            boot, commands = parse(payload)
        except ValueError as exc:
            LOG.warning("zone command frame ignored: %s", exc)
            return 0
        fresh = 0
        with self.cond:
            for command in commands:
                zone, key = command["zone_id"], (boot, command["generation"])
                queued = self.queue.get(zone)
                if self.done.get(zone) == key or (queued and queued["key"] == key):
                    continue  # a reconnected feed repeats each zone's current command
                wait = max(0, command["delay_ms"] - command["age_ms"]) / 1000
                self.queue[zone] = {"key": key, "command": command, "due": self.now() + wait, "tries": 0}
                fresh += 1
            if fresh:
                self.cond.notify()
        return fresh

    def _next(self):
        """Wait for the zone whose command is due first; None when stopping."""
        with self.cond:
            while not self.stop_event.is_set():
                if self.queue:
                    zone = min(self.queue, key=lambda z: self.queue[z]["due"])
                    wait = self.queue[zone]["due"] - self.now()
                    if wait <= 0:
                        return zone, self.queue[zone]
                    self.cond.wait(wait)
                else:
                    self.cond.wait(30)
        return None

    def apply(self, zone, entry):
        """One attempt. Returns the status row; raises on a Home Assistant failure."""
        command = entry["command"]
        entity = command["entity"]
        state = json.loads(self.ha.request("GET", "/states/" + entity))
        if not isinstance(state, dict):
            raise ValueError("invalid state for " + entity)
        with self.cond:
            last, pending = self.levels.get(zone), self.pending.get(zone)
        service, data, level, pending = service_call(command, state, last, pending)
        if service:
            self.ha.request("POST", "/services/light/" + service, data)
        with self.cond:
            self.levels[zone] = level
            if pending: self.pending[zone] = pending
            else: self.pending.pop(zone, None)
        body = json.dumps({"zone_id": zone, "generation": command["generation"], "level_x100": level}).encode()
        code, _, _ = self.gateway.request("/api/zones/applied", "POST", body, "application/json")
        # 409: Lutron sent a newer command meanwhile; that one is on its way here.
        return {"entity": entity, "generation": command["generation"], "service": service, "level_x100": level,
                "reported": code == 200, "error": None, "at": time.time()}

    def step(self):
        """Handle the next due command. False when stopping."""
        item = self._next()
        if item is None:
            return False
        zone, entry = item
        try:
            row = self.apply(zone, entry)
        except (OSError, ValueError, TypeError) as exc:
            entry["tries"] += 1
            row = {"entity": entry["command"]["entity"], "generation": entry["command"]["generation"], "service": None,
                   "level_x100": None, "reported": False, "error": str(exc), "at": time.time()}
            LOG.warning("zone %s -> %s failed (%d/%d): %s", zone, row["entity"], entry["tries"], RETRIES, exc)
            with self.cond:
                self.results[zone] = row
                if self.queue.get(zone) is entry:
                    if entry["tries"] < RETRIES:
                        entry["due"] = self.now() + RETRY_S
                    else:
                        del self.queue[zone]
                        self.done[zone] = entry["key"]
            return True
        with self.cond:
            self.results[zone] = row
            self.done[zone] = entry["key"]
            if self.queue.get(zone) is entry:
                del self.queue[zone]
        return True

    def run(self):
        while self.step():
            pass

    def start(self):
        self.thread = threading.Thread(target=self.run, name="ha-lights", daemon=True)
        self.thread.start()

    def stop(self):
        self.stop_event.set()
        with self.cond:
            self.cond.notify_all()
        if self.thread:
            self.thread.join(timeout=8)

    def status(self):
        with self.cond:
            return {"zones": {str(zone): dict(row) for zone, row in self.results.items()}, "queued": len(self.queue)}
