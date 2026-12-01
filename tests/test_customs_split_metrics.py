"""Разметка растаможки mashina (задача 86) делит группы `daily_market_stats` по
`customs_status`. Метрики, считающие по строкам, от этого сдвигаться не должны:
разброс «достоверности» ленты и медиана периода в графике тренда."""

from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal
from types import SimpleNamespace

import pytest

from app.models import DailyMarketStat
from app.services.public_feed import _group_spread
from app.services.stats import merge_customs_split
from app.services.vehicle_summary import _trend_points
from tests.test_vehicle_summary_periods import _session

DAY = date.today() - timedelta(days=3)


def _row(customs: str, *, samples: int, avg: float, median: float, lo: float, hi: float, bucket="0-50k", gen=None):
    return SimpleNamespace(
        stat_date=DAY,
        generation_id=gen,
        mileage_bucket=bucket,
        customs_status=customs,
        sample_count=samples,
        avg_price_usd=Decimal(str(avg)),
        median_price_usd=Decimal(str(median)),
        min_price_usd=Decimal(str(lo)),
        max_price_usd=Decimal(str(hi)),
    )


def test_merge_is_exact_for_count_min_max_avg() -> None:
    rows = [
        _row("cleared", samples=6, avg=100, median=100, lo=80, hi=130),
        _row("not_cleared", samples=2, avg=60, median=60, lo=50, hi=70),
        _row("unknown", samples=2, avg=110, median=110, lo=90, hi=140, bucket="50-100k"),
    ]
    merged = merge_customs_split(rows, key=lambda r: (r.generation_id, r.mileage_bucket, r.stat_date))
    assert len(merged) == 2
    first = merged[0]
    assert (first.sample_count, first.min_price_usd, first.max_price_usd) == (8, 50.0, 130.0)
    assert first.avg_price_usd == pytest.approx((6 * 100 + 2 * 60) / 8)
    assert first.median_price_usd == pytest.approx((6 * 100 + 2 * 60) / 8)  # взвешенная средняя медиан


def test_spread_does_not_shrink_when_group_is_split_by_customs() -> None:
    whole = [_row("unknown", samples=10, avg=87.5, median=85, lo=60, hi=120)]
    split = [
        _row("cleared", samples=5, avg=100, median=100, lo=80, hi=120),
        _row("not_cleared", samples=5, avg=75, median=75, lo=60, hi=90),
    ]
    assert _group_spread(split, 10) == pytest.approx(_group_spread(whole, 10)) == pytest.approx(60 / 87.5)


def test_spread_still_per_generation() -> None:
    rows = [
        _row("cleared", samples=5, avg=100, median=100, lo=90, hi=110, gen=1),
        _row("cleared", samples=5, avg=200, median=200, lo=180, hi=220, gen=2),
    ]
    # Поколения не сливаются: (20/100*5 + 40/200*5) / 10.
    assert _group_spread(rows, 10) == pytest.approx(0.2)


def _stat(session, brand, model, *, customs: str, samples: int, median: int, bucket: str) -> None:
    session.add(
        DailyMarketStat(
            stat_date=DAY,
            brand_id=brand.id,
            car_model_id=model.id,
            year=2024,
            mileage_bucket=bucket,
            customs_status=customs,
            avg_price_usd=Decimal(median),
            median_price_usd=Decimal(median),
            min_price_usd=Decimal(median),
            max_price_usd=Decimal(median),
            sample_count=samples,
        )
    )


def test_trend_median_counts_customs_parts_as_one_row() -> None:
    session, brand, model = _session()
    # Бакет 0-50k разметка разбила на 9 растаможенных и 1 нерастаможенную.
    _stat(session, brand, model, customs="cleared", samples=9, median=100, bucket="0-50k")
    _stat(session, brand, model, customs="not_cleared", samples=1, median=40, bucket="0-50k")
    _stat(session, brand, model, customs="unknown", samples=10, median=200, bucket="50-100k")
    session.flush()
    points = _trend_points(
        session, brand_id=brand.id, car_model_id=model.id, generation_id=None, year=2024, granularity="week"
    )
    # Без слияния — медиана [40, 100, 200] = 100 (мелкая подгруппа голосует наравне);
    # со слиянием — медиана [94, 200] = 147, как у неразделённых строк.
    assert points[0]["median_price_usd"] == pytest.approx(147.0)
    assert points[0]["sample_count"] == 20
