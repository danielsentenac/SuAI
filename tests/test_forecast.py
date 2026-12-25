import numpy as np
from suai import alertlog, forecast, people, tanks
from suai import statuswatch as sw

NOW = 1798225200.0
LIM = lambda v, side="hi", **k: dict(dict(flag="TubePumps", shelved=False, mail_s=600, lo=None, hi=None), **{side: v}, **k)


class Fake:
    def __init__(self, f): self.f = f
    def read_minutes(self, names, t0, t1):
        t = np.arange(t0, t1, 60.0)
        return {"t": t, "mean": np.column_stack([self.f(c, (t - NOW) / 3600) for c in names])}


def test_a_steady_rise_is_forecast_and_noise_a_step_or_a_cycle_is_not(tmp_path):
    rng = np.random.default_rng(1)
    rise = lambda c, h: 10 ** (-7.3 + 0.03 * h + rng.normal(0, 0.02, len(h)))         # meets 1e-7 in 10 h
    con = forecast.open_db(tmp_path); tcon = tanks.open_db(tmp_path)
    table = {"VAC_X_MG1_CH1": [LIM(1e-7)]}
    (s, body, key), = forecast.alerts(Fake(rise), tcon, con, [], NOW, table)
    assert s == "[SuAI] Forecast: pressure VAC_X_MG1_CH1 at its DMS limit in about 10 h"
    assert forecast.alerts(Fake(rise), tcon, con, [], NOW, table)                       # not sent: told again
    forecast.remember(con, [key], NOW)
    assert forecast.alerts(Fake(rise), tcon, con, [], NOW + 0, table) == []
    flat = lambda c, h: 10 ** (-7.1 + rng.normal(0, 0.05, len(h)))
    step = lambda c, h: np.where(h < -10, 1e-9, 6e-8)
    cycle = lambda c, h: 6e-8 + 3e-8 * np.sin(h * 2 * np.pi / 6)
    for f in (flat, step, cycle):
        assert forecast.trends(Fake(f), NOW, table) == []
    assert forecast.limits({"VAC_X_MG1_CH1": [LIM(1e-7, shelved=True)], "VAC_Y_MG1_CH1": [LIM(1e-7, mail_s=None)]}) == []
    assert forecast.limits({"INF_A_TE": [LIM(15.0), LIM(14.0)]}) == [("INF_A_TE", "hi", 14.0, "temperature")]


def test_a_tank_is_forecast_three_days_before_its_limit(tmp_path):
    tcon, con = tanks.open_db(tmp_path), forecast.open_db(tmp_path)
    rules = [{"channel": "VAC_NE1_LN2_LEVEL", "rule": "lt_min", "limit": "4"}]
    for hour in range(100):
        tcon.execute("INSERT INTO hourly VALUES ('NE1',?,?,1.3)", (int(NOW // 3600) - 100 + hour, 6.0 - 0.25 * hour / 24))
    level = lambda v: Fake(lambda c, h: np.full(len(h), v if "LEVEL" in c else 1.3))
    assert forecast.alerts(level(5.0), tcon, con, rules, NOW, {}) == []                 # 4 days
    (s, body, _), = forecast.alerts(level(4.6), tcon, con, rules, NOW, {})
    assert s == "[SuAI] Forecast: Nitrogen tank North End building at its DMS limit in about 2.4 days"
    assert people.level_of(s) == ("MEDIUM", False) and alertlog.task_of(s) == "NITROGEN TANKS"
    assert forecast.alerts(level(3.9), tcon, con, rules, NOW, {}) == []                 # below: its own mail


def test_an_o2_alarm_is_mailed_at_once_and_an_error_code_is_not(tmp_path):
    tr = sw.Tracker(tmp_path / "s.sqlite")
    add = lambda ch, t, v: tr.db.execute("INSERT INTO events (channel,label,category,kind,start,first_value,last_value,preexisting)"
                                         " VALUES (?,?,'O2 Sensor','anomaly',?,?,?,1)", (ch, ch, t, v, v))
    add("VAC_NE_O2_ALARM", NOW, "1"); add("VAC_WE_O2_ALARM", NOW, "-1")
    assert tr.o2_due(NOW + 5) == []
    due = tr.o2_due(NOW + 10)
    assert [d[1] for d in due] == ["VAC_NE_O2_ALARM"]
    s, body = sw.o2_mail(due, {"VAC_NE_O2_ALARM": "1", "VAC_NE_O2_BASEROOM_DOWN": "18.2"})
    assert s == "[SuAI] O2 ALARM: North End building" and "18.2 %" in body
    assert people.level_of(s) == ("HIGH", False) and alertlog.task_of(s) == "O2 SENSORS"
    tr.mark_mailed([due[0][0]], NOW + 10)
    add("VAC_NE_O2_ALARM", NOW + 600, "1")                                              # off and on again
    assert tr.o2_due(NOW + 700) == []
