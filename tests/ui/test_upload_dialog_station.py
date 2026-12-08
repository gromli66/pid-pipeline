# -*- coding: utf-8 -*-
"""Диалог загрузки: станция, тип листа, тип обозначений (Ф1-Д.4, В10).

Проверяются данные: что диалог отдаёт и что API-клиент кладёт в форму.
«Не указано» не шлётся вовсе — сервер пишет NULL («станция неизвестна»);
старый сервер без `/upload-options` → пустые списки, загрузка как раньше.
"""
import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from ui.services.api_client import APIClient, APIError  # noqa: E402
from ui.widgets.upload_dialog import UploadDialog  # noqa: E402

PROJECTS = [{"code": "thermohydraulics", "name": "Термогидравлика"}]
OPTIONS = {
    "stations": ["station_a", "station_b"],
    "sheet_types": [{"code": "scan", "name": "Скан"}],
    "designation_types": [{"code": "kks", "name": "KKS"}],
}


@pytest.fixture
def qapp():
    return QApplication.instance() or QApplication([])


def test_default_is_unknown_station_and_no_types(qapp):
    dlg = UploadDialog(PROJECTS, options=OPTIONS)
    try:
        assert dlg.get_sheet_meta() == {"station": None, "sheet_type": None,
                                        "designation_type": None}
        assert [dlg.station_combo.itemData(i)
                for i in range(dlg.station_combo.count())] == [None, "station_a",
                                                               "station_b"]
    finally:
        dlg.deleteLater()


def test_chosen_values_are_returned_as_codes(qapp):
    dlg = UploadDialog(PROJECTS, options=OPTIONS)
    try:
        dlg.station_combo.setCurrentIndex(2)
        dlg.sheet_type_combo.setCurrentIndex(1)
        dlg.designation_combo.setCurrentIndex(1)
        assert dlg.get_sheet_meta() == {"station": "station_b", "sheet_type": "scan",
                                        "designation_type": "kks"}
        assert dlg.sheet_type_combo.itemText(1) == "Скан"
    finally:
        dlg.deleteLater()


def test_old_server_without_options_still_gives_a_dialog(qapp):
    dlg = UploadDialog(PROJECTS)
    try:
        assert dlg.get_sheet_meta() == {"station": None, "sheet_type": None,
                                        "designation_type": None}
        assert dlg.station_combo.count() == 1
    finally:
        dlg.deleteLater()


class _Spy(APIClient):
    def __init__(self, reply=None, error=None):   # без HTTP-клиента
        self.sent = []
        self._reply, self._error = reply, error

    def _request(self, method, endpoint, retries=None, **kwargs):
        self.sent.append((method, endpoint, kwargs))
        if self._error:
            raise self._error
        return self._reply


def test_unknown_station_is_not_sent_at_all(tmp_path):
    f = tmp_path / "s.png"
    f.write_bytes(b"x")
    spy = _Spy(reply={"uid": "u", "number": 1, "project_code": "p",
                      "status": "uploaded", "filename": "s.png"})
    spy.upload_diagram(f, "p", page=1, station=None, sheet_type=None,
                       designation_type=None)
    assert spy.sent[0][2]["data"] == {"project_code": "p", "page": "1"}


def test_chosen_station_goes_into_the_form(tmp_path):
    f = tmp_path / "s.png"
    f.write_bytes(b"x")
    spy = _Spy(reply={"uid": "u", "number": 1, "project_code": "p",
                      "status": "uploaded", "filename": "s.png"})
    spy.upload_diagram(f, "p", station="station_a", sheet_type="scan",
                       designation_type="kks")
    data = spy.sent[0][2]["data"]
    assert (data["station"], data["sheet_type"], data["designation_type"]) == (
        "station_a", "scan", "kks")


@pytest.mark.parametrize("spy", [
    _Spy(error=APIError("Not Found", 404)),
    _Spy(error=ValueError("not json")),
    _Spy(reply=["unexpected"]),
], ids=["old-server-404", "not-json", "not-a-dict"])
def test_options_failure_is_none_not_an_empty_list(spy):
    """Сбой — None («неизвестно»), а не пустые списки: честно пустой список
    сервера и сбой связи диалог обрабатывает по-разному (red-team, круг 2)."""
    assert spy.get_upload_options() is None


