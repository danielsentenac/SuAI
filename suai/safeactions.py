"""Automatic safety actions of the vacuum server: Global Safety and LN2 Tank Safety.

The server (ModbusVac) closes valves by itself when gauges meet a condition: the arm, central and end-building
safeties close cryotrap and separation valves on a pressure rise, the tank safeties close a nitrogen tank valve
when the exhaust of a cryotrap gets cold. Each action has a state an operator can change in the Vacuum
Supervisor: ACTIVE (armed), OFF, TRIGGERED. This module only reads: it reports the state of each action over
the period, whether its gauges were in working state, and how far its inputs stayed from the trigger.
"""
import csv
import pathlib
import re
import time

import numpy as np

from .buffer import Store

STATE = {0: "ACTIVE", 1: "OFF", 2: "TRIGGERED", -1: "CHANNEL MISSING"}


def load(path="config/safe_actions.csv"):
    rows = list(csv.DictReader((l for l in open(path) if not l.startswith("#")), delimiter=";"))
    for r in rows:
        r["conds"] = []
        for c in r["inputs"].split("|"):
            m = re.match(r"\s*([-\d.e]+)\s*<\s*(\S+?)\s*<\s*([-\d.e]+)\s*$", c)
            if m:
                r["conds"].append((float(m.group(1)), m.group(2), float(m.group(3))))
        r["need"] = int(r["need"] or 1)
    return rows


def channels(rows):
    out = []
    for r in rows:
        out += [r["channel"]] + ([r["golden"]] if r["golden"] else []) + [c[1] for c in r["conds"]]
    return list(dict.fromkeys(out))


def _when(t):
    return time.strftime("%d %b %H:%M", time.gmtime(t))


def _spans(mask, t):
    """(start, end) times of the runs of True minutes."""
    out, i, n = [], 0, len(t)
    while i < n:
        if mask[i]:
            j = i
            while j + 1 < n and mask[j + 1]:
                j += 1
            out.append((float(t[i]), float(t[j]) + 60))
            i = j + 1
        else:
            i += 1
    return out


def _short(channel, names):
    return names.get(channel) or channel.replace("VAC_", "")


def measure(store, rows, now, days, names=None):
    """Per action: state now, minutes followed, spans OFF / TRIGGERED / missing, golden failures, and for each
    input the reading that came closest to the trigger range."""
    names = names or {}
    chans = channels(rows)
    r = store.read_minutes(chans, now - days * 86400, now)
    t = r["t"]
    col = {c: k for k, c in enumerate(chans)}
    out = []
    for a in rows:
        lo, hi = r["min"][:, col[a["channel"]]], r["max"][:, col[a["channel"]]]
        seen = np.isfinite(hi)
        d = dict(a, minutes=int(seen.sum()), since=float(t[seen][0]) if seen.any() else None,
                 now=int(hi[seen][-1]) if seen.any() else None,
                 off=_spans(seen & (hi == 1), t), triggered=_spans(seen & (hi == 2), t), missing=_spans(seen & (lo == -1), t),
                 golden=None, golden_bad=[], inputs=[], met=0)
        gauges_ok = np.ones(len(t), bool)                     # an action without golden flag has no gauge to wait for
        if a["golden"]:
            g = r["min"][:, col[a["golden"]]]
            gs = np.isfinite(g)
            d["golden"] = int(g[gs][-1]) if gs.any() else None
            d["golden_bad"] = _spans(gs & (g != 1), t)
            gauges_ok = gs & (g == 1)
        # OFF although nothing prevents arming it: it should be ACTIVE
        d["off_ready"] = _spans(seen & (hi == 1) & gauges_ok, t)
        d["off_other"] = _spans(seen & (hi == 1) & ~gauges_ok, t)
        d["should_arm"] = bool(d["now"] == 1 and (not a["golden"] or d["golden"] == 1))
        met = np.zeros(len(t), int)
        for low, ch, high in a["conds"]:
            vmin, vmax = r["min"][:, col[ch]], r["max"][:, col[ch]]
            ok = np.isfinite(vmax) & ((vmax > 0) | (low <= 0))    # a gauge that is off reads 0
            inside = ok & (vmax > low) & (vmin < high)
            met += inside
            item = {"channel": ch, "name": _short(ch, names), "low": low, "high": high, "minutes": int(ok.sum()),
                    "inside": int(inside.sum()), "status_channel": ch.endswith("ST")}
            if ok.any():
                if low > 0:                                    # a pressure: triggers when it rises above low
                    item["closest"] = float(np.nanmax(vmax))
                else:                                          # a temperature: triggers when it falls below high
                    item["closest"] = float(np.nanmin(vmin))
            d["inputs"].append(item)
        d["met"] = int((met >= a["need"]).sum())
        out.append(d)
    return out


