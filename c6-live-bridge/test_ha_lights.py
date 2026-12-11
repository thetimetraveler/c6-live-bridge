import http.client
import json
import threading
import unittest

import ha_lights
from ha_lights import COLOR_CCT, COLOR_XY, HAS_LEVEL, HaLights, brightness_byte, observed_level, service_call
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

    def test_every_sent_brightness_round_trips_through_an_observation(self):
        for level in range(1, 10001):
            _, data, _, _ = service_call(command(level=level), HUE, None)
            observed = observed_level({"state": "on", "attributes": {"brightness": data["brightness"]}})
            self.assertEqual(brightness_byte(observed), brightness_byte(level), level)
            for neighbour in (data["brightness"] - 1, data["brightness"] + 1):
                if 1 <= neighbour <= 255:
                    observed = observed_level({"state": "on", "attributes": {"brightness": neighbour}})
                    self.assertNotEqual(brightness_byte(observed), brightness_byte(level), level)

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
        self.lights.aux_step(False)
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
        self.lights.aux_step(False)
        row = self.lights.status()["zones"]["4321"]
        self.assertEqual((row["reported"], row["error"]), (False, None))

    def test_ambiguous_service_failure_is_not_replayed(self):
        self.ha.fail = 1
        self.lights.accept(frame(command()))
        self.lights.step()
        self.assertEqual((self.gateway.posts, self.lights.queue), ([], {}))
        self.assertIn("HTTP 500", self.lights.status()["zones"]["4321"]["error"])
        self.assertEqual(self.lights.accept(frame(command())), 0)
        self.lights.accept(frame(command(generation=2)))
        self.lights.step()
        self.lights.aux_step(False)
        self.assertEqual((len(self.ha.calls), len(self.gateway.posts)), (1, 1))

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




def context(*rows, boot="10000000000000000001", epoch="2", disabled=(), ready=True):
    return {"schema_version": 1, "boot_id": 77, "gateway_boot": boot, "epoch": epoch, "ready": ready,
            "disabled": list(disabled), "zones": [{"zone_id": z, "entity": e, "generation": g} for z, e, g in rows]}


def modern(*commands, boot="10000000000000000001", epoch="2"):
    return dict(frame(*commands), gateway_boot=boot, epoch=epoch)


