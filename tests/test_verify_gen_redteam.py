"""Проверка починки 07.12, red-team (road/sw-gen). xfail(strict) — известные 🟡 усиления
сторожа, сегодня недостижимые из кода воркера; позеленеет — снять пометку.

Red-team: попытки сломать починку отката при бегущей задаче (road/sw-gen)."""
import asyncio
import json
import uuid
from datetime import datetime

import pytest
from sqlalchemy import create_engine, select, text
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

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
from worker.utils import generation_guard as guard
from worker.utils.db_helpers import fail_stage, set_diagram_error

GRAPH = {"nodes": [{"id": "n1", "x": 1, "y": 2}], "edges": []}
SHA = canvas_state.graph_projection_sha(GRAPH)


class AsyncOverSync:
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
    monkeypatch.setattr(storage_mod.settings, "STORAGE_PATH", str(tmp_path))

    async def _validated(uid, db):
        return GRAPH

    async def _no_canvas(uid, db):
        return None, None, None

    dispatched = []

    async def _dispatch(name, args):
        dispatched.append((name, args))
        return f"task-new-{len(dispatched)}"

    revoked = []
    monkeypatch.setattr(layout_dispatch, "_validated_graph", _validated)
    monkeypatch.setattr(layout_dispatch, "_canvas", _no_canvas)
    monkeypatch.setattr(dispatch_mod, "async_safe_dispatch", _dispatch)
    monkeypatch.setattr(sheet_generation, "_revoke_one", revoked.append)

    engine = create_engine("sqlite:///:memory:", poolclass=StaticPool,
                           connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine, tables=[
        Project.__table__, Diagram.__table__, Artifact.__table__, ProcessingStage.__table__])
    # API: как AsyncSessionLocal (autoflush=False, expire_on_commit=False)
    api_factory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    # воркер: как app.db.session.SessionLocal (autoflush=False)
    worker_factory = sessionmaker(bind=engine, autoflush=False, autocommit=False)

    s = api_factory()
    s.add(Project(code="thermohydraulics", name="ТГ"))
    s.flush()
    uid = uuid.uuid4()
    s.add(Diagram(uid=uid, project_code="thermohydraulics", number=1,
                  original_filename="1.png", status=DiagramStatus.OCR_BOUND,
                  created_at=datetime(2026, 12, 6), updated_at=datetime(2026, 12, 6)))
    s.commit()
    s.close()

    guard.install()
    guard.release()
    w = {"uid": uid, "api": api_factory, "worker": worker_factory,
         "dispatched": dispatched, "revoked": revoked}
    yield w
    guard.release()
    engine.dispose()


def _start_task(world, stage_type=StageType.LAYOUT, task_id="task-old", sha=SHA):
    """Задача стартовала: поколение привязано, строка RUNNING. Возвращает (db, stage_id, gen)."""
    db = world["worker"]()
    found, gen = guard.read_generation(db, str(world["uid"]))
    guard.bind(str(world["uid"]), gen)
    stage = ProcessingStage(diagram_uid=world["uid"], stage_type=stage_type,
                            status=StageStatus.PENDING, attempt=1, celery_task_id=task_id,
                            metrics_json=json.dumps({"source_sha": sha}))
    stage.start()
    db.add(stage)
    db.commit()
    sid = stage.id
    guard.release()
    return db, sid, gen


def _rollback(world, target):
    api = world["api"]()
    try:
        return asyncio.run(rollback_diagram(
            world["uid"], target_status=target, db=AsyncOverSync(api),
            preserve_ocr=False, preserve_contours=False))
    finally:
        api.close()


def _bump_only(world):
    """Поколение ушло вперёд, а строку задачи никто не закрыл (остаток 1 отчёта:
    гонка start_stage/откат; так же — любая будущая точка bump без close)."""
    s = world["api"]()
    d = s.execute(select(Diagram).where(Diagram.uid == world["uid"])).scalar_one()
    sheet_generation.bump_generation(d)
    s.commit()
    s.close()


def _status(world, sid):
    s = world["api"]()
    try:
        return s.get(ProcessingStage, sid).status
    finally:
        s.close()


def _row(world, sid):
    s = world["api"]()
    try:
        st = s.get(ProcessingStage, sid)
        return st.status, st.error_message
    finally:
        s.close()


# ───────────────────────── (d) закрытая откатом строка перезаписана ─────────────────────────

