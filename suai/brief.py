"""The weekly mail: a short summary of the new issues of the week, task by task, and the links to the report in figures.

The full weekly report is stored first (statuswatch report --save) and the site built from it (tools/build_site.py), so
the links work when the mail arrives. Then this module takes the stored report, picks for each task the new issues of
the week (new anomalies still present, alerts mailed, findings of the chapter) and mails the summary. The local language
model, when there is one, chooses and words the main ones (at most three per task, from the chapter only; a channel
name it writes that is not in the chapter drops the line); without it the alerts and the new anomalies are listed as
they are. The report is then marked as mailed.

Run:  python3 -m suai.brief --data /var/lib/suai                       (print the mail of the last weekly report)
      python3 -m suai.brief --data /var/lib/suai --mail /etc/suai/mail.conf
"""
import argparse
import re
import time

from . import llm, logdraft, reportdb, site

PER_TASK = 3
SYSTEM = """You write the weekly mail of the automatic supervisor of the Virgo site infrastructure (vacuum, clean rooms,
oxygen sensors, nitrogen tanks, power supplies, air conditioning). The full report is on a web page; the mail must be
short. For each task you are given its chapter of the weekly report. Return, per task, the main NEW issues of the week:
- at most 3 per task, each one line of at most 240 characters: what, where (place or channel as written in the chapter),
  and when: always the day and time UTC the chapter gives for it;
- only problems that appeared or happened during the week: an anomaly new and still present, an alert mailed, a fault,
  a loop out of its setpoint, a counter or sensor that stopped; not items described as known, not things that are normal;
- when the issue rests on a reading, write the channel name and its value as the chapter gives them
  (e.g. "VAC_DELTAP3_PRESSURE = +7 Pa against the Main Hall"); never invent a channel name;
- a rise or a change: give the value reached and the usual (reference) level, both as the chapter gives them;
- a status value: keep the meaning the chapter gives next to it (e.g. "= 1025: fault to be reset + fault (or module offline)");
- several units with the same issue: name every one of them, none left out (e.g. "CB UPS1, CB UPS2 and CB UPS3");
- keep "for <duration> from <time>" and "since <time>" exactly as written: an issue that lasted a while and ended is not
  "since"; "no data" (NOTEXIST) means the channel is not published and its state is unknown: say "no data", never
  turn the label of such a channel into a fact;
- only facts written in the chapter, no cause and no advice;
- an empty list for a task with nothing new."""
SCHEMA = {"type": "object", "required": ["tasks"], "properties": {"tasks": {"type": "array", "items": {
    "type": "object", "required": ["task", "issues"], "properties": {
        "task": {"type": "string"}, "issues": {"type": "array", "items": {"type": "string"}}}}}}}
CHANNEL = re.compile(r"\b[A-Z][A-Z0-9]*_[A-Z0-9_]+\b")


def new_items(text):
    """Lines of the 'NEW AND STILL PRESENT' blocks of a chapter."""
    out, head = [], None                                   # head: indentation of the block title while inside one
    for l in text.split("\n"):
        indent = len(l) - len(l.lstrip())
        if l.strip().startswith("NEW AND STILL PRESENT"):
            head = indent
        elif head is not None and l.strip() and indent > head:
            out.append(" ".join(l.split()))
        else:
            head = None
    return out


def plain_issues(text):
    """Without the model: the alerts mailed, then the new anomalies still present."""
    alerts = [f[len("alert mailed: "):] for f in logdraft.findings(text) if f.startswith("alert mailed: ")]
    found = alerts + new_items(text)
    more = len(found) - PER_TASK
    return found[:PER_TASK] + (["and %d more on the task page" % more] if more > 0 else [])


def issues(report, use_model=True):
    """{task: [lines]} and the model used ('' when none)."""
    chapters = {t: logdraft.chapter(report, t) for t in llm.TASKS}
    model = llm.available() if use_model else ""
    got = None
    if model:
        text = "\n\n".join("=== TASK: %s ===\n%s" % (t, c[:logdraft.TEXT_MAX]) for t, c in chapters.items() if c)
        got = llm.chat(SYSTEM, text, SCHEMA, timeout=840, think=False)     # the model server cuts a question after 15 min
    if not got:
        return {t: plain_issues(c) for t, c in chapters.items()}, ""
    out = {t: [] for t in chapters}
    for x in got.get("tasks", []):
        task = next((t for t in chapters if str(x.get("task", "")).strip().upper().startswith(t.split(" (")[0])), None)
        if not task:
            continue
        for line in x.get("issues", [])[:PER_TASK]:
            line = " ".join(str(line).split())[:200]
            if line and all(ch in chapters[task] for ch in CHANNEL.findall(line)):   # no channel the chapter does not name
                out[task].append(line)
    return out, model


