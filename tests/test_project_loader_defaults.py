# -*- coding: utf-8 -*-
"""П. 7 плана работ: умолчания загрузчика сегментации — use_tta/binarize = False.

Закрытые варианты (TTA x4 по времени на CPU; бинаризация — A_600 обучена на
сыром RGB) не должны тихо включаться, если ключ выпал из YAML проекта.
Боевой проект задаёт оба false явно — его загрузка не меняется.
"""
from pathlib import Path

import yaml

from app.services.project_loader import ProjectLoader, SegmentationConfig

ROOT = Path(__file__).resolve().parent.parent
PROD_YAML = ROOT / "configs" / "projects" / "thermohydraulics" / "thermohydraulics.yaml"


def test_seg_defaults_off_dataclass():
    cfg = SegmentationConfig()
    assert cfg.use_tta is False
    assert cfg.binarize is False


def _load(tmp_path, data):
    d = tmp_path / "proj"
    d.mkdir()
    (d / "proj.yaml").write_text(yaml.safe_dump(data, allow_unicode=True), encoding="utf-8")
    return ProjectLoader(configs_dir=tmp_path).load("proj")


def test_seg_defaults_off(tmp_path):
    data = yaml.safe_load(PROD_YAML.read_text(encoding="utf-8"))
    seg = data["segmentation"]
    seg.pop("use_tta"); seg.pop("binarize")
    loaded = _load(tmp_path, data)
    assert loaded.segmentation.use_tta is False
    assert loaded.segmentation.binarize is False


def test_prod_project_unchanged(tmp_path):
    """Боевой YAML задаёт оба false явно — загруженные значения прежние."""
    data = yaml.safe_load(PROD_YAML.read_text(encoding="utf-8"))
    assert data["segmentation"]["use_tta"] is False
    assert data["segmentation"]["binarize"] is False
    loaded = _load(tmp_path, data)
    assert loaded.segmentation.use_tta is False
    assert loaded.segmentation.binarize is False
