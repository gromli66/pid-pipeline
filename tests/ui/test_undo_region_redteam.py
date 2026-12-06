"""П49, red-team: отмена кусками против того, что меняет маску МИМО стека.

Кусок (RectPatch/TilePatch/DiffPatch) пишет старые байты обратно в ТЕКУЩУЮ
картинку, поэтому верно работает только при инварианте «текущая картинка ==
картинка сразу после верхнего действия стека». Полная копия листа этот
инвариант не требовала: любые изменения мимо стека она молча затирала.
Здесь — всё, что инвариант ломает или может сломать:

* сохранение (ручное и автосейв) впекает квадраты/полилинии в маску на месте;
* ластик впекает полилинии в маску на месте и выкидывает их записи из стека;
* Ctrl+Z посреди мазка ластика;
* смена листа при непустом стеке, кусок от другого листа;
* перекрывающиеся действия, «изменить размер» вперемешку с другими;
* длинная серия (стек ограничен числом записей, память — размером кусков).

Судим по тому, что уходит на сервер: по файлу сохранения (данные оператора),
и по байтам картинки там, где сохранения нет в сценарии.
"""
import hashlib
import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import numpy as np
import pytest

pytest.importorskip("PySide6")

from PySide6.QtCore import QPointF, QRectF          # noqa: E402
from PySide6.QtGui import QImage                    # noqa: E402

from tests.ui.test_undo_region import (              # noqa: E402
    H, SHEET, W, _act_delete_blob, _act_frame_box, _act_frame_crop,
    _act_frame_polygon, _act_pipe_erase, _act_pipe_rect_erase, _act_resize,
    _act_square_fill, _blob_mask, _entry_bytes, _frame, _noise, _pipe,
    _save_bgra, _snap, _square, qapp,                # noqa: F401  (фикстура)
)


def _h(img: QImage) -> tuple:
    """Снимок как в `_snap`, но байты — хешем: длинной серии не держать
    в памяти по листу на шаг."""
    w, hh, fmt, dx, dy, raw = _snap(img)
    return w, hh, fmt, dx, dy, hashlib.sha256(raw).hexdigest()


# ── что уходит на сервер ─────────────────────────────────────────────


def _png_pixels(path) -> bytes:
    img = QImage(str(path))
    assert not img.isNull(), f"сохранение не записало {path}"
    img = img.convertToFormat(QImage.Format.Format_ARGB32)
    return bytes(img.constBits())


class _Out:
    """Снимок «что запишет сохранение» без побочных эффектов на тест."""

    def __init__(self, tmp_path):
        self.dir = tmp_path
        self.n = 0

    def pipe(self, ed) -> bytes:
        self.n += 1
        p = self.dir / f"pipe_{self.n}.png"
        assert ed.save_mask(str(p))
        return _png_pixels(p)

    def square(self, ed) -> tuple:
        self.n += 1
        p1, p2 = self.dir / f"j_{self.n}.png", self.dir / f"b_{self.n}.png"
        assert ed.save_masks(str(p1), str(p2))
        return _png_pixels(p1), _png_pixels(p2)


def _polyline(ed, pts, width=9):
    ed.set_line_width(width)
    for x, y in pts:
        ed._add_polyline_point(QPointF(x, y))
    ed._finish_polyline()


# ── сохранение посреди истории ───────────────────────────────────────


def test_square_undo_after_save(qapp, tmp_path):
    """Заливка → квадрат-кисть → сохранение (автосейв) → отмена обоих.

    Сохранение впекало квадрат в маску на месте. Полная копия при отмене
    заливки этот впёк затирала, кусок — нет: квадрат оставался в маске
    после отмены и уходил на сервер следующим сохранением."""
    ed, out = _square(tmp_path), _Out(tmp_path)
    o0 = out.square(ed)
    ed.flood_fill_delete(*_sq(2))                      # X
    o_x = out.square(ed)
    ed.current_class = 1
    ed.add_square(700, 300)                            # S — далеко от X
    o_xs = out.square(ed)                              # «автосейв»
    assert o_xs != o_x
    ed.undo()                                          # S
    assert out.square(ed) == o_x, "отмена квадрата после сохранения оставила его в маске"
    ed.undo()                                          # X
    assert out.square(ed) == o0, "после отмены всего маска не исходная"


