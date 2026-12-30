"""Instrument status rules, taken from the Vacuum Supervisor app's notification conditions.

A rule file (config/status_rules.csv) has one row per channel: category, label, channel, rule, limit.
`evaluate` returns the rows whose current value breaks the rule. Values that are missing or invalid
("---", 255, NOTEXIST, TIMOUT, NaN) are reported separately as "no data", never as an anomaly.
"""
import csv
import math
import re
import time

from . import jchv

INVALID = {"---", "255", "...", ""}


PRESSURE_MARGIN = 0.5      # pressure upper limits at this fraction of the DMS limit


def pressure_margin(channel):
    """The share of the DMS upper limit from which SuAI tells a pressure: PRESSURE_MARGIN for a gauge; 1 for a peak of a
    residual gas analyser (VAC_<unit>_RGA<gauge>_<mass>), which is fine as long as it is below its DMS limit."""
    return 1.0 if "_RGA" in channel else PRESSURE_MARGIN


def follow_dms(rules):
    """Numeric limits on the DMS bound of the same side, refreshed every day (suai.dms): SuAI's limits were aligned on
    the DMS on 18 Dec 2026 and follow it since. A rule whose channel has no DMS bound keeps the value of the file.
    A pressure upper limit is set a little stricter than the DMS (PRESSURE_MARGIN: 1e-7 in the DMS gives 5e-8), so that
    SuAI sees a rise before the operators' flag; it follows the DMS when the DMS is changed, up or down."""
    from . import dms
    for r in rules:
        if r.get("rule") in ("below", "lt_min", "above", "ge_max") and r.get("limit"):
            ref = dms.bound(r["channel"], "lo" if r["rule"] in ("below", "lt_min") else "hi")
            if ref is not None and r.get("category") == "Pressure" and r["rule"] in ("above", "ge_max") and pressure_margin(r["channel"]) != 1:
                r["dms_limit"], ref = "%g" % ref, float("%.2g" % (ref * PRESSURE_MARGIN))
            if ref is not None and "%g" % ref != "%g" % float(r["limit"]):
                if not (r["category"] == "Boiler" and r["rule"] == "above" and ref >= 100):
                    r["limit"], r["csv_limit"] = "%g" % ref, r["limit"]
    return rules


def shelved(path="config/shelved.csv"):
    """{channel: (reason, who, since)} of the rules put aside by a person (config/shelved.csv): a status that says
    nothing, the plant never having wired it. A shelved rule is not judged: no event, no mail, no line in a report."""
    import pathlib
    p, out = pathlib.Path(path), {}
    if p.exists():
        for line in p.read_text().splitlines():
            part = [x.strip() for x in line.split(";")]
            if len(part) >= 2 and part[0] and not line.startswith("#") and part[0] != "channel":
                out[part[0]] = tuple((part[1:] + ["", ""])[:3])
    return out


def load_rules(path):
    """The rules of the file, on the limits of the DMS (follow_dms), with the limits changed from what was learned
    (suai.tuning) laid over them."""
    import pathlib
    from . import tuning
    off = shelved(pathlib.Path(path).parent / "shelved.csv")
    with open(path, newline="") as f:
        rules = follow_dms([r for r in csv.DictReader(f) if r["channel"] not in off])
    over = tuning.overlay(pathlib.Path(path).name)
    for r in rules:
        if (r["channel"], "limit") in over:
            r["limit"], r["file_limit"] = "%g" % over[(r["channel"], "limit")][0], r.get("limit", "")
    return rules


RGA_WINDOW = 6 * 3600      # an analyser is judged on the readings of its main peaks over this long
RGA_MAIN = ("002", "018", "028", "032", "044")   # the peaks that should never read negative (said 26 Dec 2026)
RGA_OFF = 0.25             # not measuring from this share of negative readings (noise around zero gives a half)
RGA_ON = 0.05              # measuring again below this share
RGA_ENOUGH = 50            # readings needed to judge (ten scans of the five peaks)
NEGATIVE = {}              # analyser -> time since which it is taken as not measuring (kept by the status watch)
_SCAN = {}                 # analyser -> its main peaks at the last scan counted
_SEEN = {}                 # analyser -> [(time, main peaks read, of which negative)] over the window


