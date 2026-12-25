"""Acquisition service: polls the jchv servlet and fills the local circular buffer.

Run:  python3 -m suai.buffer run --channels config/channels.txt --data /var/lib/suai
      python3 -m suai.buffer status --data /var/lib/suai
      python3 -m suai.buffer tail CHANNEL [CHANNEL...] --data /var/lib/suai
"""
import argparse
import logging
import math
import pathlib
import signal
import threading
import time

import numpy as np

from . import jchv
from .store import Store

log = logging.getLogger("suai.buffer")


def load_channels(path):
    names = []
    for line in pathlib.Path(path).read_text().splitlines():
        line = line.split("#", 1)[0].strip()
        if line and line not in names:
            names.append(line)
    if not names:
        raise SystemExit("no channels in %s" % path)
    return names


class MinuteAccumulator:
    """Running min / mean / max / count per channel for the current minute."""

    def __init__(self, n):
        self.n_ch = n
        self.minute = None
        self._reset()

    def _reset(self):
        self.vmin = np.full(self.n_ch, np.inf)
        self.vmax = np.full(self.n_ch, -np.inf)
        self.vsum = np.zeros(self.n_ch)
        self.cnt = np.zeros(self.n_ch, dtype=np.int64)

    def add(self, t, values):
        """Add one sample; returns a finished (minute, min, mean, max, n) tuple when the minute rolls over."""
        done = None
        m = int(t // 60) * 60
        if self.minute is not None and m != self.minute:
            done = self.flush()
        self.minute = m
        ok = np.isfinite(values)
        self.vmin = np.where(ok, np.minimum(self.vmin, values), self.vmin)
        self.vmax = np.where(ok, np.maximum(self.vmax, values), self.vmax)
        self.vsum += np.where(ok, values, 0.0)
        self.cnt += ok
        return done

    def flush(self):
        if self.minute is None or not self.cnt.any():
            self._reset()
            return None
        has = self.cnt > 0
        mean = np.where(has, self.vsum / np.maximum(self.cnt, 1), np.nan)
        out = (self.minute, np.where(has, self.vmin, np.nan), mean, np.where(has, self.vmax, np.nan),
               np.minimum(self.cnt, 65535))
        self._reset()
        return out


def run(args):
    from . import tuning
    tuning.apply_settings(args.data)                # thresholds changed on the Email rules page
    names = load_channels(args.channels)
    extra = []
    if args.rules:                                   # the status watch's channels: read here, given to it, not stored
        from .statuswatch import servlet_channels
        known = set(names)
        extra = [c for c in servlet_channels(args.rules, args.actions) if c not in known]
    polled = names + extra
    store = Store(args.data)
    acc = MinuteAccumulator(len(names))
    stop = {"flag": False}
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: stop.__setitem__("flag", True))

    log.info("polling %d channels from %s every %.1f s (%d more for the status watch, not stored), data in %s, raw kept %d days",
             len(names), args.url, args.period, len(extra), args.data, args.raw_days)
    last_gps, last_text, last_commit, last_prune, last_report = None, {}, time.time(), 0.0, time.time()
    stored = skipped = errors = 0
    backoff = args.period
    reported_missing = False
    next_t = math.ceil(time.time() / args.period) * args.period

    if args.mail:
        from . import mailer
        conf = mailer.load(args.mail)

        def send(subject, body):
            def go():
                try:
                    refused = mailer.send(conf, subject, body)
                    log.warning("mail '%s' %s", subject, "sent" if not refused else "refused: %r" % (refused,))
                except Exception as exc:
                    log.warning("mail '%s' failed: %s", subject, exc)
            threading.Thread(target=go, daemon=True).start()
    else:
        def send(subject, body):
            log.warning("%s (no --mail: not sent)", subject)
    dog = Watchdog(args.url, send)

    while not stop["flag"]:
        delay = next_t - time.time()
        if delay > 0:
            time.sleep(min(delay, 0.5))
            continue
        now = time.time()
        next_t = max(next_t + args.period, math.ceil(now / args.period) * args.period)
        try:
            raw, gps = jchv.fetch(polled, args.url, timeout=args.timeout)
        except Exception as exc:  # network or servlet trouble: keep running, retry with backoff
            errors += 1
            dog.problem(time.time(), "read failed: %s" % exc)
            log.warning("read failed (%s); retrying in %.0f s", exc, backoff)
            next_t = time.time() + backoff
            backoff = min(backoff * 2, 60.0)
            continue
        backoff = args.period
        try:
            jchv.write_latest(now, gps, polled, raw)
        except OSError as exc:
            log.warning("latest reading not shared: %s", exc)
        raw = raw[:len(names)]

        if not reported_missing:
            missing = [n for n, v in zip(names, raw) if v is not None and "NOTEXIST" in v]
            if missing:
                log.warning("%d channels unknown to the servlet: %s", len(missing), " ".join(missing))
            reported_missing = True

        if gps is not None and gps == last_gps:
            skipped += 1  # servlet data not refreshed since the last poll
            dog.problem(now, "it answers, but always with the same data")
        else:
            last_gps = gps
            dog.ok(now, gps)
            values = np.array([jchv.to_float(v) for v in raw])
            store.add_sample(now, gps, names, values)
            for n, v, f in zip(names, raw, values):
                if math.isnan(f) and last_text.get(n) != v:
                    store.add_text(now, n, "" if v is None else v)
                    last_text[n] = v
                elif not math.isnan(f):
                    last_text.pop(n, None)
            done = acc.add(now, values)
            if done:
                store.add_minute(done[0], names, *done[1:])
            stored += 1

        if now - last_commit >= args.commit_every:
            store.commit()
            last_commit = now
        if now - last_prune >= 3600:
            removed = store.prune_raw(args.raw_days, now)
            if removed:
                log.info("pruned raw files: %s", " ".join(removed))
            last_prune = now
        if now - last_report >= 600:
            log.info("last 10 min: %d samples stored, %d unchanged polls skipped, %d read errors", stored, skipped, errors)
            stored = skipped = errors = 0
            last_report = now
            if args.mail and not errors_now(dog):                # mails kept while the network was down: try them again
                threading.Thread(target=_flush, args=(conf,), daemon=True).start()

    done = acc.flush()
    if done:
        store.add_minute(done[0], names, *done[1:])
    store.close()
    log.info("stopped")


