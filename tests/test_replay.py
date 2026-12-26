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


def test_a_turbo_pump_in_standby_at_its_standby_speed_does_not_break_its_rule():
    t = 1.8e9 + 60 * np.arange(6)
    speed = np.array([600, 401, 401, 300, 401, 0.0])
    stand = np.array([0, 1, 1, 1, 0, 1.0])
    cols = {"VAC_LINK_PR_P21_SPEED": (speed, speed), "VAC_LINK_PR_P21STYST": (stand, stand), "VAC_LINK_PR_P21_FSPEED": (np.full(6, 400.0),) * 2}
    rule = [{"channel": "VAC_LINK_PR_P21_SPEED", "category": "TurboSpeed", "label": "x", "rule": "lt_min", "limit": "550"}]
    assert replay.extra_channels(rule) == ["VAC_LINK_PR_P21STYST", "VAC_LINK_PR_P21_FSPEED"]
    db = sqlite3.connect(":memory:")
    replay.run(db, rule, t, cols)
    assert db.execute("SELECT broken, events FROM rules").fetchone() == (3, 1)          # slowed below it, not in standby, stopped
    del cols["VAC_LINK_PR_P21STYST"]                                                    # no standby status in the archive: the plain rule
    replay.run(db, rule, t, cols)
    assert db.execute("SELECT broken FROM rules").fetchone() == (5,)
