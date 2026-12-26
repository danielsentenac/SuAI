"""Drafts of logbook entries, one per task, written from the chapter of the task in the weekly report.

For each task: the chapter of the report (what the supervisor measured), the alerts it mailed in the period, and the
earlier logbook entries of the last year that name the same equipment and places (suai.logbuffer) are put
together. The local language model (suai.llm), when there is one, writes the title and the text and chooses, among
those earlier entries only, the ones worth pointing to; any other entry number it writes is removed. Without the
model, the draft lists the findings of the chapter as they are. The drafts are kept in logdraft.sqlite and shown at
the end of each task page of the weekly report in figures (tools/build_site.py). Nothing is posted: a person reads,
corrects and publishes.

Run:  python3 -m suai.logdraft make --data /var/lib/suai --day 2026-12-14     (again for a stored weekly report)
      python3 -m suai.logdraft show --data /var/lib/suai --day 2026-12-14
"""
import argparse
import json
import pathlib
import re
import sqlite3
import time

from . import llm, logbuffer

SCHEMA = """
CREATE TABLE IF NOT EXISTS drafts (kind TEXT, day TEXT, task TEXT, model TEXT, made REAL, section TEXT, title TEXT,
                                   body TEXT, related TEXT, PRIMARY KEY (kind, day, task));
"""
# logbook section suggested for each task
SECTION = {"VACUUM": "Vacuum", "CLEAN ROOMS": "Infrastructures > Contamination Control", "O2 SENSORS": "Safety",
           "NITROGEN TANKS": "Vacuum > Cryo Trap", "POWER SUPPLIES (UPS)": "Infrastructures > Electrical installation",
           "AIR CONDITIONING (HVAC)": "Infrastructures > Air Conditioning"}
BACK = 365 * 86400                       # how far back earlier entries are looked for (the whole buffer)
CODES = re.compile(r"(?<![A-Za-z0-9])(?:[NW](?:\d{2,4})|NEB|WEB|CEB|MCB|TB|WAB|NAB|TEB|DET|INJ|NI|WI|NE|WE|PR|SR|BS|MC|IB|"
                   r"FCEB|FCIB|FCIM|FCEM|COB|EER|DER|SQZ|TCS|SNEB|SWEB|SDB1|SDB2|SIB1|SIB2|EIB|EQB1|EQB2|GE1|GE2)(?![A-Za-z0-9])")
NOUNS = ("boiler", "chiller", "compressor", "turbo", "ion pump", "scroll", "cryotrap", "cryostat", "valve", "gauge", "RGA",
         "leak", "bake", "venting", "UPS", "generator", "battery", "switch", "particle counter", "overpressure", "humidity",
         "oxygen", "O2 sensor", "refill", "tank", "AHU", "UTA", "fan coil", "air handling", "heating", "compressed air",
         "clean room", "door", "Hymo", "Varian", "Pfeiffer", "MaxiGauge")
# words that make an earlier entry belong to a task, beyond those of suai.logread
MORE = {"AIR CONDITIONING (HVAC)": r"boiler|caldai|fan ?coil|compressor|\bahu\b|heating|air conditioner|split",
        "POWER SUPPLIES (UPS)": r"outage|black-?out|ENEL|switch|board|IPS"}
TEXT_MAX = 9000                          # characters of the chapter given to the model
SYSTEM = """You write entries for the electronic logbook of the Virgo gravitational-wave interferometer, on behalf of the
people in charge of the site infrastructure. You are given the chapter of one task of the weekly report of an automatic
supervisor (what it measured during the week), the alerts it mailed, and a list of earlier logbook entries that may concern
the same equipment. Write a short, factual entry in English for the people of the site:
- a title of at most 90 characters naming the task and the main fact of the week;
- a text that starts with one sentence summing up the week, then lists the notable facts with their dates and times (UTC)
  and the place or equipment, as short lines starting with "- "; when a fact rests on a reading, write the channel
  name and its value as the chapter gives them (e.g. "VAC_DELTAP3_PRESSURE = +7 Pa"); never invent a channel name;
- a rise: the value reached and the usual level; a status value: its meaning as the chapter gives it; several units
  with the same issue: name them all; keep "for ... from ..." and "since ..." as written; "no data" (NOTEXIST) means
  the channel is not published: never turn its label into a fact;
- only facts present in the chapter or the alerts: no cause, no advice, no number that is not in them;
- when nothing notable happened, say so in one or two lines;
- do not mention the supervisor, the report or the language model; do not sign;
- refer to an earlier entry only as #NNNNN and only when it is in the list given; return in "related" the numbers of the
  earlier entries that concern the same equipment or the same event (at most 5, none when none really does)."""
