"""Air conditioning (HVAC) of the Virgo buildings: regulation loops of the Eurotherm and BACnet servers (BACnetServer2: 1500 W).

A loop is a measured value held at a setpoint by a regulator (config/hvac.csv: place, label, value, setpoint,
output, alarm, unit, tol). The report says, for the period: loops that stayed away from their setpoint for a
notable share of the time, regulators with their output at its limit (no margin left), controller alarms,
and loops that give no data. Loops within tolerance are counted, not listed.
"""
import pathlib
import time

import numpy as np

from .buffer import Store

PLACE = {"NEB": "North End building", "WEB": "West End building", "CEB": "Central Building", "MCB": "Mode Cleaner building",
         "INJ": "Injection laboratory", "DET": "Detection laboratory", "FCEB": "Squeezing end bench (FCEB)",
         "FCIB": "Squeezing input bench (FCIB)", "OPT": "Optics laboratory", "COB": "Control Building",
         "WAB": "1500 W building (clean rooms)"}
UNIT = {"degC": "°C", "rH%": "%RH", "Pa": "Pa", "m/s": "m/s", "%": "%", "": ""}
LIMIT, SHARE = 99.0, 0.05       # output (%) counted as at its limit; share of the period outside tolerance worth a line
AT_LIMIT = 0.5                  # share of the period at the limit from which a regulator is reported


# A mail on a loop (suai.statuswatch, every LOOP_EVERY s, over the last LOOP_WINDOW s): a loop away from its setpoint for
# LOOP_BAD of the window (its regulator output said: at 100 % it cannot bring it back), a controller alarm on for
# LOOP_ALARM minutes. The episode ends below LOOP_GOOD (an alarm: off for the window), and a loop mailed is not mailed
# again within LOOP_REMAIL, so that a loop at the edge of its tolerance does not mail every day. A regulator at its limit
# while the value holds is no fault (the loop still holds): it stays on the page and in the report.
LOOP_WINDOW, LOOP_EVERY, LOOP_REMAIL = 7200, 600, 86400
LOOP_BAD, LOOP_GOOD, LOOP_ALARM = 0.9, 0.5, 15
LOOP_KINDS = ("away", "alarm")
LOOP_FILL = 0.75     # share of the window with data before a loop is judged (21 Dec 2026: FCIB judged 3 min after its restart)
RECUR_DAYS, RECUR_MIN, RECUR_WRONG = 7, 3, 120   # a loop wrong (RECUR_WRONG minutes out of tolerance) on RECUR_MIN of the
                                                 # last RECUR_DAYS days recurs: one mail saying so, then none while it lasts


def loop_state(d, kind):
    """True: the loop is in trouble of this kind over the window; False: it is clearly not; None: in between (keep)."""
    if d["minutes"] < LOOP_FILL * LOOP_WINDOW / 60:              # no data, or back since too short a time: not judged
        return None
    if kind == "away":
        return None if d["out"] is None else True if d["out"] >= LOOP_BAD else False if d["out"] < LOOP_GOOD else None
    if kind == "limit":
        if d["limit"] is None or not d["setpoint"]:
            return None
        return True if d["limit"] >= LOOP_BAD else False if d["limit"] < LOOP_GOOD else None
    return True if d["alarm"] >= LOOP_ALARM else False if not d["alarm"] else None


