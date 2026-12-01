"""Числовой id объявления в публичном API (задача 97, 01.12.2026).

Вопрос владельца 23.11: `/car/350000` вела 301 на `/car/Vj6P5E` — значит, базу
всё ещё можно перебирать с единицы, получая публичные id. Публичный id (Sqids,
`services/public_ids.py`) прячет число, только если число не принимается.
Сразу отказаться от чисел нельзя: живут старые ссылки и избранное сайта в
localStorage (до 01.12.2026 — числа). Поэтому, пока публичный id включён и
`NUMERIC_LINKS_STRICT=true`:

* адрес и карточка по числу (`/public/listings/{n}` и её `/media`,
  `/description`, `/similar`) — только для объявлений, которые бот кому-то
  отправлял (`sent_notifications`): ссылки из бота должны жить; остальное — 404,
  как несуществующее (не подсказываем, что номер занят);
* не больше `NUMERIC_LINK_DAILY_LIMIT` таких обращений в сутки с IP — считаются
  все попытки, в том числе мимо; сверх — тоже 404;
* `?ids=` (избранное со старыми числовыми записями — сайт переводит их на
  публичный id по этому ответу) бота не требует, но число id в сутки с IP
  ограничено `NUMERIC_IDS_DAILY_LIMIT`; лишние молча выпадают из ответа (сайт
  повторит в другой день);
* `near=` ленты числом — не принимается (сайт шлёт только публичный id);
* каждое обращение — в журнал (logger `app.services.numeric_links`).

Что считать числом, решает `public_ids.resolve`: строка из цифр, которая к тому
же каноничный публичный id существующего объявления, — публичный id, не число.

Лимитер — общий токен-бакет памяти процесса (`core/ratelimit.py`): «30 в сутки»
= бакет на 30 с пополнением 30/1440 в минуту. Сброс при рестарте api и при
переполнении ключей — осознанно (общий Redis-лимитер — задача 92).

Позже (не сделано, по дате): через 2–3 недели после перевода избранного
`/public/listings/{id}` и `?ids=` принимают только публичный id; затем (ID-4)
числа — 404 совсем.
"""

from __future__ import annotations

import logging

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.ratelimit import Policy, limiter
from app.models import SentNotification

logger = logging.getLogger(__name__)


def strict() -> bool:
    """Ограничения действуют: публичный id включён и строгий режим не снят."""
    settings = get_settings()
    return bool(settings.public_id_alphabet) and settings.numeric_links_strict


def _daily(name: str, per_day: int) -> Policy:
    return Policy(name, per_day / 1440, per_day)


def sent_by_bot(session: Session, listing_id: int) -> bool:
    return (
        session.scalar(select(SentNotification.id).where(SentNotification.listing_id == listing_id).limit(1))
        is not None
    )


def allow_link(session: Session, listing_id: int, ip: str, *, path: str, force: bool = False) -> bool:
    """Можно ли открыть объявление по числу (адрес, карточка, её части).

    `force` — правило действует и при NUMERIC_LINKS_STRICT=false: так спрашивает сайт
    (`X-Numeric-Strict: 1` из middleware `/car/<число>`), чтобы адреса сайта не
    перебирались, пока мобильное приложение ещё ходит по числам. Подделка заголовка
    только ужесточает правило для самого клиента."""
    if not (strict() or (force and get_settings().public_id_alphabet)):
        return True
    per_day = get_settings().numeric_link_daily_limit
    if per_day > 0 and not limiter.hit(_daily("numeric.link", per_day), ip).allowed:
        logger.warning("numeric_link result=limit ip=%s id=%s path=%s", ip, listing_id, path)
        return False
    allowed = sent_by_bot(session, listing_id)
    logger.info("numeric_link result=%s ip=%s id=%s path=%s", "ok" if allowed else "not_sent", ip, listing_id, path)
    return allowed


def allow_ids(numeric: list[int], ip: str) -> set[int]:
    """Какие числовые id из `?ids=` пропустить: в пределах суточного потолка с IP."""
    if not numeric or not strict():
        return set(numeric)
    per_day = get_settings().numeric_ids_daily_limit
    if per_day <= 0:
        return set(numeric)
    policy = _daily("numeric.ids", per_day)
    allowed = {value for value in numeric if limiter.hit(policy, ip).allowed}
    dropped = len(numeric) - len(allowed)
    log = logger.warning if dropped else logger.info
    log("numeric_ids ip=%s count=%s dropped=%s", ip, len(numeric), dropped)
    return allowed
