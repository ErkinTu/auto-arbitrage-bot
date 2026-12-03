"""Задача 87: вход по почте (код из письма), единый аккаунт с несколькими способами
входа, единые сессии — cookie сайта и токены приложения (access + refresh с ротацией),
свежесть прав админа."""

from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select, update
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.core.config import get_settings
from app.core.ratelimit import limiter
from app.db.base import Base
from app.db.session import get_session
from app.main import app
from app.models import AuthCode, BotUser, SiteSession, UserIdentity
from app.services import mailer, site_tg_login
from app.services.site_auth import open_site_session

EMAIL = "Ivan.Petrov@Example.com"
EMAIL_NORM = "ivan.petrov@example.com"


def _now() -> datetime:
    return datetime.now(timezone.utc)


@pytest.fixture()
def env(monkeypatch):
    from app import models as _models  # noqa: F401 — регистрирует таблицы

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
    yield TestClient(app, base_url="https://site.test"), Factory, sent
    app.dependency_overrides.clear()


def _code(mail: mailer.Mail) -> str:
    return re.match(r"(\d{6}) ", mail.subject).group(1)


def _link_token(mail: mailer.Mail) -> str:
    return re.search(r"/login/email\?t=([\w-]+)", mail.text).group(1)


def _start(client: TestClient, email: str = EMAIL, **kw):
    return client.post("/api/v1/auth/email/start", json={"email": email, **kw})


def _login_email(client, sent, email: str = EMAIL, *, client_kind: str = "web") -> dict:
    assert _start(client, email).status_code == 202
    res = client.post(
        "/api/v1/auth/email/verify", json={"email": email, "code": _code(sent[-1]), "client": client_kind}
    )
    assert res.status_code == 200, res.text
    return res.json()


def _tg_user(Factory, tg: int, **kw) -> int:
    with Factory() as s:
        user = BotUser(telegram_id=tg, username=f"u{tg}", **{"access_status": "revoked", **kw})
        s.add(user)
        s.commit()
        return user.id


def _login_tg(client: TestClient, Factory, tg: int) -> None:
    """Сессия сайта Telegram-аккаунта (как после входа кнопкой)."""
    with Factory() as s:
        user = s.scalar(select(BotUser).where(BotUser.telegram_id == tg))
        opened = open_site_session(s, user, user_agent=None, method="button")
    client.cookies.set("sk_session", opened.cookie_token)


def _rewind_codes(Factory, seconds: int) -> None:
    """Сдвинуть «время отправки» кодов назад — вместо ожидания паузы повтора."""
    with Factory() as s:
        for row in s.scalars(select(AuthCode)).all():
            row.created_at = row.created_at - timedelta(seconds=seconds)
        s.commit()


# --- вход по почте ----------------------------------------------------------------


def test_first_email_login_creates_account_without_telegram(env) -> None:
    client, Factory, sent = env
    started = _start(client)
    assert started.status_code == 202
    body = started.json()
    assert body["email"] == "i***@example.com" and body["resend_after"] == 60 and body["code_length"] == 6
    assert sent[-1].to == EMAIL_NORM and _code(sent[-1]) in sent[-1].text

    me = client.post("/api/v1/auth/email/verify", json={"email": EMAIL, "code": _code(sent[-1])})
    assert me.status_code == 200 and "sk_session=" in me.headers["set-cookie"]
    data = me.json()
    assert data["is_new"] is True and data["tokens"] is None and data["role"] == "user"
    assert data["user"]["telegram_id"] is None and data["user"]["email"] == EMAIL_NORM
    assert data["user"]["methods"] == ["email"]
    assert client.get("/api/v1/auth/me").json()["user"]["email"] == EMAIL_NORM
    with Factory() as s:
        user = s.get(BotUser, data["user"]["id"])
        assert user.is_active is False  # «чата нет»: бот и worker такому не пишут
        assert s.scalar(select(AuthCode.code_hash)) != _code(sent[-1])  # в базе только хэш


def test_second_login_same_account_and_code_is_single_use(env) -> None:
    client, Factory, sent = env
    first = _login_email(client, sent)
    _rewind_codes(Factory, 61)
    client.cookies.clear()
    second = _login_email(client, sent, email="  IVAN.petrov@example.com ")
    assert second["user"]["id"] == first["user"]["id"] and second["is_new"] is False
    again = client.post("/api/v1/auth/email/verify", json={"email": EMAIL, "code": _code(sent[-1])})
    assert again.status_code == 400 and again.json()["detail"]["code"] == "code_expired"


