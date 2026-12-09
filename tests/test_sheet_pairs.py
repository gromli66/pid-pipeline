# -*- coding: utf-8 -*-
"""Пары «до/после» (Ф1-Д.1 + 6.1, 6.2, 6.4, 6.6) и флаги «проверен полностью» (Ф1-Д.3).

Решения Максима 20.10 (Q2, Q3; RT16-С15, RT16-С16), 15.10 (архива версий нет):
  * «до» пишет воркер при записи выхода автомата — с версией кода и sha весов;
  * «после» — одна функция для всех дверей «Подтвердить» + сторож, что каждая
    дверь её зовёт;
  * откат снимает флаги слоёв после точки отката; пара проверенного поколения
    (`pairs/<поколение>/`) откат переживает, рабочие снимки — нет;
  * флаг ставит только оператор (эндпоинт), не задача.

Ожидания — литералы, снятые с решений плана, а не вычисленные из проверяемых таблиц.
"""
import ast
import asyncio
import hashlib
import json
import pathlib

import pytest
from fastapi import HTTPException

import app.services.storage as storage_mod
from app.models import DiagramStatus
from app.services import sheet_pairs

from tests.test_rollback_endpoint import FakeDB, UID, _diagram, _rollback, layout  # noqa: F401

REPO = pathlib.Path(__file__).resolve().parents[1]


@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.setattr(storage_mod.settings, "STORAGE_PATH", str(tmp_path))
    img = tmp_path / str(UID) / "original" / "image.png"
    img.parent.mkdir(parents=True)
    img.write_bytes(b"sheet pixels v1")
    return tmp_path


def _put(root, rel, text):
    p = root / str(UID) / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")
    return p


def _meta(root, stage, side):
    return json.loads((root / str(UID) / "snapshots" / stage / side / "snapshot.json")
                      .read_text(encoding="utf-8"))


# ── Ф1-Д.1: «до» пишет воркер и не меняется после правки ──────────────────

def test_before_written_by_worker_and_untouched_by_edit(store, tmp_path):
    weights = tmp_path / "w.pt"
    weights.write_bytes(b"weights")
    _put(store, "graph/graph.json", '{"auto": 1}')
    sheet_pairs.snapshot_before(UID, "graph", weights={"m": weights})

    # оператор правит, сохраняет дважды, подтверждает
    _put(store, "graph/graph_validated.json", '{"operator": 1, "nodes": [{"id": "n9"}]}')
    sheet_pairs.count_edit(UID, "graph")
    sheet_pairs.count_edit(UID, "graph")
    sheet_pairs.record_after(UID, "graph", "test.door", _diagram("validated_graph"))

    snap = store / str(UID) / "snapshots" / "graph"
    assert (snap / "before" / "graph.json").read_text(encoding="utf-8") == '{"auto": 1}'
    assert "operator" in (snap / "after" / "graph_validated.json").read_text(encoding="utf-8")
    before = _meta(store, "graph", "before")
    assert before["code_version"]
    assert before["weights"]["m"]["sha256"] == hashlib.sha256(b"weights").hexdigest()
    after = _meta(store, "graph", "after")
    assert after["edits"]["saves"] == 2
    assert after["confirmed_without_edits"] is False       # 6.1: узел добавлен
    assert before["image_sha256"] == hashlib.sha256(b"sheet pixels v1").hexdigest()
    assert after["door"] == "test.door"


def test_confirmed_without_edits(store):
    """6.1: подтвердил, ничего не сохранив, — «проверил и согласился»."""
    _put(store, "contours/contours_auto.json", "{}")
    sheet_pairs.snapshot_before(UID, "contours")
    _put(store, "contours/contours_validated.json", "{}")
    sheet_pairs.record_after(UID, "contours", "test.door", _diagram("contours_validated"))
    assert _meta(store, "contours", "after")["confirmed_without_edits"] is True


def test_new_automaton_run_resets_edit_counters(store):
    """6.6: счётчики правок — от последнего выхода автомата."""
    _put(store, "graph/graph.json", "{}")
    sheet_pairs.count_edit(UID, "graph")
    sheet_pairs.snapshot_before(UID, "graph")
    assert not (store / str(UID) / "snapshots" / "graph" / "edits.json").exists()


