#!/usr/bin/env python3
"""Find, for each differential-pressure sensor, the size from which a dip or a peak is significant.

Method: an excursion is the pressure leaving its level of the previous hour, downwards (dip) or upwards (peak).
Nobody goes through the doors at night, so excursions seen at night are noise (wind, air handling). For each
sensor and each direction the threshold is the smallest size that leaves at most RATE night excursions per week.
What then remains in working hours is counted as the yield of that threshold.

usage: train_cleanroom.py --data STORE --start YYYY-MM-DD --end YYYY-MM-DD [--out config/cleanroom_thresholds.csv]
"""
import argparse
import calendar
import pathlib
import sys
import time

import numpy as np

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))
from suai import cleanwatch as cw  # noqa: E402
from suai.store import Store  # noqa: E402

NIGHT = (21, 4)            # UTC hours from 21:00 to 04:00: 22:00 to 05:00 local in winter
WORK = (7, 17)             # UTC, Monday to Friday
RATE = 1.0                 # night excursions per week that are accepted
GRID = np.r_[np.arange(5, 60, 1), np.arange(60, 150, 5), np.arange(150, 501, 25)]


def runs(flag, t):
    return [float(t[a]) for a, b in cw._runs(flag, t)]


def is_night(ts):
    h = time.gmtime(ts).tm_hour
    return h >= NIGHT[0] or h < NIGHT[1]


def is_work(ts):
    g = time.gmtime(ts)
    return g.tm_wday < 5 and WORK[0] <= g.tm_hour < WORK[1]


def train(t, mean, lo, hi):
    lev = cw.level(t, mean)
    down, up = lev - lo, hi - lev
    nights = len({int((x + 3 * 3600) // 86400) for x in t[np.isfinite(lev)] if is_night(x)})
    out = {}
    for name, dev in (("dip", down), ("peak", up)):
        chosen = None
        for size in GRID:
            with np.errstate(invalid="ignore"):
                starts = runs(dev > size, t)
            night = sum(is_night(x) for x in starts)
            if night * 7.0 / max(nights, 1) <= RATE:
                chosen = (float(size), night, sum(is_work(x) for x in starts), len(starts))
                break
        out[name] = chosen
    return out, nights


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--data", required=True)
    ap.add_argument("--start", required=True)
    ap.add_argument("--end", required=True)
    ap.add_argument("--config", default="config/cleanrooms.csv")
    ap.add_argument("--out", default="config/cleanroom_thresholds.csv")
    a = ap.parse_args()
    t0, t1 = (calendar.timegm(time.strptime(x, "%Y-%m-%d")) for x in (a.start, a.end))
    rooms = cw.load_rooms(a.config)
    names = [r["deltap"] for r in rooms]
    m = Store(a.data).read_minutes(names, t0, t1)
    t = np.asarray(m["t"], float)
    lines = ["# Size (Pa) from which a dip or a peak of the differential pressure is significant, per sensor.",
             "# Trained by tools/train_cleanroom.py on %s to %s: smallest size leaving at most %g night excursion per week." % (a.start, a.end, RATE),
             "sensor;dip_pa;peak_pa"]
    print("%-22s %-5s %9s %14s %14s %8s" % ("sensor", "", "threshold", "left at night", "working hours", "all"))
    for k, n in enumerate(names):
        got, nights = train(t, m["mean"][:, k] * cw.KPA, m["min"][:, k] * cw.KPA, m["max"][:, k] * cw.KPA)
        for kind in ("dip", "peak"):
            g = got[kind]
            print("%-22s %-5s %9s %14s %14s %8s" % ((n, kind) + (("%.0f Pa" % g[0], "%d in %d nights" % (g[1], nights), g[2], g[3]) if g else ("none", "", "", ""))))
        lines.append("%s;%s;%s" % (n, "%.0f" % got["dip"][0] if got["dip"] else "", "%.0f" % got["peak"][0] if got["peak"] else ""))
    pathlib.Path(a.out).write_text("\n".join(lines) + "\n")
    print("written", a.out)


if __name__ == "__main__":
    main()
