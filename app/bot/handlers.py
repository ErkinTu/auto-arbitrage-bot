"""Команды и FSM-визард настройки фильтров."""

from __future__ import annotations

import asyncio
import html
import logging
import time
from contextlib import suppress

from aiogram import F, Router
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, ChatJoinRequest, InputMediaPhoto, Message

from app.bot import db, photo_upload, photos, throttle
from app.services.site_tg_login import parse_nonce as parse_login_nonce
from app.bot.executors import run_click
from app.bot import filter_panel as fp
from app.bot import menu_screens as ms
from app.bot.keyboards import (
    SiteLoginCB,
    site_login_kb,
    FilterAddCB,
    FilterEditCB,
    filter_pick_kb,
    PhotosCB,
    PlayCB,
    BlockCB,
    BlockDeleteCB,
    BestCB,
    BlockMenuCB,
    BoolCB,
    BrandCB,
    DigestCB,
    FilterDeleteCB,
    HideCB,
    ModelCB,
    CUSTOM_PRESET,
    PercentCB,
    LifetimeCB,
    PlanCB,
    PresetCB,
    RegionCB,
    SkipCB,
    TrialCB,
    UnhideCB,
    best_more_kb,
    block_choice_kb,
    blocks_kb,
    card_kb,
    has_photos_button,
    digest_kb,
    hidden_kb,
    markup_url,
    more_rows,
    with_rows,
    without_best_rows,
    without_digest_rows,
    filters_kb,
    lifetime_offer_kb,
    pay_kb,
    plans_kb,
    presets_kb,
    share_kb,
    trial_kb,
)
from app.bot.messages import (
    lifetime_button_label,
    lifetime_confirm_text,
    lifetime_offer_text,
    lifetime_status_text,
    lifetime_unavailable_text,
    SITE_LOGIN_RESULT_TEXTS,
    site_login_prompt_text,
    filter_updated_text,
    photos_contact_text,
    whatsapp_greeting,
    photos_limit_text,
    pause_already_text,
    pause_on_text,
    play_already_text,
    play_on_text,
    BLOCK_LIST_EMPTY_TEXT,
    DIGEST_EMPTY_TEXT,
    DIGEST_EXPIRED_TEXT,
    DIGEST_GONE_TEXT,
    DEMO_UNAVAILABLE_TEXT,
    FILTERS_PRIORITY_NOTE,
    HELP_TEXT,
    PRESETS_PROMPT_TEXT,
    SHOWCASE_EMPTY_TEXT,
    SHOWCASE_INTRO_TEXT,
    START_SHOWCASE_INTRO_TEXT,
    START_TRIAL_PROMPT_TEXT,
    SUBSCRIPTION_MEMBER_TEXT,
    SUBSCRIPTION_REQUIRED_TEXT,
    SUBSCRIPTION_SOON_TEXT,
    SUBSCRIPTION_UNAVAILABLE_TEXT,
    admin_login_text,
    site_login_text,
    block_added_text,
    block_limit_text,
    blocks_text,
    duplicate_filter_text,
    filter_created_text,
    filters_limit_text,
    format_filter_line,
    invite_text,
    menu_access_line,
    menu_paused_text,
    onboarding_text,
    preview_intro_text,
    referral_bonus_text,
    plan_confirm_text,
    start_text,
    status_text,
    subscribe_error_text,
    subscribe_horizon_text,
    subscribe_menu_text,
    trial_already_used_text,
    trial_started_text,
)
from app.bot.matching import (
    PRIORITY_ALL_CARS,
    PRIORITY_BELOW_MARKET,
    PRIORITY_SPECIFIC,
)
from app.bot.menu import (
    LEGACY_MENU_HELP,
    LEGACY_MENU_SUBSCRIBE,
    MENU_ACCESS,
    MENU_ADD_FILTER,
    MENU_BEST,
    MENU_FILTERS,
    main_menu_kb,
)
from app.bot import notifier
from app.bot.notifier import send_notifications
from app.bot.showcase import mark_seen, seen_ids
from app.bot.states import FilterPanel
from app.core.config import get_settings
from app.services.phones import whatsapp_url
from app.services.blocklist import MAX_BLOCKS_PER_USER
from app.services.filter_brands import MAX_FILTER_BRANDS
from app.services.filter_models import MAX_FILTER_MODELS
from app.services.filter_presets import base_preset, find_preset
from app.services.finik import init_payment
from app.services.plans import find_plan

logger = logging.getLogger(__name__)

router = Router()

@router.message(CommandStart())
async def cmd_start(message: Message, command: CommandObject | None = None) -> None:
    """Онбординг: приветствие → как работает → витрина (3 карточки) → кнопка триала.

    Ветки: у кого доступ уже есть (член группы, подписчик, идущий триал) —
    обычное меню; кто триал ещё не брал — оффер с кнопкой; кто израсходовал —
    предложение оплаты. Deep-link `ref_<code>` разбирается здесь же.
    """
    settings = get_settings()
    info = await asyncio.to_thread(
        db.handle_start,
        message.from_user.id,
        username=message.from_user.username,
        first_name=message.from_user.first_name,
        deep_link_payload=command.args if command else None,
    )
    # Вход на сайт кнопкой «Войти через Telegram» (`login_<nonce>`): человек пришёл
    # подтвердить вход — только это, без онбординга и витрины.
    nonce = parse_login_nonce(command.args if command else None)
    if nonce is not None:
        await _site_login_prompt(message, nonce)
        return

    # Кнопка «Купить место» на сайте (`lifetime` или `lifetime_<метка страницы>`): сразу
    # экран места «Основатель», без онбординга. Метка уже записана в start_source.
    payload = (command.args or "") if command else ""
    if payload == LIFETIME_START or payload.startswith(f"{LIFETIME_START}_"):
        await message.answer(start_text(), reply_markup=main_menu_kb())
        await _send_lifetime_offer(message, message.from_user.id)
        return

    # Постоянное меню едет с первым же сообщением: reply-клавиатура держится в
    # чате, пока её не заменят, так что повторять её в каждом ответе незачем.
    # Витрина — всем и при каждом /start (решение владельца 22.10.2026): три
    # живые карточки объясняют бота лучше любого текста.
    if info.access_status == "member" or info.subscription_active or info.trial_active:
        await message.answer(start_text(), reply_markup=main_menu_kb())
        await _send_start_showcase(message)
        return

    if info.trial_used or not settings.trial_enabled:
        # Триал израсходован (или выключен) — витрина и сразу к оплате.
        payments_open = settings.subscription_allowed_for(message.from_user.id)
        await message.answer(start_text(), reply_markup=main_menu_kb())
        await _send_start_showcase(message)
        await message.answer(
            trial_already_used_text(payments_open)
            if info.trial_used
            else SUBSCRIPTION_REQUIRED_TEXT
        )
        return

    await message.answer(onboarding_text(settings.trial_days), reply_markup=main_menu_kb())
    shown = await _send_start_showcase(message)
    # Кнопка триала — отдельным сообщением после карточек: под каждой карточкой
    # свои кнопки («Не то», «Открыть»), а без витрины — под честным «примера нет».
    await message.answer(
        START_TRIAL_PROMPT_TEXT if shown else DEMO_UNAVAILABLE_TEXT,
        reply_markup=trial_kb(settings.trial_days),
    )


async def _site_login_prompt(message: Message, nonce: str) -> None:
    prompt = await asyncio.to_thread(db.claim_site_login, nonce, message.from_user.id)
    if isinstance(prompt, str):
        await message.answer(SITE_LOGIN_RESULT_TEXTS[prompt])
        return
    await message.answer(
        site_login_prompt_text(prompt.device, prompt.created_at, link=prompt.is_link, link_email=prompt.link_email),
        reply_markup=site_login_kb(prompt.request_id, prompt.options),
    )


@router.callback_query(SiteLoginCB.filter())
async def cb_site_login(callback: CallbackQuery, callback_data: SiteLoginCB) -> None:
    """Выбран код с экрана сайта или «Это не я». Кнопки после ответа убираем."""
    result = await asyncio.to_thread(
        db.answer_site_login, callback_data.request_id, callback.from_user.id, callback_data.choice
    )
    if result == "denied" and callback_data.choice != "no":
        text = "Код не совпал — отменено. Начните заново на сайте: «Войти через Telegram»."
    else:
        text = SITE_LOGIN_RESULT_TEXTS[result]
    await callback.answer()
    if callback.message is not None:
        try:
            await callback.message.edit_text(text)
        except TelegramBadRequest:
            await callback.message.answer(text)


async def _remember_shown(chat_id: int, notes: list) -> None:
    """Запомнить карточки витрины ДО отправки: кнопки под ними (`_button_listing`)
    работают только для показанного. Сбой учёта не мешает показать витрину —
    кнопки под ней тогда ответят «кнопка устарела»."""
    try:
        await asyncio.to_thread(db.mark_shown, chat_id, [note.listing_id for note in notes])
    except Exception:
        logger.exception("failed to remember shown listings for chat %s", chat_id)


async def _send_start_showcase(message: Message) -> bool:
    """Первая страница витрины (3 карточки) в /start; False — показать нечего.

    Не пишется в sent_notifications — как и /best: это не рассылка (показ — в
    bot_shown_listings, для кнопок карточек). Первое
    место витрины — бывший «демо-лот». Ошибка витрины /start не ломает.
    """
    settings = get_settings()
    # /start подряд (п. К7): витрина — не чаще раза в N минут на чат. Карточки
    # прошлого /start ещё в чате, поэтому «показано» (True), а не «примера нет».
    if _start_showcase_rate().wait(message.chat.id):
        return True
    try:
        page, _ = await asyncio.to_thread(db.get_showcase, message.chat.id, 0)
    except Exception:
        logger.exception("start showcase failed for chat %s", message.chat.id)
        return False
    if not page:
        return False
    await message.answer(START_SHOWCASE_INTRO_TEXT)
    await _remember_shown(message.chat.id, page)
    await send_notifications(
        message.bot,
        page,
        rich_cards=settings.bot_rich_cards_per_cycle,
        interactive=True,
    )
    mark_seen(message.chat.id, [note.listing_id for note in page])
    return True


