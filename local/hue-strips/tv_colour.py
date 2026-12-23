#!/usr/bin/env python3
"""The TV app's own per-colour processing, for the Pi (no dependencies).

Port of tv/service/ColourPipeline.cs (docs/COLOUR-PIPELINE.md): what the TV app does to a light's colour after the
sampling and before the sending, set by the TV's own HDR flag and the app's settings. The parameters come from the
TV app: GET http://<tv>:8573/api/colour-pipeline (JSON, "version" moves whenever any of them does).

    spec = json.load(urlopen("http://192.168.1.130:8573/api/colour-pipeline"))
    r, g, b = apply([r, g, b], spec)        # 0..255 values with fractions in and out

Not in it: brightness (the boards do it), capture / sampling (the box does it), smoothing over time.

2026-12-13, colours for each type: hue-strips adds the playing content type's own values to the spec as spec["type"]
(colour strength, eight colours with strength and lean, warmth, keep white, brightness, faint light off, each
Philips light). prepare(spec) turns a spec into ready numbers once, run(prep, r, g, b) is the frame path: no file,
no network, no dictionary building per colour. The files hdr-colour-gamma and hdr-xbox.json are no longer read:
their numbers became the types' starting values (colour strength; red / orange / skin).
Parity with the C# code: tools/pi/test_tv_colour.py against tools/pi/tv_colour_vectors.json (made by the C# tests).
"""
import math

SCHEMA = 1

_M1, _M2 = 2610.0 / 16384, 2523.0 / 4096 * 128
_C1, _C2, _C3 = 3424.0 / 4096, 2413.0 / 4096 * 32, 2392.0 / 4096 * 32


def _build_pq():
    t = []
    for i in range(1025):
        q = math.pow(i / 1024.0, 1 / _M2)
        t.append(10000 * math.pow(max(q - _C1, 0) / (_C2 - _C3 * q), 1 / _M1))
    return t


_PQ = _build_pq()   # PQ code 0..1 in 1024 steps -> nits (the C# table, built the same way)


def _nits(e):
    e = min(1.0, max(0.0, e)) * 1024
    i = int(e)
    if i >= 1024:
        return _PQ[1024]
    return _PQ[i] + (_PQ[i + 1] - _PQ[i]) * (e - i)


def _enc(l):
    return 255 * math.pow(min(1.0, max(0.0, l)), 1 / 2.2)


def _decode(r, g, b, ref_nits, knee):
    """HDR decoding: BT.709 R'G'B' -> Y'CbCr -> BT.2020 R'G'B' (PQ) -> nits / ref -> BT.709 linear -> roll-off -> 1/2.2."""
    y709 = 0.2126 * r + 0.7152 * g + 0.0722 * b
    Y, U, V = y709 / 255, (b - y709) / 255 / 1.8556, (r - y709) / 255 / 1.5748
    R, G, B = Y + 1.4746 * V, Y - 0.16455 * U - 0.57135 * V, Y + 1.8814 * U
    lr, lg, lb = _nits(R) / ref_nits, _nits(G) / ref_nits, _nits(B) / ref_nits
    r7 = max(0.0, 1.6605 * lr - 0.5876 * lg - 0.0728 * lb)
    g7 = max(0.0, -0.1246 * lr + 1.1329 * lg - 0.0083 * lb)
    b7 = max(0.0, -0.0182 * lr - 0.1006 * lg + 1.1187 * lb)
    m = max(r7, g7, b7)
    if m > knee:
        k = (knee + (1 - knee) * (1 - math.exp(-(m - knee) / (1 - knee)))) / m
        r7, g7, b7 = r7 * k, g7 * k, b7 * k
    return _enc(r7), _enc(g7), _enc(b7)


_ANCHORS = (0, 30, 60, 120, 180, 240, 300, 360)


