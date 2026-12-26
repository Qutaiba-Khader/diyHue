"""hue-strips (local/hue-strips): the hand-set SDR / HDR formulas, the live scale and the strip dimmer are gone
(2026-12-17); their keys in a PUT or in the saved file are taken and dropped.

Run with: PYTHONPATH=tests python -m unittest test_hue_strips_old_keys
"""
import json
import os
from pathlib import Path
import tempfile
import unittest
import urllib.error
import urllib.request

from test_hue_strips_tv_spec import hs

PAGE = Path(__file__).resolve().parents[1] / "local" / "hue-strips" / "page.html"
# what the Pi's box-params.json held on 2026-12-17, before the deletion
OLD_FILE = {"enabled": True, "philips": False, "fromTv": True,
            "syncTypes": {"sdr": True, "hdr10": True, "hlg": False, "hdr10plus": True, "dv": True, "hdrxbox": True},
            "briSync": True, "active": "sdr", "followBox": False, "lightBri": False, "minLevel": 10,
            "sdr": {"sat": 100, "bri": 100, "cap": 100, "gamma": 100, "black": 0, "r": 100, "o": 100, "y": 100,
                    "g": 100, "c": 100, "b": 100, "m": 100},
            "hdr": {"sat": 100, "bri": 100, "cap": 100, "gamma": 100, "black": 0, "r": 100, "o": 100, "y": 100,
                    "g": 100, "c": 100, "b": 100, "m": 100}}
# every body the TV app sent until 2026-12-17
OLD_TV_BODIES = ({"active": "sdr"}, {"active": "hdr", "live": 40}, {"enabled": True, "active": "hdr"},
                 {"philips": False, "active": "sdr", "live": 100},
                 {"active": "sdr", "sdr": OLD_FILE["sdr"], "hdr": OLD_FILE["hdr"]})


class OldKeysTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.dir.name, "box-params.json")
        self.addCleanup(self.dir.cleanup)

    def box(self):
        return hs.Box(self.path)

    def test_only_the_used_params_are_kept(self):
        self.assertEqual(sorted(hs.default_params()), ["appAsSent", "briSync", "syncTypes"])

    def test_the_deleted_code_is_gone(self):
        for name in ("adjust_point", "gamma_lut", "hue_weight", "pull_from_tv_once", "SET_KEYS", "MIN_LEVEL"):
            self.assertFalse(hasattr(hs, name), name)
        for name in ("dimmer", "_live", "_derive"):
            self.assertFalse(hasattr(hs.Box, name), name)

    def test_an_old_key_is_dropped_whatever_its_value(self):
        for k in hs.OLD_KEYS:
            for v in (True, "x", 7, None, {"sat": 9999}):
                new, err = hs.merge_params(hs.default_params(), {k: v})
                self.assertIsNone(err, k)
                self.assertEqual(new, hs.default_params(), k)

    def test_an_old_key_beside_a_real_one_does_not_stop_it(self):
        new, err = hs.merge_params(hs.default_params(), {"active": "hdr", "briSync": True, "live": 40})
        self.assertIsNone(err)
        self.assertEqual(new, dict(hs.default_params(), briSync=True))

    def test_an_unknown_key_or_a_bad_value_still_refuses_the_whole_body(self):
        for body, part in (({"nope": 1}, "nope: unknown"), ({"briSync": 1}, "briSync"),
                           ({"syncTypes": {"sdr": 1}}, "syncTypes"), ({"syncTypes": {"nope": True}}, "syncTypes"),
                           ({"briSync": True, "nope": 1}, "nope: unknown"), ([], "body")):
            new, err = hs.merge_params(hs.default_params(), body)
            self.assertIsNone(new, body)
            self.assertIn(part, err)

    def test_the_file_of_before_loads_and_its_switches_are_kept(self):
        with open(self.path, "w") as f:
            json.dump(OLD_FILE, f)
        box = self.box()
        self.assertEqual(box.saved_error, "")
        self.assertEqual(box.params, {"syncTypes": OLD_FILE["syncTypes"], "briSync": True, "appAsSent": False})

    def test_the_old_keys_leave_the_file_at_the_next_real_change(self):
        with open(self.path, "w") as f:
            json.dump(OLD_FILE, f)
        box = self.box()
        self.assertIsNone(box.put({"briSync": False}))
        with open(self.path) as f:
            self.assertEqual(json.load(f), {"syncTypes": OLD_FILE["syncTypes"], "briSync": False, "appAsSent": False})

    def test_an_older_tv_app_changes_nothing_and_writes_nothing(self):
        box = self.box()
        before = json.loads(json.dumps(box.params))
        for body in OLD_TV_BODIES:
            self.assertIsNone(box.put(body), body)
        self.assertEqual(box.params, before)
        self.assertFalse(os.path.exists(self.path))

    def test_the_status_has_no_live_scale_and_no_dimmer(self):
        st = self.box().status([])
        self.assertEqual(sorted(st["params"]), ["appAsSent", "briSync", "syncTypes"])
        self.assertNotIn("live", st["status"])
        self.assertNotIn("light", st["status"])
        for k in ("streaming", "frames", "error", "record", "strips"):
            self.assertIn(k, st["status"])
        self.assertNotIn("costUs", st["status"])   # owner 2026-12-26: "Where the colours go" is deleted with its cost line

    def test_the_page_has_no_where_the_colours_go(self):
        page = open(os.path.join(os.path.dirname(hs.__file__), "page.html"), encoding="utf-8").read()
        for gone in ("Where the colours go", "Cost per frame", "'outs'", "'cost'", "costUs", ".out{", ".rate{"):
            self.assertNotIn(gone, page, gone)
        self.assertFalse(hasattr(self.box(), "cost_avg_us") or hasattr(self.box(), "cost_max_us"))

    def test_the_page_has_no_strip_brightness_card(self):
        page = PAGE.read_text(encoding="utf-8")
        for gone in ("Strip brightness", "Dim like the Philips lights", "Lowest brightness", "lightBri", "minLevel",
                     "st.light", 'id="lb"', "minD", "minU"):
            self.assertNotIn(gone, page, gone)
        self.assertIn('id="briTile"', page)   # "Follows the boards" (briSync) is in use and stays


class OldKeysOverHttpTests(unittest.TestCase):
    """The same through the real endpoint: the TV app's PUT, old and new, is answered 200 with the whole state."""
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.box = hs.Box(os.path.join(self.dir.name, "box-params.json"))
        self.srv = hs.start_box_server(self.box, [], "tok", bind="127.0.0.1", port=0)
        self.addCleanup(self.srv.server_close)
        self.addCleanup(self.srv.shutdown)
        self.url = "http://127.0.0.1:%d/box" % self.srv.server_address[1]

    def put(self, body, token="tok"):
        req = urllib.request.Request(self.url, data=json.dumps(body).encode(), method="PUT",
                                     headers={"X-Box-Token": token, "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=5) as r:
                return r.status, json.load(r)
        except urllib.error.HTTPError as e:
            return e.code, json.load(e)

    def test_the_new_tv_apps_empty_put_gets_the_whole_state(self):
        code, j = self.put({})
        self.assertEqual(code, 200)
        for k in ("params", "status", "syncbox", "tvAnswering", "uptimeS"):
            self.assertIn(k, j)

    def test_an_older_tv_apps_put_is_answered_200_and_changes_nothing(self):
        for body in OLD_TV_BODIES:
            code, j = self.put(body)
            self.assertEqual(code, 200, body)
            self.assertEqual(j["params"], hs.default_params())

    def test_an_unknown_key_is_still_refused(self):
        code, j = self.put({"nope": 1})
        self.assertEqual((code, j), (400, {"error": "nope: unknown"}))

    def test_a_wrong_token_is_still_refused(self):
        self.assertEqual(self.put({}, token="x")[0], 401)


if __name__ == "__main__":
    unittest.main()
