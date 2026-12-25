"""Pressure watch: every unusual reading of a UHV gauge is set against the separation valves and the logbook.

Two kinds of episodes are recorded:
  gauge       a gauge that normally reads UHV rises above its own recent level
  separation  a separation valve is closed with one side not under vacuum (venting, pumping down) while the
              other side is under vacuum: the vacuum-side gauges are compared with their level before the
              closure, because a closed valve has been seen to leak slightly in that situation
Each episode carries its context: separation valves that moved, closed valves with pressure behind them,
logbook entries around that time, and a verdict.

Run:  python3 -m suai.pressurewatch run --data /var/lib/suai [--mail FILE]      (hourly, from the buffer)
      python3 -m suai.pressurewatch replay --archive FOLDER [FOLDER...] [--logbook]
"""
import argparse
import calendar
import csv
import glob
import json
import pathlib
import re
import sqlite3
import sys
import time

import numpy as np

from .store import Store

UHV = 1e-5            # a gauge is followed when its usual reading is below this (mbar)
HIGH = 1e-2           # operation state of a volume, as in the Vacuum Supervisor app: VACUUM below this,
AIR = 500.0           # IN AIR from this, INTERMEDIATE in between; read on the volume's state gauge
VAC = 1e-4            # a volume is "under vacuum" when one of its gauges reads below this
RATIO, RATIO_END, HOLD = 1.5, 1.2, 10         # gauge episode: 1.5 x its level for 10 min; ends below 1.2 x for 30 min
SEP_RATIO, SEP_HOLD = 1.2, 30                 # separation episode: 1.2 x the level before closure for 30 min
BASE_HOURS, BASE_MIN = 24, 180                # level = median of the previous 24 h (at least 3 h of valid data)
MAX_DAYS = 7                                  # an episode still open after a week is closed: new level accepted
GAP = 30                                      # minutes of return to normal before an episode ends
VALVE_BEFORE = 2 * 3600                       # a valve movement up to 2 h before explains a pressure change
LOG_BEFORE, LOG_AFTER = 12 * 3600, 2 * 3600
KEYWORDS = r"vacuum|vent|valve|pump ?down|pumping|leak|cryotrap|bake|black-?out|power cut|power supply|shutdown"
GPS_TO_UNIX = 315964800 - 18

SCHEMA = """
CREATE TABLE IF NOT EXISTS episodes(kind TEXT, key TEXT, start REAL, end REAL, peak REAL, info TEXT, verdict TEXT,
                                    notified INTEGER DEFAULT 0, PRIMARY KEY(kind, key, start));
CREATE TABLE IF NOT EXISTS logbook(id INTEGER PRIMARY KEY, t REAL, section TEXT, title TEXT, body TEXT);
CREATE TABLE IF NOT EXISTS logdays(day TEXT PRIMARY KEY, fetched REAL);
"""


def _rows(path):
    return list(csv.DictReader(l for l in open(path) if not l.startswith("#")))


def load_config(folder="config"):
    folder = pathlib.Path(folder)
    return _rows(folder / "gauges.csv"), _rows(folder / "separation.csv")


def channels(gauges, valves):
    out = []
    for g in gauges:
        out += [g["channel"], g["status"]]
    for v in valves:
        out += v["valve"].split("+")
    return list(dict.fromkeys(out))


def when(t):
    return time.strftime("%d %b %H:%M", time.gmtime(t))


class Minutes:
    """Per-minute data: t (unix s, regular or not) and named columns of mean / min / max."""

    def __init__(self, t, names, mean, lo, hi):
        self.t, self.names = np.asarray(t, float), {n: i for i, n in enumerate(names)}
        self.mean, self.lo, self.hi = mean, lo, hi

    def col(self, name, kind="mean"):
        if name not in self.names:
            return np.full(len(self.t), np.nan)
        return getattr(self, kind)[:, self.names[name]]

    def valid(self, gauge):
        """Readings to trust: finite, positive, and the gauge status says OK (0, or the gauge's own code) when a status exists."""
        p = self.col(gauge["channel"])
        ok = np.isfinite(p) & (p > 0)
        st = self.col(gauge["status"], "hi")
        # without a status, drop 0.02: what a MaxiGauge channel shows when its sensor is off or absent
        return ok & np.where(np.isfinite(st), st == float(gauge.get("ok") or 0), np.abs(p - 0.02) > 1e-6)

    def closed(self, valve):
        """True where the passage is closed (any of its valves closed); unsettled minutes keep the last state."""
        out = np.zeros(len(self.t), bool)
        for ch in valve["valve"].split("+"):
            lo, hi = self.col(ch, "lo"), self.col(ch, "hi")
            stable = np.isfinite(lo) & (lo == hi) & ((lo == 1) | (lo == 2))
            idx = np.maximum.accumulate(np.where(stable, np.arange(len(lo)), -1))
            out |= (idx >= 0) & (lo[np.maximum(idx, 0)] == float(valve.get("closed") or 2))
        return out

    def changes(self, valve):
        """[(time, 'closed' | 'opened')] for one passage."""
        c = self.closed(valve)
        return [(self.t[i + 1], "closed" if c[i + 1] else "opened") for i in np.flatnonzero(np.diff(c.astype(int)) != 0)]


