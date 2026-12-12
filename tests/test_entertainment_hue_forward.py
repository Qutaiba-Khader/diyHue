"""Entertainment relay to a real Hue bridge.

A fake bridge answers the HTTP requests and a fake openssl takes the DTLS
frames; nothing touches the network.

Run with: PYTHONPATH=BridgeEmulator:tests python -m unittest test_entertainment_hue_forward
"""
from io import BytesIO
import gc
import json
from pathlib import Path
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import requests

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "BridgeEmulator"))

CONFIG = {}
config_manager = SimpleNamespace(bridgeConfig=SimpleNamespace(
    yaml_config=CONFIG, mark_dirty=Mock(), save_config=Mock()))
sys.modules["configManager"] = config_manager

import logManager  # noqa: E402
logManager.logger.configure_logger("CRITICAL")
from HueObjects import eventstream  # noqa: E402
from HueObjects.Light import Light  # noqa: E402
from HueObjects.EntertainmentConfiguration import EntertainmentConfiguration  # noqa: E402
from lights.protocols import hue  # noqa: E402
from services import entertainment, entertainment_stream  # noqa: E402

IP = "192.0.2.20"
USER = "u" * 40


def response(body, status=200, headers=None):
    return SimpleNamespace(status_code=status, json=lambda: body, text=json.dumps(body), headers=headers or {})


class FakeBridge:
    """A real bridge with a strip (light 4), a second strip (5) and a bulb (8)."""

    def __init__(self, schemes=("https",)):
        self.schemes = schemes
        self.calls = []
        self.lights = {
            "4": {"name": "TV strip", "type": "Extended color light", "modelid": "LCX002", "uniqueid": "00:17:88:01:00:00:00:04-0b"},
            "5": {"name": "Right", "type": "Extended color light", "modelid": "LST002", "uniqueid": "00:17:88:01:00:00:00:05-0b"},
            "8": {"name": "Bulb", "type": "Dimmable light", "modelid": "LWB014", "uniqueid": "00:17:88:01:00:00:00:08-0b"},
        }
        self.groups = {"7": {"name": "TV", "type": "Entertainment", "lights": ["4", "5"]},
                       "9": {"name": "TV", "type": "Room", "lights": ["4"]}}

    def request(self, method, url, **kwargs):
        scheme, rest = url.split("://", 1)
        path = rest[rest.index("/"):]
        self.calls.append((method, scheme, path))
        if scheme not in self.schemes:
            raise requests.exceptions.ConnectionError(scheme + " refused")
        if method == "put":
            return response([{"success": {}}])
        return response(self.lights if path.rstrip("/").endswith("/lights") else self.groups)

    def patch(self, case):
        hue._scheme.clear()
        case.addCleanup(hue._scheme.clear)
        for method in ("get", "put"):
            p = patch.object(hue.requests, method, side_effect=lambda url, _m=method, **kw: self.request(_m, url, **kw))
            p.start()
            case.addCleanup(p.stop)
        return self


class MirrorTestCase(unittest.TestCase):
    def setUp(self):
        CONFIG.clear()
        CONFIG.update({"lights": {}, "groups": {}, "behavior_instance": {}, "apiUsers": {},
                       "config": {"ipaddress": "127.0.0.1", "mqtt": {},
                                  "hue": {"ip": IP, "hueUser": USER, "hueKey": "00ff"}}})
        self.group = EntertainmentConfiguration({"id_v1": "5", "name": "TV"})
        CONFIG["groups"]["5"] = self.group
        eventstream.clear()

    def tearDown(self):
        CONFIG["groups"].clear()
        self.group = None
        gc.collect()
        CONFIG.clear()

    def add_mirror(self, real_id, model="LCT015", position=(0.0, 0.0), **cfg):
        lid = str(len(CONFIG["lights"]) + 1)
        light = Light({"id_v1": lid, "modelid": model, "name": "Mirror " + real_id, "protocol": "hue",
                       "protocol_cfg": {"ip": IP, "hueUser": USER, "id": real_id,
                                        "uniqueid": "00:17:88:01:00:00:00:0%s-0b" % real_id, **cfg}})
        CONFIG["lights"][lid] = light
        self.group.add_light(light)
        self.group.locations[light] = [{"x": position[0], "y": 1.0, "z": position[1]}]
        return light


