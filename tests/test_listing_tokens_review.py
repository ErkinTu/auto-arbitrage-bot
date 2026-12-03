"""Ревью токенов объявлений 03.12.2026: пустые переменные окружения, обязательный ключ
на проде, лимиты IPv6 по /64, только ASCII-цифры в ссылках, токен в админке."""

from __future__ import annotations

from datetime import date

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from app.core.config import Settings
from app.core.ratelimit import Policy, TokenBucketLimiter, client_ip, ip_key
from app.db.session import get_session
from app.main import app
from app.schemas import AdminListingDetail, AdminListingPage
from app.services import admin_listings, public_ids
from app.services.public_ids import encode
from tests.test_public_feed import _listing, db  # noqa: F401  (фикстура db)

# --- пустые переменные окружения ------------------------------------------------------


def test_empty_legacy_refs_until_from_env_is_none(monkeypatch) -> None:
    monkeypatch.setenv("LEGACY_REFS_UNTIL", "")
    assert Settings(_env_file=None).legacy_refs_until is None
    monkeypatch.setenv("LEGACY_REFS_UNTIL", "  ")
    assert Settings(_env_file=None).legacy_refs_until is None
    monkeypatch.setenv("LEGACY_REFS_UNTIL", "2027-01-05")
    assert Settings(_env_file=None).legacy_refs_until == date(2027, 1, 5)


def test_empty_numeric_env_falls_back_to_default(monkeypatch) -> None:
    monkeypatch.setenv("SMTP_PORT", "")
    monkeypatch.setenv("NUMERIC_LINK_DAILY_LIMIT", "")
    monkeypatch.setenv("PUBLIC_DEAL_THRESHOLD_PERCENT", "")
    monkeypatch.setenv("RATE_LIMIT_ENABLED", "")
    settings = Settings(_env_file=None)
    assert settings.smtp_port == 587
    assert settings.numeric_link_daily_limit == 30
    assert settings.public_deal_threshold_percent == 5.0
    assert settings.rate_limit_enabled is Settings.model_fields["rate_limit_enabled"].default


def test_empty_string_fields_stay_empty(monkeypatch) -> None:
    monkeypatch.setenv("ALLOWED_BRANDS", "")
    assert Settings(_env_file=None).allowed_brands == ""


# --- LISTING_TOKEN_KEY на боевом окружении --------------------------------------------


@pytest.mark.parametrize(
    "env",
    [
        {"site_url": "https://skupka.63-182-28-250.sslip.io"},
        {"public_base_url": "https://63-182-28-250.sslip.io"},
        {"admin_panel_url": "https://admin.63-182-28-250.sslip.io"},
    ],
)
def test_production_requires_listing_token_key(env) -> None:
    for key in ("", "short-key", " " * 20):
        with pytest.raises(ValidationError, match="LISTING_TOKEN_KEY"):
            Settings(_env_file=None, listing_token_key=key, **env)
    settings = Settings(_env_file=None, listing_token_key="x" * 16, **env)
    assert settings.is_production


@pytest.mark.parametrize(
    "url",
    ["", "http://localhost:3000", "https://localhost", "https://127.0.0.1:8443", "http://skupka.example.kg",
     "https://pay.example", "https://site.test", "https://example.com"],
)
def test_dev_environment_allows_empty_key(url) -> None:
    settings = Settings(_env_file=None, site_url=url, listing_token_key="")
    assert not settings.is_production


def test_production_key_check_fires_from_env(monkeypatch) -> None:
    monkeypatch.setenv("SITE_URL", "https://skupka.63-182-28-250.sslip.io")
    monkeypatch.setenv("LISTING_TOKEN_KEY", "")
    with pytest.raises(ValidationError):
        Settings(_env_file=None)


# --- лимиты: IPv6 по подсети /64 ------------------------------------------------------


