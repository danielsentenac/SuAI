"""Liquid-nitrogen tanks of the Central, North End and West End buildings: level (m3), refills, consumption.

One value per tank and per hour is kept (median level and pressure of the valid readings), from the archive
for the past and from the buffer every day. The report gives the level, the refills seen, the consumption
between refills. No time-to-empty is given: the level is an extrapolated quantity, the consumption is what is known.

Run:  python3 -m suai.tanks seed --archive FOLDER --data /var/lib/suai
      python3 -m suai.tanks daily --data /var/lib/suai [--mail FILE]
      python3 -m suai.tanks status --data /var/lib/suai
"""
import argparse
import pathlib
import sqlite3
import time

import numpy as np

from .store import Store

TANKS = (("CB3", "Central Building"), ("NE1", "North End building"), ("WE1", "West End building"))
REFILL = 0.15       # rise of the level within 3 hours that counts as a refill, as a fraction of the highest level seen
                    # (the Central Building level wanders by 1 to 2 units in a day without any filling)
LOW = 0.15          # report line when the level is below this fraction of the highest level seen (no mail: see dms_alerts)
DMS_EVERY = 3600    # s: the level against the DMS low limit, checked by the status watch every hour on the median of an hour

SCHEMA = """
CREATE TABLE IF NOT EXISTS hourly(tank TEXT, hour INTEGER, level REAL, bar REAL, PRIMARY KEY(tank, hour));
CREATE TABLE IF NOT EXISTS state(key TEXT PRIMARY KEY, value TEXT);
"""


def channels():
    return [c for code, _ in TANKS for c in ("VAC_%s_LN2_LEVEL" % code, "VAC_%s_LN2_BAR" % code)]


