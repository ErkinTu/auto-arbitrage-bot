"""Панель фильтра: одно сообщение, 8 шагов со статусом (план 31.10.2026, п. 2.7).

Замена пошагового визарда, где на каждый шаг приходило новое сообщение, а
готовый фильтр можно было только удалить. Здесь — чистые функции без aiogram:
черновик фильтра, отрисовка текста и кнопок, разбор ручного ввода, применение
нажатия. Хендлеры (`handlers.py`) только хранят черновик в FSM и перерисовывают
сообщение.

Черновик — обычный dict (лежит в данных FSM): ключи = поля `user_filters`, плюс
имена марки/модели для показа и `done` — пройденные шаги. Отсутствующее поле =
«любой». ✅ ставится за ПРОЙДЕННЫЙ шаг, а не за непустое значение: «Все марки»
и «вся КР» — тоже ответ (проверка владельцем 01.11.2026: выбранное «Все марки»
оставалось ⬜ и читалось как «не сработало»).

Решения владельца (31.10.2026): «ниже рынка» с процентом — один шаг (5/10/20/не
важно); фильтр без марки разрешён, но с подсказкой про низкий приоритет;
редактирование — кнопкой ✏️ в «Мои фильтры» и командой /edit_filter.

Шаг 8 «Топливо» (план 01.11.2026, п. Е) — выбор нескольких вариантов:
нажатие переключает тип и оставляет на шаге, «Все типы» сбрасывает.

Шаг 1 «Марка» (решение владельца 10.11.2026) — тоже несколько: нажатие на марку
переключает её, «Готово →» идёт дальше, «Все марки» сбрасывает. Кнопка группы
(«Японские марки») отмечает разом её марки — дальше лишнюю можно снять.
В черновике — `brand_ids` и `brand_labels` (имена в том же порядке);
`brand_id`/`brand_name` — производные «ровно одна марка». Хранение —
`services/filter_brands.py`.

Шаг 2 «Модель» (задача 102, 01.12.2026) — тоже несколько, и модели привязаны
к своей марке: «Toyota Camry, Corolla + Lexus любой». В черновике — `models`:
список `[id марки, id модели, имя]`; хранение — `services/filter_models.py`.
Одна марка — сразу её модели; несколько — список марок с кнопками «модели ▸»
(и такие же кнопки на шаге марок), открытая марка — `model_brand`. Марку или
модель можно найти текстом на шагах 1–2: «Camry», «toyota camry».
"""

from __future__ import annotations

import html
import re
from datetime import datetime, timezone

from aiogram.filters.callback_data import CallbackData
from aiogram.types import InlineKeyboardMarkup
from aiogram.utils.keyboard import InlineKeyboardBuilder

from app.bot.messages import format_filter_line, price_range_label
from app.services.filter_brands import MAX_FILTER_BRANDS, brands_label, pack_brand_ids
from app.services.filter_models import MAX_FILTER_MODELS, group_models_by_brand, model_fields, models_label
from app.services.filter_presets import BRAND_GROUPS, brand_group_label
from app.services.fuel import (
    FUEL_GROUPS,
    FUEL_LABELS,
    fuel_groups_label,
    pack_fuel_groups,
    unpack_fuel_groups,
)
from app.services.regions import ALL_CARS_CODE, LOCAL, REGION_CHOICES, REGION_LABELS

# Границы ручного ввода — те же, что были у визарда.
MIN_YEAR = 1950
MAX_MILEAGE_KM = 1_500_000
MAX_PRICE_USD = 5_000_000

(
    STEP_BRAND,
    STEP_MODEL,
    STEP_YEARS,
    STEP_MILEAGE,
    STEP_PRICE,
    STEP_MARKET,
    STEP_REGION,
    STEP_FUEL,
) = range(1, 9)
# 8 — и предел Telegram на кнопки в одном ряду (ряд «1…8» под панелью).
STEPS = (
    STEP_BRAND,
    STEP_MODEL,
    STEP_YEARS,
    STEP_MILEAGE,
    STEP_PRICE,
    STEP_MARKET,
    STEP_REGION,
    STEP_FUEL,
)
STEP_TITLES = {
    STEP_BRAND: "Марка",
    STEP_MODEL: "Модель",
    STEP_YEARS: "Годы",
    STEP_MILEAGE: "Пробег",
    STEP_PRICE: "Цена",
    STEP_MARKET: "Рынок",
    STEP_REGION: "Регион",
    STEP_FUEL: "Топливо",
}
# Шаги, где принимается ввод текстом (на 1–2 — поиск марки/модели).
TEXT_STEPS = (STEP_BRAND, STEP_MODEL, STEP_YEARS, STEP_MILEAGE, STEP_PRICE, STEP_MARKET)

MODELS_PER_PAGE = 30  # у Toyota 111 моделей, а в сообщении не больше ~100 кнопок
MARKET_PERCENTS = (5, 10, 20)
# Выгода в $ к «ниже рынка» (задача 95): −20 % от $1500 — всего $300.
DEAL_USD_QUICK = (500, 1_000, 2_000)
MAX_DEAL_USD = 100_000
YEAR_QUICK = (2010, 2015, 2018)
AGE_QUICK = 5
MILEAGE_QUICK = (100_000, 150_000, 200_000)
PRICE_QUICK = (5_000, 10_000, 15_000, 20_000)
# Цена «от» (задача 95): чтобы не приходили машины за $1000 — обычно старьё или ошибка цены.
PRICE_FROM_QUICK = (2_000, 3_000, 5_000, 10_000)

LINE = "━━━━━━━━━━━━━━━━"
ALL_CARS_HINT = (
    "💡 Фильтр на все марки без «ниже рынка» - самый широкий: при лимите пушей за "
    "цикл его объявления идут последними."
)


