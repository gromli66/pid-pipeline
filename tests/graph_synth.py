"""Синтетические входы сборщика графа (п. 43 плана работ) — без реальных листов.

Два источника одних и тех же пяти файлов, что кладёт конвейер в
`storage/diagrams/<uid>/` (`segmentation/node_mask.png`,
`junction/junction_mask_validated.png`, `junction/bridge_mask_validated.png`,
`skeleton/skeleton_final.png`, `detection/coco_validated.json`, `original/image.png`):

* `make_synthetic_sheet` — случайная «обвязка» листа H×W по зерну: прямоугольники
  оборудования (часть с дыркой), стыки, трубы-ломаные, мосты на пересечениях
  (валидные 2+2 и битые), боксы napravlenie с направлением. Нарочно кладёт объекты
  **на край листа** (строка 0, столбец 0, последняя строка/столбец, углы) и вплотную
  друг к другу — главный риск окон `find_objects`/`findContours` (п. 43).
* `rasterize_graph_fixture` — граф-фикстура `tests/fixtures/graph/*.json`
  обратно в маски его растра (bbox оборудования, стыки по centroid/area, рёбра
  по source/waypoints/target).

Ось: centroid/точки/path графа — `[y, x]`; bbox и COCO — `[x, ...]`;
`cv2.line`/`cv2.rectangle` берут точки `(x, y)`. Все переходы — здесь, явно.
Выход детерминирован зерном (numpy `default_rng`, отрисовка cv2 без сглаживания).
"""
from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import numpy as np

MASK_FILES = {
    "equipment": "segmentation/node_mask.png",
    "connection": "junction/junction_mask_validated.png",
    "bridge": "junction/bridge_mask_validated.png",
    "skeleton": "skeleton/skeleton_final.png",
}
COCO_FILE = "detection/coco_validated.json"
ORIGINAL_FILE = "original/image.png"
NAPRAVLENIE_CATEGORY = 41          # class_id 40 + 1 (COCO category_id = class_id + 1)
_DIRECTIONS = ("left", "right", "up", "down")


def _save_mask(path: Path, mask: np.ndarray) -> None:
    import cv2
    path.parent.mkdir(parents=True, exist_ok=True)
    ok = cv2.imwrite(str(path), (mask.astype(np.uint8) * 255))
    if not ok:
        raise OSError(f"graph_synth: не записан {path}")


def write_inputs(d: Path, masks: Dict[str, np.ndarray], coco_anns: List[Dict],
                 original: Optional[np.ndarray] = None) -> Path:
    """Разложить маски/COCO/оригинал по путям storage. Возвращает `d`."""
    import cv2
    d = Path(d)
    h, w = masks["skeleton"].shape
    for key, rel in MASK_FILES.items():
        _save_mask(d / rel, masks[key])
    coco = {
        "images": [{"id": 1, "width": int(w), "height": int(h), "file_name": "image.png"}],
        "categories": [{"id": i, "name": str(i)} for i in range(1, 60)],
        "annotations": coco_anns,
    }
    (d / COCO_FILE).parent.mkdir(parents=True, exist_ok=True)
    (d / COCO_FILE).write_text(json.dumps(coco), encoding="utf-8")
    if original is not None:
        (d / ORIGINAL_FILE).parent.mkdir(parents=True, exist_ok=True)
        if not cv2.imwrite(str(d / ORIGINAL_FILE), original):
            raise OSError(f"graph_synth: не записан {d / ORIGINAL_FILE}")
    return d


def _ann(ann_id: int, category: int, x1: int, y1: int, x2: int, y2: int,
         direction: Optional[str] = None) -> Dict:
    a = {"id": ann_id, "image_id": 1, "category_id": int(category),
         "bbox": [int(x1), int(y1), int(x2 - x1), int(y2 - y1)],
         "segmentation": [], "area": int((x2 - x1) * (y2 - y1)), "iscrowd": 0}
    if direction:
        a["attributes"] = {"direction": direction}
    return a


