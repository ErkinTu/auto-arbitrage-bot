"""Избранное аккаунта: `/api/v1/me/favorites` (задача 88, `services/favorites.py`).

Для вошедших (сайт — cookie, приложение — Bearer). Гость держит избранное в
браузере и ходит в `/public/listings?ids=` как раньше. id объявления — токен
(`services/public_ids.py`): ♡ ставят и снимают только по токену; в переносе из
localStorage старые ссылки (Sqids, числа) принимаются до `LEGACY_REFS_UNTIL` и в
пределах потолка с IP (`services/numeric_links.py`).
"""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Path, Request, Response, status
from sqlalchemy.orm import Session

from app.api.roles import require_capability
from app.core.ratelimit import Policy, client_ip, limiter
from app.db.session import get_session
from app.schemas import FavoriteChange, FavoriteIds, FavoriteImport, FavoriteImportResult, FavoritesList
from app.services import favorites, numeric_links, public_ids
from app.services.access_matrix import limit_of
from app.services.liveness import watch
from app.services.public_feed import listings_by_ids
from app.services.site_auth import Viewer

router = APIRouter(prefix="/api/v1/me/favorites", tags=["me"])
_can = require_capability("favorites")
# Записей в минуту на аккаунт: с запасом на быстрые нажатия ♡, но не скрипт.
_WRITE_POLICY = Policy("favorites_write", per_minute=60, burst=60)
ListingRefPath = Annotated[str, Path(max_length=24, description="токен объявления")]


def _limit(viewer: Viewer) -> int | None:
    return limit_of(viewer.role, "favorites")


def _ref(viewer: Viewer, listing_id: int) -> str:
    return public_ids.encode(listing_id)


def _write_guard(viewer: Viewer) -> None:
    if not limiter.hit(_WRITE_POLICY, f"user:{viewer.user.id}").allowed:
        raise HTTPException(
            status.HTTP_429_TOO_MANY_REQUESTS,
            {"code": "too_many_requests", "message": "Слишком часто. Подождите минуту."},
            headers={"Retry-After": "60"},
        )


def _resolve(session: Session, raw: str) -> int:
    """Только токен: ♡ ставят на карточке, у которой уже есть токен."""
    ref = public_ids.resolve(session, raw)
    if ref is None or ref.legacy:
        raise HTTPException(status.HTTP_404_NOT_FOUND, {"code": "not_found", "message": "Объявление не найдено"})
    return ref.id


def _state(session: Session, viewer: Viewer) -> dict:
    listing_ids = favorites.ids(session, viewer.user.id)
    return {"ids": [_ref(viewer, i) for i in listing_ids], "count": len(listing_ids), "limit": _limit(viewer)}


@router.get("", response_model=FavoritesList)
def list_favorites(viewer: Annotated[Viewer, Depends(_can)], session: Session = Depends(get_session)) -> dict:
    """Карточки избранного: сначала в продаже, потом снятые (тусклыми), внутри —
    новые сверху. `price_usd_at_add` — цена в момент добавления («подешевело на …»)."""
    rows = favorites.rows(session, viewer.user.id)
    listing_ids = [row.listing_id for row in rows]
    watch(session, listing_ids)  # «не снято ли» проверяется для избранного чаще
    cards = {card["id"]: card for card in listings_by_ids(session, listing_ids)}
    items = [
        {"listing": cards[row.listing_id], "added_at": row.added_at, "price_usd_at_add": row.price_usd_at_add}
        for row in rows
        if row.listing_id in cards
    ]
    items.sort(key=lambda item: not item["listing"].get("is_active", True))  # стабильно: порядок внутри сохранён
    return {"items": items, "count": len(rows), "limit": _limit(viewer)}


@router.get("/ids", response_model=FavoriteIds)
def favorite_ids(viewer: Annotated[Viewer, Depends(_can)], session: Session = Depends(get_session)) -> dict:
    """Только id — для сердечек в ленте и на странице авто (лёгкий запрос)."""
    return _state(session, viewer)


@router.put("/{listing_id}", response_model=FavoriteChange)
def add_favorite(
    listing_id: ListingRefPath,
    viewer: Annotated[Viewer, Depends(_can)],
    response: Response,
    session: Session = Depends(get_session),
) -> dict:
    """Добавить (повтор — не ошибка, `added: false`). 409 `limit_reached` — лимит роли."""
    _write_guard(viewer)
    lid = _resolve(session, listing_id)
    try:
        added = favorites.add(session, viewer.user.id, lid, limit=_limit(viewer))
    except LookupError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, {"code": "not_found", "message": "Объявление не найдено"}) from exc
    except favorites.LimitReached as exc:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            {"code": "limit_reached", "message": f"В избранном уже {exc.limit} машин — удалите лишние.",
             "limit": exc.limit},
        ) from exc
    if added:
        response.status_code = status.HTTP_201_CREATED
    return {"added": added, **_state(session, viewer)}


@router.delete("/{listing_id}", response_model=FavoriteChange)
def remove_favorite(
    listing_id: ListingRefPath,
    viewer: Annotated[Viewer, Depends(_can)],
    session: Session = Depends(get_session),
) -> dict:
    """Убрать (идемпотентно: нет в избранном — тоже 200, `added: false`)."""
    _write_guard(viewer)
    favorites.remove(session, viewer.user.id, _resolve(session, listing_id))
    return {"added": False, **_state(session, viewer)}


@router.post("/import", response_model=FavoriteImportResult)
def import_favorites(
    payload: FavoriteImport,
    request: Request,
    viewer: Annotated[Viewer, Depends(_can)],
    session: Session = Depends(get_session),
) -> dict:
    """Перенос локального избранного гостя при входе (сайт — один раз после входа;
    повтор безопасен). Порядок — как в localStorage (новые первыми)."""
    _write_guard(viewer)
    listing_ids, bad = _import_refs(session, payload.ids, client_ip(request.scope))
    result = favorites.import_ids(session, viewer.user.id, listing_ids, limit=_limit(viewer))
    return {
        "added": result.added,
        "already": result.already,
        "skipped_limit": result.skipped_limit,
        "unknown": result.unknown + bad,
        **_state(session, viewer),
    }


def _import_refs(session: Session, raw: list[str], ip: str) -> tuple[list[int], int]:
    """id из localStorage → номера объявлений; непонятные и снятые из базы не валят
    перенос (локальный список мог устареть), а считаются в `unknown`. Старые (Sqids,
    число) — в окне перехода и в пределах потолка с IP, как у `/public/listings?ids=`.
    Повторы в запросе — не `unknown`: считаем по уникальным строкам."""
    raw = list(dict.fromkeys(raw))
    refs = [ref for ref in public_ids.resolve_many(session, raw) if ref is not None]
    out = numeric_links.allow_ids(refs, ip)
    return out, len(raw) - len(out)
