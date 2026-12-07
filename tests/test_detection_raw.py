# -*- coding: utf-8 -*-
"""Сырьё детекции, фильтр после слияния и «плотный лист» (п. 1, 3, 4 плана работ).

Весов в облаке нет — головы ансамбля подменены `_FakeHead`: у каждой головы
своя таблица «голосов» (класс, бокс, уверенность), а порог режется так же, как
режет `conf_thres` ultralytics — строго `>` (`ultralytics/utils/nms.py`; SAHI
поверх не фильтрует). Так прогон при 0.05 + фильтр `> порога головы`
сравнивается с прогоном при боевом пороге — ровно то, на чём держится
утверждение «боевой выход побайтно прежний».

Что заперто:
  * флаг выкл (нет `raw_confidence`, `filter_after_merge: false`) — головы
    гоняются при боевом пороге, `last_raw` = None, выход тот же;
  * сырьё вкл — `yolo_predicted.txt` и разметка в CVAT те же байты, рядом
    `detection/yolo_raw.json` (голоса голов, слитый прогон при 0.05, sha весов,
    финальный выход с уверенностью), в метриках этапа — плотный лист;
  * фильтр после WBF вкл — слабые голоса участвуют в слиянии;
  * red-team: пустые предсказания, неизвестный класс, ось bbox [x1, y1, x2, y2]
    на НЕквадратном листе, устаревший `yolo_raw.json` после выключения флага,
    читатели `yolo_predicted.txt`, таблица отката.
"""
from __future__ import annotations

import hashlib
import io
import json
import os
import sys
import uuid
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

np = pytest.importorskip("numpy")
pytest.importorskip("ensemble_boxes")

from modules.yolo_detector import ensemble as ens_mod  # noqa: E402
from modules.yolo_detector import raw as raw_mod  # noqa: E402
from modules.yolo_detector.config import CLASS_NAMES  # noqa: E402
from modules.yolo_detector.detector import detections_to_yolo  # noqa: E402

_CONFIGS = Path(__file__).resolve().parents[1] / "configs" / "projects"
W, H = 400, 200  # НЕквадратный лист: перепутанная ось видна сразу


def _vote(cls, x1, y1, x2, y2, conf):
    """Голос головы в пикселях листа W×H (x — столбец, y — строка)."""
    return {"cls": cls, "xyxy": (x1, y1, x2, y2), "conf": conf}


# Голоса по tile_size. Боевой порог 0.5; 0.5 ровно — НЕ проходит (`>`).
VOTES = {
    640: [
        _vote(3, 10, 20, 50, 60, 0.92),
        _vote(3, 200, 100, 240, 140, 0.30),     # слабый — только в сырьё
        _vote(37, 300, 10, 340, 40, 0.88),      # уйдёт в 40 переиндексацией
        _vote(5, 100, 150, 120, 170, 0.50),     # ровно порог — отсекается
        _vote(9, 350, 150, 390, 190, 0.07),
    ],
    1280: [
        _vote(3, 12, 22, 52, 62, 0.90),
        _vote(3, 202, 102, 242, 142, 0.20),
        _vote(37, 302, 12, 342, 42, 0.80),
        _vote(11, 60, 120, 90, 160, 0.06),
    ],
    2048: [
        _vote(3, 11, 21, 51, 61, 0.40),         # ниже 0.5: до WBF его не было
        _vote(37, 301, 11, 341, 41, 0.85),
        _vote(20, 150, 30, 190, 70, 0.04),      # ниже даже сырого порога
    ],
}


class _FakeHead:
    """Подмена NodeDetector: голоса своей таблицы, порог — строго `>`."""

    calls: list = []

    def __init__(self, weights, confidence, sahi_slice_size, **kw):
        self.weights = weights
        self.confidence = confidence
        self.tile = sahi_slice_size
        self.class_names = kw.get("class_names") or CLASS_NAMES
        # Голова не режет лист SAHI: ансамбль (П46, общий PIL-образ кадра)
        # отдаёт ей ndarray, как прежде.
        self.use_sahi = False
        self.apply_preprocessing = False
        _FakeHead.calls.append((self.tile, confidence))

    def detect(self, img, return_absolute=False, apply_reverse_mapping=False):
        h, w = img.shape[:2]
        out = []
        for v in VOTES_ACTIVE.get(self.tile, []):
            if not v["conf"] > self.confidence:
                continue
            x1, y1, x2, y2 = v["xyxy"]
            out.append({
                "class_id": v["cls"],
                "class_name": self.class_names.get(v["cls"], f"class_{v['cls']}"),
                "x_center": (x1 + x2) / 2 / w,
                "y_center": (y1 + y2) / 2 / h,
                "width": (x2 - x1) / w,
                "height": (y2 - y1) / h,
                "confidence": v["conf"],
                "bbox": [x1, y1, x2, y2],
            })
        return out


