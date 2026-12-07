# -*- coding: utf-8 -*-
"""П. 20 плана работ: лечение OCR кодом в боевом пути `modules/ocr/pipeline_clean.py`.

Под флагом проекта `ocr.code_fixes` (по умолчанию выкл):
  1) греческие/латинские/кириллические двойники — ДО junk_reason;
  2) max_tokens=64 в вызов Surya;
  3) второй проход YOLO-text по листу, повёрнутому на 90° по часовой, с отсевом.
Выкл — выход побайтно прежний (эталон снят с кода до п. 20, коммит 26f9fb3).

Моделей в облаке нет: ultralytics / recognize_surya / text_detect_yolo — заглушки
(канон `docs/TESTING.md §6`, как `tests/test_ocr_model_cache.py`).
"""
import importlib
import json
import sys
import types
from unittest.mock import MagicMock

import pytest

np = pytest.importorskip("numpy")


# --- заглушки ---------------------------------------------------------------------

H, W = 400, 600

# Первый проход: две строки + одна «вертикальная», которую детектор и так нашёл.
DET = [[10, 10, 110, 30], [200, 50, 300, 70], [500, 100, 520, 200]]
TEXTS = {
    (10, 10, 110, 30): ("ΡΤΚ-101", 0.91),       # одни греческие двойники
    (200, 50, 300, 70): ("10LАB20АА001", 0.8),   # KKS с кириллическими А
    (500, 100, 520, 200): ("ΣΣΣ", 0.5),          # настоящий мусор
}


class _Rec:
    """Журнал вызовов распознавателя/детектора."""

    def __init__(self):
        self.predict = []
        self.recognize = []


@pytest.fixture
def pc(monkeypatch):
    log = _Rec()

    class _YOLO:
        def __init__(self, path):
            self.path = path

    ul = types.ModuleType("ultralytics")
    ul.YOLO = _YOLO
    monkeypatch.setitem(sys.modules, "ultralytics", ul)
    cv2m = MagicMock()
    cv2m.imread = lambda p: np.full((H, W, 3), 255, np.uint8)
    cv2m.rotate = lambda img, code: np.ascontiguousarray(np.rot90(img, k=-1))
    monkeypatch.setitem(sys.modules, "cv2", cv2m)

    rs = types.ModuleType("modules.ocr.recognize_surya")
    rs.load_surya_recognizer = lambda: object()

    def _recognize(rec, bgr, boxes, **kw):
        log.recognize.append({"boxes": [list(b) for b in boxes], "kw": dict(kw)})
        return [TEXTS.get(tuple(int(v) for v in b), ("ROT-7", 0.77)) for b in boxes]

    rs.recognize_boxes = _recognize
    monkeypatch.setitem(sys.modules, "modules.ocr.recognize_surya", rs)

    td = types.ModuleType("modules.ocr.text_detect_yolo")
    pc_state = {"rot": []}

    def _predict(model, bgr, tile, overlap, conf, device):
        log.predict.append({"model": model, "shape": tuple(bgr.shape[:2])})
        if tuple(bgr.shape[:2]) == (H, W):
            return [list(b) for b in DET]
        return [list(b) for b in pc_state["rot"]]

    td.predict_tiled = _predict
    td.merge_overlap = lambda boxes: [list(b) for b in boxes]
    monkeypatch.setitem(sys.modules, "modules.ocr.text_detect_yolo", td)
    monkeypatch.delenv("OCR_MODEL_CACHE", raising=False)

    sys.modules.pop("modules.ocr.pipeline_clean", None)
    sys.modules.pop("modules.ocr.ocr_fixes", None)
    mod = importlib.import_module("modules.ocr.pipeline_clean")
    mod.log = log
    mod.state = pc_state
    t = iter(range(10**6))
    monkeypatch.setattr(mod.time, "perf_counter", lambda: 0.0 * next(t))
    yield mod
    sys.modules.pop("modules.ocr.pipeline_clean", None)
    sys.modules.pop("modules.ocr.ocr_fixes", None)


def _files(tmp_path):
    img = tmp_path / "image.png"
    img.write_bytes(b"x")
    model = tmp_path / "best.pt"
    model.write_bytes(b"weights-v1")
    return img, model


def _dump(res):
    return json.dumps(res, ensure_ascii=False, indent=2)