class PanelCB(CallbackData, prefix="fp"):
    """Нажатие в панели. action — что сделать, value — с каким значением."""

    action: str
    value: str = ""


# --- черновик ---------------------------------------------------------------------


def new_draft() -> dict:
    """Новый фильтр: всё «любое», регион — вся КР (зарубежные без растаможки шумят)."""
    return {"region": LOCAL, "below_market_only": False, "done": []}


def mark_done(draft: dict, *steps: int) -> dict:
    done = set(draft.get("done") or ())
    done.update(steps)
    return {**draft, "done": sorted(done)}


def is_done(draft: dict, step: int) -> bool:
    return step in (draft.get("done") or ()) or step_value(draft, step) is not None


def _draft_brands(draft: dict) -> list[int]:
    """Выбранные марки черновика (старый черновик без `brand_ids` — по `brand_id`)."""
    if "brand_ids" in draft:
        return list(draft.get("brand_ids") or [])
    return [draft["brand_id"]] if draft.get("brand_id") else []


def _draft_models(draft: dict) -> list[list]:
    """Выбранные модели черновика: `[id марки, id модели, имя]`."""
    return [list(item) for item in draft.get("models") or ()]


def _model_brand(draft: dict) -> int | None:
    """Марка, чьи модели сейчас открыты на шаге 2; None — список марок (или марок нет)."""
    ids = _draft_brands(draft)
    if len(ids) == 1:
        return ids[0]
    current = draft.get("model_brand")
    return current if current in ids else None


# Для хендлеров: какие марки выбраны и чьи модели открыты.
def draft_brand_ids(draft: dict) -> list[int]:
    return _draft_brands(draft)


def current_model_brand(draft: dict) -> int | None:
    return _model_brand(draft)


def _brand_label(draft: dict, brand_id: int) -> str:
    names = dict(zip(_draft_brands(draft), draft.get("brand_labels") or ()))
    return names.get(brand_id) or draft.get("brand_name") or ""


def _model_groups(draft: dict) -> list[tuple[str, list[str]]]:
    ids = _draft_brands(draft)
    labels = draft.get("brand_labels") or [draft.get("brand_name") or ""] * len(ids)
    models = [(b, "", name) for b, _, name in _draft_models(draft)]
    return group_models_by_brand(list(zip(ids, labels)), models)


def _set_brands(draft: dict, ids: list[int], labels: list[str]) -> dict:
    """Записать выбор марок и производные «ровно одна марка».

    Модели снятых марок уходят вместе с ними, остальные остаются.
    """
    single = len(ids) == 1
    chosen = set(ids)
    draft["models"] = [item for item in _draft_models(draft) if item[0] in chosen]
    if draft.get("model_brand") not in chosen:
        draft["model_brand"] = None
    draft.update(
        brand_ids=ids,
        brand_labels=labels,
        brand_id=ids[0] if single else None,
        brand_name=labels[0] if single else None,
        brand_group=None,
    )
    return draft


def draft_from_filter(item) -> dict:
    """Черновик из готового фильтра (`db.FilterDTO`) — для редактирования.

    Legacy-группа приходит уже развёрнутой в марки (`FilterDTO.brand_ids`):
    сохранённая правка запишет её набором марок.
    """
    if item.brand_ids:
        ids, labels = list(item.brand_ids), list(item.brand_names)
    elif item.brand_id:
        ids, labels = [item.brand_id], [item.brand_name or ""]
    else:
        ids, labels = [], []
    return {
        "brand_ids": ids,
        "brand_labels": labels,
        "brand_id": item.brand_id if len(ids) == 1 else None,
        "brand_name": item.brand_name if len(ids) == 1 else None,
        "brand_group": item.brand_group if not ids else None,
        "models": [[m.brand_id, m.id, m.name] for m in item.models]
        or ([[item.brand_id, item.car_model_id, item.model_name or ""]] if item.car_model_id and item.brand_id else []),
        "model_brand": None,
        "year_from": item.year_from,
        "year_to": item.year_to,
        "max_age_years": item.max_age_years,
        "mileage_max_km": item.mileage_max_km,
        "price_max_usd": item.price_max_usd,
        "price_min_usd": item.price_min_usd,
        "below_market_only": item.below_market_only,
        "below_market_percent": item.below_market_percent,
        "below_market_min_usd": item.below_market_min_usd,
        "region": item.region,
        "skip_foreign": item.skip_foreign,
        "fuel_groups": item.fuel_groups,
        # Сохранённый фильтр — каждый шаг уже решён, «любой» тоже.
        "done": list(STEPS),
    }


def filter_fields(draft: dict) -> dict:
    """Поля для `db.create_filter` / `db.update_filter`."""
    below = bool(draft.get("below_market_only"))
    ids = _draft_brands(draft)
    single = ids[0] if len(ids) == 1 else None
    return {
        "brand_id": single,
        "brand_ids": pack_brand_ids(ids),
        **model_fields(ids, [(b, m) for b, m, _ in _draft_models(draft)]),
        "year_from": draft.get("year_from"),
        "year_to": draft.get("year_to"),
        "mileage_max_km": draft.get("mileage_max_km"),
        "price_max_usd": draft.get("price_max_usd"),
        "price_min_usd": draft.get("price_min_usd"),
        "below_market_only": below,
        "below_market_percent": draft.get("below_market_percent") if below else None,
        "below_market_min_usd": draft.get("below_market_min_usd") if below else None,
        "skip_foreign": bool(draft.get("skip_foreign")),
        "region": draft.get("region"),
        "brand_group": None if ids else draft.get("brand_group"),
        "max_age_years": draft.get("max_age_years"),
        "fuel_groups": draft.get("fuel_groups"),
    }