def analyser(channel):
    """The residual gas analyser whose peak this channel is (VAC_<unit>_RGA<gauge>_<mass>), None for another channel."""
    m = re.match(r"(VAC_\w+_RGA[A-Za-z0-9]+)_\d{3}$", channel)
    return m.group(1) if m else None


def main_peaks(channel):
    """The main peaks of the analyser whose peak this channel is: read with it, to judge whether it measures."""
    unit = analyser(channel)
    return ["%s_%s" % (unit, m) for m in RGA_MAIN] if unit else []


def not_measuring(channel, values, now):
    """True for a peak of an analyser that does not measure. An analyser without emission (BS tower, filament broken,
    Dec 2026) gives noise around zero on every mass: its main peaks read negative half of the time. A working analyser
    may read negative on its other peaks, and one negative reading is no proof: the analyser is taken as not
    measuring when RGA_OFF of the readings of its main peaks were negative over RGA_WINDOW, and as measuring again
    when that share falls below RGA_ON: nobody has to tell SuAI that the filament was replaced."""
    unit = analyser(channel)
    if not unit:
        return False
    seen = _SEEN.setdefault(unit, [])
    if not seen or seen[-1][0] != now:
        xs = [_num(values.get("%s_%s" % (unit, m))) for m in RGA_MAIN]
        xs = [x for x in xs if x is not None]
        if xs and xs != _SCAN.get(unit):          # a new scan: the watch reads faster than the analyser scans
            _SCAN[unit] = xs
            seen.append((now, len(xs), sum(x < 0 for x in xs)))
        while seen and seen[0][0] <= now - RGA_WINDOW:
            seen.pop(0)
    n, neg = sum(s[1] for s in seen), sum(s[2] for s in seen)
    if n >= RGA_ENOUGH:
        if neg >= RGA_OFF * n:
            NEGATIVE.setdefault(unit, seen[0][0])
        elif neg <= RGA_ON * n:
            NEGATIVE.pop(unit, None)
    return unit in NEGATIVE


