import numpy as np

from suai import cleanwatch as cw
from suai.store import Store

ROOMS = [dict(room="Laser Lab (INJ)", deltap="VAC_DELTAP5_PRESSURE", counters="1", logbook="inj(ection)?[ .-]?lab|UTA INJ")]


def fill(tmp_path, door_minutes=(), dirty=(), flow=2800):
    names = cw.channels(ROOMS)
    st = Store(tmp_path)
    t0 = 1.8e9
    for k in range(6 * 60):
        p = 0.114
        lo = 0.020 if k in door_minutes else p - 0.003
        um05 = 400 if any(d <= k < d + 6 for d in dirty) else 2
        v = np.array([p, 30, um05, 0, 0, flow], float)
        vmin = v.copy(); vmin[0] = lo
        st.add_minute(t0 + 60 * k, names, vmin, v, v, np.ones(len(v)))
    st.close()
    return Store(tmp_path), t0


def test_clean_door_opening_and_dirty_one(tmp_path):
    store, t0 = fill(tmp_path, door_minutes=(120, 240, 241), dirty=(243,))
    ev = cw.analyse(store, ROOMS, t0, t0 + 6 * 3600)
    assert [e["kind"] for e in ev] == ["door", "door"]
    assert ev[0]["particles"] == {} and round(ev[0]["level"]) == 114 and round(ev[0]["lowest"]) == 20
    assert ev[1]["particles"] == {"PC1": {"0.5": (2.0, 400.0)}}
    text = cw.section(ev, ROOMS, 1)
    assert "2 door openings" in text and "1 followed by a particle rise" in text and "PARTICLES ROSE" in text


def test_particles_without_a_dip_and_long_loss(tmp_path):
    store, t0 = fill(tmp_path, door_minutes=tuple(range(200, 230)), dirty=(100,))
    ev = cw.analyse(store, ROOMS, t0, t0 + 6 * 3600)
    assert [e["kind"] for e in ev] == ["particles alone", "loss of overpressure"]


def test_counter_without_flow_is_ignored(tmp_path):
    store, t0 = fill(tmp_path, dirty=(100,), flow=31)
    assert cw.analyse(store, ROOMS, t0, t0 + 6 * 3600) == []


def test_operator_report_slots_and_cross_check():
    day = 1.8e9 // 86400 * 86400
    entry = {"id": 70246, "t": day + 15 * 3600, "body": "ITF found in DOWN. All times are UTC. 08:26 HVAC: UTA INJ set to full speed "
             "(Operator). 08:40 - 11:16 SAT: Suspension checks (Ruggi). 11:03 INJ: work in the injection lab on the bench."}
    items = cw.report_items(entry)
    assert [(i["start"] - day, i["end"] and i["end"] - day) for i in items] == [(30360, None), (31200, 40560), (39780, None)]
    ev = [dict(room="Laser Lab (INJ)", kind="door", start=day + 11 * 3600 + 600, end=0, seconds=20, level=114, lowest=20, particles={}),
          dict(room="Laser Lab (INJ)", kind="door", start=day + 20 * 3600, end=0, seconds=20, level=114, lowest=20, particles={})]
    slots = cw.cross_check(ev, ROOMS, items)
    assert ev[0]["logbook"] and "injection lab" in ev[0]["logbook"][0] and ev[1]["logbook"] == []
    assert [len(seen) for _, _, seen in slots] == [0, 1]
    assert "logbook, not at that time" in cw.describe(ev[1])      # the area is named that day, at other hours


def test_hall_below_outside():
    t = 86400 * 20000 + 60.0 * np.arange(2 * 1440)
    p = np.where(t < 86400 * 20001, 12.0, -30.0)
    days = cw.hall_days(t, p, np.full(len(t), 1500.0))
    assert [round(d["negative"]) for d in days] == [0, 1] and cw.hall_state(days) == "negative"
    assert "HALL BELOW OUTSIDE PRESSURE on 1 of 2 days" in cw.section([], ROOMS, 2, hall=days)


def test_level_change_and_lost_overpressure():
    lv = [(1, "SAS", 25.0), (2, "SAS", 24.0), (3, "SAS", 0.5), (1, "Lab", 114.0), (2, "Lab", 118.0), (3, "Lab", 112.0)]
    assert cw.level_changes(lv) == [(3, "SAS", 24.0, 0.5)]
    rooms = [dict(room="SAS", deltap="VAC_DELTAP3_PRESSURE", counters="6", logbook="clean ?room")]
    text = cw.section([], rooms, 3, levels=lv[:3])
    assert "OVERPRESSURE CHANGED" in text and "NO OVERPRESSURE" in text


