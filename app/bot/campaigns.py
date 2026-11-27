"""Разовые рассылки и замеры объёма для решений по фильтрам (зовёт `cli.py`).

Sync, без aiogram: отправка — `services/telegram.send_message`, как у worker-а.
Рассылка по умолчанию — сухой прогон (размер сегмента и пример текста);
реальная отправка только с `--send`, только днём и строго один раз на человека
(событие в `user_events`): повторный запуск после обрыва досылает остальным.
"""

from __future__ import annotations

import logging
import time
from collections import Counter
from dataclasses import dataclass
from datetime import timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.bot.keyboards import base_filter_kb
from app.bot.matching import (
    BASIS_AVG,
    BASIS_MEDIAN,
    filter_matches,
    has_real_photo,
    is_plausible_discount,
    passes_below_market,
)
from app.bot.messages import burned_broadcast_text, nudge_filter_text
from app.bot.showcase import market_averages, market_estimates
from app.core.config import get_settings
from app.models import BotUser, Listing, Payment, UserEvent, UserFilter
from app.services.blocklist import load_block_sets
from app.services.events import log_event
from app.services.filter_presets import load_brand_groups, presets
from app.services.regions import is_foreign
from app.services.normalizer import MIN_PLAUSIBLE_PRICE_USD
from app.services.regions import LOCAL
from app.services.sync import utcnow
from app.services.telegram import SendOutcome, send_message

logger = logging.getLogger(__name__)

SEGMENT_BURNED = "burned"
SEGMENT_NO_FILTER = "no-filter"
SEGMENTS = (SEGMENT_BURNED, SEGMENT_NO_FILTER)

# Пауза между отправками: ~20/с при лимите Telegram ~30/с суммарно — с запасом
# на рассылку бота, которая идёт параллельно.
SEND_PAUSE_SECONDS = 0.05
WEEK = timedelta(days=7)


def _listings_published(session: Session, since) -> list[Listing]:
    """Всё, что появилось за окно, включая уже снятое: замер про поток рынка,
    а не про то, что ещё висит.

    Правила фото и правдоподобной скидки — те же, что у рассылки
    (`BOT_PUSH_REQUIRE_PHOTO`, `BOT_MAX_BELOW_MARKET_PERCENT`): замер и
    обещание «N машин по вашему фильтру» не должны считать то, что бот не шлёт.
    """
    settings = get_settings()
    listings = list(
        session.scalars(
            select(Listing).where(
                Listing.source_created_at >= since,
                Listing.current_price_usd.is_not(None),
                Listing.current_price_usd >= MIN_PLAUSIBLE_PRICE_USD,
            )
        ).all()
    )
    if settings.bot_push_require_photo:
        listings = [listing for listing in listings if has_real_photo(listing)]
    return listings


def _plausible(listing: Listing, avg: float | None) -> bool:
    if avg is None or avg <= 0:
        return True  # без средней скидки нет — нечего и отсекать
    percent = (1 - float(listing.current_price_usd) / avg) * 100
    return is_plausible_discount(percent, get_settings().bot_max_below_market_percent)


# --------------------------------------------------------------------------
# Замер объёма: сколько авто в сутки проходит порог / пресет
# --------------------------------------------------------------------------


@dataclass(slots=True)
class VolumeRow:
    label: str
    per_day: float