def test_ip_key_ipv6_is_slash64_ipv4_unchanged() -> None:
    assert ip_key("203.0.113.7") == "203.0.113.7"
    assert ip_key("2001:db8:1:2:aaaa:bbbb:cccc:dddd") == "2001:db8:1:2::/64"
    assert ip_key("2001:db8:1:2::1") == ip_key("2001:db8:1:2:ffff::9")
    assert ip_key("2001:db8:1:3::1") != ip_key("2001:db8:1:2::1")
    assert ip_key("::ffff:203.0.113.7") == "203.0.113.7"
    assert ip_key("testclient") == "testclient"
    assert ip_key(None) == "unknown"
    assert client_ip({"client": ("2001:db8:1:2::5", 443)}) == "2001:db8:1:2::/64"
    assert client_ip({"client": ("198.51.100.1", 443)}) == "198.51.100.1"
    assert client_ip({}) == "unknown"


def test_ipv6_neighbours_share_one_bucket() -> None:
    limiter = TokenBucketLimiter()
    policy = Policy("t", 0, 2)
    for host in ("2001:db8:1:2::1", "2001:db8:1:2::2"):
        assert limiter.hit(policy, client_ip({"client": (host, 1)})).allowed
    assert not limiter.hit(policy, client_ip({"client": ("2001:db8:1:2::3", 1)})).allowed
    assert limiter.hit(policy, client_ip({"client": ("2001:db8:1:9::3", 1)})).allowed


# --- только ASCII-цифры ---------------------------------------------------------------


def test_unicode_digits_are_not_numbers() -> None:
    for text in ("²", "①", "٣", "١٢٣", "１２", "12²"):
        assert not public_ids.is_ascii_digits(text)
        assert public_ids.parse_number(text) is None
    assert public_ids.is_ascii_digits("0123") and public_ids.parse_number("42") == 42
    assert public_ids.parse_number("0") is None and public_ids.parse_number(str(2**31)) is None


@pytest.fixture()
def http(db):  # noqa: F811
    Factory, ids = db

    def _dep():
        with Factory() as session:
            yield session

    app.dependency_overrides[get_session] = _dep
    yield TestClient(app), Factory, ids
    app.dependency_overrides.clear()


def test_unicode_digit_refs_are_404_not_500(http, monkeypatch) -> None:
    from app.core.config import get_settings

    client, Factory, ids = http
    with Factory() as s:
        _listing(s, ids)
    # Окно старых ссылок открыто — иначе числа отбивались бы и без разбора.
    monkeypatch.setattr(get_settings(), "legacy_refs_until", date(2100, 1, 1))
    for ref in ("²", "①", "٣", "1²"):
        assert client.get(f"/api/v1/public/listings/{ref}").status_code == 404
    with Factory() as s:
        assert public_ids.resolve_many(s, ["²", "٣", "١٢٣٤٥٦"]) == [None, None, None]


# --- админка: токен в ответе и поиск по ссылке ----------------------------------------


def test_admin_listing_has_token_and_q_finds_by_link(db) -> None:  # noqa: F811
    Factory, ids = db
    with Factory() as s:
        target = _listing(s, ids, title="Toyota Camry")
        _listing(s, ids, title="Toyota Camry")
        token = encode(target.id)

        page = admin_listings.list_listings(s, state=None)
        AdminListingPage.model_validate(page)
        assert all(item["token"] == encode(item["id"]) for item in page["items"])

        for q in (token, f"https://skupka.63-182-28-250.sslip.io/car/{token}",
                  f"https://skupka.63-182-28-250.sslip.io/car/{token}?utm=1#top", f"/car/{token}/"):
            found = admin_listings.list_listings(s, state=None, query=q)
            assert [item["id"] for item in found["items"]] == [target.id], q
        # Обычный текстовый поиск работает как раньше.
        assert admin_listings.list_listings(s, state=None, query="Camry")["total"] == 2

        detail = admin_listings.get_listing(s, target.id)
        assert detail["token"] == token
        assert AdminListingDetail.model_validate(detail).token == token


def test_admin_query_parser() -> None:
    assert admin_listings.listing_id_from_query(encode(77)) == 77
    assert admin_listings.listing_id_from_query(f"http://localhost:3000/car/{encode(77)}") == 77
    assert admin_listings.listing_id_from_query("Camry") is None
    assert admin_listings.listing_id_from_query("/car/zzzzzzzzzzz") is None
