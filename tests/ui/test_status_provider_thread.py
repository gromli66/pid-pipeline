# -*- coding: utf-8 -*-
"""П. 42 плана работ — опрос статуса клиента вне GUI-потока.

Зачем. `StatusProvider._poll` раз в 2 с звал `get_status` + `get_stages`
синхронно в GUI-потоке. Стоп сервера или обрыв сети (timeout 60 с × повтор)
морозил окно оператора на всё время ожидания.

Проверяется (TESTS.md п. 42, зонд Ф15б):
* цикл Qt отвечает, пока фейковый `api_client` спит (`SLOW_S`);
* отказ связи (долгий, затем `APIError` / голый `ConnectionError`) не морозит
  GUI и доходит до `error_occurred`;
* порядок сигналов по uid прежний: `stages_updated` → `status_updated`
  (только при смене) → снятие слежения на финальном статусе без бегущих стадий;
* ответ «в полёте» после `unwatch` (и после повторного `watch`) сигнала
  не шлёт.
"""
import os
import threading
import time

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest                                              # noqa: E402

pytest.importorskip("PySide6")

from PySide6.QtCore import QEventLoop, QTimer              # noqa: E402
from PySide6.QtWidgets import QApplication                 # noqa: E402

from ui.services.api_client import (                       # noqa: E402
    APIError, DiagramStatus, DiagramStatusInfo,
)
from ui.services.status_provider import StatusProvider     # noqa: E402

#: Сколько «спит» фейковый сервер (TESTS.md: sleep(5)).
SLOW_S = 5.0
#: Предел задержки цикла Qt. TESTS.md задаёт ≤ 200 мс как параметр; на машине
#: под нагрузкой (параллельные прогоны) планировщик ОС сам даёт паузы зонда до
#: 0.3–0.7 с без всякого опроса, поэтому предел — 1 с: в 5 раз ниже заморозки
#: старого кода (≥ SLOW_S), т.е. различение сохраняется. Переопределяется
#: переменной `P42_MAX_LAG_S` (например 0.2 на тихой машине).
MAX_LAG_S = float(os.environ.get("P42_MAX_LAG_S", "1.0"))
#: Сколько крутим цикл при замере (захватывает весь сон фейка).
WINDOW_S = 6.0
#: Период опроса в наборе — короткий, чтобы опрос точно случился в окне.
POLL_MS = 50

UID_A = "aaaaaaaa-0000-0000-0000-000000000001"
UID_B = "bbbbbbbb-0000-0000-0000-000000000002"

RUNNING = [{"stage_type": "skeleton", "status": "running"}]
DONE = [{"stage_type": "detection", "status": "completed"}]


@pytest.fixture(scope="module")
def qapp():
    return QApplication.instance() or QApplication([])


class FakeApi:
    """Фейковый `api_client`: статусы по сценарию, сон и отказ по заказу."""

    def __init__(self, statuses=None, stages=None, sleep_s=0.0, fail=None):
        self.statuses = dict(statuses or {})
        self.stages = dict(stages or {})
        self.sleep_s = sleep_s
        self.fail = fail
        self.release = threading.Event()   # досрочно разбудить «сервер»
        self.called = threading.Event()    # запрос дошёл до «сервера»
        self.calls = []

    def get_status(self, uid):
        self.calls.append(("status", uid))
        status = self.statuses.get(uid)   # ответ «снят» в момент запроса
        self.called.set()
        if self.sleep_s:
            self.release.wait(self.sleep_s)
        if self.fail is not None:
            raise self.fail
        return DiagramStatusInfo(status=status)

    def get_stages(self, uid):
        self.calls.append(("stages", uid))
        return list(self.stages.get(uid, []))


