"""Темп цикла бота: пауза — это ОСТАТОК интервала, а не полный интервал.

Регрессия на замеренный баг: `sleep(interval)` в конце итерации давал период
`interval + длительность цикла`. На проде это превращало «каждые 10 минут» в
14.5 (сбор ~4 мин, из них ~2/3 — lalafo), то есть уведомления опаздывали на
полтора цикла в час.
"""

from __future__ import annotations

import asyncio

import pytest

from app.bot import poller


class _Stop(BaseException):
    """Прерывает бесконечный `polling_loop`.

    Именно BaseException: вокруг цикла в `polling_loop` стоит `except Exception`,
    и обычное исключение он бы проглотил — тест висел бы вечно.
    """


class _FakeClock:
    def __init__(self) -> None:
        self.now = 1000.0

    def monotonic(self) -> float:
        return self.now


def _run_one_cycle(monkeypatch, *, cycle_seconds: float) -> list[float]:
    """Прогоняет ровно одну итерацию и возвращает запрошенные паузы."""
    clock = _FakeClock()
    slept: list[float] = []

    monkeypatch.setattr(poller, "time", clock)
    monkeypatch.setattr(poller, "seconds_until_window", lambda *a, **kw: 0)
    monkeypatch.setattr(poller, "local_now", lambda *a, **kw: None)

    async def fake_sources(*args, **kwargs) -> None:
        clock.now += cycle_seconds  # обход источников «занял» столько времени

    monkeypatch.setattr(poller, "_run_sources", fake_sources)
    monkeypatch.setattr(poller, "collect_matches", list)

    async def fake_sleep(seconds: float) -> None:
        slept.append(seconds)
        raise _Stop

    monkeypatch.setattr(poller.asyncio, "sleep", fake_sleep)

    with pytest.raises(_Stop):
        asyncio.run(poller.polling_loop(object()))
    return slept


def test_sleep_is_interval_minus_elapsed(monkeypatch) -> None:
    """Цикл длиной 4 мин при интервале 10 → спим 6, а не 10.

    Длительность — доля интервала, а не 240 с: локальный `.env` может держать
    интервал короче 4 мин, и тест не должен от него зависеть.
    """
    interval = poller.get_settings().bot_fresh_interval_minutes * 60
    cycle = interval * 0.4
    slept = _run_one_cycle(monkeypatch, cycle_seconds=cycle)

    assert slept == [pytest.approx(interval - cycle)]


def test_overrun_falls_back_to_min_pause(monkeypatch) -> None:
    """Цикл дольше интервала не даёт нулевую паузу: остаётся пол MIN_PAUSE_SECONDS.

    Овер случается на таймаутах прокси lalafo — гнать следующий цикл вплотную
    именно тогда, когда источник не отвечает, нельзя.
    """
    interval = poller.get_settings().bot_fresh_interval_minutes * 60
    slept = _run_one_cycle(monkeypatch, cycle_seconds=interval + 300)

    assert slept == [poller.MIN_PAUSE_SECONDS]


def test_first_cycle_of_the_day_is_a_single_wave(monkeypatch) -> None:
    """Старт и первый цикл после ночи — одна рассылка; днём — волны.

    Утренний залп (в среднем 28 находок на человека) волнами дал бы два списка
    и 6 фото подряд (решение владельца 31.10.2026, вариант В).
    """
    clock = _FakeClock()
    modes: list[bool] = []  # True = волнами (on_progress передан)
    windows = iter([0, 0, 3600])  # старт днём, обычный цикл, ночь → утро
    sleeps = 0

    monkeypatch.setattr(poller, "time", clock)
    monkeypatch.setattr(poller, "seconds_until_window", lambda *a, **kw: next(windows))
    monkeypatch.setattr(poller, "local_now", lambda *a, **kw: None)
    monkeypatch.setattr(poller, "refresh_showcase", lambda: None)
    monkeypatch.setattr(poller, "collect_matches", list)

    async def fake_sources(inflight, *, deadline_seconds, on_progress=None) -> bool:
        modes.append(on_progress is not None)
        return on_progress is None  # без волн — нужна финальная

    monkeypatch.setattr(poller, "_run_sources", fake_sources)

    async def fake_sleep(seconds: float) -> None:
        nonlocal sleeps
        sleeps += 1
        if len(modes) == 3:
            raise _Stop

    monkeypatch.setattr(poller.asyncio, "sleep", fake_sleep)

    with pytest.raises(_Stop):
        asyncio.run(poller.polling_loop(object()))
    assert modes == [False, True, False]


# --- привод и растаможка mashina — после волн (ревью задачи 86) ----------------


def _cycle_events(monkeypatch, mashina_state: str) -> list[str]:
    """Один цикл; `mashina_state`: ok | failed | running — что с обходом mashina."""
    events: list[str] = []
    monkeypatch.setattr(poller, "time", _FakeClock())
    monkeypatch.setattr(poller, "seconds_until_window", lambda *a, **kw: 0)
    monkeypatch.setattr(poller, "local_now", lambda *a, **kw: None)
    monkeypatch.setattr(poller, "refresh_showcase", lambda: events.append("showcase"))
    monkeypatch.setattr(poller, "label_fresh_mashina_extras", lambda: events.append("label"))

    def fake_collect(cycle_counts=None):
        events.append("wave")
        return []

    monkeypatch.setattr(poller, "collect_matches", fake_collect)

    async def fake_sources(inflight, *, deadline_seconds, on_progress=None) -> bool:
        events.append("sources")
        future = asyncio.get_running_loop().create_future()
        if mashina_state == "ok":
            future.set_result(None)
        elif mashina_state == "failed":
            future.set_exception(RuntimeError("mashina is down"))
        inflight[poller.MASHINA] = future
        return True  # финальная волна

    monkeypatch.setattr(poller, "_run_sources", fake_sources)

    async def fake_sleep(seconds: float) -> None:
        raise _Stop

    monkeypatch.setattr(poller.asyncio, "sleep", fake_sleep)
    with pytest.raises(_Stop):
        asyncio.run(poller.polling_loop(object()))
    return events


def test_drive_and_customs_labeling_runs_after_the_wave(monkeypatch) -> None:
    assert _cycle_events(monkeypatch, "ok") == ["sources", "wave", "showcase", "label"]


@pytest.mark.parametrize("state", ["failed", "running"])
def test_drive_and_customs_labeling_skipped_when_mashina_not_synced(monkeypatch, state: str) -> None:
    assert "label" not in _cycle_events(monkeypatch, state)


def test_sync_source_does_not_label_drive_or_customs() -> None:
    """В обходе (до волны) — только топливо: оно нужно фильтрам бота."""
    import inspect

    source = inspect.getsource(poller.sync_source)
    assert "_label_fresh_mashina_fuel" in source
    assert "drive" not in source and "customs" not in source
