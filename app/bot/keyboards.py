from __future__ import annotations

from typing import Annotated, Any
from urllib.parse import quote

from aiogram.filters.callback_data import CallbackData
from pydantic import BeforeValidator
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
from aiogram.utils.keyboard import InlineKeyboardBuilder

from app.bot.db import FilterDTO
from app.services import public_ids
from app.services.filter_presets import BASE_PRESET_CODE, presets
from app.services.plans import PLANS

def lifetime_offer_kb() -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.button(text="♾ Забронировать место и оплатить", callback_data=LifetimeCB(action="buy"))
    return builder.as_markup()


def pay_kb(url: str, label: str) -> InlineKeyboardMarkup:
    """Одна кнопка-ссылка на страницу оплаты Finik (QR / банковское приложение)."""
    builder = InlineKeyboardBuilder()
    builder.button(text=label, url=url)
    return builder.as_markup()


class PlanCB(CallbackData, prefix="plan"):
    code: str  # код тарифа из services/plans.py


class LifetimeCB(CallbackData, prefix="lt"):
    """Пожизненный доступ «Основатель»: offer — условия, buy — резерв и ссылка."""

    action: str  # offer | buy


def plans_kb(lifetime_label: str | None = None) -> InlineKeyboardMarkup:
    """Меню тарифов: по кнопке на план, в порядке реестра (рекомендуемый первым).

    По одной кнопке в строку: в подписи и срок, и скорость, и цена — в два
    столбца это не читается на телефоне. `lifetime_label` — кнопка места
    «Основателя» первой строкой, пока идёт продажа.
    """
    builder = InlineKeyboardBuilder()
    if lifetime_label:
        builder.button(text=lifetime_label, callback_data=LifetimeCB(action="offer"))
    for plan in PLANS:
        builder.button(text=plan.button_label, callback_data=PlanCB(code=plan.code))
    builder.adjust(1)
    return builder.as_markup()


class PlayCB(CallbackData, prefix="play"):
    """«▶️ Включить» под ежедневным напоминанием о паузе (= /play)."""

    action: str  # "resume"


def play_kb() -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.button(text="▶️ Включить уведомления", callback_data=PlayCB(action="resume"))
    return builder.as_markup()


class SiteLoginCB(CallbackData, prefix="tgl"):
    """Вход на сайт кнопкой: выбор кода с экрана или «Не я» (services/site_tg_login.py)."""

    request_id: int
    choice: str  # двузначный код или "no"


def site_login_kb(request_id: int, options: list[str]) -> InlineKeyboardMarkup:
    """Три кода в ряд (один верный) и «Не я» отдельной строкой."""
    builder = InlineKeyboardBuilder()
    for code in options:
        builder.button(text=code, callback_data=SiteLoginCB(request_id=request_id, choice=code))
    builder.button(text="✖️ Это не я", callback_data=SiteLoginCB(request_id=request_id, choice="no"))
    builder.adjust(len(options), 1)
    return builder.as_markup()


class TrialCB(CallbackData, prefix="trial"):
    action: str  # "start"


def trial_kb(trial_days: int) -> InlineKeyboardMarkup:
    """Кнопка онбординга: триал И базовый фильтр одним нажатием.

    Раньше кнопка давала только триал, а фильтр человек должен был собрать сам
    в семь шагов — 23% взявших триал так и остались без фильтра, то есть без
    единого уведомления. Callback прежний (`trial:start`): старые кнопки в
    истории чатов тоже ставят фильтр.
    """
    builder = InlineKeyboardBuilder()
    builder.button(
        text=f"🎁 Включить {trial_days} дня и начать получать авто",
        callback_data=TrialCB(action="start"),
    )
    return builder.as_markup()


class PresetCB(CallbackData, prefix="preset"):
    code: str  # код пресета (services/filter_presets.py) или CUSTOM_PRESET


# Не пресет, а вход в пошаговый визард /add_filter.
CUSTOM_PRESET = "custom"


def presets_kb() -> InlineKeyboardMarkup:
    """Готовые фильтры (не больше четырёх) + «Свой» — визард."""
    builder = InlineKeyboardBuilder()
    for preset in presets():
        builder.button(text=preset.button, callback_data=PresetCB(code=preset.code))
    builder.button(text="⚙️ Свой фильтр (марка, год, цена…)", callback_data=PresetCB(code=CUSTOM_PRESET))
    builder.adjust(1)
    return builder.as_markup()


