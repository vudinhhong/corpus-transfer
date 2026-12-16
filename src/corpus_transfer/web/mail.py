"""Outgoing email (invitations) through an SMTP server.

The administrator sets the server in Administration → Server settings. Until then the environment is
used, so existing deployments keep working:

``CT_SMTP_HOST``      server; without it no mail is sent and the page shows the link to pass on
``CT_SMTP_PORT``      default 587 (465 with ``CT_SMTP_SECURITY=ssl``)
``CT_SMTP_SECURITY``  ``starttls`` (default), ``ssl`` or ``none``
``CT_SMTP_USER`` / ``CT_SMTP_PASSWORD``   login, if the server wants one
``CT_SMTP_FROM``      sender address, default ``CT_SMTP_USER``
"""

from __future__ import annotations

import html as _html
import logging
import os
import smtplib
import ssl
import time
from dataclasses import dataclass
from email.message import EmailMessage
from email.utils import formataddr, formatdate, make_msgid

SECURITY = ("starttls", "ssl", "none")
log = logging.getLogger("corpus_transfer.mail")


class MailError(Exception):
    """The message could not be handed to the SMTP server."""


@dataclass
class Config:
    host: str
    port: int = 0
    security: str = "starttls"
    user: str = ""
    password: str = ""
    sender: str = ""
    source: str = "settings"  # settings | environment | gmail
    # Gmail API (OAuth2) instead of SMTP: the server's Google client and the account's refresh token
    client_id: str = ""
    client_secret: str = ""
    refresh_token: str = ""

    @property
    def real_port(self) -> int:
        return self.port or (465 if self.security == "ssl" else 587)


def from_env() -> Config | None:
    host = os.environ.get("CT_SMTP_HOST", "")
    if not host:
        return None
    return Config(host=host, port=int(os.environ.get("CT_SMTP_PORT") or 0),
                  security=os.environ.get("CT_SMTP_SECURITY", "starttls").lower(),
                  user=os.environ.get("CT_SMTP_USER", ""), password=os.environ.get("CT_SMTP_PASSWORD", ""),
                  sender=os.environ.get("CT_SMTP_FROM", ""), source="environment")


def send(cfg: Config, to: str, subject: str, text: str, html: str | None = None, timeout: float = 20,
         sender_name: str = "corpus-transfer", reply_to: str | None = None) -> None:
    how = "Gmail" if cfg.refresh_token else f"SMTP {cfg.host}"
    try:
        _send(cfg, to, subject, text, html, timeout, sender_name, reply_to)
    except MailError as e:
        log.warning("mail to %s through %s failed: %s", to, how, e)
        raise
    log.info("mail to %s sent through %s: %s", to, how, subject)


def _send(cfg: Config, to: str, subject: str, text: str, html: str | None, timeout: float,
          sender_name: str = "corpus-transfer", reply_to: str | None = None) -> None:
    sender = cfg.sender or cfg.user
    if not sender:
        raise MailError("no sender address is set")
    msg = EmailMessage()
    msg["From"] = formataddr((sender_name, sender))
    msg["To"] = to
    if reply_to and reply_to.lower() != sender.lower():
        msg["Reply-To"] = reply_to
    msg["Subject"] = subject
    msg["Date"] = formatdate(usegmt=True)
    msg["Message-ID"] = make_msgid(domain=sender.rsplit("@", 1)[-1])
    msg.set_content(text)
    if html:
        msg.add_alternative(html, subtype="html")
    if cfg.refresh_token:
        from . import google

        try:
            google.gmail_send(cfg.client_id, cfg.client_secret, cfg.refresh_token, msg.as_bytes())
        except google.GoogleError as e:
            raise MailError(f"Gmail refused the message: {e}") from e
        return
    ctx = ssl.create_default_context()
    try:
        if cfg.security == "ssl":
            server: smtplib.SMTP = smtplib.SMTP_SSL(cfg.host, cfg.real_port, timeout=timeout, context=ctx)
        else:
            server = smtplib.SMTP(cfg.host, cfg.real_port, timeout=timeout)
        with server:
            if cfg.security == "starttls":
                server.starttls(context=ctx)
            if cfg.user:
                server.login(cfg.user, cfg.password)
            server.send_message(msg)
    except (OSError, smtplib.SMTPException) as e:
        raise MailError(f"the mail server refused the message: {e}") from e


