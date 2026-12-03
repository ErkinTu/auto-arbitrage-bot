"""Вход в аккаунт (сайт и приложение): Telegram, код из письма, токены, устройства.

Все способы входа отвечают одинаково — `AuthResult` (`SiteMe` + `tokens` + `is_new`):
  client="web" — сессия в httpOnly-cookie `sk_session`, `tokens` = null;
  client="app" — `tokens` (access 15 мин в `Authorization: Bearer`, refresh 15 дней
                 для `POST /auth/refresh`), cookie не ставится.
Схема сессий и сроки — `services/site_auth.py`; аккаунт и способы входа —
`services/accounts.py`; коды из письма — `services/email_login.py`.
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone

from fastapi import APIRouter, BackgroundTasks, Body, Depends, Header, HTTPException, Request, Response, status
from sqlalchemy.orm import Session

from app.api.roles import bearer_token, current_viewer
from app.core.config import get_settings
from app.core.ratelimit import Policy, client_ip, limiter
from app.db.session import get_session
from app.schemas import (
    AuthResult,
    EmailLinkRequest,
    EmailStartRequest,
    EmailStartResult,
    EmailVerifyRequest,
    LoginExchangeRequest,
    LogoutRequest,
    RefreshRequest,
    SiteDevice,
    SiteMe,
    TgLoginPoll,
    TgLoginPollRequest,
    TgLoginStart,
    TgLoginStartRequest,
)
from app.services import accounts, email_login, mailer, site_tg_login
from app.services.access_matrix import capabilities_for
from app.services.admin_auth import too_many_attempts
from app.services.site_auth import (
    SESSION_COOKIE,
    LoginError,
    Opened,
    TokenError,
    Viewer,
    access_of,
    exchange_login_token,
    list_sessions,
    open_site_session,
    refresh_app_tokens,
    revoke_other_sessions,
    revoke_session,
    revoke_session_by_id,
    revoke_user_session,
    session_id_for_access,
    session_id_for_refresh,
)

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/v1/auth", tags=["auth"])

# Запросов входа кнопкой с одного IP: 10 подряд, дальше 1 в 30 с. Опрос — обычный
# публичный лимит (раз в 2 с = 30/мин).
_TG_START_POLICY = Policy("tg_login_start", per_minute=2, burst=10)
# Почта: быстрый барьер в памяти поверх лимитов в базе (`email_login._check_limits`) —
# серия запросов отсекается, не доходя до базы.
_EMAIL_START_POLICY = Policy("email_start", per_minute=3, burst=6)
_EMAIL_VERIFY_POLICY = Policy("email_verify", per_minute=10, burst=20)
_REFRESH_POLICY = Policy("auth_refresh", per_minute=20, burst=30)


def _error(status_code: int, code: str, message: str, **extra) -> HTTPException:
    headers = {"Retry-After": str(extra["retry_after"])} if extra.get("retry_after") else None
    return HTTPException(status_code, {"code": code, "message": message, **extra}, headers=headers)


def _me(viewer: Viewer, session: Session) -> dict:
    user = viewer.user
    if user is None:
        return {"role": "guest", "user": None, "access": None, "capabilities": capabilities_for("guest")}
    access = access_of(user)
    return {
        "role": viewer.role,
        "user": {
            "id": user.id,
            "telegram_id": user.telegram_id,
            "username": user.username,
            "first_name": user.first_name,
            "email": accounts.email_of(session, user.id),
            "methods": accounts.methods_of(session, user),
        },
        "access": {"status": access.status, "active": access.active, "expires_at": access.expires_at},
        "session_expires_at": viewer.session_expires_at,
        "capabilities": capabilities_for(viewer.role),
        "reauth_required": viewer.admin_reauth_required,
    }


def _set_session_cookie(response: Response, raw: str, expires_at: datetime | None) -> None:
    max_age = max(0, int(((expires_at or datetime.now(timezone.utc)) - datetime.now(timezone.utc)).total_seconds()))
    response.set_cookie(
        SESSION_COOKIE,
        raw,
        max_age=max_age,
        httponly=True,
        secure=True,
        # Lax, не Strict: человек приходит на сайт по ссылкам из Telegram и из
        # письма, и Strict показывал бы ему гостевой сайт до первого клика. POST с
        # чужих сайтов Lax всё равно не пропускает — CSRF закрыт.
        samesite="lax",
        path="/",
    )


def _tokens(opened_tokens) -> dict | None:
    if opened_tokens is None:
        return None
    return {
        "token_type": "Bearer",
        "access_token": opened_tokens.access_token,
        "access_expires_at": opened_tokens.access_expires_at,
        "refresh_token": opened_tokens.refresh_token,
        "refresh_expires_at": opened_tokens.refresh_expires_at,
    }


def _respond(opened: Opened, response: Response, session: Session, *, is_new: bool = False) -> dict:
    """Единый ответ входа: cookie сайту, токены приложению."""
    if opened.cookie_token:
        _set_session_cookie(response, opened.cookie_token, opened.viewer.session_expires_at)
    response.headers["Cache-Control"] = "no-store"
    return {**_me(opened.viewer, session), "tokens": _tokens(opened.tokens), "is_new": is_new}


def _same_origin(request: Request) -> None:
    """Изменения аккаунта — только со своего сайта. SameSite=Lax уже не даёт
    чужому сайту прислать куку в POST; Origin — второй замок (и на DELETE).
    Приложение Origin не шлёт — проверка его не касается."""
    origin = request.headers.get("origin")
    if origin is None:
        return  # не браузер или тот же источник без заголовка
    allowed = {o.rstrip("/") for o in [get_settings().site_url or "", *get_settings().cors_allow_origins] if o}
    if origin.rstrip("/") not in allowed:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Запрос не с сайта")


def _need_user(viewer: Viewer) -> None:
    if viewer.user is None:
        raise _error(status.HTTP_401_UNAUTHORIZED, "login_required", "Нужен вход")


def _conflict(exc: accounts.AccountConflict) -> HTTPException:
    return _error(status.HTTP_409_CONFLICT, exc.code, exc.message)


# --- вход по ссылке из бота (/login) -------------------------------------------


@router.post("/exchange", response_model=AuthResult)
def exchange(
    payload: LoginExchangeRequest,
    request: Request,
    response: Response,
    session: Session = Depends(get_session),
) -> dict:
    client = request.client.host if request.client else "unknown"
    if too_many_attempts(client):
        raise HTTPException(status.HTTP_429_TOO_MANY_REQUESTS, "Слишком много попыток входа")
    try:
        opened = exchange_login_token(
            session, payload.token, user_agent=request.headers.get("user-agent"), client=payload.client
        )
    except LoginError as exc:
        logger.info("Вход на сайт отклонён (%s) с %s", exc, client)
        raise HTTPException(
            status.HTTP_401_UNAUTHORIZED, "Ссылка недействительна. Отправьте боту /login ещё раз."
        ) from exc
    return _respond(opened, response, session)


# --- вход кнопкой «Войти через Telegram» (services/site_tg_login.py) ----------------


@router.post("/tg/start", response_model=TgLoginStart)
def tg_login_start(
    request: Request,
    payload: TgLoginStartRequest | None = Body(default=None),
    viewer: Viewer = Depends(current_viewer),
    session: Session = Depends(get_session),
) -> dict:
    """Начать вход (или привязку Telegram, `link: true`): ссылка на бота, код для
    экрана, токен опроса (только этому клиенту)."""
    _same_origin(request)
    payload = payload or TgLoginStartRequest()
    if payload.link:
        _need_user(viewer)
    if not limiter.hit(_TG_START_POLICY, client_ip(request.scope)).allowed:
        raise HTTPException(status.HTTP_429_TOO_MANY_REQUESTS, "Слишком много попыток входа. Подождите минуту.")
    try:
        started = site_tg_login.start_request(
            session,
            user_agent=request.headers.get("user-agent"),
            client=payload.client,
            link_user_id=viewer.user.id if payload.link and viewer.user else None,
        )
    except site_tg_login.LoginUnavailable as exc:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "Вход через Telegram сейчас недоступен") from exc
    return {
        "bot_url": started.bot_url,
        "code": started.code,
        "poll_token": started.poll_token,
        "expires_at": started.expires_at,
    }


@router.post("/tg/poll", response_model=TgLoginPoll)
def tg_login_poll(
    payload: TgLoginPollRequest,
    request: Request,
    response: Response,
    session: Session = Depends(get_session),
) -> dict:
    """Ждём подтверждения в боте. `confirmed` — один раз: тогда же cookie (сайт)
    или `tokens` (приложение). Привязка к аккаунту с другим Telegram — 409."""
    _same_origin(request)
    try:
        state, opened = site_tg_login.poll(session, payload.poll_token, user_agent=request.headers.get("user-agent"))
    except accounts.AccountConflict as exc:
        raise _conflict(exc) from exc
    if opened is None:
        return {"status": state, "me": None, "tokens": None}
    result = _respond(opened, response, session)
    return {"status": state, "me": result, "tokens": result["tokens"]}


# --- вход по почте: код из письма (services/email_login.py) --------------------------


def _email_error(exc: email_login.EmailLoginError) -> HTTPException:
    extra = {}
    if exc.retry_after is not None:
        extra["retry_after"] = exc.retry_after
    if exc.attempts_left is not None:
        extra["attempts_left"] = exc.attempts_left
    return _error(exc.status, exc.code, exc.message, **extra)


@router.post("/email/start", response_model=EmailStartResult, status_code=status.HTTP_202_ACCEPTED)
def email_start(
    payload: EmailStartRequest,
    request: Request,
    background: BackgroundTasks,
    viewer: Viewer = Depends(current_viewer),
    session: Session = Depends(get_session),
) -> dict:
    """Отправить код на почту. `purpose=link` — привязать почту к вошедшему аккаунту.

    202 и одинаковый ответ для любого адреса. 429 с `retry_after` (и заголовком
    Retry-After): повтор раньше `EMAIL_RESEND_SECONDS` или потолок писем на адрес/IP.
    """
    _same_origin(request)
    if payload.purpose == "link":
        _need_user(viewer)
    ip = client_ip(request.scope)
    decision = limiter.hit(_EMAIL_START_POLICY, ip)
    if not decision.allowed:
        raise _error(429, "too_many_requests", "Слишком много запросов. Подождите минуту.", retry_after=60)
    try:
        started = email_login.start(
            session, payload.email, purpose=payload.purpose, ip=ip,
            user=viewer.user if payload.purpose == "link" else None,
        )
    except email_login.EmailLoginError as exc:
        raise _email_error(exc) from exc
    background.add_task(mailer.send, started.mail)
    return {
        "sent": True,
        "email": accounts.mask_email(started.email),
        "expires_at": started.expires_at,
        "resend_after": started.resend_after,
        "code_length": email_login.CODE_LENGTH,
    }


@router.post("/email/verify", response_model=AuthResult)
def email_verify(
    payload: EmailVerifyRequest,
    request: Request,
    response: Response,
    viewer: Viewer = Depends(current_viewer),
    session: Session = Depends(get_session),
) -> dict:
    """Код из письма → вход (сессия как у Telegram) или привязка почты (`purpose=link`).

    400 `invalid_code` + `attempts_left`; 400 `code_expired` / `too_many_attempts` —
    запросить новый код; 409 — почта у другого аккаунта с Telegram или оплатой.
    """
    _same_origin(request)
    if payload.purpose == "link":
        _need_user(viewer)
    if not limiter.hit(_EMAIL_VERIFY_POLICY, client_ip(request.scope)).allowed:
        raise _error(429, "too_many_requests", "Слишком много попыток. Подождите минуту.", retry_after=60)
    try:
        verified = email_login.verify_code(
            session, payload.email, payload.code, purpose=payload.purpose,
            user=viewer.user if payload.purpose == "link" else None,
        )
    except email_login.EmailLoginError as exc:
        raise _email_error(exc) from exc
    except accounts.AccountConflict as exc:
        raise _conflict(exc) from exc
    if payload.purpose == "link":
        # Уже вошёл: сессия та же, отдаём обновлённый профиль.
        response.headers["Cache-Control"] = "no-store"
        return {**_me(viewer, session), "tokens": None, "is_new": False}
    opened = open_site_session(
        session, verified.user, user_agent=request.headers.get("user-agent"), method="email", client=payload.client
    )
    return _respond(opened, response, session, is_new=verified.is_new)


@router.post("/email/link", response_model=AuthResult)
def email_link(
    payload: EmailLinkRequest,
    request: Request,
    response: Response,
    session: Session = Depends(get_session),
) -> dict:
    """Вход по ссылке из письма. Страница `/login/email?t=…` зовёт эту ручку по
    нажатию кнопки «Войти» — не при открытии (почтовые сканеры открывают ссылки)."""
    _same_origin(request)
    if not limiter.hit(_EMAIL_VERIFY_POLICY, client_ip(request.scope)).allowed:
        raise _error(429, "too_many_requests", "Слишком много попыток. Подождите минуту.", retry_after=60)
    try:
        verified = email_login.verify_link(session, payload.token)
    except email_login.EmailLoginError as exc:
        raise _email_error(exc) from exc
    opened = open_site_session(
        session, verified.user, user_agent=request.headers.get("user-agent"), method="email_link",
        client=payload.client,
    )
    return _respond(opened, response, session, is_new=verified.is_new)


@router.delete("/email", response_model=SiteMe)
def email_unlink(
    request: Request,
    viewer: Viewer = Depends(current_viewer),
    session: Session = Depends(get_session),
) -> dict:
    """Отвязать почту. Единственный способ входа отвязать нельзя — 409 `last_method`."""
    _same_origin(request)
    _need_user(viewer)
    try:
        accounts.detach_email(session, viewer.user)
    except accounts.AccountConflict as exc:
        raise _conflict(exc) from exc
    session.commit()
    return _me(viewer, session)


# --- токены приложения ---------------------------------------------------------------


@router.post("/refresh", response_model=AuthResult)
def refresh(payload: RefreshRequest, request: Request, response: Response,
            session: Session = Depends(get_session)) -> dict:
    """Новая пара токенов по refresh (старый refresh гаснет). 401 с `code`:
    `refresh_rotated` — параллельный запрос уже обновил (взять его результат),
    остальное (`refresh_reused`, `session_expired`, `invalid_token`) — экран входа."""
    if not limiter.hit(_REFRESH_POLICY, client_ip(request.scope)).allowed:
        raise _error(429, "too_many_requests", "Слишком много запросов", retry_after=60)
    try:
        tokens, viewer = refresh_app_tokens(session, payload.refresh_token)
    except TokenError as exc:
        raise _error(status.HTTP_401_UNAUTHORIZED, exc.code, "Нужен новый вход") from exc
    return _respond(Opened(viewer=viewer, tokens=tokens), response, session)


# --- кто я, устройства, выход -----------------------------------------------------------


@router.get("/me", response_model=SiteMe)
def me(request: Request, response: Response, viewer: Viewer = Depends(current_viewer),
       session: Session = Depends(get_session)) -> dict:
    """Роль посетителя. Гость — 200 с role=guest, не 401: гостю сайт открыт.

    Сайт: срок cookie скользящий — переставляем её с актуальным сроком сессии
    (сайт зовёт `/auth/me` из браузера при каждом открытии)."""
    raw = request.cookies.get(SESSION_COOKIE)
    if raw and viewer.user is not None and viewer.client == "web":
        _set_session_cookie(response, raw, viewer.session_expires_at)
    response.headers["Cache-Control"] = "no-store"
    return _me(viewer, session)


@router.get("/sessions", response_model=list[SiteDevice])
def sessions(viewer: Viewer = Depends(current_viewer), session: Session = Depends(get_session)) -> list[dict]:
    """Устройства, где выполнен вход (браузеры и приложения — у каждых свой лимит)."""
    if viewer.user is None:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Нужен вход")
    return list_sessions(session, viewer)


@router.delete("/sessions/{session_id}", status_code=status.HTTP_204_NO_CONTENT)
def end_session(
    session_id: int,
    request: Request,
    response: Response,
    viewer: Viewer = Depends(current_viewer),
    session: Session = Depends(get_session),
) -> None:
    _same_origin(request)
    if viewer.user is None:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Нужен вход")
    if not revoke_user_session(session, viewer, session_id):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Устройство не найдено")
    if session_id == viewer.session_id and viewer.client == "web":
        response.delete_cookie(SESSION_COOKIE, path="/")


@router.post("/sessions/logout-others")
def logout_others(request: Request, viewer: Viewer = Depends(current_viewer), session: Session = Depends(get_session)) -> dict:
    """«Выйти на других устройствах»: остаётся только текущее."""
    _same_origin(request)
    if viewer.user is None:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Нужен вход")
    return {"closed": revoke_other_sessions(session, viewer)}


@router.post("/logout", status_code=status.HTTP_204_NO_CONTENT)
def logout(
    request: Request,
    response: Response,
    payload: LogoutRequest | None = Body(default=None),
    authorization: str | None = Header(default=None),
    session: Session = Depends(get_session),
) -> None:
    """Выход. Сайт — по cookie. Приложение — по Bearer (даже истёкшему) или по refresh в теле."""
    _same_origin(request)
    token = bearer_token(authorization)
    if token:
        revoke_session_by_id(session, session_id_for_access(session, token))
    if payload and payload.refresh_token:
        revoke_session_by_id(session, session_id_for_refresh(session, payload.refresh_token))
    revoke_session(session, request.cookies.get(SESSION_COOKIE))
    response.delete_cookie(SESSION_COOKIE, path="/")
