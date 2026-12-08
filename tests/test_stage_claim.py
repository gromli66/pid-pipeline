# -*- coding: utf-8 -*-
"""Ф9 в узком виде: одна задача этапа на лист и поколение (дорожка A 08.12).

Что было до правки: поколение + `FOR UPDATE` разводили задачу и ОТКАТ, но две
задачи одного этапа одного листа в одном поколении (двойной клик, `/ocr/start`
плюс авто-OCR подтверждения, повтор доставки) обе проходили сторожа и считали
параллельно; на финише вторая падала на уникальности строки артефакта и уводила
лист в ERROR.

Гонка здесь — настоящая, на двух потоках, на sqlite-файле, где транзакция
берётся `BEGIN IMMEDIATE` (замок всей БД вместо строки листа PostgreSQL). Что на
PG сериализует именно строка листа, показывает клетка «первый запрос — SELECT
листа FOR UPDATE» (приём `tests/test_generation_serialization.py`).
"""
import threading
import uuid
from datetime import datetime, timedelta

import pytest
from celery.exceptions import Ignore
from sqlalchemy import create_engine, event
from sqlalchemy.dialects import postgresql
from sqlalchemy.orm import sessionmaker

from app.db.base import Base
from app.models import Diagram, DiagramStatus
from app.models.project import Project
from app.models.stage import ProcessingStage, StageStatus, StageType
from worker.utils import generation_guard

OCR_TASK = "worker.tasks.ocr.task_run_ocr"


@pytest.fixture
def world(tmp_path, monkeypatch):
    engine = create_engine(f"sqlite:///{tmp_path / 'db.sqlite'}",
                           connect_args={"check_same_thread": False,
                                         "timeout": 30},
                           isolation_level=None)

    @event.listens_for(engine, "begin")
    def _immediate(conn):
        conn.exec_driver_sql("BEGIN IMMEDIATE")

    Base.metadata.create_all(engine, tables=[
        Project.__table__, Diagram.__table__, ProcessingStage.__table__])
    factory = sessionmaker(bind=engine)
    s = factory()
    s.add(Project(code="thermohydraulics", name="ТГ"))
    uid = uuid.uuid4()
    s.add(Diagram(uid=uid, project_code="thermohydraulics", number=1,
                  original_filename="1.png", status=DiagramStatus.BUILT,
                  created_at=datetime(2026, 12, 8), updated_at=datetime(2026, 12, 8)))
    s.commit()
    s.close()
    import app.db.session as session_mod
    monkeypatch.setattr(session_mod, "SessionLocal", factory)
    generation_guard.install()
    generation_guard.release()
    yield factory, str(uid)
    generation_guard.release()
    engine.dispose()


def _rows(factory, uid):
    s = factory()
    try:
        return [(r.stage_type, r.status, r.celery_task_id)
                for r in s.query(ProcessingStage).filter(
                    ProcessingStage.diagram_uid == uuid.UUID(uid)).all()]
    finally:
        s.close()


def test_two_tasks_of_one_stage_race_only_one_starts(world):
    """Гонка: две задачи OCR одного листа стартуют одновременно — тело получает одна."""
    from types import SimpleNamespace

    from worker.utils.generation_guard import GenerationGuardedTask

    factory, uid = world
    barrier = threading.Barrier(2, timeout=10)
    outcome = {}

    def _start(task_id):
        # Настоящий `before_start` задачи OCR; «задача» — её поля, без брокера.
        me = SimpleNamespace(name=OCR_TASK, time_limit=3600,
                             request=SimpleNamespace(id=task_id, retries=0,
                                                     headers={}))
        try:
            barrier.wait()
            GenerationGuardedTask.before_start(me, task_id, [uid], {})
            outcome[task_id] = "started"
        except Ignore:
            outcome[task_id] = "ignored"
        finally:
            generation_guard.release()

    threads = [threading.Thread(target=_start, args=(f"t-{i}",), daemon=True)
               for i in (1, 2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(30)
    assert sorted(outcome.values()) == ["ignored", "started"], outcome
    rows = _rows(factory, uid)
    assert len(rows) == 1 and rows[0][1] == StageStatus.PENDING, rows


def test_claim_is_adopted_by_start_stage(world):
    from worker.utils import stage_claim
    from worker.utils.db_helpers import start_stage

    factory, uid = world
    stage_claim.claim_stage(factory, OCR_TASK, "t-1", uid)
    db = factory()
    try:
        st = start_stage(db, uuid.UUID(uid), StageType.OCR, celery_task_id="t-1")
        assert st.status == StageStatus.RUNNING and st.attempt == 1
    finally:
        db.close()
    assert _rows(factory, uid) == [(StageType.OCR, StageStatus.RUNNING, "t-1")]
    stage_claim.release(factory)                      # уже стадия — не трогать
    assert len(_rows(factory, uid)) == 1


def test_unused_claim_is_released(world):
    from worker.utils import stage_claim

    factory, uid = world
    stage_claim.claim_stage(factory, OCR_TASK, "t-1", uid)
    stage_claim.release(factory)                      # ранний выход задачи
    assert _rows(factory, uid) == []
    stage_claim.claim_stage(factory, OCR_TASK, "t-2", uid)   # следующая проходит


def test_retry_other_stage_and_dead_row_do_not_block(world):
    from worker.utils import stage_claim

    factory, uid = world
    stage_claim.claim_stage(factory, OCR_TASK, "t-1", uid)
    stage_claim.claim_stage(factory, OCR_TASK, "t-1", uid)          # повтор той же задачи
    stage_claim.claim_stage(factory, "worker.tasks.graph.task_build_graph", "g-1", uid)
    with pytest.raises(Ignore):
        stage_claim.claim_stage(factory, OCR_TASK, "t-2", uid)
    s = factory()                                    # строка убитого процесса
    for r in s.query(ProcessingStage).all():
        r.status = StageStatus.RUNNING
        r.started_at = r.created_at = datetime.utcnow() - timedelta(hours=5)
    s.commit()
    s.close()
    stage_claim.claim_stage(factory, OCR_TASK, "t-3", uid, ttl_s=3600)
    # не охраняемый этап (FXML: последний запрос с новыми параметрами побеждает)
    assert stage_claim.claim_stage(
        factory, "worker.tasks.graph.task_generate_fxml", "f-1", uid) is None


def test_first_query_locks_the_sheet_row(world):
    """На PostgreSQL сериализует строка листа: первый запрос заявки — её FOR UPDATE."""
    from worker.utils import stage_claim

    factory, uid = world
    seen = []

    def _spy_factory():
        s = factory()

        @event.listens_for(s, "do_orm_execute")
        def _spy(state):
            seen.append(str(state.statement.compile(
                dialect=postgresql.dialect())).upper())
        return s

    stage_claim.claim_stage(_spy_factory, OCR_TASK, "t-1", uid)
    assert seen and "FROM DIAGRAMS" in seen[0] and "FOR UPDATE" in seen[0], seen[:1]
