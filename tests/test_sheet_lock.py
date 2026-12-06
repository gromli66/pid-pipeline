"""Замок на лист (Ф9) и red-team поколения листа (п. 25 плана работ, 0014).

Юнит-часть идёт всегда. Гонки — на живом Postgres: advisory-замков в SQLite нет,
а гонку подделкой не доказать. Включаются переменной
`PID_TEST_PG_URL=postgresql://user:pass@host/db` (БД — пустая, тест создаёт и
сносит таблицы); без неё — skip с причиной.

Каждый тест гонки сначала показывает, что гонка ВОСПРОИЗВОДИТСЯ без замка
(флаг `SHEET_WRITE_LOCK=false` — прежнее поведение), и только потом — что с
замком её нет: иначе зелёный тест ничего бы не доказывал.
"""

import asyncio
import os
import subprocess
import sys
import threading
import time
import types
import uuid
from datetime import datetime

import pytest
from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import sessionmaker

from app.config import settings
from app.models import Artifact, ArtifactType, Diagram, DiagramStatus
from app.models.project import Project
from app.services import sheet_lock
from app.services.sheet_generation import bump_generation
from worker.utils import generation_guard as guard

PG_URL = os.environ.get("PID_TEST_PG_URL")
needs_pg = pytest.mark.skipif(not PG_URL, reason="PID_TEST_PG_URL не задан — гонка только на живом Postgres")


@pytest.fixture(autouse=True)
def _clean_guard():
    guard.install()
    guard.release()
    yield
    guard.release()
    guard.release_task_lock()


# --- ключ -----------------------------------------------------------------------

def test_lock_key_is_stable_across_processes():
    """Ключ не от солёного `hash()`: у двух процессов с разной солью он один."""
    uid = "0b5d2a39-1f43-4a47-9e8e-3c4f8d2b7a11"
    code = f"from app.services.sheet_lock import lock_key; print(lock_key('{uid}'))"
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    keys = set()
    for seed in ("1", "2", "random"):
        env = dict(os.environ, PYTHONHASHSEED=seed, DATABASE_URL="sqlite://")
        out = subprocess.run([sys.executable, "-c", code], cwd=root, env=env,
                             capture_output=True, text=True, check=True)
        keys.add(int(out.stdout.strip()))
    assert keys == {sheet_lock.lock_key(uid)}
    key = keys.pop()
    assert -(2 ** 31) <= key < 2 ** 31
    assert -(2 ** 31) <= sheet_lock.SHEET_LOCK_NS < 2 ** 31
    assert -(2 ** 31) <= sheet_lock.SHEET_TASK_NS < 2 ** 31
    assert sheet_lock.SHEET_LOCK_NS != sheet_lock.SHEET_TASK_NS


def _fake_db(dialect):
    bind = types.SimpleNamespace(dialect=types.SimpleNamespace(name=dialect))
    return types.SimpleNamespace(get_bind=lambda: bind)


def test_lock_applies_only_on_postgres_with_flag(monkeypatch):
    """SQLite, подделка сессии, флаг выключен — ни одного запроса замка (старое поведение)."""
    assert sheet_lock.applies(_fake_db("postgresql"))
    assert not sheet_lock.applies(_fake_db("sqlite"))
    assert not sheet_lock.applies(object())          # FakeDB тестов без get_bind
    monkeypatch.setattr(settings, "SHEET_WRITE_LOCK", False)
    assert not sheet_lock.applies(_fake_db("postgresql"))

    class _NoSQL:
        def get_bind(self):
            return _fake_db("postgresql").get_bind()

        async def execute(self, *_a, **_k):
            raise AssertionError("флаг выключен — запроса быть не должно")

    assert asyncio.run(sheet_lock.lock_sheet(_NoSQL(), uuid.uuid4())) is False


def test_release_forgets_lock_holder():
    """Держатель замка не утекает в следующую задачу процесса (иначе она писала бы без замка)."""
    guard._holder.set(12345)
    guard.release()
    assert guard._holder.get() is None
    guard.release_task_lock()      # идемпотентно и без замка
    guard.release_task_lock()


