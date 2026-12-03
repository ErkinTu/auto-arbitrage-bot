"""Растаможка mashina (задача 86): в ленте API её нет — разметка по спискам
`is_customs_cleared` (true/false), как у привода; обход 'unknown' её не затирает."""

from __future__ import annotations

import json

from sqlalchemy import select

from app.models import Listing
from app.parsers.base import FetchPage
from app.parsers.mashina import MashinaParser
from app.services.customs_labeling import PAGE_SIZE, label_mashina_customs
from app.services.sync import run_sync
from tests.test_fuel_filter import _MashinaFeed, _mashina_listings
from tests.test_rich_cards import _bot_session, _lalafo_setup, _mashina_raw, _sync_session


class _CustomsParser:
    def __init__(self, ids: dict[bool, list[int]], fail: frozenset[bool] = frozenset()) -> None:
        self.ids, self.fail, self.calls = ids, fail, []

    def fetch_attribute_page(self, slug, value, *, page, size):
        assert slug == "is_customs_cleared" and isinstance(value, bool)
        self.calls.append((value, page))
        if value in self.fail:
            raise RuntimeError("timeout")
        chunk = self.ids.get(value, [])[(page - 1) * size : page * size]
        return FetchPage(items=[{"id": i} for i in chunk], total=len(self.ids.get(value, [])))


def test_full_customs_labeling_pages_through_values() -> None:
    session = _bot_session()
    cleared = list(range(1, PAGE_SIZE + 3))
    source_id = _mashina_listings(session, [*cleared, 500, 700])
    parser = _CustomsParser({True: cleared, False: [500]})

    report = label_mashina_customs(session, parser, source_id, max_pages=None)

    status = dict(session.execute(select(Listing.external_id, Listing.customs_status)).all())
    assert status["1"] == status[str(PAGE_SIZE + 2)] == "cleared"
    assert (status["500"], status["700"]) == ("not_cleared", "unknown")
    assert report.updated == len(cleared) + 1 and not report.failed
    assert label_mashina_customs(session, parser, source_id, max_pages=None).updated == 0


def test_customs_relabel_when_seller_flips() -> None:
    session = _bot_session()
    source_id = _mashina_listings(session, [1])
    label_mashina_customs(session, _CustomsParser({False: [1]}), source_id, max_pages=None)
    label_mashina_customs(session, _CustomsParser({True: [1]}), source_id, max_pages=None)
    assert session.scalar(select(Listing.customs_status)) == "cleared"


def test_fresh_customs_labeling_one_page_each_and_error_isolated() -> None:
    session = _bot_session()
    source_id = _mashina_listings(session, [1, 2])
    parser = _CustomsParser({True: [1], False: [2]}, fail=frozenset({True}))
    report = label_mashina_customs(session, parser, source_id, max_pages=1)
    assert len(parser.calls) == 2 and report.failed == ["cleared"]
    status = dict(session.execute(select(Listing.external_id, Listing.customs_status)).all())
    assert status == {"1": "unknown", "2": "not_cleared"}


def test_sync_keeps_labeled_mashina_customs() -> None:
    session = _sync_session()
    source, target = _lalafo_setup(session)
    source.name = "mashina.kg"
    session.commit()
    run_sync(session, _MashinaFeed([_mashina_raw()], {}), source, target, mode="fresh")
    listing = session.scalar(select(Listing))
    assert listing.customs_status == "unknown"
    listing.customs_status = "cleared"
    session.commit()
    run_sync(session, _MashinaFeed([_mashina_raw(title="Toyota Camry 70 2.5 AT!")], {}), source, target, mode="fresh")
    session.refresh(listing)
    assert listing.customs_status == "cleared"


def test_parser_sends_bare_boolean_filter(monkeypatch) -> None:
    """API понимает только голое булево: {"in": true}; {"in": [true]} даёт 0."""
    parser = MashinaParser()
    seen = {}

    def fake_get_page(params, page):
        seen.update(params)
        return FetchPage(items=[], total=0)

    monkeypatch.setattr(parser, "_get_page", fake_get_page)
    parser.fetch_attribute_page("is_customs_cleared", False, page=1)
    parser.close()
    assert json.loads(seen["groups"]) == [{"attributes": {"is_customs_cleared": {"in": False}}}]
