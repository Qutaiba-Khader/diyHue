"""Forwarding to a real Hue bridge while it is unreachable, and the hue-strips colour spec (local patches 2026-12-13).

Run with: PYTHONPATH=BridgeEmulator:tests python -m unittest test_hue_forward_resilience
"""
from io import BytesIO
import gc
from pathlib import Path
import sys
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "BridgeEmulator"))

from test_entertainment_stream import CONFIG, v2_frame  # noqa: E402  (also installs the configManager stub)
from HueObjects import eventstream  # noqa: E402
from HueObjects.Light import Light  # noqa: E402
from HueObjects.EntertainmentConfiguration import EntertainmentConfiguration  # noqa: E402
from services import entertainment, entertainment_stream  # noqa: E402

REAL_BRIDGE = "192.0.2.77"


class FakeRelay:
    """Stands in for HueConnection: a real bridge that refuses (or accepts) the DTLS session."""
    accept = False
    made = []

    def __init__(self, ip, user=None, key=None):
        self._ip, self._connected, self._stop, self._busy = ip, False, False, False
        self.connects, self.sent, self.disconnects = 0, [], 0
        FakeRelay.made.append(self)

    def connect(self, hueGroup, *lights):
        self.connects += 1
        self._connected = FakeRelay.accept

    def send(self, lights, hueGroup):
        self.sent.append({k: list(v) for k, v in lights.items()})

    def disconnect(self):
        self.disconnects += 1
        self._connected = False

    def kill(self):
        self._connected = False