def _span_text(spans, now):
    parts = []
    for s, e in spans[:4]:
        parts.append("%s to %s" % (_when(s), "now" if e >= now - 180 else _when(e)))
    return ", ".join(parts) + (" and %d more" % (len(spans) - 4) if len(spans) > 4 else "")


def problems(d, now):
    """What is worth a warning for one action."""
    out = []
    if d["minutes"] == 0:
        return ["no data"]
    if d["triggered"]:
        out.append("TRIGGERED %s" % _span_text(d["triggered"], now))
    if d["off_ready"]:
        out.append("NOT ARMED%s: should be ACTIVE (OFF %s)" % (
            " while all its gauges are in working state" if d["golden"] is not None else "", _span_text(d["off_ready"], now)))
    if d["off_other"]:
        out.append("OFF with one of its gauges not in working state (%s)" % _span_text(d["off_other"], now))
    if d["missing"]:
        out.append("a channel of the action is missing %s" % _span_text(d["missing"], now))
    if d["golden_bad"]:
        why = ""
        if d["golden"] == 0:                                   # still failing: name the gauge
            from . import golden
            why = golden.detail(d["channel"] + "_GOLDENST")
        out.append("one of its gauges not in working state %s%s" % (_span_text(d["golden_bad"], now), ": " + why if why else ""))
    if d["met"] and not d["triggered"]:
        out.append("trigger condition met for %d min without the action reported as triggered" % d["met"])
    return out


def section(rows, now, days, full=False):
    out = []
    arm = [d for d in rows if d.get("should_arm")]
    if arm:
        out += ["WARNING: %d safety action%s OFF now and should be ACTIVE: %s" % (
            len(arm), " is" if len(arm) == 1 else "s are", ", ".join(d["label"] for d in arm)), ""]
    for group in dict.fromkeys(d["group"] for d in rows):
        mine = [d for d in rows if d["group"] == group]
        out.append("%s  (%d actions of the vacuum server; ACTIVE = armed)" % (group, len(mine)))
        for d in mine:
            bad = problems(d, now)
            state = STATE.get(d["now"], "no data" if d["now"] is None else str(d["now"]))
            head = "  %-15s %-10s" % (d["label"], state)
            if d["minutes"] and not bad:
                head += " armed the whole time"
            out.append(head.rstrip())
            for b in bad:
                if b != "no data":
                    out.append("      -> %s" % b)
            margins = []
            for x in d["inputs"]:
                if x["status_channel"] or "closest" not in x:
                    continue
                if x["low"] > 0:
                    margins.append("%s max %.1e" % (x["name"], x["closest"]))
                else:
                    margins.append("%s min %.0f °C" % (x["name"], x["closest"]))
            first = d["inputs"][0] if d["inputs"] else None
            if first and (full or bad or d is mine[0] or first["low"] <= 0):
                rule = ("triggers above %.0e mbar on %d of %d gauges" % (first["low"], d["need"], len(d["inputs"])) if first["low"] > 0
                        else "triggers below %.0f °C" % first["high"])
                out.append("      closes %s; %s" % (d["closes"], rule))
            if margins:
                out.append("      closest to the trigger: %s" % ", ".join(margins))
            if d["note"]:
                out.append("      note: %s" % d["note"])
            if d["since"] and d["since"] > now - days * 86400 + 3600:
                out.append("      followed since %s only" % _when(d["since"]))
        out.append("")
    return "\n".join(out)


def report_section(data, now, days, full=False, config="config/safe_actions.csv", gauges="config/gauges.csv"):
    if not pathlib.Path(config).exists():
        return ""
    names = {}
    if pathlib.Path(gauges).exists():
        for g in csv.DictReader(l for l in open(gauges) if not l.startswith("#")):
            label = g["label"] if " " in g["label"] else "%s %s" % (g["volume"].replace("CRYO", "cryo "), g["label"])
            names[g["channel"]] = label
    for s in ("NI", "WI", "NE", "WE"):
        names["VAC_LN2%s_TT07_HEATER_OUT" % s] = "heater outlet"
        names["VAC_VALVEBIG%s_CRYO_TEMP" % s] = "cryotrap exhaust"
    return section(measure(Store(data), load(config), now, days, names), now, days, full)


if __name__ == "__main__":
    import argparse
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--data", default="/var/lib/suai")
    p.add_argument("--days", type=float, default=7)
    p.add_argument("--full", action="store_true")
    a = p.parse_args()
    print(report_section(a.data, time.time(), a.days, a.full))
