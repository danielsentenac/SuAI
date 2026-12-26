"""The DMS conditions that SuAI only recorded (pumps, valves, cryotraps, pressures, compressed air of the tubes), by mail.

The conditions are those of the DMS copy (suai.dms) that send a mail there and are not shelved, on the channels of the
status rules of CATEGORIES. A condition counts once it has been false for half the delay of the DMS, so SuAI speaks
first; an upper limit on a gauge pressure counts from half its value (status.PRESSURE_MARGIN), as in the status rules; a peak
of a residual gas analyser counts only above its DMS limit.
A new break is mailed at once, MAX_A_DAY mails a day at most and GAP apart; what breaks after that comes in the mail of
the next morning (the day turns at MORNING, time of Rome). Until 25 Dec 2026 only the first break of a day was mailed at
once: on 15 Dec the RGA peaks of the BS tower would have been told the morning after, behind the DMS. A break told is not told again until it has been away for REARM; those still
there are recalled in one list when a mail goes out for something new.
"""
import pathlib
import sqlite3
import time

CATEGORIES = ("TurboPower", "TurboSpeed", "TurboBox", "Valve", "Cryotrap", "Pressure", "Tank", "Compress Air",
              "Pump state", "Temperature", "Clean-room air")
MAX_A_DAY = 3           # mails a day
GAP = 900               # s between two of them: what follows a first failure comes in one mail
MORNING = 7             # h, time of Rome: what waited is mailed then
REARM = 86400           # s back within the limits before the same condition is new again
JOIN = 60               # s: others out for this long come in the mail of the first
SAVE = 300              # s between two writes of a break that lasts


def followed(channel, category):
    """The conditions watched here on a channel: [limit of suai.dms]."""
    from . import dms
    if category not in CATEGORIES or channel.endswith("_LN2_LEVEL"):          # the tank levels have their own mail
        return []
    return [l for l in dms.limits(channel) if l["mail_s"] and not l["shelved"] and l["flag"] not in dms.SANITY]


def conditions(rules):
    """{key: dict(channel, category, lo, hi, eq, after, text)} of every condition watched."""
    from .status import pressure_margin
    out = {}
    for r in rules:
        for l in followed(r["channel"], r["category"]):
            hi = l["hi"]
            if hi is not None and r["category"] == "Pressure":
                hi *= pressure_margin(l["channel"])
            ok = ("%g" % l["eq"] if l["eq"] is not None else "%g to %g" % (l["lo"], l["hi"]) if None not in (l["lo"], l["hi"])
                  else "above %g" % l["lo"] if l["lo"] is not None else "below %g" % l["hi"])
            key = l["channel"] + " " + ok
            if key not in out or l["mail_s"] / 2 < out[key]["after"]:
                out[key] = dict(channel=l["channel"], category=r["category"], lo=l["lo"], hi=hi, eq=l["eq"],
                                after=l["mail_s"] / 2, text=ok, flag=l["flag"])
    return out


def broken(c, value):
    """True when the condition is false, None without a valid reading."""
    from . import status
    if status.breaks("data", value) is None:
        return None
    x = status._num(value)
    if c["eq"] is not None:
        return x != c["eq"]
    return (c["lo"] is not None and x <= c["lo"]) or (c["hi"] is not None and x >= c["hi"])


