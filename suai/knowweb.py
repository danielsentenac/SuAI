"""Teaching the supervisor from the knowledge page: accept or refuse a proposal, add a note, ask the local model.

A small web service on the supervisor computer. The knowledge page (built by tools/build_site.py and copied to the
web server) sends its forms here; after each change the page is rebuilt and copied again, and the browser is sent
back to it. It writes only to the knowledge database of SuAI; it reads no channel and acts on nothing in the plant.

Who may use it: clients on the local network only (private addresses), each action signed with a name and kept in
knowledge_actions.log. The model only words what the person says; nothing it writes is kept until the person saves it.

Settings (site.conf): SUAI_KNOW_BIND = address:port to listen on; SUAI_KNOW_URL = how browsers reach it.
Run:  python3 -m suai.knowweb --data /var/lib/suai
"""
import argparse
import collections
import html
import ipaddress
import json
import math
import pathlib
import re
import subprocess
import sys
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from . import layout, knowledge, llm, logcross, reportdb, site, tuning, userlimits

ROOT = pathlib.Path(__file__).resolve().parent.parent
TASKS = llm.TASKS
MODEL_LOCK = threading.Lock()                     # one question to the model at a time
SITE_LOCK = threading.Lock()
esc = html.escape

TEACH = """You help a person in charge of the vacuum system and of the infrastructure of a gravitational-wave interferometer \
teach facts about the plant to a supervisor program. The person writes in their own words, in English, French or Italian.

Answer with:
"reply": one to three sentences to the person, in the language of THEIR MESSAGE (an English message gets an English reply, \
whatever the language of the material or of the names in it): what you understood, and what is unclear or missing \
(for example a channel name that is not in the lists you are given). If they ask a question instead of teaching a fact, answer it \
from the material given, or say that the material does not tell. The task chosen only says where a note would be filed: \
a question is answered with all that the material tells, of every task (the units of a place are all those listed under it: \
vacuum racks and stations, UPS units and air conditioning; a list that is asked for is given whole, every name of it, \
however long). The reply itself holds the whole answer (the values, the names, \
the conditions, as long as needed): never only say where the answer is found, and never leave it to a note.
"notes": at most 3 notes of knowledge drawn only from what the person says. Each has "task" (one of the task names), "item" \
(the exact channel name when the fact is about one channel; when the same fact holds for several channels of the same \
kind, ONE note whose item is a pattern with * covering exactly them, for example VAC_CB*_TO*_AIRFLOW, and whose text names \
the equipment covered; otherwise a short name of the equipment) and "text" (one sentence \
in English, a statement of fact, not an instruction). No note when the person asked a question, even when the material \
answers it: a note records what the person states, never what you read in the material. No note when nothing is clear.
"limits": only when the person states that a reading must stay above or below a NUMBER and names the level of the alert \
(HIGH, MEDIUM or LOW, in any language); otherwise an empty list. One entry per channel, each with "channel" (an exact \
channel name from the lists given, never a pattern, never invented), "side" ("above" when the alert is for a reading \
at or above the value: the reading must stay below it; "below" when the alert is for a reading under the value), \
"value" (the number, in the unit of the channel) and "level". The person checks each limit before it is set.

Rules: never invent a channel name, a value, a cause or a date; take channel names only from what the person wrote or from the \
lists given. Never tell anyone to operate a valve, a pump or any equipment. Plain sentences, no markdown."""

TEACH_SCHEMA = {"type": "object", "required": ["reply", "notes", "limits"], "properties": {
    "limits": {"type": "array", "maxItems": 6, "items": {"type": "object", "required": ["channel", "side", "value", "level"], "properties": {
        "channel": {"type": "string"}, "side": {"type": "string", "enum": ["above", "below"]}, "value": {"type": "number"},
        "level": {"type": "string", "enum": ["HIGH", "MEDIUM", "LOW"]}}}},
    "reply": {"type": "string"},
    "notes": {"type": "array", "maxItems": 3, "items": {"type": "object", "required": ["task", "item", "text"], "properties": {
        "task": {"type": "string", "enum": list(TASKS)}, "item": {"type": "string"}, "text": {"type": "string"}}}}}}


def known_channels():
    """Channel names SuAI reads: the buffer list and the status rules."""
    names = set()
    p = ROOT / "config" / "channels.txt"
    if p.exists():
        names |= {l.split()[0] for l in p.read_text().splitlines() if l.strip() and not l.startswith("#")}
    p = ROOT / "config" / "status_rules.csv"
    if p.exists():
        for l in p.read_text().splitlines()[1:]:
            f = l.split(",")
            if len(f) > 2 and f[2].strip():
                names.add(f[2].strip())
    return names


