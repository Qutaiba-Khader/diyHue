#!/usr/bin/env python3
"""hue-strips: middleman between diyHue and the two ESP32 strip boards (no board firmware change).

diyHue sees each strip as ONE Hue gradient light (protocol native_multi):
  - TV backlight  = Hue gradient lightstrip (LCX004) with 8 points = the owner's 8 channels -> 127.0.0.1:2101
  - Wall          = Hue gradient lightstrip (LCX004) with 3 points = channels 1/2/3        -> 127.0.0.1:2102
Streaming: diyHue sends UDP [point, r, g, b]... to the light's ip:port; this program spreads the points over the
strip's LEDs (owner's 8 ray-channel ranges) and sends one DDP frame to the board (UDP 4048).
Outside streaming (Hue app on/off/colour) it answers the native_multi HTTP API (/detect, /state).

The TV app's own colour processing (2026-12-12): the Hue Sync Box knows nothing about the TV's colour settings, so
the stream's points (never the Hue app's colours) pass through `Box.apply` before they become DDP. The formula is
read from the TV app (GET :8573/api/colour-pipeline, every 2 s). The page and the TV app reach this program over
HTTP on the LAN: GET/PUT http://<pi>:8098/box with the header X-Box-Token (see README.md).
(Until 2026-12-17 there were also hand-set SDR / HDR sets, a live scale and a strip dimmer here; nothing used them
since 2026-12-12 and they are deleted. PUT /box still takes their old keys and drops them: OLD_KEYS.)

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
PROFILES_FILE = os.environ.get("HUE_STRIPS_PROFILES_FILE", os.path.join(HERE, "colour-profiles.json"))   # each type's saved profiles
TYPES_TODAY_FILE = os.environ.get("HUE_STRIPS_TYPES_TODAY_FILE", os.path.join(HERE, "colour-types-today.json"))   # "Reset" goes back to these
FRAME_FILE = os.environ.get("HUE_STRIPS_FRAME_FILE", "/run/diyhue-lastframe.json")   # diyHue: what the box sends, twice a second
FORWARD_FILE = os.environ.get("HUE_STRIPS_FORWARD_FILE", "/run/diyhue-lastforward.json")   # diyHue: what goes to the real bridge
MEASURE_FLAG = os.environ.get("HUE_STRIPS_MEASURE_FLAG", "/run/hue-strips-measure")   # there = diyHue keeps the Philips colours in and out

TV_IP = os.environ.get("HUE_STRIPS_TV_IP", "192.168.1.130")
# keys of the hand-set formulas and the strip dimmer (deleted 2026-12-17): a PUT or a saved file that still names one
# is taken, the key is dropped (an older TV app sends "active" and "live" every few seconds)
OLD_KEYS = ("enabled", "philips", "fromTv", "active", "followBox", "lightBri", "minLevel", "sdr", "hdr", "live")


# owner 2026-12-12: one tile per content type; a lit tile = the Sync Box colours follow the TV app's formula while that
# type plays (the TV app's own type reading; the box reports HLG as SDR).
SYNC_TYPES = ("sdr", "hdr10", "hlg", "hdr10plus", "dv", "hdrxbox")   # hdrxbox: owner 2026-12-13, any HDR while the box input is the Xbox
SYNC_TYPES_DEFAULT = {t: True for t in SYNC_TYPES}


# ---- colours for each type (2026-12-13) ----
TYPE_NAMES = ("sdr", "hdr10", "hlg", "hdr10plus", "hdrxbox")   # the types with their own values ("dv" uses hdr10's)
# The Philips lights of the page's "Each light" -> their channels in the forward to the Hue Bridge Pro
# (0 Top centre, 1-3 backlight left side, 4-6 backlight right side, 7 Bottom, 8 Left strip, 9 Right strip).
PRO_CHANNELS = {"top": (0,), "bl": (1, 2, 3), "br": (4, 5, 6), "bot": (7,), "ls": (8,), "rs": (9,)}
# The page's 8 colours (2026-12-26): the eight places the box reads on the picture, clockwise from the top left, each with
# the forward's channel that carries that place on the Hue Bridge Pro (its own brightness of "Each light").
PLACES = (("Top left", 3), ("Top", 0), ("Top right", 4), ("Right", 5),
          ("Bottom right", 6), ("Bottom", 7), ("Bottom left", 1), ("Left", 2))
PLACE_EDGE = 0.2   # a position nearer than this to the middle of an axis is "centre" on that axis
GROUPS_FILE = os.environ.get("HUE_STRIPS_GROUPS_FILE", "/opt/hue-emulator/config/groups.yaml")   # diyHue's areas (read only)
LIGHTS_FILE = os.environ.get("HUE_STRIPS_LIGHTS_FILE", "/opt/hue-emulator/config/lights.yaml")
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


PROFILE_MAX, PROFILE_NAME_MAX = 12, 24   # profiles for one type; letters in a profile's name
# The entertainment areas a first start keeps profiles for (the owner's two diyHue areas); one seen later is added.
AREAS_DEFAULT = tuple(a.strip() for a in os.environ.get("HUE_STRIPS_AREAS", "Philips,Esp32 strips").split(",") if a.strip())
AREA_MAX, AREA_NAME_MAX = 8, 64


def area_name(v):
    """An entertainment area's name as kept (the name the sender's stream carries) -> the name or None."""
    return v if isinstance(v, str) and 0 < len(v) <= AREA_NAME_MAX and v.isprintable() and v == v.strip() else None


def profile_name(v):
    """A profile's name as kept: text of 1 to PROFILE_NAME_MAX visible characters, spaces tidied -> the name or None."""
    if not isinstance(v, str):
        return None
    v = " ".join(v.split())
    return v if 0 < len(v) <= PROFILE_NAME_MAX and v.isprintable() else None


