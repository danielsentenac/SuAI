import numpy as np

from suai import ups
from suai.store import Store


def test_ups_section_lists_only_what_changed(tmp_path):
    names = ["INF_%s%s" % (d, s) for d in ("A_UPS", "B_UPS", "C_UPS")
             for s in ("_UBCL", "_RBT", "_BATTERY_WORK_ST", "_INPUT_MAIN_ST")][:8]   # C_UPS never answers
    st = Store(tmp_path)
    now = 1.8e9
    for k in range(7 * 1440):
        t = now - 7 * 86400 + 60 * k
        cut = 3000 <= k < 3020                                     # 20 min on battery for B
        v = np.array([99 if k % 500 == 0 else 100, 150, 0, 1, 80 if cut else 100, 60 if k < 5000 else 40, 1 if cut else 0,
                      0 if cut else 1], float)                    # A dips to 99 % now and then: the reading, not a discharge
        st.add_minute(t, names, v, v, v, np.ones(8))
    st.close()
    rows = ups.measure(Store(tmp_path), ["A_UPS", "B_UPS", "C_UPS"], now, 7)
    b = rows[1]
    assert b["on_battery"] == 20 and b["no_mains"] == 20 and b["charge_min"] == 80 and round(b["rbt"]) == 40
    weekly = ups.section(rows, 7, False)
    assert "B UPS" in weekly and "ON BATTERY 20 min" in weekly
    assert "charge went down to 80 % on " in weekly and rows[0]["charge_min"] == 99
    assert rows[1]["charge_min_at"] == now - 7 * 86400 + 60 * 3000            # the first minute at its lowest
    assert abs(rows[1]["rbt_change_at"] - (now - 7 * 86400 + 60 * 5000)) <= 3600   # RBT 60 -> 40 at minute 5000
    assert "remaining time changed -33 % on " in weekly and "from 60 to 40 min" in weekly
    assert "A UPS" not in weekly and "1 UPS without change" in weekly and "1 give no data" in weekly
    monthly = ups.section(rows, 30, True)
    assert "A UPS" in monthly and "C UPS         no data".replace("  ", " ")[:5] in monthly


def test_no_data_lines_of_a_silent_device_are_hidden():
    from suai.statuswatch import build_report
    ev = lambda ch, kind: {"channel": ch, "category": "UPS", "label": ch, "kind": kind, "start": 0.0, "end": None,
                           "preexisting": 0, "first_value": "-2", "last_value": "-2"}
    text = build_report([ev("INF_CB_UPS1_COM_ST", "anomaly"), ev("INF_CB_UPS1_UBCL", "nodata"),
                         ev("INF_CB_UPS2_UBCL", "nodata")], now=86400.0, days=7)
    assert "INF_CB_UPS1_COM_ST" in text and "INF_CB_UPS1_UBCL" not in text and "INF_CB_UPS2_UBCL" in text
