"""Матрица доступа: «возможность × роль → разрешено / лимит» (задача 94, 27.11.2026).

Одна таблица вместо проверок `role_at_least(...)`, разбросанных по ручкам. Её же
отдаёт `/auth/me` в поле `capabilities`: сайт и приложение рисуют замок или лимит
по ней, а не по своей копии правил (раньше фронт держал «подписчику — графики»
отдельно, и правила расходились при каждой правке).

Правила:
- `minimum` — с какой роли возможность открыта; ниже — закрыта, и ответ говорит,
  какая роль нужна (`need`): фронт по нему выбирает «Войти» или «Оформить подписку».
- `limits` — числа по ролям (`None` = без ограничения). Сами числа — из настроек,
  чтобы владелец менял их через `.env`, а не релизом.
- Гейт на бэке обязателен (`api/roles.py::require_capability`): спрятанная на
  фронте кнопка данные не защищает. Матрица — единственный источник обоих.

Новую возможность добавляем сюда и в `docs/api/ACCESS_MATRIX.md` (там же — как фронт читает `capabilities`).
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Literal

from app.core.config import get_settings
from app.services.site_auth import Role, role_at_least

Period = Literal["day", "total"]
ROLES: tuple[Role, ...] = ("guest", "user", "subscriber", "admin")


@dataclass(frozen=True)
class Capability:
    key: str
    title: str
    minimum: Role
    # Лимит по ролям; функция — чтобы читать настройки в момент запроса (тесты, .env).
    limits: Callable[[], dict[Role, int | None]] | None = None
    period: Period | None = None
    note: str = field(default="", compare=False)


def _filters_limit() -> dict[Role, int | None]:
    n = get_settings().bot_max_filters_per_user
    return {"user": n, "subscriber": n, "admin": n}


def _favorites_limit() -> dict[Role, int | None]:
    s = get_settings()
    return {"user": s.site_favorites_user_limit, "subscriber": s.site_favorites_subscriber_limit,
            "admin": s.site_favorites_subscriber_limit}


def _preview_limit() -> dict[Role, int | None]:
    return {"user": get_settings().site_filter_preview_free_per_day, "subscriber": None, "admin": None}


_CAPABILITIES: tuple[Capability, ...] = (
    # --- открыто всем (решение владельца 09.11: оценка рынка — всем) ---
    Capability("feed", "Лента, «Лучшее», каталог", "guest"),
    Capability("listing.market", "Оценка рынка в карточке и на странице авто", "guest"),
    Capability("estimate", "«Оценить авто»: цена и диапазон", "guest"),
    # --- вошёл ---
    Capability(
        "favorites",
        "Избранное в аккаунте (на всех устройствах)",
        "user",
        limits=_favorites_limit,
        period="total",
        note="гость — в браузере, до 50",
    ),
    Capability("push_filters.view", "Мои фильтры уведомлений: просмотр и удаление", "user"),
    Capability(
        "push_filters.preview",
        "Превью фильтра «за 7 дней»",
        "user",
        limits=_preview_limit,
        period="day",
        note="без подписки — только цифры, без машин",
    ),
    # --- подписка ---
    Capability("push_filters.edit", "Создание и правка фильтров", "subscriber", limits=_filters_limit, period="total"),
    Capability("push_filters.preview_samples", "Машины в превью фильтра", "subscriber"),
    Capability("listing.price_history", "График истории цены", "subscriber"),
    Capability("estimate.levels", "Уровни точности оценки (1–2)", "subscriber"),
    Capability("deal_calculator", "Калькулятор сделки", "subscriber"),
    Capability("analytics", "Аналитика: рынок, дашборд, тренды", "subscriber"),
    # --- админ ---
    Capability("estimate.levels_removed", "Уровень оценки 3 (со снятыми с продажи)", "admin"),
    Capability("admin", "Раздел администратора", "admin"),
)

CAPABILITIES: dict[str, Capability] = {cap.key: cap for cap in _CAPABILITIES}
if len(CAPABILITIES) != len(_CAPABILITIES):  # pragma: no cover — ошибка в таблице
    raise RuntimeError("Повтор ключа в матрице доступа")


def can(role: str, key: str) -> bool:
    """Открыта ли возможность роли. Незнакомый ключ — ошибка, а не тихий отказ."""
    return role_at_least(role, CAPABILITIES[key].minimum)


def limit_of(role: str, key: str) -> int | None:
    """Лимит возможности для роли; `None` — без ограничения (или закрыто — см. `can`)."""
    cap = CAPABILITIES[key]
    if cap.limits is None or not can(role, key):
        return None
    return cap.limits().get(role)  # type: ignore[arg-type]


def capabilities_for(role: str) -> dict[str, dict]:
    """Для `/auth/me`: по каждой возможности — открыта ли, какая роль нужна, лимит."""
    out: dict[str, dict] = {}
    for cap in _CAPABILITIES:
        allowed = can(role, cap.key)
        out[cap.key] = {
            "allowed": allowed,
            "need": None if allowed else cap.minimum,
            "limit": limit_of(role, cap.key),
            "period": cap.period if allowed and cap.limits is not None else None,
        }
    return out

