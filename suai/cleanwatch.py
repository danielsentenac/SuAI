"""Clean-room watch for the Central Building: door openings seen on the differential pressure, set against
the particle counters on the clean side.

A clean room is kept above the Main Hall pressure. When its door opens the overpressure collapses for the
time the door stays open. For every such dip the watch looks at the particle counters of that room during the
dip and the 12 minutes after (a counter gives one value every 6 minutes) and compares them with the hour
before. It also lists particle rises that come without any dip, and long losses of overpressure.

Run:  python3 -m suai.cleanwatch daily --data /var/lib/suai        (yesterday and today so far)
      python3 -m suai.cleanwatch show --data /var/lib/suai --hours 6
"""
import argparse
import calendar
import csv
import json
import pathlib
import re
import sqlite3
import sys
import time

import numpy as np

from .store import Store

KPA = 1000.0                     # channels are in kPa, everything here in Pa
HALL_SHARE = 0.5                 # share of the day the Main Hall is below outside before it is reported
MIN_LEVEL = 20.0                 # rooms held less than this above the hall have no door signature to look for
DROP, DROP_PA = 0.7, 15.0        # dip: overpressure below 70 % of its level and at least 15 Pa lower
LEVEL_MIN = 60                   # level = median of the previous hour
LONG = 10                        # minutes: a dip longer than this is a loss of overpressure, not a door passage
AFTER = 12 * 60                  # particle counters are read until 12 min after the dip
RISE, RISE_ABS = 3.0, 20         # particle rise: 3 x the hour before and at least 20 counts more
SIZES = (("UM03", "0.3"), ("UM05", "0.5"), ("UM1", "1"), ("UM5", "5"))

HALL = "VAC_DELTAP1_PRESSURE"     # Main Hall minus outside: should be positive
HALL_MIN = 600                   # minutes of data needed to judge a day
ITEM_BEFORE, ITEM_AFTER, ITEM_LEN = 15 * 60, 30 * 60, 2 * 3600   # window around a logbook time slot
LATER = 2                            # days after an event during which the logbook is still read for it

SCHEMA = """
CREATE TABLE IF NOT EXISTS logbook(id INTEGER PRIMARY KEY, t REAL, section TEXT, title TEXT, body TEXT);
CREATE TABLE IF NOT EXISTS logdays(day TEXT PRIMARY KEY, fetched REAL);
CREATE TABLE IF NOT EXISTS hall(day INTEGER PRIMARY KEY, median REAL, negative REAL, minutes INTEGER, pc4 REAL);
CREATE TABLE IF NOT EXISTS levels(day INTEGER, room TEXT, median REAL, PRIMARY KEY(day, room));
CREATE TABLE IF NOT EXISTS state(key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS events(room TEXT, kind TEXT, start REAL, end REAL, seconds REAL, level REAL, lowest REAL,
                                  particles TEXT, logbook TEXT DEFAULT '[]', PRIMARY KEY(room, kind, start));
"""


def load_rooms(path="config/cleanrooms.csv"):
    return list(csv.DictReader((l for l in open(path) if not l.startswith("#")), delimiter=";"))


def counter_channels(n):
    return ["VAC_PCOUNTERCB_PC%s_%s" % (n, s) for s, _ in SIZES] + ["VAC_PCOUNTERCB_PC%s_FLOW" % n]


def channels(rooms):
    out = []
    for r in rooms:
        out.append(r["deltap"])
        for n in r["counters"].split("+"):
            out += counter_channels(n)
    return out


def when(t):
    return time.strftime("%d %b %H:%M", time.gmtime(t))


def _runs(flag, t, gap=90):
    idx = np.flatnonzero(flag)
    if not len(idx):
        return []
    cut = np.flatnonzero(np.diff(t[idx]) > gap)
    return list(zip(np.r_[idx[0], idx[cut + 1]], np.r_[idx[cut], idx[-1]]))


def level(t, mean):
    """Usual overpressure at each minute: median of the previous hour (NaN until 20 min of data exist)."""
    out = np.full(len(t), np.nan)
    for i in range(len(t)):
        sel = (t >= t[i] - LEVEL_MIN * 60) & (t < t[i]) & np.isfinite(mean)
        if sel.sum() >= 20:
            out[i] = np.median(mean[sel])
    return out


def dips(t, mean, lo, size=None):
    """Door-like dips of one room from per-minute data (Pa). size is the trained depth in Pa from which a dip
    counts; without it the rule is 70 % of the level and 15 Pa, on rooms held at least 20 Pa above the hall.
    Returns dicts start, end, level, lowest, long."""
    lev = level(t, mean)
    with np.errstate(invalid="ignore"):
        low = (lev - lo > size) if size is not None else (lev >= MIN_LEVEL) & (lo < DROP * lev) & (lev - lo >= DROP_PA)
    out = []
    for a, b in _runs(low, t):
        out.append({"start": float(t[a]), "end": float(t[b] + 60), "level": float(lev[a]),
                    "lowest": float(np.nanmin(lo[a:b + 1])), "long": bool(b - a + 1 > LONG)})
    return out


def load_thresholds(path="config/cleanroom_thresholds.csv"):
    """Trained sizes (Pa) from which a dip or a peak counts, per sensor: {channel: (dip, peak)}."""
    if not pathlib.Path(path).exists():
        return {}
    from . import tuning
    rows = csv.DictReader((l for l in open(path) if not l.startswith("#")), delimiter=";")
    over = tuning.overlay(pathlib.Path(path).name)                  # sizes changed from what was learned
    val = lambda r, f: over[(r["sensor"], f)][0] if (r["sensor"], f) in over else float(r[f]) if r[f] else None
    return {r["sensor"]: (val(r, "dip_pa"), val(r, "peak_pa")) for r in rows}


def peaks(t, mean, lo, hi, dip=None, peak=None):
    """Significant excursions of the pressure from its level of the previous hour: dips (downwards, as a door
    opening makes) and peaks (upwards). dip and peak are the sizes in Pa from which each counts, normally the
    trained ones; without them the size is 15 Pa, 30 % of the level and 5 times the usual scatter.
    Returns dicts start, end, level, extreme, kind ("dip" or "peak")."""
    lev = level(t, mean)
    ok = np.isfinite(lev) & np.isfinite(mean)
    if ok.sum() < 30:
        return []
    scatter = 1.4826 * np.median(np.abs(mean[ok] - lev[ok]))
    default = np.maximum(np.maximum(DROP_PA, (1 - DROP) * np.abs(lev)), 5 * scatter)
    out = []
    for kind, dev, size in (("dip", lev - lo, dip), ("peak", hi - lev, peak)):
        with np.errstate(invalid="ignore"):
            flag = dev > (default if size is None else size)
        for a, b in _runs(flag, t):
            k = a + int(np.nanargmax(dev[a:b + 1]))
            out.append({"start": float(t[a]), "end": float(t[b] + 60), "level": float(lev[a]), "kind": kind,
                        "extreme": float(lev[k] - dev[k] if kind == "dip" else lev[k] + dev[k])})
    return sorted(out, key=lambda x: x["start"])


def particle_response(t, cols, t0, t1):
    """Counts of each size: largest value from t0 to t1 + 12 min against the median of the hour before t0.
    cols: {size label: per-minute array}. Returns {size: (before, peak)} for the sizes that rose."""
    out = {}
    before, during = (t >= t0 - 3600) & (t < t0 - 60), (t >= t0) & (t <= t1 + AFTER)
    for size, y in cols.items():
        b, d = y[before & np.isfinite(y)], y[during & np.isfinite(y)]
        if len(b) >= 10 and len(d):
            base, peak = float(np.median(b)), float(d.max())
            if peak >= RISE * max(base, 1.0) and peak - base >= RISE_ABS:
                out[size] = (base, peak)
    return out


def particle_rises(t, cols):
    """Rises of the counters on their own: (start, end, {size: (before, peak)}), judged on 0.5 um when present."""
    size = "0.5" if "0.5" in cols else next(iter(cols))
    y = cols[size]
    base = level(t, y)
    with np.errstate(invalid="ignore"):
        high = (y >= RISE * np.maximum(base, 1.0)) & (y - base >= RISE_ABS)
    return [(float(t[a]), float(t[b] + 60), {size: (float(base[a]), float(np.nanmax(y[a:b + 1])))})
            for a, b in _runs(high, t, gap=15 * 60)]


