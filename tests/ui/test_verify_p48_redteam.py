# -*- coding: utf-8 -*-
"""Проверка починки 07.12 (road/sw-p48), red-team: ложное «сохранено», run_off_gui, плитки."""
import os
import threading

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import numpy as np                                               # noqa: E402
import pytest                                                    # noqa: E402

pytest.importorskip("PySide6")

from PySide6.QtCore import QEvent, QPointF, QTimer, Qt           # noqa: E402
from PySide6.QtGui import QImage, QPainter                       # noqa: E402
from PySide6.QtWidgets import QApplication                       # noqa: E402

from tests.ui.test_tab_close_stops_threads import HOLD_S, qapp   # noqa: E402,F401
from tests.ui.test_mask_tabs_download_failure import (           # noqa: E402
    _junction_server, _pipe_server, dialogs, open_junction,      # noqa: F401
    open_pipe, rasters,                                          # noqa: F401
)
from tests.ui.test_mask_tabs_redteam import _edit, _open_tab     # noqa: E402

MASK_TABS = ("pipe", "junction")


def _png_alpha(data: bytes) -> np.ndarray:
    img = QImage.fromData(data).convertToFormat(QImage.Format.Format_ARGB32)
    arr = np.frombuffer(img.constBits(), dtype=np.uint8).reshape(
        img.height(), img.bytesPerLine())[:, : img.width() * 4]
    return arr.reshape(img.height(), img.width(), 4).copy()


def _saved_like(ed, tmp_path, name):
    p = tmp_path / name
    ed.write_mask(ed.mask_for_save(), p)
    return _png_alpha(p.read_bytes())


# ── (a) ложное «сохранено» ───────────────────────────────────────────────

def test_autosave_mid_erase_stroke_then_stroke_continues(rasters, open_pipe,
                                                         dialogs, tmp_path):
    """Тик автосейва во время мазка ластиком (кнопка зажата). Мазок пишет в
    стек ОДИН раз — в начале. Сохранение запоминает эту ревизию; продолжение
    мазка стирает дальше без новой записи → «изменений нет», хотя на сервере
    половина мазка."""
    from ui.editors.polyline_mask_editor import PolylineTool
    tab, api = _open_tab("pipe", None, open_pipe, open_junction, rasters)
    ed = tab._editor
    ed.set_tool(PolylineTool.ERASER)
    ed.mask_image.fill(0xFFFFFFFF)                    # есть что стирать
    ed.update_mask_display()
    ed._erase_at(QPointF(50, 50))                     # мазок начат
    assert tab.has_unsaved_changes() is True
    with tab.non_interactive_save():                  # тик автосейва
        assert tab._save_mask() is True
    on_server = _png_alpha(api.blobs["pipe_mask_validated"])
    for x in range(60, 300, 4):                       # оператор ведёт дальше
        ed._erase_at(QPointF(x, 50))
    ed._stop_erasing()
    on_screen = _saved_like(ed, tmp_path, "now.png")
    assert not np.array_equal(on_server, on_screen), "проба не стёрла ничего нового"
    assert tab.has_unsaved_changes() is True, (
        "на экране не то, что на сервере, а вкладка говорит «сохранено»")


def test_coco_write_failure_is_not_saved(rasters, open_pipe, dialogs, monkeypatch):
    """COCO не записался на диск → узел оператора на сервер не ушёл, а
    вкладка: True, «сохранено», при закрытии не спросят."""
    tab, api = _open_tab("pipe", None, open_pipe, open_junction, rasters)
    ed = tab._editor
    assert ed.coco_full_data is not None
    ed._pending_node_class = {"id": 1, "name": "valve"}
    ed._node_rect_start = QPointF(10, 10)
    ed._finish_node_drawing(QPointF(60, 60))
    assert ed.has_coco_changes and tab.has_unsaved_changes()
    monkeypatch.setattr(type(ed), "save_coco", lambda self, path: False)
    ok = tab._save_mask()
    assert "coco_validated" not in api.saves
    assert ok is False and tab.has_unsaved_changes() is True, (
        "узел не ушёл на сервер, а сохранение сочтено удачным")


# ── (b) вкладку снесли, пока шло сохранение ──────────────────────────────

def test_run_off_gui_app_quit_during_wait(qapp):
    """QCoreApplication.quit() во время ожидания: вложенный цикл выходит
    раньше работы — результат всё равно обязан быть результатом fn."""
    from ui.services.off_gui import run_off_gui
    gate = threading.Event()

    def fn():
        assert gate.wait(HOLD_S)
        return 42

    QTimer.singleShot(0, qapp.quit)
    QTimer.singleShot(50, gate.set)
    threading.Timer(0.3, gate.set).start()
    assert run_off_gui(fn, name="quit") == 42


def test_run_off_gui_nested_outer_finishes_first(qapp):
    """Два сохранения вложены (тик автосейва ДРУГОЙ вкладки во вложенном
    цикле первой); внешняя работа кончается раньше внутренней."""
    from ui.services.off_gui import run_off_gui
    outer_gate, inner_gate = threading.Event(), threading.Event()
    res = {}

    def inner():
        res["inner"] = run_off_gui(lambda: inner_gate.wait(HOLD_S) and "in", name="in")

    QTimer.singleShot(0, inner)
    QTimer.singleShot(20, outer_gate.set)
    QTimer.singleShot(80, inner_gate.set)
    res["outer"] = run_off_gui(lambda: outer_gate.wait(HOLD_S) and "out", name="out")
    assert res == {"inner": "in", "outer": "out"}


