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


# ─── П. 39: умолчания загрузчика = значениям боевого YAML ──────────────────
# Ключ, выпавший из YAML проекта, не должен тихо менять выход этапа. Для каждого
# ключа ниже: (1) значение в боевом YAML не поменялось молча, (2) без ключа
# загрузчик отдаёт то же значение, (3) dataclass по умолчанию — тоже.
import dataclasses  # noqa: E402

import pytest  # noqa: E402

from app.services.project_loader import (  # noqa: E402
    DetectionModelConfig, JunctionSegConfig, SkeletonConfig,
)

ALIGNED = [
    # (секция, ключ, боевое значение, dataclass)
    ("segmentation", "use_tta", False, SegmentationConfig),
    ("segmentation", "binarize", False, SegmentationConfig),
    ("segmentation", "ignore_categories", ["annotation", "background"], SegmentationConfig),
    ("junction_seg", "junction_threshold", 0.40, JunctionSegConfig),
    ("junction_seg", "bridge_threshold", 0.45, JunctionSegConfig),
    ("skeleton", "max_line_length", 600, SkeletonConfig),
    ("skeleton", "bfs_max_depth", 1000, SkeletonConfig),
    ("skeleton", "mask_thickness", 4, SkeletonConfig),
    # секция "detection.models.<default_model>" — модель по умолчанию из YAML
    ("detection.models.*", "confidence", 0.5, DetectionModelConfig),
]
# Остальные ключи skeleton — проверяются все разом (их умолчания и раньше
# совпадали с YAML, тест держит это равенство).
_SKELETON_KEYS = [f.name for f in dataclasses.fields(SkeletonConfig)]


def _prod():
    return yaml.safe_load(PROD_YAML.read_text(encoding="utf-8"))


@pytest.mark.parametrize("section,key,value,cls", ALIGNED,
                         ids=[f"{s}.{k}" for s, k, _, _ in ALIGNED])
def test_aligned_default(tmp_path, section, key, value, cls):
    data = _prod()
    if section == "detection.models.*":
        node = data["detection"]["models"][data["detection"]["default_model"]]
        get = lambda loaded: getattr(loaded.detection.get_model(), key)  # noqa: E731
    else:
        node = data[section]
        get = lambda loaded: getattr(getattr(loaded, section), key)  # noqa: E731
    assert node[key] == value, "боевое значение сменилось — сверь умолчание"
    assert getattr(cls(), key) == value
    node.pop(key)
    assert get(_load(tmp_path, data)) == value


@pytest.mark.parametrize("key", _SKELETON_KEYS)
def test_skeleton_default_matches_prod(tmp_path, key):
    data = _prod()
    assert key in data["skeleton"], f"skeleton.{key} нет в боевом YAML"
    value = data["skeleton"][key]
    assert getattr(SkeletonConfig(), key) == value
    data["skeleton"].pop(key)
    assert getattr(_load(tmp_path, data).skeleton, key) == value


def test_detection_confidence_default(tmp_path):
    data = _prod()
    model_id = data["detection"]["default_model"]
    model = data["detection"]["models"][model_id]
    assert model["confidence"] == 0.5
    assert DetectionModelConfig().confidence == 0.5
    model.pop("confidence")
    assert _load(tmp_path, data).detection.get_model().confidence == 0.5


def test_detection_confidence_default_legacy_yolo(tmp_path):
    """Legacy-формат `yolo:` без confidence — то же умолчание, что detection.models."""
    data = _prod()
    model = data["detection"]["models"][data["detection"]["default_model"]]
    data.pop("detection")
    data["yolo"] = {"weights": model.get("weights", ""), "num_classes": 36}
    assert _load(tmp_path, data).detection.get_model().confidence == 0.5


@pytest.mark.parametrize("how", ["missing", "null"])
@pytest.mark.parametrize("section", ["contour_extraction", "direction_classification"])
def test_stage_enabled_missing_off_with_warning(tmp_path, caplog, section, how):
    """Секция есть, `enabled` выпал или пуст (`enabled:` / `~`) — этап выключен,
    как до п. 39, проект грузится (иначе 500 на API), в логе warning с именем
    проекта и ключа."""
    data = _prod()
    assert data[section]["enabled"] is True
    if how == "missing":
        data[section].pop("enabled")
    else:
        data[section]["enabled"] = None
    with caplog.at_level("WARNING", logger="app.services.project_loader"):
        loaded = _load(tmp_path, data)
    assert getattr(loaded, section).enabled is False
    other = ({"contour_extraction", "direction_classification"} - {section}).pop()
    assert getattr(loaded, other).enabled is True
    msgs = [r.getMessage() for r in caplog.records if r.levelname == "WARNING"]
    assert any(section in m and "enabled" in m and loaded.code in m for m in msgs), msgs


def test_stage_enabled_missing_project_still_listed(tmp_path):
    """Проект без ключа не выпадает из load_all (вкладка контуров видит его)."""
    data = _prod()
    data["direction_classification"].pop("enabled")
    d = tmp_path / "proj"
    d.mkdir()
    (d / "proj.yaml").write_text(yaml.safe_dump(data, allow_unicode=True), encoding="utf-8")
    loader = ProjectLoader(configs_dir=tmp_path)
    assert [c.code for c in loader.load_all()] == [loader.load("proj").code]


@pytest.mark.parametrize("section", ["contour_extraction", "direction_classification"])
def test_stage_enabled_strict_bool(tmp_path, section):
    data = _prod()
    data[section]["enabled"] = "false"
    with pytest.raises(ValueError, match="без кавычек"):
        _load(tmp_path, data)


@pytest.mark.parametrize("section", ["contour_extraction", "direction_classification"])
def test_stage_absent_section_off(tmp_path, section):
    """Нет секции вовсе (проект без модели этапа) — этап выключен, как раньше."""
    data = _prod()
    data.pop(section)
    assert getattr(_load(tmp_path, data), section).enabled is False


def test_prod_stages_enabled(tmp_path):
    loaded = _load(tmp_path, _prod())
    assert loaded.contour_extraction.enabled is True
    assert loaded.direction_classification.enabled is True


@pytest.mark.parametrize("how", ["missing", "null"])
def test_strict_bool_null_is_default(tmp_path, how):
    """Пустой флаг (`ключ:` / `~`) = умолчание (False), а не True: держит
    _strict_bool на флаге, которого в боевом YAML нет (filter_after_merge)."""
    data = _prod()
    model = data["detection"]["models"][data["detection"]["default_model"]]
    assert "filter_after_merge" not in model
    if how == "null":
        model["filter_after_merge"] = None
    assert _load(tmp_path, data).detection.get_model().filter_after_merge is False
