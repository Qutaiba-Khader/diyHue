#!/usr/bin/env python3
"""Record and compare colours: the Hue Sync Box's (as they reach the middleman) against the TV app's own
(what it sends its boards over USB), so we can see what the box params should be. Stdlib only.

  record_compare.py record NAME [--seconds 60] [--tv 192.168.1.130] [--pi 127.0.0.1]
      Polls the TV (GET :8573/api/colors) and the middleman (GET :8098/box) about 20 times a second and writes
      one file per session: sessions/NAME-<time>.jsonl. Also switches the middleman's own full-rate recording
      (box-record.jsonl) on for the session. Play the same scene for each session (e.g. Xbox SDR, then HDR).
  record_compare.py compare FILE
      Per channel: average saturation and brightness of the box and of the TV app, and the difference.
"""
import argparse, json, os, sys, time, urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
BACK, WALL = "192.168.1.246", "192.168.1.245"
DARK = 8          # a colour whose brightest channel is under this is too dark to say anything about


def get(url, token=None, body=None, timeout=1.0):
    req = urllib.request.Request(url, method="PUT" if body is not None else "GET",
                                 data=json.dumps(body).encode() if body is not None else None,
                                 headers={"X-Box-Token": token} if token else {})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.load(r)


def sample(tv, box, t):
    """One line of a session: both sides' colours per board and channel (channels count from 1 on both sides)."""
    row = {"t": round(t, 3), "tv": {}, "box": {}}
    for b in (tv or {}).get("boards", []):
        row["tv"][b["board"]] = b["channels"]
    for s in ((box or {}).get("status") or {}).get("strips", []):
        if s.get("streaming"):
            row["box"][s["board"]] = {str(i + 1): c for i, c in enumerate(s["in"])}
    return row


def record(args):
    token = open(args.token_file).readline().strip()
    pi, tv = "http://%s:%d/box" % (args.pi, args.pi_port), "http://%s:8573/api/colors" % args.tv
    os.makedirs(args.out, exist_ok=True)
    path = os.path.join(args.out, "%s-%s.jsonl" % (args.name, time.strftime("%Y%m%d-%H%M%S")))
    get(pi, token, {"record": True})
    n = bad = 0
    end = time.time() + args.seconds
    try:
        with open(path, "w") as f:
            while time.time() < end:
                t0 = time.time()
                try:
                    f.write(json.dumps(sample(get(tv), get(pi, token), t0), separators=(",", ":")) + "\n")
                    n += 1
                except (OSError, ValueError):
                    bad += 1
                time.sleep(max(0.0, 0.05 - (time.time() - t0)))
    finally:
        get(pi, token, {"record": False})
    print("%s: %d samples (%d failed reads)" % (path, n, bad))


def sat_bri(c):
    m = max(c)
    return ((m - min(c)) / m if m else 0.0), m / 255.0


def compare_rows(rows):
    """-> {(board, channel): {"n", "box_sat", "tv_sat", "box_bri", "tv_bri"}} over the samples where both are lit."""
    acc = {}
    for r in rows:
        for board, chans in r.get("box", {}).items():
            for ch, bc in chans.items():
                tc = r.get("tv", {}).get(board, {}).get(ch)
                if tc is None or max(bc) < DARK or max(tc) < DARK:
                    continue
                a = acc.setdefault((board, ch), [0, 0.0, 0.0, 0.0, 0.0])
                (bs, bb), (ts, tb) = sat_bri(bc), sat_bri(tc)
                a[0] += 1; a[1] += bs; a[2] += ts; a[3] += bb; a[4] += tb
    return {k: {"n": a[0], "box_sat": a[1] / a[0], "tv_sat": a[2] / a[0], "box_bri": a[3] / a[0], "tv_bri": a[4] / a[0]}
            for k, a in acc.items()}


def compare(args):
    res = compare_rows(json.loads(l) for l in open(args.file) if l.strip())
    if not res:
        print("no sample where both the box and the TV app were lit on the same channel")
        return 1
    print("%-14s %-3s %6s | %8s %8s %8s | %8s %8s %8s" % ("board", "ch", "n", "box sat", "tv sat", "tv/box", "box bri", "tv bri", "tv/box"))
    tot = [0, 0.0, 0.0, 0.0, 0.0]
    for (board, ch), r in sorted(res.items(), key=lambda kv: (kv[0][0], int(kv[0][1]))):
        name = "backlight" if board == BACK else "wall" if board == WALL else board
        print("%-14s %-3s %6d | %7.0f%% %7.0f%% %8.2f | %7.0f%% %7.0f%% %8.2f" % (
            name, ch, r["n"], r["box_sat"] * 100, r["tv_sat"] * 100, r["tv_sat"] / max(r["box_sat"], 1e-6),
            r["box_bri"] * 100, r["tv_bri"] * 100, r["tv_bri"] / max(r["box_bri"], 1e-6)))
        for i, k in enumerate(("box_sat", "tv_sat", "box_bri", "tv_bri")):
            tot[i + 1] += r[k] * r["n"]
        tot[0] += r["n"]
    bs, ts, bb, tb = (v / tot[0] for v in tot[1:])
    print("all: saturation box %.0f%% / TV app %.0f%%; brightness box %.0f%% / TV app %.0f%%" % (bs * 100, ts * 100, bb * 100, tb * 100))
    print("to bring the box to the TV app here: saturation about %d %%, brightness about %d %%" % (
        round(100 * ts / max(bs, 1e-6)), min(100, round(100 * tb / max(bb, 1e-6)))))
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("record")
    r.add_argument("name")
    r.add_argument("--seconds", type=float, default=60)
    r.add_argument("--tv", default="192.168.1.130")
    r.add_argument("--pi", default="127.0.0.1")
    r.add_argument("--pi-port", type=int, default=8098)
    r.add_argument("--token-file", default=os.path.join(HERE, "box-token"))
    r.add_argument("--out", default=os.path.join(HERE, "sessions"))
    c = sub.add_parser("compare")
    c.add_argument("file")
    args = ap.parse_args(argv)
    return record(args) if args.cmd == "record" else compare(args)


if __name__ == "__main__":
    sys.exit(main() or 0)
