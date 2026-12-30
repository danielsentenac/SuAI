#!/usr/bin/env python3
"""Build the SuAI web site: a landing page, one page per task, and the history of the reports.

    python3 tools/build_site.py --data /var/lib/suai --out /var/lib/suai/site

The folder written is plain files with relative links, so it can be served from any address by a web server
(or opened from disk). Layout:
    index.html                     landing page: tasks, then the history by weekly and monthly reports
    tasks/<name>/index.html        the page of a task (drawn by tools/site_plans.py from the supervisor's data)
    reports/weekly/<day>.html      one page per weekly report, <day> = last day of its period
    reports/monthly/<day>.html     one page per monthly report
    reports/<kind>/<day>.txt       the same report as plain text, as it was mailed
    reports/<kind>/<day>/          the report in figures: the task pages as they were at the end of its period
Pages that are not drawn from the data here (reports/<name>/index.html made by hand) are copied when present.
"""
import argparse
import html
import json
import pathlib
import re
import subprocess
import sys
import tempfile
import time

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tools"))
import site_plans  # noqa: E402
from suai import alertlog, logbuffer, logdraft, reportdb, site  # noqa: E402

esc = html.escape
# name, title, what it shows, how it is made: ("plan", site_plans name, archive folder or None) or ("copy", folder under reports/[, script under tools/ that redraws the copy for the period: --out --end --end-time --days])
TASKS = (
    ("vacuum", "Vacuum", "Buildings and tunnels: gauges, valves, pumps, residual gas analysers, leaks.", ("plan", "vacuum", "data/trend/link")),
    ("cleanrooms", "Clean rooms", "Central Building clean rooms and the particle counters of every building.", ("copy", "cb_cleanrooms", "cb_plan_svg.py")),
    ("safety", "O2 sensors and nitrogen tanks", "Oxygen-deficiency sensors by building, tank levels and refills.", ("plan", "safety", None)),
    ("power", "Power supplies (UPS)", "Every UPS on the site: mains, battery charge, alarms.", ("plan", "power", None)),
    ("hvac", "Air conditioning (HVAC)", "Regulation loops of the buildings and laboratories.", ("plan", "hvac", "data/trend/hvac")),
    ("architecture", "How SuAI works", "Data flow, how each task is treated, how to add one.", ("copy", "architecture")),
)
# the report chapters whose mailed alerts each task page shows
ALERT_TASKS = {"vacuum": ("VACUUM",), "cleanrooms": ("CLEAN ROOMS",), "safety": ("O2 SENSORS", "NITROGEN TANKS"),
               "power": ("POWER SUPPLIES (UPS)",), "hvac": ("AIR CONDITIONING (HVAC)",)}
EXTRA_CSS = """
nav.top { font-size:13.5px; color:var(--muted); } nav.top a { margin-right:14px; }
.tasks { display:grid; grid-template-columns:repeat(auto-fit,minmax(250px,1fr)); gap:14px; }
.tasks a { display:block; text-decoration:none; background:var(--panel); border:1px solid var(--line); border-radius:6px; padding:14px 16px; }
.tasks a:hover { border-color:var(--ink); } .tasks b { font:600 17px/1.2 var(--display); display:block; margin-bottom:4px; }
.tasks span { color:var(--muted); font-size:13.5px; display:block; } .tasks .when { font:12px var(--mono); margin-top:8px; }
table.list td { white-space:normal; } table.list td.d { white-space:nowrap; font-variant-numeric:tabular-nums; }
pre.report { margin:0; font:12.5px/1.45 var(--mono); white-space:pre; overflow-x:auto; } pre.wrap { white-space:pre-wrap; max-width:110ch; } .when { color:var(--muted); font-size:12.5px; }
.flag:first-child { margin-left:0; }
.flag { font:600 11px var(--body); text-transform:uppercase; letter-spacing:.04em; border:1.5px solid; border-radius:3px; padding:1px 5px; color:var(--crit); margin-left:6px; white-space:nowrap; }
.flag.note { color:var(--note); }
"""


def stamp(t, fmt="%d %b %Y %H:%M UTC"):
    return time.strftime(fmt, time.gmtime(t))


HOME_SVG = ('<svg viewBox="0 0 24 24" width="22" height="22" aria-hidden="true"><path fill="currentColor" '
            'd="M12 3 2 12h3v8h5v-5h4v5h5v-8h3z"/></svg>')
ICON_CSS = """
a.gear { position:absolute; top:18px; right:24px; display:flex; align-items:center; gap:6px; color:var(--muted); text-decoration:none; font-size:13.5px; }
a.gear:hover { color:inherit; } main { position:relative; }
a.gear svg { display:inline-block !important; width:22px !important; min-width:0 !important; height:22px !important; flex:none; color:inherit !important; }
"""


def with_home(page, up=""):
    """A house at the top right of a page, to the landing page (up: path from the page to the site folder)."""
    link = '<a class="gear" href="%sindex.html" title="SuAI: Tasks and History" aria-label="Landing page">%s<span>SuAI</span></a>' % (up, HOME_SVG)
    if 'class="gear"' in page:
        return page if "a.gear svg" in page else page.replace("</style>", ICON_CSS + "</style>", 1)
    return page.replace("</style>", ICON_CSS + "</style>", 1).replace("<main>", "<main>\n" + link, 1)


def shell(title, lead, body, up, home=True):
    """A page in the style of the task pages, with a link back to the landing page (and a house at the top right)."""
    nav = '<nav class="top"><a href="%sindex.html">SuAI: Tasks and History</a></nav>' % up if up else ""
    page = site_plans.page(title, lead, body).replace("</style>", EXTRA_CSS + "</style>", 1).replace("<main>", "<main>\n" + nav, 1)
    return with_home(page, up) if home else page


def task_pages(out, data, now, days=7, back="SuAI: Tasks and History", skip=()):
    """Write the task pages under out/tasks for the period ending at now; returns {name: time of the page,
    or None when there is none}. back = text of the link to out/index.html put at the top of each page."""
    made = {}
    for name, title, what, how in TASKS:
        if name in skip:
            continue
        dest = out / "tasks" / name / "index.html"
        dest.parent.mkdir(parents=True, exist_ok=True)
        if how[0] == "plan":
            cmd = [sys.executable, str(ROOT / "tools" / "site_plans.py"), how[1], "--data", str(data), "--now", repr(now), "--days", repr(days), "--out", str(dest) + ".new"]
            if how[2] and (ROOT / how[2]).is_dir():
                cmd += ["--archive", str(ROOT / how[2])]
            done = subprocess.run(cmd, capture_output=True, text=True)
            fresh = pathlib.Path(str(dest) + ".new")
            if done.returncode == 0 and fresh.exists():
                text = fresh.read_text()
                fresh.unlink()
            else:                                               # keep the page of the last good run
                print("page %s NOT REDRAWN: %s" % (name, (done.stderr or "").strip().splitlines()[-1:] or "no output"))
                FAILED.add(name)
                fresh.unlink(missing_ok=True)
                made[name] = dest.stat().st_mtime if dest.exists() else None
                continue
            when = now
        else:
            src = ROOT / "reports" / how[1] / "index.html"
            if not src.exists():
                made[name] = dest.stat().st_mtime if dest.exists() else None
                continue
            text, when = src.read_text(), src.stat().st_mtime
            if len(how) > 2:                                    # a script redraws the page for the period ending at now
                fresh = pathlib.Path(str(dest) + ".new")
                fresh.write_text(text)
                cmd = [sys.executable, str(ROOT / "tools" / how[2]), "--data", str(data), "--out", str(fresh),
                       "--end", time.strftime("%Y-%m-%d", time.gmtime(now)), "--end-time", repr(now), "--days", "%d" % round(days)]
                done = subprocess.run(cmd, capture_output=True, text=True, cwd=str(ROOT))
                if done.returncode == 0:
                    text, when = fresh.read_text(), now
                else:                                           # the copy as it is
                    print("page %s NOT REDRAWN: %s" % (name, (done.stderr or "").strip().splitlines()[-1:] or "no output"))
                    FAILED.add(name)
                fresh.unlink(missing_ok=True)
        nav = '<nav class="top" style="font-size:13.5px"><a href="../../index.html">%s</a></nav>' % esc(back)
        text = with_alerts(text, alerts_card(data, name, now - days * 86400, now))
        text = with_drafts(text, unstable_card(data, name, now - days * 86400, now))
        dest.write_text(with_home(text.replace("<main>", "<main>\n" + nav, 1), "../../"))
        made[name] = when
    return made


def present_state(data, rows):
    """{index of the row: HTML of what is the state now}, for the alerts of rows [(t, subject, status)].
    A status-watch alert is tied to the events it announced (the mailed table, same second, same task), or else to the
    channels and units named in its subject; the servlet alerts to the next one. Other alerts (pressure watch, ...) are
    one-off items: no state."""
    import sqlite3
    from suai import instability
    out, ev = {}, []
    p = pathlib.Path(data) / "status.sqlite"
    if p.exists():
        con = sqlite3.connect("file:%s?mode=ro" % p, uri=True)
        try:
            ev = con.execute("SELECT e.id, e.channel, e.category, e.label, e.start, e.end, m.t FROM events e "
                             "LEFT JOIN mailed m ON m.event_id = e.id").fetchall()
        except sqlite3.OperationalError:
            ev = []
        finally:
            con.close()
    per = {}                                                       # the events of each channel, oldest first
    for e in sorted(ev, key=lambda e: e[4]):
        per.setdefault(e[1], []).append(e)

    def at(c, t):
        """The event of channel c the alert of time t speaks of: the last one begun by then (a unit that failed again
        later is another event, with its own alert)."""
        return next((e for e in reversed(per.get(c, [])) if e[4] <= t + 5), None)
    for i, (t, subject, _st) in enumerate(rows):
        s = subject.replace("[SuAI] ", "", 1)
        if s.startswith("Channel servlet frozen"):
            back = next((u for u, sub, _ in rows[i + 1:] if "Channel servlet back" in sub), None)
            out[i] = "back since %s UTC" % stamp(back, "%d %b %H:%M") if back else "<b>frozen</b>"
            continue
        if s.startswith("Channel servlet back"):
            out[i] = "running"
            continue
        task = alertlog.task_of(subject)
        told = {e[1]: e for e in ev if e[6] is not None and abs(e[6] - t) <= 5 and instability.task_of(e[1], e[2]) == task}
        chans = set(told)
        if not chans:                                              # named in the subject: a channel, or a unit (CB_UPS1)
            words = set(re.findall(r"[A-Z][A-Z0-9_]{3,}", s))
            chans = {c for c in per if c in words or any(c.startswith("INF_%s_" % w) for w in words)}
            chans = {c for c in chans if at(c, t)}
            com = {c for c in chans if c.endswith(("COM_ST", "COMST", "RackStatus"))}
            if com and "communicat" in s:                          # a unit that does not answer: its link, not its values
                chans = com
        if not chans:
            continue
        told = {c: told.get(c) or at(c, t) for c in chans}
        still = sorted(c for c in chans if told[c][5] is None)
        if not still:
            out[i] = "over since %s UTC" % stamp(max(told[c][5] for c in chans), "%d %b %H:%M")
        elif len(still) == len(chans):
            out[i] = "<b>still present</b>" + (" (all %d)" % len(chans) if len(chans) > 1 else "")
        else:
            out[i] = "<b>still present</b>: %s; %d over" % (esc(", ".join(still)), len(chans) - len(still))
    return out


