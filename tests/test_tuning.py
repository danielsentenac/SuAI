import pathlib

from suai import cleanwatch, hvac, status, tuning

CONFIG = pathlib.Path(__file__).resolve().parent.parent / "config"


def test_bounds_and_sensitivity():
    cat = tuning.catalogue(CONFIG)
    key = ("status_rules.csv", "INF_TB_HEATER_PRI_OUT_TE", "limit")             # boiler water out: alert below 50
    assert cat[key]["value"] == 50 and cat[key]["less"] == "lower"
    assert tuning.check(cat, *key, 45) == "" and "30 %" in tuning.check(cat, *key, 30)
    assert tuning.less_sensitive(cat, *key, 45) and not tuning.less_sensitive(cat, *key, 55)
    assert tuning.check(cat, "status_rules.csv", "VAC_TOWERBS_AIRP", "limit", 1) == "not a limit that can change"   # an in: rule
    tol = next(k for k in cat if k[0] == "hvac.csv")
    assert tuning.check(cat, *tol, cat[tol]["value"] * 3).startswith("more than a factor")
    assert any(k[0] == "cleanroom_thresholds.csv" and k[2] == "dip_pa" for k in cat)


def test_accept_revert_and_loaders(tmp_path, monkeypatch):
    monkeypatch.setenv("SUAI_DATA", str(tmp_path))
    cat = tuning.catalogue(CONFIG)
    db = tuning.open_db(tmp_path)
    assert tuning.propose(db, "status_rules.csv", "INF_TB_HEATER_PRI_OUT_TE", "limit", 45, "basis", cat=cat) is None   # less strict than the DMS: not by SuAI
    a = tuning.propose(db, "status_rules.csv", "INF_TB_HEATER_PRI_OUT_TE", "limit", 45, "basis", source="person", cat=cat)
    assert tuning.propose(db, "status_rules.csv", "INF_TB_HEATER_PRI_OUT_TE", "limit", 45, cat=cat) is None   # not twice
    assert tuning.propose(db, "status_rules.csv", "INF_TB_HEATER_PRI_OUT_TE", "limit", 20, cat=cat) is None   # out of bounds
    sensor = next(k[1] for k in cat if k[0] == "cleanroom_thresholds.csv")
    b = tuning.propose(db, "cleanroom_thresholds.csv", sensor, "dip_pa", cat[("cleanroom_thresholds.csv", sensor, "dip_pa")]["value"] + 5, cat=cat)
    loop = next(k for k in cat if k[0] == "hvac.csv")
    c = tuning.propose(db, *loop, cat[loop]["value"] * 2, cat=cat)
    rule = lambda: next(r for r in status.load_rules(CONFIG / "status_rules.csv") if r["channel"] == "INF_TB_HEATER_PRI_OUT_TE")
    assert rule()["limit"] == "50"                                                 # proposed only: nothing changes
    v0 = tuning.version(tmp_path)
    assert tuning.decide(db, a, "active", "Ada") and tuning.decide(db, b, "active", "Ada") and tuning.decide(db, c, "active", "Ada")
    assert tuning.version(tmp_path) != v0                                          # the watch reloads its rules
    assert rule()["limit"] == "45" and rule()["file_limit"] == "50"
    assert status.breaks(rule()["rule"], 47, rule()["limit"]) is False
    assert cleanwatch.load_thresholds(CONFIG / "cleanroom_thresholds.csv")[sensor][0] == cat[("cleanroom_thresholds.csv", sensor, "dip_pa")]["value"] + 5
    assert next(u for u in hvac.load(CONFIG / "hvac.csv") if u["value"] == loop[1])["tol"] == "%g" % (cat[loop]["value"] * 2)
    assert "LESS sensitive" in tuning.chapter(db, cat) and "accepted by Ada" in tuning.chapter(db, cat)
    assert tuning.decide(db, a, "reverted", "Bob") and rule()["limit"] == "50"
    assert not tuning.decide(db, a, "refused", "Bob")                             # only a proposal can be refused