class UnreachableBridgeTests(unittest.TestCase):
    """The frame loop with one mirrored Philips light and one native strip."""

    def setUp(self):
        CONFIG.clear()
        CONFIG.update({"lights": {}, "groups": {}, "behavior_instance": {}, "apiUsers": {},
                       "config": {"ipaddress": "127.0.0.1", "mqtt": {},
                                  "hue": {"ip": REAL_BRIDGE, "hueUser": "real-user", "hueKey": "00aa"}}})
        self.group = EntertainmentConfiguration({"id_v1": "5", "name": "TV"})
        CONFIG["groups"]["5"] = self.group
        self.user = SimpleNamespace(username="test-user", client_key="00ff")
        self.native = self.add_light("native_multi", {"ip": "192.0.2.9", "light_nr": 1}, "LCT015")
        self.mirror = self.add_light("hue", {"ip": REAL_BRIDGE, "hueUser": "real-user", "id": "7"}, "LCT015")
        eventstream.clear()
        entertainment.lastAppliedFrame.clear()
        self.udp = Mock()
        self.rest = Mock()
        FakeRelay.made, FakeRelay.accept = [], False
        for name, value in (("_OWN_PROCS", []), ("_UDP_SOCKET", self.udp), ("updateNonUdpLight", self.rest),
                            ("HueConnection", FakeRelay)):
            p = patch.object(entertainment, name, value)
            p.start()
            self.addCleanup(p.stop)

    def tearDown(self):
        CONFIG["groups"].clear()
        self.group = None
        gc.collect()
        CONFIG.clear()

    def add_light(self, protocol, cfg, model):
        lid = str(len(CONFIG["lights"]) + 1)
        light = Light({"id_v1": lid, "modelid": model, "name": "L" + lid, "protocol": protocol, "protocol_cfg": cfg})
        CONFIG["lights"][lid] = light
        self.group.add_light(light)
        return light

    def run_worker(self, frames, plan):
        self.group.stream["active"] = True
        proc = Mock(stdout=BytesIO(b""), stderr=BytesIO(), pid=1234)
        proc.poll.return_value = None
        chunks = iter(frames)
        with patch.object(entertainment, "Popen", return_value=proc), \
                patch.object(entertainment, "_wait_udp_bound", return_value=True), \
                patch.object(entertainment, "_chunk_reader", return_value=lambda: next(chunks, b"")), \
                patch.object(entertainment, "plan_hue_forward", side_effect=plan) as planner, \
                patch.object(entertainment_stream.socket, "socket", return_value=Mock()), \
                patch.object(entertainment.select, "select", return_value=([proc.stdout], [], [])):
            entertainment.entertainmentService(self.group, self.user)
        return planner

    def frame(self):
        return v2_frame([(0, 65535, 0, 0), (1, 0, 65535, 0)])

    def test_bridge_unreachable_at_start_never_uses_rest(self):
        planner = self.run_worker([self.frame()] * 5, plan=lambda *a, **k: None)
        self.rest.assert_not_called()                       # was: one blocking REST request per frame
        self.assertEqual(self.udp.sendto.call_count, 5)     # the native strip got every frame
        self.assertEqual(FakeRelay.made, [])
        self.assertEqual(planner.call_count, 1)             # the retry waits its 5 s, in its own thread

    def test_refused_dtls_at_start_keeps_the_lights_on_the_relay(self):
        plan = {"ip": REAL_BRIDGE, "group": 3, "lights": [7], "v2": None}
        self.run_worker([self.frame()] * 4, plan=lambda *a, **k: plan)
        self.rest.assert_not_called()
        relay = FakeRelay.made[0]
        self.assertFalse(relay._connected)
        self.assertEqual(len(relay.sent), 4)                # send() is where the reconnect starts
        self.assertEqual(relay.sent[-1][7], [0.0, 255.0, 0.0])
        self.assertEqual(self.udp.sendto.call_count, 4)
        self.assertEqual(relay.disconnects, 1)              # closed at the stream's end

    def test_bridge_found_later_takes_the_lights_over(self):
        plan = {"ip": REAL_BRIDGE, "group": 3, "lights": [7], "v2": None}
        answers = [None, plan]                              # start: unreachable; the retry: found
        calls = []

        def planner(group, relayout=True, log=None):
            calls.append(relayout)
            return answers.pop(0)

        def slow_frames():                                  # frames until the relay got one (at most 2 s)
            end = time.monotonic() + 2
            while time.monotonic() < end and not (FakeRelay.made and FakeRelay.made[0].sent):
                time.sleep(0.005)
                yield self.frame()

        FakeRelay.accept = True
        with patch.object(entertainment._LateHueForward, "FAST_S", 0.02):
            self.run_worker(slow_frames(), plan=planner)
        self.rest.assert_not_called()
        self.assertEqual(calls, [True, False])              # the retry never changes the channels of a running stream
        relay = FakeRelay.made[0]
        self.assertEqual(relay.sent[-1][7], [0.0, 255.0, 0.0])
        self.assertEqual(relay.disconnects, 1)

    def test_mirror_outside_the_real_area_gets_rest_from_the_worker_not_the_frame_loop(self):
        outside = self.add_light("hue", {"ip": REAL_BRIDGE, "hueUser": "real-user", "id": "8"}, "LCT015")
        plan = {"ip": REAL_BRIDGE, "group": 3, "lights": [7], "v2": None}    # light 8 is not in the real area
        FakeRelay.accept = True
        sent = []

        def slow_frames():
            end = time.monotonic() + 2
            while time.monotonic() < end and not sent:
                time.sleep(0.005)
                yield v2_frame([(0, 65535, 0, 0), (1, 0, 65535, 0), (2, 0, 0, 65535)])

        with patch.object(entertainment.hue_protocol, "bridge_request",
                          lambda method, ip, path, **k: sent.append((path, k["json"]))):
            self.run_worker(slow_frames(), plan=lambda *a, **k: plan)
        self.rest.assert_not_called()                       # never the blocking path
        self.assertEqual(sent[0][0], "/api/real-user/lights/8/state")
        self.assertTrue(sent[0][1]["on"])
        self.assertNotIn(8, FakeRelay.made[0].sent[-1])     # the relay carries only the area's lights
        self.assertEqual(outside.state["mode"], "homeautomation")

    def test_no_rest_while_the_bridge_is_still_looked_for(self):
        with patch.object(entertainment.hue_protocol, "bridge_request") as request:
            self.run_worker([self.frame()] * 5, plan=lambda *a, **k: None)
            time.sleep(0.1)
        request.assert_not_called()

    def test_stream_end_during_a_retry_leaves_no_relay(self):
        session = {"hue": None}
        late = entertainment._LateHueForward(self.group, session, {}, {}, {})
        late.stop()
        with patch.object(entertainment, "plan_hue_forward",
                          return_value={"ip": REAL_BRIDGE, "group": 3, "lights": [7], "v2": None}):
            late._run()
        self.assertIsNone(session["hue"])
        self.assertEqual(FakeRelay.made[0].connects, 0)
        self.assertIsNone(late.poll(time.monotonic() + 100))


