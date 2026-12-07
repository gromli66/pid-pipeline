# -*- coding: utf-8 -*-
"""П. 45 плана работ: модели OCR держатся загруженными в процессе.

`YOLO(...)` и Surya строились заново на каждый лист и каждый ручной вызов
(`modules/ocr/pipeline_clean.py`). Теперь — кэш на процесс; ключ YOLO-text —
путь + mtime + размер файла (веса, положенные поверх старых, перечитываются;
решение Максима 20.10, Q7), sha реально загруженного файла — в метрики стадии.
Плюс ускорение `text_filter.dedup` и `text_detect_yolo.merge_overlap` (пропуск
пар с непересекающимися рамками) — выход обязан совпасть со старым С ПОРЯДКОМ:
порядок групп задаёт номера `block_{idx}` (`ocr_graph_merge.py`).

Изоляция (канон `docs/TESTING.md §6`): cv2 / ultralytics / recognize_surya —
заглушки фикстурой через monkeypatch.setitem, свежий импорт pipeline_clean и pop
на teardown (как `tests/observability/test_ocr_errors.py`).
"""
import hashlib
import importlib
import os
import random
import sys
import types
from unittest.mock import MagicMock

import pytest

np = pytest.importorskip("numpy")


# --- заглушки -------------------------------------------------------------------

class _Counter:
    def __init__(self):
        self.yolo = []
        self.surya = 0


@pytest.fixture
def pc(monkeypatch):
    """Свежий pipeline_clean со счётчиками конструкторов YOLO и Surya."""
    cnt = _Counter()

    class _YOLO:
        def __init__(self, path):
            cnt.yolo.append(path)

    ul = types.ModuleType("ultralytics")
    ul.YOLO = _YOLO
    monkeypatch.setitem(sys.modules, "ultralytics", ul)
    monkeypatch.setitem(sys.modules, "cv2", MagicMock())

    rs = types.ModuleType("modules.ocr.recognize_surya")

    def _load():
        cnt.surya += 1
        return object()

    rs.load_surya_recognizer = _load
    rs.recognize_boxes = lambda rec, bgr, boxes, **kw: [("TAG-1", 0.9) for _ in boxes]
    monkeypatch.setitem(sys.modules, "modules.ocr.recognize_surya", rs)

    td = types.ModuleType("modules.ocr.text_detect_yolo")
    td.predict_tiled = lambda *a, **k: [[0, 0, 10, 10]]
    td.merge_overlap = lambda boxes: boxes
    monkeypatch.setitem(sys.modules, "modules.ocr.text_detect_yolo", td)
    monkeypatch.delenv("OCR_MODEL_CACHE", raising=False)

    sys.modules.pop("modules.ocr.pipeline_clean", None)
    mod = importlib.import_module("modules.ocr.pipeline_clean")
    mod.counter = cnt
    yield mod
    sys.modules.pop("modules.ocr.pipeline_clean", None)


def _files(tmp_path):
    img = tmp_path / "image.png"
    img.write_bytes(b"x")
    model = tmp_path / "best.pt"
    model.write_bytes(b"weights-v1")
    return img, model


def _run(pc, img, model, tmp_path):
    return pc.run_ocr_pipeline_clean(img, tmp_path / "out", model, device="cpu")


# --- кэш моделей ----------------------------------------------------------------

def test_yolo_text_built_once_per_process(pc, tmp_path):
    img, model = _files(tmp_path)
    r1 = _run(pc, img, model, tmp_path)
    r2 = _run(pc, img, model, tmp_path)
    assert len(pc.counter.yolo) == 1
    assert r1["target"] == r2["target"]


def test_surya_built_once_per_process(pc, tmp_path):
    img, model = _files(tmp_path)
    _run(pc, img, model, tmp_path)
    _run(pc, img, model, tmp_path)
    assert pc.counter.surya == 1


