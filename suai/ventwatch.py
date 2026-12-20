"""Venting of the Central Building towers: air flow, humidity and temperature of the venting air (Vent.cfg, zArd).

Seven towers (WI, PR, IB on CB1; BS, SR, DET, NI on CB2), three channels each: VAC_CBn_TO<tower>_AIRFLOW (L/s),
_HUMIDITY (rH %), _TEMPERATURE (degC). The mode-cleaner towers have none.

- Flow: venting is ON when the flow is above VENT_ON L/s (the Vacuum Supervisor's own test: above 0.3 it shows the
  tower venting), or above FLOW_FACTOR times the highest flow seen while not venting, if that is larger (an offset
  that drifted). A tower venting may be in air. Each venting is mailed when it starts and when it stops.
- Humidity and temperature: the venting air comes from its own air conditioning and should be steady. The watch learns,
  per tower and channel, how much the reading moves within an hour (the range of minute means over 60 minutes), over
  the last LEARN_DAYS days; once one day is known, an hour that moves more than MARGIN times the 99.5th percentile
  learned (and at least FLOOR) is a fluctuation, mailed as a possible problem of the venting air conditioning.

Read only. Run:  python3 -m suai.ventwatch run --data /var/lib/suai [--mail FILE]      (every 10 minutes)
"""
import argparse
import pathlib
import sqlite3
import time
import warnings

import numpy as np

from .store import Store

TOWERS = {"WI": "CB1", "PR": "CB1", "IB": "CB1", "BS": "CB2", "SR": "CB2", "DET": "CB2", "NI": "CB2"}
NAMES = {"WI": "West Input", "PR": "Power Recycling", "IB": "Injection Bench", "BS": "Beam Splitter",
         "SR": "Signal Recycling", "DET": "Detection", "NI": "North Input"}
KINDS = {"flow": "AIRFLOW", "hum": "HUMIDITY", "temp": "TEMPERATURE"}
UNIT = {"flow": "L/s", "hum": "%RH", "temp": "°C"}
VENT_ON = 0.3          # L/s, as the Vacuum Supervisor
FLOW_FACTOR = 5.0
JOIN = 5               # minutes below the threshold that do not end a venting
MIN_VENT = 2           # minutes above it to count as a venting
WINDOW = 60            # minutes over which humidity and temperature moves are measured
LEARN_DAYS = 30
MIN_LEARN = 1380       # minutes of hourly moves (one day, less the first hour) before fluctuations are judged
MARGIN = 2.0
FLOOR = {"hum": 3.0, "temp": 0.5}
RECENT = 2 * 86400     # older items are not mailed any more
SCHEMA = """
CREATE TABLE IF NOT EXISTS items (tower TEXT, kind TEXT, start REAL, end REAL, peak REAL, limit_ REAL, v0 REAL, v1 REAL,
                                  venting INTEGER, open INTEGER, mailed_start INTEGER DEFAULT 0, mailed_end INTEGER DEFAULT 0,
                                  PRIMARY KEY (tower, kind, start));
"""


def channel(tower, kind):
    return "VAC_%s_TO%s_%s" % (TOWERS[tower], tower, KINDS[kind])


def channels():
    return [channel(t, k) for t in TOWERS for k in KINDS]


def when(t):
    return time.strftime("%d %b %H:%M", time.gmtime(t)) + " UTC"


def _runs(flag, join=0, least=1):
    """[(i0, i1)] of True runs (i1 exclusive), gaps of `join` or fewer False joined, runs shorter than `least` dropped."""
    idx = np.where(flag)[0]
    if not len(idx):
        return []
    cut = np.where(np.diff(idx) > join + 1)[0]
    starts, ends = np.r_[idx[0], idx[cut + 1]], np.r_[idx[cut], idx[-1]] + 1
    return [(int(a), int(b)) for a, b in zip(starts, ends) if b - a >= least]


