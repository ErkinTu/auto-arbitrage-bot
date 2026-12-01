"""Общий проход «разметка по спискам API mashina» (топливо, привод, растаможка).

В ленте mashina этих полей нет, но API списков по ним фильтрует: берём
страницы объявлений одного значения атрибута и проставляем его тем, чей id в
них попал (`fuel_labeling.py`, `drive_labeling.py`, `customs_labeling.py`).

**Предохранитель «API проигнорировал фильтр»** (ревью задачи 86, 01.12.2026).
Непонятный фильтр API mashina молча игнорирует и отдаёт всю ленту (замер:
`{"is_customs_cleared": {"eq": true}}` → 54 324 = весь парк). Переименуй
mashina атрибут или формат — каждое значение пришло бы «всем парком», и
проход разметил бы ВСЕ объявления последним значением (растаможка — всем
`not_cleared`), а синк такое уже не исправит. Поэтому сначала берём первые
страницы всех значений, сверяем их `total` с числом активных объявлений
mashina в базе и только потом пишем:
- одно значение ≥ 90 % парка — отказ (самое частое честное: бензин ~63 %,
  передний привод ~52 %, растаможен ~53 %);
- сумма по значениям > 150 % парка — отказ (при проигнорированном фильтре
  сумма — не меньше двух парков; честная — не больше одного, а запас на то,
  что база отстаёт от сайта или числит снятые активными).
Отказ — без единой записи по этому атрибуту, warning в лог и
`report.rejected = True`. Парк меньше `GUARD_MIN_PARK` (пустая/учебная база)
сравнивать не с чем — проверка пропускается. `total` нет в ответе — это
значение в сверке не участвует.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Sequence
from typing import Any

from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from app.models import Listing
from app.parsers.base import FetchPage

logger = logging.getLogger(__name__)

PAGE_SIZE = 100  # максимум API mashina (200 → 422)
MAX_PAGES_PER_VALUE = 1000  # предохранитель полного режима: не крутимся бесконечно
GUARD_SINGLE_SHARE = 0.9
GUARD_SUM_SHARE = 1.5
GUARD_MIN_PARK = 1000


def active_park(session: Session, source_id: int) -> int:
    """Активные объявления источника в базе — с ними сверяются `total` списков."""
    count = session.scalar(
        select(func.count()).select_from(Listing).where(Listing.source_id == source_id, Listing.is_active.is_(True))
    )
    return int(count or 0)


def filter_ignored(session: Session, source_id: int, attribute: str, totals: dict[str, int | None]) -> bool:
    """True — по `total` похоже, что API отдал ленту без фильтра (см. модуль)."""
    park = active_park(session, source_id)
    session.commit()  # не держим транзакцию чтения через следующий HTTP-запрос
    if park < GUARD_MIN_PARK:
        return False
    known = {name: total for name, total in totals.items() if total is not None}
    if not known:
        return False
    worst = max(known.values())
    total_sum = sum(known.values())
    if worst >= GUARD_SINGLE_SHARE * park or total_sum > GUARD_SUM_SHARE * park:
        logger.warning(
            "mashina %s labeling rejected: API seems to ignore the filter (totals=%s, active park=%s); nothing written",
            attribute,
            known,
            park,
        )
        return True
    return False


def label_by_lists(
    session: Session,
    source_id: int,
    *,
    attribute: str,
    column,
    values: Sequence[tuple[Any, str, str]],
    fetch: Callable[[Any, int], FetchPage],
    max_pages: int | None,
    report,
) -> None:
    """Размечает `column` по спискам API; результат — в `report`.

    `values` — (значение фильтра API, что пишем в колонку, имя для `report.failed`).
    `fetch(value, page)` — страница списка. `report` — с полями `requests`,
    `seen`, `updated`, `failed` (список), `rejected`.

    Коммит после каждой страницы: транзакция не переживает HTTP-запрос (иначе
    держит строки `listings`, и DDL при выкатке встаёт за ней — 21.10.2026).
    Ошибка запроса прерывает только своё значение.
    """
    limit = MAX_PAGES_PER_VALUE if max_pages is None else max_pages
    if limit < 1:
        return
    first: dict[Any, FetchPage] = {}
    for api_value, _stored, name in values:
        try:
            first[api_value] = fetch(api_value, 1)
        except Exception:
            logger.exception("mashina %s labeling: %s page 1 failed", attribute, name)
            report.failed.append(name)
            continue
        report.requests += 1
    if not first:
        return
    totals = {name: first[api_value].total for api_value, _stored, name in values if api_value in first}
    if filter_ignored(session, source_id, attribute, totals):
        report.rejected = True
        return

    for api_value, stored, name in values:
        if api_value not in first:
            continue
        result, page = first[api_value], 1
        while True:
            ids = [str(item["id"]) for item in result.items if item.get("id") is not None]
            report.seen += len(ids)
            if ids:
                changed = session.execute(
                    update(Listing)
                    .where(
                        Listing.source_id == source_id,
                        Listing.external_id.in_(ids),
                        column.is_distinct_from(stored),
                    )
                    .values({column.key: stored})
                    .execution_options(synchronize_session=False)
                )
                report.updated += changed.rowcount or 0
                session.commit()
            if len(result.items) < PAGE_SIZE or page >= limit:
                break
            page += 1
            try:
                result = fetch(api_value, page)
            except Exception:
                logger.exception("mashina %s labeling: %s page %s failed", attribute, name, page)
                report.failed.append(name)
                break
            report.requests += 1
