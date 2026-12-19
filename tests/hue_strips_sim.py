"""A simulator for the hue-strips service's area work (owner 2026-12-19: "testing on your side or in a simulator").
The real service code (profiles, area follow, the switch command, the /box server and its page) runs against
stand-ins for everything outside it: a Sync Box (its local HTTP API), the TV app (its state and action calls) and the
stream itself (the file diyHue writes while a sender streams). No real device is ever called.

Tests drive it step by step (tests/test_hue_strips_sim.py). To look at the page in a browser:
    python tests/hue_strips_sim.py 8198        -> http://127.0.0.1:8198/
"""
import json
import os
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch

from test_hue_strips_tv_spec import hs

A, B = "Philips", "Esp32 strips"
IDS = {A: "id-a", B: "id-b"}
LIGHTS = {A: 5, B: 2}
SB_IP = "192.168.1.121"
TOKEN = "sim-token"


def _serve(handler):
    srv = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


class World:
    """One Pi with its service, one Sync Box, one TV app, one stream."""

    def __init__(self, files=None, port=0, areas=(A, B)):
        self.dir = tempfile.TemporaryDirectory()
        d = self.dir.name
        self.paths = {k: os.path.join(d, k) for k in ("box-params.json", "colour-types.json", "colour-types-today.json",
                                                      "colour-profiles.json")}
        for name, text in (files or {}).items():
            with open(os.path.join(d, name), "w") as f:
                f.write(text)
        self.frame = os.path.join(d, "lastframe.json")
        self.areas = list(areas)
        self.sender, self.area = None, A          # who streams now (None, "syncbox", "tv") and into which area
        self.cut = 0                              # steps the stream stays away after a switch
        self.gap = 2                              # how long a switch cuts the stream, in steps
        self.back = True                          # False: the stream never comes back after the next switch
        self.refuse = set()                       # ("PUT", "/execution"), ("PUT", "/hue"), "tv"
        self.calls = []                           # every write a sender was sent
        self.frames = 0
        self.lock = threading.Lock()
        self.sb = _serve(self._syncbox())
        self.tv = _serve(self._tvapp())
        tok = os.path.join(d, "syncbox-token.json")
        with open(tok, "w") as f:
            json.dump({"accessToken": "T0K"}, f)
        self.measure = hs.Measure(os.path.join(d, "flag"), self.frame, os.path.join(d, "fwd.json"))
        self.syncbox = hs.SyncBox(url="http://127.0.0.1:%d/api/v1" % self.sb.server_address[1], token_file=tok)
        self.box = hs.Box()
        self.said = hs.load_saved(self.box, *[self.paths[k] for k in ("box-params.json", "colour-types.json",
                                                                      "colour-types-today.json", "colour-profiles.json")])
        self.patches = [patch.object(hs, "MEASURE", self.measure), patch.object(hs, "BOX", self.box),
                        patch.object(hs, "SYNCBOX", self.syncbox),
                        patch.object(hs, "SYNCBOX_URL", "https://%s/api/v1" % SB_IP),
                        patch.object(hs, "TV_APP_URL", "http://127.0.0.1:%d" % self.tv.server_address[1])]
        for p in self.patches:
            p.start()
        self.srv = hs.start_box_server(self.box, [], TOKEN, os.environ.get("SIM_BIND", "127.0.0.1"), port)
        self.url = "http://127.0.0.1:%d" % self.srv.server_address[1]

    def close(self):
        for s in (self.srv, self.sb, self.tv):
            s.shutdown()
            s.server_close()
        for p in self.patches:
            p.stop()
        self.dir.cleanup()

    # ---- the stand-ins
    def _groups(self):
        return {IDS.get(a, "id-" + a): {"name": a, "numLights": LIGHTS.get(a, 1), "active": a == self.area and self.sender == "syncbox"}
                for a in self.areas}

    def _switch(self, who, area):
        with self.lock:
            self.calls.append((who, area))
            self.area, self.cut = area, self.gap if self.back else 10 ** 9

    def _syncbox(self):
        w = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _out(self, code, obj=None):
                out = b"" if obj is None else json.dumps(obj).encode()
                self.send_response(code)
                self.send_header("Content-Length", str(len(out)))
                self.end_headers()
                self.wfile.write(out)

            def do_GET(self):
                if self.headers.get("Authorization") != "Bearer T0K":
                    return self._out(401, {"code": 2})
                hue = {"groupId": IDS.get(w.area, "id-" + w.area), "groups": w._groups()}
                if self.path.endswith("/hue"):
                    return self._out(200, hue)
                self._out(200, {"device": {"name": "Sync Box"}, "hue": hue, "hdmi": {"input2": {"name": "Xbox"}, "contentSpecs": ""},
                                "execution": {"syncActive": w.sender == "syncbox", "mode": "video", "hdmiSource": "input2",
                                              "hueTarget": hue["groupId"], "brightness": 109}})

            def do_PUT(self):
                body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
                path = self.path.replace("/api/v1", "")
                if ("PUT", path) in w.refuse:
                    return self._out(400, {"code": 4})
                gid = body.get("hueTarget") or body.get("groupId")
                area = next((a for a in w.areas if IDS.get(a, "id-" + a) == gid), None)
                if area is None:
                    return self._out(400, {"code": 5})
                w._switch("syncbox", area)
                self._out(200)
        return H

    def _tvapp(self):
        w = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _out(self, obj):
                out = json.dumps(obj).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(out)))
                self.end_headers()
                self.wfile.write(out)

            def do_GET(self):
                self._out({"hue": {"bridges": [{"host": "192.168.1.172", "streaming": w.sender == "tv" and not w.cut,
                                                "areaId": IDS.get(w.area), "areas": [{"id": IDS.get(a, "id-" + a), "name": a} for a in w.areas]}]}})

            def do_POST(self):
                form = dict(x.split("=", 1) for x in self.rfile.read(int(self.headers.get("Content-Length") or 0)).decode().split("&"))
                if "tv" in w.refuse:
                    return self._out({"error": "the bridge is busy"})
                area = next((a for a in w.areas if IDS.get(a, "id-" + a) == form.get("id")), None)
                if area is not None:
                    w._switch("tv", area)
                self._out({"error": None})
        return H

    # ---- time
    def step(self, n=1, follow=True):
        """One look of the service at the stream (the stream file is written first, as diyHue does while a sender streams)."""
        for _ in range(n):
            with self.lock:
                on = self.sender is not None and not self.cut
                if self.cut:
                    self.cut -= 1
                if on:
                    self.frames += 30
                    with open(self.frame + ".tmp", "w") as f:
                        json.dump({"t": time.time(), "ip": SB_IP if self.sender == "syncbox" else hs.TV_IP, "owner": self.sender,
                                   "frames": self.frames, "area": self.area, "channels": [[1, 2, 3]] * LIGHTS.get(self.area, 1)}, f)
                    os.replace(self.frame + ".tmp", self.frame)
                elif os.path.exists(self.frame):
                    os.remove(self.frame)
            if follow:
                hs.area_follow(self.box)

    def run(self, every=0.5):
        """Real time, for a browser: the stream file and the service's look, twice a second."""
        def loop():
            while True:
                self.step()
                self.syncbox.info = self.syncbox.read_once()
                time.sleep(every)
        threading.Thread(target=loop, daemon=True).start()

    # ---- the page's calls
    def call(self, body=None):
        """GET /box, or PUT /box with this body -> (status code, the answer's object)."""
        req = urllib.request.Request(self.url + "/box", method="PUT" if body is not None else "GET",
                                     headers={"X-Box-Token": TOKEN, "Content-Type": "application/json"},
                                     data=None if body is None else json.dumps(body).encode())
        try:
            with urllib.request.urlopen(req, timeout=20) as r:
                return r.status, json.load(r)
        except urllib.error.HTTPError as e:
            return e.code, json.load(e)

    def lights(self, t="sdr"):
        """What decides the light for a type now: the values in use and the block the formula is built from."""
        return json.dumps([self.box.types.values[t], self.box.types.block(t)], sort_keys=True)

    def text(self, name):
        with open(self.paths[name], "rb") as f:
            return f.read()


if __name__ == "__main__":
    w = World(port=int(sys.argv[1]) if len(sys.argv) > 1 else 8198)
    w.sender = sys.argv[2] if len(sys.argv) > 2 else "syncbox"
    if w.sender == "none":
        w.sender = None
    w.box.put({"profile": {"type": "hdrxbox", "op": "new", "name": "Game"}})
    w.box.put({"profile": {"type": "sdr", "op": "new", "name": "Movie night with a long name"[:24]}})
    w.box.put({"profile": {"type": "sdr", "op": "use", "name": "1"}})
    w.run()
    print("page: " + w.url + "/", flush=True)
    while True:
        line = sys.stdin.readline()   # sender syncbox|tv|none · refuse ... · back on|off
        if not line:
            time.sleep(3600)
            continue
        cmd = line.split()
        if cmd[:1] == ["sender"]:
            w.sender = None if cmd[1] == "none" else cmd[1]
        elif cmd[:1] == ["refuse"]:
            w.refuse = {("PUT", "/execution"), ("PUT", "/hue"), "tv"} if cmd[1:] == ["on"] else set()
        elif cmd[:1] == ["back"]:
            w.back = cmd[1:] == ["on"]
        print("ok", cmd, flush=True)
