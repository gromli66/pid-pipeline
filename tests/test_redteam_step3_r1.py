# -*- coding: utf-8 -*-
"""Red-team Fable по шагу 3, круг 1 (08.12): пункты дорожки A.

🟡1 авто-OCR на старом листе с правками оператора не ставится (иначе круг
     «17 мин CPU -> OcrRerunBlockedError -> ERROR -> повтор -> снова»).
🟡6 окно очереди и повторная доставка: строка стадии PENDING на постановке,
     воркер её подхватывает; повторная доставка идущей/завершённой задачи с тем
     же celery id снимается.
Старое-новое: GenerationUnavailable закрывает строку стадии FAILED.
🟢 черновики убитых процессов чистятся; необязательная визуализация не роняет
     этап; undo удаления узла возвращает и надгробные привязки.
"""
import asyncio
import json
import os
import time
import uuid
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest
from celery.exceptions import Ignore

from app.models import Artifact, ArtifactType, Diagram, DiagramStatus
from app.models.stage import ProcessingStage, StageStatus, StageType
from tests.test_stage_claim import OCR_TASK, _rows, world  # noqa: F401  (фикстура)
from tests.test_text_binding_v3 import _legacy_graph

UID = uuid.UUID("7e47ea70-1111-2222-3333-444455556666")


# ── 🟡1: авто-OCR и запрет повторного прогона ────────────────────────────

class _Res:
    def __init__(self, obj):
        self._obj = obj

    def scalar_one_or_none(self):
        return self._obj


class _SheetDB:
    def __init__(self, diagram, graph_art):
        self.diagram, self.graph_art = diagram, graph_art
        self.commits, self.added = 0, []

    async def execute(self, stmt):
        entity = stmt.column_descriptions[0]["entity"]
        if entity is Diagram:
            return _Res(self.diagram)
        if entity is Artifact:
            kind = stmt.compile().params.get("artifact_type_1")
            return _Res(self.graph_art if kind == ArtifactType.GRAPH_VALIDATED else None)
        return _Res(None)

    def add(self, obj):
        self.added.append(obj)

    async def commit(self):
        self.commits += 1


@pytest.fixture
def ocr_on(monkeypatch):
    import app.services.project_loader as project_loader

    class _Cfg:
        class ocr:
            enabled = True

    class _Loader:
        def load(self, code):
            return _Cfg()

    monkeypatch.setattr(project_loader, "get_project_loader", lambda: _Loader())


@pytest.fixture
def sent(monkeypatch):
    from worker.celery_app import celery_app

    calls = []

    def _send_task(name, *a, **kw):
        calls.append(name)
        return SimpleNamespace(id=f"task-{len(calls)}")

    monkeypatch.setattr(celery_app, "send_task", _send_task)
    return calls


def _sheet(tmp_path, monkeypatch, graph, status):
    import app.api.ocr as api_ocr

    (tmp_path / "graph_validated.json").write_text(
        json.dumps(graph, ensure_ascii=False), encoding="utf-8")
    monkeypatch.setattr(api_ocr, "StorageService",
                        lambda: SimpleNamespace(base_path=tmp_path))
    d = Diagram()
    d.uid, d.status, d.error_stage, d.error_message = UID, status, None, None
    d.project_code, d.generation = "thermohydraulics", 1
    return _SheetDB(d, SimpleNamespace(file_path="graph_validated.json"))


def test_simple_confirm_does_not_queue_ocr_on_legacy_sheet_with_bindings(
        tmp_path, monkeypatch, ocr_on, sent):
    from app.api.validation import complete_simple_graph_validation

    db = _sheet(tmp_path, monkeypatch, _legacy_graph(), DiagramStatus.VALIDATING_GRAPH)
    result = asyncio.run(complete_simple_graph_validation(UID, db=db))

    assert "worker.tasks.ocr.task_run_ocr" not in sent
    assert result["task_id"] is None
    [entry] = result["stage_busy"]
    assert entry["stage"] == "ocr" and entry["reason"] == "rerun_blocked"
    assert "Автоматическое распознавание не запущено" in entry["message"]
    # Подтверждение состоялось и не откатано в ERROR — круга нет.
    assert db.diagram.status is DiagramStatus.VALIDATED_GRAPH
    assert db.diagram.error_stage is None


