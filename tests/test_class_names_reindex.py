"""Имена классов после обратной переиндексации (п. 2 плана работ, DET-0).

Модель выдаёт финальные id 0..38 (`CLASS_NAMES`), после слияния голов
`REVERSE_REINDEX` возвращает 34..38 к «сырым» 35, 37, 38, 40, 41 (cat_id-1).
Раньше имя бралось из `CLASS_NAMES` уже по сырому id — и `unknow` (сырой 37)
назывался `napravlenie` (финальный 37), `output` — `unknow`, `strelka` —
`vozdushnik`, а сырые 40/41 получали `class_40`/`class_41`. Поклассовый порог
(`per_class_confidence`, ключ — имя) бил при этом в чужой класс.

Три карты классов: финальная (`CLASS_NAMES`, выход модели), сырая (cat_id-1,
выход детектора и `yolo_predicted.txt`), CVAT/YAML (`classes:` проекта,
cat_id = сырой + 1). Эталон имени — финальная карта: имя — свойство класса,
который увидела модель, а не номера после переиндексации.
"""
from __future__ import annotations

import pytest

from modules.yolo_detector.config import CLASS_NAMES, REVERSE_REINDEX

# финальный id → (сырой id, имя)
_REINDEXED = {
    34: (35, "output"),
    35: (37, "unknow"),
    36: (38, "strelka"),
    37: (40, "napravlenie"),
    38: (41, "vozdushnik"),
}


def _det(class_id: int, conf: float = 0.9) -> dict:
    return {
        "class_id": class_id,
        "class_name": CLASS_NAMES[class_id],
        "x_center": 0.5, "y_center": 0.5, "width": 0.1, "height": 0.1,
        "confidence": conf,
    }


def _ensemble():
    from modules.yolo_detector.ensemble import EnsembleDetector
    return EnsembleDetector(
        models=[{"weights": "a.pt", "tile_size": 640}],
        confidence_threshold=0.0,
    )


def _node_detector():
    from modules.yolo_detector.detector import NodeDetector
    return NodeDetector(weights="a.pt", device="cpu")


@pytest.mark.parametrize("final_id", sorted(_REINDEXED))
def test_reverse_reindex_keeps_name(final_id):
    raw_id, name = _REINDEXED[final_id]
    out = _ensemble()._apply_reverse_reindex([_det(final_id)])
    assert out[0]["class_id"] == raw_id
    assert out[0]["class_name"] == name


def test_detector_py_same_mapping():
    """Одиночный NodeDetector переиндексирует так же, как ансамбль."""
    for final_id, (raw_id, name) in _REINDEXED.items():
        a = _ensemble()._apply_reverse_reindex([_det(final_id)])[0]
        b = _node_detector()._apply_reverse_reindex([_det(final_id)])[0]
        assert (a["class_id"], a["class_name"]) == (raw_id, name)
        assert (b["class_id"], b["class_name"]) == (raw_id, name)


def test_raw_ids_40_41_named():
    out = _ensemble()._apply_reverse_reindex([_det(37), _det(38)])
    assert [d["class_name"] for d in out] == ["napravlenie", "vozdushnik"]
    assert not any(d["class_name"].startswith("class_") for d in out)


def test_non_reindexed_ids_untouched():
    out = _ensemble()._apply_reverse_reindex([_det(i) for i in range(34)])
    assert [(d["class_id"], d["class_name"]) for d in out] == [
        (i, CLASS_NAMES[i]) for i in range(34)
    ]


