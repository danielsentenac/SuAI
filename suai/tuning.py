"""Limits of the configuration files changed from what was learned: proposed by the local model, decided by a person.

Which limits can change (CATALOGUE): the numeric limit of a status rule (below, above, lt_min, ge_max) in
status_rules.csv, the tolerance of an air-conditioning loop in hvac.csv, and the trained dip and peak sizes of a
clean-room sensor in cleanroom_thresholds.csv. Nothing else: no rule is added, removed or switched off.

A change is kept on the supervisor computer (tuning.sqlite in the data folder), not written into config/, which a
deploy overwrites. The loaders of those three files lay the changes in force over the values of the file, so the
watch, the report and the pages all use them. Each change keeps the value of the file, who decided it and when; it
can be reverted. `python3 -m suai.tuning list` prints the changes in force, to carry them into config/ in the repository.

Bounds on a proposal: the new value is a number, a status limit moves by at most MAX_STATUS of its value, a
tolerance or a trained size by at most a factor MAX_FACTOR. A change that makes an alert less sensitive is marked so.
"""
import argparse
import csv
import os
import pathlib
import re
import sqlite3
import time

MAX_STATUS = 0.30       # a status limit moves by at most 30 % of its value
MAX_FACTOR = 2.0        # a tolerance or a trained size is at most doubled or halved
SCHEMA = """
CREATE TABLE IF NOT EXISTS tunings (
    id INTEGER PRIMARY KEY,
    file TEXT NOT NULL, key TEXT NOT NULL, field TEXT NOT NULL,   -- e.g. status_rules.csv, INF_TB_HEATER_PRI_OUT_TE, limit
    old REAL NOT NULL, new REAL NOT NULL,                         -- value of the file when proposed, value proposed
    basis TEXT, state TEXT NOT NULL,                              -- proposed | active | refused | reverted
    source TEXT NOT NULL, created REAL NOT NULL, decided REAL, who TEXT
);
"""
ROOT = pathlib.Path(__file__).resolve().parent.parent


def data_dir():
    return pathlib.Path(os.environ.get("SUAI_DATA", "/var/lib/suai"))


def open_db(data=None, create=True):
    p = pathlib.Path(data or data_dir()) / "tuning.sqlite"
    if not create and not p.exists():
        return None
    db = sqlite3.connect(str(p), timeout=30)
    db.executescript(SCHEMA)
    return db


def _num(s):
    try:
        return float(str(s).strip())
    except ValueError:
        return None


def catalogue(config=None):
    """Every limit that may change: {(file, key, field): dict(value, label, less, kind)}; less = the direction
    ('higher' or 'lower') that makes the alert less sensitive."""
    config = pathlib.Path(config or ROOT / "config")
    out = {}
    p = config / "status_rules.csv"
    if p.exists():
        from .status import follow_dms
        with open(p, newline="") as f:
            for r in follow_dms(list(csv.DictReader(f))):             # the base is the DMS limit when there is one
                v = _num(r.get("limit", ""))
                if r.get("rule") in ("below", "lt_min", "above", "ge_max") and v is not None:
                    low = r["rule"] in ("below", "lt_min")
                    out[("status_rules.csv", r["channel"], "limit")] = dict(
                        value=v, label="%s, %s: alert when %s %g%s" % (r["category"], re.sub(r" from \S+ \(DMS\)$", "", r["label"]),
                                                                     "below" if low else "at or above", v,
                                                                     "; DMS: " + dms_text(r["channel"]) if dms_text(r["channel"]) else ""),
                        less="lower" if low else "higher", kind="status")
    p = config / "hvac.csv"
    if p.exists():
        rows = [l.rstrip("\n").split(";") for l in open(p) if l.strip() and not l.startswith("#")]
        for r in (dict(zip(rows[0], x)) for x in rows[1:]):
            v = _num(r.get("tol", ""))
            if v is not None and r.get("value"):
                out[("hvac.csv", r["value"], "tol")] = dict(value=v, label="%s %s: tolerance around the setpoint, %g %s" % (
                    r["place"], r["label"], v, r.get("unit", "")), less="higher", kind="size")
    p = config / "cleanroom_thresholds.csv"
    if p.exists():
        for r in csv.DictReader((l for l in open(p) if not l.startswith("#")), delimiter=";"):
            for field, what in (("dip_pa", "dip"), ("peak_pa", "peak")):
                v = _num(r.get(field, ""))
                if v is not None:
                    out[("cleanroom_thresholds.csv", r["sensor"], field)] = dict(
                        value=v, label="%s: size from which a pressure %s counts, %g Pa" % (r["sensor"], what, v), less="higher", kind="size")
    try:                                                              # the level of an alert that repeats week after week
        rep, keys = repeated(), set()
        db = open_db(create=False)
        if db is not None:
            keys = {k for k, in db.execute("SELECT DISTINCT key FROM tunings WHERE file=?", (LEVEL_FILE,))}
            db.close()
        from . import people
        for key in sorted(set(rep) | keys):
            name = people.file_level(as_subject(key))[0]
            out[(LEVEL_FILE, key, "level")] = dict(
                value=LEVELS[name], less="lower", kind="level", label="who receives this alert: %s in the file%s" % (
                    name, "; raised %d times in the last 7 days and %d in the 7 days before" % rep[key] if key in rep else ""))
    except Exception:
        pass
    for task, key, label, unit, less in SETTINGS:
        try:
            v = float(_default(key))
        except Exception:
            continue
        out[("settings", key, "value")] = dict(value=v, label="%s: %s %g %s" % (task.capitalize(), label, v, unit), less=less, kind="size",
                                               task=task, unit=unit, text=label, integer=isinstance(_default(key), int))
    return out


