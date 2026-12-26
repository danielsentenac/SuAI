import sqlite3

import numpy as np

from suai import replay


def test_a_rule_is_judged_on_the_extremes_of_each_minute():
    lo, hi = np.array([1, 1, 0, np.nan, 255, 2.0]), np.array([1, 3, 1, np.nan, 255, 2.0])
    bad, seen = replay.broken("in:0|3", "", lo, hi)
    assert list(bad) == [False, True, True, False, False, False] and list(seen) == [True, True, True, False, False, True]
    assert list(replay.broken("ge_max", "2", lo, hi)[0]) == [False, True, False, False, False, True]
    assert list(replay.broken("lt_min", "1", lo, hi)[0]) == [False, False, True, False, False, False]
    assert list(replay.broken("ne1", "", lo, hi)[0]) == [False, True, True, False, False, True]
    assert replay.runs([False, True, True, False, True]) == [(1, 2), (4, 4)]


def test_events_and_the_summary_of_each_rule():
    t = 1.8e9 + 60 * np.arange(1000)
    state = np.ones(1000)
    state[100:110] = 3
    state[500:503] = 3
    cols = {"VAC_X_V1ST": (state, state), "VAC_Y_V1ST": (np.zeros(1000), np.zeros(1000)), "VAC_Z_V1ST": (np.full(1000, np.nan),) * 2}
    rules = [{"channel": c, "category": "Valve", "label": c, "rule": "in:0|3", "limit": ""} for c in list(cols) + ["VAC_ABSENT"]]
    db = sqlite3.connect(":memory:")
    assert replay.run(db, rules, t, cols, "VACUUM") == 3
    db.row_factory = sqlite3.Row
    got = {r["channel"]: r for r in db.execute("SELECT * FROM rules")}
    assert (got["VAC_X_V1ST"]["events"], got["VAC_X_V1ST"]["broken"], got["VAC_X_V1ST"]["longest"]) == (2, 13, 10)
    assert [replay.kind_of(got[c]) for c in cols] == ["events", "standing", "no data"]
    assert "2 ev" in replay.report(db) and "1 standing" in replay.report(db)
