from suai import logcross as lc

T = 1797741720.0                                            # 20 Dec 2026 04:42 UTC
A = lambda dt, s: (T + dt, "[SuAI] " + s, "sent")
E = lambda i, dt, title, body="", section="Infrastructures": dict(id=i, t=T + dt, section=section, title=title, body=body)


def test_places_are_read_from_the_names_of_units_and_from_the_words_of_the_logbook():
    assert lc.where("UPS not communicating: N65_UPS, N50_UPS, N330_UPS, CB_UPS1") == [
        "Filter cavity input (FCIB)", "Filter cavity end (FCEB)", "Central Building"]
    assert lc.where("Vacuum: not communicating: rack SQZ0N (10 in all)") == ["Filter cavity input (FCIB)"]
    assert lc.where("UPS on battery: N1500_UPS1, RGA_N1500_UPS, N1200_UPS") == ["North arm"]
    assert lc.where("Pressure watch: TUBEW 1200W G21 rising x1.5, unexplained") == ["West arm"]
    assert lc.where("DMS limits: SQZ300N_PR1, TOWERBS_RGAGd4_055") == ["Filter cavity end (FCEB)", "Central Building"]
    assert lc.where("HVAC loops: FCIB Room temperature; FCIB Humidity") == ["Filter cavity input (FCIB)"]
    assert lc.where("It's like there is power off in the FCIM building", "logbook") == ["Filter cavity input (FCIB)"]
    assert lc.where("we went to the WE cryotrap and to 1500N", "logbook") == ["North arm", "West End building"]
    assert lc.where("the laser gives 300 W and we are happy", "logbook") == []


def test_alerts_of_one_place_are_one_episode_and_the_entry_of_that_place_is_picked():
    rows = [A(600, "UPS not communicating: N65_UPS, N50_UPS; already silent: N330_UPS, CB_UPS1"), A(610, "Vacuum: not communicating: rack SQZ0N (10 in all)"),
            A(1800, "HVAC: no data: FCB compressed air, process INF_FCB_COMP_PRES"),
            A(3 * 3600, "UPS on battery: N1500_UPS1, N1200_UPS"), A(30 * 3600, "UPS on battery: N1500_UPS2"),
            A(31 * 3600, "Channel servlet frozen: no new data for 5 min")]
    eps = lc.episodes(rows)
    assert [(len(e["alerts"]), sorted(e["places"])) for e in eps] == [(3, ["Filter cavity input (FCIB)"]), (2, ["North arm"])]
    assert eps[0]["tasks"] == {"POWER SUPPLIES (UPS)", "VACUUM", "AIR CONDITIONING (HVAC)"}
    entries = [E(1, 16 * 3600, "FCIM DBoxes unreachable", "It's like there is power off in this building", "AdV-DAQ"),
               E(2, 31 * 3600, "Comment on #1: FCIM DBoxes unreachable", "the UPS was broken, we put the FCIM building under IPS"),
               E(3, 5 * 3600, "Lock acquisition", "FCIM mirror alignment went well", "AdV-ISC"),
               E(4, 2 * 3600, "Chiller refill", "the chiller of the laser lab was refilled, electrical check")]
    read = {3: {"tasks": []}, 4: {"tasks": ["POWER SUPPLIES (UPS)"]}}
    assert [e["id"] for e in lc.pick(eps[0], entries, read)] == [1, 2]             # 3 names the place but none of the tasks
    assert lc.pick(eps[1], entries, read) == []
    long = E(5, 0, "Weak points", "x" * 2000 + " At 1500N the supply was cut three times. " + "y" * 2000 + " FCIM: the UPS broke. " + "z" * 900)
    cut = lc.excerpt(long, {"North arm"})
    assert "1500N the supply was cut" in cut and "FCIM" not in cut and len(cut) < 1100 and lc.excerpt(entries[0], {"North arm"}) == entries[0]["body"]
    eps[0].update(picked=entries[:2], links=[(2, "explains", "the UPS of the building was broken")])
    eps[1].update(picked=[], links=[])
    text = lc.task_sections(eps)
    assert set(text) == {"POWER SUPPLIES (UPS)", "VACUUM", "AIR CONDITIONING (HVAC)"}
    ups = text["POWER SUPPLIES (UPS)"]
    assert ups.startswith("2 episodes: 1 explained, 1 no entry") and "-> #2 explains (Comment on #1" in ups and "written 31 h after the first alert" in ups
    assert "no logbook entry about this place in those days: worth an entry" in ups and "North arm" not in text["VACUUM"]
    assert lc.summary(eps) == "Alerts and the logbook: 2 episodes of alerts, 1 explained by an entry, 1 without any entry."


