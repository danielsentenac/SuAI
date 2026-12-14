from suai.status import breaks, evaluate


def test_rules():
    assert breaks("ne0", "0") is False and breaks("ne0", "-1") is True
    assert breaks("in:-1|-2", "0") is False and breaks("in:-1|-2", "-2") is True
    assert breaks("in:1", "19") is False and breaks("in:1", "1") is True
    assert breaks("in:0|3|4|5|6|7", "2") is False and breaks("in:0|3|4|5|6|7", "0") is True
    assert breaks("ge_max", "49", "50") is False and breaks("ge_max", "50", "50") is True
    assert breaks("negative", "-3") is True and breaks("negative", "4") is False


def test_invalid_values_are_not_anomalies():
    for v in ("---", "255", "NOTEXIST", "TIMOUT", None, "nan"):
        assert breaks("ne0", v) is None


def test_evaluate():
    rules = [{"category": "Rack", "label": "a", "channel": "A", "rule": "ne0", "limit": ""},
             {"category": "Rack", "label": "b", "channel": "B", "rule": "ne0", "limit": ""},
             {"category": "Rack", "label": "c", "channel": "C", "rule": "ne0", "limit": ""}]
    bad, nodata = evaluate(rules, {"A": "0", "B": "-2"})
    assert [r["channel"] for r, _ in bad] == ["B"] and [r["channel"] for r, _ in nodata] == ["C"]


def test_lt_min_rule_for_battery_charge():
    from suai.status import breaks
    assert breaks("lt_min", "100", "50") is False and breaks("lt_min", "49", "50") is True
    assert breaks("lt_min", "NOTEXIST", "50") is None