# Thresholds written in the code of the watches that can be changed like the limits of the files (file "settings",
# key "module.NAME" or "module.NAME.key" for a dict, field "value"): (task, key, label, unit, less sensitive when).
# Each watch lays the values in force over its constants when it starts (apply_settings); the status watch also when a
# decision is taken.
SETTINGS = (
    ("ALL", "statuswatch.COMM_SILENT_AFTER", "a rack or an instrument silent this long before the mail", "s", "higher"),
    ("ALL", "statuswatch.NODATA_AFTER", "a channel without data this long counts as lost (and mails where it is watched)", "s", "higher"),
    ("ALL", "statuswatch.LOST_TOGETHER", "units of several tasks lost within this of each other share one mail", "s", "lower"),
    ("ALL", "buffer.STALE", "the channel servlet gives no new data for this long", "s", "higher"),
    ("VACUUM", "pressurewatch.RATIO", "pressure watch: a gauge this many times above its usual level", "x", "higher"),
    ("VACUUM", "pressurewatch.HOLD", "pressure watch: for this long", "min", "higher"),
    ("VACUUM", "pressurewatch.UHV", "pressure watch: gauges followed when their usual reading is below", "mbar", "lower"),
    ("VACUUM", "pressurewatch.VALVE_BEFORE", "pressure watch: a valve moved this long before explains the rise", "s", "higher"),
    ("VACUUM", "leak.Z_RATIO", "air-leak watch: air ratio (28 or 32 over 18) this many sigmas above its baseline", "sigma", "higher"),
    ("VACUUM", "leak.Z_PEAK", "air-leak watch: and the air peak this many sigmas above", "sigma", "higher"),
    ("VACUUM", "leak.N_START", "air-leak watch: high on this many days in a row before the mail", "days", "higher"),
    ("VACUUM", "ventwatch.VENT_ON", "tower venting: a venting is an airflow above", "L/s", "higher"),
    ("VACUUM", "ventwatch.MIN_VENT", "tower venting: for this long", "min", "higher"),
    ("VACUUM", "ventwatch.MARGIN", "venting air: a move this many times its usual size", "x", "higher"),
    ("VACUUM", "ventwatch.FLOOR.hum", "venting air: and at least this much humidity", "%RH", "higher"),
    ("VACUUM", "ventwatch.FLOOR.temp", "venting air: and at least this much temperature", "°C", "higher"),
    ("CLEAN ROOMS", "cleanwatch.MIN_LEVEL", "a clean room held less than this above the Main Hall (daily level)", "Pa", "lower"),
    ("CLEAN ROOMS", "cleanwatch.HALL_SHARE", "the Main Hall below outside for this share of the day", "", "higher"),
    ("NITROGEN TANKS", "tanks.LOW", "a tank below this share of the highest level seen (weekly report line; the mail follows the DMS limit)", "", "lower"),
    ("POWER SUPPLIES (UPS)", "ups.ON_BATTERY_AFTER", "a UPS on battery this long before the mail", "s", "higher"),
    ("POWER SUPPLIES (UPS)", "ups.SILENT_AFTER", "a UPS silent this long before the mail", "s", "higher"),
    ("POWER SUPPLIES (UPS)", "statuswatch.SUPPLY_AFTER", "a building without its normal supply this long before the mail", "s", "higher"),
    ("POWER SUPPLIES (UPS)", "statuswatch.SWITCH_AFTER", "the changeover switch not transferred this long before the mail", "s", "higher"),
    ("AIR CONDITIONING (HVAC)", "statuswatch.HVAC_AFTER.Boiler", "a boiler beyond its threshold this long before the mail", "s", "higher"),
    ("AIR CONDITIONING (HVAC)", "statuswatch.HVAC_AFTER.Chilled water", "a chiller beyond its threshold this long", "s", "higher"),
    ("AIR CONDITIONING (HVAC)", "statuswatch.HVAC_AFTER.Air compressor", "compressed air beyond its threshold this long", "s", "higher"),
    ("AIR CONDITIONING (HVAC)", "statuswatch.HVAC_AFTER.Air handling", "an air speed or a fan beyond its threshold this long", "s", "higher"),
    ("AIR CONDITIONING (HVAC)", "statuswatch.HVAC_AFTER.Room", "a room beyond its threshold this long", "s", "higher"),
    ("AIR CONDITIONING (HVAC)", "statuswatch.HVAC_AFTER.Fuel", "the fuel beyond its threshold this long", "s", "higher"),
    ("AIR CONDITIONING (HVAC)", "statuswatch.REMAIL_AFTER", "a reading mailed is not mailed again within", "s", "higher"),
    ("AIR CONDITIONING (HVAC)", "cycles.MARGIN", "a cycling chiller judged on the reading itself beyond its usual top or bottom by", "°C", "higher"),
    ("AIR CONDITIONING (HVAC)", "hvac.LOOP_WINDOW", "loops: judged over the last", "s", "higher"),
    ("AIR CONDITIONING (HVAC)", "hvac.LOOP_BAD", "loops: away from the setpoint for this share of the window", "", "higher"),
    ("AIR CONDITIONING (HVAC)", "hvac.LOOP_GOOD", "loops: the episode ends below this share", "", "lower"),
    ("AIR CONDITIONING (HVAC)", "hvac.LOOP_ALARM", "loops: controller alarm on this long", "min", "higher"),
    ("AIR CONDITIONING (HVAC)", "hvac.LOOP_REMAIL", "loops: a loop mailed is not mailed again within", "s", "higher"),
)
_ORIG = {}              # values written in the code, kept when a change is laid over them


