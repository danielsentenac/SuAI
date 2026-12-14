#!/usr/bin/env python3
"""Run on a Cascina farm node: extract channels from trend.ffl (1 Hz) as per-minute
min / mean / max and save one compressed .npz per day.

usage: extract_trend.py GPS_START GPS_END OUTDIR CHANNELS_FILE
CHANNELS_FILE lists channel names separated by whitespace, without the "V1:" prefix
(same names as the jchv servlet). Days stored as several shorter trend files are handled.
"""
import os
import sys
import warnings
import numpy as np
from gwpy.timeseries import TimeSeriesDict, TimeSeries

FFL = os.environ.get("SUAI_TREND_FFL", "/path/to/trend.ffl")     # frame-file list of the trend archive


def load_ffl():
    files = []
    for line in open(FFL):
        p = line.split()
        if len(p) >= 3:
            files.append((float(p[1]), float(p[2]), p[0]))
    return files


def read_day(files, chans, start):
    """Second-by-second data for one day, shape (86400, len(chans)), NaN where no file has it.
    files: list of (t0, duration, path) overlapping the day."""
    day = np.full((86400, len(chans)), np.nan)
    errors = []
    groups = {}
    for c in chans:  # read channels of one device together; a failure only slows down that device
        groups.setdefault(c.rsplit("_", 1)[0], []).append(c)
    for t0, dur, path in files:
        s, e = max(start, int(t0)), min(start + 86400, int(t0 + dur))
        if e <= s:
            continue
        data, pieces = {}, []
        for group in groups.values():
            try:
                data.update(TimeSeriesDict.read(path, group, start=s, end=e))
            except Exception:
                for c in group:
                    try:
                        data[c] = TimeSeries.read(path, c, start=s, end=e)
                    except Exception as exc1:
                        # a channel absent from part of the file (rack switched off) fails as a whole:
                        # read it again hour by hour and keep the hours that exist
                        got = 0
                        for a in range(s, e, 3600) if e - s > 3600 else []:
                            b = min(a + 3600, e)
                            try:
                                d = np.asarray(TimeSeries.read(path, c, start=a, end=b).value, "f8")
                            except Exception:
                                continue
                            if d.size == b - a:
                                pieces.append((c, a, d))
                                got += 1
                        errors.append("%s: %s%s" % (c, str(exc1)[:60], " (%d h recovered)" % got if got else ""))
        for c, a, d in pieces:
            day[a - start:a - start + d.size, chans.index(c)] = d
        for k, c in enumerate(chans):
            if c in data:
                d = np.asarray(data[c].value, "f8")
                if abs(data[c].sample_rate.value - 1.0) > 1e-9 or d.size != e - s:
                    errors.append("%s: rate %s size %d" % (c, data[c].sample_rate.value, d.size))
                    continue
                day[s - start:e - start, k] = d
    return day, errors


def day_stats(files, names, start):
    """Per-minute (vmin, vmean, vmax), each shaped (1440, len(names)), and a list of error strings."""
    day, errors = read_day(files, ["V1:" + n for n in names], start)
    m = day.reshape(1440, 60, len(names))
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", RuntimeWarning)  # minutes with no data stay NaN
        return (np.nanmin(m, 1).astype("f4"), np.nanmean(m, 1).astype("f4"), np.nanmax(m, 1).astype("f4"), errors)


def main():
    gps0, gps1, outdir = int(sys.argv[1]), int(sys.argv[2]), sys.argv[3]
    names = open(sys.argv[4]).read().split()
    os.makedirs(outdir, exist_ok=True)
    ffl = load_ffl()
    for start in range(gps0 - gps0 % 86400, gps1, 86400):
        out = os.path.join(outdir, "trend_%d.npz" % start)
        if os.path.exists(out):
            continue
        hits = [(t, d, f) for (t, d, f) in ffl if t < start + 86400 and t + d > start]
        if not hits:
            print(start, "no trend file for this day, skipped", flush=True)
            continue
        vmin, vmean, vmax, errors = day_stats(hits, names, start)
        tmp = out + ".tmp.npz"
        np.savez_compressed(tmp, gps=start + 60 * np.arange(1440), names=np.array(names),
                            vmin=vmin, vmean=vmean, vmax=vmax)
        os.replace(tmp, out)
        print(start, "ok" if not errors else "errors(%d): %s" % (len(errors), "; ".join(errors[:3])), flush=True)


if __name__ == "__main__":
    main()
