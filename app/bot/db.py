"""Sync-хелперы БД для бота.

Каждая функция открывает собственную SessionLocal и возвращает простые DTO,
а не ORM-объекты: вызывающий код (aiogram) работает через asyncio.to_thread,
и сессия не должна пересекать границу потока.
"""

from __future__ import annotations

import hashlib
import logging
import secrets
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Callable, TypeVar

from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError

from app.bot.digest import DIGEST_PAGE, DIGEST_TTL_MINUTES, batch_age_minutes, order_digest
from app.bot.matching import (
    PendingNotification,
    build_pending,
    build_source_url,
    load_model_names,
    market_estimate,
)
from app.bot.matching import preview_for_filter as _preview_for_filter
from app.bot.showcase import get_showcase as _get_showcase
from app.bot.showcase import first_unseen_offset
from app.bot.showcase import page_for_chat as showcase_page
from app.core.config import get_settings
from app.db.session import SessionLocal
from app.models import (
    AdminLoginToken,
    BotUser,
    Brand,
    CarModel,
    Listing,
    Payment,
    SentNotification,
    Source,
    UserBlock,
    UserEvent,
    UserFilter,
)
from app.services import shown_listings
from app.services.blocklist import (
    KIND_BRAND,
    KIND_CITY,
    KIND_MODEL,
    MAX_BLOCKS_PER_USER,
    block_value,
)
from app.services.access_schedule import (
    ScheduleEntry,
    exceeds_horizon,
    full_speed_starts_at,
    schedule_for_user,
    tail_end,
)
from app.services.events import (
    EVENT_MENU_OPEN,
    EVENT_PAUSED,
    EVENT_PAYMENT_CREATED,
    EVENT_RESUMED,
    EVENT_START,
    EVENT_START_LINK,
    log_event,
)
from app.services.filter_brands import pack_brand_ids, unpack_brand_ids
from app.services.filter_models import filter_model_pairs, group_models_by_brand
from app.services.filter_presets import base_preset, find_preset, load_brand_groups
from app.services import lifetime
from app.services.plans import TIER_FULL, effective_tier, find_plan
from app.services.referral import (
    ReferralStats,
    attach_referrer,
    grant_due_bonuses,
    parse_deep_link,
    referral_stats,
)
from app.services.start_source import parse_source
from app.services.phones import phone_hash
from app.services.subscription import is_subscription_active
from app.services.trial import is_trial_active, start_trial, trial_used

logger = logging.getLogger(__name__)

_T = TypeVar("_T")


def _retry_on_user_insert_race(action: Callable[[], _T]) -> _T:
    """Повторяет операцию, если строку пользователя параллельно вставил сосед.

    Апдейты одного и того же НОВОГО юзера приходят пачкой (Telegram отдаёт
    накопленное сразу после перезапуска бота), обрабатываются параллельно в
    разных потоках, оба видят «юзера нет» и оба делают INSERT. Второй падает на
    уникальном `ix_bot_users_telegram_id`, aiogram роняет апдейт целиком — и
    человек, впервые написавший боту, не получает ответа. Ловили на проде
    08.08.2026 на первом же новом пользователе.

    Одной повторной попытки достаточно: к этому моменту строка соседа уже
    закоммичена, и повтор идёт по ветке «пользователь найден».
    """
    try:
        return action()
    except IntegrityError:
        logger.info("bot user insert race detected, retrying once")
        return action()


class FilterLimitError(Exception):
    """У пользователя уже максимум фильтров (bot_max_filters_per_user).

    Несёт и `used`: лимит снижали с 10 до 5, поэтому «7 из 5» — законное
    состояние, и сообщение о нём должно отличаться от «5 из 5».
    """

    def __init__(self, limit: int, used: int = 0) -> None:
        self.limit = limit
        self.used = used
        super().__init__(f"filter limit reached: {used}/{limit}")


class StaleFilterError(Exception):
    """Фильтр изменили в другом месте (бот ↔ сайт) после того, как его открыли.

    Сайт присылает `updated_at` того фильтра, что показывал человеку: молча
    затереть правку из бота хуже, чем попросить обновить страницу.
    """

    def __init__(self, filter_id: int) -> None:
        self.filter_id = filter_id
        super().__init__(f"filter {filter_id} changed elsewhere")


class DuplicateFilterError(Exception):
    """Такой же фильтр у пользователя уже есть.

    При лимите 5 слот стоит дорого: молча создать копию — значит списать слот
    ни за что (дублей в рассылке не будет, sent_notifications дедуплицирует по
    паре юзер+объявление).
    """

    def __init__(self, filter_id: int) -> None:
        self.filter_id = filter_id
        super().__init__(f"duplicate of filter {filter_id}")


@dataclass(slots=True)
class BrandDTO:
    id: int
    name: str


@dataclass(slots=True)
class ModelDTO:
    id: int
    name: str


@dataclass(slots=True)
class FilterModelDTO:
    """Выбранная модель фильтра с маркой — для панели, подписи и сайта."""

    brand_id: int
    id: int
    name: str
    brand_name: str


@dataclass(slots=True)
class FilterDTO:
    id: int
    brand_name: str | None  # None = любая марка
    model_name: str | None
    year_from: int | None
    year_to: int | None
    mileage_max_km: int | None
    price_max_usd: float | None
    below_market_only: bool
    below_market_percent: int | None
    skip_foreign: bool
    region: str | None
    brand_group: str | None = None
    price_min_usd: float | None = None
    below_market_min_usd: int | None = None
    max_age_years: int | None = None
    fuel_groups: str | None = None  # 'hybrid,electric'; None = все типы
    # id — для панели редактирования (предзаполнить выбор марки/модели).
    brand_id: int | None = None
    car_model_id: int | None = None
    # Несколько марок (services/filter_brands.py): id и имена в одном порядке.
    # У legacy-группы сюда разворачиваются её марки — при правке группа
    # сохраняется уже как набор марок.
    brand_ids: tuple[int, ...] = ()
    brand_names: tuple[str, ...] = ()
    # Версия строки для сайта (защита от одновременной правки в боте и на сайте).
    updated_at: datetime | None = None
    # Модели (задача 102): пары «марка → модель», у legacy — одна из car_model_id.
    # Порядок — по марке, затем по имени модели.
    models: tuple[FilterModelDTO, ...] = ()
    car_model_ids: str | None = None

    def models_by_brand(self) -> list[tuple[str, list[str]]]:
        """(марка, её модели) в порядке марок фильтра — для `format_filter_line`."""
        if self.brand_ids:
            brands = list(zip(self.brand_ids, self.brand_names))
        elif self.brand_id is not None:
            brands = [(self.brand_id, self.brand_name or "")]
        else:
            brands = []
        return group_models_by_brand(brands, [(m.brand_id, m.brand_name, m.name) for m in self.models])


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def decide_access_status(
    is_member: bool | None,
    active_sub: bool,
    current: str = "revoked",
    active_trial: bool = False,
) -> tuple[str, bool]:
    """Целевой access_status и признак доступа.

    Три источника доступа, по убыванию приоритета: член группы (суперюзер) →
    активная платная подписка → активный триал. Приоритет важен не для доступа
    (он всё равно есть), а для честности статуса: по нему считается, кого
    догонять пейволом и кому слать напоминание о продлении.

    is_member=None — «проверить не удалось» (Telegram недоступен, бот выкинут из
    группы, неверный chat_id). Понижать статус в этом случае нельзя: matching.py
    шлёт только 'member'/активным 'subscriber'/'trial', поэтому один сбой
    get_chat_member молча отписал бы живого юзера от рассылки до его следующего
    сообщения боту. Держим прежний статус и пускаем по нему.
    """
    if is_member is None:
        return current, current == "member" or active_sub or active_trial
    if is_member:
        return "member", True
    if active_sub:
        return "subscriber", True
    if active_trial:
        return "trial", True
    return "revoked", False


