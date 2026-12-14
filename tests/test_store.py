import numpy as np
from suai.store import Store
from suai.buffer import MinuteAccumulator


def test_raw_roundtrip_and_channel_set_change(tmp_path):
    s = Store(tmp_path)
    t0 = 1_800_000_000.0
    s.add_sample(t0, 100, ["A", "B"], [1.0, 2.0])
    s.add_sample(t0 + 1, 101, ["A", "B", "C"], [3.0, float("nan"), 5.0])
    s.commit()
    t, gps, v = s.read_raw(["C", "A"], t0 - 1, t0 + 10)
    assert list(gps) == [100, 101]
    assert np.isnan(v[0, 0]) and v[0, 1] == 1.0 and v[1, 0] == 5.0 and v[1, 1] == 3.0
    s.close()


def test_raw_spans_days_and_prunes(tmp_path):
    s = Store(tmp_path)
    t0 = 1_800_000_000.0
    for d in range(4):
        s.add_sample(t0 + d * 86400, d, ["A"], [float(d)])
    s.commit()
    t, _, v = s.read_raw(["A"], t0, t0 + 4 * 86400)
    assert list(v[:, 0]) == [0.0, 1.0, 2.0, 3.0]
    removed = s.prune_raw(2, t0 + 3 * 86400)
    assert len(removed) == 1
    t, _, v = s.read_raw(["A"], t0, t0 + 4 * 86400)
    assert list(v[:, 0]) == [1.0, 2.0, 3.0]
    s.close()


def test_minute_accumulator_and_tier(tmp_path):
    acc = MinuteAccumulator(2)
    base = 1_800_000_000 // 60 * 60
    assert acc.add(base + 1, np.array([1.0, np.nan])) is None
    assert acc.add(base + 2, np.array([3.0, np.nan])) is None
    done = acc.add(base + 61, np.array([10.0, 7.0]))
    minute, vmin, vmean, vmax, n = done
    assert minute == base and vmin[0] == 1.0 and vmean[0] == 2.0 and vmax[0] == 3.0 and n[0] == 2
    assert np.isnan(vmean[1]) and n[1] == 0
    s = Store(tmp_path)
    s.add_minute(minute, ["A", "B"], vmin, vmean, vmax, n)
    s.commit()
    m = s.read_minutes(["A"], base - 60, base + 60)
    assert list(m["t"]) == [base] and m["mean"][0, 0] == 2.0 and m["n"][0, 0] == 2
    s.close()
