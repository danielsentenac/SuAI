import re
import numpy as np

from suai import o2watch, tanks
from suai.statuswatch import task_report

DAY = 86400.0


def test_tank_refills_consumption_and_warning(tmp_path):
    hours = np.arange(24 * 20)
    level = 20.0 - 0.5 * (hours % 168) / 24.0                      # loses 0.5 a day, filled every 7 days
    level[100:105] = -6.4                                          # sensor out
    t = 3600.0 * np.repeat(hours, 60) + 60.0 * np.tile(np.arange(60), len(hours))
    rows = tanks.hourly(t, np.repeat(level, 60), np.full(len(t), 1.3))
    assert len(rows) == len(hours) - 5
    con = tanks.open_db(tmp_path)
    tanks.save(con, "CB3", rows)
    m = tanks.measure(con, "CB3", 0, 20 * DAY)
    assert [f[0] for f in m["fills"]] == [167, 335] and abs(m["rate"] - 0.5) < 0.02 and tanks.warnings(m) == []
    text = tanks.section(con, 20 * DAY, 20)
    assert "Central Building: level" in text and "consumption: 0.50 m3 per day" in text and "North End building: no data" in text
    m["level"] = 1.0
    assert len(tanks.warnings(m)) == 1 and "LEVEL LOW" in tanks.warnings(m)[0] and "lasts" not in text


def test_o2_ageing(tmp_path):
    mk = lambda n, **k: dict(station="CB", sensor=n, channel="VAC_CB_O2_" + n, installed=k.get("installed", ""))
    sensors = [mk("A", installed="1971-01-01"), mk("B"), mk("C"), mk("D")]
    con = o2watch.open_db(tmp_path)
    days = np.arange(0, 700, 7)
    step = lambda d: 20.3 if d < 350 else 20.9 - 2.0 * (d - 350) / 365.25         # calibrated on day 350, then loses 2 % a year
    o2watch.save(con, {"VAC_CB_O2_A": {int(d): 20.9 for d in days}, "VAC_CB_O2_B": {int(d): step(d) for d in days},
                       "VAC_CB_O2_C": {int(d): 20.9 for d in days[-3:]}, "VAC_CB_O2_D": {int(d): 28.3 for d in days}})
    got = {a["sensor"]: a for a in o2watch.ageing(con, sensors, 700)}
    assert got["A"]["since"] is None and abs(got["A"]["drift"]) < 0.01 and got["A"]["age"] == 700 - 365
    assert got["B"]["since"] == 350 and abs(got["B"]["drift"] + 2.0) < 0.01 and got["C"]["drift"] is None
    text = o2watch.section(type("S", (), {"read_minutes": lambda *a: {"t": [], "mean": np.zeros((0, 0)), "min": np.zeros((0, 0)), "max": np.zeros((0, 0))}})(),
                           con, sensors, 700 * 86400.0, 7)
    assert "on 1 of 4 sensors" in text and "D (28.3 %): READING NOT PLAUSIBLE" in text and "B (19.0 %): lost 1.9 % in 343 days (2.0 % per year)" in text
    assert "no sensor older than 14 months" in text and "3 without a date" in text
    t = 60.0 * np.arange(1440)
    med = o2watch.daily_medians(t, ["X", "Y"], np.column_stack([np.full(1440, 20.5), np.zeros(1440)]))
    assert med == {"X": {0: 20.5}, "Y": {}}


def test_report_is_organised_by_task():
    ev = lambda ch, cat: dict(id=1, channel=ch, category=cat, label=ch, kind="anomaly", start=13 * DAY, end=None, preexisting=0, first_value="2", last_value="2")
    text = task_report([ev("V1", "Valve"), ev("C1", "Instrument com"), ev("X1", "Something new")],
                       {"VACUUM": [("Leaks", "leak text\n")], "NITROGEN TANKS": [("Tanks", "tank text\n")]}, 14 * DAY)
    order = [text.index(x) for x in ("TASK 1: VACUUM", "--- Leaks ---", "--- Valves ---", "--- Communication statuses ---",
                                     "TASK 2: CLEAN ROOMS", "TASK 3: O2 SENSORS", "TASK 4: NITROGEN TANKS", "tank text", "OTHER STATUSES")]
    assert order == sorted(order)
    valves = text.split("--- Valves ---")[1].split("---")[0]
    assert "V1" in valves and "C1" not in valves and "CAME AND WENT" not in valves
    assert "nothing to report" in text.split("--- Instrument statuses ---")[1].split("---")[0]


def test_tank_evolution_shows_a_rising_use(tmp_path):
    hours = np.arange(24 * 365 * 3)
    level, v = np.empty(len(hours)), 20.0
    for k, h in enumerate(hours):                                  # use grows from 0.5 to 0.8 m3 a day; filled when at 15
        v -= (0.5 + 0.1 * h / (24 * 365.0)) / 24.0
        if v < 15:
            v = 20.0
        level[k] = v
    con = tanks.open_db(tmp_path)
    tanks.save(con, "CB3", [(int(h), float(x), 1.3) for h, x in zip(hours, level)])
    rows, trend = tanks.evolution(con, "CB3", hours[-1] * 3600.0)
    assert len(rows) >= 11 and 0.08 < trend["slope"] < 0.12 and trend["last"] > trend["first"] + 0.15
    assert abs(rows[5]["delivered"] - rows[5]["used"]) < 0.12 and trend["refills_last"] > trend["refills_first"]
    assert "over" in tanks.evolution_lines(con, "CB3", hours[-1] * 3600.0)[-1]


def test_logbook_entries_get_their_address():
    from suai import site
    base = site.get("SUAI_LOGBOOK_URL").rstrip("/")
    assert site.cited("door at 10:55, logbook #70300 and #70336; again #70300") == ["LOGBOOK ENTRIES CITED", "  #70300  %s/report/70300" % base, "  #70336  %s/report/70336" % base]
    assert site.cited("valve #12 moved") == [] and '<a href="%s/report/70300"' % base in site.linked("see #70300")


def test_general_power_outage_is_recognised_from_the_logbook(tmp_path):
    import calendar
    from suai import siteevents
    t = lambda d, h=12: calendar.timegm((2026, 11, d, h, 0, 0))
    e = lambda i, d, section, title, body: dict(id=i, t=t(d), section=section, title=title, body=body)
    log = [e(1, 13, "Detector Operation > Operations Report", "Operator Report", "ITF unavailable due to the uncontrolled shutdown of Wednesday, Nov 11, 2026. Deviator replaced on Thursday, Nov. 12."),
           e(2, 13, "Electronics and Software > Shutdown/restart", "PDUs", "done to prevent damage while recovering from the power outage"),
           e(3, 16, "Environmental Monitoring > Environmental Monitoring", "EMS recovery", "off since the power outage on November 11. As in the previous power outage on February 28, 2026."),
           e(4, 17, "Infrastructures > Electrical installation", "Lack of electrical power supply on the Technical Building", "On November 11 the network failed."),
           e(5, 9, "AdV-TCS > CO2", "laser power", "we reduced the power of the CH"),
           e(6, 14, "IT infrastructure > Computing", "one machine", "a power cut of rack 3 this morning")]
    found = siteevents.detect(log)
    assert len(found) == 1 and found[0]["kind"] == "GENERAL POWER OUTAGE" and found[0]["day"] == t(11) // 86400
    assert found[0]["operator"] == 1 and set(found[0]["entries"]) == {1, 2, 3, 4, 6}
    assert siteevents.detect(log[4:]) == []                         # one entry from one section is not a site event
    con = siteevents.open_db(tmp_path)
    for x in log:
        con.execute("INSERT INTO logbook VALUES (?,?,?,?,?)", (x["id"], x["t"], x["section"], x["title"], x["body"]))
    siteevents.refresh(con, t(18), fetch=False)
    assert "GENERAL POWER OUTAGE on Wed 11 Nov 2026" in siteevents.report_section(tmp_path, t(9), t(16))
    late = siteevents.report_section(tmp_path, t(14), t(21))
    assert "before this period" in late and "Operator report #1" in late
    assert siteevents.report_section(tmp_path, calendar.timegm((2026, 12, 7, 0, 0, 0)), calendar.timegm((2026, 12, 14, 0, 0, 0))) == ""


def test_gauge_trend_keeps_one_median_a_day_of_valid_minutes(tmp_path):
    import numpy as np
    from suai import gaugetrend
    g = [dict(channel="P", label="x", status="P_ST", ok="0", sensor="P_SST", on="2")]
    t = np.arange(0, 2 * 86400, 60.0)
    mean = np.column_stack([np.where(t < 86400, 1e-8, 5e-4), np.where(t < 86400, 0, 5), np.full(len(t), 2.0)])
    found = gaugetrend.daily_medians(t, ["P", "P_ST", "P_SST"], mean, g)
    assert [r[0] for r in found["P"]] == [0] and abs(found["P"][0][1] - 1e-8) < 1e-12        # the day the gauge was off is left out
    con = gaugetrend.open_db(tmp_path)
    assert gaugetrend.save(con, found) == 1 and gaugetrend.series(con, "P", 0, 5)[0][0] == 0


def test_safety_actions_report_state_and_margin():
    import numpy as np
    from suai import safeactions as sa

    rows = [r for r in sa.load("config/safe_actions.csv") if r["channel"] in ("VAC_SAFE_TUBE_NORTH", "VAC_SAFE_LN2TANKVALVE_NI")]
    chans = sa.channels(rows)
    n, now = 600, 1.8e9
    t = now - 60.0 * np.arange(n)[::-1]

    class Fake:
        def read_minutes(self, names, t0, t1):
            a = np.zeros((n, len(names)))
            for k, c in enumerate(names):
                a[:, k] = {"VAC_SAFE_TUBE_NORTH_GOLDENST": 1, "VAC_LN2NI_TT07_HEATER_OUT": 8.0}.get(c, 2e-9 if "Ga4" in c else 0)
            a[100:160, names.index("VAC_SAFE_TUBE_NORTH")] = 1            # switched OFF for an hour
            a[300:, names.index("VAC_SAFE_TUBE_NORTH_GOLDENST")] = 0      # a gauge stops working
            a[400, names.index("VAC_LN2NI_TT07_HEATER_OUT")] = -60.0
            return {"t": t, "min": a, "mean": a, "max": a}

    got = {d["channel"]: d for d in sa.measure(Fake(), rows, now, 1)}
    north, tank = got["VAC_SAFE_TUBE_NORTH"], got["VAC_SAFE_LN2TANKVALVE_NI"]
    assert north["now"] == 0 and len(north["off"]) == 1 and north["off"][0][1] - north["off"][0][0] == 3600
    assert north["golden"] == 0 and north["golden_bad"] and not north["triggered"] and north["met"] == 0
    assert tank["inputs"][0]["closest"] == -60.0 and sa.problems(tank, now) == []
    text = sa.section(list(got.values()), now, 1)
    assert "NOT ARMED while all its gauges are in working state: should be ACTIVE" in text and "WARNING" not in text and "one of its gauges not in working state" in text and "min -60 °C" in text
    assert chans[0] == "VAC_SAFE_TUBE_NORTH"


def test_message_only_when_a_safety_action_becomes_triggered(tmp_path):
    from suai import safeactions as sa, statuswatch as sw

    actions = [a for a in sa.load("config/safe_actions.csv") if a["channel"] == "VAC_SAFE_CENTRAL"]
    db = sw.Tracker(tmp_path / "s.sqlite").db
    ch = "VAC_SAFE_CENTRAL"
    assert sw.newly_triggered(db, actions, {ch: "2"}) == []          # first reading ever: nothing to compare with
    assert sw.newly_triggered(db, actions, {ch: "0"}) == []
    assert sw.newly_triggered(db, actions, {ch: "1"}) == []          # switched OFF: no message
    assert [a["label"] for a in sw.newly_triggered(db, actions, {ch: "2"})] == ["Safe Central"]
    assert sw.newly_triggered(db, actions, {ch: "2"}) == []          # still triggered: said once
    assert sw.newly_triggered(db, actions, {ch: "NOTEXIST"}) == []
    db2 = sw.Tracker(tmp_path / "s.sqlite").db                       # the watch restarts while it is triggered
    assert sw.newly_triggered(db2, actions, {ch: "2"}) == []
    subject, text = sw.trigger_mail(actions[0], 1.8e9, {"VAC_TOWERBS_MG2_CH2": "3.0E-5", "VAC_SAFE_CENTRAL_GOLDENST": "1"})
    assert "Safe Central" in subject and "3.0E-5" in text and "has closed the seven valves" in text


def test_hvac_section_lists_only_loops_away_from_their_setpoint():
    import numpy as np
    from suai import hvac

    loops = [dict(place="INJ", label="Supply pressure", value="P", setpoint="PS", output="PO", alarm="", unit="Pa", tol="25"),
             dict(place="INJ", label="Room temperature", value="T", setpoint="TS", output="TO", alarm="TA", unit="degC", tol="0.5"),
             dict(place="DET", label="Humidity", value="H", setpoint="HS", output="", alarm="", unit="rH%", tol="10"),
             dict(place="DET", label="Lab temperature", value="X", setpoint="", output="", alarm="", unit="degC", tol="")]
    n, now = 1000, 1.8e9
    t = now - 60.0 * np.arange(n)[::-1]

    class Fake:
        def read_minutes(self, names, t0, t1):
            base = {"P": 82.0, "PS": 250.0, "PO": 100.0, "T": 21.0, "TS": 21.0, "TO": 40.0, "TA": 0.0, "H": 50.0, "HS": 50.0, "X": np.nan}
            a = np.array([[base[c] for c in names]] * n)
            a[:300, names.index("H")] = 35.0                       # 30 % of the time 15 %RH under the setpoint
            return {"t": t, "min": a, "mean": a, "max": a}

    got = hvac.measure(Fake(), loops, now, 1)
    assert got[0]["out"] == 1.0 and got[0]["limit"] == 1.0 and abs(got[2]["out"] - 0.3) < 1e-9 and hvac.problems(got[1]) == []
    text = hvac.section(got, now, 1)
    assert "Supply pressure" in text and "no margin left" in text and "10 %RH from its setpoint for 30 % of the time" in text
    assert "Room temperature" not in text and "no data (X)" in text and "1 loops that stayed within tolerance" in text


def test_report_database_keeps_one_report_per_kind_and_day(tmp_path):
    from suai import reportdb

    con = reportdb.open_db(tmp_path)
    t1 = 1797206400.0                                            # 14 Dec 2026 00:00 UTC
    assert reportdb.save(con, "weekly", t1 - 7 * 86400, t1, "s", "first", True)
    assert not reportdb.save(con, "weekly", t1 - 7 * 86400, t1, "s", "not mailed", False)   # a mailed report is kept
    assert reportdb.save(con, "weekly", t1 - 7 * 86400, t1, "s", "second", True)
    assert reportdb.save(con, "monthly", t1 - 30 * 86400, t1, "m", "month", False)
    got = reportdb.rows(con, "weekly")
    assert len(got) == 1 and got[0]["body"] == "second" and got[0]["day"] == "2026-12-14" and len(reportdb.rows(con)) == 2


def test_any_turbo_error_code_is_an_anomaly_and_is_named():
    from suai import status

    rules = [r for r in status.load_rules("config/status_rules.csv") if r["channel"] == "VAC_CRYONE_P2BERR"]
    assert rules and status.breaks(rules[0]["rule"], "41") is True and status.breaks(rules[0]["rule"], "0") is False
    assert status.breaks(rules[0]["rule"], "255") is None
    assert status.meaning("TurboBox", "VAC_CRYONE_P2BERR", "41") == "Excess Current"
    assert status.meaning("TurboBox", "VAC_CRYOLINK_DET_P21BERR", "64") == "Short Circuit"
    assert status.meaning("Ionic", "VAC_TUBELAL600N_P23ERRORST", "4") == "Over Temp."
    assert status.meaning("Valve", "VAC_TOWERBS_V41ST", "5") == "open, in fault" and status.meaning("UPS", "INF_X_COM_ST", "1") == ""
    assert status.explain("Golden", "1200N", "VAC_TUBELAL1200N_GOLDENST", "0").startswith("golden state 1200N: FAILURE")
    assert status.explain("TurboBox", "CRYONE P2", "VAC_CRYONE_P2BERR", "41") == "turbo pump controller CRYONE P2: Excess Current (VAC_CRYONE_P2BERR = 41)"