def seconds_open(store, channel, d, size=None):
    """Refine a dip with the full-rate data: seconds spent below the dip threshold."""
    t, _, v = store.read_raw([channel], d["start"] - 5, d["end"] + 5)
    if not len(t):
        return d["end"] - d["start"]
    p = v[:, 0] * KPA
    below = np.isfinite(p) & ((d["level"] - p > size) if size is not None else (p < DROP * d["level"]) & (d["level"] - p >= DROP_PA))
    step = float(np.median(np.diff(t))) if len(t) > 1 else 1.0
    return float(below.sum() * step)


# ---------------------------------------------------------------- logbook
def fetch_logbook(con, t0, t1):
    """Keep the public logbook of the days t0..t1 in the database (today and yesterday are read again)."""
    sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent / "tools"))
    import logbook as lb
    now = time.time()
    for d in range(int(t0 // 86400), int(min(t1, now) // 86400) + 1):
        day = time.strftime("%Y-%m-%d", time.gmtime(d * 86400))
        got = con.execute("SELECT fetched FROM logdays WHERE day=?", (day,)).fetchone()
        if got and (got[0] > (d + 2) * 86400 or now - got[0] < 3 * 3600):
            continue
        try:
            found = lb.entries(day, day)
        except Exception as exc:                              # the logbook being away must not stop the watch
            print("logbook not read for %s: %s" % (day, exc))
            continue
        for x in found:
            try:
                tx = calendar.timegm(time.strptime(x["when"].replace("·", "").replace("  ", " "), "%d %b %Y %H:%M"))
            except ValueError:
                tx = d * 86400 + 43200
            con.execute("INSERT OR REPLACE INTO logbook VALUES (?,?,?,?,?)",
                        (int(x["id"]), tx - 3600, x["section"], x["title"], x["body"]))   # local time -> UTC (winter)
        con.execute("INSERT OR REPLACE INTO logdays VALUES (?,?)", (day, now))
        con.commit()
        time.sleep(1)


CLOCK = re.compile(r"(?<![\d:])(\d{1,2}):(\d{2})(?!\d|:\d)(?:\s*(?:UTC)?\s*[-\u2013\u2014]\s*(\d{1,2}):(\d{2})(?!\d|:\d))?")


def report_items(entry):
    """Time slots of an operator report (times are UTC): dicts id, start, end (None if not given), text."""
    posted, body = entry["t"], entry["body"]
    day0 = posted // 86400 * 86400
    marks = list(CLOCK.finditer(body))
    out = []
    for k, m in enumerate(marks):
        start = day0 + int(m.group(1)) * 3600 + int(m.group(2)) * 60
        if start > posted + 2 * 3600:                         # a night shift is reported the next morning
            start -= 86400
        end = None
        if m.group(3):
            end = start - start % 86400 + int(m.group(3)) * 3600 + int(m.group(4)) * 60
            if end < start:
                end += 86400
        text = body[m.end():marks[k + 1].start() if k + 1 < len(marks) else len(body)].strip(" :-.")
        text = re.sub(r"^UTC\b[ :-]*", "", text)
        if len(text) > 8:
            out.append({"id": entry["id"], "start": float(start), "end": None if end is None else float(end), "text": text})
    return out


def logbook_items(con, t0, t1):
    rows = con.execute("SELECT id, t, section, title, body FROM logbook WHERE t>=? AND t<=? ORDER BY t", (t0 // 86400 * 86400, t1 + (LATER + 1) * 86400))
    items = []
    for i, t, section, title, body in rows:
        if "Operator Report" in title:
            items += report_items({"id": i, "t": t, "body": body})
        else:                                                 # any other entry: its title, at the time it was written
            items.append({"id": i, "start": float(t), "end": None, "text": title, "body": body or "", "entry": True})
    return items


def window(item):
    if item.get("entry"):                                     # written after the work: look at the 8 h before
        return item["start"] - 8 * 3600, item["start"]
    return item["start"] - ITEM_BEFORE, (item["end"] if item["end"] else item["start"] + ITEM_LEN) + ITEM_AFTER


def cite(item, n=110, day=False):
    span = time.strftime("%H:%M", time.gmtime(item["start"])) + (time.strftime("-%H:%M", time.gmtime(item["end"])) if item["end"] else "")
    if day:                                                   # a mention away from the event: say when
        span = time.strftime("%d %b ", time.gmtime(item["start"])).lstrip("0") + span + (" entry" if item.get("entry") else "")
    elif item.get("entry"):
        span = "entry"
    return "#%d %s %s" % (item["id"], span, item["text"][:n])


def cross_check(events, rooms, items):
    """Attach to each event the logbook slots that name its area at that time; return the slots that name an
    area, each with what the sensors saw: (room, item, events inside its window)."""
    words = {r["room"]: re.compile(r["logbook"], re.I) for r in rooms if r.get("logbook")}
    named = [(room, it) for it in items for room, rx in words.items() if rx.search(it["text"])]
    told = [(room, it) for it in items if it.get("entry") for room, rx in words.items()
            if not rx.search(it["text"]) and rx.search(it["body"])]            # the area is named in the text only
    for e in events:
        at = [it for room, it in named if room == e["room"] and window(it)[0] <= e["start"] <= window(it)[1]]
        e["logbook"] = [cite(it) for it in at]
        # the rest of that day and the LATER days after: work is often reported afterwards, or at another hour
        day0 = e["start"] // 86400 * 86400
        seen = set(id(it) for it in at)
        e["later"] = [cite(it, day=True) for room, it in named + told
                      if room == e["room"] and id(it) not in seen and day0 <= it["start"] < day0 + (LATER + 1) * 86400]
    return [(room, it, [e for e in events if e["room"] == room and window(it)[0] <= e["start"] <= window(it)[1]])
            for room, it in named if not it.get("entry")]


# ---------------------------------------------------------------- outside weather
# Wind shakes the hall-to-outside pressure (its swing within a minute follows the wind speed almost one to one)
# and, when strong, the clean rooms too; its direction sets the sign of the hall pressure. Vacuum logbook entry
# 253 (Aug 2026) relates the dust of the hall to the same wind.
WIND, WIND_DIR, TEMP = "ENV_METEO_WIND_SPD", "ENV_METEO_WIND_DIR", "ENV_METEO_TE"
HUMIDITY = (("ENV_METEO_HU", "central station"), ("ENV_METEO_WE_HU", "West End station"))   # the first that works is used
WIND_STRONG = 20.0                   # km/h, hourly mean: from here the clean-room sensors swing more than at rest
WIND_CLASSES = ((0, 10, "calm, below 10 km/h"), (10, 20, "10 to 20 km/h"), (20, 1000, "strong, 20 km/h and more"))
SECTORS = ("N", "NE", "E", "SE", "S", "SW", "W", "NW")


def sector(deg):
    return SECTORS[int(((deg + 22.5) % 360) // 45)]


def weather(store, t0, t1):
    """Per-minute wind speed (km/h), direction (degrees), temperature and relative humidity (%), or None when the
    store has none. Humidity comes from the central station; where that one is missing or reads 0 (sensor out),
    the West End station is used. hum_source names the station used most."""
    m = store.read_minutes([WIND, WIND_DIR, TEMP] + [c for c, _ in HUMIDITY], t0, t1)
    t = np.asarray(m["t"], float)
    if not len(t) or not np.isfinite(m["mean"][:, 0]).any():
        return None
    hum, used = np.full(len(t), np.nan), np.full(len(t), -1)
    for k, (c, _) in enumerate(HUMIDITY):
        y = m["mean"][:, 3 + k]
        take = np.isnan(hum) & np.isfinite(y) & (m["min"][:, 3 + k] > 0) & (y <= 100)     # a 0 within the minute: sensor out
        hum[take], used[take] = y[take], k
    source = HUMIDITY[int(np.bincount(used[used >= 0]).argmax())][1] if (used >= 0).any() else None
    return {"t": t, "wind": m["mean"][:, 0], "gust": m["max"][:, 0], "dir": m["mean"][:, 1], "temp": m["mean"][:, 2],
            "hum": hum, "hum_source": source}


def attach_wind(events, w):
    """Give each event the mean wind of the hour around it (km/h) and its direction; None when unknown."""
    for e in events:
        e["wind"] = e["wind_dir"] = None
        if w is not None:
            sel = (w["t"] >= e["start"] - 1800) & (w["t"] < e["start"] + 1800) & np.isfinite(w["wind"])
            if sel.sum() >= 20:
                e["wind"], e["wind_dir"] = float(np.mean(w["wind"][sel])), sector(float(np.median(w["dir"][sel])))


def wind_note(e):
    if e.get("wind") is None or e["wind"] < WIND_STRONG:
        return ""
    return " Strong wind at that time (%.0f km/h from %s): the pressure may have moved without a door." % (e["wind"], e["wind_dir"])


def hall_by_wind(t, mean, lo, hi, w):
    """How the hall-to-outside pressure (Pa) follows the wind in a period: rows per wind class and per direction
    (hours, median of the hourly mean pressure, median swing within a minute)."""
    if w is None or not len(t):
        return [], []
    _, i, j = np.intersect1d(t, w["t"], return_indices=True)
    hour = (t[i] // 3600).astype(int)
    rows = []
    for h in np.unique(hour):
        k = hour == h
        if k.sum() >= 30 and np.isfinite(mean[i][k]).sum() >= 30 and np.isfinite(w["wind"][j][k]).sum() >= 30:
            rows.append((np.nanmean(w["wind"][j][k]), np.nanmedian(w["dir"][j][k]), np.nanmean(mean[i][k]), np.nanmean((hi - lo)[i][k])))
    if not rows:
        return [], []
    r = np.array(rows)
    by_speed = [(label, int(sel.sum()), float(np.median(r[sel, 2])), float(np.median(r[sel, 3])))
                for a, b, label in WIND_CLASSES for sel in [(r[:, 0] >= a) & (r[:, 0] < b)] if sel.sum()]
    windy = r[r[:, 0] >= 10]
    sec = np.array([sector(x) for x in windy[:, 1]]) if len(windy) else np.array([])
    by_dir = [(name, int((sec == name).sum()), float(np.median(windy[sec == name, 2])), float(np.median(windy[sec == name, 3])))
              for name in SECTORS if (sec == name).sum() >= 3]
    return by_speed, by_dir


# ---------------------------------------------------------------- instrument status of the fixed counters
# The status is trusted from this time on: the acquisition sequence was updated on 14 Dec 2026 so that it reads
# 0 when the counter works and an error code when it does not. Before, it stayed latched on the last error.
STATUS_FROM = calendar.timegm((2026, 12, 14, 14, 30, 0))
INSTR_BITS = ((1, "Laser error"), (2, "PhotoAmp error"), (4, "Flow error"), (8, "Invalid configuration"),
              (16, "Invalid calibration"), (32, "Invalid FPGA"), (64, "FPGA error"))


def instr_text(v):
    return ", ".join(text for bit, text in INSTR_BITS if int(v) & bit) or "OK"


def load_counters(path="config/particle_counters.csv"):
    if not pathlib.Path(path).exists():
        return []
    return list(csv.DictReader((l for l in open(path) if not l.startswith("#")), delimiter=";"))


def counter_states(store, counters, t0, t1):
    """Instrument status of each fixed counter between t0 and t1 (not before STATUS_FROM), from the minute data.
    A minute counts when the status did not move within it: codes 1 to 127 are errors (bits, see INSTR_BITS),
    255 or a communication fault is "not connected"; other values are the station restarting and are left out.
    Returns dicts name, location, state (now: "OK", the error text, "not connected" or "no data"), since (start of
    the present state), errors [(start, end, text)], minutes (valid ones)."""
    t0 = max(t0, STATUS_FROM)
    out = []
    for c in counters:
        base = "VAC_PCOUNTER%s_PC%s_" % (c["station"], c["counter"])
        d = {"name": "%s PC%s" % (c["station"], c["counter"]), "location": c["location"], "state": "no data", "since": None, "errors": [], "minutes": 0}
        out.append(d)
        if t1 <= t0:
            continue
        m = store.read_minutes([base + "INSTRST", base + "COMST"], t0, t1)
        t = np.asarray(m["t"], float)
        if not len(t):
            continue
        lo, hi, com = m["min"][:, 0], m["max"][:, 0], m["max"][:, 1]
        text = np.full(len(t), None, object)
        with np.errstate(invalid="ignore"):
            steady = np.isfinite(lo) & (lo == hi)
            away = steady & ((lo == 255) | ((com == 1) & (m["min"][:, 1] == 1)))
            valid = steady & (lo >= 0) & (lo <= 127) & ~away
        for k in np.flatnonzero(valid):
            text[k] = instr_text(lo[k])
        text[away] = "not connected"
        keep = np.flatnonzero(valid | away)
        if not len(keep):
            continue
        d["minutes"] = len(keep)
        tk, xk = t[keep], text[keep]
        cut = np.r_[0, np.flatnonzero(xk[1:] != xk[:-1]) + 1, len(xk)]
        for a, b in zip(cut[:-1], cut[1:]):
            if xk[a] not in ("OK", "not connected") and b - a >= 3:           # an error held 3 minutes or more
                d["errors"].append((float(tk[a]), float(tk[b - 1] + 60), xk[a]))
        d["state"], d["since"] = xk[-1], float(tk[cut[-2]])
    return out


COUNTER_HOLD = 1800      # s: an instrument error held this long is mailed (checked by the status watch every 10 min)
COUNTER_EVERY = 600


def counter_alerts(store, con, counters, now):
    """Mails [(subject, body)] for the fixed counters whose instrument error has lasted COUNTER_HOLD, once per error
    (state kept in the state table, key pc:<counter>, "state|since"). A return to OK is recorded, not mailed: it is in
    the weekly report and in the next mail of the counter. 14 Dec 2026: a 6 h flow error of 1500W PC4 was never mailed
    by the daily check; 22 Dec its error and 23 Dec its return came 18 h late, in two mails."""
    out = []
    week = {d["name"]: d for d in counter_states(store, counters, now - 7 * 86400, now)}
    for d in counter_states(store, counters, now - 2 * 3600, now):
        if d["state"] in ("no data", "not connected"):           # a silent counter is mailed by the status watch
            continue
        key = "pc:" + d["name"]
        row = con.execute("SELECT value FROM state WHERE key=?", (key,)).fetchone()
        was = row[0].split("|")[0] if row else None
        if d["state"] == "OK":
            if was != "OK":
                con.execute("INSERT OR REPLACE INTO state VALUES (?,?)", (key, "OK|%r" % d["since"]))
                con.commit()
            continue
        if was == d["state"] or now - d["since"] < COUNTER_HOLD:
            continue
        con.execute("INSERT OR REPLACE INTO state VALUES (?,?)", (key, "%s|%r" % (d["state"], d["since"])))
        con.commit()
        out.append(counter_mail(store, d, week.get(d["name"], d), now))
    return out


def counter_mail(store, d, week, now):
    base = "VAC_PCOUNTER%s_PC%s_" % tuple(d["name"].replace(" PC", " ").split())
    lines = ["%s, %s: instrument status \"%s\" since %s UTC (%sINSTRST)." % (d["name"], d["location"], d["state"], when(d["since"]), base)]
    if "Flow" in d["state"]:
        m = store.read_minutes([base + "FLOW"], d["since"] - 86400, now)
        t, v = np.asarray(m["t"], float), np.asarray(m["mean"], float)[:, 0] if len(m["t"]) else np.array([])
        ok = np.isfinite(v) & (v > 0)
        before, during = v[ok & (t < d["since"])], v[ok & (t >= d["since"])]
        if len(before) and len(during) and abs(np.median(during) / np.median(before) - 1) < 0.02:
            lines.append("Its flow reading did not change (%.0f, as before the error): the flag may be the instrument's own "
                         "rather than a broken pumping path." % np.median(during))
        else:
            lines.append("A flow error usually means the pumping path to the instrument is broken.")
    errs = [e for e in week["errors"] if e[0] < d["since"] - 60]
    if errs:
        lines += ["", "Its earlier errors in the last 7 days (back to OK in between):"]
        lines += ["  %s to %s UTC  %s" % (when(a), when(b), x) for a, b, x in errs]
    lines += ["", "Its return to OK is not mailed: it is in the weekly report."]
    return "[SuAI] Particle counter %s (%s): %s" % (d["name"], d["location"], d["state"].upper()), "\n".join(lines) + "\n"


def counters_section(store, counters, t0, t1):
    """Report lines: the counters that are not OK now, and the errors of the period."""
    states = counter_states(store, counters, t0, t1)
    if not states or t1 <= STATUS_FROM:
        return ""
    out = ["PARTICLE COUNTERS, instrument status"]
    bad = [d for d in states if d["state"] not in ("OK", "no data", "not connected")]
    for d in bad:
        # an error already there when the status became trustworthy started earlier, at an unknown time
        since = "already at %s UTC, when the status became reliable" % when(d["since"]) if d["since"] < STATUS_FROM + 120 else "since %s UTC" % when(d["since"])
        out.append("  %-10s %-18s %s %s" % (d["name"], d["location"], d["state"].upper(), since))
    for d in states:
        if d["state"] in ("no data", "not connected"):
            out.append("  %-10s %-18s %s" % (d["name"], d["location"], d["state"]))
    for d in states:
        past = [e for e in d["errors"] if not (d in bad and e[1] >= t1 - 180)]
        for a, b, text in past[:5]:
            out.append("  %-10s %-18s %s for %d min from %s UTC" % (d["name"], d["location"], text, (b - a) / 60, when(a)))
    ok = sum(d["state"] == "OK" for d in states)
    out.append("  %d of %d counters OK now" % (ok, len(states)))
    return "\n".join(out) + "\n"


# ---------------------------------------------------------------- mobile counters
MOBILE_MIN = 60                      # minutes connected in a period from which a mobile counter counts as used
MOBILE_WORDS = re.compile(r"mobile (particle[ -]?)?counter|portable (particle[ -]?)?counter|particle[ -]?counter|\bMOB ?[123]\b|PCOUNTER ?MOB|\bmobile PC\b", re.I)


def load_mobile(path="config/mobile_counters.csv"):
    if not pathlib.Path(path).exists():
        return []
    return list(csv.DictReader((l for l in open(path) if not l.startswith("#")), delimiter=";"))


def mobile_status(store, mobile, t0, t1):
    """Per mobile counter: used (its station connected for at least MOBILE_MIN minutes, not counting the minutes
    when every station shows connected at once, which is the acquisition restarting), the minutes connected, the
    first and last time, and the mean 0.3 and 0.5 um counts while connected when those channels are known."""
    if not mobile:
        return []
    m = store.read_minutes([x["rack"] for x in mobile], t0, t1)
    t = np.asarray(m["t"], float)
    on = (m["max"] == 0) & (m["min"] == 0) if len(t) else np.zeros((0, len(mobile)), bool)
    if len(mobile) > 1 and len(t):
        on &= ~on.all(axis=1)[:, None]
    out = []
    for k, x in enumerate(mobile):
        sel = on[:, k] if len(t) else np.array([], bool)
        d = {"name": x["name"], "minutes": int(sel.sum()), "used": bool(sel.sum() >= MOBILE_MIN), "seen": bool(len(t) and np.isfinite(m["max"][:, k]).any()),
             "first": float(t[sel][0]) if sel.any() else None, "last": float(t[sel][-1]) if sel.any() else None, "um03": None, "um05": None}
        for key in ("um03", "um05"):
            if x.get(key) and sel.any():
                c = store.read_minutes([x[key]], t0, t1)
                y = c["mean"][:, 0][np.isin(np.asarray(c["t"], float), t[sel])]
                if np.isfinite(y).any():
                    d[key] = float(np.nanmean(y))
        out.append(d)
    return out


MOBILE_ONLY = re.compile(r"mobile (particle[ -]?)?counter|portable (particle[ -]?)?counter|\bMOB ?[123]\b|PCOUNTER ?MOB|\bmobile PC\b", re.I)


def mobile_mentions(items, t0, t1, words=MOBILE_WORDS):
    """Logbook slots and entries of the period that speak of a particle counter: the experts say there where a mobile one was put.
    With words=MOBILE_ONLY, only those that name a mobile counter: 'the 1500N particle counter' of an entry on a power
    cut is a fixed one (entry 70473, 25 Dec 2026, was told as a mobile counter used without being connected)."""
    out = []
    for it in items:
        if t0 <= it["start"] < t1 and words.search(it["text"] + " " + it.get("body", "")):
            hit = words.search(it["text"] + " " + it.get("body", ""))
            text = it["text"] + " " + it.get("body", "")
            out.append("#%d %s %s" % (it["id"], time.strftime("%d %b %H:%M", time.gmtime(it["start"])).lstrip("0"),
                                      " ".join(text[max(0, hit.start() - 80):hit.end() + 120].split())))
    return out


# ---------------------------------------------------------------- Main Hall against outside
def hall_days(t, mean, pc4):
    """Per UTC day: median of hall minus outside (Pa), share of the minutes below zero, median PC4 0.5 um."""
    out = []
    for d in np.unique(t // 86400):
        sel = (t // 86400 == d) & np.isfinite(mean)
        if sel.sum() >= HALL_MIN:
            c = pc4[sel & np.isfinite(pc4)]
            out.append({"day": int(d), "median": float(np.median(mean[sel])), "negative": float((mean[sel] < 0).mean()),
                        "minutes": int(sel.sum()), "pc4": float(np.median(c)) if len(c) else float("nan")})
    return out


def hall_line(h):
    return "%s  median %+4.0f Pa, below outside %3.0f %% of the time, Main Hall particles 0.5 um %s" % (
        time.strftime("%d %b", time.gmtime(h["day"] * 86400)), h["median"], 100 * h["negative"],
        "%.0f" % h["pc4"] if np.isfinite(h["pc4"]) else "-")


def hall_state(days):
    """'negative' when the last judged day has the hall below outside for more than half of it."""
    if not days:
        return None
    return "negative" if days[-1]["negative"] > HALL_SHARE else "positive"


def analyse(store, rooms, t0, t1, thresholds=None):
    """thresholds: {channel: (dip Pa, peak Pa)} as trained, see load_thresholds."""
    thresholds = thresholds or {}
    names = channels(rooms)
    m = store.read_minutes(names, t0 - 3600, t1)
    t = np.asarray(m["t"], float)
    events = []
    if not len(t):
        return events
    col = lambda name, key: m[key][:, names.index(name)]
    for r in rooms:
        mean, lo = col(r["deltap"], "mean") * KPA, col(r["deltap"], "min") * KPA
        counters = {}
        for n in r["counters"].split("+"):
            flow = col("VAC_PCOUNTERCB_PC%s_FLOW" % n, "mean")
            ok = np.isfinite(flow) & (flow > 1000)             # a counter without flow counts nothing
            counters[n] = {label: np.where(ok, col("VAC_PCOUNTERCB_PC%s_%s" % (n, s), "max"), np.nan) for s, label in SIZES}
        size = thresholds.get(r["deltap"], (None, None))[0]
        found = [] if r["deltap"] == HALL else [d for d in dips(t, mean, lo, size) if d["start"] >= t0]   # P1 is judged per day
        for d in found:
            d["seconds"] = seconds_open(store, r["deltap"], d, size)
            resp = {"PC" + n: particle_response(t, cols, d["start"], d["end"]) for n, cols in counters.items()}
            events.append({"room": r["room"], "kind": "loss of overpressure" if d["long"] else "door", **d,
                           "particles": {k: v for k, v in resp.items() if v}})
        for n, cols in counters.items():
            if r["deltap"] == HALL:                           # the hall is not a clean room: its counts go in the daily line
                break
            for a, b, rise in particle_rises(t, cols):
                if a >= t0 and not any(d["start"] - 120 <= a <= d["end"] + AFTER for d in found):
                    events.append({"room": r["room"], "kind": "particles alone", "start": a, "end": b, "seconds": b - a,
                                   "level": float("nan"), "lowest": float("nan"), "particles": {"PC" + n: rise}})
    return sorted(events, key=lambda e: e["start"])


STEP, STEP_PA = 0.3, 15.0        # a daily level that moves by 30 % and 15 Pa from one day to the next is a change


def room_levels(store, rooms, t0, t1):
    """Daily median overpressure of each room: list of (day, room, Pa)."""
    names = [r["deltap"] for r in rooms if r["deltap"] != HALL]
    m = store.read_minutes(names, t0, t1)
    t = np.asarray(m["t"], float)
    out = []
    for d in (np.unique(t // 86400) if len(t) else []):
        for k, r in enumerate(x for x in rooms if x["deltap"] != HALL):
            y = m["mean"][t // 86400 == d, k] * KPA
            if np.isfinite(y).sum() >= HALL_MIN:
                out.append((int(d), r["room"], float(np.nanmedian(y))))
    return out


def pa(v):
    """A pressure difference: one decimal below 1 Pa, so that -0.3 Pa is not written -0 Pa."""
    return "%+.1f Pa" % v if abs(v) < 1 else "%+.0f Pa" % v


def day_ranges(days):
    """Days (day numbers since the epoch) as '12 Dec, 14-17 Dec'."""
    out, days = [], sorted(set(days))
    d = lambda x: time.strftime("%d %b", time.gmtime(x * 86400)).lstrip("0")
    i = 0
    while i < len(days):
        j = i
        while j + 1 < len(days) and days[j + 1] == days[j] + 1:
            j += 1
        out.append(d(days[i]) if i == j else "%s-%s" % (d(days[i]).split()[0], d(days[j])))
        i = j + 1
    return ", ".join(out)


def low_days(levels, room):
    """Days whose daily median of the room was below MIN_LEVEL, and the number of days with a median."""
    mine = [(day, v) for day, r, v in levels if r == room]
    return [day for day, v in mine if v < MIN_LEVEL], len(mine)


def dates(events, most=5):
    """When the events happened: all of them up to `most`, otherwise the first and the last."""
    t = sorted(e["start"] for e in events)
    if not t:
        return ""
    if len(t) <= most:
        return " (%s UTC)" % ", ".join(when(x).lstrip("0") for x in t)
    return " (first %s, last %s UTC)" % (when(t[0]).lstrip("0"), when(t[-1]).lstrip("0"))


def level_changes(levels):
    """Day-to-day changes of the room levels: (day, room, before, after)."""
    out, last = [], {}
    for day, room, v in sorted(levels):
        if room in last and abs(v - last[room]) >= STEP_PA and abs(v - last[room]) >= STEP * max(abs(last[room]), abs(v)):
            out.append((day, room, last[room], v))
        last[room] = v
    return out


def hall_from_store(store, t0, t1):
    names = [HALL, "VAC_PCOUNTERCB_PC4_UM05"]
    m = store.read_minutes(names, t0, t1)
    t = np.asarray(m["t"], float)
    return hall_days(t, m["mean"][:, 0] * KPA, m["max"][:, 1]) if len(t) else []


def _particles(p):
    return "; ".join("%s %s" % (pc, ", ".join("%s um %d -> %d" % (s, b, k) for s, (b, k) in sizes.items()))
                     for pc, sizes in p.items())


def describe(e):
    log = ("   logbook: " + " | ".join(e["logbook"][:2]) if e.get("logbook")
           else "   logbook, not at that time: " + " | ".join(e["later"][:2]) if e.get("later")
           else "   no logbook mention of this area that day or the %d days after" % LATER)
    if e.get("wind") is not None and e["wind"] >= WIND_STRONG:
        log += "   STRONG WIND %.0f km/h %s" % (e["wind"], e["wind_dir"])
    room = e["room"].split(" (PC6")[0]
    if e["kind"] == "particles alone":
        return "%s  %-26s particles rise with no pressure dip: %s%s" % (when(e["start"]), room, _particles(e["particles"]), log)
    tail = "PARTICLES ROSE: " + _particles(e["particles"]) if e["particles"] else "no particle rise"
    return "%s  %-26s %-21s %4.0f s  %4.0f -> %4.0f Pa   %s%s" % (
        when(e["start"]), room, e["kind"], e["seconds"], e["level"], e["lowest"], tail, log)


def _short(particles):
    """One figure per counter: the 0.5 um rise when there is one, else the first size that rose."""
    out = []
    for pc, sizes in particles.items():
        size = "0.5" if "0.5" in sizes else next(iter(sizes))
        out.append("%s %s \u00b5m %d \u2192 %s" % (pc, size, sizes[size][0], "{:,.0f}".format(sizes[size][1])))
    return ", ".join(out)


def _log(e):
    """What the logbook says about an event: at that time, else later that day or in the LATER days after."""
    if e.get("logbook"):
        return " Logbook at that time: %s\u2026" % e["logbook"][0].rstrip()
    if e.get("later"):
        return " Nothing in the logbook at that time; the area is named in: %s\u2026" % " | ".join(x.rstrip() for x in e["later"][:2])
    return " No logbook mention of the area that day or the %d days after." % LATER


def anomalies(events, hall, levels, rooms):
    """The period in one sorted list: (severity, time, text), severity 1 first, then by time.
    1: a pressure that is not where it should be, or lost with particles getting in.
    2: a door opening followed by particles, or an overpressure lost without particles.
    3: particles rising with no pressure dip, summed per room."""
    out = []
    name = lambda room: room.split(" (PC6")[0]
    neg = [h for h in hall if h["negative"] > 0.5]
    if neg:
        out.append((1, neg[0]["day"] * 86400.0, "Main Hall below outside pressure on %d of %d days (daily medians %+.0f to %+.0f Pa). It should be above; air conditioning to check."
                    % (len(neg), len(hall), min(h["median"] for h in neg), max(h["median"] for h in neg))))
    latest = {}
    for day, room, v in sorted(levels):
        latest[room] = (day, v)
    for r in rooms:
        if r["deltap"] != HALL and r["room"] in latest and latest[r["room"]][1] < MIN_LEVEL:
            low, n = low_days(levels, r["room"])
            out.append((1, latest[r["room"]][0] * 86400.0, "%s has no overpressure: %s against the Main Hall on the last day (daily median); "
                        "below %+.0f Pa on %d of %d days: %s. It should be above."
                        % (name(r["room"]), pa(latest[r["room"]][1]), MIN_LEVEL, len(low), n, day_ranges(low))))
    for day, room, a, b in level_changes(levels):
        out.append((1, day * 86400.0, "%s: overpressure changed from %+.0f to %+.0f Pa on %s (daily median)."
                    % (name(room), a, b, time.strftime("%d %b", time.gmtime(day * 86400)).lstrip("0"))))
    alone = {}
    for e in events:
        log = _log(e)
        stamp = when(e["start"]).lstrip("0")
        if e["kind"] == "particles alone":
            alone.setdefault(e["room"], []).append(e)
        elif e["kind"] == "loss of overpressure":
            text = "%s UTC, %s: overpressure lost for %.0f min (%+.0f \u2192 %+.0f Pa)" % (stamp, name(e["room"]), e["seconds"] / 60, e["level"], e["lowest"])
            out.append((1, e["start"], text + "; particles rose: " + _short(e["particles"]) + "." + log + wind_note(e)) if e["particles"]
                       else (3 if wind_note(e) else 2, e["start"], text + ", no particle rise." + log + wind_note(e)))
        elif e["particles"]:
            out.append((2, e["start"], "%s UTC, %s: door opening (%+.0f \u2192 %+.0f Pa) followed by particles: %s.%s"
                        % (stamp, name(e["room"]), e["level"], e["lowest"], _short(e["particles"]), log + wind_note(e))))
    for room, ev in alone.items():
        top = max(ev, key=lambda e: max(v[1] for sizes in e["particles"].values() for v in sizes.values()))
        out.append((3, ev[0]["start"], "%s: %d particle rises with no pressure dip, %d of them with a logbook mention of the area that day or the %d days after; the largest on %s UTC (%s).%s"
                    % (name(room), len(ev), sum(bool(e.get("logbook") or e.get("later")) for e in ev), LATER,
                       when(top["start"]).lstrip("0"), _short(top["particles"]),
                       _log(top) if top.get("logbook") or top.get("later") else "")))     # "no mention" is already said by the count
    return sorted(out, key=lambda x: (x[0], x[1]))


def save(con, events):
    for e in events:
        con.execute("INSERT OR REPLACE INTO events VALUES (?,?,?,?,?,?,?,?,?)",
                    (e["room"], e["kind"], e["start"], e["end"], e["seconds"], e["level"], e["lowest"],
                     json.dumps(e["particles"]), json.dumps(e.get("logbook", []) + ["later: " + x for x in e.get("later", [])])))
    con.commit()


def save_hall(con, days):
    for h in days:
        con.execute("INSERT OR REPLACE INTO hall VALUES (?,?,?,?,?)", (h["day"], h["median"], h["negative"], h["minutes"], h["pc4"]))
    con.commit()


def stored_hall(con, t0):
    return [dict(day=r[0], median=r[1], negative=r[2], minutes=r[3], pc4=float("nan") if r[4] is None else r[4])
            for r in con.execute("SELECT * FROM hall WHERE day>=? ORDER BY day", (int(t0 // 86400),))]


def stored(con, t0):
    out = []
    for r in con.execute("SELECT * FROM events WHERE start>=? ORDER BY start", (t0,)):
        log = json.loads(r[8])
        out.append(dict(room=r[0], kind=r[1], start=r[2], end=r[3], seconds=r[4], level=r[5], lowest=r[6], particles=json.loads(r[7]),
                        logbook=[x for x in log if not x.startswith("later: ")], later=[x[7:] for x in log if x.startswith("later: ")]))
    return out


def recheck(con, rooms, now, logbook=True):
    """Read the logbook again for the events of the last LATER days: reports written after an event are found here."""
    t0 = (now // 86400 - LATER - 1) * 86400
    if logbook:
        fetch_logbook(con, t0, now)
    events = stored(con, t0)
    cross_check(events, rooms, logbook_items(con, t0, now))
    save(con, events)
    return events


def section(events, rooms, days, full=False, hall=(), slots=(), levels=()):
    out = ["CLEAN ROOMS, CENTRAL BUILDING  (door openings seen on the differential pressure, last %d days)" % days]
    if hall:
        neg = [h for h in hall if h["negative"] > 0.5]
        last = hall[-1]
        out.append("  Main Hall against outside (should be positive): %s; %s = %+.0f Pa, median of %s" % (
            "HALL BELOW OUTSIDE PRESSURE on %d of %d days, air conditioning to check" % (len(neg), len(hall)) if neg
            else "positive on all %d days" % len(hall), HALL, last["median"], time.strftime("%d %b", time.gmtime(last["day"] * 86400))))
        for h in (hall if full else hall[-7:]):
            out.append("    " + hall_line(h))
    latest = {room: v for day, room, v in sorted(levels)}
    for day, room, a, b in level_changes(levels):
        out.append("  OVERPRESSURE CHANGED  %s  %s: %+.0f -> %+.0f Pa (daily median)" % (
            time.strftime("%d %b", time.gmtime(day * 86400)), room.split(" (PC6")[0], a, b))
    for r in rooms:
        if r["deltap"] == HALL:
            continue
        if r["room"] in latest and latest[r["room"]] < MIN_LEVEL:
            low, n = low_days(levels, r["room"])
            out.append("  %-26s NO OVERPRESSURE: %s = %s against the Main Hall, daily median of the last day (it should be above "
                       "%+.0f Pa); below on %d of %d days: %s"
                       % (r["room"].split(" (PC6")[0], r["deltap"], pa(latest[r["room"]]), MIN_LEVEL, len(low), n, day_ranges(low)))
        ev = [e for e in events if e["room"] == r["room"]]
        doors = [e for e in ev if e["kind"] == "door"]
        dirty = [e for e in doors if e["particles"]]
        losses = [e for e in ev if e["kind"] == "loss of overpressure"]
        alone = [e for e in ev if e["kind"] == "particles alone"]
        out.append("  %-26s %3d door openings, %.0f min open in all%s, %d followed by a particle rise; "
                   "%d losses of overpressure%s; %d particle rises without a dip%s"
                   % (r["room"].split(" (PC6")[0], len(doors), sum(e["seconds"] for e in doors) / 60, dates(doors), len(dirty),
                      len(losses), dates(losses), len(alone), dates(alone)))
    if slots:
        out.append("  Interventions announced in the logbook, and what the sensors saw then:")
        for room, it, seen in slots:
            doors = [e for e in seen if e["kind"] != "particles alone"]
            dirty = [e for e in seen if e["particles"]]
            hall_room = any(r["room"] == room and r["deltap"] == HALL for r in rooms)
            out.append("    %s  %-22s %s%s" % (time.strftime("%d %b", time.gmtime(it["start"])),
                       "Air conditioning" if hall_room else room.split(" (")[0][:22], cite(it, 90),
                       "" if hall_room else "  ->  " + ("%d pressure dips, %d particle rises" % (len(doors), len(dirty)) if seen else "nothing seen")))
    loud = [e for e in events if e["kind"] != "particles alone" and (e["particles"] or e["kind"] == "loss of overpressure")]
    for e in loud:                          # events with a consequence; the others are in the counts above
        out.append("    " + describe(e))
    if full:                                # the month: particle rises without a pressure dip, per laboratory and day
        alone = {}
        for e in events:
            if e["kind"] == "particles alone":
                alone.setdefault((e["room"].split(" (PC6")[0], time.strftime("%d %b", time.gmtime(e["start"]))), []).append(e)
        if alone:
            out.append("  Particle rises without a pressure dip (no door seen), per laboratory and day:")
            for room in dict.fromkeys(r for r, _ in alone):
                out.append("    %-26s %s" % (room, ", ".join("%s: %d" % (d, len(v)) for (r, d), v in alone.items() if r == room)))
    return "\n".join(out) + "\n"


def report_section(data, now, days, full, config="config/cleanrooms.csv"):
    path = pathlib.Path(data) / "cleanroom.sqlite"
    if not path.exists() or not pathlib.Path(config).exists():
        return ""
    con = open_db(path)
    rooms, events = load_rooms(config), stored(con, now - days * 86400)
    slots = cross_check(events, rooms, logbook_items(con, now - days * 86400, now))
    levels = con.execute("SELECT day, room, median FROM levels WHERE day>=?", (int((now - (days + 1) * 86400) // 86400),)).fetchall()
    return section(events, rooms, int(days), full, stored_hall(con, now - days * 86400), slots, levels)


BUILDINGS = (("CB", "Central Building"), ("NE", "North End building"), ("1500W", "West arm 1500 m building"), ("WE", "West End building"))
# The rack of each building runs the programme of its control module (M3): every M3_TIMEINTER s it starts all its
# counters together for M3_ACQTIME s (M3_PUMPST 1, the counters in Sampling, ST 6), and the counts are held in between.
# The settings of the single counters (sampling, holding, cycles) are overridden by the rack. So the acquisitions are
# planned at the level of the rack, and each counter is judged on the cycles the rack actually ran.
NOT_ANSWERING = 255                  # value of the M3 registers when the control module does not answer


def rack_cycles(t, pump_min, pump_max):
    """Acquisitions the rack ran: runs of minutes with its pump on (M3_PUMPST 1), joined across a one-minute gap.
    Returns [(start, end)]."""
    with np.errstate(invalid="ignore"):
        on = np.isfinite(pump_min) & (pump_min == 1) & (pump_max < NOT_ANSWERING)
    out = []
    for k in np.flatnonzero(on):
        if out and t[k] - out[-1][1] <= 60:
            out[-1][1] = t[k] + 60
        else:
            out.append([float(t[k]), float(t[k]) + 60])
    return [tuple(x) for x in out]


def held(acq, inter):
    """The programme minute by minute: valid readings (not 0, not the not-answering value) carried forward over the
    minutes without one, and the first one backward. NaN where none is known."""
    with np.errstate(invalid="ignore"):
        ok = np.isfinite(acq) & np.isfinite(inter) & (acq > 0) & (inter > 0) & (acq != NOT_ANSWERING) & (inter != NOT_ANSWERING)
    if not ok.any():
        return np.full(len(acq), np.nan), np.full(len(acq), np.nan)
    idx = np.where(ok, np.arange(len(acq)), -1)
    idx = np.maximum.accumulate(idx)
    idx[idx < 0] = np.flatnonzero(ok)[0]
    return acq[idx].astype(float), inter[idx].astype(float)


def planned_cycles(acq, inter, known=None):
    """Acquisitions the programme asks for over the minutes where the rack is known: one every ACQTIME + TIMEINTER s."""
    a, i = held(acq, inter)
    ok = np.isfinite(a) & (np.ones(len(a), bool) if known is None else known)
    return float((60.0 / (a[ok] + i[ok])).sum())


def programme_values(acq, inter):
    """[(acq, interval between starts)], the most used first."""
    with np.errstate(invalid="ignore"):
        ok = np.isfinite(acq) & np.isfinite(inter) & (acq > 0) & (inter > 0) & (acq != NOT_ANSWERING) & (inter != NOT_ANSWERING)
    pairs = [(int(a), int(a + i)) for a, i in zip(acq[ok], inter[ok])]
    return sorted(set(pairs), key=lambda v: -pairs.count(v))


def counter_cycles(cycles, t, st_max, instr_min):
    """How a counter followed the cycles of its rack: (good, with an error, missed, minutes in Sampling outside them).
    An error is any instrument error (INSTRST 1 to 127: laser, photo-amplifier, flow, configuration, calibration, FPGA)."""
    with np.errstate(invalid="ignore"):
        samp = np.isfinite(st_max) & (st_max == 6)
    inside = np.zeros(len(t), bool)
    good = bad = missed = 0
    for a, b in cycles:
        w = (t >= a - 60) & (t < b + 60)
        inside |= w
        if (samp & w).any():
            e = instr_min[samp & w]
            e = e[np.isfinite(e)].astype(int)
            judged = a >= STATUS_FROM                               # the status is not reliable before
            bad, good = (bad + 1, good) if judged and len(e) and ((e > 0) & (e < 128)).any() else (bad, good + 1)
        else:
            missed += 1
    return good, bad, missed, int((samp & ~inside).sum())


def rack_state(store, code, pcs, t0, t1):
    """Programme, planned and run acquisitions of a rack, and how each of its counters followed them.
    Returns {programme, planned, cycles, silent (min not answering), silent_from, values, counters: {n: (good, bad, missed, extra)}}."""
    m3 = ["VAC_PCOUNTER%s_M3_%s" % (code, x) for x in ("ACQTIME", "TIMEINTER", "PUMPST")]
    per = ["VAC_PCOUNTER%s_PC%s_%s" % (code, n, x) for n in pcs for x in ("ST", "INSTRST")]
    m = store.read_minutes(m3 + per, t0, t1)
    t = np.asarray(m["t"], float)
    if not len(t):
        return None
    acq, inter, pmin, pmax = m["max"][:, 0], m["max"][:, 1], m["min"][:, 2], m["max"][:, 2]
    with np.errstate(invalid="ignore"):
        silent = np.isfinite(pmax) & (pmax >= NOT_ANSWERING)
    cycles = rack_cycles(t, pmin, pmax)
    values = programme_values(acq, inter)
    out = {"programme": values[0] if values else None, "values": values, "planned": planned_cycles(acq, inter, np.isfinite(pmax)), "cycles": cycles,
           "silent": int(silent.sum()), "silent_from": float(t[silent][0]) if silent.any() else None,
           "known": bool(np.isfinite(pmax).any()), "counters": {}}
    for k, n in enumerate(pcs):
        st, instr = m["max"][:, len(m3) + 2 * k], m["min"][:, len(m3) + 2 * k + 1]
        out["counters"][n] = counter_cycles(cycles, t, st, instr) if np.isfinite(st).any() else None
    return out


def every(v):
    """(acq, interval between starts) as '120 s every 62 min'."""
    return "%d s every %d min" % (v[0], round(v[1] / 60.0))


def rack_line(title, r):
    """One line for a rack: programme, acquisitions planned and run, interruptions."""
    if r is None or not r["known"]:
        return "%s rack: no data from its control module" % title
    prog = every(r["programme"]) if r["programme"] else "no programme"
    run, plan = len(r["cycles"]), r["planned"]
    out = "%s rack: programme %s; %.0f acquisitions planned, %d run" % (title, prog, plan, run)
    if plan >= 1:
        out += " (%.0f %%)%s" % (min(100.0, 100.0 * run / plan), "" if run >= 0.95 * plan else "  NOT AS PLANNED")
    notes = []
    if r["silent"]:
        notes.append("control module not answering for %d min from %s UTC" % (r["silent"], when(r["silent_from"])))
    if len(r["values"]) > 1:
        notes.append("programme changed (%s)" % ", ".join(every(v) for v in r["values"][:3]))
    return out + ("; " + "; ".join(notes) if notes else "")


def follow_text(c, run):
    """What a counter did with the cycles of its rack, for the status column."""
    if c is None:
        return "", "no status"
    good, bad, missed, extra = c
    notes = []
    if bad:
        notes.append("%d with an instrument error" % bad)
    if missed:
        notes.append("not sampling in %d rack cycle%s" % (missed, "s" if missed > 1 else ""))
    if extra > 30:
        notes.append("in Sampling %d min outside the rack cycles" % extra)
    return "%d/%d" % (good, run), "; ".join(notes)


def buildings_section(data, now, days, config="config/particle_counters.csv", mobile="config/mobile_counters.csv"):
    """Particle counters rack by rack: the programme of the rack, its acquisitions planned and run, then each of its
    counters: the rack cycles it followed, mean and highest counts of the period, instrument status."""
    counters = load_counters(config)
    if not counters:
        return ""
    store, t0 = Store(data), now - days * 86400
    states = {d["name"]: d for d in counter_states(store, counters, t0, now)}
    out = []
    for code, title in BUILDINGS:
        mine = [c for c in counters if c["station"] == code]
        if not mine:
            continue
        r = rack_state(store, code, [c["counter"] for c in mine], t0, now)
        out.append(rack_line(title, r) + ("" if code == "CB" else "  (no differential-pressure sensor in this building)"))
        out.append("  %-6s %-18s %9s %12s %12s %12s   %s" % ("", "", "followed", "0.3 um mean", "0.5 um mean", "0.5 um max", "status"))
        for c in mine:
            base = "VAC_PCOUNTER%s_PC%s_" % (c["station"], c["counter"])
            m = store.read_minutes([base + "UM03", base + "UM05", base + "FLOW"], t0, now)
            with np.errstate(invalid="ignore"):
                ok = (m["mean"][:, 2] > 1000) if len(m["t"]) else np.array([], bool)
            d = states["%s PC%s" % (c["station"], c["counter"])]
            status = d["state"] if d["state"] in ("OK", "no data", "not connected") else d["state"].upper()
            if d["errors"]:
                status += "; errors in the period: " + ", ".join("%s %d min from %s" % (x, (b - a) / 60, when(a)) for a, b, x in d["errors"][:3])
            if now <= STATUS_FROM or d["state"] == "no data" and ok.sum():
                status = "status not judged before %s" % when(STATUS_FROM)
            followed, notes = follow_text(r["counters"].get(c["counter"]) if r else None, len(r["cycles"]) if r else 0)
            status += ("; " + notes) if notes else ""
            if ok.sum() < 10:
                out.append("  %-6s %-18s %9s %12s %12s %12s   %s" % ("PC" + c["counter"], c["location"], followed, "no data", "", "", status))
            else:
                out.append("  %-6s %-18s %9s %12s %12s %12s   %s" % (
                    "PC" + c["counter"], c["location"], followed, "{:,.0f}".format(np.nanmean(m["mean"][ok, 0])), "{:,.0f}".format(np.nanmean(m["mean"][ok, 1])),
                    "{:,.0f}".format(np.nanmax(m["max"][ok, 1])), status))
    mob = mobile_status(store, load_mobile(mobile), t0, now)
    if mob:
        out.append("Mobile counter racks: " + "; ".join("%s %s" % (d["name"], "connected %d min, %s to %s UTC" % (d["minutes"], when(d["first"]), when(d["last"]))
                                                               if d["used"] else "not used" if d["seen"] else "no data") for d in mob))
    out.append("Followed: the cycles of its rack in which the counter sampled without error, against those the rack ran. "
               "The rack starts all its counters together; counts are per size channel, not cumulative, and held between cycles.")
    return "\n".join(out) + "\n"


def open_db(path):
    con = sqlite3.connect(str(path), timeout=30)
    con.executescript(SCHEMA)
    if "logbook" not in [r[1] for r in con.execute("PRAGMA table_info(events)")]:
        con.execute("ALTER TABLE events ADD COLUMN logbook TEXT DEFAULT '[]'")
    return con


def run(store, con, rooms, t0, t1, logbook=True, thresholds=None):
    events = analyse(store, rooms, t0, t1, thresholds)
    attach_wind(events, weather(store, t0 - 3600, t1))           # strong wind moves the pressures without a door
    if logbook:
        fetch_logbook(con, t0, t1 + LATER * 86400)
    slots = cross_check(events, rooms, logbook_items(con, t0, t1))
    hall = hall_from_store(store, t0, t1)
    return events, hall, slots, room_levels(store, rooms, t0, t1)


def daily(args):
    from . import tuning
    tuning.apply_settings(args.data)                # thresholds changed on the Email rules page
    rooms = load_rooms(args.config)
    now = time.time()
    t0 = (now // 86400 - args.days) * 86400
    con = open_db(pathlib.Path(args.data) / "cleanroom.sqlite")
    events, hall, slots, levels = run(Store(args.data), con, rooms, t0, now, not args.no_logbook, load_thresholds(pathlib.Path(args.config).with_name("cleanroom_thresholds.csv")))
    hall = [h for h in hall if h["day"] < now // 86400]        # only finished days are judged
    save(con, events)
    recheck(con, rooms, now, not args.no_logbook)
    save_hall(con, hall)
    levels = [x for x in levels if x[0] < now // 86400]
    con.executemany("INSERT OR REPLACE INTO levels VALUES (?,?,?)", levels)
    con.commit()
    levels = con.execute("SELECT day, room, median FROM levels WHERE day>=?", (int(t0 // 86400) - 1,)).fetchall()
    print(section(events, rooms, args.days, True, hall, slots, levels), end="")
    # instrument status of the fixed particle counters: in the report; mailed by the status watch (counter_alerts)
    counters = load_counters(pathlib.Path(args.config).with_name("particle_counters.csv"))
    print(counters_section(Store(args.data), counters, t0, now), end="")
    # a clean room that is no longer above the Main Hall pressure
    latest = {}
    for day, room, v in sorted(levels):
        latest[room] = (day, v)
    for room, (day, v) in latest.items():
        key, now_state = "low:" + room, "low" if v < MIN_LEVEL else "ok"
        was = con.execute("SELECT value FROM state WHERE key=?", (key,)).fetchone()
        if was is None or was[0] != now_state:
            con.execute("INSERT OR REPLACE INTO state VALUES (?,?)", (key, now_state))
            con.commit()
            if args.mail and (now_state == "low" or was is not None):
                from . import mailer
                name = room.split(" (PC6")[0]
                subject = "[SuAI] Clean room %s: %s" % (name, "NO OVERPRESSURE against the Main Hall" if now_state == "low" else "overpressure is back")
                history = con.execute("SELECT day, median FROM levels WHERE room=? ORDER BY day DESC LIMIT 10", (room,)).fetchall()
                channel = next((r["deltap"] for r in rooms if r["room"] == room), "")
                body = ("%s: %s = %+.0f Pa against the Main Hall, daily median of %s. A clean room should stay above the hall.\n"
                        "Possible causes: a door left open, the air handling of the room, or the sensor itself.\n\n"
                        % (room, channel, v, time.strftime("%d %b", time.gmtime(day * 86400)))
                        + "\n".join("%s  %+5.0f Pa" % (time.strftime("%d %b", time.gmtime(d * 86400)), m) for d, m in reversed(history)) + "\n")
                refused = mailer.send(mailer.load(args.mail), subject, body)
                print("mail accepted by the server" if not refused else "refused: %r" % (refused,))
    state = hall_state(hall)
    old = con.execute("SELECT value FROM state WHERE key='hall'").fetchone()
    if state and (old is None or old[0] != state):
        con.execute("INSERT OR REPLACE INTO state VALUES ('hall', ?)", (state,))
        con.commit()
        if args.mail and (state == "negative" or old is not None):
            from . import mailer
            subject = "[SuAI] Central Building Main Hall " + ("BELOW outside pressure" if state == "negative" else "back above outside pressure")
            body = ("Differential pressure Main Hall minus outside (%s), which should be positive.\n"
                    "A negative value lets outside air in through every opening; the air conditioning may not deliver enough air.\n\n" % HALL
                    + "\n".join(hall_line(h) for h in stored_hall(con, now - 10 * 86400)) + "\n")
            refused = mailer.send(mailer.load(args.mail), subject, body)
            print("mail accepted by the server" if not refused else "refused: %r" % (refused,))


def show(args):
    rooms = load_rooms(args.config)
    now = time.time()
    con = open_db(pathlib.Path(args.data) / "cleanroom.sqlite")
    events, hall, slots, levels = run(Store(args.data), con, rooms, now - args.hours * 3600, now, not args.no_logbook, load_thresholds(pathlib.Path(args.config).with_name("cleanroom_thresholds.csv")))
    print(section(events, rooms, max(1, int(args.hours / 24)), True, hall, slots, levels), end="")
    print(counters_section(Store(args.data), load_counters(pathlib.Path(args.config).with_name("particle_counters.csv")), now - args.hours * 3600, now), end="")


def archive_to_store(store, folders):
    """Load every channel of the archive day files in these folders into a store (used for replays)."""
    import glob
    n = 0
    for f in sorted(g for folder in folders for g in glob.glob(folder + "/trend_*.npz")):
        z = np.load(f)
        names = [str(x) for x in z["names"]]
        t = z["gps"] + 315964800 - 18
        for k in range(len(t)):
            if np.isfinite(z["vmean"][k]).any():
                store.add_minute(float(t[k]), names, z["vmin"][k], z["vmean"][k], z["vmax"][k], np.ones(len(names)))
        store.commit()
        n += 1
    return n


def replay(args):
    """Load day files of the trend archive into a scratch store and run the watch over them."""
    import glob
    rooms = load_rooms(args.config)
    names = sorted(set(channels(rooms)))
    store = Store(args.scratch)
    t0 = t1 = None
    for f in sorted(g for folder in args.archive for g in glob.glob(folder + "/trend_*.npz")):
        z = np.load(f)
        have = list(z["names"])
        idx = [have.index(n) for n in names]
        t = z["gps"] + 315964800 - 18
        t0, t1 = (float(t[0]) if t0 is None else t0), float(t[-1]) + 60
        if len(store.read_minutes(names[:1], float(t[0]), float(t[0]) + 60)["t"]):
            continue                                          # this day is already in the scratch store
        for k in range(len(t)):
            if np.isfinite(z["vmean"][k, idx]).any():
                store.add_minute(float(t[k]), names, z["vmin"][k, idx], z["vmean"][k, idx], z["vmax"][k, idx], np.ones(len(idx)))
        store.commit()
    con = open_db(pathlib.Path(args.scratch) / "cleanroom.sqlite")
    events, hall, slots, levels = run(store, con, rooms, t0, t1, not args.no_logbook, load_thresholds(pathlib.Path(args.config).with_name("cleanroom_thresholds.csv")))
    print(section(events, rooms, int((t1 - t0) / 86400), args.full, hall, slots, levels), end="")


def main():
    p = argparse.ArgumentParser(prog="suai.cleanwatch")
    sub = p.add_subparsers(dest="cmd", required=True)
    d = sub.add_parser("daily")
    d.set_defaults(func=daily)
    s = sub.add_parser("show")
    s.add_argument("--hours", type=float, default=6)
    s.set_defaults(func=show)
    d.add_argument("--days", type=int, default=1)
    d.add_argument("--mail", help="mail settings file")
    r = sub.add_parser("replay")
    r.add_argument("--archive", nargs="+", required=True)
    r.add_argument("--scratch", required=True)
    r.add_argument("--full", action="store_true")
    r.set_defaults(func=replay)
    for x in (d, s, r):
        x.add_argument("--data", default="/var/lib/suai")
        x.add_argument("--config", default="config/cleanrooms.csv")
        x.add_argument("--no-logbook", action="store_true")
    a = p.parse_args()
    a.func(a)


if __name__ == "__main__":
    main()