class Profiles:
    """Saved sets of one type's values (owner 2026-12-19), kept for each entertainment area (owner 2026-12-19, later
    the same day: "tie the profiles to the area"). Every area has, for each type, its own list of profiles, its own
    profile in use and its own values in use. The area in use is the one the sender streams to (set_area); its
    values in use are the live ones (Types, changed by the page), the other areas' wait in "work". A profile is a
    kept copy: "use" lays it over that area's values in use, "save" keeps those in it. Each list always holds at
    least one profile. The type's on/off switch is not part of a profile and not per area.
    Two files. colour-profiles.json = {"types": the lists of the area in use}: just what it held before the areas,
    so the earlier code reads and writes it as ever. colour-profiles-areas.json (beside it) = {"area": the name of the
    area in use, "others": {area: {type: {active, list, work}}}}: the earlier code never touches it, so going back to
    it and forward again loses no area. While the area in use changes it also carries "from" and "next" (the new
    area as it must become), so a power cut between the writes is put right at the next start."""

    def __init__(self, types, path=None, areas=None):
        self.types, self.path = types, path
        self.lock = threading.Lock()   # taken before types.lock, never the other way round
        self.first = tuple(areas if areas is not None else AREAS_DEFAULT)   # the areas a first start makes
        self.area = self.first[0] if self.first else "area"
        self.all = {}
        self.error = ""
        self._wrote = {}               # file -> the text last written or read, so only a real change is written

    @property
    def side(self):
        """The areas file, beside the profiles file."""
        p = self.path
        return ((p[:-5] if p.endswith(".json") else p) + "-areas.json") if p else None

    @property
    def data(self):
        """The area in use: {type: {"active", "list"}}."""
        return self.all.get(self.area, {})

    def _live(self):
        with self.types.lock:
            return {t: dict(v) for t, v in self.types.values.items()}

    def _work(self, area, t):
        """The values in use of one area and type. Caller holds the lock."""
        return self._live()[t] if area == self.area else dict(self.all[area][t]["work"])

    def _set_work(self, area, t, values):
        """-> what went wrong with the saving of the live values, or "". Caller holds the lock."""
        if area == self.area:
            return self.types.put({t: dict(values)})   # in use at once, also when the disk refused it
        self.all[area][t]["work"] = tv_colour.clean_type(values, self.all[area][t]["work"])
        return ""

    @staticmethod
    def _raw(path, key="types"):
        """-> (the file's object or {}, what went wrong or ""). `key`: the part that must be an object."""
        if not path:
            return {}, ""
        try:   # one of the two profiles files
            with open(path) as f:
                got = json.load(f)
        except FileNotFoundError:
            return {}, ""
        except (OSError, ValueError) as e:
            return {}, "%s not usable (%s)" % (os.path.basename(path), str(e)[:80])
        if not isinstance(got, dict) or not isinstance(got.get(key, got if key == "types" else None), dict):
            return {}, "%s not usable (no profiles in it)" % os.path.basename(path)
        return got, ""

    @staticmethod
    def _clean(raw, live, now, work=False):
        """One area as read -> {type: {"active", "list"[, "work"]}}; what is missing or unusable is made from `live`."""
        data = {}
        for t in TYPE_NAMES:
            one = raw.get(t) if isinstance(raw.get(t), dict) else {}
            rows, seen = [], set()
            for r in one.get("list") if isinstance(one.get("list"), list) else []:
                name = profile_name(r.get("name")) if isinstance(r, dict) else None
                if name is None or name.lower() in seen or len(rows) >= PROFILE_MAX or not isinstance(r.get("values"), dict):
                    continue
                seen.add(name.lower())
                at = r.get("saved")
                rows.append({"name": name, "values": tv_colour.clean_type(r["values"], live[t]),
                             "saved": at if isinstance(at, (int, float)) and not isinstance(at, bool) else now})
            if not rows:
                rows = [{"name": "1", "values": dict(live[t]), "saved": now}]
            active = one.get("active")
            data[t] = {"active": active if any(r["name"] == active for r in rows) else rows[0]["name"], "list": rows}
            if work:
                data[t]["work"] = tv_colour.clean_type(one.get("work"), live[t])
        return data

    @staticmethod
    def _copy(one, live):
        """A new area made from another: the same lists and profiles in use; its values in use = `live`."""
        return {t: {"active": v["active"], "list": [dict(r, values=dict(r["values"])) for r in v["list"]],
                    "work": dict(live[t])} for t, v in one.items()}

    def _aside(self, path, err):
        """A file that cannot be read is put aside, never written over: the owner may want what is in it.
        -> (the line to say, whether the file is out of the way)."""
        try:
            os.replace(path, path + ".unusable")
            return err + ": kept as %s.unusable" % os.path.basename(path), True
        except OSError:
            return err + ": profiles work until the next restart", False

    def load(self, now=None):
        """Reads the two files; whatever is missing or unusable is made from the values in use. A first start writes
        them. No areas file yet (the profiles of before the areas): what the profiles file holds goes to every first
        area and that file is not touched, so nothing changes."""
        now = time.time() if now is None else now
        raw, err = self._raw(self.path)
        side, serr = self._raw(self.side, "others")
        live = self._live()
        area = area_name(side.get("area")) if side else None
        nxt = side.get("next") if isinstance(side.get("next"), dict) and area else None
        cur = self._clean(nxt if nxt else raw.get("types", raw) if raw else {}, live, now, work=bool(nxt))
        new = {area or self.area: cur}
        for name, one in (side.get("others") or {}).items():
            name = area_name(name)
            if name and name not in new and isinstance(one, dict) and len(new) < AREA_MAX:
                new[name] = self._clean(one, live, now, work=True)
        heal = None
        if nxt:   # the power went while the area in use was changing: finish the change
            was = new.get(side.get("from")) if isinstance(side.get("from"), str) else None
            if was is not None and all(live[t] == was[t]["work"] for t in live) and any(live[t] != cur[t]["work"] for t in live):
                heal = {t: cur[t]["work"] for t in cur}   # the values in use are still the last area's
            for one in cur.values():
                one.pop("work")
        made = False
        for name in self.first:   # an area not kept yet (a first start, the profiles of before the areas): a copy
            if name not in new and len(new) < AREA_MAX:
                new[name], made = self._copy(cur, live), True
        with self.lock:
            self.all, self.error, self._wrote = new, "", {}
            if area:
                self.area = area
            if heal:
                self.types.put(heal)
            stuck = []
            for path, e in ((self.path, err), (self.side, serr)):
                if e:
                    line, gone = self._aside(path, e)
                    stuck.append(line if gone else None)
                    if not gone:
                        self.error = line
                        return
            said = "; ".join(x for x in stuck if x)
            if said and err:
                said += ', profile "1" made from the values in use'
            self._save(main=not raw or bool(nxt), side=not side or made or bool(nxt) or bool(serr))
            self.error = self.error or said

    def _write(self, path, obj):
        text = json.dumps(obj, indent=1)
        if self._wrote.get(path) == text:
            return
        tmp = path + ".tmp"
        with open(tmp, "w") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
        self._wrote[path] = text

    def _save(self, main=True, side=True, moving=None):
        """-> what went wrong or "". Caller holds the lock. `moving` = (the area left, the new area as it must
        become): written into the areas file while the area in use changes."""
        if not self.path:
            return ""
        try:
            if main:
                self._write(self.path, {"types": {t: {k: v for k, v in one.items() if k != "work"} for t, one in self.data.items()}})
            if side:   # after the lists: the note of a change of area goes only once they are written
                more = {"from": moving[0], "next": moving[1]} if moving else {}
                self._write(self.side, dict({"area": self.area, "others": {a: v for a, v in self.all.items() if a != self.area}}, **more))
            self.error = ""
        except OSError as e:
            self.error = "profiles not saved on the Pi (%s): they work until the next restart" % str(e)[:80]
        return self.error

    def set_area(self, name):
        """The sender streams to this area now: its values in use become the live ones, the last area's are kept.
        An area not seen before starts as a copy of the one in use. -> True when the area in use changed.
        Three files change (the values in use, the two profiles files): the areas file is written first with what is
        about to happen and last without it, so a start after a power cut in between ends the change (load)."""
        name = area_name(name)
        with self.lock:
            if name is None or name == self.area or not self.all:
                return False
            live = self._live()
            if name not in self.all:
                if len(self.all) >= AREA_MAX:
                    return False
                self.all[name] = self._copy(self.data, live)
            for t, one in self.data.items():
                one["work"] = dict(live[t])
            was, new = self.area, self.all[name]
            self.area = name
            self._save(main=False, moving=(was, new))
            self.types.put({t: one.pop("work") for t, one in new.items()})
            self._save()
            return True

    def _free(self, rows, want=None):
        """A name not in this list: the lowest free number, or `want`, else `want 2`, `want 3`... A list holds fewer
        than PROFILE_MAX names when this is asked, so one of the names tried is always free."""
        taken = {r["name"].lower() for r in rows}
        if want is None:
            return next(str(n) for n in range(1, PROFILE_MAX + 2) if str(n) not in taken)
        tries = [want] + [want[:PROFILE_NAME_MAX - len(str(n)) - 1] + " " + str(n) for n in range(2, PROFILE_MAX + 3)]
        return next(name for name in tries if name.lower() not in taken)

    def op(self, body, now=None):
        """One change asked by the page -> the refusal or None. {"type", "op": use | save | revert | reset | new |
        rename | copy | delete, "name", "to" (rename), "toType" / "toArea" (copy), "area"}; "name" left out = the
        profile in use, "area" left out = the area in use."""
        now = time.time() if now is None else now
        if not isinstance(body, dict) or body.get("type") not in TYPE_NAMES:
            return "profile.type: one of " + ", ".join(TYPE_NAMES)
        t, what = body["type"], body.get("op")
        if what not in ("use", "save", "revert", "reset", "new", "rename", "copy", "delete"):
            return "profile.op: use, save, revert, reset, new, rename, copy or delete"
        with self.lock:
            if not self.all:
                return "profiles are not loaded"
            area = body.get("area", self.area)
            if not isinstance(area, str) or area not in self.all:
                return "profile.area: one of " + ", ".join(self.all)
            one = self.all[area][t]
            rows = one["list"]
            name = body.get("name", None if what == "new" else one["active"])
            row = next((r for r in rows if r["name"] == name), None)
            if what != "new" and row is None:
                return "profile.name: no such profile for this type"
            if what in ("use", "revert", "reset"):
                if what == "revert":
                    row = next(r for r in rows if r["name"] == one["active"])
                if what == "reset":   # the values in use back to the defaults ("neutral": true = to no effect at all);
                    if body.get("neutral") is True:   # the saved profiles stay as they are
                        values = tv_colour.neutral_type()
                    else:
                        with self.types.lock:
                            values = dict(self.types.today[t])
                else:
                    values = row["values"]
                err = self._set_work(area, t, values)
                if what != "reset" and one["active"] != row["name"]:
                    one["active"] = row["name"]
                    err = self._save() or err
                elif area != self.area:
                    err = self._save() or err
                return err or None
            elif what == "save":
                row["values"], row["saved"], one["active"] = self._work(area, t), now, row["name"]
            elif what == "new":
                if len(rows) >= PROFILE_MAX:
                    return "profile: at most %d for one type" % PROFILE_MAX
                new = self._free(rows) if name is None else profile_name(name)
                if new is None:
                    return "profile.name: 1 to %d letters" % PROFILE_NAME_MAX
                if any(r["name"].lower() == new.lower() for r in rows):
                    return "profile.name: this type already has a profile with that name"
                rows.append({"name": new, "values": self._work(area, t), "saved": now})
                one["active"] = new
            elif what == "rename":
                new = profile_name(body.get("to"))
                if new is None:
                    return "profile.to: 1 to %d letters" % PROFILE_NAME_MAX
                if any(r is not row and r["name"].lower() == new.lower() for r in rows):
                    return "profile.to: this type already has a profile with that name"
                if one["active"] == row["name"]:
                    one["active"] = new
                row["name"] = new
            elif what == "copy":
                if "toType" not in body and "toArea" not in body:
                    return "profile.toType / profile.toArea: where the copy goes"
                to, to_area = body.get("toType", t), body.get("toArea", area)
                if to not in TYPE_NAMES:
                    return "profile.toType: one of " + ", ".join(TYPE_NAMES)
                if not isinstance(to_area, str) or to_area not in self.all:
                    return "profile.toArea: one of " + ", ".join(self.all)
                there = self.all[to_area][to]["list"]
                if len(there) >= PROFILE_MAX:
                    return "profile: at most %d for one type" % PROFILE_MAX
                want = profile_name(body["as"]) if "as" in body else row["name"]   # "as": the copy's own name
                if want is None:
                    return "profile.as: 1 to %d letters" % PROFILE_NAME_MAX
                made = {"name": self._free(there, want), "values": dict(row["values"]), "saved": now}
                there.append(made)
                if body.get("use") is True:   # "add and use it now": the copy is the target's profile in use at once
                    self.all[to_area][to]["active"] = made["name"]
                    err = self._set_work(to_area, to, made["values"])
                    return self._save() or err or None
            else:   # delete
                if len(rows) < 2:
                    return "profile: the last profile of a type stays"
                if one["active"] == row["name"]:
                    return "profile: this one is in use; use another one first"
                rows.remove(row)
            return self._save() or None

    def _state(self, area, live):
        out = {}
        for t, one in self.all[area].items():
            cur = next(r for r in one["list"] if r["name"] == one["active"])
            now = live[t] if area == self.area else one["work"]
            out[t] = {"active": one["active"], "changed": sorted(k for k in now if now[k] != cur["values"].get(k)),
                      "list": [{"name": r["name"], "saved": r["saved"]} for r in one["list"]]}
        return out

    def state(self):
        """For the page, the area in use: each type's profile in use, whether the values in use differ from it, and
        the list."""
        with self.lock:
            return self._state(self.area, self._live()) if self.all else {}

    def areas(self):
        """For the page: the area in use, every area kept, and each one's state and values in use."""
        with self.lock:
            live = self._live()   # under the lock: never one area's values under another's name
            return {"inUse": self.area, "list": list(self.all),
                    "profiles": {a: self._state(a, live) for a in self.all},
                    "values": {a: {t: dict(live[t] if a == self.area else one["work"]) for t, one in v.items()}
                               for a, v in self.all.items()}}