def from_archive(folders):
    """Join trend folders made by tools/extract_trend.py (same days, different channels) into one Minutes."""
    parts = []
    for folder in folders:
        files = sorted(glob.glob(str(pathlib.Path(folder) / "trend_*.npz")))
        data = [np.load(f) for f in files]
        parts.append((np.concatenate([d["gps"] for d in data]) + GPS_TO_UNIX, [str(n) for n in data[0]["names"]],
                      np.concatenate([d["vmean"] for d in data]), np.concatenate([d["vmin"] for d in data]),
                      np.concatenate([d["vmax"] for d in data])))
    t = parts[0][0]
    names, cols = [], [[], [], []]
    for pt, pn, *arrs in parts:
        pos = np.searchsorted(pt, t)
        hit = (pos < len(pt)) & (pt[np.minimum(pos, len(pt) - 1)] == t)
        for k, a in enumerate(arrs):
            full = np.full((len(t), len(pn)), np.nan, "f4")
            full[hit] = a[pos[hit]]
            cols[k].append(full)
        names += pn
    return Minutes(t, names, *[np.hstack(c) for c in cols])


def watched(m, g, gauges):
    """Minutes when the level of gauge g is watched: its valid readings, restricted by its "watch" setting
    (no = never; a channel = only while that other gauge gives no valid reading)."""
    w = (g.get("watch") or "").strip()
    ok = m.valid(g)
    if w == "no":
        return np.zeros(len(m.t), bool)
    if w:
        first = next((x for x in gauges if x["channel"] == w), None)
        if first is not None:
            ok = ok & ~m.valid(first)
    return ok


def state_valid(m, g):
    """Readings of a state gauge to trust for the operation state. Besides a normal reading (status 0), a
    MaxiGauge channel below its range (1) or above it (2) still tells the state; an error or a sensor
    that is off does not."""
    p, st = m.col(g["channel"]), m.col(g["status"], "hi")
    return np.where(np.isfinite(st), np.isfinite(p) & (p >= 0) & np.isin(st, (0, 1, 2)), m.valid(g))


def operation(p):
    """Operation state for a state-gauge reading, with the app's words and limits."""
    return "under vacuum" if p < HIGH else "at intermediate pressure" if p < AIR else "in air"


def volume_states(m, gauges):
    """Per volume: (high, vac, p). high = its state gauge reads above HIGH (intermediate or in air); vac = some
    gauge reads below VAC and the state gauge does not say high; p = the state-gauge reading (nan if invalid)."""
    out = {}
    for vol in dict.fromkeys(g["volume"] for g in gauges):
        high, vac = np.zeros(len(m.t), bool), np.zeros(len(m.t), bool)
        ps = np.full(len(m.t), np.nan)
        for g in gauges:
            if g["volume"] != vol:
                continue
            ok, p = m.valid(g), m.col(g["channel"])
            with np.errstate(invalid="ignore"):
                role = (g.get("state") or "0").strip()
                if role != "0":
                    sok = state_valid(m, g)
                    first = next((x for x in gauges if x["channel"] == role), None)
                    if first is not None:                      # stand-in: only while the first gauge cannot tell
                        sok = sok & ~state_valid(m, first)
                    high |= sok & (p > HIGH)
                    ps = np.fmax(ps, np.where(sok, p, np.nan))
                vac |= ok & (p < VAC)
        out[vol] = (high, vac & ~high, ps)
    return out


