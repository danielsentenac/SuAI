"""Major site events, read from the logbook: a general power outage and the like.

An event of this size is written about by many groups for days (operators, electronics, vacuum, computing ...).
That is how it is recognised: the same kind of event named by several entries from several sections. Every
report then opens with it, because most of what the supervisor sees in those days follows from it.

Run:  python3 -m suai.siteevents daily --data /var/lib/suai     (reads the last weeks of the logbook, keeps the events)
      python3 -m suai.siteevents status --data /var/lib/suai [--days 30]
"""
import argparse
import calendar
import pathlib
import re
import sqlite3
import time

from . import pressurewatch

KINDS = (
    ("GENERAL POWER OUTAGE", r"power outage|black-?out|power cut|uncontrolled shutdown|lack of electrical power|loss of (?:the )?(?:electrical |mains )?power|power failure"),
    ("EARTHQUAKE", r"earthquake"),
    ("FIRE OR FLOOD", r"\bfire alarm|\bflood(?:ing|ed)?\b|water leak in"),
)
MIN_ENTRIES, MIN_SECTIONS = 3, 2      # entries, and different logbook sections, that must name the event
LOOKBACK = 28                         # days of logbook read behind a report period: the entries come for weeks after
AFTERMATH = 21                        # an event stays in the reports while entries of the period still speak of it, up to this
OPERATOR = "Operations Report"
MONTHS = "jan feb mar apr may jun jul aug sep oct nov dec".split()
DATE = re.compile(r"\b(?:(\d{1,2})(?:st|nd|rd|th)?\s+(?:of\s+)?(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.?|"
                  r"(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.?\s+(\d{1,2})(?:st|nd|rd|th)?)(?:,?\s+(20\d\d))?", re.I)

SCHEMA = pressurewatch.SCHEMA + """
CREATE TABLE IF NOT EXISTS site_events(kind TEXT, day INTEGER, entries TEXT, sections TEXT, operator TEXT, last REAL, PRIMARY KEY(kind, day));
"""


def dates_near(text, pattern, entry_t, span=120):
    """Days (unix day numbers) written within `span` characters of a mention of the event; the year is the entry's
    unless written, and a date is never after the entry."""
    out = []
    year = time.gmtime(entry_t).tm_year
    for m in re.finditer(pattern, text, re.I):
        for d in DATE.finditer(text[max(0, m.start() - span):m.end() + span]):
            dom, mon = (d.group(1), d.group(2)) if d.group(1) else (d.group(4), d.group(3))
            y = int(d.group(5)) if d.group(5) else year
            try:
                day = calendar.timegm((y, MONTHS.index(mon.lower()[:3]) + 1, int(dom), 0, 0, 0)) // 86400
            except ValueError:
                continue
            if day > entry_t // 86400 and not d.group(5):
                day = calendar.timegm((y - 1, MONTHS.index(mon.lower()[:3]) + 1, int(dom), 0, 0, 0)) // 86400
            if day <= entry_t // 86400:
                out.append(int(day))
    return out


