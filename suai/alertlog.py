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


# the task of an alert, from the start of its subject (after "[SuAI] "); the names are those of the report chapters
TASK_OF = (("SAFETY ACTION", "VACUUM"), ("Vacuum rack", "VACUUM"), ("Vacuum:", "VACUUM"), ("Air-leak watch", "VACUUM"), ("Pressure watch", "VACUUM"),
           ("Particle counter", "CLEAN ROOMS"), ("Clean room", "CLEAN ROOMS"), ("Central Building Main Hall", "CLEAN ROOMS"),
           ("O2", "O2 SENSORS"), ("Nitrogen tank", "NITROGEN TANKS"),
           ("POWER", "POWER SUPPLIES (UPS)"), ("Power measurements", "POWER SUPPLIES (UPS)"), ("UPS", "POWER SUPPLIES (UPS)"),
           ("HVAC", "AIR CONDITIONING (HVAC)"), ("Air conditioning", "AIR CONDITIONING (HVAC)"))


def task_of(subject):
    s = subject.replace("[SuAI] ", "", 1)
    return next((task for start, task in TASK_OF if s.startswith(start)), None)


def _line(t, subject, status):
    return "%s UTC  %s%s" % (time.strftime("%d %b %H:%M", time.gmtime(t)), subject.replace("[SuAI] ", "", 1),
                             "" if status.startswith("sent") else "  [%s]" % status if status.startswith(("not resent", "kept"))
                             else "  [NOT DELIVERED: %s]" % status)


def for_tasks(data, t0, t1, tasks):
    """(time the list starts, [(t, subject, status)]) of the alerts of these tasks in [t0, t1)."""
    first, rows = between(data, t0, t1)
    return first, [r for r in rows if task_of(r[1]) in tasks]


def task_sections(data, t0, t1, tasks):
    """{task: text} for every task of the report, and the text of the alerts that belong to no task ("" if none)."""
    first, rows = between(data, t0, t1)
    note = ("(alerts are kept since %s UTC; earlier ones are not listed)\n" % time.strftime("%d %b %Y %H:%M", time.gmtime(first))
            if first > t0 else "")
    out, other = {}, []
    for task in tasks:
        mine = [r for r in rows if task_of(r[1]) == task]
        out[task] = "\n".join(_line(*r) for r in mine) + "\n" if mine else "none\n"
        out[task] += note
    other = [r for r in rows if task_of(r[1]) not in tasks]
    rest = ("ALERTS SENT BY MAIL THAT BELONG TO NO TASK\n" + "".join("  %s\n" % _line(*r) for r in other)) if other else ""
    return out, rest