def test_peaks_count_both_signs_and_ignore_noise():
    rng = np.random.default_rng(1)
    t = 60.0 * np.arange(600)
    mean = 2 * rng.standard_normal(600)                    # a room at hall pressure, 2 Pa of noise
    lo, hi = mean - 3, mean + 3
    lo[200:202] = -80                                      # one dip of two minutes
    hi[400] = 60                                           # one positive spike
    found = cw.peaks(t, mean, lo, hi)
    assert [(p["start"], round(p["extreme"]), p["kind"]) for p in found] == [(12000.0, -80, "dip"), (24000.0, 60, "peak")]
    # with trained sizes: a dip must exceed 100 Pa, a peak 40 Pa
    assert [p["kind"] for p in cw.peaks(t, mean, lo, hi, dip=100, peak=40)] == ["peak"]


def test_thresholds_file(tmp_path):
    f = tmp_path / "th.csv"
    f.write_text("# trained\nsensor;dip_pa;peak_pa\nA;23;49\nB;;13\n")
    assert cw.load_thresholds(f) == {"A": (23.0, 49.0), "B": (None, 13.0)}
    assert cw.load_thresholds(tmp_path / "missing.csv") == {}


def test_trained_size_replaces_the_fixed_rule(tmp_path):
    # a 30 Pa dip on a 114 Pa room: below the fixed rule (30 % of the level), above a trained size of 23 Pa
    names = cw.channels(ROOMS)
    st = Store(tmp_path)
    for k in range(240):
        v = np.array([0.114, 0, 0, 0, 0, 2800], float)
        vmin = v.copy(); vmin[0] = 0.084 if k == 120 else 0.111
        st.add_minute(1.8e9 + 60 * k, names, vmin, v, v, np.ones(len(v)))
    st.close()
    store = Store(tmp_path)
    assert cw.analyse(store, ROOMS, 1.8e9, 1.8e9 + 4 * 3600) == []
    ev = cw.analyse(store, ROOMS, 1.8e9, 1.8e9 + 4 * 3600, {"VAC_DELTAP5_PRESSURE": (23.0, 49.0)})
    assert [e["kind"] for e in ev] == ["door"] and round(ev[0]["lowest"]) == 84


def test_anomalies_are_sorted_by_severity_then_time():
    rooms = [dict(room="SAS", deltap="VAC_DELTAP3_PRESSURE", counters="6", logbook="x"),
             dict(room="Main Hall against outside", deltap=cw.HALL, counters="4", logbook="x")]
    ev = [dict(room="SAS", kind="particles alone", start=500.0, end=0, seconds=0, level=0, lowest=0, particles={"PC6": {"0.5": (0.0, 40.0)}}),
          dict(room="SAS", kind="door", start=300.0, end=0, seconds=60, level=25, lowest=-70, particles={"PC6": {"0.5": (0.0, 184.0)}}, logbook=["#1 10:51 clean room"]),
          dict(room="SAS", kind="door", start=350.0, end=0, seconds=60, level=25, lowest=5, particles={}),
          dict(room="SAS", kind="loss of overpressure", start=400.0, end=0, seconds=1200, level=25, lowest=-651, particles={"PC6": {"0.3": (0.0, 2529.0)}})]
    hall = [dict(day=0, median=-33.0, negative=1.0, minutes=1440, pc4=1.0)]
    got = cw.anomalies(ev, hall, [(0, "SAS", 25.0), (1, "SAS", 0.5)], rooms)
    assert [g[0] for g in got] == [1, 1, 1, 1, 2, 3]
    text = " | ".join(g[2] for g in got)
    assert "Main Hall below outside pressure on 1 of 1 days" in text and "SAS has no overpressure" in text
    assert "overpressure lost for 20 min" in text and "PC6 0.3" in text and "Logbook at that time: #1 10:51 clean room" in text
    assert "1 particle rises with no pressure dip" in text and text.count("door opening") == 1