VOTES_ACTIVE: dict = dict(VOTES)


@pytest.fixture(autouse=True)
def fake_heads(monkeypatch):
    global VOTES_ACTIVE
    VOTES_ACTIVE = dict(VOTES)
    _FakeHead.calls = []
    monkeypatch.setattr(ens_mod, "NodeDetector", _FakeHead)
    yield


IMG = np.zeros((H, W, 3), dtype=np.uint8)
MODELS = [
    {"weights": f"w{t}.pt", "tile_size": t, "weight": 1.0,
     "confidence": 0.5, "sahi_overlap": 0.25}
    for t in (640, 1280, 2048)
]


def _ens(**kw):
    return ens_mod.EnsembleDetector(
        models=[dict(m) for m in MODELS], merge_strategy=kw.pop("merge", "wbf"),
        confidence_threshold=0.5, device="cpu", **kw,
    )


def _run(det, per_model=False):
    return det.detect(IMG, apply_grayscale=False, apply_reverse_mapping=True,
                      return_per_model=per_model)


def _dump(dets):
    return json.dumps(dets, sort_keys=True)


# ── ансамбль: флаг выкл = старое ─────────────────────────────────────────────

def test_off_heads_run_at_production_threshold():
    det = _ens()
    _run(det)
    assert sorted(_FakeHead.calls) == [(640, 0.5), (1280, 0.5), (2048, 0.5)]
    assert det.last_raw is None


@pytest.mark.parametrize("merge", ["wbf", "nms", "soft_nms"])
def test_raw_on_production_output_is_byte_identical(merge):
    off_merged, off_per = _run(_ens(merge=merge), per_model=True)
    _FakeHead.calls = []
    on = _ens(merge=merge, raw_confidence=0.05)
    on_merged, on_per = _run(on, per_model=True)

    assert sorted(_FakeHead.calls) == [(640, 0.05), (1280, 0.05), (2048, 0.05)]
    assert _dump(on_merged) == _dump(off_merged)
    assert _dump(on_per) == _dump(off_per)
    assert detections_to_yolo(on_merged) == detections_to_yolo(off_merged)
    assert on.last_raw is not None


def test_raw_on_adaptive_wbf_byte_identical():
    pcw = {3: {"tile640": 3.0, "tile1280": 0.5, "tile2048": 0.1}}
    off = _run(_ens(per_class_weights=pcw))
    on = _run(_ens(per_class_weights=pcw, raw_confidence=0.05))
    assert _dump(on) == _dump(off)


def test_exact_threshold_vote_is_cut_in_both_paths():
    """0.50 ровно не проходит ни боевой путь (ultralytics `>`), ни реконструкцию."""
    det = _ens(raw_confidence=0.05)
    merged = _run(det)
    assert not any(d["class_id"] == 5 for d in merged)
    heads = {h["label"]: h for h in det.last_raw["heads"]}
    assert any(d["class_id"] == 5 for d in heads["tile640"]["detections"])


def test_raw_not_lower_than_production_is_old_path():
    det = _ens(raw_confidence=0.5)
    _run(det)
    assert sorted(_FakeHead.calls) == [(640, 0.5), (1280, 0.5), (2048, 0.5)]
    assert det.last_raw is None


# ── сырьё: содержимое ───────────────────────────────────────────────────────

def test_raw_heads_keep_weak_votes_and_merged_at_raw_threshold():
    det = _ens(raw_confidence=0.05)
    _run(det)
    raw = det.last_raw
    assert raw["confidence"] == 0.05
    assert raw["image_wh"] == [W, H]
    confs = sorted(d["confidence"] for h in raw["heads"] for d in h["detections"])
    assert 0.06 in confs and 0.07 in confs and 0.04 not in confs
    assert all(d["confidence"] >= 0.05 for d in raw["merged"])
    # слабый кластер класса 3 (0.30/0.20) в слитом сырье есть, в боевом нет
    assert any(d["class_id"] == 3 and d["confidence"] < 0.5 for d in raw["merged"])