def test_square_save_does_not_touch_masks(qapp, tmp_path):
    """Сохранение не меняет маски редактора: квадраты-кисти остаются
    отдельными объектами, а файл — тот же, что и раньше (побайтно)."""
    ed, out = _square(tmp_path), _Out(tmp_path)
    ed.current_class = 2
    ed.add_square(700, 300)
    before = (_snap(ed.mask1_image), _snap(ed.mask2_image))
    o1 = out.square(ed)
    assert (_snap(ed.mask1_image), _snap(ed.mask2_image)) == before
    assert out.square(ed) == o1, "повторное сохранение дало другой файл"
    # квадрат в файле есть
    arr = np.frombuffer(o1[1], dtype=np.uint8).reshape(H, W, 4)
    assert arr[300, 700, :3].tolist() == [255, 255, 255]


def test_pipe_undo_after_save(qapp, tmp_path):
    """Ластик → полилиния поверх стёртого → сохранение → отмена обоих."""
    ed, out = _pipe(tmp_path), _Out(tmp_path)
    o0 = out.pipe(ed)
    _act_pipe_rect_erase(ed)                           # A: 300..700 × 200..560
    o_a = out.pipe(ed)
    _polyline(ed, [(250, 380), (900, 380), (900, 820)])  # P через A и дальше
    o_ap = out.pipe(ed)
    assert o_ap != o_a
    ed.undo()                                          # P
    assert out.pipe(ed) == o_a, "отмена полилинии после сохранения оставила её в маске"
    ed.undo()                                          # A
    assert out.pipe(ed) == o0


def test_pipe_undo_through_bake(qapp, tmp_path):
    """Ластик A → полилиния P (через A) → ластик B впекает P → отмена ×3.

    Каждое Ctrl+Z видно в результате: B, затем P, затем A. Раньше впёк P
    шёл мимо стека, и отмена A кусками вырезала P плитками A."""
    ed, out = _pipe(tmp_path), _Out(tmp_path)
    o0 = out.pipe(ed)
    _act_pipe_rect_erase(ed)                           # A
    o_a = out.pipe(ed)
    _polyline(ed, [(250, 380), (900, 380), (900, 820)])  # P
    o_ap = out.pipe(ed)
    ed._rect_start = QPointF(1000, 100)                # B — далеко от A и P
    ed._finish_rect_erase(QPointF(1150, 300))
    o_apb = out.pipe(ed)
    assert len({o0, o_a, o_ap, o_apb}) == 4

    ed.undo()
    assert out.pipe(ed) == o_ap, "отмена B"
    ed.undo()
    assert out.pipe(ed) == o_a, "отмена P (впечённой ластиком B)"
    ed.undo()
    assert out.pipe(ed) == o0, "отмена A"
    assert not ed.undo_stack


def test_pipe_bake_patch_is_small(qapp, tmp_path):
    """Запись впёка полилиний — коридор плиток вдоль линий, не лист."""
    ed = _pipe(tmp_path)
    _polyline(ed, [(100, 100), (1100, 820)], width=5)  # длинная диагональ
    ed._erase_at(QPointF(1150, 50))
    ed._stop_erasing()
    bake = [e for e in ed.undo_stack if e[0] == "bake"]
    assert len(bake) == 1
    used = _entry_bytes(bake[0][1])
    assert used < 0.25 * SHEET, f"впёк {used} Б при листе {SHEET} Б"


def test_frame_undo_after_save(qapp, tmp_path):
    ed = _frame(tmp_path)
    before = _snap(ed.image)
    _act_frame_box(ed)
    _act_frame_crop(ed)
    ed.save_image(str(tmp_path / "clean.png"))
    _act_frame_polygon(ed)
    ed.save_image(str(tmp_path / "clean.png"))
    for _ in range(3):
        ed.undo()
    assert _snap(ed.image) == before


# ── Ctrl+Z посреди мазка ─────────────────────────────────────────────


def test_pipe_undo_mid_stroke(qapp, tmp_path):
    """Ctrl+Z с зажатой кнопкой ластика: продолжение мазка — новое действие,
    его отмена возвращает маску, а не теряется (и не съедает чужую запись)."""
    ed = _pipe(tmp_path)
    _act_pipe_rect_erase(ed)                           # чужая запись под мазком
    after_rect = _snap(ed.mask_image)
    ed.set_line_width(21)
    for i in range(10):
        ed._erase_at(QPointF(100 + i * 20, 750))
    ed.undo()                                          # посреди мазка
    assert _snap(ed.mask_image) == after_rect
    for i in range(10, 20):                            # кнопка всё ещё зажата
        ed._erase_at(QPointF(100 + i * 20, 750))
    ed._stop_erasing()
    assert _snap(ed.mask_image) != after_rect
    ed.undo()
    assert _snap(ed.mask_image) == after_rect, "продолжение мазка не отменилось"
    assert len(ed.undo_stack) == 1


