"""UPS section of the reports: battery charge, remaining battery time and time spent on battery.

Channels come from the UpsServer3 server (names INF_<UPS>_...):
  _UBCL charge level (%), _RBT remaining battery time (min), _BATTERY_WORK_ST 1 = running on battery,
  _INPUT_MAIN_ST 0 = input mains absent. At 20 % charge UpsServer3 itself switches off the pumps, valves and
  gauges of the station (INTERLOCK lines of its configuration); this watch only reads.
"""
import pathlib
import re
import time

import numpy as np

from .store import Store

CHARGE_DROP = 95.0  # % below which a lower charge is worth a line (99-98 % is the reading wandering, not a discharge)
RBT_CHANGE = 0.15   # relative change of the remaining battery time worth a line in the weekly report
SILENT_AFTER = 600  # s a UPS may stay without communication before a mail (past losses: 70 s, or more than a day)
ON_BATTERY_AFTER = 90   # s on battery before a mail: in a normal outage the generators take over within 63 s; the tube
                        # stations reach the 80 % charge of the DMS after 2-3 min (180 s until 25 Dec 2026)
LOW_CHARGE = 40.0       # % on battery from which a mail warns, before the 20 % switch-off of the UPS server (22 Dec 2026:
                        # N1500_UPS1, feeding the 1500N network, emptied four times without a mail)
NOT_RECHARGED = 90.0    # % below which a unit starting a spell on battery had not recharged since its previous one


def describe(path="config/ups.csv"):
    """name -> {label, place, serves, interlock} from the UPS list (taken from the UPS server configuration)."""
    out = {}
    p = pathlib.Path(path)
    if not p.exists():
        return out
    for line in p.read_text().splitlines():
        if not line.strip() or line.startswith("#") or line.startswith("name;"):
            continue
        f = (line.split(";") + [""] * 5)[:5]
        out[f[0]] = {"place": f[1], "label": f[2], "serves": f[3], "interlock": f[4]}
    return out


def _units(rows, now, after, suffix):
    out = []
    for i, ch, start in rows:
        m = re.match(r"INF_(\w*UPS\w*)%s$" % suffix, ch)
        if m and now - start >= after:
            out.append((i, m.group(1), start))
    return out


def on_battery(rows, now, after=None):
    """rows: (event id, channel, start) of open "running on battery" events.
    Returns [(event id, UPS name, start)] of the units on battery for `after` seconds."""
    return _units(rows, now, ON_BATTERY_AFTER if after is None else after, "_BATTERY_WORK_ST")


def silent(rows, now, after=None):
    """rows: (event id, channel, start) of open events on communication statuses.
    Returns [(event id, UPS name, start)] of the UPS units that have not communicated for `after` seconds."""
    return _units(rows, now, SILENT_AFTER if after is None else after, "_COM_ST")


def devices(channels_file):
    out = []
    for line in pathlib.Path(channels_file).read_text().splitlines():
        m = re.match(r"INF_(\w+)_UBCL\s*$", line.split("#")[0].strip())
        if m:
            out.append(m.group(1))
    return out


def _mean(a):
    a = a[np.isfinite(a)]
    return float(np.mean(a)) if len(a) else float("nan")


def charge_low_at(t, cmin):
    """Time of the lowest charge (None if none)."""
    ok = np.isfinite(cmin)
    return float(t[ok][np.argmin(cmin[ok])]) if ok.any() else None


def levels(t, y):
    """Remaining battery time at the start and at the end of the period: medians of the first and of the last 24 hours of
    readings. Whole days, because the remaining time follows the load over the day (OFF UPS: about 80 min in the day,
    140 min at night). (nan, nan) with less than two days of readings."""
    ok = np.isfinite(y) & (y > 0)
    if not ok.any() or t[ok][-1] - t[ok][0] < 2 * 86400:
        return float("nan"), float("nan")
    tt, yy = t[ok], y[ok]
    return float(np.median(yy[tt < tt[0] + 86400])), float(np.median(yy[tt >= tt[-1] - 86400]))