def test_raw_merged_reindexed_heads_in_model_numbering():
    det = _ens(raw_confidence=0.05)
    _run(det)
    raw = det.last_raw
    assert {d["class_id"] for d in raw["merged"]} >= {40}
    assert 37 not in {d["class_id"] for d in raw["merged"]}
    assert 37 in {d["class_id"] for h in raw["heads"] for d in h["detections"]}
    assert raw["merged_class_ids"] == "output" and raw["heads_class_ids"] == "model"


def test_raw_bbox_axis_is_x_first_on_non_square_sheet():
    """Red-team оси: bbox — [x1, y1, x2, y2] в пикселях, x по ширине W."""
    det = _ens(raw_confidence=0.05)
    merged = _run(det)
    for d in merged + det.last_raw["merged"]:
        x1, y1, x2, y2 = d["bbox"]
        assert x1 == pytest.approx((d["x_center"] - d["width"] / 2) * W, abs=1e-3)
        assert y1 == pytest.approx((d["y_center"] - d["height"] / 2) * H, abs=1e-3)
        assert x2 <= W + 1e-6 and y2 <= H + 1e-6
    # бокс у правого края (x≈300..340) — x больше H: при [y, x] вылетел бы за лист
    edge = [d for d in det.last_raw["merged"] if d["class_id"] == 40][0]
    assert edge["bbox"][0] > H and edge["bbox"][2] > H
    for h in det.last_raw["heads"]:
        for d in h["detections"]:
            ser = raw_mod.serialize_detection(d)
            assert ser["bbox"][0] == pytest.approx(d["x_center"] * W - d["width"] * W / 2)


def test_raw_is_isolated_from_production_mutation():
    """Сырьё — копии: переиндексация и bbox боевой ветки его не портят."""
    det = _ens(raw_confidence=0.05)
    merged = _run(det)
    merged[0]["class_id"] = -1
    merged[0]["bbox"][0] = -1.0
    assert all(d["class_id"] != -1 for d in det.last_raw["merged"])
    assert all(d["bbox"][0] != -1.0 for d in det.last_raw["merged"])


def test_empty_predictions():
    global VOTES_ACTIVE
    VOTES_ACTIVE = {}
    off = _run(_ens())
    det = _ens(raw_confidence=0.05)
    on = _run(det)
    assert off == [] and on == []
    assert det.last_raw["merged"] == []
    assert [h["detections"] for h in det.last_raw["heads"]] == [[], [], []]
    assert raw_mod.count_low_confidence(det.last_raw["merged"], 0.05, 0.5) == 0


def test_unknown_class_survives_raw_and_serialization():
    global VOTES_ACTIVE
    VOTES_ACTIVE = {640: [_vote(77, 10, 10, 30, 30, 0.9), _vote(77, 50, 50, 60, 60, 0.2)],
                    1280: [_vote(77, 10, 10, 30, 30, 0.9)]}
    off = _run(_ens())
    det = _ens(raw_confidence=0.05)
    on = _run(det)
    assert _dump(on) == _dump(off)
    assert on and all(d["class_id"] == 77 and d["class_name"] == "class_77" for d in on)
    payload = raw_mod.serialize_detection(det.last_raw["merged"][0])
    assert payload["class_name"] == "class_77"
    json.dumps(payload)  # сериализуемо


def test_serialize_detection_without_name_or_bbox():
    d = {"class_id": np.int64(4), "x_center": np.float32(0.5), "y_center": 0.5,
         "width": 0.1, "height": 0.2, "confidence": np.float32(0.25)}
    out = raw_mod.serialize_detection(d, image_wh=(W, H))
    json.dumps(out)
    assert out["class_name"] == CLASS_NAMES[4]
    assert out["bbox"] == pytest.approx([180.0, 80.0, 220.0, 120.0])
    assert raw_mod.serialize_detection(d)["bbox"] is None


# ── п. 4: фильтр после слияния ──────────────────────────────────────────────

