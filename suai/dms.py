"""The limits of the DMS (Detector Monitoring System), the monitoring the operators on shift look at.

config/dms_limits.csv is a copy of the conditions of the VACUUM and INFRASTRUCTURES rows of the DMS, read from its web
page (refresh it the same way when the DMS changes). A condition is the OK state of a channel; the DMS flag turns red
when it is false. They are a reference set by people: SuAI shows them next to its own limits, to the language model,
on the knowledge page and in the report, and its own rules were aligned on them (18 Dec 2026).

limits(channel) gives the plain ones: dict(lo, hi, eq, func, window, flag, sub_flag, mail_s, comment, shelved), lo and
hi being the OK range (None when open), func '' for the reading itself or mean/max/rms over `window` seconds.
"""
import argparse
import functools
import html as htmlmod
import json
import math
import os
import pathlib
import re
import time
import urllib.parse
import urllib.request

ROOT = pathlib.Path(__file__).resolve().parent.parent
ROWS = ("VACUUM", "INFRASTRUCTURES")              # rows of the DMS page whose flags are copied
HEADER = ["# Limits of the DMS (Detector Monitoring System), VACUUM and INFRASTRUCTURES rows, read %s.",
          "# condition = the OK state of the channel (the flag turns red when it is false); delays in s before a mail and an SMS (empty: none).",
          "row;flag;sub_flag;mail_s;sms_s;condition;comment;shelved;muted"]


def data_copy():
    """The copy refreshed every few minutes on the supervisor computer (the one in config/ is the starting point)."""
    return pathlib.Path(os.environ.get("SUAI_DATA", "/var/lib/suai")) / "dms_limits.csv"


def default_path():
    p = data_copy()
    return p if p.exists() else ROOT / "config" / "dms_limits.csv"
NUM = r"(-?\d+(?:\.\d+)?(?:e[-+]?\d+)?)"
CH = r"((?:[a-z]+\()?[A-Za-z0-9_.]+(?:,\d+)?\)?)"


def channel_of(term):
    """('mean', 60, 'VAC_X_Y') from 'mean(VAC_X..Y,60)'; ('', None, name) for a bare channel."""
    m = re.fullmatch(r"([a-z]+)\(([A-Za-z0-9_.]+)(?:,(\d+))?\)", term)
    func, name, win = (m.group(1), m.group(2), int(m.group(3)) if m.group(3) else None) if m else ("", term, None)
    return func, win, name.replace("..", "_")


def parse(cond):
    """dict(channel, func, window, lo, hi, eq) of a condition, or None for the forms that are not a plain limit
    (delta, exist, dynamics, brms...)."""
    c = cond.strip()
    for pat, kind in ((r"%s\s*<\s*%s\s*<\s*%s" % (NUM, CH, NUM), "lo<x<hi"), (r"%s\s*>\s*%s\s*>\s*%s" % (NUM, CH, NUM), "hi>x>lo"),
                      (r"%s\s*(<=?)\s*%s" % (CH, NUM), "x<hi"), (r"%s\s*(>=?)\s*%s" % (CH, NUM), "x>lo"), (r"%s\s*=\s*%s" % (CH, NUM), "x=v")):
        m = re.fullmatch(pat, c)
        if not m:
            continue
        g = m.groups()
        if kind == "lo<x<hi":
            term, lo, hi, eq = g[1], float(g[0]), float(g[2]), None
        elif kind == "hi>x>lo":
            term, lo, hi, eq = g[1], float(g[2]), float(g[0]), None
        elif kind == "x<hi":
            term, lo, hi, eq = g[0], None, float(g[2]), None
            hi = math.nextafter(hi, math.inf) if g[1] == "<=" else hi              # "<= 1": 1 itself is OK
        elif kind == "x>lo":
            term, lo, hi, eq = g[0], float(g[2]), None, None
            lo = math.nextafter(lo, -math.inf) if g[1] == ">=" else lo
        else:
            term, lo, hi, eq = g[0], None, None, float(g[1])
        func, win, name = channel_of(term)
        if func not in ("", "mean", "max", "rms"):
            return None
        return dict(channel=name, func=func, window=win, lo=lo, hi=hi, eq=eq)
    return None


