"""Replay of the status rules on past trend data: what the status watch would have recorded before SuAI existed.

The trend archive keeps one value a second; tools/extract_trend.py turns it into the lowest, mean and highest value
of each minute (one file a day). Here every rule of a task is judged on those minutes with the limits in force today,
the runs of minutes where it breaks become events, and the events are summed up per rule: how often, how long, in how
many weeks, standing or not. A rule is judged on the extremes of the minute, so a state held for a second is seen;
the 10 s poll of the live watch may miss it. Read-only: files in, one sqlite file and a text out.

    python3 -m suai.replay channels [--task VACUUM]                          (the channels to extract from the archive)
    python3 -m suai.replay run --archive FOLDER [FOLDER ...] --out replay.sqlite [--task VACUUM]
    python3 -m suai.replay report --out replay.sqlite [--live /var/lib/suai]
"""
import argparse
import glob
import pathlib
import sqlite3
import time

import numpy as np

GPS_TO_UNIX = 315964800 - 18
STANDING = 0.9                       # share of the time above which a state is standing, not an event
SCHEMA = """
CREATE TABLE IF NOT EXISTS events(channel TEXT, category TEXT, label TEXT, kind TEXT, start REAL, end REAL);
CREATE TABLE IF NOT EXISTS rules(channel TEXT, category TEXT, label TEXT, rule TEXT, lim TEXT, minutes INTEGER, seen INTEGER,
    broken INTEGER, events INTEGER, longest INTEGER, weeks INTEGER, PRIMARY KEY(channel, rule, lim));
CREATE TABLE IF NOT EXISTS span(id INTEGER PRIMARY KEY, t0 REAL, t1 REAL, task TEXT);
"""


def broken(rule, limit, lo, hi):
    """Per minute: True where the rule breaks, False where it holds, and a mask of the minutes with a reading.
    lo, hi: lowest and highest value of each minute. As suai.status.breaks, on the extremes of the minute."""
    lo, hi = np.asarray(lo, float), np.asarray(hi, float)
    seen = np.isfinite(lo) & np.isfinite(hi) & (lo != 255) & (hi != 255)          # 255: the reading is not valid
    with np.errstate(invalid="ignore"):
        if rule.startswith("in:"):
            bad = np.zeros(len(lo), bool)
            for c in rule[3:].split("|"):
                bad |= (lo == float(c)) | (hi == float(c))
        elif rule == "ne0":
            bad = (lo != 0) | (hi != 0)
        elif rule == "ne1":
            bad = (lo != 1) | (hi != 1)
        elif rule == "negative":
            bad = lo < 0
        elif rule in ("ge_max", "above"):
            bad = hi >= float(limit)
        elif rule in ("lt_min", "below"):
            bad = lo < float(limit)
        else:                                                                    # "data": never an anomaly
            bad = np.zeros(len(lo), bool)
    if rule in ("above", "below"):                                               # plant readings: an exact 0 is a gap
        seen &= (lo != 0) | (hi != 0)
    return bad & seen, seen


def runs(mask):
    """[(first index, last index)] of the runs of True."""
    m = np.concatenate(([False], np.asarray(mask, bool), [False]))
    d = np.flatnonzero(m[1:] != m[:-1])
    return list(zip(d[::2], d[1::2] - 1))


def load(folders):
    """(t, {channel: (lo, hi)}) from the day files of these folders (each folder its own channels, the same days)."""
    t, cols = None, {}
    for folder in folders:
        files = sorted(glob.glob(str(pathlib.Path(folder) / "trend_*.npz")))
        if not files:
            continue
        data = [np.load(f) for f in files]
        tt = np.concatenate([d["gps"] for d in data]) + GPS_TO_UNIX
        if t is None:
            t = tt
        names = [str(n) for n in data[0]["names"]]
        lo, hi = np.concatenate([d["vmin"] for d in data]), np.concatenate([d["vmax"] for d in data])
        if len(tt) != len(t) or (tt != t).any():                # another set of days: put on the minutes of the first
            idx = np.searchsorted(tt, t)
            ok = (idx < len(tt)) & (tt[np.minimum(idx, len(tt) - 1)] == t)
            pick = lambda a: np.where(ok[:, None], a[np.minimum(idx, len(tt) - 1)], np.nan)
            lo, hi = pick(lo), pick(hi)
        for k, n in enumerate(names):
            cols[n] = (lo[:, k], hi[:, k])
    return t, cols


