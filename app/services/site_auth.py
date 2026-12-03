"""Аккаунт сайта и приложения: роли, сессии, токены.

Роли (решение владельца 09.11.2026), по возрастанию:

  guest       — не вошёл: лента, карточки с оценкой рынка, страница авто;
  user        — вошёл, доступа нет: то же + личное (избранное, способы входа);
  subscriber  — активный доступ, ровно как у пушей бота: член группы, оплата
                или триал. Открывает графики и экраны аналитики;
  admin       — `bot_users.is_superuser`: всё + база пользователей, платежи.

Роль НЕ хранится в сессии — считается на каждом запросе по `bot_users`:
кончилась подписка или сняли флаг админа — действует сразу.

Аккаунт один на все способы входа (задача 87): строка `bot_users`, Telegram — её
`telegram_id`, почта — `user_identities`. Сессия одна на все способы входа (ссылка
из бота, кнопка Telegram, код из письма) — `open_site_session`. В базе только
sha256 токенов; не JWT — сессию надо отзывать мгновенно.

Два клиента — две формы ОДНОЙ сессии (строка `site_sessions`):

  web — один непрозрачный токен в httpOnly-cookie `sk_session`. JavaScript его не
        видит (XSS не украдёт), сервер проверяет его на каждом запросе — пара
        access/refresh браузеру ничего не добавляет. Срок скользящий:
        `SITE_SESSION_TTL_DAYS` с последнего визита.
  app — пара токенов (стандарт OAuth для мобильных): короткий access
        (`SITE_APP_ACCESS_TTL_MINUTES`) в `Authorization: Bearer` и refresh
        (`SITE_APP_REFRESH_TTL_DAYS`), который приложение держит в
        Keychain/Keystore. Refresh — `<id сессии>.<секрет>`, одноразовый: каждое
        обновление выдаёт новый (ротация, «семейство токенов» — см.
        `refresh_app_tokens`); повтор погашенного, когда новый уже в ходу, —
        признак кражи, сессия закрывается.

Админ: сессия обычная, но права админа — только `SITE_ADMIN_FRESH_HOURS` с момента
входа (повторное подтверждение для привилегированных действий). Дальше он видит
сайт как подписчик/пользователь, `/auth/me` отдаёт `reauth_required`.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Literal

from sqlalchemy import delete, or_, select, update
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.models import BotUser, SiteLoginToken, SiteSession
from app.services.events import EVENT_SITE_LOGIN, log_event

logger = logging.getLogger(__name__)

SESSION_COOKIE = "sk_session"
LAST_SEEN_REFRESH = timedelta(minutes=5)

Role = Literal["guest", "user", "subscriber", "admin"]
_RANK: dict[str, int] = {"guest": 0, "user": 1, "subscriber": 2, "admin": 3}
CLIENTS: tuple[str, ...] = ("web", "app")


def role_at_least(role: str, minimum: str) -> bool:
    return _RANK.get(role, 0) >= _RANK[minimum]


class LoginError(Exception):
    """Обмен не состоялся; причина — только в лог."""


class TokenError(Exception):
    """Bearer/refresh не принят. `code` уходит клиенту — по нему приложение решает,
    обновить токен (`token_expired`) или вести на экран входа (остальное)."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _aware(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)


# --- роль ---------------------------------------------------------------------


@dataclass(slots=True)
class Access:
    """Чем открыт доступ подписчика — для экрана профиля."""

    status: str  # member | subscriber | trial | revoked
    active: bool
    expires_at: datetime | None


def access_of(user: BotUser, now: datetime | None = None) -> Access:
    """Активный доступ по данным в базе — те же три источника, что у бота
    (`bot/db.py::decide_access_status`): группа → оплата → триал.

    Членство в группе бот синхронизирует в `access_status='member'` при каждом
    обращении; сайт Telegram не дёргает — берёт последнее известное.
    """
    now = now or _now()
    sub = _aware(user.subscription_expires_at)
    trial = _aware(user.trial_expires_at)
    # 'member' — дефолт колонки: без отметки проверки бот его не подтверждал
    # (путь /start при выключенном гейте), и раздавать по нему доступ нельзя.
    if user.access_status == "member" and user.last_access_check_at is not None:
        return Access("member", True, None)
    if sub is not None and sub > now:
        return Access("subscriber", True, sub)
    if trial is not None and trial > now:
        return Access("trial", True, trial)
    return Access("revoked", False, max(filter(None, [sub, trial]), default=None))