class ModernLightsTests(unittest.TestCase):
    setUp = HaLightsTests.setUp

    def announce(self, generation=1, zone=4321, entity="light.office_hue", **kwargs):
        self.assertTrue(self.lights.accept_context(context((zone, entity, generation), **kwargs)))

    def test_context_chunks_and_fresh_initial_observations(self):
        self.announce(0)
        self.announce(0, zone=4322, entity="light.other")
        self.assertEqual(len(self.ha.calls), 0)  # context never calls a service
        self.assertTrue(self.lights.aux_step(False))
        self.assertTrue(self.lights.aux_step(False))
        self.assertTrue(self.lights.aux_step(False))
        self.assertTrue(self.lights.aux_step(False))
        self.assertEqual([p[2]["kind"] for p in self.gateway.posts], ["observed", "observed"])
        self.assertEqual({p[2]["generation"] for p in self.gateway.posts}, {0})
        self.assertEqual(self.gateway.posts[0][2]["level_x100"], 5020)
        self.assertFalse(self.lights.aux_step(False))
        self.announce(0)
        self.assertFalse(self.lights.aux_step(False))  # repeated context is not a poll
        self.lights.stream_start()
        self.announce(0)
        self.assertTrue(self.lights.aux_step(False))

    def test_new_generation_waits_for_command_and_post_fade_read(self):
        self.announce(1)
        self.assertFalse(self.lights.aux_step(False))
        self.assertEqual(self.lights.accept(modern(command(level=5000, transition_ms=0))), 1)
        self.lights.step()
        self.assertTrue(self.lights.aux_step(False))  # applied, not observed
        self.assertEqual(self.gateway.posts[0][2]["kind"], "applied")
        self.clock += 2.49
        self.assertFalse(self.lights.aux_step(False))
        self.clock += .01
        self.assertTrue(self.lights.aux_step(False))
        self.assertTrue(self.lights.aux_step(False))
        self.assertEqual(self.gateway.posts[1][2]["kind"], "observed")
        self.assertFalse(self.lights.status()["zones"]["4321"]["mismatch"])  # 128/255 rounding
        self.assertEqual(len(self.ha.calls), 1)

    def test_observed_off_keeps_later_colour_dark_until_explicit_on(self):
        self.announce(1)
        self.lights.accept(modern(command(level=10000)))
        self.lights.step(); self.lights.aux_step(False)
        self.ha.state = dict(HUE, state="off")
        self.clock += 3
        self.lights.aux_step(False); self.lights.aux_step(False)
        row = self.lights.status()["zones"]["4321"]
        self.assertEqual((row["level_x100"], row["observed_x100"], row["mismatch"]), (10000, 0, True))
        self.assertEqual((self.gateway.posts[-1][2]["kind"], self.gateway.posts[-1][2]["level_x100"]), ("observed", 0))
        self.assertEqual(self.lights.levels[4321], 0)
        self.announce(2)
        self.lights.accept(modern(command(COLOR_CCT, generation=2, cct=3000)))
        self.lights.step()
        self.assertEqual(len(self.ha.calls), 1)  # no colour-only turn_on while off
        self.announce(3)
        self.lights.accept(modern(command(level=5000, generation=3)))
        self.lights.step()
        self.assertEqual((len(self.ha.calls), self.ha.calls[-1][1]["color_temp_kelvin"]), (2, 3000))

    def test_observed_mismatch_uses_the_service_brightness_byte(self):
        cases = [(0, None, False), (0, 1, True), (1, None, True), (1, 1, False),
                 (10, None, True), (10, 1, False), (10, 2, True),
                 (1000, 26, False), (1000, 25, True), (3000, 76, False), (3000, 77, True),
                 (5000, 128, False), (5000, 127, True), (10000, 255, False), (10000, 254, True)]
        for requested, brightness, mismatch in cases:
            with self.subTest(requested=requested, brightness=brightness):
                self.setUp()
                self.announce(1)
                self.lights.accept(modern(command(level=requested)))
                self.lights.step(); self.lights.aux_step(False)
                if requested:
                    self.assertEqual(self.ha.calls[0][1]["brightness"], max(1, round(requested * 255 / 10000)))
                else:
                    self.assertTrue(self.ha.calls[0][0].endswith("turn_off"))
                self.ha.state = (dict(HUE, state="off") if brightness is None else
                                 dict(HUE, attributes=dict(HUE["attributes"], brightness=brightness)))
                self.clock += 3
                self.lights.aux_step(False); self.lights.aux_step(False)
                observed = 0 if brightness is None else round(brightness * 10000 / 255)
                row = self.lights.status()["zones"]["4321"]
                self.assertEqual((row["level_x100"], row["observed_x100"], row["mismatch"]),
                                 (requested, observed, mismatch))
                self.assertEqual(self.gateway.posts[-1][2]["level_x100"], observed)
                self.assertEqual(len(self.ha.calls), 1)

    def test_mismatch_is_observed_without_rewriting(self):
        self.announce(1)
        self.lights.accept(modern(command(level=10000)))
        self.lights.step(); self.lights.aux_step(False)
        self.clock += 3
        self.lights.aux_step(False); self.lights.aux_step(False)
        self.assertTrue(self.lights.status()["zones"]["4321"]["mismatch"])
        self.assertEqual(self.gateway.posts[-1][2]["level_x100"], 5020)
        self.assertEqual(len(self.ha.calls), 1)

    def test_disabled_or_unready_invalidates_delayed_work(self):
        self.announce(1)
        self.lights.accept(modern(command(delay_ms=5000)))
        self.announce(1, disabled=[4321])
        self.clock += 6
        self.assertEqual(self.lights.queue, {})
        self.assertEqual(self.lights.accept(modern(command())), 0)
        self.assertFalse(self.lights.aux_step(False))
        self.announce(1, ready=False)
        self.assertEqual(self.lights.accept(modern(command())), 0)
        self.announce(1)
        self.assertEqual(self.lights.accept(modern(command())), 1)
        self.lights.step()
        self.assertEqual(len(self.ha.calls), 1)

    def test_feedback_retry_does_not_repeat_light_service(self):
        self.announce(1)
        self.lights.accept(modern(command()))
        self.lights.step()
        self.gateway.code = 503
        self.lights.aux_step(False)
        self.gateway.code = 200
        self.lights.aux_step(False)
        self.assertEqual([p[2]["kind"] for p in self.gateway.posts], ["applied", "applied"])
        self.assertEqual(len(self.ha.calls), 1)
        self.assertTrue(self.lights.status()["zones"]["4321"]["reported"])

    def test_truncated_service_response_does_not_kill_sender_or_retry(self):
        original = self.ha.request
        def truncated(method, path, body=None):
            if method == "POST" and not self.ha.calls:
                self.ha.calls.append((path, body))
                raise http.client.IncompleteRead(b"x", 2)
            return original(method, path, body)
        self.ha.request = truncated
        self.announce(1)
        self.lights.accept(modern(command()))
        self.lights.step()
        self.assertEqual(self.lights.accept(modern(command())), 0)
        self.announce(1, zone=4322, entity="light.other")
        self.lights.accept(modern(command(zone=4322, entity="light.other")))
        self.lights.step()
        self.assertEqual(len(self.ha.calls), 2)
        self.assertNotIn((4321, "applied"), self.lights.aux)

    def test_newer_command_wins_during_inflight_success_or_failure(self):
        for fail in (False, True):
            with self.subTest(fail=fail):
                self.setUp()
                self.announce(1)
                original = self.ha.request
                def race(method, path, body=None):
                    if method == "POST" and not self.ha.calls:
                        self.ha.calls.append((path, body))
                        self.announce(2)
                        self.lights.accept(modern(command(level=0, generation=2)))
                        if fail: raise http.client.IncompleteRead(b"", 1)
                        return b"[]"
                    return original(method, path, body)
                self.ha.request = race
                self.lights.accept(modern(command(level=10000)))
                self.lights.step(); self.lights.step(); self.lights.aux_step(False)
                self.assertEqual([p[0] for p in self.ha.calls], ["/services/light/turn_on", "/services/light/turn_off"])
                self.assertEqual([p[2]["generation"] for p in self.gateway.posts], [2])
                self.assertEqual(self.lights.accept(modern(command(generation=1))), 0)

    def test_off_and_colour_are_preserved_before_pickup(self):
        self.lights.levels[4321] = 10000
        self.announce(1)
        self.lights.accept(modern(command(level=0)))
        self.announce(2)
        self.lights.accept(modern(command(COLOR_CCT, generation=2, cct=3000)))
        self.lights.step()
        self.assertEqual(self.ha.calls[0][0], "/services/light/turn_off")
        self.announce(3)
        self.lights.accept(modern(command(level=2000, generation=3)))
        self.lights.step()
        self.assertEqual(self.ha.calls[-1][1]["color_temp_kelvin"], 3000)

    def test_observation_does_not_block_sender(self):
        entered, release = threading.Event(), threading.Event()
        original = self.ha.request
        def blocked(method, path, body=None):
            if method == "GET" and path.endswith("light.observed"):
                entered.set(); release.wait(2)
            return original(method, path, body)
        self.ha.request = blocked
        self.announce(0, zone=4322, entity="light.observed")
        reader = threading.Thread(target=lambda: self.lights.aux_step(False))
        reader.start()
        try:
            self.assertTrue(entered.wait(1))
            self.announce(1)
            self.lights.accept(modern(command()))
            self.lights.step()
            self.assertEqual(len(self.ha.calls), 1)
        finally:
            release.set(); reader.join(2)
        self.assertFalse(reader.is_alive())

    def test_epoch_switch_does_not_repeat_a_service_or_read_early(self):
        self.announce(1)
        self.lights.accept(modern(command(transition_ms=2000)))
        self.lights.step()
        self.announce(1, epoch="3")
        self.assertEqual(self.lights.accept(modern(command(), epoch="3")), 0)
        self.clock += 3.99
        self.assertFalse(self.lights.aux_step(False))
        self.clock += .01
        self.lights.aux_step(False); self.lights.aux_step(False)
        self.assertEqual(len(self.ha.calls), 1)
        self.assertEqual(self.gateway.posts[-1][2]["epoch"], "3")

    def test_independent_timing_uses_two_calls_and_one_feedback(self):
        self.announce(1)
        cmd = command(HAS_LEVEL | COLOR_CCT, level=5000, cct=3000,
                      level_delay_ms=0, level_transition_ms=1200, color_delay_ms=1000, color_transition_ms=300)
        self.lights.accept(modern(cmd))
        self.lights.step()
        self.assertEqual(self.ha.calls[0][1]["transition"], 1.2)
        self.assertFalse(self.lights.aux_step(False))
        self.clock += 1
        self.lights.step(); self.lights.aux_step(False)
        self.assertEqual(self.ha.calls[1][1]["transition"], .3)
        self.assertEqual(len(self.gateway.posts), 1)
        self.assertEqual(self.gateway.posts[0][2]["kind"], "applied")
        self.clock += 2.29
        self.assertFalse(self.lights.aux_step(False))
        self.clock += .01
        self.assertTrue(self.lights.aux_step(False))

    def test_protocol_feedback_failure_and_unavailable_read_are_isolated(self):
        self.announce(1)
        self.lights.accept(modern(command()))
        self.lights.step()
        original = self.gateway.request
        def broken(*args, **kwargs):
            self.gateway.request = original
            raise http.client.IncompleteRead(b"x", 2)
        self.gateway.request = broken
        self.lights.aux_step(False); self.lights.aux_step(False)
        self.assertEqual(len(self.ha.calls), 1)
        self.ha.state = {"state": "unavailable", "attributes": {}}
        self.clock += 3
        for _ in range(3): self.lights.aux_step(False)
        self.assertFalse(any(p[2].get("kind") == "observed" for p in self.gateway.posts))
        self.assertIn("unavailable", self.lights.status()["last_error"])

    def test_positive_generation_without_pending_command_can_be_observed(self):
        c = context((4321, "light.office_hue", 5))
        c["zones"][0]["pending"] = False
        self.assertTrue(self.lights.accept_context(c))
        self.lights.aux_step(False); self.lights.aux_step(False)
        self.assertEqual(self.gateway.posts[-1][2]["generation"], 5)
        self.assertEqual(self.gateway.posts[-1][2]["kind"], "observed")
        self.assertEqual(self.ha.calls, [])

    def test_disable_reenable_during_get_requeues_unsent_service(self):
        self.announce(1)
        original = self.ha.request
        def interrupted(method, path, body=None):
            if method == "GET":
                self.ha.request = original
                self.announce(1, disabled=[4321])
                self.announce(1)
                self.assertEqual(self.lights.accept(modern(command())), 1)
            return original(method, path, body)
        self.ha.request = interrupted
        self.lights.accept(modern(command()))
        self.lights.step()
        self.assertEqual(self.ha.calls, [])
        self.lights.step()
        self.assertEqual(len(self.ha.calls), 1)

    def test_stale_observation_cannot_return_after_disable_reenable(self):
        self.announce(0)
        self.lights.levels[4321] = 8000
        original = self.ha.request
        def interrupted(method, path, body=None):
            if method == "GET":
                self.ha.request = original
                self.announce(0, disabled=[4321])
                self.announce(0)
            return original(method, path, body)
        self.ha.request = interrupted
        self.lights.aux_step(False)
        self.assertEqual(self.gateway.posts, [])
        self.assertEqual(self.lights.levels[4321], 8000)
        self.lights.aux_step(False); self.lights.aux_step(False)
        self.assertEqual(len(self.gateway.posts), 1)
        self.assertEqual(self.lights.levels[4321], 5020)

    def test_reconnect_to_legacy_gateway_uses_legacy_feedback(self):
        self.announce(0)
        self.lights.stream_start()
        self.assertEqual(self.lights.accept(frame(command())), 1)
        self.lights.step(); self.lights.aux_step(False)
        self.assertEqual(self.gateway.posts[-1][0], "/api/zones/applied")

    def test_feed_delivers_context_to_fallback_and_status(self):
        feed = CcxFeed(None)
        feed.ha_lights = self.lights
        received = []
        feed.fallback = type("Fallback", (), {"stream_start": lambda _: None, "accept_context": lambda _, c: received.append(c)})()
        c = context((4321, "light.office_hue", 0), disabled=[1234])
        lines = ["event: zone_context", "data: " + json.dumps(c), ""]
        class Response:
            def readline(_, limit): return (lines.pop(0) + "\n").encode() if lines else b""
        with self.assertRaises(ConnectionError): feed._consume(Response())
        self.assertEqual(received, [c])
        self.assertIn("ha_lights", feed.read(0))
        self.assertEqual(feed.read(0)["ha_lights"]["feedback_queued"], 1)

    def test_workers_expose_liveness_and_recover_from_unexpected_error(self):
        count = []
        def step():
            count.append(1)
            if len(count) == 1: raise RuntimeError("worker fault")
            return False
        with self.assertLogs("ha_lights", "ERROR"):
            self.lights.run_worker(step)
        self.assertEqual(len(count), 2)
        self.assertIn("worker fault", self.lights.status()["last_error"])
        self.lights.start()
        try:
            self.assertTrue(self.lights.status()["worker_alive"])
            self.assertTrue(self.lights.status()["feedback_worker_alive"])
        finally:
            self.lights.stop()
        self.assertFalse(self.lights.status()["worker_alive"])

    def test_colour_first_independent_timing_preserves_fades(self):
        self.announce(1)
        cmd = command(HAS_LEVEL | COLOR_CCT, level=5000, cct=3000,
                      level_delay_ms=1000, level_transition_ms=300, color_delay_ms=0, color_transition_ms=2000)
        self.lights.accept(modern(cmd))
        self.lights.step()
        self.assertEqual((self.ha.calls[0][1]["color_temp_kelvin"], self.ha.calls[0][1]["transition"]), (3000, 2))
        self.clock += 1
        self.lights.step(); self.lights.aux_step(False)
        self.assertEqual(self.ha.calls[1][1]["transition"], .3)
        self.clock += 2.99
        self.assertFalse(self.lights.aux_step(False))
        self.clock += .01
        self.assertTrue(self.lights.aux_step(False))


if __name__ == "__main__":
    unittest.main()
