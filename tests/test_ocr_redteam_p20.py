# -*- coding: utf-8 -*-
"""Red-team всего диффа road/sw-ocr: П45 (модели OCR в памяти процесса) + п. 20
(лечение OCR кодом под флагом `ocr.code_fixes`).

Каждый тест — попытка пробоя. Те, что покраснели до починки, помечены в docstring
«КРАСНЫЙ ДО ПОЧИНКИ» с коммитом починки (см. SWARM_REPORT.md, раздел Red-team).
"""
import importlib
import json
import random
import subprocess
import sys
import textwrap
import types
from pathlib import Path
from unittest.mock import MagicMock

import pytest

np = pytest.importorskip("numpy")

sys.path.insert(0, str(Path(__file__).parent))
from test_ocr_code_fixes import DET, H, W, _dump, _files, pc  # noqa: E402,F401

ROOT = Path(__file__).resolve().parents[1]


# --- пустой лист ------------------------------------------------------------------

@pytest.mark.parametrize("flag", [False, True])
def test_rt_empty_sheet_auto(pc, tmp_path, monkeypatch, flag):
    """Ни одной рамки ни в одном проходе — пустой результат, без падения."""
    import modules.ocr.text_detect_yolo as td
    monkeypatch.setattr(td, "predict_tiled", lambda *a, **k: [])
    monkeypatch.setattr(pc, "predict_tiled", lambda *a, **k: [])
    res = pc.run_ocr_pipeline_clean(img := _files(tmp_path)[0], tmp_path / "o",
                                    tmp_path / "best.pt", code_fixes=flag)
    assert img.exists()
    assert res["target"] == [] and res["stats"]["boxes_kept"] == 0
    if flag:
        assert res["stats"]["code_fixes"]["rotated_pass"]["raw"] == 0


@pytest.mark.parametrize("flag", [False, True])
def test_rt_empty_sheet_manual(pc, tmp_path, flag):
    img, _ = _files(tmp_path)
    assert pc.recognize_given_boxes(img, [], code_fixes=flag) == []
    assert pc.log.recognize == []


def test_rt_empty_sheet_real_detector_and_rotation():
    """Настоящие predict_tiled + cv2.rotate на белом листе и на листе меньше тайла."""
    cv2 = pytest.importorskip("cv2")
    from modules.ocr import ocr_fixes
    from modules.ocr.text_detect_yolo import merge_overlap, predict_tiled

    class _Empty:
        def predict(self, patch, **kw):
            z = MagicMock()
            z.boxes.xyxy.cpu.return_value.numpy.return_value = np.zeros((0, 4))
            z.boxes.conf.cpu.return_value.numpy.return_value = np.zeros((0,))
            return [z]

    for shape in [(2000, 3000, 3), (20, 20, 3), (1, 1, 3)]:
        bgr = np.full(shape, 255, np.uint8)
        kept, st = ocr_fixes.rotated_pass_boxes(
            _Empty(), bgr, [], predict_tiled=predict_tiled, merge_overlap=merge_overlap,
            tile=1280, overlap=256, conf=0.3, device="cpu", merge=True)
        assert kept == [] and st["raw"] == 0
    assert cv2 is not None


# --- подмена весов поверх (П45) при втором проходе (п. 20) ---------------------------

def test_rt_weights_swapped_between_passes(pc, tmp_path):
    """Веса подменили посреди листа: оба прохода — одной моделью, sha в метриках — её;
    следующий лист перечитывает новые веса."""
    img, model = _files(tmp_path)
    orig = pc.predict_tiled

    def _swap_after_first(m, bgr, *a):
        out = orig(m, bgr, *a)
        if len(pc.log.predict) == 1:
            model.write_bytes(b"weights-v2-longer")
        return out

    pc.predict_tiled = _swap_after_first
    pc.run_ocr_pipeline_clean(img, tmp_path / "o", model, code_fixes=True)
    assert pc.log.predict[0]["model"] is pc.log.predict[1]["model"]
    import hashlib
    assert pc.loaded_model_info()["yolo_text"]["sha256"] == hashlib.sha256(b"weights-v1").hexdigest()

    pc.run_ocr_pipeline_clean(img, tmp_path / "o", model, code_fixes=True)
    assert pc.log.predict[2]["model"] is not pc.log.predict[0]["model"]
    assert pc.loaded_model_info()["yolo_text"]["sha256"] == \
        hashlib.sha256(b"weights-v2-longer").hexdigest()