def role_of(user: BotUser | None, now: datetime | None = None, *, admin_fresh: bool = True) -> Role:
    """Роль по аккаунту. `admin_fresh=False` — вход админа старше
    `SITE_ADMIN_FRESH_HOURS`: права админа спят, роль — как у обычного аккаунта."""
    if user is None:
        return "guest"
    if user.is_superuser and admin_fresh:
        return "admin"
    return "subscriber" if access_of(user, now).active else "user"


def admin_is_fresh(session_created_at: datetime | None, now: datetime | None = None) -> bool:
    if session_created_at is None:
        return False
    hours = get_settings().site_admin_fresh_hours
    return (now or _now()) - _aware(session_created_at) < timedelta(hours=hours)


# --- ссылка входа ---------------------------------------------------------------


def issue_login_token(session: Session, telegram_id: int) -> str | None:
    """Ссылка входа для пользователя бота; None — сайт выключен или юзера нет.

    Прежние неиспользованные ссылки гасим: новая просьба почти всегда значит
    «старая потерялась».
    """
    settings = get_settings()
    if not settings.site_url:
        return None
    user = session.scalar(select(BotUser).where(BotUser.telegram_id == telegram_id))
    if user is None:
        return None
    now = _now()
    session.execute(
        update(SiteLoginToken)
        .where(SiteLoginToken.user_id == user.id, SiteLoginToken.used_at.is_(None))
        .values(used_at=now)
    )
    token = secrets.token_urlsafe(32)
    session.add(
        SiteLoginToken(
            user_id=user.id,
            token_hash=_hash(token),
            expires_at=now + timedelta(minutes=settings.site_login_token_ttl_minutes),
        )
    )
    session.commit()
    logger.info("Вход на сайт: выдана ссылка пользователю %s", telegram_id)
    return token


@dataclass(slots=True)
class Viewer:
    """Кто смотрит сайт или приложение. `user` = None у гостя."""

    role: Role
    user: BotUser | None
    session_expires_at: datetime | None = None
    session_id: int | None = None
    client: str = "web"
    # Админ с несвежим входом: права админа спят до повторного входа.
    admin_reauth_required: bool = False


GUEST = Viewer(role="guest", user=None)


@dataclass(slots=True)
class AppTokens:
    """Пара токенов приложения: `access_token` — в `Authorization: Bearer`,
    `refresh_token` — только в `POST /auth/refresh`."""

    access_token: str
    access_expires_at: datetime
    refresh_token: str
    refresh_expires_at: datetime
    token_type: str = "Bearer"


@dataclass(slots=True)
class Opened:
    """Результат входа. У сайта — `cookie_token` (ставится в cookie), у приложения — `tokens`."""

    viewer: Viewer
    cookie_token: str | None = None
    tokens: AppTokens | None = None


def session_ttl(client: str = "web") -> timedelta:
    """Срок сессии без активности: сайт — cookie, приложение — refresh-токен."""
    settings = get_settings()
    if client == "app":
        return timedelta(days=settings.site_app_refresh_ttl_days)
    return timedelta(days=settings.site_session_ttl_days)


def access_ttl() -> timedelta:
    return timedelta(minutes=get_settings().site_app_access_ttl_minutes)


def _max_sessions(client: str) -> int:
    settings = get_settings()
    return max(1, settings.site_app_max_sessions if client == "app" else settings.site_max_sessions)


_BROWSERS = (("Edg/", "Edge"), ("OPR/", "Opera"), ("YaBrowser", "Яндекс Браузер"), ("Firefox/", "Firefox"),
             ("Chrome/", "Chrome"), ("Safari/", "Safari"))
_SYSTEMS = (("iPhone", "iPhone"), ("iPad", "iPad"), ("Android", "Android"), ("Windows", "Windows"),
            ("Mac OS X", "Mac"), ("Linux", "Linux"))


def device_label(user_agent: str | None) -> str | None:
    """«Chrome · Android» из User-Agent — чтобы человек узнал своё устройство в списке."""
    if not user_agent:
        return None
    ua = user_agent[:400]
    if "Telegram" in ua:
        browser = "Telegram"
    elif ua.startswith("SkupkaApp"):
        browser = "Приложение"
    else:
        browser = next((name for key, name in _BROWSERS if key in ua), "Браузер")
    system = next((name for key, name in _SYSTEMS if key in ua), None)
    return f"{browser} · {system}" if system else browser


