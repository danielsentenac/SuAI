"""Units whose data come and go: the spells without data recorded by the status watch (gaps table of status.sqlite),
gathered per unit (a rack of the vacuum server, a UPS, a plant reading) and per task, for the weekly report and the pages.

A unit's channels usually drop together (a rack, a producer restart): their spells are merged, so one drop of a rack
counts once. Stations not installed yet (config/not_installed.txt) are left out.
"""
import html
import pathlib
import re
import sqlite3
import time

JOIN = 60            # s: spells of a unit closer than this are one drop
PERMANENT = 0.99     # missing for this fraction of the period: permanent, not intermittent

# frequency classes of the drops in the period, light to dark (one-hue ordinal ramp), and grey for permanent
CLASSES = ((1, 1, "1 drop", "#84b9f3"), (2, 3, "2-3 drops", "#338ced"), (4, 9, "4-9 drops", "#1b64be"),
           (10, None, "10 drops or more", "#0e3d7e"))
GREY = "#a3a3a3"

HVAC_CATEGORIES = ("Boiler", "Chilled water", "Air compressor", "Room", "Fuel")
POWER_CATEGORIES = ("Mains", "Board", "Grid", "Switch", "UPS")


def not_installed(path="config/not_installed.txt"):
    """Channel prefixes of the stations that are not installed yet (their channels never have data)."""
    p = pathlib.Path(path)
    return tuple(l.split("#")[0].strip() for l in p.read_text().splitlines() if l.split("#")[0].strip()) if p.exists() else ()


def unit_of(channel):
    """The unit a channel belongs to: the rack of a vacuum channel (VAC_<rack>_...), the UPS of an INF_ UPS channel,
    otherwise the channel itself (a plant reading)."""
    m = re.match(r"VAC_(LAB1500N_\d+|[A-Za-z0-9]+)_", channel)
    if m:
        return m.group(1)
    m = re.match(r"INF_(\w*?UPS\d*)_", channel)
    if m:
        return m.group(1)
    return channel


def task_of(channel, category):
    if channel.startswith(("VAC_PCOUNTER", "VAC_DELTAP")) or category == "Clean-room delta P":
        return "CLEAN ROOMS"
    if "_O2_" in channel or category == "O2 Sensor":
        return "O2 SENSORS"
    if category == "Tank":
        return "NITROGEN TANKS"
    if channel.startswith("INF_") and "UPS" in channel or category in POWER_CATEGORIES:
        return "POWER SUPPLIES (UPS)"
    if category in HVAC_CATEGORIES:
        return "AIR CONDITIONING (HVAC)"
    if channel.startswith("VAC_"):
        return "VACUUM"
    return None


def gaps(data, t0, t1):
    """([(channel, start, end or None, preexisting)] of the spells without data overlapping [t0, t1), time the watch started)."""
    p = pathlib.Path(data) / "status.sqlite"
    if not p.exists():
        return [], None
    con = sqlite3.connect("file:%s?mode=ro" % p, uri=True)
    try:
        row = con.execute("SELECT value FROM meta WHERE key='first_poll'").fetchone()
        return con.execute("SELECT channel, start, end, preexisting FROM gaps WHERE start < ? AND (end IS NULL OR end > ?)",
                           (t1, t0)).fetchall(), float(row[0]) if row else None
    except sqlite3.OperationalError:                       # a database from before the gaps were recorded
        return [], None
    finally:
        con.close()


def summarize(rows, categories, t0, t1, skip=(), first_poll=None):
    """{task: [unit rows]} from the spells. A unit row: unit, channels, drops, missing (s), longest (s), longest_start,
    ongoing (still missing at t1), permanent, known_from, colour. A unit is measured from when SuAI started watching it:
    the start of the watch, or the start of a spell already there when its rule came in (before, nothing is known).
    Rows sorted by drops (most first), the permanent ones last."""
    spells, known = {}, {}
    base = max(t0, first_poll or t0)
    for ch, start, end, pre in rows:
        if ch.startswith(skip) or ch not in categories:
            continue
        task = task_of(ch, categories[ch])
        if not task:
            continue
        key = (task, unit_of(ch))
        if pre:
            known[key] = max(min(known.get(key, start), start), base)
        spells.setdefault(key, []).append((start, end if end is not None else t1, ch))
    out = {}
    for (task, unit), sp in spells.items():
        k0 = known.get((task, unit), base)
        sp = sorted((max(s, k0), min(e, t1), ch) for s, e, ch in sp if min(e, t1) > max(s, k0))
        if not sp:
            continue
        merged = []
        for s, e, ch in sp:
            if merged and s <= merged[-1][1] + JOIN:
                merged[-1][1] = max(merged[-1][1], e)
            else:
                merged.append([s, e])
        missing = sum(e - s for s, e in merged)
        longest = max(merged, key=lambda m: m[1] - m[0])
        permanent = missing >= PERMANENT * (t1 - k0)
        n = len(merged)
        colour = GREY if permanent else next(c for lo, hi, _l, c in CLASSES if n >= lo and (hi is None or n <= hi))
        out.setdefault(task, []).append({
            "unit": unit, "channels": sorted({ch for _s, _e, ch in sp}), "drops": n, "missing": missing,
            "longest": longest[1] - longest[0], "longest_start": longest[0], "ongoing": merged[-1][1] >= t1 - 1,
            "permanent": permanent, "known_from": k0, "from_start": (task, unit) in known and longest[0] <= k0 + 1,
            "colour": colour})
    for task in out:
        out[task].sort(key=lambda r: (r["permanent"], -r["drops"], -r["missing"], r["unit"]))
    return out