def _hue_weight(r, g, b, mx, mn, hue7):
    d = mx - mn
    if mx == r:
        h = (g - b) / d
    elif mx == g:
        h = (b - r) / d + 2
    else:
        h = (r - g) / d + 4
    if h < 0:
        h += 6
    deg = h * 60
    i = 0
    while i < 6 and deg >= _ANCHORS[i + 1]:
        i += 1
    f = (deg - _ANCHORS[i]) / (_ANCHORS[i + 1] - _ANCHORS[i])
    return hue7[i] * (1 - f) + hue7[(i + 1) % 7] * f


def _clamp(v, lo, hi):
    return lo if v < lo else hi if v > hi else v


def _boost(r, g, b, p):
    """HDR boost: each channel 255 (v/255)^(10/strength), then away from its BT.709 grey by sat % (vibrance, hue7)."""
    k = 10.0 / max(10, p["strengthX10"])
    r, g, b = (255 * math.pow(_clamp(v, 0, 255) / 255, k) for v in (r, g, b))
    mx, mn = max(r, g, b), min(r, g, b)
    if mx <= 0 or mx == mn:
        return r, g, b
    s = (mx - mn) / mx
    f = 1 + (p["satX100"] / 100.0 - 1) * ((1 - s) if p["vibrance"] else 1)
    f *= _hue_weight(r, g, b, mx, mn, p["hue7"]) / 100.0
    y = 0.2126 * r + 0.7152 * g + 0.0722 * b
    return tuple(_clamp(y + (v - y) * f, 0, 255) for v in (r, g, b))


def _fit(r, g, b):
    """A colour with a channel past 0..255: pulled toward its own grey just far enough that every channel fits."""
    mx, mn = max(r, g, b), min(r, g, b)
    if mx <= 255 and mn >= 0:
        return r, g, b
    y = _clamp(0.2126 * r + 0.7152 * g + 0.0722 * b, 0, 255)
    s = 1.0
    if mx > 255:
        s = min(s, (255 - y) / (mx - y))
    if mn < 0:
        s = min(s, (0 - y) / (mn - y))
    return y + (r - y) * s, y + (g - y) * s, y + (b - y) * s


def _colour(r, g, b, p, gn=None):
    """Colour depth (per colour), contrast around mid grey, white (temperature gains); gamutFit keeps the hue.
    gn: the white gains to use in place of the spec's own (the type's warmth, the white kept)."""
    c = p["contrastPct"] / 100.0
    if gn is None:
        gn = p["gains"]
    d7 = p["depth7"]
    per = len(d7) == 7 and any(v != 100 for v in d7)
    if p["depthPct"] != 100 or per:
        y = 0.2126 * r + 0.7152 * g + 0.0722 * b
        mx, mn = max(r, g, b), min(r, g, b)
        d = p["depthPct"] / 100.0
        if per and mx > mn:
            d *= _hue_weight(r, g, b, mx, mn, d7) / 100.0
        if d > 1 and y > mn:
            d = min(d, y / (y - mn))
        if p["gamutFit"] and d > 1 and mx > y:
            d = min(d, (255 - y) / (mx - y))
        r, g, b = (max(0.0, y + (v - y) * d) for v in (r, g, b))
        hi = max(r, g, b)
        if hi > 255:
            k = 255 / hi
            r, g, b = r * k, g * k, b * k

    def lvl(v):
        x = v / 255.0
        return (x - 0.5) * c + 0.5 if c >= 1 or x >= 0.5 else x

    if p["gamutFit"]:
        x0, x1, x2 = _fit(lvl(r) * gn[0] * 255, lvl(g) * gn[1] * 255, lvl(b) * gn[2] * 255)
        return _clamp(x0, 0, 255), _clamp(x1, 0, 255), _clamp(x2, 0, 255)
    return tuple(255 * _clamp(lvl(v) * gn[i], 0, 1) for i, v in enumerate((r, g, b)))


