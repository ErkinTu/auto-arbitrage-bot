"""Вход по почте кодом из письма (задача 87). Без паролей: регистрация = первый вход.

Поток:
1. `start` — человек ввёл почту. Шлём письмо: 6-значный код и ссылку с кнопкой
   «Войти» (на случай, когда почта открыта на том же устройстве). Ответ одинаковый,
   есть такой аккаунт или нет, — по ручке нельзя перебрать чужие адреса.
2. `verify_code` — ввёл код → аккаунт (новый, если почта не встречалась) → сессия.
   `verify_link` — то же по ссылке из письма. Ссылка ведёт на страницу сайта с
   кнопкой, а не входит сама: почтовые сканеры (Outlook, антивирусы) открывают
   ссылки заранее и «сожгли» бы одноразовый токен.

`purpose='link'` — тот же код, но из вошедшего аккаунта: подтверждённая почта
привязывается к нему (`accounts.attach_email`).

Защита: код 6 цифр, `EMAIL_CODE_TTL_MINUTES`, `EMAIL_CODE_MAX_ATTEMPTS` попыток,
новое письмо гасит прежний код. Повтор не раньше `EMAIL_RESEND_SECONDS`, потолки
писем в час/сутки на адрес и на IP — по строкам `auth_codes` в базе (переживают
рестарт, общие для воркеров). Перебор: ≤ 5 попыток × ≤ 5 писем в час на адрес =
25 попыток в час из 1 000 000 вариантов. В базе — только sha256 кода, ссылки и IP.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.models import AuthCode, BotUser
from app.services import accounts, mailer

logger = logging.getLogger(__name__)

PURPOSES = ("login", "link")
CODE_LENGTH = 6


class EmailLoginError(Exception):
    """Отказ с понятным клиенту `code` и текстом для человека.

    code: invalid_email | email_disabled | too_many_requests | code_expired |
          invalid_code | too_many_attempts
    """

    def __init__(self, code: str, message: str, *, status: int = 400, retry_after: int | None = None,
                 attempts_left: int | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status
        self.retry_after = retry_after
        self.attempts_left = attempts_left


@dataclass(slots=True)
class Started:
    email: str
    expires_at: datetime
    resend_after: int
    mail: mailer.Mail


@dataclass(slots=True)
class Verified:
    user: BotUser
    is_new: bool


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def _sha(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def _code_hash(email: str, code: str) -> str:
    return _sha(f"{email}:{code}")


def ip_hash(ip: str | None) -> str | None:
    return _sha(f"ip:{ip}") if ip else None


def _plural_minutes(n: int) -> str:
    if n % 10 == 1 and n % 100 != 11:
        return f"{n} минуту"
    if 2 <= n % 10 <= 4 and not 12 <= n % 100 <= 14:
        return f"{n} минуты"
    return f"{n} минут"


def _wait_text(seconds: int) -> str:
    return f"{seconds} с" if seconds < 60 else _plural_minutes((seconds + 59) // 60)


def _check_limits(session: Session, email: str, ip: str | None, now: datetime) -> None:
    """429 с `retry_after`, если адрес или IP превысили частоту писем."""
    s = get_settings()
    last = session.scalar(select(func.max(AuthCode.created_at)).where(AuthCode.email == email))
    if last is not None:
        wait = int(s.email_resend_seconds - (now - _aware(last)).total_seconds())
        if wait > 0:
            raise EmailLoginError(
                "too_many_requests", f"Новый код можно запросить через {_wait_text(wait)}.",
                status=429, retry_after=wait,
            )
    windows = ((timedelta(hours=1), s.email_sends_per_hour, s.email_ip_sends_per_hour),
               (timedelta(days=1), s.email_sends_per_day, s.email_ip_sends_per_day))
    hashed_ip = ip_hash(ip)
    for window, per_email, per_ip in windows:
        since = now - window
        checks = [(AuthCode.email == email, per_email)]
        if hashed_ip:
            checks.append((AuthCode.ip_hash == hashed_ip, per_ip))
        for condition, limit in checks:
            count, oldest = session.execute(
                select(func.count(), func.min(AuthCode.created_at)).where(condition, AuthCode.created_at > since)
            ).one()
            if count >= limit:
                wait = max(1, int((_aware(oldest) + window - now).total_seconds()))
                raise EmailLoginError(
                    "too_many_requests", f"Слишком много писем. Попробуйте через {_wait_text(wait)}.",
                    status=429, retry_after=wait,
                )


def _mail(email: str, code: str, link_token: str | None, ttl_minutes: int, purpose: str) -> mailer.Mail:
    site = get_settings().site_url.rstrip("/")
    action = "входа в SKUPKA" if purpose == "login" else "подтверждения почты в SKUPKA"
    lines = [
        f"Код для {action}: {code}",
        "",
        f"Код действует {_plural_minutes(ttl_minutes)}. Никому его не сообщайте — сотрудники SKUPKA его не спрашивают.",
    ]
    link = f"{site}/login/email?t={link_token}" if link_token and site else None
    if link:
        lines += ["", f"Или откройте ссылку и нажмите «Войти»: {link}"]
    lines += ["", "Если вы не запрашивали код — просто удалите это письмо."]
    button = (
        f'<p><a href="{link}" style="display:inline-block;padding:12px 20px;background:#111;color:#fff;'
        f'border-radius:10px;text-decoration:none">Войти</a></p>' if link else ""
    )
    html = (
        f'<div style="font-family:-apple-system,Segoe UI,Roboto,sans-serif;font-size:16px;color:#111">'
        f"<p>Код для {action}:</p>"
        f'<p style="font-size:32px;font-weight:700;letter-spacing:6px;margin:8px 0">{code}</p>'
        f"<p>Код действует {_plural_minutes(ttl_minutes)}. Никому его не сообщайте.</p>{button}"
        f'<p style="color:#666;font-size:13px">Если вы не запрашивали код — просто удалите это письмо.</p></div>'
    )
    return mailer.Mail(to=email, subject=f"{code} — код {action}", text="\n".join(lines), html=html)


def start(session: Session, raw_email: str, *, purpose: str = "login", ip: str | None = None,
          user: BotUser | None = None) -> Started:
    """Завести код и подготовить письмо (отправляет вызывающий — фоном). Коммитит."""
    if not mailer.enabled():
        raise EmailLoginError("email_disabled", "Вход по почте сейчас недоступен.", status=503)
    if purpose not in PURPOSES:
        purpose = "login"
    email = accounts.normalize_email(raw_email)
    if email is None:
        raise EmailLoginError("invalid_email", "Проверьте адрес почты.", status=422)
    s = get_settings()
    now = _now()
    _check_limits(session, email, ip, now)
    # Новое письмо гасит прежние коды этого адреса: действует только последний.
    session.execute(
        update(AuthCode)
        .where(AuthCode.email == email, AuthCode.purpose == purpose, AuthCode.consumed_at.is_(None))
        .values(consumed_at=now)
    )
    code = f"{secrets.randbelow(10 ** CODE_LENGTH):0{CODE_LENGTH}d}"
    link_token = secrets.token_urlsafe(32) if purpose == "login" else None
    expires_at = now + timedelta(minutes=s.email_code_ttl_minutes)
    session.add(
        AuthCode(
            email=email,
            purpose=purpose,
            user_id=user.id if user is not None else None,
            code_hash=_code_hash(email, code),
            link_hash=_sha(link_token) if link_token else None,
            ip_hash=ip_hash(ip),
            created_at=now,
            expires_at=expires_at,
        )
    )
    session.commit()
    logger.info("Вход по почте: код заведён (%s, %s)", purpose, accounts.mask_email(email))
    return Started(
        email=email,
        expires_at=expires_at,
        resend_after=s.email_resend_seconds,
        mail=_mail(email, code, link_token, s.email_code_ttl_minutes, purpose),
    )


def _active_code(session: Session, email: str, purpose: str, user: BotUser | None, now: datetime) -> AuthCode | None:
    query = select(AuthCode).where(
        AuthCode.email == email,
        AuthCode.purpose == purpose,
        AuthCode.consumed_at.is_(None),
        AuthCode.expires_at > now,
    )
    if purpose == "link":
        query = query.where(AuthCode.user_id == (user.id if user else -1))
    return session.scalar(query.order_by(AuthCode.created_at.desc()).limit(1))


def _consume(session: Session, row: AuthCode, now: datetime) -> None:
    taken = session.execute(
        update(AuthCode).where(AuthCode.id == row.id, AuthCode.consumed_at.is_(None)).values(consumed_at=now)
    )
    if taken.rowcount != 1:
        session.rollback()
        raise EmailLoginError("code_expired", "Код уже использован. Запросите новый.", status=400)


def _finish(session: Session, email: str, purpose: str, user: BotUser | None) -> Verified:
    """Код подтверждён: найти/завести аккаунт или привязать почту. Коммитит."""
    if purpose == "link":
        assert user is not None
        try:
            account = accounts.attach_email(session, user, email)
        except accounts.AccountConflict:
            session.rollback()
            raise
        session.commit()
        return Verified(user=account, is_new=False)
    account = accounts.user_by_email(session, email)
    is_new = account is None
    if account is None:
        account = accounts.create_email_account(session, email)
    session.commit()
    return Verified(user=account, is_new=is_new)


def verify_code(session: Session, raw_email: str, code: str, *, purpose: str = "login",
                user: BotUser | None = None) -> Verified:
    email = accounts.normalize_email(raw_email)
    if email is None:
        raise EmailLoginError("invalid_email", "Проверьте адрес почты.", status=422)
    if purpose not in PURPOSES:
        purpose = "login"
    now = _now()
    row = _active_code(session, email, purpose, user, now)
    if row is None:
        raise EmailLoginError("code_expired", "Код устарел или не запрашивался. Запросите новый.")
    max_attempts = get_settings().email_code_max_attempts
    candidate = "".join(ch for ch in (code or "") if ch.isdigit())
    if not hmac.compare_digest(row.code_hash, _code_hash(email, candidate)):
        row.attempts += 1
        left = max(0, max_attempts - row.attempts)
        if left == 0:
            row.consumed_at = now
        session.commit()
        if left == 0:
            raise EmailLoginError("too_many_attempts", "Попытки закончились. Запросите новый код.", attempts_left=0)
        raise EmailLoginError("invalid_code", "Неверный код.", attempts_left=left)
    _consume(session, row, now)
    return _finish(session, email, purpose, user)


def verify_link(session: Session, token: str) -> Verified:
    """Вход по ссылке из письма (только `purpose='login'`)."""
    now = _now()
    row = session.scalar(select(AuthCode).where(AuthCode.link_hash == _sha(token or "")))
    if row is None or row.consumed_at is not None or _aware(row.expires_at) <= now:
        raise EmailLoginError("code_expired", "Ссылка устарела. Запросите новый код.")
    _consume(session, row, now)
    return _finish(session, row.email, "login", None)