def preset_volume(session: Session, *, days: int) -> tuple[int, list[VolumeRow]]:
    """Сколько объявлений в сутки прошло бы базовый фильтр при 5/10/15/20% и каждый пресет.

    Нужен ДО смены порога базового фильтра: 20% выбраны как самый тихий из
    популярных вариантов, но тишина новичка — та же проблема, что и спам.
    Средняя — по текущей статистике (`market_average` берёт последнюю дату), то
    есть оценка «как было бы с сегодняшним рынком», а не точная история пушей.
    """
    settings = get_settings()
    since = utcnow() - timedelta(days=days)
    listings = _listings_published(session, since)
    averages = market_averages(session, listings, min_samples=settings.bot_below_avg_min_samples)
    brand_groups = load_brand_groups(session)

    rows: list[VolumeRow] = []
    for percent in (5, 10, 15, 20, 25):
        probe = UserFilter(region=LOCAL, below_market_only=True, below_market_percent=percent)
        count = sum(
            1
            for listing, avg in averages.items()
            if filter_matches(listing, probe, brand_groups)
            and passes_below_market(listing, probe, avg, factor=settings.bot_below_avg_factor)
            and _plausible(listing, avg)
        )
        rows.append(VolumeRow(f"КР, ниже рынка на {percent}%", count / days))
    for preset in presets():
        probe = UserFilter(
            region=preset.region,
            below_market_only=True,
            below_market_percent=preset.below_market_percent,
            price_max_usd=preset.price_max_usd,
            brand_group=preset.brand_group,
            max_age_years=preset.max_age_years,
        )
        count = sum(
            1
            for listing, avg in averages.items()
            if filter_matches(listing, probe, brand_groups)
            and passes_below_market(listing, probe, avg, factor=settings.bot_below_avg_factor)
            and _plausible(listing, avg)
        )
        rows.append(VolumeRow(f"пресет «{preset.summary}»", count / days))
    return len(listings), rows


@dataclass(slots=True)
class BasisRow:
    label: str
    avg_per_day: float
    median_per_day: float


def market_basis_volume(session: Session, *, days: int) -> tuple[int, list[BasisRow]]:
    """Средняя против медианы: сколько «ниже рынка» в сутки по КР при каждой базе.

    Замер к решению п. 1.5 плана 22.10.2026 — только чтение. Строки порогов —
    как в `preset_volume`; «мусор» — скидка выше BOT_MAX_BELOW_MARKET_PERCENT
    (её бот не шлёт ни при какой базе); «меняют ответ» — объявления, которые
    проходят базовый порог при одной базе и не проходят при другой.
    """
    settings = get_settings()
    since = utcnow() - timedelta(days=days)
    listings = [item for item in _listings_published(session, since) if not is_foreign(item.city)]
    min_samples = settings.bot_below_avg_min_samples
    by_basis = {
        basis: {
            listing: estimate.avg_usd if estimate is not None else None
            for listing, estimate in market_estimates(
                session, listings, min_samples=min_samples, basis=basis
            ).items()
        }
        for basis in (BASIS_AVG, BASIS_MEDIAN)
    }

    def below(listing: Listing, price: float | None) -> float | None:
        if price is None or price <= 0:
            return None
        return (1 - float(listing.current_price_usd) / price) * 100

    def count(basis: str, predicate) -> float:
        return sum(
            1 for listing, price in by_basis[basis].items() if predicate(below(listing, price))
        ) / days

    max_percent = settings.bot_max_below_market_percent
    rows: list[BasisRow] = []
    for percent in (5, 10, 15, 20, 25):
        def passes(value, percent=percent):
            return value is not None and percent <= value <= max_percent

        rows.append(
            BasisRow(
                f"ниже рынка на {percent}%+",
                count(BASIS_AVG, passes),
                count(BASIS_MEDIAN, passes),
            )
        )

    def junk(value):
        return value is not None and value > max_percent

    rows.append(BasisRow(f"мусор: скидка > {max_percent:g}%", count(BASIS_AVG, junk), count(BASIS_MEDIAN, junk)))
    base = settings.bot_base_filter_percent

    def base_passes(value):
        return value is not None and base <= value <= max_percent

    only_avg = sum(
        1
        for listing in listings
        if base_passes(below(listing, by_basis[BASIS_AVG].get(listing)))
        and not base_passes(below(listing, by_basis[BASIS_MEDIAN].get(listing)))
    )
    only_median = sum(
        1
        for listing in listings
        if base_passes(below(listing, by_basis[BASIS_MEDIAN].get(listing)))
        and not base_passes(below(listing, by_basis[BASIS_AVG].get(listing)))
    )
    rows.append(BasisRow(f"порог {base}%: только при этой базе", only_avg / days, only_median / days))
    return len(listings), rows


