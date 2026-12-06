"""Поколение листа на НАСТОЯЩЕМ Celery (red-team п. 25: повторная доставка, откат
посреди задачи, повтор задачи).

Юнит-тесты сторожа (`tests/test_sheet_generation.py`) подделывают запрос задачи
`SimpleNamespace(headers=...)`. Здесь — воркер в процессе (`start_worker`, пул
solo) и брокер в памяти: заголовок идёт через kombu, хуки — через трассировщик
Celery, как на бою. Брокер и БД — без сети; Redis и Postgres не нужны.
"""

import threading
import uuid
from datetime import datetime

import pytest
from celery import Celery
from celery.contrib.testing.worker import start_worker
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import worker.celery_app  # noqa: F401 — сигналы сторожа (они глобальные у Celery)
from app.db.base import Base
from app.models import Diagram, DiagramStatus
from app.models.project import Project
from app.services.sheet_generation import bump_generation
from worker.utils import generation_guard as guard


@pytest.fixture
def db(monkeypatch):
    """Общая SQLite в памяти для теста и потока воркера; её же видят сигналы."""
    import app.db.session as db_session

    engine = create_engine("sqlite://", connect_args={"check_same_thread": False},
                           poolclass=StaticPool)
    Base.metadata.create_all(engine, tables=[Project.__table__, Diagram.__table__])
    factory = sessionmaker(bind=engine, autoflush=False)
    monkeypatch.setattr(db_session, "SessionLocal", factory)
    s = factory()
    s.add(Project(code="thermohydraulics", name="ТГ"))
    s.commit()
    s.close()
    yield factory
    engine.dispose()


def _sheet(factory, generation=None):
    s = factory()
    n = s.query(Diagram).count() + 1
    d = Diagram(uid=uuid.uuid4(), project_code="thermohydraulics", number=n,
                original_filename=f"{n}.png", status=DiagramStatus.BUILDING_GRAPH,
                created_at=datetime(2026, 12, 6), updated_at=datetime(2026, 12, 6),
                generation=generation)
    s.add(d)
    s.commit()
    uid = str(d.uid)
    s.close()
    return uid


def _bump(factory, uid):
    s = factory()
    bump_generation(s.get(Diagram, uuid.UUID(uid)))
    s.commit()
    s.close()


@pytest.fixture
def app_and_log(monkeypatch):
    # conftest ставит CELERY_BROKER_URL на Redis, а у Celery переменная окружения
    # главнее аргумента broker= — без неё брокер в памяти.
    monkeypatch.delenv("CELERY_BROKER_URL", raising=False)
    monkeypatch.delenv("CELERY_RESULT_BACKEND", raising=False)
    app = Celery("gen_test", broker="memory://", backend="cache+memory://",
                 task_cls="worker.utils.generation_guard:GenerationGuardedTask")
    app.conf.update(task_acks_late=True, task_reject_on_worker_lost=True,
                    worker_hijack_root_logger=False)
    log = []
    return app, log


def test_header_reaches_real_task_and_stale_queue_is_skipped(db, app_and_log):
    """Задача поставлена из API при номере NULL; лист откатили, пока она ждала
    очереди — тело не выполняется ни разу (Ignore до старта)."""
    app, log = app_and_log
    gate = threading.Event()

    @app.task(name="t.build")
    def build(diagram_uid):
        log.append(("run", diagram_uid, guard.current()))
        return "ok"

    @app.task(name="t.hold")
    def hold():
        gate.wait(10)        # держит единственный слот воркера, пока идёт откат

    uid = _sheet(db)
    with start_worker(app, perform_ping_check=False):
        hold.delay()
        res_stale = build.delay(uid)          # номер NULL — в заголовке
        _bump(db, uid)                        # откат, пока задача в очереди
        res_new = build.delay(uid)            # после отката — номер 1
        gate.set()
        # очередь FIFO, пул solo: устаревшая задача снята раньше, чем пошла новая
        res_new.get(timeout=10)
    assert log == [("run", uid, (uid, 1))]
    # Снятая задача состояния не пишет: её результат навсегда PENDING (ждать
    # `.get()` на нём нельзя — клиент следит за строками стадий, не за Celery).
    assert res_stale.state == "PENDING"


