"""Circular buffer of the Virgo logbook: every entry of the last six months, with its author, in logbook.sqlite.

The listing of the logbook is read one day at a time (a day holds at most a few dozen entries, under the five pages a
query returns). Days already read are not read again, except the last two, which are refreshed; entries older than
KEEP_DAYS are deleted. The buffer is used to point to earlier entries in the drafts of logbook entries (suai.logdraft).

Run:  python3 -m suai.logbuffer daily --data /var/lib/suai           (first run: about 20 min to fill a year)
      python3 -m suai.logbuffer search --data /var/lib/suai boiler TB
"""
import argparse
import html
import pathlib
import re
import sqlite3
import sys
import time

KEEP_DAYS = 365
URL = "https://logbook.virgo-gw.eu/virgo/?r=%d"
SCHEMA = """
CREATE TABLE IF NOT EXISTS entries (id INTEGER PRIMARY KEY, t REAL, section TEXT, author TEXT, title TEXT, body TEXT);
CREATE TABLE IF NOT EXISTS days (day TEXT PRIMARY KEY, fetched REAL);
CREATE INDEX IF NOT EXISTS entries_t ON entries(t);
CREATE TABLE IF NOT EXISTS reads (what TEXT PRIMARY KEY, t REAL);
"""
BODY = 4000                      # characters kept of each entry
FRESH = 600                      # the listing of today is not read again within this (an alert mail asks for it)


def open_db(data):
    db = sqlite3.connect(str(pathlib.Path(data) / "logbook.sqlite"), timeout=30)
    db.executescript(SCHEMA)
    return db


def _when(text, day0):
    """UTC time of the listing's local 'DD Mon YYYY · HH:MM'; noon of the day when it cannot be read."""
    from .pressurewatch import local_to_utc
    try:
        return local_to_utc(time.strptime(text.replace("·", "").replace("  ", " ").strip(), "%d %b %Y %H:%M"))
    except ValueError:
        return day0 + 43200 - 3600


def _keep(db, found, d, day, now):
    """Store the entries of one day's listing; returns how many are new."""
    added = 0
    for x in found:
        added += db.execute("SELECT 1 FROM entries WHERE id=?", (x["id"],)).fetchone() is None
        db.execute("INSERT OR REPLACE INTO entries VALUES (?,?,?,?,?,?)", (
            x["id"], _when(x.get("when", ""), d * 86400), x.get("section", ""), html.unescape(x.get("author", "")),
            html.unescape(x.get("title", "")), html.unescape(x.get("body", ""))[:BODY]))
    db.execute("INSERT OR REPLACE INTO days VALUES (?,?)", (day, now))
    db.commit()
    return added


def _reader(timeout):
    """The reading of one day's listing from the logbook itself (the tests put their own in its place)."""
    sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent / "tools"))
    import logbook
    return lambda day: logbook.entries(day, day, timeout)


