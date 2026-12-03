"""Индекс достоверности оценки рынка, 0–100 (ТЗ 19.11.2026, п. 3.3).

Версия 1 — только из того, что уже лежит в `daily_market_stats`:

* число аналогов — до 55 баллов (30 и больше — максимум);
* разброс цен — до 25 баллов: (max − min) / средняя по когорте; ≤ 0,4 — полные,
  ≥ 1,5 — ноль, между — линейно. Разброс по min/max чувствителен к выбросам,
  поэтому вес меньше, чем у числа аналогов;
* пробег учтён — 20 баллов.

Не входят (нет данных, добавим отдельным шагом): число независимых продавцов
(нужен хэш телефона в когорте), давность объявлений, сходство характеристик.
Статистика пересчитывается ежедневно, поэтому давность когорты почти всегда
одинакова и баллов не различает.

Уровни — как в ТЗ: 90–100 высокая, 70–89 хорошая, 40–69 средняя, 0–39 низкая.
"""

from __future__ import annotations

from typing import Literal

Level = Literal["high", "good", "medium", "low"]

SAMPLES_FULL = 30
SAMPLES_POINTS = 55
SPREAD_POINTS = 25
SPREAD_BEST = 0.4
SPREAD_WORST = 1.5
MILEAGE_POINTS = 20


def level_of(score: int) -> Level:
    if score >= 90:
        return "high"
    if score >= 70:
        return "good"
    if score >= 40:
        return "medium"
    return "low"


def confidence_parts(*, samples: int, spread: float | None, mileage_accounted: bool) -> dict[str, int]:
    """Баллы по составляющим — их же показываем в блоке «Как посчитано»."""
    by_samples = round(SAMPLES_POINTS * min(max(samples, 0), SAMPLES_FULL) / SAMPLES_FULL)
    if spread is None:
        by_spread = 0
    else:
        share = (SPREAD_WORST - min(max(spread, SPREAD_BEST), SPREAD_WORST)) / (SPREAD_WORST - SPREAD_BEST)
        by_spread = round(SPREAD_POINTS * share)
    return {
        "samples": by_samples,
        "spread": by_spread,
        "mileage": MILEAGE_POINTS if mileage_accounted else 0,
    }


def confidence_score(*, samples: int, spread: float | None, mileage_accounted: bool) -> tuple[int, Level]:
    parts = confidence_parts(samples=samples, spread=spread, mileage_accounted=mileage_accounted)
    score = min(100, sum(parts.values()))
    return score, level_of(score)