def resolve_access(
    telegram_id: int,
    username: str | None,
    first_name: str | None,
    is_member: bool | None,
) -> bool:
    """Апсерт пользователя с защитой от гонки вставки (см. `_retry_on_user_insert_race`)."""
    return _retry_on_user_insert_race(
        lambda: _resolve_access_once(telegram_id, username, first_name, is_member)
    )


def _resolve_access_once(
    telegram_id: int,
    username: str | None,
    first_name: str | None,
    is_member: bool | None,
) -> bool:
    """Апсертит пользователя, синхронизирует access_status и возвращает доступ.

    access_status держим правдивым для matching.py (тот не может звать Telegram):
    член группы → 'member' (суперюзер), не член но с активной подпиской →
    'subscriber', иначе → 'revoked'. Пишем в БД только при изменении статуса/
    идентити — у болтливых юзеров это чаще всего no-op на чтение. Подписку читаем
    свежей (дёшево), чтобы доступ открывался сразу после оплаты (webhook уже
    выставил 'subscriber').
    """
    with SessionLocal() as session:
        user = session.scalar(select(BotUser).where(BotUser.telegram_id == telegram_id))
        created = user is None
        if created:
            user = BotUser(telegram_id=telegram_id, username=username, first_name=first_name)
            session.add(user)

        # У свежедобавленного user access_status ещё None (column default ставится
        # на INSERT) — для новичка «прежний статус» = отсутствие доступа.
        desired, has_access = decide_access_status(
            is_member,
            is_subscription_active(user),
            user.access_status or "revoked",
            is_trial_active(user),
        )

        changed = (
            created
            or user.access_status != desired
            or user.username != username
            or user.first_name != first_name
            or not user.is_active
        )
        if changed:
            user.username = username
            user.first_name = first_name
            user.is_active = True
            user.access_status = desired
            user.last_access_check_at = _utcnow()
            session.commit()
        return has_access


@dataclass(slots=True)
class SubscriptionInfo:
    access_status: str
    expires_at: datetime | None
    active: bool
    trial_active: bool = False
    trial_expires_at: datetime | None = None
    trial_used: bool = False
    # Скорость уведомлений прямо сейчас и расписание её изменений: у человека
    # может быть оплачено `[с отставанием до 30.08][полная до 29.09]`, и одной
    # датой это не рассказать — а рассказать обязательно, иначе купивший дорогой
    # тариф прочтёт первый тихий час как обман.
    tier: str = TIER_FULL
    schedule: tuple[ScheduleEntry, ...] = ()
    full_speed_from: datetime | None = None
    paused_at: datetime | None = None
    # Номер места «Основателя» (пожизненный доступ); None — места нет.
    lifetime_seat_no: int | None = None


def get_subscription_info(telegram_id: int) -> SubscriptionInfo | None:
    with SessionLocal() as session:
        user = session.scalar(select(BotUser).where(BotUser.telegram_id == telegram_id))
        if user is None:
            return None
        now = _utcnow()
        entries = schedule_for_user(session, user.id, now)
        active_block_tier = next(
            (entry.tier for entry in entries if entry.starts_at <= now < entry.ends_at), None
        )
        return SubscriptionInfo(
            access_status=user.access_status,
            expires_at=user.subscription_expires_at,
            active=is_subscription_active(user, now),
            trial_active=is_trial_active(user, now),
            trial_expires_at=user.trial_expires_at,
            trial_used=trial_used(user),
            tier=effective_tier(user, active_block_tier, now),
            schedule=tuple(entries),
            full_speed_from=full_speed_starts_at(entries),
            paused_at=user.paused_at,
            lifetime_seat_no=seat.seat_no if (seat := lifetime.active_seat(session, user.id)) else None,
        )


def lifetime_sale_snapshot() -> lifetime.SaleState:
    """Состояние продажи мест «Основатель» — для кнопки и экрана /subscribe."""
    with SessionLocal() as session:
        return lifetime.sale_state(session)


def create_lifetime_payment(telegram_id: int) -> lifetime.LifetimeDraft:
    """Резерв места + pending-платёж (цена — из этапа, НЕ из кнопки)."""
    with SessionLocal() as session:
        user = session.scalar(select(BotUser).where(BotUser.telegram_id == telegram_id))
        if user is None:
            raise LookupError(f"bot user {telegram_id} is not registered")
        draft = lifetime.reserve_seat(session, user)
        session.commit()
        return draft


def lifetime_join_allowed(telegram_id: int) -> bool:
    """Заявка в группу основателей: одобрять только владельцев места."""
    with SessionLocal() as session:
        allowed = lifetime.may_join_group(session, telegram_id)
        session.commit()
        return allowed


@dataclass(slots=True)
class PaymentDraft:
    """Итог выбора плана: либо заведённый платёж с датами, либо отказ.

    Даты считаются ДО оплаты и одним расчётом с расписанием: человек должен
    увидеть «полная скорость с 30.08» на экране подтверждения, а не выяснять
    после списания, почему уведомления идут медленно.
    """

    ok: bool
    plan_code: str
    order_id: str | None = None
    # Когда начнутся купленные дни: now, если доступа нет, иначе — конец уже
    # оплаченного (блоки строго в хвост, понижения «прямо сейчас» не бывает).
    starts_at: datetime | None = None
    # Купленные дни начинаются прямо сейчас (доступа не было) — от этого зависит
    # весь текст подтверждения: «доступ до …» против «встанет следом с …».
    starts_now: bool = False
    access_until: datetime | None = None
    # Что оплачено сейчас — чтобы сказать «ничего не сгорает» предметно.
    schedule_before: tuple[ScheduleEntry, ...] = ()
    trial_expires_at: datetime | None = None
    # Заполнено ТОЛЬКО при отказе: доступ уже оплачен дальше горизонта.
    horizon_until: datetime | None = None


def create_pending_payment(telegram_id: int, *, plan_code: str) -> PaymentDraft:
    """Заводит pending-платёж по коду плана и возвращает даты для подтверждения.

    Сумма, срок и код плана берутся ИЗ РЕЕСТРА (`services/plans.py`), никогда из
    данных клиента: callback приходит из чата, где кнопку можно нажать и через
    неделю, и подменить в ней цену не должно быть возможности.

    Отказ по горизонту (`ok=False`) выдаётся ДО создания платежа — иначе вышло бы
    «деньги взяли, дни не встали»: горизонт мы всё равно не сдвинем дальше
    разрешённого, а возвратов у нас нет.
    """
    plan = find_plan(plan_code)
    if plan is None:  # защита: хендлер уже проверил код кнопки
        raise LookupError(f"unknown plan code {plan_code!r}")
    settings = get_settings()
    with SessionLocal() as session:
        user = session.scalar(select(BotUser).where(BotUser.telegram_id == telegram_id))
        if user is None:
            raise LookupError(f"bot user {telegram_id} is not registered")
        now = _utcnow()
        if exceeds_horizon(
            user,
            plan.days,
            max_horizon_days=settings.subscription_max_horizon_days,
            now=now,
        ):
            return PaymentDraft(
                ok=False,
                plan_code=plan.code,
                horizon_until=user.subscription_expires_at,
                schedule_before=tuple(schedule_for_user(session, user.id, now)),
            )

        starts_at = tail_end(user, now)
        order_id = str(uuid.uuid4())  # Finik ждёт UUID (с дефисами), не hex
        session.add(
            Payment(
                user_id=user.id,
                order_id=order_id,
                amount=plan.price_kgs,
                currency="KGS",
                period_days=plan.days,
                plan_code=plan.code,
                status="pending",
            )
        )
        log_event(
            session,
            user.id,
            EVENT_PAYMENT_CREATED,
            {"order_id": order_id, "plan_code": plan.code, "tier": plan.tier},
        )
        draft = PaymentDraft(
            ok=True,
            plan_code=plan.code,
            order_id=order_id,
            starts_at=starts_at,
            starts_now=starts_at <= now,
            access_until=starts_at + timedelta(days=plan.days),
            schedule_before=tuple(schedule_for_user(session, user.id, now)),
            trial_expires_at=user.trial_expires_at if is_trial_active(user, now) else None,
        )
        session.commit()
        return draft