# ---- colours for each type (2026-12-13) ------------------------------------------------------------------------
# One content type's own values, all whole numbers except keepWhite: name -> (lowest, highest, neutral).
#   rich        colour strength in % (100 = as sent): each colour over its strongest channel to the power rich/100;
#               under 100 the weaker channels move toward the strongest in a straight line (0 would be grey)
#   <colour>    the strength of one colour in % (100 = no change, higher = purer, same maths), eight colours
#   l_<colour>  the lean of one colour in degrees of hue (0 = none, below 0 toward its left neighbour)
#   warm        the white in kelvin (6500 = no change, lower = warmer); keepWhite: white stays as the box sends it
#   bri         this type's brightness in % (on top of the general brightness)
#   dark        faint light off: a colour whose strongest channel is at or under it goes black; it fades in up to
#               twice the number (no flicker at the edge). 0 = off. On the box's own 0-255 scale.
#   lift        faint colours raised (2026-12-13, the box sends Xbox HDR far too dark): the strongest channel m becomes
#               255 * (m/255)^(lift/100), the colour kept. 100 = as sent, 61 = the TV app's own HDR curve. The very
#               dark end (LIFT_FROM..LIFT_FULL) eases in, so black stays black and nothing jumps there.
#   apl         the lift follows the TV (owner 2026-12-13): the strips' mean is brought to this % of the TV's own live
#               picture level; hue-strips sets the lift live (LiftFollow). 0 = off: the fixed "lift" above.
#   order       how the curve ("lift") and the TV's level ("apl") work together (owner 2026-12-13): 0 = the level sets
#               the curve's own strength; 1 = the curve first, then the level as a brightness gain over it, so the
#               strips' mean is the level; 2 = the level first, then the curve over it (stronger). hue-strips sets
#               the gain live (P.gain).
#   white       full white's brightness in % (owner 2026-12-13: the box sends white at full, three LEDs beside a red's
#               one). Strong white comes down to this, faint white hardly, a colour not at all; between white and
#               colour it eases over, so there is no edge. 100 = off.
#   b_<light>   one Philips light's brightness in % (the forward to the Hue bridge only)
COLOURS = ("red", "orange", "skin", "yellow", "green", "cyan", "blue", "purple")
HUE_AT = (("red", 0), ("orange", 30), ("yellow", 60), ("green", 120), ("cyan", 180), ("blue", 240), ("purple", 290))
LIGHTS = ("ls", "rs", "top", "bot", "bl", "br")
TYPE_KEYS = {"rich": (50, 300, 100), "warm": (3000, 8000, 6500), "bri": (0, 200, 100), "dark": (0, 40, 0),
             "lift": (30, 100, 100), "apl": (0, 200, 0), "order": (0, 2, 0),
             "white": (10, 100, 100)}
# colourfulness ((max-min)/max): white up to the first, a colour from the second, a straight line between (2026-12-23;
# before: 0.12 - 0.45 with an S curve, which also dimmed skin, cream, pink and pale blue)
WHITE_ALL, WHITE_NONE = 0.09, 0.22
_MID_LEAD = 0.3   # colour strength: the middle channel's own gentler power applies in full from this lead (_HG_LOW)
LIFT_FROM, LIFT_FULL = 4.0, 30.0   # of 255: no lift at or under the first, all of it from the second
TYPE_KEYS.update({c: (0, 300, 100) for c in COLOURS})
TYPE_KEYS.update({"l_" + c: (-30, 30, 0) for c in COLOURS})
TYPE_KEYS.update({"b_" + l: (0, 200, 100) for l in LIGHTS})
SKIN_HUE, SKIN_WIDTH = 22.0, 18.0   # the skin colour: this hue +- this many degrees, and only pale colours (below)
_WP_FULL = 0.35   # colourfulness ((max-min)/max) at which the white shift applies in full (keepWhite)
_HG_LOW = 1.1     # the colour strength for a colour whose 2nd channel is strong (orange, yellow keep their green)


def neutral_type():
    t = {k: v[2] for k, v in TYPE_KEYS.items()}
    t["keepWhite"] = True
    return t


def _whole(v):
    """A whole number from a JSON value, or None: no bool, no text, no NaN / infinity."""
    if isinstance(v, bool) or not isinstance(v, (int, float)) or v != v or v in (float("inf"), float("-inf")):
        return None
    return int(round(v))