def test_manual_path_uses_cache(pc, tmp_path, monkeypatch):
    """`task_recognize_boxes` дважды (и после авто-OCR) — одна загрузка Surya."""
    pytest.importorskip("celery")
    uid = "e1c0a5aa-1111-2222-3333-444455556666"
    (tmp_path / uid / "original").mkdir(parents=True)
    (tmp_path / uid / "original" / "image.png").write_bytes(b"x")
    monkeypatch.setenv("STORAGE_PATH", str(tmp_path))
    import worker.tasks.ocr as task_module
    import worker.utils.device as dev
    monkeypatch.setattr(dev, "resolve_device", lambda: "cpu")
    monkeypatch.setattr(dev, "apply_torch_device_env", lambda: "cpu")
    # п. 20: ручной путь читает флаг проекта листа; проекта нет -> флаг выкл
    monkeypatch.setattr(task_module, "_diagram_project_code", lambda uid: None)

    img, model = _files(tmp_path)
    _run(pc, img, model, tmp_path)
    out1 = task_module.task_recognize_boxes.run(uid, [[0, 0, 10, 10]])
    out2 = task_module.task_recognize_boxes.run(uid, [{"bbox": [0, 0, 10, 10]}])
    assert out1 == out2 and out1[0]["text"] == "TAG-1"
    assert pc.counter.surya == 1


def test_cache_key_has_mtime_or_sha(pc, tmp_path):
    """Веса подменены поверх по тому же пути → модель перечитана."""
    img, model = _files(tmp_path)
    _run(pc, img, model, tmp_path)
    sha1 = pc.loaded_model_info()["yolo_text"]["sha256"]
    st = model.stat()
    model.write_bytes(b"weights-v2")
    os.utime(model, ns=(st.st_atime_ns, st.st_mtime_ns + 10**9))
    _run(pc, img, model, tmp_path)
    assert len(pc.counter.yolo) == 2
    sha2 = pc.loaded_model_info()["yolo_text"]["sha256"]
    assert sha2 != sha1
    assert sha2 == hashlib.sha256(b"weights-v2").hexdigest()


def test_loaded_model_sha_recorded(pc, tmp_path):
    img, model = _files(tmp_path)
    _run(pc, img, model, tmp_path)
    info = pc.loaded_model_info()
    assert info["yolo_text"]["sha256"] == hashlib.sha256(b"weights-v1").hexdigest()
    assert info["yolo_text"]["path"] == str(model.resolve())
    assert "surya" in info


def test_cache_off_switch_rebuilds(pc, tmp_path, monkeypatch):
    """Выключатель отката OCR_MODEL_CACHE=0 — прежнее поведение: сборка на каждый вызов."""
    monkeypatch.setenv("OCR_MODEL_CACHE", "0")
    img, model = _files(tmp_path)
    _run(pc, img, model, tmp_path)
    _run(pc, img, model, tmp_path)
    assert len(pc.counter.yolo) == 2
    assert pc.counter.surya == 2


# --- dedup / merge_overlap: побайтно старое, с порядком -------------------------

def _old_dedup(items, iou_thr=0.5, ioa_thr=0.6):
    """Копия text_filter.dedup до п. 45 (эталон)."""
    from modules.ocr.text_filter import _iou_ioa, _norm
    n = len(items)
    drop = [False] * n
    order = sorted(range(n), key=lambda i: -(items[i].get("conf", 0)))
    for ii in range(n):
        i = order[ii]
        if drop[i]:
            continue
        a = items[i]["bbox"]
        for jj in range(ii + 1, n):
            j = order[jj]
            if drop[j]:
                continue
            b = items[j]["bbox"]
            iou, ioa = _iou_ioa(a, b)
            ti, tj = _norm(items[i].get("text")), _norm(items[j].get("text"))
            text_dup = ti and tj and (ti == tj or ti in tj or tj in ti)
            if ioa >= ioa_thr or iou >= iou_thr or (text_dup and ioa > 0.2):
                drop[j] = True
    kept = [items[i] for i in range(n) if not drop[i]]
    dropped = [(items[i], "duplicate") for i in range(n) if drop[i]]
    return kept, dropped


