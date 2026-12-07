# -*- coding: utf-8 -*-
"""pair_bench.py — стенд диффов «до/после оператора» (ДН4, пункт 0.11 дороги).

Зачем. Конвейер артефакт-ориентирован: на каждом ручном этапе рядом лежат две
версии одного артефакта — машинная и та, что оператор оставил после правки.
Разница между ними и есть цена ошибок модели, уже записанная на диск. Стенд
читает семь таких пар и печатает по каждой «объём правок» — сколько объектов
оператору пришлось добавить, удалить, подвинуть, переназвать.

Отвечает на вопрос «стала ли модель лучше» РЕТРОАКТИВНО: числа снимаются с
того, что уже есть, боевой код для этого править не нужно (и не правится —
`tools/` не импортируется из `app/`/`worker/`/`ui/`).

Пары (до → после), покрытие корпуса этой машины на 2026-08-18:

| стадия       | до                            | после                              | есть  |
|--------------|-------------------------------|------------------------------------|-------|
| detection    | detection/yolo_predicted.txt  | detection/yolo_validated.txt       | 17/17 |
| segmentation | segmentation/pipe_mask.png    | segmentation/pipe_mask_validated.png | 17/17 |
| junction     | junction/{junction,bridge}_mask.png | junction/{junction,bridge}_mask_validated.png | — |
| graph        | graph/graph.json              | graph/graph_validated.json         | 17/17 |
| contours     | contours/contours_auto.json   | contours/contours_validated.json   | 11/17 |
| ocr          | ocr/ocr_result.json           | ocr_binding/ocr_binding.json       | 17/17 |
| layout       | graph/graph_validated.json    | graph/graph_canvas.json            | 15/17 |

⛔ Пара `junction` с Ф1-Д.5 считается по МАСКАМ — тем, что читает граф
(`worker/tasks/graph.py`), а не по `points*.json`: `points_validated.json` почти
всегда равен выдаче автомата и местами лежит в другой системе координат, и
пара по точкам показывала «0 правок» там, где оператор правил маску. Покрытие
корпуса по маскам на этой машине не замерено (корпуса в облаке нет), числа
эталона по `junction` сняты ещё по точкам — их отпечаток входа разошёлся,
`--check` честно отдаёт по ним «ВХОД НЕ ТОТ» до пересъёма (Д6).

Что считается «правкой» — колонки в `EDIT`: только они не имеют права расти в
`--check`. Остальные числа справочные (сколько объектов было и стало).

Оговорки, которые стенд НЕ прячет:
- **Тождество объектов.** `id` есть только у графа (пары `graph`, `layout`).
  Боксы, точки и текстовые блоки сопоставляются геометрически — боксы по IoU,
  точки по радиусу. Пара, не нашедшая соответствия, читается как
  добавленная/удалённая: сильно переставленный объект даст +1 и −1 вместо
  «сдвинут». Это занижает «сдвиг» и завышает «добавлено/удалено», а не наоборот.
- **Раскладка координаты не сравнивает.** `graph_canvas.json` живёт в системе
  координат холста, `graph_validated.json` — в пиксельной; сравнивать их
  положения бессмысленно. Пара `layout` считает только состав (что оператор
  дорисовал/снёс) и число объектов с флагом `manual`.
- **Порядок пар не гарантирован.** Если «до» новее «после» (стадию перезапустили
  ПОСЛЕ правки оператора), пара помечается `!` и её числа — не правки оператора.
  Замер 2026-08-18: так стоят 4 пары `layout` и 2 пары `ocr`.
- **Сдвиг начала координат.** Если половина набора точек не сопоставилась, а
  остаток объясняется одним общим смещением, стенд печатает `origin_shift` (px):
  стороны пары сняты на разных обрезках листа, и «правки» там мнимые. Замер
  2026-08-18: так стоит `junction` у `8d14cf73` (+26/−21 px).
- **OCR.** Устойчивого `id` у блока нет до формата v3
  (`docs/planning/PLAN_2026-08-13_ocr_markup_persistence.md`), поэтому «исправлен
  текст» опирается на пересечение рамок; блок, у которого рамку переделали,
  попадает в `box_edited`, а не в «добавлено + удалено».

Данные корпуса в git не лежат (`storage/diagrams/` — данные заказчика), поэтому
стенд НЕ включён в CI: на чистом клоне ему нечего мерить, и `--check` там честно
возвращает 2 («данных нет»), а не зелёный ноль. Логика диффов закрыта юнит-тестами
`tests/test_pair_bench.py`, они в CI и идут на синтетических артефактах.

Три исхода `--check` (`PROTOCOL §5`; полярность выправлена пунктом 1-45):
    0 — объём правок не вырос;
    1 — вырос: оператору пришлось доделывать больше. Единственное здешнее
        наблюдение, которое говорит о коде;
    2 — СУДИТЬ НЕЧЕМ: мерить нечего (нет данных, нет эталона, нет общих uid),
        пара эталона не измерена — её нет на диске, — или вход пары не тот,
        на котором эталон снят (`inputs`, версия 2 эталона).
До 1-45 стенд собирал вердикт «регресс кода» из ОТСУТСТВИЯ наблюдения: пропавшая
пара шла в один счётчик с ростом правок и давала exit 1 «рост правок: 1» при нуле
строк «ХУЖЕ», а отпечатка входа у эталона не было вовсе — дрейф данных читался
как рост правок (`TESTING §9`, замеры §109 и §120).

Запуск (из корня репо):
    python -X utf8 tools/pair_bench.py                    # таблицы + сводка с медианами
    python -X utf8 tools/pair_bench.py --stage graph      # одна пара
    python -X utf8 tools/pair_bench.py --json out.json    # машинный вывод
    python -X utf8 tools/pair_bench.py --write-baseline   # заморозить эталон (Д6)
    python -X utf8 tools/pair_bench.py --check            # против эталона, 0 / 1 / 2
    python -X utf8 tools/pair_bench.py --export out/ [--db-url URL]
                                                          # набор по листам (Ф1-Д.5)

Выгрузка набора (`--export`, Ф1-Д.5) — пары «выход автомата / правка
оператора» по листам для обучения детектора и фазы 2 (граф): каталог на лист,
повторно загруженные листы отсеяны по отпечатку пикселей, узлы графа «до/после»
сопоставлены по геометрии и классу. Формат — блок «Выгрузка набора» ниже и
`docs/TESTING.md` §9.1. Два запуска на тех же данных → побайтно те же файлы.

Только чтение: ни один артефакт хранилища не изменяется (выгрузка пишет только
в свой каталог).
"""
from __future__ import annotations

import argparse
import hashlib
import json
import logging
import math
import os
import shutil
import statistics
import sys
from pathlib import Path, PurePath
from typing import Any

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from tools.dn2_edit_diff import INTENT, diff_pair  # noqa: E402

BASELINE = REPO / "tools" / "bench" / "pair_baseline.json"
# Версия формата эталона. 2 — рядом с числами лежит `inputs`, отпечаток входа
# каждой пары (пункт 1-45). Старый плоский вид `{uid8: {стадия: числа}}`
# читается как «отпечатков нет»: судить по нему нечем, пока его не пересняли.
BASELINE_VERSION = 2

# Сторона пары может быть одним файлом или кортежем файлов: пара `junction`
# — это две маски с каждой стороны (перекрёстки и мосты).
JUNCTION_BEFORE = ("junction/junction_mask.png", "junction/bridge_mask.png")
JUNCTION_AFTER = ("junction/junction_mask_validated.png",
                  "junction/bridge_mask_validated.png")

# Пары «до → после». Порядок = порядок конвейера.
STAGES = [
    ("detection", "detection/yolo_predicted.txt", "detection/yolo_validated.txt"),
    ("segmentation", "segmentation/pipe_mask.png",
     "segmentation/pipe_mask_validated.png"),
    # Перекрёстки — по МАСКАМ, а не по `points*.json` (Ф1-Д.5): граф строится
    # из `junction_mask_validated.png` + `bridge_mask_validated.png`
    # (`worker/tasks/graph.py`), а `points_validated.json` почти всегда равен
    # выдаче автомата и местами лежит в другой системе координат — пара по
    # точкам показывала «0 правок» там, где оператор маску правил.
    ("junction", JUNCTION_BEFORE, JUNCTION_AFTER),
    ("graph", "graph/graph.json", "graph/graph_validated.json"),
    ("contours", "contours/contours_auto.json", "contours/contours_validated.json"),
    ("ocr", "ocr/ocr_result.json", "ocr_binding/ocr_binding.json"),
    ("layout", "graph/graph_validated.json", "graph/graph_canvas.json"),
]

