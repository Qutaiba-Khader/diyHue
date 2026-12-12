#!/usr/bin/env python3
"""The TV app's own per-colour processing, for the Pi (no dependencies).

Port of tv/service/ColourPipeline.cs (docs/COLOUR-PIPELINE.md): what the TV app does to a light's colour after the
sampling and before the sending, set by the TV's own HDR flag and the app's settings. The parameters come from the
TV app: GET http://<tv>:8099/api/colour-pipeline (JSON, "version" moves whenever any of them does).

    spec = json.load(urlopen("http://192.168.1.130:8099/api/colour-pipeline"))
    r, g, b = apply([r, g, b], spec)        # 0..255 values with fractions in and out

Not in it: brightness (the boards do it), capture / sampling (the box does it), smoothing over time.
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


def _colour(r, g, b, p):
    """Colour depth (per colour), contrast around mid grey, white (temperature gains); gamutFit keeps the hue."""
    c = p["contrastPct"] / 100.0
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


def apply(rgb, spec):
    """rgb: three values 0..255 (fractions fine); spec: the TV's /api/colour-pipeline JSON. -> (r, g, b) 0..255.
    HDR decoding is PQ (HDR10) only ("transfer": "pq"); HLG is decoded as PQ too, as the TV app does today."""
    r, g, b = (float(v) for v in rgb[:3])
    if spec["hdrDecode"]["on"]:
        r, g, b = _decode(r, g, b, spec["hdrDecode"]["refNits"], spec["hdrDecode"]["knee"])
    elif spec["hdrBoost"]["on"]:
        r, g, b = _boost(r, g, b, spec["hdrBoost"])
    return _colour(r, g, b, spec["colour"])