def summary(draft: dict) -> str:
    fields = filter_fields(draft)
    return format_filter_line(
        brand_name=draft.get("brand_name") if fields["brand_id"] else None,
        brand_names=draft.get("brand_labels") or () if fields["brand_ids"] else (),
        model_name=None,
        models_by_brand=_model_groups(draft),
        year_from=fields["year_from"],
        year_to=fields["year_to"],
        mileage_max_km=fields["mileage_max_km"],
        price_max_usd=fields["price_max_usd"],
        price_min_usd=fields["price_min_usd"],
        below_market_only=fields["below_market_only"],
        below_market_percent=fields["below_market_percent"],
        below_market_min_usd=fields["below_market_min_usd"],
        skip_foreign=fields["skip_foreign"],
        region=fields["region"],
        brand_group=fields["brand_group"],
        max_age_years=fields["max_age_years"],
        fuel_groups=fields["fuel_groups"],
    )


# --- значения шагов для показа ----------------------------------------------------


def _fmt(value: float) -> str:
    return f"{int(round(value)):,}".replace(",", " ")


def years_label(draft: dict) -> str | None:
    if draft.get("max_age_years"):
        return f"не старше {draft['max_age_years']} лет"
    year_from, year_to = draft.get("year_from"), draft.get("year_to")
    if year_from and year_to:
        return str(year_from) if year_from == year_to else f"{year_from}-{year_to}"
    if year_from:
        return f"от {year_from}"
    if year_to:
        return f"до {year_to}"
    return None


def step_value(draft: dict, step: int) -> str | None:
    """Выбранное значение шага; None — «любой» (шаг не задан)."""
    if step == STEP_BRAND:
        ids = _draft_brands(draft)
        if len(ids) == 1:
            return draft.get("brand_name")
        if ids:
            return brands_label(draft.get("brand_labels") or [str(i) for i in ids])
        return brand_group_label(draft.get("brand_group"))
    if step == STEP_MODEL:
        if not _draft_models(draft):
            return None
        groups = _model_groups(draft)
        if len(groups) == 1:
            return models_label([("", groups[0][1])])
        return models_label(groups)
    if step == STEP_YEARS:
        return years_label(draft)
    if step == STEP_MILEAGE:
        value = draft.get("mileage_max_km")
        return f"до {_fmt(value)} км" if value else None
    if step == STEP_PRICE:
        return price_range_label(draft.get("price_min_usd"), draft.get("price_max_usd"))
    if step == STEP_MARKET:
        if not draft.get("below_market_only"):
            return None
        percent = draft.get("below_market_percent")
        text = f"ниже на {percent}%+" if percent else "только ниже рынка"
        if draft.get("below_market_min_usd"):
            text += f", выгода от ${_fmt(draft['below_market_min_usd'])}"
        return text
    if step == STEP_REGION:
        region = draft.get("region")
        if region == LOCAL:
            return None  # по умолчанию
        return REGION_LABELS.get(region, "все авто, вкл. зарубежные") if region else "все авто, вкл. зарубежные"
    if step == STEP_FUEL:
        return fuel_groups_label(draft.get("fuel_groups"))
    raise ValueError(step)


_EMPTY_LABELS = {
    STEP_BRAND: "все марки",
    STEP_MODEL: "любая",
    STEP_YEARS: "любые",
    STEP_MILEAGE: "любой",
    STEP_PRICE: "любая",
    STEP_MARKET: "не важно",
    STEP_REGION: "вся КР",
    STEP_FUEL: "все типы",
}

_PROMPTS = {
    STEP_BRAND: (
        f"Марки - можно отметить несколько (до {MAX_FILTER_BRANDS}), затем «Готово». "
        "Модели - на шаге 2, у каждой марки свои. «Все марки» - без ограничения."
    ),
    STEP_MODEL: (
        f"Модели - можно отметить несколько (до {MAX_FILTER_MODELS}), затем «Готово». "
        "«Любая модель» - без ограничения."
    ),
    STEP_YEARS: "Годы выпуска. Пример: <code>2015-2022</code>, <code>от 2018</code> или <code>до 2012</code>.",
    STEP_MILEAGE: "Максимальный пробег, км. Пример: <code>150000</code> или <code>150к</code>.",
    STEP_PRICE: (
        "Цена, $: «от» и «до». Пример: <code>5000-15000</code>, <code>от 3к</code>, "
        "<code>до 15к</code>."
    ),
    STEP_MARKET: (
        "Присылать только авто дешевле средней цены по рынку? «Выгода от $» отсекает "
        "дешёвые машины, где процент - это копейки. Можно ввести сумму: <code>700</code>."
    ),
    STEP_REGION: "Откуда показывать авто. ⚠️ У зарубежных цена обычно без растаможки.",
    STEP_FUEL: (
        "Тип топлива - можно отметить несколько. Плагин-гибриды - в «Гибрид». "
        "Если топливо в объявлении не указано, по выбранным типам оно не придёт."
    ),
}


# --- отрисовка ----------------------------------------------------------------------