# Метрики «объём правок»: в --check не имеют права расти. Всё остальное —
# справочное (сколько было и стало) и на вердикт не влияет.
EDIT = {
    "detection": ("added", "removed", "moved", "retyped"),
    "segmentation": ("px_added", "px_removed"),
    "junction": ("added", "removed", "moved", "br_added", "br_removed", "br_moved"),
    # У графа тождество по `id`, поэтому классы берутся у судьи ДН2 (пункт 0.9)
    # вместе с его же делением «намерение против следствия»: переезд конца
    # вслед за своим узлом и пересчёт waypoints — не правки.
    "graph": tuple(sorted(INTENT)),
    "contours": ("edited",),
    "ocr": ("added", "removed", "text_fixed", "box_edited"),
    "layout": ("node_added", "node_removed", "edge_added", "edge_removed",
               "edge_rewired"),
}

# Порог IoU для «это тот же бокс». 0.5 — общепринятая граница совпадения.
IOU_MATCH = 0.5
# Сдвиг бокса в долях стороны листа: 0.001 ≈ 4 px на листе 4000 px. Ниже — шум
# округления: yolo_validated.txt пересобирается из COCO и расходится с
# yolo_predicted.txt в шестом знаке даже там, где оператор не трогал бокс.
BOX_EPS = 0.001
# Радиус, в котором точка перекрёстка считается той же. 15 px — размер маркера,
# который клиент кладёт в `points_validated.json` полем `size`.
POINT_RADIUS = 15.0
# Сдвиг точки, ниже которого она «принята без правки» (координаты целые).
POINT_EPS = 0.5


# --------------------------------------------------------------------------
# Геометрия: сопоставление объектов без `id`
# --------------------------------------------------------------------------

def _iou(a, b) -> float:
    """IoU двух рамок `(x1, y1, x2, y2)` в одной системе координат."""
    ix1, iy1 = max(a[0], b[0]), max(a[1], b[1])
    ix2, iy2 = min(a[2], b[2]), min(a[3], b[3])
    iw, ih = ix2 - ix1, iy2 - iy1
    if iw <= 0 or ih <= 0:
        return 0.0
    inter = iw * ih
    area_a = max(0.0, a[2] - a[0]) * max(0.0, a[3] - a[1])
    area_b = max(0.0, b[2] - b[0]) * max(0.0, b[3] - b[1])
    union = area_a + area_b - inter
    return inter / union if union > 0 else 0.0


def _greedy(cand, n_before: int, n_after: int):
    """Жадное сопоставление по отсортированным кандидатам `(вес, i, j)`.

    Вес уже отсортирован «лучшее первым»; ничьи разбиваются индексами, поэтому
    результат не зависит от порядка перебора и повторяется от прогона к прогону.
    """
    used_b: set[int] = set()
    used_a: set[int] = set()
    pairs = []
    for _w, i, j in cand:
        if i in used_b or j in used_a:
            continue
        used_b.add(i)
        used_a.add(j)
        pairs.append((i, j))
    lost = [i for i in range(n_before) if i not in used_b]
    new = [j for j in range(n_after) if j not in used_a]
    return pairs, lost, new


def match_boxes(before, after, thr: float = IOU_MATCH):
    """Пары рамок по IoU ≥ thr; остаток — удалённые и добавленные."""
    cand = []
    for i, b in enumerate(before):
        for j, a in enumerate(after):
            iou = _iou(b, a)
            if iou >= thr:
                cand.append((-iou, i, j))
    cand.sort()
    return _greedy(cand, len(before), len(after))


def match_points(before, after, radius: float = POINT_RADIUS):
    """Пары точек в радиусе; остаток — удалённые и добавленные."""
    cand = []
    for i, (bx, by) in enumerate(before):
        for j, (ax, ay) in enumerate(after):
            dist = ((ax - bx) ** 2 + (ay - by) ** 2) ** 0.5
            if dist <= radius:
                cand.append((dist, i, j))
    cand.sort()
    return _greedy(cand, len(before), len(after))


def modal_shift(before, after) -> tuple[int, int, float]:
    """Самое частое смещение «точка → ближайшая к ней» и его доля.

    Ловит сдвиг начала координат: пара, снятая на разных обрезках листа, даёт
    не правки оператора, а перенос всего набора целиком (замер 2026-08-18 на
    `8d14cf73`: +26/−21 px у 66 точек из 154 при разбросе ±2 px).
    """
    if not before or not after:
        return 0, 0, 0.0
    offsets: dict[tuple[int, int], int] = {}
    for ax, ay in after:
        bx, by = min(before, key=lambda p: (p[0] - ax) ** 2 + (p[1] - ay) ** 2)
        key = (round(ax - bx), round(ay - by))
        offsets[key] = offsets.get(key, 0) + 1
    (dx, dy), hits = max(offsets.items(), key=lambda kv: (kv[1], kv[0]))
    return dx, dy, hits / len(after)


# --------------------------------------------------------------------------
# Замер по стадиям
# --------------------------------------------------------------------------

def _read_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def _yolo_boxes(path: Path):
    """Строки YOLO `cls cx cy w h` → `(cls, x1, y1, x2, y2)`, координаты 0..1."""
    out = []
    for line in path.read_text(encoding="utf-8").splitlines():
        parts = line.split()
        if len(parts) < 5:
            continue
        cls = int(float(parts[0]))
        cx, cy, w, h = (float(v) for v in parts[1:5])
        out.append((cls, cx - w / 2, cy - h / 2, cx + w / 2, cy + h / 2))
    return out


def measure_detection(before: Path, after: Path) -> dict:
    bb, aa = _yolo_boxes(before), _yolo_boxes(after)
    pairs, lost, new = match_boxes([b[1:] for b in bb], [a[1:] for a in aa])
    moved = retyped = 0
    for i, j in pairs:
        if any(abs(x - y) > BOX_EPS for x, y in zip(bb[i][1:], aa[j][1:])):
            moved += 1
        if bb[i][0] != aa[j][0]:
            retyped += 1
    return {"before": len(bb), "after": len(aa), "added": len(new),
            "removed": len(lost), "moved": moved, "retyped": retyped}


def _binary_mask(path: Path):
    """Маска как булев массив. Белое = маска, независимо от режима PNG.

    `pipe_mask.png` пишется воркером в градациях серого, а
    `pipe_mask_validated.png` приходит из редактора клиента в RGBA — сравнивать
    их «как есть» нельзя (замер 2026-08-18: альфа сплошь 255, то есть отдельным
    каналом маска не задана, она в RGB).
    """
    from PIL import Image  # локальный импорт: numpy/Pillow нужны только здесь
    import numpy as np

    from modules.pil_limits import apply_pil_pixel_limit
    apply_pil_pixel_limit()   # потолок 16000² (п. 51), не снятие: процесс общий с тестами
    with Image.open(path) as img:
        # `1` (бит на пиксель) даёт булев массив, `P` — индексы палитры:
        # сравнение «> 127» на них молча вернуло бы пустую маску (red-team
        # Ф1-Д.5). Приводятся к виду, где белое = 255.
        if img.mode in ("1", "I;16", "I", "F"):
            arr = np.array(img.convert("L"))
        elif img.mode in ("P", "LA", "PA"):
            arr = np.array(img.convert("RGBA"))
        else:
            arr = np.array(img)
    if arr.ndim == 2:
        return arr > 127
    mask = arr[..., :3].max(axis=2) > 127
    if arr.shape[2] == 4:
        mask &= arr[..., 3] > 127
    return mask


def measure_segmentation(before: Path, after: Path) -> dict:
    b, a = _binary_mask(before), _binary_mask(after)
    if b.shape != a.shape:
        # Разный размер листа — сравнивать нечего, но и молчать нельзя.
        return {"shape_mismatch": 1, "px_before": int(b.sum()),
                "px_after": int(a.sum()), "px_added": 0, "px_removed": 0,
                "changed_ppm": 0}
    added = int((~b & a).sum())
    removed = int((b & ~a).sum())
    return {"shape_mismatch": 0, "px_before": int(b.sum()), "px_after": int(a.sum()),
            "px_added": added, "px_removed": removed,
            "changed_ppm": round((added + removed) * 1_000_000 / b.size)}


def _point_counts(before, after) -> tuple[int, int, int, int]:
    """(добавлено, удалено, сдвинуто, сопоставлено)."""
    pairs, lost, new = match_points(before, after)
    moved = sum(1 for i, j in pairs
                if abs(before[i][0] - after[j][0]) > POINT_EPS
                or abs(before[i][1] - after[j][1]) > POINT_EPS)
    return len(new), len(lost), moved, len(pairs)


def _origin_shift(before, after, matched: int) -> int:
    """Сдвиг начала координат в пикселях; 0 — сдвига нет.

    Считается, только когда сопоставилось меньше половины набора: иначе это
    обычные точечные правки, а не перенос листа.
    """
    if matched >= max(len(before), len(after), 1) / 2:
        return 0
    dx, dy, share = modal_shift(before, after)
    if share < 0.2 or (dx, dy) == (0, 0):
        return 0
    return round((dx * dx + dy * dy) ** 0.5)


