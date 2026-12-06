"""
П. 52 плана работ: выборочный пересчёт контуров (`ann_ids`) == полный.

Решение Максима 16.10: канал 5 «соседи» всегда строится из ВСЕХ подходящих
аннотаций листа (как при полном запуске), а не только из выбранных.

Запуск задачи синхронный (`task.run`), БД и стадия — заглушки, SAM2 — детерминированная
заглушка `_predict_single` (маска = грубая маска минус соседи), поэтому контур
зависит от канала 5. Остальное (кроп, каналы, smart_snap, _build_result) — боевое.

ИЗОЛЯЦИЯ: torch/torch.nn/torch.nn.functional — заглушки через monkeypatch.setitem
(авто-восстановление), cv2/scipy — настоящие (канал 5 рисуется cv2.fillPoly).
"""

import importlib
import json
import sys
from unittest.mock import MagicMock

import pytest

np = pytest.importorskip("numpy")
cv2 = pytest.importorskip("cv2")
pytest.importorskip("scipy.ndimage")

UID = "p52-selective"
SKIP_CLASS = "skin_only"

# A (id 1) — цель; B (id 2) перекрывает A и в кроп A попадает; C (id 3) — класс из
# skip_classes, тоже перекрывает A (в соседях быть не должен ни там, ни там);
# D (id 4) — далеко; E (id 5) — сегментация-полигон, частично в кропе A.
ANNS = [
    {"id": 1, "category_id": 1, "bbox": [100, 100, 60, 40]},
    {"id": 2, "category_id": 1, "bbox": [140, 110, 50, 40]},
    {"id": 3, "category_id": 2, "bbox": [90, 95, 30, 30]},
    {"id": 4, "category_id": 1, "bbox": [300, 300, 30, 30]},
    {"id": 5, "category_id": 1, "bbox": [70, 130, 30, 30],
     "segmentation": [[70, 130, 100, 130, 100, 160, 70, 160]]},
]


@pytest.fixture
def sc(monkeypatch):
    """Свежий импорт sam2_contour под заглушкой torch (setitem → restore)."""
    _nn = MagicMock()
    _nn.Module = type("Module", (), {})
    _torch = MagicMock()
    _torch.nn = _nn
    _torch.cuda.is_available.return_value = False
    monkeypatch.setitem(sys.modules, "torch", _torch)
    monkeypatch.setitem(sys.modules, "torch.nn", _nn)
    monkeypatch.setitem(sys.modules, "torch.nn.functional", MagicMock())
    sys.modules.pop("modules.sam2_contour", None)
    mod = importlib.import_module("modules.sam2_contour")
    yield mod
    sys.modules.pop("modules.sam2_contour", None)


@pytest.fixture
def sheet(tmp_path):
    d = tmp_path / UID
    (d / "original").mkdir(parents=True)
    (d / "detection").mkdir()
    (d / "segmentation").mkdir()
    cv2.imwrite(str(d / "original" / "image.png"), np.full((400, 400, 3), 255, np.uint8))
    cv2.imwrite(str(d / "segmentation" / "pipe_mask.png"), np.zeros((400, 400), np.uint8))
    coco = {
        "categories": [{"id": 1, "name": "valve"}, {"id": 2, "name": SKIP_CLASS}],
        "annotations": ANNS,
    }
    (d / "detection" / "coco_validated.json").write_text(json.dumps(coco), encoding="utf-8")
    return tmp_path


