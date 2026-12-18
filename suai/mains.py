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

The ENEL voltage itself is read at the main low-voltage boards (INF_ELE_<board>_QGBT_V<1-3>N_rms, phase to
neutral, rms, calibrated): both boards of the Technical Building and the West End Building board. On 10 November
2026 it rose for twelve hours from 231 to 248 V; generator 1 took the load at about 241 V and the change-over switch
failed at 248 V (report of the replay, logbook 70146). A board above HIGH for HOLD minutes is reported; the status
watch notes every crossing (rules of category Grid).
"""
import pathlib

import numpy as np

from .store import Store

BUILDINGS = (("CEB", "Central Building"), ("NEB", "North End Building"), ("WEB", "West End Building"), ("MCB", "Mode Cleaner Building"))
PHASES = "RST"
ABSENT = 150.0          # V peak: below this a phase is counted absent (half of the usual level)
DRIFT = 0.04            # relative change of the level worth a line (the November 2026 failure came after +5 %)
BAND = 0.10             # minutes outside +-10 % of the level are counted
BOARDS = (("TEB1", "Technical Building, board 1"), ("TEB2", "Technical Building, board 2"), ("WEB", "West End Building board"))
NOMINAL = 230.0         # V rms phase to neutral
HIGH = 240.0            # V: generator 1 started at about 241 V on 10 Nov 2026
HOLD = 10               # minutes above HIGH that make a warning


def channels():
    return ["ENV_%s_%s_VOLT_%s_max" % (b, k, p) for b, _ in BUILDINGS for k in ("IPS", "UPS") for p in PHASES]


FEEDERS = ("CEB", "UPS1", "UPS2", "MCB", "COB", "SERVICES", "COLDPUMPS", "HEATER")   # outgoing lines of the TB1 board
SWITCH = "SUAI_TEB1_SWITCH"     # a reading computed by the status watch, not a channel of the servlet
SWITCH_TEXT = {0: "normal: the grid feeds the outgoing lines", 1: "on the generator: the switch has moved the load to the generator",
               2: "SWITCH DID NOT TRANSFER: grid present at the board but every outgoing line at zero, equipment on batteries only",
               3: "no grid at the board", -1: "a reading is missing"}


# Main boards that do not go through the Technical Building 1 changeover switch (they kept the grid on 11 Nov 2026):
# total power taken by each, and its outgoing lines where the archive has them.
OTHER_BOARDS = (("TEB2", "Technical Building, board 2", ()),
                ("NAB", "NAB board (North arm)", ("QT1", "OFFIC", "LABV", "CDZ")),
                ("WAB", "WAB board (West arm)", ("QT1", "QT2", "QC1", "CRYO")))
DEAD = 1000.0           # W: a board taking less than this has lost its supply


def other_board_channels():
    out = []
    for b, _, lines in OTHER_BOARDS:
        out += ["INF_ELE_%s_QGBT_Ptot_rms" % b] + ["INF_ELE_%s_%s_Ptot_rms" % (b, x) for x in lines]
    return out


def measure_other_boards(store, now, days):
    """Per board: power level (kW), lowest minute, minutes without power, and the level of each outgoing line."""
    names = other_board_channels()
    m = store.read_minutes(names, now - days * 86400, now)
    t = np.asarray(m["t"], float)
    out = []
    for b, place, lines in OTHER_BOARDS:
        k = names.index("INF_ELE_%s_QGBT_Ptot_rms" % b)
        row = {"board": b, "place": place, "channel": names[k], "data": None, "lines": []}
        if len(t) and np.isfinite(m["mean"][:, k]).any():
            p, lo = m["mean"][:, k], m["min"][:, k]
            ok = np.isfinite(p)
            # a minute counts as without power when its mean is below DEAD: the meters read 0 for 1-4 s now and then
            # while the board's lines keep their power (West arm board, 10-11 Nov 2026)
            row["data"] = {"level": float(np.median(p[ok])), "lowest": float(np.nanmin(p[ok])), "highest": float(np.nanmax(p[ok])),
                           "dead": int((ok & (p < DEAD)).sum()),
                           "spans": [(a, int(round((e - a) / 60))) for a, e in _spans(t, ok & (p < DEAD))]}
            # zeros on the first minutes after a stretch without data are the meters coming back, not a cut
            # (NAB board, 18 Dec 2026 15:29, after three days without data)
            after_gap = lambda a: (lambda i: i > 0 and not ok[i - 1])(int(np.searchsorted(t, a)))
            back = [sp for sp in row["data"]["spans"] if after_gap(sp[0])]
            if back:
                row["data"]["spans"] = [sp for sp in row["data"]["spans"] if sp not in back]
                row["data"]["dead"] -= sum(max(n, 1) for _a, n in back)
                bad = np.zeros(len(p), bool)
                for a0, n in back:
                    bad |= (t >= a0) & (t < a0 + 60 * max(n, 1))
                row["data"]["lowest"] = float(np.nanmin(p[ok & ~bad])) if (ok & ~bad).any() else row["data"]["lowest"]
            for x in lines:
                j = names.index("INF_ELE_%s_%s_Ptot_rms" % (b, x))
                q = m["mean"][:, j]
                row["lines"].append((x, float(np.nanmedian(q)) if np.isfinite(q).any() else float("nan")))
        out.append(row)
    return out


# Every power meter read by the Femto processes (/virgoData/Ele/ELE_*.cfg): per board, the incoming meter (QGBT, the
# board's total) then its outgoing lines, under the names of the configuration. The QGBT of TEB1, TEB2, NEB and WEB
# come from the ELE_QGBT process, the lines from ELE_<board>; NAB and WAB read their QGBT themselves.
FEMTO = (("TEB1", "Technical Building, board 1", "QGBT", FEEDERS),
         ("TEB2", "Technical Building, board 2", "QGBT", ()),
         ("NEB", "North End Building", "QGBT", ("PMP_QM3", "TUN_QT3", "UTA_QM2", "CHLR12")),
         ("WEB", "West End Building", "QGBT", ("TUN_QM3", "TUN_QM2", "FRIDGE", "QT3", "COMPR")),
         ("NAB", "North arm 1500 m building (NAB)", "QGBT", ("CDZ", "OFFIC", "LABV", "QT1")),
         ("WAB", "West arm 1500 m building (WAB)", "QGBT", ("CRYO", "QC1", "QT2", "QT1")),
         ("COB", "Chillers (COB)", None, ("CHILLERcom", "CHILLERoffices")),
         ("CBE", "Photovoltaic plant", None, ("PV",)))


PHASE_BOARDS = (("TEB1", "Technical Building, board 1"), ("TEB2", "Technical Building, board 2"), ("WEB", "West End Building"))
# per phase on the incoming meters read by ELE_QGBT: (quantity, unit, scale, [L1, L2, L3, neutral or total])
PHASE_ROWS = (("Voltage to neutral", "V", 1, ("V1N", "V2N", "V3N", None)),
              ("Current", "A", 1, ("I1", "I2", "I3", "IN")),
              ("Active power", "kW", 1000, ("P1", "P2", "P3", "Ptot")),
              ("Reactive power", "kvar", 1000, ("Q1", "Q2", "Q3", "Qtot")))
# other readings of the Femto processes: (place, what, channel, unit, scale)
FEMTO_OTHER = (("North End Building", "UPS room temperature", "INF_ELE_NEB_UPSroom_TE", "°C", 1),
               ("West End Building", "UPS room temperature", "INF_ELE_WEB_UPSroom_TE", "°C", 1),
               ("Photovoltaic plant", "Ptot (register 268)", "INF_ELE_CBE_PV_Ptot", "kW", 1000),
               ("Photovoltaic plant", "Ptot, sign forced negative (PtotN)", "INF_ELE_CBE_PV_PtotN_rms", "kW", 1000),
               ("Photovoltaic plant", "Reactive power", "INF_ELE_CBE_PV_Qtot_rms", "kvar", 1000),
               ("North End Building", "QGBT_GPL (meaning not known)", "INF_ELE_NEB_QGBT_GPL", "", 1))


def phase_channel(board, x):
    """The channel of a per-phase reading; the reactive total of TEB2 is published as Qtot_rmsW (a typo of its configuration)."""
    return "INF_ELE_%s_QGBT_%s_rms%s" % (board, x, "W" if (board, x) == ("TEB2", "Qtot") else "")


def phase_channels():
    return [phase_channel(b, x) for b, _ in PHASE_BOARDS for _q, _u, _s, xs in PHASE_ROWS for x in xs if x]


# The board meters on the site sketch: (place on the sketch, board, short name, processes that publish its channels)
METERS = (("NE", "NEB", "NEB board", "ELE_QGBT, ELE_NEB"), ("WE", "WEB", "WEB board", "ELE_QGBT, ELE_WEB"),
          ("N1500", "NAB", "NAB board", "ELE_NAB"), ("W1500", "WAB", "WAB board", "ELE_WAB"),
          ("TB", "TEB1", "TB board 1", "ELE_QGBT, ELE_TEB1"), ("TB", "TEB2", "TB board 2", "ELE_QGBT"),
          ("COB", "COB", "Chillers", "ELE_COB"), ("CB", "CBE", "Photovoltaic", "ELE_PHV"))


def meter_channels(board):
    """(total channel or None, [line channels]) of a board in FEMTO."""
    _b, _p, q, lines = next(f for f in FEMTO if f[0] == board)
    return ("INF_ELE_%s_%s_Ptot_rms" % (board, q) if q else None), ["INF_ELE_%s_%s_Ptot_rms" % (board, x) for x in lines]


def femto_channels():
    return ["INF_ELE_%s_%s_Ptot_rms" % (b, x) for b, _p, q, lines in FEMTO for x in ((q,) if q else ()) + tuple(lines)]


def power_stats(store, names, now, days):
    """{channel: None or {level, lowest, highest (W, minute means), missing (minutes without data), spans below DEAD,
    dead (minutes)}}. Zeros on the minutes after a stretch without data are the meter coming back, not a cut."""
    m = store.read_minutes(names, now - days * 86400, now)
    t = np.asarray(m["t"], float)
    out = {}
    for k, c in enumerate(names):
        p = m["mean"][:, k] if len(t) else np.array([])
        ok = np.isfinite(p)
        if not ok.any():
            out[c] = None
            continue
        low = ok & (p < DEAD)
        spans = [(a, int(round((e - a) / 60))) for a, e in _spans(t, low)]
        keep = np.ones(len(p), bool)
        for a, n in list(spans):                                  # a meter coming back reads 0 for a minute or two
            i = int(np.searchsorted(t, a))
            inside = (t >= a) & (t < a + 60 * max(n, 1))
            if i > 0 and not ok[i - 1] and np.median(p[ok]) >= DEAD:     # a board, not a small line (PV at night)
                spans.remove((a, n))
                keep &= ~inside
        good = ok & keep
        if not good.any():
            good = ok
        first = int(np.argmax(ok))                                  # before its first reading SuAI did not read it
        out[c] = {"level": float(np.median(p[good])), "lowest": float(np.min(p[good])), "highest": float(np.max(p[good])),
                  "missing": int((~ok[first:]).sum()), "since": float(t[first]) if first else None,
                  "spans": spans, "dead": int((low & keep).sum())}
    return out


def other_board_section(rows):
    if not rows:
        return ""
    out = ["Other main boards (not behind the changeover switch): power taken, kW."]
    for r in rows:
        x = r["data"]
        if not x:
            out.append("  %-30s no data (%s)" % (r["place"], r["channel"]))
            continue
        lines = ", ".join("%s %.1f" % (n, v / 1000) for n, v in r["lines"] if np.isfinite(v))
        out.append("  %-30s level %.1f kW, lowest %.1f kW%s%s" % (
            r["place"], x["level"] / 1000, x["lowest"] / 1000,
            "   WITHOUT POWER %d min" % x["dead"] if x["dead"] else "", "   (lines: %s)" % lines if lines else ""))
        for a, mins in x["spans"][:12]:
            out.append("      %s  board without power for %s (%s below %.0f W)" % (_when(a), _dur(60 * max(mins, 1)), r["channel"], DEAD))
    return "\n".join(out) + "\n"


def unsupplied(values):
    """Buildings whose normal supply (IPS) is absent on every phase while their battery-backed supply (UPS output)
    is present: the grid is gone and no generator has taken over. Both absent together is a measurement stop
    (seen after the restart of 28 Feb 2026), not a cut. values: channel -> reading as text."""
    def num(c):
        try:
            x = float(values.get(c))
            return x if x == x else None
        except (TypeError, ValueError):
            return None
    out = []
    for b, place in BUILDINGS:
        ips = [num("ENV_%s_IPS_VOLT_%s_max" % (b, p)) for p in PHASES]
        ups = [num("ENV_%s_UPS_VOLT_%s_max" % (b, p)) for p in PHASES]
        if all(x is not None and x < ABSENT for x in ips) and any(x is not None and x >= ABSENT for x in ups):
            out.append((b, place))
    return out


def switch_channels():
    return ["INF_ELE_TEB1_%s_Ptot_rms" % f for f in FEEDERS] + ["INF_ELE_TEB1_QGBT_Ptot_rms"] + \
        ["INF_ELE_TEB1_QGBT_V%dN_rms" % i for i in (1, 2, 3)]


def switch_state(values):
    """Where the Technical Building 1 board takes its load from, from one reading of its meters.

    The incoming meter (QGBT) is on the grid side of the changeover switch, the outgoing lines on the building side
    (as the 10-11 November 2026 night shows). 0 grid feeds the lines; 1 the lines are fed while the grid gives less
    than they take (on the grid it gives about twice, on the generator 0.2-0.6 times): the generator; 2 the grid is
    at the board (150 V or more) but the lines take below 1 kW in total: the switch connects the buildings to nothing; 3 no grid at the board; -1 a reading missing."""
    def num(c):
        try:
            x = float(str(values.get(c)).strip())
            return x if np.isfinite(x) else None
        except (TypeError, ValueError):
            return None
    lines = [num("INF_ELE_TEB1_%s_Ptot_rms" % f) for f in FEEDERS]
    grid = num("INF_ELE_TEB1_QGBT_Ptot_rms")
    volts = [num("INF_ELE_TEB1_QGBT_V%dN_rms" % i) for i in (1, 2, 3)]
    if None in lines or grid is None or None in volts:
        return -1
    out = sum(lines)
    if max(volts) < ABSENT:
        return 3
    if out < 1000.0:
        return 2
    if grid < out:                      # on the grid it gives about twice what the lines take, on the generator 0.2-0.6
        return 1
    return 0


def board_channels():
    return ["INF_ELE_%s_QGBT_V%dN_rms" % (b, i) for b, _ in BOARDS for i in (1, 2, 3)]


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


def measure_boards(store, now, days):
    """Per board: level, first and last day, highest minute, the spans above HIGH (any phase) and the minutes absent."""
    names = board_channels()
    m = store.read_minutes(names, now - days * 86400, now)
    t = np.asarray(m["t"], float)
    out = []
    for bi, (b, place) in enumerate(BOARDS):
        row = {"board": b, "place": place, "channels": names[3 * bi:3 * bi + 3]}
        cols = [3 * bi + p for p in range(3)]
        if not len(t):
            out.append(dict(row, data=None))
            continue
        mean, hi = m["mean"][:, cols], m["max"][:, cols]
        ok = np.isfinite(mean).all(axis=1)
        if not ok.any():
            out.append(dict(row, data=None))
            continue
        present = ok & (mean.min(axis=1) >= ABSENT)
        v = mean.max(axis=1)                                  # the highest phase, minute by minute
        day = lambda a, e: float(np.median(v[present & (t >= a) & (t < e)])) if (present & (t >= a) & (t < e)).any() else float("nan")
        first = t[ok][0]
        high = []
        for a, e in _spans(t, present & (v >= HIGH), gap=1800):       # dips under the limit shorter than 30 min do not split it
            if e - a >= HOLD * 60:
                sel = (t >= a) & (t < e)
                high.append({"start": a, "minutes": int(round((e - a) / 60)), "peak": float(np.nanmax(hi[sel]))})
        row["data"] = {"level": float(np.median(v[present])) if present.any() else float("nan"), "first": first,
                       "start": day(first, first + 86400), "end": day(now - 86400, now + 60),
                       "highest": float(np.nanmax(hi[ok])), "above": int((present & (v >= HIGH)).sum()),
                       "high": high, "absent": int((ok & ~present).sum())}
        out.append(row)
    return out


def board_section(rows, now):
    seen = [r for r in rows if r["data"]]
    if not seen:
        return ""
    out = ["ENEL voltage at the main boards (phase to neutral, rms; nominal %.0f V, warning above %.0f V for %d min)." % (NOMINAL, HIGH, HOLD)]
    for r in rows:
        x = r["data"]
        if not x:
            out.append("  %-30s no data (%s)" % (r["place"], r["channels"][0]))
            continue
        notes = []
        change = (x["end"] - x["start"]) / x["start"] if x["start"] and np.isfinite(x["start"]) and np.isfinite(x["end"]) else 0.0
        if abs(change) >= DRIFT:
            notes.append("LEVEL CHANGED %+.1f %% over the period (%.0f -> %.0f V)" % (100 * change, x["start"], x["end"]))
        if x["above"]:
            notes.append("%d min above %.0f V" % (x["above"], HIGH))
        if x["absent"]:
            notes.append("reads 0 V for %d min (the meter or its acquisition, unless the building mains below shows a cut too)" % x["absent"])
        out.append("  %-30s level %.0f V, highest %.0f V%s" % (r["place"], x["level"], x["highest"], "   " + "; ".join(notes) if notes else ""))
        for h in x["high"][:12]:
            out.append("      %s  HIGH VOLTAGE for %s, up to %.0f V (%s)" % (_when(h["start"]), _dur(60 * h["minutes"]), h["peak"], r["channels"][0].replace("V1N", "V1N/V2N/V3N")))
    return "\n".join(out) + "\n"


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
    store = Store(data)
    text = board_section(measure_boards(store, now, days), now)
    other = other_board_section(measure_other_boards(store, now, days))
    return "".join(x + "\n" for x in (text, other) if x) + section(measure(store, now, days), now, days, full)


if __name__ == "__main__":
    import sys
    import time
    print(report_section(sys.argv[1] if len(sys.argv) > 1 else "/var/lib/suai", time.time(), 7, True), end="")