def _get(key):
    import importlib
    mod, name, *sub = key.split(".", 2)
    v = getattr(importlib.import_module("suai." + mod), name)
    return v[sub[0]] if sub else v


def _default(key):
    return _ORIG.get(key, _get(key))


def apply_settings(data=None):
    """Lay the code thresholds changed on the Email rules page over the constants of the watches (a change reverted
    puts the value of the code back). Returns [(key, value now)] of the settings changed."""
    import importlib
    over = {k: n for (k, _f), (n, _o) in overlay("settings", data).items()}
    done = []
    for _t, key, *_ in SETTINGS:
        if key not in over and key not in _ORIG:
            continue
        mod, name, *sub = key.split(".", 2)
        m = importlib.import_module("suai." + mod)
        _ORIG.setdefault(key, _get(key))
        orig = _ORIG[key]
        val = (type(orig)(over[key]) if isinstance(orig, (int, float)) else over[key]) if key in over else orig
        if sub:
            getattr(m, name)[sub[0]] = val
        else:
            setattr(m, name, val)
        if key in over:
            done.append((key, val))
    return done


def dms_text(channel):
    from . import dms
    return dms.summary(channel)


LEVEL_FILE = "alert_levels"     # file name of the changes of level of an alert (key: the subject without its figures)
LEVELS = {"HIGH": 3.0, "MEDIUM": 2.0, "LOW": 1.0}
REPEAT = 7 * 86400              # an alert repeats when it was raised in the last 7 days and in the 7 days before
RESTORE_AFTER = 28 * 86400      # a lowered alert not raised for this long: the report says its level can be restored