def detect(entries):
    """entries: dicts id, t, section, title, body. Returns the major events: kind, day, entries, sections, operator."""
    out = []
    for kind, pattern in KINDS:
        votes = {}                                             # day -> {entry id: entry}
        for e in entries:
            text = "%s. %s" % (e["title"], e.get("body") or "")
            if not re.search(pattern, text, re.I):
                continue
            days = dates_near(text, pattern, e["t"])
            for day in set(days) or {None}:
                votes.setdefault(day, {})[e["id"]] = e
        undated = votes.pop(None, {})
        # days close together are one event: its day is the one most entries write
        merged = {}
        for day in sorted(votes, key=lambda d: (-len(votes[d]), d)):
            near = [m for m in merged if abs(m - day) <= 3]
            merged.setdefault(near[0] if near else day, {}).update(votes[day])
        votes = merged
        # each entry without a date speaks of the last dated event before it
        for e in undated.values():
            before = [d for d in votes if d <= e["t"] // 86400 and e["t"] // 86400 - d <= AFTERMATH + LOOKBACK]
            if before:
                votes[max(before)][e["id"]] = e
        for day, es in sorted(votes.items()):
            es = sorted(es.values(), key=lambda e: e["t"])
            sections = sorted({e["section"].split(">")[0].strip() for e in es})
            if len(es) >= MIN_ENTRIES and len(sections) >= MIN_SECTIONS:
                ops = [e for e in es if OPERATOR in e["section"]]
                out.append({"kind": kind, "day": int(day), "entries": [e["id"] for e in es], "sections": sections,
                            "operator": ops[0]["id"] if ops else None, "last": float(es[-1]["t"])})
    return out


def open_db(data):
    con = sqlite3.connect(str(pathlib.Path(data) / "siteevents.sqlite"), timeout=30)
    con.executescript(SCHEMA)
    return con


def read_logbook(con, t0, t1, fetch=True):
    pressurewatch.logbook_entries(con, t0, t1, fetch)
    return [dict(zip(("id", "t", "section", "title", "body"), r)) for r in
            con.execute("SELECT id, t, section, title, body FROM logbook WHERE t>=? AND t<=? ORDER BY t", (t0, t1))]


def refresh(con, now, days=LOOKBACK + AFTERMATH, fetch=True):
    found = detect(read_logbook(con, now - days * 86400, now, fetch))
    for e in found:
        con.execute("INSERT OR REPLACE INTO site_events VALUES (?,?,?,?,?,?)", (
            e["kind"], e["day"], " ".join(map(str, e["entries"])), "; ".join(e["sections"]), e["operator"], e["last"]))
    con.commit()
    return found


def active(con, t0, t1):
    """Events that happened in the period, or before it while entries written in the period still speak of them."""
    out = []
    t0, t1 = float(t0), float(t1)
    for kind, day, entries, sections, operator, last in con.execute("SELECT kind, day, entries, sections, operator, last FROM site_events ORDER BY day"):
        operator = int(operator) if operator not in (None, "") else None
        if t0 // 86400 <= day <= t1 // 86400 or (day < t0 // 86400 and last >= t0 and t0 // 86400 - day <= AFTERMATH):
            out.append({"kind": kind, "day": day, "entries": [int(x) for x in entries.split()], "sections": sections.split("; "),
                        "operator": operator, "last": last, "before": day < t0 // 86400})
    return out


def lines(events):
    out = []
    for e in events:
        date = time.strftime("%a %d %b %Y", time.gmtime(e["day"] * 86400))
        text = "%s on %s%s: named by %d logbook entries from %d sections (%s)." % (
            e["kind"], date, " (before this period; the logbook still speaks of it)" if e["before"] else "",
            len(e["entries"]), len(e["sections"]), ", ".join(e["sections"][:6]))
        text += " Operator report #%d." % e["operator"] if e["operator"] else " No operator report names it."
        others = [i for i in e["entries"] if i != e["operator"]][:8]
        if others:
            text += " Other entries: %s." % ", ".join("#%d" % i for i in others)
        out.append(text)
    return out


def report_section(data, t0, t1):
    """Text for the head of a report, or '' when nothing of that size happened."""
    if not (pathlib.Path(data) / "siteevents.sqlite").exists():
        return ""
    found = lines(active(open_db(data), t0, t1))
    if not found:
        return ""
    return "\n".join(["MAJOR SITE EVENT%s  (from the logbook; anomalies of those days are to be read in this light)" % ("" if len(found) == 1 else "S")]
                     + ["  " + x for x in found]) + "\n"


def daily(args):
    con = open_db(args.data)
    refresh(con, time.time())
    print(report_section(args.data, time.time() - args.days * 86400, time.time()) or "no major site event in the last %d days" % args.days)


def status(args):
    print(report_section(args.data, time.time() - args.days * 86400, time.time()) or "no major site event in the last %d days" % args.days)


def main():
    p = argparse.ArgumentParser(prog="suai.siteevents")
    sub = p.add_subparsers(dest="cmd", required=True)
    for name, f in (("daily", daily), ("status", status)):
        x = sub.add_parser(name)
        x.add_argument("--data", default="/var/lib/suai")
        x.add_argument("--days", type=float, default=7)
        x.set_defaults(func=f)
    a = p.parse_args()
    a.func(a)


if __name__ == "__main__":
    main()