def _runs(flag, t, gap=GAP, hold=1):
    """(first index, last index) of the stretches where flag is true, joining stretches closer than `gap` min
    and dropping those shorter than `hold` min."""
    idx = np.flatnonzero(flag)
    if not len(idx):
        return []
    cut = np.flatnonzero(np.diff(t[idx]) > gap * 60)
    starts, ends = np.r_[idx[0], idx[cut + 1]], np.r_[idx[cut], idx[-1]]
    return [(a, b) for a, b in zip(starts, ends) if t[b] - t[a] >= (hold - 1) * 60]


def gauge_episodes(m, gauge, ok=None):
    """Episodes where a UHV gauge sits above RATIO x its level. The level is the median of the valid readings
    of the previous day and is frozen while an episode lasts."""
    p, t = m.col(gauge["channel"]), m.t
    ok = m.valid(gauge) if ok is None else ok
    out, i, n = [], 0, len(t)
    last_base_t, base = -1e18, None
    while i < n:
        if t[i] - last_base_t >= 3600:                       # refresh the level every hour
            sel = ok & (t >= t[i] - BASE_HOURS * 3600) & (t < t[i] - 3600)
            base = float(np.median(p[sel])) if sel.sum() >= BASE_MIN else None
            last_base_t = t[i]
        if base is None or base >= UHV or not ok[i] or p[i] < RATIO * base:
            i += 1
            continue
        j = i                                                # candidate start: follow it while it stays high
        last_high = i
        while j < n and t[j] - t[last_high] <= GAP * 60 and t[j] - t[i] <= MAX_DAYS * 86400:
            if ok[j] and p[j] >= RATIO_END * base:
                last_high = j
            j += 1
        seg = ok[i:last_high + 1] & (p[i:last_high + 1] >= RATIO * base)
        if seg.sum() >= HOLD:
            out.append({"kind": "gauge", "key": gauge["channel"], "start": float(t[i]), "end": float(t[last_high]),
                        "open": bool(j >= n and t[n - 1] - t[last_high] <= GAP * 60),
                        "peak": float(np.max(p[i:last_high + 1][ok[i:last_high + 1]]) / base), "base": base})
            last_base_t = -1e18
        i = last_high + 1
    return out


def separation_episodes(m, gauges, valves, states):
    """Closed passage with one side not under vacuum and the other under vacuum."""
    out = []
    for v in valves:
        closed = m.closed(v)
        for hot, cold in ((v["a"], v["b"]), (v["b"], v["a"])):
            if hot not in states or cold not in states:
                continue
            for a, b in _runs(closed & states[hot][0] & states[cold][1], m.t, hold=HOLD):
                t0, t1 = m.t[a], m.t[b]
                rises = []
                for g in gauges:
                    if g["volume"] != cold:
                        continue
                    p, ok = m.col(g["channel"]), watched(m, g, gauges)
                    ref = ok & (m.t >= t0 - 6 * 3600) & (m.t < t0 - 600)
                    if ref.sum() < 60 or np.median(p[ref]) >= UHV:
                        continue
                    base = float(np.median(p[ref]))
                    during = ok & (m.t >= t0) & (m.t <= t1)
                    if not during.any():
                        continue
                    up = _runs(during & (p >= SEP_RATIO * base), m.t, gap=1, hold=SEP_HOLD)
                    rises.append({"gauge": g["channel"], "label": g["label"], "before": base,
                                  "max": float(p[during].max()), "last": float(np.median(p[during][-30:])),
                                  "rose": bool(up), "rose_at": float(m.t[up[0][0]]) if up else None})
                seg = states[hot][2][a:b + 1]
                hi = float(np.nanmax(seg)) if np.isfinite(seg).any() else float("nan")
                out.append({"kind": "separation", "key": "%s|%s>%s" % (v["valve"], hot, cold), "start": float(t0),
                            "end": float(t1), "open": bool(b >= len(m.t) - 2), "valve": v["name"], "hot": hot,
                            "cold": cold, "hot_pressure": hi, "rises": rises,
                            "peak": max([r["max"] / r["before"] for r in rises], default=float("nan"))})
    return out