def words(text):
    """Words of a message that may name equipment or a channel: 3 characters or more, with a capital or a digit."""
    return {w.strip("_") for w in re.findall(r"[A-Za-z0-9_]{3,}", text) if re.search(r"[A-Z0-9]", w)} - {""}


NOTES_SIZE = 9000       # characters of notes given with a message: beyond it, the notes closest to the message
FACTS_LINES = 12        # lines of one configuration table given with a message
STOP = set("""about above after again alors also avec been before below between cette channel channels comme dans does
              each elle from have into mail mails many means more much must note only pour quand quel quelle reads should
              some suai than that their them then there these they this those until value values what when where which
              while with would your""".split())
# Tables of SuAI's configuration, quoted line by line when the message names a channel or a unit of theirs.
FACTS = [
    ("status_rules.csv", "status rules of SuAI: kind, label, channel, rule, limit. Rule in:1|2 = the values 1 and 2 are "
     "not normal; ne0, ne1 = any value but 0, but 1, is not normal; lt_min, below = not normal below the limit; ge_max = "
     "not normal at or above the limit; above = not normal above it; negative = not normal when negative; data = no "
     "value is an anomaly, only a loss of data is told"),
    ("dms_limits.csv", "limits of the DMS: row; flag; sub-flag; delay in s before the DMS mail; delay before its SMS; "
     "condition the channel must fulfil to be OK ('..' in a name stands for '_'); comment; shelved; muted. SuAI mails "
     "after half the DMS delay"),
    ("gauges.csv", "pressure gauges: channel, status channel (0 = reading valid), volume, name on the synoptic"),
    ("gauges_more.csv", "the other gauges of the plant, not in the pressure watch, followed for repeated dips or peaks only: "
     "channel, status channel (0 = reading valid, empty = the gauge has none), name"),
    ("golden.csv", "golden states of the vacuum server: channel; conditions that must all hold for it to read 1 (a "
     "speed must be at least its value, a state must equal its value)"),
    ("shelved.csv", "status rules put aside by a person: channel; reason; since"),
    ("hvac.csv", "HVAC loops: place; label; reading; setpoint; output; alarm; unit; tolerance around the setpoint"),
    ("ups.csv", "UPS units: name; place; label; what it serves; what the UPS server switches off at 20 % of charge"),
    ("o2_sensors.csv", "oxygen sensors"), ("racks.csv", "racks of the vacuum servers: rack; what it holds"),
    ("particle_counters.csv", "fixed particle counters: station; counter; where it is"),
    ("safe_actions.csv", "safety actions of the vacuum server: channel; group; label; inputs; how many must hold; "
     "what the server closes; golden state; note (0 armed, 1 OFF, 2 TRIGGERED)"),
    ("separation.csv", "valves separating the vacuum volumes: valve, volume, volume, name, value that means closed"),
]


def small_words(text):
    """Ordinary words of a text, for telling which notes are about a message: 4 letters or more, lower case."""
    return {w for w in re.findall(r"[a-zà-ÿ0-9_]{4,}", text.lower()) if w not in STOP}


def name_parts(text):
    """The parts of the compound names of a text, lower case (VAC_DELTAP1_RackStatus: deltap1, rack, status), so that a
    note about the 'rack status' is found for a message that names one such channel."""
    out = set()
    for w in re.findall(r"[A-Za-z0-9_]{6,}", text):
        if "_" in w or re.search(r"[a-z][A-Z]", w):
            for p in w.split("_"):
                out |= {p.lower()} | {q.lower() for q in re.findall(r"[A-Z]+(?![a-z])|[A-Z]?[a-z]+", p)}
    return {w for w in out if len(w) >= 4 and w not in STOP}


def chosen(notes, text, size=NOTES_SIZE):
    """The notes given with a message: all of them while they fit in `size` characters; beyond it those that share
    the rarest words with the message come first, the newest after them. Their order is kept."""
    if sum(len(n["text"]) for n in notes) <= size:
        return notes
    seen = collections.Counter(w for n in notes for w in small_words(n["item"] + " " + n["text"]))
    asked = small_words(text) | name_parts(text)
    score = lambda n: sum(math.log(1 + len(notes) / seen[w]) for w in small_words(n["item"] + " " + n["text"]) & asked)
    keep, used = set(), 0
    for n in sorted(notes, key=lambda n: (-score(n), -n["id"])):
        if used + len(n["text"]) > size:
            continue
        keep.add(n["id"])
        used += len(n["text"])
    return [n for n in notes if n["id"] in keep]