# --- два процесса ----------------------------------------------------------------

_CHILD = textwrap.dedent(r'''
    import hashlib, json, sys, types, time
    from unittest.mock import MagicMock
    sys.path.insert(0, sys.argv[1])
    ul = types.ModuleType("ultralytics")
    class _YOLO:
        def __init__(self, p): self.blob = open(p, "rb").read()
    ul.YOLO = _YOLO
    sys.modules["ultralytics"] = ul
    sys.modules["cv2"] = MagicMock()
    rs = types.ModuleType("modules.ocr.recognize_surya")
    rs.load_surya_recognizer = lambda: object()
    rs.recognize_boxes = lambda rec, bgr, boxes, **kw: [("A", 1.0) for _ in boxes]
    sys.modules["modules.ocr.recognize_surya"] = rs
    from modules.ocr import pipeline_clean as pc
    model = sys.argv[2]
    out = []
    for line in sys.stdin:                      # команда родителя -> загрузка
        m = pc.get_yolo_text_model(model, "cpu")
        out.append(hashlib.sha256(m.blob).hexdigest() ==
                   pc.loaded_model_info()["yolo_text"]["sha256"])
        out.append(pc.loaded_model_info()["yolo_text"]["sha256"])
        print(json.dumps(out[-2:]), flush=True)
''')


