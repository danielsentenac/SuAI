import numpy as np

from suai import alertlog, forecast, people, pressurewatch as pw, repeats

NOW = 1.7e9 + 96 * 3600
G = [dict(channel="VAC_TOWERIB_MG1_CH4", status="VAC_TOWERIB_MG1_CH4ST", volume="IB", label="G51", state="0"),
     dict(channel="VAC_TUBEMC_PR2", status="VAC_TUBEMC_PR2ST", volume="MC", label="MC tube PR2", state="0"),
     dict(channel="VAC_TOWERMC_MG1_CH4", status="VAC_TOWERMC_MG1_CH4ST", volume="MC", label="G51", state="0")]


def series(level=1.4e-8, dips=(), noise=0.004, step=None, hours=96, seed=1):
    """One reading a minute. dips: (hours before NOW, relative depth, minutes); step: (hours before NOW, factor)."""
    rng = np.random.default_rng(seed)
    t = NOW - 60.0 * np.arange(hours * 60)[::-1]
    p = level * np.exp(rng.normal(0, noise, len(t)))
    for ago, depth, minutes in dips:
        x = (t - (NOW - ago * 3600)) / 60.0
        p = p * (1 + depth * np.clip(np.minimum(x / 8.0, (minutes - x) / 12.0), 0, 1))     # down in 8 min, back in 12
    if step:
        p = np.where(t >= NOW - step[0] * 3600, p * step[1], p)
    return t, p


class Fake:
    def __init__(self, cols):
        self.cols = cols

    def read_minutes(self, names, t0, t1):
        t = next(iter(self.cols.values()))[0]
        sel = (t >= t0) & (t <= t1)
        a = np.column_stack([self.cols[n][1][sel] if n in self.cols else np.zeros(sel.sum()) for n in names])   # status 0 = valid
        return {"t": t[sel], "mean": a, "min": a, "max": a}


def config(tmp_path):
    (tmp_path / "gauges.csv").write_text("channel,status,volume,label,state,ok,watch\n" + "".join(
        "%s,%s,%s,%s,%s,,\n" % (g["channel"], g["status"], g["volume"], g["label"], g["state"]) for g in G))
    (tmp_path / "separation.csv").write_text("valve,a,b,name,closed\n")
    return str(tmp_path)


def test_a_dip_that_comes_back_is_a_transient_and_a_step_is_not():
    t, p = series(dips=[(30, -0.12, 50)])
    (e,) = repeats.transients(t, p, np.ones(len(t), bool))
    assert e["sign"] == -1 and -0.14 < e["depth"] < -0.10 and 35 <= e["minutes"] <= 50
    assert abs(e["start"] - (NOW - 30 * 3600)) < 600 and abs(e["level"] - 1.4e-8) < 2e-10
    t, p = series(step=(30, 1.46))                                   # the level changes and stays: a new level
    assert repeats.transients(t, p, np.ones(len(t), bool)) == []
    t, p = series(dips=[(30, 0.2, 40)])                              # upward too
    assert [e["sign"] for e in repeats.transients(t, p, np.ones(len(t), bool))] == [1]
    t, p = series(dips=[(30, -0.03, 50)])                            # 3 %: too small
    assert repeats.transients(t, p, np.ones(len(t), bool)) == []
    t, p = series(dips=[(30, -0.12, 3)])                             # 3 minutes: too short
    assert repeats.transients(t, p, np.ones(len(t), bool)) == []
    t, p = series(noise=0.05, dips=[(30, -0.12, 50)])                # a noisy gauge: 12 % is inside its scatter
    assert repeats.transients(t, p, np.ones(len(t), bool)) == []
    t, p = series(dips=[(0.3, -0.12, 50)])                           # still away when the data end: not judged yet
    assert repeats.transients(t, p, np.ones(len(t), bool)) == []


def test_readings_not_to_trust_are_left_out():
    t, p = series(dips=[(30, -0.12, 50)])
    ok = np.abs(t - (NOW - 29.6 * 3600)) > 3600                      # the gauge status is not OK during the dip
    assert repeats.transients(t, p, ok) == []