def hourly_range(t, y, window=WINDOW):
    """Range (max - min) of the readings within the `window` minutes ending at each minute; nan with less than half of them."""
    out = np.full(len(y), np.nan)
    if len(y) < window:
        return out
    w = np.lib.stride_tricks.sliding_window_view(y, window)
    n = np.isfinite(w).sum(1)
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", RuntimeWarning)               # windows without any reading
        r = np.nanmax(w, 1) - np.nanmin(w, 1)
    r[n < window // 2] = np.nan
    out[window - 1:] = r
    return out


def ventings(t, flow):
    """[(start, end, peak, open)] of the venting periods; the threshold learned from the quiet flow."""
    ok = np.isfinite(flow)
    quiet = flow[ok & (flow <= VENT_ON)]
    on_at = max(VENT_ON, FLOW_FACTOR * float(np.percentile(quiet, 99.9))) if len(quiet) >= MIN_LEARN else VENT_ON
    on = ok & (flow > on_at)
    out = []
    for a, b in _runs(on, JOIN, MIN_VENT):
        out.append((float(t[a]), float(t[b - 1]) + 60, float(np.nanmax(flow[a:b])), b >= len(t) - JOIN))
    return out, on_at


def fluctuations(t, y, kind, venting, since):
    """[(start, end, peak range, limit, v0, v1, during venting, open)] of the hours that moved more than learned."""
    r = hourly_range(t, y)
    learn = np.isfinite(r) & (t < t[-1] - 2 * WINDOW * 60)      # all but the last two hours; the 99.5th percentile
                                                                  # is not moved by the odd fluctuation among them
    if learn.sum() < MIN_LEARN:
        return [], None
    limit = max(FLOOR[kind], MARGIN * float(np.percentile(r[learn], 99.5)))
    out = []
    for a, b in _runs(np.nan_to_num(r) > limit, JOIN, 1):
        if t[b - 1] < since:
            continue
        a0 = max(0, a - WINDOW + 1)
        seg = y[a0:b]
        v0 = float(seg[np.isfinite(seg)][0]) if np.isfinite(seg).any() else np.nan
        v1 = float(y[b - 1]) if np.isfinite(y[b - 1]) else np.nan
        out.append((float(t[a0]), float(t[b - 1]) + 60, float(np.nanmax(r[a:b])), limit, v0, v1,
                    bool(venting[a0:b].any()), b >= len(t) - 1))
    return out, limit


def analyse(store, now, days=LEARN_DAYS, look=RECENT):
    """All items of the last `look` seconds, and what was learned: (items, learned)."""
    names = channels()
    m = store.read_minutes(names, now - days * 86400, now)
    t = np.asarray(m["t"], float)
    items, learned = [], {}
    if not len(t):
        return items, learned
    for tower in TOWERS:
        col = {k: m["mean"][:, names.index(channel(tower, k))] for k in KINDS}
        vents, on_at = ventings(t, col["flow"])
        venting = np.zeros(len(t), bool)
        for s, e, peak, open_ in vents:
            venting |= (t >= s) & (t < e)
            if e >= now - look:
                items.append(dict(tower=tower, kind="flow", start=s, end=e, peak=peak, limit=on_at, v0=np.nan, v1=np.nan,
                                  venting=True, open=open_))
        learned[(tower, "flow")] = on_at
        for k in ("hum", "temp"):
            found, limit = fluctuations(t, col[k], k, venting, now - look)
            learned[(tower, k)] = limit
            for s, e, peak, lim, v0, v1, dv, open_ in found:
                items.append(dict(tower=tower, kind=k, start=s, end=e, peak=peak, limit=lim, v0=v0, v1=v1, venting=dv, open=open_))
    return items, learned


def describe(i, ended=False):
    name = "%s (%s)" % (i["tower"], NAMES[i["tower"]])
    ch = channel(i["tower"], i["kind"])
    if i["kind"] == "flow":
        if ended:
            return "%s: venting stopped %s, after %s; it began %s, flow up to %.2f L/s (%s)." % (
                name, when(i["end"]), _dur(i["end"] - i["start"]), when(i["start"]), i["peak"], ch)
        return "%s: VENTING ON since %s, flow %.2f L/s (above %.2f; %s). The tower may be in air." % (
            name, when(i["start"]), i["peak"], i["limit"], ch)
    what = "humidity" if i["kind"] == "hum" else "temperature"
    u = UNIT[i["kind"]]
    return "%s: venting air %s moved %.1f %s within an hour (normal up to %.1f), %s to %s, from %.1f to %.1f %s%s (%s). " \
           "Possible problem of the venting air conditioning." % (
               name, what, i["peak"], u, i["limit"], when(i["start"]), "now" if i["open"] else when(i["end"]),
               i["v0"], i["v1"], u, ", during a venting" if i["venting"] else "", ch)


def _dur(s):
    return "%.0f min" % (s / 60) if s < 5400 else "%.1f h" % (s / 3600) if s < 172800 else "%.1f days" % (s / 86400)


def save(con, items):
    """Store the items; returns (new to mail, ended ventings to mail)."""
    new, ended = [], []
    for i in items:
        row = con.execute("SELECT mailed_start, mailed_end, open FROM items WHERE tower=? AND kind=? AND start=?",
                          (i["tower"], i["kind"], i["start"])).fetchone()
        con.execute("INSERT OR REPLACE INTO items VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                    (i["tower"], i["kind"], i["start"], i["end"], i["peak"], i["limit"], i["v0"], i["v1"], int(i["venting"]),
                     int(i["open"]), row[0] if row else 0, row[1] if row else 0))
        if not row or not row[0]:
            new.append(i)
        elif i["kind"] == "flow" and not i["open"] and not row[1]:
            ended.append(i)
    return new, ended


