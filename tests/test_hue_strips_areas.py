"""hue-strips (local/hue-strips): profiles for each entertainment area, and the area switch (owner 2026-12-19).
Every area has, for each content type, its own profiles, profile in use and values in use; the area in use is the one
the sender streams to. PUT /box {"area"} tells the sender (Sync Box or TV app) to stream to another area.

One test per path of docs/flow-map/areas.md; the ID is in the comment above each test.
Run with: python -m unittest discover -s tests -p 'test_hue_strips_areas.py'
"""
import hashlib
import json
import os
import threading
import time
import unittest
from pathlib import Path
from http.server import BaseHTTPRequestHandler, HTTPServer
from unittest.mock import patch

from test_hue_strips_tv_spec import hs
from test_hue_strips_profiles import Base as ProfBase, LIVE

PAGE = (Path(__file__).resolve().parents[1] / "local" / "hue-strips" / "page.html").read_text(encoding="utf-8")

A, B = "Philips", "Esp32 strips"
SB_IP = "192.168.1.121"
GROUPS = {"id-a": {"name": A, "numLights": 5, "active": True}, "id-b": {"name": B, "numLights": 2, "active": False}}


def md5(path):
    with open(path, "rb") as f:
        return hashlib.md5(f.read()).hexdigest()


class Base(ProfBase):
    def setUp(self):
        super().setUp()
        self.frame = os.path.join(self.dir.name, "lastframe.json")
        self.measure = hs.Measure(os.path.join(self.dir.name, "flag"), self.frame, os.path.join(self.dir.name, "fwd.json"))
        for p in (patch.object(hs, "MEASURE", self.measure), patch.object(hs, "BOX", self.box)):
            p.start()
            self.addCleanup(p.stop)

    def stream(self, area=A, ip=SB_IP):
        """A stream is running into this area (None: no stream)."""
        if area is None:
            if os.path.exists(self.frame):
                os.remove(self.frame)
            return
        with open(self.frame, "w") as f:
            json.dump({"t": time.time(), "ip": ip, "owner": "x", "frames": 1, "area": area, "channels": []}, f)

    def aop(self, area, t, what, **more):
        return self.op(t, what, area=area, **more)

    def anames(self, area, t):
        return [r["name"] for r in self.box.profiles.areas()["profiles"][area][t]["list"]]

    def astate(self, area, t):
        return self.box.profiles.areas()["profiles"][area][t]

    def avalues(self, area, t):
        return self.box.profiles.areas()["values"][area][t]

    def file(self):
        with open(self.ppath) as f:
            return json.load(f)

    @property
    def spath(self):
        return self.ppath[:-5] + "-areas.json"

    def side(self):
        with open(self.spath) as f:
            return json.load(f)


