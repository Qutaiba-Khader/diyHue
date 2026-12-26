"""The hue-strips page's 8 colours (2026-12-26): hue_strips.preview gives, for the eight places the box reads on the
picture, the colour as it arrived and as the open type's values send it on, in every area; and the page holds no
other colour squares.

Run with: PYTHONPATH=BridgeEmulator:tests python -m unittest test_hue_strips_eight
"""
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import yaml

from test_hue_strips_tv_spec import hs  # noqa: E402

PAGE = (Path(__file__).resolve().parents[1] / "local" / "hue-strips" / "page.html").read_text()
P = lambda x, z: {"x": x, "y": 0, "z": z}
# the two areas as the diy bridge holds them (positions read from the Pi on 2026-12-26)
GROUPS = {
    "1": {"name": "Philips", "type": "Entertainment", "lights": ["1", "4", "5", "6", "7"], "locations": {
        "1": [P(.4, -.4), P(0, -.4), P(-.4, -.4)],
        "4": [P(-.4, -.4), P(-.4, 0), P(-.4, .4), P(0, .4), P(.4, .4), P(.4, 0), P(.4, -.4)],
        "5": [P(1, 1)], "6": [P(-1, 1)], "7": [P(-.1, 1)]}},
    "2": {"name": "Living room", "type": "Room", "lights": ["1"]},
    "3": {"name": "Esp32 strips", "type": "Entertainment", "lights": ["9", "10"], "locations": {
        "9": [P(-.8, .6), P(0, .8), P(.8, .6), P(.9, 0), P(.8, -.6), P(0, -.8), P(-.8, -.6), P(-.9, 0)],
        "10": [P(-.8, .6), P(0, .8), P(.8, .6)]}},
}
LIGHTS = {"1": {"name": "Bottom lightstrip"}, "4": {"name": "TV Backlight lightstrip"}, "5": {"name": "Right"},
          "6": {"name": "Left"}, "7": {"name": "Top Center"}, "9": {"name": "TV backlight"}, "10": {"name": "Wall light"}}
PHILIPS = [("Bottom lightstrip", 0), ("Bottom lightstrip", 1), ("Bottom lightstrip", 2)] + \
          [("TV Backlight lightstrip", i) for i in range(7)] + [("Right", 0), ("Left", 0), ("Top Center", 0)]
ESP = [("TV backlight", i) for i in range(8)] + [("Wall light", i) for i in range(3)]
NAMES = ["Top left", "Top", "Top right", "Right", "Bottom right", "Bottom", "Bottom left", "Left"]