def base_filter_kb() -> InlineKeyboardMarkup:
    """Одна кнопка «поставить базовый фильтр» — для напоминаний и рассылок."""
    builder = InlineKeyboardBuilder()
    builder.button(
        text="✅ Поставить базовый фильтр", callback_data=PresetCB(code=BASE_PRESET_CODE)
    )
    return builder.as_markup()


class BestCB(CallbackData, prefix="best"):
    offset: int


def best_more_kb(offset: int) -> InlineKeyboardMarkup:
    """«Ещё 3» витрины: строка под ПОСЛЕДНЕЙ карточкой, а не отдельным сообщением —
    кнопка принимает ширину своего сообщения, а у короткой подводки она узкая."""
    builder = InlineKeyboardBuilder()
    builder.button(text="▶️ Показать ещё 3 лучших", callback_data=BestCB(offset=offset))
    return builder.as_markup()


def share_kb(link: str) -> InlineKeyboardMarkup:
    """Кнопка «поделиться» реферальной ссылкой через нативный диалог Telegram."""
    builder = InlineKeyboardBuilder()
    builder.button(
        text="📨 Отправить другу",
        url=f"https://t.me/share/url?url={quote(link, safe='')}",
    )
    return builder.as_markup()


# Кнопки прежнего пошагового визарда (до 01.11.2026). Клавиатур с ними бот
# больше не строит, но старые сообщения в чатах могут их прислать — классы
# нужны хендлеру устаревших кнопок (`wizard_stale_button`).
class BrandCB(CallbackData, prefix="brand"):
    brand_id: int


class ModelCB(CallbackData, prefix="model"):
    model_id: int  # 0 = любая модель


class SkipCB(CallbackData, prefix="skip"):
    step: str


class BoolCB(CallbackData, prefix="bool"):
    step: str
    value: bool


class FilterDeleteCB(CallbackData, prefix="fdel"):
    filter_id: int


class PercentCB(CallbackData, prefix="pct"):
    step: str
    value: int


class RegionCB(CallbackData, prefix="region"):
    code: str  # код региона из regions.REGION_CHOICES или ALL_CARS_CODE («Все авто»)


def _listing_from_button(value: object) -> int:
    """Объявление в кнопке → id. В кнопке — токен (`services/public_ids.py`): Telegram
    отдаёт `callback_data` от клиента, а модифицированный клиент может прислать любое
    значение — с числом так перебиралась бы база (фото и WhatsApp продавца через
    «📷 Все фото»). Подделанный токен → 0 («кнопка устарела»). Число — кнопки,
    отправленные до 03.12.2026: → −id, обработчик пустит его, только если бот
    присылал это объявление этому человеку (`handlers._button_listing`).

    Строка из 11 символов — сначала токен (он бывает и из одних цифр), и только если не
    токен — старое число. Цифры — только ASCII (`²`, `٣` → 0, а не падение)."""
    if isinstance(value, int):
        return value
    text = str(value)
    listing_id = public_ids.decode_token(text)
    if listing_id is not None:
        return listing_id
    number = public_ids.parse_number(text)
    return -number if number is not None else 0


ButtonListing = Annotated[int, BeforeValidator(_listing_from_button)]


class _ListingButton:
    """Примесь к CallbackData: `listing_id` уходит в Telegram токеном, а не числом."""

    def _encode_value(self, key: str, value: Any) -> str:
        if key == "listing_id" and isinstance(value, int) and value > 0:
            return public_ids.encode(value)
        return super()._encode_value(key, value)  # type: ignore[misc]


class BlockMenuCB(_ListingButton, CallbackData, prefix="blkm"):
    """Кнопка под карточкой: открыть меню «что именно не показывать»."""

    listing_id: ButtonListing


class BlockCB(_ListingButton, CallbackData, prefix="blk"):
    kind: str  # brand | model | city
    listing_id: ButtonListing


class BlockDeleteCB(CallbackData, prefix="blkd"):
    block_id: int


def block_menu_kb(listing_id: int) -> InlineKeyboardMarkup:
    """Одна кнопка под карточкой: не мешает читать объявление."""
    builder = InlineKeyboardBuilder()
    builder.button(
        text="🚫 Не показывать такие", callback_data=BlockMenuCB(listing_id=listing_id)
    )
    return builder.as_markup()


