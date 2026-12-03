"""Пожизненный доступ «Основатель»: ограниченный тираж мест, этапы цены, резерв.

Продажа запуска (план владельца, `docks/analysis/02_*`): 2 000 мест, $100 до
1 000-го места или до 7.12 10:00 (что раньше), затем $150 и $200. Модуль —
основа: учёт мест, цена этапа, резерв на время оплаты, выдача номера по
webhook, ручная выдача и отзыв, допуск в закрытую группу основателей.
Разбор и открытые вопросы — `docs/payments/LIFETIME_SEATS.md`.

Ключевые решения:

- **Доступ = обычная подписка с горизонтом 01.01.2100** и блоком `full` от
  момента покупки (а не в хвост: основатель не должен ждать конца купленной
  ранее недели «с отставанием»). Поэтому матчинг, роли сайта, напоминания и
  админка работают без единой правки: для них это просто очень долгая подписка.
  Отличить основателя — по строке `lifetime_seats` со статусом `active`.
- **Место резервируется при заведении платежа**, а номер выдаётся только по
  webhook. Без резерва последние места продались бы с перебором; без номера в
  резерве «№ 1999» получил бы тот, кто нажал, а не тот, кто заплатил.
- **Webhook доступ выдаёт всегда**, даже если резерв истёк и мест уже нет:
  деньги списаны, возвратов у нас нет — «оплатил и не получил» хуже, чем
  2 001-е место. Перебор пишем в лог ошибкой, разбирает владелец.
- **Цена в сомах фиксируется в момент заведения платежа** (курс НБКР, вверх
  до 50 сом) и хранится в месте вместе с курсом и ценой в $: спор «в кнопке
  одно, списали другое» решается по строке, а не по памяти.
"""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import ROUND_CEILING, Decimal
from zoneinfo import ZoneInfo

from sqlalchemy import func, select, text
from sqlalchemy.orm import Session

from app.core.config import Settings, get_settings
from app.models import AccessBlock, BotUser, LifetimeSeat, Payment
from app.services.events import EVENT_PAID, EVENT_PAYMENT_CREATED, log_event
from app.services.exchange import get_latest_usd_rate
from app.services.plans import TIER_FULL

logger = logging.getLogger(__name__)

# Код в `payments.plan_code` — по нему webhook отличает покупку места от тарифа.
LIFETIME_PLAN_CODE = "lifetime"
# `access_blocks.origin` пожизненного блока: по нему отзыв находит, что гасить.
ORIGIN_LIFETIME = "lifetime"
ORIGIN_SEAT_PAYMENT = "payment"
ORIGIN_SEAT_MANUAL = "manual"
# «Навсегда» для кода — дата, до которой никакой сервис не доживёт без правок.
LIFETIME_UNTIL = datetime(2100, 1, 1, tzinfo=timezone.utc)

STATUS_RESERVED = "reserved"
STATUS_ACTIVE = "active"
STATUS_REVOKED = "revoked"

# Округление цены в сомах вверх: 8 743 → 8 750. Круглая цифра в кнопке и на QR.
KGS_ROUND_STEP = Decimal("50")
# Ключ advisory-lock: выдача номеров и резерв — строго по одному.
_ADVISORY_LOCK_KEY = 74_201_204


@dataclass(frozen=True, slots=True)
class Stage:
    """Этап цены. Действует, пока занято мест < `up_to_seat` и не наступил `until_local`.

    `until_local` — бишкекское время без зоны; None — без срока.
    `price_kgs` — явная цена в сомах; None — пересчёт из $ по курсу НБКР.
    """

    no: int
    price_usd: Decimal
    up_to_seat: int
    until_local: datetime | None = None
    price_kgs: Decimal | None = None


# ⚠️ Границы этапов 2→3 владелец не назвал (известно только: $100 до 1 000-го
# места или до 7.12 10:00, затем $150 и $200). Ниже — допущение «$150 до
# 1 500-го места», вопрос в `docs/payments/LIFETIME_SEATS.md § Вопросы`.
STAGES: tuple[Stage, ...] = (
    Stage(1, Decimal("100"), up_to_seat=1000, until_local=datetime(2026, 12, 7, 10, 0)),
    Stage(2, Decimal("150"), up_to_seat=1500),
    Stage(3, Decimal("200"), up_to_seat=2000),
)


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _as_aware(dt: datetime | None) -> datetime | None:
    if dt is not None and dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt


def _local_to_utc(value: datetime, tz_name: str) -> datetime:
    return value.replace(tzinfo=ZoneInfo(tz_name)).astimezone(timezone.utc)


