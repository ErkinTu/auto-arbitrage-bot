"""Предохранитель разметки по спискам API mashina (ревью задачи 86): если API
перестал понимать фильтр и отдаёт всю ленту, проход по атрибуту не пишет ничего."""

from __future__ import annotations

import logging

import pytest
from sqlalchemy import select

from app.models import Listing
from app.parsers.base import FetchPage
from app.services import list_labeling
from app.services.customs_labeling import label_mashina_customs
from app.services.drive_labeling import label_mashina_drive
from app.services.fuel_labeling import label_mashina_fuel
from tests.test_fuel_filter import _mashina_listings
from tests.test_rich_cards import _bot_session

PARK = list(range(1, 21))  # 20 активных объявлений mashina


@pytest.fixture(autouse=True)
def _small_park(monkeypatch) -> None:
    # Учебная база мала: порог «парк слишком мал для сверки» опускаем.
    monkeypatch.setattr(list_labeling, "GUARD_MIN_PARK", 1)


class _Api:
    """Списки по значению; `ignore_filter` — любой фильтр отдаёт весь парк."""

    def __init__(self, ids: dict, *, ignore_filter: bool = False, totals: dict | None = None) -> None:
        self.ids, self.ignore_filter, self.totals, self.calls = ids, ignore_filter, totals or {}, []

    def _page(self, value, page, size):
        self.calls.append((value, page))
        ids = PARK if self.ignore_filter else self.ids.get(value, [])
        chunk = ids[(page - 1) * size : page * size]
        return FetchPage(items=[{"id": i} for i in chunk], total=self.totals.get(value, len(ids)))

    def fetch_attribute_page(self, slug, value, *, page, size):
        return self._page(value, page, size)

    def fetch_fuel_page(self, value, *, page, size):
        return self._page(value, page, size)


def _column(session, column) -> dict:
    return dict(session.execute(select(Listing.external_id, column)).all())


def test_customs_rejected_when_api_ignores_filter(caplog) -> None:
    session = _bot_session()
    source_id = _mashina_listings(session, PARK)
    api = _Api({}, ignore_filter=True)
    with caplog.at_level(logging.WARNING):
        report = label_mashina_customs(session, api, source_id, max_pages=None)
    assert report.rejected and report.updated == 0
    assert set(_column(session, Listing.customs_status).values()) == {"unknown"}
    assert all(page == 1 for _, page in api.calls)  # дальше первых страниц не пошли
    assert "ignore the filter" in caplog.text


def test_drive_and_fuel_rejected_when_api_ignores_filter() -> None:
    session = _bot_session()
    source_id = _mashina_listings(session, PARK)
    drive = label_mashina_drive(session, _Api({}, ignore_filter=True), source_id, max_pages=1)
    fuel = label_mashina_fuel(session, _Api({}, ignore_filter=True), source_id, max_pages=None)
    assert drive.rejected and fuel.rejected
    assert set(_column(session, Listing.drive_type).values()) == {None}
    assert set(_column(session, Listing.fuel_group).values()) == {None}


def test_single_value_near_whole_park_is_rejected() -> None:
    """Одно значение ≥ 90 % парка — отказ, даже если сумма в норме."""
    session = _bot_session()
    source_id = _mashina_listings(session, PARK)
    api = _Api({True: PARK[:2], False: PARK[2:3]}, totals={True: 19})
    report = label_mashina_customs(session, api, source_id, max_pages=1)
    assert report.rejected and report.updated == 0


def test_sum_over_park_is_rejected() -> None:
    """Сумма по значениям > 150 % парка — отказ (каждое значение ниже 90 %)."""
    session = _bot_session()
    source_id = _mashina_listings(session, PARK)
    api = _Api({"полный": [1], "передний": [2], "задний": [3]}, totals={"полный": 17, "передний": 17, "задний": 1})
    report = label_mashina_drive(session, api, source_id, max_pages=1)
    assert report.rejected and report.updated == 0


def test_honest_split_passes_guard() -> None:
    """Честное деление (как на проде: бензин ~63 %, растаможен ~53 %) — пишем."""
    session = _bot_session()
    source_id = _mashina_listings(session, PARK)
    report = label_mashina_customs(session, _Api({True: PARK[:12], False: PARK[12:15]}), source_id, max_pages=None)
    assert not report.rejected and report.updated == 15
    fuel = label_mashina_fuel(session, _Api({"бензин": PARK[:13], "дизель": PARK[13:]}), source_id, max_pages=None)
    assert not fuel.rejected and fuel.updated == 20


def test_guard_skipped_for_tiny_park(monkeypatch) -> None:
    monkeypatch.setattr(list_labeling, "GUARD_MIN_PARK", 1000)
    session = _bot_session()
    source_id = _mashina_listings(session, PARK)
    report = label_mashina_customs(session, _Api({True: PARK}), source_id, max_pages=None)
    assert not report.rejected and report.updated == 20


def test_failed_value_does_not_block_others_and_guard_uses_known_totals() -> None:
    session = _bot_session()
    source_id = _mashina_listings(session, PARK)

    class _Flaky(_Api):
        def fetch_attribute_page(self, slug, value, *, page, size):
            if value is True:
                raise RuntimeError("timeout")
            return super().fetch_attribute_page(slug, value, page=page, size=size)

    report = label_mashina_customs(session, _Flaky({False: PARK[:3]}), source_id, max_pages=None)
    assert report.failed == ["cleared"] and not report.rejected and report.updated == 3
