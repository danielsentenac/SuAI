"""The alerts of SuAI set against the logbook, one by one: which entry explains which alert, and which alert has no entry.

Alerts of the same place that follow each other are one episode (the nine cuts of the North arm of 22 Dec 2026, the
three mails of 20 Dec when the squeezing input building lost its power). For each episode the code picks the logbook
entries and comments that name the same place (config/places.csv) and concern the same task, written from BEFORE days
before to AFTER days after; the language model of the supervisor computer then says, for these few entries only, which
one explains the alerts. Without a model the entries picked are listed as they are. An episode without any entry is
said so: it is worth an entry.

The verdicts are kept in logread.sqlite (table cross) and asked again only when the entries picked change, so an
entry or a comment written after a report is taken at the next one: the weekly report also shows the episodes of the
week before that the logbook explains since.

Every alert mail is also set against the logbook when it is sent (live): the listing of the day is read again (at most
every ten minutes), and the entries of the last LIVE_BACK days that name a unit of the alert, or those of the last
LIVE_PLACE hours that name its place with words of power, of work or of its task close to the name, are quoted in the
mail with their number, each by the sentence that holds the name. They are picked by their words: no mail waits for
the model. The local model then reads each of them, in the background, against the alerts of the place: it says
whether the entry explains them and copies out the passage that does (kept only when it is in the entry word for
word). The next mail about the place gives that passage with the model's reading, and leaves out an entry read as
not related (its number stays).

People often write after the event (the operator's report at the end of the shift). The status watch therefore looks
again for FOLLOW hours after the alerts of a place: an entry that fits them, written after them and shown in none of
their mails, is read by the local model against the alerts and, unless it reads it as not related, mailed once
("Logbook: entry written after the N alerts on <place>") with the passage copied and the reading; one mail for the
alerts of the place.
"""
import csv
import functools
import json
import pathlib
import re
import sqlite3
import time

from . import alertlog, llm, logread

ROOT = pathlib.Path(__file__).resolve().parent.parent
BEFORE = 7 * 86400          # an entry this long before an alert can explain it (a unit known to be out)
AFTER = 7 * 86400           # and one written this long after (the account of what was found)
SAME = 48 * 3600            # alerts of the same kind and place within this are one episode
NEAR = 2 * 3600             # alerts of any kind at the same place within this too
VERSION = "v2"              # of the question put to the model: the verdicts kept from an older one are asked again
PICK = 6                    # entries shown to the model for one episode
SKIP = ("Channel servlet", "Weekly report", "Monthly report", "Logbook:", "More on ")
SCHEMA = "CREATE TABLE IF NOT EXISTS cross (key TEXT PRIMARY KEY, picked TEXT, links TEXT, judged REAL, model TEXT)"

SYSTEM = """A supervisor program of a gravitational-wave interferometer mailed alerts. You receive one group of alerts about one \
place, and a few logbook entries or comments written around that time that name the same place.

For each entry say whether it explains the alerts:
"explains" when it describes an event or work at that place and time that produces such alerts (a power cut or a broken UPS \
explains units on battery, equipment that stops communicating and readings without data; a repair, a restart or a refill \
explains a return or a change; a known fault reported earlier explains alerts that repeat it);
"probably related" when place and time agree but the entry does not say enough.
Leave out an entry that is about something else, even at the same place. An event at another place does not explain the \
alerts, even at the same hour, unless the entry says that this place or this equipment was affected: a long entry may speak \
of several places, judge only what it says of the place of the alerts. The entry must be about the same equipment or about \
what feeds it (power, network, cooling, compressed air); a pressure of the air conditioning is not a vacuum pressure. \
Give the reason in one sentence, with the times. \
Use only what you are given. An empty list is the right answer when nothing explains the alerts."""
LINKS = {"type": "object", "required": ["links"], "properties": {"links": {"type": "array", "maxItems": PICK, "items": {
    "type": "object", "required": ["entry", "relation", "reason"], "properties": {
        "entry": {"type": "integer"}, "relation": {"type": "string", "enum": ["explains", "probably related"]},
        "reason": {"type": "string"}}}}}}


@functools.lru_cache(maxsize=2)
def places(path=None):
    """[(place, pattern for the alerts, pattern for the logbook)]"""
    p = pathlib.Path(path or ROOT / "config" / "places.csv")
    if not p.exists():
        return []
    rows = csv.DictReader((l for l in p.read_text().splitlines() if l.strip() and not l.startswith("#")), delimiter=";")
    return [(r["place"], re.compile(r["suai"]), re.compile(r["logbook"])) for r in rows]


def where(text, side="suai"):
    """The places a text names, each word counting for the first place that matches it."""
    s, out = text.replace("_", " "), []
    for name, alert, log in places():
        rx = alert if side == "suai" else log
        if rx.search(s):
            out.append(name)
            s = rx.sub(" ", s)
    return out


