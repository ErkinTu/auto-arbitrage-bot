from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.orm import Session

from app.core.cache import cached_call
from app.api.roles import require_capability
from app.db.session import get_session
from app.schemas import VehicleSummary
from app.services.fuel import FuelGroup
from app.services.vehicle_summary import Granularity, get_vehicle_summary

# Графики и аналитика — подписчикам (роли сайта, PLATFORM_ADR.md). Гейт на
# роутере: новую ручку здесь нельзя завести открытой.
router = APIRouter(
    prefix="/api/v1/market", tags=["market"], dependencies=[Depends(require_capability("analytics"))]
)


@router.get("/vehicle-summary", response_model=VehicleSummary)
def vehicle_summary(
    brand_id: int = Query(ge=1),
    model_id: int = Query(ge=1),
    year: int = Query(ge=1900, le=2100),
    generation_id: int | None = Query(default=None, ge=1),
    # Пробег необязателен: у lalafo он не указан примерно у 43% объявлений,
    # и «не знаю» — обычный ответ пользователя, а не отказ заполнить форму.
    mileage_km: int | None = Query(default=None, ge=0, le=1_000_000),
    # Шаг графиков. По умолчанию неделя: месячная точка на полугодовом окне
    # сглаживает ровно то, ради чего на график и смотрят.
    granularity: Granularity = Query(default="week"),
    # Тип топлива (19.11.2026): None — все типы, как раньше.
    fuel: FuelGroup | None = Query(default=None),
    session: Session = Depends(get_session),
) -> dict:
    try:
        return cached_call(
            "market.vehicle_summary",
            get_vehicle_summary,
            session,
            brand_id=brand_id,
            model_id=model_id,
            year=year,
            generation_id=generation_id,
            mileage_km=mileage_km,
            granularity=granularity,
            fuel=fuel,
        )
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
