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

import logging
import math
from typing import List, Optional, Sequence

import numpy as np

logger = logging.getLogger(__name__)


def normalize_radius(radius) -> float:
    """Радиус из YAML → float > 0 либо 0.0 (выкл). NaN/inf/мусор → выкл с предупреждением."""
    if radius is None or radius is False:
        return 0.0
    if isinstance(radius, bool):
        # `nms_radius: true` / `yes` в YAML: float(True) == 1.0 тихо включил бы NMS на 1 px
        logger.warning("junction_seg.nms_radius=%r — булево, а не радиус в px; NMS по радиусу выключен",
                       radius)
        return 0.0
    try:
        r = float(radius)
    except (TypeError, ValueError):
        logger.warning("junction_seg.nms_radius=%r не число — NMS по радиусу выключен", radius)
        return 0.0
    if not math.isfinite(r):
        logger.warning("junction_seg.nms_radius=%r не конечно — NMS по радиусу выключен", radius)
        return 0.0
    return r if r > 0 else 0.0


def suppress_within_radius(points: Sequence[dict], radius: Optional[float]):
    """Жадный NMS по радиусу. radius ≤ 0 / None → вход возвращается как есть (тот же объект).

    Порядок выхода — порядок входа среди выживших; при равной уверенности раньше
    в списке — сильнее (устойчивая сортировка, как у судьи).
    """
    r = normalize_radius(radius)
    if r <= 0:
        return points
    n = len(points)
    if n < 2:
        return list(points)

    order = sorted(range(n), key=lambda i: -points[i]["confidence"])
    xy = np.array([[points[i]["x"], points[i]["y"]] for i in order], dtype=np.float64)
    r2 = r * r
    alive = np.ones(n, dtype=bool)
    for k in range(n):
        if not alive[k]:
            continue
        d2 = ((xy[k + 1:] - xy[k]) ** 2).sum(axis=1)
        alive[k + 1:] &= d2 > r2
    kept = {order[k] for k in range(n) if alive[k]}
    return [points[i] for i in range(n) if i in kept]
