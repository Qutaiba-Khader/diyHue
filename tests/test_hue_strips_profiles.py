"""hue-strips (local/hue-strips): profiles (owner 2026-12-19). A profile is a kept copy of one content type's values.
The values in use stay where they were (colour-types.json, changed live by the page); "use" lays a profile over them,
"save" keeps them in a profile. Each type has its own list and always at least one profile.

One test per path of docs/flow-map/profiles.md; the ID is in the comment above each test.
Run with: python -m unittest discover -s tests -p 'test_hue_strips_profiles.py'
"""
import json
import os
import random
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest.mock import patch

from test_hue_strips_tv_spec import hs, spec

PAGE = (Path(__file__).resolve().parents[1] / "local" / "hue-strips" / "page.html").read_text(encoding="utf-8")
# what the Pi's colour-types.json held when the profiles were built (the parts that differ from neutral)
LIVE = {"sdr": {"rich": 100, "warm": 5550, "apl": 20, "white": 60},
        "hdr10": {"rich": 170, "warm": 5550},
        "hlg": {"rich": 170, "warm": 5550},
        "hdr10plus": {"rich": 170, "warm": 5550, "apl": 40},
        "hdrxbox": {"rich": 170, "warm": 5550, "lift": 61, "apl": 60, "red": 170, "orange": 170, "skin": 170}}


