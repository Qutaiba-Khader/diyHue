"""The hue-strips page's "Sender" / "Area" tiles and its "Measure the Philips lights" switch (local patch 2026-12-19):
hue_strips.Measure, PUT /box {"measure"}, and what diyHue writes for them (_raw_tap, _fwd_tap).

Run with: PYTHONPATH=BridgeEmulator:tests python -m unittest test_hue_strips_measure
"""
import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from test_hue_strips_tv_spec import hs  # noqa: E402
from test_hue_forward_resilience import entertainment  # noqa: E402  (installs the configManager stub)

PAGE = Path(__file__).resolve().parents[1] / "local" / "hue-strips" / "page.html"


class MeasureTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        d = self.dir.name
        self.flag, self.frame, self.fwd = (os.path.join(d, n) for n in ("flag", "frame.json", "forward.json"))
        self.m = hs.Measure(self.flag, self.frame, self.fwd)

    def tearDown(self):
        self.dir.cleanup()

    def write(self, path, obj):
        with open(path, "w") as f:
            json.dump(obj, f)

    def frame_file(self, frames, t, ip="192.168.1.121", area="Philips"):
        self.write(self.frame, {"colorspace": "rgb", "t": t, "area": area, "owner": "Hue Sync Box", "ip": ip, "frames": frames,
                                "channels": [{"ch": 0, "light": "A", "seg": 0, "raw16": [1, 2, 3]},
                                             {"ch": 1, "light": "A", "seg": 1, "raw16": [1, 2, 3]},
                                             {"ch": 2, "light": "B", "seg": 0, "raw16": [1, 2, 3]}]})

    def test_switch_makes_and_removes_the_flag_file(self):
        self.assertFalse(self.m.on)
        self.assertIsNone(self.m.set(True))
        self.assertTrue(os.path.exists(self.flag) and self.m.on)
        self.assertIsNone(self.m.set(False))
        self.assertFalse(os.path.exists(self.flag) or self.m.on)
        self.assertIsNone(self.m.set(False))   # off twice: no error

    def test_switch_that_cannot_write_says_so_and_stays_off(self):
        m = hs.Measure(os.path.join(self.dir.name, "no-such-folder", "flag"), self.frame, self.fwd)
        self.assertIn("measure:", m.set(True))
        self.assertFalse(m.on)

    def test_no_stream_means_nobody(self):
        self.assertEqual(self.m.sender(), {"streaming": False, "forward": False})

    def test_sender_area_and_rate_from_two_readings(self):
        now = time.time()
        self.frame_file(100, now - 1.0)
        a = self.m.sender(now - 1.0)
        self.assertEqual((a["streaming"], a["area"], a["ip"], a["kind"], a["points"], a["lights"], a["fps"]),
                         (True, "Philips", "192.168.1.121", "syncbox", 3, 2, 0.0))
        self.frame_file(160, now)
        self.assertEqual(self.m.sender(now)["fps"], 60.0)

    def test_counter_that_starts_again_keeps_the_last_rate(self):
        now = time.time()
        self.frame_file(100, now - 2.0); self.m.sender(now - 2.0)
        self.frame_file(150, now - 1.0); self.assertEqual(self.m.sender(now - 1.0)["fps"], 50.0)
        self.frame_file(5, now); self.assertEqual(self.m.sender(now)["fps"], 50.0)

    def test_who_it_is_by_address(self):
        self.assertEqual(hs.Measure.kind("192.168.1.121"), "syncbox")
        self.assertEqual(hs.Measure.kind(hs.TV_IP), "tv")
        self.assertEqual(hs.Measure.kind("192.168.1.111"), "other")
        self.assertEqual(hs.Measure.kind(None), "other")

    def test_an_old_frame_file_is_no_stream(self):
        self.frame_file(100, time.time() - 60)
        old = time.time() - 60
        os.utime(self.frame, (old, old))
        self.assertFalse(self.m.sender()["streaming"])

    def test_philips_is_none_while_the_switch_is_off(self):
        self.write(self.fwd, {"t": time.time(), "processed": True, "channels": [[0, 257, 514, 771]]})
        self.assertIsNone(self.m.philips())
        self.assertTrue(self.m.sender()["forward"])   # the card can still say "live" without measuring

    def test_philips_colours_in_and_out_and_the_rate(self):
        self.m.set(True)
        now = time.time()
        self.write(self.fwd, {"t": now - 1.0, "processed": True, "measure": {"area": "Philips", "ip": "192.168.1.120", "sent": 10},
                              "channels": [[3, 25700, 12850, 0, 51400, 25700, 257]]})
        p = self.m.philips(now - 1.0)
        self.assertEqual(p["channels"], [{"ch": 3, "in": [200.0, 100.0, 1.0], "out": [100.0, 50.0, 0.0]}])
        self.assertEqual((p["live"], p["area"], p["ip"], p["processed"], p["fpsOut"]), (True, "Philips", "192.168.1.120", True, 0.0))
        self.write(self.fwd, {"t": now, "processed": True, "measure": {"area": "Philips", "ip": "192.168.1.120", "sent": 70},
                              "channels": [[3, 25700, 12850, 0, 51400, 25700, 257]]})
        self.assertEqual(self.m.philips(now)["fpsOut"], 60.0)

    def test_philips_before_diyhue_saw_the_switch_has_no_in_colour(self):
        self.m.set(True)
        self.write(self.fwd, {"t": time.time(), "processed": False, "channels": [[0, 257, 514, 771]]})
        p = self.m.philips()
        self.assertEqual(p["channels"], [{"ch": 0, "in": None, "out": [1.0, 2.0, 3.0]}])

    def test_philips_with_nothing_forwarded(self):
        self.m.set(True)
        self.assertEqual(self.m.philips(), {"live": False, "channels": []})


