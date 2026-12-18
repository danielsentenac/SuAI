"""Channels that cycle by design, learned from their curve: a chiller with little load starts its compressor when its
water reaches the top of its band and stops at the bottom, a sawtooth of some 20 min (MCB chiller, 18 Dec 2026:
12.8 -> 16.8 °C every 19 min). Judged reading by reading, each top crosses a limit put near it (the DMS has 16 °C)
and opens an event every cycle. So such a channel is judged on its mean over one cycle; a reading beyond the tops
(or bottoms) the cycle usually reaches is judged as it is: the compressor did not start (or did not stop).

learn() finds the cycle in the minute store of the last days: its period (autocorrelation of the minute means), its
usual top (90th percentile of the highest minute of each cycle) and bottom (10th percentile of the lowest)."""
import collections

import numpy as np

CATEGORIES = ("Chilled water",)
MARGIN = 1.0          # beyond the usual top or bottom by this much: no longer the cycle
MIN_PERIOD = 5        # min
MAX_PERIOD = 180      # min
DAYS = 3              # learned from the last days


def learn(t, mean, lo, hi):
    """{period (s), top, bottom} of a cycling minute series, or None when it does not cycle. t: minute times (s)."""
    t, mean, lo, hi = (np.asarray(a, float) for a in (t, mean, lo, hi))
    ok = np.isfinite(mean)
    if ok.sum() < 3 * MIN_PERIOD * 4:
        return None
    x = np.interp(np.arange(len(mean)), np.where(ok)[0], mean[ok])          # short holes bridged
    x = x - np.convolve(x, np.ones(MAX_PERIOD) / MAX_PERIOD, mode="same")    # slow drift out
    x = x[MAX_PERIOD // 2: len(x) - MAX_PERIOD // 2] if len(x) > 2 * MAX_PERIOD else x - x.mean()
    if len(x) < 4 * MIN_PERIOD or not np.std(x):
        return None
    ac = np.correlate(x, x, "full")[len(x) - 1:] / (np.var(x) * np.arange(len(x), 0, -1))
    lags = np.arange(MIN_PERIOD, min(MAX_PERIOD, len(x) // 3))
    if not len(lags):
        return None
    k = lags[np.argmax(ac[lags])]
    if ac[k] < 0.5:                                                          # no clear cycle
        return None
    n = len(mean) // k
    tops = [np.nanmax(hi[i * k:(i + 1) * k]) for i in range(n) if np.isfinite(hi[i * k:(i + 1) * k]).any()]
    bottoms = [np.nanmin(lo[i * k:(i + 1) * k]) for i in range(n) if np.isfinite(lo[i * k:(i + 1) * k]).any()]
    if len(tops) < 3:
        return None
    return {"period": float(k * 60), "top": float(np.percentile(tops, 90)), "bottom": float(np.percentile(bottoms, 10))}


def learn_all(store, channels, now, days=DAYS):
    """{channel: learned cycle} for the channels that cycle, from the minute store."""
    if not channels:
        return {}
    m = store.read_minutes(list(channels), now - days * 86400, now)
    out = {}
    for k, c in enumerate(channels):
        if len(m["t"]):
            cyc = learn(m["t"], m["mean"][:, k], m["min"][:, k], m["max"][:, k])
            if cyc:
                out[c] = cyc
    return out


class Smoother:
    """The reading of a cycling channel as the watch judges it: the mean over its last cycle, unless the reading is
    beyond the usual top or bottom by MARGIN (then the reading itself)."""

    def __init__(self):
        self.cycles, self.seen = {}, collections.defaultdict(collections.deque)

    def value(self, channel, t, raw):
        cyc = self.cycles.get(channel)
        try:
            v = float(raw)
        except (TypeError, ValueError):
            return raw                                                       # no data: as it is
        if not cyc or v != v:
            return raw
        q = self.seen[channel]
        q.append((t, v))
        while q and q[0][0] < t - cyc["period"]:
            q.popleft()
        if v > cyc["top"] + MARGIN or v < cyc["bottom"] - MARGIN:
            return raw                                                       # out of its cycle
        if t - q[0][0] < 0.8 * cyc["period"]:                              # not a whole cycle seen yet (a restart):
            return "%.3f" % ((cyc["top"] + cyc["bottom"]) / 2)               # inside its usual band, so as usual
        return "%.3f" % (sum(x for _, x in q) / len(q))
