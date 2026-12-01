"""Разметка привода `listings.drive_type` у mashina (10.11.2026).

В ленте API mashina привода нет (атрибуты: год, пробег, двигатель, КПП,
руль, кузов, город), но API по нему фильтрует: `drive_type: {"in": "полный"}`.
Проверено 10.11.2026: «полный» 20 336 + «передний» 28 606 + «задний» 5 551 =
54 493 из 54 506 активных. Поэтому — как с топливом
(`services/fuel_labeling.py`): берём списки объявлений одного привода и
проставляем его тем, чей id в них попал.

Значения — с заглавной, как у lalafo («Передний», «Задний»); полный у lalafo
бывает «4WD, полный» / «AWD, полный» — у mashina просто «Полный» (группа
«полный» на сайте ловит все три по подстроке).

Синк mashina пустым приводом из ленты размеченное не затирает
(`sync._set_current_fields`). Режимы те же, что у топлива: свежий (по 1
странице на значение, бот после волн рассылки цикла — боту привод не нужен) и полный (worker ночью,
`cli.py drive-backfill`, ~550 запросов).
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field

from sqlalchemy.orm import Session

from app.models import Listing
from app.services.list_labeling import PAGE_SIZE, label_by_lists

logger = logging.getLogger(__name__)

# Предохранители (потолок страниц, «API проигнорировал фильтр») — в list_labeling.

# Значение фильтра API mashina → что пишем в listings.drive_type.
MASHINA_DRIVE_VALUES: dict[str, str] = {
    "полный": "Полный",
    "передний": "Передний",
    "задний": "Задний",
}


@dataclass(slots=True)
class DriveLabelReport:
    requests: int = 0
    seen: int = 0
    updated: int = 0
    failed: list[str] = field(default_factory=list)
    rejected: bool = False  # предохранитель: API отдал ленту без фильтра — ничего не писали


def label_mashina_drive(session: Session, parser, source_id: int, *, max_pages: int | None) -> DriveLabelReport:
    """Проставляет привод объявлениям mashina по спискам API.

    Общий проход и предохранители — `services/list_labeling.py`: сначала первые
    страницы всех значений и сверка их `total` с парком, затем запись (коммит
    после каждой страницы). Ошибка запроса прерывает только своё значение.
    """
    report = DriveLabelReport()
    label_by_lists(
        session,
        source_id,
        attribute="drive_type",
        column=Listing.drive_type,
        values=[(api_value, stored, api_value) for api_value, stored in MASHINA_DRIVE_VALUES.items()],
        fetch=lambda value, page: parser.fetch_attribute_page("drive_type", value, page=page, size=PAGE_SIZE),
        max_pages=max_pages,
        report=report,
    )
    return report