def payment_reusable(order_id: str, draft: PaymentDraft) -> bool:
    """Можно ли снова отдать ссылку этого платежа вместо нового (п. К8).

    Только если он всё ещё `pending` и даты подтверждения не устарели: после
    оплаты другого заказа, бонуса или ручного продления хвост расписания
    сдвинулся — тогда новый платёж с честными датами.
    """
    with SessionLocal() as session:
        row = session.execute(
            select(Payment.status, BotUser)
            .join(BotUser, Payment.user_id == BotUser.id)
            .where(Payment.order_id == order_id)
        ).first()
        if row is None or row[0] != "pending":
            return False
        tail = tail_end(row[1], _utcnow())
        if draft.starts_now:
            return tail <= _utcnow()
        return draft.starts_at is not None and tail == _as_aware(draft.starts_at)


# --------------------------------------------------------------------------
# Онбординг, триал, рефералка
# --------------------------------------------------------------------------


@dataclass(slots=True)
class StartInfo:
    """Что нужно /start-у, чтобы выбрать ветку онбординга."""

    access_status: str
    trial_used: bool
    trial_active: bool
    trial_expires_at: datetime | None
    subscription_active: bool
    referrer_attached: bool  # пришёл по чужой ссылке, и она засчиталась
    first_start: bool


@dataclass(slots=True)
class TrialActivation:
    ok: bool  # триал только что выдан
    expires_at: datetime | None = None
    already_used: bool = False
    # Кого поздравить с бонусом (реферер получает дни в этот же момент).
    referrer_chat_id: int | None = None
    referrer_bonus_days: int = 0


@dataclass(slots=True)
class InviteInfo:
    invite_code: str
    invited_total: int
    qualified: int
    bonuses_granted: int
    friends_to_next_bonus: int
    limit_reached: bool = False


def handle_start(
    telegram_id: int,
    *,
    username: str | None,
    first_name: str | None,
    deep_link_payload: str | None = None,
) -> StartInfo:
    """Регистрация /start с защитой от гонки вставки (см. `_retry_on_user_insert_race`)."""
    return _retry_on_user_insert_race(
        lambda: _handle_start_once(
            telegram_id,
            username=username,
            first_name=first_name,
            deep_link_payload=deep_link_payload,
        )
    )


def _handle_start_once(
    telegram_id: int,
    *,
    username: str | None,
    first_name: str | None,
    deep_link_payload: str | None = None,
) -> StartInfo:
    """Регистрирует /start: событие воронки + привязка реферера.

    Пользователь к этому моменту уже создан AccessMiddleware (`resolve_access`),
    поэтому здесь только дополняем. Событие `start` пишем ОДИН раз на юзера —
    метрика «сколько стартовало бота» считает людей, а не нажатия.
    """
    with SessionLocal() as session:
        user = session.scalar(select(BotUser).where(BotUser.telegram_id == telegram_id))
        if user is None:  # гейт выключен/юзер удалён между апдейтами — создаём сами
            user = BotUser(telegram_id=telegram_id, username=username, first_name=first_name)
            session.add(user)
            session.flush()

        first_start = (
            session.scalar(
                select(UserEvent.id)
                .where(UserEvent.user_id == user.id, UserEvent.event == EVENT_START)
                .limit(1)
            )
            is None
        )
        source = parse_source(deep_link_payload)
        if first_start:
            log_event(session, user.id, EVENT_START, {"source": source} if source else None)
            if source and user.start_source is None:
                user.start_source = source
        if source:
            log_event(session, user.id, EVENT_START_LINK, {"source": source, "first": first_start})

        referrer_attached = False
        code = parse_deep_link(deep_link_payload)
        if code and get_settings().referral_enabled:
            referrer_attached = attach_referrer(session, user, code) is not None

        info = StartInfo(
            access_status=user.access_status,
            trial_used=trial_used(user),
            trial_active=is_trial_active(user),
            trial_expires_at=user.trial_expires_at,
            subscription_active=is_subscription_active(user),
            referrer_attached=referrer_attached,
            first_start=first_start,
        )
        session.commit()
        return info


def activate_trial(telegram_id: int) -> TrialActivation:
    """Выдаёт триал и сразу догоняет бонус пригласившему.

    Бонус начисляется именно здесь, а не по клику по ссылке: клик бесплатен, а
    активация триала одноразова (см. `services/referral.py`).
    """
    settings = get_settings()
    with SessionLocal() as session:
        user = session.scalar(select(BotUser).where(BotUser.telegram_id == telegram_id))
        if user is None:
            raise LookupError(f"bot user {telegram_id} is not registered")
        expires = start_trial(session, user, days=settings.trial_days)
        if expires is None:
            return TrialActivation(ok=False, already_used=True)

        result = TrialActivation(ok=True, expires_at=expires)
        if user.referrer_id is not None and settings.referral_enabled:
            referrer = session.get(BotUser, user.referrer_id)
            if referrer is not None:
                bonuses = grant_due_bonuses(
                    session,
                    referrer,
                    friends_per_bonus=settings.referral_friends_per_bonus,
                    bonus_days=settings.referral_bonus_days,
                    max_bonuses=settings.referral_max_bonuses,
                )
                if bonuses:
                    result.referrer_chat_id = referrer.telegram_id
                    result.referrer_bonus_days = bonuses * settings.referral_bonus_days
        session.commit()
        return result


def get_invite_info(telegram_id: int) -> InviteInfo:
    settings = get_settings()
    with SessionLocal() as session:
        user = session.scalar(select(BotUser).where(BotUser.telegram_id == telegram_id))
        if user is None:
            raise LookupError(f"bot user {telegram_id} is not registered")
        stats: ReferralStats = referral_stats(
            session,
            user,
            friends_per_bonus=settings.referral_friends_per_bonus,
            max_bonuses=settings.referral_max_bonuses,
        )
        session.commit()  # ensure_invite_code мог выдать код
        return InviteInfo(
            invite_code=stats.invite_code,
            invited_total=stats.invited_total,
            qualified=stats.qualified,
            bonuses_granted=stats.bonuses_granted,
            friends_to_next_bonus=stats.friends_to_next_bonus,
            limit_reached=stats.limit_reached,
        )


