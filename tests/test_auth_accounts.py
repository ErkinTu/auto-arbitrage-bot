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


def _bad(*codes: str) -> str:
    return next(c for c in ("000000", "111111", "222222", "333333") if c not in codes)


def _verify(client, code: str, email: str = EMAIL, **kw):
    return client.post("/api/v1/auth/email/verify", json={"email": email, "code": code, **kw})


def test_last_three_codes_stay_valid_and_login_burns_all(env) -> None:
    client, Factory, sent = env
    codes = []
    for _ in range(4):
        _start(client)
        codes.append(_code(sent[-1]))
        _rewind_codes(Factory, 61)
    with Factory() as s:
        active = s.scalars(select(AuthCode).where(AuthCode.consumed_at.is_(None))).all()
    assert len(active) == 3  # самый старый вытеснен
    res = _verify(client, codes[1])  # не последний, но среди трёх действующих
    assert res.status_code == 200, res.text
    client.cookies.clear()
    for code in (codes[2], codes[3]):
        assert _verify(client, code).json()["detail"]["code"] == "code_expired"


def test_attempts_window_is_shared_by_active_codes(env) -> None:
    """Два действующих кода не дают 10 попыток: окно одно на адрес."""
    client, Factory, sent = env
    _start(client)
    first = _code(sent[-1])
    _rewind_codes(Factory, 61)
    _start(client)
    second = _code(sent[-1])
    bad = _bad(first, second)
    lefts = [_verify(client, bad).json()["detail"].get("attempts_left") for _ in range(5)]
    assert lefts == [4, 3, 2, 1, 0]
    for code in (first, second):  # исчерпание гасит все коды окна
        assert _verify(client, code).json()["detail"]["code"] == "code_expired"


def test_new_code_after_wrong_attempts_opens_fresh_window(env) -> None:
    """Чужие неверные попытки не запирают владельца: новый код — новое окно, а
    перебиравшиеся коды гаснут."""
    client, Factory, sent = env
    _start(client)
    old = _code(sent[-1])
    _rewind_codes(Factory, 61)
    for _ in range(3):
        _verify(client, _bad(old))
    _start(client)
    new = _code(sent[-1])
    assert _verify(client, _bad(old, new)).json()["detail"]["attempts_left"] == 4
    if old != new:
        assert _verify(client, old).status_code == 400
    assert _verify(client, new).status_code == 200


def test_attempt_is_counted_before_compare(env) -> None:
    """Счётчик — условный UPDATE до сравнения: окно, исчерпанное параллельными
    запросами, не пропустит даже верный код (лишняя догадка не проходит)."""
    client, Factory, sent = env
    _start(client)
    good = _code(sent[-1])
    with Factory() as s:  # «параллельные» запросы уже израсходовали все попытки
        s.execute(update(AuthCode).values(attempts=get_settings().email_code_max_attempts))
        s.commit()
    res = _verify(client, good)
    assert res.status_code == 400 and res.json()["detail"]["code"] == "too_many_attempts"
    with Factory() as s:
        assert s.scalar(select(AuthCode.consumed_at)) is not None  # окно погашено


def test_code_and_ip_hashes_are_keyed(env, monkeypatch) -> None:
    import hashlib

    from app.services import email_login

    client, Factory, sent = env
    _start(client)
    code = _code(sent[-1])
    with Factory() as s:
        row = s.scalar(select(AuthCode))
    assert row.code_hash != hashlib.sha256(f"{EMAIL_NORM}:{code}".encode()).hexdigest()
    assert row.ip_hash != hashlib.sha256(b"ip:testclient").hexdigest()
    assert row.code_hash == email_login._code_hash(EMAIL_NORM, code)
    # Ключ выведен из серверного секрета: другой секрет — другой хэш.
    monkeypatch.setattr(get_settings(), "listing_token_key", "another-secret")
    assert email_login._code_hash(EMAIL_NORM, code) != row.code_hash


def test_resend_pause_and_pair_daily_limit(env) -> None:
    client, Factory, sent = env
    assert _start(client).status_code == 202
    again = _start(client)
    assert again.status_code == 429 and again.json()["detail"]["code"] == "too_many_requests"
    assert 0 < int(again.headers["retry-after"]) <= 60
    for _ in range(4):
        _rewind_codes(Factory, 61)
        limiter.reset()  # барьер в памяти (минутный) — проверяем потолок пары в базе
        assert _start(client).status_code == 202
    _rewind_codes(Factory, 61)
    limiter.reset()
    over = _start(client)  # шестое письмо с того же IP на тот же адрес за сутки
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


