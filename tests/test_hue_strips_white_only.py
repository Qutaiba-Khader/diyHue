"""hue-strips tv_colour: "White brightness" dims white only, and a pink does not jump in Colour strength (2026-12-23).

Run with: PYTHONPATH=tests python -m unittest test_hue_strips_white_only
"""
import colorsys
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "local" / "hue-strips"))
import tv_colour as T

SPEC = {"schema": 1, "mode": "hdr", "hdrBoost": {"on": False},
        "colour": {"contrastPct": 100, "gains": [1, 1, 1], "depthPct": 100, "depth7": [100] * 7, "gamutFit": True}}


def prep(**kw):
    return T.prepare(dict(SPEC, type=dict(T.neutral_type(), **kw)))


class WhiteOnly(unittest.TestCase):
    def kept(self, colour, pct=40):
        return max(T.run(prep(white=pct), *colour)) / max(colour)

    def test_white_is_dimmed_as_before(self):   # P-WHITE-01
        self.assertAlmostEqual(self.kept((255, 255, 255)), 0.40, places=6)
        self.assertAlmostEqual(self.kept((255, 255, 255), 50), 0.50, places=6)
        self.assertGreater(self.kept((10, 10, 10)), 0.9)   # faint white hardly
        self.assertLess(self.kept((255, 244, 225)), 0.60)   # a warm white is still white

    def test_light_colours_are_left_alone(self):   # P-WHITE-02
        for colour in ((255, 235, 200), (240, 190, 195), (230, 225, 170), (150, 190, 220), (230, 190, 165),
                       (190, 145, 120), (170, 215, 170), (220, 40, 30), (255, 250, 30)):
            self.assertGreater(self.kept(colour), 0.94, colour)

    def test_no_steep_edge_between_white_and_colour(self):   # P-WHITE-03
        P = prep(white=40)
        out = [max(T.run(P, 255, 255 - k / 2, 255 - k)) for k in range(120)]
        self.assertLess(max(abs(a - b) for a, b in zip(out, out[1:])), 5.5)
        self.assertEqual(out, sorted(out))

    def test_white_100_changes_nothing(self):   # P-WHITE-04
        self.assertEqual(T.run(prep(), 255, 250, 245), (255.0, 250.0, 245.0))


class NoPinkJump(unittest.TestCase):
    def test_equal_weaker_channels_stay_equal(self):   # P-WHITE-05
        P = prep(rich=170)
        for c in ((255, 138, 138), (138, 255, 138), (138, 138, 255)):
            o = sorted(T.run(P, *c))
            self.assertAlmostEqual(o[0], o[1], places=6)
            self.assertAlmostEqual(o[2], 255.0, places=6)

    def test_one_step_never_jumps(self):   # P-WHITE-06
        P = prep(rich=170)
        colours = [tuple(255 * v for v in colorsys.hsv_to_rgb(h / 36, s / 20, 1)) for h in range(36) for s in range(1, 21)]
        for c in colours + [(255, 138, 138)]:
            a = T.run(P, *c)
            for i in range(3):
                q = list(c)
                q[i] += -1 if q[i] >= 1 else 1
                self.assertLess(max(abs(x - y) for x, y in zip(a, T.run(P, *q))), 3.5, (c, i))

    def test_other_colours_keep_their_look(self):   # P-WHITE-07
        P = prep(rich=170)
        for c, want in (((255, 60, 0), (255, 21.8, 0)), ((255, 140, 0), (255, 132, 0)), ((255, 240, 20), (255, 238.5, 3.4)),
                        ((230, 190, 165), (230, 186.4, 130.7)), ((160, 70, 200), (156.5, 33.6, 200)), ((128, 128, 128), (128, 128, 128))):
            for got, w in zip(T.run(P, *c), want):
                self.assertAlmostEqual(got, w, delta=1.0, msg=c)


if __name__ == "__main__":
    unittest.main()
