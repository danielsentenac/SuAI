"""Phase-separator valves of the big cryotraps (CV01, CV02 of LN2WE, LN2NE, LN2WI, LN2NI): do they still move?

The valves keep the phase-separator level around 50 % by opening and closing; a valve frozen at one position stops
moving while its reading stays above 0, so "above 0" says nothing. This watch learns how each valve moves, day by day:
minutes in which it moved (its reading changed by more than STEP within the minute or from the minute before), number
of moves, range of opening, and the spells during which it did not move at all. Once LEARN days are known, a valve
still for longer than the longest still spell seen times MARGIN (and at least MIN_STILL) is reported as possibly
blocked. Before that it is only described. Read only; nothing is mailed.

Run:  python3 -m suai.cryovalves daily --data /var/lib/suai      (in the daily unit)
"""
import argparse
import pathlib
import sqlite3
import time

import numpy as np

from .store import Store

VALVES = ["VAC_LN2%s_CV0%d" % (s, i) for s in ("WE", "NE", "WI", "NI") for i in (1, 2)]
STEP = 0.5          # change of the reading (opening units) that counts as a move; below it is the reading's noise
LEARN = 1           # days of history before a valve can be called blocked (one day shows its rhythm)
MARGIN = 2.0        # still for longer than MARGIN x the longest still spell seen...
MIN_STILL = 6 * 3600  # ...and at least this long
SCHEMA = """
CREATE TABLE IF NOT EXISTS days (day INTEGER, channel TEXT, minutes INTEGER, moving INTEGER, moves INTEGER, lo REAL, hi REAL,
                                 PRIMARY KEY (day, channel));
CREATE TABLE IF NOT EXISTS spells (channel TEXT, start REAL, end REAL, PRIMARY KEY (channel, start));   -- still spells, ended
CREATE TABLE IF NOT EXISTS state (channel TEXT PRIMARY KEY, last_move REAL, still_since REAL, seen REAL);
"""


def open_db(data):
    db = sqlite3.connect(str(pathlib.Path(data) / "cryovalves.sqlite"), timeout=30)
    db.executescript(SCHEMA)
    return db


def moving_minutes(lo, mean, hi):
    """Minutes in which the valve moved: a spread within the minute, or a step from the minute before, above STEP."""
    ok = np.isfinite(mean)
    spread = np.where(ok, hi - lo, 0) > STEP
    step = np.zeros(len(mean), bool)
    idx = np.where(ok)[0]
    if len(idx) > 1:
        step[idx[1:]] = np.abs(np.diff(mean[idx])) > STEP
    return (spread | step) & ok


def learn_day(db, store, day):
    """Add one UTC day (day number) to what is known. Returns the number of valves with readings that day."""
    t0, t1 = day * 86400.0, (day + 1) * 86400.0
    m = store.read_minutes(VALVES, t0 - 60, t1)
    t = np.asarray(m["t"], float)
    done = 0
    for i, ch in enumerate(VALVES):
        if not len(t):
            break
        lo, mean, hi = m["min"][:, i], m["mean"][:, i], m["max"][:, i]
        ok = np.isfinite(mean)
        mov = moving_minutes(lo, mean, hi)
        inday = t >= t0
        if not (ok & inday).any():
            continue
        done += 1
        runs = np.diff(np.concatenate([[0], (mov & inday).astype(int), [0]]))
        db.execute("INSERT OR REPLACE INTO days VALUES (?,?,?,?,?,?,?)", (day, ch, int((ok & inday).sum()), int((mov & inday).sum()),
                                                                         int((runs == 1).sum()), float(np.nanmin(lo[ok & inday])),
                                                                         float(np.nanmax(hi[ok & inday]))))
        st = db.execute("SELECT last_move, still_since, seen FROM state WHERE channel=?", (ch,)).fetchone()
        last_move, still_since, seen = st if st else (None, None, None)
        if seen is not None and seen >= t1:
            continue                                            # this day was already followed
        for k in np.where(ok & inday)[0]:
            if mov[k]:
                if still_since is not None and t[k] - still_since >= 3600:
                    db.execute("INSERT OR IGNORE INTO spells VALUES (?,?,?)", (ch, still_since, float(t[k])))
                last_move, still_since = float(t[k]), None
            elif still_since is None:
                still_since = float(t[k])
        db.execute("INSERT OR REPLACE INTO state VALUES (?,?,?,?)", (ch, last_move, still_since, t1))
    db.commit()
    return done


