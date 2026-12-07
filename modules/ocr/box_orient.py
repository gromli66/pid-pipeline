"""
box_orient.py — единый предикат «рамка вертикальна» для распознавания.

Без зависимостей: его зовут и recognize_surya._crop_oriented (боевой путь, флаг
выкл тоже), и ocr_fixes.filter_rotated (второй проход, только при ocr.code_fixes).
Одно решение в обоих местах — иначе на границе порога рамка проходит отсев второго
прохода как вертикальная, а кроп не поворачивается (ревью Fable R2).
"""
from __future__ import annotations

VERTICAL_RATIO = 1.4


def is_vertical_box(box) -> bool:
    """Рамка [x0,y0,x1,y1] вертикальна: по ЦЕЛЫМ координатам (как режет кроп)
    высота > VERTICAL_RATIO * ширина."""
    bx0, by0, bx1, by1 = int(box[0]), int(box[1]), int(box[2]), int(box[3])
    return (by1 - by0) > VERTICAL_RATIO * (bx1 - bx0)
