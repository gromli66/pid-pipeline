"""Поколение листа и миграция 0014 (В4, В9, В10 16.10; п. 25 и Ф1-Д.4 плана работ).

Поздняя запись: откат бегущие задачи не останавливает, и задача, начатая до отката,
дописывала статус и строки поверх него. С 0014 у листа есть `generation`; откат,
переоткрытие CVAT и сохранение рамки его увеличивают, а запись задачи из прошлого
поколения не коммитится (`worker/utils/generation_guard.py`).
"""

import asyncio
import importlib
import importlib.util
import pathlib
import types
import uuid

import pytest
from sqlalchemy import create_engine, inspect, select
from sqlalchemy.orm import sessionmaker

from app.db.base import Base
from app.models import Diagram, DiagramStatus
from app.models.project import Project

ROOT = pathlib.Path(__file__).resolve().parent.parent
MIGRATION = ROOT / "alembic" / "versions" / "0014_sheet_meta_generation.py"
NEW_COLUMNS = {
    "station", "station_profile_version", "verified_detection", "verified_graph",
    "verified_binding", "sheet_type", "designation_type", "generation",
}


def _migration():
    spec = importlib.util.spec_from_file_location("mig_0014", MIGRATION)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


# --- миграция 0014 ------------------------------------------------------------

def _run_migration(engine, fn_name):
    from alembic.migration import MigrationContext
    from alembic.operations import Operations

    mod = _migration()
    with engine.begin() as conn:
        with Operations.context(MigrationContext.configure(conn)):
            getattr(mod, fn_name)()


def test_migration_0014_up_down():
    """Вверх: 8 новых колонок, все NULL; вниз: их нет, старые колонки и строки целы."""
    engine = create_engine("sqlite:///:memory:")
    with engine.begin() as conn:
        conn.exec_driver_sql(
            "CREATE TABLE diagrams (uid CHAR(32) PRIMARY KEY, status VARCHAR(40) NOT NULL)")
        conn.exec_driver_sql("INSERT INTO diagrams VALUES ('a', 'uploaded')")

    _run_migration(engine, "upgrade")
    cols = {c["name"]: c for c in inspect(engine).get_columns("diagrams")}
    assert NEW_COLUMNS <= set(cols)
    assert all(cols[name]["nullable"] for name in NEW_COLUMNS)
    with engine.connect() as conn:
        row = conn.exec_driver_sql("SELECT status, station, generation FROM diagrams").one()
    assert tuple(row) == ("uploaded", None, None)

    _run_migration(engine, "downgrade")
    cols = {c["name"] for c in inspect(engine).get_columns("diagrams")}
    assert cols == {"uid", "status"}
    with engine.connect() as conn:
        assert conn.exec_driver_sql("SELECT uid, status FROM diagrams").one() == ("a", "uploaded")


def test_migration_0014_chain_and_no_enum_changes():
    """0014 идёт за 0013; без новых значений перечислений и `ALTER TYPE` (С14)."""
    mod = _migration()
    assert mod.down_revision == "0013_add_prtx"
    src = MIGRATION.read_text(encoding="utf-8")
    code = "\n".join(line for line in src.splitlines() if not line.lstrip().startswith("#"))
    code = code.split('"""', 2)[2]                  # без шапки-описания
    assert "ALTER TYPE" not in code.upper()
    assert "Enum" not in code
    assert "nullable=True" in code
    # единственная голова: никто больше не ссылается на 0013
    heads = [p.name for p in (ROOT / "alembic" / "versions").glob("*.py")
             if "down_revision = \"0013_add_prtx\"" in p.read_text(encoding="utf-8")
             or "down_revision = '0013_add_prtx'" in p.read_text(encoding="utf-8")]
    assert heads == [MIGRATION.name]


def test_model_columns_match_migration():
    """Модель и миграция об одном и том же: те же имена, все NULL, без перечислений."""
    mod = _migration()
    assert {name for name, _ in mod.COLUMNS} == NEW_COLUMNS
    table = Diagram.__table__
    for name in NEW_COLUMNS:
        col = table.c[name]
        assert col.nullable, name
        assert col.type.__class__.__name__ != "Enum", name


# --- лист без станции ---------------------------------------------------------

def _sqlite_session():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine, tables=[Project.__table__, Diagram.__table__])
    return sessionmaker(bind=engine), engine