# --------------------------------------------------------------------------
# Разовые рассылки
# --------------------------------------------------------------------------


def campaign_event(segment: str) -> str:
    return f"broadcast_{segment.replace('-', '_')}"


@dataclass(slots=True)
class Recipient:
    user: BotUser
    text: str
    reply_markup: dict | None = None


def _not_yet_sent(segment: str):
    return BotUser.id.not_in(
        select(UserEvent.user_id).where(UserEvent.event == campaign_event(segment))
    )


def burned_recipients(session: Session) -> list[Recipient]:
    """Триал сгорел, пейвол ушёл, к оплате не подступались.

    Текст с содержанием: сколько машин ниже рынка было за неделю по ИХ
    фильтрам (той же проверкой, что и рассылка, с чёрным списком). Без фильтра
    или с нулём — общий текст: «0 машин» продаёт против нас.
    """
    settings = get_settings()
    users = list(
        session.scalars(
            select(BotUser).where(
                BotUser.is_active.is_(True),
                BotUser.paused_at.is_(None),  # на паузе — только напоминание о паузе и о продлении
                BotUser.access_status == "revoked",
                BotUser.trial_expired_notified_at.is_not(None),
                BotUser.id.not_in(select(Payment.user_id)),
                _not_yet_sent(SEGMENT_BURNED),
            )
        ).all()
    )
    if not users:
        return []

    user_ids = {user.id for user in users}
    filters_by_user: dict[int, list[UserFilter]] = {}
    for item in session.scalars(
        select(UserFilter).where(UserFilter.user_id.in_(user_ids), UserFilter.enabled.is_(True))
    ):
        filters_by_user.setdefault(item.user_id, []).append(item)

    averages: dict[Listing, float | None] = {}
    if filters_by_user:
        listings = _listings_published(session, utcnow() - WEEK)
        averages = market_averages(
            session, listings, min_samples=settings.bot_below_avg_min_samples
        )
    brand_groups = load_brand_groups(session)
    block_sets = load_block_sets(session, set(filters_by_user))

    recipients = []
    for user in users:
        matches = 0
        user_filters = [item for item in filters_by_user.get(user.id, []) if item.below_market_only]
        blocked = block_sets.get(user.id)
        for listing, avg in averages.items() if user_filters else ():
            if blocked is not None and blocked.blocks(listing):
                continue
            # Считаем только фильтры «ниже рынка»: обещание в тексте — про них.
            if any(
                filter_matches(listing, user_filter, brand_groups)
                and passes_below_market(
                    listing, user_filter, avg, factor=settings.bot_below_avg_factor
                )
                and _plausible(listing, avg)
                for user_filter in user_filters
            ):
                matches += 1
        recipients.append(Recipient(user, burned_broadcast_text(matches=matches or None)))
    return recipients


def no_filter_recipients(session: Session) -> list[Recipient]:
    """Доступ есть (триал или подписка), фильтров нет — бот для них молчит.

    Кнопка «поставить базовый фильтр» работает только с доступом, поэтому
    истёкшие триалы сюда не входят — они в сегменте `burned`.
    """
    now = utcnow()
    has_filter = select(UserFilter.user_id).where(UserFilter.enabled.is_(True))
    users = session.scalars(
        select(BotUser).where(
            BotUser.is_active.is_(True),
            BotUser.paused_at.is_(None),  # на паузе — только напоминание о паузе и о продлении
            BotUser.id.not_in(has_filter),
            (BotUser.trial_expires_at > now) | (BotUser.subscription_expires_at > now),
            _not_yet_sent(SEGMENT_NO_FILTER),
        )
    ).all()
    markup = base_filter_kb().model_dump(exclude_none=True)
    return [Recipient(user, nudge_filter_text(1), markup) for user in users]


def recipients_for(session: Session, segment: str) -> list[Recipient]:
    if segment == SEGMENT_BURNED:
        return burned_recipients(session)
    if segment == SEGMENT_NO_FILTER:
        return no_filter_recipients(session)
    raise ValueError(f"unknown segment {segment!r}")


