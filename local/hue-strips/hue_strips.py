#!/usr/bin/env python3
"""hue-strips: middleman between diyHue and the two ESP32 strip boards (no board firmware change).

diyHue sees each strip as ONE Hue gradient light (protocol native_multi):
  - TV backlight  = Hue gradient lightstrip (LCX004) with 8 points = the owner's 8 channels -> 127.0.0.1:2101
  - Wall          = Hue gradient lightstrip (LCX004) with 3 points = channels 1/2/3        -> 127.0.0.1:2102
Streaming: diyHue sends UDP [point, r, g, b]... to the light's ip:port; this program spreads the points over the
strip's LEDs (owner's 8 ray-channel ranges) and sends one DDP frame to the board (UDP 4048).
Outside streaming (Hue app on/off/colour) it answers the native_multi HTTP API (/detect, /state).

Box colours (2026-12-11): the Hue Sync Box knows nothing about the TV's saturation, brightness or HDR, so its
stream is washed out and always bright. The stream's points (never the Hue app's colours) pass through `Box`
before they become DDP: gamma, saturation, brightness scale and a brightness CEILING, one set for SDR and one for
HDR. The TV app sets them over HTTP on the LAN: GET/PUT http://<pi>:8098/box with the header X-Box-Token (see
README.md). Off (the default) = the stream goes out untouched, exactly as before.

Colours for each type (2026-12-13): every content type (SDR, HDR10, HLG, HDR10+, HDR xbox) has its own values
(tv_colour.TYPE_KEYS: colour strength, eight colours with strength and lean, warmth, keep white, brightness, faint
light off, each Philips light), kept in colour-types.json and changed with PUT /box {"types": {type: {...}}}. The
playing type's values go out inside the spec (tv_spec_now -> spec["type"]): our strips use them here (Box.apply),
diyHue reads them once a second from GET /box ("tvspec") for the Philips lights. A type's switch ("on" = the old
syncTypes) off = that type's colours go out as the box sent them.
Stdlib only."""
import hmac, json, math, os, socket, ssl, sys, threading, time, urllib.parse, urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import tv_colour

HERE = os.path.dirname(os.path.abspath(__file__))
BOX_PORT = int(os.environ.get("HUE_STRIPS_BOX_PORT", "8098"))
BOX_BIND = os.environ.get("HUE_STRIPS_BOX_BIND", "0.0.0.0")
BOX_FILE = os.environ.get("HUE_STRIPS_BOX_FILE", os.path.join(HERE, "box-params.json"))
BOX_TOKEN_FILE = os.environ.get("HUE_STRIPS_BOX_TOKEN_FILE", os.path.join(HERE, "box-token"))
BOX_RECORD_FILE = os.environ.get("HUE_STRIPS_BOX_RECORD", os.path.join(HERE, "box-record.jsonl"))
RECORD_MAX_BYTES = 20 * 1024 * 1024   # recording stops by itself when the file reaches this
TYPES_FILE = os.environ.get("HUE_STRIPS_TYPES_FILE", os.path.join(HERE, "colour-types.json"))          # each type's values
TYPES_TODAY_FILE = os.environ.get("HUE_STRIPS_TYPES_TODAY_FILE", os.path.join(HERE, "colour-types-today.json"))   # "Reset" goes back to these
FRAME_FILE = os.environ.get("HUE_STRIPS_FRAME_FILE", "/run/diyhue-lastframe.json")   # diyHue: what the box sends, twice a second

# One set of box adjustments: name -> (lowest, highest, default). All whole numbers.
#   sat    saturation gain in % (100 = as sent, 0 = grey, 300 = three times as far from grey)
#   bri    brightness scale in % (100 = as sent, up to 200 = twice as bright, clipped at full)
#   cap    brightness CEILING in % of full: only colours above it are brought down to it, the rest stay
#   gamma  gamma x 100 (100 = none; above 100 darkens the mid tones)
#   black  black level removed first (0-60 of 255): the grey the box adds under HDR goes back to black (0 = none)
#   r o y g c b m   saturation per colour in % (red, orange, yellow, green, cyan, blue, magenta), on top of sat
SET_KEYS = {"sat": (0, 300, 100), "bri": (0, 200, 100), "cap": (1, 100, 100), "gamma": (50, 300, 100),
            "black": (0, 60, 0), "r": (0, 300, 100), "o": (0, 300, 100), "y": (0, 300, 100), "g": (0, 300, 100),
            "c": (0, 300, 100), "b": (0, 300, 100), "m": (0, 300, 100)}
HUE_KEYS = ("r", "o", "y", "g", "c", "b", "m")
HUE_ANCHORS = (0.0, 30.0, 60.0, 120.0, 180.0, 240.0, 300.0)   # degrees of the seven colours above
TV_IP = os.environ.get("HUE_STRIPS_TV_IP", "192.168.1.130")
STRIP_GAMMA = 2.2      # the boards' gamma: a factor on the colour values dims the light by factor ** 2.2
# Brightness in light (owner 2026-12-11: the box brightness, the set's brightness and the picture level together took
# the strips to zero). The three are one dimmer: box (0-200 -> 0-1) x set bri x picture level, in LIGHT, like the
# Philips lights, never under minLevel %. The box already scaled the values it sent, so that is undone first.
MIN_LEVEL = (0, 50, 10)
LIVE_HOLD_S = 10.0     # a live scale older than this is dropped (the TV app stopped): back to 100 %
LIVE_TAU_S = 0.4       # the live scale glides to its new value with this time constant (no visible steps)


# owner 2026-12-12: one tile per content type; a lit tile = the Sync Box colours follow the TV app's formula while that
# type plays (the TV app's own type reading; the box reports HLG as SDR).
SYNC_TYPES = ("sdr", "hdr10", "hlg", "hdr10plus", "dv", "hdrxbox")   # hdrxbox: owner 2026-12-13, any HDR while the box input is the Xbox
SYNC_TYPES_DEFAULT = {t: True for t in SYNC_TYPES}


# ---- colours for each type (2026-12-13) ----
TYPE_NAMES = ("sdr", "hdr10", "hlg", "hdr10plus", "hdrxbox")   # the types with their own values ("dv" uses hdr10's)
# The Philips lights of the page's "Each light" -> their channels in the forward to the Hue Bridge Pro
# (0 Top centre, 1-3 backlight left side, 4-6 backlight right side, 7 Bottom, 8 Left strip, 9 Right strip).
PRO_CHANNELS = {"top": (0,), "bl": (1, 2, 3), "br": (4, 5, 6), "bot": (7,), "ls": (8,), "rs": (9,)}
# The page's preview: side -> (the box's channel in the diyHue area "TV channels", the forward's channel)
PREVIEW_SIDES = (("Left", 11, 8), ("Top", 12, 0), ("Right", 10, 9), ("Bottom", 1, 7))
PREVIEW_SAMPLES = {"red": (200, 60, 40), "orange": (220, 130, 45), "skin": (190, 145, 120), "yellow": (215, 205, 60),
                   "green": (60, 180, 70), "cyan": (60, 180, 185), "blue": (45, 70, 200), "purple": (160, 70, 200)}
PREVIEW_LIVE_S = 3.0   # a box frame older than this is "the last picture", not a live one
NEUTRAL_SPEC = {"schema": 1, "mode": "sdr", "hdrBoost": {"on": False},
                "colour": {"contrastPct": 100, "gains": [1, 1, 1], "depthPct": 100, "depth7": [100] * 7, "gamutFit": True}}


def builtin_today():
    """The starting values when colour-types-today.json is missing: what the lights did on 2026-12-13 (colour
    strength 170 % for the HDR types, warmth 5550 K with the white kept, HDR xbox red / orange / skin 170 %)."""
    out = {}
    for t in TYPE_NAMES:
        v = tv_colour.neutral_type()
        v.update(rich=100 if t == "sdr" else 170, warm=5550)
        if t == "hdrxbox":
            v.update(red=170, orange=170, skin=170)
        out[t] = v
    return out


def check_types(body):
    """The "types" part of a PUT -> ({type: {name: value}} to lay over the kept values, {type: on}, error or None).
    A wrong type name, an unknown value name, text, NaN: the whole body is refused. A number outside its range is
    brought to the range's end."""
    if not isinstance(body, dict):
        return None, None, "types: a JSON object {type: {name: value}}"
    vals, ons = {}, {}
    for t, one in body.items():
        if t not in TYPE_NAMES:
            return None, None, "types.%s: unknown type (%s)" % (t, ", ".join(TYPE_NAMES))
        if not isinstance(one, dict):
            return None, None, "types.%s: a JSON object" % t
        out = {}
        for k, v in one.items():
            if k in ("on", "keepWhite"):
                if not isinstance(v, bool):
                    return None, None, "types.%s.%s: true or false" % (t, k)
                if k == "on":
                    ons[t] = v
                else:
                    out[k] = v
            elif k in tv_colour.TYPE_KEYS:
                n = tv_colour._whole(v)
                if n is None:
                    return None, None, "types.%s.%s: a number from %d to %d" % ((t, k) + tv_colour.TYPE_KEYS[k][:2])
                out[k] = min(tv_colour.TYPE_KEYS[k][1], max(tv_colour.TYPE_KEYS[k][0], n))
            else:
                return None, None, "types.%s.%s: unknown" % (t, k)
        if out:
            vals[t] = out
    return vals, ons, None


