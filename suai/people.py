"""Who receives SuAI's mails, and at which alert level; the level of each alert; one mail per alert and per week.

People register on the settings page of the site (name, address, level), through suai.knowweb; they are kept in
people.sqlite in the data folder, never in the repository. Levels:
  HIGH    only the alerts that need someone now (on batteries, safety action, nitrogen tank, servlet frozen, ...)
  MEDIUM  also the alerts to look at within the day (HVAC, pressures, clean rooms, ...)
  LOW     every alert, also the informative ones (one instrument not communicating, venting air, ...)
The reports (weekly, monthly, short weekly mail) go to everyone registered, whatever the level.
The address of mail.conf ("to") keeps receiving everything as before, unless it is registered with a level.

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
    which receives everything unless it is registered with a level."""
    ps = everyone(data)
    known = {p["email"] for p in ps}
    out = [p["email"] for p in ps if level is None or receives(p["level"], level)]
    out += [a.strip() for a in base_to.split(",") if a.strip() and a.strip().lower() not in known]
    return out


# --- levels of the alerts -------------------------------------------------------------------------------------------

def rules(path=CONFIG):
    """[(pattern, level, once_a_week)] from config/alert_levels.csv."""
    out = []
    p = pathlib.Path(path)
    if not p.exists():
        return out
    with open(p, newline="") as f:
        for r in csv.DictReader((line for line in f if not line.startswith("#")), delimiter=";"):
            out.append((r["pattern"].strip(), r["level"].strip().upper(), r.get("once_a_week", "yes").strip().lower() != "no"))
    return out


def level_of(subject, table=None):
    """(level, once_a_week) of an alert from its subject; MEDIUM and once a week when no line matches."""
    s = subject.replace("[SuAI] ", "", 1)
    for pattern, level, once in (rules() if table is None else table):
        if fnmatch.fnmatchcase(s.lower(), pattern.lower()):
            return (level if level in LEVELS else "MEDIUM"), once
    return "MEDIUM", True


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


def first_this_week(data, subject, t):
    """None if the alert was not mailed yet this week (and records it now), else the time it was."""
    db = open_db(data)
    try:
        week, key = week_of(t), key_of(subject)
        row = db.execute("SELECT t FROM sent WHERE week=? AND key=?", (week, key)).fetchone()
        if row:
            return row[0]
        db.execute("INSERT INTO sent VALUES (?,?,?,?)", (week, key, t, subject))
        db.execute("DELETE FROM sent WHERE week<?", ((dt.date.fromisoformat(week) - dt.timedelta(days=70)).isoformat(),))
        db.commit()
        return None
    finally:
        db.close()


def forget(data, subject, t):
    """The alert could not be mailed after all: it may be tried again."""
    db = open_db(data)
    try:
        db.execute("DELETE FROM sent WHERE week=? AND key=?", (week_of(t), key_of(subject)))
        db.commit()
    finally:
        db.close()