def _add_sheet(session, number, **fields):
    from datetime import datetime

    if session.get(Project, "thermohydraulics") is None:
        session.add(Project(code="thermohydraulics", name="ТГ"))
        session.flush()
    d = Diagram(uid=uuid.uuid4(), project_code="thermohydraulics", number=number,
                original_filename=f"{number}.png", status=DiagramStatus.UPLOADED,
                created_at=datetime(2026, 12, 6), updated_at=datetime(2026, 12, 6), **fields)
    session.add(d)
    session.commit()
    return d


def test_sheet_without_station_opens():
    """Лист старого клиента (все новые поля NULL) читается и отдаётся API как раньше."""
    from app.schemas.diagram import DiagramResponse

    factory, engine = _sqlite_session()
    s = factory()
    d = _add_sheet(s, 1)
    s.expire_all()
    loaded = s.get(Diagram, d.uid)
    assert loaded.station is None and loaded.generation is None
    body = DiagramResponse.model_validate(loaded).model_dump()
    # ответ API не изменился: новых полей в нём нет (старый клиент их не ждёт)
    assert not NEW_COLUMNS & set(body)
    s.close()
    engine.dispose()


def test_query_verified_sheets_of_station():
    """«Проверенные листы станции X» — одним запросом к БД."""
    factory, engine = _sqlite_session()
    s = factory()
    want = _add_sheet(s, 1, station="Печора", verified_graph=True, sheet_type="scan",
                      designation_type="kks")
    _add_sheet(s, 2, station="Печора", verified_graph=None)
    _add_sheet(s, 3, station="Омск-4", verified_graph=True)
    _add_sheet(s, 4)
    got = s.execute(select(Diagram.uid).where(
        Diagram.station == "Печора", Diagram.verified_graph.is_(True))).scalars().all()
    assert got == [want.uid]
    s.close()
    engine.dispose()


# --- номер растёт ---------------------------------------------------------------

def test_generation_bumps_on_rollback():
    from tests.test_rollback_endpoint import FakeDB, _diagram, _rollback

    diagram = _diagram("built")
    assert diagram.generation is None
    _rollback(diagram, "skeletonized", db=FakeDB(diagram))
    assert diagram.generation == 1
    _rollback(diagram, "uploaded", db=FakeDB(diagram))
    assert diagram.generation == 2


def test_generation_bumps_on_cvat_reopen(tmp_path, monkeypatch):
    import app.api.cvat as cvat_api
    import app.services.storage as storage_mod
    from tests.test_rollback_endpoint import CvatDB, UID, _diagram

    monkeypatch.setattr(storage_mod.settings, "STORAGE_PATH", str(tmp_path))
    diagram = _diagram("skeletonized")
    diagram.cvat_task_id, diagram.cvat_job_id = 42, 43
    diagram.generation = 4
    asyncio.run(cvat_api.reopen_bbox_validation(UID, db=CvatDB(diagram)))
    assert diagram.generation == 5


def test_generation_bumps_on_frame_save(tmp_path, monkeypatch):
    import app.api.frame as frame_api
    import app.services.storage as storage_mod
    from tests.test_rollback_endpoint import UID, _diagram

    monkeypatch.setattr(storage_mod.settings, "STORAGE_PATH", str(tmp_path))
    diagram = _diagram("cleaning_frame")

    async def _get(uid, db, lock=False):
        assert lock, "/save — транзакция bump: лист берётся FOR UPDATE (ревью Fable R1)"
        return diagram

    async def _none(uid, db):
        return None

    class _NoStages:
        def scalars(self):
            return self

        def all(self):
            return []

    class _DB:
        commits = 0

        def add(self, obj):
            pass

        async def execute(self, stmt):      # запрос незавершённых стадий листа
            return _NoStages()

        async def commit(self):
            _DB.commits += 1

    class _File:
        content_type = "image/png"

        async def read(self):
            return b"\x89PNG\r\n\x1a\n"

    monkeypatch.setattr(frame_api, "_get_diagram", _get)
    monkeypatch.setattr(frame_api, "_get_cleaned_artifact", _none)
    asyncio.run(frame_api.save_cleaned_image(UID, file=_File(), db=_DB()))
    assert _DB.commits == 1
    assert diagram.generation == 1


# --- поздняя запись ----------------------------------------------------------------

@pytest.fixture
def guard():
    from worker.utils import generation_guard

    generation_guard.install()
    yield generation_guard
    generation_guard.release()