def fresh(db, now, age=FRESH, reader=None, timeout=15):
    """Read the listing of today again unless it was read (or tried) in the last `age` seconds, and the one of
    yesterday when it was last read before its end. The listing of a day also holds the comments written that day on
    older entries. One short try: an alert mail waits for it. Returns the time today's listing was last read (0: never)."""
    d = int((now + 7200) // 86400)                              # the listing goes by the local date, up to 2 h ahead of UTC
    today = time.strftime("%Y-%m-%d", time.gmtime(d * 86400))
    tried = db.execute("SELECT t FROM reads WHERE what='fresh'").fetchone()
    if not tried or not 0 <= now - tried[0] < age:
        db.execute("INSERT OR REPLACE INTO reads VALUES ('fresh', ?)", (now,))
        db.commit()
        reader = reader or _reader(timeout)
        for dd in (d - 1, d):
            day = time.strftime("%Y-%m-%d", time.gmtime(dd * 86400))
            got = db.execute("SELECT fetched FROM days WHERE day=?", (day,)).fetchone()
            if dd < d and got and got[0] >= (dd + 1) * 86400:
                continue
            try:
                _keep(db, reader(day), dd, day, now)
            except Exception:                                   # the logbook being away must not hold an alert
                break
    got = db.execute("SELECT fetched FROM days WHERE day=?", (today,)).fetchone()
    return got[0] if got else 0


def refresh(db, now, days=KEEP_DAYS, reader=None, pause=1.0, log=print):
    """Read the days not read yet (and the last two again), then drop what is older than `days`. Returns entries added."""
    if reader is None:
        sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent / "tools"))
        import logbook
        reader = lambda day: logbook.entries(day, day)
    added = 0
    for d in range(int((now - days * 86400) // 86400), int(now // 86400) + 1):
        day = time.strftime("%Y-%m-%d", time.gmtime(d * 86400))
        got = db.execute("SELECT fetched FROM days WHERE day=?", (day,)).fetchone()
        if got and got[0] > (d + 2) * 86400:                   # read after the day was over: final
            continue
        try:
            found = reader(day)
        except Exception as exc:                                # the logbook being away must not stop the job
            log("logbook not read for %s: %s" % (day, str(exc)[:120]))
            continue
        added += _keep(db, found, d, day, now)
        if pause:
            time.sleep(pause)
    cut = now - days * 86400
    db.execute("DELETE FROM entries WHERE t < ?", (cut,))
    db.execute("DELETE FROM days WHERE day < ?", (time.strftime("%Y-%m-%d", time.gmtime(cut)),))
    db.commit()
    return added


def entries(db, t0, t1):
    cols = ("id", "t", "section", "author", "title", "body")
    return [dict(zip(cols, r)) for r in db.execute("SELECT %s FROM entries WHERE t>=? AND t<? ORDER BY t" % ", ".join(cols), (t0, t1))]


def _pattern(word):
    """Codes (NEB, TB, N1500, VAC_TOWERNI) match as whole words, with their case; other words in any case."""
    w = re.escape(word)
    return re.compile(r"(?<![A-Za-z0-9_])%s(?![A-Za-z0-9_])" % w if word.isupper() or any(c.isdigit() for c in word) else
                      r"\b%s" % w, 0 if word.isupper() else re.I)


def search(db, words, t0, t1, exclude=(), limit=8, must=None):
    """Entries of [t0, t1) that name the most of `words` (title counts double). must: a regex an entry has to match
    (the words of the task). Returns [(score, entry)], best first."""
    pats = [(w, _pattern(w)) for w in dict.fromkeys(w for w in words if len(w) >= 2)]
    rx = re.compile(must, re.I) if must else None
    out = []
    for e in entries(db, t0, t1):
        if e["id"] in exclude:
            continue
        text = " ".join((e["section"], e["title"], e["body"] or ""))
        if rx and not rx.search(text):
            continue
        score = sum(2 if p.search(e["title"]) else 1 for _, p in pats if p.search(text))
        if score:
            out.append((score, e))
    out.sort(key=lambda x: (-x[0], -x[1]["t"]))
    return out[:limit]


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("what", choices=("daily", "search", "status"))
    p.add_argument("words", nargs="*")
    p.add_argument("--data", default="/var/lib/suai")
    p.add_argument("--days", type=int, default=KEEP_DAYS)
    a = p.parse_args()
    db, now = open_db(a.data), time.time()
    if a.what == "daily":
        print("logbook buffer: %d entries added" % refresh(db, now, a.days))
    if a.what == "search":
        for s, e in search(db, a.words, now - a.days * 86400, now + 1):
            print("%3d  #%d  %s  %s  %s" % (s, e["id"], time.strftime("%d %b %Y", time.gmtime(e["t"])), e["author"], e["title"]))
    n, t0, t1 = db.execute("SELECT count(*), min(t), max(t) FROM entries").fetchone()
    print("buffer: %d entries%s" % (n, ", %s to %s" % tuple(time.strftime("%d %b %Y", time.gmtime(x)) for x in (t0, t1)) if n else ""))


if __name__ == "__main__":
    main()
