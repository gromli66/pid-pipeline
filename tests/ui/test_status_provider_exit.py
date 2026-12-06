# -*- coding: utf-8 -*-
"""П. 42, red-team: закрытие клиента во время опроса статуса.

Опрос идёт в фоновой нити (daemon). Её ответ уходит в GUI-поток сигналом
провайдера. На выходе клиента провайдер разрушают вместе с окном, а нить
может как раз возвращаться из сети (у реального сервера — до 60 с × повтор).

До правки единственной защитой был перехват `RuntimeError` на `emit` —
то есть нить ОБРАЩАЛАСЬ к уже снесённому (или сносимому в этот момент
в GUI-потоке) объекту Qt. Замер (`SWARM_REPORT.md`): 52 прогона настоящего
клиента в отдельном процессе, падений 0 — но в одном из них ответ пришёл
после сноса провайдера, и уцелели мы только на перехвате. Гонка «проверка
→ emit» против разрушения в другом потоке недетерминирована; правка делает
её невозможной: выход (`aboutToQuit`) и снос (`destroyed`) закрывают
провайдер под замком, нить проверяет закрытие под тем же замком и после
закрытия не испускает ничего.

Задержка — `threading.Event`, не стенные часы (PROTOCOL §3).
"""
import os
import subprocess
import sys
import threading
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest                                              # noqa: E402

pytest.importorskip("PySide6")

from PySide6.QtCore import Qt                              # noqa: E402
from PySide6.QtWidgets import QApplication                 # noqa: E402

from ui.services.api_client import DiagramStatus           # noqa: E402
from ui.services.status_provider import StatusProvider     # noqa: E402
from tests.ui.test_status_provider_thread import (         # noqa: E402
    RUNNING, UID_A, FakeApi, _spin, qapp,                  # noqa: F401
)

REPO_ROOT = Path(__file__).resolve().parents[2]
HOLD_S = 30.0


def _hold_api():
    api = FakeApi(statuses={UID_A: DiagramStatus.SEGMENTING},
                  stages={UID_A: RUNNING}, sleep_s=HOLD_S)
    return api


def _spy(provider):
    """Испускания нити — прямой связью, в той нити, что испускает."""
    seen = []
    provider._poll_result.connect(lambda *a: seen.append(threading.get_ident()),
                                  Qt.ConnectionType.DirectConnection)
    return seen


def test_about_to_quit_closes_provider_before_answer(qapp):
    """Выход клиента во время опроса: ответ, вернувшийся после `aboutToQuit`,
    не испускается вовсе — нить объекта Qt больше не трогает."""
    api = _hold_api()
    provider = StatusProvider(api, poll_interval_ms=50)
    seen = _spy(provider)
    provider.watch(UID_A)
    _spin(qapp, 2.0, until=api.called.is_set)
    thread = provider._poll_thread
    assert thread is not None and thread.is_alive()

    QApplication.instance().aboutToQuit.emit()       # выход клиента
    api.release.set()                                 # сервер ответил
    thread.join(HOLD_S)
    assert not thread.is_alive()
    assert seen == [], "после выхода нить испустила ответ в провайдер"
    assert not provider._timer.isActive(), "таймер опроса жив после выхода"
    provider.deleteLater()
    _spin(qapp, 0.1)


def test_destroyed_closes_provider_before_answer(qapp):
    """Провайдер снесён (окно закрыли без выхода) во время опроса: нить
    не трогает снесённый объект — ни испускания, ни `RuntimeError`."""
    api = _hold_api()
    provider = StatusProvider(api, poll_interval_ms=50)
    seen = _spy(provider)
    closed = []
    provider.destroyed.connect(lambda *_: closed.append(provider._closed.is_set()))
    provider.watch(UID_A)
    _spin(qapp, 2.0, until=api.called.is_set)
    thread = provider._poll_thread
    closed_flag = provider._closed
    provider.deleteLater()
    QApplication.sendPostedEvents(None, 52)          # QEvent.DeferredDelete
    api.release.set()
    thread.join(HOLD_S)
    assert not thread.is_alive()
    assert closed_flag.is_set(), "снос провайдера его не закрыл"
    assert seen == []


