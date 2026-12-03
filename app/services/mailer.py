"""Отправка писем (вход по почте, задача 87).

`MAIL_BACKEND`:
  ""        — выключено: вход по почте отвечает 503;
  "console" — письмо пишется в лог вместе с кодом. ТОЛЬКО локальная разработка;
  "smtp"    — отправка через SMTP: подходит любой провайдер (Amazon SES SMTP,
              Postmark, Resend, Unisender, Mailgun) — меняются только переменные.

Отправка синхронная (smtplib) и зовётся фоновой задачей FastAPI: ответ ручки не
ждёт почтовый сервер и по времени ответа не видно, есть ли такой адрес.
"""

from __future__ import annotations

import logging
import smtplib
import ssl
from dataclasses import dataclass
from email.message import EmailMessage
from email.utils import make_msgid

from app.core.config import get_settings

logger = logging.getLogger(__name__)


@dataclass(slots=True)
class Mail:
    to: str
    subject: str
    text: str
    html: str | None = None


def enabled() -> bool:
    settings = get_settings()
    if settings.mail_backend == "console":
        return True
    return settings.mail_backend == "smtp" and bool(settings.smtp_host and settings.mail_from)


def _message(mail: Mail) -> EmailMessage:
    settings = get_settings()
    msg = EmailMessage()
    msg["From"] = settings.mail_from or "no-reply@localhost"
    msg["To"] = mail.to
    msg["Subject"] = mail.subject
    domain = (settings.mail_from.rsplit("@", 1)[-1].strip("> ") if "@" in settings.mail_from else None) or None
    msg["Message-ID"] = make_msgid(domain=domain)
    msg.set_content(mail.text)
    if mail.html:
        msg.add_alternative(mail.html, subtype="html")
    return msg


def send(mail: Mail) -> bool:
    """Отправить; False — не ушло (причина в логе). Исключений наружу не бросает:
    вызывается фоном, ответ человеку уже ушёл."""
    settings = get_settings()
    if settings.mail_backend == "console":
        logger.warning("MAIL_BACKEND=console — письмо НЕ отправлено, текст:\nTo: %s\nSubject: %s\n%s",
                       mail.to, mail.subject, mail.text)
        return True
    if not enabled():
        logger.error("Письмо не отправлено: почта не настроена (MAIL_BACKEND/SMTP_HOST/MAIL_FROM)")
        return False
    msg = _message(mail)
    try:
        if settings.smtp_ssl:
            client: smtplib.SMTP = smtplib.SMTP_SSL(
                settings.smtp_host, settings.smtp_port, timeout=settings.smtp_timeout_seconds,
                context=ssl.create_default_context(),
            )
        else:
            client = smtplib.SMTP(settings.smtp_host, settings.smtp_port, timeout=settings.smtp_timeout_seconds)
        with client:
            if settings.smtp_starttls and not settings.smtp_ssl:
                client.starttls(context=ssl.create_default_context())
            if settings.smtp_username:
                client.login(settings.smtp_username, settings.smtp_password)
            # Получатель — явно: не из заголовков письма (их разбор не должен решать, кому уйдёт код).
            client.send_message(msg, to_addrs=[mail.to])
    except (smtplib.SMTPException, OSError):
        logger.exception("Письмо не отправлено (SMTP %s:%s)", settings.smtp_host, settings.smtp_port)
        return False
    logger.info("Письмо отправлено: %s", mail.subject)
    return True