def kind(subject):
    return subject.replace("[SuAI] ", "", 1).split(":")[0].strip()


def episodes(rows):
    """rows: [(t, subject, status)] of the alerts, in time order. Returns the episodes: dict(start, end, alerts
    [(t, subject)], places, tasks, kinds)."""
    out = []
    for t, subject, _status in rows:
        s = subject.replace("[SuAI] ", "", 1)
        if s.startswith(SKIP) or re.search(r"OK again|back to usual|data back$", s):
            continue
        pl, k = set(where(s.split("; already silent")[0])), kind(subject)      # what is new in the alert, not what it repeats
        ep = next((e for e in reversed(out) if (e["places"] & pl if pl else not e["places"] and k in e["kinds"]) and (
            t - e["end"] <= NEAR or (k in e["kinds"] and t - e["end"] <= SAME))), None)
        if ep is None:
            ep = {"start": t, "end": t, "alerts": [], "places": set(), "tasks": set(), "kinds": []}
            out.append(ep)
        ep["end"] = t
        ep["alerts"].append((t, s))
        ep["places"] |= pl
        ep["tasks"] |= set(alertlog.tasks_of(subject)) - {None}
        if k not in ep["kinds"]:
            ep["kinds"].append(k)
    return out


def key(ep):
    return "%d|%s|%s" % (ep["start"], ep["kinds"][0], ",".join(sorted(ep["places"])))


def concerns(e, read, tasks):
    """True if the entry concerns one of the tasks: as read by the model, or by the words of the task."""
    r = read.get(e["id"])
    blob = " ".join((e["section"], e["title"], e["body"] or ""))
    for t in tasks:
        if r and t in r["tasks"] and not (t == "NITROGEN TANKS" and logread.not_nitrogen(e)):
            return True
        if re.search(logread.WORDS[t], blob, re.I):
            return True
    return False


def around(ep, entries):
    """[(distance in time, entry)] of the entries written around an episode that name its place; for an episode
    without a place, those of the two days around it."""
    found = []
    for e in entries:
        if not ep["start"] - BEFORE <= e["t"] <= ep["end"] + AFTER:
            continue
        near = min(abs(e["t"] - ep["start"]), abs(e["t"] - ep["end"])) if not ep["start"] <= e["t"] <= ep["end"] else 0
        if ep["places"]:
            if not ep["places"] & set(where(" ".join((e["title"], e["body"] or "")), "logbook")):
                continue
        elif near > 2 * 86400:
            continue
        found.append((near, e))
    return found


def pick(ep, entries, read):
    """The entries that may explain an episode, the nearest in time first: same place and same task."""
    tasks = ep["tasks"] or set(llm.TASKS)
    return [e for _, e in sorted(((n, e) for n, e in around(ep, entries) if concerns(e, read, tasks)), key=lambda x: x[0])[:PICK]]


def excerpt(e, places_of, size=1400):
    """The text of an entry given to the model: its start, and what surrounds each mention of the place of the alerts
    (a long entry speaks of several places, and the place may come after the first lines)."""
    body = e["body"] or ""
    if len(body) <= size:
        return body
    spans = [(0, 300)]
    for name, _alert, log in places():
        if name in places_of:
            spans += [(max(0, m.start() - 250), m.end() + 350) for m in log.finditer(body)]
    out, end, used = [], -1, 0
    for a, b in sorted(spans):
        if used >= size:
            break
        a = max(a, end)
        if b > a:
            out.append(("" if a <= max(end, 0) else " [...] ") + body[a:b])
            used += b - a
            end = b
    return "".join(out) + (" [...]" if end < len(body) else "")


def _when(t):
    return time.strftime("%d %b %H:%M", time.gmtime(t))


def judge(ep, picked, read):
    """The model's links [(entry id, relation, reason)] for one episode, or None when it does not answer."""
    alerts = "\n".join("  %s UTC  %s" % (_when(t), s[:300]) for t, s in ep["alerts"][:12])
    if len(ep["alerts"]) > 12:
        alerts += "\n  ... and %d more of the same kinds, until %s UTC" % (len(ep["alerts"]) - 12, _when(ep["end"]))
    logs = "\n\n".join("#%d  %s UTC  %s: %s\n%s" % (e["id"], _when(e["t"]), e["section"], e["title"], excerpt(e, ep["places"])) for e in picked)
    got = llm.chat(SYSTEM, "ALERTS\n%s\nPlace of the alerts: %s\nThey concern: %s\n\n==========\n\nLOGBOOK\n%s" % (
        alerts, ", ".join(sorted(ep["places"])) or "not named", ", ".join(sorted(ep["tasks"])) or "not said", logs),
                   LINKS, timeout=600, ctx=16384, think=False)
    if got is None:
        return None
    ids = {e["id"] for e in picked}
    return [(l["entry"], l["relation"], " ".join(str(l.get("reason", "")).split())[:300]) for l in got.get("links", [])
            if isinstance(l, dict) and l.get("entry") in ids and l.get("relation") in ("explains", "probably related")]


