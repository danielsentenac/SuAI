#!/usr/bin/env python3
"""Test of the slow rise of the air peaks before the SR venting (15 Oct - 12 Dec 2025).

For each RGA and mass: daily medians while the RGA runs, logged interventions masked,
then a robust (Theil-Sen) exponential trend with a bootstrap interval, and the change
between the first and last two weeks. An air leak should raise 28, 32, 14 and 40 together
(N2:O2 about 3.7, Ar:N2 about 0.012) without raising 2, 18 and 44; a gain or temperature
drift raises everything alike.
"""
import csv
import datetime as dt
import glob
import sys

import numpy as np

sys.path.insert(0, ".")
from suai import rga

EPOCH = dt.datetime(1980, 1, 6)
T0, T1 = dt.datetime(2025, 10, 15), dt.datetime(2025, 12, 13)
CENTRAL = ["VAC_TOWERBS_RGAGd4", "VAC_LINK_DET_RGAGc4", "VAC_LINK_PR_RGAGe4"]
CONTROL = ["VAC_RGA1500N_RGAGc4", "VAC_RGA1500N_RGAGe4", "VAC_RGA1500W_RGAGe4", "VAC_TUBE1200N_RGAGa5", "VAC_TUBE1200W_RGAGa5"]
MASSES = [28, 32, 14, 40, 2, 18, 44]


def gps(d):
    return (d - EPOCH).total_seconds() + 18


def load():
    files = sorted(glob.glob("data/trend/leak_rga/trend_*.npz"))
    names = [str(n) for n in np.load(files[0])["names"]]
    g = np.concatenate([np.load(f)["gps"] for f in files])
    m = np.concatenate([np.load(f)["vmean"] for f in files])
    return names, g, m


def intervention_mask(g):
    bad = np.zeros(len(g), bool)
    rows = csv.DictReader(l for l in open("config/interventions.csv") if not l.startswith("#"))
    for r in rows:
        a = gps(dt.datetime.fromisoformat(r["start_utc"]))
        b = gps(dt.datetime.fromisoformat(r["end_utc"])) if r["end_utc"] else a + 6 * 3600
        bad |= (g >= a - 3600) & (g < b + 12 * 3600)  # 1 h before, 12 h recovery after
    return bad


def daily(names, g, m, prefix, mass, bad):
    """Daily medians in the test window: (days since T0, value)."""
    ch = rga.mass_channel(prefix, mass)
    if ch not in names:
        return np.array([]), np.array([])
    y = m[:, names.index(ch)]
    run_ch = rga.running_channel(prefix, set(names))
    run = m[:, names.index(run_ch)]
    ok = ((run == 1) if run_ch.endswith("_RUNNING") else (run == 2)) & np.isfinite(y) & ~bad
    ok &= (g >= gps(T0)) & (g < gps(T1))
    day = ((g - gps(T0)) // 86400).astype(int)
    xs, ys = [], []
    for d in np.unique(day[ok]):
        sel = ok & (day == d)
        if sel.sum() >= 240:  # at least 4 h of clean data that day
            xs.append(d + 0.5)
            ys.append(np.median(y[sel]))
    return np.array(xs), np.array(ys)


def theil_sen(x, y):
    i, j = np.triu_indices(len(x), 1)
    return np.median((y[j] - y[i]) / (x[j] - x[i]))


def trend(x, y, rng):
    """Percent change per 30 days from a Theil-Sen fit of log(y), with a 95 % bootstrap interval."""
    if len(x) < 20 or np.any(y <= 0):
        return None
    ly = np.log(y)
    s = theil_sen(x, ly)
    boots = []
    for _ in range(400):
        k = rng.integers(0, len(x), len(x))
        k = np.unique(k)
        if len(k) > 10:
            boots.append(theil_sen(x[k], ly[k]))
    lo, hi = np.percentile(boots, [2.5, 97.5])
    pct = lambda v: 100 * (np.exp(30 * v) - 1)
    return pct(s), pct(lo), pct(hi)


def main():
    names, g, m = load()
    bad = intervention_mask(g)
    rng = np.random.default_rng(1)
    print("window %s .. %s, interventions masked" % (T0.date(), T1.date()))
    print("\nTrend, percent per 30 days [95% interval]   (- = not enough clean positive data)")
    print("%-22s" % "RGA" + "".join("%22s" % ("mass %d" % k) for k in MASSES))
    res = {}
    for prefix in CENTRAL + CONTROL:
        cells = []
        for mass in MASSES:
            x, y = daily(names, g, m, prefix, mass, bad)
            res[(prefix, mass)] = (x, y)
            t = trend(x, y, rng)
            cells.append("%22s" % ("-" if t is None else "%+5.0f [%+4.0f,%+4.0f]" % t))
        print("%-22s" % prefix.replace("VAC_", "") + "".join(cells) + ("   <- central" if prefix in CENTRAL else ""))
    print("\nChange between first 14 days and last 14 days of the window (mbar), and air-ratio check")
    print("%-22s %10s %10s %10s %10s %10s %10s %10s | %8s %8s" % (
        "RGA", "d28", "d32", "d14", "d40", "d2", "d18", "d44", "d28/d32", "d40/d28"))
    for prefix in CENTRAL + CONTROL:
        d = {}
        for mass in MASSES:
            x, y = res[(prefix, mass)]
            if len(x) < 20:
                d[mass] = np.nan
                continue
            d[mass] = np.median(y[x > x.max() - 14]) - np.median(y[x < x.min() + 14])
        r1 = d[28] / d[32] if d[32] and np.isfinite(d[32]) else np.nan
        r2 = d[40] / d[28] if d[28] and np.isfinite(d[28]) else np.nan
        print("%-22s " % prefix.replace("VAC_", "") + " ".join("%10.2e" % d[k] for k in MASSES) + " | %8.2f %8.3f" % (r1, r2))
    print("\nexpected for air: d28/d32 about 3.7 (N2/O2), d40/d28 about 0.012 (Ar/N2); RGA sensitivities shift these somewhat")
    np.save("data/slow_rise_daily.npy", {"%s|%d" % k: v for k, v in res.items()}, allow_pickle=True)


if __name__ == "__main__":
    main()
