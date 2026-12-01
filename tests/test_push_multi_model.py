"""Несколько моделей в фильтре пушей (задача 102 п.2 и п.4, 01.12.2026).

Главное — старые фильтры (одна марка + одна модель, цена «до» без «от») матчат
ровно как раньше: пуши текущих подписчиков не меняются. Плюс хранение пар
«марка:модель», подпись, панель бота (несколько моделей, «модели ▸» у каждой
марки, поиск текстом).
"""

from __future__ import annotations

from decimal import Decimal
from itertools import product

import pytest

from app.bot import filter_panel as fp
from app.bot.db import BrandDTO, CatalogModelDTO, FilterDTO, FilterModelDTO, ModelDTO
from app.bot.matching import _match_signature, filter_matches, filter_priority, PRIORITY_SPECIFIC
from app.bot.messages import format_filter_line
from app.models import Listing, UserFilter
from app.services.filter_models import (
    MAX_FILTER_MODELS,
    filter_model_pairs,
    model_allows,
    model_fields,
    pack_model_pairs,
    unpack_model_pairs,
)
from app.services.regions import LOCAL

TOYOTA, LEXUS, KIA = 1, 3, 5
CAMRY, COROLLA, RAV4, RX, NX, K5 = 10, 11, 12, 30, 31, 50
BRAND_OF = {CAMRY: TOYOTA, COROLLA: TOYOTA, RAV4: TOYOTA, RX: LEXUS, NX: LEXUS, K5: KIA}


def _car(model: int | None, *, brand: int | None = None, price: int | None = 9_000, year: int = 2018) -> Listing:
    return Listing(
        brand_id=brand if brand is not None else BRAND_OF.get(model),
        car_model_id=model,
        year=year,
        mileage_km=100_000,
        current_price_usd=Decimal(price) if price is not None else None,
        city="Бишкек",
    )


# --- старые фильтры не меняются ---------------------------------------------------------


def _old_filter_matches(listing: Listing, f: UserFilter) -> bool:
    """Прежняя проверка марки/модели/цены (до задачи 102) — эталон для сравнения."""
    if f.brand_id is not None and listing.brand_id != f.brand_id:
        return False
    if f.car_model_id is not None and listing.car_model_id != f.car_model_id:
        return False
    if f.price_max_usd is not None and (listing.current_price_usd is None or listing.current_price_usd > f.price_max_usd):
        return False
    return True


LEGACY_FILTERS = [
    UserFilter(brand_id=TOYOTA, car_model_id=CAMRY),
    UserFilter(brand_id=TOYOTA, car_model_id=CAMRY, price_max_usd=Decimal(15_000)),
    UserFilter(brand_id=TOYOTA, car_model_id=None, price_max_usd=Decimal(10_000)),
    UserFilter(brand_id=LEXUS, car_model_id=RX, price_max_usd=Decimal(8_000)),
    UserFilter(brand_id=None, car_model_id=None, price_max_usd=Decimal(9_000)),
    # Очень старая строка: модель без марки — сравнение только по модели, как было.
    UserFilter(brand_id=None, car_model_id=CAMRY),
]
CARS = [
    _car(model, price=price)
    for model, price in product([CAMRY, COROLLA, RAV4, RX, NX, K5], [5_000, 9_000, 15_000, 20_000])
] + [_car(None, brand=TOYOTA), _car(CAMRY, price=None), _car(None, brand=None)]


@pytest.mark.parametrize("user_filter", LEGACY_FILTERS)
def test_legacy_single_model_and_price_to_match_exactly_as_before(user_filter: UserFilter) -> None:
    for car in CARS:
        assert filter_matches(car, user_filter) == _old_filter_matches(car, user_filter), (
            car.car_model_id, car.current_price_usd
        )


def test_legacy_row_reads_as_list_of_one() -> None:
    legacy = UserFilter(brand_id=TOYOTA, car_model_id=CAMRY)
    assert filter_model_pairs(legacy) == ((TOYOTA, CAMRY),)
    # Сохранение того же выбора новым кодом даёт ту же строку — не дубль-«новый вид».
    assert model_fields([TOYOTA], [(TOYOTA, CAMRY)]) == {"car_model_id": CAMRY, "car_model_ids": None}