def _refresh(client, token: str):
    return client.post("/api/v1/auth/refresh", json={"refresh_token": token})


def _bearer(client, tokens: dict):
    return client.get("/api/v1/auth/me", headers={"Authorization": f"Bearer {tokens['access_token']}"})


def test_refresh_format_is_session_id_dot_secret(env) -> None:
    client, Factory, sent = env
    tokens = _login_email(client, sent, client_kind="app")["tokens"]
    sid, _, secret = tokens["refresh_token"].partition(".")
    with Factory() as s:
        assert s.scalar(select(SiteSession.id)) == int(sid) and secret
    # Старый формат (без точки) — вход заново, сессию не трогаем.
    old = _refresh(client, secret)
    assert old.status_code == 401 and old.json()["detail"]["code"] == "invalid_token"
    assert _refresh(client, f"x{sid}.{secret}").json()["detail"]["code"] == "invalid_token"
    assert _bearer(client, tokens).status_code == 200


def test_refresh_concurrent_rotation_loses_gracefully(env) -> None:
    """Гонка: оба запроса прочли сессию до ротации — второй UPDATE не находит строку
    с прежним секретом и получает `refresh_rotated`, сессия жива."""
    from app.services.site_auth import TokenError, refresh_app_tokens

    client, Factory, sent = env
    tokens = _login_email(client, sent, client_kind="app")["tokens"]
    sid = int(tokens["refresh_token"].split(".")[0])
    with Factory() as slow:
        stale = slow.get(SiteSession, sid)  # второй запрос уже прочёл строку (ещё старую)
        with Factory() as fast:
            new, _ = refresh_app_tokens(fast, tokens["refresh_token"])
        with pytest.raises(TokenError) as err:
            refresh_app_tokens(slow, tokens["refresh_token"])
        assert stale is not None  # держим ссылку: иначе карта сессии перечитает строку
    assert err.value.code == "refresh_rotated"
    assert _refresh(client, new.refresh_token).status_code == 200


def test_refresh_lost_response_is_retried_with_previous(env) -> None:
    """Ответ ротации потерялся (новым поколением не пользовались) — прошлый refresh
    ещё раз даёт пару; потерянная пара после этого недействительна."""
    client, _, sent = env
    tokens = _login_email(client, sent, client_kind="app")["tokens"]
    lost = _refresh(client, tokens["refresh_token"]).json()["tokens"]  # ответ «не дошёл»
    retry = _refresh(client, tokens["refresh_token"])
    assert retry.status_code == 200
    got = retry.json()["tokens"]
    assert got["refresh_token"] != lost["refresh_token"]
    assert _bearer(client, got).status_code == 200
    assert _refresh(client, got["refresh_token"]).status_code == 200


def test_refresh_reuse_after_new_generation_used_kills_session(env) -> None:
    client, _, sent = env
    tokens = _login_email(client, sent, client_kind="app")["tokens"]
    new = _refresh(client, tokens["refresh_token"]).json()["tokens"]
    assert _bearer(client, new).status_code == 200  # новое поколение в ходу
    reuse = _refresh(client, tokens["refresh_token"])  # копия старого у кого-то ещё
    assert reuse.status_code == 401 and reuse.json()["detail"]["code"] == "refresh_reused"
    assert _bearer(client, new).status_code == 401
    assert _refresh(client, new["refresh_token"]).status_code == 401


def test_refresh_previous_after_next_refresh_kills_session(env) -> None:
    """«Использовано» — ещё и следующим refresh: T0 → T1 → T2, потом T0 — кража."""
    client, _, sent = env
    t0 = _login_email(client, sent, client_kind="app")["tokens"]
    t1 = _refresh(client, t0["refresh_token"]).json()["tokens"]
    t2 = _refresh(client, t1["refresh_token"]).json()["tokens"]
    assert _refresh(client, t0["refresh_token"]).json()["detail"]["code"] == "refresh_reused"
    assert _refresh(client, t2["refresh_token"]).status_code == 401


def test_refresh_unknown_secret_for_live_session_kills_it(env) -> None:
    client, _, sent = env
    tokens = _login_email(client, sent, client_kind="app")["tokens"]
    sid = tokens["refresh_token"].split(".")[0]
    forged = _refresh(client, f"{sid}.forged-secret")
    assert forged.status_code == 401 and forged.json()["detail"]["code"] == "refresh_reused"
    assert _refresh(client, tokens["refresh_token"]).status_code == 401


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