def clean_type(raw, base=None):
    """Any value -> a complete, valid type: `base` (or the neutral type) with every usable value of `raw` laid over
    it, each clamped to its range. Unknown names, text, NaN and the like are left out: never an error."""
    out = dict(base) if isinstance(base, dict) else neutral_type()
    for k, (lo, hi, dflt) in TYPE_KEYS.items():
        v = _whole(out.get(k))
        out[k] = dflt if v is None else min(hi, max(lo, v))
    out["keepWhite"] = out.get("keepWhite") is not False
    if isinstance(raw, dict):
        for k, v in raw.items():
            if k == "keepWhite":
                if isinstance(v, bool):
                    out[k] = v
            elif k in TYPE_KEYS:
                n = _whole(v)
                if n is not None:
                    out[k] = min(TYPE_KEYS[k][1], max(TYPE_KEYS[k][0], n))
    return out


def _kelvin_rgb(kelvin):
    """Tanner Helland's black-body fit (the TV app's ColourAdjust.Rgb)."""
    t = kelvin / 100.0
    if t <= 66:
        r, g = 255.0, 99.4708025861 * math.log(t) - 161.1195681661
    else:
        r, g = 329.698727446 * math.pow(t - 60, -0.1332047592), 288.1221695283 * math.pow(t - 60, -0.0755148492)
    b = 255.0 if t >= 66 else 0.0 if t <= 19 else 138.5177312231 * math.log(t - 10) - 305.0447927307
    return [max(1.0, min(255.0, v)) for v in (r, g, b)]


def kelvin_gains(kelvin):
    """The white of a temperature as three gains, relative to 6500 K (= no change), the brightest channel kept at 1
    (the TV app's ColourAdjust.Gains)."""
    a, w = _kelvin_rgb(kelvin), _kelvin_rgb(6500)
    g = [a[i] / w[i] for i in range(3)]
    m = max(g)
    return [v / m for v in g]


class Prep:
    """A spec made ready for the frame path (prepare)."""
    __slots__ = ("boost", "rich", "k", "k_low", "plain", "c", "hue", "q", "lean", "skin_q", "skin_l", "col", "gains", "wp", "dark", "bri",
                 "chan", "lift", "gain", "white")


def prepare(spec):
    """spec (the TV app's formula, with or without "type") -> Prep. Everything that needs a file, a table or a
    check is done here, once per change. A spec without "type": the TV app's formula alone, its own white."""
    P = Prep()
    P.boost = spec["hdrBoost"] if spec["hdrBoost"]["on"] else None
    c = spec["colour"]
    _colour(200.0, 100.0, 50.0, c)   # a colour block that cannot be used is refused here, not on a frame
    P.col = c
    ty = spec.get("type")
    if isinstance(ty, dict):
        t = clean_type(ty)
        P.gains = kelvin_gains(t["warm"])
        P.wp = bool(t["keepWhite"]) and any(x != 1 for x in P.gains)
    else:
        t = neutral_type()
        P.gains = [float(x) for x in c["gains"]]
        P.wp = any(x != 1 for x in P.gains)
    if len(P.gains) != 3 or not all(0.0 < x <= 4.0 for x in P.gains):
        raise ValueError("white gains")
    d7 = c["depth7"]
    P.c = c["contrastPct"] / 100.0
    P.plain = bool(c["gamutFit"]) and c["depthPct"] == 100 and not (len(d7) == 7 and any(v != 100 for v in d7))
    P.k = t["rich"] / 100.0
    P.k_low = min(P.k, _HG_LOW)
    P.rich = P.k != 1.0
    P.hue = any(t[n] != 100 or t["l_" + n] != 0 for n in COLOURS)
    stops = [(deg, t[n] / 100.0, float(t["l_" + n])) for n, deg in HUE_AT] + [(360, t["red"] / 100.0, float(t["l_red"]))]
    P.q, P.lean = [], []
    for deg in range(362):   # one entry per degree (the stops sit on whole degrees), read with a blend in between
        d = min(deg, 360)
        i = 0
        while i < len(stops) - 2 and d >= stops[i + 1][0]:
            i += 1
        f = (d - stops[i][0]) / (stops[i + 1][0] - stops[i][0])
        P.q.append(stops[i][1] + (stops[i + 1][1] - stops[i][1]) * f)   # this form: two equal neighbours give
        P.lean.append(stops[i][2] + (stops[i + 1][2] - stops[i][2]) * f)   # exactly their value, 100 stays 100
    P.skin_q, P.skin_l = t["skin"] / 100.0, float(t["l_skin"])
    P.dark = float(t["dark"])
    P.bri = t["bri"] / 100.0
    P.lift = t["lift"] / 100.0
    P.gain = 1.0
    P.white = 100.0 / t["white"] - 1.0   # 0 = off
    ch = ty.get("chan") if isinstance(ty, dict) else None
    P.chan = []
    if isinstance(ch, list):   # the forward's channels: each one's own brightness (hue-strips fills it in)
        for v in ch:
            n = _whole(v)
            P.chan.append(1.0 if n is None else min(200, max(0, n)) / 100.0)
    return P


