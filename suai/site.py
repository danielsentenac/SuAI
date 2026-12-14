"""Site settings: addresses that differ from one installation to another.

Values come from the environment, else from the file site.conf at the top of the project
(see site.conf.example), else from the generic placeholders below."""
import os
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