_FACTS = {}


def facts(text, per_table=FACTS_LINES):
    """Lines of the configuration tables that hold a name of the message (a word with '_' or a digit, 4 characters
    or more), a line that holds it as a whole word first. '' when none."""
    keys = sorted({w.upper() for w in words(text) if len(w) >= 4 and re.search(r"[_0-9]", w)}, key=len, reverse=True)
    out = []
    for name, what in FACTS if keys else []:
        p = ROOT / "config" / name
        if not p.exists():
            continue
        m = p.stat().st_mtime
        if _FACTS.get(name, (0,))[0] != m:
            _FACTS[name] = (m, [l.strip() for l in p.read_text().splitlines()[1:] if l.strip() and not l.startswith("#")])
        whole, part = [], []
        for l in _FACTS[name][1]:
            u = l.upper().replace("..", "_")
            if any(re.search(r"(?<![A-Z0-9_])%s(?![A-Z0-9_])" % re.escape(k), u) for k in keys):
                whole.append(l)
            elif any(k in u for k in keys):
                part.append(l)
        got = (whole + part)[:per_table]
        if got:
            out.append("%s (%s)\n%s" % (name, what, "\n".join(got)))
    return "\n\n".join(out)


ABOUT_MAILS = re.compile(r"\bmails?\b|\be-?mails?\b|\blevels?\b|\balerts?\b|\bsubject|\bHIGH\b|\bMEDIUM\b|\bLOW\b|once a (week|day)|"
                         r"\bniveau|\balertes?\b|\bcourriel|\blivell|\ballert|\bavvis", re.I)


def levels_text(text):
    """The table of the levels of the alert mails, for a message that speaks of mails, of alerts or of levels: the
    table itself, since a note that repeats one of its lines goes out of date when the line changes. '' otherwise."""
    p = ROOT / "config" / "alert_levels.csv"
    if not ABOUT_MAILS.search(text) or not p.exists():
        return ""
    return "\n".join(l.strip() for l in p.read_text().splitlines() if l.strip() and not l.startswith(("#", "pattern;")))


def places_text(channels):
    """The units SuAI knows (racks and stations of the vacuum channels, UPS units, air-conditioning plants), each under
    the place the places table gives it; those of no place last."""
    units = {m.group(1) for m in (re.match(r"VAC_([A-Z0-9]+)_", c) for c in channels) if m}
    for name, what in (("ups.csv", ""), ("hvac.csv", " air conditioning")):
        p = ROOT / "config" / name
        rows = [l.split(";")[0].strip() for l in p.read_text().splitlines() if l.strip() and not l.startswith("#")] if p.exists() else []
        units |= {r + what for r in rows[1:] if r}
    got = collections.defaultdict(list)
    for u in sorted(units):
        got[(logcross.where(u) or [""])[0]].append(u)
    out = ["%s: %s" % (name, ", ".join(got[name])) for name, _a, _l in logcross.places() if got.get(name)]
    return "\n".join(out + (["set in no place: " + ", ".join(got[""])] if got.get("") else []))