def cross(data, t0, t1, use_model=False, back=7 * 86400, log=None):
    """The episodes of the alerts mailed in [t0 - back, t1), each with "picked" (entries) and "links" (None: not judged).
    Those that started before t0 are kept only when an entry written since t0 explains them ("since": True)."""
    _, rows = alertlog.between(data, t0 - back, t1)
    eps = episodes(rows)
    entries = logread.entries(data, t0 - back - BEFORE, t1 + AFTER)
    db = logread.open_db(data)
    db.execute(SCHEMA)
    model = llm.available() if use_model else ""
    if model:                                                   # only the entries that name a place of the alerts are read here:
        near = {e["id"]: e for ep in eps for _, e in around(ep, entries)}        # the others wait for the nightly reading
        logread.read_new(db, [near[i] for i in sorted(near)], limit=40)
    read = logread.readings(db, {e["id"] for e in entries})
    out = []
    for ep in eps:
        ep["picked"] = pick(ep, entries, read)
        ids = json.dumps([VERSION] + [e["id"] for e in ep["picked"]])
        row = db.execute("SELECT picked, links FROM cross WHERE key=?", (key(ep),)).fetchone()
        ep["links"] = [tuple(l) for l in json.loads(row[1])] if row and row[0] == ids else None
        if ep["picked"] and ep["links"] is None and model:
            ep["links"] = judge(ep, ep["picked"], read)
            if ep["links"] is not None:
                db.execute("INSERT OR REPLACE INTO cross VALUES (?,?,?,?,?)", (key(ep), ids, json.dumps(ep["links"]), time.time(), model))
                db.commit()
            if log:
                log("%s %s: %s" % (_when(ep["start"]), ep["kinds"][0], ep["links"]))
        if not ep["picked"]:
            ep["links"] = []
        ep["since"] = ep["start"] < t0
        by_id = {e["id"]: e for e in ep["picked"]}
        if ep["since"] and not any(by_id[i]["t"] >= t0 for i, _, _ in ep["links"] or []):
            continue
        out.append(ep)
    db.close()
    return out


def verdict(ep):
    if ep["links"] is None:
        return "not judged"
    rel = {r for _, r, _ in ep["links"]}
    return "explained" if "explains" in rel else "probably related" if rel else "no entry"


def lines(ep):
    """The text of one episode."""
    span = _when(ep["start"]) if ep["end"] - ep["start"] < 60 else "%s to %s" % (_when(ep["start"]), _when(ep["end"]))
    subjects = list(dict.fromkeys(re.sub(r"\s+", " ", s)[:110] for _, s in ep["alerts"]))
    out = ["%s UTC%s  %d alert%s%s" % (span, "  [%s]" % ", ".join(sorted(ep["places"])) if ep["places"] else "", len(ep["alerts"]),
                                       "" if len(ep["alerts"]) == 1 else "s", "  (earlier alerts, explained since)" if ep.get("since") else "")]
    out += ["    %s" % s for s in subjects[:3]] + (["    ... and %d other subjects" % (len(subjects) - 3)] if len(subjects) > 3 else [])
    by_id = {e["id"]: e for e in ep["picked"]}
    late = lambda e: (", written %.0f h after the first alert" % ((e["t"] - ep["start"]) / 3600) if e["t"] - ep["start"] > 3600
                      else ", written %s before" % ("%.0f h" % ((ep["start"] - e["t"]) / 3600) if ep["start"] - e["t"] < 2 * 86400
                                                    else "%.0f days" % ((ep["start"] - e["t"]) / 86400)) if ep["start"] - e["t"] > 3600 else "")
    if ep["links"]:
        for i, rel, why in ep["links"]:
            out.append("  -> #%d %s (%s%s): %s" % (i, rel, by_id[i]["title"][:70], late(by_id[i]), why))
    elif ep["links"] is None:
        out.append("  -> entries that name this place, not judged by the model: %s" % "; ".join(
            "#%d %s (%s)" % (e["id"], e["title"][:60], _when(e["t"])) for e in ep["picked"]))
    elif ep["picked"]:
        out.append("  -> no logbook entry explains it (%s name the place but speak of something else)" % ", ".join("#%d" % e["id"] for e in ep["picked"]))
    else:
        out.append("  -> no logbook entry about %s in those days: worth an entry" % ("this place" if ep["places"] else "it"))
    return out


