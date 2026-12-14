"""Air-leak detector on RGA daily values.

Indicator (how the Jan 2026 NI cryotrap leak was identified): the air peaks (mass 28, 32) rising relative to
water (mass 18). Water falls steadily while a system cleans up, so the ratio alone also rises without a leak;
the detector therefore requires the air peak itself to be up as well.

For one RGA, each day d with clean data:
  baseline = the days in [d - 42, d - 7] (at least 14 of them); while an alarm is on, the baseline is frozen
             to the 42..7 days before the alarm started, so a leak that keeps growing cannot become "normal"
  z_ratio  = (ratio(d) - median) / sigma   for ratio = m28/m18 and m32/m18
  z_peak   = the same for the air peak alone
  the day is "high" if, for mass 28 or 32, z_ratio >= 5 and z_peak >= 3
An alarm starts after 3 consecutive high days and ends after 7 consecutive days that are not high.
sigma is the robust scatter (1.4826 x median absolute deviation), never below 2 % of the median.
"""
import numpy as np

BASE_FROM, BASE_TO, BASE_MIN = 42, 7, 14
Z_RATIO, Z_PEAK = 5.0, 3.0
N_START, N_END = 3, 7
SIGMA_FLOOR = 0.02


def _z(value, base):
    med = np.median(base)
    sig = max(1.4826 * np.median(np.abs(base - med)), SIGMA_FLOOR * abs(med))
    return (value - med) / sig if sig > 0 else 0.0


def detect(days, m28, m32, m18):
    """days: increasing day numbers with clean data; m*: daily medians (same length).

    Returns (rows, alarms): rows = per-day dicts with the z values and the state;
    alarms = list of dicts {start, confirmed, end, peak_z} in day numbers (end None if still on).
    """
    days = np.asarray(days, float)
    air = {28: np.asarray(m28, float), 32: np.asarray(m32, float)}
    w = np.asarray(m18, float)
    in_alarm_day = np.zeros(len(days), bool)  # days excluded from later baselines
    rows, alarms = [], []
    run_high, run_low, current = 0, 0, None
    for i, d in enumerate(days):
        ref = d if current is None else current["start"]
        base = (days >= ref - BASE_FROM) & (days <= ref - BASE_TO) & ~in_alarm_day
        row = {"day": d, "high": False, "alarm": current is not None, "z": {}}
        if base.sum() >= BASE_MIN and w[i] > 0 and np.all(w[base] > 0):
            for mass, y in air.items():
                if not np.isfinite(y[i]) or y[i] <= 0:
                    continue
                zr = _z(y[i] / w[i], y[base] / w[base])
                zp = _z(y[i], y[base])
                row["z"][mass] = (zr, zp)
                if zr >= Z_RATIO and zp >= Z_PEAK:
                    row["high"] = True
        if row["high"]:
            run_high, run_low = run_high + 1, 0
            in_alarm_day[i] = True  # a high day never feeds a baseline
            if current is None and run_high >= N_START:
                current = {"start": days[i - N_START + 1], "confirmed": d, "end": None, "peak_z": 0.0}
                alarms.append(current)
        else:
            run_high, run_low = 0, run_low + 1
            if current is not None:
                in_alarm_day[i] = True  # baseline stays frozen until the alarm ends
                if run_low >= N_END:
                    current["end"] = d
                    current = None
        if current is not None and row["z"]:
            current["peak_z"] = max(current["peak_z"], max(zr for zr, _ in row["z"].values()))
        row["alarm"] = current is not None
        rows.append(row)
    return rows, alarms


# ---------------------------------------------------------------- version 2: trend test
#
# A slowly growing leak (about 1 % per day in Nov 2025) is absorbed by a rolling baseline, so the level test
# above misses it. The trend test looks at the last WINDOW days of one RGA and asks whether an air peak is
# rising steadily while water is not:
#   - robust (Theil-Sen) slope of log(air peak) and of log(air peak / water) over the window
#   - both slopes at least T_MIN times their uncertainty, and the air peak up by at least GROWTH_MIN
#   - water itself is not rising (all masses up together is a gain drift, not an air leak)
#   - the rise is present in both halves of the window (rejects a single step, e.g. a valve or a power cut)
#   - the RGA is usable: readings not stuck, scatter around the trend below SCATTER_MAX
# A day that passes is "high"; an alarm starts after N_START consecutive high days and ends after N_END
# consecutive days that are not high.

WINDOW, WINDOW_MIN = 21, 14
T_MIN, GROWTH_MIN, SCATTER_MAX = 4.0, 0.10, 0.10
FLAT = 1.25


