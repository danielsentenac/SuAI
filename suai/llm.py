"""The language model that runs on the supervisor computer: weekly synthesis and proposals of knowledge.

The model is served locally (Ollama, on 127.0.0.1 only): nothing leaves the supervisor computer. It is given
the report of the period (built by code), the habits of the statuses, the accepted notes and the syntheses of
the previous reports. It answers with a short synthesis and with proposals of notes. It has no tool: it cannot
read a channel, change a file or act on anything. What it writes is marked as such in the report, and its
proposals wait for a person.

Settings (environment): SUAI_LLM_URL (default http://127.0.0.1:11434), SUAI_LLM_MODEL. No model name = no model.
SUAI_LLM_KEEP: how long the model stays loaded after a use (default 24h; loading it takes about a minute).
"""
import json
import os
import re
import urllib.request

URL = os.environ.get("SUAI_LLM_URL", "http://127.0.0.1:11434")
MODEL = os.environ.get("SUAI_LLM_MODEL", "")
KEEP = os.environ.get("SUAI_LLM_KEEP", "24h")
MAX_REPORT = 30000          # characters of report given to the model: with the layout, the habits and the notes the question
                            # must leave room for the answer (60000 filled the 32768 tokens on 21 Dec 2026: answer cut, lost)
MAX_HABITS = 10000
LAST = {}                   # how the last question ended: prompt tokens, answer tokens, reason ("length": cut), error
TASKS = ("VACUUM", "CLEAN ROOMS", "O2 SENSORS", "NITROGEN TANKS", "POWER SUPPLIES (UPS)", "AIR CONDITIONING (HVAC)")

SYSTEM = """You assist the people in charge of the vacuum system and of the infrastructure of a gravitational-wave interferometer.
A supervisor program follows the slow-control channels and writes a report by fixed rules. You receive that report, the habits \
of the statuses over the past weeks, the notes of knowledge already accepted by the people in charge, and your previous syntheses.

Write three things.

1. "synthesis": at most 12 lines of plain text for the top of the report. Say what deserves attention this period, most important \
first, and what changed compared with the previous periods. Give the exact channel name and the value for every item you mention. \
Leave out what an accepted note already explains. If nothing deserves attention, say so in one line.

2. "proposals": at most 5 new notes of knowledge, each a fact about the plant that would make the next reports better: an item \
that is in the same abnormal state week after week and is probably a known condition, two items that go wrong together, a reading \
that drifts over the weeks. Each has "task" (one of the task names), "item" (the exact channel name when it is about one \
channel, a pattern with * such as VAC_CB*_TO*_AIRFLOW when the same fact holds for several channels of one kind, otherwise a \
short name), "text" (one sentence, a statement, not an instruction) and "basis" (the lines or numbers \
it is drawn from). Every note gives at least one value and one date taken from the material (in "text" or "basis"); \
a note without both is dropped. Do not repeat a note already listed as accepted, proposed or refused. Propose nothing rather than something weak.

3. "tunings": at most 5 changes of a limit of the configuration, only from the list LIMITS THAT CAN CHANGE, and only when the \
material shows that the limit does not fit the plant. The limits of the DMS, shown next to each limit, are those of the \
operators on shift and SuAI follows them: propose to depart from a DMS limit only with strong evidence, and say so: an alert that is raised week after week while an accepted note says that \
state is normal, or a reading that crosses the limit in normal operation. Each has "file", "key" and "field" exactly as listed, \
"value" (the new number) and "basis" (the notes, lines and numbers that show it, and what the alert will do with the new value). \
Prefer a note to a change of limit; propose no change rather than a weak one, and say so in the basis when a change makes an \
alert less sensitive. A person decides each change. The same list may hold lines of the file alert_levels: an alert raised again from one week \
to the next, with its level (3 = HIGH, 2 = MEDIUM, 1 = LOW; the level decides who receives the mail). When the material shows that \
such an alert repeats with nothing new (the same item in the same state, explained by an accepted note or by the logbook), propose \
a lower level for it: "file", "key" and "field" exactly as listed, "value" 2 or 1, never a higher one, and in "basis" what repeats \
and why it no longer needs that level. Repeating means the same state told again while it never went back to normal in between: a unit still silent, a loop \
still away from its setpoint. An alert that comes again after the item went back to normal is a new event, not a repetition, and \
keeps its level: a battery that recharged and discharges again, a pressure that came down and rises again. An alert that says \
something is definitely wrong (an analyser reading negative peaks) keeps its level too. Do not lower an alert whose repetition \
shows something getting worse.

Rules: use only what is in the material you are given; never invent a channel, a value, a cause or a date. \
"At least", "already so when SuAI started watching it" and "before SuAI watched it" mean the true start is unknown: the date \
given then is when SuAI began to watch the channel, never the date of an event; such an item is not new. When you suppose a \
cause, say that it is a supposition. Never tell anyone to operate a valve, a pump or any equipment. Plain sentences, no markdown."""