def context(ep, m, gauges, valves, states, logbook=()):
    """Attach valve movements, closed valves holding pressure, logbook entries and a verdict to an episode."""
    vol = ep.get("cold") or next(g["volume"] for g in gauges if g["channel"] == ep["key"])
    s, e = ep["start"], ep["end"]
    i = int(np.searchsorted(m.t, s))
    i = min(i, len(m.t) - 1)
    moved, holding = [], []
    for v in valves:
        for tc, what in m.changes(v):
            if s - VALVE_BEFORE <= tc <= max(s + 600, min(e, s + 3600)):
                moved.append("%s %s %s" % (v["name"], what, when(tc)))
        other = v["b"] if v["a"] == vol else v["a"] if v["b"] == vol else None
        if other in states and m.closed(v)[i] and states[other][0][max(i - 30, 0):i + 30].any():
            holding.append("%s closed with %s %s" % (v["name"], other, operation(float(np.nanmax(states[other][2][max(i - 30, 0):i + 30])))))
    own = bool(states[vol][0][max(i - 60, 0):i + 60].any()) if vol in states else False
    pat = re.compile(KEYWORDS, re.I)                  # vacuum-related entries only, not every shift report
    logs = ["#%d %s (%s)" % (x["id"], x["title"][:70], when(x["t"])) for x in logbook
            if s - LOG_BEFORE <= x["t"] <= min(e, s + 86400) + LOG_AFTER
            and (x["section"].lower().startswith("vacuum") or pat.search(x["title"]))]
    if ep["kind"] == "separation":
        rose = [r for r in ep["rises"] if r["rose"]]
        verdict = ("PRESSURE ROSE ON THE VACUUM SIDE: possible leak through the closed valve" if rose
                   else "no rise on the vacuum side" if ep["rises"] else "no UHV gauge to judge the vacuum side")
    elif holding:
        verdict = "POSSIBLE LEAK THROUGH A CLOSED VALVE"
    elif own:
        verdict = "volume itself being vented or pumped down"
    elif moved:
        verdict = "follows a separation-valve movement"
    elif logs:
        verdict = "logbook activity at that time, no valve movement"
    else:
        verdict = "UNEXPLAINED: no valve movement, no logbook entry"
    ep.update(volume=vol, moved=moved, holding=holding, logs=logs[:6], verdict=verdict)
    return ep


def analyse(m, gauges, valves, logbook=(), since=None):
    states = volume_states(m, gauges)
    eps = []
    for g in gauges:
        eps += gauge_episodes(m, g, watched(m, g, gauges))
    eps += separation_episodes(m, gauges, valves, states)
    if since is not None:
        eps = [e for e in eps if e["start"] >= since]
    labels = {g["channel"]: "%s %s" % (g["volume"], g["label"]) for g in gauges}
    for e in eps:
        context(e, m, gauges, valves, states, logbook)
        e["label"] = labels.get(e["key"], e.get("valve", e["key"]))
    return sorted(eps, key=lambda e: e["start"])


def describe(e):
    dur = (e["end"] - e["start"]) / 3600
    span = "%s, %s" % (when(e["start"]), "still going" if e.get("open") else "%.1f h" % dur)
    if e["kind"] == "separation":
        out = ["%s closed, %s %s (up to %.3g mbar), %s under vacuum   [%s]"
               % (e["valve"], e["hot"], operation(e["hot_pressure"]), e["hot_pressure"], e["cold"], span)]
        for r in e["rises"]:
            out.append("      %s %-6s before %.2e   max %.2e (x%.2f)   last %.2e%s" % (
                e["cold"], r["label"], r["before"], r["max"], r["max"] / r["before"], r["last"],
                "   ROSE from %s" % when(r["rose_at"]) if r["rose"] else ""))
    else:
        out = ["%s (%s) = %.2e mbar at its highest, x%.1f its usual level of %.2e mbar   [%s]" % (
            e["label"], e["key"], e["peak"] * e["base"], e["peak"], e["base"], span)]
    out.append("      -> %s" % e["verdict"])
    for line in e["holding"] + e["moved"][:6]:
        out.append("      valve: %s" % line)
    for line in e["logs"]:
        out.append("      logbook: %s" % line)
    return "\n".join("  " + x for x in out)


def group(eps, window=3600):
    """Join gauge episodes with the same verdict that start within an hour of each other: one event seen
    by several gauges (a burst travelling along the tubes) is one item, gauges in order of arrival."""
    out = []
    for e in sorted(eps, key=lambda x: x["start"]):
        if out and e["verdict"] == out[-1][0]["verdict"] and e["start"] - out[-1][-1]["start"] <= window:
            out[-1].append(e)
        else:
            out.append([e])
    return out