def test_limit_buttons_on_the_page(tmp_path, monkeypatch):
    import sys
    sys.path.insert(0, str(CONFIG.parent / "tools"))
    import build_site
    monkeypatch.setenv("SUAI_KNOW_URL", "http://thor.example:8090")
    db = tuning.open_db(tmp_path)
    i = tuning.propose(db, "status_rules.csv", "INF_TB_HEATER_PRI_OUT_TE", "limit", 45, "the boiler runs at 47 in summer", source="person")
    build_site.knowledge_page(tmp_path, tmp_path, 1.8e9)
    page = (tmp_path / "knowledge.html").read_text()
    assert 'id="change%d"' % i in page and "/tune-accept" in page and "alert less sensitive" in page and "50 &rarr; 45" in page


def test_one_waiting_proposal_per_limit_and_never_less_strict_than_the_dms(tmp_path, monkeypatch):
    monkeypatch.setenv("SUAI_DATA", str(tmp_path))
    cat = tuning.catalogue(CONFIG)
    db = tuning.open_db(tmp_path)
    assert tuning.follows_dms("INF_TB_HEATER_PRI_OUT_TE") and not tuning.follows_dms("VAC_NO_SUCH_CHANNEL")
    i = tuning.propose(db, "status_rules.csv", "INF_TB_HEATER_PRI_OUT_TE", "limit", 55, "day 1", source="learned", cat=cat)   # stricter: allowed
    assert i and tuning.propose(db, "status_rules.csv", "INF_TB_HEATER_PRI_OUT_TE", "limit", 56, "day 2", source="learned", cat=cat) is None
    rows = db.execute("SELECT id, new, basis, state FROM tunings").fetchall()
    assert rows == [(i, 56.0, "day 2", "proposed")]                               # the same proposal, brought up to date


def test_the_question_to_the_model_keeps_every_task_within_its_size():
    from suai import llm
    bar = "\n" + "=" * 78 + "\n"
    report = "HEAD\n" + "".join(bar + "TASK %d: T%d" % (k, k) + bar + ("line of task %d\n" % k) * n for k, n in ((1, 3000), (2, 20), (3, 3000)))
    cut = llm.shorten(report, 9000)
    assert len(cut) <= 9000 and cut.count("line of task 2") == 20 and "TASK 3: T3" in cut and cut.count("[chapter cut here") == 2
    assert llm.shorten("short", 100) == "short"
    text = llm.material(report, "habit\n" * 5000, [], [], [], [], size=9000)
    assert len(text) < 9000 + llm.MAX_HABITS + 6000 and "[cut]" in text


