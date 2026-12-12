"""hue-strips (local/hue-strips): the TV app's colour spec goes stale, content types (local patches 2026-12-13).

Run with: PYTHONPATH=tests python -m unittest test_hue_strips_tv_spec
"""
import importlib.util
from pathlib import Path
import sys
import unittest

HERE = Path(__file__).resolve().parents[1] / "local" / "hue-strips"
sys.path.insert(0, str(HERE))   # tv_colour
_spec = importlib.util.spec_from_file_location("hue_strips_under_test", HERE / "hue_strips.py")
hs = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(hs)


def spec(mode="sdr", hdr_type="sdr", version=1):
    """What the TV app's GET /api/colour-pipeline answers (the parts used here)."""
    return {"schema": 1, "version": version, "mode": mode, "tvHdr": 1 if mode == "hdr" else 0, "hdrType": hdr_type,
            "stages": ["colour"],
            "hdrDecode": {"on": mode == "hdr", "transfer": "pq", "refNits": 193, "knee": 0.8},
            "hdrBoost": {"on": False, "strengthX10": 20, "satX100": 140, "vibrance": True, "hue7": [100] * 7},
            "colour": {"contrastPct": 100, "kelvin": 5550, "gains": [1, 0.97, 0.81], "depthPct": 100,
                       "depth7": [100] * 7, "gamutFit": True, "whiteFromTvTone": True, "whiteSource": "tvGains"}}


class FakeTvApp:
    def __init__(self):
        self.answer = None      # a dict, or an exception to raise (the app is closed / the TV is off)

    def __call__(self):
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer


class TvSpecTests(unittest.TestCase):
    def setUp(self):
        hs.TV_SPEC.update(spec=None, version=None, at=None, key=None, taken=0)
        hs.BOX.params = hs.default_params()
        self.tv = FakeTvApp()

    def test_good_answer_is_used(self):
        self.tv.answer = spec()
        self.assertTrue(hs.tv_spec_poll(self.tv, now=100.0))
        self.assertEqual(hs.tv_content_type(100.5), "sdr")
        self.assertEqual(hs.tv_spec_now(100.5), self.tv.answer)

    def test_tv_app_stops_answering_spec_and_type_go_after_six_seconds(self):
        self.tv.answer = spec("hdr", "hdr10")
        hs.tv_spec_poll(self.tv, now=100.0)
        self.tv.answer = OSError("timed out")
        for t in (102.0, 104.0, 106.0):
            self.assertFalse(hs.tv_spec_poll(self.tv, now=t))
        self.assertEqual(hs.tv_content_type(105.9), "hdr10")       # one or two missed answers keep it
        self.assertIsNotNone(hs.tv_spec_now(105.9))
        self.assertIsNone(hs.tv_spec_now(106.1))                   # was: yesterday's HDR decode for good
        self.assertIsNone(hs.tv_content_type(106.1))               # the page: "TV app not answering"
        self.assertIsNone(hs.tv_type_gate(106.1))
        self.assertIsNone(hs.BOX.apply([[200.0, 100.0, 50.0]]))    # strips: as sent... checked at the real clock below

    def test_same_spec_again_keeps_it_fresh_and_the_app_coming_back_is_taken(self):
        self.tv.answer = spec()
        hs.tv_spec_poll(self.tv, now=100.0)
        hs.tv_spec_poll(self.tv, now=120.0)                        # the same content: only the time moves
        self.assertEqual(hs.tv_content_type(121.0), "sdr")
        self.tv.answer = OSError("refused")
        hs.tv_spec_poll(self.tv, now=122.0)
        self.assertIsNone(hs.tv_content_type(130.0))
        self.tv.answer = spec()                                    # back with the very same spec
        self.assertTrue(hs.tv_spec_poll(self.tv, now=131.0))
        self.assertEqual(hs.tv_content_type(131.5), "sdr")

    def test_age_fields_that_move_on_every_poll_are_not_a_new_spec(self):
        first = dict(spec(), tvPictureAgeMs=100, tvPicture={"brightness": 25, "ageMs": 5, "applied": {"r": 1}})
        self.tv.answer = first
        hs.tv_spec_poll(self.tv, now=100.0)
        for i in range(1, 6):                                      # the same spec, only the ages move
            self.tv.answer = dict(spec(), tvPictureAgeMs=100 + 500 * i,
                                  tvPicture={"brightness": 25, "ageMs": 5 + i, "applied": {"r": 1}})
            self.assertTrue(hs.tv_spec_poll(self.tv, now=100.0 + 2 * i))
        self.assertEqual(hs.TV_SPEC["taken"], 1)                   # was: one "new spec" per poll
        self.assertIs(hs.TV_SPEC["spec"], first)
        self.assertEqual(hs.tv_content_type(110.5), "sdr")         # and it stays fresh
        self.tv.answer = dict(spec(), tvPictureAgeMs=1, tvPicture={"brightness": 26, "ageMs": 1, "applied": {"r": 1}})
        hs.tv_spec_poll(self.tv, now=112.0)                        # a real change (TV brightness) is taken
        self.assertEqual(hs.TV_SPEC["taken"], 2)
        self.tv.answer = spec("hdr", "hdr10")                      # same version number, other content: taken (R5)
        hs.tv_spec_poll(self.tv, now=114.0)
        self.assertEqual((hs.TV_SPEC["taken"], hs.tv_content_type(114.0)), (3, "hdr10"))

    def test_broken_or_foreign_answers_are_not_good_answers(self):
        self.tv.answer = spec()
        hs.tv_spec_poll(self.tv, now=100.0)
        bad = spec(version=2)
        bad["colour"]["gains"] = [float("nan"), 1, 1]
        for answer in (bad, {"schema": 2}, ["x"]):
            self.tv.answer = answer
            self.assertFalse(hs.tv_spec_poll(self.tv, now=101.0))
        self.assertEqual(hs.TV_SPEC["version"], 1)                 # the last good one, until it is 6 s old
        self.assertIsNone(hs.tv_spec_now(107.0))

    def test_stale_spec_leaves_the_strips_as_sent(self):
        import time
        self.tv.answer = spec("hdr", "hdr10")
        hs.tv_spec_poll(self.tv)                                   # the real clock: Box.apply reads it
        self.assertIsNotNone(hs.BOX.apply([[200.0, 100.0, 50.0]]))
        hs.TV_SPEC["at"] = time.monotonic() - hs.TV_SPEC_HOLD_S - 0.1
        self.assertIsNone(hs.BOX.apply([[200.0, 100.0, 50.0]]))