def test_golden_state_names_the_condition_that_fails():
    from suai import golden

    defs = golden.load("config/golden.csv")
    north = defs["VAC_SAFE_TUBE_NORTH_GOLDENST"]
    values = {"VAC_TUBELAL600N_Ga4ST": "1", "VAC_TUBELAL1800N_Ga4ST": "0", "VAC_TUBELAL2400N_Ga4ST": "1"}
    assert golden.failing(north, values, golden.names()) == ["gauge 1800N Ga4: VAC_TUBELAL1800N_Ga4ST = 0 (must be 1)"]
    station = defs["VAC_TUBELAL1200N_GOLDENST"]
    values = {"VAC_TUBELAL1200N_P21_SPEED": "820", "VAC_TUBELAL1200N_P23ST": "1", "VAC_TUBELAL1200N_V22ST": "2"}
    assert golden.failing(station, values) == ["VAC_TUBELAL1200N_AIRP gives no value"]        # a pump at full speed is fine
    values["VAC_TUBELAL1200N_P21_SPEED"] = "0"
    assert golden.failing(station, values) == ["VAC_TUBELAL1200N_P21_SPEED = 0 Hz (must be at least 400)", "VAC_TUBELAL1200N_AIRP gives no value"]
    assert golden.failing(defs["VAC_SAFE_CENTRAL_GOLDENST"], {"VAC_TOWERBS_MG2_CH2ST": "1", "VAC_CRYONI_MG1_CH3ST": "0", "VAC_CRYOWI_MG1_CH3ST": "0"}) == []


def test_golden_failure_keeps_what_failed_when_it_started(tmp_path):
    from suai import golden, statuswatch

    defs, labels = golden.load("config/golden.csv"), golden.names()
    rules = [{"category": "Golden", "label": "SAFE TUBE WEST", "channel": "VAC_SAFE_TUBE_WEST_GOLDENST", "rule": "in:0|-1", "limit": ""}]
    tr = statuswatch.Tracker(tmp_path / "s.sqlite")
    ok = {"VAC_SAFE_TUBE_WEST_GOLDENST": "1", "VAC_TUBELAL600W_Ga4ST": "1", "VAC_TUBELAL1800W_Ga4ST": "1", "VAC_TUBELAL2400W_Ga4ST": "1"}
    tr.note_golden(defs, labels, ok, tr.update(100, rules, ok))
    bad = dict(ok, VAC_SAFE_TUBE_WEST_GOLDENST="0", VAC_TUBELAL1800W_Ga4ST="0")
    tr.note_golden(defs, labels, bad, tr.update(110, rules, bad))
    tr.note_golden(defs, labels, ok, tr.update(120, rules, ok))
    e = tr.events()[0]
    assert e["end"] == 120 and e["detail"] == "gauge 1800W Ga4: VAC_TUBELAL1800W_Ga4ST = 0 (must be 1)"
    assert "gauge 1800W Ga4: VAC_TUBELAL1800W_Ga4ST = 0" in statuswatch.build_report(tr.events(), 200, days=1)


def test_knowledge_habits_notes_and_report_marks(tmp_path):
    from suai import knowledge, llm

    db = knowledge.open_db(tmp_path)
    week = 7 * 86400
    t0 = knowledge.monday(1797000000)
    ev = lambda ch, a, b: {"channel": ch, "category": "Valve", "label": "V72 TOWERBS", "kind": "anomaly", "start": a, "end": b}
    events = [ev("VAC_TOWERBS_V72ST", t0 + 10, None), ev("VAC_X_ST", t0 + week + 100, t0 + week + 700)]
    assert knowledge.learn(db, events, t0, t0 + 3 * week) == 3
    assert knowledge.habit(db, "VAC_TOWERBS_V72ST") == (3, 3) and knowledge.habit(db, "VAC_X_ST") == (1, 3)
    assert "VAC_TOWERBS_V72ST): not normal in 3 of 3 weeks, once, all the time" in knowledge.habits_text(db)
    assert "VAC_X_ST): not normal in 1 of 3 weeks, once, 10 min in total" in knowledge.habits_text(db)
    i = knowledge.add(db, "VACUUM", "VAC_TOWERBS_V72ST", "reads moving all the time: known", source="thor", basis="3 of 3 weeks")
    assert knowledge.add(db, "VACUUM", "VAC_TOWERBS_V72ST", "Reads moving  all the time: known", source="thor") is None
    line = "    Valve  V72 TOWERBS  VAC_TOWERBS_V72ST = 0 (moving)   for at least 4 days"
    assert knowledge.annotate(line, knowledge.notes(db, "accepted")) == line          # a proposal changes nothing
    assert "WAITING FOR YOUR DECISION (1)" in knowledge.chapter(db)
    assert knowledge.decide(db, [i], "accepted", who="Ada") == 1
    assert knowledge.annotate(line, knowledge.notes(db, "accepted")).endswith("[known: note %d]" % i)
    j = knowledge.add(db, "VACUUM", "PR tower", "Gd1 is in sensor error; Gc1 gives the state", who="Ada")
    assert [n["state"] for n in knowledge.notes(db)] == ["accepted", "accepted"] and j
    props = [{"task": "VACUUM", "item": "VAC_INVENTED_ST", "text": "x = 2 on 14 Dec", "basis": ""},
             {"task": "VACUUM", "item": "VAC_X_ST", "text": "reads 0 since 14 Dec", "basis": ""},
             {"task": "VACUUM", "item": "VAC_X_ST", "text": "is often not normal", "basis": "1 of 3 weeks"}]   # no date
    assert [q["text"] for q in llm.checked(props, "report naming VAC_X_ST", "", absent=[])] == ["reads 0 since 14 Dec"]
    assert llm.available() == ""                                                       # no model configured in the tests


def test_model_material_leaves_out_absent_stations_and_preexisting_starts(tmp_path):
    from suai import knowledge, llm

    db = knowledge.open_db(tmp_path)
    t0 = knowledge.monday(1797000000)
    ev = lambda ch, a, pre: {"channel": ch, "category": "Valve", "label": ch, "kind": "anomaly", "start": a, "end": None, "preexisting": pre}
    knowledge.learn(db, [ev("VAC_TUBE300N_V21ST", t0 + 10, 1), ev("VAC_LINK_PR_P21_SPEED", t0 + 86400, 1),
                         ev("VAC_TOWERBS_V72ST", t0 + 7200, 0)], t0, t0 + 2 * 86400)
    text = knowledge.habits_text(db)
    assert "TUBE300N" not in text                                              # config/not_installed.txt
    assert "VAC_LINK_PR_P21_SPEED): not normal in 1 of 1 weeks, already so when SuAI started watching it" in text
    assert "VAC_TOWERBS_V72ST): not normal in 1 of 1 weeks, once" in text
    absent = ["TUBE300N", "TUBE300W", "TUBE0W"]
    notes = [{"task": "VACUUM", "item": "VAC_TUBE300N_V21ST", "text": "never has data"},
             {"task": "VACUUM", "item": "300 m stations", "text": "TUBE300W is not installed"},
             {"task": "VACUUM", "item": "VAC_SQZ300N_V22ST", "text": "closed on purpose"}]
    assert [llm.about_absent(n, absent) for n in notes] == [True, True, False]
    assert llm.dated_value("VAC_LINK_PR_P21_SPEED at 401 Hz since Fri 18 Dec 09:37")
    assert not llm.dated_value("UPS2 of 1200N cut on 14 Dec 08:08")             # names and times are no value
    assert not llm.dated_value("VAC_X_ST = 3.2e-9 mbar")                       # no date


def test_logbook_section_of_a_task_and_summer_time(monkeypatch):
    import time as _t
    from suai import llm, logread, pressurewatch

    assert pressurewatch.local_to_utc(_t.strptime("15 Dec 2026 12:00", "%d %b %Y %H:%M")) % 86400 == 11 * 3600
    assert pressurewatch.local_to_utc(_t.strptime("15 Jul 2026 12:00", "%d %b %Y %H:%M")) % 86400 == 10 * 3600
    found = [{"id": 68001, "t": 1797300000, "section": "Vacuum", "title": "DET tower venting", "body": "Vented the DET tower."},
             {"id": 68002, "t": 1797303600, "section": "Infrastructures", "title": "UPS maintenance", "body": "Work on the ups of the north end."},
             {"id": 68003, "t": 1797307200, "section": "ISC", "title": "Lock acquisition", "body": "Locked."}]
    read = {68001: {"model": "m", "summary": "The DET tower was vented.", "kind": "intervention", "tasks": ["VACUUM"],
                    "equipment": ["DET tower"], "effect": "DET gauges rise to atmospheric pressure."}}
    mine, unread = logread.for_task("VACUUM", found, read)
    assert [e["id"] for e in mine] == [68001] and unread == []
    assert [e["id"] for e in logread.for_task("POWER SUPPLIES (UPS)", found, read)[1]] == [68002]
    monkeypatch.setattr(llm, "chat", lambda *a, **k: {"links": [
        {"entry": 68001, "finding": "DET tower in air (VAC_TOWERDET_MG1_CH2)", "relation": "explains", "reason": "vented at that time"},
        {"entry": 99999, "finding": "x", "relation": "explains", "reason": "an entry that was not given"}]})
    text = logread.section("VACUUM", "DET tower in air", found, read, "m")
    assert "#68001  [intervention]  Vacuum: DET tower venting" in text and "#68001 explains: DET tower in air" in text and "99999" not in text
    assert "#68002" in logread.section("POWER SUPPLIES (UPS)", "", found, read, "") and logread.section("O2 SENSORS", "", found, {}, "") == ""