@router.callback_query(TrialCB.filter(F.action == "start"))
async def cb_trial_start(callback: CallbackQuery) -> None:
    settings = get_settings()
    if not settings.trial_enabled:
        await callback.answer("Бесплатный период сейчас недоступен", show_alert=True)
        return

    try:
        result = await asyncio.to_thread(db.activate_trial, callback.from_user.id)
    except LookupError:
        await callback.answer("Не удалось активировать. Отправьте /start ещё раз", show_alert=True)
        return

    if not result.ok:
        await callback.answer()
        await callback.message.answer(
            trial_already_used_text(settings.subscription_allowed_for(callback.from_user.id))
        )
        return

    await callback.answer()
    # Кнопку убираем: повторные нажатия всё равно ничего не дадут (триал
    # одноразовый), но выглядели бы как поломка.
    with suppress(TelegramAPIError):
        await callback.message.edit_reply_markup(reply_markup=None)
    # Та же кнопка ставит базовый фильтр — без подтверждения (решение владельца
    # 21.10.2026): триал без фильтра — это три дня тишины, у 23% так и вышло.
    # Если свои фильтры уже есть, их не трогаем.
    base_filter = await asyncio.to_thread(db.ensure_base_filter, callback.from_user.id)
    await callback.message.answer(
        trial_started_text(
            result.expires_at,
            settings.trial_days,
            base_filter=base_preset().summary if base_filter else None,
        ),
        reply_markup=main_menu_kb(),
    )
    if base_filter is not None:
        await _send_filter_preview(callback.message, base_filter.id)

    if result.referrer_chat_id and result.referrer_bonus_days:
        await _notify_referral_bonus(
            callback.bot, result.referrer_chat_id, result.referrer_bonus_days
        )


async def _notify_referral_bonus(bot, chat_id: int, days: int) -> None:
    """Сообщает пригласившему о бонусе. Best-effort: он мог заблокировать бота."""
    with suppress(TelegramAPIError):
        await bot.send_message(chat_id, referral_bonus_text(days))


@router.message(Command("invite"))
async def cmd_invite(message: Message) -> None:
    settings = get_settings()
    if not settings.referral_enabled:
        await message.answer("Реферальная программа сейчас недоступна.")
        return
    if not settings.bot_username:
        # Без username бота deep-link не собрать — молча отдавать «ссылку» вида
        # t.me/None было бы хуже честного отказа.
        await message.answer("Реферальные ссылки временно недоступны.")
        return

    try:
        info = await asyncio.to_thread(db.get_invite_info, message.from_user.id)
    except LookupError:
        await message.answer("Отправьте /start, чтобы начать пользоваться ботом.")
        return

    link = f"https://t.me/{settings.bot_username.lstrip('@')}?start=ref_{info.invite_code}"
    await message.answer(
        invite_text(
            link=link,
            qualified=info.qualified,
            friends_to_next_bonus=info.friends_to_next_bonus,
            bonus_days=settings.referral_bonus_days,
            friends_per_bonus=settings.referral_friends_per_bonus,
            bonuses_granted=info.bonuses_granted,
            limit_reached=info.limit_reached,
        ),
        reply_markup=share_kb(link),
        disable_web_page_preview=True,
    )


@router.message(Command("help"))
@router.message(F.text == LEGACY_MENU_HELP)
async def cmd_help(message: Message) -> None:
    await message.answer(HELP_TEXT)


@router.message(Command("subscribe"))
@router.message(F.text == LEGACY_MENU_SUBSCRIBE)
async def cmd_subscribe(message: Message) -> None:
    info = await asyncio.to_thread(db.get_subscription_info, message.from_user.id)
    await _send_plans(message, info)


@router.message(F.text == MENU_ACCESS)
async def menu_access(message: Message) -> None:
    """«💎 Доступ»: сначала что есть сейчас (статус), сразу под ним — тарифы.

    Работает и без доступа (в `access.py` кнопка = входная команда subscribe):
    тому, у кого триал кончился, экран обязан вести к оплате, а не в тупик.
    """
    info = await asyncio.to_thread(db.get_subscription_info, message.from_user.id)
    if info is not None and info.access_status != "member":
        await message.answer(_status_text(info))
    await _send_plans(message, info)


async def _send_plans(message: Message, info, telegram_id: int | None = None) -> None:
    """`telegram_id` - когда `message` бота (кнопка меню), а не человека."""
    settings = get_settings()
    telegram_id = telegram_id if telegram_id is not None else message.from_user.id
    if info is not None and getattr(info, "lifetime_seat_no", None) is not None:
        # Основателю тарифы не нужны: доступ без срока (и горизонт до 2100 года
        # всё равно отбил бы покупку месяца).
        await message.answer(lifetime_status_text(getattr(info, "lifetime_seat_no", None)))
        return
    if info is not None and info.access_status == "member":
        # Участнику группы платить нечем и незачем — до вайтлиста оплаты не
        # доходим, иначе он получил бы «оплата скоро», хотя доступ у него есть.
        await message.answer(SUBSCRIPTION_MEMBER_TEXT)
        return

    if not settings.subscription_allowed_for(telegram_id):
        # Обкатка платежей на проде: контур включён и проверяется тестировщиком,
        # остальным честно говорим «скоро», а не «сломалось».
        await message.answer(
            SUBSCRIPTION_SOON_TEXT
            if settings.subscription_testing
            else SUBSCRIPTION_UNAVAILABLE_TEXT
        )
        return

    # Первый шаг — сетка тарифов: условия человек узнаёт ДО оплаты, а точные
    # даты — на экране подтверждения (второй шаг, cb_plan_selected).
    lifetime_label = None
    if settings.lifetime_sale_enabled:  # выключена — даже не считаем места
        sale = await asyncio.to_thread(db.lifetime_sale_snapshot)
        lifetime_label = lifetime_button_label(sale) if sale.is_open else None
    await message.answer(subscribe_menu_text(), reply_markup=plans_kb(lifetime_label))


# Deep-link покупки места с сайта: t.me/<бот>?start=lifetime_<метка>.
LIFETIME_START = "lifetime"


async def _send_lifetime_offer(message: Message, telegram_id: int) -> None:
    """Экран места «Основатель» (условия + кнопка брони) или честное «сейчас нельзя»."""
    settings = get_settings()
    info = await asyncio.to_thread(db.get_subscription_info, telegram_id)
    seat_no = getattr(info, "lifetime_seat_no", None)
    if seat_no is not None:
        await message.answer(lifetime_unavailable_text("already_has", seat_no=seat_no))
        return
    if not settings.subscription_allowed_for(telegram_id):
        await message.answer(SUBSCRIPTION_UNAVAILABLE_TEXT)
        return
    sale = await asyncio.to_thread(db.lifetime_sale_snapshot)
    if not sale.is_open:
        await message.answer(lifetime_unavailable_text(sale.status, sale))
        return
    await message.answer(lifetime_offer_text(sale), reply_markup=lifetime_offer_kb())


@router.callback_query(LifetimeCB.filter())
async def cb_lifetime(callback: CallbackQuery, callback_data: LifetimeCB) -> None:
    """Место «Основателя»: offer — условия без резерва, buy — резерв и ссылка Finik."""
    settings = get_settings()
    telegram_id = callback.from_user.id
    info = await asyncio.to_thread(db.get_subscription_info, telegram_id)
    if info is not None and getattr(info, "lifetime_seat_no", None) is not None:
        await callback.answer()
        await callback.message.answer(
            lifetime_unavailable_text("already_has", seat_no=getattr(info, "lifetime_seat_no", None))
        )
        return
    if not settings.subscription_allowed_for(telegram_id):
        await callback.answer()
        await callback.message.answer(SUBSCRIPTION_UNAVAILABLE_TEXT)
        return

    if callback_data.action == "offer":
        await callback.answer()
        await _send_lifetime_offer(callback.message, telegram_id)
        return

    with throttle.exclusive(("payment", telegram_id)) as ok:
        if not ok:
            await callback.answer(throttle.BUSY_TEXT)
            return
        await callback.answer()
        await _send_lifetime_payment_link(callback)


async def _send_lifetime_payment_link(callback: CallbackQuery) -> None:
    settings = get_settings()
    telegram_id = callback.from_user.id
    # Повторное нажатие в пределах резерва — та же ссылка: новый резерв погасил
    # бы прежний, и в Finik копились бы ссылки на одно и то же место.
    cached = _payment_links.get((telegram_id, LIFETIME_LINK_KEY))
    if cached is not None:
        created, draft, url = cached
        reuse_seconds = min(settings.bot_payment_reuse_minutes, settings.lifetime_reservation_minutes) * 60
        if time.monotonic() - created < reuse_seconds:
            await callback.message.answer(
                lifetime_confirm_text(draft, settings.lifetime_reservation_minutes),
                reply_markup=pay_kb(url, f"💳 Оплатить {int(draft.price_kgs)} сом"),
            )
            return
        _payment_links.pop((telegram_id, LIFETIME_LINK_KEY), None)

    try:
        draft = await asyncio.to_thread(db.create_lifetime_payment, telegram_id)
    except LookupError:
        await callback.message.answer(subscribe_error_text())
        return
    if not draft.ok:
        sale = await asyncio.to_thread(db.lifetime_sale_snapshot)
        await callback.message.answer(
            lifetime_unavailable_text(draft.reason, sale, seat_no=draft.seat_no)
        )
        return

    result = await asyncio.to_thread(
        init_payment,
        order_id=draft.order_id,
        amount=draft.price_kgs,
        description="Пожизненный доступ «Основатель»",
    )
    if not result.ok or not result.redirect_url:
        # Резерв истечёт сам через LIFETIME_RESERVATION_MINUTES.
        await callback.message.answer(subscribe_error_text())
        return
    _payment_links[(telegram_id, LIFETIME_LINK_KEY)] = (
        time.monotonic(),
        draft,
        result.redirect_url,
    )
    await callback.message.answer(
        lifetime_confirm_text(draft, settings.lifetime_reservation_minutes),
        reply_markup=pay_kb(result.redirect_url, f"💳 Оплатить {int(draft.price_kgs)} сом"),
    )


