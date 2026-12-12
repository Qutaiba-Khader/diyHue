"""Requests to a real Hue bridge: HTTPS first, plain HTTP for bridges without it.

Run with: PYTHONPATH=BridgeEmulator:tests python -m unittest test_hue_bridge_request
"""
import json
from pathlib import Path
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import requests

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "BridgeEmulator"))

if not isinstance(sys.modules.get("configManager"), SimpleNamespace):
    sys.modules["configManager"] = SimpleNamespace(bridgeConfig=SimpleNamespace(
        yaml_config={}, mark_dirty=Mock(), save_config=Mock()))

import logManager  # noqa: E402
logManager.logger.configure_logger("CRITICAL")
from lights.protocols import hue  # noqa: E402

IP = "192.0.2.20"
USER = "u" * 40
LIGHTS = {"4": {"name": "Strip", "type": "Extended color light", "modelid": "LCX002", "uniqueid": "00:17:88:01:00:00:00:04-0b",
                "state": {"on": True, "bri": 100}},
          "8": {"name": "Bulb", "type": "Dimmable light", "modelid": "LWB014", "uniqueid": "00:17:88:01:00:00:00:08-0b",
                "state": {"on": False, "bri": 1}}}


class FakeBridge:
    """Answers on the given schemes only, like a bridge with or without HTTPS."""

    def __init__(self, case, schemes=("https",)):
        self.schemes = schemes
        self.calls = []
        hue._scheme.clear()
        case.addCleanup(hue._scheme.clear)
        for method in ("get", "put"):
            p = patch.object(hue.requests, method, side_effect=lambda url, _m=method, **kw: self.request(_m, url, **kw))
            p.start()
            case.addCleanup(p.stop)

    def request(self, method, url, **kwargs):
        scheme, rest = url.split("://", 1)
        host, path = rest.split("/", 1)
        self.calls.append((method, scheme, "/" + path, kwargs))
        if scheme not in self.schemes or host != IP:
            raise requests.exceptions.ConnectionError(scheme + " refused")
        if method == "put":
            body = [{"success": kwargs.get("json")}]
        elif path.endswith("/lights"):
            body = LIGHTS
        else:
            body = LIGHTS[path.rsplit("/", 1)[-1]]
        return SimpleNamespace(status_code=200, json=lambda: body, text=json.dumps(body))

    def schemes_used(self):
        return [call[1] for call in self.calls]


class BridgeRequestTests(unittest.TestCase):
    def test_https_bridge(self):
        bridge = FakeBridge(self)
        self.assertEqual(hue.bridge_request("get", IP, "/api/x/lights").json(), LIGHTS)
        self.assertEqual(bridge.schemes_used(), ["https"])
        self.assertEqual(bridge.calls[0][3], {"timeout": 3, "verify": False})

    def test_http_only_bridge_falls_back_and_is_remembered(self):
        bridge = FakeBridge(self, schemes=("http",))
        hue.bridge_request("get", IP, "/api/x/lights")
        hue.bridge_request("get", IP, "/api/x/lights")
        self.assertEqual(bridge.schemes_used(), ["https", "http", "http"])

    def test_bridge_that_moved_to_https_is_found_again(self):
        bridge = FakeBridge(self, schemes=("http",))
        hue.bridge_request("get", IP, "/api/x/lights")
        bridge.schemes = ("https",)
        self.assertEqual(hue.bridge_request("get", IP, "/api/x/lights").status_code, 200)
        self.assertEqual(bridge.schemes_used(), ["https", "http", "http", "https"])

    def test_scheme_is_remembered_per_bridge(self):
        bridge = FakeBridge(self, schemes=("http",))
        hue.bridge_request("get", IP, "/api/x/lights")
        with self.assertRaises(requests.exceptions.ConnectionError):
            hue.bridge_request("get", "192.0.2.21", "/api/x/lights")
        self.assertEqual(bridge.schemes_used(), ["https", "http", "https", "http"])

    def test_unreachable_bridge_raises(self):
        FakeBridge(self, schemes=())
        with self.assertRaises(requests.exceptions.ConnectionError):
            hue.bridge_request("get", IP, "/api/x/lights")

    def test_other_errors_are_not_retried_on_the_other_scheme(self):
        bridge = FakeBridge(self)
        with patch.object(hue.requests, "get", side_effect=requests.exceptions.ReadTimeout("slow")) as get:
            with self.assertRaises(requests.exceptions.ReadTimeout):
                hue.bridge_request("get", IP, "/api/x/lights")
        self.assertEqual(get.call_count, 1)
        self.assertEqual(bridge.calls, [])

    def test_caller_timeout_is_kept(self):
        bridge = FakeBridge(self)
        hue.bridge_request("get", IP, "/api/x/lights", timeout=1)
        self.assertEqual(bridge.calls[0][3]["timeout"], 1)


class ProtocolTests(unittest.TestCase):
    def light(self):
        return SimpleNamespace(protocol_cfg={"ip": IP, "hueUser": USER, "id": "4"})

    def test_discover_over_https_and_http(self):
        for schemes in (("https",), ("http",)):
            with self.subTest(schemes=schemes):
                FakeBridge(self, schemes=schemes)
                found = []
                hue.discover(found, {"ip": IP, "hueUser": USER})
                self.assertEqual([(light["name"], light["modelid"]) for light in found],
                                 [("Strip", "LCT015"), ("Bulb", "LWB010")])
                self.assertEqual(found[0]["protocol_cfg"], {"ip": IP, "hueUser": USER, "modelid": "LCX002", "id": "4",
                                                            "uniqueid": "00:17:88:01:00:00:00:04-0b"})

    def test_discover_logs_an_unreachable_bridge_and_finds_nothing(self):
        FakeBridge(self, schemes=())
        found = []
        hue.discover(found, {"ip": IP, "hueUser": USER})
        self.assertEqual(found, [])

    def test_state_is_read_from_an_https_only_bridge(self):
        bridge = FakeBridge(self)
        self.assertEqual(hue.get_light_state(self.light()), {"on": True, "bri": 100})
        self.assertEqual(bridge.calls[0][:3], ("get", "https", "/api/%s/lights/4" % USER))

    def test_set_light_sends_state_and_colour_separately(self):
        bridge = FakeBridge(self, schemes=("http",))
        hue.set_light(self.light(), {"on": True, "bri": 10, "xy": [0.1, 0.2]})
        puts = [(scheme, path, kwargs["json"]) for method, scheme, path, kwargs in bridge.calls if scheme == "http"]
        self.assertEqual(puts, [("http", "/api/%s/lights/4/state" % USER, {"on": True, "bri": 10}),
                                ("http", "/api/%s/lights/4/state" % USER, {"xy": [0.1, 0.2]})])
        self.assertEqual(bridge.schemes_used(), ["https", "http", "http"])


if __name__ == "__main__":
    unittest.main()
