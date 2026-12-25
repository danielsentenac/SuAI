import numpy as np
from suai import alertlog, forecast, people, tanks
from suai import statuswatch as sw

NOW = 1798225200.0
LIM = lambda v, side="hi", **k: dict(dict(flag="TubePumps", shelved=False, mail_s=600, lo=None, hi=None, eq=None), **{side: v}, **k)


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


def test_a_tank_that_the_weekly_refill_reaches_in_time_is_not_forecast(tmp_path):
    tcon, con = tanks.open_db(tmp_path), forecast.open_db(tmp_path)
    rules = [{"channel": "VAC_NE1_LN2_LEVEL", "rule": "lt_min", "limit": "4"}]
    h0 = int(NOW // 3600)

    def fill(until, skip_last=False):                   # 0.25 m3 a day, refilled to 6.5 every 168 h; the last refill 5.5 days ago
        tcon.execute("DELETE FROM hourly")
        for h in range(h0 - 40 * 24, h0 - until):
            since = (h - (h0 - 132)) % 168
            if skip_last and h >= h0 - 132:
                since = h - (h0 - 300)
            tcon.execute("INSERT INTO hourly VALUES ('NE1',?,?,1.3)", (h, 6.5 - 0.25 * since / 24))
    fill(0)
    assert abs(forecast.usual_refill(tcon, "NE1", NOW) - (h0 + 36) * 3600) <= 2 * 3600            # in a day and a half
    level = lambda v: Fake(lambda c, h: np.full(len(h), v if "LEVEL" in c else 1.3))
    assert forecast.tanks_due(level(4.7), tcon, rules, NOW) == []          # limit in 2.8 days, the refill in 1.5: silent
    due = forecast.tanks_due(level(4.3), tcon, rules, NOW)                 # limit in 1.2 days: before the refill
    assert [d[0] for d in due] == ["NE1"] and "usual refill" in forecast.alerts(level(4.3), tcon, con, rules, NOW, {})[0][1]
    fill(0, skip_last=True)                                                # the refill of 5.5 days ago did not come
    assert forecast.usual_refill(tcon, "NE1", NOW) is None
    (tmp_path / "x").mkdir()
    assert "No usual refill is expected" in forecast.alerts(level(4.7), tcon, forecast.open_db(tmp_path / "x"), rules, NOW, {})[0][1]


def test_a_reading_that_starts_to_swing_is_told_and_one_event_is_not(tmp_path):
    from suai import swing
    rng = np.random.default_rng(2)
    table = {"VAC_X_PT01": [LIM(10.0)], "VAC_Y_V21ST": [LIM(1.1)], "INF_A_UPS_UBCL": [LIM(60.0, "lo")]}
    assert sorted(swing.limits(table)) == ["VAC_X_PT01"]
    quiet = lambda c, h: 5.4 + 0.3 * np.sin(h * 9) + rng.normal(0, 0.05, len(h))
    wild = lambda c, h: np.where(h > -7, 6.5 + 3.3 * np.sin(h * 9), quiet(c, h))
    event = lambda c, h: np.where((h > -3) & (h < -1.5), 9.5, quiet(c, h))        # one event of 1.5 h: a refill, a test
    step = lambda c, h: quiet(c, h) + np.where(h > -5, 3.0, 0.0)
    assert swing.unsteady(Fake(quiet), NOW, table) == [] and swing.unsteady(Fake(event), NOW, table) == []
    assert swing.unsteady(Fake(step), NOW, table) == []
    (c, lo, hi, ulo, uhi, limit, share), = swing.unsteady(Fake(wild), NOW, table)
    assert c == "VAC_X_PT01" and hi > 9 and uhi < 6 and limit == 10 and share > 0.9
    con = forecast.open_db(tmp_path)
    (s, body, keys), = swing.alerts(Fake(wild), con, NOW, table)
    assert s == "[SuAI] Unsteady reading (vacuum): X_PT01" and "usually between" in body
    assert people.level_of(s) == ("MEDIUM", False) and alertlog.task_of(s) == "VACUUM"
    forecast.remember(con, keys, NOW)
    assert swing.alerts(Fake(wild), con, NOW + 3600, table) == []
    assert swing.group("INF_TB_CHILLER_OUT_PRES") == "HVAC" and swing.group("VAC_CB3_LN2_BAR") == "nitrogen tank"