@router.chat_join_request()
async def on_lifetime_group_join(request: ChatJoinRequest) -> None:
    """Заявка в закрытую группу основателей: одобряем только владельцев места.

    Ссылка-приглашение с заявкой (а не «одна ссылка на человека»): утёкшая
    ссылка ничего не даёт — решает бот по `lifetime_seats`. Заявки в другие
    чаты (бот может быть админом и там) не трогаем.
    """
    settings = get_settings()
    group_id = settings.lifetime_group_chat_id.strip()
    if not group_id or str(request.chat.id) != group_id:
        return
    allowed = await asyncio.to_thread(db.lifetime_join_allowed, request.from_user.id)
    try:
        if allowed:
            await request.approve()
        else:
            await request.decline()
    except TelegramAPIError:
        logger.exception("lifetime group: join request of %s failed", request.from_user.id)


@router.callback_query(PlanCB.filter())
async def cb_plan_selected(callback: CallbackQuery, callback_data: PlanCB) -> None:
    """Второй шаг /subscribe: выбранный тариф → даты по расписанию → ссылка Finik."""
    settings = get_settings()
    plan = find_plan(callback_data.code)
    if plan is None:
        # Кнопка из истории чата после смены сетки: молча вести на оплату не того
        # тарифа нельзя, поэтому честный отказ и свежее меню.
        await callback.answer("Такого тарифа больше нет", show_alert=True)
        await callback.message.answer(subscribe_menu_text(), reply_markup=plans_kb())
        return
    if not settings.subscription_allowed_for(callback.from_user.id):
        await callback.answer()
        await callback.message.answer(
            SUBSCRIPTION_SOON_TEXT
            if settings.subscription_testing
            else SUBSCRIPTION_UNAVAILABLE_TEXT
        )
        return

    # Нажатия внахлёст (п. К8) — по одному: иначе оба не нашли бы готовую
    # ссылку и завели по платежу.
    with throttle.exclusive(("payment", callback.from_user.id)) as ok:
        if not ok:
            await callback.answer(throttle.BUSY_TEXT)
            return
        await callback.answer()
        await _send_payment_link(callback, plan)


# Ссылка оплаты на (человек, тариф): повторное нажатие того же тарифа отдаёт её,
# а не заводит новый pending + запрос в Finik (п. К8: мусор в `payments`,
# `payment_created` на каждое нажатие в воронке, нагрузка на чужой API).
# Память процесса: после рестарта — просто новый платёж, как раньше.
_payment_links: dict[tuple[int, str], tuple[float, object, str]] = {}
# Ключ ссылки места «Основателя» в том же кэше (код тарифа не совпадёт).
LIFETIME_LINK_KEY = "lifetime"


async def _reused_payment(telegram_id: int, plan_code: str):
    """(draft, ссылка) свежего неоплаченного платежа этого тарифа или None."""
    reuse_seconds = get_settings().bot_payment_reuse_minutes * 60
    cached = _payment_links.get((telegram_id, plan_code))
    if cached is None or reuse_seconds <= 0:
        return None
    created, draft, url = cached
    if time.monotonic() - created >= reuse_seconds:
        _payment_links.pop((telegram_id, plan_code), None)
        return None
    if not await asyncio.to_thread(db.payment_reusable, draft.order_id, draft):
        _payment_links.pop((telegram_id, plan_code), None)
        return None
    return draft, url


async def _send_payment_link(callback: CallbackQuery, plan) -> None:
    settings = get_settings()
    reused = await _reused_payment(callback.from_user.id, plan.code)
    if reused is not None:
        draft, url = reused
        await callback.message.answer(
            plan_confirm_text(plan, draft),
            reply_markup=pay_kb(url, f"💳 Оплатить {plan.price} сом"),
        )
        return
    try:
        draft = await asyncio.to_thread(
            db.create_pending_payment, callback.from_user.id, plan_code=plan.code
        )
    except LookupError:
        await callback.message.answer(subscribe_error_text())
        return

    if not draft.ok:
        # Отказ по горизонту: доступ уже оплачен слишком далеко вперёд. Говорим
        # это ДО платежа — «деньги взяли, дни не встали» повторять нельзя.
        await callback.message.answer(
            subscribe_horizon_text(draft.horizon_until, settings.subscription_max_horizon_days)
        )
        return

    result = await asyncio.to_thread(
        init_payment,
        order_id=draft.order_id,
        amount=plan.price_kgs,
        description=f"Доступ: {plan.title}",
    )
    if not result.ok or not result.redirect_url:
        await callback.message.answer(subscribe_error_text())
        return

    _payment_links[(callback.from_user.id, plan.code)] = (
        time.monotonic(),
        draft,
        result.redirect_url,
    )
    if len(_payment_links) > 1000:  # память процесса не растёт вечно
        horizon = time.monotonic() - settings.bot_payment_reuse_minutes * 60
        for key in [k for k, (at, _, _) in _payment_links.items() if at < horizon]:
            _payment_links.pop(key, None)
    await callback.message.answer(
        plan_confirm_text(plan, draft),
        reply_markup=pay_kb(result.redirect_url, f"💳 Оплатить {plan.price} сом"),
    )


@router.message(Command("status"))
async def cmd_status(message: Message) -> None:
    info = await asyncio.to_thread(db.get_subscription_info, message.from_user.id)
    if info is None:
        await message.answer("❌ Подписка неактивна. Оформить: /subscribe")
        return
    await message.answer(_status_text(info))


def _status_text(info) -> str:
    return status_text(
        access_status=info.access_status,
        expires_at=info.expires_at,
        active=info.active,
        trial_active=info.trial_active,
        trial_expires_at=info.trial_expires_at,
        schedule=info.schedule,
        tier=info.tier,
        paused_at=info.paused_at,
        lifetime_seat_no=getattr(info, "lifetime_seat_no", None),
    )


NOT_STARTED_TEXT = "Сначала отправьте /start."


@router.message(Command("pause"))
async def cmd_pause(message: Message) -> None:
    """Пауза пушей до /play (решение владельца 31.10.2026: без сроков)."""
    result = await asyncio.to_thread(db.set_paused, message.from_user.id, True)
    if result is None:
        await message.answer(NOT_STARTED_TEXT)
    elif result.changed:
        await message.answer(pause_on_text())
    else:
        await message.answer(pause_already_text(result.paused_at))


async def _resume(telegram_id: int) -> str:
    result = await asyncio.to_thread(db.set_paused, telegram_id, False)
    if result is None:
        return NOT_STARTED_TEXT
    return play_on_text() if result.changed else play_already_text()


@router.message(Command("play"))
async def cmd_play(message: Message) -> None:
    await message.answer(await _resume(message.from_user.id))


@router.callback_query(PlayCB.filter(F.action == "resume"))
async def cb_play(callback: CallbackQuery) -> None:
    """Кнопка под напоминанием о паузе. Кнопку снимаем: второе нажатие не нужно."""
    text = await _resume(callback.from_user.id)
    await callback.answer()
    if callback.message is not None:
        with suppress(TelegramAPIError):
            await callback.message.edit_reply_markup(reply_markup=None)
        await callback.message.answer(text)


@router.message(Command("cancel"))
async def cmd_cancel(message: Message, state: FSMContext) -> None:
    await state.clear()
    await message.answer("Действие отменено. /add_filter - начать заново.")


# --- /filters ---------------------------------------------------------------
# Зарегистрирован раньше шагов визарда, чтобы команда работала и внутри него.


def _filter_summary(item: db.FilterDTO) -> str:
    return format_filter_line(
        brand_name=item.brand_name,
        model_name=item.model_name,
        year_from=item.year_from,
        year_to=item.year_to,
        mileage_max_km=item.mileage_max_km,
        price_max_usd=item.price_max_usd,
        price_min_usd=item.price_min_usd,
        below_market_min_usd=item.below_market_min_usd,
        below_market_only=item.below_market_only,
        below_market_percent=item.below_market_percent,
        skip_foreign=item.skip_foreign,
        region=item.region,
        brand_group=item.brand_group,
        max_age_years=item.max_age_years,
        fuel_groups=item.fuel_groups,
        brand_names=item.brand_names,
        models_by_brand=item.models_by_brand(),
    )


def _filters_text(filters: list[db.FilterDTO], *, note: bool = False) -> str:
    limit = get_settings().bot_max_filters_per_user
    lines = [f"📋 Ваши фильтры ({len(filters)} из {limit}):\n"]
    for index, item in enumerate(filters, start=1):
        lines.append(f"{index}. {_filter_summary(item)}")
    if note:
        lines.append(f"\n{FILTERS_PRIORITY_NOTE}")
    return "\n".join(lines)


def _priority_level(item: db.FilterDTO) -> int:
    """Уровень фильтра — зеркало `matching.filter_priority`, но по DTO."""
    if item.below_market_only:
        return PRIORITY_BELOW_MARKET
    if item.brand_name is not None or item.model_name is not None or item.brand_group or item.brand_ids or item.models:
        return PRIORITY_SPECIFIC
    return PRIORITY_ALL_CARS


# Сноску про порядок показываем не чаще раза в сутки на чат: при каждом
# /filters она превращается в шум, который перестают читать. Память процесса,
# а не БД: после рестарта бота лишний раз показать подсказку не страшно.
PRIORITY_NOTE_INTERVAL_SECONDS = 24 * 3600
_priority_note_shown: dict[int, float] = {}


def _should_show_priority_note(chat_id: int, filters: list[db.FilterDTO]) -> bool:
    if len({_priority_level(item) for item in filters}) < 2:
        return False  # один уровень — порядок ничего не меняет
    now = time.monotonic()
    shown_at = _priority_note_shown.get(chat_id)
    if shown_at is not None and now - shown_at < PRIORITY_NOTE_INTERVAL_SECONDS:
        return False
    _priority_note_shown[chat_id] = now
    return True


@router.message(Command("filters"))
@router.message(F.text == MENU_FILTERS)
async def cmd_filters(message: Message) -> None:
    filters = await asyncio.to_thread(db.list_filters, message.from_user.id)
    if not filters:
        await message.answer(
            "У вас пока нет фильтров - поэтому я молчу.\n\n" + PRESETS_PROMPT_TEXT,
            reply_markup=presets_kb(),
        )
        return
    note = _should_show_priority_note(message.chat.id, filters)
    await message.answer(_filters_text(filters, note=note), reply_markup=filters_kb(filters))