def test_filter_after_merge_off_is_old():
    off = _run(_ens())
    same = _run(_ens(filter_after_merge=False))
    assert _dump(same) == _dump(off)


def test_filter_after_merge_weak_vote_joins_fusion():
    off = _run(_ens())
    _FakeHead.calls = []
    det = _ens(filter_after_merge=True)
    on = _run(det)
    assert sorted(_FakeHead.calls) == [(640, 0.05), (1280, 0.05), (2048, 0.05)]
    a = [d for d in off if d["class_id"] == 3][0]
    b = [d for d in on if d["class_id"] == 3][0]
    # до: (0.92+0.90)/2·2/3; после: (0.92+0.90+0.40)/3·3/3 — голос 0.40 учтён
    assert a["confidence"] == pytest.approx((0.92 + 0.90) / 2 * 2 / 3, abs=1e-4)
    assert b["confidence"] == pytest.approx((0.92 + 0.90 + 0.40) / 3, abs=1e-4)
    assert all(d["confidence"] >= 0.5 for d in on)
    # боевой выход — подмножество слитого сырья с порогом 0.5
    raw_keys = {(d["class_id"], round(d["x_center"], 6)) for d in det.last_raw["merged"]}
    assert {(d["class_id"], round(d["x_center"], 6)) for d in on} <= raw_keys
    assert det.last_raw["filter_after_merge"] is True


def test_filter_after_merge_uses_explicit_raw_threshold():
    det = _ens(filter_after_merge=True, raw_confidence=0.1)
    _run(det)
    assert sorted(_FakeHead.calls) == [(640, 0.1), (1280, 0.1), (2048, 0.1)]
    assert det.last_raw["confidence"] == 0.1


# ── п. 3: плотный лист ──────────────────────────────────────────────────────

def test_count_low_confidence_band_is_half_open():
    dets = [{"confidence": c} for c in (0.04, 0.05, 0.2, 0.4999, 0.5, 0.9)]
    assert raw_mod.count_low_confidence(dets, 0.05, 0.5) == 3


def test_dense_metrics():
    dets = [{"confidence": 0.1}] * 3 + [{"confidence": 0.8}]
    m = raw_mod.dense_metrics(dets, 0.05, 0.5, threshold=None)
    assert m == {"low_conf_count": 3, "low_conf_band": [0.05, 0.5], "dense_sheet": None}
    assert raw_mod.dense_metrics(dets, 0.05, 0.5, threshold=3)["dense_sheet"] is True
    assert raw_mod.dense_metrics(dets, 0.05, 0.5, threshold=4)["dense_sheet"] is False


def test_weights_sha256(tmp_path, caplog):
    p = tmp_path / "best.pt"
    p.write_bytes(b"weights-bytes")
    assert raw_mod.weights_sha256(p) == hashlib.sha256(b"weights-bytes").hexdigest()
    st0 = p.stat()
    p.write_bytes(b"other-weights")  # перезапись — кэш не врёт
    # win32: две записи в один тик часов (~16 мс) дают тот же mtime — в жизни веса так быстро не меняют
    os.utime(p, ns=(st0.st_atime_ns, st0.st_mtime_ns + 1_000_000_000))
    assert raw_mod.weights_sha256(p) == hashlib.sha256(b"other-weights").hexdigest()
    with caplog.at_level("WARNING"):
        assert raw_mod.weights_sha256(tmp_path / "missing.pt") is None
    assert "missing.pt" in caplog.text


# ── конфиг проекта ──────────────────────────────────────────────────────────

def test_project_config_defaults_are_off():
    from app.services.project_loader import ProjectLoader
    cfg = ProjectLoader(_CONFIGS).load("thermohydraulics")
    m = cfg.detection.get_model(None)
    assert m.raw_confidence is None
    assert m.filter_after_merge is False
    assert m.dense_sheet_threshold is None


def _yaml_with(tmp_path, extra: str):
    src = (_CONFIGS / "thermohydraulics" / "thermohydraulics.yaml").read_text(encoding="utf-8")
    anchor = "      per_class_weights: {}\n"
    assert src.count(anchor) == 1
    d = tmp_path / "thermohydraulics"
    d.mkdir()
    (d / "thermohydraulics.yaml").write_text(src.replace(anchor, anchor + extra),
                                             encoding="utf-8")
    from app.services.project_loader import ProjectLoader
    return ProjectLoader(tmp_path)


