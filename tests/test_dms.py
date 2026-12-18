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