@router.callback_query(FilterDeleteCB.filter())
async def delete_filter_cb(query: CallbackQuery, callback_data: FilterDeleteCB) -> None:
    deleted = await asyncio.to_thread(
        db.delete_filter, query.from_user.id, callback_data.filter_id
    )
    await query.answer("Фильтр удален" if deleted else "Фильтр уже удален")
    filters = await asyncio.to_thread(db.list_filters, query.from_user.id)
    if not filters:
        await query.message.edit_text(
            "Фильтров не осталось - без них я молчу.\n\n" + PRESETS_PROMPT_TEXT,
            reply_markup=presets_kb(),
        )
        return
    await query.message.edit_text(_filters_text(filters), reply_markup=filters_kb(filters))


# --- Чёрный список ----------------------------------------------------------
# Запрет глобальный: действует поверх всех фильтров пользователя (matching.py).


@router.message(Command("blacklist"))
async def cmd_blacklist(message: Message) -> None:
    blocks = await asyncio.to_thread(db.list_blocks, message.from_user.id)
    if not blocks:
        await message.answer(BLOCK_LIST_EMPTY_TEXT)
        return
    await message.answer(blocks_text(blocks), reply_markup=blocks_kb(blocks))


@router.callback_query(BlockDeleteCB.filter())
async def block_delete_cb(query: CallbackQuery, callback_data: BlockDeleteCB) -> None:
    deleted = await asyncio.to_thread(db.delete_block, query.from_user.id, callback_data.block_id)
    await query.answer("Вернул в выдачу" if deleted else "Уже удалено")
    blocks = await asyncio.to_thread(db.list_blocks, query.from_user.id)
    if not blocks:
        await query.message.edit_text(BLOCK_LIST_EMPTY_TEXT)
        return
    await query.message.edit_text(blocks_text(blocks), reply_markup=blocks_kb(blocks))


@router.callback_query(BlockMenuCB.filter())
async def block_menu_cb(query: CallbackQuery, callback_data: BlockMenuCB) -> None:
    """Разворачивает/сворачивает меню прямо под карточкой.

    listing_id=0 — «Отмена»: возвращаем исходную одну кнопку, но по ней уже не
    восстановить listing_id, поэтому просто убираем клавиатуру.
    """
    if callback_data.listing_id == 0:
        await query.answer()
        with suppress(TelegramAPIError):
            await query.message.edit_reply_markup(reply_markup=None)
        return
    listing_id = await _button_listing(query, callback_data.listing_id)
    if listing_id is None:
        return

    options = await asyncio.to_thread(db.block_options, listing_id)
    if options is None:
        await query.answer("Объявление больше недоступно", show_alert=True)
        return
    await query.answer()
    with suppress(TelegramAPIError):
        await query.message.edit_reply_markup(
            reply_markup=block_choice_kb(
                listing_id,
                brand_name=options.brand_name,
                model_name=options.model_name,
                city=options.city,
            )
        )


@router.callback_query(BlockCB.filter())
async def block_add_cb(query: CallbackQuery, callback_data: BlockCB) -> None:
    listing_id = await _button_listing(query, callback_data.listing_id)
    if listing_id is None:
        return
    try:
        result = await asyncio.to_thread(
            db.add_block_from_listing,
            query.from_user.id,
            listing_id,
            callback_data.kind,
        )
    except LookupError:
        await query.answer("Отправьте /start, чтобы начать пользоваться ботом", show_alert=True)
        return

    if result.limit_reached:
        await query.answer()
        await query.message.answer(block_limit_text(MAX_BLOCKS_PER_USER))
        return
    if result.unavailable:
        await query.answer("По этому объявлению так не получится", show_alert=True)
        return
    if result.already:
        await query.answer(f"Уже в чёрном списке: {result.label}")
    else:
        await query.answer(block_added_text(result.label), show_alert=True)
    # Меню сделало своё дело — убираем, чтобы карточка не мигала кнопками.
    with suppress(TelegramAPIError):
        await query.message.edit_reply_markup(reply_markup=None)


@router.callback_query(HideCB.filter())
async def hide_cb(query: CallbackQuery, callback_data: HideCB) -> None:
    """«🚫 Не то»: одним тапом скрыть модель и сразу дать «Вернуть».

    Клавиатуру карточки заменяем на «↩️ Вернуть …» + прежнюю ссылку: подпись
    к фото edit_text не меняется, а кнопки — одинаково и у фото, и у текста.
    """
    listing_id = await _button_listing(query, callback_data.listing_id)
    if listing_id is None:
        return
    if not await _card_tap_allowed(query, "hide", listing_id):
        return
    try:
        result = await asyncio.to_thread(
            db.hide_from_listing, query.from_user.id, listing_id
        )
    except LookupError:
        await query.answer("Отправьте /start, чтобы начать пользоваться ботом", show_alert=True)
        return

    if result.limit_reached:
        await query.answer()
        await query.message.answer(block_limit_text(MAX_BLOCKS_PER_USER))
        return
    if result.unavailable or result.block_id is None:
        await query.answer("По этому объявлению так не получится", show_alert=True)
        return
    await query.answer(f"Скрыто: {result.label}. Больше не покажу")
    # Кнопка дайджеста могла переехать под эту карточку — не теряем её.
    with suppress(TelegramAPIError):
        await query.message.edit_reply_markup(
            reply_markup=with_rows(
                hidden_kb(
                    result.label,
                    result.block_id,
                    listing_id,
                    markup_url(query.message.reply_markup),
                    photos=has_photos_button(query.message.reply_markup),
                ),
                more_rows(query.message.reply_markup),
            )
        )


BUTTON_STALE_TEXT = "Кнопка устарела — откройте карточку из свежего сообщения."


async def _button_listing(query: CallbackQuery, raw: int) -> int | None:
    """id объявления из кнопки карточки (`keyboards.ButtonListing`): токен → id, число из
    кнопок до 03.12 приходит как −id. И то и другое — только если бот показывал это
    объявление этому человеку (рассылка, превью фильтра, витрина — `db.was_sent_to`):
    `callback_data` присылает клиент, и чужой токен (скопированный со страницы сайта)
    иначе открывал бы фото и WhatsApp продавца. Иначе → None и «кнопка устарела»."""
    listing_id = abs(raw)
    if listing_id and await asyncio.to_thread(db.was_sent_to, query.from_user.id, listing_id):
        return listing_id
    with suppress(TelegramAPIError):
        await query.answer(BUTTON_STALE_TEXT, show_alert=True)
    return None


async def _card_tap_allowed(query: CallbackQuery, action: str, listing_id: int) -> bool:
    """«Не то» ↔ «Вернуть» (п. К6): одна и та же кнопка карточки — не чаще раза
    в HIDE_DEBOUNCE_SECONDS. Ключ — с действием: «Не то» и сразу «Вернуть»
    (передумал) — законно; частое переключение по кругу держит общий
    ограничитель. Лишнее нажатие — молчаливый ответ (без «часиков»)."""
    if _hide_taps.wait((query.from_user.id, action, listing_id)):
        with suppress(TelegramAPIError):
            await query.answer()
        return False
    return True


@router.callback_query(UnhideCB.filter())
async def unhide_cb(query: CallbackQuery, callback_data: UnhideCB) -> None:
    """«↩️ Вернуть»: снять запрет и вернуть карточке кнопки «Не то»/«Открыть»."""
    listing_id = await _button_listing(query, callback_data.listing_id)
    if listing_id is None:
        return
    if not await _card_tap_allowed(query, "unhide", listing_id):
        return
    deleted = await asyncio.to_thread(db.delete_block, query.from_user.id, callback_data.block_id)
    await query.answer("Вернул в выдачу" if deleted else "Уже возвращено")
    url = markup_url(query.message.reply_markup)
    had_photos = has_photos_button(query.message.reply_markup)
    with suppress(TelegramAPIError):
        await query.message.edit_reply_markup(
            reply_markup=with_rows(
                card_kb(listing_id, url, photos=had_photos)
                if url
                else None,
                more_rows(query.message.reply_markup),
            )
        )


PHOTOS_GONE_TEXT = "Объявление снято - фото больше недоступны."
PHOTOS_MISSING_TEXT = "Других фото у меня нет - все фото на сайте объявления."
PHOTOS_FAILED_TEXT = "Не удалось загрузить фото с сайта - откройте объявление."
PHOTOS_CONTACT_BUTTON = "💬 Связаться на сайте ↗"  # если номера нет
PHOTOS_WHATSAPP_BUTTON = "💬 Написать в WhatsApp ↗"
PHOTOS_SHOWN_TEXT = "Фото этой машины уже выше ⬆️"


@router.callback_query(PhotosCB.filter())
async def photos_cb(query: CallbackQuery, callback_data: PhotosCB) -> None:
    """«📷 Все фото»: альбом(ы) ответом на карточку.

    Галерея — из базы; нет — один запрос к источнику (и запись в базу, второе
    нажатие бесплатное). Снятое альбома не получает: по флагу `is_active` —
    сразу, а давно не виденное (`BOT_PHOTOS_RECHECK_HOURS`) сначала проверяем
    на источнике — фото на CDN переживают объявление. Двойной тап гасит дебаунс.
    """
    listing_id = await _button_listing(query, callback_data.listing_id)
    if listing_id is None:
        return
    user_id = query.from_user.id
    if not photos.debounce(user_id, listing_id):
        await query.answer("Уже отправляю")
        return
    if photos.recently_shown(user_id, listing_id):
        # Альбом этого объявления уже в чате (п. К2): второй раз те же 10 фото
        # не шлём — это 10 сообщений в общем лимите Telegram.
        await query.answer(PHOTOS_SHOWN_TEXT)
        return
    # Одна операция «Все фото» на человека (п. К1): нажатия по разным машинам
    # подряд не запускают параллельные альбомы и запросы к источникам.
    with throttle.exclusive(("photos", user_id)) as ok:
        if not ok:
            await query.answer(throttle.BUSY_TEXT)
            return
        await _send_all_photos(query, listing_id)


async def _send_all_photos(query: CallbackQuery, listing_id: int) -> None:
    user_id = query.from_user.id
    await query.answer("Загружаю фото…")
    gallery = await asyncio.to_thread(db.listing_gallery, listing_id)
    if gallery is None or not gallery.is_active:
        await query.message.answer(PHOTOS_GONE_TEXT)
        return
    settings = get_settings()
    # Место в лимите занимаем ДО отправки (иначе нажатия внахлёст проходят
    # все) и возвращаем, если альбом не ушёл.
    wait = photos.reserve_album(user_id, limit=settings.bot_photos_albums_per_hour)
    if wait:  # до запроса к источнику: лишние нажатия не должны его дёргать
        await query.message.answer(
            photos_limit_text(settings.bot_photos_albums_per_hour, wait),
            reply_markup=pay_kb(gallery.url, "Открыть ↗"),
        )
        return
    reserved = settings.bot_photos_albums_per_hour > 0
    sent = False
    try:
        sent = await _deliver_all_photos(query, gallery, settings)
    finally:
        if reserved and not sent:
            photos.release_album(user_id)


