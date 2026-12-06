# -*- coding: utf-8 -*-
"""Маска аппаратов в окне аннотации — побайтно как прежняя во весь лист (п. 40 плана работ).

Два пути, и они НЕ сводятся (у них разные правила):
- Celery `worker/tasks/segmentation.py::generate_node_mask` — PIL, плоский
  полигон, RLE, перехват ошибок с откатом на bbox;
- API `app/api/validation.py::_generate_node_mask_from_coco` — PIL, только
  список полигонов, ошибки уходят наверх (500).

Эталон каждого — прежний код, переписанный сюда дословно (на af96721 / 06e1e74):
маска во весь лист на каждую аннотацию + `np.maximum` по листу.

⚠ Главная ловушка (аудит скорости 3:п.1): PIL не инвариантен к сдвигу при
дробных координатах — рисовать в кропе со сдвигом нельзя. `test_shifted_crop_
would_differ` держит доказательство, что выборка этот случай ловит.
"""
import json
import math
import random

import numpy as np
import pytest
from PIL import Image, ImageDraw

import worker.tasks.segmentation as seg_mod
from app.api import validation as val_mod


# --------------------------------------------------------------------------
# Эталоны: прежний код дословно
# --------------------------------------------------------------------------

def _old_celery(coco: dict, height: int, width: int) -> np.ndarray:
    """Прежний `generate_node_mask` (тело цикла — `_process_annotation`, он не менялся)."""
    categories = {cat["id"]: cat["name"] for cat in coco.get("categories", [])}
    excluded_ids = {
        cid for cid, name in categories.items()
        if name.lower() in {"truba", "annotation", "napravlenie"}
    }
    mask = np.zeros((height, width), dtype=np.uint8)
    for ann in coco.get("annotations", []):
        if ann.get("category_id") in excluded_ids:
            continue
        mask = np.maximum(mask, seg_mod._process_annotation(ann, height, width))
    return mask * 255


def _old_api(coco_data: dict, height: int, width: int) -> np.ndarray:
    """Прежний `_generate_node_mask_from_coco` дословно."""
    categories = {cat["id"]: cat["name"] for cat in coco_data.get("categories", [])}
    excluded_names = {"truba", "annotation", "napravlenie"}
    excluded_ids = {
        cat_id for cat_id, cat_name in categories.items()
        if cat_name.lower() in excluded_names
    }
    mask = np.zeros((height, width), dtype=np.uint8)
    for ann in coco_data.get("annotations", []):
        cat_id = ann.get("category_id")
        if cat_id in excluded_ids:
            continue
        ann_mask = np.zeros((height, width), dtype=np.uint8)
        seg = ann.get("segmentation")
        if seg and isinstance(seg, list):
            pil_mask = Image.new("L", (width, height), 0)
            draw = ImageDraw.Draw(pil_mask)
            for polygon in seg:
                if len(polygon) >= 6:
                    coords = [(polygon[i], polygon[i + 1]) for i in range(0, len(polygon), 2)]
                    draw.polygon(coords, outline=1, fill=1)
            ann_mask = np.array(pil_mask, dtype=np.uint8)
        if ann_mask.max() == 0 and "bbox" in ann and ann["bbox"]:
            x, y, w, h = [int(v) for v in ann["bbox"]]
            x2 = min(x + w, width)
            y2 = min(y + h, height)
            x = max(0, x)
            y = max(0, y)
            ann_mask[y:y2, x:x2] = 1
        mask = np.maximum(mask, ann_mask)
    return mask * 255


# --------------------------------------------------------------------------
# Синтетический COCO
# --------------------------------------------------------------------------

H, W = 157, 211  # нечётные, не кратные ничему — края листа проверяются честно

CATEGORIES = [
    {"id": 1, "name": "valve"},
    {"id": 2, "name": "truba"},
    {"id": 3, "name": "annotation"},
    {"id": 4, "name": "napravlenie"},
    {"id": 5, "name": "background"},
    {"id": 6, "name": "Pump"},
]


def _rand_coord(rng, hi):
    kind = rng.random()
    if kind < 0.15:
        return rng.uniform(-30, 0)              # за левым/верхним краем
    if kind < 0.30:
        return rng.uniform(hi - 1, hi + 30)     # за правым/нижним краем
    if kind < 0.45:
        return float(rng.randint(0, hi))        # целые
    if kind < 0.55:
        return rng.randint(0, hi) + 0.5         # ровно половина — округление PIL
    return rng.uniform(0, hi)