def test_detection_compared_by_boxes(store):
    """Детекцию правят в CVAT, мимо сервера: «без правок» — по рамкам с допуском,
    в одном пространстве классов (таблица YOLO → класс проекта)."""
    # «до» — индексы модели: 0, 1 и 7 (7 в CVAT не уходит)
    _put(store, "detection/yolo_predicted.txt",
         "0 0.5 0.5 0.1 0.1\n1 0.2 0.2 0.1 0.1\n7 0.9 0.9 0.01 0.01\n")
    sheet_pairs.snapshot_before(UID, "detection")
    _put(store, "detection/coco_validated.json", "{}")
    mapping = {0: 4, 1: 2}       # YOLO → индекс класса проекта (category_id - 1)
    # путь через CVAT: другой порядок и шум ~1e-6
    _put(store, "detection/yolo_validated.txt",
         "2 0.200001 0.2 0.1 0.099999\n4 0.5 0.500002 0.1 0.1\n")
    sheet_pairs.record_after(UID, "detection", "t", _diagram("validated_bbox"),
                             class_mapping=mapping)
    after = _meta(store, "detection", "after")
    assert after["confirmed_without_edits"] is True
    assert after["diff"]["unmapped_before"] == 1
    # без таблицы классов — не «без правок», а «сравнить нечем»
    sheet_pairs.record_after(UID, "detection", "t", _diagram("validated_bbox"))
    assert _meta(store, "detection", "after")["confirmed_without_edits"] is None
    # рамку сдвинули на 0.001 листа — правка (округление до 3 знаков её съедало)
    _put(store, "detection/yolo_validated.txt",
         "2 0.2 0.2 0.1 0.1\n4 0.501 0.5 0.1 0.1\n")
    sheet_pairs.record_after(UID, "detection", "t", _diagram("validated_bbox"),
                             class_mapping=mapping)
    assert _meta(store, "detection", "after")["confirmed_without_edits"] is False


def test_snapshot_failure_does_not_raise(store, monkeypatch):
    """Сбой диска при снимке — лог, а не отказ этапа или двери."""
    _put(store, "graph/graph.json", "{}")
    _put(store, "graph/graph_validated.json", "{}")

    def boom(*a, **k):
        raise OSError("диск полон")

    monkeypatch.setattr(sheet_pairs.shutil, "copyfile", boom)
    assert sheet_pairs.snapshot_before(UID, "graph") is None
    assert sheet_pairs.record_after(UID, "graph", "t", None) is None


def test_fxml_graph_snapshot(store):
    """6.2: граф, ушедший в FXML, — снимок из памяти задачи экспорта."""
    d = _diagram("completed")
    d.generation = 3
    d.verified_graph = True
    sheet_pairs.snapshot_fxml(UID, {"nodes": [{"id": "n1"}]}, diagram=d, extra={"input": "x"})
    snap = store / str(UID) / "snapshots" / "fxml" / "after" / "graph_fxml.json"
    assert json.loads(snap.read_text(encoding="utf-8")) == {"nodes": [{"id": "n1"}]}
    # слой уже отмечен — пара обновлена в pairs/<поколение>/
    assert (store / str(UID) / "pairs" / "3" / "fxml" / "after" / "graph_fxml.json").exists()


# ── RT16-С15: каждая дверь «Подтвердить» зовёт ОДНУ функцию «после» ───────

#: Двери «Подтвердить» (литерально, по коду 08.12): модуль → {функция: этап}.
DOORS = {
    "app/api/cvat.py": {"fetch_cvat_annotations": "detection"},
    "app/api/validation.py": {"complete_mask_validation": "masks",
                              "complete_junction_validation": "junction",
                              "complete_simple_graph_validation": "graph",
                              "complete_graph_validation": "graph"},
    "app/api/contours.py": {"auto_accept_contours": "contours",
                            "complete_contour_validation": "contours"},
    "app/api/ocr.py": {"apply_ocr_binding": "binding"},
}
#: Статусы «подтверждено»: функция модулей дверей, которая их ставит, — дверь.
CONFIRMED = {"VALIDATED_BBOX", "VALIDATED_MASKS", "VALIDATED_JUNCTIONS",
             "VALIDATED_GRAPH", "CONTOURS_VALIDATED", "OCR_BOUND"}
#: Ставят такой статус, но дверью не являются — с причиной.
NOT_DOORS = {
    ("app/api/contours.py", "_accept_contours"): "помощник обеих дверей контуров",
}


def _functions(path):
    tree = ast.parse((REPO / path).read_text(encoding="utf-8"))
    return {n.name: n for n in ast.walk(tree)
            if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}