def stored(con, t0):
    return [dict(zip(("tower", "kind", "start", "end", "peak", "limit", "v0", "v1", "venting", "open"), r))
            for r in con.execute("SELECT tower, kind, start, end, peak, limit_, v0, v1, venting, open FROM items "
                                 "WHERE end>=? ORDER BY start", (t0,))]


def open_db(data):
    con = sqlite3.connect(str(pathlib.Path(data) / "vent.sqlite"), timeout=30)
    con.executescript(SCHEMA)
    return con


def run(args):
    from . import tuning
    tuning.apply_settings(args.data)                # thresholds changed on the Email rules page
    now = time.time()
    items, learned = analyse(Store(args.data), now)
    con = open_db(args.data)
    new, ended = save(con, items)
    learning = [t for t in TOWERS if learned.get((t, "hum")) is None]
    lines = [describe(i) for i in new if i["kind"] == "flow"] + [describe(i, True) for i in ended] + \
            [describe(i) for i in new if i["kind"] != "flow"]
    print("%d items in the last 2 days, %d to mail%s" % (len(items), len(lines),
          "; still learning humidity and temperature on %s" % " ".join(learning) if learning else ""))
    print("\n".join(lines))
    if lines and args.mail:
        from . import mailer
        vent = sum(i["kind"] == "flow" for i in new) + len(ended)
        subject = "[SuAI] Tower venting: %s" % ", ".join(
            x for x in ("%d venting change%s" % (vent, "s" * (vent > 1)) if vent else "",
                        "%d air fluctuation%s" % (len(lines) - vent, "s" * (len(lines) - vent > 1)) if len(lines) > vent else "") if x)
        refused = mailer.send(mailer.load(args.mail), subject, "Tower venting, %s\n\n%s\n" % (when(now), "\n\n".join(lines)))
        print("mail accepted by the server" if not refused else "refused: %r" % (refused,))
    if not args.mail and not args.mark:
        con.rollback()
        return
    con.executemany("UPDATE items SET mailed_start=1 WHERE tower=? AND kind=? AND start=?",
                    [(i["tower"], i["kind"], i["start"]) for i in new])
    con.executemany("UPDATE items SET mailed_end=1 WHERE tower=? AND kind=? AND start=?",
                    [(i["tower"], i["kind"], i["start"]) for i in ended + [i for i in new if i["kind"] == "flow" and not i["open"]]])
    con.commit()


def section(items, learned, days):
    out = ["  Venting of the Central Building towers (air flow above %.1f L/s = venting; humidity and temperature of the "
           "venting air against what they usually move in an hour):" % VENT_ON]
    vents = [i for i in items if i["kind"] == "flow"]
    other = [i for i in items if i["kind"] != "flow"]
    if vents:
        for i in vents:
            out.append("    %-4s venting %s to %s (%s), flow up to %.2f L/s" % (
                i["tower"], when(i["start"]), "now" if i["open"] else when(i["end"]), _dur(i["end"] - i["start"]), i["peak"]))
    else:
        out.append("    no venting in the last %d days" % days)
    for i in other:
        out.append("    " + describe(i).replace(" Possible problem of the venting air conditioning.", ""))
    if not other:
        out.append("    humidity and temperature of the venting air steady")
    lim = ["%s %s/%s" % (t, "%.1f" % learned[(t, "hum")] if learned.get((t, "hum")) else "-",
                         "%.1f" % learned[(t, "temp")] if learned.get((t, "temp")) else "-") for t in TOWERS]
    out.append("    hourly move judged too large above (humidity %%RH / temperature °C; - = still learning): %s" % ", ".join(lim))
    return out


def report_section(data, now, days, full=False):
    if not (pathlib.Path(data) / "vent.sqlite").exists():
        return ""
    _, learned = analyse(Store(data), now, look=0)
    return "\n".join(section(stored(open_db(data), now - days * 86400), learned, int(days))) + "\n"


def main():
    p = argparse.ArgumentParser(prog="suai.ventwatch")
    p.add_argument("cmd", choices=("run",))
    p.add_argument("--data", default="/var/lib/suai")
    p.add_argument("--mail", help="mail configuration; without it nothing is sent and nothing is marked as sent")
    p.add_argument("--mark", action="store_true", help="mark what is found as sent, without mailing (first start)")
    run(p.parse_args())


if __name__ == "__main__":
    main()