class MigrationTests(Base):
    # P-AREA-01
    def test_a_file_from_before_the_areas_goes_to_both_areas_and_nothing_changes_live(self):
        box = self.box
        self.op("sdr", "new", name="Night")
        self.box.put({"types": {"sdr": {"rich": 150}}})          # an unsaved edit on the values in use
        old = self.file()                                        # what the earlier code kept: this file alone
        self.assertEqual(list(old), ["types"])
        os.remove(self.spath)
        before, tsum, psum = self.live("sdr"), md5(self.tpath), md5(self.ppath)
        self.box = box = self.start()
        self.assertEqual(self.said, [])
        self.assertEqual((self.live("sdr"), md5(self.tpath), md5(self.ppath)), (before, tsum, psum))   # the live values and both files: untouched
        ar = box.profiles.areas()
        self.assertEqual((ar["inUse"], ar["list"]), (A, [A, B]))
        for area in (A, B):
            self.assertEqual(self.anames(area, "sdr"), ["1", "Night"])
            self.assertEqual(self.astate(area, "sdr")["active"], "Night")
            self.assertEqual(self.avalues(area, "sdr"), before)
            self.assertEqual(self.astate(area, "sdr")["changed"], ["rich"])
        self.assertEqual((self.side()["area"], list(self.side()["others"])), (A, [B]))   # the areas are in their own file

    # P-AREA-14
    def test_going_back_to_the_earlier_code_and_forward_again_loses_no_area(self):
        self.aop(A, "sdr", "new", name="phOnly")
        self.aop(B, "sdr", "new", name="espOnly")
        self.stream(B)
        hs.area_follow(self.box)
        self.box.put({"types": {"sdr": {"rich": 150}}})
        # the earlier code: it knows one list (it reads "types"), changes it and writes the file its own way
        d = self.file()
        d["types"]["sdr"]["list"].append({"name": "madeByOld", "values": d["types"]["sdr"]["list"][0]["values"], "saved": 9})
        with open(self.ppath, "w") as f:
            json.dump({"types": d["types"]}, f, indent=1)
        box = self.start()
        ar = box.profiles.areas()
        self.assertEqual((ar["inUse"], ar["list"]), (B, [B, A]))
        self.assertEqual([r["name"] for r in ar["profiles"][B]["sdr"]["list"]], ["1", "espOnly", "madeByOld"])
        self.assertEqual([r["name"] for r in ar["profiles"][A]["sdr"]["list"]], ["1", "phOnly"])
        self.assertEqual((ar["values"][B]["sdr"]["rich"], ar["values"][A]["sdr"]["rich"]), (150, 100))

    # P-AREA-15
    def test_a_power_cut_while_the_area_changes_is_put_right_at_the_next_start(self):
        self.aop(B, "sdr", "new", name="Wall")
        self.aop(B, "sdr", "reset", neutral=True)                # the wall's own values, not saved
        self.box.put({"types": {"sdr": {"rich": 150}}})          # Philips' own values, not saved
        want_b, want_a = self.avalues(B, "sdr"), self.live("sdr")
        for cut_at in (1, 2, 3):                                 # after the 1st, 2nd, 3rd of the four writes
            with self.subTest(cut_at=cut_at):
                for f in (self.tpath, self.ppath, self.spath):
                    with open(f, "rb") as src, open(f + ".keep", "wb") as dst:
                        dst.write(src.read())
                done = []

                def replace(a, b, real=os.replace):
                    if len(done) >= cut_at:
                        raise KeyboardInterrupt                  # the power goes
                    done.append(b)
                    real(a, b)
                box = self.start()
                with patch.object(hs.os, "replace", replace):
                    self.assertRaises(KeyboardInterrupt, box.profiles.set_area, B)
                self.assertEqual(len(done), cut_at)
                again = self.start()
                ar = again.profiles.areas()
                self.assertEqual((ar["inUse"], again.profiles.error), (B, ""))
                self.assertEqual((ar["values"][B]["sdr"], ar["values"][A]["sdr"]), (want_b, want_a))
                self.assertEqual(([r["name"] for r in ar["profiles"][B]["sdr"]["list"]], ar["profiles"][B]["sdr"]["active"]), (["1", "Wall"], "Wall"))
                self.assertEqual([r["name"] for r in ar["profiles"][A]["sdr"]["list"]], ["1"])
                self.assertEqual(dict(again.types.values["sdr"]), want_b)
                self.assertNotIn("next", self.side())            # the note of the change is gone
                self.assertEqual(self.start().profiles.areas(), ar)
                for f in (self.tpath, self.ppath, self.spath):
                    os.replace(f + ".keep", f)

    # G-AREA-heal
    def test_values_changed_after_the_cut_are_not_taken_for_the_last_areas(self):
        self.aop(B, "sdr", "reset", neutral=True)
        d = self.side()
        nxt = d["others"].pop(B)
        d.update({"area": B, "from": A, "next": nxt})
        d["others"][A] = dict(self.box.profiles.all[A], **{t: dict(v, work=self.live(t)) for t, v in self.box.profiles.all[A].items()})
        with open(self.tpath) as f:
            live = json.load(f)
        live["types"]["sdr"]["rich"] = 222                       # neither the last area's values nor the new one's
        for path, obj in ((self.spath, d), (self.tpath, live)):
            with open(path, "w") as f:
                json.dump(obj, f)
        box = self.start()
        self.assertEqual((box.profiles.area, box.types.values["sdr"]["rich"]), (B, 222))
        d["from"] = "Nowhere"                                    # a note that names no area kept: the values stay
        live["types"]["sdr"]["rich"] = 100
        for path, obj in ((self.spath, d), (self.tpath, live)):
            with open(path, "w") as f:
                json.dump(obj, f)
        self.assertEqual(self.start().types.values["sdr"]["warm"], LIVE["sdr"].get("warm", 6500))

    # G-AREA-sidefile
    def test_an_areas_file_that_cannot_be_read_is_put_aside_and_the_lists_stay(self):
        self.op("sdr", "new", name="Night")
        with open(self.spath, "w") as f:
            f.write("{not json")
        box = self.start()
        self.assertIn("colour-profiles-areas.json not usable", box.profiles.error)
        self.assertIn("kept as colour-profiles-areas.json.unusable", box.profiles.error)
        self.assertNotIn('profile "1" made', box.profiles.error)
        self.assertTrue(os.path.exists(self.spath + ".unusable"))
        ar = box.profiles.areas()
        self.assertEqual((ar["list"], [r["name"] for r in ar["profiles"][A]["sdr"]["list"]], [r["name"] for r in ar["profiles"][B]["sdr"]["list"]]),
                         ([A, B], ["1", "Night"], ["1", "Night"]))
        with open(self.spath, "w") as f:
            f.write("[]")
        with patch.object(hs.os, "replace", side_effect=OSError("read-only")):
            box = self.start()
        self.assertIn("profiles work until the next restart", box.profiles.error)
        self.assertEqual(box.profiles.areas()["list"], [A, B])

    # G-AREA-typesfile
    def test_a_values_file_that_is_not_an_object_is_said_and_todays_values_are_used(self):
        with open(self.tpath, "w") as f:
            f.write("[1, 2]")
        box = self.start()
        self.assertIn("colour-types.json not usable (not an object)", box.types.error)
        self.assertEqual(box.profiles.areas()["list"], [A, B])

    # P-AREA-02
    def test_a_first_start_makes_profile_1_in_both_areas(self):
        for area in (A, B):
            for t in hs.TYPE_NAMES:
                self.assertEqual(self.anames(area, t), ["1"])
                self.assertEqual(self.astate(area, t)["changed"], [])
        self.assertEqual((list(self.file()), sorted(self.side())), (["types"], ["area", "others"]))
        self.assertEqual((self.side()["area"], list(self.side()["others"])), (A, [B]))

    # P-AREA-03
    def test_a_restart_keeps_the_area_in_use_and_the_other_areas_values(self):
        self.aop(B, "sdr", "new", name="Wall")
        self.assertIsNone(self.aop(B, "sdr", "reset", neutral=True))
        self.stream(B)
        self.assertTrue(hs.area_follow(self.box))
        self.box.put({"types": {"hdr10": {"rich": 222}}})        # on B, not saved in a profile
        self.stream(A)
        hs.area_follow(self.box)
        again = self.start()
        ar = again.profiles.areas()
        self.assertEqual((ar["inUse"], ar["values"][B]["hdr10"]["rich"], ar["values"][A]["hdr10"]["rich"]), (A, 222, 170))
        self.assertEqual(ar["profiles"][B]["sdr"]["active"], "Wall")
        self.assertEqual(ar["values"][B]["sdr"], hs.tv_colour.clean_type(hs.tv_colour.neutral_type(), None))
        self.assertEqual(again.profiles.all, self.box.profiles.all)

    # G-AREA-file
    def test_unusable_parts_of_the_file_are_left_out(self):
        d = self.side()
        d["others"] = {"": d["others"][B], "x" * 65: {}, " pad ": {}, "Third": "rubbish", B: {"sdr": {"list": "no"}}}
        d["area"] = 7
        with open(self.spath, "w") as f:
            json.dump(d, f)
        box = self.start()
        self.assertEqual((box.profiles.areas()["inUse"], box.profiles.areas()["list"]), (A, [A, B]))
        self.assertEqual([r["name"] for r in box.profiles.all[B]["sdr"]["list"]], ["1"])
        with open(self.ppath, "w") as f:
            f.write("[1, 2]")
        box = self.start()
        self.assertIn("no profiles in it", box.profiles.error)
        self.assertTrue(os.path.exists(self.ppath + ".unusable"))
        d["others"] = {"n%d" % i: {} for i in range(12)}
        with open(self.spath, "w") as f:
            json.dump(d, f)
        self.assertEqual(len(self.start().profiles.areas()["list"]), hs.AREA_MAX)