def stuck(m28, m32, m18):
    """True where the RGA gives no real spectrum: a dead filament leaves the same number on every mass, nearly the
    same baseline on all three, or a few digitisation steps (0, 1, 2 times the same small value). Daily medians can fall half-way between two steps."""
    v = np.abs(np.column_stack([np.asarray(x, float) for x in (m28, m32, m18)]))
    q = np.where(v > 0, v, np.inf).min(axis=1)          # smallest non-zero reading of the day
    q = np.where(np.isfinite(q), q, 1.0)                # all zero: stuck
    u = v / (q[:, None] / 2)
    steps = np.all(np.abs(u - np.round(u)) < 0.02, axis=1) & (u.max(axis=1) <= 8.04)
    flat = (v.min(axis=1) > 0) & (v.max(axis=1) < FLAT * v.min(axis=1))   # 28, 32 and 18 alike: only a baseline
    return steps | flat


def _fit(x, ly):
    """Theil-Sen slope of ly(x), its uncertainty and the residual scatter (robust)."""
    i, j = np.triu_indices(len(x), 1)
    slope = np.median((ly[j] - ly[i]) / (x[j] - x[i]))
    res = ly - slope * x
    res -= np.median(res)
    scatter = 1.4826 * np.median(np.abs(res))
    err = max(scatter, 1e-4) / (np.std(x) * np.sqrt(len(x)))
    return slope, err, scatter


def trend_day(x, m_air, m_water, water_slope_before=None):
    """Evaluate one window. Returns dict(high, growth, t_peak, t_ratio, reason).

    water_slope_before: slope of log(water) in the preceding window, if known. If water has turned upward by
    more than half the air slope, the rise is common to all masses (gain drift, warm-up), not an air leak.
    """
    out = {"high": False, "growth": float("nan"), "t_peak": float("nan"), "t_ratio": float("nan"), "reason": ""}
    if len(x) < WINDOW_MIN or np.any(m_air <= 0) or np.any(m_water <= 0):
        out["reason"] = "not enough clean positive data"
        return out
    lp, lr = np.log(m_air), np.log(m_air / m_water)
    sp, ep, scat = _fit(x, lp)
    sr, er, _ = _fit(x, lr)
    sw, ew, _ = _fit(x, np.log(m_water))
    out.update(growth=float(np.exp(sp * (x[-1] - x[0])) - 1), t_peak=float(sp / ep), t_ratio=float(sr / er))
    if scat > SCATTER_MAX:
        out["reason"] = "RGA too unstable"
        return out
    half = x < (x[0] + x[-1]) / 2
    if half.sum() < 5 or (~half).sum() < 5:
        out["reason"] = "window too uneven"
        return out
    steady = _fit(x[half], lp[half])[0] > 0 and _fit(x[~half], lp[~half])[0] > 0
    water_rising = sw / ew >= 2.0  # everything going up together is a gain drift or a warm-up, not an air leak
    if water_slope_before is not None and sw - water_slope_before > 0.5 * sp:
        water_rising = True
    out["high"] = bool(out["t_peak"] >= T_MIN and out["t_ratio"] >= T_MIN and out["growth"] >= GROWTH_MIN
                       and steady and not water_rising)
    return out


def detect_trend(days, m28, m32, m18, m14=None):
    """Same interface as `detect`. Rows carry the per-mass evaluation; alarms carry the largest growth seen.
    m14 (nitrogen, optional, NaN on the days it was not recorded) is judged like 28 and 32."""
    days = np.asarray(days, float)
    air = {28: np.asarray(m28, float), 32: np.asarray(m32, float)}
    if m14 is not None and np.isfinite(np.asarray(m14, float)).any():
        air[14] = np.asarray(m14, float)
    w = np.asarray(m18, float)
    ok = ~stuck(m28, m32, m18)
    rows, alarms = [], []
    run_high, run_low, current = 0, 0, None
    for i, d in enumerate(days):
        sel = ok & (days > d - WINDOW) & (days <= d)
        prev = ok & (days > d - 2 * WINDOW) & (days <= d - WINDOW)
        before = _fit(days[prev], np.log(w[prev]))[0] if prev.sum() >= WINDOW_MIN and np.all(w[prev] > 0) else None
        ev = {}
        for mass, y in (air.items() if ok[i] else ()):
            s = sel & np.isfinite(y)                             # mass 14 may be missing on some days
            ev[mass] = trend_day(days[s], y[s], w[s], before)
        high = any(e["high"] for e in ev.values())
        if high:
            run_high, run_low = run_high + 1, 0
            if current is None and run_high >= N_START:
                current = {"start": days[i - N_START + 1], "confirmed": d, "end": None, "growth": 0.0}
                alarms.append(current)
        else:
            run_high, run_low = 0, run_low + 1
            if current is not None and run_low >= N_END:
                current["end"] = d
                current = None
        if current is not None and high:
            current["growth"] = max(current["growth"], max(e["growth"] for e in ev.values() if e["high"]))
        rows.append({"day": d, "high": high, "alarm": current is not None, "stuck": not ok[i], "ev": ev})
    return rows, alarms
