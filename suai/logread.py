"""The logbook, read with understanding by the language model of the supervisor computer, for every task.

Two steps, both by the local model (suai.llm), both kept in logread.sqlite:
  reading   each logbook entry is read once: what it says in one sentence, what kind of entry it is, which
            tasks it concerns, which equipment, and what it should change in the readings
  linking   at report time, for each task, the entries that concern it are set against what the chapter of the
            task reports: which finding an entry explains, and why

The entries themselves are downloaded by code (suai.siteevents, every night). Whatever the model writes is
shown as its reading, with the number of the entry so that anyone can check. Without a model the entries that
name the task's words are listed, unread.

Run:  python3 -m suai.logread daily --data /var/lib/suai        (read the entries not read yet)
      python3 -m suai.logread show --data /var/lib/suai --days 7
"""
import argparse
import json
import pathlib
import re
import sqlite3
import time

from . import llm

SCHEMA = """
CREATE TABLE IF NOT EXISTS readings (
    id INTEGER PRIMARY KEY, model TEXT, read REAL,
    summary TEXT, kind TEXT, tasks TEXT, equipment TEXT, effect TEXT       -- tasks, equipment: JSON lists
);
CREATE TABLE IF NOT EXISTS links (day TEXT, kind TEXT, task TEXT, text TEXT, PRIMARY KEY (day, kind, task));
"""
KINDS = ("intervention", "planned work", "incident", "observation", "measurement", "shift summary", "other")
BEFORE = 2 * 86400            # an entry up to two days before the period can explain what the period shows
MAX_BODY = 2000

READ_SYSTEM = """You read entries of the logbook of a gravitational-wave interferometer for a supervisor program that follows six tasks:
VACUUM (pumps, gauges, valves, towers, cryotraps, tubes, residual gas analysers, bake-out, venting),
CLEAN ROOMS (clean-room overpressure, doors, particle counters),
O2 SENSORS (oxygen sensors and their alarms in the buildings),
NITROGEN TANKS (liquid nitrogen tanks, refills, consumption),
POWER SUPPLIES (UPS) (uninterruptible power supplies, mains, outages, generators),
AIR CONDITIONING (HVAC) (air handling, temperature, humidity, chillers).

For the entry you are given, answer:
"summary": one sentence saying what was done or seen, with the place and the equipment as the entry names them.
"kind": the kind of entry.
"tasks": the tasks whose readings this entry can concern. Most entries (optics, control, data acquisition, detector operation) \
concern none of them: answer an empty list. An entry concerns a task only if it reports work or an event on that equipment, or \
something that changes its readings (a power cut concerns UPS and probably others; a venting concerns VACUUM).
"equipment": the names of the equipment and places concerned, as written in the entry.
"effect": in one sentence, what a supervisor should expect to see on the readings of those tasks because of this, and when; \
empty if nothing.
In the reports of the operators and of the commissioning, "LN2" and "LN3" (also LOW_NOISE_2, LOW_NOISE_3, "left in LN2") \
are states of the interferometer, not liquid nitrogen: such an entry does not concern NITROGEN TANKS unless it speaks of a \
tank, a refill or liquid nitrogen in words.
An entry whose title starts with "Comment on #" is a comment added to the entry of that number: read it as the follow-up of \
that entry (what was found, what was done), at the place the title names.
Use only what the entry says. Do not invent a name, a value or a time."""
READ_SCHEMA = {"type": "object", "required": ["summary", "kind", "tasks", "equipment", "effect"], "properties": {
    "summary": {"type": "string"}, "kind": {"type": "string", "enum": list(KINDS)},
    "tasks": {"type": "array", "items": {"type": "string", "enum": list(llm.TASKS)}},
    "equipment": {"type": "array", "items": {"type": "string"}, "maxItems": 12}, "effect": {"type": "string"}}}

LINK_SYSTEM = """A supervisor program has written the chapter of a report about one task of a gravitational-wave interferometer: what it \
found abnormal or changed in the period. You also receive the logbook entries that concern this task, each with its number, its date \
(UTC), and a reading of what it says.

Say which findings of the chapter are explained by which entry. Answer with "links": for each link give
"entry": the number of the entry (only a number from the list),
"finding": the finding, quoted from the chapter with its channel name or the name of the equipment,
"relation": "explains" when the entry describes work or an event that produces this finding at that time and place; \
"probably related" when place and time agree but the entry does not say enough; nothing otherwise: do not list an entry that is \
merely close in time,
"reason": one sentence saying why, with the times.
Check the place (which tower, which building, which arm) and the time: an entry about another place does not explain a finding. \
An empty list is the right answer when no entry explains anything. Use only what you are given."""
LINK_SCHEMA = {"type": "object", "required": ["links"], "properties": {"links": {"type": "array", "maxItems": 20, "items": {
    "type": "object", "required": ["entry", "finding", "relation", "reason"], "properties": {
        "entry": {"type": "integer"}, "finding": {"type": "string"},
        "relation": {"type": "string", "enum": ["explains", "probably related"]}, "reason": {"type": "string"}}}}}}

