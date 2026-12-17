"""O2 sensors of the oxygen-deficiency safety system (Central, North End and West End buildings).

Report: alarms and system statuses of each building, the lowest reading of the period, the sensors whose
status differs from the others, and the ageing of each sensor: an electrochemical cell loses signal with
time, so its reading drifts down and away from its neighbours long before it fails.

Run:  python3 -m suai.o2watch seed --archive FOLDER [FOLDER ...] --data /var/lib/suai   (past days, from trend files)
      python3 -m suai.o2watch daily --data /var/lib/suai                                (yesterday, from the buffer)
      python3 -m suai.o2watch status --data /var/lib/suai
"""
import argparse
import calendar
import csv
import pathlib
import sqlite3
import time

import numpy as np

from .store import Store

BUILDINGS = (("CB", "Central Building"), ("NE", "North End building"), ("WE", "West End building"))
# GSS: Guardian System Security, per D. Sentenac (15 Dec 2026, not confirmed). The server configuration only says
# "Status" for these two channels and gives no table of values: a value other than 0 is reported with its number.
SYSTEM = (("ALARM", "alarm"), ("GSS_ALRM_ST", "GSS alarm status"), ("GSS_FAIL_ST", "GSS fail status"), ("SIREN_ST", "siren"))
AIR = 20.9                    # % of oxygen in air
LOW = 19.5                    # % below which a reading is reported (the usual first alarm level)
LIFE_DAYS = 548               # a sensor lasts about a year and a half
OLD = 0.8                     # fraction of that life after which a sensor is listed as near its end
DRIFT = -1.0                  # % of oxygen per year: a sensor losing more than this since its last step is reported
MIN_LOSS = 0.25               # % of oxygen lost since the last step before a drift is believed: less is within the reading noise
OFFSET = 1.0                  # % of oxygen away from the other sensors of the building: reported
STEP = 0.25                   # % of oxygen between two successive daily values: a calibration or a replacement
PLAUSIBLE = (19.0, 22.5)      # a daily value outside this is a sensor that no longer measures (seen at the end of life:
                              # the reading goes to 27-32 %, sticks there, then collapses)
MIN_DAYS, MIN_SPAN = 5, 28    # daily values, and days between the first and the last, needed to judge a drift
MIN_MINUTES = 240

SCHEMA = "CREATE TABLE IF NOT EXISTS daily(channel TEXT, day INTEGER, median REAL, PRIMARY KEY(channel, day));"


# Status register of a sensor (central unit manual MT3085E rev. 4, "Sensors Status Map", bit mask at offset 2).
# 128 (Normal Working) is the usual value. Bits 0, 10 and 14 are also set when the module of the sensor cannot be
# queried (offline), not only when the sensor is in fault.
STATUS_BITS = ((15, "alarm acknowledged but not reset"), (14, "fault acknowledged but not reset"),
               (13, "different fault status, emergency to be reset"), (12, "too different values, emergency to be reset"),
               (11, "alarm to be reset"), (10, "fault to be reset"), (9, "test/maintenance"), (8, "unset"),
               (7, "normal working"), (6, "over scale"), (5, "over range"), (4, "alarm 3"), (3, "alarm 2"), (2, "alarm 1"),
               (1, "under scale"), (0, "fault"))


def status_text(v):
    """Meaning of a status value, e.g. 1025 -> 'fault to be reset + fault (or module offline)'."""
    v = int(v)
    words = [w for bit, w in STATUS_BITS if v & (1 << bit)]
    text = " + ".join(words) if words else "no bit set"
    if v & (1 << 14 | 1 << 10 | 1) and not v & 128:              # the bits an offline module also sets
        text += " (or module offline)"
    return text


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


