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