class OtherAreaTests(Base):
    # P-AREA-04
    def test_every_change_in_the_area_not_in_use_leaves_the_light_alone(self):
        live, tsum = {t: self.live(t) for t in hs.TYPE_NAMES}, md5(self.tpath)
        self.assertIsNone(self.aop(B, "hdrxbox", "new", name="Game"))
        self.assertIsNone(self.aop(B, "hdrxbox", "reset"))
        self.assertEqual(self.astate(B, "hdrxbox")["changed"], ["apl", "lift"])   # today's defaults for this type
        self.assertIsNone(self.aop(B, "hdrxbox", "save"))
        self.assertEqual(self.astate(B, "hdrxbox")["changed"], [])
        self.assertIsNone(self.aop(B, "hdrxbox", "use", name="1"))
        self.assertEqual((self.avalues(B, "hdrxbox")["lift"], self.astate(B, "hdrxbox")["active"]), (61, "1"))
        self.assertIsNone(self.aop(B, "hdrxbox", "reset", neutral=True))
        self.assertEqual(self.avalues(B, "hdrxbox")["rich"], 100)
        self.assertIsNone(self.aop(B, "hdrxbox", "revert"))
        self.assertEqual(self.avalues(B, "hdrxbox")["rich"], 170)
        self.assertIsNone(self.aop(B, "hdrxbox", "rename", name="Game", to="Play"))
        self.assertIsNone(self.aop(B, "hdrxbox", "delete", name="Play"))
        self.assertEqual(self.anames(B, "hdrxbox"), ["1"])
        self.assertEqual(({t: self.live(t) for t in hs.TYPE_NAMES}, md5(self.tpath)), (live, tsum))
        self.assertEqual(self.names("hdrxbox"), ["1"])           # and area A's list never moved
        self.assertEqual(self.start().profiles.all, self.box.profiles.all)   # all of it is on the disk

    # P-AREA-05
    def test_reset_puts_the_values_in_use_back_to_the_defaults_and_keeps_the_profiles(self):
        self.box.put({"types": {"sdr": {"rich": 150}}})
        self.assertIsNone(self.op("sdr", "save"))
        self.assertIsNone(self.op("sdr", "reset"))               # the area in use: the light changes
        self.assertEqual(self.live("sdr"), dict(self.box.types.today["sdr"]))
        self.assertEqual(self.state("sdr")["active"], "1")
        self.assertIsNone(self.op("sdr", "revert"))
        self.assertEqual(self.live("sdr")["rich"], 150)          # the saved profile was not touched
        self.assertIsNone(self.op("sdr", "reset", neutral=True))
        self.assertEqual(self.live("sdr"), hs.tv_colour.clean_type(hs.tv_colour.neutral_type(), None))

    # G-AREA-unknown
    def test_an_area_that_is_not_kept_is_refused(self):
        before = json.dumps(self.box.profiles.all, sort_keys=True)
        for area in ("Nowhere", "", 3, None, ["Philips"]):
            self.assertIn("profile.area", self.aop(area, "sdr", "new"))
            self.assertIn("profile.toArea", self.op("sdr", "copy", toArea=area))
        self.assertEqual(json.dumps(self.box.profiles.all, sort_keys=True), before)

    # G-AREA-last, G-AREA-inuse
    def test_the_last_profile_and_the_one_in_use_stay_in_each_area(self):
        self.assertIn("last profile", self.aop(B, "sdr", "delete"))
        self.aop(B, "sdr", "new", name="Two")
        self.assertIn("in use", self.aop(B, "sdr", "delete", name="Two"))
        self.assertIsNone(self.aop(B, "sdr", "delete", name="1"))
        self.assertEqual((self.anames(B, "sdr"), self.names("sdr")), (["Two"], ["1"]))


