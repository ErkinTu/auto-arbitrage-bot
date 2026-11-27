"""Сигнал «парсер молчит» (задача 44)."""

from datetime import datetime, timedelta, timezone

from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.db.base import Base
from app.models import BotUser, Listing, Source
from app.services import parser_alert as pa

NOW = datetime(2026, 11, 27, 9, 0, tzinfo=timezone.utc)  # 15:00 в Бишкеке
HOUR = timedelta(hours=1)
TZ = "Asia/Bishkek"


def _decide(state, last_new, *, now=NOW, open_for=timedelta(hours=7)):
    return pa.decide(state, last_new, now=now, silence=HOUR, window_open_for=open_for, tz_name=TZ)


def test_alert_once_then_recovery() -> None:
    state = pa.AlertState()
    fresh = NOW - timedelta(minutes=5)
    stale = NOW - timedelta(minutes=75)
    assert _decide(state, {"mashina.kg": fresh, "lalafo.kg": fresh}) == []

    (alert,) = _decide(state, {"mashina.kg": fresh, "lalafo.kg": stale})
    assert alert.source == "lalafo.kg" and not alert.recovered
    assert "нет новых объявлений 75 мин" in alert.text and "прокси" in alert.text
    # Пока молчит — повторно не шлём.
    assert _decide(state, {"mashina.kg": fresh, "lalafo.kg": stale}, now=NOW + timedelta(minutes=30)) == []

    later = NOW + HOUR
    (ok,) = _decide(state, {"mashina.kg": later, "lalafo.kg": NOW + timedelta(minutes=40)}, now=later)
    assert ok.recovered and ok.source == "lalafo.kg"
    assert state.silent_since == {}


def test_no_alert_at_night_or_first_hour_of_window() -> None:
    stale = {"mashina.kg": NOW - timedelta(hours=9), "lalafo.kg": NOW - timedelta(hours=9)}
    assert _decide(pa.AlertState(), stale, open_for=None) == []  # ночь
    assert _decide(pa.AlertState(), stale, open_for=timedelta(minutes=40)) == []  # 8:40
    assert len(_decide(pa.AlertState(), stale, open_for=timedelta(minutes=61))) == 2


def test_never_seen_source_alerts() -> None:
    (alert,) = _decide(pa.AlertState(), {"mashina.kg": NOW})
    assert alert.source == "lalafo.kg" and "ни одного нового" in alert.text


def test_window_open_for() -> None:
    local = datetime(2026, 11, 27, 9, 30)
    assert pa.window_open_for(local, 8, 24) == timedelta(hours=1, minutes=30)
    assert pa.window_open_for(local.replace(hour=3), 8, 24) is None


def _db() -> Session:
    import app.models  # noqa: F401

    engine = create_engine("sqlite+pysqlite:///:memory:")
    Base.metadata.create_all(engine)
    return Session(engine)


def test_check_sends_to_ops_chat_or_admins(monkeypatch) -> None:
    session = _db()
    mashina, lalafo = Source(name="mashina.kg"), Source(name="lalafo.kg")
    session.add_all([mashina, lalafo, BotUser(telegram_id=77, is_superuser=True), BotUser(telegram_id=88)])
    session.flush()
    session.add_all(
        [
            Listing(source_id=mashina.id, external_id="1", payload_hash="x", is_active=True,
                    first_seen_at=NOW - timedelta(minutes=5)),
            Listing(source_id=lalafo.id, external_id="2", payload_hash="x", is_active=True,
                    first_seen_at=NOW - timedelta(hours=2)),
        ]
    )
    session.commit()

    sent: list[tuple] = []
    monkeypatch.setattr(pa, "send_message", lambda chat, text: sent.append((chat, text)) or pa.SendOutcome.DELIVERED)
    monkeypatch.setattr(pa, "window_open_for", lambda *a: timedelta(hours=5))
    settings = pa.get_settings()
    monkeypatch.setattr(settings, "ops_alert_chat_id", "")
    monkeypatch.setattr(settings, "parser_alert_silence_minutes", 60)

    assert pa.check(session, pa.AlertState(), now=NOW) == 1
    assert sent[0][0] == 77 and "lalafo.kg" in sent[0][1]  # рабочего чата нет — админу

    monkeypatch.setattr(settings, "ops_alert_chat_id", "-1001234")
    sent.clear()
    assert pa.check(session, pa.AlertState(), now=NOW) == 1
    assert sent[0][0] == -1001234

    monkeypatch.setattr(settings, "parser_alert_silence_minutes", 0)
    assert pa.check(session, pa.AlertState(), now=NOW) == 0