def _rand_polygon(rng):
    n = rng.randint(3, 8)
    if rng.random() < 0.1:                      # вырожденный: все точки в одной
        x, y = _rand_coord(rng, W), _rand_coord(rng, H)
        return [v for _ in range(n) for v in (x, y)]
    if rng.random() < 0.1:                      # на одной прямой
        x0, y0 = _rand_coord(rng, W), _rand_coord(rng, H)
        dx, dy = rng.uniform(-5, 5), rng.uniform(-5, 5)
        return [v for i in range(n) for v in (x0 + i * dx, y0 + i * dy)]
    cx, cy = _rand_coord(rng, W), _rand_coord(rng, H)
    r = rng.uniform(0.3, 25)
    pts = []
    for _ in range(n):
        a = rng.uniform(0, 2 * math.pi)
        pts += [cx + r * math.cos(a) * rng.random(), cy + r * math.sin(a) * rng.random()]
    return pts


def _rand_bbox(rng):
    kind = rng.random()
    if kind < 0.1:
        return [rng.uniform(-80, -20), rng.uniform(0, H), rng.uniform(1, 10), rng.uniform(1, 10)]  # срез с отриц. концом
    if kind < 0.2:
        return [rng.uniform(0, W), rng.uniform(0, H), 0, rng.uniform(0, 5)]  # нулевая ширина
    return [rng.uniform(-10, W), rng.uniform(-10, H), rng.uniform(0.2, 40), rng.uniform(0.2, 40)]


def _rand_ann(rng, i, *, celery: bool):
    ann = {"id": i, "category_id": rng.choice(CATEGORIES)["id"]}
    if rng.random() < 0.85:
        ann["bbox"] = _rand_bbox(rng)
    kind = rng.random()
    if kind < 0.35:
        pass                                    # только bbox (так в корпусе почти всё)
    elif kind < 0.45:
        ann["segmentation"] = []
    elif kind < 0.50:
        ann["segmentation"] = [[1.0, 2.0, 3.0]]  # короче 3 точек
    elif kind < 0.55 and celery:
        ann["segmentation"] = _rand_polygon(rng)  # плоский полигон
    else:
        ann["segmentation"] = [_rand_polygon(rng) for _ in range(rng.randint(1, 3))]
    return ann


def _coco(rng, n, *, celery):
    return {
        "images": [{"id": 1, "width": W, "height": H}],
        "categories": CATEGORIES,
        "annotations": [_rand_ann(rng, i, celery=celery) for i in range(n)],
    }


def _new_celery(coco, tmp_path, height=H, width=W):
    path = tmp_path / "coco.json"
    path.write_text(json.dumps(coco), encoding="utf-8")
    return seg_mod.generate_node_mask(path, height, width)


# --------------------------------------------------------------------------
# Celery
# --------------------------------------------------------------------------

@pytest.mark.parametrize("seed", range(12))
def test_celery_crop_equals_full(seed, tmp_path):
    rng = random.Random(seed)
    coco = _coco(rng, 60, celery=True)
    old = _old_celery(coco, H, W)
    new = _new_celery(coco, tmp_path)
    assert new.dtype == old.dtype and new.shape == old.shape
    assert np.array_equal(new, old)


def test_celery_edge_cases_equal_full(tmp_path):
    """Редкие ветки: RLE, битые полигоны, NaN, огромные координаты, кривой bbox."""
    rle = {"size": [H, W], "counts": [500, 40, 200, 60, H * W - 800]}
    anns = [
        {"id": 1, "category_id": 1, "segmentation": rle, "bbox": [1, 1, 3, 3]},
        {"id": 2, "category_id": 1, "segmentation": [[1, 2, 3, 4, 5]], "bbox": [5, 5, 5, 5]},           # нечётная длина
        {"id": 3, "category_id": 1, "segmentation": [[1, 2, 30, 4, 5, 50], 7], "bbox": [9, 9, 5, 5]},   # мусор в списке
        {"id": 4, "category_id": 1, "segmentation": [[float("nan"), 2, 30, 4, 5, 50]], "bbox": [20, 20, 4, 4]},
        {"id": 5, "category_id": 1, "segmentation": [[1e9, 2, 30, 4, 5, 50]], "bbox": [30, 30, 4, 4]},
        {"id": 6, "category_id": 1, "segmentation": [["a", "b", "c", "d", "e", "f"]], "bbox": [40, 40, 4, 4]},
        {"id": 7, "category_id": 1, "bbox": [1, 2, 3]},                                                # кривой bbox
        {"id": 8, "category_id": 1, "bbox": None},
        {"id": 9, "category_id": 1, "segmentation": {"foo": 1}, "bbox": [50, 50, 7, 7]},
        {"id": 10, "category_id": 1, "segmentation": [{"x": 1}], "bbox": [60, 60, 7, 7]},
        {"id": 11, "category_id": 1, "segmentation": [[-50, -50, -40, -50, -45, -40]], "bbox": [70, 70, 3, 3]},  # вне листа
        {"id": 12, "category_id": 1, "segmentation": [[True, 2, 30, 4, 5, 50]]},
        {"id": 13, "category_id": 1, "segmentation": [(10.5, 10.5, 40.5, 12.5, 20.5, 33.5)]},          # кортеж
    ]
    coco = {"categories": CATEGORIES, "annotations": anns}
    assert np.array_equal(_new_celery(coco, tmp_path), _old_celery(coco, H, W))


