import numpy as np

from suai import pressurewatch as pw

G = [dict(channel="BS_UHV", status="BS_UHVST", volume="BS", label="G51", state="0"),
     dict(channel="BS_WIDE", status="BS_WIDEST", volume="BS", label="Gd1", state="1"),
     dict(channel="SR_UHV", status="SR_UHVST", volume="SR", label="G51", state="0"),
     dict(channel="SR_WIDE", status="SR_WIDEST", volume="SR", label="Gd1", state="1")]
V = [dict(valve="VSS", a="BS", b="SR", name="BS-SR valve")]
NAMES = ["BS_UHV", "BS_UHVST", "BS_WIDE", "BS_WIDEST", "SR_UHV", "SR_UHVST", "SR_WIDE", "SR_WIDEST", "VSS"]


def data(hours=96):
    n = hours * 60
    t = 1.7e9 + 60.0 * np.arange(n)
    a = np.zeros((n, len(NAMES)))
    a[:, 0], a[:, 2], a[:, 4], a[:, 6], a[:, 8] = 4e-8, 5e-4, 2e-7, 5e-4, 1
    return t, a


def minutes(t, a):
    return pw.Minutes(t, NAMES, a, a.copy(), a.copy())


def h(t, hour):
    return int(hour * 60)


def test_quiet_data_gives_no_episode():
    t, a = data()
    assert pw.analyse(minutes(t, a), G, V) == []


def test_unexplained_rise_and_rise_after_valve_movement():
    t, a = data()
    a[h(t, 50):h(t, 53), 0] = 9e-8                       # BS gauge x2.25 for 3 h, nothing else happens
    eps = pw.analyse(minutes(t, a), G, V)
    assert len(eps) == 1 and eps[0]["key"] == "BS_UHV" and eps[0]["verdict"].startswith("UNEXPLAINED")
    assert abs(eps[0]["peak"] - 2.25) < 0.01 and abs(eps[0]["end"] - eps[0]["start"] - 3 * 3600) < 120
    a[h(t, 49.5):h(t, 60), 8] = 2                        # the BS-SR valve was closed half an hour before
    eps = pw.analyse(minutes(t, a), G, V)
    assert eps[0]["verdict"] == "follows a separation-valve movement" and "BS-SR valve closed" in eps[0]["moved"][0]
    log = [dict(id=1, t=t[h(t, 48)], section="Vacuum", title="pump maintenance at BS")]
    a[:, 8] = 1
    eps = pw.analyse(minutes(t, a), G, V, log)
    assert eps[0]["verdict"].startswith("logbook activity") and eps[0]["logs"][0].startswith("#1 ")


def test_invalid_gauge_status_is_not_a_rise():
    t, a = data()
    a[h(t, 50):h(t, 53), 0], a[h(t, 50):h(t, 53), 1] = 1500, 3      # sensor error: reading not trusted
    assert pw.analyse(minutes(t, a), G, V) == []


def test_venting_behind_a_closed_valve_with_and_without_leak():
    t, a = data()
    a[h(t, 40):h(t, 80), 8] = 2                          # valve closed
    a[h(t, 42):h(t, 78), 6] = 900                        # SR vented
    a[h(t, 42):h(t, 78), 5] = 4                          # SR UHV gauge switched off
    eps = pw.analyse(minutes(t, a), G, V)
    sep = [e for e in eps if e["kind"] == "separation"]
    assert len(sep) == 1 and sep[0]["hot"] == "SR" and sep[0]["cold"] == "BS" and sep[0]["verdict"] == "no rise on the vacuum side"
    assert sep[0]["hot_pressure"] == 900 and [e for e in eps if e["kind"] == "gauge"] == []
    a[h(t, 50):h(t, 78), 0] = 4e-8 * np.linspace(1.0, 1.6, h(t, 78) - h(t, 50))    # slow rise on the BS side
    eps = pw.analyse(minutes(t, a), G, V)
    sep = [e for e in eps if e["kind"] == "separation"][0]
    assert sep["verdict"].startswith("PRESSURE ROSE ON THE VACUUM SIDE") and sep["rises"][0]["rose"]
    # too slow for the day-to-day gauge test (its level follows): only the comparison with the level before
    # the closure sees it. A fast step during the venting is caught by both.
    assert [e for e in eps if e["kind"] == "gauge"] == []
    a[h(t, 60):h(t, 62), 0] = 2e-7
    gau = [e for e in pw.analyse(minutes(t, a), G, V) if e["kind"] == "gauge"]
    assert gau and gau[0]["verdict"] == "POSSIBLE LEAK THROUGH A CLOSED VALVE"
    assert gau[0]["holding"] == ["BS-SR valve closed with SR in air"]
    text = pw.section(eps, 4)
    assert "BS-SR valve closed, SR in air (up to 900 mbar), BS under vacuum" in text and "ROSE from" in text


def test_episodes_are_stored_once(tmp_path):
    import sqlite3
    t, a = data()
    a[h(t, 50):h(t, 53), 0] = 9e-8
    eps = pw.analyse(minutes(t, a), G, V)
    con = sqlite3.connect(str(tmp_path / "p.sqlite"))
    con.executescript(pw.SCHEMA)
    assert len(pw.save(con, eps)) == 1 and pw.save(con, eps) == []
    assert pw.stored(con, 0)[0]["verdict"].startswith("UNEXPLAINED")


def test_watch_setting_selects_the_gauge_that_controls_the_level():
    t, a = data()
    a[h(t, 50):h(t, 53), 0] = 9e-8                       # the same rise on a gauge that is not watched
    never = [dict(G[0], watch="no")] + G[1:]
    assert pw.analyse(minutes(t, a), never, V) == []
    backup = [dict(G[0], watch="SR_UHV")] + G[1:]        # watched only while the SR gauge is off
    assert pw.analyse(minutes(t, a), backup, V) == []
    a[:, 5] = 4                                          # SR gauge off for the whole period
    eps = pw.analyse(minutes(t, a), backup, V)
    assert len(eps) == 1 and eps[0]["key"] == "BS_UHV"


def test_stand_in_gauge_gives_the_state_when_the_first_one_is_in_error():
    t, a = data()
    names = NAMES + ["SR_UP", "SR_UPST"]
    a = np.hstack([a, np.zeros((len(t), 2))])
    a[:, 9] = 6e-4                                       # upper gauge of SR: under vacuum
    a[:, 6], a[:, 7] = 1500, 3                           # the state gauge of SR is in sensor error
    g = G + [dict(channel="SR_UP", status="SR_UPST", volume="SR", label="Gc1", state="SR_WIDE")]
    m = pw.Minutes(t, names, a, a.copy(), a.copy())
    high, vac, p = pw.volume_states(m, g)["SR"]
    assert not high.any() and pw.operation(p[-1]) == "under vacuum"
    a[h(t, 40):, 9] = 900                                # the upper gauge now reads air
    high, vac, p = pw.volume_states(pw.Minutes(t, names, a, a.copy(), a.copy()), g)["SR"]
    assert high[-1] and pw.operation(p[-1]) == "in air"
    a[:, 6], a[:, 7] = 5e-4, 0                           # first gauge back: it decides again
    high, vac, p = pw.volume_states(pw.Minutes(t, names, a, a.copy(), a.copy()), g)["SR"]
    assert not high.any()