class EightColours(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        d = self.dir.name
        self.frame, groups, lights = (os.path.join(d, n) for n in ("frame.json", "groups.yaml", "lights.yaml"))
        Path(groups).write_text(yaml.safe_dump(GROUPS))
        Path(lights).write_text(yaml.safe_dump(LIGHTS))
        self.patches = [patch.object(hs, "FRAME_FILE", self.frame), patch.object(hs, "GROUPS_FILE", groups),
                        patch.object(hs, "LIGHTS_FILE", lights), patch.object(hs, "AREA_PLACES", hs.AreaPlaces()),
                        patch.object(hs, "philips_bri_factor", lambda: 1.0)]
        for p in self.patches:
            p.start()
        self.box = hs.Box.__new__(hs.Box) if not hasattr(hs, "BOX") else hs.BOX

    def tearDown(self):
        for p in self.patches:
            p.stop()
        self.dir.cleanup()

    def send(self, area, chans, colour):
        """A frame of this area; colour(light, seg) -> 8-bit r g b."""
        Path(self.frame).write_text(json.dumps({"colorspace": "rgb", "area": area, "channels": [
            {"ch": i, "light": l, "seg": s, "raw16": [v * 257 for v in colour(l, s)]} for i, (l, s) in enumerate(chans)]}))

    def test_places(self):
        got = [hs.place_of(x, z) for x, z in ((-.4, .4), (0, .4), (.4, .4), (.4, 0), (.4, -.4), (0, -.4), (-.4, -.4), (-.4, 0))]
        self.assertEqual(got, list(range(8)))
        self.assertEqual([hs.place_of(-1, 1), hs.place_of(1, 1), hs.place_of(-.1, 1), hs.place_of(.9, 0)], [0, 2, 1, 3])
        self.assertIsNone(hs.place_of(0, 0))
        self.assertEqual([n for n, _ in hs.PLACES], NAMES)

    def test_philips_area_gives_the_eight_places_as_they_arrived(self):
        where = hs.AREA_PLACES.of("Philips", True)
        self.send("Philips", PHILIPS, lambda l, s: (10 + 20 * where[(l, s)], 5, 200))
        v = hs.preview(self.box, "sdr")
        self.assertEqual([p["name"] for p in v["places"]], NAMES)
        self.assertEqual([p["box"] for p in v["places"]], [[10.0 + 20 * n, 5.0, 200.0] for n in range(8)])
        self.assertTrue(all(p["lights"] is not None and len(p["lights"]) == 3 for p in v["places"]))
        self.assertEqual((v["area"], v["live"]), ("Philips", True))

    def test_esp32_area_gives_the_same_eight_places(self):
        where = hs.AREA_PLACES.of("Esp32 strips", True)
        self.send("Esp32 strips", ESP, lambda l, s: (10 + 20 * where[(l, s)], 5, 200))
        v = hs.preview(self.box, "sdr")
        self.assertEqual([p["box"] for p in v["places"]], [[10.0 + 20 * n, 5.0, 200.0] for n in range(8)])

    def test_first_channel_of_a_place_stands_for_it(self):
        # Bottom lightstrip segment 0 (channel 0) and TV Backlight segment 6 (channel 9) both sit bottom right
        hs.AREA_PLACES.of("x", True)
        self.send("Philips", PHILIPS, lambda l, s: (1, 2, 3) if (l, s) == ("Bottom lightstrip", 0) else (9, 9, 9))
        self.assertEqual(hs.preview(self.box, "sdr")["places"][4]["box"], [1.0, 2.0, 3.0])

    def test_type_switched_off_sends_the_colour_as_it_came(self):
        hs.AREA_PLACES.of("x", True)
        self.send("Esp32 strips", ESP, lambda l, s: (40, 80, 120))
        with patch.dict(self.box.params, {"syncTypes": {"sdr": False}}):
            v = hs.preview(self.box, "sdr")
        self.assertFalse(v["on"])
        self.assertTrue(all(p["lights"] == p["box"] == [40.0, 80.0, 120.0] for p in v["places"]))

    def test_no_frame_and_unknown_area(self):
        self.assertIsNone(hs.preview(self.box, "sdr")["places"])
        hs.AREA_PLACES.of("x", True)
        self.send("Somewhere else", ESP, lambda l, s: (1, 1, 1))
        v = hs.preview(self.box, "sdr")
        self.assertTrue(all(p["box"] is None and p["lights"] is None for p in v["places"]))
        self.assertIsNone(hs.preview(self.box, "no such type"))

    def test_areas_are_read_again_when_the_file_changes(self):
        self.assertEqual(hs.AREA_PLACES.of("Esp32 strips", True)[("Wall light", 0)], 0)
        g = json.loads(json.dumps(GROUPS))
        g["3"]["locations"]["10"][0] = P(.8, -.6)
        Path(hs.GROUPS_FILE).write_text(yaml.safe_dump(g))
        os.utime(hs.GROUPS_FILE, ns=(1, os.stat(hs.GROUPS_FILE).st_mtime_ns + 10**9))
        self.assertEqual(hs.AREA_PLACES.of("Esp32 strips", True)[("Wall light", 0)], 4)
        Path(hs.GROUPS_FILE).write_text("{ not yaml")
        os.utime(hs.GROUPS_FILE, ns=(1, os.stat(hs.GROUPS_FILE).st_mtime_ns + 2 * 10**9))
        self.assertEqual(hs.AREA_PLACES.of("Esp32 strips", True), {})

    def test_gaps_in_what_the_bridge_holds(self):
        # a channel with a broken colour is left out; a spot in the very middle and a light without a name have no place
        hs.AREA_PLACES.of("x", True)
        Path(self.frame).write_text(json.dumps({"colorspace": "rgb", "area": "Esp32 strips", "channels": [
            {"ch": 0, "light": "TV backlight", "seg": 0, "raw16": [257, 0]},
            {"ch": 1, "light": "TV backlight", "seg": 1, "raw16": [2570, 0, 0]}]}))
        v = hs.preview(self.box, "sdr")
        self.assertEqual([p["box"] for p in v["places"][:2]], [None, [10.0, 0.0, 0.0]])
        g = json.loads(json.dumps(GROUPS))
        g["3"]["locations"]["9"][0] = P(0, 0)
        g["3"]["locations"]["99"] = [P(.8, .6)]
        Path(hs.GROUPS_FILE).write_text(yaml.safe_dump(g))
        os.utime(hs.GROUPS_FILE, ns=(1, os.stat(hs.GROUPS_FILE).st_mtime_ns + 10**9))
        where = hs.AREA_PLACES.of("Esp32 strips", True)
        self.assertNotIn(("TV backlight", 0), where)
        self.assertEqual(len(where), 10)
        os.remove(hs.LIGHTS_FILE)
        self.assertEqual(hs.AREA_PLACES.of("Esp32 strips", True), {})

    def test_a_request_never_waits_for_the_areas(self):
        # the first request after a change gets what is known (nothing yet) at once; the answer is there afterwards
        self.assertEqual(hs.AREA_PLACES.of("Philips"), {})
        self.assertEqual(len(hs.AREA_PLACES.of("Philips", True)), 13)
        with patch.object(hs, "AREAS_READER", "import time; time.sleep(30)"), patch.object(hs, "AREAS_READ_TIMEOUT_S", 0.2):
            os.utime(hs.GROUPS_FILE, ns=(1, os.stat(hs.GROUPS_FILE).st_mtime_ns + 10**9))
            self.assertEqual(len(hs.AREA_PLACES.of("Philips")), 13)      # the old places while the reader runs
            self.assertEqual(hs.AREA_PLACES.of("Philips", True), {})     # a reader that hangs is given up

    def test_page_holds_only_the_eight(self):
        for gone in ('id="before"', 'id="after"', "sws(", ".sws", 'class="two"', "cb-", "ca-", "samples", "pb0", ">Left<"):
            self.assertNotIn(gone, PAGE, gone)
        for here in ('id="pbR"', 'id="plR"', 'id="pbT"', 'id="plT"', 'id="pvRows"', 'id="pvTv"', "From the box · before", "To the lights · after"):
            self.assertIn(here, PAGE, here)
        self.assertFalse(hasattr(hs, "PREVIEW_SAMPLES") or hasattr(hs, "PREVIEW_SIDES"))

    def test_around_the_tv_draws_the_measured_places_with_elbow_corners(self):
        shapes = PAGE.split("const SHAPE=[")[1].split("];")[0].replace("\n", "").replace(" '", "'").split("','")
        self.assertEqual(len(shapes), 8)
        for i in (0, 2, 4, 6):                       # a corner: six points, 35 % wide (56.4 of 160) and 38 % high (34.2 of 90)
            self.assertEqual(sum(shapes[i].count(c) for c in "MHV"), 6, shapes[i])
        for i in (1, 3, 5, 7):                       # a side: a plain bar 25 % deep (22.5 of 90, 40 of 160)
            self.assertEqual(sum(shapes[i].count(c) for c in "MHV"), 4, shapes[i])
        self.assertIn("M0 0H56.4V22.5H40V34.2H0Z", shapes[0])
        self.assertNotIn("RING", PAGE)


if __name__ == "__main__":
    unittest.main()
