# -*- coding: utf-8 -*-
"""`GET /health`: Celery ping не держит цикл событий (ревью ветки 08.12).

`celery_app.control.ping(timeout=2)` синхронный и ждёт ответа воркеров до
таймаута. Звался прямо в `async def health_check` — цикл uvicorn (воркер
один) стоял 2 с на каждой проверке, а клиент проверяет связь периодически.

Что заперто (тем же способом, что `test_api_offload.py`, п. 41):
- ping исполняется НЕ в потоке цикла событий, и цикл, пока ping ждёт,
  отвечает другим корутинам;
- брокер недоступен (`OperationalError` kombu) — `redis: unhealthy`,
  статус `degraded`, след в логе; неожиданное исключение не глотается.
"""
import asyncio
import threading
import time

import pytest
from kombu.exceptions import OperationalError

import app.main as main_mod
from worker.celery_app import celery_app

PING_S = 0.5


class _FakeDB:
    async def execute(self, *_a, **_kw):
        return None


def _run_with_ticker(coro):
    """Исполнить `coro`, считая тики соседней корутины, пока он идёт."""
    ticks = []

    async def ticker(stop):
        while not stop.is_set():
            ticks.append(time.perf_counter())
            await asyncio.sleep(0.02)

    async def main():
        stop = asyncio.Event()
        t = asyncio.create_task(ticker(stop))
        try:
            return await coro, threading.get_ident()
        finally:
            stop.set()
            await t

    (result, loop_thread) = asyncio.run(main())
    return result, loop_thread, ticks


def test_celery_ping_runs_off_the_event_loop(monkeypatch):
    seen = []

    def slow_ping(*_a, **_kw):
        seen.append(threading.get_ident())
        time.sleep(PING_S)
        return [{"w1": {"ok": "pong"}}]

    monkeypatch.setattr(celery_app.control, "ping", slow_ping)
    result, loop_thread, ticks = _run_with_ticker(main_mod.health_check(db=_FakeDB()))

    assert result == {"status": "healthy",
                      "checks": {"api": "healthy", "database": "healthy",
                                 "redis": "healthy"}}
    assert seen and seen[0] != loop_thread, "ping исполнялся в потоке цикла событий"
    # Цикл жил, пока ping спал: соседняя корутина тикала (≈ PING_S / 0.02 раз).
    assert len(ticks) >= 5, f"цикл событий стоял на ping: тиков {len(ticks)}"


def test_broker_down_is_degraded_and_logged(monkeypatch, caplog):
    def dead_ping(*_a, **_kw):
        raise OperationalError("Error 10061 connecting to redis:6379")

    monkeypatch.setattr(celery_app.control, "ping", dead_ping)
    warned = []
    monkeypatch.setattr(main_mod.logger, "warning",
                        lambda msg, *a, **k: warned.append(msg))
    result, _, _ = _run_with_ticker(main_mod.health_check(db=_FakeDB()))
    assert result["status"] == "degraded"
    assert result["checks"]["redis"] == "unhealthy"
    assert any("OperationalError" in m for m in warned), warned


def test_unexpected_error_in_ping_is_not_swallowed(monkeypatch):
    def broken_ping(*_a, **_kw):
        raise KeyError("дефект")

    monkeypatch.setattr(celery_app.control, "ping", broken_ping)
    with pytest.raises(KeyError):
        _run_with_ticker(main_mod.health_check(db=_FakeDB()))
