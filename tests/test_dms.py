import pathlib

from suai import dms, status

CONFIG = pathlib.Path(__file__).resolve().parent.parent / "config"


def test_parse_forms():
    p = dms.parse
    assert p("VAC_TUBELAL1200W..MG1_CH1 < 1e-08") == dict(channel="VAC_TUBELAL1200W_MG1_CH1", func="", window=None, lo=None, hi=1e-08, eq=None)
    assert p("22.4 > mean(HVAC..MCB_1_HOT_TE,60) > 21.6")["lo"] == 21.6 and p("22.4 > mean(HVAC..MCB_1_HOT_TE,60) > 21.6")["window"] == 60
    assert p("0.9 < VAC_X..V21ST < 1.1")["hi"] == 1.1 and p("VAC_X..ST = 1")["eq"] == 1
    assert p("delta(INF..TB_CHILLER_L_CURR,1800) > 0") is None and p("exist(INF..DAQ_1m_TE) > 0") is None


def test_bound_leaves_out_sensor_ranges_and_takes_the_strictest():
    assert dms.bound("INF_MCB_HALL_TE", "hi") == 21.9                  # not the 100 of the Sensors flag
    assert dms.bound("VAC_TOWERMC_P51W", "hi") == 50                    # 50 (TowerPumps) rather than 55 (RemDryPMP)
    assert "OK when" in dms.summary("VAC_TUBELAL1200W_MG1_CH1") and dms.summary("NOT_A_CHANNEL") == ""


def test_rules_follow_the_dms(tmp_path, monkeypatch):
    rules = {(r["channel"], r["label"]): r for r in status.load_rules(CONFIG / "status_rules.csv")}
    assert rules[("VAC_TUBEMC_P21PWR", "TUBEMC P21")]["limit"] == "20"
    assert rules[("INF_W600_UPS_UBCL", "W600 UPS: battery charge below 80 %")]["limit"] == "80"
    copy = tmp_path / "dms_limits.csv"                                   # the DMS moves a limit: the rule follows
    copy.write_text((CONFIG / "dms_limits.csv").read_text().replace("VAC_TUBEMC..P21PWR < 20", "VAC_TUBEMC..P21PWR < 25"))
    monkeypatch.setenv("SUAI_DATA", str(tmp_path))
    rules = {(r["channel"], r["label"]): r for r in status.load_rules(CONFIG / "status_rules.csv")}
    assert rules[("VAC_TUBEMC_P21PWR", "TUBEMC P21")]["limit"] == "25" and rules[("VAC_TUBEMC_P21PWR", "TUBEMC P21")]["csv_limit"] == "20"


def test_daily_update_logs_changes(tmp_path):
    grid = ('<div class="slabel r">Vacuum</div><div class="cell g">Tank</div><div class="slabel g">PSL</div><div class="cell g">ML</div>')
    level = {"v": 10}
    asked = []

    def get(url):
        asked.append(url)
        if url.endswith("ajax_DMSpage.php"):
            return {"grid": grid}
        return {"sub_flags": [{"name": "TankLN2", "alarms": [{"type": "mail", "recipients": ["PERSON_SMS"], "persistence_s": 300}]}],
                "condition_flags": [{"sub_flag": "TankLN2", "threshold": "mean(VAC..CB3_LN2_LEVEL,10) > %d" % level["v"], "shelved": False}]}
    (tmp_path / "dms_limits.csv").write_text("\n".join(dms.fetch("http://dms.example", get)) + "\n")
    assert not any("f=ML" in u for u in asked)                           # only the VACUUM and INFRASTRUCTURES rows
    assert "PERSON" not in (tmp_path / "dms_limits.csv").read_text()     # recipients are not copied
    assert dms.update(tmp_path, "http://dms.example", get) == []
    level["v"] = 12
    found = dms.update(tmp_path, "http://dms.example", get)
    assert found == ["changed, flag Tank: mean(VAC..CB3_LN2_LEVEL,10) > 10  ->  mean(VAC..CB3_LN2_LEVEL,10) > 12"]
    assert dms.recent_changes(tmp_path)[0][1] == found[0]
    assert "changes of the last 7 days" in dms.chapter(tmp_path, [])


