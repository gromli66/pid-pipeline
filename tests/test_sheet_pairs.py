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
    _put(store, "graph/graph_validated.json", '{"operator": 1}')
    sheet_pairs.count_edit(UID, "graph")
    sheet_pairs.count_edit(UID, "graph")
    sheet_pairs.record_after(UID, "graph", "test.door", _diagram("validated_graph"))

    snap = store / str(UID) / "snapshots" / "graph"
    assert (snap / "before" / "graph.json").read_text(encoding="utf-8") == '{"auto": 1}'
    assert (snap / "after" / "graph_validated.json").read_text(encoding="utf-8") == '{"operator": 1}'
    before = _meta(store, "graph", "before")
    assert before["code_version"]
    assert before["weights"]["m"]["sha256"] == hashlib.sha256(b"weights").hexdigest()
    after = _meta(store, "graph", "after")
    assert after["edits"]["saves"] == 2
    assert after["confirmed_without_edits"] is False       # 6.1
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
    """Детекцию правят в CVAT, мимо сервера: «без правок» — по рамкам."""
    _put(store, "detection/yolo_predicted.txt", "0 0.5 0.5 0.1 0.1\n1 0.2 0.2 0.1 0.1\n")
    sheet_pairs.snapshot_before(UID, "detection")
    _put(store, "detection/coco_validated.json", "{}")
    _put(store, "detection/yolo_validated.txt", "1 0.2000 0.2 0.1 0.1\n0 0.5 0.5 0.1 0.1\n")
    sheet_pairs.record_after(UID, "detection", "t", _diagram("validated_bbox"))
    assert _meta(store, "detection", "after")["confirmed_without_edits"] is True
    _put(store, "detection/yolo_validated.txt", "0 0.5 0.5 0.1 0.1\n")
    sheet_pairs.record_after(UID, "detection", "t", _diagram("validated_bbox"))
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


def test_rollback_keeps_verified_pairs(store, layout):
    """Откат к загрузке: рабочие снимки уходят (кроме «до» привязки — копии
    ocr_result, живущей до п. 27а), пара проверенного поколения — живёт."""
    _confirmed_graph(store)
    _put(store, "ocr/ocr_result.json", "{}")
    sheet_pairs.snapshot_before(UID, "binding")
    d = _diagram("completed")
    _set(d, "graph", True)
    pair = store / str(UID) / "pairs" / "0"
    kept = {p.relative_to(pair).as_posix() for p in pair.rglob("*") if p.is_file()}

    _rollback(d, "uploaded")

    assert d.verified_graph is None
    left_pair = {p.relative_to(pair).as_posix() for p in pair.rglob("*") if p.is_file()}
    assert left_pair == kept, "откат тронул пару проверенного поколения"
    snaps = store / str(UID) / "snapshots"
    left = {p.relative_to(snaps).as_posix() for p in snaps.rglob("*") if p.is_file()}
    assert left == {"binding/before/ocr_result.json", "binding/before/snapshot.json"}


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
