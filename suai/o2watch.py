"""O2 sensors of the oxygen-deficiency safety system (Central, North End and West End buildings).

Report: alarms and system statuses of each building, the lowest reading of the period, the sensors whose
status differs from the others, and the ageing of each sensor: an electrochemical cell loses signal with
time, so its reading drifts down and away from its neighbours long before it fails.

Run:  python3 -m suai.o2watch seed --archive FOLDER [FOLDER ...] --data /var/lib/suai   (past days, from trend files)
      python3 -m suai.o2watch daily --data /var/lib/suai                                (yesterday, from the buffer)
      python3 -m suai.o2watch status --data /var/lib/suai
"""
import argparse
import csv
import pathlib
import sqlite3
import time

import numpy as np

from .store import Store

BUILDINGS = (("CB", "Central Building"), ("NE", "North End building"), ("WE", "West End building"))
SYSTEM = (("ALARM", "alarm"), ("GSS_ALRM_ST", "gas-system alarm"), ("GSS_FAIL_ST", "gas-system fault"), ("SIREN_ST", "siren"))
AIR = 20.9                    # % of oxygen in air
LOW = 19.5                    # % below which a reading is reported (the usual first alarm level)
DRIFT = -0.3                  # % of oxygen per year: a sensor losing more than this is reported as ageing
OFFSET = 0.6                  # % of oxygen away from the other sensors of the building: reported
MIN_DAYS, MIN_SPAN = 8, 60    # daily values, and days between the first and the last, needed to judge a drift
MIN_MINUTES = 240

SCHEMA = "CREATE TABLE IF NOT EXISTS daily(channel TEXT, day INTEGER, median REAL, PRIMARY KEY(channel, day));"


def load_sensors(path="config/o2_sensors.csv"):
    if not pathlib.Path(path).exists():
        return []
    return list(csv.DictReader((l for l in open(path) if not l.startswith("#")), delimiter=";"))


def channels(sensors):
    out = []
    for s in sensors:
        out += [s["channel"], s["channel"] + "_ST"]
    return out + ["VAC_%s_O2_%s" % (b, c) for b, _ in BUILDINGS for c, _ in SYSTEM]