class CopyTests(Base):
    # P-AREA-06
    def test_copy_goes_to_another_area_another_type_or_both(self):
        self.box.put({"types": {"sdr": {"rich": 150}}})
        self.op("sdr", "new", name="Film")
        live = {t: self.live(t) for t in hs.TYPE_NAMES}
        self.assertIsNone(self.op("sdr", "copy", name="Film", toArea=B))
        self.assertIsNone(self.op("sdr", "copy", name="Film", toArea=B, toType="hlg"))
        self.assertIsNone(self.op("sdr", "copy", name="Film", toType="hdr10"))
        self.assertIsNone(self.op("sdr", "copy", name="Film", toArea=A))   # asked for: a second one in its own list
        self.assertEqual((self.anames(B, "sdr"), self.anames(B, "hlg"), self.names("hdr10"), self.names("sdr")),
                         (["1", "Film"], ["1", "Film"], ["1", "Film"], ["1", "Film", "Film 2"]))
        self.assertEqual(self.box.profiles.all[B]["hlg"]["list"][1]["values"]["rich"], 150)
        self.assertEqual((self.astate(B, "sdr")["active"], self.astate(B, "hlg")["active"]), ("1", "1"))
        self.assertEqual({t: self.live(t) for t in hs.TYPE_NAMES}, live)    # a copy changes no light
        self.assertEqual(self.avalues(B, "sdr")["rich"], 100)

    # P-AREA-07
    def test_copy_and_use_makes_it_the_targets_profile_in_use_at_once(self):
        self.box.put({"types": {"sdr": {"rich": 150}}})
        self.op("sdr", "new", name="Film")
        self.assertIsNone(self.op("sdr", "copy", name="Film", toArea=B, use=True))
        self.assertEqual((self.astate(B, "sdr")["active"], self.avalues(B, "sdr")["rich"], self.astate(B, "sdr")["changed"]),
                         ("Film", 150, []))
        self.assertEqual(self.live("hdr10")["rich"], 170)
        self.assertIsNone(self.op("sdr", "copy", name="Film", toType="hdr10", use=True))   # the live area: the light changes
        self.assertEqual((self.state("hdr10")["active"], self.live("hdr10")["rich"]), ("Film", 150))
        self.assertEqual(self.start().profiles.all, self.box.profiles.all)

    # P-AREA-13, G-AREA-copy-as
    def test_a_copy_can_carry_its_own_name(self):
        self.assertIsNone(self.op("hdrxbox", "copy", toType="sdr", **{"as": "HDR xbox 1"}))
        self.assertIsNone(self.op("hdrxbox", "copy", toType="sdr", use=True, **{"as": "HDR xbox 1"}))   # taken: numbered
        self.assertEqual((self.names("sdr"), self.state("sdr")["active"]), (["1", "HDR xbox 1", "HDR xbox 1 2"], "HDR xbox 1 2"))
        self.assertEqual(self.live("sdr")["lift"], 61)
        for bad in ("", "x" * 25, 5, None, " "):
            self.assertIn("profile.as", self.op("hdrxbox", "copy", toType="sdr", **{"as": bad}), bad)
        self.assertEqual(len(self.names("sdr")), 3)

    # G-AREA-copy-target, G-AREA-copy-max
    def test_copy_needs_a_target_and_room_there(self):
        self.assertIn("where the copy goes", self.op("sdr", "copy"))
        self.assertIn("profile.toType", self.op("sdr", "copy", toArea=B, toType="nope"))
        for i in range(hs.PROFILE_MAX - 1):
            self.assertIsNone(self.aop(B, "sdr", "new"))
        self.assertIn("at most", self.op("sdr", "copy", toArea=B))
        self.assertIn("at most", self.op("sdr", "copy", toArea=B, use=True))
        self.assertEqual(len(self.anames(B, "sdr")), hs.PROFILE_MAX)


