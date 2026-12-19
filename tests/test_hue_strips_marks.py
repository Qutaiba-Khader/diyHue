"""hue-strips (local/hue-strips): the settings that cancel or depend on each other, and the page's marks for them
(owner 2026-12-19: "a control another one cancels is marked, never left loose").

Service side (G-DEP-*): for each pair, only that one condition changes and the lights' outcome changes.
Page side (C-DEP-*, U-DEP-*): the page's own function marks() is run with Node over every mix and must grey a control
exactly when the service ignores it. The page's code is read from page.html, the service's from hue_strips.py: one
cannot drift from the other.

Run with: python -m unittest discover -s tests -p 'test_hue_strips_marks.py'
"""
import itertools
import json
import os
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from test_hue_strips_tv_spec import hs, spec

PAGE = (Path(__file__).resolve().parents[1] / "local" / "hue-strips" / "page.html").read_text(encoding="utf-8")
SYNC_BOX_IP = "192.168.1.121"
DIM = [[40.0, 30.0, 20.0], [90.0, 60.0, 30.0], [15.0, 10.0, 8.0], [120.0, 100.0, 80.0],   # the backlight's eight points:
       [60.0, 60.0, 60.0], [25.0, 40.0, 70.0], [200.0, 180.0, 150.0], [10.0, 8.0, 6.0]]   # a dark picture, uneven
NODE = r"""
const src=require('fs').readFileSync(0,'utf8').split('\n===\n');
const marks=eval('('+src[0].replace(/^function marks/,'function')+')');
process.stdout.write(JSON.stringify(JSON.parse(src[1]).map(([p,j,ty])=>marks(p,j,ty))));
"""


class Clock:
    """The service's clock, set by the test: everything else of `time` is the real one."""
    def __init__(self):
        self.t = 100.0

    def monotonic(self):
        return self.t

    def __getattr__(self, name):
        return getattr(time, name)


def page_marks(cases):
    """The page's marks() for each (type values, the /box answer, the type shown): the very code of page.html."""
    body = PAGE[PAGE.index("/*MARKS*/") + 9:PAGE.index("/*MARKS-END*/")].strip()
    r = subprocess.run(["node", "-e", NODE], input=body + "\n===\n" + json.dumps(cases), capture_output=True, text=True, timeout=60)
    if r.returncode:
        raise AssertionError("the page's marks() does not run: " + r.stderr[-400:])
    return json.loads(r.stdout)


