# -*- coding: utf-8 -*-
"""Список диаграмм и значок «API» при остановленном сервере (проверка 08.12).

Зачем. Со стендом, у которого остановлен API:

1. `DiagramListWidget.load_diagrams()` звал `list_diagrams()` прямо в
   GUI-потоке («← Назад», «🔄 Обновить»): окно не отвечало ~14 с (4 попытки
   связи с паузами 1/2/4 с), потом — модальное «Не удалось загрузить список».
2. Значок `connection_label` проверялся один раз на старте: API упал —
   значок так и оставался «🟢 API».

Проверяется на ДАННЫХ окна: сколько длился вызов из GUI-потока, наибольшая
задержка зонда-таймера, что в таблице, что в строке статуса, был ли модальный
диалог, текст значка, сколько раз фейковый сервер спросили о списке.

Фейковый сервер «лежит» так, как лежит настоящий: запрос списка долго
не отвечает (повторы клиента), затем `APIError` без кода ответа;
`health_check` отвечает `False`.

Red-team ветки (08.12): значок — по исходам обычных запросов, `/health` —
только при молчании и не чаще периода; отложенная перезагрузка переживает
отказ; защита закрытия `OffGuiFetch` (выход клиента, закрытие окна, ответ в
очереди) — тесты падают, если её снять.
"""
import os
import threading
import time
import types

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest                                              # noqa: E402

pytest.importorskip("PySide6")

from PySide6.QtCore import QEvent, QEventLoop, QObject, Qt, QTimer, Signal  # noqa: E402
from PySide6.QtWidgets import QApplication, QMessageBox    # noqa: E402

import ui.services.off_gui as off_gui                     # noqa: E402
import ui.widgets.diagram_list as dl                       # noqa: E402
import ui.windows.main_window as mw                        # noqa: E402
from ui.services.api_client import (                       # noqa: E402
    APIError, DiagramInfo, DiagramStatus,
)

#: Сколько фейковый сервер «держит» запрос списка (повторы клиента).
HANG_S = 3.0
#: Потолок вызова из GUI-потока (условие задачи: ~100 мс).
MAX_CALL_S = 0.1
#: Потолок задержки цикла Qt. Старый код замирал на HANG_S целиком; на
#: машине под нагрузкой планировщик сам даёт паузы зонда до десятых долей
#: секунды, поэтому предел мягче вызова, но в 6 раз ниже заморозки.
MAX_LAG_S = float(os.environ.get("A1_MAX_LAG_S", "0.5"))
#: Период таймера проверки связи в наборе — короткий, чтобы её видеть.
CHECK_MS = 50
#: Молчание обычных запросов, после которого уходит `/health` (в наборе).
IDLE_S = 0.05

UP, DOWN = "🟢 API", "🔴 API недоступен"


def _diagram(n, name):
    return DiagramInfo(uid=f"{n:08d}-0000-0000-0000-000000000000", number=n,
                       project_code="thermohydraulics", filename=name,
                       status=DiagramStatus.COMPLETED)


class FakeAPI:
    """Сервер с рубильником: `down=True` — лежит, как стенд 08.12."""

    def __init__(self, *args, **kwargs):
        self.base_url = "http://fake"
        self.down = False
        self.items = [_diagram(1, "старый.png")]
        self.hang_s = HANG_S
        self.release = threading.Event()     # досрочно «разбудить» сервер
        self.list_calls = 0
        self.health_calls = []               # time.perf_counter() каждого вызова
        self.in_flight = 0
        self.max_in_flight = 0
        self._lock = threading.Lock()

    def health_check(self):
        self.health_calls.append(time.perf_counter())
        return not self.down

    def list_projects(self):
        if self.down:
            raise APIError("Connection failed after 4 attempts: refused")
        return [{"code": "thermohydraulics", "name": "Термогидравлика"}]

    def list_diagrams(self, *a, **kw):
        with self._lock:
            self.list_calls += 1
            self.in_flight += 1
            self.max_in_flight = max(self.max_in_flight, self.in_flight)
        try:
            if self.down:
                self.release.wait(self.hang_s)
                raise APIError("Connection failed after 4 attempts: refused")
            return list(self.items)
        finally:
            with self._lock:
                self.in_flight -= 1

    def close(self):
        pass