class HideCB(_ListingButton, CallbackData, prefix="hide"):
    """«🚫 Не то» под карточкой: одним тапом скрыть модель (нет модели — марку)."""

    listing_id: ButtonListing


class UnhideCB(_ListingButton, CallbackData, prefix="unhide"):
    """«↩️ Вернуть» после «Не то»: снять только что поставленный запрет."""

    block_id: int
    listing_id: ButtonListing


class DigestCB(CallbackData, prefix="dg"):
    """«📷 Показать с фото ▶️»: пачка (дайджест цикла) и с какой позиции."""

    batch: int  # sent_notifications.batch_id — unix-минуты цикла
    offset: int


def digest_kb(batch: int, offset: int, remaining: int | None = None) -> InlineKeyboardMarkup:
    """Одна кнопка дайджеста; `remaining` — сколько ещё не показано с фото.

    Живёт под последним сообщением дайджеста, после нажатия переезжает строкой
    под последнюю присланную карточку (`with_rows`), чтобы всегда быть внизу.
    """
    label = "📷 Показать с фото ▶️" if remaining is None else f"📷 Ещё с фото ▶️ (осталось {remaining})"
    builder = InlineKeyboardBuilder()
    builder.button(text=label, callback_data=DigestCB(batch=batch, offset=offset))
    return builder.as_markup()


def _row_has_prefix(row, prefixes: tuple[str, ...]) -> bool:
    return any(
        (button.callback_data or "").startswith(tuple(f"{prefix}:" for prefix in prefixes))
        for button in row
    )


def rows_with(markup: InlineKeyboardMarkup | None, *prefixes: str) -> list:
    """Строки клавиатуры с кнопками данного типа (префикс callback_data)."""
    return [
        row
        for row in (markup.inline_keyboard if markup is not None else ())
        if _row_has_prefix(row, prefixes)
    ]


def without_rows(markup: InlineKeyboardMarkup | None, *prefixes: str) -> InlineKeyboardMarkup | None:
    """Та же клавиатура без кнопок данного типа (None — если больше ничего нет)."""
    rows = [
        row
        for row in (markup.inline_keyboard if markup is not None else ())
        if not _row_has_prefix(row, prefixes)
    ]
    return InlineKeyboardMarkup(inline_keyboard=rows) if rows else None


def digest_rows(markup: InlineKeyboardMarkup | None) -> list:
    """Строки с кнопкой дайджеста — чтобы «Не то»/«Вернуть» их не потеряли."""
    return rows_with(markup, DigestCB.__prefix__)


def without_digest_rows(markup: InlineKeyboardMarkup | None) -> InlineKeyboardMarkup | None:
    return without_rows(markup, DigestCB.__prefix__)


def without_best_rows(markup: InlineKeyboardMarkup | None) -> InlineKeyboardMarkup | None:
    return without_rows(markup, BestCB.__prefix__)


def more_rows(markup: InlineKeyboardMarkup | None) -> list:
    """Строки «Показать ещё» любого вида (дайджест, витрина): «Не то» и «Вернуть»
    на карточке, под которой такая кнопка стоит, обязаны её сохранить."""
    return rows_with(markup, DigestCB.__prefix__, BestCB.__prefix__)


def with_rows(markup: InlineKeyboardMarkup | None, rows: list) -> InlineKeyboardMarkup | None:
    """Клавиатура с дописанными снизу строками."""
    combined = list(markup.inline_keyboard if markup is not None else ()) + list(rows)
    return InlineKeyboardMarkup(inline_keyboard=combined) if combined else None


class PhotosCB(_ListingButton, CallbackData, prefix="ph"):
    """«📷 Все фото» под карточкой (план 31.10.2026, п. 2.4)."""

    listing_id: ButtonListing


def card_kb(listing_id: int, url: str, *, photos: bool = False) -> InlineKeyboardMarkup:
    """Под карточкой: «Не то», «Все фото» (у карточек с фото) и ссылка.

    Двухшаговое меню «что именно не показывать» живёт в /blacklist: под
    карточкой нужен один тап, а не выбор из трёх.
    """
    first = [
        InlineKeyboardButton(text="🚫 Не то", callback_data=HideCB(listing_id=listing_id).pack()),
        InlineKeyboardButton(text="Открыть ↗", url=url),
    ]
    return _card_rows(first, listing_id, photos=photos)