def _hue_deg(r, g, b, m, d):
    if m == r:
        h = (g - b) / d
        if h < 0:
            h += 6
    elif m == g:
        h = (b - r) / d + 2
    else:
        h = (r - g) / d + 4
    h *= 60
    return h if h < 360 else 0.0


def _own(P, r, g, b, m, mn):
    """The colour's own strength and lean, by its hue (blended between the two nearest colours; the skin colour
    takes over on pale orange). Strength: the two weaker channels over the strongest to the power, as the colour
    strength does. Lean: the hue turned, brightness and colourfulness kept."""
    d = m - mn
    s = d / m
    h = _hue_deg(r, g, b, m, d)
    i = int(h)
    f = h - i
    q = P.q[i] + (P.q[i + 1] - P.q[i]) * f
    w = 1 - abs(h - SKIN_HUE) / SKIN_WIDTH
    if w > 0 and 0.1 < s < 0.6:
        w *= min(1.0, (0.6 - s) / 0.2) * min(1.0, (s - 0.1) / 0.1)
        q += (P.skin_q - q) * w
    if q != 1.0:
        if q > 1.0:
            r = r if r == m or r <= 0 else m * (r / m) ** q
            g = g if g == m or g <= 0 else m * (g / m) ** q
            b = b if b == m or b <= 0 else m * (b / m) ** q
        else:   # weaker: toward the strongest channel in a straight line (a power under 1 jumps next to a pure colour)
            r, g, b = m - (m - r) * q, m - (m - g) * q, m - (m - b) * q
        mn = min(r, g, b)
        d = m - mn
        if d <= 0:
            return r, g, b
        s = d / m
        h = _hue_deg(r, g, b, m, d)
        i = int(h)
        f = h - i
    turn = P.lean[i] + (P.lean[i + 1] - P.lean[i]) * f
    w = 1 - abs(h - SKIN_HUE) / SKIN_WIDTH
    if w > 0 and 0.1 < s < 0.6:
        w *= min(1.0, (0.6 - s) / 0.2) * min(1.0, (s - 0.1) / 0.1)
        turn += (P.skin_l - turn) * w
    if turn:
        h = ((h + turn) % 360) / 60
        x = h + 5
        if x >= 6: x -= 6
        r = m - d * max(0.0, min(x, 4 - x, 1.0))
        x = h + 3
        if x >= 6: x -= 6
        g = m - d * max(0.0, min(x, 4 - x, 1.0))
        x = h + 1
        if x >= 6: x -= 6
        b = m - d * max(0.0, min(x, 4 - x, 1.0))
    return r, g, b


def raised(m, lift, gain):
    """The strongest channel m (0-255) after the curve and then the gain. A gain over 1 bends toward 255 and never
    cuts there; under 1 it never goes under what was sent. The dark end eases in as in lifted()."""
    if m <= LIFT_FROM:
        return m
    c = min(m, 255.0) if lift >= 1.0 else 255.0 * math.pow(min(m, 255.0) / 255.0, lift)
    if gain > 1.0:
        room = 255.0 - c
        y = c + room * (1.0 - math.exp(-c * (gain - 1.0) / room)) if room > 1e-6 else 255.0
    else:
        y = max(c * gain, min(m, 255.0))
    return m + (y - m) * min(1.0, (m - LIFT_FROM) / (LIFT_FULL - LIFT_FROM))


