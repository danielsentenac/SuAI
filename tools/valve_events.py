#!/usr/bin/env python3
"""List real valve state changes from extracted trend data, for masking RGA/gauge training data.

usage: valve_events.py FOLDER START END [--csv OUT]      (dates YYYY-MM-DD, UTC)

A change is reported only when a valve settles in a different stable state (a minute where min == max and the
code is not 0). Short status-0 periods that return to the same state are PLC glitches and are ignored.
Codes are printed raw: for most valves 1 = open, 2 = closed (Vacuum Supervisor app, VALVE_STATUS_STRING).
"""
import datetime as dt
import glob
import sys

import numpy as np

EPOCH = dt.datetime(1980, 1, 6)


def gps(d):
    return (d - EPOCH).total_seconds() + 18


def utc(g):
    return EPOCH + dt.timedelta(seconds=float(g) - 18)


def events(folder, start, end):
    g0, g1 = gps(dt.datetime.fromisoformat(start)), gps(dt.datetime.fromisoformat(end))
    files = [f for f in sorted(glob.glob(folder + "/trend_*.npz")) if g0 - 86400 < int(f.split("_")[-1][:-4]) < g1]
    names = [str(n) for n in np.load(files[0])["names"]]
    g = np.concatenate([np.load(f)["gps"] for f in files])
    lo = np.concatenate([np.load(f)["vmin"] for f in files])
    hi = np.concatenate([np.load(f)["vmax"] for f in files])
    sel = (g >= g0) & (g < g1)
    g, lo, hi = g[sel], lo[sel], hi[sel]
    out = []
    for k, n in enumerate(names):
        stable = np.isfinite(lo[:, k]) & (lo[:, k] == hi[:, k]) & (lo[:, k] != 0)
        gs, vs = g[stable], lo[stable, k].astype(int)
        for i in np.flatnonzero(np.diff(vs) != 0):
            out.append((gs[i], gs[i + 1], n, int(vs[i]), int(vs[i + 1])))  # last minute in old state, first in new
    out.sort()
    return names, out


def main():
    names, ev = events(sys.argv[1], sys.argv[2], sys.argv[3])
    print("%d valve channels, %d state changes" % (len(names), len(ev)))
    for a, b, n, x, y in ev:
        print("%s  %-34s %d -> %d   (settled after %d min)" % (utc(b).strftime("%Y-%m-%d %H:%M"), n, x, y, round((b - a) / 60)))
    if "--csv" in sys.argv:
        with open(sys.argv[sys.argv.index("--csv") + 1], "w") as f:
            f.write("last_old_utc,first_new_utc,channel,from,to\n")
            for a, b, n, x, y in ev:
                f.write("%s,%s,%s,%d,%d\n" % (utc(a).isoformat(), utc(b).isoformat(), n, x, y))


if __name__ == "__main__":
    main()