def test_project_config_flags_parsed(tmp_path):
    loader = _yaml_with(tmp_path, "      raw_confidence: 0.05\n"
                                  "      filter_after_merge: true\n"
                                  "      dense_sheet_threshold: 40\n")
    m = loader.load("thermohydraulics").detection.get_model(None)
    assert (m.raw_confidence, m.filter_after_merge, m.dense_sheet_threshold) == (0.05, True, 40)


def test_project_config_string_false_is_rejected(tmp_path):
    """Red-team: `"false"` строкой под bool() включил бы флаг — отказ загрузки."""
    loader = _yaml_with(tmp_path, '      filter_after_merge: "false"\n')
    with pytest.raises(ValueError, match="filter_after_merge"):
        loader.load("thermohydraulics")


# ── воркер целиком: yolo_predicted.txt, CVAT, yolo_raw.json, метрики ─────────

UID = "5d0b5d0b-0000-4000-8000-00000000d001"

_FLAG_DEFAULTS = {"raw_confidence": None, "filter_after_merge": False,
                  "dense_sheet_threshold": None}


class _FakeStage:
    id = 1
    error_code = None
    error_message = None


class _FakeQuery:
    def __init__(self, obj):
        self._obj = obj

    def filter(self, *a, **kw):
        return self

    def first(self):
        return self._obj


class _FakeDB:
    def __init__(self, diagram):
        self.diagram = diagram
        self.commits = 0

    def query(self, model):
        return _FakeQuery(self.diagram)

    def execute(self, stmt):
        # Сторож поколения (sw-gen, worker/utils/generation_guard.py) перед
        # стартом задачи читает select(Diagram.generation): лист есть,
        # поколение — как у листа (NULL — ни разу не откатывали).
        row = (getattr(self.diagram, "generation", None),)
        return SimpleNamespace(first=lambda: row)

    def commit(self):
        self.commits += 1

    def rollback(self):
        pass

    def close(self):
        pass


class _FakeCVAT:
    def __init__(self, sink):
        self.sink = sink

    def get_or_create_project(self, name, labels):
        return 7

    def create_task(self, project_id, name, image_path):
        return 11, 12

    def import_annotations(self, task_id, annotations_path, format_name):
        with zipfile.ZipFile(annotations_path) as z:
            self.sink["zip"] = {n: z.read(n) for n in sorted(z.namelist())}
        self.sink["format"] = format_name

    def get_task_url(self, task_id, job_id):
        return "http://cvat/tasks/11"