def get_showcase(
    chat_id: int, offset: int = 0, *, skip_seen: bool = False
) -> tuple[list[PendingNotification], int | None]:
    """Страница витрины «лучшие сейчас» для чата (см. `bot/showcase.py`).

    `skip_seen` — начать с первой машины, которую этому чату ещё не показывали
    (повторное «Лучшее сейчас» даёт новые, а не те же три).
    """
    settings = get_settings()
    items = _get_showcase(
        SessionLocal,
        min_samples=settings.bot_below_avg_min_samples,
        max_below_percent=settings.bot_max_below_market_percent,
        max_age_years=settings.bot_showcase_max_age_years,
    )
    if skip_seen:
        offset = first_unseen_offset(items, chat_id)
    return showcase_page(items, chat_id, offset)


def refresh_showcase() -> None:
    """Пересчёт витрины сейчас — прогрев из цикла бота (poller)."""
    settings = get_settings()
    _get_showcase(
        SessionLocal,
        min_samples=settings.bot_below_avg_min_samples,
        max_below_percent=settings.bot_max_below_market_percent,
        max_age_years=settings.bot_showcase_max_age_years,
        refresh=True,
        verify=verify_showcase_item,
    )


def verify_showcase_item(item: PendingNotification) -> bool | None:
    """Живо ли объявление витрины на источнике (тот же запрос, что у «Все фото»).

    Снятое — сразу в базу (`mark_listing_gone`): узнаём раньше сверки, и оно
    уходит заодно из «ниже рынка». Сбой запроса — None: «не знаем» ≠ «снято».
    """
    from app.bot import photos  # без цикла импорта: photos не знает про db

    with SessionLocal() as session:
        row = session.execute(
            select(Listing.external_id, Source.name)
            .join(Source, Listing.source_id == Source.id)
            .where(Listing.id == item.listing_id)
        ).first()
    if row is None:
        return False
    external_id, source_name = row
    if not photos.can_fetch(source_name):
        return None
    try:
        photos.fetch_card(source_name, external_id, item.url)
    except photos.ListingGone as gone:
        mark_listing_gone(item.listing_id, gone.reason, gone.status_id)
        return False
    except Exception:
        logger.warning("showcase verify failed for listing %s", item.listing_id, exc_info=True)
        return None
    return True


def list_brands() -> list[BrandDTO]:
    allowed = get_settings().allowed_brand_list
    with SessionLocal() as session:
        brands = session.scalars(
            select(Brand).where(Brand.name.in_(allowed)).order_by(Brand.name)
        ).all()
        return [BrandDTO(id=brand.id, name=brand.name) for brand in brands]


def list_models(brand_id: int) -> list[ModelDTO]:
    with SessionLocal() as session:
        models = session.scalars(
            select(CarModel).where(CarModel.brand_id == brand_id).order_by(CarModel.name)
        ).all()
        return [ModelDTO(id=model.id, name=model.name) for model in models]


@dataclass(slots=True)
class CatalogModelDTO:
    brand_id: int
    id: int
    name: str


def list_catalog_models() -> list[CatalogModelDTO]:
    """Все модели марок бота — для поиска текстом в панели фильтра (задача 102 п.4)."""
    allowed = get_settings().allowed_brand_list
    with SessionLocal() as session:
        rows = session.execute(
            select(CarModel.brand_id, CarModel.id, CarModel.name)
            .join(Brand, Brand.id == CarModel.brand_id)
            .where(Brand.name.in_(allowed))
            .order_by(CarModel.name)
        ).all()
        return [CatalogModelDTO(brand_id=row[0], id=row[1], name=row[2]) for row in rows]


def _filter_signature(user_filter: UserFilter) -> tuple:
    """Значимые поля фильтра — для сравнения «это тот же самый фильтр».

    `enabled` и `id` не входят: сравниваем НАСТРОЙКУ, а не строку.
    """
    return (
        user_filter.brand_id,
        user_filter.car_model_id,
        user_filter.year_from,
        user_filter.year_to,
        user_filter.mileage_max_km,
        float(user_filter.price_max_usd) if user_filter.price_max_usd is not None else None,
        user_filter.below_market_only,
        user_filter.below_market_percent,
        user_filter.skip_foreign,
        user_filter.region,
        user_filter.brand_group,
        user_filter.max_age_years,
        user_filter.fuel_groups,
        user_filter.brand_ids,
        float(user_filter.price_min_usd) if user_filter.price_min_usd is not None else None,
        user_filter.below_market_min_usd,
        user_filter.car_model_ids,
    )


def _filter_models(session, user_filter: UserFilter) -> tuple[FilterModelDTO, ...]:
    pairs = filter_model_pairs(user_filter)
    if not pairs:
        return ()
    rows = session.execute(
        select(CarModel.id, CarModel.name, CarModel.brand_id, Brand.name)
        .join(Brand, Brand.id == CarModel.brand_id)
        .where(CarModel.id.in_({model_id for _, model_id in pairs}))
    ).all()
    found = {row[0]: row for row in rows}
    models = [
        FilterModelDTO(brand_id=row[2], id=row[0], name=row[1], brand_name=row[3])
        for _, model_id in pairs
        if (row := found.get(model_id)) is not None
    ]
    models.sort(key=lambda m: (m.brand_name.lower(), m.name.lower()))
    return tuple(models)


def _filter_dto(session, user_filter: UserFilter) -> FilterDTO:
    brand = session.get(Brand, user_filter.brand_id) if user_filter.brand_id else None
    many = unpack_brand_ids(user_filter.brand_ids)
    if not many and user_filter.brand_group:
        many = tuple(sorted(load_brand_groups(session).get(user_filter.brand_group, ())))
    brand_rows = (
        session.execute(select(Brand.id, Brand.name).where(Brand.id.in_(many)).order_by(Brand.name)).all()
        if many
        else []
    )
    model = session.get(CarModel, user_filter.car_model_id) if user_filter.car_model_id else None
    models = _filter_models(session, user_filter)
    return FilterDTO(
        id=user_filter.id,
        brand_name=brand.name if brand else None,
        model_name=model.name if model else None,
        year_from=user_filter.year_from,
        year_to=user_filter.year_to,
        mileage_max_km=user_filter.mileage_max_km,
        price_max_usd=float(user_filter.price_max_usd)
        if user_filter.price_max_usd is not None
        else None,
        price_min_usd=float(user_filter.price_min_usd)
        if user_filter.price_min_usd is not None
        else None,
        below_market_min_usd=user_filter.below_market_min_usd,
        below_market_only=user_filter.below_market_only,
        below_market_percent=user_filter.below_market_percent,
        skip_foreign=user_filter.skip_foreign,
        region=user_filter.region,
        brand_group=user_filter.brand_group,
        max_age_years=user_filter.max_age_years,
        fuel_groups=user_filter.fuel_groups,
        brand_id=user_filter.brand_id,
        car_model_id=user_filter.car_model_id,
        brand_ids=tuple(row.id for row in brand_rows),
        brand_names=tuple(row.name for row in brand_rows),
        updated_at=user_filter.updated_at,
        models=models,
        car_model_ids=user_filter.car_model_ids,
    )


@dataclass(slots=True)
class FiltersQuota:
    used: int
    limit: int

    @property
    def can_add(self) -> bool:
        return self.used < self.limit

    @property
    def over_limit(self) -> bool:
        """Фильтров больше лимита — наследие прежнего лимита 10, не ошибка."""
        return self.used > self.limit

    @property
    def to_delete(self) -> int:
        """Сколько удалить, чтобы снова можно было добавлять."""
        return max(self.used - self.limit + 1, 0)


