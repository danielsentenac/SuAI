"""What sends a mail, per task, for the "Email rules" page: every numeric threshold with its value now, where it comes
from (configuration file, DMS, a person, a suggestion of SuAI accepted), its earlier values and a suggestion waiting;
the status rules by group; the conditions written in the code of each watch.

A threshold is changed through suai.tuning (kept on the supervisor computer, laid over the DMS and the file): by a person
on the page (in force at once, with name, date and reason), or suggested by SuAI from the readings (suggest(): a
threshold that fired on several days while the plant runs as usual, e.g. a season) and accepted by a person.
"""
import collections
import csv
import pathlib
import sqlite3
import time

import numpy as np

ROOT = pathlib.Path(__file__).resolve().parent.parent
NUMERIC = ("below", "lt_min", "above", "ge_max")
TASK_ORDER = ("VACUUM", "CLEAN ROOMS", "O2 SENSORS", "NITROGEN TANKS", "POWER SUPPLIES (UPS)", "AIR CONDITIONING (HVAC)")
SUGGEST_DAYS = 14       # readings looked at for a suggestion
SUGGEST_MIN_DAYS = 4    # a threshold that broke on this many days of them is looked at again
SUGGEST_Q = 99.5        # percentile of the minute means the new threshold leaves out (above) or in (below)


def _day(t):
    return time.strftime("%d %b %Y", time.gmtime(t)).lstrip("0")


def condition(rule, limit):
    return {"below": "below %s", "lt_min": "below %s", "above": "above %s", "ge_max": "at or above %s"}[rule] % limit