def alerts_card(data, name, t0, now):
    """The alerts of the task mailed in [t0, now), as a card; '' for a page that is not a task."""
    if name not in ALERT_TASKS:
        return ""
    first, rows = alertlog.for_tasks(data, t0, now, ALERT_TASKS[name])
    state = present_state(data, rows)
    body = '<tr><th>Sent</th><th>Alert</th><th>Now (%s UTC)</th></tr>' % stamp(now, "%d %b %H:%M") + "".join(
        '<tr><td class="d">%s UTC</td><td>%s%s</td><td>%s</td></tr>' % (
        stamp(t, "%d %b %H:%M"), site.linked(esc(subject.replace("[SuAI] ", "", 1))),
        "" if status.startswith("sent") else ' <span class="small">(%s)</span>' % esc(status) if status.startswith(("not resent", "kept"))
        else ' <b>NOT DELIVERED</b> (%s)' % esc(status), state.get(i, "&ndash;")) for i, (t, subject, status) in enumerate(rows))
    note = ('<p class="small">Alerts are kept since %s; earlier ones are not listed.</p>' % stamp(first)) if first > t0 else ""
    note += '<p class="small">What sends a mail for this task, and its thresholds: <a href="../../email_rules.html#%s">Email rules</a>.</p>' % (
        {"vacuum": "vacuum", "cleanrooms": "cleanrooms", "safety": "safety", "power": "power", "hvac": "hvac"}.get(name, ""))
    wrap = "<style>#alerts table.list td{white-space:normal;overflow-wrap:anywhere} #alerts table.list td.d{white-space:nowrap}</style>"
    return wrap + '<section class="card" id="alerts"><h2>Alerts sent by mail, %s to %s</h2>%s%s</section>\n' % (
        stamp(t0, "%d %b"), stamp(now, "%d %b %Y"),
        '<div style="overflow-x:auto"><table class="list">%s</table></div>' % body if rows else "<p>None.</p>", note)


def unstable_card(data, name, t0, now):
    """The units of the task whose data came and went in [t0, now), coloured by how often; '' for a page that is not a task."""
    if name not in ALERT_TASKS:
        return ""
    from suai import instability, statuswatch
    cats = {r["channel"]: r["category"] for r in statuswatch.load_rules(str(ROOT / "config" / "status_rules.csv"))}
    skip = instability.not_installed(str(ROOT / "config" / "not_installed.txt"))
    rows, first_poll = instability.gaps(data, t0, now)
    common = instability.common_outages(rows, cats, t0, now, skip)
    by_task = instability.summarize(rows, cats, t0, now, skip, first_poll, common)
    units = [u for t in ALERT_TASKS[name] for u in by_task.get(t, [])]
    shown = sorted(p[len("VAC_"):].rstrip("_") for p in skip if p.startswith("VAC_")) if name == "vacuum" else ()
    return instability.card(units, t0, now, shown, "Unstable units: data that came and went", common)


def draft_card(d):
    """A logbook entry ready to publish (suai.logdraft): suggested section, title, text, earlier entries; a copy button."""
    when = lambda t: time.strftime("%d %b %Y", time.gmtime(t))
    rel = "".join('<li><a href="%s" target="_blank" rel="noopener">#%d</a> %s, %s: %s</li>' % (
        logbuffer.URL % e["id"], e["id"], when(e["t"]), esc(e["author"]), esc(e["title"])) for e in d["related"])
    body = site.linked(esc(d["body"]))
    full = "Title: %s\n\n%s" % (d["title"], logdraft.plain(d))
    by = ("Written by the language model %s of the supervisor computer from the chapter of this task; " % esc(d["model"])) if d["model"] else \
         "The findings of the chapter, as they are (no language model was available); "
    return ('<section class="card logdraft"><h2>Logbook entry, ready to publish: %s</h2>'
            '<p class="small">Section: <b>%s</b>. %sto be read and corrected before posting.</p>'
            '<p><b>%s</b></p><pre class="report" style="white-space:pre-wrap;overflow-wrap:anywhere;margin:0">%s</pre>%s'
            '<p><button type="button" onclick="navigator.clipboard.writeText(this.nextElementSibling.textContent);this.textContent=\'Copied\'">Copy the entry</button>'
            '<textarea hidden>%s</textarea></p></section>\n') % (
        esc(d["task"].capitalize().replace("(ups)", "(UPS)").replace("(hvac)", "(HVAC)")), esc(d["section"]), by, esc(d["title"]), body,
        ("<p>Related entries of the last year:</p><ul>%s</ul>" % rel) if rel else "", esc(full))


def with_drafts(text, cards):
    """The drafts go last, just before the end of the page."""
    return text.replace("</main>", cards + "</main>", 1) if cards else text


def with_alerts(text, card):
    """Put the card after the major site event banner when there is one, else right after the page header."""
    if not card:
        return text
    m = re.search(r'<section class="card major">.*?</section>', text, flags=re.S)
    if m:
        return text[:m.end()] + "\n" + card + text[m.end():]
    return text.replace("</header>", "</header>\n" + card, 1)


def linkify(text):
    """Escaped report text with logbook numbers and addresses turned into links, and an anchor on each task."""
    t = site.linked(esc(text))
    t = re.sub(r"(?<![\"'>])(https?://[^\s<]+)", r'<a href="\1" target="_blank" rel="noopener">\1</a>', t)
    return re.sub(r"^(TASK (\d+): .*)$", r'<span id="task-\2"></span><b>\1</b>', t, flags=re.M)


def period(r):
    return "%s to %s" % (stamp(r["t0"], "%d %b"), stamp(r["t1"], "%d %b %Y"))


FAILED = set()                                                  # pages that could not be redrawn in this run
DOCS = ("architecture",)                                        # pages shown under Documentation, not as a task


def cards(made, prefix="", only=None):
    out = ""
    for name, title, what, how in TASKS:
        when = made.get(name)
        if when is not None and (name in DOCS) == (only == "docs"):
            out += '<a href="%stasks/%s/index.html"><b>%s</b><span>%s</span><span class="when">%s %s</span></a>' % (
                prefix, name, esc(title), esc(what), "state on" if how[0] == "plan" or len(how) > 2 else "written on",   # a copy redrawn with the data shows a state too
                stamp(when, "%d %b %Y %H:%M UTC") + (" (could not be redrawn since)" if name in FAILED else ""))
    return out


def visual_report(out, data, r):
    """The report in figures: the task pages as they were at the end of its period, kept as drawn then."""
    folder = out / "reports" / r["kind"] / r["day"]
    days = (r["t1"] - r["t0"]) / 86400
    title = "%s report, %s" % (r["kind"].capitalize(), period(r))
    if (folder / "index.html").exists():                        # drawn once: only the house is added, if missing
        for page in [folder / "index.html"] + sorted(folder.glob("tasks/*/index.html")):
            up = "../../../" if page.parent == folder else "../../../../../"
            text = page.read_text()
            if 'class="gear"' not in text or "a.gear svg" not in text:
                page.write_text(with_home(text, up))
    if not (folder / "index.html").exists():                    # drawn once: the history does not change afterwards
        made = task_pages(folder, data, r["t1"], days, back=title, skip=("architecture",))
        drafts = logdraft.stored(data, r["kind"], r["day"])
        for name, tasks in ALERT_TASKS.items():                 # last section of each task page: the logbook drafts
            page = folder / "tasks" / name / "index.html"
            entries = "".join(draft_card(drafts[t]) for t in tasks if t in drafts)
            if entries and page.exists():
                page.write_text(with_drafts(page.read_text(), entries))
        lead = ("%s, in figures: each page shows the state at the end of the period, %s, and the anomalies of the period. "
                "<a href=\"../%s.html\">The same report as text</a>." % (title, stamp(r["t1"]), r["day"]))
        body = '<section><h2>Pages of this report</h2><div class="tasks">%s</div></section>' % cards(made)
        (folder / "index.html").write_text(shell("SuAI " + title[0].lower() + title[1:], lead, body, "../../../"))


def page_curves(text, chapters):
    """The curves of a task page, by report chapter: {chapter: [figure]}, and the page's count of those not drawn."""
    m = re.search(r'<section id="curves">(.*?)</section>', text, flags=re.S)
    if not m:
        return {}, 0
    out = {}
    for fig, chapter in re.findall(r'(<figure(?: data-chapter="([^"]*)")?>.*?</figure>)', m.group(1), flags=re.S):
        out.setdefault(html.unescape(chapter) or chapters[0], []).append(fig)
    more = re.search(r"(\d+) more anomal", m.group(1))
    return out, int(more.group(1)) if more else 0


def report_curves(out, data, r, fresh):
    """The curves of a report, by chapter: {"figures": {chapter: [figure]}, "more": {chapter: count not drawn}}. Drawn once
    and kept next to the report in figures (curves.json), as the history does not change afterwards. They are the curves
    of its task pages (the anomalies of the period that are about a reading) and those of site_plans.report_figures.
    fresh: the task pages of the report were drawn in this run; if not they date from before the curves and are drawn
    again for the period, aside, to take their curves."""
    folder = out / "reports" / r["kind"] / r["day"]
    keep = folder / "curves.json"
    if keep.exists():
        return json.loads(keep.read_text())
    got = {"figures": {}, "more": {}}
    with tempfile.TemporaryDirectory() as tmp:
        pages = folder
        if not fresh:
            pages = pathlib.Path(tmp)
            task_pages(pages, data, r["t1"], (r["t1"] - r["t0"]) / 86400, skip=("architecture",))
        for name, chapters in ALERT_TASKS.items():
            page = pages / "tasks" / name / "index.html"
            if page.exists():
                figs, more = page_curves(page.read_text(), chapters)
                for chapter, mine in figs.items():
                    got["figures"].setdefault(chapter, []).extend(mine)
                if more:
                    got["more"][chapters[0]] = more
    try:
        for chapter, mine in site_plans.report_figures(data, r["t0"], r["t1"]).items():
            shown = " ".join(got["figures"].get(chapter, []))
            got["figures"].setdefault(chapter, []).extend(f for f in mine if (re.search(r"<code>([^<]+)</code>", f) or [None, "?"])[1] not in shown)
    except Exception as e:                                      # the report is published without them
        print("report curves of %s %s: %s" % (r["kind"], r["day"], e))
    if folder.exists():
        keep.write_text(json.dumps(got))
    return got