def test_logbook_is_read_until_two_days_after_the_event():
    rooms = [dict(room="Detection Lab", deltap="VAC_DELTAP2_PRESSURE", counters="3+5", logbook="detection lab")]
    day = 1.8e9 // 86400 * 86400
    ev = [dict(room="Detection Lab", kind="particles alone", start=day + 68000, end=0, seconds=0, level=0, lowest=0, particles={"PC3": {"0.5": (0.0, 2123.0)}})]
    items = [dict(id=1, start=day + 30000, end=None, text="work in Detection Lab"),                                   # same day, hours before
             dict(id=2, start=day + 86400 + 30000, end=None, text="Bench alignment", body="we entered the Detection Lab yesterday evening", entry=True),
             dict(id=3, start=day + 4 * 86400, end=None, text="Detection Lab again", body="", entry=True)]              # too late
    cw.cross_check(ev, rooms, items)
    assert ev[0]["logbook"] == [] and [x.split()[0] for x in ev[0]["later"]] == ["#1", "#2"]
    assert "Nothing in the logbook at that time; the area is named in: #1" in cw.anomalies(ev, [], [], rooms)[0][2]
    assert "logbook, not at that time" in cw.describe(ev[0])


def test_mobile_counters_used_or_not(tmp_path):
    mobile = [dict(name="MOB1", rack="R1", um03="A", um05=""), dict(name="MOB2", rack="R2", um03="", um05="")]
    st = Store(tmp_path)
    for k in range(300):
        both = k < 20                                           # every station "connected" at once: acquisition restarting
        r1 = 0.0 if both or 100 <= k < 200 else -2.0
        v = np.array([r1, 0.0 if both else -2.0, 50.0])
        st.add_minute(1.8e9 + 60 * k, ["R1", "R2", "A"], v, v, v, np.ones(3))
    st.close()
    got = cw.mobile_status(Store(tmp_path), mobile, 1.8e9, 1.8e9 + 300 * 60)
    assert [(g["name"], g["used"], g["minutes"]) for g in got] == [("MOB1", True, 100), ("MOB2", False, 0)]
    assert got[0]["um03"] == 50.0 and got[0]["um05"] is None
    items = [dict(id=7, start=1.8e9 + 60, end=None, text="mobile particle counter placed in the NI tower"),
             dict(id=8, start=1.8e9 + 120, end=None, text="Lock acquisition", body="nothing", entry=True)]
    assert [x.split()[0] for x in cw.mobile_mentions(items, 1.8e9, 1.8e9 + 3600)] == ["#7"]


def test_counter_instrument_status(tmp_path):
    t0 = cw.STATUS_FROM + 3600
    names = ["VAC_PCOUNTER1500W_PC2_INSTRST", "VAC_PCOUNTER1500W_PC2_COMST", "VAC_PCOUNTERCB_PC1_INSTRST", "VAC_PCOUNTERCB_PC1_COMST"]
    st = Store(tmp_path)
    for k in range(120):
        lo = np.array([4.0 if k >= 30 else 0.0, 0, 2744.0 if k == 50 else 0.0, 0])     # 2744: the station restarting, not a status
        hi = lo.copy()
        if k == 10:
            hi[2] = 4.0                                                                   # moved within the minute: left out
        st.add_minute(t0 + 60 * k, names, lo, lo, hi, np.ones(4))
    st.close()
    counters = [dict(station="1500W", counter="2", location="Fiber Lab"), dict(station="CB", counter="1", location="Laser Lab"),
                dict(station="NE", counter="3", location="Tower clean room")]
    got = cw.counter_states(Store(tmp_path), counters, t0, t0 + 7200)
    assert [d["state"] for d in got] == ["Flow error", "OK", "no data"]
    assert got[0]["since"] == t0 + 1800 and got[0]["errors"] == [(t0 + 1800, t0 + 7200, "Flow error")] and got[1]["errors"] == []
    text = cw.counters_section(Store(tmp_path), counters, t0, t0 + 7200)
    assert "1500W PC2" in text and "FLOW ERROR since" in text and "already at" not in text and "1 of 3 counters OK now" in text
    assert cw.instr_text(6) == "PhotoAmp error, Flow error" and cw.counter_states(Store(tmp_path), counters, 0, cw.STATUS_FROM)[0]["state"] == "no data"


