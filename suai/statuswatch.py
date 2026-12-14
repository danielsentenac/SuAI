"""Continuous status watch and periodic reports.

`run` polls the rule channels on the jchv servlet (read-only) and records every anomaly as an event with a
start and an end in status.sqlite. `report` turns the events into a weekly or monthly text.

What the weekly report keeps, so that it only carries relevant changes:
  - anomalies that started in the period and are still present
  - anomalies that came and went in the period (grouped per channel: how often, how long)
  - older anomalies that cleared in the period
  - anomalies still present that are not yet "known"
An anomaly that stays unchanged for `known_days` (default 21) becomes known: the report says so once, the week
it happens, and then only counts it. The monthly report lists everything, known items included.

Two kinds of event are recorded per rule: "anomaly" (the value breaks the rule) and "nodata" (no valid value).
"""
import argparse
import logging
import pathlib
import sqlite3
import time

from . import jchv
from .status import breaks, load_rules

log = logging.getLogger("suai.statuswatch")

SCHEMA = """
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY,
    channel TEXT NOT NULL, category TEXT NOT NULL, label TEXT NOT NULL,
    kind TEXT NOT NULL,              -- anomaly | nodata
    start REAL NOT NULL,             -- unix time first seen
    end REAL,                        -- unix time first seen normal again; NULL while present
    preexisting INTEGER NOT NULL,    -- 1 if already present when the watch started (true start unknown)
    first_value TEXT, last_value TEXT
);
CREATE INDEX IF NOT EXISTS events_open ON events(end);
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);
"""


class Tracker:
    """Turns successive readings into events. Holds no clock: the caller passes the time of each reading."""

    def __init__(self, path):
        self.db = sqlite3.connect(str(path))
        self.db.executescript(SCHEMA)
        self.open = {}  # (channel, rule label) -> (event id, kind, last value)
        for i, ch, label, kind, last in self.db.execute(
                "SELECT id, channel, label, kind, last_value FROM events WHERE end IS NULL"):
            self.open[(ch, label)] = (i, kind, last)
        row = self.db.execute("SELECT value FROM meta WHERE key='first_poll'").fetchone()
        self.first_poll = float(row[0]) if row else None
        row = self.db.execute("SELECT value FROM meta WHERE key='last_poll'").fetchone()
        self.last_poll = float(row[0]) if row else None

    def update(self, t, rules, values):
        """values: dict channel -> raw value. Returns the list of (what, rule, kind, value) changes."""
        fresh = self.first_poll is None
        if fresh:
            self.first_poll = t
            self.db.execute("INSERT OR REPLACE INTO meta VALUES ('first_poll', ?)", (repr(t),))
        changes = []
        for r in rules:
            key = (r["channel"], r["label"])
            v = values.get(r["channel"])
            b = breaks(r["rule"], v, r.get("limit", ""))
            kind = "nodata" if b is None else ("anomaly" if b else None)
            sv = None if v is None else str(v)
            cur = self.open.get(key)
            if cur and cur[1] != kind:
                self.db.execute("UPDATE events SET end=? WHERE id=?", (t, cur[0]))
                del self.open[key]
                changes.append(("cleared", r, cur[1], sv))
                cur = None
            if kind and not cur:
                c = self.db.execute(
                    "INSERT INTO events (channel, category, label, kind, start, end, preexisting, first_value, last_value)"
                    " VALUES (?,?,?,?,?,NULL,?,?,?)", (r["channel"], r["category"], r["label"], kind, t, int(fresh), sv, sv))
                self.open[key] = (c.lastrowid, kind, sv)
                changes.append(("started", r, kind, sv))
            elif kind and cur[2] != sv:
                self.db.execute("UPDATE events SET last_value=? WHERE id=?", (sv, cur[0]))
                self.open[key] = (cur[0], kind, sv)
        self.last_poll = t
        self.db.execute("INSERT OR REPLACE INTO meta VALUES ('last_poll', ?)", (repr(t),))
        self.db.commit()
        return changes

    def events(self):
        cols = ("id", "channel", "category", "label", "kind", "start", "end", "preexisting", "first_value", "last_value")
        return [dict(zip(cols, row)) for row in self.db.execute("SELECT %s FROM events ORDER BY start, id" % ", ".join(cols))]


