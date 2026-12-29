"""The same behaviour coming back: every alert is counted against the earlier alerts of the same kind for the same unit,
and set beside what people noted about that unit.

The count is made by code from the list of alerts (suai.alertlog), over RECALL_DAYS: an alert not mailed again in its
week or its day is counted too, so a fault that comes back within the week is not hidden by the once-a-week rule.
Two alerts less than GAP apart are one occurrence. From REPEATS occurrences the mail says that the behaviour repeats
and that its origin is to be investigated. The notes are those accepted under a person's name (suai.knowledge) whose
item names a unit or a channel of the alert. Nothing here changes the level of an alert or who receives it.
"""
import fnmatch
import json
import pathlib
import re
import sqlite3
import time

from . import alertlog, people

RECALL_DAYS = 90      # how far back the same behaviour is looked for
GAP = 3600            # alerts of the same kind and unit closer than this are one occurrence
REPEATS = 3           # occurrences (this one included) from which the behaviour is said to repeat
SHOWN = 6             # dates listed
# mails that tell the end of something: they are not a behaviour to count
ENDS = (" back", "alarm ended", "measures again", "communicating again", "back to")


def _stamp(t):
    return time.strftime("%d %b %H:%M UTC", time.gmtime(t))


def _same(key, keys, subject):
    """Is an earlier alert (its stored keys, or its subject when it was kept before keys were) of this kind and unit?"""
    if keys:
        return key in keys
    old = people.key_of(subject)
    if " | " not in key:
        return old == key
    fam, unit = key.split(" | ", 1)
    return old.startswith(fam) and re.search(r"(?<![a-z0-9_])%s(?![a-z0-9_])" % re.escape(unit), old) is not None


def occurrences(rows, key, gap=GAP):
    """Times of the occurrences of one key among alert rows (t, subject, status, keys as a list), oldest first."""
    out = []
    for t, subject, status, keys in rows:
        if status.startswith(("failed", "refused", "dropped")) or not _same(key, keys, subject):
            continue
        if not out or t - out[-1] > gap:
            out.append(t)
    return out


def _rows(data, t0, t1):
    db = alertlog.open_db(data)
    try:
        first = float(db.execute("SELECT value FROM meta WHERE key='first'").fetchone()[0])
        rows = db.execute("SELECT t, subject, status, keys FROM alerts WHERE t>=? AND t<? ORDER BY t", (t0, t1)).fetchall()
    finally:
        db.close()
    return first, [(t, s, st, json.loads(k) if k else []) for t, s, st, k in rows]


def names(subject):
    """[(key, name shown)] of an alert: one per unit it names, else the alert itself."""
    keys, items = people.keys_of(subject), getattr(subject, "items", None)
    return list(zip(keys, [str(i) for i in items] if items else ["This alert"]))


def noted(data, text):
    """Accepted notes of people whose item names something in the text: [(id, item, text, who, day)]."""
    p = pathlib.Path(data) / "knowledge.sqlite"
    if not p.exists():
        return []
    con = sqlite3.connect("file:%s?mode=ro" % p, uri=True)
    try:
        rows = con.execute("SELECT id, item, text, who, created FROM notes WHERE state='accepted' AND source='person' ORDER BY id").fetchall()
    except sqlite3.OperationalError:
        rows = []
    con.close()
    words, low, out = set(re.findall(r"[A-Za-z0-9_]+", text)), text.lower(), []
    for i, item, note, who, t in rows:
        item = (item or "").strip()
        if len(item) < 4:
            continue
        if "*" in item:
            hit = any(fnmatch.fnmatchcase(w, item) for w in words)
        else:
            hit = re.search(r"(?<![a-z0-9_])%s(?![a-z0-9_])" % re.escape(item.lower()), low) is not None
        if hit:
            out.append((i, item, note, who or "", time.strftime("%d %b %Y", time.gmtime(t))))
    return out


def block(data, subject, now=None):
    """The lines added to an alert mail: when the same was told before, and what people noted. '' when neither."""
    now = now or time.time()
    if any(e in str(subject).lower() for e in ENDS):
        return ""
    first, rows = _rows(data, now - RECALL_DAYS * 86400, now)
    lines = []
    for key, name in names(subject):
        seen = [t for t in occurrences(rows, key) if now - t > GAP]
        if not seen:
            continue
        n = len(seen) + 1
        line = "  %s: %s before (%s%s)." % (name, "once" if len(seen) == 1 else "%d times" % len(seen),
                                           ", ".join(_stamp(t) for t in seen[-SHOWN:]), "" if len(seen) <= SHOWN else ", the last %d" % SHOWN)
        if n >= REPEATS:
            line += " Occurrence %d in %d days: it repeats, its origin is to be investigated." % (n, RECALL_DAYS)
        lines.append(line)
    out = []
    if lines:
        since = max(first, now - RECALL_DAYS * 86400)
        out.append("SEEN BEFORE (the same alert for the same unit, in the alerts kept since %s)" % time.strftime("%d %b %Y", time.gmtime(since)))
        out += lines
    notes = noted(data, str(subject))
    if notes:
        out.append("WHAT PEOPLE NOTED ABOUT IT")
        out += ["  %s, note %d (%s, %s): %s" % (item, i, who, day, note) for i, item, note, who, day in notes[-5:]]
    return "\n".join(out) + "\n" if out else ""


def report(data, t0, t1):
    """{task: text} of the behaviours of the period [t0, t1) that came REPEATS times or more in RECALL_DAYS."""
    _first, rows = _rows(data, t1 - RECALL_DAYS * 86400, t1)
    out, done = {}, set()
    for t, subject, status, keys in rows:
        if t < t0 or any(e in subject.lower() for e in ENDS):
            continue
        for key in keys or [people.key_of(subject)]:
            if key in done or (not keys and "," in key):          # an old list of units under one subject: no key of its own
                continue
            done.add(key)
            seen = occurrences(rows, key)
            if len(seen) < REPEATS:
                continue
            line = "%s: %d times in %d days (%s)" % (key, len(seen), RECALL_DAYS, ", ".join(_stamp(x) for x in seen[-SHOWN:]))
            for i, item, note, who, day in noted(data, subject)[-2:]:
                line += "\n    note %d (%s, %s): %s" % (i, who, day, note)
            for task in alertlog.tasks_of(subject):
                out[task] = out.get(task, "") + line + "\n"
    return {k: "The same alert for the same unit, come back: its origin is to be investigated.\n" + v for k, v in out.items()}