def _count_filters(session, user_id: int) -> int:
    return session.scalar(
        select(func.count())
        .select_from(UserFilter)
        .where(UserFilter.user_id == user_id, UserFilter.enabled.is_(True))
    ) or 0


def filters_quota(telegram_id: int) -> FiltersQuota:
    """Занято/можно фильтров (для незнакомого юзера — 0 из лимита)."""
    limit = get_settings().bot_max_filters_per_user
    with SessionLocal() as session:
        user = session.scalar(select(BotUser).where(BotUser.telegram_id == telegram_id))
        used = _count_filters(session, user.id) if user is not None else 0
        return FiltersQuota(used=used, limit=limit)


def list_filters(telegram_id: int) -> list[FilterDTO]:
    with SessionLocal() as session:
        user = session.scalar(select(BotUser).where(BotUser.telegram_id == telegram_id))
        if user is None:
            return []
        filters = session.scalars(
            select(UserFilter)
            .where(UserFilter.user_id == user.id, UserFilter.enabled.is_(True))
            .order_by(UserFilter.id)
        ).all()
        return [_filter_dto(session, item) for item in filters]


def create_filter(
    telegram_id: int,
    *,
    brand_id: int | None,
    car_model_id: int | None,
    year_from: int | None,
    year_to: int | None,
    mileage_max_km: int | None,
    price_max_usd: float | None,
    below_market_only: bool,
    below_market_percent: int | None = None,
    skip_foreign: bool = False,
    region: str | None = None,
    brand_group: str | None = None,
    max_age_years: int | None = None,
    fuel_groups: str | None = None,
    brand_ids: str | None = None,
    price_min_usd: float | None = None,
    below_market_min_usd: int | None = None,
    car_model_ids: str | None = None,
) -> FilterDTO:
    with SessionLocal() as session:
        user = session.scalar(select(BotUser).where(BotUser.telegram_id == telegram_id))
        if user is None:
            raise LookupError(f"bot user {telegram_id} is not registered")
        limit = get_settings().bot_max_filters_per_user
        current = _count_filters(session, user.id)
        if current >= limit:
            raise FilterLimitError(limit, current)
        _check_duplicate(
            session,
            user.id,
            (
                brand_id,
                car_model_id,
                year_from,
                year_to,
                mileage_max_km,
                float(price_max_usd) if price_max_usd is not None else None,
                below_market_only,
                below_market_percent,
                skip_foreign,
                region,
                brand_group,
                max_age_years,
                fuel_groups,
                brand_ids,
                float(price_min_usd) if price_min_usd is not None else None,
                below_market_min_usd,
                car_model_ids,
            ),
        )
        user_filter = UserFilter(
            user_id=user.id,
            brand_id=brand_id,
            car_model_id=car_model_id,
            year_from=year_from,
            year_to=year_to,
            mileage_max_km=mileage_max_km,
            price_max_usd=Decimal(str(price_max_usd)) if price_max_usd is not None else None,
            below_market_only=below_market_only,
            below_market_percent=below_market_percent,
            skip_foreign=skip_foreign,
            region=region,
            brand_group=brand_group,
            max_age_years=max_age_years,
            fuel_groups=fuel_groups,
            brand_ids=brand_ids,
            price_min_usd=Decimal(str(price_min_usd)) if price_min_usd is not None else None,
            below_market_min_usd=below_market_min_usd,
            car_model_ids=car_model_ids,
        )
        session.add(user_filter)
        session.commit()
        return _filter_dto(session, user_filter)


def _check_duplicate(session, user_id: int, candidate: tuple, exclude_id: int | None = None) -> None:
    existing = session.scalars(
        select(UserFilter).where(UserFilter.user_id == user_id, UserFilter.enabled.is_(True))
    ).all()
    for item in existing:
        if item.id != exclude_id and _filter_signature(item) == candidate:
            raise DuplicateFilterError(item.id)


def get_filter(telegram_id: int, filter_id: int) -> FilterDTO | None:
    """Свой фильтр по id; None — нет такого (удалён) или чужой."""
    with SessionLocal() as session:
        user_filter = session.scalar(
            select(UserFilter)
            .join(BotUser, UserFilter.user_id == BotUser.id)
            .where(
                BotUser.telegram_id == telegram_id,
                UserFilter.id == filter_id,
                UserFilter.enabled.is_(True),
            )
        )
        return _filter_dto(session, user_filter) if user_filter is not None else None


def update_filter(
    telegram_id: int,
    filter_id: int,
    *,
    brand_id: int | None,
    car_model_id: int | None,
    year_from: int | None,
    year_to: int | None,
    mileage_max_km: int | None,
    price_max_usd: float | None,
    below_market_only: bool,
    below_market_percent: int | None = None,
    skip_foreign: bool = False,
    region: str | None = None,
    brand_group: str | None = None,
    max_age_years: int | None = None,
    fuel_groups: str | None = None,
    brand_ids: str | None = None,
    price_min_usd: float | None = None,
    below_market_min_usd: int | None = None,
    car_model_ids: str | None = None,
    expected_updated_at: datetime | None = None,
) -> FilterDTO:
    """Правка готового фильтра (панель, /edit_filter) — UPDATE той же строки.

    Не удалить+создать: так сохраняются `sent_notifications` (повторно то же
    объявление не придёт) и `created_at` — точка отсчёта фильтра, иначе правка
    фильтра обрушила бы на человека всё, что лежит в окне. Лимит фильтров тут не
    проверяется (слот уже занят), дубль — проверяется, кроме самого фильтра.
    LookupError — фильтра нет (удалили в другом окне) или он чужой.
    """
    with SessionLocal() as session:
        user_filter = session.scalar(
            select(UserFilter)
            .join(BotUser, UserFilter.user_id == BotUser.id)
            .where(
                BotUser.telegram_id == telegram_id,
                UserFilter.id == filter_id,
                UserFilter.enabled.is_(True),
            )
        )
        if user_filter is None:
            raise LookupError(f"filter {filter_id} of {telegram_id} not found")
        # Сайт: правку из бота после открытия формы не затираем (бот не передаёт).
        if expected_updated_at is not None and user_filter.updated_at is not None and (
            _as_aware(user_filter.updated_at) != _as_aware(expected_updated_at)
        ):
            raise StaleFilterError(user_filter.id)
        price = float(price_max_usd) if price_max_usd is not None else None
        _check_duplicate(
            session,
            user_filter.user_id,
            (
                brand_id,
                car_model_id,
                year_from,
                year_to,
                mileage_max_km,
                price,
                below_market_only,
                below_market_percent,
                skip_foreign,
                region,
                brand_group,
                max_age_years,
                fuel_groups,
                brand_ids,
                float(price_min_usd) if price_min_usd is not None else None,
                below_market_min_usd,
                car_model_ids,
            ),
            exclude_id=user_filter.id,
        )
        user_filter.brand_id = brand_id
        user_filter.car_model_id = car_model_id
        user_filter.year_from = year_from
        user_filter.year_to = year_to
        user_filter.mileage_max_km = mileage_max_km
        user_filter.price_max_usd = Decimal(str(price)) if price is not None else None
        user_filter.below_market_only = below_market_only
        user_filter.below_market_percent = below_market_percent
        user_filter.skip_foreign = skip_foreign
        user_filter.region = region
        user_filter.brand_group = brand_group
        user_filter.max_age_years = max_age_years
        user_filter.fuel_groups = fuel_groups
        user_filter.brand_ids = brand_ids
        user_filter.price_min_usd = (
            Decimal(str(price_min_usd)) if price_min_usd is not None else None
        )
        user_filter.below_market_min_usd = below_market_min_usd
        user_filter.car_model_ids = car_model_ids
        session.commit()
        return _filter_dto(session, user_filter)


