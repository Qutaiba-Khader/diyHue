"""The switch "TV app: colours as it sends them" (appAsSent, local patch 2026-12-19): the TV app's own stream is not
given the TV colour settings a second time; the Sync Box's stream keeps them; off = as before.

Run with: PYTHONPATH=BridgeEmulator:tests python -m unittest test_hue_strips_app_as_sent
"""
import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from test_hue_strips_tv_spec import hs  # noqa: E402

PAGE = Path(__file__).resolve().parents[1] / "local" / "hue-strips" / "page.html"


class AppAsSentTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.frame = os.path.join(self.dir.name, "frame.json")
        self.m = hs.Measure(os.path.join(self.dir.name, "flag"), self.frame, os.path.join(self.dir.name, "fwd.json"))
        self.patches = [patch.object(hs, "MEASURE", self.m), patch.object(hs, "_APP_SENDS", [-1e9, False])]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in self.patches:
            p.stop()
        self.dir.cleanup()

    def sender(self, ip):
        with open(self.frame, "w") as f:
            json.dump({"t": time.time(), "ip": ip, "owner": "x", "frames": 1, "channels": []}, f)

    def test_the_param_is_off_by_default_and_takes_only_true_or_false(self):
        self.assertIs(hs.default_params()["appAsSent"], False)
        new, err = hs.merge_params(hs.default_params(), {"appAsSent": True})
        self.assertIsNone(err)
        self.assertIs(new["appAsSent"], True)
        new, err = hs.merge_params(new, {"briSync": True})
        self.assertIs(new["appAsSent"], True)   # another change keeps it
        for bad in (1, "on", None):
            self.assertIn("appAsSent", hs.merge_params(hs.default_params(), {"appAsSent": bad})[1])

    def test_who_sends_is_read_from_the_last_frame(self):
        self.assertFalse(hs.app_sends(0.0))                 # no frame file: nobody
        self.sender(hs.TV_IP)
        self.assertFalse(hs.app_sends(0.2))                 # looked at twice a second only
        self.assertTrue(hs.app_sends(0.6))
        self.sender("192.168.1.121")
        self.assertFalse(hs.app_sends(1.2))                 # the Sync Box
        self.sender(hs.TV_IP)
        os.utime(self.frame, (time.time() - 60, time.time() - 60))
        self.assertFalse(hs.app_sends(1.8))                 # a stream that stopped a minute ago

    def spec_now(self, on, ip):
        self.sender(ip)
        box = hs.Box.__new__(hs.Box)
        box.params = dict(hs.default_params(), appAsSent=on)
        box.types = hs.BOX.types
        hs._APP_SENDS[0] = -1e9
        with patch.object(hs, "BOX", box), patch.object(hs, "tv_spec", lambda now=None: dict(hs.NEUTRAL_SPEC)), \
                patch.object(hs, "tv_type_gate", lambda now=None: "sdr"):
            return hs.tv_spec_now(100.0)

    def test_on_the_tv_apps_stream_goes_out_as_sent_and_the_sync_boxs_keeps_the_settings(self):
        self.assertIsNone(self.spec_now(True, hs.TV_IP))
        self.assertIsNotNone(self.spec_now(True, "192.168.1.121"))

    def test_off_every_sender_gets_the_settings_as_before(self):
        self.assertIsNotNone(self.spec_now(False, hs.TV_IP))
        self.assertIsNotNone(self.spec_now(False, "192.168.1.121"))

    def test_the_page_has_the_switch(self):
        page = PAGE.read_text()
        self.assertIn('id="appRaw"', page)
        self.assertIn("put({appAsSent:!P.params.appAsSent})", page)
        self.assertIn("$('appRaw').setAttribute('aria-pressed',!!p.appAsSent)", page)


if __name__ == "__main__":
    unittest.main()