def describe_group(g):
    if len(g) == 1:
        return describe(g[0])
    vols = list(dict.fromkeys(e["volume"] for e in g))
    out = ["%d gauges in %s rise together from %s" % (len(g), ", ".join(vols), when(g[0]["start"]))]
    for e in g:
        out.append("      %s  %-22s x%-5.1f for %.1f h" % (when(e["start"])[-5:], e["label"], e["peak"], (e["end"] - e["start"]) / 3600))
    out.append("      -> %s" % g[0]["verdict"])
    for line in list(dict.fromkeys(x for e in g for x in e["holding"] + e["moved"][:4])):
        out.append("      valve: %s" % line)
    for line in list(dict.fromkeys(x for e in g for x in e["logs"]))[:6]:
        out.append("      logbook: %s" % line)
    return "\n".join("  " + x for x in out)


TOLD, WORSE, ENDED = 1, 2, 4        # bits of episodes.notified: first mail, follow-up when worse, end of an episode told
WORSE_FACTOR = 10                   # x the usual level that counts as worse where the gauge has no DMS limit
LATE = 2 * 86400                    # a follow-up older than this is not mailed any more (it would come too late)


def dms_limits(folder="config"):
    """{gauge channel: its DMS upper limit (mbar)} from the status rules (pressure from the limit, DMS)."""
    from . import status
    try:
        rules = status.load_rules(str(pathlib.Path(folder) / "status_rules.csv"))
    except OSError:
        return {}
    return {r["channel"]: float(r["limit"]) for r in rules
            if r.get("category") == "Pressure" and r.get("rule") == "ge_max" and r.get("limit")}


def short(e):
    """Name of an episode for a subject: the gauge, or the valve of a separation episode."""
    return e["label"] if e["kind"] == "gauge" else "%s closed, %s" % (e.get("valve", e["key"]), e.get("cold", ""))


def subject_of(fresh):
    """'Pressure watch: TUBEW 1200W G21 rising x2.4, unexplained' for one item; the gauges named for more."""
    if len(fresh) == 1:
        e = fresh[0]
        rise = " rising x%.1f" % e["peak"] if e["kind"] == "gauge" else ""
        return "[SuAI] Pressure watch: %s%s, %s" % (short(e), rise, e["verdict"].split(":")[0].lower())
    names = list(dict.fromkeys(short(e) for e in fresh))
    return "[SuAI] Pressure watch: %d new items: %s" % (len(fresh), ", ".join(names[:4]) + (" and %d more" % (len(names) - 4) if len(names) > 4 else ""))


def follow_ups(con, eps, limits, now):
    """Mails [(subject, body, (kind, key, start), bit)] for gauge episodes already mailed: once when the gauge gets
    worse (crosses its DMS limit, or x WORSE_FACTOR its usual level without one), once when the episode ends.
    A gauge hovering at its limit is told once: the bit stays set for the episode."""
    out = []
    for e in eps:
        if e["kind"] != "gauge":
            continue
        row = con.execute("SELECT notified FROM episodes WHERE kind=? AND key=? AND start=?", (e["kind"], e["key"], e["start"])).fetchone()
        told = row[0] if row else 0
        if not told & TOLD:
            continue
        key, high = (e["kind"], e["key"], e["start"]), e["peak"] * e["base"]
        limit = limits.get(e["key"])
        worse = high >= limit if limit else e["peak"] >= WORSE_FACTOR
        days = (e["end"] - e["start"]) / 86400
        if worse and not told & WORSE and (e.get("open") or now - e["end"] < LATE):
            what = "above its DMS limit %.0e mbar" % limit if limit else "x%d its usual level" % WORSE_FACTOR
            out.append(("[SuAI] Pressure watch: %s WORSE: %.2e mbar, %s" % (e["label"], high, what),
                        "%s has risen further since the first mail (%s UTC): %.2e mbar at its highest, x%.1f its usual"
                        " level of %.2e mbar, %s; %.1f days since the start.\n\n%s\n" % (
                            e["label"], when(e["start"]), high, e["peak"], e["base"], what, days, describe(e)), key, WORSE))
        if not e.get("open") and not told & ENDED and now - e["end"] < LATE:
            out.append(("[SuAI] Pressure watch: %s back to its usual level" % e["label"],
                        "%s is back to its usual level of %.2e mbar at %s UTC, after %.1f days; at its highest %.2e mbar (x%.1f).\n\n%s\n" % (
                            e["label"], e["base"], when(e["end"]), days, high, e["peak"], describe(e)), key, ENDED))
    return out