def with_curves(text, curves):
    """The report text (already HTML, inside one <pre>) with the curves of each chapter under its heading."""
    def block(m):
        chapter = html.unescape(m.group(1))
        figs = curves["figures"].get(chapter)
        if not figs:
            return m.group(0)
        more = curves["more"].get(chapter)
        note = ("In curves: what this chapter says of the period that is about a reading. The line is the mean, the band the lowest and the highest reading; the shaded stretch "
                "is what the curve is about; a red dashed line is a limit, a grey dotted one the usual level. Times in UTC.%s" % (
                    " %d more anomal%s of this chapter %s not drawn." % (more, "y" if more == 1 else "ies", "is" if more == 1 else "are") if more else ""))
        return '%s</pre><div class="pair" style="margin:14px 0 6px">%s</div><p class="small" style="margin:0 0 14px;max-width:92ch">%s</p><pre class="report">' % (
            m.group(0), "".join(figs), note)
    return re.sub(r'<span id="task-\d+"></span><b>TASK \d+: ([^<\n]*)</b>\n=+\n', block, text)


def report_pages(out, con, data):
    all_rows = reportdb.rows(con)
    for r in all_rows:
        folder = out / "reports" / r["kind"]
        folder.mkdir(parents=True, exist_ok=True)
        fresh = not (folder / r["day"] / "index.html").exists()
        visual_report(out, data, r)
        curves = report_curves(out, data, r, fresh)
        (folder / (r["day"] + ".txt")).write_text("\ufeff" + r["body"])     # the mark lets a browser read it as UTF-8
        chapters = re.findall(r"^TASK (\d+): (.*)$", r["body"], flags=re.M)
        toc = " ".join('<a href="#task-%s">%s. %s</a>' % (n, n, esc(re.sub(r"\((\w+)\)", lambda m: "(%s)" % m.group(1).upper(), t.capitalize()))) for n, t in chapters)
        lead = "%s report, %s. %s <a href=\"%s/index.html\">The same report in figures</a>. <a href=\"%s.txt\">Plain text file</a>." % (
            r["kind"].capitalize(), period(r),
            "Sent by mail on %s." % stamp(r["created"]) if r["mailed"] else "Stored on %s, not mailed." % stamp(r["created"]), r["day"], r["day"])
        body = ('<nav class="top">%s</nav>' % toc if toc else "") + '<figure><pre class="report">%s</pre></figure>' % with_curves(linkify(r["body"]), curves)
        (folder / (r["day"] + ".html")).write_text(shell("SuAI %s report, %s" % (r["kind"], period(r)), lead, body, "../../"))
    return all_rows


def history(rows, kind, empty):
    mine = [r for r in rows if r["kind"] == kind]
    if not mine:
        return '<p class="small">%s</p>' % empty
    out = '<div style="overflow-x:auto"><table class="list"><thead><tr><th>Period</th><th>In figures</th><th>As text</th><th></th></tr></thead><tbody>'
    for r in mine:
        flags = ""
        if "MAJOR SITE EVENT" in r["body"]:
            flags += '<span class="flag">major site event</span>'
        if "WARNING:" in r["body"]:
            flags += '<span class="flag">warning</span>'
        if not r["mailed"]:
            flags += '<span class="flag note">not mailed</span>'
        out += '<tr><td class="d">%s</td><td class="d"><a href="reports/%s/%s/index.html">pages</a></td><td class="d"><a href="reports/%s/%s.html">text</a></td><td>%s</td></tr>' % (
            period(r), kind, r["day"], kind, r["day"], flags)
    return out + "</tbody></table></div>"


TEACH_JS = """<script>
(function () {
  var who = document.getElementById("who");
  var mine = localStorage.getItem("suai-who") || "";
  if (Array.prototype.some.call(who.options, function (o) { return o.value === mine; })) { who.value = mine; }
  who.addEventListener("change", function () { localStorage.setItem("suai-who", who.value.trim()); });
  document.querySelectorAll("form.know").forEach(function (f) {
    f.addEventListener("submit", function (e) {
      if (!who.value.trim()) { e.preventDefault(); who.focus(); who.reportValidity(); return; }
      f.querySelector("input[name=who]").value = who.value.trim();
      var b = e.submitter; if (b && b.dataset.wait) { b.textContent = b.dataset.wait; }
      setTimeout(function () { f.querySelectorAll("button").forEach(function (x) { x.disabled = true; }); }, 0);
    });
  });
})();
</script>"""
TEACH_CSS = """
form.know { display:inline; } form.know button, .teach button { font:inherit; font-size:13px; padding:3px 10px; margin:0 4px 4px 0; cursor:pointer;
  border:1px solid var(--line); border-radius:4px; background:var(--panel); color:var(--ink); }
form.know button.yes { border-color:var(--good); color:var(--good); } form.know button.no { border-color:var(--crit); color:var(--crit); }
.teach label { display:block; font-size:13px; color:var(--muted); margin:8px 0 2px; }
.teach input, .teach select, .teach textarea { font:inherit; width:100%; max-width:720px; box-sizing:border-box; padding:6px; background:var(--panel); color:var(--ink); border:1px solid var(--line); border-radius:4px; }
.teach form.know { display:block; } .teach textarea { min-height:80px; } tr:target { outline:2px solid var(--s1, #257de0); }
"""


def drawn(basis, short=140):
    """What a note or a change is drawn from: on the line when short, folded behind a link when long."""
    if not basis:
        return ""
    text = esc(" ".join(basis.split()))
    if len(text) <= short:
        return '<br><span class="when">drawn from: %s</span>' % text
    return '<details class="when"><summary>drawn from (show)</summary>%s</details>' % text


def dms_card(data):
    """The copy of the DMS limits that SuAI follows, and its changes of the last 30 days."""
    from suai import dms
    p = dms.default_path()
    if not p.exists():
        return ""
    m = re.search(r"read (\d{4}-\d\d-\d\d)", p.read_text().splitlines()[0])
    ch = dms.folded(dms.recent_changes(data, 30))
    rows = "".join("<tr><td class='d'>%s</td><td>%s</td></tr>" % (esc(t), esc(c)) for t, c in ch[-60:])
    return ('<section class="card"><h2>Limits of the DMS</h2><p>The limits of the DMS (VACUUM and INFRASTRUCTURES rows) are read every '
            '5 minutes by the status watch; SuAI\'s numeric limits follow them within minutes, and the language model sees them next to each limit. Copy read on %s: '
            '%d channels.</p>%s</section>') % (m.group(1) if m else "?", len(dms.load()),
                                               '<h3>Changes in the DMS, last 30 days</h3><div class="scroll"><table class="list"><tbody>%s</tbody></table></div>' % rows
                                               if rows else "<p>No change in the DMS in the last 30 days.</p>")