def test_celery_does_not_build_full_mask_per_bbox(tmp_path, monkeypatch):
    """Корпус — почти одни bbox (4 732 из 4 745): на них полнокадровых масок нет вовсе."""
    calls = {"n": 0}
    real = seg_mod._process_annotation

    def spy(*a, **k):
        calls["n"] += 1
        return real(*a, **k)

    monkeypatch.setattr(seg_mod, "_process_annotation", spy)
    rng = random.Random(7)
    coco = {"categories": CATEGORIES,
            "annotations": [{"id": i, "category_id": 1, "bbox": _rand_bbox(rng)} for i in range(50)]
                           + [{"id": 99, "category_id": 6, "segmentation": [_rand_polygon(rng)], "bbox": [1, 1, 2, 2]}]}
    _new_celery(coco, tmp_path)
    assert calls["n"] == 0


# --------------------------------------------------------------------------
# API
# --------------------------------------------------------------------------

@pytest.mark.parametrize("seed", range(12))
def test_api_crop_equals_full(seed):
    rng = random.Random(1000 + seed)
    coco = _coco(rng, 60, celery=False)
    old = _old_api(coco, H, W)
    new = val_mod._generate_node_mask_from_coco(coco, H, W)
    assert new.dtype == old.dtype and new.shape == old.shape
    assert np.array_equal(new, old)


#: Лист «реального» размера: на координатах в тысячи вычитание сдвига в float
#: даёт хвосты, на которых PIL и округляет иначе (аудит: 28 из 3 000).
BIG_H, BIG_W = 2300, 3100


def _polygons_3000(seed=3000):
    """Как в аудите (b1b.py): вокруг центров в тысячах, дробные, радиус до 30 px."""
    rng = random.Random(seed)
    out = []
    for _ in range(3000):
        cx, cy = rng.uniform(-20, BIG_W + 20), rng.uniform(-20, BIG_H + 20)
        r = rng.uniform(0.5, 30)
        pts = []
        for _ in range(rng.choice([3, 4, 6, 9])):
            a = rng.random() * 6.283
            pts += [cx + r * math.cos(a) + rng.random(), cy + r * math.sin(a) + rng.random()]
        out.append(pts)
    return out


def test_api_absolute_coords_equals_full():
    """3 000 случайных дробных полигонов на листе в тысячи пикселей — маска та же."""
    polys = _polygons_3000()
    for chunk in range(0, 3000, 1000):
        coco = {"categories": CATEGORIES, "annotations": [
            {"id": i, "category_id": 1, "segmentation": [p], "bbox": [p[0], p[1], 3, 3]}
            for i, p in enumerate(polys[chunk:chunk + 1000])
        ]}
        new = val_mod._generate_node_mask_from_coco(coco, BIG_H, BIG_W)
        assert np.array_equal(new, _old_api_fast_reference(coco, BIG_H, BIG_W))
    # Прямая сверка с дословным старым кодом — на части (он O(N·H·W), медленный).
    coco = {"categories": CATEGORIES, "annotations": [
        {"id": i, "category_id": 1, "segmentation": [p]} for i, p in enumerate(polys[:40])
    ]}
    assert np.array_equal(val_mod._generate_node_mask_from_coco(coco, BIG_H, BIG_W),
                          _old_api(coco, BIG_H, BIG_W))


def _old_api_fast_reference(coco, height, width):
    """Старый расчёт по каждой аннотации, но маска аннотации — на холсте до её
    правого-нижнего угла (полигон целиком внутри — PIL рисует то же, что на
    листе: начало координат не сдвигается). Нужен, чтобы сверить 3 000
    полигонов за секунды, а не за минуты."""
    mask = np.zeros((height, width), dtype=np.uint8)
    for ann in coco["annotations"]:
        (p,) = ann["segmentation"]
        xs, ys = p[0::2], p[1::2]
        cw = min(width, math.ceil(max(xs)) + 3)
        ch = min(height, math.ceil(max(ys)) + 3)
        drawn = False
        if cw > 0 and ch > 0:
            img = Image.new("L", (cw, ch), 0)
            ImageDraw.Draw(img).polygon([(p[i], p[i + 1]) for i in range(0, len(p), 2)], outline=1, fill=1)
            a = np.array(img, dtype=np.uint8)
            if a.any():
                region = mask[:ch, :cw]
                np.maximum(region, a, out=region)
                drawn = True
        if not drawn:
            x, y, w, h = [int(v) for v in ann["bbox"]]
            x2, y2 = min(x + w, width), min(y + h, height)
            mask[max(0, y):y2, max(0, x):x2] = 1
    return mask * 255