def test_id_name_bijection():
    """Страж: после переиндексации сырой id ↔ имя — взаимно однозначно,
    и совпадает с картой CVAT/YAML проекта (cat_id = сырой + 1)."""
    import yaml
    from pathlib import Path

    dets = _ensemble()._apply_reverse_reindex([_det(i) for i in range(39)])
    pairs = {(d["class_id"], d["class_name"]) for d in dets}
    assert len(pairs) == 39
    assert len({p[0] for p in pairs}) == 39
    assert len({p[1] for p in pairs}) == 39

    cfg_path = (Path(__file__).resolve().parents[1] / "configs" / "projects"
                / "thermohydraulics" / "thermohydraulics.yaml")
    data = yaml.safe_load(cfg_path.read_text(encoding="utf-8"))
    yaml_names = {c["id"]: c["name"] for c in data["classes"]}
    mapping = {int(k): int(v) for k, v in
               data["detection"]["models"]["ensemble_v1"]["class_mapping"].items()}
    for raw_id, name in pairs:
        cat = mapping.get(raw_id, raw_id + 1)
        assert yaml_names[cat] == name, (raw_id, cat, name)
    assert set(REVERSE_REINDEX) == set(_REINDEXED)


def test_per_class_confidence_hits_own_class():
    """Порог `unknow` отсекает `unknow`, а не `output`/`napravlenie`."""
    from modules.yolo_detector.detector import apply_per_class_confidence

    dets = _ensemble()._apply_reverse_reindex(
        [_det(34, 0.5), _det(35, 0.5), _det(37, 0.5)]
    )
    kept = apply_per_class_confidence(dets, {"unknow": 0.9}, base_confidence=0.3)
    assert sorted(d["class_name"] for d in kept) == ["napravlenie", "output"]
    assert sorted(d["class_id"] for d in kept) == [35, 40]


def test_per_class_confidence_empty_is_global_threshold():
    """Регрессия: пустой per_class_confidence — только глобальный порог."""
    from modules.yolo_detector.detector import apply_per_class_confidence

    dets = [_det(1, 0.2), _det(2, 0.5)]
    kept = apply_per_class_confidence(dets, {}, base_confidence=0.3, min_conf=0.1)
    assert [d["class_id"] for d in kept] == [2]
    same = apply_per_class_confidence(dets, {}, base_confidence=0.3, min_conf=0.3)
    assert same is dets


def test_yolo_predicted_does_not_depend_on_name():
    """Регрессия Ф4: `yolo_predicted.txt` пишется по class_id — правка имени
    файл не меняет (тот же текст, что при старом, неверном имени)."""
    from modules.yolo_detector.detector import detections_to_yolo

    fixed = _ensemble()._apply_reverse_reindex([_det(i, 0.7) for i in range(39)])
    old = [dict(d, class_name=CLASS_NAMES.get(d["class_id"], f"class_{d['class_id']}"))
           for d in fixed]
    assert detections_to_yolo(fixed) == detections_to_yolo(old)
    assert [ln.split()[0] for ln in detections_to_yolo(fixed).splitlines()] == [
        str(REVERSE_REINDEX.get(i, i)) for i in range(39)
    ]


def test_unknown_class_keys_flags_typos_and_raw_names():
    """Red-team п. 2: ключ порога вне имён модели молча не срабатывает —
    теперь он виден (воркер пишет предупреждение)."""
    from modules.yolo_detector.detector import unknown_class_keys

    assert unknown_class_keys({}) == []
    assert unknown_class_keys({n: 0.5 for n in CLASS_NAMES.values()}) == []
    assert unknown_class_keys(
        {"unknow": 0.5, "unknown": 0.5, "class_40": 0.5, "Стрелка": 0.5}
    ) == sorted(["unknown", "class_40", "Стрелка"])


def test_project_per_class_confidence_keys_known():
    """Страж: ключи per_class_confidence всех проектов — имена классов модели."""
    import yaml
    from pathlib import Path
    from modules.yolo_detector.detector import unknown_class_keys

    root = Path(__file__).resolve().parents[1] / "configs" / "projects"
    for cfg in root.glob("*/*.yaml"):
        data = yaml.safe_load(cfg.read_text(encoding="utf-8")) or {}
        models = ((data.get("detection") or {}).get("models") or {})
        for key, m in models.items():
            pcc = (m or {}).get("per_class_confidence") or {}
            assert unknown_class_keys(pcc) == [], (cfg.name, key)
