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
import re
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


def delay(category, channel=None):
    """How long a break lasts before its mail, as said to the reader."""
    from . import statuswatch
    if category in statuswatch.HVAC_CATEGORIES:
        return statuswatch.delay_text(statuswatch.hvac_after(category, channel))
    if category in ("Rack", "Instrument com"):
        return "%d min" % (statuswatch.COMM_SILENT_AFTER // 60)
    return "at once"


def thresholds(data=None, rules_path=None):
    """{task: [row]} of the numeric thresholds, those that send a mail first. A row: category, label, channel, rule, now,
    file, dms, source, history [(date text, value, what)], proposal (dict of suai.tuning or None), active (the change in
    force or None), effect ("mail after N min" or PAGE)."""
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
    try:                                           # as on the knowledge page: a limit shown in turn is not a change
        dms_log = [(when, line.replace("..", "_")) for when, line in dms.folded(dms.recent_changes(data or tuning.data_dir(), 3650))]
    except Exception:
        pass
    from . import status
    named = lambda channel, line: re.search(r"(?<![A-Za-z0-9_])%s(?![A-Za-z0-9_])" % re.escape(channel), line) is not None
    out = collections.defaultdict(list)
    for r in raw:
        if r.get("rule") not in NUMERIC or not r.get("limit"):
            continue
        task = instability.task_of(r["channel"], r["category"])
        if not task:
            continue
        side = "lo" if r["rule"] in ("below", "lt_min") else "hi"
        ref = dms.bound(r["channel"], side)
        used = status.follow_dms([dict(r)])[0]     # the limit the watch uses: the DMS one, half of it for a gauge pressure
        base = "%g" % float(used["limit"])
        follows = base != "%g" % float(r["limit"])
        early = used.get("dms_limit")
        mine = by_key.get(r["channel"], [])
        active = next((c for c in mine if c["state"] == "active"), None)
        prop = next((c for c in sorted(mine, key=lambda c: -c["created"]) if c["state"] == "proposed"), None)
        history = []
        if ref is not None and "%g" % ref != "%g" % float(r["limit"]) and not (r["category"] == "Boiler" and r["rule"] == "above" and ref >= 100):
            history.append(("configuration file", r["limit"], "not used: SuAI follows the DMS since 18 Dec 2026 (the value written in the file "
                            "then, in some cases the warning limit the DMS was showing)"))
        for c in sorted(mine, key=lambda c: c["decided"] or c["created"]):
            if c["state"] == "reverted":
                history.append((_day(c["decided"] or c["created"]), tuning.fmt(c["new"]), "in force until then (%s), reverted%s" % (
                    "set by a person" if c["source"] == "person" else "suggested by SuAI", " by %s" % c["who"] if c["who"] else "")))
        for when, line in dms_log:
            if named(r["channel"], line):
                history.append((when, "", "DMS: " + line))
        if active:
            source = "%s, %s%s" % ("set by %s" % active["who"] if active["source"] == "person" else "suggested by SuAI, accepted by %s" % (active["who"] or "a person"),
                                   _day(active["decided"] or active["created"]), (": " + active["basis"]) if active["basis"] else "")
            now = tuning.fmt(active["new"])
        else:
            source = (("%g x the DMS limit %s, to tell before the DMS (%s)" % (status.PRESSURE_MARGIN, early, dms.summary(r["channel"]))) if early
                      else ("DMS (%s)" % dms.summary(r["channel"])) if follows else "configuration file, same as the DMS" if ref is not None else "configuration file")
            now = base
        out[task].append(dict(category=r["category"], label=re.sub(r" (from|below) \S+ \(DMS\)$", "", r["label"]), channel=r["channel"], rule=r["rule"], now=now, file=r["limit"],
                              base=base, dms=dms.summary(r["channel"]), source=source, history=history, proposal=prop, active=active,
                              effect=mailed(r["channel"], r["category"], r["rule"])[0]))
    for v in out.values():
        v.sort(key=lambda r: r["effect"] == PAGE)
    return out


STATE_WORDS = {"in": "its value is one of %s", "ne0": "its value is not 0", "ne1": "its value is not 1", "negative": "its value is negative",
               "data": "only its data are watched"}
PAGE = "task page and weekly report, no mail"


def mailed(channel, category, rule):
    """What a status rule leads to: (effect of a break, effect of a loss of data)."""
    from . import dmsmail, statuswatch, ups
    if category in statuswatch.HVAC_CATEGORIES and rule in NUMERIC:
        brk = "mail after %s" % delay(category, channel)
    elif re.match(r"INF_\w*UPS\w*_COM_ST$", channel):
        brk = "mail after %d min (UPS not communicating)" % (ups.SILENT_AFTER // 60)
    elif re.match(r"INF_\w*UPS\w*_BATTERY_WORK_ST$", channel):
        brk = "mail after %s (UPS on battery)" % statuswatch.delay_text(ups.ON_BATTERY_AFTER)
    elif channel == __import__("suai.mains", fromlist=["x"]).SWITCH and rule.split("|")[0].endswith("2"):
        brk = "mail after 2 min (changeover switch)"
    elif channel in safe_channels():
        brk = "mail at once when TRIGGERED (2)"
    elif statuswatch.comm_task(channel, category, "anomaly"):
        brk = "mail after %d min" % (statuswatch.COMM_SILENT_AFTER // 60)
    elif dmsmail.followed(channel, category):
        brk = "mail (DMS limits)"
    else:
        brk = PAGE
    nod = "mail after %d min" % (statuswatch.NODATA_AFTER // 60) if statuswatch.comm_task(channel, category, "nodata") else PAGE
    return brk, nod


def safe_channels():
    """Channels of the safety actions that mail when TRIGGERED (config/safe_actions.csv)."""
    p = ROOT / "config" / "safe_actions.csv"
    if not p.exists():
        return set()
    with open(p, newline="") as f:
        return {r.get("channel", "") for r in csv.DictReader((l for l in f if not l.startswith("#")), delimiter=";")} | {
            r.get("channel", "") for r in csv.DictReader((l for l in open(p) if not l.startswith("#")))} - {"", None}


def meaning(category, values):
    """The values of a status rule in words, from the meanings SuAI knows (suai.status.VALUES): for a valve
    ["0", "3", "4", ...] -> "moving, or status not connected (0); communication error (3); in fault (4, 5, 6, 7)". '' when one value is unknown."""
    from . import status
    known = status.VALUES.get(category, {})
    if not values or any(v not in known for v in values):
        return ""
    fault = [v for v in values if known[v].endswith(", in fault")]
    plain = [v for v in values if v not in fault]
    groups = {}
    for v in plain:
        groups.setdefault(re.sub(r" \((.*)\)$", r", \1", known[v]), []).append(v)
    parts = ["%s (%s)" % (w, ", ".join(vs)) for w, vs in groups.items()]
    if fault:
        parts.append("in fault (%s)" % ", ".join(fault))
    return "; ".join(parts) if len(parts) > 1 and any(";" in p or "," in p.split(" (")[0] for p in parts) else ", ".join(parts)


def state_rules(rules_path=None):
    """{task: [dict(category, label, channel, condition, effect, nodata)]}: every status rule without a number to tune,
    one by one."""
    from . import instability, statuswatch
    words = {"in": "value one of %s", "ne0": "value not 0", "ne1": "value not 1", "negative": "value negative", "data": "no data"}
    out = collections.defaultdict(list)
    for r in statuswatch.load_rules(str(rules_path or ROOT / "config" / "status_rules.csv")):
        if r["rule"] in NUMERIC:
            continue
        task = instability.task_of(r["channel"], r["category"])
        if not task:
            continue
        kind = r["rule"].split(":")[0]
        cond = words.get(kind, r["rule"])
        if kind == "in":
            cond = meaning(r["category"], r["rule"][3:].split("|")) or cond % r["rule"][3:].replace("|", ", ")
        brk, nod = mailed(r["channel"], r["category"], r["rule"])
        out[task].append(dict(category=r["category"], label=re.sub(r" (from|below) \S+ \(DMS\)$", "", r["label"]), channel=r["channel"], condition=cond,
                              effect="" if kind == "data" else brk, nodata=nod))
    return out


def state_groups(rules_path=None):
    """{task: [(category, condition, number of rules, effect of a break, effect of a loss of data, a label)]} for the rules
    without a number to tune."""
    from . import instability, statuswatch
    rules = statuswatch.load_rules(str(rules_path or ROOT / "config" / "status_rules.csv"))
    groups, example = collections.Counter(), {}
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
        brk, nod = mailed(r["channel"], r["category"], r["rule"])
        key = (task, r["category"], what, "" if kind == "data" else brk, nod)
        groups[key] += 1
        example.setdefault(key, r["label"])
    out = collections.defaultdict(list)
    for key, n in sorted(groups.items()):
        task, cat, what, brk, nod = key
        out[task].append((cat, what, n, brk, nod, example[key]))
    return out


def mails():
    """{task: [mail]}: every mail SuAI sends, as the code sends it. A mail: subject (as it starts), when (the condition),
    value (its threshold), after (how long before the mail), watch (what checks it and how often), level and once
    (from config/alert_levels.csv, as for the real mail), where (where the threshold is set)."""
    from . import buffer, cleanwatch, cycles, dmsmail, forecast, hvac, leak, leakwatch, mailer, people, pressurewatch, status, statuswatch, userlimits, logcross, pack, repeats, swing, tanks, ups, ventwatch
    comm = statuswatch.COMM_SILENT_AFTER // 60
    nod = statuswatch.NODATA_AFTER // 60
    live = "status watch, every 10 s"

    def m(subject, when, value, after, watch, where):
        level, once = people.level_of("[SuAI] " + subject)
        return dict(subject=subject, when=when, value=value, after=after, watch=watch, level=level,
                    once=("once a %s" % once) if once else "each new item", where=where)

    def com(task, what):
        s = statuswatch.COMM_SUBJECT[task]
        return [m("%s: not communicating: ..." % s, (what or "a rack or an instrument does not communicate") + "; the instruments of a rack already "
                  "mailed do not mail again", "rack status -1 or -2, instrument com 1", "%d min" % comm, live, "config/status_rules.csv"),
                m("%s: no data: ..." % s, "a channel of the task without data", "no new value", "%d min" % nod, live, "suai/statuswatch.py")]
    hv = statuswatch.HVAC_AFTER
    return {
        "VACUUM": [m("SAFETY ACTION TRIGGERED: ...", "a safety action of the vacuum (Global Safety, LN2 tank safety) becomes TRIGGERED",
                     "state 2", "at once", live, "config/safe_actions.csv"),
                   m("Pressure watch: <gauge> rising xN, unexplained", "a UHV gauge above its usual level, not explained by a valve moved or the logbook",
                     "%g x its usual level for %d min; gauges usually below %g mbar; a valve moved up to %g h before explains it" % (
                         pressurewatch.RATIO, pressurewatch.HOLD, pressurewatch.UHV, pressurewatch.VALVE_BEFORE / 3600),
                     "next hourly run", "pressure watch, every hour at :10", "suai/pressurewatch.py"),
                   m("Pressure watch: <gauge> WORSE: ...", "a gauge of an episode mailed before rises further: once per episode",
                     "its DMS limit, or %d x its usual level without one" % pressurewatch.WORSE_FACTOR,
                     "next hourly run", "pressure watch, every hour at :10", "suai/pressurewatch.py"),
                   m("Pressure watch: <gauge> back to its usual level", "the end of an episode mailed before, with its peak and length",
                     "%d min back at the usual level" % pressurewatch.GAP, "next hourly run", "pressure watch, every hour at :10", "suai/pressurewatch.py"),
                   m("DMS limits: ...", "pumps, valves, cryotraps, RGA peaks and pressures of the nitrogen tanks outside a DMS condition that mails, "
                     "not shelved there; a gauge pressure from %g x its limit, an RGA peak only above its limit, and not while the analyser does not measure (filament broken: its peaks 2, 18, 28, 32, 44 read negative a quarter of the time or more over %d h); a turbo pump in standby is not told while it turns at its own standby speed (from %.0f %% of it)" % (
                         status.PRESSURE_MARGIN, status.RGA_WINDOW // 3600, 100 * status.STANDBY_NEAR),
                     "the DMS condition is false", "half the DMS delay", live + "; %d mails a day at most, a break told once" % dmsmail.MAX_A_DAY, "suai/dmsmail.py"),
                   m("Gas analyser: <analyser> not measuring, filament possibly broken", "an analyser whose peaks 2, 18, 28, 32, 44 (never negative when it measures) "
                     "are noise around zero; its DMS limits are not followed meanwhile; a second mail says when it measures again",
                     "%.0f %% or more of their readings negative over %d h (again below %.0f %%)" % (100 * status.RGA_OFF, status.RGA_WINDOW // 3600, 100 * status.RGA_ON),
                     "at once", live + "; once", "suai/status.py"),
                   m("Unsteady reading (vacuum / HVAC / nitrogen tank): ...", "a reading with a DMS limit swings much more than in the week before, "
                     "still inside the limit (WE cryotrap, 19-24 Dec 2026)", "%g x its usual spread in each of the last %d parts of %d h, %.0f %% of the way to the limit" % (
                         swing.RATIO, swing.PARTS, swing.PART // 3600, 100 * swing.SHARE), "%d h" % (swing.PARTS * swing.PART // 3600),
                     "status watch, every hour; told once", "suai/swing.py"),
                   m("Repeated pressure dips / peaks: <gauges>", "a gauge of the plant, at any pressure below air, leaves its level by a small amount and comes back to it, again and again "
                     "(IB tower, April 2026: dips of 12 % for 50 min, far inside every limit)", "%d transients of the same direction and of a similar size in %d h; "
                     "a transient = %.0f %% and %g x the usual scatter away from the level of the %d h before, for %d min to %d h" % (
                         repeats.N, repeats.WINDOW // 3600, 100 * repeats.MIN_REL, repeats.K_NOISE, repeats.LEVEL_H, repeats.MIN_LEN, repeats.MAX_LEN // 60),
                     "the third transient", "status watch, every hour; told once for as long as it goes on", "suai/repeats.py"),
                   m("Forecast: pressure / temperature ... at its DMS limit in about N h",
                     "a steady trend of the last %d h meets a DMS limit; HVAC temperatures too" % forecast.WINDOW,
                     "%d h or less" % forecast.HORIZON, "next hourly check", "status watch, every hour", "suai/forecast.py"),
                   m("Air-leak watch: possible air leak: ...", "a rise of the air masses (28, 32, 18) of a residual-gas analyser", "air ratio %g sigma and air peak %g sigma above the baseline, %d days in a row" % (
                     leak.Z_RATIO, leak.Z_PEAK, leak.N_START),
                     "next daily run", "leak watch, every day at 03:30", "suai/leakwatch.py"),
                   m("Air-leak watch: RGA without spectrum: ...", "an analyser reads masses 28, 32 and 18 alike or zero (filament?): an instrument fault",
                     "the last 2 days, or half of the last 21", "next daily run", "leak watch, every day at 03:30", "suai/leakwatch.py"),
                   m("Air-leak watch: RGA without usable data: ...", "an analyser gives no clean data: the leak watch is blind there (and 'RGA data back' when it is evaluated again)",
                     "%d days without clean data" % leakwatch.STALE, "next daily run", "leak watch, every day at 03:30", "suai/leakwatch.py"),
                   m("Air-leak watch: RGA data back: ...", "an analyser told as without usable data is evaluated again", "clean data again",
                     "next daily run", "leak watch, every day at 03:30", "suai/leakwatch.py"),
                   m("Air-leak watch: alarm ended: ...", "the air masses of an analyser told as a possible leak are back at their baseline",
                     "air ratio and air peak back below their thresholds", "next daily run", "leak watch, every day at 03:30", "suai/leakwatch.py"),
                   m("Tower venting: venting change", "the venting airflow of a tower starts or stops", "%g L/s for %d min" % (ventwatch.VENT_ON, ventwatch.MIN_VENT),
                     "%d min" % ventwatch.MIN_VENT, "venting watch, every 10 min", "suai/ventwatch.py"),
                   m("Tower venting: ...", "humidity or temperature of the venting air moves more than usual",
                     "%g times the usual move, at least %g %%RH or %g °C" % (ventwatch.MARGIN, ventwatch.FLOOR["hum"], ventwatch.FLOOR["temp"]),
                     "1 h window", "venting watch, every 10 min", "suai/ventwatch.py")] + com("VACUUM", "")[:1],
        "CLEAN ROOMS": [m("Clean room ...: NO OVERPRESSURE against the Main Hall", "the daily level of a clean room above the Main Hall falls below",
                          "%g Pa" % cleanwatch.MIN_LEVEL, "next daily run", "clean-room watch, every day at 03:30", "suai/cleanwatch.py"),
                        m("Central Building Main Hall BELOW outside pressure", "the Main Hall below outside for more than a share of the last day",
                          "%.0f %% of the day" % (100 * cleanwatch.HALL_SHARE), "next daily run", "clean-room watch, every day at 03:30", "suai/cleanwatch.py"),
                        m("Particle counter ...: FLOW ERROR", "a particle counter in an error state (flow, laser...); its return to OK is "
                          "not mailed (weekly report)", "any error state", "%d min" % (cleanwatch.COUNTER_HOLD // 60),
                          "status watch, every %d min" % (cleanwatch.COUNTER_EVERY // 60), "suai/cleanwatch.py")] + com("CLEAN ROOMS", ""),
        "O2 SENSORS": [m("O2 ALARM: <building>", "the oxygen alarm of a building (VAC_<building>_O2_ALARM) is on, with its lowest readings",
                         "alarm not 0", "%d s" % statuswatch.O2_AFTER, live, "config/status_rules.csv")] + com("O2 SENSORS", ""),
        "NITROGEN TANKS": [m("Nitrogen tank ...: LEVEL BELOW THE DMS LIMIT", "the level of a tank (median of the last hour, so a spike of the sensor does not count) below the operators' low limit of the DMS; once a day per tank",
                             "below the DMS limit", "median of 1 h", "status watch, every hour", "suai/tanks.py"),
                           m("Forecast: Nitrogen tank ... at its DMS limit in about N days", "at its use per day the tank reaches the DMS low limit soon",
                             "%g days or less, and the usual weekly refill not before the limit" % forecast.TANK_DAYS, "next hourly check", "status watch, every hour", "suai/forecast.py")] + com("NITROGEN TANKS", "")[1:],
        "POWER SUPPLIES (UPS)": [m("UPS on battery: ...", "a UPS runs on its battery; a unit that had not recharged since its previous "
                                   "spell is said so", "battery work status on", statuswatch.delay_text(ups.ON_BATTERY_AFTER), live, "suai/ups.py"),
                                 m("UPS battery low: ...", "a UPS on battery reaches a low charge, before the UPS server switches off what it "
                                   "feeds at 20 %; gives the spells on battery of the day", "charge %.0f %% or below" % ups.LOW_CHARGE,
                                   "at once", live, "suai/ups.py"),
                                 m("POWER: ... on batteries, no generator", "a building without its normal supply while its UPS output is present",
                                   "mains below its usual level", statuswatch.delay_text(statuswatch.SUPPLY_AFTER), live, "suai/statuswatch.py"),
                                 m("POWER: Technical Building changeover switch did not transfer", "the Technical Building changeover switch did not transfer to the generator",
                                   "switch state 2", "%g min" % (statuswatch.SWITCH_AFTER / 60), live, "suai/statuswatch.py"),
                                 m("UPS not communicating: ...", "a UPS does not answer the UPS server", "communication status", "%d min" % (ups.SILENT_AFTER // 60), live, "suai/ups.py"),
                                 m("UPS server: N of M UPS not communicating", "several UPS do not answer at once", "communication status",
                                   "%d min" % (ups.SILENT_AFTER // 60), live, "suai/ups.py")] + com("POWER SUPPLIES (UPS)", "")[1:],
        "AIR CONDITIONING (HVAC)": [m("HVAC: ...", "a reading beyond its threshold (table below); a chiller that cycles by design is judged on its mean "
                                      "over one learned cycle, or on the reading itself %g °C beyond its usual top or bottom" % cycles.MARGIN,
                                      "per reading, below", "boilers %s, chilled water %s, compressed air %s (WEB compressors 1 and 2, refill flows of NEB and WEB %s), air handling %s, rooms %s, fuel %s" % tuple(
                                          statuswatch.delay_text(s) for s in (hv["Boiler"], hv["Chilled water"], hv["Air compressor"],
                                                                              min(statuswatch.HVAC_FAST.values()), hv["Air handling"], hv["Room"], hv["Fuel"])),
                                      live + "; a reading mailed is not mailed again within %g h" % (statuswatch.REMAIL_AFTER / 3600), "config/status_rules.csv"),
                                    m("HVAC loops: ...", "a regulation loop (temperature, humidity or pressure of a building or a laboratory) further than its "
                                      "tolerance from its setpoint (tolerances below), or its controller alarm on",
                                      "%.0f %% of the last %g h away; alarm %d min" % (100 * hvac.LOOP_BAD, hvac.LOOP_WINDOW / 3600, hvac.LOOP_ALARM),
                                      "%g h window" % (hvac.LOOP_WINDOW / 3600), "status watch, every %d min; a loop mailed is not mailed again within %g h" % (
                                          hvac.LOOP_EVERY // 60, hvac.LOOP_REMAIL / 3600), "config/hvac.csv")] + com("AIR CONDITIONING (HVAC)", "")[1:],
        "ALL": [m("Limit set by a person: <channel> at or above / below <value>", "a reading passes a limit that a person set on the "
                       "knowledge page; its level is the one that person gave (MEDIUM shown here is only the usual one); added to SuAI's own rules and to the DMS, replacing none; once per episode",
                       "the value the person gave", "%d min" % (userlimits.HOLD // 60), live, "suai/userlimits.py"),
                m("Logbook: entry #N written after the alerts on <place>", "a logbook entry written after the alerts mailed about a place names "
                  "one of their units, or speaks of power, of work or of the same task at that place, and no mail about the place has shown it "
                  "(every alert mail already quotes, under IN THE LOGBOOK, the entries written before it). The local model reads the entry "
                  "against the alerts: the mail gives the passage it copied (kept only when it is in the entry word for word) and its reading; "
                  "an entry it reads as not related is not mailed. One mail for the alerts of the place", "an entry that fits", "looked for during %d h after an alert" % (logcross.FOLLOW // 3600),
                  "status watch, every %d min; the logbook listing of the day is read every %d min at most" % (
                      logcross.FOLLOW_CHECK // 60, logcross.FOLLOW_EVERY // 60), "suai/logcross.py"),
                m("More on <place>: N alerts, HH:MM to HH:MM UTC", "one event, one mail: the first alert about a place is mailed at once; an alert "
                  "about a place that had another alert in the last %g hours is kept (marked \"kept\" in the list of alerts) and the alerts kept "
                  "for the place go out together in this mail. A HIGH alert is never kept; an alert that names no place neither. An alert kept "
                  "that no other one joins is mailed as itself, late" % (pack.OPEN / 3600), "two alerts or more kept for the place",
                  "the place quiet for %d min, or %d min after the first alert kept" % (pack.QUIET // 60, pack.MAX // 60),
                  "the mail function of every task; sent by the status watch, every 30 s", "suai/pack.py"),
                m("Lost at once at HH:MM UTC: ...", "units of several tasks stop within one minute (one cause: network or power of an area): "
                  "one mail for all, in place of one per task; the losses of that minute are not mailed again. A unit that stopped in that minute "
                  "and is still short of its own delay comes with it, and so do the air-conditioning readings out of their limits at the same place "
                  "since the loss (they wait for this mail and have none of their own). Found when SuAI "
                  "comes back from a time without readings, the mail is \"Found missing after SuAI's N min without readings\": "
                  "when they stopped is unknown",
                  "%d s apart at most" % statuswatch.LOST_TOGETHER, "%d min" % comm, live, "suai/statuswatch.py"),
                m("Found missing after SuAI's N min without readings: ...", "units found silent when SuAI reads again after a time without readings "
                  "(its network, the servlet, a restart): when they stopped is unknown; one mail for all", "silent at the first reading", "%d min" % comm, live, "suai/statuswatch.py"),
                m("Channel servlet frozen: no new data for N min", "SuAI receives no new data at all", "no new value", "%d min" % (buffer.STALE // 60),
                  "buffer, continuously", "suai/buffer.py"),
                m("Channel servlet back", "data come again", "", "at once", "buffer, continuously", "suai/buffer.py"),
                m("SuAI was without network for N min", "SuAI's computer had no network (no route, no name lookup): it read no data "
                  "and sent no mail; the alerts due meanwhile follow, marked as late (kept up to %d days)" % mailer.OUTBOX_DAYS,
                  "no data for %d min" % (buffer.STALE // 60), "when the network is back", "buffer, continuously", "suai/buffer.py")],
    }


def cleanroom_sizes(data=None, file="cleanroom_thresholds.csv"):
    """[(sensor, field, value now, file value, change in force, proposal, label)] of the trained clean-room sizes, or of
    another file of suai.tuning (hvac.csv: the loop tolerances)."""
    from . import tuning
    cat = tuning.catalogue()
    tdb = tuning.open_db(data)
    try:
        ch = [r for r in tuning.rows(tdb) if r["file"] == file]
    finally:
        tdb.close()
    out = []
    for (f, key, field), c in sorted(cat.items()):
        if f != file:
            continue
        act = next((r for r in ch if r["key"] == key and r["field"] == field and r["state"] == "active"), None)
        prop = next((r for r in ch if r["key"] == key and r["field"] == field and r["state"] == "proposed"), None)
        out.append((key, field, tuning.fmt(act["new"]) if act else tuning.fmt(c["value"]), tuning.fmt(c["value"]), act, prop, c["label"]))
    return out


MAIL_OF = {"pressurewatch": "Pressure watch", "leak": "Air-leak watch: possible air leak", "ventwatch": "Tower venting",
           "cleanwatch.MIN_LEVEL": "Clean room ...: NO OVERPRESSURE", "cleanwatch.HALL_SHARE": "Central Building Main Hall BELOW outside",
           "tanks": "Nitrogen tank ...: LEVEL LOW", "ups.ON_BATTERY_AFTER": "UPS on battery", "ups.SILENT_AFTER": "UPS not communicating",
           "statuswatch.SUPPLY_AFTER": "POWER: ... on batteries", "statuswatch.SWITCH_AFTER": "POWER: changeover switch",
           "statuswatch.HVAC_AFTER": "HVAC: ...", "statuswatch.REMAIL_AFTER": "HVAC: ...", "cycles": "HVAC: ...", "hvac": "HVAC loops",
           "statuswatch.COMM_SILENT_AFTER": "...: not communicating", "statuswatch.NODATA_AFTER": "...: no data",
           "statuswatch.LOST_TOGETHER": "Lost at once", "buffer": "Channel servlet frozen"}


def mail_of(key):
    """The mail a threshold of the code belongs to: the longest prefix of its key in MAIL_OF."""
    parts = key.split(".")
    for n in range(len(parts), 0, -1):
        if ".".join(parts[:n]) in MAIL_OF:
            return MAIL_OF[".".join(parts[:n])]
    return ""


def code_settings(data=None):
    """{task: [row]} of the thresholds written in the code of the watches (suai.tuning.SETTINGS), with their value now,
    who set it, their earlier values and a suggestion waiting. A row: key, mail, label, unit, now, code, active, proposal,
    history [(date text, value, what)]."""
    from . import tuning
    tuning.apply_settings(data)
    cat = tuning.catalogue()
    db = tuning.open_db(data)
    try:
        ch = [r for r in tuning.rows(db) if r["file"] == "settings"]
    finally:
        db.close()
    out = collections.defaultdict(list)
    for task, key, label, unit, _less in tuning.SETTINGS:
        c = cat.get(("settings", key, "value"))
        if not c:
            continue
        mine = [r for r in ch if r["key"] == key]
        act = next((r for r in mine if r["state"] == "active"), None)
        prop = next((r for r in sorted(mine, key=lambda r: -r["created"]) if r["state"] == "proposed"), None)
        hist = [(_day(r["decided"] or r["created"]), tuning.fmt(r["new"]), "in force until then (%s), reverted%s" % (
                    "set by a person" if r["source"] == "person" else "suggested by SuAI", " by %s" % r["who"] if r["who"] else ""))
                for r in sorted(mine, key=lambda r: r["decided"] or r["created"]) if r["state"] == "reverted"]
        out[task].append(dict(key=key, mail=mail_of(key), label=label, unit=unit,
                              now=tuning.fmt(act["new"]) if act else tuning.fmt(c["value"]), code=tuning.fmt(c["value"]),
                              active=act, proposal=prop, history=hist))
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
            if abs(new - base) > lim:                          # far from the limit: a stop, a cut or a fault (the power of a
                continue                                       # board at 0 during the supply cuts), not a limit to tune
            new = float("%.4g" % new)
            basis = ("broke on %d of the last %d days (%d events); %.1f %% of the minute means were %s %s" % (
                len(days_of[r["channel"]]), days, sum(1 for ch, _ in ev if ch == r["channel"]), SUGGEST_Q, "below" if up else "above", tuning.fmt(q)))
            i = tuning.propose(db, "status_rules.csv", r["channel"], "limit", new, basis, source="learned", now=now, cat=cat)
            if i:
                made.append(i)
    finally:
        db.close()
    return made
