"""Откат при бегущей задаче не вешает лист в «пересчитывается» (ревью road/sw-gen 07.12).

Сценарий дефекта: раскладка бежит (строка LAYOUT RUNNING, поколение N) → оператор
откатывает на бусину ≥ CONTOURS_VALIDATED → поколение N+1 и `dispatch_layout(force=True)`.
Диспетчер видел RUNNING-строку на ту же истину и отвечал ALREADY_RUNNING, а старая
задача свою запись (холст, затем `fail_stage`) закоммитить уже не может — сторож
поколения её отклоняет. Строка оставалась RUNNING навсегда, и каждый следующий
`dispatch_layout` тоже отвечал ALREADY_RUNNING.

Правка: событие, обесценивающее бегущие задачи, в той же транзакции закрывает их
незавершённые стадии (SKIPPED), а после коммита отзывает задачи.

Тест гоняет НАСТОЯЩИЕ `rollback_diagram` и `dispatch_layout` на SQLite: асинхронная
сессия эмулирована обёрткой над синхронной (aiosqlite в зависимостях нет). Заглушены
только вход раскладки (graph_validated с диска), брокер и revoke.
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
import app.services.sheet_generation as sheet_generation
import app.services.storage as storage_mod
from app.api.rollback import rollback_diagram
from app.db.base import Base
from app.models import Artifact, Diagram, DiagramStatus
from app.models.project import Project
from app.models.stage import ProcessingStage, StageStatus, StageType
from modules.graph.core import canvas_state

GRAPH = {"nodes": [{"id": "n1", "x": 1, "y": 2}], "edges": []}
SHA = canvas_state.graph_projection_sha(GRAPH)


class AsyncOverSync:
    """Поверхность `AsyncSession`, которой пользуются откат и диспетчер, над `Session`."""

    def __init__(self, session):
        self.s = session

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
def world(tmp_path, monkeypatch):
    """Лист в OCR_BOUND, раскладка на текущую истину бежит (поколение NULL)."""
    from worker.utils import generation_guard

    monkeypatch.setattr(storage_mod.settings, "STORAGE_PATH", str(tmp_path))

    async def _validated(uid, db):
        return GRAPH

    async def _no_canvas(uid, db):
        return None, None, None

    dispatched = []

    async def _dispatch(name, args, headers=None):
        dispatched.append((name, args))
        return f"task-new-{len(dispatched)}"

    revoked = []
    monkeypatch.setattr(layout_dispatch, "_validated_graph", _validated)
    monkeypatch.setattr(layout_dispatch, "_canvas", _no_canvas)
    monkeypatch.setattr(dispatch_mod, "async_safe_dispatch", _dispatch)
    monkeypatch.setattr(sheet_generation, "_revoke_one", revoked.append)

    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine, tables=[
        Project.__table__, Diagram.__table__, Artifact.__table__, ProcessingStage.__table__])
    factory = sessionmaker(bind=engine, expire_on_commit=False)

    s = factory()
    s.add(Project(code="thermohydraulics", name="ТГ"))
    s.flush()
    uid = uuid.uuid4()
    s.add(Diagram(uid=uid, project_code="thermohydraulics", number=1,
                  original_filename="1.png", status=DiagramStatus.OCR_BOUND,
                  created_at=datetime(2026, 12, 6), updated_at=datetime(2026, 12, 6)))
    s.commit()
    s.close()

    # Старая задача раскладки стартовала: поколение запомнено, строка RUNNING.
    generation_guard.install()
    task_db = factory()
    found, gen = generation_guard.read_generation(task_db, str(uid))
    assert found
    generation_guard.bind(str(uid), gen, task_id="task-old")
    stage = ProcessingStage(diagram_uid=uid, stage_type=StageType.LAYOUT,
                            status=StageStatus.PENDING, attempt=1,
                            celery_task_id="task-old",
                            metrics_json=json.dumps({"source_sha": SHA}))
    stage.start()
    task_db.add(stage)
    task_db.commit()
    generation_guard.release()      # дальше — процесс API, он задачи не знает

    yield {"uid": uid, "gen": gen, "factory": factory, "task_db": task_db,
           "stage_id": stage.id, "dispatched": dispatched, "revoked": revoked,
           "guard": generation_guard}

    generation_guard.release()
    task_db.close()
    engine.dispose()


def _api_rollback(world, target):
    api = world["factory"]()
    try:
        return asyncio.run(rollback_diagram(
            world["uid"], target_status=target, db=AsyncOverSync(api),
            preserve_ocr=False, preserve_contours=False))
    finally:
        api.close()


def _stage(world, stage_id):
    s = world["factory"]()
    try:
        return s.get(ProcessingStage, stage_id).status
    finally:
        s.close()


def test_rollback_during_layout_redispatches(world):
    """Откат на бусину OCR при бегущей раскладке ставит НОВУЮ задачу, старая строка закрыта."""
    out = _api_rollback(world, "ocr_completed")

    assert out["layout"]["status"] == "dispatched", out["layout"]
    assert len(world["dispatched"]) == 1
    assert _stage(world, world["stage_id"]) is StageStatus.SKIPPED
    assert world["revoked"] == ["task-old"]

    # Старая задача падает на записи холста (сторож), затем закрывает свою строку.
    # Закрытие своей стадии сторож вообще-то пропускает (ревью Fable R1), но эту
    # строку откат уже закрыл SKIPPED: FAILED поверх показал бы лист упавшим —
    # запись отклонена, строка остаётся SKIPPED с причиной отката.
    guard = world["guard"]
    guard.bind(str(world["uid"]), world["gen"], task_id="task-old")
    task_db = world["task_db"]
    old = task_db.get(ProcessingStage, world["stage_id"])
    task_db.add(Artifact(diagram_uid=world["uid"], artifact_type="graph_canvas",
                         file_path="x/graph/graph_canvas.json", file_size=1,
                         mime_type="application/json"))
    with pytest.raises(guard.StaleGenerationError):
        task_db.commit()
    task_db.rollback()
    old.fail("stale", None)
    with pytest.raises(guard.StaleGenerationError):
        task_db.commit()
    task_db.rollback()
    guard.release()
    assert _stage(world, world["stage_id"]) is StageStatus.SKIPPED

    # Ни одной незавершённой строки, кроме новой задачи.
    s = world["factory"]()
    active = s.execute(select(ProcessingStage).where(
        ProcessingStage.status.in_([StageStatus.RUNNING, StageStatus.PENDING]))).scalars().all()
    assert [st.celery_task_id for st in active] == ["task-new-1"]
    s.close()


def test_rollback_without_layout_closes_running_stage(world):
    """Тот же класс для любого этапа: откат ниже контуров — раскладка не зовётся,
    но строка устаревшей задачи всё равно не остаётся RUNNING."""
    out = _api_rollback(world, "validated_graph")

    assert out["layout"] is None
    assert world["dispatched"] == []
    assert _stage(world, world["stage_id"]) is StageStatus.SKIPPED
    assert world["revoked"] == ["task-old"]


def test_operator_stage_without_task_is_left_alone(world):
    """Строка без celery-задачи — операторская (рамка `/start`, CVAT-операция): её
    закрывает свой эндпоинт, а сторож поколения ей не мешает. Откат её не трогает."""
    s = world["factory"]()
    frame = ProcessingStage(diagram_uid=world["uid"], stage_type=StageType.FRAME_REMOVAL,
                            status=StageStatus.PENDING, attempt=1)
    frame.start()
    s.add(frame)
    s.commit()
    frame_id = frame.id
    s.close()

    _api_rollback(world, "validated_graph")

    assert _stage(world, frame_id) is StageStatus.RUNNING
    assert _stage(world, world["stage_id"]) is StageStatus.SKIPPED


def test_broker_down_does_not_break_rollback(world, monkeypatch, caplog):
    """revoke упал — откат состоялся, строка закрыта, в логе warning."""
    def _down(task_id):
        raise ConnectionError("broker down")

    monkeypatch.setattr(sheet_generation, "_revoke_one", _down)
    with caplog.at_level("WARNING", logger="app.services.sheet_generation"):
        out = _api_rollback(world, "validated_graph")

    assert out["status"] == "validated_graph"
    assert _stage(world, world["stage_id"]) is StageStatus.SKIPPED
    assert "task-old" in caplog.text
    # ревью Fable R3: в записи — лист и причина (этап отката), не только task_id
    rec = [r for r in caplog.records if "task-old" in r.getMessage()][0]
    assert str(world["uid"]) in rec.getMessage()
    assert "rollback to validated_graph" in rec.getMessage()
    assert rec.uid == str(world["uid"])


def test_queued_layout_task_does_not_resurrect_closed_stage(world, monkeypatch):
    """revoke не догнал задачу в очереди: она стартует уже при НОВОМ номере листа
    (номер задачи из API берётся при старте), но строку, закрытую откатом, обратно
    в RUNNING не переводит и не считает — на текущую истину поставлена своя задача."""
    import app.db.session as session_mod
    from worker.tasks import layout as layout_task

    _api_rollback(world, "ocr_completed")
    assert _stage(world, world["stage_id"]) is StageStatus.SKIPPED

    monkeypatch.setattr(session_mod, "SessionLocal", world["factory"])
    # uid объектом: SQLite-тип Uuid строку в параметре не принимает (PG — принимает).
    out = layout_task.task_run_layout.run(world["uid"], world["stage_id"], SHA)

    assert out["status"] == "revoked"
    assert _stage(world, world["stage_id"]) is StageStatus.SKIPPED