# words that make an entry a candidate for a task when no model has read it
WORDS = {"VACUUM": r"vacuum|vac\b|pump|gauge|valve|cryotrap|venting|vented|rga\b|bake|leak|turbo|ionic",
         "CLEAN ROOMS": r"clean ?room|particle|overpressure|counter",
         "O2 SENSORS": r"oxygen|\bo2\b",
         "NITROGEN TANKS": r"nitrogen|\bln2\b|tank|refill",
         "POWER SUPPLIES (UPS)": r"\bups\b|power (cut|outage|failure|off|loss)|blackout|mains|generator|electrical",
         "AIR CONDITIONING (HVAC)": r"hvac|air condition|chiller|humidity|air handling|\buta\b"}


def open_db(data):
    db = sqlite3.connect(str(pathlib.Path(data) / "logread.sqlite"), timeout=30)
    db.executescript(SCHEMA)
    return db


def entries(data, t0, t1, fetch=False):
    """Logbook entries of a period, with their text, from the copy kept by the major-site-events job."""
    from . import siteevents
    f = pathlib.Path(data) / "siteevents.sqlite"
    if not f.exists() and not fetch:
        return []
    con = sqlite3.connect(str(f), timeout=30)
    try:
        con.executescript(siteevents.SCHEMA) if hasattr(siteevents, "SCHEMA") else None
        return siteevents.read_logbook(con, t0, t1, fetch)
    except sqlite3.Error:
        return []
    finally:
        con.close()


def read_one(e):
    """The model's reading of one entry, or None."""
    text = "Entry %d, %s UTC\nSection: %s\nTitle: %s\n\n%s" % (
        e["id"], time.strftime("%a %d %b %Y %H:%M", time.gmtime(e["t"])), e["section"], e["title"], (e["body"] or "")[:MAX_BODY])
    got = llm.chat(READ_SYSTEM, text, READ_SCHEMA, timeout=300, ctx=8192)
    if not got or not str(got.get("summary", "")).strip():
        return None
    blob = " ".join((e["section"], e["title"], e["body"] or "")).lower()
    equipment = [str(x) for x in got.get("equipment", []) if str(x).lower() in blob][:12]     # only names the entry really has
    return {"summary": " ".join(str(got["summary"]).split()), "kind": got.get("kind") if got.get("kind") in KINDS else "other",
            "tasks": [t for t in got.get("tasks", []) if t in llm.TASKS], "equipment": equipment,
            "effect": " ".join(str(got.get("effect", "")).split())}


def read_new(db, found, limit=400, log=None):
    """Read with the model the entries that have no reading yet. Returns how many were read."""
    model = llm.available()
    if not model:
        return 0
    have = {r[0] for r in db.execute("SELECT id FROM readings")}
    n = 0
    for e in found:
        if e["id"] in have or n >= limit:
            continue
        r = read_one(e)
        if r is None:
            continue
        db.execute("INSERT OR REPLACE INTO readings VALUES (?,?,?,?,?,?,?,?)", (
            e["id"], model, time.time(), r["summary"], r["kind"], json.dumps(r["tasks"]), json.dumps(r["equipment"]), r["effect"]))
        db.commit()
        n += 1
        if log:
            log("#%d %s -> %s: %s" % (e["id"], e["title"][:50], ", ".join(r["tasks"]) or "no task", r["summary"][:110]))
    return n


NITROGEN = re.compile(r"nitrogen|refill|\btank|cryotrap|cryogenic|\bLN2 (tank|level|plant|line)", re.I)


def not_nitrogen(e):
    """True for an entry that the model gave to NITROGEN TANKS only because "LN2" is also a state of the interferometer."""
    return not NITROGEN.search(" ".join((e.get("section", ""), e.get("title", ""), e.get("body") or "")))


def readings(db, ids):
    out = {}
    for r in db.execute("SELECT id, model, summary, kind, tasks, equipment, effect FROM readings"):
        if r[0] in ids:
            out[r[0]] = {"model": r[1], "summary": r[2], "kind": r[3], "tasks": json.loads(r[4]), "equipment": json.loads(r[5]), "effect": r[6]}
    return out


def for_task(task, found, read):
    """(entries the model says concern the task, entries not read that name the task's words)."""
    mine = [e for e in found if e["id"] in read and task in read[e["id"]]["tasks"] and not (task == "NITROGEN TANKS" and not_nitrogen(e))]
    rx = re.compile(WORDS[task], re.I)
    unread = [e for e in found if e["id"] not in read and rx.search(" ".join((e["section"], e["title"], e["body"] or "")))]
    return mine, unread


def _when(t):
    return time.strftime("%a %d %b %H:%M", time.gmtime(t))