SCHEMA_OUT = {"type": "object", "required": ["title", "body", "related"], "properties": {
    "title": {"type": "string"}, "body": {"type": "string"}, "related": {"type": "array", "items": {"type": "integer"}}}}


def open_db(data):
    db = sqlite3.connect(str(pathlib.Path(data) / "logdraft.sqlite"), timeout=30)
    db.executescript(SCHEMA)
    return db


def chapter(report, task):
    """Text of the chapter of a task in a report ('' when absent), without its title bars."""
    m = re.search(r"^TASK \d+: %s\s*\n=+\n(.*?)(?=\n=+\n|\Z)" % re.escape(task), report, flags=re.M | re.S)
    return m.group(1).strip("\n") if m else ""


def findings(text):
    """The lines of a chapter that say something happened: lines with '->', alert lines, and the line above each '->'."""
    lines, out = text.split("\n"), []
    in_alerts = False
    for i, l in enumerate(lines):
        s = l.strip()
        if s.startswith("---"):
            in_alerts = "Alerts sent by mail" in s
            continue
        if in_alerts and re.match(r"\d\d \w{3} \d\d:\d\d UTC", s):
            out.append("alert mailed: " + s)
        elif s.startswith("->"):
            head = next((lines[j].strip() for j in range(i - 1, -1, -1) if not lines[j].strip().startswith("->")), "")
            out.append("%s: %s" % (head, s[2:].strip()) if head else s[2:].strip())
    return list(dict.fromkeys(out))


def keywords(text, top=14):
    """Places and equipment named in the text, most named first."""
    count = {}
    for c in CODES.findall(text):
        count[c] = count.get(c, 0) + 1
    for n in NOUNS:
        k = len(re.findall(r"\b%s" % re.escape(n), text, flags=0 if n.isupper() else re.I))
        if k:
            count[n] = count.get(n, 0) + k
    return [w for w, _ in sorted(count.items(), key=lambda x: -x[1])][:top]


def candidates(data, task, text, t0, t1):
    """Earlier entries (last six months, up to the end of the period) that name the same places and equipment."""
    from .logread import WORDS
    words = keywords("\n".join(findings(text)) or text)
    if not words or not (pathlib.Path(data) / "logbook.sqlite").exists():
        return []
    db = logbuffer.open_db(data)
    must = WORDS.get(task, "") + ("|" + MORE[task] if task in MORE else "")
    return [e for s, e in logbuffer.search(db, words, t1 - BACK, t1 + 1, limit=10, must=must or None) if s >= 2]


def _material(task, t0, t1, text, cands):
    when = lambda t: time.strftime("%d %b %Y %H:%M", time.gmtime(t))
    out = ["TASK: %s" % task, "PERIOD: %s to %s UTC" % (when(t0), when(t1)), "", "CHAPTER OF THE REPORT:", text[:TEXT_MAX], ""]
    out.append("EARLIER LOGBOOK ENTRIES THAT MAY CONCERN THE SAME EQUIPMENT:" if cands else "EARLIER LOGBOOK ENTRIES: none")
    for e in cands:
        out.append("#%d  %s  %s  [%s]  %s: %s" % (e["id"], when(e["t"]), e["author"], e["section"], e["title"],
                                                 re.sub(r"\s+", " ", e["body"] or "")[:300]))
    return "\n".join(out)


def _clean(body, allowed):
    """Entry numbers the model may cite are those given; any other #NNNNN loses its number."""
    return re.sub(r"#(\d{5,6})\b", lambda m: m.group(0) if int(m.group(1)) in allowed else "an earlier entry", body).strip()


