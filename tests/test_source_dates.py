"""Задача 99: дата обновления у продавца — откуда берётся, лента «Свежие», бэкфилл."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from app.db.base import Base
from app.models import Listing, Source
from app.parsers.base import FetchPage
from app.services.normalizer import normalize_lalafo_listing, normalize_mashina_listing
from app.services.public_feed import CursorError, FeedFilter, feed_page
from app.services.source_dates import (
    backfill_source_updated_at,
    refresh_mashina_ups,
    seller_updated_at,
)
from app.services.sync import run_sync, validate_stale_lalafo_listings

from tests.test_public_feed import _listing, db  # noqa: F401  (фикстура ленты)
from tests.test_stale_listings import FakeCardParser, _add_listing
from tests.test_stale_listings import _session as _stale_session
from tests.test_sync_lalafo import FakeLalafoParser, _detail_item, _feed_item, _setup
from tests.test_sync_lalafo import _session as _lalafo_session


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _aware(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


# --- правило -------------------------------------------------------------------


def test_seller_updated_at_is_latest_known_date() -> None:
    created = datetime(2026, 2, 6, tzinfo=timezone.utc)
    upped = datetime(2026, 11, 16, tzinfo=timezone.utc)
    assert seller_updated_at(created, upped) == upped
    # lalafo: переподача сдвигает created_time позже updated_time — берём позднюю.
    assert seller_updated_at(upped, created) == upped
    assert seller_updated_at(None, upped) == upped
    assert seller_updated_at(created, None) == created
    assert seller_updated_at(None, None) is None


def test_mashina_upped_at_is_update_and_outside_payload_hash() -> None:
    raw = {
        "id": 1,
        "title": "Toyota Camry, 2019",
        "prices": [{"currency": "USD", "amount": 20000, "is_original": True}],
        "created_at": "2026-02-06T10:00:00+06:00",
        "upped_at": "2026-11-16T10:00:00+06:00",
        "attributes": [],
    }
    item = normalize_mashina_listing(raw, fallback_make="Toyota")
    assert seller_updated_at(item.source_created_at, item.source_upped_at) == datetime.fromisoformat(
        raw["upped_at"]
    )
    # Новой колонки нет среди полей хэша: выкат не пометит базу «updated».
    assert "source_updated_at" not in item.analytics_payload()


def test_sync_sets_source_updated_at_from_lalafo_feed() -> None:
    session = _lalafo_session()
    source, target = _setup(session)
    feed = _feed_item(101, 395000, "KGS")
    feed["updated_time"] = feed["created_time"] + 9 * 86400
    detail = _detail_item(101, 395000, "KGS")
    detail["updated_time"] = feed["updated_time"]
    parser = FakeLalafoParser(feed=[feed], details={101: detail}, usd_rate_kgs=Decimal("87.45"))

    run_sync(session, parser, source, target, mode="fresh")

    listing = session.scalar(select(Listing).where(Listing.external_id == "101"))
    expected = normalize_lalafo_listing(detail, fallback_make="Toyota", usd_rate_kgs=None).source_upped_at
    assert _aware(listing.source_updated_at) == expected


# --- лента ---------------------------------------------------------------------


def test_fresh_sort_uses_update_date_then_first_seen(db) -> None:  # noqa: F811
    Factory, ids = db
    now = _now()
    with Factory() as s:
        # Получено давно, но продавец обновил только что — первым.
        upped = _listing(
            s,
            ids,
            first_seen_at=now - timedelta(days=200),
            source_created_at=now - timedelta(days=292),
            source_updated_at=now - timedelta(minutes=1),
        )
        # Без дат источника — по дате получения.
        undated = _listing(s, ids, first_seen_at=now - timedelta(hours=2))
        old = _listing(
            s,
            ids,
            first_seen_at=now - timedelta(minutes=5),
            source_created_at=now - timedelta(days=30),
            source_updated_at=now - timedelta(days=9),
        )
        page = feed_page(s, FeedFilter(), limit=10)
    items = page["items"]
    assert [i["id"] for i in items] == [upped.id, undated.id, old.id]
    first = items[0]
    assert _aware(first["published_at"]) == _aware(upped.source_created_at)
    assert _aware(first["source_updated_at"]) == _aware(upped.source_updated_at)
    assert _aware(first["updated_at"]) == _aware(upped.source_updated_at)
    assert _aware(first["first_seen_at"]) == _aware(upped.first_seen_at)
    assert items[1]["source_updated_at"] is None
    assert _aware(items[1]["updated_at"]) == _aware(undated.first_seen_at)


def test_fresh_cursor_pages_by_update_date(db) -> None:  # noqa: F811
    Factory, ids = db
    now = _now()
    with Factory() as s:
        expected = []
        for n in range(7):
            # Порядок получения обратен порядку обновления: курсор обязан идти по второму.
            listing = _listing(
                s,
                ids,
                first_seen_at=now - timedelta(minutes=100 - n),
                source_updated_at=now - timedelta(hours=n + 1) if n != 3 else None,
            )
            expected.append(listing)
        expected.sort(key=lambda item: _aware(item.source_updated_at or item.first_seen_at), reverse=True)
        seen: list[int] = []
        cursor = None
        while True:
            page = feed_page(s, FeedFilter(), limit=3, cursor=cursor)
            seen += [i["id"] for i in page["items"]]
            cursor = page["next_cursor"]
            if not cursor:
                break
    assert seen == [item.id for item in expected]


def test_sync_never_moves_update_date_back_or_clears_it() -> None:
    session = _lalafo_session()
    source, target = _setup(session)
    feed = _feed_item(101, 395000, "KGS")
    detail = _detail_item(101, 395000, "KGS")
    run_sync(
        session,
        FakeLalafoParser(feed=[feed], details={101: detail}, usd_rate_kgs=Decimal("87.45")),
        source,
        target,
        mode="fresh",
    )
    listing = session.scalar(select(Listing).where(Listing.external_id == "101"))
    # Досверка (валидатор карточек) уже взяла дату новее, чем отдаст лента.
    later = datetime.fromtimestamp(feed["updated_time"] + 5 * 86400, timezone.utc)
    listing.source_updated_at = later
    session.commit()

    run_sync(
        session,
        FakeLalafoParser(feed=[feed], details={101: detail}, usd_rate_kgs=Decimal("87.45")),
        source,
        target,
        mode="fresh",
    )
    session.refresh(listing)
    assert _aware(listing.source_updated_at) == later

    # Элемент вовсе без дат известную дату не обнуляет.
    for raw in (feed, detail):
        raw.pop("created_time")
        raw.pop("updated_time")
    run_sync(
        session,
        FakeLalafoParser(feed=[feed], details={101: detail}, usd_rate_kgs=Decimal("87.45")),
        source,
        target,
        mode="fresh",
    )
    session.refresh(listing)
    assert _aware(listing.source_updated_at) == later


def test_new_24h_sorts_fresh_by_first_seen_with_own_cursor(db) -> None:  # noqa: F811
    Factory, ids = db
    now = _now()
    with Factory() as s:
        rows = []
        for n in range(5):
            # Получены в последние часы, а даты источника — в обратном порядке
            # (самое давнее на источнике получено последним, как после full-scan).
            rows.append(
                _listing(
                    s,
                    ids,
                    first_seen_at=now - timedelta(hours=n + 1),
                    source_updated_at=now - timedelta(days=40 - n),
                )
            )
        # Старше суток — фильтр не пускает, сколько бы его ни поднимали.
        _listing(s, ids, first_seen_at=now - timedelta(days=3), source_updated_at=now)

        flt = FeedFilter(new_24h=True)
        seen: list[int] = []
        cursor = None
        while True:
            page = feed_page(s, flt, limit=2, cursor=cursor)
            seen += [i["id"] for i in page["items"]]
            cursor = page["next_cursor"]
            if not cursor:
                break
        assert seen == [row.id for row in rows]

        # Курсоры двух режимов не взаимозаменяемы: ключи разные.
        fresh_cursor = feed_page(s, FeedFilter(), limit=1)["next_cursor"]
        seen_cursor = feed_page(s, flt, limit=1)["next_cursor"]
        with pytest.raises(CursorError):
            feed_page(s, flt, limit=1, cursor=fresh_cursor)
        with pytest.raises(CursorError):
            feed_page(s, FeedFilter(), limit=1, cursor=seen_cursor)


# --- досверки вне обхода -------------------------------------------------------


class FakeUpsParser:
    def __init__(self, items: list[dict[str, Any]], fail: bool = False) -> None:
        self.items = items
        self.fail = fail
        self.calls: list[int] = []

    def fetch_upped_page(self, *, page: int, size: int = 100) -> FetchPage:
        self.calls.append(page)
        if self.fail:
            raise RuntimeError("boom")
        return FetchPage(items=self.items, total=len(self.items))


def _mashina_session() -> tuple[Session, Source]:
    import app.models  # noqa: F401

    engine = create_engine("sqlite+pysqlite:///:memory:")
    Base.metadata.create_all(engine)
    session = Session(engine)
    source = Source(name="mashina.kg")
    session.add(source)
    session.commit()
    return session, source


def _mashina_listing(session: Session, source: Source, external_id: str, **kw) -> Listing:
    listing = Listing(source_id=source.id, external_id=external_id, payload_hash="x" * 8, **kw)
    session.add(listing)
    session.commit()
    return listing


def test_refresh_mashina_ups_moves_known_dates_forward_only() -> None:
    session, source = _mashina_session()
    created = datetime(2026, 2, 6, tzinfo=timezone.utc)
    stale = _mashina_listing(
        session, source, "1", source_created_at=created, source_upped_at=created, source_updated_at=created
    )
    newer = datetime(2026, 11, 30, tzinfo=timezone.utc)
    ahead = _mashina_listing(session, source, "2", source_created_at=created, source_updated_at=newer)
    parser = FakeUpsParser(
        [
            {"id": 1, "created_at": "2026-02-06T06:00:00+06:00", "upped_at": "2026-11-16T10:00:00+06:00"},
            # Дата в базе новее ответа (успели обойти позже) — назад не двигаем.
            {"id": 2, "created_at": "2026-02-06T06:00:00+06:00", "upped_at": "2026-11-01T10:00:00+06:00"},
            {"id": 3, "created_at": "2026-11-30T10:00:00+06:00", "upped_at": "2026-11-30T10:00:00+06:00"},
        ]
    )

    report = refresh_mashina_ups(session, parser, source.id, pages=3)

    assert parser.calls == [1]  # неполная страница — дальше не идём
    assert (report.seen, report.known, report.updated, report.failed) == (3, 2, 1, False)
    session.refresh(stale)
    session.refresh(ahead)
    upped = datetime.fromisoformat("2026-11-16T10:00:00+06:00")
    assert _aware(stale.source_updated_at) == upped
    assert _aware(stale.source_upped_at) == upped
    assert _aware(ahead.source_updated_at) == newer
    # Неизвестное объявление не заводится: это работа обхода со всеми событиями.
    assert session.scalar(select(Listing).where(Listing.external_id == "3")) is None


def test_refresh_mashina_ups_survives_source_error() -> None:
    session, source = _mashina_session()
    report = refresh_mashina_ups(session, FakeUpsParser([], fail=True), source.id)
    assert report.failed is True and report.requests == 0


def test_ups_catchup_pages_after_start_pause_or_failure(monkeypatch) -> None:
    from types import SimpleNamespace

    from app.bot import poller

    settings = SimpleNamespace(
        mashina_ups_fresh_pages=1, mashina_ups_catchup_pages=5, bot_fresh_interval_minutes=10
    )
    monkeypatch.setattr(poller, "_ups_last_ok", None)
    assert poller._ups_pages(settings, now=1000.0) == 5  # старт процесса
    monkeypatch.setattr(poller, "_ups_last_ok", 1000.0)
    assert poller._ups_pages(settings, now=1000.0 + 11 * 60) == 1  # следующий цикл
    assert poller._ups_pages(settings, now=1000.0 + 8 * 3600) == 5  # после ночи

    # Удачная досверка отмечает время, неудачная — нет (следующий цикл догоняет).
    session, source = _mashina_session()
    monkeypatch.setattr(poller, "_ups_last_ok", None)
    poller._refresh_mashina_ups(session, FakeUpsParser([], fail=True), source.id, 5)
    assert poller._ups_last_ok is None
    parser = FakeUpsParser([])
    poller._refresh_mashina_ups(session, parser, source.id, 5)
    assert poller._ups_last_ok is not None
    assert poller._ups_pages(settings) == 1
    assert parser.calls == [1]


class DatedCardParser(FakeCardParser):
    def __init__(self, created: int, updated: int) -> None:
        super().__init__(gone_ids=set())
        self.created, self.updated = created, updated

    def fetch_details(self, external_id: str | int) -> dict[str, Any]:
        detail = super().fetch_details(external_id)
        detail.update(created_time=self.created, updated_time=self.updated)
        return detail


def test_lalafo_validator_takes_update_date_from_card() -> None:
    session = _stale_session()
    source = session.scalar(select(Source).where(Source.name == "lalafo.kg"))
    listing = _add_listing(session, external_id="7", last_seen_days_ago=5)
    created_before = listing.source_created_at
    updated = int((_now() - timedelta(days=1)).timestamp())
    parser = DatedCardParser(created=updated - 86400 * 100, updated=updated)

    validate_stale_lalafo_listings(session, parser, source, validate_after_days=3, max_per_run=10)
    session.commit()
    session.refresh(listing)

    assert _aware(listing.source_updated_at) == datetime.fromtimestamp(updated, timezone.utc)
    # Дата создания (свежесть пушей бота) валидатором не трогается.
    assert listing.source_created_at == created_before


# --- бэкфилл -------------------------------------------------------------------


@pytest.mark.parametrize("batch_size", [1, 1000])
def test_backfill_fills_from_existing_columns(batch_size: int) -> None:
    session, source = _mashina_session()
    created = datetime(2026, 2, 6, tzinfo=timezone.utc)
    upped = datetime(2026, 11, 16, tzinfo=timezone.utc)
    both = _mashina_listing(session, source, "1", source_created_at=created, source_upped_at=upped)
    reposted = _mashina_listing(session, source, "2", source_created_at=upped, source_upped_at=created)
    only_created = _mashina_listing(session, source, "3", source_created_at=created)
    nothing = _mashina_listing(session, source, "4")
    kept = _mashina_listing(
        session, source, "5", source_created_at=created, source_upped_at=created, source_updated_at=upped
    )

    assert backfill_source_updated_at(session, batch_size=batch_size) == 3
    assert backfill_source_updated_at(session, batch_size=batch_size) == 0  # идемпотентна

    for listing in (both, reposted, only_created, nothing, kept):
        session.refresh(listing)
    assert _aware(both.source_updated_at) == upped
    assert _aware(reposted.source_updated_at) == upped
    assert _aware(only_created.source_updated_at) == created
    assert nothing.source_updated_at is None
    assert _aware(kept.source_updated_at) == upped