def test_retry_after_rollback_mid_task_is_dropped(db, app_and_log):
    """Откат посреди задачи: задача падает и просит повтор; повтор несёт ЕЁ номер и
    снимается до старта, второго прогона по откатанному листу нет."""
    app, log = app_and_log

    @app.task(name="t.flaky", bind=True, max_retries=2, default_retry_delay=0)
    def flaky(self, diagram_uid):
        log.append(("run", self.request.retries, guard.current()))
        if self.request.retries == 0:
            _bump(db, diagram_uid)            # оператор откатил лист, пока шла задача
            raise self.retry(exc=RuntimeError("boom"), countdown=0)
        return "second run"

    @app.task(name="t.mark")
    def mark():
        log.append(("mark",))

    uid = _sheet(db, generation=4)
    with start_worker(app, perform_ping_check=False):
        from celery.signals import task_retry

        retried = threading.Event()

        def _on_retry(**_kw):
            retried.set()

        task_retry.connect(_on_retry, weak=False)
        try:
            flaky.delay(uid)
            assert retried.wait(10), "повтор не поставлен"   # повтор уже в очереди
        finally:
            task_retry.disconnect(_on_retry)
        # Повтор уходит в очередь и снимается до старта; его результат так и
        # остаётся RETRY — ждём по журналу, а затем ещё одной задачей-меткой:
        # она встанет в очередь за повтором (FIFO, пул solo).
        marker = mark.delay()
        marker.get(timeout=10)
    assert log == [("run", 0, (uid, 4)), ("mark",)]


def test_redelivered_copy_same_generation_runs(db, app_and_log):
    """Повторная доставка БЕЗ отката (потерянный воркер, окно невидимости): копия
    того же поколения не снимается — работает как раньше (идемпотентность задачи)."""
    app, log = app_and_log

    @app.task(name="t.copy")
    def copy(diagram_uid):
        log.append(guard.current())
        return "ok"

    uid = _sheet(db, generation=2)
    with start_worker(app, perform_ping_check=False):
        a = copy.apply_async((uid,))
        b = copy.apply_async((uid,), headers={"pid_generation": {"uid": uid, "gen": 2}})
        a.get(timeout=10)
        b.get(timeout=10)
    assert log == [(uid, 2), (uid, 2)]
    assert guard.current() is None            # номер не утёк из задачи


def test_rejected_commit_is_not_retried(db, app_and_log):
    """Откат посреди задачи, задача коммитит результат: коммит отклонён, а общий
    `except Exception` задачи просит повтор. Повтора нет (Ignore), второго
    прогона нет, строка листа не тронута."""
    from celery.signals import task_retry

    app, log = app_and_log
    retried = []

    def _on_retry(**_kw):
        retried.append(True)

    @app.task(name="t.commit", bind=True, max_retries=2, default_retry_delay=0)
    def commit_task(self, diagram_uid):
        log.append(("run", self.request.retries))
        s = db()
        try:
            _bump(db, diagram_uid)                    # откат посреди задачи
            d = s.get(Diagram, uuid.UUID(diagram_uid))
            d.status = DiagramStatus.BUILT
            s.commit()
        except Exception as exc:                      # как в worker/tasks/*.py
            s.rollback()
            raise self.retry(exc=exc)
        finally:
            s.close()

    @app.task(name="t.mark2")
    def mark():
        log.append(("mark",))

    uid = _sheet(db)
    task_retry.connect(_on_retry, weak=False)
    try:
        with start_worker(app, perform_ping_check=False):
            commit_task.delay(uid)
            mark.delay().get(timeout=10)
    finally:
        task_retry.disconnect(_on_retry)
    assert log == [("run", 0), ("mark",)]
    assert retried == []
    s = db()
    d = s.get(Diagram, uuid.UUID(uid))
    assert (d.status, d.generation) == (DiagramStatus.BUILDING_GRAPH, 1)
    s.close()
