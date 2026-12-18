"""Site settings: addresses that differ from one installation to another.

Values come from the environment, else from the file site.conf at the top of the project
(see site.conf.example), else from the generic placeholders below."""
import os
import re
import time
import pathlib

DEFAULTS = {
    "SUAI_SERVLET_URL": "http://channel-server.example:8081/jchv/jchv",
    "SUAI_LOGBOOK_URL": "https://logbook.example/site/",
}


def read(path):
    out = {}
    if pathlib.Path(path).exists():
        for line in open(path):
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                key, value = line.split("=", 1)
                out[key.strip()] = value.strip()
    return out


def get(name, path=None):
    if name in os.environ:
        return os.environ[name]
    path = path or pathlib.Path(__file__).resolve().parent.parent / "site.conf"
    return read(path).get(name, DEFAULTS.get(name, ""))


def logbook_link(entry):
    """Address of one logbook entry."""
    return get("SUAI_LOGBOOK_URL").rstrip("/") + "/report/%d" % int(entry)


def cited(text):
    """Lines listing the address of every logbook entry (#12345) named in a text, in the order met; [] if none."""
    import re
    ids = list(dict.fromkeys(re.findall(r"#(\d{4,6})\b", text)))
    return ["LOGBOOK ENTRIES CITED"] + ["  #%s  %s" % (i, logbook_link(i)) for i in ids] if ids else []


def linked(escaped):
    """HTML text with every #12345 turned into a link to that logbook entry."""
    import re
    return re.sub(r"#(\d{4,6})\b", lambda m: '<a href="%s" target="_blank" rel="noopener">#%s</a>' % (logbook_link(m.group(1)), m.group(1)), escaped)


_D = r"\d{1,2} [A-Z][a-z]{2}(?: \d{4})? \d{1,2}:\d{2}"
_WHEN = (  # (pattern, label of the date in the column); the whole match leaves the text
    (re.compile(r"^(%s) UTC, " % _D), "%s"),                                         # "15 Dec 09:38 UTC, SAS: ..."
    (re.compile(r"\s*\[(%s), ([^\]]+)\]" % _D), "%s, %s"),                           # "[15 Dec 07:04, 2.2 h]"
    (re.compile(r" \(first on (%s) UTC\)" % _D), "since %s"),
    (re.compile(r", (already(?: [^,;]*?)? when SuAI started watching it),? (%s) UTC" % _D), "since %s"),
    (re.compile(r",? last(?: answer)? on (%s) UTC" % _D), "last %s"),
    (re.compile(r",? (?:on )?since (%s) UTC" % _D), "since %s"),
    (re.compile(r", (already (?:on|so) when the period starts),? (%s) UTC" % _D), "since %s"),
    (re.compile(r" on (%s) UTC" % _D), "%s"),
    (re.compile(r" since (\d{1,2} [A-Z][a-z]{2} \d{4})$"), "since %s"),             # "no clean data since 30 Nov 2026"
)


def split_when(text, t=None, now=None):
    """(the date of an anomaly for its own column, its text without it). The first date of the text goes to the column
    (with its word: "last", "since"); a repeat of it leaves the text; another date stays in the text, as "at HH:MM" when
    on the same day. When the text has no date: the time of the item, or "now" for a state of the moment."""
    found = []
    for rx, label in _WHEN:
        for m in rx.finditer(text):
            if not any(m.start() < e and s0 < m.end() for s0, e, _l, _m in found):
                found.append((m.start(), m.end(), label, m))
    found.sort(key=lambda f: f[0])
    col, out, pos = None, "", 0
    for s0, e, label, m in found:
        g = m.groups()
        when = g[-1] if label == "since %s" and len(g) == 2 else g[0]
        keep = ", %s" % g[0] if label == "since %s" and len(g) == 2 else ""      # "already ... when SuAI started watching it"
        out += text[pos:s0]
        pos = e
        if col is None:
            col = (label % tuple(x.lstrip("0") for x in g)) if not keep else "since %s" % when.lstrip("0")
            out += keep
        elif when.split()[:2] == col.split()[-2 if len(col.split()) > 2 else 0:][:2] or when in col:
            out += keep                                                              # the same time again
        else:
            day0 = re.search(r"\d{1,2} [A-Z][a-z]{2}", col)
            same = day0 and when.lstrip("0").startswith(day0.group(0).lstrip("0"))
            out += keep + (" at %s" % when.split()[-1] if same else " on %s" % when.lstrip("0"))
    out += text[pos:]
    if col is None and t is not None and t > 1e9:                    # an item without a time (0) has no date
        col = "now" if now is not None and abs(now - t) < 120 else \
            time.strftime("%d %b" if t % 86400 == 0 else "%d %b %H:%M", time.gmtime(t)).lstrip("0")    # a daily item: its day
    return ([col] if col else []), out.strip()
