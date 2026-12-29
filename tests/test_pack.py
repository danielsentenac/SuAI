import time

from suai import alertlog, mailer, pack, people

T = 1798556880.0                                            # 29 Dec 2026 15:08 UTC
FCIB = "Filter cavity input (FCIB)"


def cfg(tmp_path):
    return {"host": "x", "from": "suai@example.org", "to": "base@example.org", "data": str(tmp_path)}


def setup(tmp_path, monkeypatch):
    clock, sent = [T], []
    monkeypatch.setattr("time.time", lambda: clock[0])
    monkeypatch.setattr(mailer, "_deliver", lambda c, m: sent.append((m["To"], m["Subject"], m.get_content())) or {})
    return clock, sent, cfg(tmp_path)


def test_the_alerts_that_follow_the_first_one_of_a_place_make_one_mail(tmp_path, monkeypatch):
    """29 Dec 2026: six mails in 40 minutes for the UPS maintenance at the squeezing input."""
    clock, sent, c = setup(tmp_path, monkeypatch)
    mailer.send(c, "[SuAI] Lost at once at 15:03 UTC: N65_UPS, rack SQZ0N, FCB compressed air", "three units\n")
    assert [s for _, s, _ in sent] == ["[SuAI] Lost at once at 15:03 UTC: N65_UPS, rack SQZ0N, FCB compressed air"]     # the first: at once
    clock[0] = T + 37 * 60
    mailer.send(c, "[SuAI] HVAC: no data: FCIB chiller 1: water out high, process EurothermServer2", "chiller 1 without data\n")
    mailer.send(c, "[SuAI] HVAC: no data: Squeezing input bench (FCIB) filter g4, process EurothermServer2 (3 in all)", "filter g4 without data\n")
    clock[0] = T + 40 * 60
    mailer.send(c, "[SuAI] Vacuum: not communicating: SQZ0N RGAGe4", "the analyser\n")
    mailer.send(c, "[SuAI] Unsteady reading (HVAC): HVAC_CEB_HOT_TE", "another place\n")                # another place: at once
    mailer.send(c, "[SuAI] UPS on battery: N65_UPS", "on battery\n")                                    # HIGH: never kept
    assert [s for _, s, _ in sent][1:] == ["[SuAI] Unsteady reading (HVAC): HVAC_CEB_HOT_TE", "[SuAI] UPS on battery: N65_UPS"]
    assert [(p, s) for _, p, s in pack.waiting(tmp_path)] == [
        (FCIB, "[SuAI] HVAC: no data: FCIB chiller 1: water out high, process EurothermServer2"),
        (FCIB, "[SuAI] HVAC: no data: Squeezing input bench (FCIB) filter g4, process EurothermServer2 (3 in all)"),
        (FCIB, "[SuAI] Vacuum: not communicating: SQZ0N RGAGe4")]
    _, rows = alertlog.between(tmp_path, 0, T + 86400)
    assert rows[1][2] == "kept: one mail with the other alerts of %s, by 16:05 UTC" % FCIB             # 20 min after it
    clock[0] = T + 55 * 60
    assert pack.flush(c) == 0                                                                           # 15 min of quiet: not yet
    clock[0] = T + 61 * 60
    assert pack.flush(c) == 1 and pack.waiting(tmp_path) == [] and pack.flush(c) == 0
    to, subject, body = sent[-1]
    assert subject == "[SuAI] More on %s: 3 alerts, 15:45 to 15:48 UTC" % FCIB and to == "base@example.org"
    assert "======== 15:45 UTC  HVAC: no data: FCIB chiller 1: water out high, process EurothermServer2  (MEDIUM)\nchiller 1 without data" in body
    assert "======== 15:48 UTC  Vacuum: not communicating: SQZ0N RGAGe4  (LOW)\nthe analyser" in body and "IN THE LOGBOOK" in body
    assert body.rstrip().endswith("(LOW alert. Not mailed again this week. Your level and address: settings page of SuAI.)")
    _, rows = alertlog.between(tmp_path, 0, T + 86400)
    assert rows[-1][1] == subject and rows[-1][2].startswith("sent (LOW")
    clock[0] = T + 70 * 60                                           # the place still has its event: the next alert is kept again
    mailer.send(c, "[SuAI] HVAC loops: FCIB Room temperature", "warm\n")
    assert len(pack.waiting(tmp_path)) == 1 and len(sent) == 4


