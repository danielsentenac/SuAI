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
SKIP = ("Channel servlet", "Weekly report", "Monthly report")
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
