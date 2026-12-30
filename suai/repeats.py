"""Repeated transients of a gauge: a gauge that leaves its own level and comes back to it, again and again.

The IB tower of April 2026: from 8 Apr 23:32 UTC its gauge G51 dipped by 11 to 15 % for about 50 minutes and came
back, 44 times in three weeks; PR3 of the PR link and PR2 of the mode cleaner tube did the same at the same moments.
The vacuum group isolated the tower valve by valve from 22 to 24 Apr to find where it came from. Nothing in SuAI looked
at it: the pressure watch waits for a rise of 1.5 x the usual level, the unsteady readings for swings that eat half of
the way to the DMS limit (these covered 2 %), and the limit itself is at 1e-5 mbar.

For every gauge of the plant (those of the pressure watch, config/gauges.csv, with the same valid readings, and the
other ones, config/gauges_more.csv: primary lines, squeezing line, cryotraps, links), whatever its pressure: a
transient is MIN_LEN minutes or
more away from the level of the LEVEL_H hours before, by MIN_REL and by K_NOISE x the usual scatter of the gauge,
upward or downward, that comes back to that level within MAX_LEN. A change that stays is a new level, not a transient.
Told when N transients of the same direction and of a similar size (within ALIKE x their median) fall in WINDOW: on
the April data at the third dip, 9 Apr 20:59 UTC; on the 204 gauges of 11-30 Dec 2026, nothing.
Mailed once per gauge and direction (suai.forecast keeps what was told) for as long as it goes on; a gauge that joins
later is told with the ones already repeating and with how many of its transients fall at the same moments.
"""
import time

import numpy as np

LEVEL_H = 6             # hours before a reading that give the level it is compared with
LEVEL_MIN = 120         # valid minutes needed in them
MIN_REL = 0.05          # away from the level by this fraction at least...
K_NOISE = 6.0           # ...and by this many times the usual scatter of the gauge (1.48 x median deviation, log scale)
MIN_LEN = 5             # minutes away
MAX_LEN = 360           # minutes after which a change that has not come back is a new level
BACK, BACK_MIN = 0.5, 10    # back = within half the threshold of the level for 10 minutes
N = 3                   # transients that make a repetition
WINDOW = 72 * 3600      # s in which they fall
ALIKE = 2.5             # similar size: within this factor of the median one


def transients(t, p, ok):
    """[{start, end, sign, depth, level, minutes}] of the transients of a gauge. t (s, rising), p (mbar, one a minute),
    ok (readings to trust). sign +1 a peak, -1 a dip; depth = largest relative distance from the level (-0.14 = 14 % under)."""
    t, p = np.asarray(t, float), np.asarray(p, float)
    good = np.asarray(ok, bool) & np.isfinite(p) & (p > 0)
    lp = np.where(good, np.log(np.where(good, p, 1.0)), np.nan)
    out, i, n = [], 0, len(t)
    learned, level, thr = -1e18, None, None
    while i < n:
        if t[i] - learned >= 600:                              # the level and the scatter, every ten minutes
            before = lp[np.searchsorted(t, t[i] - LEVEL_H * 3600):np.searchsorted(t, t[i] - 600)]
            before = before[np.isfinite(before)]
            level = None
            if len(before) >= LEVEL_MIN:
                level = float(np.median(before))
                thr = max(np.log1p(MIN_REL), K_NOISE * 1.4826 * float(np.median(np.abs(before - level))))
            learned = t[i]
        if level is None or not np.isfinite(lp[i]) or abs(lp[i] - level) < thr:
            i += 1
            continue
        sign = 1.0 if lp[i] > level else -1.0
        j, quiet, back = i, 0, None                            # followed until it has been back for BACK_MIN minutes
        while j + 1 < n and t[j + 1] - t[i] <= MAX_LEN * 60:
            j += 1
            quiet = quiet + 1 if np.isfinite(lp[j]) and (lp[j] - level) * sign < BACK * thr else 0
            if quiet >= BACK_MIN:
                back = j - quiet
                break
        if back is None:
            if j + 1 >= n:                                     # the data end while it is away: not judged yet
                break
            learned = -1e18                                    # it stayed away: a new level, learned again
        else:
            seg = (lp[i:back + 1] - level) * sign
            away = np.isfinite(seg) & (seg >= thr)
            if away.sum() >= MIN_LEN:
                out.append({"start": float(t[i]), "end": float(t[back]) + 60.0, "sign": int(sign), "level": float(np.exp(level)),
                            "depth": float(np.expm1(sign * np.nanmax(seg))), "minutes": int(away.sum())})
        i = j + 1
    return out


def alike(found, sign, t0, t1):
    """The transients of one direction that ended between t0 and t1, without those of another size (ALIKE)."""
    mine = [e for e in found if e["sign"] == sign and t0 <= e["end"] <= t1]
    if not mine:
        return []
    mid = float(np.median([abs(e["depth"]) for e in mine]))
    return [e for e in mine if mid / ALIKE <= abs(e["depth"]) <= mid * ALIKE]


def series(found, now):
    """The repetitions going on at `now`: [{sign, items}] with the N or more transients of one direction and of a
    similar size that ended in the last WINDOW."""
    out = [{"sign": sign, "items": alike(found, sign, now - WINDOW, now)} for sign in (-1, 1)]
    return [s for s in out if len(s["items"]) >= N]