# --- лимиты писем: пара (адрес, IP), адрес, отдельные счётчики link -----------------


def _svc_start(Factory, email: str, ip: str, **kw):
    from app.services import email_login

    with Factory() as s:
        return email_login.start(s, email, ip=ip, **kw)


def test_pair_limit_does_not_lock_owner_out(env, monkeypatch) -> None:
    """Чужой IP выбрал свой лимит на адрес — владелец со своего IP всё ещё получает код."""
    from app.services import email_login

    _, Factory, _ = env
    monkeypatch.setattr(get_settings(), "email_resend_seconds", 0)
    for _ in range(5):
        _svc_start(Factory, EMAIL, "10.0.0.1")
    with pytest.raises(email_login.EmailLoginError) as err:
        _svc_start(Factory, EMAIL, "10.0.0.1")
    assert err.value.code == "too_many_requests" and err.value.retry_after > 60
    assert _svc_start(Factory, EMAIL, "10.0.0.2").email == EMAIL_NORM


def test_address_daily_cap_across_ips(env, monkeypatch) -> None:
    from app.services import email_login

    _, Factory, _ = env
    monkeypatch.setattr(get_settings(), "email_resend_seconds", 0)
    monkeypatch.setattr(get_settings(), "email_sends_per_day", 3)
    for n in range(3):
        _svc_start(Factory, EMAIL, f"10.0.1.{n}")
    with pytest.raises(email_login.EmailLoginError):
        _svc_start(Factory, EMAIL, "10.0.1.9")


def test_link_counters_are_separate_from_login(env) -> None:
    client, Factory, sent = env
    _tg_user(Factory, 700)
    _login_tg(client, Factory, 700)
    assert _start(client).status_code == 202  # код входа на этот адрес
    linked = _start(client, purpose="link")  # сразу же — пауза повтора у link своя
    assert linked.status_code == 202
    res = _verify(client, _code(sent[-1]), purpose="link")
    assert res.status_code == 200 and res.json()["user"]["methods"] == ["telegram", "email"]


# --- привязка Telegram: одна почта на аккаунт, Telegram админа ------------------------


def _tg_link(client, Factory, tg: int):
    started = client.post("/api/v1/auth/tg/start", json={"link": True}).json()
    nonce = site_tg_login.parse_nonce(started["bot_url"].split("start=", 1)[1])
    with Factory() as s:
        prompt = site_tg_login.claim(s, nonce, tg)
    if isinstance(prompt, str):
        return prompt, client.post("/api/v1/auth/tg/poll", json={"poll_token": started["poll_token"]})
    with Factory() as s:
        site_tg_login.answer(s, prompt.request_id, tg, started["code"])
    return prompt, client.post("/api/v1/auth/tg/poll", json={"poll_token": started["poll_token"]})


def test_link_telegram_refused_when_telegram_has_its_own_email(env) -> None:
    client, Factory, sent = env
    uid = _tg_user(Factory, 800)
    with Factory() as s:
        s.add(UserIdentity(user_id=uid, kind="email", value="old@example.com", verified_at=_now()))
        s.commit()
    email_account = _login_email(client, sent)["user"]["id"]
    prompt, res = _tg_link(client, Factory, 800)
    assert prompt.is_link and prompt.link_email == "i***@example.com"
    assert res.status_code == 409
    detail = res.json()["detail"]
    assert detail["code"] == "email_already_linked" and "o***@example.com" in detail["message"]
    with Factory() as s:  # ничего не слилось: у каждого аккаунта своя почта
        assert s.get(BotUser, email_account) is not None
        emails = {row.user_id: row.value for row in s.scalars(select(UserIdentity)).all()}
    assert emails == {uid: "old@example.com", email_account: EMAIL_NORM}


def test_admin_telegram_cannot_be_linked(env) -> None:
    client, Factory, sent = env
    _tg_user(Factory, 801, is_superuser=True)
    _login_email(client, sent)
    prompt, res = _tg_link(client, Factory, 801)
    assert prompt == "admin_link"
    assert res.status_code == 409 and res.json()["detail"]["code"] == "admin_link_forbidden"


