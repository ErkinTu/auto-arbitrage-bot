"""Счётчик мест «Основатель» для сайта (блок «Пожизненный доступ — $100»).

Только агрегаты: сколько продано и осталось, текущий этап и цена. Кто купил —
не отдаём. Пока продажа выключена, ручка отвечает `status: disabled` — сайт
прячет блок, а не показывает «0 мест».
"""

from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session

from app.db.session import get_session
from app.services.lifetime import sale_state

router = APIRouter(prefix="/api/v1/public", tags=["public"])


@router.get("/lifetime")
def public_lifetime(session: Session = Depends(get_session)) -> dict:
    state = sale_state(session)
    return {
        "status": state.status,  # disabled | not_started | sold_out | no_rate | open
        "total": state.total,
        "sold": state.sold,
        "left": state.left,
        "stage": state.stage.no,
        "price_usd": int(state.stage.price_usd),
        "price_kgs": int(state.price_kgs) if state.price_kgs is not None else None,
        "starts_at": state.starts_at.isoformat() if state.starts_at else None,
        "stage_ends_at": state.stage_ends_at.isoformat() if state.stage_ends_at else None,
    }
