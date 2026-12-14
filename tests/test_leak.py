import numpy as np

from suai.leak import detect


def series(n=120, seed=0):
    rng = np.random.default_rng(seed)
    days = np.arange(n) + 0.5
    m28 = 1e-9 * (1 + 0.02 * rng.standard_normal(n))
    m32 = 5e-11 * (1 + 0.04 * rng.standard_normal(n))
    m18 = 2e-9 * np.exp(-days / 200) * (1 + 0.02 * rng.standard_normal(n))  # water cleaning up
    return days, m28, m32, m18


def test_quiet_system_with_falling_water_gives_no_alarm():
    for seed in range(5):
        _, alarms = detect(*series(seed=seed))
        assert alarms == []


def test_growing_air_leak_is_caught_within_two_weeks():
    days, m28, m32, m18 = series()
    grow = np.clip(days - 70, 0, None) * 0.01          # +1 % per day from day 70, on both air peaks
    _, alarms = detect(days, m28 * (1 + grow), m32 * (1 + grow), m18)
    assert len(alarms) == 1 and 70 <= alarms[0]["start"] <= 84 and alarms[0]["end"] is None


def test_gain_drift_on_all_masses_gives_no_alarm():
    days, m28, m32, m18 = series()
    gain = 1 + np.clip(days - 70, 0, None) * 0.01       # everything rises together: ratio unchanged
    _, alarms = detect(days, m28 * gain, m32 * gain, m18 * gain)
    assert alarms == []


from suai.leak import detect_trend, stuck


def test_trend_quiet_and_gain_drift_give_no_alarm():
    for seed in range(5):
        days, m28, m32, m18 = series(seed=seed)
        assert detect_trend(days, m28, m32, m18)[1] == []
        gain = 1 + np.clip(days - 70, 0, None) * 0.01
        assert detect_trend(days, m28 * gain, m32 * gain, m18 * gain)[1] == []


def test_trend_catches_slow_leak_and_keeps_alarm_while_it_grows():
    days, m28, m32, m18 = series(n=150)
    grow = np.exp(np.clip(days - 70, 0, None) * 0.01)   # +1 % per day, compounding
    _, alarms = detect_trend(days, m28 * grow, m32 * grow, m18)
    assert len(alarms) == 1 and 70 <= alarms[0]["start"] <= 90 and alarms[0]["end"] is None


def test_trend_ignores_a_single_step():
    days, m28, m32, m18 = series()
    step = np.where(days > 70, 4.0, 1.0)               # power-cut-like step, then flat
    assert detect_trend(days, m28 * step, m32 * step, m18)[1] == []


def test_stuck_readings_are_flagged_and_do_not_alarm():
    days = np.arange(60) + 0.5
    same = np.full(60, 1.55e-11)
    assert stuck(same, same, same).all()
    assert detect_trend(days, same, same, same)[1] == []


def test_mass_14_alone_rising_is_seen_and_missing_days_do_not_matter():
    days = np.arange(60.0)
    rng = np.random.default_rng(3)
    base = lambda v: v * (1 + 0.01 * rng.standard_normal(60))
    m28, m32, m18 = base(1e-9), base(2e-10), base(5e-9)
    m14 = base(7e-11) * (1 + 0.012 * np.maximum(days - 30, 0))       # nitrogen fragment growing from day 30
    assert detect_trend(days, m28, m32, m18)[1] == []
    rows, alarms = detect_trend(days, m28, m32, m18, m14)
    assert len(alarms) == 1 and rows[-1]["ev"][14]["high"] and not rows[-1]["ev"][28]["high"]
    part = m14.copy(); part[:50] = np.nan                            # recorded only on the last 10 days
    rows, alarms = detect_trend(days, m28, m32, m18, part)
    assert alarms == [] and rows[-1]["ev"][14]["reason"] == "not enough clean positive data"