def test_shifted_crop_would_differ():
    """Выборка ловит ловушку PIL: рисование в кропе со сдвигом расходится с рисованием на листе."""
    differ = 0
    for p in _polygons_3000():
        xs, ys = p[0::2], p[1::2]
        x0, y0 = max(0, math.floor(min(xs)) - 2), max(0, math.floor(min(ys)) - 2)
        x1, y1 = min(BIG_W, math.ceil(max(xs)) + 3), min(BIG_H, math.ceil(max(ys)) + 3)
        if x0 >= x1 or y0 >= y1:
            continue
        full = Image.new("L", (x1, y1), 0)   # от начала листа — координаты абсолютные
        ImageDraw.Draw(full).polygon([(p[i], p[i + 1]) for i in range(0, len(p), 2)], outline=1, fill=1)
        crop = Image.new("L", (x1 - x0, y1 - y0), 0)
        ImageDraw.Draw(crop).polygon([(p[i] - x0, p[i + 1] - y0) for i in range(0, len(p), 2)], outline=1, fill=1)
        if not np.array_equal(np.array(full)[y0:y1, x0:x1], np.array(crop)):
            differ += 1
            if differ >= 3:
                break
    assert differ > 0, "выборка не ловит неинвариантность PIL к сдвигу — тест равенства слаб"


def test_empty_polygon_bbox_per_annotation():
    """Пустой рисунок у одной аннотации даёт её bbox, даже если соседняя что-то нарисовала."""
    coco = {"categories": CATEGORIES, "annotations": [
        {"id": 1, "category_id": 1, "segmentation": [[10, 10, 40, 10, 25, 30]], "bbox": [100, 100, 20, 20]},
        {"id": 2, "category_id": 1, "segmentation": [[-50, -50, -40, -50, -45, -40]], "bbox": [60, 60, 5, 7]},
        {"id": 3, "category_id": 1, "segmentation": [], "bbox": [150, 20, 6, 6]},
    ]}
    new = val_mod._generate_node_mask_from_coco(coco, H, W)
    assert np.array_equal(new, _old_api(coco, H, W))
    assert new[100:120, 100:120].max() == 0          # у первой нарисован полигон — bbox не нужен
    assert new[60:67, 60:65].min() == 255             # у второй рисунок пуст — её bbox
    assert new[20:26, 150:156].min() == 255


def test_api_errors_propagate_as_before():
    """Битый полигон в API — исключение, как раньше (клиент получает 500), а не тихий bbox."""
    for seg in ([[1, 2, 3, 4, 5, 6, 7]], [5]):
        coco = {"categories": CATEGORIES, "annotations": [{"id": 1, "category_id": 1, "segmentation": seg}]}
        with pytest.raises(Exception) as old_exc:
            _old_api(coco, H, W)
        with pytest.raises(type(old_exc.value)):
            val_mod._generate_node_mask_from_coco(coco, H, W)


def test_api_nonfinite_coords_equal_full():
    coco = {"categories": CATEGORIES, "annotations": [
        {"id": 1, "category_id": 1, "segmentation": [[1e9, 2, 30, 4, 5, 50]], "bbox": [3, 3, 3, 3]},
        {"id": 2, "category_id": 1, "segmentation": [[True, 2, 30, 4, 5, 50]]},
    ]}
    assert np.array_equal(val_mod._generate_node_mask_from_coco(coco, H, W), _old_api(coco, H, W))


# --------------------------------------------------------------------------
# Размеры листа без декодирования оригинала (1б)
# --------------------------------------------------------------------------

def test_size_without_full_imread(tmp_path, monkeypatch):
    import cv2

    path = tmp_path / "image.png"
    Image.new("RGB", (W, H), (255, 255, 255)).save(path)
    expected = cv2.imread(str(path)).shape[:2]

    def no_imread(*_a, **_k):
        raise AssertionError("оригинал декодирован целиком ради размеров")

    monkeypatch.setattr(val_mod.cv2, "imread", no_imread)
    assert val_mod._image_size_hw(path) == expected


def test_size_exif_rotated_falls_back_to_imread(tmp_path):
    """JPEG с поворотом по EXIF: cv2.imread поворачивает, заголовок PIL — нет. Ответ — как у cv2."""
    import cv2

    path = tmp_path / "image.jpg"
    exif = Image.Exif()
    exif[0x0112] = 6
    Image.new("RGB", (W, H), (200, 10, 10)).save(path, exif=exif.tobytes())
    assert val_mod._image_size_hw(path) == cv2.imread(str(path)).shape[:2]


def test_size_unreadable_is_none(tmp_path):
    path = tmp_path / "image.png"
    path.write_bytes(b"not an image")
    assert val_mod._image_size_hw(path) is None
