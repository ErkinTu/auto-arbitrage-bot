"""Матрица доступа (задача 94): одна таблица правил для гейтов бэка и для `/auth/me`.

Проверяем, что гейт и то, что видит фронт, — одно и то же правило: возможность,
закрытая в `capabilities`, закрыта и на ручке, и наоборот.
"""

from __future__ import annotations

from datetime import timedelta

import pytest

from app.api.roles import require_capability
from app.core.config import get_settings
from app.services.access_matrix import CAPABILITIES, ROLES, can, capabilities_for, limit_of
from tests.test_site_roles import _login, _now, _user, env  # noqa: F401 — фикстура


def test_ranks_are_monotonic() -> None:
    """Что открыто младшей роли — открыто и старшей; лимит не становится строже."""
    for key in CAPABILITIES:
        allowed = [can(role, key) for role in ROLES]
        assert allowed == sorted(allowed), key
        limits = [limit_of(role, key) for role in ROLES if can(role, key)]
        numeric = [n for n in limits if n is not None]
        assert numeric == sorted(numeric), key
        # Раз стало «без лимита» — дальше тоже без лимита.
        if None in limits:
            assert all(n is None for n in limits[limits.index(None):]), key


def test_unknown_key_fails_loudly() -> None:
    with pytest.raises(KeyError):
        can("admin", "no.such.capability")
    with pytest.raises(KeyError):
        require_capability("no.such.capability")


def test_need_points_to_the_role_that_opens(monkeypatch) -> None:
    monkeypatch.setattr(get_settings(), "site_filter_preview_free_per_day", 7)
    guest = capabilities_for("guest")
    assert guest["push_filters.view"] == {"allowed": False, "need": "user", "limit": None, "period": None}
    user = capabilities_for("user")
    assert user["push_filters.preview"] == {"allowed": True, "need": None, "limit": 7, "period": "day"}
    assert user["push_filters.preview_samples"]["need"] == "subscriber"
    sub = capabilities_for("subscriber")
    assert sub["push_filters.preview"]["limit"] is None
    assert sub["push_filters.edit"]["limit"] == get_settings().bot_max_filters_per_user
    assert sub["estimate.levels_removed"]["need"] == "admin"
    assert all(cap["allowed"] for cap in capabilities_for("admin").values())


def test_me_capabilities_match_gates(env, monkeypatch) -> None:  # noqa: F811
    """Что /auth/me называет закрытым, ручка и правда не отдаёт — и наоборот."""
    from app.bot import db as bot_db

    # Фильтры бот читает своей сессией (не через dependency) — подменяем чтение.
    monkeypatch.setattr(bot_db, "list_filters", lambda tg: [])
    monkeypatch.setattr(bot_db, "filters_quota", lambda tg: bot_db.FiltersQuota(used=0, limit=5))
    monkeypatch.setattr(bot_db, "list_brands", lambda: [])
    client, Factory = env
    gated = {
        # vehicle-summary без данных: прошёл гейт — 404, не прошёл — 401/403.
        "analytics": "/api/v1/market/vehicle-summary?brand_id=1&model_id=1&year=2019",
        "push_filters.view": "/api/v1/me/filters",
    }

    def check(role: str) -> None:
        caps = client.get("/api/v1/auth/me").json()["capabilities"]
        for key, url in gated.items():
            code = client.get(url).status_code
            assert (code not in (401, 403)) == caps[key]["allowed"], (role, key, code)

    check("guest")
    _user(Factory, 300)
    _login(client, Factory, 300)
    check("user")
    _user(Factory, 301, subscription_expires_at=_now() + timedelta(days=5))
    me = _login(client, Factory, 301)
    assert me["capabilities"]["analytics"]["allowed"] and me["capabilities"]["deal_calculator"]["allowed"]
    check("subscriber")