@pytest.mark.skipif(sys.platform == "win32", reason="на win32 подмену «тот же размер + mtime» не видно: st_ctime на NTFS — время создания, inode при записи на месте прежний; сервер и воркер — Linux (сводка роя 07.12)")
def test_rt_two_processes_see_replaced_weights(tmp_path):
    """Два воркера держат модель; веса подменили поверх (os.replace и cp -p) —
    каждый на следующем листе перечитывает их, sha в метриках = реально загруженный."""
    import hashlib
    import os
    script = tmp_path / "child.py"
    script.write_text(_CHILD, encoding="utf-8")
    model = tmp_path / "best.pt"
    model.write_bytes(b"v1" * 10)
    procs = [subprocess.Popen([sys.executable, "-X", "utf8", str(script), str(ROOT), str(model)],
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
             for _ in range(2)]

    def ask(p):
        p.stdin.write("go\n")
        p.stdin.flush()
        return json.loads(p.stdout.readline())

    try:
        sha1 = hashlib.sha256(b"v1" * 10).hexdigest()
        assert [ask(p) for p in procs] == [[True, sha1]] * 2
        # подмена 1: атомарная замена (новый inode)
        tmp = tmp_path / "best.pt.new"
        tmp.write_bytes(b"v2" * 10)
        os.replace(tmp, model)
        sha2 = hashlib.sha256(b"v2" * 10).hexdigest()
        assert [ask(p) for p in procs] == [[True, sha2]] * 2
        # подмена 2: запись на месте того же размера с возвратом mtime (cp -p)
        st = model.stat()
        model.write_bytes(b"v3" * 10)
        os.utime(model, ns=(st.st_atime_ns, st.st_mtime_ns))
        sha3 = hashlib.sha256(b"v3" * 10).hexdigest()
        assert [ask(p) for p in procs] == [[True, sha3]] * 2
    finally:
        for p in procs:
            p.stdin.close()
            p.wait(timeout=30)


# --- ручной и автоматический путь согласны -------------------------------------------

@pytest.mark.parametrize("flag", [False, True])
def test_rt_manual_and_auto_same_text(pc, tmp_path, flag):
    img, model = _files(tmp_path)
    auto = pc.run_ocr_pipeline_clean(img, tmp_path / "o", model, code_fixes=flag)
    manual = pc.recognize_given_boxes(img, [t["bbox"] for t in auto["target"]],
                                      code_fixes=flag)
    assert [t["text"] for t in auto["target"]] == [m["text"] for m in manual]


def _task_env(monkeypatch, tmp_path, flag_value):
    pytest.importorskip("celery")
    uid = "e1c0a5aa-1111-2222-3333-444455556666"
    (tmp_path / uid / "original").mkdir(parents=True)
    (tmp_path / uid / "original" / "image.png").write_bytes(b"x")
    monkeypatch.setenv("STORAGE_PATH", str(tmp_path))
    import worker.tasks.ocr as task_module
    import worker.utils.device as dev
    monkeypatch.setattr(dev, "resolve_device", lambda: "cpu")
    monkeypatch.setattr(dev, "apply_torch_device_env", lambda: "cpu")
    monkeypatch.setattr(task_module, "_diagram_project_code", lambda u: "p")
    import app.services.project_loader as pl

    class _L:
        def load(self, code):
            cfg = MagicMock()
            cfg.ocr.code_fixes = flag_value
            return cfg

    monkeypatch.setattr(pl, "get_project_loader", lambda: _L())
    return uid, task_module


def test_rt_manual_task_reads_project_flag(pc, tmp_path, monkeypatch):
    uid, task_module = _task_env(monkeypatch, tmp_path, True)
    out = task_module.task_recognize_boxes.run(uid, [DET[0]])
    assert out[0]["text"] == "PTK-101"
    assert pc.log.recognize[-1]["kw"]["max_tokens"] == 64


@pytest.mark.parametrize("value", [MagicMock(), "false", 1, "yes"])
def test_rt_truthy_non_bool_flag_stays_off(pc, tmp_path, monkeypatch, value):
    """КРАСНЫЙ ДО ПОЧИНКИ: флаг, пришедший не настоящим True (заглушка конфига,
    строка "false" мимо загрузчика), включал лечение по truthiness —
    `bool(pc.ocr.code_fixes)`. Флаг выкл обязан значить прежний выход."""
    uid, task_module = _task_env(monkeypatch, tmp_path, value)
    assert task_module.ocr_code_fixes("p") is False
    out = task_module.task_recognize_boxes.run(uid, [DET[0]])
    assert out[0]["text"] == "ΡΤΚ-101"
    assert "max_tokens" not in pc.log.recognize[-1]["kw"]


# --- нормализация двойников: устойчивость --------------------------------------------

def test_rt_homoglyphs_idempotent_random():
    """КРАСНЫЙ ДО ПОЧИНКИ: слово с равным числом лат./кир. букв и греческим двойником
    («TКΟ»): первый проход переводил Ο в латиницу по умолчанию, это ломало равенство,
    и второй проход переводил уже К. Нормализация обязана сходиться за один вызов —
    иначе ручной повтор распознавания и авто дают разный текст на одном теге."""
    from modules.ocr.ocr_fixes import normalize_homoglyphs
    alphabet = "ATKOPCEXHMBYaoepcxyАТКОРСЕХНМВУаоерсхуΑΤΚΟΡΕΧΗΜΒΥΙΖΝΠΓΛαοκρχτνLDNДПЛЖ01- "
    rng = random.Random(20)
    for _ in range(20000):
        s = "".join(rng.choice(alphabet) for _ in range(rng.randint(0, 8)))
        once = normalize_homoglyphs(s)
        assert normalize_homoglyphs(once) == once, (s, once)
        assert len(once) == len(s)


def test_rt_homoglyphs_keep_diameter_and_digits():
    from modules.ocr.ocr_fixes import normalize_homoglyphs
    for s in ["Φ50", "Ø25", "∅10", "№8", "0O0", "З3"]:
        out = normalize_homoglyphs(s)
        assert [c for c in out if not c.isalpha()] == [c for c in s if not c.isalpha()]
        assert "Φ" not in s or "Φ" in out


# --- флаг выкл ≠ старое: ключи stats и вызовы --------------------------------------

def test_rt_flag_off_stats_keys_and_order(pc, tmp_path):
    img, model = _files(tmp_path)
    res = pc.run_ocr_pipeline_clean(img, tmp_path / "o", model)
    assert list(res) == ["profile", "target", "secondary", "stats"]
    assert list(res["stats"]) == ["boxes_detected", "boxes_merged", "boxes_kept",
                                  "boxes_junk", "boxes_dup", "time_det_sec",
                                  "time_rec_sec", "time_total_sec"]


def test_rt_flag_off_never_imports_fixes(pc, tmp_path, monkeypatch):
    """Флаг выкл: модуль лечения не грузится вовсе — сломанный ocr_fixes не трогает
    боевой путь."""
    broken = types.ModuleType("modules.ocr.ocr_fixes")

    def __getattr__(name):
        raise AssertionError(f"ocr_fixes.{name} при выключенном флаге")

    broken.__getattr__ = __getattr__
    monkeypatch.setitem(sys.modules, "modules.ocr.ocr_fixes", broken)
    img, model = _files(tmp_path)
    from test_ocr_code_fixes import GOLDEN_OFF
    assert _dump(pc.run_ocr_pipeline_clean(img, tmp_path / "o", model)) == GOLDEN_OFF
    pc.recognize_given_boxes(img, DET[:1])