class FollowTests(Base):
    # P-AREA-08
    def test_the_values_in_use_follow_the_area_the_stream_goes_to(self):
        tsum = md5(self.tpath)
        self.stream(B)
        self.assertTrue(hs.area_follow(self.box))
        self.assertEqual((self.box.profiles.area, md5(self.tpath)), (B, tsum))   # same values in both: the file is the same
        self.assertFalse(hs.area_follow(self.box))               # nothing to do the second time
        self.box.put({"types": {"sdr": {"rich": 60}}})           # the owner tunes the wall
        self.assertEqual(self.state("sdr")["changed"], ["rich"])
        self.stream(A)
        self.assertTrue(hs.area_follow(self.box))
        self.assertEqual((self.live("sdr")["rich"], self.state("sdr")["changed"]), (100, []))
        self.assertEqual((self.avalues(B, "sdr")["rich"], self.astate(B, "sdr")["changed"]), (60, ["rich"]))
        self.stream(B)
        hs.area_follow(self.box)
        self.assertEqual((self.live("sdr")["rich"], self.box.profiles.areas()["inUse"]), (60, B))
        self.assertEqual((self.side()["area"], sorted(self.side())), (B, ["area", "others"]))
        self.assertNotIn("work", self.file()["types"]["sdr"])    # the area in use: its values are the live ones
        self.assertEqual(self.side()["others"][A]["sdr"]["work"]["rich"], 100)

    # P-AREA-09
    def test_the_formula_changes_with_the_area(self):
        v0 = self.box.types.version
        self.aop(B, "sdr", "reset", neutral=True)
        self.assertEqual(self.box.types.version, v0)             # the other area: the formula in use is not rebuilt
        self.stream(B)
        hs.area_follow(self.box)
        self.assertGreater(self.box.types.version, v0)
        self.assertEqual(self.box.types.block("sdr")["white"], 100)

    # G-AREA-nostream
    def test_no_stream_or_no_area_name_keeps_the_area_in_use(self):
        self.stream(None)
        self.assertFalse(hs.area_follow(self.box))
        for bad in ("", None, 5, "x" * 65, " Philips"):
            self.stream(bad)
            self.assertFalse(hs.area_follow(self.box), bad)
        with open(self.frame, "w") as f:
            f.write("{not json")
        self.assertFalse(hs.area_follow(self.box))
        self.stream(B)
        os.utime(self.frame, (time.time() - 60, time.time() - 60))   # an old file: the stream ended
        self.assertFalse(hs.area_follow(self.box))
        self.assertEqual(self.box.profiles.area, A)

    # P-AREA-10, G-AREA-max
    def test_an_area_seen_for_the_first_time_starts_as_a_copy_of_the_one_in_use(self):
        self.box.put({"types": {"sdr": {"rich": 150}}})
        self.op("sdr", "new", name="Film")
        self.stream("Gaming")
        self.assertTrue(hs.area_follow(self.box))
        self.assertEqual((self.box.profiles.areas()["list"], self.names("sdr"), self.live("sdr")["rich"]),
                         ([A, B, "Gaming"], ["1", "Film"], 150))
        self.op("sdr", "delete", name="1")
        self.assertEqual(self.anames(A, "sdr"), ["1", "Film"])   # a copy, not the same list
        for i in range(hs.AREA_MAX):
            self.stream("more %d" % i)
            hs.area_follow(self.box)
        self.assertEqual(len(self.box.profiles.areas()["list"]), hs.AREA_MAX)
        self.assertEqual(self.box.profiles.area, "more %d" % (hs.AREA_MAX - 4))   # past the limit: the area in use stays

    # P-AREA-12
    def test_the_loop_keeps_looking_after_a_look_that_failed(self):
        looks = []

        def look(box):
            looks.append(box)
            if len(looks) == 1:
                raise ValueError("first look fails")

        def sleep(s):
            if len(looks) == 2:
                raise SystemExit
        with patch.object(hs, "area_follow", look), patch.object(hs.time, "sleep", sleep), \
                patch.object(hs.sys, "stderr", open(os.devnull, "w")):
            self.assertRaises(SystemExit, hs.area_loop, self.box, 0)
        self.assertEqual(looks, [self.box, self.box])

    # P-AREA-11
    def test_the_answer_for_the_page_carries_the_areas(self):
        self.stream(A)
        st = self.box.status([])
        self.assertEqual(st["profiles"], st["areas"]["profiles"][A])   # the page of before reads the area in use
        self.assertEqual((st["areas"]["inUse"], st["areas"]["list"]), (A, [A, B]))
        self.assertEqual(st["areas"]["values"][B]["sdr"]["white"], 60)

    # C-AREA-01
    def test_switching_areas_in_the_middle_of_changes_loses_nothing(self):
        stop, errs = threading.Event(), []

        def flip():
            while not stop.is_set():
                for area in (B, A):
                    self.stream(area)
                    hs.area_follow(self.box)
        th = threading.Thread(target=flip)
        th.start()
        try:
            for i in range(60):
                for err in (self.aop(A, "sdr", "new"), self.aop(B, "hdr10", "new"), self.aop(A, "sdr", "copy", toArea=B),
                            self.aop(A, "sdr", "delete", name=self.anames(A, "sdr")[0]),
                            self.aop(B, "hdr10", "delete", name=self.anames(B, "hdr10")[0]),
                            self.aop(B, "sdr", "delete", name=self.anames(B, "sdr")[0])):
                    if err and "at most" not in err and "in use" not in err and "no such" not in err:
                        errs.append(err)
        finally:
            stop.set()
            th.join()
        self.assertEqual(errs, [])
        for area in (A, B):
            for t in hs.TYPE_NAMES:
                one = self.box.profiles.all[area][t]
                self.assertIn(one["active"], [r["name"] for r in one["list"]])
        self.assertEqual(self.start().profiles.all, self.box.profiles.all)


class FakeBox:
    """The Sync Box's local API, as far as the area switch uses it."""
    def __init__(self, groups=None, current="id-a", fail=()):
        self.groups, self.current, self.fail, self.calls = dict(groups or GROUPS), current, set(fail), []

    def call(self, method, path, body=None):
        self.calls.append((method, path, body))
        if (method, path) in self.fail:
            return None, "HTTP Error 400: Bad Request"
        if method == "GET":
            return {"groupId": self.current, "groups": self.groups}, ""
        self.current = (body or {}).get("hueTarget") or (body or {}).get("groupId")
        return {}, ""