def _trim_sessions(session: Session, user_id: int, keep_id: int, client: str) -> int:
    """Оставить не больше лимита самых свежих входов ЭТОГО типа клиента (браузеры
    и приложения считаются раздельно: сайт + приложение не выбивают друг друга)."""
    limit = _max_sessions(client)
    rows = session.scalars(
        select(SiteSession)
        .where(SiteSession.user_id == user_id, SiteSession.client == client)
        .order_by(SiteSession.created_at.desc(), SiteSession.id.desc())
    ).all()
    extra = [row for row in rows if row.id != keep_id][limit - 1 :]
    for row in extra:
        session.delete(row)
    return len(extra)


def exchange_login_token(
    session: Session, token: str, *, user_agent: str | None = None, client: str = "web"
) -> Opened:
    if not token:
        raise LoginError("empty token")
    row = session.scalar(select(SiteLoginToken).where(SiteLoginToken.token_hash == _hash(token)))
    if row is None:
        raise LoginError("unknown token")
    now = _now()
    if row.used_at is not None:
        raise LoginError("token already used")
    expires_at = _aware(row.expires_at)
    if expires_at is None or expires_at <= now:
        raise LoginError("token expired")
    claimed = session.execute(
        update(SiteLoginToken)
        .where(SiteLoginToken.id == row.id, SiteLoginToken.used_at.is_(None))
        .values(used_at=now)
    )
    if claimed.rowcount != 1:
        raise LoginError("token claimed concurrently")
    user = session.get(BotUser, row.user_id)
    if user is None:
        raise LoginError("user gone")
    return open_site_session(session, user, user_agent=user_agent, method="link", client=client)


def _new_app_pair(session_id: int, now: datetime) -> tuple[AppTokens, dict]:
    """Новая пара токенов приложения: сами токены и значения колонок для строки сессии.
    Refresh = `<id сессии>.<секрет>`: по id сессия находится и тогда, когда секрет
    уже не текущий (повтор или кража), в базе — sha256 секрета."""
    access, secret = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
    values = {
        "access_hash": _hash(access),
        "access_expires_at": now + access_ttl(),
        "token_hash": _hash(secret),
        "expires_at": now + session_ttl("app"),
    }
    tokens = AppTokens(
        access_token=access,
        access_expires_at=values["access_expires_at"],
        refresh_token=f"{session_id}.{secret}",
        refresh_expires_at=values["expires_at"],
    )
    return tokens, values


def _parse_refresh(refresh_token: str | None) -> tuple[int, str] | None:
    """`<id>.<секрет>` → (id, секрет); старый формат (без точки) и мусор — None."""
    sid, dot, secret = (refresh_token or "").partition(".")
    if not dot or not secret or not sid.isdigit() or len(sid) > 18:
        return None
    return int(sid), secret


def _viewer(user: BotUser, row: SiteSession, now: datetime) -> Viewer:
    fresh = admin_is_fresh(row.created_at or now, now)
    return Viewer(
        role=role_of(user, now, admin_fresh=fresh),
        user=user,
        session_expires_at=_aware(row.expires_at),
        session_id=row.id,
        client=row.client or "web",
        admin_reauth_required=bool(user.is_superuser and not fresh),
    )


def open_site_session(
    session: Session, user: BotUser, *, user_agent: str | None, method: str, client: str = "web"
) -> Opened:
    """Новая сессия — ОДНА функция для всех способов входа (ссылка `/login`, кнопка
    Telegram, код из письма) и обоих клиентов. Коммитит сам."""
    if client not in CLIENTS:
        client = "web"
    now = _now()
    session.execute(
        delete(SiteSession).where(SiteSession.user_id == user.id, SiteSession.expires_at <= now)
    )
    row = SiteSession(
        user_id=user.id,
        # Временное уникальное значение: у приложения refresh содержит id сессии,
        # поэтому хэш ставится после flush.
        token_hash=_hash(secrets.token_urlsafe(32)),
        expires_at=now + session_ttl(client),
        device=device_label(user_agent),
        client=client,
        method=method[:16],
        created_at=now,
    )
    cookie_token: str | None = None
    tokens: AppTokens | None = None
    if client != "app":
        cookie_token = secrets.token_urlsafe(32)
        row.token_hash = _hash(cookie_token)
    session.add(row)
    session.flush()
    if client == "app":
        tokens, values = _new_app_pair(row.id, now)
        for key, value in values.items():
            setattr(row, key, value)
        session.flush()
    closed = _trim_sessions(session, user.id, row.id, client)
    log_event(session, user.id, EVENT_SITE_LOGIN, {"method": method, "client": client})
    session.commit()
    if closed:
        logger.info("Вход: лимит устройств (%s) — закрыто старых сессий: %s", client, closed)
    logger.info("Вход (%s, %s): сессия открыта, user_id=%s", method, client, user.id)
    return Opened(viewer=_viewer(user, row, now), cookie_token=cookie_token, tokens=tokens)


