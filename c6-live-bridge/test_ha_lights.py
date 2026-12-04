import json
import unittest

import ha_lights
from ha_lights import COLOR_CCT, COLOR_XY, HAS_LEVEL, HaLights, service_call
from ccx_events import CcxFeed

HUE = {"state": "on", "attributes": {"supported_color_modes": ["color_temp", "xy"], "brightness": 128,
                                     "min_color_temp_kelvin": 2000, "max_color_temp_kelvin": 6535}}
INNR = {"state": "on", "attributes": {"supported_color_modes": ["color_temp"], "brightness": 255,
                                      "min_color_temp_kelvin": 2200, "max_color_temp_kelvin": 5000}}
DIMMER = {"state": "on", "attributes": {"supported_color_modes": ["brightness"], "brightness": 255}}


def command(flags=HAS_LEVEL, level=5000, generation=1, zone=4321, entity="light.office_hue", **extra):
    value = {"zone_id": zone, "entity": entity, "generation": generation, "seq": 1, "flags": flags,
             "level_x100": level, "cct": 0, "x": 0, "y": 0, "vibrancy": 0, "transition_ms": 250, "delay_ms": 0,
             "age_ms": 0}
    value.update(extra)
    return value


def frame(*commands, boot=77):
    return {"schema_version": 1, "boot_id": boot, "commands": list(commands)}


class ServiceCallTests(unittest.TestCase):
    def test_level_colour_and_white_on_a_colour_bulb(self):
        service, data, level, pending = service_call(command(), HUE, None)
        self.assertEqual((service, data, level, pending),
                         ("turn_on", {"entity_id": "light.office_hue", "transition": 0.25, "brightness": 128}, 5000, None))
        _, data, _, _ = service_call(command(HAS_LEVEL | COLOR_XY, 10000, x=3127, y=3290), HUE, None)
        self.assertEqual((data["brightness"], data["xy_color"]), (255, [0.3127, 0.329]))
        _, data, _, _ = service_call(command(HAS_LEVEL | COLOR_CCT, 1, cct=2700), HUE, None)
        self.assertEqual((data["brightness"], data["color_temp_kelvin"]), (1, 2700))
        self.assertNotIn("xy_color", data)

    def test_command_without_a_fade_gets_the_ketra_default(self):
        for level, service in ((5000, "turn_on"), (0, "turn_off")):
            got, data, _, _ = service_call(command(level=level, transition_ms=0), HUE, 5000)
            self.assertEqual((got, data["transition"]), (service, 0.5))

    def test_off_and_transition(self):
        service, data, level, _ = service_call(command(level=0, transition_ms=2000), HUE, 5000)
        self.assertEqual((service, data, level), ("turn_off", {"entity_id": "light.office_hue", "transition": 2.0}, 0))

    def test_tunable_white_bulb_shows_nearest_white_for_a_colour(self):
        _, data, _, _ = service_call(command(HAS_LEVEL | COLOR_XY, x=3127, y=3290, entity="light.innr"), INNR, None)
        self.assertNotIn("xy_color", data)
        self.assertEqual(data["color_temp_kelvin"], 5000)  # D65 is about 6500 K, above this bulb's range
        _, data, _, _ = service_call(command(HAS_LEVEL | COLOR_XY, x=4476, y=4074), INNR, None)
        self.assertAlmostEqual(data["color_temp_kelvin"], 2856, delta=40)  # illuminant A
        _, data, _, _ = service_call(command(HAS_LEVEL | COLOR_CCT, cct=1800), INNR, None)
        self.assertEqual(data["color_temp_kelvin"], 2200)
        # Saturated red has no meaningful white: still inside the bulb's range.
        _, data, _, _ = service_call(command(HAS_LEVEL | COLOR_XY, x=7000, y=2990), INNR, None)
        self.assertTrue(2200 <= data["color_temp_kelvin"] <= 5000)

    def test_plain_dimmer_ignores_colour(self):
        service, data, _, _ = service_call(command(HAS_LEVEL | COLOR_XY, x=3127, y=3290), DIMMER, None)
        self.assertEqual((service, set(data)), ("turn_on", {"entity_id", "transition", "brightness"}))
        self.assertEqual(service_call(command(COLOR_XY, x=3127, y=3290), DIMMER, 5000)[0], None)

    def test_colour_only_keeps_level_and_waits_while_off(self):
        service, data, level, pending = service_call(command(COLOR_XY, x=3127, y=3290), HUE, 4000)
        self.assertEqual((service, level, pending), ("turn_on", 4000, None))
        self.assertNotIn("brightness", data)
        # Zone is off: the bulb stays dark and the colour joins the next turn-on.
        service, _, level, pending = service_call(command(COLOR_CCT, cct=3000), HUE, 0)
        self.assertEqual((service, level, pending), (None, 0, {"color_temp_kelvin": 3000}))
        service, data, level, pending = service_call(command(level=2000), HUE, 0, pending)
        self.assertEqual((service, data["color_temp_kelvin"], level, pending), ("turn_on", 3000, 2000, None))
        # Turning off again keeps a colour that was never shown.
        self.assertEqual(service_call(command(level=0), HUE, 0, {"xy_color": [.3, .3]})[3], {"xy_color": [.3, .3]})

    def test_unknown_level_goes_by_the_bulb(self):
        off = {"state": "off", "attributes": HUE["attributes"]}
        self.assertEqual(service_call(command(COLOR_CCT, cct=3000), off, None)[0], None)
        service, _, level, _ = service_call(command(COLOR_CCT, cct=3000), HUE, None)
        self.assertEqual((service, level), ("turn_on", 5020))