class FakeStatusProvider(QObject):
    status_updated = Signal(str, object)
    stages_updated = Signal(str, object)
    error_occurred = Signal(str, str)

    def __init__(self, *args, **kwargs):
        super().__init__()

    def watch(self, uid):
        pass

    def unwatch(self, uid):
        pass

    def unwatch_all(self):
        pass

    def is_watching(self, uid):
        return True


class FakeMsgBox:
    """Модальный диалог в наборе — утверждение о факте, не висяк (`PROTOCOL §5`)."""

    StandardButton = QMessageBox.StandardButton
    calls = []

    @classmethod
    def warning(cls, *args, **kwargs):
        cls.calls.append(("warning", args[2] if len(args) > 2 else ""))
        return cls.StandardButton.Ok

    @classmethod
    def question(cls, *args, **kwargs):
        cls.calls.append(("question", ""))
        return cls.StandardButton.No


@pytest.fixture(scope="module")
def qapp():
    return QApplication.instance() or QApplication([])


def _spin(qapp, seconds, until=None):
    """Крутить цикл Qt; вернуть наибольшую задержку зонда-таймера."""
    gaps = []
    last = [time.perf_counter()]

    def tick():
        now = time.perf_counter()
        gaps.append(now - last[0])
        last[0] = now

    probe = QTimer()
    probe.setInterval(20)
    probe.timeout.connect(tick)
    probe.start()
    loop = QEventLoop()
    QTimer.singleShot(int(seconds * 1000), loop.quit)
    checker = None
    if until is not None:
        checker = QTimer()
        checker.setInterval(10)
        checker.timeout.connect(lambda: until() and loop.quit())
        checker.start()
    loop.exec()
    probe.stop()
    if checker is not None:
        checker.stop()
    gaps.append(time.perf_counter() - last[0])
    return max(gaps)


def _rows(win):
    table = win.diagram_list.table
    return [table.item(r, 0).text() for r in range(table.rowCount())]


def _loading(win):
    """Загрузка списка в полёте (у синхронного кода её не бывает)."""
    return getattr(win.diagram_list, "is_loading", lambda: False)()


def _messages(log):
    return [m for m in log if "Не удалось загрузить список" in m]


@pytest.fixture
def window(qapp, monkeypatch):
    """Окно на поддельном сервере; стартовая загрузка уже прошла (API жив)."""
    FakeMsgBox.calls = []
    api = FakeAPI()
    monkeypatch.setattr(mw, "APIClient", lambda *a, **k: api)
    monkeypatch.setattr(mw, "StatusProvider", FakeStatusProvider)
    monkeypatch.setattr(mw, "QMessageBox", FakeMsgBox)
    monkeypatch.setattr(dl, "QMessageBox", FakeMsgBox)
    monkeypatch.setattr(mw.MainWindow, "CONNECTION_CHECK_MS", CHECK_MS,
                        raising=False)
    monkeypatch.setattr(mw.MainWindow, "CONNECTION_IDLE_S", IDLE_S,
                        raising=False)

    win = mw.MainWindow()
    win.api = api
    win.status_log = []
    win.statusbar.messageChanged.connect(
        lambda m: m and win.status_log.append(m))
    win.show()
    _spin(qapp, 3.0, until=lambda: _rows(win) == ["старый.png"]
          and win.connection_label.text() == UP)
    assert _rows(win) == ["старый.png"], "стартовая загрузка списка не прошла"
    assert win.connection_label.text() == UP
    yield win
    api.down = False
    api.release.set()
    win.hide()
    win.deleteLater()
    QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    # Нити фейка будятся `release`; ответ после сноса не испускается.
    time.sleep(0.05)


# ── 1. API лежит ──────────────────────────────────────────────────────────

