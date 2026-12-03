from __future__ import annotations

from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from statistics import mean, median
from typing import Literal

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import Brand, CarModel, DailyMarketStat, Generation, Listing, RawPayload
from app.services.analytics import select_by_mileage
from app.services.fuel import FUEL_GROUPS, FUEL_LABELS
from app.services.images import extract_image_url as _extract_image_url
from app.services.same_car import one_per_car
from app.services.sources import listing_public_url
from app.services.stats import merge_customs_split


def _percentile(values: list[float], p: float) -> float:
    if not values:
        return 0.0
    sorted_values = sorted(values)
    position = (len(sorted_values) - 1) * p
    low = int(position)
    high = min(low + 1, len(sorted_values) - 1)
    weight = position - low
    return sorted_values[low] * (1 - weight) + sorted_values[high] * weight


def _build_source_url(listing: Listing) -> str:
    return listing_public_url(listing.source_slug, listing.external_id)


def _representative_listing(
    session: Session,
    listings: list[Listing],
    market_median: float,
) -> dict | None:
    if not listings:
        return None
    # Pick the listing whose price is closest to the market median.
    chosen = min(
        listings,
        key=lambda item: abs(float(item.current_price_usd or 0) - market_median),
    )
    image_url = chosen.image_url
    if image_url is None:
        payload_row = session.scalar(
            select(RawPayload)
            .where(RawPayload.listing_id == chosen.id)
            .order_by(RawPayload.observed_at.desc())
        )
        image_url = _extract_image_url(payload_row.payload if payload_row else None)
    title = chosen.title or "Без названия"
    return {
        "id": chosen.id,
        "title": title,
        "image_url": image_url,
        "source_url": _build_source_url(chosen),
    }


def _detect_anomalies(listings: list[Listing], market_average: float) -> dict:
    priced = [item for item in listings if item.current_price_usd is not None]
    prices = [float(item.current_price_usd) for item in priced]
    if len(prices) < 4:
        return {"count": 0, "low_count": 0, "high_count": 0, "items": []}

    q1 = _percentile(prices, 0.25)
    q3 = _percentile(prices, 0.75)
    iqr = q3 - q1
    low_bound = q1 - 1.5 * iqr
    high_bound = q3 + 1.5 * iqr

    items: list[dict] = []
    low_count = 0
    high_count = 0
    for listing in priced:
        price = float(listing.current_price_usd)
        if price < low_bound:
            low_count += 1
        elif price > high_bound:
            high_count += 1
        else:
            continue
        deviation = (
            (price - market_average) / market_average * 100.0 if market_average else 0.0
        )
        items.append(
            {
                "id": listing.id,
                "title": listing.title or "Без названия",
                "year": listing.year or 0,
                "mileage_km": listing.mileage_km,
                "city": listing.city,
                "price_usd": round(price, 2),
                "deviation_percent": round(deviation, 2),
                "source_url": _build_source_url(listing),
            }
        )

    items.sort(key=lambda x: abs(x["deviation_percent"]), reverse=True)
    # Отдаём ВСЕ аномалии, а не top-10: панель фильтрует и листает их у себя, а
    # с обрезанным списком «Всего: 34» рядом с пятью строками читалось как
    # ошибка. Размер ответа ограничен не здесь, а когортой: `get_vehicle_summary`
    # берёт не больше 1000 объявлений, и выбросов IQR среди них — доли процента.
    # Порядок по умолчанию — сильнее отклонение: сортировку панель меняет сама.
    return {
        "count": len(items),
        "low_count": low_count,
        "high_count": high_count,
        "items": items,
    }


def _nice_step(raw: float) -> float:
    """Шаг корзины «по-человечески»: 1/2/2.5/5 × 10^k — подписи оси без копеек."""
    if raw <= 0:
        return 1.0
    magnitude = 10 ** int(f"{raw:e}".split("e")[1])
    for factor in (1, 2, 2.5, 5, 10):
        if raw <= factor * magnitude:
            return float(factor * magnitude)
    return float(10 * magnitude)


