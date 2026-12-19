"""hue-strips: the area work run in the simulator (tests/hue_strips_sim.py) - the real service, its /box server and its
profiles against stand-in senders. One test per path of docs/flow-map/areas.md (S-AREA-*); the ID is above each test.
Run with: python -m unittest discover -s tests -p 'test_hue_strips_sim.py'
"""
import json
import unittest

import hue_strips_sim as sim
from test_hue_strips_profiles import LIVE
from test_hue_strips_tv_spec import hs

A, B = sim.A, sim.B
OLD = {t: {"active": "1", "list": [{"name": "1", "values": dict(hs.tv_colour.clean_type(v, None)), "saved": 5.0}]} for t, v in LIVE.items()}


class Base(unittest.TestCase):
    FILES = {"colour-types.json": json.dumps({"types": LIVE}, indent=1)}

    def setUp(self):
        self.w = sim.World(files=self.FILES)
        self.addCleanup(self.w.close)

    def ok(self, body=None):
        code, j = self.w.call(body)
        self.assertEqual(code, 200, j)
        return j

    def bad(self, body):
        code, j = self.w.call(body)
        self.assertEqual(code, 400, j)
        return j["error"]

    def switch(self, to):
        """The page's switch, then the service's looks until the stream is back."""
        self.ok({"area": to})
        self.w.step(self.w.gap + 2)
        return self.ok()


class SimTests(Base):
    # S-AREA-01
    def test_the_sync_box_is_switched_back_and_forth_and_each_area_keeps_its_own(self):
        w = self.w
        w.sender = "syncbox"
        w.step()
        j = self.ok()
        self.assertEqual((j["areaSwitch"]["can"], j["areaSwitch"]["sender"], j["areas"]["inUse"]), (True, "syncbox", A))
        base = {t: w.lights(t) for t in hs.TYPE_NAMES}
        self.ok({"types": {"sdr": {"rich": 150}}})               # tuned on the Philips area, not saved
        a_sdr = w.lights("sdr")
        self.assertNotEqual(a_sdr, base["sdr"])
        self.ok({"area": B})
        self.assertEqual(self.ok()["areas"]["inUse"], A)         # the cut: nothing moves while no stream arrives
        self.assertEqual(w.lights("sdr"), a_sdr)
        w.step(w.gap + 2)
        j = self.ok()
        self.assertEqual((j["areas"]["inUse"], j["sender"]["area"], j["areaSwitch"]["area"]), (B, B, B))
        self.assertEqual({t: w.lights(t) for t in hs.TYPE_NAMES}, base)   # the wall has its own values: as they were
        self.ok({"types": {"sdr": {"rich": 60}}})
        b_sdr = w.lights("sdr")
        for i in range(3):
            self.assertEqual(self.switch(A)["areas"]["inUse"], A)
            self.assertEqual(w.lights("sdr"), a_sdr)
            self.assertEqual(self.switch(B)["areas"]["inUse"], B)
            self.assertEqual(w.lights("sdr"), b_sdr)
        self.assertEqual(w.calls, [("syncbox", B)] + [("syncbox", A), ("syncbox", B)] * 3)
        j = self.ok()
        self.assertEqual((j["areas"]["profiles"][A]["sdr"]["changed"], j["areas"]["profiles"][B]["sdr"]["changed"]), (["rich"], ["rich"]))
        self.assertEqual([a["lights"] for a in j["areaSwitch"]["areas"]], [None, None])   # the box was not read yet
        w.syncbox.info = w.syncbox.read_once()
        self.assertEqual(self.ok()["areaSwitch"]["areas"], [{"name": A, "lights": 5}, {"name": B, "lights": 2}])

    # S-AREA-02
    def test_the_tv_app_is_switched_with_its_own_action(self):
        w = self.w
        w.sender = "tv"
        w.step()
        self.assertEqual(self.ok()["areaSwitch"]["sender"], "tv")
        self.assertEqual(self.switch(B)["areas"]["inUse"], B)
        self.assertEqual(self.switch(A)["areas"]["inUse"], A)
        self.assertEqual(w.calls, [("tv", B), ("tv", A)])
        w.refuse = {"tv"}
        self.assertEqual(self.bad({"area": B}), "area: the bridge is busy")
        self.assertEqual(len(w.calls), 2)

    # S-AREA-03
    def test_a_stream_that_stops_in_the_middle_of_a_switch_leaves_everything_in_place(self):
        w = self.w
        w.sender = "syncbox"
        w.step()
        self.ok({"types": {"sdr": {"rich": 150}}})
        before, files = w.lights("sdr"), w.text("colour-types.json")
        w.back = False
        self.ok({"area": B})
        w.step(20)
        j = self.ok()
        self.assertEqual((j["areas"]["inUse"], j["sender"]["streaming"], j["areaSwitch"]["can"], j["areaSwitch"]["why"]),
                         (A, False, False, "nobody is streaming now"))
        self.assertEqual((w.lights("sdr"), w.text("colour-types.json")), (before, files))
        self.assertIn("nobody is streaming", self.bad({"area": A}))
        w.cut, w.back = 0, True                                  # the box starts again by itself, in the new area
        w.step(2)
        self.assertEqual(self.ok()["areas"]["inUse"], B)
        self.assertEqual(self.switch(A)["areas"]["inUse"], A)
        self.assertEqual(w.lights("sdr"), before)

    # S-AREA-04
    def test_a_refused_switch_changes_nothing(self):
        w = self.w
        w.sender = "syncbox"
        w.step()
        before = (w.lights("sdr"), w.text("colour-types.json"), w.text("colour-profiles.json"))
        w.refuse = {("PUT", "/execution"), ("PUT", "/hue")}
        self.assertIn("refused the area", self.bad({"area": B}))
        self.assertIn("no area with that name", self.bad({"area": "Gaming"}))
        w.step(5)
        self.assertEqual((self.ok()["areas"]["inUse"], w.calls), (A, []))
        self.assertEqual((w.lights("sdr"), w.text("colour-types.json"), w.text("colour-profiles.json")), before)
        w.refuse = {("PUT", "/execution")}                       # an older box: the other call
        self.assertEqual(self.switch(B)["areas"]["inUse"], B)

    # S-AREA-05
    def test_copy_into_the_open_one_and_reset_on_both_areas(self):
        w = self.w
        w.sender = "syncbox"
        w.step()
        self.ok({"profile": {"type": "hdrxbox", "op": "new", "name": "Game"}})
        sdr_a = w.lights("sdr")
        # the page's copy: Philips' HDR xbox "Game" becomes a new SDR profile of the open area, in use at once
        j = self.ok({"profile": {"op": "copy", "name": "Game", "toType": "sdr", "toArea": A, "use": True, "as": "HDR xbox Game",
                                 "type": "hdrxbox", "area": A}})
        self.assertEqual((j["profiles"]["sdr"]["active"], [r["name"] for r in j["profiles"]["sdr"]["list"]]), ("HDR xbox Game", ["1", "HDR xbox Game"]))
        self.assertEqual(w.box.types.values["sdr"], w.box.types.values["hdrxbox"])
        # undo, as the page does it: the profile of before, then the copy deleted
        self.ok({"profile": {"type": "sdr", "op": "use", "name": "1"}})
        j = self.ok({"profile": {"type": "sdr", "op": "delete", "name": "HDR xbox Game"}})
        self.assertEqual(([r["name"] for r in j["profiles"]["sdr"]["list"]], w.lights("sdr")), (["1"], sdr_a))
        # the same on the other area: from Philips into the wall's SDR
        self.switch(B)
        j = self.ok({"profile": {"op": "copy", "name": "Game", "toType": "sdr", "toArea": B, "use": True, "type": "hdrxbox", "area": A}})
        self.assertEqual((j["areas"]["inUse"], j["profiles"]["sdr"]["active"]), (B, "Game"))
        self.assertEqual(j["areas"]["profiles"][A]["sdr"]["active"], "1")
        wall = w.lights("sdr")
        self.assertNotEqual(wall, sdr_a)
        # reset on the wall: back to saved, then neutral; Philips is not touched by either
        self.ok({"types": {"sdr": {"rich": 60}}})
        self.ok({"profile": {"type": "sdr", "op": "revert"}})
        self.assertEqual(w.lights("sdr"), wall)
        j = self.ok({"profile": {"type": "sdr", "op": "reset", "neutral": True}})
        self.assertEqual(w.box.types.values["sdr"], hs.tv_colour.clean_type(hs.tv_colour.neutral_type(), None))
        self.assertEqual(([r["name"] for r in j["profiles"]["sdr"]["list"]], j["profiles"]["sdr"]["active"]), (["1", "Game"], "Game"))
        self.assertEqual(self.switch(A)["areas"]["inUse"], A)
        self.assertEqual(w.lights("sdr"), sdr_a)
        self.ok({"profile": {"type": "sdr", "op": "reset", "neutral": True}})
        self.assertEqual(self.switch(B)["areas"]["values"][A]["sdr"]["rich"], 100)
        self.assertIn("profile.as", self.bad({"profile": {"type": "sdr", "op": "copy", "toType": "hlg", "as": "x" * 25}}))
        self.assertIn("profile.as", self.bad({"profile": {"type": "sdr", "op": "copy", "toType": "hlg", "as": 5}}))


