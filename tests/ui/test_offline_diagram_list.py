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
"""
import os
import threading
import time

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest                                              # noqa: E402

pytest.importorskip("PySide6")

from PySide6.QtCore import QEvent, QEventLoop, QObject, QTimer, Signal  # noqa: E402
from PySide6.QtWidgets import QApplication, QMessageBox    # noqa: E402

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
#: Период проверки связи в наборе — короткий, чтобы её видеть.
CHECK_MS = 50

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
        self.in_flight = 0
        self.max_in_flight = 0
        self._lock = threading.Lock()

    def health_check(self):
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
    """Пять кликов «Обновить» во время загрузки — один запрос в полёте."""
    window.api.down = True
    for _ in range(5):
        window._on_refresh()
        _spin(qapp, 0.05)
    assert window.api.max_in_flight == 1, (
        f"параллельных загрузок: {window.api.max_in_flight}")
    calls_during = window.api.list_calls
    _spin(qapp, HANG_S + 2.0, until=lambda: _messages(window.status_log))
    _spin(qapp, 0.3)
    # После ОТКАЗА повтор не ставится: к упавшему API — только по клику.
    assert window.api.list_calls == calls_during, (
        f"после отказа ушёл ещё запрос: {window.api.list_calls}")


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