def test_process_logs_templates_commands_and_new_messages(tmp_path):
    from suai import proclog

    assert proclog.template("ModbusComm::SetRegister VAC_CRYONE: Single Register address 12457 changed to 2") == (
        "ModbusComm::SetRegister VAC_X: Single Register address N changed to N", "VAC_CRYONE")
    assert proclog.parse("# a line of configuration") is None
    d = tmp_path / "proclogs" / "ModbusVac"
    d.mkdir(parents=True)
    old = ["Open at 2026-12-01-10h00m00-UTC - Host srv.example"] + [
        "2026-12-0%d-10h00m0%d-UTC>WARNING-ModbusComm::GetValue: Read fail" % (k, j) for k in (1, 2, 3) for j in range(3)]
    (d / "ModbusVac_2026-12-01-10h00m00-UTC.log").write_text("\n".join(old) + "\n")
    new = ["Open at 2026-12-15-10h48m12-UTC - Host srv.example",
           "2026-12-15-11h30m00-UTC>INFO...-ModbusSetRegisterMsgHandler> SetRegister  command sent from JolS135",
           "2026-12-15-11h30m02-UTC>INFO...-ModbusStateActive::> SetRegister (Sending VAC_CRYONE Channel : _P2ONOFF Value 2.000000 )",
           "2026-12-15-11h30m02-UTC>INFO...-ModbusComm::SetRegisterParameters> VAC_CRYONE: _P2ONOFF 2.000000 ",
           "2026-12-15-11h31m00-UTC>INFO...-ModbusSetValveGaugeSafeChannelMsgHandler> SetValveGaugeSafeChannel  command sent from JolS135: VAC_SAFE_CENTRAL,1",
           "2026-12-15-11h32m00-UTC>WARNING-A message nobody wrote before for VAC_CRYONE 12"] + [
        "2026-12-15-12h%02dm%02d-UTC>WARNING-ModbusComm::GetValue: Read fail" % (j // 60, j % 60) for j in range(80)] + ["2026-12-15-13h00m00-UTC>WARNING-half a li"]
    f = d / "ModbusVac_2026-12-15-10h48m12-UTC.log"
    f.write_text("\n".join(new))
    db = proclog.open_db(tmp_path)
    assert proclog.digest(db, tmp_path) == 9 + 85 and proclog.digest(db, tmp_path) == 0          # the unfinished line waits
    import calendar
    now = calendar.timegm((2026, 12, 15, 14, 0, 0))
    got = proclog.findings(db, "VACUUM", now - 7 * 86400, now)
    assert [(c[3], c[4], c[5], c[2]) for c in got["commands"]] == [("VAC_CRYONE", "_P2ONOFF", "2", "JolS135"), ("VAC_SAFE_CENTRAL", "", "1", "JolS135")]
    assert [x[3] for x in got["new"] if "nobody" in x[3]] == ["A message nobody wrote before for VAC_X N"]
    assert [(b[0], b[5]) for b in got["bursts"]] == [(80, 3)] and len(got["starts"]) == 1
    text = proclog.section(got)
    assert "VAC_CRYONE_P2ONOFF = 2   (ModbusVac, from JolS135, by the supervisor application (a person))" in text
    assert proclog.findings(db, "O2 SENSORS", now - 7 * 86400, now)["servers"] == []


def test_mains_interruption_and_ups_output():
    import numpy as np
    from suai import mains, status

    names = mains.channels()
    n, now = 4320, 1797400000.0
    t = now - 60 * np.arange(n, 0, -1)
    mean = np.full((n, len(names)), 300.0)
    mean[-1500:, :3] = 316.0                                  # CEB mains goes up by 5 %
    lo, hi = mean.copy(), mean + 2
    lo[300:302, 0] = 0.0                                      # CEB mains, phase R, absent during two minutes
    lo[400, 18:21] = 0.0                                      # MCB mains, three phases

    class FakeStore:
        def read_minutes(self, ch, a, b):
            return {"t": t, "min": lo, "mean": mean, "max": hi}

        def read_raw(self, ch, a, b):
            tr = np.arange(a, b)
            v = np.full((len(tr), 3), 300.0)
            v[10:55, 0] = 0.0
            return tr, tr.astype("i8"), v
    rows = mains.measure(FakeStore(), now, 3)
    ceb = rows[0]
    assert len(ceb["IPS"]["cuts"]) == 1 and ceb["IPS"]["cuts"][0]["seconds"] == 45 and ceb["IPS"]["cuts"][0]["phases"] == "R"
    assert ceb["UPS"]["cuts"] == [] and rows[1]["IPS"]["cuts"] == []
    text = mains.section(rows, now, 3)
    assert "IPS absent for 45 s (phase R); UPS output held; NOT seen at NEB, WEB, MCB: fault inside the site, on the supply coming from the Technical Building" in text
    assert "LEVEL CHANGED +5.3 %" in text
    assert "Central Building (CEB)" in text and "level 212 V" in text
    rule = [r for r in status.load_rules("config/status_rules.csv") if r["channel"] == "ENV_CEB_IPS_VOLT_R_max"][0]
    assert status.breaks(rule["rule"], "0.3", rule["limit"]) is True and status.breaks(rule["rule"], "301.5", rule["limit"]) is False
    assert status.explain("Mains", rule["label"], rule["channel"], "0.3") == \
        "voltage of CEB IPS (mains) phase R: 0.3 V peak: voltage absent or far below normal (ENV_CEB_IPS_VOLT_R_max = 0.3)"


def test_enel_voltage_at_the_boards():
    import numpy as np
    from suai import mains, status

    names = mains.board_channels()
    n, now = 2880, 1797400000.0
    t = now - 60 * np.arange(n, 0, -1)
    mean = np.full((n, len(names)), 231.0)
    mean[-1440:, :6] = np.r_[np.linspace(231, 248, 720), np.full(720, 248.0)][:, None]   # both Technical Building boards rise for 12 h
    mean[-30:-20, 6] = 241.0                                  # West End Building board: 10 min above the limit

    class FakeStore:
        def read_minutes(self, ch, a, b):
            return {"t": t, "min": mean - 1, "mean": mean, "max": mean + 1}
    rows = mains.measure_boards(FakeStore(), now, 2)
    teb1, web = rows[0]["data"], rows[2]["data"]
    assert len(teb1["high"]) == 1 and teb1["high"][0]["peak"] == 249.0 and teb1["above"] > 400
    assert len(web["high"]) == 1 and web["high"][0]["minutes"] == 10
    text = mains.board_section(rows, now)
    assert "Technical Building, board 1" in text and "LEVEL CHANGED" in text and "HIGH VOLTAGE for" in text
    rule = [r for r in status.load_rules("config/status_rules.csv") if r["channel"] == "INF_ELE_TEB1_QGBT_V1N_rms"][0]
    assert status.breaks(rule["rule"], "248.2", rule["limit"]) is True and status.breaks(rule["rule"], "230.1", rule["limit"]) is False
    assert status.explain("Grid", rule["label"], rule["channel"], "248.2").startswith(
        "ENEL voltage at Technical Building board 1 phase 1: 248.2 V: above 240 V")


def test_changeover_switch_state():
    from suai import mains, status
    v = {"INF_ELE_TEB1_%s_Ptot_rms" % f: "0" for f in mains.FEEDERS}
    v.update({"INF_ELE_TEB1_QGBT_Ptot_rms": "30000", "INF_ELE_TEB1_QGBT_V1N_rms": "248", "INF_ELE_TEB1_QGBT_V2N_rms": "248",
              "INF_ELE_TEB1_QGBT_V3N_rms": "247.8"})
    assert mains.switch_state(v) == 2                                     # 11 Nov 2026 02:19: grid there, nothing goes out
    v.update({"INF_ELE_TEB1_CEB_Ptot_rms": "37000", "INF_ELE_TEB1_UPS1_Ptot_rms": "45000", "INF_ELE_TEB1_MCB_Ptot_rms": "15000"})
    assert mains.switch_state(v) == 1                                     # lines fed, the grid gives 30 kW only: generator
    v["INF_ELE_TEB1_QGBT_Ptot_rms"] = "245000"
    assert mains.switch_state(v) == 0
    v.update({"INF_ELE_TEB1_QGBT_V%dN_rms" % i: "0" for i in (1, 2, 3)})
    assert mains.switch_state(v) == 3
    v["INF_ELE_TEB1_HEATER_Ptot_rms"] = "NOTEXIST"
    assert mains.switch_state(v) == -1
    rule = [r for r in status.load_rules("config/status_rules.csv") if r["rule"] == "in:2" and r["channel"] == mains.SWITCH][0]
    assert status.explain("Switch", rule["label"], rule["channel"], "2") == (
        "Technical Building 1 changeover switch DID NOT TRANSFER: grid present at the board but every outgoing line at zero, "
        "equipment on batteries only (SUAI_TEB1_SWITCH = 2)")


def test_other_boards():
    import numpy as np
    from suai import mains, status
    names = mains.other_board_channels()
    n, now = 1440, 1797400000.0
    t = now - 60 * np.arange(n, 0, -1)
    mean = np.full((n, len(names)), 20000.0)
    mean[:, names.index("INF_ELE_NAB_QGBT_Ptot_rms")] = np.nan                 # not on the servlet
    mean[600:605, names.index("INF_ELE_WAB_QGBT_Ptot_rms")] = 0.0              # the West arm board loses its supply 5 min

    class FakeStore:
        def read_minutes(self, ch, a, b):
            return {"t": t, "min": mean, "mean": mean, "max": mean}
    rows = mains.measure_other_boards(FakeStore(), now, 1)
    text = mains.other_board_section(rows)
    assert "NAB board (North arm)          no data (INF_ELE_NAB_QGBT_Ptot_rms)" in text
    assert "WITHOUT POWER 5 min" in text and "board without power for 5 min" in text
    rule = [r for r in status.load_rules("config/status_rules.csv") if r["channel"] == "INF_ELE_WAB_QGBT_Ptot_rms"][0]
    assert status.breaks(rule["rule"], "0.4", rule["limit"]) is True and status.breaks(rule["rule"], "19435", rule["limit"]) is False
    assert status.explain("Board", rule["label"], rule["channel"], "0.4") == \
        "WAB board (West arm) without power: 0.4 W: the board takes almost no power, its supply is lost (INF_ELE_WAB_QGBT_Ptot_rms = 0.4)"


def test_buildings_without_generator():
    from suai import mains, statuswatch
    ok = {c: "325" for c in mains.channels()}
    assert mains.unsupplied(ok) == []
    cut = dict(ok, **{"ENV_CEB_IPS_VOLT_%s_max" % p: "0.2" for p in "RST"})          # grid gone, batteries carry
    assert mains.unsupplied(cut) == [("CEB", "Central Building")]
    stop = dict(cut, **{"ENV_CEB_UPS_VOLT_%s_max" % p: "0" for p in "RST"})          # measurement stopped: both at 0
    assert mains.unsupplied(stop) == []
    missing = dict(ok, **{"ENV_CEB_IPS_VOLT_%s_max" % p: "NOTEXIST" for p in "RST"})  # unknown is not absent
    assert mains.unsupplied(missing) == []
    subject, text = statuswatch.supply_mail(1772251027, mains.unsupplied(cut), cut)
    assert subject == "[SuAI] POWER: CEB on batteries, no generator" and "28 Feb 2026 03:57:07 UTC" in text


def test_ups_stops_communicating(tmp_path):
    from suai import statuswatch, ups
    rules = [{"category": "Rack", "label": "330N UPS", "channel": "INF_N330_UPS_COM_ST", "rule": "in:-1|-2", "limit": ""},
             {"category": "Rack", "label": "CB UPS1", "channel": "INF_CB_UPS1_COM_ST", "rule": "in:-1|-2", "limit": ""},
             {"category": "Rack", "label": "WAB", "channel": "INF_WAB_RackStatus", "rule": "in:-1|-2", "limit": ""}]
    tr = statuswatch.Tracker(tmp_path / "s.sqlite")
    t = 1794367724.0                                                     # 11 Nov 2026, 03:48:44 UTC+1
    ok = {"INF_N330_UPS_COM_ST": "0", "INF_CB_UPS1_COM_ST": "0", "INF_WAB_RackStatus": "-2"}
    tr.update(t - 10, rules, ok)
    lost = dict(ok, INF_N330_UPS_COM_ST="-2")
    tr.update(t, rules, lost)
    assert tr.ups_silent(t + 300) == []                                  # a short loss (70 s seen in December) is not mailed
    quiet = tr.ups_silent(t + 600)
    assert [u for _, u, _ in quiet] == ["N330_UPS"]                      # racks that are not UPS are left to the report
    subject, text = statuswatch.ups_silent_mail(quiet, 38, ups.describe(), lost)
    assert subject == "[SuAI] UPS not communicating: N330_UPS"
    assert "(UPS31, N330)" in text and "P21 V21 G21" in text and "INF_N330_UPS_COM_ST = -2" in text
    tr.mark_mailed([i for i, _, _ in quiet], t + 600)
    assert tr.ups_silent(t + 7200) == []                                 # once per episode
    assert statuswatch.Tracker(tmp_path / "s.sqlite").ups_silent(t + 7200) == []   # also after a restart
    tr.update(t + 8000, rules, ok)                                       # back, then lost again: a new episode
    tr.update(t + 9000, rules, lost)
    assert [u for _, u, _ in tr.ups_silent(t + 9600)] == ["N330_UPS"]
    # 17 Dec 2026: CB_UPS1 flickers between -2 and NOTEXIST while CB_UPS2 stays silent: no new episode, and a mail
    # for a newly silent unit lists every unit not communicating, with the start of its silence
    tr.mark_mailed([i for i, _, _ in tr.ups_silent(t + 9600)], t + 9600)
    tr.update(t + 10000, rules, dict(lost, INF_CB_UPS1_COM_ST="-2"))
    tr.mark_mailed([i for i, _, _ in tr.ups_silent(t + 10600)], t + 10600)
    tr.update(t + 20000, rules, dict(lost, INF_CB_UPS1_COM_ST="NOTEXIST"))
    tr.update(t + 20060, rules, dict(lost, INF_CB_UPS1_COM_ST="-1"))    # -2, no data, -1, -2 as on 17 Dec: one silence
    tr.update(t + 20070, rules, dict(lost, INF_CB_UPS1_COM_ST="-2"))
    assert tr.ups_silent(t + 21000) == []
    tr.update(t + 20100, rules + [{"category": "Rack", "label": "CB UPS2", "channel": "INF_CB_UPS2_COM_ST",
                                   "rule": "in:-1|-2", "limit": ""}], dict(lost, INF_CB_UPS1_COM_ST="-2", INF_CB_UPS2_COM_ST="-2"))
    due = tr.ups_silent(t + 30000)                                       # a rule added while the unit is silent: announced
    assert [u for _, u, _ in due] == ["CB_UPS2"]                         # once, as found already silent
    subject, text = statuswatch.ups_silent_mail(due, 38, {}, {}, tr.ups_silent_all())
    assert re.search(r"CB_UPS2 +already silent when SuAI started watching it", text)
    every = [e for e in tr.ups_silent_all() if e[1] != "CB_UPS2"]
    assert [(u, s) for _, u, s, _, _ in every] == [("N330_UPS", t + 9000), ("CB_UPS1", t + 10000)]
    subject, text = statuswatch.ups_silent_mail([(9, "WE_UPS1", t + 30000)], 38, {}, {}, every)
    assert subject == "[SuAI] UPS not communicating: WE_UPS1"            # the units silent for long are in the text only
    assert text.index("NEWLY NOT COMMUNICATING") < text.index("WE_UPS1") < text.index("ALREADY NOT COMMUNICATING") < text.index("N330_UPS")
    assert "announced before" in text and "CB_UPS1" in text and "INF_CB_UPS1_COM_ST" in text
    subject, text = statuswatch.ups_silent_mail([(1, "N%d_UPS" % k, t) for k in range(20)], 38, {}, {})
    assert subject == "[SuAI] UPS server: 20 of 38 UPS not communicating" and "server itself" in text


def test_units_stop_communicating(tmp_path):
    """17 Dec 2026 13:37 UTC: the 900N rack stops answering the vacuum server (RackStatus -1 then -2). Every task gets
    the same mail for its own units: racks and instruments, and the data of the tanks and of the HVAC plant."""
    from suai import statuswatch, alertlog
    R = lambda cat, label, ch, rule, limit="": {"category": cat, "label": label, "channel": ch, "rule": rule, "limit": limit}
    rules = [R("Rack", "900N", "VAC_TUBE900N_RackStatus", "in:-1|-2"), R("Valve", "V31 900N", "VAC_TUBE900N_I2C_V31ST", "in:2"),
             R("Rack", "MOB1", "VAC_PCOUNTERMOB1_RackStatus", "in:-1|-2"),
             R("Instrument com", "PCOUNTERNE_PC3", "VAC_PCOUNTERNE_PC3_COMST", "in:1"),
             R("Instrument com", "PCOUNTERNE_PC1", "VAC_PCOUNTERNE_PC1_COMST", "in:1"),
             R("Instrument com", "CRYOLINK_MG", "VAC_CRYOLINK_MG_COMST", "in:1"),
             R("Tank", "NE1 liquid-nitrogen tank level", "VAC_NE1_LN2_LEVEL", "negative"),
             R("Room", "1500 W fiber lab hot", "ENV_WAB_FiberLab_TE", "above", "26"),
             R("Rack", "O2 CB", "VAC_CB_O2_RackStatus", "in:-1|-2")]
    tr = statuswatch.Tracker(tmp_path / "s.sqlite")
    t = 1797514620.0
    ok = {"VAC_PCOUNTERNE_PC1_COMST": "1", "VAC_CRYOLINK_MG_COMST": "1", "VAC_TUBE900N_RackStatus": "0", "VAC_TUBE900N_I2C_V31ST": "1", "VAC_PCOUNTERMOB1_RackStatus": "0",
          "VAC_PCOUNTERNE_PC3_COMST": "0", "VAC_NE1_LN2_LEVEL": "5.4", "ENV_WAB_FiberLab_TE": "22", "VAC_CB_O2_RackStatus": "0"}
    tr.update(t - 10, rules, ok)
    tr.update(t, rules, dict(ok, VAC_TUBE900N_RackStatus="-1", VAC_PCOUNTERMOB1_RackStatus="-2"))
    lost = dict(ok, VAC_TUBE900N_RackStatus="-2", VAC_TUBE900N_I2C_V31ST="NOTEXIST", VAC_PCOUNTERMOB1_RackStatus="-2",
                VAC_PCOUNTERNE_PC3_COMST="1", VAC_NE1_LN2_LEVEL="NOTEXIST", ENV_WAB_FiberLab_TE="NOTEXIST")
    tr.update(t + 60, rules, lost)
    assert tr.comm_silent(t + 300) == {}                                 # 10 min first
    due = tr.comm_silent(t + 660)
    assert sorted(due) == ["CLEAN ROOMS", "VACUUM"]                      # data lost for 10 min only: not yet
    d, every = due["VACUUM"]
    assert [e[1] for e in d] == ["VAC_TUBE900N_RackStatus"]              # the mobile counter racks are off while unused,
    assert [e[1] for e in every] == ["VAC_CRYOLINK_MG_COMST", "VAC_TUBE900N_RackStatus"]   # silent from the start: listed
    assert [e[1] for e in due["CLEAN ROOMS"][1]] == ["VAC_PCOUNTERNE_PC3_COMST"]          # PC1 of NE is not installed
    subject, text = statuswatch.comm_mail("VACUUM", d, every, rules, lost)
    assert subject == "[SuAI] Vacuum: not communicating: rack TUBE900N (2 in all)" and alertlog.task_of(subject) == "VACUUM"
    assert "VAC_TUBE900N_RackStatus = -2: communication error" in text and "17 Dec 2026 13:37 UTC" in text
    assert "without data now: VAC_TUBE900N_I2C_V31ST" in text
    assert "\n  Virgo\n    rack TUBE900N: silent since" in text                # vacuum units grouped by application
    assert statuswatch.application("VAC_LAB1500N_2_P21COMST") == "Lab1500N"
    assert (statuswatch.rack_of("VAC_LAB1500N_2_P21COMST"), statuswatch.instrument_of("VAC_LAB1500N_2_P21COMST")) == ("LAB1500N_2", "P21")
    assert statuswatch.instrument_of("VAC_TUBE1500W_M2_SICEM_COMERR_ST") == "M2_SICEM"
    assert "\n    rack CRYOLINK\n      MG: already silent" in text                # instruments under their rack
    assert statuswatch.application("VAC_RGA1500N_M3_COMST") == "Virgo"
    subject, _ = statuswatch.comm_mail("CLEAN ROOMS", *due["CLEAN ROOMS"], rules, lost)
    assert subject == "[SuAI] Clean rooms: not communicating: PCOUNTERNE PC3"
    assert alertlog.task_of(subject) == "CLEAN ROOMS"
    for task, (d, _e) in due.items():
        tr.mark_mailed([e[0] for e in d], t + 660)
    tr.update(t + 1900, rules, lost)                                     # 30 min without data: the tank and the room
    due = tr.comm_silent(t + 1900)
    assert sorted(due) == ["AIR CONDITIONING (HVAC)", "NITROGEN TANKS"]
    subject, text = statuswatch.comm_mail("NITROGEN TANKS", *due["NITROGEN TANKS"], rules, lost)
    assert subject == "[SuAI] Nitrogen tanks: no data: NE1 liquid-nitrogen tank level"   # a channel, not a silent unit
    assert "without data since 17 Dec 2026 13:38 UTC" in text and alertlog.task_of(subject) == "NITROGEN TANKS"
    nab = (99, "INF_ELE_NAB_QGBT_Ptot_rms", "Board", "NAB board (North arm) without power", "nodata", t, 0, None, "POWER SUPPLIES (UPS)")
    subject, text = statuswatch.comm_mail("POWER SUPPLIES (UPS)", [nab], [nab], rules, lost)
    assert subject == "[SuAI] Power measurements: no data: NAB board (North arm), process ELE_NAB"   # 17 Dec 2026
    assert alertlog.task_of(subject) == "POWER SUPPLIES (UPS)" and "process publishing them" in text
    subject, _ = statuswatch.comm_mail("AIR CONDITIONING (HVAC)", *due["AIR CONDITIONING (HVAC)"], rules, lost)
    assert alertlog.task_of(subject) == "AIR CONDITIONING (HVAC)"
    for task, (d, _e) in due.items():
        tr.mark_mailed([e[0] for e in d], t + 1900)
    assert tr.comm_silent(t + 7200) == {}                                # once per silence
    tr.update(t + 8000, rules, dict(lost, VAC_CB_O2_RackStatus="-2"))   # a new silence lists the units already silent
    d, every = tr.comm_silent(t + 8700)["O2 SENSORS"]
    assert [e[1] for e in every] == ["VAC_CB_O2_RackStatus"]
    _, text = statuswatch.comm_mail("O2 SENSORS", d, tr._comm_open(), rules, lost)
    assert "Also not communicating" in text and "announced 17 Dec" in text


def test_clean_room_dates():
    """Statements of the clean-room chapter carry their dates (17 Dec 2026)."""
    from suai import cleanwatch
    d0 = 20431                                                        # 9 Dec 2025 in days since the epoch
    assert cleanwatch.day_ranges([d0, d0 + 2, d0 + 3, d0 + 4]) == "9 Dec, 11-13 Dec"
    assert cleanwatch.pa(-0.3) == "-0.3 Pa" and cleanwatch.pa(7.2) == "+7 Pa"
    ev = [{"start": d0 * 86400.0 + 3600 * k} for k in (1, 2)]
    assert cleanwatch.dates(ev) == " (9 Dec 01:00, 9 Dec 02:00 UTC)"
    assert cleanwatch.dates(ev * 3).startswith(" (first 9 Dec 01:00, last 9 Dec 02:00")
    levels = [(d0, "SAS", 25.0), (d0 + 1, "SAS", -0.3), (d0 + 2, "SAS", -0.2)]
    assert cleanwatch.low_days(levels, "SAS") == ([d0 + 1, d0 + 2], 3)


def test_unstable_units():
    """Spells without data per unit and task, coloured by how often the unit dropped (17 Dec 2026)."""
    from suai import instability
    t0, t1 = 1797000000.0, 1797000000.0 + 7 * 86400
    cats = {"VAC_TUBE900N_RackStatus": "Rack", "VAC_TUBE900N_I2C_V31ST": "Valve", "VAC_TUBELAL600N_V21ST": "Valve",
            "VAC_TUBE300N_RackStatus": "Rack", "INF_N1500_UPS3_COM_ST": "Rack", "VAC_NE1_LN2_LEVEL": "Tank",
            "ENV_WAB_FiberLab_TE": "Room", "VAC_CRYOLINK_MG_COMST": "Instrument com"}
    rows = [("VAC_TUBE900N_RackStatus", t0 + 1000, t0 + 1100, 0), ("VAC_TUBE900N_I2C_V31ST", t0 + 1030, t0 + 1150, 0),  # one rack drop
            ("VAC_TUBE900N_RackStatus", t0 + 90000, None, 0)]                                                  # and still missing
    rows += [("VAC_TUBELAL600N_V21ST", t0 + k * 20000, t0 + k * 20000 + 30, 0) for k in range(12)]           # 12 short drops
    rows += [("VAC_TUBE300N_RackStatus", t0 - 86400, None, 1), ("VAC_CRYOLINK_MG_COMST", t0 - 86400, None, 1),
             ("INF_N1500_UPS3_COM_ST", t0 + 5000, t0 + 6260, 0), ("VAC_NE1_LN2_LEVEL", t0 + 7000, t0 + 7060, 0),
             ("ENV_WAB_FiberLab_TE", t0 + 100, t0 + 200, 0), ("ENV_WAB_FiberLab_TE", t0 + 400, t0 + 500, 0)]
    by = instability.summarize(rows, cats, t0, t1, ("VAC_TUBE300N_",))
    vac = {u["unit"]: u for u in by["VACUUM"]}
    assert set(vac) == {"TUBE900N", "TUBELAL600N", "CRYOLINK"}                          # TUBE300N is not installed
    assert vac["TUBE900N"]["drops"] == 2 and vac["TUBE900N"]["ongoing"] and vac["TUBE900N"]["colour"] == "#338ced"
    assert vac["TUBELAL600N"]["drops"] == 12 and vac["TUBELAL600N"]["colour"] == "#0e3d7e"
    assert vac["CRYOLINK"]["permanent"] and vac["CRYOLINK"]["colour"] == instability.GREY
    assert [u["unit"] for u in by["VACUUM"]] == ["TUBELAL600N", "TUBE900N", "CRYOLINK"]   # most drops first, permanent last
    assert by["POWER SUPPLIES (UPS)"][0]["unit"] == "N1500_UPS3" and by["POWER SUPPLIES (UPS)"][0]["longest"] == 1260
    assert instability.unit_of("INF_ELE_NAB_QGBT_Ptot_rms") == "ELE_NAB" and instability.unit_of("INF_DER_TE") == "INF_DER_TE"
    assert by["NITROGEN TANKS"][0]["drops"] == 1 and by["AIR CONDITIONING (HVAC)"][0]["drops"] == 2
    rows.append(("INF_CB_UPS1_COM_ST", t0 + 86400, None, 1))                      # silent when its rule came in
    cats["INF_CB_UPS1_COM_ST"] = "Rack"
    ups = {u["unit"]: u for u in instability.summarize(rows, cats, t0, t1, (), first_poll=t0 + 3600)["POWER SUPPLIES (UPS)"]}
    assert ups["CB_UPS1"]["permanent"] and ups["CB_UPS1"]["known_from"] == t0 + 86400 and not ups["N1500_UPS3"]["permanent"]
    assert "missing all the period</td>" in instability.card(list(ups.values()), t0, t1)
    assert "since 12 Dec" in instability.card(list(ups.values()), t0, t1)
    html = instability.card(by["VACUUM"], t0, t1, ["TUBE300N"])
    assert "10 drops or more" in html and "missing the whole period" in html and "Not installed, left out: TUBE300N" in html
    assert "21 min<" in instability.card(by["POWER SUPPLIES (UPS)"], t0, t1)


def test_ups_on_battery_too_long(tmp_path):
    from suai import statuswatch, ups
    rules = [{"category": "UPS", "label": "%s: running on battery" % u, "channel": "INF_%s_BATTERY_WORK_ST" % u,
              "rule": "in:1", "limit": ""} for u in ("NE_UPS1", "N1500_UPS2", "N1800_UPS")]
    tr = statuswatch.Tracker(tmp_path / "s.sqlite")
    t = 1772251027.0                                                     # 28 Feb 2026, grid lost at 04:57:07 UTC+1
    ok = {r["channel"]: "0" for r in rules}
    tr.update(t - 10, rules, ok)
    cut = {r["channel"]: "1" for r in rules}
    tr.update(t, rules, cut)
    tr.update(t + 50, rules, dict(cut, INF_NE_UPS1_BATTERY_WORK_ST="0"))    # the North End generator takes over
    assert tr.ups_on_battery(t + 80) == []                               # a normal outage is not mailed
    tr.update(t + 85, rules, dict(cut, INF_NE_UPS1_BATTERY_WORK_ST="0", INF_N1800_UPS_BATTERY_WORK_ST="0"))
    tr.update(t + 88, rules, dict(cut, INF_NE_UPS1_BATTERY_WORK_ST="0"))   # N1800 back on battery 2 s before
    due = tr.ups_on_battery(t + 90)
    assert [u for _, u, _ in due] == ["N1500_UPS2"]                      # N1800 on battery for 2 s only: not yet
    vals = {"INF_N1500_UPS2_UBCL": "64", "INF_N1500_UPS2_RBT": "57", "INF_N1500_UPS2_INPUT_MAIN_ST": "0"}
    assert set(statuswatch.ups_battery_extra(due)) == set(vals)
    subject, text = statuswatch.ups_battery_mail(due, 38, ups.describe(), vals)
    assert subject == "[SuAI] UPS on battery: N1500_UPS2"
    assert "charge 64 %, remaining 57 min announced, input mains absent" in text and "(UPS18, N1500)" in text
    tr.mark_mailed([i for i, _, _ in due], t + 180)
    assert [u for _, u, _ in tr.ups_on_battery(t + 3600)] == ["N1800_UPS"]  # mailed once, N1800 later on its own
    subject, _ = statuswatch.ups_battery_mail([(k, "N%d_UPS" % k, t) for k in range(8)], 38, {}, {})
    assert subject == "[SuAI] UPS on battery: N0_UPS, N1_UPS, N2_UPS, N3_UPS, N4_UPS, N5_UPS and 2 more"


def test_alerts_listed_in_reports(tmp_path, monkeypatch):
    import pytest
    from suai import alertlog, mailer
    cfg = {"from": "suai@example.org", "to": "someone@example.org", "host": "localhost", "data": str(tmp_path)}
    monkeypatch.setattr("suai.siteevents.report_section", lambda *a: "")
    monkeypatch.setattr(mailer, "_deliver", lambda c, m: {})
    mailer.send(cfg, "[SuAI] UPS on battery: N1500_UPS2", "body")
    mailer.send(cfg, "[SuAI] Weekly report, 16 Dec 2026", "body", alert=False)      # the reports are not alerts
    monkeypatch.setattr(mailer, "_deliver", lambda c, m: (_ for _ in ()).throw(OSError("connection refused")))
    with pytest.raises(OSError):
        mailer.send(cfg, "[SuAI] POWER: CEB on batteries, no generator", "body")
    import time
    tasks = ["VACUUM", "CLEAN ROOMS", "POWER SUPPLIES (UPS)"]
    by_task, rest = alertlog.task_sections(str(tmp_path), time.time() - 7 * 86400, time.time() + 1, tasks)
    ups = by_task["POWER SUPPLIES (UPS)"]
    assert "UPS on battery: N1500_UPS2\n" in ups and "Weekly report" not in ups
    assert "POWER: CEB on batteries, no generator  [NOT DELIVERED: failed: connection refused]" in ups
    assert by_task["VACUUM"].startswith("none\n") and "alerts are kept since" in by_task["VACUUM"]
    assert rest == ""
    assert alertlog.task_of("[SuAI] Particle counter PC6 (CEB): FLOW ERROR") == "CLEAN ROOMS"
    assert alertlog.task_of("[SuAI] SAFETY ACTION TRIGGERED: LN2 Tank Safety") == "VACUUM"
    assert alertlog.task_of("[SuAI] Nitrogen tank NE: low level") == "NITROGEN TANKS"
    alertlog.record(str(tmp_path), time.time(), "[SuAI] Something new", "sent")      # a task nobody mapped yet
    _, rest = alertlog.task_sections(str(tmp_path), time.time() - 60, time.time() + 1, tasks)
    assert rest.startswith("ALERTS SENT BY MAIL THAT BELONG TO NO TASK\n") and "Something new" in rest


def test_alerts_on_task_pages(tmp_path):
    import sys, time
    sys.path.insert(0, "tools")
    import build_site
    from suai import alertlog
    now = time.time()
    alertlog.record(str(tmp_path), now - 3600, "[SuAI] UPS on battery: N1500_UPS2", "sent")
    alertlog.record(str(tmp_path), now - 1800, "[SuAI] Nitrogen tank NE: low level", "failed: timeout")
    card = build_site.alerts_card(str(tmp_path), "power", now - 7 * 86400, now)
    assert "UPS on battery: N1500_UPS2" in card and "Nitrogen" not in card and "kept since" in card
    assert "NOT DELIVERED" in build_site.alerts_card(str(tmp_path), "safety", now - 7 * 86400, now)
    assert "<p>None.</p>" in build_site.alerts_card(str(tmp_path), "hvac", now - 7 * 86400, now)
    assert build_site.alerts_card(str(tmp_path), "architecture", now - 7 * 86400, now) == ""
    page = "<main><header><h1>x</h1></header>\n<figure></figure>"
    assert build_site.with_alerts(page, card).index('id="alerts"') < page.index("<figure>") + len(card)
    major = '<main><header></header>\n<section class="card major"><h2>Major</h2></section><figure></figure>'
    out = build_site.with_alerts(major, card)
    assert out.index("card major") < out.index('id="alerts"') < out.index("<figure>")


def test_hvac_plant_mail(tmp_path):
    from suai import statuswatch, alertlog
    from suai.status import load_rules, breaks
    rules = [r for r in load_rules("config/status_rules.csv") if r["category"] in statuswatch.HVAC_CATEGORIES]
    assert len(rules) >= 30 and {r["rule"] for r in rules} == {"below", "above", "lt_min", "ge_max"}
    assert breaks("below", "0", "50") is None and breaks("below", "49.9", "50") and not breaks("below", "65", "50")
    pick = [r for r in rules if r["channel"] in ("INF_TB_HEATER_CEB_OUT_TE", "INF_DER_TE", "ENV_EER_TE")]
    tr = statuswatch.Tracker(tmp_path / "s.sqlite")
    t = 1480467000 + 315964800 - 18                                     # 4 Dec 2026 23:30 UTC
    ok = {"INF_TB_HEATER_CEB_OUT_TE": "66.0", "INF_DER_TE": "22.8", "ENV_EER_TE": "20.4"}
    tr.update(t - 600, pick, ok)
    tr.update(t, pick, dict(ok, INF_TB_HEATER_CEB_OUT_TE="49.6"))      # the TB boiler has stopped (DMS limit 50)
    tr.update(t + 100, pick, dict(ok, INF_TB_HEATER_CEB_OUT_TE="0"))   # a monitoring gap: neither a fault nor an end
    tr.update(t + 200, pick, dict(ok, INF_TB_HEATER_CEB_OUT_TE="48.9", INF_DER_TE="28.4"))
    assert tr.hvac_due(t + 290) == []                                   # boilers wait 5 min
    assert len(tr.events()) == 2                                        # the gap left the boiler event as it was
    tr.update(t + 1500, pick, dict(ok, INF_TB_HEATER_CEB_OUT_TE="49.6", INF_DER_TE="29.5"))
    due = tr.hvac_due(t + 1500)
    assert sorted(k[0] for _, k, _ in due) == ["INF_DER_TE", "INF_TB_HEATER_CEB_OUT_TE"]   # the room comes along
    subject, text = statuswatch.hvac_mail(due, pick, {"INF_TB_HEATER_CEB_OUT_TE": "49.6", "INF_DER_TE": "29.5"})
    assert subject.startswith("[SuAI] HVAC: 2 problems: TB heating supply to CEB 49.6")
    assert "below 50 (limit)" in text and "above 27 (limit)" in text            # the DMS limits
    assert alertlog.task_of(subject) == "AIR CONDITIONING (HVAC)"
    tr.mark_mailed([i for i, _, _ in due], t + 1500)
    assert tr.hvac_due(t + 3600) == []                                  # mailed once
    tr.update(t + 4000, pick, ok)                                       # back to normal
    tr.update(t + 4100, pick, dict(ok, ENV_EER_TE="14.0"))              # EE room too cold: same channel, other rule
    tr.update(t + 5400, pick, dict(ok, ENV_EER_TE="14.0", INF_DER_TE="29"))
    due = tr.hvac_due(t + 5400)
    assert [k for _, k, _ in due] == [("ENV_EER_TE", "EE room (CEB) cold")]   # the DER room was mailed < 6 h ago


def test_logbook_buffer_and_drafts(tmp_path, monkeypatch):
    import sys, time
    from suai import logbuffer, logdraft
    now = 1797500000.0                                                   # 17 Dec 2026
    day = lambda t: time.strftime("%d %b %Y", time.gmtime(t))
    book = {day(now - 3 * 86400): [{"id": 70307, "when": day(now - 3 * 86400) + " · 13:47", "section": "Infrastructures > Equipment",
                                     "author": "Davide Soldani", "title": "Boiler and DET electronic room problems",
                                     "body": "WEB boiler shutdown, TB boiler low LPG pressure; DET fan coils stopped."}],
            day(now - 40 * 86400): [{"id": 69984, "when": day(now - 40 * 86400) + " · 09:36", "section": "On-call intervention",
                                      "author": "Oncall-system", "title": "On-call intervention", "body": "WAB ACS problem: AHU inverter shut down."}],
            day(now - 400 * 86400): [{"id": 60000, "when": day(now - 400 * 86400) + " · 10:00", "section": "Vacuum",
                                       "author": "x", "title": "old", "body": "boiler"}]}
    reader = lambda d: book.get(time.strftime("%d %b %Y", time.strptime(d, "%Y-%m-%d")), [])
    db = logbuffer.open_db(tmp_path)
    assert logbuffer.refresh(db, now, reader=reader, pause=0) == 2              # the 400-day-old entry is outside the buffer
    db.execute("INSERT INTO entries VALUES (1, ?, 's', 'a', 't', 'b')", (now - 500 * 86400,))
    logbuffer.refresh(db, now, reader=reader, pause=0)
    assert db.execute("SELECT count(*) FROM entries").fetchone()[0] == 2         # pruned
    assert [e["id"] for _, e in logbuffer.search(db, ["boiler", "WEB"], now - 365 * 86400, now)] == [70307]
    report = ("SuAI weekly report\n\n" + "=" * 78 + "\nTASK 6: AIR CONDITIONING (HVAC)\n" + "=" * 78 + "\n\n"
              "--- Alerts sent by mail ---\n05 Dec 00:47 UTC  HVAC: 2 problems: TB heating supply to CEB 51.4; WEB boiler: water out 46.2\n\n"
              "--- Regulation loops ---\n  West End building\n    Hot loop   21.0 / 22.0 °C\n        -> further than 0.5 °C from its setpoint for 30 % of the time\n"
              + "=" * 78 + "\nKNOWLEDGE\n")
    text = logdraft.chapter(report, "AIR CONDITIONING (HVAC)")
    assert text.startswith("--- Alerts") and "KNOWLEDGE" not in text
    f = logdraft.findings(text)
    assert f[0].startswith("alert mailed: 05 Dec 00:47 UTC  HVAC") and f[1].startswith("Hot loop   21.0 / 22.0 °C: further than 0.5")
    assert {"WEB", "TB", "boiler"} <= set(logdraft.keywords("\n".join(f)))
    d = logdraft.draft(str(tmp_path), "AIR CONDITIONING (HVAC)", report, now - 7 * 86400, now, use_model=False)
    assert d["section"] == "Infrastructures > Air Conditioning" and d["model"] == ""
    assert [e["id"] for e in d["related"]] == [70307]
    out = logdraft.plain(d)
    assert "- alert mailed: 05 Dec 00:47 UTC" in out and "https://logbook.virgo-gw.eu/virgo/?r=70307" in out
    assert logdraft._clean("see #70307 and #12345", {70307}) == "see #70307 and an earlier entry"
    empty = logdraft.draft(str(tmp_path), "O2 SENSORS", report, now - 7 * 86400, now, use_model=False)
    assert empty["title"].endswith("nothing to report") and empty["related"] == []
    logdraft.make_all(str(tmp_path), "weekly", "2026-12-17", report, now - 7 * 86400, now, ["AIR CONDITIONING (HVAC)"], False, log=lambda *a: None)
    sys.path.insert(0, "tools")
    import build_site
    card = build_site.draft_card(logdraft.stored(str(tmp_path), "weekly", "2026-12-17")["AIR CONDITIONING (HVAC)"])
    assert "Logbook entry, ready to publish: Air conditioning (HVAC)" in card and "?r=70307" in card and "Copy the entry" in card
    assert build_site.with_drafts("<main>x</main>", card).endswith(card + "</main>")


def test_counter_racks():
    import numpy as np
    from suai import cleanwatch as c
    t = np.arange(0, 6 * 3600, 60.0) + c.STATUS_FROM                    # six hours of minutes
    pump = np.full(len(t), 2.0)
    for start in (5, 67, 129, 191, 253):                                  # the rack ran 5 cycles of 2 min, one every 62 min
        pump[start:start + 2] = 1
    pmax = pump.copy()
    pmax[300:310] = c.NOT_ANSWERING                                        # then its control module stopped answering
    cycles = c.rack_cycles(t, pump, pmax)
    assert len(cycles) == 5 and cycles[0] == (t[5], t[6] + 60)
    acq, inter = np.full(len(t), np.nan), np.full(len(t), np.nan)
    acq[::30], inter[::30] = 120, 3600                                    # programme read now and then
    acq[300:310] = inter[300:310] = c.NOT_ANSWERING
    assert abs(c.planned_cycles(acq, inter) - 6 * 3600 / 3720.0) < 0.01  # carried over the gaps
    assert c.programme_values(acq, inter) == [(120, 3720)] and c.every((120, 3720)) == "120 s every 62 min"
    st, err = np.full(len(t), 2.0), np.zeros(len(t))
    for start in (5, 67, 129, 191):                                       # the counter missed the last cycle
        st[start] = 6
    err[129] = 4                                                          # a flow error in the third
    st[140:180] = 6                                                       # and kept sampling 40 min on its own
    good, bad, missed, extra = c.counter_cycles(cycles, t, st, err)
    assert (good, bad, missed, extra) == (3, 1, 1, 40)
    assert c.follow_text((good, bad, missed, extra), 5) == ("3/5", "1 with an instrument error; not sampling in 1 rack cycle; in Sampling %d min outside the rack cycles" % extra)


def test_brief_proposals_line(monkeypatch):
    from suai import brief
    monkeypatch.setattr(brief.site, "get", lambda k: "http://site.example/suai" if k == "SUAI_SITE_URL" else "")
    r = {"t0": 0.0, "t1": 7 * 86400.0, "kind": "weekly", "day": "1970-01-08"}
    assert brief.proposals_line(dict(r, proposals=(0, 0))) == []
    one = brief.proposals_line(dict(r, proposals=(1, 1)))[1]
    assert one.startswith("1 new knowledge proposal from the Thor waits for your decision, accept") and one.endswith("http://site.example/suai/knowledge.html")
    assert "3 new knowledge proposals from the Thor wait for your decision (5 in all still waiting)" in brief.proposals_line(dict(r, proposals=(3, 5)))[1]
    assert brief.proposals_line(dict(r, proposals=(0, 2)))[1].startswith("No new knowledge proposal this week; 2 in all still waiting, accept")
    _, body = brief.compose(dict(r, proposals=(2, 2)), {"VACUUM": []}, "")
    assert "2 new knowledge proposals" in body


def test_weekly_brief(monkeypatch):
    from suai import brief
    bar = "=" * 78
    report = ("SuAI weekly report\n\n" + bar + "\nTASK 1: VACUUM\n" + bar + "\n\n--- Communication statuses ---\n"
              "  NEW AND STILL PRESENT (1)\n    Rack   CB UPS1   INF_CB_UPS1_COM_ST = -2   since Mon 14 Dec 08:08 (27.1 h)\n\n"
              "  CAME AND WENT (0 channels)\n\n" + bar + "\nTASK 6: AIR CONDITIONING (HVAC)\n" + bar + "\n\n--- Alerts sent by mail ---\n"
              "05 Dec 00:47 UTC  HVAC: TB boiler 46.2\n\n" + bar + "\nKNOWLEDGE\n")
    assert brief.new_items(brief.logdraft.chapter(report, "VACUUM")) == ["Rack CB UPS1 INF_CB_UPS1_COM_ST = -2 since Mon 14 Dec 08:08 (27.1 h)"]
    found, model = brief.issues(report, use_model=False)
    assert model == "" and found["AIR CONDITIONING (HVAC)"] == ["05 Dec 00:47 UTC  HVAC: TB boiler 46.2"] and found["O2 SENSORS"] == []
    monkeypatch.setattr(brief.llm, "available", lambda: "m")              # the model: a line naming a channel absent from the chapter is dropped
    monkeypatch.setattr(brief.llm, "chat", lambda *a, **k: {"tasks": [{"task": "VACUUM", "issues": ["CB UPS1 silent since 14 Dec 08:08", "VAC_FAKE_CH open"]}]})
    found, model = brief.issues(report)
    assert found["VACUUM"] == ["CB UPS1 silent since 14 Dec 08:08"] and model == "m"
    monkeypatch.setenv("SUAI_SITE_URL", "https://example/suai/")
    r = {"kind": "weekly", "day": "2026-12-15", "t0": 1797000000.0, "t1": 1797600000.0, "drafts": True}
    subject, body = brief.compose(r, found, model)
    assert subject == "[SuAI] Weekly report, 18 Dec 2026: 1 new issue"
    assert "https://example/suai/reports/weekly/2026-12-15/index.html" in body and "CLEAN ROOMS\n  nothing new" in body
    assert len(body.splitlines()) < 32


def test_o2_status_meaning():
    from suai.o2watch import status_text
    assert status_text(128) == "normal working"
    assert status_text(1025) == "fault to be reset + fault (or module offline)"
    assert status_text(640) == "test/maintenance + normal working"


def test_layout_of_the_vacuum_system():
    from suai import layout
    text = layout.text()
    assert "TUBELAL1200N - LAB1500N - TUBELAL1800N" in text
    assert "TOWERDET - SQZDET1 -[VAC_SQZDET1_VPST]- SQZDET2" in text
    assert ("TOWERNI", "VAC_VALVECENTRAL_VNSST", "CB") in layout.neighbours("TOWERBS")
    lines = {r["line"] for r in layout.rows()}
    assert lines == {"CB", "MC", "NORTH", "WEST", "SQZ", "ASIDE", "REMOTE"}
    assert "REMOTESCROLL -[VAC_REMOTESCROLL_VMCST]- TUBEMC" in text and "TUBEMC - TOWERMC" in text
    assert "TUBE1500W, beside TUBELAL1200W, not connected" in text
    assert "TUBELAL1200W - TUBELAL1800W" in text and "TUBE1500W" not in text.split("West arm")[1].split("\n")[0]


def test_a_drop_of_every_unit_at_once_is_not_the_units():
    """18 Dec 2026 08:44: the channel servlet stalled 11 min and every unit 'dropped'; that is SuAI's source, not the units."""
    from suai import instability
    cats = {"INF_A_UPS_COM_ST": "UPS", "INF_B_UPS_COM_ST": "UPS", "INF_C_UPS_COM_ST": "UPS", "INF_D_UPS_COM_ST": "UPS",
            "INF_E_UPS_COM_ST": "UPS"}
    t0, t1 = 1797000000, 1797000000 + 7 * 86400
    stall = [(ch, t0 + 1000, t0 + 1660, 0) for ch in cats]                          # all at once
    own = [("INF_A_UPS_COM_ST", t0 + 5000, t0 + 5100, 0), ("INF_A_UPS_COM_ST", t0 + 9000, t0 + 9100, 0)]
    common = instability.common_outages(stall + own, cats, t0, t1)
    assert common == [(t0 + 1000, t0 + 1660)]
    by = instability.summarize(stall + own, cats, t0, t1, common=common)
    units = {u["unit"]: u["drops"] for rows in by.values() for u in rows}
    assert units == {"A_UPS": 2}                                                     # only its own two drops
    long_ = [("INF_B_UPS_COM_ST", t0 + 500, t0 + 3000, 0)]                          # a silence spanning the outage
    by = instability.summarize(stall + long_, cats, t0, t1, common=common)
    b = [u for rows in by.values() for u in rows if u["unit"] == "B_UPS"][0]
    assert b["drops"] == 1 and b["missing"] == 2500 - 660                            # one drop, the outage not counted
    html_ = instability.card([u for rows in by.values() for u in rows], t0, t1, common=common)
    assert "Not counted against the units" in html_ and "for 11 min" in html_


def test_alerts_card_says_what_is_the_state_now(tmp_path):
    """Each mailed alert gets its present state: the events it announced, open or over."""
    import pathlib, sqlite3, sys
    sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "tools"))
    import build_site
    from suai import statuswatch
    t = 1797000000
    db = sqlite3.connect(str(tmp_path / "status.sqlite"))
    db.executescript(statuswatch.SCHEMA)
    ev = [(1, "INF_ELE_NAB_QGBT_Ptot_rms", "Board", "NAB board", "nodata", t - 3600, t + 7200, 0),
          (2, "INF_CB_UPS1_COM_ST", "Rack", "CB UPS1", "anomaly", t - 86400, None, 1),
          (3, "INF_CB_UPS1_CHARGE", "UPS", "CB UPS1 charge", "nodata", t - 86400, None, 1)]
    db.executemany("INSERT INTO events (id, channel, category, label, kind, start, end, preexisting) VALUES (?,?,?,?,?,?,?,?)", ev)
    db.execute("INSERT INTO mailed VALUES (1, ?)", (t,))
    db.commit()
    rows = [(t, "[SuAI] Power measurements: no data: NAB board (North arm), process ELE_NAB", "sent"),
            (t + 60, "[SuAI] UPS not communicating: CB_UPS1", "sent"),
            (t + 120, "[SuAI] Channel servlet frozen: no new data for 5 min", "sent"),
            (t + 300, "[SuAI] Channel servlet back", "sent"), (t + 400, "[SuAI] Pressure watch: 1 new item", "sent")]
    st = build_site.present_state(str(tmp_path), rows)
    assert st[0].startswith("over since") and st[1] == "<b>still present</b>"   # the link only, not its 2 channels
    assert st[2].startswith("back since") and st[3] == "running" and 4 not in st