async def _deliver_all_photos(query: CallbackQuery, gallery: db.Gallery, settings) -> bool:
    """Альбом(ы) и строка «связаться»; True — альбом ушёл (место в лимите занято)."""
    listing_id = gallery.listing_id
    urls = gallery.urls
    phone = gallery.seller_phone
    card_fetched = False
    recheck = photos.needs_recheck(
        gallery.last_seen_at, hours=settings.bot_photos_recheck_hours
    ) and not photos.recently_verified(listing_id)
    if (not urls or recheck) and photos.can_fetch(gallery.source_name):
        card = await _fetch_card(query, gallery)
        if card is _GONE:
            return False
        if card is not None:
            card_fetched = True
            if card.urls:
                if card.urls != urls:  # продавец мог добавить фото — альбом свежий
                    await asyncio.to_thread(db.save_gallery, listing_id, card.urls)
                urls = card.urls
            phone = await _remember_phone(gallery, card)
    if len(urls) <= 1:
        await query.message.answer(
            PHOTOS_MISSING_TEXT, reply_markup=pay_kb(gallery.url, "Открыть ↗")
        )
        return False

    reply_to = query.message.message_id
    try:
        for album in photos.albums(urls):
            await _send_album(query.message, album, reply_to)
    except TelegramAPIError as error:
        # Чаще всего — фото удалили с CDN или Telegram не смог его скачать.
        logger.warning("photos: album for listing %s rejected: %s", listing_id, error)
        await query.message.answer(
            PHOTOS_FAILED_TEXT, reply_markup=pay_kb(gallery.url, "Открыть ↗")
        )
        return False
    photos.mark_shown(query.from_user.id, listing_id)

    # Номера нет (mashina не отдаёт его в ленте) — один запрос страницы уже
    # ПОСЛЕ альбома: фото не ждут телефона, а номер запоминаем — второе
    # нажатие бесплатное.
    if (
        phone is None
        and not card_fetched
        and settings.bot_seller_phone_enabled
        and photos.can_fetch(gallery.source_name)
    ):
        card = await _fetch_card(query, gallery)
        if card is _GONE:
            return True
        if card is not None:
            phone = await _remember_phone(gallery, card)

    # Долистал фото — следующий шаг «связаться». У альбома кнопок не бывает,
    # поэтому одно сообщение, тоже ответом на карточку: номер продавца в
    # под спойлером (позвонить) и кнопка WhatsApp с готовым текстом, а без номера —
    # кнопка на сайт (п. Д/Ж плана 01.11).
    if phone and settings.bot_seller_phone_enabled:
        await query.message.answer(
            photos_contact_text(gallery, phone=phone),
            reply_markup=pay_kb(
                whatsapp_url(phone, whatsapp_greeting(gallery)), PHOTOS_WHATSAPP_BUTTON
            ),
            reply_to_message_id=reply_to,
        )
        return True
    await query.message.answer(
        photos_contact_text(gallery),
        reply_markup=pay_kb(gallery.url, PHOTOS_CONTACT_BUTTON),
        reply_to_message_id=reply_to,
    )
    return True


_GONE = object()  # маркер «источник сказал: снято» из `_fetch_card`


async def _fetch_card(query: CallbackQuery, gallery: db.Gallery):
    """Страница/карточка источника для «Все фото»: `photos.Card`, `_GONE` или None.

    Снятое — сразу в базу и сообщение человеку (дальше слать нечего). Таймаут,
    5xx, лежащий прокси — это НЕ «снято»: None, работаем с тем, что в базе.
    """
    try:
        # Свой пул и короткий таймаут (п. К1): медленный источник не занимает
        # потоки базы, а человек не ждёт 20 с — не успели, работаем с базой.
        card = await run_click(
            photos.fetch_card,
            gallery.source_name,
            gallery.external_id,
            gallery.url,
            timeout=get_settings().bot_click_timeout_seconds,
        )
        photos.mark_verified(gallery.listing_id)
        return card
    except photos.ListingGone as gone:
        await asyncio.to_thread(
            db.mark_listing_gone, gallery.listing_id, gone.reason, gone.status_id
        )
        await query.message.answer(PHOTOS_GONE_TEXT)
        return _GONE
    except Exception:
        logger.exception("photos: card fetch failed for listing %s", gallery.listing_id)
        return None


async def _remember_phone(gallery: db.Gallery, card: photos.Card) -> str | None:
    """Номер из ответа источника — в базу (скрыт продавцом — стираем). Номер в
    лог не пишем: персональные данные (services/phones.py)."""
    phone = None if card.phone_hidden else card.phone
    if phone is None and not card.phone_hidden:
        return gallery.seller_phone  # в ответе нет — известный не затираем
    if phone != gallery.seller_phone:
        await asyncio.to_thread(db.save_seller_phone, gallery.listing_id, phone)
    return phone


async def _send_album(message: Message, album: list[str], reply_to: int) -> None:
    """Один альбом (или хвост из одного фото). Лесенка, как у карточек
    (`photo_upload`): file_id из кэша, где он есть → файлы, скачанные самим ботом
    → ссылки → ссылки с `?cb=`. Следующая ступень — только если Telegram не взял
    картинку; ошибка последней ступени уходит наверх («не удалось загрузить»).

    Кэш file_id общий с карточками (`notifier`). Отвергнутый file_id —
    забываем, фото докачиваем ступенями ниже.
    """

    async def send(media: list) -> list:
        if len(media) == 1:  # альбом — минимум 2 фото
            sent = await message.answer_photo(media[0], reply_to_message_id=reply_to)
            return [sent]
        sent = await message.answer_media_group(
            [InputMediaPhoto(media=item) for item in media], reply_to_message_id=reply_to
        )
        return list(sent or [])

    cached = {url: notifier.cached_photo_id(url) for url in album}
    to_fetch = [url for url in album if cached[url] is None]
    files = await photo_upload.fetch_many(to_fetch) if to_fetch else {}

    def build(mode: str) -> list:
        if mode == "cache":  # что есть в кэше, остальное файлом или ссылкой
            return [cached[url] or files.get(url) or url for url in album]
        if mode == "files":  # файлы вместо ссылок там, где скачали
            return [files.get(url) or cached[url] or url for url in album]
        if mode == "urls":
            return [cached[url] or url for url in album]
        return [cached[url] or photo_upload.cache_busted(url) for url in album]  # urls_cb

    modes = ["cache"] if any(cached.values()) else []
    modes += ["files"] if files else []
    modes += ["urls", "urls_cb"]

    sent: list = []
    last_error: TelegramBadRequest | None = None
    tried: list[list] = []
    for mode in modes:
        step = build(mode)
        if mode != "urls_cb" and step in tried:
            continue
        tried.append(step)
        try:
            sent = await send(step)
            break
        except TelegramBadRequest as exc:
            if not notifier.is_photo_fetch_error(exc):
                raise
            if mode == "cache":  # file_id отвергнут — дальше без кэша
                notifier.forget_photo_ids(album)
                cached = {url: None for url in album}
            last_error = exc
    else:
        assert last_error is not None
        raise last_error
    for url, item in zip(album, sent):
        sizes = getattr(item, "photo", None)
        if sizes:
            notifier.remember_photo_id(url, sizes[-1].file_id)


@router.callback_query(DigestCB.filter())
async def digest_more_cb(query: CallbackQuery, callback_data: DigestCB) -> None:
    """«📷 Показать с фото»: следующие 3 карточки, кнопка переезжает под последнюю.

    Кнопку снимаем с нажатого сообщения (сам список или прошлая карточка) ДО
    отправки: двойное нажатие иначе прислало бы те же карточки дважды. Новые
    карточки уходят с ней же строкой под последней — кнопка всегда внизу чата,
    а не над присланным. Последняя порция её не несёт; список устарел или всё
    снято — честно говорим.
    """
    # Двойной тап (п. К5): оба нажатия успевали прочитать страницу до снятия
    # кнопки и присылали те же 3 карточки дважды.
    tap = (query.from_user.id, callback_data.batch, callback_data.offset)
    if _digest_taps.wait(tap):
        await query.answer("Уже отправляю")
        return
    with throttle.exclusive(("digest", query.from_user.id)) as ok:
        if not ok:
            _digest_taps.forget(tap)
            await query.answer(throttle.BUSY_TEXT)
            return
        await _send_digest_page(query, callback_data)


async def _send_digest_page(query: CallbackQuery, callback_data: DigestCB) -> None:
    page = await asyncio.to_thread(
        db.digest_page, query.from_user.id, callback_data.batch, callback_data.offset
    )
    with suppress(TelegramAPIError):
        await query.message.edit_reply_markup(
            reply_markup=without_digest_rows(query.message.reply_markup)
        )
    if page.status != db.DIGEST_OK:
        text = {
            db.DIGEST_EXPIRED: DIGEST_EXPIRED_TEXT,
            db.DIGEST_GONE: DIGEST_GONE_TEXT,
        }.get(page.status, DIGEST_EMPTY_TEXT)
        await query.answer(text, show_alert=True)
        return

    await query.answer()
    await send_notifications(
        query.message.bot,
        page.notes,
        rich_cards=len(page.notes),
        tail_markup=digest_kb(callback_data.batch, page.next_offset, page.remaining)
        if page.next_offset is not None
        else None,
        interactive=True,
    )


# --- Витрина «лучшие сейчас» -------------------------------------------------


@router.message(Command("best"))
@router.message(F.text == MENU_BEST)
async def cmd_best(message: Message) -> None:
    wait = _showcase_rate().wait(message.chat.id)
    if wait:
        # Частое нажатие — молча (ограничитель и так отвечает на флуд), а
        # исчерпанный потолок за 10 минут — объясняем.
        if wait > get_settings().bot_showcase_cooldown_seconds:
            await message.answer(showcase_limit_text(throttle.minutes(wait)))
        return
    with throttle.exclusive(("showcase", message.chat.id)) as ok:
        if ok:
            # fresh: повторное нажатие даёт следующие машины, а не те же три.
            await _send_showcase_page(message, offset=0, fresh=True)


