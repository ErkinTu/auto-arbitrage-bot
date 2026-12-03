"""Что бот показывал человеку — для кнопок карточек (03.12.2026).

Кнопки карточки («📷 Все фото», «Не то», «Вернуть», меню «не показывать такие»)
несут объявление в `callback_data`, а Telegram отдаёт её от клиента: подделанный
клиент пришлёт чужой токен или номер. Поэтому кнопка работает, только если бот это
объявление этому человеку показывал (`handlers._button_listing`):

* рассылка и превью фильтра — строки `sent_notifications` (пишет `bot/matching.py`);
* витрина `/best` и её первые 3 карточки в `/start` — `bot_shown_listings` (здесь).

Объём: витрина — по 3 карточки на нажатие, с ограничителем частоты; одна строка на
пару «человек + объявление» (повтор обновляет `shown_at`). Старше
`SHOWN_RETENTION_DAYS` чистит worker раз в сутки: кнопка под карточкой трёхмесячной
давности ответит «кнопка устарела» — объявление к тому времени почти всегда снято.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from typing import Iterable

from sqlalchemy import delete, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session

from app.models import BotShownListing, BotUser, SentNotification

logger = logging.getLogger(__name__)

SHOWN_RETENTION_DAYS = 90


def mark_shown(session: Session, telegram_id: int, listing_ids: Iterable[int], *, now: datetime | None = None) -> None:
    """Запомнить показ карточек (upsert по паре). Коммит — на вызывающем."""
    ids = sorted({int(i) for i in listing_ids if i and int(i) > 0})
    if not ids:
        return
    now = now or datetime.now(timezone.utc)
    if session.get_bind().dialect.name == "postgresql":
        stmt = pg_insert(BotShownListing).values(
            [{"telegram_id": telegram_id, "listing_id": i, "shown_at": now} for i in ids]
        )
        session.execute(
            stmt.on_conflict_do_update(index_elements=["telegram_id", "listing_id"], set_={"shown_at": now})
        )
    else:  # тесты (SQLite)
        for listing_id in ids:
            session.merge(BotShownListing(telegram_id=telegram_id, listing_id=listing_id, shown_at=now))


def was_shown_to(session: Session, telegram_id: int, listing_id: int) -> bool:
    """Бот показывал это объявление этому человеку: рассылкой/превью или витриной."""
    if session.get(BotShownListing, (telegram_id, listing_id)) is not None:
        return True
    return (
        session.scalar(
            select(SentNotification.id)
            .join(BotUser, BotUser.id == SentNotification.user_id)
            .where(BotUser.telegram_id == telegram_id, SentNotification.listing_id == listing_id)
            .limit(1)
        )
        is not None
    )


def prune_shown(session: Session, *, days: int = SHOWN_RETENTION_DAYS, now: datetime | None = None) -> int:
    """Удалить показы старше `days` дней; вернуть, сколько удалено. Коммит — на вызывающем."""
    cutoff = (now or datetime.now(timezone.utc)) - timedelta(days=days)
    result = session.execute(delete(BotShownListing).where(BotShownListing.shown_at < cutoff))
    return int(result.rowcount or 0)