def tv_set_area(name, base=None):
    """The TV app streams to the entertainment area with this name: its own action hue-area on the bridge it is
    streaming to -> the refusal or ""."""
    base = base or TV_APP_URL
    try:   # the TV app's own page server
        st = json.load(urllib.request.urlopen(base + "/api/state", timeout=5))
        bridges = [b for b in ((st.get("hue") or {}).get("bridges") or []) if isinstance(b, dict)]
        b = next((x for x in bridges if x.get("streaming")), None)
        if b is None:
            return "the TV app is not streaming to a bridge now"
        a = next((x for x in b.get("areas") or [] if isinstance(x, dict) and x.get("name") == name), None)
        if a is None:
            return "the TV app's bridge has no area with that name"
        if b.get("areaId") == a.get("id"):
            return ""
        form = urllib.parse.urlencode({"action": "hue-area", "host": b.get("host", ""), "id": a.get("id", "")}).encode()
        raw = urllib.request.urlopen(urllib.request.Request(base + "/api/do", data=form, headers={"X-Ambient": "1"}), timeout=8).read()
    except Exception as e:
        return "the TV app did not answer (%s)" % str(e)[:80]
    try:   # the app took the call; only an answer that names an error is a no
        ans = json.loads(raw)
    except ValueError:
        ans = None
    return str(ans.get("error") or "")[:120] if isinstance(ans, dict) else ""