def lifted(m, lift):
    """The strongest channel m (0-255) after the lift: the same curve run() uses."""
    if lift >= 1.0 or m <= LIFT_FROM:
        return m
    w = min(1.0, (m - LIFT_FROM) / (LIFT_FULL - LIFT_FROM))
    return m * (1.0 + (math.pow(min(m, 255.0) / 255.0, lift - 1.0) - 1.0) * w)


def run(P, r, g, b, light=None, k=1.0):
    """One colour through a prepared spec. 0..255 with fractions in and out. light: the forward's channel number (its
    own brightness), k: a brightness factor from outside (the Philips lights' general one). All the brightness
    factors are taken together and a colour past full is brought down as a whole (the hue stays).
    Never out of 0..255 and never NaN: a result that is, goes out as the colour came in (times k)."""
    r0, g0, b0 = r, g, b
    m0 = max(r, g, b)
    f = P.bri * k
    if light is not None and 0 <= light < len(P.chan):
        f *= P.chan[light]
    if P.dark:
        if m0 <= P.dark:
            return 0.0, 0.0, 0.0
        if m0 < 2 * P.dark:
            f *= (m0 - P.dark) / P.dark
    pale = 0.0   # 1 = white, 0 = a colour
    if P.white and m0 > 0:
        pale = min(1.0, max(0.0, (WHITE_NONE - (m0 - min(r, g, b)) / m0) / (WHITE_NONE - WHITE_ALL)))
    if P.gain != 1.0 and m0 > LIFT_FROM:
        u = raised(m0, P.lift, P.gain) / m0
        r, g, b = r * u, g * u, b * u
    elif P.lift < 1.0 and m0 > LIFT_FROM:   # the Philips lights too since 2026-12-13 evening (owner); before: our strips only
        w = min(1.0, (m0 - LIFT_FROM) / (LIFT_FULL - LIFT_FROM))
        x = min(m0, 255.0) / 255.0
        u = 1.0 + (math.pow(x, P.lift - 1.0) - 1.0) * w
        r, g, b = r * u, g * u, b * u
    if P.boost is not None:
        r, g, b = _boost(r, g, b, P.boost)
    if P.rich:
        m = max(r, g, b)
        if m > 0:
            # the weakest channel takes the full power; the middle one only on a pure colour, easing to _HG_LOW
            # when it is strong (2nd channel 25 % -> 45 % of the top): an orange keeps its green, a red stays pure
            kk = P.k
            if kk < 1.0:   # weaker: toward the strongest channel in a straight line (no jump next to a pure colour)
                r, g, b = m - (m - r) * kk, m - (m - g) * kk, m - (m - b) * kk
                m = 0
        if m > 0:
            if r <= g:   # lo, mid: the weakest and the middle channel (equal ones in r, g, b order)
                if g <= b:
                    lo, mid = r, g
                    which = 0
                elif r <= b:
                    lo, mid = r, b
                    which = 1
                else:
                    lo, mid = b, r
                    which = 2
            elif r <= b:
                lo, mid = g, r
                which = 3
            elif g <= b:
                lo, mid = g, b
                which = 4
            else:
                lo, mid = b, g
                which = 5
            t = (mid / m - 0.25) / 0.20
            t = 0.0 if t < 0.0 else 1.0 if t > 1.0 else t
            if t > 0.0 and m > lo:   # 2026-12-23: two equal weaker channels take the same power (a pink no longer jumps)
                lead = (mid - lo) / ((m - lo) * _MID_LEAD)
                if lead < 1.0:
                    t *= lead
            k_mid = kk + (P.k_low - kk) * t
            lo = m * (lo / m) ** kk if lo > 0 else 0.0
            mid = m * (mid / m) ** k_mid if mid > 0 else 0.0
            if which == 0:
                r, g = lo, mid
            elif which == 1:
                r, b = lo, mid
            elif which == 2:
                b, r = lo, mid
            elif which == 3:
                g, r = lo, mid
            elif which == 4:
                g, b = lo, mid
            else:
                b, g = lo, mid
    if P.hue:
        m = max(r, g, b)
        mn = min(r, g, b)
        if m > mn:
            r, g, b = _own(P, r, g, b, m, mn)
    g0, g1, g2 = P.gains
    if P.wp:   # white stays the box's own white; the white shift reaches a colour in proportion to how coloured it is
        m = max(r, g, b)
        t = (m - min(r, g, b)) / m / _WP_FULL if m > 0 else 0.0
        if t < 1.0:
            g0, g1, g2 = 1 + (g0 - 1) * t, 1 + (g1 - 1) * t, 1 + (g2 - 1) * t
    if P.plain:   # the usual case, _colour written out: no colour depth, contrast, the white, gamutFit
        c = P.c
        r /= 255.0
        g /= 255.0
        b /= 255.0
        if c >= 1 or r >= 0.5:   # (also at 100 %: the very sums _colour does, so the result is the same to the bit)
            r = (r - 0.5) * c + 0.5
        if c >= 1 or g >= 0.5:
            g = (g - 0.5) * c + 0.5
        if c >= 1 or b >= 0.5:
            b = (b - 0.5) * c + 0.5
        r, g, b = r * g0 * 255, g * g1 * 255, b * g2 * 255
        if not (0 <= r <= 255 and 0 <= g <= 255 and 0 <= b <= 255):
            r, g, b = _fit(r, g, b)
            r, g, b = _clamp(r, 0, 255), _clamp(g, 0, 255), _clamp(b, 0, 255)
    else:
        r, g, b = _colour(r, g, b, P.col, (g0, g1, g2))
    if pale:   # on the finished colour: 255 -> white %, faint stays, always rising
        f *= 1.0 - pale + pale / (1.0 + P.white * max(r, g, b) / 255.0)
    if f != 1.0:
        r, g, b = r * f, g * f, b * f
        m = max(r, g, b)
        if m > 255.0:
            r, g, b = min(255.0, r * 255.0 / m), min(255.0, g * 255.0 / m), min(255.0, b * 255.0 / m)
    if 0.0 <= r <= 255.0 and 0.0 <= g <= 255.0 and 0.0 <= b <= 255.0:
        return r, g, b
    return as_sent(r0, g0, b0, k)