def test_poll_after_shutdown_does_not_start(qapp):
    api = _hold_api()
    api.release.set()
    provider = StatusProvider(api, poll_interval_ms=50)
    provider.watch(UID_A)
    provider.shutdown()
    provider._poll()
    assert provider._poll_thread is None, "опрос начался после закрытия"
    provider.deleteLater()
    _spin(qapp, 0.1)


SCENARIO = r'''
import os, sys, threading, time
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, {root!r})
from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QApplication, QMessageBox
import ui.main as m
import ui.services.prtx_license as pl
import ui.windows.main_window as mw
from ui.services.api_client import DiagramStatus, DiagramStatusInfo

ENTERED, GATE = threading.Event(), threading.Event()
DELAY = {delay!r}

class FakeDiagram:
    def __init__(self, status):
        self.status, self.error_stage = status, None
        self.project_code = "thermohydraulics"

class API:
    def __init__(self, *a, **kw): self.base_url = "http://fake"
    def health_check(self): return True
    def list_projects(self): return [{{"code": "thermohydraulics", "name": "ТГ"}}]
    def list_diagrams(self, *a, **kw): return []
    def get_diagram(self, uid): return FakeDiagram(DiagramStatus.UPLOADED)
    def get_ocr_status(self, uid): return {{"has_ocr_result": False}}
    def get_status(self, uid):
        ENTERED.set()
        GATE.wait(60)
        time.sleep(DELAY)
        return DiagramStatusInfo(status=DiagramStatus.SEGMENTING)
    def get_stages(self, uid): return [{{"stage_type": "seg", "status": "running"}}]
    def close(self): pass

class FakeMsgBox:
    StandardButton = QMessageBox.StandardButton
    question = classmethod(lambda cls, *a, **k: cls.StandardButton.Yes)
    warning = classmethod(lambda cls, *a, **k: cls.StandardButton.Ok)
    critical = classmethod(lambda cls, *a, **k: cls.StandardButton.Ok)
    information = classmethod(lambda cls, *a, **k: cls.StandardButton.Ok)

class OkReport:
    ok = True
    first_problem = None

class BootApp(QApplication):
    def exec(self):
        QTimer.singleShot(0, self._play)
        QTimer.singleShot(60000, self.quit)
        return super().exec()
    def _play(self):
        win = [w for w in self.topLevelWidgets() if type(w).__name__ == "MainWindow"][0]
        sp = win.status_provider
        sp.watch("aaaaaaaa-0000-0000-0000-000000000001")
        sp._poll()
        assert ENTERED.wait(30), "опрос не пошёл"
        self.aboutToQuit.connect(GATE.set)   # сервер отвечает в момент выхода
        win.close()

mw.APIClient = API
mw.QMessageBox = FakeMsgBox
pl.diagnose_local = lambda: OkReport()
m.QApplication = BootApp
try:
    m.main()
except SystemExit as exc:
    if exc.code:
        raise
'''


@pytest.mark.parametrize("delay", [0.0, 0.02])
def test_closing_client_during_poll(tmp_path, delay):
    """Настоящий клиент: опрос в полёте, окно закрыто, сервер отвечает
    в момент выхода — процесс выходит с 0, и ответ не испускается."""
    script = tmp_path / "close_during_poll.py"
    script.write_text(SCENARIO.format(root=str(REPO_ROOT), delay=delay),
                      encoding="utf-8")
    logs = tmp_path / "logs"
    proc = subprocess.run(
        [sys.executable, "-X", "utf8", str(script)],
        cwd=str(REPO_ROOT), capture_output=True, text=True, encoding="utf-8",
        errors="replace", timeout=180,
        env=dict(os.environ, QT_QPA_PLATFORM="offscreen", PID_LOG_DIR=str(logs),
                 PYTHONPATH=str(REPO_ROOT), PYTHONIOENCODING="utf-8"),
    )
    log_file = logs / "client.log"
    log = log_file.read_text(encoding="utf-8") if log_file.exists() else ""
    assert proc.returncode == 0, f"rc={proc.returncode:#x}\n{proc.stderr[-2000:]}"
    assert "некуда отдать" not in log, "нить испустила ответ в снесённый провайдер"
    assert "опрос статуса остановлен" in log, log[-2000:]