def test_unknown_and_known_address_get_same_answer(env) -> None:
    client, Factory, sent = env
    _login_email(client, sent)
    client.cookies.clear()
    known = _start(client, "ivan.petrov@example.com")  # повтор < 60 с у известного — 429, проверим чужой
    unknown = _start(client, "nobody@example.com")
    assert unknown.status_code == 202
    assert set(unknown.json()) == {"sent", "email", "expires_at", "resend_after", "code_length"}
    assert known.status_code == 429  # пауза повтора одинакова для любого адреса


def test_wrong_code_counts_attempts_then_burns(env) -> None:
    client, _, sent = env
    _start(client)
    good = _code(sent[-1])
    bad = "000000" if good != "000000" else "111111"
    for left in (4, 3, 2, 1):
        res = client.post("/api/v1/auth/email/verify", json={"email": EMAIL, "code": bad})
        assert res.status_code == 400
        assert res.json()["detail"] == {"code": "invalid_code", "message": "Неверный код.", "attempts_left": left}
    last = client.post("/api/v1/auth/email/verify", json={"email": EMAIL, "code": bad})
    assert last.json()["detail"]["code"] == "too_many_attempts"
    # Верный код после сгорания уже не работает.
    late = client.post("/api/v1/auth/email/verify", json={"email": EMAIL, "code": good})
    assert late.status_code == 400 and late.json()["detail"]["code"] == "code_expired"


def test_new_code_replaces_previous(env) -> None:
    client, Factory, sent = env
    _start(client)
    old = _code(sent[-1])
    _rewind_codes(Factory, 61)
    _start(client)
    new = _code(sent[-1])
    if old != new:
        res = client.post("/api/v1/auth/email/verify", json={"email": EMAIL, "code": old})
        assert res.status_code == 400
    assert client.post("/api/v1/auth/email/verify", json={"email": EMAIL, "code": new}).status_code == 200


def test_resend_pause_and_hourly_limit(env) -> None:
    client, Factory, sent = env
    assert _start(client).status_code == 202
    again = _start(client)
    assert again.status_code == 429 and again.json()["detail"]["code"] == "too_many_requests"
    assert 0 < int(again.headers["retry-after"]) <= 60
    for _ in range(4):
        _rewind_codes(Factory, 61)
        limiter.reset()  # барьер в памяти (минутный) — проверяем часовой потолок в базе
        assert _start(client).status_code == 202
    _rewind_codes(Factory, 61)
    limiter.reset()
    over = _start(client)  # шестое письмо за час
    assert over.status_code == 429 and int(over.headers["retry-after"]) > 60
    assert len(sent) == 5


def test_ip_limit_across_addresses(env, monkeypatch) -> None:
    client, Factory, sent = env
    monkeypatch.setattr(get_settings(), "email_ip_sends_per_hour", 3)
    for n in range(3):
        assert _start(client, f"user{n}@example.com").status_code == 202
    assert _start(client, "user9@example.com").status_code == 429


def test_invalid_email_and_disabled_mail(env, monkeypatch) -> None:
    client, _, _ = env
    bad = _start(client, "not-an-email")
    assert bad.status_code == 422 and bad.json()["detail"]["code"] == "invalid_email"
    monkeypatch.setattr(get_settings(), "mail_backend", "")
    off = _start(client)
    assert off.status_code == 503 and off.json()["detail"]["code"] == "email_disabled"


def test_magic_link_logs_in_once(env) -> None:
    client, _, sent = env
    _start(client)
    token = _link_token(sent[-1])
    first = client.post("/api/v1/auth/email/link", json={"token": token})
    assert first.status_code == 200 and first.json()["user"]["email"] == EMAIL_NORM
    second = client.post("/api/v1/auth/email/link", json={"token": token})
    assert second.status_code == 400 and second.json()["detail"]["code"] == "code_expired"
    # Код из того же письма тоже погашен.
    assert client.post("/api/v1/auth/email/verify", json={"email": EMAIL, "code": _code(sent[-1])}).status_code == 400


# --- токены приложения ---------------------------------------------------------------


def test_app_client_gets_tokens_and_uses_bearer(env) -> None:
    client, _, sent = env
    data = _login_email(client, sent, client_kind="app")
    tokens = data["tokens"]
    assert tokens["token_type"] == "Bearer" and tokens["access_token"] != tokens["refresh_token"]
    client.cookies.clear()
    me = client.get("/api/v1/auth/me", headers={"Authorization": f"Bearer {tokens['access_token']}"})
    assert me.status_code == 200 and me.json()["user"]["email"] == EMAIL_NORM
    # Refresh вместо access не принимается.
    wrong = client.get("/api/v1/auth/me", headers={"Authorization": f"Bearer {tokens['refresh_token']}"})
    assert wrong.status_code == 401 and wrong.json()["detail"]["code"] == "invalid_token"
    assert "Bearer" in wrong.headers["www-authenticate"]