def _after_calls(fn):
    """Этапы, с которыми функция зовёт `sheet_pairs.(a)record_after`."""
    stages = []
    for node in ast.walk(fn):
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                and node.func.attr in ("record_after", "arecord_after")
                and len(node.args) >= 2 and isinstance(node.args[1], ast.Constant)):
            stages.append(node.args[1].value)
    return stages


@pytest.mark.parametrize("path,name,stage",
                         [(p, n, s) for p, fs in DOORS.items() for n, s in fs.items()])
def test_every_confirm_door_records_after(path, name, stage):
    fn = _functions(path)[name]
    assert stage in _after_calls(fn), f"{path}::{name} не зовёт record_after('{stage}')"


def test_door_list_is_complete():
    """Новая дверь, ставящая «подтверждено», без снимка «после» — краснеет здесь."""
    for path in DOORS:
        for name, fn in _functions(path).items():
            sets = {n.value.attr for n in ast.walk(fn)
                    if isinstance(n, ast.Assign)
                    and any(isinstance(t, ast.Attribute) and t.attr == "status" for t in n.targets)
                    and isinstance(n.value, ast.Attribute) and n.value.attr in CONFIRMED}
            if sets and (path, name) not in NOT_DOORS:
                assert name in DOORS[path], f"{path}::{name} ставит {sets} — дверь без снимка?"


def test_only_one_after_function():
    """«После» пишет только `record_after` (+ снимок FXML из задачи экспорта)."""
    src = (REPO / "app/services/sheet_pairs.py").read_text(encoding="utf-8")
    tree = ast.parse(src)
    writers = {n.name for n in ast.walk(tree) if isinstance(n, ast.FunctionDef)
               and "AFTER" in ast.unparse(n) and "_write_json" in ast.unparse(n)}
    assert writers <= {"record_after", "snapshot_fxml"}, writers


#: Задачи воркера, пишущие «до» (литерально): файл → этап.
WORKER_BEFORE = {
    "worker/tasks/detection.py": "detection",
    "worker/tasks/segmentation.py": "masks",
    "worker/tasks/junction.py": "junction",
    "worker/tasks/graph.py": "graph",
    "worker/tasks/contours.py": "contours",
    "worker/tasks/ocr.py": "binding",
}


@pytest.mark.parametrize("path,stage", sorted(WORKER_BEFORE.items()))
def test_worker_writes_before(path, stage):
    tree = ast.parse((REPO / path).read_text(encoding="utf-8"))
    stages = [n.args[1].value for n in ast.walk(tree)
              if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
              and n.func.attr == "snapshot_before" and len(n.args) >= 2
              and isinstance(n.args[1], ast.Constant)]
    assert stage in stages


def test_detection_after_is_taken_before_direction_is_queued():
    """6.4: «после» детекции — ДО постановки сегментации (она ставит направления)."""
    src = ast.unparse(_functions("app/api/cvat.py")["fetch_cvat_annotations"])
    assert src.index("arecord_after") < src.index("dispatch_segmentation(")


def test_graph_after_is_taken_before_ocr_safety_merge():
    src = ast.unparse(_functions("app/api/validation.py")["complete_simple_graph_validation"])
    assert src.index("arecord_after") < src.index("merge_ocr_result_into_graph")


# ── Ф1-Д.3: флаг ставит только оператор ────────────────────────────────────

def test_only_operator_endpoint_sets_flags():
    columns = {"verified_detection", "verified_graph", "verified_binding"}
    allowed = {"app/api/verified.py", "app/services/sheet_pairs.py"}
    for pattern in ("app/**/*.py", "worker/**/*.py", "modules/**/*.py"):
        for path in REPO.glob(pattern):
            rel = path.relative_to(REPO).as_posix()
            src = path.read_text(encoding="utf-8")
            if not columns & set(src.split()) and not any(c in src for c in columns):
                continue
            if rel in allowed or rel.startswith("app/models/"):
                continue
            tree = ast.parse(src)
            for node in ast.walk(tree):
                targets = node.targets if isinstance(node, ast.Assign) else []
                for t in targets:
                    assert not (isinstance(t, ast.Attribute) and t.attr in columns), (
                        f"{rel}: флаг «проверен полностью» пишет не оператор")
                if isinstance(node, ast.Call) and getattr(node.func, "id", None) == "setattr":
                    assert not (len(node.args) > 1 and isinstance(node.args[1], ast.Constant)
                                and node.args[1].value in columns), rel


def _set(diagram, layer, value, db=None):
    from app.api.verified import set_verified
    db = db or FakeDB(diagram)
    return asyncio.run(set_verified(UID, layer, value=value, db=db)), db