def daily_medians(t, names, mean):
    """{channel: {day: median}} of per-minute values, for the days with enough minutes; zeros are a sensor that is off."""
    day = (np.asarray(t, float) // 86400).astype(int)
    out = {}
    for k, c in enumerate(names):
        y = mean[:, k]
        ok = np.isfinite(y) & (y > 1)
        out[c] = {int(d): float(np.median(y[ok & (day == d)])) for d in np.unique(day[ok]) if (ok & (day == d)).sum() >= MIN_MINUTES}
    return out


def drift(days, values):
    """Slope in % of oxygen per year (median of the pairwise slopes), or None when the history is too short."""
    days, values = np.asarray(days, float), np.asarray(values, float)
    if len(days) < MIN_DAYS or days.max() - days.min() < MIN_SPAN:
        return None
    i, j = np.triu_indices(len(days), 1)
    return float(np.median((values[j] - values[i]) / (days[j] - days[i])) * 365.25)


def open_db(data):
    con = sqlite3.connect(str(pathlib.Path(data) / "o2.sqlite"), timeout=30)
    con.executescript(SCHEMA)
    return con


def save(con, medians):
    n = 0
    for c, days in medians.items():
        for d, v in days.items():
            con.execute("INSERT OR REPLACE INTO daily VALUES (?,?,?)", (c, d, v))
            n += 1
    con.commit()
    return n


def ageing(con, sensors, last_day):
    """Per sensor: last daily value, drift per year (None if unknown), offset from the median of its building."""
    last = {}
    for s in sensors:
        rows = con.execute("SELECT day, median FROM daily WHERE channel=? AND day<=? ORDER BY day", (s["channel"], last_day)).fetchall()
        if rows:
            last[s["channel"]] = (rows[-1][1], drift([r[0] for r in rows], [r[1] for r in rows]), len(rows), rows[-1][0] - rows[0][0])
    out = []
    for s in sensors:
        if s["channel"] in last:
            v, slope, n, span = last[s["channel"]]
            peers = [last[x["channel"]][0] for x in sensors if x["station"] == s["station"] and x["channel"] in last]
            out.append(dict(s, value=v, drift=slope, days=n, span=span, offset=v - float(np.median(peers))))
    return out


def section(store, con, sensors, now, days):
    t0 = now - days * 86400
    names = channels(sensors)
    m = store.read_minutes(names, t0, now)
    t = np.asarray(m["t"], float)
    col = lambda c, key="mean": m[key][:, names.index(c)] if len(t) else np.array([])
    aged = {a["channel"]: a for a in ageing(con, sensors, int(now // 86400))}
    out = ["O2 SENSORS  (oxygen in air is %.1f %%; a reading below %.1f %% is reported)" % (AIR, LOW)]
    for code, title in BUILDINGS:
        mine = [s for s in sensors if s["station"] == code]
        if not mine:
            continue
        out.append("%s, %d sensors" % (title, len(mine)))
        states = []
        for c, label in SYSTEM:
            y = col("VAC_%s_O2_%s" % (code, c), "max")
            ok = np.isfinite(y)
            if not ok.any():
                states.append("%s: no data" % label)
            else:
                on = int((y[ok] != 0).sum())
                states.append("%s: %s" % (label, "none" if on == 0 else "ON %d min%s" % (on, ", still on (value %d)" % y[ok][-1] if y[ok][-1] != 0 else "")))
        out.append("  " + ";  ".join(states))
        lows, odd, codes = [], [], {}
        for s in mine:
            y, st = col(s["channel"], "min"), col(s["channel"] + "_ST", "max")
            ok = np.isfinite(y) & (y > 1)
            if ok.any():
                lows.append((float(y[ok].min()), s["sensor"], float(t[ok][np.argmin(y[ok])])))
            if np.isfinite(st).any():
                codes[s["sensor"]] = int(st[np.isfinite(st)][-1])
        if lows:
            v, name, when_ = min(lows)
            mean_all = np.nanmean([np.nanmean(np.where(col(s["channel"]) > 1, col(s["channel"]), np.nan)) for s in mine])
            out.append("  readings: mean %.1f %%, lowest %.1f %% (%s, %s UTC)%s" % (
                mean_all, v, name, time.strftime("%d %b %H:%M", time.gmtime(when_)), "   BELOW %.1f %%" % LOW if v < LOW else ""))
        else:
            out.append("  readings: no data")
        if codes:
            usual = max(set(codes.values()), key=list(codes.values()).count)
            odd = ["%s = %d" % (k, v) for k, v in codes.items() if v != usual]
            out.append("  sensor statuses: %d read %d%s" % (len(codes) - len(odd), usual, "; DIFFERENT: " + ", ".join(odd) if odd else ", none different"))
        old = []
        known = 0
        for s in mine:
            a = aged.get(s["channel"])
            if not a:
                continue
            known += a["drift"] is not None
            why = []
            if a["drift"] is not None and a["drift"] <= DRIFT:
                why.append("losing %.1f %% per year" % -a["drift"])
            if abs(a["offset"]) >= OFFSET:
                why.append("%+.1f %% from the other sensors" % a["offset"])
            if why:
                old.append("%s (%.1f %%): %s" % (s["sensor"], a["value"], ", ".join(why)))
        if not aged:
            out.append("  ageing: no history yet")
        else:
            out.append("  ageing: %s%s" % ("; ".join(old) if old else "no sensor drifting or away from the others",
                                           "" if known else "   (history too short to measure a drift)"))
    return "\n".join(out) + "\n"


def report_section(data, now, days, config="config/o2_sensors.csv"):
    sensors = load_sensors(config)
    if not sensors:
        return ""
    return section(Store(data), open_db(data), sensors, now, days)


def seed(args):
    from . import leakwatch
    sensors = load_sensors(args.config)
    t, names, mean, lo, hi = leakwatch.load_archives(args.archive)
    keep = [k for k, c in enumerate(names) if c in {s["channel"] for s in sensors}]
    n = save(open_db(args.data), daily_medians(t, [names[k] for k in keep], mean[:, keep]))
    print("%d daily values stored for %d sensors" % (n, len(keep)))


def daily(args):
    sensors = load_sensors(args.config)
    now = time.time()
    names = [s["channel"] for s in sensors]
    m = Store(args.data).read_minutes(names, (now // 86400 - args.days) * 86400, now // 86400 * 86400)
    n = save(open_db(args.data), daily_medians(m["t"], names, m["mean"])) if len(m["t"]) else 0
    print("%d daily values stored" % n)
    print(section(Store(args.data), open_db(args.data), sensors, now, args.days), end="")


def status(args):
    print(report_section(args.data, time.time(), 1, args.config), end="")


def main():
    p = argparse.ArgumentParser(prog="suai.o2watch")
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("seed"); s.add_argument("--archive", required=True, nargs="+"); s.set_defaults(func=seed)
    d = sub.add_parser("daily"); d.add_argument("--days", type=int, default=2); d.set_defaults(func=daily)
    q = sub.add_parser("status"); q.set_defaults(func=status)
    for x in (s, d, q):
        x.add_argument("--data", default="/var/lib/suai")
        x.add_argument("--config", default="config/o2_sensors.csv")
    a = p.parse_args()
    a.func(a)


if __name__ == "__main__":
    main()