def test_legacy_signature_and_priority_unchanged() -> None:
    legacy = UserFilter(brand_id=TOYOTA, car_model_id=CAMRY)
    assert _match_signature(legacy)[-1] is None  # car_model_ids — пусто
    assert filter_priority(legacy) == PRIORITY_SPECIFIC
    assert filter_priority(UserFilter(brand_ids="1,3", car_model_ids="1:10")) == PRIORITY_SPECIFIC


def test_legacy_label_unchanged() -> None:
    common = dict(year_from=None, year_to=None, mileage_max_km=None, price_max_usd=15000.0, below_market_only=False)
    old = format_filter_line(brand_name="Toyota", model_name="Camry", **common)
    new = format_filter_line(brand_name="Toyota", model_name="Camry", models_by_brand=[("Toyota", ["Camry"])], **common)
    assert old == new == "Toyota Camry · до $15 000"


# --- хранение пар -------------------------------------------------------------------------


def test_pack_unpack_pairs() -> None:
    assert pack_model_pairs([(3, 30), (1, 11), (1, 10), (1, 10)]) == "1:10,1:11,3:30"
    assert unpack_model_pairs("1:10,1:11,3:30") == ((1, 10), (1, 11), (3, 30))
    assert unpack_model_pairs("x, 1:2 ,3") == ((1, 2),)
    assert pack_model_pairs([]) is None and unpack_model_pairs(None) == ()


def test_model_fields_shapes() -> None:
    assert model_fields([TOYOTA], []) == {"car_model_id": None, "car_model_ids": None}
    assert model_fields([TOYOTA], [(TOYOTA, CAMRY), (TOYOTA, COROLLA)]) == {
        "car_model_id": None, "car_model_ids": "1:10,1:11"
    }
    # Модель при нескольких марках — только в новом поле (старый код понял бы её как «только Camry»).
    assert model_fields([TOYOTA, LEXUS], [(TOYOTA, CAMRY)]) == {"car_model_id": None, "car_model_ids": "1:10"}
    # Модели снятой марки отбрасываются.
    assert model_fields([LEXUS], [(TOYOTA, CAMRY)]) == {"car_model_id": None, "car_model_ids": None}


# --- совпадение по набору -------------------------------------------------------------------


def test_models_are_bound_to_their_brand() -> None:
    """Toyota Camry / Corolla + Lexus любой."""
    f = UserFilter(brand_ids="1,3", car_model_ids="1:10,1:11")
    assert filter_matches(_car(CAMRY), f) and filter_matches(_car(COROLLA), f)
    assert not filter_matches(_car(RAV4), f)
    assert not filter_matches(_car(None, brand=TOYOTA), f)  # модель неизвестна — не доказано
    assert filter_matches(_car(RX), f) and filter_matches(_car(NX), f)
    assert not filter_matches(_car(K5), f)  # марки нет в фильтре


def test_models_in_both_brands_and_price_range() -> None:
    f = UserFilter(brand_ids="1,3", car_model_ids="1:10,3:30", price_min_usd=Decimal(6_000), price_max_usd=Decimal(16_000))
    assert filter_matches(_car(CAMRY, price=9_000), f) and filter_matches(_car(RX, price=15_000), f)
    assert not filter_matches(_car(NX, price=9_000), f) and not filter_matches(_car(COROLLA, price=9_000), f)
    assert not filter_matches(_car(CAMRY, price=5_000), f) and not filter_matches(_car(RX, price=20_000), f)


def test_single_brand_many_models() -> None:
    f = UserFilter(brand_id=TOYOTA, car_model_ids="1:10,1:12")
    assert [model_allows(f, _car(m)) for m in (CAMRY, COROLLA, RAV4)] == [True, False, True]
    assert filter_matches(_car(RAV4), f) and not filter_matches(_car(RX), f)