# ── смена листа ──────────────────────────────────────────────────────


def _other_sheet(tmp_path, w=W + 160, h=H - 120, seed=9):
    rng = np.random.default_rng(seed)
    arr = np.zeros((h, w, 4), dtype=np.uint8)
    arr[:, :, 3] = 255
    arr[rng.random((h, w)) > 0.97, :3] = 255
    return arr


@pytest.mark.parametrize("editor", ["frame", "pipe", "square"])
def test_sheet_change_with_nonempty_stack(qapp, tmp_path, editor):
    """Непустой стек → другой лист другого размера → стек пуст,
    Ctrl+Z ничего не трогает (кусок старого листа в новый не пишется)."""
    other = _other_sheet(tmp_path)
    p_orig = _save_bgra(np.full_like(other, 200), tmp_path / "o2.png")
    p_mask = _save_bgra(other, tmp_path / "m2.png")
    if editor == "frame":
        ed = _frame(tmp_path)
        _act_frame_box(ed)
        _act_frame_crop(ed)
        assert ed.load_image(p_mask)
        snap = lambda: _snap(ed.image)                 # noqa: E731
    elif editor == "pipe":
        ed = _pipe(tmp_path)
        _act_pipe_erase(ed)
        _act_pipe_rect_erase(ed)
        assert ed.load_images(p_orig, p_mask)
        snap = lambda: _snap(ed.mask_image)            # noqa: E731
    else:
        ed = _square(tmp_path)
        _act_square_fill(ed)
        _act_resize(ed)
        assert ed.load_images(p_orig, p_mask, p_mask)
        snap = lambda: (_snap(ed.mask1_image), _snap(ed.mask2_image))  # noqa: E731
    assert not ed.undo_stack
    fresh = snap()
    ed.undo()
    assert snap() == fresh


def test_patch_refuses_foreign_sheet(qapp):
    """Кусок одного листа не пишется в лист другого размера — ни молча,
    ни частично: ValueError с размерами в тексте."""
    from ui.editors.region_undo import DiffPatch, RectPatch, TilePatch
    a = QImage(100, 80, QImage.Format.Format_ARGB32)
    a.fill(0xFF102030)
    b = QImage(300, 200, QImage.Format.Format_ARGB32)
    b.fill(0xFF000000)
    b_before = _snap(b)

    rp = RectPatch.grab(a, 90, 70, 100, 80)
    tp = TilePatch(tile=32)
    tp.grab(a, 0, 0, 100, 80)
    new = np.zeros((80, 100, 4), dtype=np.uint8)
    dp = DiffPatch.capture(a, new)
    for p in (rp, tp, dp):
        with pytest.raises(ValueError, match="100"):
            p.restore(b)
    assert _snap(b) == b_before, "кусок частично записан в чужой лист"
    g = QImage(100, 80, QImage.Format.Format_Grayscale8)
    with pytest.raises(ValueError):
        rp.restore(g)


def test_editor_undo_foreign_patch_logged_not_written(qapp, tmp_path, caplog):
    """Если кусок всё же оказался от другого листа (запись осталась в стеке
    мимо загрузки), редактор не пишет его, а сбрасывает стек с логом."""
    ed = _pipe(tmp_path)
    _act_pipe_rect_erase(ed)
    # имитация «лист сменили мимо _setup_scene»
    ed.mask_image = QImage(W + 10, H, QImage.Format.Format_ARGB32)
    ed.mask_image.fill(0)
    before = _snap(ed.mask_image)
    with caplog.at_level("ERROR"):
        ed.undo()
    assert _snap(ed.mask_image) == before
    assert not ed.undo_stack
    assert any("отмен" in r.getMessage().lower() for r in caplog.records)


# ── перекрытия, resize, длинная серия ───────────────────────────────


def _sq(i):
    from tests.ui.test_undo_region import SQUARES_J
    return SQUARES_J[i]


