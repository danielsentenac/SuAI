from suai import logcross as lc

T = 1797741720.0                                            # 20 Dec 2026 04:42 UTC
A = lambda dt, s: (T + dt, "[SuAI] " + s, "sent")
E = lambda i, dt, title, body="", section="Infrastructures": dict(id=i, t=T + dt, section=section, title=title, body=body)


def test_places_are_read_from_the_names_of_units_and_from_the_words_of_the_logbook():
    assert lc.where("UPS not communicating: N65_UPS, N50_UPS, N330_UPS, CB_UPS1") == [
        "Squeezing input building (FCIM)", "Squeezing end building (FCEM)", "Central Building"]
    assert lc.where("Vacuum: not communicating: rack SQZ0N (10 in all)") == ["Squeezing input building (FCIM)"]
    assert lc.where("UPS on battery: N1500_UPS1, RGA_N1500_UPS, N1200_UPS") == ["North arm"]
    assert lc.where("Pressure watch: TUBEW 1200W G21 rising x1.5, unexplained") == ["West arm"]
    assert lc.where("DMS limits: SQZ300N_PR1, TOWERBS_RGAGd4_055") == ["Squeezing end building (FCEM)", "Central Building"]
    assert lc.where("HVAC loops: FCIB Room temperature; FCIB Humidity") == ["Squeezing input building (FCIM)"]
    assert lc.where("It's like there is power off in the FCIM building", "logbook") == ["Squeezing input building (FCIM)"]
    assert lc.where("we went to the WE cryotrap and to 1500N", "logbook") == ["North arm", "West End building"]
    assert lc.where("the laser gives 300 W and we are happy", "logbook") == []


def test_alerts_of_one_place_are_one_episode_and_the_entry_of_that_place_is_picked():
    rows = [A(600, "UPS not communicating: N65_UPS, N50_UPS; already silent: N330_UPS, CB_UPS1"), A(610, "Vacuum: not communicating: rack SQZ0N (10 in all)"),
            A(1800, "HVAC: no data: FCB compressed air, process INF_FCB_COMP_PRES"),
            A(3 * 3600, "UPS on battery: N1500_UPS1, N1200_UPS"), A(30 * 3600, "UPS on battery: N1500_UPS2"),
            A(31 * 3600, "Channel servlet frozen: no new data for 5 min")]
    eps = lc.episodes(rows)
    assert [(len(e["alerts"]), sorted(e["places"])) for e in eps] == [(3, ["Squeezing input building (FCIM)"]), (2, ["North arm"])]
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