class Types:
    """Each content type's own values: kept in memory, saved to one small file (written whole, then renamed).
    A file that is missing, cut short or holds rubbish never stops anything: every value that cannot be used falls
    back to today's value for it (colour-types-today.json, else builtin_today)."""

    def __init__(self, path=None, today_path=None):
        self.path, self.today_path = path, today_path
        self.lock = threading.Lock()
        self.today = builtin_today()
        self.values = {t: dict(v) for t, v in self.today.items()}
        self.version = 0          # moves with every change (tv_spec_now builds the spec again)
        self.error = ""

    @staticmethod
    def _read(path):
        """-> (the file's {type: {...}} or {}, what went wrong or "")."""
        if not path:
            return {}, ""
        try:
            with open(path) as f:
                d = json.load(f)
        except FileNotFoundError:
            return {}, ""
        except (OSError, ValueError) as e:
            return {}, "%s not usable (%s)" % (os.path.basename(path), str(e)[:80])
        if not isinstance(d, dict):
            return {}, "%s not usable (not an object)" % os.path.basename(path)
        d = d.get("types", d)
        return (d, "") if isinstance(d, dict) else ({}, "%s not usable (types: not an object)" % os.path.basename(path))

    def load(self):
        built = builtin_today()
        td, e1 = self._read(self.today_path)
        today = {t: tv_colour.clean_type(td.get(t), built[t]) for t in TYPE_NAMES}
        sv, e2 = self._read(self.path)
        values = {t: tv_colour.clean_type(sv.get(t), today[t]) for t in TYPE_NAMES}
        with self.lock:
            self.today, self.values = today, values
            self.version += 1
            self.error = "; ".join(x + ": today's values used" for x in (e1, e2) if x)

    def save(self):
        """-> what went wrong or "". Caller holds the lock."""
        if not self.path:
            return ""
        try:
            tmp = self.path + ".tmp"
            with open(tmp, "w") as f:
                json.dump({"types": self.values}, f, indent=1)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, self.path)
            self.error = ""
        except OSError as e:
            self.error = "not saved on the Pi (%s): the change works until the next restart" % str(e)[:80]
        return self.error

    def put(self, vals):
        """Lays checked values (check_types) over the kept ones -> what went wrong with the saving, or ""."""
        with self.lock:
            new = {t: dict(v) for t, v in self.values.items()}
            for t, one in vals.items():
                new[t] = tv_colour.clean_type(one, new[t])
            if new == self.values:
                return ""
            self.values = new
            self.version += 1
            return self.save()

    def block(self, t):
        """The spec's "type" block for one type: its values and each forward channel's own brightness ("chan")."""
        v = dict(self.values.get(t) or self.values["hdr10"])
        chan = [100] * (1 + max(c for cs in PRO_CHANNELS.values() for c in cs))
        for light, cs in PRO_CHANNELS.items():
            for c in cs:
                chan[c] = v.get("b_" + light, 100)
        v["chan"] = chan
        return v


def default_params():
    one = {k: v[2] for k, v in SET_KEYS.items()}
    return {"enabled": False, "philips": False, "fromTv": True, "syncTypes": dict(SYNC_TYPES_DEFAULT), "briSync": False, "active": "sdr", "followBox": False, "lightBri": True, "minLevel": MIN_LEVEL[2],
            "sdr": dict(one), "hdr": dict(one)}


def merge_params(cur, body):
    """A PUT body laid over the current params -> (new params, live or None, error or None). Partial bodies are fine;
    an unknown key or a value outside its range refuses the whole body (nothing is applied)."""
    if not isinstance(body, dict):
        return None, None, "body: a JSON object"
    new = {"enabled": cur["enabled"], "philips": cur.get("philips", False), "fromTv": cur.get("fromTv", True),
           "syncTypes": {**SYNC_TYPES_DEFAULT, **(cur.get("syncTypes") or {})}, "briSync": bool(cur.get("briSync", False)), "active": cur["active"], "followBox": cur.get("followBox", False),
           "lightBri": cur.get("lightBri", True), "minLevel": cur.get("minLevel", MIN_LEVEL[2]),
           "sdr": dict(cur["sdr"]), "hdr": dict(cur["hdr"])}
    live = None
    for k, v in body.items():
        if k == "enabled":
            if not isinstance(v, bool):
                return None, None, "enabled: true or false"
            new["enabled"] = v
        elif k == "briSync":   # owner 2026-12-12: the Philips lights' brightness follows the boards' (box model)
            if not isinstance(v, bool):
                return None, None, "briSync: true or false"
            new["briSync"] = v
        elif k == "syncTypes":
            if not isinstance(v, dict) or any(t not in SYNC_TYPES or not isinstance(x, bool) for t, x in v.items()):
                return None, None, "syncTypes: {type: true/false}, types " + ", ".join(SYNC_TYPES)
            new["syncTypes"].update(v)
        elif k == "fromTv":   # 2026-12-12: the SDR/HDR formula and the SDR/HDR choice come from the TV app
            if not isinstance(v, bool):
                return None, None, "fromTv: true or false"
            new["fromTv"] = v
        elif k == "philips":   # 2026-12-12: the formulas on the Philips lights (diyHue forwarding), apart from our strips
            if not isinstance(v, bool):
                return None, None, "philips: true or false"
            new["philips"] = v
        elif k == "lightBri":
            if not isinstance(v, bool):
                return None, None, "lightBri: true or false"
            new["lightBri"] = v
        elif k == "minLevel":
            if isinstance(v, bool) or not isinstance(v, int) or v < MIN_LEVEL[0] or v > MIN_LEVEL[1]:
                return None, None, "minLevel: a whole number from %d to %d" % MIN_LEVEL[:2]
            new["minLevel"] = v
        elif k == "followBox":
            if not isinstance(v, bool):
                return None, None, "followBox: true or false"
            new["followBox"] = v
        elif k == "active":
            if v not in ("sdr", "hdr"):
                return None, None, "active: sdr or hdr"
            new["active"] = v
        elif k in ("sdr", "hdr"):
            if not isinstance(v, dict):
                return None, None, k + ": a JSON object"
            for kk, vv in v.items():
                if kk not in SET_KEYS:
                    return None, None, k + "." + str(kk) + ": unknown"
                lo, hi, _ = SET_KEYS[kk]
                if isinstance(vv, bool) or not isinstance(vv, int) or vv < lo or vv > hi:
                    return None, None, "%s.%s: a whole number from %d to %d" % (k, kk, lo, hi)
                new[k][kk] = vv
        elif k == "live":
            if isinstance(v, bool) or not isinstance(v, int) or v < 0 or v > 100:
                return None, None, "live: a whole number from 0 to 100"
            live = v
        else:
            return None, None, str(k) + ": unknown"
    return new, live, None


def gamma_lut(gamma_x100):
    """256-entry table for one channel, or None when the gamma is 1 (nothing to do)."""
    if gamma_x100 == 100:
        return None
    g = gamma_x100 / 100.0
    return [int(255.0 * (v / 255.0) ** g + 0.5) for v in range(256)]


def hue_weight(r, g, b, hues):
    """The per-colour saturation (in %) for this colour's hue, blended between the two nearest of the seven."""
    mx, mn = max(r, g, b), min(r, g, b)
    if mx == mn:
        return 100.0
    d = float(mx - mn)
    if mx == r:
        h = ((g - b) / d) % 6.0
    elif mx == g:
        h = (b - r) / d + 2.0
    else:
        h = (r - g) / d + 4.0
    h *= 60.0
    for i in range(7):
        a0, a1 = HUE_ANCHORS[i], (HUE_ANCHORS[i + 1] if i < 6 else 360.0)
        if a0 <= h < a1:
            t = (h - a0) / (a1 - a0)
            return hues[i] * (1.0 - t) + hues[(i + 1) % 7] * t
    return float(hues[0])


def adjust_point(r, g, b, lut, sat, k, cap, black=0, hues=None):
    """One stream colour through the box adjustments, in this order:
    gamma (per channel) -> saturation -> brightness scale -> ceiling.
    Saturation moves the two lower channels away from (or towards) the brightest one, so the colour's brightness
    (its brightest channel) and hue stay. The scale multiplies all three. The ceiling `cap` (0-255) only touches a
    colour whose brightest channel is above it: that colour is scaled down to the ceiling, hue kept; darker colours
    pass unchanged ("a ceiling, not lowering everything")."""
    if black:
        f = 255.0 / (255 - black)
        r, g, b = (min(255, int(max(0, c - black) * f + 0.5)) for c in (r, g, b))
    if lut is not None:
        r, g, b = lut[r], lut[g], lut[b]
    if hues is not None:
        sat = sat * hue_weight(r, g, b, hues) / 100.0
    m = r if r > g else g
    if b > m:
        m = b
    if m == 0:
        return 0, 0, 0
    if sat != 1.0:
        r = m - (m - r) * sat
        g = m - (m - g) * sat
        b = m - (m - b) * sat
        if r < 0: r = 0
        if g < 0: g = 0
        if b < 0: b = 0
    top = m * k
    if top > cap:
        k = cap / m
    return min(255, int(r * k + 0.5)), min(255, int(g * k + 0.5)), min(255, int(b * k + 0.5))


