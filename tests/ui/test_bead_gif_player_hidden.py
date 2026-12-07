# -*- coding: utf-8 -*-
"""Анимация этапа не крутится в скрытом плеере.

Замер 07.12 (py-spy, набор `tests/ui` одним процессом): GUI-поток секундами
стоял в декодере GIF (`QMovie` → `qgif.dll`) — плееры невидимых рабочих
областей продолжали анимацию. У оператора то же самое делают вкладки, которые
сейчас не на экране. Инвариант: скрытый плеер кадры не листает, показанный —
листает, видимое поведение прежнее.
"""
from __future__ import annotations

import os
import time
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest

pytest.importorskip("PySide6")

from PySide6.QtGui import QMovie                                  # noqa: E402
from PySide6.QtWidgets import QApplication                        # noqa: E402

GIF = Path(__file__).resolve().parents[2] / "ui/resources/beads/pid_contours.gif"


@pytest.fixture(scope="module")
def qapp():
    return QApplication.instance() or QApplication([])


def _spin(qapp, seconds):
    end = time.perf_counter() + seconds
    while time.perf_counter() < end:
        qapp.processEvents()
        time.sleep(0.01)


def _player(qapp):
    from ui.widgets.bead_gif_player import BeadGifPlayer
    if not GIF.exists():
        pytest.skip("нет гифки этапа в ресурсах")
    p = BeadGifPlayer()
    p.resize(320, 240)
    return p


def test_hidden_player_does_not_animate(qapp):
    p = _player(qapp)
    try:
        p.set_gif(str(GIF))
        movie = p.movie()
        assert movie is not None and movie.frameCount() != 1
        frame = movie.currentFrameNumber()
        _spin(qapp, 0.6)
        assert movie.state() != QMovie.MovieState.Running
        assert movie.currentFrameNumber() == frame
    finally:
        p.deleteLater()


def test_shown_player_animates_and_pauses_on_hide(qapp):
    p = _player(qapp)
    try:
        p.set_gif(str(GIF))
        p.show()
        movie = p.movie()
        assert movie.state() == QMovie.MovieState.Running
        p.hide()
        assert movie.state() != QMovie.MovieState.Running
        p.show()
        assert movie.state() == QMovie.MovieState.Running
    finally:
        p.deleteLater()


def test_gif_set_while_shown_runs(qapp):
    p = _player(qapp)
    try:
        p.show()
        p.set_gif(str(GIF))
        assert p.movie().state() == QMovie.MovieState.Running
        p.set_gif(None)
        assert p.movie() is None
    finally:
        p.deleteLater()
