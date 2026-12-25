import time

import pytest

from suai import mailer, people


def cfg(tmp_path):
    return {"host": "x", "from": "suai@example.org", "to": "base@example.org", "data": str(tmp_path)}


def test_levels_from_the_configuration():
    assert people.level_of("[SuAI] POWER: CEB on batteries, no generator") == ("HIGH", "week")
    assert people.level_of("[SuAI] HVAC: 1500 W fiber lab cold 17.0") == ("MEDIUM", "week")
    assert people.level_of("[SuAI] Vacuum: not communicating: LAB1500N_2 MAXIGAUGE2 (12 in all)") == ("LOW", "week")
    assert people.level_of("[SuAI] Pressure watch: 2 new items") == ("MEDIUM", False)
    assert people.level_of("[SuAI] Tower venting: 1 venting change, 1 air fluctuation") == ("MEDIUM", False)
    assert people.level_of("[SuAI] Tower venting: 1 air fluctuation") == ("LOW", False)
    assert people.level_of("[SuAI] Something new") == ("MEDIUM", "week")
    assert people.level_of("[SuAI] UPS on battery: N1500_UPS1") == ("HIGH", "day")


def test_same_alert_with_other_figures_is_the_same():
    a = people.key_of("[SuAI] HVAC: 1500 W fiber lab cold 17.0")
    assert a == people.key_of("[SuAI] HVAC: 1500 W fiber lab cold 16.5")
    assert a != people.key_of("[SuAI] HVAC: 1500 W fiber storage cold 17.0")
    assert people.key_of("[SuAI] UPS on battery: TB_UPS1") != people.key_of("[SuAI] UPS on battery: TB_UPS3")
    assert people.key_of("[SuAI] Vacuum: not communicating: LAB1500N_2 MAXIGAUGE2 (12 in all)") == \
        people.key_of("[SuAI] Vacuum: not communicating: LAB1500N_2 MAXIGAUGE2 (14 in all)")


def test_units_already_mailed_this_week_are_not_mailed_again(tmp_path):
    """22 Dec 2026: the seven North arm units on battery were mailed seven times, listed each time in another order."""
    t = 1797926400.0                                                  # Tue 22 Dec 2026
    def mail(names, dt):
        s = people.Subject("[SuAI] UPS on battery: " + ", ".join(names), "UPS on battery", names)
        return people.first_this_week(tmp_path, s, t + dt)
    assert mail(["N1500_UPS2"], 0) is None
    assert mail(["N1500_UPS1", "N1200_UPS", "N1500_UPS2"], 3600) is None         # new units: mailed
    assert mail(["N1200_UPS", "N1500_UPS2", "N1500_UPS1"], 7200) == t             # the same in another order: not
    assert mail(["N1500_UPS1"], 9000) == t + 3600                                 # some of them again: not
    assert mail(["N1500_UPS1", "N900_UPS"], 9600) is None                         # one more unit: mailed
    other = people.Subject("[SuAI] Vacuum: not communicating: N1500_UPS1", "Vacuum: not communicating", ["N1500_UPS1"])
    assert people.first_this_week(tmp_path, other, t + 9700) is None              # another heading counts apart
    people.forget(tmp_path, other, t + 9700)
    assert people.first_this_week(tmp_path, other, t + 9800) is None              # not delivered: tried again


def test_ups_on_battery_mails_again_on_another_day(tmp_path):
    t = 1797926400.0                                                  # Tue 22 Dec 2026 01:00 in Rome
    s = people.Subject("[SuAI] UPS on battery: N1500_UPS1", "UPS on battery", ["N1500_UPS1"])
    assert people.first_this_week(tmp_path, s, t, "day") is None
    assert people.first_this_week(tmp_path, s, t + 12 * 3600, "day") == t        # the same day: not again
    assert people.first_this_week(tmp_path, s, t + 2 * 86400, "day") is None      # 24 Dec: mailed


def test_week_starts_on_monday_in_rome():
    # Sunday 20 Dec 2026 23:30 in Rome (22:30 UTC) and Monday 21 Dec 00:30 (23:30 UTC) are in two weeks
    assert people.week_of(1797805800) == "2026-12-14" and people.week_of(1797809400) == "2026-12-21"


def test_registration_and_who_receives(tmp_path):
    with pytest.raises(ValueError):
        people.register(tmp_path, "A", "not an address", "HIGH")
    assert people.register(tmp_path, "Ann High", "ann@example.org", "HIGH") == "added"
    people.register(tmp_path, "Bob Low", "bob@example.org", "low")
    assert people.register(tmp_path, "Ann High", "ANN@example.org", "HIGH") == "changed"
    assert sorted(people.recipients(tmp_path, "base@example.org", "HIGH")) == ["ann@example.org", "bob@example.org"]   # mail.conf left out
    assert people.recipients(tmp_path, "base@example.org", "LOW") == ["bob@example.org"]
    assert len(people.recipients(tmp_path, "base@example.org", None)) == 2     # reports: everyone registered
    assert people.mask("ann@example.org") == "a...@example.org"
    people.remove(tmp_path, "bob@example.org")
    assert people.remove(tmp_path, "ann@example.org") and people.recipients(tmp_path, "base@example.org", "LOW") == ["base@example.org"]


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
    assert sent == [("ann@example.org", "[SuAI] UPS on battery: TB_UPS1"),
                    ("ann@example.org", "[SuAI] Weekly report, 21 Dec 2026")]
    from suai import alertlog
    _, rows = alertlog.between(tmp_path, 0, time.time() + 1)
    assert rows[0][2] == "kept: nobody receives MEDIUM alerts" and rows[1][2].startswith("not resent: mailed on")


def test_a_failed_alert_may_be_tried_again(tmp_path, monkeypatch):
    monkeypatch.setattr(mailer, "_deliver", lambda c, m: (_ for _ in ()).throw(OSError("refused")))
    with pytest.raises(OSError):
        mailer.send(cfg(tmp_path), "[SuAI] UPS on battery: TB_UPS1", "b")
    sent = []
    monkeypatch.setattr(mailer, "_deliver", lambda c, m: sent.append(m["Subject"]) or {})
    mailer.send(cfg(tmp_path), "[SuAI] UPS on battery: TB_UPS1", "b")
    assert sent == ["[SuAI] UPS on battery: TB_UPS1"]
