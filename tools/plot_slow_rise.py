#!/usr/bin/env python3
"""Plot of the slow-rise test: daily medians relative to each RGA's own level in the first 14 days."""
import datetime as dt

import matplotlib
matplotlib.use("Agg")
import matplotlib.dates as mdates
import matplotlib.pyplot as plt
import numpy as np

INK, INK2, GRID = "#191919", "#666666", "#e6e6e6"
T0 = dt.datetime(2025, 10, 15)
SERIES = [("VAC_TOWERBS_RGAGd4", "BS tower", "#257de0"), ("VAC_LINK_DET_RGAGc4", "DET link", "#f47230"),
          ("VAC_LINK_PR_RGAGe4", "PR link", "#00b894"), ("VAC_TUBE1200W_RGAGa5", "West tube 1200 m", "#f2a600"),
          ("VAC_RGA1500N_RGAGc4", "North arm 1500 m", "#ee7fac")]
PANELS = [(28, "mass 28 (N2 / CO)"), (32, "mass 32 (O2)"), (2, "mass 2 (H2), for comparison"), (18, "mass 18 (H2O), for comparison")]
EVENTS = [(dt.datetime(2025, 10, 30, 13), "BS valves closed 2 h"), (dt.datetime(2025, 11, 4, 9), "refill"),
          (dt.datetime(2025, 12, 9, 7), "NE valve closed")]

data = np.load("data/slow_rise_daily.npy", allow_pickle=True).item()
fig, axes = plt.subplots(2, 2, figsize=(13, 8), sharex=True)
for ax, (mass, title) in zip(axes.ravel(), PANELS):
    ends = []
    for prefix, label, color in SERIES:
        x, y = data["%s|%d" % (prefix, mass)]
        if len(x) < 20:
            continue
        rel = y / np.median(y[x < x.min() + 14])
        t = [T0 + dt.timedelta(days=float(d)) for d in x]
        ax.plot(t, rel, color=color, lw=2, label=label)
        ends.append((rel[-1], t[-1], label))
    ends.sort()
    lo, hi = ax.get_ylim()
    gap, prev = 0.055 * (hi - lo), -1e9
    for v, t, label in ends:  # direct labels at the line ends, pushed up only as far as needed to not overlap
        yv = max(v, prev + gap)
        prev = yv
        ax.annotate(label, (t, v), xytext=(mdates.date2num(t) + 1.2, yv), textcoords="data", va="center",
                    fontsize=8.5, color=INK)
    ax.axhline(1, color=INK2, lw=1)
    for when, text in EVENTS:
        ax.axvline(when, color=INK2, lw=0.8, ls=(0, (4, 3)))
        if ax is axes[1, 0]:
            ax.annotate(text, (when, 0), xycoords=("data", "axes fraction"), xytext=(3, 4), textcoords="offset points",
                        va="bottom", fontsize=7.5, color=INK2, rotation=90)
    ax.set_title(title, loc="left", fontsize=11, color=INK)
    ax.grid(True, color=GRID, lw=0.8)
    ax.tick_params(colors=INK2)
    for s in ("top", "right"):
        ax.spines[s].set_visible(False)
    for s in ("left", "bottom"):
        ax.spines[s].set_color(GRID)
    ax.set_xlim(T0, dt.datetime(2025, 12, 29))
for ax in axes[:, 0]:
    ax.set_ylabel("relative to first 14 days", color=INK2)
for ax in axes[1]:
    ax.xaxis.set_major_locator(mdates.DayLocator(bymonthday=(1, 15)))
    ax.xaxis.set_major_formatter(mdates.DateFormatter("%d %b"))
fig.legend(*axes[0, 0].get_legend_handles_labels(), loc="upper right", frameon=False, fontsize=9, ncol=5, bbox_to_anchor=(0.99, 0.955))
fig.suptitle("Slow-rise test, 15 Oct to 12 Dec 2025: daily medians with logged interventions masked, each RGA relative to its own start level",
             x=0.01, ha="left", fontsize=11.5, color=INK)
fig.tight_layout(rect=(0, 0, 1, 0.92))
fig.savefig("reports/leak_ni_slow_rise.png", dpi=125)
