"""Two report pages (Virgo only: the 1500 N lab and the experiments at 1500 W are left out, see config/not_virgo.txt).

Two report pages drawn from the supervisor's data: the vacuum system and the O2 sensors with the nitrogen tanks.

Each page: one schematic per building (not to scale), icons on the instruments, a legend, the anomalies sorted.

Run on the supervisor:
    python3 tools/site_plans.py vacuum --data /var/lib/suai --out vacuum.html
    python3 tools/site_plans.py safety --data /var/lib/suai --out safety.html
"""
import argparse
import csv
import html
import pathlib
import re
import sqlite3
import sys
import time

import numpy as np

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from suai import gaugetrend, leakwatch, o2watch, pressurewatch, site, siteevents, tanks, ups  # noqa: E402
from suai import hvac as hvac_task  # noqa: E402
from suai import instability, repeats, status, statuswatch  # noqa: E402
from suai.store import Store  # noqa: E402

esc = html.escape
day = lambda t: time.strftime("%d %b", time.gmtime(t)).lstrip("0")
stamp = lambda t: time.strftime("%d %b %H:%M", time.gmtime(t)).lstrip("0")

CSS = """
:root { --ground:#f4f6f8; --panel:#ffffff; --ink:#18222d; --muted:#5b6a79; --line:#c5ced8; --pipe:#aab6c2; --vol:#e9eef3;
  --crit:#b3261e; --warn:#8a5a00; --note:#5b6a79; --good:#1e7a46; --liquid:#9cc3e6;
  --display:"IBM Plex Sans Condensed","Arial Narrow",sans-serif; --body:"IBM Plex Sans","Segoe UI",sans-serif; --mono:"IBM Plex Mono",ui-monospace,monospace; }
@media (prefers-color-scheme: dark) { :root:not([data-theme="light"]) { --ground:#121a23; --panel:#19232e; --ink:#e6ecf2; --muted:#9aa9b8;
  --line:#3a4856; --pipe:#536374; --vol:#223040; --crit:#ff8a80; --warn:#e6b450; --note:#9aa9b8; --good:#7fd6a2; --liquid:#2f5f8a; color-scheme:dark; } }
:root[data-theme="dark"] { --ground:#121a23; --panel:#19232e; --ink:#e6ecf2; --muted:#9aa9b8; --line:#3a4856; --pipe:#536374; --vol:#223040;
  --crit:#ff8a80; --warn:#e6b450; --note:#9aa9b8; --good:#7fd6a2; --liquid:#2f5f8a; color-scheme:dark; }
* { box-sizing:border-box; }
body { margin:0; background:var(--ground); color:var(--ink); font:15px/1.5 var(--body); }
main { max-width:1120px; margin:0 auto; padding:28px 20px 48px; display:flex; flex-direction:column; gap:24px; }
h1 { font:600 30px/1.15 var(--display); margin:0; text-wrap:balance; }
h2 { font:600 19px/1.2 var(--display); margin:0 0 10px; text-wrap:balance; }
p { margin:0; max-width:72ch; } .lead { color:var(--muted); }
figure { margin:0; background:var(--panel); border:1px solid var(--line); border-radius:6px; padding:14px; min-width:0; }
.scroll { overflow-x:auto; }
svg.plan { display:block; width:100%; height:auto; color:var(--ink); font-family:var(--body); }
figcaption { color:var(--muted); font-size:13.5px; margin-top:10px; max-width:84ch; }
.pair { display:grid; grid-template-columns:1fr 1fr; gap:24px; } @media (max-width:820px) { .pair { grid-template-columns:1fr; } }
.card { background:var(--panel); border:1px solid var(--line); border-radius:6px; padding:16px; min-width:0; }
ul.legend { list-style:none; margin:0; padding:0; display:grid; grid-template-columns:repeat(auto-fit,minmax(250px,1fr)); gap:6px 20px; font-size:13.5px; }
ul.legend li { display:flex; gap:8px; align-items:center; } ul.legend svg { flex:none; color:var(--ink); }
ul.anomalies { list-style:none; margin:0; padding:0; display:flex; flex-direction:column; gap:8px; }
ul.anomalies li { display:grid; grid-template-columns:68px 1fr; gap:12px; align-items:baseline; font-size:14px; }
ul.anomalies li > * { min-width:0; overflow-wrap:anywhere; }
h3 { font:600 15px/1.2 var(--display); margin:18px 0 8px; padding-top:12px; border-top:1px solid var(--line); } h2 + h3 { border-top:0; padding-top:0; margin-top:6px; }
.count { font:500 12px var(--mono); color:var(--muted); margin-left:6px; }
.major { border-color:var(--crit); border-width:2px; } .major p { max-width:none; margin-bottom:6px; }
.sev { font:600 11.5px var(--body); text-transform:uppercase; letter-spacing:.04em; text-align:center; padding:2px 0; border-radius:3px; border:1.5px solid; }
.sev.crit { color:var(--crit); } .sev.warn { color:var(--warn); } .sev.note { color:var(--note); }
a { color:inherit; text-decoration-thickness:1px; text-underline-offset:2px; }
table.list { border-collapse:collapse; width:100%; font-size:13.5px; } table.list th, table.list td { text-align:left; padding:5px 8px; border-bottom:1px solid var(--line); white-space:nowrap; }
table.list th { font-weight:600; color:var(--muted); } table.list .n { text-align:right; font-variant-numeric:tabular-nums; }
code { font:12.5px var(--mono); } .small { font-size:13px; color:var(--muted); }
:root { --s1:#257de0; --s2:#f47230; } :root[data-theme="dark"] { --s1:#338ced; --s2:#e76624; }
@media (prefers-color-scheme: dark) { :root:not([data-theme="light"]) { --s1:#338ced; --s2:#e76624; } }
"""
COLOR = {"ok": "var(--good)", "bad": "var(--crit)", "warn": "var(--warn)", "none": "var(--note)"}


def page(title, lead, body):
    return ("<!DOCTYPE html>\n<html lang=\"en\"><head><meta charset=\"utf-8\"><meta name=\"viewport\" content=\"width=device-width,initial-scale=1\">"
            "<title>%s</title><style>%s</style></head><body><main>\n<header><h1>%s</h1><p class=\"lead\">%s</p></header>\n%s\n</main></body></html>\n"
            % (esc(title), CSS, esc(title), lead, body))


def major_card(data, t0, now):
    """Banner for a general outage and the like, read from the logbook; '' when there is none."""
    if not (pathlib.Path(data) / "siteevents.sqlite").exists():
        return ""
    found = siteevents.lines(siteevents.active(siteevents.open_db(data), t0, now))
    if not found:
        return ""
    return '<section class="card major"><h2>Major site event</h2>%s<p class="small">Read from the logbook. The anomalies of those days are to be read in this light.</p></section>' % (
        "".join("<p>%s</p>" % site.linked(esc(x)) for x in found))


def run_since(t, bad, valid):
    """', since X UTC' for the run of bad minutes still going at the end of the series, ', already so when the period
    starts, X UTC' when the series is bad from its first reading, ', last on X UTC' when it is over; '' when never bad."""
    t = np.asarray(t, float)
    k = np.where(valid)[0]
    if not len(k) or not bad[k].any():
        return ""
    if not bad[k[-1]]:
        return ", last on %s UTC" % stamp(t[k[bad[k]][-1]])
    ok = k[~bad[k]]
    return ", since %s UTC" % stamp(t[ok[-1] + 1]) if len(ok) else ", already so when the period starts, %s UTC" % stamp(t[k[0]])


def anomaly_row(cls, word, text, t=None, now=None):
    """One anomaly: severity, its date in its own column (UTC), the text without it."""
    when, text = site.split_when(text, t, now)
    return '<li style="grid-template-columns:68px 128px 1fr"><span class="sev %s">%s</span><span class="small" style="white-space:nowrap">%s</span><span>%s</span></li>' % (
        cls, word, "<br>".join(esc(w) for w in when) or "&ndash;", site.linked(esc(text)))


def anomalies_card(items, period, topics, now=None):
    """items: (severity, time, text, topic). One block per topic, in the order given; inside, by severity then time."""
    order = {1: ("crit", "High"), 2: ("warn", "Medium"), 3: ("note", "Low")}
    out = ""
    for topic in topics:
        mine = sorted((i for i in items if i[3] == topic), key=lambda i: (i[0], i[1]))
        rows = "".join(anomaly_row(*order[i[0]], i[2], i[1], now) for i in mine)
        out += '<h3>%s <span class="count">%s</span></h3><ul class="anomalies">%s</ul>' % (
            esc(topic), "%d" % len(mine) if mine else "none", rows or '<li style="grid-template-columns:68px 128px 1fr"><span class="sev note">None</span><span></span><span>Nothing to report.</span></li>')
    return '<section class="card" id="anomalies"><h2>Anomalies, %s</h2>%s<p class="small">Dates in UTC: when it happened, "last" for the last time, "since" for a state still present.</p></section>' % (period, out)


def sci(v):
    m, e = ("%.1e" % v).split("e")
    return "%s×10%s" % (m, str(int(e)).translate(str.maketrans("-0123456789", "⁻⁰¹²³⁴⁵⁶⁷⁸⁹")))


def trend_chart(lines, day0, day1, unit="mbar"):
    """Daily medians on a logarithmic axis. lines: (label, [(day, median, lo, hi)]); at most two series."""
    W, H, L, R, T, B = 1000, 300, 70, 170, 14, 30
    vals = [r[1] for _, rows in lines for r in rows]
    if not vals:
        return ""
    e0, e1 = int(np.floor(np.log10(min(vals) * 0.8))), int(np.ceil(np.log10(max(vals) * 1.2)))
    X = lambda d: L + (W - L - R) * (d - day0) / float(max(1, day1 - day0))
    Y = lambda v: T + (H - T - B) * (e1 - np.log10(v)) / float(e1 - e0)
    g = ""
    for e in range(e0, e1 + 1):
        g += '<line x1="%d" y1="%.1f" x2="%d" y2="%.1f" stroke="var(--line)" stroke-width="1"/>' % (L, Y(10.0 ** e), W - R, Y(10.0 ** e))
        g += txt(L - 8, Y(10.0 ** e) + 4, sci(10.0 ** e).replace("1.0×", ""), 11, "end", False, "var(--muted)")
        for k in (2, 5):
            if e < e1:
                g += '<line x1="%d" y1="%.1f" x2="%d" y2="%.1f" stroke="var(--line)" stroke-width="1" stroke-dasharray="2 4"/>' % (L, Y(k * 10.0 ** e), W - R, Y(k * 10.0 ** e))
    for d in range(day0, day1 + 1):
        tm = time.gmtime(d * 86400)
        if tm.tm_mday in (1, 15):
            g += '<line x1="%.1f" y1="%d" x2="%.1f" y2="%d" stroke="var(--line)" stroke-width="1"/>' % (X(d), H - B, X(d), H - B + 5)
            g += txt(X(d), H - B + 19, time.strftime("%d %b", tm).lstrip("0"), 11, "middle", False, "var(--muted)")
    g += txt(L + 6, T + 13, unit, 11, "start", False, "var(--muted)")
    ends = []
    for i, (label, rows) in enumerate(lines):
        c = "var(--s%d)" % (i + 1)
        seg = []
        for j, r in enumerate(rows):
            if j and r[0] - rows[j - 1][0] > 2:                # a gap of days is left open
                g += '<polyline points="%s" fill="none" stroke="%s" stroke-width="2" stroke-linejoin="round" stroke-linecap="round"/>' % (" ".join(seg), c)
                seg = []
            seg.append("%.1f,%.1f" % (X(r[0]), Y(r[1])))
        g += '<polyline points="%s" fill="none" stroke="%s" stroke-width="2" stroke-linejoin="round" stroke-linecap="round"/>' % (" ".join(seg), c)
        if rows:
            g += '<circle cx="%.1f" cy="%.1f" r="4.5" fill="%s" stroke="var(--panel)" stroke-width="2"/>' % (X(rows[-1][0]), Y(rows[-1][1]), c)
            ends.append([Y(rows[-1][1]), X(rows[-1][0]), label, rows[-1][1], c])
    ends.sort()
    for a, b in zip(ends, ends[1:]):                          # labels at the ends, kept apart
        if b[0] - a[0] < 16:
            mid = (a[0] + b[0]) / 2.0
            a[0], b[0] = mid - 8, mid + 8
    for y, x, label, v, c in ends:
        g += '<rect x="%.1f" y="%.1f" width="9" height="9" rx="2" fill="%s"/>' % (x + 12, y - 5, c) + txt(x + 26, y + 4, "%s  %s" % (label, sci(v)), 11.5)
    by_day = {}
    for label, rows in lines:
        for r in rows:
            by_day.setdefault(r[0], []).append("%s %s" % (label, sci(r[1])))
    w = (W - L - R) / float(max(1, day1 - day0))
    for d, found in by_day.items():                           # one hover target a day
        g += '<rect x="%.1f" y="%d" width="%.1f" height="%d" fill="transparent"><title>%s: %s %s</title></rect>' % (
            X(d) - w / 2, T, w, H - T - B, time.strftime("%d %b %Y", time.gmtime(d * 86400)).lstrip("0"), "; ".join(found), unit)
    return svg(W, H, "Daily median pressure of " + " and ".join(l for l, _ in lines), g)


def txt(x, y, s, size=11.5, anchor="start", bold=False, fill="currentColor"):
    return '<text x="%.0f" y="%.0f" font-size="%s" text-anchor="%s"%s fill="%s">%s</text>' % (
        x, y, size, anchor, ' font-weight="600"' if bold else "", fill, esc(s))


def badge(x, y, kind, state, tip="", n=0):
    """One instrument icon, centre (x, y). Shape tells the kind, colour and filling the state; n = items not normal."""
    c = COLOR[state]
    fill = c if state in ("bad", "warn") else "none"
    dash = ' stroke-dasharray="2.5 2"' if state == "none" else ""
    shape = {
        "G": '<circle cx="%f" cy="%f" r="8"' % (x, y),
        "T": '<polygon points="%f,%f %f,%f %f,%f"' % (x, y - 9.5, x + 9.5, y + 7, x - 9.5, y + 7),
        "I": '<rect x="%f" y="%f" width="15" height="15"' % (x - 7.5, y - 7.5),
        "R": '<polygon points="%f,%f %f,%f %f,%f %f,%f"' % (x, y - 9.5, x + 9.5, y, x, y + 9.5, x - 9.5, y),
        "C": '<rect x="%f" y="%f" width="19" height="13" rx="6.5"' % (x - 9.5, y - 6.5),
        "O": '<polygon points="%f,%f %f,%f %f,%f %f,%f %f,%f %f,%f"' % (x - 4.5, y - 8, x + 4.5, y - 8, x + 9, y, x + 4.5, y + 8, x - 4.5, y + 8, x - 9, y),
    }[kind]
    letter = txt(x, y + (5 if kind == "T" else 3.8), kind, 9.5, "middle", True, "var(--panel)" if fill != "none" else c)
    count = txt(x + 9, y - 7, str(n), 9.5, "start", True, c) if n else ""
    return '<g>%s fill="%s" stroke="%s" stroke-width="1.6"%s/>%s%s<title>%s</title></g>' % (shape, fill, c, dash, letter, count, esc(tip))


def valve(x, y, vertical, state, name, tip):
    """Separation valve as a bow-tie across the pipe: hollow when open, filled when closed."""
    c = {"open": "var(--good)", "closed": "var(--crit)"}.get(state, "var(--note)")
    a = 11
    pts = ((x - a, y - a, x + a, y - a, x, y), (x - a, y + a, x + a, y + a, x, y)) if vertical else ((x - a, y - a, x - a, y + a, x, y), (x + a, y - a, x + a, y + a, x, y))
    tri = "".join('<polygon points="%d,%d %d,%d %d,%d" fill="%s" stroke="%s" stroke-width="1.8" stroke-linejoin="round"/>' % (
        p + ("var(--panel)" if state != "closed" else c, c)) for p in pts)
    label = txt(x - 16, y + 4, state, 11, "end", True, c) if vertical else txt(x, y - 16, state, 11, "middle", True, c)
    return "<g>%s%s<title>%s</title></g>" % (tri, label, esc(name + ": " + tip))


def svg(w, h, label, inner):
    return '<div class="scroll"><svg class="plan" viewBox="0 0 %d %d" style="min-width:%dpx;max-width:%dpx;margin:0 auto" role="img" aria-label="%s">%s</svg></div>' % (w, h, min(w, 720), 1.1 * w, esc(label), inner)


class Data:
    """Latest values and the week's statistics of a set of channels, from the minute store."""

    def __init__(self, store, names, now, days):
        self.names = list(dict.fromkeys(names))
        self.m = store.read_minutes(self.names, now - days * 86400, now)
        self.t = np.asarray(self.m["t"], float)
        self.k = {c: i for i, c in enumerate(self.names)}

    def col(self, c, key="mean"):
        return self.m[key][:, self.k[c]] if c in self.k and len(self.t) else np.array([])

    def last(self, c, within=3 * 3600):
        y = self.col(c)
        ok = np.isfinite(y)
        if len(y) and ok.any() and (len(self.t) == 0 or self.t[ok][-1] >= self.t[-1] - within):
            return float(y[ok][-1])
        return None


# ------------------------------------------------------------------------------------------------ anomalies as curves
TREND_RISE = 0.25       # rise of a gauge's daily median between the first and the last week of 90 days that is worth its long curve
CURVES_MAX = 8          # curves drawn on a page: the most serious anomalies first, then the latest
CURVE_BINS = 160        # points of a curve: its window is cut into this many parts (mean, lowest and highest of each)
SUP = str.maketrans("-0123456789", "⁻⁰¹²³⁴⁵⁶⁷⁸⁹")


def nice_ticks(lo, hi, n=4):
    """Round values for an axis between lo and hi, about n of them."""
    span = hi - lo
    if not np.isfinite(span) or span <= 0:
        return [lo]
    raw = span / n
    mag = 10.0 ** np.floor(np.log10(raw))
    step = min((1, 2, 2.5, 5, 10), key=lambda k: abs(k * mag - raw)) * mag
    first = np.ceil(lo / step - 1e-9) * step
    return [float(first + i * step) for i in range(int((hi - first) / step + 1e-9) + 1)]


def number(v, unit=""):
    """A value in words for a label or a tooltip."""
    if unit == "mbar" or (v and (abs(v) < 1e-3 or abs(v) >= 1e5)):
        return sci(v)
    if abs(v) >= 100:
        return "%.0f" % v
    return ("%.1f" % v)[:-2] if abs(v) >= 1 and ("%.1f" % v).endswith(".0") else "%.1f" % v if abs(v) >= 1 else "%.3g" % v


def reading(v, unit):
    return ("%s %s" % (number(v, unit), unit)).strip()


def hour_stamp(t):
    return time.strftime("%d %b %H:%M", time.gmtime(t)).lstrip("0")