class Box:
    """The box params, what they come to for the active set, and the cost of applying them."""

    def __init__(self, path=None):
        self.path = path
        self.lock = threading.Lock()
        self.params = default_params()
        self.live_target, self.live_now, self.live_at, self.live_t = 100.0, 100.0, 0.0, 0.0
        self.cost_avg_us, self.cost_max_us, self.frames = 0.0, 0.0, 0
        self.saved_error = ""
        self.rec_path, self.rec_file, self.rec_bytes, self.rec_note = None, None, 0, ""
        self.rec_lock = threading.Lock()
        self.types = Types()
        self._derive()
        if path:
            self.load()

    def _derive(self):
        s = self.params[self.params["active"]]
        self._lut = gamma_lut(s["gamma"])
        self._sat = s["sat"] / 100.0
        self._k = s["bri"] / 100.0
        self._cap = s["cap"] * 255.0 / 100.0
        self._black = s.get("black", 0)
        hv = [s.get(k, 100) for k in HUE_KEYS]
        self._hues = None if all(v == 100 for v in hv) else hv

    def load(self):
        try:
            with open(self.path) as f:
                new, _, err = merge_params(default_params(), json.load(f))
            if err is None:
                self.params = new
                self._derive()
            else:
                self.saved_error = "saved params ignored: " + err
        except FileNotFoundError:
            pass
        except (OSError, ValueError) as e:
            self.saved_error = "saved params ignored: " + str(e)

    def save(self):
        if not self.path:
            return
        try:
            tmp = self.path + ".tmp"
            with open(tmp, "w") as f:
                json.dump(self.params, f)
            os.replace(tmp, self.path)
            self.saved_error = ""
        except OSError as e:
            self.saved_error = "not saved: " + str(e)

    def record(self, on, path=None):
        """The record switch: every incoming box frame is appended to a JSONL file ({"t", "light", "ch"}) until
        switched off or the file reaches RECORD_MAX_BYTES."""
        with self.rec_lock:
            if self.rec_file:
                self.rec_file.close()
                self.rec_file = None
            if not on:
                self.rec_note = ""
                return None
            self.rec_path = path or self.rec_path or BOX_RECORD_FILE
            try:
                self.rec_file = open(self.rec_path, "a")
                self.rec_bytes = self.rec_file.tell()
            except OSError as e:
                self.rec_file = None
                return "record: " + str(e)
            self.rec_note = ""
            return None

    def record_frame(self, name, points, t=None):
        if not self.rec_file:
            return
        with self.rec_lock:
            if not self.rec_file:
                return
            if self.rec_bytes >= RECORD_MAX_BYTES:
                self.rec_file.close()
                self.rec_file, self.rec_note = None, "stopped: the file is full (%d MB)" % (RECORD_MAX_BYTES >> 20)
                return
            line = json.dumps({"t": round(time.time() if t is None else t, 3), "light": name, "ch": points},
                              separators=(",", ":")) + "\n"
            self.rec_file.write(line)
            self.rec_bytes += len(line)

    def put(self, body, now=None):
        """Applies a PUT body; returns the refusal or None. Only a real change of the kept params is written to disk
        (the live scale never is: the TV sends it several times a second)."""
        now = time.monotonic() if now is None else now
        rec = None
        if isinstance(body, dict) and "record" in body:
            body = dict(body)
            rec = body.pop("record")
            if not isinstance(rec, bool):
                return "record: true or false"
        tvals = None
        if isinstance(body, dict) and "types" in body:   # 2026-12-13: each type's own values; "on" = its syncTypes switch
            body = dict(body)
            tvals, ons, err = check_types(body.pop("types"))
            if err:
                return err
            if ons:
                st = body.get("syncTypes", {})
                if not isinstance(st, dict):
                    return "syncTypes: {type: true/false}, types " + ", ".join(SYNC_TYPES)
                body["syncTypes"] = {**st, **ons}
        with self.lock:
            new, live, err = merge_params(self.params, body)
            if err:
                return err
            if tvals:
                err = self.types.put(tvals)
                if err:   # in use, but not on the disk: the page must say so
                    if new != self.params:
                        self.params = new
                        self._derive()
                        self.save()
                    return err
            if new != self.params:
                self.params = new
                self._derive()
                self.save()
            if live is not None:
                self.live_target, self.live_at = float(live), now
        return self.record(rec) if rec is not None else None

    def _live(self, now):
        """The live scale now (0-1): glides towards the target; a target nobody refreshed for LIVE_HOLD_S is dropped."""
        if self.live_target != 100.0 and now - self.live_at > LIVE_HOLD_S:
            self.live_target = 100.0
        dt = now - self.live_t
        self.live_t = now
        d = self.live_target - self.live_now
        if d:
            if dt <= 0 or abs(d) < 0.05:
                if abs(d) < 0.05:
                    self.live_now = self.live_target
            else:
                self.live_now += d * (1.0 - math.exp(-dt / LIVE_TAU_S)) if dt < 5 else d
        return self.live_now / 100.0

    def dimmer(self, live):
        """-> (factor on the values, the light in %, the box's own scale or None). Old way (lightBri off): set bri x
        picture level on the values (the boards' gamma turns 40 % into 13 % light). Caller holds the lock."""
        if not self.params.get("lightBri", True):
            return self._k * live, round((self._k * live) ** STRIP_GAMMA * 100), None
        b = SYNCBOX.snapshot().get("brightness")
        kb = min(1.0, max(0.02, b / 200.0)) if isinstance(b, (int, float)) and b > 0 else 1.0
        light = max(kb * self._k * live, self.params.get("minLevel", MIN_LEVEL[2]) / 100.0)
        return light ** (1.0 / STRIP_GAMMA) / kb, round(light * 100), round(kb * 100)

    def apply(self, points, now=None):
        """The stream's points -> the points to show, or None when the box adjustments are off (show them as sent)."""
        # owner 2026-12-12: the tile of the type playing now decides (tv_spec_now): lit = TV formula, else as sent
        t0 = time.perf_counter_ns()
        try:
            spec = tv_spec_now()
            if spec is None:
                return None   # nothing from the TV yet, or the playing type's switch is off: as sent
            prep, run = tv_colour.prepared(spec), tv_colour.run   # made ready once per change, not per frame
            ty = spec.get("type") or {}
            fixed = ty.get("lift", 100) / 100.0
            if ty.get("apl"):
                prep.lift = LIFT_FOLLOW.frame(points, fixed, time.monotonic() if now is None else now, ty.get("order", 0))
                prep.gain = LIFT_FOLLOW.gain
            else:
                prep.lift, prep.gain = fixed, 1.0
            out = [list(run(prep, float(p[0]), float(p[1]), float(p[2]))) for p in points]
            if not all(0.0 <= v <= 255.0 for p in out for v in p):
                return None   # NaN / inf from a broken spec: as sent
        except Exception:
            return None   # a spec tv_colour cannot use: as sent (never a dead receive thread)
        us = (time.perf_counter_ns() - t0) / 1000.0
        self.frames += 1
        self.cost_avg_us += (us - self.cost_avg_us) / min(self.frames, 200)
        if us > self.cost_max_us:
            self.cost_max_us = us
        return out
        # 2026-12-13: the old formula path that stood here (adjust_point with the page's values and the live
        # "picture level") was unreachable since 2026-12-12 and is removed; the page marks those parts "Not used".

    def status(self, strips, now=None):
        now = time.monotonic() if now is None else now
        with self.lock:
            params = json.loads(json.dumps(self.params))
            live = round(self.live_now)
            _f, light, boxpct = self.dimmer(self.live_now / 100.0)
        rows = []
        for st in strips:
            with st.lock:
                on = now - st.stream_at <= 2
                rows.append({"name": st.name, "board": st.board[0], "streaming": on,
                             "fpsIn": st.rate_in.fps(now) if on else 0.0, "fpsOut": st.rate_out.fps(now) if on else 0.0,
                             "in": [list(p) for p in st.points[:st.seen]],
                             "out": [list(p) for p in (st.out or st.points)[:st.seen]]})
        with self.types.lock:
            sync = {**SYNC_TYPES_DEFAULT, **(params.get("syncTypes") or {})}
            types = {t: dict(v, on=bool(sync.get(t, True))) for t, v in self.types.values.items()}
            today = {t: dict(v, on=True) for t, v in self.types.today.items()}
            terr = self.types.error
        return {"params": params, "types": types, "typesToday": today, "typesError": terr, "syncbox": SYNCBOX.snapshot(),
                "status": {"streaming": any(r["streaming"] for r in rows), "live": live,
                           "light": {"pct": light, "box": boxpct, "set": round(self._k * 100), "picture": live,
                                     "min": params.get("minLevel", MIN_LEVEL[2])},
                           "costUs": {"avg": round(self.cost_avg_us, 1), "max": round(self.cost_max_us, 1)},
                           "frames": self.frames, "error": self.saved_error,
                           "record": {"on": self.rec_file is not None, "bytes": self.rec_bytes, "file": self.rec_path or "",
                                      "note": self.rec_note},
                           "strips": rows}}