def test_the_lock_state_ln2_is_not_liquid_nitrogen():
    from suai import logread
    e = E(9, 0, "Operator Report - Morning shift", "ITF left in LN2 with autorelock", "Detector Operation")
    assert logread.not_nitrogen(e) and not logread.not_nitrogen(E(8, 0, "Operator Report", "Nitrogen refill (VAC group)"))
    assert logread.for_task("NITROGEN TANKS", [e], {9: {"tasks": ["NITROGEN TANKS"]}})[0] == []


# --- an alert mail set against the logbook when it is sent -----------------------------------------------------------

NOW = 1798558380.0                                          # 29 Dec 2026 15:33 UTC
REPORT = ("This morning I found the cavities locked; the morning was dedicated to maintenance started at 7:00UTC: - standard vacuum "
          "refill from 7:00UTC to 11:00UTC (VAC Team); - FCIM building UPS maintenance (electricians: from 15:00UTC to - TCS: chiller "
          "check and refill (8:00UTC); maintenance activity concluded at around 11:00UTC; then we started to relock.")
L = lambda i, dt, title, body, author="operator": dict(id=i, t=NOW + dt, section="Detector Operation", author=author, title=title, body=body)


def test_units_of_an_alert_are_read_from_its_subject():
    assert list(lc.units("Lost at once at 15:03 UTC: N65_UPS, FCB compressed air")) == ["N65_UPS"]
    assert list(lc.units("Vacuum: not communicating: rack SQZ0N (5 in all)")) == ["SQZ0N"]
    assert list(lc.units("Limit set by a person: VAC_WE1_LN2_BAR at or above 1.8 (reads 1.9)")) == ["WE1_LN2_BAR"]
    assert lc.units("HVAC: 2 problems: FCIB chiller 2: water out high NOTEXIST") == {}
    assert lc.units("UPS on battery: N65_UPS")["N65_UPS"].search("the N65 UPS was replaced")


def test_entries_that_name_the_unit_or_the_place_with_work_close_to_it_are_picked():
    entries = [L(70490, -600, "Operator Report - Daily shift", REPORT),
               L(70474, -4 * 86400, "Other weak points of the electrical network", "N50_UPS and N65_UPS lose their input mains " + "x " * 200),
               L(70400, -4 * 86400, "FCIM building visit", "UPS maintenance in the FCIM building planned"),      # the place only, too old
               L(70480, -3600, "Etalon scan", "The squeezing was not used; FCIM is quiet, the dark fringe showed an abnormal increase " * 3),
               L(70481, -3600, "Site tour", "Power cut tests at NEB, WEB, MCB, FCIM, FCEB and the 1500N: UPS maintenance everywhere")]
    hvac = lc.related("[SuAI] HVAC: no data: FCIB chiller 1: water out high, process EurothermServer2", entries, NOW)
    assert [e["id"] for e, _ in hvac] == [70490]            # the work at the place; not the old entry, the idle mention, the tour of the site
    assert hvac[0][1] == "... FCIM building UPS maintenance (electricians: from 15:00UTC to ..."         # the item of the list, not its neighbours
    ups = lc.related("[SuAI] Lost at once at 15:03 UTC: N65_UPS, FCB compressed air", entries, NOW)
    assert [e["id"] for e, _ in ups] == [70490, 70474]      # and the entry of four days ago that names the unit itself
    assert lc.related("[SuAI] HVAC loops: OPT Cold loop", entries, NOW) == []