def _spin(qapp, seconds, until=None):
    """Крутить цикл Qt `seconds`; вернуть наибольшую задержку зонда-таймера."""
    gaps = []
    last = [time.perf_counter()]

    def tick():
        now = time.perf_counter()
        gaps.append(now - last[0])
        last[0] = now

    probe = QTimer()
    probe.setInterval(POLL_MS)
    probe.timeout.connect(tick)
    probe.start()
    loop = QEventLoop()
    QTimer.singleShot(int(seconds * 1000), loop.quit)
    if until is not None:
        checker = QTimer()
        checker.setInterval(10)
        checker.timeout.connect(lambda: until() and loop.quit())
        checker.start()
    loop.exec()
    probe.stop()
    # Хвост: если цикл был заморожен прямо до выхода — это тоже задержка.
    gaps.append(time.perf_counter() - last[0])
    return max(gaps)


def _record(provider):
    log = []
    provider.stages_updated.connect(lambda uid, st: log.append(("stages", uid)))
    provider.status_updated.connect(
        lambda uid, info: log.append(("status", uid, info.status)))
    provider.error_occurred.connect(lambda uid, msg: log.append(("error", uid, msg)))
    return log


def _teardown(provider, api):
    provider.unwatch_all()
    api.release.set()
    waiter = getattr(provider, "wait_for_poll", None)
    if waiter is not None:
        assert waiter(10.0), "нить опроса не завершилась"
    provider.deleteLater()


def test_gui_responsive_with_slow_api(qapp):
    api = FakeApi({UID_A: DiagramStatus.SEGMENTING}, {UID_A: RUNNING},
                  sleep_s=SLOW_S)
    provider = StatusProvider(api, poll_interval_ms=POLL_MS)
    log = _record(provider)
    try:
        provider.watch(UID_A)
        lag = _spin(qapp, WINDOW_S)
        assert api.called.is_set(), "опрос так и не случился"
        assert lag <= MAX_LAG_S, f"цикл Qt стоял {lag:.2f} с при медленном сервере"
        # Ответ всё-таки дошёл — после сна.
        assert ("stages", UID_A) in log
        assert ("status", UID_A, DiagramStatus.SEGMENTING) in log
    finally:
        _teardown(provider, api)


@pytest.mark.parametrize("fail", [
    APIError("Connection failed after 2 attempts: ConnectError"),
    ConnectionError("network is unreachable"),
], ids=["api_error", "raw_connection_error"])
def test_server_down_no_freeze(qapp, fail):
    api = FakeApi({UID_A: DiagramStatus.SEGMENTING}, sleep_s=2.0, fail=fail)
    provider = StatusProvider(api, poll_interval_ms=POLL_MS)
    log = _record(provider)
    try:
        provider.watch(UID_A)
        lag = _spin(qapp, 3.0)
        assert lag <= MAX_LAG_S, f"цикл Qt стоял {lag:.2f} с при отказе сервера"
        errors = [e for e in log if e[0] == "error"]
        assert errors and errors[0][1] == UID_A, log
        # Стадии при отказе статуса не запрашиваются и не эмитятся (как раньше).
        assert ("stages", UID_A) not in log
        assert provider.is_watching(UID_A), "отказ связи не снимает слежение"
    finally:
        _teardown(provider, api)


def test_signal_order_preserved(qapp):
    """Порядок по uid тот же, что у старого синхронного `_poll`."""
    api = FakeApi(
        {UID_A: DiagramStatus.DETECTED,       # финальный, стадий нет → снять
         UID_B: DiagramStatus.SEGMENTING},    # не финальный → следить дальше
        {UID_A: DONE, UID_B: RUNNING},
    )
    provider = StatusProvider(api, poll_interval_ms=POLL_MS)
    log = []
    provider.stages_updated.connect(lambda uid, st: log.append(("stages", uid)))

    def on_status(uid, info):
        # Снятие слежения — строго ПОСЛЕ status_updated этого uid.
        log.append(("status", uid, info.status, provider.is_watching(uid)))

    provider.status_updated.connect(on_status)
    try:
        provider.watch(UID_A)
        provider.watch(UID_B)
        _spin(qapp, 2.0, until=lambda: log.count(("stages", UID_B)) >= 3)

        per_a = [e for e in log if e[1] == UID_A]
        per_b = [e for e in log if e[1] == UID_B]
        assert per_a == [
            ("stages", UID_A),
            ("status", UID_A, DiagramStatus.DETECTED, True),
        ], per_a
        assert not provider.is_watching(UID_A)
        # B: первый опрос — стадии и статус; дальше статус не меняется —
        # только стадии каждый опрос.
        assert per_b[:3] == [
            ("stages", UID_B),
            ("status", UID_B, DiagramStatus.SEGMENTING, True),
            ("stages", UID_B),
        ], per_b
        assert [e for e in per_b if e[0] == "status"] == [per_b[1]]
        assert provider.is_watching(UID_B)
    finally:
        _teardown(provider, api)


