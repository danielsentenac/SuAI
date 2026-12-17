from suai.statuswatch import Tracker, build_report

DAY = 86400.0
RULES = [{"category": "Rack", "label": name, "channel": name, "rule": "in:-1|-2", "limit": ""} for name in "ABCDE"]


def feed(tr, t, **vals):
    base = {n: "0" for n in "ABCDE"}
    base.update(vals)
    return tr.update(t, RULES, base)


def test_events_and_report(tmp_path):
    tr = Tracker(tmp_path / "s.sqlite")
    feed(tr, 0, A="-2")                      # A already bad when the watch starts
    feed(tr, 10 * DAY, A="-2", B="-1")       # B starts
    feed(tr, 10 * DAY + 60, A="-2")          # B clears after a minute
    feed(tr, 12 * DAY, A="-2", B="-1", C="-1", E="NOTEXIST")
    feed(tr, 12 * DAY + 120, A="-2", C="-1", E="NOTEXIST")
    feed(tr, 12 * DAY + 1500, A="NOTEXIST", C="-1", E="NOTEXIST")   # a producer restart: A without data for a while
    feed(tr, 12 * DAY + 1600, A="-2", C="-1", E="NOTEXIST")
    assert [e["channel"] for e in tr.events()] == ["A", "B", "B", "C"]   # no data for less than 30 min is no change
    feed(tr, 12 * DAY + 1800, A="-2", C="-1", E="NOTEXIST")
    ev = tr.events()
    assert [(e["channel"], e["kind"], e["preexisting"], e["end"] is None) for e in ev] == [
        ("A", "anomaly", 1, True), ("B", "anomaly", 0, False), ("B", "anomaly", 0, False),
        ("C", "anomaly", 0, True), ("E", "nodata", 0, True)]
    assert ev[-1]["start"] == 12 * DAY                                  # the loss counts from when the data stopped

    text = build_report(ev, 14 * DAY, days=7, known_days=21)
    new, flap, rest = text.split("CAME AND WENT")[0], text.split("CAME AND WENT")[1].split("OLDER")[0], text.split("NOT YET KNOWN")[1]
    assert " C " in new and "[no data]" in new and " A " not in new
    assert "2 times" in flap
    assert " A " in rest.split("NOW CONSIDERED KNOWN")[0]          # 14 days old: not yet known

    text = build_report(ev, 22 * DAY, days=7, known_days=21)        # A crosses 21 days this week
    assert " A " in text.split("NOW CONSIDERED KNOWN")[1]
    text = build_report(ev, 30 * DAY, days=7, known_days=21)        # a week later A is no longer listed
    assert " A " not in text and "Known items not listed: 1" in text
    assert " A " in build_report(ev, 30 * DAY, days=30, known_days=21, full=True).split("ALL KNOWN ITEMS")[1]


def test_short_gaps_merged(tmp_path):
    """Spells without data recorded by the older watch are merged away when it starts (17 Dec 2026: CB_UPS1)."""
    import sqlite3
    tr = Tracker(tmp_path / "s.sqlite")
    feed(tr, 0, A="0")
    feed(tr, 100, A="-2")
    tr.mark_mailed([tr.events()[0]["id"]], 800)
    db = sqlite3.connect(str(tmp_path / "s.sqlite"))
    rows = [(5000, 5010, "nodata"), (5010, 5070, "anomaly"), (5070, 5100, "nodata"), (5100, None, "anomaly")]
    db.execute("UPDATE events SET end=5000 WHERE channel='A'")
    for s, e, k in rows:
        db.execute("INSERT INTO events (channel, category, label, kind, start, end, preexisting, first_value, last_value)"
                   " VALUES ('A', 'Rack', 'A', ?, ?, ?, 0, '-2', '-2')", (k, s, e))
    db.execute("INSERT INTO mailed VALUES (5, 9000)")
    db.commit()
    ev = Tracker(tmp_path / "s.sqlite").events()
    assert [(e["kind"], e["start"], e["end"]) for e in ev] == [("anomaly", 100, None)]
    assert db.execute("SELECT event_id, t FROM mailed").fetchall() == [(ev[0]["id"], 800)]


def test_reopen_after_restart(tmp_path):
    tr = Tracker(tmp_path / "s.sqlite")
    feed(tr, 0)
    feed(tr, 100, D="-1")
    tr2 = Tracker(tmp_path / "s.sqlite")       # restart: the open event is picked up again, not duplicated
    assert feed(tr2, 200, D="-1") == []
    assert [c[0] for c in feed(tr2, 300)] == ["cleared"]
    assert len(tr2.events()) == 1