class ContentTypeTests(unittest.TestCase):
    def setUp(self):
        hs.TV_SPEC.update(spec=None, version=None, at=None, key=None, taken=0)
        hs.BOX.params = hs.default_params()

    def take(self, mode, hdr_type):
        hs.TV_SPEC.update(spec=spec(mode, hdr_type), at=50.0)
        return hs.tv_content_type(50.0), hs.tv_type_gate(50.0)

    def test_known_types(self):
        self.assertEqual(self.take("sdr", "sdr"), ("sdr", "sdr"))
        self.assertEqual(self.take("hdr", "hdr10"), ("hdr10", "hdr10"))
        self.assertEqual(self.take("hdr", "hlg"), ("hlg", "hlg"))
        self.assertEqual(self.take("hdr", "HDR10+"), ("hdr10plus", "hdr10plus"))
        self.assertEqual(self.take("sdr", ""), ("sdr", "sdr"))

    def test_unknown_type_is_shown_as_unknown_not_hdr10(self):
        self.assertEqual(self.take("hdr", "unknown"), ("unknown", "hdr10"))   # was shown as HDR10
        self.assertEqual(self.take("hdr", ""), ("unknown", "hdr10"))
        self.assertEqual(self.take("hdr", "cuva hdr"), ("unknown", "hdr10"))
        self.assertEqual(self.take("sdr", "unknown"), ("unknown", "sdr"))

    def test_unknown_type_in_hdr_mode_still_gets_the_hdr_formula_by_the_hdr10_tile(self):
        self.take("hdr", "unknown")
        self.assertTrue(hs.tv_spec_now(50.0)["hdrDecode"]["on"])
        hs.BOX.params["syncTypes"]["hdr10"] = False
        self.assertIsNone(hs.tv_spec_now(50.0))
        hs.BOX.params["syncTypes"].update(hdr10=True, sdr=False)
        self.assertIsNotNone(hs.tv_spec_now(50.0))

    def test_box_answer_fields(self):
        handler = hs.make_box_handler(hs.BOX, hs.STRIPS, "t")
        self.take("hdr", "unknown")
        hs.TV_SPEC["at"] = __import__("time").monotonic()
        full = handler.full(None)
        self.assertEqual((full["tvtype"], full["tvgate"], full["tvAnswering"]), ("unknown", "hdr10", True))
        self.assertTrue(0 <= full["uptimeS"] < 60)          # diyHue's grace is only for a young hue-strips
        hs.TV_SPEC["at"] -= 60
        full = handler.full(None)
        self.assertEqual((full["tvspec"], full["tvtype"], full["tvgate"], full["tvAnswering"]), (None, None, None, False))


if __name__ == "__main__":
    unittest.main()
