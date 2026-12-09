"""Независимая проверка починки ревью 07.12 (road/sw-gen): откат при бегущей раскладке.

Сценарий отказа: раскладка бежит (строка LAYOUT RUNNING, поколение N) → откат ниже
контуров (раскладку откат сам не зовёт) → старая задача пытается закрыть строку
через настоящий `fail_stage` воркера → лист снова доходит до раскладки →
`dispatch_layout(force=True)` обязан поставить задачу, а не отвечать
`already_running` про мёртвую задачу. И повторный вызов отвечает про НОВУЮ задачу.

Самодостаточен (без фикстур test_rollback_running_stages), чтобы краснеть и на
вершине до починки.
"""

import asyncio
import json
import uuid
from datetime import datetime

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

import app.services.dispatch as dispatch_mod
import app.services.layout_dispatch as layout_dispatch
import app.services.storage as storage_mod
from app.api.rollback import rollback_diagram
from app.db.base import Base
from app.models import Artifact, Diagram, DiagramStatus
from app.models.project import Project
from app.models.stage import ProcessingStage, StageStatus, StageType
from modules.graph.core import canvas_state

GRAPH = {"nodes": [{"id": "n1", "x": 1, "y": 2}], "edges": []}
SHA = canvas_state.graph_projection_sha(GRAPH)


class _Async:
    def __init__(self, s):
        self.s = s

    async def execute(self, stmt):
        return self.s.execute(stmt)

    def add(self, obj):
        self.s.add(obj)

    async def commit(self):
        self.s.commit()

    async def flush(self):
        self.s.flush()

    async def refresh(self, obj):
        self.s.refresh(obj)

    async def delete(self, obj):
        self.s.delete(obj)


@pytest.fixture
def env(tmp_path, monkeypatch):
    from worker.utils import generation_guard as guard

    monkeypatch.setattr(storage_mod.settings, "STORAGE_PATH", str(tmp_path))

    async def _validated(uid, db):
        return GRAPH

    async def _no_canvas(uid, db):
        return None, None, None

    sent = []

    async def _dispatch(name, args, headers=None):
        sent.append(args)
        return f"new-{len(sent)}"

    monkeypatch.setattr(layout_dispatch, "_validated_graph", _validated)
    monkeypatch.setattr(layout_dispatch, "_canvas", _no_canvas)
    monkeypatch.setattr(layout_dispatch, "_revoke", lambda tid: None)
    monkeypatch.setattr(dispatch_mod, "async_safe_dispatch", _dispatch)
    try:
        import app.services.sheet_generation as sg
        if hasattr(sg, "_revoke_one"):
            monkeypatch.setattr(sg, "_revoke_one", lambda tid: None)
    except ImportError:
        pass

    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine, tables=[
        Project.__table__, Diagram.__table__, Artifact.__table__,
        ProcessingStage.__table__])
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    s = factory()
    s.add(Project(code="thermohydraulics", name="T"))
    s.flush()
    uid = uuid.uuid4()
    s.add(Diagram(uid=uid, project_code="thermohydraulics", number=7,
                  original_filename="7.png", status=DiagramStatus.OCR_BOUND,
                  created_at=datetime(2026, 12, 6), updated_at=datetime(2026, 12, 6)))
    s.commit()
    s.close()

    guard.install()
    task_db = factory()
    found, gen = guard.read_generation(task_db, str(uid))
    guard.bind(str(uid), gen, task_id="old-task")
    old = ProcessingStage(diagram_uid=uid, stage_type=StageType.LAYOUT,
                          status=StageStatus.PENDING, attempt=1,
                          celery_task_id="old-task",
                          metrics_json=json.dumps({"source_sha": SHA}))
    old.start()
    task_db.add(old)
    task_db.commit()
    guard.release()
    yield dict(uid=uid, gen=gen, factory=factory, task_db=task_db, old=old,
               sent=sent, guard=guard)
    guard.release()
    task_db.close()
    engine.dispose()


def _set_status(env, status):
    s = env["factory"]()
    s.get(Diagram, env["uid"]).status = status
    s.commit()
    s.close()