def test_nab_lines_are_watched_for_their_data_only():
    """The four outgoing lines of the NAB board: a line can read 0 W; only the loss of its data is an event."""
    from suai import statuswatch, status
    rules = {r["channel"]: r for r in statuswatch.load_rules("config/status_rules.csv")}
    for x in ("OFFIC", "CDZ", "LABV", "QT1"):
        r = rules["INF_ELE_NAB_%s_Ptot_rms" % x]
        assert r["rule"] == "data" and r["category"] == "Board"
    assert status.breaks("data", "0") is False and status.breaks("data", "NOTEXIST") is None


def test_zeros_when_a_board_meter_comes_back_are_no_cut():
    """NAB, 18 Dec 2026 15:29: three days without data, then two minutes at 0 W before the real reading."""
    from suai import mains

    class S:
        def read_minutes(self, names, t0, t1):
            t = np.arange(t0, t1, 60.0)
            mean = np.full((len(t), len(names)), 12000.0)
            k = names.index("INF_ELE_NAB_QGBT_Ptot_rms")
            mean[100:200, k] = np.nan                       # no data
            mean[200:202, k] = 0.0                          # the meter coming back
            mean[300:303, k] = 0.0                          # a real cut
            return {"t": t, "mean": mean, "min": mean}
    r = next(x for x in mains.measure_other_boards(S(), 1797000000, 1) if x["board"] == "NAB")["data"]
    assert len(r["spans"]) == 1 and r["dead"] == 3


