"""Unsteady readings: a reading that starts to swing much more than it usually does, while still inside its DMS limits.

The WE cryotrap of Dec 2026: the gas pressure of the phase separator moved between 4.8 and 6.1 until 19 Dec, then between
3 and 10; the valve was repaired on 24 Dec. Nothing was mailed, the limit being touched for seconds only.

For every reading with a DMS limit that mails (not shelved; states and UPS figures left out): the spread (5th to 95th
percentile of the minute means) of each of the last PARTS parts of PART seconds, against the usual spread of such a part
over the LEARN seconds before. Unsteady when every part is RATIO times the usual spread or more, so a single event (a
refill, a step) is not one, and when the swings have eaten SHARE of the room there usually is between the reading and
its DMS limit. Pressures are judged on a logarithmic scale. Mailed once (suai.forecast keeps what was told).
"""
import re

import numpy as np

PART = 2 * 3600
PARTS = 3
LEARN = 7 * 86400
RATIO = 3.0
SHARE = 0.5
FLOOR = 0.02            # of the usual room: a reading that hardly moves needs this much before RATIO counts
MIN_PARTS = 36          # parts with data needed to know the usual spread (3 days)


def limits(table=None):
    """{channel: (lo, hi, log scale)} of the DMS limits that mail, on analog readings."""
    from . import dms
    out = {}
    for ch, ls in (dms.load() if table is None else table).items():
        if ch.endswith("ST") or re.match(r"INF_\w*UPS", ch):
            continue
        lo = [l["lo"] for l in ls if _counts(l) and l["lo"] is not None]
        hi = [l["hi"] for l in ls if _counts(l) and l["hi"] is not None]
        if lo or hi:
            out[ch] = (max(lo) if lo else None, min(hi) if hi else None, any(0 < v < 1e-3 for v in lo + hi))
    return out


def _counts(l):
    from . import dms
    return l["mail_s"] and not l["shelved"] and l["flag"] not in dms.SANITY and l["eq"] is None


def parts(t, x, lims, names, now, n):
    """(low, high) [part, channel] of the n parts of PART seconds that end at `now`, the newest first: 5th and 95th
    percentile of the minute means x [minute, channel] at the times t (s, rising); nan for a part without half its minutes."""
    t = np.asarray(t, float)
    logs = np.array([lims[c][2] for c in names])
    with np.errstate(divide="ignore", invalid="ignore"):
        x = np.where(logs, np.where(x > 0, np.log10(np.where(x > 0, x, 1.0)), np.nan), x)
    lo, hi = np.full((n, len(names)), np.nan), np.full((n, len(names)), np.nan)
    edge = np.searchsorted(t, now - PART * np.arange(n + 1), side="right")        # minutes up to each boundary
    for k in range(n):
        y = x[edge[k + 1]:edge[k]]
        ok = np.isfinite(y).sum(axis=0) >= PART / 120 if len(y) else np.zeros(len(names), bool)
        if ok.any():
            lo[k, ok], hi[k, ok] = np.nanpercentile(y[:, ok], 5, axis=0), np.nanpercentile(y[:, ok], 95, axis=0)
    return lo, hi


def decide(lo, hi, lims, names):
    """[(channel, low now, high now, usual low, usual high, limit approached, share of the room eaten)] of the unsteady
    readings, from the parts (newest first: PARTS recent ones, then those that say what is usual)."""
    spread = hi - lo
    out = []
    for i, c in enumerate(names):
        old = spread[PARTS:, i]
        if np.isfinite(old).sum() < MIN_PARTS or not np.isfinite(spread[:PARTS, i]).all():
            continue
        log = lims[c][2]
        usual, centre = float(np.nanmedian(old)), float(np.nanmedian((lo[PARTS:, i] + hi[PARTS:, i]) / 2))
        best = None
        for limit, sign in ((lims[c][0], -1.0), (lims[c][1], 1.0)):
            if limit is None or (log and limit <= 0):
                continue
            room = ((np.log10(limit) if log else limit) - centre) * sign
            reach = (np.max(hi[:PARTS, i]) - centre) if sign > 0 else (centre - np.min(lo[:PARTS, i]))
            if room > 0 and (best is None or reach / room > best[1]):
                best = (limit, reach / room, room)
        if best is None or best[1] < SHARE or spread[:PARTS, i].min() < RATIO * max(usual, FLOOR * best[2]):
            continue
        back = (lambda v: 10 ** v) if log else (lambda v: v)
        out.append((c, back(float(np.min(lo[:PARTS, i]))), back(float(np.max(hi[:PARTS, i]))),
                    back(float(np.nanmedian(lo[PARTS:, i]))), back(float(np.nanmedian(hi[PARTS:, i]))), best[0], min(best[1], 1.0)))
    return out


def judge(t, x, lims, names, now):
    return decide(*parts(t, x, lims, names, now, PARTS + LEARN // PART), lims, names)


def unsteady(store, now, table=None):
    lims = limits(table)
    names = sorted(lims)
    if not names:
        return []
    m = store.read_minutes(names, now - LEARN - PARTS * PART, now)
    return judge(m["t"], m["mean"], lims, names, now) if len(m["t"]) else []


def group(channel):
    if channel.startswith(("INF_", "HVAC_", "ENV_")):
        return "HVAC"
    return "nitrogen tank" if re.match(r"VAC_[A-Z]+\d_LN2_", channel) else "vacuum"


def alerts(store, con, now, table=None):
    """[(subject, body, keys)] to mail now, one mail per task; the caller calls forecast.remember(con, keys, now)."""
    from . import forecast
    new, kept = {}, []
    for row in unsteady(store, now, table):
        key = "swing:" + row[0]
        if forecast._new(con, key, now):
            new.setdefault(group(row[0]), []).append(row)
        else:
            kept.append(key)
    forecast.remember(con, kept, now)
    out = []
    for g, rows in new.items():
        short = [c[4:] if c.startswith("VAC_") else c for c, *_ in rows]
        lines = ["These readings swing much more than they usually do, for the last %d hours:" % (PARTS * PART // 3600), ""]
        for c, lo, hi, ulo, uhi, limit, share in rows:
            lines.append("  %-34s between %.3g and %.3g; usually between %.3g and %.3g. DMS limit %g: %s" % (
                c, lo, hi, ulo, uhi, limit, "reached at times" if share >= 1 else "%.0f %% of the usual distance covered" % (100 * share)))
        lines += ["", "They are still inside their DMS limits most of the time, so the DMS may stay quiet. A reading that becomes",
                  "unsteady often comes before a failure (phase separator valve of the WE cryotrap: unsteady from 19 Dec 2026,",
                  "repaired on 24 Dec). Usual = the week before. Mailed once; again only after a day of steady readings."]
        out.append(("[SuAI] Unsteady reading (%s): %s%s" % (g, ", ".join(short[:4]), " and %d more" % (len(short) - 4) if len(short) > 4 else ""),
                    "\n".join(lines) + "\n", ["swing:" + r[0] for r in rows]))
    return out
