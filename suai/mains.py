"""Mains of the site (IPS) and output of the UPS groups, per building: voltage level, interruptions, drift.

IPS is the electrical network of a building, a scaled copy of the medium voltage delivered to the site; UPS
is the voltage the UPS group of that building gives to its loads. Channels ENV_<building>_<IPS|UPS>_VOLT_<phase>_max:
the peak of the voltage over each second, for the three phases (R, S, T), in volts, not calibrated (the level is
to be read as relative). A phase present reads about 300; an interruption reads 0.

What the section says: the level of each network, how far it moved in the period, every interruption with its
duration, and whether the UPS output held during it. The Central Building is fed through the Technical Building
(change-over switch, generators), while the end buildings see the external grid: an interruption at the Central
Building alone is therefore a fault of the site's own distribution, one seen everywhere is the external grid
(logbook entry 70153). The status watch also follows these channels every 10 s
(rules of category Mains), so an interruption is an event with a start and a duration.
"""
import pathlib

import numpy as np

from .store import Store

BUILDINGS = (("CEB", "Central Building"), ("NEB", "North End Building"), ("WEB", "West End Building"), ("MCB", "Mode Cleaner Building"))
PHASES = "RST"
ABSENT = 150.0          # V peak: below this a phase is counted absent (half of the usual level)
DRIFT = 0.04            # relative change of the level worth a line (the November 2026 failure came after +5 %)
BAND = 0.10             # minutes outside +-10 % of the level are counted


def channels():
    return ["ENV_%s_%s_VOLT_%s_max" % (b, k, p) for b, _ in BUILDINGS for k in ("IPS", "UPS") for p in PHASES]


def _spans(t, bad, gap=90):
    """Consecutive bad minutes as (start, end) spans."""
    out = []
    for x in t[bad]:
        if out and x - out[-1][1] <= gap:
            out[-1][1] = x + 60
        else:
            out.append([x, x + 60])
    return out


def measure(store, now, days):
    names = channels()
    t0 = now - days * 86400
    m = store.read_minutes(names, t0, now)
    t = np.asarray(m["t"], float)
    out = []
    for bi, (b, place) in enumerate(BUILDINGS):
        row = {"building": b, "place": place}
        for ki, k in enumerate(("IPS", "UPS")):
            cols = [6 * bi + 3 * ki + p for p in range(3)]
            if not len(t):
                row[k] = None
                continue
            lo, mean, hi = (m[key][:, cols] for key in ("min", "mean", "max"))
            ok = np.isfinite(mean).all(axis=1)
            if not ok.any():
                row[k] = None
                continue
            present = ok & (lo.min(axis=1) >= ABSENT)
            level = float(np.median(mean[present])) if present.any() else float("nan")
            day = lambda a, b_: float(np.median(mean[present & (t >= a) & (t < b_)])) if (present & (t >= a) & (t < b_)).any() else float("nan")
            first = t[ok][0]
            cuts = []
            for a, e in _spans(t, ok & (lo.min(axis=1) < ABSENT)):
                tr, _g, v = store.read_raw([names[c] for c in cols], a - 5, e + 5)      # the seconds, for the true duration
                sec = tr[(v < ABSENT).any(axis=1)] if len(tr) else np.array([])
                cuts.append({"start": float(sec[0]) if len(sec) else a, "seconds": int(len(sec)) if len(sec) else int(e - a),
                             "phases": "".join(p for j, p in enumerate(PHASES) if len(tr) and (v[:, j] < ABSENT).any()) or "RST"})
            row[k] = {"level": level, "first": first, "minutes": int(ok.sum()),
                      "start": day(first, first + 86400), "end": day(now - 86400, now + 60),
                      "low": float(np.nanmin(np.where(present[:, None], lo, np.nan))) if present.any() else float("nan"),
                      "high": float(np.nanmax(hi[ok])), "cuts": cuts,
                      "out": int((present & ((np.abs(mean - level) > BAND * level).any(axis=1))).sum())}
        out.append(row)
    return out


