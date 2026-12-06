"""Ревью Fable R1: отложенный (debounce) пересчёт подложки не должен
переживать «Сбросить к исходным».

Сценарий отказа: ползунок «Затемнение фона» → 10, в пределах
BG_DARKNESS_DEBOUNCE_MS — «Сбросить к исходным». Редактор получал 0.6 от
сброса, а затем взведённый старый таймер применял 0.1: подложка затемнена
на 10 %, настройка очищена, ползунок показывает 60.

UISettings подменяется на память: тест не пишет в реестр пользователя.
"""
import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest

pytest.importorskip("PySide6")

from PySide6.QtWidgets import QApplication, QSlider, QWidget   # noqa: E402
from PySide6.QtCore import QEvent                              # noqa: E402
from PySide6.QtTest import QTest                               # noqa: E402

from tests.ui.test_size_regulators import _MemSettings         # noqa: E402

UID = "pytest-bg-darkness-debounce-reset"


@pytest.fixture(scope="module")
def qapp():
    return QApplication.instance() or QApplication([])


@pytest.fixture
def mem_settings(monkeypatch):
    from ui.services.ui_settings import UISettings

    mem = _MemSettings()
    monkeypatch.setattr(UISettings, "_instance", mem)
    yield mem
    UISettings._instance = None


class _Ed:
    def __init__(self):
        self.calls = []

    def set_background_darkness(self, d):
        self.calls.append(d)


def _make_tab():
    from ui.widgets.appearance_panel import AppearanceMixin

    class _Tab(AppearanceMixin, QWidget):
        uid = UID

        def __init__(self):
            super().__init__()
            self.ed = _Ed()

        def _appearance_editor(self):
            return self.ed

    return _Tab()


def _wait_debounce():
    from ui.widgets.appearance_panel import BG_DARKNESS_DEBOUNCE_MS

    QTest.qWait(BG_DARKNESS_DEBOUNCE_MS * 4)


def test_reset_cancels_pending_bg_darkness(qapp, mem_settings):
    tab = _make_tab()
    tab.toggle_appearance_panel()
    slider = tab._appearance_panel.findChildren(QSlider)[0]

    slider.setValue(10)          # таймер debounce взведён
    tab.reset_appearance()       # сброс до истечения паузы
    _wait_debounce()

    assert tab.ed.calls == [0.6]
    assert not mem_settings.has_appearance(UID, "bg_darkness")
    assert [s.value() for s in tab._appearance_panel.findChildren(QSlider)] == [60]


def test_debounce_still_applies_after_reset(qapp, mem_settings):
    """После сброса новый ползунок работает: последнее значение уходит
    в редактор после паузы, ровно один раз."""
    tab = _make_tab()
    tab.toggle_appearance_panel()
    tab.reset_appearance()
    # Старые контролы удаляются через deleteLater — дождаться их удаления,
    # чтобы findChildren вернул только пересобранный ползунок.
    QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    tab.ed.calls.clear()

    slider = tab._appearance_panel.findChildren(QSlider)[0]
    slider.setValue(30)
    slider.setValue(20)
    _wait_debounce()

    assert tab.ed.calls == [0.2]
    assert mem_settings.get_appearance(UID, "bg_darkness", 60.0) == 20.0