SYNCBOX_URL = os.environ.get("HUE_STRIPS_SYNCBOX_URL", "https://192.168.1.121/api/v1")
SYNCBOX_TOKEN_FILE = os.environ.get("HUE_STRIPS_SYNCBOX_TOKEN_FILE", os.path.join(HERE, "syncbox-token.json"))


def parse_specs(spec):
    """'3840 x 2160 @ 60000 - HDR' -> {"width", "height", "fps", "format"}; format is the text after the dash."""
    out = {"width": 0, "height": 0, "fps": 0.0, "format": ""}
    try:
        size, _, rest = (spec or "").partition("@")
        w, _, h = size.partition("x")
        rate, _, fmt = rest.partition("-")
        out.update(width=int(w), height=int(h), fps=round(int(rate) / 1000.0, 2), format=fmt.strip())
    except ValueError:
        out["format"] = (spec or "").rpartition("-")[2].strip()
    return out


class SyncBox:
    """Reads the Hue Sync Box's own local API every few seconds (read-only): what comes in on HDMI (size, rate,
    SDR / HDR...), the input, the sync mode and intensity, its brightness. With the box params' followBox on, the
    active set follows the box's content format (HDR anything -> "hdr", else "sdr")."""

    def __init__(self, url=None, token_file=None, every=30.0):  # was 2 s; slowed 2026-12-12 (box drops the stream under frequent polls?)
        self.url, self.token_file, self.every = url or SYNCBOX_URL, token_file or SYNCBOX_TOKEN_FILE, every
        self.lock = threading.Lock()
        self.info = {"ok": False, "error": "not read yet", "at": 0}
        self._ctx = ssl.create_default_context(); self._ctx.check_hostname = False; self._ctx.verify_mode = ssl.CERT_NONE

    def token(self):
        try:
            with open(self.token_file) as f:
                return json.load(f).get("accessToken", "")
        except (OSError, ValueError):
            return ""

    def read_once(self):
        t = self.token()
        if not t:
            return {"ok": False, "error": "no Sync Box token (" + self.token_file + ")", "at": time.time()}
        try:
            req = urllib.request.Request(self.url, headers={"Authorization": "Bearer " + t})
            d = json.load(urllib.request.urlopen(req, timeout=4, context=self._ctx))
        except Exception as e:   # the box is off, busy or unreachable: keep the last values, say why
            return {"ok": False, "error": str(e)[:120], "at": time.time()}
        h, e, dev = d.get("hdmi") or {}, d.get("execution") or {}, d.get("device") or {}
        src = e.get("hdmiSource", "")
        spec = h.get("contentSpecs", "")
        return {"ok": True, "error": "", "at": time.time(),
                "contentSpecs": spec, "content": parse_specs(spec),
                "input": src, "inputName": (h.get(src) or {}).get("name", src),
                "inputs": {k: {"name": v.get("name", ""), "status": v.get("status", "")} for k, v in h.items() if k.startswith("input") and isinstance(v, dict)},
                "videoSyncSupported": h.get("videoSyncSupported"), "syncActive": e.get("syncActive"),
                "mode": e.get("mode", ""), "intensity": (e.get(e.get("mode", "")) or {}).get("intensity", ""),
                "brightness": e.get("brightness"), "hdmiActive": e.get("hdmiActive"),
                "name": dev.get("name", ""), "firmware": dev.get("firmwareVersion", "")}

    def snapshot(self):
        with self.lock:
            return dict(self.info)

    def loop(self, box):
        while True:
            new = self.read_once()
            with self.lock:
                if new["ok"] or not self.info.get("ok"):
                    self.info = new
                else:   # keep the last good reading, mark it stale
                    self.info = dict(self.info, ok=False, error=new["error"])
            if new["ok"] and box.params.get("followBox"):
                want = "hdr" if "HDR" in new["content"]["format"].upper() or "HLG" in new["content"]["format"].upper() \
                    or "DOLBY" in new["content"]["format"].upper() else "sdr"
                if box.params["active"] != want:
                    box.put({"active": want})
            time.sleep(self.every)


SYNCBOX = SyncBox()


class Rate:
    """Events per second over the last full second or so."""

    def __init__(self):
        self.n, self.t0, self.last = 0, None, 0.0

    def tick(self, now, n=1):
        if self.t0 is None:
            self.t0 = now
        self.n += n
        if now - self.t0 >= 1.0:
            self.last, self.n, self.t0 = self.n / (now - self.t0), 0, now

    def fps(self, now):
        if self.t0 is None or now - self.t0 > 3.0:   # nothing counted for a while: stopped
            return 0.0
        return round(self.last, 1)


BOX = Box()
STARTED_AT = time.monotonic()   # this program's start (GET /box "uptimeS")


def ranges(n, chans):
    m = [-1] * n
    for ch, rs in chans.items():
        for a, b in rs:
            for led in range(a, b + 1):
                m[led - 1] = ch
    return m


# Owner's final backlight channel ranges (1-based LEDs): 1 TL, 2 T, 3 TR, 4 R, 5 BR, 6 B, 7 BL, 8 L
BACK_CH = ranges(117, {1: [(47, 61)], 2: [(29, 46)], 3: [(15, 28)], 4: [(6, 14)], 5: [(1, 5), (108, 117)],
                       6: [(89, 107)], 7: [(73, 88)], 8: [(62, 72)]})
# The backlight light has 8 points placed exactly where the 8 channels sit (point i = channel i+1).
WALL_CH = ranges(158, {0: [(1, 69)], 1: [(70, 100)], 2: [(101, 157)]})


