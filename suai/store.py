"""Long circular buffer on local disk.

Two tiers, both SQLite, one row per time step with all channels packed in a blob:
  raw/YYYY-MM-DD.sqlite  every polled sample (float64), one file per UTC day,
                         files older than the retention are deleted (the "circular" part)
  minute.sqlite          per-minute min / mean / max / count (float32), kept long term

Channel lists are versioned ("channel sets") so channels can be added or removed
without rewriting old data.
"""
import datetime as dt
import json
import pathlib
import sqlite3

import numpy as np

UTC = dt.timezone.utc


def _connect(path):
    con = sqlite3.connect(str(path), timeout=30)
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("PRAGMA synchronous=NORMAL")
    return con


def _day(t):
    return dt.datetime.fromtimestamp(t, UTC).strftime("%Y-%m-%d")


class Store:
    def __init__(self, root):
        self.root = pathlib.Path(root)
        (self.root / "raw").mkdir(parents=True, exist_ok=True)
        self._raw = None
        self._raw_day = None
        self._minute = None
        self._set_cache = {}

    # ---------- writing ----------
    def _raw_con(self, day):
        if self._raw_day != day:
            if self._raw is not None:
                self._raw.commit()
                self._raw.close()
            con = _connect(self.root / "raw" / (day + ".sqlite"))
            con.execute("CREATE TABLE IF NOT EXISTS chansets(id INTEGER PRIMARY KEY, names TEXT UNIQUE)")
            con.execute("CREATE TABLE IF NOT EXISTS samples(t REAL PRIMARY KEY, gps INTEGER, set_id INTEGER, vals BLOB)")
            con.execute("CREATE TABLE IF NOT EXISTS texts(t REAL, name TEXT, value TEXT)")
            self._raw, self._raw_day = con, day
            self._set_cache = {k: v for k, v in self._set_cache.items() if k[0] != "raw"}
        return self._raw

    def _minute_con(self):
        if self._minute is None:
            con = _connect(self.root / "minute.sqlite")
            con.execute("CREATE TABLE IF NOT EXISTS chansets(id INTEGER PRIMARY KEY, names TEXT UNIQUE)")
            con.execute("CREATE TABLE IF NOT EXISTS minutes(t INTEGER PRIMARY KEY, set_id INTEGER, "
                        "vmin BLOB, vmean BLOB, vmax BLOB, n BLOB)")
            self._minute = con
        return self._minute

    def _set_id(self, tier, con, names):
        key = (tier, tuple(names))
        if key not in self._set_cache:
            js = json.dumps(list(names))
            con.execute("INSERT OR IGNORE INTO chansets(names) VALUES (?)", (js,))
            self._set_cache[key] = con.execute("SELECT id FROM chansets WHERE names=?", (js,)).fetchone()[0]
        return self._set_cache[key]

    def add_sample(self, t, gps, names, values):
        con = self._raw_con(_day(t))
        sid = self._set_id("raw", con, names)
        con.execute("INSERT OR REPLACE INTO samples VALUES (?,?,?,?)",
                    (t, gps, sid, np.asarray(values, "<f8").tobytes()))

    def add_text(self, t, name, value):
        self._raw_con(_day(t)).execute("INSERT INTO texts VALUES (?,?,?)", (t, name, value))

    def add_minute(self, t_minute, names, vmin, vmean, vmax, n):
        con = self._minute_con()
        sid = self._set_id("minute", con, names)
        con.execute("INSERT OR REPLACE INTO minutes VALUES (?,?,?,?,?,?)",
                    (int(t_minute), sid, np.asarray(vmin, "<f4").tobytes(), np.asarray(vmean, "<f4").tobytes(),
                     np.asarray(vmax, "<f4").tobytes(), np.asarray(n, "<u2").tobytes()))

    def commit(self):
        for con in (self._raw, self._minute):
            if con is not None:
                con.commit()

    def close(self):
        self.commit()
        for con in (self._raw, self._minute):
            if con is not None:
                con.close()
        self._raw = self._minute = self._raw_day = None

    def prune_raw(self, keep_days, now):
        """Delete raw day files older than keep_days. Returns the removed file names."""
        limit = _day(now - keep_days * 86400)
        removed = []
        for f in sorted((self.root / "raw").glob("*.sqlite")):
            if f.stem < limit and f.stem != self._raw_day:
                for g in (f, f.with_name(f.name + "-wal"), f.with_name(f.name + "-shm")):
                    g.unlink(missing_ok=True)
                removed.append(f.name)
        return removed

    # ---------- reading ----------
    def read_raw(self, channels, t0, t1):
        """Raw samples in [t0, t1). Returns (t, gps, values) with values shaped (len(t), len(channels)); NaN where absent."""
        ts, gs, rows = [], [], []
        d = dt.datetime.fromtimestamp(t0, UTC).date()
        last = dt.datetime.fromtimestamp(t1, UTC).date()
        while d <= last:
            f = self.root / "raw" / (d.isoformat() + ".sqlite")
            if f.exists():
                con = sqlite3.connect("file:%s?mode=ro" % f, uri=True, timeout=30)
                try:
                    sets = {i: json.loads(n) for i, n in con.execute("SELECT id, names FROM chansets")}
                    idx = {i: [(k, names.index(c)) for k, c in enumerate(channels) if c in names] for i, names in sets.items()}
                    for t, gps, sid, blob in con.execute(
                            "SELECT t, gps, set_id, vals FROM samples WHERE t>=? AND t<? ORDER BY t", (t0, t1)):
                        v = np.frombuffer(blob, "<f8")
                        row = np.full(len(channels), np.nan)
                        for k, j in idx[sid]:
                            row[k] = v[j]
                        ts.append(t); gs.append(gps if gps is not None else -1); rows.append(row)
                finally:
                    con.close()
            d += dt.timedelta(days=1)
        vals = np.array(rows) if rows else np.empty((0, len(channels)))
        return np.array(ts), np.array(gs, dtype="i8"), vals

    def read_minutes(self, channels, t0, t1):
        """Per-minute statistics in [t0, t1). Returns dict with t, min, mean, max, n arrays."""
        out = {"t": [], "min": [], "mean": [], "max": [], "n": []}
        f = self.root / "minute.sqlite"
        if f.exists():
            con = sqlite3.connect("file:%s?mode=ro" % f, uri=True, timeout=30)
            try:
                sets = {i: json.loads(n) for i, n in con.execute("SELECT id, names FROM chansets")}
                idx = {i: [(k, names.index(c)) for k, c in enumerate(channels) if c in names] for i, names in sets.items()}
                for t, sid, bmin, bmean, bmax, bn in con.execute(
                        "SELECT t, set_id, vmin, vmean, vmax, n FROM minutes WHERE t>=? AND t<? ORDER BY t", (t0, t1)):
                    src = {"min": np.frombuffer(bmin, "<f4"), "mean": np.frombuffer(bmean, "<f4"),
                           "max": np.frombuffer(bmax, "<f4"), "n": np.frombuffer(bn, "<u2")}
                    out["t"].append(t)
                    for key in ("min", "mean", "max", "n"):
                        row = np.full(len(channels), np.nan)
                        for k, j in idx[sid]:
                            row[k] = src[key][j]
                        out[key].append(row)
            finally:
                con.close()
        return {k: (np.array(v) if k == "t" or v else np.empty((0, len(channels)))) for k, v in out.items()}
