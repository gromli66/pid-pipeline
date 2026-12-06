"""П49 — отмена (Ctrl+Z) хранит изменённый кусок, а не копию листа.

Для каждого действия редакторов рамки и масок: действие → отмена → картинка
побайтно исходная (размер, формат, DPI, байты); повтор того же действия →
побайтно «после». Запись в стеке отмены по памяти — кусок, а не лист
(до правки каждая запись была полной копией листа ARGB32: на рамке
+105 МБ на действие, на A0 — до ~17 ГБ за 30 шагов).
"""
import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import numpy as np
import pytest

pytest.importorskip("PySide6")

from PySide6.QtCore import QPointF, QRectF          # noqa: E402
from PySide6.QtGui import QImage                    # noqa: E402
from PySide6.QtWidgets import QApplication          # noqa: E402

W, H = 1200, 900


@pytest.fixture(scope="module")
def qapp():
    return QApplication.instance() or QApplication([])


# ── утилиты ──────────────────────────────────────────────────────────


def _save_bgra(arr: np.ndarray, path) -> str:
    h, w = arr.shape[:2]
    arr = np.ascontiguousarray(arr)
    img = QImage(arr.data, w, h, w * 4, QImage.Format.Format_ARGB32).copy()
    assert img.save(str(path))
    return str(path)


def _snap(img: QImage) -> tuple:
    """Всё, что делает картинку «той же»: размер, формат, DPI, байты пикселей."""
    from ui.editors.region_undo import image_view
    return (img.width(), img.height(), img.format(),
            img.dotsPerMeterX(), img.dotsPerMeterY(),
            image_view(img, writable=False).tobytes())


def _entry_bytes(obj) -> int:
    """Память записи стека отмены: numpy-массивы, QImage, куски region_undo."""
    if obj is None:
        return 0
    if isinstance(obj, QImage):
        return int(obj.sizeInBytes())
    if isinstance(obj, np.ndarray):
        return int(obj.nbytes)
    if hasattr(obj, "nbytes") and not isinstance(obj, (bytes, bytearray)):
        return int(obj.nbytes)
    if isinstance(obj, dict):
        return sum(_entry_bytes(v) for v in obj.values())
    if isinstance(obj, (list, tuple)):
        return sum(_entry_bytes(v) for v in obj)
    return 0


def _noise(seed: int, margin: int = 20) -> np.ndarray:
    """Лист: белые поля, внутри — шум (для рамки фон = белый)."""
    rng = np.random.default_rng(seed)
    arr = np.full((H, W, 4), 255, dtype=np.uint8)
    arr[margin:H - margin, margin:W - margin, :3] = rng.integers(
        0, 256, size=(H - 2 * margin, W - 2 * margin, 3), dtype=np.uint8)
    return arr


def _blob_mask(squares, size=15) -> np.ndarray:
    """Бинарная маска (BGRA, чёрный фон, белые квадраты)."""
    arr = np.zeros((H, W, 4), dtype=np.uint8)
    arr[:, :, 3] = 255
    half = size // 2
    for cx, cy in squares:
        arr[cy - half:cy - half + size, cx - half:cx - half + size, :3] = 255
    return arr


class _PolyStub:
    """Вместо оверлея вершин: точки полигона рамки."""

    def __init__(self, pts):
        self._pts = pts

    def get_draw_points(self):
        return self._pts

    def hide(self):
        pass


# ── редакторы ────────────────────────────────────────────────────────


def _frame(tmp_path):
    from ui.editors.frame_editor import FrameRemoverView
    ed = FrameRemoverView()
    assert ed.load_image(_save_bgra(_noise(1), tmp_path / "frame.png"))
    return ed


def _pipe(tmp_path):
    from ui.editors.polyline_mask_editor import PolylineMaskEditor
    orig = _save_bgra(_noise(2), tmp_path / "orig.png")
    m = np.zeros((H, W, 4), dtype=np.uint8)
    m[:, :, 3] = 255
    m[100:800:7, :, :3] = 255           # горизонтальные «трубы»
    m[:, 50:1150:11, :3] = 255          # вертикальные
    ed = PolylineMaskEditor()
    assert ed.load_images(orig, _save_bgra(m, tmp_path / "skel.png"))
    return ed


SQUARES_J = [(100, 100), (118, 100), (600, 450), (1000, 800), (300, 700)]
SQUARES_B = [(900, 150), (200, 400)]


def _square(tmp_path):
    from ui.editors.square_mask_editor import SquareMaskEditor
    orig = _save_bgra(_noise(3), tmp_path / "orig.png")
    j = _save_bgra(_blob_mask(SQUARES_J), tmp_path / "j.png")
    b = _save_bgra(_blob_mask(SQUARES_B), tmp_path / "b.png")
    ed = SquareMaskEditor()
    assert ed.load_images(orig, j, b)
    ed.ensure_points()
    return ed


# ── действия: (фабрика редактора, снимок, действие) ────────────────────


def _frame_snap(ed):
    return _snap(ed.image)


def _pipe_snap(ed):
    return _snap(ed.mask_image)


def _square_snap(ed):
    return (_snap(ed.mask1_image), _snap(ed.mask2_image))


def _act_frame_box(ed, k=0):
    ed._box_start = (200 + k * 13, 150 + k * 7)
    ed._box_drawing = True
    ed._finish_box(QPointF(520 + k * 11, 430 + k * 5))


def _act_frame_polygon(ed, k=0):
    i = 100 + k * 3
    ed._poly_overlay = _PolyStub([(i, i), (W - i, i), (W - i, H - i), (i, H - i)])
    ed._apply_polygon()


def _act_frame_crop(ed, k=0):
    ed._apply_crop(90 + k, 60 + k, ed.img_w - 70 - k, ed.img_h - 40 - k)