def test_an_alert_kept_alone_is_mailed_itself_and_a_long_series_does_not_wait_for_its_end(tmp_path, monkeypatch):
    clock, sent, c = setup(tmp_path, monkeypatch)
    mailer.send(c, "[SuAI] Vacuum: not communicating: rack SQZ0N (5 in all)", "rack\n")
    clock[0] = T + 600
    mailer.send(c, "[SuAI] HVAC: FCIB chiller 2: water out high 21.0", "chiller\n")
    clock[0] = T + 600 + 21 * 60
    mailer.send(c, "[SuAI] Weekly report, 28 Dec 2026", "report\n", alert=False)           # any mail sends what is due
    assert [s for _, s, _ in sent] == ["[SuAI] Vacuum: not communicating: rack SQZ0N (5 in all)", "[SuAI] Weekly report, 28 Dec 2026",
                                       "[SuAI] HVAC: FCIB chiller 2: water out high 21.0"]
    assert sent[-1][2].startswith("(Kept 21 min: it came within 2 hours of another alert about %s, and no other alert joined it.)\n\nchiller" % FCIB)
    for k in range(8):                                                                     # an alert every 10 min
        clock[0] = T + 3600 + k * 600
        mailer.send(c, "[SuAI] HVAC: no data: FCIB unit %s, process EurothermServer2" % "abcdefgh"[k], "unit\n")
        pack.flush(c)
    more = [s for _, s, _ in sent if s.startswith("[SuAI] More on")]
    assert more == ["[SuAI] More on %s: 6 alerts, 16:08 to 16:58 UTC" % FCIB] and len(pack.waiting(tmp_path)) == 2     # 45 min after the first kept, not at the end


def test_people_registered_at_medium_get_the_medium_alerts_of_a_mixed_mail(tmp_path, monkeypatch):
    clock, sent, c = setup(tmp_path, monkeypatch)
    people.register(tmp_path, "Ann", "ann@example.org", "MEDIUM")
    people.register(tmp_path, "Bob", "bob@example.org", "LOW")
    mailer.send(c, "[SuAI] Vacuum: not communicating: rack SQZ0N (5 in all)", "rack\n")    # LOW: Bob
    clock[0] = T + 60
    mailer.send(c, "[SuAI] HVAC: no data: FCIB chiller 1: water out high, process EurothermServer2", "chiller\n")       # MEDIUM
    mailer.send(c, "[SuAI] Vacuum: not communicating: SQZ0N RGAGe4", "analyser\n")         # LOW
    clock[0] = T + 60 + 21 * 60
    assert pack.flush(c) == 1
    got = {to: (s, b) for to, s, b in sent[1:]}
    assert got["bob@example.org"][0].startswith("[SuAI] More on") and "analyser" in got["bob@example.org"][1]
    assert got["ann@example.org"][0] == "[SuAI] HVAC: no data: FCIB chiller 1: water out high, process EurothermServer2"
    assert "analyser" not in got["ann@example.org"][1]


def test_a_pack_that_cannot_be_sent_is_tried_again(tmp_path, monkeypatch):
    clock, sent, c = setup(tmp_path, monkeypatch)
    mailer.send(c, "[SuAI] Vacuum: not communicating: rack SQZ0N (5 in all)", "rack\n")
    mailer.send(c, "[SuAI] HVAC: FCIB chiller 2: water out high 21.0", "chiller\n")
    mailer.send(c, "[SuAI] HVAC loops: FCIB Room temperature", "warm\n")
    clock[0] = T + 21 * 60
    monkeypatch.setattr(mailer, "_deliver", lambda c, m: (_ for _ in ()).throw(ValueError("refused by the server")))
    assert pack.flush(c) == 0 and len(pack.waiting(tmp_path)) == 2
    monkeypatch.setattr(mailer, "_deliver", lambda c, m: sent.append((m["To"], m["Subject"], m.get_content())) or {})
    assert pack.flush(c) == 1 and sent[-1][1].startswith("[SuAI] More on")