def send_campaign(session: Session, segment: str, recipients: list[Recipient]) -> Counter:
    """Отправляет и журналит каждого сразу (обрыв посередине не даст дублей).

    FAILED (429/сеть) не журналим — повторный запуск дошлёт. Заблокировавших
    бота журналим и помечаем неактивными, как это делает рассылка бота.
    """
    outcomes: Counter = Counter()
    event = campaign_event(segment)
    for recipient in recipients:
        outcome = send_message(
            recipient.user.telegram_id, recipient.text, reply_markup=recipient.reply_markup
        )
        outcomes[outcome.name] += 1
        if outcome is not SendOutcome.FAILED:
            log_event(
                session,
                recipient.user.id,
                event,
                {"delivered": outcome is SendOutcome.DELIVERED},
            )
            if outcome is SendOutcome.UNDELIVERABLE:
                recipient.user.is_active = False
            session.commit()
        time.sleep(SEND_PAUSE_SECONDS)
    return outcomes



@dataclass(slots=True, frozen=True)
class DropVolumeRow:
    label: str
    total: int
    users: int
    per_day: float
    per_user_day: float  # в среднем на получившего, в сутки
    max_user_day: int  # больше всего одному человеку за одни сутки


def price_drop_volume(
    session: Session, *, days: int, variants: list[tuple[float, float]]
) -> tuple[int, list[DropVolumeRow]]:
    """Сколько повторов «цена снижена» ушло бы за `days` дней при порогах (задача 51).

    Только чтение. Берёт строки `sent_notifications` по объявлениям, у которых
    за период было снижение, и прогоняет правила `price_drop.simulate_repeats`
    (паузы — из настроек, пороги — из `variants`). Фильтры «все авто» и
    удалённые не считаются — им повторов нет. Верхняя граница: ночную паузу,
    доступ человека и сам фильтр на момент снижения не проверяем.
    """
    from dataclasses import replace

    from app.bot.matching import (
        PRIORITY_ALL_CARS,
        filter_priority,
        load_price_events,
        recent_drop_times,
    )
    from app.bot.price_drop import DropRule, price_at_send, simulate_repeats
    from app.models import SentNotification

    now = utcnow()
    start = now - timedelta(days=days)
    base_rule = DropRule.from_settings(get_settings())
    drop_ids = set(recent_drop_times(session, start))
    if not drop_ids:
        return 0, []
    rows = session.execute(
        select(SentNotification, UserFilter, Listing.current_price_usd)
        .join(UserFilter, UserFilter.id == SentNotification.filter_id)
        .join(Listing, Listing.id == SentNotification.listing_id)
        .where(SentNotification.listing_id.in_(drop_ids))
    ).all()
    rows = [row for row in rows if filter_priority(row[1]) != PRIORITY_ALL_CARS]
    events = load_price_events(session, {row[0].listing_id for row in rows})

    result: list[DropVolumeRow] = []
    for min_usd, min_percent in variants:
        rule = replace(base_rule, min_usd=min_usd, min_percent=min_percent)
        per_user_day: Counter = Counter()
        users: set[int] = set()
        total = 0
        for sent, _, current in rows:
            listing_events = events.get(sent.listing_id, [])
            pushed = (
                float(sent.price_usd)
                if sent.price_usd is not None
                else price_at_send(
                    sent.sent_at, listing_events, float(current) if current is not None else None
                )
            )
            moments = simulate_repeats(
                sent_at=sent.sent_at,
                pushed_usd=pushed,
                events=listing_events,
                start=start,
                now=now,
                rule=rule,
            )
            for moment in moments:
                total += 1
                users.add(sent.user_id)
                per_user_day[(sent.user_id, moment.date())] += 1
        result.append(
            DropVolumeRow(
                label=f"от ${min_usd:g} и {min_percent:g} %",
                total=total,
                users=len(users),
                per_day=total / days,
                per_user_day=(total / len(users) / days) if users else 0.0,
                max_user_day=max(per_user_day.values(), default=0),
            )
        )
    return len(rows), result