@pytest.mark.parametrize("gesture", ["refresh", "back_to_list"])
def test_list_load_without_api_does_not_freeze_the_window(window, qapp, gesture):
    """«Обновить» / «← Назад» без API: окно живое, прежний список, без модалки."""
    window.api.down = True

    t0 = time.perf_counter()
    if gesture == "refresh":
        window._on_refresh()
    else:
        window._on_back_to_list()
    call_s = time.perf_counter() - t0
    assert call_s < MAX_CALL_S, (
        f"«{gesture}» держал GUI-поток {call_s:.2f} с — загрузка списка "
        f"идёт в GUI-потоке")

    lag = _spin(qapp, HANG_S + 2.0, until=lambda: _messages(window.status_log))
    assert lag < MAX_LAG_S, f"цикл Qt стоял {lag:.2f} с, пока сервер молчал"
    assert _messages(window.status_log), (
        f"отказ не дошёл до строки статуса: {window.status_log}")
    assert not [c for c in FakeMsgBox.calls if c[0] == "warning"], (
        f"модальное окно на отказе связи: {FakeMsgBox.calls}")
    assert _rows(window) == ["старый.png"], "прежний список пропал с экрана"


def test_indicator_turns_red_when_api_goes_down(window, qapp):
    """Значок следит за API весь сеанс, а не только на старте."""
    window.api.down = True
    _spin(qapp, 2.0, until=lambda: window.connection_label.text() == DOWN)
    assert window.connection_label.text() == DOWN, (
        f"API лежит, а значок: {window.connection_label.text()!r}")


def test_health_check_runs_off_the_gui_thread(window, qapp):
    """Проверка связи — в фоновой нити: медленный `/health` окно не держит."""
    seen = []
    release = threading.Event()

    def slow_health():
        seen.append(threading.current_thread() is threading.main_thread())
        release.wait(HANG_S)
        return False

    window.api.health_check = slow_health
    try:
        lag = _spin(qapp, 1.0)
    finally:
        release.set()
    assert seen, "проверка связи не запускалась"
    assert not any(seen), "health_check звался в GUI-потоке"
    assert lag < MAX_LAG_S, f"цикл Qt стоял {lag:.2f} с на проверке связи"


def test_repeated_clicks_do_not_start_parallel_loads(window, qapp):
    """Пять кликов «Обновить» во время загрузки — один запрос в полёте.

    Просьбы, пришедшие в полёте, дают после ответа ровно ОДНУ догрузку и
    после отказа (ревью ветки 08.12), но не цепочку к упавшему API.
    """
    window.api.down = True
    window.api.hang_s = 0.5
    for _ in range(5):
        window._on_refresh()
        _spin(qapp, 0.05)
    assert window.api.max_in_flight == 1, (
        f"параллельных загрузок: {window.api.max_in_flight}")
    calls_during = window.api.list_calls
    _spin(qapp, 5.0, until=lambda: len(_messages(window.status_log)) >= 2)
    _spin(qapp, 0.8)
    assert window.api.max_in_flight == 1
    assert window.api.list_calls == calls_during + 1, (
        f"запросов после отказа: {window.api.list_calls - calls_during} "
        f"(ждали одну догрузку)")


def test_click_during_successful_load_reloads_once(window, qapp):
    """Просьба во время успешной загрузки — ровно одна догрузка после неё."""
    gate = threading.Event()
    real = window.api.list_diagrams

    def gated(*a, **kw):
        gate.wait(5.0)
        return real(*a, **kw)

    window.api.list_diagrams = gated
    before = window.api.list_calls
    window._on_refresh()
    for _ in range(3):
        window._on_refresh()
    window.api.items = [_diagram(2, "новый.png")]
    gate.set()
    _spin(qapp, 2.0, until=lambda: window.api.list_calls - before >= 2
          and not _loading(window))
    _spin(qapp, 0.2)
    assert window.api.list_calls - before == 2, (
        f"запросов: {window.api.list_calls - before} (ждали 2)")
    assert window.api.max_in_flight == 1
    assert _rows(window) == ["новый.png"]


# ── 2. API вернулся ───────────────────────────────────────────────────────