def test_an_alert_mail_quotes_the_logbook_read_when_it_is_sent(tmp_path, monkeypatch):
    from suai import logbuffer, mailer
    asked = []
    listing = [{"id": 70490, "when": "29 Dec 2026 · 16:23", "section": "Detector Operation", "author": "operator",
                "title": "Operator Report - Daily shift", "body": REPORT}]
    monkeypatch.setattr(logbuffer, "_reader", lambda timeout: (lambda day: asked.append(day) or (listing if day == "2026-12-29" else [])))
    text = lc.live(tmp_path, "[SuAI] Vacuum: not communicating: rack SQZ0N (5 in all)", NOW)
    assert text.startswith("IN THE LOGBOOK (entries that name a unit of this alert, last 7 days, or that speak of power, of work or of the same task "
                           "at Filter cavity input (FCIB), last 48 hours; picked by their words; logbook read at 15:33 UTC)")
    assert "#70490  29 Dec 15:23 UTC, operator, Operator Report - Daily shift" in text and "FCIM building UPS maintenance" in text
    assert asked == ["2026-12-28", "2026-12-29"]
    lc.live(tmp_path, "[SuAI] UPS on battery: N65_UPS", NOW + 300)                  # within ten minutes: the logbook is not read again
    assert asked == ["2026-12-28", "2026-12-29"]
    lc.live(tmp_path, "[SuAI] UPS on battery: N65_UPS", NOW + 700)                  # later: today again, yesterday only until read after its end
    assert asked == ["2026-12-28", "2026-12-29", "2026-12-29"]
    assert lc.live(tmp_path, "[SuAI] HVAC loops: OPT Cold loop", NOW + 800) == (
        "IN THE LOGBOOK: nothing found (no entry of the last 48 hours speaks of power, of work or of the same task at Optics laboratory; "
        "logbook read at 15:44 UTC).\n")
    assert lc.live(tmp_path, "[SuAI] Channel servlet frozen: no new data for 5 min", NOW) == ""
    assert lc.live(tmp_path, "[SuAI] Pressure watch: 1 new item", NOW) == ""        # neither unit nor place: nothing to look for

    def away(day):
        raise OSError("no route")
    monkeypatch.setattr(logbuffer, "_reader", lambda timeout: away)                 # the logbook away: the copy is used, and said so
    late = lc.live(tmp_path, "[SuAI] Vacuum: not communicating: rack SQZ0N (5 in all)", NOW + 3 * 3600)
    assert "#70490" in late and "the logbook could not be read now: entries as of 29 Dec 15:44 UTC" in late

    sent = []
    monkeypatch.setattr(mailer, "_deliver", lambda cfg, msg: sent.append(msg.get_content()) or {})
    monkeypatch.setattr("time.time", lambda: NOW + 3 * 3600 + 60)
    mailer.send({"host": "x", "from": "suai@example.org", "to": "base@example.org", "data": str(tmp_path)},
                "[SuAI] Vacuum: not communicating: rack SQZ0N (5 in all)", "The rack is silent.\n")
    assert "IN THE LOGBOOK (entries" in sent[0] and "LOGBOOK ENTRIES CITED\n  #70490  " in sent[0]


def test_work_on_another_task_at_the_same_place_is_not_picked():
    valve = L(70470, -600, "Operator Report", "13:00 UTC VAC extraordinary maintenance: this morning the WE cryotrap phase separator valve showed signs "
              "of a possible malfunction, the team fixed it. Intervention ended at 13:30 UTC")
    boxes = L(70471, -600, "DAQ boxes", "The DAQ boxes of the WE building are unreachable since this morning")
    meter = "[SuAI] Power measurements: no data: WEB board (West End) QGBT_I1_rms, process ELE_QGBT"
    assert [e["id"] for e, _ in lc.related(meter, [valve, boxes], NOW)] == [70471]          # the valve repair does not stop a power meter
    assert [e["id"] for e, _ in lc.related("[SuAI] Vacuum: not communicating: rack CRYOWE", [valve, boxes], NOW)] == [70470, 70471]