def test_app_session_does_not_set_cookie(env) -> None:
    client, _, sent = env
    _start(client)
    res = client.post(
        "/api/v1/auth/email/verify", json={"email": EMAIL, "code": _code(sent[-1]), "client": "app"}
    )
    assert "set-cookie" not in res.headers and res.json()["tokens"]


def test_expired_access_then_refresh_rotates(env) -> None:
    client, Factory, sent = env
    tokens = _login_email(client, sent, client_kind="app")["tokens"]
    with Factory() as s:
        s.execute(update(SiteSession).values(access_expires_at=_now() - timedelta(seconds=1)))
        s.commit()
    expired = client.get("/api/v1/auth/me", headers={"Authorization": f"Bearer {tokens['access_token']}"})
    assert expired.status_code == 401 and expired.json()["detail"]["code"] == "token_expired"

    fresh = client.post("/api/v1/auth/refresh", json={"refresh_token": tokens["refresh_token"]})
    assert fresh.status_code == 200
    new = fresh.json()["tokens"]
    assert new["refresh_token"] != tokens["refresh_token"] and new["access_token"] != tokens["access_token"]
    ok = client.get("/api/v1/auth/me", headers={"Authorization": f"Bearer {new['access_token']}"})
    assert ok.status_code == 200 and ok.json()["role"] == "user"


def test_refresh_race_is_tolerated_but_reuse_kills_session(env) -> None:
    client, Factory, sent = env
    tokens = _login_email(client, sent, client_kind="app")["tokens"]
    new = client.post("/api/v1/auth/refresh", json={"refresh_token": tokens["refresh_token"]}).json()["tokens"]
    # Параллельный запрос с тем же старым refresh сразу после ротации — не кража.
    race = client.post("/api/v1/auth/refresh", json={"refresh_token": tokens["refresh_token"]})
    assert race.status_code == 401 and race.json()["detail"]["code"] == "refresh_rotated"
    assert client.get("/api/v1/auth/me", headers={"Authorization": f"Bearer {new['access_token']}"}).status_code == 200
    # Тот же старый refresh позже — его сохранил кто-то чужой: сессия закрыта целиком.
    with Factory() as s:
        s.execute(update(SiteSession).values(rotated_at=_now() - timedelta(minutes=5)))
        s.commit()
    reuse = client.post("/api/v1/auth/refresh", json={"refresh_token": tokens["refresh_token"]})
    assert reuse.json()["detail"]["code"] == "refresh_reused"
    gone = client.get("/api/v1/auth/me", headers={"Authorization": f"Bearer {new['access_token']}"})
    assert gone.status_code == 401
    assert client.post("/api/v1/auth/refresh", json={"refresh_token": new["refresh_token"]}).status_code == 401


def test_app_logout_with_bearer(env) -> None:
    client, _, sent = env
    tokens = _login_email(client, sent, client_kind="app")["tokens"]
    client.cookies.clear()
    out = client.post("/api/v1/auth/logout", headers={"Authorization": f"Bearer {tokens['access_token']}"})
    assert out.status_code == 204
    assert client.post("/api/v1/auth/refresh", json={"refresh_token": tokens["refresh_token"]}).status_code == 401


def test_web_and_app_device_limits_are_separate(env, monkeypatch) -> None:
    client, Factory, sent = env
    monkeypatch.setattr(get_settings(), "email_resend_seconds", 0)
    _login_email(client, sent)
    _login_email(client, sent)  # два браузера
    _login_email(client, sent, client_kind="app")  # приложение не выбивает браузер
    with Factory() as s:
        clients = sorted(s.scalars(select(SiteSession.client)).all())
    assert clients == ["app", "web", "web"]


# --- один аккаунт, несколько способов входа -----------------------------------------


def test_telegram_account_links_email_then_logs_in_by_email(env) -> None:
    client, Factory, sent = env
    uid = _tg_user(Factory, 100, subscription_expires_at=_now() + timedelta(days=5))
    _login_tg(client, Factory, 100)
    assert _start(client, purpose="link").status_code == 202
    linked = client.post(
        "/api/v1/auth/email/verify", json={"email": EMAIL, "code": _code(sent[-1]), "purpose": "link"}
    )
    assert linked.status_code == 200
    assert linked.json()["user"]["methods"] == ["telegram", "email"] and linked.json()["role"] == "subscriber"

    client.cookies.clear()
    _rewind_codes(Factory, 61)
    by_email = _login_email(client, sent)
    assert by_email["user"]["id"] == uid and by_email["user"]["telegram_id"] == 100
    assert by_email["role"] == "subscriber" and by_email["is_new"] is False