def test_square_resize_interleaved(qapp, tmp_path):
    """resize → заливка пятна → удаление пятна → resize обратно → отмена ×4:
    маски, центры и применённый размер — каждый шаг как был."""
    ed = _square(tmp_path)

    def state():
        return (_snap(ed.mask1_image), _snap(ed.mask2_image),
                {c: sorted(ed._points[c]) for c in (1, 2)}, dict(ed._applied_size))

    states = [state()]
    _act_resize(ed, 0)                                 # 25
    states.append(state())
    cx, cy = _sq(3)
    assert ed.flood_fill_delete(cx, cy)                # перекрывается с resize
    states.append(state())
    _act_delete_blob(ed, 1)
    states.append(state())
    _act_resize(ed, 1)                                 # 11
    states.append(state())
    for k in range(4, 0, -1):
        ed.undo()
        assert state() == states[k - 1], f"шаг {k}"


def test_pipe_overlapping_chain(qapp, tmp_path):
    """Перекрывающиеся прямоугольники и мазки через границы плиток."""
    ed = _pipe(tmp_path)
    states = [_h(ed.mask_image)]
    ed.set_line_width(31)
    plan = [
        ("rect", (240, 240, 520, 520)),
        ("stroke", [(200 + i * 9, 250 + i * 7) for i in range(60)]),
        ("rect", (250, 250, 800, 300)),
        ("stroke", [(510, 100 + i * 11) for i in range(60)]),   # по границе плиток 512
        ("rect", (0, 0, 40, 40)),                                 # угол листа
        ("rect", (W - 37, H - 23, W + 50, H + 50)),               # за край листа
        ("stroke", [(W - 3, H - 3), (W + 5, H + 5)]),
    ]
    for kind, arg in plan:
        if kind == "rect":
            x1, y1, x2, y2 = arg
            ed._rect_start = QPointF(x2, y2)                      # тянут «назад»
            ed._finish_rect_erase(QPointF(x1, y1))
        else:
            for x, y in arg:
                ed._erase_at(QPointF(x, y))
            ed._stop_erasing()
        states.append(_h(ed.mask_image))
    for k in range(len(plan), 0, -1):
        ed.undo()
        assert _h(ed.mask_image) == states[k - 1], f"шаг {k}: {plan[k - 1][0]}"


def test_pipe_long_series_bounded(qapp, tmp_path):
    """120 действий: стек держит последние MAX_UNDO_STEPS, память — сумма
    кусков (не листов); отмена всех оставшихся → состояние на шаге 120-N."""
    from ui.editors.polyline_mask_editor import MAX_UNDO_STEPS
    ed = _pipe(tmp_path)
    states = [_h(ed.mask_image)]
    n = 120
    for k in range(n):
        if k % 2:
            ed._rect_start = QPointF(37 * k % (W - 80), 23 * k % (H - 80))
            ed._finish_rect_erase(QPointF(37 * k % (W - 80) + 60, 23 * k % (H - 80) + 60))
        else:
            ed.set_line_width(11)
            for i in range(8):
                ed._erase_at(QPointF((53 * k + 9 * i) % W, (29 * k + 5 * i) % H))
            ed._stop_erasing()
        states.append(_h(ed.mask_image))
    assert len(ed.undo_stack) == MAX_UNDO_STEPS
    total = sum(_entry_bytes(e[1]) for e in ed.undo_stack)
    # мазок: ≤ 4 плитки 256² × 4 Б; прямоугольник 62² × 4 Б
    assert total <= MAX_UNDO_STEPS * 4 * 256 * 256 * 4, total
    assert total < 3 * SHEET, f"стек {total} Б ≈ {total / SHEET:.1f} листа"
    for k in range(MAX_UNDO_STEPS):
        ed.undo()
        assert _h(ed.mask_image) == states[n - k - 1], f"отмена {k + 1}"
    assert not ed.undo_stack


def test_frame_long_series_bounded(qapp, tmp_path):
    from ui.editors.frame_editor import MAX_UNDO
    ed = _frame(tmp_path)
    states = [_h(ed.image)]
    n = MAX_UNDO + 15
    for k in range(n):
        ed._box_start = (30 + (k * 41) % 900, 30 + (k * 29) % 700)
        ed._box_drawing = True
        ed._finish_box(QPointF(30 + (k * 41) % 900 + 60, 30 + (k * 29) % 700 + 50))
        states.append(_h(ed.image))
    assert len(ed.undo_stack) == MAX_UNDO
    total = sum(_entry_bytes(e) for e in ed.undo_stack)
    assert total < SHEET, f"30 боксов 60×50 заняли {total} Б"
    for k in range(MAX_UNDO):
        ed.undo()
        assert _h(ed.image) == states[n - k - 1]
