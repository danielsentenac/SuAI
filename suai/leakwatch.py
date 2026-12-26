"""Daily air-leak watch: one value per RGA and per day, then the trend detector of suai.leak.

Each day gives, for every RGA, the median of masses 28, 32, 18 and 14 over the clean minutes
(14 is nitrogen too: it rising with 28 points to air; it is used when the RGA records it):
RGA running, outside the logged interventions, all volume-separating valves open, and outside a window
(1 h before, 12 h after) around every state change of such a valve. The detector then looks at the last weeks.

Run:  python3 -m suai.leakwatch seed --archive FOLDER --data /var/lib/suai    (past days, from trend files)
      python3 -m suai.leakwatch daily --data /var/lib/suai [--mail FILE]      (every day, from the buffer)
      python3 -m suai.leakwatch status --data /var/lib/suai
"""
import argparse
import calendar
import csv
import glob
import pathlib
import sqlite3
import time

import numpy as np

from . import leak, rga
from .store import Store

RGAS = [("VAC_TOWERBS_RGAGd4", "BS tower"), ("VAC_LINK_DET_RGAGc4", "DET link"), ("VAC_LINK_PR_RGAGe4", "PR link"),
        ("VAC_TUBE1200W_RGAGa5", "West tube 1200 m"), ("VAC_TUBE1200N_RGAGa5", "North tube 1200 m"),
        ("VAC_RGA1500N_RGAGc4", "North arm 1500 m (Gc4)"), ("VAC_RGA1500N_RGAGe4", "North arm 1500 m (Ge4)"),
        ("VAC_RGA1500W_RGAGe4", "West arm 1500 m (Ge4)")]
VOLUME_VALVES = (["VAC_CRYO%s_VCRYOST" % x for x in ("NI", "NE", "WI", "WE")]
                 + ["VAC_VALVEBIG%s_ST" % x for x in ("NI", "NE", "WI", "WE")]
                 + ["VAC_VALVECENTRAL_" + v for v in ("VLIST", "VNSST", "VPSST", "VSSST", "VWSST")])
MASSES = (28, 32, 18)                           # needed for a daily value
EXTRA = (14,)                                   # taken when recorded: nitrogen, confirms an air leak
DAY0 = calendar.timegm((2025, 1, 1, 0, 0, 0))   # day numbers count from here (UTC)
GPS_TO_UNIX = 315964800 - 18
BEFORE, AFTER = 3600, 12 * 3600                 # mask around interventions and valve changes
MIN_MINUTES = 240                               # clean minutes needed for a daily value
FULL_DAY = 1200                                 # minutes present for a buffer day to replace an archive day
HISTORY = 150                                   # days given to the detector
STALE = 3                                       # days without a value before an RGA is reported silent

SCHEMA = """
CREATE TABLE IF NOT EXISTS daily(rga TEXT, day INTEGER, m28 REAL, m32 REAL, m18 REAL, n INTEGER, source TEXT,
                                 PRIMARY KEY(rga, day));
CREATE TABLE IF NOT EXISTS state(rga TEXT PRIMARY KEY, status TEXT, since REAL);
CREATE TABLE IF NOT EXISTS events(t REAL, rga TEXT, text TEXT);
"""


def channels():
    """Every channel the watch may use (mass, running state with either naming, valves)."""
    out = []
    for prefix, _ in RGAS:
        out += [rga.mass_channel(prefix, m) for m in MASSES + EXTRA] + [prefix + "_RUNNING", prefix + "_Control"]
    return out + VOLUME_VALVES