def test_api_back_list_loads_and_indicator_turns_green(window, qapp):
    window.api.down = True
    window._on_refresh()
    _spin(qapp, HANG_S + 2.0, until=lambda: _messages(window.status_log)
          and window.connection_label.text() == DOWN)
    assert window.connection_label.text() == DOWN

    window.api.down = False
    window.api.items = [_diagram(1, "старый.png"), _diagram(2, "новый.png")]
    window._on_refresh()
    _spin(qapp, 2.0, until=lambda: len(_rows(window)) == 2
          and window.connection_label.text() == UP)
    assert sorted(_rows(window)) == ["новый.png", "старый.png"]
    assert window.connection_label.text() == UP


# ── 3. Окно закрыли, пока шла загрузка ────────────────────────────────────

def test_window_destroyed_during_load_gets_no_answer(qapp, monkeypatch):
    """Снос окна во время загрузки: нить уходит молча, процесс жив."""
    api = FakeAPI()
    monkeypatch.setattr(mw, "APIClient", lambda *a, **k: api)
    monkeypatch.setattr(mw, "StatusProvider", FakeStatusProvider)
    monkeypatch.setattr(dl, "QMessageBox", FakeMsgBox)
    win = mw.MainWindow()
    _spin(qapp, 2.0, until=lambda: api.list_calls >= 1
          and not _loading(win))

    api.down = True
    win.diagram_list.load_diagrams()
    fetch = getattr(win.diagram_list, "_list_fetch", None)
    assert fetch is not None, "загрузка списка идёт не в фоне"
    thread = fetch._thread
    assert thread is not None and thread.is_alive()
    loaded = []
    win.diagram_list.list_loaded.connect(lambda *a: loaded.append(a))
    win.deleteLater()
    QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    api.release.set()
    thread.join(5.0)
    assert not thread.is_alive()
    _spin(qapp, 0.2)
    assert loaded == [], f"ответ дошёл до снесённого окна: {loaded}"


def test_list_reloads_by_itself_when_api_comes_back(window, qapp):
    """Отказ, пока API лежал, — список догружается, когда значок зеленеет.

    Ревью ветки: удаление/клик во время отказа сбрасывались вместе с ним,
    и на экране оставался список времени отказа, пока оператор не нажмёт
    «Обновить» сам.
    """
    window.api.down = True
    window._on_refresh()
    _spin(qapp, HANG_S + 2.0, until=lambda: _messages(window.status_log)
          and window.connection_label.text() == DOWN)
    assert window.connection_label.text() == DOWN
    calls = window.api.list_calls

    window.api.items = [_diagram(3, "после-возврата.png")]
    window.api.down = False                  # без единого клика оператора
    _spin(qapp, 2.0, until=lambda: _rows(window) == ["после-возврата.png"])
    assert window.connection_label.text() == UP
    assert _rows(window) == ["после-возврата.png"]
    assert window.api.list_calls > calls


def test_answer_waiting_in_the_queue_is_still_in_flight(qapp):
    """`busy()` — до доставки ответа, а не до конца нити (ревью ветки).

    Нить уже кончилась, ответ лежит в очереди Qt: новый запрос в этом окне
    обогнал бы старый ответ, а просьба о догрузке сбрасывалась бы им.
    """
    from ui.services.off_gui import OffGuiFetch

    fetch = OffGuiFetch(lambda: 42, name="test-fetch")
    got = []
    fetch.finished.connect(lambda r, e: got.append((r, e)))
    try:
        assert fetch.start()
        assert fetch.wait(5.0)              # нить кончилась, очередь не крутили
        assert fetch.busy(), "ответ ещё в очереди, а запрос уже «не в полёте»"
        assert not fetch.start(), "второй запрос обогнал недоставленный ответ"
        _spin(qapp, 1.0, until=lambda: got)
        assert got == [(42, None)]
        assert not fetch.busy()
    finally:
        fetch.deleteLater()


# ── 4. Значок — по исходам запросов, `/health` — только при молчании ───────

