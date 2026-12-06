"""Подавление повторов точек по радиусу (п. 11 плана работ, J-S1).

Боевой отбор пиков — окно 3×3 (`extract_local_maxima`), поэтому у одной
развилки часто остаются два-три соседних пика. Здесь — жадный NMS по радиусу
внутри одной головы: точки по убыванию уверенности, каждая живая точка гасит
все более слабые в евклидовом радиусе R (включительно). Погашенная точка никого
не гасит. Поведение повторяет судью стенда
`_scratch/junction_2026-09/scripts/judge_j1.py --nms R` (cKDTree.query_ball_point),
чтобы замеры стенда переносились один к одному.

Координаты — словари `{"x", "y", "confidence"}` (как в `points.json`), x — столбец,
y — строка; расстояние симметрично по осям, порядок осей на результат не влияет.
"""

from typing import List, Optional, Sequence

import numpy as np


def suppress_within_radius(points: Sequence[dict], radius: Optional[float]):
    """Жадный NMS по радиусу. radius ≤ 0 / None → вход возвращается как есть (тот же объект).

    Порядок выхода — порядок входа среди выживших; при равной уверенности раньше
    в списке — сильнее (устойчивая сортировка, как у судьи).
    """
    if not radius or radius <= 0:
        return points
    n = len(points)
    if n < 2:
        return list(points)

    order = sorted(range(n), key=lambda i: -points[i]["confidence"])
    xy = np.array([[points[i]["x"], points[i]["y"]] for i in order], dtype=np.float64)
    r2 = float(radius) * float(radius)
    alive = np.ones(n, dtype=bool)
    for k in range(n):
        if not alive[k]:
            continue
        d2 = ((xy[k + 1:] - xy[k]) ** 2).sum(axis=1)
        alive[k + 1:] &= d2 > r2
    kept = {order[k] for k in range(n) if alive[k]}
    return [points[i] for i in range(n) if i in kept]