def test_simple_confirm_queues_ocr_and_reserves_stage_on_v3_sheet(
        tmp_path, monkeypatch, ocr_on, sent):
    """Без запрета — OCR ставится, а строка стадии PENDING кладётся с его id."""
    from app.api.validation import complete_simple_graph_validation

    graph = _legacy_graph()
    graph["bindings"] = []
    db = _sheet(tmp_path, monkeypatch, graph, DiagramStatus.VALIDATING_GRAPH)
    result = asyncio.run(complete_simple_graph_validation(UID, db=db))

    assert sent == ["worker.tasks.ocr.task_run_ocr"]
    assert result["stage_busy"] == []
    [row] = [o for o in db.added if isinstance(o, ProcessingStage)]
    assert (row.stage_type, row.status, row.celery_task_id) == (
        StageType.OCR, StageStatus.PENDING, result["task_id"])


def test_forceable_exit_exists_from_the_skipped_state(tmp_path, monkeypatch, sent):
    """Выход из `validated_graph` после пропуска: `/ocr/start?force=true`, где
    запрет снимается подтверждением, — задача ставится (тупика нет)."""
    import app.api.ocr as api_ocr

    graph = _legacy_graph()
    graph["bindings"] = []
    graph["text_blocks"][0]["text"] = "ИСПРАВЛЕНО"     # расходится с сырым OCR
    db = _sheet(tmp_path, monkeypatch, graph, DiagramStatus.VALIDATED_GRAPH)

    async def _raw(uid, db_):
        return graph, [{"bbox": b["bbox"], "text": "СЫРОЙ"} for b in graph["text_blocks"]], False

    monkeypatch.setattr(api_ocr, "_rerun_inputs", _raw)
    db.delete = lambda obj: asyncio.sleep(0)
    assert asyncio.run(api_ocr._rerun_forceable(UID, db))
    result = asyncio.run(api_ocr.start_ocr(UID, db=db, force=True))
    assert result["status"] == "dispatched"
    assert sent == ["worker.tasks.ocr.task_run_ocr"]


# ── 🟡6: заявка API и повторная доставка ────────────────────────────────

def _put(factory, uid, task_id, status, age_s=30):
    s = factory()
    try:
        row = ProcessingStage(diagram_uid=uuid.UUID(uid), stage_type=StageType.OCR,
                              status=status, attempt=1, celery_task_id=task_id)
        row.created_at = datetime.utcnow() - timedelta(seconds=age_s)
        if status != StageStatus.PENDING:
            row.started_at = row.created_at
        s.add(row)
        s.commit()
    finally:
        s.close()


def test_queued_reservation_blocks_another_task_and_is_adopted_by_its_own(world):
    """Окно очереди: авто-OCR A лежит в очереди (строка PENDING от API), второй
    OCR B снимается; сама A свою строку подхватывает, второй не заводит."""
    from worker.utils import stage_claim

    factory, uid = world
    _put(factory, uid, "A", StageStatus.PENDING)
    with pytest.raises(Ignore):
        stage_claim.claim_stage(factory, OCR_TASK, "B", uid, ttl_s=3600)
    stage_claim.claim_stage(factory, OCR_TASK, "A", uid, ttl_s=3600)
    assert _rows(factory, uid) == [(StageType.OCR, StageStatus.PENDING, "A")]


# RUNNING с тем же id — не «живой дубль», а потерянный исполнитель (круг 2,
# `tests/test_redteam_step3_r2.py`): снимается только доставка завершённой.
@pytest.mark.parametrize("status", [StageStatus.COMPLETED])
def test_redelivery_of_running_or_done_task_is_ignored(world, status):
    from worker.utils import stage_claim

    factory, uid = world
    _put(factory, uid, "A", status)
    with pytest.raises(Ignore):
        stage_claim.claim_stage(factory, OCR_TASK, "A", uid, ttl_s=3600)
    assert len(_rows(factory, uid)) == 1


