"""Старые ссылки на объявления: числа из базы и Sqids (03.12.2026; до этого — задача 97).

С 03.12 объявление открывается по токену (`services/public_ids.py`). Старые виды
ссылок — `/car/345153` (до 18.11) и `/car/Vj6P5E` (Sqids, 18.11–03.12) — живут в
закладках, разосланных ссылках и в избранном браузеров (localStorage). Чтобы они
пережили переход, но базу нельзя было перебирать, старая ссылка принимается, только
пока открыто окно перехода, и в пределах лимита с IP:

* окно — `LEGACY_REFS_UNTIL` (дата по Бишкеку включительно). Не задано или прошло —
  старые ссылки не принимаются вовсе (404, как несуществующее);
* адрес и карточка (`/public/listings/{ref}` и её `/media`, `/description`,
  `/similar`): не больше `NUMERIC_LINK_DAILY_LIMIT` старых ссылок в сутки с IP;
  число — ещё и только для объявлений, которые бот кому-то отправлял;
* `?ids=` и импорт избранного — переезд избранного: не больше
  `NUMERIC_IDS_DAILY_LIMIT` старых id в сутки с IP, лишние молча выпадают;
* `near=` ленты — только токен.

Ответ на старую ссылку несёт токен (`id`), сайт по нему делает 301 на новый адрес,
а избранное в браузере — переписывает. Каждое обращение — в журнал (этот logger).
Лимитер — память процесса (`core/ratelimit.py`), сброс при рестарте api — осознанно.
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.ratelimit import Policy, limiter
from app.models import SentNotification
from app.services.public_ids import Ref

logger = logging.getLogger(__name__)


def legacy_open(now: datetime | None = None) -> bool:
    """Окно перехода открыто: старые ссылки ещё принимаются."""
    settings = get_settings()
    until = settings.legacy_refs_until
    if until is None:
        return False
    tz = ZoneInfo(settings.scheduler_timezone)
    today = (now or datetime.now(timezone.utc)).astimezone(tz).date()
    return today <= until


def _daily(name: str, per_day: int) -> Policy:
    return Policy(name, per_day / 1440, per_day)


def sent_by_bot(session: Session, listing_id: int) -> bool:
    return (
        session.scalar(select(SentNotification.id).where(SentNotification.listing_id == listing_id).limit(1))
        is not None
    )


def allow_link(session: Session, ref: Ref, ip: str, *, path: str) -> bool:
    """Можно ли открыть объявление по этой ссылке (адрес, карточка, её части)."""
    if not ref.legacy:
        return True
    if not legacy_open():
        logger.info("legacy_link result=closed kind=%s ip=%s path=%s", ref.kind, ip, path)
        return False
    per_day = get_settings().numeric_link_daily_limit
    if per_day <= 0 or not limiter.hit(_daily("legacy.link", per_day), ip).allowed:
        logger.warning("legacy_link result=limit kind=%s ip=%s id=%s path=%s", ref.kind, ip, ref.id, path)
        return False
    allowed = ref.kind == "sqid" or sent_by_bot(session, ref.id)
    logger.info(
        "legacy_link result=%s kind=%s ip=%s id=%s path=%s", "ok" if allowed else "not_sent", ref.kind, ip, ref.id, path
    )
    return allowed


def allow_ids(refs: list[Ref], ip: str) -> list[int]:
    """id из `?ids=` / импорта избранного: токены — все, старые — в окне и в пределах
    суточного потолка с IP. Порядок и первое вхождение сохраняются."""
    out: list[int] = []
    seen: set[int] = set()
    dropped = 0
    legacy = 0
    per_day = get_settings().numeric_ids_daily_limit
    is_open = legacy_open()
    for ref in refs:
        if ref.id in seen:
            continue
        if ref.legacy:
            legacy += 1
            if not is_open or per_day <= 0 or not limiter.hit(_daily("legacy.ids", per_day), ip).allowed:
                dropped += 1
                continue
        seen.add(ref.id)
        out.append(ref.id)
    if legacy:
        log = logger.warning if dropped else logger.info
        log("legacy_ids ip=%s count=%s dropped=%s open=%s", ip, legacy, dropped, is_open)
    return out