def alert_times(data=None, back=60 * 86400, now=None):
    """{alert key: [times]} of the alerts raised (mailed or held back as already mailed) in the last weeks. An alert
    that names its units counts once for each ("ups on battery | n1500_ups1"), another one under its subject without
    its figures."""
    import json
    from . import people
    p = pathlib.Path(data or data_dir()) / "alerts.sqlite"
    out = {}
    if not p.exists():
        return out
    db = sqlite3.connect("file:%s?mode=ro" % p, uri=True, timeout=30)
    try:
        keyed = "keys" in [c[1] for c in db.execute("PRAGMA table_info(alerts)")]
        for t, subject, status, keys in db.execute("SELECT t, subject, status, %s FROM alerts WHERE t>? ORDER BY t" % ("keys" if keyed else "NULL"),
                                                   ((now or time.time()) - back,)):
            if not str(status).startswith("failed"):
                for k in (json.loads(keys) if keys else old_keys(subject)):
                    out.setdefault(k, []).append(t)
    except (sqlite3.Error, ValueError):
        pass
    finally:
        db.close()
    return out


FAMILIES = ("ups on battery", "ups not communicating", "ups battery low", "hvac loops")


def old_keys(subject):
    """The keys of an alert kept before its units were kept with it (26 Dec 2026): read from the subject for the
    alerts that list their units, the subject without its figures for the others."""
    from . import people
    key = people.key_of(subject)
    head, _, rest = key.partition(": ")
    if head not in FAMILIES or not rest:
        return [key]
    items = [i.strip() for i in rest.split("; already silent")[0].replace(" and # more", "").replace(";", ",").split(",")]
    return ["%s | %s" % (head, i) for i in items if i]


def as_subject(key):
    """An alert key read as a subject, to find its level in the file ("ups on battery | n1500_ups1")."""
    return key.replace(" | ", ": ", 1)


def repeated(data=None, now=None):
    """{alert key: (times raised in the last 7 days, in the 7 days before)} of the alerts raised in both, the ones
    whose level never changes (people.FIXED) and the ones that tell a new event each time (people.EVENTS) left out."""
    from . import people
    now = now or time.time()
    out = {}
    for key, ts in alert_times(data, 2 * REPEAT, now).items():
        a, b = sum(t > now - REPEAT for t in ts), sum(t <= now - REPEAT for t in ts)
        if a and b and not people.fixed(as_subject(key)) and not people.event(as_subject(key)):
            out[key] = (a, b)
    return out


def show(file, v):
    """A value as shown to people: the name of the level for a change of level, the number otherwise."""
    if file == LEVEL_FILE:
        return {x: n for n, x in LEVELS.items()}.get(v, fmt(v))
    return fmt(v)


def level_material(cat):
    """The alerts that repeat and whose level can be lowered, for the model: one line each."""
    return "\n".join("%s | %s | %s | now %g (%s) | %s; value 2 = MEDIUM, 1 = LOW: fewer people receive it" % (
        k[0], k[1], k[2], c["value"], show(k[0], c["value"]), c["label"]) for k, c in sorted(cat.items())
        if k[0] == LEVEL_FILE and c["value"] > 1 and "raised" in c["label"])


def check(cat, file, key, field, new, person=False):
    """Why a proposed value is not allowed ('' when it is). The bounds on the move (MAX_STATUS, MAX_FACTOR) hold for the
    suggestions of SuAI; a registered person may set any valid value (kept with the name and the reason, revertible)."""
    c = cat.get((file, key, field))
    if c is None:
        return "not a limit that can change"
    if new is None:
        return "not a number"
    old = c["value"]
    if c.get("integer") and new != int(new):
        return "a whole number is needed"
    if c.get("unit") == "" and file == "settings" and not 0 < new < 1:
        return "a share between 0 and 1 is needed"
    if new == old:
        return "same value as the file"
    if c["kind"] == "level":
        if new not in LEVELS.values():
            return "a level is 1 (LOW), 2 (MEDIUM) or 3 (HIGH)"
        return "" if person or new < old else "SuAI only proposes to lower the level of an alert that repeats"
    if c["kind"] != "status" and new <= 0:
        return "a positive value is needed"
    if person:
        return ""
    if c["kind"] == "status":
        if old == 0 or abs(new - old) > MAX_STATUS * abs(old):
            return "moves by more than %.0f %% of the value of the file" % (100 * MAX_STATUS)
    elif new <= 0 or not (old / MAX_FACTOR <= new <= old * MAX_FACTOR):
        return "more than a factor %g from the value of the file" % MAX_FACTOR
    return ""