def test_honest_empty_list_is_lists_not_none():
    spy = _Spy(reply={"stations": [], "sheet_types": [], "designation_types": []})
    assert spy.get_upload_options() == {"stations": [], "sheet_types": [],
                                        "designation_types": []}


def test_station_removed_from_server_list_is_reset_loudly(qapp):
    dlg = UploadDialog(PROJECTS, options=OPTIONS)
    try:
        dlg.station_combo.setCurrentIndex(2)            # station_b
        dlg.set_options({"stations": ["station_a"], "sheet_types": OPTIONS["sheet_types"],
                         "designation_types": OPTIONS["designation_types"]})
        assert dlg.get_sheet_meta()["station"] is None
        assert "station_b" in dlg.meta_warn_label.text()
        assert not dlg.meta_warn_label.isHidden()
        # Строка станции не прячется, пока висит предупреждение.
        dlg.set_options({"stations": [], "sheet_types": [], "designation_types": []})
        assert not dlg.meta_warn_label.isHidden()
        # Оператор выбрал заново — предупреждение снято.
        dlg.station_combo.activated.emit(0)
        assert dlg.meta_warn_label.isHidden()
    finally:
        dlg.deleteLater()


def test_still_listed_choice_gives_no_warning(qapp):
    dlg = UploadDialog(PROJECTS, options=OPTIONS)
    try:
        dlg.station_combo.setCurrentIndex(2)
        dlg.set_options(OPTIONS)
        assert dlg.get_sheet_meta()["station"] == "station_b"
        assert dlg.meta_warn_label.isHidden()
    finally:
        dlg.deleteLater()


# ── Списки станций — вне GUI-потока (red-team Fable, шаг 3, круг 1) ─────────
#
# Было: `MainWindow._on_upload_clicked` звал `get_upload_options()` прямо в
# GUI-потоке — медленный/лежащий сервер держал окно таймаут × повторы до
# открытия диалога. Теперь диалог открывается сразу, списки доезжают в него.

import threading  # noqa: E402
import time  # noqa: E402

from PySide6.QtCore import QEvent, QEventLoop, QObject, QTimer, Signal  # noqa: E402

import ui.widgets.diagram_list as dl  # noqa: E402
import ui.windows.main_window as mw  # noqa: E402

#: Сколько «сервер» держит запрос списков (повторы клиента).
HANG_S = 3.0
#: Потолок от клика до открытия диалога (старый код ждал HANG_S).
MAX_OPEN_S = 0.5


class _FakeAPI:
    def __init__(self, options_error=None):
        self.base_url = "http://fake"
        self.release = threading.Event()
        self.options_error = options_error
        self.options_calls = 0

    def health_check(self):
        return True

    def list_projects(self):
        return [{"code": "thermohydraulics", "name": "Термогидравлика"}]

    def list_diagrams(self, *a, **kw):
        return []

    def get_upload_options(self):
        self.options_calls += 1
        self.release.wait(HANG_S)
        if self.options_error is not None:
            raise self.options_error
        return dict(OPTIONS)

    def close(self):
        pass


class _FakeStatusProvider(QObject):
    status_updated = Signal(str, object)
    stages_updated = Signal(str, object)
    error_occurred = Signal(str, str)

    def __init__(self, *a, **k):
        super().__init__()

    def watch(self, uid):
        pass

    def unwatch(self, uid):
        pass

    def unwatch_all(self):
        pass

    def is_watching(self, uid):
        return True


class _NoMsgBox:
    StandardButton = __import__("PySide6.QtWidgets", fromlist=["QMessageBox"]).QMessageBox.StandardButton
    calls = []

    @classmethod
    def warning(cls, *a, **k):
        cls.calls.append(a)
        return cls.StandardButton.Ok

    @classmethod
    def question(cls, *a, **k):
        cls.calls.append(a)
        return cls.StandardButton.No


def _spin(seconds, until):
    loop = QEventLoop()
    QTimer.singleShot(int(seconds * 1000), loop.quit)
    checker = QTimer()
    checker.setInterval(10)
    checker.timeout.connect(lambda: until() and loop.quit())
    checker.start()
    loop.exec()
    checker.stop()