def render_text(draft: dict, step: int, *, editing: bool = False, notice: str | None = None) -> str:
    title = "✏️ Изменение фильтра" if editing else "🔧 Новый фильтр"
    lines = [f"<b>{title}</b>", LINE]
    for number in STEPS:
        value = step_value(draft, number)
        shown = html.escape(value) if value else _EMPTY_LABELS[number]
        if number == step:
            mark, tail = "✏️", "  ← сейчас"
        else:
            mark, tail = ("✅" if is_done(draft, number) else "⬜"), ""
        lines.append(f"{mark} {number} {STEP_TITLES[number]}: {shown}{tail}")
    lines.append(LINE)
    lines.append(f"Итог: {html.escape(summary(draft))}")
    if not _draft_brands(draft) and not draft.get("brand_group") and not draft.get("below_market_only"):
        lines.append(ALL_CARS_HINT)
    lines.append("")
    if notice:
        # «✅ Добавил …» после поиска — не предупреждение.
        lines.append(html.escape(notice) if notice.startswith("✅") else f"⚠️ {html.escape(notice)}")
    prompt = _PROMPTS[step]
    if step == STEP_MODEL:
        if not _draft_brands(draft):
            prompt = "Модель выбирается после марки - сначала шаг 1. Или напишите модель сообщением: <code>Camry</code>."
        elif _model_brand(draft) is None:
            prompt = (
                "Марок несколько - у каждой свои модели: нажмите «модели ▸» у марки. "
                "Марка без выбранных моделей - любая модель."
            )
        else:
            prompt = f"Модели {html.escape(_brand_label(draft, _model_brand(draft)))}. " + prompt
    if step in (STEP_BRAND, STEP_MODEL):
        prompt += "\nМожно найти марку или модель, написав её сообщением: <code>Camry</code>."
    elif step in TEXT_STEPS:
        prompt += "\nМожно написать своё значение сообщением."
    lines.append(prompt)
    return "\n".join(lines)


def _button(builder: InlineKeyboardBuilder, text: str, action: str, value: object = "") -> None:
    builder.button(text=text, callback_data=PanelCB(action=action, value=str(value)))


def _chosen(text: str, chosen: bool) -> str:
    return f"• {text} •" if chosen else text


