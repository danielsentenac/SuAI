"""Forecast mails: a tank, a pressure or a temperature on its way to a limit of the DMS, told before the DMS flag.

Tanks: the level now and the use per day since the refills; mailed when the DMS low limit is TANK_DAYS away or less. The
refills of Dec 2026 came 4 to 5 days before the limit, so a tank refilled in time is never mailed.
Pressures (on a logarithmic scale) and temperatures: the hourly medians of the last WINDOW hours. A steady trend towards
the limit (TAU: share of the pairs of hours that agree on the direction), still going on in the last 6 hours, that has
already covered a quarter of the way left, and that meets the limit within HORIZON hours. Replayed on 11-25 Dec 2026:
no forecast that did not come true with these values, up to three with looser ones.
Only limits the DMS mails, not shelved there. Each is mailed once, and again only after it went away for REARM.
"""
import pathlib
import re
import sqlite3

import numpy as np

EVERY = 3600            # s between two checks
TANK_DAYS = 3.0         # days before the DMS low limit
WINDOW = 24             # hours of the trend
HORIZON = 24            # hours ahead
TAU = 0.8
SHARE = 0.25            # of the way left at the start of the forecast, already covered in the window
REARM = 86400           # s without the forecast before the same one is mailed again

TEMP = re.compile(r"(_TE\d?$|_TT\d|_TEMP|_T\d$|_TL$|_TN$)")


def open_db(data):
    con = sqlite3.connect(str(pathlib.Path(data) / "forecast.sqlite"), timeout=30)
    con.execute("CREATE TABLE IF NOT EXISTS state(key TEXT PRIMARY KEY, seen REAL)")   # last time the forecast was true
    return con


def limits(table=None):
    """[(channel, 'lo' or 'hi', limit, kind)] of the DMS limits on a pressure or a temperature that send a mail."""
    from . import dms
    out = set()
    for ch, ls in (dms.load() if table is None else table).items():
        for l in ls:
            if l["flag"] in dms.SANITY or l["shelved"] or not l["mail_s"]:
                continue
            for side in ("lo", "hi"):
                v = l[side]
                if v is None:
                    continue
                if 0 < v < 1e-3:
                    out.add((ch, side, v, "pressure"))
                elif TEMP.search(ch):
                    out.add((ch, side, v, "temperature"))
    best = {}                                                   # the strictest limit of each side
    for ch, side, v, kind in out:
        k = (ch, side)
        if k not in best or (v < best[k][0]) == (side == "hi"):
            best[k] = (v, kind)
    return sorted((ch, side, v, kind) for (ch, side), (v, kind) in best.items())


def hours_left(y, limit, side, log=False):
    """Hours until the hourly medians y (oldest first, nan = missing) meet the limit, or None without a steady trend."""
    y = np.asarray(y, float)
    if log:
        y = np.where(y > 0, np.log10(np.where(y > 0, y, 1.0)), np.nan)
        limit = np.log10(limit)
    ok = np.isfinite(y)
    if ok.sum() < 0.8 * len(y) or not len(y) or not ok[-1]:
        return None
    s = 1.0 if side == "hi" else -1.0
    q, v = np.arange(len(y))[ok], y[ok] * s

    def trend(q, v):
        a, b = np.triu_indices(len(q), 1)
        return float(np.median((v[b] - v[a]) / (q[b] - q[a]))), float(np.mean(np.sign(v[b] - v[a])))
    now, start = float(np.median(v[-3:])), float(np.median(v[:3]))
    gap = limit * s - now
    slope, tau = trend(q, v)
    if gap <= 0 or slope <= 0 or tau < TAU or trend(q[-6:], v[-6:])[0] < 0.3 * slope or now - start < SHARE * gap:
        return None
    return max(0.0, gap / slope - 1.5)          # `now` is the level 1.5 h ago (middle of the last three hours)