class SwitchTests(Base):
    def box_api(self, **kw):
        fake = FakeBox(**kw)
        sb = hs.SyncBox(url="https://%s/api/v1" % SB_IP, token_file=os.path.join(self.dir.name, "none"))
        sb.call = fake.call
        p = patch.object(hs, "SYNCBOX", sb)
        p.start()
        self.addCleanup(p.stop)
        return fake

    # P-SW-01
    def test_the_sync_box_is_told_the_area_by_its_own_id(self):
        fake = self.box_api()
        self.stream(A)
        self.assertIsNone(self.box.put({"area": B}))
        self.assertEqual(fake.calls, [("GET", "/hue", None), ("PUT", "/execution", {"hueTarget": "id-b"})])
        self.assertEqual(self.box.profiles.area, A)              # the profiles move when the stream does, not before

    # P-SW-02
    def test_an_older_sync_box_takes_the_area_the_other_way(self):
        fake = self.box_api(fail=[("PUT", "/execution")])
        self.stream(A)
        self.assertIsNone(self.box.put({"area": B}))
        self.assertEqual(fake.calls[-1], ("PUT", "/hue", {"groupId": "id-b"}))
        fake = self.box_api(fail=[("PUT", "/execution"), ("PUT", "/hue")])
        self.assertIn("refused the area (HTTP Error 400", self.box.put({"area": B}))

    # G-SW-same, G-SW-nostream, G-SW-name, G-SW-other
    def test_nothing_is_sent_when_there_is_nothing_to_change_or_nobody_to_tell(self):
        fake = self.box_api()
        self.stream(A)
        self.assertIsNone(self.box.put({"area": A}))             # already there
        self.stream(None)
        self.assertIn("nobody is streaming", self.box.put({"area": B}))
        self.stream(A)
        for bad in ("", 5, None, "x" * 65):
            self.assertIn("the name of an entertainment area", self.box.put({"area": bad}))
        self.stream(A, ip="192.168.1.99")
        self.assertIn("cannot be told", self.box.put({"area": B}))
        self.assertEqual(fake.calls, [])

    # G-SW-box-area, G-SW-box-silent, G-SW-box-there
    def test_the_sync_boxs_own_refusals_are_said(self):
        self.stream(A)
        fake = self.box_api()
        self.assertIn("no area with that name", self.box.put({"area": "Gaming"}))
        self.assertEqual(len(fake.calls), 1)
        fake = self.box_api(fail=[("GET", "/hue")])
        self.assertIn("did not answer (HTTP Error 400", self.box.put({"area": B}))
        fake = self.box_api(current="id-b")                      # the box is already on it (our file is a moment behind)
        self.assertIsNone(self.box.put({"area": B}))
        self.assertEqual(fake.calls, [("GET", "/hue", None)])
        fake = self.box_api(groups={"id-a": "rubbish"})
        self.assertIn("no area with that name", self.box.put({"area": B}))

    # P-SW-03
    def test_a_refused_switch_stops_the_rest_of_the_request(self):
        self.box_api()
        self.stream(None)
        self.assertIn("nobody", self.box.put({"area": B, "profile": {"type": "sdr", "op": "new", "name": "X"}}))
        self.assertEqual(self.names("sdr"), ["1"])

    # P-SW-04
    def test_the_real_call_to_the_box(self):
        seen = []

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _do(self):
                n = int(self.headers.get("Content-Length") or 0)
                seen.append((self.command, self.path, self.headers.get("Authorization"), self.rfile.read(n).decode()))
                code = 500 if self.path.endswith("/bad") else 200
                out = b"" if self.command == "PUT" else json.dumps({"groupId": "id-a", "groups": GROUPS}).encode()
                self.send_response(code)
                self.send_header("Content-Length", str(len(out)))
                self.end_headers()
                self.wfile.write(out)
            do_GET = do_PUT = _do
        srv = HTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.shutdown)
        tok = os.path.join(self.dir.name, "tok.json")
        sb = hs.SyncBox(url="http://127.0.0.1:%d/api/v1" % srv.server_address[1], token_file=tok)
        self.assertEqual(sb.set_area(B), "the Sync Box did not answer (no Sync Box token on the Pi)")
        with open(tok, "w") as f:
            json.dump({"accessToken": "T0K"}, f)
        self.assertEqual(sb.set_area(B), "")
        self.assertEqual(seen, [("GET", "/api/v1/hue", "Bearer T0K", ""),
                                ("PUT", "/api/v1/execution", "Bearer T0K", '{"hueTarget": "id-b"}')])
        self.assertIn("HTTP Error 500", sb.call("GET", "/bad")[1])
        self.assertEqual(len(seen), 3)

    # P-SW-08
    def test_a_yes_that_is_no_json_is_still_a_yes(self):
        seen, bodies = [], {"GET": json.dumps({"groupId": "id-a", "groups": GROUPS}).encode(), "PUT": b"OK", "POST": b"done"}

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _do(self):
                self.rfile.read(int(self.headers.get("Content-Length") or 0))
                seen.append((self.command, self.path))
                out = bodies[self.command] if "state" not in self.path else json.dumps(
                    {"hue": {"bridges": [{"host": "h", "streaming": True, "areaId": "id-a", "areas": [{"id": "id-b", "name": B}]}]}}).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(out)))
                self.end_headers()
                self.wfile.write(out)
            do_GET = do_PUT = do_POST = _do
        srv = HTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.shutdown)
        tok = os.path.join(self.dir.name, "tok.json")
        with open(tok, "w") as f:
            json.dump({"accessToken": "T0K"}, f)
        base = "http://127.0.0.1:%d" % srv.server_address[1]
        sb = hs.SyncBox(url=base + "/api/v1", token_file=tok)
        self.assertEqual(sb.set_area(B), "")
        self.assertEqual(seen, [("GET", "/api/v1/hue"), ("PUT", "/api/v1/execution")])   # no second way tried
        bodies["PUT"] = b"[1]"
        self.assertEqual(sb.call("PUT", "/execution", {})[0], {})
        self.assertEqual(hs.tv_set_area(B, base), "")
        with patch.object(hs.SyncBox, "token", lambda self: "T"), patch.object(hs.urllib.request, "urlopen") as op:
            op.return_value.read.return_value = json.dumps({"device": {}, "hue": {"groups": {"g1": {"name": A, "numLights": "<b>5"},
                                                                                       "g2": {"name": B, "numLights": 2}, "g3": 7}}}).encode()
            self.assertEqual(hs.SyncBox(url="http://x").read_once()["areas"], [{"name": A, "lights": None}, {"name": B, "lights": 2}])

    # P-SW-05
    def test_the_tv_app_is_told_with_its_own_action(self):
        sent, answer = [], [{"error": None}]
        state = {"hue": {"bridges": [{"host": "192.168.1.120", "streaming": False, "areas": [{"id": "p1", "name": A}]},
                                     {"host": "192.168.1.172", "streaming": True, "areaId": "id-a",
                                      "areas": [{"id": "id-a", "name": A}, {"id": "id-b", "name": B}]}]}}

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                self._out(state)

            def do_POST(self):
                n = int(self.headers.get("Content-Length") or 0)
                sent.append((self.path, self.headers.get("X-Ambient"), self.rfile.read(n).decode()))
                self._out(answer[0])

            def _out(self, obj):
                out = json.dumps(obj).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(out)))
                self.end_headers()
                self.wfile.write(out)
        srv = HTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.shutdown)
        base = "http://127.0.0.1:%d" % srv.server_address[1]
        self.assertEqual(hs.tv_set_area(B, base), "")
        self.assertEqual(sent, [("/api/do", "1", "action=hue-area&host=192.168.1.172&id=id-b")])
        self.assertEqual(hs.tv_set_area(A, base), "")            # already there: nothing sent
        self.assertEqual(len(sent), 1)
        self.assertIn("no area with that name", hs.tv_set_area("Gaming", base))
        answer[0] = {"error": "bridge busy"}
        self.assertEqual(hs.tv_set_area(B, base), "bridge busy")
        answer[0] = ["not an object"]
        self.assertEqual(hs.tv_set_area(B, base), "")
        state["hue"]["bridges"][1]["streaming"] = False
        self.assertIn("not streaming to a bridge", hs.tv_set_area(B, base))
        state.clear()
        self.assertEqual(hs.tv_set_area(B, base), "the TV app is not streaming to a bridge now")
        self.assertEqual(len(sent), 3)
        with patch.object(hs, "TV_APP_URL", "http://127.0.0.1:9"):   # nothing listens there
            self.assertIn("did not answer", hs.tv_set_area(B))

    # P-SW-06
    def test_the_tv_app_as_sender_goes_the_tv_way(self):
        fake = self.box_api()
        self.stream(A, ip=hs.TV_IP)
        with patch.object(hs, "tv_set_area", lambda name: "busy" if name == "Gaming" else "") as _:
            self.assertIsNone(self.box.put({"area": B}))
            self.assertEqual(self.box.put({"area": "Gaming"}), "area: busy")
        self.assertEqual(fake.calls, [])

    # P-SW-07
    def test_the_page_is_told_whether_the_area_can_be_switched(self):
        self.stream(A)
        self.assertEqual(hs.area_switch_state(self.measure.sender(), [A, B], [{"name": B, "lights": 2}, "x", {"name": "Gone", "lights": 9}]),
                         {"can": True, "why": "", "sender": "syncbox", "area": A,
                          "areas": [{"name": A, "lights": None}, {"name": B, "lights": 2}]})
        self.stream(B, ip=hs.TV_IP)
        self.assertEqual(hs.area_switch_state(self.measure.sender(), [A, B])["sender"], "tv")
        self.stream(A, ip="192.168.1.99")
        self.assertEqual(hs.area_switch_state(self.measure.sender(), [A])["why"], "this sender cannot be told to change its area")
        self.stream(None)
        self.assertEqual(hs.area_switch_state(self.measure.sender(), [A]),
                         {"can": False, "why": "nobody is streaming now", "sender": None, "area": None,
                          "areas": [{"name": A, "lights": None}]})