def sale_starts_at(settings: Settings) -> datetime | None:
    """Начало продажи в UTC; None — без даты (сразу при включённом флаге)."""
    raw = settings.lifetime_sale_starts_at.strip()
    if not raw:
        return None
    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError:
        # Опечатка в .env не должна открыть продажу раньше времени.
        logger.error("LIFETIME_SALE_STARTS_AT is not ISO datetime: %r — sale stays closed", raw)
        return LIFETIME_UNTIL
    if parsed.tzinfo is not None:
        return parsed.astimezone(timezone.utc)
    return _local_to_utc(parsed, settings.scheduler_timezone)


def stage_for(taken: int, now: datetime, tz_name: str) -> Stage:
    """Этап цены при `taken` занятых (проданных + в резерве) местах."""
    for stage in STAGES:
        if taken >= stage.up_to_seat:
            continue
        if stage.until_local is not None and now >= _local_to_utc(stage.until_local, tz_name):
            continue
        return stage
    return STAGES[-1]


def price_kgs_for(stage: Stage, usd_rate: Decimal | None) -> Decimal | None:
    """Цена этапа в сомах; None — курса нет и явной цены тоже (продавать нельзя)."""
    if stage.price_kgs is not None:
        return stage.price_kgs
    if usd_rate is None or usd_rate <= 0:
        return None
    raw = stage.price_usd * usd_rate / KGS_ROUND_STEP
    return raw.to_integral_value(rounding=ROUND_CEILING) * KGS_ROUND_STEP


@dataclass(frozen=True, slots=True)
class SaleState:
    """Снимок продажи: для кнопки в боте, счётчика на сайте и CLI."""

    status: str  # disabled | not_started | sold_out | no_rate | open
    total: int
    sold: int
    reserved: int
    stage: Stage
    price_kgs: Decimal | None
    fx_rate: Decimal | None
    starts_at: datetime | None
    stage_ends_at: datetime | None

    @property
    def is_open(self) -> bool:
        return self.status == "open"

    @property
    def left(self) -> int:
        return max(0, self.total - self.sold - self.reserved)


def _counts(session: Session, now: datetime) -> tuple[int, int]:
    sold = session.scalar(
        select(func.count()).select_from(LifetimeSeat).where(LifetimeSeat.status == STATUS_ACTIVE)
    ) or 0
    reserved = session.scalar(
        select(func.count())
        .select_from(LifetimeSeat)
        .where(LifetimeSeat.status == STATUS_RESERVED, LifetimeSeat.reserved_until > now)
    ) or 0
    return int(sold), int(reserved)


def sale_state(
    session: Session, now: datetime | None = None, settings: Settings | None = None
) -> SaleState:
    now = now or _utcnow()
    settings = settings or get_settings()
    sold, reserved = _counts(session, now)
    stage = stage_for(sold + reserved, now, settings.scheduler_timezone)
    rate = get_latest_usd_rate(session) if stage.price_kgs is None else None
    price_kgs = price_kgs_for(stage, rate)
    starts_at = sale_starts_at(settings)
    stage_ends_at = (
        _local_to_utc(stage.until_local, settings.scheduler_timezone)
        if stage.until_local is not None
        else None
    )

    if not settings.lifetime_sale_enabled or not settings.subscription_enabled:
        status = "disabled"
    elif starts_at is not None and now < starts_at:
        status = "not_started"
    elif sold + reserved >= settings.lifetime_seats_total:
        status = "sold_out"
    elif price_kgs is None:
        status = "no_rate"
    else:
        status = "open"
    return SaleState(
        status=status,
        total=settings.lifetime_seats_total,
        sold=sold,
        reserved=reserved,
        stage=stage,
        price_kgs=price_kgs,
        fx_rate=rate,
        starts_at=starts_at,
        stage_ends_at=stage_ends_at,
    )


def active_seat(session: Session, user_id: int) -> LifetimeSeat | None:
    return session.scalar(
        select(LifetimeSeat).where(
            LifetimeSeat.user_id == user_id, LifetimeSeat.status == STATUS_ACTIVE
        )
    )


def _lock(session: Session) -> None:
    """Сериализует резерв и выдачу номеров (транзакционный advisory-lock Postgres).

    SQLite в тестах пишет одной транзакцией за раз — замок там не нужен.
    """
    if session.get_bind().dialect.name == "postgresql":
        session.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": _ADVISORY_LOCK_KEY})


@dataclass(frozen=True, slots=True)
class LifetimeDraft:
    """Итог попытки завести платёж за место."""

    ok: bool
    reason: str = ""  # already_has | disabled | not_started | sold_out | no_rate
    order_id: str | None = None
    price_kgs: Decimal | None = None
    price_usd: Decimal | None = None
    stage: int | None = None
    reserved_until: datetime | None = None
    seat_no: int | None = None  # для already_has


