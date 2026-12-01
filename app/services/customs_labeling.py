"""Разметка растаможки `listings.customs_status` у mashina (задача 86, 01.12.2026).

В ленте API mashina растаможки нет — у всего её парка `customs_status`
был 'unknown' (фильтр «Растаможка» и когорты оценки работали только для
lalafo). В карточке есть булев атрибут `is_customs_cleared` («Растаможен в
КР»), и API списков по нему фильтрует: `{"is_customs_cleared": {"in": true}}`.
Замер 01.12.2026: `true` — 28 907, `false` — 7 753 из 54 324 активных
(67 %; у остальных атрибут не заполнен — остаются 'unknown'). Фильтр
понимает только голое булево (`{"in": [true]}` даёт 0, `{"eq": …}`
игнорируется); значения сверены с карточками (`value_boolean`).

Поэтому — как с топливом и приводом (`fuel_labeling.py`, `drive_labeling.py`):
берём списки объявлений одного значения и проставляем его тем, чей id в них
попал. Карточка на каждое объявление (~54 тыс. запросов против ~370) не нужна.

Синк mashina растаможку 'unknown' из ленты размеченное не затирает
(`sync._set_current_fields`). Режимы: свежий (по 1 странице на значение,
2 запроса — бот после обхода mashina) и полный (worker ночью после привода,
`cli.py customs-backfill`, ~370 запросов). Продавец снял галочку совсем —
метка остаётся прежней (сменил на противоположную — полный проход исправит).
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field

from sqlalchemy import update
from sqlalchemy.orm import Session

from app.models import Listing

logger = logging.getLogger(__name__)

PAGE_SIZE = 100  # максимум API mashina
MAX_PAGES_PER_VALUE = 1000  # предохранитель: API перестал фильтровать — не крутимся вечно
SLUG = "is_customs_cleared"

# Значение фильтра API mashina → что пишем в listings.customs_status (как у lalafo).
MASHINA_CUSTOMS_VALUES: dict[bool, str] = {
    True: "cleared",
    False: "not_cleared",
}


@dataclass(slots=True)
class CustomsLabelReport:
    requests: int = 0
    seen: int = 0
    updated: int = 0
    failed: list[str] = field(default_factory=list)


def label_mashina_customs(session: Session, parser, source_id: int, *, max_pages: int | None) -> CustomsLabelReport:
    """Проставляет растаможку объявлениям mashina по спискам API.

    Коммит после каждой страницы: транзакция не переживает HTTP-запрос (иначе
    держит строки `listings`, и DDL при выкатке встаёт за ней — 21.10.2026).
    Ошибка запроса прерывает только своё значение.
    """
    report = CustomsLabelReport()
    limit = MAX_PAGES_PER_VALUE if max_pages is None else max_pages
    for api_value, stored in MASHINA_CUSTOMS_VALUES.items():
        for page in range(1, limit + 1):
            try:
                result = parser.fetch_attribute_page(SLUG, api_value, page=page, size=PAGE_SIZE)
            except Exception:
                logger.exception("mashina customs labeling: %s page %s failed", stored, page)
                report.failed.append(stored)
                break
            report.requests += 1
            ids = [str(item["id"]) for item in result.items if item.get("id") is not None]
            report.seen += len(ids)
            if ids:
                changed = session.execute(
                    update(Listing)
                    .where(
                        Listing.source_id == source_id,
                        Listing.external_id.in_(ids),
                        Listing.customs_status.is_distinct_from(stored),
                    )
                    .values(customs_status=stored)
                    .execution_options(synchronize_session=False)
                )
                report.updated += changed.rowcount or 0
                session.commit()
            if len(result.items) < PAGE_SIZE:
                break
    return report