def important(e):
    return e["verdict"].isupper() or e["verdict"].split(":")[0].isupper() or e["kind"] == "separation"


# ---------------------------------------------------------------- logbook
def local_to_utc(st, zone="Europe/Rome"):
    """Unix time of a logbook time, which is written in the local time of the site (winter or summer time)."""
    import datetime
    import zoneinfo
    return datetime.datetime(*st[:6], tzinfo=zoneinfo.ZoneInfo(zone)).timestamp()


COMMENTS_SINCE = 1798237656      # 25 Dec 2026 22:27 UTC: from then on the comments of the entries are kept too
COMMENTS_BACK = 40 * 86400


def logbook_entries(con, t0, t1, fetch=True):
    """Logbook entries between t0 and t1 (unix). Days are downloaded once (today and yesterday refreshed)."""
    if fetch:
        sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent / "tools"))
        import logbook as lb
        now = time.time()
        for d in range(int(t0 // 86400), int(min(t1, now) // 86400) + 1):
            day = time.strftime("%Y-%m-%d", time.gmtime(d * 86400))
            got = con.execute("SELECT fetched FROM logdays WHERE day=?", (day,)).fetchone()
            if got and (got[0] > (d + 2) * 86400 or now - got[0] < 3 * 3600) and not (
                    got[0] < COMMENTS_SINCE and now - d * 86400 < COMMENTS_BACK):
                continue                                      # (days read before the comments were kept are read once more)
            try:
                found = lb.entries(day, day)
            except Exception as exc:                          # the logbook being away must not stop the watch
                print("logbook not read for %s: %s" % (day, exc))
                continue
            for x in found:
                try:
                    tx = local_to_utc(time.strptime(x["when"].replace("·", "").replace("  ", " "), "%d %b %Y %H:%M"))
                except ValueError:
                    tx = d * 86400 + 43200 - 3600
                con.execute("INSERT OR REPLACE INTO logbook VALUES (?,?,?,?,?)",
                            (x["id"], tx, x["section"], x["title"], x["body"][:2000]))
            con.execute("INSERT OR REPLACE INTO logdays VALUES (?,?)", (day, now))
            con.commit()
            time.sleep(1)
    return [{"id": r[0], "t": r[1], "section": r[2], "title": r[3]} for r in
            con.execute("SELECT id, t, section, title FROM logbook WHERE t>=? AND t<=? ORDER BY t", (t0, t1))]


# ---------------------------------------------------------------- store and report
def save(con, eps):
    """Insert or update episodes; returns those never told before."""
    fresh = []
    for e in eps:
        row = con.execute("SELECT notified FROM episodes WHERE kind=? AND key=? AND start=?",
                          (e["kind"], e["key"], e["start"])).fetchone()
        info = json.dumps({k: v for k, v in e.items() if k not in ("kind", "key", "start", "end", "peak", "verdict")})
        if row is None:
            con.execute("INSERT INTO episodes VALUES (?,?,?,?,?,?,?,0)",
                        (e["kind"], e["key"], e["start"], e["end"], e["peak"], info, e["verdict"]))
            fresh.append(e)
        else:
            con.execute("UPDATE episodes SET end=?, peak=?, info=?, verdict=? WHERE kind=? AND key=? AND start=?",
                        (e["end"], e["peak"], info, e["verdict"], e["kind"], e["key"], e["start"]))
    con.commit()
    return fresh


def stored(con, t0):
    out = []
    for kind, key, start, end, peak, info, verdict in con.execute(
            "SELECT kind, key, start, end, peak, info, verdict FROM episodes WHERE end>=? ORDER BY start", (t0,)):
        e = json.loads(info)
        e.update(kind=kind, key=key, start=start, end=end, peak=peak, verdict=verdict)
        out.append(e)
    return out


def section(eps, days, full=False):
    sep = [e for e in eps if e["kind"] == "separation"]
    gau = [e for e in eps if e["kind"] == "gauge"]
    loud = [e for e in gau if important(e)]
    out = ["PRESSURE WATCH  (UHV gauges against separation valves and logbook, last %d days)" % days,
           "Closed valve with one side in air or at intermediate pressure: %d" % len(sep)]
    out += [describe(e) for e in sep]
    loud = group(loud)
    out.append("Pressure rises unexplained or behind a closed valve: %d" % len(loud))
    out += [describe_group(g) for g in loud]
    quiet = group([e for e in gau if not important(e)])
    if full:
        out.append("Pressure rises with a known context: %d" % len(quiet))
        out += [describe_group(g) for g in quiet]
    else:
        out.append("Pressure rises with a known context (valve movement, venting, logbook): %d, listed in the monthly report." % len(quiet))
    return "\n".join(out) + "\n"


def report_section(data, now, days, full):
    path = pathlib.Path(data) / "pressure.sqlite"
    if not path.exists():
        return ""
    con = sqlite3.connect(str(path), timeout=30)
    con.executescript(SCHEMA)
    return section(stored(con, now - days * 86400), int(days), full)


def run(args):
    from . import tuning
    tuning.apply_settings(args.data)                # thresholds changed on the Email rules page
    gauges, valves = load_config(args.config)
    names = channels(gauges, valves)
    now = time.time()
    r = Store(args.data).read_minutes(names, now - args.days * 86400, now)
    if not len(r["t"]):
        print("no data in the buffer")
        return
    m = Minutes(r["t"], names, r["mean"], r["min"], r["max"])
    con = sqlite3.connect(str(pathlib.Path(args.data) / "pressure.sqlite"), timeout=30)
    con.executescript(SCHEMA)
    eps = analyse(m, gauges, valves, since=m.t[0] + (BASE_HOURS + 1) * 3600)
    if eps and not args.no_logbook:
        log = logbook_entries(con, min(e["start"] for e in eps) - LOG_BEFORE, now)
        eps = analyse(m, gauges, valves, log, since=m.t[0] + (BASE_HOURS + 1) * 3600)
    fresh = [e for e in save(con, eps) if important(e) and now - e["start"] < 2 * 86400]
    print("%d episodes in the last %d days, %d new and worth a message" % (len(eps), args.days, len(fresh)))
    items = [describe(e) for e in fresh if e["kind"] == "separation"] + \
            [describe_group(g) for g in group([e for e in fresh if e["kind"] == "gauge"])]
    print("\n".join(items))
    if fresh and args.mail:
        from . import mailer
        body = "Pressure watch, %s UTC\n\n" % when(now) + "\n\n".join(items) + "\n"
        refused = mailer.send(mailer.load(args.mail), subject_of(fresh), body)
        print("mail accepted by the server" if not refused else "refused: %r" % (refused,))
    con.executemany("UPDATE episodes SET notified=notified|1 WHERE kind=? AND key=? AND start=?",
                    [(e["kind"], e["key"], e["start"]) for e in fresh])
    con.commit()
    for subject, body, key, bit in follow_ups(con, eps, dms_limits(args.config), now):   # worse, or over
        print(subject)
        if args.mail:
            from . import mailer
            mailer.send(mailer.load(args.mail), subject, body)
        con.execute("UPDATE episodes SET notified=notified|? WHERE kind=? AND key=? AND start=?", (bit,) + key)
        con.commit()


def replay(args):
    gauges, valves = load_config(args.config)
    m = from_archive(args.archive)
    log = []
    if args.logbook:
        con = sqlite3.connect(args.logbook, timeout=30)
        con.executescript(SCHEMA)
        log = logbook_entries(con, m.t[0], m.t[-1])
    eps = analyse(m, gauges, valves, log, since=m.t[0] + (BASE_HOURS + 1) * 3600)
    print("%s to %s: %d episodes" % (when(m.t[0]), when(m.t[-1]), len(eps)))
    print(section(eps, int((m.t[-1] - m.t[0]) / 86400), args.full), end="")


def main():
    p = argparse.ArgumentParser(prog="suai.pressurewatch")
    sub = p.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run")
    r.add_argument("--data", default="/var/lib/suai")
    r.add_argument("--days", type=int, default=10)
    r.add_argument("--mail")
    r.add_argument("--no-logbook", action="store_true")
    r.set_defaults(func=run)
    q = sub.add_parser("replay")
    q.add_argument("--archive", nargs="+", required=True)
    q.add_argument("--logbook", help="sqlite file caching the logbook; omit to replay without logbook")
    q.add_argument("--full", action="store_true")
    q.set_defaults(func=replay)
    for x in (r, q):
        x.add_argument("--config", default="config")
    a = p.parse_args()
    a.func(a)


if __name__ == "__main__":
    main()
