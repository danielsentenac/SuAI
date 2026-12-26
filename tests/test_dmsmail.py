from suai import alertlog, dms, dmsmail, people

T = 1798225200.0                                                             # 25 Dec 2026 19:00 UTC
LIM = lambda ch, **k: dict(dict(channel=ch, flag="TubePumps", sub_flag="", shelved=False, mail_s=600, lo=None, hi=None, eq=None), **k)
RULES = [dict(channel="VAC_A_P21_SPEED", category="TurboSpeed"), dict(channel="VAC_A_V21ST", category="Valve"),
         dict(channel="VAC_B_MG1_CH1", category="Pressure"), dict(channel="VAC_CB3_LN2_LEVEL", category="Tank"),
         dict(channel="VAC_C_P21_SPEED", category="TurboSpeed"), dict(channel="VAC_D_P21_SPEED", category="TurboSpeed"), dict(channel="INF_X_UPS_UBCL", category="UPS")]


def test_dms_limits_are_mailed_once_a_day_before_the_dms(tmp_path, monkeypatch):
    table = {"VAC_A_P21_SPEED": [LIM("VAC_A_P21_SPEED", lo=590.0)], "VAC_A_V21ST": [LIM("VAC_A_V21ST", lo=0.9, hi=1.1)],
             "VAC_B_MG1_CH1": [LIM("VAC_B_MG1_CH1", hi=1e-7)], "VAC_CB3_LN2_LEVEL": [LIM("VAC_CB3_LN2_LEVEL", lo=10.0)],
             "VAC_C_P21_SPEED": [LIM("VAC_C_P21_SPEED", lo=590.0, shelved=True)], "VAC_D_P21_SPEED": [LIM("VAC_D_P21_SPEED", lo=590.0)], "INF_X_UPS_UBCL": [LIM("INF_X_UPS_UBCL", lo=60.0)]}
    monkeypatch.setattr(dms, "limits", lambda ch, path=None: table.get(ch, []))
    conds = dmsmail.conditions(RULES)
    assert sorted(c["channel"] for c in conds.values()) == ["VAC_A_P21_SPEED", "VAC_A_V21ST", "VAC_B_MG1_CH1", "VAC_D_P21_SPEED"]
    w = dmsmail.Watch(tmp_path / "d.sqlite")
    ok = {"VAC_A_P21_SPEED": "600", "VAC_A_V21ST": "1", "VAC_B_MG1_CH1": "1e-9", "VAC_D_P21_SPEED": "600"}
    bad = dict(ok, VAC_A_P21_SPEED="0")

    def run(t0, t1, values):
        for t in range(int(t0), int(t1) + 1, 10):
            w.update(t, conds, values)
            d = w.due(t, conds, values)
            if d:
                w.told(t, d[0])
                return t, d
        return None
    assert run(T, T + 200, bad) is None and run(T + 210, T + 220, ok) is None       # short: nothing
    assert run(T + 300, T + 500, bad) is None
    w.update(T + 520, conds, dict(bad, VAC_A_V21ST="2"))
    t, (new, known) = run(T + 530, T + 700, dict(bad, VAC_A_V21ST="2"))
    assert t == T + 600 and [k.split()[0] for k, *_ in new] == ["VAC_A_P21_SPEED", "VAC_A_V21ST"] and known == []
    s, body = dmsmail.mail(new, known, conds)
    assert s == "[SuAI] DMS limits: A_P21_SPEED, A_V21ST" and "DMS: OK when above 590" in body and "0.9 to 1.1" in body
    assert people.level_of(s) == ("MEDIUM", False) and alertlog.task_of(s) == "VACUUM"
    # a later break of the same day is mailed too, GAP after the mail before; 7:00 in Rome = 6:00 UTC
    monkeypatch.setattr(dmsmail, "MAX_A_DAY", 2)
    p = dict(bad, VAC_B_MG1_CH1="6e-8")
    t, (new, known) = run(T + 700, T + 3000, p)
    assert t == T + 600 + dmsmail.GAP and [(k.split()[0], still) for k, _, _, still in new] == [("VAC_B_MG1_CH1", True)]
    assert [k.split()[0] for k, *_ in known] == ["VAC_A_P21_SPEED"]
    assert "Still out, told before: A_P21_SPEED = 0." in dmsmail.mail(new, known, conds)[1]
    # after MAX_A_DAY mails the next break waits for the morning, even when it is over by then
    assert run(T + 3000, T + 3600, ok) is None
    assert run(T + 3610, T + 4200, dict(bad, VAC_A_V21ST="2", VAC_D_P21_SPEED="0")) is None
    assert run(T + 4210, T + 11 * 3600 - 10, bad) is None
    t, (new, known) = run(T + 11 * 3600, T + 12 * 3600, bad)
    assert t == T + 11 * 3600 and [(k.split()[0], still) for k, _, _, still in new] == [("VAC_D_P21_SPEED", False)]
    # what stands is not told again; a missing reading is no break
    for d in range(1, 4):
        assert run(T + d * 86400, T + d * 86400 + 900, bad) is None
    assert dmsmail.broken(conds["VAC_A_P21_SPEED above 590"], None) is None
    assert run(T + 4 * 86400, T + 4 * 86400 + 900, ok) is None                      # back for more than a day, then out again
    assert run(T + 6 * 86400, T + 6 * 86400 + 900, bad)[0] == T + 6 * 86400 + 300


