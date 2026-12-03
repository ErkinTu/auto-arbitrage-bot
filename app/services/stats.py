from __future__ import annotations

from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from statistics import median
from types import SimpleNamespace

from sqlalchemy import delete, insert, select, update
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.models import DailyMarketStat, Listing
from app.services.regions import is_foreign


# Пробег вне этих рамок — ошибка ввода, а не пробег: «0», «1», «270 км» у
# машины 2004 года. В оценке такой пробег считается неизвестным (иначе старая
# машина сравнивается с почти новыми и выходит «−40% к рынку»), решение 18.11.2026.
MIN_PLAUSIBLE_MILEAGE_KM = 1000
MAX_PLAUSIBLE_MILEAGE_KM = 1_000_000

# Пачка для массовых UPDATE/INSERT пересчёта статистики.
WRITE_CHUNK = 2000


def merge_customs_split(rows, key) -> list[SimpleNamespace]:
    """Сливает строки `daily_market_stats`, различающиеся только `customs_status`.

    Растаможка в ключе агрегатов — артефакт источника, а не сегмент рынка
    (`matching.market_estimate`): до задачи 86 весь парк mashina лежал в
    `unknown`, теперь он делится на три строки. Метрики, считающие ПО СТРОКАМ
    (разброс в «достоверности» ленты, медиана медиан в графике тренда), от
    такого деления сдвигаются: подгруппа уже и дешевле целого. Поэтому перед
    ними строки одной группы `key(row)` (без растаможки) сливаются:
    - `sample_count` — сумма, `min`/`max` — min/max, `avg` — средняя,
      взвешенная по образцам: точно те же, что у неразделённой группы;
    - `median` — средняя медиан, взвешенная по образцам: точную медиану из
      медиан не собрать, и так же приближают её `market_estimate` и
      `market_overview` (у группы с одной строкой — точная).
    Порядок групп — по первому появлению.
    """
    groups: dict = {}
    for row in rows:
        groups.setdefault(key(row), []).append(row)
    merged: list[SimpleNamespace] = []
    for parts in groups.values():
        samples = sum(row.sample_count for row in parts)

        def weighted(field: str) -> float | None:
            # Поля может не быть в выборке (лента берёт только avg/min/max) — пропускаем.
            known = [
                (getattr(row, field, None), row.sample_count or 1)
                for row in parts
                if getattr(row, field, None) is not None
            ]
            if not known:
                return None
            return sum(float(value) * weight for value, weight in known) / sum(weight for _value, weight in known)

        mins = [float(row.min_price_usd) for row in parts if getattr(row, "min_price_usd", None) is not None]
        maxes = [float(row.max_price_usd) for row in parts if getattr(row, "max_price_usd", None) is not None]
        merged.append(
            SimpleNamespace(
                stat_date=parts[0].stat_date,
                avg_price_usd=weighted("avg_price_usd"),
                median_price_usd=weighted("median_price_usd"),
                min_price_usd=min(mins) if mins else None,
                max_price_usd=max(maxes) if maxes else None,
                sample_count=samples,
            )
        )
    return merged


def plausible_mileage(mileage_km: int | None, year: int | None, now: datetime | None = None) -> int | None:
    """Пробег, которому можно верить, иначе None.

    Меньше 1000 км допустимо только у машины текущего или прошлого года
    (новая/почти новая); больше миллиона — опечатка."""
    if mileage_km is None or mileage_km > MAX_PLAUSIBLE_MILEAGE_KM:
        return None
    if mileage_km >= MIN_PLAUSIBLE_MILEAGE_KM:
        return mileage_km
    current_year = (now or datetime.now(timezone.utc)).year
    return mileage_km if year is not None and year >= current_year - 1 else None