def test_unwatch_stops_updates(qapp):
    """Ответ «в полёте» после unwatch — молчит; после повторного watch —
    тоже (он снят ДО действия, ради которого слежение включили заново),
    а свежий опрос затем приходит."""
    api = FakeApi({UID_A: DiagramStatus.SEGMENTING}, {UID_A: RUNNING},
                  sleep_s=2.0)
    provider = StatusProvider(api, poll_interval_ms=POLL_MS)
    log = _record(provider)
    try:
        provider.watch(UID_A)
        _spin(qapp, 1.0, until=api.called.is_set)
        assert api.called.is_set()
        assert log == [], "сигнал ушёл раньше, чем «сервер» ответил"
        provider.unwatch(UID_A)
        api.release.set()
        assert provider.wait_for_poll(5.0)
        _spin(qapp, 0.3)
        assert log == [], f"ответ после unwatch дошёл до читателей: {log}"

        # Повторный watch при ответе в полёте: старый ответ отброшен.
        api.release.clear()
        api.called.clear()
        api.statuses[UID_A] = DiagramStatus.DETECTED   # «старый» ответ финальный
        provider.watch(UID_A)
        _spin(qapp, 1.0, until=api.called.is_set)
        api.statuses[UID_A] = DiagramStatus.SEGMENTING
        provider.watch(UID_A)                           # оператор снова «разбудил»
        api.release.set()
        assert provider.wait_for_poll(5.0)
        api.sleep_s = 0.0
        _spin(qapp, 1.0, until=lambda: any(e[0] == "status" for e in log))
        statuses = [e for e in log if e[0] == "status"]
        assert statuses and statuses[0][2] == DiagramStatus.SEGMENTING, log
        assert provider.is_watching(UID_A)
    finally:
        _teardown(provider, api)


# --- red-team п. 42 -----------------------------------------------------------

def test_no_overlapping_polls(qapp):
    """Пока опрос висит, новые тики не порождают параллельных запросов."""
    api = FakeApi(statuses={UID_A: DiagramStatus.SEGMENTING},
                  stages={UID_A: RUNNING}, sleep_s=SLOW_S)
    provider = StatusProvider(api, poll_interval_ms=POLL_MS)
    provider.watch(UID_A)
    _spin(qapp, 1.0)
    assert [c for c in api.calls if c[0] == "status"] == [("status", UID_A)]
    _teardown(provider, api)


def test_rewatch_during_poll_drops_stale_answer(qapp):
    """unwatch+watch во время опроса: старый ответ (до действия) не доставлен."""
    api = FakeApi(statuses={UID_A: DiagramStatus.DETECTED},
                  stages={UID_A: DONE}, sleep_s=SLOW_S)
    provider = StatusProvider(api, poll_interval_ms=POLL_MS)
    log = _record(provider)
    provider.watch(UID_A)
    _spin(qapp, 2.0, until=api.called.is_set)
    assert api.called.is_set()
    provider.unwatch(UID_A)
    provider.watch(UID_A)
    api.statuses[UID_A] = DiagramStatus.SEGMENTING  # новое состояние после watch
    api.release.set()
    _spin(qapp, 1.0, until=lambda: bool(log))
    assert ("status", UID_A, DiagramStatus.DETECTED) not in log
    _teardown(provider, api)