# Эталон: вывод run_ocr_pipeline_clean ДО п. 20 (26f9fb3) на этих заглушках.
GOLDEN_OFF = """{
  "profile": "clean_yolo_surya",
  "target": [
    {
      "bbox": [
        200,
        50,
        300,
        70
      ],
      "text": "10LАB20АА001",
      "source": "yolo_surya",
      "confidence": 0.8
    }
  ],
  "secondary": [],
  "stats": {
    "boxes_detected": 3,
    "boxes_merged": 3,
    "boxes_kept": 1,
    "boxes_junk": 2,
    "boxes_dup": 0,
    "time_det_sec": 0.0,
    "time_rec_sec": 0.0,
    "time_total_sec": 0.0
  }
}"""

GOLDEN_MANUAL_OFF = [
    {"bbox": [10, 10, 110, 30], "text": "ΡΤΚ-101", "source": "manual",
     "confidence": 0.91, "junk": None},
    {"bbox": [200, 50, 300, 70], "text": "10LАB20АА001", "source": "manual",
     "confidence": 0.8, "junk": None},
]


# --- 0) флаг выкл = побайтно старое ------------------------------------------------

def test_flag_off_byte_identical_auto(pc, tmp_path):
    img, model = _files(tmp_path)
    pc.state["rot"] = [[40, 40, 60, 140]]
    res = pc.run_ocr_pipeline_clean(img, tmp_path / "out", model)
    assert _dump(res) == GOLDEN_OFF
    # Прежние вызовы: один проход детектора, recognize_boxes без новых аргументов.
    assert len(pc.log.predict) == 1
    assert sorted(pc.log.recognize[0]["kw"]) == ["batch", "expand_frac", "pad_frac", "whiten"]
    assert "modules.ocr.ocr_fixes" not in sys.modules


def test_flag_off_explicit_equals_default(pc, tmp_path):
    img, model = _files(tmp_path)
    a = pc.run_ocr_pipeline_clean(img, tmp_path / "o1", model)
    b = pc.run_ocr_pipeline_clean(img, tmp_path / "o2", model, code_fixes=False)
    assert _dump(a) == _dump(b) == GOLDEN_OFF


def test_flag_off_byte_identical_manual(pc, tmp_path):
    img, _ = _files(tmp_path)
    out = pc.recognize_given_boxes(img, DET[:2])
    assert out == GOLDEN_MANUAL_OFF
    assert json.dumps(out, ensure_ascii=False) == json.dumps(GOLDEN_MANUAL_OFF, ensure_ascii=False)
    assert "max_tokens" not in pc.log.recognize[0]["kw"]


def test_flag_off_real_recognize_boxes_call_unchanged(monkeypatch):
    """Настоящий recognize_boxes: при max_tokens=None Surya зовётся прежними kwargs."""
    pytest.importorskip("cv2")
    pytest.importorskip("PIL")
    sys.modules.pop("modules.ocr.recognize_surya", None)
    rs = importlib.import_module("modules.ocr.recognize_surya")
    calls = []

    def rec(imgs, **kw):
        calls.append(kw)
        ln = types.SimpleNamespace(text="A1", confidence=0.9)
        return [types.SimpleNamespace(text_lines=[ln]) for _ in imgs]

    bgr = np.full((100, 200, 3), 255, np.uint8)
    rs.recognize_boxes(rec, bgr, [[10, 10, 80, 30]])
    rs.recognize_boxes(rec, bgr, [[10, 10, 80, 30]], max_tokens=64)
    assert sorted(calls[0]) == ["drop_repeated_text", "math_mode", "polygons"]
    assert calls[1]["max_tokens"] == 64
    assert {k: v for k, v in calls[1].items() if k != "max_tokens"}.keys() == calls[0].keys()


# --- 1) двойники ----------------------------------------------------------------

