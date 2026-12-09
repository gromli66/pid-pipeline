# -*- coding: utf-8 -*-
"""Ф9, решение Максима 08.12: занятый этап — 409 с текстом, а не молчаливый Ignore.

Первая линия — API до `send_task` (`app/services/stage_busy.py`): дверь по кнопке
отвечает 409 «какой этап, с какого времени, когда повторить или откатите этап»;
автоцепочка не ставит задачу и кладёт тот же текст в `stage_busy`. Вторая линия —
`worker/utils/stage_claim.claim_stage` (warning + Ignore) — остаётся.
"""
import asyncio
import re
import uuid
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from fastapi import HTTPException

from app.models import Artifact, Diagram, DiagramStatus
from app.models.stage import ProcessingStage, StageStatus, StageType
from worker.utils.stage_claim import TASK_STAGES, TASK_TIME_LIMITS, live_window_s

ROOT = Path(__file__).resolve().parents[1]
UID = uuid.UUID("5ba5e000-1111-2222-3333-444455556666")


class _Result:
    def __init__(self, obj):
        self._obj = obj

    def scalar_one_or_none(self):
        return self._obj


class FakeDB:
    def __init__(self, diagram, live=None):
        self.diagram = diagram
        self.live = live
        self.commits = 0
        self.deleted = []

    async def execute(self, stmt):
        entity = stmt.column_descriptions[0]["entity"]
        if entity is Diagram:
            return _Result(self.diagram)
        if entity is ProcessingStage:
            return _Result(self.live)
        if entity is Artifact:
            return _Result(Artifact())
        raise AssertionError(f"неожиданный запрос: {entity!r}")

    def add(self, obj):
        # Строка стадии на постановке (`stage_busy.note_dispatched`).
        self.added = getattr(self, "added", []) + [obj]

    async def commit(self):
        self.commits += 1

    async def delete(self, obj):
        self.deleted.append(obj)


def _diagram(status, error_stage=None):
    d = Diagram()
    d.uid = UID
    d.status = status
    d.error_stage = error_stage
    d.error_message = None
    d.project_code = "thermohydraulics"
    d.generation = 3
    return d


def _stage(stage_type, age_s=120, status=StageStatus.RUNNING):
    s = ProcessingStage()
    s.id = 501
    s.diagram_uid = UID
    s.stage_type = stage_type
    s.status = status
    s.celery_task_id = "live-task"
    s.started_at = datetime.utcnow() - timedelta(seconds=age_s)
    return s


@pytest.fixture
def sent(monkeypatch):
    from worker.celery_app import celery_app

    calls = []

    class _R:
        id = "task-new"

    def _send_task(name, *a, **kw):
        calls.append(name)
        return _R()

    monkeypatch.setattr(celery_app, "send_task", _send_task)
    return calls


def _assert_operator_text(detail, label):
    assert label in detail
    assert "уже идёт с" in detail
    assert "повторить можно после" in detail
    assert "откатите этап" in detail


# ── срок жизни: один у API и у воркера ───────────────────────────────────

def test_time_limits_cover_exactly_the_guarded_tasks():
    assert set(TASK_TIME_LIMITS) == set(TASK_STAGES)


@pytest.mark.parametrize("task_name", sorted(TASK_STAGES))
def test_time_limit_matches_the_task_decorator(task_name):
    """Копия `time_limit` сверяется с декоратором задачи, а не верится."""
    module, func = task_name.rsplit(".", 1)
    src = (ROOT / Path(*module.split("."))).with_suffix(".py").read_text(encoding="utf-8")
    deco = src[src.index(f'name="{task_name}"'):src.index(f"def {func}(")]
    limits = re.findall(r"\btime_limit=(\d+)", deco)
    assert limits == [str(TASK_TIME_LIMITS[task_name])], (task_name, limits)


# ── двери по кнопке: 409 с текстом / зелёный запуск ──────────────────────

def test_junction_door_busy_is_409_with_text(sent):
    from app.api.junction import start_junction_detection

    diagram = _diagram(DiagramStatus.SKELETONIZED_FINAL)
    db = FakeDB(diagram, _stage(StageType.JUNCTION_CLASSIFICATION))
    with pytest.raises(HTTPException) as exc:
        asyncio.run(start_junction_detection(UID, db=db))
    assert exc.value.status_code == 409
    _assert_operator_text(exc.value.detail, "Детекция перекрёстков")
    assert sent == [] and db.commits == 0
    assert diagram.status is DiagramStatus.SKELETONIZED_FINAL