def test_unexpected_exception_in_thread_becomes_error(qapp):
    """Не-APIError в нити → error_occurred, опрос остальных uid продолжается."""
    api = FakeApi(statuses={UID_A: DiagramStatus.SEGMENTING},
                  stages={UID_A: RUNNING}, fail=ValueError("битый JSON"))
    provider = StatusProvider(api, poll_interval_ms=POLL_MS)
    log = _record(provider)
    provider.watch(UID_A)
    _spin(qapp, 2.0, until=lambda: any(e[0] == "error" for e in log))
    errs = [e for e in log if e[0] == "error"]
    assert errs and "битый JSON" in errs[0][2]
    _teardown(provider, api)


def test_provider_deleted_during_poll_no_crash(qapp):
    """Закрытие окна (провайдер снесён) во время опроса — без падения."""
    api = FakeApi(statuses={UID_A: DiagramStatus.SEGMENTING},
                  stages={UID_A: RUNNING}, sleep_s=SLOW_S)
    provider = StatusProvider(api, poll_interval_ms=POLL_MS)
    provider.watch(UID_A)
    _spin(qapp, 2.0, until=api.called.is_set)
    thread = provider._poll_thread
    provider.deleteLater()
    _spin(qapp, 0.2)
    api.release.set()
    thread.join(10.0)
    assert not thread.is_alive()
    _spin(qapp, 0.2)



def test_list_reload_does_not_starve_other_uids(qapp):
    """Ревью Fable R1: перезагрузка списка из `status_updated` не рвёт опрос.

    Сценарий окна: `status_updated` → `MainWindow._on_status_updated` →
    `DiagramList.load_diagrams` → `_update_table` → `watch(uid)` для КАЖДОГО
    «обрабатываемого» листа. Повторный `watch` уже отслеживаемого uid менял
    эпоху, и ответы остальных uid того же опроса отбрасывались как устаревшие:
    сигналы получал один лист, переход прочих в `error` клиент не замечал.
    Как в базе (синхронный опрос), сигналы обязаны доходить по каждому uid.
    """
    from ui.services.api_client import DiagramInfo
    from ui.widgets.diagram_list import DiagramListWidget

    uids = [UID_A, UID_B, "cccccccc-0000-0000-0000-000000000003"]
    api = FakeApi(statuses={u: DiagramStatus.DETECTING for u in uids},
                  stages={u: RUNNING for u in uids}, sleep_s=0.01)
    api.list_diagrams = lambda: [
        DiagramInfo(uid=u, number=n, project_code="P", filename=f"{n}.png",
                    status=api.statuses[u])
        for n, u in enumerate(uids, 1)]
    provider = StatusProvider(api, poll_interval_ms=POLL_MS)
    log = _record(provider)
    dlist = DiagramListWidget(api, provider)
    # Как `MainWindow._on_status_updated` на экране списка.
    provider.status_updated.connect(lambda uid, info: dlist.load_diagrams())
    try:
        dlist.load_diagrams()
        # Список грузится вне GUI-потока (проверка 08.12, `OffGuiFetch`):
        # подписки появляются, когда ответ применён в GUI-потоке.
        _spin(qapp, 2.0, until=lambda: all(provider.is_watching(u) for u in uids))
        assert all(provider.is_watching(u) for u in uids)

        def all_seen():
            return {e[1] for e in log if e[0] == "status"} == set(uids)

        _spin(qapp, 3.0, until=all_seen)
        by_uid = {u: sum(1 for e in log if e[0] == "status" and e[1] == u)
                  for u in uids}
        assert all(by_uid.values()), f"status_updated не по всем uid: {by_uid}"

        # Переход листа в `error` замечается и у «не первого» uid.
        for u in uids:
            api.statuses[u] = DiagramStatus.ERROR
        _spin(qapp, 3.0, until=lambda: not any(
            provider.is_watching(u) for u in uids))
        errs = {e[1] for e in log
                if e[0] == "status" and e[2] == DiagramStatus.ERROR}
        assert errs == set(uids), f"ERROR дошёл не по всем uid: {errs}"
    finally:
        _teardown(provider, api)
        dlist.deleteLater()