SCHEMA = {"type": "object", "required": ["synthesis", "proposals", "tunings"], "properties": {
    "tunings": {"type": "array", "maxItems": 5, "items": {"type": "object", "required": ["file", "key", "field", "value", "basis"], "properties": {
        "file": {"type": "string"}, "key": {"type": "string"}, "field": {"type": "string"}, "value": {"type": "number"},
        "basis": {"type": "string"}}}},
    "synthesis": {"type": "string"},
    "proposals": {"type": "array", "maxItems": 5, "items": {"type": "object", "required": ["task", "item", "text", "basis"], "properties": {
        "task": {"type": "string", "enum": list(TASKS)}, "item": {"type": "string"}, "text": {"type": "string"}, "basis": {"type": "string"}}}}}}


def available(model=None):
    """Name of the model when the local server answers and has it; '' otherwise. model: another name than the one of
    the environment (a task that names its own model in site.conf)."""
    MODEL = model or globals()["MODEL"]
    if not MODEL:
        return ""
    try:
        with urllib.request.urlopen(URL + "/api/tags", timeout=5) as r:
            names = [m.get("name", "") for m in json.load(r).get("models", [])]
    except Exception:
        return ""
    return MODEL if MODEL in names or MODEL + ":latest" in names else ""


def _not_installed():
    """Names of the stations not installed yet (TUBE300N...), from config/not_installed.txt."""
    from . import instability
    return [p.strip("_").split("_", 1)[-1] for p in instability.not_installed()]


def about_absent(note, absent=None):
    """True when a note is about a station that is not installed (it never has data: nothing to learn from it)."""
    absent = _not_installed() if absent is None else absent
    words = set(re.findall(r"[A-Za-z0-9]+", "%s %s" % (note.get("item", ""), note.get("text", ""))))
    return any(a in words or ("_%s_" % a) in "_%s_" % note.get("item", "") for a in absent)


MONTHS = "Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec"
DATE = re.compile(r"\b\d{1,2} (?:%s)[a-z]*\b|\b(?:%s)[a-z]* \d{1,2}\b|\b\d{4}-\d{2}-\d{2}\b" % (MONTHS, MONTHS))


def dated_value(text):
    """True when a text gives a date and, besides the date, a value (a number that is not part of a name)."""
    if not DATE.search(text):
        return False
    rest = DATE.sub(" ", text)
    rest = re.sub(r"\b\d{1,2}:\d{2}(?::\d{2})?\b", " ", rest)                       # times of day
    rest = re.sub(r"\b\w*[A-Za-z]\w*_\w*\b|\b\w*_\w*[A-Za-z]\w*\b", " ", rest)     # channel names
    rest = re.sub(r"\b\d+[A-Z]+\d*\b|\b[A-Z]+\d+[A-Z]*\b", " ", rest)            # station and unit names: 1200N, UPS2, PC8
    return bool(re.search(r"\d", rest))


def shorten(report, size):
    """The report within `size` characters, every task keeping its share: the head and each chapter are cut at their
    end (the alerts and the open findings come first in a chapter), what a short chapter leaves goes to the others."""
    if len(report) <= size:
        return report
    parts = re.split(r"(?=\n={78}\n[A-Z][^\n]*\n={78}\n)", report)
    left, out = size, [None] * len(parts)
    for i in sorted(range(len(parts)), key=lambda i: len(parts[i])):       # the short ones first: they fit whole
        share = left // (len(parts) - sum(o is not None for o in out))
        p = parts[i]
        out[i] = p if len(p) <= share else p[:max(share - 60, 0)].rsplit("\n", 1)[0] + "\n[chapter cut here: %d more characters]" % (len(p) - share + 60)
        left -= len(out[i])
    return "".join(out)