def run(args):
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    rules = load_rules(args.rules)
    names = sorted({r["channel"] for r in rules})
    root = pathlib.Path(args.data)
    root.mkdir(parents=True, exist_ok=True)
    tracker = Tracker(root / "status.sqlite")
    log.info("watching %d rules on %d channels every %.0f s, %d events open", len(rules), len(names), args.period, len(tracker.open))
    skip = 2  # like the app: do not trust the very first cycles after start
    while True:
        t0 = time.time()
        try:
            vals, _gps = jchv.fetch(names, timeout=20)
            if skip:
                skip -= 1
            else:
                for what, r, kind, v in tracker.update(t0, rules, dict(zip(names, vals))):
                    log.info("%s %s: %s %s (%s) = %s", what, kind, r["category"], r["label"], r["channel"], v)
        except Exception as exc:  # servlet unreachable: nothing is recorded, open events stay open
            log.warning("poll failed: %s", str(exc)[:200])
        time.sleep(max(1.0, args.period - (time.time() - t0)))


# ---------------------------------------------------------------- reports

def _dur(seconds):
    seconds = max(0, seconds)
    if seconds < 90:
        return "%d s" % seconds
    if seconds < 5400:
        return "%d min" % round(seconds / 60)
    if seconds < 2 * 86400:
        return "%.1f h" % (seconds / 3600)
    return "%.0f days" % (seconds / 86400)


def _when(t):
    return time.strftime("%a %d %b %H:%M", time.gmtime(t))


def _name(e):
    return "%-15s %-28s %s" % (e["category"], e["label"].strip(), e["channel"])


def build_report(events, now, days=7, known_days=21, full=False, first_poll=None):
    """Return the report text. `full` (monthly) also lists the known items."""
    t0 = now - days * 86400
    known_age = known_days * 86400
    new, flap, cleared, ongoing, became_known, known = [], {}, [], [], [], []
    # a device that does not communicate is reported once, by its communication status:
    # the "no data" lines of all its channels would only repeat it
    dead = tuple(e["channel"][:-len(suf)] + "_" for e in events for suf in ("_COM_ST", "_RackStatus")
                 if e["end"] is None and e["kind"] == "anomaly" and e["channel"].endswith(suf))
    events = [e for e in events if not (e["kind"] == "nodata" and e["channel"].startswith(dead))]
    for e in events:
        end = e["end"]
        if end is not None and end < t0:
            continue
        if end is None:
            age = now - e["start"]
            if e["start"] >= t0 and not e["preexisting"]:
                new.append(e)
            elif age >= known_age:
                (became_known if age - days * 86400 < known_age else known).append(e)
            else:
                ongoing.append(e)
        elif e["start"] >= t0 and not e["preexisting"]:
            flap.setdefault((e["channel"], e["label"], e["kind"]), []).append(e)
        else:
            cleared.append(e)

    def tag(e):
        return "" if e["kind"] == "anomaly" else "  [no data]"

    out = []
    title = "monthly" if full else "weekly"
    out.append("Vacuum status report (%s): %s to %s UTC" % (title, _when(t0), _when(now)))
    if first_poll and first_poll > t0:
        out.append("Note: the watch only started on %s; earlier changes are not covered." % _when(first_poll))
    out.append("")
    out.append("NEW AND STILL PRESENT (%d)" % len(new))
    for e in new:
        out.append("  %s = %s   since %s (%s)%s" % (_name(e), e["last_value"], _when(e["start"]), _dur(now - e["start"]), tag(e)))
    out.append("")
    out.append("CAME AND WENT (%d channels)" % len(flap))
    for (_ch, _label, _kind), evs in sorted(flap.items(), key=lambda kv: -len(kv[1])):
        total = sum(x["end"] - x["start"] for x in evs)
        out.append("  %s   %d time%s, %s in total, last on %s%s" % (
            _name(evs[0]), len(evs), "" if len(evs) == 1 else "s", _dur(total), _when(evs[-1]["start"]), tag(evs[0])))
    out.append("")
    out.append("OLDER ANOMALIES THAT CLEARED (%d)" % len(cleared))
    for e in cleared:
        since = "before the watch started" if e["preexisting"] else _when(e["start"])
        out.append("  %s   present since %s, cleared %s%s" % (_name(e), since, _when(e["end"]), tag(e)))
    out.append("")
    out.append("STILL PRESENT, NOT YET KNOWN (%d)" % len(ongoing))
    for e in ongoing:
        since = "at least " if e["preexisting"] else ""
        out.append("  %s = %s   for %s%s%s" % (_name(e), e["last_value"], since, _dur(now - e["start"]), tag(e)))
    out.append("")
    out.append("NOW CONSIDERED KNOWN (unchanged for %d days; dropped from next week's list) (%d)" % (known_days, len(became_known)))
    for e in became_known:
        out.append("  %s = %s%s" % (_name(e), e["last_value"], tag(e)))
    out.append("")
    if full:
        allknown = became_known + known
        out.append("ALL KNOWN ITEMS (%d)" % len(allknown))
        for e in sorted(allknown, key=lambda x: x["start"]):
            since = "at least " if e["preexisting"] else ""
            out.append("  %s = %s   for %s%s%s" % (_name(e), e["last_value"], since, _dur(now - e["start"]), tag(e)))
    else:
        out.append("Known items not listed: %d (they are in the monthly report)." % len(known))
    return "\n".join(out) + "\n"