class BoxEndpointTests(unittest.TestCase):
    """GET / PUT /box carry the new parts and the kept settings file is not written for the switch."""

    def setUp(self):
        import http.client
        self.dir = tempfile.TemporaryDirectory()
        d = self.dir.name
        self.params = os.path.join(d, "box-params.json")
        self.box = hs.Box(self.params)
        self.m = hs.Measure(os.path.join(d, "flag"), os.path.join(d, "frame.json"), os.path.join(d, "forward.json"))
        self.p = patch.object(hs, "MEASURE", self.m)
        self.p.start()
        self.p2 = patch.object(hs, "diyhue_keepalive", lambda: 15)
        self.p2.start()
        self.srv = hs.start_box_server(self.box, [], "tok", bind="127.0.0.1", port=0)
        self.conn = lambda: http.client.HTTPConnection("127.0.0.1", self.srv.server_address[1], timeout=5)

    def tearDown(self):
        self.srv.shutdown(); self.srv.server_close()
        self.p.stop(); self.p2.stop()
        self.dir.cleanup()

    def call(self, method, body=None):
        c = self.conn()
        c.request(method, "/box", body=json.dumps(body) if body is not None else None, headers={"X-Box-Token": "tok"})
        r = c.getresponse()
        out = (r.status, json.loads(r.read()))
        c.close()
        return out

    def test_get_has_sender_measure_and_philips(self):
        code, j = self.call("GET")
        self.assertEqual(code, 200)
        self.assertEqual((j["sender"], j["measure"], j["philips"]), ({"streaming": False, "forward": False}, False, None))

    def test_put_measure_switches_and_writes_no_settings(self):
        code, j = self.call("PUT", {"measure": True})
        self.assertEqual((code, j["measure"], j["philips"]), (200, True, {"live": False, "channels": []}))
        self.assertTrue(os.path.exists(self.m.flag))
        self.assertFalse(os.path.exists(self.params))   # memory only: the kept settings are not touched
        code, j = self.call("PUT", {"measure": False})
        self.assertEqual((code, j["measure"], j["philips"]), (200, False, None))
        self.assertFalse(os.path.exists(self.m.flag))

    def test_put_measure_must_be_true_or_false(self):
        code, j = self.call("PUT", {"measure": 1})
        self.assertEqual(code, 400)
        self.assertFalse(self.m.on)