def mask_points(mask) -> list:
    """Центры связных компонент бинарной маски как точки `(x, y)`.

    Перекрёсток на маске — закрашенный квадрат вокруг центра (`points*.json`,
    поле `size`), поэтому центр компоненты и есть точка перекрёстка. Порядок
    точек — по (y, x) центра: от метки компоненты результат не зависит.
    ⚠ Слипшиеся квадраты двух близких точек дают ОДНУ компоненту — так же
    их видит и граф (`modules/graph`), поэтому стенд считает так же.
    """
    import numpy as np
    from scipy import ndimage

    labels, count = ndimage.label(mask)
    if count == 0:
        return []
    centers = ndimage.center_of_mass(mask, labels, range(1, count + 1))
    pts = [(float(cx), float(cy)) for cy, cx in centers]   # ndimage: (row, col)
    return sorted(pts, key=lambda p: (round(p[1], 3), round(p[0], 3)))


def _side(paths) -> list:
    """Сторона пары как список путей (одиночный путь — список из одного)."""
    return list(paths) if isinstance(paths, (list, tuple)) else [paths]


def measure_junction(before, after) -> dict:
    """Перекрёстки и мосты — по маскам, которые читает граф.

    `before` / `after` — пары путей `(junction_mask, bridge_mask)`. Точки —
    центры связных компонент, сопоставление в радиусе `POINT_RADIUS`.
    Пиксели (`px_added`/`px_removed`) справочные: оператор правит квадраты
    кистью, и пиксельный шум у края квадрата — не правка перекрёстка.
    Разный размер масок (`shape_mismatch`) не роняет замер: центры
    компонент — координаты листа и сравнимы, пока начало координат общее;
    если нет — это ловит `origin_shift`.
    """
    jb_path, bb_path = _side(before)
    ja_path, ba_path = _side(after)
    jm_b, jm_a = _binary_mask(jb_path), _binary_mask(ja_path)
    bm_b, bm_a = _binary_mask(bb_path), _binary_mask(ba_path)
    jb, ja = mask_points(jm_b), mask_points(jm_a)
    bb, ba = mask_points(bm_b), mask_points(bm_a)
    added, removed, moved, matched = _point_counts(jb, ja)
    br_added, br_removed, br_moved, _br_matched = _point_counts(bb, ba)
    mismatch = int(jm_b.shape != jm_a.shape or bm_b.shape != bm_a.shape)
    px_added = px_removed = 0
    if not mismatch:
        px_added = int((~jm_b & jm_a).sum() + (~bm_b & bm_a).sum())
        px_removed = int((jm_b & ~jm_a).sum() + (bm_b & ~bm_a).sum())
    return {"before": len(jb), "after": len(ja),
            "added": added, "removed": removed, "moved": moved,
            "br_before": len(bb), "br_after": len(ba),
            "br_added": br_added, "br_removed": br_removed, "br_moved": br_moved,
            "px_added": px_added, "px_removed": px_removed,
            "shape_mismatch": mismatch,
            "origin_shift": _origin_shift(jb, ja, matched)}


def measure_graph(before: Path, after: Path) -> dict:
    """Дифф графа классификатором ДН2 (`tools/dn2_edit_diff.py`, пункт 0.9)."""
    b, a = _read_json(before), _read_json(after)
    res = diff_pair(b, a)
    res["before_nodes"] = len(b.get("nodes") or [])
    res["after_nodes"] = len(a.get("nodes") or [])
    res["before_edges"] = len(b.get("links") or [])
    res["after_edges"] = len(a.get("links") or [])
    return res


def measure_contours(before: Path, after: Path) -> dict:
    """Контуры: правка видна внутри самого `contours_validated.json`.

    Файл несёт обе версии полигона (`polygon_auto` и `polygon_validated`) и
    флаг `was_edited`, поэтому «переделан» считается по нему, а `contours_auto`
    нужен только чтобы увидеть узлы, до которых оператор не дошёл.
    """
    auto = _read_json(before).get("nodes") or []
    val = _read_json(after).get("nodes") or []
    edited = sum(1 for n in val
                 if n.get("was_edited")
                 or (n.get("polygon_validated") is not None
                     and n.get("polygon_validated") != n.get("polygon_auto")))
    return {"auto": len(auto), "validated": len(val), "edited": edited,
            "approved": sum(1 for n in val if n.get("status") == "approved"),
            "skipped": sum(1 for n in val if n.get("status") == "skipped"),
            "not_reviewed": max(0, len(auto) - len(val))}


def _norm_text(value) -> str:
    return " ".join(str(value or "").split())


def _ocr_blocks(data: dict, keys) -> list:
    out = []
    for key in keys:
        for block in data.get(key) or []:
            bbox = block.get("bbox")
            if not bbox or len(bbox) != 4:
                continue
            x1, y1, x2, y2 = (float(v) for v in bbox)
            out.append(((min(x1, x2), min(y1, y2), max(x1, x2), max(y1, y2)),
                        _norm_text(block.get("text"))))
    return out


def measure_ocr(before: Path, after: Path) -> dict:
    """OCR: машинные блоки против блоков, оставшихся после правки оператора.

    Тождество блока — только рамка (устойчивого `id` в формате v2 нет), а
    оператор рамки как раз и растягивает: замер 2026-08-18 на `620cc50d` —
    «орифер» → «калорифер 1Б» с IoU 0.18. Поэтому сопоставление в два прохода:
    сперва IoU ≥ 0.5 («та же рамка»), потом остаток по любому пересечению
    («рамку переделали», колонка `box_edited`). Без второго прохода одна правка
    рамки давала +1 добавлено и +1 удалено, и таблица врала на порядок.

    Соглашение о порядке осей в bbox для IoU безразлично: обе стороны пишет
    один конвейер.
    """
    b = _read_json(before)
    a = _read_json(after)
    bb = _ocr_blocks(b, ("target", "secondary"))
    aa = _ocr_blocks(a, ("edited_blocks",))
    pairs, lost, new = match_boxes([x[0] for x in bb], [x[0] for x in aa])
    loose, lost2, new2 = match_boxes([bb[i][0] for i in lost],
                                     [aa[j][0] for j in new], thr=1e-9)
    pairs += [(lost[i], new[j]) for i, j in loose]
    fixed = sum(1 for i, j in pairs if bb[i][1] != aa[j][1])
    return {"before": len(bb), "after": len(aa), "added": len(new2),
            "removed": len(lost2), "text_fixed": fixed,
            "box_edited": len(loose), "bindings": len(a.get("bindings") or [])}


def measure_layout(before: Path, after: Path) -> dict:
    """Раскладка: только состав холста. Координаты у пары разные по построению."""
    b, a = _read_json(before), _read_json(after)
    nb = {n["id"] for n in b.get("nodes") or []}
    na = {n["id"] for n in a.get("nodes") or []}
    eb = {e["id"]: e for e in b.get("links") or []}
    ea = {e["id"]: e for e in a.get("links") or []}
    rewired = sum(1 for eid in set(eb) & set(ea)
                  if (eb[eid].get("source"), eb[eid].get("target"))
                  != (ea[eid].get("source"), ea[eid].get("target")))
    transform = (a.get("graph") or {}).get("canvas_transform") or {}
    return {"node_added": len(na - nb), "node_removed": len(nb - na),
            "edge_added": len(set(ea) - set(eb)),
            "edge_removed": len(set(eb) - set(ea)),
            "edge_rewired": rewired,
            "manual_nodes": sum(1 for n in a.get("nodes") or [] if n.get("manual")),
            "manual_edges": sum(1 for e in a.get("links") or [] if e.get("manual")),
            "operator_saved": 1 if transform.get("operator_saved") else 0}


MEASURE = {
    "detection": measure_detection,
    "segmentation": measure_segmentation,
    "junction": measure_junction,
    "graph": measure_graph,
    "contours": measure_contours,
    "ocr": measure_ocr,
    "layout": measure_layout,
}


# --------------------------------------------------------------------------
# Сбор корпуса
# --------------------------------------------------------------------------

def default_storage() -> Path:
    """Каталог диаграмм: как у воркера (`STORAGE_PATH`), иначе storage репо."""
    env = os.getenv("STORAGE_PATH")
    return Path(env) if env else REPO / "storage" / "diagrams"


def _rel(path: Path) -> str:
    """Путь от корня репо, если он внутри. Иначе — как есть.

    Близнец `edit_bench._rel` и по причине тоже: стенд под тестом получает
    временный корпус и временный эталон ВНЕ дерева, а голый `relative_to`
    падает там `ValueError` ещё на сборке справки argparse — то есть стенд
    нельзя было прогнать от края до края (пункт 1-45).
    """
    try:
        return str(path.relative_to(REPO))
    except ValueError:
        return str(path)