def test_every_femto_meter_is_watched_and_named_by_its_process():
    """All the power meters of the Femto processes: a status rule each, and the process that really reads them."""
    from suai import mains, statuswatch, instability
    rules = {r["channel"] for r in statuswatch.load_rules("config/status_rules.csv")}
    chans = set(open("config/channels.txt").read().split())
    for c in mains.femto_channels() + mains.phase_channels() + [x[2] for x in mains.FEMTO_OTHER]:
        assert c in rules and c in chans, c
    assert instability.unit_of("INF_ELE_TEB2_QGBT_Ptot_rms") == "ELE_QGBT"
    assert instability.unit_of("INF_ELE_NEB_CHLR12_Ptot_rms") == "ELE_NEB"
    assert instability.unit_of("INF_ELE_NAB_QGBT_Ptot_rms") == "ELE_NAB"
    assert instability.unit_of("INF_ELE_CBE_PV_Ptot_rms") == "ELE_PHV"


def test_power_stats_of_a_small_line_after_a_gap():
    """The photovoltaic plant reads 11 W at night: below the board threshold, but not a meter coming back."""
    from suai import mains

    class S:
        def read_minutes(self, names, t0, t1):
            t = np.arange(t0, t1, 60.0)
            mean = np.full((len(t), len(names)), np.nan)
            mean[-10:, 0] = 11.0
            return {"t": t, "mean": mean, "min": mean}
    st = mains.power_stats(S(), ["INF_ELE_CBE_PV_Ptot_rms"], 1797000000, 1)["INF_ELE_CBE_PV_Ptot_rms"]
    assert st["level"] == 11.0 and st["missing"] == 0 and st["since"] is not None


