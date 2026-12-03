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

Защита (решения владельца 03.12.2026, `docs/api/AUTH.md § 4`):
- код 6 цифр, `EMAIL_CODE_TTL_MINUTES`; действуют `EMAIL_ACTIVE_CODES` последних
  неиспользованных кодов адреса (письмо могло задержаться), вход любым гасит все;
- «окно» попыток: `EMAIL_CODE_MAX_ATTEMPTS` неверных догадок на набор активных кодов
  адреса (счётчик — на самом новом коде, атомарный условный UPDATE до сравнения).
  Исчерпали — гаснут все активные коды. Новый код открывает новое окно; если в
  прошлом окне уже были неверные попытки, прежние коды при этом гаснут — так на
  выданный код приходится ≤ 5 догадок, а чужие попытки не запирают владельца;
- письма: повтор не раньше `EMAIL_RESEND_SECONDS`, в сутки ≤ 5 на пару (адрес, IP),
  ≤ 30 на адрес, потолки на IP; у `purpose=link` счётчики отдельные. Всё — по строкам
  `auth_codes` в базе (переживают рестарт, общие для воркеров).
В базе — HMAC кода и IP (ключ выведен из серверного секрета, `_secret_key`) и sha256
ссылки (32 случайных байта — перебирать нечего).
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from functools import lru_cache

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


# Метка вывода ключа: сменить = все коды и хэши IP в `auth_codes` станут чужими
# (коды живут 10 мин, счётчики IP начнутся заново — допустимо при выкате).
_KEY_LABEL = b"auth-code-v1"
_DEV_SECRET = "dev-insecure-auth-code-secret"


@lru_cache(maxsize=4)
def _derive_key(secret: str) -> bytes:
    if not secret:
        logger.warning("LISTING_TOKEN_KEY не задан — хэши кодов входа на ключе разработки (на проде задать!)")
        secret = _DEV_SECRET
    return hmac.new(secret.encode(), _KEY_LABEL, hashlib.sha256).digest()


def _secret_key() -> bytes:
    """Ключ HMAC кодов и IP. Отдельного секрета в env не заводим: выводим из
    `LISTING_TOKEN_KEY` — он обязателен на проде, живёт только на сервере и не меняется
    (см. config). Метка `auth-code-v1` развязывает ключи: по хэшам кодов ничего не
    узнать о ключе токенов объявлений и наоборот."""
    return _derive_key(get_settings().listing_token_key)


def _mac(value: str) -> str:
    return hmac.new(_secret_key(), value.encode(), hashlib.sha256).hexdigest()


def _code_hash(email: str, code: str) -> str:
    return _mac(f"code:{email}:{code}")


def ip_hash(ip: str | None) -> str | None:
    return _mac(f"ip:{ip}") if ip else None


def _plural_minutes(n: int) -> str:
    if n % 10 == 1 and n % 100 != 11:
        return f"{n} минуту"
    if 2 <= n % 10 <= 4 and not 12 <= n % 100 <= 14:
        return f"{n} минуты"
    return f"{n} минут"