def follows_dms(channel):
    """True when the DMS has an alarm limit on this channel (not shelved, not a sensor-range check)."""
    from . import dms
    return any(not l["shelved"] and l["flag"] not in dms.SANITY for l in dms.limits(channel))


def less_sensitive(cat, file, key, field, new, old=None):
    """old: the value the change was proposed against (the limit may have moved since), else the value of today."""
    c = cat[(file, key, field)]
    return (new > (c["value"] if old is None else old)) == (c["less"] == "higher")


def newest(rows):
    """The waiting proposals with only the newest of each limit and source: the older ones were replaced by it."""
    last = {}
    for r in rows:
        if r["state"] == "proposed":
            last[(r["file"], r["key"], r["field"], r["source"])] = r["id"]
    return [r for r in rows if r["state"] != "proposed" or last[(r["file"], r["key"], r["field"], r["source"])] == r["id"]]


def propose(db, file, key, field, new, basis="", source="thor", now=None, cat=None):
    """Store a proposal; None when it is not allowed or already made (whatever was decided)."""
    cat = cat if cat is not None else catalogue()
    new = _num(new)
    if check(cat, file, key, field, new, person=source == "person"):
        return None
    if source != "person" and file == "status_rules.csv" and follows_dms(key) and less_sensitive(cat, file, key, field, new):
        return None                                # SuAI follows the DMS: it does not propose to be less strict than it
    if db.execute("SELECT 1 FROM tunings WHERE file=? AND key=? AND field=? AND new=?", (file, key, field, new)).fetchone():
        return None
    if source != "person":                         # one proposal waiting for a limit: brought up to date, not one more a day
        row = db.execute("SELECT id FROM tunings WHERE file=? AND key=? AND field=? AND state='proposed' AND source=? ORDER BY id DESC",
                         (file, key, field, source)).fetchone()
        if row:
            db.execute("UPDATE tunings SET old=?, new=?, basis=?, created=? WHERE id=?",
                       (cat[(file, key, field)]["value"], new, basis, now or time.time(), row[0]))
            db.commit()
            return None
    c = db.execute("INSERT INTO tunings (file, key, field, old, new, basis, state, source, created) VALUES (?,?,?,?,?,?,?,?,?)",
                   (file, key, field, cat[(file, key, field)]["value"], new, basis, "proposed", source, now or time.time()))
    db.commit()
    return c.lastrowid


REPLACED = "older proposal, replaced by"


def rows(db, state=None):
    cols = ("id", "file", "key", "field", "old", "new", "basis", "state", "source", "created", "decided", "who")
    q = "SELECT %s FROM tunings %s ORDER BY id" % (", ".join(cols), "WHERE state=?" if state else "")
    return [dict(zip(cols, r)) for r in db.execute(q, (state,) if state else ())]


def decide(db, i, state, who, now=None):
    """accept -> active (any other change in force on the same limit is reverted), refuse -> refused,
    revert -> reverted. Returns True when something changed."""
    r = db.execute("SELECT file, key, field, state FROM tunings WHERE id=?", (i,)).fetchone()
    if not r:
        return False
    allowed = {"active": ("proposed", "refused", "reverted"), "refused": ("proposed",), "reverted": ("active",)}
    if r[3] not in allowed[state]:
        return False
    now = now or time.time()
    if state == "active":
        db.execute("UPDATE tunings SET state='reverted', decided=?, who=? WHERE file=? AND key=? AND field=? AND state='active'",
                   (now, who, r[0], r[1], r[2]))
    if r[3] == "proposed":                         # the older proposals still waiting for the same limit go with it
        db.execute("UPDATE tunings SET state='refused', decided=?, who=? WHERE file=? AND key=? AND field=? AND state='proposed' AND id<?",
                   (now, "%s (%s change %d)" % (who, REPLACED, i), r[0], r[1], r[2], i))
    db.execute("UPDATE tunings SET state=?, decided=?, who=? WHERE id=?", (state, now, who, i))
    db.commit()
    return True