def test_late_writer_after_rollback(guard):
    """Задача начала работу, лист откатили, задача дописывает — запись отброшена."""
    factory, engine = _sqlite_session()
    setup = factory()
    sheet = _add_sheet(setup, 1, generation=None)
    uid = sheet.uid
    sheet.status = DiagramStatus.BUILDING_GRAPH
    setup.commit()
    setup.close()

    # задача стартовала: номер листа запомнен (как в before_start)
    task_db = factory()
    found, gen = guard.read_generation(task_db, str(uid))
    assert found and gen is None
    guard.bind(str(uid), gen)

    # оператор откатил лист — отдельная транзакция API
    guard.release()          # API-процесс задачи не знает
    api = factory()
    d = api.get(Diagram, uid)
    d.status = DiagramStatus.SKELETONIZED
    from app.services.sheet_generation import bump_generation
    bump_generation(d)
    api.commit()
    api.close()
    guard.bind(str(uid), gen)  # задача продолжает работу в своём процессе

    # задача дописывает свой результат
    late = task_db.get(Diagram, uid)
    late.status = DiagramStatus.BUILT
    late.node_count = 123
    with pytest.raises(guard.StaleGenerationError):
        task_db.commit()
    task_db.rollback()
    task_db.close()
    guard.release()

    check = factory()
    d = check.get(Diagram, uid)
    assert d.status is DiagramStatus.SKELETONIZED
    assert d.node_count is None
    assert d.generation == 1
    check.close()
    engine.dispose()


def test_same_generation_commits_as_before(guard):
    """Отката не было (номер NULL, как у всех листов до 0014) — запись проходит как раньше."""
    factory, engine = _sqlite_session()
    s = factory()
    uid = _add_sheet(s, 1).uid
    guard.bind(str(uid), None)
    d = s.get(Diagram, uid)
    d.status = DiagramStatus.BUILT
    s.commit()
    guard.release()
    s.expire_all()
    assert s.get(Diagram, uid).status is DiagramStatus.BUILT
    s.close()
    engine.dispose()


def test_no_task_no_guard(guard):
    """Вне задачи (API, тесты) сторож молчит, даже если номер листа рос."""
    factory, engine = _sqlite_session()
    s = factory()
    uid = _add_sheet(s, 1, generation=7).uid
    d = s.get(Diagram, uid)
    d.status = DiagramStatus.DETECTED
    s.commit()
    s.close()
    engine.dispose()


def _stage_world(guard):
    """Лист с бегущей стадией раскладки; задача поколения NULL; затем откат (bump)."""
    from app.models.artifact import Artifact
    from app.models.stage import ProcessingStage, StageStatus, StageType
    from app.services.sheet_generation import bump_generation

    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine, tables=[
        Project.__table__, Diagram.__table__,
        ProcessingStage.__table__, Artifact.__table__])
    factory = sessionmaker(bind=engine)
    s = factory()
    sheet = _add_sheet(s, 1)
    sheet.status = DiagramStatus.OCR_BOUND
    uid = sheet.uid
    st = ProcessingStage(diagram_uid=uid, stage_type=StageType.LAYOUT,
                         status=StageStatus.PENDING, attempt=1, celery_task_id="task-1")
    st.start()
    s.add(st)
    s.commit()
    stage_id = st.id
    s.close()

    guard.bind(str(uid), None, task_id="task-1")  # задача стартовала при поколении NULL
    guard.release()                      # оператор откатил лист (процесс API)
    api = factory()
    d = api.get(Diagram, uid)
    d.status = DiagramStatus.CONTOURS_VALIDATED
    bump_generation(d)
    api.commit()
    api.close()
    guard.bind(str(uid), None, task_id="task-1")  # задача продолжает работу
    return factory, engine, uid, stage_id


def test_stale_task_closes_own_stage_after_rollback(guard):
    """Ревью R1: откат во время раскладки — задача закрывает СВОЮ стадию FAILED.

    Иначе commit после fail_stage отклонял тот же сторож, стадия оставалась
    RUNNING навсегда, а plan_dispatch(force=True) отвечал already_running —
    раскладка листа больше не ставилась.
    """
    from app.models.artifact import Artifact, ArtifactType
    from app.models.stage import ProcessingStage, StageStatus
    from app.services.layout_policy import DISPATCH, plan_dispatch
    from worker.utils.db_helpers import fail_stage

    factory, engine, uid, stage_id = _stage_world(guard)
    db = factory()
    stage = db.get(ProcessingStage, stage_id)

    # результат задачи (холст + статус листа) — отклонён, как и раньше
    db.add(Artifact(diagram_uid=uid, artifact_type=ArtifactType.GRAPH_CANVAS,
                    file_path="graph/graph_canvas.json", file_size=1,
                    mime_type="application/json"))
    with pytest.raises(guard.StaleGenerationError) as err:
        db.commit()

    # ветка except задачи: rollback → fail_stage → commit — проходит
    db.rollback()
    fail_stage(stage, str(err.value)[:500], exc=err.value)
    db.flush()                            # закрытие ушло flush'ем до коммита
    db.commit()
    db.close()
    guard.release()

    check = factory()
    st = check.get(ProcessingStage, stage_id)
    assert st.status is StageStatus.FAILED
    assert st.error_code == "stale_generation"
    assert check.query(Artifact).count() == 0
    d = check.get(Diagram, uid)
    assert d.status is DiagramStatus.CONTOURS_VALIDATED and d.generation == 1
    running = [(s.id, "SHA") for s in check.query(ProcessingStage)
               if s.status in (StageStatus.RUNNING, StageStatus.PENDING)]
    assert plan_dispatch("SHA", None, running, force=True) == (DISPATCH, [])
    check.close()
    engine.dispose()