def material(db, data, task, text, channels):
    """What the model is given besides the message: notes, configuration lines, channels and report lines that share
    a word with it."""
    keys = [w.upper() for w in words(text)]
    near = sorted(c for c in channels if any(k in c.upper() for k in keys))[:200]
    lines = []
    rows = reportdb.rows(reportdb.open_db(data), "weekly")
    if rows and keys:
        lines = [l.strip() for l in rows[0]["body"].splitlines() if any(k in l.upper() for k in keys)][:60]
    fmt = lambda ns: "\n".join("- %s, %s: %s" % (n["task"], n["item"], n["text"]) for n in ns) or "none"
    places = places_text(channels)
    named = [l for l in places.splitlines() if l.split(": ")[0].lower() in text.lower()]    # a place the message names
    return "\n\n".join([
        "TASK CHOSEN BY THE PERSON (where a note would be filed; it does not narrow a question): %s" % task,
        "MESSAGE OF THE PERSON\n" + text,
        *(["THE PLACE NAMED IN THE MESSAGE WITH ALL ITS UNITS, OF EVERY TASK (vacuum, UPS, air conditioning)\n" + "\n".join(named)] if named else []),
        "NOTES ALREADY ACCEPTED\n" + fmt(chosen(knowledge.notes(db, "accepted", reference=True), text)),
        "LINES OF SUAI'S CONFIGURATION THAT NAME A CHANNEL OR A UNIT OF THE MESSAGE\n" + (facts(text) or "none"),
        "PLACES OF THE SITE AND THE UNITS SUAI SETS IN EACH (vacuum racks and stations, UPS units, air conditioning; the units "
        "of a place are its whole line, whatever the task chosen)\n"
        + (places or "none"),
        "LEVELS OF THE ALERT MAILS (subject of the mail without '[SuAI] ', * = any text; level; mailed once only: yes = once a "
        "week, day = once a day, no = each new item; what it is. The FIRST line that matches a subject gives its level; "
        "a subject that matches none is MEDIUM)\n" + (levels_text(text) or "not given: the message does not speak of mails"),
        "LAYOUT OF THE VACUUM SYSTEM (what is connected to what, in order along each line)\n" + (layout.text() or "none"),
        "CHANNEL NAMES THAT SHARE A WORD WITH THE MESSAGE\n" + ("\n".join(near) or "none"),
        "LINES OF THE LAST WEEKLY REPORT THAT SHARE A WORD WITH THE MESSAGE\n" + ("\n".join(lines) or "none")])


def teach(db, data, task, text, channels, ask=None, on_text=None):
    """The model's reading of a message: (reply, notes). None when the model cannot answer."""
    got = read(db, data, task, text, channels, ask, on_text)
    return got[:2] if got else None


def read(db, data, task, text, channels, ask=None, on_text=None):
    """The model's reading of a message: (reply, notes, limits); notes carry 'unknown' when their item looks like a
    channel that SuAI does not read; limits are those the person states with a level ({channel, side, value, level},
    'unknown' when SuAI does not read the channel): nothing is set before the person confirms each.
    None when the model cannot answer. on_text: receives the answer while it is written."""
    ask = ask or (lambda m: llm.chat(TEACH, m, TEACH_SCHEMA, timeout=600, ctx=16384, on_text=on_text,
                                     think=False))     # someone waits: an answer in about 15 s instead of minutes
    got = ask(material(db, data, task, text, channels))
    if not got:
        return None
    notes = []
    for n in got.get("notes", [])[:3]:
        if isinstance(n, dict) and n.get("task") in TASKS and n.get("item") and n.get("text"):
            item = str(n["item"]).strip()
            notes.append({"task": n["task"], "item": item, "text": " ".join(str(n["text"]).split()),
                          "unknown": item.isupper() and "_" in item and not knowledge.matches(item, channels)})
    limits = []
    for l in (got.get("limits") or [])[:6]:
        if isinstance(l, dict) and l.get("side") in userlimits.SIDES and l.get("level") in userlimits.LEVELS and isinstance(l.get("value"), (int, float)):
            c = str(l.get("channel", "")).strip()
            limits.append({"channel": c, "side": l["side"], "value": float(l["value"]), "level": l["level"], "unknown": c not in channels})
    return str(got.get("reply", "")).strip(), notes, limits


def private(addr):
    try:
        ip = ipaddress.ip_address(addr)
    except ValueError:
        return False
    return ip.is_private or ip.is_loopback


def page_url():
    return site.get("SUAI_SITE_URL").rstrip("/") + "/knowledge.html"


def settings_url():
    return site.get("SUAI_SITE_URL").rstrip("/") + "/settings.html"


def republish(data):
    """Rebuild the knowledge page and copy the site to the web server (only changed files go)."""
    with SITE_LOCK:
        subprocess.run([sys.executable, str(ROOT / "tools" / "build_site.py"), "--data", str(data),
                        "--out", str(pathlib.Path(data) / "site"), "--knowledge-only"], cwd=str(ROOT), capture_output=True)


def back_url(f, anchor):
    """The page a decision came from (a page of the same site), else the knowledge page."""
    back = f.get("back", "")
    base = page_url().rsplit("/", 1)[0]
    return (base + "/" + back if back and "/" not in back and back.endswith(".html") else page_url()) + anchor


