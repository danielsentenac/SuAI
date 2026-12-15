"""Database of the reports sent: one row per weekly or monthly report, with its full text.

Kept in reports.sqlite next to the other stores. The site builder (tools/build_site.py) turns it into the
history pages.
"""
import pathlib
import sqlite3
import time

SCHEMA = """
CREATE TABLE IF NOT EXISTS reports (
    kind TEXT NOT NULL,          -- weekly | monthly
    day TEXT NOT NULL,           -- UTC date of the end of the period, YYYY-MM-DD
    t0 REAL NOT NULL, t1 REAL NOT NULL,
    created REAL NOT NULL,
    mailed INTEGER NOT NULL,     -- 1 when it went out by mail, 0 when only stored
    subject TEXT NOT NULL,
    body TEXT NOT NULL,
    PRIMARY KEY (kind, day)
);
"""
COLS = ("kind", "day", "t0", "t1", "created", "mailed", "subject", "body")


def open_db(data):
    con = sqlite3.connect(str(pathlib.Path(data) / "reports.sqlite"), timeout=30)
    con.executescript(SCHEMA)
    return con


def save(con, kind, t0, t1, subject, body, mailed):
    """Store a report. A report already stored for the same kind and day is replaced, except that a mailed
    one is never replaced by one that was not mailed."""
    day = time.strftime("%Y-%m-%d", time.gmtime(t1))
    old = con.execute("SELECT mailed FROM reports WHERE kind=? AND day=?", (kind, day)).fetchone()
    if old and old[0] and not mailed:
        return False
    con.execute("INSERT OR REPLACE INTO reports VALUES (?,?,?,?,?,?,?,?)", (kind, day, t0, t1, time.time(), int(bool(mailed)), subject, body))
    con.commit()
    return True


def rows(con, kind=None):
    q = "SELECT %s FROM reports %s ORDER BY t1 DESC" % (", ".join(COLS), "WHERE kind=?" if kind else "")
    return [dict(zip(COLS, r)) for r in con.execute(q, (kind,) if kind else ())]
