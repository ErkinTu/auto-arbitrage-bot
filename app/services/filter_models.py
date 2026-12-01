"""Несколько моделей в фильтре пушей (задача 102 п.2, 01.12.2026).

Модели привязаны к своей марке: фильтр «Toyota Camry, Corolla + Lexus» шлёт
Toyota только этих двух моделей, а Lexus — любой. Поэтому хранится не плоский
список моделей, а пары «марка:модель».

Хранение (`user_filters.car_model_ids`) — как у `brand_ids`: строка пар
через запятую, по возрастанию («3:12,3:15,8:40»). Прежний вид — ОДНА марка
(`brand_id`) и ОДНА модель (`car_model_id`) — остаётся как был: такие фильтры
пишутся в `car_model_id`, а `car_model_ids` у них пустой. Так у текущих
подписчиков не меняется ни одна строка (миграция данных не нужна: старая
`car_model_id` читается как список из одной модели), а откат на прежний код
видит в `car_model_id` ровно то, что тот код понимает. Всё остальное
(две модели и больше, модель при нескольких марках) — только в `car_model_ids`,
`car_model_id` тогда NULL.

Чтение — `filter_model_pairs`: сначала `car_model_ids`, затем `car_model_id`.
Совпадение — `model_allows`: у legacy-фильтра — ровно прежнее сравнение
`listing.car_model_id == car_model_id`.
"""

from __future__ import annotations

from collections.abc import Iterable

# Потолок моделей на фильтр: подпись и панель должны оставаться читаемыми.
MAX_FILTER_MODELS = 10

Pair = tuple[int, int]  # (brand_id, car_model_id)


def pack_model_pairs(pairs: Iterable[Pair] | None) -> str | None:
    """Пары → строка для `car_model_ids` (пусто → None)."""
    unique = sorted({(int(b), int(m)) for b, m in (pairs or ()) if int(b) > 0 and int(m) > 0})
    return ",".join(f"{b}:{m}" for b, m in unique) or None


def unpack_model_pairs(value: str | None) -> tuple[Pair, ...]:
    if not value:
        return ()
    pairs = set()
    for part in value.split(","):
        brand, _, model = part.strip().partition(":")
        if brand.isdigit() and model.isdigit():
            pairs.add((int(brand), int(model)))
    return tuple(sorted(pairs))


def model_fields(brand_ids: Iterable[int], pairs: Iterable[Pair]) -> dict:
    """Выбор марок и моделей → `car_model_id` / `car_model_ids` фильтра.

    Модели марок, которых нет в выборе, отбрасываются (сняли марку — ушли и её
    модели). Одна марка + одна модель — прежний вид (`car_model_id`).
    """
    brands = {int(b) for b in brand_ids}
    kept = sorted({(int(b), int(m)) for b, m in pairs if int(b) in brands})
    if len(brands) == 1 and len(kept) == 1:
        return {"car_model_id": kept[0][1], "car_model_ids": None}
    return {"car_model_id": None, "car_model_ids": pack_model_pairs(kept)}


def filter_model_pairs(user_filter) -> tuple[Pair, ...]:
    """Пары фильтра; legacy `car_model_id` — пара с его маркой (`brand_id`).

    Марки у legacy-модели может не быть (очень старые строки) — тогда пара
    (0, модель): для показа модели, совпадение всё равно идёт по `model_allows`.
    """
    pairs = unpack_model_pairs(getattr(user_filter, "car_model_ids", None))
    if pairs:
        return pairs
    if user_filter.car_model_id is not None:
        return ((user_filter.brand_id or 0, user_filter.car_model_id),)
    return ()


def model_allows(user_filter, listing) -> bool:
    """Проходит ли объявление по моделям фильтра (марку проверяют отдельно).

    Набор пар: у марки, для которой выбраны модели, — только они; марка без
    выбранных моделей — любая модель. Legacy `car_model_id` — прежнее точное
    сравнение, без оглядки на марку.
    """
    pairs = unpack_model_pairs(getattr(user_filter, "car_model_ids", None))
    if pairs:
        chosen = {m for b, m in pairs if b == listing.brand_id}
        return not chosen or listing.car_model_id in chosen
    if user_filter.car_model_id is not None:
        return listing.car_model_id == user_filter.car_model_id
    return True


def has_models(user_filter) -> bool:
    return bool(getattr(user_filter, "car_model_ids", None)) or user_filter.car_model_id is not None


def group_models_by_brand(
    brands: Iterable[tuple[int, str]], models: Iterable[tuple[int, str, str]]
) -> list[tuple[str, list[str]]]:
    """Марки фильтра (id, имя) с их моделями (id марки, имя марки, имя модели).

    Порядок — как у марок; модели без выбранной марки (очень старые строки) —
    в конце. Моделей нет вовсе — пустой список (подпись остаётся прежней).
    """
    models = list(models)
    if not models:
        return []
    by_brand: dict[int, list[str]] = {}
    for brand_id, _, name in models:
        by_brand.setdefault(brand_id, []).append(name)
    groups = []
    known = set()
    for brand_id, name in brands:
        groups.append((name, by_brand.get(brand_id, [])))
        known.add(brand_id)
    for brand_id, brand_name, name in models:
        if brand_id not in known:
            groups.append((brand_name, by_brand[brand_id]))
            known.add(brand_id)
    return groups


def models_label(groups: Iterable[tuple[str, list[str]]], *, per_brand: int = 3, brands_limit: int = 3) -> str:
    """«Toyota Camry / Corolla, Lexus» — марки с выбранными моделями.

    `groups` — (марка, её модели) в порядке показа; пустой список — любая модель.
    """
    parts = []
    for brand, models in groups:
        if not models:
            parts.append(brand)
            continue
        shown = " / ".join(models[:per_brand])
        tail = f" +{len(models) - per_brand}" if len(models) > per_brand else ""
        parts.append(f"{brand} {shown}{tail}".strip())
    head = ", ".join(parts[:brands_limit])
    return f"{head} +{len(parts) - brands_limit}" if len(parts) > brands_limit else head