def load(path=None):
    """{channel: [limit, ...]} from the copy of the DMS conditions; {} when the file is missing. Read again when the
    file changes."""
    p = pathlib.Path(path or default_path())
    return _load(str(p), p.stat().st_mtime if p.exists() else 0)


@functools.lru_cache(maxsize=4)
def _load(path, mtime):
    p = pathlib.Path(path)
    out = {}
    if not p.exists():
        return out
    cols = None
    for line in p.read_text().splitlines():
        if not line.strip() or line.startswith("#"):
            continue
        f = line.split(";")
        if cols is None:
            cols = f
            continue
        r = dict(zip(cols, f))
        lim = parse(r["condition"])
        if lim:
            lim.update(flag=r["flag"], sub_flag=r["sub_flag"], mail_s=int(r["mail_s"]) if r["mail_s"] else None,
                       comment=r["comment"], shelved=r["shelved"] == "1", condition=r["condition"])
            out.setdefault(lim["channel"], []).append(lim)
    return out


def limits(channel, path=None):
    return load(path).get(channel, [])


def text(lim):
    """'OK when 21.1 < mean 60 s < 21.9 (flag ACS_MCB, mail after 600 s)'."""
    x = "%s %d s" % (lim["func"], lim["window"]) if lim["func"] and lim["window"] else lim["func"] or "value"
    if lim["eq"] is not None:
        ok = "%s = %g" % (x, lim["eq"])
    elif lim["lo"] is not None and lim["hi"] is not None:
        ok = "%g < %s < %g" % (lim["lo"], x, lim["hi"])
    elif lim["lo"] is not None:
        ok = "%s > %g" % (x, lim["lo"])
    else:
        ok = "%s < %g" % (x, lim["hi"])
    if lim["flag"] in SANITY:
        return "sensor range %s (DMS flag %s)" % (ok.replace("value", "reading"), lim["flag"])
    return "OK when %s (DMS flag %s%s%s)" % (ok, lim["flag"], ", mail after %d s" % lim["mail_s"] if lim["mail_s"] else ", no mail",
                                            ", shelved" if lim["shelved"] else "")


def summary(channel, path=None):
    """The DMS limits of a channel in one phrase, '' when the DMS has none."""
    return "; ".join(text(l) for l in limits(channel, path))


def compare(rule, path=None):
    """How a SuAI status rule with a numeric limit stands against the DMS: '' when the DMS has no plain limit on the
    channel or agrees, else a phrase. rule: dict(channel, rule, limit)."""
    try:
        v = float(rule.get("limit", ""))
    except ValueError:
        return ""
    low = rule["rule"] in ("below", "lt_min")                       # SuAI alerts below v, the DMS wants x > lo
    ref = bound(rule["channel"], "lo" if low else "hi", path)
    if ref is None or abs(ref - v) <= 1e-9 * max(1.0, abs(ref)):
        return ""
    return "SuAI alerts %s %g, the DMS %s %g" % ("below" if low else "from", v, "below" if low else "above", ref)


SANITY = ("Sensors",)          # flags that only check that a sensor reads within its physical range


def bound(channel, side, path=None):
    """The strictest DMS alarm bound of a channel on one side ('lo' or 'hi'), the sensor-range flags left out."""
    vals = [l[side] for l in limits(channel, path) if l["flag"] not in SANITY and l[side] is not None]
    if not vals:
        return None
    return max(vals) if side == "lo" else min(vals)


# ---------------------------------------------------------------- daily refresh from the DMS web service (read only)

