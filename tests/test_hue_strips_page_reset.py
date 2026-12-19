"""The page's "back to default" button: one per step row, and the page's defaults are tv_colour's own."""
import re
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "local" / "hue-strips"))
import tv_colour  # noqa: E402

PAGE = (ROOT / "local" / "hue-strips" / "page.html").read_text(encoding="utf-8")


class PageReset(unittest.TestCase):
    def test_every_step_row_has_the_button(self):
        self.assertIn('data-reset="${k}" hidden', PAGE)          # made by stepRow, hidden until the row is changed
        self.assertIn("$('r-'+k).hidden=p[k]===S[5]&&!p['l_'+k]", PAGE)
        self.assertIn("else if(d.reset)", PAGE)

    def test_testing_section_starts_closed(self):
        body = PAGE[PAGE.index('id="bodyT"'):]
        self.assertTrue(body.startswith('id="bodyT" hidden'))
        inside = body[:body.index("</section>")]
        for part in ('id="meas"', 'id="numsOn"', 'id="nums"', 'id="numsCopy"', 'id="rec"'):
            self.assertIn(part, inside)
        self.assertNotIn('id="appRaw"', inside)

    def test_whole_picture_defaults_are_the_servers(self):
        whole = re.search(r"const WHOLE=\{(.*?)\};", PAGE, re.S).group(1)
        found = re.findall(r"(\w+):\[[^\]]*?,\d+,(\d+),(\d+),(\d+),", whole)
        dim = re.search(r"const DIM=\{(.*?)\};", PAGE, re.S).group(1)
        found += re.findall(r"(\w+):\[[^\]]*?,\d+,(\d+),(\d+),(\d+),", dim)
        self.assertEqual(sorted(k for k, *_ in found), ["apl", "bri", "dark", "lift", "rich", "warm", "white"])
        for key, lo, hi, default in found:
            self.assertEqual((int(lo), int(hi), int(default)), tuple(tv_colour.TYPE_KEYS[key]), key)

    def test_lift_row_is_dead_while_the_tv_level_sets_it(self):
        # 2026-12-19: the rule itself lives in the page's marks(), checked against the service in test_hue_strips_marks
        self.assertIn("lift:p.apl&&!p.order&&!stale?{dead:true,why:'✖ Off while Follow the TV picture is on'}", PAGE)
        self.assertIn("const liftDead=M.lift.dead,", PAGE)
        self.assertIn("lr.querySelectorAll('button').forEach(b=>b.disabled=liftDead)", PAGE)
        self.assertIn("Off while Follow the TV picture is on", PAGE)
        self.assertIn(".classList.toggle('typeoff',M.type.dead)", PAGE)

    def test_lift_steps_pass_through_61_and_100(self):
        step = int(re.search(r"lift:\['Lift dim colours','[^']*',(\d+),30,100,100", PAGE).group(1))
        self.assertEqual((100 - 61) % step, 0)   # the owner's HDR xbox value stays reachable from the default

    def test_colour_and_light_defaults_are_the_servers(self):
        self.assertIn("STEP[c[0]]=[c[1],'',10,0,300,100,pc]", PAGE)
        self.assertIn("STEP['b_'+l[0]]=[l[1],'',10,0,200,100,pc]", PAGE)
        self.assertEqual(tv_colour.TYPE_KEYS["red"], (0, 300, 100))
        self.assertEqual(tv_colour.TYPE_KEYS["b_ls"], (0, 200, 100))
        self.assertEqual(tv_colour.TYPE_KEYS["l_red"][2], 0)


if __name__ == "__main__":
    unittest.main()