def test_an_entry_written_after_the_alerts_of_a_place_is_mailed_once(tmp_path, monkeypatch):
    from suai import alertlog, logbuffer
    data, listing = str(tmp_path), []
    monkeypatch.setattr(logbuffer, "_reader", lambda timeout: (lambda day: listing if day == "2026-12-29" else []))
    for dt, s in ((-1500, "HVAC: 2 problems: FCIB chiller 2: water out high NOTEXIST"), (-1200, "Lost at once at 15:03 UTC: N65_UPS, FCB compressed air"),
                  (-1200, "Vacuum: not communicating: rack SQZ0N (5 in all)"), (-900, "UPS on battery: N900_UPS")):
        alertlog.record(data, NOW + dt, "[SuAI] " + s, "sent (MEDIUM, 2 recipients)")
    alertlog.record(data, NOW - 1000, "[SuAI] HVAC: FCIB chiller 2: water out high", "not resent: mailed on Mon 28 Dec 10:00 UTC this week")
    assert lc.follow(data, NOW) == []                                               # no entry yet
    listing.append({"id": 70490, "when": "29 Dec 2026 · 16:53", "section": "Detector Operation", "author": "operator",
                    "title": "Operator Report - Daily shift", "body": REPORT})      # written at 15:53 UTC, after the alerts
    assert lc.follow(data, NOW + 600) == []                                         # the listing is read every 30 min at most
    (subject, body), = lc.follow(data, NOW + 1900)
    assert subject == "[SuAI] Logbook: entry #70490 written after the 3 alerts on Filter cavity input (FCIB)"
    assert "ALERTS MAILED (Filter cavity input (FCIB), 29 Dec 15:08 to 15:13 UTC)" in body and "  15:13  Vacuum: not communicating: rack SQZ0N" in body
    assert '#70490  29 Dec 15:53 UTC, operator, Operator Report' in body and "FCIM building UPS maintenance" in body and "N900" not in body
    from suai import people
    assert people.level_of(subject)[0] == "LOW" and not people.level_of(subject)[1] and people.keys_of(subject) == ["logbook | #70490 filter cavity input (fcib)"]
    assert lc.follow(data, NOW + 4000) == []                                        # told once
    alertlog.record(data, NOW + 5000, "[SuAI] HVAC: no data: FCIB chiller 1: water out high, process EurothermServer2", "sent (MEDIUM, 2 recipients)")
    assert lc.follow(data, NOW + 6000) == []                                        # a new alert, but the entry was shown and is older than it
    assert "#70490" in lc.live(data, "[SuAI] HVAC: no data: FCIB chiller 1: water out low", NOW + 6100)        # a mail still quotes it

    sent = []
    lc._asked[0] = 0.0
    assert lc.watch(data, NOW + 6200, lambda s, b: sent.append(s), wait=True) and not lc.watch(data, NOW + 6300, None) and sent == []


# --- the local model reads the entry against the alerts ---------------------------------------------------------------

def test_what_the_model_copies_is_kept_only_when_it_is_in_the_entry():
    assert lc.checked_extract("FCIM building  UPS maintenance (electricians: from 15:00UTC to [...] the UPS was replaced at 16:00", REPORT) == (
        "FCIM building UPS maintenance (electricians: from 15:00UTC to")
    assert lc.checked_extract("UPS maintenance at the FCIM building from 15:00", REPORT) == ""              # rewritten: not kept
    e = L(70490, -600, "Operator Report - Daily shift", REPORT)
    alerts = [(NOW - 1500, "[SuAI] Vacuum: not communicating: rack SQZ0N (5 in all)")]
    ask = lambda q: {"relation": "explains", "extract": "FCIM building UPS maintenance (electricians: from 15:00UTC to", "reason": "UPS work from 15:00."}
    assert lc.read_entry(alerts, {"Filter cavity input (FCIB)"}, e, ask=ask) == (
        "explains", "FCIM building UPS maintenance (electricians: from 15:00UTC to", "UPS work from 15:00.")
    assert lc.read_entry(alerts, {"x"}, e, ask=lambda q: None) is None and lc.read_entry(alerts, {"x"}, e) is None      # no answer, no model