class Ha:
    def __init__(self, state=HUE, fail=0):
        self.state, self.fail, self.calls = state, fail, []
    def request(self, method, path, body=None):
        if method == "POST":
            if self.fail:
                self.fail -= 1
                raise ValueError("Home Assistant returned HTTP 500")
            self.calls.append((path, body))
            return b"[]"
        return json.dumps(self.state).encode()


class Gateway:
    def __init__(self, code=200):
        self.code, self.posts = code, []
    def request(self, path, method="GET", body=None, content_type=None, timeout=None):
        self.posts.append((path, method, json.loads(body), content_type))
        return self.code, "application/json", b"{}"


class HaLightsTests(unittest.TestCase):
    def setUp(self):
        self.clock = 100.0
        self.ha, self.gateway = Ha(), Gateway()
        self.lights = HaLights(self.gateway, self.ha, now=lambda: self.clock)
        ha_lights.RETRY_S = 0

    def test_command_reaches_home_assistant_and_is_confirmed_once(self):
        self.assertEqual(self.lights.accept(frame(command(HAS_LEVEL | COLOR_XY, x=3127, y=3290, generation=9))), 1)
        self.assertTrue(self.lights.step())
        self.assertEqual(self.ha.calls[0][0], "/services/light/turn_on")
        self.assertEqual(self.gateway.posts, [("/api/zones/applied", "POST",
                                               {"zone_id": 4321, "generation": 9, "level_x100": 5000}, "application/json")])
        # A reconnected feed repeats the zone's current command: not applied twice.
        self.assertEqual(self.lights.accept(frame(command(generation=9))), 0)
        self.assertEqual(self.lights.status()["zones"]["4321"]["reported"], True)
        # A gateway restart reuses generation numbers; the boot id tells them apart.
        self.assertEqual(self.lights.accept(frame(command(generation=9), boot=78)), 1)

    def test_latest_command_wins_and_delay_is_honoured(self):
        self.lights.accept(frame(command(level=1000, generation=1, delay_ms=5000, age_ms=1000)))
        self.assertEqual(self.lights.queue[4321]["due"], 104.0)
        self.lights.accept(frame(command(level=9000, generation=2)))
        self.assertTrue(self.lights.step())
        self.assertEqual([c[1]["brightness"] for c in self.ha.calls], [230])
        self.assertEqual(self.lights.queue, {})

    def test_stale_generation_is_not_an_error(self):
        self.gateway.code = 409
        self.lights.accept(frame(command()))
        self.lights.step()
        row = self.lights.status()["zones"]["4321"]
        self.assertEqual((row["reported"], row["error"]), (False, None))

    def test_failure_retries_then_gives_up_without_confirming(self):
        self.ha.fail = 1
        self.lights.accept(frame(command()))
        self.lights.step()
        self.assertEqual((self.gateway.posts, len(self.lights.queue)), ([], 1))
        self.lights.step()
        self.assertEqual((len(self.ha.calls), len(self.gateway.posts)), (1, 1))
        self.ha.fail = 99
        self.lights.accept(frame(command(generation=2)))
        for _ in range(ha_lights.RETRIES):
            self.lights.step()
        self.assertEqual((self.lights.queue, len(self.gateway.posts)), ({}, 1))
        self.assertIn("HTTP 500", self.lights.status()["zones"]["4321"]["error"])

    def test_bad_frames_are_ignored(self):
        for bad in (None, {}, frame(command(entity="switch.x")), frame(command(entity='light.a"b')),
                    frame(command(level=10001)), frame(command(generation=0)), frame({"zone_id": 1}),
                    {"schema_version": 2, "boot_id": 1, "commands": []}):
            self.assertEqual(self.lights.accept(bad), 0)
        self.assertEqual(self.lights.queue, {})

    def test_feed_hands_zone_commands_over(self):
        feed = CcxFeed(None)
        feed.ha_lights = self.lights
        lines = ["event: zone_commands", "data: " + json.dumps(frame(command())), ""]
        class Response:
            def readline(_, limit):
                return (lines.pop(0) + "\n").encode() if lines else b""
        with self.assertRaises(ConnectionError):
            feed._consume(Response())
        self.assertEqual(list(self.lights.queue), [4321])


if __name__ == "__main__":
    unittest.main()