def day_of(t):
    return int((t - DAY0) // 86400)


BACK_DAYS = 3      # days of real spectrum in a row after which an analyser is no longer "without spectrum"


def day_text(day):
    return time.strftime("%d %b %Y", time.gmtime(DAY0 + float(day) * 86400))


def load_interventions(path):
    """List of (start, end) in unix seconds from the interventions file; an empty end means 6 h."""
    out = []
    if path and pathlib.Path(path).exists():
        for r in csv.DictReader(l for l in open(path) if not l.startswith("#")):
            a = calendar.timegm(time.strptime(r["start_utc"], "%Y-%m-%dT%H:%M"))
            b = calendar.timegm(time.strptime(r["end_utc"], "%Y-%m-%dT%H:%M")) if r["end_utc"] else a + 6 * 3600
            out.append((a, b))
    return out


def valve_changes(t, lo, hi):
    """(last minute in the old state, first minute in the new state) for one valve status channel.

    Only minutes where the valve sits open (1) or closed (2) count. Status 0 ("moving") or an error code
    that returns to the same state is a PLC or communication glitch, not a movement.
    """
    stable = np.isfinite(lo) & (lo == hi) & ((lo == 1) | (lo == 2))
    ts, vs = t[stable], lo[stable]
    return [(ts[i], ts[i + 1]) for i in np.flatnonzero(np.diff(vs) != 0)]


def closed(lo, hi):
    """True for the minutes a valve is closed: the RGAs then look at a different volume.
    Minutes without a settled status (moving, error, no data) keep the last settled state."""
    stable = np.isfinite(lo) & (lo == hi) & ((lo == 1) | (lo == 2))
    idx = np.maximum.accumulate(np.where(stable, np.arange(len(lo)), -1))
    return (idx >= 0) & (lo[np.maximum(idx, 0)] == 2)


def daily_values(t, names, mean, lo, hi, interventions=()):
    """Daily medians per RGA from per-minute data.

    t: minute starts (unix s); mean, lo, hi: arrays (len(t), len(names)).
    Returns ({prefix: {day: (m28, m32, m18, clean minutes, m14 or None)}}, {prefix: {day: minutes with data}}, valve changes).
    """
    bad = np.zeros(len(t), bool)
    for a, b in interventions:
        bad |= (t >= a - BEFORE) & (t < b + AFTER)
    changes = []
    for v in VOLUME_VALVES:
        if v in names:
            k = names.index(v)
            for a, b in valve_changes(t, lo[:, k], hi[:, k]):
                bad |= (t >= a - BEFORE) & (t < b + AFTER)
                changes.append((b, v))
            bad |= closed(lo[:, k], hi[:, k])
    day = ((t - DAY0) // 86400).astype(int)
    values, present = {}, {}
    for prefix, _ in RGAS:
        # the request list carries both namings of the running state: keep the one that has data
        have = {c for c in (prefix + "_RUNNING", prefix + "_Control")
                if c in names and np.isfinite(lo[:, names.index(c)]).any()}
        run_ch = rga.running_channel(prefix, have)
        cols = [rga.mass_channel(prefix, m) for m in MASSES]
        values[prefix], present[prefix] = {}, {}
        if run_ch is None or any(c not in names for c in cols):
            continue
        r = names.index(run_ch)
        want = 1 if run_ch.endswith("_RUNNING") else 2
        y = [mean[:, names.index(c)] for c in cols]
        c14 = rga.mass_channel(prefix, 14)
        y14 = mean[:, names.index(c14)] if c14 in names else np.full(len(t), np.nan)
        seen = np.isfinite(lo[:, r])
        ok = seen & (lo[:, r] == want) & (hi[:, r] == want) & ~bad
        for v in y:
            ok &= np.isfinite(v)
        for d in np.unique(day[seen]):
            present[prefix][int(d)] = int((seen & (day == d)).sum())
            sel = ok & (day == d)
            if sel.sum() >= MIN_MINUTES:
                s14 = sel & np.isfinite(y14)
                m14 = float(np.median(y14[s14])) if s14.sum() >= MIN_MINUTES else None
                values[prefix][int(d)] = tuple(float(np.median(v[sel])) for v in y) + (int(sel.sum()), m14)
    return values, present, sorted(changes)


def load_archive(folder):
    """Per-minute data from the trend files made by tools/extract_trend.py: (t, names, mean, lo, hi)."""
    files = sorted(glob.glob(str(pathlib.Path(folder) / "trend_*.npz")))
    if not files:
        raise SystemExit("no trend_*.npz in %s" % folder)
    data = [np.load(f) for f in files]
    names = [str(n) for n in data[0]["names"]]
    return (np.concatenate([d["gps"] for d in data]) + GPS_TO_UNIX, names,
            np.concatenate([d["vmean"] for d in data]), np.concatenate([d["vmin"] for d in data]),
            np.concatenate([d["vmax"] for d in data]))


class Watch:
    def __init__(self, path):
        self.con = sqlite3.connect(str(path), timeout=30)
        self.con.executescript(SCHEMA)
        if "m14" not in [r[1] for r in self.con.execute("PRAGMA table_info(daily)")]:
            self.con.execute("ALTER TABLE daily ADD COLUMN m14 REAL")

    def put(self, prefix, day, vals, source):
        vals = tuple(vals) + (None,) * (5 - len(vals))            # (m28, m32, m18, n, m14); m14 may be missing
        self.con.execute("INSERT OR REPLACE INTO daily(rga, day, m28, m32, m18, n, source, m14) VALUES (?,?,?,?,?,?,?,?)",
                         (prefix, day) + vals[:4] + (source, vals[4]))

    def source(self, prefix, day):
        row = self.con.execute("SELECT source FROM daily WHERE rga=? AND day=?", (prefix, day)).fetchone()
        return row[0] if row else None

    def seed(self, values):
        """Store archive values, without touching days already taken from the buffer. Returns the count."""
        n = 0
        for prefix, days in values.items():
            for day, vals in days.items():
                if self.source(prefix, day) != "buffer":
                    self.put(prefix, day, vals, "archive")
                    n += 1
        self.con.commit()
        return n

    def update(self, values, present, first_day, last_day):
        """Store buffer values for first_day..last_day.

        A day the buffer covers fully replaces what was there (and removes it when the day has no clean value);
        a day the buffer covers only partly is used only when nothing else is known.
        """
        n = 0
        for prefix, _ in RGAS:
            for day in range(first_day, last_day + 1):
                vals = values.get(prefix, {}).get(day)
                full = present.get(prefix, {}).get(day, 0) >= FULL_DAY
                if vals is not None and (full or self.source(prefix, day) is None):
                    self.put(prefix, day, vals, "buffer")
                    n += 1
                elif vals is None and full:
                    self.con.execute("DELETE FROM daily WHERE rga=? AND day=?", (prefix, day))
        self.con.commit()
        return n

    def series(self, prefix, last_day):
        rows = self.con.execute("SELECT day, m28, m32, m18, m14 FROM daily WHERE rga=? AND day>? AND day<=? ORDER BY day",
                                (prefix, last_day - HISTORY, last_day)).fetchall()
        return [np.array([np.nan if r[k] is None else r[k] for r in rows], float) for k in range(5)]

    def evaluate(self, last_day):
        """State of every RGA on last_day. Returns a list of dicts (prefix, label, status, text, since)."""
        out = []
        for prefix, label in RGAS:
            d, m28, m32, m18, m14 = self.series(prefix, last_day)
            res = {"prefix": prefix, "label": label, "since": None}
            if len(d) == 0:
                res.update(status="silent", text="no data")
            elif last_day - d[-1] >= STALE:
                res.update(status="silent", text="no clean data since %s" % day_text(d[-1]))
            else:
                rows, alarms = leak.detect_trend(d + 0.5, m28, m32, m18, m14)
                last = rows[-1]
                change = "   ".join("%d: %+.0f %%" % (m, 100 * e["growth"]) for m, e in last["ev"].items()
                                    if np.isfinite(e["growth"]))
                change = ("   3-week change  " + change) if change else ""
                reasons = sorted({e["reason"] for m, e in last["ev"].items() if e["reason"] and m != 14})
                nstuck = sum(r["stuck"] for r in rows if r["day"] > last_day - leak.WINDOW)
                lasting = last["stuck"] and len(rows) > 1 and rows[-2]["stuck"]   # one bad day (a restart) is not mailed
                good = 0                                  # days of real spectrum since the last day without one
                for r in reversed(rows):
                    if r["stuck"]:
                        break
                    good += 1
                back = ""
                if BACK_DAYS <= good < len(rows) and good < leak.WINDOW_MIN:
                    back = "   (spectrum back since %s; a leak trend can be judged from %s)" % (
                        day_text(rows[-good]["day"] - 0.5), day_text(rows[-good]["day"] - 0.5 + leak.WINDOW_MIN))
                # switched back on for good: not "without spectrum" for three more weeks (PR link, back on 15 Dec 2026,
                # still told so on 26 Dec); the share of bad days is for a filament that comes and goes
                if lasting or (2 * nstuck >= leak.WINDOW and good < BACK_DAYS):
                    res.update(status="stuck", text="NO SPECTRUM: masses 28, 32 and 18 read alike or zero on %d of the last %d days (filament?)" % (nstuck, leak.WINDOW))
                elif last["alarm"]:
                    a = alarms[-1]
                    res.update(status="alarm", since=float(a["start"]),
                               text="ALARM since %s%s" % (day_text(a["start"]), change))
                elif last["high"]:
                    n = 0
                    for r in reversed(rows):
                        if not r["high"]:
                            break
                        n += 1
                    res.update(status="rising", text="rising, day %d of %d before an alarm%s" % (n, leak.N_START, change))
                elif last["ev"] and all(e["reason"] for m, e in last["ev"].items() if m != 14):
                    res.update(status="skipped", text="not evaluated: %s" % ", ".join(reasons))
                else:
                    res.update(status="quiet", text="quiet%s" % change)
                res["text"] += "   (values on %d of the last %d days)" % ((d > last_day - leak.WINDOW).sum(), leak.WINDOW)
                if res["status"] != "stuck":
                    res["text"] += back
            out.append(res)
        return out

    def transitions(self, results, now):
        """Compare with the stored state, record and return the changes worth an immediate message."""
        news = []
        for r in results:
            old = self.con.execute("SELECT status FROM state WHERE rga=?", (r["prefix"],)).fetchone()
            old = old[0] if old else None
            msg = None
            if r["status"] == "alarm" and old != "alarm":
                msg = "possible air leak: %s" % r["text"]
            elif old == "alarm" and r["status"] in ("quiet", "rising", "skipped"):
                msg = "air-leak alarm ended (%s)" % r["text"]
            elif r["status"] == "stuck" and old != "stuck":
                msg = r["text"]
            elif r["status"] == "silent" and old not in (None, "silent"):
                msg = "NO USABLE DATA: %s" % r["text"]       # the watch is blind on this analyser
            elif old in ("silent", "stuck") and r["status"] in ("quiet", "rising"):
                msg = "usable data again: %s" % r["text"]
            if msg and old is not None or (msg and r["status"] != "quiet"):
                self.con.execute("INSERT INTO events VALUES (?,?,?)", (now, r["prefix"], msg))
                news.append((r["label"], msg))
            self.con.execute("INSERT OR REPLACE INTO state VALUES (?,?,?)", (r["prefix"], r["status"], r["since"]))
        self.con.commit()
        return news

    def recent_events(self, t0):
        return self.con.execute("SELECT t, rga, text FROM events WHERE t>=? ORDER BY t", (t0,)).fetchall()


def summary(results, last_day, events=()):
    labels = dict(RGAS)
    out = ["AIR-LEAK WATCH  (RGA air peaks 28, 32 and 14 against water 18, trend over %d days, up to %s)"
           % (leak.WINDOW, day_text(last_day))]
    for r in results:
        out.append("  %-24s %s" % (r["label"], r["text"]))
    out.append(coverage(results))
    if events:
        out.append("  Changes in the period:")
        for t, prefix, text in events:
            out.append("    %s  %s: %s" % (time.strftime("%d %b", time.gmtime(t)), labels.get(prefix, prefix), text))
    return "\n".join(out) + "\n"


def report_section(data, now, days):
    """Text for the weekly / monthly report, or '' when the watch has never run."""
    path = pathlib.Path(data) / "leak.sqlite"
    if not path.exists():
        return ""
    w = Watch(path)
    last_day = day_of(now) - 1
    return summary(w.evaluate(last_day), last_day, w.recent_events(now - days * 86400))


def load_archives(folders):
    """Several archives of the same period with different channels (e.g. mass 14 extracted later), joined on time."""
    t, names, mean, lo, hi = load_archive(folders[0])
    for folder in folders[1:]:
        t2, n2, *rest = load_archive(folder)
        _, i, j = np.intersect1d(t, t2, return_indices=True)
        t, names = t[i], names + n2
        mean, lo, hi = (np.hstack([a[i], b[j]]) for a, b in zip((mean, lo, hi), rest))
    return t, names, mean, lo, hi


def seed(args):
    t, names, mean, lo, hi = load_archives(args.archive)
    values, _, changes = daily_values(t, names, mean, lo, hi, load_interventions(args.interventions))
    w = Watch(pathlib.Path(args.data) / "leak.sqlite")
    n = w.seed(values)
    print("%d daily values stored from the archive (%s to %s); %d volume-valve changes masked"
          % (n, day_text(day_of(t[0] + 60)), day_text(day_of(t[-1])), len(changes)))
    for prefix, label in RGAS:
        print("  %-24s %d days" % (label, len(values[prefix])))


def daily(args):
    from . import tuning
    tuning.apply_settings(args.data)                # thresholds changed on the Email rules page
    now = time.time()
    last_day = day_of(now) - 1                      # yesterday (UTC), the last complete day
    first_day = last_day - args.days + 1
    names = channels()
    m = Store(args.data).read_minutes(names, DAY0 + (first_day - 1) * 86400, now)
    w = Watch(pathlib.Path(args.data) / "leak.sqlite")
    if len(m["t"]):
        values, present, changes = daily_values(m["t"].astype(float), names, m["mean"], m["min"], m["max"],
                                                load_interventions(args.interventions))
        n = w.update(values, present, first_day, last_day)
        print("%d daily values updated from the buffer, %d volume-valve changes seen" % (n, len(changes)))
    results = w.evaluate(last_day)
    news = w.transitions(results, now)
    text = summary(results, last_day)
    print(text, end="")
    if news and args.mail:
        from . import mailer
        for subject, items in mail_groups(news):
            body = "".join("%s: %s\n" % x for x in items) + "\n" + text
            refused = mailer.send(mailer.load(args.mail), subject, body)
            print("mail accepted by the server" if not refused else "refused: %r" % (refused,))


def coverage(results):
    """One line: on how many analysers a leak could be seen now; a quiet watch on few of them is not a clean vacuum."""
    seen = [r["label"] for r in results if r["status"] in ("quiet", "rising", "alarm")]
    blind = [r["label"] for r in results if r["status"] not in ("quiet", "rising", "alarm")]
    return "  Evaluated: %d of %d analysers%s" % (len(seen), len(results), ("; blind on " + ", ".join(blind)) if blind else "")


def mail_groups(news):
    """The changes in one mail per kind, so that their levels differ (config/alert_levels.csv): a possible leak (HIGH),
    the end of a leak alarm, an analyser that gives no spectrum (an instrument fault, not a leak: LOW)."""
    kinds = (("possible air leak", lambda m: m.startswith("possible air leak")),
             ("alarm ended", lambda m: m.startswith("air-leak alarm ended")),
             ("RGA without spectrum", lambda m: m.startswith("NO SPECTRUM")),
             ("RGA without usable data", lambda m: m.startswith("NO USABLE DATA")),
             ("RGA data back", lambda m: m.startswith("usable data again")))
    out, done = [], set()
    for name, test in kinds:
        items = [x for x in news if test(x[1])]
        done |= set(items)
        if items:
            out.append(("[SuAI] Air-leak watch: %s: %s" % (name, "; ".join(sorted({x[0] for x in items}))), items))
    rest = [x for x in news if x not in done]
    if rest:
        out.append(("[SuAI] Air-leak watch: " + "; ".join(sorted({x[0] for x in rest})), rest))
    return out


def status(args):
    last_day = day_of(time.time()) - 1
    print(summary(Watch(pathlib.Path(args.data) / "leak.sqlite").evaluate(last_day), last_day), end="")


def main():
    p = argparse.ArgumentParser(prog="suai.leakwatch")
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("seed", help="fill past days from extracted trend files")
    s.add_argument("--archive", required=True, nargs="+", help="one folder, or several of the same period to join")
    s.set_defaults(func=seed)
    d = sub.add_parser("daily", help="add the last days from the buffer, evaluate, send a message on a change")
    d.add_argument("--days", type=int, default=4, help="days recomputed from the buffer")
    d.add_argument("--mail", help="mail settings file")
    d.set_defaults(func=daily)
    q = sub.add_parser("status", help="print the current state")
    q.set_defaults(func=status)
    for x in (s, d, q):
        x.add_argument("--data", default="/var/lib/suai")
        x.add_argument("--interventions", default="config/interventions.csv")
    a = p.parse_args()
    a.func(a)


if __name__ == "__main__":
    main()
