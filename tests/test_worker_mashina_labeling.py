"""Ночная разметка mashina в worker (ревью задачи 86): шаги независимы —
свой выключатель, свой try, окно проверяется перед каждым шагом."""

from __future__ import annotations

from datetime import date, datetime
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

import app.worker as worker

TZ = "Asia/Bishkek"


def _settings(**overrides) -> SimpleNamespace:
    base = dict(
        scheduler_timezone=TZ,
        full_scan_hour=2,
        bot_active_start_hour=8,
        mashina_fuel_full_enabled=True,
        mashina_drive_full_enabled=True,
        mashina_customs_full_enabled=True,
    )
    base.update(overrides)
    return SimpleNamespace(**base)


@pytest.fixture
def calls(monkeypatch) -> list[str]:
    done: list[str] = []
    for name in ("fuel", "drive", "customs"):
        monkeypatch.setattr(worker, f"run_mashina_{name}_labeling", lambda name=name: done.append(name))
    return done


def _clock(monkeypatch, *hours: int) -> None:
    """local_now отдаёт часы по очереди (последний — дальше навсегда)."""
    queue = list(hours)

    def now(_tz):
        hour = queue.pop(0) if len(queue) > 1 else queue[0]
        return datetime(2026, 12, 2, hour, 30, tzinfo=ZoneInfo(TZ))

    monkeypatch.setattr(worker, "local_now", now)


def test_runs_all_steps_in_window(monkeypatch, calls) -> None:
    monkeypatch.setattr(worker, "get_settings", lambda: _settings())
    _clock(monkeypatch, 3)
    assert worker.mashina_labeling_if_due(None) == date(2026, 12, 2)
    assert calls == ["fuel", "drive", "customs"]
    assert worker.mashina_labeling_if_due(date(2026, 12, 2)) is None  # раз в сутки
    assert calls == ["fuel", "drive", "customs"]


def test_outside_window_does_nothing(monkeypatch, calls) -> None:
    monkeypatch.setattr(worker, "get_settings", lambda: _settings())
    _clock(monkeypatch, 9)
    assert worker.mashina_labeling_if_due(None) is None
    assert calls == []


def test_fuel_switch_does_not_mute_drive_and_customs(monkeypatch, calls) -> None:
    monkeypatch.setattr(worker, "get_settings", lambda: _settings(mashina_fuel_full_enabled=False))
    _clock(monkeypatch, 3)
    assert worker.mashina_labeling_if_due(None) == date(2026, 12, 2)
    assert calls == ["drive", "customs"]


def test_all_switches_off(monkeypatch, calls) -> None:
    monkeypatch.setattr(
        worker,
        "get_settings",
        lambda: _settings(
            mashina_fuel_full_enabled=False, mashina_drive_full_enabled=False, mashina_customs_full_enabled=False
        ),
    )
    _clock(monkeypatch, 3)
    assert worker.mashina_labeling_if_due(None) is None
    assert calls == []


def test_failed_step_does_not_block_others_and_date_is_set(monkeypatch, calls) -> None:
    monkeypatch.setattr(worker, "get_settings", lambda: _settings())
    _clock(monkeypatch, 3)

    def boom():
        calls.append("drive!")
        raise RuntimeError("db is down")

    monkeypatch.setattr(worker, "run_mashina_drive_labeling", boom)
    assert worker.mashina_labeling_if_due(None) == date(2026, 12, 2)
    assert calls == ["fuel", "drive!", "customs"]
    # Следующая минута: дата стоит — цепочку не повторяем.
    assert worker.mashina_labeling_if_due(date(2026, 12, 2)) is None
    assert calls == ["fuel", "drive!", "customs"]


def test_window_closed_mid_chain_skips_remaining_steps(monkeypatch, calls) -> None:
    monkeypatch.setattr(worker, "get_settings", lambda: _settings())
    # Вызовы local_now: дата, окно на старте, перед топливом (7:30), перед приводом (8:30)...
    _clock(monkeypatch, 7, 7, 7, 8)
    assert worker.mashina_labeling_if_due(None) == date(2026, 12, 2)
    assert calls == ["fuel"]
