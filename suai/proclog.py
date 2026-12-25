"""Logs of the server processes (they all write with the same log library): templates, habits, commands.

Every line "2026-12-15-11h30m02-UTC>INFO...-Where> text" is reduced to a template: numbers become N, channel
names become VAC_X. A month of a server's log is a few dozen templates. Kept per day: how many times each
template was written, for which device. From that, by code and without any model:
  commands    every command received by a server, with its sender, device, channel and value
  new         a template never written before
  bursts      a template written far more often than on its usual day
  restarts    every start of a server (one log file per start)

The logs are copied read-only from the log folder of the servers (addresses in site.conf) into
<data>/proclogs, one folder per server, and read from where the last run stopped.

Run:  python3 -m suai.proclog daily --data /var/lib/suai        (copy the new lines, digest them)
      python3 -m suai.proclog show --data /var/lib/suai --days 7
"""
import argparse
import calendar
import pathlib
import re
import sqlite3
import subprocess
import time

from . import site

SCHEMA = """
CREATE TABLE IF NOT EXISTS templates (id INTEGER PRIMARY KEY, server TEXT, level TEXT, text TEXT, first REAL, last REAL,
                                      UNIQUE(server, level, text));
CREATE TABLE IF NOT EXISTS daily (day TEXT, template INTEGER, device TEXT, n INTEGER, PRIMARY KEY (day, template, device));
CREATE TABLE IF NOT EXISTS commands (t REAL, server TEXT, sender TEXT, device TEXT, channel TEXT, value TEXT, kind TEXT,
                                     PRIMARY KEY (t, server, device, channel, value));
CREATE TABLE IF NOT EXISTS starts (t REAL, server TEXT, file TEXT, host TEXT, PRIMARY KEY (server, file));
CREATE TABLE IF NOT EXISTS files (path TEXT PRIMARY KEY, pos INTEGER, sender TEXT);
"""
# server (folder of its logs) -> task of the report; a server not listed is left out of the reports
TASK = {"ModbusVac": "VACUUM", "Mks": "VACUUM", "Mks1500W": "VACUUM", "Mksrotor": "VACUUM", "TubeTemp": "VACUUM", "PlcTemp": "VACUUM",
        "Vent": "VACUUM", "XgsGauge": "VACUUM", "ToVac": "VACUUM", "FdVac": "VACUUM", "zFdVac": "VACUUM", "zFbsVac": "VACUUM",
        "AlpVac": "VACUUM", "MaxiGauge": "VACUUM", "LakeShore": "VACUUM",
        "SenO2": "O2 SENSORS", "UpsServer": "POWER SUPPLIES (UPS)", "UpsServer3": "POWER SUPPLIES (UPS)",
        "BACnetServer": "AIR CONDITIONING (HVAC)", "BACnetServer2": "AIR CONDITIONING (HVAC)",
        "Solair1100": "CLEAN ROOMS", "Solair5104": "CLEAN ROOMS"}
SENDER = {"JolS": "the supervisor application (a person)", "UpsServer": "the UPS server (automatic)"}
LINE = re.compile(r"^(\d{4})-(\d\d)-(\d\d)-(\d\d)h(\d\d)m(\d\d)-UTC>\s*([A-Z]+)[.\s]*-(.*)$")
NAME = re.compile(r"\b((?:VAC|INF|ENV)_[A-Z0-9]+(?:_[A-Za-z0-9]+)*)")
NUMBER = re.compile(r"(?<![A-Za-z_])-?\d+(?:\.\d+)?(?:[eE][-+]?\d+)?(?![A-Za-z_])|0x[0-9a-fA-F]+")
SENT = re.compile(r"(\w+)\s+command sent from (\w+)(?::\s*(\S+?),(\S+))?")
PARAM = re.compile(r"SetRegisterParameters>\s*(\S+):\s*(\S+)\s+(\S+)")
BURST, BURST_MIN = 5.0, 50                 # a burst: 5 times the usual day and at least 50 lines more