@pytest.fixture
def worker(monkeypatch, tmp_path):
    cv2 = pytest.importorskip("cv2")
    from app.models import Diagram, DiagramStatus
    from app.services import project_loader as pl_mod
    from app.services import cvat_client as cvat_mod
    import worker.tasks.detection as task_mod

    monkeypatch.setenv("STORAGE_PATH", str(tmp_path))
    img_dir = tmp_path / UID / "original"
    img_dir.mkdir(parents=True)
    cv2.imwrite(str(img_dir / "image.png"), np.full((H, W, 3), 255, dtype=np.uint8))

    weights = {}
    for t in (640, 1280, 2048):
        p = tmp_path / "models" / f"tile{t}.pt"
        p.parent.mkdir(exist_ok=True)
        p.write_bytes(f"fake-weights-{t}".encode())
        weights[t] = p

    state = {"metrics": None, "artifacts": [], "cvat": {}, "overrides": {}}

    real_cfg = pl_mod.ProjectLoader(_CONFIGS).load("thermohydraulics")

    class _Loader:
        def load(self, code):
            m = real_cfg.detection.get_model(None)
            for em in m.ensemble_models:
                em.weights = str(weights[em.tile_size])
            # Флаги — с нуля на каждый прогон: прошлый прогон их не оставляет
            # (getattr: стенд годен и для кода ДО пункта, где полей ещё нет).
            flags = {k: v for k, v in _FLAG_DEFAULTS.items() if hasattr(m, k)}
            flags.update(state["overrides"])
            for k, v in flags.items():
                setattr(m, k, v)
            return real_cfg

    monkeypatch.setattr(pl_mod, "get_project_loader", lambda: _Loader())
    monkeypatch.setattr(cvat_mod, "get_cvat_client", lambda: _FakeCVAT(state["cvat"]))
    monkeypatch.setattr(task_mod, "resolve_device", lambda: "cpu")
    monkeypatch.setattr(task_mod, "check_deleted", lambda *a, **kw: False)
    monkeypatch.setattr(task_mod, "start_stage", lambda *a, **kw: _FakeStage())
    monkeypatch.setattr(task_mod, "make_step_reporter", lambda *a, **kw: None)
    monkeypatch.setattr(task_mod, "persist_failed_attempt", lambda *a, **kw: None)
    monkeypatch.setattr(task_mod, "fail_stage", lambda *a, **kw: None)
    monkeypatch.setattr(task_mod, "set_diagram_error", lambda *a, **kw: None)
    monkeypatch.setattr(task_mod, "upsert_artifact",
                        lambda db, uid, t, path, sp: state["artifacts"].append((t, path)))

    def _complete(stage, metrics=None):
        state["metrics"] = metrics

    monkeypatch.setattr(task_mod, "complete_stage", _complete)

    def _run_task(**overrides):
        state["overrides"] = overrides
        state["cvat"].clear()
        state["artifacts"].clear()
        diagram = Diagram()
        diagram.uid = uuid.UUID(UID)
        diagram.number = 1
        diagram.original_filename = "sheet.png"
        diagram.project_code = "thermohydraulics"
        diagram.status = DiagramStatus.DETECTING
        db = _FakeDB(diagram)
        import app.db.session as session_mod
        monkeypatch.setattr(session_mod, "SessionLocal", lambda: db)
        res = task_mod.task_detect_yolo.apply(args=[UID, "thermohydraulics"], throw=True).get()
        det_dir = tmp_path / UID / "detection"
        return {
            "result": res,
            "yolo": (det_dir / "yolo_predicted.txt").read_bytes(),
            "raw_path": det_dir / raw_mod.RAW_FILE_NAME,
            "metrics": state["metrics"],
            "cvat": dict(state["cvat"]),
            "artifacts": list(state["artifacts"]),
            "diagram": diagram,
        }

    _run_task.weights = weights
    return _run_task


def test_worker_off_matches_golden_and_writes_nothing_new(worker):
    out = worker()
    assert out["yolo"].decode() == _GOLDEN_OFF_OS
    assert out["cvat"]["zip"]["obj_train_data/image.txt"] == GOLDEN_CVAT_LABELS
    assert out["cvat"]["format"] == "YOLO 1.1"
    assert not out["raw_path"].exists()
    assert set(out["metrics"]) == {"detection_count", "model"}
    assert sorted(_FakeHead.calls) == [(640, 0.5), (1280, 0.5), (2048, 0.5)]


def test_worker_raw_on_consumers_byte_identical(worker):
    off = worker()
    _FakeHead.calls = []
    on = worker(raw_confidence=0.05)
    assert on["yolo"] == off["yolo"]
    assert on["cvat"] == off["cvat"] and on["cvat"]["zip"]
    assert on["result"] == off["result"]
    assert on["artifacts"] == off["artifacts"]  # новой строки Artifact нет
    assert on["diagram"].detection_count == off["diagram"].detection_count
    assert sorted(_FakeHead.calls) == [(640, 0.05), (1280, 0.05), (2048, 0.05)]

    raw = json.loads(on["raw_path"].read_text(encoding="utf-8"))
    assert raw["schema"] == raw_mod.RAW_SCHEMA
    assert raw["raw_confidence"] == 0.05 and raw["filter_after_merge"] is False
    assert raw["bbox_format"] == "xyxy_px"
    assert raw["image_wh"] == [W, H]
    assert raw["yolo_predicted_sha256"] == hashlib.sha256(on["yolo"]).hexdigest()
    shas = {h["tile_size"]: h["weights_sha256"] for h in raw["heads"]}
    assert shas == {t: hashlib.sha256(p.read_bytes()).hexdigest()
                    for t, p in worker.weights.items()}
    # финальный выход — строка в строку с yolo_predicted.txt, плюс уверенность
    lines = on["yolo"].decode().splitlines()
    assert len(raw["final"]) == len(lines)
    for ln, d in zip(lines, raw["final"]):
        assert ln.split()[0] == str(d["class_id"])
        assert 0.5 <= d["confidence"] <= 1.0
    # п. 3: метрика плотного листа — сверх прежних ключей
    m = on["metrics"]
    assert {k: m[k] for k in ("detection_count", "model")} == off["metrics"]
    expected_low = raw_mod.count_low_confidence(raw["merged"], 0.05, 0.5)
    assert m["low_conf_count"] == expected_low > 0
    assert m["low_conf_band"] == [0.05, 0.5]
    assert m["dense_sheet"] is None
    assert raw["dense"] == {k: m[k] for k in ("low_conf_count", "low_conf_band", "dense_sheet")}