def area_switch_state(sender, areas, box_areas=()):
    """For the page: can the sender be told to change its area now, and why not; each area with its number of lights
    where the Sync Box told it."""
    lights = {a.get("name"): a.get("lights") for a in box_areas or () if isinstance(a, dict)}
    kind = sender.get("kind") if sender.get("streaming") else None
    why = "" if kind in ("syncbox", "tv") else ("nobody is streaming now" if kind is None else "this sender cannot be told to change its area")
    return {"can": not why, "why": why, "sender": kind, "area": sender.get("area") if kind else None,
            "areas": [{"name": a, "lights": lights.get(a)} for a in areas]}


def switch_area(name):
    """PUT /box {"area": name}: the current sender streams to that area -> the refusal or None. The profiles follow
    by themselves, once the stream arrives in the new area (area_loop)."""
    if area_name(name) is None:
        return "area: the name of an entertainment area"
    s = MEASURE.sender()
    kind = s.get("kind") if s.get("streaming") else None
    if kind is None:
        return "area: nobody is streaming now, so there is no sender to tell"
    if s.get("area") == name:
        return None
    if kind == "syncbox":
        return ("area: " + e) if (e := SYNCBOX.set_area(name)) else None
    if kind == "tv":
        return ("area: " + e) if (e := tv_set_area(name)) else None
    return "area: this sender cannot be told to change its area"


def area_follow(box, now=None):
    """The profiles' area in use = the area the stream goes to now (no stream: it stays). -> True when it changed."""
    d, _age = MEASURE._read(MEASURE.frame or FRAME_FILE, time.time() if now is None else now)   # not sender(): that counts frames
    return box.profiles.set_area(d.get("area")) if d else False


def area_loop(box, every=1.0):
    while True:
        try:   # one look at where the stream goes
            area_follow(box)
        except Exception as e:   # never a dead thread: the area in use just stays
            print("area follow: " + str(e)[:120], file=sys.stderr, flush=True)
        time.sleep(every)


def load_saved(box, box_file, types_file, today_file, profiles_file):
    """What a start reads, in this order: the switches, each type's values in use, then the profiles (they are
    checked against the values in use) -> the lines to print about files that could not be used."""
    box.path = box_file
    box.load()
    box.types.path, box.types.today_path = types_file, today_file
    box.types.load()
    box.profiles.path = profiles_file
    box.profiles.load()
    return [what + ": " + err for what, err in (("colour types", box.types.error), ("colour profiles", box.profiles.error)) if err]


def default_params():
    return {"syncTypes": dict(SYNC_TYPES_DEFAULT), "briSync": False, "appAsSent": False}