def test_retry_after_failed_attempt_still_runs(world):
    from worker.utils import stage_claim

    factory, uid = world
    _put(factory, uid, "A", StageStatus.FAILED)
    stage_claim.claim_stage(factory, OCR_TASK, "A", uid, ttl_s=3600)
    assert sorted(r[1].value for r in _rows(factory, uid)) == ["failed", "pending"]


def test_reservation_of_a_task_snapped_by_another_is_closed(world):
    """Своя заявка задачи, снятой из-за чужой живой, не висит PENDING до срока."""
    from worker.utils import stage_claim

    factory, uid = world
    _put(factory, uid, "A", StageStatus.RUNNING)
    _put(factory, uid, "B", StageStatus.PENDING)
    with pytest.raises(Ignore):
        stage_claim.claim_stage(factory, OCR_TASK, "B", uid, ttl_s=3600)
    assert ("B", StageStatus.SKIPPED) in [(r[2], r[1]) for r in _rows(factory, uid)]


# ── GenerationUnavailable закрывает строку стадии ───────────────────────

def test_generation_unavailable_fails_the_task_stage(world, monkeypatch):
    from sqlalchemy.exc import OperationalError

    from worker.utils import generation_guard
    from worker.utils.generation_guard import GenerationGuardedTask

    factory, uid = world
    _put(factory, uid, "A", StageStatus.PENDING)

    def _db_down(*a, **kw):
        raise OperationalError("SELECT", {}, Exception("db down"))

    monkeypatch.setattr(generation_guard, "capture_for_task", _db_down)
    me = SimpleNamespace(name=OCR_TASK, time_limit=3600,
                         request=SimpleNamespace(
                             id="A", retries=generation_guard.GUARD_DB_MAX_RETRIES,
                             headers={}))
    with pytest.raises(generation_guard.GenerationUnavailable):
        GenerationGuardedTask.before_start(me, "A", [uid], {})
    assert _rows(factory, uid) == [(StageType.OCR, StageStatus.FAILED, "A")]


# ── 🟢 task_files ──────────────────────────────────────────────────────

def test_stale_draft_is_swept_fresh_one_kept(tmp_path):
    from worker.utils import task_files

    target = tmp_path / "points.json"
    old = tmp_path / "points.111.222.tmp.json"
    fresh = tmp_path / "points.333.444.tmp.json"
    old.write_text("x")
    fresh.write_text("y")
    past = time.time() - task_files.STALE_TMP_S - 60
    os.utime(old, (past, past))
    task_files.write_json(target, {"a": 1})
    assert not old.exists() and fresh.exists()
    assert json.loads(target.read_text()) == {"a": 1}


def test_optional_visualization_failure_does_not_raise(tmp_path, monkeypatch):
    import cv2
    import numpy as np

    from worker.utils import task_files

    monkeypatch.setattr(cv2, "imwrite", lambda *a, **kw: False)
    assert task_files.imwrite_optional(tmp_path / "visualization.png",
                                       np.zeros((2, 2), np.uint8)) is None
    with pytest.raises(OSError):
        task_files.imwrite(tmp_path / "mask.png", np.zeros((2, 2), np.uint8))


# ── 🟢 undo удаления узла возвращает надгробные привязки ────────────────

class _Editor:
    def __getattr__(self, name):
        return lambda *a, **kw: None


def test_delete_node_undo_restores_tombstoned_binding(tmp_path):
    from tests.test_graph_data_tombstone_bindings import _model
    from ui.editors.commands.simple_commands import DeleteNodeCommand

    m, _ = _model(tmp_path)
    cmd = DeleteNodeCommand(m, _Editor(), "valve_2")
    cmd.execute()
    assert not [b for b in m.all_bindings() if b.get("node_id") == "valve_2"]
    cmd.undo()
    assert [b["block_id"] for b in m.all_bindings() if b.get("node_id") == "valve_2"] == [
        "r1_300_200"]
    assert [b["block_id"] for b in m.bindings] == ["r1_100_100"]   # надгробие скрыто