def pair_fingerprint(before, after) -> str:
    """Отпечаток ВХОДА пары — обе её стороны (пункт 1-45, идиома GATE-6).

    Эталон ключуется по `uid8/стадия` и до 1-45 не помнил, НА КАКИХ данных
    он снят. Корпус в `storage/` живой: обычный запуск конвейера переписывает
    артефакты под тем же uid, и разница «эталон 18.08 против файлов 19.08»
    читалась как рост правок оператора, то есть как регресс модели.

    Считается по БАЙТАМ, а не по разобранному содержимому, — в отличие от
    `corpus.data_fingerprint()` у ПР1. Две причины: половина пар вообще не
    json (`yolo_*.txt`, `pipe_mask*.png`), а EOL-ловушки здесь нет — эти
    файлы лежат вне git (`.gitignore:32`), и `.gitattributes` их не трогает.
    """
    digest = hashlib.sha256()
    for path in _side(before) + _side(after):
        digest.update(hashlib.sha256(path.read_bytes()).digest())
    return digest.hexdigest()


def _label(rel) -> str:
    """Сторона пары для печати: несколько файлов — через «+»."""
    return " + ".join(_side(rel))


def collect(storage: Path, stages=None) -> dict:
    """{uid8: {стадия: {метрики}}} по всем диаграммам, где пара есть на диске.

    Рядом — `inputs` тех же ключей (отпечаток входа каждой пары) и `stale`:
    пары с нарушенным порядком (`до` новее `после`).
    """
    wanted = [s for s in STAGES if stages is None or s[0] in stages]
    rows: dict[str, dict] = {}
    stale: dict[str, list] = {}
    inputs: dict[str, dict] = {}
    report = {"rows": rows, "stale": stale, "inputs": inputs,
              "storage": str(storage), "stages": [s[0] for s in wanted]}
    if not storage.is_dir():
        return report
    for diagram in sorted(p for p in storage.iterdir() if p.is_dir()):
        uid8 = diagram.name[:8]
        for name, rel_before, rel_after in wanted:
            before = [diagram / r for r in _side(rel_before)]
            after = [diagram / r for r in _side(rel_after)]
            if not all(path.exists() for path in before + after):
                continue
            arg_b = before if isinstance(rel_before, tuple) else before[0]
            arg_a = after if isinstance(rel_after, tuple) else after[0]
            rows.setdefault(uid8, {})[name] = MEASURE[name](arg_b, arg_a)
            inputs.setdefault(uid8, {})[name] = pair_fingerprint(before, after)
            newest_before = max(path.stat().st_mtime for path in before)
            oldest_after = min(path.stat().st_mtime for path in after)
            if newest_before > oldest_after + 1:
                stale.setdefault(uid8, []).append(name)
    return report


# --------------------------------------------------------------------------
# Печать
# --------------------------------------------------------------------------

def _stage_keys(rows: dict, stage: str) -> list:
    keys: list[str] = []
    for row in rows.values():
        for key in row.get(stage, {}):
            if key not in keys:
                keys.append(key)
    return keys


def print_report(report: dict) -> None:
    rows, stale = report["rows"], report["stale"]
    print(f"корпус: {report['storage']} — диаграмм с парами {len(rows)}")
    for stage, rel_before, rel_after in STAGES:
        if stage not in report["stages"]:
            continue
        have = {uid: row[stage] for uid, row in rows.items() if stage in row}
        print(f"\n=== {stage}: {_label(rel_before)} → {_label(rel_after)} "
              f"— пар {len(have)}")
        if not have:
            print("    пар нет")
            continue
        keys = _stage_keys(rows, stage)
        edits = set(EDIT[stage])
        head = "uid".ljust(10) + " ".join(
            (k + ("*" if k in edits else "")).rjust(13) for k in keys)
        print(head)
        print("-" * len(head))
        for uid in sorted(have):
            mark = "!" if stage in stale.get(uid, []) else " "
            print(mark + uid.ljust(9) + " ".join(
                str(have[uid].get(k, "")).rjust(13) for k in keys))
        print("    медиана: " + ", ".join(
            f"{k}={statistics.median([have[u].get(k, 0) for u in have]):g}"
            for k in keys if k in edits))
    if stale:
        print("\n! пары с нарушенным порядком (файл «до» новее файла «после» — "
              "стадию перезапустили после правки оператора, числа не читать "
              "как правки):")
        for uid in sorted(stale):
            print(f"    {uid}: {', '.join(stale[uid])}")
    print("\n* — колонки «объём правок»: только они судятся в --check")


# --------------------------------------------------------------------------
# Эталон и вердикт
# --------------------------------------------------------------------------

def read_baseline() -> dict:
    """Эталон в нынешнем виде: `{"rows": ..., "inputs": ...}`.

    Плоский вид `{uid8: {стадия: числа}}` — эталон, снятый до пункта 1-45.
    Отпечатков входа в нём нет, и это читается не как «вход тот же», а как
    «эталон не может назвать данные, о которых судит»: та же развилка, что
    у версии 2 эталона «Ручной правки» (`TESTING §8.2`).
    """
    if not BASELINE.exists():
        return {"rows": {}, "inputs": {}}
    raw = json.loads(BASELINE.read_text(encoding="utf-8"))
    if raw.get("version"):
        return {"rows": raw.get("rows") or {}, "inputs": raw.get("inputs") or {}}
    return {"rows": raw, "inputs": {}}


def verdict(rows: dict, base: dict, inputs: dict) -> tuple[int, list]:
    """(код возврата, строки отчёта) — сравнение с эталоном.

    Три исхода (`PROTOCOL §5`), и вердикт О КОДЕ собирается только из
    НАБЛЮДЕНИЙ (`PROTOCOL §Гейты`, правило заведено пунктом 1-44):
    2 — СУДИТЬ НЕЧЕМ: пусто в замере или в эталоне, ни одного общего uid,
        эталон не помнит отпечатков входа, пара эталона не измерена (её нет
        на диске) или вход пары не тот, на котором эталон снят;
    1 — вырос объём правок: оператору пришлось доделывать больше. Это
        единственное здешнее наблюдение, которое говорит о коде;
    0 — не хуже эталона.

    ⛔ До 1-45 пропавшая пара шла в один счётчик с ростом правок, и стенд
    отдавал **1 «рост правок: 1»** при НУЛЕ строк «ХУЖЕ» (замер §109: весь
    `bad` — это «ПРОПАЛА `8d14cf73/layout`»). Асимметрия была и внутри
    одного стенда: пропала ВСЯ диаграмма — «пропуск» и exit 0, пропала ОДНА
    пара — «регресс» и exit 1. Обе пропажи — одно и то же отсутствие
    наблюдения, и обе теперь «судить нечем».

    Доказанный рост сильнее неполноты (1-25): пара без вердикта не глушит
    выросшего соседа, иначе хватило бы стереть один артефакт, чтобы стенд
    замолчал обо всех.
    """
    lines: list[str] = []
    known = base.get("rows") or {}
    known_inputs = base.get("inputs") or {}
    if not known:
        return 2, ["эталона нет или он пуст — сначала --write-baseline"]
    if not rows:
        return 2, ["замер пуст: ни одной пары не найдено — данных корпуса нет"]
    common = set(rows) & set(known)
    if not common:
        return 2, [f"ни одного uid эталона нет на диске (в эталоне {len(known)}, "
                   f"замерено {len(rows)}) — судить нечем"]
    if not known_inputs:
        return 2, ["эталон не помнит отпечатков входа — он снят до пункта 1-45, "
                   "и его числа могут относиться к другим артефактам (корпус "
                   "в storage живой, TESTING §3). Лечится пересъёмом (Д6)"]
    worse, unjudged = 0, []
    for uid in sorted(set(known) - set(rows)):
        lines.append(f"НЕ ИЗМЕРЕНА {uid}: диаграммы эталона нет на диске")
        unjudged.append(uid)
    for uid in sorted(set(rows) - set(known)):
        lines.append(f"новое   {uid}: диаграммы нет в эталоне — пропуск")
    for uid in sorted(common):
        for stage in [s[0] for s in STAGES]:
            was, now = known[uid].get(stage), rows[uid].get(stage)
            if was is None:
                if now is not None:
                    lines.append(f"новое   {uid}/{stage}: в эталоне нет — пропуск")
                continue
            if now is None:
                lines.append(f"НЕ ИЗМЕРЕНА {uid}/{stage}: пара была в эталоне, "
                             f"на диске её нет — о ней вердикта нет")
                unjudged.append(f"{uid}/{stage}")
                continue
            was_input = (known_inputs.get(uid) or {}).get(stage)
            now_input = (inputs.get(uid) or {}).get(stage)
            if was_input != now_input:
                lines.append(f"ВХОД НЕ ТОТ {uid}/{stage}: артефакты пары сменились "
                             f"({(was_input or 'нет')[:12]} -> "
                             f"{(now_input or 'нет')[:12]}) — числа эталона сняты "
                             f"на других данных")
                unjudged.append(f"{uid}/{stage}")
                continue
            for key in EDIT[stage]:
                old, new = was.get(key, 0), now.get(key, 0)
                if new > old:
                    lines.append(f"ХУЖЕ    {uid}/{stage}: {key} {old} -> {new}")
                    worse += 1
                elif new < old:
                    lines.append(f"лучше   {uid}/{stage}: {key} {old} -> {new}")
    lines.append(f"\nрост правок: {worse}")
    if unjudged:
        shown = ", ".join(unjudged[:5]) + ("…" if len(unjudged) > 5 else "")
        lines.append(f"[СУДИТЬ НЕЧЕМ] без вердикта {len(unjudged)}: {shown}")
    if worse:                        # доказанный рост сильнее неполноты (1-25)
        return 1, lines
    return (2 if unjudged else 0), lines