def change_at(t, y, before, after):
    """When a level went from `before` to `after`: the last time its 24-hour rolling median (taken hour by hour) crossed
    halfway between them."""
    ok = np.isfinite(y) & (y > 0)
    if ok.sum() < 2 or not np.isfinite(before) or not np.isfinite(after) or before == after:
        return None
    tt, yy = t[ok], y[ok]
    ends = np.arange(np.ceil(tt[0] / 3600) * 3600 + 86400, tt[-1] + 1, 3600)
    if not len(ends):
        return None
    med = np.array([np.median(yy[(tt > e - 86400) & (tt <= e)]) for e in ends])
    side = (med - (before + after) / 2) * np.sign(after - before) > 0
    cross = np.where(side[1:] & ~side[:-1])[0]
    if not len(cross):
        return None
    return float(ends[cross[-1] + 1] - 43200)                # the middle of the day whose median crossed first


def measure(store, devs, now, days):
    """Per UPS: charge and remaining time at the start and end of the period (24-hour medians), minutes on battery
    and minutes without input mains."""
    suffixes = ("_UBCL", "_RBT", "_BATTERY_WORK_ST", "_INPUT_MAIN_ST")
    names = ["INF_%s%s" % (d, s) for d in devs for s in suffixes]
    t0 = now - days * 86400
    m = store.read_minutes(names, t0, now)
    t = np.asarray(m["t"], float)
    out = []
    for i, d in enumerate(devs):
        col = lambda k, key: m[key][:, 4 * i + k] if len(t) else np.array([])
        ubcl, rbt = col(0, "mean"), col(1, "mean")
        seen = t[np.isfinite(rbt)]
        first, last = (t < (seen[0] + 6 * 3600 if len(seen) else 0)), (t >= now - 6 * 3600)
        rbt0, rbt1 = levels(t, rbt) if len(t) else (float("nan"), float("nan"))
        out.append({"ups": d, "charge": _mean(ubcl[last]), "charge_min": float(np.nanmin(col(0, "min"))) if np.isfinite(ubcl).any() else float("nan"),
                    "charge_min_at": charge_low_at(t, col(0, "min")) if len(t) else None,
                    "rbt0": rbt0, "rbt": rbt1, "rbt_change_at": change_at(t, rbt, rbt0, rbt1) if len(t) else None,
                    "on_battery": int((col(2, "max") == 1).sum()),
                    "battery_from": float(t[col(2, "max") == 1][0]) if (col(2, "max") == 1).any() else None, "no_mains": int((col(3, "min") == 0).sum()),
                    "minutes": int(np.isfinite(ubcl).sum())})
    return out


def section(rows, days, full):
    out = ["UPS  (battery charge, remaining battery time, last %d days; %d UPS followed)" % (days, len(rows))]
    shown = 0
    for r in rows:
        if r["minutes"] == 0:
            note = "no data"
        else:
            change = (r["rbt"] - r["rbt0"]) / r["rbt0"] if r["rbt0"] > 0 else 0.0     # nan levels compare false below
            flags = []
            if r["on_battery"]:
                flags.append("ON BATTERY %d min from %s UTC" % (r["on_battery"], time.strftime("%d %b %H:%M", time.gmtime(r["battery_from"]))))
            if r["no_mains"]:
                flags.append("input mains absent %d min" % r["no_mains"])
            at = lambda x: " on %s UTC" % time.strftime("%d %b %H:%M", time.gmtime(x)) if x else ""
            if r["charge_min"] < CHARGE_DROP:
                flags.append("charge went down to %.0f %%%s (INF_%s_UBCL)" % (r["charge_min"], at(r.get("charge_min_at")), r["ups"]))
            if abs(change) >= RBT_CHANGE:
                flags.append("remaining time changed %+.0f %%%s, from %.0f to %.0f min (INF_%s_RBT)" % (
                    100 * change, at(r.get("rbt_change_at")), r["rbt0"], r["rbt"], r["ups"]))
            if not flags and not full:
                continue
            note = "charge %3.0f %%   remaining %4.0f min (was %4.0f, daily medians)   %s" % (r["charge"], r["rbt"], r["rbt0"], "; ".join(flags))
        if r["minutes"] == 0 and not full:
            continue
        out.append("  %-14s %s" % (r["ups"].replace("_", " "), note.rstrip()))
        shown += 1
    silent = sum(r["minutes"] == 0 for r in rows)
    if not full:
        out.append("  %d UPS without change are not listed%s." % (len(rows) - shown - silent,
                   "; %d give no data (see the status list)" % silent if silent else ""))
    return "\n".join(out) + "\n"