def as_sent(r, g, b, k=1.0):
    """The colour as it came in, times the outside brightness factor (hue kept at full); black if it is no number."""
    if not (0.0 <= r <= 255.0 and 0.0 <= g <= 255.0 and 0.0 <= b <= 255.0):
        return 0.0, 0.0, 0.0
    if k != 1.0 and 0.0 < k < 100.0:
        r, g, b = r * k, g * k, b * k
        m = max(r, g, b)
        if m > 255.0:
            r, g, b = min(255.0, r * 255.0 / m), min(255.0, g * 255.0 / m), min(255.0, b * 255.0 / m)
    return r, g, b


_LAST = (None, None)   # the last spec object and its Prep (apply)


def prepared(spec):
    """prepare(spec), kept for as long as the caller passes the very same object (callers never change a spec in
    place: a new spec is a new object)."""
    global _LAST
    last = _LAST
    if last[0] is spec:
        return last[1]
    P = prepare(spec)
    _LAST = (spec, P)
    return P


def apply(rgb, spec):
    """rgb: three values 0..255 (fractions fine); spec: the TV's /api/colour-pipeline JSON, with the playing type's
    values as spec["type"] when hue-strips hands it out. -> (r, g, b) 0..255.
    The Sync Box tone-maps HDR itself, so its colours are never PQ-decoded here (owner 2026-12-13)."""
    return run(prepared(spec), float(rgb[0]), float(rgb[1]), float(rgb[2]))
