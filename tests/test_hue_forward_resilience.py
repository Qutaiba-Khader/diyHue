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
    SPEC = {"schema": 1, "mode": "sdr"}

    def box(self):
        return entertainment._BoxColours()

    def test_spec_is_taken(self):
        b = self.box()
        b.take({"tvspec": self.SPEC, "tvtype": "sdr", "philipsBri": 0.5}, 100.0)
        self.assertTrue(b.on)
        self.assertEqual((b.spec, b.bri), (self.SPEC, 0.5))

    def test_hue_strips_restart_keeps_the_last_spec_for_the_grace_time(self):
        b = self.box()
        b.take({"tvspec": self.SPEC, "tvtype": "sdr"}, 100.0)
        b.take({"tvspec": None, "tvtype": None}, 103.0)     # hue-strips just restarted: nothing from the TV yet
        self.assertTrue(b.on)
        self.assertEqual(b.spec, self.SPEC)
        b.take({"tvspec": None, "tvtype": None}, 110.5)     # still nothing after the grace time: off
        self.assertFalse(b.on)
        self.assertIsNone(b.spec)

    def test_tile_switched_off_is_off_at_once(self):
        b = self.box()
        b.take({"tvspec": self.SPEC, "tvtype": "sdr"}, 100.0)
        b.take({"tvspec": None, "tvtype": "sdr"}, 101.0)
        self.assertFalse(b.on)

    def test_nothing_at_start_is_off(self):
        b = self.box()
        b.take({"tvspec": None, "tvtype": None}, 5.0)
        self.assertFalse(b.on)

    def test_hue_strips_is_not_imported(self):
        self.assertNotIn("hue_strips", sys.modules)


if __name__ == "__main__":
    unittest.main()
