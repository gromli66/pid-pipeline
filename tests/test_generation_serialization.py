"""Ревью Fable круга 3 (road/sw-gen): откат и коммит задачи сериализованы на строке
листа; исключение сторожа «закрыть свою стадию» узкое; отзыв задачи логирует лист.

R1 — гонку на настоящем PostgreSQL здесь не поднять (в tests/ нет PG-фикстуры):
тесты проверяют, что ВСЕ точки bump берут строку листа `FOR UPDATE` первым запросом
(до purge), а сторож на каждом коммите задачи читает номер под блокировкой. Сама
гонка воспроизводится скриптами на PG16 (отчёт круга 3).
"""

import asyncio
import logging
import uuid
from datetime import datetime

import pytest
from sqlalchemy import create_engine, event
from sqlalchemy import delete as sa_delete
from sqlalchemy.dialects import postgresql
from sqlalchemy.orm import Session, sessionmaker

import app.services.storage as storage_mod
from app.db.base import Base
from app.models import Artifact, Diagram, DiagramStatus
from app.models.project import Project
from app.models.stage import ProcessingStage, StageStatus, StageType
from worker.utils import generation_guard as guard
from worker.utils.db_helpers import fail_stage


def _pg(stmt) -> str:
    return str(stmt.compile(dialect=postgresql.dialect())).upper()


def _is_sheet_lock(stmt) -> bool:
    """SELECT строки листа с блокировкой (FOR UPDATE)."""
    if isinstance(stmt, type(sa_delete(Artifact))) or not hasattr(stmt, "column_descriptions"):
        return False
    try:
        entity = stmt.column_descriptions[0]["entity"]
    except (IndexError, KeyError, AttributeError):
        return False
    return entity is Diagram and "FOR UPDATE" in _pg(stmt)


class _Recorder:
    """Журнал запросов поддельной AsyncSession эндпоинта."""

    def __init__(self, inner):
        self.inner = inner
        self.log = []

    async def execute(self, stmt):
        self.log.append(stmt)
        return await self.inner.execute(stmt)

    def __getattr__(self, name):
        return getattr(self.inner, name)


def _assert_lock_first(log):
    assert log, "эндпоинт не сделал ни одного запроса"
    assert _is_sheet_lock(log[0]), (
        "первый запрос транзакции bump — не SELECT листа FOR UPDATE: " + _pg(log[0]))
    deletes = [i for i, s in enumerate(log) if isinstance(s, type(sa_delete(Artifact)))]
    assert all(i > 0 for i in deletes)


# ───────────────────────── R1 (А): точки bump блокируют лист до purge ─────────────────────────

def test_rollback_locks_sheet_before_purge(tmp_path, monkeypatch):
    from tests.test_rollback_endpoint import FakeDB, _diagram, _rollback

    monkeypatch.setattr(storage_mod.settings, "STORAGE_PATH", str(tmp_path))
    db = _Recorder(FakeDB(_diagram("built")))
    _rollback(db.inner.diagram, "skeletonized", db=db)
    _assert_lock_first(db.log)


def test_cvat_reopen_locks_sheet_before_purge(tmp_path, monkeypatch):
    import app.api.cvat as cvat_api
    from tests.test_rollback_endpoint import UID, CvatDB, _diagram

    monkeypatch.setattr(storage_mod.settings, "STORAGE_PATH", str(tmp_path))
    diagram = _diagram("skeletonized")
    diagram.cvat_task_id, diagram.cvat_job_id = 42, 43
    db = _Recorder(CvatDB(diagram))
    asyncio.run(cvat_api.reopen_bbox_validation(UID, db=db))
    _assert_lock_first(db.log)


def test_frame_save_locks_sheet_first(tmp_path, monkeypatch):
    import app.api.frame as frame_api
    from tests.test_rollback_endpoint import UID, FakeDB, _diagram

    monkeypatch.setattr(storage_mod.settings, "STORAGE_PATH", str(tmp_path))

    async def _none(uid, db):
        return None

    class _File:
        content_type = "image/png"

        async def read(self):
            return b"\x89PNG\r\n\x1a\n"

    class _DB(FakeDB):
        def add(self, obj):
            pass

    monkeypatch.setattr(frame_api, "_get_cleaned_artifact", _none)
    db = _Recorder(_DB(_diagram("cleaning_frame")))
    asyncio.run(frame_api.save_cleaned_image(UID, file=_File(), db=db))
    _assert_lock_first(db.log)
    assert db.inner.diagram.generation == 1


# ───────────────────────── мир на sqlite: лист, задача, откат ─────────────────────────

@pytest.fixture
def world():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine, tables=[
        Project.__table__, Diagram.__table__, Artifact.__table__, ProcessingStage.__table__])
    s = sessionmaker(bind=engine)()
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
    yield engine, uid
    guard.release()
    engine.dispose()


def _stage(engine, uid, task_id):
    s = sessionmaker(bind=engine)()
    st = ProcessingStage(diagram_uid=uid, stage_type=StageType.LAYOUT,
                         status=StageStatus.PENDING, attempt=1, celery_task_id=task_id)
    st.start()
    s.add(st)
    s.commit()
    sid = st.id
    s.close()
    return sid


def _bump(engine, uid):
    """Откат, не закрывший строку (гонка start_stage/откат на круге 3)."""
    from app.services.sheet_generation import bump_generation

    s = sessionmaker(bind=engine)()
    bump_generation(s.get(Diagram, uid))
    s.commit()
    s.close()