def form_page(title, body, back=None):
    css = ("body{font:15px/1.5 'IBM Plex Sans','Segoe UI',sans-serif;background:#f4f6f8;color:#18222d;margin:0}"
           "main{max-width:900px;margin:0 auto;padding:24px 20px;display:flex;flex-direction:column;gap:16px}"
           ".card{background:#fff;border:1px solid #c5ced8;border-radius:6px;padding:16px}h1{font-size:24px;margin:0}"
           "label{display:block;font-size:13px;color:#5b6a79;margin-top:8px}input,select,textarea{font:inherit;width:100%;box-sizing:border-box;padding:6px}"
           "textarea{min-height:70px}button{font:inherit;padding:6px 14px;margin-top:10px;cursor:pointer}.warn{color:#8a5a00}"
           "@media (prefers-color-scheme:dark){body{background:#121a23;color:#e6ecf2}.card{background:#19232e;border-color:#3a4856}}")
    css += ("main{position:relative}a.home{position:absolute;top:24px;right:20px;display:flex;align-items:center;gap:6px;"
            "color:#5b6a79;text-decoration:none;font-size:13.5px}a.home:hover{color:inherit}")
    landing = (page_url().rsplit("/", 1)[0] + "/index.html") if "/" in page_url() else "index.html"
    home = ("<a class='home' href='%s' title='SuAI: Tasks and History'><svg viewBox='0 0 24 24' width='22' height='22' aria-hidden='true'>"
            "<path fill='currentColor' d='M12 3 2 12h3v8h5v-5h4v5h5v-8h3z'/></svg><span>SuAI</span></a>" % esc(landing))
    return ("<!DOCTYPE html><html lang='en'><head><meta charset='utf-8'><meta name='viewport' content='width=device-width,initial-scale=1'>"
            "<title>%s</title><style>%s</style></head><body><main>%s<p><a href='%s'>Back to SuAI: %s</a></p><h1>%s</h1>%s</main></body></html>"
            % (esc(title), css, home, esc(back or page_url()), "settings" if back else "knowledge", esc(title), body))


def note_form(who, n, basis):
    opts = "".join("<option%s>%s</option>" % (" selected" if t == n["task"] else "", esc(t)) for t in TASKS)
    warn = "<p class='warn'>SuAI reads no channel named %s (or matching it): correct the item, or keep it if it is the name of equipment.</p>" % esc(n["item"]) if n.get("unknown") else ""
    return ("<form class='card' method='post' action='add'>%s<input type='hidden' name='who' value='%s'><input type='hidden' name='basis' value='%s'>"
            "<label>Task</label><select name='task'>%s</select><label>Item (channel name, or equipment)</label><input name='item' value='%s'>"
            "<label>What is known (one sentence; correct it as needed)</label><textarea name='text'>%s</textarea>"
            "<button>Save this note</button></form>") % (warn, esc(who, True), esc(basis, True), opts, esc(n["item"], True), esc(n["text"]))


def limit_form(who, l, reason):
    """A limit read from a message (or an empty one), for the person to check and set."""
    opt = lambda vals, now: "".join("<option%s>%s</option>" % (" selected" if v == now else "", v) for v in vals)
    warn = "<p class='warn'>SuAI reads no channel named %s: correct the name.</p>" % esc(l["channel"]) if l.get("unknown") and l.get("channel") else ""
    return ("<form class='card' method='post' action='limit-set'>%s<input type='hidden' name='who' value='%s'>"
            "<label>Channel (exact name)</label><input name='channel' value='%s' required>"
            "<label>Alert when the reading is</label><select name='side'>%s</select>"
            "<label>this value (unit of the channel)</label><input name='value' value='%s' required>"
            "<label>Level of the alert</label><select name='level'>%s</select>"
            "<label>Why (kept with the limit and written in its mail)</label><textarea name='reason'>%s</textarea>"
            "<button>Set this limit</button></form>") % (
                warn, esc(who, True), esc(l.get("channel", ""), True), opt(userlimits.SIDES, l.get("side", "above")),
                "%g" % l["value"] if l.get("value") is not None else "", opt(userlimits.LEVELS, l.get("level", "MEDIUM")), esc(reason))


LIVE_CSS = "<style>pre.raw{white-space:pre-wrap;font:12.5px/1.45 monospace;color:#5b6a79;margin:0}</style>"
LIVE_JS = ("<script>window.liveT0=Date.now();window.liveTimer=setInterval(function(){var e=document.getElementById('secs');"
           "if(e){e.textContent=Math.round((Date.now()-window.liveT0)/1000);}},1000);</script>")


