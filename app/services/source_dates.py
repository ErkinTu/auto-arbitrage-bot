"""Дата обновления объявления у продавца (задача 99, решение владельца 25.11 и 01.12.2026).

Три даты объявления и откуда они:

- **размещено** — `source_created_at`: mashina `created_at` («Создано» на сайте),
  lalafo `created_time` (переподача у lalafo ставит старому номеру новую дату —
  это их «поднятие»);
- **обновлено продавцом** — `source_updated_at` = max(создано, поднято):
  mashina `upped_at` («Обновлено» на сайте — сверено 01.12.2026 на карточках,
  в ленте API отдельного `updated_at` нет), lalafo `updated_time` (правка или
  модерация; бывает на минуты позже создания);
- **получено нами** — `first_seen_at` (когда объявление впервые попало в базу).

Лента «Свежие» и «обновлено N дн. назад» — по `COALESCE(source_updated_at,
first_seen_at)` (`fresh_key`): без даты источника честнее показать, когда
мы его получили, чем выдумать.

Откуда обновляется `source_updated_at`:
- каждая встреча объявления в обходе (`sync._set_current_fields`);
- mashina: fresh-обход идёт по `created_at`, и поднятые старые объявления он
  не видит до субботнего full-scan — поэтому после каждого fresh-обхода бот
  берёт 1 страницу «последние 100 по `upped_at`» по всем маркам
  (`refresh_mashina_ups`; замер 01.12.2026: 100 поднятий ≈ 3 ч, 69 % — старше суток);
- lalafo: валидатор карточек (`sync.validate_lalafo_listings`) — дата из карточки.

Колонка вне `payload_hash`: она выводится из полей, которые уже в хэше.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import and_, case, func, or_, select, update
from sqlalchemy.orm import Session

from app.models import Listing

logger = logging.getLogger(__name__)

UPS_PAGE_SIZE = 100  # максимум API mashina (200 → 422)


def _aware(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    # В UTC: Postgres хранит момент сам, а SQLite (тесты) отбрасывает смещение.
    return value.astimezone(timezone.utc) if value.tzinfo else value.replace(tzinfo=timezone.utc)


def seller_updated_at(created: datetime | None, upped: datetime | None) -> datetime | None:
    """max(создано, поднято) без NULL; обе пустые — None."""
    dates = [d for d in (_aware(created), _aware(upped)) if d is not None]
    return max(dates) if dates else None


def move_forward(listing: Listing, candidate: datetime | None) -> bool:
    """Сдвинуть `source_updated_at` только вперёд (досверка вне обхода). True — сдвинули."""
    candidate = _aware(candidate)
    if candidate is None:
        return False
    current = _aware(listing.source_updated_at)
    if current is not None and candidate <= current:
        return False
    listing.source_updated_at = candidate
    return True


def fresh_key():
    """Ключ «Свежих»: то же выражение, что в индексе `ix_listing_feed_updated`."""
    return func.coalesce(Listing.source_updated_at, Listing.first_seen_at)


def fresh_value(listing: Listing) -> datetime:
    """Значение `fresh_key` у загруженной строки (курсор ленты, поле API `updated_at`)."""
    return listing.source_updated_at or listing.first_seen_at


# --- mashina: поднятые старые объявления ------------------------------------


@dataclass(slots=True)
class UpsReport:
    requests: int = 0
    seen: int = 0  # объявлений в ответах
    known: int = 0  # из них есть в базе
    updated: int = 0  # дата сдвинулась
    failed: bool = False


def _parse_iso(value: Any) -> datetime | None:
    if not value or not isinstance(value, str):
        return None
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        return None


def refresh_mashina_ups(session: Session, parser, source_id: int, *, pages: int = 1) -> UpsReport:
    """Сдвинуть дату обновления объявлениям mashina, поднятым с прошлого раза.

    Только даты: новые объявления (не из базы) сюда не попадают — их заводит
    обычный обход со всеми событиями. `source_upped_at` тоже обновляется, чтобы
    колонка не противоречила `source_updated_at`. Ошибка запроса не роняет обход.
    """
    report = UpsReport()
    for page in range(1, pages + 1):
        try:
            result = parser.fetch_upped_page(page=page, size=UPS_PAGE_SIZE)
        except Exception:
            logger.exception("mashina ups: page %s failed", page)
            report.failed = True
            break
        report.requests += 1
        by_id: dict[str, dict] = {str(item["id"]): item for item in result.items if item.get("id") is not None}
        report.seen += len(by_id)
        if by_id:
            rows = session.scalars(
                select(Listing).where(Listing.source_id == source_id, Listing.external_id.in_(list(by_id)))
            ).all()
            report.known += len(rows)
            for listing in rows:
                raw = by_id[listing.external_id]
                upped = _parse_iso(raw.get("upped_at"))
                if upped is not None and (
                    listing.source_upped_at is None or _aware(upped) > _aware(listing.source_upped_at)
                ):
                    listing.source_upped_at = _aware(upped)
                if move_forward(listing, seller_updated_at(_parse_iso(raw.get("created_at")), upped)):
                    report.updated += 1
            session.commit()
        if len(result.items) < UPS_PAGE_SIZE:
            break
    return report


# --- бэкфилл ----------------------------------------------------------------


def _greatest_sql():
    """max(source_created_at, source_upped_at) без NULL — переносимо (и SQLite в тестах)."""
    created, upped = Listing.source_created_at, Listing.source_upped_at
    return case(
        (upped.is_(None), created),
        (created.is_(None), upped),
        (upped > created, upped),
        else_=created,
    )


def backfill_source_updated_at(session: Session, *, batch_size: int = 5000, only_missing: bool = True) -> int:
    """Заполнить `source_updated_at` из `source_created_at`/`source_upped_at`.

    Обе колонки обход пишет при каждой встрече с первого дня (с 06.2026), и это
    те же `created_at`/`upped_at` (`created_time`/`updated_time`), что лежат в
    `raw_payloads`, только последние — поэтому читаем их, а не сырые снимки.
    Пачками по id с коммитом: не держим строки `listings` одной долгой
    транзакцией. Идемпотентна. Возвращает число обновлённых строк.
    """
    max_id = session.scalar(select(func.max(Listing.id))) or 0
    total = 0
    start = 0
    while start <= max_id:
        conditions = [
            Listing.id > start,
            Listing.id <= start + batch_size,
            or_(Listing.source_created_at.is_not(None), Listing.source_upped_at.is_not(None)),
        ]
        if only_missing:
            conditions.append(Listing.source_updated_at.is_(None))
        else:
            conditions.append(
                or_(Listing.source_updated_at.is_(None), and_(Listing.source_updated_at < _greatest_sql()))
            )
        result = session.execute(
            update(Listing)
            .where(*conditions)
            .values(source_updated_at=_greatest_sql())
            .execution_options(synchronize_session=False)
        )
        total += result.rowcount or 0
        session.commit()
        start += batch_size
    return total
