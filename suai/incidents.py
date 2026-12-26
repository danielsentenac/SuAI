"""Daily incident digest: the alerts of a day grouped into incidents by the local model, checked by code.

One cause (a power cut, a network without power) gives many alerts. Once a day the local model receives the alerts
mailed in the day, the status events, the lowest battery charges, what feeds what (config/feeds.csv), what people
taught, and the incidents still open; it groups the alerts and names the cause when a fact shows it. Code then checks
the answer: every alert is in exactly one incident, a statement that quotes a time or a unit absent from the material
is dropped, a cause without proof becomes 'not known'. What came before (the same alert on earlier days) is found by
code, not by the model. Shown on the site only (incidents.html); nothing is mailed. Read-only.

    python3 -m suai.incidents daily --data /var/lib/suai          # yesterday (UTC)
    python3 -m suai.incidents run --data /var/lib/suai --day 2026-12-22 [--day ...]
"""
import argparse
import calendar
import csv
import json
import pathlib
import re
import sqlite3
import time

ROOT = pathlib.Path(__file__).resolve().parent.parent
SCHEMA = """
CREATE TABLE IF NOT EXISTS incidents(id INTEGER PRIMARY KEY, day INTEGER, start REAL, title TEXT, cause TEXT, proof TEXT,
    facts TEXT, consequences TEXT, alerts TEXT, keys TEXT, follows INTEGER, before TEXT);
CREATE TABLE IF NOT EXISTS days(day INTEGER PRIMARY KEY, made REAL, alerts INTEGER, seconds REAL, dropped INTEGER, note TEXT, answer TEXT);
"""
UNKNOWN = "not known"
BEFORE_DAYS = 14                     # how far back the same alert is looked for
OPEN_DAYS = 7                        # how long an incident with a cause can still take the alerts of what it feeds
SYSTEM = """You assist the people in charge of the vacuum system and of the infrastructure of a gravitational-wave interferometer (two 3 km arms, North and West, a Central Building, end buildings, a squeezing line along the start of the North arm).
A supervisor watches the plant and mails alerts. One cause (a power cut, a network without power, a server stopped) often gives many alerts. You receive: the alerts mailed in one day, the status events recorded that day, the lowest battery charge of each UPS that day, what feeds what on the site, what people taught the supervisor, and the earlier incidents that are still open.
Group the alerts into incidents: one incident per cause. Follow the chain of what feeds what: when a supply fails, everything behind it that fails in the same hours belongs to the same incident, even if hours pass between the first and the last alert. An alert that stands alone is an incident of one alert. Every alert number must appear in exactly one incident.
For each incident give:
- title: short; name the units as the alerts name them, not a place you guess.
- cause: the first cause, only if a fact of the material shows it; otherwise exactly 'not known'. Several UPS of one arm on battery in the same minute is a loss of the mains of that arm.
- proof: the one fact (time, unit, value) that shows the cause; empty when the cause is not known.
- facts: other times and units of the material that belong to the incident. Never invent a time, a unit or a value.
- consequences: what failed because of the cause.
- follows: the number of a still-open earlier incident, when the alerts of this one are about units behind its cause; otherwise 0.
Never propose an action on the plant: the supervisor only reads. Times in UTC as given. Plain short sentences."""
ANSWER = {"type": "object", "properties": {"incidents": {"type": "array", "items": {"type": "object", "properties": {
    "title": {"type": "string"}, "alerts": {"type": "array", "items": {"type": "integer"}},
    "cause": {"type": "string"}, "proof": {"type": "string"}, "facts": {"type": "array", "items": {"type": "string"}},
    "consequences": {"type": "array", "items": {"type": "string"}}, "follows": {"type": "integer"}},
    "required": ["title", "alerts", "cause", "proof", "facts", "consequences", "follows"]}}}, "required": ["incidents"]}
hm = lambda t: time.strftime("%H:%M", time.gmtime(t))
day_text = lambda d: time.strftime("%d %b %Y", time.gmtime(d * 86400)).lstrip("0")


def open_db(data):
    db = sqlite3.connect(str(pathlib.Path(data) / "incidents.sqlite"), timeout=30)
    db.row_factory = sqlite3.Row
    db.executescript(SCHEMA)
    if "answer" not in [r[1] for r in db.execute("PRAGMA table_info(days)")]:
        db.execute("ALTER TABLE days ADD COLUMN answer TEXT")          # what the model answered, before the checks
    return db