class PageTests(unittest.TestCase):
    # U-AREA-01
    def test_a_copy_always_goes_into_the_area_and_type_open_now_as_a_new_profile_in_use(self):
        self.assertIn("Object.assign({op:'copy',name:n,toType:sel,toArea:u.area,use:true,as:nm},{type:t,area:a})", PAGE)
        self.assertIn("nm=($('cpName').value||'').trim()||cut(NAMES[t]+' '+n);", PAGE)   # an emptied field: the name first offered
        self.assertIn("u={sel:sel,area:P.areas.inUse,prev:q.active,", PAGE)
        self.assertIn("filter(r=>!(a===here&&t===sel&&r.name===q.active))", PAGE)   # the open profile is never a source
        self.assertIn("ft=cf.t||sel", PAGE)                      # the signal filter starts at the type open now
        self.assertIn("cf={a:'',t:null,pick:null}", PAGE)        # and the area filter at All
        self.assertIn('maxlength="%d"' % hs.PROFILE_NAME_MAX, PAGE)
        self.assertIn("n.length>%d?n.slice(0,%d)" % (hs.PROFILE_NAME_MAX, hs.PROFILE_NAME_MAX), PAGE)
        self.assertIn("full=q.list.length>=%d" % hs.PROFILE_MAX, PAGE)
        for gone in ("tyReset", "data-copy=", "Copy the values from",   # the parts this section replaced
                     "Copy to another type", "pcopy", "pfCopy"):        # owner 2026-12-19 "احذفه": no copy outward in the profile menu
            self.assertNotIn(gone, PAGE)
        self.assertEqual(PAGE.count("op:'copy'"), 1)             # the one copy the page asks for is the copy into here

    # U-AREA-02
    def test_what_would_drop_unsaved_changes_asks_first_and_undo_brings_them_back(self):
        self.assertIn("if(ch&&!confirm('Profile '+q.active+' has '+plural(ch)+' not saved. Copy and use the new profile now?", PAGE)
        self.assertIn("vals:ch?Object.assign({},T[sel],{on:undefined}):null", PAGE)   # never the type's own switch
        self.assertIn("api(Object.assign({profile:[{type:u.sel,op:'use',name:u.prev},{type:u.sel,op:'delete',name:u.name}]},u.vals?{types:{[u.sel]:u.vals}}:{}))", PAGE)
        self.assertIn("if(!confirm('Set every setting of '+NAMES[sel]+' · '+P.areas.inUse+' to “no change”?", PAGE)
        self.assertIn("pf({op:'reset',neutral:true}", PAGE)
        self.assertIn("if(!ch||!confirm('Drop the '+plural(ch)+' and go back to profile '", PAGE)
        self.assertIn("$('rsBack').disabled=!ch;", PAGE)
        self.assertIn("'✖ Nothing to drop: profile '", PAGE)       # a closed button says why
        # the service does the profile before the values of one request, as the undo needs
        box = hs.Box()
        box.profiles.load()
        box.put({"types": {"sdr": {"rich": 150}}})
        box.put({"profile": {"type": "sdr", "op": "new", "name": "N"}})
        undo = [{"type": "sdr", "op": "use", "name": "1"}, {"type": "sdr", "op": "delete", "name": "N"}]
        self.assertIsNone(box.put({"profile": undo, "types": {"sdr": {"rich": 77}}}))   # one request: never half an undo
        st = box.profiles.state()["sdr"]
        self.assertEqual((box.types.values["sdr"]["rich"], st["changed"], [r["name"] for r in st["list"]]), (77, ["rich"], ["1"]))
        self.assertIn("no such profile", box.put({"profile": undo, "types": {"sdr": {"rich": 5}}}))   # a refusal ends the request:
        self.assertEqual(box.types.values["sdr"]["rich"], 100)   # what came before it is done (profile 1 as saved), the values after it are not
        for bad in ([], [undo[0]] * 5):
            self.assertIn("profile.type", box.put({"profile": bad}))

    # U-AREA-05, G-AREA-for
    def test_what_the_page_sends_is_meant_for_the_area_it_showed(self):
        self.assertIn("if(body&&!body.area&&P&&P.areas)body=Object.assign({forArea:P.areas.inUse},body);", PAGE)
        self.assertIn("setTimeout(()=>ac.abort(),30000)", PAGE)   # a call that hangs ends, the page goes on
        self.assertIn("typeof a.lights!=='number'?'Lights not known'", PAGE)
        box = hs.Box()
        box.profiles.load()
        self.assertIsNone(box.put({"forArea": A, "types": {"sdr": {"rich": 150}}}))
        box.profiles.set_area(B)                                 # the stream moved while a question was open on the page
        for body in ({"types": {"sdr": {"rich": 60}}}, {"profile": {"type": "sdr", "op": "new"}}, {"briSync": True}):
            self.assertEqual(box.put(dict(body, forArea=A)), "the area in use is Esp32 strips now: nothing was changed, look again")
        ar = box.profiles.areas()
        self.assertEqual((ar["values"][B]["sdr"]["rich"], ar["values"][A]["sdr"]["rich"], len(ar["profiles"][B]["sdr"]["list"])), (100, 150, 1))
        self.assertFalse(box.params.get("briSync"))
        self.assertIsNone(box.put({"forArea": B, "types": {"sdr": {"rich": 60}}}))

    # U-AREA-03
    def test_names_typed_by_the_owner_or_sent_by_a_bridge_are_shown_as_text(self):
        for part in ('data-cpa="${esc(a)}"', 'data-cpn="${esc(r.name)}"', 'profile ${esc(r.name)}', '🗺️ ${esc(g[0])}', 'data-cfa="${esc(a)}"',
                     "${a?esc(a):'All'}", 'data-as="${esc(a.name)}"', '<b>${esc(a.name)}</b>', "“'+esc(one.active)+'”", "“${esc(cpUndo.name)}”",
                     "${esc(cpUndo.from)}", "<b>${NAMES[t]} · ${esc(a)} · ${esc(n)}</b>", "<b>${NAMES[sel]} · ${esc(here)}</b>",
                     'value="${esc(cut(NAMES[t]+\' \'+n))}"', "Profile “${esc(q.active)}” stays"):
            self.assertIn(part, PAGE, part)

    # U-AREA-04
    def test_the_area_sheet_warns_and_is_closed_with_its_reason_when_the_sender_cannot_be_told(self):
        self.assertIn("⚠️ The light cuts for a few seconds while it changes. The other area goes dark.", PAGE)
        self.assertIn("g.disabled=!S.can||!diff;g.textContent=!S.can?'✖ Cannot change: '+S.why:diff?'Switch to '+asPick:'Already in use'", PAGE)
        self.assertIn("$('snAreaTap').textContent=S.can?'Tap to change':'✖ Cannot change: '+S.why;", PAGE)
        self.assertIn("if(!S.can||!to||to===(S.area||P.areas.inUse))return;", PAGE)
        self.assertIn("api({area:to})", PAGE)
        self.assertIn("if(sn.streaming&&sn.area===w.to&&A.inUse===w.to)", PAGE)   # "now sending" only once the stream is there
        self.assertIn("'✖ The sender was told, but no stream has arrived in '", PAGE)
        self.assertIn("$('pfT').textContent='Profiles for '+NAMES[sel]+(P.areas?' · '+P.areas.inUse:'');", PAGE)
        # the page's undo list is of the area it was made in: emptied when the area in use changes
        self.assertIn("if(j.areas&&areaWas!==j.areas.inUse){if(areaWas!==null){hist=[];cpUndo=null;", PAGE)
        self.assertIn('id="asBox" role="dialog" aria-modal="true"', PAGE)


if __name__ == "__main__":
    unittest.main()