class Handler(BaseHTTPRequestHandler):
    data = pathlib.Path("/var/lib/suai")
    mail = None
    channels = set()

    def log_message(self, fmt, *args):
        pass

    def send(self, code, body, kind="text/html; charset=utf-8", where=None):
        raw = body.encode()
        self.send_response(code)
        if where:
            self.send_header("Location", where)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def start_live(self, title, text):
        """Start a page at once and show the model's answer while it is written (about 15 to 30 s).
        Returns the function that adds a piece of the answer; end_live closes the page."""
        head = form_page(title, "\x00").split("\x00")[0]
        self.live_tail = form_page(title, "\x00").split("\x00")[1]
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()                                      # HTTP/1.0: no length, the page ends when the connection closes
        self.wfile.write((head + LIVE_CSS + "<div class='card'><b>Your message</b><p>%s</p></div>"
                          "<div class='card' id='live'><b>The local model is <span id='state'>reading your message</span>"
                          " (<span id='secs'>0</span> s; usually 15 to 30 s)</b>"
                          "%s<pre class='raw'>" % (esc(text), LIVE_JS)).encode())     # the pieces go in this box
        self.wfile.flush()
        first = [True]

        def piece(p):
            if first[0]:
                first[0] = False                                # a script cannot sit inside the pre: close it, reopen it
                self.wfile.write(b"</pre><script>document.getElementById('state').textContent='writing';</script><pre class='raw'>")
            self.wfile.write(esc(p).encode())
            self.wfile.flush()
        return piece

    def end_live(self, body):
        """Close the live answer and show the result (the proposed notes to save)."""
        try:
            self.wfile.write(("</pre></div><script>clearInterval(window.liveTimer);document.getElementById('live').remove();</script>"
                              + body.replace("<div class='card'><b>Your message</b>", "<div class='card' hidden><b>Your message</b>", 1)
                              + self.live_tail).encode())
        except OSError:
            pass

    def record(self, who, what):
        with open(self.data / "knowledge_actions.log", "a") as f:
            f.write("%s  %s  %s  %s\n" % (time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime()), self.client_address[0], who, what))

    def settings(self, path, f):
        """Register a person (name, address, level) or remove an address; a mail confirms it to the address."""
        from . import mailer, people
        email = f.get("email", "").strip().lower()
        cfg = mailer.load(self.mail) if self.mail else None
        domains = {a.strip().lower().rsplit("@", 1)[-1] for a in (cfg.get("to", "") if cfg else "").split(",") if "@" in a}
        domains |= {d.strip().lower() for d in (site.get("SUAI_MAIL_DOMAINS") or "").split(",") if d.strip()}
        if domains and email.rsplit("@", 1)[-1] not in domains:
            return self.send(400, form_page("Address not accepted", "<p class='card'>SuAI mails only to addresses of %s.</p>"
                                            % esc(", ".join(sorted(domains))), settings_url()))
        if path == "/unregister":
            done = people.remove(self.data, email)
            self.record("-", "removed %s from the mails" % people.mask(email))
            if done and cfg:
                self.confirm(cfg, email, "[SuAI] You no longer receive SuAI's mails",
                             "This address was removed from SuAI's mails, from the settings page (%s).\n" % self.client_address[0])
            republish(self.data)
            return self.send(303, "", where=settings_url())
        name, level = " ".join(f.get("name", "").split())[:60], f.get("level", "").upper()
        try:
            what = people.register(self.data, name, email, level)
        except ValueError as exc:
            return self.send(400, form_page("Not registered", "<p class='card'>%s.</p>" % esc(str(exc).capitalize()), settings_url()))
        self.record(name, "%s %s at level %s" % (what, people.mask(email), level))
        if cfg:
            self.confirm(cfg, email, "[SuAI] Mails at level %s" % level,
                         "Hello %s,\n\nyou receive SuAI's mails at level %s: %s.\nThe reports (weekly, monthly, short weekly mail) "
                         "come whatever the level. An alert is mailed once a week at most (a UPS on battery once a day).\nTo change the level or stop the mails: "
                         "the settings page, %s\n" % (name, level, {"HIGH": "only the alerts that need someone now",
                                                                     "MEDIUM": "also what should be looked at within the day",
                                                                     "LOW": "every alert, also the informative ones"}[level], settings_url()))
        republish(self.data)
        return self.send(303, "", where=settings_url() + "#me=" + urllib.parse.quote(name))

    def confirm(self, cfg, email, subject, body):
        from . import mailer
        try:
            mailer.send(cfg, subject, body, alert=False, to=email)
        except Exception as exc:
            self.record("-", "confirmation to %s failed: %s" % (email.split("@")[-1], exc))

    def do_GET(self):
        if not private(self.client_address[0]):
            return self.send(403, "Local network only.", "text/plain")
        if self.path.split("?")[0] == "/health":
            return self.send(200, json.dumps({"model": llm.available()}), "application/json")
        self.send(303, "", where=page_url())

    def do_POST(self):
        if not private(self.client_address[0]):
            return self.send(403, "Local network only.", "text/plain")
        n = min(int(self.headers.get("Content-Length") or 0), 20000)
        f = {k: v[0].strip() for k, v in urllib.parse.parse_qs(self.rfile.read(n).decode("utf-8", "replace")).items()}
        if self.path.split("?")[0] in ("/register", "/unregister"):
            return self.settings(self.path.split("?")[0], f)
        who = " ".join(f.get("who", "").split())[:60]
        if not who:
            return self.send(400, form_page("A name is needed", "<p class='card'>Choose your name in the box at the top of the page, "
                                            "so that each decision says who took it.</p>"))
        from . import people
        if who.lower() not in {" ".join((p.get("name") or "").split()).lower() for p in people.everyone(self.data)}:
            return self.send(403, form_page("Not registered", "<p class='card'>%s is not among the people registered on the "
                                            "<a href='%s'>settings page</a>: register there first, then choose your name.</p>" % (esc(who), settings_url())))
        path = self.path.split("?")[0]
        db = knowledge.open_db(self.data)
        try:
            if path in ("/accept", "/refuse"):
                ids = [int(x) for x in re.findall(r"\d+", f.get("id", ""))]
                state = "accepted" if path == "/accept" else "refused"
                done = knowledge.decide(db, ids, state, who=who)
                self.record(who, "%s note %s" % (state, ",".join(map(str, ids))))
                republish(self.data)
                return self.send(303, "", where=page_url() + "#note%s" % (ids[0] if ids and done else ""))
            if path in ("/tune-accept", "/tune-refuse", "/tune-revert"):
                i = int((re.findall(r"\d+", f.get("id", "")) or ["0"])[0])
                state = {"/tune-accept": "active", "/tune-refuse": "refused", "/tune-revert": "reverted"}[path]
                tdb = tuning.open_db(self.data)
                try:
                    r = {x["id"]: x for x in tuning.rows(tdb)}.get(i)
                    done = tuning.decide(tdb, i, state, who)
                finally:
                    tdb.close()
                if done:
                    self.record(who, "limit change %d %s: %s" % (i, state, tuning.describe(r)))
                    republish(self.data)
                return self.send(303, "", where=back_url(f, "#change%d" % i))
            if path == "/tune-set":                              # a person sets a threshold on the Email rules page
                file, key, field = f.get("file", ""), f.get("key", ""), f.get("field", "")
                reason = " ".join(f.get("reason", "").split())[:300]
                if not reason:
                    return self.send(400, form_page("A reason is needed", "<p class='card'>Say in a few words why the threshold changes "
                                                    "(a season, a plant change, an alert sent too often...): it is kept with the change.</p>"))
                tdb = tuning.open_db(self.data)
                try:
                    cat = tuning.catalogue()
                    why = tuning.check(cat, file, key, field, tuning._num(f.get("value", "")), person=True)
                    if why:
                        return self.send(400, form_page("Threshold not changed", "<p class='card'>%s: %s.</p>" % (esc(key), esc(why))))
                    i = tuning.propose(tdb, file, key, field, f.get("value", ""), "set by %s: %s" % (who, reason), source="person", cat=cat)
                    if i is None:                                # the same value was proposed before: take that one
                        row = tdb.execute("SELECT id FROM tunings WHERE file=? AND key=? AND field=? AND new=?",
                                          (file, key, field, tuning._num(f.get("value", "")))).fetchone()
                        i = row[0] if row else None
                    done = i is not None and tuning.decide(tdb, i, "active", who)
                finally:
                    tdb.close()
                if done:
                    self.record(who, "threshold set: %s %s = %s (%s)" % (file, key, f.get("value", ""), reason))
                    republish(self.data)
                return self.send(303, "", where=back_url(f, "#t-%s" % key))
            if path == "/limit-set":                             # a person sets a limit with the level of its alert
                channel, side, level = f.get("channel", "").strip(), f.get("side", ""), f.get("level", "")
                why = userlimits.check(channel, side, f.get("value", ""), level, who, self.channels)
                if why:
                    return self.send(400, form_page("Limit not set", "<p class='card'>%s. Go back and correct it.</p>" % esc(why)))
                ldb = userlimits.open_db(self.data)
                try:
                    i = userlimits.add(ldb, channel, side, float(f["value"]), level, who, f.get("reason", ""))
                finally:
                    ldb.close()
                self.record(who, "limit %d set: %s %s %s, %s (%s)" % (i, channel, side, f.get("value", ""), level, f.get("reason", "")[:200]))
                republish(self.data)
                return self.send(303, "", where=page_url() + "#limit%d" % i)
            if path == "/limit-withdraw":
                i = int((re.findall(r"\d+", f.get("id", "")) or ["0"])[0])
                ldb = userlimits.open_db(self.data)
                try:
                    done = userlimits.withdraw(ldb, i, who)
                finally:
                    ldb.close()
                if done:
                    self.record(who, "limit %d withdrawn" % i)
                    republish(self.data)
                return self.send(303, "", where=page_url() + "#limits")
            if path == "/add":
                task, item, text = f.get("task", ""), f.get("item", "").strip() or "general", f.get("text", "")
                if task not in TASKS or not text:
                    return self.send(400, form_page("Note not saved", "<p class='card'>A task and a sentence are needed.</p>"))
                i = knowledge.add(db, task, item, text[:600], source="person", basis=f.get("basis", "")[:600], who=who)
                self.record(who, "added note %s: %s, %s: %s" % (i, task, item, text[:200]))
                republish(self.data)
                return self.send(303, "", where=page_url() + ("#note%d" % i if i else ""))
            if path == "/ask":
                task, text = f.get("task", ""), f.get("text", "")[:3000]
                if task not in TASKS or not text:
                    return self.send(400, form_page("Nothing to ask", "<p class='card'>Choose a task and write a message.</p>"))
                if not MODEL_LOCK.acquire(blocking=False):
                    return self.send(503, form_page("The model is busy", "<p class='card'>The local model is answering someone else "
                                                    "or writing the weekly report. Go back and try again in a few minutes.</p>"))
                try:
                    self.record(who, "asked the model (%s): %s" % (task, text[:200]))
                    live = self.start_live("Teaching SuAI", text) if llm.available() else None
                    got = read(db, self.data, task, text, self.channels, on_text=live) if live else None
                finally:
                    MODEL_LOCK.release()
                basis = "worded with the local model from: " + text[:400]
                if got is None:
                    body = ("<p class='card'>The local model does not answer now. You can still save your message as a note:</p>"
                            + note_form(who, {"task": task, "item": "general", "text": text}, ""))
                else:
                    reply, notes, limits = got
                    body = "<div class='card'><b>Your message</b><p>%s</p><b>The model</b><p>%s</p></div>" % (esc(text), esc(reply) or "(no reply)")
                    body += ("<p>Proposed notes: edit them if needed, then save the ones that are right. Nothing is kept until you save it.</p>"
                             + "".join(note_form(who, n, basis) for n in notes)) if notes else "<p>No note proposed.</p>"
                    if limits:
                        body += ("<p><b>Limits read from your message.</b> Check the channel, the side, the value and the level, then set "
                                 "the ones that are right: SuAI then watches them and mails at that level. Nothing is watched until you set it.</p>"
                                 + "".join(limit_form(who, l, text[:400]) for l in limits))
                    body += "<p>Or save your message as you wrote it:</p>" + note_form(who, {"task": task, "item": "general", "text": text}, "")
                if live:
                    return self.end_live(body)
                return self.send(200, form_page("Teaching SuAI", body))
            return self.send(404, "Unknown action.", "text/plain")
        finally:
            db.close()


def main():
    p = argparse.ArgumentParser(prog="suai.knowweb")
    p.add_argument("--data", default="/var/lib/suai")
    p.add_argument("--bind", default=site.get("SUAI_KNOW_BIND") or "127.0.0.1:8090")
    p.add_argument("--mail", help="mail configuration: confirmations of registration, accepted domains")
    a = p.parse_args()
    Handler.mail = a.mail
    host, port = a.bind.rsplit(":", 1)
    Handler.data, Handler.channels = pathlib.Path(a.data), known_channels()
    print("knowledge service on %s:%s" % (host, port), flush=True)
    ThreadingHTTPServer((host, int(port)), Handler).serve_forever()


if __name__ == "__main__":
    main()
