"""The alerts of one event in one mail.

One event sends a series of alerts about the same place: on 29 Dec 2026 the UPS maintenance at the squeezing input gave
six mails in 40 minutes (wrong readings, units lost at once, a rack, data missing twice, units lost again). The first
alert about a place is mailed at once, as before. An alert about a place that had an alert in the last OPEN seconds is
kept instead, and the alerts kept for a place go out together, in one mail, when the place has given nothing new for
QUIET seconds, or MAX seconds after the first one kept. A HIGH alert is never kept. An alert that names no place
(config/places.csv) is mailed at once.

The alerts kept are in pack.sqlite; each is in the list of alerts at once, marked "kept: one mail with ...". A pack of
one alert is that alert, mailed late with a line saying so. A pack is sent by the status watch (each cycle) or by the
next mail of any task.
"""
import json
import pathlib
import sqlite3
import time

OPEN = 2 * 3600        # an alert about a place within this of the last alert about it belongs to the same event
QUIET = 20 * 60        # the alerts kept are sent when the place has given nothing new for this long
MAX = 45 * 60          # or this long after the first one kept
TRIES = 3              # a pack that cannot be sent is tried this many times
FAMILY = "More on"
ORDER = ("HIGH", "MEDIUM", "LOW")
SCHEMA = """
CREATE TABLE IF NOT EXISTS places (place TEXT PRIMARY KEY, t REAL);
CREATE TABLE IF NOT EXISTS kept (id INTEGER PRIMARY KEY, t REAL, place TEXT, level TEXT, subject TEXT, family TEXT, items TEXT,
                                 given TEXT, body TEXT, tries INTEGER DEFAULT 0);
"""
_asked = [0.0]


def open_db(data):
    pathlib.Path(data).mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(str(pathlib.Path(data) / "pack.sqlite"), timeout=30, isolation_level=None)
    db.executescript(SCHEMA)
    return db


def _hm(t):
    return time.strftime("%H:%M", time.gmtime(t))


def keep(data, subject, body, level, now):
    """Decide for one alert about to be mailed. Returns None when it is to be mailed now, else (place, time by which
    the mail of the place goes) once the alert is kept."""
    from . import logcross
    s = str(subject).replace("[SuAI] ", "", 1)
    if s.startswith(logcross.SKIP):
        return None
    places = logcross.where(s.split("; already silent")[0])
    if not places:
        return None
    db = open_db(data)
    try:
        db.execute("BEGIN IMMEDIATE")
        last = dict(db.execute("SELECT place, t FROM places"))
        near = [p for p in places if p in last and 0 <= now - last[p] <= OPEN]
        db.executemany("INSERT OR REPLACE INTO places VALUES (?,?)", [(p, now) for p in places])
        if not near or level == "HIGH":
            db.execute("COMMIT")
            return None
        place = near[0]
        db.execute("INSERT INTO kept (t, place, level, subject, family, items, given, body) VALUES (?,?,?,?,?,?,?,?)", (
            now, place, level, str(subject), getattr(subject, "family", None), json.dumps(list(getattr(subject, "items", None) or [])),
            getattr(subject, "level", None), body))
        first = db.execute("SELECT min(t) FROM kept WHERE place=?", (place,)).fetchone()[0]
        db.execute("COMMIT")
        return place, min(now + QUIET, first + MAX)
    finally:
        db.close()


def waiting(data):
    """[(time kept, place, subject)] of the alerts kept and not sent yet."""
    db = open_db(data)
    try:
        return db.execute("SELECT t, place, subject FROM kept ORDER BY t, id").fetchall()
    finally:
        db.close()


def _due(data, now):
    """{place: [rows]} of the packs to send now, taken out of the table (two tasks never send the same one)."""
    cols = ("id", "t", "place", "level", "subject", "family", "items", "given", "body", "tries")
    db = open_db(data)
    try:
        db.execute("BEGIN IMMEDIATE")
        rows = [dict(zip(cols, r)) for r in db.execute("SELECT %s FROM kept ORDER BY t, id" % ", ".join(cols))]
        out = {}
        for r in rows:
            out.setdefault(r["place"], []).append(r)
        out = {p: rs for p, rs in out.items() if now - rs[-1]["t"] >= QUIET or now - rs[0]["t"] >= MAX}
        db.executemany("DELETE FROM kept WHERE id=?", [(r["id"],) for rs in out.values() for r in rs])
        db.execute("COMMIT")
        return out
    finally:
        db.close()