def links(r):
    base = site.get("SUAI_SITE_URL").rstrip("/")
    if not base:
        return ["(the address of the site is not set: SUAI_SITE_URL in site.conf)"]
    return ["Report in figures, task by task:  %s/reports/%s/%s/index.html" % (base, r["kind"], r["day"]),
            "Full text:                        %s/reports/%s/%s.html" % (base, r["kind"], r["day"])]


def proposals_line(r):
    """One line when knowledge proposed by the local model waits for a decision; [] when nothing waits."""
    new, waiting = r.get("proposals", (0, 0))
    if not waiting:
        return []
    base = site.get("SUAI_SITE_URL").rstrip("/")
    what = ("%d new knowledge proposal%s from the Thor wait%s for your decision" % (new, "" if new == 1 else "s", "s" if new == 1 else "")
            if new else "No new knowledge proposal this week")
    if waiting > new:
        what += "%s%d in all still waiting" % (" (" if new else "; ", waiting) + (")" if new else "")
    return ["", what + ", accept or refuse them on the knowledge page:" + ("  %s/knowledge.html" % base if base else " (SUAI_SITE_URL is not set)")]


def compose(r, found, model):
    when = lambda t: time.strftime("%d %b %Y %H:%M", time.gmtime(t))
    import re
    n = sum(int(m.group(1)) if m else 1 for v in found.values() for m in (re.fullmatch(r"and (\d+) more on the task page", x) for x in v))
    subject = "[SuAI] Weekly report, %s: %s" % (time.strftime("%d %b %Y", time.gmtime(r["t1"])),
                                                 "%d new issue%s" % (n, "" if n == 1 else "s") if n else "nothing new")
    out = ["SuAI weekly report, %s to %s UTC" % (when(r["t0"]), when(r["t1"])), ""]
    out.append("New issues of the week:")
    for t, v in found.items():
        out += ["", t] + (["  " + ("  " if x.startswith("and ") else "- ") + x for x in v] if v else ["  nothing new"])
    out.append("")
    crossed = re.search(r"^Alerts and the logbook: .*$", r.get("body") or "", re.M)      # how many alerts the logbook explains
    if crossed:
        out += [crossed.group(0) + " The task pages say which.", ""]
    out += links(r)
    if r.get("drafts"):
        out += ["", "Each task page ends with a logbook entry ready to publish."]
    out += proposals_line(r)
    return subject, "\n".join(l for i, l in enumerate(out) if l or (i and out[i - 1])) + "\n"


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--data", default="/var/lib/suai")
    p.add_argument("--day", help="last day of the report period, YYYY-MM-DD (default: the last weekly report)")
    p.add_argument("--mail", help="mail settings file: send the mail; without it the mail is printed")
    p.add_argument("--no-model", action="store_true")
    a = p.parse_args()
    db = reportdb.open_db(a.data)
    rows = [r for r in reportdb.rows(db, "weekly") if not a.day or r["day"] == a.day]
    if not rows:
        raise SystemExit("no weekly report stored")
    r = rows[0]
    r["drafts"] = bool(logdraft.stored(a.data, "weekly", r["day"]))
    from . import knowledge
    waiting = knowledge.notes(knowledge.open_db(a.data), "proposed")
    from . import tuning
    waiting += tuning.rows(tuning.open_db(a.data), "proposed")             # limit changes wait on the same page
    r["proposals"] = (sum(n["created"] >= r["t0"] for n in waiting), len(waiting))
    found, model = issues(r["body"], not a.no_model)
    subject, body = compose(r, found, model)
    if not a.mail:
        print(subject + "\n\n" + body, end="")
        return
    from . import mailer
    refused = mailer.send(mailer.load(a.mail), subject, body, alert=False)
    print("mail accepted by the server" if not refused else "refused: %r" % (refused,))
    if not refused:
        db.execute("UPDATE reports SET mailed=1 WHERE kind=? AND day=?", ("weekly", r["day"]))
        db.commit()


if __name__ == "__main__":
    main()
