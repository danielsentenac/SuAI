"""Limits set by a person, with the level of their alert: SuAI watches them as it watches its own rules.

A person says on the knowledge page that a reading must stay above or below a value and how serious it is ("the tank
pressure of CB3 must stay below 1.8 bar, MEDIUM"). The local model reads the channel, the side, the value and the level
out of the message; the person sees them, corrects them and sets the limit: nothing is watched before that, and the
model sets nothing by itself. A limit can also be typed in directly. It is kept on the supervisor computer
(userlimits.sqlite in the data folder), with who set it, when and why, and can be withdrawn on the same page.

A limit set here is added to SuAI's own rules and to the DMS: it replaces none of them, so it cannot make an alert of
SuAI less sensitive. The status watch checks the limits every cycle on the buffer's last reading. A reading beyond its
limit for HOLD seconds is mailed once, at the level the person gave; the episode ends when the reading is back inside
for CLEAR seconds, and a new episode mails again (within the once-a-week rule of the mails, and counted by
suai.recurrence). A channel without data neither starts nor ends an episode.
"""
import pathlib
import sqlite3
import time

from . import people

HOLD = 300         # s beyond the limit before the mail (the delay of most DMS flags)
CLEAR = 600        # s back inside before the episode is over
LEVELS = people.LEVELS
SIDES = ("above", "below")
FAMILY = "Limit set by a person"
SCHEMA = """
CREATE TABLE IF NOT EXISTS limits (
    id INTEGER PRIMARY KEY, channel TEXT NOT NULL, side TEXT NOT NULL, value REAL NOT NULL, level TEXT NOT NULL,
    reason TEXT, who TEXT NOT NULL, created REAL NOT NULL, state TEXT NOT NULL,      -- active | withdrawn
    ended REAL, ended_by TEXT,
    since REAL, mailed REAL, inside REAL, worst REAL                                 -- the episode going on
);
"""


def open_db(data):
    pathlib.Path(data).mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(str(pathlib.Path(data) / "userlimits.sqlite"), timeout=30)
    db.row_factory = sqlite3.Row
    db.executescript(SCHEMA)
    return db


def check(channel, side, value, level, who, known=None):
    """Why this limit cannot be set ('' when it can). known: the channel names SuAI reads."""
    if not (who or "").strip():
        return "a limit needs the name of the person who sets it"
    if side not in SIDES:
        return "the side is 'above' or 'below'"
    if level not in LEVELS:
        return "the level is HIGH, MEDIUM or LOW"
    try:
        v = float(value)
    except (TypeError, ValueError):
        return "the value is not a number"
    if v != v or v in (float("inf"), float("-inf")):
        return "the value is not a number"
    if known is not None and channel not in known:
        return "SuAI reads no channel named %s" % channel
    return ""


def add(db, channel, side, value, level, who, reason="", now=None):
    """Set a limit; the same channel and side set before is replaced (kept as withdrawn). Returns its number."""
    now = now or time.time()
    db.execute("UPDATE limits SET state='withdrawn', ended=?, ended_by=? WHERE channel=? AND side=? AND state='active'",
               (now, "%s (replaced)" % who, channel, side))
    c = db.execute("INSERT INTO limits (channel, side, value, level, reason, who, created, state) VALUES (?,?,?,?,?,?,?,'active')",
                   (channel, side, float(value), level, " ".join((reason or "").split())[:400], who, now))
    db.commit()
    return c.lastrowid


def withdraw(db, i, who, now=None):
    n = db.execute("UPDATE limits SET state='withdrawn', ended=?, ended_by=? WHERE id=? AND state='active'", (now or time.time(), who, i)).rowcount
    db.commit()
    return bool(n)


def rows(db, state="active"):
    return [dict(r) for r in db.execute("SELECT * FROM limits WHERE state=? ORDER BY id", (state,))]


def _num(v):
    try:
        x = float(str(v).strip())
    except (TypeError, ValueError):
        return None
    return None if x != x else x


def beyond(side, x, value):
    return x >= value if side == "above" else x < value


def describe(r):
    return "%s %s %g" % (r["channel"], "at or above" if r["side"] == "above" else "below", r["value"])


def update(db, values, now):
    """One cycle: values {channel: reading}. Returns the limits to mail now [(row, reading)], each once per episode."""
    due = []
    for r in rows(db):
        x = _num(values.get(r["channel"]))
        if x is None:
            continue
        if beyond(r["side"], x, r["value"]):
            since = r["since"] or now
            worst = x if r["worst"] is None else (max if r["side"] == "above" else min)(r["worst"], x)
            mailed = r["mailed"]
            if not mailed and now - since >= HOLD:
                mailed = now
                due.append((dict(r, since=since, worst=worst), x))
            db.execute("UPDATE limits SET since=?, mailed=?, inside=NULL, worst=? WHERE id=?", (since, mailed, worst, r["id"]))
        elif r["since"]:
            inside = r["inside"] or now
            if not r["mailed"] or now - inside >= CLEAR:        # a short excursion never mailed, or an episode over
                db.execute("UPDATE limits SET since=NULL, mailed=NULL, inside=NULL, worst=NULL WHERE id=?", (r["id"],))
            else:
                db.execute("UPDATE limits SET inside=? WHERE id=?", (inside, r["id"]))
    db.commit()
    return due


def mail(r, x):
    """(subject, body) of a limit passed. The subject carries the level its person gave (people.level_of)."""
    side = "at or above" if r["side"] == "above" else "below"
    s = people.Subject("[SuAI] %s: %s %s %g (reads %g)" % (FAMILY, r["channel"], side, r["value"], x), FAMILY, [r["channel"]])
    s.level = r["level"]
    stamp = lambda t: time.strftime("%d %b %Y %H:%M UTC", time.gmtime(t))
    body = ("%s reads %g: %s the limit of %g set by %s on %s.\n"
            "Beyond the limit since %s (%d min); furthest reading since then: %g.\n"
            "Level given with the limit: %s.\n" % (r["channel"], x, side, r["value"], r["who"], stamp(r["created"]).rsplit(" ", 2)[0],
                                                   stamp(r["since"]), round((time.time() - r["since"]) / 60), r["worst"], r["level"]))
    if r["reason"]:
        body += "Why this limit: %s\n" % r["reason"]
    body += ("\nThis limit was set by a person on the knowledge page of SuAI; it is added to SuAI's own rules and to the DMS, "
             "and can be withdrawn there. SuAI only watches: it acts on nothing.\n")
    return s, body


def watch(data, read, now=None, send=None):
    """Called by the status watch each cycle. read(names) -> values in the same order (the buffer's last reading)."""
    db = open_db(data)
    try:
        names = sorted({r["channel"] for r in rows(db)})
        if not names:
            return 0
        due = update(db, dict(zip(names, read(names))), now or time.time())
        for r, x in due:
            if send:
                send(*mail(r, x))
        return len(due)
    finally:
        db.close()