def test_anomaly_dates_go_to_their_own_column():
    from suai import site
    w, t = site.split_when("North arm 1500 m, RGA: 21 min on battery, last on 16 Dec 09:55 UTC; charge went down to 26 % on 16 Dec 10:41 UTC.")
    assert w == ["last 16 Dec 09:55"] and t == "North arm 1500 m, RGA: 21 min on battery; charge went down to 26 % at 10:41."
    w, t = site.split_when("Central Building, UPS1: no answer (X = -2), already silent when SuAI started watching it, 14 Dec 08:08 UTC.")
    assert w == ["since 14 Dec 08:08"] and t.endswith("already silent when SuAI started watching it.")
    w, t = site.split_when("15 Dec 09:38 UTC, SAS: overpressure lost; #70377  15 Dec 07:03")
    assert w == ["15 Dec 09:38"] and t == "SAS: overpressure lost; #70377  15 Dec 07:03"          # logbook times stay
    assert site.split_when("loop: further than 0.5 °C now.", 1797600000.0, 1797600030.0)[0] == ["now"]


def test_a_chiller_sawtooth_is_judged_over_its_cycle():
    """MCB chiller, 18 Dec 2026: 12.8 -> 16.8 °C every 19 min; the DMS limit (16 °C) is crossed at each top."""
    from suai import cycles
    t = np.arange(0, 3 * 86400, 60.0)
    ph = (t / 60) % 19
    saw = np.where(ph < 15, 12.8 + 4.0 * ph / 15, 16.8 - 4.0 * (ph - 15) / 4)
    cyc = cycles.learn(t, saw, saw - 0.1, saw + 0.1)
    assert abs(cyc["period"] - 19 * 60) <= 60 and 16.5 < cyc["top"] < 17.2 and 12.4 < cyc["bottom"] < 13.0
    sm = cycles.Smoother()
    sm.cycles = {"C": cyc}
    out = [float(sm.value("C", float(x), "%.2f" % v)) for x, v in zip(np.arange(0, 7200, 10.0), np.interp(np.arange(0, 7200, 10.0), t, saw))]
    assert max(out) < 16                                  # the tops are no longer readings above 16
    assert float(sm.value("C", 7210.0, "18.5")) == 18.5    # beyond its usual top: the compressor did not start
    flat = cycles.learn(t, np.full(len(t), 14.8), np.full(len(t), 14.7), np.full(len(t), 14.9))
    assert flat is None                                   # a channel that does not cycle is judged as before


def test_email_rules_list_every_threshold_with_its_source(tmp_path, monkeypatch):
    """The Email rules page: every numeric threshold of a task, where its value comes from, and a person's change."""
    from suai import mailrules, tuning
    monkeypatch.setenv("SUAI_DATA", str(tmp_path))
    th = mailrules.thresholds(str(tmp_path))
    hv = {r["channel"]: r for r in th["AIR CONDITIONING (HVAC)"]}
    assert "INF_MCB_CHILLER_OUT_TE" in hv and hv["INF_MCB_CHILLER_OUT_TE"]["effect"] == "mail after 5 min"
    assert set(mailrules.TASK_ORDER) >= set(th)
    db = tuning.open_db(str(tmp_path))
    base = tuning.catalogue()[("status_rules.csv", "INF_MCB_CHILLER_OUT_TE", "limit")]["value"]
    i = tuning.propose(db, "status_rules.csv", "INF_MCB_CHILLER_OUT_TE", "limit", base + 1, "set by A. Person: winter", source="person")
    tuning.decide(db, i, "active", "A. Person")
    db.close()
    r = {x["channel"]: x for x in mailrules.thresholds(str(tmp_path))["AIR CONDITIONING (HVAC)"]}["INF_MCB_CHILLER_OUT_TE"]
    assert r["now"] == tuning.fmt(base + 1) and r["source"].startswith("set by A. Person")
    assert mailrules.state_groups()["VACUUM"] and mailrules.mails()["O2 SENSORS"]
    assert r["effect"] == "mail after 5 min"
    assert {x["effect"] for x in mailrules.thresholds(str(tmp_path))["VACUUM"]} <= {mailrules.PAGE, "mail (DMS limits)"}


def test_o2_and_tank_data_losses_are_low_alerts():
    from suai import people
    assert people.level_of("[SuAI] Nitrogen tanks: no data: NE1 liquid-nitrogen tank level")[0] == "LOW"
    assert people.level_of("[SuAI] O2 sensors: no data: CB O2 sensor 1")[0] == "LOW"
    assert people.level_of("[SuAI] O2 sensors: not communicating: O2 rack CB")[0] == "LOW"
    assert people.level_of("[SuAI] Nitrogen tank Central Building: LEVEL LOW: 1.0 m3")[0] == "HIGH"


def test_units_lost_in_the_same_minute_make_one_mail_and_no_repeat(tmp_path, monkeypatch):
    """20 Dec 2026, 04:42 UTC: the SQZ0N rack, the 65N UPS and the FCB compressed air stopped together; four mails went
    out. Now: one mail at 10 min naming all three, then nothing for the instruments of the rack or the FCB data."""
    from suai import statuswatch as sw
    monkeypatch.setattr(sw, "comm_task", sw.comm_task)
    rules = [dict(category="Rack", label="SQZ0N", channel="VAC_SQZ0N_RackStatus", rule="in:-1|-2", limit=""),
             dict(category="Instrument com", label="SQZ0N_M1", channel="VAC_SQZ0N_M1_COMST", rule="in:1", limit=""),
             dict(category="Rack", label="65N UPS", channel="INF_N65_UPS_COM_ST", rule="in:-1|-2", limit=""),
             dict(category="Air compressor", label="FCB compressed air", channel="INF_FCB_COMP_PRES", rule="below", limit="6")]
    tr, t0 = sw.Tracker(tmp_path / "s.sqlite"), 1.8e9
    ok = {"VAC_SQZ0N_RackStatus": "0", "VAC_SQZ0N_M1_COMST": "0", "INF_N65_UPS_COM_ST": "0", "INF_FCB_COMP_PRES": "7.3"}
    lost = {"VAC_SQZ0N_RackStatus": "-1", "VAC_SQZ0N_M1_COMST": "NOTEXIST", "INF_N65_UPS_COM_ST": "-1", "INF_FCB_COMP_PRES": "NOTEXIST"}
    tr.update(t0, rules, ok)
    for t in range(10, 640, 10):
        tr.update(t0 + t, rules, lost)
    now = t0 + 640
    quiet, comm = tr.ups_silent(now), tr.comm_silent(now)
    assert [u for _, u, _ in quiet] == ["N65_UPS"] and list(comm) == ["VACUUM"]
    s0, more = tr.lost_together(quiet, comm, rules)
    assert s0 == t0 + 10 and [m[0] for m in more] == ["INF_FCB_COMP_PRES"]          # the rack's own instrument is not added
    parts = [sw.ups_silent_mail(quiet, 20, {}, lost), sw.comm_mail("VACUUM", *comm["VACUUM"], rules, lost)]
    subject, body = sw.together_mail(s0, parts, more)
    assert subject.startswith("[SuAI] Lost at once at ") and "N65_UPS" in subject and "rack SQZ0N" in subject and "FCB compressed air" in subject
    tr.mark_mailed([i for i, _, _ in quiet] + [e[0] for d, _ in comm.values() for e in d], now)
    tr.announce([(ch, start) for ch, _, _, start in more])
    for t in range(650, 2000, 10):                                   # the data losses pass 30 min: no new mail
        tr.update(t0 + t, rules, lost)
    assert tr.comm_silent(t0 + 2000) == {} and tr.ups_silent(t0 + 2000) == []
    from suai import people
    assert people.level_of(subject)[0] == "MEDIUM"


def test_a_lone_task_keeps_its_own_mail(tmp_path):
    from suai import statuswatch as sw
    rules = [dict(category="Rack", label="SQZ0N", channel="VAC_SQZ0N_RackStatus", rule="in:-1|-2", limit="")]
    tr, t0 = sw.Tracker(tmp_path / "s.sqlite"), 1.8e9
    tr.update(t0, rules, {"VAC_SQZ0N_RackStatus": "0"})
    for t in range(10, 640, 10):
        tr.update(t0 + t, rules, {"VAC_SQZ0N_RackStatus": "-1"})
    assert tr.lost_together([], tr.comm_silent(t0 + 640), rules) is None


def test_an_rga_without_spectrum_is_a_low_mail_apart_from_a_leak():
    from suai import leakwatch, people
    news = [("North arm 1500 m (Gc4)", "NO SPECTRUM: masses 28, 32 and 18 read alike or zero on 1 of the last 21 days (filament?)"),
            ("West arm 1500 m (Ge4)", "possible air leak: masses 28 and 32 up")]
    got = dict(leakwatch.mail_groups(news))
    assert set(got) == {"[SuAI] Air-leak watch: RGA without spectrum: North arm 1500 m (Gc4)",
                        "[SuAI] Air-leak watch: possible air leak: West arm 1500 m (Ge4)"}
    assert {s.split(": ")[1]: people.level_of(s)[0] for s in got} == {"RGA without spectrum": "LOW", "possible air leak": "HIGH"}


def test_a_regulation_loop_away_from_its_setpoint_mails_once(tmp_path):
    from suai import hvac, statuswatch as sw
    tr = sw.Tracker(tmp_path / "s.sqlite")
    row = lambda out, minutes=120: dict(place="OPT", label="Cold loop", value="HVAC_OPT_COLD_TE", unit="degC", tol="0.5", minutes=minutes,
                                        out=out, worst=1.6, limit=1.0, setpoint="SP", alarm=0, now=19.4, sp=21.0, output=100.0)
    due, still = tr.loop_check([row(0.0)], 1.8e9)                      # first check: all well
    assert due == [] and still == []
    due, still = tr.loop_check([row(0.95)], 1.8e9 + 600)
    assert [k for k, _, _ in due] == ["loop:HVAC_OPT_COLD_TE:away"]
    subject, body = sw.loops_mail(due, still, 1.8e9 + 600)
    assert subject == "[SuAI] HVAC loops: OPT Cold loop" and "regulator at its limit (cannot bring it back)" in body
    tr.loops_told(due, 1.8e9 + 600)
    assert tr.loop_check([row(0.95)], 1.8e9 + 1200)[0] == []           # told: not again
    assert tr.loop_check([row(0.7)], 1.8e9 + 1800)[0] == []            # in between: the episode stays open
    tr.loop_check([row(0.2)], 1.8e9 + 2400)                            # back: episode closed
    assert tr.loop_check([row(0.95)], 1.8e9 + 3000)[0] == []           # again within a day: not mailed
    assert tr.loop_check([row(0.95)], 1.8e9 + 3000 + hvac.LOOP_REMAIL)[0]   # a day later: mailed


def test_a_loop_already_wrong_at_the_first_check_is_not_mailed(tmp_path):
    from suai import statuswatch as sw
    tr = sw.Tracker(tmp_path / "s.sqlite")
    row = dict(place="INJ", label="Supply pressure", value="HVAC_INJ_PRES_OUT", unit="Pa", tol="25", minutes=120, out=1.0, worst=168,
               limit=1.0, setpoint="SP", alarm=0, now=82.5, sp=250.0, output=100.0)
    due, still = tr.loop_check([row], 1.8e9)
    assert due == [] and len(still) == 1 and still[0][4]


def test_a_threshold_of_the_code_is_changed_and_reverted_on_the_page(tmp_path, monkeypatch):
    from suai import mailrules, pressurewatch, tuning
    monkeypatch.setenv("SUAI_DATA", str(tmp_path))
    db = tuning.open_db(str(tmp_path))
    assert tuning.propose(db, "settings", "pressurewatch.HOLD", "value", 12.5, "x", source="person") is None   # minutes: whole
    assert tuning.propose(db, "settings", "pressurewatch.HOLD", "value", 40, "x", source="learned") is None    # SuAI: a factor 2 at most
    i = tuning.propose(db, "settings", "pressurewatch.HOLD", "value", 15, "set by A. Person: too many episodes", source="person")
    tuning.decide(db, i, "active", "A. Person")
    try:
        tuning.apply_settings(str(tmp_path))
        assert pressurewatch.HOLD == 15 and isinstance(pressurewatch.HOLD, int)
        row = {r["key"]: r for r in mailrules.code_settings(str(tmp_path))["VACUUM"]}["pressurewatch.HOLD"]
        assert row["now"] == "15" and row["code"] == "10" and row["mail"] == "Pressure watch"
        assert "for 15 min" in next(m["value"] for m in mailrules.mails()["VACUUM"] if m["subject"].startswith("Pressure watch"))
        tuning.decide(db, i, "reverted", "A. Person")
        tuning.apply_settings(str(tmp_path))
        assert pressurewatch.HOLD == 10
        assert {r["key"]: r for r in mailrules.code_settings(str(tmp_path))["VACUUM"]}["pressurewatch.HOLD"]["history"]
    finally:
        db.close()
        pressurewatch.HOLD = 10


def test_the_hvac_delay_of_a_kind_and_a_share_are_changed_on_the_page(tmp_path, monkeypatch):
    from suai import mailrules, statuswatch, tanks, tuning
    monkeypatch.setenv("SUAI_DATA", str(tmp_path))
    db = tuning.open_db(str(tmp_path))
    i = tuning.propose(db, "settings", "statuswatch.HVAC_AFTER.Chilled water", "value", 1800, "x", source="person")
    assert tuning.propose(db, "settings", "tanks.LOW", "value", 0.0, "x", source="person") is None        # a share: 0 < x < 1
    j = tuning.propose(db, "settings", "tanks.LOW", "value", 0.2, "x", source="person")
    tuning.decide(db, i, "active", "A. Person")
    tuning.decide(db, j, "active", "A. Person")
    try:
        tuning.apply_settings(str(tmp_path))
        assert statuswatch.HVAC_AFTER["Chilled water"] == 1800 and tanks.LOW == 0.2
        assert "chilled water 30 min" in mailrules.mails()["AIR CONDITIONING (HVAC)"][0]["after"]
        for k in (i, j):
            tuning.decide(db, k, "reverted", "A. Person")
        tuning.apply_settings(str(tmp_path))
        assert statuswatch.HVAC_AFTER["Chilled water"] == 300 and tanks.LOW == 0.15
    finally:
        db.close()
        statuswatch.HVAC_AFTER["Chilled water"], tanks.LOW = 300, 0.15


def test_a_squeezing_bench_without_data_is_an_hvac_loss_named_by_its_process(tmp_path):
    from suai import instability, statuswatch as sw
    rules = [r for r in sw.load_rules("config/status_rules.csv") if r["channel"].startswith(("HVAC_FCIB_", "HVAC_FCEB_"))
             and r["category"] == "HVAC loop"]
    assert len(rules) == 14 and {r["rule"] for r in rules} == {"data"}
    r = next(r for r in rules if r["channel"] == "HVAC_FCIB_TE")
    assert sw.comm_task(r["channel"], r["category"], "nodata") == "AIR CONDITIONING (HVAC)"
    assert instability.task_of(r["channel"], r["category"]) == "AIR CONDITIONING (HVAC)"
    assert instability.unit_of("HVAC_FCIB_TE") == "EurothermServer2"
    tr, t0 = sw.Tracker(tmp_path / "s.sqlite"), 1.8e9
    tr.update(t0, [r], {"HVAC_FCIB_TE": "21.0"})
    for t in range(10, sw.NODATA_AFTER + 20, 10):
        tr.update(t0 + t, [r], {"HVAC_FCIB_TE": "NaN"})
    due = tr.comm_silent(t0 + sw.NODATA_AFTER + 20)
    subject, body = sw.comm_mail("AIR CONDITIONING (HVAC)", *due["AIR CONDITIONING (HVAC)"], [r], {"HVAC_FCIB_TE": "NaN"})
    assert subject == "[SuAI] HVAC: no data: Squeezing input bench (FCIB) room temperature, process EurothermServer2"