# --- подпись ---------------------------------------------------------------------------------


def test_label_groups_models_by_brand() -> None:
    common = dict(brand_name=None, model_name=None, year_from=None, year_to=None, mileage_max_km=None,
                  price_max_usd=None, below_market_only=False)
    line = format_filter_line(
        brand_names=["Lexus", "Toyota"], models_by_brand=[("Lexus", []), ("Toyota", ["Camry", "Corolla"])], **common
    )
    assert line == "Lexus, Toyota Camry / Corolla"
    many = format_filter_line(models_by_brand=[("Toyota", ["A", "B", "C", "D", "E"])], **common)
    assert many == "Toyota A / B / C +2"


def test_dto_groups_models_in_brand_order() -> None:
    item = FilterDTO(
        id=1, brand_name=None, model_name=None, year_from=None, year_to=None, mileage_max_km=None,
        price_max_usd=None, below_market_only=False, below_market_percent=None, skip_foreign=False, region=None,
        brand_ids=(LEXUS, TOYOTA), brand_names=("Lexus", "Toyota"),
        models=(FilterModelDTO(TOYOTA, CAMRY, "Camry", "Toyota"), FilterModelDTO(TOYOTA, COROLLA, "Corolla", "Toyota")),
    )
    assert item.models_by_brand() == [("Lexus", []), ("Toyota", ["Camry", "Corolla"])]


# --- панель бота --------------------------------------------------------------------------------

BRANDS = [BrandDTO(TOYOTA, "Toyota"), BrandDTO(LEXUS, "Lexus"), BrandDTO(KIA, "Kia")]
TOYOTA_MODELS = [ModelDTO(CAMRY, "Camry"), ModelDTO(COROLLA, "Corolla"), ModelDTO(RAV4, "RAV4")]
LEXUS_MODELS = [ModelDTO(RX, "RX"), ModelDTO(NX, "NX")]
CATALOG = [CatalogModelDTO(BRAND_OF[m.id], m.id, m.name) for m in TOYOTA_MODELS + LEXUS_MODELS] + [
    CatalogModelDTO(KIA, K5, "K5"),
    CatalogModelDTO(TOYOTA, 13, "Land Cruiser"),
    CatalogModelDTO(TOYOTA, 14, "Land Cruiser Prado"),
]


def _texts(markup) -> list[str]:
    return [b.text for row in markup.inline_keyboard for b in row]


def _callbacks(markup) -> list[str]:
    return [b.callback_data for row in markup.inline_keyboard for b in row]


def _two_brands() -> dict:
    draft = fp.new_draft()
    for brand in (TOYOTA, LEXUS):
        draft, _ = fp.apply_choice(draft, "brand", str(brand), BRANDS)
    return draft


def test_single_brand_models_are_toggles() -> None:
    draft, _ = fp.apply_choice(fp.new_draft(), "brand", str(TOYOTA), BRANDS)
    draft, advance = fp.apply_choice(draft, "model", str(CAMRY), BRANDS, TOYOTA_MODELS)
    assert not advance
    draft, _ = fp.apply_choice(draft, "model", str(RAV4), BRANDS, TOYOTA_MODELS)
    assert fp.filter_fields(draft)["car_model_ids"] == "1:10,1:12"
    texts = _texts(fp.render_keyboard(draft, fp.STEP_MODEL, models=TOYOTA_MODELS))
    assert "✅ Camry" in texts and "✅ RAV4" in texts and "Corolla" in texts and "Готово (2) →" in texts
    assert fp.step_value(draft, fp.STEP_MODEL) == "Camry / RAV4"
    # Повторное нажатие снимает; «Готово» — дальше.
    draft, _ = fp.apply_choice(draft, "model", str(RAV4), BRANDS, TOYOTA_MODELS)
    assert fp.filter_fields(draft)["car_model_id"] == CAMRY  # одна модель — прежний вид
    _, advance = fp.apply_choice(draft, "mdone", "", BRANDS)
    assert advance
    # «Любая модель» — сброс и дальше.
    cleared, advance = fp.apply_choice(draft, "model", "0", BRANDS)
    assert advance and cleared["models"] == []
    # Модель не из списка открытой марки — отказ.
    assert fp.apply_choice(draft, "model", str(RX), BRANDS, TOYOTA_MODELS)[0] is draft