def last_step(days, values):
    """Index where the present stretch starts: after the last jump of STEP or more (calibration or replacement)."""
    jumps = np.flatnonzero(np.abs(np.diff(np.asarray(values, float))) >= STEP)
    return int(jumps[-1]) + 1 if len(jumps) else 0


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
    """Per sensor: last daily value; start of the present stretch (since: day of the last step, None if no step is in
    the history); drift per year and loss over that stretch; offset from the median of its building; age in days when
    the installation date is given."""
    last = {}
    for s in sensors:
        rows = con.execute("SELECT day, median FROM daily WHERE channel=? AND day<=? ORDER BY day", (s["channel"], last_day)).fetchall()
        if rows:
            days, vals = [r[0] for r in rows], [r[1] for r in rows]
            k = last_step(days, vals)
            last[s["channel"]] = dict(value=vals[-1], since=days[k] if k else None, first=days[0], drift=drift(days[k:], vals[k:]),
                                      loss=vals[k] - vals[-1], span=days[-1] - days[k])
    out = []
    for s in sensors:
        if s["channel"] in last:
            a = last[s["channel"]]
            peers = [last[x["channel"]]["value"] for x in sensors if x["station"] == s["station"] and x["channel"] in last
                     and PLAUSIBLE[0] <= last[x["channel"]]["value"] <= PLAUSIBLE[1]]
            age = None
            if (s.get("installed") or "").strip():
                age = last_day - calendar.timegm(time.strptime(s["installed"].strip(), "%Y-%m-%d")) // 86400
            out.append(dict(s, offset=a["value"] - float(np.median(peers)) if peers else 0.0, age=age, **a))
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
                states.append("%s: %s" % (label, "none" if on == 0 else "ON %d min%s (VAC_%s_O2_%s)" % (
                    on, ", still on, value %d" % y[ok][-1] if y[ok][-1] != 0 else "", code, c)))
        out.append("  " + ";  ".join(states))
        lows, odd, codes = [], [], {}
        for s in mine:
            y, st = col(s["channel"], "min"), col(s["channel"] + "_ST", "max")
            ok = np.isfinite(y) & (y > 1)
            if ok.any():
                lows.append((float(y[ok].min()), "%s, %s" % (s["sensor"], s["channel"]), float(t[ok][np.argmin(y[ok])])))
            if np.isfinite(st).any():
                codes["%s (%s_ST)" % (s["sensor"], s["channel"])] = int(st[np.isfinite(st)][-1])
        if lows:
            v, name, when_ = min(lows)
            mean_all = np.nanmean([np.nanmean(np.where(col(s["channel"]) > 1, col(s["channel"]), np.nan)) for s in mine])
            out.append("  readings: mean %.1f %%, lowest %.1f %% (%s, %s UTC)%s" % (
                mean_all, v, name, time.strftime("%d %b %H:%M", time.gmtime(when_)), "   BELOW %.1f %%" % LOW if v < LOW else ""))
        else:
            out.append("  readings: no data")
        if codes:
            usual = max(set(codes.values()), key=list(codes.values()).count)
            odd = ["%s = %d: %s" % (k, v, status_text(v).upper()) for k, v in codes.items() if v != usual]
            out.append("  sensor statuses: %d read %d (%s)%s" % (len(codes) - len(odd), usual, status_text(usual),
                                                             "; DIFFERENT: " + ", ".join(odd) if odd else ", none different"))
        mine_aged = [aged[s["channel"]] for s in mine if s["channel"] in aged]
        if not mine_aged:
            out.append("  ageing: no history yet")
            continue
        date = lambda d: time.strftime("%d %b %Y", time.gmtime(d * 86400)).lstrip("0")
        steps = [a["since"] for a in mine_aged if a["since"] is not None and PLAUSIBLE[0] <= a["value"] <= PLAUSIBLE[1]]
        if steps:
            out.append("  last calibration or replacement seen in the readings: %s%s, on %d of %d sensors" % (
                date(min(steps)), "" if max(steps) - min(steps) < 1 else " to " + date(max(steps)), len(steps), len(mine_aged)))
        else:
            out.append("  no calibration or replacement seen in the readings since %s" % date(min(a["first"] for a in mine_aged)))
        ages = [a for a in mine_aged if a["age"] is not None]
        if not ages:
            out.append("  age: installation dates not given (column 'installed' of the sensor list); a sensor lasts about %d months" % round(LIFE_DAYS / 30.4))
        else:
            near = ["%s %d months" % (a["sensor"], round(a["age"] / 30.4)) for a in ages if a["age"] >= OLD * LIFE_DAYS]
            out.append("  age: %s (a sensor lasts about %d months)%s" % (
                "NEAR OR PAST END OF LIFE: " + ", ".join(near) if near else "no sensor older than %d months" % round(OLD * LIFE_DAYS / 30.4),
                round(LIFE_DAYS / 30.4), "" if len(ages) == len(mine_aged) else "; %d without a date" % (len(mine_aged) - len(ages))))
        old = []
        for a in mine_aged:
            why = []
            if not PLAUSIBLE[0] <= a["value"] <= PLAUSIBLE[1]:
                why.append("READING NOT PLAUSIBLE, sensor to replace")
            else:
                if a["drift"] is not None and a["drift"] <= DRIFT and a["loss"] >= MIN_LOSS:
                    text = "lost %.1f %% in %d days (%.1f %% per year)" % (a["loss"], a["span"], -a["drift"])
                    if a["value"] > LOW:
                        text += ", would read %.1f %% around %s" % (LOW, time.strftime("%b %Y", time.gmtime(now + (a["value"] - LOW) / -a["drift"] * 365.25 * 86400)))
                    why.append(text)
                if abs(a["offset"]) >= OFFSET:
                    why.append("%+.1f %% from the other sensors" % a["offset"])
            if why:
                old.append("%s (%.1f %%): %s" % (a["sensor"], a["value"], "; ".join(why)))
        if old:
            out.append("  ageing:")
            out += ["    " + x for x in old]
        else:
            out.append("  ageing: no sensor drifting, away from the others or out of range")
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