# --- штамп поколения при постановке из API -----------------------------------------

def _sqlite():
    engine = create_engine("sqlite:///:memory:")
    from app.db.base import Base

    Base.metadata.create_all(engine, tables=[Project.__table__, Diagram.__table__])
    return sessionmaker(bind=engine), engine


def _add_sheet(session, number=1, **fields):
    if session.get(Project, "thermohydraulics") is None:
        session.add(Project(code="thermohydraulics", name="ТГ"))
        session.flush()
    d = Diagram(uid=uuid.uuid4(), project_code="thermohydraulics", number=number,
                original_filename=f"{number}.png", status=DiagramStatus.UPLOADED,
                created_at=datetime(2026, 12, 6), updated_at=datetime(2026, 12, 6), **fields)
    session.add(d)
    session.commit()
    return d


def test_api_task_queued_before_rollback_skipped_after(caplog):
    """ПРОБОЙ red-team (отчёт роя, п. 1): задача из API, поставленная ДО отката, а
    стартовавшая ПОСЛЕ, считалась новой — заголовка у неё не было. Теперь номер
    ставится при постановке, и задача снимается до старта."""
    from celery.exceptions import Ignore

    factory, engine = _sqlite()
    s = factory()
    uid = str(_add_sheet(s).uid)          # старый лист: generation NULL
    s.close()

    headers = {}
    guard.stamp_publish(headers, ([uid, "thermohydraulics"], {}, {}), factory)
    assert headers["pid_generation"] == {"uid": uid, "gen": None}

    # оператор откатил лист, пока задача ждала очереди
    api = factory()
    bump_generation(api.get(Diagram, uuid.UUID(uid)))
    api.commit()
    api.close()

    request = types.SimpleNamespace(headers=headers)
    with pytest.raises(Ignore):
        guard.capture_for_task(request, [uid], {}, factory)
    assert guard.current() is None

    # а поставленная после отката — работает
    fresh = {}
    guard.stamp_publish(fresh, ([], {"diagram_uid": uid}, {}), factory)
    assert fresh["pid_generation"]["gen"] == 1
    guard.capture_for_task(types.SimpleNamespace(headers=fresh), [], {"diagram_uid": uid}, factory)
    assert guard.current() == (uid, 1)
    engine.dispose()


def test_stamp_failure_keeps_old_behaviour(caplog):
    """БД не ответила при постановке — задача уходит без номера (как раньше) и WARNING с uid."""
    from sqlalchemy.exc import OperationalError

    uid = str(uuid.uuid4())

    class _Broken:
        def execute(self, *_a, **_k):
            raise OperationalError("SELECT", {}, Exception("db down"))

        def close(self):
            pass

    headers = {}
    with caplog.at_level("WARNING"):
        guard.stamp_publish(headers, ([uid], {}, {}), lambda: _Broken())
    assert "pid_generation" not in headers
    assert any(uid in r.getMessage() for r in caplog.records)

    # не лист / неизвестный лист — без заголовка и без запроса
    guard.stamp_publish(headers, (["not-a-uuid"], {}, {}), lambda: _Broken())
    assert "pid_generation" not in headers
    factory, engine = _sqlite()
    guard.stamp_publish(headers, ([uid], {}, {}), factory)
    assert "pid_generation" not in headers
    engine.dispose()


def test_header_survives_json_round_trip_for_null_generation():
    """NULL поколения у старого листа: заголовок {"gen": null} не путается с «заголовка нет»."""
    import json

    uid = str(uuid.uuid4())
    hdr = json.loads(json.dumps({"pid_generation": {"uid": uid, "gen": None}}))
    assert guard._header_from_request(types.SimpleNamespace(headers=hdr)) is None
    assert guard._header_from_request(types.SimpleNamespace(headers={})) is guard._UNSET
    # Celery кладёт пользовательские заголовки ещё и атрибутом запроса
    req = types.SimpleNamespace(headers=None, pid_generation={"uid": uid, "gen": 3})
    assert guard._header_from_request(req) == 3


