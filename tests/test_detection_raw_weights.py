"""Сырьё детекции: путь и sha256 весов у каждой головы — свои (ревью Fable R1).

Две головы с одинаковым ``tile_size`` дают одинаковую метку ``tile1280``; путь
весов в ``yolo_raw.json`` нельзя искать по метке — голоса первой головы
приписались бы весам второй. Без ``ensemble_boxes``: ``raw`` и ``_persist_raw``
ансамбль не импортируют.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from types import SimpleNamespace

from modules.yolo_detector import raw as raw_mod
from worker.tasks.detection import _persist_raw


def _det(conf):
    return {"class_id": 3, "x_center": 0.5, "y_center": 0.5,
            "width": 0.1, "height": 0.1, "confidence": conf}


def _raw_two_heads_same_tile(a: Path, b: Path):
    return {
        "confidence": 0.05,
        "filter_after_merge": True,
        "image_wh": [400, 200],
        "heads": [
            {"label": "tile1280", "tile_size": 1280, "weight": 1.0,
             "confidence": 0.05, "weights": str(a), "detections": [_det(0.9)]},
            {"label": "tile1280", "tile_size": 1280, "weight": 1.0,
             "confidence": 0.05, "weights": str(b), "detections": [_det(0.3)]},
        ],
        "heads_class_ids": "model",
        "merged": [_det(0.9)],
        "merged_class_ids": "output",
    }


def _weights(tmp_path):
    a, b = tmp_path / "a.pt", tmp_path / "b.pt"
    a.write_bytes(b"weights-a")
    b.write_bytes(b"weights-b")
    return a, b


def _sha(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


def test_persist_raw_same_tile_size_heads_keep_own_weights(tmp_path):
    a, b = _weights(tmp_path)
    yolo = tmp_path / "yolo_predicted.txt"
    yolo.write_bytes(b"3 0.5 0.5 0.1 0.1\n")
    model_cfg = SimpleNamespace(
        dense_sheet_threshold=None, merge_strategy="wbf", iou_threshold=0.5,
        skip_box_thr=0.05,
        ensemble_models=[SimpleNamespace(weights=str(a), tile_size=1280),
                         SimpleNamespace(weights=str(b), tile_size=1280)],
    )
    _persist_raw(_raw_two_heads_same_tile(a, b), [_det(0.9)], tmp_path, yolo,
                 model_cfg=model_cfg, model_id="m", base_confidence=0.5)

    payload = json.loads((tmp_path / raw_mod.RAW_FILE_NAME).read_text("utf-8"))
    got = [(h["weights"], h["weights_sha256"]) for h in payload["heads"]]
    assert got == [(str(a), _sha(a)), (str(b), _sha(b))]


def test_build_payload_same_tile_size_heads_keep_own_weights(tmp_path):
    a, b = _weights(tmp_path)
    payload = raw_mod.build_payload(
        _raw_two_heads_same_tile(a, b), [_det(0.9)],
        model_id="m", base_confidence=0.5, merge_strategy="wbf",
        iou_threshold=0.5, skip_box_thr=0.05,
        yolo_predicted_bytes=b"", dense={},
    )
    got = [(h["weights"], h["weights_sha256"]) for h in payload["heads"]]
    assert got == [(str(a), _sha(a)), (str(b), _sha(b))]