# --------------------------------------------------------------------------
# Выгрузка набора «выход автомата / правка оператора» (Ф1-Д.5)
# --------------------------------------------------------------------------
#
# Каталог на лист (`<out>/<uid>/`):
#   original.png                     — лист, который видел детектор
#   detection/predicted.txt          — YOLO автомата (байтовая копия)
#   detection/validated.txt          — YOLO после оператора (байтовая копия)
#   junction/auto.json               — центры перекрёстков/мостов по маскам
#   junction/operator.json           —   автомата и оператора, точки [x, y]
#   graph/auto.json                  — graph.json (байтовая копия: `id`,
#   graph/operator.json              —   `parconn_*` не тронуты)
#   graph/edits.json                 — журнал правок: узлы сопоставлены по
#                                      геометрии и классу, не по `id`
#   ocr/result.json                  — ocr_result.json + `source`
#   ocr/binding.json                 — ocr_binding.json + `source`
#   meta.json                        — проект, станция, альбом, тип листа,
#                                      тип обозначений, версии, флаги проверки;
#                                      чего нет в БД или на диске — null
# Плюс `<out>/index.json`: какие листы выгружены и какие отсеяны (двойники).
#
# Воспроизводимость: два запуска на тех же данных и том же коммите дают
# побайтно одинаковые файлы — ни времени запуска, ни путей машины внутри
# нет, json пишется с `sort_keys`, порядок обхода задан сортировкой.

log = logging.getLogger("pair_bench")

EXPORT_KIND = "pair_bench_export"
EXPORT_VERSION = 1

ORIGINAL = "original/image.png"
# Резервная копия загрузки до очистки рамки (`app/api/frame.py`): отпечаток
# двойника берётся по ней — очистка рамки меняет пиксели, а лист тот же.
ORIGINAL_RAW = "original/image_raw.png"

# Слои-копии: (имя слоя в meta, путь в выгрузке, путь в storage, проверка).
# Копируются БАЙТАМИ после проверки, что файл читается: битый файл в набор
# не едет, слой становится null, причина — в `meta.broken`.
COPY_LAYERS = [
    ("detection.predicted", "detection/predicted.txt",
     "detection/yolo_predicted.txt", "yolo"),
    ("detection.validated", "detection/validated.txt",
     "detection/yolo_validated.txt", "yolo"),
    ("graph.auto", "graph/auto.json", "graph/graph.json", "graph"),
    ("graph.operator", "graph/operator.json", "graph/graph_validated.json",
     "graph"),
]
OCR_LAYERS = [
    ("ocr.result", "ocr/result.json", "ocr/ocr_result.json"),
    ("ocr.binding", "ocr/binding.json", "ocr_binding/ocr_binding.json"),
]
JUNCTION_LAYERS = [
    ("junction.auto", "junction/auto.json", JUNCTION_BEFORE),
    ("junction.operator", "junction/operator.json", JUNCTION_AFTER),
]
LAYER_NAMES = (["original"] + [x[0] for x in COPY_LAYERS]
               + [x[0] for x in JUNCTION_LAYERS] + ["graph.edits"]
               + [x[0] for x in OCR_LAYERS])

OCR_SOURCES = ("surya", "portal")

# Поля листа, которых в схеме БД сегодня нет (`app/models/diagram.py`).
# Читаются из строки `diagrams`, если колонка появится; иначе null.
SHEET_FIELDS = ("station", "album", "sheet_type", "notation_type")

# «Проверен полностью»: этап считается проверенным, если основная ветка
# статуса (`docs/STATUS_MACHINE.md`: статус отражает ветку графа) дошла до
# этого статуса. Контуры и OCR идут параллельно — см. `verified_flags`.
VERIFIED_AT = {
    "detection": "validated_bbox",
    "segmentation": "validated_masks",
    "junction": "validated_junctions",
    "graph": "validated_graph",
    "ocr": "ocr_bound",
}
CONTOUR_STATUSES = ("extracting_contours", "contours_extracted",
                    "contours_validated")

# Ключи весов в конфиге проекта (`configs/projects/<код>/<код>.yaml`).
WEIGHT_KEYS = ("weights", "checkpoint", "base_weights")

# Порог «узел подвинут / изменён в размере», px листа.
NODE_EPS = 0.5


def _dump(obj) -> bytes:
    """Канонический json: одинаковые данные → одинаковые байты."""
    return (json.dumps(obj, ensure_ascii=False, indent=1, sort_keys=True)
            + "\n").encode("utf-8")


def image_fingerprint(path: Path) -> tuple[str, int, int]:
    """(sha256 пикселей, ширина, высота) картинки.

    По пикселям, а не по байтам файла: тот же лист, пересохранённый другим
    кодировщиком PNG (другое сжатие, другие чанки), — тот же лист. Картинка
    приводится к серому: P&ID чёрно-белый, а режим (RGB/L/P) зависит от
    того, чем лист сохраняли перед загрузкой.
    """
    from PIL import Image
    import numpy as np

    from modules.pil_limits import apply_pil_pixel_limit
    apply_pil_pixel_limit()   # потолок 16000² (п. 51), не снятие: процесс общий с тестами
    with Image.open(path) as img:
        arr = np.ascontiguousarray(np.array(img.convert("L")))
    digest = hashlib.sha256()
    digest.update(f"{arr.shape[0]}x{arr.shape[1]}:".encode("ascii"))
    digest.update(arr.tobytes())
    return digest.hexdigest(), int(arr.shape[1]), int(arr.shape[0])


def code_version() -> str | None:
    """Коммит кода, которым снята выгрузка; None — не git-дерево."""
    import subprocess

    try:
        out = subprocess.run(["git", "rev-parse", "HEAD"], cwd=REPO,
                             capture_output=True, text=True, check=True,
                             timeout=30)
    except (OSError, subprocess.SubprocessError) as exc:
        log.warning("версия кода не определена (git rev-parse в %s): %s",
                    REPO, exc)
        return None
    return out.stdout.strip() or None


_WEIGHT_SHA: dict[str, str | None] = {}


def _file_sha(path: Path) -> str | None:
    key = str(path)
    if key not in _WEIGHT_SHA:
        if not path.is_file():
            _WEIGHT_SHA[key] = None
        else:
            digest = hashlib.sha256()
            with path.open("rb") as fh:
                for chunk in iter(lambda: fh.read(1 << 20), b""):
                    digest.update(chunk)
            _WEIGHT_SHA[key] = digest.hexdigest()
    return _WEIGHT_SHA[key]


def project_weights(project_code: str | None,
                    configs: Path | None = None) -> dict | None:
    """Веса из конфига проекта: `{ключ.конфига: {path, sha256}}`.

    `sha256` — null, если файла весов на этой машине нет (в Docker они
    монтируются в `/models`): путь из конфига есть, а версию по содержимому
    назвать нечем. Нет проекта или конфига — null целиком.
    """
    if not project_code:
        return None
    import yaml

    root = configs or (REPO / "configs" / "projects")
    cfg = root / project_code / f"{project_code}.yaml"
    if not cfg.is_file():
        log.warning("конфиг проекта %s не найден: %s — веса null",
                    project_code, cfg)
        return None
    try:
        data = yaml.safe_load(cfg.read_text(encoding="utf-8")) or {}
    except (OSError, yaml.YAMLError) as exc:
        log.warning("конфиг проекта %s не читается (%s): %s — веса null",
                    project_code, cfg, exc)
        return None
    found: dict[str, dict] = {}

    def walk(node, prefix):
        if isinstance(node, dict):
            for key, val in node.items():
                dotted = f"{prefix}.{key}" if prefix else str(key)
                if key in WEIGHT_KEYS and isinstance(val, str):
                    found[dotted] = {"path": val, "sha256": _file_sha(Path(val))}
                else:
                    walk(val, dotted)
        elif isinstance(node, list):
            for idx, val in enumerate(node):
                walk(val, f"{prefix}[{idx}]")

    walk(data, "")
    return found