class Watch:
    def __init__(self, path):
        self.db = sqlite3.connect(str(path), timeout=30)
        self.db.execute("CREATE TABLE IF NOT EXISTS breaks(key TEXT PRIMARY KEY, start REAL, seen REAL, value TEXT, told REAL)")
        self.db.execute("CREATE TABLE IF NOT EXISTS mails(t REAL, day TEXT)")
        self.db.commit()
        self.first = None                          # first reading: a break already there started before it
        self.since, self.saved = {}, {}            # key -> start of the break going on, last write

    def update(self, now, conds, values):
        """Follow the conditions at this reading. Returns {key: (start, value)} of the breaks going on."""
        from . import status
        self.first = now if self.first is None else self.first
        for k in [k for k in self.since if k not in conds]:                   # shelved, removed or changed in the DMS
            del self.since[k]
        self.db.executemany("DELETE FROM breaks WHERE key=? AND told IS NULL",
                            [(k,) for k, in self.db.execute("SELECT key FROM breaks WHERE told IS NULL").fetchall() if k not in conds])
        for k, c in conds.items():
            v = values.get(c["channel"])
            b = broken(c, v)
            if b and c["category"] == "TurboSpeed" and status.standby_speed(c["channel"], v, c["lo"], values):
                b = False                                                     # a pump put in standby turns slower on purpose
            if b and status.not_measuring(c["channel"], values, now):
                b = False                                                     # an analyser reading negative peaks does not measure
            if not b:                                                         # within limits, or no reading (its own mail)
                self.since.pop(k, None)
                self.saved.pop(k, None)
                continue
            self.since.setdefault(k, now)
            if now - self.since[k] < min(c["after"], JOIN) or now - self.saved.get(k, 0) < SAVE:
                continue
            row = self.db.execute("SELECT seen, told FROM breaks WHERE key=?", (k,)).fetchone()
            fresh = row is None or (row[1] is not None and now - row[0] > REARM)
            if fresh and now - self.since[k] < c["after"]:
                continue                                                      # not long enough yet: only joins a mail
            if fresh:
                self.db.execute("INSERT OR REPLACE INTO breaks VALUES (?,?,?,?,NULL)", (k, self.since[k], now, str(v)))
            else:
                self.db.execute("UPDATE breaks SET seen=?, value=? WHERE key=?", (now, str(v), k))
            self.saved[k] = now
        self.db.commit()
        return self.since

    def due(self, now, conds, values):
        """(new breaks, those told before and still there) as [(key, start, value, still out)], or None."""
        from . import people
        new = self.db.execute("SELECT key, start, value FROM breaks WHERE told IS NULL ORDER BY key").fetchall()
        n, last = self.db.execute("SELECT count(*), max(t) FROM mails WHERE day=?", (people.period_of(now - MORNING * 3600, "day"),)).fetchone()
        if not new or n >= MAX_A_DAY or (last is not None and now - last < GAP):
            return None
        have = {k for k, _, _ in new}
        known = {k: s for k, s in self.db.execute("SELECT key, start FROM breaks WHERE told IS NOT NULL AND seen > ?", (now - REARM,))}
        live = lambda k: values.get(conds[k]["channel"])
        join = [(k, s, None) for k, s in self.since.items() if k not in have and k not in known and now - s >= JOIN]
        out = [(k, s, live(k) if k in self.since else v, k in self.since) for k, s, v in sorted(new + join)]
        return out, [(k, known[k], live(k), True) for k in sorted(known) if k in self.since]

    def told(self, now, new):
        from . import people
        for k, s, v, _ in new:
            self.db.execute("INSERT OR REPLACE INTO breaks VALUES (?,?,?,?,?)", (k, s, now, str(v), now))
        self.db.execute("INSERT INTO mails VALUES (?,?)", (now, people.period_of(now - MORNING * 3600, "day")))
        self.db.commit()


def short(channel):
    return channel[4:] if channel.startswith("VAC_") else channel


def mail(new, known, conds, first=None):
    """Subject and text. first: when the watch started; a break that starts then was there before."""
    from .status import PRESSURE_MARGIN, pressure_margin
    when = lambda t: time.strftime("%d %b %H:%M", time.gmtime(t))
    names = list(dict.fromkeys(short(conds[k]["channel"]) for k, _, _, _ in new))
    lines = ["Outside the limits of the DMS (the operators' monitoring), %d new:" % len(new), ""]
    for cat in dict.fromkeys(conds[k]["category"] for k, _, _, _ in new):
        lines.append(cat)
        for k, start, v, still in new:
            c = conds[k]
            if c["category"] == cat:
                early = c["category"] == "Pressure" and c["hi"] is not None and pressure_margin(c["channel"]) != 1
                want = "OK when %s%s" % (c["text"], ", told from %g" % c["hi"] if early else "")      # the limit, then SuAI's earlier one
                lines.append("  %-32s = %-10s DMS: %-24s since %s%s UTC%s" % (short(c["channel"]), v, want, "before " if start == first else "", when(start), "" if still else "; back within the limit now"))
    if any(conds[k]["category"] == "Pressure" and pressure_margin(conds[k]["channel"]) != 1 for k, _, _, _ in new):
        lines += ["", "A gauge pressure is told from %g x the DMS limit, to warn before the DMS; the peak of a gas analyser only above its limit." % PRESSURE_MARGIN]
    if known:
        lines += ["", "Still out, told before: " + ", ".join("%s = %s" % (short(conds[k]["channel"]), v) for k, _, v, _ in known) + "."]
    lines += ["", "Conditions shelved in the DMS are left out (read every 5 min). At most %d such mails a day; what breaks after" % MAX_A_DAY,
              "them comes tomorrow morning. A stop decided by the operators is listed too: SuAI does not know the reason."]
    return "[SuAI] DMS limits: %s%s" % (", ".join(names[:4]), " and %d more" % (len(names) - 4) if len(names) > 4 else ""), "\n".join(lines) + "\n"
