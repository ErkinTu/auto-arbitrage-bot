"""Повтор «цена снижена» (задача 51): правила и матчер."""

from datetime import datetime, timedelta, timezone
from decimal import Decimal

from sqlalchemy import select

from app.bot.matching import PendingNotification, match_new_listings
from app.bot.messages import _digest_item, format_notification
from app.bot.price_drop import (
    DropRule,
    PriceEvent,
    drop_repeat_price,
    is_big_drop,
    price_at_send,
    simulate_repeats,
)
from app.models import BotUser, ListingStatusHistory, SentNotification, UserFilter
from tests.test_bot_matching import _add_listing, _ids, _session

RULE = DropRule(
    min_usd=100,
    min_percent=3,
    first_delay=timedelta(minutes=60),
    repeat=timedelta(hours=24),
    window=timedelta(hours=24),
)
NOW = datetime(2026, 11, 27, 12, 0, tzinfo=timezone.utc)


def _now() -> datetime:
    return datetime.now(timezone.utc)


# --- правила ------------------------------------------------------------------


def test_big_drop_needs_both_thresholds() -> None:
    assert is_big_drop(10_000, 9_700, RULE)  # $300 и 3 %
    assert not is_big_drop(10_000, 9_750, RULE)  # $250, но 2,5 %
    assert not is_big_drop(2_000, 1_920, RULE)  # 4 %, но $80
    assert not is_big_drop(10_000, 10_500, RULE)  # рост
    assert not is_big_drop(None, 9_000, RULE)


def test_price_at_send_from_history() -> None:
    sent = NOW - timedelta(hours=5)
    events = [
        PriceEvent(NOW - timedelta(hours=8), 12_000, 11_000),  # до пуша
        PriceEvent(NOW - timedelta(hours=2), 11_000, 10_000),
        PriceEvent(NOW - timedelta(hours=1), 10_000, 9_000),
    ]
    assert price_at_send(sent, events, 9_000) == 11_000
    assert price_at_send(sent, events[:1], 11_000) == 11_000  # после пуша не менялась
    assert price_at_send(sent, [PriceEvent(NOW, None, None)], 9_000) is None


def _repeat(**overrides):
    kwargs = dict(
        sent_at=NOW - timedelta(hours=3),
        last_repeat_at=None,
        pushed_usd=10_000.0,
        drop_at=NOW - timedelta(minutes=30),
        current_usd=9_500.0,
        now=NOW,
        rule=RULE,
    )
    kwargs.update(overrides)
    return drop_repeat_price(**kwargs)


def test_repeat_timing() -> None:
    assert _repeat() == 10_000
    # Первый повтор — не раньше часа после исходного пуша.
    assert _repeat(sent_at=NOW - timedelta(minutes=40), drop_at=NOW - timedelta(minutes=10)) is None
    # Следующий — не чаще раза в сутки.
    assert _repeat(last_repeat_at=NOW - timedelta(hours=5), drop_at=NOW - timedelta(hours=1)) is None
    assert (
        _repeat(last_repeat_at=NOW - timedelta(hours=25), drop_at=NOW - timedelta(hours=1)) == 10_000
    )
    # Снижение до прошлого пуша человек уже видел; давнее — не новость.
    assert _repeat(drop_at=NOW - timedelta(hours=4)) is None
    assert _repeat(sent_at=NOW - timedelta(days=3), drop_at=NOW - timedelta(hours=30)) is None
    assert _repeat(current_usd=9_950.0) is None


def test_simulate_accumulates_small_drops_and_waits_cooldown() -> None:
    sent = NOW - timedelta(hours=10)
    events = [
        PriceEvent(NOW - timedelta(hours=9), 10_000, 9_950),  # мало
        PriceEvent(NOW - timedelta(hours=8), 9_950, 9_600),  # набралось $400 → повтор
        PriceEvent(NOW - timedelta(hours=6), 9_600, 9_000),  # ждёт суток
    ]
    moments = simulate_repeats(
        sent_at=sent, pushed_usd=10_000, events=events, start=NOW - timedelta(days=7), now=NOW, rule=RULE
    )
    assert moments == [NOW - timedelta(hours=8)]


# --- матчер -------------------------------------------------------------------


def _user_filter(session, *, telegram_id: int = 42, any_brand: bool = False) -> UserFilter:
    _, brand_id, _ = _ids(session)
    user = BotUser(telegram_id=telegram_id, access_status="member")
    session.add(user)
    session.flush()
    user_filter = UserFilter(
        user_id=user.id,
        brand_id=None if any_brand else brand_id,
        created_at=_now() - timedelta(days=2),
    )
    session.add(user_filter)
    session.commit()
    return user_filter


def _pushed(session, user_filter, listing, *, hours_ago: float, price: Decimal | None) -> SentNotification:
    row = SentNotification(
        user_id=user_filter.user_id,
        listing_id=listing.id,
        filter_id=user_filter.id,
        sent_at=_now() - timedelta(hours=hours_ago),
        price_usd=price,
    )
    session.add(row)
    session.commit()
    return row