def test_three_dips_alike_are_told_once_and_a_gauge_that_joins_is_told_with_the_first(tmp_path):
    cfg = config(tmp_path)
    con = forecast.open_db(tmp_path)
    ib = series(dips=[(60, -0.14, 55), (48, -0.12, 50)])
    quiet = series(2.5e-7, seed=3)
    store = Fake({"VAC_TOWERIB_MG1_CH4": ib, "VAC_TOWERMC_MG1_CH4": quiet, "VAC_TUBEMC_PR2": series(1.9e-8, seed=4)})
    assert repeats.alerts(store, con, NOW, cfg) == []                # two dips: not yet a repetition
    ib = series(dips=[(60, -0.14, 55), (48, -0.12, 50), (40, -0.13, 52)])
    store.cols["VAC_TOWERIB_MG1_CH4"] = ib
    ((s, body, keys),) = repeats.alerts(store, con, NOW, cfg)
    assert s == "[SuAI] Repeated pressure dips: IB G51" and keys == ["repeat:VAC_TOWERIB_MG1_CH4:dip"]
    assert "3 dips of about 14 % for about" in body and "level 1.40e-08 mbar" in body
    assert people.level_of(s) == ("MEDIUM", False) and alertlog.task_of(s) == "VACUUM"
    forecast.remember(con, keys, NOW)
    assert repeats.alerts(store, con, NOW + 3600, cfg) == []         # told once for as long as it goes on
    store.cols["VAC_TUBEMC_PR2"] = series(1.9e-8, dips=[(60, -0.07, 40), (48, -0.07, 40), (40, -0.07, 40)], seed=4)
    ((s, body, keys),) = repeats.alerts(store, con, NOW + 7200, cfg)
    assert s == "[SuAI] Repeated pressure dips: MC tube PR2" and "3 of them at the same moments as IB G51" in body
    assert "Already told and still repeating:\n  IB G51" in body


def test_one_dip_or_dips_of_other_sizes_or_far_apart_are_not_a_repetition(tmp_path):
    cfg = config(tmp_path)
    con = forecast.open_db(tmp_path)
    for dips in ([(30, -0.12, 50)],                                              # a single event
                 [(85, -0.12, 50), (40, -0.12, 50), (10, -0.12, 50)]):           # the first one is older than the window
        store = Fake({"VAC_TOWERIB_MG1_CH4": series(dips=dips)})
        assert repeats.alerts(store, con, NOW, cfg) == []
    t, p = series(dips=[(60, -0.07, 50), (48, -0.5, 50), (40, 0.3, 50)])         # three events, nothing in common
    found = repeats.transients(t, p, np.ones(len(t), bool))
    assert len(found) == 3 and repeats.series(found, NOW) == []


def test_over_a_period_for_the_pages(tmp_path):
    cfg = config(tmp_path)
    store = Fake({"VAC_TOWERIB_MG1_CH4": series(dips=[(60, -0.14, 55), (48, -0.12, 50), (40, -0.13, 52)])})
    (r,) = repeats.over(store, NOW - 80 * 3600, NOW, cfg)
    assert r["channel"] == "VAC_TOWERIB_MG1_CH4" and r["sign"] == -1 and len(r["items"]) == 3
    assert repeats.line(r).startswith("IB G51 (VAC_TOWERIB_MG1_CH4): 3 dips of about 14 % for about 4")
    assert repeats.over(store, NOW - 45 * 3600, NOW, cfg) == []      # one dip only in the last 45 hours


def test_gauges_outside_the_pressure_watch_are_followed_at_any_pressure_but_not_in_air(tmp_path):
    (tmp_path / "gauges_more.csv").write_text(
        "# the other gauges\nchannel,status,label\nVAC_REMOTESCROLL_MG1_CH4,VAC_REMOTESCROLL_MG1_CH4ST,Remote scroll MG1 CH4\n"
        "VAC_CRYOLINKIB_Gs5,,IB cryolink Gs5\nVAC_TOWERIB_MG1_CH4,VAC_TOWERIB_MG1_CH4ST,listed twice\n")
    three = [(40, -0.12, 45), (22, -0.13, 45), (5, -0.12, 45)]
    store = Fake({"VAC_TOWERIB_MG1_CH4": series(), "VAC_TUBEMC_PR2": series(seed=2), "VAC_TOWERMC_MG1_CH4": series(seed=3),
                  "VAC_REMOTESCROLL_MG1_CH4": series(level=1.8e-3, dips=three, seed=4),        # a primary line, far from UHV
                  "VAC_CRYOLINKIB_Gs5": series(level=1017.0, dips=three, seed=5)})             # in air: not a measurement
    assert [g["label"] for g in repeats.more(config(tmp_path))] == ["Remote scroll MG1 CH4", "IB cryolink Gs5", "listed twice"]
    m, gauges, labels = repeats.read(store, NOW - 96 * 3600, NOW, config(tmp_path))
    assert len(gauges) == 5 and labels["VAC_TOWERIB_MG1_CH4"] == "IB G51" and labels["VAC_REMOTESCROLL_MG1_CH4"] == "Remote scroll MG1 CH4"
    (r,) = repeats.repeating(store, NOW, config(tmp_path))
    assert r["label"] == "Remote scroll MG1 CH4" and r["sign"] == -1 and len(r["items"]) == 3
    assert repeats.more(str(tmp_path / "nowhere")) == []                                         # no table: the gauges of the pressure watch only