def resolve_viewer(session: Session, raw: str | None) -> Viewer:
    """Кто за cookie сайта. Любое сомнение — гость (не ошибка: гостю сайт открыт).

    Скользящий срок: раз в `LAST_SEEN_REFRESH` отмечаем визит и, если прошла
    половина срока, продлеваем (`session_extended` у Viewer нет — cookie
    переставляет `/auth/me`, см. `api/auth.py`).
    """
    if not raw:
        return GUEST
    row = session.scalar(
        select(SiteSession).where(SiteSession.token_hash == _hash(raw), SiteSession.client == "web")
    )
    if row is None:
        return GUEST
    now = _now()
    expires_at = _aware(row.expires_at)
    if expires_at is None or expires_at <= now:
        session.delete(row)
        session.commit()
        return GUEST
    user = session.get(BotUser, row.user_id)
    if user is None:
        return GUEST
    last_seen = _aware(row.last_seen_at)
    if last_seen is None or now - last_seen > LAST_SEEN_REFRESH:
        row.last_seen_at = now
        ttl = session_ttl("web")
        if expires_at - now < ttl / 2:
            row.expires_at = now + ttl
        session.commit()
    return _viewer(user, row, now)


def resolve_bearer(session: Session, access_token: str) -> Viewer:
    """Кто за `Authorization: Bearer`. В отличие от cookie, неверный токен — НЕ
    гость, а `TokenError`: приложение по коду обновит токен или поведёт на вход."""
    row = session.scalar(select(SiteSession).where(SiteSession.access_hash == _hash(access_token)))
    if row is None:
        raise TokenError("invalid_token")
    now = _now()
    if _aware(row.expires_at) <= now:
        raise TokenError("session_expired")
    if _aware(row.access_expires_at) <= now:
        raise TokenError("token_expired")
    user = session.get(BotUser, row.user_id)
    if user is None:
        raise TokenError("invalid_token")
    last_seen = _aware(row.last_seen_at)
    if row.token_used_at is None:
        # Первый запрос с access нового поколения: ответ ротации дошёл, повтор
        # прошлого refresh с этого момента — кража (`refresh_app_tokens`).
        row.token_used_at = now
        row.last_seen_at = now
        session.commit()
    elif last_seen is None or now - last_seen > LAST_SEEN_REFRESH:
        row.last_seen_at = now
        session.commit()
    return _viewer(user, row, now)


def _kill(session: Session, row: SiteSession, why: str) -> TokenError:
    logger.warning("Refresh-токен: %s — сессия %s закрыта (user_id=%s)", why, row.id, row.user_id)
    session.delete(row)
    session.commit()
    return TokenError("refresh_reused")