def test_every_condition_added_from_the_dms_is_followed_and_1_or_below_accepts_1():
    from suai import status, statuswatch as sw
    assert not dmsmail.broken(dict(dms.parse("mean(VAC_X..P61ST,60) <= 1")), "1")
    assert dmsmail.broken(dict(dms.parse("mean(VAC_X..P61ST,60) <= 1")), "2")
    rules = status.load_rules("config/status_rules.csv")
    ch = {r["channel"] for r in rules}
    assert {"VAC_CRYOLINKIB_T1", "VAC_REMOTESCROLL_PR1ST", "VAC_TILTMETER_PR4", "HVAC_FCIB_HP1_OUT_TE", "INF_COB_FARM_TE"} <= ch
    new = [r for r in rules if r["category"] in ("Air handling", "Pump state", "Temperature", "Pressure", "Cryotrap")]
    assert len({(r["channel"], r["label"]) for r in new}) == len(new)                      # events are kept by channel and label
    fan = next(r for r in rules if r["channel"] == "HVAC_INJ_FREQ_IN")
    assert status.breaks(fan["rule"], "0", fan["limit"]) and fan["category"] in sw.HVAC_CATEGORIES      # a stopped fan is no gap
    flow = next(r for r in rules if r["channel"] == "INF_NEB_HEATER_REFL_FLOW")
    assert status.breaks(flow["rule"], "0", flow["limit"]) is False and sw.hvac_after(flow["category"], flow["channel"]) == 30


def test_a_turbo_pump_in_standby_is_not_a_break_unless_it_slows_further(tmp_path, monkeypatch):
    from suai import status
    table = {"VAC_A_P21_SPEED": [LIM("VAC_A_P21_SPEED", lo=550.0)], "VAC_C_P21_SPEED": [LIM("VAC_C_P21_SPEED", lo=550.0)]}
    monkeypatch.setattr(dms, "load", lambda *a, **k: table)
    conds = dmsmail.conditions(RULES)
    w = dmsmail.Watch(tmp_path / "d.sqlite")
    values = {"VAC_A_P21_SPEED": "401", "VAC_A_P21STYST": "1", "VAC_C_P21_SPEED": "401", "VAC_C_P21STYST": "0"}
    for dt in (0, 400, 800):
        since = w.update(T + dt, conds, values)
    assert [conds[k]["channel"] for k in since] == ["VAC_C_P21_SPEED"]          # A is in standby, C is not
    since = w.update(T + 900, conds, dict(values, VAC_A_P21_SPEED="120"))
    assert sorted(conds[k]["channel"] for k in since) == ["VAC_A_P21_SPEED", "VAC_C_P21_SPEED"]      # standby, but far too slow
    assert status.standby_speed("VAC_A_P21_SPEED", "401", "550", {"VAC_A_P21STYST": "1"})
    sb = lambda speed, wanted: status.standby_speed("VAC_A_P21_SPEED", speed, "550", {"VAC_A_P21STYST": "1", "VAC_A_P21_FSPEED": wanted})
    assert sb("401", "400") and sb("520", "546") and not sb("401", "546") and not sb("300", "400")      # each pump its own standby speed
    assert "VAC_A_P21_FSPEED" in __import__("suai.statuswatch").statuswatch.watched_channels(RULES[:1], {})
    assert not status.standby_speed("VAC_A_P21_SPEED", "401", "550", {}) and not status.standby_speed("VAC_A_V21ST", "0", "1", {"VAC_A_V21STYST": "1"})
    assert "VAC_A_P21STYST" in __import__("suai.statuswatch").statuswatch.watched_channels(RULES[:1], {})