def _wait_text(seconds: int) -> str:
    return f"{seconds} с" if seconds < 60 else _plural_minutes((seconds + 59) // 60)


def _too_many(wait: int, text: str) -> EmailLoginError:
    return EmailLoginError("too_many_requests", text, status=429, retry_after=max(1, wait))


def _check_limits(session: Session, email: str, purpose: str, ip: str | None, now: datetime) -> None:
    """429 с `retry_after`, если адрес, пара (адрес, IP) или IP превысили частоту писем.
    Счётчики — свои у каждого `purpose`: привязка почты не съедает лимит входа."""
    s = get_settings()
    own = (AuthCode.purpose == purpose,)
    last = session.scalar(select(func.max(AuthCode.created_at)).where(AuthCode.email == email, *own))
    if last is not None:
        wait = int(s.email_resend_seconds - (now - _aware(last)).total_seconds())
        if wait > 0:
            raise _too_many(wait, f"Новый код можно запросить через {_wait_text(wait)}.")
    hashed_ip = ip_hash(ip)
    day, hour = timedelta(days=1), timedelta(hours=1)
    checks: list[tuple[tuple, timedelta, int]] = [((AuthCode.email == email,), day, s.email_sends_per_day)]
    if hashed_ip:
        checks += [
            ((AuthCode.email == email, AuthCode.ip_hash == hashed_ip), day, s.email_pair_sends_per_day),
            ((AuthCode.ip_hash == hashed_ip,), hour, s.email_ip_sends_per_hour),
            ((AuthCode.ip_hash == hashed_ip,), day, s.email_ip_sends_per_day),
        ]
    for conditions, window, limit in checks:
        count, oldest = session.execute(
            select(func.count(), func.min(AuthCode.created_at)).where(
                *conditions, *own, AuthCode.created_at > now - window
            )
        ).one()
        if count >= limit:
            wait = max(1, int((_aware(oldest) + window - now).total_seconds()))
            raise _too_many(wait, f"Слишком много писем. Попробуйте через {_wait_text(wait)}.")


def _scope(email: str, purpose: str, user_id: int | None) -> tuple:
    """Коды одного «окна»: адрес + цель (+ аккаунт у привязки)."""
    conditions = (AuthCode.email == email, AuthCode.purpose == purpose)
    if purpose == "link":
        conditions += (AuthCode.user_id == (user_id if user_id is not None else -1),)
    return conditions


def _active_codes(session: Session, scope: tuple, now: datetime) -> list[AuthCode]:
    """Действующие коды окна, новые первыми (первый — носитель счётчика попыток)."""
    return list(
        session.scalars(
            select(AuthCode)
            .where(*scope, AuthCode.consumed_at.is_(None), AuthCode.expires_at > now)
            .order_by(AuthCode.created_at.desc(), AuthCode.id.desc())
        )
    )


def _burn(session: Session, scope: tuple, now: datetime, *, keep: list[int] | None = None) -> None:
    query = update(AuthCode).where(*scope, AuthCode.consumed_at.is_(None))
    if keep:
        query = query.where(AuthCode.id.not_in(keep))
    session.execute(query.values(consumed_at=now).execution_options(synchronize_session=False))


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
    _check_limits(session, email, purpose, ip, now)
    # Прежние коды продолжают действовать (письмо могло задержаться): остаются
    # `EMAIL_ACTIVE_CODES - 1` самых свежих. Но если в текущем окне уже были неверные
    # попытки, прежние коды гаснут — иначе новое окно (снова 5 попыток) проверялось бы
    # против кодов, которые уже перебирали.
    scope = _scope(email, purpose, user.id if user is not None else None)
    active = _active_codes(session, scope, now)
    keep = [row.id for row in active[: max(0, s.email_active_codes - 1)]]
    if active and active[0].attempts > 0:
        keep = []
    _burn(session, scope, now, keep=keep)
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


def _consume(session: Session, row: AuthCode, scope: tuple, now: datetime) -> None:
    """Погасить использованный код (условно: второй параллельный вход им не пройдёт)
    и вместе с ним остальные коды окна."""
    taken = session.execute(
        update(AuthCode).where(AuthCode.id == row.id, AuthCode.consumed_at.is_(None)).values(consumed_at=now)
        .execution_options(synchronize_session=False)
    )
    if taken.rowcount != 1:
        session.rollback()
        raise EmailLoginError("code_expired", "Код уже использован. Запросите новый.", status=400)
    _burn(session, scope, now)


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
    """Проверить код против всех действующих кодов окна.

    Попытка засчитывается ДО сравнения условным UPDATE (`attempts < max`) на самом
    новом коде: параллельные запросы не дадут больше `EMAIL_CODE_MAX_ATTEMPTS` догадок —
    лишние получат `too_many_attempts`, даже не дойдя до сравнения.
    """
    email = accounts.normalize_email(raw_email)
    if email is None:
        raise EmailLoginError("invalid_email", "Проверьте адрес почты.", status=422)
    if purpose not in PURPOSES:
        purpose = "login"
    now = _now()
    scope = _scope(email, purpose, user.id if user is not None else None)
    active = _active_codes(session, scope, now)
    if not active:
        raise EmailLoginError("code_expired", "Код устарел или не запрашивался. Запросите новый.")
    max_attempts = get_settings().email_code_max_attempts
    counted = session.execute(
        update(AuthCode)
        .where(AuthCode.id == active[0].id, AuthCode.consumed_at.is_(None), AuthCode.attempts < max_attempts)
        .values(attempts=AuthCode.attempts + 1)
        .returning(AuthCode.attempts)
        .execution_options(synchronize_session=False)
    ).scalar_one_or_none()
    if counted is None:
        # Окно исчерпано параллельными попытками (или код только что погашен входом).
        _burn(session, scope, now)
        session.commit()
        raise EmailLoginError("too_many_attempts", "Попытки закончились. Запросите новый код.", attempts_left=0)
    session.commit()  # попытка учтена до сравнения — и переживёт любой исход ниже
    candidate = _code_hash(email, "".join(ch for ch in (code or "") if ch.isdigit()))
    match = next((row for row in active if hmac.compare_digest(row.code_hash, candidate)), None)
    if match is None:
        left = max(0, max_attempts - counted)
        if left == 0:
            _burn(session, scope, now)
            session.commit()
            raise EmailLoginError("too_many_attempts", "Попытки закончились. Запросите новый код.", attempts_left=0)
        raise EmailLoginError("invalid_code", "Неверный код.", attempts_left=left)
    _consume(session, match, scope, now)
    return _finish(session, email, purpose, user)


def verify_link(session: Session, token: str) -> Verified:
    """Вход по ссылке из письма (только `purpose='login'`): ссылка действует, пока жив
    её код (не погашен входом, исчерпанием попыток или вытеснением новыми кодами)."""
    now = _now()
    row = session.scalar(select(AuthCode).where(AuthCode.link_hash == _sha(token or "")))
    if row is None or row.consumed_at is not None or _aware(row.expires_at) <= now:
        raise EmailLoginError("code_expired", "Ссылка устарела. Запросите новый код.")
    _consume(session, row, _scope(row.email, "login", None), now)
    return _finish(session, row.email, "login", None)
