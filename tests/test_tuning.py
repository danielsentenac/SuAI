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
    a = tuning.propose(db, "status_rules.csv", "INF_TB_HEATER_PRI_OUT_TE", "limit", 45, "basis", cat=cat)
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
    i = tuning.propose(db, "status_rules.csv", "INF_TB_HEATER_PRI_OUT_TE", "limit", 45, "the boiler runs at 47 in summer")
    build_site.knowledge_page(tmp_path, tmp_path, 1.8e9)
    page = (tmp_path / "knowledge.html").read_text()
    assert 'id="change%d"' % i in page and "/tune-accept" in page and "alert less sensitive" in page and "50 &rarr; 45" in page