def refresh_app_tokens(session: Session, refresh_token: str) -> tuple[AppTokens, Viewer]:
    """Обновить пару токенов приложения (ротация refresh, срок сессии продлевается).

    «Семейство токенов»: refresh = `<id сессии>.<секрет>`, у сессии — текущий секрет,
    прошлый и отметка «текущее поколение уже использовано» (`token_used_at`: запрос с
    новым access или refresh по новому refresh).

    - текущий секрет → ротация условным UPDATE (`WHERE token_hash = текущий`): из двух
      одновременных запросов один получит пару, другой — `refresh_rotated`;
    - прошлый секрет, а новое поколение ещё не использовано → ответ прошлой ротации
      потерялся: ротируем заново (прошлый остаётся тем же прошлым);
    - прошлый секрет при использованном новом поколении или незнакомый секрет живой
      сессии → кто-то держит копию: сессия закрывается, `refresh_reused`;
    - старый формат без точки → `invalid_token` (вход заново).
    """
    parsed = _parse_refresh(refresh_token)
    if parsed is None:
        raise TokenError("invalid_token")
    session_id, secret = parsed
    row = session.get(SiteSession, session_id)
    if row is None or row.client != "app":
        raise TokenError("invalid_token")
    now = _now()
    if _aware(row.expires_at) <= now:
        session.delete(row)
        session.commit()
        raise TokenError("session_expired")
    hashed = _hash(secret)
    current = row.token_hash
    if hmac.compare_digest(hashed, current):
        guard = (SiteSession.token_hash == hashed,)
        prev = hashed
    elif row.prev_token_hash and hmac.compare_digest(hashed, row.prev_token_hash):
        if row.token_used_at is not None:
            raise _kill(session, row, "повтор прошлого при использованном новом")
        guard = (SiteSession.token_hash == current, SiteSession.prev_token_hash == hashed,
                 SiteSession.token_used_at.is_(None))
        prev = hashed
    else:
        raise _kill(session, row, "незнакомый секрет")
    user = session.get(BotUser, row.user_id)
    if user is None:
        raise TokenError("invalid_token")
    tokens, values = _new_app_pair(row.id, now)
    rotated = session.execute(
        update(SiteSession)
        .where(SiteSession.id == row.id, *guard)
        .values(**values, prev_token_hash=prev, rotated_at=now, last_seen_at=now, token_used_at=None)
        .execution_options(synchronize_session=False)
    )
    if rotated.rowcount != 1:
        session.rollback()
        raise TokenError("refresh_rotated")
    session.commit()
    session.refresh(row)
    return tokens, _viewer(user, row, now)


def list_sessions(session: Session, viewer: Viewer) -> list[dict]:
    """Устройства пользователя: новые сверху, текущее помечено."""
    if viewer.user is None:
        return []
    rows = session.scalars(
        select(SiteSession).where(SiteSession.user_id == viewer.user.id, SiteSession.expires_at > _now())
        .order_by(SiteSession.created_at.desc(), SiteSession.id.desc())
    ).all()
    return [
        {
            "id": row.id,
            "device": row.device,
            "client": row.client or "web",
            "method": row.method,
            "created_at": row.created_at,
            "last_seen_at": row.last_seen_at,
            "current": row.id == viewer.session_id,
        }
        for row in rows
    ]


def revoke_user_session(session: Session, viewer: Viewer, session_id: int) -> bool:
    """Закрыть своё устройство по id; чужое — False (как будто его нет)."""
    if viewer.user is None:
        return False
    deleted = session.execute(
        delete(SiteSession).where(SiteSession.id == session_id, SiteSession.user_id == viewer.user.id)
    )
    session.commit()
    return bool(deleted.rowcount)


def revoke_other_sessions(session: Session, viewer: Viewer) -> int:
    if viewer.user is None:
        return 0
    deleted = session.execute(
        delete(SiteSession).where(SiteSession.user_id == viewer.user.id, SiteSession.id != viewer.session_id)
    )
    session.commit()
    return int(deleted.rowcount or 0)


def session_id_for_access(session: Session, access_token: str) -> int | None:
    """Сессия приложения по access — даже истёкшему (для выхода)."""
    return session.scalar(select(SiteSession.id).where(SiteSession.access_hash == _hash(access_token)))


def session_id_for_refresh(session: Session, refresh_token: str) -> int | None:
    """Сессия приложения по refresh (для выхода): текущий или прошлый секрет."""
    parsed = _parse_refresh(refresh_token)
    if parsed is None:
        return None
    session_id, secret = parsed
    hashed = _hash(secret)
    return session.scalar(
        select(SiteSession.id).where(
            SiteSession.id == session_id,
            SiteSession.client == "app",
            or_(SiteSession.token_hash == hashed, SiteSession.prev_token_hash == hashed),
        )
    )


def revoke_session_by_id(session: Session, session_id: int | None) -> None:
    if session_id is None:
        return
    session.execute(delete(SiteSession).where(SiteSession.id == session_id))
    session.commit()


def revoke_session(session: Session, raw: str | None) -> None:
    """Выход сайта: закрыть сессию по cookie."""
    if not raw:
        return
    session.execute(delete(SiteSession).where(SiteSession.token_hash == _hash(raw), SiteSession.client == "web"))
    session.commit()
