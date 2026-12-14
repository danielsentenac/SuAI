"""Instrument status rules, taken from the Vacuum Supervisor app's notification conditions.

A rule file (config/status_rules.csv) has one row per channel: category, label, channel, rule, limit.
`evaluate` returns the rows whose current value breaks the rule. Values that are missing or invalid
("---", 255, NOTEXIST, TIMOUT, NaN) are reported separately as "no data", never as an anomaly.
"""
import csv
import math

from . import jchv

INVALID = {"---", "255", "...", ""}


def load_rules(path):
    with open(path, newline="") as f:
        return list(csv.DictReader(f))


def _num(v):
    try:
        x = float(str(v).replace(" ", "").replace(",", "."))
    except (TypeError, ValueError):
        return None
    return None if math.isnan(x) else x


def breaks(rule, value, limit=""):
    """True if `value` breaks `rule`; None if the value is missing or invalid."""
    s = "" if value is None else str(value).strip()
    x = _num(s)
    if x is None or s in INVALID or x == 255 or "NOTEXIST" in s or "TIMOUT" in s:
        return None
    if rule.startswith("in:"):
        return any(x == float(c) for c in rule[3:].split("|"))
    if rule == "ne0":
        return x != 0
    if rule == "ne1":
        return x != 1
    if rule == "negative":
        return x < 0
    if rule == "ge_max":
        return x >= float(limit)
    if rule == "lt_min":
        return x < float(limit)
    raise ValueError("unknown rule " + rule)


def evaluate(rules, values):
    """values: dict channel -> raw value. Returns (anomalies, nodata) as lists of (rule row, value)."""
    bad, nodata = [], []
    for r in rules:
        v = values.get(r["channel"])
        b = breaks(r["rule"], v, r.get("limit", ""))
        if b is None:
            nodata.append((r, v))
        elif b:
            bad.append((r, v))
    return bad, nodata


def main():
    import argparse
    p = argparse.ArgumentParser(description="Evaluate the status rules on live servlet values (read-only).")
    p.add_argument("--rules", default="config/status_rules.csv")
    a = p.parse_args()
    rules = load_rules(a.rules)
    names = sorted({r["channel"] for r in rules})
    vals, gps = jchv.fetch(names)
    bad, nodata = evaluate(rules, dict(zip(names, vals)))
    print("gps %s: %d rules, %d anomalies, %d without data" % (gps, len(rules), len(bad), len(nodata)))
    for r, v in bad:
        print("ANOMALY  %-14s %-34s %-40s = %s" % (r["category"], r["label"], r["channel"], v))
    for r, v in nodata:
        print("no data  %-14s %-34s %-40s = %s" % (r["category"], r["label"], r["channel"], v))


if __name__ == "__main__":
    main()