def _back(data, rows):
    """Put back the alerts of a pack that could not be sent; after TRIES they are given up, and the list of alerts says so."""
    from . import alertlog
    for r in rows:
        if r["tries"] + 1 >= TRIES:
            try:
                alertlog.record(data, time.time(), _subject(r), "dropped: kept for one mail that could not be sent")
            except Exception:
                pass
    db = open_db(data)
    try:
        db.executemany("INSERT INTO kept (t, place, level, subject, family, items, given, body, tries) VALUES (?,?,?,?,?,?,?,?,?)", [(
            r["t"], r["place"], r["level"], r["subject"], r["family"], r["items"], r["given"], r["body"], r["tries"] + 1)
            for r in rows if r["tries"] + 1 < TRIES])
    finally:
        db.close()


def _subject(r):
    """The subject of an alert kept, with what it carried (its units, its level when a person gave it)."""
    from . import people
    s = people.Subject(r["subject"], r["family"], json.loads(r["items"] or "[]")) if r["family"] else r["subject"]
    if r["given"] and r["family"]:
        s.level = r["given"]
    return s


def mail(data, place, rows, now):
    """(subject, body) of the mail of several alerts kept for a place. Its level is the lowest of its alerts: it goes
    to the people who receive every one of them."""
    from . import logcross, people, recurrence
    top = max((r["level"] for r in rows), key=lambda l: ORDER.index(l) if l in ORDER else 1)
    subject = people.Subject("[SuAI] More on %s: %d alerts, %s to %s UTC" % (place, len(rows), _hm(rows[0]["t"]), _hm(rows[-1]["t"])),
                             FAMILY, ["%s %d" % (place, rows[0]["id"])])
    subject.level = top
    lines = ["%d alerts about %s between %s and %s UTC (%s), kept to make one mail: an alert about a place that had another one in the"
             % (len(rows), place, _hm(rows[0]["t"]), _hm(rows[-1]["t"]), time.strftime("%d %b %Y", time.gmtime(rows[0]["t"]))),
             "last %g hours waits until the place gives nothing new for %d min, %d min at most. HIGH alerts never wait." % (
                 OPEN / 3600, QUIET // 60, MAX // 60), ""]
    for r in rows:
        lines += ["=" * 8 + " %s UTC  %s  (%s)" % (_hm(r["t"]), r["subject"].replace("[SuAI] ", "", 1), r["level"]), r["body"].rstrip()]
        try:
            again = recurrence.block(data, _subject(r), r["t"])
        except Exception:
            again = ""
        lines += ([again.rstrip()] if again else []) + [""]
    try:
        said = logcross.live(data, "[SuAI] " + "; ".join(r["subject"].replace("[SuAI] ", "", 1) for r in rows), now)
    except Exception:
        said = ""
    return subject, "\n".join(lines + ([said.rstrip()] if said else [])) + "\n"


def flush(cfg, now=None, send=None):
    """Send the packs that are due. send: mailer.send (the tests give their own). Returns the number of mails."""
    from . import mailer, people
    send = send or mailer.send
    data, now = cfg.get("data", "/var/lib/suai"), now or time.time()
    sent = 0
    for place, rows in _due(data, now).items():
        try:
            if len(rows) == 1:                                    # nothing joined it: the alert itself, late
                r = rows[0]
                note = "(Kept %d min: it came within %g hours of another alert about %s, and no other alert joined it.)\n\n" % (
                    round((now - r["t"]) / 60), OPEN / 3600, place)
                send(cfg, _subject(r), note + r["body"], held=True)
            else:
                subject, body = mail(data, place, rows, now)
                send(cfg, subject, body, held=True)
                low = set(people.recipients(data, "", "LOW"))
                only = [r for r in rows if r["level"] != "LOW"]   # people registered at MEDIUM do not receive the LOW alerts:
                rest = [a for a in people.recipients(data, "", "MEDIUM") if a not in low]
                if len(only) < len(rows) and only and rest:       # they get the mail of the MEDIUM ones
                    s2, b2 = mail(data, place, only, now) if len(only) > 1 else (_subject(only[0]), only[0]["body"])
                    send(cfg, s2, b2, alert=False, to=rest)
            sent += 1
        except Exception:
            _back(data, rows)
    return sent


def watch(cfg, now=None):
    """Called by the status watch each cycle; looks every 30 s."""
    now = now or time.time()
    if 0 <= now - _asked[0] < 30:
        return 0
    _asked[0] = now
    return flush(cfg, now)