def _rms(v):
    return "%.0f V" % (v / 2 ** 0.5) if np.isfinite(v) else "?"


def _when(t):
    import time
    return time.strftime("%a %d %b %H:%M:%S", time.gmtime(t))


def _dur(s):
    return "%d s" % s if s < 120 else "%.0f min" % (s / 60) if s < 7200 else "%.1f h" % (s / 3600)


def section(rows, now, days, full=False):
    seen = [r for r in rows if r["IPS"] or r["UPS"]]
    if not seen:
        return ""
    since = min(x["first"] for r in seen for x in (r["IPS"], r["UPS"]) if x)
    out = ["Mains (IPS) and UPS output, per building. Voltages as rms, from the peak of each second; not calibrated, to be read as relative."]
    if since > now - days * 86400 + 3600:
        out.append("Followed since %s UTC only." % _when(since))
    for r in seen:
        ips, ups = r["IPS"], r["UPS"]
        lines = []
        for k, x in (("IPS", ips), ("UPS output", ups)):
            if not x:
                lines.append("  %-11s no data" % k)
                continue
            change = (x["end"] - x["start"]) / x["start"] if x["start"] and np.isfinite(x["start"]) and np.isfinite(x["end"]) else 0.0
            notes = []
            if abs(change) >= DRIFT:
                notes.append("LEVEL CHANGED %+.1f %% over the period" % (100 * change))
            if x["out"]:
                notes.append("%d min outside +-%d %% of its level" % (x["out"], 100 * BAND))
            lines.append("  %-11s level %s (lowest %s, highest %s)   interruptions: %d%s" % (
                k, _rms(x["level"]), _rms(x["low"]), _rms(x["high"]), len(x["cuts"]), "   " + "; ".join(notes) if notes else ""))
            for c in x["cuts"][:None if full else 12]:
                held = ""
                if k == "IPS" and ups:
                    lost = [u for u in ups["cuts"] if u["start"] < c["start"] + c["seconds"] + 3600 and u["start"] + u["seconds"] > c["start"]]
                    held = ("; UPS OUTPUT LOST at %s for %s" % (_when(lost[0]["start"]), _dur(lost[0]["seconds"])) if lost
                            else "; UPS output held")
                where = ""
                if k == "IPS":                                  # the same moment at the other buildings tells where the fault is
                    same = [o["building"] for o in seen if o is not r and o["IPS"] and any(
                        u["start"] < c["start"] + c["seconds"] + 60 and u["start"] + u["seconds"] > c["start"] - 60 for u in o["IPS"]["cuts"])]
                    others = [o["building"] for o in seen if o is not r and o["IPS"]]
                    if others:
                        where = ("; also at %s: external grid" % ", ".join(same) if len(same) == len(others) else
                                 "; also at %s" % ", ".join(same) if same else
                                 "; NOT seen at %s: fault inside the site%s" % (
                                     ", ".join(others), ", on the supply coming from the Technical Building" if r["building"] == "CEB" else ""))
                held += where
                lines.append("      %s  %s absent for %s (phase%s %s)%s" % (
                    _when(c["start"]), k, _dur(c["seconds"]), "" if len(c["phases"]) == 1 else "s", ", ".join(c["phases"]), held))
            if len(x["cuts"]) > 12 and not full:
                lines.append("      ... and %d more." % (len(x["cuts"]) - 12))
        out.append("%s (%s)" % (r["place"], r["building"]))
        out += lines
    return "\n".join(out) + "\n"


def report_section(data, now, days, full=False):
    if not (pathlib.Path(data) / "minute.sqlite").exists():
        return ""
    return section(measure(Store(data), now, days), now, days, full)


if __name__ == "__main__":
    import sys
    import time
    print(report_section(sys.argv[1] if len(sys.argv) > 1 else "/var/lib/suai", time.time(), 7, True), end="")