def _get(url, timeout=30):
    req = urllib.request.Request(url, headers={"User-Agent": "suai-readonly"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8", "replace"))


def flags_of_rows(grid, rows=ROWS):
    """{row: [flag, ...]} from the grid HTML of the DMS page."""
    out, row = {}, None
    for kind, text in re.findall(r'<div class="(slabel[^"]*|cell[^"]*)">([^<]*)</div>', grid):
        text = htmlmod.unescape(text).strip()
        if kind.startswith("slabel"):
            row = text.upper()
        elif row in rows:
            out.setdefault(row, []).append(text)
    return out


def shape(cond):
    """A condition with its limits taken out, to know it again when a limit moves. The digits inside a channel name
    (the mass of an RGA peak, VAC_TOWERBS_RGAGd4..018) stay: they tell one condition from another."""
    return re.sub(r"(?<![\w.])" + NUM + r"(?![\w.])", "#", cond)


def fetch(base, get=_get):
    """The lines of dms_limits.csv, read now from the DMS (base: its address). Recipients are left out on purpose."""
    return read(base, get)[0]


def read(base, get=_get, old=()):
    """(lines of dms_limits.csv, state of every condition) read now from the DMS. A state is dict(flag, sub_flag,
    condition, color ('r' red, 'y' yellow, 'g' green, 'n' none), value, shelved, mail_s).
    A condition has two limits in the DMS, a warning one and the alarm one, and the page shows the warning one while the
    condition is yellow (seen on 26 Dec 2026: 45 < LT01_PS_LEVEL < 55 at 55.3, yellow; 40 < ... < 60 at 54.9, green, 24 s
    later). The copy keeps the alarm limit: for a yellow condition, the limit of the copy before (old: its lines)."""
    before = {k: f[5] for k, f in _rows(old).items()}
    q = lambda x: str(x if x is not None else "").replace(";", " ").replace("\n", " ")
    lines = [HEADER[0] % time.strftime("%Y-%m-%d", time.gmtime())] + HEADER[1:]
    states = []
    page = get(base.rstrip("/") + "/ajax/ajax_DMSpage.php")
    for row, flags in flags_of_rows(page.get("grid", "")).items():
        for f in flags:
            j = get(base.rstrip("/") + "/ajax/ajax_flag_details.php?f=" + urllib.parse.quote(f))
            delay = {}
            for sf in j.get("sub_flags") or []:
                a = sf.get("alarms") or []
                pick = lambda t: next((x.get("persistence_s") for x in a if x.get("type") == t), "")
                delay[sf.get("name")] = (pick("mail"), pick("sms"))
            for c in j.get("condition_flags") or []:
                d = delay.get(c.get("sub_flag"), ("", ""))
                if c.get("color") == "y":                    # the warning limit is shown: the alarm limit is the one known
                    c = dict(c, threshold=before.get((q(c.get("sub_flag")), shape(q(c.get("threshold")))), c.get("threshold")))
                lines.append(";".join(map(q, (row, f, c.get("sub_flag"), d[0], d[1], c.get("threshold"), c.get("comment") or "",
                                              1 if c.get("shelved") else 0, 1 if c.get("muted") else 0))))
                states.append(dict(flag=f, sub_flag=q(c.get("sub_flag")), condition=q(c.get("threshold")), color=str(c.get("color") or ""),
                                   value=q(c.get("value")), shelved=bool(c.get("shelved")), mail_s=d[0] if d[0] != "" else None))
    return lines, states


def _rows(lines):
    """{(sub_flag, condition shape): line} where the shape is the condition with its numbers taken out."""
    out = {}
    for l in lines:
        if l.startswith(("#", "row;")) or not l.strip():
            continue
        f = l.split(";")
        out[(f[2], shape(f[5]))] = f
    return out


def changes(old, new):
    """Lines saying what changed between two copies: changed, new and removed conditions, shelved or not."""
    a, b = _rows(old), _rows(new)
    out = []
    for k in sorted(set(a) | set(b)):
        if k not in a:
            out.append("new condition, flag %s: %s" % (b[k][1], b[k][5]))
        elif k not in b:
            out.append("removed condition, flag %s: %s" % (a[k][1], a[k][5]))
        else:
            x, y = a[k], b[k]
            if x[5] != y[5]:
                out.append("changed, flag %s: %s  ->  %s" % (y[1], x[5], y[5]))
            if x[7] != y[7]:
                out.append("%s, flag %s: %s" % ("shelved" if y[7] == "1" else "no longer shelved", y[1], y[5]))
            if (x[3], x[4]) != (y[3], y[4]):
                out.append("delays changed, flag %s %s: mail %s -> %s s, SMS %s -> %s s" % (y[1], y[2], x[3] or "-", y[3] or "-", x[4] or "-", y[4] or "-"))
    return out


def update(data, base, get=_get, now=None):
    """Refresh the copy in the data folder; the differences are added to dms_changes.log. Returns the changes."""
    data = pathlib.Path(data)
    dest, log = data / "dms_limits.csv", data / "dms_changes.log"
    old = dest.read_text().splitlines() if dest.exists() else (ROOT / "config" / "dms_limits.csv").read_text().splitlines()
    new, states = read(base, get, old)
    if len(new) < 4:
        raise SystemExit("the DMS gave no condition: copy kept")
    found = changes(old, new)
    if new != old or not dest.exists():           # written only when something differs (the date, once a day): the
        tmp = dest.with_suffix(".new")            # watch reads its rules again each time this file changes
        tmp.write_text("\n".join(new) + "\n")
        tmp.replace(dest)
    record(data, states, now or time.time())
    if found:
        stamp = time.strftime("%Y-%m-%d %H:%M", time.gmtime(now or time.time()))
        with open(log, "a") as f:
            f.writelines("%s  %s\n" % (stamp, c) for c in found)
    return found


# ---------------------------------------------------------------- the state of the DMS, followed during the day

EVERY = 300                 # s between two readings of the DMS by the watch (one request per flag, about 15 s in all)
GAP = 900                   # after a longer time without reading, when a flag turned red is not known
STATE_SCHEMA = """
CREATE TABLE IF NOT EXISTS reds (key TEXT, flag TEXT, sub_flag TEXT, condition TEXT, channel TEXT, start REAL, end REAL,
                                 before INTEGER, mail_s REAL, shelved INTEGER, value TEXT);
CREATE INDEX IF NOT EXISTS reds_key ON reds (key, end);
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);
"""


def state_db(data):
    import sqlite3
    db = sqlite3.connect(str(pathlib.Path(data) / "dmsstate.sqlite"), timeout=30)
    db.executescript(STATE_SCHEMA)
    return db


def record(data, states, now):
    """Keep the red spells of the conditions: start (when first seen red), end, whether it was shelved, the delay of
    its mail. before = 1 when it was already red at the first reading or after a time without reading."""
    db = state_db(data)
    last = db.execute("SELECT value FROM meta WHERE key='last'").fetchone()
    before = 1 if last is None or now - float(last[0]) > GAP else 0
    red = {}
    for s in states:
        if s["color"] == "r":
            red[s["sub_flag"] + "|" + shape(s["condition"])] = s
    open_ = {k: rowid for rowid, k in db.execute("SELECT rowid, key FROM reds WHERE end IS NULL")}
    for k, rowid in open_.items():
        if k not in red:
            db.execute("UPDATE reds SET end=? WHERE rowid=?", (now, rowid))
        else:
            db.execute("UPDATE reds SET value=?, shelved=min(shelved, ?) WHERE rowid=?", (red[k]["value"], int(red[k]["shelved"]), rowid))
    for k, s in red.items():
        if k not in open_:
            lim = parse(s["condition"])
            db.execute("INSERT INTO reds VALUES (?,?,?,?,?,?,NULL,?,?,?,?)", (
                k, s["flag"], s["sub_flag"], s["condition"], lim["channel"] if lim else "", now, before,
                float(s["mail_s"]) if s["mail_s"] not in (None, "") else None, int(s["shelved"]), s["value"]))
    db.execute("INSERT OR REPLACE INTO meta VALUES ('last', ?)", (repr(now),))
    db.commit()
    db.close()


def follow(data, every=EVERY, log=None):
    """Start reading the DMS every few minutes, beside the watch (a thread that only reads the DMS and writes the copy
    and the red spells). Returns the thread, None when the address of the DMS is not set."""
    import threading
    from . import site
    base = site.get("SUAI_DMS_URL")
    if not base:
        return None

    def loop():
        failed = 0.0
        while True:
            try:
                found = update(data, base)
                if found and log:
                    log.info("DMS changed: %s", "; ".join(found)[:300])
            except BaseException as exc:                     # the DMS away must never stop the watch
                if log and time.time() - failed > 3600:
                    failed = time.time()
                    log.warning("DMS not read: %s", str(exc)[:200])
            time.sleep(every)
    th = threading.Thread(target=loop, name="dms", daemon=True)
    th.start()
    return th


def spoke_first(data, t0, t1, rules=()):
    """Lines for the report: the conditions that turned red in the DMS in the period and for which the DMS mails,
    with when SuAI recorded the same and when it mailed. The times of the DMS are known within one reading (5 min)."""
    import sqlite3
    data = pathlib.Path(data)
    if not (data / "dmsstate.sqlite").exists():
        return []
    db = state_db(data)
    rows = db.execute("SELECT flag, sub_flag, condition, channel, start, end, before, mail_s, shelved FROM reds "
                      "WHERE start < ? AND (end IS NULL OR end >= ?) AND before = 0 ORDER BY start", (t1, t0)).fetchall()
    first = db.execute("SELECT min(start) FROM reds").fetchone()[0]
    db.close()
    ro = lambda name: sqlite3.connect("file:%s?mode=ro" % (data / name), uri=True, timeout=30) if (data / name).exists() else None
    st, dm = ro("status.sqlite"), ro("dmsmail.sqlite")
    known = {r["channel"] for r in rules}
    when = lambda t: time.strftime("%d %b %H:%M", time.gmtime(t))
    out, n, ahead = [], 0, 0
    for flag, sub, cond, ch, start, end, _before, mail_s, shelved in rows:
        if shelved or mail_s is None or start < t0:
            continue
        due = start + mail_s
        mailed = end is None or end >= due
        seen = told = None
        if ch and st is not None:                            # what SuAI recorded on the same channel around that time
            r = st.execute("SELECT e.start, m.t FROM events e LEFT JOIN mailed m ON m.event_id = e.id WHERE e.channel=? AND e.kind='anomaly' "
                           "AND e.start <= ? AND (e.end IS NULL OR e.end >= ?) ORDER BY e.start DESC LIMIT 1", (ch, (end or t1) + 600, start - 600)).fetchone()
            if r:
                seen, told = r
        if ch and dm is not None:
            try:
                r = dm.execute("SELECT start, told FROM breaks WHERE key LIKE ? AND told IS NOT NULL AND told >= ? AND told <= ? ORDER BY told LIMIT 1",
                               (ch + " %", start - 86400, (end or t1) + 3600)).fetchone()
            except sqlite3.Error:
                r = None
            if r:
                seen, told = min(seen, r[0]) if seen else r[0], min(told, r[1]) if told else r[1]
        n += 1
        if not mailed:
            dms_text = "red %s to %s UTC, back before its mail (%d s)" % (when(start), when(end)[-5:], mail_s)
        else:
            dms_text = "red %s UTC, mail of the DMS due %s" % (when(start), when(due)[-5:])
        if told is not None:
            lead = (due - told) / 60
            suai = "SuAI mailed %s (%s)" % (when(told), "%.0f min before the DMS" % lead if lead >= 1 else "%.0f min after the DMS" % -lead if lead <= -1
                                            else "at the same time") if mailed else "SuAI mailed %s" % when(told)
            ahead += 1 if mailed and lead >= 1 else 0
        elif seen is not None:
            suai = "SuAI recorded it %s, no mail" % when(seen)
        elif ch and ch not in known:
            suai = "SuAI has no rule on this channel"
        elif not ch:
            suai = "a kind of condition SuAI does not compute"
        else:
            suai = "SuAI saw nothing"
        out.append("    %s / %s: %s | %s | %s" % (flag, sub, cond, dms_text, suai))
    for c in (st, dm):
        if c is not None:
            c.close()
    head = "  DMS conditions that turned red in the period (read every %d min; those shelved or without mail left out): %d" % (EVERY // 60, n)
    if first is not None and first > t0:
        head += "; followed since %s UTC" % when(first)
    return [head] + out if out else [head]


def recent_changes(data, days=7, now=None):
    """The lines of dms_changes.log of the last days: [(time text, change)]."""
    log = pathlib.Path(data) / "dms_changes.log"
    if not log.exists():
        return []
    t0 = (now or time.time()) - days * 86400
    out = []
    for line in log.read_text().splitlines():
        stamp, _, what = line.partition("  ")
        try:
            t = time.mktime(time.strptime(stamp, "%Y-%m-%d %H:%M")) - time.timezone
        except ValueError:
            continue
        if t >= t0:
            out.append((stamp, what))
    return out


def chapter(data, rules, days=7, now=None):
    """Lines for the KNOWLEDGE chapter: the DMS copy, its changes, and SuAI limits that differ from it."""
    p = default_path()
    head = p.read_text().splitlines()[0] if p.exists() else ""
    m = re.search(r"read (\d{4}-\d\d-\d\d)", head)
    out = ["", "LIMITS OF THE DMS (reference set by the operators; SuAI's numeric limits follow them; copy read %s, %d channels)" % (
        m.group(1) if m else "?", len(load()))]
    ch = recent_changes(data, days, now)
    out += ["  changes of the last %d days:" % days] + ["    %s  %s" % c for c in ch] if ch else ["  no change in the last %d days" % days]
    try:
        out += spoke_first(data, (now or time.time()) - days * 86400, now or time.time(), rules)
    except Exception as exc:
        out.append("  red conditions of the DMS not read: %s" % str(exc)[:120])
    margin = [r for r in rules if r.get("dms_limit")]          # pressure limits set at a share of the DMS (status.follow_dms)
    if margin:
        from . import status
        out.append("  pressure upper limits: SuAI alerts from %g x the DMS limit, so before the operators' flag (%d rules)"
                   % (status.PRESSURE_MARGIN, len(margin)))
    diff = [(r, compare(r)) for r in rules if not r.get("dms_limit")]
    diff = [(r, d) for r, d in diff if d]
    if diff:
        out.append("  SuAI limits different from the DMS (changed on the knowledge page):")
        out += ["    %s %s: %s" % (r["channel"], r["label"], d) for r, d in diff]
    return "\n".join(out) + "\n"


def main():
    p = argparse.ArgumentParser(prog="suai.dms")
    p.add_argument("cmd", choices=("update", "show"))
    p.add_argument("channels", nargs="*")
    p.add_argument("--data", default="/var/lib/suai")
    a = p.parse_args()
    if a.cmd == "update":
        from . import site
        base = site.get("SUAI_DMS_URL")
        if not base:
            raise SystemExit("SUAI_DMS_URL is not set in site.conf")
        found = update(a.data, base)
        print("DMS limits refreshed: %d change%s" % (len(found), "" if len(found) == 1 else "s"))
        for c in found:
            print("  " + c)
    else:
        for c in a.channels:
            print(c, "|", summary(c) or "no DMS limit")


if __name__ == "__main__":
    main()


def folded(changes):
    """The changes of the log with those that were undone folded into one line each. The DMS shows the warning limit
    of a condition while it is yellow: read at that moment, a limit seemed to change, and to change back at a later
    reading (cryolink traps 22-23 Dec 2026, BS analyser mass 99). A condition whose limit came back to a value it had
    before did not change: one line says so, with the values shown in turn."""
    seq, order = {}, []
    for stamp, what in changes:
        m = re.match(r"changed, flag (.+?): (.+?)  ->  (.+)$", what)
        key = (m.group(1), shape(m.group(2))) if m else None
        if key is None or shape(m.group(3)) != key[1]:
            order.append((stamp, what, None))
            continue
        if key not in seq:
            seq[key] = []
            order.append((stamp, what, key))
        seq[key].append((stamp, m.group(2), m.group(3)))
    out = []
    for stamp, what, key in order:
        steps = seq.get(key, [])
        values = [steps[0][1]] + [b for _, _, b in steps] if steps else []
        if key is None or len(set(values)) == len(values):          # each value new: real changes, one line each
            out += [(stamp, what)] if key is None else [(t, "changed, flag %s: %s  ->  %s" % (key[0], a, b)) for t, a, b in steps]
            continue
        shown = list(dict.fromkeys(values))
        out.append((stamp, "not a change, flag %s: %s shown in turn (%d readings, until %s): the DMS shows its warning limit while the "
                           "condition is yellow" % (key[0], "  and  ".join(shown), len(steps), steps[-1][0])))
    return sorted(out, key=lambda x: x[0])
