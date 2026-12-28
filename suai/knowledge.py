"""What the supervisor learns week after week, kept on the supervisor computer.

Two layers:
  habits   filled by code after every report: for each status, in which weeks it left normal, how often and
           for how long. A report can then say "seen in 5 of the last 6 weeks" or "first time".
  notes    pieces of knowledge about the tasks, in sentences. A note is written by a person, or proposed by the
           language model that runs on the supervisor computer (suai.llm). A proposal changes nothing until a
           person accepts it; accepted and refused notes are kept with their dates.

The language model, when it is installed, reads the week's report, the habits and the accepted notes, writes a
short synthesis for the top of the report and proposes new notes. Without it everything else still works.

Run:  python3 -m suai.knowledge list --data /var/lib/suai
      python3 -m suai.knowledge accept 3 [4 ...] --who "Your Name"      refuse 5      add --task VACUUM --item CHANNEL "text"
      python3 -m suai.knowledge learn --data /var/lib/suai           (habits, from the status events)
"""
import argparse
import fnmatch
import pathlib
import re
import sqlite3
import time

SCHEMA = """
CREATE TABLE IF NOT EXISTS habits (
    week TEXT NOT NULL,              -- Monday of the week, YYYY-MM-DD (UTC)
    channel TEXT NOT NULL, category TEXT, label TEXT, kind TEXT,
    n INTEGER NOT NULL,              -- times it left normal in that week
    seconds REAL NOT NULL,           -- time spent not normal in that week
    PRIMARY KEY (week, channel, kind)
);
CREATE TABLE IF NOT EXISTS notes (
    id INTEGER PRIMARY KEY,
    task TEXT NOT NULL, item TEXT NOT NULL,     -- item: a channel name when the note is about one channel, else free
    text TEXT NOT NULL, basis TEXT,             -- basis: what it was drawn from
    state TEXT NOT NULL,                        -- proposed | accepted | refused
    source TEXT NOT NULL,                       -- thor (language model) | person
    created REAL NOT NULL, decided REAL
);
CREATE TABLE IF NOT EXISTS span (id INTEGER PRIMARY KEY CHECK (id=1), first REAL, last REAL);   -- period the habits cover
CREATE TABLE IF NOT EXISTS syntheses (day TEXT, kind TEXT, model TEXT, text TEXT, PRIMARY KEY (day, kind));
"""
WEEK = 7 * 86400


def open_db(data):
    db = sqlite3.connect(str(pathlib.Path(data) / "knowledge.sqlite"), timeout=30)
    db.executescript(SCHEMA)
    if "who" not in [r[1] for r in db.execute("PRAGMA table_info(notes)")]:
        db.execute("ALTER TABLE notes ADD COLUMN who TEXT")    # name of the person who wrote, accepted or refused it
        db.commit()
    return db