def load_db_meta(db_url: str) -> dict[str, dict]:
    """Строки `diagrams` (+ имя проекта) по полному uid.

    Сырой SQL, а не модели `app/`: инструмент вне боевого пути и не тянет за
    собой настройки сервера. `SELECT d.*` — чтобы колонки, которых в схеме
    сегодня нет (станция, альбом, …), подхватились сами, когда появятся.
    """
    from sqlalchemy import create_engine, text

    engine = create_engine(db_url)
    try:
        with engine.connect() as conn:
            rows = conn.execute(text(
                "SELECT d.*, p.name AS project_name FROM diagrams d "
                "LEFT JOIN projects p ON p.code = d.project_code")).mappings().all()
    finally:
        engine.dispose()
    out: dict[str, dict] = {}
    for row in rows:
        rec = {}
        for key, val in row.items():
            if hasattr(val, "isoformat"):
                val = val.isoformat()
            elif hasattr(val, "value") and not isinstance(val, (int, float, str)):
                val = val.value
            elif val is not None and not isinstance(val, (bool, int, float, str)):
                val = str(val)
            rec[key] = val
        out[str(row["uid"])] = rec
    return out


def verified_flags(db_row: dict | None) -> dict:
    """«Проверен полностью» по этапам: true / false / null (неизвестно).

    Без строки в БД — всё null: о проверке судить нечем. Статус `error` —
    тоже null (до какого этапа дошли, статус уже не говорит). Контуры
    отслеживаются не основным статусом (`STATUS_MACHINE`, примечание к
    параллельным веткам): true только при статусе `contours_validated`,
    иначе null.
    """
    from app.models.diagram import DiagramStatus

    flags: dict = {k: None for k in (*VERIFIED_AT, "contours")}
    status = (db_row or {}).get("status")
    if not status or status == DiagramStatus.ERROR.value:
        return flags
    order = [s.value for s in DiagramStatus
             if s.value not in CONTOUR_STATUSES and s != DiagramStatus.ERROR]
    if status in CONTOUR_STATUSES:
        # Ветка контуров стартует после `validated_junctions`; где при этом
        # граф и OCR, статус не помнит.
        rank = order.index("validated_junctions")
        for stage in ("detection", "segmentation", "junction"):
            flags[stage] = rank >= order.index(VERIFIED_AT[stage])
        flags["contours"] = True if status == "contours_validated" else None
        return flags
    if status not in order:
        log.warning("неизвестный статус диаграммы %r — флаги проверки null",
                    status)
        return flags
    rank = order.index(status)
    for stage, need in VERIFIED_AT.items():
        flags[stage] = rank >= order.index(need)
    return flags


# --- граф: сопоставление узлов по геометрии и классу -----------------------

def _node_class(node: dict) -> str:
    return str(node.get("class_name") or node.get("type") or "")


def _node_xy(node: dict):
    """Центр узла как (x, y). ⚠ `centroid` лежит `[y, x]`, bbox — `[x, …]`."""
    c = node.get("centroid")
    if c and len(c) == 2:
        return float(c[1]), float(c[0])
    b = _node_box(node)
    if b:
        return (b[0] + b[2]) / 2, (b[1] + b[3]) / 2
    return None


def _node_box(node: dict):
    b = node.get("bbox")
    if not b or len(b) != 4:
        return None
    x1, y1, x2, y2 = (float(v) for v in b)
    return min(x1, x2), min(y1, y2), max(x1, x2), max(y1, y2)


def _close(a: dict, b: dict) -> float | None:
    """Расстояние центров, если узлы геометрически «те же», иначе None.

    Тот же — рамки перекрываются с IoU ≥ 0.5, либо (у точечных узлов:
    перекрёсток, мост, `parconn_*` без площади) центры в `POINT_RADIUS`.
    """
    pa, pb = _node_xy(a), _node_xy(b)
    if pa is None or pb is None:
        return None
    dist = ((pa[0] - pb[0]) ** 2 + (pa[1] - pb[1]) ** 2) ** 0.5
    ba, bb = _node_box(a), _node_box(b)
    if ba and bb and _iou(ba, bb) >= IOU_MATCH:
        return dist
    return dist if dist <= POINT_RADIUS else None


def match_graph_nodes(before: list, after: list):
    """Пары индексов узлов «до/после»: сначала тот же класс, потом любой.

    `id` в тождество НЕ входит: пересборка графа переименовывает узлы
    (`node_N`, `parconn_N`), и сопоставление «по id» читало бы переименование
    как удаление + добавление. Второй проход (класс другой, геометрия та же)
    — это смена класса оператором.
    """
    cand = []
    for i, nb in enumerate(before):
        for j, na in enumerate(after):
            if _node_class(nb) == _node_class(na):
                dist = _close(nb, na)
                if dist is not None:
                    cand.append((dist, i, j))
    cand.sort()
    pairs, lost, new = _greedy(cand, len(before), len(after))
    cand2 = []
    for i in lost:
        for j in new:
            dist = _close(before[i], after[j])
            if dist is not None:
                cand2.append((dist, i, j))
    cand2.sort()
    used_b, used_a, retyped = set(), set(), []
    for _d, i, j in cand2:
        if i in used_b or j in used_a:
            continue
        used_b.add(i)
        used_a.add(j)
        retyped.append((i, j))
    lost = [i for i in lost if i not in used_b]
    new = [j for j in new if j not in used_a]
    return pairs, retyped, lost, new


def _rnd(v):
    return None if v is None else [round(float(x), 2) for x in v]


def graph_edit_log(before: dict, after: dict) -> dict:
    """Журнал правок графа оператором: что добавлено, снято, сдвинуто, …

    Узлы сопоставлены `match_graph_nodes`; рёбра — по паре сопоставленных
    концов (неориентированно, с кратностью). `id` в журнале — ровно те, что
    в файлах: ни один не переименован и не пересчитан.
    """
    nb = list(before.get("nodes") or [])
    na = list(after.get("nodes") or [])
    pairs, retyped, lost, new = match_graph_nodes(nb, na)
    edits: list[dict] = []
    node_map = {}

    def ident(n):
        return n.get("id")

    for i, j in pairs + retyped:
        b, a = nb[i], na[j]
        node_map[ident(b)] = ident(a)
        if (i, j) in retyped:
            edits.append({"op": "node_retyped", "before": ident(b),
                          "after": ident(a), "class_before": _node_class(b),
                          "class_after": _node_class(a)})
        pb, pa = _node_xy(b), _node_xy(a)
        if pb and pa and max(abs(pa[0] - pb[0]), abs(pa[1] - pb[1])) > NODE_EPS:
            edits.append({"op": "node_moved", "before": ident(b),
                          "after": ident(a), "class": _node_class(a),
                          "shift_xy": [round(pa[0] - pb[0], 2),
                                       round(pa[1] - pb[1], 2)]})
        sb, sa = _node_box(b), _node_box(a)
        if sb and sa and any(
                abs((sa[k + 2] - sa[k]) - (sb[k + 2] - sb[k])) > NODE_EPS
                for k in (0, 1)):
            edits.append({"op": "node_resized", "before": ident(b),
                          "after": ident(a), "class": _node_class(a),
                          "bbox_before": _rnd(sb), "bbox_after": _rnd(sa)})
        if (b.get("kks_full") or None) != (a.get("kks_full") or None):
            edits.append({"op": "node_kks_changed", "before": ident(b),
                          "after": ident(a), "kks_before": b.get("kks_full"),
                          "kks_after": a.get("kks_full")})
    for i in lost:
        b = nb[i]
        edits.append({"op": "node_removed", "before": ident(b), "after": None,
                      "class": _node_class(b), "bbox": _rnd(_node_box(b)),
                      "xy": _rnd(_node_xy(b))})
    for j in new:
        a = na[j]
        edits.append({"op": "node_added", "before": None, "after": ident(a),
                      "class": _node_class(a), "bbox": _rnd(_node_box(a)),
                      "xy": _rnd(_node_xy(a))})

    def key(s, t):
        return tuple(sorted((str(s), str(t))))

    after_by_key: dict[tuple, list] = {}
    for e in after.get("links") or []:
        after_by_key.setdefault(key(e.get("source"), e.get("target")), []).append(e)
    for e in before.get("links") or []:
        src, tgt = e.get("source"), e.get("target")
        msrc = node_map.get(src) if src is not None else None
        mtgt = node_map.get(tgt) if tgt is not None else None
        bucket = None
        if (src is None or msrc is not None) and (tgt is None or mtgt is not None):
            bucket = after_by_key.get(key(msrc, mtgt))
        if bucket:
            a = bucket.pop(0)
            if (e.get("diameter_text") or None) != (a.get("diameter_text") or None):
                edits.append({"op": "edge_diameter_changed",
                              "before": e.get("id"), "after": a.get("id"),
                              "dn_before": e.get("diameter_text"),
                              "dn_after": a.get("diameter_text")})
            continue
        edits.append({"op": "edge_removed", "before": e.get("id"), "after": None,
                      "source": src, "target": tgt})
    for bucket in after_by_key.values():
        for a in bucket:
            edits.append({"op": "edge_added", "before": None, "after": a.get("id"),
                          "source": a.get("source"), "target": a.get("target")})

    edits.sort(key=lambda r: (r["op"], str(r.get("before")), str(r.get("after"))))
    counts: dict[str, int] = {}
    for rec in edits:
        counts[rec["op"]] = counts.get(rec["op"], 0) + 1
    return {"version": 1,
            "match": {"nodes": "class+geometry", "iou": IOU_MATCH,
                      "radius_px": POINT_RADIUS, "eps_px": NODE_EPS},
            "node_map": sorted([[str(k), str(v)] for k, v in node_map.items()]),
            "edits": edits, "counts": counts}


