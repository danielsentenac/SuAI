#!/usr/bin/env python3
"""Print the state changes of valve-status channels from extracted trend data.

usage: valve_timeline.py FOLDER START END [REGEX]     (dates YYYY-MM-DD, UTC)
Status codes (Vacuum Supervisor app): 0 moving, 1 opened, 2 closed, 3 comm error; +4 = same with a KO flag.
"""
import datetime as dt
import glob
import re
import sys

import numpy as np

EPOCH = dt.datetime(1980, 1, 6)
MAXCH = 40
CODE = {0: "moving", 1: "OPEN", 2: "CLOSED", 3: "comm-err", 4: "moving(KO)", 5: "OPEN(KO)", 6: "CLOSED(KO)", 7: "comm-err(KO)"}


def gps(d):
    return (d - EPOCH).total_seconds() + 18


def when(g):
    return (EPOCH + dt.timedelta(seconds=float(g) - 18)).strftime("%d %b %H:%M")


def load(folder, g0, g1):
    files = [f for f in sorted(glob.glob(folder + "/trend_*.npz")) if g0 - 86400 < int(f.split("_")[-1][:-4]) < g1]
    names = [str(n) for n in np.load(files[0])["names"]]
    g = np.concatenate([np.load(f)["gps"] for f in files])
    lo = np.concatenate([np.load(f)["vmin"] for f in files])
    hi = np.concatenate([np.load(f)["vmax"] for f in files])
    sel = (g >= g0) & (g < g1)
    return names, g[sel], lo[sel], hi[sel]


def changes(g, lo, hi):
    """List of (gps, state) at each change; a minute where min != max counts as the new (max-side) state."""
    out, prev = [], None
    for t, a, b in zip(g, lo, hi):
        if not np.isfinite(a):
            state = None
        else:
            state = int(round(b if prev is None or int(round(a)) == prev else a))
        if state != prev:
            out.append((t, state))
            prev = state
    return out


def main():
    folder, start, end = sys.argv[1], sys.argv[2], sys.argv[3]
    rx = re.compile(sys.argv[4]) if len(sys.argv) > 4 else None
    g0, g1 = gps(dt.datetime.fromisoformat(start)), gps(dt.datetime.fromisoformat(end))
    names, g, lo, hi = load(folder, g0, g1)
    for k, n in enumerate(names):
        if rx and not rx.search(n):
            continue
        ch = changes(g, lo[:, k], hi[:, k])
        # merge very short excursions (< 3 min) into a count
        line, last = [], "start"
        for i, (t, s) in enumerate(ch):
            dur = (ch[i + 1][0] - t) if i + 1 < len(ch) else (g[-1] - t)
            if s is None and dur < 3600:
                continue  # short data gap: ignore
            if s == last:
                continue  # same state as before the gap
            last = s
            line.append("%s %s" % (when(t), "no data" if s is None else CODE.get(s, str(s))))
        if len(line) > MAXCH:
            line = line[:MAXCH // 2] + ["... %d more changes ..." % (len(line) - MAXCH)] + line[-MAXCH // 2:]
        print("%-32s %s" % (n, " | ".join(line)))


if __name__ == "__main__":
    main()
