"""Избранное аккаунта (задача 88). Ручки — `api/me_favorites.py`.

Гость: избранное в localStorage браузера (как раньше, до 50). Вошёл: сайт один раз
переносит локальный список (`import_ids`), дальше источник правды — сервер, а
локальная копия — только кэш; выход — сайт чистит её. Приложение работает с сервером
сразу. Лимит — по роли из матрицы доступа (`favorites`): лишнее не отрезается молча,
а возвращается ответом (`LimitReached` / `skipped_limit`).

Гонки: вставка — `INSERT … ON CONFLICT DO NOTHING` (повтор и двойной тап не дают 500),
проверка лимита и вставка — под `pg_advisory_xact_lock` аккаунта (на Postgres;
параллельные добавления не превысят лимит). SQLite (тесты) пишет последовательно сам.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from sqlalchemy import delete, func, literal, select
from sqlalchemy.dialects import postgresql, sqlite
from sqlalchemy.orm import Session

from app.models import Listing, UserFavorite
from app.services import accounts

logger = logging.getLogger(__name__)

# Первый ключ advisory-lock: пространство «избранное» (второй — id аккаунта).
_LOCK_NAMESPACE = 88


class LimitReached(Exception):
    def __init__(self, limit: int) -> None:
        super().__init__(limit)
        self.limit = limit


@dataclass(slots=True)
class Imported:
    added: int
    already: int
    skipped_limit: int
    unknown: int


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _dialect(session: Session) -> str:
    return session.get_bind().dialect.name


def _lock(session: Session, user_id: int) -> None:
    """Сериализовать изменения избранного аккаунта до конца транзакции (Postgres)."""
    if _dialect(session) == "postgresql":
        session.execute(select(func.pg_advisory_xact_lock(literal(_LOCK_NAMESPACE), literal(user_id))))


def _insert_ignore(session: Session, values: list[dict]) -> int:
    """Вставить строки, пропуская уже существующие. Возвращает число вставленных."""
    if not values:
        return 0
    insert = postgresql.insert if _dialect(session) == "postgresql" else sqlite.insert
    stmt = insert(UserFavorite).values(values).on_conflict_do_nothing(index_elements=["user_id", "listing_id"])
    return int(session.execute(stmt).rowcount or 0)


def count(session: Session, user_id: int) -> int:
    return int(session.scalar(select(func.count()).select_from(UserFavorite).where(UserFavorite.user_id == user_id)) or 0)


def ids(session: Session, user_id: int) -> list[int]:
    """id объявлений, новые сверху."""
    return list(
        session.scalars(
            select(UserFavorite.listing_id)
            .where(UserFavorite.user_id == user_id)
            .order_by(UserFavorite.added_at.desc(), UserFavorite.listing_id.desc())
        )
    )


def rows(session: Session, user_id: int) -> list[UserFavorite]:
    return list(
        session.scalars(
            select(UserFavorite)
            .where(UserFavorite.user_id == user_id)
            .order_by(UserFavorite.added_at.desc(), UserFavorite.listing_id.desc())
        )
    )


def add(session: Session, user_id: int, listing_id: int, *, limit: int | None) -> bool:
    """Добавить (идемпотентно). True — добавлено, False — уже было. Коммитит.
    LookupError — нет такого объявления; LimitReached — лимит роли."""
    if session.get(UserFavorite, (user_id, listing_id)) is not None:
        return False
    listing = session.get(Listing, listing_id)
    if listing is None:
        raise LookupError(listing_id)
    _lock(session, user_id)
    exists = session.scalar(
        select(func.count()).select_from(UserFavorite)
        .where(UserFavorite.user_id == user_id, UserFavorite.listing_id == listing_id)
    )
    if exists:
        session.rollback()
        return False
    if limit is not None and count(session, user_id) >= limit:
        session.rollback()
        raise LimitReached(limit)
    added = _insert_ignore(session, [{
        "user_id": user_id, "listing_id": listing_id, "added_at": _now(),
        "price_usd_at_add": listing.current_price_usd,
    }])
    session.commit()
    return added == 1


def remove(session: Session, user_id: int, listing_id: int) -> bool:
    deleted = session.execute(
        delete(UserFavorite).where(UserFavorite.user_id == user_id, UserFavorite.listing_id == listing_id)
    )
    session.commit()
    return bool(deleted.rowcount)


def import_ids(session: Session, user_id: int, listing_ids: list[int], *, limit: int | None) -> Imported:
    """Перенести локальное избранное гостя (новые сверху, как в localStorage). Повтор —
    без дублей; уже лежащие на сервере не трогаем; сверх лимита — `skipped_limit`. Коммитит."""
    ordered = list(dict.fromkeys(listing_ids))
    _lock(session, user_id)
    have = set(ids(session, user_id))
    fresh = [i for i in ordered if i not in have]
    existing = {
        row.id: row.current_price_usd
        for row in session.execute(select(Listing.id, Listing.current_price_usd).where(Listing.id.in_(fresh))).all()
    } if fresh else {}
    known = [i for i in fresh if i in existing]
    room = len(known) if limit is None else max(0, limit - len(have))
    take = known[:room]
    # Порядок локального списка сохраняем через время: первый — самый новый.
    now = _now()
    added = _insert_ignore(session, [
        {
            "user_id": user_id,
            "listing_id": listing_id,
            "added_at": now - timedelta(milliseconds=offset),
            "price_usd_at_add": existing[listing_id],
        }
        for offset, listing_id in enumerate(take)
    ])
    session.commit()
    result = Imported(
        added=added,
        already=len(ordered) - len(fresh) + (len(take) - added),
        skipped_limit=len(known) - len(take),
        unknown=len(fresh) - len(known),
    )
    logger.info("Избранное: импорт user_id=%s %s", user_id, result)
    return result


def _merge(session: Session, from_user_id: int, to_user_id: int) -> None:
    """Слияние аккаунтов (`accounts.absorb`): избранное «пустого» переезжает, дубли — нет.
    Лимит не применяем: у человека ничего не пропадает."""
    have = set(ids(session, to_user_id))
    for row in rows(session, from_user_id):
        if row.listing_id not in have:
            session.add(
                UserFavorite(
                    user_id=to_user_id,
                    listing_id=row.listing_id,
                    added_at=row.added_at,
                    price_usd_at_add=row.price_usd_at_add,
                    notify_drop=row.notify_drop,
                )
            )
    session.execute(delete(UserFavorite).where(UserFavorite.user_id == from_user_id))
    session.flush()


accounts.MERGE_HOOKS.append(_merge)
