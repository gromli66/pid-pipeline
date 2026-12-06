"""Стык sw-p48 (подготовка листа вне GUI) ↔ sw-p49 (отмена хранит кусок).

Потоки правили одни и те же редакторы масок порознь: П48 перевёл загрузку на
`prepare_*_load` в рабочем потоке + `load_prepared` в GUI, П49 — стек отмены
на куски `region_undo`, которые пишут в `mask_image` НА МЕСТЕ. Red-team стыка:

* лист, подготовленный в другом потоке, после сборки сцены не держит буфер
  подготовки: подготовленный словарь удалён и собран сборщиком — действие и
  отмена дают побайтно исходную маску;
* смена листа через `load_prepared` при непустом стеке: стек пуст, отмена —
  ничего не делает и не пишет куски прежнего листа в новый (размеры разные);
* смена яркости подложки (П48: подложка не пересчитывается при той же яркости)
  между действием и отменой отмену не ломает.
"""
import gc
import os
import threading

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import numpy as np
import pytest

pytest.importorskip("PySide6")

from PySide6.QtWidgets import QApplication  # noqa: E402

from tests.ui.test_undo_region import (  # noqa: E402
    SQUARES_B,
    SQUARES_J,
    _act_pipe_erase,
    _act_square_fill,
    _blob_mask,
    _noise,
    _pipe_snap,
    _save_bgra,
    _snap,
    _square_snap,
)


@pytest.fixture(scope="module")
def qapp():
    return QApplication.instance() or QApplication([])


def _in_thread(fn, *args):
    box = {}

    def run():
        box["v"] = fn(*args)

    t = threading.Thread(target=run)
    t.start()
    t.join()
    return box["v"]


def _pipe_files(tmp_path, tag, h=900, w=1200):
    rng_img = _noise(2)[:h, :w].copy()
    orig = _save_bgra(rng_img, tmp_path / f"orig_{tag}.png")
    m = np.zeros((h, w, 4), dtype=np.uint8)
    m[:, :, 3] = 255
    m[100:h - 50:7, :, :3] = 255
    m[:, 50:w - 30:11, :3] = 255
    return orig, _save_bgra(m, tmp_path / f"skel_{tag}.png")


def test_pipe_prepared_in_thread_then_undo_bytes(qapp, tmp_path):
    from ui.editors.polyline_mask_editor import PolylineMaskEditor, prepare_pipe_load

    orig, skel = _pipe_files(tmp_path, "a")
    ed = PolylineMaskEditor()
    data = _in_thread(prepare_pipe_load, orig, skel, "", "")
    assert ed.load_prepared(data)
    del data
    gc.collect()

    before = _pipe_snap(ed)
    _act_pipe_erase(ed)
    assert _pipe_snap(ed) != before
    ed.set_background_darkness(0.7)
    ed.undo()
    assert _pipe_snap(ed) == before


def test_pipe_sheet_change_clears_undo(qapp, tmp_path):
    from ui.editors.polyline_mask_editor import PolylineMaskEditor, prepare_pipe_load

    ed = PolylineMaskEditor()
    assert ed.load_prepared(_in_thread(prepare_pipe_load, *_pipe_files(tmp_path, "a"), "", ""))
    _act_pipe_erase(ed)
    assert ed.undo_stack

    small = _pipe_files(tmp_path, "b", h=600, w=900)
    assert ed.load_prepared(_in_thread(prepare_pipe_load, *small, "", ""))
    assert not ed.undo_stack
    before = _pipe_snap(ed)
    ed.undo()
    assert _pipe_snap(ed) == before


def _square_files(tmp_path, tag):
    orig = _save_bgra(_noise(3), tmp_path / f"orig_{tag}.png")
    j = _save_bgra(_blob_mask(SQUARES_J), tmp_path / f"j_{tag}.png")
    b = _save_bgra(_blob_mask(SQUARES_B), tmp_path / f"b_{tag}.png")
    return orig, j, b


def test_square_prepared_in_thread_then_undo_bytes(qapp, tmp_path):
    from ui.editors.square_mask_editor import SquareMaskEditor, prepare_junction_load

    ed = SquareMaskEditor()
    data = _in_thread(prepare_junction_load, *_square_files(tmp_path, "a"))
    assert ed.load_prepared(data)
    del data
    gc.collect()
    ed.ensure_points()

    before = _square_snap(ed)
    _act_square_fill(ed)
    assert _square_snap(ed) != before
    ed.set_background_darkness(0.7)
    ed.undo()
    assert _square_snap(ed) == before

    # смена листа при непустом стеке
    _act_square_fill(ed)
    assert ed.undo_stack
    assert ed.load_prepared(_in_thread(prepare_junction_load, *_square_files(tmp_path, "b")))
    assert not ed.undo_stack
    snap = (_snap(ed.mask1_image), _snap(ed.mask2_image))
    ed.undo()
    assert (_snap(ed.mask1_image), _snap(ed.mask2_image)) == snap