def _status(engine, sid):
    s = sessionmaker(bind=engine)()
    try:
        return s.get(ProcessingStage, sid).status
    finally:
        s.close()


# ───────────────────────── R1 (Б): сторож читает номер под блокировкой ─────────────────────────

def test_guard_reads_generation_locked_on_every_task_commit(world):
    """Коммит start_stage (лист не трогает) тоже ждёт транзакцию отката: иначе откат,
    прочитавший стадии раньше, не видит RUNNING-строку, и она висит навсегда."""
    engine, uid = world
    db = sessionmaker(bind=engine, autoflush=False)()
    seen = []

    @event.listens_for(db, "do_orm_execute")
    def _spy(state):
        if state.is_select and "GENERATION" in _pg(state.statement):
            seen.append(_pg(state.statement))

    guard.bind(str(uid), None, task_id="task-1")
    st = ProcessingStage(diagram_uid=uid, stage_type=StageType.GRAPH_BUILDING,
                         status=StageStatus.PENDING, attempt=1, celery_task_id="task-1")
    st.start()
    db.add(st)
    db.commit()
    db.close()
    assert seen, "сторож не читал номер листа"
    assert all(" FOR " in q for q in seen), seen


# ───────────────────────── R2 С2: autoflush не превращает закрытие в «уже закрыто» ─────────────────────────

def test_stage_close_on_autoflush_session_is_not_rejected(world):
    """autoflush=True: чтение номера сбрасывало FAILED раньше проверки «уже закрыто»,
    и закрытие своей RUNNING-стадии отклонялось всегда — RUNNING навсегда."""
    engine, uid = world
    sid = _stage(engine, uid, "task-old")
    _bump(engine, uid)

    guard.bind(str(uid), None, task_id="task-old")
    db = sessionmaker(bind=engine, autoflush=True)()
    fail_stage(db.get(ProcessingStage, sid), "boom")
    db.commit()                     # без явного flush
    db.close()
    guard.release()
    assert _status(engine, sid) is StageStatus.FAILED


def test_stage_close_after_rollback_on_autoflush_session_is_not_rejected(world):
    """Путь задач (`persist_failed_attempt`, ветка except): rollback → fail_stage →
    commit. После rollback строка истекла; `stage.fail` дочитывает её, autoflush
    отправляет уже выставленный FAILED в БД, и проверка «уже закрыто» видела
    СВОЮ запись — закрытие отклонялось, RUNNING навсегда."""
    engine, uid = world
    sid = _stage(engine, uid, "task-old")
    guard.bind(str(uid), None, task_id="task-old")
    db = sessionmaker(bind=engine, autoflush=True)()
    stage = db.get(ProcessingStage, sid)
    guard.release()
    _bump(engine, uid)

    guard.bind(str(uid), None, task_id="task-old")
    db.rollback()
    fail_stage(stage, "boom")
    db.commit()
    db.close()
    guard.release()
    assert _status(engine, sid) is StageStatus.FAILED


# ───────────────────────── R2 С4: своя стадия — стадия ЭТОЙ задачи ─────────────────────────

def test_stale_task_cannot_close_other_task_stage(world):
    """Устаревшая задача закрывает FAILED стадию другой задачи листа (новое поколение) —
    коммит отклонён, строка остаётся PENDING/RUNNING."""
    engine, uid = world
    _bump(engine, uid)
    other = _stage(engine, uid, "task-new")          # задача нового поколения

    guard.bind(str(uid), None, task_id="task-old")   # старая задача, поколение NULL
    db = sessionmaker(bind=engine, autoflush=False)()
    fail_stage(db.get(ProcessingStage, other), "written by the stale task")
    with pytest.raises(guard.StaleGenerationError):
        db.commit()
    db.rollback()
    db.close()
    guard.release()
    assert _status(engine, other) is StageStatus.RUNNING


def test_stale_task_still_closes_its_own_stage(world):
    engine, uid = world
    own = _stage(engine, uid, "task-old")
    _bump(engine, uid)

    guard.bind(str(uid), None, task_id="task-old")
    db = sessionmaker(bind=engine, autoflush=False)()
    fail_stage(db.get(ProcessingStage, own), "boom")
    db.commit()
    db.close()
    guard.release()
    assert _status(engine, own) is StageStatus.FAILED


def test_capture_binds_task_id(world):
    engine, uid = world

    class _Req:
        id = "celery-42"
        headers = {}

    tok = guard.capture_for_task(_Req(), (str(uid),), {}, sessionmaker(bind=engine))
    try:
        assert guard.current_task_id() == "celery-42"
    finally:
        guard.release(tok)
    assert guard.current_task_id() is None


# ───────────────────────── R3: сбой отзыва — с листом и причиной ─────────────────────────

def test_revoke_failure_logs_sheet_and_reason(monkeypatch, caplog):
    import app.services.sheet_generation as sg

    def _down(task_id):
        raise ConnectionError("broker down")

    monkeypatch.setattr(sg, "_revoke_one", _down)
    uid = "50110bac-1111-2222-3333-444455556666"
    with caplog.at_level(logging.WARNING, logger=sg.logger.name):
        sg.revoke_stale_tasks(["t-1"], diagram_uid=uid, reason="stopped: rollback to ocr_completed")
    rec = [r for r in caplog.records if "t-1" in r.getMessage()]
    assert rec, caplog.text
    msg = rec[0].getMessage()
    assert uid in msg and "rollback to ocr_completed" in msg
    assert rec[0].uid == uid
    assert rec[0].reason == "stopped: rollback to ocr_completed"
    assert rec[0].task_id == "t-1"