def _confirmed_graph(store):
    for rel in ("graph/graph.json",):
        _put(store, rel, "{}")
    sheet_pairs.snapshot_before(UID, "graph")
    _put(store, "graph/graph_validated.json", '{"op": 1}')
    sheet_pairs.record_after(UID, "graph", "t", None)


def test_verify_refused_before_confirm(store):
    with pytest.raises(HTTPException) as exc:
        _set(_diagram("validating_graph"), "graph", True)
    assert exc.value.status_code == 409
    with pytest.raises(HTTPException) as exc:
        _set(_diagram("error"), "graph", True)
    assert exc.value.status_code == 409


def test_verify_freezes_pair_and_unverify_drops_it(store):
    _confirmed_graph(store)
    d = _diagram("ocr_bound")
    d.generation = 2
    result, db = _set(d, "graph", True)
    assert d.verified_graph is True and db.commits == 1
    assert result["verified"]["graph"] is True
    pair = store / str(UID) / "pairs" / "2"
    assert (pair / "graph" / "before" / "graph.json").exists()
    assert (pair / "graph" / "after" / "graph_validated.json").read_text(encoding="utf-8") == '{"op": 1}'
    verified = json.loads((pair / "verified.json").read_text(encoding="utf-8"))
    assert verified["layers"]["graph"]["verified"] is True

    _set(d, "graph", False)
    assert d.verified_graph is False
    assert not (pair / "graph").exists()
    assert json.loads((pair / "verified.json").read_text(encoding="utf-8"))["layers"]["graph"][
        "verified"] is False


def test_verify_backfills_after_for_old_sheets(store):
    """Лист подтверждён до снимков: «после» снимается при отметке, «до» нет."""
    _put(store, "detection/coco_validated.json", "{}")
    _put(store, "detection/yolo_validated.txt", "")
    d = _diagram("built")
    _set(d, "detection", True)
    after = _meta(store, "detection", "after")
    assert after["door"] == "verified.backfill" and after["before_present"] is False
    assert (store / str(UID) / "pairs" / "0" / "detection" / "after" / "coco_validated.json").exists()


def test_verify_refused_without_files(store):
    """OCR выключен — привязки нет: отмечать нечего."""
    with pytest.raises(HTTPException) as exc:
        _set(_diagram("completed"), "binding", True)
    assert exc.value.status_code == 409


class _CommitFails(FakeDB):
    async def commit(self):
        raise RuntimeError("обрыв соединения с PG")


def test_verify_commit_failure_drops_pair(store):
    _confirmed_graph(store)
    d = _diagram("validated_graph")
    with pytest.raises(RuntimeError):
        _set(d, "graph", True, db=_CommitFails(d))
    assert not (store / str(UID) / "pairs" / "0" / "graph").exists()


# ── RT16-С16: откат снимает флаги после точки отката, пары живут ──────────

def _verified_everything(d):
    d.verified_detection = d.verified_graph = d.verified_binding = True


@pytest.mark.parametrize("target,left", [
    ("ocr_bound", {"detection", "graph", "binding"}),
    ("ocr_completed", {"detection", "graph"}),
    ("validated_graph", {"detection", "graph"}),
    ("built", {"detection"}),
    ("validated_bbox", {"detection"}),
    ("detected", set()),
    ("uploaded", set()),
])
def test_rollback_clears_flags_after_target(target, left, store, layout):
    d = _diagram("completed")
    _verified_everything(d)
    _rollback(d, target)
    got = {k for k, v in sheet_pairs.flags(d).items() if v}
    assert got == left


@pytest.mark.parametrize("target,left_snaps", [
    # «до» привязки — копия ocr_result, живёт с ним до п. 27а
    ("detected", {"binding/before/ocr_result.json", "binding/before/snapshot.json"}),
    # откат за рамку меняет пиксели — снимков прежней картинки не остаётся
    ("uploaded", set()),
])
def test_rollback_keeps_verified_pairs(target, left_snaps, store, layout):
    """Откат: рабочие снимки уходят, пара проверенного поколения — живёт."""
    _confirmed_graph(store)
    _put(store, "ocr/ocr_result.json", "{}")
    sheet_pairs.snapshot_before(UID, "binding")
    d = _diagram("completed")
    _set(d, "graph", True)
    pair = store / str(UID) / "pairs" / "0"
    kept = {p.relative_to(pair).as_posix() for p in pair.rglob("*") if p.is_file()}

    _rollback(d, target)

    assert d.verified_graph is None
    left_pair = {p.relative_to(pair).as_posix() for p in pair.rglob("*") if p.is_file()}
    assert left_pair == kept, "откат тронул пару проверенного поколения"
    snaps = store / str(UID) / "snapshots"
    left = {p.relative_to(snaps).as_posix() for p in snaps.rglob("*") if p.is_file()}         if snaps.exists() else set()
    assert left == left_snaps


