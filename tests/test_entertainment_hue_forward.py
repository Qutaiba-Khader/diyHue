"""Mirrors of a real Hue bridge's lights: model, channels and the entertainment relay.

A fake bridge answers the v1 and v2 requests and a fake openssl takes the
DTLS frames; nothing touches the network.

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
from lights import discover  # noqa: E402
from lights.protocols import hue  # noqa: E402
from services import entertainment, entertainment_stream  # noqa: E402

IP = "192.0.2.20"
USER = "u" * 40
AREA_ID = "11111111-2222-3333-4444-555555555555"
STRIP_POSITIONS = [(-0.4, -0.4), (-0.4, 0.0), (-0.4, 0.4), (0.0, 0.4), (0.4, 0.4), (0.4, 0.0), (0.4, -0.4)]


def response(body, status=200, headers=None):
    return SimpleNamespace(status_code=status, json=lambda: body, text=json.dumps(body), headers=headers or {})


class FakeBridge:
    """A real bridge: a 7-segment gradient strip (light 4), a plain strip (5) and a bulb (8)."""

    def __init__(self, schemes=("https",), v2=True, app_id="app-id"):
        self.schemes, self.v2, self.app_id = schemes, v2, app_id
        self.calls = []
        self.lights = {
            "4": {"name": "TV strip", "type": "Extended color light", "modelid": "LCX002", "uniqueid": "00:17:88:01:00:00:00:04-0b"},
            "5": {"name": "Right", "type": "Extended color light", "modelid": "LST002", "uniqueid": "00:17:88:01:00:00:00:05-0b"},
            "8": {"name": "Bulb", "type": "Dimmable light", "modelid": "LWB014", "uniqueid": "00:17:88:01:00:00:00:08-0b"},
        }
        self.groups = {"7": {"name": "TV", "type": "Entertainment", "lights": ["4", "5"]},
                       "9": {"name": "TV", "type": "Room", "lights": ["4"]}}
        self.gradient = {"4": 5}
        # channel -> members (light, segment); channel 3 is shared by both lights
        self.channels = [[("4", i)] for i in range(7)]
        self.channels[3].append(("5", 0))
        self.positions = list(STRIP_POSITIONS)
        self.area_group = "7"

    def v2_resource(self, name):
        if name == "light":
            return [dict({"id": "light-" + i, "id_v1": "/lights/" + i, "owner": {"rid": "dev-" + i, "rtype": "device"}},
                         **({"gradient": {"points_capable": self.gradient[i]}} if i in self.gradient else {}))
                    for i in self.lights]
        if name == "entertainment":
            return [{"id": "ent-" + i, "owner": {"rid": "dev-" + i, "rtype": "device"},
                     "segments": {"configurable": False, "max_segments": 7 if i in self.gradient else 1,
                                  "segments": [{"start": n, "length": 1} for n in range(7 if i in self.gradient else 1)]}}
                    for i in self.lights]
        return [{"id": AREA_ID, "id_v1": "/groups/" + self.area_group, "metadata": {"name": "TV"},
                 "channels": [{"channel_id": cid, "position": {"x": self.positions[cid][0], "y": 0.8, "z": self.positions[cid][1]},
                               "members": [{"index": seg, "service": {"rid": "ent-" + light, "rtype": "entertainment"}}
                                           for light, seg in members]}
                              for cid, members in enumerate(self.channels)]}]

    def request(self, method, url, **kwargs):
        scheme, rest = url.split("://", 1)
        path = rest[rest.index("/"):]
        self.calls.append((method, scheme, path))
        if scheme not in self.schemes:
            raise requests.exceptions.ConnectionError(scheme + " refused")
        if path.startswith("/clip/v2/") or path == "/auth/v1":
            if not self.v2:
                return response("not found", 404)
            if path == "/auth/v1":
                return response({}, headers={"hue-application-id": self.app_id} if self.app_id else {})
            if method == "put":
                return response({"data": []})
            return response({"errors": [], "data": self.v2_resource(path.rsplit("/", 1)[-1])})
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

    def channel_positions(self, light):
        return [(c["position"]["x"], c["position"]["z"]) for c in self.group.getV2Api()["channels"]
                if entertainment.getObject(c["members"][0]["service"]["rid"]) is light]


def v1_entries(frame):
    """{light id: (r, g, b)} of a v1 HueStream frame, 16 bit per colour."""
    body = frame[16:]
    return {int.from_bytes(body[i + 1:i + 3], "big"): tuple(int.from_bytes(body[i + 3 + n:i + 5 + n], "big") for n in (0, 2, 4))
            for i in range(0, len(body), 9)}


def v2_entries(frame):
    """{channel id: (r, g, b)} of a v2 HueStream frame, 16 bit per colour."""
    body = frame[52:]
    return {body[i]: tuple(int.from_bytes(body[i + 1 + n:i + 3 + n], "big") for n in (0, 2, 4))
            for i in range(0, len(body), 7)}


class DiscoveryTests(MirrorTestCase):
    def discover(self):
        found = []
        hue.discover(found, CONFIG["config"]["hue"])
        return {light["protocol_cfg"]["id"]: light for light in found}

    def test_gradient_light_gets_its_real_model(self):
        FakeBridge().patch(self)
        found = self.discover()
        self.assertEqual(found["4"]["modelid"], "LCX002")
        self.assertEqual(found["4"]["protocol_cfg"]["points_capable"], 5)
        self.assertEqual(found["4"]["protocol_cfg"]["segments"]["max_segments"], 7)
        self.assertEqual(found["5"]["modelid"], "LCT015")   # by type, as before
        self.assertEqual(found["8"]["modelid"], "LWB010")
        self.assertNotIn("points_capable", found["5"]["protocol_cfg"])

    def test_unknown_gradient_model_becomes_the_generic_gradient_strip(self):
        bridge = FakeBridge().patch(self)
        bridge.lights["4"]["modelid"] = "LCX099"
        self.assertEqual(self.discover()["4"]["modelid"], "LCX004")

    def test_bridge_without_v2_api_keeps_plain_models(self):
        FakeBridge(schemes=("http",), v2=False).patch(self)
        found = self.discover()
        self.assertEqual({i: light["modelid"] for i, light in found.items()}, {"4": "LCT015", "5": "LCT015", "8": "LWB010"})
        self.assertEqual(found["4"]["protocol_cfg"], {"ip": IP, "hueUser": USER, "modelid": "LCX002", "id": "4",
                                                      "uniqueid": "00:17:88:01:00:00:00:04-0b"})

    def test_rescan_updates_the_existing_mirror_instead_of_adding_one(self):
        FakeBridge().patch(self)
        light = self.add_mirror("4")
        found = self.discover()["4"]
        self.assertTrue(discover.is_light_matching(light, found))
        discover.update_light_ip(light, found)
        self.assertEqual(light.modelid, "LCX002")
        self.assertEqual(light.getV2Api()["gradient"]["points_capable"], 5)
        self.assertEqual(light.getV2Entertainment()["segments"]["max_segments"], 7)
        self.assertEqual(light.config["archetype"], "huelightstriptv")

    def test_rescan_keeps_a_model_chosen_by_the_user(self):
        FakeBridge().patch(self)
        play_bar = self.add_mirror("5", model="LCT024")       # not a gradient light on the real bridge
        other_strip = self.add_mirror("4", model="LCX004", points_capable=5)   # is one, another model chosen
        found = self.discover()
        for light, real_id in ((play_bar, "5"), (other_strip, "4")):
            self.assertTrue(discover.is_light_matching(light, found[real_id]))
            discover.update_light_ip(light, found[real_id])
        self.assertEqual((play_bar.modelid, other_strip.modelid), ("LCT024", "LCX004"))
        self.assertNotIn("points_capable", play_bar.protocol_cfg)


class LayoutTests(unittest.TestCase):
    def test_shared_channels_and_order_by_segment(self):
        area = {"channels": [
            {"channel_id": 0, "position": {"x": 1, "y": 0, "z": 1}, "members": [
                {"index": 2, "service": {"rid": "a"}}, {"index": 0, "service": {"rid": "b"}}]},
            {"channel_id": 1, "position": {"x": -1, "y": 0, "z": 1}, "members": [
                {"index": 0, "service": {"rid": "a"}}, {"index": 1, "service": {"rid": "a"}},
                {"index": 0, "service": {"rid": "stranger"}}]},
        ]}
        channels, positions = hue.area_layout(area, {"a": 4, "b": 5})
        self.assertEqual([(cid, sorted(sources)) for cid, _pos, sources in channels],
                         [(0, [(4, 1), (5, 0)]), (1, [(4, 0)])])
        self.assertEqual([p["x"] for p in positions[4]], [-1.0, 1.0])
        self.assertEqual(len(positions[5]), 1)


class PlanTests(MirrorTestCase):
    def test_mirror_follows_the_real_light_and_area(self):
        FakeBridge().patch(self)
        strip, right = self.add_mirror("4"), self.add_mirror("5", position=(1.0, 1.0))
        plan = entertainment.plan_hue_forward(self.group)
        self.assertEqual((plan["group"], sorted(plan["lights"])), (7, [4, 5]))
        self.assertEqual(strip.modelid, "LCX002")
        self.assertEqual(self.channel_positions(strip), STRIP_POSITIONS)
        self.assertEqual(self.channel_positions(right), [(1.0, 1.0)])   # one channel: stays where it was put here
        self.assertEqual(len(self.group.save()["locations"][strip.id_v1]), 7)
        config_manager.bridgeConfig.mark_dirty.assert_any_call("groups")

    def test_changed_real_area_is_followed_at_the_next_stream(self):
        bridge = FakeBridge().patch(self)
        strip = self.add_mirror("4")
        entertainment.plan_hue_forward(self.group)
        bridge.channels = [[("4", 0), ("4", 1)], [("4", 2), ("4", 3), ("4", 4)], [("4", 5), ("4", 6)]]
        bridge.positions = [(-0.5, 0.0), (0.0, 0.5), (0.5, 0.0)]
        entertainment.plan_hue_forward(self.group)
        self.assertEqual(self.channel_positions(strip), [(-0.5, 0.0), (0.0, 0.5), (0.5, 0.0)])
        bridge.channels = [[("4", 0)]]
        entertainment.plan_hue_forward(self.group)
        self.assertEqual(len(self.group.locations[strip]), 1)

    def test_hand_edited_gradient_light_is_left_as_it_is(self):
        FakeBridge().patch(self)
        strip = self.add_mirror("4", model="LCX004", points_capable=5)
        entertainment.plan_hue_forward(self.group)
        self.assertEqual((strip.modelid, strip.protocol_cfg["points_capable"]), ("LCX004", 5))
        self.assertEqual(len(self.channel_positions(strip)), 7)

    def test_bridge_without_v2_api_changes_nothing(self):
        FakeBridge(schemes=("http",), v2=False).patch(self)
        strip = self.add_mirror("4")
        plan = entertainment.plan_hue_forward(self.group)
        self.assertEqual((plan["group"], plan["lights"], plan["v2"]), (7, [4], None))
        self.assertEqual((strip.modelid, len(self.group.locations[strip])), ("LCT015", 1))

    def test_no_real_bridge_configured(self):
        self.add_mirror("4")
        for value in ({}, None, {"ip": IP}):
            CONFIG["config"]["hue"] = value
            with patch.object(hue.requests, "get", side_effect=AssertionError("no request expected")):
                self.assertIsNone(entertainment.plan_hue_forward(self.group))
        del CONFIG["config"]["hue"]
        self.assertIsNone(entertainment.plan_hue_forward(self.group))

    def test_unreachable_bridge_or_no_matching_area_forwards_nothing(self):
        bridge = FakeBridge(schemes=()).patch(self)
        strip = self.add_mirror("4")
        self.assertIsNone(entertainment.plan_hue_forward(self.group))
        bridge.schemes = ("https",)
        bridge.groups["7"]["name"] = "Other"
        self.assertIsNone(entertainment.plan_hue_forward(self.group))
        self.assertEqual(len(self.group.locations[strip]), 1)

    def test_area_without_hue_lights_reads_nothing(self):
        light = Light({"id_v1": "1", "modelid": "LCT015", "name": "Native", "protocol": "native",
                       "protocol_cfg": {"ip": "192.0.2.9", "light_nr": 1}})
        CONFIG["lights"]["1"] = light
        self.group.add_light(light)
        with patch.object(hue.requests, "get", side_effect=AssertionError("no request expected")):
            self.assertIsNone(entertainment.plan_hue_forward(self.group))


class ForwardModeTests(MirrorTestCase):
    def connect(self, bridge, dtls_alive=(True,), colours=None):
        """Connect a relay to the fake bridge; dtls_alive: does each openssl s_client stay up?"""
        self.clients = []

        def popen(cmd, **kwargs):
            alive = dtls_alive[min(len(self.clients), len(dtls_alive) - 1)]
            proc = Mock(stdin=BytesIO(), stderr=BytesIO(), cmd=cmd)
            proc.poll.return_value = None if alive else 1
            self.clients.append(proc)
            return proc

        relay = entertainment.HueConnection(IP, area_name="TV", channel_colours=colours)
        with patch.object(entertainment, "Popen", side_effect=popen), \
                patch.object(entertainment, "sleep"), \
                patch.object(entertainment.logging, "info") as info:
            relay.connect(7, {4: [], 5: []})
            relay.connect(7, {4: [], 5: []})   # a reconnect in the same mode is not logged again
        self.modes = [call.args[0] % call.args[1:] for call in info.call_args_list if "hue forward" in call.args[0]]
        return relay

    def identity(self, proc):
        return proc.cmd[proc.cmd.index("-psk_identity") + 1]

    def test_v2_when_the_bridge_has_the_area_in_its_v2_api(self):
        bridge = FakeBridge().patch(self)
        relay = self.connect(bridge)
        self.assertTrue(relay._connected)
        self.assertEqual(relay._v2area, AREA_ID)
        self.assertEqual(self.identity(self.clients[-1]), "app-id")
        self.assertEqual(self.modes, ["hue forward to %s: v2, area TV, 7 channels" % IP])
        self.assertIn(("put", "https", "/clip/v2/resource/entertainment_configuration/" + AREA_ID), bridge.calls)

    def test_v2_area_is_found_by_name_without_id_v1(self):
        bridge = FakeBridge().patch(self)
        bridge.area_group = "99"
        self.assertEqual(self.connect(bridge)._v2area, AREA_ID)

    def test_v1_when_the_bridge_has_no_v2_api(self):
        relay = self.connect(FakeBridge(schemes=("http",), v2=False).patch(self))
        self.assertTrue(relay._connected)
        self.assertIsNone(relay._v2area)
        self.assertEqual(self.identity(self.clients[-1]), USER)
        self.assertEqual(self.modes, ["hue forward to %s: v1, one colour per light (the bridge has no v2 API)" % IP])

    def test_v1_when_the_bridge_gives_no_application_id(self):
        relay = self.connect(FakeBridge(app_id=None).patch(self))
        self.assertIsNone(relay._v2area)
        self.assertIn("no hue-application-id", self.modes[0])

    def test_v1_when_the_v2_dtls_session_is_refused(self):
        relay = self.connect(FakeBridge().patch(self), dtls_alive=(False, True, False, True))
        self.assertTrue(relay._connected)
        self.assertIsNone(relay._v2area)
        self.assertEqual([self.identity(p) for p in self.clients[:2]], ["app-id", USER])
        self.assertIn("refused the v2 DTLS session", self.modes[0])

    def test_not_connected_when_no_dtls_session_stays_up(self):
        relay = self.connect(FakeBridge().patch(self), dtls_alive=(False,))
        self.assertFalse(relay._connected)

    def test_v2_frame_has_a_colour_for_every_real_channel(self):
        # the client sent colours for the strip's channels 0-3 and for light 5 (shares real channel 3)
        colours = {(4, 0): [1000, 0, 7], (4, 1): [2000, 0, 7], (4, 2): [3000, 0, 7], (4, 3): [4000, 0, 7],
                   (5, 0): [8000, 0, 7]}
        relay = self.connect(FakeBridge().patch(self), colours=colours)
        relay.send({4: [4000, 0, 7], 5: [8000, 0, 7]}, 7)
        frame = self.clients[-1].stdin.getvalue()
        self.assertEqual(frame[:16], b"HueStream" + bytes([2, 0, 1, 0, 0, 0, 0]))
        self.assertEqual(frame[16:52], AREA_ID.encode())
        channels = v2_entries(frame)
        self.assertEqual([channels[c][0] for c in range(4)], [1000, 2000, 3000, 6000])   # 3 = mean of its two members
        # channels 4-6 got nothing of their own: the colour of their light
        self.assertEqual([channels[c] for c in (4, 5, 6)], [(4000, 0, 7)] * 3)
        relay.send({4: [], 5: []}, 7)
        self.assertEqual(self.clients[-1].stdin.getvalue()[len(frame):][11], 2)          # sequence number counts up

    def test_v2_channel_without_any_colour_is_black(self):
        bridge = FakeBridge().patch(self)
        bridge.channels.append([("8", 0)])       # a light of the real area that is not mirrored here
        bridge.positions.append((0.0, 0.0))
        relay = self.connect(bridge)
        relay.send({4: [], 5: []}, 7)
        self.assertEqual(set(v2_entries(self.clients[-1].stdin.getvalue()).values()), {(0, 0, 0)})

    def test_v1_frame_keeps_16_bit_colours(self):
        relay = self.connect(FakeBridge(v2=False).patch(self))
        relay.send({4: [0x1234, 0, 65535], 5: [257, 514, 771]}, 7)
        frame = self.clients[-1].stdin.getvalue()
        self.assertEqual(frame[:16], b"HueStream" + bytes([1, 0, 0, 0, 0, 0, 0]))
        self.assertEqual(frame[16:25], bytes([0, 0, 4, 0x12, 0x34, 0, 0, 255, 255]))
        self.assertEqual(v1_entries(frame), {4: (0x1234, 0, 65535), 5: (257, 514, 771)})

    def test_v1_light_without_a_colour_yet_and_out_of_range_values(self):
        relay = self.connect(FakeBridge(v2=False).patch(self))
        relay.send({4: [], 5: [70000, -1, 12.7], 300: [1, 2, 3]}, 7)
        self.assertEqual(v1_entries(self.clients[-1].stdin.getvalue()), {5: (65535, 0, 12), 300: (1, 2, 3)})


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

    def test_each_real_channel_gets_the_colour_of_its_own_segment(self):
        FakeBridge().patch(self)
        self.add_mirror("4")           # stored as a plain bulb, as an old discovery left it
        self.add_mirror("5", position=(1.0, 1.0))
        # the client learns the layout from the last stream; here it already sends the 7 + 1 channels
        self.run_worker(self.frame([(red, 0x0102, 3) for red in (1000, 2000, 3000, 4000, 5000, 6000, 7000, 8000)]))
        sent = self.client.stdin.getvalue()
        self.assertEqual(sent[9], 2)
        self.assertEqual(v2_entries(sent), {0: (1000, 0x0102, 3), 1: (2000, 0x0102, 3), 2: (3000, 0x0102, 3),
                                            3: (6000, 0x0102, 3), 4: (5000, 0x0102, 3), 5: (6000, 0x0102, 3),
                                            6: (7000, 0x0102, 3)})

    def test_bridge_without_v2_gets_one_16_bit_colour_per_light(self):
        FakeBridge(schemes=("http",), v2=False).patch(self)
        self.add_mirror("4")
        self.add_mirror("5", position=(1.0, 1.0))
        self.run_worker(self.frame([(0x0102, 0x8000, 0xFFFF), (1, 2, 3)]))
        self.assertEqual(v1_entries(self.client.stdin.getvalue()), {4: (0x0102, 0x8000, 0xFFFF), 5: (1, 2, 3)})

    def test_xy_colours_are_converted_and_widened(self):
        FakeBridge(v2=False).patch(self)
        self.add_mirror("4")
        self.run_worker(self.frame([(int(0.3127 * 65535), int(0.3290 * 65535), 65535)], colorspace=1))
        colour = v1_entries(self.client.stdin.getvalue())[4]
        self.assertTrue(all(v % 257 == 0 for v in colour))   # 8 bit from the conversion, spread over 16
        self.assertGreater(min(colour), 150 * 257)           # white

    def test_stream_runs_without_a_real_bridge(self):
        for case in ("not configured", "unreachable"):
            with self.subTest(case=case):
                self.setUp()
                if case == "not configured":
                    del CONFIG["config"]["hue"]
                else:
                    FakeBridge(schemes=()).patch(self)
                light = self.add_mirror("4")
                with patch.object(Light, "setV1State") as set_state:
                    self.run_worker(self.frame([(51400, 0, 0)]))
                self.assertEqual(self.client.stdin.getvalue(), b"")
                self.assertTrue(set_state.called)   # handled like any light without a streaming protocol
                self.assertEqual(light.state["mode"], "homeautomation")


if __name__ == "__main__":
    unittest.main()
