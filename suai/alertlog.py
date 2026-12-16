"""Alerts sent by mail, kept so that the weekly and monthly reports can list them.

Every alert goes through mailer.send, from any task (status, UPS, clean rooms, tanks, leaks, pressures); the
reports themselves are sent with alert=False and are not listed. A send that failed is kept too, with its error.
"""
import pathlib
import sqlite3
import time

SCHEMA = """
CREATE TABLE IF NOT EXISTS alerts (t REAL NOT NULL, subject TEXT NOT NULL, status TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS alerts_t ON alerts(t);
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);
"""


def open_db(data):
    pathlib.Path(data).mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(str(pathlib.Path(data) / "alerts.sqlite"), timeout=30)
    db.executescript(SCHEMA)
    db.execute("INSERT OR IGNORE INTO meta VALUES ('first', ?)", (repr(time.time()),))
    db.commit()
    return db


def record(data, t, subject, status):
    """status: "sent", "refused: ..." or "failed: ..."."""
    db = open_db(data)
    db.execute("INSERT INTO alerts VALUES (?,?,?)", (t, subject, status))
    db.commit()
    db.close()


def between(data, t0, t1):
    db = open_db(data)
    first = float(db.execute("SELECT value FROM meta WHERE key='first'").fetchone()[0])
    rows = db.execute("SELECT t, subject, status FROM alerts WHERE t>=? AND t<? ORDER BY t", (t0, t1)).fetchall()
    db.close()
    return first, rows


def report_section(data, t0, t1):
    first, rows = between(data, t0, t1)
    days = round((t1 - t0) / 86400)
    out = ["ALERTS SENT BY MAIL (last %d days): %s" % (days, len(rows) or "none")]
    if first > t0:
        out.append("  (alerts are kept since %s UTC; earlier ones are not listed)" % time.strftime("%d %b %Y %H:%M", time.gmtime(first)))
    for t, subject, status in rows:
        out.append("  %s UTC  %s%s" % (time.strftime("%d %b %H:%M", time.gmtime(t)), subject.replace("[SuAI] ", ""),
                                       "" if status == "sent" else "  [NOT DELIVERED: %s]" % status))
    return "\n".join(out) + "\n"
