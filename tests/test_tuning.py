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
