#!/usr/bin/env python3
"""Daily medians of the air masses (28, 32) on the central-area RGAs around the NI cryotrap leak."""
import datetime as dt
import glob
import sys

import matplotlib
matplotlib.use("Agg")
import matplotlib.dates as mdates
import matplotlib.pyplot as plt
import numpy as np

sys.path.insert(0, ".")
from suai import rga

INK, INK2, GRID = "#191919", "#666666", "#e6e6e6"
SERIES = [("VAC_TOWERBS_RGAGd4", "BS tower", "#257de0"), ("VAC_LINK_DET_RGAGc4", "DET link", "#f47230"),
          ("VAC_LINK_PR_RGAGe4", "PR link", "#00b894"), ("VAC_RGA1500N_RGAGc4", "North arm 1500 m", "#f2a600")]
EVENTS = [(dt.datetime(2026, 1, 4), "leak noticed\n4 Jan"), (dt.datetime(2026, 4, 13), "trap isolated\n13 Apr"),
          (dt.datetime(2026, 5, 7), "repaired\n7 May")]


def load(folder):
    files = sorted(glob.glob(folder + "/trend_*.npz"))
    names = [str(n) for n in np.load(files[0])["names"]]
    gps = np.concatenate([np.load(f)["gps"] for f in files])
    mean = np.concatenate([np.load(f)["vmean"] for f in files])
    return names, gps, mean


def daily_median(gps, values, ok):
    day = (gps // 86400).astype(int)
    days = np.unique(day)
    out = np.full(len(days), np.nan)
    for i, d in enumerate(days):
        sel = (day == d) & ok & np.isfinite(values)
        if sel.sum() >= 120:  # at least 2 h of running data that day
            out[i] = np.median(values[sel])
    t = [dt.datetime(1980, 1, 6) + dt.timedelta(seconds=float(d) * 86400 - 18) for d in days]
    return t, out


def main():
    names, gps, mean = load("data/trend/leak_rga")
    fig, axes = plt.subplots(2, 1, figsize=(11, 7.5), sharex=True)
    for ax, mass, gas in zip(axes, (28, 32), ("mass 28 (N2 / CO)", "mass 32 (O2)")):
        for prefix, label, color in SERIES:
            run_ch = rga.running_channel(prefix, set(names))
            run = mean[:, names.index(run_ch)]
            ok = (run == 1) if run_ch.endswith("_RUNNING") else (run == 2)
            t, y = daily_median(gps, mean[:, names.index(rga.mass_channel(prefix, mass))], ok)
            y = np.where(y > 0, y, np.nan)  # log axis: days whose median is not positive are left blank
            ax.plot(t, y, color=color, lw=2, label=label)
            last = np.flatnonzero(np.isfinite(y))
            if len(last):
                ax.annotate(label, (t[last[-1]], y[last[-1]]), xytext=(6, 0), textcoords="offset points",
                            va="center", fontsize=9, color=INK)
        ax.set_yscale("log")
        ax.set_ylabel("partial pressure (mbar)", color=INK2)
        ax.set_title(gas + ", daily median while the RGA is running", loc="left", fontsize=11, color=INK)
        for when, text in EVENTS:
            ax.axvline(when, color=INK2, lw=1, ls=(0, (4, 3)))
            if ax is axes[0]:
                ax.annotate(text, (when, 1), xycoords=("data", "axes fraction"), xytext=(3, -4),
                            textcoords="offset points", va="top", fontsize=8, color=INK2)
        ax.grid(True, which="major", color=GRID, lw=0.8)
        ax.tick_params(colors=INK2)
        for s in ("top", "right"):
            ax.spines[s].set_visible(False)
        for s in ("left", "bottom"):
            ax.spines[s].set_color(GRID)
    axes[0].legend(loc="lower left", ncol=4, frameon=False, fontsize=9)
    axes[1].xaxis.set_major_locator(mdates.MonthLocator())
    axes[1].xaxis.set_major_formatter(mdates.DateFormatter("%b\n%Y"))
    axes[1].set_xlim(dt.datetime(2025, 8, 1), dt.datetime(2026, 6, 5))
    fig.suptitle("Air peaks on the central-area RGAs, Aug 2025 to May 2026 (trend data, 1-minute means)",
                 x=0.01, ha="left", fontsize=12, color=INK)
    fig.tight_layout(rect=(0, 0, 1, 0.96))
    fig.savefig("reports/leak_ni_rga_air_peaks.png", dpi=130)


if __name__ == "__main__":
    main()