def loop_text(d, kind):
    unit = UNIT[d["unit"]]
    now = fmt(d["now"], d["unit"]) if d["now"] is not None else "?"
    sp = (" (setpoint %s)" % fmt(d["sp"], d["unit"])) if d["sp"] is not None else ""
    out = (", regulator output %.0f %%" % d["output"]) if d["output"] is not None else ""
    what = {"away": "further than %s %s from its setpoint for %.0f %% of the last %d h, up to %s %s away" % (
                d["tol"], unit, 100 * (d["out"] or 0), LOOP_WINDOW // 3600, fmt(d["worst"], d["unit"]) if d["worst"] is not None else "?", unit),
            "limit": "regulator output at 100 %% for %.0f %% of the last %d h: no margin left" % (100 * (d["limit"] or 0), LOOP_WINDOW // 3600),
            "alarm": "controller alarm on for %d min of the last %d h" % (d["alarm"], LOOP_WINDOW // 3600)}[kind]
    if kind == "away" and d["output"] is not None and abs(d["output"]) >= LIMIT:
        what += ", its regulator at its limit (cannot bring it back)"
    elif (kind == "away" and d["unit"] == "rH%" and d["output"] is not None and d["output"] <= 1 and d["now"] is not None
          and d["sp"] is not None and d["now"] > d["sp"]):
        what += ", the air too humid with the humidifier off (only the cooling coil can dry it)"
    return "%s, %s: %s; now %s %s%s%s (%s)" % (PLACE.get(d["place"], d["place"]), d["label"], what, now, unit, sp, out, d["value"])


def recurrence(store, rows, now):
    """{value channel: [start of each day it was wrong]} over the RECUR_DAYS whole days (UTC) before now, for loop rows
    (value, setpoint, tol): a day is wrong when the loop was out of tolerance for RECUR_WRONG minutes or more."""
    rows = [d for d in rows if d.get("setpoint") and d.get("tol")]
    if not rows:
        return {}
    day0 = (now // 86400 - RECUR_DAYS) * 86400
    names = list(dict.fromkeys(c for d in rows for c in (d["value"], d["setpoint"])))
    r = store.read_minutes(names, day0, now // 86400 * 86400)
    t = np.asarray(r["t"], float)
    out = {}
    for d in rows:
        if not len(t):
            out[d["value"]] = []
            continue
        e = np.abs(r["mean"][:, names.index(d["value"])] - r["mean"][:, names.index(d["setpoint"])])
        far = np.isfinite(e) & (e > float(d["tol"]))
        days = np.floor(t[far] / 86400)
        out[d["value"]] = [float(k * 86400) for k in np.unique(days) if (days == k).sum() >= RECUR_WRONG]
    return out


def load(path="config/hvac.csv"):
    """The loops of the file, with the tolerances changed from what was learned (suai.tuning) laid over them."""
    import pathlib
    from . import tuning
    rows = [l.rstrip("\n").split(";") for l in open(path) if l.strip() and not l.startswith("#")]
    loops = [dict(zip(rows[0], r)) for r in rows[1:]]
    over = tuning.overlay(pathlib.Path(path).name)
    for u in loops:
        if (u["value"], "tol") in over:
            u["tol"], u["file_tol"] = "%g" % over[(u["value"], "tol")][0], u.get("tol", "")
    return loops


def channels(loops):
    return list(dict.fromkeys(c for u in loops for c in (u["value"], u["setpoint"], u["output"], u["alarm"]) if c))


def fmt(v, unit):
    return ("%.2f" if unit == "m/s" else "%.1f" if unit in ("degC", "rH%") or abs(v) < 100 else "%.0f") % v


def _last(y):
    ok = np.isfinite(y)
    return float(y[ok][-1]) if ok.any() else None


def measure(store, loops, now, days):
    """Per loop: readings now, statistics of the period, share of the time outside tolerance and at the limit."""
    names = channels(loops)
    r = store.read_minutes(names, now - days * 86400, now)
    t = np.asarray(r["t"], float)
    k = {c: i for i, c in enumerate(names)}
    col = lambda c, key="mean": r[key][:, k[c]] if len(t) else np.array([])
    out = []
    for u in loops:
        y = col(u["value"])
        seen = np.isfinite(y)
        d = dict(u, minutes=int(seen.sum()), since=float(t[seen][0]) if seen.any() else None, now=_last(y) if len(y) else None,
                 sp=None, output=None, mean=None, lo=None, hi=None, out=None, worst=None, limit=None, alarm=0, last_out=None)
        d["out_channel"], d["tolerance"] = u["output"], float(u["tol"]) if u["tol"] else None
        if not d["minutes"]:
            out.append(d)
            continue
        d.update(mean=float(np.nanmean(y)), lo=float(np.nanmin(col(u["value"], "min"))), hi=float(np.nanmax(col(u["value"], "max"))))
        if u["setpoint"]:
            sp = col(u["setpoint"])
            d["sp"] = _last(sp)
            if d["tolerance"] is not None:
                e = np.abs(y - sp)
                good = np.isfinite(e)
                if good.any():
                    far = good & (e > d["tolerance"])
                    d["out"], d["worst"] = float(far.sum() / good.sum()), float(np.nanmax(e))
                    d["last_out"] = float(t[far][-1]) if far.any() else None
        if u["output"]:
            oc = col(u["output"])
            good = np.isfinite(oc)
            d["output"] = _last(oc)
            d["limit"] = float((oc[good] >= LIMIT).mean()) if good.any() else None
        if u["alarm"]:
            d["alarm"] = int((col(u["alarm"], "max") > 0).sum())
        out.append(d)
    return out


def problems(d):
    """What is worth a line for one loop."""
    if not d["minutes"]:
        return ["no data"]
    unit, out = UNIT[d["unit"]], []
    if d["alarm"]:
        out.append("controller alarm on for %d min" % d["alarm"])
    if d["out"] is not None and d["out"] >= SHARE:
        out.append("further than %s %s from its setpoint for %.0f %% of the time (up to %s %s away; between %s and %s %s)" % (
            d["tol"], unit, 100 * d["out"], fmt(d["worst"], d["unit"]), unit, fmt(d["lo"], d["unit"]), fmt(d["hi"], d["unit"]), unit))
    if d["limit"] is not None and d["limit"] >= AT_LIMIT and d["setpoint"]:
        out.append("regulator output at 100 %% for %.0f %% of the time: no margin left" % (100 * d["limit"]))
    if d["label"] == "Mode" and d["lo"] != d["hi"]:
        out.append("the selected mode changed (between %d and %d)" % (d["lo"], d["hi"]))
    return out


def section(rows, now, days, full=False):
    out = ["HVAC  (%d regulation loops in %d buildings and laboratories, last %d days)" % (
        len(rows), len({d["place"] for d in rows}), days)]
    quiet = silent = 0
    late = [d["since"] for d in rows if d["since"] and d["since"] > now - days * 86400 + 3600]
    if late:                                                    # once for the chapter, not under every loop
        out.append("  (the supervisor has the readings of %d loops from %s only: a problem may be older)" % (
            len(late), time.strftime("%d %b %H:%M", time.gmtime(min(late)))))
    for place in dict.fromkeys(d["place"] for d in rows):
        lines = []
        for d in (x for x in rows if x["place"] == place):
            bad = problems(d)
            if bad == ["no data"]:
                silent += 1
                lines.append("    %-28s no data (%s)" % (d["label"], d["value"]))
                continue
            if not bad and not full:
                quiet += 1
                continue
            unit = UNIT[d["unit"]]
            now_text = fmt(d["now"], d["unit"]) + (" / " + fmt(d["sp"], d["unit"]) if d["sp"] is not None else "") + " " + unit
            if d["output"] is not None:
                now_text += ", output %.0f %%" % d["output"]
            lines.append("    %-28s %s = %s" % (d["label"], d["value"], now_text.strip()))
            lines += ["        -> %s" % b for b in bad]
        if lines:
            out.append("  %s" % PLACE.get(place, place))
            out += lines
    if not full:
        out.append("  %d loops that stayed within tolerance are not listed%s." % (quiet, "; %d give no data" % silent if silent else ""))
    out.append("  Values are given as measured / setpoint. Tolerances are those of config/hvac.csv.")
    return "\n".join(out) + "\n"


def report_section(data, now, days, full=False, config="config/hvac.csv"):
    if not pathlib.Path(config).exists():
        return ""
    return section(measure(Store(data), load(config), now, days), now, int(days), full)


if __name__ == "__main__":
    import argparse
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--data", default="/var/lib/suai")
    p.add_argument("--days", type=float, default=7)
    p.add_argument("--full", action="store_true")
    a = p.parse_args()
    print(report_section(a.data, time.time(), a.days, a.full), end="")