def analyser_mail(unit, values, now, back=False):
    """Mail sent once when an analyser is found not measuring (and once when it measures again)."""
    name = unit[4:].replace("_", " ")
    seen = _SEEN.get(unit, [])
    n, neg = sum(s[1] for s in seen), sum(s[2] for s in seen)
    peaks = ["  %-28s %s" % (c[4:], values.get(c)) for c in main_peaks(unit + "_000") if values.get(c) is not None]
    if back:
        lines = ["The gas analyser %s measures again: its peaks 2, 18, 28, 32, 44 read positive (%d negative of the last %d readings, %d h)." % (
                     name, neg, n, RGA_WINDOW // 3600),
                 "Its DMS limits are followed again.", "", "Now:"] + peaks
        return "[SuAI] Gas analyser: %s measures again" % name, "\n".join(lines) + "\n"
    lines = ["The gas analyser %s does not seem to measure: its filament may be broken." % name, "",
             "Its peaks 2, 18, 28, 32, 44, which should never be negative, read negative in %d of the last %d readings (%.0f %%)," % (
                 neg, n, 100.0 * neg / n if n else 0),
             "since %s UTC or before: noise around zero, as without emission." % time.strftime("%d %b %Y %H:%M", time.gmtime(NEGATIVE.get(unit, now))),
             "", "Now:"] + peaks + [
             "", "Until these peaks read positive again (below %.0f %% negative over %d h), SuAI does not compare this analyser" % (100 * RGA_ON, RGA_WINDOW // 3600),
             "with its DMS limits: the values mean nothing. A mail will say when it measures again."]
    return "[SuAI] Gas analyser: %s not measuring, filament possibly broken" % name, "\n".join(lines) + "\n"


def _num(v):
    try:
        x = float(str(v).replace(" ", "").replace(",", "."))
    except (TypeError, ValueError):
        return None
    return None if math.isnan(x) else x


STANDBY_NEAR = 0.95         # a turbo pump in standby turns slower on purpose: its speed is normal from this share of its
                            # own set speed (400 for the link pumps, 546 for those of the squeezing detection, Dec 2026)
STANDBY_SHARE = 0.5         # without a set speed: from this share of the usual low limit


def standby_channel(channel):
    """The standby status of the turbo pump whose speed this channel is (1 = standby on), None for another channel."""
    return channel[:-len("_SPEED")] + "STYST" if channel.endswith("_SPEED") else None


def set_speed_channel(channel):
    """The speed the pump is asked to reach (the standby speed while in standby), None for another channel."""
    return channel[:-len("_SPEED")] + "_FSPEED" if channel.endswith("_SPEED") else None


def standby_speed(channel, value, low, values):
    """True for a speed below its limit that is normal: the pump is in standby (people put it there) and turns at its
    standby speed, which differs from pump to pump. A pump in standby that slows below it, or stops, is still reported."""
    name, x = standby_channel(channel), _num(value)
    if not name or x is None or _num(values.get(name)) != 1:
        return False
    wanted = _num(values.get(set_speed_channel(channel)))
    if wanted is not None and wanted > 0 and wanted != 255:
        return x >= STANDBY_NEAR * wanted
    try:
        return x > STANDBY_SHARE * float(low)
    except (TypeError, ValueError):
        return False


def breaks(rule, value, limit=""):
    """True if `value` breaks `rule`; None if the value is missing or invalid."""
    s = "" if value is None else str(value).strip()
    x = _num(s)
    if x is None or s in INVALID or x == 255 or "NOTEXIST" in s or "TIMOUT" in s:
        return None
    if rule.startswith("in:"):
        return any(x == float(c) for c in rule[3:].split("|"))
    if rule == "data":                  # only that the channel keeps coming (a line can truly read 0): never an anomaly
        return False
    if rule == "ne0":
        return x != 0
    if rule == "ne1":
        return x != 1
    if rule == "negative":
        return x < 0
    if rule in ("below", "above"):      # plant readings (HVAC): an exact 0 is a gap of the monitoring, not a reading
        if x == 0:
            return None
        return x < float(limit) if rule == "below" else x >= float(limit)
    if rule == "ge_max":
        return x >= float(limit)
    if rule == "lt_min":
        return x < float(limit)
    raise ValueError("unknown rule " + rule)


_CODES = None


def meaning(category, channel, value, path="config/error_codes.csv"):
    """Text of an error code ("Excess Current"), '' when the channel has no table or the code is not in it."""
    global _CODES
    if _CODES is None:
        _CODES = {}
        try:
            for line in open(path):
                parts = line.rstrip("\n").split(";")
                if len(parts) == 3 and not line.startswith("#") and parts[0] != "table":
                    _CODES[(parts[0], parts[1])] = parts[2]
        except OSError:
            pass
    x = _num("" if value is None else str(value).strip())
    if x is None or x != int(x):
        return ""
    code = str(int(x))
    if category == "Valve" and INVERTED_VALVE.match(channel):
        code = {"1": "2", "2": "1", "5": "6", "6": "5"}.get(code, code)
    if category in VALUES:
        return VALUES[category].get(code, VALUES[category].get("*", ""))
    table = ("TurboBoxVarian" if channel.startswith("VAC_CRYOLINK_") else "TurboBox") if channel.endswith("BERR") else \
        "Ionic" if category == "Ionic" and channel.endswith("ERRORST") else ""
    return _CODES.get((table, code), "")


# The two valves of each cryolink read the other way round from every other valve: 2 = open, 1 = closed (said on
# 30 Dec 2026, when both read 2 and were open; the golden state of the beam path asks 2 of the four of them and 1 of
# the other valves; the IB tower was cut from the PR link while they read 1, 23 Apr to 5 May 2026). On the IB cryolink
# Vs1 is on the IB tower side and Vs2 on the PR side. The codes "in fault" (5, 6) are taken as inverted the same way.
INVERTED_VALVE = re.compile(r"^VAC_CRYOLINK(IB|DET)_Vs[12]$")

# What a status is, in words, and what its values mean (texts of the Vacuum Supervisor app). "*" = any other value.
NOUN = {"Valve": "valve", "TurboBox": "turbo pump controller", "TurboBoxTemp": "turbo controller box temperature",
        "TurboTemp": "turbo pump temperature", "TurboPower": "turbo pump power", "Ionic": "ion pump", "Golden": "golden state", "Mains": "voltage of", "Grid": "ENEL voltage at", "Switch": "", "Board": "",
        "Heating (SICEM)": "bake-out heating", "Compressor": "compressor", "Compress Air": "compressed air", "Boiler": "boiler", "Chilled water": "chilled water", "Air compressor": "air compressor", "Room": "room", "Air handling": "air handling", "Pump state": "state of pump", "Temperature": "temperature", "Clean-room air": "clean room", "Fuel": "fuel", "RGA": "RGA",
        "Instrument com": "communication with", "Rack": "rack", "Safety action": "safety action"}
VALUES = {
    "Valve": {"0": "moving, or status not connected", "1": "open", "2": "closed", "3": "communication error", "4": "moving, in fault", "5": "open, in fault",
              "6": "closed, in fault", "7": "communication error, in fault"},
    "Rack": {"-1": "communication error", "-2": "communication error"},
    "Golden": {"0": "FAILURE, not in its reference state", "-1": "a channel is missing"},
    "TurboTemp": {"1": "excess temperature"}, "TurboBoxTemp": {"1": "excess temperature"},
    "TurboPower": {"*": "W, at or above its limit"},
    "Mains": {"*": "V peak: voltage absent or far below normal"},
    "Switch": {"1": "the switch has moved the load to the generator",
               "2": "grid present at the board but every outgoing line at zero, equipment on batteries only",
               "3": "no grid at the Technical Building 1 board", "-1": "a reading of the board is missing"},
    "Board": {"*": "W: the board takes almost no power, its supply is lost"},
    "Grid": {"*": "V: above 240 V (230 V nominal; generator 1 started at about 241 V on 10 Nov 2026)"},
    "Instrument com": {"1": "communication failure"},
    "Compress Air": {"*": "pressure not normal"},
    "Heating (SICEM)": {"1": "alarm"},
    "Safety action": {"1": "OFF (not armed)", "2": "TRIGGERED", "-1": "a channel is missing"},
}


def explain(category, label, channel, value, kind="anomaly", now=False):
    """One status in words: what it is, which one, what is wrong, with the channel and its value as reference.
    Example: "turbo pump controller CRYONE P2: Excess Current (VAC_CRYONE_P2BERR = 41)".
    now: the status is in this state at present, so what fails inside a golden state can be read and named."""
    name = ("%s %s" % (NOUN.get(category, category.lower()), label.strip().replace("COMPRESSAIR:", ""))).strip()
    if kind == "nodata":
        return "%s: no data (%s = %s)" % (name, channel, "no answer" if value in (None, "") else value)
    text = meaning(category, channel, value)
    if category in ("TurboPower", "Mains", "Grid", "Board"):                    # a measurement, not a code
        text = "%s %s" % (value, VALUES[category]["*"])
    out = "%s: %s (%s = %s)" % (name, text or "not normal", channel, value)
    if now and category == "Golden":
        from . import golden
        why = golden.detail(channel)
        out += ": " + why if why else ""
    return out


def evaluate(rules, values):
    """values: dict channel -> raw value. Returns (anomalies, nodata) as lists of (rule row, value)."""
    bad, nodata = [], []
    for r in rules:
        v = values.get(r["channel"])
        b = breaks(r["rule"], v, r.get("limit", ""))
        if b is None:
            nodata.append((r, v))
        elif b:
            bad.append((r, v))
    return bad, nodata


def main():
    import argparse
    p = argparse.ArgumentParser(description="Evaluate the status rules on live servlet values (read-only).")
    p.add_argument("--rules", default="config/status_rules.csv")
    a = p.parse_args()
    rules = load_rules(a.rules)
    names = sorted({r["channel"] for r in rules})
    try:
        vals, gps = jchv.latest(names)               # the buffer's reading, when it runs: no servlet session of its own
    except OSError:
        vals, gps = jchv.fetch(names)
    bad, nodata = evaluate(rules, dict(zip(names, vals)))
    print("gps %s: %d rules, %d anomalies, %d without data" % (gps, len(rules), len(bad), len(nodata)))
    for r, v in bad:
        print("ANOMALY  %-14s %-34s %-40s = %s" % (r["category"], r["label"], r["channel"], v))
    for r, v in nodata:
        print("no data  %-14s %-34s %-40s = %s" % (r["category"], r["label"], r["channel"], v))


if __name__ == "__main__":
    main()