def test_rollback_without_flag_takes_pair_with_generation(store, layout):
    """Лист без флага: пара текущего поколения уходит вместе с этапом."""
    _confirmed_graph(store)
    _rollback(_diagram("completed"), "validated_junctions")
    assert not (store / str(UID) / "snapshots" / "graph" / "before" / "graph.json").exists()
    assert not (store / str(UID) / "snapshots" / "graph" / "after" / "graph_validated.json").exists()
    assert not (store / str(UID) / "pairs").exists()


def test_cvat_reopen_clears_all_flags():
    from app.services.sheet_pairs import clear_verified_after
    d = _diagram("completed")
    _verified_everything(d)
    assert set(clear_verified_after(d, DiagramStatus.DETECTED)) == {"detection", "graph", "binding"}
    for path, needle in (("app/api/cvat.py", "clear_verified_after(diagram, DiagramStatus.DETECTED)"),
                         ("app/api/diagrams.py", "clear_verified_after(diagram, DiagramStatus.UPLOADED)")):
        assert needle in (REPO / path).read_text(encoding="utf-8"), path


def test_rollback_table_has_no_pairs():
    import app.api.rollback as rb
    for paths in rb._ARTIFACT_FILES.values():
        assert all(not sub.startswith("pairs") for sub, _ in paths)
    assert "pairs" in rb._DIRS_KEPT_ON_ROLLBACK


# ── red-team 08.12 ─────────────────────────────────────────────────────────

GRAPH = {"nodes": [{"id": "n1", "type": "equipment", "class_name": "valve",
                    "bbox": [10, 20, 30, 40]},
                   {"id": "j1", "type": "junction", "bbox": [50, 50, 52, 52]}],
         "links": [{"id": "e1", "source": "n1", "target": "j1", "is_terminal": False,
                    "waypoints": [[25, 51]]}]}


def test_unconditional_saves_are_not_edits(store):
    """🟡4: клиент сохраняет безусловно перед каждой дверью и автосейвом —
    «без правок» судится по содержимому, а не по числу сохранений."""
    _put(store, "graph/graph.json", json.dumps(GRAPH))
    sheet_pairs.snapshot_before(UID, "graph")
    same = json.loads(json.dumps(GRAPH))
    same["graph"] = {"revision": 7}                     # служебное — сервер
    same["text_blocks"] = [{"id": "t1"}]                 # текстовый слой — OCR
    same["nodes"][0]["bbox"] = [10.4, 20, 30, 39.6]      # пересчёт float
    _put(store, "graph/graph_validated.json", json.dumps(same, indent=4))
    for _ in range(3):                                   # «Сохранить», автосейв, «Подтвердить»
        sheet_pairs.count_edit(UID, "graph")
    sheet_pairs.record_after(UID, "graph", "t", _diagram("validated_graph"))
    after = _meta(store, "graph", "after")
    assert after["saves"] == 3 and after["confirmed_without_edits"] is True

    moved = json.loads(json.dumps(same))
    moved["links"][0]["waypoints"] = [[25, 60]]          # оператор переложил излом
    _put(store, "graph/graph_validated.json", json.dumps(moved))
    sheet_pairs.record_after(UID, "graph", "t", _diagram("validated_graph"))
    assert _meta(store, "graph", "after")["diff"]["links_changed"] == 1


def test_masks_compared_by_pixels(store):
    """Маска, пересохранённая клиентом (другие байты PNG), — не правка."""
    cv2 = pytest.importorskip("cv2")
    np = pytest.importorskip("numpy")
    mask = np.zeros((40, 60), np.uint8)
    mask[10:20, 5:50] = 255
    d = store / str(UID) / "segmentation"
    d.mkdir(parents=True)
    cv2.imwrite(str(d / "pipe_mask.png"), mask, [cv2.IMWRITE_PNG_COMPRESSION, 1])
    sheet_pairs.snapshot_before(UID, "masks")
    cv2.imwrite(str(d / "pipe_mask_validated.png"), (mask > 0).astype(np.uint8),
                [cv2.IMWRITE_PNG_COMPRESSION, 9])
    sheet_pairs.record_after(UID, "masks", "t", _diagram("validated_masks"))
    assert _meta(store, "masks", "after")["confirmed_without_edits"] is True
    mask[30, 30] = 255
    cv2.imwrite(str(d / "pipe_mask_validated.png"), mask)
    sheet_pairs.record_after(UID, "masks", "t", _diagram("validated_masks"))
    after = _meta(store, "masks", "after")
    assert after["confirmed_without_edits"] is False and after["diff"]["changed_pixels"] == 1