@pytest.mark.parametrize("raw, fixed", [
    ("ΤΚ-101", "TK-101"),              # одни греческие -> латиница
    ("10LАB20АА001", "10LAB20AA001"),  # KKS: L решает -> латиница
    ("Т1-ПД-585", "Т1-ПД-585"),        # чистая кириллица не трогается
    ("T1-ПД-585", "Т1-ПД-585"),        # латинская T в кириллическом коде
    ("ΤΙ-ΠΔ-585", "ΤΙ-ΠΔ-585".replace("Τ", "T").replace("Ι", "I")),  # Π/Δ без лат. двойника
    ("ΠД-6Ο1Ρ", "ПД-6О1Р"),            # Д решает -> кириллица, Π/Ο/Ρ -> П/О/Р
    ("Ø25", "Ø25"),
    ("Φ50", "Φ50"),                    # знак диаметра не трогаем
    ("AB  ТК", "AB  ТК"),              # пробелы как были; слова без перевеса не трогаем
    ("", ""),
    ("12-34", "12-34"),
])
def test_normalize_homoglyphs(raw, fixed):
    from modules.ocr.ocr_fixes import normalize_homoglyphs
    assert normalize_homoglyphs(raw) == fixed


def test_homoglyph_fix_before_junk_reason():
    from modules.ocr.ocr_fixes import normalize_homoglyphs
    from modules.ocr.text_filter import junk_reason
    assert junk_reason("ΡΤΚ-101") == "foreign_script"
    assert junk_reason(normalize_homoglyphs("ΡΤΚ-101")) is None
    # настоящий мусор остаётся мусором
    assert junk_reason(normalize_homoglyphs("ΣΣΣ")) is not None


# --- 2)+3) флаг вкл ----------------------------------------------------------------

def test_flag_on_auto(pc, tmp_path):
    img, model = _files(tmp_path)
    # повёрнутый лист: W×H -> H×W. Рамки в повёрнутых координатах:
    #  a) горизонталь в повёрнутом = вертикаль в листе, свободное место -> берём;
    #  b) поверх уже найденной вертикали [500,100,520,200] -> отсев covered;
    #  c) квадрат -> отсев not_vertical.
    ra = [H - 300, 40, H - 200, 60]       # лист: x 40..60, y 200..300
    rb = [H - 200, 500, H - 100, 520]     # лист: x 500..520, y 100..200
    rc = [100, 300, 130, 330]
    pc.state["rot"] = [ra, rb, rc]
    res = pc.run_ocr_pipeline_clean(img, tmp_path / "out", model, code_fixes=True)

    assert [p["shape"] for p in pc.log.predict] == [(H, W), (W, H)]
    assert pc.log.predict[0]["model"] is pc.log.predict[1]["model"]
    assert pc.log.recognize[0]["kw"]["max_tokens"] == 64
    texts = {tuple(t["bbox"]): t["text"] for t in res["target"]}
    assert texts[(10, 10, 110, 30)] == "PTK-101"
    assert texts[(200, 50, 300, 70)] == "10LAB20AA001"
    assert texts[(40, 200, 60, 300)] == "ROT-7"
    assert (500, 100, 520, 200) not in texts          # мусор ΣΣΣ
    cf = res["stats"]["code_fixes"]
    assert cf["rotated_pass"] == {"raw": 3, "kept": 1, "not_vertical": 1, "covered": 1}
    assert cf["homoglyph_fixed"] == 2
    assert cf["max_tokens"] == 64


def test_flag_on_manual(pc, tmp_path):
    img, _ = _files(tmp_path)
    out = pc.recognize_given_boxes(img, DET[:2], code_fixes=True)
    assert [o["text"] for o in out] == ["PTK-101", "10LAB20AA001"]
    assert [o["junk"] for o in out] == [None, None]
    assert pc.log.recognize[0]["kw"]["max_tokens"] == 64
    assert pc.log.predict == []                        # второго прохода в ручном нет


def test_unrotate_box_real_pixels():
    """Геометрия обратного поворота — на настоящих пикселях (cv2.rotate)."""
    cv2 = pytest.importorskip("cv2")
    if isinstance(cv2, MagicMock):
        pytest.skip("cv2 подменён")
    from modules.ocr.ocr_fixes import unrotate_box
    img = np.zeros((H, W), np.uint8)
    img[200:300, 40:60] = 255                          # x 40..60, y 200..300
    rot = cv2.rotate(img, cv2.ROTATE_90_CLOCKWISE)
    ys, xs = np.nonzero(rot)
    rbox = [xs.min(), ys.min(), xs.max() + 1, ys.max() + 1]
    assert unrotate_box(rbox, H) == [40, 200, 60, 300]


# --- флаг проекта --------------------------------------------------------------