def invitation(*, inviter: str, inviter_email: str | None, to: str, dataset: str, details: str, note: str,
               link: str, expires: float, site: str) -> tuple[str, str, str]:
    """Subject, plain text and HTML of the mail that invites someone without an account to a dataset.

    Mail filters distrust short messages that are mostly a link, so this one says who sends it,
    what is shared, what the link does and why the reader got it, in both text and HTML.
    """
    host = site.split("://", 1)[-1]
    who = f"{inviter} ({inviter_email})" if inviter_email else inviter
    until = time.strftime("%d %B %Y, %H:%M UTC", time.gmtime(expires))
    subject = f"{inviter} invited you to the dataset “{dataset}” on corpus-transfer"
    reply = (f"To ask {inviter} about it, reply to this message.\n" if inviter_email else "")
    text = (f"Hello,\n\n"
            f"{who} has shared a dataset with you on corpus-transfer ({host}), a service for converting and "
            f"checking annotated text corpora.\n\n"
            f"Dataset: {dataset}\n{details}\n" + (f"Note from the owner: {note}\n" if note else "") +
            f"\nTo open it, set up your account with this personal link. It can be used once and works until "
            f"{until}:\n\n{link}\n\n"
            f"With the account you can view and download the dataset and start conversion runs from it.\n\n"
            f"You received this message because {inviter} entered {to} when sharing the dataset. If you were not "
            f"expecting it, you can ignore it: no account is created unless the link is used.\n{reply}\n"
            f"corpus-transfer · {site}\n")
    e = _html.escape
    rows = "".join(f'<tr><td style="padding:2px 12px 2px 0;color:#64748b">{e(k)}</td><td style="padding:2px 0">{e(v)}</td></tr>'
                   for k, v in [("Dataset", dataset), *[tuple(x.split(": ", 1)) for x in details.splitlines() if ": " in x],
                                *([("Note", note)] if note else [])])
    html = f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><title>{e(subject)}</title></head>
<body style="margin:0;padding:24px;background:#f5f7fb;font-family:Arial,Helvetica,sans-serif;color:#1e293b;font-size:15px;line-height:1.5">
<div style="max-width:560px;margin:0 auto;background:#ffffff;border:1px solid #e2e8f0;border-radius:8px;padding:28px">
<p style="margin:0 0 16px">Hello,</p>
<p style="margin:0 0 16px"><b>{e(who)}</b> has shared a dataset with you on corpus-transfer ({e(host)}),
a service for converting and checking annotated text corpora.</p>
<table style="border-collapse:collapse;margin:0 0 20px;font-size:14px">{rows}</table>
<p style="margin:0 0 20px">To open it, set up your account with this personal link.
It can be used once and works until {e(until)}.</p>
<p style="margin:0 0 20px"><a href="{e(link)}" style="display:inline-block;background:#3056d3;color:#ffffff;text-decoration:none;padding:10px 18px;border-radius:6px;font-weight:bold">Set up my account</a></p>
<p style="margin:0 0 20px;font-size:13px;color:#64748b">If the button does not work, copy this address into your browser:<br>
<a href="{e(link)}" style="color:#3056d3;word-break:break-all">{e(link)}</a></p>
<p style="margin:0 0 16px">With the account you can view and download the dataset and start conversion runs from it.</p>
<p style="margin:0;font-size:13px;color:#64748b">You received this message because {e(inviter)} entered {e(to)} when sharing the dataset.
If you were not expecting it, you can ignore it: no account is created unless the link is used.{(" " + e(reply.strip())) if reply else ""}</p>
</div>
<p style="max-width:560px;margin:12px auto 0;font-size:12px;color:#94a3b8;text-align:center">corpus-transfer · <a href="{e(site)}" style="color:#94a3b8">{e(host)}</a></p>
</body></html>
"""
    return subject, text, html