# --- один лист ---------------------------------------------------------------

def _check_layer(kind: str, raw: bytes):
    """Разобрать слой; исключение — слой битый (вызывающий запишет причину)."""
    if kind == "yolo":
        for line in raw.decode("utf-8").splitlines():
            parts = line.split()
            if parts and len(parts) < 5:
                raise ValueError(f"строка YOLO короче 5 полей: {line!r}")
            if parts:
                values = [float(v) for v in parts[:5]]
                if not all(math.isfinite(v) for v in values):
                    # int(float("inf")) — OverflowError, а не ValueError:
                    # уронил бы всю выгрузку (ревью Fable R2).
                    raise ValueError(f"строка YOLO с inf/nan: {line!r}")
                int(values[0])
        return None
    data = json.loads(raw.decode("utf-8"))
    if kind == "graph" and not (isinstance(data, dict)
                                and isinstance(data.get("nodes"), list)):
        raise ValueError("нет списка nodes — это не node-link граф")
    return data


def _ocr_source(data, inherited: str | None = None) -> str:
    """Кто распознал текст: `surya` (воркер) или `portal`.

    Читается из самого файла (поле `source` верхнего уровня), если он его
    несёт; иначе — унаследовано от `result.json` листа, иначе `surya`:
    единственный распознаватель в коде — конвейер воркера (`worker/tasks/ocr.py`).
    """
    if isinstance(data, dict) and data.get("source") in OCR_SOURCES:
        return data["source"]
    return inherited or "surya"


def _err(exc: BaseException) -> str:
    return f"{type(exc).__name__}: {exc}"


def _broken_reason(exc: BaseException, path: PurePath, diagram: PurePath) -> str:
    """Причина битого слоя для `meta.broken`: без путей машины.

    Собирается самим кодом, а не из `str(exc)`: у OSError (и PIL
    `UnidentifiedImageError`) там абсолютный путь, причём через `%r` —
    на Windows и в каталогах с `\\`/кавычками его не вырезать подстрокой
    (ревью Fable R4, R2-1). Берётся тип, у OSError — `strerror` (без имени
    файла), у прочих (json, разбор слоя, SyntaxError PIL) — текст: он из
    содержимого файла, не из пути. Путь — относительно каталога листа;
    полный — только в логе.
    """
    if isinstance(exc, OSError):
        detail = exc.strerror
    else:
        detail = str(exc)
    rel = path.relative_to(diagram).as_posix()
    name = type(exc).__name__
    return f"{name}: {detail} ({rel})" if detail else f"{name} ({rel})"


def _junction_points(paths) -> dict:
    jm, bm = (_binary_mask(p) for p in paths)
    return {"junctions": [[round(x, 2), round(y, 2)] for x, y in mask_points(jm)],
            "bridges": [[round(x, 2), round(y, 2)] for x, y in mask_points(bm)],
            "shape_hw": [int(jm.shape[0]), int(jm.shape[1])],
            "bridge_shape_hw": [int(bm.shape[0]), int(bm.shape[1])],
            "source": "mask",
            "axes": "points [x, y]"}


def build_sheet(diagram: Path) -> dict:
    """Всё, что едет в каталог листа: `{файлы: байты}`, слои, поломки.

    Ничего не пишет — запись делает `export_dataset`, когда известно, что
    лист не двойник.
    """
    files: dict[str, bytes | Path] = {}
    layers: dict[str, str | None] = {name: None for name in LAYER_NAMES}
    broken: dict[str, str] = {}
    uid = diagram.name

    def fail(layer, path, exc):
        broken[layer] = _broken_reason(exc, path, diagram)
        log.warning("лист %s: слой %s битый (%s): %s", uid, layer, path,
                    _err(exc))

    original = diagram / ORIGINAL
    fingerprint = width = height = None
    fp_source = None
    if original.is_file():
        try:
            # Сам лист декодируется всегда: обрезанный image.png не должен
            # уехать в набор только потому, что рядом цел image_raw.png
            # (ревью Fable R3).
            fingerprint, width, height = image_fingerprint(original)
            fp_source = ORIGINAL
            # Путь, а не байты: лист — самый тяжёлый файл, и держать все
            # листы корпуса в памяти до записи незачем.
            files["original.png"] = original
            layers["original"] = "original.png"
        except (OSError, ValueError, SyntaxError) as exc:
            # PIL поднимает UnidentifiedImageError (OSError) и SyntaxError
            # на битом PNG.
            fingerprint = width = height = fp_source = None
            fail("original", original, exc)
        raw = diagram / ORIGINAL_RAW
        if layers["original"] and raw.is_file():
            # Отпечаток — по загрузке до очистки рамки; размер — у листа,
            # который едет в набор. Битый raw не снимает исправный лист:
            # отпечаток остаётся по image.png.
            try:
                fingerprint = image_fingerprint(raw)[0]
                fp_source = ORIGINAL_RAW
            except (OSError, ValueError, SyntaxError) as exc:
                fail("original.raw", raw, exc)

    parsed: dict[str, Any] = {}
    for layer, out_rel, src_rel, kind in COPY_LAYERS:
        src = diagram / src_rel
        if not src.is_file():
            continue
        try:
            raw_bytes = src.read_bytes()
            parsed[layer] = _check_layer(kind, raw_bytes)
        except (OSError, ValueError) as exc:     # JSONDecodeError ⊂ ValueError
            fail(layer, src, exc)
            continue
        files[out_rel] = raw_bytes
        layers[layer] = out_rel

    for layer, out_rel, rels in JUNCTION_LAYERS:
        paths = [diagram / r for r in rels]
        if not all(p.is_file() for p in paths):
            continue
        try:
            files[out_rel] = _dump(_junction_points(paths))
        except (OSError, ValueError, SyntaxError) as exc:
            fail(layer, paths[0].parent, exc)
            continue
        layers[layer] = out_rel

    if parsed.get("graph.auto") is not None and parsed.get("graph.operator") is not None:
        try:
            files["graph/edits.json"] = _dump(
                graph_edit_log(parsed["graph.auto"], parsed["graph.operator"]))
            layers["graph.edits"] = "graph/edits.json"
        except (TypeError, ValueError, KeyError, AttributeError) as exc:
            # json разобрался, а внутри мусор (`centroid: [null, 5]`, узел —
            # не объект): один лист не должен ронять всю выгрузку.
            fail("graph.edits", diagram / "graph", exc)

    result_source = None
    for layer, out_rel, src_rel in OCR_LAYERS:
        src = diagram / src_rel
        if not src.is_file():
            continue
        try:
            data = _check_layer("json", src.read_bytes())
        except (OSError, ValueError) as exc:
            fail(layer, src, exc)
            continue
        source = _ocr_source(data, result_source)
        if layer == "ocr.result":
            result_source = source
        if isinstance(data, dict):
            out = dict(data)
            out["source"] = source
        else:                                    # legacy: список привязок
            out = {"source": source, "bindings": data}
        files[out_rel] = _dump(out)
        layers[layer] = out_rel

    return {"uid": uid, "files": files, "layers": layers, "broken": broken,
            "fingerprint": fingerprint, "fingerprint_source": fp_source,
            "width": width, "height": height}