class RelaySendTests(unittest.TestCase):
    """HueConnection.send with no session: nothing is written, a reconnect is asked for (at most every 5 s)."""

    def setUp(self):
        CONFIG.clear()
        CONFIG.update({"config": {"hue": {"ip": REAL_BRIDGE, "hueUser": "u", "hueKey": "00aa"}}})

    def tearDown(self):
        CONFIG.clear()

    def test_not_connected_asks_for_a_reconnect_without_blocking(self):
        h = entertainment.HueConnection(REAL_BRIDGE)
        started = []
        with patch.object(entertainment.HueConnection, "connect", lambda self, *a: (time.sleep(0.05), started.append(a))):
            t0 = time.monotonic()
            for _ in range(50):
                h.send({7: [1.0, 2.0, 3.0]}, 3)
            self.assertLess(time.monotonic() - t0, 0.04)    # the frame path never waits for the bridge
            time.sleep(0.15)
            h.send({7: [1.0, 2.0, 3.0]}, 3)                 # inside the 5 s: no second try
            time.sleep(0.1)
        self.assertEqual(started, [(3,)])

    def test_no_reconnect_after_the_stream_end(self):
        h = entertainment.HueConnection(REAL_BRIDGE)
        h._stop = True
        with patch.object(entertainment.HueConnection, "connect") as connect:
            h.send({7: [1.0, 2.0, 3.0]}, 3)
            time.sleep(0.05)
        connect.assert_not_called()


class BoxSpecGraceTests(unittest.TestCase):
    """What diyHue does with hue-strips' GET /box answers (the TV app's formula for the Philips lights)."""
    # a complete formula: one that cannot be made ready (tv_colour.prepare) is refused, colours go out as sent
    SPEC = {"schema": 1, "mode": "sdr", "hdrBoost": {"on": False},
            "colour": {"contrastPct": 100, "gains": [1, 1, 1], "depthPct": 100, "depth7": [100] * 7, "gamutFit": True}}

    def setUp(self):
        path = str(Path(__file__).resolve().parents[1] / "local" / "hue-strips")   # tv_colour; /opt/hue-strips on the Pi
        sys.path.insert(0, path)
        self.addCleanup(sys.path.remove, path)

    def test_spec_that_cannot_be_used_is_refused(self):
        b = entertainment._BoxColours()
        b.take({"tvspec": {"schema": 1, "mode": "sdr"}, "tvtype": "sdr", "uptimeS": 500.0}, 100.0)
        self.assertFalse(b.on)
        self.assertEqual(tuple(b.apply_f(10.0, 20.0, 30.0)), (10.0, 20.0, 30.0))

    def box(self):
        b = entertainment._BoxColours()
        b.take({"tvspec": self.SPEC, "tvtype": "sdr", "philipsBri": 0.5, "uptimeS": 500.0}, 100.0)
        return b

    def test_spec_is_taken(self):
        b = self.box()
        self.assertTrue(b.on)
        self.assertEqual((b.spec, b.bri), (self.SPEC, 0.5))

    def test_hue_strips_restart_keeps_the_last_spec_only_while_it_is_young(self):
        b = self.box()
        b.take({"tvspec": None, "tvtype": None, "uptimeS": 1.2}, 103.0)    # just restarted: nothing from the TV yet
        self.assertTrue(b.on)
        self.assertEqual(b.spec, self.SPEC)
        b.take({"tvspec": None, "tvtype": None, "uptimeS": 10.4}, 112.0)   # up 10 s and still nothing: off
        self.assertFalse(b.on)
        self.assertIsNone(b.spec)

    def test_spec_expired_by_hue_strips_is_dropped_at_once(self):
        b = self.box()                                                     # the TV app stopped answering (6 s there)
        b.take({"tvspec": None, "tvtype": None, "uptimeS": 506.0}, 101.0)
        self.assertFalse(b.on)
        self.assertIsNone(b.spec)

    def test_old_hue_strips_without_uptime_gets_no_grace(self):
        b = self.box()
        b.take({"tvspec": None, "tvtype": None}, 101.0)
        self.assertFalse(b.on)

    def test_tile_switched_off_is_off_at_once(self):
        b = self.box()
        b.take({"tvspec": None, "tvtype": "sdr", "uptimeS": 2.0}, 101.0)
        self.assertFalse(b.on)

    def test_nothing_at_start_is_off(self):
        b = entertainment._BoxColours()
        b.take({"tvspec": None, "tvtype": None, "uptimeS": 1.0}, 5.0)
        self.assertFalse(b.on)

    def test_hue_strips_is_not_imported(self):
        self.assertNotIn("hue_strips", sys.modules)