def people_limits(data, know, day):
    """Limits set by people with the level of their alert (suai.userlimits): in force, with a form to set one."""
    from suai import userlimits
    db = userlimits.open_db(data)
    rows, old = userlimits.rows(db), userlimits.rows(db, "withdrawn")
    db.close()
    btn = lambda r: ('<form class="know" method="post" action="%s/limit-withdraw"><input type="hidden" name="who"><input type="hidden" name="id" value="%d">'
                     '<button class="no">Withdraw</button></form>' % (esc(know), r["id"])) if know else ""
    side = lambda r: "at or above" if r["side"] == "above" else "below"
    state = lambda r: ("beyond the limit since %s%s" % (stamp(r["since"], "%d %b %H:%M UTC"), ", mailed" if r["mailed"] else "")) if r["since"] else "inside"
    table = ""
    if rows:
        table = ('<div class="scroll"><table class="list"><thead><tr><th>Limit</th><th>Channel</th><th>Alert when</th><th>Level</th><th>Why</th><th>Set</th><th>Now</th>%s</tr></thead><tbody>%s</tbody></table></div>' % (
            "<th></th>" if know else "",
            "".join('<tr id="limit%d"><td>%d</td><td><code>%s</code></td><td>%s <b>%g</b></td><td>%s</td><td>%s</td><td>%s</td><td>%s</td>%s</tr>' % (
                r["id"], r["id"], esc(r["channel"]), side(r), r["value"], esc(r["level"]), esc(r["reason"] or ""),
                esc("by %s, %s" % (r["who"], day(r["created"]))), esc(state(r)), "<td>%s</td>" % btn(r) if know else "") for r in rows)))
    form = ""
    if know:
        form = ('<details><summary>Set a limit directly</summary><form class="know" method="post" action="%s/limit-set"><input type="hidden" name="who">'
                '<label>Channel (exact name)</label><input name="channel" required>'
                '<label>Alert when the reading is</label><select name="side"><option>above</option><option>below</option></select>'
                '<label>this value (unit of the channel)</label><input name="value" required>'
                '<label>Level of the alert</label><select name="level"><option>HIGH</option><option selected>MEDIUM</option><option>LOW</option></select>'
                '<label>Why</label><textarea name="reason" required></textarea><br><button data-wait="Setting...">Set this limit</button></form></details>') % esc(know)
    gone = ""
    if old:
        gone = '<details><summary>%d withdrawn or replaced</summary><pre class="report wrap">%s</pre></details>' % (len(old), esc("\n".join(
            "limit %d  %s, %s, set by %s on %s, ended on %s by %s" % (r["id"], userlimits.describe(r), r["level"], r["who"], day(r["created"]), day(r["ended"]), r["ended_by"] or "") for r in old)))
    return ('<section class="card" id="limits"><h2>Limits set by people: %d watched</h2><p>A limit you give with the level of its alert, in the box '
            '"Teach SuAI" above (for example: <i>VAC_CB3_LN2_BAR must stay below 1.8 bar, MEDIUM alert</i>) or directly here. The model only reads '
            'the limit out of your words; SuAI watches it once you have set it. A reading beyond its limit for %d minutes is mailed once, at that level. '
            'These limits are added to SuAI\'s own rules and to the DMS; they replace none.</p>%s%s%s</section>') % (
                len(rows), userlimits.HOLD // 60, table or "<p>None.</p>", form, gone)


def limits_section(data, know, day):
    """Limit changes of the configuration (suai.tuning): waiting, in force, and the earlier ones."""
    from suai import tuning
    db = tuning.open_db(data)
    rows, cat = tuning.rows(db), tuning.catalogue()
    db.close()
    older = len(rows) - len(tuning.newest(rows))
    rows = [r for r in tuning.newest(rows) if tuning.REPLACED not in (r["who"] or "")]
    if not rows:
        return ('<section class="card"><h2>Limits changed from what was learned: none</h2><p>The language model may propose to change a '
                'limit of the configuration (a status limit, a loop tolerance, a clean-room dip or peak size) when the notes and the weeks '
                'show it does not fit the plant. A person accepts or refuses each change here; an accepted change can be reverted.</p></section>')

    def btn(r, *acts):
        if not know:
            return ""
        return '<form class="know" method="post" action="%s/%s"><input type="hidden" name="who"><input type="hidden" name="id" value="%d">%s</form>' % (
            esc(know), acts[0][0], r["id"], "".join('<button class="%s" formaction="%s/%s">%s</button>' % (c, esc(know), a, l) for a, l, c in acts))

    def table(rs, acts):
        out = ""
        for r in rs:
            c = cat.get((r["file"], r["key"], r["field"]))
            less = c is not None and tuning.less_sensitive(cat, r["file"], r["key"], r["field"], r["new"], r["old"])
            words = ("fewer people receive it", "more people receive it") if r["file"] == tuning.LEVEL_FILE else ("alert less sensitive", "alert more sensitive")
            effect = ('<span class="flag">%s</span>' % words[0] if less else '<span class="flag note">%s</span>' % words[1]) if c else '<span class="flag note">no longer in the file</span>'
            out += ('<tr id="change%d"><td>%d</td><td><code>%s</code><br><span class="when">%s, %s</span></td><td>%s</td><td><b>%s &rarr; %s</b> %s%s</td><td>%s</td>%s</tr>') % (
                r["id"], r["id"], esc(r["key"]), esc(r["file"]), esc(r["field"]), esc(c["label"]) if c else "",
                tuning.show(r["file"], r["old"]), tuning.show(r["file"], r["new"]), effect, drawn(r["basis"]),
                esc("%s %s%s" % ({"proposed": "proposed on", "active": "in force since", "refused": "refused on", "reverted": "reverted on"}[r["state"]],
                                 day(r["decided"] or r["created"]), " by %s" % r["who"] if r["who"] else "")),
                "<td>%s</td>" % btn(r, *acts) if know and acts else "")
        return ('<div class="scroll"><table class="list"><thead><tr><th>Change</th><th>Limit</th><th>What it does</th><th>Value when proposed &rarr; new value</th><th></th>%s</tr></thead><tbody>%s</tbody></table></div>'
                % ("<th>Decide</th>" if know and acts else "", out))
    by = lambda s: [r for r in rows if r["state"] == s]
    body = ""
    if by("proposed"):
        body += '<h3>Proposed by the Thor, waiting for a decision: %d</h3>%s' % (len(by("proposed")), table(by("proposed"), (("tune-accept", "Accept", "yes"), ("tune-refuse", "Refuse", "no"))))
        if older:
            body += ('<p class="small">%d older proposal%s for the same limits not shown: each was replaced by the one above, and is closed with it '
                     'when you decide.</p>') % (older, "" if older == 1 else "s")
    body += '<h3>In force: %d</h3>%s' % (len(by("active")), table(by("active"), (("tune-revert", "Revert to the file", "no"),)) if by("active") else "<p>None: every limit is the one of the configuration files.</p>")
    old = by("refused") + by("reverted")
    if old:
        body += '<h3>Refused or reverted: %d</h3>%s' % (len(old), table(old, (("tune-accept", "Accept after all", "yes"),)))
    return ('<section class="card"><h2>Limits changed from what was learned</h2><p>A change accepted here is used at once by the watch, the '
            'reports and the pages, in place of the value of the configuration file; the file itself is not touched. A status limit moves by '
            'at most %.0f %%, a tolerance or a trained size by at most a factor %g. The level of an alert raised again from one week to the next '
            '(file alert_levels: the same subject without its figures) may be lowered, HIGH to MEDIUM or LOW, MEDIUM to LOW: fewer people then receive that mail; '
            'safety actions and oxygen alarms never change level.</p>%s</section>') % (100 * tuning.MAX_STATUS, tuning.MAX_FACTOR, body)


TASK_TITLES = {"VACUUM": ("vacuum", "Vacuum"), "CLEAN ROOMS": ("cleanrooms", "Clean rooms"), "O2 SENSORS": ("safety", "O2 sensors"),
               "NITROGEN TANKS": ("safety", "Nitrogen tanks"), "POWER SUPPLIES (UPS)": ("power", "Power supplies (UPS)"),
               "AIR CONDITIONING (HVAC)": ("hvac", "Air conditioning (HVAC)")}
RULES_CSS = """
.weekfold{display:none} .weekfold.open, body.finding .weekfold{display:block} body.finding button.fold{display:none}
button.fold{padding:4px 12px;font:inherit;font-size:14px;cursor:pointer}
.rules td.v{white-space:normal;min-width:90px;max-width:260px;font-variant-numeric:tabular-nums;font-weight:600}
.rules td{vertical-align:top} .rules td:nth-child(3){white-space:normal;min-width:120px} .rules td:first-child{min-width:130px;max-width:220px;overflow-wrap:anywhere} .rules th{white-space:normal} .rules td:last-child{min-width:150px;max-width:170px}
.rules td.h{font-size:12.5px;color:var(--muted);min-width:70px}
.rules form.set{display:flex;flex-wrap:wrap;gap:4px;align-items:center;margin:0}
.rules form.set input[name=value]{width:50px;padding:3px} .rules form.set input[name=reason]{flex:1 1 60px;min-width:0;width:60px;padding:3px}
.rules form.set button{padding:3px 8px;margin:0}
.rules .prop{background:rgba(200,140,0,.12);border-radius:4px;padding:4px 6px;display:block}
nav.tasks-nav{display:flex;flex-wrap:nowrap;align-items:center;gap:6px} @media (max-width:820px){nav.tasks-nav{flex-wrap:wrap}} nav.tasks-nav a{padding:3px 9px;border:1px solid var(--line);border-radius:14px;text-decoration:none;white-space:nowrap;font-size:14px}
nav.tasks-nav a.up{margin-left:0} #found{margin:6px 2px 0;font-size:13.5px} #found a{margin-right:2px} nav.tasks-nav input#find{margin-left:auto;padding:3px 8px;flex:0 1 190px;min-width:90px;font:inherit;font-size:13px}
h3.part{font-size:17px;margin-top:22px;padding-top:10px;border-top:2px solid var(--line)}
h3.part:first-of-type{border-top:0;margin-top:4px;padding-top:0}
section.navbar{position:sticky;top:0;z-index:20;padding:8px 12px;box-shadow:0 2px 6px rgba(0,0,0,.12)}
section.card[id], .rules tr[id]{scroll-margin-top:64px}
main{max-width:min(1600px,98vw)}
table.list.rules{width:100%} .rules td:nth-child(2){min-width:200px} .rules td:nth-child(2) code{overflow-wrap:anywhere}
.rules .setby{min-width:210px;display:flex;flex-direction:column;gap:2px}
.rules .setby q{font-size:12.5px;color:var(--muted);font-style:italic}
.rules .setby form.know{display:block;margin-top:4px}
"""


FIND_JS = """<script>
(function () {                                   // the tables that send no mail: folded, opened by their button or by a link to a row
  function label(b, open) { b.textContent = (open ? "Hide the " : "Show the ") + b.getAttribute("data-n") + " limits that send no mail"; }
  document.querySelectorAll("button.fold").forEach(function (b) {
    b.addEventListener("click", function () { var d = b.parentNode.nextElementSibling; label(b, d.classList.toggle("open")); });
  });
  function target() {
    var e = location.hash.length > 1 ? document.getElementById(decodeURIComponent(location.hash.slice(1))) : null;
    var d = e && e.closest ? e.closest(".weekfold") : null;
    if (d && !d.classList.contains("open")) { d.classList.add("open"); label(d.previousElementSibling.querySelector("button.fold"), true); e.scrollIntoView(); }
  }
  window.addEventListener("hashchange", target); target();
})();
(function () {
  var box = document.getElementById("find"), out = document.getElementById("found");
  if (!box) { return; }
  var cards = Array.prototype.slice.call(document.querySelectorAll("main section.card[id]"));
  function block(div) {                          // a table with its heading and its explanation
    var els = [div], e = div.previousElementSibling;
    while (e && !(e.tagName === "DIV" && e.classList.contains("scroll"))) {
      if (e.tagName === "H3" && e.classList.contains("part")) { break; }
      els.push(e);
      if (e.tagName === "H3") { break; }
      e = e.previousElementSibling;
    }
    return els;
  }
  function show(els, on) { els.forEach(function (x) { x.style.display = on ? "" : "none"; }); }
  function run() {
    var q = box.value.trim().toLowerCase(), total = 0, where = [];
    document.body.classList.toggle("finding", !!q);          // the folded tables are searched too
    cards.forEach(function (c) {
      var n = 0, h = c.querySelector("h2");
      c.querySelectorAll("div.scroll").forEach(function (div) {
        var k = 0;
        div.querySelectorAll("tbody tr").forEach(function (r) {
          var hit = !q || r.textContent.toLowerCase().indexOf(q) >= 0;
          r.style.display = hit ? "" : "none"; if (hit) { k++; }
        });
        show(block(div), !q || k > 0); n += k;
      });
      c.querySelectorAll("h3.part").forEach(function (p) {      // a part with nothing left in it
        var e = p.nextElementSibling, any = false;
        while (e && !(e.tagName === "H3" && e.classList.contains("part"))) { if (e.style.display !== "none" && e.tagName === "DIV") { any = true; } e = e.nextElementSibling; }
        p.style.display = !q || any ? "" : "none";
        if (p.nextElementSibling && p.nextElementSibling.tagName === "P") { p.nextElementSibling.style.display = p.style.display; }
      });
      c.querySelectorAll(":scope > p.small").forEach(function (x) { x.style.display = q ? "none" : ""; });
      c.style.display = !q || n > 0 ? "" : "none";
      if (q && n > 0) { total += n; where.push('<a href="#' + c.id + '">' + (h ? h.textContent : c.id) + "</a> " + n); }
    });
    if (!q) { out.style.display = "none"; out.innerHTML = ""; return; }
    out.style.display = "";
    out.innerHTML = total ? "<b>" + total + " row" + (total > 1 ? "s" : "") + "</b> match &laquo;" + box.value.trim().replace(/[<&]/g, "") +
                            "&raquo;: " + where.join(" &middot; ") + ' <a href="#" id="clear">show all</a>'
                          : "Nothing matches &laquo;" + box.value.trim().replace(/[<&]/g, "") + '&raquo; <a href="#" id="clear">show all</a>';
    var cl = document.getElementById("clear");
    if (cl) { cl.addEventListener("click", function (e) { e.preventDefault(); box.value = ""; run(); }); }
  }
  var t; box.addEventListener("input", function () { clearTimeout(t); t = setTimeout(run, 150); });
  box.addEventListener("keydown", function (e) {
    if (e.key === "Escape") { box.value = ""; run(); }
    if (e.key === "Enter") { e.preventDefault(); run(); var c = cards.filter(function (x) { return x.style.display !== "none"; })[0]; if (c && box.value.trim()) { c.scrollIntoView(); } }
  });
})();
</script>"""


def email_rules_page(out, data, now):
    """Every condition that sends a mail, per task: the thresholds (now, where from, earlier values, a suggestion of SuAI
    waiting), which a person can change; the status rules by group; the conditions written in the code."""
    from suai import mailrules, tuning
    know = site.get("SUAI_KNOW_URL").rstrip("/")
    codes = mailrules.code_settings(data)                  # laid over the constants first: the mails below show the values in force
    th, states, mails = mailrules.thresholds(data), mailrules.state_rules(), mailrules.mails()
    sizes, tols = mailrules.cleanroom_sizes(data), mailrules.cleanroom_sizes(data, "hvac.csv")
    hidden = lambda: '<input type="hidden" name="who"><input type="hidden" name="back" value="email_rules.html">'

    def decide(c, *acts):
        if not know or not c:
            return ""
        return '<form class="know" method="post" action="%s/%s">%s<input type="hidden" name="id" value="%d">%s</form>' % (
            esc(know), acts[0][0], hidden(), c["id"], "".join('<button class="%s" formaction="%s/%s">%s</button>' % (k, esc(know), a, l) for a, l, k in acts))

    def setter(file, key, field, value):
        if not know:
            return ""
        return ('<form class="know set" method="post" action="%s/tune-set">%s<input type="hidden" name="file" value="%s"><input type="hidden" name="key" value="%s">'
                '<input type="hidden" name="field" value="%s"><input name="value" required inputmode="decimal" placeholder="%s"><input name="reason" required placeholder="why">'
                '<button data-wait="Saving...">Set</button></form>') % (esc(know), hidden(), esc(file), esc(key), esc(field), esc(value))

    def proposal(c):
        if not c:
            return "&ndash;"
        return '<span class="prop"><b>%s</b> (%s, %s)<br><span class="small">%s</span>%s</span>' % (
            tuning.fmt(c["new"]), "SuAI, learned from the readings" if c["source"] == "learned" else "the language model" if c["source"] == "thor" else c["source"],
            stamp(c["created"], "%d %b"), esc(c["basis"] or ""), decide(c, ("tune-accept", "Accept", "yes"), ("tune-refuse", "Refuse", "no")))

    def who_cell(a, back):
        """Who set a value in force, when, why, and the button back to the base value."""
        if not a:
            return ""
        why = re.sub(r"^set by [^:]*: ", "", a["basis"] or "")
        return ('<div class="setby"><b>%s</b><span class="when">%s, %s</span>%s%s</div>') % (
            esc(a["who"] or "a person"), "set" if a["source"] == "person" else "suggested by SuAI, accepted",
            stamp(a["decided"] or a["created"], "%d %b %Y %H:%M"), '<q>%s</q>' % esc(why) if why else "",
            decide(a, ("tune-revert", "Back to %s" % back, "no")))

    def codes_table(cs):
        if not cs:
            return ""
        trs = "".join(('<tr id="t-%s"><td><b>%s</b></td><td>%s<br><code class=small>%s</code></td><td class="v">%s %s</td><td class="small">%s%s</td>'
                       '<td class="h">%s</td><td>%s</td><td>%s</td></tr>') % (
            esc(c["key"]), esc(c["mail"]), esc(c["label"]), esc(c["key"]), esc(c["now"]), esc(c["unit"]),
            who_cell(c["active"], c["code"]) if c["active"] else "written in the code", "",
            "<br>".join("%s: <b>%s</b> %s" % (esc(w), esc(v), esc(x)) for w, v, x in c["history"]) or "&ndash;",
            proposal(c["proposal"]), setter("settings", c["key"], "value", c["now"])) for c in cs)
        return ('<h3>Alert Mails Thresholds: %d</h3><p class="small">What applies to a whole mail: how long before it is sent, '
                'when it is sent again, the size of a change that counts.</p><div class="scroll"><table class="list rules"><thead><tr><th>Mail</th><th>Threshold</th><th>Now</th>'
                '<th>Set by</th><th>Earlier values</th><th>Suggested by SuAI</th><th>%s</th></tr></thead><tbody>%s</tbody></table></div>') % (
            len(cs), "Change" if know else "", trs)

    short = {"VACUUM": "Vacuum", "CLEAN ROOMS": "Clean rooms", "O2 SENSORS": "O2", "NITROGEN TANKS": "N2 tanks",
             "POWER SUPPLIES (UPS)": "Power (UPS)", "AIR CONDITIONING (HVAC)": "HVAC"}       # one line: full names in the tooltips
    nav = "".join('<a href="#%s" title="%s">%s</a>' % (TASK_TITLES[t][0] + ("-tanks" if t == "NITROGEN TANKS" else ""), TASK_TITLES[t][1], short[t])
                  for t in mailrules.TASK_ORDER)
    body = '<section class="card navbar"><nav class="tasks-nav">%s<a href="#all" title="Every task">All tasks</a><input id="find" type="search" placeholder="Find a channel..." aria-label="Find a channel or a name"><a href="#" class="up">Top</a></nav><p id="found" style="display:none"></p></section>' % nav
    if know:
        body += ('<section class="card teach"><label for="who">Your name (required: every change says who made it; chosen among the people '
                 'registered on the <a href="settings.html">settings page</a>)</label>%s'
                 '<p class="small">A value set here is in force at once for the watch, the pages and the reports, in place of the DMS or the '
                 'configuration file, which are not touched; it can be reverted. Any valid value may be set here; SuAI\'s own suggestions move a limit by at most %.0f %% '
                 'of its base value, a delay or a size by at most a factor 2. '
                 'Buttons work from the Virgo network only.</p></section>') % (who_select(data), 100 * tuning.MAX_STATUS)
    for t in mailrules.TASK_ORDER:
        anchor, title = TASK_TITLES[t][0] + ("-tanks" if t == "NITROGEN TANKS" else ""), TASK_TITLES[t][1]
        rows = th.get(t, [])
        trs_mail, trs_week = "", ""
        for r in rows:
            hist = "<br>".join("%s: %s%s" % (esc(w), "<b>%s</b> " % esc(v) if v else "", esc(x)) for w, v, x in r["history"]) or "&ndash;"
            undo = ""
            eff = '<b>%s</b>' % esc(r["effect"]) if r["effect"] != mailrules.PAGE else '<span class="small">no mail</span>'
            tr = ('<tr id="t-%s"><td>%s<br><span class="small">%s</span></td><td><code>%s</code></td><td>%s</td>'
                    '<td class="v">%s %s</td><td class="small">%s%s</td><td class="h">%s</td><td>%s</td><td>%s</td></tr>') % (
                esc(r["channel"]), esc(r["label"]), esc(r["category"]), esc(r["channel"]), eff,
                mailrules.condition(r["rule"], "").strip(), esc(r["now"]), who_cell(r["active"], r["base"]) if r["active"] else esc(r["source"]), undo, hist, proposal(r["proposal"]), setter("status_rules.csv", r["channel"], "limit", r["now"]))
            if r["effect"] == mailrules.PAGE:
                trs_week += tr
            else:
                trs_mail += tr
        for r in states.get(t, []):              # status rules: a state, not a number to tune
            eff = lambda e: ("<b>%s</b>" % esc(e)) if e.startswith("mail") else '<span class="small">%s</span>' % esc("no mail" if e == mailrules.PAGE else e)
            effect = ((eff(r["effect"]) + "<br>") if r["effect"] else "") + '<span class="small">without data:</span> ' + eff(r["nodata"])
            tr = ('<tr id="t-%s"><td>%s<br><span class="small">%s, status</span></td><td><code>%s</code></td><td>%s</td><td class="v">%s</td>'
                  '<td class="small">configuration file (a state)</td><td class="h">&ndash;</td><td>&ndash;</td><td>&ndash;</td></tr>') % (
                esc(r["channel"]), esc(r["label"]), esc(r["category"]), esc(r["channel"]), effect, esc(r["condition"]))
            if r["effect"].startswith("mail") or r["nodata"].startswith("mail"):
                trs_mail += tr
            else:
                trs_week += tr
        ms = mails.get(t, [])
        head = ('<div class="scroll"><table class="list rules"><thead><tr><th>Reading</th><th>Channel</th><th>Effect</th><th>Threshold now</th>'
                '<th>Set by</th><th>Earlier thresholds</th><th>Suggested by SuAI</th><th>%s</th></tr></thead><tbody>' % ("Change" if know else ""))

        # Alert Mails: the mails, their thresholds, and the rules that lead to them
        sec = ('<h3 class="part">Alert Mails: %d kinds</h3><div class="scroll"><table class="list"><thead><tr><th>Mail (subject starts with)</th><th>Sent when</th>'
               '<th>Threshold</th><th>After</th><th>Level</th><th>Checked by</th><th>Set in</th></tr></thead><tbody>%s</tbody></table></div>') % (
            len(ms), "".join('<tr><td><b>%s</b></td><td>%s</td><td>%s</td><td>%s</td><td>%s<br><span class="small">%s</span></td><td class="small">%s</td><td><code>%s</code></td></tr>' % (
                esc(x["subject"]), esc(x["when"]), esc(x["value"]), esc(x["after"]), esc(x["level"]), esc(x["once"]), esc(x["watch"]), esc(x["where"])) for x in ms))
        if t == "O2 SENSORS":
            sec += ('<p class="small"><b>No mail on the oxygen readings themselves:</b> a reading below %g %%, a drift or a sensor near its end of life are on the '
                    'task page and in the weekly report only. The O2 safety system of the site raises its own alarms.</p>') % __import__("suai.o2watch", fromlist=["x"]).LOW
        sec += codes_table(codes.get(t, []))
        if t == "AIR CONDITIONING (HVAC)" and tols:              # the loop tolerances: a limit around a setpoint, same table
            from suai import hvac as hvac_mod
            lp = {u["value"]: u for u in hvac_mod.load(str(ROOT / "config" / "hvac.csv"))}
            for k, f, v, fv, a, p, lab in tols:
                u = lp.get(k, {})
                unit = hvac_mod.UNIT.get(u.get("unit", ""), "")
                trs_mail += ('<tr id="t-%s"><td>%s<br><span class="small">regulation loop</span></td><td><code>%s</code></td><td><b>mail &laquo;HVAC loops&raquo;</b>'
                             '<br><span class="small">%.0f %% of the last %g h</span></td><td class="v">&plusmn; %s %s<br><span class="small">around its setpoint</span></td>'
                             '<td class="small">%s</td><td class="h">&ndash;</td><td>%s</td><td>%s</td></tr>') % (
                    esc(k), esc("%s, %s" % (hvac_mod.PLACE.get(u.get("place", ""), u.get("place", "")), u.get("label", ""))), esc(k),
                    100 * hvac_mod.LOOP_BAD, hvac_mod.LOOP_WINDOW / 3600, esc(v), esc(unit),
                    who_cell(a, fv) if a else "configuration file", proposal(p), setter("hvac.csv", k, f, v))
        if trs_mail:
            sec += ('<h3>Alert Mails Thresholds per channel: %d</h3><p class="small">One limit on each sensor channel: a fixed value (the MCB chiller '
                    'water out, <code>INF_MCB_CHILLER_OUT_TE</code>, mails above 16 °C) or, for a regulation loop, a distance around its setpoint (the value '
                    'follows the setpoint when it is changed), or a state of a status channel (a rack at -1 or -2). The table above holds what applies '
                    'to a whole mail (delays, re-mail).</p>%s%s</tbody></table></div>') % (
                trs_mail.count("<tr "), head, trs_mail)
        # Weekly Reports: what marks the task page and the weekly report, without a mail
        week = ""
        if trs_week:
            week += ('<h3>Weekly Reports Thresholds: %d</h3><p class="small">One limit on each sensor channel, or a state of a status channel.</p>%s%s</tbody></table></div>') % (
                trs_week.count("<tr "), head, trs_week)
        if t == "CLEAN ROOMS" and sizes:
            trs = "".join('<tr id="t-%s"><td><code>%s</code></td><td>%s</td><td class="v">%s Pa</td><td class="small">%s%s</td><td>%s</td><td>%s</td></tr>' % (
                esc(k), esc(k), "pressure dip that counts" if f == "dip_pa" else "pressure peak that counts", esc(v),
                who_cell(a, fv) if a else "trained on the readings (file %s Pa)" % esc(fv), "", proposal(p), setter("cleanroom_thresholds.csv", k, f, v)) for k, f, v, fv, a, p, _l in sizes)
            week += ('<h3>Weekly Reports Thresholds, clean-room door passages: %d pressure sizes</h3><div class="scroll"><table class="list rules"><thead><tr><th>Sensor</th><th>Size</th><th>Now</th><th>Set by</th>'
                     '<th>Suggested by SuAI</th><th>%s</th></tr></thead><tbody>%s</tbody></table></div>') % (len(sizes), "Change" if know else "", trs)
        if week:                                  # folded: about a thousand limits that send no mail hid the ones that do
            n_week = week.count("<tr id=")
            sec += ('<h3 class="part">Weekly Reports</h3><p class="small">These mark the task page and the weekly report; they send no mail.</p>'
                    '<p><button type="button" class="fold" data-n="%d">Show the %d limits that send no mail</button></p><div class="weekfold">%s</div>') % (n_week, n_week, week)
        body += '<section class="card" id="%s"><h2>%s</h2>%s<p class="small">Mails of this task go to the people registered for its alert level on the <a href="settings.html">settings page</a>; ' \
                'the anomalies are on the <a href="tasks/%s/index.html">task page</a>.</p></section>' % (anchor, esc(title), sec or "<p>No mail condition.</p>", TASK_TITLES[t][0])
    body += ('<section class="card" id="all"><h2>Every task</h2><div class="scroll"><table class="list"><thead><tr><th>Mail</th><th>Sent when</th><th>After</th>'
             '<th>Level</th></tr></thead><tbody>%s</tbody></table></div><p class="small">The level of a mail comes from its subject (<code>config/alert_levels.csv</code>): '
             'a person registered at HIGH receives only the HIGH mails, at MEDIUM the HIGH and MEDIUM ones, at LOW all of them. A mail marked "once a week" is not sent '
             'again with the same subject in the same week (Monday to Sunday). Every mail, sent or not, is listed in the alerts card of its task page.</p>%s%s</section>') % ("".join(
        "<tr><td><b>%s</b></td><td>%s</td><td>%s</td><td>%s<br><span class=small>%s</span></td></tr>" % (esc(x["subject"]), esc(x["when"]), esc(x["after"]), esc(x["level"]), esc(x["once"])) for x in mails["ALL"]), lowered_levels(data) + shelved_rules(), codes_table(codes.get("ALL", [])))
    n = sum(len(v) for v in th.values())
    waiting = sum(1 for v in th.values() for r in v if r["proposal"]) + sum(1 for x in sizes + tols if x[5])
    lead = ("Task by task, what sends an alert mail and what only marks the task page and the weekly report: the mails, the thresholds that "
            "apply to a whole mail, and the limit or state on each channel (%d numeric limits, the status rules, the loop tolerances), with who "
            "set each value and its earlier values. SuAI looks every day at the limits that broke on several days of the last two weeks and suggests "
            "a value from the readings (a season, a plant that changed); a registered person accepts it, or sets a value. Page built on %s.") % (n, stamp(now))
    page = shell("SuAI: Email rules", lead, body, "")
    page = page.replace("</style>", RULES_CSS + "</style>", 1).replace("</body>", FIND_JS + "</body>", 1)
    if know:
        page = page.replace("</style>", TEACH_CSS + "</style>", 1).replace("</body>", TEACH_JS + "</body>", 1)
    (out / "email_rules.html").write_text(page)
    return n, waiting


def shelved_rules():
    """The status rules a person put aside (config/shelved.csv): not judged, so no event, no mail, no report line."""
    import csv
    from suai import status
    off = status.shelved(ROOT / "config" / "shelved.csv")
    with open(ROOT / "config" / "status_rules.csv", newline="") as f:
        rule = {r["channel"]: r for r in csv.DictReader(f) if r["channel"] in off}
    trs = "".join('<tr><td><code>%s</code><br><span class="small">%s</span></td><td>%s</td><td class="d">%s</td></tr>' % (
        esc(c), esc("%s, %s" % (rule[c]["category"], rule[c]["label"]) if c in rule else "no rule of this name in the file"),
        esc(why), esc(since)) for c, (why, since, _x) in sorted(off.items()))
    return ('<h3 id="shelved">Rules shelved: %d</h3><p class="small">A status rule put aside by a person, because the status says nothing (never wired '
            'or never implemented by the plant). It is not judged: no event, no mail, no line on a task page or in a report. The list is the file '
            '<code>config/shelved.csv</code>; a rule is judged again when its line is removed.</p>%s') % (
        len(off), '<div class="scroll"><table class="list"><thead><tr><th>Channel</th><th>Why</th><th>Since</th></tr></thead><tbody>%s</tbody></table></div>' % trs if trs else "")


def lowered_levels(data):
    """The alerts whose level a person lowered because they repeat (suai.tuning, file alert_levels), and how it is done."""
    from suai import tuning
    db = tuning.open_db(data)
    rows = [r for r in tuning.rows(db) if r["file"] == tuning.LEVEL_FILE]
    db.close()
    act, wait = [r for r in rows if r["state"] == "active"], [r for r in tuning.newest(rows) if r["state"] == "proposed"]
    trs = "".join('<tr><td><code>%s</code></td><td><b>%s &rarr; %s</b></td><td class="small">%s, %s%s</td></tr>' % (
        esc(r["key"]), tuning.show(r["file"], r["old"]), tuning.show(r["file"], r["new"]),
        esc("accepted by %s" % (r["who"] or "?")), stamp(r["decided"] or r["created"], "%d %b %Y"), esc(": " + r["basis"]) if r["basis"] else "") for r in act)
    return ('<h3>Levels lowered for an alert that repeats: %d</h3><p class="small">The level above is the one of the kind of mail. When the same alert about the '
            'same unit is told again from one week to the next while nothing went back to normal in between, the language model may propose a lower level for it '
            '(HIGH to MEDIUM or LOW, MEDIUM to LOW); a person accepts or refuses on the <a href="knowledge.html">knowledge page</a>%s. A mail naming several units '
            'keeps the highest level among them. A new event (a UPS on battery again after it recharged, a new pressure episode, a leak, a loss of data) is not a '
            'repetition, and safety actions and oxygen alarms never change level.</p>%s') % (
        len(act), " (%d waiting there)" % len(wait) if wait else "",
        '<div class="scroll"><table class="list"><thead><tr><th>Alert, unit</th><th>Level</th><th></th></tr></thead><tbody>%s</tbody></table></div>' % trs if trs else "")


def who_select(data):
    """The choice of the person who decides, among the people registered on the settings page (the server refuses any other)."""
    from suai import people
    names = [p["name"] for p in people.everyone(data) if (p.get("name") or "").strip()]
    return ('<select id="who" required><option value="">Choose your name</option>%s</select>' % "".join(
        '<option>%s</option>' % esc(n) for n in names)) if names else (
        '<select id="who" required><option value="">Nobody is registered yet: register on the settings page</option></select>')


def people_list(data):
    """<datalist> of the names registered on the settings page."""
    from suai import people
    return '<datalist id="people">%s</datalist>' % "".join('<option value="%s">' % esc(p["name"], True) for p in people.everyone(data))


SETTINGS_JS = """<script>
(function () {
  var h = new URLSearchParams(location.hash.slice(1));
  if (h.get("me")) { localStorage.setItem("suai-who", h.get("me")); }
  var me = document.getElementById("me"), name = document.querySelector("form.reg input[name=name]");
  var now = localStorage.getItem("suai-who") || "";
  if (me) {
    me.value = now;
    me.addEventListener("change", function () { localStorage.setItem("suai-who", me.value); show(); });
  }
  if (name && !name.value) { name.value = now; }
  function show() {
    var w = document.getElementById("whoami"), v = localStorage.getItem("suai-who") || "";
    if (w) { w.textContent = v ? "This browser signs as: " + v + " (the name filled in on the knowledge page)." : "This browser has no name yet."; }
  }
  show();
})();
</script>"""


def settings_page(out, data, now):
    """Who receives the mails and at which level; registration through suai.knowweb (SUAI_KNOW_URL)."""
    from suai import people
    know = site.get("SUAI_KNOW_URL").rstrip("/")
    ps = people.everyone(data)
    levels = "".join("<option%s>%s</option>" % (" selected" if l == "MEDIUM" else "", l) for l in people.LEVELS)
    # the kinds of mail of each level, from the list of the Email rules page (the levels file), so that it cannot go stale
    from suai import alertlog, mailrules
    kinds = {l: [] for l in people.LEVELS}
    how = {"once a week": 0, "once a day": 0, "each new item": 0}
    for ms in mailrules.mails().values():
        for x in ms:
            name = re.sub(r"\s*(:\s*)?\.\.\.$", "", x["subject"]).strip()
            if name not in kinds[x["level"]]:
                kinds[x["level"]].append(name)
                how[x["once"]] = how.get(x["once"], 0) + 1
    sent = {7: dict.fromkeys(people.LEVELS, 0), 30: dict.fromkeys(people.LEVELS, 0)}
    first = now
    try:
        first, rows = alertlog.between(data, now - 30 * 86400, now)
        for t, subject, status in rows:
            m = re.match(r"sent \((HIGH|MEDIUM|LOW)", status)
            if status.startswith("sent"):
                for d in sent:
                    if t > now - d * 86400:
                        sent[d][m.group(1) if m else people.level_of(subject)[0]] += 1
    except Exception:
        pass
    got = lambda d, l: sum(sent[d][x] for x in people.LEVELS[:people.LEVELS.index(l) + 1])       # a level receives the ones above it too
    long = "the last 30 days" if now - first > 29 * 86400 else "since %s" % stamp(first, "%d %b")
    what = {"HIGH": "only the alerts that need someone now. Fewest mails.", "MEDIUM": "also what should be looked at within the day.",
            "LOW": "every alert, also the informative ones."}
    body = ('<section class="card"><h2>Alert levels</h2><div class="scroll"><table class="list"><thead><tr><th>Level</th><th>What you receive</th>'
            '<th>Alert mails, last 7 days</th><th>Alert mails, %s</th></tr></thead><tbody>%s</tbody></table></div>'
            '<p class="small">Each level also receives the mails of the levels above it; the numbers count them. Every kind of mail, with its condition and '
            'its level, is on the <a href="email_rules.html">Email rules page</a>. How often a mail comes again: %d kinds are mailed once a week at most '
            '(Monday to Sunday; the same alert again in the week, even with other figures, is not mailed), %d once a day (a UPS on battery, a nitrogen tank below '
            'its limit), and %d mail each new item once (a new pressure episode, a new forecast). The weekly report lists them all. The reports (weekly, monthly '
            'and the short weekly mail) go to everyone registered, whatever the level.</p>'
            '<p class="small">The level of a kind of mail is set in <code>config/alert_levels.csv</code>. The level of one alert about one unit may be lowered '
            'when it is told again week after week with nothing new: the language model proposes it and a person decides on the '
            '<a href="knowledge.html">knowledge page</a>. Safety actions and oxygen alarms never change level.</p></section>') % (
        esc(long), "".join('<tr><td><b>%s</b></td><td>%s<br><span class="small">%s%d kinds: %s</span></td><td>%d</td><td>%d</td></tr>' % (
            l, esc(what[l]), "" if l == "HIGH" else "The ones above, and ", len(kinds[l]), esc("; ".join(kinds[l])), got(7, l), got(30, l)) for l in people.LEVELS),
        how["once a week"], how["once a day"], how["each new item"])
    rows = "".join("<tr><td>%s</td><td>%s</td><td><b>%s</b></td><td class=\"d\">%s</td></tr>" % (
        esc(p["name"]), esc(people.mask(p["email"])), p["level"], stamp(p["changed"], "%d %b %Y")) for p in ps)
    body += ('<section class="card"><h2>Registered: %d</h2>%s</section>' % (len(ps), (
        '<div style="overflow-x:auto"><table class="list"><thead><tr><th>Name</th><th>Address</th><th>Level</th><th>Since</th></tr></thead><tbody>%s</tbody></table></div>' % rows)
        if ps else "<p>Nobody yet: the alerts go to the address of the mail configuration of the supervisor computer, until someone registers.</p>"))
    if know:
        body += ('<section class="card teach"><h2>Register, or change your level</h2>'
                 '<form class="reg" method="post" action="%s/register">'
                 '<label>Name</label><input name="name" required autocomplete="name" placeholder="First and last name">'
                 '<label>Mail address</label><input name="email" type="email" required autocomplete="email">'
                 '<label>Alert level</label><select name="level">%s</select><br>'
                 '<button>Register</button></form>'
                 '<p class="small">Registering again with the same address changes the name or the level. A mail confirms it to the address. '
                 'Your name is then filled in by itself on the knowledge page of this browser.</p></section>'
                 '<section class="card teach"><h2>Stop the mails</h2><form method="post" action="%s/unregister">'
                 '<label>Mail address</label><input name="email" type="email" required><br><button class="no">Remove this address</button></form></section>'
                 % (esc(know), levels, esc(know)))
        if ps:
            body += ('<section class="card teach"><h2>Name of this browser</h2><label for="me">Sign the knowledge page as</label>'
                     '<select id="me"><option value=""></option>%s</select><p id="whoami" class="small"></p></section>'
                     % "".join('<option value="%s">%s</option>' % (esc(p["name"], True), esc(p["name"])) for p in ps))
    else:
        body += '<p>Registration works when the knowledge service runs (SUAI_KNOW_URL).</p>'
    lead = "Who receives SuAI's mails, and how many: each person chooses an alert level. Page built on %s." % stamp(now)
    page = shell("SuAI: settings", lead, body, "")
    page = page.replace("</style>", TEACH_CSS + "</style>", 1).replace("</body>", SETTINGS_JS + "</body>", 1)
    (out / "settings.html").write_text(page)
    return len(ps)


def knowledge_page(out, data, now):
    """What the supervisor has learned: notes accepted, proposals waiting, last synthesis, habits of the statuses.
    With SUAI_KNOW_URL set, each note has buttons and a form teaches SuAI (suai.knowweb on the supervisor computer)."""
    from suai import knowledge, llm
    db = knowledge.open_db(data)
    acc, prop, ref = (knowledge.notes(db, k) for k in ("accepted", "proposed", "refused"))
    day = lambda t: stamp(t, "%d %b %Y") if t else ""
    know = site.get("SUAI_KNOW_URL").rstrip("/")

    def buttons(n, *acts):
        if not know:
            return ""
        b = "".join('<button class="%s" formaction="%s/%s">%s</button>' % (cls, esc(know), act, label) for act, label, cls in acts)
        return '<form class="know" method="post" action="%s/%s"><input type="hidden" name="who"><input type="hidden" name="id" value="%d">%s</form>' % (
            esc(know), acts[0][0], n["id"], b)

    def table(ns, last, *acts):
        if not ns:
            return "<p>None.</p>"
        rows = "".join('<tr id="note%d"><td>%d</td><td>%s</td><td><code>%s</code></td><td>%s%s</td><td>%s</td>%s</tr>' % (
            n["id"], n["id"], esc(n["task"].capitalize()), esc(n["item"]), esc(n["text"]),
            drawn(n["basis"]), esc(last(n)),
            "<td>%s</td>" % buttons(n, *acts) if know and acts else "") for n in ns)
        return '<div class="scroll"><table class="list"><thead><tr><th>Note</th><th>Task</th><th>Item</th><th>What is known</th><th></th>%s</tr></thead><tbody>%s</tbody></table></div>' % (
            "<th>Decide</th>" if know and acts else "", rows)
    by = lambda n: " by %s" % n["who"] if n.get("who") else ""
    who = lambda n: "%s, %s" % (("taught by %s" % n["who"] if n.get("who") else "taught by a person") if n["source"] == "person"
                                else "proposed by the Thor, accepted%s" % by(n), day(n["decided"] or n["created"]))
    body = ""
    if know:
        tasks = "".join("<option>%s</option>" % esc(t) for t in llm.TASKS)
        body += ('<section class="card teach"><h2>Teach SuAI</h2>'
                 '<label for="who">Your name (required: every decision and every note says who made it; chosen among the people registered on the <a href="settings.html">settings page</a>)</label>'
                 '%s'
                 '<form class="know" method="post" action="%s/ask"><input type="hidden" name="who">'
                 '<label>Task</label><select name="task">%s</select>'
                 '<label>What you know (your own words, in English, French or Italian; name the channel or the equipment)</label>'
                 '<textarea name="text" required placeholder="For example: VAC_TUBE900N_RackStatus is -2 since the rack was moved to the 900 N lab in December; it is expected."></textarea><br>'
                 '<button data-wait="The model is reading: up to four minutes when it has to load...">Ask the model to word it</button>'
                 '<button formaction="%s/add" data-wait="Saving...">Save as I wrote it</button></form>'
                 '<p class="small">The model runs on the supervisor computer; it proposes notes from what you write, and nothing is kept until you save it. '
                 'A note you write or save is accepted at once. Buttons work from the Virgo network only.</p></section>') % (
                     who_select(data), esc(know), tasks, esc(know))
    body += '<section class="card"><h2>Known: %d notes accepted</h2>%s</section>' % (len(acc), table(acc, who, ("refuse", "Withdraw", "no")))
    refs = [n for n in knowledge.notes(db, "accepted", reference=True) if n["source"] == "reference"]
    if refs:
        body += ('<section class="card"><h2>Reference: %d notes on the rules and the configuration of SuAI itself</h2>'
                 '<p>Written down for the local model, which is given those close to a question asked above. They are not '
                 'listed in the reports.</p><details><summary>Show the %d notes</summary>%s</details></section>') % (
                     len(refs), len(refs), table(refs, lambda n: "written down by %s, %s" % (n["who"], day(n["created"])),
                                                 ("refuse", "Withdraw", "no")))
    body += ('<section class="card"><h2>Proposed by the Thor, waiting for a decision: %d</h2>%s<p>A proposal changes nothing in the reports until it is accepted. %s</p></section>') % (
        len(prop), table(prop, lambda n: "proposed on " + day(n["created"]), ("accept", "Accept", "yes"), ("refuse", "Refuse", "no")),
        "Accept or refuse it with the buttons." if know else 'To decide, on the supervisor computer: <code>python3 -m suai.knowledge accept N --who "Your Name"</code> or <code>refuse N</code>.')
    body += people_limits(data, know, day) + limits_section(data, know, day) + dms_card(data)
    syn = db.execute("SELECT day, kind, model, text FROM syntheses ORDER BY day DESC LIMIT 1").fetchone()
    if syn:
        body += '<section class="card"><h2>Last synthesis by the language model</h2><p class="when">%s report of %s, model %s, running on the supervisor computer</p><pre class="report wrap">%s</pre></section>' % (
            esc(syn[1].capitalize()), esc(syn[0]), esc(syn[2]), esc(syn[3]))
    if ref:
        body += '<section class="card"><h2>Refused: %d</h2>%s</section>' % (len(ref), table(ref, lambda n: "refused on %s%s" % (day(n["decided"]), by(n)), ("accept", "Accept after all", "yes")))
    habits = knowledge.habits_rows(db)
    if habits:                                    # by task; the standing states folded: they are not habits that come and go
        from suai import statuswatch
        task_of = {c: t for t, subs in statuswatch.TASKS for _, cats in subs for c in cats}
        head = knowledge.habits_text(db, limit=0).split("\n")[0]
        parts = ""
        for task in list(llm.TASKS) + ["OTHER"]:
            mine = [(c, l, a) for c, l, a in habits if task_of.get(c, "OTHER") == task]
            if not mine:
                continue
            moving, standing = [l for c, l, a in mine if not a], ["%s %s" % (c, l) for c, l, a in mine if a]
            parts += '<h3>%s: %d that come and go, %d standing</h3>' % (esc(task.capitalize()), len(moving), len(standing))
            if moving:
                parts += '<pre class="report">%s</pre>' % esc("\n".join("%s %s" % (c, l) for c, l, a in mine if not a))
            if standing:
                parts += ('<details><summary>%d not normal since SuAI started watching them, all the time (show)</summary>'
                          '<pre class="report">%s</pre></details>') % (len(standing), esc("\n".join(standing)))
        body += '<section class="card"><h2>Habits of the statuses</h2><p>%s</p>%s</section>' % (esc(head), parts)
    lead = ("What the supervisor has learned week after week: facts taught by a person, facts proposed by the language model of the "
            "supervisor computer and accepted, and how often each status leaves its normal value. Page built on %s." % stamp(now))
    page = shell("SuAI: knowledge", lead, body, "")
    if know:
        page = page.replace("</style>", TEACH_CSS + "</style>", 1).replace("</body>", TEACH_JS + "</body>", 1)
    (out / "knowledge.html").write_text(page)
    return len(acc), len(prop)


GEAR = ('<a class="gear" href="settings.html" title="Settings: who receives the mails, at which alert level" aria-label="Settings">'
        '<svg viewBox="0 0 24 24" width="22" height="22" aria-hidden="true"><path fill="currentColor" d="M19.4 13a7.6 7.6 0 0 0 0-2l2.1-1.6'
        '-2-3.5-2.5 1a7.4 7.4 0 0 0-1.7-1L15 3h-4l-.3 2.9a7.4 7.4 0 0 0-1.7 1l-2.5-1-2 3.5L6.6 11a7.6 7.6 0 0 0 0 2l-2.1 1.6 2 3.5 2.5-1'
        'a7.4 7.4 0 0 0 1.7 1L11 21h4l.3-2.9a7.4 7.4 0 0 0 1.7-1l2.5 1 2-3.5zM13 15.5a3.5 3.5 0 1 1 0-7 3.5 3.5 0 0 1 0 7z" '
        'transform="translate(-1 0)"/></svg><span>Settings</span></a>')
INCIDENT_CSS = """
.inc { border-top:1px solid var(--line); padding:10px 0 8px; } .inc:first-of-type { border-top:0; }
.inc h3 { margin:0 0 3px; font-size:15px; } .inc .meta { color:var(--muted); font-size:13px; margin:0 0 5px; }
.inc p { margin:3px 0; } .inc ul { margin:3px 0 3px 18px; padding:0; } .inc details { margin-top:4px; font-size:13.5px; }
.inc .n { display:inline-block; min-width:22px; padding:0 6px; border-radius:10px; background:var(--vol); font-size:12.5px; font-weight:600; text-align:center; margin-right:6px; }
"""


def incidents_page(out, data, now):
    """The daily incident digest (suai.incidents): the alerts of each day grouped by cause. Returns (days, incidents,
    alerts) of the last day made, or None when there is none yet."""
    from suai import incidents
    days = incidents.recent(data, 14, now)
    if not days:
        return None
    body = ""
    for d, rows in days:
        head = "%s: %d alert%s in %d incident%s" % (incidents.day_text(d["day"]), d["alerts"], "" if d["alerts"] == 1 else "s", len(rows), "" if len(rows) == 1 else "s")
        if not d["alerts"]:
            body += '<section class="card"><h2>%s: no alert</h2></section>' % incidents.day_text(d["day"])
            continue
        inner = '<p class="small"><b>%s</b></p>' % esc(d["note"]) if d["note"] else ""
        for r in rows:
            alerts, before = json.loads(r["alerts"]), json.loads(r["before"])
            inner += '<div class="inc" id="i%d"><h3><span class="n">%d</span>%s</h3><p class="meta">%s UTC%s</p>' % (
                r["id"], len(alerts), site.linked(esc(r["title"])), stamp(alerts[0][0], "%H:%M"),
                " to %s UTC" % stamp(alerts[-1][0], "%H:%M") if len(alerts) > 1 else "")
            if r["cause"] != incidents.UNKNOWN:
                inner += "<p><b>Cause:</b> %s<br><span class=\"small\">Shown by: %s</span></p>" % (esc(r["cause"]), esc(r["proof"]))
            else:
                inner += '<p class="small">Cause not known from the readings.</p>'
            if r["follows"]:
                inner += '<p>Follows from <a href="#i%d">an earlier incident still open</a>.</p>' % r["follows"]
            for name, key in (("Belongs to it", "facts"), ("Consequences", "consequences")):
                xs = json.loads(r[key])
                if xs and not (len(alerts) == 1 and r["cause"] == incidents.UNKNOWN):     # one alert, no cause: the alert says it all
                    inner += "<p><b>%s:</b></p><ul>%s</ul>" % (name, "".join("<li>%s</li>" % esc(x) for x in xs[:8]))
            if before:
                inner += "<p><b>Seen before:</b> %s.</p>" % esc(", ".join(stamp(t, "%d %b %H:%M") for t, _s in before))
            inner += "<details%s><summary>%s</summary><ul>%s</ul></details></div>" % (
                " open" if len(alerts) == 1 else "", "the alert" if len(alerts) == 1 else "the %d alerts (show)" % len(alerts),
                "".join("<li>%s UTC &nbsp; %s%s</li>" % (stamp(t, "%H:%M"), site.linked(esc(s.replace("[SuAI] ", "", 1))),
                                                        "" if st.startswith("sent") else ' <span class="small">(%s)</span>' % esc(st[:60])) for t, s, st in alerts))
        inner += '<p class="small">Written by the local model in %.0f s; %s.</p>' % (
            d["seconds"], "%d of its statements dropped by the checks" % d["dropped"] if d["dropped"] else "none of its statements dropped by the checks")
        body += '<section class="card"><h2>%s</h2>%s</section>' % (esc(head), inner)
    lead = ("The alerts of each day grouped into incidents, one per cause, by the local model. The number beside a title counts its alerts. "
            "Code checks each answer: every alert is in exactly one incident; a statement that quotes a time or a unit absent from the readings is dropped; "
            "a cause without a fact that shows it is given as not known. 'Seen before' comes from the alert log, not from the model. "
            "What feeds what is read from <code>config/feeds.csv</code>. Nothing here is mailed. Days in UTC; made once a day for the day before. Page built on %s." % stamp(now))
    page = shell("SuAI: incidents of the day", lead, body, "")
    (out / "incidents.html").write_text(page.replace("</style>", INCIDENT_CSS + "</style>", 1))
    d, rows = days[0]
    return d["day"], len(rows), d["alerts"]


def incidents_catch_up(data, now):
    """Make the digest of yesterday (UTC) when it is not made yet and the local model is set: the daily run of the
    site is the daily run of the digest."""
    from suai import incidents, llm
    day = int(now // 86400) - 1
    try:
        if llm.MODEL and not incidents.open_db(data).execute("SELECT 1 FROM days WHERE day=?", (day,)).fetchone():
            print("incidents of %s: %d alerts in %d incidents, %d statements dropped" % ((incidents.day_text(day),) + incidents.run_day(data, day * 86400.0)))
    except Exception as exc:                                    # the site is built anyway
        print("incidents NOT made: %s" % exc)


def landing(out, made, rows, now, known=None, registered=None, mailrules=None, digest=None):
    docs = cards(made, only="docs")
    if digest is not None:
        docs += '<a href="incidents.html"><b>Incidents of the day</b><span>The alerts of each day grouped by cause, by the local model: %d alert%s in %d incident%s on %s</span></a>' % (
            digest[2], "" if digest[2] == 1 else "s", digest[1], "" if digest[1] == 1 else "s", time.strftime("%d %b", time.gmtime(digest[0] * 86400)))
    if mailrules is not None:
        docs += '<a href="email_rules.html"><b>Email rules</b><span>What sends a mail, per task: %d thresholds now and before, %d suggestions of SuAI waiting</span></a>' % mailrules
    if registered is not None:
        docs += '<a href="settings.html"><b>Settings</b><span>Who receives the mails, at which alert level (HIGH, MEDIUM, LOW): %d registered</span></a>' % registered
    if known is not None:
        docs += '<a href="knowledge.html"><b>Knowledge</b><span>What the supervisor has learned: %d notes accepted, %d proposed and waiting</span><span class="when">updated on %s</span></a>' % (
            known[0], known[1], stamp(now))
    body = '<section><h2>Documentation</h2><div class="tasks">%s</div></section>' % docs if docs else ""
    body += '<section><h2>Tasks: state now</h2><div class="tasks">%s</div></section>' % cards(made)
    body += '<section><h2>History</h2><div class="pair"><div class="card"><h2>Weekly reports</h2>%s</div><div class="card"><h2>Monthly reports</h2>%s</div></div></section>' % (
        history(rows, "weekly", "No weekly report stored yet. One is sent every Monday at 07:00."),
        history(rows, "monthly", "No monthly report stored yet. One is sent on the 1st of each month at 07:00."))
    lead = ("Read-only supervisor of the Virgo vacuum, clean rooms, safety sensors, power supplies and air conditioning. "
            "It watches and warns; it never sends a command. Page built on %s." % stamp(now))
    page = shell("SuAI: Tasks and History", lead, body, "", home=False)
    if registered is not None:                                  # a gear at the top right, to the settings page
        page = page.replace("</style>", ICON_CSS + "</style>", 1).replace("<main>", "<main>\n" + GEAR, 1)
    (out / "index.html").write_text(page)


def publish(out):
    """Copy the site to the web server, when site.conf gives a destination (SUAI_SITE_PUSH, SUAI_SITE_KEY)."""
    dest, key = site.get("SUAI_SITE_PUSH"), site.get("SUAI_SITE_KEY")
    if not dest:
        return
    ssh = "ssh -o BatchMode=yes -o ConnectTimeout=20" + (" -o IdentitiesOnly=yes -i %s" % pathlib.Path(key).expanduser() if key else "")
    done = subprocess.run(["rsync", "-rlt", "--chmod=D2775,F664", "-e", ssh, str(out) + "/", dest], capture_output=True, text=True)
    print("site published" if done.returncode == 0 else "site NOT published: %s" % (done.stderr.strip().splitlines() or ["rsync failed"])[-1])


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--data", default="/var/lib/suai")
    p.add_argument("--out", required=True)
    p.add_argument("--now", type=float, default=None)
    p.add_argument("--no-pages", action="store_true", help="only the landing page and the reports (the task pages are left as they are)")
    p.add_argument("--knowledge-only", action="store_true", help="only the knowledge page (after a decision taken on it)")
    a = p.parse_args()
    out, now = pathlib.Path(a.out), a.now or time.time()
    out.mkdir(parents=True, exist_ok=True)
    if a.knowledge_only:
        knowledge_page(out, a.data, now)
        settings_page(out, a.data, now)
        email_rules_page(out, a.data, now)
        publish(out)
        return
    if a.no_pages:
        made = {name: (out / "tasks" / name / "index.html").stat().st_mtime if (out / "tasks" / name / "index.html").exists() else None
                for name, *_ in TASKS}
    else:
        made = task_pages(out, a.data, now)
    rows = report_pages(out, reportdb.open_db(a.data), a.data)
    incidents_catch_up(a.data, now)
    landing(out, made, rows, now, knowledge_page(out, a.data, now), settings_page(out, a.data, now), email_rules_page(out, a.data, now),
            incidents_page(out, a.data, now))
    print("site written to %s: %d task pages, %d reports" % (out, sum(v is not None for v in made.values()), len(rows)))
    publish(out)
    if FAILED:
        sys.exit("pages not redrawn: %s" % ", ".join(sorted(FAILED)))


if __name__ == "__main__":
    main()