def create_preset_filter(telegram_id: int, preset_code: str) -> FilterDTO:
    """Фильтр из пресета одной кнопкой. Ошибки — те же, что у `create_filter`.

    LookupError — и для незнакомого юзера, и для неизвестного кода (кнопка из
    старой истории чата после смены реестра).
    """
    preset = find_preset(preset_code)
    if preset is None:
        raise LookupError(f"unknown preset {preset_code!r}")
    # Группа пресета («Японцы») пишется набором марок, а не legacy-полем:
    # потом в панели можно снять лишнюю марку (решение владельца 10.11.2026).
    group_ids: tuple[int, ...] = ()
    if preset.brand_group:
        with SessionLocal() as session:
            group_ids = tuple(sorted(load_brand_groups(session).get(preset.brand_group, ())))
    return create_filter(
        telegram_id,
        brand_id=group_ids[0] if len(group_ids) == 1 else None,
        brand_ids=pack_brand_ids(group_ids),
        car_model_id=None,
        year_from=None,
        year_to=None,
        mileage_max_km=None,
        price_max_usd=preset.price_max_usd,
        below_market_only=True,
        below_market_percent=preset.below_market_percent,
        region=preset.region,
        # Марок группы в базе нет вовсе — остаётся legacy-группа (матчит пусто,
        # как и раньше), а не «все марки».
        brand_group=preset.brand_group if preset.brand_group and not group_ids else None,
        max_age_years=preset.max_age_years,
    )


def ensure_base_filter(telegram_id: int) -> FilterDTO | None:
    """Ставит базовый фильтр, если у человека нет НИ ОДНОГО; иначе None.

    Нужен там, где фильтр ставится не по прямой просьбе (триал в одно нажатие,
    кнопка в напоминании): свои фильтры человека не трогаем и слот не тратим.
    """
    if filters_quota(telegram_id).used:
        return None
    try:
        return create_preset_filter(telegram_id, base_preset().code)
    except (DuplicateFilterError, FilterLimitError):
        return None  # гонка двух нажатий: фильтр уже поставил соседний апдейт


def delete_filter(telegram_id: int, filter_id: int) -> bool:
    with SessionLocal() as session:
        user = session.scalar(select(BotUser).where(BotUser.telegram_id == telegram_id))
        if user is None:
            return False
        user_filter = session.scalar(
            select(UserFilter).where(UserFilter.id == filter_id, UserFilter.user_id == user.id)
        )
        if user_filter is None:
            return False
        session.delete(user_filter)
        session.commit()
        return True


# --------------------------------------------------------------------------
# Чёрный список
# --------------------------------------------------------------------------


@dataclass(slots=True)
class BlockDTO:
    id: int
    kind: str
    label: str


@dataclass(slots=True)
class BlockOptions:
    """Что можно запретить по конкретному объявлению (None = признака нет)."""

    brand_name: str | None
    model_name: str | None  # уже с маркой: «Toyota Camry»
    city: str | None


@dataclass(slots=True)
class BlockResult:
    ok: bool
    label: str = ""
    already: bool = False
    limit_reached: bool = False
    unavailable: bool = False  # у объявления нет такого признака (NULL в БД)
    block_id: int | None = None  # запрет (новый или уже бывший) — для «Вернуть»


def _block_labels(session, listing: Listing) -> dict[str, tuple[str, str]]:
    """kind -> (value, label) для того, что у объявления реально заполнено."""
    options: dict[str, tuple[str, str]] = {}
    brand = session.get(Brand, listing.brand_id) if listing.brand_id else None
    if brand is not None:
        options[KIND_BRAND] = (block_value(KIND_BRAND, brand_id=brand.id), brand.name)
    model = session.get(CarModel, listing.car_model_id) if listing.car_model_id else None
    if model is not None:
        label = f"{brand.name} {model.name}" if brand is not None else model.name
        options[KIND_MODEL] = (block_value(KIND_MODEL, car_model_id=model.id), label)
    city = (listing.city or "").strip()
    if city:
        options[KIND_CITY] = (block_value(KIND_CITY, city=city), city)
    return options


def was_sent_to(telegram_id: int, listing_id: int) -> bool:
    """Бот показывал это объявление этому человеку — рассылкой, превью фильтра или
    витриной (`services/shown_listings.py`). Проверка всех кнопок карточки."""
    with SessionLocal() as session:
        return shown_listings.was_shown_to(session, telegram_id, listing_id)


def mark_shown(telegram_id: int, listing_ids: list[int]) -> None:
    """Запомнить карточки витрины, показанные человеку (кнопки под ними)."""
    with SessionLocal() as session:
        shown_listings.mark_shown(session, telegram_id, listing_ids)
        session.commit()


def block_options(listing_id: int) -> BlockOptions | None:
    """Варианты для меню «не показывать такие»; None — объявление исчезло."""
    with SessionLocal() as session:
        listing = session.get(Listing, listing_id)
        if listing is None:
            return None
        options = _block_labels(session, listing)
        return BlockOptions(
            brand_name=options.get(KIND_BRAND, (None, None))[1],
            model_name=options.get(KIND_MODEL, (None, None))[1],
            city=options.get(KIND_CITY, (None, None))[1],
        )


def add_block_from_listing(telegram_id: int, listing_id: int, kind: str) -> BlockResult:
    """Заносит в чёрный список признак объявления (марку/модель/город).

    Идёт от объявления, а не от справочника: кнопка живёт под карточкой, и
    пользователю не нужно вспоминать, как называется марка в нашем каталоге.
    """
    with SessionLocal() as session:
        user = session.scalar(select(BotUser).where(BotUser.telegram_id == telegram_id))
        if user is None:
            raise LookupError(f"bot user {telegram_id} is not registered")
        listing = session.get(Listing, listing_id)
        if listing is None:
            return BlockResult(ok=False, unavailable=True)
        option = _block_labels(session, listing).get(kind)
        if option is None:
            return BlockResult(ok=False, unavailable=True)
        value, label = option

        existing = session.scalar(
            select(UserBlock).where(
                UserBlock.user_id == user.id, UserBlock.kind == kind, UserBlock.value == value
            )
        )
        if existing is not None:
            return BlockResult(ok=False, already=True, label=existing.label, block_id=existing.id)

        used = session.scalar(
            select(func.count()).select_from(UserBlock).where(UserBlock.user_id == user.id)
        ) or 0
        if used >= MAX_BLOCKS_PER_USER:
            return BlockResult(ok=False, limit_reached=True, label=label)

        block = UserBlock(user_id=user.id, kind=kind, value=value, label=label)
        session.add(block)
        session.commit()
        return BlockResult(ok=True, label=label, block_id=block.id)


def hide_from_listing(telegram_id: int, listing_id: int) -> BlockResult:
    """«Не то» под карточкой: запрет на модель объявления, без модели — на марку.

    Город одним тапом не скрываем: «не то» почти всегда про машину, а запрет
    города молча выключил бы все марки оттуда.
    """
    options = block_options(listing_id)
    if options is None:
        return BlockResult(ok=False, unavailable=True)
    if options.model_name is not None:
        kind = KIND_MODEL
    elif options.brand_name is not None:
        kind = KIND_BRAND
    else:
        return BlockResult(ok=False, unavailable=True)
    return add_block_from_listing(telegram_id, listing_id, kind)