class DiyHueTapTests(unittest.TestCase):
    """What diyHue writes: the sender with every box frame it keeps, the colour before the settings only while measuring."""

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.files = {}
        real_open, real_replace, d = open, os.replace, self.dir.name
        def fake(p):
            return os.path.join(d, os.path.basename(p)) if str(p).startswith("/run/") else p
        self.ps = [patch("builtins.open", lambda p, *a, **k: real_open(fake(p), *a, **k)),
                   patch.object(entertainment.os, "replace", lambda a, b: real_replace(fake(a), fake(b)))]
        for p in self.ps:
            p.start()
        entertainment._raw_last[0] = 0.0
        entertainment._fwd_tap_t = 0.0
        self.addCleanup(lambda: entertainment._measure.__setitem__(0, False))

    def tearDown(self):
        for p in self.ps:
            p.stop()
        self.dir.cleanup()

    def read(self, name):
        with open(os.path.join(self.dir.name, name)) as f:
            return json.load(f)

    def test_raw_tap_names_the_sender_the_area_and_counts(self):
        group = SimpleNamespace(name="Philips", _stream_from="192.168.1.121")
        who = (group, SimpleNamespace(name="Hue Sync Box", username="abc"), SimpleNamespace(frames=321))
        light = SimpleNamespace(name="Bar")
        with patch.object(entertainment.os.path, "exists", lambda p: False):
            entertainment._raw_tap(100.0, entertainment.entertainment_stream.COLORSPACE_RGB, [(0, 1, 2, 3)],
                                   {0: {"light": light, "lightNr": 0}}, who)
        d = self.read("diyhue-lastframe.json")
        self.assertEqual((d["area"], d["owner"], d["ip"], d["frames"]), ("Philips", "Hue Sync Box", "192.168.1.121", 321))
        self.assertEqual(d["channels"], [{"ch": 0, "light": "Bar", "seg": 0, "raw16": [1, 2, 3]}])
        self.assertFalse(entertainment._measure[0])

    def test_raw_tap_without_who_writes_the_old_file(self):
        with patch.object(entertainment.os.path, "exists", lambda p: False):
            entertainment._raw_tap(100.0, entertainment.entertainment_stream.COLORSPACE_RGB, [], {})
        self.assertEqual(sorted(self.read("diyhue-lastframe.json")), ["channels", "colorspace", "time"])

    def test_raw_tap_reads_the_switch_from_the_flag_file(self):
        with patch.object(entertainment.os.path, "exists", lambda p: p == entertainment.MEASURE_FLAG):
            entertainment._raw_tap(100.0, entertainment.entertainment_stream.COLORSPACE_RGB, [], {})
        self.assertTrue(entertainment._measure[0])

    def test_forward_tap_plain_and_measuring(self):
        entertainment._fwd_tap([[0, 1, 2, 3]], True)
        self.assertEqual(sorted(self.read("diyhue-lastforward.json")), ["channels", "processed", "t"])
        entertainment._fwd_tap_t = 0.0
        entertainment._fwd_tap([[0, 1, 2, 3, 4, 5, 6]], True, {"area": "Philips", "ip": "192.0.2.1", "sent": 9})
        d = self.read("diyhue-lastforward.json")
        self.assertEqual((d["measure"], d["channels"]), ({"area": "Philips", "ip": "192.0.2.1", "sent": 9}, [[0, 1, 2, 3, 4, 5, 6]]))

    def test_forward_tap_is_five_a_second_only_while_measuring(self):
        with patch.object(entertainment.time, "monotonic", lambda: 1000.3):
            entertainment._fwd_tap_t = 1000.0
            entertainment._fwd_tap([[9, 9, 9, 9]], True)   # plain: twice a second, 0.3 s is too early
            self.assertFalse(os.path.exists(os.path.join(self.dir.name, "diyhue-lastforward.json")))
            entertainment._fwd_tap([[9, 9, 9, 9, 1, 1, 1]], True, {"sent": 1})
            self.assertTrue(os.path.exists(os.path.join(self.dir.name, "diyhue-lastforward.json")))

    def test_send_keeps_the_colour_before_the_settings_only_while_measuring(self):
        h = entertainment.HueConnection("192.0.2.1", "u", "00")
        h._busy, h._connected, h._seq, h._areaName = False, True, 0, "Philips"
        h._v2area, h._v2ch, h._chanColours = "a" * 36, [(4, (0.0, 0.0), [(7, 0)])], {(7, 0): [200.0, 100.0, 50.0]}
        h._connection = SimpleNamespace(stdin=SimpleNamespace(write=lambda b: None, flush=lambda: None))
        got = []
        with patch.object(entertainment, "_fwd_tap", lambda *a: got.append(a)), \
                patch.object(entertainment._boxColours, "refresh", lambda: None), \
                patch.object(entertainment._boxColours, "apply_f", lambda r, g, b, light=None: (r / 2, g / 2, b / 2)):
            entertainment._measure[0] = False
            h.send({}, 1)
            entertainment._measure[0] = True
            h.send({}, 1); h.send({}, 1)
        self.assertEqual(got[0], ([[4, 25700, 12850, 6425]], entertainment._boxColours.on))
        self.assertEqual(got[2][0], [[4, 25700, 12850, 6425, 51400, 25700, 12850]])
        self.assertEqual(got[2][2], {"area": "Philips", "ip": "192.0.2.1", "sent": 2})


class PageTests(unittest.TestCase):
    def test_page_has_the_new_parts(self):
        t = PAGE.read_text()
        for part in ('id="snWho"', 'id="snArea"', 'id="snCol"', 'id="snBri"', 'id="meas"', 'id="numsOn"', 'id="numsCopy"',
                     "Measure the Philips lights", "Off costs nothing", "put({measure:!P.measure})"):
            self.assertIn(part, t)
        self.assertNotIn("same colours as above", t)   # the old fixed Philips line is gone


if __name__ == "__main__":
    unittest.main()
