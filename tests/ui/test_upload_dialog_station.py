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
def test_options_failure_gives_empty_lists_not_an_error(spy):
    assert spy.get_upload_options() == {"stations": [], "sheet_types": [],
                                        "designation_types": []}
