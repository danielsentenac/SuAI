import numpy as np

from suai import leakwatch as lw

P = "VAC_LINK_PR_RGAGe4"
NAMES = [P + "_028", P + "_032", P + "_018", P + "_RUNNING", "VAC_VALVEBIGNI_ST"]


def minutes(first_day, ndays, air=lambda d: 1.0, valve=None, running=None):
    """Per-minute data for whole days: air(d) scales masses 28 and 32, water falls slowly."""
    t = lw.DAY0 + first_day * 86400 + 60.0 * np.arange(ndays * 1440)
    d = (t - lw.DAY0) / 86400
    rng = np.random.default_rng(1)
    a = np.array([air(x) for x in d])
    mean = np.column_stack([1e-9 * a * (1 + 0.01 * rng.standard_normal(len(t))),
                            5e-11 * a * (1 + 0.01 * rng.standard_normal(len(t))),
                            2e-9 * np.exp(-(d - first_day) / 200),
                            np.ones(len(t)) if running is None else running(d),
                            np.ones(len(t)) if valve is None else valve(d)])
    return t, mean, mean.copy(), mean.copy()


def test_valve_glitch_is_not_a_change_but_a_real_closure_is():
    t = 60.0 * np.arange(10)
    glitch = np.array([1, 1, 0, 0, 1, 1, 3, 1, 1, 1.0])
    assert lw.valve_changes(t, glitch, glitch) == []
    real = np.array([1, 1, 0, 2, 2, 2, 2, 0, 1, 1.0])
    assert lw.valve_changes(t, real, real) == [(60.0, 180.0), (360.0, 480.0)]


def test_daily_values_skip_rga_off_and_valve_windows():
    off = lambda d: np.where((d >= 101) & (d < 102), 0.0, 1.0)             # RGA off all day 101
    closed = lambda d: np.where((d >= 103.5) & (d < 103.6), 2.0, 1.0)      # valve closed 2.4 h on day 103
    t, mean, lo, hi = minutes(100, 6, valve=closed, running=off)
    values, present, changes = lw.daily_values(t, NAMES, mean, lo, hi)
    assert len(changes) == 2
    v = values[P]
    assert 101 not in v and present[P][101] == 1440
    assert v[100][3] == 1440 and v[102][3] == 1440
    assert v[103][3] == 12 * 60 - 61              # clean until 1 h before the last open minute, nothing after
    assert v[104][3] < 1440 and v[105][3] == 1440  # 12 h recovery runs into day 104
    assert abs(v[100][0] / 1e-9 - 1) < 0.01


def test_days_with_a_volume_valve_closed_are_masked():
    shut = lambda d: np.where((d >= 101.2) & (d < 104.3), 2.0, 1.0)
    t, mean, lo, hi = minutes(100, 6, valve=shut)
    values, _, _ = lw.daily_values(t, NAMES, mean, lo, hi)
    assert 102 not in values[P] and 103 not in values[P] and 105 in values[P]


def test_unused_running_channel_name_in_the_request_is_ignored():
    t, mean, lo, hi = minutes(100, 2)
    nan = np.full((len(t), 1), np.nan)
    names = NAMES[:3] + [P + "_Control", "VAC_VALVEBIGNI_ST", P + "_RUNNING"]
    mean[:, 3] = 2                                    # this RGA reports its state as _Control = 2
    args = [np.hstack([x, nan]) for x in (mean, mean, mean)]
    values, _, _ = lw.daily_values(t, names, *args)
    assert sorted(values[P]) == [100, 101]


def test_dead_filament_readings_are_stuck():
    from suai.leak import stuck
    q = 1.55e-11
    m28 = [q, 0, 2 * q, 0.5 * q, 0, 1.0e-10, 5.08e-11, 1.82e-11]
    m32 = [q, q, q, q, 0, 1.5e-11, 6.24e-12, 1.92e-11]
    m18 = [q, 0, 3 * q, q, 0, 4.0e-09, 3.32e-11, 1.76e-11]     # last: flat spectrum, no real peaks
    assert list(stuck(m28, m32, m18)) == [True, True, True, True, True, False, False, True]