def stretches(times, label, gap=300):
    """Minutes that follow each other (gap seconds apart at most) as spans for curve(): [(start, end, label)]; the
    label is written on the first one only."""
    out = []
    for x in sorted(float(x) for x in times):
        if out and x - out[-1][1] <= gap:
            out[-1][1] = x + 60
        else:
            out.append([x, x + 60])
    return [(a, b, label if i == 0 else "") for i, (a, b) in enumerate(out)]


def curve(spec, t, mean, lo, hi):
    """One anomaly as a curve: a reading over a window around the change. Line = mean of each part of the window, band =
    its lowest and highest reading. spec: t0, t1, unit; spans [(start, end, label)]: the stretches the anomaly is about,
    shaded (start = end: a moment, drawn as a line); lines [(value, label, 'limit' or 'usual')]; band (low, high, label):
    where the reading should stay; extreme 'max' or 'min': the point to name; yrange (low, high) to fix the axis;
    join: the values are few and far apart (one a day), the line goes through them all.
    Returns '' when the window holds no reading."""
    W, H, L, R, T, B = 500, 236, 62, 18, 18, 30
    a, b = float(spec["t0"]), float(spec["t1"])
    unit = spec.get("unit", "")
    t, mean, lo, hi = (np.asarray(x, float) for x in (t, mean, lo, hi))
    keep = (t >= a) & (t <= b) & np.isfinite(mean)
    if spec.get("positive"):
        keep &= mean > 0
    if keep.sum() < 2 or b <= a:
        return ""
    t, mean = t[keep], mean[keep]
    lo, hi = np.where(np.isfinite(lo[keep]), lo[keep], mean), np.where(np.isfinite(hi[keep]), hi[keep], mean)
    if spec.get("positive"):
        lo = np.where(lo > 0, lo, mean)
    edges = np.linspace(a, b, CURVE_BINS + 1)
    cut = np.searchsorted(t, edges)
    pts = [(0.5 * (edges[i] + edges[i + 1]), float(mean[cut[i]:cut[i + 1]].mean()), float(lo[cut[i]:cut[i + 1]].min()), float(hi[cut[i]:cut[i + 1]].max()), i,
            float(t[cut[i] + int(np.argmin(lo[cut[i]:cut[i + 1]]))]), float(t[cut[i] + int(np.argmax(hi[cut[i]:cut[i + 1]]))]))   # + when the lowest and the highest were read
           for i in range(CURVE_BINS) if cut[i + 1] > cut[i]]
    vmin, vmax = min(p[2] for p in pts), max(p[3] for p in pts)
    log = bool(spec.get("log")) and vmin > 0 and vmax / vmin >= 20
    true_min, true_max = vmin, vmax
    if not log and not spec.get("yrange") and len(pts) >= 20:   # a rare spike that is not the anomaly leaves the scale, and is named
        q0, q1 = np.percentile([p[2] for p in pts], 2), np.percentile([p[3] for p in pts], 98)
        room = 0.5 * max(q1 - q0, 1e-12, 0.01 * abs(q1))
        if spec.get("extreme") != "max":
            vmax = min(vmax, q1 + room)
        if spec.get("extreme") != "min":
            vmin = max(vmin, q0 - room)
    span = max(vmax - vmin, 1e-12, 0.02 * abs(vmax))
    for v, _l, _k in spec.get("lines", ()):            # a limit or a usual level is drawn when it is not far from the curve
        if vmin - 3 * span <= v <= vmax + 3 * span:
            vmin, vmax = min(vmin, v), max(vmax, v)
    if spec.get("band"):                               # where the reading should stay is always on the scale
        vmin, vmax = min(vmin, spec["band"][0]), max(vmax, spec["band"][1])
    if spec.get("yrange"):
        y0, y1 = spec["yrange"]
    elif log:
        y0, y1 = 10.0 ** np.floor(np.log10(vmin * 0.9)), 10.0 ** np.ceil(np.log10(vmax * 1.1))
    else:
        pad = 0.12 * max(vmax - vmin, 1e-12, 0.01 * abs(vmax))
        y0, y1 = vmin - pad, vmax + 1.6 * pad
        if vmin >= 0 and y0 < 0:
            y0 = 0.0
    off = (["up to %s" % reading(true_max, unit)] if true_max > y1 else []) + (["down to %s" % reading(true_min, unit)] if true_min < y0 else [])
    X = lambda x: L + (W - L - R) * (x - a) / (b - a)
    f = (lambda v: np.log10(max(v, y0 * 1e-3))) if log else (lambda v: v)
    Y = lambda v: T + (H - T - B) * (f(y1) - f(v)) / (f(y1) - f(y0))
    inside = lambda v: y0 <= v <= y1
    g = ""
    for s0, s1, label in spec.get("spans", ()):          # what the anomaly is about, under everything else
        x0, x1 = X(max(a, s0)), X(min(b, s1))
        if s1 < a or s0 > b:
            continue
        if s1 - s0 < 60:
            g += '<line x1="%.1f" y1="%d" x2="%.1f" y2="%d" stroke="var(--muted)" stroke-width="1.2" stroke-dasharray="3 3"/>' % (x0, T, x0, H - B)
        else:
            g += '<rect x="%.1f" y="%d" width="%.1f" height="%d" fill="var(--vol)"/>' % (x0, T, max(3.0, x1 - x0), H - T - B)
        if label:
            g += txt(min(x0 + 4, W - R - 4), H - B - 6, label, 10.5, "start" if x0 + 4 + 5.5 * len(label) < W - R else "end", False, "var(--muted)")
    if spec.get("band") and spec["band"][0] < y1 and spec["band"][1] > y0:
        b0, b1, label = spec["band"]
        g += '<rect x="%d" y="%.1f" width="%d" height="%.1f" fill="var(--good)" fill-opacity="0.13"/>' % (L, Y(min(b1, y1)), W - L - R, Y(max(b0, y0)) - Y(min(b1, y1)))
        named_band = (Y(min(b1, y1)) + 12, label)
    else:
        named_band = None
    if log:
        ticks = [10.0 ** e for e in range(int(round(np.log10(y0))), int(round(np.log10(y1))) + 1)]
        label_of = lambda v: sci(v).replace("1.0×", "")
    else:
        ticks = [v for v in nice_ticks(y0, y1) if inside(v)]
        top = max(abs(v) for v in ticks) if ticks else 0
        e = int(np.floor(np.log10(top))) if top and (top < 1e-3 or top >= 1e5) else 0
        label_of = (lambda v: ("%.3g" % (v / 10.0 ** e)).rstrip("0").rstrip(".") + "×10" + str(e).translate(SUP) if v else "0") if e else (lambda v: "%.*f" % (places, v))
        places = 0                                       # as many decimals as the step between two ticks needs
        while len(ticks) > 1 and places < 6 and abs(round(ticks[1] - ticks[0], places) - (ticks[1] - ticks[0])) > 1e-9 * max(1.0, abs(ticks[1])):
            places += 1
    for v in ticks:
        g += '<line x1="%d" y1="%.1f" x2="%d" y2="%.1f" stroke="var(--line)" stroke-width="1"/>' % (L, Y(v), W - R, Y(v))
        g += txt(L - 7, Y(v) + 4, label_of(v), 10.5, "end", False, "var(--muted)")
    step = next((k for k in (3600, 2 * 3600, 3 * 3600, 6 * 3600, 12 * 3600, 86400, 2 * 86400, 7 * 86400, 14 * 86400, 30 * 86400) if (b - a) / k <= 7), 30 * 86400)
    x = np.ceil(a / step) * step
    while x <= b:
        tm = time.gmtime(x)
        g += '<line x1="%.1f" y1="%d" x2="%.1f" y2="%d" stroke="var(--line)" stroke-width="1"/>' % (X(x), H - B, X(x), H - B + 4)
        if X(x) <= W - R - 14:
            g += txt(X(x), H - B + 17, time.strftime("%d %b", tm).lstrip("0") if step >= 86400 or (tm.tm_hour == 0 and tm.tm_min == 0) else time.strftime("%H:%M", tm), 10.5, "middle", False, "var(--muted)")
        x += step
    g += txt(L - 7, T - 6, unit, 10.5, "end", False, "var(--muted)")
    g += txt(L - 7, H - B + 17, "UTC", 10, "end", False, "var(--muted)")
    used, named = [], []
    for v, label, kind in spec.get("lines", ()):         # limits and usual levels, named on the line
        if not inside(v):
            continue
        yv = Y(v)
        g += '<line x1="%d" y1="%.1f" x2="%d" y2="%.1f" stroke="%s" stroke-width="1.3" stroke-dasharray="%s"/>' % (
            L, yv, W - R, yv, "var(--crit)" if kind == "limit" else "var(--muted)", "6 4" if kind == "limit" else "2 4")
        ty = yv - 5 if yv - T > 16 else yv + 13
        while any(abs(ty - u) < 12 for u in used):
            ty += 13
        used.append(ty)
        named.append((ty, "%s %s" % (label, reading(v, unit))))
    seg = []
    for k, p in enumerate(pts + [None]):                 # the reading: band of the extremes, then the mean; a gap stays open
        if p is not None and (not seg or p[4] - seg[-1][4] <= 2 or spec.get("join")):
            seg.append(p)
            continue
        if seg:
            top = " ".join("%.1f,%.1f" % (X(q[0]), Y(min(max(q[3], y0), y1))) for q in seg)
            bot = " ".join("%.1f,%.1f" % (X(q[0]), Y(min(max(q[2], y0), y1))) for q in reversed(seg))
            if len(seg) > 1:
                g += '<polygon points="%s %s" fill="var(--s1)" fill-opacity="0.2"/>' % (top, bot)
                g += '<polyline points="%s" fill="none" stroke="var(--s1)" stroke-width="2" stroke-linejoin="round" stroke-linecap="round"/>' % " ".join(
                    "%.1f,%.1f" % (X(q[0]), Y(min(max(q[1], y0), y1))) for q in seg)
            else:
                g += '<circle cx="%.1f" cy="%.1f" r="2" fill="var(--s1)"/>' % (X(seg[0][0]), Y(min(max(seg[0][1], y0), y1)))
        seg = [p] if p is not None else []
    if off:
        named.append((T + 12 if not any(abs(T + 12 - u) < 12 for u in used) else T + 25, "off the scale: " + ", ".join(off)))
    for ty, words in named + ([named_band] if named_band else []):      # over the curve, on a ground of their own
        g += '<text x="%d" y="%.1f" font-size="10.5" text-anchor="end" fill="var(--muted)" stroke="var(--panel)" stroke-width="3" paint-order="stroke">%s</text>' % (W - R - 4, ty, esc(words))
    if spec.get("extreme"):                              # the point to name: the peak or the lowest
        spans = [(s0, s1) for s0, s1, _ in spec.get("spans", ()) if s1 - s0 >= 60]
        wide = (b - a) / CURVE_BINS + 60
        near = [p for p in pts if any(s0 - wide <= p[0] <= s1 + wide + spec.get("after", 0) for s0, s1 in spans)] or pts
        q = max(near, key=lambda p: p[3]) if spec["extreme"] == "max" else min(near, key=lambda p: p[2])
        v = q[3] if spec["extreme"] == "max" else q[2]
        px, py = X(q[0]), Y(min(max(v, y0), y1))
        g += '<circle cx="%.1f" cy="%.1f" r="4" fill="var(--s1)" stroke="var(--panel)" stroke-width="2"/>' % (px, py)
        words = "%s %s, %s" % ("peak" if spec["extreme"] == "max" else "lowest", reading(v, unit), hour_stamp(q[6] if spec["extreme"] == "max" else q[5]))
        ly = py - 9 if spec["extreme"] == "max" and py - T > 22 else py + 17 if py + 17 < H - B - 2 else py - 9
        g += '<text x="%.1f" y="%.1f" font-size="11" font-weight="600" text-anchor="%s" fill="currentColor" stroke="var(--panel)" stroke-width="3" paint-order="stroke">%s</text>' % (
            px + (-7 if px > 0.55 * W else 7), ly, "end" if px > 0.55 * W else "start", esc(words))
    w = (W - L - R) / float(CURVE_BINS)
    g += '<g fill="transparent">'
    for q in pts:                                        # one hover target for each part of the window
        g += '<rect x="%.1f" y="%d" width="%.1f" height="%d"><title>%s UTC: %s%s</title></rect>' % (
            X(q[0]) - w / 2, T, w + 0.2, H - T - B, hour_stamp(q[0]), reading(q[1], unit), " (%s to %s)" % (number(q[2], unit), number(q[3], unit)) if q[3] > q[2] else "")
    g += '</g>'
    return svg(W, H, spec.get("title", "Reading over a window around the change"), g)


def figure(s, chart):
    """A curve with its title and its caption; data-chapter = the chapter of the reports it illustrates, when the page covers several."""
    return '<figure%s><p style="font:600 15px/1.25 var(--display);margin:0 0 8px">%s</p>%s<figcaption>%s%s</figcaption></figure>' % (
        ' data-chapter="%s"' % esc(s["chapter"]) if s.get("chapter") else "", esc(s["title"]), chart, esc(s.get("caption", "")),
        ' <code>%s</code>' % esc(s["channel"]) if s.get("channel") else "")


