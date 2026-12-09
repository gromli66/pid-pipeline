# -*- coding: utf-8 -*-
"""Этап уже идёт — оператор видит текст сервера (решение Максима 08.12, Ф9).

Дверь по кнопке: сервер отвечает 409 с готовым русским текстом, клиент
показывает его по общему образцу ошибок API (`QMessageBox.warning` с
`exc.message`), а не «молча ничего не делает». Автоцепочка подтверждения:
сервер кладёт текст в поле `stage_busy` ответа — клиент показывает и его.
"""
import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest                                              # noqa: E402

pytest.importorskip("PySide6")

from PySide6.QtCore import QEvent                          # noqa: E402
from PySide6.QtWidgets import QApplication, QMessageBox    # noqa: E402

import ui.widgets.diagram_workspace as dw                  # noqa: E402
from ui.services.api_client import APIError, DiagramStatus  # noqa: E402
from tests.ui.test_ocr_restart_asks import (               # noqa: E402
    UID, FakeAPI, FakeMsgBox, FakeStatusProvider, _click_ocr,
)

BUSY = ("Этап «Распознавание текста (OCR)» этого листа уже идёт с 14:15 UTC "
        "(3 мин). Повторный запуск не поставлен. Дождитесь окончания; если "
        "этап завис — повторить можно после 15:25 UTC (через 67 мин) или "
        "откатите этап.")


class BusyAPI(FakeAPI):
    def start_ocr(self, uid, **kw):
        raise APIError(BUSY, 409)

    def complete_simple_graph_validation(self, uid):
        return {"status": "validated_graph", "task_id": None,
                "stage_busy": [{"stage": "ocr", "message": BUSY}]}

    def get_ocr_status(self, uid):
        return {"has_ocr_result": self.has_ocr_result, "rerun_blocked": None}

    def fetch_cvat_annotations(self, uid):
        return {"status": "validated_bbox", "annotation_count": 3,
                "segmentation_task_id": None,
                "stage_busy": [{"stage": "segmentation", "message": BUSY}]}


@pytest.fixture(scope="module")
def qapp():
    return QApplication.instance() or QApplication([])


@pytest.fixture
def ws(qapp, monkeypatch):
    FakeMsgBox.calls = []
    FakeMsgBox.answer = QMessageBox.StandardButton.Yes
    monkeypatch.setattr(dw, "QMessageBox", FakeMsgBox)
    api = BusyAPI(DiagramStatus.OCR_COMPLETED, True, [])
    w = dw.DiagramWorkspace(api, FakeStatusProvider())
    w.load_diagram(UID, "схема оператора")
    w._on_stages_updated(UID, [])
    yield w
    w._stop_ocr_poll()
    w.hide()
    w.setParent(None)
    w.deleteLater()
    QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)


def test_button_409_shows_server_text(ws):
    """Кнопка OCR на занятом этапе: окно с текстом сервера, бусина не «в процессе»."""
    ws._action_buttons["ocr"].setEnabled(True)
    _click_ocr(ws)
    warnings = [c for c in FakeMsgBox.calls if c[0] == "warning"]
    assert warnings, f"оператор ничего не увидел: {FakeMsgBox.calls}"
    assert BUSY in warnings[-1][2]
    assert not getattr(ws, "_ocr_rerunning", False)


def test_auto_chain_busy_shows_server_text(ws):
    """Подтверждение графа: OCR уже шёл — текст из `stage_busy` показан."""
    ws._on_simple_graph_confirmed()
    infos = [c for c in FakeMsgBox.calls if c[0] == "information"]
    assert ("information", "Этап уже идёт", BUSY) in infos


def test_no_busy_no_window(ws):
    assert ws._show_stage_busy({"status": "x", "stage_busy": []}) is False
    assert ws._show_stage_busy(None) is False
    assert not FakeMsgBox.calls


def test_cvat_confirm_busy_shows_server_text(ws):
    """Подтверждение разметки CVAT: сегментация уже шла — текст показан."""
    ws._on_cvat_confirmed()
    assert ("information", "Этап уже идёт", BUSY) in FakeMsgBox.calls


def test_rerun_blocked_has_its_own_title(ws):
    """Запрет повторного OCR — не «этап уже идёт» (red-team, круг 2)."""
    text = "Повторное распознавание недоступно: правки оператора."
    ws._show_stage_busy({"stage_busy": [
        {"stage": "ocr", "reason": "rerun_blocked", "message": text}]})
    assert ("information", "Распознавание текста не запущено", text) in FakeMsgBox.calls
    assert not any(c[1] == "Этап уже идёт" for c in FakeMsgBox.calls)