STALE = 300.0     # seconds without new data from the servlet before a mail


def gps_utc(gps):
    return time.strftime("%d %b %H:%M:%S UTC", time.gmtime(gps + 315964800 - 18)) if gps else "unknown"


def offline(why):
    """A read failed because SuAI's computer has no network (no route, no name lookup), not because of the servlet."""
    return any(x in why for x in ("name resolution", "No route to host", "Network is unreachable", "Errno 113", "Errno 101",
                                  "Errno -2", "Errno -3"))


def errors_now(dog):
    return dog.offline is not None


def _flush(conf):
    from . import mailer
    try:
        if mailer.pending(conf.get("data", "/var/lib/suai")):
            n = mailer.flush(conf)
            if n:
                log.warning("%d mail(s) kept without network sent late", n)
    except Exception as exc:
        log.warning("mails kept without network not sent: %s", exc)


class Watchdog:
    """Mails once when the servlet has given no new data for STALE seconds (frozen or not answering), once when it
    comes back. `send(subject, body)` does the mailing (in a thread, so the polling is never held up)."""

    def __init__(self, url, send, stale=None, now=None):
        self.url, self.send, self.stale = url, send, stale
        self.fresh = now if now is not None else time.time()
        self.gps = None
        self.down = None                     # time the alert was sent
        self.why = ""
        self.offline = None                  # first read that failed for lack of network, in this loss of data

    def ok(self, now, gps):
        gap = now - self.fresh
        if self.offline is not None:
            if gap >= (STALE if self.stale is None else self.stale) or self.down is not None:
                self.send("[SuAI] SuAI was without network for %.0f min" % (gap / 60),
                          "SuAI could not reach the network from %s to %s UTC (%.0f min): no route to its gateway or no name\n"
                          "lookup, from %s UTC. Its computer ran, but it read no data from the channel servlet %s and\n"
                          "could send no mail: its buffer has a gap over that time, and the alerts that came due meanwhile\n"
                          "follow, marked as late.\n\n"
                          "The channel servlet was not at fault. Check the network path of SuAI's computer (switch, its\n"
                          "power supply and how long that holds in an outage).\n" % (
                              time.strftime("%d %b %H:%M:%S", time.gmtime(self.fresh)), time.strftime("%H:%M:%S", time.gmtime(now)),
                              gap / 60, time.strftime("%H:%M:%S", time.gmtime(self.offline)), self.url))
            self.offline = self.down = None
        if self.down is not None:
            gap = now - self.fresh
            self.send("[SuAI] Channel servlet back", "The channel servlet %s gives new data again (data of %s).\n"
                      "No new data for %.0f min, from %s; SuAI's buffer has a gap over that time.\n" % (
                          self.url, gps_utc(gps), gap / 60, time.strftime("%d %b %H:%M:%S UTC", time.gmtime(self.fresh))))
            self.down = None
        self.fresh, self.gps = now, gps

    def problem(self, now, why):
        self.why = why
        if offline(why):
            self.offline = self.offline or now
        if self.down is None and self.offline is None and now - self.fresh >= (STALE if self.stale is None else self.stale):
            self.down = now
            self.send("[SuAI] Channel servlet frozen: no new data for %.0f min" % ((now - self.fresh) / 60),
                      "The channel servlet %s has given no new data since %s (%s).\n"
                      "Last data it served: %s.\n\n"
                      "Until it moves again SuAI is blind: the status watch judges frozen values and nothing is recorded.\n"
                      "Possible cause: the Tomcat subscriber of the servlet (zcm names: the SUB_BYTES of its zTomcat entry "
                      "no longer grow); restarting Tomcat on that host brings it back. Another mail follows when data moves.\n"
                      % (self.url, time.strftime("%d %b %H:%M:%S UTC", time.gmtime(self.fresh)), why, gps_utc(self.gps)))