def test_an_rga_peak_below_its_dms_limit_is_not_told_but_a_gauge_is_told_from_half(monkeypatch):
    rules = [dict(channel="VAC_TOWERBS_RGAGd4_018", category="Pressure"), dict(channel="VAC_B_MG1_CH1", category="Pressure")]
    table = {"VAC_TOWERBS_RGAGd4_018": [LIM("VAC_TOWERBS_RGAGd4_018", hi=1e-8)], "VAC_B_MG1_CH1": [LIM("VAC_B_MG1_CH1", hi=1e-7)]}
    monkeypatch.setattr(dms, "load", lambda *a, **k: table)
    conds = {c["channel"]: c for c in dmsmail.conditions(rules).values()}
    assert not dmsmail.broken(conds["VAC_TOWERBS_RGAGd4_018"], "6.64043E-9") and dmsmail.broken(conds["VAC_TOWERBS_RGAGd4_018"], "1.2E-8")
    assert dmsmail.broken(conds["VAC_B_MG1_CH1"], "6E-8")


def test_an_analyser_whose_main_peaks_are_noise_around_zero_is_not_measuring(monkeypatch):
    from suai import status
    monkeypatch.setattr(status, "NEGATIVE", {})
    monkeypatch.setattr(status, "_SEEN", {})
    monkeypatch.setattr(status, "_SCAN", {})
    bs, t = "VAC_TOWERBS_RGAGd4_", 1_000_000.0
    assert status.analyser(bs + "018") == "VAC_TOWERBS_RGAGd4" and status.analyser(bs + "Control") is None
    good = lambda i: {bs + "018": "2.%03de-07" % i, bs + "028": "3e-08", bs + "099": "-1e-13"}
    noise = lambda i: {bs + "018": "2.%03de-07" % i, bs + "028": "-2.6E-8" if i % 2 else "3e-08"}
    for i in range(40):                                          # a working analyser, one stray negative reading
        assert not status.not_measuring(bs + "018", dict(good(i), **({bs + "028": "-1e-12"} if i == 7 else {})), t + 60 * i)
    t += 2400 + status.RGA_WINDOW
    assert not any(status.not_measuring(bs + "018", noise(1), t + 10 * i) for i in range(60))       # one scan read 60 times: one reading
    assert any(status.not_measuring(bs + "018", noise(i), t + 600 + 60 * i) for i in range(60))     # noise around zero
    t += 600
    subject, body = status.analyser_mail("VAC_TOWERBS_RGAGd4", noise(1), t + 3600)
    assert subject == "[SuAI] Gas analyser: TOWERBS RGAGd4 not measuring, filament possibly broken" and "filament may be broken" in body
    from suai import people
    assert people.level_of(subject)[0] == "MEDIUM" and people.level_of("[SuAI] Gas analyser: TOWERBS RGAGd4 measures again")[0] == "LOW"
    t += 3600
    assert status.not_measuring(bs + "018", good(0), t)                                              # positive now: too soon
    assert not status.not_measuring("VAC_TUBE1200W_RGAGa5_018", {"VAC_TUBE1200W_RGAGa5_018": "1e-11"}, t)   # another analyser
    assert not status.not_measuring("VAC_TOWERBS_G21", {"VAC_TOWERBS_G21": "-1"}, t)                 # not an analyser
    for i in range(1, 6 * 60 + 5):                                # filament replaced: positive for the whole window
        last = status.not_measuring(bs + "018", good(i), t + 60 * i)
    assert not last and not status.NEGATIVE