def _price_distribution(prices: list[float], *, max_bins: int = 14) -> dict:
    """Гистограмма цен когорты «модель+год» — «где ваша машина на рынке».

    Границы — усы IQR (как у аномалий), а не min/max: одна машина за $300k
    сжала бы всю когорту в один столбик. Вышедшие за усы не выбрасываем, а
    считаем отдельно (`below`/`above`) — сумма столбиков + хвосты = `total`.
    Корзин ~√n в пределах 5–14, шаг округлён до «красивого».
    """
    if len(prices) < 4:
        return {"step": 0, "bins": [], "below": 0, "above": 0, "total": len(prices)}
    q1 = _percentile(prices, 0.25)
    q3 = _percentile(prices, 0.75)
    iqr = q3 - q1
    lo = max(min(prices), q1 - 1.5 * iqr)
    hi = min(max(prices), q3 + 1.5 * iqr)
    if hi <= lo:
        hi = lo + 1
    target = max(5, min(max_bins, round(len(prices) ** 0.5)))
    step = _nice_step((hi - lo) / target)
    start = (lo // step) * step
    count = max(1, int(-(-(hi - start) // step)))  # ceil
    if start + count * step <= hi:
        count += 1
    bins = [
        {"from_usd": round(start + i * step, 2), "to_usd": round(start + (i + 1) * step, 2), "count": 0}
        for i in range(count)
    ]
    below = above = 0
    for price in prices:
        if price < lo:
            below += 1
        elif price > hi:
            above += 1
        else:
            index = min(count - 1, int((price - start) // step))
            bins[index]["count"] += 1
    return {"step": step, "bins": bins, "below": below, "above": above, "total": len(prices)}


Granularity = Literal["week", "month"]

# Окна разной длины намеренно: недельная точка частая, за 3 года их было бы ~156
# и ось превращалась бы в кашу — полгода читается. Месячная точка редкая, туда
# влезает вся история.
_WINDOW_DAYS: dict[str, int] = {"week": 26 * 7, "month": 1095}

# Периоды режем по UTC-датам, а не по Asia/Bishkek: `daily_market_stats.stat_date`
# пишется воркером как `date.today()` в UTC-контейнере, и если приток считать по
# местному календарю, два графика на одном экране разъедутся на границах недель.


def _period_start(day: date, granularity: str) -> date:
    if granularity == "week":
        return day - timedelta(days=day.weekday())  # понедельник ISO-недели
    return day.replace(day=1)


def _period_label(start: date, granularity: str) -> str:
    if granularity == "week":
        iso = start.isocalendar()
        return f"{iso.year}-W{iso.week:02d}"
    return start.strftime("%Y-%m")


def _next_period(start: date, granularity: str) -> date:
    if granularity == "week":
        return start + timedelta(days=7)
    return (start.replace(day=28) + timedelta(days=4)).replace(day=1)


def _trend_points(
    session: Session,
    *,
    brand_id: int,
    car_model_id: int,
    generation_id: int | None,
    year: int,
    granularity: str,
) -> list[dict]:
    conditions = [
        DailyMarketStat.brand_id == brand_id,
        DailyMarketStat.car_model_id == car_model_id,
        DailyMarketStat.year == year,
        DailyMarketStat.stat_date >= date.today() - timedelta(days=_WINDOW_DAYS[granularity]),
    ]
    if generation_id is not None:
        conditions.append(DailyMarketStat.generation_id == generation_id)

    rows = session.scalars(
        select(DailyMarketStat).where(*conditions).order_by(DailyMarketStat.stat_date)
    ).all()
    if not rows:
        return []

    grouped: dict[date, list[DailyMarketStat]] = defaultdict(list)
    for row in rows:
        grouped[_period_start(row.stat_date, granularity)].append(row)

    points: list[dict] = []
    for start in sorted(grouped):
        bucket = grouped[start]
        total_samples = sum(item.sample_count for item in bucket)
        if total_samples == 0:
            continue
        # Цена периода — средневзвешенная по дневным срезам: день с 20 машинами
        # должен весить больше дня с двумя.
        weighted_avg = (
            sum(float(item.avg_price_usd) * item.sample_count for item in bucket) / total_samples
        )
        # Медиана — медиана дневных медиан, а НЕ их средневзвешенное: усреднять
        # медианы значит получить величину, которая медианой уже не является.
        # Строки, различающиеся только растаможкой, — одна строка (как до разметки
        # mashina, задача 86): иначе мелкие подгруппы `not_cleared` голосовали бы
        # наравне с целыми группами и двигали медиану ступенькой.
        merged = merge_customs_split(
            bucket, key=lambda item: (item.stat_date, item.generation_id, item.mileage_bucket)
        )
        period_median = float(
            median(sorted(item.median_price_usd for item in merged if item.median_price_usd is not None))
        )
        # Строки daily_market_stats — суточные СРЕЗЫ одного и того же запаса, их
        # сумма за неделю считала бы одну машину семь раз. Показываем среднее
        # число активных объявлений в сутки — это и есть «сколько их стояло».
        days = len({item.stat_date for item in bucket})
        points.append(
            {
                "period": _period_label(start, granularity),
                "period_start": start,
                "average_price_usd": round(weighted_avg, 2),
                "median_price_usd": round(period_median, 2),
                "sample_count": round(total_samples / days) if days else 0,
            }
        )
    return points


def _intake_points(
    session: Session,
    *,
    brand_id: int,
    car_model_id: int,
    generation_id: int | None,
    year: int,
    granularity: str,
    fuel: str | None = None,
) -> list[dict]:
    """Сколько объявлений появилось у нас за период.

    Дата — `first_seen_at` (когда объявление увидели мы), а не
    `source_created_at`: последний nullable, и объявления без даты публикации
    молча выпали бы из притока.

    Фильтров `is_active`/`analytics_eligible` тут НЕТ намеренно, в отличие от
    ценовой когорты: приток — исторический факт, а активность меняется задним
    числом. С фильтром старые недели пустели бы по мере снятия объявлений с
    продажи, и график рисовал бы несуществующий рост к сегодняшнему дню.
    """
    since = datetime.now(timezone.utc) - timedelta(days=_WINDOW_DAYS[granularity])
    conditions = [
        Listing.brand_id == brand_id,
        Listing.car_model_id == car_model_id,
        Listing.year == year,
        Listing.first_seen_at >= since,
    ]
    if generation_id is not None:
        conditions.append(Listing.generation_id == generation_id)
    if fuel is not None:
        conditions.append(Listing.fuel_group == fuel)

    seen_at = session.scalars(select(Listing.first_seen_at).where(*conditions)).all()
    if not seen_at:
        return []

    counts: dict[date, int] = defaultdict(int)
    for moment in seen_at:
        if moment is None:
            continue
        # SQLite в тестах отдаёт naive datetime; на проде поле timezone-aware.
        day = (moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)).astimezone(
            timezone.utc
        ).date()
        counts[_period_start(day, granularity)] += 1
    if not counts:
        return []

    # Пустые периоды внутри истории — это честный ноль (объявлений не появилось),
    # и пропустить их значило бы нарисовать непрерывный поток. А вот до первого
    # объявления нулей не рисуем: там не «мёртвый рынок», там просто нет наших
    # данных — источник мог быть подключён позже.
    points: list[dict] = []
    cursor = min(counts)
    last = _period_start(date.today(), granularity)
    while cursor <= last:
        points.append(
            {
                "period": _period_label(cursor, granularity),
                "period_start": cursor,
                "count": counts.get(cursor, 0),
            }
        )
        cursor = _next_period(cursor, granularity)
    return points


def _fuel_breakdown(session: Session, conditions: list) -> list[dict]:
    """Типы топлива в когорте: сколько объявлений и медиана цены (порядок — FUEL_GROUPS).
    Неизвестное топливо — отдельной строкой `fuel=None`: видно, сколько машин выпадет
    при выборе типа."""
    rows = session.execute(select(Listing.fuel_group, Listing.current_price_usd).where(*conditions).limit(5000)).all()
    prices: dict[str | None, list[float]] = defaultdict(list)
    for group, price in rows:
        prices[group if group in FUEL_GROUPS else None].append(float(price))
    order = [*FUEL_GROUPS, None]
    return [
        {
            "fuel": key,
            "label": FUEL_LABELS[key] if key else "Не указано",
            "samples": len(prices[key]),
            "median_usd": round(float(median(prices[key])), 2),
        }
        for key in order
        if prices.get(key)
    ]


def get_vehicle_summary(
    session: Session,
    *,
    brand_id: int,
    model_id: int,
    year: int,
    generation_id: int | None = None,
    mileage_km: int | None = None,
    granularity: Granularity = "week",
    fuel: str | None = None,
) -> dict:
    """Оценка «Оценить авто» и сводка рынка по модели и году.

    `fuel` (19.11.2026, решение владельца) — сузить когорту до типа топлива
    (`listings.fuel_group`); без него — все типы, как раньше. Объявления без
    известного топлива при выбранном типе не берутся. Динамика цены (`trend`)
    строится по дневным агрегатам без топлива — она всегда по всем типам.
    `fuels` — сравнение типов в той же когорте (без сужения), для переключателя.
    """
    if fuel is not None and fuel not in FUEL_GROUPS:
        raise LookupError("Неизвестный тип топлива")
    brand = session.get(Brand, brand_id)
    car_model = session.get(CarModel, model_id)
    if not brand or not car_model:
        raise LookupError("Марка или модель не найдены")
    generation = session.get(Generation, generation_id) if generation_id else None

    def cohort_of(L, *, by_fuel: bool) -> list:
        conditions = [
            L.is_active.is_(True),
            L.analytics_eligible.is_(True),
            L.brand_id == brand_id,
            L.car_model_id == model_id,
            L.year == year,
            L.current_price_usd.is_not(None),
        ]
        if generation_id is not None:
            conditions.append(L.generation_id == generation_id)
        if by_fuel and fuel is not None:
            conditions.append(L.fuel_group == fuel)
        return conditions

    def one_car_cohort(by_fuel: bool) -> list:
        # Копии одной машины — один голос (задача 98): лучшая копия среди подходящих.
        return [*cohort_of(Listing, by_fuel=by_fuel), one_per_car(lambda L: cohort_of(L, by_fuel=by_fuel))]

    fuels = _fuel_breakdown(session, one_car_cohort(False))
    listings = session.scalars(select(Listing).where(*one_car_cohort(True)).limit(1000)).all()
    if not listings:
        raise LookupError("Недостаточно похожих активных объявлений")

    cohort_prices = [
        float(item.current_price_usd) for item in listings if item.current_price_usd is not None
    ]
    # Рынок описывает когорта «модель+год» целиком — пробег её не сужает:
    # средняя, аномалии и представитель отвечают на вопрос «что происходит с
    # этой машиной на рынке», а не «сколько стоит именно моя».
    market_average = mean(cohort_prices)
    market_median = float(median(cohort_prices))

    # Оценка — наоборот, про конкретный экземпляр: тем же кодом, что и /estimate.
    window = select_by_mileage(list(listings), mileage_km)
    prices = window.prices or cohort_prices
    q1 = _percentile(prices, 0.25)
    q3 = _percentile(prices, 0.75)

    samples = len(prices)
    confidence = "high" if samples >= 20 else "medium" if samples >= 8 else "low"

    representative = _representative_listing(session, list(listings), market_median)
    anomalies = _detect_anomalies(list(listings), market_average)
    if granularity not in _WINDOW_DAYS:
        granularity = "week"
    trend = _trend_points(
        session,
        brand_id=brand_id,
        car_model_id=model_id,
        generation_id=generation_id,
        year=year,
        granularity=granularity,
    )
    intake = _intake_points(
        session,
        brand_id=brand_id,
        car_model_id=model_id,
        generation_id=generation_id,
        year=year,
        granularity=granularity,
        fuel=fuel,
    )

    return {
        "vehicle": {
            "brand": brand.name,
            "model": car_model.name,
            "generation": generation.name if generation else None,
            "year": year,
        },
        "currency": "USD",
        "estimated_price": round(window.estimated_price, 2),
        "estimated_range": {"min": round(q1, 2), "max": round(q3, 2)},
        "market_average": round(market_average, 2),
        "market_median": round(market_median, 2),
        "samples": samples,
        "confidence": confidence,
        "mileage": {
            "requested_km": mileage_km,
            "window": window.window,
            "samples_in_window": samples,
            "adjustment_usd": round(window.adjustment_usd, 2),
        },
        "representative_listing": representative,
        "anomalies": anomalies,
        "price_distribution": _price_distribution(cohort_prices),
        "granularity": granularity,
        "trend": trend,
        "intake": intake,
        "fuel": fuel,
        "fuels": fuels,
    }