def more(config="config"):
    """The gauges that are not part of the pressure watch (config/gauges_more.csv: channel, status, label)."""
    import csv
    import pathlib
    p = pathlib.Path(config) / "gauges_more.csv"
    if not p.exists():
        return []
    with open(p, newline="") as f:
        rows = list(csv.DictReader(l for l in f if not l.startswith("#")))
    return [dict(channel=r["channel"].strip(), status=(r.get("status") or "").strip(), label=(r.get("label") or "").strip(),
                 volume="", watch="", ok="") for r in rows if (r.get("channel") or "").strip()]


def of_gauges(m, gauges):
    """{channel: transients} of the gauges read in m (pressurewatch.Minutes). A gauge that reads a pressure it cannot
    measure (IN AIR: from pressurewatch.AIR) is left out."""
    from . import pressurewatch
    out = {}
    for g in gauges:
        ok = pressurewatch.watched(m, g, gauges)
        if ok.sum() < LEVEL_MIN or float(np.median(m.col(g["channel"])[ok])) >= pressurewatch.AIR:
            continue
        found = transients(m.t, m.col(g["channel"]), ok)
        if found:
            out[g["channel"]] = found
    return out


def read(store, t0, t1, config="config"):
    """(Minutes or None, gauges, {channel: name in words}) of all the gauges between t0 and t1."""
    from . import pressurewatch
    gauges, _ = pressurewatch.load_config(config)
    gauges = gauges + [g for g in more(config) if g["channel"] not in {x["channel"] for x in gauges}]
    names = [n for n in pressurewatch.channels(gauges, []) if n]
    r = store.read_minutes(names, t0, t1)
    m = pressurewatch.Minutes(r["t"], names, r["mean"], r["min"], r["max"]) if len(r["t"]) else None
    return m, gauges, {g["channel"]: g["label"] if not g["volume"] or g["label"].startswith(g["volume"] + " ")
                       else "%s %s" % (g["volume"], g["label"]) for g in gauges}


def repeating(store, now, config="config"):
    """[{channel, label, sign, items}] of the gauges that repeat a transient now."""
    m, gauges, labels = read(store, now - WINDOW - LEVEL_H * 3600, now, config)
    if m is None:
        return []
    return [dict(s, channel=c, label=labels[c]) for c, found in of_gauges(m, gauges).items() for s in series(found, now)]


def over(store, t0, t1, config="config"):
    """For the pages and the reports: [{channel, label, sign, items}] of the gauges with N or more transients of one
    direction and of a similar size between t0 and t1, N of them within WINDOW."""
    m, gauges, labels = read(store, t0 - LEVEL_H * 3600, t1, config)
    if m is None:
        return []
    out = []
    for c, found in of_gauges(m, gauges).items():
        for sign in (-1, 1):
            it = alike(found, sign, t0, t1)
            if any(it[k + N - 1]["end"] - it[k]["start"] <= WINDOW for k in range(len(it) - N + 1)):
                out.append({"channel": c, "label": labels[c], "sign": sign, "items": it})
    return out


def together(a, b, within=1800):
    """How many transients of a start within half an hour of one of b."""
    starts = np.array([e["start"] for e in b["items"]])
    return sum(1 for e in a["items"] if len(starts) and np.min(np.abs(starts - e["start"])) <= within)


def word(sign, many=True):
    return ("dip" if sign < 0 else "peak") + ("s" if many else "")


def when(x):
    return time.strftime("%d %b %H:%M", time.gmtime(x)).lstrip("0")


def line(r):
    """One repetition in words."""
    it = r["items"]
    return "%s (%s): %d %s of about %.0f %% for about %d min, since %s UTC, the last on %s UTC; level %.2e mbar" % (
        r["label"], r["channel"], len(it), word(r["sign"]), 100 * float(np.median([abs(e["depth"]) for e in it])),
        round(float(np.median([e["minutes"] for e in it]))), when(it[0]["start"]), when(it[-1]["start"]), it[-1]["level"])


def alerts(store, con, now, config="config"):
    """[(subject, body, keys)] to mail now; the caller calls forecast.remember(con, keys, now) once the mail is sent."""
    from . import forecast
    new, kept = [], []
    for r in repeating(store, now, config):
        r["key"] = "repeat:%s:%s" % (r["channel"], word(r["sign"], False))
        (new if forecast._new(con, r["key"], now) else kept).append(r)
    forecast.remember(con, [r["key"] for r in kept], now)        # still going on: not told again while it lasts
    if not new:
        return []
    lines = ["These gauges leave their level and come back to it, again and again (last %d hours):" % (WINDOW // 3600), ""]
    for r in new:
        lines.append("  " + line(r))
        lines.append("      " + ", ".join("%s (%+.0f %%, %d min)" % (when(e["start"]), 100 * e["depth"], e["minutes"]) for e in r["items"][-8:]))
        for o in new + kept:
            n = together(r, o) if o is not r else 0
            if n:
                lines.append("      %d of them at the same moments as %s" % (n, o["label"]))
    if kept:
        lines += ["", "Already told and still repeating:"] + ["  " + line(r) for r in kept]
    lines += ["", "Each one is small and inside every limit, so the DMS and the pressure watch stay quiet; it is the repetition",
              "that is told. A gauge that repeats the same transient follows something that cycles: seen on the IB tower in",
              "April 2026 (dips of 12 % for 50 min, isolated valve by valve by the vacuum group). Mailed once for as long",
              "as it goes on; again only after a day without %d of them in %d hours." % (N, WINDOW // 3600)]
    short = [r["label"] for r in new]
    kinds = sorted({word(r["sign"]) for r in new})
    return [("[SuAI] Repeated pressure %s: %s%s" % (" and ".join(kinds), ", ".join(short[:4]), " and %d more" % (len(short) - 4) if len(short) > 4 else ""),
             "\n".join(lines) + "\n", [r["key"] for r in new])]