def open_db(data):
    db = sqlite3.connect(str(pathlib.Path(data) / "proclog.sqlite"), timeout=60)
    db.executescript(SCHEMA)
    return db


def template(text):
    """(template, device): numbers and channel names masked; device = the first channel-like name of the line."""
    m = NAME.search(text)
    device = m.group(1) if m else ""
    return " ".join(NUMBER.sub("N", NAME.sub("VAC_X", text)).split())[:200], device


def _plain(v):
    """'2.000000' -> '2'."""
    return v.rstrip("0").rstrip(".") if "." in v else v


def parse(line):
    """(unix time, level, text) of a log line, or None for a line of another kind (configuration dump...)."""
    m = LINE.match(line)
    if not m:
        return None
    y, mo, d, h, mi, s = (int(x) for x in m.groups()[:6])
    return calendar.timegm((y, mo, d, h, mi, s)), m.group(7), m.group(8).strip()


def sync(data):
    """Copy the logs (read-only source). Returns '' or the reason why it could not be done."""
    src, key = site.get("SUAI_LOGS_PULL"), site.get("SUAI_LOGS_KEY")
    if not src:
        return "SUAI_LOGS_PULL is not set in site.conf"
    out = pathlib.Path(data) / "proclogs"
    out.mkdir(parents=True, exist_ok=True)
    ssh = "ssh -o BatchMode=yes -o ConnectTimeout=20" + (" -i %s" % pathlib.Path(key).expanduser() if key else "")
    done = subprocess.run(["rsync", "-a", "--include=*/", "--include=*.log", "--exclude=*", "--prune-empty-dirs", "-e", ssh, src, str(out) + "/"],
                          capture_output=True, text=True, timeout=3600)
    return "" if done.returncode in (0, 23, 24) else (done.stderr.strip().splitlines() or ["rsync failed"])[-1]


def digest(db, data, log=None):
    """Read the new lines of every log file. Returns the number of lines read."""
    root, total = pathlib.Path(data) / "proclogs", 0
    known = {(s, l, t): i for i, s, l, t in db.execute("SELECT id, server, level, text FROM templates")}
    for f in sorted(root.glob("*/*.log")):
        server = f.parent.name
        row = db.execute("SELECT pos, sender FROM files WHERE path=?", (str(f),)).fetchone()
        pos, sender = row if row else (0, "")
        size = f.stat().st_size
        if size <= pos:
            continue
        counts, seen, cmds, n = {}, {}, [], 0
        with open(f, "rb") as fh:
            if pos == 0:
                head = fh.readline().decode("utf-8", "replace")
                m = re.match(r"Open at (\d{4})-(\d\d)-(\d\d)-(\d\d)h(\d\d)m(\d\d)-UTC - Host (\S+)", head)
                if m:
                    t = calendar.timegm(tuple(int(x) for x in m.groups()[:6]))
                    db.execute("INSERT OR REPLACE INTO starts VALUES (?,?,?,?)", (t, server, f.name, m.group(7).split(".")[0]))
            fh.seek(pos)
            chunk = fh.read()
        end = chunk.rfind(b"\n") + 1                             # a line still being written waits for the next run
        for raw in chunk[:end].decode("utf-8", "replace").split("\n"):
            p = parse(raw)
            if not p:
                continue
            t, level, text = p
            n += 1
            tpl, device = template(text)
            k = (time.strftime("%Y-%m-%d", time.gmtime(t)), level, tpl, device)
            counts[k] = counts.get(k, 0) + 1
            a = seen.get((level, tpl))
            seen[(level, tpl)] = (min(a[0], t), max(a[1], t)) if a else (t, t)
            m = SENT.search(text)
            if m:
                sender = m.group(2)
                if m.group(3):                                   # the command is whole on this line (safety channels)
                    cmds.append((t, server, sender, m.group(3), "", _plain(m.group(4)), m.group(1)))
                continue
            m = PARAM.search(text)
            if m:
                cmds.append((t, server, sender, m.group(1), m.group(2), _plain(m.group(3)), "SetRegister"))
        for (level, tpl), (a, b) in seen.items():
            i = known.get((server, level, tpl))
            if i is None:
                i = db.execute("INSERT INTO templates (server, level, text, first, last) VALUES (?,?,?,?,?)", (server, level, tpl, a, b)).lastrowid
                known[(server, level, tpl)] = i
            else:
                db.execute("UPDATE templates SET first=min(first, ?), last=max(last, ?) WHERE id=?", (a, b, i))
        for (day, level, tpl, device), c in counts.items():
            db.execute("INSERT INTO daily VALUES (?,?,?,?) ON CONFLICT(day, template, device) DO UPDATE SET n=n+excluded.n",
                       (day, known[(server, level, tpl)], device, c))
        db.executemany("INSERT OR IGNORE INTO commands VALUES (?,?,?,?,?,?,?)", cmds)
        db.execute("INSERT OR REPLACE INTO files VALUES (?,?,?)", (str(f), pos + end, sender))
        db.commit()
        total += n
        if log and n:
            log("%s: %d lines, %d commands" % (f.name, n, len(cmds)))
    return total