def overlay(file, data=None):
    """Changes in force for one file: {(key, field): (new, old)}. Empty when there is no tuning database."""
    db = open_db(data, create=False)
    if db is None:
        return {}
    try:
        return {(k, f): (n, o) for k, f, n, o in db.execute(
            "SELECT key, field, new, old FROM tunings WHERE file=? AND state='active'", (file,))}
    except sqlite3.Error:
        return {}
    finally:
        db.close()


def version(data=None):
    """Changes whenever a decision is taken: the watch reloads its rules then."""
    db = open_db(data, create=False)
    if db is None:
        return None
    try:
        return db.execute("SELECT COUNT(*), MAX(decided) FROM tunings").fetchone()
    finally:
        db.close()


def fmt(v):
    return "%g" % v


def describe(r, cat=None):
    cat = cat if cat is not None else catalogue()
    c = cat.get((r["file"], r["key"], r["field"]))
    less = c is not None and less_sensitive(cat, r["file"], r["key"], r["field"], r["new"], r["old"])
    words = ("fewer people receive it", "more people receive it") if r["file"] == LEVEL_FILE else ("alert LESS sensitive", "alert more sensitive")
    return "%s %s %s: %s -> %s%s%s" % (r["file"], r["key"], r["field"], show(r["file"], r["old"]), show(r["file"], r["new"]),
                                       "  (%s)" % words[0] if less else "  (%s)" % words[1] if c else "",
                                       "" if c else "  (limit no longer in the file)")


def material(cat, text, limit=60):
    """The limits named in a text (report, habits), for the model: one line each."""
    out = [(k, c) for k, c in cat.items() if k[1] in text][:limit]
    return "\n".join("%s | %s | %s | now %s | %s; less sensitive if %s" % (k[0], k[1], k[2], fmt(c["value"]), c["label"], c["less"])
                     for k, c in out)


def chapter(db, cat=None):
    """Lines for the KNOWLEDGE chapter of a report: changes in force and changes waiting."""
    cat = cat if cat is not None else catalogue()
    act, prop = rows(db, "active"), newest(rows(db, "proposed"))
    if not act and not prop:
        return ""
    out = ["", "LIMITS CHANGED FROM THE CONFIGURATION FILES (%d in force; the watch, the report and the pages use them)" % len(act)]
    out += ["  change %d  %s   accepted by %s, %s" % (r["id"], describe(r, cat), r["who"] or "?", time.strftime("%Y-%m-%d", time.gmtime(r["decided"])))
            for r in act]
    if prop:
        out += ["", "LIMIT CHANGES PROPOSED BY THE THOR, WAITING FOR YOUR DECISION (%d): accept or refuse them on the knowledge page" % len(prop)]
        for r in prop:
            out += ["  change %d  %s" % (r["id"], describe(r, cat))] + (["          drawn from: %s" % r["basis"]] if r["basis"] else [])
    try:                                           # a lowered alert that stopped: its level can go back
        seen, now = alert_times(), time.time()
        quiet = [r for r in act if r["file"] == LEVEL_FILE and now - max(seen.get(r["key"], []) + [r["decided"] or 0]) > RESTORE_AFTER]
        if quiet:
            out += ["", "ALERTS WITH A LOWERED LEVEL NOT RAISED FOR %d WEEKS: revert the change on the knowledge page to restore the level" % (RESTORE_AFTER // 604800)]
            out += ["  change %d  %s" % (r["id"], r["key"]) for r in quiet]
    except Exception:
        pass
    return "\n".join(out) + "\n"


def main():
    p = argparse.ArgumentParser(prog="suai.tuning")
    p.add_argument("cmd", choices=("list",))
    p.add_argument("--data", default=str(data_dir()))
    a = p.parse_args()
    db = open_db(a.data)
    cat = catalogue()
    for state in ("active", "proposed"):
        print("%s:" % ("IN FORCE (carry these into config/ in the repository)" if state == "active" else "PROPOSED"))
        for r in rows(db, state):
            print("  %d  %s   by %s, %s" % (r["id"], describe(r, cat), r["who"] or r["source"],
                                           time.strftime("%Y-%m-%d", time.gmtime(r["decided"] or r["created"]))))


if __name__ == "__main__":
    main()