def duration(s):
    s = int(round(s))
    if s < 60:
        return "%d s" % s
    if s < 3600:
        return "%d min" % (s // 60)
    if s < 86400:
        return "%d h %02d" % (s // 3600, s % 3600 // 60)
    return "%d d %d h" % (s // 86400, s % 86400 // 3600)


def legend():
    sw = '<span class="sw" style="background:%s"></span>%s'
    return '<p class="legend">%s %s</p>' % (" ".join(sw % (c, l) for _lo, _hi, l, c in CLASSES), sw % (GREY, "missing the whole period"))


CSS = ("<style>.unstable .sw{display:inline-block;width:12px;height:12px;border-radius:3px;margin:0 5px 0 12px;vertical-align:-1px}"
       ".unstable .legend .sw:first-child{margin-left:0}.unstable td.n{text-align:right;font-variant-numeric:tabular-nums}"
       ".unstable td .sw{margin-left:0}.unstable td.ch{white-space:normal;overflow-wrap:anywhere;min-width:260px;max-width:360px}"
       ".unstable td.lg{white-space:normal;min-width:180px;max-width:280px}.unstable td.dr{white-space:normal;max-width:150px}</style>")


def card(units, t0, t1, skipped=(), title="Unstable units"):
    """HTML card of a task: one row per unit with data gaps in the period, coloured by the number of drops."""
    esc = html.escape
    day = lambda t: time.strftime("%d %b %H:%M", time.gmtime(t))
    head = '<section class="card unstable" id="unstable">%s<h2>%s, %s to %s</h2>' % (
        CSS, title, time.strftime("%d %b", time.gmtime(t0)), time.strftime("%d %b %Y", time.gmtime(t1)))
    note = ('<p class="small">Spells without data recorded by the status watch, however short; the channels of a unit that '
            'drop together count as one drop. Not installed, left out: %s.</p>' % ", ".join(skipped)) if skipped else \
           '<p class="small">Spells without data recorded by the status watch, however short; the channels of a unit that drop together count as one drop.</p>'
    if not units:
        return head + "<p>No data gaps in the period.</p>" + note + "</section>\n"
    rows = []
    for u in units:
        ch = u["channels"]
        names = '<span title="%s">%s</span>' % (esc(", ".join(ch)), esc(", ".join(ch[:2])) + (
            " and %d more" % (len(ch) - 2) if len(ch) > 2 else ""))
        watched = "since SuAI watches it, %s UTC" % day(u["known_from"])
        if u["permanent"]:
            what, longest = "missing all the period", watched if u["known_from"] > t0 + 60 else "&ndash;"
        else:
            what = "%d drop%s" % (u["drops"], "" if u["drops"] == 1 else "s")
            longest = "%s (%s UTC)%s" % (duration(u["longest"]), day(u["longest_start"]), ", still missing" if u["ongoing"] else
                                         ", missing when the watch began" if u["from_start"] else "")
        avail = 100 * (1 - u["missing"] / (t1 - u["known_from"]))
        rows.append('<tr><td><span class="sw" style="background:%s"></span><b>%s</b></td><td class="dr">%s</td><td class="n">%s</td>'
                    '<td class="n">%s</td><td class="lg">%s</td><td class="small ch">%s</td></tr>' % (
                        u["colour"], esc(u["unit"]), what, duration(u["missing"]),
                        "&gt; 99.9 %" if 99.9 < avail < 100 else "%.1f %%" % avail, longest, names))
    return (head + legend() + '<table class="list"><tr><th>Unit</th><th>Drops</th><th>Missing</th><th>Available</th>'
            '<th>Longest</th><th>Channels</th></tr>%s</table>' % "".join(rows) + note + "</section>\n")