def _drop(session, listing, *, old: str, new: str, minutes_ago: float) -> None:
    listing.current_price_usd = Decimal(new)
    session.add(
        ListingStatusHistory(
            listing_id=listing.id,
            event_type="price_changed",
            old_status="active",
            new_status="active",
            observed_at=_now() - timedelta(minutes=minutes_ago),
            details={"direction": "down", "old_usd": float(old), "new_usd": float(new)},
        )
    )
    session.commit()


def _match(session, *, rule: DropRule | None = RULE) -> list[PendingNotification]:
    return match_new_listings(
        session,
        _now() - timedelta(minutes=180),
        factor=0.95,
        min_samples=5,
        price_drop=rule,
    )


def _old_listing(session, external_id: str = "1"):
    return _add_listing(
        session,
        external_id=external_id,
        observed_at=_now() - timedelta(days=1),
        source_created_at=_now() - timedelta(days=1),
        price_usd=Decimal("10000"),
    )


def test_repeat_after_big_drop_once() -> None:
    session = _session()
    user_filter = _user_filter(session)
    listing = _old_listing(session)
    row = _pushed(session, user_filter, listing, hours_ago=3, price=Decimal("10000"))
    _drop(session, listing, old="10000", new="9500", minutes_ago=30)

    pending = _match(session)
    assert len(pending) == 1
    assert pending[0].previous_price_usd == 10_000
    assert pending[0].price_usd == 9_500
    session.refresh(row)
    assert row.price_usd == Decimal("9500")
    assert row.price_drop_count == 1
    assert row.price_drop_sent_at is not None
    assert session.query(SentNotification).count() == 1  # строка та же

    # Сутки не прошли — второго повтора нет даже при новом снижении.
    _drop(session, listing, old="9500", new="9000", minutes_ago=5)
    assert _match(session) == []


def test_no_repeat_when_disabled_small_drop_or_too_early() -> None:
    session = _session()
    user_filter = _user_filter(session)
    listing = _old_listing(session)
    _pushed(session, user_filter, listing, hours_ago=3, price=Decimal("10000"))
    _drop(session, listing, old="10000", new="9500", minutes_ago=30)
    assert _match(session, rule=None) == []  # выключено — как раньше

    small = _old_listing(session, "2")
    _pushed(session, user_filter, small, hours_ago=3, price=Decimal("10000"))
    early = _old_listing(session, "3")
    _pushed(session, user_filter, early, hours_ago=0.5, price=Decimal("10000"))
    _drop(session, small, old="10000", new="9950", minutes_ago=30)
    _drop(session, early, old="10000", new="9000", minutes_ago=10)
    ids = {note.listing_id for note in _match(session)}
    assert ids == {listing.id}


def test_all_cars_filter_gets_no_repeat() -> None:
    session = _session()
    user_filter = _user_filter(session, any_brand=True)
    listing = _old_listing(session)
    _pushed(session, user_filter, listing, hours_ago=3, price=Decimal("10000"))
    _drop(session, listing, old="10000", new="9000", minutes_ago=30)
    assert _match(session) == []


def test_old_drop_is_not_pushed_as_new_to_others() -> None:
    """Снижение вне окна кандидатов поднято только ради повтора — новым не уходит."""
    session = _session()
    first = _user_filter(session, telegram_id=1)
    _user_filter(session, telegram_id=2)  # машину не получал
    listing = _old_listing(session)
    _pushed(session, first, listing, hours_ago=10, price=Decimal("10000"))
    _drop(session, listing, old="10000", new="9000", minutes_ago=300)  # старше 3 ч окна

    pending = _match(session)
    assert [note.chat_id for note in pending] == [1]


def test_legacy_row_price_restored_from_history() -> None:
    session = _session()
    user_filter = _user_filter(session)
    listing = _old_listing(session)
    _pushed(session, user_filter, listing, hours_ago=3, price=None)  # до выката
    _drop(session, listing, old="10000", new="9500", minutes_ago=30)

    pending = _match(session)
    assert len(pending) == 1 and pending[0].previous_price_usd == 10_000
    assert session.scalar(select(SentNotification.price_usd)) == Decimal("9500")


def test_new_push_records_price() -> None:
    session = _session()
    _user_filter(session)
    _add_listing(session, external_id="new")
    assert len(_match(session)) == 1
    assert session.scalar(select(SentNotification.price_usd)) == Decimal("10000")


# --- текст --------------------------------------------------------------------


def _note(previous: float | None) -> PendingNotification:
    return PendingNotification(
        chat_id=1,
        listing_id=1,
        filter_id=1,
        title="Toyota Camry 2019",
        year=2019,
        mileage_km=90_000,
        price_usd=14_200,
        city="Бишкек",
        url="https://example.com",
        below_market_percent=None,
        brand_name="Toyota",
        model_name="Camry",
        previous_price_usd=previous,
    )


def test_card_and_digest_text() -> None:
    card = format_notification(_note(15_000))
    assert card.splitlines()[0] == "<b>💸 Цена снижена: было $15 000 → стало $14 200 (−5 %)</b>"
    assert "Цена снижена" not in format_notification(_note(None))
    assert "💸 было $15 000 → $14 200" in _digest_item(1, _note(15_000))