def _window(monkeypatch, api, seen):
    monkeypatch.setattr(mw, "APIClient", lambda *a, **k: api)
    monkeypatch.setattr(mw, "StatusProvider", _FakeStatusProvider)
    monkeypatch.setattr(mw, "QMessageBox", _NoMsgBox)
    monkeypatch.setattr(dl, "QMessageBox", _NoMsgBox)

    def fake_exec(dialog):
        # Модальный цикл диалога: крутим события, пока списки не доедут
        # (или не выйдет срок), и отменяем — загрузка не нужна.
        seen["opened_at"] = time.perf_counter()
        seen["stations_at_open"] = dialog.station_combo.count()
        api.release.set()
        _spin(2.0, until=lambda: api.options_calls and dialog.station_combo.count() > 1)
        _spin(0.2, until=lambda: False)
        seen["meta"] = dialog.get_sheet_meta()
        seen["stations"] = [dialog.station_combo.itemData(i)
                            for i in range(dialog.station_combo.count())]
        seen["types"] = dialog.sheet_type_combo.count()
        return mw.QDialog.DialogCode.Rejected

    monkeypatch.setattr(mw.UploadDialog, "exec", fake_exec)
    return mw.MainWindow()


def _close(win, api):
    api.release.set()
    win.deleteLater()
    QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    time.sleep(0.05)


def test_upload_dialog_opens_at_once_and_stations_arrive_into_it(qapp, monkeypatch):
    api, seen = _FakeAPI(), {}
    win = _window(monkeypatch, api, seen)
    try:
        t0 = time.perf_counter()
        win._on_upload_clicked()
        assert seen["opened_at"] - t0 < MAX_OPEN_S, "диалог ждал списки в GUI-потоке"
        assert seen["stations_at_open"] == 1          # пока только «не указана»
        assert seen["stations"] == [None, "station_a", "station_b"]
        assert seen["types"] == 2
        assert seen["meta"]["station"] is None        # выбор оператора не подменён
    finally:
        _close(win, api)


@pytest.mark.parametrize("error", [ValueError("not json"), RuntimeError("defect")],
                         ids=["not-json", "defect"])
def test_options_failure_leaves_the_dialog_usable_without_station(qapp, monkeypatch, error):
    api, seen = _FakeAPI(options_error=error), {}
    win = _window(monkeypatch, api, seen)
    try:
        t0 = time.perf_counter()
        win._on_upload_clicked()
        assert seen["opened_at"] - t0 < MAX_OPEN_S
        assert seen["stations"] == [None]
        assert seen["meta"] == {"station": None, "sheet_type": None,
                                "designation_type": None}
        assert _NoMsgBox.calls == []                   # без модалки об ошибке
    finally:
        _close(win, api)


def test_failed_refresh_keeps_cache_and_the_operator_choice(qapp, monkeypatch):
    """Вторая загрузка: диалог с прошлым списком, оператор выбрал станцию,
    свежий запрос не удался (None) — выбор и кэш не трогаются (круг 2)."""
    api, seen = _FakeAPI(), {}
    win = _window(monkeypatch, api, seen)
    try:
        win._on_upload_clicked()                         # 1-й раз: списки в кэше
        assert seen["stations"] == [None, "station_a", "station_b"]

        api.release.clear()
        api.get_upload_options = lambda: (api.release.wait(HANG_S), None)[1]
        second = {}

        def exec_choose(dialog):
            dialog.station_combo.setCurrentIndex(1)      # station_a из прошлого списка
            api.release.set()
            _spin(2.0, until=lambda: not win._upload_options_fetch.busy())
            second["meta"] = dialog.get_sheet_meta()
            second["warn"] = dialog.meta_warn_label.text()
            return mw.QDialog.DialogCode.Rejected

        monkeypatch.setattr(mw.UploadDialog, "exec", exec_choose)
        win._on_upload_clicked()
        assert second["meta"]["station"] == "station_a"
        assert second["warn"] == ""
        assert win._upload_options["stations"] == ["station_a", "station_b"]
    finally:
        _close(win, api)