def test_run_off_gui_exception_and_flag(rasters, open_pipe, dialogs):
    tab, api = _open_tab("pipe", None, open_pipe, open_junction, rasters)

    def boom(*a):
        raise KeyboardInterrupt("worker")

    _edit(tab, "pipe")
    api.upload_validated_mask = boom
    with pytest.raises(KeyboardInterrupt):
        tab._save_mask()
    assert tab._saving is False
    api.upload_validated_mask = lambda *a: None
    assert tab._save_mask() is True


# ── (a) правка во вложенном цикле не вводом ──────────────────────────────

@pytest.mark.parametrize("key", MASK_TABS)
def test_edit_during_save_stays_unsaved_and_upload_is_snapshot(
        key, rasters, open_pipe, open_junction, dialogs):
    tab, api = _open_tab(key, None, open_pipe, open_junction, rasters)
    save = tab._save_mask if key == "pipe" else tab._save_masks
    gate = threading.Event()
    orig = api.upload_validated_mask

    def upload(uid, mask_type, file_path):
        assert gate.wait(HOLD_S)
        return orig(uid, mask_type, file_path)

    def edit():
        _edit(tab, key)
        if key == "pipe":
            tab._editor.undo()
            tab._editor.undo()
        gate.set()

    api.upload_validated_mask = upload
    _edit(tab, key)
    QTimer.singleShot(0, edit)
    assert save() is True
    assert tab.has_unsaved_changes() is True


def test_junction_points_match_masks_when_edit_lands_during_save(
        rasters, open_junction, dialogs):
    """Маски снимаются ДО вложенного цикла, центры (`export_points`) — ПОСЛЕ.
    Правка не вводом между ними: на сервере маски и центры от разных состояний."""
    import json
    tab, api = _open_tab("junction", None, open_pipe, open_junction, rasters)
    ed = tab._editor
    gate = threading.Event()
    orig = api.upload_validated_mask
    before = json.loads(json.dumps(ed.export_points()))

    def upload(uid, mask_type, file_path):
        if mask_type == "junction_mask_validated":
            assert gate.wait(HOLD_S)
        return orig(uid, mask_type, file_path)

    def edit():
        ed.apply_square_size(ed.square_size + 6, only_selected=False)
        gate.set()

    api.upload_validated_mask = upload
    ed.current_class = 1
    ed.add_square(300, 150)
    snap = json.loads(json.dumps(ed.export_points()))
    QTimer.singleShot(0, edit)
    tab._save_masks()
    sent = json.loads(api.blobs["junction_points_validated"])
    assert sent == snap, "центры на сервере — от состояния ПОСЛЕ снимка масок"


# ── (d) плитки ───────────────────────────────────────────────────────────

def _compose(ed, cls):
    mask = ed._mask_of(cls)
    canvas = QImage(mask.size(), QImage.Format.Format_ARGB32)
    canvas.fill(0)
    p = QPainter(canvas)
    for row in ed._mask_tiles[cls]:
        for item in row:
            p.drawPixmap(item.pos().toPoint(), item.pixmap())
    p.end()
    return canvas, mask.convertToFormat(QImage.Format.Format_ARGB32)


def test_square_tiles_after_every_op_and_undo(rasters, open_junction, dialogs, monkeypatch):
    import ui.editors.square_mask_editor as sme
    monkeypatch.setattr(sme, "MASK_TILE_SIZE", 64)     # лист не кратен 64 → края
    tab, api = _open_tab("junction", None, open_pipe, open_junction, rasters)
    ed = tab._editor
    w, h = ed.img_width, ed.img_height
    assert w % 64 or h % 64 or True
    # пятно поперёк границ плиток и у самого края листа
    for cls in (1, 2):
        m = ed._mask_of(cls)
        p = QPainter(m)
        p.fillRect(60, 60, 10, 10, Qt.GlobalColor.white)       # угол 4 плиток
        p.fillRect(w - 5, h - 5, 5, 5, Qt.GlobalColor.white)   # край листа
        p.fillRect(0, 126, 3, 4, Qt.GlobalColor.white)
        p.end()
        ed._update_mask_display(cls)
    ed._redetect_blobs()
    steps = 0
    for cls in (1, 2):
        for pt in ((64, 64), (w - 1, h - 1), (0, 128)):
            if ed._mask_of(cls).pixelColor(*pt).alpha() < 128:
                continue
            assert ed.flood_fill_delete(*pt)
            steps += 1
            for c in (1, 2):
                a, b = _compose(ed, c)
                assert a == b, f"плитки != маска после заливки {pt} cls={cls}"
    assert steps >= 3
    for blob in list(ed._blobs)[:3]:
        if blob in ed._blobs:
            ed._delete_blob(blob)
            steps += 1
            for c in (1, 2):
                a, b = _compose(ed, c)
                assert a == b, "плитки != маска после удаления пятна"
    ed.apply_square_size(ed.square_size + 4, only_selected=False)
    for _ in range(steps + 1):
        ed.undo()
        for c in (1, 2):
            a, b = _compose(ed, c)
            assert a == b, "плитки != маска после отмены"