def merge_params(cur, body):
    """A PUT body laid over the current params -> (new params, error or None). Partial bodies are fine; an unknown
    key or a bad value refuses the whole body (nothing is applied). A key of OLD_KEYS is dropped, whatever its value."""
    if not isinstance(body, dict):
        return None, "body: a JSON object"
    new = {"syncTypes": {**SYNC_TYPES_DEFAULT, **(cur.get("syncTypes") or {})}, "briSync": bool(cur.get("briSync", False)),
           "appAsSent": bool(cur.get("appAsSent", False))}
    for k, v in body.items():
        if k in OLD_KEYS:
            continue
        if k == "briSync":   # owner 2026-12-12: the Philips lights' brightness follows the boards' (box model)
            if not isinstance(v, bool):
                return None, "briSync: true or false"
            new["briSync"] = v
        elif k == "appAsSent":   # owner 2026-12-19: the TV app's own stream goes out as the app sent it (see app_sends)
            if not isinstance(v, bool):
                return None, "appAsSent: true or false"
            new["appAsSent"] = v
        elif k == "syncTypes":
            if not isinstance(v, dict) or any(t not in SYNC_TYPES or not isinstance(x, bool) for t, x in v.items()):
                return None, "syncTypes: {type: true/false}, types " + ", ".join(SYNC_TYPES)
            new["syncTypes"].update(v)
        else:
            return None, str(k) + ": unknown"
    return new, None