def v1_entries(frame):
    """{light id: (r, g, b)} of a v1 HueStream frame, 16 bit per colour."""
    body = frame[16:]
    return {int.from_bytes(body[i + 1:i + 3], "big"): tuple(int.from_bytes(body[i + 3 + n:i + 5 + n], "big") for n in (0, 2, 4))
            for i in range(0, len(body), 9)}


class ForwardV1Tests(MirrorTestCase):
    def relay(self, bridge):
        self.client = Mock(stdin=BytesIO(), stderr=BytesIO())
        self.client.poll.return_value = None
        relay = entertainment.HueConnection(IP)
        with patch.object(entertainment, "Popen", return_value=self.client), patch.object(entertainment, "sleep"):
            relay.connect(7, {4: [], 5: []})
        return relay

    def test_frame_keeps_16_bit_colours(self):
        relay = self.relay(FakeBridge().patch(self))
        self.assertTrue(relay._connected)
        relay.send({4: [0x1234, 0, 65535], 5: [257, 514, 771]}, 7)
        frame = self.client.stdin.getvalue()
        self.assertEqual(frame[:16], b"HueStream" + bytes([1, 0, 0, 0, 0, 0, 0]))
        self.assertEqual(frame[16:25], bytes([0, 0, 4, 0x12, 0x34, 0, 0, 255, 255]))
        self.assertEqual(v1_entries(frame), {4: (0x1234, 0, 65535), 5: (257, 514, 771)})

    def test_light_without_a_colour_yet_and_out_of_range_values(self):
        relay = self.relay(FakeBridge().patch(self))
        relay.send({4: [], 5: [70000, -1, 12.7], 300: [1, 2, 3]}, 7)
        self.assertEqual(v1_entries(self.client.stdin.getvalue()), {5: (65535, 0, 12), 300: (1, 2, 3)})


class WorkerForwardTests(MirrorTestCase):
    """The whole stream worker: client frame in, frame to the real bridge out."""

    def run_worker(self, payload):
        self.group.stream["active"] = True
        server = Mock(stdout=BytesIO(payload), stderr=BytesIO(), pid=1)
        server.poll.return_value = None
        self.client = Mock(stdin=BytesIO(), stderr=BytesIO())
        self.client.poll.return_value = None
        procs = [server, self.client]
        user = SimpleNamespace(username="test-user", client_key="00ff")
        with patch.object(entertainment, "Popen", side_effect=lambda *a, **k: procs.pop(0)), \
                patch.object(entertainment, "_OWN_PROCS", []), \
                patch.object(entertainment, "_wait_udp_bound", return_value=True), \
                patch.object(entertainment, "sleep"), \
                patch.object(entertainment_stream.socket, "socket", return_value=Mock()), \
                patch.object(entertainment.select, "select", return_value=([server.stdout], [], [])):
            entertainment.entertainmentService(self.group, user)

    def frame(self, colours, colorspace=0):
        out = bytearray(b"HueStream") + bytes([2, 0, 0, 0, 0, colorspace, 0]) + b"x" * 36
        for cid, colour in enumerate(colours):
            out += bytes([cid]) + b"".join(v.to_bytes(2, "big") for v in colour)
        return bytes(out)

    def test_rgb_colours_reach_the_real_bridge_with_all_16_bits(self):
        FakeBridge(schemes=("http",)).patch(self)
        self.add_mirror("4")
        self.add_mirror("5", position=(1.0, 1.0))
        self.run_worker(self.frame([(0x0102, 0x8000, 0xFFFF), (1, 2, 3)]))
        self.assertEqual(v1_entries(self.client.stdin.getvalue()), {4: (0x0102, 0x8000, 0xFFFF), 5: (1, 2, 3)})

    def test_xy_colours_are_converted_and_widened(self):
        FakeBridge().patch(self)
        self.add_mirror("4")
        self.run_worker(self.frame([(int(0.3127 * 65535), int(0.3290 * 65535), 65535)], colorspace=1))
        colour = v1_entries(self.client.stdin.getvalue())[4]
        self.assertTrue(all(v % 257 == 0 for v in colour))   # 8 bit from the conversion, spread over 16
        self.assertGreater(min(colour), 150 * 257)           # white


if __name__ == "__main__":
    unittest.main()
