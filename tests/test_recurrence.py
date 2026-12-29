import time

from suai import alertlog, knowledge, mailer, people, recurrence

DAY = 86400


def lost(*units):
    return people.Subject("[SuAI] Lost at once at 20:51 UTC: " + ", ".join(units), "Lost at once", units)


def test_the_same_alert_for_the_same_unit_is_counted_and_said_to_repeat_the_third_time(tmp_path):
    data, now = str(tmp_path), time.time()
    assert recurrence.block(data, lost("rack TUBE900N"), now) == ""
    alertlog.record(data, now - 20 * DAY, lost("rack TUBE900N", "N900_UPS"), "sent (MEDIUM, 2 recipients)")
    one = recurrence.block(data, lost("rack TUBE900N"), now)
    assert "rack TUBE900N: once before" in one and "repeats" not in one
    alertlog.record(data, now - 3 * DAY, lost("rack TUBE900N"), "not resent: mailed on Mon this week")   # counted too
    alertlog.record(data, now - 3 * DAY + 600, lost("rack TUBE900N"), "sent")                           # same occurrence
    alertlog.record(data, now - 2 * DAY, lost("rack TUBE1200N"), "sent")                                # another unit
    alertlog.record(data, now - DAY, lost("rack TUBE900N"), "failed: no route")                          # never told
    two = recurrence.block(data, lost("rack TUBE900N", "N65_UPS"), now)
    assert "rack TUBE900N: 2 times before" in two and "Occurrence 3 in 90 days: it repeats, its origin is to be investigated" in two
    assert "N65_UPS" not in two and "TUBE1200N" not in two


def test_an_alert_kept_before_the_units_were_stored_counts_by_its_subject(tmp_path):
    data, now = str(tmp_path), time.time()
    db = alertlog.open_db(data)
    db.execute("INSERT INTO alerts (t, subject, status) VALUES (?,?,?)", (now - 9 * DAY, "[SuAI] Lost at once at 10:02 UTC: N900_UPS, rack TUBE900N", "sent"))
    db.execute("INSERT INTO alerts (t, subject, status) VALUES (?,?,?)", (now - 8 * DAY, "[SuAI] HVAC: 1500 W fiber lab cold 17.0", "sent"))
    db.commit()
    assert "rack TUBE900N: once before" in recurrence.block(data, lost("rack TUBE900N"), now)
    assert "This alert: once before" in recurrence.block(data, "[SuAI] HVAC: 1500 W fiber lab cold 16.2", now)


def test_the_notes_of_people_about_the_unit_are_quoted_and_the_end_of_an_event_is_not_counted(tmp_path):
    data, now = str(tmp_path), time.time()
    db = knowledge.open_db(data)
    knowledge.add(db, "VACUUM", "TUBE900N", "Switched on again after the differential switch was off.", who="A Person")
    knowledge.add(db, "VACUUM", "VAC_TUBE1200N_*", "Another station.", who="A Person")
    knowledge.add(db, "VACUUM", "mail", "A rule of SuAI.", source="reference", who="A Person")
    got = recurrence.block(data, lost("rack TUBE900N"), now)
    assert "WHAT PEOPLE NOTED ABOUT IT" in got and "TUBE900N, note 1 (A Person" in got and "differential" in got
    assert "Another station" not in got and "SEEN BEFORE" not in got and "A rule of SuAI" not in got
    alertlog.record(data, now - DAY, "[SuAI] Channel servlet back", "sent")
    assert recurrence.block(data, "[SuAI] Channel servlet back", now) == ""


def test_the_mail_carries_the_block_and_the_report_lists_what_repeats(tmp_path, monkeypatch):
    data, now = str(tmp_path), time.time()
    for d in (30, 10):
        alertlog.record(data, now - d * DAY, lost("rack TUBE900N"), "sent")
    sent = []
    monkeypatch.setattr(mailer, "_deliver", lambda cfg, msg: sent.append(msg.get_content()) or {})
    mailer.send({"host": "x", "from": "suai@example.org", "to": "base@example.org", "data": data}, lost("rack TUBE900N"), "The rack is silent.\n")
    assert "SEEN BEFORE" in sent[0] and "it repeats" in sent[0]
    rep = recurrence.report(data, now - 7 * DAY, now + 60)
    assert "lost at once | rack tube900n: 3 times in 90 days" in rep["VACUUM"]
    assert recurrence.report(data, now - 60 * DAY, now - 9 * DAY) == {}