@router.callback_query(BestCB.filter())
async def cb_best_more(query: CallbackQuery, callback_data: BestCB) -> None:
    # Проверки — ДО снятия кнопки: отбитое нажатие кнопку не теряет. Двойной
    # тап (п. К4) отбивает кулдаун: второе нажатие приходит раньше него.
    wait = _showcase_rate().wait(query.message.chat.id)
    if wait:
        await query.answer(
            showcase_limit_text(throttle.minutes(wait))
            if wait > get_settings().bot_showcase_cooldown_seconds
            else throttle.TOO_FAST_TEXT,
            show_alert=wait > get_settings().bot_showcase_cooldown_seconds,
        )
        return
    with throttle.exclusive(("showcase", query.message.chat.id)) as ok:
        if not ok:
            await query.answer(throttle.BUSY_TEXT)
            return
        await query.answer()
        # Кнопка стоит под карточкой: снимаем только её строку, «Не то»/«Открыть» остаются.
        with suppress(TelegramAPIError):
            await query.message.edit_reply_markup(
                reply_markup=without_best_rows(query.message.reply_markup)
            )
        await _send_showcase_page(query.message, offset=callback_data.offset)


SHOWCASE_WINDOW_SECONDS = 600.0
_rates: dict[str, throttle.RateWindow] = {}


def _rate(name: str, factory) -> throttle.RateWindow:
    """Окно частоты по имени: из настроек при первом обращении (память процесса)."""
    if name not in _rates:
        _rates[name] = factory(get_settings())
    return _rates[name]


def _showcase_rate() -> throttle.RateWindow:
    """«Лучшее сейчас» и «Показать ещё» (п. К3–К4): кулдаун и потолок за 10 минут."""
    return _rate(
        "showcase",
        lambda st: throttle.RateWindow(
            min_interval=st.bot_showcase_cooldown_seconds,
            max_count=st.bot_showcase_pages_per_10min,
            window=SHOWCASE_WINDOW_SECONDS,
        ),
    )


def _start_showcase_rate() -> throttle.RateWindow:
    return _rate(
        "start_showcase",
        lambda st: throttle.RateWindow(min_interval=st.bot_start_showcase_every_minutes * 60.0),
    )


def _preview_rate() -> throttle.RateWindow:
    return _rate(
        "preview",
        lambda st: throttle.RateWindow(min_interval=st.bot_preview_every_minutes * 60.0),
    )


# Дебаунс кнопок, которые шлют карточки или правят сообщение (п. К5–К6).
DIGEST_DEBOUNCE_SECONDS = 10.0
HIDE_DEBOUNCE_SECONDS = 1.5
_digest_taps = throttle.RateWindow(min_interval=DIGEST_DEBOUNCE_SECONDS)
_hide_taps = throttle.RateWindow(min_interval=HIDE_DEBOUNCE_SECONDS)


def reset_click_limits() -> None:
    """Сбросить все ограничители нажатий (тесты; память процесса)."""
    _rates.clear()
    _digest_taps.clear()
    _hide_taps.clear()
    _payment_links.clear()
    photos.reset_memory()
    throttle.reset()


def showcase_limit_text(minutes: int) -> str:
    return (
        "Вы уже посмотрели всё лучшее на сейчас. "
        f"Подборка обновится - загляните через {minutes} мин."
    )


async def _send_showcase_page(message: Message, *, offset: int, fresh: bool = False) -> None:
    """3 карточки витрины, под последней — «Показать ещё 3 лучших».

    Не пишется в sent_notifications (показ — в bot_shown_listings, для кнопок
    карточек): это не рассылка, и показанная здесь машина
    всё равно придёт по фильтру, если подходит. Показанное запоминается на 30 минут
    (`showcase.mark_seen`), чтобы превью фильтра и повторное «Лучшее сейчас» не
    повторяли те же машины; `fresh` — начать с первой непоказанной.
    """
    settings = get_settings()
    page, next_offset = await asyncio.to_thread(
        db.get_showcase, message.chat.id, offset, skip_seen=fresh
    )
    if not page:
        await message.answer(SHOWCASE_EMPTY_TEXT)
        return
    if offset == 0:
        await message.answer(SHOWCASE_INTRO_TEXT)
    await _remember_shown(message.chat.id, page)
    await send_notifications(
        message.bot,
        page,
        group_min=settings.bot_group_min_listings,
        rich_cards=settings.bot_rich_cards_per_cycle,
        interactive=True,
        tail_markup=best_more_kb(next_offset) if next_offset is not None else None,
    )
    mark_seen(message.chat.id, [note.listing_id for note in page])


# --- Визард /add_filter -----------------------------------------------------


@router.message(Command("add_filter"))
@router.message(F.text == MENU_ADD_FILTER)
async def cmd_add_filter(message: Message, state: FSMContext) -> None:
    """Первый экран: готовые фильтры одной кнопкой и «Свой» — панель фильтра."""
    await state.clear()
    await _send_add_filter_prompt(message, message.from_user.id)


@router.callback_query(FilterAddCB.filter())
async def cb_add_filter(query: CallbackQuery, state: FSMContext) -> None:
    """«➕ Добавить фильтр» под «Мои фильтры»: новым сообщением, список остаётся."""
    await query.answer()
    await state.clear()
    await _send_add_filter_prompt(query.message, query.from_user.id)


async def _send_add_filter_prompt(message: Message, telegram_id: int) -> None:
    """Пресеты + «Свой», а при занятом лимите — сколько удалить (не панель)."""
    quota = await asyncio.to_thread(db.filters_quota, telegram_id)
    if not quota.can_add:
        await message.answer(filters_limit_text(quota.used, quota.limit))
        return
    await message.answer(PRESETS_PROMPT_TEXT, reply_markup=presets_kb())


@router.callback_query(PresetCB.filter())
async def cb_preset(query: CallbackQuery, callback_data: PresetCB, state: FSMContext) -> None:
    if callback_data.code == CUSTOM_PRESET:
        await _start_panel(query, state)
        return
    if find_preset(callback_data.code) is None:
        # Кнопка из истории чата после смены реестра пресетов.
        await query.answer("Такого готового фильтра больше нет", show_alert=True)
        await query.message.answer(PRESETS_PROMPT_TEXT, reply_markup=presets_kb())
        return
    await state.clear()
    try:
        created = await asyncio.to_thread(
            db.create_preset_filter, query.from_user.id, callback_data.code
        )
    except db.FilterLimitError as exc:
        await query.answer()
        await query.message.answer(filters_limit_text(exc.used, exc.limit))
        return
    except db.DuplicateFilterError:
        await query.answer()
        await query.message.answer(duplicate_filter_text())
        return
    except LookupError:
        await query.answer("Отправьте /start, чтобы начать пользоваться ботом", show_alert=True)
        return
    await query.answer("Фильтр сохранен")
    with suppress(TelegramAPIError):
        await query.message.edit_reply_markup(reply_markup=None)
    await query.message.answer(filter_created_text(_filter_summary(created)))
    await _send_filter_preview(query.message, created.id)


# --- Панель фильтра (план 31.10.2026, п. 2.7) ----------------------------------
# Одно сообщение, которое перерисовывается на месте. В FSM: черновик, текущий
# шаг, id сообщения-панели, id фильтра (при правке) и страница моделей.
# Отрисовка и разбор ввода — чистые функции `bot/filter_panel.py`.


async def _panel_markup(data: dict) -> tuple[str, object]:
    """Текст и кнопки панели по данным FSM (марки/модели — из базы по шагу)."""
    draft, step = data["draft"], data["step"]
    editing = data.get("filter_id") is not None
    brands = models = ()
    if step == fp.STEP_BRAND:
        brands = await asyncio.to_thread(db.list_brands)
    elif step == fp.STEP_MODEL and fp.current_model_brand(draft) is not None:
        models = await asyncio.to_thread(db.list_models, fp.current_model_brand(draft))
    text = fp.render_text(draft, step, editing=editing, notice=data.get("notice"))
    markup = fp.render_keyboard(
        draft,
        step,
        editing=editing,
        brands=brands,
        models=models,
        model_page=data.get("model_page", 0),
    )
    return text, markup


async def _redraw(bot, chat_id: int, state: FSMContext) -> None:
    """Перерисовать панель на месте. «message is not modified» — не ошибка."""
    data = await state.get_data()
    text, markup = await _panel_markup(data)
    try:
        await bot.edit_message_text(
            text, chat_id=chat_id, message_id=data["panel_id"], reply_markup=markup
        )
    except TelegramBadRequest as error:
        if "message is not modified" not in str(error):
            raise


async def _open_panel(message: Message, state: FSMContext, draft: dict, *, filter_id=None,
                      edit_message: bool = False) -> None:
    """Новая панель: правкой текущего сообщения (из кнопки) или новым сообщением."""
    data = {
        "draft": draft,
        "step": fp.STEP_BRAND,
        "filter_id": filter_id,
        "model_page": 0,
        "notice": None,
    }
    text, markup = await _panel_markup(data)
    if edit_message:
        await message.edit_text(text, reply_markup=markup)
        panel_id = message.message_id
    else:
        panel_id = (await message.answer(text, reply_markup=markup)).message_id
    await state.set_state(FilterPanel.active)
    await state.set_data({**data, "panel_id": panel_id})


async def _start_panel(query: CallbackQuery, state: FSMContext) -> None:
    """«Свой фильтр» из экрана пресетов: панель на месте этого сообщения."""
    quota = await asyncio.to_thread(db.filters_quota, query.from_user.id)
    if not quota.can_add:
        await query.answer()
        await query.message.answer(filters_limit_text(quota.used, quota.limit))
        return
    await query.answer()
    await _open_panel(query.message, state, fp.new_draft(), edit_message=True)


async def _start_edit(message: Message, state: FSMContext, telegram_id: int, filter_id: int,
                      *, edit_message: bool = False) -> bool:
    item = await asyncio.to_thread(db.get_filter, telegram_id, filter_id)
    if item is None:
        return False
    await _open_panel(
        message, state, fp.draft_from_filter(item), filter_id=filter_id, edit_message=edit_message
    )
    return True


