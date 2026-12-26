import json
import time

from suai import alertlog, incidents


def test_the_answer_of_the_model_is_made_safe():
    alerts = [(100.0, "[SuAI] UPS on battery: N1500_UPS2", "sent", []), (200.0, "[SuAI] Channel servlet frozen", "sent", []),
              (300.0, "[SuAI] HVAC loops: OPT Cold loop", "sent", [])]
    source = "1. 07:07 UPS on battery: N1500_UPS2\nN1500_UPS1: lowest charge 0 % at 09:04\nVAC_RGA1500N_TCMUX no data 10:54"
    answer = {"incidents": [
        {"title": "N1500_UPS1 empty", "alerts": [1, 2, 2, 9], "cause": "N1500_UPS1 charge reached 0 %", "proof": "N1500_UPS1: lowest charge 0 % at 09:04",
         "facts": ["10:54 VAC_RGA1500N_TCMUX no data", "11:30 W600_UPS on battery"], "consequences": ["the network stopped"], "follows": 7},
        {"title": "again", "alerts": [2], "cause": "mains lost at 03:03", "proof": "03:03 seen", "facts": [], "consequences": [], "follows": 0}]}
    found, dropped = incidents.checked(answer, alerts, source, opened=[(5, "", ["RGA1500N"])])
    assert [i["alerts"] for i in found] == [[1, 2], [3]]                  # each alert once; the one left out stands alone
    assert found[0]["cause"].startswith("N1500_UPS1") and found[0]["follows"] == 0   # 7 is not an open incident
    assert found[0]["facts"] == ["10:54 VAC_RGA1500N_TCMUX no data"] and dropped == 1   # W600_UPS and 11:30 were never given
    assert found[1]["cause"] == incidents.UNKNOWN and found[1]["title"] == "HVAC loops: OPT Cold loop"
    lone, n = incidents.checked({"incidents": [{"title": "x", "alerts": [1], "cause": "mains lost at 03:03", "proof": "03:03", "facts": [], "consequences": [], "follows": 0}]}, alerts[:1], source)
    assert lone[0]["cause"] == incidents.UNKNOWN and n == 1               # a cause proved by a time that is nowhere
    assert len(incidents.checked(None, alerts, source)[0]) == 3           # no answer: each alert alone
    late = [(100.0, "[SuAI] Vacuum: not communicating: RGA1500N RGAGc4, RGA1500N TCMUX (17 in all)", "sent", []), (200.0, "[SuAI] UPS on battery: N1200_UPS", "sent", [])]
    ans = {"incidents": [{"title": "North arm tube stations", "alerts": [n], "cause": "not known", "proof": "", "facts": [], "consequences": [], "follows": 5} for n in (1, 2)]}
    got = incidents.checked(ans, late, source, opened=[(5, "", ["RGA1500N", "LAB1500N"])])[0]
    assert [g["follows"] for g in got] == [5, 0]                           # only what is behind the cause follows from it
    assert got[1]["title"] == "UPS on battery: N1200_UPS"                  # one alert: its own subject, not a guessed place


def test_keys_of_an_alert_are_its_heading_and_units():
    assert incidents.keys_of("[SuAI] UPS on battery: N1500_UPS1, N1200_UPS and 1 more") == ["ups on battery | n1500_ups1", "ups on battery | n1200_ups"]
    assert incidents.keys_of("[SuAI] HVAC loops: OPT Cold loop (not resent: mailed on Mon 21 Dec 19:13 UTC this week)") == ["hvac loops | opt cold loop"]
    assert incidents.keys_of("[SuAI] Channel servlet back") == ["channel servlet back"]


def test_a_day_is_stored_with_what_came_before(tmp_path):
    d0 = 20000 * 86400.0
    for t, s in ((d0 - 86400 + 70000, "[SuAI] HVAC loops: OPT Cold loop"), (d0 + 3600, "[SuAI] HVAC loops: OPT Cold loop"), (d0 + 7200, "[SuAI] UPS on battery: N1500_UPS2")):
        alertlog.record(tmp_path, t, s, "sent")
    ask = lambda text: {"incidents": [{"title": "both", "alerts": [1, 2], "cause": "not known", "proof": "", "facts": [], "consequences": [], "follows": 0}]}
    assert incidents.run_day(tmp_path, d0, ask=ask, feed=[])[:2] == (2, 1)
    (day, rows), = incidents.recent(tmp_path, now=d0 + 86400)
    assert day["alerts"] == 2 and len(json.loads(rows[0]["alerts"])) == 2
    assert [s for _t, s in json.loads(rows[0]["before"])] == ["HVAC loops: OPT Cold loop"]   # the same alert, the day before
    assert incidents.run_day(tmp_path, d0, ask=ask, feed=[])[1] == 1 and len(incidents.recent(tmp_path, now=d0 + 86400)[0][1]) == 1   # run again: replaced
