import numpy as np

from suai import ventwatch
from suai.store import Store


def test_venting_and_air_fluctuation(tmp_path):
    st = Store(tmp_path)
    names = ventwatch.channels()
    t0 = 1.8e9 - 1.8e9 % 86400
    n = 2 * 1440
    rng = np.random.default_rng(1)
    for k in range(n):
        v = np.zeros(len(names))
        for tower in ventwatch.TOWERS:
            v[names.index(ventwatch.channel(tower, "flow"))] = 0.013 + 0.002 * rng.random()
            v[names.index(ventwatch.channel(tower, "hum"))] = 47 + 0.3 * rng.random()
            v[names.index(ventwatch.channel(tower, "temp"))] = 20.4 + 0.05 * rng.random()
        if 1440 + 100 <= k < 1440 + 400:                       # BS vented 5 h on the third day
            v[names.index("VAC_CB2_TOBS_AIRFLOW")] = 12.0
        if k >= 2 * 1440 - 90:                                         # PR humidity climbs 10 % in the last 1.5 h
            v[names.index("VAC_CB1_TOPR_HUMIDITY")] = 47 + 10 * (k - (2 * 1440 - 90)) / 90
        st.add_minute(t0 + 60 * k, names, v, v, v, np.full(len(names), 60))
    st.commit()
    now = t0 + 60 * n
    items, learned = ventwatch.analyse(st, now)
    kinds = sorted((i["tower"], i["kind"]) for i in items)
    assert kinds == [("BS", "flow"), ("PR", "hum")]
    bs = [i for i in items if i["kind"] == "flow"][0]
    assert bs["start"] == t0 + 60 * (1440 + 100) and not bs["open"] and abs(bs["end"] - bs["start"] - 300 * 60) < 61
    pr = [i for i in items if i["kind"] == "hum"][0]
    assert pr["open"] and pr["peak"] > 6 and learned[("PR", "hum")] == ventwatch.FLOOR["hum"]
    con = ventwatch.open_db(tmp_path)
    new, ended = ventwatch.save(con, items)
    assert len(new) == 2 and not ended
    text = ventwatch.describe(pr)
    assert "PR (Power Recycling): venting air humidity moved" in text and "VAC_CB1_TOPR_HUMIDITY" in text
    assert "MAY" not in "\n".join(ventwatch.section(items, learned, 7)) and "BS   venting" in "\n".join(ventwatch.section(items, learned, 7))
