"""
fast_ops.py — быстрые побайтно-эквивалентные замены полнокадровых операций этапа скелета (п. 44 плана работ).

Каждая функция обязана давать ровно тот же массив, что заменяемый код
(тесты: tests/test_skeleton_speed_equiv.py; аудит speed_audit/1_pre_graph.md).
"""

import logging

import cv2
import numpy as np

logger = logging.getLogger(__name__)

# Сторона тайла при дилатации групп: замер аудита (speed_audit/scripts/pre_graph/tiled.py).
DILATE_TILE = 1024


def min_channels(image):
    """Минимум по каналам == ``np.min(image, axis=2)`` побайтно.

    Для 3-канального uint8 — ``cv2.min`` (в ~4 раза быстрее свёртки по короткой оси);
    иначе — старый путь.
    """
    if image.ndim == 3 and image.shape[2] == 3 and image.dtype == np.uint8:
        b, g, r = cv2.split(image)
        return cv2.min(cv2.min(b, g), r)
    return np.min(image, axis=2)


def dilate_groups_tiled(shape, ys, xs, diameters_int, tile=DILATE_TILE):
    """Дилатация точек скелета эллипсом своего диаметра, объединение по максимуму.

    Эквивалентно (побайтно) старому полнокадровому циклу::

        mask = zeros(shape)
        for d in unique(diameters_int):
            g = zeros(shape); g[ys[d], xs[d]] = 1
            mask = maximum(mask, dilate(g, ellipse(d, d)))

    но дилатирует только тайлы ``tile`` px, где есть точки группы, с полем ``d // 2``
    (дальше эллипс (d, d) с якорем в центре не достаёт; край листа у cv2.dilate — нули,
    как и в полнокадровом варианте).
    """
    H, W = shape
    out = np.zeros((H, W), dtype=np.uint8)
    if len(ys) == 0:
        return out
    tiles_x = (W + tile - 1) // tile
    for d in np.unique(diameters_int):
        gm = diameters_int == d
        gy, gx = ys[gm], xs[gm]
        r = int(d) // 2
        kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (int(d), int(d)))
        tid = (gy // tile) * tiles_x + (gx // tile)
        order = np.argsort(tid, kind="stable")
        tid_sorted = tid[order]
        uniq, starts = np.unique(tid_sorted, return_index=True)
        ends = np.append(starts[1:], len(tid_sorted))
        for u, s, e in zip(uniq, starts, ends):
            ty, tx = divmod(int(u), tiles_x)
            y0, x0 = ty * tile, tx * tile
            y1, x1 = min(H, y0 + tile), min(W, x0 + tile)
            Y0, X0 = max(0, y0 - r), max(0, x0 - r)
            Y1, X1 = min(H, y1 + r), min(W, x1 + r)
            buf = np.zeros((Y1 - Y0, X1 - X0), dtype=np.uint8)
            idx = order[s:e]
            buf[gy[idx] - Y0, gx[idx] - X0] = 1
            dl = cv2.dilate(buf, kernel)
            view = out[Y0:Y1, X0:X1]
            np.maximum(view, dl, out=view)
    return out


def _png_is_gray8(path):
    """Заголовок PNG: 8-битный серый без палитры (IHDR: глубина 8, тип цвета 0).

    Только для такого файла ``IMREAD_GRAYSCALE`` побайтно равен ``imread`` + ``BGR2GRAY``:
    серый 8 бит разворачивается в (v, v, v), а BGR2GRAY от (v, v, v) даёт v точно.
    Цветной PNG даёт расхождения на пороге (RT16-М23: 847 переворотов) — для него старый путь.
    """
    try:
        with open(path, "rb") as f:
            head = f.read(26)
    except OSError as exc:
        logger.warning("fast_ops: не прочитан заголовок маски %s: %s — старый путь чтения", path, exc)
        return False
    return (
        len(head) == 26
        and head[:8] == b"\x89PNG\r\n\x1a\n"
        and head[12:16] == b"IHDR"
        and head[24] == 8
        and head[25] == 0
    )


def read_mask_gray(path):
    """Маска в оттенках серого == ``cvtColor(imread(path), BGR2GRAY)`` побайтно.

    Серый 8-битный PNG (так пишет конвейер: cv2.imwrite 2D uint8) читается сразу
    ``IMREAD_GRAYSCALE`` — без трёхканального декода и cvtColor; любой другой файл
    (цветной PNG от оператора, палитра, 16 бит, не PNG) — старым путём.
    Возвращает None, если файл не читается (как cv2.imread).
    """
    if _png_is_gray8(path):
        img = cv2.imread(path, cv2.IMREAD_GRAYSCALE)
        if img is not None:
            return img
    img = cv2.imread(path)
    if img is None:
        return None
    if len(img.shape) == 3:
        img = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
    return img