def test_contours_and_binding_by_content(store):
    _put(store, "contours/contours_auto.json", "{}")
    sheet_pairs.snapshot_before(UID, "contours")
    _put(store, "contours/contours_validated.json", json.dumps({"nodes": [
        {"polygon_auto": [[1, 1], [5, 5]], "polygon_validated": [[1, 1], [5, 5]]},
        {"polygon_auto": None, "polygon_validated": None}]}))
    sheet_pairs.record_after(UID, "contours", "t", _diagram("contours_validated"))
    assert _meta(store, "contours", "after")["confirmed_without_edits"] is True

    _put(store, "ocr/ocr_result.json", "{}")
    sheet_pairs.snapshot_before(UID, "binding")
    _put(store, "ocr_binding/ocr_binding.json", "{}")
    graph = {"bindings": [{"block_id": "b1", "node_id": "n1", "origin": "auto"}],
             "text_blocks": [{"id": "b1"}]}
    _put(store, "graph/graph_validated.json", json.dumps(graph))
    sheet_pairs.record_after(UID, "binding", "t", _diagram("ocr_bound"))
    assert _meta(store, "binding", "after")["confirmed_without_edits"] is True
    graph["bindings"].append({"block_id": "m_1_1_2_2", "node_id": "n2", "origin": "operator"})
    _put(store, "graph/graph_validated.json", json.dumps(graph))
    sheet_pairs.record_after(UID, "binding", "t", _diagram("ocr_bound"))
    assert _meta(store, "binding", "after")["confirmed_without_edits"] is False


def test_ocr_before_snapshot_only_after_successful_merge():
    """🟡2: упавшее слияние OCR не затирает «до» и счётчики невлитым результатом."""
    src = ast.unparse(ast.parse((REPO / "worker/tasks/ocr.py").read_text(encoding="utf-8")))
    body = src[src.index("def task_run_ocr"):]
    assert body.index("merge_ocr_result_into_graph(") < body.index("snapshot_before(")


class _GenDB:
    def __init__(self, gen):
        self.gen = gen


def test_stale_task_does_not_overwrite_snapshot(store, monkeypatch):
    """🟡3: запоздавшая задача прошлого поколения не трогает снимки и счётчики."""
    from worker.utils import generation_guard
    monkeypatch.setattr(generation_guard, "read_generation",
                        lambda db, uid, lock=False: (True, db.gen))
    _put(store, "graph/graph.json", '{"new": 1}')
    token = generation_guard.bind(str(UID), 2)
    try:
        assert sheet_pairs.snapshot_before(UID, "graph", db=_GenDB(2)) is not None
        sheet_pairs.count_edit(UID, "graph")
        _put(store, "graph/graph.json", '{"late": 1}')
        generation_guard.release(token)
        token = generation_guard.bind(str(UID), 1)          # задача поколения 1
        assert sheet_pairs.snapshot_before(UID, "graph", db=_GenDB(2)) is None
        assert sheet_pairs.snapshot_fxml(UID, {"x": 1}, db=_GenDB(2)) is None
    finally:
        generation_guard.release(token)
    snap = store / str(UID) / "snapshots" / "graph"
    assert (snap / "before" / "graph.json").read_text(encoding="utf-8") == '{"new": 1}'
    assert (snap / "edits.json").exists(), "счётчики нового поколения целы"


def test_worker_snapshots_pass_task_session():
    for path in [*WORKER_BEFORE, "worker/tasks/graph.py"]:
        tree = ast.parse((REPO / path).read_text(encoding="utf-8"))
        for n in ast.walk(tree):
            if (isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
                    and n.func.attr in ("snapshot_before", "snapshot_fxml")):
                assert any(k.arg == "db" for k in n.keywords), f"{path}:{n.lineno} без db="


