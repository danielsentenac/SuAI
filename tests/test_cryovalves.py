import numpy as np

from suai import cryovalves
from suai.store import Store


def test_learns_how_a_valve_moves_and_calls_it_blocked(tmp_path):
    st = Store(tmp_path)
    names = cryovalves.VALVES
    day0, days = 20000, 4
    for k in range(days * 1440):
        d, minute = divmod(k, 1440)
        v = np.full(len(names), 40.0)
        if (minute // 120) % 2 == 0:                     # every valve moves 2 h, stays still 2 h...
            v[:] = 40 + 15 * np.sin(minute / 3.0)
        if d >= 2:
            v[0] = 33.3                                  # ...but WE CV01 is frozen from the third day
        st.add_minute((day0 * 1440 + k) * 60.0, names, v, v, v, np.full(len(names), 60))
    st.commit()
    db = cryovalves.open_db(tmp_path)
    assert cryovalves.judge(db, day0 * 86400.0)[0]["days"] == 0
    cryovalves.learn_day(db, st, day0)
    r = cryovalves.judge(db, (day0 + 1) * 86400.0)
    assert r[0]["limit"] == cryovalves.MIN_STILL and not r[0]["blocked"]   # one day known: it can be judged from now on
    assert 0.4 < r[1]["moving"] < 0.6 and abs(r[1]["longest"] - 7200) <= 120   # still 2 h at a time
    for day in range(day0 + 1, day0 + days):
        cryovalves.learn_day(db, st, day)
    r = cryovalves.judge(db, (day0 + days) * 86400.0)
    assert r[0]["blocked"] and r[0]["still"] > 1.5 * 86400 and not r[1]["blocked"]
    text = "\n".join(cryovalves.section(r))
    assert "LN2WE_CV01   MAY BE BLOCKED: not moved for" in text and "LN2NE_CV01" in text and "MAY BE" not in text.split("LN2NE_CV01")[1].split("\n")[0]