class Base(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.tpath = os.path.join(self.dir.name, "colour-types.json")
        self.ppath = os.path.join(self.dir.name, "colour-profiles.json")
        with open(self.tpath, "w") as f:
            json.dump({"types": LIVE}, f)
        self.box = self.start()

    def start(self):
        """What the service does when it starts: the params, the types' values, then the profiles."""
        box = hs.Box()
        with patch.object(hs.time, "time", lambda: 1000.0):
            self.said = hs.load_saved(box, os.path.join(self.dir.name, "box-params.json"), self.tpath,
                                      os.path.join(self.dir.name, "colour-types-today.json"), self.ppath)
        return box

    def op(self, t, what, box=None, **more):
        return (box or self.box).put({"profile": dict({"type": t, "op": what}, **more)})

    def live(self, t, box=None):
        return dict((box or self.box).types.values[t])

    def names(self, t, box=None):
        return [r["name"] for r in (box or self.box).profiles.state()[t]["list"]]

    def state(self, t, box=None):
        return (box or self.box).profiles.state()[t]

    def on_disk(self):
        with open(self.ppath) as f:
            return json.load(f)["types"]


class FirstStartTests(Base):
    # P-PROF-01
    def test_first_start_makes_profile_1_of_each_type_from_the_values_in_use(self):
        before = Path(self.tpath).read_bytes()
        for t in hs.TYPE_NAMES:
            st = self.state(t)
            self.assertEqual((st["active"], st["changed"], [r["name"] for r in st["list"]]), ("1", [], ["1"]))
            self.assertEqual(self.on_disk()[t]["list"][0]["values"], self.live(t))   # exactly the values in use
        self.assertEqual(self.said, [])
        self.assertEqual(self.live("sdr")["apl"], 20)         # the follow value as it was live, not "put right"
        self.assertEqual(self.live("hdrxbox")["lift"], 61)
        self.assertEqual(Path(self.tpath).read_bytes(), before)   # the values' own file is not touched
        self.assertEqual(self.box.profiles.error, "")

    # P-PROF-02
    def test_a_start_with_a_file_keeps_its_profiles_and_the_one_in_use(self):
        self.assertIsNone(self.op("sdr", "new", name="Night"))
        self.assertIsNone(self.box.put({"types": {"sdr": {"rich": 140}}}))
        self.assertIsNone(self.op("sdr", "new", name="Films"))
        again = self.start()
        self.assertEqual(self.names("sdr", again), ["1", "Night", "Films"])
        self.assertEqual(self.state("sdr", again)["active"], "Films")
        self.assertEqual(self.state("sdr", again)["changed"], [])
        self.assertEqual(self.names("hdr10", again), ["1"])

    # P-PROF-13
    def test_a_restart_keeps_unsaved_changes_as_changes(self):
        self.box.put({"types": {"hdr10": {"rich": 200, "warm": 6000}}})
        again = self.start()
        self.assertEqual(self.live("hdr10", again)["rich"], 200)          # still on the lights
        self.assertEqual(self.state("hdr10", again)["changed"], ["rich", "warm"])   # and still "not saved"
        self.assertIsNone(self.op("hdr10", "revert", again))
        self.assertEqual((self.live("hdr10", again)["rich"], self.live("hdr10", again)["warm"]), (170, 5550))


class UseAndSaveTests(Base):
    def two(self):
        """sdr with two profiles: "1" (as live) and "Night" (strength 140, warmth 4000), "Night" in use."""
        self.box.put({"types": {"sdr": {"rich": 140, "warm": 4000}}})
        self.assertIsNone(self.op("sdr", "new", name="Night"))

    # P-PROF-03
    def test_use_puts_the_profile_on_the_lights_at_once_and_marks_it_in_use(self):
        self.two()
        ver = self.box.types.version
        self.assertIsNone(self.op("sdr", "use", name="1"))
        self.assertEqual((self.live("sdr")["rich"], self.live("sdr")["warm"]), (100, 5550))
        self.assertGreater(self.box.types.version, ver)            # the frame path builds its formula again
        self.assertEqual(self.state("sdr")["active"], "1")
        self.assertEqual(self.on_disk()["sdr"]["active"], "1")
        with open(self.tpath) as f:
            self.assertEqual(json.load(f)["types"]["sdr"]["rich"], 100)   # and it is what a restart loads
        self.assertIsNone(self.op("sdr", "use", name="1"))         # using the one in use again: nothing to do
        self.assertEqual(self.state("sdr")["changed"], [])

    # P-PROF-04
    def test_a_change_goes_live_and_shows_as_not_saved_until_save(self):
        self.box.put({"types": {"sdr": {"rich": 120, "l_red": -5, "keepWhite": False}}})
        self.assertEqual(self.live("sdr")["rich"], 120)
        self.assertEqual(self.state("sdr")["changed"], ["keepWhite", "l_red", "rich"])
        self.assertEqual(self.on_disk()["sdr"]["list"][0]["values"]["rich"], 100)   # the profile still holds the old
        self.assertIsNone(self.op("sdr", "save"))                  # no name = the one in use
        self.assertEqual(self.state("sdr")["changed"], [])
        self.assertEqual(self.on_disk()["sdr"]["list"][0]["values"]["rich"], 120)
        self.assertEqual(self.live("sdr")["rich"], 120)            # saving changes nothing on the lights

    # P-PROF-05
    def test_save_here_keeps_the_values_in_use_in_another_profile_and_uses_it(self):
        self.two()
        self.op("sdr", "use", name="1")
        self.box.put({"types": {"sdr": {"bri": 80}}})
        self.assertIsNone(self.op("sdr", "save", name="Night"))
        st = self.state("sdr")
        self.assertEqual((st["active"], st["changed"]), ("Night", []))
        disk = {r["name"]: r["values"] for r in self.on_disk()["sdr"]["list"]}
        self.assertEqual((disk["Night"]["bri"], disk["Night"]["rich"]), (80, 100))   # replaced by what was live
        self.assertEqual(disk["1"]["bri"], 100)                    # the profile left behind is as it was saved

    # P-PROF-06
    def test_back_to_saved_drops_the_changes(self):
        self.box.put({"types": {"hdrxbox": {"lift": 100, "red": 100}}})
        self.assertEqual(self.state("hdrxbox")["changed"], ["lift", "red"])
        self.assertIsNone(self.op("hdrxbox", "revert"))
        self.assertEqual((self.live("hdrxbox")["lift"], self.live("hdrxbox")["red"]), (61, 170))
        self.assertEqual(self.state("hdrxbox")["changed"], [])

    # P-PROF-21
    def test_reset_and_copy_from_another_type_are_changes_like_any_other(self):
        self.box.put({"types": {"sdr": dict(self.box.types.today["sdr"])}})      # the page's "Reset SDR"
        self.assertIn("apl", self.state("sdr")["changed"])
        self.op("sdr", "revert")
        self.box.put({"types": {"sdr": self.live("hdrxbox")}})                   # the page's "Copy from HDR xbox"
        self.assertEqual(self.state("sdr")["changed"], ["apl", "lift", "orange", "red", "rich", "skin", "white"])
        self.assertEqual(self.state("hdrxbox")["changed"], [])

    # P-PROF-20
    def test_the_types_own_switch_is_not_part_of_a_profile(self):
        self.two()
        self.box.put({"types": {"sdr": {"on": False}}})
        self.assertEqual(self.state("sdr")["changed"], [])         # switching the type off is not "a change not saved"
        self.op("sdr", "use", name="1")
        self.assertIs(self.box.params["syncTypes"]["sdr"], False)  # and using a profile never switches it back on
        self.assertNotIn("on", self.on_disk()["sdr"]["list"][0]["values"])

    # P-PROF-22
    def test_a_body_with_a_profile_change_and_values_does_the_profile_first(self):
        self.two()
        self.assertIsNone(self.box.put({"profile": {"type": "sdr", "op": "use", "name": "1"}, "types": {"sdr": {"bri": 90}}}))
        st = self.state("sdr")
        self.assertEqual((st["active"], st["changed"], self.live("sdr")["bri"]), ("1", ["bri"], 90))


class ListTests(Base):
    # P-PROF-07
    def test_new_keeps_the_values_in_use_under_the_next_number_or_a_name(self):
        self.box.put({"types": {"hlg": {"rich": 150}}})
        self.assertIsNone(self.op("hlg", "new"))
        self.assertEqual((self.names("hlg"), self.state("hlg")["active"], self.state("hlg")["changed"]), (["1", "2"], "2", []))
        disk = {r["name"]: r["values"]["rich"] for r in self.on_disk()["hlg"]["list"]}
        self.assertEqual(disk, {"1": 170, "2": 150})               # "1" keeps what it had, the change is in "2"
        self.assertIsNone(self.op("hlg", "new", name="  Sport   mode "))
        self.assertEqual(self.names("hlg"), ["1", "2", "Sport mode"])
        self.op("hlg", "use", name="1")
        self.op("hlg", "delete", name="2")
        self.assertIsNone(self.op("hlg", "new"))
        self.assertEqual(self.names("hlg"), ["1", "Sport mode", "2"])   # the lowest free number

    # P-PROF-08
    def test_rename_keeps_the_values_and_the_one_in_use(self):
        self.assertIsNone(self.op("sdr", "rename", name="1", to="Day"))
        self.assertEqual((self.names("sdr"), self.state("sdr")["active"]), (["Day"], "Day"))
        self.assertEqual(self.on_disk()["sdr"]["list"][0]["values"], self.live("sdr"))
        self.op("sdr", "new", name="Night")
        self.assertIn("already has", self.op("sdr", "rename", name="Night", to="day"))    # same name, other case
        self.assertIsNone(self.op("sdr", "rename", name="Night", to="NIGHT"))             # its own name, other case
        self.assertEqual(self.state("sdr")["active"], "NIGHT")
        for bad in ("", "   ", "x" * 25, 7, None, "a\nb\x00"):
            self.assertIn("profile.to", self.op("sdr", "rename", name="Day", to=bad))
        self.assertEqual(self.names("sdr"), ["Day", "NIGHT"])

    # P-PROF-09
    def test_copy_to_another_type_adds_it_there_and_changes_no_light(self):
        self.op("hdrxbox", "rename", name="1", to="Xbox")
        before = self.live("hdr10")
        self.assertIsNone(self.op("hdrxbox", "copy", name="Xbox", toType="hdr10"))
        self.assertEqual(self.names("hdr10"), ["1", "Xbox"])
        self.assertEqual(self.live("hdr10"), before)               # nothing on the lights moved
        self.assertEqual(self.state("hdr10")["active"], "1")       # and the profile in use there stays
        disk = {r["name"]: r["values"] for r in self.on_disk()["hdr10"]["list"]}
        self.assertEqual(disk["Xbox"], self.live("hdrxbox"))
        self.assertIsNone(self.op("hdrxbox", "copy", name="Xbox", toType="hdr10"))   # a second copy gets its own name
        self.assertEqual(self.names("hdr10"), ["1", "Xbox", "Xbox 2"])
        self.assertIsNone(self.op("hdr10", "use", name="Xbox"))
        self.assertEqual(self.live("hdr10")["lift"], 61)           # only "use" puts it on the lights
        self.assertIn("profile.toType", self.op("hdrxbox", "copy", name="Xbox", toType="dv"))
        self.assertIn("profile.toType", self.op("hdrxbox", "copy", name="Xbox"))

    # P-PROF-10
    def test_delete_removes_a_profile_that_is_not_in_use(self):
        self.op("sdr", "new", name="Night")
        self.assertIsNone(self.op("sdr", "delete", name="1"))
        self.assertEqual(self.names("sdr"), ["Night"])
        self.assertEqual([r["name"] for r in self.on_disk()["sdr"]["list"]], ["Night"])
        self.assertEqual(self.names("hdr10"), ["1"])               # another type's "1" is its own

    # P-PROF-11, G-PROF-last
    def test_the_last_profile_of_a_type_is_never_deleted(self):
        self.assertIn("last profile", self.op("sdr", "delete", name="1"))
        self.assertEqual(self.names("sdr"), ["1"])
        self.op("sdr", "new", name="Night")                        # only the count changes: now it goes
        self.assertIsNone(self.op("sdr", "delete", name="1"))
        self.assertIn("last profile", self.op("sdr", "delete", name="Night"))
        self.assertIn("last profile", self.op("sdr", "delete"))    # no name = the one in use
        self.assertEqual(self.names("sdr"), ["Night"])

    # G-PROF-inuse
    def test_the_profile_in_use_is_not_deleted(self):
        self.op("sdr", "new", name="Night")
        self.assertIn("in use", self.op("sdr", "delete", name="Night"))
        self.assertEqual(self.names("sdr"), ["1", "Night"])
        self.op("sdr", "use", name="1")                            # only "which one is in use" changes: now it goes
        self.assertIsNone(self.op("sdr", "delete", name="Night"))

    # G-PROF-max
    def test_a_type_takes_twelve_profiles_and_no_more(self):
        for n in range(2, hs.PROFILE_MAX + 1):
            self.assertIsNone(self.op("sdr", "new"), n)
        self.assertEqual(self.names("sdr"), [str(n) for n in range(1, 13)])
        self.assertIn("at most 12", self.op("sdr", "new"))
        self.assertIn("at most 12", self.op("hdr10", "copy", name="1", toType="sdr"))
        self.assertEqual(len(self.names("sdr")), 12)
        self.op("sdr", "delete", name="5")
        self.assertIsNone(self.op("sdr", "new"))
        self.assertEqual(self.names("sdr")[-1], "5")

    # G-PROF-dupname
    def test_two_profiles_of_one_type_never_share_a_name(self):
        self.assertIn("already has", self.op("sdr", "new", name="1"))
        self.assertIsNone(self.op("sdr", "new", name="Night"))
        self.assertIn("already has", self.op("sdr", "new", name="night"))
        self.assertIsNone(self.op("hdr10", "new", name="Night"))   # another type may use the same name
        for bad in ("", "x" * 25, 5, ["a"]):
            self.assertIn("profile.name", self.op("sdr", "new", name=bad))
        self.assertEqual(self.names("sdr"), ["1", "Night"])

    # P-PROF-19
    def test_a_wrong_request_is_refused_and_changes_nothing(self):
        before = Path(self.ppath).read_bytes()
        self.assertIn("profile.type", self.box.put({"profile": {"type": "dv", "op": "use"}}))
        self.assertIn("profile.type", self.box.put({"profile": "sdr"}))
        self.assertIn("profile.op", self.op("sdr", "wipe"))
        self.assertIn("profile.op", self.box.put({"profile": {"type": "sdr"}}))
        for what in ("use", "save", "rename", "copy", "delete"):
            self.assertIn("no such profile", self.op("sdr", what, name="gone", to="x", toType="hdr10"), what)
        self.assertIn("no such profile", self.op("sdr", "use", name=5))
        self.assertEqual(Path(self.ppath).read_bytes(), before)
        # a refused profile change stops the whole body: the values beside it are not taken either
        self.assertIn("profile.op", self.box.put({"profile": {"type": "sdr", "op": "x"}, "types": {"sdr": {"rich": 222}}}))
        self.assertEqual(self.live("sdr")["rich"], 100)


class TypeSwitchTests(Base):
    def setUp(self):
        super().setUp()
        hs.TV_SPEC.update(spec=None, version=None, at=None, key=None, taken=0)
        for p in (patch.object(hs, "BOX", self.box), patch.object(hs, "_SPEC_NOW", (None, None, None, None)),
                  patch.object(hs.SYNCBOX, "snapshot", lambda: {})):
            p.start()
            self.addCleanup(p.stop)

    def playing(self, mode, hdr_type, now):
        hs.tv_spec_poll(lambda: spec(mode, hdr_type, version=int(now)), now=now)
        return hs.tv_spec_now(now + 0.1)["type"]

    # P-PROF-12
    def test_the_playing_type_uses_its_own_profile_in_use(self):
        self.box.put({"types": {"hdr10": {"rich": 250}}})
        self.op("hdr10", "new", name="Strong")                     # hdr10: "Strong" (250) in use, "1" (170) kept
        self.assertEqual(self.playing("sdr", "sdr", 100.0)["rich"], 100)
        self.assertEqual(self.playing("hdr", "hdr10", 101.0)["rich"], 250)
        self.op("hdr10", "use", name="1")                          # switched while it plays: the next spec has it
        self.assertEqual(hs.tv_spec_now(101.2)["type"]["rich"], 170)
        self.assertEqual(self.playing("sdr", "sdr", 102.0)["rich"], 100)   # SDR never saw hdr10's profiles
        self.assertEqual(self.state("sdr"), {"active": "1", "changed": [], "list": [{"name": "1", "saved": 1000.0}]})
        self.assertEqual(self.playing("hdr", "dolbyvision", 103.0)["rich"], 170)   # Dolby Vision plays with HDR10's
        self.op("hdr10", "use", name="Strong")
        self.assertEqual(hs.tv_spec_now(103.2)["type"]["rich"], 250)


class FileTests(Base):
    # P-PROF-14
    def test_a_file_that_cannot_be_read_is_put_aside_and_nothing_on_the_lights_changes(self):
        self.op("sdr", "new", name="Night")
        for rubbish in ('{"types": {"sdr": {"list": [', "[1, 2]", '{"types": 5}', ""):
            with open(self.ppath, "w") as f:
                f.write(rubbish)
            if os.path.exists(self.ppath + ".unusable"):
                os.remove(self.ppath + ".unusable")
            before = Path(self.tpath).read_bytes()
            box = self.start()
            self.assertIn("kept as colour-profiles.json.unusable", box.profiles.error, rubbish)
            self.assertEqual(self.said, ["colour profiles: " + box.profiles.error])   # and the service's log says it
            self.assertEqual(Path(self.ppath + ".unusable").read_text(), rubbish)   # never written over
            self.assertEqual(self.names("sdr", box), ["1"])
            self.assertEqual(self.on_disk()["sdr"]["list"][0]["values"], self.live("sdr", box))
            self.assertEqual(Path(self.tpath).read_bytes(), before)
            self.assertEqual(box.status([])["profilesError"], box.profiles.error)   # the page is told
            self.assertIsNone(self.op("sdr", "new", box))          # and the profiles work
            self.assertEqual(box.profiles.error, "")

    # P-PROF-15
    def test_rubbish_inside_a_good_file_is_left_out_and_what_is_missing_is_made_from_the_values_in_use(self):
        good = {"name": "Night", "values": {"rich": 140, "warm": 99999, "nonsense": 1, "bri": "x"}, "saved": 5}
        with open(self.ppath, "w") as f:
            json.dump({"types": {"sdr": {"active": "gone", "list": [good, {"name": "night", "values": {}}, {"name": "", "values": {}},
                                                               {"name": "x" * 30, "values": {}}, {"name": "no values"}, "text", 7,
                                                               {"name": "Day", "values": {"rich": 90}, "saved": "yesterday"}]},
                                 "hdr10": "text", "hlg": {"list": "text"}, "hdr10plus": {"list": []}, "tv": {"list": [good]}}}, f)
        box = self.start()
        self.assertEqual(self.names("sdr", box), ["Night", "Day"])   # the second "night", the nameless, the rubbish: out
        self.assertEqual(self.state("sdr", box)["active"], "Night")  # the one in use was gone: the first
        self.assertEqual(self.state("sdr", box)["list"][1]["saved"], 1000.0)
        self.op("sdr", "use", box, name="Night")
        v = self.live("sdr", box)
        self.assertEqual((v["rich"], v["warm"], v["bri"], v["apl"]), (140, 8000, 100, 20))   # clamped; the rest from live
        self.assertNotIn("nonsense", v)
        for t in ("hdr10", "hlg", "hdr10plus", "hdrxbox"):
            self.assertEqual((self.names(t, box), self.state(t, box)["changed"]), (["1"], []), t)
        self.assertEqual(box.profiles.error, "")
        many = [{"name": str(n), "values": {}} for n in range(1, 20)]
        with open(self.ppath, "w") as f:
            json.dump({"types": {"sdr": {"active": "3", "list": many}}}, f)
        box = self.start()
        self.assertEqual(len(self.names("sdr", box)), hs.PROFILE_MAX)

    # P-PROF-18
    def test_a_disk_that_refuses_the_file_is_reported_and_the_change_still_works(self):
        self.box.put({"types": {"sdr": {"rich": 140}}})
        self.op("sdr", "new", name="Night")
        self.op("sdr", "use", name="1")
        self.box.profiles.path = os.path.join(self.dir.name, "no-such-folder", "colour-profiles.json")
        err = self.op("sdr", "new", name="Day")
        self.assertIn("profiles not saved on the Pi", err)
        self.assertEqual(self.names("sdr"), ["1", "Night", "Day"])  # works until the next restart, as the text says
        self.assertEqual(self.box.status([])["profilesError"], err)
        self.assertIn("profiles not saved", self.op("sdr", "use", name="Night"))
        self.assertEqual(self.state("sdr")["active"], "Night")
        self.assertEqual(self.live("sdr")["rich"], 140)
        self.box.profiles.path = self.ppath
        self.assertIsNone(self.op("sdr", "save"))
        self.assertEqual(self.box.profiles.error, "")
        # the values' own file refused: the profile is on the lights and in use, and the page is told
        self.box.types.path = os.path.join(self.dir.name, "no-such-folder", "colour-types.json")
        self.assertIn("not saved on the Pi", self.op("sdr", "use", name="1"))
        self.assertEqual(self.state("sdr"), dict(self.state("sdr"), active="1", changed=[]))
        self.assertEqual(self.live("sdr")["rich"], 100)
        self.assertIn("not saved on the Pi", self.box.status([])["typesError"])   # and it stays on the page
        # a file that cannot even be put aside: said, and the profiles work in memory
        with open(self.ppath, "w") as f:
            f.write("{")
        with patch.object(hs.os, "replace", side_effect=OSError("read-only")):
            box = self.start()
        self.assertIn("work until the next restart", box.profiles.error)
        self.assertEqual(Path(self.ppath).read_text(), "{")
        self.assertEqual(self.names("sdr", box), ["1"])

    # P-PROF-23
    def test_before_the_profiles_are_loaded_a_change_is_refused(self):
        box = hs.Box()
        self.assertIn("not loaded", box.put({"profile": {"type": "sdr", "op": "new"}}))
        self.assertEqual(box.profiles.state(), {})
        self.assertEqual(hs.Profiles(box.types).load(), None)      # no path: in memory only, nothing written
        self.assertEqual(os.listdir(self.dir.name).count("colour-profiles.json.tmp"), 0)


class TwoTabsTests(Base):
    # P-PROF-16
    def test_two_pages_changing_at_once_lose_nothing_and_leave_a_good_file(self):
        errs = []

        def tab(t, i):
            for n in range(6):
                name = "%s-%d-%d" % (t, i, n)
                e = self.op(t, "new", name=name) if len(name) <= hs.PROFILE_NAME_MAX else "long"
                if e is None:
                    self.box.put({"types": {t: {"bri": 50 + i * 10 + n}}})
                    e = self.op(t, "save", name=name)
                if e and "at most" not in e:
                    errs.append(e)
                if n % 2 and name in self.names(t):
                    self.op(t, "rename", name=name, to=name + "r")

        threads = [threading.Thread(target=tab, args=(t, i)) for i in range(3) for t in ("sdr", "hdr10")]
        for th in threads:
            th.start()
        for th in threads:
            th.join(20)
        self.assertEqual(errs, [])
        disk = self.on_disk()                                      # one whole, readable file
        for t in ("sdr", "hdr10"):
            rows = disk[t]["list"]
            names = [r["name"] for r in rows]
            self.assertEqual(len(names), hs.PROFILE_MAX, t)        # 1 + 18 asked, 12 the most
            self.assertEqual(len({n.lower() for n in names}), len(names))
            self.assertIn(disk[t]["active"], names)
            self.assertEqual(names, self.names(t))                 # memory and file agree
        again = self.start()
        self.assertEqual(self.names("sdr", again), self.names("sdr"))

    # P-PROF-16b
    def test_a_page_that_shows_an_old_list_is_told_and_changes_nothing(self):
        self.op("sdr", "new", name="Night")                        # both tabs show 1 + Night, "Night" in use
        self.op("sdr", "use", name="1")
        self.assertIsNone(self.op("sdr", "delete", name="Night"))  # tab A deletes it
        live = self.live("sdr")
        for what, more in (("use", {}), ("save", {}), ("delete", {}), ("rename", {"to": "x"}), ("copy", {"toType": "hlg"})):
            self.assertIn("no such profile", self.op("sdr", what, name="Night", **more), what)   # tab B still shows it
        self.assertEqual((self.live("sdr"), self.names("sdr"), self.names("hlg")), (live, ["1"], ["1"]))
        # both tabs save their own change into the same profile: the later one is what is kept, whole
        self.box.put({"types": {"sdr": {"rich": 111}}})
        self.op("sdr", "save")
        self.box.put({"types": {"sdr": {"warm": 4444}}})
        self.op("sdr", "save")
        v = self.on_disk()["sdr"]["list"][0]["values"]
        self.assertEqual((v["rich"], v["warm"], self.state("sdr")["changed"]), (111, 4444, []))


class HttpTests(Base):
    def setUp(self):
        super().setUp()
        self.srv = hs.start_box_server(self.box, [], "t0ken", bind="127.0.0.1", port=0)
        self.addCleanup(self.srv.server_close)
        self.addCleanup(self.srv.shutdown)
        self.url = "http://127.0.0.1:%d/box" % self.srv.server_address[1]

    def call(self, body=None):
        req = urllib.request.Request(self.url, data=None if body is None else json.dumps(body).encode(),
                                     method="GET" if body is None else "PUT", headers={"X-Box-Token": "t0ken"})
        try:
            with urllib.request.urlopen(req, timeout=5) as r:
                return r.status, json.load(r)
        except urllib.error.HTTPError as e:
            return e.code, json.load(e)

    # P-PROF-17
    def test_the_page_reads_and_changes_profiles_through_box(self):
        with patch.object(hs, "set_diyhue_keepalive"), patch.object(hs, "diyhue_keepalive", lambda: None):
            code, j = self.call()
            self.assertEqual(code, 200)
            self.assertEqual(j["profiles"]["hdrxbox"], {"active": "1", "changed": [], "list": [{"name": "1", "saved": 1000.0}]})
            self.assertEqual(j["profilesError"], "")
            code, j = self.call({"types": {"hdrxbox": {"lift": 70}}})
            self.assertEqual((code, j["profiles"]["hdrxbox"]["changed"]), (200, ["lift"]))
            code, j = self.call({"profile": {"type": "hdrxbox", "op": "new", "name": "Game"}})
            self.assertEqual((code, j["profiles"]["hdrxbox"]["active"], j["types"]["hdrxbox"]["lift"]), (200, "Game", 70))
            code, j = self.call({"profile": {"type": "hdrxbox", "op": "use", "name": "1"}})
            self.assertEqual((code, j["types"]["hdrxbox"]["lift"]), (200, 61))       # the answer already has the values
            code, j = self.call({"profile": {"type": "hdrxbox", "op": "delete", "name": "1"}})
            self.assertEqual(code, 400)
            self.assertIn("in use", j["error"])
            self.assertEqual(self.call()[1]["profiles"]["hdrxbox"]["active"], "1")


class EveryMixTests(Base):
    # C-PROF-01
    def test_every_order_of_changes_keeps_the_rules(self):
        """4000 changes in a fixed made-up order over every op, every type, good and bad names. After each one:
        every type has 1..12 profiles with different names, the one in use is in the list, "changed" is exactly
        what differs between the lights and it, a refusal changed nothing, and the file loads back to the same."""
        rnd = random.Random(20261219)
        names = ["1", "2", "Night", "night", "Day", "Game", "x" * 24, "x" * 25, "", "Film night", None]
        keys = ["rich", "warm", "bri", "lift", "apl", "red", "l_red", "b_top", "white", "dark"]
        ops = ["use", "save", "revert", "new", "rename", "copy", "delete", "edit", "edit", "wipe"]
        took = {o: 0 for o in ops}
        for step in range(4000):
            t, what = rnd.choice(hs.TYPE_NAMES), rnd.choice(ops)
            before = json.dumps([self.box.profiles.data, self.box.types.values], sort_keys=True)
            if what == "edit":
                k = rnd.choice(keys)
                lo, hi, _ = hs.tv_colour.TYPE_KEYS[k]
                err = self.box.put({"types": {t: {k: rnd.randint(lo - 5, hi + 5)}}})
            else:
                body = {"type": t, "op": what}
                if rnd.random() < 0.8:
                    body["name"] = rnd.choice(names + self.names(t) * 3)
                body["to"], body["toType"] = rnd.choice(names), rnd.choice(hs.TYPE_NAMES + ("dv",))
                err = self.box.put({"profile": body})
            if err is None:
                took[what] += 1
            else:
                self.assertEqual(json.dumps([self.box.profiles.data, self.box.types.values], sort_keys=True), before, (step, what, err))
            for ty in hs.TYPE_NAMES:
                one, st = self.box.profiles.data[ty], self.box.profiles.state()[ty]
                rows = one["list"]
                self.assertTrue(1 <= len(rows) <= hs.PROFILE_MAX, (step, ty))
                low = [r["name"].lower() for r in rows]
                self.assertEqual(len(set(low)), len(low), (step, ty))
                self.assertTrue(all(hs.profile_name(r["name"]) == r["name"] for r in rows), (step, ty))
                self.assertIn(one["active"], [r["name"] for r in rows], (step, ty))
                cur = next(r for r in rows if r["name"] == one["active"])["values"]
                live = self.box.types.values[ty]
                self.assertEqual(st["changed"], sorted(k for k in live if live[k] != cur[k]), (step, ty))
                for r in rows:
                    self.assertEqual(r["values"], hs.tv_colour.clean_type(r["values"]), (step, ty))   # whole and in range
        self.assertEqual(took["wipe"], 0)
        self.assertTrue(all(took[o] > 20 for o in ops if o != "wipe"), took)   # every op really ran
        again = self.start()
        self.assertEqual(again.profiles.data, self.box.profiles.data)
        self.assertEqual(again.types.values, self.box.types.values)


class PageTests(unittest.TestCase):
    # U-PROF-01
    def test_every_change_the_page_asks_for_is_one_the_service_takes(self):
        import re
        asked = set(re.findall(r"\{op:'(\w+)'", PAGE))
        self.assertEqual(asked, {"use", "save", "revert", "reset", "new", "rename", "copy", "delete"})
        box = hs.Box()
        box.profiles.load()
        for what in asked:   # none of them is an unknown op to the service
            self.assertNotIn("profile.op", box.put({"profile": {"type": "sdr", "op": what, "name": "?"}}) or "", what)
        self.assertIn("api({profile:Object.assign({type:sel},op)})", PAGE)
        self.assertIn("$('pfNew').disabled=q.list.length>=%d;" % hs.PROFILE_MAX, PAGE)   # the page's limit is the service's
        self.assertIn("q.list.length>=%d?'✖ %d profiles is the most for one type'" % (hs.PROFILE_MAX, hs.PROFILE_MAX), PAGE)
        self.assertIn("up to %d letters" % hs.PROFILE_NAME_MAX, PAGE)

    # U-PROF-02
    def test_delete_asks_first_and_is_closed_for_the_last_profile_and_the_one_in_use(self):
        self.assertIn("if(!confirm('Delete profile '+d.pdel+' of '+NAMES[sel]+'? This cannot be undone.'))return true;", PAGE)
        self.assertIn("""data-pdel="${n}"${use||last?' disabled':''}""", PAGE)
        self.assertIn("last=q.list.length<2", PAGE)
        self.assertIn("✖ Delete: the last profile stays", PAGE)
        # using another profile or going back to saved with changes not saved asks first too
        self.assertIn("if(ch&&!confirm('Profile '+q.active+' has '", PAGE)
        self.assertIn("if(!confirm('Drop the '+ch+' change'", PAGE)
        self.assertIn("if(d.psave!==q.active&&!confirm('Replace profile '", PAGE)

    # U-PROF-03
    def test_a_profile_name_typed_by_the_owner_is_never_page_code(self):
        self.assertIn("const esc=t=>String(t).replace(/[&<>\"']/g,c=>'&#'+c.charCodeAt(0)+';');", PAGE)
        import re
        row = PAGE[PAGE.index("$('rowsP').innerHTML="):PAGE.index("async function pf(")]
        self.assertIn("n=esc(r.name)", row)
        self.assertNotIn("${r.name}", row)                         # every use of a name in the list goes through esc()
        self.assertEqual(set(re.findall(r"\$\{(\w+)\}", row)) - {"n", "save", "menu", "sub", "use", "k"}, set())


if __name__ == "__main__":
    unittest.main()
