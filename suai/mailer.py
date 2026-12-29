"""Send a plain-text report by SMTP, directly to the recipient domain's mail server (no account, no password)."""
import configparser
import errno
import smtplib
import socket
import ssl
from email.message import EmailMessage
from email.utils import formatdate, make_msgid


def load(path):
    c = configparser.ConfigParser()
    if not c.read(path):
        raise FileNotFoundError(path)
    return c["mail"]


def send(cfg, subject, body, alert=True, to=None, held=False):
    """alert: kept in the list of alerts that the weekly and monthly reports show (False for the reports).
    An alert goes to the people registered at its level or below (suai.people, config/alert_levels.csv), once a week or once a day;
    a report goes to everyone registered. to: these addresses only (a confirmation of registration).
    An alert about a place that had another one in the last two hours is kept and mailed with the others of the place
    (suai.pack); held: the mail of alerts kept, sent now whatever was mailed before.
    Returns the refused recipients ({} when all accepted, or when nobody was to receive it, or when the alert is kept)."""
    import time
    from . import people, site, siteevents
    data = cfg.get("data", "/var/lib/suai")
    now = time.time()
    level = None
    if to is None and alert:
        level, once = people.level_of(subject)
        if once and not held:
            before = people.first_this_week(data, subject, now, once)
            if before is not None:
                _keep(cfg, alert, subject, "not resent: mailed on %s %s" % (time.strftime("%a %d %b %H:%M UTC", time.gmtime(before)),
                                                                            "today" if once == "day" else "this week"))
                return {}
    rcpt = [to] if isinstance(to, str) else list(to) if to else people.recipients(data, cfg.get("to", ""), level)
    if not rcpt:
        _keep(cfg, alert, subject, "kept: nobody receives %s alerts" % level)
        return {}
    if level and not held:                                        # one event, one mail: kept with the other alerts of its place
        try:
            from . import pack
            kept = pack.keep(data, subject, body, level, now)
        except Exception:                                         # the packing never loses an alert: mailed as before
            kept = None
        if kept:
            _keep(cfg, alert, subject, "kept: one mail with the other alerts of %s, by %s UTC" % (
                kept[0], time.strftime("%H:%M", time.gmtime(kept[1]))))
            return {}
    if "MAJOR SITE EVENT" not in body:                            # an alert sent in the days of a general outage says so
        try:
            major = siteevents.report_section(cfg.get("data", "/var/lib/suai"), time.time() - 7 * 86400, time.time())
        except Exception:
            major = ""
        if major:
            body = major + "\n" + body
    if level and "IN THE LOGBOOK" not in body:                    # what the logbook says of the units and the place, read now
        try:
            from . import logcross
            said = logcross.live(data, subject, now)
        except Exception:                                         # the logbook being away never holds an alert
            said = ""
        if said:
            body = body.rstrip("\n") + "\n\n" + said
    if level:                                                     # the same behaviour told before, and people's notes
        try:
            from . import recurrence
            again = recurrence.block(data, subject, now)
        except Exception:
            again = ""
        if again and "SEEN BEFORE" not in body:
            body = body.rstrip("\n") + "\n\n" + again
    refs = site.cited(body)
    if refs and "LOGBOOK ENTRIES CITED" not in body:              # every mail gives the address of the entries it names
        body = body.rstrip("\n") + "\n\n" + "\n".join(refs) + "\n"
    msg = EmailMessage()
    msg["From"] = cfg["from"]
    msg["To"] = ", ".join(rcpt)
    msg["Subject"] = subject
    msg["Date"] = formatdate(localtime=False)
    msg["Message-ID"] = make_msgid(domain=cfg["from"].split("@")[-1])
    if level:
        body = body.rstrip("\n") + "\n\n(%s alert. Not mailed again %s. Your level and address: settings page of SuAI.)\n" % (
            level, "today" if once == "day" else "this week")
    msg.set_content(body)
    try:
        refused = _deliver(cfg, msg)
    except Exception as exc:
        if no_network(exc):                                       # SuAI cut from the network: kept, sent when it is back
            queue(data, msg, now)
            _keep(cfg, alert, subject, "queued: no network (%s)" % str(exc)[:80])
            return {}
        _keep(cfg, alert, subject, "failed: %s" % str(exc)[:120])
        if level:
            people.forget(data, subject, now, once)                     # not delivered: it may be tried again
        raise
    _keep(cfg, alert, subject, "refused: %r" % (refused,) if refused else "sent" + (" (%s, %d recipients)" % (level, len(rcpt)) if level else ""))
    flush(cfg)                                                    # the network works: mails kept while it did not follow
    if not held:                                                  # and the alerts kept for a place, when their time has come
        try:
            from . import pack
            pack.flush(cfg)
        except Exception:
            pass
    return refused