def test_seed_then_buffer_days_and_alarm_on_a_growing_leak(tmp_path):
    leak_air = lambda d: 1 + 0.01 * max(d - 160, 0)                         # +1 % per day from day 160
    w = lw.Watch(tmp_path / "leak.sqlite")
    t, mean, lo, hi = minutes(100, 75, air=leak_air)
    values, _, _ = lw.daily_values(t, NAMES, mean, lo, hi)
    assert w.seed(values) == 75
    quiet = {r["prefix"]: r for r in w.evaluate(159)}[P]
    assert quiet["status"] == "quiet"
    assert w.transitions(w.evaluate(159), 0) == []
    t, mean, lo, hi = minutes(173, 4, air=leak_air)
    values, present, _ = lw.daily_values(t, NAMES, mean, lo, hi)
    assert w.update(values, present, 173, 176) == 4
    assert w.source(P, 176) == "buffer" and w.source(P, 172) == "archive"
    assert w.seed({P: {176: (9.0, 9.0, 9.0, 1)}}) == 0                      # the archive never replaces the buffer
    res = w.evaluate(176)
    r = {x["prefix"]: x for x in res}[P]
    assert r["status"] == "alarm" and "ALARM since" in r["text"]
    news = w.transitions(res, 1.0)
    assert [n[0] for n in news] == ["PR link"] and "possible air leak" in news[0][1]
    assert w.transitions(res, 2.0) == []                                     # told once
    assert {x["prefix"]: x for x in res}["VAC_TOWERBS_RGAGd4"]["status"] == "silent"
    assert "PR link" in lw.summary(res, 176, w.recent_events(0))


def test_full_buffer_day_without_clean_value_removes_the_day(tmp_path):
    w = lw.Watch(tmp_path / "leak.sqlite")
    w.seed({P: {50: (1.0, 1.0, 1.0, 300)}})
    w.update({P: {}}, {P: {50: 600}}, 50, 50)
    assert w.source(P, 50) == "archive"       # buffer saw only part of the day: keep the archive value
    w.update({P: {}}, {P: {50: 1440}}, 50, 50)
    assert w.source(P, 50) is None


def test_mass_14_is_stored_when_recorded(tmp_path):
    t, mean, lo, hi = minutes(100, 2)
    names = NAMES + [P + "_014"]
    col = np.full((len(t), 1), 7e-11)
    values, _, _ = lw.daily_values(t, names, np.hstack([mean, col]), np.hstack([lo, col]), np.hstack([hi, col]))
    assert values[P][100][4] == 7e-11 and lw.daily_values(t, NAMES, mean, lo, hi)[0][P][100][4] is None
    w = lw.Watch(tmp_path / "leak.sqlite")
    w.seed(values); w.seed({P: {90: (1.0, 1.0, 1.0, 300)}})
    d, m28, m32, m18, m14 = w.series(P, 101)
    assert list(d) == [90, 100, 101] and np.isnan(m14[0]) and m14[1] == 7e-11


def test_archives_of_the_same_period_are_joined(tmp_path):
    for name, cols, gps in (("a", ["X", "Y"], [100, 160, 220]), ("b", ["Z"], [160, 220, 280])):
        (tmp_path / name).mkdir()
        v = np.arange(len(gps) * len(cols), dtype=float).reshape(len(gps), len(cols))
        np.savez(tmp_path / name / "trend_1.npz", gps=np.array(gps), names=np.array(cols), vmean=v, vmin=v, vmax=v)
    t, names, mean, lo, hi = lw.load_archives([str(tmp_path / "a"), str(tmp_path / "b")])
    assert names == ["X", "Y", "Z"] and len(t) == 2 and mean.tolist() == [[2, 3, 0], [4, 5, 1]]


def test_an_analyser_switched_back_on_is_no_longer_without_spectrum_after_three_good_days(tmp_path):
    from suai import leakwatch
    w = leakwatch.Watch(tmp_path / "leak.sqlite")
    rga = "VAC_LINK_PR_RGAGe4"

    def fill(last, bad_until):                   # 21 days: the same baseline on 28, 32 and 18, then a real spectrum
        w.con.execute("DELETE FROM daily")
        for d in range(last - 20, last + 1):
            v = (1.8e-11, 1.85e-11, 1.7e-11) if d <= bad_until else (2e-10, 4e-11, 4e-10)
            w.con.execute("INSERT INTO daily (rga, day, m28, m32, m18, n, source, m14) VALUES (?,?,?,?,?,?,?,?)", (rga, d, *v, 1440, "t", 1e-11))
        w.con.commit()
        return next(r for r in w.evaluate(last) if r["prefix"] == rga)

    assert fill(700, 700)["status"] == "stuck"                                   # filament off all along
    assert fill(700, 698)["status"] == "stuck"                                   # two good days: not yet
    r = fill(700, 697)                                                           # three good days in a row, 18 bad before
    assert r["status"] != "stuck" and "spectrum back since" in r["text"] and "judged from" in r["text"]
