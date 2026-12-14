"""Evolution of a few gauges over months: one median a day, kept for the figures.

The gauges are listed in config/trend_gauges.csv (channel, label, status channels and their good values).
Only minutes where the gauge says it is measuring are used.

Run:  python3 -m suai.gaugetrend seed --archive data/trend/link --data /var/lib/suai
      python3 -m suai.gaugetrend daily --data /var/lib/suai          (adds the last days from the minute store)
"""
import argparse
import pathlib
import sqlite3
import time

import numpy as np

from . import leakwatch
from .store import Store

MIN_MINUTES = 60          # valid minutes a day needs to give a median


def load(path="config/trend_gauges.csv"):
    rows = [l.rstrip("\n").split(";") for l in open(path) if l.strip() and not l.startswith("#")]
    return [dict(zip(rows[0], r)) for r in rows[1:]]


def open_db(data):
    con = sqlite3.connect(str(pathlib.Path(data) / "gaugetrend.sqlite"), timeout=30)
    con.execute("CREATE TABLE IF NOT EXISTS daily(channel TEXT, day INTEGER, median REAL, lo REAL, hi REAL, minutes INTEGER, PRIMARY KEY(channel, day))")
    return con


def daily_medians(t, names, mean, gauges):
    """{channel: [(day, median, lowest, highest, minutes)]} from per-minute columns; statuses must read their good value."""
    out = {}
    t = np.asarray(t, float)
    for g in gauges:
        if g["channel"] not in names:
            continue
        y = np.asarray(mean[:, names.index(g["channel"])], float)
        ok = np.isfinite(y) & (y > 0)
        for st, good in ((g["status"], g["ok"]), (g["sensor"], g["on"])):
            if st and st in names:
                ok &= np.round(mean[:, names.index(st)]) == float(good)
        days = (t // 86400).astype(int)
        rows = []
        for d in np.unique(days[ok]):
            v = y[ok & (days == d)]
            if len(v) >= MIN_MINUTES:
                rows.append((int(d), float(np.median(v)), float(v.min()), float(v.max()), int(len(v))))
        out[g["channel"]] = rows
    return out


def save(con, found):
    n = 0
    for ch, rows in found.items():
        con.executemany("INSERT OR REPLACE INTO daily VALUES (?,?,?,?,?,?)", [(ch,) + r for r in rows])
        n += len(rows)
    con.commit()
    return n


def series(con, channel, day0, day1):
    return con.execute("SELECT day, median, lo, hi FROM daily WHERE channel=? AND day>=? AND day<=? ORDER BY day", (channel, day0, day1)).fetchall()


def channels(gauges):
    return [c for g in gauges for c in (g["channel"], g["status"], g["sensor"]) if c]


def seed(args):
    gauges = load(args.config)
    t, names, mean, _, _ = leakwatch.load_archives(args.archive)
    print("%d daily medians stored" % save(open_db(args.data), daily_medians(t, names, mean, gauges)))


def daily(args):
    gauges = load(args.config)
    now = time.time()
    m = Store(args.data).read_minutes(channels(gauges), now - args.days * 86400, now)
    today = int(now // 86400)
    found = daily_medians(m["t"], channels(gauges), m["mean"], gauges) if len(m["t"]) else {}
    found = {ch: [r for r in rows if r[0] < today] for ch, rows in found.items()}        # today is not over
    print("%d daily medians stored" % save(open_db(args.data), found))


def main():
    p = argparse.ArgumentParser(prog="suai.gaugetrend")
    sub = p.add_subparsers(dest="cmd", required=True)
    for name, f in (("seed", seed), ("daily", daily)):
        x = sub.add_parser(name)
        x.add_argument("--data", default="/var/lib/suai")
        x.add_argument("--config", default="config/trend_gauges.csv")
        x.add_argument("--days", type=float, default=4)
        x.add_argument("--archive", nargs="+")
        x.set_defaults(func=f)
    a = p.parse_args()
    a.func(a)


if __name__ == "__main__":
    main()
