"""Места «Основатель»: этапы цены, резерв, выдача номера, отзыв, группа, webhook."""

from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

import app.main  # noqa: F401 — регистрирует все модели
from app.core.config import Settings
from app.db.base import Base
from app.models import AccessBlock, BotUser, ExchangeRate, LifetimeSeat, Payment
from app.services import lifetime
from app.services.access_schedule import active_tier
from app.services.lifetime import (
    LIFETIME_UNTIL,
    STATUS_ACTIVE,
    STATUS_RESERVED,
    STATUS_REVOKED,
    activate_seat,
    grant_manual_seat,
    may_join_group,
    price_kgs_for,
    reserve_seat,
    revoke_seat,
    sale_state,
    stage_for,
)
from app.services.subscription import apply_paid_payment, is_subscription_active

NOW = datetime(2026, 12, 4, 6, 0, tzinfo=timezone.utc)  # 4.12, 12:00 Бишкек
TZ = "Asia/Bishkek"


def _settings(**overrides) -> Settings:
    values = dict(
        lifetime_sale_enabled=True,
        finik_api_key="k",
        finik_account_id="a",
        public_base_url="https://pay.example",
        lifetime_seats_total=2000,
        lifetime_reservation_minutes=30,
    )
    values.update(overrides)
    return Settings(_env_file=None, **values)