def extra_channels(rules):
    """Channels the rules need beside their own: the standby status and the set speed of each turbo pump."""
    from . import status
    return sorted({f(r["channel"]) for r in rules if r["category"] == "TurboSpeed" and r["rule"] == "lt_min"
                   for f in (status.standby_channel, status.set_speed_channel)} - {None})


def in_standby(channel, limit, lo, cols):
    """Per minute: True where a turbo speed below its limit is normal, the pump being in standby at its own standby
    speed (as suai.status.standby_speed). None when the archive does not hold the standby status of the pump."""
    from . import status
    st = cols.get(status.standby_channel(channel) or "")
    if st is None:
        return None
    lo = np.asarray(lo, float)
    on = (np.asarray(st[0], float) == 1) & (np.asarray(st[1], float) == 1)
    wanted = cols.get(status.set_speed_channel(channel) or "")
    with np.errstate(invalid="ignore"):
        fine = lo > status.STANDBY_SHARE * float(limit)
        if wanted is not None:
            w = np.asarray(wanted[0], float)
            fine = np.where(np.isfinite(w) & (w > 0) & (w != 255), lo >= status.STANDBY_NEAR * w, fine)
    return on & fine


def run(db, rules, t, cols, task=""):
    """Judge the rules on the minutes and store events and the summary of each rule. Returns the number of rules judged.
    A turbo pump in standby at its standby speed does not break its speed rule, as in the live watch."""
    db.executescript(SCHEMA)
    db.execute("DELETE FROM events")
    db.execute("DELETE FROM rules")
    n, blind = 0, []
    for r in rules:
        if r["channel"] not in cols:
            continue
        lo, hi = cols[r["channel"]]
        bad, seen = broken(r["rule"], r.get("limit", ""), lo, hi)
        if r["category"] == "TurboSpeed" and r["rule"] == "lt_min":
            ok = in_standby(r["channel"], r.get("limit", ""), lo, cols)
            if ok is None:
                blind.append(r["channel"])
            else:
                bad &= ~ok
        ev = runs(bad)
        for a, b in ev:
            db.execute("INSERT INTO events VALUES (?,?,?,?,?,?)", (r["channel"], r["category"], r["label"], "anomaly", float(t[a]), float(t[b]) + 60))
        for a, b in runs(~seen):
            db.execute("INSERT INTO events VALUES (?,?,?,?,?,?)", (r["channel"], r["category"], r["label"], "nodata", float(t[a]), float(t[b]) + 60))
        weeks = len({int(t[a] // (7 * 86400)) for a, _b in ev})
        db.execute("INSERT OR REPLACE INTO rules VALUES (?,?,?,?,?,?,?,?,?,?,?)", (
            r["channel"], r["category"], r["label"], r["rule"], r.get("limit", ""), len(t), int(seen.sum()), int(bad.sum()),
            len(ev), int(max((b - a + 1 for a, b in ev), default=0)), weeks))
        n += 1
    db.execute("INSERT OR REPLACE INTO span VALUES (1, ?, ?, ?)", (float(t[0]), float(t[-1]) + 60, task))
    db.commit()
    if blind:
        print("%d turbo speed rules judged without the standby status of their pump (not in the archive)" % len(blind))
    return n


def kind_of(row):
    """'never', 'standing' (broken nearly all the time it was read), 'no data', or 'events'."""
    if row["seen"] == 0:
        return "no data"
    if row["broken"] == 0:
        return "never"
    return "standing" if row["broken"] >= STANDING * row["seen"] else "events"


def dur(minutes):
    return "%d min" % minutes if minutes < 120 else "%.0f h" % (minutes / 60) if minutes < 2880 else "%.1f d" % (minutes / 1440)


def live_shares(data, t0=None):
    """{channel: (events, seconds not normal, seconds followed)} from the live status watch."""
    p = pathlib.Path(data) / "status.sqlite"
    con = sqlite3.connect("file:%s?mode=ro" % p, uri=True)
    first = float(con.execute("SELECT value FROM meta WHERE key='first_poll'").fetchone()[0])
    now, out = time.time(), {}
    for ch, st, en, pre in con.execute("SELECT channel, start, end, preexisting FROM events WHERE kind='anomaly'"):
        n, s = out.get(ch, (0, 0.0))
        out[ch] = (n + (0 if pre else 1), s + (en or now) - max(st, first))
    con.close()
    return {c: (n, s, now - first) for c, (n, s) in out.items()}, first, now


def report(db, live=None):
    db.row_factory = sqlite3.Row
    t0, t1, task = db.execute("SELECT t0, t1, task FROM span").fetchone()
    day = lambda t: time.strftime("%d %b %Y", time.gmtime(t)).lstrip("0")
    rows = db.execute("SELECT * FROM rules").fetchall()
    kinds = {}
    for r in rows:
        kinds.setdefault(kind_of(r), []).append(r)
    out = ["REPLAY OF THE %s STATUS RULES, %s to %s (%d days, limits in force today)" % (task or "", day(t0), day(t1 - 1), round((t1 - t0) / 86400)),
           "%d rules judged: %d never broke, %d broke at times, %d standing (not normal %d %% of the time or more), %d without any reading." % (
               len(rows), len(kinds.get("never", [])), len(kinds.get("events", [])), len(kinds.get("standing", [])), round(100 * STANDING), len(kinds.get("no data", [])))]
    name = lambda r: "%-52s %-14s %s" % (r["channel"], r["category"][:14], ("%s %s" % (r["rule"], r["lim"])).strip()[:22])
    out.append("\nBROKE AT TIMES (most time first): events, minutes not normal, share, longest, weeks with an event")
    for r in sorted(kinds.get("events", []), key=lambda r: -r["broken"]):
        out.append("  %s  %4d ev  %8s  %5.1f %%  longest %s  %d wk" % (name(r), r["events"], dur(r["broken"]), 100.0 * r["broken"] / r["seen"], dur(r["longest"]), r["weeks"]))
    out.append("\nSTANDING")
    for r in sorted(kinds.get("standing", []), key=lambda r: r["channel"]):
        out.append("  %s  %5.1f %% of %s read" % (name(r), 100.0 * r["broken"] / r["seen"], dur(r["seen"])))
    out.append("\nWITHOUT ANY READING IN THE ARCHIVE")
    out += ["  " + name(r) for r in sorted(kinds.get("no data", []), key=lambda r: r["channel"])]
    if live:
        shares, first, now = live_shares(live)
        past = {r["channel"]: r for r in rows}
        out.append("\nAGAINST THE LIVE WATCH (%s to %s)" % (day(first), day(now)))
        new = sorted(c for c, (n, s, tot) in shares.items() if c in past and kind_of(past[c]) == "never")
        out.append("Not normal since SuAI watches, never in the replayed month: %d" % len(new))
        out += ["  %-52s live: %d events, %s not normal" % (c, shares[c][0], dur(shares[c][1] / 60)) for c in new]
        gone = sorted(r["channel"] for r in rows if kind_of(r) in ("events", "standing") and r["channel"] not in shares)
        out.append("Not normal in the replayed month, never since SuAI watches: %d" % len(gone))
        out += ["  %-52s replay: %s, %d events, %s not normal" % (c, kind_of(past[c]), past[c]["events"], dur(past[c]["broken"])) for c in gone]
        both = sorted(r["channel"] for r in rows if kind_of(r) == "standing" and r["channel"] in shares and shares[r["channel"]][1] >= STANDING * shares[r["channel"]][2])
        out.append("Standing in both: %d" % len(both))
    return "\n".join(out)


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("what", choices=("run", "report", "channels"))
    p.add_argument("--archive", nargs="+", default=[])
    p.add_argument("--out", help="the sqlite file of the replay (run, report)")
    p.add_argument("--task", default="VACUUM")
    p.add_argument("--rules", default=str(pathlib.Path(__file__).resolve().parent.parent / "config" / "status_rules.csv"))
    p.add_argument("--live", default=None, help="data folder of the live watch, to compare with")
    a = p.parse_args()
    if a.what in ("run", "channels"):
        from . import instability, status, statuswatch
        skip, out = instability.not_installed(), statuswatch.not_virgo()
        rules = [r for r in status.load_rules(a.rules) if instability.task_of(r["channel"], r["category"]) == a.task
                 and not r["channel"].startswith(skip)
                 and (r["channel"].endswith("_RackStatus") or not out(r["channel"]))]     # not Virgo: only the rack is told
    if a.what == "channels":                                                              # the list to extract from the archive
        print("\n".join(sorted({r["channel"] for r in rules} | set(extra_channels(rules)))))
        return
    if not a.out:
        p.error("--out is needed")
    db = sqlite3.connect(a.out)
    if a.what == "run":
        t, cols = load(a.archive)
        print("%d rules judged of %d, on %d minutes" % (run(db, rules, t, cols, a.task), len(rules), len(t)))
    print(report(db, a.live))


if __name__ == "__main__":
    main()