def test_worker_dense_threshold(worker):
    on = worker(raw_confidence=0.05, dense_sheet_threshold=1)
    assert on["metrics"]["dense_sheet"] is True


def test_worker_off_after_on_removes_stale_raw(worker):
    on = worker(raw_confidence=0.05)
    assert on["raw_path"].exists()
    off = worker()
    assert not off["raw_path"].exists()
    assert off["yolo"].decode() == _GOLDEN_OFF_OS


def test_worker_filter_after_merge_changes_output_only_when_on(worker):
    off = worker(filter_after_merge=False)
    assert off["yolo"].decode() == _GOLDEN_OFF_OS
    on = worker(filter_after_merge=True)
    assert on["yolo"] != off["yolo"]
    raw = json.loads(on["raw_path"].read_text(encoding="utf-8"))
    assert raw["filter_after_merge"] is True and raw["raw_confidence"] == 0.05


def test_worker_rejects_bad_raw_confidence(worker):
    from celery.exceptions import Retry
    from app.core.errors import ConfigError
    with pytest.raises((ConfigError, Retry)) as ei:
        worker(raw_confidence=1.5)
    assert "raw_confidence must be in (0, 1)" in str(ei.value)


def test_worker_empty_predictions(worker):
    global VOTES_ACTIVE
    VOTES_ACTIVE = {}
    out = worker(raw_confidence=0.05)
    assert out["yolo"] == b""
    raw = json.loads(out["raw_path"].read_text(encoding="utf-8"))
    assert raw["merged"] == [] and raw["final"] == []
    assert out["metrics"]["low_conf_count"] == 0
    assert "zip" not in out["cvat"]  # как раньше: пустое в CVAT не импортируется


# ── читатели и откат ────────────────────────────────────────────────────────

def test_rollback_removes_raw_with_yolo_predicted():
    from app.api import rollback as rb
    from app.models import ArtifactType
    paths = rb._ARTIFACT_FILES[ArtifactType.YOLO_PREDICTED]
    assert ("detection", "yolo_predicted.txt") in paths
    assert ("detection", raw_mod.RAW_FILE_NAME) in paths


def test_no_reader_parses_yolo_raw_as_yolo_predicted():
    """Старые читатели ходят по точному имени `yolo_predicted.txt`, а не по
    маске каталога: новый файл рядом им не виден."""
    repo = Path(__file__).resolve().parents[1]
    offenders = []
    for pattern in ("app/**/*.py", "worker/**/*.py", "ui/**/*.py", "tools/*.py"):
        for p in repo.glob(pattern):
            text = p.read_text(encoding="utf-8", errors="replace")
            if 'detection").glob' in text or "detection/*" in text:
                offenders.append(str(p.relative_to(repo)))
    assert offenders == []


# Эталон выкл-режима снят на коде ДО пункта (db530ae, без WIP) этим же стендом
# (тест скопирован в worktree db530ae, `test_worker_off_matches_golden...`).
# Литерал, а не вычисление: иначе тест зелёный при любом выходе (PROTOCOL §3).
GOLDEN_OFF = (
    "40 0.802421 0.129842 0.100000 0.150000\n"
    "3 0.077473 0.204945 0.100000 0.200000"
)
# Воркер пишет yolo_predicted.txt в текстовом режиме (write_text, как на 06e1e74): на win32 — CRLF.
_GOLDEN_OFF_OS = GOLDEN_OFF.replace("\n", os.linesep)
GOLDEN_CVAT_LABELS = (
    b"3 0.077473 0.204945 0.100000 0.200000\n"
    b"40 0.802421 0.129842 0.100000 0.150000\n"
)