def feeds(path=None):
    """[(supply, [starts of the units behind it], sentence for the model)] from config/feeds.csv."""
    p = pathlib.Path(path or ROOT / "config" / "feeds.csv")
    if not p.exists():
        return []
    rows = csv.DictReader((l for l in open(p) if not l.startswith("#")), delimiter=";")
    return [(r["supply"].strip(), (r.get("behind") or "").split(), (r.get("text") or "").strip()) for r in rows if r.get("supply")]


def keys_of(subject):
    """The keys of an alert for 'seen before': its heading and each unit it names ('UPS on battery: N1500_UPS1,
    N1200_UPS and 1 more' -> 'ups on battery | n1500_ups1', 'ups on battery | n1200_ups'). Read from the words of the
    subject, so that old and new alerts are compared the same way."""
    s = subject.replace("[SuAI] ", "", 1)
    head, sep, rest = s.partition(": ")
    if not sep:
        return [" ".join(head.lower().split())]
    rest = re.sub(r"\(\d+ in all\)|\band \d+ more\b|\(not resent[^)]*\)", "", rest)
    items = [" ".join(x.lower().split()) for x in re.split(r"[,;]", rest) if x.strip()]
    return ["%s | %s" % (head.lower(), i) for i in dict.fromkeys(items)] or [head.lower()]


def alerts_of(data, d0, d1):
    """[(t, subject, status, [keys])] of the alerts of [d0, d1)."""
    from . import alertlog
    db = alertlog.open_db(data)
    rows = db.execute("SELECT t, subject, status FROM alerts WHERE t>=? AND t<? ORDER BY t", (d0, d1)).fetchall()
    db.close()
    return [(t, s, st, keys_of(s)) for t, s, st in rows]