def test_a_person_may_set_the_venting_flow_three_times_lower(tmp_path, monkeypatch):
    from suai import tuning
    monkeypatch.setenv("SUAI_DATA", str(tmp_path))
    cat = tuning.catalogue()
    assert tuning.check(cat, "settings", "ventwatch.VENT_ON", "value", 0.1, person=True) == ""
    assert tuning.check(cat, "settings", "ventwatch.VENT_ON", "value", 0.1) != ""                  # not as a suggestion of SuAI
    assert tuning.check(cat, "settings", "ventwatch.VENT_ON", "value", -0.1, person=True) == "a positive value is needed"
    assert tuning.check(cat, "settings", "pressurewatch.HOLD", "value", 2.5, person=True) == "a whole number is needed"


def test_a_status_rule_says_its_values_in_words():
    from suai import mailrules
    assert mailrules.meaning("Valve", "0|3|4|5|6|7".split("|")) == "moving, or status not connected (0); communication error (3); in fault (4, 5, 6, 7)"
    assert mailrules.meaning("Safety action", ["1", "2", "-1"]) == "OFF, not armed (1); TRIGGERED (2); a channel is missing (-1)"
    assert mailrules.meaning("UPS", ["1"]) == ""


def test_a_rack_just_back_still_covers_its_instruments(tmp_path):
    """21 Dec 2026: rack TUBE1500W mailed at 08:39, back at 08:53; four of its instruments silent from 09:07 to 09:23
    made a mail of their own at 09:17. Within an hour of the rack's return they are no mail of their own.
    (Told here on a rack of Virgo: the instruments of that station, not part of Virgo, no longer make a mail at all.)"""
    from suai import statuswatch as sw
    rules = [dict(category="Rack", label="TOWERBS", channel="VAC_TOWERBS_RackStatus", rule="in:-1|-2", limit=""),
             dict(category="Instrument com", label="TOWERBS MG", channel="VAC_TOWERBS_MG_COMST", rule="in:1", limit="")]
    tr, t0 = sw.Tracker(tmp_path / "s.sqlite"), 1.8e9
    tr.update(t0, rules, {"VAC_TOWERBS_RackStatus": "0", "VAC_TOWERBS_MG_COMST": "0"})
    for t in range(10, 640, 10):
        tr.update(t0 + t, rules, {"VAC_TOWERBS_RackStatus": "-1", "VAC_TOWERBS_MG_COMST": "0"})
    due = tr.comm_silent(t0 + 640)["VACUUM"][0]
    tr.mark_mailed([e[0] for e in due], t0 + 640)
    tr.update(t0 + 1500, rules, {"VAC_TOWERBS_RackStatus": "0", "VAC_TOWERBS_MG_COMST": "0"})      # the rack is back
    for t in range(2300, 3400, 10):                                                                   # an instrument is not
        tr.update(t0 + t, rules, {"VAC_TOWERBS_RackStatus": "0", "VAC_TOWERBS_MG_COMST": "1"})
    assert tr.comm_silent(t0 + 3400) == {}
    for t in range(3400, 5200, 10):                                  # still silent an hour after the rack came back: mailed
        tr.update(t0 + t, rules, {"VAC_TOWERBS_RackStatus": "0", "VAC_TOWERBS_MG_COMST": "1"})
    assert [e[1] for e in tr.comm_silent(t0 + 5200)["VACUUM"][0]] == ["VAC_TOWERBS_MG_COMST"]


def test_channels_of_one_process_are_named_once_in_the_subject():
    from suai import statuswatch as sw
    rows = [(i, "INF_ELE_NAB_%s_Ptot_rms" % x, "Board", "NAB board (North arm) line %s without data" % x, "nodata",
             1.8e9, 0, None, "POWER SUPPLIES (UPS)") for i, x in enumerate(("OFFIC", "CDZ", "LABV"))]
    rules = [dict(category="Board", label=r[3], channel=r[1], rule="below", limit="0") for r in rows]
    subject, body = sw.comm_mail("POWER SUPPLIES (UPS)", rows, rows, rules, {})
    assert str(subject) == "[SuAI] Power measurements: no data: NAB board (North arm) line OFFIC, CDZ, LABV (process ELE_NAB)"
    assert subject.family == "Power measurements: no data" and len(subject.items) == 3


def test_a_loop_wrong_every_day_is_mailed_once_as_recurring(tmp_path):
    """OPT Cold loop, 21-25 Dec 2026: wrong every evening, mailed each week. Now one mail saying it recurs, then none."""
    import numpy as np
    from suai import hvac, statuswatch as sw
    from suai.store import Store
    day0 = 1797724800.0                                             # 20 Dec 2026 00:00 UTC
    st = Store(tmp_path)
    for k in range(5 * 1440):                                        # every day 19:00-23:59 at 22 degC, setpoint 21
        t = day0 + 60 * k
        v = 22.0 if (k % 1440) >= 19 * 60 else 21.0
        st.add_minute(t, ["HVAC_OPT_COLD_TE", "SP"], np.array([v, 21.0]), np.array([v, 21.0]), np.array([v, 21.0]), np.ones(2))
    st.close()
    row = dict(place="OPT", label="Cold loop", value="HVAC_OPT_COLD_TE", setpoint="SP", unit="degC", tol="0.5", minutes=120,
               out=0.95, worst=1.0, limit=1.0, alarm=0, now=22.0, sp=21.0, output=-100.0, since=None)
    now = day0 + 5 * 86400 + 20 * 3600                               # 25 Dec 20:00
    days = hvac.recurrence(Store(tmp_path), [row], now)
    assert len(days["HVAC_OPT_COLD_TE"]) == 5
    tr = sw.Tracker(tmp_path / "s.sqlite")
    tr.loop_check([dict(row, out=0.0)], now - 3600)
    due, still = tr.loop_check([row], now)
    send, recur = tr.loops_recurring(due, days)
    assert [k for k, _, _ in send] == list(recur) == ["loop:HVAC_OPT_COLD_TE:away"]
    subject, body = sw.loops_mail(send, still, now, recur)
    assert "RECURS: also wrong on 5 of the last 7 days" in body
    tr.loops_told(due, now)
    tr.recurring_told(list(recur))
    tr.loop_check([dict(row, out=0.0)], now + 3600)                  # quiet at night, wrong again the next evening
    due, _ = tr.loop_check([row], now + 86400 + 600)
    assert due and tr.loops_recurring(due, days)[0] == []            # recurring, already said: no mail
    assert tr.loops_recurring(due, {})[0] == due                     # no longer recurring: mailed as usual


def test_a_loop_is_judged_once_its_window_has_data_and_humidity_wording():
    from suai import hvac
    d = dict(place="FCIB", label="Humidity", value="HVAC_FCIB_HU", unit="rH%", tol="10", minutes=10, out=1.0, worst=33.5,
             limit=0.0, alarm=0, now=83.5, sp=50.0, output=0.0)
    assert hvac.loop_state(d, "away") is None                       # back since 10 min: not judged
    d["minutes"] = 100
    assert hvac.loop_state(d, "away") is True
    assert "air too humid with the humidifier off" in hvac.loop_text(d, "away")


def test_a_meter_lost_in_a_supply_cut_waits_for_the_end_of_the_cut(tmp_path):
    """22 Dec 2026: the NAB meter lost its data in each 1500N cut, a mail each time beside "UPS on battery"."""
    from suai import statuswatch as sw
    rules = [dict(category="Board", label="NAB board (North arm) line CDZ", channel="INF_ELE_NAB_CDZ_Ptot_rms", rule="below", limit="0"),
             dict(category="UPS", label="N1500_UPS1 on battery", channel="INF_N1500_UPS1_BATTERY_WORK_ST", rule="in:1", limit="")]
    tr, t0 = sw.Tracker(tmp_path / "s.sqlite"), 1.8e9
    tr.update(t0, rules, {"INF_ELE_NAB_CDZ_Ptot_rms": "40", "INF_N1500_UPS1_BATTERY_WORK_ST": "0"})
    for t in range(10, 2400, 10):                                   # cut from +10 s, meter silent from +30 s
        tr.update(t0 + t, rules, {"INF_ELE_NAB_CDZ_Ptot_rms": "40" if t < 30 else "NOTEXIST", "INF_N1500_UPS1_BATTERY_WORK_ST": "1"})
    assert tr.comm_silent(t0 + 2400) == {}                           # explained by the cut
    for t in range(2400, 3000, 10):                                 # the cut ends, the meter stays silent
        tr.update(t0 + t, rules, {"INF_ELE_NAB_CDZ_Ptot_rms": "NOTEXIST", "INF_N1500_UPS1_BATTERY_WORK_ST": "0"})
    assert tr.comm_silent(t0 + 3000) == {}                           # within 15 min of the end: still waits
    for t in range(3000, 3400, 10):
        tr.update(t0 + t, rules, {"INF_ELE_NAB_CDZ_Ptot_rms": "NOTEXIST", "INF_N1500_UPS1_BATTERY_WORK_ST": "0"})
    assert list(tr.comm_silent(t0 + 3400)) == ["POWER SUPPLIES (UPS)"]   # still silent after: mailed


def test_a_ups_on_battery_running_low_is_mailed_once_a_day(tmp_path):
    """22 Dec 2026: N1500_UPS1, feeding the 1500N network, emptied four times without a mail."""
    import numpy as np
    from suai import people, statuswatch as sw
    from suai.store import Store
    rules = [dict(category="UPS", label="N1500_UPS1 on battery", channel="INF_N1500_UPS1_BATTERY_WORK_ST", rule="in:1", limit="")]
    tr, t0 = sw.Tracker(tmp_path / "s.sqlite"), 1797897600.0 + 8 * 3600      # 22 Dec 2026 08:00 UTC
    on = {"INF_N1500_UPS1_BATTERY_WORK_ST": "1"}
    off = {"INF_N1500_UPS1_BATTERY_WORK_ST": "0"}
    tr.update(t0, rules, off)
    for t in range(10, 600, 10):                                    # a first spell, then mains back
        tr.update(t0 + t, rules, on)
    tr.update(t0 + 600, rules, off)
    st = Store(tmp_path)
    for k in range(-5, 3):                                          # it starts its next spell at 66 %
        st.add_minute(t0 + 1800 + 60 * k, ["INF_N1500_UPS1_UBCL"], np.array([66.0]), np.array([66.0]), np.array([66.0]), np.ones(1))
    st.close()
    for t in range(1800, 2400, 10):
        tr.update(t0 + t, rules, on)
    longer = tr.ups_on_battery(t0 + 2400)
    before = sw.not_recharged(tr, Store(tmp_path), longer)
    assert before["N1500_UPS1"][0] == 66.0
    _, body = sw.ups_battery_mail(longer, 38, {}, {}, before)
    assert "started this spell at 66 %: not recharged since its previous spell, ended 08:10 UTC" in body
    assert tr.battery_low_due(t0 + 2400, {"N1500_UPS1": 55}) == []                 # above 40 %
    assert tr.battery_low_due(t0 + 2400, {"N1500_UPS1": 0}) == []                  # 0: does not answer
    due = tr.battery_low_due(t0 + 2400, {"N1500_UPS1": 38})
    assert [u for u, _, _ in due] == ["N1500_UPS1"]
    desc = {"N1500_UPS1": {"place": "N1500", "label": "UPS19", "serves": "network", "interlock": ""}}
    subject, body = sw.battery_low_mail(due, desc, {"INF_N1500_UPS1_RBT": 9}, {"N1500_UPS1": tr.battery_spells("N1500_UPS1", people.day_start(t0))})
    assert str(subject) == "[SuAI] UPS battery low: N1500_UPS1 38 %" and people.level_of(subject) == ("HIGH", "day")
    assert "on battery 2 times today, from 08:00, 08:30" in body and "that network goes down" in body
    tr.battery_low_told(["N1500_UPS1"], t0 + 2400)
    assert tr.battery_low_due(t0 + 3000, {"N1500_UPS1": 20}) == []                 # once a day


def test_losses_found_after_suai_was_blind_are_not_dated_to_its_return(tmp_path):
    """22 Dec 2026: SuAI offline 14:33-15:07; the RGA1500N losses were mailed "Lost at once at 15:07: one cause is likely"."""
    from suai import statuswatch as sw
    tr = sw.Tracker(tmp_path / "s.sqlite")
    a, b = 1797897600.0 + 52380, 1797897600.0 + 54474               # 22 Dec 14:33:00 - 15:07:54
    tr.note_blind(a, b)
    assert tr.blind_at(b + 2) == (a, b) and tr.blind_at(b + 600) is None
    parts = [sw.ups_silent_mail([(1, "RGA_N1500_UPS", b + 2)], 38, {}, {}, (), tr.blind_at(b + 2))]
    subject, body = sw.together_mail(b + 2, parts, [("VAC_RGA1500N_M3_COMST", "RGA1500N M3", "VACUUM", b + 2)], tr.blind_at(b + 2))
    assert str(subject).startswith("[SuAI] Found missing after SuAI's 35 min without readings: RGA_N1500_UPS")
    assert "stopped at some time between" in body and "14:33 and 15:07 UTC" in body and "one cause is likely" not in body
    from suai import people
    assert people.level_of(subject)[0] == "MEDIUM"
    subject, body = sw.together_mail(b + 2, parts, [])
    assert str(subject).startswith("[SuAI] Lost at once at 15:07 UTC") and "one cause is likely" in body


def test_old_silences_are_folded_into_one_line():
    """Each vacuum mail listed the units silent since 11-14 Dec 2026 again ("20 in all")."""
    import time as _t
    from suai import statuswatch as sw
    now = _t.time()
    row = lambda i, ch, first: (i, ch, "Instrument com", ch, "anomaly", first, 1, None, "VACUUM")
    due = [row(1, "VAC_TUBE1500W_MG_COMST", now - 700)]
    every = due + [row(2, "VAC_CRYO1500W_LS1_COMST", now - 14 * 86400), row(3, "VAC_CRYOLINK_MG_COMST", now - 14 * 86400),
                   row(4, "VAC_LAB1500N_1_SICEMCOMST", now - 3 * 86400)]
    _, body = sw.comm_mail("VACUUM", due, every, [], {})
    assert "rack LAB1500N_1" in body and "SICEM: already silent" in body  # recent: listed in full
    assert "and 2 silent since before" in body and "CRYO1500W LS1, CRYOLINK MG (weekly report)" in body
    assert "CRYO1500W LS1:" not in body


def test_suai_blind_spells_are_listed_in_the_weekly_report(tmp_path):
    from suai import statuswatch as sw
    tr = sw.Tracker(tmp_path / "s.sqlite")
    d22 = 1797897600.0
    for a, b in ((36651, 39272), (39536, 40006), (47086, 48618)):
        tr.note_blind(d22 + a, d22 + b)
    text = sw.blind_section(tr.db, d22, d22 + 86400)
    assert text.startswith("SUAI WITHOUT READINGS: 3 times, 77 min in all") and "22 Dec 10:10 - 10:54 UTC  (44 min)" in text
    assert sw.blind_section(tr.db, d22 + 86400, d22 + 2 * 86400) == ""


def test_tank_below_its_dms_limit_is_mailed_once_a_day(tmp_path):
    import numpy as np
    from suai import tanks
    class FakeStore:
        def __init__(self, level): self.level = level
        def read_minutes(self, names, t0, t1):
            t = np.arange(t0, t1, 60.0); lv = np.full(len(t), self.level)
            lv[5] = 24.3; lv[9] = -6.4                                   # spikes of the sensor
            return {"t": t, "mean": np.column_stack([lv, np.full(len(t), 1.3)])}
    rules = [{"channel": "VAC_NE1_LN2_LEVEL", "rule": "lt_min", "limit": "4"},
             {"channel": "VAC_CB3_LN2_LEVEL", "rule": "lt_min", "limit": "10"}]
    con = tanks.open_db(tmp_path)
    now = 1797984000.0 + 10 * 3600
    assert tanks.dms_alerts(FakeStore(11.0), con, rules, now) == []
    mails = tanks.dms_alerts(FakeStore(3.9), con, rules, now)
    assert [s for s, _ in mails] == ["[SuAI] Nitrogen tank Central Building: LEVEL BELOW THE DMS LIMIT: 3.9 m3 (limit 10)",
                                     "[SuAI] Nitrogen tank North End building: LEVEL BELOW THE DMS LIMIT: 3.9 m3 (limit 4)"]
    assert tanks.dms_alerts(FakeStore(3.9), con, rules, now + 3600) == []          # once a day
    assert len(tanks.dms_alerts(FakeStore(3.9), con, rules, now + 86400)) == 2