def _run(sc, sheet, monkeypatch, ann_ids, anns=ANNS, expect="success"):
    """Синхронный запуск задачи; вернуть (канал 5 по ann_id, result_data).

    anns — аннотации листа (по умолчанию ANNS, уже записаны фикстурой sheet);
    expect — ожидаемый статус задачи."""
    if anns is not ANNS:
        coco_p = sheet / UID / "detection" / "coco_validated.json"
        coco = json.loads(coco_p.read_text(encoding="utf-8"))
        coco["annotations"] = anns
        coco_p.write_text(json.dumps(coco), encoding="utf-8")
    import app.db.session as session_mod
    import worker.tasks.contours as tc
    from app.models import Diagram

    monkeypatch.setenv("STORAGE_PATH", str(sheet))
    monkeypatch.setenv("PID_DEVICE", "cpu")

    diagram = MagicMock(project_code="thermohydraulics")
    session = MagicMock()

    def _query(model):
        q = MagicMock()
        q.filter.return_value.first.return_value = diagram if model is Diagram else None
        return q

    session.query.side_effect = _query
    monkeypatch.setattr(session_mod, "SessionLocal", MagicMock(return_value=session))

    ce_cfg = MagicMock(enabled=True, skip_classes=[SKIP_CLASS], checkpoint="x.pth",
                       snap_dp_eps=0.15, snap_threshold=0.08, snap_min_edge=0.03,
                       confidence_threshold=0.85)
    loader = MagicMock()
    loader.load.return_value = MagicMock(contour_extraction=ce_cfg)
    monkeypatch.setattr("app.services.project_loader.get_project_loader", lambda: loader)

    monkeypatch.setattr(tc, "check_deleted", lambda *a, **k: False)
    monkeypatch.setattr(tc, "start_stage", lambda *a, **k: MagicMock(id=1))
    monkeypatch.setattr(tc, "make_step_reporter", lambda _id: (lambda _s: None))
    saved = {}
    monkeypatch.setattr(tc, "_save_and_register",
                        lambda db, uid, cdir, sp, result_data, stage: saved.update(result_data))

    # Канал 5 по цели: exclude_bbox == bbox цели.
    ch5 = {}
    real_other = sc._build_other_nodes_mask

    def _rec_other(crop_shape, crop_offset, other_anns, exclude_bbox=None):
        m = real_other(crop_shape, crop_offset, other_anns, exclude_bbox=exclude_bbox)
        ch5[tuple(exclude_bbox)] = m.copy()
        return m

    monkeypatch.setattr(sc, "_build_other_nodes_mask", _rec_other)

    ext = object.__new__(sc.ContourExtractor)
    ext.snap_dp_eps, ext.snap_threshold, ext.snap_min_edge = 0.15, 0.08, 0.03
    ext.confidence_threshold = 0.85
    ext.model_v8 = None

    def _fake_sam(input_6ch):  # детерминированно: грубая маска минус соседи
        mask = ((input_6ch[:, :, 3] > 0) & (input_6ch[:, :, 5] == 0)).astype(np.uint8)
        return {"mask": mask, "confidence": 0.9}

    ext._predict_single = _fake_sam
    monkeypatch.setattr(sc, "get_contour_extractor", lambda **k: ext)

    res = tc.task_extract_contours.run(UID, ann_ids=ann_ids)
    assert res["status"] == expect, res
    by_bbox = {tuple(a["bbox"]): a["id"] for a in anns}
    return {by_bbox[k]: v for k, v in ch5.items()}, saved


def test_selective_channel5_equals_full(sc, sheet, monkeypatch):
    full_ch5, _ = _run(sc, sheet, monkeypatch, ann_ids=None)
    sel_ch5, _ = _run(sc, sheet, monkeypatch, ann_ids=[1])
    assert set(sel_ch5) == {1}
    assert full_ch5[1].any(), "стенд не проверяет соседей: канал 5 цели пуст"
    assert np.array_equal(sel_ch5[1], full_ch5[1])


def test_selective_contour_equals_full(sc, sheet, monkeypatch):
    _, full = _run(sc, sheet, monkeypatch, ann_ids=None)
    _, sel = _run(sc, sheet, monkeypatch, ann_ids=[1])
    full_node = next(n for n in full["nodes"] if n["ann_id"] == 1)
    assert [n["ann_id"] for n in sel["nodes"]] == [1]
    assert sel["nodes"][0] == full_node


