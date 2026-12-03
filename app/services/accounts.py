"""Аккаунт и способы входа (задача 87): один человек — один аккаунт.

Аккаунт — строка `bot_users`. Способы входа:
  telegram — `bot_users.telegram_id` (бот ищет по нему на каждом апдейте);
  email    — `user_identities(kind='email')`, после подтверждения кодом.

Вход любым способом открывает тот же аккаунт. Привязка второго способа — только из
уже вошедшего аккаунта и только с подтверждением (код из письма / код в боте).

Слияние двух аккаунтов: автоматически — ТОЛЬКО «пустого» (без Telegram, оплат,
триала, фильтров: такой появляется, когда человек сначала вошёл по почте) в
полноценный. Ему нечем конфликтовать: переносим способы входа, личные данные
(`MERGE_HOOKS`, например избранное) и журнал. Два полноценных аккаунта не сливаем
никогда — у обоих могут быть платежи и триал; такой случай — 409 и объяснение.
"""

from __future__ import annotations

import logging
import re
import unicodedata
from collections.abc import Callable
from datetime import datetime, timezone

from sqlalchemy import delete, func, select, update
from sqlalchemy.orm import Session

from app.models import AccessBlock, BotUser, LifetimeSeat, Payment, SiteSession, UserEvent, UserFilter, UserIdentity
from app.services.events import EVENT_ACCOUNT_LINKED, EVENT_ACCOUNT_UNLINKED, log_event

logger = logging.getLogger(__name__)

KIND_EMAIL = "email"
# Локальная часть: без пробелов, `@` и `,;<>"()[]\` (их не бывает в реальных
# адресах, зато ими собирают «два адреса в одном» для SMTP и заголовков); без точки
# в начале/конце и двух точек подряд. Домен — уже в ASCII (IDNA/punycode).
_LOCAL_RE = re.compile(r'^(?!\.)(?!.*\.\.)[^@\s,;<>"()\[\]\\]{1,64}(?<!\.)$')
_DOMAIN_RE = re.compile(
    r"^(?=.{4,253}$)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+(?:[a-z]{2,63}|xn--[a-z0-9-]{1,59})$"
)

ADMIN_LINK_FORBIDDEN = "admin_link_forbidden"
ADMIN_LINK_FORBIDDEN_TEXT = "Telegram администратора нельзя привязать к другому аккаунту."

# Перенос личных данных при слиянии: (session, from_user_id, to_user_id) -> None.
# Модули с данными аккаунта (избранное и т. п.) регистрируют здесь свой перенос.
MERGE_HOOKS: list[Callable[[Session, int, int], None]] = []


