# -*- coding: utf-8 -*-
"""Red-team Fable по шагу 3, круг 2 (08.12): пункты дорожки A.

🟡1 повторная доставка той же задачи после смерти исполнителя (OOM ->
     `task_reject_on_worker_lost`) и `self.retry` при незаписанном FAILED —
     идут в работу, а не снимаются как «живой дубль».
🟡2 цепочка «направление -> сегментация»: строка на постановке — только
     первому звену, сирот у последующих нет.
🟡3 откат между `send_task` и `note_dispatched`: строки в новом поколении нет.
"""
import asyncio
import uuid
from types import SimpleNamespace

import pytest
from celery.exceptions import Ignore

from app.models import Diagram, DiagramStatus
from app.models.stage import ProcessingStage, StageStatus, StageType
from tests.test_redteam_step3_r1 import _put
from tests.test_stage_claim import OCR_TASK, _rows, world  # noqa: F401  (фикстура)

UID = uuid.UUID("7e47ea70-2222-3333-4444-555566667777")


# ── 🟡1: исполнитель потерян ─────────────────────────────────────────────

def test_redelivery_after_lost_worker_runs(world):
    """Процесс убит посреди задачи (строка RUNNING моложе срока), брокер вернул
    сообщение с тем же id — задача идёт в работу, старая строка FAILED."""
    from worker.utils import stage_claim

    factory, uid = world
    _put(factory, uid, "A", StageStatus.RUNNING, age_s=60)
    stage_claim.claim_stage(factory, OCR_TASK, "A", uid, ttl_s=3600)
    assert sorted((r[1].value, r[2]) for r in _rows(factory, uid)) == [
        ("failed", "A"), ("pending", "A")]


def test_retry_with_unsaved_failed_attempt_runs(world):
    """`persist_failed_attempt` не записал FAILED (строка осталась RUNNING), а
    `self.retry` пришёл с тем же id — повтор идёт, а не снимается."""
    from worker.utils import stage_claim
    from worker.utils.db_helpers import start_stage

    factory, uid = world
    stage_claim.claim_stage(factory, OCR_TASK, "A", uid, ttl_s=3600)
    db = factory()
    try:
        start_stage(db, uuid.UUID(uid), StageType.OCR, celery_task_id="A")
    finally:
        db.close()
    stage_claim.claim_stage(factory, OCR_TASK, "A", uid, ttl_s=3600)   # без Ignore
    assert [r[1] for r in _rows(factory, uid)].count(StageStatus.PENDING) == 1


def test_completed_redelivery_still_ignored(world):
    from worker.utils import stage_claim

    factory, uid = world
    _put(factory, uid, "A", StageStatus.COMPLETED)
    with pytest.raises(Ignore):
        stage_claim.claim_stage(factory, OCR_TASK, "A", uid, ttl_s=3600)


def test_visibility_timeout_outlives_every_guarded_task():
    """На этом держится «своя RUNNING = исполнитель потерян»: живого дубля с тем
    же id брокер не выдаёт, пока не истекло окно невидимости, а оно длиннее
    срока жизни любой охраняемой задачи."""
    from worker.celery_app import celery_app
    from worker.utils.stage_claim import TASK_TIME_LIMITS, live_window_s

    vt = celery_app.conf.broker_transport_options["visibility_timeout"]
    assert celery_app.conf.task_reject_on_worker_lost is True
    # Третий путь повторной доставки — обрыв связи с брокером: без этого флага
    # прежний исполнитель продолжает считать, а сообщение с тем же id уходит
    # второму процессу (red-team шага 3, круг 3).
    assert celery_app.conf.worker_cancel_long_running_tasks_on_connection_loss is True
    assert max(live_window_s(t) for t in TASK_TIME_LIMITS.values()) < vt


# ── поддельная сессия для API ────────────────────────────────────────────

class _Res:
    def __init__(self, obj):
        self._obj = obj

    def scalar_one_or_none(self):
        return self._obj


class _DB:
    def __init__(self, diagram, sheet_generation=None):
        self.diagram = diagram
        self.sheet_generation = sheet_generation
        self.added, self.commits = [], 0

    async def execute(self, stmt):
        entity = stmt.column_descriptions[0]["entity"]
        if entity is Diagram:
            if (self.sheet_generation is not None
                    and stmt.column_descriptions[0]["name"] == "generation"):
                return _Res(self.sheet_generation)
            return _Res(self.diagram)
        return _Res(None)

    def add(self, obj):
        self.added.append(obj)

    async def commit(self):
        self.commits += 1


def _diagram(status, generation=5):
    d = Diagram()
    d.uid, d.status, d.error_stage, d.error_message = UID, status, None, None
    d.project_code, d.generation = "thermohydraulics", generation
    return d


# ── 🟡2: цепочка кладёт строку только первому звену ──────────────────────

def test_chain_reserves_only_the_first_link(monkeypatch):
    from app.api.segmentation import dispatch_segmentation
    from worker.celery_app import celery_app

    sent = []

    def _send_task(name, *a, **kw):
        sent.append((name, kw.get("task_id")))
        return SimpleNamespace(id=kw.get("task_id") or "x")

    monkeypatch.setattr(celery_app, "send_task", _send_task)
    db = _DB(_diagram(DiagramStatus.VALIDATED_BBOX))
    out = asyncio.run(dispatch_segmentation(db, db.diagram))

    assert out["task_id"] is not None
    rows = [o for o in db.added if isinstance(o, ProcessingStage)]
    assert [(r.stage_type, r.status) for r in rows] == [
        (StageType.DIRECTION_CLASSIFICATION, StageStatus.PENDING)]
    assert rows[0].celery_task_id == sent[0][1], "строка — не у головы цепочки"
    assert rows[0].celery_task_id != out["task_id"]


# ── 🟡3: откат между постановкой и строкой ───────────────────────────────

def test_no_row_when_sheet_generation_moved_on():
    from app.services.stage_busy import note_dispatched

    db = _DB(_diagram(DiagramStatus.VALIDATED_GRAPH), sheet_generation=6)
    asyncio.run(note_dispatched(db, UID, OCR_TASK, "t-1", generation=5))
    assert db.added == []


def test_row_when_generation_unchanged():
    from app.services.stage_busy import note_dispatched

    db = _DB(_diagram(DiagramStatus.VALIDATED_GRAPH), sheet_generation=5)
    asyncio.run(note_dispatched(db, UID, OCR_TASK, "t-1", generation=5))
    [row] = db.added
    assert (row.status, row.celery_task_id) == (StageStatus.PENDING, "t-1")

