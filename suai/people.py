"""Who receives SuAI's mails, and at which alert level; the level of each alert; one mail per alert and per week.

People register on the settings page of the site (name, address, level), through suai.knowweb; they are kept in
people.sqlite in the data folder, never in the repository. Levels:
  HIGH    only the alerts that need someone now (on batteries, safety action, nitrogen tank, servlet frozen, ...)
  MEDIUM  also the alerts to look at within the day (HVAC, pressures, clean rooms, ...)
  LOW     every alert, also the informative ones (one instrument not communicating, venting air, ...)
The reports (weekly, monthly, short weekly mail) go to everyone registered, whatever the level.
The address of mail.conf ("to") receives everything only while nobody is registered.

The level of an alert comes from config/alert_levels.csv: the first line whose pattern matches the subject (without
"[SuAI] "; * stands for any text) gives it. The same file says whether the once-a-week rule applies: an alert mailed
in a week (Monday 00:00 to Sunday, time of Rome) is not mailed again that week, the same alert being the same subject
once its figures are left out ("HVAC: 1500 W fiber lab cold 17.0" and "... cold 16.5" are the same alert). It does
not apply to the watches that mail each new item once by themselves (pressure watch, tower venting, ...).
"""
import csv
import datetime as dt
import fnmatch
import pathlib
import re
import sqlite3
import time
from zoneinfo import ZoneInfo

LEVELS = ("HIGH", "MEDIUM", "LOW")
ROME = ZoneInfo("Europe/Rome")
CONFIG = pathlib.Path(__file__).resolve().parent.parent / "config" / "alert_levels.csv"
EMAIL = re.compile(r"^[A-Za-z0-9._%+-]+@([A-Za-z0-9-]+\.)+[A-Za-z]{2,}$")
SCHEMA = """
CREATE TABLE IF NOT EXISTS people (email TEXT PRIMARY KEY, name TEXT NOT NULL, level TEXT NOT NULL, added REAL, changed REAL);
CREATE TABLE IF NOT EXISTS sent (week TEXT, key TEXT, t REAL, subject TEXT, PRIMARY KEY (week, key));
"""


def open_db(data):
    pathlib.Path(data).mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(str(pathlib.Path(data) / "people.sqlite"), timeout=30)
    db.executescript(SCHEMA)
    return db


# --- people -------------------------------------------------------------------------------------------------------

def register(data, name, email, level):
    """Add or change a person (the address is the key). Returns "added" or "changed"."""
    name, email, level = " ".join(name.split())[:60], email.strip().lower(), level.upper()
    if not name or not EMAIL.match(email) or level not in LEVELS:
        raise ValueError("a name, a valid address and a level (HIGH, MEDIUM or LOW) are needed")
    db = open_db(data)
    try:
        old = db.execute("SELECT added FROM people WHERE email=?", (email,)).fetchone()
        now = time.time()
        db.execute("INSERT OR REPLACE INTO people VALUES (?,?,?,?,?)", (email, name, level, old[0] if old else now, now))
        db.commit()
        return "changed" if old else "added"
    finally:
        db.close()


def remove(data, email):
    db = open_db(data)
    try:
        n = db.execute("DELETE FROM people WHERE email=?", (email.strip().lower(),)).rowcount
        db.commit()
        return n > 0
    finally:
        db.close()


def everyone(data):
    """[dict(email, name, level, added, changed)] by name."""
    if not (pathlib.Path(data) / "people.sqlite").exists():
        return []
    db = open_db(data)
    try:
        return [dict(zip(("email", "name", "level", "added", "changed"), r))
                for r in db.execute("SELECT email, name, level, added, changed FROM people ORDER BY name COLLATE NOCASE")]
    finally:
        db.close()


def mask(email):
    """d...@ego-gw.it: the site shows no full address."""
    user, _, dom = email.partition("@")
    return "%s...@%s" % (user[:1], dom)


def receives(person_level, alert_level):
    return LEVELS.index(alert_level) <= LEVELS.index(person_level)


def recipients(data, base_to, level=None):
    """Addresses for an alert of `level`, or for a report (level None: everyone). base_to: the "to" of mail.conf,
    used only while nobody is registered."""
    ps = everyone(data)
    if not ps:
        return [a.strip() for a in base_to.split(",") if a.strip()]
    return [p["email"] for p in ps if level is None or receives(p["level"], level)]


# --- levels of the alerts -------------------------------------------------------------------------------------------

def rules(path=CONFIG):
    """[(pattern, level, once)] from config/alert_levels.csv; once: "week", "day" or False (column once_a_week:
    yes, day, no)."""
    out = []
    p = pathlib.Path(path)
    if not p.exists():
        return out
    with open(p, newline="") as f:
        for r in csv.DictReader((line for line in f if not line.startswith("#")), delimiter=";"):
            once = r.get("once_a_week", "yes").strip().lower()
            out.append((r["pattern"].strip(), r["level"].strip().upper(), False if once == "no" else "day" if once == "day" else "week"))
    return out