@router.message(Command("edit_filter"))
async def cmd_edit_filter(message: Message, state: FSMContext) -> None:
    """Список фильтров на выбор; один фильтр — сразу панель."""
    await state.clear()
    filters = await asyncio.to_thread(db.list_filters, message.from_user.id)
    if not filters:
        await message.answer(
            "Фильтров пока нет - менять нечего.\n\n" + PRESETS_PROMPT_TEXT,
            reply_markup=presets_kb(),
        )
        return
    if len(filters) == 1:
        await _start_edit(message, state, message.from_user.id, filters[0].id)
        return
    await message.answer(
        "Какой фильтр изменить?\n\n" + _filters_text(filters).split("\n", 1)[1],
        reply_markup=filter_pick_kb(filters),
    )


@router.callback_query(FilterEditCB.filter())
async def cb_edit_filter(query: CallbackQuery, callback_data: FilterEditCB, state: FSMContext) -> None:
    """✏️ в «Мои фильтры» и выбор в /edit_filter — панель НОВЫМ сообщением
    (список фильтров остаётся в чате: по нему видно, что было до правки)."""
    await state.clear()
    opened = await _start_edit(query.message, state, query.from_user.id, callback_data.filter_id)
    if opened:
        await query.answer()
    else:
        await query.answer("Этот фильтр уже удалён", show_alert=True)


async def _stale_panel(query: CallbackQuery) -> None:
    await query.answer("Эта панель устарела - начните заново: /add_filter", show_alert=True)
    with suppress(TelegramAPIError):
        await query.message.edit_reply_markup(reply_markup=None)


@router.callback_query(FilterPanel.active, fp.PanelCB.filter())
async def cb_panel(query: CallbackQuery, callback_data: fp.PanelCB, state: FSMContext) -> None:
    data = await state.get_data()
    if data.get("panel_id") != query.message.message_id:
        # Нажали в старой панели, пока открыта другая.
        await _stale_panel(query)
        return
    action, value = callback_data.action, callback_data.value
    if action == "save":
        await _save_panel(query, state, data)
        return
    if action == "cancel":
        await state.clear()
        await query.answer("Отменено")
        with suppress(TelegramAPIError):
            await query.message.edit_text(
                "✖ Отменено - фильтр не сохранён." if data.get("filter_id") is None
                else "✖ Отменено - фильтр остался прежним."
            )
        return
    if action == "noop":
        await query.answer()
        return
    if action == "input":
        await query.answer("Напишите значение сообщением в чат", show_alert=False)
        return

    updates: dict = {"notice": None}
    if action == "step" and value.isdigit() and int(value) in fp.STEPS:
        updates["step"] = int(value)
    elif action == "mpage" and value.lstrip("-").isdigit():
        updates["model_page"] = int(value)
    else:
        brands = await asyncio.to_thread(db.list_brands) if action in ("brand", "group") else ()
        if fp.brand_limit_reached(data["draft"], action, value, brands):
            await query.answer(
                f"В одном фильтре - до {MAX_FILTER_BRANDS} марок. Снимите лишнюю или выберите «Все марки».",
                show_alert=True,
            )
            return
        if fp.model_limit_reached(data["draft"], action, value):
            await query.answer(
                f"В одном фильтре - до {MAX_FILTER_MODELS} моделей. Снимите лишнюю.", show_alert=True
            )
            return
        models = ()
        current = fp.current_model_brand(data["draft"])
        if action == "model" and value not in ("", "0") and current is not None:
            models = await asyncio.to_thread(db.list_models, current)
        draft, advance = fp.apply_choice(data["draft"], action, value, brands, models)
        if action == "brand" and value not in ("", "0") and draft is data["draft"]:
            await query.answer("Такой марки больше нет", show_alert=True)
            return
        if action == "model" and value not in ("", "0") and draft is data["draft"]:
            await query.answer("Такой модели нет", show_alert=True)
            return
        if action in ("brand", "group", "mbrand"):
            updates["model_page"] = 0
        if action == "mbrand":
            # «модели ▸» нажимают и на шаге марок — открываем шаг моделей.
            updates["step"] = fp.STEP_MODEL
        updates["draft"] = draft
        if advance:
            step = data["step"]
            # «Все марки» — модель выбирать не из чего, сразу к годам.
            if action in ("brand", "group", "bdone") and not fp.draft_brand_ids(draft):
                step = fp.STEP_MODEL
            updates["step"] = fp.next_step(step)
    await state.update_data(**updates)
    await query.answer()
    await _redraw(query.bot, query.message.chat.id, state)


async def _save_panel(query: CallbackQuery, state: FSMContext, data: dict) -> None:
    fields = fp.filter_fields(data["draft"])
    filter_id = data.get("filter_id")
    try:
        if filter_id is None:
            saved = await asyncio.to_thread(db.create_filter, query.from_user.id, **fields)
        else:
            saved = await asyncio.to_thread(
                db.update_filter, query.from_user.id, filter_id, **fields
            )
    except db.DuplicateFilterError:
        # Панель не закрываем: человек поправит шаг и сохранит снова.
        await state.update_data(notice="Такой фильтр у вас уже есть - измените что-нибудь.")
        await query.answer("Такой фильтр уже есть")
        await _redraw(query.bot, query.message.chat.id, state)
        return
    except db.FilterLimitError as exc:
        await state.clear()
        await query.answer()
        await query.message.edit_text(filters_limit_text(exc.used, exc.limit))
        return
    except LookupError:
        await state.clear()
        await query.answer("Фильтр не найден - возможно, его уже удалили", show_alert=True)
        with suppress(TelegramAPIError):
            await query.message.edit_reply_markup(reply_markup=None)
        return
    await state.clear()
    await query.answer("Фильтр сохранен")
    if filter_id is None:
        await query.message.edit_text(filter_created_text(html.escape(_filter_summary(saved))))
        await _send_filter_preview(query.message, saved.id)
    else:
        await query.message.edit_text(filter_updated_text(html.escape(_filter_summary(saved))))


@router.message(FilterPanel.active, F.text, ~F.text.startswith("/"))
async def panel_text(message: Message, state: FSMContext) -> None:
    """Ручной ввод (годы, пробег, цена): разобрать, удалить сообщение, перерисовать.

    Сообщение человека удаляем, чтобы чат не засорялся — панель остаётся
    единственным следом настройки. Удалить можно не всегда (старше 48 ч,
    нет прав) — тогда просто оставляем.
    """
    data = await state.get_data()
    brands = catalog = ()
    if data["step"] in (fp.STEP_BRAND, fp.STEP_MODEL):
        # Поиск марки/модели текстом (задача 102 п.4).
        brands = await asyncio.to_thread(db.list_brands)
        catalog = await asyncio.to_thread(db.list_catalog_models)
    draft, notice = fp.apply_text(data["draft"], data["step"], message.text, brands=brands, catalog=catalog)
    updates = {"draft": draft, "notice": notice}
    if notice is None:
        updates["step"] = fp.next_step(data["step"])
    elif len(draft.get("models") or ()) > len(data["draft"].get("models") or ()):
        # Нашли модель — показываем модели её марки (там она уже отмечена).
        updates["step"] = fp.STEP_MODEL
        updates["model_page"] = 0
    await state.update_data(**updates)
    with suppress(TelegramAPIError):
        await message.delete()
    try:
        await _redraw(message.bot, message.chat.id, state)
    except TelegramAPIError:
        # Панель удалили или она слишком старая для правки — откроем новую.
        fresh = await state.get_data()
        text, markup = await _panel_markup(fresh)
        sent = await message.answer(text, reply_markup=markup)
        await state.update_data(panel_id=sent.message_id)


@router.message(FilterPanel.active)
async def panel_other_message(message: Message, state: FSMContext) -> None:
    """Фото, стикер и т.п. внутри панели — подсказка в самой панели."""
    await state.update_data(notice="Выберите вариант кнопкой или напишите значение текстом.")
    with suppress(TelegramAPIError):
        await _redraw(message.bot, message.chat.id, state)


@router.callback_query(fp.PanelCB.filter())
async def cb_panel_stale(query: CallbackQuery) -> None:
    """Кнопка панели без активной панели: рестарт бота (FSM в памяти), выход
    командой, уже сохранённый фильтр."""
    await _stale_panel(query)




async def _send_filter_preview(message: Message, filter_id: int) -> None:
    """Разовая подборка «что уже есть» сразу после создания фильтра.

    Противовес точке отсчёта в matching: та шлёт только появившееся ПОСЛЕ
    фильтра, и без превью человек остаётся в тишине до первой новой машины —
    на триале это читается как «бот не работает». Отправляем тем же путём, что
    и обычную рассылку: те же карточки, та же пауза 1 с на чат, та же кнопка
    чёрного списка.
    """
    settings = get_settings()
    # Пресет → удалить → снова (п. К9): превью не чаще раза в N минут на
    # человека, иначе только «Фильтр создан».
    if _preview_rate().wait(message.chat.id):
        return
    try:
        # Уже показанное в этом чате (витрина в /start) не повторяем.
        preview = await asyncio.to_thread(
            db.preview_for_filter, filter_id, seen_ids(message.chat.id)
        )
    except Exception:
        logger.exception("filter preview failed for filter %s", filter_id)
        return
    if not preview:
        return
    await message.answer(preview_intro_text(len(preview)))
    await send_notifications(
        message.bot,
        preview,
        group_min=settings.bot_group_min_listings,
        rich_cards=settings.bot_rich_cards_per_cycle,
        interactive=True,
    )
    mark_seen(message.chat.id, [note.listing_id for note in preview])


# Кнопки шагов визарда без активного шага: визард бросили (команда, кнопка
# меню, рестарт бота — состояние в памяти), а последний вопрос с кнопками
# остался в чате. Без этого хендлера нажатие ни на что не отвечает и Telegram
# крутит «часики». Регистрируется после всех шагов — ловит только «осиротевшие».
@router.callback_query(BrandCB.filter())
@router.callback_query(ModelCB.filter())
@router.callback_query(SkipCB.filter())
@router.callback_query(BoolCB.filter())
@router.callback_query(PercentCB.filter())
@router.callback_query(RegionCB.filter())
async def wizard_stale_button(query: CallbackQuery) -> None:
    await query.answer("Этот шаг уже неактуален - начните заново: /add_filter", show_alert=True)
    with suppress(TelegramAPIError):
        await query.message.edit_reply_markup(reply_markup=None)