def test_wind_is_attached_to_events_and_the_hall_follows_it():
    t = 1.8e9 + 60 * np.arange(600.0)
    wind = np.where(np.arange(600) < 300, 5.0, 30.0)
    w = {"t": t, "wind": wind, "gust": wind, "dir": np.where(np.arange(600) < 300, 80.0, 250.0), "temp": np.full(600, 10.0)}
    ev = [dict(room="Laser Lab (INJ)", kind="loss of overpressure", start=t[60], end=0, seconds=900, level=113, lowest=60, particles={}),
          dict(room="Laser Lab (INJ)", kind="loss of overpressure", start=t[400], end=0, seconds=900, level=113, lowest=60, particles={})]
    cw.attach_wind(ev, w)
    assert round(ev[0]["wind"]) == 5 and ev[1]["wind_dir"] == "W" and cw.wind_note(ev[0]) == "" and "Strong wind" in cw.wind_note(ev[1])
    got = cw.anomalies(ev, [], [], [dict(room="Laser Lab (INJ)", deltap="VAC_DELTAP5_PRESSURE", counters="1", logbook="x")])
    assert sorted(g[0] for g in got) == [2, 3]                     # the one in strong wind is rated lower
    mean = np.where(np.arange(600) < 300, -30.0, 80.0)
    swing = np.where(np.arange(600) < 300, 10.0, 200.0)
    by_speed, by_dir = cw.hall_by_wind(t, mean, mean - swing / 2, mean + swing / 2, w)
    assert [(r[0].split(",")[0], r[1], round(r[2]), round(r[3])) for r in by_speed] == [("calm", 5, -30, 10), ("strong", 5, 80, 200)]
    assert [(r[0], round(r[2])) for r in by_dir] == [("W", 80)] and cw.sector(350) == "N" and cw.hall_by_wind(t, mean, mean, mean, None) == ([], [])


def test_humidity_falls_back_to_the_west_end_station(tmp_path):
    names = [cw.WIND, cw.WIND_DIR, cw.TEMP, "ENV_METEO_HU", "ENV_METEO_WE_HU"]
    st = Store(tmp_path)
    for k in range(60):
        v = np.array([5.0, 90.0, 10.0, 0.0 if k < 40 else 55.0, 73.0])       # central sensor out for 40 minutes
        st.add_minute(1.8e9 + 60 * k, names, v, v, v, np.ones(5))
    st.close()
    w = cw.weather(Store(tmp_path), 1.8e9, 1.8e9 + 3600)
    assert w["hum"][:40].tolist() == [73.0] * 40 and w["hum"][40:].tolist() == [55.0] * 20 and w["hum_source"] == "West End station"


def test_counter_errors_mailed_after_30_min_and_return_not_mailed(tmp_path):
    """1500W PC4, 21-22 Dec 2026: flow error with the flow reading unchanged; mailed once, its return to OK not mailed."""
    t0 = cw.STATUS_FROM + 2 * 86400
    names = ["VAC_PCOUNTER1500W_PC4_INSTRST", "VAC_PCOUNTER1500W_PC4_COMST", "VAC_PCOUNTER1500W_PC4_FLOW"]
    st = Store(tmp_path)
    for k in range(600):                                            # OK for 5 h, flow error from minute 300, OK at 500
        v = np.array([4.0 if 300 <= k < 500 else 0.0, 0.0, 2690.0])
        st.add_minute(t0 + 60 * k, names, v, v, v, np.ones(3))
    st.close()
    counters = [dict(station="1500W", counter="4", location="SQZ Lab")]
    con = cw.open_db(tmp_path / "c.sqlite")
    at = lambda k: cw.counter_alerts(Store(tmp_path), con, counters, t0 + 60 * k)
    assert at(290) == [] and at(320) == []                         # error for 20 min: not yet
    got = at(331)
    assert len(got) == 1 and got[0][0] == "[SuAI] Particle counter 1500W PC4 (SQZ Lab): FLOW ERROR"
    assert "flow reading did not change (2690" in got[0][1] and "return to OK is not mailed" in got[0][1]
    assert at(400) == [] and at(510) == [] and at(599) == []       # once; back to OK: no mail


def test_a_fixed_counter_named_in_the_logbook_is_not_a_mobile_one():
    from suai import cleanwatch as cw
    items = [{"id": 1, "start": 10.0, "text": "North arm power cut", "body": "lost the NAB meters, the 1500N particle counter and the RGA"},
             {"id": 2, "start": 20.0, "text": "NI tower", "body": "mobile particle counter put under the hood"}]
    assert len(cw.mobile_mentions(items, 0, 100)) == 2
    assert [x.split()[0] for x in cw.mobile_mentions(items, 0, 100, cw.MOBILE_ONLY)] == ["#2"]
