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
  (потолок меньше клиентского таймаута `/health`);
- ping «один в полёте»: пока прошлый висит, новый не запускается —
  `/health` за `/health` не плодят нитей (red-team, круг 3).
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


@pytest.fixture(autouse=True)
def _ping_slot_free():
    """Каждый тест — со свободным слотом ping (прошлый дорабатывает)."""
    yield
    assert main_mod._PING_IN_FLIGHT.acquire(timeout=10.0), "ping не кончился"
    main_mod._PING_IN_FLIGHT.release()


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
    assert any("не уложился" in m for m in warned), (
        f"срыв потолка без своего следа в логе: {warned}")
    # Боевой потолок с запасом меньше клиентского таймаута `/health`.
    monkeypatch.undo()
    assert main_mod.HEALTH_PING_BUDGET_S + 1.0 <= APIClient.HEALTH_TIMEOUT_S


def test_unexpected_error_in_ping_is_not_swallowed(monkeypatch):
    def broken_ping(*_a, **_kw):
        raise KeyError("дефект")

    monkeypatch.setattr(celery_app.control, "ping", broken_ping)
    with pytest.raises(KeyError):
        _run_with_ticker(main_mod.health_check(db=_FakeDB()))


def test_hung_ping_is_single_flight(monkeypatch):
    """Брокер принял TCP и молчит: серия `/health` — одна живая нить ping,
    каждый ответ `degraded` к потолку; ping отпустило — следующий снова идёт."""
    gate = threading.Event()
    started = []

    def hung_ping(*_a, **_kw):
        started.append(threading.get_ident())
        gate.wait(10.0)
        return [{"w1": {"ok": "pong"}}]

    monkeypatch.setattr(main_mod, "HEALTH_PING_BUDGET_S", 0.2)
    monkeypatch.setattr(celery_app.control, "ping", hung_ping)
    warned = []
    monkeypatch.setattr(main_mod.logger, "warning",
                        lambda msg, *a, **k: warned.append(msg))
    try:
        for _ in range(4):
            t0 = time.perf_counter()
            result, _, _ = _run_with_ticker(main_mod.health_check(db=_FakeDB()))
            assert time.perf_counter() - t0 < 1.0
            assert result["status"] == "degraded", result
        assert len(started) == 1, f"нитей ping запущено: {len(started)}"
        alive = [t for t in threading.enumerate()
                 if t.name.startswith("health-ping") and t.is_alive()]
        assert len(alive) <= 1, f"живых нитей ping: {len(alive)}"
        assert sum("ещё висит" in m for m in warned) == 3, warned
    finally:
        gate.set()
    assert main_mod._PING_IN_FLIGHT.acquire(timeout=5.0)
    main_mod._PING_IN_FLIGHT.release()
    result, _, _ = _run_with_ticker(main_mod.health_check(db=_FakeDB()))
    assert result["status"] == "healthy", result
    assert len(started) == 2


_EXIT_SCRIPT = r"""
import asyncio, sys, threading
import app.main as m
from worker.celery_app import celery_app

class _DB:
    async def execute(self, *a, **k):
        return None

forever = threading.Event()
celery_app.control.ping = lambda *a, **k: forever.wait()   # брокер молчит вечно
m.HEALTH_PING_BUDGET_S = 0.2
r = asyncio.run(m.health_check(db=_DB()))
assert r["checks"]["redis"] == "unhealthy", r
print("answered", flush=True)
"""


def test_process_exits_while_ping_hangs():
    """Висящий ping не держит выход процесса: нить — daemon (нить пула
    `concurrent.futures` интерпретатор join-ит на выходе — остановка
    сервера висела бы до SIGKILL)."""
    import os
    import subprocess
    import sys

    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    t0 = time.perf_counter()
    try:
        # Без подмены БД из conftest (sqlite без async-драйвера): движок
        # создаётся на импорте, подключения в скрипте нет.
        env = {k: v for k, v in os.environ.items() if k != "DATABASE_URL"}
        r = subprocess.run([sys.executable, "-X", "utf8", "-c", _EXIT_SCRIPT],
                           cwd=root, env=env, capture_output=True, text=True,
                           encoding="utf-8", errors="replace", timeout=60)
    except subprocess.TimeoutExpired:
        pytest.fail("процесс не вышел за 60 с: висящий ping держит выход")
    took = time.perf_counter() - t0
    assert r.returncode == 0, r.stderr[-2000:]
    assert "answered" in r.stdout
    # Импорт app.main ~2–3 с; без daemon-нити выход не наступил бы вовсе.
    assert took < 30, f"выход занял {took:.1f} с"