def cuts(store, devs, t0, t1):
    """Every cut seen by the alarm counters of UpsServer3 (<UPS>_ALRM_TIME: seconds since _NORMAL_FUNC_ST left its
    normal value, 0 otherwise), however short; the DMS only alarms after 150 s. [(start, seconds, ups)], from the
    minute maxima, each start and length read again on the 1 s samples around it."""
    names = ["INF_%s_ALRM_TIME" % d for d in devs]
    m = store.read_minutes(names, t0, t1)
    t = np.asarray(m["t"], float)
    out = []
    for i, d in enumerate(devs):
        hi = m["max"][:, i] if len(t) else np.array([])
        on = np.where(np.nan_to_num(hi) > 0)[0]
        groups = np.split(on, np.where(np.diff(on) > 1)[0] + 1) if len(on) else []
        for g in groups:
            peak = float(np.nanmax(hi[g]))
            start = float(t[g[0]]) + 60 - min(peak, 60)            # rough start, from the minutes
            rt, _, rv = store.read_raw([names[i]], float(t[g[0]]) - 5, float(t[g[-1]]) + 65)
            ok = np.isfinite(rv[:, 0]) & (rv[:, 0] > 0) if len(rt) else np.array([], bool)
            if ok.any():
                k = np.argmax(ok)
                start = float(rt[k] - rv[k, 0])                   # the counter says how long ago it began
                peak = float(np.nanmax(rv[ok, 0]))
            out.append((start, peak, d))
    return sorted(out)


def cut_events(found, join=120):
    """Cuts of several UPS that began within `join` seconds of each other are one event: [(start, [(ups, s), ...])]."""
    out = []
    for start, sec, d in found:
        if out and start - out[-1][0] <= join:
            out[-1][1].append((d, sec))
        else:
            out.append((start, [(d, sec)]))
    return out


def _dur(s):
    return "%d s" % round(s) if s < 120 else "%.0f min" % (s / 60) if s < 7200 else "%.1f h" % (s / 3600)


def cuts_section(found, days, full, most=12):
    """The cuts of the period, grouped by event, for the stability of the electrical plant."""
    ev = cut_events(found)
    out = ["  Cuts seen by the UPS alarm counters (<UPS>_ALRM_TIME, every cut however short; the DMS mails after 150 s):"]
    if not ev:
        return out + ["    none in the last %d days" % days]
    short = sum(1 for _, ups in ev if max(s for _, s in ups) < 150)
    out.append("    %d event%s, %d of them shorter than 150 s (not seen by the DMS)" % (len(ev), "" if len(ev) == 1 else "s", short))
    shown = ev if full else ev[-most:]
    if len(shown) < len(ev):
        out.append("    the last %d:" % len(shown))
    for start, ups in shown:
        names = ", ".join("%s %s" % (d.replace("_", " "), _dur(s)) for d, s in sorted(ups, key=lambda x: -x[1]))
        out.append("    %s UTC  %d UPS: %s" % (time.strftime("%d %b %H:%M:%S", time.gmtime(start)), len(ups), names))
    return out


def report_section(data, channels_file, now, days, full):
    if not pathlib.Path(channels_file).exists():
        return ""
    devs = devices(channels_file)
    if not devs:
        return ""
    st = Store(data)
    text = section(measure(st, devs, now, days), int(days), full)
    return text + "\n".join(cuts_section(cuts(st, devs, now - days * 86400, now), int(days), full)) + "\n"
