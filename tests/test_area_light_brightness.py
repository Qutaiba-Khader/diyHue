"""Each light's own brightness in an area, and the picture level / white on the Philips lights (local patches 2026-12-13).

Run with: PYTHONPATH=BridgeEmulator:tests python -m unittest test_area_light_brightness
"""
import json
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "BridgeEmulator"))

from test_hue_strips_tv_spec import hs, spec  # noqa: E402
import test_entertainment_stream  # noqa: E402,F401  (installs the configManager stub)
from services import entertainment  # noqa: E402
from HueObjects.EntertainmentConfiguration import EntertainmentConfiguration  # noqa: E402


def packet(magic, points, factor=None):
    out = bytearray(magic)
    if factor is not None:
        out += int(round(factor * 10000)).to_bytes(2, "big")
    for i, p in enumerate(points):
        out += bytes([i]) + b"".join(int(v * 257).to_bytes(2, "big") for v in p)
    return bytes(out)


class Box:
    def record_frame(self, *a):
        pass

    def apply(self, points, now=None):
        return None   # as sent


class StripFactor(unittest.TestCase):
    POINTS = [[200, 100, 50], [10, 20, 30], [255, 255, 255]]

    def setUp(self):
        self.strip = hs.Strip("Wall", "LCX004", 0, ("127.0.0.1", 9), 3, [[0], [1], [2]])
        self.strip.sock = SimpleNamespace(sendto=lambda *a: None)

    def shown(self):
        return self.strip.out or self.strip.points

    def test_full_factor_is_the_old_packet(self):
        hs.on_stream(self.strip, packet(b"H16", self.POINTS), 1000.0, Box())
        before = [list(p) for p in self.shown()]
        hs.on_stream(self.strip, packet(b"H17", self.POINTS, 1.0), 1000.1, Box())
        self.assertEqual(before, self.shown())

    def test_new_stream_starts_at_the_factor(self):
        hs.on_stream(self.strip, packet(b"H17", self.POINTS, 0.4), 1000.0, Box())
        for sent, out in zip(self.POINTS, self.shown()):
            for a, b in zip(sent, out):
                self.assertAlmostEqual(a * 0.4, b, places=2)

    def test_a_change_glides(self):
        hs.on_stream(self.strip, packet(b"H17", self.POINTS, 0.4), 1000.0, Box())
        seen = [self.strip.eq_now]
        for n in range(400):
            hs.on_stream(self.strip, packet(b"H17", self.POINTS, 1.0), 1000.0 + (n + 1) / 60, Box())
            seen.append(self.strip.eq_now)
        self.assertLess(max(abs(a - b) for a, b in zip(seen, seen[1:])), 0.02)
        self.assertEqual(1.0, seen[-1])


class AreaFactor(unittest.TestCase):
    def test_kept_and_reported(self):
        area = EntertainmentConfiguration({"name": "a", "id_v1": "3", "equalization": {"10": 0.4, "9": 7, "8": "x"}})
        self.assertEqual({"10": 0.4}, area.equalization)
        self.assertNotIn("equalization", area.save())   # the light is not in the area


class PhilipsLevel(unittest.TestCase):
    def setUp(self):
        self.box = entertainment._BoxColours()
        self.now = 1000.0
        fd, self.file = tempfile.mkstemp()
        os.close(fd)
        self.addCleanup(os.remove, self.file)
        clock = patch.object(entertainment.time, "monotonic", lambda: self.now)
        clock.start()
        self.addCleanup(clock.stop)
        self.box.LIVE_FILE = self.file

    def take(self, **ty):
        kind = dict(hs.tv_colour.neutral_type(), chan=[100] * 10, **ty)
        self.box.take({"tvspec": dict(spec(), type=kind)}, self.now)

    def goal(self, lift):
        with open(self.file, "w") as f:
            json.dump({"t": self.now, "lift": lift, "gain": 1.0}, f)

    def test_white_comes_down_on_the_philips_lights(self):
        self.take(white=50)
        self.assertAlmostEqual(127.5, max(self.box.apply_f(255, 255, 255, 1)), delta=6)

    def test_glides_to_the_goal_and_back_when_silent(self):
        self.take(apl=50)
        seen = []
        for n in range(1200):
            self.now = 1000.0 + n / 60
            if n % 12 == 0 and n < 600:
                self.goal(0.4)
            self.box.apply_f(60, 30, 10, 1)
            seen.append(self.box.prep.lift)
        self.assertLess(max(abs(a - b) for a, b in zip(seen, seen[1:])), 0.02)
        self.assertAlmostEqual(0.4, seen[599], places=2)
        self.assertAlmostEqual(1.0, seen[-1], places=2)

    def test_not_used_without_apl(self):
        self.take(apl=0)
        self.goal(0.4)
        self.box.apply_f(60, 30, 10, 1)
        self.now += 1
        self.box.apply_f(60, 30, 10, 1)
        self.assertEqual(1.0, self.box.prep.lift)


if __name__ == "__main__":
    unittest.main()