def one_per_car_rows(rows):
    """Одна машина — один голос (задача 98) для выборки, уже отфильтрованной в Python:
    из копий одной группы остаётся лучшая по `car_group_rank` среди попавших в выборку
    (то же правило, что `same_car.one_per_car` в SQL). Порядок строк сохраняется."""
    best: dict[int, int] = {}
    for row in rows:
        if row.car_group_id is not None:
            rank = row.car_group_rank if row.car_group_rank is not None else 0
            best[row.car_group_id] = min(best.get(row.car_group_id, rank), rank)
    out = []
    for row in rows:
        if row.car_group_id is not None:
            rank = row.car_group_rank if row.car_group_rank is not None else 0
            if rank != best[row.car_group_id]:
                continue
            best[row.car_group_id] = -1  # равные ранги (NULL) — всё равно одна копия
        out.append(row)
    return out


def mileage_bucket(mileage_km: int | None) -> str:
    if mileage_km is None:
        return "unknown"
    if mileage_km < 50_000:
        return "0-50k"
    if mileage_km < 100_000:
        return "50-100k"
    if mileage_km < 150_000:
        return "100-150k"
    if mileage_km < 200_000:
        return "150-200k"
    return "200k+"


def rebuild_daily_market_stats(
    session: Session,
    stat_date: date | None = None,
    *,
    max_last_seen_days: int | None = None,
    outlier_min_cohort: int | None = None,
    outlier_price_median_multiple: float | None = None,
) -> int:
    stat_date = stat_date or date.today()
    settings = get_settings()
    if max_last_seen_days is None:
        max_last_seen_days = settings.stats_max_last_seen_days
    if outlier_min_cohort is None:
        outlier_min_cohort = settings.outlier_min_cohort
    if outlier_price_median_multiple is None:
        outlier_price_median_multiple = settings.outlier_price_median_multiple
    # Сначала читаем и считаем, пишем одним блоком в конце (авария 23.11.2026).
    # Раньше транзакция открывалась DELETE-ом, затем грузились ORM-объекты всех
    # объявлений (~1 ГБ у worker-а) и на каждую из ~28 тыс. групп шёл отдельный
    # SELECT с autoflush: при свопе пауза между запросами превысила
    # idle_in_transaction_session_timeout и Postgres оборвал сессию.
    # У fresh-only источников (lalafo) проданное авто может висеть is_active=true:
    # в агрегаты идут только объявления, виденные в ленте недавно.
    seen_after = datetime.now(timezone.utc) - timedelta(days=max_last_seen_days)
    listings = session.execute(
        select(
            Listing.id,
            Listing.brand_id,
            Listing.car_model_id,
            Listing.generation_id,
            Listing.year,
            Listing.mileage_km,
            Listing.customs_status,
            Listing.city,
            Listing.current_price_usd,
            Listing.price_suspect,
            Listing.car_group_id,
            Listing.car_group_rank,
        ).where(
            # Копии одной машины (задача 98) читаем ВСЕ: метка выброса и медиана когорты
            # считаются по каждому объявлению (иначе у скрытой копии `price_suspect` застывал),
            # а схлопка — только для средней, ниже (`_one_per_car`).
            Listing.is_active.is_(True),
            Listing.analytics_eligible.is_(True),
            Listing.last_seen_at >= seen_after,
            Listing.current_price_usd.is_not(None),
            Listing.brand_id.is_not(None),
            Listing.car_model_id.is_not(None),
        )
    ).all()
    # Зарубежные объявления (в поле города — страна: Китай, Корея, США...) — вне
    # статистики целиком, ДО отсева выбросов и раскладки по бакетам. Внутри одной
    # когорты «модель+год» они стабильно дешевле местных на 20-35% (цена без
    # растаможки и доставки — не тот же товар), а по горячим когортам их бывает
    # больше, чем местных (замер на дампе 2026-09-06: Geely Galaxy 2026 — 323
    # зарубежных против 85 местных, средняя $22.4k против $28.7k). Оставить их —
    # значит систематически занижать «рынок» и раздавать ложные «ниже рынка».
    # Цена: ~17% когорт набирали min_samples только за счёт зарубежного навеса
    # и теперь замолчат — по правилу «нет надёжной статистики → тишина».
    # Фильтр в Python, а не в SQL: `is_foreign` делает strip(), а NOT IN на
    # NULL-городе отбросил бы и объявления без города.
    listings = [listing for listing in listings if not is_foreign(listing.city)]

    # Отсев выбросов ПЕРЕД раскладкой по бакетам: когорта — «модель+год» целиком
    # (не bucket), т.к. один модельный год — связная ценовая группа (пробег двигает
    # цену в ~2–3×, а не в 100×). Заодно чистит и bucket unknown, где сидят NULL-пробеги.
    cohort_prices: dict[tuple, list[Decimal]] = defaultdict(list)
    for listing in listings:
        cohort_prices[(listing.brand_id, listing.car_model_id, listing.year)].append(
            Decimal(listing.current_price_usd)
        )
    k = Decimal(str(outlier_price_median_multiple))
    cohort_bounds: dict[tuple, tuple[Decimal, Decimal]] = {}
    for cohort_key, prices in cohort_prices.items():
        if len(prices) >= outlier_min_cohort:
            med = Decimal(str(median(sorted(prices))))
            cohort_bounds[cohort_key] = (med / k, med * k)

    groups: dict[tuple, list[Decimal]] = defaultdict(list)
    suspect_changes: dict[bool | None, list[int]] = defaultdict(list)
    now = datetime.now(timezone.utc)
    sample = []
    for listing in listings:
        price = Decimal(listing.current_price_usd)
        bounds = cohort_bounds.get((listing.brand_id, listing.car_model_id, listing.year))
        suspect = None if bounds is None else not (bounds[0] <= price <= bounds[1])
        # Метка для ленты сайта (Spark за $72 тыс. — не «нет оценки», а скрыт).
        # Пишем только при изменении: иначе каждый пересчёт трогал бы все строки.
        if listing.price_suspect != suspect:
            suspect_changes[suspect].append(listing.id)
        if suspect:
            continue  # выброс относительно своей когорты — вне avg/median/sample_count
        sample.append(listing)
    for listing in one_per_car_rows(sample):
        price = Decimal(listing.current_price_usd)
        key = (
            listing.brand_id,
            listing.car_model_id,
            listing.generation_id,
            listing.year,
            # Неправдоподобный пробег («270 км» у машины 2004 г.) — в unknown, а не
            # в 0-50k: иначе он завышает рынок почти новых машин.
            mileage_bucket(plausible_mileage(listing.mileage_km, listing.year, now)),
            listing.customs_status,
        )
        groups[key].append(price)

    rows = []
    for key, prices in groups.items():
        brand_id, car_model_id, generation_id, year, bucket, customs_status = key
        values = sorted(prices)
        rows.append(
            {
                "stat_date": stat_date,
                "brand_id": brand_id,
                "car_model_id": car_model_id,
                "generation_id": generation_id,
                "year": year,
                "mileage_bucket": bucket,
                "customs_status": customs_status,
                "avg_price_usd": sum(values) / len(values),
                "median_price_usd": Decimal(str(median(values))),
                "min_price_usd": values[0],
                "max_price_usd": values[-1],
                "sample_count": len(values),
            }
        )

    for suspect, ids in suspect_changes.items():
        for i in range(0, len(ids), WRITE_CHUNK):
            session.execute(
                update(Listing)
                .where(Listing.id.in_(ids[i : i + WRITE_CHUNK]))
                .values(price_suspect=suspect)
                .execution_options(synchronize_session="fetch")
            )
    # Ключи групп уникальны, а строки за дату удалены — сверять «existing» не с чем.
    # Derived rows are rebuilt from scratch so old model aliases cannot leave stale statistics.
    session.execute(delete(DailyMarketStat).where(DailyMarketStat.stat_date == stat_date))
    for i in range(0, len(rows), WRITE_CHUNK):
        session.execute(insert(DailyMarketStat), rows[i : i + WRITE_CHUNK])
    session.commit()
    return len(rows)