def task_sections(eps, tasks=llm.TASKS):
    """{task: text} for the report; an episode that concerns several tasks is under each of them."""
    out = {}
    for task in tasks:
        mine = [e for e in eps if task in e["tasks"]]
        if mine:
            n = collections_count(mine)
            head = "%d episode%s: %s" % (len(mine), "" if len(mine) == 1 else "s", ", ".join("%d %s" % (v, k) for k, v in n.items()))
            out[task] = "\n".join([head] + [l for e in mine for l in lines(e)]) + "\n"
    return out


def collections_count(eps):
    n = {}
    for e in eps:
        n[verdict(e)] = n.get(verdict(e), 0) + 1
    return {k: n[k] for k in ("explained", "probably related", "no entry", "not judged") if k in n}


def summary(eps):
    """One line for the head of a report or the weekly mail, '' without episodes."""
    eps = [e for e in eps if not e.get("since")]
    if not eps:
        return ""
    n = collections_count(eps)
    return "Alerts and the logbook: %d episodes of alerts, %s." % (len(eps), ", ".join(
        "%d %s" % (v, {"explained": "explained by an entry", "no entry": "without any entry", "probably related": "probably related to an entry",
                       "not judged": "with entries not judged yet"}[k]) for k, v in n.items()))


# --- which entries may tell about an alert -------------------------------------------------------------------------

LIVE_BACK = 7 * 86400       # an entry written in this time before an alert that names one of its units is shown in its mail
LIVE_PLACE = 48 * 3600      # one that names only its place: in this time (the work of the day, the cut of the day before)
LIVE_SHOWN = 3              # at most this many, the latest first
CLOSE = 120                 # characters around the name of the place where the words below are looked for
WIDE = 3                    # an entry that names more places than this is about the site, not about one place
QUOTE = (140, 240)          # characters quoted before and after the name
# what feeds every equipment of a place: power. It counts for an alert of any task
POWER = r"\bups\b|\bips\b|power|electric|outage|blackout|mains\b|generator|switch(?:ed|ing)? off|shut ?down|tripped"
# work on site: it counts unless the words around are those of another task (a valve repaired does not stop a power meter)
WORK = r"maintenance|intervention|restart|reboot|replac|repair|broken|unreachable|switch(?:ed|ing)? on"
UNIT = re.compile(r"(?<![A-Za-z0-9_])(?=[A-Z0-9_]*[A-Z])(?=[A-Z0-9_]*[0-9_])[A-Z0-9_]{4,}(?![A-Za-z0-9_])")
PREFIX = re.compile(r"^(?:VAC|INF|HVAC|ENV|ELE)_")


def units(subject):
    """{name: pattern} of the units an alert names (N65_UPS, SQZ0N, TUBE900N): names in capitals with a figure or
    an underscore, read in the logbook with a space or an underscore (N65 UPS)."""
    out = {}
    for u in dict.fromkeys(UNIT.findall(str(subject).replace("[SuAI] ", "", 1))):
        name = PREFIX.sub("", u).strip("_")
        if len(name) >= 4 and name not in out:
            out[name] = re.compile(r"(?<![A-Za-z0-9_])%s(?![A-Za-z0-9_])" % re.escape(name).replace("_", "[ _]?"))
    return out


def mentions(text, side="logbook"):
    """{place: [(start, end)]} of where a text names each place, a word counting for the first place that matches it."""
    s, out = text.replace("_", " "), {}
    for name, alert, log in places():
        rx = alert if side == "suai" else log
        spans = [m.span() for m in rx.finditer(s)]
        if spans:
            out[name] = spans
            s = rx.sub(lambda m: " " * len(m.group(0)), s)
    return out


