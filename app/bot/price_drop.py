"""Повтор «цена снижена» (задача 51, решение владельца 27.11.2026).

Машина, которая уже приходила человеку, приходит ещё раз, если с прошлого пуша
ЭТОМУ человеку подешевела заметно. Чистые функции без aiogram и без сессии:
их зовут матчер (`matching.match_new_listings`) и замер (`cli.py price-drop-volume`).

Правила:
- снижение от цены в прошлом пуше ≥ `min_usd` И ≥ `min_percent` — мелкие
  подвижки не шлём, а серия мелких снижений дойдёт, когда наберёт порог;
- первый повтор — не раньше `first_delay` после исходного пуша (продавец часто
  правит цену сразу после подачи), следующие — не чаще раза в `repeat`;
- само снижение должно случиться ПОСЛЕ прошлого пуша и быть свежим (`window`);
- только фильтры с маркой/моделью или «ниже рынка» — это решает матчер.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone


@dataclass(slots=True, frozen=True)
class DropRule:
    min_usd: float
    min_percent: float
    first_delay: timedelta
    repeat: timedelta
    window: timedelta

    @classmethod
    def from_settings(cls, settings) -> DropRule:
        return cls(
            min_usd=settings.bot_price_drop_min_usd,
            min_percent=settings.bot_price_drop_min_percent,
            first_delay=timedelta(minutes=settings.bot_price_drop_first_delay_minutes),
            repeat=timedelta(hours=settings.bot_price_drop_repeat_hours),
            window=timedelta(hours=settings.bot_price_drop_window_hours),
        )


@dataclass(slots=True, frozen=True)
class PriceEvent:
    """Событие `price_changed` из истории: когда и с какой цены."""

    observed_at: datetime
    old_usd: float | None
    new_usd: float | None


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)


def price_at_send(
    sent_at: datetime, events: Sequence[PriceEvent], current_usd: float | None
) -> float | None:
    """Цена объявления в момент пуша — для строк до выката, где её не записали.

    Между событиями цена постоянна, поэтому цена в момент `sent_at` — это
    `old_usd` первого изменения ПОСЛЕ отправки; изменений не было — текущая.
    У событий до 18.11.2026 деталей нет: тогда честно не знаем (None).
    """
    sent_at = _aware(sent_at)
    later = [event for event in events if _aware(event.observed_at) > sent_at]
    if not later:
        return current_usd
    first = min(later, key=lambda event: _aware(event.observed_at))
    return first.old_usd


def is_big_drop(previous_usd: float | None, current_usd: float | None, rule: DropRule) -> bool:
    """Снижение от прошлой цены прошло оба порога (и в долларах, и в процентах)."""
    if previous_usd is None or current_usd is None or previous_usd <= 0:
        return False
    drop = previous_usd - current_usd
    if drop <= 0:
        return False
    return drop >= rule.min_usd and drop / previous_usd * 100 >= rule.min_percent


def repeat_allowed_at(
    sent_at: datetime, last_repeat_at: datetime | None, rule: DropRule
) -> datetime:
    """С какого момента человеку можно повторить эту машину."""
    if last_repeat_at is None:
        return _aware(sent_at) + rule.first_delay
    return _aware(last_repeat_at) + rule.repeat


def drop_repeat_price(
    *,
    sent_at: datetime,
    last_repeat_at: datetime | None,
    pushed_usd: float | None,
    drop_at: datetime | None,
    current_usd: float | None,
    now: datetime,
    rule: DropRule,
) -> float | None:
    """Прошлая цена («было»), если повтор положен сейчас; иначе None.

    `pushed_usd` — цена в последнем пуше этому человеку (уже восстановленная
    для старых строк), `drop_at` — последнее снижение цены объявления.
    """
    if drop_at is None:
        return None
    drop_at = _aware(drop_at)
    last_push = _aware(last_repeat_at) if last_repeat_at is not None else _aware(sent_at)
    if drop_at <= last_push:
        return None  # снижение было до прошлого пуша — человек уже видел эту цену
    if drop_at < now - rule.window:
        return None  # давнее снижение — не новость
    if now < repeat_allowed_at(sent_at, last_repeat_at, rule):
        return None
    if not is_big_drop(pushed_usd, current_usd, rule):
        return None
    return pushed_usd


def drop_line(previous_usd: float, current_usd: float) -> str:
    """«💸 Цена снижена: было $15 000 → стало $14 200 (−5 %)»."""
    percent = round((previous_usd - current_usd) / previous_usd * 100)
    return (
        f"💸 Цена снижена: было ${_fmt(previous_usd)} → стало ${_fmt(current_usd)}"
        f" (−{max(percent, 1)} %)"
    )


def _fmt(value: float) -> str:
    return f"{round(value):,}".replace(",", " ")


def simulate_repeats(
    *,
    sent_at: datetime,
    pushed_usd: float | None,
    events: Sequence[PriceEvent],
    start: datetime,
    now: datetime,
    rule: DropRule,
) -> list[datetime]:
    """Когда ушли бы повторы по одной строке отправки — для замера объёма.

    Приближение: не учитывает ночную паузу, фильтр и доступ человека (верхняя
    граница). Повтор, отложенный паузой, уходит в момент, когда пауза кончилась,
    по цене на тот момент.
    """
    sent_at, start, now = _aware(sent_at), _aware(start), _aware(now)
    timeline = sorted(
        (event for event in events if _aware(event.observed_at) > sent_at),
        key=lambda event: _aware(event.observed_at),
    )

    def price_at(moment: datetime) -> float | None:
        price = pushed_usd
        for event in timeline:
            if _aware(event.observed_at) > moment:
                break
            price = event.new_usd
        return price

    sent: list[datetime] = []
    last_repeat: datetime | None = None
    baseline = pushed_usd
    for event in timeline:
        drop_at = _aware(event.observed_at)
        if event.old_usd is None or event.new_usd is None or event.new_usd >= event.old_usd:
            continue
        last_push = last_repeat or sent_at
        if drop_at <= last_push:
            continue
        moment = max(drop_at, repeat_allowed_at(sent_at, last_repeat, rule))
        if moment > now or moment < start or moment - drop_at > rule.window:
            continue
        price = price_at(moment)
        if not is_big_drop(baseline, price, rule):
            continue
        sent.append(moment)
        last_repeat, baseline = moment, price
    return sent
