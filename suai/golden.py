"""Golden states: which condition of a golden channel does not hold.

A golden channel of the vacuum server reads FAILURE as soon as one of its conditions fails (config/golden.csv).
This module reads the member channels (read-only, on the channel server) and names the ones that fail.
"""
import csv
import pathlib

from . import jchv

_CACHE = {}


def load(path="config/golden.csv"):
    if not pathlib.Path(path).exists():
        return {}
    out = {}
    for line in open(path):
        if line.startswith("#") or line.startswith("channel;") or ";" not in line:
            continue
        ch, conds = line.rstrip("\n").split(";", 1)
        out[ch] = [(c.split()[0], c.split()[1]) for c in conds.split("|") if len(c.split()) == 2]
    return out


def names(path="config/gauges.csv"):
    """Status channel of a gauge -> its name on the synoptic."""
    out = {}
    if pathlib.Path(path).exists():
        for g in csv.DictReader(l for l in open(path) if not l.startswith("#")):
            out[g["status"]] = g["label"] if " " in g["label"] else "%s %s" % (g["volume"].replace("CRYO", "cryotrap "), g["label"])
    return out


def failing(conds, values, labels=None):
    """Texts for the conditions that do not hold. values: channel -> raw value (string)."""
    labels, out = labels or {}, []
    for ch, want in conds:
        raw = values.get(ch)
        short = "gauge %s: %s" % (labels[ch], ch) if ch in labels else ch       # always the exact channel name
        try:
            v = float(raw)
        except (TypeError, ValueError):
            out.append("%s gives no value" % short)
            continue
        if ch.endswith("_SPEED"):
            if v < float(want):                                   # the pump must turn: stopped or slowed below the value
                out.append("%s = %g Hz (must be at least %s)" % (short, v, want))
        elif all(v != float(w) for w in want.split(",")):
            out.append("%s = %g (must be %s)" % (short, v, want.replace(",", " or ")))
    return out


def detail(channel, config="config/golden.csv"):
    """What fails now for one golden channel, as text; '' when unknown, not reachable, or nothing fails.
    The member channels of every golden state are read once and kept for the run."""
    if "values" not in _CACHE:
        _CACHE["defs"] = load(config)
        members = sorted({c for conds in _CACHE["defs"].values() for c, _ in conds})
        _CACHE["values"] = {}
        try:
            for i in range(0, len(members), 80):
                got, _ = jchv.latest(members[i:i + 80])
                _CACHE["values"].update(zip(members[i:i + 80], got))
        except Exception:
            _CACHE["values"] = None
        _CACHE["labels"] = names()
    if not _CACHE["values"] or channel not in _CACHE["defs"]:
        return ""
    return "; ".join(failing(_CACHE["defs"][channel], _CACHE["values"], _CACHE["labels"]))