class Strip:
    def __init__(self, name, model, port, board, npoints, led_map, gradient_leds=0, total_leds=0):
        self.name, self.model, self.port, self.board, self.n = name, model, port, board, npoints
        self.gradient_leds, self.total_leds = gradient_leds, total_leds   # >0: smooth gradient over these LEDs
        self.seen = npoints             # points in the last stream packet (the app decides: 1..3)
        self.led_map = led_map          # per LED: list of point indexes to average, or []
        self.points = [[0, 0, 0] for _ in range(npoints)]
        self.out = None                 # the stream's points after the box adjustments (None: show self.points)
        self.rate_in, self.rate_out = Rate(), Rate()
        self.state = {"on": False, "bri": 254, "xy": [0.3127, 0.329], "ct": 366, "colormode": "xy"}
        self.seq = 0
        self.lock = threading.Lock()
        self.stream_at = 0.0
        self.eq = self.eq_now = 1.0     # this light's own brightness in the area (the Hue app's balancer)
        self.leds16 = False             # the board takes DDP 0x0C (its /status says leds16); checked every 30 s
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)

    def push(self):
        if self.gradient_leds:
            return self.push_gradient()
        points = self.out or self.points
        w16 = self.leds16               # points are on the 0-255 scale, fractions kept (16-bit input)
        bpl = 6 if w16 else 3
        px = bytearray(bpl * len(self.led_map))
        for i, pts in enumerate(self.led_map):
            if pts:
                c = [sum(points[p][k] for p in pts) / len(pts) for k in range(3)]
                if w16:
                    px[6 * i:6 * i + 6] = b"".join(max(0, min(65535, int(round(v * 257)))).to_bytes(2, "big") for v in c)
                else:
                    px[3 * i:3 * i + 3] = bytes(max(0, min(255, int(v + 0.5))) for v in c)
        self.seq = (self.seq + 1) & 0x0F or 1
        hdr = bytes([0x41, self.seq, 0x0C if w16 else 0x01, 0x01, 0, 0, 0, 0, (len(px) >> 8) & 0xFF, len(px) & 0xFF])
        try:
            self.sock.sendto(hdr + px, self.board)
        except OSError:
            pass

    def push_gradient(self):
        k, n = max(1, min(self.seen, self.n)), self.gradient_leds
        points = self.out or self.points
        w16 = self.leds16
        px = bytearray((6 if w16 else 3) * self.total_leds)
        for i in range(n):
            f = (i / (n - 1)) * (k - 1) if k > 1 else 0.0
            a = int(f); b = min(a + 1, k - 1); w = f - a
            pa, pb = points[a], points[b]
            c = [pa[j] * (1 - w) + pb[j] * w for j in range(3)]
            if w16:
                px[6 * i:6 * i + 6] = b"".join(max(0, min(65535, int(round(v * 257)))).to_bytes(2, "big") for v in c)
            else:
                px[3 * i:3 * i + 3] = bytes(max(0, min(255, int(v + 0.5))) for v in c)
        self.seq = (self.seq + 1) & 0x0F or 1
        hdr = bytes([0x41, self.seq, 0x0C if w16 else 0x01, 0x01, 0, 0, 0, 0, (len(px) >> 8) & 0xFF, len(px) & 0xFF])
        try:
            self.sock.sendto(hdr + px, self.board)
        except OSError:
            pass

    def from_state(self):
        self.seen = self.n
        self.out = None                 # the Hue app's own colours are never adjusted
        s = self.state
        if not s.get("on"):
            self.points = [[0, 0, 0] for _ in range(self.n)]
        elif s.get("gradient"):
            g = s["gradient"]
            self.points = [list(xy_rgb(g[i * len(g) // self.n][0], g[i * len(g) // self.n][1], s["bri"]))
                           for i in range(self.n)]
        else:
            if s.get("colormode") == "ct":
                rgb = ct_rgb(s.get("ct", 366), s["bri"])
            else:
                rgb = xy_rgb(s["xy"][0], s["xy"][1], s["bri"])
            self.points = [list(rgb) for _ in range(self.n)]
        self.push()


def xy_rgb(x, y, bri):
    """Hue xy + bri -> 8-bit RGB (full-colour at max channel, then scaled by brightness)."""
    y = max(y, 1e-6)
    X, Y, Z = x / y, 1.0, (1 - x - y) / y
    r = X * 1.656492 - Y * 0.354851 - Z * 0.255038
    g = -X * 0.707196 + Y * 1.655397 + Z * 0.036152
    b = X * 0.051713 - Y * 0.121364 + Z * 1.011530
    r, g, b = max(r, 0), max(g, 0), max(b, 0)
    m = max(r, g, b, 1e-6)
    r, g, b = r / m, g / m, b / m
    f = lambda v: 12.92 * v if v <= 0.0031308 else 1.055 * v ** (1 / 2.4) - 0.055
    s = max(0, min(254, bri)) / 254.0
    return tuple(int(min(1.0, f(v)) * 255 * s) for v in (r, g, b))


def ct_rgb(mired, bri):
    k = 1e6 / max(mired, 1) / 100
    r = 255 if k <= 66 else 329.7 * (k - 60) ** -0.1332
    g = 99.47 * __import__("math").log(k) - 161.1 if k <= 66 else 288.1 * (k - 60) ** -0.0755
    b = 255 if k >= 66 else (0 if k <= 19 else 138.5 * __import__("math").log(k - 10) - 305.0)
    s = bri / 254.0
    return tuple(int(max(0, min(255, v)) * s) for v in (r, g, b))


STRIPS = [
    Strip("TV backlight", "LCX004", 2101, ("192.168.1.246", 4048), 8,
          [[c - 1] if c >= 1 else [] for c in BACK_CH]),
    Strip("Wall light", "LCX004", 2102, ("192.168.1.245", 4048), 3,
          [[c] if c >= 0 else [] for c in WALL_CH]),
]


TV_SET_KEYS = {"Sat": "sat", "Bri": "bri", "Cap": "cap", "Gamma": "gamma", "Black": "black", "R": "r", "O": "o",
               "Y": "y", "G": "g", "C": "c", "B": "b", "M": "m"}


def pull_from_tv_once():
    """At start, once (backup for a missed push): with fromTv on, read the TV app's SDR/HDR formula and its choice from
    its /api/state. TV not answering for 2 minutes: keep the saved values and stop trying."""
    deadline = time.monotonic() + 120
    while time.monotonic() < deadline:
        if not BOX.params.get("fromTv", True):
            return
        try:
            with urllib.request.urlopen("http://%s:8099/api/state" % TV_IP, timeout=4) as r:
                full = json.load(r)
            s = full["box"]["settings"]
            body = {}
            for side in ("Sdr", "Hdr"):
                one = {pk: int(s["box" + side + tk]) for tk, pk in TV_SET_KEYS.items() if ("box" + side + tk) in s}
                if one:
                    body[side.lower()] = one
            if s.get("boxSetAuto"):   # the set follows the TV's own HDR flag (HLG included)
                body["active"] = "hdr" if (full.get("tvFollow") or {}).get("tvHdr") == 1 else "sdr"   # 1 / 0 / -1 (unknown = sdr, as the TV)
            elif s.get("boxSet") in ("sdr", "hdr"):
                body["active"] = s["boxSet"]
            if BOX.params.get("followBox"):
                body.pop("active", None)   # the Sync Box decides
            err = BOX.put(body) if body else None
            print("pulled the SDR/HDR formula from the TV app" + (": refused " + err if err else ""), flush=True)
            return
        except Exception:
            time.sleep(10)


TV_SPEC = {"spec": None, "version": None, "at": None, "key": None}   # "at": time.monotonic() of the TV app's last good answer
TV_SPEC_HOLD_S = 6.0   # the TV app's spec is dropped this long after its last good answer
TV_SPEC_URL = "http://%s:8099/api/colour-pipeline" % TV_IP


def _volatile(key):
    """A spec field that only says how old / when something was read: it moves on every poll and changes no colour."""
    k = str(key).lower()
    return k.endswith(("agems", "ages", "timestamp", "readat", "updatedat")) or k in ("age", "at", "time", "sweeps")


def spec_key(s):
    """What makes two answers of the TV app the same spec: the version and the content without the volatile fields
    (tvPictureAgeMs, any age / time field inside). 2026-12-13: the TV app added tvPictureAgeMs, which moves on every
    poll, and the whole answer was compared: every 2 s counted as a new spec."""
    def strip(v):
        if isinstance(v, dict):
            return {k: strip(x) for k, x in v.items() if not _volatile(k)}
        if isinstance(v, list):
            return [strip(x) for x in v]
        return v
    return json.dumps(strip(s), sort_keys=True, separators=(",", ":"))


# ---- the lift follows the TV's own live picture level (owner 2026-12-13) ----
# The TV writes its picture level (APL, 0-255) into its shared memory at every picture refresh; the TV app hands it out
# read only. The 10-s value in /api/state is the same number, late. A thread of its own reads it: the frame path never
# waits for the TV, it only takes the newest lift.
APL_URL = "http://%s:8099/api/tv-picture/probe?shm=0x77b4&n=1" % TV_IP
APL_EVERY_S = 0.2
APL_HOLD_S = 3.0                # no good answer for this long: back to the type's fixed lift, gliding
APL_LIFT = (0.25, 1.0)          # the live lift stays in here: never darker than sent, never past this curve (0.45 until
                                # 2026-12-13 19:20: it held "100 %" at the light of 70 % in dark scenes)
APL_STEP = 0.015                # a smaller change of the lift is left alone (the level trembles by 1-3 % on a still picture)
APL_LIVE_FILE = os.environ.get("HUE_STRIPS_LIVE_FILE", "/run/hue-strips-live.json")   # the goal for diyHue's Philips forward
APL_TAU_S = 0.65                # the lift glides to its new value with this time constant: no jump on a cut


def apl_fetch():
    with urllib.request.urlopen(APL_URL, timeout=1.0) as r:
        v = json.load(r)["values"][0]
    if isinstance(v, bool) or not isinstance(v, (int, float)) or not 0 < v <= 1023:
        raise ValueError("no picture level")
    return min(255.0, float(v))


def solve_lift(tops, want):
    """The lift that brings the mean of these strongest channels to `want`, inside APL_LIFT."""
    lo, hi = APL_LIFT
    mean = lambda e: sum(tv_colour.lifted(m, e) for m in tops) / len(tops)
    if mean(hi) >= want:
        return hi
    if mean(lo) <= want:
        return lo
    for _ in range(10):   # a smaller lift number = brighter
        mid = (lo + hi) / 2.0
        if mean(mid) < want:
            hi = mid
        else:
            lo = mid
    return (lo + hi) / 2.0


APL_GAIN = (0.4, 8.0)           # order 1 and 2: the live gain stays in here
APL_GAIN_STEP = 0.06            # left alone while the strips' mean is this near the one wanted (the level trembles)


def solve_gain(tops, lift, want):
    """The gain over the curve that brings the mean of these strongest channels to `want`, inside APL_GAIN."""
    lo, hi = APL_GAIN
    mean = lambda g: sum(tv_colour.raised(m, lift, g) for m in tops) / len(tops)
    if mean(lo) >= want:
        return lo
    if mean(hi) <= want:
        return hi
    for _ in range(12):
        mid = math.sqrt(lo * hi)
        if mean(mid) < want:
            lo = mid
        else:
            hi = mid
    return math.sqrt(lo * hi)


class LiftFollow:
    def __init__(self):
        self.gain, self.gain_target, self.order, self.fixed = 1.0, 1.0, 0, 1.0
        self.level, self.at, self.target, self.now, self.t = None, None, None, None, None
        self.tops, self.tops_at, self.reads, self.misses = None, -1e9, 0, 0
        self.far, self.far_at, self.use = None, -1e9, None   # the Philips lights' channels (wanted)

    def frame(self, points, fixed, now, order=0):
        """Every frame: keeps the points for the reader, returns the lift for this frame (gliding); self.gain is the
        gain over it (order 1 and 2), gliding too."""
        self.order, self.fixed = order, fixed
        if len(points) == 8:   # the backlight: the picture's edge all around
            self.tops, self.tops_at = [max(p) for p in points], now
        fresh = self.at is not None and now - self.at <= APL_HOLD_S and self.target is not None
        goal, ggoal = (self.target, self.gain_target) if fresh else (fixed, 1.0)
        dt = None if self.t is None else now - self.t
        if self.now is None or dt is None or dt > 5:
            self.now, self.gain = fixed, 1.0   # a new stream starts at the fixed lift
        elif dt > 0:
            a = 1.0 - math.exp(-dt / APL_TAU_S)
            self.now += (goal - self.now) * a
            self.gain = math.exp(math.log(self.gain) + (math.log(ggoal) - math.log(self.gain)) * a)
            if abs(self.gain - ggoal) < 1e-4:
                self.gain = ggoal
        self.t = now
        return self.now

    def wanted(self, now, box_frame=None):
        s = tv_spec_now(now)
        ty = (s or {}).get("type") or {}
        pct = ty.get("apl", 0)
        if pct and now - self.tops_at > 1.0:
            # our strips get nothing: the Philips lights play (diyHue's own forward). The box's colours from diyHue's
            # frame file, all of its channels; diyHue glides to the goal written by share().
            ch, age = (box_frame or read_box_frame)()
            if ch and len(ch) >= 4 and age < 1.0:
                self.far, self.far_at = [max(c) for c in ch.values()], now
                self.order, self.fixed = ty.get("order", 0), ty.get("lift", 100) / 100.0
        if now - self.tops_at < 2.0:
            self.use = self.tops
            return pct
        if now - self.far_at < 2.0:
            self.use = self.far
            return pct
        return 0

    def share(self, path=None):
        """The goal for diyHue (Philips lights): the lift and the gain, with the time they were worked out."""
        if self.target is None:
            return
        path = path or APL_LIVE_FILE
        try:
            with open(path + ".tmp", "w") as f:
                json.dump({"t": self.at, "lift": self.target, "gain": self.gain_target}, f)
            os.replace(path + ".tmp", path)
        except OSError:
            pass

    def step(self, fetch=apl_fetch, now=None):
        """One reading -> seconds to wait before the next one."""
        t = time.monotonic() if now is None else now
        pct = self.wanted(t)
        if not pct:
            return 0.5
        try:
            v = fetch()
            tops, want, order, fixed = list(self.use if self.use is not None else self.tops), v * pct / 100.0, self.order, self.fixed
            if order:   # the curve stays as set, the level is a gain over it
                if max(tops) > tv_colour.LIFT_FROM:
                    g = solve_gain(tops, fixed, want) if order == 1 else max(1.0, solve_gain(tops, 1.0, want)) ** fixed
                    at = lambda x: sum(tv_colour.raised(m, fixed, x) for m in tops)
                    if self.target != fixed or abs(at(self.gain_target) / at(g) - 1.0) >= APL_GAIN_STEP:
                        self.gain_target = g
                    self.target = fixed
                elif self.target is None:
                    self.target = fixed
            else:
                e = solve_lift(tops, want) if max(tops) > tv_colour.LIFT_FROM else self.target
                if e is not None and (self.target is None or self.gain_target != 1.0 or abs(e - self.target) >= APL_STEP):
                    self.target = e
                self.gain_target = 1.0
            self.level, self.at = v, (time.monotonic() if now is None else now)
            self.reads += 1
            self.share()
            return APL_EVERY_S
        except Exception:
            self.misses += 1
            return 1.0

    def loop(self):
        while True:
            try:
                wait = self.step()
            except Exception:
                wait = 1.0
            time.sleep(wait)

    def status(self, now=None):
        t = time.monotonic() if now is None else now
        return {"level": self.level, "ageS": None if self.at is None else round(t - self.at, 1), "lift": None if self.now is None else round(self.now * 100),
                "gain": round(self.gain, 2), "order": self.order, "goal": None if self.target is None else round(self.target * 100),
                "on": "strips" if t - self.tops_at < 2.0 else "philips" if t - self.far_at < 2.0 else None,
                "reads": self.reads, "misses": self.misses}


LIFT_FOLLOW = LiftFollow()


def tv_spec_fetch():
    with urllib.request.urlopen(TV_SPEC_URL, timeout=3) as r:
        return json.load(r)


def tv_spec_poll(fetch=tv_spec_fetch, now=None):
    """One reading of the TV app's own colour processing (GET /api/colour-pipeline, small JSON). True = a good answer.
    2026-12-13: the time of the last good answer is kept. Before, a TV app that stopped answering (closed, TV off)
    left its last spec in use for good: yesterday's HDR decode on today's SDR, and the page said "playing now"."""
    try:
        s = fetch()
        if not isinstance(s, dict) or s.get("schema") != 1:
            return False
        # 2026-12-12: compared by content. The TV app's version starts again after its restart, so the same
        # number can carry another spec (e.g. HDR now) - by the number alone it was never taken.
        # 2026-12-13: by the content without its volatile fields (spec_key).
        key = spec_key(s)
        if key != TV_SPEC["key"]:
            for d, b in ((False, False), (False, True), (True, False)):   # every stage once: a bad spec is refused here
                t = json.loads(json.dumps(s)); t["hdrDecode"]["on"], t["hdrBoost"]["on"] = d, b
                if not all(0.0 <= v <= 255.0 for v in tv_colour.apply((200.0, 100.0, 50.0), t)):
                    raise ValueError("spec gives no number")
            TV_SPEC["spec"], TV_SPEC["version"], TV_SPEC["key"] = s, s.get("version"), key
            TV_SPEC["taken"] = TV_SPEC.get("taken", 0) + 1   # how many different specs were taken since the start
        TV_SPEC["at"] = time.monotonic() if now is None else now
        return True
    except Exception:
        return False


def tv_spec_loop():
    """Every 2 s: tv_spec_poll. The TV app not answering (or sending a spec that cannot be used) for TV_SPEC_HOLD_S:
    no spec and no type (tv_spec), so the colours go out as the box sent them and the page says so."""
    while True:
        tv_spec_poll()
        time.sleep(2)


def tv_spec(now=None):
    """The TV app's spec while its last good answer is fresh, else None."""
    s, at = TV_SPEC["spec"], TV_SPEC["at"]
    if s is None or at is None:
        return None
    if (time.monotonic() if now is None else now) - at > TV_SPEC_HOLD_S:
        return None
    return s


def tv_content_type(now=None):
    """The raw type below, except any HDR type while the Sync Box input is named Xbox = "hdrxbox" (owner 2026-12-13)."""
    t = _tv_content_type_raw(now)
    if t is None or t == "sdr":
        return t
    if t == "unknown" and (tv_spec(now) or {}).get("mode") != "hdr":
        return t   # owner 2026-12-13: the Xbox in SDR is never "hdrxbox", also with a type name this program does not know
    try:
        name = str((SYNCBOX.snapshot() or {}).get("inputName") or "").lower()
    except Exception:
        name = ""
    return "hdrxbox" if "xbox" in name else t


def _tv_content_type_raw(now=None):
    """What plays now, as the TV app reports it: its own HDR type, or "sdr" when its HDR flag is off and it names no
    other type. "unknown" = a type this program does not know (or HDR with no type named): shown as unknown, never
    as HDR10 (2026-12-13). None = nothing fresh from the TV app."""
    s = tv_spec(now)
    if s is None:
        return None
    t = str(s.get("hdrType") or "").lower().replace("-", "").replace(" ", "").replace("+", "plus")
    if t in SYNC_TYPES:
        return t
    if t == "pq":
        return "hdr10"
    if t in ("dolbyvision", "dovi"):
        return "dv"
    if t in ("", "none") and s.get("mode") != "hdr":
        return "sdr"
    return "unknown"


def tv_type_gate(now=None):
    """The tile that decides now: the playing type's own; for an unknown type the HDR10 tile while the TV app's
    formula is in its HDR mode, else the SDR tile. None = nothing fresh from the TV app."""
    t = tv_content_type(now)
    if t is None or t in SYNC_TYPES:
        return t
    return "hdr10" if (tv_spec(now) or {}).get("mode") == "hdr" else "sdr"


_SPEC_NOW = (None, None, None, None)   # the TV spec object, the type, the types' version -> the spec handed out


def tv_spec_now(now=None):
    """The formula to use now, or None (= colours as the box sent them): only while the deciding type's switch
    (tv_type_gate) is on. It is the TV app's formula (its HDR boost, contrast, colour depth) with the deciding
    type's own values added as "type" (2026-12-13: colour strength, each colour, warmth, brightness...; the TV
    app's own white is no longer used). The same object is handed out until the TV spec, the type or a value
    changes: the frame path and diyHue see a change within a second and nothing is built per frame."""
    global _SPEC_NOW
    s = tv_spec(now)
    if s is None:
        return None
    gate = tv_type_gate(now)
    if not {**SYNC_TYPES_DEFAULT, **(BOX.params.get("syncTypes") or {})}.get(gate, False):
        return None
    ver = BOX.types.version
    last = _SPEC_NOW
    if last[0] is s and last[1] == gate and last[2] == ver:
        return last[3]
    out = dict(s, type=BOX.types.block(gate))
    _SPEC_NOW = (s, gate, ver, out)
    return out


def read_box_frame(path=None, now=None):
    """diyHue's last box frame (FRAME_FILE, written twice a second while a stream runs) -> ({channel: [r, g, b]
    0..255 with fractions}, its age in seconds), or (None, None) when there is none that can be read."""
    try:
        path = path or FRAME_FILE
        age = (time.time() if now is None else now) - os.stat(path).st_mtime
        with open(path) as f:
            d = json.load(f)
        if d.get("colorspace") != "rgb":
            return None, None
        ch = {}
        for c in d["channels"]:
            rgb = [min(255.0, max(0.0, float(x) / 257.0)) for x in c["raw16"][:3]]
            if len(rgb) == 3 and all(x == x for x in rgb):
                ch[int(c["ch"])] = rgb
        return ch, max(0.0, age)
    except Exception:
        return None, None


def prep_live(prep, ty, t, now=None):
    """The preview of the type playing now shows the live lift, as the lights do."""
    f, now = LIFT_FOLLOW, time.monotonic() if now is None else now
    if ty.get("apl") and t == tv_type_gate(now) and f.target is not None and f.at is not None and now - f.at <= APL_HOLD_S:
        prep.lift, prep.gain = f.target, f.gain_target
        return True
    return False


def preview(box, t, now=None):
    """The page's preview for one type, with the very code the lights use: the box's last colours for four sides
    as they come in and as that type's values would send them to the Philips lights (both with the general
    brightness, so only the type's own work differs), and one sample of each of the eight colours before / after."""
    if t not in TYPE_NAMES:
        return None
    on = bool({**SYNC_TYPES_DEFAULT, **(box.params.get("syncTypes") or {})}.get(t, True))
    base = tv_spec(now) or TV_SPEC["spec"] or NEUTRAL_SPEC
    r1 = lambda c: [round(x, 1) for x in c]
    out = {"type": t, "on": on, "live": False, "ageS": None, "sides": None, "samples": None}
    try:
        prep = tv_colour.prepare(dict(base, type=box.types.block(t)))
    except Exception:
        try:
            prep = tv_colour.prepare(dict(NEUTRAL_SPEC, type=box.types.block(t)))
        except Exception:
            return out
    prep_live(prep, box.types.block(t), t, now)
    k = philips_bri_factor()
    k = k if isinstance(k, (int, float)) and 0 < k < 100 else 1.0
    out["samples"] = [{"name": n, "box": list(c), "lights": r1(tv_colour.run(prep, *map(float, c)) if on else c)}
                      for n, c in ((n, PREVIEW_SAMPLES[n]) for n in tv_colour.COLOURS)]
    ch, age = read_box_frame()
    if ch:
        sides = []
        for name, src, fwd in PREVIEW_SIDES:
            c = ch.get(src)
            if c is None:
                sides.append({"name": name, "box": None, "lights": None})
                continue
            sides.append({"name": name, "box": r1(tv_colour.as_sent(c[0], c[1], c[2], k)),
                          "lights": r1(tv_colour.run(prep, c[0], c[1], c[2], fwd, k) if on else tv_colour.as_sent(c[0], c[1], c[2], k))})
        out.update(sides=sides, ageS=round(age, 1), live=age <= PREVIEW_LIVE_S)
    return out


BOARD_BRI = {"pct": None}


def board_bri_loop():
    """Every 5 s: the boards' brightness (box model %, box_pct in their /config), the brightness of our strips."""
    while True:
        answered = False
        for st in STRIPS:
            try:
                with urllib.request.urlopen("http://%s/config" % st.board[0], timeout=3) as r:
                    c = json.load(r)
                answered = True
                if c.get("bright_model") == 1 and isinstance(c.get("box_pct"), (int, float)):
                    BOARD_BRI["pct"] = float(c["box_pct"])
                    break
            except Exception:
                pass
        else:
            if answered:   # a board answered but none uses the box model: nothing to follow (offline: last kept)
                BOARD_BRI["pct"] = None
        time.sleep(5)


def philips_bri_factor():
    """The factor for the Philips lights, or None (= their brightness as the box sent it)."""
    if not BOX.params.get("briSync") or BOARD_BRI["pct"] is None:
        return None
    p = BOARD_BRI["pct"]
    return (p + 5.55) / 55.55 if p <= 50 else 1 + 0.06 * (p - 50)   # the Sync Box brightness model (box_brightness.py)


def leds16_loop():
    """Every 30 s: does each board take 16-bit DDP (0x0C)? Its /status says "leds16": true (firmware 2026-12-12+)."""
    known = set()
    while True:
        for st in STRIPS:
            try:
                with urllib.request.urlopen("http://%s/status" % st.board[0], timeout=3) as r:
                    st.leds16 = bool(json.load(r).get("leds16"))
                known.add(st.name)
            except Exception:
                pass                    # unreachable: keep the last answer
        # 2026-12-12: until every board answered once (the Pi starts before the network is up), ask again in 3 s:
        # a board got 8-bit frames for the first 30 s
        time.sleep(30 if len(known) == len(STRIPS) else 3)


def on_stream(st, d, now, box=None, drained=0):
    """One stream packet [point, r, g, b]... for this strip: keep the points, adjust them, send the DDP frame."""
    box = BOX if box is None else box
    with st.lock:
        if d[:3] == b"H17" and len(d) >= 5:   # 2026-12-13: H16 with this light's own brightness in the area before it
            st.eq = min(1.0, int.from_bytes(d[3:5], "big") / 10000.0)
            d = b"H16" + d[5:]
        if d[:3] == b"H16":   # local patch 2026-12-12: [point, R16, G16, B16 big-endian]..., kept as 0-255 with fractions
            d = d[3:]
            st.seen = max(1, len(d) // 7)
            for i in range(0, len(d) - 6, 7):
                p = d[i]
                if p < st.n:
                    st.points[p] = [int.from_bytes(d[i + 1 + 2 * j:i + 3 + 2 * j], "big") / 257.0 for j in range(3)]
        else:
            st.seen = max(1, len(d) // 4)
            for i in range(0, len(d) - 3, 4):
                p = d[i]
                if p < st.n:
                    st.points[p] = [d[i + 1], d[i + 2], d[i + 3]]
        gap, st.stream_at = now - st.stream_at, now
        box.record_frame(st.name, st.points[:st.seen])
        st.out = box.apply(st.points, now)
        # the area's brightness for this light, on the value like the Sync Box's own brightness, after the type's
        # colours (so the picture-level lift does not undo it); a new value glides in, a new stream starts at it
        st.eq_now = st.eq if not 0 <= gap < 5 or abs(st.eq_now - st.eq) < 0.0005 else st.eq_now + (st.eq - st.eq_now) * (1.0 - math.exp(-gap / APL_TAU_S))
        if st.eq_now < 1.0:
            st.out = [[v * st.eq_now for v in p] for p in (st.out or st.points)]
        st.rate_in.tick(now, 1 + drained)
        st.rate_out.tick(now)
        st.push()


def udp_loop(st):
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.bind(("127.0.0.1", st.port))
    while True:
        d, _ = s.recvfrom(1024)
        # diyHue replays a backlog of frames back-to-back (~0.5 ms apart): wait 2 ms, keep only the newest
        s.settimeout(0.002)
        drained = 0
        try:
            while True:
                d, _ = s.recvfrom(1024)
                drained += 1
        except socket.timeout:
            pass
        s.settimeout(None)
        try:
            on_stream(st, d, time.monotonic(), drained=drained)
        except Exception as e:   # 2026-12-12: never a dead receive thread; this frame is dropped, the next one is taken
            if time.monotonic() - getattr(st, "err_at", 0.0) > 60:
                st.err_at = time.monotonic()
                print("stream frame dropped (%s): %r" % (st.name, e), file=sys.stderr, flush=True)


def make_handler(st):
    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def send(self, obj):
            b = json.dumps(obj).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(b)))
            self.end_headers()
            self.wfile.write(b)

        def do_GET(self):
            p = self.path.split("?")[0]
            if p == "/detect":
                self.send({"name": st.name, "lights": 1, "protocol": "native_multi", "modelid": st.model,
                           "version": 1.0, "type": "hue-strips", "mac": "02:00:00:00:%02x:%02x" % (st.port >> 8, st.port & 255)})
            elif p == "/state":
                self.send(st.state)
            else:
                self.send({"ok": True})

        def do_PUT(self):
            n = int(self.headers.get("Content-Length", 0) or 0)
            try:
                body = json.loads(self.rfile.read(n) or b"{}")
            except Exception:
                body = {}
            data = body.get("1") or body.get(1) or next(iter(body.values()), {}) if body else {}
            with st.lock:
                for k in ("on", "bri", "ct"):
                    if k in data:
                        st.state[k] = data[k]
                if "xy" in data:
                    st.state["xy"], st.state["colormode"] = data["xy"], "xy"
                    st.state.pop("gradient", None)
                if "ct" in data:
                    st.state["colormode"] = "ct"
                    st.state.pop("gradient", None)
                pts = (data.get("gradient") or {}).get("points") if isinstance(data.get("gradient"), dict) else None
                if pts:
                    st.state["gradient"] = [[p["color"]["xy"]["x"], p["color"]["xy"]["y"]] for p in pts]
                if time.monotonic() - st.stream_at > 2:   # never fight a running stream
                    st.from_state()
            self.send({"success": True})

        do_POST = do_PUT
    return H


def read_token(path=None):
    """The shared token: HUE_STRIPS_BOX_TOKEN, else the first line of the token file; "" when neither is set."""
    t = os.environ.get("HUE_STRIPS_BOX_TOKEN", "")
    if t:
        return t.strip()
    try:
        with open(path or BOX_TOKEN_FILE) as f:
            return f.readline().strip()
    except OSError:
        return ""


DIYHUE_LOCAL = "http://127.0.0.1"   # requests from the bridge host itself need no API key
DIYHUE_CONFIG = "/opt/hue-emulator/config/config.yaml"
PC_KEEPALIVE_S = 4                   # the Hue Sync desktop app drops a quiet event stream after ~15 s


_KEEPALIVE = [0.0, None]   # when read, the answer


def diyhue_keepalive():
    """diyHue's event-stream keepalive in seconds (15 = stock), None when diyHue does not answer.
    2026-12-12: kept for 5 s. Every GET /box (diyHue itself once a second while streaming, the page, the TV app)
    made a request back into diyHue and a line in its log."""
    now = time.monotonic()
    if now - _KEEPALIVE[0] >= 5.0:
        _KEEPALIVE[1] = _read_diyhue_keepalive()
        _KEEPALIVE[0] = now
    return _KEEPALIVE[1]


def _read_diyhue_keepalive():
    # diyHue's API leaves this key out of /config, so read its saved config (the switch saves it at once)
    try:
        with urllib.request.urlopen(DIYHUE_LOCAL + "/api/local/config", timeout=1.0) as r:
            r.read()
    except Exception:
        return None
    try:
        with open(DIYHUE_CONFIG) as f:
            for line in f:
                if line.startswith("eventstream_keepalive:"):
                    return int(line.split(":", 1)[1].strip().strip("'\""))
    except (OSError, ValueError):
        pass
    return 15


def set_diyhue_keepalive(on):
    """Switch the fast keepalive on/off in diyHue and save its config at once (diyHue itself saves hourly)."""
    body = json.dumps({"eventstream_keepalive": PC_KEEPALIVE_S if on else 15}).encode()
    req = urllib.request.Request(DIYHUE_LOCAL + "/api/local/config", data=body, method="PUT",
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=2.0) as r:
        r.read()
    with urllib.request.urlopen(DIYHUE_LOCAL + "/save", timeout=5.0) as r:
        r.read()
    _KEEPALIVE[0] = 0.0   # read again on the next GET /box


def make_box_handler(box, strips, token):
    """GET /box -> {"params", "status"}; PUT /box (JSON, partial is fine) -> the same after the change.
    Every request needs the header X-Box-Token."""
    class B(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def reply(self, code, obj):
            b = json.dumps(obj).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(b)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(b)

        def page(self):
            try:
                with open(os.path.join(HERE, "page.html"), "rb") as f:
                    b = f.read()
                # owner 2026-12-11: no password on the LAN page; the page gets the token filled in
                b = b.replace(b"__BOX_TOKEN__", token.encode())
            except OSError:
                b = b"page.html missing"
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(b)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(b)

        def allowed(self):
            got = self.headers.get("X-Box-Token", "")
            if not hmac.compare_digest(got.encode(), token.encode()):
                self.reply(401, {"error": "wrong or missing X-Box-Token"})
                return False
            if self.path.split("?")[0] != "/box":
                self.reply(404, {"error": "not found"})
                return False
            return True

        def do_GET(self):
            if self.path.split("?")[0] in ("/", "/ui"):   # the page itself holds no data; its calls need the token
                return self.page()
            if self.allowed():
                self.reply(200, self.full())

        def full(self):
            st = box.status(strips)
            want = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query).get("preview")
            if want:   # GET or PUT /box?preview=<type>: the page's preview for the type it edits
                st["preview"] = preview(box, want[0])
            st["bridge"] = {"keepalive": diyhue_keepalive()}
            st["tvspec"] = tv_spec_now()
            st["tvtype"] = tv_content_type()      # None: nothing fresh from the TV app
            st["tvgate"] = tv_type_gate()         # the tile that decides now (differs from tvtype when "unknown")
            st["tvAnswering"] = tv_spec() is not None
            st["tvspecTaken"] = TV_SPEC.get("taken", 0)   # different specs taken since the start (not one per poll)
            st["uptimeS"] = round(time.monotonic() - STARTED_AT, 1)   # diyHue keeps its last spec only while this is small
            st["philipsBri"] = philips_bri_factor()
            st["apl"] = LIFT_FOLLOW.status()
            st["boardPct"] = BOARD_BRI["pct"]
            return st

        def do_PUT(self):
            if not self.allowed():
                return
            try:
                n = int(self.headers.get("Content-Length", 0) or 0)
            except ValueError:
                n = -1
            if n < 0 or n > 4096:
                self.reply(413, {"error": "body: at most 4096 bytes"})
                return
            try:
                body = json.loads(self.rfile.read(n) or b"{}")
            except ValueError:
                self.reply(400, {"error": "body: not JSON"})
                return
            # owner 2026-12-12: one switch (fromTv). On: the TV app's SDR/HDR formula and its SDR/HDR choice are taken.
            # Off: this page's own values and choice are kept, and the TV's are dropped.
            if isinstance(body, dict) and self.client_address[0] == TV_IP and not box.params.get("fromTv", True):
                body = {k: v for k, v in body.items() if k not in ("sdr", "hdr", "active")}
            # owner 2026-12-12: who decides SDR/HDR - the TV (default) or the Sync Box (followBox). Box picked: the TV's
            # choice is dropped. (The box does not recognise HLG: it reports SDR.)
            if isinstance(body, dict) and self.client_address[0] == TV_IP and box.params.get("followBox"):
                body = {k: v for k, v in body.items() if k != "active"}
            if isinstance(body, dict) and "pcKeepalive" in body:
                on = body.pop("pcKeepalive")
                if not isinstance(on, bool):
                    self.reply(400, {"error": "pcKeepalive: true or false"})
                    return
                try:
                    set_diyhue_keepalive(on)
                except Exception as e:
                    self.reply(502, {"error": "diyHue did not take it: " + str(e)})
                    return
            err = box.put(body) if body else None
            if err:
                self.reply(400, {"error": err})
            else:
                self.reply(200, self.full())
    return B


def start_box_server(box, strips, token, bind=None, port=None):
    """The box endpoint on the LAN; None (and a line on stderr) when no token is set: never open without one."""
    if not token:
        print("box endpoint off: no token (HUE_STRIPS_BOX_TOKEN or " + BOX_TOKEN_FILE + ")", file=sys.stderr)
        return None
    srv = ThreadingHTTPServer((BOX_BIND if bind is None else bind, BOX_PORT if port is None else port),
                              make_box_handler(box, strips, token))
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


if __name__ == "__main__":
    BOX.path = BOX_FILE
    BOX.load()
    BOX.types.path, BOX.types.today_path = TYPES_FILE, TYPES_TODAY_FILE
    BOX.types.load()
    if BOX.types.error:
        print("colour types: " + BOX.types.error, file=sys.stderr, flush=True)
    for st in STRIPS:
        threading.Thread(target=udp_loop, args=(st,), daemon=True).start()
        srv = ThreadingHTTPServer(("127.0.0.1", st.port), make_handler(st))
        threading.Thread(target=srv.serve_forever, daemon=True).start()
    threading.Thread(target=SYNCBOX.loop, args=(BOX,), daemon=True).start()
    threading.Thread(target=leds16_loop, daemon=True).start()
    threading.Thread(target=pull_from_tv_once, daemon=True).start()
    threading.Thread(target=tv_spec_loop, daemon=True).start()
    threading.Thread(target=board_bri_loop, daemon=True).start()
    threading.Thread(target=LIFT_FOLLOW.loop, daemon=True).start()
    try:
        start_box_server(BOX, STRIPS, read_token())
    except OSError as e:      # the port is taken: the strips still work, only the box params are out of reach
        print("box endpoint off: " + str(e), file=sys.stderr)
    while True:
        time.sleep(3600)