def still_open(data, db, d0, feed):
    """Earlier incidents whose cause names a supply of the feed chain while units behind it are still not normal at
    d0: [(id, text for the model, [starts of the units behind the cause])]."""
    p = pathlib.Path(data) / "status.sqlite"
    if not p.exists():
        return []
    con = sqlite3.connect("file:%s?mode=ro" % p, uri=True)
    out = []
    for r in db.execute("SELECT * FROM incidents WHERE day>=? AND day<? AND cause<>? ORDER BY start", (d0 // 86400 - OPEN_DAYS, d0 // 86400, UNKNOWN)):
        said = " ".join((r["title"], r["cause"], r["proof"]))
        behind = [b for supply, bs, _ in feed if bs and supply in said for b in bs]
        if not behind:
            continue
        chans = sorted({c for b in behind for (c,) in con.execute(
            "SELECT DISTINCT channel FROM events WHERE channel LIKE ? AND start>=? AND start<? AND (end IS NULL OR end>?)",
            ("%" + b + "%", r["start"] - 3600, d0, d0))})
        if chans:
            out.append((r["id"], "%d. %s %s: %s (cause: %s). Still not normal when this day starts: %s%s" % (
                r["id"], day_text(r["day"]), hm(r["start"]), r["title"], r["cause"], ", ".join(chans[:8]), " and %d more" % (len(chans) - 8) if len(chans) > 8 else ""), behind))
    con.close()
    return out


def material(data, d0, alerts, opened, feed):
    """The text given to the model for the UTC day starting at d0."""
    d1 = d0 + 86400
    lines = ["ALERTS MAILED ON %s (UTC)" % day_text(d0 // 86400)]
    for i, (t, sub, st, _k) in enumerate(alerts, 1):
        lines.append("%d. %s  %s" % (i, hm(t), sub.replace("[SuAI] ", "")[:260]))
    units = {}
    p = pathlib.Path(data) / "status.sqlite"
    if p.exists():
        con = sqlite3.connect("file:%s?mode=ro" % p, uri=True)
        for ch, cat, label, kind, st, en in con.execute("SELECT channel, category, label, kind, start, end FROM events "
                                                        "WHERE start>=? AND start<? AND preexisting=0 ORDER BY start", (d0, d1)):
            u = ("_".join(ch.split("_")[:3]), cat, "no data" if kind == "nodata" else "not normal")   # one line per unit and kind
            x = units.setdefault(u, [0, st, en, set()])
            x[0] += 1
            x[2] = None if (en is None or x[2] is None) else max(x[2], en)
            x[3].add(label[:40])
        con.close()
    lines.append("\nSTATUS EVENTS OF THE DAY (unit, kind: number of events, first start to last end)")
    for (u, cat, kind), (n, st, en, labels) in sorted(units.items(), key=lambda kv: kv[1][1])[:140]:
        lines.append("%s  %s, %s: %d, %s to %s%s" % (u, cat, kind, n, hm(st), hm(en) if en else "still present",
                                                    "  (%s)" % "; ".join(sorted(labels)[:2]) if n <= 2 else ""))
    lines.append("\nLOWEST BATTERY CHARGE OF THE DAY (only the UPS that went below 95 %)")
    lines += lowest_charges(data, d0, d1) or ["none"]
    lines.append("\nWHAT FEEDS WHAT (from the UPS configuration and from the people in charge)")
    lines += ["- " + text for _s, _b, text in feed if text]
    lines.append("\nWHAT PEOPLE TAUGHT THE SUPERVISOR")
    lines += taught(data) or ["nothing yet"]
    lines.append("\nEARLIER INCIDENTS STILL OPEN")
    lines += [o[1] for o in opened] or ["none"]
    return "\n".join(lines)


def lowest_charges(data, d0, d1):
    import numpy as np
    from .store import Store
    names = [l.split(";")[0] for l in open(ROOT / "config" / "ups.csv") if l.strip() and not l.startswith(("#", "name;"))]
    try:
        got = Store(data).read_minutes(["INF_%s_UBCL" % n for n in names], d0, d1)
    except Exception:
        return []
    out = []
    if len(got["t"]):
        m, tt = np.asarray(got["min"], float), np.asarray(got["t"], float)
        for k, n in enumerate(names):
            col = m[:, k]
            if np.isfinite(col).any() and np.nanmin(col) < 95:
                out.append("%s: lowest charge %.0f %% at %s" % (n, np.nanmin(col), hm(tt[np.nanargmin(col)])))
    return out


def taught(data):
    """The accepted notes of the tasks an incident is about, shortened."""
    p = pathlib.Path(data) / "knowledge.sqlite"
    if not p.exists():
        return []
    con = sqlite3.connect("file:%s?mode=ro" % p, uri=True)
    try:
        rows = con.execute("SELECT task, item, text FROM notes WHERE state='accepted' AND source='person' ORDER BY id").fetchall()
    except sqlite3.OperationalError:
        rows = []
    con.close()
    return ["- %s, %s: %s" % (t, i, x[:300]) for t, i, x in rows][-25:]


WORD = re.compile(r"\b[A-Z][A-Za-z0-9]*(?:_[A-Za-z0-9]+)+\b|\b[A-Z]{2,}[0-9][A-Z0-9]*\b|\b\d{1,2}:\d{2}\b")


def unsupported(text, source):
    """The times and unit names of `text` that are not in `source` (what the model was given)."""
    return [w for w in WORD.findall(text) if w not in source]


def checked(answer, alerts, source, opened=()):
    """The incidents of the model's answer made safe: (incidents, number of statements dropped).
    - every alert is in exactly one incident: a second use is removed, an alert left out becomes an incident alone;
    - a fact, a consequence or a proof that quotes a time or a unit absent from the material is dropped;
    - a cause without proof, or that quotes something absent, becomes 'not known';
    - a title is the model's only for several alerts and when the units it names are in those alerts; otherwise the
      subject of the first alert;
    - `follows` must be one of the incidents still open, and an alert of the incident must name a unit behind its cause."""
    out, used, dropped = [], set(), 0
    for i in (answer or {}).get("incidents", []):
        mine = [n for n in dict.fromkeys(i.get("alerts", [])) if isinstance(n, int) and 1 <= n <= len(alerts) and n not in used]
        if not mine:
            continue
        used.update(mine)
        keep = lambda xs: [x.strip() for x in xs if x.strip() and not unsupported(x, source)]
        facts, cons = keep(i.get("facts", [])), keep(i.get("consequences", []))
        dropped += len(i.get("facts", [])) + len(i.get("consequences", [])) - len(facts) - len(cons)
        cause, proof = (i.get("cause") or "").strip(), (i.get("proof") or "").strip()
        if cause.lower().rstrip(".") in ("", UNKNOWN, "cause " + UNKNOWN, "unknown"):
            cause, proof = UNKNOWN, ""
        elif not proof or unsupported(proof, source) or unsupported(cause, source):
            cause, proof, dropped = UNKNOWN, "", dropped + 1
        subjects = " ".join(alerts[n - 1][1] for n in mine)
        title = (i.get("title") or "").strip()
        if len(mine) == 1 or not title or unsupported(title, subjects):
            title = alerts[mine[0] - 1][1].replace("[SuAI] ", "")[:110]
        behind = {o[0]: o[2] for o in opened}.get(i.get("follows"), [])
        follows = i.get("follows") if any(b in subjects for b in behind) else 0
        out.append({"title": title, "alerts": sorted(mine), "cause": cause, "proof": proof, "facts": facts, "consequences": cons, "follows": follows})
    for n in range(1, len(alerts) + 1):                       # left out by the model: alone
        if n not in used:
            out.append({"title": alerts[n - 1][1].replace("[SuAI] ", "")[:90], "alerts": [n], "cause": UNKNOWN, "proof": "", "facts": [], "consequences": [], "follows": 0})
    return sorted(out, key=lambda x: x["alerts"][0]), dropped


def seen_before(data, d0, keys):
    """When the same alerts (same heading, same unit) were mailed on the earlier days: [(t, subject)] oldest first,
    one per day. Found by code from the alert log."""
    mine, out, days = set(keys), [], set()
    for t, s, _st, ks in alerts_of(data, d0 - BEFORE_DAYS * 86400, d0):
        if mine & set(ks) and t // 86400 not in days:
            days.add(t // 86400)
            out.append((t, s.replace("[SuAI] ", "")))
    return out


def run_day(data, d0, ask=None, feed=None):
    """Write the incidents of the UTC day starting at d0. Returns (alerts, incidents, statements dropped)."""
    from . import llm
    db, feed = open_db(data), feeds() if feed is None else feed
    alerts = alerts_of(data, d0, d0 + 86400)
    day = int(d0 // 86400)
    db.execute("DELETE FROM incidents WHERE day=?", (day,))
    if not alerts:
        db.execute("INSERT OR REPLACE INTO days VALUES (?,?,?,?,?,?,?)", (day, time.time(), 0, 0, 0, "", ""))
        db.commit()
        return 0, 0, 0
    opened = still_open(data, db, d0, feed)
    text = material(data, d0, alerts, opened, feed)
    t = time.time()
    answer = (ask or (lambda x: llm.chat(SYSTEM, x, ANSWER, timeout=1500, think=False)))(text)
    took = time.time() - t
    note = "" if answer else "the local model gave no answer (%s): each alert stands alone" % ((llm.LAST.get("error") or llm.LAST.get("reason") or "no reason given"))
    found, dropped = checked(answer, alerts, text, opened)
    for i in found:
        mine = [alerts[n - 1] for n in i["alerts"]]
        keys = sorted({k for a in mine for k in a[3]})
        db.execute("INSERT INTO incidents (day, start, title, cause, proof, facts, consequences, alerts, keys, follows, before) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                   (day, mine[0][0], i["title"], i["cause"], i["proof"], json.dumps(i["facts"]), json.dumps(i["consequences"]),
                    json.dumps([[a[0], a[1], a[2]] for a in mine]), json.dumps(keys), i["follows"], json.dumps(seen_before(data, d0, keys))))
    db.execute("INSERT OR REPLACE INTO days VALUES (?,?,?,?,?,?,?)", (day, time.time(), len(alerts), took, dropped, note, json.dumps(answer) if answer else ""))
    db.commit()
    return len(alerts), len(found), dropped


def recent(data, days=14, now=None):
    """[(day row, [incident rows])] newest day first, for the page."""
    if not (pathlib.Path(data) / "incidents.sqlite").exists():
        return []
    db = open_db(data)
    last = int((now or time.time()) // 86400)
    return [(d, db.execute("SELECT * FROM incidents WHERE day=? ORDER BY start", (d["day"],)).fetchall())
            for d in db.execute("SELECT * FROM days WHERE day>? ORDER BY day DESC", (last - days,))]


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("what", choices=("daily", "run"))
    p.add_argument("--data", default="/var/lib/suai")
    p.add_argument("--day", action="append", default=[], help="a UTC day, 2026-12-22 (run)")
    a = p.parse_args()
    days = [calendar.timegm(time.strptime(d, "%Y-%m-%d")) for d in a.day] if a.what == "run" else [(time.time() // 86400 - 1) * 86400]
    for d0 in days:
        n, k, dropped = run_day(a.data, d0)
        print("%s: %d alerts in %d incidents, %d statements dropped" % (day_text(d0 // 86400), n, k, dropped), flush=True)


if __name__ == "__main__":
    main()