def test_stale_task_other_writes_still_rejected(guard):
    """Ревью R1: исключение узкое — только закрытие своей стадии FAILED/SKIPPED."""
    from app.models.artifact import Artifact, ArtifactType
    from app.models.stage import ProcessingStage, StageStatus
    from worker.utils.db_helpers import fail_stage

    factory, engine, uid, stage_id = _stage_world(guard)

    # стадия COMPLETED (успех задачи) — отклонено
    db = factory()
    db.get(ProcessingStage, stage_id).complete({"nodes": 1})
    with pytest.raises(guard.StaleGenerationError):
        db.commit()
    db.rollback()

    # FAILED вместе со строкой листа — отклонено
    fail_stage(db.get(ProcessingStage, stage_id), "x")
    db.get(Diagram, uid).node_count = 5
    with pytest.raises(guard.StaleGenerationError):
        db.commit()
    db.rollback()

    # FAILED, но в той же транзакции раньше ушёл flush артефакта — отклонено
    db.add(Artifact(diagram_uid=uid, artifact_type=ArtifactType.GRAPH_CANVAS,
                    file_path="graph/graph_canvas.json", file_size=1,
                    mime_type="application/json"))
    db.flush()
    fail_stage(db.get(ProcessingStage, stage_id), "x")
    with pytest.raises(guard.StaleGenerationError):
        db.commit()
    db.rollback()

    # bulk UPDATE стадии мимо unit of work, затем FAILED — отклонено
    db.query(ProcessingStage).filter(ProcessingStage.id == stage_id).update(
        {"current_step": "late"})
    fail_stage(db.get(ProcessingStage, stage_id), "x")
    with pytest.raises(guard.StaleGenerationError):
        db.commit()
    db.rollback()

    # пустой коммит (репортер под-шага: только bulk UPDATE) — отклонено, как раньше
    db.query(ProcessingStage).filter(ProcessingStage.id == stage_id).update(
        {"current_step": "late"})
    with pytest.raises(guard.StaleGenerationError):
        db.commit()
    db.rollback()

    # новая строка стадии — отклонено
    db.add(ProcessingStage(diagram_uid=uid, stage_type=db.get(ProcessingStage, stage_id).stage_type,
                           status=StageStatus.FAILED, attempt=2))
    with pytest.raises(guard.StaleGenerationError):
        db.commit()
    db.rollback()
    db.close()
    guard.release()

    check = factory()
    st = check.get(ProcessingStage, stage_id)
    assert st.status is StageStatus.RUNNING and st.current_step is None
    assert check.query(ProcessingStage).count() == 1
    assert check.query(Artifact).count() == 0
    assert check.get(Diagram, uid).node_count is None
    check.close()
    engine.dispose()


def _request(header=None):
    req = types.SimpleNamespace(headers={})
    if header is not None:
        req.headers["pid_generation"] = header
    return req


def test_stale_queued_task_skipped_before_start(guard):
    """Повтор/следующий этап с номером прошлого поколения снимается до начала работы."""
    from celery.exceptions import Ignore

    factory, engine = _sqlite_session()
    s = factory()
    uid = str(_add_sheet(s, 1, generation=2).uid)
    s.close()
    with pytest.raises(Ignore):
        guard.capture_for_task(_request({"uid": uid, "gen": 1}), [uid], {}, factory)
    assert guard.current() is None

    guard.capture_for_task(_request({"uid": uid, "gen": 2}), [uid], {}, factory)
    assert guard.current() == (uid, 2)
    guard.release()

    # без заголовка (задача из API) — номер листа на старте
    guard.capture_for_task(_request(), [], {"diagram_uid": uid}, factory)
    assert guard.current() == (uid, 2)
    guard.release()

    # не лист (аргумент не UUID) — сторож не включается
    assert guard.capture_for_task(_request(), ["not-a-uuid"], {}, factory) is None
    assert guard.current() is None
    engine.dispose()


