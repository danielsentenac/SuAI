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
    assert "EMPTY IN 2.0 DAYS" in tanks.warnings(m)[0] and "LEVEL LOW" in tanks.warnings(m)[1]


def test_o2_drift_and_offset(tmp_path):
    sensors = [dict(station="CB", sensor="A", channel="VAC_CB_O2_A"), dict(station="CB", sensor="B", channel="VAC_CB_O2_B"),
               dict(station="CB", sensor="C", channel="VAC_CB_O2_C")]
    con = o2watch.open_db(tmp_path)
    days = np.arange(0, 364, 7)
    o2watch.save(con, {"VAC_CB_O2_A": {int(d): 20.9 for d in days}, "VAC_CB_O2_B": {int(d): 20.9 - 0.8 * d / 365.25 for d in days},
                       "VAC_CB_O2_C": {int(d): 20.9 for d in days[-3:]}})
    got = {a["sensor"]: a for a in o2watch.ageing(con, sensors, 400)}
    assert abs(got["A"]["drift"]) < 0.01 and abs(got["B"]["drift"] + 0.8) < 0.01 and got["C"]["drift"] is None
    assert abs(got["B"]["offset"] + 0.78) < 0.03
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