class RestWorkerTests(unittest.TestCase):
    """A mirrored light outside the real area: REST from the worker, never from the frame loop."""

    def light(self, lid="9", ip=REAL_BRIDGE):
        return SimpleNamespace(id_v1=lid, protocol_cfg={"ip": ip, "hueUser": "u", "id": lid},
                               state={"on": True, "bri": 100, "xy": [0.3, 0.3]})

    def worker(self):
        w = entertainment._HueRestWorker()
        w._thread = SimpleNamespace()  # no thread: the test drives step() with its own clock
        return w

    def test_newest_value_wins_and_the_rate_is_limited(self):
        w, light, calls = self.worker(), self.light(), []
        with patch.object(entertainment.hue_protocol, "bridge_request", lambda *a, **k: calls.append((a, k))):
            for i in range(60):                      # one second of frames
                light.state["bri"] = 100 + i
                w.put(light)
                w.step(10.0 + i / 60.0)
        self.assertIn(len(calls), (4, 5))            # about 4-5 a second, not 60
        self.assertEqual(calls[0][0][:2], ("put", REAL_BRIDGE))
        self.assertEqual(calls[0][0][2], "/api/u/lights/9/state")
        self.assertEqual(calls[-1][1]["timeout"], (0.5, 1.0))
        self.assertGreater(calls[-1][1]["json"]["bri"], 150)   # a late value, never a queue of old ones
        self.assertEqual(len(w._pending), 1)                   # only the newest waits

    def test_unchanged_state_is_not_sent_again_and_black_is_off(self):
        w, light, calls = self.worker(), self.light(), []
        with patch.object(entertainment.hue_protocol, "bridge_request", lambda *a, **k: calls.append(k["json"])):
            for t in (1.0, 2.0, 3.0):
                w.put(light)
                w.step(t)
            light.state["on"] = False
            w.put(light)
            w.step(4.0)
        self.assertEqual(calls, [{"on": True, "bri": 100, "xy": [0.3, 0.3], "transitiontime": 2},
                                 {"on": False, "transitiontime": 2}])

    def test_dead_bridge_is_left_alone_for_the_backoff_and_put_never_waits(self):
        w, light, calls = self.worker(), self.light(), []

        def dead(*a, **k):
            calls.append(1)
            raise OSError("no route")

        with patch.object(entertainment.hue_protocol, "bridge_request", dead):
            t0 = time.monotonic()
            for i in range(300):                     # five seconds of frames
                light.state["bri"] = 1 + i % 200
                w.put(light)
                w.step(20.0 + i / 60.0)
            self.assertLess(time.monotonic() - t0, 0.5)
        self.assertEqual(len(calls), 1)              # one try, then 5 s of quiet

    def test_stop_waits_for_a_request_on_its_way_and_nothing_is_sent_after_it(self):
        w, light, events = entertainment._HueRestWorker(), self.light(), []

        def slow(*a, **k):
            events.append("put starts")
            time.sleep(0.3)
            events.append("put done")

        with patch.object(entertainment.hue_protocol, "bridge_request", slow):
            w.put(light)
            end = time.monotonic() + 2
            while not events and time.monotonic() < end:
                time.sleep(0.005)
            light.state["bri"] = 200
            w.put(light)                                 # a newer value waits behind the request on its way
            w.stop()                                     # the stream ends here
            events.append("stopped")                     # ... the after-stream preference would be applied now
            w.put(light)                                 # nothing is taken after the stop
            time.sleep(0.4)
        self.assertEqual(events, ["put starts", "put done", "stopped"])
        self.assertEqual(w._pending, {})
        self.assertFalse(w._thread.is_alive())

    def test_stop_between_taking_a_value_and_sending_it_sends_nothing(self):
        w, light, calls = self.worker(), self.light(), []
        real_take = w._take

        def take_then_stop(key, now):
            item = real_take(key, now)
            w._stopped = True                            # the stream ends right after the value was taken
            return item

        w._take = take_then_stop
        with patch.object(entertainment.hue_protocol, "bridge_request", lambda *a, **k: calls.append(1)):
            w.put(light)
            w.step(1.0)
        self.assertEqual(calls, [])

    def test_value_written_while_the_old_one_is_sent_is_not_lost(self):
        w, light, calls = self.worker(), self.light(), []

        def request(*a, **k):
            calls.append(k["json"]["bri"])
            if len(calls) == 1:                          # the frame loop writes a newer value during the request
                light.state["bri"] = 222
                w.put(light)

        with patch.object(entertainment.hue_protocol, "bridge_request", request):
            w.put(light)
            w.step(1.0)
            self.assertEqual(w._pending["9"][2], 222)    # still waiting, not removed with the old one
            w.step(2.0)
        self.assertEqual(calls, [100, 222])

    def test_put_starts_one_thread_that_sends_and_stops(self):
        w, light, calls = entertainment._HueRestWorker(), self.light(), []
        with patch.object(entertainment.hue_protocol, "bridge_request", lambda *a, **k: calls.append(1)):
            t0 = time.monotonic()
            for _ in range(100):
                w.put(light)
            self.assertLess(time.monotonic() - t0, 0.05)
            thread = w._thread
            end = time.monotonic() + 2
            while not calls and time.monotonic() < end:
                time.sleep(0.01)
            w.stop()
            thread.join(1)
        self.assertEqual(len(calls), 1)
        self.assertFalse(thread.is_alive())


if __name__ == "__main__":
    unittest.main()
