"""Роли сайта как зависимости FastAPI.

Гейт объявляется на РОУТЕРЕ (`dependencies=[Depends(require_subscriber)]`), а не
на ручке — тогда новую ручку нельзя завести незащищённой (тот же приём, что у
`admin/deps.py`). Отказ: 401 — не вошёл, 403 — вошёл, но роли мало. Фронт по
коду понимает, что показать: «войдите через бота» или «нужна подписка».
"""

from __future__ import annotations

from functools import cache

from fastapi import Cookie, Depends, Header, HTTPException, status
from sqlalchemy.orm import Session

from app.db.session import get_session
from app.services.access_matrix import CAPABILITIES, can
from app.services.site_auth import (
    SESSION_COOKIE,
    TokenError,
    Viewer,
    resolve_bearer,
    resolve_viewer,
    role_at_least,
)

_TOKEN_MESSAGES = {
    "token_expired": "Токен истёк — обновите его (POST /auth/refresh)",
    "session_expired": "Сессия закончилась — войдите заново",
}


def bearer_token(authorization: str | None) -> str | None:
    if not authorization:
        return None
    scheme, _, token = authorization.partition(" ")
    if scheme.lower() != "bearer":
        return None
    return token.strip() or None


def current_viewer(
    sk_session: str | None = Cookie(default=None, alias=SESSION_COOKIE),
    authorization: str | None = Header(default=None),
    session: Session = Depends(get_session),
) -> Viewer:
    """Кто смотрит: приложение — `Authorization: Bearer <access>`, сайт — cookie.

    Без того и другого — гость (не ошибка). Присланный, но непринятый Bearer — 401
    с `code` (`token_expired` → приложение обновляет токен, остальное → вход): иначе
    приложение молча показывало бы гостевой экран вошедшему человеку.
    """
    token = bearer_token(authorization)
    if token is not None:
        try:
            return resolve_bearer(session, token)
        except TokenError as exc:
            raise HTTPException(
                status.HTTP_401_UNAUTHORIZED,
                {"code": exc.code, "message": _TOKEN_MESSAGES.get(exc.code, "Нужен новый вход")},
                headers={"WWW-Authenticate": f'Bearer error="invalid_token", error_description="{exc.code}"'},
            ) from exc
    return resolve_viewer(session, sk_session)


def _require(minimum: str):
    def dependency(viewer: Viewer = Depends(current_viewer)) -> Viewer:
        if role_at_least(viewer.role, minimum):
            return viewer
        if viewer.role == "guest":
            raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Войдите в аккаунт")
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Доступно с подпиской")

    dependency.__name__ = f"require_{minimum}"
    return dependency


require_user = _require("user")
require_subscriber = _require("subscriber")
require_admin = _require("admin")


@cache
def require_capability(key: str):
    """Гейт по матрице доступа (`services/access_matrix.py`) — для новых ручек
    предпочтительнее голой роли: правило живёт в одной таблице с тем, что видит фронт.
    Один объект на ключ (`cache`) — иначе `dependency_overrides` в тестах не сработает."""
    minimum = CAPABILITIES[key].minimum  # опечатка в ключе — ошибка при импорте, не при запросе

    def dependency(viewer: Viewer = Depends(current_viewer)) -> Viewer:
        if can(viewer.role, key):
            return viewer
        if viewer.role == "guest":
            raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Войдите в аккаунт")
        if minimum == "admin":
            raise HTTPException(status.HTTP_403_FORBIDDEN, "Только для администраторов")
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Доступно с подпиской")

    dependency.__name__ = f"require_{key.replace('.', '_')}"
    return dependency