def test_tank_level_spikes_are_smoothed():
    from suai.statuswatch import RunningMedian
    m = RunningMedian(600)
    out = [m.value("L", t * 60.0, v) for t, v in enumerate(["16.5", "16.4", "-6.4", "16.5", "24.3", "16.4", "NOTEXIST"])]
    assert out[2] == "16.4" and out[4] == "16.5" and out[6] == "NOTEXIST"


def test_leak_watch_mails_blind_analysers_and_one_bad_day_is_not_no_spectrum(tmp_path):
    from suai import leakwatch
    w = leakwatch.Watch(tmp_path / "leak.sqlite")
    r = lambda st, text: [{"prefix": "VAC_X", "label": "North tube 1200 m", "status": st, "text": text, "since": 0.0}]
    assert w.transitions(r("quiet", "quiet"), 1.0) == []
    news = w.transitions(r("silent", "no clean data since 30 Nov 2026"), 2.0)
    assert [s for s, _ in leakwatch.mail_groups(news)] == ["[SuAI] Air-leak watch: RGA without usable data: North tube 1200 m"]
    assert w.transitions(r("silent", "no clean data since 30 Nov 2026"), 3.0) == []
    news = w.transitions(r("quiet", "quiet"), 4.0)
    assert [s for s, _ in leakwatch.mail_groups(news)] == ["[SuAI] Air-leak watch: RGA data back: North tube 1200 m"]
    line = leakwatch.coverage(r("quiet", "") + [{"label": "BS tower", "status": "stuck"}, {"label": "PR link", "status": "silent"}])
    assert line == "  Evaluated: 1 of 3 analysers; blind on BS tower, PR link"


def test_pressure_watch_names_the_gauge_and_tells_worse_and_end_once(tmp_path):
    import sqlite3
    from suai import pressurewatch as pw, people
    con = sqlite3.connect(str(tmp_path / "p.sqlite")); con.executescript(pw.SCHEMA)
    t0 = 1797526020.0                                                         # 17 Dec 2026 14:47 UTC
    e = {"kind": "gauge", "key": "VAC_TUBELAL1200W_MG1_CH1", "start": t0, "end": t0 + 3600, "peak": 1.9, "base": 4.6e-9,
         "label": "TUBEW 1200W G21", "volume": "TUBEW", "verdict": "UNEXPLAINED: no valve movement, no logbook entry",
         "open": True, "holding": [], "moved": [], "logs": []}
    pw.save(con, [e])
    assert pw.subject_of([e]) == "[SuAI] Pressure watch: TUBEW 1200W G21 rising x1.9, unexplained"
    limits = {"VAC_TUBELAL1200W_MG1_CH1": 1e-8}
    assert pw.follow_ups(con, [e], limits, t0 + 7200) == []                   # not mailed yet: no follow-up
    con.execute("UPDATE episodes SET notified=1")
    assert pw.follow_ups(con, [e], limits, t0 + 7200) == []                   # 8.7e-9: below the DMS limit
    e.update(peak=5.7, end=t0 + 3 * 86400)
    (s, body, key, bit), = pw.follow_ups(con, [e], limits, t0 + 3 * 86400)
    assert s == "[SuAI] Pressure watch: TUBEW 1200W G21 WORSE: 2.62e-08 mbar, above its DMS limit 1e-08 mbar" and bit == pw.WORSE
    assert people.level_of(s)[0] == "HIGH"
    con.execute("UPDATE episodes SET notified=notified|?", (bit,))
    assert pw.follow_ups(con, [e], limits, t0 + 3 * 86400 + 3600) == []       # hovering at the limit: told once
    e.update(open=False, end=t0 + 4 * 86400)
    (s, body, key, bit), = pw.follow_ups(con, [e], limits, t0 + 4 * 86400 + 600)
    assert s == "[SuAI] Pressure watch: TUBEW 1200W G21 back to its usual level" and "after 4.0 days" in body
    assert people.level_of(s)[0] == "LOW"


def test_pressure_limits_follow_the_dms_a_little_stricter(monkeypatch):
    from suai import dms, status
    dmsb = {"VAC_TUBELAL1200W_MG1_CH1": 1e-7, "VAC_LINK_PR3": 1e-6, "INF_X_TE": 30.0}
    monkeypatch.setattr(dms, "bound", lambda ch, side, path=None: dmsb.get(ch))
    rules = status.follow_dms([
        {"category": "Pressure", "channel": "VAC_TUBELAL1200W_MG1_CH1", "rule": "ge_max", "limit": "1e-08"},
        {"category": "Pressure", "channel": "VAC_LINK_PR3", "rule": "ge_max", "limit": "1e-06"},
        {"category": "HVAC loop", "channel": "INF_X_TE", "rule": "ge_max", "limit": "28"}])
    assert [r["limit"] for r in rules] == ["5e-08", "5e-07", "30"]       # the DMS raised is followed, at half
    assert rules[0]["dms_limit"] == "1e-07"


def test_weekly_report_folds_unit_statuses_and_shows_limits_in_force():
    from suai import statuswatch as sw
    t = 1797984000.0
    ev = lambda unit, st, kind="nodata", start=t, end=None, ch=None: {
        "channel": ch or "INF_%s_%s" % (unit.replace(" ", "_"), st.replace(" ", "_")), "label": "%s: %s" % (unit, st), "category": "UPS",
        "kind": kind, "start": start, "end": end, "preexisting": 0, "last_value": "NOTEXIST" if kind == "nodata" else "1"}
    sts = ["on bypass", "battery low", "UPS failure"]
    events = [ev(u, s) for u in ("CB UPS1", "CB UPS2") for s in sts]
    events += [ev("N1500 UPS1", s, "anomaly", t + 60 * i, t + 60 * i + 30) for i in range(3) for s in sts]
    text = sw.build_report(events, t + 86400, days=7)
    assert "CB UPS1, CB UPS2: 3 statuses each" in text and text.count("CB UPS1") == 1
    assert "N1500 UPS1: on bypass, battery low, UPS failure" in text and "3 times" in text
    rules = [{"channel": "VAC_G21", "label": "G21: pressure from 1e-08 (DMS)", "limit": "5e-08", "dms_limit": "1e-07"}]
    shown = sw.in_force([{"channel": "VAC_G21", "label": "G21: pressure from 1e-08 (DMS)"}], rules)
    assert shown[0]["label"] == "G21: pressure from 5e-08 (DMS 1e-07)"


def test_alerts_of_a_loss_together_go_to_their_tasks_and_servlet_alerts_of_blind_spells_fold(tmp_path):
    from suai import alertlog
    t = 1797897600.0 + 36000
    for dt, s, st in ((960, "[SuAI] Channel servlet frozen: no new data for 5 min", "failed: x"), (3240, "[SuAI] Channel servlet back", "sent"),
                      (18000, "[SuAI] Lost at once at 15:07 UTC: RGA_N1500_UPS, RGA1500N_TCMUX", "sent")):
        alertlog.record(str(tmp_path), t + dt, s, st)
    tasks = ["VACUUM", "POWER SUPPLIES (UPS)"]
    by_task, rest = alertlog.task_sections(str(tmp_path), t, t + 86400, tasks, [(t + 651, t + 3272)])
    assert "Lost at once" in by_task["VACUUM"] and "Lost at once" in by_task["POWER SUPPLIES (UPS)"]
    assert rest.count("\n") == 2 and "2 channel servlet alerts (frozen / back) during SuAI's spells without readings" in rest


def test_monthly_report_covers_the_calendar_month():
    from suai.statuswatch import month_period
    jan1 = 1798761600.0                                        # 1 Jan 2027 00:00 UTC
    assert month_period(jan1 + 6 * 3600) == (jan1, 31.0)       # the timer on the 1st: all of December
    end, days = month_period(jan1 - 6 * 86400)                 # 26 Dec: December so far
    assert end == jan1 - 6 * 86400 and days == 25.0


def test_command_bursts_are_one_line():
    from suai import proclog
    t = 1797768000.0
    cmds = [(t + i, "ModbusVac", "JolS135", "VAC_SAFE_", x, 0, "") for i, x in enumerate(["CENTRAL", "TOWERNE", "TOWERWE", "TUBE_WEST"])]
    cmds += [(t + 3600, "ModbusVac", "JolS135", "VAC_CRYONE_", "P2ONOFF", 2, "")]
    text = proclog.section({"servers": {"ModbusVac"}, "lines": 10, "commands": cmds, "starts": [], "new": [], "bursts": []})
    assert "4 commands = 0: VAC_SAFE_CENTRAL, VAC_SAFE_TOWERNE, VAC_SAFE_TOWERWE, VAC_SAFE_TUBE_WEST" in text
    assert text.count("\n  ") == 2


def test_hvac_mails_come_before_the_dms():
    from suai import statuswatch as sw
    assert [sw.hvac_after(k) for k in ("Boiler", "Chilled water", "Room")] == [300] * 3          # the DMS: 600 s
    assert sw.hvac_after("Air compressor", "INF_FCB_COMP_PRES") == 120                           # 300 s
    assert sw.hvac_after("Air compressor", "INF_WEB_AIR_COMP1_PRES") == 30                       # 60 s
    assert [sw.delay_text(x) for x in (30, 60, 90, 300)] == ["30 s", "1 min", "90 s", "5 min"]


def test_no_communication_mail_for_equipment_that_is_not_virgo_except_its_rack():
    from suai import statuswatch
    assert statuswatch.comm_task("VAC_LAB1500N_2_MAXIGAUGE2COMST", "Instrument com", "anomaly") is None
    assert statuswatch.comm_task("VAC_CRYO1500W_CP900_COMST", "Instrument com", "anomaly") is None
    assert statuswatch.comm_task("VAC_LAB1500N_2_RackStatus", "Rack", "anomaly") == "VACUUM"
    assert statuswatch.comm_task("VAC_TOWERBS_MG_COMST", "Instrument com", "anomaly") == "VACUUM"


def test_a_shelved_rule_is_not_judged_and_its_open_event_is_closed(tmp_path):
    from suai import status, statuswatch as sw
    (tmp_path / "status_rules.csv").write_text("category,label,channel,rule,limit\nInstrument com,A,VAC_A_MG_COMST,in:1,\nInstrument com,B,VAC_B_MG_COMST,in:1,\n")
    rules = status.load_rules(str(tmp_path / "status_rules.csv"))
    tr, t0 = sw.Tracker(tmp_path / "s.sqlite"), 1.8e9
    tr.update(t0, rules, {"VAC_A_MG_COMST": "1", "VAC_B_MG_COMST": "1"})
    assert len(tr.open) == 2
    (tmp_path / "shelved.csv").write_text("channel;reason;since\nVAC_A_MG_COMST;no status wired;27 Dec 2026\n")
    assert status.shelved(tmp_path / "shelved.csv") == {"VAC_A_MG_COMST": ("no status wired", "27 Dec 2026", "")}
    rules = status.load_rules(str(tmp_path / "status_rules.csv"))
    assert [r["channel"] for r in rules] == ["VAC_B_MG_COMST"]
    tr.update(t0 + 10, rules, {"VAC_A_MG_COMST": "1", "VAC_B_MG_COMST": "1"})
    assert [k[0] for k in tr.open] == ["VAC_B_MG_COMST"]
    assert tr.db.execute("SELECT end FROM events WHERE channel='VAC_A_MG_COMST'").fetchone() == (t0 + 10,)


def test_what_stops_in_the_same_minute_and_the_wrong_readings_of_the_place_go_in_one_mail(tmp_path):
    """29 Dec 2026, 15:03 UTC, UPS maintenance at the squeezing input: the 65N UPS stopped, the rack SQZ0N 10 s later, and
    the FCIB chiller read 21 degrees. Three mails went out (the chiller at 5 min, the UPS at 10 min, the rack 10 s later)."""
    from suai import statuswatch as sw
    rules = [dict(category="Rack", label="SQZ0N", channel="VAC_SQZ0N_RackStatus", rule="in:-1|-2", limit=""),
             dict(category="Rack", label="65N UPS", channel="INF_N65_UPS_COM_ST", rule="in:-1|-2", limit=""),
             dict(category="Chilled water", label="FCIB chiller 2: water out high", channel="HVAC_FCIB_CHILLER2_OUT_TE", rule="above", limit="15"),
             dict(category="Chilled water", label="MCB chiller: water out high", channel="HVAC_MCB_CHILLER_OUT_TE", rule="above", limit="15")]
    ok = {"VAC_SQZ0N_RackStatus": "0", "INF_N65_UPS_COM_ST": "0", "HVAC_FCIB_CHILLER2_OUT_TE": "11.3", "HVAC_MCB_CHILLER_OUT_TE": "11"}

    def run(tr, t0, upto, back=None):
        for t in range(0, upto, 10):
            v = dict(ok)
            if t >= 10 and not (back and t >= back):
                v["INF_N65_UPS_COM_ST"] = "-1"
            if t >= 20 and not (back and t >= back):
                v["VAC_SQZ0N_RackStatus"] = "-1"
            if t >= 20:
                v["HVAC_FCIB_CHILLER2_OUT_TE"] = "20.9"
            tr.update(t0 + t, rules, v)
        return v

    tr, t0 = sw.Tracker(tmp_path / "s.sqlite"), 1.8e9
    values = run(tr, t0, 340)
    assert tr.hvac_due(t0 + 330) == []                               # 5 min: the chiller waits for the mail of the loss
    values = run(tr, t0, 620)
    now = t0 + 610
    quiet, comm = tr.ups_silent(now), tr.comm_silent(now)
    assert [u for _, u, _ in quiet] == ["N65_UPS"] and comm == {}    # the rack is 10 s short of its 10 min
    quiet, comm = tr.ups_silent(now, t0 + 10), tr.comm_silent(now, t0 + 10)
    assert [e[1] for e in comm["VACUUM"][0]] == ["VAC_SQZ0N_RackStatus"]
    wrong = tr.wrong_with(quiet, comm)
    assert [k for _, k, _ in wrong] == [("HVAC_FCIB_CHILLER2_OUT_TE", "FCIB chiller 2: water out high")]
    s0, more = tr.lost_together(quiet, comm, rules, wrong)
    parts = [sw.ups_silent_mail(quiet, 20, {}, values), sw.comm_mail("VACUUM", *comm["VACUUM"], rules, values)]
    subject, body = sw.together_mail(s0, parts, more, None, sw.hvac_lines(wrong, rules, values)[0])
    assert subject.startswith("[SuAI] Lost at once at ") and subject.endswith(" UTC: N65_UPS, rack SQZ0N")
    assert "Air conditioning readings out of their limits at the same place since the loss" in body and "FCIB chiller 2: water out high" in body
    tr.mark_mailed([i for i, _, _ in quiet] + [e[0] for d, _ in comm.values() for e in d] + [i for i, _, _ in wrong], now)
    run(tr, t0, 1300)
    assert tr.hvac_due(t0 + 1290) == [] and tr.comm_silent(t0 + 1290) == {} and tr.ups_silent(t0 + 1290) == []

    tr, t0 = sw.Tracker(tmp_path / "b.sqlite"), 1.8e9                # the units come back after 3 min, the chiller stays wrong
    run(tr, t0, 400, back=200)
    assert [k[0] for _, k, _ in tr.hvac_due(t0 + 390)] == ["HVAC_FCIB_CHILLER2_OUT_TE"]       # its own mail, as before

    tr, t0 = sw.Tracker(tmp_path / "c.sqlite"), 1.8e9                # a chiller of another place does not wait
    for t in range(0, 340, 10):
        tr.update(t0 + t, rules, dict(ok, INF_N65_UPS_COM_ST="-1" if t >= 10 else "0", HVAC_MCB_CHILLER_OUT_TE="20" if t >= 20 else "11"))
    assert [k[0] for _, k, _ in tr.hvac_due(t0 + 330)] == ["HVAC_MCB_CHILLER_OUT_TE"]
