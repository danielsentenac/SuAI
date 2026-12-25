"""Send a plain-text report by SMTP, directly to the recipient domain's mail server (no account, no password)."""
import configparser
import smtplib
import ssl
from email.message import EmailMessage
from email.utils import formatdate, make_msgid


def load(path):
    c = configparser.ConfigParser()
    if not c.read(path):
        raise FileNotFoundError(path)
    return c["mail"]


def send(cfg, subject, body, alert=True, to=None):
    """alert: kept in the list of alerts that the weekly and monthly reports show (False for the reports).
    An alert goes to the people registered at its level or below (suai.people, config/alert_levels.csv), once a week or once a day;
    a report goes to everyone registered. to: these addresses only (a confirmation of registration).
    Returns the refused recipients ({} when all accepted, or when nobody was to receive it)."""
    import time
    from . import people, site, siteevents
    data = cfg.get("data", "/var/lib/suai")
    now = time.time()
    level = None
    if to is None and alert:
        level, once = people.level_of(subject)
        if once:
            before = people.first_this_week(data, subject, now, once)
            if before is not None:
                _keep(cfg, alert, subject, "not resent: mailed on %s %s" % (time.strftime("%a %d %b %H:%M UTC", time.gmtime(before)),
                                                                            "today" if once == "day" else "this week"))
                return {}
    rcpt = [to] if isinstance(to, str) else list(to) if to else people.recipients(data, cfg.get("to", ""), level)
    if not rcpt:
        _keep(cfg, alert, subject, "kept: nobody receives %s alerts" % level)
        return {}
    if "MAJOR SITE EVENT" not in body:                            # an alert sent in the days of a general outage says so
        try:
            major = siteevents.report_section(cfg.get("data", "/var/lib/suai"), time.time() - 7 * 86400, time.time())
        except Exception:
            major = ""
        if major:
            body = major + "\n" + body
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
        _keep(cfg, alert, subject, "failed: %s" % str(exc)[:120])
        if level:
            people.forget(data, subject, now, once)                     # not delivered: it may be tried again
        raise
    _keep(cfg, alert, subject, "refused: %r" % (refused,) if refused else "sent" + (" (%s, %d recipients)" % (level, len(rcpt)) if level else ""))
    return refused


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