def draft(data, task, report, t0, t1, use_model=True):
    """{task, section, title, body, related: [entries], model}."""
    text = chapter(report, task)
    cands = candidates(data, task, text, t0, t1)
    span = "%s to %s" % (time.strftime("%d %b", time.gmtime(t0)), time.strftime("%d %b %Y", time.gmtime(t1)))
    model = llm.available() if use_model else ""
    got = llm.chat(SYSTEM, _material(task, t0, t1, text, cands), SCHEMA_OUT, timeout=840, think=False) if model and text else None
    allowed = {e["id"] for e in cands}
    if got and str(got.get("title", "")).strip() and str(got.get("body", "")).strip():
        title, body = str(got["title"]).strip()[:120], _clean(str(got["body"]), allowed)
        chosen = [i for i in got.get("related", []) if isinstance(i, int) and i in allowed][:5]
        chosen += [int(i) for i in re.findall(r"#(\d{5,6})", body) if int(i) in allowed and int(i) not in chosen]
    else:
        model = ""
        from .brief import new_items                            # the new anomalies too, as in the weekly mail
        found = list(dict.fromkeys(findings(text) + ["new, still present: " + x for x in new_items(text)]))
        title = "%s: week of %s%s" % (task.capitalize().replace("(ups)", "(UPS)").replace("(hvac)", "(HVAC)"), span,
                                      "" if found else ", nothing to report")
        body = ("Notable facts of the week (%s UTC):\n" % span + "\n".join("- " + f for f in found)) if found else \
            "Nothing notable in the week of %s." % span
        chosen = [e["id"] for e in cands[:4]] if found else []
    related = [e for e in cands if e["id"] in chosen]
    return {"task": task, "section": SECTION.get(task, ""), "title": title, "body": body, "related": related, "model": model}


def plain(d):
    """The entry as text to paste in the logbook: title, text, then the earlier entries with their addresses."""
    out = [d["body"]]
    if d["related"]:
        out += ["", "Related entries:"] + ["- #%d (%s, %s): %s  %s" % (
            e["id"], time.strftime("%d %b %Y", time.gmtime(e["t"])), e["author"], e["title"], logbuffer.URL % e["id"]) for e in d["related"]]
    return "\n".join(out)


def make_all(data, kind, day, report, t0, t1, tasks, use_model=True, log=print):
    db = open_db(data)
    for task in tasks:
        d = draft(data, task, report, t0, t1, use_model)
        db.execute("INSERT OR REPLACE INTO drafts VALUES (?,?,?,?,?,?,?,?,?)", (
            kind, day, task, d["model"], time.time(), d["section"], d["title"], d["body"], json.dumps(d["related"])))
        db.commit()
        log("logbook draft %s: %s (%d related)" % (task, d["title"], len(d["related"])))


def stored(data, kind, day):
    """{task: draft} kept for a report ({} when none)."""
    if not (pathlib.Path(data) / "logdraft.sqlite").exists():
        return {}
    db = open_db(data)
    cols = ("task", "model", "made", "section", "title", "body", "related")
    out = {}
    for r in db.execute("SELECT %s FROM drafts WHERE kind=? AND day=?" % ", ".join(cols), (kind, day)):
        d = dict(zip(cols, r))
        d["related"] = json.loads(d["related"])
        out[d["task"]] = d
    return out


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("what", choices=("make", "show"))
    p.add_argument("--data", default="/var/lib/suai")
    p.add_argument("--kind", default="weekly")
    p.add_argument("--day", required=True, help="last day of the report period, YYYY-MM-DD")
    p.add_argument("--no-model", action="store_true")
    a = p.parse_args()
    if a.what == "make":
        from . import reportdb
        r = next((r for r in reportdb.rows(reportdb.open_db(a.data), a.kind) if r["day"] == a.day), None)
        if r is None:
            raise SystemExit("no %s report stored for %s" % (a.kind, a.day))
        make_all(a.data, a.kind, a.day, r["body"], r["t0"], r["t1"], llm.TASKS, not a.no_model)
    for task, d in stored(a.data, a.kind, a.day).items():
        print("=" * 78 + "\n%s   [section: %s]   [%s]\nTitle: %s\n\n%s\n" % (task, d["section"], d["model"] or "no model", d["title"], plain(d)))


if __name__ == "__main__":
    main()