def material(report, habits, known, pending, refused, previous, limits="", size=None):
    parts = ["REPORT OF THE PERIOD (written by the supervisor program)\n" + shorten(report, size or MAX_REPORT)]
    habits = habits if len(habits or "") <= MAX_HABITS else habits[:MAX_HABITS].rsplit("\n", 1)[0] + "\n[cut]"
    from . import layout
    plan = layout.text()
    if plan:
        parts.append("LAYOUT OF THE VACUUM SYSTEM (what is connected to what, in order along each line)\n" + plan)
    parts.append("HABITS OF THE STATUSES OVER THE PAST WEEKS\n" + (habits or "none yet"))
    absent = _not_installed()
    fmt = lambda ns: "\n".join("- %s, %s: %s" % (n["task"], n["item"], n["text"]) for n in ns
                               if not about_absent(n, absent)) or "none"
    parts.append("NOTES ACCEPTED BY THE PEOPLE IN CHARGE\n" + fmt(known))
    parts.append("NOTES ALREADY PROPOSED, WAITING\n" + fmt(pending))
    parts.append("NOTES REFUSED (do not propose them again)\n" + fmt(refused))
    parts.append("LIMITS THAT CAN CHANGE (file | key | field | value now | what it does; the direction that makes the alert less sensitive)\n"
                 + (limits or "none named in the report"))
    parts.append("YOUR PREVIOUS SYNTHESES\n" + ("\n\n".join("%s:\n%s" % p for p in previous) or "none: this is the first one"))
    return "\n\n==========\n\n".join(parts)


def chat(system, text, schema, timeout=1800, ctx=32768, on_text=None, think=None, model=None):
    """One question to the local model, answered as JSON following `schema`. None when it cannot answer.
    on_text: called with each piece of the answer as the model writes it (to show it while it is written).
    think=False: no silent reasoning before the answer (it took 75 s to several minutes for a short question).
    model: another name than the one of the environment."""
    body = {"model": model or MODEL, "stream": on_text is not None, "format": schema, "keep_alive": KEEP,
            "options": {"temperature": 0.2, "num_ctx": ctx},
            "messages": [{"role": "system", "content": system}, {"role": "user", "content": text}]}
    if think is not None:
        body["think"] = think
    req = urllib.request.Request(URL + "/api/chat", json.dumps(body).encode(), {"Content-Type": "application/json"})
    LAST.clear()
    note = lambda j: LAST.update(prompt=j.get("prompt_eval_count"), answer=j.get("eval_count"), reason=j.get("done_reason"))
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            if on_text is None:
                j = json.load(r)
                note(j)
                content = j["message"]["content"]
            else:
                pieces = []
                for line in r:                                  # one JSON object per line
                    if not line.strip():
                        continue
                    j = json.loads(line)
                    if j.get("done"):
                        note(j)
                    piece = j.get("message", {}).get("content", "")
                    if piece:
                        pieces.append(piece)
                        try:
                            on_text(piece)
                        except Exception:                       # the reader went away: finish anyway
                            on_text = lambda _p: None
                content = "".join(pieces)
        got = json.loads(content)
    except Exception as exc:
        LAST.setdefault("error", str(exc)[:160])
        return None
    return got if isinstance(got, dict) else None


def why_not():
    """Why the last question got no usable answer, in plain words."""
    if LAST.get("reason") == "length":
        return "its answer was cut: the question took %s of the %d tokens it can hold" % (LAST.get("prompt") or "?", 32768)
    return "it gave no usable answer (%s)" % (LAST.get("error") or "no reason given")


def ask(text, timeout=1800, think=None):
    """Send the material to the local model. Returns (synthesis, proposals, tunings) or None when it cannot answer."""
    got = chat(SYSTEM, text, SCHEMA, timeout, think=think)
    if got is None:
        return None
    props = [p for p in got.get("proposals", []) if isinstance(p, dict) and p.get("task") in TASKS and p.get("item") and p.get("text")]
    tunes = [t for t in got.get("tunings", []) if isinstance(t, dict) and all(k in t for k in ("file", "key", "field", "value"))]
    return str(got.get("synthesis", "")).strip(), props[:5], tunes[:5]


def checked(props, report, habits, absent=None):
    """Keep only the proposals about something that is in the material (a channel-like item must appear in it), that
    give a value and a date, and that are not about a station not installed."""
    seen = report + "\n" + habits
    absent = _not_installed() if absent is None else absent
    from . import knowledge
    names = set(re.findall(r"[A-Za-z0-9_]+", seen))
    return [p for p in props if (not (p["item"].isupper() and "_" in p["item"]) or knowledge.matches(p["item"], names))
            and dated_value("%s %s" % (p["text"], p.get("basis", ""))) and not about_absent(p, absent)]