class Box:
    """The kept params (the types' switches, briSync), the types' values and the cost of applying the formula."""

    def __init__(self, path=None):
        self.path = path
        self.lock = threading.Lock()
        self.params = default_params()
        self.cost_avg_us, self.cost_max_us, self.frames = 0.0, 0.0, 0
        self.saved_error = ""
        self.rec_path, self.rec_file, self.rec_bytes, self.rec_note = None, None, 0, ""
        self.rec_lock = threading.Lock()
        self.types = Types()
        self.profiles = Profiles(self.types)
        if path:
            self.load()

    def load(self):
        try:
            with open(self.path) as f:
                new, err = merge_params(default_params(), json.load(f))
            if err is None:
                self.params = new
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

    def put(self, body):
        """Applies a PUT body; returns the refusal or None. Only a real change of the kept params is written to disk
        (an older TV app's body of old keys changes nothing and writes nothing)."""
        rec = None
        if isinstance(body, dict) and "record" in body:
            body = dict(body)
            rec = body.pop("record")
            if not isinstance(rec, bool):
                return "record: true or false"
        if isinstance(body, dict) and "forArea" in body:   # the page: "this is meant for the area I showed"
            body = dict(body)
            if body.pop("forArea") != self.profiles.area:   # the stream moved meanwhile: nothing of it is done
                return "the area in use is %s now: nothing was changed, look again" % self.profiles.area
        if isinstance(body, dict) and "area" in body:   # 2026-12-19: tell the sender to stream to another area
            body = dict(body)
            err = switch_area(body.pop("area"))
            if err:
                return err   # the sender was not told: nothing else of this request is done
        if isinstance(body, dict) and "profile" in body:   # 2026-12-19: one change to a type's saved profiles
            body = dict(body)
            ops = body.pop("profile")   # one change, or a few in a row (the page's undo): the first refusal ends it
            for one in ops if isinstance(ops, list) and 0 < len(ops) <= 4 else [ops]:
                err = self.profiles.op(one)
                if err:
                    return err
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
            new, err = merge_params(self.params, body)
            if err:
                return err
            if tvals:
                err = self.types.put(tvals)
                if err:   # in use, but not on the disk: the page must say so
                    if new != self.params:
                        self.params = new
                        self.save()
                    return err
            if new != self.params:
                self.params = new
                self.save()
        return self.record(rec) if rec is not None else None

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

    def status(self, strips, now=None):
        now = time.monotonic() if now is None else now
        with self.lock:
            params = json.loads(json.dumps(self.params))
        rows = []
        for st in strips:
            with st.lock:
                on = now - st.stream_at <= 2
                rows.append({"name": st.name, "board": st.board[0], "streaming": on,
                             "fpsIn": st.rate_in.fps(now) if on else 0.0, "fpsOut": st.rate_out.fps(now) if on else 0.0,
                             "in": [list(p) for p in st.points[:st.seen]],
                             "out": [list(p) for p in (st.out or st.points)[:st.seen]]})
        areas = self.profiles.areas()   # one look: the area in use and the values in use belong together
        with self.types.lock:
            sync = {**SYNC_TYPES_DEFAULT, **(params.get("syncTypes") or {})}
            types = {t: dict(v, on=bool(sync.get(t, True))) for t, v in (areas["values"].get(areas["inUse"]) or self.types.values).items()}
            today = {t: dict(v, on=True) for t, v in self.types.today.items()}
            terr = self.types.error
        return {"params": params, "types": types, "typesToday": today, "typesError": terr, "syncbox": SYNCBOX.snapshot(),
                "profiles": areas["profiles"].get(areas["inUse"], {}), "profilesError": self.profiles.error, "areas": areas,
                "status": {"streaming": any(r["streaming"] for r in rows),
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
    SDR / HDR...), the input, the sync mode and intensity, its brightness."""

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
        groups = (d.get("hue") or {}).get("groups")
        src = e.get("hdmiSource", "")
        spec = h.get("contentSpecs", "")
        return {"ok": True, "error": "", "at": time.time(),
                "contentSpecs": spec, "content": parse_specs(spec),
                "input": src, "inputName": (h.get(src) or {}).get("name", src),
                "inputs": {k: {"name": v.get("name", ""), "status": v.get("status", "")} for k, v in h.items() if k.startswith("input") and isinstance(v, dict)},
                "videoSyncSupported": h.get("videoSyncSupported"), "syncActive": e.get("syncActive"),
                "mode": e.get("mode", ""), "intensity": (e.get(e.get("mode", "")) or {}).get("intensity", ""),
                "brightness": e.get("brightness"), "hdmiActive": e.get("hdmiActive"),
                "name": dev.get("name", ""), "firmware": dev.get("firmwareVersion", ""),
                # the bridge's entertainment areas as the box lists them (2026-12-19: the area sheet shows the lights)
                "areas": [{"name": g.get("name", ""), "lights": g.get("numLights") if type(g.get("numLights")) is int else None}
                          for g in (groups.values() if isinstance(groups, dict) else []) if isinstance(g, dict)]}

    def snapshot(self):
        with self.lock:
            return dict(self.info)

    def call(self, method, path, body=None):
        """One call to the box's local API -> (the answer's object or None, what went wrong or "")."""
        t = self.token()
        if not t:
            return None, "no Sync Box token on the Pi"
        try:   # one request to the box
            req = urllib.request.Request(self.url + path, method=method, headers={"Authorization": "Bearer " + t},
                                         data=None if body is None else json.dumps(body).encode())
            if body is not None:
                req.add_header("Content-Type", "application/json")
            raw = urllib.request.urlopen(req, timeout=6, context=self._ctx).read()
        except Exception as e:
            return None, str(e)[:120]
        try:   # the box took the call; an answer that is no JSON (an empty one, "OK") is still a yes
            got = json.loads(raw)
        except ValueError:
            got = {}
        return (got if isinstance(got, dict) else {}), ""

    def set_area(self, name):
        """The box streams to the entertainment area with this name (its own list, GET /hue) -> the refusal or "".
        Owner 2026-12-19: this one change may be written to the box (a short cut of the light is fine)."""
        hue, err = self.call("GET", "/hue")
        if err or not isinstance(hue, dict):
            return "the Sync Box did not answer (%s)" % (err or "no list of areas")
        groups = hue.get("groups") if isinstance(hue.get("groups"), dict) else {}
        gid = next((g for g, v in groups.items() if isinstance(v, dict) and v.get("name") == name), None)
        if gid is None:
            return "the Sync Box has no area with that name"
        if hue.get("groupId") == gid:
            return ""
        _d, err = self.call("PUT", "/execution", {"hueTarget": gid})
        if err:   # firmware before the area moved to "execution"
            _d, err2 = self.call("PUT", "/hue", {"groupId": gid})
            if err2:
                return "the Sync Box refused the area (%s)" % err
        return ""

    def loop(self):
        while True:
            new = self.read_once()
            with self.lock:
                if new["ok"] or not self.info.get("ok"):
                    self.info = new
                else:   # keep the last good reading, mark it stale
                    self.info = dict(self.info, ok=False, error=new["error"])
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


# The priority every frame to a board carries (owner 2026-12-18): a board shows one sender at a time and decides by
# this number, 0 the best, 20 the last (the boards' firmware FrameOwner.h). The TV app sends 5 with its picture and 20
# with the black it sends while the picture is withheld; this program sends 10, so the Sync Box colours get the strips
# when the TV app has no picture and give them back at its first picture. It travels in the DDP header's optional
# 4-byte timecode (flag 0x10): 'P', n, ~n, 'R'. Firmware before this skips the timecode.
FRAME_PRIO = 10


def ddp_header(seq, w16, n, prio=FRAME_PRIO):
    """The DDP header of one whole frame of n data bytes: version 1 + PUSH + timecode, sequence, data type (0x0C =
    16-bit RGB, 0x01 = 8-bit), output 1, offset 0, length, then the priority in the timecode."""
    return bytes([0x51, seq, 0x0C if w16 else 0x01, 0x01, 0, 0, 0, 0, (n >> 8) & 0xFF, n & 0xFF,
                  0x50, prio, prio ^ 0xFF, 0x52])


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
        hdr = ddp_header(self.seq, w16, len(px))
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
        hdr = ddp_header(self.seq, w16, len(px))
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


TV_SPEC = {"spec": None, "version": None, "at": None, "key": None}   # "at": time.monotonic() of the TV app's last good answer
TV_SPEC_HOLD_S = 6.0   # the TV app's spec is dropped this long after its last good answer
TV_SPEC_URL = "http://%s:8573/api/colour-pipeline" % TV_IP
TV_APP_URL = "http://%s:8573" % TV_IP   # the TV app's own page server (state, actions)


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
APL_URL = "http://%s:8573/api/tv-picture/probe?shm=0x77b4&n=1" % TV_IP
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


_APP_SENDS = [-1e9, False]


def app_sends(now=None):
    """True while the stream coming in is the TV app's own (the sender's address in diyHue's last frame, looked at
    twice a second). 2026-12-19, owner's trial "the same data on every path": with the switch appAsSent on, that
    stream is not given the TV colour settings a second time (the app has already applied its own), so the Philips
    lights and our strips get the numbers the app sent; the Sync Box's stream keeps the settings. Off (default):
    as before, every sender gets them."""
    t = time.monotonic() if now is None else now
    if t - _APP_SENDS[0] >= 0.5:
        d, _age = Measure._read(MEASURE.frame or FRAME_FILE, time.time())
        _APP_SENDS[0], _APP_SENDS[1] = t, bool(d) and Measure.kind(d.get("ip")) == "tv"
    return _APP_SENDS[1]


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
    if BOX.params.get("appAsSent") and app_sends(now):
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


def read_box_frame(meta, path=None, now=None):
    """diyHue's last box frame (FRAME_FILE, written five times a second while a stream runs) -> ({channel: [r, g, b]
    0..255 with fractions}, its age in seconds), or (None, None) when there is none that can be read.
    meta: the caller's dict, it gets "area" and "channels" [(channel, light name, segment)] in the frame's own order."""
    try:
        path = path or FRAME_FILE
        age = (time.time() if now is None else now) - os.stat(path).st_mtime
        with open(path) as f:
            d = json.load(f)
        if d.get("colorspace") != "rgb":
            return None, None
        ch, order = {}, []
        for c in d["channels"]:
            rgb = [min(255.0, max(0.0, float(x) / 257.0)) for x in c["raw16"][:3]]
            if len(rgb) == 3 and all(x == x for x in rgb):
                ch[int(c["ch"])] = rgb
                order.append((int(c["ch"]), c.get("light"), c.get("seg")))
        meta.update(area=d.get("area"), channels=order)
        return ch, max(0.0, age)
    except Exception:
        return None, None


def place_of(x, z):
    """A channel's position in its area -> the number of its place in PLACES (0..7), or None for the very middle."""
    col = 0 if x <= -PLACE_EDGE else 2 if x >= PLACE_EDGE else 1
    row = 0 if z >= PLACE_EDGE else 2 if z <= -PLACE_EDGE else 1
    return {(0, 0): 0, (1, 0): 1, (2, 0): 2, (2, 1): 3, (2, 2): 4, (1, 2): 5, (0, 2): 6, (0, 1): 7}.get((col, row))