def _clause(text, a, b, size=220):
    """The item of a list or the sentence around text[a:b]: cut at the nearest "; ", " - ", line end or sentence end on
    each side, `size` characters at most."""
    ends = re.compile(r";\s|\s-\s|\n|\.\s+(?=[A-Z0-9])")
    i = max([m.end() for m in ends.finditer(text, max(0, a - size), a)] or [max(0, a - size // 3)])
    m = ends.search(text, b, min(len(text), i + size))
    j = m.start() if m else min(len(text), i + size)
    return ("... " if i else "") + " ".join(text[i:j].split()).lstrip("-\u2013\u2022 ") + (" ..." if j < len(text) else "")


def related(subject, entries, now=None):
    """[(entry, quote)] of the entries that may tell about an alert, the latest first: those that name one of its
    units, and those of the last LIVE_PLACE hours that name its place with words of power, of work or of its task
    within CLOSE characters (an entry that names more than WIDE places is not about one of them). The quote is the
    sentence or the list item that holds the name."""
    now = now or time.time()
    s = str(subject).replace("[SuAI] ", "", 1).split("; already silent")[0]
    names, pl = units(s), set(where(s))
    tasks = [t for t in alertlog.tasks_of(str(subject)) if t]
    words = re.compile("|".join([POWER] + [logread.WORDS[t] for t in tasks if t in logread.WORDS]), re.I)
    work = re.compile(WORK, re.I)
    other = re.compile("|".join(w for t, w in logread.WORDS.items() if t not in tasks and "UPS" not in t), re.I) if tasks else None
    fits = lambda close: words.search(close) or (work.search(close) and not (other and other.search(close)))
    out = []
    for e in sorted(entries, key=lambda e: -e["t"]):
        text = "%s. %s" % (e["title"], e["body"] or "")
        hit = next((m.span() for rx in names.values() for m in [rx.search(text)] if m), None)
        if hit is None and pl and now - e["t"] <= LIVE_PLACE:
            named = mentions(text)
            if len(named) <= WIDE:
                hit = next(((a, b) for name, spans in named.items() if name in pl for a, b in spans
                            if fits(text[max(0, a - CLOSE):b + CLOSE])), None)
        if hit:
            out.append((e, _clause(text, *hit)))
    return out


# --- the local model reads one entry against the alerts --------------------------------------------------------------

READ_SYSTEM = """A supervisor program of a gravitational-wave interferometer mailed alerts about one place. You receive these \
alerts and ONE logbook entry written around that time, which names the place or one of the units.

Say whether the entry tells something that can explain the alerts, and copy out the part of the entry that does.

relation:
"explains": the entry describes an event or work at that place and time that produces such alerts (a power cut, a UPS \
maintenance or a broken UPS explains units on battery, units that stop communicating, readings without data or out of their \
limits; a repair, a restart or a refill explains a return or a change; a fault reported earlier explains alerts that repeat it);
"probably related": place and time agree but the entry does not say enough;
"not related": the entry is about something else, even at the same place (work on equipment that does not feed the units \
of the alerts; another place; a pressure of the air conditioning is not a vacuum pressure).

extract: the words of the entry that concern the alerts, copied exactly as they are written, without changing a word: only \
the sentence, or the item of a list, that speaks of it, with its times and its names, and nothing of what surrounds it. \
300 characters at most. Two separate passages are joined with " [...] ". Empty when not related.

reason: one short sentence that says why, with the times. Times are UTC. Use only what you are given."""
READ_SCHEMA = {"type": "object", "required": ["relation", "extract", "reason"], "properties": {
    "relation": {"type": "string", "enum": ["explains", "probably related", "not related"]},
    "extract": {"type": "string"}, "reason": {"type": "string"}}}
READ_WAIT = 300             # s the model has for one entry (it reads in the background: no alert waits for it)
READ_VALID = 12 * 3600      # its reading of an entry for a place holds this long for the next alerts of the place
READ_SCHEMA_DB = """
CREATE TABLE IF NOT EXISTS judged (entry INTEGER, place TEXT, relation TEXT, extract TEXT, reason TEXT, t REAL, model TEXT,
                                   PRIMARY KEY (entry, place));
CREATE TABLE IF NOT EXISTS toread (entry INTEGER, place TEXT, t REAL, PRIMARY KEY (entry, place));
CREATE TABLE IF NOT EXISTS shown (place TEXT, entry INTEGER, t REAL, PRIMARY KEY (place, entry));
CREATE TABLE IF NOT EXISTS followed (place TEXT PRIMARY KEY, t REAL);
"""
FOLLOW_SCHEMA = READ_SCHEMA_DB


def reader_name():
    """Name of the local model that reads the logbook entries for the mails: the one of the environment, else
    SUAI_LOGBOOK_MODEL of site.conf (the status watch runs without a model of its own). '' = none."""
    from . import site
    return llm.MODEL or site.get("SUAI_LOGBOOK_MODEL")


def reader_model():
    """The same, when the local server answers and has it."""
    name = reader_name()
    return llm.available(name) if name else ""


def _flat(text):
    return " ".join(text.split())


def checked_extract(extract, text):
    """The passages of an extract that really are in the entry, word for word (the model copies, it does not rewrite)."""
    flat, out = _flat(text), []
    for piece in re.split(r"\s*\[\s*(?:\.\.\.|\u2026)\s*\]\s*", extract or ""):
        piece = _flat(piece).strip(" \"'").strip(".\u2026").strip()
        if len(piece) >= 12 and piece in flat:
            out.append(piece)
    return " [...] ".join(out)[:420]


def read_entry(alerts, places, e, timeout=READ_WAIT, model=None, ask=None):
    """The model's reading of one entry against alerts [(t, subject)]: (relation, extract, reason), or None when it does
    not answer. The extract is kept only when it is in the entry word for word."""
    model = model or (None if ask else reader_model())
    if not model and not ask:
        return None
    text = "%s. %s" % (e["title"], e["body"] or "")
    question = "ALERTS (place: %s)\n%s\n\n==========\n\nLOGBOOK ENTRY #%d, written %s UTC by %s, section %s\nTitle: %s\n\n%s" % (
        ", ".join(sorted(places)) or "not named", "\n".join("  %s UTC  %s" % (_when(t), s.replace("[SuAI] ", "", 1)[:300]) for t, s in alerts[:10]),
        e["id"], _when(e["t"]), e.get("author") or "?", e.get("section") or "?", e["title"], e["body"] or "")
    got = ask(question) if ask else llm.chat(READ_SYSTEM, question, READ_SCHEMA, timeout=timeout, ctx=8192, think=False, model=model)
    if not got or got.get("relation") not in ("explains", "probably related", "not related"):
        return None
    return got["relation"], checked_extract(got.get("extract", ""), text), _flat(str(got.get("reason", "")))[:300]


def _readings(db, place, ids, now):
    """{entry: (relation, extract, reason)} of the readings kept for a place that still hold."""
    return {i: (rel, ex, why) for i, rel, ex, why in db.execute(
        "SELECT entry, relation, extract, reason FROM judged WHERE place=? AND t>=?", (place, now - READ_VALID)) if i in ids}


def _alerts_of(data, place, now, back=None):
    """[(t, subject)] of the alerts about a place mailed or kept for a mail in the last `back` seconds."""
    _, rows = alertlog.between(data, now - (back or FOLLOW), now + 1)
    out = []
    for t, subject, status in rows:
        s = subject.replace("[SuAI] ", "", 1)
        if status.startswith(("sent", "kept: one mail")) and not s.startswith(SKIP) and not _RETURN.search(s) and (
                place in where(s.split("; already silent")[0])):
            out.append((t, subject))
    return out


def _lines(e, quote, reading, asked=False):
    """The lines of one entry in a mail: its number, and the passage the model copied with its reading, or else the
    sentence around the name (asked: the model has been asked to read it for the next mail)."""
    out = ["  #%d  %s UTC, %s, %s" % (e["id"], _when(e["t"]), e["author"] or e["section"], e["title"][:90])]
    if reading:
        rel, extract, why = reading
        out += ['      "%s"' % (extract or quote), "      Reading of the local model: %s. %s" % (rel, why)]
    else:
        out += ['      "%s"' % quote] + (["      (not read by the local model yet: the sentence that holds the name)"] if asked else [])
    return out


# --- every alert mail against the logbook, when it is sent ---------------------------------------------------------

def live(data, subject, now=None, reader=None):
    """The lines added to an alert mail: what the logbook says of the units and the place of the alert, read now.
    '' for an alert that names neither a unit nor a place, and for SuAI's own reading chain. An entry the local model
    has read for the place is given with the passage it copied and its reading, and left out when it read it as not
    related (its number stays); one not read yet is given by the sentence that holds the name, and asked to the model
    for the next mail about the place: no mail waits for the model."""
    from . import logbuffer
    now = now or time.time()
    s = str(subject).replace("[SuAI] ", "", 1)
    if s.startswith(SKIP):
        return ""
    names, pl = units(s.split("; already silent")[0]), where(s.split("; already silent")[0])
    if not names and not pl:
        return ""
    db = logbuffer.open_db(data)
    try:
        read = logbuffer.fresh(db, now, reader=reader)
        found = related(subject, logbuffer.entries(db, now - LIVE_BACK, now + 3600), now)
        db.executescript(READ_SCHEMA_DB)                        # shown in a mail about these places: not mailed again after it
        db.executemany("INSERT OR IGNORE INTO shown VALUES (?,?,?)", [(place, e["id"], now) for place in pl for e, _ in found])
        got = _readings(db, pl[0], {e["id"] for e, _ in found}, now) if pl else {}
        asked = bool(pl and reader_name())
        if asked:                                               # the others are read in the background, for the next mail
            db.executemany("INSERT OR IGNORE INTO toread VALUES (?,?,?)", [(e["id"], pl[0], now) for e, _ in found if e["id"] not in got])
        db.commit()
    finally:
        db.close()
    days, hours, at = LIVE_BACK // 86400, LIVE_PLACE // 3600, ", ".join(pl)
    state = "logbook read at %s UTC" % time.strftime("%H:%M", time.gmtime(read)) if now - read < 3600 else (
        "the logbook could not be read now: entries as of %s UTC" % _when(read) if read else "the logbook could not be read")
    apart = [e["id"] for e, _ in found if got.get(e["id"], ("",))[0] == "not related"]
    found = [(e, q) for e, q in found if e["id"] not in apart]
    aside = "  Read by the local model as not related to these alerts: %s" % ", ".join("#%d" % i for i in apart) if apart else ""
    if not found:
        return "IN THE LOGBOOK: nothing found (%s; %s).\n%s" % ("; ".join(
            (["no entry of the last %d days names a unit of this alert" % days] if names else []) +
            (["no entry of the last %d hours speaks of power, of work or of the same task at %s" % (hours, at)] if pl else [])), state,
            aside + "\n" if aside else "")
    out = ["IN THE LOGBOOK (entries that %s; picked by their words; %s)" % (" or that ".join(
        (["name a unit of this alert, last %d days," % days] if names else []) +
        (["speak of power, of work or of the same task at %s, last %d hours" % (at, hours)] if pl else [])).rstrip(","), state)]
    for e, quote in found[:LIVE_SHOWN]:
        out += _lines(e, quote, got.get(e["id"]), asked)
    if len(found) > LIVE_SHOWN:
        out.append("  and %d earlier: %s" % (len(found) - LIVE_SHOWN, ", ".join("#%d" % e["id"] for e, _ in found[LIVE_SHOWN:LIVE_SHOWN + 8])))
    return "\n".join(out + ([aside] if aside else [])) + "\n"


def read_pending(data, now=None, ask=None, limit=6):
    """The model reads the entries that a mail showed without its reading, against the alerts of their place. Run in
    the background by the status watch. Returns the number read."""
    from . import logbuffer
    now = now or time.time()
    db = logbuffer.open_db(data)
    n = 0
    try:
        db.executescript(READ_SCHEMA_DB)
        model = None if ask else reader_model()
        if not model and not ask:
            return 0
        for i, place, t in db.execute("SELECT entry, place, t FROM toread ORDER BY t").fetchall()[:limit]:
            alerts = _alerts_of(data, place, now) if now - t <= READ_VALID else []
            row = db.execute("SELECT id, t, section, author, title, body FROM entries WHERE id=?", (i,)).fetchone()
            got = read_entry(alerts, {place}, dict(zip(("id", "t", "section", "author", "title", "body"), row)), model=model, ask=ask) if alerts and row else None
            if got:
                db.execute("INSERT OR REPLACE INTO judged VALUES (?,?,?,?,?,?,?)", (i, place) + got + (now, model or "test"))
                n += 1
            if got or not alerts or not row:                    # no answer: asked again at the next round
                db.execute("DELETE FROM toread WHERE entry=? AND place=?", (i, place))
            db.commit()
    finally:
        db.close()
    return n


# --- an entry written after the alerts of a place -------------------------------------------------------------------

FOLLOW = 12 * 3600          # after an alert, the logbook is looked at again for this long
FOLLOW_EVERY = 1800         # and its listing of the day read again this often at most, while alerts are that recent
FOLLOW_CHECK = 300          # the status watch asks this often (the entries may also come with the reading of another mail)
FOLLOW_FAMILY = "Logbook"
_RETURN = re.compile(r"OK again|back to usual|data back$| back$|alarm ended|measures again|communicating again")
_asked = [0.0]
_worker = [None]


def follow(data, now=None, reader=None, ask=None):
    """[(subject, body)] of the mails due for the entries written after the alerts of a place: per place, the alerts
    mailed in the last FOLLOW hours and since the last such mail, against the entries written after each of them that
    no mail about the place has shown. The local model reads each entry against the alerts: an entry it reads as not
    related is not mailed (it stays for the weekly report); the others are given by the passage it copied, with its
    reading. Without the model the entries are given by the sentence that holds the name. One mail per place, recorded
    as sent when it is returned."""
    from . import logbuffer, people
    now = now or time.time()
    _, rows = alertlog.between(data, now - FOLLOW, now + 1)
    groups = {}
    for t, subject, status in rows:
        s = subject.replace("[SuAI] ", "", 1)
        if not status.startswith(("sent", "kept: one mail")) or s.startswith(SKIP) or _RETURN.search(s):
            continue
        for place in where(s.split("; already silent")[0]):
            groups.setdefault(place, []).append((t, subject))
    if not groups:
        return []
    out = []
    db = logbuffer.open_db(data)
    try:
        db.executescript(READ_SCHEMA_DB)
        read = logbuffer.fresh(db, now, age=FOLLOW_EVERY, reader=reader)
        model = None if ask else reader_model()
        for place, alerts in groups.items():
            last = db.execute("SELECT t FROM followed WHERE place=?", (place,)).fetchone()
            alerts = [a for a in alerts if not last or a[0] > last[0]]
            if not alerts:
                continue
            seen = {r[0] for r in db.execute("SELECT entry FROM shown WHERE place=?", (place,))}
            late = [e for e in logbuffer.entries(db, alerts[0][0] - logbuffer.FRESH, now + 3600) if e["id"] not in seen]
            found, told = {}, []
            for t, subject in alerts:                           # an entry counts for the alerts mailed before it was read
                got = related(subject, [e for e in late if e["t"] > t - logbuffer.FRESH], now)
                for e, quote in got:
                    found.setdefault(e["id"], (e, quote))
                told += [(t, subject)] if got else []
            if not found:
                continue
            readings = _readings(db, place, set(found), now)
            for i, (e, _q) in found.items():                    # the model reads what it has not read for this place
                if i not in readings and (model or ask):
                    got = read_entry(told, {place}, e, model=model, ask=ask)
                    if got:
                        readings[i] = got
                        db.execute("INSERT OR REPLACE INTO judged VALUES (?,?,?,?,?,?,?)", (i, place) + got + (now, model or "test"))
                        db.commit()
            apart = [i for i in found if readings.get(i, ("",))[0] == "not related"]
            db.executemany("INSERT OR IGNORE INTO shown VALUES (?,?,?)", [(place, i, now) for i in apart])      # not asked again
            db.commit()
            picked = sorted((v for i, v in found.items() if i not in apart), key=lambda x: x[0]["t"])
            if not picked:
                continue
            first, n, judged = picked[0][0], len(told), all(e["id"] in readings for e, _ in picked)
            subject = people.Subject("[SuAI] Logbook: entry #%d written after the %s on %s" % (
                first["id"], "alert" if n == 1 else "%d alerts" % n, place), FOLLOW_FAMILY, ["#%d %s" % (first["id"], place)])
            one = len(picked) == 1
            body = ["%s written after %s on %s. %s" % (
                "A logbook entry was" if one else "%d logbook entries were" % len(picked), "this alert" if n == 1 else "these %d alerts" % n, place,
                "The local model read %s against the alerts: the passage it copied and its reading are below, to be checked on the entry." % (
                    "it" if one else "them") if judged else
                "Picked by %s words, not read by the local model: to be read to see whether %s." % (
                    "its" if one else "their", ("it explains " if one else "they explain ") + ("it" if n == 1 else "them"))), "",
                    "ALERTS MAILED (%s, %s UTC)" % (place, _when(told[0][0]) if n == 1 else "%s to %s" % (
                        _when(told[0][0]), time.strftime("%H:%M" if told[-1][0] // 86400 == told[0][0] // 86400 else "%d %b %H:%M", time.gmtime(told[-1][0]))))]
            body += ["  %s  %s" % (time.strftime("%H:%M", time.gmtime(t)), re.sub(r"\s+", " ", s.replace("[SuAI] ", "", 1))[:150]) for t, s in told]
            body += ["", "IN THE LOGBOOK (written since; logbook read at %s UTC)" % time.strftime("%H:%M", time.gmtime(read))]
            for e, quote in picked[:LIVE_SHOWN]:
                body += _lines(e, quote, readings.get(e["id"]))
            if len(picked) > LIVE_SHOWN:
                body.append("  and %d more: %s" % (len(picked) - LIVE_SHOWN, ", ".join("#%d" % e["id"] for e, _ in picked[LIVE_SHOWN:LIVE_SHOWN + 8])))
            db.execute("INSERT OR REPLACE INTO followed VALUES (?,?)", (place, now))
            db.executemany("INSERT OR IGNORE INTO shown VALUES (?,?,?)", [(place, e["id"], now) for e, _ in picked])
            db.commit()
            out.append((subject, "\n".join(body) + "\n"))
    finally:
        db.close()
    return out


def watch(data, now=None, send=None, reader=None, wait=False):
    """Called by the status watch each cycle; every FOLLOW_CHECK seconds it starts, apart from the watch itself (the
    model takes a minute for an entry, and no cycle waits for it), the reading of the entries shown without the
    model's reading and the search for entries written after the alerts. wait: the tests wait for the end."""
    import threading
    now = now or time.time()
    if 0 <= now - _asked[0] < FOLLOW_CHECK or (_worker[0] is not None and _worker[0].is_alive()):
        return False
    _asked[0] = now

    def work():
        import logging
        try:
            read_pending(data, now)
            for subject, body in follow(data, now, reader):
                if send:
                    send(subject, body)
        except Exception as exc:
            logging.getLogger("suai.statuswatch").warning("logbook not looked at again: %s", str(exc)[:200])
    _worker[0] = threading.Thread(target=work, name="logbook", daemon=True)
    _worker[0].start()
    if wait:
        _worker[0].join()
    return True


def main():
    import argparse
    p = argparse.ArgumentParser(prog="suai.logcross")
    p.add_argument("--data", default="/var/lib/suai")
    p.add_argument("--days", type=float, default=7)
    p.add_argument("--model", action="store_true", help="ask the language model (and keep its verdicts)")
    a = p.parse_args()
    now = time.time()
    eps = cross(a.data, now - a.days * 86400, now, a.model, log=print if a.model else None)
    print(summary(eps))
    for e in eps:
        print("\n".join(lines(e)))


if __name__ == "__main__":
    main()