def test_reupload_then_confirm_then_verify_pairs_only_new_pixels(tmp_path, monkeypatch):
    """🟡5: reupload → подтвердить graph → отметить: в пару идут только снимки
    новой картинки; пара прежнего поколения живёт со своей sha картинки."""
    import tests.test_reupload_original as ro
    monkeypatch.setattr(storage_mod.settings, "STORAGE_PATH", str(tmp_path))
    from app.config import settings
    monkeypatch.setattr(settings, "STORAGE_PATH", str(tmp_path))
    uid = ro.UID
    sheet = tmp_path / str(uid)
    (sheet / "original").mkdir(parents=True)
    (sheet / "original" / "image.png").write_bytes(ro._png((10, 20, 30)))

    def put(rel, text):
        p = sheet / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")

    from app.models import Diagram
    d = Diagram()
    d.uid, d.status, d.project_code = uid, DiagramStatus.COMPLETED, "thermohydraulics"
    d.original_filename = "sheet.png"
    put("graph/graph.json", "{}")
    put("contours/contours_auto.json", "{}")
    sheet_pairs.snapshot_before(uid, "graph")
    sheet_pairs.snapshot_before(uid, "contours")
    put("graph/graph_validated.json", "{}")
    put("contours/contours_validated.json", "{}")
    sheet_pairs.record_after(uid, "graph", "t", d)
    sheet_pairs.record_after(uid, "contours", "t", d)
    from app.api.verified import set_verified
    asyncio.run(set_verified(uid, "graph", value=True, db=ro.FakeDB(d)))
    old_pair = sheet / "pairs" / "0"
    old_sha = json.loads((old_pair / "verified.json").read_text(encoding="utf-8"))["image_sha256"]
    assert (old_pair / "contours").is_dir()

    db = ro.FakeDB(d)
    ro._reupload(db, ro._png((200, 10, 10)), "new.png")
    assert d.verified_graph is None
    assert not (sheet / "snapshots").exists(), "снимки прежней картинки сняты"
    assert (old_pair / "contours").is_dir(), "пара прежнего поколения жива"
    assert json.loads((old_pair / "verified.json").read_text(encoding="utf-8"))[
        "image_sha256"] == old_sha

    # новый лист: подтверждён только граф; контуров новой картинки нет,
    # а старый contours_validated.json на диске (его снимет откат) — не в паре
    d.status = DiagramStatus.COMPLETED
    put("graph/graph.json", '{"v": 2}')
    sheet_pairs.snapshot_before(uid, "graph")
    put("graph/graph_validated.json", '{"v": 2}')
    sheet_pairs.record_after(uid, "graph", "t", d)
    asyncio.run(set_verified(uid, "graph", value=True, db=ro.FakeDB(d)))
    new_pair = sheet / "pairs" / str(d.generation)
    assert (new_pair / "graph" / "after" / "graph_validated.json").read_text(
        encoding="utf-8") == '{"v": 2}'
    assert not (new_pair / "contours").exists()
    assert json.loads((new_pair / "verified.json").read_text(encoding="utf-8"))[
        "image_sha256"] != old_sha


def test_freeze_skips_snapshots_of_other_pixels(store):
    """Снимок этапа, снятый с другой картинки, в пару не идёт."""
    _confirmed_graph(store)
    _put(store, "contours/contours_auto.json", "{}")
    sheet_pairs.snapshot_before(UID, "contours")
    (store / str(UID) / "original" / "image.png").write_bytes(b"sheet pixels v2")
    sheet_pairs.record_after(UID, "graph", "t", None)        # «после» графа — уже с v2
    _put(store, "graph/graph.json", "{}")
    sheet_pairs.snapshot_before(UID, "graph")
    frozen = sheet_pairs.freeze_layer(UID, 0, "graph")
    assert "graph" in frozen and "contours" not in frozen


# ── red-team 08.12, круг 2 ─────────────────────────────────────────────────

LIVE = {"nodes": [{"id": "c1", "type": "connector", "bbox": None, "centroid": [100, 200]},
                  {"id": "v1", "type": "equipment", "class_name": "valve",
                   "bbox": [10, 20, 30, 40], "centroid": [30, 20], "flow_direction": "right"}],
        "links": [{"id": "e1", "source": "c1", "target": "v1", "is_terminal": False,
                   "source_point": [100, 200], "target_point": [30, 10],
                   "direction": "forward"}]}