def _when(t):
    return time.strftime("%a %d %b %H:%M:%S", time.gmtime(t))


def who(sender):
    for k, v in SENDER.items():
        if sender.startswith(k):
            return "%s, by %s" % (sender, v)
    return sender or "sender not logged"


def findings(db, task, t0, now):
    """What the logs of the task's servers show in the period: dict commands, starts, new, bursts, quiet."""
    servers = [s for s, t in TASK.items() if t == task]
    q = ",".join("?" * len(servers))
    d0, d1 = (time.strftime("%Y-%m-%d", time.gmtime(t)) for t in (t0, now))
    out = {"servers": [r[0] for r in db.execute("SELECT DISTINCT server FROM templates WHERE server IN (%s) AND last>=?" % q, servers + [t0])]}
    out["commands"] = db.execute("SELECT t, server, sender, device, channel, value, kind FROM commands WHERE server IN (%s) AND t>=? AND t<=? ORDER BY t" % q,
                                 servers + [t0, now]).fetchall()
    out["starts"] = db.execute("SELECT t, server, host FROM starts WHERE server IN (%s) AND t>=? AND t<=? ORDER BY t" % q, servers + [t0, now]).fetchall()
    first_day = {s: r for s, r in db.execute("SELECT t.server, min(d.day) FROM daily d JOIN templates t ON t.id=d.template GROUP BY t.server")}
    out["new"], out["bursts"] = [], []
    for i, server, level, text, first in db.execute("SELECT id, server, level, text, first FROM templates WHERE server IN (%s) AND last>=?" % q, servers + [t0]).fetchall():
        days = dict(db.execute("SELECT day, sum(n) FROM daily WHERE template=? GROUP BY day", (i,)))
        inside = {d: n for d, n in days.items() if d0 <= d <= d1}
        before = sorted(n for d, n in days.items() if d < d0)
        dev = db.execute("SELECT device, sum(n) FROM daily WHERE template=? AND day>=? AND device!='' GROUP BY device ORDER BY sum(n) DESC LIMIT 4", (i, d0)).fetchall()
        if first >= t0 and first_day.get(server, d0) < d0:       # new only if the server was already followed before the period
            out["new"].append((first, server, level, text, sum(inside.values()), dev))
        elif before and inside:
            usual = before[len(before) // 2]
            top = max(inside.items(), key=lambda x: x[1])
            if top[1] >= BURST * max(usual, 1) and top[1] - usual >= BURST_MIN:
                out["bursts"].append((top[1], server, level, text, top[0], usual, dev))
    out["bursts"].sort(reverse=True)
    out["lines"] = db.execute("SELECT coalesce(sum(d.n), 0) FROM daily d JOIN templates t ON t.id=d.template WHERE t.server IN (%s) AND d.day>=? AND d.day<=?" % q,
                              servers + [d0, d1]).fetchone()[0]
    return out


BURST_CMD = 60          # s: commands of one sender this close together are one line of the report


def section(f, full=False):
    if not f["servers"]:
        return ""
    out = ["Logs of the servers %s: %d lines in the period." % (", ".join(sorted(f["servers"])), f["lines"])]
    cmds = f["commands"]
    out.append("Commands received by the servers: %d" % len(cmds))
    runs = []                                    # one sender's commands within a minute of each other: one line
    for c in cmds:
        if runs and c[2] == runs[-1][-1][2] and c[1] == runs[-1][-1][1] and c[0] - runs[-1][-1][0] <= BURST_CMD:
            runs[-1].append(c)
        else:
            runs.append([c])
    for run in runs[:None if full else 40]:
        t, server, sender, device, channel, value, kind = run[0]
        if len(run) < 3:
            for t, server, sender, device, channel, value, kind in run:
                out.append("  %s  %s%s = %s   (%s, from %s)" % (_when(t), device, channel, value, server, who(sender)))
            continue
        values = list(dict.fromkeys(str(c[5]) for c in run))
        names = list(dict.fromkeys(c[3] + c[4] for c in run))
        out.append("  %s-%s  %d commands%s: %s   (%s, from %s)" % (
            _when(t), time.strftime("%H:%M:%S", time.gmtime(run[-1][0])), len(run),
            " = " + values[0] if len(values) == 1 else "", ", ".join(names[:8]) + (" and %d more" % (len(names) - 8) if len(names) > 8 else ""),
            server, who(sender)))
    if len(runs) > 40 and not full:
        out.append("  ... and %d more." % (len(runs) - 40))
    if f["starts"]:
        out.append("Server starts: %d" % len(f["starts"]))
        for t, server, host in f["starts"][:20]:
            out.append("  %s  %s started on %s" % (_when(t), server, host))
    if f["new"]:
        out.append("Messages never written before: %d" % len(f["new"]))
        for first, server, level, text, n, dev in sorted(f["new"])[:20]:
            out.append("  %s  %s %s  %s   (%d times%s)" % (_when(first), server, level, text[:120], n, "; " + ", ".join(d for d, _ in dev) if dev else ""))
    if f["bursts"]:
        out.append("Messages far more frequent than usual: %d" % len(f["bursts"]))
        for n, server, level, text, day, usual, dev in f["bursts"][:15]:
            out.append("  %s  %s %s  %s   (%d times on %s, %d on a usual day%s)" % (
                day, server, level, text[:110], n, day, usual, "; " + ", ".join("%s %d" % d for d in dev) if dev else ""))
    return "\n".join(out) + "\n"


def report_section(data, task, now, days, full=False):
    if not (pathlib.Path(data) / "proclog.sqlite").exists():
        return ""
    return section(findings(open_db(data), task, now - days * 86400, now), full)


def main():
    p = argparse.ArgumentParser(prog="suai.proclog")
    p.add_argument("cmd", choices=("daily", "digest", "show"))
    p.add_argument("--data", default="/var/lib/suai")
    p.add_argument("--days", type=float, default=7)
    p.add_argument("--task", default="VACUUM")
    a = p.parse_args()
    db = open_db(a.data)
    if a.cmd == "daily":
        why = sync(a.data)
        if why:
            print("logs not copied: %s" % why)
    if a.cmd in ("daily", "digest"):
        print("%d lines read" % digest(db, a.data, log=print))
    else:
        print(report_section(a.data, a.task, time.time(), a.days, True), end="")


if __name__ == "__main__":
    main()