def link(task, chapter, mine, read):
    """Ask the model which findings of the chapter the entries explain. Returns a list of checked links, or None."""
    if not mine or not chapter.strip():
        return []
    lines = ["#%d  %s UTC  [%s]  %s: %s\n    reading: %s%s%s" % (
        e["id"], _when(e["t"]), read[e["id"]]["kind"], e["section"], e["title"], read[e["id"]]["summary"],
        " Equipment: %s." % ", ".join(read[e["id"]]["equipment"]) if read[e["id"]]["equipment"] else "",
        " Expected: %s" % read[e["id"]]["effect"] if read[e["id"]]["effect"] else "") for e in mine[:60]]
    got = llm.chat(LINK_SYSTEM, "CHAPTER OF THE TASK %s\n%s\n\n==========\n\nLOGBOOK ENTRIES THAT CONCERN THIS TASK\n%s" % (
        task, chapter[:20000], "\n".join(lines)), LINK_SCHEMA, timeout=840, think=False)     # the server cuts at 15 min
    if got is None:
        return None
    ids = {e["id"] for e in mine}
    return [l for l in got.get("links", []) if isinstance(l, dict) and l.get("entry") in ids and str(l.get("finding", "")).strip()
            and l.get("relation") in ("explains", "probably related")]


def section(task, chapter, found, read, model, full=False):
    """Text of the logbook section of one task."""
    mine, unread = for_task(task, found, read)
    out = []
    if mine:
        out.append("%d logbook entr%s concern%s this task, as read by the language model %s of the supervisor computer:" % (
            len(mine), "y" if len(mine) == 1 else "ies", "s" if len(mine) == 1 else "", read[mine[0]["id"]]["model"]))
        for e in mine[:None if full else 25]:
            r = read[e["id"]]
            out.append("  %s  #%d  [%s]  %s: %s" % (_when(e["t"]), e["id"], r["kind"], e["section"], e["title"][:90]))
            out.append("      %s%s" % (r["summary"], "  Expected on the readings: %s" % r["effect"] if r["effect"] else ""))
        if len(mine) > 25 and not full:
            out.append("  ... and %d more." % (len(mine) - 25))
        links = link(task, chapter, mine, read) if model else None
        if links:
            out.append("What these entries explain in this chapter, according to the model (to be checked against the entry):")
            for l in links:
                out.append("  #%d %s: %s" % (l["entry"], l["relation"], " ".join(str(l["finding"]).split())[:160]))
                out.append("      %s" % " ".join(str(l["reason"]).split())[:300])
        elif links == []:
            out.append("The model finds no entry that explains a finding of this chapter.")
    elif read or model:
        out.append("No logbook entry of the period concerns this task, according to the language model.")
    if unread:
        out.append("%d entr%s not read by the model yet name%s words of this task:" % (len(unread), "y" if len(unread) == 1 else "ies", "s" if len(unread) == 1 else ""))
        for e in unread[:15]:
            out.append("  %s  #%d  %s: %s" % (_when(e["t"]), e["id"], e["section"], e["title"][:90]))
    return "\n".join(out) + "\n" if out else ""


def task_sections(data, chapters, now, days, kind, use_model, full=False):
    """{task: text} for the report. chapters: {task: text of its chapter}. With use_model the entries not read yet are
    read and the links are asked for, and the result is kept; otherwise the text kept for that day is given back."""
    db = open_db(data)
    day = time.strftime("%Y-%m-%d", time.gmtime(now))
    if not use_model:
        kept = dict(db.execute("SELECT task, text FROM links WHERE day=? AND kind=?", (day, kind)))
        if kept:
            return kept
    found = entries(data, now - days * 86400 - BEFORE, now)
    model = llm.available() if use_model else ""
    if model:
        read_new(db, found)
    read = readings(db, {e["id"] for e in found})
    out = {t: section(t, chapters.get(t, ""), found, read, model, full) for t in llm.TASKS}
    if model:
        db.executemany("INSERT OR REPLACE INTO links VALUES (?,?,?,?)", [(day, kind, t, x) for t, x in out.items()])
        db.commit()
    return out


def main():
    p = argparse.ArgumentParser(prog="suai.logread")
    p.add_argument("cmd", choices=("daily", "show"))
    p.add_argument("--data", default="/var/lib/suai")
    p.add_argument("--days", type=float, default=9)
    p.add_argument("--limit", type=int, default=400)
    a = p.parse_args()
    db, now = open_db(a.data), time.time()
    found = entries(a.data, now - a.days * 86400, now)
    if a.cmd == "daily":
        if not llm.available():
            print("no language model: %d entries left unread" % len(found))
            return
        print("%d of %d entries read" % (read_new(db, found, a.limit, log=print), len(found)))
    else:
        read = readings(db, {e["id"] for e in found})
        for e in found:
            r = read.get(e["id"])
            print("#%d %s %s: %s" % (e["id"], _when(e["t"]), e["section"], e["title"][:70]))
            print("     %s" % ("[%s] %s | %s | %s" % (r["kind"], ", ".join(r["tasks"]) or "no task", r["summary"], r["effect"]) if r else "not read"))


if __name__ == "__main__":
    main()