def test_badge_follows_request_outcomes_without_health(window, qapp):
    """Отказ связи обычного запроса — красный, успех — зелёный; `/health`
    для этого не нужен (ревью ветки 08.12)."""
    window.CONNECTION_IDLE_S = 3600.0        # периодической проверки нет
    window.api.health_calls.clear()
    window.api.down = True
    window.api.hang_s = 0.2
    window._on_refresh()
    _spin(qapp, 3.0, until=lambda: window.connection_label.text() == DOWN)
    assert window.connection_label.text() == DOWN, (
        "отказ связи загрузки списка не перекрасил значок")

    window.api.down = False
    window._on_refresh()
    _spin(qapp, 3.0, until=lambda: window.connection_label.text() == UP)
    assert window.connection_label.text() == UP
    assert window.api.health_calls == [], (
        f"значок шёл через /health: {len(window.api.health_calls)} вызовов")


def test_http_error_answer_does_not_turn_badge_red(window, qapp):
    """Ответ API с ошибкой (5xx) — связь есть, значок не краснеет."""
    window.CONNECTION_IDLE_S = 3600.0

    def broken(*a, **kw):
        raise APIError("Internal server error", 500)

    window.api.list_diagrams = broken
    window._on_refresh()
    _spin(qapp, 2.0, until=lambda: _messages(window.status_log))
    assert _messages(window.status_log)
    assert window.connection_label.text() == UP


def test_periodic_health_only_when_idle_and_not_more_often(window, qapp):
    """`/health` — не чаще `CONNECTION_IDLE_S` и только без обычных запросов."""
    idle = 0.3
    window.CONNECTION_IDLE_S = idle
    calls = window.api.health_calls
    calls.clear()
    _spin(qapp, 1.6)
    assert 1 <= len(calls) <= int(1.6 / idle) + 1, (
        f"/health за 1.6 с при пороге {idle} с: {len(calls)}")
    gaps = [b - a for a, b in zip(calls, calls[1:])]
    assert all(g >= idle * 0.9 for g in gaps), f"интервалы /health: {gaps}"

    # Запросы идут (список перезагружается чаще порога) — /health нет.
    calls.clear()
    deadline = time.perf_counter() + 1.2
    while time.perf_counter() < deadline:
        window._on_refresh()
        _spin(qapp, 0.1)
    assert calls == [], f"/health при живых запросах: {len(calls)}"


# ── 5. Отложенная перезагрузка переживает отказ ───────────────────────────

def test_reload_request_survives_the_failure_of_the_request_in_flight(qapp):
    """Порядок red-team: API лежит → запрос в полёте → API поднялся, окно
    просит перезагрузку (`came_back`) → старый запрос падает. Просьба не
    теряется: ровно одна догрузка, на экране свежий список."""
    api = FakeAPI()
    api.down = True
    api.hang_s = 10.0
    w = dl.DiagramListWidget(api_client=api,
                             status_provider=FakeStatusProvider())
    outcomes = []
    w.list_loaded.connect(lambda e: outcomes.append(e))
    try:
        w.load_diagrams()                         # обречённый запрос
        _spin(qapp, 2.0, until=lambda: api.in_flight == 1)
        assert api.in_flight == 1
        api.items = [_diagram(7, "после-возврата.png")]
        api.down = False                          # API поднялся
        w.load_diagrams()                         # просьба окна в полёте
        api.release.set()                         # старый запрос падает
        _spin(qapp, 3.0, until=lambda: len(outcomes) >= 2)
        _spin(qapp, 0.2)
        assert len(outcomes) == 2 and isinstance(outcomes[0], APIError), outcomes
        assert outcomes[1] is None, outcomes
        assert api.list_calls == 2, f"запросов: {api.list_calls} (ждали 2)"
        rows = [w.table.item(r, 0).text() for r in range(w.table.rowCount())]
        assert rows == ["после-возврата.png"], rows
    finally:
        api.release.set()
        w.deleteLater()
        QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)


# ── 6. Защита закрытия `OffGuiFetch` ──────────────────────────────────────

def _spy_done(fetch):
    """Испускал ли поток ответ вообще (шпион прямо в нити, мимо очереди)."""
    emitted = []
    fetch._done.connect(lambda *a: emitted.append(a),
                        Qt.ConnectionType.DirectConnection)
    return emitted