def monday(t):
    """Unix time of the Monday 00:00 UTC of the week of t."""
    day = int(t // 86400)
    return (day - (day + 3) % 7) * 86400


def _day(t):
    return time.strftime("%Y-%m-%d", time.gmtime(t))


# ---------------------------------------------------------------- habits

def learn(db, events, first_poll, now):
    """Recompute the weekly habits from the status events. Returns the number of weeks covered."""
    if first_poll is None:
        return 0
    weeks, w = [], monday(first_poll)
    while w < now:
        weeks.append(w)
        w += WEEK
    from . import instability
    events = [e for e in events if not e["channel"].startswith(instability.not_installed())]   # stations not installed
    db.execute("DELETE FROM habits")
    for w in weeks:
        acc = {}
        for e in events:
            a, b = max(e["start"], w, first_poll), min(e["end"] if e["end"] is not None else now, w + WEEK, now)
            if b <= a:
                continue
            k = (e["channel"], e["kind"])
            n, s = acc.get(k, (0, 0.0))[:2]
            started = max(e["start"], first_poll) >= w and not e.get("preexisting")
            # counted once, in the week where it started; a state already there when SuAI began to watch it is no start
            acc[k] = (n + (1 if started else 0), s + b - a, e["category"], e["label"].strip())
        db.executemany("INSERT INTO habits VALUES (?,?,?,?,?,?,?)",
                       [(_day(w), ch, cat, label, kind, n, s) for (ch, kind), (n, s, cat, label) in acc.items()])
    db.execute("INSERT OR REPLACE INTO span VALUES (1, ?, ?)", (first_poll, now))
    db.commit()
    return len(weeks)


def weeks_followed(db):
    return [r[0] for r in db.execute("SELECT DISTINCT week FROM habits ORDER BY week")]


def habit(db, channel):
    """(weeks in which the status left normal, weeks followed)."""
    seen = db.execute("SELECT COUNT(DISTINCT week) FROM habits WHERE channel=?", (channel,)).fetchone()[0]
    return seen, len(weeks_followed(db))


def habits_text(db, limit=60):
    """The habits in a few lines, for the language model and for the report."""
    weeks = weeks_followed(db)
    if not weeks:
        return ""
    first, last = db.execute("SELECT first, last FROM span").fetchone() or (0, len(weeks) * WEEK)
    out = ["Statuses followed for %.0f days, over %d calendar weeks (since %s)." % ((last - first) / 86400, len(weeks), _day(first))]
    rows = db.execute("SELECT channel, category, label, kind, COUNT(DISTINCT week), SUM(n), SUM(seconds) FROM habits"
                      " GROUP BY channel, kind ORDER BY COUNT(DISTINCT week) DESC, SUM(seconds) DESC").fetchall()
    for ch, cat, label, kind, nw, n, s in rows[:limit]:
        share = s / max(1.0, last - first)
        out.append("%s %s (%s)%s: not normal in %d of %d weeks, %s, %s" % (
            cat, label, ch, " [no data]" if kind == "nodata" else "", nw, len(weeks), "already so when SuAI started watching it" if n == 0 else "once" if n == 1 else "%d times" % n,
            "all the time" if share > 0.97 else "%.0f h in total" % (s / 3600) if s >= 5400 else "%d min in total" % round(s / 60)))
    if len(rows) > limit:
        out.append("... and %d more statuses." % (len(rows) - limit))
    return "\n".join(out)


def habits_rows(db):
    """The habits as rows for the page: [(category, line, always)], always = already so when SuAI started and all the
    time since (a standing state, not a habit that comes and goes)."""
    weeks = weeks_followed(db)
    if not weeks:
        return []
    first, last = db.execute("SELECT first, last FROM span").fetchone() or (0, len(weeks) * WEEK)
    out = []
    for ch, cat, label, kind, nw, n, s in db.execute(
            "SELECT channel, category, label, kind, COUNT(DISTINCT week), SUM(n), SUM(seconds) FROM habits"
            " GROUP BY channel, kind ORDER BY COUNT(DISTINCT week) DESC, SUM(seconds) DESC"):
        share = s / max(1.0, last - first)
        out.append((cat, "%s (%s)%s: not normal in %d of %d weeks, %s, %s" % (
            label, ch, " [no data]" if kind == "nodata" else "", nw, len(weeks),
            "already so when SuAI started watching it" if n == 0 else "once" if n == 1 else "%d times" % n,
            "all the time" if share > 0.97 else "%.0f h in total" % (s / 3600) if s >= 5400 else "%d min in total" % round(s / 60)),
            n == 0 and share > 0.97))
    return out


# ---------------------------------------------------------------- notes

def notes(db, state=None, reference=False):
    """The notes, by state. Reference notes (source 'reference': the rules and the configuration of SuAI itself, written
    down for the local model) are left out unless asked: they are given to the model when a question is about them and
    shown on the knowledge page, not listed in the reports nor given to the weekly reading and the incident digest."""
    cols = ("id", "task", "item", "text", "basis", "state", "source", "created", "decided", "who")
    where = [w for w in ("state=?" if state else "", "" if reference else "source<>'reference'") if w]
    q = "SELECT %s FROM notes %s ORDER BY id" % (", ".join(cols), "WHERE " + " AND ".join(where) if where else "")
    return [dict(zip(cols, r)) for r in db.execute(q, (state,) if state else ())]


def add(db, task, item, text, source="person", basis="", state=None, now=None, who=None):
    """Add a note. A person's note is accepted at once and holds the name of that person (who), always; one from the language model waits for a decision.
    The same text for the same item is not proposed twice, whatever was decided the first time."""
    if source in ("person", "reference") and not (who or "").strip():
        raise ValueError("a note needs the name of the person who gives it")
    now = now or time.time()
    text = " ".join(text.split())
    if db.execute("SELECT 1 FROM notes WHERE item=? AND lower(text)=lower(?)", (item, text)).fetchone():
        return None
    state = state or ("accepted" if source in ("person", "reference") else "proposed")
    c = db.execute("INSERT INTO notes (task, item, text, basis, state, source, created, decided, who) VALUES (?,?,?,?,?,?,?,?,?)",
                   (task, item, text, basis, state, source, now, now if state != "proposed" else None, who))
    db.commit()
    return c.lastrowid


def decide(db, ids, state, now=None, who=None):
    if not (who or "").strip():
        raise ValueError("a decision needs the name of the person who takes it")
    done = 0
    for i in ids:
        done += db.execute("UPDATE notes SET state=?, decided=?, who=? WHERE id=?", (state, now or time.time(), who, i)).rowcount
    db.commit()
    return done


def matches(item, names):
    """The channel names an item covers: itself, or those matching it when it is a pattern with '*'."""
    return [n for n in names if fnmatch.fnmatchcase(n, item)] if "*" in item else [n for n in names if n == item]


def annotate(text, accepted):
    """Mark the lines of a report that name the channel of an accepted note: '[known: note 3]'."""
    marks = {n["item"]: n["id"] for n in accepted if n["item"].isupper() and "_" in n["item"]}
    if not marks:
        return text
    out = []
    for line in text.split("\n"):
        for item, i in marks.items():
            if "*" in item:                                     # a note on a group of channels: VAC_CB*_TO*_AIRFLOW
                if any(fnmatch.fnmatchcase(w, item) for w in re.findall(r"[A-Za-z0-9_]+", line)):
                    line += "   [known: note %d]" % i
                    break
            elif item in line.split() or (item + " ") in line or line.rstrip().endswith(item):
                line += "   [known: note %d]" % i
                break
        out.append(line)
    return "\n".join(out)


def chapter(db, new_ids=()):
    """The KNOWLEDGE chapter of a report: what is known, what is proposed and how to decide."""
    acc, prop = notes(db, "accepted"), notes(db, "proposed")
    weeks = weeks_followed(db)
    out = ["Habits of the statuses: %d week%s followed%s." % (
        len(weeks), "" if len(weeks) == 1 else "s", ", since %s" % weeks[0] if weeks else "")]
    out.append("")
    out.append("KNOWN (%d notes accepted; lines of this report marked [known: note N] refer to them)" % len(acc))
    for n in acc:
        out.append("  note %d  %s, %s: %s  (%s, %s)" % (n["id"], n["task"], n["item"], n["text"],
                                                      "taught by a person" if n["source"] == "person" else "proposed by the Thor, accepted",
                                                      _day(n["decided"] or n["created"])))
    out.append("")
    out.append("PROPOSED BY THE THOR, WAITING FOR YOUR DECISION (%d)" % len(prop))
    for n in prop:
        out.append("  note %d%s  %s, %s: %s" % (n["id"], " (new)" if n["id"] in new_ids else "", n["task"], n["item"], n["text"]))
        if n["basis"]:
            out.append("          drawn from: %s" % n["basis"])
    if prop:
        out.append("  To decide, on the supervisor computer:  python3 -m suai.knowledge accept N [N ...] --who \"Your Name\"   or   refuse N [N ...]")
        out.append("  A proposal changes nothing in the reports until it is accepted.")
    return "\n".join(out) + "\n"


def main():
    p = argparse.ArgumentParser(prog="suai.knowledge")
    p.add_argument("cmd", choices=("list", "accept", "refuse", "add", "learn", "habits"))
    p.add_argument("args", nargs="*")
    p.add_argument("--data", default="/var/lib/suai")
    p.add_argument("--task", default="VACUUM")
    p.add_argument("--item", default="general")
    p.add_argument("--who", default="", help="your name: every note and every decision holds the name of a person")
    a = p.parse_intermixed_args()
    db = open_db(a.data)
    if a.cmd in ("accept", "refuse", "add") and not a.who.strip():
        p.error("--who \"Your Name\" is needed: every note and every decision holds the name of a person")
    if a.cmd == "list":
        print(chapter(db), end="")
        for n in notes(db, "refused"):
            print("  refused: note %d  %s, %s: %s" % (n["id"], n["task"], n["item"], n["text"]))
    elif a.cmd in ("accept", "refuse"):
        print("%d note(s) %s" % (decide(db, [int(x) for x in a.args], a.cmd + ("ed" if a.cmd == "accept" else "d"), who=a.who), a.cmd + ("ed" if a.cmd == "accept" else "d")))
    elif a.cmd == "add":
        i = add(db, a.task, a.item, " ".join(a.args), who=a.who)
        print("note %s added" % i if i else "already there")
    if a.cmd in ("accept", "refuse", "add"):                # the page shows it at once, as after a decision taken on it
        try:
            from . import knowweb
            knowweb.republish(a.data)
        except Exception as exc:
            print("knowledge page not rebuilt: %s" % str(exc)[:200])
    if a.cmd == "learn":
        from .statuswatch import Tracker
        tr = Tracker(pathlib.Path(a.data) / "status.sqlite")
        print("%d week(s) of habits" % learn(db, tr.events(), tr.first_poll, tr.last_poll or time.time()))
    elif a.cmd == "habits":
        print(habits_text(db))


if __name__ == "__main__":
    main()