# --- /admin ------------------------------------------------------------------
# Регистрируется ПОСЛЕДНИМ, уже после фолбэков визарда, и это не стилистика.
# Не-админу команда обязана быть неотличима от несуществующей, иначе сам факт
# наличия панели становится публичным. Неизвестная команда остаётся без ответа —
# и мы отвечаем тем же молчанием. Внутри визарда это тоже держится:
# `WizardExitMiddleware` (bot/wizard.py) сбрасывает состояние на любой команде,
# так что до фолбэков визарда команда не доходит. Регистрируется ПОСЛЕДНИМ,
# после фолбэков, чтобы не перехватывать их сообщения.


# --- /menu: меню в стиле BotFather (план 01.11.2026, п. В) -------------------
# Одно сообщение, по которому ходят кнопками `m:<экран>:<аргумент>`; каждое
# нажатие читает базу заново и перерисовывает сообщение на месте. FSM нет -
# меню переживает рестарт бота. Экраны - `menu_screens.py`.


def _filter_rows(filters: list[db.FilterDTO]) -> list[ms.FilterRow]:
    return [ms.FilterRow(id=item.id, summary=_filter_summary(item)) for item in filters]


def _access_open(info) -> bool:
    return info is not None and (info.access_status == "member" or info.active or info.trial_active)


async def _menu_home(telegram_id: int, has_access: bool) -> ms.Screen:
    info = await asyncio.to_thread(db.get_subscription_info, telegram_id)
    filters = await asyncio.to_thread(db.list_filters, telegram_id)
    blocks = await asyncio.to_thread(db.list_blocks, telegram_id)
    paused_at = info.paused_at if info is not None else None
    data = ms.HomeData(
        has_access=has_access,
        access_line=menu_access_line(info),
        paused_at=paused_at,
        filters_used=len(filters),
        filters_limit=get_settings().bot_max_filters_per_user,
        blocks=len(blocks),
    )
    return ms.home_screen(data, paused_text=menu_paused_text(paused_at))


async def _menu_filters(telegram_id: int) -> ms.Screen:
    filters = await asyncio.to_thread(db.list_filters, telegram_id)
    return ms.filters_screen(_filter_rows(filters), get_settings().bot_max_filters_per_user)


async def _menu_filter(telegram_id: int, filter_id: int) -> ms.Screen:
    filters = await asyncio.to_thread(db.list_filters, telegram_id)
    for index, item in enumerate(filters, start=1):
        if item.id == filter_id:
            stats = await asyncio.to_thread(db.filter_sent_stats, telegram_id, filter_id)
            return ms.filter_screen(
                ms.FilterRow(id=item.id, summary=_filter_summary(item)),
                index,
                sent_7d=stats.count,
                best_percent=stats.best_percent,
            )
    return ms.filter_gone_screen()


async def _menu_blacklist(telegram_id: int) -> ms.Screen:
    blocks = await asyncio.to_thread(db.list_blocks, telegram_id)
    return ms.blacklist_screen([ms.BlockRow(id=item.id, label=item.label) for item in blocks])


async def _menu_notify(telegram_id: int) -> ms.Screen:
    info = await asyncio.to_thread(db.get_subscription_info, telegram_id)
    paused_at = info.paused_at if info is not None else None
    return ms.notify_screen(paused_at, menu_paused_text(paused_at))


async def _menu_access(telegram_id: int) -> ms.Screen:
    settings = get_settings()
    info = await asyncio.to_thread(db.get_subscription_info, telegram_id)
    status = _status_text(info) if info is not None else "❌ Доступа нет. Начните с /start"
    can_buy = (info is None or info.access_status != "member") and settings.subscription_allowed_for(
        telegram_id
    )
    return ms.access_screen(status, can_buy=can_buy)


async def _menu_invite(telegram_id: int) -> ms.Screen:
    settings = get_settings()
    if not settings.referral_enabled or not settings.bot_username:
        return ms.invite_screen("Реферальная программа сейчас недоступна.", None)
    try:
        info = await asyncio.to_thread(db.get_invite_info, telegram_id)
    except LookupError:
        return ms.invite_screen(NOT_STARTED_TEXT, None)
    link = f"https://t.me/{settings.bot_username.lstrip('@')}?start=ref_{info.invite_code}"
    text = invite_text(
        link=link,
        qualified=info.qualified,
        friends_to_next_bonus=info.friends_to_next_bonus,
        bonus_days=settings.referral_bonus_days,
        friends_per_bonus=settings.referral_friends_per_bonus,
        bonuses_granted=info.bonuses_granted,
        limit_reached=info.limit_reached,
    )
    return ms.invite_screen(text, markup_url(share_kb(link)))


# Разделы, которые без доступа не открываются (гейт внутри меню, а не в
# middleware: человек без доступа видит «нужен доступ» и кнопку, а не тупик).
_MENU_GATED = {
    ms.FILTERS, ms.FILTER, ms.FILTER_DELETE, ms.FILTER_DELETE_YES, ms.FILTER_EDIT,
    ms.FILTER_ADD, ms.BLACKLIST, ms.BLOCK_RETURN,
}


@router.message(Command("menu"))
async def cmd_menu(message: Message, has_access: bool = True) -> None:
    text, markup = await _menu_home(message.from_user.id, has_access)
    await message.answer(text, reply_markup=markup, disable_web_page_preview=True)
    await asyncio.to_thread(db.log_menu_open, message.from_user.id)


@router.callback_query(ms.MenuCB.filter())
async def cb_menu(
    query: CallbackQuery, callback_data: ms.MenuCB, state: FSMContext, has_access: bool = True
) -> None:
    telegram_id = query.from_user.id
    screen, arg = callback_data.screen, callback_data.arg
    message = query.message
    if message is None:
        await query.answer()
        return

    if screen in _MENU_GATED and not has_access:
        await query.answer()
        await _menu_show(message, ms.no_access_screen())
        return

    if screen == ms.CLOSE:
        await query.answer()
        with suppress(TelegramAPIError):
            await message.delete()
        return
    if screen == ms.FILTER_ADD:
        # Пресеты и панель - прежний поток, новым сообщением (меню остаётся).
        await query.answer()
        await state.clear()
        await _send_add_filter_prompt(message, telegram_id)
        return
    if screen == ms.FILTER_EDIT:
        await state.clear()
        if await _start_edit(message, state, telegram_id, arg, edit_message=True):
            await query.answer()
        else:
            await query.answer()
            await _menu_show(message, ms.filter_gone_screen())
        return
    if screen == ms.PLANS:
        # Ссылка оплаты - кнопка-URL отдельным сообщением: перерисовать меню
        # поверх неё нельзя, ссылка потерялась бы.
        await query.answer()
        info = await asyncio.to_thread(db.get_subscription_info, telegram_id)
        await _send_plans(message, info, telegram_id=telegram_id)
        return

    notice = None
    if screen == ms.HOME:
        result = await _menu_home(telegram_id, has_access)
        await asyncio.to_thread(db.log_menu_open, telegram_id)
    elif screen == ms.FILTERS:
        result = await _menu_filters(telegram_id)
    elif screen == ms.FILTER:
        result = await _menu_filter(telegram_id, arg)
    elif screen == ms.FILTER_DELETE:
        item = await asyncio.to_thread(db.get_filter, telegram_id, arg)
        result = (
            ms.filter_delete_screen(ms.FilterRow(id=item.id, summary=_filter_summary(item)))
            if item is not None
            else ms.filter_gone_screen()
        )
    elif screen == ms.FILTER_DELETE_YES:
        deleted = await asyncio.to_thread(db.delete_filter, telegram_id, arg)
        notice = "Фильтр удалён" if deleted else "Фильтр уже удалён"
        result = await _menu_filters(telegram_id)
    elif screen == ms.BLACKLIST:
        result = await _menu_blacklist(telegram_id)
    elif screen == ms.BLOCK_RETURN:
        deleted = await asyncio.to_thread(db.delete_block, telegram_id, arg)
        notice = "Вернул в выдачу" if deleted else "Уже удалено"
        result = await _menu_blacklist(telegram_id)
    elif screen in (ms.NOTIFY, ms.PAUSE, ms.PLAY):
        if screen != ms.NOTIFY:
            changed = await asyncio.to_thread(db.set_paused, telegram_id, screen == ms.PAUSE)
            if changed is None:
                notice = NOT_STARTED_TEXT
            else:
                notice = "Пауза включена" if screen == ms.PAUSE else "Уведомления включены"
        result = await _menu_notify(telegram_id)
    elif screen == ms.ACCESS:
        result = await _menu_access(telegram_id)
    elif screen == ms.INVITE:
        result = await _menu_invite(telegram_id)
    elif screen == ms.HELP:
        result = ms.help_screen(HELP_TEXT)
    else:
        # Кнопка из будущей/прошлой версии меню - ведём на главную.
        result = await _menu_home(telegram_id, has_access)

    await query.answer(notice or None)
    await _menu_show(message, result)


async def _menu_show(message: Message, screen: ms.Screen) -> None:
    text, markup = screen
    try:
        await message.edit_text(text, reply_markup=markup, disable_web_page_preview=True)
    except TelegramBadRequest as error:
        if "message is not modified" not in str(error):
            raise


@router.message(Command("login"))
async def cmd_login(message: Message) -> None:
    """Вход на сайт: одноразовая ссылка → сессия в куке. Роль на сайте
    (пользователь / подписчик / админ) считается по доступу в боте."""
    settings = get_settings()
    if not settings.site_url:
        return  # сайт ещё не запущен — команды для человека нет
    token = await asyncio.to_thread(db.issue_site_login_token, message.from_user.id)
    if token is None:
        await message.answer("Сначала отправьте /start — затем /login.")
        return
    await message.answer(
        site_login_text(settings.site_login_token_ttl_minutes),
        reply_markup=pay_kb(settings.site_login_url(token), "🌐 Открыть сайт"),
    )


@router.message(Command("admin"))
async def cmd_admin(message: Message) -> None:
    token = await asyncio.to_thread(db.issue_admin_login_token, message.from_user.id)
    if token is None:
        return  # не админ, либо панель выключена (ADMIN_PANEL_URL пуст)

    settings = get_settings()
    await message.answer(
        admin_login_text(settings.admin_login_token_ttl_minutes),
        reply_markup=pay_kb(settings.admin_login_url(token), "🔐 Открыть панель"),
    )