@pytest.mark.xfail(strict=True, reason='🟡 _already_closed видит только session.dirty: после flush FAILED ложится поверх SKIPPED отката (боевой SessionLocal autoflush=False — сегодня недостижимо)')
def test_d_flush_before_commit_writes_failed_over_skipped(world):
    """fail_stage → flush → commit: FAILED ложится поверх SKIPPED отката.

    `_already_closed` смотрит только session.dirty в момент commit; после flush
    dirty пуст, работает метка _STAGE_CLOSED, и проверка «уже закрыта» пропускается."""
    db, sid, gen = _start_task(world)
    _rollback(world, "validated_graph")
    assert _status(world, sid) is StageStatus.SKIPPED

    guard.bind(str(world["uid"]), gen)
    db.rollback()
    stage = db.get(ProcessingStage, sid)
    fail_stage(stage, "boom")
    db.flush()                       # или любой запрос сессии с autoflush=True
    try:
        db.commit()
    except guard.StaleGenerationError:
        db.rollback()
    guard.release()
    assert _row(world, sid)[0] is StageStatus.SKIPPED, _row(world, sid)


@pytest.mark.xfail(strict=True, reason='🟡 то же через autoflush запроса между fail_stage и commit')
def test_d_autoflush_session_query_between_fail_and_commit(world):
    """То же без явного flush — на сессии с autoflush=True (так собраны стенды
    tests/test_rollback_running_stages.py; боевой SessionLocal — autoflush=False)."""
    db, sid, gen = _start_task(world)
    _rollback(world, "validated_graph")
    guard.bind(str(world["uid"]), gen)
    db.rollback()
    db.autoflush = True
    stage = db.get(ProcessingStage, sid)
    fail_stage(stage, "boom")
    db.query(Diagram).filter(Diagram.uid == world["uid"]).first()   # читаем лист для лога
    try:
        db.commit()
    except guard.StaleGenerationError:
        db.rollback()
    guard.release()
    assert _row(world, sid)[0] is StageStatus.SKIPPED, _row(world, sid)


# ───────────────────────── (e) строка НОВОГО поколения закрыта старой задачей ─────────────────────────

@pytest.mark.xfail(strict=True, reason='🟡 R1: «своя стадия» = любая стадия листа, не своя по id')
def test_e_stale_task_may_fail_new_generation_stage(world):
    """«Своя стадия» у R1 — любая стадия листа: старая задача закрывает FAILED
    бегущую строку НОВОЙ раскладки, поставленной откатом."""
    db, sid, gen = _start_task(world)
    out = _rollback(world, "ocr_completed")
    new_id = out["layout"]["stage_id"]
    assert _status(world, new_id) is StageStatus.PENDING

    guard.bind(str(world["uid"]), gen)
    db.rollback()
    new_stage = db.get(ProcessingStage, new_id)
    fail_stage(new_stage, "written by the stale task")
    try:
        db.commit()
    except guard.StaleGenerationError:
        db.rollback()
    guard.release()
    assert _status(world, new_id) is StageStatus.PENDING, _row(world, new_id)


# ───────────────────────── (c) R1 пропускает запись помимо закрытия стадии ─────────────────────────

@pytest.mark.xfail(strict=True, reason='🟡 bulk_insert_mappings мимо after_flush/do_orm_execute проходит через R1')
def test_c_bulk_mappings_ride_along_with_stage_close(world):
    """bulk_insert_mappings идёт мимо unit of work, flush и do_orm_execute."""
    db, sid, gen = _start_task(world)
    _bump_only(world)
    guard.bind(str(world["uid"]), gen)
    db.rollback()
    stage = db.get(ProcessingStage, sid)
    db.bulk_insert_mappings(Artifact, [dict(
        diagram_uid=world["uid"], artifact_type="graph_canvas",
        file_path="x/graph/graph_canvas.json", file_size=1, mime_type="application/json")])
    fail_stage(stage, "boom")
    try:
        db.commit()
    except guard.StaleGenerationError:
        db.rollback()
    guard.release()
    s = world["api"]()
    n = len(s.execute(select(Artifact)).scalars().all())
    s.close()
    assert n == 0, "stale task committed an Artifact row through the R1 bypass"