def test_close_window_with_load_in_flight_drops_the_answer(window, qapp):
    """Крестик окна при загрузке в полёте: ответ не испускается вовсе."""
    window.api.down = True
    window._on_refresh()
    fetch = window.diagram_list._list_fetch
    thread = fetch._thread
    assert thread is not None and thread.is_alive()
    emitted = _spy_done(fetch)
    loaded = []
    window.diagram_list.list_loaded.connect(lambda e: loaded.append(e))

    assert window.close(), "окно не закрылось"
    window.api.release.set()
    thread.join(5.0)
    assert not thread.is_alive()
    _spin(qapp, 0.3)
    assert emitted == [], "нить испустила ответ после закрытия окна"
    assert loaded == [], f"ответ дошёл до закрытого окна: {loaded}"


class _FakeApp(QObject):
    aboutToQuit = Signal()


def test_about_to_quit_with_request_in_flight_drops_the_answer(qapp, monkeypatch):
    """Выход клиента (`aboutToQuit` → `shutdown`) при запросе в полёте."""
    app = _FakeApp()
    monkeypatch.setattr(off_gui, "QCoreApplication",
                        types.SimpleNamespace(instance=lambda: app))
    gate = threading.Event()
    fetch = off_gui.OffGuiFetch(lambda: gate.wait(5.0) and 42, name="t-quit")
    got = []
    fetch.finished.connect(lambda r, e: got.append((r, e)))
    emitted = _spy_done(fetch)
    try:
        assert fetch.start()
        app.aboutToQuit.emit()
        gate.set()
        assert fetch.wait(5.0)
        _spin(qapp, 0.3)
        assert emitted == [], "нить испустила ответ после aboutToQuit"
        assert got == [], f"ответ дошёл после выхода клиента: {got}"
        assert not fetch.start(), "после выхода клиента запрос ушёл снова"
    finally:
        gate.set()
        fetch.deleteLater()


def test_shutdown_drops_an_answer_already_in_the_queue(qapp):
    """Нить кончилась, ответ в очереди Qt, затем выход — ответ не доставлен."""
    fetch = off_gui.OffGuiFetch(lambda: 42, name="t-queued")
    got = []
    fetch.finished.connect(lambda r, e: got.append((r, e)))
    try:
        assert fetch.start()
        assert fetch.wait(5.0)                    # ответ лежит в очереди
        fetch.shutdown()
        _spin(qapp, 0.3)
        assert got == [], f"ответ из очереди доставлен после выхода: {got}"
        assert not fetch.busy()
    finally:
        fetch.deleteLater()


# ── 7. Флаг «в полёте» не залипает ────────────────────────────────────────

def test_base_exception_in_request_is_delivered_and_unlocks(qapp):
    """`SystemExit` в нити — ответ с ошибкой, следующий запрос не заперт."""
    def boom():
        raise SystemExit("стоп в нити")

    fetch = off_gui.OffGuiFetch(boom, name="t-base-exc")
    got = []
    fetch.finished.connect(lambda r, e: got.append((r, e)))
    try:
        assert fetch.start()
        _spin(qapp, 2.0, until=lambda: got)
        assert len(got) == 1 and isinstance(got[0][1], SystemExit), got
        assert not fetch.busy(), "флаг «в полёте» залип после SystemExit"
        assert fetch.start(), "следующий запрос не начался"
        _spin(qapp, 2.0, until=lambda: len(got) == 2)
    finally:
        fetch.wait(5.0)
        fetch.deleteLater()


def test_thread_start_failure_unlocks(qapp, monkeypatch):
    """Нить не стартовала — флаг «в полёте» снят, следующий запрос пойдёт."""
    class _NoThread:
        def __init__(self, *a, **kw):
            pass

        def start(self):
            raise RuntimeError("can't start new thread")

    fetch = off_gui.OffGuiFetch(lambda: 1, name="t-no-thread")
    try:
        monkeypatch.setattr(off_gui.threading, "Thread", _NoThread)
        with pytest.raises(RuntimeError):
            fetch.start()
        assert not fetch.busy(), "флаг «в полёте» залип после сбоя старта нити"
        monkeypatch.undo()
        assert fetch.start()
        assert fetch.wait(5.0)
    finally:
        fetch.deleteLater()
