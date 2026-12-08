# -*- coding: utf-8 -*-
"""Кнопка распознавания на листе старого формата (п. 23 плана, Ф1-Д.2).

Пока привязка на листе в старом формате (позиционные `block_N`) и в ней есть
правки оператора, повторный OCR переставил бы блоки под привязками. Сервер
отказывает (`POST /ocr/start` -> 409), а клиент обязан не предлагать тупик:
кнопка серая и объясняет почему (`rerun_blocked` из `/ocr/status`).
"""
import os
import threading

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest                                              # noqa: E402

pytest.importorskip("PySide6")

from PySide6.QtCore import QEvent                          # noqa: E402
from PySide6.QtWidgets import QApplication, QMessageBox    # noqa: E402

import ui.widgets.diagram_workspace as dw                  # noqa: E402
from ui.services.api_client import DiagramStatus           # noqa: E402
from tests.ui.test_ocr_restart_asks import (               # noqa: E402
    UID, FakeAPI, FakeMsgBox, FakeStatusProvider, _click_ocr,
)

REASON = ("Повторное распознавание недоступно: привязка подписей на этом "
          "листе сделана в старом формате (привязок: 2).")


class BlockingAPI(FakeAPI):
    def __init__(self, *a, rerun_blocked=None, **kw):
        super().__init__(*a, **kw)
        self.rerun_blocked = rerun_blocked
        self.status_calls = 0
        self.status_threads = []

    def get_ocr_status(self, uid):
        self.status_calls += 1
        self.status_threads.append(threading.current_thread())
        return {"has_ocr_result": self.has_ocr_result,
                "rerun_blocked": self.rerun_blocked}


def _light(ws, status):
    """Зажечь кнопку и дождаться ответа /ocr/status из рабочего потока
    (хвост п. 23: запрос ушёл из GUI-потока, ответ перезажигает кнопку)."""
    ws._light_ocr_button(status)
    assert ws._ocr_status_fetch.wait(5)
    for _ in range(5):
        QApplication.processEvents()


@pytest.fixture(scope="module")
def qapp():
    return QApplication.instance() or QApplication([])


@pytest.fixture
def bench(qapp, monkeypatch):
    FakeMsgBox.calls = []
    FakeMsgBox.answer = QMessageBox.StandardButton.Yes
    monkeypatch.setattr(dw, "QMessageBox", FakeMsgBox)
    made = []

    def _make(status, rerun_blocked):
        api = BlockingAPI(DiagramStatus(status), True, [],
                          rerun_blocked=rerun_blocked)
        ws = dw.DiagramWorkspace(api, FakeStatusProvider())
        ws.load_diagram(UID, "схема оператора")
        ws._on_stages_updated(UID, [])
        made.append(ws)
        return ws, api

    yield _make
    for ws in made:
        ws._stop_ocr_poll()
        ws.hide()
        ws.setParent(None)
        ws.deleteLater()
    QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)


@pytest.mark.parametrize("status", ["validated_graph", "contours_validated",
                                    "ocr_bound", "completed"])
def test_button_is_grey_with_explanation_on_legacy_sheet(bench, status):
    ws, api = bench(status, REASON)
    _light(ws, DiagramStatus(status))
    btn = ws._action_buttons["ocr"]
    assert not btn.isEnabled()
    assert btn.toolTip() == REASON

    # Даже если кнопку зажгла общая ветка этапов, клик до сервера не доходит
    # и не задаёт вопроса «Перезапустить?» ради заведомого отказа.
    btn.setEnabled(True)
    _click_ocr(ws)
    assert api.started == []
    assert ("information", "Распознавание текста", REASON) in FakeMsgBox.calls
    assert not any(c[0] == "question" for c in FakeMsgBox.calls)


def test_button_is_green_on_v3_sheet(bench):
    ws, api = bench("ocr_bound", None)
    _light(ws, DiagramStatus.OCR_BOUND)
    btn = ws._action_buttons["ocr"]
    assert btn.isEnabled()
    assert btn.toolTip() == ""


def test_status_is_not_asked_in_the_gui_thread(bench):
    """Хвост п. 23: зажигание кнопки не ждёт сервер в GUI-потоке."""
    ws, api = bench("ocr_bound", REASON)
    ws._ocr_rerun_checked_at = None          # кеш устарел
    api.status_threads.clear()
    _light(ws, DiagramStatus.OCR_BOUND)
    assert api.status_threads, "запрос не ушёл"
    assert threading.main_thread() not in api.status_threads
    assert not ws._action_buttons["ocr"].isEnabled()   # ответ дошёл до кнопки


def test_status_is_not_asked_on_every_tick(bench):
    ws, api = bench("ocr_bound", None)
    before = api.status_calls
    for _ in range(20):
        ws._light_ocr_button(DiagramStatus.OCR_BOUND)
    assert api.status_calls - before <= 1


DIVERGED = ("Повторное распознавание недоступно: привязка подписей на этом "
            "листе сделана в старом формате (лист расходится с прежним OCR).")


class ForceableAPI(BlockingAPI):
    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self.forced = []

    def get_ocr_status(self, uid):
        out = super().get_ocr_status(uid)
        out["rerun_forceable"] = True
        return out

    def start_ocr(self, uid, force=False):
        self.forced.append(force)
        return super().start_ocr(uid)


@pytest.mark.parametrize("answer, started", [
    (QMessageBox.StandardButton.Yes, [True]),
    (QMessageBox.StandardButton.No, []),
])
def test_diverged_legacy_sheet_offers_confirmed_replacement(
        qapp, monkeypatch, answer, started):
    """Ревью Fable R2-1: лист лишь расходится с прежним OCR — кнопка
    зелёная, клик спрашивает «текст листа будет заменён» и шлёт force."""
    FakeMsgBox.calls = []
    FakeMsgBox.answer = answer
    monkeypatch.setattr(dw, "QMessageBox", FakeMsgBox)
    api = ForceableAPI(DiagramStatus("ocr_bound"), True, [],
                       rerun_blocked=DIVERGED)
    ws = dw.DiagramWorkspace(api, FakeStatusProvider())
    try:
        ws.load_diagram(UID, "схема оператора")
        ws._on_stages_updated(UID, [])
        _light(ws, DiagramStatus.OCR_BOUND)
        btn = ws._action_buttons["ocr"]
        assert btn.isEnabled()
        assert btn.toolTip() == DIVERGED
        _click_ocr(ws)
        questions = [c for c in FakeMsgBox.calls if c[0] == "question"]
        assert len(questions) == 1
        assert "заменён свежим OCR" in questions[0][2]
        assert api.forced == started
    finally:
        ws._stop_ocr_poll()
        ws.hide()
        ws.setParent(None)
        ws.deleteLater()
        QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