def test_one_email_per_account_enforced_by_db(env) -> None:
    from sqlalchemy.exc import IntegrityError

    _, Factory, _ = env
    uid = _tg_user(Factory, 802)
    with Factory() as s:
        s.add(UserIdentity(user_id=uid, kind="email", value="a@example.com", verified_at=_now()))
        s.add(UserIdentity(user_id=uid, kind="email", value="b@example.com", verified_at=_now()))
        with pytest.raises(IntegrityError):
            s.commit()


def test_attach_email_owned_by_bare_account_replaces_own_email(env) -> None:
    """У Telegram-аккаунта была почта A, он подтверждает почту B «пустого» аккаунта:
    слияние не даёт двух почт (прежняя удаляется до переноса)."""
    client, Factory, sent = env
    bare = _login_email(client, sent, email="b@example.com")["user"]["id"]
    client.cookies.clear()
    uid = _tg_user(Factory, 803)
    with Factory() as s:
        s.add(UserIdentity(user_id=uid, kind="email", value="a@example.com", verified_at=_now()))
        s.commit()
    _login_tg(client, Factory, 803)
    _rewind_codes(Factory, 61)
    _start(client, "b@example.com", purpose="link")
    res = _verify(client, _code(sent[-1]), email="b@example.com", purpose="link")
    assert res.status_code == 200 and res.json()["user"]["email"] == "b@example.com"
    with Factory() as s:
        assert s.get(BotUser, bare) is None
        assert s.scalars(select(UserIdentity.value).where(UserIdentity.user_id == uid)).all() == ["b@example.com"]


# --- нормализация почты, письмо, аккаунт без Telegram, админка ------------------------


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("  Ivan.Petrov@Example.COM ", "ivan.petrov@example.com"),
        ("a+tag@gmail.com", "a+tag@gmail.com"),
        ("user@пример.рф", "user@xn--e1afmkfd.xn--p1ai"),
        ("a@example.com.", "a@example.com"),
        ("a,b@example.com", None),
        ("a;b@example.com", None),
        ("<a>@example.com", None),
        ('"a"@example.com', None),
        ("a(b)@example.com", None),
        ("a b@example.com", None),
        ("a..b@example.com", None),
        ("a@b@example.com", None),
        ("a@localhost", None),
        ("a@-bad.com", None),
    ],
)
def test_normalize_email(raw, expected) -> None:
    from app.services.accounts import normalize_email

    assert normalize_email(raw) == expected


def test_smtp_recipient_is_explicit(monkeypatch) -> None:
    import smtplib

    from app.services import mailer as real_mailer

    calls = []

    class FakeSMTP:
        def __init__(self, *a, **kw) -> None:
            pass

        def __enter__(self):
            return self

        def __exit__(self, *exc) -> None:
            return None

        def starttls(self, **kw) -> None:
            pass

        def login(self, *a) -> None:
            pass

        def send_message(self, msg, from_addr=None, to_addrs=None) -> None:
            calls.append(to_addrs)

    settings = get_settings()
    for key, value in {"mail_backend": "smtp", "smtp_host": "smtp.test", "mail_from": "S <no-reply@site.test>",
                       "smtp_username": ""}.items():
        monkeypatch.setattr(settings, key, value)
    monkeypatch.setattr(smtplib, "SMTP", FakeSMTP)
    assert real_mailer.send(real_mailer.Mail(to="a@example.com", subject="s", text="t"))
    assert calls == [["a@example.com"]]


def test_email_only_account_stays_inactive_on_paid_access_trial_lifetime(env) -> None:
    from app.services.plans import ORIGIN_PAYMENT
    from app.services.lifetime import grant_lifetime_access
    from app.services.subscription import extend_paid_access
    from app.services.trial import start_trial

    client, Factory, sent = env
    uid = _login_email(client, sent)["user"]["id"]
    with Factory() as s:
        user = s.get(BotUser, uid)
        extend_paid_access(s, user, 7, tier="full", origin=ORIGIN_PAYMENT)
        start_trial(s, user, days=3)
        grant_lifetime_access(s, user)
        s.commit()
        assert user.is_active is False  # «чата нет» — бот и worker такому не пишут
        tg = BotUser(telegram_id=900, is_active=False)
        s.add(tg)
        s.flush()
        extend_paid_access(s, tg, 7, tier="full", origin=ORIGIN_PAYMENT)
        assert tg.is_active is True


def test_admin_me_accepts_account_without_telegram() -> None:
    from app.schemas import AdminMe

    me = AdminMe(telegram_id=None, username=None, first_name=None, session_expires_at=_now())
    assert me.telegram_id is None