def delay(category):
    """How long a break lasts before its mail, as said to the reader."""
    from . import statuswatch
    if category in statuswatch.HVAC_CATEGORIES:
        return "%d min" % (statuswatch.HVAC_AFTER.get(category, 900) // 60)
    if category in ("Rack", "Instrument com"):
        return "%d min" % (statuswatch.COMM_SILENT_AFTER // 60)
    return "at once"


def thresholds(data=None, rules_path=None):
    """{task: [row]} of the numeric thresholds. A row: category, label, channel, rule, now, file, dms, source, history
    [(date text, value, what)], proposal (dict of suai.tuning or None), active (the change in force or None), delay."""
    from . import dms, instability, tuning
    path = pathlib.Path(rules_path or ROOT / "config" / "status_rules.csv")
    with open(path, newline="") as f:
        raw = list(csv.DictReader(f))
    tdb = tuning.open_db(data)
    try:
        changes = [r for r in tuning.rows(tdb) if r["file"] == path.name and r["field"] == "limit"]
    finally:
        tdb.close()
    by_key = collections.defaultdict(list)
    for c in changes:
        by_key[c["key"]].append(c)
    dms_log = []
    try:
        dms_log = dms.recent_changes(data or tuning.data_dir(), 3650)
    except Exception:
        pass
    out = collections.defaultdict(list)
    for r in raw:
        if r.get("rule") not in NUMERIC or not r.get("limit"):
            continue
        task = instability.task_of(r["channel"], r["category"])
        if not task:
            continue
        side = "lo" if r["rule"] in ("below", "lt_min") else "hi"
        ref = dms.bound(r["channel"], side)
        follows = ref is not None and "%g" % ref != "%g" % float(r["limit"]) and not (r["category"] == "Boiler" and r["rule"] == "above" and ref >= 100)
        base = "%g" % ref if follows else "%g" % float(r["limit"])
        mine = by_key.get(r["channel"], [])
        active = next((c for c in mine if c["state"] == "active"), None)
        prop = next((c for c in sorted(mine, key=lambda c: -c["created"]) if c["state"] == "proposed"), None)
        history = []
        if follows:
            history.append(("before 18 Dec 2026", r["limit"], "SuAI's own value, before it followed the DMS"))
        for c in sorted(mine, key=lambda c: c["decided"] or c["created"]):
            if c["state"] == "reverted":
                history.append((_day(c["decided"] or c["created"]), tuning.fmt(c["new"]), "in force until then (%s), reverted%s" % (
                    "set by a person" if c["source"] == "person" else "suggested by SuAI", " by %s" % c["who"] if c["who"] else "")))
        for when, line in dms_log:
            if r["channel"] in line:
                history.append((when, "", "DMS: " + line))
        if active:
            source = "%s, %s%s" % ("set by %s" % active["who"] if active["source"] == "person" else "suggested by SuAI, accepted by %s" % (active["who"] or "a person"),
                                   _day(active["decided"] or active["created"]), (": " + active["basis"]) if active["basis"] else "")
            now = tuning.fmt(active["new"])
        else:
            source = ("DMS (%s)" % dms.summary(r["channel"])) if follows else "configuration file" + (
                " (the DMS agrees)" if ref is not None and not follows else "")
            now = base
        out[task].append(dict(category=r["category"], label=r["label"], channel=r["channel"], rule=r["rule"], now=now, file=r["limit"],
                              base=base, dms=dms.summary(r["channel"]), source=source, history=history, proposal=prop, active=active,
                              delay=delay(r["category"])))
    return out


STATE_WORDS = {"in": "its value is one of %s", "ne0": "its value is not 0", "ne1": "its value is not 1", "negative": "its value is negative",
               "data": "it has no data"}


def state_groups(rules_path=None):
    """{task: [(category, what sends a mail, number of rules, delay)]} for the rules without a number to tune."""
    from . import instability, statuswatch
    rules = statuswatch.load_rules(str(rules_path or ROOT / "config" / "status_rules.csv"))
    groups = collections.Counter()
    for r in rules:
        if r["rule"] in NUMERIC:
            continue
        task = instability.task_of(r["channel"], r["category"])
        if not task:
            continue
        kind = r["rule"].split(":")[0]
        what = STATE_WORDS.get(kind, r["rule"])
        if kind == "in":
            what = what % r["rule"][3:].replace("|", ", ")
        groups[(task, r["category"], what)] += 1
    out = collections.defaultdict(list)
    for (task, cat, what), n in sorted(groups.items()):
        out[task].append((cat, what + "; or no data for %d min" % (statuswatch.NODATA_AFTER // 60), n, delay(cat)))
    return out


def fixed_conditions():
    """{task: [(condition, value, where it is set)]}: the conditions written in the code of each watch."""
    from . import buffer, o2watch, statuswatch, tanks, ups
    return {
        "VACUUM": [("Pressure of a UHV gauge above its usual level (pressure watch), not explained by a valve or the logbook",
                    "followed below %g mbar; a valve moved up to %d h before explains it" % (__import__("suai.pressurewatch", fromlist=["x"]).UHV,
                                                                                         __import__("suai.pressurewatch", fromlist=["x"]).VALVE_BEFORE // 3600), "suai/pressurewatch.py"),
                   ("A rack or an instrument does not communicate", "%d min" % (statuswatch.COMM_SILENT_AFTER // 60), "suai/statuswatch.py")],
        "CLEAN ROOMS": [("A door opening or a loss of overpressure followed by particles", "dip and peak sizes per sensor, trained (editable below)",
                         "config/cleanroom_thresholds.csv"),
                        ("A particle counter in error (Flow error, ...)", "any error state", "config/alert_levels.csv")],
        "O2 SENSORS": [("Oxygen below", "%g %%" % o2watch.LOW, "suai/o2watch.py"),
                       ("Alarm, GSS alarm, GSS fail or siren on", "any value but 0", "suai/o2watch.py")],
        "NITROGEN TANKS": [("Level below a fraction of the highest level seen", "%.0f %%" % (100 * tanks.LOW), "suai/tanks.py")],
        "POWER SUPPLIES (UPS)": [("A UPS on battery", "%d min" % (ups.ON_BATTERY_AFTER // 60), "suai/ups.py"),
                                 ("A UPS does not communicate with the UPS server", "%d min" % (ups.SILENT_AFTER // 60), "suai/ups.py"),
                                 ("A building without its normal supply while its UPS output is present", "2 min", "suai/statuswatch.py"),
                                 ("The Technical Building changeover switch on generator, or not transferring", "at once", "suai/statuswatch.py")],
        "AIR CONDITIONING (HVAC)": [("A chiller that cycles by design is judged on its mean over one learned cycle", "beyond its usual top or bottom by 1 °C: the reading itself",
                                     "suai/cycles.py"),
                                    ("A channel mailed is not mailed again within", "%d h" % (statuswatch.REMAIL_AFTER // 3600), "suai/statuswatch.py")],
        "ALL": [("The channel servlet gives no new data", "%d min" % (buffer.STALE // 60), "suai/buffer.py"),
                ("A channel without data counts as a change after", "%d min" % (statuswatch.NODATA_AFTER // 60), "suai/statuswatch.py")],
    }


def cleanroom_sizes(data=None):
    """[(sensor, field, value now, file value, change in force, proposal)] of the trained clean-room sizes."""
    from . import tuning
    cat = tuning.catalogue()
    tdb = tuning.open_db(data)
    try:
        ch = [r for r in tuning.rows(tdb) if r["file"] == "cleanroom_thresholds.csv"]
    finally:
        tdb.close()
    out = []
    for (file, key, field), c in sorted(cat.items()):
        if file != "cleanroom_thresholds.csv":
            continue
        act = next((r for r in ch if r["key"] == key and r["field"] == field and r["state"] == "active"), None)
        prop = next((r for r in ch if r["key"] == key and r["field"] == field and r["state"] == "proposed"), None)
        out.append((key, field, tuning.fmt(act["new"]) if act else tuning.fmt(c["value"]), tuning.fmt(c["value"]), act, prop))
    return out


# ------------------------------------------------------------------ suggestions learned from the readings

def _round_out(x, up):
    """A readable threshold just outside x: 2 significant digits, rounded away from the readings."""
    if x == 0:
        return 0.0
    e = 10 ** (np.floor(np.log10(abs(x))) - 1)
    return float((np.ceil if up else np.floor)(x / e) * e)


def suggest(data, now=None, days=SUGGEST_DAYS):
    """Suggestions for the thresholds that broke on SUGGEST_MIN_DAYS days or more of the last days: the value that
    leaves out SUGGEST_Q % of the minute means (for a chiller that cycles: of its means over one cycle), within the
    bounds of suai.tuning. Stored as proposals (source 'learned'); a person accepts or refuses them. Returns their ids."""
    from . import cycles, statuswatch, tuning
    from .store import Store
    now = now or time.time()
    t0 = now - days * 86400
    p = pathlib.Path(data) / "status.sqlite"
    if not p.exists():
        return []
    con = sqlite3.connect("file:%s?mode=ro" % p, uri=True)
    try:
        ev = con.execute("SELECT channel, start FROM events WHERE kind='anomaly' AND start >= ?", (t0,)).fetchall()
    finally:
        con.close()
    days_of = collections.defaultdict(set)
    for ch, s in ev:
        days_of[ch].add(int(s // 86400))
    rules = [r for r in statuswatch.load_rules(str(ROOT / "config" / "status_rules.csv")) if r["rule"] in NUMERIC]
    noisy = [r for r in rules if len(days_of.get(r["channel"], ())) >= SUGGEST_MIN_DAYS]
    if not noisy:
        return []
    store, cat, made = Store(data), tuning.catalogue(), []
    m = store.read_minutes(sorted({r["channel"] for r in noisy}), t0, now)
    names = sorted({r["channel"] for r in noisy})
    db = tuning.open_db(data)
    try:
        for r in noisy:
            y = m["mean"][:, names.index(r["channel"])] if len(m["t"]) else np.array([])
            y = y[np.isfinite(y)]
            if len(y) < 1440:                                  # a day of minutes at least
                continue
            if r["category"] in cycles.CATEGORIES:
                cyc = cycles.learn(m["t"], m["mean"][:, names.index(r["channel"])], m["min"][:, names.index(r["channel"])],
                                   m["max"][:, names.index(r["channel"])])
                if cyc:
                    k = int(round(cyc["period"] / 60))
                    y = np.convolve(y, np.ones(k) / k, mode="valid")
            up = r["rule"] in ("above", "ge_max")
            q = float(np.percentile(y, SUGGEST_Q if up else 100 - SUGGEST_Q))
            new = _round_out(q, up)
            base = cat.get(("status_rules.csv", r["channel"], "limit"), {}).get("value")
            if base is None or new == base:
                continue
            lim = tuning.MAX_STATUS * abs(base)
            new = float("%.4g" % min(max(new, base - lim), base + lim))         # kept inside the bound of suai.tuning
            basis = ("broke on %d of the last %d days (%d events); %.1f %% of the minute means were %s %s" % (
                len(days_of[r["channel"]]), days, sum(1 for ch, _ in ev if ch == r["channel"]), SUGGEST_Q, "below" if up else "above", tuning.fmt(q)))
            i = tuning.propose(db, "status_rules.csv", r["channel"], "limit", new, basis, source="learned", now=now, cat=cat)
            if i:
                made.append(i)
    finally:
        db.close()
    return made