def sheet_meta(sheet: dict, db_row: dict | None, code: str | None,
               twins: list) -> dict:
    """meta.json листа. Чего нет в БД (или БД не дали) — null."""
    row = db_row or {}
    project = row.get("project_code")
    return {
        "uid": sheet["uid"],
        "project": project,
        "project_name": row.get("project_name"),
        **{field: row.get(field) for field in SHEET_FIELDS},
        "number": row.get("number"),
        "original_filename": row.get("original_filename"),
        "status": row.get("status"),
        "in_db": db_row is not None,
        "image": {"sha256_pixels": sheet["fingerprint"],
                  "fingerprint_of": sheet["fingerprint_source"],
                  "width": sheet["width"], "height": sheet["height"]},
        "versions": {"code": code,
                     "detection_model": row.get("detection_model"),
                     "weights": project_weights(project)},
        "verified": verified_flags(db_row),
        "layers": sheet["layers"],
        "broken": sheet["broken"],
        "duplicates": sorted(twins),
    }


def export_dataset(storage: Path, out: Path, db_meta: dict | None = None,
                   code: str | None = None) -> dict:
    """Выгрузить набор из `storage` в `out`. Возвращает содержимое index.json.

    `db_meta` — `{uid: строка diagrams}` (`load_db_meta`); None — БД не
    дали, все поля из БД null. Повторно загруженные листы (тот же отпечаток
    пикселей) отсеиваются: остаётся лист с бОльшим числом слоёв, при равенстве
    — с меньшим uid; отсеянные перечислены в `index.json` и в `duplicates`
    оставленного. Листы, помеченные в БД удалёнными, не выгружаются.

    Пишется во временный каталог рядом и подменяет `out` целиком: прошлая
    выгрузка не оставит в новой листов и слоёв, которых больше нет. Чужой
    непустой каталог не трогается — `FileExistsError`. Если не осталось ни
    одного листа, непустой `out` не трогается (вернётся index с `sheets: []`).
    """
    out_abs, storage_abs = out.resolve(), storage.resolve()
    if (out_abs == storage_abs or storage_abs in out_abs.parents
            or out_abs in storage_abs.parents):
        # Выгрузка внутри хранилища: второй запуск увидел бы её как ещё один
        # «лист» и разошёлся бы с первым (red-team Ф1-Д.5).
        raise FileExistsError(
            f"{out} пересекается с хранилищем {storage} — выгрузка вне его")
    if out.exists() and not out.is_dir():
        raise FileExistsError(f"{out} — файл, а не каталог выгрузки")
    if out.exists() and any(out.iterdir()):
        marker = out / "index.json"
        try:
            ours = json.loads(marker.read_text(encoding="utf-8")).get("kind") == EXPORT_KIND
        except (OSError, ValueError, AttributeError):
            ours = False
        if not ours:
            raise FileExistsError(
                f"{out} не пуст и это не выгрузка pair_bench — не перезаписываю")
    db = db_meta or {}
    sheets, dropped = [], {}
    if storage.is_dir():
        for diagram in sorted(p for p in storage.iterdir() if p.is_dir()):
            row = db.get(diagram.name)
            if row is not None and row.get("is_deleted"):
                dropped[diagram.name] = {"reason": "deleted_in_db"}
                continue
            sheet = build_sheet(diagram)
            if not any(sheet["layers"].values()):
                dropped[diagram.name] = {"reason": "no_layers"}
                continue
            sheets.append(sheet)

    by_fp: dict[str, list] = {}
    for sheet in sheets:
        if sheet["fingerprint"]:
            by_fp.setdefault(sheet["fingerprint"], []).append(sheet)
    twins_of: dict[str, list] = {}
    for group in by_fp.values():
        group.sort(key=lambda s: (-sum(1 for v in s["layers"].values() if v),
                                  s["uid"]))
        keeper = group[0]
        for twin in group[1:]:
            dropped[twin["uid"]] = {"reason": "duplicate", "of": keeper["uid"]}
            twins_of.setdefault(keeper["uid"], []).append(twin["uid"])
    kept = [s for s in sheets if s["uid"] not in dropped]
    index = {"kind": EXPORT_KIND, "version": EXPORT_VERSION,
             "code": code, "db": db_meta is not None,
             "sheets": [s["uid"] for s in kept], "dropped": dropped}
    if not kept and out.exists() and any(out.iterdir()):
        # Опечатка в --storage или все листы отсеяны: пустой результат не
        # затирает прошлую выгрузку (ревью Fable R1).
        log.error("ни одного листа из %s — прошлая выгрузка %s не тронута",
                  storage, out)
        return index

    tmp =out.parent / f".{out.name}.tmp-{os.getpid()}"
    if tmp.exists():
        shutil.rmtree(tmp)
    try:
        for sheet in kept:
            base = tmp / sheet["uid"]
            for rel, data in sorted(sheet["files"].items()):
                path = base / rel
                path.parent.mkdir(parents=True, exist_ok=True)
                if isinstance(data, Path):
                    shutil.copyfile(data, path)
                else:
                    path.write_bytes(data)
            meta = sheet_meta(sheet, db.get(sheet["uid"]), code,
                              twins_of.get(sheet["uid"], []))
            (base / "meta.json").write_bytes(_dump(meta))
        tmp.mkdir(parents=True, exist_ok=True)
        (tmp / "index.json").write_bytes(_dump(index))
        if out.exists():
            shutil.rmtree(out)
        tmp.replace(out)
    except BaseException:
        shutil.rmtree(tmp, ignore_errors=True)
        raise
    return index


def run_export(storage: Path, out: Path, db_url: str | None) -> int:
    """CLI-обёртка выгрузки: 0 — выгружен хоть один лист, 2 — нечего/некуда."""
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    db_meta = None
    if db_url:
        from sqlalchemy.exc import SQLAlchemyError

        try:
            db_meta = load_db_meta(db_url)
        except (SQLAlchemyError, OSError, ImportError) as exc:
            # Без БД выгрузка была бы молча беднее (всё null) — это не тот
            # набор, что просили. Отказ громкий, exit 2 «судить нечем».
            log.error("БД недоступна (%s): %s — выгрузка не сделана",
                      db_url.split("@")[-1], _err(exc))
            return 2
    try:
        index = export_dataset(storage, out, db_meta, code_version())
    except FileExistsError as exc:
        log.error("%s", exc)
        return 2
    print(f"выгружено листов: {len(index['sheets'])} -> {out}")
    for uid, why in sorted(index["dropped"].items()):
        extra = f" (двойник {why['of']})" if why.get("of") else ""
        print(f"    отсеян {uid}: {why['reason']}{extra}")
    if not index["sheets"]:
        print("ни одного листа — выгружать нечего")
        return 2
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(
        description="ДН4: диффы артефактов «до/после оператора»")
    ap.add_argument("--storage", type=Path, default=None,
                    help="каталог storage/diagrams (по умолчанию STORAGE_PATH или репо)")
    ap.add_argument("--stage", action="append",
                    choices=[s[0] for s in STAGES],
                    help="считать только эту пару (можно повторять)")
    ap.add_argument("--json", type=Path, default=None, help="выгрузить числа в json")
    ap.add_argument("--write-baseline", action="store_true",
                    help=f"заморозить эталон в {_rel(BASELINE)}")
    ap.add_argument("--check", action="store_true",
                    help="сравнить с эталоном, exit 1 при росте правок")
    ap.add_argument("--export", type=Path, default=None, metavar="DIR",
                    help="выгрузить набор «автомат / оператор» по листам в DIR "
                         "(Ф1-Д.5); прошлая выгрузка в DIR заменяется целиком")
    ap.add_argument("--db-url", default=None,
                    help="БД для meta.json (проект, номер, статус, модель); "
                         "без неё поля из БД — null")
    args = ap.parse_args(argv)
    if args.export is not None:
        if args.stage or args.check or args.write_baseline or args.json:
            ap.error("--export — отдельный режим: без --stage/--check/"
                     "--write-baseline/--json")
        return run_export(args.storage or default_storage(), args.export,
                          args.db_url)
    if args.db_url:
        ap.error("--db-url нужен только вместе с --export")
    if args.stage and (args.check or args.write_baseline):
        # Иначе неотобранные пары выглядели бы как пропавшие с диска.
        ap.error("--stage сочетается только с отчётом: эталон и --check "
                 "работают по всем парам сразу")

    storage = args.storage or default_storage()
    report = collect(storage, args.stage)
    rows = report["rows"]
    print_report(report)

    if args.json:
        args.json.write_text(json.dumps(rows, ensure_ascii=False, indent=1),
                             encoding="utf-8")
        print(f"\nчисла -> {args.json}")
    if args.write_baseline:
        if not rows:
            print("\nзамер пуст — эталон не тронут")
            return 2
        BASELINE.parent.mkdir(parents=True, exist_ok=True)
        BASELINE.write_text(json.dumps(
            {"version": BASELINE_VERSION, "rows": rows,
             "inputs": report["inputs"]},
            ensure_ascii=False, indent=1, sort_keys=True), encoding="utf-8")
        print(f"\nэталон заморожен -> {_rel(BASELINE)}")
    if args.check:
        code, lines = verdict(rows, read_baseline(), report["inputs"])
        print()
        for line in lines:
            print(line)
        return code
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