# --- mails kept while SuAI has no network --------------------------------------------------------------------------

OUTBOX_DAYS = 3      # a mail kept longer than this is dropped (noted in the alert list)


def no_network(exc):
    """The mail server cannot be reached from here (no name lookup, no route, no answer): SuAI's own network is down."""
    return isinstance(exc, (socket.gaierror, socket.timeout, TimeoutError, ConnectionError, smtplib.SMTPConnectError,
                            smtplib.SMTPServerDisconnected)) or getattr(exc, "errno", None) in (
        errno.ENETUNREACH, errno.EHOSTUNREACH, errno.ENETDOWN)


def _outbox(data):
    import pathlib
    import sqlite3
    pathlib.Path(data).mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(str(pathlib.Path(data) / "outbox.sqlite"), timeout=30, isolation_level=None)
    db.execute("CREATE TABLE IF NOT EXISTS outbox (id INTEGER PRIMARY KEY, t REAL NOT NULL, raw BLOB NOT NULL)")
    return db


def queue(data, msg, t):
    db = _outbox(data)
    db.execute("INSERT INTO outbox (t, raw) VALUES (?, ?)", (t, msg.as_bytes()))
    db.close()


def pending(data):
    """[(time kept, subject)] of the mails waiting for the network."""
    import email
    from email import policy
    db = _outbox(data)
    rows = db.execute("SELECT t, raw FROM outbox ORDER BY id").fetchall()
    db.close()
    return [(t, email.message_from_bytes(raw, policy=policy.default)["Subject"]) for t, raw in rows]


def flush(cfg):
    """Send the mails kept while there was no network, oldest first, each saying when it was due. Taken out of the box
    before sending (two tasks never send the same one); put back if the network fails again. Returns the number sent."""
    import email
    import time
    from email import policy
    data = cfg.get("data", "/var/lib/suai")
    db = _outbox(data)
    db.execute("BEGIN IMMEDIATE")
    rows = db.execute("SELECT id, t, raw FROM outbox ORDER BY id").fetchall()
    db.execute("DELETE FROM outbox")
    db.execute("COMMIT")
    db.close()
    sent, now = 0, time.time()
    for k, (i, t, raw) in enumerate(rows):
        msg = email.message_from_bytes(raw, policy=policy.default)
        subject = str(msg["Subject"])
        if now - t > OUTBOX_DAYS * 86400:
            _keep(cfg, True, subject, "dropped: kept %d days without network" % OUTBOX_DAYS)
            continue
        body = msg.get_content()
        note = "(Sent late: due at %s, kept until SuAI's network came back, %s.)\n\n" % (
            time.strftime("%d %b %H:%M:%S UTC", time.gmtime(t)), time.strftime("%d %b %H:%M UTC", time.gmtime(now)))
        msg.set_content(note + body)
        del msg["Date"]
        msg["Date"] = formatdate(localtime=False)
        try:
            _deliver(cfg, msg)
        except Exception as exc:
            if not no_network(exc):
                _keep(cfg, True, subject, "failed late: %s" % str(exc)[:120])
                continue
            db = _outbox(data)                                    # down again: back in the box, in their order
            db.executemany("INSERT INTO outbox (t, raw) VALUES (?, ?)", [(tt, rr) for _, tt, rr in rows[k:]])
            db.close()
            break
        _keep(cfg, True, subject, "sent late (due %s)" % time.strftime("%d %b %H:%M UTC", time.gmtime(t)))
        sent += 1
    return sent


def _keep(cfg, alert, subject, status):
    if not alert:
        return
    import time
    try:
        from . import alertlog
        alertlog.record(cfg.get("data", "/var/lib/suai"), time.time(), subject, status)
    except Exception:                                             # the list is a convenience: never block an alert
        pass


def _deliver(cfg, msg):
    with smtplib.SMTP(cfg["host"], int(cfg.get("port", "25")), timeout=30) as s:
        s.ehlo()
        if s.has_extn("starttls"):
            # Encrypted but the certificate is not verified, as between mail servers: the EGO server's
            # key is too weak for Python's default checks. Approved by Daniel on 2026-12-11.
            ctx = ssl.create_default_context()
            ctx.check_hostname = False
            ctx.verify_mode = ssl.CERT_NONE
            ctx.set_ciphers("DEFAULT@SECLEVEL=0")
            s.starttls(context=ctx)
            s.ehlo()
        return s.send_message(msg)  # dict of refused recipients; empty when accepted