def make_synthetic_sheet(h: int, w: int, seed: int, *, n_equipment: Optional[int] = None,
                         n_pipes: Optional[int] = None, edge_objects: bool = True,
                         empty: Tuple[str, ...] = ()) -> Tuple[Dict[str, np.ndarray], List[Dict], np.ndarray]:
    """Случайный лист: (маски bool [H, W], COCO-аннотации, оригинал uint8).

    `empty` — какие маски обнулить целиком (red-team пустых масок):
    подмножество {"equipment", "connection", "bridge", "skeleton"}.
    """
    import cv2
    rng = np.random.default_rng(seed)
    eq = np.zeros((h, w), np.uint8)
    cn = np.zeros((h, w), np.uint8)
    br = np.zeros((h, w), np.uint8)
    sk = np.zeros((h, w), np.uint8)
    anns: List[Dict] = []
    area = h * w
    n_eq = n_equipment if n_equipment is not None else max(2, int(area / 60000))
    n_p = n_pipes if n_pipes is not None else max(3, int(area / 40000))
    side = max(8, min(h, w) // 25)

    def rect(m, x1, y1, x2, y2, hole=False):
        # прямоугольник включительно по (x2, y2); cv2 — точки (x, y)
        cv2.rectangle(m, (int(x1), int(y1)), (int(x2), int(y2)), 1, -1)
        if hole and x2 - x1 > 6 and y2 - y1 > 6:
            cv2.rectangle(m, (int(x1) + 3, int(y1) + 3), (int(x2) - 3, int(y2) - 3), 0, -1)

    # --- оборудование: случайные + на краях/углах листа -----------------------
    boxes = []
    for _ in range(n_eq):
        bw = int(rng.integers(side // 2, side * 2)); bh = int(rng.integers(side // 2, side * 2))
        x1 = int(rng.integers(0, max(1, w - bw))); y1 = int(rng.integers(0, max(1, h - bh)))
        boxes.append((x1, y1, min(w - 1, x1 + bw), min(h - 1, y1 + bh)))
    if edge_objects:
        s = side
        boxes += [
            (0, 0, s, s),                                   # левый верхний угол
            (w - 1 - s, h - 1 - s, w - 1, h - 1),           # правый нижний угол
            (w // 3, 0, w // 3 + s, s // 2),                # касание строки 0
            (0, h // 2, s // 2, h // 2 + s),                # касание столбца 0
            (w - 1 - s // 2, h // 3, w - 1, h // 3 + s),    # касание последнего столбца
            (w // 2, h - 1 - s // 2, w // 2 + s, h - 1),    # касание последней строки
            (w // 3 + s + 1, 0, w // 3 + 2 * s, s // 2),    # вплотную к соседу (1 px)
        ]
    for i, (x1, y1, x2, y2) in enumerate(boxes):
        rect(eq, x1, y1, x2, y2, hole=(i % 3 == 0))
        anns.append(_ann(len(anns) + 1, int(rng.integers(1, 40)), x1, y1, x2 + 1, y2 + 1))

    # --- трубы: ломаные по осям между случайными точками и краями ------------
    pts_all = []
    corners = []
    for k in range(n_p):
        x, y = int(rng.integers(0, w)), int(rng.integers(0, h))
        if edge_objects and k % 5 == 0:
            x = 0 if k % 10 == 0 else w - 1                    # труба по краю листа
        if edge_objects and k % 7 == 0:
            y = 0 if k % 14 == 0 else h - 1
        pts = [(x, y)]
        for _ in range(int(rng.integers(1, 5))):
            if rng.random() < 0.5:
                x = int(rng.integers(0, w))
            else:
                y = int(rng.integers(0, h))
            pts.append((x, y))
        for (xa, ya), (xb, yb) in zip(pts, pts[1:]):
            cv2.line(sk, (xa, ya), (xb, yb), 1, 1, lineType=cv2.LINE_8)
        corners += pts[1:-1]
        pts_all.append(pts)
    # пара диагоналей (не по осям) — ломаный 8-связный скелет
    for _ in range(max(1, n_p // 6)):
        xa, ya = int(rng.integers(0, w)), int(rng.integers(0, h))
        xb, yb = int(rng.integers(0, w)), int(rng.integers(0, h))
        cv2.line(sk, (xa, ya), (xb, yb), 1, 1, lineType=cv2.LINE_8)

    # --- стыки: на изломах и концах труб, часть на краю листа ---------------
    c = max(2, side // 6)
    for (x, y) in corners + [p[0] for p in pts_all] + [p[-1] for p in pts_all]:
        cv2.rectangle(cn, (x - c, y - c), (x + c, y + c), 1, -1)
    if edge_objects:
        for (x, y) in ((0, h // 4), (w - 1, h // 4), (w // 4, 0), (w // 4, h - 1), (0, 0), (w - 1, h - 1)):
            cv2.rectangle(cn, (x - c, y - c), (x + c, y + c), 1, -1)
            cv2.line(sk, (x, y), (min(w - 1, x + 3 * c), y), 1, 1)

    # --- мосты: крест скелета + квадрат (валидный 2+2), битые, на краю --------
    b = max(3, side // 4)
    n_br = max(2, n_p // 3)
    for k in range(n_br):
        x = int(rng.integers(b * 3, max(b * 3 + 1, w - b * 3)))
        y = int(rng.integers(b * 3, max(b * 3 + 1, h - b * 3)))
        L = 3 * b
        cv2.line(sk, (x - L, y), (x + L, y), 1, 1)
        if k % 4 != 3:                                   # 4-й — битый (3 контакта)
            cv2.line(sk, (x, y - L), (x, y + L), 1, 1)
        else:
            cv2.line(sk, (x, y - L), (x, y), 1, 1)
        cv2.rectangle(br, (x - b, y - b), (x + b, y + b), 1, -1)
    if edge_objects:
        for (x, y) in ((0, h // 2 + b * 4), (w // 2 + b * 4, 0), (w - 1, 2 * h // 3)):
            cv2.rectangle(br, (x - b, y - b), (x + b, y + b), 1, -1)
            cv2.line(sk, (max(0, x - 3 * b), y), (min(w - 1, x + 3 * b), y), 1, 1)
            cv2.line(sk, (x, max(0, y - 3 * b)), (x, min(h - 1, y + 3 * b)), 1, 1)

    # --- napravlenie: боксы на трубах (в т.ч. на краю и поверх оборудования) --
    nb = max(1, n_p // 4)
    for k in range(nb):
        pts = pts_all[k % len(pts_all)]
        (xa, ya), (xb, yb) = pts[0], pts[1]
        mx, my = (xa + xb) // 2, (ya + yb) // 2
        hb = max(3, side // 3)
        d = _DIRECTIONS[k % 4]
        anns.append(_ann(len(anns) + 1, NAPRAVLENIE_CATEGORY, mx - hb, my - hb, mx + hb, my + hb, d))
    if edge_objects:
        hb = max(3, side // 3)
        anns.append(_ann(len(anns) + 1, NAPRAVLENIE_CATEGORY, -2, h // 5, hb, h // 5 + hb, "up"))
        x1, y1, x2, y2 = boxes[0]                          # поверх оборудования в углу
        anns.append(_ann(len(anns) + 1, NAPRAVLENIE_CATEGORY, x1, y1, x2 + 1, y2 + 1, "right"))

    masks = {"equipment": eq > 0, "connection": cn > 0, "bridge": br > 0, "skeleton": sk > 0}
    for k in empty:
        masks[k] = np.zeros((h, w), bool)
    if "equipment" in empty:
        anns = [a for a in anns if a["category_id"] == NAPRAVLENIE_CATEGORY]
    original = (255 - 200 * (masks["skeleton"] | masks["equipment"])).astype(np.uint8)
    return masks, anns, original


def rasterize_graph_fixture(path: Path) -> Tuple[Dict[str, np.ndarray], List[Dict], np.ndarray]:
    """Граф-фикстура (node-link JSON) → маски его растра + COCO оборудования."""
    import cv2
    g = json.loads(Path(path).read_text(encoding="utf-8"))
    h, w = g["graph"]["image_size"]                       # [H, W]
    eq = np.zeros((h, w), np.uint8)
    cn = np.zeros((h, w), np.uint8)
    sk = np.zeros((h, w), np.uint8)
    anns: List[Dict] = []
    for n in g["nodes"]:
        bbox = n.get("bbox")
        cy, cx = (n.get("centroid") or [None, None])[:2]  # centroid — [y, x]
        if bbox:                                          # bbox — [x1, y1, x2, y2]
            x1, y1, x2, y2 = (int(v) for v in bbox)
            cv2.rectangle(eq, (x1, y1), (x2, y2), 1, -1)
            cid = int(n.get("class_id", 0))
            cat = cid + 1 if cid >= 0 else 1
            anns.append(_ann(len(anns) + 1, cat, x1, y1, x2 + 1, y2 + 1))
        elif cy is not None and n.get("type") == "connector":
            r = max(1, int(math.sqrt(max(1, int(n.get("area") or 1)))) // 2)
            cv2.rectangle(cn, (int(cx) - r, int(cy) - r), (int(cx) + r, int(cy) + r), 1, -1)
    for e in g["links"]:
        pts = [e.get("source_point")] + list(e.get("waypoints") or []) + [e.get("target_point")]
        pts = [p for p in pts if p]
        for a, b in zip(pts, pts[1:]):                    # точки — [y, x] → cv2 (x, y)
            cv2.line(sk, (int(a[1]), int(a[0])), (int(b[1]), int(b[0])), 1, 1)
    masks = {"equipment": eq > 0, "connection": cn > 0,
             "bridge": np.zeros((h, w), bool), "skeleton": sk > 0}
    original = (255 - 200 * (masks["skeleton"] | masks["equipment"])).astype(np.uint8)
    return masks, anns, original


def build_and_save(repo_root: Path, d: Path, *, verbose: bool = True,
                   node_dilation: int = 0) -> str:
    """Собрать граф как `worker/tasks/graph.py` (те же параметры) и сохранить в `d/graph`.

    Импортирует сборщик из `repo_root` — для сравнения двух рабочих копий
    вызывать в ОТДЕЛЬНЫХ процессах (см. `tools`-скрипт в отчёте роя).
    Возвращает stdout verbose-режима.
    """
    import contextlib
    import io
    import sys
    sys.path.insert(0, str(repo_root))
    from modules.graph.core.builder import GraphBuilder
    d = Path(d)
    b = GraphBuilder(min_spur_length=5, max_path_length=10000, node_dilation=node_dilation, dpi=150,
                     show_labels=False, save_stats=False, debug_isolated=False,
                     debug_contacts=False, json_format="node-link", include_paths=False,
                     verbose=verbose, debug=False)
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        r = b.build(equipment_mask_path=str(d / MASK_FILES["equipment"]),
                    connection_mask_path=str(d / MASK_FILES["connection"]),
                    bridge_mask_path=str(d / MASK_FILES["bridge"]),
                    skeleton_path=str(d / MASK_FILES["skeleton"]),
                    original_image_path=str(d / ORIGINAL_FILE),
                    coco_path=str(d / COCO_FILE), image_filename="image.png")
        b.save(result=r, output_dir=str(d / "graph"), graph_path=str(d / "graph" / "graph.json"),
               scheme_name="graph", save_visualization=False)
    return out.getvalue()