class MigrationSim(Base):
    FILES = {"colour-types.json": json.dumps({"types": LIVE}, indent=1), "colour-profiles.json": json.dumps({"types": OLD}, indent=1),
             "box-params.json": json.dumps({"briSync": False, "appAsSent": True})}

    # S-AREA-06
    def test_the_light_is_the_same_after_the_move_to_areas_and_after_a_first_switch(self):
        w = self.w
        ref = sim.World(files={"colour-types.json": self.FILES["colour-types.json"]})   # the same values, no profiles file at all
        want = {t: ref.lights(t) for t in hs.TYPE_NAMES}
        ref.close()
        self.assertEqual(w.said, [])
        self.assertEqual(w.text("colour-types.json").decode(), self.FILES["colour-types.json"])   # not one byte
        self.assertEqual(w.text("box-params.json").decode(), self.FILES["box-params.json"])
        self.assertEqual(w.text("colour-profiles.json").decode(), self.FILES["colour-profiles.json"])
        self.assertEqual({t: w.lights(t) for t in hs.TYPE_NAMES}, want)
        j = self.ok()
        live = {t: {k: v for k, v in one.items() if k != "on"} for t, one in j["types"].items()}   # "on" = the type's switch
        self.assertEqual((j["areas"]["list"], j["areas"]["values"][A], j["areas"]["values"][B]), ([A, B], live, live))
        self.assertEqual((j["params"]["briSync"], j["params"]["appAsSent"]), (False, True))
        w.sender = "syncbox"
        w.step()
        self.switch(B)
        self.switch(A)
        self.assertEqual(w.text("colour-types.json").decode(), self.FILES["colour-types.json"])   # still not one byte
        self.assertEqual({t: w.lights(t) for t in hs.TYPE_NAMES}, want)


if __name__ == "__main__":
    unittest.main()