AREAS_READER = r"""
import json, sys, yaml
L = getattr(yaml, "CSafeLoader", yaml.SafeLoader)
groups = yaml.load(open(sys.argv[1]), Loader=L) or {}
lights = yaml.load(open(sys.argv[2]), Loader=L) or {}
out = {}
for g in groups.values():
    if isinstance(g, dict) and g.get("type") == "Entertainment":
        rows = []
        for lid, spots in (g.get("locations") or {}).items():
            name = (lights.get(lid) or lights.get(str(lid)) or {}).get("name")
            for seg, p in enumerate(spots or []):
                rows.append([name, seg, float(p.get("x", 0)), float(p.get("z", 0))])
        out[str(g.get("name"))] = rows
print(json.dumps(out))
"""
AREAS_READ_TIMEOUT_S = 20.0   # the reader process is given up after this


class AreaPlaces:
    """Where each channel of an entertainment area sits: {(light name, segment): place number}, from diyHue's own
    saved areas (GROUPS_FILE, LIGHTS_FILE), read only. Nothing waits for it: when one of the two files changed, a
    process of its own reads them (so this service's threads never spend time on it) and the answer is used from
    the next request on; until then the last known places are given (none the first time)."""

    def __init__(self):
        self.lock = threading.Lock()
        self.key, self.areas, self.busy = None, {}, None

    def of(self, area, wait=False):
        try:
            key = (os.stat(GROUPS_FILE).st_mtime_ns, os.stat(LIGHTS_FILE).st_mtime_ns)
        except OSError:
            return {}
        with self.lock:
            if key != self.key and self.busy is None:
                self.busy = threading.Thread(target=self.read, args=(key,), daemon=True)
                self.busy.start()
            busy = self.busy
        if wait and busy is not None:   # the tests only
            busy.join()
        with self.lock:
            return self.areas.get(area) or {}

    def read(self, key):
        areas = {}
        try:
            import subprocess
            r = subprocess.run([sys.executable, "-c", AREAS_READER, GROUPS_FILE, LIGHTS_FILE], capture_output=True,
                               timeout=AREAS_READ_TIMEOUT_S, text=True)
            for area, rows in json.loads(r.stdout).items():
                places = {}
                for name, seg, x, z in rows:
                    n = place_of(x, z)
                    if name is not None and n is not None:
                        places[(name, seg)] = n
                areas[area] = places
        except Exception:
            areas = {}   # unreadable: no places, so the page shows no colours and says so; read again at the next change
        with self.lock:
            self.key, self.areas, self.busy = key, areas, None


AREA_PLACES = AreaPlaces()


class Measure:
    """The page's top tiles "Sender" and "Area", and its card "Philips lights" (2026-12-19).

    Who streams and into which area: from diyHue's last box frame (FRAME_FILE, five a second while a stream runs).
    The Philips lights' colours before and after the TV colour settings, and how many frames a second go to the
    real bridge: from diyHue's last forwarded frame (FORWARD_FILE), only while the switch "Measure the Philips
    lights" is on. The switch is this program's flag file (MEASURE_FLAG): diyHue looks for it five times a second
    and keeps the extra numbers only while it is there. Off (and at every start): no file, nothing extra on a frame.
    Nothing here is on a frame path: both files are read when somebody asks GET /box."""
    FRESH_S = 2.0

    def __init__(self, flag=None, frame=None, forward=None):
        self.flag, self.frame, self.forward = flag, frame, forward
        self.on = False
        self.lock = threading.Lock()
        self._in, self._out = [None, 0.0, 0.0], [None, 0.0, 0.0]   # the count, its time, frames a second

    def set(self, on):
        """The switch; returns the refusal or None."""
        path = self.flag or MEASURE_FLAG
        try:
            if on:
                with open(path, "w"):
                    pass
            elif os.path.exists(path):
                os.remove(path)
        except OSError as e:
            return "measure: " + str(e)
        self.on = bool(on)
        return None

    @staticmethod
    def _rate(slot, count, t):
        """Frames a second from two readings of a counter at least 0.9 s apart; a counter that starts again (diyHue's
        own restarts every minute) keeps the last rate until the next pair."""
        if not isinstance(count, (int, float)) or isinstance(count, bool):
            return 0.0
        if slot[0] is None or t - slot[1] > 5.0 or t < slot[1]:   # the first reading, or the last one is too old
            slot[0], slot[1], slot[2] = count, t, 0.0
        elif count < slot[0]:
            slot[0], slot[1] = count, t
        elif t - slot[1] >= 0.9:
            slot[2] = round((count - slot[0]) / (t - slot[1]), 1)
            slot[0], slot[1] = count, t
        return slot[2]

    @staticmethod
    def _read(path, now):
        try:
            age = now - os.stat(path).st_mtime
            if age > Measure.FRESH_S:
                return None, age
            with open(path) as f:
                d = json.load(f)
            return (d if isinstance(d, dict) else None), max(0.0, age)
        except (OSError, ValueError):
            return None, None

    @staticmethod
    def kind(ip, owner=""):
        """Who it is by its address: the Sync Box, the TV app, or somebody else."""
        if ip and ip == urllib.parse.urlsplit(SYNCBOX_URL).hostname:
            return "syncbox"
        if ip and ip == TV_IP:
            return "tv"
        return "other"

    def sender(self, now=None):
        now = time.time() if now is None else now
        d, _age = self._read(self.frame or FRAME_FILE, now)
        try:
            fwd = now - os.stat(self.forward or FORWARD_FILE).st_mtime <= self.FRESH_S
        except OSError:
            fwd = False
        if d is None:
            with self.lock:
                self._in[0] = None
            return {"streaming": False, "forward": fwd}
        with self.lock:
            fps = self._rate(self._in, d.get("frames"), d.get("t") or now)
        ch = d.get("channels") if isinstance(d.get("channels"), list) else []
        ip, owner = d.get("ip"), str(d.get("owner") or "")
        return {"streaming": True, "forward": fwd, "area": d.get("area"), "owner": owner, "ip": ip,
                "kind": self.kind(ip, owner), "fps": fps, "points": len(ch),
                "lights": len({c.get("light") for c in ch if isinstance(c, dict)})}

    def philips(self, now=None):
        """None while the switch is off. On: {"live", "area", "ip", "fpsOut", "processed", "channels": [{"ch",
        "in", "out"}]} (colours 0..255 with one decimal; "in" is None until diyHue has seen the switch)."""
        if not self.on:
            return None
        now = time.time() if now is None else now
        d, _age = self._read(self.forward or FORWARD_FILE, now)
        if d is None:
            with self.lock:
                self._out[0] = None
            return {"live": False, "channels": []}
        m = d.get("measure") if isinstance(d.get("measure"), dict) else {}
        with self.lock:
            fps = self._rate(self._out, m.get("sent"), d.get("t") or now)
        rows = []
        for c in d.get("channels") or []:
            try:
                out = [round(min(255.0, max(0.0, float(x) / 257.0)), 1) for x in c[1:4]]
                inn = [round(min(255.0, max(0.0, float(x) / 257.0)), 1) for x in c[4:7]] if len(c) >= 7 else None
                rows.append({"ch": int(c[0]), "in": inn, "out": out})
            except (TypeError, ValueError, IndexError):
                continue
        return {"live": True, "area": m.get("area"), "ip": m.get("ip"), "fpsOut": fps,
                "processed": bool(d.get("processed")), "channels": rows}