def _dispatch(env, force=True):
    s = env["factory"]()
    try:
        return asyncio.run(layout_dispatch.dispatch_layout(env["uid"], _Async(s), force=force))
    finally:
        s.close()


def _active(env):
    s = env["factory"]()
    try:
        return [r.celery_task_id for r in s.execute(select(ProcessingStage).where(
            ProcessingStage.status.in_([StageStatus.PENDING, StageStatus.RUNNING])
        )).scalars()]
    finally:
        s.close()


def test_redispatch_after_rollback_below_contours(env):
    from worker.utils.db_helpers import fail_stage

    api = env["factory"]()
    out = asyncio.run(rollback_diagram(env["uid"], target_status="validated_graph",
                                       db=_Async(api), preserve_ocr=False,
                                       preserve_contours=False))
    api.close()
    assert out["status"] == "validated_graph"

    # Старая задача (поколение N) пытается закрыть свою строку штатным путём воркера.
    g = env["guard"]
    g.bind(str(env["uid"]), env["gen"])
    db = env["task_db"]
    db.rollback()
    fail_stage(env["old"], "boom", "tb", exc=RuntimeError("boom"))
    try:
        db.commit()
    except g.StaleGenerationError:
        db.rollback()
    g.release()

    # Мёртвая задача не держит лист: ни одной активной строки.
    assert "old-task" not in _active(env)

    # Лист снова дошёл до раскладки — диспетчер ставит задачу.
    _set_status(env, DiagramStatus.OCR_BOUND)
    first = _dispatch(env, force=True)
    assert first["status"] == "dispatched", first
    # Повторный вызов знает только новую задачу.
    second = _dispatch(env, force=True)
    assert second["status"] == "already_running"
    assert second["task_id"] == "new-1"
    assert _active(env) == ["new-1"]


def test_rollback_to_ocr_dispatches_and_old_task_cannot_revive(env):
    """Откат на бусину OCR сам зовёт раскладку: задача поставлена; старая задача,
    закрывающая строку FAILED, не переписывает SKIPPED (лист не выглядит упавшим)."""
    from worker.utils.db_helpers import fail_stage

    api = env["factory"]()
    out = asyncio.run(rollback_diagram(env["uid"], target_status="ocr_completed",
                                       db=_Async(api), preserve_ocr=False,
                                       preserve_contours=False))
    api.close()
    assert out["layout"]["status"] == "dispatched", out["layout"]

    g = env["guard"]
    g.bind(str(env["uid"]), env["gen"])
    db = env["task_db"]
    db.rollback()
    fail_stage(env["old"], "boom")
    with pytest.raises(g.StaleGenerationError):
        db.commit()
    db.rollback()
    g.release()

    s = env["factory"]()
    assert s.get(ProcessingStage, env["old"].id).status is StageStatus.SKIPPED
    s.close()
    assert _active(env) == ["new-1"]


def test_orphan_layout_row_without_task_id_is_closed_by_rollback(env):
    """Red-team проверки 07.12: диспетчер коммитит строку LAYOUT PENDING, шлёт задачу
    и ВТОРЫМ коммитом пишет `celery_task_id`. Процесс API умер между коммитами —
    строка PENDING без задачи. Раскладка не операторская стадия: откат обязан её
    закрыть, иначе `dispatch_layout(force=True)` навсегда отвечает already_running."""
    s = env["factory"]()
    s.get(ProcessingStage, env["old"].id).status = StageStatus.COMPLETED
    orphan = ProcessingStage(diagram_uid=env["uid"], stage_type=StageType.LAYOUT,
                             status=StageStatus.PENDING, attempt=2,
                             metrics_json=json.dumps({"source_sha": SHA}))
    s.add(orphan)
    s.commit()
    orphan_id = orphan.id
    s.close()

    api = env["factory"]()
    out = asyncio.run(rollback_diagram(env["uid"], target_status="ocr_completed",
                                       db=_Async(api), preserve_ocr=False,
                                       preserve_contours=False))
    api.close()
    assert out["layout"]["status"] == "dispatched", out["layout"]
    s = env["factory"]()
    assert s.get(ProcessingStage, orphan_id).status is StageStatus.SKIPPED
    s.close()
    assert _active(env) == ["new-1"]
