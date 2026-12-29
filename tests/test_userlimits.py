import time

from suai import knowledge, knowweb, mailer, people, userlimits

C = "VAC_CB3_LN2_BAR"


def test_a_limit_needs_a_person_a_side_a_number_a_level_and_a_channel_suai_reads():
    known = {C}
    assert userlimits.check(C, "above", "1.8", "MEDIUM", "A Person", known) == ""
    assert "name" in userlimits.check(C, "above", 1.8, "MEDIUM", " ", known)
    assert "side" in userlimits.check(C, "over", 1.8, "MEDIUM", "A Person", known)
    assert "level" in userlimits.check(C, "above", 1.8, "URGENT", "A Person", known)
    assert "number" in userlimits.check(C, "above", "1,8 bar", "MEDIUM", "A Person", known)
    assert "reads no channel" in userlimits.check("VAC_CB9_LN2_BAR", "above", 1.8, "MEDIUM", "A Person", known)


def test_beyond_for_five_minutes_mails_once_and_a_new_episode_mails_again(tmp_path):
    db, t = userlimits.open_db(tmp_path), 1_000_000.0
    i = userlimits.add(db, C, "above", 1.8, "MEDIUM", "A Person", "relief valve opens near 2 bar", now=t - 9)
    step = lambda dt, v: userlimits.update(db, {C: v}, t + dt)
    assert step(0, "1.7") == [] and step(10, "1.85") == [] and step(200, "1.9") == []
    assert step(250, None) == [] and step(260, "---") == []                 # no data: the episode neither ends nor mails
    (r, x), = step(320, "1.95")
    assert r["id"] == i and x == 1.95 and r["worst"] == 1.95 and r["since"] == t + 10
    assert step(400, "2.0") == [] and step(500, "1.7") == [] and step(700, "1.9") == []     # back for 200 s only: same episode
    assert step(800, "1.7") == [] and step(1500, "1.7") == []                # inside for more than CLEAR: over
    assert step(1600, "1.9") == [] and len(step(1950, "1.9")) == 1           # a new episode
    assert step(3000, "1.6") == [] and step(3010, "1.85") == [] and step(3100, "1.7") == [] and step(3500, "1.85") == []   # short excursions


def test_below_side_withdrawal_and_replacement(tmp_path):
    db, t = userlimits.open_db(tmp_path), 1_000_000.0
    a = userlimits.add(db, C, "below", 0.5, "HIGH", "A Person", now=t)
    assert userlimits.update(db, {C: "0.4"}, t + 1) == [] and len(userlimits.update(db, {C: "0.4"}, t + 400)) == 1
    b = userlimits.add(db, C, "below", 0.6, "LOW", "Another Person", now=t + 500)             # replaces the first
    assert [r["id"] for r in userlimits.rows(db)] == [b] and userlimits.rows(db, "withdrawn")[0]["id"] == a
    assert userlimits.withdraw(db, b, "A Person") and not userlimits.withdraw(db, b, "A Person")
    assert userlimits.update(db, {C: "0.1"}, t + 5000) == [] and userlimits.rows(db) == []


def test_the_mail_goes_out_at_the_level_the_person_gave(tmp_path, monkeypatch):
    data, t = str(tmp_path), time.time()
    db = userlimits.open_db(data)
    userlimits.add(db, C, "above", 1.8, "LOW", "A Person", "kept low", now=t - 1000)
    db.close()
    sent = []
    monkeypatch.setattr(mailer, "_deliver", lambda cfg, msg: sent.append((msg["Subject"], msg.get_content())) or {})
    cfg = {"host": "x", "from": "suai@example.org", "to": "base@example.org", "data": data}
    send = lambda s, b: mailer.send(cfg, s, b)
    assert userlimits.watch(data, lambda names: ["1.9"] * len(names), t - 400, send) == 0
    assert userlimits.watch(data, lambda names: ["1.95"] * len(names), t, send) == 1
    assert userlimits.watch(data, lambda names: ["1.95"] * len(names), t + 10, send) == 0
    subject, body = sent[0]
    assert subject == "[SuAI] Limit set by a person: VAC_CB3_LN2_BAR at or above 1.8 (reads 1.95)"
    assert "set by A Person" in body and "Why this limit: kept low" in body and "(LOW alert." in body
    s, _ = userlimits.mail(dict(userlimits.rows(userlimits.open_db(data))[0], since=t, worst=2.0), 2.0)
    assert people.level_of(s) == ("LOW", "week") and people.level_of(str(s)) == ("MEDIUM", "week")


def test_the_model_reads_limits_out_of_a_message_and_sets_none(tmp_path):
    db = knowledge.open_db(tmp_path)
    fake = lambda material: {"reply": "Understood.", "notes": [], "limits": [
        {"channel": C, "side": "above", "value": 1.8, "level": "MEDIUM"},
        {"channel": "VAC_XX9_LN2_BAR", "side": "above", "value": 1.8, "level": "MEDIUM"},
        {"channel": C, "side": "around", "value": 1.8, "level": "MEDIUM"}, {"channel": C, "side": "below", "value": "low", "level": "HIGH"}]}
    reply, notes, limits = knowweb.read(db, tmp_path, "NITROGEN TANKS", "CB3 tank pressure below 1.8 bar, medium alert", {C}, ask=fake)
    assert [(l["channel"], l["side"], l["value"], l["level"], l["unknown"]) for l in limits] == [
        (C, "above", 1.8, "MEDIUM", False), ("VAC_XX9_LN2_BAR", "above", 1.8, "MEDIUM", True)]
    assert userlimits.rows(userlimits.open_db(tmp_path)) == []                # nothing is set by the reading
    assert knowweb.teach(db, tmp_path, "NITROGEN TANKS", "x", {C}, ask=fake) == ("Understood.", [])
    form = knowweb.limit_form("A Person", limits[1], "why")
    assert "reads no channel named VAC_XX9_LN2_BAR" in form and "action='limit-set'" in form and "<option selected>MEDIUM</option>" in form