def test_red_conditions_of_the_dms_are_followed_and_set_against_suai(tmp_path):
    import sqlite3
    T = 1798225200.0
    st = lambda color, cond="VAC_A..P21_SPEED > 550", shelved=False: dict(flag="TubePumps", sub_flag="Pumps", condition=cond, color=color, value="1",
                                                                         shelved=shelved, mail_s=600)
    dms.record(tmp_path, [st("r", "VAC_Z..G21 < 1e-07")], T - 300)                  # red at the first reading: start unknown
    dms.record(tmp_path, [st("g"), st("r", "VAC_Z..G21 < 1e-07")], T)
    dms.record(tmp_path, [st("r"), st("r", "VAC_Z..G21 < 1e-07")], T + 300)
    dms.record(tmp_path, [st("r", "VAC_A..P21_SPEED > 500")], T + 1500)             # the limit moves: the same spell goes on
    db = dms.state_db(tmp_path)
    assert db.execute("SELECT channel, start, end, before FROM reds ORDER BY start").fetchall() == [
        ("VAC_Z_G21", T - 300, T + 1500, 1), ("VAC_A_P21_SPEED", T + 300, None, 0)]
    db.close()
    dm = sqlite3.connect(str(tmp_path / "dmsmail.sqlite"))
    dm.execute("CREATE TABLE breaks(key TEXT PRIMARY KEY, start REAL, seen REAL, value TEXT, told REAL)")
    dm.execute("INSERT INTO breaks VALUES ('VAC_A_P21_SPEED above 550', ?, ?, '1', ?)", (T + 290, T + 600, T + 600))
    dm.commit()
    got = dms.spoke_first(tmp_path, T - 3600, T + 3600, [dict(channel="VAC_A_P21_SPEED")])
    assert len(got) == 2 and "that turned red in the period" in got[0] and got[0].endswith(": 1; followed since 25 Dec 18:55 UTC")
    assert "mail of the DMS due 19:15 | SuAI mailed 25 Dec 19:10 (5 min before the DMS)" in got[1]
    dms.record(tmp_path, [], T + 1800)
    dms.record(tmp_path, [st("r", "VAC_B..X > 1")], T + 9000)                        # after two hours without reading
    db = dms.state_db(tmp_path)
    assert db.execute("SELECT before, end FROM reds WHERE channel='VAC_B_X'").fetchone() == (1, None)
    assert db.execute("SELECT end FROM reds WHERE channel='VAC_A_P21_SPEED'").fetchone() == (T + 1800,)


def test_a_yellow_condition_shows_its_warning_limit_and_the_copy_keeps_the_alarm_limit(tmp_path):
    grid = '<div class="slabel r">Vacuum</div><div class="cell g">CryoTrap</div>'
    now = {"lt": ("40 < VAC_LN2WE..LT01_PS_LEVEL < 60", "g"), "a": ("VAC_TOWERBS_RGAGd4..018 < 1e-07", "g"), "b": ("VAC_TOWERBS_RGAGd4..028 < 1e-07", "g")}

    def get(url):
        if url.endswith("ajax_DMSpage.php"):
            return {"grid": grid}
        return {"sub_flags": [{"name": "S", "alarms": [{"type": "mail", "persistence_s": 300}]}],
                "condition_flags": [{"sub_flag": "S", "threshold": t, "color": c, "shelved": False} for t, c in now.values()]}
    dms.update(tmp_path, "http://dms.example", get)
    now["lt"] = ("45 < VAC_LN2WE..LT01_PS_LEVEL < 55", "y")                       # yellow: the page shows the warning limit
    now["b"] = ("VAC_TOWERBS_RGAGd4..028 < 1e-08", "y")
    assert dms.update(tmp_path, "http://dms.example", get) == []                  # no change of the alarm limits
    text = (tmp_path / "dms_limits.csv").read_text()
    assert "40 < VAC_LN2WE..LT01_PS_LEVEL < 60" in text and "RGAGd4..028 < 1e-07" in text and "RGAGd4..018 < 1e-07" in text
    now["a"] = ("VAC_TOWERBS_RGAGd4..018 < 5e-08", "g")                           # a real change, on one mass only
    assert dms.update(tmp_path, "http://dms.example", get) == ["changed, flag CryoTrap: VAC_TOWERBS_RGAGd4..018 < 1e-07  ->  VAC_TOWERBS_RGAGd4..018 < 5e-08"]
    assert dms.shape("mean(VAC..CB3_LN2_LEVEL,10) > 10") == "mean(VAC..CB3_LN2_LEVEL,#) > #" and dms.shape("1.5 > X..Y2 > -3e-2") == "# > X..Y2 > #"


def test_changes_undone_at_a_later_reading_are_folded_into_one_line():
    from suai import dms
    log = [("2026-12-19 02:30", "changed, flag O2_Sensors: mean(VAC..CB_O2_ZONE_B_H170,60) > 20  ->  mean(VAC..CB_O2_ZONE_B_H170,60) > 19"),
           ("2026-12-22 02:30", "changed, flag CryoTrap: VAC_CRYOLINKIB..T7 < 100  ->  VAC_CRYOLINKIB..T7 < 82"),
           ("2026-12-22 02:30", "changed, flag CryoTrap: VAC_CRYOLINKDET..TL < 115  ->  VAC_CRYOLINKDET..TL < 80.5"),
           ("2026-12-23 02:30", "changed, flag CryoTrap: VAC_CRYOLINKIB..T7 < 82  ->  VAC_CRYOLINKIB..T7 < 100"),
           ("2026-12-24 02:30", "new, flag X: something else")]
    out = dms.folded(log)
    assert len(out) == 4 and out[0] == log[0] and out[2] == log[2] and out[3] == log[4]      # real changes and other lines kept
    assert out[1][0] == "2026-12-22 02:30" and out[1][1].startswith("not a change, flag CryoTrap: VAC_CRYOLINKIB..T7 < 100  and  VAC_CRYOLINKIB..T7 < 82")
    assert "2 readings, until 2026-12-23 02:30" in out[1][1]