MEASURE = Measure()


def prep_live(prep, ty, t, now=None):
    """The preview of the type playing now shows the live lift, as the lights do."""
    f, now = LIFT_FOLLOW, time.monotonic() if now is None else now
    if ty.get("apl") and t == tv_type_gate(now) and f.target is not None and f.at is not None and now - f.at <= APL_HOLD_S:
        prep.lift, prep.gain = f.target, f.gain_target
        return True
    return False


def preview(box, t, now=None):
    """The page's 8 colours for one type, with the very code the lights use: for each of the eight places the box
    reads on the picture, the colour as it arrived from the box ("box", untouched) and as that type's values send it
    on ("lights"). The first channel of the frame that sits at a place stands for it (channels at one place carry
    the same colour). One of our own strips: its own brightness in the area; a Philips light: the forward's channel
    of that place and the Philips lights' general brightness."""
    if t not in TYPE_NAMES:
        return None
    on = bool({**SYNC_TYPES_DEFAULT, **(box.params.get("syncTypes") or {})}.get(t, True))
    base = tv_spec(now) or TV_SPEC["spec"] or NEUTRAL_SPEC
    r1 = lambda c: [round(x, 1) for x in c]
    out = {"type": t, "on": on, "live": False, "ageS": None, "area": None, "places": None}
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
    meta = {}
    ch, age = read_box_frame(meta)
    if ch:
        where = AREA_PLACES.of(meta.get("area"))
        own = {st.name: st for st in STRIPS}
        places = [{"name": name, "box": None, "lights": None} for name, _ in PLACES]
        for cid, light, seg in meta.get("channels") or []:
            n = where.get((light, seg))
            if n is None or places[n]["box"] is not None:
                continue
            c = ch[cid]
            if light in own:
                eq = own[light].eq_now
                sent = tv_colour.run(prep, c[0], c[1], c[2]) if on else c
                sent = [v * eq for v in sent] if eq < 1.0 else sent
            else:
                sent = tv_colour.run(prep, c[0], c[1], c[2], PLACES[n][1], k) if on else tv_colour.as_sent(c[0], c[1], c[2], k)
            places[n].update(box=r1(c), lights=r1(sent))
        out.update(places=places, area=meta.get("area"), ageS=round(age, 1), live=age <= PREVIEW_LIVE_S)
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
            st["sender"] = MEASURE.sender()     # 2026-12-19: who streams, into which area
            st["areaSwitch"] = area_switch_state(st["sender"], st["areas"]["list"], st["syncbox"].get("areas"))
            st["measure"] = MEASURE.on          # the switch "Measure the Philips lights" (off at every start)
            st["philips"] = MEASURE.philips()   # None while the switch is off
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
            if isinstance(body, dict) and "measure" in body:   # 2026-12-19: kept in memory only, like "record"
                on = body.pop("measure")
                if not isinstance(on, bool):
                    self.reply(400, {"error": "measure: true or false"})
                    return
                err = MEASURE.set(on)
                if err:
                    self.reply(500, {"error": err})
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
    for line in load_saved(BOX, BOX_FILE, TYPES_FILE, TYPES_TODAY_FILE, PROFILES_FILE):
        print(line, file=sys.stderr, flush=True)
    for st in STRIPS:
        threading.Thread(target=udp_loop, args=(st,), daemon=True).start()
        srv = ThreadingHTTPServer(("127.0.0.1", st.port), make_handler(st))
        threading.Thread(target=srv.serve_forever, daemon=True).start()
    MEASURE.set(False)   # a flag file left by the last run: measuring is off at every start
    threading.Thread(target=SYNCBOX.loop, daemon=True).start()
    threading.Thread(target=leds16_loop, daemon=True).start()
    threading.Thread(target=tv_spec_loop, daemon=True).start()
    threading.Thread(target=board_bri_loop, daemon=True).start()
    threading.Thread(target=LIFT_FOLLOW.loop, daemon=True).start()
    threading.Thread(target=area_loop, args=(BOX,), daemon=True).start()
    try:
        start_box_server(BOX, STRIPS, read_token())
    except OSError as e:      # the port is taken: the strips still work, only the box params are out of reach
        print("box endpoint off: " + str(e), file=sys.stderr)
    while True:
        time.sleep(3600)