def hourly(t, level, bar):
    """[(hour, median level, median pressure)] of the valid minutes. Not valid: level and pressure both zero
    (station off or restarting) and a level below -1 (the reading the sensor gives when it is out)."""
    t = np.asarray(t, float)
    with np.errstate(invalid="ignore"):
        ok = np.isfinite(level) & (level > -1) & ~((level == 0) & ~(bar > 0))
    hour = (t // 3600).astype(int)
    out = []
    for h in np.unique(hour[ok]):
        k = ok & (hour == h)
        if k.sum() >= 20:
            out.append((int(h), float(np.median(level[k])), float(np.nanmedian(bar[k])) if np.isfinite(bar[k]).any() else None))
    return out


def open_db(data):
    con = sqlite3.connect(str(pathlib.Path(data) / "tanks.sqlite"), timeout=30)
    con.executescript(SCHEMA)
    return con


def save(con, tank, rows):
    con.executemany("INSERT OR REPLACE INTO hourly VALUES (?,?,?,?)", [(tank,) + r for r in rows])
    con.commit()
    return len(rows)


def refills(hours, level, size):
    """[(hour, level before, level after)]: rises of `size` or more within 3 hours; one per filling."""
    out, k = [], 0
    while k < len(hours) - 1:
        j = k + 1
        while j < len(hours) and hours[j] - hours[k] <= 3:
            j += 1
        top = k + 1 + int(np.argmax(level[k + 1:j])) if j > k + 1 else k
        if top > k and level[top] - level[k] >= size:
            while top + 1 < len(hours) and hours[top + 1] - hours[top] <= 2 and level[top + 1] > level[top]:
                top += 1                                        # follow the filling to its end
            k = k + int(np.argmin(level[k:top + 1]))               # the filling starts at the lowest point
            out.append((int(hours[k]), float(level[k]), float(level[top])))
            k = top
        else:
            k += 1
    return out


def consumption(hours, level, fills):
    """Level (m3) lost per day between refills (median of the pairwise slopes of each stretch, weighted by its length)."""
    edges = [hours[0] - 1] + [f[0] for f in fills] + [hours[-1] + 1]
    rates, weights = [], []
    spans = [((hours > a + 4) & (hours < b)) for a, b in zip(edges[:-1], edges[1:])]   # 4 hours to settle after a filling
    long = [k for k in spans if k.sum() >= 48]                  # stretches of two days or more are trusted; short ones only if alone
    for k in (long or spans):
        if k.sum() >= 12:
            h, y = hours[k].astype(float), level[k]
            i, j = np.triu_indices(len(h), 1)
            far = h[j] - h[i] >= (24 if h[-1] - h[0] >= 48 else 6)   # a day apart when possible: the level wanders within a day
            if far.any():
                rates.append(-np.median((y[j] - y[i])[far] / (h[j] - h[i])[far]) * 24)
                weights.append(k.sum())
    return float(np.average(rates, weights=weights)) if rates else None


def measure(con, tank, t0, t1):
    rows = con.execute("SELECT hour, level, bar FROM hourly WHERE tank=? AND hour>=? AND hour<? ORDER BY hour", (tank, int(t0 // 3600), int(t1 // 3600))).fetchall()
    if len(rows) < 6:
        return None
    hours, level = np.array([r[0] for r in rows]), np.array([r[1] for r in rows])
    bars = np.array([np.nan if r[2] is None else r[2] for r in rows])
    top = con.execute("SELECT max(level) FROM hourly WHERE tank=?", (tank,)).fetchone()[0]
    fills = refills(hours, level, REFILL * top)
    low = int(np.argmin(level))
    return {"level": float(level[-1]), "last": int(hours[-1]) * 3600.0, "lowest": float(level[low]), "lowest_at": int(hours[low]) * 3600.0,
            "bar": float(bars[-1]) if np.isfinite(bars[-1]) else None, "bar_min": float(np.nanmin(bars)) if np.isfinite(bars).any() else None,
            "bar_max": float(np.nanmax(bars)) if np.isfinite(bars).any() else None,
            "fills": fills, "rate": consumption(hours, level, fills), "top": top, "hours": len(rows),
            "missing": int((t1 - t0) // 3600) - len(rows)}


def evolution(con, tank, now, years=6):
    """Per quarter since the start of the history: refills, m3 delivered per day (sum of the rises) and m3 used per day
    (fall of the level between refills). Then the trend of the use over the years: a tank whose insulation ages
    boils off more, so its use rises while the demand does not. Returns (rows, trend) or None when under a year."""
    rows = con.execute("SELECT hour, level FROM hourly WHERE tank=? AND hour>=? ORDER BY hour", (tank, int((now - years * 366 * 86400) // 3600))).fetchall()
    if len(rows) < 24 * 200 or rows[-1][0] - rows[0][0] < 24 * 365:
        return None
    hours, level = np.array([r[0] for r in rows]), np.array([r[1] for r in rows])
    top = float(np.percentile(level, 99.5))
    fills = refills(hours, level, REFILL * top)
    quarter = lambda h: (time.gmtime(h * 3600).tm_year, (time.gmtime(h * 3600).tm_mon - 1) // 3 + 1)
    q = np.array([quarter(h)[0] * 4 + quarter(h)[1] - 1 for h in hours[::24]]).repeat(24)[:len(hours)]
    out = []
    for k in np.unique(q):
        sel = q == k
        if sel.sum() < 24 * 45:                                  # half a quarter of valid hours at least
            continue
        mine = [f for f in fills if hours[sel][0] <= f[0] <= hours[sel][-1]]
        days = sel.sum() / 24.0
        out.append({"year": int(k // 4), "q": int(k % 4) + 1, "refills": len(mine), "per_refill": float(np.mean([f[2] - f[1] for f in mine])) if mine else 0.0,
                    "before": float(np.mean([f[1] for f in mine])) if mine else None,
                    "delivered": sum(f[2] - f[1] for f in mine) / days, "used": consumption(hours[sel], level[sel], mine), "days": days})
    good = [(r["year"] + (r["q"] - 0.5) / 4.0, r["used"]) for r in out if r["used"]]
    trend = None
    if len(good) >= 4:
        x, y = np.array([g[0] for g in good]), np.array([g[1] for g in good])
        i, j = np.triu_indices(len(x), 1)
        slope = float(np.median((y[j] - y[i]) / (x[j] - x[i])))
        first, last = float(np.median(y[:4])), float(np.median(y[-4:]))
        trend = {"slope": slope, "relative": slope / float(np.median(y)), "first": first, "last": last, "span": float(x[-1] - x[0]),
                 "delivered_first": float(np.median([r["delivered"] for r in out[:4]])), "delivered_last": float(np.median([r["delivered"] for r in out[-4:]])),
                 "per_refill_first": float(np.median([r["per_refill"] for r in out[:4] if r["refills"]] or [0])),
                 "per_refill_last": float(np.median([r["per_refill"] for r in out[-4:] if r["refills"]] or [0])),
                 "refills_first": float(np.mean([r["refills"] * 91.3 / r["days"] for r in out[:4]])), "refills_last": float(np.mean([r["refills"] * 91.3 / r["days"] for r in out[-4:]]))}
    return out, trend


def evolution_lines(con, tank, now):
    ev = evolution(con, tank, now)
    if not ev:
        return []
    rows, t = ev
    out = ["  evolution by year (refills, m3 delivered a day, m3 used a day):"]
    for year in sorted({r["year"] for r in rows}):
        mine = [r for r in rows if r["year"] == year]
        days = sum(r["days"] for r in mine)
        used = [r["used"] for r in mine if r["used"]]
        out.append("    %d: %3d refills, %.1f m3 each, %.2f delivered, %s used%s" % (
            year, sum(r["refills"] for r in mine), np.mean([r["per_refill"] for r in mine if r["refills"]] or [0]),
            sum(r["delivered"] * r["days"] for r in mine) / days, "%.2f" % np.mean(used) if used else "?", "" if days > 300 else "   (%d days of data)" % days))
    if t:
        out.append("  over %.1f years: use %.2f -> %.2f m3 a day (%+.0f %% per year); delivered %.2f -> %.2f m3 a day; refills %.1f -> %.1f per quarter, %.1f -> %.1f m3 each" % (
            t["span"], t["first"], t["last"], 100 * t["relative"], t["delivered_first"], t["delivered_last"], t["refills_first"], t["refills_last"],
            t["per_refill_first"], t["per_refill_last"]))
    return out


def level_now(store, code, now, span=3600):
    """(median level, median pressure) of the valid minutes of the last `span` seconds, or None: one spike of the level
    sensor (CB3 reads -6.4 or 24.3 for a minute) does not move it."""
    m = store.read_minutes(["VAC_%s_LN2_LEVEL" % code, "VAC_%s_LN2_BAR" % code], now - span, now)
    if not len(m["t"]):
        return None
    level, bar = m["mean"][:, 0], m["mean"][:, 1]
    with np.errstate(invalid="ignore"):
        ok = np.isfinite(level) & (level > -1) & ~((level == 0) & ~(bar > 0))
    if ok.sum() < span / 120:                                   # half of the minutes at least
        return None
    return float(np.median(level[ok])), (float(np.nanmedian(bar[ok])) if np.isfinite(bar[ok]).any() else None)


def dms_limit(rules, code):
    """The DMS low limit of a tank level (status rule lt_min on VAC_<code>_LN2_LEVEL), or None."""
    for r in rules:
        if r["channel"] == "VAC_%s_LN2_LEVEL" % code and r["rule"] in ("lt_min", "below") and r.get("limit"):
            return float(r["limit"])
    return None


def dms_alerts(store, con, rules, now):
    """Mails [(subject, body)] of the tanks whose level (median of the last hour) is below the DMS low limit, once a
    day per tank (state dms:<tank>). The operators' alarm level, not a share of the highest level seen (that one put
    NE1's warning at 1.1 m3 for a DMS limit of 4)."""
    from . import people
    out = []
    for code, title in TANKS:
        limit, now_ = dms_limit(rules, code), level_now(store, code, now)
        if limit is None or now_ is None or now_[0] >= limit:
            continue
        day = people.period_of(now, "day")
        row = con.execute("SELECT value FROM state WHERE key=?", ("dms:" + code,)).fetchone()
        if row and row[0] == day:
            continue
        con.execute("INSERT OR REPLACE INTO state VALUES (?,?)", ("dms:" + code, day))
        con.commit()
        level, bar = now_
        lines = ["%s (%s): level %.1f m3 of liquid nitrogen, median of the last hour, below the DMS limit %g m3"
                 " (VAC_%s_LN2_LEVEL)." % (title, code, level, limit, code)]
        if bar is not None:
            lines.append("Pressure %.2f bar." % bar)
        m = measure(con, code, now - 7 * 86400, now)
        if m and m.get("rate") and m["rate"] > 0:
            lines.append("It used %.2f m3 a day over the last week: empty in about %.0f days at that rate." % (m["rate"], level / m["rate"]))
        if m and m.get("fills"):
            lines.append("Last refill: %s UTC." % time.strftime("%d %b %H:%M", time.gmtime(m["fills"][-1][0] * 3600)))
        lines += ["", "A refill is needed. Not mailed again today for this tank; the refill shows in the weekly report."]
        out.append(("[SuAI] Nitrogen tank %s: LEVEL BELOW THE DMS LIMIT: %.1f m3 (limit %g)" % (title, level, limit), "\n".join(lines) + "\n"))
    return out


def warnings(m):
    out = []
    if m["top"] and m["level"] < LOW * m["top"]:
        out.append("LEVEL LOW: %.1f m3, the highest seen is %.1f m3" % (m["level"], m["top"]))
    return out


def section(con, now, days):
    stamp = lambda x: time.strftime("%d %b", time.gmtime(x)).lstrip("0")
    out = ["LIQUID-NITROGEN TANKS  (level in m3 of liquid nitrogen; a refill is a rise of %d %% of the highest level seen, or more)" % (100 * REFILL)]
    for code, title in TANKS:
        m = measure(con, code, now - days * 86400, now)
        if m is None:
            out.append("%s: no data" % title)
            continue
        before = measure(con, code, now - 2 * days * 86400, now - days * 86400)
        line = "%s: level %.1f m3" % (title, m["level"])
        if now - m["last"] > 6 * 3600:
            line += " (last valid reading %s UTC)" % time.strftime("%d %b %H:%M", time.gmtime(m["last"]))
        line += ", lowest %.1f m3 on %s" % (m["lowest"], stamp(m["lowest_at"]))
        if m["bar"] is not None:
            line += "; pressure %.2f bar (%.2f to %.2f)" % (m["bar"], m["bar_min"], m["bar_max"])
        out.append(line)
        out.append("  refills: %s" % (", ".join("%s %.1f -> %.1f m3 (+%.1f)" % (stamp(h * 3600), a, b, b - a) for h, a, b in m["fills"]) or "none seen"))
        if m["rate"] is not None:
            text = "  consumption: %.2f m3 per day" % m["rate"]
            if before and before["rate"]:
                change = m["rate"] / before["rate"] - 1
                text += " (%.2f in the period before%s)" % (before["rate"], ", %+.0f %%" % (100 * change) if abs(change) >= 0.25 else "")
            out.append(text)
        for w in warnings(m):
            out.append("  " + w)
        out += evolution_lines(con, code, now)
        if m["missing"] > 0.1 * days * 24:
            out.append("  no valid reading for %d h of the period" % m["missing"])
    return "\n".join(out) + "\n"


def report_section(data, now, days):
    if not (pathlib.Path(data) / "tanks.sqlite").exists():
        return ""
    return section(open_db(data), now, days)


def seed(args):
    from . import leakwatch
    t, names, mean, lo, hi = leakwatch.load_archives(args.archive)
    con = open_db(args.data)
    for code, title in TANKS:
        lc, bc = "VAC_%s_LN2_LEVEL" % code, "VAC_%s_LN2_BAR" % code
        if lc in names:
            n = save(con, code, hourly(t, mean[:, names.index(lc)], mean[:, names.index(bc)] if bc in names else np.full(len(t), np.nan)))
            print("%s: %d hourly values" % (title, n))


def daily(args):
    from . import tuning
    tuning.apply_settings(args.data)                # thresholds changed on the Email rules page
    now = time.time()
    con, names = open_db(args.data), channels()
    m = Store(args.data).read_minutes(names, now - args.days * 86400, now)
    for code, title in TANKS:
        if len(m["t"]):
            save(con, code, hourly(m["t"], m["mean"][:, names.index("VAC_%s_LN2_LEVEL" % code)], m["mean"][:, names.index("VAC_%s_LN2_BAR" % code)]))
    print(section(con, now, 7), end="")      # the level below its DMS limit is mailed by the status watch (dms_alerts)


def status(args):
    print(report_section(args.data, time.time(), args.days), end="")


def main():
    p = argparse.ArgumentParser(prog="suai.tanks")
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("seed"); s.add_argument("--archive", required=True, nargs="+"); s.set_defaults(func=seed)
    d = sub.add_parser("daily"); d.add_argument("--days", type=int, default=3); d.add_argument("--mail"); d.set_defaults(func=daily)
    q = sub.add_parser("status"); q.add_argument("--days", type=int, default=7); q.set_defaults(func=status)
    for x in (s, d, q):
        x.add_argument("--data", default="/var/lib/suai")
    a = p.parse_args()
    a.func(a)


if __name__ == "__main__":
    main()