def test_several_brands_each_has_models_button() -> None:
    draft = _two_brands()
    brand_step = fp.render_keyboard(draft, fp.STEP_BRAND, brands=BRANDS)
    assert "Lexus: все модели ▸" in _texts(brand_step) and "Toyota: все модели ▸" in _texts(brand_step)
    model_step = fp.render_keyboard(draft, fp.STEP_MODEL)
    assert "Lexus: все модели ▸" in _texts(model_step) and "Готово →" in _texts(model_step)
    assert "нажмите «модели ▸» у марки" in fp.render_text(draft, fp.STEP_MODEL)

    draft, advance = fp.apply_choice(draft, "mbrand", str(TOYOTA), BRANDS)
    assert not advance and fp.current_model_brand(draft) == TOYOTA
    draft, _ = fp.apply_choice(draft, "model", str(CAMRY), BRANDS, TOYOTA_MODELS)
    draft, _ = fp.apply_choice(draft, "model", str(COROLLA), BRANDS, TOYOTA_MODELS)
    toyota_view = _texts(fp.render_keyboard(draft, fp.STEP_MODEL, models=TOYOTA_MODELS))
    assert "🔓 Любая модель Toyota" in toyota_view and "◀ К маркам" in toyota_view
    # «Готово» в моделях одной марки — назад к списку марок, не дальше.
    draft, advance = fp.apply_choice(draft, "mdone", "", BRANDS)
    assert not advance and fp.current_model_brand(draft) is None
    assert "Toyota: Camry / Corolla ▸" in _texts(fp.render_keyboard(draft, fp.STEP_MODEL))
    _, advance = fp.apply_choice(draft, "mdone", "", BRANDS)
    assert advance

    fields = fp.filter_fields(draft)
    assert fields["brand_ids"] == "1,3" and fields["car_model_ids"] == "1:10,1:11" and fields["car_model_id"] is None
    assert "Lexus, Toyota Camry / Corolla" in fp.summary(draft)
    # «Любая модель Lexus» у марки без моделей — ничего не меняет, назад к маркам.
    draft, _ = fp.apply_choice(draft, "mbrand", str(LEXUS), BRANDS)
    draft, _ = fp.apply_choice(draft, "model", "0", BRANDS)
    assert fp.current_model_brand(draft) is None and len(draft["models"]) == 2
    # Чужая марка в «модели ▸» — отказ.
    assert fp.apply_choice(draft, "mbrand", str(KIA), BRANDS)[0] is draft


def test_model_limit() -> None:
    models = [ModelDTO(100 + i, f"M{i:02d}") for i in range(MAX_FILTER_MODELS + 1)]
    draft, _ = fp.apply_choice(fp.new_draft(), "brand", str(TOYOTA), BRANDS)
    for model in models[:MAX_FILTER_MODELS]:
        draft, _ = fp.apply_choice(draft, "model", str(model.id), BRANDS, models)
    assert len(draft["models"]) == MAX_FILTER_MODELS
    assert fp.model_limit_reached(draft, "model", str(models[-1].id))
    assert not fp.model_limit_reached(draft, "model", str(models[0].id))  # снять можно
    assert fp.apply_choice(draft, "model", str(models[-1].id), BRANDS, models)[0] is draft


def test_saved_multi_model_filter_round_trip() -> None:
    item = FilterDTO(
        id=7, brand_name=None, model_name=None, year_from=None, year_to=None, mileage_max_km=None,
        price_max_usd=15000.0, below_market_only=False, below_market_percent=None, skip_foreign=False, region=LOCAL,
        brand_ids=(LEXUS, TOYOTA), brand_names=("Lexus", "Toyota"), car_model_ids="1:10,3:30",
        models=(FilterModelDTO(LEXUS, RX, "RX", "Lexus"), FilterModelDTO(TOYOTA, CAMRY, "Camry", "Toyota")),
    )
    fields = fp.filter_fields(fp.draft_from_filter(item))
    assert fields["car_model_ids"] == "1:10,3:30" and fields["car_model_id"] is None