@pytest.mark.parametrize("edit", [
    ("nodes", 0, "centroid", [100, 230]),           # сдвиг коннектора (bbox у него None)
    ("links", 0, "source_point", [100, 215]),       # перенос точки подключения
    ("links", 0, "target_point", [40, 10]),
    ("links", 0, "direction", "backward"),          # разворот направления ребра
    ("nodes", 1, "flow_direction", "left"),         # разворот направления узла
])
def test_graph_diff_sees_live_sheet_edits(edit, store):
    """🟡4: значимые поля — как у свежести холста (`canvas_state`), плюс направление."""
    kind, i, key, value = edit
    _put(store, "graph/graph.json", json.dumps(LIVE))
    sheet_pairs.snapshot_before(UID, "graph")
    _put(store, "graph/graph_validated.json", json.dumps(LIVE))
    sheet_pairs.record_after(UID, "graph", "t", _diagram("validated_graph"))
    assert _meta(store, "graph", "after")["confirmed_without_edits"] is True
    edited = json.loads(json.dumps(LIVE))
    edited[kind][i][key] = value
    _put(store, "graph/graph_validated.json", json.dumps(edited))
    sheet_pairs.record_after(UID, "graph", "t", _diagram("validated_graph"))
    assert _meta(store, "graph", "after")["confirmed_without_edits"] is False, edit


def test_graph_diff_reuses_canvas_keys():
    from modules.graph.core import canvas_state
    src = (REPO / "app/services/sheet_pairs.py").read_text(encoding="utf-8")
    assert "_NODE_KEYS" in src and "_EDGE_KEYS" in src
    assert set(canvas_state._EDGE_KEYS) <= set(sheet_pairs.GRAPH_EDGE_KEYS)
    assert set(canvas_state._NODE_KEYS) <= set(sheet_pairs.GRAPH_NODE_KEYS)


@pytest.mark.parametrize("exc", [MemoryError("A0"), AttributeError("битый граф"),
                                 RuntimeError("cv2.error")])
def test_comparison_failure_does_not_fail_the_door(exc, store, monkeypatch):
    """🟢: сравнение — best-effort: сбой → null + лог, снимок «после» записан."""
    _put(store, "graph/graph.json", "{}")
    sheet_pairs.snapshot_before(UID, "graph")
    _put(store, "graph/graph_validated.json", "{}")

    def boom(*a, **k):
        raise exc

    monkeypatch.setattr(sheet_pairs, "_content_diff", boom)
    assert sheet_pairs.record_after(UID, "graph", "t", _diagram("validated_graph")) is not None
    after = _meta(store, "graph", "after")
    assert after["confirmed_without_edits"] is None and after["diff"] is None


def test_identical_mask_bytes_are_not_decoded(store, monkeypatch):
    """Маска без правки (байты те же) не декодируется вовсе — память A0."""
    _put(store, "segmentation/pipe_mask.png", "same-bytes")
    sheet_pairs.snapshot_before(UID, "masks")
    _put(store, "segmentation/pipe_mask_validated.png", "same-bytes")
    import cv2
    monkeypatch.setattr(cv2, "imread", lambda *a, **k: pytest.fail("декодировали"))
    sheet_pairs.record_after(UID, "masks", "t", _diagram("validated_masks"))
    assert _meta(store, "masks", "after")["confirmed_without_edits"] is True


def test_rollback_drops_snapshots_off_the_event_loop():
    src = ast.unparse(_functions("app/api/rollback.py")["rollback_diagram"])
    assert "to_thread(_sheet_pairs.drop_snapshots" in src
    # и не между коммитом и восстановлением image.png (п. 41)
    assert src.index("os.replace(raw, canon)") < src.index("drop_snapshots")


def test_graph_diff_absent_field_equals_empty_value():
    """Red-team шага 3, круг 3: автомат не пишет `waypoints`/`is_terminal`,
    клиент после сохранения пишет `waypoints: []`, `is_terminal: false` — это не
    правка (на 2 из 30 живых листов было единственным отличием)."""
    from app.services.sheet_pairs import _graph_diff
    before = {"nodes": [{"id": 1, "centroid": [0, 5]}], "links": [{"source": 1, "target": 2}]}
    after = {"nodes": [{"id": 1, "centroid": [0, 5]}],
             "links": [{"source": 1, "target": 2, "waypoints": [], "is_terminal": False}]}
    assert _graph_diff(before, after)["unchanged"] is True
    moved = {"nodes": [{"id": 1, "centroid": [0, 5]}],
             "links": [{"source": 1, "target": 2, "waypoints": [[3, 4]]}]}
    assert _graph_diff(before, moved)["unchanged"] is False
    terminal = {"nodes": [{"id": 1, "centroid": [0, 5]}],
                "links": [{"source": 1, "target": 2, "is_terminal": True}]}
    assert _graph_diff(before, terminal)["unchanged"] is False
