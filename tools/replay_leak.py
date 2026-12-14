#!/usr/bin/env python3
"""Replay the air-leak detector on the archive (trend data extracted in data/trend).

Clean data = RGA running, outside a window (1 h before, 12 h after) around every logged intervention and every
state change of a volume-separating valve (cryotrap VCRYO, large valves, central valves).
Prints the alarms per RGA and saves data/leak_replay.npy for plotting.
"""
import datetime as dt
import glob
import re
import sys

import numpy as np

sys.path.insert(0, ".")
sys.path.insert(0, "tools")
from suai import leak, rga
import slow_rise
import valve_events

EPOCH = dt.datetime(1980, 1, 6)
START = dt.datetime(2025, 8, 1)
RGAS = ["VAC_TOWERBS_RGAGd4", "VAC_LINK_DET_RGAGc4", "VAC_LINK_PR_RGAGe4", "VAC_TUBE1200W_RGAGa5",
        "VAC_TUBE1200N_RGAGa5", "VAC_RGA1500N_RGAGc4", "VAC_RGA1500N_RGAGe4", "VAC_RGA1500W_RGAGe4"]
VOLUME_VALVE = re.compile(r"^VAC_(CRYO(NI|NE|WI|WE)_VCRYOST|VALVEBIG(NI|NE|WI|WE)_ST|VALVECENTRAL_V\w+ST)$")


def date(day):
    return (START + dt.timedelta(days=float(day))).strftime("%d %b %Y")


def main():
    names, g, m = slow_rise.load()
    bad = slow_rise.intervention_mask(g)
    _, ev = valve_events.events("data/trend/valves", "2025-07-31", "2026-05-08")
    nv = 0
    for a, b, n, _x, _y in ev:
        if VOLUME_VALVE.match(n):
            bad |= (g >= a - 3600) & (g < b + 12 * 3600)
            nv += 1
    print("%d volume-valve changes and the logged interventions masked: %.1f %% of the time" % (nv, 100 * bad.mean()))
    g0 = slow_rise.gps(START)
    day = ((g - g0) // 86400).astype(int)
    out = {}
    for prefix in RGAS:
        run_ch = rga.running_channel(prefix, set(names))
        run = m[:, names.index(run_ch)]
        ok = ((run == 1) if run_ch.endswith("_RUNNING") else (run == 2)) & ~bad & (g >= g0)
        y = {k: m[:, names.index(rga.mass_channel(prefix, k))] for k in (28, 32, 18)}
        ok &= np.isfinite(y[28]) & np.isfinite(y[32]) & np.isfinite(y[18])
        ds, vals = [], {28: [], 32: [], 18: []}
        for d in np.unique(day[ok]):
            sel = ok & (day == d)
            if sel.sum() >= 240:
                ds.append(d + 0.5)
                for k in vals:
                    vals[k].append(np.median(y[k][sel]))
        rows, alarms = leak.detect_trend(ds, vals[28], vals[32], vals[18])
        nstuck = sum(r["stuck"] for r in rows)
        reasons = {}
        for r in rows:
            for e in r["ev"].values():
                if e["reason"]:
                    reasons[e["reason"]] = reasons.get(e["reason"], 0) + 1
        out[prefix] = {"days": np.array(ds), "m": {k: np.array(v) for k, v in vals.items()}, "rows": rows, "alarms": alarms}
        print("\n%s: %d clean days from %s to %s" % (prefix.replace("VAC_", ""), len(ds), date(ds[0]) if ds else "-", date(ds[-1]) if ds else "-"))
        for a in alarms:
            print("   ALARM starts %s, confirmed %s, %s, air peak up to +%.0f %% over 3 weeks" % (
                date(a["start"]), date(a["confirmed"]), "still on at the end of the data" if a["end"] is None else "ends " + date(a["end"]), 100 * a["growth"]))
        print("   stuck days: %d; evaluations skipped: %s" % (nstuck, reasons or "none"))
        if not alarms:
            print("   no alarm")
    np.save("data/leak_replay.npy", {"start": START.isoformat(), "rgas": out}, allow_pickle=True)


if __name__ == "__main__":
    main()