class AccountConflict(Exception):
    """Способ входа уже у другого полноценного аккаунта — сливать нельзя.
    `code` уходит клиенту, `message` — человеку."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def _now() -> datetime:
    return datetime.now(timezone.utc)


def normalize_email(raw: str | None) -> str | None:
    """Почта для хранения и поиска: без пробелов по краям, Unicode NFC, домен в
    punycode (IDNA), всё в нижнем регистре. None — не похожа на почту."""
    if not raw:
        return None
    value = unicodedata.normalize("NFC", raw.strip())
    if len(value) > 254 or value.count("@") != 1:
        return None
    local, _, domain = value.partition("@")
    try:
        domain = domain.rstrip(".").encode("idna").decode("ascii").lower()
    except UnicodeError:
        return None
    local = local.lower()
    if not _LOCAL_RE.match(local) or not _DOMAIN_RE.match(domain):
        return None
    value = f"{local}@{domain}"
    return value if len(value) <= 254 else None


def mask_email(email: str) -> str:
    """i***@gmail.com — показать, куда ушло письмо, не раскрывая адрес целиком."""
    local, _, domain = email.partition("@")
    return f"{local[:1]}***@{domain}"


def email_of(session: Session, user_id: int) -> str | None:
    """Почта аккаунта. Одна на аккаунт (`uq_user_identity_user_kind`); порядок — на
    случай старой базы без ограничения: ответ всё равно один и тот же."""
    return session.scalar(
        select(UserIdentity.value)
        .where(UserIdentity.user_id == user_id, UserIdentity.kind == KIND_EMAIL)
        .order_by(UserIdentity.id)
        .limit(1)
    )


def methods_of(session: Session, user: BotUser) -> list[str]:
    methods = ["telegram"] if user.telegram_id is not None else []
    kinds = session.scalars(select(UserIdentity.kind).where(UserIdentity.user_id == user.id)).all()
    return methods + sorted(set(kinds))


def user_by_email(session: Session, email: str) -> BotUser | None:
    return session.scalar(
        select(BotUser)
        .join(UserIdentity, UserIdentity.user_id == BotUser.id)
        .where(UserIdentity.kind == KIND_EMAIL, UserIdentity.value == email)
    )


def create_email_account(session: Session, email: str) -> BotUser:
    """Новый аккаунт по почте (регистрация = первый вход). Без Telegram: `is_active=False`
    («чата нет») — бот и worker такому не пишут; доступа нет (`revoked`). Без commit."""
    now = _now()
    user = BotUser(telegram_id=None, is_active=False, access_status="revoked")
    session.add(user)
    session.flush()
    session.add(UserIdentity(user_id=user.id, kind=KIND_EMAIL, value=email, verified_at=now))
    session.flush()
    logger.info("Новый аккаунт по почте: user_id=%s", user.id)
    return user


def is_bare(session: Session, user: BotUser) -> bool:
    """«Пустой» аккаунт: без Telegram и без всего, что нельзя слить без потерь."""
    if user.telegram_id is not None or user.is_superuser:
        return False
    if user.subscription_expires_at is not None or user.trial_started_at is not None:
        return False
    for model in (Payment, AccessBlock, LifetimeSeat, UserFilter):
        if session.scalar(select(func.count()).select_from(model).where(model.user_id == user.id)):
            return False
    return True


def absorb(session: Session, source: BotUser, target: BotUser) -> None:
    """Слить «пустой» `source` в `target`: способы входа, личные данные, журнал;
    `source` удаляется вместе с его сессиями (каскад). Без commit."""
    if source.id == target.id:
        return
    if not is_bare(session, source):
        raise AccountConflict("account_conflict", "Этот способ входа уже привязан к другому аккаунту.")
    session.execute(update(UserIdentity).where(UserIdentity.user_id == source.id).values(user_id=target.id))
    import app.services.favorites  # noqa: F401 — регистрирует свой перенос в MERGE_HOOKS

    for hook in MERGE_HOOKS:
        hook(session, source.id, target.id)
    session.execute(update(UserEvent).where(UserEvent.user_id == source.id).values(user_id=target.id))
    # Сессии «пустого» закрываем явно (каскад FK есть в Postgres, но не везде включён):
    # вызывающий открывает новую сессию уже на `target`.
    session.execute(delete(SiteSession).where(SiteSession.user_id == source.id))
    session.flush()
    session.delete(source)
    session.flush()
    logger.info("Аккаунт %s слит в %s", source.id, target.id)


def attach_email(session: Session, user: BotUser, email: str) -> BotUser:
    """Привязать подтверждённую почту к вошедшему аккаунту. Без commit.

    Почта ничья — добавляем (прежняя почта аккаунта заменяется). Почта у «пустого»
    аккаунта (входил только по ней) — сливаем его сюда. У полноценного — конфликт.
    Порядок важен для «одна почта на аккаунт» (`uq_user_identity_user_kind`):
    прежняя почта удаляется ДО слияния, иначе перенос дал бы аккаунту две.
    """
    owner = user_by_email(session, email)
    if owner is not None and owner.id == user.id:
        return user
    if owner is not None and not is_bare(session, owner):
        raise AccountConflict("account_conflict", "Этот способ входа уже привязан к другому аккаунту.")
    session.execute(
        delete(UserIdentity).where(UserIdentity.user_id == user.id, UserIdentity.kind == KIND_EMAIL)
    )
    session.flush()
    now = _now()
    if owner is not None:
        merged_id: int | None = owner.id
        absorb(session, owner, user)  # почта переезжает вместе с остальным
        session.execute(
            update(UserIdentity)
            .where(UserIdentity.user_id == user.id, UserIdentity.kind == KIND_EMAIL)
            .values(verified_at=now)
        )
    else:
        merged_id = None
        session.add(UserIdentity(user_id=user.id, kind=KIND_EMAIL, value=email, verified_at=now))
    log_event(session, user.id, EVENT_ACCOUNT_LINKED, {"kind": KIND_EMAIL, "merged_user_id": merged_id})
    session.flush()
    return user


def link_telegram(session: Session, current: BotUser, telegram_user: BotUser) -> BotUser:
    """Подтвердили в боте Telegram из вошедшего аккаунта `current`. Возвращает аккаунт,
    в котором человек остаётся. Без commit.

    Telegram-аккаунт уже есть всегда (бот заводит его на /start) — поэтому «пустой»
    `current` (вошёл по почте) сливается В него: там подписка, триал, фильтры.
    Отказы (409): у Telegram уже своя почта (вышло бы две — решение владельца:
    отказ, не замена), Telegram админа (вход по чужой почте в админский аккаунт).
    """
    if current.id == telegram_user.id:
        return current
    if current.telegram_id is not None:
        raise AccountConflict("telegram_already_linked", "К аккаунту уже привязан другой Telegram.")
    if telegram_user.is_superuser:
        raise AccountConflict(ADMIN_LINK_FORBIDDEN, ADMIN_LINK_FORBIDDEN_TEXT)
    if not is_bare(session, current):
        raise AccountConflict("account_conflict", "Этот Telegram уже привязан к другому аккаунту.")
    existing = email_of(session, telegram_user.id)
    if existing is not None and email_of(session, current.id) is not None:
        raise AccountConflict(
            "email_already_linked",
            f"К этому Telegram уже привязана почта {mask_email(existing)}, сначала отвяжите её в профиле.",
        )
    merged_id = current.id
    absorb(session, current, telegram_user)
    log_event(session, telegram_user.id, EVENT_ACCOUNT_LINKED, {"kind": "telegram", "merged_user_id": merged_id})
    session.flush()
    return telegram_user


def detach_email(session: Session, user: BotUser) -> bool:
    """Отвязать почту. Последний способ входа не отвязываем. Без commit."""
    if user.telegram_id is None:
        raise AccountConflict("last_method", "Это единственный способ входа — сначала подключите Telegram.")
    deleted = session.execute(
        delete(UserIdentity).where(UserIdentity.user_id == user.id, UserIdentity.kind == KIND_EMAIL)
    )
    if deleted.rowcount:
        log_event(session, user.id, EVENT_ACCOUNT_UNLINKED, {"kind": KIND_EMAIL})
    return bool(deleted.rowcount)