def status(args):
    root = pathlib.Path(args.data)
    files = sorted((root / "raw").glob("*.sqlite"))
    size = sum(f.stat().st_size for f in root.rglob("*") if f.is_file())
    print("data dir: %s   size: %.1f MB   raw day files: %d (%s .. %s)" % (
        root, size / 1e6, len(files), files[0].stem if files else "-", files[-1].stem if files else "-"))
    store = Store(root)
    now = time.time()
    names = load_channels(args.channels) if args.channels else []
    t, gps, v = store.read_raw(names, now - 120, now + 1)
    print("raw samples in the last 2 min: %d" % len(t))
    if len(t):
        print("newest sample: %.1f s ago, gps %d" % (now - t[-1], gps[-1]))
        bad = [n for n, x in zip(names, v[-1]) if math.isnan(x)]
        print("channels with a numeric value now: %d / %d" % (len(names) - len(bad), len(names)))
        if bad:
            print("non-numeric now: " + " ".join(bad))
    m = store.read_minutes(names, now - 86400, now + 1)
    print("minute rows in the last 24 h: %d" % len(m["t"]))


def tail(args):
    store = Store(args.data)
    now = time.time()
    t, gps, v = store.read_raw(args.names, now - args.seconds, now + 1)
    print("time_utc gps " + " ".join(args.names))
    for ti, gi, row in zip(t, gps, v):
        print(time.strftime("%H:%M:%S", time.gmtime(ti)), gi, " ".join("%.6g" % x for x in row))


def main():
    p = argparse.ArgumentParser(prog="suai.buffer")
    sub = p.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run")
    r.add_argument("--channels", required=True)
    r.add_argument("--data", required=True)
    r.add_argument("--url", default=jchv.DEFAULT_URL)
    r.add_argument("--period", type=float, default=1.0, help="poll period in seconds")
    r.add_argument("--timeout", type=float, default=8.0)
    r.add_argument("--raw-days", type=int, default=90, help="days of full-rate data to keep")
    r.add_argument("--commit-every", type=float, default=10.0)
    r.add_argument("--rules", help="status rules: their channels are read too and shared with the status watch (not stored)")
    r.add_argument("--actions", default="config/safe_actions.csv")
    r.add_argument("--mail", help="mail configuration: a mail when the servlet gives no new data for 5 min, and when it is back")
    r.set_defaults(func=run)
    s = sub.add_parser("status")
    s.add_argument("--data", required=True)
    s.add_argument("--channels")
    s.set_defaults(func=status)
    t = sub.add_parser("tail")
    t.add_argument("names", nargs="+")
    t.add_argument("--data", required=True)
    t.add_argument("--seconds", type=float, default=15)
    t.set_defaults(func=tail)
    args = p.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    args.func(args)


if __name__ == "__main__":
    main()