def report_figures(data, t0, t1):
    """Curves that illustrate what a report says of its period without it being an anomaly: {chapter: [figure]}.
    The level of each nitrogen tank with its refills, and for each building the oxygen sensor that read the lowest."""
    out = {}
    tcon, rules = tanks.open_db(data), status.load_rules(str(ROOT / "config" / "status_rules.csv"))
    for code, title in tanks.TANKS:
        m = tanks.measure(tcon, code, t0, t1)
        past = tcon.execute("SELECT hour, level FROM hourly WHERE tank=? AND hour>=? AND hour<? ORDER BY hour", (code, int((t0 - 86400) // 3600), int(t1 // 3600))).fetchall()
        if not m or len(past) < 6:
            continue
        series = tuple(np.array([r[k] for r in past], float) * (3600.0 if k == 0 else 1.0) for k in (0, 1, 1, 1))
        low = tanks.dms_limit(rules, code)
        fills = "; ".join("%s %.1f to %.1f m³" % (day(h * 3600.0), a, b) for h, a, b in m["fills"])
        sp = dict(title="%s: level of the nitrogen tank" % title, channel="VAC_%s_LN2_LEVEL" % code, t0=t0 - 86400, t1=t1, unit="m³", join=True,
                  spans=[(h * 3600.0, h * 3600.0, "" if i else "refill") for i, (h, _a, _b) in enumerate(m["fills"])], lines=[(low, "DMS low limit", "limit")] if low is not None else [],
                  caption="%s%s One value an hour." % ("Refills: %s. " % fills if fills else "No refill in the period. ", "Use: %.2f m³ a day." % m["rate"] if m.get("rate") else ""))
        chart = curve(sp, *series)
        if chart:
            out.setdefault("NITROGEN TANKS", []).append(figure(sp, chart))
    sensors = o2watch.load_sensors(ROOT / "config/o2_sensors.csv")
    d = Data(Store(data), [x["channel"] for x in sensors], t1, (t1 - t0) / 86400.0)
    for code, title in o2watch.BUILDINGS:
        lows = []
        for x in sensors:
            y = d.col(x["channel"], "min")
            ok = np.isfinite(y) & (y > 1) if len(y) else np.zeros(0, bool)
            if x["station"] == code and ok.any():
                lows.append((float(y[ok].min()), x["channel"], x["sensor"], float(d.t[ok][np.argmin(y[ok])])))
        if lows:
            v, ch, name, when = min(lows)
            y = np.where(d.col(ch) > 1, d.col(ch), np.nan)
            sp = dict(title="%s: the sensor that read the lowest, %s" % (title, name), channel=ch, t0=t0, t1=t1, unit="% O2", extreme="min", spans=[(when - 1800, when + 1800, "")],
                      lines=[(o2watch.LOW, "reported below", "limit")], caption="Lowest reading of the building in the period: %.1f %% on %s UTC." % (v, stamp(when)))
            chart = curve(sp, d.t, y, np.where(d.col(ch, "min") > 1, d.col(ch, "min"), np.nan), d.col(ch, "max"))
            if chart:
                out.setdefault("O2 SENSORS", []).append(figure(sp, chart))
    return out


def curves_card(specs, read, now):
    """The anomalies of a page that are about a reading, each drawn over a window around the change. specs: dicts for
    curve(), with sev, t (to order them), title, caption, and either series = (t, mean, lowest, highest) or channel, read
    through read(channels, t0, t1) -> Data; ok = (status channel, value when the reading can be trusted) masks the rest;
    scale: factor from the unit of the channel to the one shown; after: seconds after a stretch in which the peak is still looked for.
    rank: size of the anomaly among those of its severity (the largest first, then the latest).
    Several anomalies of one channel are drawn together."""
    merged = {}
    for s in sorted(specs, key=lambda s: (s["sev"], -s.get("rank", 0), -s["t"])):
        k = s.get("key") or s.get("channel") or s["title"]
        if k in merged:
            m = merged[k]
            m["t0"], m["t1"] = min(m["t0"], s["t0"]), max(m["t1"], s["t1"])
            have = {x[:2] for x in m["spans"]}
            named = {x[2] for x in m["spans"]}                 # a word is written once in a figure: on the first stretch that has it
            m["spans"] = sorted(m["spans"] + [(x[0], x[1], "" if x[2] in named else x[2]) for x in s.get("spans", []) if x[:2] not in have])
            m["more"] = m.get("more", 1) + 1
        else:
            merged[k] = dict(s, spans=list(s.get("spans", [])))
    figs, left = [], 0
    for s in merged.values():
        if len(figs) >= CURVES_MAX:
            left += 1
            continue
        if s.get("series") is not None:
            t, mean, lo, hi = s["series"]
        else:
            d = read([s["channel"]] + ([s["ok"][0]] if s.get("ok") else []), s["t0"], min(s["t1"], now))
            t, mean, lo, hi = d.t, d.col(s["channel"]), d.col(s["channel"], "min"), d.col(s["channel"], "max")
            if s.get("ok") and len(t):
                st = d.col(s["ok"][0], "max")
                mean = np.where(np.isfinite(st) & (st != s["ok"][1]), np.nan, mean)
            if s.get("scale"):                           # a channel in another unit than the one shown
                mean, lo, hi = mean * s["scale"], lo * s["scale"], hi * s["scale"]
        chart = curve(dict(s, t1=min(s["t1"], now)), t, mean, lo, hi)
        if not chart:
            continue
        spans = [x for x in s["spans"] if x[1] - x[0] >= 60]
        if s.get("more") and len(spans) > 1:
            s = dict(s, caption="%d stretches in this window. %s" % (len(spans), s.get("caption", "")))
        figs.append(figure(s, chart))
    if not figs:
        return ""
    return ('<section id="curves"><h2>The anomalies in curves <span class="count">%d</span></h2><div class="pair">%s</div><p class="small" style="margin-top:10px;max-width:92ch">'
            'One curve for each anomaly above that is about a reading, over a window around the change: the line is the mean, the band the lowest and the highest reading of each '
            'part of the window; the shaded stretch is what the anomaly is about; a red dashed line is a limit, a grey dotted one the usual level. Hover the curve for the values. Times in UTC.%s</p></section>') % (
        len(figs), "".join(figs), " %d more anomal%s of this kind %s not drawn: the most serious and the latest come first." % (left, "y" if left == 1 else "ies", "is" if left == 1 else "are") if left else "")


# ------------------------------------------------------------------------------------------------ vacuum
IGNORED = "ignored"
LEAK, PRES, VALV, INST, COMM = "Leaks (RGA)", "Pressures and gauges", "Valves", "Instrument statuses", "Communication statuses"
SYST, SENS, AGE, TANK = "Alarms and system state", "Sensor readings and statuses", "Sensor ageing", "Nitrogen tanks"
KINDS = (("G", "Pressure gauges"), ("T", "Turbo pumps"), ("I", "Ion pumps"), ("R", "Residual gas analyser"),
         ("C", "Communication (rack, instruments)"), ("O", "Other statuses (compressed air, bake-out, service valves, safety state)"))
CATEGORY = {"TurboBox": "T", "TurboBoxTemp": "T", "TurboPower": "T", "TurboTemp": "T", "Ionic": "I", "Instrument com": "C", "Rack": "C",
            "RGA": "R", "Compress Air": "O", "Golden": "O", "Heating (SICEM)": "O", "Compressor": "O", "Valve": "O"}
PLACES = (
    (r"VAC_(?:CRYO|TUBE)1500W_", lambda m: IGNORED),             # the cryogenic and small-tube experiments at 1500 W: not the Virgo tube
    (r"VAC_TUBE(?:LAL)?(\d+)(N|W)_", lambda m: "T%s%s" % m.groups()),
    (r"VAC_RGA1500W_", lambda m: "T1500W"),                      # the RGA on the main tube
    (r"VAC_SAFE_TUBE_(NORTH|WEST)_", lambda m: "TUBE" + m.group(1)[0]),
    (r"VAC_TOWER(BS|PR|NI|WI|SR|IB|DET|MC|NE|WE)_", lambda m: m.group(1)),
    (r"VAC_(?:CRYO|VALVEBIG|LN2|VENTINGVALVE)(NI|WI|NE|WE)_", lambda m: "CRYO" + m.group(1)),
    (r"VAC_SAFE_TOWER(NE|WE)_", lambda m: m.group(1)),
    (r"VAC_LINK_PR_", lambda m: "PR-BS"), (r"VAC_LINK_SR_", lambda m: "BS-SR"), (r"VAC_LINK_DET_", lambda m: "SR-DET"),
    (r"VAC_CRYOLINK_?DET_", lambda m: "SR-DET"), (r"VAC_CRYOLINK_?IB_", lambda m: "IB-PR"),
    (r"VAC_TUBEMC_", lambda m: "MC"),
    (r"VAC_(?:VALVECENTRAL|CRYOLINK|LINK|SAFE_CENTRAL)_", lambda m: "CB"),
    (r"VAC_LAB1500N_", lambda m: IGNORED),                       # the 1500 N lab is not Virgo
)
NAMES = {"BS": "BS tower", "PR": "PR tower", "NI": "NI tower", "WI": "WI tower", "SR": "SR tower", "IB": "IB tower", "DET": "DET tower",
         "MC": "MC tower", "NE": "NE tower", "WE": "WE tower", "CRYONI": "NI cryotrap", "CRYOWI": "WI cryotrap", "CRYONE": "NE cryotrap",
         "CRYOWE": "WE cryotrap", "PR-BS": "PR link", "BS-SR": "SR link", "SR-DET": "DET link and cryolink", "IB-PR": "IB cryolink",
         "CB": "Central Building, common", "LABRGA": "1500 N lab, RGA", "TUBEN": "North tunnel, whole tube", "TUBEW": "West tunnel, whole tube"}
BUILDING = {"NE": "NE", "CRYONE": "NE", "WE": "WE", "CRYOWE": "WE"}


GAUGE_KIND = dict([(k, "hot cathode") for k in ("Ga4", "Gc3", "Gd3")] + [(k, "cold cathode") for k in ("Ga3", "Ge3", "Gd2", "G21", "G31", "G51", "G71", "G81")]
                  + [(k, "Pirani") for k in ("Ga1", "Gc1", "Gd1", "Ge1", "G22", "G41", "G61")] + [(k, "differential") for k in ("Ga2", "Gc2", "Ge2", "G72")])
COLD_MAX = 1e-4          # a cold cathode that says it is valid and reads above this beside a UHV reference is in error


def gauge_kind(g):
    return GAUGE_KIND.get(g["label"].split()[-1], "")


def place(channel, ignored=False):
    """Where a channel is drawn; None when it is not in the figure. ignored=True tells apart what is left out on purpose."""
    for pattern, f in PLACES:
        m = re.match(pattern, channel)
        if m:
            return (f(m) if ignored else None) if f(m) == IGNORED else f(m)
    return None


def building(p):
    if re.match(r"T\d|TUBE", p):
        return "TUN"
    return "LAB" if p.startswith("LAB") else BUILDING.get(p, "CB")


def place_name(p):
    m = re.match(r"T(\d+)([NW])$", p)
    if m:
        return "%s tunnel, %s m station" % ("North" if m.group(2) == "N" else "West", m.group(1))
    return NAMES.get(p) or ("1500 N lab, unit %s" % p[3:] if p.startswith("LAB") else p)


def vacuum(args):
    now, days = args.now, args.days
    t0 = now - days * 86400
    store = Store(args.data)
    rules = list(csv.DictReader(open(ROOT / "config/status_rules.csv")))
    gauges, valves = pressurewatch.load_config(ROOT / "config")
    seps = [(v["valve"].split("+"), v["a"], v["b"], v["name"], float(v["closed"])) for v in valves]
    sep_channels = {c for chs, *_ in seps for c in chs}
    names = [g["channel"] for g in gauges] + [g["status"] for g in gauges] + sorted(sep_channels)
    d = Data(store, names, now, days)

    # status events
    con = sqlite3.connect("file:%s?mode=ro" % (pathlib.Path(args.data) / "status.sqlite"), uri=True)
    cols = ("channel", "category", "label", "kind", "start", "end", "preexisting", "last_value")
    if "detail" in [c[1] for c in con.execute("PRAGMA table_info(events)")]:
        cols += ("detail",)
    events = [dict(zip(cols, r)) for r in con.execute("SELECT %s FROM events WHERE end IS NULL OR end>=?" % ", ".join(cols), (t0,))]
    absent = instability.not_installed(str(ROOT / "config" / "not_installed.txt"))
    events = [e for e in events if not e["channel"].startswith(absent)]      # stations not installed: nothing to report
    first = con.execute("SELECT value FROM meta WHERE key='first_poll'").fetchone()
    first = float(first[0]) if first else t0
    open_ev = {e["channel"]: e for e in events if e["end"] is None}
    groups = {}                                       # (place, kind) -> [rules]
    for r in rules:
        p = place(r["channel"])
        if p and r["channel"] not in sep_channels and r["category"] in CATEGORY:
            groups.setdefault((p, CATEGORY[r["category"]]), []).append(r)

    def group_state(p, kind):
        rs = groups.get((p, kind), [])
        bad = [r for r in rs if r["channel"] in open_ev and open_ev[r["channel"]]["kind"] == "anomaly"]
        nod = [r for r in rs if r["channel"] in open_ev and open_ev[r["channel"]]["kind"] == "nodata"]
        state = "bad" if bad else ("none" if rs and len(nod) == len(rs) else "ok")
        tip = "%s, %s: %d statuses followed, %d not normal, %d without data" % (place_name(p), dict(KINDS)[kind], len(rs), len(bad), len(nod))
        if bad:
            tip += ": " + ", ".join(r["label"].strip() for r in bad[:8])
        return state, tip, len(bad)

    # gauges and pressures per volume
    vol, sets = {}, {}
    for g in gauges:
        sets.setdefault(g["volume"], []).append(g)
        if g["volume"].startswith("TUBE") and place(g["channel"]):
            sets.setdefault(place(g["channel"]), []).append(g)          # the tube gauges, station by station
    for v, mine in sets.items():
        valid = [(d.last(g["channel"]), g) for g in mine if d.last(g["status"]) == float(g.get("ok") or 0) and (d.last(g["channel"]) or 0) > 0]
        tells = lambda g: d.last(g["status"]) in (0.0, 1.0, 2.0) and d.last(g["channel"]) is not None   # below or above range still tells the state
        state_g = [g for g in mine if g.get("state") == "1" and tells(g)]
        stand = [g for g in mine if g.get("state") not in ("0", "1", "", None) and tells(g)]       # used while the first gauge cannot tell
        high = [d.last(g["channel"]) for g in (state_g or stand) if d.last(g["channel"]) > pressurewatch.HIGH]
        seen = [g for g in mine if d.last(g["channel"]) is not None]
        # reference: the hot cathode when it measures, else the lowest cold cathode; never a Pirani or a differential gauge
        hot = [(p, g) for p, g in valid if gauge_kind(g) == "hot cathode" and p < pressurewatch.HIGH]
        cold = [(p, g) for p, g in valid if gauge_kind(g) != "hot cathode" and (gauge_kind(g) in ("cold cathode", "") or p < pressurewatch.VAC)
                and p < pressurewatch.HIGH]                      # a reading below 1e-4 mbar is an ionisation gauge whatever its label
        best = min(hot, key=lambda x: x[0]) if hot else (min(cold, key=lambda x: x[0]) if cold else None)
        wrong = [(p, g) for p, g in cold if best and best[0] < 1e-6 and p >= COLD_MAX]
        if not hot and cold and all(p >= COLD_MAX for p, g in cold):
            wrong, best = cold, None                             # no reference, and the cold cathodes read where they cannot measure
        hot_off = [g for g in mine if gauge_kind(g) == "hot cathode" and d.last(g["status"]) is not None and g not in [x[1] for x in hot]]
        vol[v] = {"n": len(mine), "valid": len(valid) - len(wrong), "seen": len(seen), "high": max(high) if high else None,
                  "best": best if not high else None, "wrong": wrong, "hot_off": hot_off}

    def gauge_badge(v):
        s = vol.get(v)
        if not s:
            return None
        state = "none" if not s["seen"] else ("bad" if s["wrong"] or not s["valid"] else "ok")
        tip = "%s: %d of %d gauges give a valid reading" % (place_name(v), s["valid"], s["n"])
        if s["wrong"]:
            tip += "; in error: " + ", ".join("%s (%s) reads %.1e mbar" % (g["label"], gauge_kind(g) or "gauge", p) for p, g in s["wrong"])
        return state, tip, len(s["wrong"])

    def pressure_text(v):
        s = vol.get(v)
        if not s or not s["seen"]:
            return "no data", "var(--note)"
        if s["high"] is not None:
            return "%s, %.2g mbar" % (pressurewatch.operation(s["high"]).replace("at intermediate pressure", "intermediate"), s["high"]), "var(--warn)"
        if s["best"]:
            return "%.1e mbar (%s)" % (s["best"][0], s["best"][1]["label"].split()[-1]), "currentColor"
        if s["hot_off"]:
            return "hot cathode off", "var(--note)"
        if s["valid"]:
            return "no vacuum reading", "var(--note)"       # the valid gauges read near atmosphere: not gauges of the volume
        return "no valid reading", "var(--crit)"

    # RGAs
    rga_place = {"VAC_TOWERBS_RGAGd4": "BS", "VAC_LINK_DET_RGAGc4": "SR-DET", "VAC_LINK_PR_RGAGe4": "PR-BS",
                 "VAC_TUBE1200W_RGAGa5": "T1200W", "VAC_TUBE1200N_RGAGa5": "T1200N", "VAC_RGA1500W_RGAGe4": "T1500W"}
    leaks = []
    if (pathlib.Path(args.data) / "leak.sqlite").exists():
        leaks = leakwatch.Watch(pathlib.Path(args.data) / "leak.sqlite").evaluate(leakwatch.day_of(now) - 1)
    rga = {}
    for r in leaks:
        if r["prefix"] in rga_place:
            rga.setdefault(rga_place[r["prefix"]], []).append(r)

    def rga_badge(p):
        rs = rga.get(p)
        if not rs:
            return None
        worst = "bad" if any(r["status"] in ("alarm", "rising") for r in rs) else ("warn" if any(r["status"] in ("stuck", "silent") for r in rs) else "ok")
        return worst, "; ".join("%s: %s" % (r["label"], r["text"].split("   ")[0]) for r in rs), sum(r["status"] != "quiet" for r in rs)

    def badges(p, x, y, anchor="start", cols=0):
        """Row of icons for a place, starting (or centred, or ending) at x; cols: wrap into a grid centred on x."""
        items = []
        for kind, _ in KINDS:
            b = gauge_badge(p) if kind == "G" else (rga_badge(p) if kind == "R" else (group_state(p, kind) if (p, kind) in groups else None))
            if b:
                items.append((kind,) + b)
        step = 25
        if cols:
            return "".join(badge(x - (min(cols, len(items) - cols * (i // cols)) - 1) * step / 2 + (i % cols) * step, y + 24 * (i // cols), k, s_, tip, n)
                           for i, (k, s_, tip, n) in enumerate(items))
        x0 = x - (len(items) - 1) * step / 2 if anchor == "middle" else (x - (len(items) - 1) * step if anchor == "end" else x)
        return "".join(badge(x0 + i * step, y, k, s, tip, n) for i, (k, s, tip, n) in enumerate(items))

    def valve_state(chs, closed):
        vals = [d.last(c) for c in chs]
        if any(v is None for v in vals):
            return "no data", "no data"
        tip = ", ".join("%s = %d" % (c.replace("VAC_", ""), v) for c, v in zip(chs, vals))
        if any(v == closed for v in vals):
            return "closed", tip
        return ("open", tip) if all(v in (1, 2) for v in vals) else ("state %d" % vals[0], tip)

    def changes(chs):
        n = 0
        for c in chs:
            y = d.col(c)
            y = y[np.isfinite(y)]
            n += int((np.diff(np.round(y)) != 0).sum()) if len(y) > 1 else 0
        return n

    def tower(x, y, p, label, side):
        """side: where the pressure and the icons go (N, S, E, W)."""
        ptext, pcol = pressure_text(p)
        out = '<circle cx="%d" cy="%d" r="27" fill="var(--vol)" stroke="currentColor" stroke-width="1.8"/>' % (x, y) + txt(x, y + 4.5, label, 13, "middle", True)
        if side is None:
            return out
        if side == "E":
            out += txt(x + 36, y - 6, ptext, 11, "start", False, pcol) + badges(p, x + 46, y + 12)
        elif side == "W":
            out += txt(x - 36, y - 6, ptext, 11, "end", False, pcol) + badges(p, x - 46, y + 12, "end")
        elif side == "S":
            out += txt(x, y + 44, ptext, 11, "middle", False, pcol) + badges(p, x, y + 60, "middle")
        else:
            out += txt(x, y - 54, ptext, 11, "middle", False, pcol) + badges(p, x, y - 40, "middle")
        return out

    def trap(x, y, p, label, vertical, side):
        w, h = (46, 60) if vertical else (60, 46)
        ptext, pcol = pressure_text(p)
        out = '<rect x="%d" y="%d" width="%d" height="%d" rx="5" fill="var(--vol)" stroke="currentColor" stroke-width="1.8"/>' % (x - w / 2, y - h / 2, w, h)
        out += txt(x, y - 2, label.split()[0], 12, "middle", True) + txt(x, y + 12, "cryotrap", 10, "middle")
        if side == "E":
            out += txt(x + w / 2 + 10, y - 6, ptext, 11, "start", False, pcol) + badges(p, x + w / 2 + 20, y + 12)
        elif side == "S":
            out += txt(x, y + h / 2 + 17, ptext, 11, "middle", False, pcol) + badges(p, x, y + h / 2 + 33, "middle")
        else:
            out += txt(x, y - h / 2 - 27, ptext, 11, "middle", False, pcol) + badges(p, x, y - h / 2 - 13, "middle")
        return out

    def pipe(x1, y1, x2, y2):
        return '<line x1="%d" y1="%d" x2="%d" y2="%d" stroke="var(--pipe)" stroke-width="9" stroke-linecap="round"/>' % (x1, y1, x2, y2)

    def sep(x, y, vertical, a, b):
        for chs, va, vb, name, closed in seps:
            if {va, vb} == {a, b}:
                state, tip = valve_state(chs, closed)
                return valve(x, y, vertical, state, name, tip)
        return ""

    def tube(x, y, label, p, anchor="middle"):
        ptext, pcol = pressure_text(p)
        return txt(x, y, label, 11.5, anchor, True, "var(--muted)") + txt(x, y + 14, ptext, 11, anchor, False, pcol)

    # --- Central Building
    cb = "".join(pipe(*p) for p in ((560, 22, 560, 560), (70, 300, 980, 300), (300, 560, 560, 560)))
    cb += tube(574, 30, "North tube, 3 km", "TUBEN", "start") + tube(64, 244, "West tube, 3 km", "TUBEW", "start")
    cb += trap(560, 105, "CRYONI", "NI cryotrap", True, "E") + trap(250, 300, "CRYOWI", "WI cryotrap", False, "S")
    cb += tower(560, 200, "NI", "NI", "E") + tower(400, 300, "WI", "WI", "S") + tower(560, 300, "BS", "BS", None)
    cb += tower(770, 300, "SR", "SR", "S") + tower(970, 300, "DET", "DET", "S")
    cb += tower(560, 420, "PR", "PR", "E") + tower(560, 560, "IB", "IB", "E") + tower(300, 560, "MC", "MC", "W")
    for x, y, vert, a, b in ((560, 58, True, "CRYONI", "TUBEN"), (560, 153, True, "NI", "CRYONI"), (560, 250, True, "BS", "NI"),
                             (560, 360, True, "PR", "BS"), (560, 490, True, "IB", "PR"), (430, 560, False, "IB", "MC"),
                             (175, 300, False, "CRYOWI", "TUBEW"), (325, 300, False, "WI", "CRYOWI"), (480, 300, False, "BS", "WI"),
                             (665, 300, False, "BS", "SR"), (870, 300, False, "SR", "DET")):
        cb += sep(x, y, vert, a, b)
    # BS pressure and icons in the free quadrant, links beside their valves
    bt, bc = pressure_text("BS")
    cb += txt(512, 238, bt, 11, "end", False, bc) + badges("BS", 503, 256, "end")
    cb += txt(518, 384, "PR link", 10.5, "end", False, "var(--muted)") + badges("PR-BS", 508, 402, "end")
    cb += txt(610, 480, "IB cryolink", 10.5, "start", False, "var(--muted)") + badges("IB-PR", 620, 498)
    cb += txt(665, 264, "SR link", 10.5, "middle", False, "var(--muted)") + badges("BS-SR", 665, 242, "middle")
    cb += txt(870, 264, "DET link, cryolink", 10.5, "middle", False, "var(--muted)") + badges("SR-DET", 870, 242, "middle")
    cb += txt(110, 470, "Common to the building", 10.5, "start", False, "var(--muted)") + badges("CB", 120, 490)
    cb += txt(300, 610, "Mode-cleaner building", 10.5, "middle", False, "var(--muted)")
    # --- end buildings
    ne = pipe(200, 30, 200, 430) + tube(214, 424, "North tube, 3 km", "TUBEN", "start")
    ne += tower(200, 70, "NE", "NE", "E") + trap(200, 235, "CRYONE", "NE cryotrap", True, "E")
    ne += sep(200, 150, True, "NE", "CRYONE") + sep(200, 330, True, "CRYONE", "TUBEN")
    we = pipe(40, 150, 460, 150) + tube(456, 92, "West tube, 3 km", "TUBEW", "end")
    we += tower(80, 150, "WE", "WE", "S") + trap(260, 150, "CRYOWE", "WE cryotrap", False, "S")
    we += sep(170, 150, False, "WE", "CRYOWE") + sep(370, 150, False, "CRYOWE", "TUBEW")
    # --- the two arm tunnels, station by station
    def tunnel(y, arm, stations, far, far_trap):
        X = lambda m: 110 + m * 840 / 3000.0
        out = pipe(40, y, 1020, y) + txt(40, y - 44, "%s tunnel" % ("North" if arm == "N" else "West"), 13, "start", True)
        out += badges("TUBE" + arm, 150, y - 48) + txt(36, y + 30, "Central", 10.5, "start", False, "var(--muted)") + txt(36, y + 43, "Building", 10.5, "start", False, "var(--muted)")
        out += txt(1024, y + 30, far, 10.5, "end", False, "var(--muted)") + txt(1024, y + 43, "building", 10.5, "end", False, "var(--muted)")
        out += sep(72, y, False, "CRYO%sI" % arm, "TUBE" + arm) + sep(988, y, False, far_trap, "TUBE" + arm)
        for m in stations:
            p = "T%d%s" % (m, arm)
            x = X(m)
            out += '<line x1="%.0f" y1="%d" x2="%.0f" y2="%d" stroke="currentColor" stroke-width="2"/>' % (x, y - 9, x, y + 9)
            out += txt(x, y - 15, "%d m" % m, 11.5, "middle", True)
            st = vol.get(p)
            if st:
                ptext, pcol = pressure_text(p)
                out += "<g>%s<title>%s</title></g>" % (txt(x, y + 24, ptext.split(" mbar")[0] if "mbar (" in ptext else ptext.replace("intermediate, ", "").replace("in air, ", "air "), 10.5, "middle", False, pcol), esc(ptext))
            out += badges(p, x, y + 44, cols=2)
        return out
    tun = tunnel(70, "N", (300, 600, 900, 1200, 1800, 2400, 3000), "North End", "CRYONE") + tunnel(250, "W", (0, 300, 600, 1200, 1500, 1800, 2400, 3000), "West End", "CRYOWE")
        # --- 1500 N lab: the control units as the channels name them
    units = sorted({p for p, _ in groups if p.startswith("LAB") and p != "LABRGA"})
    what = {"LAB1": "gauges, bake-out", "LAB2": "gauges, turbo pump", "LAB3": "turbo pump", "LAB4": "ion pumps, gauges", "LAB5": "gauges, bake-out"}
    lab = ""
    for i, u in enumerate(units + ["LABRGA"]):
        x, y = 20 + 240 * (i % 4), 16 + 116 * (i // 4)
        lab += '<rect x="%d" y="%d" width="220" height="96" rx="5" fill="var(--vol)" stroke="currentColor" stroke-width="1.5"/>' % (x, y)
        lab += txt(x + 110, y + 24, "RGA (Gc4, Ge4)" if u == "LABRGA" else "Unit %s" % u[3:], 13, "middle", True)
        lab += txt(x + 110, y + 41, "residual gas" if u == "LABRGA" else what.get(u, ""), 11, "middle", False, "var(--muted)") + badges(u, x + 110, y + 70, "middle")
    lab_w, lab_h = 990, 16 + 116 * ((len(units) + 4) // 4)

    # --- anomalies
    items, curves = [], []
    for r in leaks:
        if r["status"] in ("alarm", "rising"):          # every analyser of the leak watch, drawn on a plan or not
            items.append((1, 0, "%s, RGA: %s" % (r["label"], r["text"]), LEAK))
        elif r["status"] in ("stuck", "silent"):
            items.append((2, 0, "%s, RGA: %s" % (r["label"], r["text"]), LEAK))
    pfile = pathlib.Path(args.data) / "pressure.sqlite"
    if pfile.exists():
        pcon = sqlite3.connect(str(pfile), timeout=30)
        pcon.executescript(pressurewatch.SCHEMA)
        dms, gauge_of = pressurewatch.dms_limits(ROOT / "config"), {g["channel"]: g for g in gauges}
        for e in pressurewatch.stored(pcon, t0):
            if e["start"] > now:                                   # a page drawn again for a past period
                continue
            first_line = pressurewatch.describe(e).split("\n")
            items.append((1 if pressurewatch.important(e) else 3, e["start"], " ".join(x.strip() for x in first_line[:2]), PRES))
            if e["kind"] == "gauge" and e.get("base"):
                end = now if e.get("open") else e["end"]
                pad, g = min(12 * 3600, max(3 * 3600, end - e["start"])), gauge_of.get(e["key"])
                curves.append(dict(
                    sev=1 if pressurewatch.important(e) else 3, t=e["start"], rank=e["peak"], channel=e["key"], title="%s: pressure rise" % e["label"], t0=e["start"] - pad, t1=end + pad,
                    unit="mbar", log=True, positive=True, extreme="max", spans=[(e["start"], end, "episode")],
                    lines=[(e["base"], "usual level", "usual")] + ([(dms[e["key"]], "DMS limit", "limit")] if e["key"] in dms else []),
                    ok=(g["status"], float(g.get("ok") or 0)) if g and g.get("status") else None,
                    caption="Up to %.1f times the level of the 24 hours before%s. %s." % (e["peak"], ", still going on" if e.get("open") else "", e["verdict"].rstrip("."))))
    for r in repeats.over(store, t0, now, ROOT / "config"):          # a gauge that repeats the same small dip or peak
        it, g = r["items"], next((x for x in gauges if x["channel"] == r["channel"]), None)
        items.append((2, it[-1]["start"], repeats.line(r) + ". Each one is far inside the limits: it is the repetition that is told.", PRES))
        a0, a1 = max(t0, it[0]["start"] - 6 * 3600), min(now, it[-1]["end"] + 6 * 3600)
        curves.append(dict(
            sev=2, t=it[-1]["start"], rank=len(it), channel=r["channel"], title="%s: repeated %s" % (r["label"], repeats.word(r["sign"])), t0=a0, t1=a1,
            unit="mbar", log=True, positive=True, extreme="min" if r["sign"] < 0 else "max", spans=[(e["start"], e["end"], repeats.word(r["sign"], False) if i == 0 else "") for i, e in enumerate(it)],
            ok=(g["status"], float(g.get("ok") or 0)) if g and g.get("status") else None,
            caption="%d %s of about %.0f %% for about %d minutes each, the gauge back at its level in between." % (
                len(it), repeats.word(r["sign"]), 100 * float(np.median([abs(e["depth"]) for e in it])), round(float(np.median([e["minutes"] for e in it]))))))
    for v, s in vol.items():
        if s["high"] is not None and v not in ("TUBEN", "TUBEW"):
            items.append((2, 0, "%s is %s (%.2g mbar)." % (place_name(v), pressurewatch.operation(s["high"]), s["high"]), PRES))
        elif s["seen"] and not s["valid"] and not s["wrong"]:
            items.append((2, now, ("%s: its only gauge gives no valid reading." % place_name(v)) if s["n"] == 1 else "%s: none of its %d gauges gives a valid reading." % (place_name(v), s["n"]), PRES))
        if re.match(r"T\d", v) or not v.startswith("TUBE"):
            for p, g in s["wrong"]:
                items.append((2, now, "%s: gauge %s (%s) says it is valid and reads %.1e mbar%s. A cold cathode cannot read there: gauge in error." % (
                    place_name(v), g["label"].split()[-1], gauge_kind(g) or "gauge", p,
                    ", while the reference %s reads %.1e mbar" % (s["best"][1]["label"].split()[-1], s["best"][0]) if s["best"] else ""), PRES))
            if s["hot_off"] and not s["best"] and re.match(r"T\d", v):
                items.append((3, now, "%s: hot cathode Ga4 has its emission off and no cold cathode measures: no pressure reading at this station." % place_name(v), PRES))
    for chs, a, b, name, closed in seps:
        n = changes(chs)
        if n:
            items.append((3, 0, "%s changed state %d time%s in the period; it is %s now." % (name, n, "" if n == 1 else "s", valve_state(chs, closed)[0]), VALV))
    by_place = {}
    for e in events:
        p = place(e["channel"])
        if p and e["category"] in CATEGORY:
            topic = VALV if e["category"] == "Valve" else (COMM if e["category"] in ("Instrument com", "Rack") else INST)
            by_place.setdefault((topic, building(p), p), []).append(e)
    elsewhere = sum(1 for e in events if e["end"] is None and not place(e["channel"], True) and e["category"] in CATEGORY)
    for (topic, _, p), evs in sorted(by_place.items()):
        new = [e for e in evs if e["end"] is None and not e["preexisting"] and e["start"] >= t0 and e["start"] > first + 60]
        old = [e for e in evs if e["end"] is None and e not in new]
        gone = [e for e in evs if e["end"] is not None]
        live = abs(time.time() - now) < 900                    # only a page of the present can say what fails now
        show = lambda es: "; ".join(status.explain(e["category"], e["label"], e["channel"], e["last_value"], e["kind"], now=live and e["end"] is None) for e in es[:8]) + (
            "; and %d more" % (len(es) - 8) if len(es) > 8 else "")
        if new:
            items.append((2, min(e["start"] for e in new), "%s: %d status%s left normal in the period and still is: %s (first on %s UTC)." % (
                place_name(p), len(new), "" if len(new) == 1 else "es", show(new), stamp(min(e["start"] for e in new))), topic))
        if old:                                                 # from the earliest start SuAI knows
            s0 = min(e["start"] for e in old)
            pre = any(e["preexisting"] and e["start"] <= s0 + 60 for e in old)
            since = (", already so when SuAI started watching it, %s UTC" if pre else " since before the period, since %s UTC") % stamp(s0)
            items.append((3, s0, "%s: %d status%s not normal%s: %s." % (
                place_name(p), len(old), "" if len(old) == 1 else "es", since, show(old)), topic))
        if gone:                                                # one line per status: how often it went wrong, for how long
            per = {}
            for e in gone:
                per.setdefault(e["channel"], []).append(e)
            parts = []
            for ch, es in sorted(per.items()):
                last = max(es, key=lambda e: e["end"])
                total = sum(e["end"] - max(e["start"], t0) for e in es)
                what = status.explain(last["category"], last["label"], ch, last["last_value"], last["kind"])
                parts.append("%s, %s, %s in total, last on %s UTC" % (what, "once" if len(es) == 1 else "%d times" % len(es),
                                                                      statuswatch._dur(total), stamp(last["end"])))
                if last["category"] == "Golden" and last["kind"] == "anomaly":
                    seen = sorted({e.get("detail") for e in es if e.get("detail")})
                    parts[-1] += ": " + (" / ".join(seen) if seen else "which condition failed was not recorded at that time")
            items.append((3, 2, "%s: not normal for a moment in the period and normal again now: %s." % (place_name(p), "; ".join(parts[:8])), topic))
    if elsewhere:
        items.append((3, 9, "%d more statuses are not normal outside these places (squeezing line, other systems); they are in the weekly report." % elsewhere, "Elsewhere"))

    def legend_icon(inner, w=26):
        return '<svg width="%d" height="24" viewBox="0 0 %d 24">%s</svg>' % (w, w, inner)
    legend = "".join("<li>%s<span>%s</span></li>" % (legend_icon(badge(13, 12, k, "ok")), esc(label)) for k, label in KINDS)
    legend += "<li>%s<span>all statuses normal</span></li>" % legend_icon(badge(13, 12, "G", "ok"))
    legend += "<li>%s<span>a status not normal; the number counts them</span></li>" % legend_icon(badge(13, 12, "G", "bad", n=2), 34)
    legend += "<li>%s<span>RGA gives no usable spectrum</span></li>" % legend_icon(badge(13, 12, "R", "warn"))
    legend += "<li>%s<span>no data</span></li>" % legend_icon(badge(13, 12, "G", "none"))
    legend += "<li>%s<span>separation valve open</span></li>" % legend_icon(valve(30, 22, False, "open", "", "").replace(">open<", "><"), 60).replace('height="24" viewBox="0 0 60 24"', 'height="24" viewBox="14 9 32 26"')
    legend += "<li>%s<span>separation valve closed</span></li>" % legend_icon(valve(30, 22, False, "closed", "", "").replace(">closed<", "><"), 60).replace('height="24" viewBox="0 0 60 24"', 'height="24" viewBox="14 9 32 26"')
    period = "%s to %s" % (day(t0), time.strftime("%d %b %Y", time.gmtime(now)).lstrip("0"))
    note = ("Schematic, not to scale. Each volume shows its hot-cathode reading when there is one measuring, otherwise the lowest cold-cathode reading, and one icon per kind of instrument; "
            "an icon turns red when one of its statuses is not normal. Hover an icon or a valve for the detail. Only the valves that separate two volumes are drawn.")
    body = major_card(args.data, t0, now) + '<figure><h2>Central Building</h2>%s<figcaption>%s The link and cryolink instruments are placed beside the passage they belong to; that placement is assumed from their names.</figcaption></figure>' % (
        svg(1060, 630, "Vacuum volumes, separation valves and instruments of the Central Building", cb), note)
    body += '<div class="pair"><figure><h2>North End building</h2>%s</figure><figure><h2>West End building</h2>%s</figure></div>' % (
        svg(480, 450, "Vacuum volumes, separation valves and instruments of the North End building", ne),
        svg(480, 270, "Vacuum volumes, separation valves and instruments of the West End building", we))
    body += '<figure><h2>North and West tunnels</h2>%s<figcaption>The 3 km tubes with their pumping stations, by distance from the Central Building. Under each station: the hot-cathode reading (Ga4) in mbar when it measures, otherwise the lowest cold cathode, then its instruments. At 1500 m West only the RGA on the main tube is shown; the cryogenic and small-tube experiments there, the 1500 N lab and the squeezing line along the North tunnel are left out. The 300 m stations of both tunnels and the 0 m station West are not installed: drawn dashed, nothing is reported for them.</figcaption></figure>' % (
        svg(1060, 400, "Pumping stations of the North and West tunnels with their pressures and instrument statuses", tun))
    trend = ""
    tfile = pathlib.Path(args.data) / "gaugetrend.sqlite"
    if tfile.exists():                                          # evolution of the link gauges over three months: shown when one of them changed
        gcon, today = gaugetrend.open_db(args.data), int(now // 86400)
        lines = [(g["label"], gaugetrend.series(gcon, g["channel"], today - 90, today)) for g in gaugetrend.load(ROOT / "config" / "trend_gauges.csv")]
        notes, changed = [], []
        for label, rows in lines:
            if len(rows) >= 14:
                a0, a1 = np.median([r[1] for r in rows[:7]]), np.median([r[1] for r in rows[-7:]])
                notes.append("%s: %s in the first week, %s in the last (%+.0f %%), %d days with a measurement" % (label, sci(a0), sci(a1), 100 * (a1 - a0) / a0, len(rows)))
                if a1 >= (1 + TREND_RISE) * a0:
                    changed.append(label)
                    items.append((3, now, "%s: its daily median went from %s to %s mbar in 90 days (%+.0f %%); curve below." % (label, sci(a0), sci(a1), 100 * (a1 - a0) / a0), PRES))
        chart = trend_chart(lines, today - 90, today) if changed else ""
        if chart:
            trend = '<figure><h2>%s: pressure over 90 days</h2>%s<figcaption>Shown because the level of %s rose by %d %% or more between the first and the last week. ' \
                    'One median a day of each gauge, kept only while the gauge says it is measuring; logarithmic scale; a break in a line is a stretch of days without a valid measurement. ' \
                    '%s.</figcaption></figure>' % (" and ".join(l for l, _ in lines), chart, " and ".join(changed), round(100 * TREND_RISE), ". ".join(notes))
    body += '<section class="card"><h2>Legend</h2><ul class="legend">%s</ul></section>' % legend
    body += anomalies_card(items, period, (LEAK, PRES, VALV, INST, COMM) + (("Elsewhere",) if elsewhere else ()), now)
    body += curves_card(curves, lambda chans, a, b: Data(store, chans, b, (b - a) / 86400.0), now)
    body += trend
    lead = "State on %s UTC; anomalies of the period %s. Read-only watch by the SuAI supervisor." % (stamp(now), period)
    return page("Vacuum system: buildings and tunnels", lead, body)


# ------------------------------------------------------------------------------------------------ O2 sensors and tanks
ZONES = {
    "CB": (("Tank zone (A)", ("ZONE_A_H120", "ZONE_A_H60"), ("ZONE_A_PUSH",)),
           ("West input zone (B, C)", ("ZONE_B_H120", "ZONE_B_H170", "ZONE_C_H120", "ZONE_C_H60"), ("ZONE_B_PUSH", "ZONE_C_PUSH")),
           ("North input zone (D, E)", ("ZONE_D_H120", "ZONE_D_H170", "ZONE_E_H120", "ZONE_E_H60"), ("ZONE_D_PUSH_EXT", "ZONE_D_PUSH_INT", "ZONE_E_PUSH")),
           ("Detection zone (F)", ("ZONE_F_H120", "ZONE_F_H60"), ("ZONE_F_PUSH",)),
           ("Injection zone (G)", ("ZONE_G_H120", "ZONE_G_H60"), ("ZONE_G_PUSH",)),
           ("Clean-room zone", ("CLEANROOM_UP", "CLEANROOM_DOWN"), ())),
    "END": (("Base-room zone", ("BASEROOM_UP", "BASEROOM_DOWN"), ()),
            ("Clean-room zone", ("CLEANROOM_UP", "CLEANROOM_DOWN"), ()),
            ("Tower and cryotrap zone", ("TOWER_SX_UP", "TOWER_SX_DOWN", "TOWER_DX_UP", "TOWER_DX_DOWN"), ("MAIN_PUSH",)),
            ("Tunnel zone", ("TUNNEL_UP", "TUNNEL_DOWN", "TUNNELDOOR_UP", "TUNNELDOOR_DOWN"), ("TUNNEL_PUSH",))),
}
POS = {"CB": ((30, 60), (30, 190), (330, 60), (630, 190), (330, 330), (630, 330)), "END": ((30, 60), (330, 60), (30, 175), (330, 175))}
SHORT = lambda s: s.replace("ZONE_", "").replace("TOWER_SX", "tower left").replace("TOWER_DX", "tower right").replace("TUNNELDOOR", "tunnel door").replace(
    "CLEANROOM_", "").replace("BASEROOM_", "").replace("_", " ").replace("UP", "up").replace("DOWN", "down").replace("TUNNEL", "tunnel").replace(
    " H", " h").replace("PUSH", "push").replace("EXT", "ext").replace("INT", "int").replace("MAIN", "main")


def safety(args):
    now, days = args.now, args.days
    t0 = now - days * 86400
    store = Store(args.data)
    sensors = o2watch.load_sensors(ROOT / "config/o2_sensors.csv")
    names = []
    for b in ("CB", "NE", "WE"):
        for _, ss, pp in ZONES["CB" if b == "CB" else "END"]:
            for s in ss + pp:
                names += ["VAC_%s_O2_%s" % (b, s), "VAC_%s_O2_%s_ST" % (b, s)]
        names += ["VAC_%s_O2_%s" % (b, c) for c, _ in o2watch.SYSTEM] + ["VAC_%s_O2_LN2VALVE" % b, "VAC_%s_O2_ELECTROVALVE_ST" % b]
    d = Data(store, names, now, days)
    ocon = o2watch.open_db(args.data)
    aged = {a["channel"]: a for a in o2watch.ageing(ocon, sensors, int(now // 86400))}
    tcon = tanks.open_db(args.data)
    items, figures, curves = [], [], []
    statuses = [d.last("VAC_%s_O2_%s_ST" % (s["station"], s["channel"].split("_O2_")[1])) for s in sensors]
    usual = max(set(x for x in statuses if x is not None), key=statuses.count) if any(x is not None for x in statuses) else None

    def sensor(b, s, zone=""):
        """state, value text, tooltip of one sensor."""
        ch = "VAC_%s_O2_%s" % (b, s)
        v, st, a = d.last(ch), d.last(ch + "_ST"), aged.get(ch)
        label = "%s, %s%s" % ({"CB": "Central Building", "NE": "North End", "WE": "West End"}[b], zone + " " if SHORT(s) in ("up", "down") else "", SHORT(s))
        if v is None:
            return "none", "no data", label + ": no data"
        why = []
        if not o2watch.PLAUSIBLE[0] <= v <= o2watch.PLAUSIBLE[1]:
            why.append((1, "reads %.1f %%, not a plausible value: sensor to replace" % v))
        if v < o2watch.LOW and v >= o2watch.PLAUSIBLE[0]:
            why.append((1, "reads %.1f %%, below %.1f %%" % (v, o2watch.LOW)))
        if st is not None and usual is not None and st != usual:
            why.append((2, "status %d: %s; the other sensors read %d (%s)" % (st, o2watch.status_text(st), usual, o2watch.status_text(usual))))
        if a and a["drift"] is not None and a["drift"] <= o2watch.DRIFT and a["loss"] >= o2watch.MIN_LOSS and o2watch.PLAUSIBLE[0] <= a["value"] <= o2watch.PLAUSIBLE[1]:
            when_ = time.strftime("%b %Y", time.gmtime(now + (a["value"] - o2watch.LOW) / -a["drift"] * 365.25 * 86400)) if a["value"] > o2watch.LOW else "now"
            why.append((3, "ageing: lost %.1f %% in %d days (%.1f %% per year), would read %.1f %% around %s" % (
                a["loss"], a["span"], -a["drift"], o2watch.LOW, when_)))
        if a and abs(a["offset"]) >= o2watch.OFFSET:
            why.append((3, "%+.1f %% from the other sensors of the building" % a["offset"]))
        for sev, w in why:
            slow = w.startswith("ageing") or "from the other sensors" in w
            items.append((sev, 0, "%s: %s." % (label, w), AGE if slow else SENS))
            if slow:                                    # a drift of months: one median a day, since the last step of the sensor
                past = ocon.execute("SELECT day, median FROM daily WHERE channel=? AND day>=? ORDER BY day", (ch, int(now // 86400) - max(60, int(a["span"]) + 14))).fetchall()
                series = tuple(np.array([r[k] for r in past], float) * (86400.0 if k == 0 else 1.0) for k in (0, 1, 1, 1))
                curves.append(dict(sev=sev, t=now, key=ch + " ageing", channel=ch, title="%s: oxygen reading, one median a day" % label, t0=series[0][0] if len(past) else now, t1=now,
                                   unit="% O2", series=series, join=True, lines=[(o2watch.LOW, "reported below", "limit")],
                                   spans=[(a["since"] * 86400.0, a["since"] * 86400.0, "last step")] if a.get("since") else [],
                                   caption=w[0].upper() + w[1:] + ". Days are missing in the older part of the record: the line joins the days that are there."))
            else:
                curves.append(dict(sev=sev, t=now, key=ch, channel=ch, title="%s: oxygen reading" % label, t0=t0, t1=now, unit="% O2", extreme="min",
                                   series=(d.t, d.col(ch), d.col(ch, "min"), d.col(ch, "max")), lines=[(o2watch.LOW, "reported below", "limit")], caption=w[0].upper() + w[1:] + "."))
        state = "ok" if not why else ("bad" if min(x[0] for x in why) <= 2 else "warn")
        return state, "%.1f %%" % v, label + ": " + ("; ".join(w for _, w in why) if why else "normal, status %s" % ("%d (%s)" % (st, o2watch.status_text(st)) if st is not None else "unknown"))

    def dot(x, y, state):
        c = COLOR[state]
        return '<circle cx="%d" cy="%d" r="5.5" fill="%s" stroke="%s" stroke-width="1.6"%s/>' % (
            x, y, c if state != "none" else "none", c, ' stroke-dasharray="2.5 2"' if state == "none" else "")

    def push(x, y, b, s):
        v = d.last("VAC_%s_O2_%s" % (b, s))
        state = "none" if v is None else ("ok" if v == 0 else "bad")
        if state == "bad":
            items.append((1, 0, "%s, %s: push button reads %d." % (b, SHORT(s), v), SYST))
        c = COLOR[state]
        return '<g><rect x="%d" y="%d" width="10" height="10" fill="%s" stroke="%s" stroke-width="1.6"/><title>%s</title></g>' % (
            x - 5, y - 5, c if state == "bad" else "none", c, esc("%s: %s" % (SHORT(s), "no data" if v is None else ("not pressed" if v == 0 else "value %d" % v))))

    def tank(x, y, code, title, valve_ch):
        m = tanks.measure(tcon, code, t0, now)
        out = '<rect x="%d" y="%d" width="64" height="150" rx="32" fill="none" stroke="currentColor" stroke-width="1.8"/>' % (x, y)
        if m:
            frac = max(0.0, min(1.0, m["level"] / m["top"])) if m["top"] else 0
            h = 146 * frac
            out = ('<clipPath id="tank%s"><rect x="%d" y="%d" width="60" height="146" rx="30"/></clipPath><rect x="%d" y="%.0f" width="60" height="%.0f" fill="var(--liquid)" clip-path="url(#tank%s)"/>'
                   % (code, x + 2, y + 2, x + 2, y + 2 + 146 - h, h, code)) + out
            out += txt(x + 32, y + 80, "%.1f m³" % m["level"], 13, "middle", True) + txt(x + 32, y + 96, "%d %% of %.1f" % (100 * frac, m["top"]), 10.5, "middle")
            lines = ["%.2f bar" % m["bar"] if m["bar"] is not None else "pressure: no data"]
            if m["rate"]:
                lines.append("uses %.2f m³ a day" % m["rate"])
            if m["fills"]:
                lines.append("refilled %s, +%.1f m³" % (day(m["fills"][-1][0] * 3600), m["fills"][-1][2] - m["fills"][-1][1]))
            for i, line in enumerate(lines):
                out += txt(x + 32, y + 168 + 14 * i, line, 11, "middle")
            for w in tanks.warnings(m):
                items.append((1, 0, "%s: %s." % (title, w.lower()), TANK))
                past = tcon.execute("SELECT hour, level FROM hourly WHERE tank=? AND hour>=? ORDER BY hour", (code, int(now // 3600) - 30 * 24)).fetchall()
                series = tuple(np.array([r[k] for r in past], float) * (3600.0 if k == 0 else 1.0) for k in (0, 1, 1, 1))
                low = tanks.dms_limit(status.load_rules(str(ROOT / "config" / "status_rules.csv")), code)
                curves.append(dict(sev=1, t=now, key="tank " + code, chapter="NITROGEN TANKS", channel="VAC_%s_LN2_LEVEL" % code, title="%s: level over 30 days" % title, t0=now - 30 * 86400, t1=now, unit="m³",
                                   series=series, join=True, lines=[(low, "DMS low limit", "limit")] if low is not None else [],
                                   caption="One value an hour; a step up is a refill. %s." % (w[0].upper() + w[1:].lower())))
            if m["missing"] > 0.1 * days * 24:
                items.append((3, 0, "%s: no valid level reading for %d h of the period." % (title, m["missing"]), TANK))
        else:
            out += txt(x + 32, y + 80, "no data", 12, "middle", False, "var(--note)")
        out += txt(x + 32, y - 10, "Nitrogen tank", 12, "middle", True)
        v = d.last(valve_ch) if valve_ch in d.k else None
        if valve_ch in d.k:
            state = "no data" if v is None else "state %d" % v
            out += valve(x + 32, y + 262, False, state, "Nitrogen valve of the O2 safety system", "status value as read; its meaning is not known to the supervisor")
            out += txt(x + 32, y + 290, "safety valve", 10.5, "middle", False, "var(--muted)")
        return out

    for b, title, code in (("CB", "Central Building", "CB3"), ("NE", "North End building", "NE1"), ("WE", "West End building", "WE1")):
        zones, pos = ZONES["CB" if b == "CB" else "END"], POS["CB" if b == "CB" else "END"]
        inner, bottom = "", 0
        for (zt, ss, pp), (x, y) in zip(zones, pos):
            w, h = 270, 34 + 19 * (len(ss) + (1 if pp else 0))
            inner += '<rect x="%d" y="%d" width="%d" height="%d" rx="5" fill="var(--vol)" stroke="currentColor" stroke-width="1.3"/>' % (x, y, w, h) + txt(x + 12, y + 20, zt, 12.5, "start", True)
            for i, s in enumerate(ss):
                state, value, tip = sensor(b, s, zt.lower())
                yy = y + 40 + 19 * i
                inner += "<g>%s%s%s<title>%s</title></g>" % (dot(x + 18, yy - 4, state), txt(x + 32, yy, SHORT(s).replace(zt.split(" (")[0].lower(), ""), 11.5),
                                                              txt(x + w - 12, yy, value, 11.5, "end", state != "ok", COLOR[state] if state != "ok" else "currentColor"), esc(tip))
            if pp:
                yy = y + 40 + 19 * len(ss)
                inner += txt(x + 32 + 16 * (len(pp) - 1), yy, "push button%s" % ("" if len(pp) == 1 else "s"), 11, "start", False, "var(--muted)")
                inner += "".join(push(x + 18 + 16 * i, yy - 4, b, s) for i, s in enumerate(pp))
            bottom = max(bottom, y + h)
        # system line
        sysline = []
        for c, label in o2watch.SYSTEM:
            y_ = d.col("VAC_%s_O2_%s" % (b, c), "max")
            ok = np.isfinite(y_)
            if not ok.any():
                sysline.append((label, "no data", "none"))
            else:
                on = int((y_[ok] != 0).sum())
                last = y_[ok][-1]
                sysline.append((label, "none" if on == 0 else ("ON now (value %d)" % last if last != 0 else "on %d min in the period" % on), "ok" if on == 0 else "bad"))
                if on:
                    tt, nz = np.asarray(d.t, float)[ok], y_[ok] != 0
                    if last != 0:                                 # on now: since the end of its last off reading
                        off = np.where(~nz)[0]
                        when = ", on since %s UTC" % stamp(tt[off[-1] + 1]) if len(off) else \
                            ", already on when the period starts, %s UTC" % stamp(tt[0])
                    else:
                        when = ", last on %s UTC" % stamp(tt[nz][-1])
                    items.append((1 if c in ("ALARM", "SIREN_ST", "GSS_ALRM_ST") else 2, 0, "%s: %s %s%s." % (
                        title, label, "is on now (value %d), seen on for %s of the period covered by the buffer" % (last, duration_min(on)) if last != 0 else "was on for %d min in the period" % on, when), SYST))
        x = 30
        for label, value, state in sysline:
            inner += dot(x + 6, 28, state) + txt(x + 18, 32, "%s: %s" % (label, value), 12, "start", state == "bad", COLOR[state] if state == "bad" else "currentColor")
            x += 44 + 6.6 * len("%s: %s" % (label, value))
        tx = 940 if b == "CB" else 660
        inner += tank(tx, 80, code, title, "VAC_%s_O2_LN2VALVE" % b if b != "CB" else "VAC_CB_O2_ELECTROVALVE_ST")
        a = [aged[s["channel"]] for s in sensors if s["station"] == b and s["channel"] in aged]
        steps = [x["since"] for x in a if x["since"] is not None and o2watch.PLAUSIBLE[0] <= x["value"] <= o2watch.PLAUSIBLE[1]]
        cap = "Last calibration or replacement seen in the readings: %s, on %d of %d sensors. " % (
            time.strftime("%d %b %Y", time.gmtime(max(steps) * 86400)).lstrip("0"), len(steps), len(a)) if steps else ""
        figures.append('<figure><h2>%s</h2>%s<figcaption>%sReadings in %% of oxygen (air is %.1f %%).</figcaption></figure>' % (
            title, svg(1040 if b == "CB" else 780, max(bottom, 380) + 20, "O2 sensors by zone and the nitrogen tank of the %s" % title, inner), cap, o2watch.AIR))

    li = lambda inner, text: '<li><svg width="26" height="24" viewBox="0 0 26 24">%s</svg><span>%s</span></li>' % (inner, text)
    legend = li(dot(13, 12, "ok"), "sensor normal") + li(dot(13, 12, "warn"), "sensor ageing: drifting down, or away from the others")
    legend += li(dot(13, 12, "bad"), "reading or status not normal") + li(dot(13, 12, "none"), "no data")
    legend += li('<rect x="8" y="7" width="10" height="10" fill="none" stroke="var(--good)" stroke-width="1.6"/>', "push button, not pressed")
    legend += li('<rect x="6" y="3" width="14" height="18" rx="7" fill="var(--liquid)" stroke="currentColor" stroke-width="1.5"/>', "nitrogen tank, filled to its level")
    legend += "<li><span class=\"small\">A sensor lasts about %d months. Its age is not shown: the installation dates are not in the sensor list yet.</span></li>" % round(o2watch.LIFE_DAYS / 30.4)
    period = "%s to %s" % (day(t0), time.strftime("%d %b %Y", time.gmtime(now)).lstrip("0"))
    seen = {}
    items = [seen.setdefault(i[2], i) for i in items if i[2] not in seen]
    body = major_card(args.data, t0, now) + "".join(figures) + '<section class="card"><h2>Legend</h2><ul class="legend">%s</ul></section>' % legend + anomalies_card(items, period, (SYST, SENS, AGE, TANK), now)
    body += curves_card(curves, lambda chans, a, b: Data(store, chans, b, (b - a) / 86400.0), now)
    lead = ("State on %s UTC; anomalies of the period %s. Zones as on the safety synoptic; the sensors named tower left and right are placed in the "
            "tower and cryotrap zone, which is assumed. Hover a sensor for the detail." % (stamp(now), period))
    return page("O2 sensors and nitrogen tanks: Central, North End and West End buildings", lead, body)


# ------------------------------------------------------------------------------------------------ power (UPS)
UPS_FLAGS = (("BATTERY_WORK_ST", 1, 1, "running on battery"), ("INPUT_MAIN_ST", 0, 1, "input mains absent"), ("BATTERY_LOW_ST", 1, 1, "battery low"),
             ("UPS_FAILURE_ST", 1, 1, "UPS failure"), ("UPS_LOCKED_ST", 1, 1, "UPS locked"), ("OUTPUT_POWER_ST", 0, 1, "no output power"),
             ("ALRM_OVERLOAD_ST", 1, 2, "overload alarm"), ("ALRM_TEMP_ST", 1, 2, "temperature alarm"), ("BYPASS_ON_ST", 1, 2, "on bypass"),
             ("BYPASS_ERR", 1, 2, "bypass error"), ("NORMAL_FUNC_ST", 0, 2, "not in normal function"))     # suffix, bad value, severity, words
MAINS, FAULT, COMM_UPS, AUTONOMY = "Mains and battery", "Faults and alarms", "Communication", "Battery autonomy"
PLACE_NAME = {"CB": "Central Building", "NE": "North End", "WE": "West End", "MC": "Mode Cleaner building", "TB": "Technical Building",
              "COB": "Control Building", "MAIN": "Main Building (offices)", "RCP": "Reception"}


SQZ_LINE = ("N330", "N230", "N180", "N130", "N65", "N50")     # the 300 m squeezing line, parallel to the North tube


def load_ups(path=ROOT / "config" / "ups.csv"):
    rows = [l.rstrip("\n").split(";") for l in open(path) if l.strip() and not l.startswith("#")]
    return [dict(zip(rows[0], r)) for r in rows[1:]]


def ups_short(u):
    """Short name inside its place: 'UPS2 vacuum', 'RGA', 'gauge rack' ..."""
    m = re.search(r"UPS(\d?)$", u["name"])
    lead = {"RGA": "RGA", "XGS": "gauge rack", "PC": "counters"}.get(u["name"].split("_")[0])
    if lead:
        return lead
    return ("UPS" + m.group(1) + (" " + u["serves"].split()[0].replace("cryogenic", "cryo") if u["serves"] and len(u["serves"]) <= 24 and not u["serves"].startswith("SQZ") else "")).strip()


def chip(x, y, u, r):
    """One UPS at (x, y): battery outline filled to its charge, two lines of text. r: state, charge, rbt, tip."""
    c = COLOR[r["state"]]
    dash = ' stroke-dasharray="2.5 2"' if r["state"] == "none" else ""
    level = 0 if r["charge"] is None else max(0.0, min(1.0, r["charge"] / 100.0))
    out = '<rect x="%d" y="%d" width="24" height="13" rx="2" fill="none" stroke="%s" stroke-width="1.6"%s/>' % (x, y - 7, c, dash)
    out += '<rect x="%d" y="%d" width="3" height="6" fill="%s"/>' % (x + 24, y - 3.5, c)
    if level:
        out += '<rect x="%.1f" y="%.1f" width="%.1f" height="9" fill="%s"/>' % (x + 2, y - 5, 20 * level, c)
    out += txt(x + 32, y - 2, ups_short(u), 10.5, "start", True)
    out += txt(x + 32, y + 10, "no data" if r["charge"] is None else "%.0f %% · %.0f min" % (r["charge"], r["rbt"] or 0), 10, "start", False,
               "var(--muted)" if r["state"] in ("ok", "none") else c)
    return "<g>%s<title>%s</title></g>" % (out, esc(r["tip"]))


def meter_chip(x, y, m, r):
    """One board meter at (x, y), drawn as a dial, with the same colours as a UPS: its power, or what is missing."""
    c = COLOR[r["state"]]
    dash = ' stroke-dasharray="2.5 2"' if r["state"] == "none" else ""
    out = '<circle cx="%d" cy="%d" r="7.5" fill="none" stroke="%s" stroke-width="1.6"%s/>' % (x + 12, y, c, dash)
    if r["state"] != "none":
        out += '<line x1="%d" y1="%d" x2="%.1f" y2="%.1f" stroke="%s" stroke-width="1.6" stroke-linecap="round"/>' % (
            x + 12, y + 2, x + 12 + 5.5 * r["needle"][0], y + 2 - 5.5 * r["needle"][1], c)
    out += txt(x + 32, y - 2, m[2], 10.5, "start", True)
    out += txt(x + 32, y + 10, r["text"], 10, "start", False, "var(--muted)" if r["state"] in ("ok", "none") else c)
    return "<g>%s<title>%s</title></g>" % (out, esc(r["tip"]))


def meter_rows(store, now, days):
    """{board: state, text, needle, tip} of the board meters (mains.METERS), by the logic of the UPS: none when no channel
    of the board has data (its processes stopped), bad when the board takes less than 1 kW, warn when some of its
    channels have no data (one of its processes stopped), ok otherwise."""
    from suai import mains as mains_task
    names = [c for _pl, b, _n, _pr in mains_task.METERS for c in ([mains_task.meter_channels(b)[0]] + mains_task.meter_channels(b)[1]) if c]
    d = Data(store, names, now, days)
    out = {}
    for _pl, b, name, procs in mains_task.METERS:
        total, lines = mains_task.meter_channels(b)
        chans = ([total] if total else []) + lines
        vals = {c: d.last(c, within=600) for c in chans}
        miss = [c for c in chans if vals[c] is None]
        kw = vals[total] if total else (sum(v for v in vals.values() if v is not None) if len(miss) < len(chans) else None)
        if len(miss) == len(chans):
            state, text = "none", "no data"
        elif total and vals[total] is not None and vals[total] < mains_task.DEAD:
            state, text = "bad", "without power"
        elif miss:
            state, text = "warn", "%d of %d no data" % (len(miss), len(chans))
        else:
            state, text = "ok", "%.1f kW" % (kw / 1000)
        a = 0.0 if kw is None else min(1.0, max(0.0, kw / (300e3 if b == "TEB1" else 60e3)))   # the dial: share of a full scale
        tip = "%s (%s): %s. Channels: %s" % (name, procs, text if state != "ok" else "%.1f kW" % (kw / 1000),
                                             ", ".join("%s %s" % (c, "no data" if vals[c] is None else "%.0f W" % vals[c]) for c in chans))
        out[b] = {"state": state, "text": text, "needle": (-np.cos(np.pi * a), np.sin(np.pi * a)), "tip": tip}
    return out


def data_gaps(data, channels, t0, t1):
    """{channel: (minutes without data in [t0, t1), time its rule came in if after t0, else None)} from the status watch."""
    p = pathlib.Path(data) / "status.sqlite"
    out = {c: (0, None) for c in channels}
    if not p.exists():
        return out
    con = sqlite3.connect("file:%s?mode=ro" % p, uri=True)
    try:
        seen = dict(con.execute("SELECT channel, t FROM rules_seen").fetchall())
        gaps = con.execute("SELECT channel, start, end FROM gaps WHERE start < ? AND (end IS NULL OR end > ?)", (t1, t0)).fetchall()
    except sqlite3.OperationalError:
        return out
    finally:
        con.close()
    for c in channels:
        mine = [(s, e) for ch, s, e in gaps if ch == c]
        a = max(t0, min([seen.get(c, t0)] + [s for s, _e in mine]))      # a gap already there when the rule came in
        miss = sum(max(0, min(e if e is not None else t1, t1) - max(s, a)) for s, e in mine)   # counts from its start
        out[c] = (int(round(miss / 60)), a if a > t0 + 60 else None)
    return out


def duration_min(n):
    """Minutes as '–', '12 min', '3 h 05 min' or '2 d 22 h'."""
    if not n:
        return "–"
    if n < 60:
        return "%d min" % n
    if n < 1440:
        return "%d h %02d min" % (n // 60, n % 60)
    return "%d d %d h" % (n // 1440, n % 1440 // 60)


def silence_since(data, channel):
    """', silent since X UTC' or ', already silent when SuAI started watching it, X UTC' from the status watch, or ''."""
    p = pathlib.Path(data) / "status.sqlite"
    if not p.exists():
        return ""
    con = sqlite3.connect("file:%s?mode=ro" % p, uri=True)
    try:
        rows = con.execute("SELECT start, end, preexisting FROM events WHERE channel=? ORDER BY start DESC", (channel,)).fetchall()
    except sqlite3.OperationalError:
        return ""
    finally:
        con.close()
    if not rows or rows[0][1] is not None:
        return ""
    first, pre = rows[0][0], rows[0][2]
    for s_, e_, p_ in rows[1:]:                                 # events that follow each other: one silence
        if e_ is None or e_ < first - 1800:
            break
        first, pre = s_, p_
    return (", already silent when SuAI started watching it, %s UTC" if pre else ", silent since %s UTC") % stamp(first)


def power(args):
    from suai import mains as mains_task
    now, days = args.now, args.days
    t0 = now - days * 86400
    units = load_ups()
    suffixes = ["UBCL", "RBT", "COM_ST"] + [f[0] for f in UPS_FLAGS]
    d = Data(Store(args.data), ["INF_%s_%s" % (u["name"], s) for u in units for s in suffixes], now, days)
    items, rows, curves = [], {}, []
    brief = {}                                       # units on battery for a minute or two at the same moment
    for u in units:
        ch = lambda s: "INF_%s_%s" % (u["name"], s)
        where = "%s, %s" % (PLACE_NAME.get(u["place"], "Squeezing line %s m" % u["place"][1:] if u["place"] in SQZ_LINE else
                            "%s arm %s m" % ("North" if u["place"][0] == "N" else "West", u["place"][1:])), ups_short(u))
        charge, rbt, com = d.last(ch("UBCL")), d.last(ch("RBT")), d.last(ch("COM_ST"))
        why = []
        for suffix, bad, sev, words in UPS_FLAGS:
            v = d.last(ch(suffix))
            if v is not None and charge is not None and round(v) == bad:
                why.append((sev, words))
                items.append((sev, now, "%s: %s now (%s = %d)." % (where, words, ch(suffix), bad), MAINS if suffix in ("BATTERY_WORK_ST", "INPUT_MAIN_ST", "BATTERY_LOW_ST") else FAULT))
        # the week: minutes on battery, without mains, lowest charge, change of the remaining time
        onb = int((d.col(ch("BATTERY_WORK_ST"), "max") == 1).sum())
        nom = int((d.col(ch("INPUT_MAIN_ST"), "min") == 0).sum())
        clow = d.col(ch("UBCL"), "min")
        cmin = float(np.nanmin(clow)) if np.isfinite(clow).any() else None
        cmin_at = ups.charge_low_at(np.asarray(d.t, float), clow) if cmin is not None else None
        y = d.col(ch("RBT"))
        ok = np.isfinite(y) & (y > 0)
        rbt0, rbt1 = ups.levels(np.asarray(d.t, float), y)        # whole days: the remaining time follows the load
        rbt0, rbt1 = (rbt0, rbt1) if np.isfinite(rbt0) and np.isfinite(rbt1) else (None, None)
        if onb or nom:
            k = np.where((d.col(ch("BATTERY_WORK_ST"), "max") == 1) | (d.col(ch("INPUT_MAIN_ST"), "min") == 0))[0]
            short = max(onb, nom) <= 2 and not (cmin is not None and cmin < ups.CHARGE_DROP)
            if short:                                             # a dip of a minute: told once for all its units
                brief.setdefault(int(d.t[k[-1]]) // 120, []).append((d.t[k[-1]], where, onb, nom))
        if (onb or nom) and not short:
            items.append((1, d.t[k[-1]], "%s: %d min on battery, %d min without input mains in the period, last on %s UTC%s." % (
                where, onb, nom, stamp(d.t[k[-1]]), "; charge went down to %.0f %% on %s UTC" % (cmin, stamp(cmin_at)) if cmin is not None and cmin < ups.CHARGE_DROP else ""), MAINS))
            spells = []                                           # one curve for each discharge: spells less than 6 h apart
            for x0, x1, _ in stretches(d.t[k], ""):
                if spells and x0 - spells[-1][-1][1] <= 6 * 3600:
                    spells[-1].append((x0, x1))
                else:
                    spells.append([(x0, x1)])
            for sp in spells:
                x0, x1 = sp[0][0], sp[-1][1]
                sel = (d.t >= x0 - 60) & (d.t <= x1 + 3600) & np.isfinite(clow)
                if sel.any() and clow[sel].min() < ups.CHARGE_DROP:   # a charge that stayed full has no curve to show
                    curves.append(dict(
                        sev=1, t=x1, rank=100.0 - clow[sel].min(), key="%s %d" % (ch("UBCL"), x0), channel=ch("UBCL"), title="%s: battery charge, %s" % (where, day(x0)), t0=x0 - 2 * 3600, t1=x1 + 6 * 3600, unit="%",
                        yrange=(0, 104), extreme="min", spans=[(q0, q1, "" if i else "on battery") for i, (q0, q1) in enumerate(sp)],
                        series=(d.t, d.col(ch("UBCL")), clow, d.col(ch("UBCL"), "max")),
                        lines=[(ups.LOW_CHARGE, "battery low mail at", "usual")] + ([(20.0, "server switch-off at", "limit")] if u["interlock"] else []),
                        caption="%d min on battery or without input mains; charge down to %.0f %%." % (round(sum(q1 - q0 for q0, q1 in sp) / 60.0), clow[sel].min())))
        elif cmin is not None and cmin < ups.CHARGE_DROP:         # a few points are the reading, not a discharge
            items.append((2, cmin_at, "%s: charge went down to %.0f %% on %s UTC, without the UPS saying it was on battery." % (
                where, cmin, stamp(cmin_at)), MAINS))
            curves.append(dict(sev=2, t=cmin_at, key=ch("UBCL"), channel=ch("UBCL"), title="%s: battery charge" % where, t0=cmin_at - 6 * 3600, t1=cmin_at + 6 * 3600, unit="%",
                               extreme="min", spans=[(cmin_at, cmin_at, "lowest")], series=(d.t, d.col(ch("UBCL")), clow, d.col(ch("UBCL"), "max")),
                               caption="Charge down to %.0f %% without the UPS saying it was on battery." % cmin))
        if rbt0 and rbt1 and abs(rbt1 - rbt0) / rbt0 >= 0.15:
            when = ups.change_at(np.asarray(d.t, float), y, rbt0, rbt1)
            items.append((2 if rbt1 < rbt0 else 3, when or now, "%s: remaining battery time (daily median) went from %.0f to %.0f min (%+.0f %%)%s%s." % (
                where, rbt0, rbt1, 100 * (rbt1 - rbt0) / rbt0, " on %s UTC" % stamp(when) if when else " in the period",
                "" if rbt1 < rbt0 else ": a longer time, as with a lower load behind the UPS; no fault"), AUTONOMY))
            curves.append(dict(sev=2 if rbt1 < rbt0 else 3, t=when or now, key=ch("RBT"), channel=ch("RBT"), title="%s: remaining battery time" % where, t0=t0, t1=now, unit="min",
                               positive=True, spans=[(when, when, "change")] if when else [], series=(d.t, y, d.col(ch("RBT"), "min"), d.col(ch("RBT"), "max")),
                               lines=[(rbt0, "first days, median", "usual"), (rbt1, "last days, median", "usual")],
                               caption="Daily median from %.0f to %.0f min (%+.0f %%); the remaining time follows the load behind the UPS." % (rbt0, rbt1, 100 * (rbt1 - rbt0) / rbt0)))
        if charge is None or (com is not None and round(com) != 0):
            since = ""
            c = d.col(ch("COM_ST"))
            good = np.where(np.isfinite(c) & (c == 0))[0]
            if len(good):
                since = ", last answer on %s UTC" % stamp(d.t[good[-1]])
            else:                                               # the silence as the status watch knows it
                since = silence_since(args.data, ch("COM_ST")) or (
                    ", already silent when SuAI started watching it, %s UTC" % stamp(d.t[np.isfinite(c)][0]) if np.isfinite(c).any() else "")
            items.append((2, now, "%s: the UPS does not answer the server (%s = %s)%s." % (where, ch("COM_ST"), "%d" % com if com is not None else "no data", since), COMM_UPS))
            state, charge, rbt = "none", None, None
        else:
            state = "bad" if any(sev == 1 for sev, _ in why) else "warn" if why else "ok"
        tip = "%s (%s%s): %s" % (where, u["name"], ", " + u["label"] if u["label"] else "",
                                 "no answer" if charge is None else "charge %.0f %%, remaining %.0f min%s" % (charge, rbt or 0, "".join("; " + w for _, w in why)))
        rows[u["name"]] = {"state": state, "charge": charge, "rbt": rbt, "tip": tip, "where": where, "onb": onb, "nom": nom, "cmin": cmin, "rbt0": rbt0, "rbt1": rbt1}

    for group in brief.values():
        if len(group) == 1:
            t, where, onb, nom = group[0]
            items.append((1, t, "%s: %d min on battery, %d min without input mains in the period, last on %s UTC." % (where, onb, nom, stamp(t)), MAINS))
        else:                                                    # the same minute on several units: one dip of the mains, one line
            t = max(g[0] for g in group)
            items.append((1, t, "%d UPS on battery for a minute or two together on %s UTC, a short dip of the mains: %s." % (
                len(group), stamp(t), "; ".join(g[1] for g in group)), MAINS))

    at = {}
    for u in units:
        at.setdefault(u["place"], []).append(u)
    meters = meter_rows(Store(args.data), now, days)
    for m in mains_task.METERS:                                  # the board meters beside the UPS of their place
        at.setdefault(m[0], []).append({"meter": m})
    item = lambda x, y, u: meter_chip(x, y, u["meter"], meters[u["meter"][1]]) if "meter" in u else chip(x, y, u, rows[u["name"]])
    W, H, AX, AY = 1160, 870, 930, 592
    g = '<line x1="%d" y1="50" x2="%d" y2="545" stroke="var(--pipe)" stroke-width="7" stroke-linecap="round"/>' % (AX, AX)
    g += '<line x1="45" y1="%d" x2="880" y2="%d" stroke="var(--pipe)" stroke-width="7" stroke-linecap="round"/>' % (AY, AY)
    g += txt(AX + 16, 26, "North arm", 12.5, "start", True, "var(--muted)") + txt(160, AY - 28, "West arm", 12.5, "start", True, "var(--muted)")
    g += '<line x1="%d" y1="306" x2="%d" y2="524" stroke="var(--pipe)" stroke-width="4" stroke-linecap="round"/>' % (AX + 62, AX + 62)
    g += txt(AX + 76, 296, "Squeezing line, 300 m", 11.5, "start", True, "var(--muted)")
    north = ["NE", "N2400", "N1800", "N1500", "N1200", "N900", "N600", "N330", "N230", "N180", "N130", "N65", "N50"]
    for i, pl in enumerate(north):
        y = 50 + 38 * i
        sx = AX + 62 if pl in SQZ_LINE else AX                  # the squeezing line runs beside the tube
        g += '<circle cx="%d" cy="%d" r="%d" fill="var(--panel)" stroke="var(--ink)" stroke-width="1.6"/>' % (sx, y, 5 if pl in SQZ_LINE else 6)
        g += txt(sx - 10 if pl in SQZ_LINE else AX + 16, y + 4, "North End, 3000 m" if pl == "NE" else pl[1:] + " m", 10.5 if pl in SQZ_LINE else 11.5,
                 "end" if pl in SQZ_LINE else "start", pl == "NE")
        us = at.get(pl, [])
        for j, u in enumerate(us):
            g += item(sx + 14 + 118 * j, y, u) if pl in SQZ_LINE else item(sx - 22 - 118 * (len(us) - j), y, u)
    west = ["WE", "W2400", "W2100", "W1800", "W1500", "W1200", "W600"]
    for i, pl in enumerate(west):
        x = 45 + 118 * i
        g += '<circle cx="%d" cy="%d" r="6" fill="var(--panel)" stroke="var(--ink)" stroke-width="1.6"/>' % (x, AY)
        g += txt(x - 8, AY - 28, "West End", 11.5, "start", True) if pl == "WE" else ""
        g += txt(x - 8 if pl == "WE" else x, AY - 14, "3000 m" if pl == "WE" else pl[1:] + " m", 11.5, "start" if pl == "WE" else "middle")
        for j, u in enumerate(at.get(pl, [])):
            g += item(x - 12, AY + 26 + 32 * j, u)

    def box(x, y, w, h, pl, cols=1):
        o = '<rect x="%d" y="%d" width="%d" height="%d" rx="4" fill="var(--vol)" stroke="var(--line)" stroke-width="1.4"/>' % (x, y, w, h)
        o += txt(x + 10, y + 18, PLACE_NAME[pl], 12, "start", True)
        us = at.get(pl, [])
        if not any("meter" not in u for u in us):
            o += txt(x + 10, y + 42, "no UPS on the server", 10.5, "start", False, "var(--muted)")
            us = [None] + us                                    # the meters below the note
        for j, u in enumerate(us):
            if u:
                o += item(x + 10 + 118 * (j % cols), y + 40 + 32 * (j // cols), u)
        return o
    g += box(880, 545, 256, 128, "CB", 2)
    g += box(690, 690, 132, 160, "MC") + box(836, 690, 132, 160, "TB") + box(982, 690, 132, 160, "COB")
    g += box(33, 716, 140, 64, "MAIN") + box(187, 716, 140, 64, "RCP")
    g = g.replace("Main Building (offices)</text>", "Main Building</text>").replace("Mode Cleaner building</text>", "Mode Cleaner</text>")
    figure = '<figure><h2>UPS on the site</h2>%s<figcaption>Schematic, not to scale: the two arms with their stations, the squeezing line beside the start of the North arm, the Central Building at the corner, the other buildings as squares beside it. ' \
             'Each battery is one UPS: filled to its charge, with the remaining battery time it announces. Each dial is the power meter of a main board ' \
             '(or the chillers, the photovoltaic plant), read by the Femto processes named in its tooltip, with the power it takes now. State on %s UTC.</figcaption></figure>' % (
                 svg(W, H, "UPS on the Virgo site", g), stamp(now))

    def icon(state, charge):
        return '<svg width="64" height="24" viewBox="0 0 64 24">%s</svg>' % chip(2, 12, {"name": "X_UPS", "serves": ""}, {"state": state, "charge": charge, "rbt": 0, "tip": ""}).split("<text")[0] + "</g>"
    legend = "".join("<li>%s<span>%s</span></li>" % (icon(st, ch), words) for st, ch, words in (
        ("ok", 100, "on mains, no alarm; filling = battery charge"), ("bad", 60, "on battery, mains absent, battery low, failure or no output"),
        ("warn", 100, "alarm (overload, temperature), bypass, or not in normal function"), ("none", None, "the UPS does not answer the server")))
    legend = legend.replace('<svg width="64"', '<svg width="34"').replace('viewBox="0 0 64 24"', 'viewBox="0 0 34 24"')
    body = major_card(args.data, t0, now) + figure + '<section class="card"><h2>Legend</h2><ul class="legend">%s</ul></section>' % legend
    # mains of the buildings (IPS) and what the UPS delivers there, from the voltage probes
    from suai import mains as mains_task
    net = mains_task.measure(Store(args.data), now, days)
    rms = lambda v: "–" if v is None or not np.isfinite(v) else "%.0f" % (v / 2 ** 0.5)
    for r in net:
        for k, x in (("IPS", r["IPS"]), ("UPS", r["UPS"])):
            what = "%s, %s" % (r["place"], "mains (IPS)" if k == "IPS" else "UPS output")
            if x is None:
                items.append((2, now, "%s: no data from the voltage probe (ENV_%s_%s_VOLT_R_max)." % (what, r["building"], k), MAINS))
                continue
            for c in x["cuts"]:
                items.append((1, c["start"], "%s: voltage absent for %s, phase%s %s, on %s UTC (ENV_%s_%s_VOLT_%s_max)." % (
                    what, mains_task._dur(c["seconds"]), "" if len(c["phases"]) == 1 else "s", ", ".join(c["phases"]), stamp(c["start"]),
                    r["building"], k, c["phases"][0]), MAINS))
                pad = max(1800.0, 2 * c["seconds"])
                curves.append(dict(sev=1, t=c["start"], channel="ENV_%s_%s_VOLT_%s_max" % (r["building"], k, c["phases"][0]), title="%s: voltage" % what, t0=c["start"] - pad,
                                   t1=c["start"] + c["seconds"] + pad, unit="V peak", extreme="min", spans=[(c["start"], c["start"] + max(60, c["seconds"]), "absent")],
                                   caption="Voltage absent for %s (peak value of the probe; 325 V peak is 230 V)." % mains_task._dur(c["seconds"])))
            if np.isfinite(x["start"]) and np.isfinite(x["end"]) and x["start"] and abs(x["end"] / x["start"] - 1) >= mains_task.DRIFT:
                items.append((2, now, "%s: level went from %s to %s V in the period (%+.1f %%)." % (
                    what, rms(x["start"]), rms(x["end"]), 100 * (x["end"] / x["start"] - 1)), MAINS))
                curves.append(dict(sev=2, t=now, channel="ENV_%s_%s_VOLT_R_max" % (r["building"], k), title="%s: voltage level" % what, t0=t0, t1=now, unit="V peak", positive=True,
                                   lines=[(x["start"], "start of the period", "usual"), (x["end"], "end of the period", "usual")],
                                   caption="Level from %s to %s V (%+.1f %%) in the period (peak value of the probe)." % (rms(x["start"]), rms(x["end"]), 100 * (x["end"] / x["start"] - 1))))
    boards = mains_task.measure_boards(Store(args.data), now, days)
    for r in boards:
        x = r["data"]
        if x is None:
            items.append((2, now, "%s: no data for the ENEL voltage (%s)." % (r["place"], r["channels"][0]), MAINS))
            continue
        for h in x["high"]:
            items.append((1, h["start"], "%s: ENEL voltage above %.0f V for %s, up to %.0f V, from %s UTC (%s)." % (
                r["place"], mains_task.HIGH, mains_task._dur(60 * h["minutes"]), h["peak"], stamp(h["start"]), r["channels"][0]), MAINS))
            curves.append(dict(sev=1, t=h["start"], channel=r["channels"][0], title="%s: ENEL voltage" % r["place"], t0=h["start"] - 2 * 3600, t1=h["start"] + 60 * h["minutes"] + 2 * 3600,
                               unit="V", positive=True, extreme="max", spans=[(h["start"], h["start"] + 60 * h["minutes"], "above the limit")], lines=[(mains_task.HIGH, "limit", "limit")],
                               caption="Above %.0f V for %s, up to %.0f V." % (mains_task.HIGH, mains_task._dur(60 * h["minutes"]), h["peak"])))
        if x["absent"]:
            items.append((1, now, "%s: ENEL voltage reads 0 V for %d min in the period (%s): the meter or its acquisition, unless the building mains shows a cut too." % (r["place"], x["absent"], r["channels"][0]), MAINS))
        if np.isfinite(x["start"]) and np.isfinite(x["end"]) and x["start"] and abs(x["end"] / x["start"] - 1) >= mains_task.DRIFT:
            items.append((2, now, "%s: ENEL voltage went from %.0f to %.0f V in the period (%+.1f %%)." % (
                r["place"], x["start"], x["end"], 100 * (x["end"] / x["start"] - 1)), MAINS))
            curves.append(dict(sev=2, t=now, channel=r["channels"][0], title="%s: ENEL voltage level" % r["place"], t0=t0, t1=now, unit="V", positive=True,
                               lines=[(x["start"], "start of the period", "usual"), (x["end"], "end of the period", "usual"), (mains_task.HIGH, "limit", "limit")],
                               caption="From %.0f to %.0f V (%+.1f %%) in the period." % (x["start"], x["end"], 100 * (x["end"] / x["start"] - 1))))
    body += anomalies_card(items, "%s to %s" % (day(t0), day(now)), (MAINS, FAULT, COMM_UPS, AUTONOMY), now)
    body += curves_card(curves, lambda chans, a, b: Data(Store(args.data), chans, b, (b - a) / 86400.0), now)
    trs = ""
    for r in net:
        for k, x in (("Mains (IPS)", r["IPS"]), ("UPS output", r["UPS"])):
            v = lambda y: "–" if y is None else "%s V" % rms(y)
            trs += "<tr><td>%s</td><td>%s</td><td><code>ENV_%s_%s_VOLT_R/S/T_max</code></td><td class=n>%s</td><td class=n>%s</td><td class=n>%s</td><td class=n>%s</td><td class=n>%s</td></tr>" % (
                esc(r["place"]), k, r["building"], "IPS" if k.startswith("Mains") else "UPS",
                v(x["level"] if x else None), v(x["low"] if x else None), v(x["high"] if x else None),
                "–" if not x else len(x["cuts"]), "–" if not x else x["out"])
    kw = lambda y: "–" if y is None else "%.1f kW" % (y / 1000)
    femto = mains_task.power_stats(Store(args.data), mains_task.femto_channels(), now, days)
    for b, place, q, _lines in mains_task.FEMTO:                 # the power of each main board (Femto meters)
        if not q:
            continue
        c = "INF_ELE_%s_%s_Ptot_rms" % (b, q)
        x = femto[c]
        trs += "<tr><td>%s</td><td>Board power</td><td><code>%s</code></td><td class=n>%s</td><td class=n>%s</td><td class=n>%s</td><td class=n>%s</td><td class=n>%s</td></tr>" % (
            esc(place), c, kw(x and x["level"]), kw(x and x["lowest"]), kw(x and x["highest"]),
            "–" if not x else len(x["spans"]), "–" if not x else x["dead"])
    f = lambda v: "–" if v is None or not np.isfinite(v) else "%.0f" % v
    trb = "".join("<tr><td>%s</td><td><code>%s</code></td><td class=n>%s</td><td class=n>%s</td><td class=n>%s</td><td class=n>%s</td></tr>" % (
        esc(r["place"]), r["channels"][0].replace("V1N", "V1N/V2N/V3N"), f(r["data"]["level"] if r["data"] else None),
        f(r["data"]["highest"] if r["data"] else None), "–" if not r["data"] else r["data"]["above"], "–" if not r["data"] else len(r["data"]["high"]))
        for r in boards)
    body += ('<section class="card"><h2>ENEL voltage at the main boards</h2><div class="scroll"><table class="list"><thead><tr><th>Board</th><th>Channels</th>'
             '<th class=n>Level, V</th><th class=n>Highest, V</th><th class=n>Minutes above %.0f V</th><th class=n>Warnings</th></tr></thead><tbody>%s</tbody></table></div>'
             '<p class="small" style="margin-top:10px">Phase to neutral, rms, nominal 230 V. A warning is %d minutes or more above %.0f V: on 10 November 2026 the voltage rose '
             'for twelve hours from 231 to 248 V, generator 1 took the load at about 241 V and the change-over switch failed at 248 V.</p></section>') % (
        mains_task.HIGH, trb, mains_task.HOLD, mains_task.HIGH)
    body += ('<section class="card"><h2>Mains and UPS output, per building</h2><div class="scroll"><table class="list"><thead><tr><th>Building</th><th>Network</th><th>Channels</th>'
             '<th class=n>Level</th><th class=n>Lowest</th><th class=n>Highest</th><th class=n>Interruptions</th><th class=n>Minutes outside &plusmn;10 %%</th></tr></thead><tbody>%s</tbody></table></div>'
             '<p class="small" style="margin-top:10px">Voltage probes, independent of the UPS units: the peak of each second, given here as rms, not calibrated (to be read as relative). '
             'Board power: the total taken by the main board of the building, from its incoming meter (minute means; the 1500 m buildings '
             'and the Technical Building have no voltage probe); an interruption is then a drop below %.0f kW, and the last column counts the minutes without power. '
             'The Central Building, and the buildings around it with the offices, take their UPS power from the largest batteries of the site, in the Technical Building '
             '(<code>TB_UPS1</code>, <code>TB_UPS3</code>); the Technical Building itself has no voltage probe.</p></section>') % (trs, mains_task.DEAD / 1000)
    trs = ""
    holes = data_gaps(args.data, mains_task.femto_channels(), t0, now)
    for b, place, q, lines in mains_task.FEMTO:
        names = ((q,) if q else ()) + tuple(lines)
        for i, x in enumerate(names):
            c = "INF_ELE_%s_%s_Ptot_rms" % (b, x)
            st = femto[c]
            trs += "<tr><td>%s</td><td>%s</td><td><code>%s</code></td><td class=n>%s</td><td class=n>%s</td><td class=n>%s</td><td class=n>%s</td></tr>" % (
                "<b>%s</b>" % esc(place) if i == 0 else "", "incoming (board total)" if x == q else x, c,
                kw(st and st["level"]), kw(st and st["lowest"]), kw(st and st["highest"]),
                duration_min(holes[c][0]) + (' <span class="small">(watched since %s)</span>' % stamp(holes[c][1]) if holes[c][1] else ""))
    body += ('<section class="card"><h2>Electrical power, all meters</h2><div class="scroll"><table class="list"><thead><tr><th>Board</th><th>Line</th><th>Channel</th>'
             '<th class=n>Level</th><th class=n>Lowest</th><th class=n>Highest</th><th class=n>Without data</th></tr></thead><tbody>%s</tbody></table></div>'
             '<p class="small" style="margin-top:10px">Active power, total of the three phases, minute means over the period; level is the median. '
             'Read every second from the meters by the Femto processes (ELE_&lt;board&gt;; the incoming meters of TEB1, TEB2, NEB and WEB by ELE_QGBT, '
             'the photovoltaic plant by ELE_PHV); the line names are those of their configuration. Without data: as recorded by the status watch, since it watches the channel.</p></section>') % trs
    ph = mains_task.power_stats(Store(args.data), mains_task.phase_channels(), now, days)
    cell = lambda c, sc: "–" if not ph.get(c) else ("%.0f" if sc == 1 else "%.1f") % (ph[c]["level"] / sc)
    trs = ""
    for b, place in mains_task.PHASE_BOARDS:
        for i, (q, unit, sc, xs) in enumerate(mains_task.PHASE_ROWS):
            trs += "<tr><td>%s</td><td>%s, %s</td>%s</tr>" % ("<b>%s</b>" % esc(place) if i == 0 else "", q, unit, "".join(
                "<td class=n>%s</td>" % (cell(mains_task.phase_channel(b, x), sc) if x else "") for x in xs))
    body += ('<section class="card"><h2>Main boards, per phase</h2><div class="scroll"><table class="list"><thead><tr><th>Board</th><th>Reading</th>'
             '<th class=n>L1</th><th class=n>L2</th><th class=n>L3</th><th class=n>Neutral / total</th></tr></thead><tbody>%s</tbody></table></div>'
             '<p class="small" style="margin-top:10px">Incoming meters of the boards (ELE_QGBT), median of the minute means over the period. '
             'Channels <code>INF_ELE_&lt;board&gt;_QGBT_&lt;V1N, I1, P1, Q1, ...&gt;_rms</code>; the reactive total of TEB2 is published as '
             '<code>INF_ELE_TEB2_QGBT_Qtot_rmsW</code>.</p></section>') % trs
    oth = mains_task.power_stats(Store(args.data), [c for _p, _w, c, _u, _s in mains_task.FEMTO_OTHER], now, days)
    holes = data_gaps(args.data, [c for _p, _w, c, _u, _s in mains_task.FEMTO_OTHER], t0, now)
    val = lambda x, sc, u: "–" if x is None else ("%.0f" % x if sc == 1 and abs(x) >= 1000 else "%.1f" % (x / sc)) + (" " + u if u else "")
    trs = "".join("<tr><td>%s</td><td>%s</td><td><code>%s</code></td><td class=n>%s</td><td class=n>%s</td><td class=n>%s</td><td class=n>%s</td></tr>" % (
        esc(pl), esc(w), c, val(oth[c] and oth[c]["level"], sc, u), val(oth[c] and oth[c]["lowest"], sc, u), val(oth[c] and oth[c]["highest"], sc, u),
        duration_min(holes[c][0])) for pl, w, c, u, sc in mains_task.FEMTO_OTHER)
    body += ('<section class="card"><h2>Other readings of the board meters</h2><div class="scroll"><table class="list"><thead><tr><th>Place</th><th>Reading</th>'
             '<th>Channel</th><th class=n>Level</th><th class=n>Lowest</th><th class=n>Highest</th><th class=n>Without data</th></tr></thead><tbody>%s</tbody></table></div>'
             '</section>') % trs
    num = lambda v, f="%.0f": "–" if v is None else f % v
    trs = ""
    for u in units:
        r = rows[u["name"]]
        trs += "<tr><td>%s</td><td><code>%s</code></td><td>%s</td><td class=n>%s</td><td class=n>%s</td><td class=n>%s</td><td class=n>%s</td><td class=n>%s</td><td>%s</td></tr>" % (
            esc(r["where"]), u["name"], esc(u["label"]), num(r["charge"]), num(r["cmin"]), num(r["rbt"]), num(r["rbt0"]), r["onb"] or "–", esc(u["interlock"]) or "–")
    body += '<section class="card"><h2>All UPS</h2><div class="scroll"><table class="list"><thead><tr><th>Place</th><th>Name</th><th>Unit</th><th class=n>Charge, %</th><th class=n>Lowest, %</th>' \
            '<th class=n>Remaining, min</th><th class=n>Start of period, min</th><th class=n>On battery, min</th><th>Switched off at 20 % charge</th></tr></thead><tbody>' + trs + '</tbody></table></div>' \
            '<p class="small" style="margin-top:10px">Last column: what the UPS server itself puts in a safe state when the charge of that UPS falls to 20 % (pump, valve and gauge of the station; the RGAs stop ' \
            'operating at 15 %). The supervisor only reads. The server also holds these interlocks for the 3000 m stations of both arms, for which it follows no UPS.</p></section>'
    first = d.t[0] if len(d.t) else now
    lead = "Uninterruptible power supplies followed by the UPS server: %d units. State on %s UTC and the %d days before%s." % (
        len(units), stamp(now), days, " (the supervisor has followed them since %s only)" % stamp(first) if first > t0 + 86400 else "")
    return page("Electrical system: UPS on the site", lead, body)


# ------------------------------------------------------------------------------------------------ air conditioning (HVAC)
HVAC_PLACE = hvac_task.PLACE                      # shared with the report section (suai/hvac.py)
HVAC_SERVER = {"INJ": "BACnet", "DET": "BACnet", "FCEB": "Eurotherm 2", "FCIB": "Eurotherm 2"}
T_TOPIC, P_TOPIC, H_TOPIC, L_TOPIC, N_TOPIC = "Temperatures", "Pressures and air flow", "Humidity", "Alarms and regulation at its limit", "No data"
LIMIT, SHARE, UNIT = hvac_task.LIMIT, hvac_task.SHARE, hvac_task.UNIT


class ArchiveData(Data):
    """Data whose first days come from trend files (the days before the supervisor followed the channels)."""

    def __init__(self, store, names, now, days, archive=None):
        Data.__init__(self, store, names, now, days)
        if not archive or not list(pathlib.Path(archive).glob("trend_*.npz")):
            return
        t, found, mean, lo, hi = leakwatch.load_archive(archive)
        t = np.round(t / 60.0) * 60
        keep = (t >= now - days * 86400) & (t < now)
        t, cols = t[keep], {"mean": mean[keep], "min": lo[keep], "max": hi[keep]}
        if not len(t):
            return
        mine = np.round(self.t / 60.0) * 60
        every = np.union1d(t, mine)
        ia, ib = np.searchsorted(every, t), np.searchsorted(every, mine)
        for k in ("mean", "min", "max"):
            full = np.full((len(every), len(self.names)), np.nan)
            for j, c in enumerate(self.names):
                if c in found:
                    full[ia, j] = cols[k][:, found.index(c)]
            if len(mine):                                       # what the supervisor measured itself comes first
                own = np.asarray(self.m[k], float)
                seen = np.isfinite(own)
                part = full[ib]
                part[seen] = own[seen]
                full[ib] = part
            self.m[k] = full
        self.t = every


def load_hvac(path=ROOT / "config" / "hvac.csv"):
    rows = [l.rstrip("\n").split(";") for l in open(path) if l.strip() and not l.startswith("#")]
    return [dict(zip(rows[0], r)) for r in rows[1:]]


def loop_chip(x, y, u, r):
    """One loop at (x, y): a mark for its state, its name, then value / setpoint and the output of the regulator."""
    c = COLOR[r["state"]]
    dash = ' stroke-dasharray="2.5 2"' if r["state"] == "none" else ""
    out = '<circle cx="%d" cy="%d" r="6.5" fill="%s" stroke="%s" stroke-width="1.6"%s/>' % (x + 7, y, c if r["state"] in ("bad", "warn") else "none", c, dash)
    if r["state"] == "ok":
        out += '<circle cx="%d" cy="%d" r="2.6" fill="%s"/>' % (x + 7, y, c)
    out += txt(x + 21, y - 2, u["label"], 10.5, "start", True)
    out += txt(x + 21, y + 10, r["text"], 10, "start", False, "var(--muted)" if r["state"] in ("ok", "none") else c)
    return "<g>%s<title>%s</title></g>" % (out, esc(r["tip"]))


def plant_card(args, now, days, curves=None):
    """The air-conditioning plant read by the infrastructure monitoring (rules of config/status_rules.csv in the HVAC
    categories): one table per kind, now / lowest / highest of the period, the limit that sends a mail, and a mark."""
    from suai import statuswatch, cycles
    from suai.status import load_rules, breaks
    rules = [r for r in load_rules(str(ROOT / "config" / "status_rules.csv")) if r["category"] in statuswatch.HVAC_CATEGORIES]
    if not rules:
        return ""
    d = Data(Store(args.data), [r["channel"] for r in rules], now, days)
    out = ""
    for cat in statuswatch.HVAC_CATEGORIES:
        mine = [r for r in rules if r["category"] == cat]
        if not mine:
            continue
        trs = ""
        for r in mine:
            v, y = d.last(r["channel"]), d.col(r["channel"])
            ok = np.isfinite(y) & (y != 0)
            lo = float(np.nanmin(d.col(r["channel"], "min")[ok])) if ok.any() else None
            hi = float(np.nanmax(d.col(r["channel"], "max")[ok])) if ok.any() else None
            judged, note = v, ""
            cyc = cycles.learn(d.t[-cycles.DAYS * 1440:], y[-cycles.DAYS * 1440:], d.col(r["channel"], "min")[-cycles.DAYS * 1440:],
                               d.col(r["channel"], "max")[-cycles.DAYS * 1440:]) if r["category"] in cycles.CATEGORIES and len(y) else None
            if cyc and v is not None:                       # a cycling chiller: judged over its last cycle, as by the watch
                k = int(round(cyc["period"] / 60))
                last = y[-k:][np.isfinite(y[-k:])]
                if len(last) and cyc["bottom"] - cycles.MARGIN <= v <= cyc["top"] + cycles.MARGIN:
                    judged = float(last.mean())
                note = '<br><span class="small">cycles every %.0f min, %.1f to %.1f; mean of the last cycle %.1f</span>' % (
                    cyc["period"] / 60, cyc["bottom"], cyc["top"], judged)
            b = breaks(r["rule"], None if judged is None else str(judged), r["limit"])
            state = "none" if b is None else "bad" if b else "ok"
            if b and curves is not None:
                try:
                    limit = [(float(r["limit"]), "mail limit", "limit")]
                except (TypeError, ValueError):
                    limit = []
                curves.append(dict(sev=2, t=now, key=r["channel"], channel=r["channel"], title="%s: %s" % (cat, re.sub(r" (low|high)$", "", r["label"])), t0=now - days * 86400, t1=now, unit="",
                                   series=(d.t, np.where(ok, y, np.nan), d.col(r["channel"], "min"), d.col(r["channel"], "max")), lines=limit, extreme="max" if r["rule"] in ("ge_max", "above") else "min",
                                   caption="Beyond the limit that sends a mail now (%s)." % ("mean of its last cycle %.1f" % judged if cyc else "reading %.1f" % v)))
            mark = '<svg width="16" height="16" viewBox="0 0 16 16">%s</svg>' % loop_chip(1, 8, {"label": ""}, {"state": state, "text": "", "tip": ""})
            n = lambda x: "–" if x is None else "%.1f" % x
            trs += "<tr><td>%s</td><td>%s%s</td><td><code>%s</code></td><td class=n>%s</td><td class=n>%s</td><td class=n>%s</td></tr>" % (
                mark, esc(re.sub(r" (low|high)$", r" (\1 limit)", r["label"])), note, r["channel"], n(v), n(lo), n(hi))   # "... water out low" is the name of a rule, not a state
        out += '<h3>%s</h3><div class="scroll"><table class="list"><thead><tr><th></th><th>Reading</th><th>Channel</th><th class=n>Now</th><th class=n>Lowest</th>' \
               '<th class=n>Highest</th></tr></thead><tbody>%s</tbody></table></div>' % (esc(cat), trs)
    return '<section class="card" id="plant"><h2>Plant: boilers, chilled water, compressed air, rooms</h2>%s<p class="small">Read from the infrastructure monitoring ' \
           '(INF_ and ENV_ channels). The mark is red when the reading is beyond the limit that sends a mail; the limits, how long a reading must stay ' \
           'beyond them, their earlier values and SuAI\'s suggestions are on the <a href="../../email_rules.html#hvac">Email rules</a> page. ' \
           'An exact 0 is a gap of the monitoring. The supervisor only reads.</p></section>' % out


def hvac(args):
    now, days = args.now, args.days
    t0 = now - days * 86400
    loops = load_hvac()
    names = [c for u in loops for c in (u["value"], u["setpoint"], u["output"], u["alarm"]) if c]
    d = ArchiveData(Store(args.data), names, now, days, getattr(args, "archive", None))
    items, res, curves = [], [], []
    fmt = lambda v, unit: ("%.2f" if unit == "m/s" else "%.1f" if unit in ("degC", "rH%") or abs(v) < 100 else "%.0f") % v
    for u in loops:
        unit = UNIT[u["unit"]]
        where = "%s, %s" % (HVAC_PLACE[u["place"]], u["label"].lower() if not u["label"].startswith(("TCS", "SAS")) else u["label"])
        v, sp = d.last(u["value"]), d.last(u["setpoint"]) if u["setpoint"] else None
        o, al = d.last(u["output"]) if u["output"] else None, d.last(u["alarm"]) if u["alarm"] else None
        tol = float(u["tol"]) if u["tol"] else None
        topic = {"degC": T_TOPIC, "Pa": P_TOPIC, "m/s": P_TOPIC, "rH%": H_TOPIC}.get(u["unit"], L_TOPIC)
        y, n = d.col(u["value"]), int(np.isfinite(d.col(u["value"])).sum())
        why, stats = [], {"mean": None, "lo": None, "hi": None, "out": None, "limit": None, "alarm": 0}
        if n:
            stats.update(mean=float(np.nanmean(y)), lo=float(np.nanmin(d.col(u["value"], "min"))), hi=float(np.nanmax(d.col(u["value"], "max"))))
        if v is None:
            state, text = "none", "no data"
            items.append((2, now, "%s: no data (%s)." % (where, u["value"]), N_TOPIC))
        else:
            if u["label"] == "Mode":
                text = "%d" % round(v)
                if n and stats["lo"] != stats["hi"]:
                    items.append((3, now, "%s: the selected mode changed in the period (between %d and %d; %s)." % (where, stats["lo"], stats["hi"], u["value"]), L_TOPIC))
            else:
                text = fmt(v, u["unit"]) + (" / " + fmt(sp, u["unit"]) if sp is not None else "") + " " + unit + (" · %.0f %%" % o if o is not None else "")
            if al is not None and round(al) != 0:
                ac = d.col(u["alarm"], "max")
                why.append((1, "alarm on (%s = %d)" % (u["alarm"], round(al)), run_since(d.t, np.nan_to_num(ac) > 0, np.isfinite(ac))))
            if tol is not None and sp is not None and abs(v - sp) > tol:
                ee = np.abs(y - d.col(u["setpoint"]))
                why.append((2, "%s %s for a setpoint of %s, further than %s %s" % (fmt(v, u["unit"]), unit, fmt(sp, u["unit"]), u["tol"], unit),
                            run_since(d.t, np.nan_to_num(ee) > tol, np.isfinite(ee))))
            for sev, words, since in why:
                items.append((sev, now, "%s: %s now%s." % (where, words, since), L_TOPIC if "alarm" in words else topic))
            loop_curve = lambda sev, caption: curves.append(dict(
                sev=sev, t=now, key=u["value"], channel=u["value"], title="%s: reading and setpoint" % where, t0=t0, t1=now, unit=unit,
                series=(d.t, y, d.col(u["value"], "min"), d.col(u["value"], "max")), band=(sp - tol, sp + tol, "setpoint %s ± %s %s" % (fmt(sp, u["unit"]), u["tol"], unit)), caption=caption))
            if tol is not None and sp is not None and abs(v - sp) > tol:
                loop_curve(2, "%s %s now for a setpoint of %s, further than %s %s." % (fmt(v, u["unit"]), unit, fmt(sp, u["unit"]), u["tol"], unit))
            state = "bad" if any(w[0] == 1 for w in why) else "warn" if why else "ok"
            if tol is not None and u["setpoint"] and n:
                e = np.abs(y - d.col(u["setpoint"]))
                good = np.isfinite(e)
                stats["out"] = float((e[good] > tol).mean()) if good.any() else None
                if stats["out"] is not None and stats["out"] >= SHARE and not why:
                    k = np.where(good & (e > tol))[0]
                    items.append((3, d.t[k[-1]], "%s: further than %s %s from its setpoint for %.0f %% of the period (largest distance %.1f %s), last on %s UTC." % (
                        where, u["tol"], unit, 100 * stats["out"], float(np.nanmax(e)), unit, stamp(d.t[k[-1]])), topic))
                    if sp is not None:
                        loop_curve(3, "Further than %s %s from its setpoint for %.0f %% of the period, largest distance %.1f %s." % (u["tol"], unit, 100 * stats["out"], float(np.nanmax(e)), unit))
            if u["output"] and n:
                oc = d.col(u["output"])
                good = np.isfinite(oc)
                stats["limit"] = float((oc[good] >= LIMIT).mean()) if good.any() else None
                if stats["limit"] is not None and stats["limit"] >= 0.5 and u["setpoint"]:
                    since = run_since(d.t, np.nan_to_num(oc) >= LIMIT, good)
                    if since.startswith(", last"):                # no longer at its limit: it had no margin, it has now
                        items.append((3, now, "%s: regulator output was at 100 %% for %.0f %% of the period (%s), at its limit%s; it has a margin again." % (
                            where, 100 * stats["limit"], u["output"], since), L_TOPIC))
                    else:
                        items.append((2, now, "%s: regulator output at 100 %% for %.0f %% of the period (%s): the loop has no margin left%s." % (
                            where, 100 * stats["limit"], u["output"], since), L_TOPIC))
                    state = "warn" if state == "ok" else state
                    if stats["limit"] < 0.98:
                      curves.append(dict(sev=3 if since.startswith(", last") else 2, t=now, key=u["output"], channel=u["output"], title="%s: regulator output" % where, t0=t0, t1=now,
                                         unit="%", yrange=(0, 104), series=(d.t, oc, d.col(u["output"], "min"), d.col(u["output"], "max")),
                                         caption="At 100 %% for %.0f %% of the period: at its limit, the loop has no margin left." % (100 * stats["limit"])))
            if u["alarm"] and n:
                stats["alarm"] = int((d.col(u["alarm"], "max") > 0).sum())
                if stats["alarm"] and not any("alarm" in w[1] for w in why):
                    k = np.where(d.col(u["alarm"], "max") > 0)[0]
                    items.append((2, d.t[k[-1]], "%s: alarm on for %d min in the period, last on %s UTC." % (where, stats["alarm"], stamp(d.t[k[-1]])), L_TOPIC))
        tip = "%s (%s): %s%s" % (where, u["value"], text, "".join("; " + w[1] for w in why))
        res.append({"state": state, "text": text, "tip": tip, "where": where, "v": v, "sp": sp, "o": o, **stats})

    at = {}
    for u, r in zip(loops, res):
        at.setdefault(u["place"], []).append((u, r))
    W, H, AX, AY = 1200, 1020, 760, 620

    def box(x, y, w, pl, cols=1, sub=""):
        us = at.get(pl, [])
        h = 34 + 32 * max(1, -(-len(us) // cols)) + (0 if us else 0)
        o = '<rect x="%d" y="%d" width="%d" height="%d" rx="4" fill="var(--vol)" stroke="var(--line)" stroke-width="1.4"/>' % (x, y, w, h)
        o += txt(x + 10, y + 18, HVAC_PLACE[pl], 12, "start", True) + (txt(x + w - 10, y + 18, sub, 10, "end", False, "var(--muted)") if sub else "")
        rows = -(-len(us) // cols) if us else 1
        for j, (u, r) in enumerate(us):                         # filled by columns
            o += loop_chip(x + 10 + 168 * (j // rows), y + 42 + 32 * (j % rows), u, r)
        if not us:
            o += txt(x + 10, y + 46, "controller not read by the server", 10.5, "start", False, "var(--muted)")
        return o
    g = '<line x1="%d" y1="90" x2="%d" y2="%d" stroke="var(--pipe)" stroke-width="7" stroke-linecap="round"/>' % (AX, AX, AY - 40)
    g += '<line x1="200" y1="%d" x2="520" y2="%d" stroke="var(--pipe)" stroke-width="7" stroke-linecap="round"/>' % (AY, AY)
    g += '<line x1="%d" y1="240" x2="%d" y2="%d" stroke="var(--pipe)" stroke-width="4" stroke-linecap="round"/>' % (AX + 26, AX + 26, AY - 40)
    g += txt(AX - 14, 150, "North arm", 12, "end", True, "var(--muted)") + txt(220, AY - 14, "West arm", 12, "start", True, "var(--muted)")
    g += txt(AX + 44, 572, "filter cavity (squeezing line)", 11, "start", True, "var(--muted)")
    g += box(AX - 95, 14, 190, "NEB", sub="Eurotherm") + box(14, AY - 55, 190, "WEB", sub="Eurotherm")
    g += box(AX + 44, 220, 350, "FCEB", 2, sub="Eurotherm 2") + box(AX + 44, 395, 350, "FCIB", 2, sub="Eurotherm 2")
    g += box(AX - 240, AY - 40, 340, "CEB", 2, sub="Eurotherm") + box(734, 780, 350, "MCB", 2, sub="Eurotherm")
    g += box(14, 780, 350, "INJ", 2, sub="BACnet") + box(374, 780, 350, "DET", 2, sub="BACnet")
    g += box(734, 892, 190, "OPT", sub="Eurotherm") + box(934, 892, 250, "COB", sub="Eurotherm")
    g += '<line x1="380" y1="%d" x2="380" y2="%d" stroke="var(--line)" stroke-width="1.4"/>' % (AY - 66, AY) + box(170, AY - 330, 350, "WAB", 2, sub="BACnet 2")
    g = g.replace(">1500 W building (clean rooms)<", ">1500 W clean rooms<").replace(">Squeezing end bench (FCEB)<", ">SQZ end bench<").replace(">Squeezing input bench (FCIB)<", ">SQZ input bench<").replace(">Mode Cleaner building<", ">Mode Cleaner<")
    figure = '<figure><h2>Air conditioning on the site</h2>%s<figcaption>Schematic, not to scale. One mark per regulation loop: measured value / setpoint, then the output of its regulator in per cent. ' \
             'A line without setpoint is a value that is only read. The injection and detection laboratories are in the Central Building. State on %s UTC.</figcaption></figure>' % (
                 svg(W, H, "Air conditioning loops on the Virgo site", g), stamp(now))

    def icon(state):
        return '<svg width="20" height="20" viewBox="0 0 20 20">%s</svg>' % loop_chip(3, 10, {"label": ""}, {"state": state, "text": "", "tip": ""})
    legend = "".join("<li>%s<span>%s</span></li>" % (icon(st), words) for st, words in (
        ("ok", "at its setpoint, no alarm"), ("warn", "away from its setpoint, or regulator output at 100 % most of the time"),
        ("bad", "alarm of the controller"), ("none", "no data")))
    body = major_card(args.data, t0, now) + figure + '<section class="card"><h2>Legend</h2><ul class="legend">%s</ul>' \
        '<p class="small" style="margin-top:10px">Distances reported: 0.5 °C on temperatures (0.2 °C on the TCS chillers, 1 °C on saturation temperatures), 5 Pa on room pressures, ' \
        '25 Pa on the supply pressure, 10 %%RH, 0.3 m/s. These are choices of the supervisor, to be adjusted in <code>config/hvac.csv</code>.</p></section>' % legend
    body += plant_card(args, now, days, curves)
    body += anomalies_card(items, "%s to %s" % (day(t0), day(now)), (T_TOPIC, P_TOPIC, H_TOPIC, L_TOPIC, N_TOPIC), now)
    body += curves_card(curves, None, now)
    num = lambda v, u="degC": "–" if v is None else fmt(v, u)
    trs = ""
    for u, r in zip(loops, res):
        trs += "<tr><td>%s</td><td>%s</td><td><code>%s</code></td><td class=n>%s</td><td class=n>%s</td><td class=n>%s</td><td class=n>%s</td><td class=n>%s</td><td class=n>%s</td><td class=n>%s</td><td>%s</td></tr>" % (
            esc(HVAC_PLACE[u["place"]]), esc(u["label"]), u["value"], num(r["v"], u["unit"]), num(r["sp"], u["unit"]), num(r["o"], "degC"),
            num(r["mean"], u["unit"]), num(r["lo"], u["unit"]), num(r["hi"], u["unit"]),
            "–" if r["out"] is None else "%.0f" % (100 * r["out"]), UNIT[u["unit"]])
    body += '<section class="card"><h2>All loops</h2><div class="scroll"><table class="list"><thead><tr><th>Place</th><th>Loop</th><th>Channel</th><th class=n>Now</th><th class=n>Setpoint</th>' \
            '<th class=n>Output, %</th><th class=n>Mean</th><th class=n>Lowest</th><th class=n>Highest</th><th class=n>Outside, % of time</th><th>Unit</th></tr></thead><tbody>' + trs + '</tbody></table></div></section>'
    first = d.t[0] if len(d.t) else now
    lead = "Regulation loops of the Virgo air conditioning read by the two Eurotherm servers and by the BACnet servers of the injection and detection laboratories and of the " \
           "1500 W building (clean rooms for payload work, mirror swaps and the fiber lab): %d loops, then the plant: boilers, chilled water, compressed air and rooms, " \
           "with the limits that send a mail. State on %s UTC and the %d days before%s." % (
               len(loops), stamp(now), days, " (data since %s)" % stamp(first) if first > t0 + 86400 else "")
    return page("Air conditioning: regulation loops on the site", lead, body)


def main():
    p = argparse.ArgumentParser()
    p.add_argument("what", choices=("vacuum", "safety", "power", "hvac"))
    p.add_argument("--data", default="/var/lib/suai")
    p.add_argument("--days", type=float, default=7)
    p.add_argument("--now", type=float, default=None)
    p.add_argument("--archive", default=None, help="trend files for the days before the supervisor followed the channels (hvac)")
    p.add_argument("--out", required=True)
    a = p.parse_args()
    a.now = a.now or time.time()
    pathlib.Path(a.out).write_text({"vacuum": vacuum, "safety": safety, "power": power, "hvac": hvac}[a.what](a))
    print("written", a.out)


if __name__ == "__main__":
    main()