def test_the_model_reads_in_the_background_and_the_next_mail_gives_its_reading(tmp_path, monkeypatch):
    from suai import alertlog, logbuffer
    data = str(tmp_path)
    listing = [{"id": 70490, "when": "29 Dec 2026 · 16:23", "section": "Detector Operation", "author": "operator", "title": "Operator Report - Daily shift", "body": REPORT},
               {"id": 70491, "when": "29 Dec 2026 · 16:24", "section": "Vacuum", "author": "someone", "title": "SQZ0N rack",
                "body": "The SQZ0N rack front panel was cleaned last week, nothing else to report"}]
    monkeypatch.setattr(logbuffer, "_reader", lambda timeout: (lambda day: listing if day == "2026-12-29" else []))
    monkeypatch.setattr(lc, "reader_name", lambda: "a-model")
    rack = "[SuAI] Vacuum: not communicating: rack SQZ0N (5 in all)"
    alertlog.record(data, NOW, rack, "sent (LOW, 2 recipients)")
    first = lc.live(data, rack, NOW)                                             # the mail does not wait for the model
    assert '"... FCIM building UPS maintenance (electricians: from 15:00UTC to ..."' in first and first.count("(not read by the local model yet") == 2
    asked = []

    def ask(q):
        asked.append(q)
        return ({"relation": "explains", "extract": "FCIM building UPS maintenance (electricians: from 15:00UTC to", "reason": "UPS work from 15:00 UTC."}
                if "#70490" in q else {"relation": "not related", "extract": "", "reason": "A cleaning of last week."})
    assert lc.read_pending(data, NOW + 60, ask=ask) == 2 and lc.read_pending(data, NOW + 70, ask=ask) == 0 and len(asked) == 2
    assert "ALERTS (place: Filter cavity input (FCIB))" in asked[0] and "rack SQZ0N" in asked[0]
    again = lc.live(data, "[SuAI] HVAC: no data: FCIB chiller 1: water out high", NOW + 300)
    assert '      "FCIM building UPS maintenance (electricians: from 15:00UTC to"\n      Reading of the local model: explains. UPS work from 15:00 UTC.' in again
    assert "not read by the local model yet" not in again
    later = lc.live(data, rack, NOW + 400)
    assert "  Read by the local model as not related to these alerts: #70491" in later and "front panel" not in later and "#70490" in later


def test_an_entry_written_after_is_read_by_the_model_before_its_mail(tmp_path, monkeypatch):
    from suai import alertlog, logbuffer
    data = str(tmp_path)
    listing = [{"id": 70470, "when": "29 Dec 2026 · 17:00", "section": "Detector Operation", "author": "operator", "title": "Operator Report",
                "body": "the FCIM building was visited for a maintenance of the lights, nothing else"}]
    monkeypatch.setattr(logbuffer, "_reader", lambda timeout: (lambda day: listing if day == "2026-12-29" else []))
    alertlog.record(data, NOW - 600, "[SuAI] HVAC: no data: FCIB chiller 1: water out high, process EurothermServer2", "sent (MEDIUM, 2 recipients)")
    alertlog.record(data, NOW - 500, "[SuAI] Vacuum: not communicating: rack SQZ0N (5 in all)", "kept: one mail with the other alerts of Filter cavity input (FCIB), by 15:45 UTC")
    no = lambda q: {"relation": "not related", "extract": "", "reason": "Lights."}
    assert lc.follow(data, NOW + 2000, ask=no) == [] and lc.follow(data, NOW + 4000, ask=lambda q: 1 / 0) == []      # not mailed, not asked again
    listing.append({"id": 70490, "when": "29 Dec 2026 · 17:40", "section": "Detector Operation", "author": "operator", "title": "Operator Report - Daily shift", "body": REPORT})
    yes = lambda q: {"relation": "explains", "extract": "FCIM building UPS maintenance (electricians: from 15:00UTC to", "reason": "UPS work from 15:00 UTC."}
    (subject, body), = lc.follow(data, NOW + 6000, ask=yes)
    assert subject == "[SuAI] Logbook: entry #70490 written after the 2 alerts on Filter cavity input (FCIB)"       # the alert kept for a pack counts
    assert "The local model read it against the alerts" in body and "Reading of the local model: explains. UPS work from 15:00 UTC." in body
    assert '      "FCIM building UPS maintenance (electricians: from 15:00UTC to"' in body and "chiller check" not in body
