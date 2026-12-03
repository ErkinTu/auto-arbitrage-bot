"""Кнопки карточек бота: объявление в `callback_data` — токен, не число (03.12.2026);
кнопка работает, только если бот показывал объявление этому человеку.

Telegram отдаёт `callback_data` от клиента — модифицированный клиент пришлёт любое
значение. С числом «📷 Все фото» по подставленным номерам выдавала бы фото и
WhatsApp продавца всей базы."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import app.bot.db as botdb
from app.bot import handlers
from app.bot.keyboards import BlockCB, BlockMenuCB, HideCB, PhotosCB, UnhideCB, card_kb
from app.db.base import Base
from app.models import BotShownListing, BotUser, Listing, SentNotification, Source
from app.services import shown_listings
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


def test_photos_by_token_opens_only_if_shown(monkeypatch) -> None:
    called, _ = _run_photos(monkeypatch, f"ph:{encode(42)}", sent=True)
    assert called == [42]
    # Чужой токен (скопирован со страницы сайта) — бот это объявление не показывал.
    called, query = _run_photos(monkeypatch, f"ph:{encode(43)}", sent=False)
    assert called == [] and query.alerts == [handlers.BUTTON_STALE_TEXT]


def test_photos_forged_button_refused(monkeypatch) -> None:
    called, query = _run_photos(monkeypatch, "ph:zzzzzzzzzzz", sent=True)
    assert called == [] and query.alerts == [handlers.BUTTON_STALE_TEXT]


def test_old_numeric_button_only_for_own_listing(monkeypatch) -> None:
    called, _ = _run_photos(monkeypatch, "ph:42", sent=True)  # бот присылал ему эту машину
    assert called == [42]
    called, query = _run_photos(monkeypatch, "ph:43", sent=False)  # подставил чужой номер
    assert called == [] and query.alerts == [handlers.BUTTON_STALE_TEXT]


# --- ASCII-цифры и порядок разбора (ревью 03.12) ----------------------------------


def test_unicode_digits_are_stale_not_crash() -> None:
    for raw in ("²", "①", "٣", "١٢٣", "１２"):
        assert PhotosCB.unpack(f"ph:{raw}").listing_id == 0


def test_eleven_chars_tried_as_token_first(monkeypatch) -> None:
    from app.services import public_ids

    real = public_ids.decode_token
    monkeypatch.setattr(public_ids, "decode_token", lambda text: 5 if text == "12345678901" else real(text))
    assert PhotosCB.unpack("ph:12345678901").listing_id == 5  # токен из одних цифр — токен
    monkeypatch.setattr(public_ids, "decode_token", real)
    assert PhotosCB.unpack("ph:12345678901").listing_id == 0  # не токен, число вне INTEGER
    assert PhotosCB.unpack("ph:1234567890").listing_id == -1234567890  # старое число


# --- учёт показанного: пуш, превью, витрина ---------------------------------------


TG = 777  # _Query.from_user.id


@pytest.fixture()
def shown_db(monkeypatch):
    import app.models  # noqa: F401

    engine = create_engine(
        "sqlite+pysqlite:///:memory:", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    Base.metadata.create_all(engine)
    Factory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    monkeypatch.setattr(botdb, "SessionLocal", Factory)
    with Factory() as s:
        source = Source(name="mashina.kg")
        s.add(source)
        s.flush()
        listings = [
            Listing(source_id=source.id, external_id=f"e{n}", title="Toyota Camry", source_slug=f"c-{n}",
                    customs_status="unknown", is_active=True, payload_hash="x" * 8)
            for n in range(3)
        ]
        user = BotUser(telegram_id=TG)
        s.add_all([*listings, user])
        s.commit()
        return Factory, [listing.id for listing in listings], user.id


def _photos_real_check(monkeypatch, raw: str) -> tuple[list[int], _Query]:
    called: list[int] = []

    async def fake_send(query, listing_id):
        called.append(listing_id)

    monkeypatch.setattr(handlers, "_send_all_photos", fake_send)
    query = _Query(_HandlerMessage())
    asyncio.run(handlers.photos_cb(query, PhotosCB.unpack(raw)))
    return called, query


def test_button_works_for_push_showcase_and_not_for_foreign(monkeypatch, shown_db) -> None:
    Factory, (pushed, in_showcase, foreign), user_id = shown_db
    with Factory() as s:
        s.add(SentNotification(user_id=user_id, listing_id=pushed))
        s.commit()
    botdb.mark_shown(TG, [in_showcase])

    for listing_id in (pushed, in_showcase):
        handlers.reset_click_limits()
        called, _ = _photos_real_check(monkeypatch, f"ph:{encode(listing_id)}")
        assert called == [listing_id]
    # Старая числовая кнопка показанного — тоже работает.
    handlers.reset_click_limits()
    called, _ = _photos_real_check(monkeypatch, f"ph:{in_showcase}")
    assert called == [in_showcase]
    # Чужой токен и чужое число — «кнопка устарела».
    for raw in (f"ph:{encode(foreign)}", f"ph:{foreign}"):
        called, query = _photos_real_check(monkeypatch, raw)
        assert called == [] and query.alerts == [handlers.BUTTON_STALE_TEXT]


def test_hide_with_foreign_token_is_refused(monkeypatch, shown_db) -> None:
    _, (_, _, foreign), _ = shown_db
    monkeypatch.setattr(handlers.db, "hide_from_listing", lambda *a: pytest.fail("скрывать нельзя"))
    query = _Query(_HandlerMessage())
    asyncio.run(handlers.hide_cb(query, HideCB.unpack(f"hide:{encode(foreign)}")))
    assert query.alerts == [handlers.BUTTON_STALE_TEXT]


def test_mark_shown_upserts_and_prune_drops_old(shown_db) -> None:
    Factory, (a, b, _), _ = shown_db
    now = datetime.now(timezone.utc)
    with Factory() as s:
        shown_listings.mark_shown(s, TG, [a, b], now=now - timedelta(days=100))
        s.commit()
        shown_listings.mark_shown(s, TG, [a, a], now=now)  # повтор — та же строка, свежая дата
        s.commit()
        assert s.query(BotShownListing).count() == 2
        assert shown_listings.prune_shown(s, now=now) == 1
        s.commit()
        assert [row.listing_id for row in s.query(BotShownListing)] == [a]


def test_showcase_page_remembers_cards_before_sending(monkeypatch) -> None:
    order: list[str] = []
    page = [SimpleNamespace(listing_id=11), SimpleNamespace(listing_id=12)]
    monkeypatch.setattr(handlers.db, "get_showcase", lambda chat_id, offset, skip_seen=False: (page, None))
    monkeypatch.setattr(handlers.db, "mark_shown", lambda chat_id, ids: order.append(f"shown {chat_id} {ids}"))

    async def fake_send(bot, notes, **kwargs):
        order.append("send")
        return len(notes)

    async def answer(text, **kwargs):
        return None

    monkeypatch.setattr(handlers, "send_notifications", fake_send)
    message = SimpleNamespace(chat=SimpleNamespace(id=TG), bot=None, answer=answer)
    asyncio.run(handlers._send_showcase_page(message, offset=0))
    assert order == [f"shown {TG} [11, 12]", "send"]


def test_start_showcase_remembers_cards(monkeypatch) -> None:
    shown: list[list[int]] = []
    page = [SimpleNamespace(listing_id=21)]
    monkeypatch.setattr(handlers.db, "get_showcase", lambda chat_id, offset: (page, None))
    monkeypatch.setattr(handlers.db, "mark_shown", lambda chat_id, ids: shown.append(ids))

    async def fake_send(bot, notes, **kwargs):
        return len(notes)

    async def answer(text, **kwargs):
        return None

    monkeypatch.setattr(handlers, "send_notifications", fake_send)
    message = SimpleNamespace(chat=SimpleNamespace(id=TG), bot=None, answer=answer)
    assert asyncio.run(handlers._send_start_showcase(message)) is True
    assert shown == [[21]]


def test_worker_prunes_shown_once_a_day(monkeypatch, shown_db) -> None:
    from app import worker

    Factory, _, _ = shown_db
    monkeypatch.setattr(worker, "SessionLocal", Factory)
    today = worker.prune_shown_listings_if_due(None)
    assert today is not None
    assert worker.prune_shown_listings_if_due(today) is None
