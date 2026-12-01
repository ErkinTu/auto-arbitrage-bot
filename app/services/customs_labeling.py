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
2 запроса — бот после волн рассылки цикла, `poller.label_fresh_mashina_extras`) и полный (worker ночью после привода,
`cli.py customs-backfill`, ~370 запросов). Продавец снял галочку совсем —
метка остаётся прежней (сменил на противоположную — полный проход исправит).
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field

from sqlalchemy.orm import Session

from app.models import Listing
from app.services.list_labeling import PAGE_SIZE, label_by_lists

logger = logging.getLogger(__name__)

# Предохранители (потолок страниц, «API проигнорировал фильтр») — в list_labeling.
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
    rejected: bool = False  # предохранитель: API отдал ленту без фильтра — ничего не писали


def label_mashina_customs(session: Session, parser, source_id: int, *, max_pages: int | None) -> CustomsLabelReport:
    """Проставляет растаможку объявлениям mashina по спискам API.

    Общий проход и предохранители — `services/list_labeling.py`: сначала первые
    страницы всех значений и сверка их `total` с парком, затем запись (коммит
    после каждой страницы). Ошибка запроса прерывает только своё значение.
    """
    report = CustomsLabelReport()
    label_by_lists(
        session,
        source_id,
        attribute="is_customs_cleared",
        column=Listing.customs_status,
        values=[(api_value, stored, stored) for api_value, stored in MASHINA_CUSTOMS_VALUES.items()],
        fetch=lambda value, page: parser.fetch_attribute_page(SLUG, value, page=page, size=PAGE_SIZE),
        max_pages=max_pages,
        report=report,
    )
    return report