def render_keyboard(
    draft: dict,
    step: int,
    *,
    editing: bool = False,
    brands=(),
    models=(),
    model_page: int = 0,
) -> InlineKeyboardMarkup:
    """Кнопки текущего шага + ряд 1–7 + «Создать/Сохранить» и «Отмена»."""
    builder = InlineKeyboardBuilder()
    sizes: list[int] = []

    if step == STEP_BRAND:
        chosen_ids = set(_draft_brands(draft))
        _button(builder, _chosen("🌐 Все марки", not chosen_ids and not draft.get("brand_group")), "brand", 0)
        sizes.append(1)
        for code, (label, members) in BRAND_GROUPS.items():
            member_ids = {b.id for b in brands if b.name in members}
            full = bool(member_ids) and member_ids <= chosen_ids
            _button(builder, f"{'✅' if full else '🧩'} {label}", "group", code)
            sizes.append(1)
        for brand in brands:
            _button(builder, f"✅ {brand.name}" if brand.id in chosen_ids else brand.name, "brand", brand.id)
        sizes.extend(_pairs(len(brands)))
        if len(chosen_ids) > 1:
            # Несколько марок — у каждой своя кнопка моделей (задача 102 п.4).
            ordered = _draft_brands(draft)
            for brand_id in ordered:
                _button(builder, _models_button(draft, brand_id), "mbrand", brand_id)
            sizes.extend(_pairs(len(ordered)))
        if chosen_ids:
            _button(builder, f"Готово ({len(chosen_ids)}) →", "bdone")
            sizes.append(1)
    elif step == STEP_MODEL:
        current = _model_brand(draft)
        if current is not None:
            chosen_models = {m for b, m, _ in _draft_models(draft) if b == current}
            multi = len(_draft_brands(draft)) > 1
            any_label = f"🔓 Любая модель {_brand_label(draft, current)}" if multi else "🔓 Любая модель"
            _button(builder, _chosen(any_label, not chosen_models), "model", 0)
            sizes.append(1)
            pages = max(1, -(-len(models) // MODELS_PER_PAGE))
            page = min(max(model_page, 0), pages - 1)
            chunk = list(models)[page * MODELS_PER_PAGE : (page + 1) * MODELS_PER_PAGE]
            for model in chunk:
                _button(builder, f"✅ {model.name}" if model.id in chosen_models else model.name, "model", model.id)
            sizes.extend(_pairs(len(chunk)))
            if pages > 1:
                _button(builder, "◀", "mpage", (page - 1) % pages)
                _button(builder, f"{page + 1}/{pages}", "noop")
                _button(builder, "▶", "mpage", (page + 1) % pages)
                sizes.append(3)
            if multi:
                _button(builder, "◀ К маркам", "mbrand", 0)
                _button(builder, "Готово →", "mdone")
                sizes.append(2)
            else:
                done = f"Готово ({len(chosen_models)}) →" if chosen_models else "Готово →"
                _button(builder, done, "mdone")
                sizes.append(1)
        elif _draft_brands(draft):
            for brand_id in _draft_brands(draft):
                _button(builder, _models_button(draft, brand_id), "mbrand", brand_id)
                sizes.append(1)
            _button(builder, "Готово →", "mdone")
            sizes.append(1)
        else:
            _button(builder, "→ 1 Марка", "step", STEP_BRAND)
            sizes.append(1)
    elif step == STEP_YEARS:
        for year in YEAR_QUICK:
            current = draft.get("year_from") == year and not draft.get("year_to") and not draft.get("max_age_years")
            _button(builder, _chosen(f"{year}+", current), "years", year)
        _button(builder, _chosen(f"Новее {AGE_QUICK} лет", draft.get("max_age_years") == AGE_QUICK), "years", f"age{AGE_QUICK}")
        _button(builder, _chosen("Любые", years_label(draft) is None), "years", "any")
        _button(builder, "✍️ Ввести свои", "input", step)
        sizes.extend([4, 2])
    elif step == STEP_MILEAGE:
        for value in MILEAGE_QUICK:
            _button(builder, _chosen(f"до {_fmt(value)}", draft.get("mileage_max_km") == value), "mileage", value)
        _button(builder, _chosen("Любой", not draft.get("mileage_max_km")), "mileage", "any")
        _button(builder, "✍️ Ввести свой", "input", step)
        sizes.extend([3, 2])
    elif step == STEP_PRICE:
        for value in PRICE_FROM_QUICK:
            _button(builder, _chosen(f"от ${value // 1000}k", draft.get("price_min_usd") == value), "pmin", value)
        for value in PRICE_QUICK:
            _button(builder, _chosen(f"до ${value // 1000}k", draft.get("price_max_usd") == value), "price", value)
        none_chosen = not draft.get("price_max_usd") and not draft.get("price_min_usd")
        _button(builder, _chosen("Любая", none_chosen), "price", "any")
        _button(builder, "✍️ Ввести свою", "input", step)
        sizes.extend([4, 4, 2])
    elif step == STEP_MARKET:
        below = bool(draft.get("below_market_only"))
        for percent in MARKET_PERCENTS:
            _button(builder, _chosen(f"ниже на {percent}%", below and draft.get("below_market_percent") == percent), "market", percent)
        deal = draft.get("below_market_min_usd") if below else None
        for amount in DEAL_USD_QUICK:
            _button(builder, _chosen(f"выгода от ${_fmt(amount)}", deal == amount), "deal", amount)
        _button(builder, _chosen("Не важно", not below), "market", "off")
        _button(builder, "✍️ Ввести выгоду", "input", step)
        sizes.extend([3, 3, 2])
    elif step == STEP_REGION:
        region = draft.get("region")
        _button(builder, _chosen("🌐 Все авто (вкл. зарубежные)", region is None), "region", ALL_CARS_CODE)
        sizes.append(1)
        for code, label in REGION_CHOICES:
            _button(builder, _chosen(label, region == code), "region", code)
        sizes.extend([1, *_pairs(len(REGION_CHOICES) - 1)])
    elif step == STEP_FUEL:
        chosen = unpack_fuel_groups(draft.get("fuel_groups"))
        _button(builder, _chosen("🌐 Все типы", not chosen), "fuel", FUEL_ALL)
        sizes.append(1)
        for code in FUEL_GROUPS:
            mark = "✅" if code in chosen else "▫️"
            _button(builder, f"{mark} {FUEL_LABELS[code]}", "fuel", code)
        sizes.extend(_pairs(len(FUEL_GROUPS)))

    for number in STEPS:
        _button(builder, f"[{number}]" if number == step else str(number), "step", number)
    sizes.append(len(STEPS))
    _button(builder, "💾 Сохранить" if editing else "💾 Создать фильтр", "save")
    _button(builder, "✖ Отмена", "cancel")
    sizes.append(2)
    builder.adjust(*sizes)
    return builder.as_markup()


def _models_button(draft: dict, brand_id: int) -> str:
    """«Toyota: Camry, Corolla ▸» / «Lexus: все модели ▸»."""
    names = [name for b, _, name in _draft_models(draft) if b == brand_id]
    chosen = models_label([("", names)], per_brand=2) if names else "все модели"
    return f"{_brand_label(draft, brand_id)}: {chosen} ▸"


def _ordered(ids: set[int], names: dict[int, str]) -> tuple[list[int], list[str]]:
    """Марки по имени — подпись фильтра не зависит от порядка нажатий."""
    ordered = sorted(ids, key=lambda i: names.get(i, "").lower())
    return ordered, [names.get(i, "") for i in ordered]


def _pairs(count: int) -> list[int]:
    return [2] * (count // 2) + ([1] if count % 2 else [])


# --- применение нажатий -------------------------------------------------------------


def next_step(step: int) -> int:
    return min(step + 1, STEPS[-1])


_ACTION_STEPS = {
    "brand": STEP_BRAND,
    "group": STEP_BRAND,
    "bdone": STEP_BRAND,
    "model": STEP_MODEL,
    "mbrand": STEP_MODEL,
    "mdone": STEP_MODEL,
    "years": STEP_YEARS,
    "mileage": STEP_MILEAGE,
    "price": STEP_PRICE,
    "pmin": STEP_PRICE,
    "deal": STEP_MARKET,
    "market": STEP_MARKET,
    "region": STEP_REGION,
    "fuel": STEP_FUEL,
}
# Выбор нескольких вариантов: нажатие не уводит со шага. Цена «от» — тоже:
# следом обычно выбирают «до» (задача 95).
_STAY_ACTIONS = frozenset({"fuel", "group", "pmin", "mbrand"})
FUEL_ALL = "all"


def brand_limit_reached(draft: dict, action: str, value: str, brands=()) -> bool:
    """Нажатие добавит марок сверх `MAX_FILTER_BRANDS` — хендлер покажет отказ."""
    chosen = set(_draft_brands(draft))
    if action == "brand" and value.isdigit() and int(value) and int(value) not in chosen:
        return len(chosen) + 1 > MAX_FILTER_BRANDS
    if action == "group" and value in BRAND_GROUPS:
        members = {b.id for b in brands if b.name in BRAND_GROUPS[value][1]}
        return len(chosen | members) > MAX_FILTER_BRANDS
    return False


def model_limit_reached(draft: dict, action: str, value: str) -> bool:
    """Нажатие добавит модель сверх `MAX_FILTER_MODELS` — хендлер покажет отказ."""
    if action != "model" or not value.isdigit() or not int(value):
        return False
    chosen = {m for _, m, _ in _draft_models(draft)}
    return int(value) not in chosen and len(chosen) + 1 > MAX_FILTER_MODELS


def apply_choice(draft: dict, action: str, value: str, brands=(), models=()) -> tuple[dict, bool]:
    """Применяет кнопку выбора; возвращает (черновик, перейти ли к следующему шагу).

    Топливо и марки — переключатели: черновик меняется, шаг остаётся (False);
    дальше — «Готово →» (`bdone`) или «Все марки». `brands` — каталог марок
    (`db.list_brands`): из него имена выбранных и состав группы. Модели — тоже
    переключатели; `models` — модели открытой марки (`db.list_models`).

    Принятый выбор отмечает шаг пройденным; «Все марки» и группа — ещё и шаг
    модели (выбирать её не из чего). Неизвестное значение (старая кнопка,
    подделанный callback) не меняет черновик.
    """
    multi = len(_draft_brands(draft)) > 1
    brand_open = _model_brand(draft) is not None
    new, accepted = _apply_choice(draft, action, value, brands, models)
    if not accepted:
        return draft, False
    steps = [_ACTION_STEPS[action]]
    if action in ("brand", "group", "bdone") and not _draft_brands(new):
        steps.append(STEP_MODEL)  # без марок модели выбирать не из чего
    if action == "brand":
        # Марка — переключатель; дальше идёт только «Все марки» (value 0).
        return mark_done(new, *steps), value == "0"
    if action == "model":
        # Модель — переключатель; «Любая модель» у единственной марки — дальше.
        return mark_done(new, *steps), value == "0" and not multi
    if action == "mdone":
        # «Готово» в моделях одной из нескольких марок — назад к списку марок.
        return mark_done(new, *steps), not (multi and brand_open)
    return mark_done(new, *steps), action not in _STAY_ACTIONS


def _apply_choice(draft: dict, action: str, value: str, brands=(), models=()) -> tuple[dict, bool]:
    draft = dict(draft)
    names = {b.id: b.name for b in brands}
    if action == "brand":
        brand_id = int(value) if value.isdigit() else -1
        if brand_id < 0:
            return draft, False
        if brand_id == 0:
            return _set_brands(draft, [], []), True
        if brand_id not in names:
            return draft, False  # марки нет в каталоге (старая кнопка)
        chosen = set(_draft_brands(draft)) ^ {brand_id}
        if len(chosen) > MAX_FILTER_BRANDS:
            return draft, False
        return _set_brands(draft, *_ordered(chosen, names)), True
    if action == "group":
        if value not in BRAND_GROUPS:
            return draft, False
        members = {i for i, n in names.items() if n in BRAND_GROUPS[value][1]}
        if not members:
            return draft, False
        chosen = set(_draft_brands(draft))
        # Повторное нажатие на полностью отмеченную группу снимает её.
        chosen = chosen - members if members <= chosen else chosen | members
        if len(chosen) > MAX_FILTER_BRANDS:
            return draft, False
        return _set_brands(draft, *_ordered(chosen, names)), True
    if action == "bdone":
        return draft, bool(_draft_brands(draft))
    if action == "model":
        current = _model_brand(draft)
        if not value.isdigit() or current is None:
            return draft, False
        model_id = int(value)
        kept = [item for item in _draft_models(draft) if not (item[0] == current and (not model_id or item[1] == model_id))]
        if model_id and len(kept) == len(_draft_models(draft)):
            # Не было — добавить (только модель из списка открытой марки).
            model = next((m for m in models if m.id == model_id), None)
            if model is None or len(kept) + 1 > MAX_FILTER_MODELS:
                return draft, False
            kept.append([current, model.id, model.name])
        draft["models"] = sorted(kept, key=lambda item: (item[0], item[2].lower()))
        if not model_id and len(_draft_brands(draft)) > 1:
            draft["model_brand"] = None  # «Любая модель Lexus» — назад к маркам
        return draft, True
    if action == "mbrand":
        if not value.isdigit() or (int(value) and int(value) not in _draft_brands(draft)):
            return draft, False
        draft["model_brand"] = int(value) or None
        return draft, True
    if action == "mdone":
        if len(_draft_brands(draft)) > 1 and _model_brand(draft) is not None:
            draft["model_brand"] = None
        return draft, True
    if action == "years":
        if value == "any":
            draft.update(year_from=None, year_to=None, max_age_years=None)
        elif value.startswith("age") and value[3:].isdigit():
            draft.update(year_from=None, year_to=None, max_age_years=int(value[3:]))
        elif value.isdigit():
            draft.update(year_from=int(value), year_to=None, max_age_years=None)
        else:
            return draft, False
        return draft, True
    if action == "price" and value == "any":
        draft.update(price_min_usd=None, price_max_usd=None)
        return draft, True
    if action in ("price", "pmin"):
        # Повторное нажатие на выбранную границу снимает её; граница, вставшая
        # «поперёк» другой (от $10k при до $5k), сбрасывает другую.
        if not value.isdigit():
            return draft, False
        key, other = ("price_max_usd", "price_min_usd") if action == "price" else ("price_min_usd", "price_max_usd")
        amount = float(value)
        draft[key] = None if draft.get(key) == amount else amount
        low, high = draft.get("price_min_usd"), draft.get("price_max_usd")
        if low is not None and high is not None and low >= high:
            draft[other] = None
        return draft, True
    if action == "mileage":
        if value == "any":
            draft["mileage_max_km"] = None
        elif value.isdigit():
            draft["mileage_max_km"] = int(value)
        else:
            return draft, False
        return draft, True
    if action == "deal":
        # Выгода — только к «ниже рынка»: без процента включаем самый мягкий.
        if not value.isdigit():
            return draft, False
        amount = int(value)
        if draft.get("below_market_only") and draft.get("below_market_min_usd") == amount:
            draft["below_market_min_usd"] = None  # повторное нажатие снимает
        else:
            _enable_market(draft)
            draft["below_market_min_usd"] = amount
        return draft, True
    if action == "market":
        if value == "off":
            draft.update(below_market_only=False, below_market_percent=None, below_market_min_usd=None)
        elif value.isdigit():
            draft.update(below_market_only=True, below_market_percent=int(value))
        else:
            return draft, False
        return draft, True
    if action == "region":
        if value == ALL_CARS_CODE:
            draft["region"] = None
        elif value in REGION_LABELS:
            draft["region"] = value
        else:
            return draft, False
        # Явно выбранный регион отменяет legacy-флаг «без зарубежных».
        draft["skip_foreign"] = False
        return draft, True
    if action == "fuel":
        if value == FUEL_ALL:
            draft["fuel_groups"] = None
        elif value in FUEL_LABELS:
            chosen = set(unpack_fuel_groups(draft.get("fuel_groups")))
            chosen ^= {value}
            # Пусто или все пять — это «все типы» (None), см. pack_fuel_groups.
            draft["fuel_groups"] = pack_fuel_groups(chosen)
        else:
            return draft, False
        return draft, True
    return draft, False


# --- ручной ввод ----------------------------------------------------------------------

_YEAR_RANGE_RE = re.compile(r"^\s*(\d{4})\s*[-–—]\s*(\d{4})\s*$")
_YEAR_FROM_RE = re.compile(r"^\s*(?:от|с|после|>=?)\s*(\d{4})\s*(?:г\.?|года?)?\s*$|^\s*(\d{4})\s*\+\s*$", re.I)
_YEAR_TO_RE = re.compile(r"^\s*(?:до|по|<=?)\s*(\d{4})\s*(?:г\.?|года?)?\s*$", re.I)
_YEAR_ONE_RE = re.compile(r"^\s*(\d{4})\s*(?:г\.?|год)?\s*$", re.I)
_AMOUNT_RE = re.compile(r"^\s*(?:до\s*)?\$?\s*([\d\s.,]+?)\s*(к|k|тыс\.?|т)?\s*(?:км|km|\$|usd|долл\.?)?\s*$", re.I)


def _max_year() -> int:
    return datetime.now(timezone.utc).year + 1


def parse_years(text: str) -> dict | None:
    """Годы из текста: «2015-2022», «от 2018», «2018+», «до 2012», «2018».

    Возвращает поля черновика или None, если не разобрали / год вне границ.
    """
    year_from = year_to = None
    if match := _YEAR_RANGE_RE.match(text):
        year_from, year_to = sorted((int(match.group(1)), int(match.group(2))))
    elif match := _YEAR_FROM_RE.match(text):
        year_from = int(match.group(1) or match.group(2))
    elif match := _YEAR_TO_RE.match(text):
        year_to = int(match.group(1))
    elif match := _YEAR_ONE_RE.match(text):
        year_from = year_to = int(match.group(1))
    else:
        return None
    for year in (year_from, year_to):
        if year is not None and not MIN_YEAR <= year <= _max_year():
            return None
    return {"year_from": year_from, "year_to": year_to, "max_age_years": None}


def parse_amount(text: str, maximum: int) -> int | None:
    """Число из «150000», «150 000», «150к», «1.5к», «$15k», «до 15 000 км»; None — не разобрали.

    С «к» точка/запятая — только дробь с 1–2 цифрами («1.5к» = 1 500, «2,25к» = 2 250).
    Без «к» — только разделитель тысяч группами по три цифры («15.000» = 15 000,
    «150.000 км»). Остальное («1.5», «1.555к», «1..5к») — None: пусть человек
    перепишет, а не получит молча $15 или $1,5 млн."""
    match = _AMOUNT_RE.match(text or "")
    if match is None:
        return None
    raw = re.sub(r"\s", "", match.group(1))
    if match.group(2):
        frac = re.fullmatch(r"(\d+)(?:[.,](\d{1,2}))?", raw)
        if frac is None:
            return None
        value = int(frac.group(1)) * 1000 + int((frac.group(2) or "0").ljust(3, "0"))
    else:
        if not re.fullmatch(r"\d+|\d{1,3}(?:[.,]\d{3})+", raw):
            return None
        value = int(re.sub(r"[.,]", "", raw))
    return value if 0 < value <= maximum else None


_PRICE_RANGE_RE = re.compile(r"^\s*(?:от\s*)?(.+?)\s*(?:[-–—]|до)\s*(.+?)\s*$", re.I)
_PRICE_FROM_RE = re.compile(r"^\s*(?:от|с|>=?)\s*(.+?)\s*$|^\s*(.+?)\s*\+\s*$", re.I)


def parse_price_range(text: str) -> dict | None:
    """Цена из текста: «5000-15000», «5к-15к», «от 5000 до 15000», «от 3к», «5к+»,
    «до 15к», «15000» (= до, как было раньше). Границы в обратном порядке меняем
    местами. None — не разобрали или вне границ."""
    text = (text or "").strip()
    low = high = None
    if (match := _PRICE_RANGE_RE.match(text)) and not re.match(r"^\s*до\b", text, re.I):
        low = parse_amount(match.group(1), MAX_PRICE_USD)
        high = parse_amount(match.group(2), MAX_PRICE_USD)
        if low is None or high is None:
            return None
        low, high = sorted((low, high))
        if low == high:
            return None
    elif match := _PRICE_FROM_RE.match(text):
        low = parse_amount(match.group(1) or match.group(2), MAX_PRICE_USD)
        if low is None:
            return None
    else:
        high = parse_amount(text, MAX_PRICE_USD)
        if high is None:
            return None
    return {
        "price_min_usd": float(low) if low is not None else None,
        "price_max_usd": float(high) if high is not None else None,
    }


def _enable_market(draft: dict) -> None:
    if not draft.get("below_market_only") or not draft.get("below_market_percent"):
        draft.update(below_market_only=True, below_market_percent=MARKET_PERCENTS[0])


# --- поиск марки/модели текстом (задача 102 п.4) -------------------------------------

SEARCH_MIN_LENGTH = 2
SEARCH_SHOW = 6


def _norm(text: str) -> str:
    """«Land Cruiser», «land-cruiser», «LANDCRUISER» — одно и то же."""
    return re.sub(r"[^0-9a-zа-я]", "", (text or "").lower().replace("ё", "е"))


def search_catalog(text: str, brands=(), catalog=()) -> tuple[list, list]:
    """Марки и модели (`db.list_catalog_models`) под запрос: (марки, модели).

    Сначала точное совпадение имени (в том числе «марка модель»: «toyota camry»),
    иначе — по началу имени. Без транслита и сленга: «камри» не найдёт Camry
    (это поиск сайта, задача 22).
    """
    query = _norm(text)
    if len(query) < SEARCH_MIN_LENGTH:
        return [], []
    by_id = {b.id: b for b in brands}
    catalog = [m for m in catalog if m.brand_id in by_id]
    exact_brands = [b for b in brands if _norm(b.name) == query]
    exact_models = [m for m in catalog if _norm(m.name) == query]
    # «toyota camry»: марка в начале, остаток — модель этой марки.
    for brand in brands:
        head = _norm(brand.name)
        if query.startswith(head) and len(query) > len(head):
            rest = query[len(head):]
            exact_models += [m for m in catalog if m.brand_id == brand.id and _norm(m.name) == rest]
    if exact_brands or exact_models:
        return exact_brands, exact_models
    return (
        [b for b in brands if _norm(b.name).startswith(query)],
        [m for m in catalog if _norm(m.name).startswith(query)],
    )


def apply_search(draft: dict, text: str, brands=(), catalog=()) -> tuple[dict, str]:
    """Текст на шагах 1–2: найти марку или модель и добавить в выбор.

    Ровно одно совпадение — добавляем (модель — вместе с её маркой и открываем
    её модели); несколько — подсказка «уточните»; ничего — «не нашёл».
    Возвращает (черновик, сообщение для панели; «✅ …» — успех).
    """
    found_brands, found_models = search_catalog(text, brands, catalog)
    names = {b.id: b.name for b in brands}
    total = len(found_brands) + len(found_models)
    if total == 0:
        return draft, f"Не нашёл «{text.strip()[:40]}» среди марок и моделей бота."
    if total > 1:
        options = [b.name for b in found_brands] + [f"{names[m.brand_id]} {m.name}" for m in found_models]
        more = f" и ещё {total - SEARCH_SHOW}" if total > SEARCH_SHOW else ""
        return draft, f"Нашёл несколько: {', '.join(options[:SEARCH_SHOW])}{more}. Напишите точнее."
    draft = dict(draft)
    chosen = set(_draft_brands(draft))
    if found_brands:
        brand = found_brands[0]
        if brand.id in chosen:
            return draft, f"✅ {brand.name} уже выбрана."
        if len(chosen) + 1 > MAX_FILTER_BRANDS:
            return draft, f"В одном фильтре - до {MAX_FILTER_BRANDS} марок."
        draft = _set_brands(draft, *_ordered(chosen | {brand.id}, names))
        return mark_done(draft, STEP_BRAND), f"✅ Добавил марку {brand.name}."
    model = found_models[0]
    label = f"{names[model.brand_id]} {model.name}"
    picked = _draft_models(draft)
    if any(m == model.id for _, m, _ in picked):
        return draft, f"✅ {label} уже выбрана."
    if model.brand_id not in chosen and len(chosen) + 1 > MAX_FILTER_BRANDS:
        return draft, f"В одном фильтре - до {MAX_FILTER_BRANDS} марок."
    if len(picked) + 1 > MAX_FILTER_MODELS:
        return draft, f"В одном фильтре - до {MAX_FILTER_MODELS} моделей."
    if model.brand_id not in chosen:
        draft = _set_brands(draft, *_ordered(chosen | {model.brand_id}, names))
    picked = _draft_models(draft) + [[model.brand_id, model.id, model.name]]
    draft["models"] = sorted(picked, key=lambda item: (item[0], item[2].lower()))
    draft["model_brand"] = model.brand_id
    return mark_done(draft, STEP_BRAND, STEP_MODEL), f"✅ Добавил {label}."


def apply_text(draft: dict, step: int, text: str, *, brands=(), catalog=()) -> tuple[dict, str | None]:
    """Ручной ввод для шага. Возвращает (черновик, ошибка для показа или None).

    На шагах марки и модели — поиск (`apply_search`): сообщение есть всегда,
    шаг не меняется (можно искать дальше).
    """
    if step in (STEP_BRAND, STEP_MODEL):
        return apply_search(draft, text, brands, catalog)
    draft = dict(draft)
    if step == STEP_YEARS:
        years = parse_years(text)
        if years is None:
            return draft, f"Не понял годы. Пример: 2015-2022, от 2018, до 2012 (с {MIN_YEAR} по {_max_year()})."
        draft.update(years)
        return mark_done(draft, step), None
    if step == STEP_MILEAGE:
        value = parse_amount(text, MAX_MILEAGE_KM)
        if value is None:
            return draft, "Не понял пробег. Пример: 150000 или 150к."
        draft["mileage_max_km"] = value
        return mark_done(draft, step), None
    if step == STEP_PRICE:
        prices = parse_price_range(text)
        if prices is None:
            return draft, "Не понял цену. Пример: 5000-15000, от 3к, до 15к."
        draft.update(prices)
        return mark_done(draft, step), None
    if step == STEP_MARKET:
        value = parse_amount(text, MAX_DEAL_USD)
        if value is None:
            return draft, "Не понял выгоду. Пример: 700 или 1к - в долларах."
        _enable_market(draft)
        draft["below_market_min_usd"] = value
        return mark_done(draft, step), None
    return draft, "На этом шаге выберите вариант кнопкой."