def test_junction_door_free_dispatches(sent):
    from app.api.junction import start_junction_detection

    db = FakeDB(_diagram(DiagramStatus.SKELETONIZED_FINAL), live=None)
    asyncio.run(start_junction_detection(UID, db=db))
    assert sent == ["worker.tasks.junction.task_detect_junctions"]


def test_stale_stage_does_not_block(sent):
    """Строка старше срока воркера — сирота: запуск идёт."""
    from app.api.junction import start_junction_detection

    age = live_window_s(TASK_TIME_LIMITS["worker.tasks.junction.task_detect_junctions"]) + 60
    db = FakeDB(_diagram(DiagramStatus.SKELETONIZED_FINAL),
                _stage(StageType.JUNCTION_CLASSIFICATION, age_s=age))
    asyncio.run(start_junction_detection(UID, db=db))
    assert sent == ["worker.tasks.junction.task_detect_junctions"]


def test_other_stage_does_not_block(sent):
    from app.api.junction import start_junction_detection

    db = FakeDB(_diagram(DiagramStatus.SKELETONIZED_FINAL), _stage(StageType.OCR))
    asyncio.run(start_junction_detection(UID, db=db))
    assert sent == ["worker.tasks.junction.task_detect_junctions"]


def test_skeleton_door_busy_is_409(sent):
    from app.api.skeleton import start_skeletonization

    db = FakeDB(_diagram(DiagramStatus.VALIDATED_MASKS), _stage(StageType.SKELETONIZATION))
    with pytest.raises(HTTPException) as exc:
        asyncio.run(start_skeletonization(UID, db=db))
    assert exc.value.status_code == 409
    _assert_operator_text(exc.value.detail, "Скелетизация")
    assert sent == []


def test_ocr_start_busy_is_409_and_keeps_the_result(sent, monkeypatch):
    """OCR уже идёт — 409 ДО сноса OCR_RESULT: результат бегущей задачи цел."""
    import app.api.ocr as ocr_api

    async def _not_blocked(*a, **kw):
        return None

    monkeypatch.setattr(ocr_api, "_rerun_blocked_reason", _not_blocked)
    db = FakeDB(_diagram(DiagramStatus.OCR_COMPLETED),
                _stage(StageType.OCR, status=StageStatus.PENDING))
    with pytest.raises(HTTPException) as exc:
        asyncio.run(ocr_api.start_ocr(UID, db=db))
    assert exc.value.status_code == 409
    _assert_operator_text(exc.value.detail, "Распознавание текста")
    assert sent == [] and db.deleted == []


def test_ocr_start_free_dispatches(sent, monkeypatch):
    import app.api.ocr as ocr_api

    async def _not_blocked(*a, **kw):
        return None

    monkeypatch.setattr(ocr_api, "_rerun_blocked_reason", _not_blocked)
    db = FakeDB(_diagram(DiagramStatus.OCR_COMPLETED), live=None)
    result = asyncio.run(ocr_api.start_ocr(UID, db=db))
    assert result["status"] == "dispatched"
    assert sent == ["worker.tasks.ocr.task_run_ocr"]


def test_segment_door_busy_is_409(sent, monkeypatch):
    from app.api.segmentation import start_segmentation

    diagram = _diagram(DiagramStatus.VALIDATED_BBOX)
    db = FakeDB(diagram, _stage(StageType.DIRECTION_CLASSIFICATION))
    with pytest.raises(HTTPException) as exc:
        asyncio.run(start_segmentation(UID, db=db))
    assert exc.value.status_code == 409
    _assert_operator_text(exc.value.detail, "Классификация направления")
    assert diagram.status is DiagramStatus.VALIDATED_BBOX and db.commits == 0


# ── автоцепочка: не 409, а след полем `stage_busy` ───────────────────────

def test_simple_confirm_with_busy_ocr_leaves_a_trace(sent, monkeypatch):
    import app.services.project_loader as project_loader
    from app.api.validation import complete_simple_graph_validation

    class _Cfg:
        class ocr:
            enabled = True

    class _Loader:
        def load(self, code):
            return _Cfg()

    monkeypatch.setattr(project_loader, "get_project_loader", lambda: _Loader())
    diagram = _diagram(DiagramStatus.VALIDATING_GRAPH)
    db = FakeDB(diagram, _stage(StageType.OCR))
    result = asyncio.run(complete_simple_graph_validation(UID, db=db))
    assert result["task_id"] is None
    assert [b["stage"] for b in result["stage_busy"]] == ["ocr"]
    _assert_operator_text(result["stage_busy"][0]["message"], "Распознавание текста")
    assert "worker.tasks.ocr.task_run_ocr" not in sent
    # Подтверждение не уронено: переход состоялся, не откатан в ERROR.
    assert diagram.status is DiagramStatus.VALIDATED_GRAPH