def list_blocks(telegram_id: int) -> list[BlockDTO]:
    with SessionLocal() as session:
        user = session.scalar(select(BotUser).where(BotUser.telegram_id == telegram_id))
        if user is None:
            return []
        blocks = session.scalars(
            select(UserBlock).where(UserBlock.user_id == user.id).order_by(UserBlock.id)
        ).all()
        return [BlockDTO(id=item.id, kind=item.kind, label=item.label) for item in blocks]


def delete_block(telegram_id: int, block_id: int) -> bool:
    with SessionLocal() as session:
        user = session.scalar(select(BotUser).where(BotUser.telegram_id == telegram_id))
        if user is None:
            return False
        block = session.scalar(
            select(UserBlock).where(UserBlock.id == block_id, UserBlock.user_id == user.id)
        )
        if block is None:
            return False
        session.delete(block)
        session.commit()
        return True


@dataclass(frozen=True, slots=True)
class FilterSentStats:
    """Сколько фильтр прислал за период и лучший % ниже рынка среди присланного."""

    count: int
    best_percent: float | None


def filter_sent_stats(telegram_id: int, filter_id: int, days: int = 7) -> FilterSentStats:
    """Для карточки фильтра в /menu: «за 7 дней прислал N (лучшее - на X%)»."""
    since = _utcnow() - timedelta(days=days)
    with SessionLocal() as session:
        row = session.execute(
            select(func.count(SentNotification.id), func.max(SentNotification.below_market_percent))
            .join(BotUser, BotUser.id == SentNotification.user_id)
            .where(
                BotUser.telegram_id == telegram_id,
                SentNotification.filter_id == filter_id,
                SentNotification.sent_at >= since,
            )
        ).one()
        best = float(row[1]) if row[1] is not None and row[1] > 0 else None
        return FilterSentStats(count=int(row[0] or 0), best_percent=best)


def log_menu_open(telegram_id: int) -> None:
    """Событие `menu_open`: без него через месяц не решить, развивать меню или убирать."""
    with SessionLocal() as session:
        user = session.scalar(select(BotUser).where(BotUser.telegram_id == telegram_id))
        if user is None:
            return
        log_event(session, user.id, EVENT_MENU_OPEN)
        session.commit()


def issue_site_login_token(telegram_id: int) -> str | None:
    """Ссылка входа на сайт для любого пользователя бота (services/site_auth.py)."""
    from app.services.site_auth import issue_login_token

    with SessionLocal() as session:
        return issue_login_token(session, telegram_id)


def claim_site_login(nonce: str, telegram_id: int):
    """Открыли ссылку «Войти через Telegram» — закрепить запрос (services/site_tg_login.py)."""
    from app.services.site_tg_login import claim

    with SessionLocal() as session:
        return claim(session, nonce, telegram_id)


def answer_site_login(request_id: int, telegram_id: int, choice: str) -> str:
    """Выбран код (или «Не я») в сообщении входа на сайт."""
    from app.services.site_tg_login import answer

    with SessionLocal() as session:
        return answer(session, request_id, telegram_id, choice)


def issue_admin_login_token(telegram_id: int) -> str | None:
    """Выдаёт одноразовый токен входа в панель; None — если человек не админ.

    None означает «отказано» для любой причины (нет строки, нет флага) — вызов
    не должен различать «не админ» и «не пользователь»: и то и другое отвечает
    молчанием, иначе перебором можно узнать, кто админ.

    Ранее выданные неиспользованные токены гасим: запрос новой ссылки — это
    почти всегда «предыдущая куда-то делась», и оставлять её живой незачем.
    Сам токен возвращаем ЕДИНСТВЕННЫЙ раз, в базе только его sha256.
    """
    settings = get_settings()
    if not settings.admin_panel_enabled:
        return None

    with SessionLocal() as session:
        user = session.scalar(select(BotUser).where(BotUser.telegram_id == telegram_id))
        if user is None or not user.is_superuser:
            return None

        now = datetime.now(timezone.utc)
        session.execute(
            update(AdminLoginToken)
            .where(AdminLoginToken.user_id == user.id, AdminLoginToken.used_at.is_(None))
            .values(used_at=now)
        )
        token = secrets.token_urlsafe(32)
        session.add(
            AdminLoginToken(
                user_id=user.id,
                token_hash=hashlib.sha256(token.encode()).hexdigest(),
                expires_at=now + timedelta(minutes=settings.admin_login_token_ttl_minutes),
            )
        )
        session.commit()
        logger.info("Админ-вход: выдана ссылка пользователю %s", telegram_id)
        return token


@dataclass(slots=True)
class PauseResult:
    """Итог /pause или /play.

    `changed=False` — повтор команды (уже на паузе / уже включено): события не
    пишем и время паузы не сдвигаем, иначе повторный /pause «обнулял» бы
    давность, а журнал врал бы о числе уходов.
    `paused_at` — начало паузы (для /play — той, что сейчас закончилась).
    """

    changed: bool
    paused_at: datetime | None = None


def set_paused(telegram_id: int, paused: bool) -> PauseResult | None:
    """Ставит или снимает паузу. None — юзера нет в базе (не нажимал /start).

    Доступ и срок подписки пауза не трогает: оплаченное время идёт.
    """
    now = _utcnow()
    with SessionLocal() as session:
        user = session.scalar(select(BotUser).where(BotUser.telegram_id == telegram_id))
        if user is None:
            return None
        if paused:
            if user.paused_at is not None:
                return PauseResult(changed=False, paused_at=user.paused_at)
            user.paused_at = now
            log_event(session, user.id, EVENT_PAUSED)
            session.commit()
            return PauseResult(changed=True, paused_at=now)
        if user.paused_at is None:
            return PauseResult(changed=False)
        started = user.paused_at
        user.paused_at = None
        hours = (now - _as_aware(started)).total_seconds() / 3600
        log_event(session, user.id, EVENT_RESUMED, {"paused_hours": round(hours, 1)})
        session.commit()
        return PauseResult(changed=True, paused_at=started)


def _as_aware(value: datetime) -> datetime:
    """SQLite в тестах отдаёт naive-время; Postgres — с зоной."""
    return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)


@dataclass(slots=True)
class Gallery:
    """Что нужно кнопке «📷 Все фото»: ссылки и откуда их дотянуть, если нет."""

    listing_id: int
    urls: list[str]
    image_url: str | None
    source_name: str
    external_id: str
    url: str
    is_active: bool
    last_seen_at: datetime | None = None
    # Для строки «Связаться» под альбомом — как в заголовке карточки
    # (`messages.card_title` читает эти же поля).
    title: str | None = None
    brand_name: str | None = None
    model_name: str | None = None
    year: int | None = None
    price_usd: float | None = None
    seller_phone: str | None = None  # цифры; персональные данные — не логировать


