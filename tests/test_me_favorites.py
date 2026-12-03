"""Избранное в аккаунте (задача 88): гость — localStorage (сервер не участвует),
вошедший — `/me/favorites` на всех устройствах; импорт локального списка; лимит роли;
перенос при слиянии аккаунтов."""

from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.core.config import get_settings
from app.db.base import Base
from app.db.session import get_session
from app.main import app
from app.models import Brand, BotUser, CarModel, Listing, Source, UserFavorite
from app.services import mailer, site_tg_login
from app.services.public_ids import encode as tok
from app.services.site_auth import open_site_session


def _now() -> datetime:
    return datetime.now(timezone.utc)


@pytest.fixture()
def env(monkeypatch):
    from app import models as _models  # noqa: F401

    engine = create_engine(
        "sqlite+pysqlite:///:memory:", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    Base.metadata.create_all(engine)
    Factory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)

    def _dep():
        with Factory() as session:
            yield session

    app.dependency_overrides[get_session] = _dep
    settings = get_settings()
    monkeypatch.setattr(settings, "site_url", "https://site.test")
    monkeypatch.setattr(settings, "bot_username", "skupka_test_bot")
    monkeypatch.setattr(settings, "mail_backend", "console")
    sent: list[mailer.Mail] = []
    monkeypatch.setattr(mailer, "send", lambda mail: sent.append(mail) or True)
    with Factory() as s:
        src = Source(name="mashina.kg")
        brand = Brand(name="Toyota")
        s.add_all([src, brand])
        s.flush()
        model = CarModel(brand_id=brand.id, name="Camry")
        s.add(model)
        s.flush()
        for n in range(1, 8):
            s.add(
                Listing(
                    id=n, source_id=src.id, external_id=f"x{n}", brand_id=brand.id, car_model_id=model.id,
                    title="Toyota Camry", source_slug=f"toyota-camry-{n}", year=2018, mileage_km=90_000,
                    city="Бишкек", customs_status="unknown", current_price_usd=Decimal(15000 + n),
                    is_active=n != 3, payload_hash="x" * 8, first_seen_at=_now(),
                    image_url="https://cdn.example/photo.jpg",
                )
            )
        s.commit()
    yield TestClient(app, base_url="https://site.test"), Factory, sent
    app.dependency_overrides.clear()


def _login_tg(client, Factory, tg: int, **kw) -> int:
    with Factory() as s:
        user = BotUser(telegram_id=tg, username=f"u{tg}", **{"access_status": "revoked", **kw})
        s.add(user)
        s.commit()
        opened = open_site_session(s, user, user_agent=None, method="button")
    client.cookies.set("sk_session", opened.cookie_token)
    return user.id


def test_guest_gets_401(env) -> None:
    client, _, _ = env
    assert client.get("/api/v1/me/favorites").status_code == 401
    assert client.put(f"/api/v1/me/favorites/{tok(1)}").status_code == 401


def test_add_list_remove_idempotent(env) -> None:
    client, _, _ = env
    _login_tg(client, *env[1:2], 100)
    first = client.put(f"/api/v1/me/favorites/{tok(2)}")
    assert first.status_code == 201 and first.json() == {"added": True, "ids": [tok(2)], "count": 1, "limit": 200}
    again = client.put(f"/api/v1/me/favorites/{tok(2)}")
    assert again.status_code == 200 and again.json()["added"] is False and again.json()["count"] == 1
    client.put(f"/api/v1/me/favorites/{tok(3)}")  # снятое
    client.put(f"/api/v1/me/favorites/{tok(4)}")

    listed = client.get("/api/v1/me/favorites").json()
    # Сначала в продаже (новые сверху), снятое — в конце.
    assert [item["listing"]["id"] for item in listed["items"]] == [tok(4), tok(2), tok(3)]
    assert listed["items"][0]["price_usd_at_add"] == 15004.0 and listed["count"] == 3
    assert client.get("/api/v1/me/favorites/ids").json()["ids"] == [tok(4), tok(3), tok(2)]

    assert client.delete(f"/api/v1/me/favorites/{tok(2)}").json()["ids"] == [tok(4), tok(3)]
    assert client.delete(f"/api/v1/me/favorites/{tok(2)}").status_code == 200  # повтор — не ошибка
    assert client.put(f"/api/v1/me/favorites/{tok(999)}").status_code == 404


def test_limit_by_role(env, monkeypatch) -> None:
    client, Factory, _ = env
    monkeypatch.setattr(get_settings(), "site_favorites_user_limit", 2)
    _login_tg(client, Factory, 101)
    client.put(f"/api/v1/me/favorites/{tok(1)}")
    client.put(f"/api/v1/me/favorites/{tok(2)}")
    over = client.put(f"/api/v1/me/favorites/{tok(4)}")
    assert over.status_code == 409 and over.json()["detail"]["code"] == "limit_reached"
    assert client.get("/api/v1/auth/me").json()["capabilities"]["favorites"]["limit"] == 2


