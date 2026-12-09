# -*- coding: utf-8 -*-
"""Галочка «Проверен полностью» (Ф1-Д.3): флаг ставит оператор, уходит он после
прошедшей двери «Подтвердить», и только если отличается от серверного."""
import threading
import time

import pytest

pytest.importorskip("PySide6")

from PySide6.QtWidgets import QApplication  # noqa: E402

from ui.services.api_client import APIError  # noqa: E402
from ui.widgets.verified_check import VerifiedCheck  # noqa: E402


@pytest.fixture(scope="module")
def qapp():
    return QApplication.instance() or QApplication([])


class _Api:
    def __init__(self, flags=None, fail=False):
        self.flags = dict(flags or {})
        self.fail = fail
        self.sent = []

    def get_verified(self, uid):
        return {"verified": self.flags}

    def set_verified(self, uid, layer, value):
        if self.fail:
            raise APIError("409: слой не подтверждён", 409)
        self.sent.append((layer, value))
        self.flags[layer] = value
        return {}


def _settle(check, qapp):
    assert check._fetch.wait(5)
    for _ in range(50):
        qapp.processEvents()


def test_load_shows_server_flag(qapp):
    check = VerifiedCheck("graph")
    check.load(_Api({"graph": True}), "u")
    _settle(check, qapp)
    assert check.isChecked()
    check.deleteLater()


def test_commit_sends_only_a_change(qapp):
    api = _Api({"graph": None})
    check = VerifiedCheck("graph")
    check.load(api, "u")
    _settle(check, qapp)
    assert check.commit(api, "u") is None and api.sent == []
    check.setChecked(True)
    assert check.commit(api, "u")
    assert api.sent == [("graph", True)]
    assert check.commit(api, "u") is None, "повтор того же — без запроса"
    check.setChecked(False)
    check.commit(api, "u")
    assert api.sent[-1] == ("graph", False)
    check.deleteLater()


def test_commit_failure_is_reported_not_raised(qapp):
    api = _Api(fail=True)
    check = VerifiedCheck("detection")
    check.setChecked(True)
    note = check.commit(api, "u")
    assert note and "не сохранена" in note
    check.deleteLater()


def test_client_without_method_is_ignored(qapp):
    check = VerifiedCheck("binding")
    check.load(object(), "u")
    assert not check.isChecked()
    check.deleteLater()


class _BadApi(_Api):
    def get_verified(self, uid):
        raise ValueError("Expecting value: line 1 column 1 (char 0)")   # не-JSON

    def set_verified(self, uid, layer, value):
        raise ValueError("Expecting value")


def test_non_json_reply_does_not_break_the_tab(qapp):
    check = VerifiedCheck("graph")
    check.load(_BadApi(), "u")
    _settle(check, qapp)
    assert not check.isChecked()
    check.setChecked(True)
    assert "не сохранена" in check.commit(_BadApi(), "u")
    check.deleteLater()


def test_hanging_server_does_not_block_tab_opening(qapp):
    """GET висит — `load` возвращается сразу (сеть вне GUI-потока)."""
    gate = threading.Event()

    class _Hang(_Api):
        def get_verified(self, uid):
            gate.wait(10)
            return {"verified": {"graph": True}}

    check = VerifiedCheck("graph")
    t0 = time.perf_counter()
    check.load(_Hang(), "u")
    assert time.perf_counter() - t0 < 0.5
    # оператор успел тронуть галочку — поздний ответ её не перебивает
    check.click()
    assert check.isChecked()
    check.click()
    gate.set()
    _settle(check, qapp)
    assert not check.isChecked()
    check.deleteLater()
