"""Кнопки карточек бота: объявление в `callback_data` — токен, не число (03.12.2026).

Telegram отдаёт `callback_data` от клиента — модифицированный клиент пришлёт любое
значение. С числом «📷 Все фото» по подставленным номерам выдавала бы фото и
WhatsApp продавца всей базы."""

from __future__ import annotations

import asyncio

from app.bot import handlers
from app.bot.keyboards import BlockCB, BlockMenuCB, HideCB, PhotosCB, UnhideCB, card_kb
from app.services.public_ids import encode
from tests.test_rich_cards import _HandlerMessage, _Query


def test_buttons_carry_token_not_number() -> None:
    for cb in (PhotosCB(listing_id=345153), HideCB(listing_id=345153), BlockMenuCB(listing_id=345153),
               BlockCB(kind="model", listing_id=345153), UnhideCB(block_id=5, listing_id=345153)):
        packed = cb.pack()
        assert encode(345153) in packed and "345153" not in packed
        assert len(packed.encode()) <= 64
        assert type(cb).unpack(packed).listing_id == 345153
    # «Отмена» меню — 0, как раньше.
    assert BlockMenuCB.unpack(BlockMenuCB(listing_id=0).pack()).listing_id == 0
    markup = card_kb(345153, "https://www.mashina.kg/details/x/", photos=True)
    assert all("345153" not in (b.callback_data or "") for row in markup.inline_keyboard for b in row)


def test_forged_and_old_numeric_buttons() -> None:
    assert PhotosCB.unpack("ph:zzzzzzzzzzz").listing_id == 0  # подделка
    assert PhotosCB.unpack("ph:777").listing_id == -777  # кнопка до 03.12 — проверит обработчик


def _run_photos(monkeypatch, raw: str, *, sent: bool) -> tuple[list[int], _Query]:
    called: list[int] = []

    async def fake_send(query, listing_id):
        called.append(listing_id)

    monkeypatch.setattr(handlers, "_send_all_photos", fake_send)
    monkeypatch.setattr(handlers.db, "was_sent_to", lambda telegram_id, listing_id: sent)
    query = _Query(_HandlerMessage())
    asyncio.run(handlers.photos_cb(query, PhotosCB.unpack(raw)))
    return called, query


def test_photos_by_token_opens(monkeypatch) -> None:
    called, _ = _run_photos(monkeypatch, f"ph:{encode(42)}", sent=False)
    assert called == [42]


def test_photos_forged_button_refused(monkeypatch) -> None:
    called, query = _run_photos(monkeypatch, "ph:zzzzzzzzzzz", sent=True)
    assert called == [] and query.alerts == [handlers.BUTTON_STALE_TEXT]


def test_old_numeric_button_only_for_own_listing(monkeypatch) -> None:
    called, _ = _run_photos(monkeypatch, "ph:42", sent=True)  # бот присылал ему эту машину
    assert called == [42]
    called, query = _run_photos(monkeypatch, "ph:43", sent=False)  # подставил чужой номер
    assert called == [] and query.alerts == [handlers.BUTTON_STALE_TEXT]