def reserve_seat(
    session: Session,
    user: BotUser,
    *,
    now: datetime | None = None,
    settings: Settings | None = None,
) -> LifetimeDraft:
    """Заводит pending-платёж и резерв места. Коммит — за вызывающим.

    Прежний живой резерв этого же человека гасится: повторное нажатие не должно
    держать два места. Его ссылка оплаты при этом остаётся рабочей — если
    человек всё же заплатит по ней, webhook выдаст место (см. `activate_seat`).
    """
    now = now or _utcnow()
    settings = settings or get_settings()
    _lock(session)

    existing = active_seat(session, user.id)
    if existing is not None:
        return LifetimeDraft(ok=False, reason="already_has", seat_no=existing.seat_no)

    for old in session.scalars(
        select(LifetimeSeat).where(
            LifetimeSeat.user_id == user.id,
            LifetimeSeat.status == STATUS_RESERVED,
            LifetimeSeat.reserved_until > now,
        )
    ):
        old.reserved_until = now
    session.flush()

    state = sale_state(session, now, settings)
    if not state.is_open:
        return LifetimeDraft(ok=False, reason=state.status)

    order_id = str(uuid.uuid4())
    payment = Payment(
        user_id=user.id,
        order_id=order_id,
        amount=state.price_kgs,
        currency="KGS",
        period_days=0,  # «навсегда» — сроком не выражается; доступ даёт место
        plan_code=LIFETIME_PLAN_CODE,
        status="pending",
    )
    session.add(payment)
    session.flush()
    reserved_until = now + timedelta(minutes=settings.lifetime_reservation_minutes)
    session.add(
        LifetimeSeat(
            user_id=user.id,
            payment_id=payment.id,
            status=STATUS_RESERVED,
            stage=state.stage.no,
            price_usd=state.stage.price_usd,
            price_kgs=state.price_kgs,
            fx_rate=state.fx_rate,
            origin=ORIGIN_SEAT_PAYMENT,
            reserved_until=reserved_until,
        )
    )
    session.flush()
    log_event(
        session,
        user.id,
        EVENT_PAYMENT_CREATED,
        {
            "order_id": order_id,
            "plan_code": LIFETIME_PLAN_CODE,
            "stage": state.stage.no,
            "price_usd": str(state.stage.price_usd),
        },
    )
    return LifetimeDraft(
        ok=True,
        order_id=order_id,
        price_kgs=state.price_kgs,
        price_usd=state.stage.price_usd,
        stage=state.stage.no,
        reserved_until=reserved_until,
    )


def _next_seat_no(session: Session) -> int:
    session.flush()
    current = session.scalar(select(func.max(LifetimeSeat.seat_no)))
    return int(current or 0) + 1


def grant_lifetime_access(
    session: Session, user: BotUser, *, payment: Payment | None = None, now: datetime | None = None
) -> None:
    """Пожизненный доступ: блок `full` с этой минуты и горизонт 01.01.2100.

    Блок начинается сейчас, а не в хвосте: перекрытие с ранее купленными
    блоками допустимо — `load_active_tiers` при перекрытии выбирает `full`.
    """
    now = now or _utcnow()
    if user.id is None:
        session.flush()
    session.add(
        AccessBlock(
            user_id=user.id,
            tier=TIER_FULL,
            starts_at=now,
            ends_at=LIFETIME_UNTIL,
            origin=ORIGIN_LIFETIME,
            payment_id=payment.id if payment is not None else None,
        )
    )
    user.subscription_expires_at = LIFETIME_UNTIL
    if user.access_status != "member":
        user.access_status = "subscriber"
    user.renewal_reminded_at = None
    # «Чат жив» — только у аккаунта с Telegram: аккаунт по почте (задача 87) боту
    # и worker не виден, пока не подключит Telegram.
    if user.telegram_id is not None:
        user.is_active = True