@pytest.mark.xfail(strict=True, reason='🟡 session.connection().execute проходит через R1')
def test_c_connection_execute_rides_along_with_stage_close(world):
    """session.connection().execute(UPDATE diagrams ...) — мимо do_orm_execute:
    старая задача возвращает листу статус ERROR после отката."""
    db, sid, gen = _start_task(world)
    _bump_only(world)
    guard.bind(str(world["uid"]), gen)
    db.rollback()
    stage = db.get(ProcessingStage, sid)
    db.connection().execute(text("UPDATE diagrams SET error_message = 'late write'"))
    fail_stage(stage, "boom")
    try:
        db.commit()
    except guard.StaleGenerationError:
        db.rollback()
    guard.release()
    s = world["api"]()
    msg = s.execute(select(Diagram.error_message)).scalar_one()
    s.close()
    assert msg is None, "stale task changed the Diagram row through the R1 bypass"


# ───────────────────────── (a) строка остаётся RUNNING навсегда ─────────────────────────

@pytest.mark.xfail(strict=True, reason='🟡 в мс-гонке финальная ветка отказа не-раскладочных этапов коммитит fail_stage вместе с Diagram — R1 не срабатывает, строка RUNNING (только показ)')
def test_a_non_layout_final_fail_path_leaves_stage_running(world):
    """Остаток 1 отчёта: «строку закроет сама задача: fail_stage пропустит R1».
    Это верно только для layout и persist_failed_attempt. Финальная ветка отказа
    остальных 8 этапов (graph/skeleton/ocr/junction/detection/direction/contours/
    segmentation) — fail_stage + set_diagram_error в ОДНОМ коммите; в нём строка
    листа, R1 не срабатывает, set_diagram_error глотает StaleGenerationError."""
    db, sid, gen = _start_task(world, stage_type=StageType.GRAPH_BUILDING)
    _bump_only(world)                 # гонка: откат строку не увидел
    guard.bind(str(world["uid"]), gen)
    stage = db.get(ProcessingStage, sid)
    # дословно worker/tasks/graph.py:446-448
    fail_stage(stage, "boom", "tb")
    set_diagram_error(db, world["uid"], "boom", "building_graph")
    db.close()
    guard.release()
    assert _status(world, sid) is not StageStatus.RUNNING, "stage is RUNNING forever"


@pytest.mark.xfail(strict=True, reason='nit: text(SELECT) считается чужой записью и выключает R1')
def test_a_text_select_disables_r1(world):
    """do_orm_execute: у text() is_select == False — безобидный SELECT через text()
    помечает транзакцию «чужой записью», и закрытие своей стадии отклоняется."""
    db, sid, gen = _start_task(world)
    _bump_only(world)
    guard.bind(str(world["uid"]), gen)
    db.rollback()
    stage = db.get(ProcessingStage, sid)
    db.execute(text("SELECT 1"))
    fail_stage(stage, "boom")
    try:
        db.commit()
    except guard.StaleGenerationError:
        db.rollback()
    guard.release()
    assert _status(world, sid) is StageStatus.FAILED, _row(world, sid)


@pytest.mark.xfail(strict=True, reason='nit: чужая запись в откаченном savepoint выключает R1')
def test_a_savepoint_rolled_back_disables_r1(world):
    """Чужая запись в откатанном savepoint: в БД её нет, но метка остаётся."""
    db, sid, gen = _start_task(world)
    _bump_only(world)
    guard.bind(str(world["uid"]), gen)
    db.rollback()
    stage = db.get(ProcessingStage, sid)
    sp = db.begin_nested()
    db.add(Artifact(diagram_uid=world["uid"], artifact_type="graph_canvas",
                    file_path="x", file_size=1, mime_type="application/json"))
    db.flush()
    sp.rollback()
    fail_stage(stage, "boom")
    try:
        db.commit()
    except guard.StaleGenerationError:
        db.rollback()
    guard.release()
    assert _status(world, sid) is StageStatus.FAILED, _row(world, sid)


# ───────────────────────── (b) already_running для мёртвой задачи ─────────────────────────

def test_b_pending_layout_row_without_task_id_blocks_forever(world):
    """Диспетчер коммитит строку PENDING без celery_task_id, потом шлёт задачу и
    вторым коммитом пишет id. Процесс API умер между коммитами (деплой) — строка
    PENDING без задачи. Откат её не закрывает (фильтр celery_task_id IS NOT NULL),
    force=True отвечает already_running — навсегда."""
    s = world["api"]()
    orphan = ProcessingStage(diagram_uid=world["uid"], stage_type=StageType.LAYOUT,
                             status=StageStatus.PENDING, attempt=1,
                             metrics_json=json.dumps({"source_sha": SHA}))
    s.add(orphan)
    s.commit()
    s.close()

    out = _rollback(world, "ocr_completed")
    assert out["layout"]["status"] == "dispatched", out["layout"]
    # и навсегда: повторный вызов диспетчера отвечает так же
