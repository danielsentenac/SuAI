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
import itertools
import logging
import os
import pathlib
import re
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
    preexisting INTEGER NOT NULL,    -- 1 if already present when the watch or its rule started (true start unknown)
    first_value TEXT, last_value TEXT
);
CREATE INDEX IF NOT EXISTS events_open ON events(end);
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS mailed (event_id INTEGER PRIMARY KEY, t REAL);  -- events already announced by mail
CREATE TABLE IF NOT EXISTS rules_seen (channel TEXT, label TEXT, t REAL, PRIMARY KEY (channel, label));  -- first evaluation
CREATE TABLE IF NOT EXISTS gaps (     -- every spell without valid data of a watched channel, however short (no event, no mail)
    id INTEGER PRIMARY KEY, channel TEXT NOT NULL,
    start REAL NOT NULL, end REAL,    -- first poll without data, first poll with data again (NULL while missing)
    value TEXT,                       -- what was read instead of a value (NOTEXIST, an empty string, 0 for plant readings, ...)
    preexisting INTEGER NOT NULL      -- 1 if already missing when the watch or its rule started
);
CREATE INDEX IF NOT EXISTS gaps_start ON gaps(start);
CREATE TABLE IF NOT EXISTS blind (start REAL NOT NULL, end REAL NOT NULL, PRIMARY KEY (start));  -- SuAI read nothing
CREATE UNIQUE INDEX IF NOT EXISTS gaps_once ON gaps(channel, start);
"""


class Tracker:
    """Turns successive readings into events. Holds no clock: the caller passes the time of each reading."""

    def __init__(self, path):
        self.db = sqlite3.connect(str(path))
        self.db.executescript(SCHEMA)
        if "detail" not in [c[1] for c in self.db.execute("PRAGMA table_info(events)")]:
            self.db.execute("ALTER TABLE events ADD COLUMN detail TEXT")      # what failed, noted when the event started
        self._merge_gaps()
        self.open = {}  # (channel, rule label) -> (event id, kind, last value)
        self.gap = {}   # (channel, rule label) -> (time the data stopped, preexisting) while a loss is still short
        for i, ch, label, kind, last in self.db.execute(
                "SELECT id, channel, label, kind, last_value FROM events WHERE end IS NULL"):
            self.open[(ch, label)] = (i, kind, last)
        row = self.db.execute("SELECT value FROM meta WHERE key='first_poll'").fetchone()
        self.first_poll = float(row[0]) if row else None
        row = self.db.execute("SELECT value FROM meta WHERE key='last_poll'").fetchone()
        self.last_poll = float(row[0]) if row else None
        self.seen = {(c, l) for c, l in self.db.execute("SELECT channel, label FROM rules_seen")}
        from . import status                     # analysers that read negative peaks: known again after a restart
        for k, v in self.db.execute("SELECT key, value FROM meta WHERE key LIKE 'negative:%'"):
            status.NEGATIVE.setdefault(k.split(":", 1)[1], float(v))
        self.gaps_open = dict(self.db.execute("SELECT channel, id FROM gaps WHERE end IS NULL"))
        if self.last_poll:
            self.db.execute("DELETE FROM gaps WHERE end < ?", (self.last_poll - GAPS_KEEP,))
            self.db.commit()

    def _merge_gaps(self):
        """Short no-data spells recorded before they were ignored are removed: a channel that came back in the state it
        had (a producer restarted) keeps one event across the spell."""
        rows = self.db.execute("SELECT id, channel, label, kind, start, end, last_value FROM events"
                               " ORDER BY channel, label, start, id").fetchall()
        mailed = dict(self.db.execute("SELECT event_id, t FROM mailed"))
        drop, keep = [], {}
        for _, g in itertools.groupby(rows, key=lambda r: (r[1], r[2])):
            g, out, i = [list(r) for r in g], [], 0
            while i < len(g):
                e = g[i]
                if e[3] != "nodata" or e[5] is None or e[5] - e[4] >= NODATA_AFTER:
                    out.append(e)
                    i += 1
                    continue
                prev = out[-1] if out and out[-1][5] is not None and abs(out[-1][5] - e[4]) < 1 else None
                nxt = g[i + 1] if i + 1 < len(g) and abs(g[i + 1][4] - e[5]) < 1 else None
                drop.append(e[0])
                i += 1
                if prev and nxt and nxt[3] == prev[3]:
                    prev[5], prev[6] = nxt[5], nxt[6]
                    if nxt[0] in mailed and prev[0] not in mailed:
                        mailed[prev[0]] = mailed[nxt[0]]
                    drop.append(nxt[0])
                    i += 1
                elif prev and prev[3] == "anomaly":
                    prev[5] = e[5]
                else:
                    continue
                keep[prev[0]] = prev
        if not drop:
            return
        for e in keep.values():
            self.db.execute("UPDATE events SET end=?, last_value=? WHERE id=?", (e[5], e[6], e[0]))
            if e[0] in mailed:
                self.db.execute("INSERT OR IGNORE INTO mailed VALUES (?, ?)", (e[0], mailed[e[0]]))
        self.db.executemany("DELETE FROM events WHERE id=?", [(i,) for i in drop])
        self.db.executemany("DELETE FROM mailed WHERE event_id=?", [(i,) for i in drop])
        self.db.commit()

    def update(self, t, rules, values):
        """values: dict channel -> raw value. Returns the list of (what, rule, kind, value) changes."""
        from . import status
        fresh = self.first_poll is None
        if fresh:
            self.first_poll = t
            self.db.execute("INSERT OR REPLACE INTO meta VALUES ('first_poll', ?)", (repr(t),))
        changes = []
        missing, starting = {}, set()             # channels without valid data at this poll; channels of new rules
        seeding = not fresh and not self.seen    # first run with the table: the rules already there are not new
        for r in rules:
            key = (r["channel"], r["label"])
            new = key not in self.seen           # a rule added to a running watch: what it finds now was already there
            if new:
                self.seen.add(key)
                self.db.execute("INSERT OR IGNORE INTO rules_seen VALUES (?,?,?)", key + (t,))
                new = not seeding
            v = values.get(r["channel"])
            b = breaks(r["rule"], v, r.get("limit", ""))
            if b and r.get("category") == "TurboSpeed" and status.standby_speed(r["channel"], v, r.get("limit"), values):
                b = False                         # a pump put in standby turns slower on purpose
            if b and status.not_measuring(r["channel"], values, t):
                b = False                         # an analyser that reads negative peaks does not measure
            kind = "nodata" if b is None else ("anomaly" if b else None)
            sv = None if v is None else str(v)
            if kind == "nodata":
                missing[r["channel"]] = sv
            if fresh or new:
                starting.add(r["channel"])
            cur = self.open.get(key)
            start, pre = t, fresh or new
            if kind == "nodata" and not (cur and cur[1] == "nodata"):
                # a short loss of data (a producer restarted) is no change: the state stays the one known before,
                # and only a loss lasting NODATA_AFTER becomes an event, from the moment the data stopped
                start, pre = self.gap.setdefault(key, (t, pre))
                if t - start < NODATA_AFTER:
                    continue
            self.gap.pop(key, None)
            if cur and cur[1] != kind:
                self.db.execute("UPDATE events SET end=? WHERE id=?", (start, cur[0]))
                del self.open[key]
                changes.append(("cleared", r, cur[1], sv))
                cur = None
            if kind and not cur:
                c = self.db.execute(
                    "INSERT INTO events (channel, category, label, kind, start, end, preexisting, first_value, last_value)"
                    " VALUES (?,?,?,?,?,NULL,?,?,?)", (r["channel"], r["category"], r["label"], kind, start, int(pre), sv, sv))
                self.open[key] = (c.lastrowid, kind, sv)
                changes.append(("started", r, kind, sv))
            elif kind and cur[2] != sv:
                self.db.execute("UPDATE events SET last_value=? WHERE id=?", (sv, cur[0]))
                self.open[key] = (cur[0], kind, sv)
        watched = {r["channel"] for r in rules}
        for key in [k for k in self.open if k[0] not in watched]:     # its rule was removed or shelved: nothing is open on it
            self.db.execute("UPDATE events SET end=? WHERE id=?", (t, self.open.pop(key)[0]))
        self._record_gaps(t, missing, starting, {r["channel"] for r in rules})
        self.last_poll = t
        self.db.execute("INSERT OR REPLACE INTO meta VALUES ('last_poll', ?)", (repr(t),))
        for unit in {status.analyser(r["channel"]) for r in rules} - {None}:
            status.not_measuring(unit + "_000", values, t)                    # followed at every poll, break or not
        self.db.execute("DELETE FROM meta WHERE key LIKE 'negative:%'")
        self.db.executemany("INSERT INTO meta VALUES (?, ?)", [("negative:" + u, repr(x)) for u, x in status.NEGATIVE.items()])
        self.db.commit()
        return changes

    def _record_gaps(self, t, missing, starting, watched):
        """Open a gap for each channel that has just lost its data, close the gaps of the channels that have it again
        (or are no longer watched)."""
        for ch, v in missing.items():
            if ch not in self.gaps_open:
                c = self.db.execute("INSERT OR IGNORE INTO gaps (channel, start, end, value, preexisting) VALUES (?,?,NULL,?,?)",
                                    (ch, t, v, int(ch in starting)))
                self.gaps_open[ch] = c.lastrowid
        for ch in [c for c in self.gaps_open if c not in missing]:
            self.db.execute("UPDATE gaps SET end=? WHERE id=?", (t, self.gaps_open.pop(ch)))

    def gaps(self, t0, t1):
        """Spells without data that overlap [t0, t1): [(channel, start, end or None, value, preexisting)]."""
        return self.db.execute("SELECT channel, start, end, value, preexisting FROM gaps WHERE start < ? AND (end IS NULL OR end > ?)"
                               " ORDER BY channel, start", (t1, t0)).fetchall()

    def seed_gaps(self, older):
        """Fill the gaps table from the no-data events of an older database (before gaps were recorded). Returns the count."""
        src = sqlite3.connect(str(older))
        rows = src.execute("SELECT channel, start, end, last_value, preexisting FROM events WHERE kind='nodata'").fetchall()
        n = self.db.total_changes
        self.db.executemany("INSERT OR IGNORE INTO gaps (channel, start, end, value, preexisting) VALUES (?,?,?,?,?)",
                            [r for r in rows if r[2] is not None])
        for ch, start, _end, _v, pre in (r for r in rows if r[2] is None):   # still missing: the open gap started earlier
            self.db.execute("UPDATE gaps SET start=?, preexisting=? WHERE channel=? AND end IS NULL AND start>?", (start, pre, ch, start))
        self.db.commit()
        return self.db.total_changes - n

    def note_golden(self, defs, labels, values, changes=None):
        """Write next to a golden-state failure which of its conditions do not hold, from the same reading.
        changes: the events that have just started; None = every open failure that has no note yet."""
        from . import golden
        if changes is None:
            todo = [(i, ch) for i, ch in self.db.execute(
                "SELECT id, channel FROM events WHERE end IS NULL AND kind='anomaly' AND category='Golden' AND detail IS NULL")]
        else:
            todo = [(self.open[(r["channel"], r["label"])][0], r["channel"]) for what, r, kind, _v in changes
                    if what == "started" and kind == "anomaly" and r["category"] == "Golden"]
        for i, ch in todo:
            if ch in defs:
                why = "; ".join(golden.failing(defs[ch], values, labels))
                self.db.execute("UPDATE events SET detail=? WHERE id=?", (why or "every condition held again at the same reading", i))
        self.db.commit()

    def _unmailed(self, like):
        return self.db.execute("SELECT id, channel, start FROM events WHERE end IS NULL AND kind='anomaly' AND channel LIKE ?"
                               " AND id NOT IN (SELECT event_id FROM mailed)", (like,)).fetchall()

    def _silence(self, event_id):
        """Start of the silence an open communication event belongs to, and when it was announced (None if never).
        A status that flickers between "not communicating" and no data (NOTEXIST) is one silence, not several:
        the events of the channel that follow each other without a gap are chained back."""
        ch, start = self.db.execute("SELECT channel, start FROM events WHERE id=?", (event_id,)).fetchone()
        rows = self.db.execute("SELECT e.id, e.start, e.end, e.preexisting, m.t FROM events e LEFT JOIN mailed m ON m.event_id = e.id"
                               " WHERE e.channel=? AND e.start<=? ORDER BY e.start DESC, e.id DESC", (ch, start)).fetchall()
        first, pre, told = start, 0, None
        for i, (eid, s, e, p, m) in enumerate(rows):
            if i and (e is None or e < first - CHAIN_GAP):
                break
            first, pre = s, p
            told = told if told is not None else m
        return first, pre, told

    def ups_silent(self, now, near=None):
        """UPS units without communication for long enough, not yet announced: [(event id, name, start)].
        The start is that of the whole silence; a silence already announced is not announced again.
        near: the start of a loss that is due now; a unit that stopped within LOST_TOGETHER of it is due with it."""
        from . import ups
        rows = []
        for i, ch, _ in self._unmailed("INF_%UPS%_COM_ST"):
            first, _pre, told = self._silence(i)
            if told is None:
                rows.append((i, ch, first))
        due = ups.silent(rows, now)
        if near is not None:
            have = {i for i, _, _ in due}
            due += [u for u in ups.silent([r for r in rows if abs(r[2] - near) <= LOST_TOGETHER], now, after=0) if u[0] not in have]
        return due

    def ups_silent_all(self):
        """Every UPS unit not communicating now: [(event id, name, start of the silence, preexisting, announced at)]."""
        out = []
        for i, ch in self.db.execute("SELECT id, channel FROM events WHERE end IS NULL AND kind='anomaly'"
                                     " AND channel LIKE 'INF_%UPS%_COM_ST' ORDER BY start, channel"):
            m = re.match(r"INF_(\w*UPS\w*)_COM_ST$", ch)
            if m:
                out.append((i, m.group(1)) + self._silence(i))
        return out

    def _comm_open(self):
        """Open events of units that do not communicate, for the tasks other than the UPS units (they have their own mail):
        [(event id, channel, category, label, kind, start of the silence, preexisting, announced at, task)]."""
        out = []
        for i, ch, cat, label, kind in self.db.execute(
                "SELECT id, channel, category, label, kind FROM events WHERE end IS NULL ORDER BY start, channel"):
            task = comm_task(ch, cat, kind)
            if task:
                out.append((i, ch, cat, label, kind) + self._silence(i) + (task,))
        return out

    def comm_silent(self, now, near=None):
        """{task: [due], every: [open]} of the units not communicating. A unit is due when its communication status has said
        so for COMM_SILENT_AFTER seconds, or when its data have been missing long enough to be an event (NODATA_AFTER),
        and its silence is not announced yet. Once one unit of a task is due, the mail lists every silent unit of the task.
        A unit already silent when SuAI started watching it is listed, never announced on its own.
        near: the start of a loss that is due now; a unit that stopped within LOST_TOGETHER of it is due with it
        (29 Dec 2026: rack SQZ0N stopped 10 s after the 65N UPS and had its own mail 10 s after the mail of the UPS)."""
        due = {}
        every = self._comm_open()
        mailed = self._mailed_ids()
        racks = {rack_of(e[1]) for e in every if e[1].endswith("RackStatus") and (e[7] is not None or e[0] in mailed)}
        racks |= {rack_of(ch) for ch, in self.db.execute(       # a rack just back: its instruments may come back a bit later
            "SELECT e.channel FROM events e JOIN mailed m ON m.event_id = e.id WHERE e.channel LIKE '%RackStatus' AND e.end > ?",
            (now - RACK_GRACE,))}
        for e in every:
            i, ch, cat, label, kind, first, pre, told, task = e
            if told is not None or i in mailed:
                continue
            if kind == "nodata" and self.announced(ch, first):    # mailed with the units lost in the same minute
                self.mark_mailed([i], now)
                continue
            if rack_of(ch) in racks and not ch.endswith("RackStatus"):
                continue                  # its rack is announced: listed in the next mail, no mail of its own
            if task == "POWER SUPPLIES (UPS)" and kind == "nodata" and self.supply_cut(first, now):
                continue                  # a meter without power in a supply cut, already mailed as UPS on battery
            if not pre and (kind == "nodata" or now - first >= COMM_SILENT_AFTER or (near is not None and abs(first - near) <= LOST_TOGETHER)):
                due.setdefault(task, []).append(e)
        return {task: (d, [e for e in every if e[8] == task]) for task, d in due.items()}

    def supply_cut(self, t, now):
        """True when a UPS went on battery within CUT_NEAR of t and is still on it, or left it less than CUT_AFTER ago:
        an electrical meter that stops then lost its own supply (22 Dec 2026: NAB meter in each 1500N cut). A meter
        still silent CUT_AFTER after the cut is mailed as usual (1 Dec 2026: NAB silent until 18 Dec)."""
        return self.db.execute(
            "SELECT 1 FROM events WHERE channel LIKE 'INF_%UPS%_BATTERY_WORK_ST' AND kind='anomaly' AND start BETWEEN ? AND ?"
            " AND (end IS NULL OR end > ?) LIMIT 1", (t - CUT_NEAR, t + CUT_NEAR, now - CUT_AFTER)).fetchone() is not None

    def note_blind(self, start, end):
        """SuAI read nothing from start to end: what it finds missing at end stopped at some time in between."""
        self.db.execute("INSERT OR REPLACE INTO meta VALUES ('blind', ?)", ("%r|%r" % (start, end),))
        self.db.execute("INSERT OR REPLACE INTO blind VALUES (?, ?)", (start, end))
        self.db.commit()

    def blind_at(self, t):
        """(start, end) of the blind spell that ended within a minute of t, else None."""
        row = self.db.execute("SELECT value FROM meta WHERE key='blind'").fetchone()
        if not row:
            return None
        a, b = (float(x) for x in row[0].split("|"))
        return (a, b) if abs(t - b) <= 60 else None

    def announce(self, rows):
        """Data losses mailed before they last NODATA_AFTER (with units lost in the same minute): [(channel, start)]."""
        self.db.executemany("INSERT OR REPLACE INTO meta VALUES (?, ?)", [("told:" + ch, repr(start)) for ch, start in rows])
        self.db.commit()

    def announced(self, channel, start):
        row = self.db.execute("SELECT value FROM meta WHERE key=?", ("told:" + channel,)).fetchone()
        return row is not None and abs(float(row[0]) - start) < 1

    def losses_pending(self, now):
        """[(start, places)] of the losses that began and are not mailed yet (UPS units, racks, instruments): open, not there
        before SuAI watched, not announced, and younger than their delay (one never mailed on its own is not waited for)."""
        from . import logcross
        out = []
        for i, ch, _ in self._unmailed("INF_%UPS%_COM_ST"):
            first, pre, told = self._silence(i)
            if told is None and not pre and now - first <= COMM_SILENT_AFTER + 2 * LOST_TOGETHER:
                out.append((first, set(logcross.where(ch))))
        mailed = self._mailed_ids()
        for i, ch, _cat, label, kind, first, pre, told, _task in self._comm_open():
            if told is None and not pre and i not in mailed and kind != "nodata" and now - first <= COMM_SILENT_AFTER + 2 * LOST_TOGETHER:
                out.append((first, set(logcross.where("%s %s" % (ch, label)))))
        return [x for x in out if x[1]]

    def _hvac_open(self):
        """Open HVAC rule breaks not mailed: [(event id, channel, label, category, start, places)]."""
        from . import logcross
        rows = self.db.execute(
            "SELECT id, channel, label, category, start FROM events WHERE end IS NULL AND kind='anomaly' AND category IN (%s)"
            " AND id NOT IN (SELECT event_id FROM mailed)" % ",".join("?" * len(HVAC_CATEGORIES)), HVAC_CATEGORIES).fetchall()
        return [r + (set(logcross.where("%s %s" % (r[1], r[2]))),) for r in rows]

    def wrong_with(self, quiet, comm):
        """HVAC readings out of their limits at the place of the units lost, since the loss began: [(event id, (channel,
        label), start)]. They go in the mail of the loss (a chiller reads anything while its controller loses its power)."""
        from . import logcross
        lost = [(s, "%s UPS" % u) for _, u, s in quiet] + [(e[5], "%s %s" % (e[1], e[3])) for d, _ in comm.values() for e in d]
        if not lost:
            return []
        s0, places = min(s for s, _ in lost), set(p for _, text in lost for p in logcross.where(text))
        return [(i, (ch, label), start) for i, ch, label, _cat, start, pl in self._hvac_open() if pl & places and start >= s0 - LOST_TOGETHER]

    def lost_together(self, quiet, comm, rules, wrong=()):
        """When units of several tasks stop in the same minute: (start, the losses of that minute not due yet
        [(channel, label, task, start)]); None otherwise. quiet: Tracker.ups_silent; comm: Tracker.comm_silent;
        wrong: Tracker.wrong_with, readings of the air conditioning that go with the loss (they count as a task)."""
        starts = [(s, "POWER SUPPLIES (UPS)") for _, _, s in quiet] + [(e[5], t) for t, (d, _) in comm.items() for e in d]
        if not starts:
            return None
        s0 = min(s for s, _ in starts)
        tasks = {t for s, t in starts if s - s0 <= LOST_TOGETHER} | ({"AIR CONDITIONING (HVAC)"} if wrong else set())
        cat = {r["channel"]: (r["category"], r["label"]) for r in rules}
        due = {e[1] for d, _ in comm.values() for e in d}
        more = []
        for ch, start in self.db.execute("SELECT channel, start FROM gaps WHERE end IS NULL AND preexisting=0 AND start BETWEEN ? AND ?",
                                          (s0 - LOST_TOGETHER, s0 + LOST_TOGETHER)):
            if ch in due or ch not in cat:
                continue
            task = comm_task(ch, cat[ch][0], "nodata")
            if task and not self.announced(ch, start) and not (rack_of(ch) and any(rack_of(c) == rack_of(ch) for c in due)):
                more.append((ch, cat[ch][1], task, start))
                tasks.add(task)
        return (s0, more) if len(tasks) > 1 else None

    def loop_check(self, rows, now):
        """Episodes of the HVAC regulation loops (suai.hvac.loop_state), kept in the meta table so that a restart does not
        mail again. Returns (due, open): due = [(key, row, kind)] to mail now; open = [(key, row, kind, start, told)] of
        every episode open. An episode open at the first check ever was already there: listed, never mailed on its own."""
        from . import hvac
        first = self.db.execute("SELECT 1 FROM meta WHERE key='loops_first'").fetchone() is None
        if first:
            self.db.execute("INSERT OR REPLACE INTO meta VALUES ('loops_first', ?)", (repr(now),))
        due, still = [], []
        for d in rows:
            for kind in hvac.LOOP_KINDS:
                key = "loop:%s:%s" % (d["value"], kind)
                state = hvac.loop_state(d, kind)
                row = self.db.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
                if row is None and state:
                    self.db.execute("INSERT INTO meta VALUES (?, ?)", (key, "%r|%d|0" % (now, first)))
                    row = ("%r|%d|0" % (now, first),)
                elif row is not None and state is False:
                    self.db.execute("DELETE FROM meta WHERE key=?", (key,))
                    continue
                if row is None:
                    continue
                start, pre, told = row[0].split("|")
                last = self.db.execute("SELECT value FROM meta WHERE key=?", ("loopmail:" + key[5:],)).fetchone()
                if not int(pre) and not int(told) and (last is None or now - float(last[0]) >= hvac.LOOP_REMAIL):
                    due.append((key, d, kind))
                still.append((key, d, kind, float(start), bool(int(told)) or bool(int(pre))))
        self.db.commit()
        return due, still

    def loops_told(self, due, now):
        for key, _d, _k in due:
            row = self.db.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
            if row:
                start, pre, _ = row[0].split("|")
                self.db.execute("UPDATE meta SET value=? WHERE key=?", ("%s|%s|1" % (start, pre), key))
            self.db.execute("INSERT OR REPLACE INTO meta VALUES (?, ?)", ("loopmail:" + key[5:], repr(now)))
        self.db.commit()

    def loops_recurring(self, due, days):
        """Split the loops due: (to mail, {key: wrong days} of those mailed as recurring). A loop wrong on RECUR_MIN of the
        last days is mailed once as recurring, then not while it recurs; one that no longer recurs is mailed as usual."""
        from . import hvac
        send, recur = [], {}
        for key, d, kind in due:
            wrong = days.get(d["value"], [])
            told = self.db.execute("SELECT 1 FROM meta WHERE key=?", ("looprec:" + key[5:],)).fetchone()
            if kind == "away" and len(wrong) >= hvac.RECUR_MIN:
                if told:
                    continue
                recur[key] = wrong
            elif told:
                self.db.execute("DELETE FROM meta WHERE key=?", ("looprec:" + key[5:],))
            send.append((key, d, kind))
        self.db.commit()
        return send, recur

    def recurring_told(self, keys):
        self.db.executemany("INSERT OR REPLACE INTO meta VALUES (?, '1')", [("looprec:" + k[5:],) for k in keys])
        self.db.commit()

    def _mailed_ids(self):
        return {i for (i,) in self.db.execute("SELECT event_id FROM mailed")}

    def battery_spells(self, unit, since):
        """[(start, end)] of the spells on battery of a unit that started since `since`."""
        return self.db.execute("SELECT start, end FROM events WHERE channel=? AND kind='anomaly' AND start>=? ORDER BY start",
                               ("INF_%s_BATTERY_WORK_ST" % unit, since)).fetchall()

    def previous_spell_end(self, unit, start):
        row = self.db.execute("SELECT MAX(end) FROM events WHERE channel=? AND kind='anomaly' AND end IS NOT NULL AND end<=?",
                              ("INF_%s_BATTERY_WORK_ST" % unit, start)).fetchone()
        return row[0] if row and row[0] else None

    def battery_low_due(self, now, charges):
        """Units on battery whose charge is at ups.LOW_CHARGE or below, not yet mailed today: [(unit, start, charge)].
        charges: {unit: charge %} (0 or none: unknown, a unit that does not answer reads 0)."""
        from . import people, ups
        out = []
        for _i, u, start in ups.on_battery(self._open_battery(), now, 0):
            try:
                c = float(charges.get(u))
            except (TypeError, ValueError):
                continue
            if 0 < c <= ups.LOW_CHARGE:
                row = self.db.execute("SELECT value FROM meta WHERE key=?", ("lowmail:" + u,)).fetchone()
                if not row or row[0] != people.period_of(now, "day"):
                    out.append((u, start, c))
        return out

    def battery_low_told(self, units, now):
        from . import people
        self.db.executemany("INSERT OR REPLACE INTO meta VALUES (?, ?)", [("lowmail:" + u, people.period_of(now, "day")) for u in units])
        self.db.commit()

    def _open_battery(self):
        return self.db.execute("SELECT id, channel, start FROM events WHERE end IS NULL AND kind='anomaly'"
                               " AND channel LIKE 'INF_%UPS%_BATTERY_WORK_ST'").fetchall()

    def ups_on_battery(self, now):
        """UPS units running on battery for long enough, not yet announced: [(event id, name, start)].
        Once one unit is due, the others already on battery for a minute come in the same mail (an outage puts
        them on battery within a few seconds of each other)."""
        from . import ups
        rows = self._unmailed("INF_%UPS%_BATTERY_WORK_ST")
        return ups.on_battery(rows, now, 60) if ups.on_battery(rows, now) else []

    def o2_due(self, now):
        """O2 alarm channels on for O2_AFTER seconds and not mailed: [(event id, channel, start)]. An alarm already on when
        SuAI starts counts too. A negative value is an error code of the reading, not an alarm."""
        rows = self.db.execute(
            "SELECT id, channel, start, last_value FROM events WHERE end IS NULL AND kind='anomaly' AND category='O2 Sensor'"
            " AND id NOT IN (SELECT event_id FROM mailed)").fetchall()
        recent = {c for c, in self.db.execute("SELECT e.channel FROM events e JOIN mailed m ON m.event_id = e.id"
                                              " WHERE e.category='O2 Sensor' AND e.kind='anomaly' AND m.t > ?", (now - O2_AGAIN,))}
        return [(i, ch, start) for i, ch, start, v in rows
                if now - start >= O2_AFTER and ch not in recent and not str(v).strip().startswith("-")]

    def hvac_due(self, now):
        """HVAC rule breaks that have lasted long enough and are not announced yet: [(event id, channel, start)].
        A channel announced in the last REMAIL_AFTER seconds is not announced again (a value hovering at its limit
        opens and closes events). Once one break is due, the other open HVAC breaks come in the same mail.
        A break that began with or after a loss of the same place not mailed yet (a UPS, a rack that stopped) waits for
        the mail of that loss and goes in it; when the loss ends before its mail, the break is mailed as usual."""
        pending = self.losses_pending(now)
        rows = [r[:5] for r in self._hvac_open()                    # a loss of the same place about to be mailed: told with it
                if not any(r[5] & places and r[4] >= first - LOST_TOGETHER for first, places in pending)]
        recent = set(self.db.execute(
            "SELECT e.channel, e.label FROM events e JOIN mailed m ON m.event_id = e.id WHERE m.t > ?", (now - REMAIL_AFTER,)))
        rows = [r for r in rows if (r[1], r[2]) not in recent]
        if not any(now - start >= hvac_after(cat, c) for _, c, _, cat, start in rows):
            return []
        return [(i, (c, lab), start) for i, c, lab, _, start in rows]

    def mark_mailed(self, ids, t):
        self.db.executemany("INSERT OR IGNORE INTO mailed VALUES (?, ?)", [(i, t) for i in ids])
        self.db.commit()

    def events(self):
        cols = ("id", "channel", "category", "label", "kind", "start", "end", "preexisting", "first_value", "last_value", "detail")
        return [dict(zip(cols, row)) for row in self.db.execute("SELECT %s FROM events ORDER BY start, id" % ", ".join(cols))]


def newly_triggered(db, actions, values):
    """Safety actions whose state has just become TRIGGERED (2). The last state seen is kept in the database,
    so a restart of the watch neither repeats a message nor hides a trigger that happened meanwhile."""
    out = []
    for a in actions:
        v = values.get(a["channel"])
        try:
            state = int(float(v))
        except (TypeError, ValueError):
            continue                                              # no reading: keep what was known
        key = "safe:" + a["channel"]
        row = db.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        if row is None or row[0] != str(state):
            db.execute("INSERT OR REPLACE INTO meta VALUES (?, ?)", (key, str(state)))
            if state == 2 and row is not None:
                out.append(a)
    db.commit()
    return out


def trigger_mail(a, t, readings):
    """Subject and text of the message for one triggered safety action. readings: channel -> value now."""
    lines = ["%s, %s: TRIGGERED at %s UTC." % (a["group"], a["label"], _when(t)),
             "The vacuum server has closed %s." % a["closes"], "", "Readings of its inputs now:"]
    for low, ch, high in a["conds"]:
        lines.append("  %-32s %s   (condition: between %g and %g)" % (ch, readings.get(ch, "?"), low, high))
    if a["golden"]:
        lines.append("  gauges in working state: %s" % {"1": "yes", "0": "NO"}.get(str(readings.get(a["golden"])), "?"))
    return "[SuAI] SAFETY ACTION TRIGGERED: %s" % a["label"], "\n".join(lines) + "\n"


def switch_mail(since, values):
    """Mail sent when the Technical Building 1 changeover switch connects the buildings to nothing."""
    from . import mains
    lines = ["Since %s UTC the grid is present at the Technical Building 1 main board, but no power leaves it:" % time.strftime(
                 "%d %b %Y %H:%M:%S", time.gmtime(since)),
             "every outgoing line is at zero. The changeover switch has connected the buildings neither to the grid nor to",
             "the generator. Equipment on UPS runs on batteries only; everything else (pumps, heating, cooling, compressors,",
             "lighting) is without power. On 11 November 2026 this lasted until the batteries were empty, 2 h 10 min later.", ""]
    for c in mains.switch_channels():
        lines.append("  %-34s %s" % (c, values.get(c)))
    return "[SuAI] POWER: Technical Building changeover switch did not transfer", "\n".join(lines) + "\n"


def analysers_mail(db, mail, values, now):
    """One mail when a gas analyser is found not measuring (suai.status.not_measuring), one when it measures again;
    what was told is kept in the database, so a restart does not mail again."""
    from . import mailer, status
    told = {k.split(":", 1)[1] for k, in db.execute("SELECT key FROM meta WHERE key LIKE 'analyser told:%'")}
    for unit in sorted(set(status.NEGATIVE) ^ told):
        back = unit in told
        if sum(n for _, n, _ in status._SEEN.get(unit, [])) < status.RGA_ENOUGH:
            continue                              # just restarted: not judged yet
        mailer.send(mailer.load(mail), *status.analyser_mail(unit, values, now, back))
        if back:
            db.execute("DELETE FROM meta WHERE key=?", ("analyser told:" + unit,))
        else:
            db.execute("INSERT OR REPLACE INTO meta VALUES (?, ?)", ("analyser told:" + unit, repr(now)))
        db.commit()


def supply_mail(since, places, values):
    """Mail sent when buildings stay without normal supply while their batteries carry them: no generator took over."""
    from . import mains
    lines = ["Since %s UTC these buildings have no normal supply (IPS) while their battery-backed supply is present:" % time.strftime(
                 "%d %b %Y %H:%M:%S", time.gmtime(since)),
             "", "  " + ", ".join(p for _, p in places), "",
             "The grid is absent and no generator has taken over (the generators normally do within a minute).",
             "Equipment on UPS runs on batteries only. On 28 February 2026 the central generator was in manual mode:",
             "the computing room stopped 32 min later. Check the generators.", ""]
    for b, _ in places:
        for k in ("IPS", "UPS"):
            for p in mains.PHASES:
                c = "ENV_%s_%s_VOLT_%s_max" % (b, k, p)
                lines.append("  %-30s %s" % (c, values.get(c)))
    return "[SuAI] POWER: %s on batteries, no generator" % ", ".join(b for b, _ in places), "\n".join(lines) + "\n"


COMM_SUFFIXES = ("RackStatus", "COMST", "COMERR_ST")
COMM_SUBJECT = {"VACUUM": "Vacuum", "CLEAN ROOMS": "Clean rooms", "O2 SENSORS": "O2 sensors",
                "NITROGEN TANKS": "Nitrogen tanks", "AIR CONDITIONING (HVAC)": "HVAC", "POWER SUPPLIES (UPS)": "Power measurements"}
POWER_CATEGORIES = ("Mains", "Board", "Grid", "Switch")


APPLICATIONS = (("Lab1500N", "VAC_LAB1500N_"), ("CRYO1500W", "VAC_CRYO1500W_"), ("TUBE1500W", "VAC_TUBE1500W_"))


def application(channel):
    """Vacuum application of a channel: one of the 1500 m test installations, or Virgo."""
    return next((a for a, prefix in APPLICATIONS if channel.startswith(prefix)), "Virgo")


_RACKS = None


def rack_descriptions(path="config/racks.csv"):
    """{rack: description} of the racks of the vacuum servers (DEVICE lines of their configuration)."""
    global _RACKS
    if _RACKS is None:
        p = pathlib.Path(path)
        _RACKS = dict(l.split(";", 1) for l in p.read_text().splitlines()
                      if l.strip() and not l.startswith(("#", "rack;"))) if p.exists() else {}
    return _RACKS


def rack_of(channel):
    """Rack of a communication channel, as in its name: VAC_<rack>_..., the 1500 m laboratory racks being LAB1500N_<n>."""
    if not is_comm(channel):
        return None
    m = re.match(r"VAC_(LAB1500N_\d+|[A-Za-z0-9]+)_", channel)
    return m.group(1) if m else None


def instrument_of(channel):
    """Instrument of a communication status channel, e.g. VAC_LAB1500N_2_P21COMST -> P21, VAC_TUBE1500W_M2_SICEM_COMERR_ST
    -> M2_SICEM (communication error flag)."""
    rest = channel[len("VAC_%s_" % rack_of(channel)):]
    return re.sub(r"_?(COMST|COMERR_ST)$", "", rest)


def is_comm(channel):
    return channel.endswith(COMM_SUFFIXES)


def comm_task(channel, category, kind):
    """Task of a unit that does not communicate (an open event), or None if the event is not a communication loss.
    A communication status (rack, instrument) counts when it says "no communication" or when it is itself missing;
    for the tasks without such a status (tanks, HVAC plant, electrical measurements) the loss of the data counts."""
    if channel.startswith("INF_") and "UPS" in channel or "PCOUNTERMOB" in channel:
        return None                       # UPS units: own mail; mobile counter racks are off while not in use
    from . import instability
    if channel.startswith(instability.not_installed()):
        return None                       # stations not installed yet
    if not channel.endswith("_RackStatus") and not_virgo()(channel):
        return None                       # equipment that is not Virgo: only the communication of its rack is told
    m = re.match(r"VAC_PCOUNTER(\w+?)_PC(\d+)_", channel)
    if m and (m.group(1), m.group(2)) not in installed_counters():
        return None                       # a counter position without a counter never answers
    if not is_comm(channel) and kind != "nodata":
        return None
    if channel.startswith(("VAC_PCOUNTER", "VAC_DELTAP")) or category == "Clean-room delta P":
        return "CLEAN ROOMS"
    if "_O2_" in channel or category == "O2 Sensor":
        return "O2 SENSORS"
    if category == "Tank":
        return "NITROGEN TANKS"
    if category in HVAC_CATEGORIES or category == "HVAC loop":
        return "AIR CONDITIONING (HVAC)"
    if category in POWER_CATEGORIES:
        return "POWER SUPPLIES (UPS)"
    if channel.startswith("VAC_") and is_comm(channel):
        return "VACUUM"
    return None


_COUNTERS = None


def installed_counters(path="config/particle_counters.csv"):
    """{(station, counter number)} of the fixed particle counters that are installed."""
    global _COUNTERS
    if _COUNTERS is None:
        p = pathlib.Path(path)
        _COUNTERS = {tuple(l.split(";")[:2]) for l in p.read_text().splitlines()
                     if l.strip() and not l.startswith(("#", "station;"))} if p.exists() else set()
    return _COUNTERS


def comm_mail(task, due, every, rules, values, blind=None):
    """Mail of a task when some of its units stop communicating. due and every: rows of Tracker.comm_silent."""
    from . import status
    day = lambda t: time.strftime("%d %b %Y %H:%M", time.gmtime(t))
    noun = {"Rack": "rack", "Instrument com": "instrument"}

    from . import instability

    def what(e):
        """A channel that is not on a rack: what it measures and the process that publishes it."""
        label = e[3].split(" without")[0].strip() or e[1]
        unit = instability.unit_of(e[1])
        return "%s, process %s" % (label, unit) if unit and unit not in label else label

    def name(e):
        ch = e[1]
        rk = rack_of(ch)
        if not rk:
            return what(e)
        return "rack %s" % rk if ch.endswith("RackStatus") else "%s %s" % (rk, instrument_of(ch))

    def state(e, told):
        _, ch, cat, label, kind, first, pre, _t, _ = e
        v = values.get(ch)
        since = ("already %s when SuAI started watching it, %s UTC" if pre else "%s since %s UTC") % (
            "silent" if kind == "anomaly" else "without data", day(first))
        if told:
            since += "; announced %s" % time.strftime("%d %b", time.gmtime(told))
        what = status.VALUES.get("Rack", {}).get(str(v), "no communication") if kind == "anomaly" else "no data"
        return "%s (%s = %s: %s)" % (since, ch, v, what)

    def lost(ch, indent):
        if not is_comm(ch):
            return []
        prefix = ch[:-len(next(x for x in COMM_SUFFIXES if ch.endswith(x)))]
        gone = sorted({r["channel"] for r in rules if r["channel"].startswith(prefix) and r["channel"] != ch
                       and str(values.get(r["channel"])) in ("None", "NOTEXIST")})
        return ["%s  without data now: %s" % (indent, ", ".join(gone))] if gone else []

    ids = {e[0] for e in due}
    rest = [e for e in every if e[0] not in ids]
    only_data = all(e[4] == "nodata" and not rack_of(e[1]) for e in due)     # channels without data, no unit silent
    lines = (["%s: no data from these channels for more than %d minutes; the process that publishes them may have stopped:" % (
                 task, NODATA_AFTER // 60), ""] if only_data else
             ["%s: these units do not communicate (no answer for more than %d minutes, or no data for more than %d):" % (
                 task, COMM_SILENT_AFTER // 60, NODATA_AFTER // 60), ""])

    def grouped(rows, told):
        """Units by application (vacuum), then by rack (one thread of the vacuum server), then by instrument."""
        out, apps, desc = [], ["Virgo"] + [a for a, _ in APPLICATIONS], rack_descriptions()
        racked = [e for e in rows if rack_of(e[1])]
        for app in sorted({application(e[1]) for e in racked}, key=apps.index):
            ind = "    " if task == "VACUUM" else "  "
            if task == "VACUUM":
                out.append("  %s" % app)
            for rk in sorted({rack_of(e[1]) for e in racked if application(e[1]) == app}):
                mine = [e for e in racked if rack_of(e[1]) == rk]
                head = [e for e in mine if e[1].endswith("RackStatus")]
                title = "rack %s%s" % (rk, " (%s)" % desc[rk] if rk in desc else "")
                if head:
                    out += ["%s%s: %s" % (ind, title, state(head[0], head[0][7] if told else None))] + lost(head[0][1], ind)
                else:
                    out.append(ind + title)
                for e in mine:
                    if e not in head:
                        out += ["%s  %s: %s" % (ind, instrument_of(e[1]), state(e, e[7] if told else None))] + lost(e[1], ind + "  ")
        for e in rows:
            if not rack_of(e[1]):
                out.append("  %s: %s" % (what(e), state(e, e[7] if told else None)))
        return out

    lines = (blind_note(blind) if blind else []) + lines + grouped(due, False)
    old_t = max(e[5] for e in due) - OLD_SILENCE             # older than a week before the newest loss
    recent, old = [e for e in rest if e[5] >= old_t], [e for e in rest if e[5] < old_t]
    if rest:
        lines += ["", "Also not communicating:"] + grouped(recent, True)
    if old:                                  # silent for long: one line, not the same block in every mail
        olds = [name(e) for e in sorted(old, key=lambda e: e[5])]
        lines.append("  and %d silent since before %s: %s (weekly report)" % (
            len(olds), time.strftime("%d %b", time.gmtime(old_t)), ", ".join(olds[:6]) + (" and %d more" % (len(olds) - 6) if len(olds) > 6 else "")))
    if only_data:
        lines += ["", "While these channels have no data, what they measure is unknown and the alerts on them cannot fire.", "",
                  "Check that the process publishing them runs."]
    else:
        lines += ["", "While a unit does not communicate, what it measures is unknown: its values are not updated and its alarms",
                  "cannot fire.", "", "Check the power and the network connection of the unit."]
    from .people import Subject
    names = [name(e) for e in due]
    shown = short_names([(name(e), e) for e in due], what)
    family = "%s: %s" % (COMM_SUBJECT[task], "no data" if only_data else "not communicating")
    subject = "[SuAI] %s: %s%s" % (family, ", ".join(shown[:6]) + (
        " and %d more" % (len(shown) - 6) if len(shown) > 6 else ""), " (%d in all)" % len(every) if rest else "")
    return Subject(subject, family, names), "\n".join(lines) + "\n"


def short_names(named, what):
    """Names for a subject: channels off the racks that one process publishes are given once under their common label,
    "NAB board (North arm) line CDZ, LABV, QT1 (process ELE_NAB)" in place of each with its board and process.
    named: [(name, event row)]."""
    from . import instability
    out, groups = [], {}
    for nm, e in named:
        unit = None if rack_of(e[1]) else instability.unit_of(e[1])
        if unit:
            if unit not in groups:
                groups[unit] = []
                out.append(unit)
            groups[unit].append((e[3].split(" without")[0].strip() or e[1], nm))
        else:
            out.append((nm,))
    res = []
    for x in out:
        if isinstance(x, tuple):
            res.append(x[0])
            continue
        labels = list(dict.fromkeys(l for l, _ in groups[x]))
        if len(labels) == 1:
            res.append(groups[x][0][1])                               # one channel: its name as in the text
            continue
        head = os.path.commonprefix(labels)
        head = head[:head.rfind(" ") + 1] if " " in head else ""
        res.append("%s%s (process %s)" % (head, ", ".join(l[len(head):] for l in labels), x))
    return res


def blind_section(db, t0, t1):
    """Report lines: the spells in [t0, t1) when SuAI read nothing (its network, the channel servlet, its restarts).
    Only the first of a day is mailed; here are all of them."""
    rows = db.execute("SELECT start, end FROM blind WHERE end>? AND start<? ORDER BY start", (t0, t1)).fetchall()
    if not rows:
        return ""
    total = sum(b - a for a, b in rows)
    out = ["SUAI WITHOUT READINGS: %d time%s, %.0f min in all. Meanwhile it saw nothing and could not mail (its alerts of that"
           % (len(rows), "s" * (len(rows) > 1), total / 60), "time went out late); causes: its network, the channel servlet, its restarts."]
    out += ["  %s - %s UTC  (%.0f min)" % (time.strftime("%d %b %H:%M", time.gmtime(a)), time.strftime("%H:%M", time.gmtime(b)), (b - a) / 60)
            for a, b in rows]
    return "\n".join(out) + "\n"


def blind_note(blind):
    """Lines for a mail on losses found when SuAI came back from a blind spell (Tracker.blind_at)."""
    a, b = blind
    return ["Found missing when SuAI came back at %s UTC after %.0f min without readings: they stopped at some time between"
            % (time.strftime("%H:%M:%S", time.gmtime(b)), (b - a) / 60),
            "%s and %s UTC, not at the time given below." % (time.strftime("%H:%M", time.gmtime(a)), time.strftime("%H:%M", time.gmtime(b))), ""]


def together_mail(s0, parts, more, blind=None, wrong=()):
    """One mail for units of several tasks lost in the same minute. parts: [(subject, body)] of the mails each task
    would have sent; more: [(channel, label, task, start)] lost in that minute, before their NODATA_AFTER.
    blind: (start, end) when they were found at SuAI's return from a blind spell (Tracker.blind_at).
    wrong: lines of the air-conditioning readings out of their limits at the same place since the loss (hvac_lines)."""
    from . import instability
    hm = lambda t: time.strftime("%H:%M:%S", time.gmtime(t))
    names = []
    for subject, _ in parts:
        if getattr(subject, "items", None):
            names += list(subject.items)
            continue
        tail = subject.split(": ", 1)[1]
        tail = tail.split(": ", 1)[1] if tail.startswith(("not communicating", "no data")) else tail
        names.append(re.sub(r" \(\d+ in all\)$|; already silent: .*$", "", tail))
    names += [lab.split(" without")[0] for _, lab, _, _ in more]
    if blind:
        lines = blind_note(blind)[:2] + ["SuAI was blind meanwhile: whether they stopped together is unknown. Each task follows;",
                                         "nothing of this loss will be mailed again.", ""]
    else:
        lines = ["These stopped within one minute of %s UTC (%s): one cause is likely, the network or the power" % (
                     hm(s0), time.strftime("%d %b %Y", time.gmtime(s0))),
                 "of the place they share. Each task follows; nothing of this loss will be mailed again.", ""]
    for subject, body in parts:
        lines += ["=" * 8 + " " + subject.replace("[SuAI] ", "", 1), body.rstrip(), ""]
    if more:
        lines += ["=" * 8 + " Also without data since the same minute (counted as lost after %d min; announced now):" % (NODATA_AFTER // 60)]
        for ch, lab, task, start in sorted(more, key=lambda x: (x[2], x[0])):
            unit = instability.unit_of(ch)
            lines.append("  %s: %s (%s%s) since %s UTC" % (COMM_SUBJECT.get(task, task), lab.split(" without")[0], ch,
                                                          ", process %s" % unit if unit and unit != ch else "", hm(start)))
    if wrong:
        lines += ["", "=" * 8 + " Air conditioning readings out of their limits at the same place since the loss (told here, no mail of their own;"
                  " a reading may be wrong while its controller is without power):"] + list(wrong)
    from .people import Subject
    shown = ", ".join(names[:5]) + (" and %d more" % (len(names) - 5) if len(names) > 5 else "")
    head = ("[SuAI] Found missing after SuAI's %.0f min without readings: %s" % ((blind[1] - blind[0]) / 60, shown) if blind
            else "[SuAI] Lost at once at %s UTC: %s" % (time.strftime("%H:%M", time.gmtime(s0)), shown))
    return Subject(head, "Lost at once", names), \
        "\n".join(lines) + "\n"


def loops_mail(due, still, now, recur=None):
    """Mail of the HVAC regulation loops that have just gone wrong (Tracker.loop_check). recur: {key: days wrong} of
    the loops that recur (Tracker.loops_recurring), mailed once as such."""
    from . import hvac
    recur = recur or {}
    day = lambda t: time.strftime("%d %b %H:%M", time.gmtime(t))
    keys = {k for k, _, _ in due}
    lines = ["HVAC regulation loops that have gone wrong (checked every %d min over the last %d h):" % (
        hvac.LOOP_EVERY // 60, hvac.LOOP_WINDOW // 3600), ""]
    for key, d, kind in due:
        lines.append("  " + hvac.loop_text(d, kind))
        if d.get("since") and d["since"] > now - hvac.LOOP_WINDOW + 600:
            lines.append("    its data came back at %s UTC, after a time without data" % time.strftime("%H:%M", time.gmtime(d["since"])))
        if key in recur:
            lines.append("    RECURS: also wrong on %d of the last %d days (%s); not mailed again while it recurs, it stays in"
                         % (len(recur[key]), hvac.RECUR_DAYS, ", ".join(time.strftime("%d %b", time.gmtime(x)) for x in recur[key])))
            lines.append("    the weekly report: its tolerance (Email rules page) or the plant may need a look")
    rest = [x for x in still if x[0] not in keys]
    if rest:
        lines += ["", "Still wrong (announced before, or already so when SuAI started watching the loops):"]
        lines += ["  %s  [since %s UTC]" % (hvac.loop_text(d, kind), day(start)) for _, d, kind, start, _ in rest]
    lines += ["", "A loop away from its setpoint with its regulator at its limit (or air too humid with the humidifier off) cannot",
              "bring the value back by itself: check the plant",
              "(valve, coil, fan, humidifier) or the setpoint. A loop is not mailed again within %d h; the tolerances are on the" % (
                  hvac.LOOP_REMAIL // 3600), "Email rules page and can be changed there."]
    names = ["%s %s" % (d["place"], d["label"]) for _, d, _ in due]
    from .people import Subject
    subject = "[SuAI] HVAC loops: %s" % ("; ".join(names[:3]) + (" and %d more" % (len(names) - 3) if len(names) > 3 else ""))
    return Subject(subject, "HVAC loops", names), "\n".join(lines) + "\n"


def ups_silent_mail(units, total, desc, values, others=(), blind=None):
    """Mail sent when UPS units stop communicating with the UPS server. units: [(event id, name, start)] newly silent;
    others: [(event id, name, start, preexisting, announced at)] of the units already silent, listed too so that the
    mail gives every unit not communicating now."""
    from . import ups
    day = lambda t: time.strftime("%d %b %Y %H:%M", time.gmtime(t))
    names = [u for _, u, _ in units]
    rest = [o for o in others if o[1] not in names]
    silent = len(units) + len(rest)

    def unit(u, since):
        d = desc.get(u, {})
        what = ", ".join(x for x in (d.get("label"), d.get("place")) if x)
        out = ["  %-14s %-12s %s (INF_%s_COM_ST = %s)" % (u, "(%s)" % what if what else "", since, u, values.get("INF_%s_COM_ST" % u))]
        if d.get("serves"):
            out.append("  %-14s feeds: %s" % ("", d["serves"]))
        if d.get("interlock"):
            out.append("  %-14s automatic switch-off at 20 %% charge, now unable to act: %s" % ("", d["interlock"]))
        return out

    many = silent >= max(3, total // 2)
    lines = (blind_note(blind) if blind else []) + ["NEWLY NOT COMMUNICATING: these UPS units have not communicated with the UPS server (UpsServer3) for more than %d minutes:" % (
                 ups.SILENT_AFTER // 60), ""]
    pre = {o[0] for o in others if o[3]}
    for i, u, start in units:
        lines += unit(u, ("already silent when SuAI started watching it, %s UTC" if i in pre else "silent since %s UTC") % day(start))
    if rest:
        lines += ["", "ALREADY NOT COMMUNICATING (announced before, still silent):"]
        for _, u, start, pre, told in rest:
            since = ("already silent when SuAI started watching it, %s UTC" if pre else "silent since %s UTC") % day(start)
            lines += unit(u, since + ("; announced %s" % time.strftime("%d %b", time.gmtime(told)) if told else ""))
    lines += ["", "While a unit is silent its charge and state are unknown: if it goes on battery nobody knows how long is left,",
              "its alarms cannot fire and the switch-off the UPS server does at 20 % charge cannot act.",
              "On 11 November 2026 the three Central Building units and N330_UPS stopped communicating when their",
              "batteries ran out, and stayed silent for weeks without anyone noticing."]
    if many:
        lines += ["", "%d of the %d units are silent at once: the UPS server itself or its network is probably down." % (silent, total)]
    else:
        lines += ["", "Check the communication card and the network connection of the unit, and restart it."]
    from .people import Subject
    subject = ("[SuAI] UPS server: %d of %d UPS not communicating" % (silent, total) if many
               else Subject("[SuAI] UPS not communicating: %s" % ", ".join(names), "UPS not communicating", names))
    return subject, "\n".join(lines) + "\n"


def watched_channels(rules, gdefs=None):
    """The channels the status watch reads at every pass."""
    from . import golden, mains
    gdefs = golden.load() if gdefs is None else gdefs
    from . import status
    standby = {f(r["channel"]) for r in rules if r.get("category") == "TurboSpeed" for f in (status.standby_channel, status.set_speed_channel)} - {None}
    standby |= {c for r in rules for c in status.main_peaks(r["channel"])}          # whether an analyser measures
    return sorted(({r["channel"] for r in rules} | standby | {c for conds in gdefs.values() for c, _ in conds}
                   | set(mains.switch_channels()) | set(mains.channels())) - {mains.SWITCH})  # the switch state is computed here


def servlet_channels(rules_path, actions_path):
    """Every channel the status watch may need, for the buffer to read them with its own (the only servlet client):
    the statuses, the golden-state members, the mains, the safety actions and the UPS figures put in mails."""
    from . import safeactions, ups
    rules = load_rules(rules_path)
    out = set(watched_channels(rules))
    if pathlib.Path(actions_path).exists():
        out |= set(safeactions.channels(safeactions.load(actions_path)))
    out |= set(ups_battery_extra([(None, u, None) for u in ups.describe()]))
    return sorted(out)


def not_recharged(tracker, store, units):
    """{unit: (charge when its spell started, end of its previous spell)} for the units that started below
    ups.NOT_RECHARGED within a day of their previous spell."""
    from . import ups
    out = {}
    for _, u, start in units:
        prev = tracker.previous_spell_end(u, start)
        if prev is None or start - prev > 86400:
            continue
        m = store.read_minutes(["INF_%s_UBCL" % u], start - 180, start + 60)
        v = [x for x in (m["max"][:, 0] if len(m["t"]) else []) if x == x and x > 0]
        if v and max(v) < ups.NOT_RECHARGED:
            out[u] = (max(v), prev)
    return out


class RunningMedian:
    """Median of the numeric readings of a channel over the last `span` seconds; a reading that is not a number (no
    data) is passed as it is, so that a loss of data stays one."""

    def __init__(self, span):
        self.span, self.seen = span, {}

    def value(self, channel, t, v):
        try:
            x = float(v)
        except (TypeError, ValueError):
            return v
        q = [p for p in self.seen.get(channel, []) if p[0] > t - self.span] + [(t, x)]
        self.seen[channel] = q
        return "%g" % sorted(p[1] for p in q)[len(q) // 2]


def ups_battery_extra(units):
    return ["INF_%s%s" % (u, k) for _, u, _ in units for k in ("_UBCL", "_RBT", "_INPUT_MAIN_ST")]


def hvac_lines(due, rules, values):
    """(lines, short names) of HVAC plant breaks. due: [(event id, (channel, label), start)]."""
    by = {(r["channel"], r["label"]): r for r in rules}
    lines, short = [], []
    for _, key, start in sorted(due, key=lambda x: x[2]):
        r, c = by.get(key, {}), key[0]
        v = values.get(c)
        try:
            vtxt = "%.1f" % float(v)
        except (TypeError, ValueError):
            vtxt = str(v)
        lim = "%s %s" % ("below" if r.get("rule") in ("lt_min", "below") else "above", r.get("limit", ""))
        lines.append("  %-44s now %-7s %s (limit), since %s UTC   [%s]" % (
            r.get("label", c), vtxt, lim, time.strftime("%d %b %H:%M", time.gmtime(start)), c))
        short.append("%s %s" % (r.get("label", c), vtxt))
    return lines, short


def hvac_mail(due, rules, values):
    """Mail for HVAC plant breaks. due: [(event id, (channel, label), start)]."""
    lines, short = hvac_lines(due, rules, values)
    from .people import Subject
    subject = Subject("[SuAI] HVAC: " + (short[0] if len(short) == 1 else "%d problems: %s" % (
        len(short), "; ".join(short[:3]) + (" ..." if len(short) > 3 else ""))), "HVAC", [k[1] for _, k, _ in due])
    text = ("Air conditioning plant: these readings have been outside their limits for longer than the delay of their kind "
            "(boilers %s, chilled water %s, compressed air %s, air handling %s, rooms %s):\n\n%s\n\n"
            "Limits are those of config/status_rules.csv (categories %s).\n" % (
                *[delay_text(HVAC_AFTER[k]) for k in ("Boiler", "Chilled water", "Air compressor", "Air handling", "Room")], "\n".join(lines), ", ".join(HVAC_CATEGORIES)))
    return subject, text


def ups_battery_mail(units, total, desc, values, before=None):
    """Mail sent when UPS units stay on battery: their supply is lost and no generator took over.
    units: [(event id, name, start)]; values must hold the charge, remaining time and input mains of each unit.
    before: {unit: (charge when the spell started, end of its previous spell)} for the units that had not recharged."""
    before = before or {}
    from . import ups
    names = [u for _, u, _ in units]
    lines = ["These UPS units have been running on battery for more than %s:" % delay_text(ups.ON_BATTERY_AFTER), ""]
    for _, u, start in units:
        d = desc.get(u, {})
        what = ", ".join(x for x in (d.get("label"), d.get("place")) if x)
        mains = {"0": "input mains absent", "1": "input mains present"}.get(str(values.get("INF_%s_INPUT_MAIN_ST" % u)), "input mains ?")
        lines.append("  %-14s %-12s on battery since %s UTC: charge %s %%, remaining %s min announced, %s" % (
            u, "(%s)" % what if what else "", time.strftime("%d %b %Y %H:%M", time.gmtime(start)),
            values.get("INF_%s_UBCL" % u), values.get("INF_%s_RBT" % u), mains))
        if d.get("serves"):
            lines.append("  %-14s feeds: %s" % ("", d["serves"]))
        if d.get("interlock"):
            lines.append("  %-14s at 20 %% charge the UPS server switches off: %s" % ("", d["interlock"]))
        if u in before:
            lines.append("  %-14s started this spell at %.0f %%: not recharged since its previous spell, ended %s UTC" % (
                "", before[u][0], time.strftime("%H:%M", time.gmtime(before[u][1]))))
    lines += ["", "In a normal outage the generators take over within a minute and the units leave the battery.",
              "Units still on battery after %s have lost their supply and no generator feeds them:" % delay_text(ups.ON_BATTERY_AFTER),
              "a generator did not start or stopped (28 February 2026: central generator in manual mode, 1500 m North",
              "generator failed). The announced remaining time is optimistic: up to 45 % too long in 2026."]
    if len(units) >= max(3, total // 2):
        lines += ["", "%d of the %d units are on battery: the grid is lost on a large part of the site." % (len(units), total)]
    from .people import Subject
    shown = ", ".join(names[:6]) + (" and %d more" % (len(names) - 6) if len(names) > 6 else "")
    return Subject("[SuAI] UPS on battery: %s" % shown, "UPS on battery", names), "\n".join(lines) + "\n"


O2_AFTER = 10           # s an O2 alarm channel is on before the mail: two readings, so one bad reading is not an alarm
O2_AGAIN = 6 * 3600     # s: an alarm that goes off and on is not mailed again for the same building within this


def o2_mail(due, values):
    """due: [(event id, channel, start)] of the O2 alarm channels that are on."""
    from . import o2watch
    names = dict(o2watch.BUILDINGS)
    code = lambda ch: ch.split("_")[1]
    places = list(dict.fromkeys(names.get(code(ch), code(ch)) for _, ch, _ in due))
    lines = ["OXYGEN ALARM of the oxygen-deficiency safety system. Treat it as real until it is checked on site.", ""]
    sensors = o2watch.load_sensors()
    for _, ch, start in due:
        b = code(ch)
        lines.append("%s: alarm on since %s UTC (%s = %s; 0 is normal)" % (
            names.get(b, b), time.strftime("%d %b %H:%M:%S", time.gmtime(start)), ch, values.get(ch)))
        for c, what in o2watch.SYSTEM[1:]:
            lines.append("  %s: %s" % (what, values.get("VAC_%s_O2_%s" % (b, c), "not read")))
        got = []
        for s in sensors:
            try:
                if s["station"] == b:
                    got.append((float(values[s["channel"]]), s["sensor"], s["channel"]))
            except (KeyError, TypeError, ValueError):
                pass
        if got:
            lines.append("  lowest readings (air is %.1f %%):" % o2watch.AIR)
            lines += ["    %.1f %%  %s (%s)" % x for x in sorted(got)[:5]]
        else:
            lines.append("  the readings of its sensors could not be read")
    lines += ["", "SuAI only reads: it does not act on the safety system."]
    return "[SuAI] O2 ALARM: %s" % ", ".join(places), "\n".join(lines) + "\n"


def battery_low_mail(due, desc, values, spells):
    """Mail when units on battery reach ups.LOW_CHARGE, before the 20 % switch-off. due: [(unit, start, charge)];
    spells: {unit: [(start, end)] of its spells on battery today}."""
    from . import ups
    from .people import Subject
    hm = lambda t: time.strftime("%H:%M", time.gmtime(t))
    lines = ["These UPS units on battery are at %.0f %% charge or below; at 20 %% the UPS server switches off what they feed:" % ups.LOW_CHARGE, ""]
    network = False
    for u, start, c in due:
        d = desc.get(u, {})
        what = ", ".join(x for x in (d.get("label"), d.get("place")) if x)
        lines.append("  %-14s %-12s %.0f %% charge, remaining %s min announced, on battery since %s UTC" % (
            u, "(%s)" % what if what else "", c, values.get("INF_%s_RBT" % u), hm(start)))
        if d.get("serves"):
            lines.append("  %-14s feeds: %s" % ("", d["serves"]))
            network = network or "network" in d["serves"].lower()
        if d.get("interlock"):
            lines.append("  %-14s at 20 %% the UPS server switches off: %s" % ("", d["interlock"]))
        today = spells.get(u, [])
        if len(today) > 1:
            lines.append("  %-14s on battery %d times today, from %s; the battery has no time to recharge between them" % (
                "", len(today), ", ".join(hm(s) for s, _ in today)))
    lines += ["", "The announced remaining time is optimistic (up to 45 % too long in 2026). Not mailed again today for these units."]
    if network:
        lines += ["When a unit feeding a network empties, that network goes down: the alerts sent through it (SuAI's own",
                  "among them) stop until it is back."]
    names = [u for u, _, _ in due]
    subject = "[SuAI] UPS battery low: %s" % ", ".join("%s %.0f %%" % (u, c) for u, _, c in due)
    return Subject(subject, "UPS battery low", names), "\n".join(lines) + "\n"


def run(args):
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    rules = load_rules(args.rules)
    from . import golden
    gdefs, glabels = golden.load(), golden.names()             # members are read with the statuses, in the same reading
    from . import mains
    names = watched_channels(rules, gdefs)
    switch_since, switch_mailed = None, False
    supply_since, supply_mailed = None, False
    from . import ups
    ups_desc, ups_retry = ups.describe(), 0.0
    hvac_retry = o2_retry = 0.0
    ups_total = sum(1 for r in rules if r["channel"].startswith("INF_") and "UPS" in r["channel"] and r["channel"].endswith("_COM_ST"))
    held = {r["channel"] for r in rules if r["category"] == "Board"}    # board meters read 0 for 1-4 s now and then
    from . import cycles
    from .store import Store
    smoother, learned_at = cycles.Smoother(), 0.0                     # chillers: judged over their learned cycle
    suggested_day = None                                              # thresholds suggested from the readings, daily
    from . import hvac
    loops_at = 0.0                                                    # HVAC regulation loops, every LOOP_EVERY
    counters_at = 0.0                                                 # particle counter instrument errors, every 10 min
    from . import tanks
    from . import dmsmail, forecast
    dms_watch, dms_retry = dmsmail.Watch(pathlib.Path(args.data) / "dmsmail.sqlite"), 0.0
    forecast_at = 0.0                                                 # limits of the DMS about to be reached, every hour
    tanks_at, tank_median = 0.0, RunningMedian(600)                   # tanks against their DMS low limit, every hour
    tank_levels = ["VAC_%s_LN2_LEVEL" % code for code, _ in tanks.TANKS]
    previous = {}
    root = pathlib.Path(args.data)
    root.mkdir(parents=True, exist_ok=True)
    tracker = Tracker(root / "status.sqlite")
    log.info("watching %d rules on %d channels every %.0f s, %d events open", len(rules), len(names), args.period, len(tracker.open))
    from . import safeactions
    actions = safeactions.load(args.actions) if pathlib.Path(args.actions).exists() else []
    first = True
    skip = 2  # like the app: do not trust the very first cycles after start
    from . import tuning
    from . import dms
    dms_mtime = lambda: dms.default_path().stat().st_mtime if dms.default_path().exists() else 0
    tuned, tuned_check = (tuning.version(root), dms_mtime()), 0.0
    dms.follow(args.data, log=log)                              # the limits, the shelving and the red flags of the DMS, every 5 min
    tuning.apply_settings(root)                                 # thresholds changed on the Email rules page
    last_ok = None                                              # time of the last reading from the buffer
    while True:
        t0 = time.time()
        if t0 - tuned_check >= 60:                              # a limit accepted or reverted on the knowledge page
            tuned_check = t0
            v = (tuning.version(root), dms_mtime())
            if v != tuned:
                tuned, rules = v, load_rules(args.rules)
                tuning.apply_settings(root)
                log.info("limits changed (knowledge page or DMS copy): rules reloaded")
        try:
            vals, _gps = jchv.latest(names)                    # the buffer's reading: one servlet session for SuAI
            if last_ok is not None and t0 - last_ok > BLIND_AFTER:
                tracker.note_blind(last_ok, t0)
                log.warning("no reading from %s to %s UTC: losses found now stopped in between",
                            time.strftime("%H:%M:%S", time.gmtime(last_ok)), time.strftime("%H:%M:%S", time.gmtime(t0)))
            last_ok = t0
            if skip:
                skip -= 1
            else:
                values = dict(zip(names, vals))
                values[mains.SWITCH] = str(mains.switch_state(values))
                if t0 - learned_at >= 6 * 3600:                 # the cycles learned again from the curve, 4 times a day
                    learned_at = t0
                    chans = sorted({r["channel"] for r in rules if r["category"] in cycles.CATEGORIES})
                    try:
                        smoother.cycles = cycles.learn_all(Store(args.data), chans, t0)
                        log.info("cycles learned: %s", ", ".join("%s every %.0f min, %.1f to %.1f" % (
                            c, x["period"] / 60, x["bottom"], x["top"]) for c, x in sorted(smoother.cycles.items())) or "none")
                    except Exception as exc:
                        log.warning("cycles not learned: %s", exc)
                for c in smoother.cycles:
                    values[c] = smoother.value(c, t0, values.get(c))
                for c in tank_levels:              # median of 10 min: one spike of a level sensor opens no event
                    values[c] = tank_median.value(c, t0, values.get(c))
                if args.mail and t0 - tanks_at >= tanks.DMS_EVERY:      # a tank below its DMS low limit
                    tanks_at = t0
                    try:
                        from . import mailer
                        tcon = tanks.open_db(args.data)
                        try:
                            for subject, body in tanks.dms_alerts(Store(args.data), tcon, rules, t0):
                                mailer.send(mailer.load(args.mail), subject, body)
                        finally:
                            tcon.close()
                    except Exception as exc:
                        log.warning("tanks not checked: %s", str(exc)[:200])
                if args.mail and t0 - forecast_at >= forecast.EVERY:    # on its way to a DMS limit
                    forecast_at = t0
                    try:
                        from . import mailer
                        tcon, fcon = tanks.open_db(args.data), forecast.open_db(args.data)
                        try:
                            for subject, body, key in forecast.alerts(Store(args.data), tcon, fcon, rules, t0):
                                mailer.send(mailer.load(args.mail), subject, body)
                                forecast.remember(fcon, [key], t0)
                        finally:
                            tcon.close()
                            fcon.close()
                    except Exception as exc:
                        log.warning("forecast not done: %s", str(exc)[:200])
                    try:                                        # a reading that starts to swing, inside its DMS limits
                        from . import mailer, swing
                        fcon = forecast.open_db(args.data)
                        try:
                            for subject, body, keys in swing.alerts(Store(args.data), fcon, t0):
                                mailer.send(mailer.load(args.mail), subject, body)
                                forecast.remember(fcon, keys, t0)
                        finally:
                            fcon.close()
                    except Exception as exc:
                        log.warning("unsteady readings not checked: %s", str(exc)[:200])
                    try:                                        # a gauge that repeats the same small dip or peak
                        from . import mailer, repeats
                        fcon = forecast.open_db(args.data)
                        try:
                            for subject, body, keys in repeats.alerts(Store(args.data), fcon, t0, str(pathlib.Path(args.rules).parent)):
                                mailer.send(mailer.load(args.mail), subject, body)
                                forecast.remember(fcon, keys, t0)
                        finally:
                            fcon.close()
                    except Exception as exc:
                        log.warning("repeated transients not checked: %s", str(exc)[:200])
                if args.mail and t0 - counters_at >= 600:      # instrument errors of the fixed particle counters
                    counters_at = t0
                    try:
                        from . import cleanwatch, mailer
                        con = cleanwatch.open_db(pathlib.Path(args.data) / "cleanroom.sqlite")
                        try:
                            for subject, body in cleanwatch.counter_alerts(
                                    Store(args.data), con, cleanwatch.load_counters(str(pathlib.Path(args.rules).with_name("particle_counters.csv"))), t0):
                                mailer.send(mailer.load(args.mail), subject, body)
                        finally:
                            con.close()
                    except Exception as exc:
                        log.warning("particle counters not checked: %s", str(exc)[:200])
                if t0 - loops_at >= hvac.LOOP_EVERY:  # HVAC regulation loops, over the last two hours
                    loops_at = t0
                    try:
                        loops = hvac.load(str(pathlib.Path(args.rules).parent / "hvac.csv"))
                        news, still = tracker.loop_check(hvac.measure(Store(args.data), loops, t0, hvac.LOOP_WINDOW / 86400), t0)
                        if news and args.mail:
                            from . import mailer
                            send, recur = tracker.loops_recurring(news, hvac.recurrence(Store(args.data), [d for _, d, _ in news], t0))
                            if send:
                                mailer.send(mailer.load(args.mail), *loops_mail(send, still, t0, recur))
                            tracker.loops_told(news, t0)
                            tracker.recurring_told([k for k, _, _ in send if k in recur])
                    except Exception as exc:
                        log.warning("regulation loops not checked: %s", str(exc)[:200])
                if int(t0 // 86400) != suggested_day and time.gmtime(t0).tm_hour >= 4:   # once a day, after the DMS refresh
                    suggested_day = int(t0 // 86400)
                    try:
                        from . import mailrules
                        made = mailrules.suggest(args.data, t0)
                        if made:
                            log.info("thresholds suggested from the readings: %d (Email rules page)", len(made))
                    except Exception as exc:
                        log.warning("no threshold suggestion: %s", exc)
                for c in held:                  # a board is without power only if two readings in a row say so
                    now_v, before = values.get(c), previous.get(c)
                    previous[c] = now_v
                    try:
                        if before is not None and float(before) > float(now_v):
                            values[c] = before
                    except (TypeError, ValueError):
                        pass
                try:                             # the limits set by people, each with the level they gave
                    from . import userlimits
                    send = None
                    if args.mail:
                        from . import mailer
                        send = lambda subject, body: mailer.send(mailer.load(args.mail), subject, body)
                    userlimits.watch(args.data, lambda ns: jchv.latest(ns)[0], t0, send)
                except Exception as exc:
                    log.warning("limits set by people not checked: %s", str(exc)[:200])
                if args.mail:                    # the alerts kept for a place go out together when it is quiet
                    try:
                        from . import mailer, pack
                        pack.watch(mailer.load(args.mail), t0)
                    except Exception as exc:
                        log.warning("alerts kept not sent: %s", str(exc)[:200])
                try:                             # a logbook entry written after the alerts of a place: mailed once
                    from . import logcross, mailer
                    logcross.watch(args.data, t0, (lambda subject, body: mailer.send(mailer.load(args.mail), subject, body)) if args.mail else None)
                except Exception as exc:
                    log.warning("logbook not looked at again: %s", str(exc)[:200])
                changes = tracker.update(t0, rules, values)
                if args.mail:                    # an analyser found not measuring (filament?), or measuring again: told once
                    try:
                        analysers_mail(tracker.db, args.mail, values, t0)
                    except Exception as exc:
                        log.warning("analyser mail failed: %s", str(exc)[:200])
                # grid gone and no generator: normal supply absent, batteries carrying; mail after SUPPLY_AFTER
                # (the generators take over in 40-60 s; 11 Nov 2026 and 28 Feb 2026 would have mailed)
                places = mains.unsupplied(values)
                if places:
                    supply_since = supply_since or t0
                    if args.mail and not supply_mailed and t0 - supply_since >= SUPPLY_AFTER:
                        try:
                            from . import mailer
                            mailer.send(mailer.load(args.mail), *supply_mail(supply_since, places, values))
                            supply_mailed = True
                        except Exception as exc:
                            log.warning("supply mail failed: %s", str(exc)[:200])
                else:
                    supply_since, supply_mailed = None, False
                # a UPS stops communicating: its charge is unknown and its 20 % switch-off cannot act; mail after 10 min,
                # once per episode (kept in the database, so a restart does not mail again)
                if args.mail and t0 >= ups_retry:
                    quiet, comm = tracker.ups_silent(t0), tracker.comm_silent(t0)
                    wrong = []
                    if quiet or comm:            # what stopped in the same minute comes with it, and the wrong readings of the place
                        near = min([s for _, _, s in quiet] + [e[5] for d, _ in comm.values() for e in d])
                        quiet, comm = tracker.ups_silent(t0, near), tracker.comm_silent(t0, near)
                        wrong = tracker.wrong_with(quiet, comm)
                    together = tracker.lost_together(quiet, comm, rules, wrong)
                    if together:                 # units of several tasks lost in the same minute: one mail for all
                        try:
                            from . import mailer
                            parts = ([ups_silent_mail(quiet, ups_total, ups_desc, values, tracker.ups_silent_all())] if quiet else []) + [
                                comm_mail(task, due, every, rules, values) for task, (due, every) in comm.items()]
                            mailer.send(mailer.load(args.mail), *together_mail(together[0], parts, together[1], tracker.blind_at(together[0]),
                                                                               hvac_lines(wrong, rules, values)[0]))
                            tracker.mark_mailed([i for i, _, _ in quiet] + [e[0] for due, _ in comm.values() for e in due] + [i for i, _, _ in wrong], t0)
                            tracker.announce([(ch, start) for ch, _, _, start in together[1]])
                        except Exception as exc:
                            ups_retry = t0 + 600
                            log.warning("lost-at-once mail failed: %s", str(exc)[:200])
                        quiet, comm = [], {}
                    if quiet:
                        try:
                            from . import mailer
                            mailer.send(mailer.load(args.mail), *ups_silent_mail(quiet, ups_total, ups_desc, values, tracker.ups_silent_all(),
                                                                                 tracker.blind_at(min(s for _, _, s in quiet))))
                            tracker.mark_mailed([i for i, _, _ in quiet], t0)
                        except Exception as exc:
                            ups_retry = t0 + 600
                            log.warning("UPS mail failed: %s", str(exc)[:200])
                # units of every task that stop communicating (racks, instruments, plant data): mail once per silence
                if args.mail and t0 >= ups_retry:
                    for task, (due, every) in (comm if args.mail else {}).items():
                        try:
                            from . import mailer
                            mailer.send(mailer.load(args.mail), *comm_mail(task, due, every, rules, values, tracker.blind_at(min(e[5] for e in due))))
                            tracker.mark_mailed([e[0] for e in due], t0)
                        except Exception as exc:
                            ups_retry = t0 + 600
                            log.warning("communication mail failed: %s", str(exc)[:200])
                # a UPS stays on battery: its supply is lost and no generator took over; mail after ups.ON_BATTERY_AFTER, once per episode
                if args.mail and t0 >= ups_retry:
                    longer = tracker.ups_on_battery(t0)
                    if longer:
                        try:
                            extra = ups_battery_extra(longer)
                            got, _ = jchv.latest(extra)
                            from . import mailer
                            mailer.send(mailer.load(args.mail), *ups_battery_mail(longer, ups_total, ups_desc, dict(zip(extra, got)),
                                                                                  not_recharged(tracker, Store(args.data), longer)))
                            tracker.mark_mailed([i for i, _, _ in longer], t0)
                        except Exception as exc:
                            ups_retry = t0 + 600
                            log.warning("UPS battery mail failed: %s", str(exc)[:200])
                # a UPS on battery running low, before the 20 % switch-off of the UPS server: once a day per unit
                if args.mail and t0 >= ups_retry:
                    try:
                        open_units = [u for _, u, _ in ups.on_battery(tracker._open_battery(), t0, 0)]
                        if open_units:
                            extra = ["INF_%s%s" % (u, k) for u in open_units for k in ("_UBCL", "_RBT")]
                            got, _ = jchv.latest(extra)
                            vals = dict(zip(extra, got))
                            low = tracker.battery_low_due(t0, {u: vals.get("INF_%s_UBCL" % u) for u in open_units})
                            if low:
                                from . import mailer, people
                                day0 = people.day_start(t0)
                                mailer.send(mailer.load(args.mail), *battery_low_mail(
                                    low, ups_desc, vals, {u: tracker.battery_spells(u, day0) for u, _, _ in low}))
                                tracker.battery_low_told([u for u, _, _ in low], t0)
                    except Exception as exc:
                        ups_retry = t0 + 600
                        log.warning("battery low mail failed: %s", str(exc)[:200])
                # pumps, valves, cryotraps, RGA peaks outside the limits of the DMS: one mail a day
                try:
                    conds = dmsmail.conditions(rules)
                    dms_watch.update(t0, conds, values)
                    due = dms_watch.due(t0, conds, values) if args.mail and t0 >= dms_retry else None
                    if due:
                        from . import mailer
                        mailer.send(mailer.load(args.mail), *dmsmail.mail(*due, conds, dms_watch.first))
                        dms_watch.told(t0, due[0])
                except Exception as exc:
                    dms_retry = t0 + 600
                    log.warning("DMS limits mail failed: %s", str(exc)[:200])
                # an oxygen alarm: at once
                if args.mail and t0 >= o2_retry:
                    due = tracker.o2_due(t0)
                    if due:
                        try:
                            from . import mailer, o2watch
                            got = dict(values)
                            try:                                # the figures of the mail must not hold the alarm back
                                extra = o2watch.channels(o2watch.load_sensors())
                                got.update(zip(extra, jchv.latest(extra)[0]))
                            except Exception as exc:
                                log.warning("O2 readings not read: %s", str(exc)[:200])
                            mailer.send(mailer.load(args.mail), *o2_mail(due, got))
                            tracker.mark_mailed([i for i, _, _ in due], t0)
                        except Exception as exc:
                            o2_retry = t0 + 60
                            log.warning("O2 alarm mail failed: %s", str(exc)[:200])
                # air conditioning plant: boilers, chilled water, compressed air, rooms out of their limits for long enough
                if args.mail and t0 >= hvac_retry:
                    due = tracker.hvac_due(t0)
                    if due:
                        try:
                            from . import mailer
                            mailer.send(mailer.load(args.mail), *hvac_mail(due, rules, values))
                            tracker.mark_mailed([i for i, _, _ in due], t0)
                        except Exception as exc:
                            hvac_retry = t0 + 600
                            log.warning("HVAC mail failed: %s", str(exc)[:200])
                # the changeover switch connects the buildings to nothing: mail after 2 min (a return to the grid can take 44 s)
                if values[mains.SWITCH] == "2":
                    switch_since = switch_since or t0
                    if args.mail and not switch_mailed and t0 - switch_since >= SWITCH_AFTER:
                        try:
                            from . import mailer
                            mailer.send(mailer.load(args.mail), *switch_mail(switch_since, values))
                            switch_mailed = True
                        except Exception as exc:
                            log.warning("switch mail failed: %s", str(exc)[:200])
                else:
                    switch_since, switch_mailed = None, False
                tracker.note_golden(gdefs, glabels, values, changes)
                if first:
                    tracker.note_golden(gdefs, glabels, values)
                    first = False
                for what, r, kind, v in changes:
                    log.info("%s %s: %s %s (%s) = %s", what, kind, r["category"], r["label"], r["channel"], v)
                for a in newly_triggered(tracker.db, actions, values):
                    log.warning("safety action triggered: %s", a["channel"])
                    if args.mail:
                        try:
                            extra = [c[1] for c in a["conds"]] + ([a["golden"]] if a["golden"] else [])
                            got, _ = jchv.latest(extra)
                            from . import mailer
                            mailer.send(mailer.load(args.mail), *trigger_mail(a, t0, dict(zip(extra, got))))
                        except Exception as exc:
                            log.warning("trigger mail failed: %s", str(exc)[:200])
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


def _value(e):
    """The value of an event, with the meaning of an error code when it is known."""
    from .status import meaning
    if e.get("_group"):                                         # statuses of one unit folded into one line
        return ("%s (no data: these channels are not published, their state is unknown)" % e["last_value"]
                if e["kind"] == "nodata" else e["_values"])
    if e["kind"] == "nodata":                                   # the label says what the channel would tell, not a fact
        return "%s (no data: the channel is not published, its state is unknown)" % e["last_value"]
    text = meaning(e["category"], e["channel"], e["last_value"])
    if e["category"] == "Golden" and e["end"] is None and e["kind"] == "anomaly":      # still failing: say what fails
        from . import golden
        why = golden.detail(e["channel"]) or e.get("detail") or ""
        text += ": " + why if why else ""
    return "%s (%s)" % (e["last_value"], text) if text else str(e["last_value"])


def _name(e):
    return "%-15s %-28s %s" % (e["category"], e["label"].strip(), e["channel"])


def in_force(events, rules):
    """The events with the limit in force in their name: a rule named 'pressure from 1e-08 (DMS)' when the DMS was
    changed since, or SuAI is set below it, reads 'pressure from 5e-08 (DMS 1e-07)'. Display only: the stored
    events keep their names (a name is part of what identifies a rule)."""
    import re
    now = {(r["channel"]): r for r in rules if r.get("limit")}
    out = []
    for e in events:
        r = now.get(e["channel"])
        m = re.search(r"(from|below) ([-+0-9.e]+) \(DMS\)", e["label"]) if r else None
        if m and r["label"] == e["label"]:
            ref = r.get("dms_limit")
            text = "%s %s (DMS%s)" % (m.group(1), r["limit"], " " + ref if ref and ref != r["limit"] else "")
            if text != m.group(0):
                e = dict(e, label=e["label"].replace(m.group(0), text))
        out.append(e)
    return out


FOLD_MIN = 3        # statuses of one unit (UPS) in the same state that make one line of the report


def _unit(e):
    """The unit of a status channel whose label is '<unit>: <status>' (UPS units), or None."""
    label = e["label"].strip()
    return label.split(": ", 1)[0] if e["category"] == "UPS" and ": " in label else None   # not 'UPS:900N' (a unit name)


def _merged(g):
    """One pseudo-event for the statuses g of one unit in the same state."""
    e = dict(g[0])
    sts = [x["label"].split(": ", 1)[1].strip() for x in g]
    e["label"] = "%s: %s" % (_unit(g[0]), ", ".join(sts) if e["kind"] == "anomaly" else "%d statuses" % len(g))
    e["channel"] = "(%d channels)" % len(g)
    e["start"] = min(x["start"] for x in g)
    e["end"] = None if any(x["end"] is None for x in g) else max(x["end"] for x in g)
    e["preexisting"] = any(x["preexisting"] for x in g)
    e["_group"] = len(g)
    e["_values"] = ", ".join("%s = %s" % (x["label"].split(": ", 1)[1].strip(), x["last_value"]) for x in g)
    return e


def _fold(evs):
    """The events of a list with the statuses of one unit in the same state folded into one line (FOLD_MIN or more);
    then units whose statuses are all without data in the same way are one line ('CB UPS1, CB UPS2: 12 statuses each')."""
    groups = {}
    for e in evs:
        u = _unit(e)
        groups.setdefault((e["category"], u, e["kind"]) if u else id(e), []).append(e)
    out = []
    for g in groups.values():
        out += [_merged(g)] if len(g) >= FOLD_MIN else g
    same = {}
    for e in out:
        if e.get("_group") and e["kind"] == "nodata":
            same.setdefault((e["category"], e["_group"], int(e["start"] // 86400), e["end"] is None), []).append(e)
    for g in same.values():
        if len(g) > 1:
            g[0]["label"] = "%s: %d statuses each" % (", ".join(x["label"].split(": ")[0] for x in g), g[0]["_group"])
            g[0]["channel"] = "(%d channels)" % sum(x["_group"] for x in g)
            out = [x for x in out if not any(x is y for y in g[1:])]
    return out


def _fold_flaps(flap):
    """[(event to name, times, total seconds, last start, golden events)] of the CAME AND WENT block, one unit's
    statuses that came and went together on one line."""
    rows, groups = [], {}
    for (_ch, _label, kind), evs in flap.items():
        u = _unit(evs[0])
        groups.setdefault((evs[0]["category"], u, kind) if u else (_ch, _label, kind), []).append(evs)
    for key, lists in groups.items():
        if len(lists) >= FOLD_MIN and _unit(lists[0][0]):
            name = _merged([evs[0] for evs in lists])
            rows.append((name, max(len(evs) for evs in lists), max(sum(x["end"] - x["start"] for x in evs) for evs in lists),
                         max(evs[-1]["start"] for evs in lists), []))
        else:
            for evs in lists:
                rows.append((evs[0], len(evs), sum(x["end"] - x["start"] for x in evs), evs[-1]["start"], evs))
    return sorted(rows, key=lambda r: -r[1])


def build_report(events, now, days=7, known_days=21, full=False, first_poll=None, part=False):
    """Return the report text. `full` (monthly) also lists the known items.
    part: one group of a larger report: no title, and only the headings that have something under them."""
    t0 = now - days * 86400
    known_age = known_days * 86400
    new, flap, cleared, ongoing, became_known, known = [], {}, [], [], [], []
    # a device that does not communicate is reported once, by its communication status:
    # the "no data" lines of all its channels would only repeat it
    dead = tuple(e["channel"][:-len(suf)] + "_" for e in events for suf in ("_COM_ST", "_RackStatus")
                 if e["end"] is None and e["kind"] == "anomaly" and e["channel"].endswith(suf))
    events = [e for e in events if not (e["kind"] == "nodata" and e["channel"].startswith(dead))]
    from . import instability
    events = [e for e in events if not e["channel"].startswith(instability.not_installed())]   # never have data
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
        return "" if e["kind"] == "anomaly" or e.get("_group") else "  [no data]"

    new, cleared, ongoing, became_known, known = _fold(new), _fold(cleared), _fold(ongoing), _fold(became_known), _fold(known)

    out = []
    title = "monthly" if full else "weekly"
    out.append("Vacuum status report (%s): %s to %s UTC" % (title, _when(t0), _when(now)))
    if first_poll and first_poll > t0:
        out.append("Note: the watch only started on %s; earlier changes are not covered." % _when(first_poll))
    out.append("")
    out.append("NEW AND STILL PRESENT (%d)" % len(new))
    for e in new:
        out.append("  %s = %s   since %s (%s)%s" % (_name(e), _value(e), _when(e["start"]), _dur(now - e["start"]), tag(e)))
    out.append("")
    out.append("CAME AND WENT (%d channels)" % len(flap))
    for first, n, total, last, evs in _fold_flaps(flap):
        out.append("  %s   %d time%s, %s in total, last on %s%s" % (
            _name(first), n, "" if n == 1 else "s", _dur(total), _when(last), tag(first)))
        if evs and evs[0]["category"] == "Golden" and evs[0]["kind"] == "anomaly":
            for x in evs[-5:]:
                out.append("      %s: %s" % (_when(x["start"]), x.get("detail") or "what failed was not recorded (before 15 Dec 2026)"))
    out.append("")
    out.append("OLDER ANOMALIES THAT CLEARED (%d)" % len(cleared))
    for e in cleared:
        since = ("before SuAI watched it (watched from %s)" % _when(e["start"])) if e["preexisting"] else _when(e["start"])
        out.append("  %s   present since %s, cleared %s%s" % (_name(e), since, _when(e["end"]), tag(e)))
    out.append("")
    out.append("STILL PRESENT, NOT YET KNOWN (%d)" % len(ongoing))
    if any(e["preexisting"] for e in ongoing):
        out.append("  (\"at least\": already so when SuAI started watching it; the true start is unknown)")
    for e in ongoing:
        since = "at least " if e["preexisting"] else ""
        out.append("  %s = %s   for %s%s%s" % (_name(e), _value(e), since, _dur(now - e["start"]), tag(e)))
    out.append("")
    out.append("NOW CONSIDERED KNOWN (unchanged for %d days; dropped from next week's list) (%d)" % (known_days, len(became_known)))
    for e in became_known:
        out.append("  %s = %s%s" % (_name(e), _value(e), tag(e)))
    out.append("")
    if full:
        allknown = became_known + known
        out.append("ALL KNOWN ITEMS (%d)" % len(allknown))
        if any(e["preexisting"] for e in allknown):
            out.append("  (\"at least\": already so when SuAI started watching it; the true start is unknown)")
        for e in sorted(allknown, key=lambda x: x["start"]):
            since = "at least " if e["preexisting"] else ""
            out.append("  %s = %s   for %s%s%s" % (_name(e), _value(e), since, _dur(now - e["start"]), tag(e)))
    else:
        out.append("Known items not listed: %d (they are in the monthly report)." % len(known))
    if part:
        keep, lines = [], out[2:] if not (first_poll and first_poll > t0) else out[3:]
        blocks = "\n".join(lines).split("\n\n")
        for b in blocks:
            head = b.split("\n")[0]
            if "\n" in b or (head.startswith("Known items not listed") and len(known)):
                keep.append(b)
        return "\n".join("  " + l for l in "\n".join(keep).split("\n")) + "\n" if keep else "  nothing to report\n"
    return "\n".join(out) + "\n"


def hvac_after(category, channel=None):
    """Seconds an HVAC break lasts before its mail."""
    after = HVAC_AFTER.get(category, 300)
    return min(after, HVAC_FAST.get(channel, after))


def delay_text(seconds):
    """A delay as said to the reader: "90 s", "5 min"."""
    return "%d min" % (seconds // 60) if seconds >= 60 and seconds % 60 == 0 else "%d s" % seconds


# The work of the supervisor, by task. Each status-rule category belongs to one sub-task.
# HVAC plant rules (config/status_rules.csv) and how long a break lasts before it is mailed
HVAC_CATEGORIES = ("Boiler", "Chilled water", "Air compressor", "Air handling", "Room", "Fuel")
# Before the DMS, which mails after 10 min (compressed air mostly 5): half its delay or less (since 25 Dec 2026). The MCB
# chiller goes over its limit for up to 4.2 min in each of its cycles.
HVAC_AFTER = {"Boiler": 300, "Chilled water": 300, "Air compressor": 120, "Air handling": 300, "Room": 300, "Fuel": 60}
HVAC_FAST = {c: 30 for c in ("INF_WEB_AIR_COMP1_PRES", "INF_WEB_AIR_COMP2_PRES",                # the DMS mails these after 1 min
                             "INF_NEB_CHILLER_REFL_FLOW", "INF_NEB_HEATER_REFL_FLOW", "INF_WEB_CHILLER_REFL_FLOW", "INF_WEB_HEATER_REFL_FLOW")}
REMAIL_AFTER = 6 * 3600
SUPPLY_AFTER = 90   # s a building without its normal supply, its UPS output present, before a mail (generators: 40-60 s)
SWITCH_AFTER = 120  # s the Technical Building changeover switch has not transferred before a mail
LOST_TOGETHER = 60  # s: units of several tasks lost within this of each other share one mail (one cause)
COMM_SILENT_AFTER = 600  # s a rack or an instrument may stay without communication before a mail
GAPS_KEEP = 400 * 86400  # s of gap history kept (the weekly statistics look back one year)
NODATA_AFTER = 1800  # s without data before it counts as a change (a producer restart is shorter)
CUT_NEAR, CUT_AFTER = 180, 900  # s: a meter lost within CUT_NEAR of a UPS going on battery waits for the end of it + CUT_AFTER
OLD_SILENCE = 7 * 86400  # s: units silent longer than this are folded into one line in the mails of new silences
BLIND_AFTER = 120  # s without a reading from the buffer after which SuAI was blind (its network, the servlet, a restart)
RACK_GRACE = 3600  # s: the instruments of a rack announced and back since less than this have no mail of their own
CHAIN_GAP = 120  # s: events of a channel closer than this belong to one episode (a status flickering to NOTEXIST)
TASKS = (
    ("VACUUM", (("Valves", ("Valve",)),
                ("Instrument statuses", ("TurboBox", "TurboBoxTemp", "TurboPower", "TurboTemp", "Ionic", "Golden",
                                         "Heating (SICEM)", "Compressor", "Compress Air", "Pump state", "Temperature", "RGA")),
                ("Pressures, RGA peaks and turbo speeds against the DMS limits", ("Pressure", "TurboSpeed")),
                ("Cryotraps: liquid-nitrogen plant against the DMS limits", ("Cryotrap",)),
                ("Communication statuses", ("Instrument com", "Rack")),
                ("Safety actions: changes of state", ("Safety action",)))),
    ("CLEAN ROOMS", (("Differential-pressure statuses", ("Clean-room delta P",)), ("Air conditioning", ("Clean-room air",)))),
    ("O2 SENSORS", (("Alarm channels", ("O2 Sensor",)),)),
    ("NITROGEN TANKS", (("Tank level and pressure against the DMS limits", ("Tank",)),)),
    ("POWER SUPPLIES (UPS)", (("Mains and UPS output: interruptions; ENEL voltage high; changeover switch; other boards", ("Mains", "Grid", "Switch", "Board")), ("UPS statuses", ("UPS",)))),
    ("AIR CONDITIONING (HVAC)", (("Plant: boilers, chilled water, compressed air, air handling; rooms", HVAC_CATEGORIES),)),
)


def _bar(title):
    return "\n" + "=" * 78 + "\n" + title + "\n" + "=" * 78 + "\n"


def task_report(events, sections, now, days=7, known_days=21, full=False, first_poll=None):
    """The whole report, by task. sections: {task: [(sub-task title, text)]} from the other watches."""
    t0 = now - days * 86400
    out = ["SuAI %s report: %s to %s UTC\n" % ("monthly" if full else "weekly", _when(t0), _when(now))]
    if first_poll and first_poll > t0:
        out.append("Note: the status watch only started on %s; earlier changes are not covered.\n" % _when(first_poll))
    placed = set()
    for k, (task, subs) in enumerate(TASKS, 1):
        out.append(_bar("TASK %d: %s" % (k, task)))
        for title, text in sections.get(task, []):
            if text:
                out.append("\n--- %s ---\n%s" % (title, text))
        for title, cats in subs:
            placed.update(cats)
            evs = [e for e in events if e["category"] in cats]
            out.append("\n--- %s ---\n%s" % (title, build_report(evs, now, days, known_days, full, first_poll, part=True)))
    rest = [e for e in events if e["category"] not in placed]
    if rest:
        out.append(_bar("OTHER STATUSES") + build_report(rest, now, days, known_days, full, first_poll, part=True))
    return "".join(out)


def not_virgo(path="config/not_virgo.txt"):
    """Test telling whether a channel belongs to equipment that is not Virgo (see the file): left out of the reports,
    and of the alert mails except for the communication of its rack."""
    import pathlib
    import re
    f = pathlib.Path(path).resolve()
    key = (str(f), f.stat().st_mtime if f.exists() else None)
    if _NOT_VIRGO.get("key") != key:
        pats = [l.strip() for l in f.read_text().splitlines() if l.strip() and not l.startswith("#")] if f.exists() else []
        rx = re.compile("|".join("(?:%s)" % x for x in pats)) if pats else None
        _NOT_VIRGO.update(key=key, test=lambda channel: bool(rx and rx.match(channel)))
    return _NOT_VIRGO["test"]


_NOT_VIRGO = {}


def month_period(now):
    """(end, days) of the monthly report: the calendar month (UTC). Run in the first week of a month (the timer runs on
    the 1st), the month before; later, the month so far."""
    import calendar
    y, m = time.gmtime(now)[:2]
    start = calendar.timegm((y, m, 1, 0, 0, 0))
    if now - start < 7 * 86400:
        py, pm = (y, m - 1) if m > 1 else (y - 1, 12)
        return float(start), (start - calendar.timegm((py, pm, 1, 0, 0, 0))) / 86400
    return now, (now - start) / 86400


def report(args):
    tracker = Tracker(pathlib.Path(args.data) / "status.sqlite")
    now = tracker.last_poll or time.time()
    days = args.days or (30 if args.monthly else 7)
    if args.monthly and not args.days:
        now, days = month_period(now)
    from . import cleanwatch, cryovalves, hvac, leakwatch, mains, o2watch, pressurewatch, safeactions, tanks, ups, ventwatch
    sections = {
        "VACUUM": [("Leaks", leakwatch.report_section(args.data, now, days)),
                   ("Pressures around the separation valves", pressurewatch.report_section(args.data, now, days, args.monthly)),
                   ("Automatic safety actions (Global Safety, LN2 Tank Safety)", safeactions.report_section(args.data, now, days, args.monthly)),
                   ("Cryotraps: phase-separator valves", cryovalves.report_section(args.data, now, days)),
                   ("Tower venting (Central Building)", ventwatch.report_section(args.data, now, days))],
        "CLEAN ROOMS": [("Central Building: doors, overpressure, hall pressure", cleanwatch.report_section(args.data, now, days, args.monthly)),
                        ("Particle counters, by rack", cleanwatch.buildings_section(args.data, now, days))],
        "O2 SENSORS": [("Sensors", o2watch.report_section(args.data, now, days))],
        "NITROGEN TANKS": [("Tanks", tanks.report_section(args.data, now, days))],
        "POWER SUPPLIES (UPS)": [("ENEL voltage, mains (IPS) and UPS output", mains.report_section(args.data, now, days, args.monthly)),
                                 ("Measurements", ups.report_section(args.data, args.channels, now, days, args.monthly))],
        "AIR CONDITIONING (HVAC)": [("Regulation loops", hvac.report_section(args.data, now, days, args.monthly))],
    }
    from . import alertlog                                      # the alerts mailed in the period, first in each task
    spells = tracker.db.execute("SELECT start, end FROM blind WHERE end>? AND start<?", (now - days * 86400, now)).fetchall()
    alerts, alerts_rest = alertlog.task_sections(args.data, now - days * 86400, now, [t for t, _ in TASKS], spells)
    for task, found in alerts.items():
        sections.setdefault(task, []).insert(0, ("Alerts sent by mail", found))
    try:                                                        # the same alert for the same unit, come back
        from . import recurrence
        for task, found in recurrence.report(args.data, now - days * 86400, now).items():
            sections.setdefault(task, []).insert(1, ("Alerts that repeat", found))
    except Exception:
        pass
    cross_line = ""
    try:                                                        # each alert against the logbook: which entry explains it
        from . import logcross
        crossed = logcross.cross(args.data, now - days * 86400, now, bool(args.mail or args.save or args.model))
        for task, found in logcross.task_sections(crossed).items():
            sections.setdefault(task, []).insert(1 if task in alerts else 0, ("Alerts and the logbook", found))
        cross_line = logcross.summary(crossed)
    except Exception as exc:
        print("alerts not set against the logbook: %s" % str(exc)[:200])
    from . import proclog                                       # what the servers themselves logged: commands, new messages
    for task in [t for t, _ in TASKS]:
        found = proclog.report_section(args.data, task, now, days, args.monthly)
        if found:
            sections.setdefault(task, []).append(("Server processes (their own logs)", found))
    out = not_virgo()
    shown = in_force([e for e in tracker.events() if not out(e["channel"])], load_rules(args.rules))
    build = lambda: task_report(shown, sections, now, days=days, known_days=args.known_days, full=args.monthly, first_poll=tracker.first_poll)
    # the logbook for every task: the entries that concern it and what they explain, as read by the local language model
    import re
    from . import logread
    parts = re.split(r"\n={78}\nTASK \d+: (.*)\n={78}\n", build())
    chapters = {name: body.split("\n" + "=" * 78)[0] for name, body in zip(parts[1::2], parts[2::2])}
    use_model = bool(args.mail or args.save or args.model)
    for task, found in logread.task_sections(args.data, chapters, now, days, "monthly" if args.monthly else "weekly", use_model, args.monthly).items():
        if found:
            sections.setdefault(task, []).append(("Logbook", found))
    text = build()
    if alerts_rest:                                             # alerts no task claims: first, so none is lost
        head, rest = text.split("\n", 1)
        text = head + "\n\n" + alerts_rest + "\n" + rest.lstrip("\n")
    if cross_line:
        head, rest = text.split("\n", 1)
        text = head + "\n\n" + cross_line + "\n" + rest.lstrip("\n")
    from . import status
    off = sorted(status.NEGATIVE.items())
    if off:                                                     # analysers left out: said, so the silence is not a surprise
        head, rest = text.split("\n", 1)
        text = head + "\n\nGas analysers not measuring (main peaks negative as often as positive: noise; their limits are not followed until they read positive again): %s.\n" % (
            ", ".join("%s, since %s UTC" % (u[4:].replace("_", " "), time.strftime("%d %b %H:%M", time.gmtime(x))) for u, x in off)) + rest.lstrip("\n")
    blind = blind_section(tracker.db, now - days * 86400, now)
    if blind:                                                   # SuAI's own blind spells: first, they qualify the rest
        head, rest = text.split("\n", 1)
        text = head + "\n\n" + blind + "\n" + rest.lstrip("\n")
    from . import siteevents
    major = siteevents.report_section(args.data, now - days * 86400, now)
    if major:                                                   # a general outage and the like: first thing in the report
        head, rest = text.split("\n", 1)
        text = head + "\n\n" + major + rest

    # what was learned: habits by code, synthesis and proposals by the local language model when there is one
    from . import knowledge, llm
    kdb = knowledge.open_db(args.data)
    knowledge.learn(kdb, tracker.events(), tracker.first_poll, now)
    text = knowledge.annotate(text, knowledge.notes(kdb, "accepted"))
    kind, day, new_ids, synth = "monthly" if args.monthly else "weekly", time.strftime("%Y-%m-%d", time.gmtime(now)), [], None
    model = llm.available() if use_model else ""
    if model:
        habits = knowledge.habits_text(kdb)
        previous = kdb.execute("SELECT day, text FROM syntheses WHERE day<? ORDER BY day DESC LIMIT 4", (day,)).fetchall()[::-1]
        from . import tuning
        cat = tuning.catalogue()
        ask = lambda size, think: llm.ask(llm.material(
            text, habits, knowledge.notes(kdb, "accepted"), knowledge.notes(kdb, "proposed"), knowledge.notes(kdb, "refused"),
            previous, "\n".join(x for x in (tuning.material(cat, text + "\n" + habits), tuning.level_material(cat)) if x), size=size),
            timeout=840, think=think)
        got = ask(llm.MAX_REPORT, None)                         # the model server cuts a question after 15 min
        if not got:                                             # cut or too long: once more, shorter and without silent reasoning
            print("language model, first try: %s; asked again with half the report" % llm.why_not())
            got = ask(llm.MAX_REPORT // 2, False)
        if not got:
            model_failed = llm.why_not()
            print("language model: %s" % model_failed)
        if got:
            synth = got[0]
            for q in llm.checked(got[1], text, habits):
                i = knowledge.add(kdb, q["task"], q["item"], q["text"], source="thor", basis=q.get("basis", ""), now=now)
                new_ids += [i] if i else []
            tdb = tuning.open_db(args.data)
            for q in got[2]:
                if q["key"] in text + habits or q["file"] == tuning.LEVEL_FILE:     # only a limit the material names
                    tuning.propose(tdb, q["file"], q["key"], q["field"], q["value"], q.get("basis", ""), now=now, cat=cat)
            tdb.close()
            kdb.execute("INSERT OR REPLACE INTO syntheses VALUES (?,?,?,?)", (day, kind, model, synth))
            kdb.commit()
    else:                                                       # a plain print shows the synthesis already written for that day
        row = kdb.execute("SELECT model, text FROM syntheses WHERE day=? AND kind=?", (day, kind)).fetchone()
        model, synth = row if row else ("", None)
    if model and use_model and not synth:                       # said in the report: a silent failure hid it for two weeks
        head, rest = text.split("\n", 1)
        text = head + "\n\nSYNTHESIS: none this time, the language model %s was asked twice and %s. No note proposed by it.\n" % (
            model, locals().get("model_failed") or "wrote nothing") + rest
    if synth:
        head, rest = text.split("\n", 1)
        text = head + "\n\nSYNTHESIS (written by the language model %s on the supervisor computer, from the chapters below; the chapters are the reference)\n%s\n" % (
            model, "\n".join("  " + l for l in synth.split("\n") if l.strip())) + rest
    from . import tuning
    tdb = tuning.open_db(args.data)
    from . import dms
    text += (_bar("KNOWLEDGE (what the supervisor has learned)") + knowledge.chapter(kdb, new_ids) + tuning.chapter(tdb)
             + dms.chapter(args.data, load_rules(args.rules), days, now))
    tdb.close()

    from . import site
    refs = site.cited(text)
    if refs:
        text += _bar("LOGBOOK") + "\n".join(refs[1:]) + "\n"
    subject = "[SuAI] %s report, %s" % ("Monthly" if args.monthly else "Weekly", time.strftime("%d %b %Y", time.gmtime(now)))
    refused = None
    if args.mail:
        from . import mailer
        refused = mailer.send(mailer.load(args.mail), subject, text, alert=False)
        print("mail accepted by the server" if not refused else "refused: %r" % (refused,))
    else:
        print(text, end="")
    if args.mail or args.save:                                  # the database of reports, source of the history pages
        from . import reportdb
        reportdb.save(reportdb.open_db(args.data), "monthly" if args.monthly else "weekly", now - days * 86400, now,
                      subject, text, bool(args.mail) and not refused)
        if not args.monthly:                                    # a logbook entry ready to publish, per task, for the report in figures
            try:
                from . import logdraft
                logdraft.make_all(args.data, "weekly", day, text, now - days * 86400, now, llm.TASKS, use_model)
            except Exception as exc:
                print("logbook drafts not written: %s" % str(exc)[:200])


def main():
    p = argparse.ArgumentParser(prog="suai.statuswatch")
    sub = p.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run", help="poll the servlet and record status events")
    r.add_argument("--rules", default="config/status_rules.csv")
    r.add_argument("--actions", default="config/safe_actions.csv", help="safety actions: a message is sent when one triggers")
    r.add_argument("--mail", help="mail settings file, for the message sent when a safety action triggers")
    r.add_argument("--data", default="/var/lib/suai")
    r.add_argument("--period", type=float, default=10.0)
    r.set_defaults(func=run)
    q = sub.add_parser("report", help="print the weekly (default) or monthly report")
    q.add_argument("--data", default="/var/lib/suai")
    q.add_argument("--monthly", action="store_true")
    q.add_argument("--days", type=float, default=0)
    q.add_argument("--known-days", type=float, default=21)
    q.add_argument("--mail", help="mail settings file; send the report instead of printing it")
    q.add_argument("--model", action="store_true", help="ask the local language model even for a plain print")
    q.add_argument("--save", action="store_true", help="store the report in the database of reports without mailing it")
    q.add_argument("--channels", default="config/channels.txt", help="buffer channel list (for the UPS section)")
    q.add_argument("--rules", default="config/status_rules.csv", help="status rules (for the comparison with the DMS limits)")
    q.set_defaults(func=report)
    a = p.parse_args()
    a.func(a)


if __name__ == "__main__":
    main()