def report(args):
    tracker = Tracker(pathlib.Path(args.data) / "status.sqlite")
    now = tracker.last_poll or time.time()
    days = args.days or (30 if args.monthly else 7)
    text = build_report(tracker.events(), now, days=days, known_days=args.known_days, full=args.monthly,
                        first_poll=tracker.first_poll)
    from . import leakwatch
    from . import cleanwatch, pressurewatch, ups
    for section in (leakwatch.report_section(args.data, now, days),
                    pressurewatch.report_section(args.data, now, days, args.monthly),
                    cleanwatch.report_section(args.data, now, days, args.monthly),
                    ups.report_section(args.data, args.channels, now, days, args.monthly)):
        if section:
            text += "\n" + section
    if args.mail:
        from . import mailer
        subject = "[SuAI] Vacuum status, %s report, %s" % ("monthly" if args.monthly else "weekly", time.strftime("%d %b %Y", time.gmtime(now)))
        refused = mailer.send(mailer.load(args.mail), subject, text)
        print("mail accepted by the server" if not refused else "refused: %r" % (refused,))
    else:
        print(text, end="")


def main():
    p = argparse.ArgumentParser(prog="suai.statuswatch")
    sub = p.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run", help="poll the servlet and record status events")
    r.add_argument("--rules", default="config/status_rules.csv")
    r.add_argument("--data", default="/var/lib/suai")
    r.add_argument("--period", type=float, default=10.0)
    r.set_defaults(func=run)
    q = sub.add_parser("report", help="print the weekly (default) or monthly report")
    q.add_argument("--data", default="/var/lib/suai")
    q.add_argument("--monthly", action="store_true")
    q.add_argument("--days", type=float, default=0)
    q.add_argument("--known-days", type=float, default=21)
    q.add_argument("--mail", help="mail settings file; send the report instead of printing it")
    q.add_argument("--channels", default="config/channels.txt", help="buffer channel list (for the UPS section)")
    q.set_defaults(func=report)
    a = p.parse_args()
    a.func(a)


if __name__ == "__main__":
    main()