def hourly(m, now):
    """Hourly medians [WINDOW hours, channel] of the minutes m, the last hour ending now; nan under 20 minutes."""
    t = np.asarray(m["t"], float)
    out = np.full((WINDOW, m["mean"].shape[1]), np.nan)
    for k in range(WINDOW):
        x = m["mean"][(t >= now - (WINDOW - k) * 3600) & (t < now - (WINDOW - k - 1) * 3600)]
        good = np.isfinite(x).sum(axis=0) >= 20
        if len(x) and good.any():
            out[k, good] = np.nanmedian(x[:, good], axis=0)
    return out


def trends(store, now, table=None):
    """[(channel, side, limit, kind, value now, value WINDOW ago, hours left)]"""
    lims = limits(table)
    names = sorted({l[0] for l in lims})
    if not names:
        return []
    m = store.read_minutes(names, now - WINDOW * 3600, now)
    if not len(m["t"]):
        return []
    h, out = hourly(m, now), []
    for ch, side, v, kind in lims:
        y = h[:, names.index(ch)]
        left = hours_left(y, v, side, kind == "pressure")
        if left is not None and left <= HORIZON:
            g = y[np.isfinite(y)]
            out.append((ch, side, v, kind, float(np.median(g[-3:])), float(np.median(g[:3])), left))
    return out


def tanks_due(store, tcon, rules, now):
    """[(code, title, level, limit, m3 per day, days left)] of the tanks TANK_DAYS or less from their DMS low limit."""
    from . import tanks
    out = []
    for code, title in tanks.TANKS:
        limit, lv = tanks.dms_limit(rules, code), tanks.level_now(store, code, now)
        m = tanks.measure(tcon, code, now - 14 * 86400, now)
        if limit is None or lv is None or lv[0] < limit or not m or not m["rate"] or m["rate"] <= 0:
            continue                                            # below the limit: tanks.dms_alerts
        days = (lv[0] - limit) / m["rate"]
        if days <= TANK_DAYS:
            out.append((code, title, lv[0], limit, m["rate"], days))
    return out


def _new(con, key, now):
    """True if this forecast was not true in the last REARM seconds. The state is written by remember()."""
    row = con.execute("SELECT seen FROM state WHERE key=?", (key,)).fetchone()
    return row is None or now - row[0] > REARM


def remember(con, keys, now):
    con.executemany("INSERT OR REPLACE INTO state VALUES (?,?)", [(k, now) for k in keys])
    con.commit()


def alerts(store, tcon, con, rules, now, table=None):
    """[(subject, body, key)] to mail now. The caller calls remember(con, [key], now) once a mail is sent."""
    import time
    when = lambda t: time.strftime("%a %d %b %H:%M", time.gmtime(t))
    foot = "\n\nIt is a forecast: the limit is not reached yet. Mailed once; again only if it goes away for a day and comes back.\n"
    out, kept = [], []
    for code, title, level, limit, rate, days in tanks_due(store, tcon, rules, now):
        key = "tank:" + code
        if not _new(con, key, now):
            kept.append(key)
            continue
        out.append(("[SuAI] Forecast: Nitrogen tank %s at its DMS limit in about %.1f days" % (title, days),
                    "%s (%s): %.1f m3 of liquid nitrogen now (median of the last hour), %.2f m3 used per day.\n"
                    "At that rate it reaches the DMS low limit, %g m3, around %s UTC, if it is not refilled before.\n"
                    "(VAC_%s_LN2_LEVEL)" % (title, code, level, rate, limit, when(now + days * 86400), code) + foot, key))
    for ch, side, limit, kind, cur, old, left in trends(store, now, table):
        key = "%s:%s" % (ch, side)
        if not _new(con, key, now):
            kept.append(key)
            continue
        fmt = "%.2e mbar" if kind == "pressure" else "%.1f"
        name = ("pressure" if kind == "pressure" else "vacuum temperature" if ch.startswith("VAC_") else "HVAC temperature")
        out.append(("[SuAI] Forecast: %s %s at its DMS limit in about %.0f h" % (name, ch, max(1, left)),
                    ("%s: " + fmt + " now, " + fmt + " %d h ago, a steady %s.\nAt that rate it reaches the DMS limit, " + fmt + ", around %s UTC.") % (
                        ch, cur, old, WINDOW, "rise" if side == "hi" else "fall", limit, when(now + left * 3600)) + foot, key))
    remember(con, kept, now)
    return out
