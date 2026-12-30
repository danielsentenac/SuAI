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
    if "keys" not in [c[1] for c in db.execute("PRAGMA table_info(alerts)")]:
        db.execute("ALTER TABLE alerts ADD COLUMN keys TEXT")         # the units the alert names (people.keys_of), as JSON
    db.execute("INSERT OR IGNORE INTO meta VALUES ('first', ?)", (repr(time.time()),))
    db.commit()
    return db


def record(data, t, subject, status):
    """status: "sent", "refused: ..." or "failed: ..."."""
    db = open_db(data)
    import json
    from . import people
    db.execute("INSERT INTO alerts (t, subject, status, keys) VALUES (?,?,?,?)", (t, str(subject), status, json.dumps(people.keys_of(subject))))
    db.commit()
    db.close()


def between(data, t0, t1):
    db = open_db(data)
    first = float(db.execute("SELECT value FROM meta WHERE key='first'").fetchone()[0])
    rows = db.execute("SELECT t, subject, status FROM alerts WHERE t>=? AND t<? ORDER BY t", (t0, t1)).fetchall()
    db.close()
    return first, rows


# the task of an alert, from the start of its subject (after "[SuAI] "); the names are those of the report chapters
TASK_OF = (("SAFETY ACTION", "VACUUM"), ("Vacuum rack", "VACUUM"), ("Vacuum:", "VACUUM"), ("Air-leak watch", "VACUUM"), ("Pressure watch", "VACUUM"), ("Repeated pressure", "VACUUM"), ("Gas analyser", "VACUUM"),
           ("Particle counter", "CLEAN ROOMS"), ("Clean room", "CLEAN ROOMS"), ("Central Building Main Hall", "CLEAN ROOMS"),
           ("Forecast: Nitrogen tank", "NITROGEN TANKS"), ("Unsteady reading (HVAC)", "AIR CONDITIONING (HVAC)"),
           ("Unsteady reading (nitrogen tank)", "NITROGEN TANKS"), ("Unsteady reading", "VACUUM"), ("Forecast: HVAC", "AIR CONDITIONING (HVAC)"), ("Forecast:", "VACUUM"), ("DMS limits:", "VACUUM"),
           ("O2", "O2 SENSORS"), ("Nitrogen tank", "NITROGEN TANKS"),
           ("POWER", "POWER SUPPLIES (UPS)"), ("Power measurements", "POWER SUPPLIES (UPS)"), ("UPS", "POWER SUPPLIES (UPS)"),
           ("HVAC", "AIR CONDITIONING (HVAC)"), ("Air conditioning", "AIR CONDITIONING (HVAC)"))


def task_of(subject):
    s = subject.replace("[SuAI] ", "", 1)
    return next((task for start, task in TASK_OF if s.startswith(start)), None)


# a loss of units of several tasks at once ("Lost at once ...", "Found missing after ..."): the tasks of the units it names
TOGETHER = ("Lost at once", "Found missing after")
UNIT_TASK = (("UPS", "POWER SUPPLIES (UPS)"), ("ELE_", "POWER SUPPLIES (UPS)"), ("PCOUNTER", "CLEAN ROOMS"), ("HVAC", "AIR CONDITIONING (HVAC)"),
             ("O2", "O2 SENSORS"), ("LN2", "NITROGEN TANKS"))


def tasks_of(subject):
    """The tasks of an alert: one, or for a loss of units of several tasks, those of the units it names."""
    one = task_of(subject)
    s = subject.replace("[SuAI] ", "", 1)
    if one or not s.startswith(TOGETHER):
        return [one] if one else []
    units = s.split(": ", 1)[1].split(" (")[0].split(", ") if ": " in s else []
    found = []
    for u in units:
        t = next((task for key, task in UNIT_TASK if key in u.upper()), "VACUUM")
        found += [t] if t not in found else []
    return found


SERVLET = ("[SuAI] Channel servlet frozen", "[SuAI] Channel servlet back")


def in_blind(t, blind, before=60, after=900):
    """Within a spell when SuAI read nothing, or just after it (the servlet "back" comes when the readings do)."""
    return any(a - before <= t <= b + after for a, b in blind)


def _line(t, subject, status):
    return "%s UTC  %s%s" % (time.strftime("%d %b %H:%M", time.gmtime(t)), subject.replace("[SuAI] ", "", 1),
                             "" if status.startswith("sent") else "  [%s]" % status if status.startswith(("not resent", "kept"))
                             else "  [NOT DELIVERED: %s]" % status)


def for_tasks(data, t0, t1, tasks):
    """(time the list starts, [(t, subject, status)]) of the alerts of these tasks in [t0, t1)."""
    first, rows = between(data, t0, t1)
    return first, [r for r in rows if task_of(r[1]) in tasks]


def task_sections(data, t0, t1, tasks, blind=()):
    """{task: text} for every task of the report, and the text of the alerts that belong to no task ("" if none).
    blind: SuAI's spells without readings [(start, end)]; the channel servlet alerts of those spells are one line
    (the spells are listed in their own section)."""
    first, rows = between(data, t0, t1)
    folded = [r for r in rows if r[1].startswith(SERVLET) and in_blind(r[0], blind)]
    rows = [r for r in rows if r not in folded]
    note = ("(alerts are kept since %s UTC; earlier ones are not listed)\n" % time.strftime("%d %b %Y %H:%M", time.gmtime(first))
            if first > t0 else "")
    out, other = {}, []
    for task in tasks:
        mine = [r for r in rows if task in tasks_of(r[1])]
        out[task] = "\n".join(_line(*r) for r in mine) + "\n" if mine else "none\n"
        out[task] += note
    other = [r for r in rows if not set(tasks_of(r[1])) & set(tasks)]
    lines = ["  %s\n" % _line(*r) for r in other]
    if folded:
        lines.append("  %d channel servlet alerts (frozen / back) during SuAI's spells without readings, %s: see SUAI WITHOUT READINGS\n" % (
            len(folded), ", ".join(dict.fromkeys(time.strftime("%d %b", time.gmtime(r[0])) for r in folded))))
    rest = ("ALERTS SENT BY MAIL THAT BELONG TO NO TASK\n" + "".join(lines)) if lines else ""
    return out, rest