@pytest.fixture
def session() -> Session:
    engine = create_engine(
        "sqlite+pysqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    maker = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    with maker() as s:
        s.add(ExchangeRate(currency="USD", rate_date=date(2026, 12, 4), rate_kgs=Decimal("87.45")))
        s.commit()
        yield s


def _user(session: Session, telegram_id: int = 100) -> BotUser:
    user = BotUser(telegram_id=telegram_id, access_status="revoked")
    session.add(user)
    session.flush()
    return user


# --- этапы и цена -------------------------------------------------------------


def test_stage_one_until_1000_seats_or_deadline() -> None:
    assert stage_for(0, NOW, TZ).price_usd == 100
    assert stage_for(999, NOW, TZ).price_usd == 100
    assert stage_for(1000, NOW, TZ).price_usd == 150
    # 7.12 10:00 по Бишкеку = 04:00 UTC — дальше $150 при любом числе мест.
    assert stage_for(10, datetime(2026, 12, 7, 3, 59, tzinfo=timezone.utc), TZ).no == 1
    assert stage_for(10, datetime(2026, 12, 7, 4, 0, tzinfo=timezone.utc), TZ).no == 2
    assert stage_for(1500, NOW, TZ).price_usd == 200


def test_price_kgs_rounds_up_to_50() -> None:
    stage = lifetime.STAGES[0]
    assert price_kgs_for(stage, Decimal("87.45")) == Decimal("8750")
    assert price_kgs_for(stage, Decimal("87.50")) == Decimal("8750")
    assert price_kgs_for(stage, None) is None


# --- резерв -------------------------------------------------------------------


def test_sale_closed_when_disabled_or_not_started(session: Session) -> None:
    user = _user(session)
    draft = reserve_seat(session, user, now=NOW, settings=_settings(lifetime_sale_enabled=False))
    assert not draft.ok and draft.reason == "disabled"
    draft = reserve_seat(
        session, user, now=NOW, settings=_settings(lifetime_sale_starts_at="2026-12-04T13:00")
    )
    assert not draft.ok and draft.reason == "not_started"
    assert session.scalar(select(Payment)) is None


def test_reserve_creates_pending_payment_with_fixed_price(session: Session) -> None:
    user = _user(session)
    draft = reserve_seat(session, user, now=NOW, settings=_settings())
    assert draft.ok and draft.price_kgs == Decimal("8750") and draft.price_usd == 100
    payment = session.scalar(select(Payment))
    seat = session.scalar(select(LifetimeSeat))
    assert payment.plan_code == "lifetime" and payment.amount == Decimal("8750")
    assert seat.status == STATUS_RESERVED and seat.seat_no is None
    assert seat.fx_rate == Decimal("87.45")


def test_repeat_reserve_releases_previous(session: Session) -> None:
    user = _user(session)
    settings = _settings()
    reserve_seat(session, user, now=NOW, settings=settings)
    reserve_seat(session, user, now=NOW + timedelta(minutes=1), settings=settings)
    state = sale_state(session, NOW + timedelta(minutes=2), settings)
    assert state.reserved == 1


def test_sold_out_counts_live_reservations_only(session: Session) -> None:
    settings = _settings(lifetime_seats_total=2)
    reserve_seat(session, _user(session, 1), now=NOW, settings=settings)
    reserve_seat(session, _user(session, 2), now=NOW, settings=settings)
    late = _user(session, 3)
    assert reserve_seat(session, late, now=NOW, settings=settings).reason == "sold_out"
    # Через 31 минуту резервы истекли — место снова можно купить.
    assert reserve_seat(session, late, now=NOW + timedelta(minutes=31), settings=settings).ok


# --- оплата -------------------------------------------------------------------


def _paid(session: Session, user: BotUser, settings: Settings, now=NOW) -> LifetimeSeat:
    draft = reserve_seat(session, user, now=now, settings=settings)
    payment = session.scalar(select(Payment).where(Payment.order_id == draft.order_id))
    apply_paid_payment(session, payment, provider_txn_id="T", raw_callback={}, now=now)
    session.flush()
    return lifetime.active_seat(session, user.id)


def test_payment_activates_seat_and_lifetime_access(session: Session) -> None:
    settings = _settings()
    user = _user(session)
    seat = _paid(session, user, settings)
    assert seat.seat_no == 1 and seat.status == STATUS_ACTIVE
    assert user.access_status == "subscriber"
    assert user.subscription_expires_at == LIFETIME_UNTIL
    assert is_subscription_active(user, NOW + timedelta(days=3650))
    assert active_tier(session, user.id, NOW + timedelta(minutes=1)) == "full"
    second = _paid(session, _user(session, 200), settings)
    assert second.seat_no == 2


def test_lifetime_overrides_delayed_block_immediately(session: Session) -> None:
    user = _user(session)
    session.add(
        AccessBlock(
            user_id=user.id, tier="delayed", starts_at=NOW - timedelta(days=1),
            ends_at=NOW + timedelta(days=20), origin="payment",
        )
    )
    user.subscription_expires_at = NOW + timedelta(days=20)
    _paid(session, user, _settings())
    assert active_tier(session, user.id, NOW + timedelta(minutes=1)) == "full"


def test_second_payment_does_not_give_second_seat(session: Session) -> None:
    settings = _settings()
    user = _user(session)
    first = reserve_seat(session, user, now=NOW, settings=settings)
    first_payment = session.scalar(select(Payment).where(Payment.order_id == first.order_id))
    second = reserve_seat(session, user, now=NOW, settings=settings)  # вторая ссылка
    second_payment = session.scalar(select(Payment).where(Payment.order_id == second.order_id))
    apply_paid_payment(session, first_payment, provider_txn_id="1", raw_callback={}, now=NOW)
    session.flush()
    apply_paid_payment(session, second_payment, provider_txn_id="2", raw_callback={}, now=NOW)
    session.flush()
    seats = session.scalars(select(LifetimeSeat).order_by(LifetimeSeat.id)).all()
    assert [s.status for s in seats] == [STATUS_ACTIVE, STATUS_REVOKED]
    assert "вернуть" in seats[1].note


def test_oversold_payment_still_granted(session: Session, monkeypatch) -> None:
    monkeypatch.setattr(lifetime, "get_settings", lambda: _settings(lifetime_seats_total=1))
    settings = _settings(lifetime_seats_total=1)
    a, b = _user(session, 1), _user(session, 2)
    draft_a = reserve_seat(session, a, now=NOW, settings=settings)
    # Резерв A истёк, место занял B, а A всё равно оплатил старой ссылкой.
    later = NOW + timedelta(minutes=40)
    _paid(session, b, settings, now=later)
    payment_a = session.scalar(select(Payment).where(Payment.order_id == draft_a.order_id))
    seat = activate_seat(session, payment_a, now=later)
    assert seat.seat_no == 2 and a.subscription_expires_at == LIFETIME_UNTIL


# --- ручные операции и группа -------------------------------------------------


def test_manual_grant_and_revoke_restore_previous_horizon(session: Session) -> None:
    user = _user(session)
    paid_until = NOW + timedelta(days=10)
    session.add(
        AccessBlock(
            user_id=user.id, tier="full", starts_at=NOW - timedelta(days=20),
            ends_at=paid_until, origin="payment",
        )
    )
    user.subscription_expires_at = paid_until
    seat = grant_manual_seat(session, user, note="наличные", now=NOW)
    session.flush()
    assert seat.seat_no == 1 and user.subscription_expires_at == LIFETIME_UNTIL

    revoked = revoke_seat(session, user, reason="возврат", now=NOW + timedelta(days=1))
    assert revoked is seat and seat.status == STATUS_REVOKED
    assert user.subscription_expires_at.replace(tzinfo=timezone.utc) == paid_until
    # Номер не переиспользуется.
    assert grant_manual_seat(session, user, now=NOW + timedelta(days=2)).seat_no == 2


def test_group_join_only_for_seat_holders(session: Session) -> None:
    holder = _user(session, 1)
    _user(session, 2)
    grant_manual_seat(session, holder, now=NOW)
    session.flush()
    assert may_join_group(session, 1, NOW)
    assert lifetime.active_seat(session, holder.id).group_joined_at is not None
    assert not may_join_group(session, 2, NOW)


def test_status_text_for_founder() -> None:
    from app.bot.messages import status_text

    text = status_text(
        access_status="subscriber", expires_at=LIFETIME_UNTIL, active=True, lifetime_seat_no=17
    )
    assert "№17" in text and "Продлить" not in text and "2100" not in text


# --- webhook целиком ----------------------------------------------------------


def test_webhook_activates_lifetime_seat(monkeypatch) -> None:
    from app.services import finik
    from tests.test_finik import TEST_PUBLIC_KEY
    from tests.test_payments_webhook import WEBHOOK_URL, _client, _signed_webhook

    monkeypatch.setitem(finik.FINIK_PUBLIC_KEYS, "beta", TEST_PUBLIC_KEY)
    sent: list[str] = []

    async def _fake_notify(telegram_id: int, text: str) -> None:
        sent.append(text)

    from app.api import payments as payments_api

    monkeypatch.setattr(payments_api, "_notify_paid", _fake_notify)
    client, maker = _client()
    try:
        with maker() as s:
            s.add(ExchangeRate(currency="USD", rate_date=date(2026, 12, 4), rate_kgs=Decimal("87.45")))
            user = _user(s, 555)
            draft = reserve_seat(s, user, now=datetime.now(timezone.utc), settings=_settings())
            s.commit()
            user_id = user.id
        raw, headers = _signed_webhook(draft.order_id, amount=8750)
        resp = client.post(WEBHOOK_URL, content=raw, headers=headers)
        assert resp.status_code == 200
        assert resp.json()["description"] == "lifetime seat activated"
        # Повтор доставки — идемпотентно.
        assert client.post(WEBHOOK_URL, content=raw, headers=headers).json()["description"] == (
            "already processed"
        )
        with maker() as s:
            seat = lifetime.active_seat(s, user_id)
            assert seat.seat_no == 1
            assert s.get(BotUser, user_id).access_status == "subscriber"
        assert sent and "Основатель №1" in sent[0]
    finally:
        from app.db.session import get_session
        from app.main import app as fastapi_app

        fastapi_app.dependency_overrides.pop(get_session, None)


def test_public_counter_disabled_by_default() -> None:
    from tests.test_payments_webhook import _client

    client, _ = _client()
    body = client.get("/api/v1/public/lifetime").json()
    assert body["status"] in {"disabled", "no_rate", "open", "not_started"}
    assert body["total"] >= 1 and body["sold"] == 0


def test_start_deep_link_opens_lifetime_offer(monkeypatch) -> None:
    """`/start lifetime_site` с сайта: сразу экран места, без онбординга и витрины."""
    import asyncio
    from types import SimpleNamespace

    from app.bot import handlers

    sale = SimpleNamespace(is_open=True, status="open")
    calls: list[str] = []
    monkeypatch.setattr(handlers.db, "handle_start", lambda *a, **k: SimpleNamespace())
    monkeypatch.setattr(handlers.db, "get_subscription_info", lambda tid: SimpleNamespace(lifetime_seat_no=None))
    monkeypatch.setattr(handlers.db, "lifetime_sale_snapshot", lambda: sale)
    monkeypatch.setattr(handlers, "lifetime_offer_text", lambda s: calls.append("offer") or "OFFER")
    monkeypatch.setattr(handlers, "get_settings", lambda: _settings())

    class _Msg:
        from_user = SimpleNamespace(id=1, username="u", first_name="U")

        def __init__(self) -> None:
            self.answers: list[str] = []

        async def answer(self, text, **kwargs):
            self.answers.append(text)

    msg = _Msg()
    asyncio.run(handlers.cmd_start(msg, SimpleNamespace(args="lifetime_site_car_abc")))
    assert calls == ["offer"] and msg.answers[-1] == "OFFER"
