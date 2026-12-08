# -*- coding: utf-8 -*-
"""`GET /health`: Celery ping не держит цикл событий (ревью ветки 08.12).

`celery_app.control.ping(timeout=2)` синхронный и ждёт ответа воркеров до
таймаута. Звался прямо в `async def health_check` — цикл uvicorn (воркер
один) стоял 2 с на каждой проверке, а клиент проверяет связь периодически.

Что заперто (тем же способом, что `test_api_offload.py`, п. 41):
- ping исполняется НЕ в потоке цикла событий, и цикл, пока ping ждёт,
  отвечает другим корутинам;
- брокер недоступен (`OperationalError` kombu, ошибка redis, `OSError`) —
  `redis: unhealthy`, статус `degraded`, след в логе; неожиданное исключение
  не глотается;
- ping дольше потолка `HEALTH_PING_BUDGET_S` — ответ к потолку, `degraded`
  (потолок меньше клиентского таймаута `/health`).
"""
import asyncio
import threading
import time

import pytest
from kombu.exceptions import OperationalError
from redis.exceptions import ConnectionError as RedisConnectionError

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


@pytest.mark.parametrize("exc", [
    OperationalError("Error 10061 connecting to redis:6379"),
    RedisConnectionError("Error 10061 connecting to redis:6379"),
    ConnectionRefusedError(10061, "refused"),
], ids=["kombu", "redis", "oserror"])
def test_broker_down_is_degraded_and_logged(monkeypatch, exc):
    def dead_ping(*_a, **_kw):
        raise exc

    monkeypatch.setattr(celery_app.control, "ping", dead_ping)
    warned = []
    monkeypatch.setattr(main_mod.logger, "warning",
                        lambda msg, *a, **k: warned.append(msg))
    result, _, _ = _run_with_ticker(main_mod.health_check(db=_FakeDB()))
    assert result["status"] == "degraded"
    assert result["checks"]["redis"] == "unhealthy"
    assert any(type(exc).__name__ in m for m in warned), warned


def test_slow_ping_is_cut_by_the_budget(monkeypatch):
    """Брокер не отвечает дольше потолка — `/health` отвечает к потолку
    (`degraded`), а не после всех попыток kombu: клиент ждёт `/health`
    `HEALTH_TIMEOUT_S` и иначе счёл бы живой API мёртвым (red-team, круг 2)."""
    from ui.services.api_client import APIClient

    gate = threading.Event()

    def hung_ping(*_a, **_kw):
        gate.wait(5.0)
        return []

    monkeypatch.setattr(main_mod, "HEALTH_PING_BUDGET_S", 0.3)
    monkeypatch.setattr(celery_app.control, "ping", hung_ping)
    warned = []
    monkeypatch.setattr(main_mod.logger, "warning",
                        lambda msg, *a, **k: warned.append(msg))
    t0 = time.perf_counter()
    try:
        result, _, _ = _run_with_ticker(main_mod.health_check(db=_FakeDB()))
    finally:
        gate.set()
    took = time.perf_counter() - t0
    assert took < 1.5, f"/health ждал ping {took:.2f} с при потолке 0.3 с"
    assert result["status"] == "degraded"
    assert result["checks"]["redis"] == "unhealthy"
    assert warned, "срыв потолка без следа в логе"
    # Боевой потолок с запасом меньше клиентского таймаута `/health`.
    monkeypatch.undo()
    assert main_mod.HEALTH_PING_BUDGET_S + 1.0 <= APIClient.HEALTH_TIMEOUT_S


def test_unexpected_error_in_ping_is_not_swallowed(monkeypatch):
    def broken_ping(*_a, **_kw):
        raise KeyError("дефект")

    monkeypatch.setattr(celery_app.control, "ping", broken_ping)
    with pytest.raises(KeyError):
        _run_with_ticker(main_mod.health_check(db=_FakeDB()))