def listing_gallery(listing_id: int) -> Gallery | None:
    with SessionLocal() as session:
        row = session.execute(
            select(Listing, Source.name, Brand.name, CarModel.name)
            .join(Source, Listing.source_id == Source.id)
            .outerjoin(Brand, Listing.brand_id == Brand.id)
            .outerjoin(CarModel, Listing.car_model_id == CarModel.id)
            .where(Listing.id == listing_id)
        ).first()
        if row is None:
            return None
        listing, source_name, brand_name, model_name = row
        return Gallery(
            listing_id=listing.id,
            urls=list(listing.image_urls or []),
            image_url=listing.image_url,
            source_name=source_name,
            external_id=listing.external_id,
            url=build_source_url(listing),
            is_active=listing.is_active,
            last_seen_at=listing.last_seen_at,
            title=listing.title,
            brand_name=brand_name,
            model_name=model_name,
            year=listing.year,
            price_usd=float(listing.current_price_usd)
            if listing.current_price_usd is not None
            else None,
            seller_phone=listing.seller_phone,
        )


def mark_listing_gone(listing_id: int, reason: str, status_id: int | None = None) -> bool:
    """Источник по нажатию «Все фото» сказал «снято» — база узнаёт раньше сверки.

    Та же запись, что у валидатора lalafo (`is_active=false` + строка в
    `listing_status_history` с причиной): так снятое раньше уходит из витрины и
    «ниже рынка». Вернёт объявление в строй обычный обход, если увидит его снова.
    False — уже неактивно или не найдено.
    """
    from app.services.sync import deactivate_by_card  # тяжёлый модуль — по требованию

    with SessionLocal() as session:
        listing = session.get(Listing, listing_id)
        if listing is None or not listing.is_active:
            return False
        deactivate_by_card(session, listing, reason=reason, status_id=status_id)
        session.commit()
        return True


def save_seller_phone(listing_id: int, phone: str | None) -> None:
    """Номер продавца, взятый по нажатию «Все фото» (None — продавец скрыл)."""
    values: dict = {"seller_phone": phone}
    digest = phone_hash(phone)  # bulk update минует событие ORM — признак считаем сами
    if digest is not None:
        values["seller_phone_hash"] = digest
    with SessionLocal() as session:
        session.execute(update(Listing).where(Listing.id == listing_id).values(**values))
        session.commit()


def save_gallery(listing_id: int, urls: list[str]) -> None:
    """Дописывает галерею, дотянутую по нажатию: следующее нажатие — бесплатное."""
    with SessionLocal() as session:
        session.execute(update(Listing).where(Listing.id == listing_id).values(image_urls=urls))
        session.commit()


def mark_user_blocked(telegram_id: int) -> None:
    with SessionLocal() as session:
        user = session.scalar(select(BotUser).where(BotUser.telegram_id == telegram_id))
        if user is not None:
            user.is_active = False
            session.commit()


def preview_for_filter(filter_id: int, exclude_ids=frozenset()) -> list[PendingNotification]:
    """Подборка «что уже есть» для только что созданного фильтра.

    `exclude_ids` — машины, которые чату уже показали (витрина в /start)."""
    settings = get_settings()
    with SessionLocal() as session:
        return _preview_for_filter(
            session,
            filter_id,
            limit=settings.bot_filter_preview_limit,
            max_age_hours=settings.bot_filter_preview_max_age_hours,
            factor=settings.bot_below_avg_factor,
            min_samples=settings.bot_below_avg_min_samples,
            delayed_lag_minutes=settings.delayed_tier_lag_minutes,
            max_below_percent=settings.bot_max_below_market_percent,
            exclude_listing_ids=frozenset(exclude_ids),
            require_photo=settings.bot_push_require_photo,
        )


# --- дайджест: кнопка «Показать с фото» --------------------------------------


def tag_digest_rows(batch_id: int, groups: list[tuple[int, list[int]]]) -> bool:
    """Ставит номер пачки строкам `sent_notifications`, ушедшим списком.

    Зовёт рассылка ДО отправки (`notifier.send_notifications(on_digest=…)`):
    кнопка под списком ищет его позиции по (пользователь, пачка, марка).
    """
    with SessionLocal() as session:
        user_ids = dict(
            session.execute(
                select(BotUser.telegram_id, BotUser.id).where(
                    BotUser.telegram_id.in_({chat_id for chat_id, _ in groups})
                )
            ).all()
        )
        for chat_id, listing_ids in groups:
            user_id = user_ids.get(chat_id)
            if user_id is None or not listing_ids:
                continue
            session.execute(
                update(SentNotification)
                .where(
                    SentNotification.user_id == user_id,
                    SentNotification.listing_id.in_(listing_ids),
                )
                .values(batch_id=batch_id)
            )
        session.commit()
    return True


DIGEST_OK = "ok"
DIGEST_EXPIRED = "expired"  # кнопке больше суток
DIGEST_GONE = "gone"  # всё оставшееся в списке снято с продажи
DIGEST_EMPTY = "empty"  # позиций дальше нет (повторное нажатие на старую кнопку)


@dataclass(slots=True)
class DigestPage:
    status: str
    notes: list[PendingNotification]
    next_offset: int | None = None
    remaining: int = 0  # сколько ещё активных до конца этого списка


def digest_page(telegram_id: int, batch_id: int, offset: int) -> DigestPage:
    """Следующие DIGEST_PAGE активных объявлений дайджеста — карточками с фото.

    Позиции списка — строки `sent_notifications` пользователя с этой пачкой в
    порядке `order_digest` (разделы по маркам, как в самом списке). Снятые
    пропускаем. % ниже рынка — сохранённый на момент отправки (как в строке
    списка), цену рынка и число образцов пересчитываем для подписи карточки.
    """
    if batch_age_minutes(batch_id, _utcnow()) > DIGEST_TTL_MINUTES:
        return DigestPage(status=DIGEST_EXPIRED, notes=[])
    settings = get_settings()
    with SessionLocal() as session:
        user = session.scalar(select(BotUser).where(BotUser.telegram_id == telegram_id))
        if user is None:
            return DigestPage(status=DIGEST_EMPTY, notes=[])
        rows = session.execute(
            select(SentNotification, Listing)
            .join(Listing, Listing.id == SentNotification.listing_id)
            .where(SentNotification.user_id == user.id, SentNotification.batch_id == batch_id)
        ).all()
        brand_names = {row.id: row.name for row in session.execute(select(Brand.id, Brand.name))}
        rows = order_digest(
            rows,
            key=lambda row: (
                brand_names.get(row[1].brand_id) if row[1].brand_id else None,
                row[0].below_market_percent,
                row[1].id,
            ),
        )
        window = rows[offset:]
        if not window:
            return DigestPage(status=DIGEST_EMPTY, notes=[])

        source_names = {row.id: row.name for row in session.execute(select(Source.id, Source.name))}
        model_names = load_model_names(session)
        notes: list[PendingNotification] = []
        consumed = 0
        for sent, listing in window:
            if len(notes) == DIGEST_PAGE:
                break
            consumed += 1
            if not listing.is_active:
                continue
            notes.append(
                build_pending(
                    listing,
                    chat_id=telegram_id,
                    filter_id=sent.filter_id or 0,
                    below_percent=float(sent.below_market_percent)
                    if sent.below_market_percent is not None
                    else None,
                    estimate=market_estimate(
                        session, listing, min_samples=settings.bot_below_avg_min_samples
                    ),
                    source_names=source_names,
                    brand_names=brand_names,
                    model_names=model_names,
                )
            )
        if not notes:
            return DigestPage(status=DIGEST_GONE, notes=[])
        rest = window[consumed:]
        remaining = sum(1 for _, listing in rest if listing.is_active)
        return DigestPage(
            status=DIGEST_OK,
            notes=notes,
            next_offset=offset + consumed if remaining else None,
            remaining=remaining,
        )
