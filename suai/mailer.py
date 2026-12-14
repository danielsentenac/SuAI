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


def send(cfg, subject, body):
    import time
    from . import site, siteevents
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
    msg["To"] = cfg["to"]
    msg["Subject"] = subject
    msg["Date"] = formatdate(localtime=False)
    msg["Message-ID"] = make_msgid(domain=cfg["from"].split("@")[-1])
    msg.set_content(body)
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
