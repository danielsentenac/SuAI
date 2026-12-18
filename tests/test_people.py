import time

import pytest

from suai import mailer, people


def cfg(tmp_path):
    return {"host": "x", "from": "suai@example.org", "to": "base@example.org", "data": str(tmp_path)}


def test_levels_from_the_configuration():
    assert people.level_of("[SuAI] POWER: CEB on batteries, no generator") == ("HIGH", True)
    assert people.level_of("[SuAI] HVAC: 1500 W fiber lab cold 17.0") == ("MEDIUM", True)
    assert people.level_of("[SuAI] Vacuum: not communicating: LAB1500N_2 MAXIGAUGE2 (12 in all)") == ("LOW", True)
    assert people.level_of("[SuAI] Pressure watch: 2 new items") == ("MEDIUM", False)
    assert people.level_of("[SuAI] Tower venting: 1 venting change, 1 air fluctuation") == ("MEDIUM", False)
    assert people.level_of("[SuAI] Tower venting: 1 air fluctuation") == ("LOW", False)
    assert people.level_of("[SuAI] Something new") == ("MEDIUM", True)


def test_same_alert_with_other_figures_is_the_same():
    a = people.key_of("[SuAI] HVAC: 1500 W fiber lab cold 17.0")
    assert a == people.key_of("[SuAI] HVAC: 1500 W fiber lab cold 16.5")
    assert a != people.key_of("[SuAI] HVAC: 1500 W fiber storage cold 17.0")
    assert people.key_of("[SuAI] UPS on battery: TB_UPS1") != people.key_of("[SuAI] UPS on battery: TB_UPS3")
    assert people.key_of("[SuAI] Vacuum: not communicating: LAB1500N_2 MAXIGAUGE2 (12 in all)") == \
        people.key_of("[SuAI] Vacuum: not communicating: LAB1500N_2 MAXIGAUGE2 (14 in all)")


def test_week_starts_on_monday_in_rome():
    # Sunday 20 Dec 2026 23:30 in Rome (22:30 UTC) and Monday 21 Dec 00:30 (23:30 UTC) are in two weeks
    assert people.week_of(1797805800) == "2026-12-14" and people.week_of(1797809400) == "2026-12-21"


def test_registration_and_who_receives(tmp_path):
    with pytest.raises(ValueError):
        people.register(tmp_path, "A", "not an address", "HIGH")
    assert people.register(tmp_path, "Ann High", "ann@example.org", "HIGH") == "added"
    people.register(tmp_path, "Bob Low", "bob@example.org", "low")
    people.register(tmp_path, "Cy", "base@example.org", "MEDIUM")          # the address of mail.conf, now with a level
    assert people.register(tmp_path, "Ann High", "ANN@example.org", "HIGH") == "changed"
    assert sorted(people.recipients(tmp_path, "base@example.org", "HIGH")) == ["ann@example.org", "base@example.org", "bob@example.org"]
    assert sorted(people.recipients(tmp_path, "base@example.org", "LOW")) == ["bob@example.org"]
    assert len(people.recipients(tmp_path, "base@example.org", None)) == 3     # reports: everyone
    assert people.mask("ann@example.org") == "a...@example.org"
    assert people.remove(tmp_path, "bob@example.org") and people.recipients(tmp_path, "other@example.org", "LOW") == ["other@example.org"]


def test_an_alert_is_mailed_once_a_week(tmp_path, monkeypatch):
    sent = []
    monkeypatch.setattr(mailer, "_deliver", lambda c, m: sent.append((m["To"], m["Subject"])) or {})
    people.register(tmp_path, "Ann", "ann@example.org", "HIGH")
    c = cfg(tmp_path)
    mailer.send(c, "[SuAI] HVAC: 1500 W fiber lab cold 17.0", "b")              # MEDIUM: Ann (HIGH) does not get it
    mailer.send(c, "[SuAI] HVAC: 1500 W fiber lab cold 16.5", "b")              # same alert this week: not again
    mailer.send(c, "[SuAI] UPS on battery: TB_UPS1", "b")                       # HIGH: both
    mailer.send(c, "[SuAI] Pressure watch: 1 new item", "b")                    # items mailed once by the watch itself
    mailer.send(c, "[SuAI] Pressure watch: 1 new item", "b")
    mailer.send(c, "[SuAI] Weekly report, 21 Dec 2026", "b", alert=False)      # reports: everyone, every time
    assert sent == [("base@example.org", "[SuAI] HVAC: 1500 W fiber lab cold 17.0"),
                    ("ann@example.org, base@example.org", "[SuAI] UPS on battery: TB_UPS1"),
                    ("base@example.org", "[SuAI] Pressure watch: 1 new item"),
                    ("base@example.org", "[SuAI] Pressure watch: 1 new item"),
                    ("ann@example.org, base@example.org", "[SuAI] Weekly report, 21 Dec 2026")]
    from suai import alertlog
    _, rows = alertlog.between(tmp_path, 0, time.time() + 1)
    assert rows[1][2].startswith("not resent: mailed on")


def test_a_failed_alert_may_be_tried_again(tmp_path, monkeypatch):
    monkeypatch.setattr(mailer, "_deliver", lambda c, m: (_ for _ in ()).throw(OSError("refused")))
    with pytest.raises(OSError):
        mailer.send(cfg(tmp_path), "[SuAI] UPS on battery: TB_UPS1", "b")
    sent = []
    monkeypatch.setattr(mailer, "_deliver", lambda c, m: sent.append(m["Subject"]) or {})
    mailer.send(cfg(tmp_path), "[SuAI] UPS on battery: TB_UPS1", "b")
    assert sent == ["[SuAI] UPS on battery: TB_UPS1"]