def activate_seat(
    session: Session, payment: Payment, *, now: datetime | None = None
) -> LifetimeSeat:
    """Webhook подтвердил оплату места: номер, доступ, событие. Коммит — за вызывающим."""
    now = now or _utcnow()
    settings = get_settings()
    _lock(session)
    session.flush()  # сессии бота/тестов — autoflush=False: резерв должен быть виден
    user = session.get(BotUser, payment.user_id)
    if user is None:
        raise ValueError(f"payment {payment.id} references missing user {payment.user_id}")

    seat = session.scalar(select(LifetimeSeat).where(LifetimeSeat.payment_id == payment.id))
    if seat is None:
        # Резерва нет (ручная правка базы, старый код): место всё равно выдаём —
        # деньги уже списаны. Цена — из самого платежа.
        logger.error("lifetime payment %s has no reservation, creating seat", payment.order_id)
        seat = LifetimeSeat(
            user_id=user.id,
            payment_id=payment.id,
            status=STATUS_RESERVED,
            stage=0,
            price_usd=Decimal("0"),
            price_kgs=payment.amount,
            origin=ORIGIN_SEAT_PAYMENT,
        )
        session.add(seat)

    existing = active_seat(session, user.id)
    if existing is not None and existing.id != seat.id:
        # Оплатил место второй раз (две ссылки). Второго места не даём — деньги
        # возвращает владелец вручную через поддержку Finik.
        logger.error(
            "user %s paid lifetime twice (seat #%s, order %s) — refund manually",
            user.telegram_id,
            existing.seat_no,
            payment.order_id,
        )
        seat.status = STATUS_REVOKED
        seat.revoked_at = now
        seat.note = "повторная оплата — вернуть деньги"
        return existing
    if seat.status == STATUS_ACTIVE:  # повтор webhook — webhook уже отсекает, страховка
        return seat

    seat.seat_no = _next_seat_no(session)
    if seat.seat_no > settings.lifetime_seats_total:
        logger.error(
            "lifetime seats oversold: seat #%s > %s (order %s) — access granted anyway",
            seat.seat_no,
            settings.lifetime_seats_total,
            payment.order_id,
        )
    seat.status = STATUS_ACTIVE
    seat.activated_at = now
    seat.reserved_until = None
    grant_lifetime_access(session, user, payment=payment, now=now)
    log_event(
        session,
        user.id,
        EVENT_PAID,
        {
            "order_id": payment.order_id,
            "plan_code": LIFETIME_PLAN_CODE,
            "seat_no": seat.seat_no,
            "stage": seat.stage,
            "price_usd": str(seat.price_usd),
        },
    )
    return seat


def grant_manual_seat(
    session: Session,
    user: BotUser,
    *,
    price_usd: Decimal = Decimal("0"),
    price_kgs: Decimal = Decimal("0"),
    note: str | None = None,
    now: datetime | None = None,
) -> LifetimeSeat:
    """Ручная выдача места (оплата наличными/переводом, подарок, потерянный webhook)."""
    now = now or _utcnow()
    _lock(session)
    if user.id is None:
        session.flush()
    existing = active_seat(session, user.id)
    if existing is not None:
        return existing
    seat = LifetimeSeat(
        user_id=user.id,
        status=STATUS_ACTIVE,
        seat_no=_next_seat_no(session),
        stage=0,
        price_usd=price_usd,
        price_kgs=price_kgs,
        origin=ORIGIN_SEAT_MANUAL,
        activated_at=now,
        note=note,
    )
    session.add(seat)
    grant_lifetime_access(session, user, now=now)
    return seat


def revoke_seat(
    session: Session, user: BotUser, *, reason: str, now: datetime | None = None
) -> LifetimeSeat | None:
    """Снимает место: гасит пожизненные блоки и возвращает горизонт к оплаченному.

    Номер места не освобождается (номера не переиспользуются — иначе «№ 17»
    сменил бы владельца). Из группы основателей вызывающий удаляет сам
    (`telegram.kick_chat_member`), если она настроена.
    """
    now = now or _utcnow()
    session.flush()
    seat = active_seat(session, user.id)
    if seat is None:
        return None
    seat.status = STATUS_REVOKED
    seat.revoked_at = now
    seat.note = reason
    for block in session.scalars(
        select(AccessBlock).where(
            AccessBlock.user_id == user.id,
            AccessBlock.origin == ORIGIN_LIFETIME,
            AccessBlock.ends_at > now,
        )
    ):
        block.ends_at = now
    session.flush()
    rest = session.scalar(
        select(func.max(AccessBlock.ends_at)).where(AccessBlock.user_id == user.id)
    )
    rest = _as_aware(rest)
    user.subscription_expires_at = rest if rest is not None and rest > now else now
    return seat


def may_join_group(session: Session, telegram_id: int, now: datetime | None = None) -> bool:
    """Одобрить ли заявку в группу основателей; отмечает время вступления."""
    now = now or _utcnow()
    seat = session.scalar(
        select(LifetimeSeat)
        .join(BotUser, BotUser.id == LifetimeSeat.user_id)
        .where(BotUser.telegram_id == telegram_id, LifetimeSeat.status == STATUS_ACTIVE)
    )
    if seat is None:
        return False
    if seat.group_joined_at is None:
        seat.group_joined_at = now
    return True