def _old_merge_overlap(boxes, iou_thr=0.25, ios_thr=0.6):
    """Копия text_detect_yolo.merge_overlap до п. 45 (эталон)."""
    n = len(boxes)
    if n == 0:
        return []
    par = list(range(n))

    def f(i):
        while par[i] != i:
            par[i] = par[par[i]]
            i = par[i]
        return i

    for i in range(n):
        a = boxes[i]
        aa = (a[2] - a[0]) * (a[3] - a[1])
        for j in range(i + 1, n):
            b = boxes[j]
            ab = (b[2] - b[0]) * (b[3] - b[1])
            x0, y0 = max(a[0], b[0]), max(a[1], b[1])
            x1, y1 = min(a[2], b[2]), min(a[3], b[3])
            inter = max(0, x1 - x0) * max(0, y1 - y0)
            if inter <= 0:
                continue
            uni = aa + ab - inter
            ios = inter / max(1.0, min(aa, ab))
            if inter / max(1.0, uni) >= iou_thr or ios >= ios_thr:
                par[f(i)] = f(j)
    g = {}
    for i in range(n):
        g.setdefault(f(i), []).append(i)
    out = []
    for idx in g.values():
        out.append([min(boxes[i][0] for i in idx), min(boxes[i][1] for i in idx),
                    max(boxes[i][2] for i in idx), max(boxes[i][3] for i in idx)])
    return out


def _rand_boxes(rng, n, span, kind):
    out = []
    for _ in range(n):
        x0 = rng.randint(0, span)
        y0 = rng.randint(0, span)
        w = rng.choice([0, 1, 2, 5, 10, 20, 40, 80])
        h = rng.choice([0, 1, 2, 5, 10, 20])
        if rng.random() < 0.05:            # вырожденная / вывернутая рамка
            w = -w
        b = [x0, y0, x0 + w, y0 + h]
        if kind == "float32":
            b = [np.float32(v + rng.random()) for v in b]
        elif kind == "float":
            b = [v + rng.random() for v in b]
        out.append(b)
    # касание ребром (inter == 0) и копии
    for _ in range(n // 10):
        a = rng.choice(out)
        out.append([a[2], a[1], a[2] + 7, a[3]])
        out.append(list(a))
    rng.shuffle(out)
    return out


@pytest.mark.parametrize("seed", range(30))
@pytest.mark.parametrize("kind", ["int", "float", "float32"])
def test_dedup_skip_disjoint_equal(seed, kind):
    from modules.ocr.text_filter import dedup
    rng = random.Random(seed)
    texts = ["PT-101", "pt 101", "PT-10", "LV-2", "", None, "A", "Ø25", "TE 5"]
    boxes = _rand_boxes(rng, rng.randint(0, 150), rng.choice([50, 300, 2000]), kind)
    items = [{"bbox": b, "text": rng.choice(texts),
              "conf": rng.choice([0.5, 0.9, 0.9, round(rng.random(), 3)])}
             for b in boxes]
    assert dedup(items) == _old_dedup(items)
    for thr in [(0.0, 0.6), (0.5, 0.0), (0.3, 0.3)]:
        assert dedup(items, *thr) == _old_dedup(items, *thr)


@pytest.mark.parametrize("seed", range(30))
@pytest.mark.parametrize("kind", ["int", "float", "float32"])
def test_merge_overlap_ordered_equal(seed, kind):
    from modules.ocr.text_detect_yolo import merge_overlap
    rng = random.Random(1000 + seed)
    boxes = _rand_boxes(rng, rng.randint(0, 200), rng.choice([50, 300, 2000]), kind)
    new = merge_overlap(boxes)
    old = _old_merge_overlap(boxes)
    assert new == old          # с порядком: порядок групп = номера block_{idx}
    assert [type(v) for b in new for v in b] == [type(v) for b in old for v in b]


@pytest.mark.skipif(sys.platform == "win32", reason="на win32 подмену «тот же размер + mtime» не видно: st_ctime на NTFS — время создания, inode при записи на месте прежний; сервер и воркер — Linux (сводка роя 07.12)")
def test_red_team_cp_p_same_size_same_mtime_reloads(pc, tmp_path):
    """Red-team П45: веса подменены `cp -p`-ом/rsync — размер и mtime прежние → всё равно перечитать."""
    img, model = _files(tmp_path)
    _run(pc, img, model, tmp_path)
    st = model.stat()
    model.write_bytes(b"weights-v9")  # тот же размер
    os.utime(model, ns=(st.st_atime_ns, st.st_mtime_ns))  # mtime восстановлен
    _run(pc, img, model, tmp_path)
    assert len(pc.counter.yolo) == 2
    assert pc.loaded_model_info()["yolo_text"]["sha256"] == hashlib.sha256(b"weights-v9").hexdigest()
