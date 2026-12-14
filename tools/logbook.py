#!/usr/bin/env python3
"""Download the public logbook listing for a date range and print one line per entry.

usage: logbook.py FROM TO [--body N] [--grep REGEX]     (dates as YYYY-MM-DD)
"""
import argparse
import html
import pathlib
import re
import sys
import time
import urllib.parse
import urllib.request

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))
from suai import site  # noqa: E402

BASE = site.get("SUAI_LOGBOOK_URL")


def fetch(params):
    url = BASE + "?" + urllib.parse.urlencode(params)
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=60) as r:
        return r.read().decode("utf-8", "replace")


def text(fragment):
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", fragment))).strip()


def parse(page):
    out = []
    for art in re.findall(r'<article class="lb-report" id="report-(\d+)".*?</article>', page, re.S):
        pass
    for m in re.finditer(r'<article class="lb-report" id="report-(\d+)"(.*?)</article>', page, re.S):
        rid, a = int(m.group(1)), m.group(2)
        chip = re.search(r'class="lb-chip"[^>]*>(.*?)</a>', a, re.S)
        when = re.search(r'fa-clock i"></i>([^<]+)<', a)
        author = re.search(r'class="lb-author"[^>]*>([^<]+)<', a)
        title = re.search(r'class="lb-report-title">(.*?)</h2>', a, re.S)
        body = re.search(r'class="lb-report-body">(.*?)</div>\s*(?:<button|<div class="lb-|$)', a, re.S)
        out.append({"id": rid, "section": text(chip.group(1)).replace("›", ">") if chip else "",
                    "when": when.group(1).strip() if when else "", "author": author.group(1) if author else "",
                    "title": text(title.group(1)) if title else "", "body": text(body.group(1)) if body else ""})
    return out


def entries(date_from, date_to):
    first = fetch({"from": date_from, "to": date_to})
    pages = re.search(r'name="p"[^>]*max="(\d+)"', first)
    n = int(pages.group(1)) if pages else 1
    out = parse(first)
    for p in range(2, n + 1):
        time.sleep(1)
        out += parse(fetch({"from": date_from, "to": date_to, "p": p}))
    seen, uniq = set(), []
    for e in out:
        if e["id"] not in seen:
            seen.add(e["id"])
            uniq.append(e)
    return sorted(uniq, key=lambda e: e["id"])


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("date_from")
    ap.add_argument("date_to")
    ap.add_argument("--body", type=int, default=0, help="characters of body text to print")
    ap.add_argument("--grep", help="only entries whose section, title or body matches this regex (case-insensitive)")
    args = ap.parse_args()
    for e in entries(args.date_from, args.date_to):
        blob = " ".join((e["section"], e["title"], e["body"]))
        if args.grep and not re.search(args.grep, blob, re.I):
            continue
        print("#%d | %s | %s | %s | %s" % (e["id"], e["when"], e["section"], e["author"], e["title"]))
        if args.body and e["body"]:
            print("     " + e["body"][:args.body])