def test_legacy_dto_without_models_list_keeps_its_model() -> None:
    item = FilterDTO(
        id=8, brand_name="Toyota", model_name="Camry", year_from=None, year_to=None, mileage_max_km=None,
        price_max_usd=None, below_market_only=False, below_market_percent=None, skip_foreign=False, region=LOCAL,
        brand_id=TOYOTA, car_model_id=CAMRY,
    )
    fields = fp.filter_fields(fp.draft_from_filter(item))
    assert (fields["brand_id"], fields["car_model_id"], fields["car_model_ids"]) == (TOYOTA, CAMRY, None)


@pytest.mark.parametrize(
    ("text", "notice", "brands", "pairs"),
    [
        ("camry", "✅ Добавил Toyota Camry.", [TOYOTA], [(TOYOTA, CAMRY)]),
        ("Toyota Camry", "✅ Добавил Toyota Camry.", [TOYOTA], [(TOYOTA, CAMRY)]),
        ("LEXUS", "✅ Добавил марку Lexus.", [LEXUS], []),
        ("rav", "✅ Добавил Toyota RAV4.", [TOYOTA], [(TOYOTA, RAV4)]),
        ("land cruiser", "✅ Добавил Toyota Land Cruiser.", [TOYOTA], [(TOYOTA, 13)]),  # точное — раньше «по началу»
    ],
)
def test_search_adds_brand_or_model(text, notice, brands, pairs) -> None:
    draft, message = fp.apply_text(fp.new_draft(), fp.STEP_BRAND, text, brands=BRANDS, catalog=CATALOG)
    assert message == notice
    assert fp.draft_brand_ids(draft) == brands
    assert [(b, m) for b, m, _ in draft["models"]] == pairs


def test_search_ambiguous_unknown_and_repeat() -> None:
    _, message = fp.apply_text(fp.new_draft(), fp.STEP_MODEL, "land", brands=BRANDS, catalog=CATALOG)
    assert message.startswith("Нашёл несколько: Toyota Land Cruiser, Toyota Land Cruiser Prado")
    _, message = fp.apply_text(fp.new_draft(), fp.STEP_MODEL, "запорожец", brands=BRANDS, catalog=CATALOG)
    assert message.startswith("Не нашёл")
    draft, _ = fp.apply_text(fp.new_draft(), fp.STEP_MODEL, "rx", brands=BRANDS, catalog=CATALOG)
    draft, message = fp.apply_text(draft, fp.STEP_MODEL, "camry", brands=BRANDS, catalog=CATALOG)
    assert fp.draft_brand_ids(draft) == [LEXUS, TOYOTA]  # марка добавилась сама, по имени
    assert fp.filter_fields(draft)["car_model_ids"] == "1:10,3:30"
    _, message = fp.apply_text(draft, fp.STEP_MODEL, "camry", brands=BRANDS, catalog=CATALOG)
    assert message == "✅ Toyota Camry уже выбрана."
    # Успех — не предупреждение.
    text = fp.render_text(draft, fp.STEP_MODEL, notice="✅ Добавил Toyota Camry.")
    assert "✅ Добавил Toyota Camry." in text and "⚠️ ✅" not in text


def test_panel_keyboard_fits_telegram_with_many_brands_and_models() -> None:
    brands = [BrandDTO(i, f"Brand{i:02d}") for i in range(1, 41)]
    draft = fp.new_draft()
    for brand in brands[: fp.MAX_FILTER_BRANDS]:
        draft, _ = fp.apply_choice(draft, "brand", str(brand.id), brands)
    markup = fp.render_keyboard(draft, fp.STEP_BRAND, brands=brands)
    assert len(_texts(markup)) <= 100
    assert all(len(cb.encode()) <= 64 for cb in _callbacks(markup))