def test_the_level_of_an_alert_that_repeats_can_be_lowered_by_a_person(tmp_path, monkeypatch):
    import sqlite3, time
    from suai import people
    monkeypatch.setenv("SUAI_DATA", str(tmp_path))
    now = time.time()
    con = sqlite3.connect(str(tmp_path / "alerts.sqlite"))
    con.execute("CREATE TABLE alerts(t REAL, subject TEXT, status TEXT)")
    worse = "[SuAI] Nitrogen tank West End building: pressure 3.1 bar above its limit"
    con.executemany("INSERT INTO alerts VALUES (?,?,?)", [
        (now - 9 * 86400, worse, "sent (HIGH, 2 recipients)"), (now - 86400, worse.replace("3.1", "3.4"), "sent (HIGH, 2 recipients)"),
        (now - 9 * 86400, "[SuAI] O2 ALARM: CB", "sent"), (now - 86400, "[SuAI] O2 ALARM: CB", "sent"),      # never lowered
        (now - 86400, "[SuAI] UPS on battery: TB_UPS1", "sent")])                                              # once: no repeat
    con.commit()
    con.close()
    from suai import alertlog
    ups = lambda *names: people.Subject("[SuAI] HVAC loops: %s" % "; ".join(names), "HVAC loops", names)
    alertlog.record(tmp_path, now - 8 * 86400, ups("OPT cold loop", "FCEB humidity"), "sent")    # units named: one key each
    alertlog.record(tmp_path, now - 3600, ups("OPT cold loop"), "sent")
    bat = people.Subject("[SuAI] UPS on battery: N1500_UPS1", "UPS on battery", ["N1500_UPS1"])
    alertlog.record(tmp_path, now - 8 * 86400, bat, "sent")                                      # a new discharge each time:
    alertlog.record(tmp_path, now - 3600, bat, "sent")                                           # an event, not a repetition
    key, unit = people.key_of(worse), "hvac loops | opt cold loop"
    assert sorted(tuning.repeated()) == sorted([key, unit]) and tuning.repeated()[key] == (1, 1)
    cat = tuning.catalogue(CONFIG)
    k = (tuning.LEVEL_FILE, key, "level")
    assert cat[k]["value"] == 3 and key in tuning.level_material(cat) and "o2 alarm" not in tuning.level_material(cat)
    assert tuning.check(cat, *k, 2) == "" and tuning.check(cat, *k, 1) == "" and "level" in tuning.check(cat, *k, 2.5)
    db = tuning.open_db(tmp_path)
    assert people.level_of(worse)[0] == "HIGH"
    i = tuning.propose(db, *k, 2, "the same tank, the same state", cat=cat)
    assert i and people.level_of(worse)[0] == "HIGH"                              # proposed: nothing changes yet
    assert "HIGH -> MEDIUM" in tuning.describe(tuning.rows(db)[-1], cat) and "fewer people" in tuning.chapter(db, cat)
    assert tuning.decide(db, i, "active", "someone")
    assert people.level_of(worse.replace("3.1", "3.9"))[0] == "MEDIUM"      # the same alert, other figures
    assert people.level_of("[SuAI] Nitrogen tank North End building: pressure 3.1 bar above its limit")[0] == "HIGH"   # another tank keeps its level
    assert tuning.decide(db, i, "reverted", "someone") and people.level_of(worse)[0] == "HIGH"
    cat = tuning.catalogue(CONFIG)
    assert tuning.propose(db, *k, 3, "x", cat=cat) is None                        # SuAI never proposes the same or a higher level
    high = people.level_of(ups("OPT cold loop"))[0]
    j = tuning.propose(db, tuning.LEVEL_FILE, unit, "level", 1, "this loop is away from its setpoint every week", cat=cat)
    assert high != "LOW" and j and tuning.decide(db, j, "active", "someone")
    assert people.level_of(ups("OPT cold loop"))[0] == "LOW"                      # the unit alone: lowered
    assert people.level_of(ups("OPT cold loop", "FCEB humidity"))[0] == high      # with another unit: the highest level


def test_only_the_newest_waiting_proposal_of_a_limit_is_shown_and_the_older_go_with_it(tmp_path, monkeypatch):
    monkeypatch.setenv("SUAI_DATA", str(tmp_path))
    cat = tuning.catalogue(CONFIG)
    db = tuning.open_db(tmp_path)
    k = ("hvac.csv",) + next(x for x in cat if x[0] == "hvac.csv")[1:]
    v = cat[k]["value"]
    for i, new in enumerate((v * 1.2, v * 1.3, v * 1.4)):          # as before the one-proposal rule: three waiting for one limit
        db.execute("INSERT INTO tunings (file, key, field, old, new, basis, state, source, created) VALUES (?,?,?,?,?,?,?,?,?)",
                   k + (v / 2 if i == 0 else v, new, "b", "proposed", "learned", 100.0 + i))
    db.commit()
    rows = tuning.rows(db)
    assert [r["new"] for r in tuning.newest(rows)] == [v * 1.4] and "change 3" in tuning.chapter(db, cat) and "change 2" not in tuning.chapter(db, cat)
    assert tuning.less_sensitive(cat, *k, v * 1.2, v / 2) and not tuning.less_sensitive(cat, *k, v * 0.8, v)      # against the value proposed against
    assert tuning.decide(db, 3, "refused", "someone")
    assert [r["state"] for r in tuning.rows(db)] == ["refused"] * 3 and tuning.REPLACED in tuning.rows(db)[0]["who"]