def _mig():
    import importlib.util
    import pathlib

    path = pathlib.Path(__file__).resolve().parent.parent / "alembic" / "versions" / "0014_sheet_meta_generation.py"
    spec = importlib.util.spec_from_file_location("mig_0014_x", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _run_mig(engine, fn):
    from alembic.migration import MigrationContext
    from alembic.operations import Operations

    mod = _mig()
    with engine.begin() as conn:
        with Operations.context(MigrationContext.configure(conn)):
            getattr(mod, fn)()


def test_migration_0014_down_up_keeps_operator_marks_sqlite():
    """ПРОБОЙ red-team: downgrade молча сносил отметки «проверено» и станцию —
    ручной труд оператора; down → up их теперь возвращает. Без данных — без копии."""
    engine = create_engine("sqlite:///:memory:")
    with engine.begin() as conn:
        conn.exec_driver_sql("CREATE TABLE diagrams (uid CHAR(32) PRIMARY KEY, status VARCHAR(40) NOT NULL)")
        conn.exec_driver_sql("INSERT INTO diagrams VALUES ('a', 'built'), ('b', 'uploaded')")
    _run_mig(engine, "upgrade")
    _run_mig(engine, "downgrade")
    from sqlalchemy import inspect as sa_inspect
    assert "diagrams_meta_0014_backup" not in sa_inspect(engine).get_table_names()  # нечего хранить

    _run_mig(engine, "upgrade")
    with engine.begin() as conn:
        conn.exec_driver_sql(
            "UPDATE diagrams SET station='Печора', verified_graph=1, generation=2 WHERE uid='a'")
    _run_mig(engine, "downgrade")
    with engine.connect() as conn:
        assert conn.exec_driver_sql("SELECT uid, status FROM diagrams ORDER BY uid").all() == [
            ("a", "built"), ("b", "uploaded")]
    _run_mig(engine, "upgrade")
    with engine.connect() as conn:
        rows = conn.exec_driver_sql(
            "SELECT uid, station, verified_graph, generation FROM diagrams ORDER BY uid").all()
    assert rows == [("a", "Печора", 1, 2), ("b", None, None, None)]
    assert "diagrams_meta_0014_backup" not in sa_inspect(engine).get_table_names()
    engine.dispose()


# --- живой Postgres ----------------------------------------------------------------

def _url(driver):
    """`PID_TEST_PG_URL` с нужным драйвером (схема URL — любая postgresql*)."""
    rest = PG_URL.split("://", 1)[1]
    return f"{driver}://{rest}"


@pytest.fixture(scope="module")
def pg():
    if not PG_URL:
        pytest.skip("PID_TEST_PG_URL не задан")
    from app.db.base import Base
    import app.models  # noqa: F401 — все таблицы в metadata

    # lock_timeout: зависание (самоблокировка) превращается в ошибку, а не вечный тест
    engine = create_engine(_url("postgresql+psycopg2"), connect_args={"options": "-c lock_timeout=8000"})
    Base.metadata.drop_all(engine)
    Base.metadata.create_all(engine)
    yield sessionmaker(bind=engine, autoflush=False), engine
    Base.metadata.drop_all(engine)
    engine.dispose()


def _pg_sheet(factory, status=DiagramStatus.UPLOADED, number=None):
    s = factory()
    if s.get(Project, "thermohydraulics") is None:
        s.add(Project(code="thermohydraulics", name="ТГ"))
        s.flush()
    number = number or (s.execute(select(func.coalesce(func.max(Diagram.number), 0))).scalar() + 1)
    d = Diagram(uid=uuid.uuid4(), project_code="thermohydraulics", number=number,
                original_filename=f"{number}.png", status=status,
                created_at=datetime(2026, 12, 6), updated_at=datetime(2026, 12, 6))
    s.add(d)
    s.commit()
    uid = str(d.uid)
    s.close()
    return uid


def _count(factory, uid, art_type):
    s = factory()
    try:
        return s.execute(select(func.count()).select_from(Artifact).where(
            Artifact.diagram_uid == uuid.UUID(uid), Artifact.artifact_type == art_type)).scalar()
    finally:
        s.close()


def _task_copy(factory, uid, barrier, errors):
    """Копия задачи: «есть артефакт? нет — вставить» (upsert_artifact), как графовая задача."""
    try:
        guard.bind(uid, None)
        guard.acquire_task_lock(factory)
        db = factory()
        try:
            existing = db.query(Artifact).filter(
                Artifact.diagram_uid == uuid.UUID(uid),
                Artifact.artifact_type == ArtifactType.GRAPH_JSON).first()
            try:
                barrier.wait(timeout=1.5)     # без замка обе копии прочли «нет»
            except threading.BrokenBarrierError:
                pass                          # с замком вторая ждёт — так и надо
            if existing is None:
                db.add(Artifact(diagram_uid=uuid.UUID(uid), artifact_type=ArtifactType.GRAPH_JSON,
                                file_path=f"{uid}/graph/graph.json", file_size=1,
                                mime_type="application/json"))
            time.sleep(0.2)
            db.commit()
        finally:
            db.close()
    except Exception as exc:  # noqa: BLE001 — ошибку потока отдаём тесту
        errors.append(exc)
    finally:
        guard.release_task_lock()
        guard.release()


def _run_two_copies(factory, uid):
    barrier = threading.Barrier(2)
    errors = []
    threads = [threading.Thread(target=_task_copy, args=(factory, uid, barrier, errors)) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)
    assert not any(t.is_alive() for t in threads), "копии задачи зависли"
    assert not errors, errors
    return _count(factory, uid, ArtifactType.GRAPH_JSON)


@needs_pg
def test_two_task_copies_do_not_interleave(pg, monkeypatch):
    """Повторная доставка брокером: две копии задачи одного листа разом.

    Без замка обе читают «артефакта нет» и вставляют по строке — дубль. С замком
    задачи вторая копия ждёт первую и видит её строку.
    """
    factory, _ = pg
    monkeypatch.setattr(settings, "SHEET_WRITE_LOCK", False)
    assert _run_two_copies(factory, _pg_sheet(factory)) == 2      # гонка воспроизводится

    monkeypatch.setattr(settings, "SHEET_WRITE_LOCK", True)
    assert _run_two_copies(factory, _pg_sheet(factory)) == 1


@needs_pg
def test_task_waiting_for_sheet_rechecks_generation(pg):
    """Копия задачи сверила поколение и ждёт замок листа; пока ждала, лист откатили.
    Получив замок, она снимается (Ignore), а не работает по откатанному листу."""
    from celery.exceptions import Ignore

    factory, engine = pg
    uid = _pg_sheet(factory)
    holder = sheet_lock.TaskSheetLock(uid, engine)
    holder.acquire()                       # первая копия работает
    outcome = []

    def _second_copy():
        try:
            guard.capture_for_task(types.SimpleNamespace(headers={}), [uid], {}, factory)
            guard.acquire_task_lock(factory)
            outcome.append("ran")
        except Ignore:
            outcome.append("ignored")
            outcome.append(guard.current())
        finally:
            guard.release_task_lock()
            guard.release()

    t = threading.Thread(target=_second_copy)
    t.start()
    time.sleep(0.5)                        # вторая копия ждёт замок
    s = factory()
    bump_generation(s.get(Diagram, uuid.UUID(uid)))
    s.commit()
    s.close()
    holder.release()
    t.join(timeout=10)
    assert outcome == ["ignored", None]
    # замок второй копии отпущен — третья берёт его сразу
    third = sheet_lock.TaskSheetLock(uid, engine)
    started = time.monotonic()
    third.acquire()
    third.release()
    assert time.monotonic() - started < 1.0


@needs_pg
def test_task_lock_is_per_sheet(pg):
    """Задачи РАЗНЫХ листов друг друга не ждут."""
    factory, engine = pg
    a, b = _pg_sheet(factory), _pg_sheet(factory)
    la = sheet_lock.TaskSheetLock(a, engine)
    la.acquire()
    try:
        lb = sheet_lock.TaskSheetLock(b, engine)
        started = time.monotonic()
        lb.acquire()
        lb.release()
        assert time.monotonic() - started < 1.0
    finally:
        la.release()


@needs_pg
def test_reporter_session_does_not_deadlock_on_held_lock(pg, monkeypatch):
    """Репортер под-шага (вторая сессия задачи) коммитит, пока главная держит замок записи.

    Advisory-замок принадлежит соединению: без повторного входа вторая сессия
    ждала бы первую вечно (здесь — до lock_timeout с ошибкой).
    """
    from app.models.stage import ProcessingStage, StageStatus, StageType

    import app.db.session as db_session

    factory, _ = pg
    monkeypatch.setattr(db_session, "SessionLocal", factory)
    uid = _pg_sheet(factory)
    s = factory()
    stage = ProcessingStage(diagram_uid=uuid.UUID(uid), stage_type=list(StageType)[0],
                            status=StageStatus.RUNNING)
    s.add(stage)
    s.commit()
    stage_id = stage.id
    s.close()

    guard.bind(uid, None)
    main = factory()
    main.add(Artifact(diagram_uid=uuid.UUID(uid), artifact_type=ArtifactType.GRAPH_JSON,
                      file_path="x", file_size=1, mime_type="application/json"))
    main.flush()                          # главная сессия взяла замок записи
    assert main.info.get("pid_sheet_lock")

    from worker.utils.db_helpers import make_step_reporter

    started = time.monotonic()
    make_step_reporter(stage_id)("trace_edges")   # своя сессия, свой commit
    assert time.monotonic() - started < 2.0
    main.commit()
    main.close()
    assert guard._holder.get() is None    # замок снят с концом транзакции

    check = factory()
    assert check.get(ProcessingStage, stage_id).current_step == "trace_edges"
    check.close()


def _async_factory():
    from sqlalchemy.ext.asyncio.engine import create_async_engine
    from sqlalchemy.ext.asyncio.session import async_sessionmaker

    engine = create_async_engine(_url("postgresql+asyncpg"))
    return async_sessionmaker(engine, expire_on_commit=False), engine


def _api_rollback(uid, target, result, monkeypatch_storage):
    """Настоящий эндпоинт отката на настоящей AsyncSession — всегда в своём потоке
    (процесс API о поколении задачи не знает: контекст потока пустой)."""
    t = threading.Thread(target=_api_rollback_here, args=(uid, target, result))
    t.start()
    t.join(timeout=30)
    assert not t.is_alive(), "откат завис"


def _api_rollback_here(uid, target, result):
    import app.api.rollback as rollback_api

    async def _go():
        maker, engine = _async_factory()
        try:
            async with maker() as db:
                try:
                    result["value"] = await rollback_api.rollback_diagram(
                        uuid.UUID(uid), target_status=target, db=db,
                        preserve_ocr=False, preserve_contours=False)
                except Exception as exc:  # noqa: BLE001 — ответ эндпоинта отдаём тесту
                    result["error"] = exc
        finally:
            await engine.dispose()

    asyncio.run(_go())


@pytest.fixture
def api_env(tmp_path, monkeypatch):
    import app.api.rollback as rollback_api
    import app.services.storage as storage_mod

    monkeypatch.setattr(storage_mod.settings, "STORAGE_PATH", str(tmp_path))

    async def _no_layout(uid, db, force=False):
        return {"status": "stub"}

    monkeypatch.setattr(rollback_api, "dispatch_layout", _no_layout)
    return monkeypatch


def _late_commit_with_rollback_in_between(factory, uid, monkeypatch):
    """Задача дописывает строки (не трогая строку листа); откат API приходит между
    сверкой поколения и COMMIT задачи. Возвращает число строк графа после всего."""
    from sqlalchemy import event
    from sqlalchemy.orm import Session

    guard.bind(uid, None)
    task_db = factory()
    task_db.add(Artifact(diagram_uid=uuid.UUID(uid), artifact_type=ArtifactType.GRAPH_JSON,
                         file_path=f"{uid}/graph/graph.json", file_size=1,
                         mime_type="application/json"))
    result = {}
    fired = []

    def _rollback_now(session):
        if session is not task_db or fired:
            return
        fired.append(True)
        t = threading.Thread(target=_api_rollback_here, args=(uid, "skeletonized", result))
        t.start()
        t.join(timeout=1.0)              # с замком откат ждёт нас — не дожидаемся

    event.listen(Session, "before_commit", _rollback_now)  # после сторожа: он повешен раньше
    try:
        try:
            task_db.commit()
        except guard.StaleGenerationError:
            task_db.rollback()
    finally:
        event.remove(Session, "before_commit", _rollback_now)
        task_db.close()
        guard.release()
    deadline = time.monotonic() + 20
    while "value" not in result and "error" not in result and time.monotonic() < deadline:
        time.sleep(0.05)
    assert "error" not in result, result.get("error")
    s = factory()
    gen = s.get(Diagram, uuid.UUID(uid)).generation
    s.close()
    assert gen == 1
    return _count(factory, uid, ArtifactType.GRAPH_JSON)


@needs_pg
def test_rollback_between_check_and_commit(pg, api_env):
    """ПРОБОЙ red-team: задача, пишущая только строки артефактов, сверяла поколение без
    замка; откат, вклинившийся между сверкой и COMMIT, оставлял её «позднюю» строку
    графа у откатанного листа. С замком записи откат ждёт COMMIT задачи и сносит строку."""
    factory, _ = pg
    api_env.setattr(settings, "SHEET_WRITE_LOCK", False)
    uid = _pg_sheet(factory, status=DiagramStatus.BUILT)
    assert _late_commit_with_rollback_in_between(factory, uid, api_env) == 1   # пробой

    api_env.setattr(settings, "SHEET_WRITE_LOCK", True)
    uid = _pg_sheet(factory, status=DiagramStatus.BUILT)
    assert _late_commit_with_rollback_in_between(factory, uid, api_env) == 0


@needs_pg
def test_api_gets_409_while_task_writes_then_succeeds(pg, api_env):
    """Откат, пока задача держит замок записи: не висит, а 409 с понятным текстом;
    после коммита задачи — проходит. Запись задачи после отката отброшена."""
    from fastapi import HTTPException

    factory, _ = pg
    api_env.setattr(settings, "SHEET_LOCK_API_WAIT_SEC", 0.5)
    uid = _pg_sheet(factory, status=DiagramStatus.BUILT)

    guard.bind(uid, None)
    task_db = factory()
    task_db.add(Artifact(diagram_uid=uuid.UUID(uid), artifact_type=ArtifactType.GRAPH_JSON,
                         file_path="x", file_size=1, mime_type="application/json"))
    task_db.flush()                       # задача пишет (держит замок)

    result = {}
    _api_rollback(uid, "skeletonized", result, api_env)
    assert isinstance(result.get("error"), HTTPException)
    assert result["error"].status_code == 409

    task_db.commit()                      # задача дописала
    result = {}
    _api_rollback(uid, "skeletonized", result, api_env)
    assert "error" not in result, result.get("error")
    assert _count(factory, uid, ArtifactType.GRAPH_JSON) == 0

    # задача пишет дальше в старом поколении — отброшено
    late = task_db.get(Diagram, uuid.UUID(uid))
    late.status = DiagramStatus.BUILT
    with pytest.raises(guard.StaleGenerationError):
        task_db.commit()
    task_db.rollback()
    task_db.close()
    guard.release()


@needs_pg
def test_two_api_rollbacks_serialize(pg, api_env):
    """Два отката одного листа разом: поколение растёт на 2, а не теряет приращение."""
    factory, _ = pg
    uid = _pg_sheet(factory, status=DiagramStatus.BUILT)
    results = [{}, {}]
    threads = [threading.Thread(target=_api_rollback_here, args=(uid, target, res))
               for target, res in zip(("skeletonized", "uploaded"), results)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)
    ok = [r for r in results if "value" in r]
    s = factory()
    d = s.get(Diagram, uuid.UUID(uid))
    s.close()
    # оба прошли (или второй честно отказал гейтом «не вперёд») — но номер не потерян
    assert d.generation == len(ok)
    assert len(ok) >= 1


@needs_pg
def test_migration_0014_down_up_on_data_postgres(pg):
    """Миграция вниз на данных (Postgres): колонки снимаются, прочие данные целы;
    отметки проверки оператора не теряются при down → up."""
    import importlib.util
    import pathlib

    from alembic.migration import MigrationContext
    from alembic.operations import Operations

    path = pathlib.Path(__file__).resolve().parent.parent / "alembic" / "versions" / "0014_sheet_meta_generation.py"
    spec = importlib.util.spec_from_file_location("mig_0014_pg", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    factory, engine = pg
    uid = _pg_sheet(factory, status=DiagramStatus.BUILT)
    s = factory()
    d = s.get(Diagram, uuid.UUID(uid))
    d.station, d.verified_graph, d.sheet_type, d.generation = "Печора", True, "scan", 3
    s.commit()
    s.close()

    def _run(fn):
        with engine.begin() as conn:
            with Operations.context(MigrationContext.configure(conn)):
                getattr(mod, fn)()

    _run("downgrade")
    with engine.connect() as conn:
        cols = {r[0] for r in conn.exec_driver_sql(
            "SELECT column_name FROM information_schema.columns WHERE table_name='diagrams'")}
        assert "generation" not in cols and "station" not in cols
        assert conn.exec_driver_sql(
            f"SELECT status FROM diagrams WHERE uid='{uid}'").scalar() == "built"
        assert conn.exec_driver_sql(
            f"SELECT count(*) FROM diagrams_meta_0014_backup WHERE uid='{uid}'").scalar() == 1
    _run("upgrade")
    s = factory()
    d = s.get(Diagram, uuid.UUID(uid))
    got = (d.station, d.verified_graph, d.sheet_type, d.generation)
    s.close()
    assert got == ("Печора", True, "scan", 3)
    from sqlalchemy import inspect as sa_inspect
    assert "diagrams_meta_0014_backup" not in sa_inspect(engine).get_table_names()


# --- старый клиент ------------------------------------------------------------------

def test_old_client_shows_busy_sheet_as_error_without_retry(monkeypatch):
    """Старый десктоп-клиент на занятом листе: 409 сервера — `APIError` с текстом
    сервера (окно «Ошибка отката» его показывает), один запрос, без повторов
    (повтор неидемпотентного отката — решение оператора)."""
    import httpx
    from fastapi import HTTPException

    from ui.services.api_client import APIClient, APIError

    class _Busy:
        def get_bind(self):
            return _fake_db("postgresql").get_bind()

        async def execute(self, *_a, **_k):
            return types.SimpleNamespace(scalar=lambda: False)   # замок занят

    with pytest.raises(HTTPException) as server:
        asyncio.run(sheet_lock.lock_sheet_or_409(_Busy(), uuid.uuid4(), wait_sec=0))
    assert server.value.status_code == 409

    calls = []

    def _handler(request):
        calls.append(request.url.path)
        return httpx.Response(409, json={"detail": server.value.detail})

    client = APIClient(base_url="http://api", retry_delay=0)
    client._client = httpx.Client(base_url="http://api", transport=httpx.MockTransport(_handler))
    with pytest.raises(APIError) as err:
        client.rollback_diagram(str(uuid.uuid4()), "skeletonized")
    assert err.value.status_code == 409
    assert err.value.message == server.value.detail
    assert "повторите" in err.value.message
    assert len(calls) == 1