def test_skip_class_never_a_neighbour(sc, sheet, monkeypatch):
    """Соседи = подходящие аннотации, как в полном запуске: класс из skip_classes
    (C, id 3, перекрывает цель) в канал 5 не попадает ни при каком запуске."""
    sel_ch5, _ = _run(sc, sheet, monkeypatch, ann_ids=[1])
    full_ch5, _ = _run(sc, sheet, monkeypatch, ann_ids=None)
    x1, y1, *_ = sc.compute_smart_crop(ANNS[0]["bbox"], 400, 400)
    # пиксель (x=92, y=97) — только C; в кроп A попадает
    for ch5 in (sel_ch5[1], full_ch5[1]):
        assert ch5[97 - y1, 92 - x1] == 0


def test_predict_batch_default_neighbours_unchanged(sc, monkeypatch):
    """Без `neighbors` соседи — как раньше: все detections, кроме текущей."""
    ext = object.__new__(sc.ContourExtractor)
    seen = []
    ext.predict = lambda **k: seen.append([a["id"] for a in k["other_anns"]]) or {}
    dets = [{"id": i, "bbox": [0, 0, 5, 5]} for i in range(3)]
    ext.predict_batch(image=np.zeros((10, 10, 3), np.uint8), detections=dets)
    assert seen == [[1, 2], [0, 2], [0, 1]]


# ------------------------------------------------- red-team (второй заход) ----

def test_redteam_sheet_without_neighbours(sc, sheet, monkeypatch):
    """Лист из одной подходящей аннотации (+ skip-класс поверх): канал 5 пуст и при
    полном, и при выборочном запуске; контур тот же."""
    anns = [dict(ANNS[0]), dict(ANNS[2])]          # A и C (skip_classes)
    full_ch5, full = _run(sc, sheet, monkeypatch, None, anns=anns)
    sel_ch5, sel = _run(sc, sheet, monkeypatch, [1], anns=anns)
    assert set(full_ch5) == set(sel_ch5) == {1}
    assert not full_ch5[1].any() and not sel_ch5[1].any()
    assert sel["nodes"] == full["nodes"]


def test_redteam_selected_annotation_deleted(sc, sheet, monkeypatch):
    """Выбранную аннотацию удалили с листа до пересчёта: задача не падает, контуров
    нет («empty»), соседей ей не ищет."""
    anns = [a for a in ANNS if a["id"] != 1]
    ch5, saved = _run(sc, sheet, monkeypatch, [1], anns=anns, expect="empty")
    assert ch5 == {}
    assert saved["nodes"] == []


def test_redteam_selected_plus_deleted(sc, sheet, monkeypatch):
    """В выборке живая (1) и удалённая (99) аннотации: живая — как в полном запуске."""
    full_ch5, full = _run(sc, sheet, monkeypatch, None)
    sel_ch5, sel = _run(sc, sheet, monkeypatch, [99, 1, 1])
    assert set(sel_ch5) == {1}
    assert np.array_equal(sel_ch5[1], full_ch5[1])
    assert sel["nodes"] == [n for n in full["nodes"] if n["ann_id"] == 1]


def test_redteam_neighbour_deleted_between_runs(sc, sheet, monkeypatch):
    """Соседа B (id 2) удалили: выборочный пересчёт цели видит лист КАК ОН ЕСТЬ —
    канал 5 = полному запуску по тому же листу без B, а не по прежнему."""
    anns = [a for a in ANNS if a["id"] != 2]
    with_b, _ = _run(sc, sheet, monkeypatch, [1])
    full_ch5, _ = _run(sc, sheet, monkeypatch, None, anns=anns)
    sel_ch5, _ = _run(sc, sheet, monkeypatch, [1], anns=anns)
    assert np.array_equal(sel_ch5[1], full_ch5[1])
    assert not np.array_equal(sel_ch5[1], with_b[1]), "стенд слабый: B не влиял на канал 5"


def test_redteam_selected_is_skip_class(sc, sheet, monkeypatch):
    """Выбрана только аннотация из skip_classes: контур не строится (как и при полном)."""
    ch5, saved = _run(sc, sheet, monkeypatch, [3], expect="empty")
    assert ch5 == {} and saved["nodes"] == []
