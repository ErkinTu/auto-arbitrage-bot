"""Сигнал «парсер молчит» (задача 44, ТЗ A7).

Если за `parser_alert_silence_minutes` от источника не пришло ни одного нового
объявления — пишем в рабочий чат (`OPS_ALERT_CHAT_ID`; пусто — админам
`is_superuser` в личку). Когда новые пошли снова — «восстановлено». Иначе о
лежащем прокси или сломанном парсере узнаём, только когда кто-то заметит
тишину в боте.

Проверяет `worker`, а не сам бот: упади процесс бота — сигнал всё равно уйдёт.
Только внутри окна активности бота и не раньше чем через `silence` минут после
его начала: ночью бот не парсит, и утром «последнее новое» — вчерашнее.
Состояние «уже сообщили» — в памяти процесса: после рестарта worker-а молчание,
если оно ещё длится, сообщится ещё раз — лишнее сообщение лучше пропущенного.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.models import BotUser, Listing, Source
from app.services.schedule import local_now
from app.services.sources import SOURCE_NAMES
from app.services.telegram import SendOutcome, send_message

logger = logging.getLogger(__name__)


@dataclass(slots=True)
class AlertState:
    """Источник → когда сообщили о молчании (пока не восстановился)."""

    silent_since: dict[str, datetime] = field(default_factory=dict)


@dataclass(slots=True, frozen=True)
class AlertMessage:
    source: str
    text: str
    recovered: bool


def _aware(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)


def _hhmm(value: datetime, tz_name: str) -> str:
    from zoneinfo import ZoneInfo

    return value.astimezone(ZoneInfo(tz_name)).strftime("%d.%m %H:%M")


def decide(
    state: AlertState,
    last_new: dict[str, datetime | None],
    *,
    now: datetime,
    silence: timedelta,
    window_open_for: timedelta | None,
    tz_name: str,
) -> list[AlertMessage]:
    """Что отправить сейчас. Чистая функция, меняет только `state`.

    `window_open_for` — сколько окно активности бота уже открыто (None — ночь,
    бот не парсит). `last_new` — время самого свежего нового объявления по
    источнику (None — не было никогда).
    """
    messages: list[AlertMessage] = []
    for source in SOURCE_NAMES:
        latest = _aware(last_new.get(source))
        silent = latest is None or now - latest >= silence
        if source in state.silent_since:
            if not silent:
                state.silent_since.pop(source)
                messages.append(
                    AlertMessage(
                        source,
                        f"✅ {source}: новые объявления снова идут (последнее — {_hhmm(latest, tz_name)}).",
                        recovered=True,
                    )
                )
            continue
        # Ночью и в первый час окна молчание ожидаемо — не сигналим.
        if not silent or window_open_for is None or window_open_for < silence:
            continue
        state.silent_since[source] = now
        if latest is None:
            gap = "ни одного нового за всё время"
        else:
            minutes = int((now - latest).total_seconds() // 60)
            span = f"{minutes} мин" if minutes < 180 else f"{minutes // 60} ч"
            gap = f"нет новых объявлений {span} (последнее — {_hhmm(latest, tz_name)})"
        messages.append(
            AlertMessage(
                source,
                f"⚠️ Парсер {source}: {gap}. Проверьте бот"
                + (" и прокси" if source == "lalafo.kg" else "")
                + " — `docker compose logs --tail 100 bot`.",
                recovered=False,
            )
        )
    return messages


def last_new_by_source(session: Session) -> dict[str, datetime | None]:
    """Самое свежее новое объявление по источнику. Только активные: новое всегда
    активно, а так запрос идёт по индексу `ix_listing_feed_fresh` (first_seen_at
    DESC WHERE is_active), а не по всей таблице."""
    result: dict[str, datetime | None] = {}
    for source_id, name in session.execute(select(Source.id, Source.name)).all():
        result[name] = session.scalar(
            select(func.max(Listing.first_seen_at)).where(
                Listing.source_id == source_id, Listing.is_active.is_(True)
            )
        )
    return result


def window_open_for(now_local: datetime, start_hour: int, end_hour: int) -> timedelta | None:
    """Сколько уже открыто окно бота [start, end) — или None, если сейчас ночь."""
    if not start_hour <= now_local.hour < end_hour:
        return None
    opened = now_local.replace(hour=start_hour, minute=0, second=0, microsecond=0)
    return now_local - opened


def recipients(session: Session) -> list[int | str]:
    """Рабочий чат, если задан; иначе админы (`is_superuser`) в личку."""
    chat = get_settings().ops_alert_chat_id.strip()
    if chat:
        return [int(chat) if chat.lstrip("-").isdigit() else chat]
    return list(
        session.scalars(
            select(BotUser.telegram_id).where(
                BotUser.is_superuser.is_(True), BotUser.is_active.is_(True)
            )
        ).all()
    )


def check(session: Session, state: AlertState, *, now: datetime | None = None) -> int:
    """Один проход для worker-а. Возвращает число отправленных сообщений."""
    settings = get_settings()
    if settings.parser_alert_silence_minutes <= 0:
        return 0
    now = now or datetime.now(timezone.utc)
    messages = decide(
        state,
        last_new_by_source(session),
        now=now,
        silence=timedelta(minutes=settings.parser_alert_silence_minutes),
        window_open_for=window_open_for(
            local_now(settings.scheduler_timezone),
            settings.bot_active_start_hour,
            settings.bot_active_end_hour,
        ),
        tz_name=settings.scheduler_timezone,
    )
    if not messages:
        return 0
    targets = recipients(session)
    if not targets:
        logger.warning("parser alert: no recipients (OPS_ALERT_CHAT_ID empty, no superusers)")
    sent = 0
    for message in messages:
        log = logger.info if message.recovered else logger.warning
        log("parser alert: %s", message.text)
        for chat_id in targets:
            if send_message(chat_id, message.text) is SendOutcome.DELIVERED:
                sent += 1
    return sent