class Base(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.frame = os.path.join(self.dir.name, "frame.json")
        self.box = hs.Box()
        self.follow = hs.LiftFollow()
        self.measure = hs.Measure(os.path.join(self.dir.name, "flag"), self.frame, os.path.join(self.dir.name, "fwd.json"))
        hs.TV_SPEC.update(spec=None, version=None, at=None, key=None, taken=0)
        self.clock = Clock()
        for p in (patch.object(hs, "time", self.clock), patch.object(hs, "BOX", self.box), patch.object(hs, "LIFT_FOLLOW", self.follow),
                  patch.object(hs, "MEASURE", self.measure), patch.object(hs, "_APP_SENDS", [-1e9, False]),
                  patch.object(hs, "_SPEC_NOW", (None, None, None, None)), patch.object(hs, "BOARD_BRI", {"pct": None}),
                  patch.object(hs.SYNCBOX, "snapshot", lambda: {}), patch.object(hs.LiftFollow, "share", lambda self, path=None: None)):
            p.start()
            self.addCleanup(p.stop)

    def world(self, tv=True, sender="syncbox", as_sent=False, on=True, now=100.0, **values):
        """One state of the world: does the TV app answer, who streams, the switch "colours as it sends them", the
        SDR type's switch and values."""
        hs.TV_SPEC.update(spec=None, version=None, at=None, key=None, taken=0)
        if tv:
            hs.tv_spec_poll(lambda: spec(), now=now)
        if sender is None:
            if os.path.exists(self.frame):
                os.remove(self.frame)
        else:
            with open(self.frame, "w") as f:
                json.dump({"t": time.time(), "ip": hs.TV_IP if sender == "tv" else SYNC_BOX_IP, "owner": "x", "frames": 1,
                           "area": "Philips", "channels": []}, f)
        hs._APP_SENDS[0] = -1e9
        self.box.params = dict(hs.default_params(), appAsSent=as_sent, syncTypes=dict(hs.SYNC_TYPES_DEFAULT, sdr=on))
        self.box.types.put({"sdr": dict(hs.tv_colour.neutral_type(), **values)})
        self.clock.t = now + 0.1
        return now + 0.1

    def out(self, now):
        """What the strips are sent for the dark picture: None = as the box sent it."""
        self.clock.t = now
        got = self.box.apply(DIM, now)
        return None if got is None else [round(v, 2) for p in got for v in p]

    def answer(self, now):
        """The parts of GET /box the page's marks() reads, made by the service's own code."""
        return {"params": self.box.params, "tvtype": hs.tv_content_type(now), "tvgate": hs.tv_type_gate(now),
                "sender": self.measure.sender(), "apl": self.follow.status(now), "boardPct": hs.BOARD_BRI["pct"]}

    def settled(self, level=True, **values):
        """A stream of the dark picture for 12 s with these SDR values -> (what goes out at the end, the page's
        answer then). level: the TV's picture level can be read (False = it was read for the first 4 s, then no more)."""
        t = self.world(**values)
        self.follow.__init__()

        def fetch():
            if not level and i >= 80:
                raise OSError("no answer")
            return 255.0
        got = None
        for i in range(240):
            now = t + i * 0.05
            hs.TV_SPEC["at"] = now          # the TV app keeps answering
            got = self.out(now)
            self.follow.step(fetch, now)
        return got, self.answer(now)


def same(a, b):
    """The same light: no channel differs by half a step of 255 (a glide that has run for 8 s is within 0.1)."""
    return all(abs(x - y) < 0.5 for x, y in zip(a, b))


class TypeGateTests(Base):
    # G-DEP-typeoff
    def test_a_type_that_is_off_sends_the_colours_as_the_box_sent_them(self):
        self.assertIsNotNone(self.out(self.world(on=True, rich=200)))
        self.assertIsNone(self.out(self.world(on=False, rich=200)))

    # G-DEP-tvsilent
    def test_with_the_tv_app_silent_no_setting_is_used(self):
        self.assertIsNotNone(self.out(self.world(tv=True, rich=200)))
        self.assertIsNone(self.out(self.world(tv=False, rich=200)))

    # G-DEP-assent-switch
    def test_colours_as_it_sends_them_skips_the_settings_for_the_tv_apps_stream(self):
        self.assertIsNotNone(self.out(self.world(sender="tv", as_sent=False, rich=200)))
        self.assertIsNone(self.out(self.world(sender="tv", as_sent=True, rich=200)))

    # G-DEP-assent-sender
    def test_colours_as_it_sends_them_does_nothing_while_the_sync_box_sends(self):
        self.assertIsNone(self.out(self.world(sender="tv", as_sent=True, rich=200)))
        self.assertIsNotNone(self.out(self.world(sender="syncbox", as_sent=True, rich=200)))
        self.assertIsNotNone(self.out(self.world(sender=None, as_sent=True, rich=200)))

    # C-DEP-01
    def test_the_page_greys_a_types_values_exactly_when_the_service_does_not_use_them(self):
        """Every mix of: the type's switch, the TV app answering, "colours as it sends them", who streams. The page
        says "these values wait" (with a reason) exactly when the strips get the colours as sent."""
        cases, unused = [], []
        for on, tv, as_sent, sender in itertools.product((True, False), (True, False), (True, False), ("tv", "syncbox", None)):
            now = self.world(tv=tv, sender=sender, as_sent=as_sent, on=on, rich=200)
            unused.append(self.out(now) is None)
            cases.append((dict(self.box.types.values["sdr"], on=on), self.answer(now), "sdr"))
        marks = page_marks(cases)
        for (p, j, _), m, dead in zip(cases, marks, unused):
            self.assertIs(m["type"]["dead"], dead, (p["on"], j["tvtype"], j["params"]["appAsSent"], j["sender"]))
            self.assertEqual(bool(m["type"]["why"]), dead)        # a grey mark always says why, a live one says nothing
        self.assertEqual(sum(unused), 19)                         # of 24: 12 off + 6 TV app silent + 1 as sent by the app
        whys = {m["type"]["why"] for m in marks}
        self.assertEqual(len(whys), 4)                            # off / TV app silent / as sent by the app / live


class LiftTests(Base):
    # G-DEP-follow-lift
    def test_the_lift_number_is_ignored_while_the_tvs_level_sets_the_lift(self):
        self.assertNotEqual(self.settled(apl=0, lift=61)[0], self.settled(apl=0, lift=100)[0])   # follow off: it decides
        a, b = self.settled(apl=60, lift=61)[0], self.settled(apl=60, lift=100)[0]
        self.assertTrue(all(abs(x - y) < 0.5 for x, y in zip(a, b)), (a, b))                     # follow on: it does not

    # G-DEP-order-lift
    def test_with_the_curve_first_the_lift_number_counts_again(self):
        for order in (1, 2):
            a, b = self.settled(apl=60, order=order, lift=61)[0], self.settled(apl=60, order=order, lift=100)[0]
            self.assertTrue(any(abs(x - y) > 2 for x, y in zip(a, b)), (order, a, b))

    # G-DEP-stale-lift
    def test_when_the_tvs_level_cannot_be_read_the_fixed_lift_is_used(self):
        a, b = self.settled(level=False, apl=60, lift=61)[0], self.settled(level=False, apl=60, lift=100)[0]
        self.assertTrue(any(abs(x - y) > 2 for x, y in zip(a, b)), (a, b))
        self.assertTrue(same(a, self.settled(apl=0, lift=61)[0]))  # the fixed lift's own result
        c, d = self.settled(level=False, apl=60, lift=61)[0], self.settled(level=False, apl=120, lift=61)[0]
        self.assertTrue(same(c, d), (c, d))                       # and the follow number decides nothing then

    # G-DEP-apl-order
    def test_the_order_does_nothing_while_follow_is_off(self):
        outs = {str(self.settled(apl=0, order=o, lift=61)[0]) for o in (0, 1, 2)}
        self.assertEqual(len(outs), 1)
        outs = {str(self.settled(apl=60, order=o, lift=61)[0]) for o in (0, 1, 2)}
        self.assertEqual(len(outs), 3)                            # with follow on each order gives its own result

    # C-DEP-02
    def test_the_page_greys_the_lift_and_the_follow_rows_exactly_when_the_service_ignores_them(self):
        """Every mix of follow (off / on), order (0, 1, 2) and the TV's level (read / not read). "Ignored" is measured:
        two values of the setting, the same light."""
        cases, lift_ignored, follow_ignored = [], [], []
        for apl, order, level in itertools.product((0, 60), (0, 1, 2), (True, False)):
            a, j = self.settled(level=level, apl=apl, order=order, lift=61)
            b, _ = self.settled(level=level, apl=apl, order=order, lift=100)
            lift_ignored.append(same(a, b))
            c, _ = self.settled(level=level, apl=apl * 2, order=order, lift=61)
            follow_ignored.append(bool(apl) and same(a, c))
            cases.append((dict(self.box.types.values["sdr"], on=True, apl=apl, order=order, lift=61), j, "sdr"))
        for (p, j, _), m, li, fi in zip(cases, page_marks(cases), lift_ignored, follow_ignored):
            key = (p["apl"], p["order"], j["apl"]["ageS"])
            self.assertIs(m["lift"]["dead"], li, key)
            self.assertIs(m["follow"]["dead"], fi, key)
            self.assertEqual((bool(m["lift"]["why"]), bool(m["follow"]["why"])), (li, fi), key)
        self.assertEqual((sum(lift_ignored), sum(follow_ignored)), (1, 3))

    # U-DEP-03
    def test_the_follow_mark_is_only_for_the_type_playing_while_a_stream_runs(self):
        _, j = self.settled(level=False, apl=60, lift=61)
        p = dict(self.box.types.values["sdr"], on=True)
        live, other, idle = page_marks([(p, j, "sdr"), (p, j, "hdr10"), (p, dict(j, sender={"streaming": False}), "sdr")])
        self.assertTrue(live["follow"]["dead"] and not live["lift"]["dead"])
        for m in (other, idle):   # not playing / nothing streams: the level is not expected, the setting's own rule shows
            self.assertTrue(m["lift"]["dead"] and not m["follow"]["dead"])


class SmallPairsTests(Base):
    WHITE, SKIN = (250.0, 250.0, 250.0), (200.0, 150.0, 120.0)

    def run_colour(self, c, **values):
        prep = hs.tv_colour.prepare(dict(spec(), type=dict(hs.tv_colour.neutral_type(), **values)))
        return [round(v, 2) for v in hs.tv_colour.run(prep, *c)]

    # G-DEP-warm-kw
    def test_keep_white_does_nothing_at_6500_k(self):
        self.assertEqual(self.run_colour(self.WHITE, warm=6500, keepWhite=True), self.run_colour(self.WHITE, warm=6500, keepWhite=False))
        self.assertEqual(self.run_colour(self.SKIN, warm=6500, keepWhite=True), self.run_colour(self.SKIN, warm=6500, keepWhite=False))
        self.assertNotEqual(self.run_colour(self.WHITE, warm=4000, keepWhite=True), self.run_colour(self.WHITE, warm=4000, keepWhite=False))

    # G-DEP-boards-bri
    def test_follows_the_boards_does_nothing_until_a_board_is_read(self):
        self.box.params = dict(hs.default_params(), briSync=True)
        self.assertIsNone(hs.philips_bri_factor())                 # on, no board read: brightness untouched
        hs.BOARD_BRI["pct"] = 50
        self.assertAlmostEqual(hs.philips_bri_factor(), 1.0)
        self.box.params = dict(hs.default_params(), briSync=False)
        self.assertIsNone(hs.philips_bri_factor())                 # off: untouched whatever the boards say

    # C-DEP-03
    def test_the_page_greys_keep_white_and_follows_the_boards_exactly_then(self):
        cases, kw, bri = [], [], []
        for warm, bs, pct in itertools.product((3000, 6499, 6500, 6501, 8000), (True, False), (None, 0, 50)):
            kw.append(self.run_colour(self.WHITE, warm=warm, keepWhite=True) == self.run_colour(self.WHITE, warm=warm, keepWhite=False))
            self.box.params = dict(hs.default_params(), briSync=bs)
            hs.BOARD_BRI["pct"] = pct
            bri.append(bs and hs.philips_bri_factor() is None)
            cases.append((dict(hs.tv_colour.neutral_type(), on=True, warm=warm), {"params": self.box.params, "tvtype": "sdr",
                                                                               "tvgate": "sdr", "boardPct": pct}, "sdr"))
        for (p, j, _), m, k, b in zip(cases, page_marks(cases), kw, bri):
            self.assertIs(m["kw"]["dead"], k, p["warm"])
            self.assertIs(m["bri"]["dead"], b, (j["params"]["briSync"], j["boardPct"]))
            self.assertEqual((bool(m["kw"]["why"]), bool(m["bri"]["why"])), (k, b))
        self.assertEqual((sum(kw), sum(bri)), (6, 5))

    # G-DEP-measure
    def test_the_philips_numbers_exist_only_while_measuring_is_on(self):
        self.assertIsNone(self.measure.philips())
        self.assertIsNone(self.measure.set(True))
        self.assertIsNotNone(self.measure.philips())
        self.assertIsNone(self.measure.set(False))
        self.assertIsNone(self.measure.philips())


class PageWiringTests(unittest.TestCase):
    # U-DEP-01
    def test_every_grey_mark_on_the_page_comes_from_marks_and_carries_its_reason(self):
        for use in ("const M=marks(p,P||{},sel);",
                    "$('tyState').textContent=M.type.dead?M.type.why:",
                    "const liftDead=M.lift.dead,", "lr.querySelectorAll('button').forEach(b=>b.disabled=liftDead);",
                    "textContent=liftDead?M.lift.why:DIM.lift[1];",
                    "textContent=M.follow.dead?M.follow.why:DIM.apl[1];",
                    "kr.classList.toggle('deadrow',M.kw.dead);$('kw').disabled=M.kw.dead;",
                    "textContent=M.kw.dead?M.kw.why:",
                    ".classList.toggle('typeoff',M.type.dead));",
                    "MB=marks(T&&sel?T[sel]:{},j,sel).bri;", "MB.dead?MB.why:"):
            self.assertIn(use, PAGE, use)
        body = PAGE[PAGE.index("/*MARKS*/"):PAGE.index("/*MARKS-END*/")]
        import re
        whys = re.findall(r"why:'([^']+)'", body)
        self.assertEqual(len(whys), 7)
        self.assertTrue(all(w.startswith(("✖ ", "Off: ")) for w in whys), whys)   # owner: a dead option is marked ✖

    # U-DEP-02
    def test_the_switches_that_need_something_else_say_so_on_the_page(self):
        # Keep the PC app connected: closed with the reason while diyHue does not answer
        self.assertIn("$('ka').disabled=ka==null;", PAGE)
        self.assertIn("ka==null?'diyHue not answering'", PAGE)
        # Show the numbers: the Philips part says that measuring is off; Copy shows only with the numbers
        self.assertIn("else L.push('Philips lights  measuring is off');", PAGE)
        self.assertIn("$('numsCopy').hidden=!showNums;", PAGE)
        # colours as it sends them: the tile says whose colours go out, and the switch's own text names the Sync Box
        self.assertIn("if(p.appAsSent&&j.sender&&j.sender.kind==='tv'){$('snCol').textContent='Off · as the TV app sent'", PAGE)
        self.assertIn("The Sync Box keeps them.", PAGE)
        # Dolby Vision: no values of its own (it plays with HDR10's), shown as not on this TV
        self.assertIn("✖", PAGE[PAGE.index('id="tys"'):PAGE.index('id="tys"') + 1500])


if __name__ == "__main__":
    unittest.main()