def test_link_requires_login(env) -> None:
    client, _, _ = env
    res = _start(client, purpose="link")
    assert res.status_code == 401 and res.json()["detail"]["code"] == "login_required"


def test_email_only_account_merges_into_telegram(env) -> None:
    """Сначала вошёл по почте, потом «Подключить Telegram»: пустой аккаунт сливается
    в Telegram-аккаунт (там подписка), почта переезжает, вход по почте — уже туда."""
    client, Factory, sent = env
    email_account = _login_email(client, sent)["user"]["id"]
    tg_uid = _tg_user(Factory, 200, trial_expires_at=_now() + timedelta(days=2))

    started = client.post("/api/v1/auth/tg/start", json={"link": True})
    assert started.status_code == 200
    nonce = site_tg_login.parse_nonce(started.json()["bot_url"].split("start=", 1)[1])
    with Factory() as s:
        prompt = site_tg_login.claim(s, nonce, 200)
    with Factory() as s:
        assert site_tg_login.answer(s, prompt.request_id, 200, started.json()["code"]) == "confirmed"
    done = client.post("/api/v1/auth/tg/poll", json={"poll_token": started.json()["poll_token"]})
    assert done.status_code == 200
    me = done.json()["me"]
    assert me["user"]["id"] == tg_uid and me["user"]["methods"] == ["telegram", "email"]
    assert me["role"] == "subscriber"
    with Factory() as s:
        assert s.get(BotUser, email_account) is None
        assert s.scalar(select(UserIdentity.user_id)) == tg_uid

    client.cookies.clear()
    _rewind_codes(Factory, 61)
    assert _login_email(client, sent)["user"]["id"] == tg_uid


def test_email_of_other_telegram_account_is_conflict(env) -> None:
    client, Factory, sent = env
    _tg_user(Factory, 300)
    _login_tg(client, Factory, 300)
    _start(client, purpose="link")
    client.post("/api/v1/auth/email/verify", json={"email": EMAIL, "code": _code(sent[-1]), "purpose": "link"})

    client.cookies.clear()
    _tg_user(Factory, 301)
    _login_tg(client, Factory, 301)
    _rewind_codes(Factory, 61)
    _start(client, purpose="link")
    res = client.post(
        "/api/v1/auth/email/verify", json={"email": EMAIL, "code": _code(sent[-1]), "purpose": "link"}
    )
    assert res.status_code == 409 and res.json()["detail"]["code"] == "account_conflict"


def test_cannot_unlink_last_method_but_can_unlink_email_with_telegram(env) -> None:
    client, Factory, sent = env
    _login_email(client, sent)
    last = client.delete("/api/v1/auth/email")
    assert last.status_code == 409 and last.json()["detail"]["code"] == "last_method"

    client.cookies.clear()
    _tg_user(Factory, 400)
    _login_tg(client, Factory, 400)
    _rewind_codes(Factory, 61)
    _start(client, "other@example.com", purpose="link")
    client.post(
        "/api/v1/auth/email/verify",
        json={"email": "other@example.com", "code": _code(sent[-1]), "purpose": "link"},
    )
    res = client.delete("/api/v1/auth/email")
    assert res.status_code == 200 and res.json()["user"]["methods"] == ["telegram"]


def test_push_filters_need_telegram(env) -> None:
    client, _, sent = env
    _login_email(client, sent)
    res = client.get("/api/v1/me/filters")
    assert res.status_code == 409 and res.json()["detail"]["code"] == "telegram_required"


# --- админ: права только со свежим входом ---------------------------------------------


def test_admin_rights_expire_but_session_stays(env) -> None:
    client, Factory, _ = env
    _tg_user(Factory, 500, is_superuser=True, subscription_expires_at=_now() + timedelta(days=3))
    _login_tg(client, Factory, 500)
    me = client.get("/api/v1/auth/me").json()
    assert me["role"] == "admin" and me["reauth_required"] is False

    with Factory() as s:
        s.execute(update(SiteSession).values(created_at=_now() - timedelta(hours=13)))
        s.commit()
    stale = client.get("/api/v1/auth/me").json()
    assert stale["role"] == "subscriber" and stale["reauth_required"] is True