def test_child_task_inherits_generation(guard):
    """Повтор и следующий этап, поставленные из задачи, несут её номер."""
    uid = str(uuid.uuid4())
    guard.bind(uid, 3)
    headers = {}
    guard.stamp_publish(headers, ([uid, "thermohydraulics"], {}, {}))
    assert headers["pid_generation"] == {"uid": uid, "gen": 3}

    other = {}
    guard.stamp_publish(other, ([str(uuid.uuid4())], {}, {}))
    assert "pid_generation" not in other           # чужой лист — без номера

    kept = {"pid_generation": {"uid": uid, "gen": 9}}
    guard.stamp_publish(kept, ([uid], {}, {}))
    assert kept["pid_generation"]["gen"] == 9       # свой заголовок не перетираем
    guard.release()

    fresh = {}
    guard.stamp_publish(fresh, ([uid], {}, {}))
    assert "pid_generation" not in fresh           # вне задачи — без номера


def test_every_worker_task_is_guarded():
    """Все задачи воркера — на классе со сторожем поколения."""
    from worker.celery_app import celery_app
    from worker.utils.generation_guard import GenerationGuardedTask

    for module in celery_app.conf.include:
        importlib.import_module(module)
    ours = [t for name, t in celery_app.tasks.items() if name.startswith("worker.tasks.")]
    assert ours, "задачи не зарегистрированы"
    assert all(isinstance(t, GenerationGuardedTask) for t in ours)


def test_generation_bumps_on_reupload_original(tmp_path, monkeypatch):
    """Стык sw-gen ↔ sw-api: перезагрузка оригинала — новый лист под тем же uid.

    sw-api (п. 54) сделал `reupload_original` полноценной заменой
    `original/image.png`; без нового поколения задача, начатая на прежнем
    листе, после перезагрузки коммитила бы свои строки и статус поверх неё.
    Как при откате и сохранении рамки: стадия задачи прежнего поколения
    закрывается SKIPPED в той же транзакции, задача отзывается после коммита.
    """
    import io
    from datetime import datetime

    from PIL import Image

    import app.api.diagrams as diagrams_api
    import app.services.storage as storage_mod
    from app.models.stage import ProcessingStage, StageStatus
    from tests.test_rollback_endpoint import UID, _diagram

    monkeypatch.setattr(storage_mod.settings, "STORAGE_PATH", str(tmp_path))
    diagram = _diagram("built")
    diagram.generation = 2
    stage = ProcessingStage(diagram_uid=UID, status=StageStatus.RUNNING,
                            celery_task_id="task-old", started_at=datetime.utcnow())
    events = []
    monkeypatch.setattr(diagrams_api, "revoke_stale_tasks",
                        lambda ids: events.append(("revoke", list(ids))))

    buf = io.BytesIO()
    Image.new("RGB", (8, 6), "white").save(buf, format="PNG")
    payload = buf.getvalue()

    class _File:
        filename = "sheet.png"
        content_type = "image/png"

        def __init__(self):
            self._buf = io.BytesIO(payload)

        async def read(self, n=-1):
            return self._buf.read(n)

        async def seek(self, pos):
            self._buf.seek(pos)

    class _Result:
        def __init__(self, value=None, rows=()):
            self._value = value
            self._rows = list(rows)

        def scalar_one_or_none(self):
            return self._value

        def scalars(self):
            return types.SimpleNamespace(all=lambda: self._rows)

    class _DB:
        async def execute(self, stmt):
            entity = stmt.column_descriptions[0]["entity"]
            if entity is Diagram:
                return _Result(diagram)
            if entity is ProcessingStage:
                return _Result(rows=[stage])
            return _Result(None)

        def add(self, obj):
            pass

        async def delete(self, obj):
            pass

        async def commit(self):
            events.append(("commit", stage.status))

    asyncio.run(diagrams_api.reupload_original(UID, file=_File(), page=1, db=_DB()))
    assert diagram.status == DiagramStatus.UPLOADED
    assert (diagram.image_width, diagram.image_height) == (8, 6)
    assert diagram.generation == 3
    assert events == [("commit", StageStatus.SKIPPED), ("revoke", ["task-old"])]