def _card_rows(first: list, listing_id: int, *, photos: bool) -> InlineKeyboardMarkup:
    """Два этажа (решение владельца 01.11.2026): сверху две короткие кнопки,
    снизу на всю ширину «📷 Все фото» - действие внутри бота, после альбома сразу
    контакт продавца; широкая кнопка заметнее и удобнее для пальца."""
    rows = [first]
    if photos:
        rows.append(
            [InlineKeyboardButton(text="📷 Все фото", callback_data=PhotosCB(listing_id=listing_id).pack())]
        )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def has_photos_button(markup: InlineKeyboardMarkup | None) -> bool:
    return bool(rows_with(markup, PhotosCB.__prefix__))


def hidden_kb(
    label: str, block_id: int, listing_id: int, url: str | None, *, photos: bool = False
) -> InlineKeyboardMarkup:
    """Карточка после «Не то»: что скрыто и кнопка вернуть. Ссылка и «Все фото»
    остаются — на «Вернуть» card_kb их восстановит по этой клавиатуре."""
    first = [
        InlineKeyboardButton(
            text=f"↩️ Вернуть {label}",
            callback_data=UnhideCB(block_id=block_id, listing_id=listing_id).pack(),
        )
    ]
    if url:
        first.append(InlineKeyboardButton(text="Открыть ↗", url=url))
    return _card_rows(first, listing_id, photos=photos)


def markup_url(markup: InlineKeyboardMarkup | None) -> str | None:
    """Ссылка из URL-кнопки клавиатуры — чтобы перерисовать её без запроса к БД."""
    for row in (markup.inline_keyboard if markup is not None else ()):
        for button in row:
            if button.url:
                return button.url
    return None


def block_choice_kb(
    listing_id: int, *, brand_name: str | None, model_name: str | None, city: str | None
) -> InlineKeyboardMarkup:
    """Второй шаг: чем именно надоело — маркой, моделью или городом.

    Показываем только то, что у объявления заполнено: кнопка «Скрыть город»
    у объявления без города обманывала бы.
    """
    builder = InlineKeyboardBuilder()
    if model_name:
        builder.button(
            text=f"🚫 {model_name}", callback_data=BlockCB(kind="model", listing_id=listing_id)
        )
    if brand_name:
        builder.button(
            text=f"🚫 Вся марка {brand_name}",
            callback_data=BlockCB(kind="brand", listing_id=listing_id),
        )
    if city:
        builder.button(
            text=f"🚫 Город {city}", callback_data=BlockCB(kind="city", listing_id=listing_id)
        )
    builder.button(text="← Отмена", callback_data=BlockMenuCB(listing_id=0))
    builder.adjust(1)
    return builder.as_markup()


def blocks_kb(blocks: list) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    for item in blocks:
        builder.button(
            text=f"↩️ Вернуть: {item.label}", callback_data=BlockDeleteCB(block_id=item.id)
        )
    builder.adjust(1)
    return builder.as_markup()


class FilterEditCB(CallbackData, prefix="fedit"):
    filter_id: int


class FilterAddCB(CallbackData, prefix="fadd"):
    """«➕ Добавить фильтр» под списком — тот же экран, что /add_filter."""


def filters_kb(filters: list[FilterDTO]) -> InlineKeyboardMarkup:
    """«Мои фильтры»: на каждый фильтр — «✏️ Изменить N» и «🗑 Удалить N» в ряд,
    последней строкой — «➕ Добавить фильтр» (план 01.11.2026, п. Б)."""
    builder = InlineKeyboardBuilder()
    for index, item in enumerate(filters, start=1):
        builder.button(text=f"✏️ Изменить {index}", callback_data=FilterEditCB(filter_id=item.id))
        builder.button(text=f"🗑 Удалить {index}", callback_data=FilterDeleteCB(filter_id=item.id))
    builder.adjust(2)
    builder.row(InlineKeyboardButton(text="➕ Добавить фильтр", callback_data=FilterAddCB().pack()))
    return builder.as_markup()


def filter_pick_kb(filters: list[FilterDTO]) -> InlineKeyboardMarkup:
    """/edit_filter: какой фильтр открыть в панели."""
    builder = InlineKeyboardBuilder()
    for index, item in enumerate(filters, start=1):
        builder.button(text=f"✏️ Фильтр {index}", callback_data=FilterEditCB(filter_id=item.id))
    builder.adjust(3)
    return builder.as_markup()