def daily(data, now=None, back=3):
    """Learn the days not yet learned (the last `back` complete days at most, more at the first run)."""
    now = now or time.time()
    db, store = open_db(data), Store(data)
    last = db.execute("SELECT MAX(day) FROM days").fetchone()[0]
    today = int(now // 86400)
    first = (last + 1) if last is not None else today - 14
    n = 0
    for day in range(max(first, today - 90), today):
        n += learn_day(db, store, day) > 0
    return n


def judge(db, now):
    """Per valve: dict(channel, days, moving share, moves per day, range, last move, still now, longest still, limit, blocked)."""
    out = []
    for ch in VALVES:
        rows = db.execute("SELECT minutes, moving, moves, lo, hi FROM days WHERE channel=? ORDER BY day", (ch,)).fetchall()
        if not rows:
            out.append(dict(channel=ch, days=0))
            continue
        st = db.execute("SELECT last_move, still_since, seen FROM state WHERE channel=?", (ch,)).fetchone() or (None, None, None)
        longest = db.execute("SELECT MAX(end - start) FROM spells WHERE channel=?", (ch,)).fetchone()[0] or 0.0
        still = (st[2] - st[1]) if st[1] is not None and st[2] else 0.0
        limit = max(MIN_STILL, MARGIN * longest) if len(rows) >= LEARN else None
        out.append(dict(channel=ch, days=len(rows), moving=sum(r[1] for r in rows) / max(1, sum(r[0] for r in rows)),
                        moves=sum(r[2] for r in rows) / len(rows), lo=min(r[3] for r in rows), hi=max(r[4] for r in rows),
                        last_move=st[0], still=still, longest=longest, limit=limit, blocked=limit is not None and still > limit))
    return out


def _dur(s):
    return "%.0f min" % (s / 60) if s < 5400 else "%.1f h" % (s / 3600) if s < 172800 else "%.1f days" % (s / 86400)


def section(rows):
    out = ["  Phase-separator valves CV01/CV02 of the big cryotraps (do they still move? learned from their own history; "
           "the level LT01_PS_LEVEL is checked against the DMS 40-60 %):"]
    for r in rows:
        name = r["channel"].replace("VAC_", "")
        if not r["days"]:
            out.append("    %-12s no reading yet" % name)
            continue
        state = ("MAY BE BLOCKED: not moved for %s, longer than %s (twice the longest still spell seen, %s)"
                 % (_dur(r["still"]), _dur(r["limit"]), _dur(r["longest"])) if r["blocked"] else
                 "still for %s now" % _dur(r["still"]) if r["still"] >= 3600 else "moving")
        learn = ("; learning: %d of %d days before a valve can be called blocked" % (r["days"], LEARN)) if r["limit"] is None else ""
        out.append("    %-12s %s; moved %.0f %% of the minutes, %.0f moves a day, opening %.0f to %.0f; longest still spell %s%s%s" % (
            name, state, 100 * r["moving"], r["moves"], r["lo"], r["hi"], _dur(r["longest"]) if r["longest"] else "none above 1 h",
            ", last move %s UTC" % time.strftime("%d %b %H:%M", time.gmtime(r["last_move"])) if r["last_move"] else "", learn))
    return out


def report_section(data, now, days=7):
    p = pathlib.Path(data) / "cryovalves.sqlite"
    if not p.exists():
        return ""
    return "\n".join(section(judge(open_db(data), now))) + "\n"


def main():
    p = argparse.ArgumentParser(prog="suai.cryovalves")
    p.add_argument("cmd", choices=("daily", "show"))
    p.add_argument("--data", default="/var/lib/suai")
    a = p.parse_args()
    if a.cmd == "daily":
        print("%d day(s) learned" % daily(a.data))
    print(report_section(a.data, time.time()), end="")


if __name__ == "__main__":
    main()