def _act_pipe_erase(ed, k=0):
    ed.set_line_width(21)
    for i in range(40):
        ed._erase_at(QPointF(120 + i * 23 + k, 130 + i * 15 + k))
    ed._stop_erasing()


def _act_pipe_rect_erase(ed, k=0):
    ed._rect_start = QPointF(300 + k, 200 + k)
    ed._finish_rect_erase(QPointF(700 + k, 560 + k))


def _act_square_fill(ed, k=0):
    cx, cy = SQUARES_J[2 + (k % 3)]
    assert ed.flood_fill_delete(cx, cy)


def _act_delete_blob(ed, k=0):
    # Порядок _blobs после отмены/передетекта не гарантирован, а пятна
    # кончаются — выбираем по положению, детерминированно.
    blobs = sorted((b for b in ed._blobs if b["cls"] == 1),
                   key=lambda b: (b["y1"], b["x1"]))
    blob = blobs[k % len(blobs)]
    blob["confirmed"] = True
    ed._delete_blob(blob)


def _act_resize(ed, k=0):
    ed.current_class = 1
    assert ed.apply_square_size(25 - (k % 2) * 14, only_selected=False) > 0


def _act_delete_all(ed, k=0):
    ed._select_blobs_in_rect(QRectF(0, 0, W, H / 2))
    ed._delete_all_confirmed_blobs()


CASES = {
    "frame_box": (_frame, _frame_snap, _act_frame_box),
    "frame_polygon": (_frame, _frame_snap, _act_frame_polygon),
    "frame_crop": (_frame, _frame_snap, _act_frame_crop),
    "pipe_erase": (_pipe, _pipe_snap, _act_pipe_erase),
    "pipe_rect_erase": (_pipe, _pipe_snap, _act_pipe_rect_erase),
    "square_fill": (_square, _square_snap, _act_square_fill),
    "delete_blob": (_square, _square_snap, _act_delete_blob),
    "resize": (_square, _square_snap, _act_resize),
    "delete_all": (_square, _square_snap, _act_delete_all),
}

#: Лист ARGB32 этого теста; масок у квадратного редактора две.
SHEET = W * H * 4


@pytest.mark.parametrize("case", list(CASES))
def test_undo_restores_bytes(qapp, tmp_path, case):
    make, snap, act = CASES[case]
    ed = make(tmp_path)
    before = snap(ed)
    depth = len(ed.undo_stack)

    act(ed)
    after = snap(ed)
    assert after != before, "действие ничего не изменило — тест пустой"
    assert len(ed.undo_stack) == depth + 1

    # Кусок, а не лист: до правки каждая запись = полная копия (≥ SHEET)
    used = _entry_bytes(ed.undo_stack[-1])
    assert used < 0.5 * SHEET, f"{case}: запись отмены {used} Б ≥ половины листа {SHEET} Б"

    ed.undo()
    assert snap(ed) == before, f"{case}: после отмены картинка не побайтно исходная"
    assert len(ed.undo_stack) == depth

    act(ed)
    assert snap(ed) == after, f"{case}: повтор действия не побайтно «после»"


@pytest.mark.parametrize("editor", ["frame", "pipe", "square"])
def test_undo_chain_30(qapp, tmp_path, editor):
    """30 действий подряд (вперемешку), всё отменено → побайтно исходник;
    промежуточные состояния при отмене — побайтно те, что были."""
    if editor == "frame":
        ed, snap = _frame(tmp_path), _frame_snap
        acts = [_act_frame_box, _act_frame_polygon, _act_frame_crop]
    elif editor == "pipe":
        ed, snap = _pipe(tmp_path), _pipe_snap
        acts = [_act_pipe_erase, _act_pipe_rect_erase]
    else:
        ed, snap = _square(tmp_path), _square_snap
        acts = [_act_resize, _act_delete_blob]

    states = [snap(ed)]
    n = 30 if editor != "square" else 6   # у квадратов пятна кончаются
    for k in range(n):
        acts[k % len(acts)](ed, k)
        states.append(snap(ed))
    for k in range(n, 0, -1):
        ed.undo()
        assert snap(ed) == states[k - 1], f"{editor}: шаг {k} отменён не побайтно"
    assert not ed.undo_stack


def test_undo_memory_per_step(qapp, tmp_path):
    """Мелкая правка на крупном листе — запись отмены порядка изменённого куска."""
    from ui.editors.frame_editor import FrameRemoverView
    big_w, big_h = 4000, 3000
    arr = np.full((big_h, big_w, 4), 255, dtype=np.uint8)
    arr[1000:1400, 1000:1400, :3] = 0
    ed = FrameRemoverView()
    assert ed.load_image(_save_bgra(arr, tmp_path / "big.png"))
    before = _snap(ed.image)
    ed._box_start = (1000, 1000)
    ed._box_drawing = True
    ed._finish_box(QPointF(1200, 1200))          # 200×200 px изменено
    used = _entry_bytes(ed.undo_stack[-1])
    changed = 200 * 200 * 4
    assert used <= 1.2 * changed + 64 * 1024, f"запись {used} Б при куске {changed} Б"
    ed.undo()
    assert _snap(ed.image) == before


def test_legacy_full_snapshot_entry_still_undone(qapp, tmp_path):
    """Запись старого формата (полный QImage) отменяется как раньше —
    так её кладут, например, тесты вкладки рамки."""
    ed = _frame(tmp_path)
    before = _snap(ed.image)
    ed.undo_stack.append(ed.image.copy())
    _act_frame_box(ed)
    ed.undo()   # кусок
    ed.undo()   # полный снимок
    assert _snap(ed.image) == before
    assert not ed.undo_stack