def _loader(tmp_path, ocr_yaml: str):
    pytest.importorskip("yaml")
    from app.services.project_loader import ProjectLoader
    d = tmp_path / "cfg"
    d.mkdir(exist_ok=True)
    (d / "p.yaml").write_text(
        "project:\n  code: p\n  name: p\nclasses: []\n" + ocr_yaml, encoding="utf-8")
    return ProjectLoader(configs_dir=d)


def test_project_flag_default_off(tmp_path):
    assert _loader(tmp_path, "").load("p").ocr.code_fixes is False
    assert _loader(tmp_path, "ocr:\n  enabled: true\n").load("p").ocr.code_fixes is False


def test_project_flag_on(tmp_path):
    assert _loader(tmp_path, "ocr:\n  code_fixes: true\n").load("p").ocr.code_fixes is True


@pytest.mark.parametrize("bad", ['"false"', "'true'", "0", "1", "off_by_one"])
def test_project_flag_strict(tmp_path, bad):
    """Строка "false" в кавычках не должна молча включать лечение."""
    with pytest.raises(ValueError, match="code_fixes"):
        _loader(tmp_path, f"ocr:\n  code_fixes: {bad}\n").load("p")


def test_battle_project_flag_off():
    """Боевой проект флаг не включает — без явного решения выход прежний."""
    pytest.importorskip("yaml")
    from pathlib import Path
    from app.services.project_loader import ProjectLoader
    cfg = ProjectLoader(configs_dir=Path("configs/projects")).load("thermohydraulics")
    assert cfg is not None and cfg.ocr.code_fixes is False


# --- ревью Fable R1: составная строка через -, / --------------------------------------

@pytest.mark.parametrize("raw", [
    "РУ-10kV", "НАСОС/PUMP", "СТО-NPP", "ВОДА/WATER", "ПАР-DN50",
])
def test_review_r1_cyrillic_piece_stays_cyrillic(raw):
    """Верно распознанная кириллица в куске между разделителями не переписывается
    латиницей из-за перевеса латинского куска той же строки."""
    from modules.ocr.ocr_fixes import normalize_homoglyphs
    assert normalize_homoglyphs(raw) == raw


@pytest.mark.parametrize("raw, fixed", [
    ("НАСОС/PUMР", "НАСОС/PUMP"),      # смешение внутри куска лечится по куску
    ("ВОДA/WATER", "ВОДА/WATER"),
])
def test_review_r1_mixed_piece_still_fixed(raw, fixed):
    from modules.ocr.ocr_fixes import normalize_homoglyphs
    assert normalize_homoglyphs(raw) == fixed


# --- ревью Fable R2: один предикат вертикальности ------------------------------------

def test_review_r2_filter_rotated_agrees_with_crop_oriented():
    """[871.5, 10, 900, 30] в повёрнутом листе (H=1000) -> [10, 100, 30, 128.5]:
    по дробным h=28.5 > 1.4*20, но кроп (после int) [10,100,30,128] не повернётся.
    Отсев второго прохода обязан решать так же, как _crop_oriented."""
    from modules.ocr.ocr_fixes import filter_rotated
    from modules.ocr.box_orient import is_vertical_box
    kept, why = filter_rotated([[871.5, 10.0, 900.0, 30.0]], [], 1000)
    assert kept == []
    assert why["not_vertical"] == 1
    assert is_vertical_box([10.0, 100.0, 30.0, 128.5]) is False
    # явно вертикальная — по-прежнему берётся
    kept, _ = filter_rotated([[860.0, 10.0, 900.0, 30.0]], [], 1000)
    assert kept == [[10.0, 100.0, 30.0, 140.0]]
    assert is_vertical_box(kept[0]) is True


def test_review_r2_crop_oriented_uses_shared_predicate(monkeypatch):
    """_crop_oriented поворачивает ровно тогда, когда is_vertical_box — истина."""
    import modules.ocr.recognize_surya as rs
    calls = []
    monkeypatch.setattr(rs.cv2, "rotate", lambda img, code: calls.append(code) or img)
    bgr = np.full((300, 300, 3), 255, np.uint8)
    for box, vert in (([10.0, 100.0, 30.0, 128.5], False), ([10.0, 100.0, 30.0, 129.0], True),
                      ([10, 10, 80, 30], False), ([10, 10, 30, 80], True)):
        calls.clear()
        assert rs._crop_oriented(bgr, box, 0.0, False) is not None
        assert rs.is_vertical_box(box) is vert
        assert bool(calls) is vert, box