def test_subscriber_has_bigger_limit(env) -> None:
    client, Factory, _ = env
    _login_tg(client, Factory, 102, subscription_expires_at=_now() + timedelta(days=3))
    assert client.get("/api/v1/me/favorites/ids").json()["limit"] == 1000


def test_import_local_list_keeps_order_and_skips_junk(env, monkeypatch) -> None:
    client, Factory, _ = env
    monkeypatch.setattr(get_settings(), "site_favorites_user_limit", 3)
    _login_tg(client, Factory, 103)
    client.put(f"/api/v1/me/favorites/{tok(5)}")  # уже на сервере (с другого устройства)
    res = client.post("/api/v1/me/favorites/import", json={"ids": [tok(6), tok(5), tok(999), "zzz", tok(1), tok(2)]})
    assert res.status_code == 200
    body = res.json()
    assert body["added"] == 2 and body["already"] == 1 and body["skipped_limit"] == 1 and body["unknown"] == 2
    # Локальный порядок (6 новее 1) сохранён, серверное (5) — на своём месте.
    assert body["ids"] == [tok(6), tok(1), tok(5)]
    # Повтор импорта безопасен.
    assert client.post("/api/v1/me/favorites/import", json={"ids": [tok(6), tok(1)]}).json()["added"] == 0


def test_same_favorites_on_two_devices(env) -> None:
    """Сайт (cookie) и приложение (Bearer) видят одно избранное."""
    client, Factory, _ = env
    uid = _login_tg(client, Factory, 104)
    client.put(f"/api/v1/me/favorites/{tok(7)}")
    with Factory() as s:
        app_tokens = open_site_session(s, s.get(BotUser, uid), user_agent="SkupkaApp/1.0", method="button",
                                       client="app").tokens
    client.cookies.clear()
    res = client.get("/api/v1/me/favorites/ids", headers={"Authorization": f"Bearer {app_tokens.access_token}"})
    assert res.json()["ids"] == [tok(7)]


def test_favorites_follow_account_merge(env) -> None:
    """Вошёл по почте, сохранил машины, потом подключил Telegram — избранное переехало."""
    client, Factory, sent = env
    client.post("/api/v1/auth/email/start", json={"email": "a@example.com"})
    code = re.match(r"(\d{6}) ", sent[-1].subject).group(1)
    client.post("/api/v1/auth/email/verify", json={"email": "a@example.com", "code": code})
    client.put(f"/api/v1/me/favorites/{tok(1)}")
    client.put(f"/api/v1/me/favorites/{tok(2)}")

    with Factory() as s:
        tg = BotUser(telegram_id=105, username="u105", access_status="revoked")
        s.add(tg)
        s.flush()
        s.add(UserFavorite(user_id=tg.id, listing_id=2, added_at=_now()))
        s.commit()
        tg_id = tg.id
    started = client.post("/api/v1/auth/tg/start", json={"link": True}).json()
    nonce = site_tg_login.parse_nonce(started["bot_url"].split("start=", 1)[1])
    with Factory() as s:
        prompt = site_tg_login.claim(s, nonce, 105)
    with Factory() as s:
        site_tg_login.answer(s, prompt.request_id, 105, started["code"])
    assert client.post("/api/v1/auth/tg/poll", json={"poll_token": started["poll_token"]}).json()["status"] == "confirmed"

    ids = client.get("/api/v1/me/favorites/ids").json()["ids"]
    assert sorted(ids) == sorted([tok(1), tok(2)])
    with Factory() as s:
        assert set(s.scalars(select(UserFavorite.user_id)).all()) == {tg_id}


def test_add_survives_duplicate_insert_race(env) -> None:
    """Вторая вставка той же пары (гонка двух ♡) — без 500: ON CONFLICT DO NOTHING."""
    from app.services import favorites

    _, Factory, _ = env
    with Factory() as s:
        user = BotUser(telegram_id=110, access_status="revoked")
        s.add(user)
        s.commit()
        row = {"user_id": user.id, "listing_id": 1, "added_at": _now(), "price_usd_at_add": None}
        assert favorites._insert_ignore(s, [row]) == 1
        assert favorites._insert_ignore(s, [row]) == 0
        s.commit()
        assert favorites.add(s, user.id, 1, limit=10) is False
        assert favorites.count(s, user.id) == 1


def test_import_repeats_are_not_unknown(env) -> None:
    client, Factory, _ = env
    _login_tg(client, Factory, 111)
    res = client.post("/api/v1/me/favorites/import", json={"ids": [tok(1), tok(1), tok(2), tok(1), "zzz"]})
    body = res.json()
    assert body["added"] == 2 and body["unknown"] == 1 and body["already"] == 0