FIXED = ("safety action triggered*", "o2 alarm*")       # alerts whose level is never lowered from what was learned
NAMES = {3: "HIGH", 2: "MEDIUM", 1: "LOW"}
# Alerts that tell a new event each time, never the same state again: a UPS that goes on battery after it recharged is a
# new discharge, however often it comes (three times from 100 % on 21-24 Dec 2026). They are not "repeating" (said 26 Dec 2026).
EVENTS = ("ups on battery*", "ups battery low*", "power:*", "lost at once*", "channel servlet frozen*", "pressure watch*", "air-leak watch*")


def fixed(subject):
    s = subject.replace("[SuAI] ", "", 1).lower()
    return any(fnmatch.fnmatchcase(s, p) for p in FIXED)


def event(subject):
    s = subject.replace("[SuAI] ", "", 1).lower()
    return any(fnmatch.fnmatchcase(s, p) for p in EVENTS)


def file_level(subject, table=None):
    """(level, once) of an alert from its subject as config/alert_levels.csv gives it, once being "week", "day" or
    False; MEDIUM and once a week when no line matches."""
    s = subject.replace("[SuAI] ", "", 1)
    for pattern, level, once in (rules() if table is None else table):
        if fnmatch.fnmatchcase(s.lower(), pattern.lower()):
            return (level if level in LEVELS else "MEDIUM"), once
    return "MEDIUM", "week"


def level_of(subject, table=None):
    """(level, once) of an alert: the level of the file, or the one a person accepted because the alert repeats week
    after week (suai.tuning, file "alert_levels"). A change of level is kept per unit (keys_of: "ups on battery |
    n1500_ups1"); a mail that names several units has the highest level among them, so it is lowered only when
    every unit it names was."""
    given = getattr(subject, "level", None)                       # a limit set by a person carries its own level
    if given in LEVELS:
        return given, "week"
    level, once = file_level(subject, table)
    if table is None and not fixed(subject):
        from . import tuning
        over = tuning.overlay(tuning.LEVEL_FILE)
        if over:
            got = [NAMES.get(int(over[(k, "level")][0]), level) if (k, "level") in over else level for k in keys_of(subject)]
            level = min(got, key=LEVELS.index)
    return level, once


# --- once a week ----------------------------------------------------------------------------------------------------

def week_of(t):
    """The week of an alert: the date of its Monday, time of Rome."""
    d = dt.datetime.fromtimestamp(t, ROME).date()
    return (d - dt.timedelta(days=d.weekday())).isoformat()


def key_of(subject):
    """The alert without its figures: numbers standing alone (values, counts, durations) are left out; numbers inside
    names (TB_UPS1, LAB1500N_2, 900N) are kept."""
    s = subject.replace("[SuAI] ", "", 1)
    s = re.sub(r"(?<![\w.])[-+]?\d+(?:\.\d+)?(?:e[-+]?\d+)?(?![\w])", "#", s, flags=re.I)
    return " ".join(s.lower().split())


class Subject(str):
    """A mail subject that names its units. The once-a-week rule then counts the units under one heading (family), not
    the wording: the same units in another order, or some of them again, are not mailed twice in the week."""

    def __new__(cls, text, family, items):
        s = str.__new__(cls, text)
        s.family, s.items = family, tuple(dict.fromkeys(items))
        return s


def keys_of(subject):
    """The keys an alert is kept under in a week: one per unit when the subject names its units, else one."""
    items = getattr(subject, "items", None)
    if not items:
        return [key_of(subject)]
    fam = key_of(subject.family)
    return ["%s | %s" % (fam, " ".join(str(i).lower().split())) for i in items]


def day_start(t):
    """Midnight (time of Rome) of the day of t, as a unix time."""
    d = dt.datetime.fromtimestamp(t, ROME)
    return d.replace(hour=0, minute=0, second=0, microsecond=0).timestamp()


def period_of(t, once="week"):
    """The period an alert is mailed once in: its week (the date of its Monday), or its day ("day:" and the date),
    time of Rome."""
    return "day:" + dt.datetime.fromtimestamp(t, ROME).date().isoformat() if once == "day" else week_of(t)


def first_this_week(data, subject, t, once="week"):
    """None if the alert was not mailed yet this week (and records it now), else the time it was. An alert that names
    its units (Subject) counts as mailed when every unit it names was already mailed under its heading this week.
    once="day": the same within the day."""
    db = open_db(data)
    try:
        week, keys = period_of(t, once), keys_of(subject)
        rows = [db.execute("SELECT t FROM sent WHERE week=? AND key=?", (week, k)).fetchone() for k in keys]
        if all(rows):
            return min(r[0] for r in rows)
        db.executemany("INSERT OR IGNORE INTO sent VALUES (?,?,?,?)", [(week, k, t, str(subject)) for k in keys])
        old = (dt.date.fromisoformat(week_of(t)) - dt.timedelta(days=70)).isoformat()
        db.execute("DELETE FROM sent WHERE week<? OR (week LIKE 'day:%' AND week<?)", (old, "day:" + old))
        db.commit()
        return None
    finally:
        db.close()


def forget(data, subject, t, once="week"):
    """The alert could not be mailed after all: it may be tried again."""
    db = open_db(data)
    try:
        db.executemany("DELETE FROM sent WHERE week=? AND key=? AND t=?", [(period_of(t, once), k, t) for k in keys_of(subject)])
        db.commit()
    finally:
        db.close()
