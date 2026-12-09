"""Одна задача этапа на лист и поколение (Ф9 в узком виде, дорожка A 08.12).

Что уже было: поколение листа + `FOR UPDATE` разводят задачу и ОТКАТ (поздняя
запись прошлого поколения отклоняется), а файловый замок `graph_store` — запись
графа. Чего не было: две задачи ОДНОГО этапа ОДНОГО листа в ОДНОМ поколении
(двойной клик, две двери постановки — `/ocr/start` и авто-OCR из подтверждения,
повтор доставки) шли параллельно: вдвое дольше CPU, а на финише вторая падала на
`uq_artifact_diagram_type` (удалить+вставить строку артефакта) и уводила лист в
ERROR, хотя первая всё посчитала.

Заслон — на БД, до тела задачи (`GenerationGuardedTask.before_start`): под
строкой листа `FOR UPDATE` ищется незавершённая (PENDING/RUNNING) стадия того же
этапа с ДРУГИМ celery id, начатая не раньше срока жизни задачи; есть — задача
снимается (`Ignore`), без ERROR и без строк. Нет — в той же транзакции кладётся
строка-заявка PENDING с id задачи; `start_stage` её подхватывает, а не заводит
вторую. Заявка задачи, не дошедшей до `start_stage` (ранний выход), снимается
после задачи (`release`, сигнал `task_postrun`).

Без fakeredis (решение главной сессии 08.12). Этапы, где повтор несёт НОВЫЕ
параметры и последний должен победить, — не здесь: FXML (ширина разрыва),
контуры (выбранные элементы), детекция (модель); раскладка — свой диспетчер.
"""
from __future__ import annotations

import logging
import uuid as _uuid
from contextvars import ContextVar
from datetime import datetime, timedelta
from typing import Optional

from celery.exceptions import Ignore

logger = logging.getLogger(__name__)

#: имя задачи → значение `StageType` (строкой: без импорта моделей при загрузке).
TASK_STAGES = {
    "worker.tasks.ocr.task_run_ocr": "ocr",
    "worker.tasks.graph.task_build_graph": "graph_building",
    "worker.tasks.junction.task_detect_junctions": "junction_classification",
    "worker.tasks.skeleton.task_skeletonize": "skeletonization",
    "worker.tasks.skeleton.task_skeletonize_simple": "final_skeletonization",
    "worker.tasks.segmentation.task_segment_pipes": "segmentation",
    "worker.tasks.direction.task_classify_direction": "direction_classification",
}

#: Жёсткий срок (`time_limit`) охраняемых задач — копия декораторов
#: `worker/tasks/*.py` для API (`app/services/stage_busy.py`), которому грузить
#: модули задач незачем. Сверка с декораторами — `tests/test_stage_busy_api.py`.
TASK_TIME_LIMITS = {
    "worker.tasks.ocr.task_run_ocr": 3600,
    "worker.tasks.graph.task_build_graph": 1800,
    "worker.tasks.junction.task_detect_junctions": 1200,
    "worker.tasks.skeleton.task_skeletonize": 1800,
    "worker.tasks.skeleton.task_skeletonize_simple": 600,
    "worker.tasks.segmentation.task_segment_pipes": 3600,
    "worker.tasks.direction.task_classify_direction": 600,
}

#: Запас к жёсткому сроку задачи: строка старше — от убитого процесса.
_TTL_MARGIN_S = 600
_DEFAULT_TTL_S = 7200


def live_window_s(ttl_s: Optional[float]) -> float:
    """Сколько секунд от начала стадия считается живой (дальше — сирота).

    Одно правило для воркера (`claim_stage`) и для API (`stage_busy`): сервер
    обещает оператору «повторить можно после …» ровно тем сроком, после
    которого воркер перестаёт снимать задачу.
    """
    return (ttl_s + _TTL_MARGIN_S) if ttl_s else _DEFAULT_TTL_S

_claim: ContextVar[Optional[int]] = ContextVar("pid_stage_claim", default=None)


def _stage_type(task_name: str):
    from app.models.stage import StageType

    value = TASK_STAGES.get(task_name)
    return StageType(value) if value else None


def claim_stage(session_factory, task_name: str, task_id: Optional[str],
                uid: Optional[str], ttl_s: Optional[float] = None) -> Optional[int]:
    """Заявить этап листа за задачей. -> id строки-заявки или None (этап не охраняется).

    Бросает `Ignore`, если тот же этап листа уже ведёт другая живая задача.
    """
    stage_type = _stage_type(task_name)
    if stage_type is None or uid is None or task_id is None:
        return None
    from sqlalchemy import func, or_, select, update

    from app.models import Diagram
    from app.models.stage import ProcessingStage, StageStatus

    cutoff = datetime.utcnow() - timedelta(seconds=live_window_s(ttl_s))
    sheet = _uuid.UUID(str(uid))
    db = session_factory()
    try:
        # Строка листа — ПЕРВЫМ запросом: вторая задача того же листа ждёт
        # здесь коммита первой и видит её заявку (тот же порядок замков, что у
        # отката: лист, потом стадии).
        found = db.execute(
            select(Diagram.uid).where(Diagram.uid == sheet).with_for_update()
        ).first()
        if found is None:
            return None     # лист удалён — решает check_deleted задачи
        # Своя строка (тот же celery id):
        # * PENDING — заявка API на постановке (`stage_busy.note_dispatched`,
        #   окно очереди): подхватить;
        # * COMPLETED — задача досчитала и закоммитила, но процесс умер до ack
        #   (acks_late): повторная доставка снимается;
        # * RUNNING — исполнитель этой доставки потерян: живого дубля с тем же
        #   id быть не может, потому что брокер переоткрывает неподтверждённое
        #   сообщение только (а) по смерти процесса (`task_reject_on_worker_lost`)
        #   или (б) по `visibility_timeout`=7200 с, а он больше срока жизни любой
        #   охраняемой задачи (`time_limit`+600 <= 4200 с), то есть к нему
        #   исполнитель уже убит жёстким лимитом, или (в) по обрыву связи с
        #   Redis — тогда Celery сам снимает незавершённую задачу
        #   (`worker_cancel_long_running_tasks_on_connection_loss`). Все три
        #   посылки заперты тестом `tests/test_redteam_step3_r2.py`. Тот же случай — `self.retry` после попытки,
        #   чей FAILED не записался (`persist_failed_attempt` глотает сбой).
        #   Строка закрывается FAILED «исполнитель потерян», задача — в работу;
        # * FAILED/SKIPPED — повтор `self.retry`: в работу.
        own = db.execute(
            select(ProcessingStage.id, ProcessingStage.status).where(
                ProcessingStage.diagram_uid == sheet,
                ProcessingStage.stage_type == stage_type,
                ProcessingStage.celery_task_id == task_id,
            ).order_by(ProcessingStage.id.desc()).limit(1)
        ).first()
        if own is not None and own[1] == StageStatus.COMPLETED:
            db.rollback()
            logger.warning(
                "stage redelivery: uid=%s stage=%s задача %s уже завершена "
                "(стадия %s) — повторная доставка снята", uid, stage_type.value,
                task_id, own[0],
                extra={"uid": str(uid), "event": "stage_redelivery",
                       "stage": stage_type.value, "task_id": task_id})
            raise Ignore(f"stage {stage_type.value} of {uid}: {task_id} redelivered")
        lost = own is not None and own[1] == StageStatus.RUNNING
        if lost:
            db.execute(update(ProcessingStage).where(
                ProcessingStage.id == own[0]).values(
                status=StageStatus.FAILED, completed_at=datetime.utcnow(),
                error_message="исполнитель потерян (процесс убит) — повторная "
                              "доставка той же задачи"))
            logger.warning(
                "stage executor lost: uid=%s stage=%s задача %s (стадия %s) — "
                "повторная доставка идёт в работу", uid, stage_type.value,
                task_id, own[0],
                extra={"uid": str(uid), "event": "stage_executor_lost",
                       "stage": stage_type.value, "task_id": task_id})
        reserved = own[0] if own is not None and own[1] == StageStatus.PENDING else None
        busy = db.execute(
            select(ProcessingStage.id, ProcessingStage.celery_task_id).where(
                ProcessingStage.diagram_uid == sheet,
                ProcessingStage.stage_type == stage_type,
                ProcessingStage.status.in_([StageStatus.PENDING, StageStatus.RUNNING]),
                ProcessingStage.celery_task_id.isnot(None),
                ProcessingStage.celery_task_id != task_id,
                or_(ProcessingStage.started_at >= cutoff,
                    ProcessingStage.created_at >= cutoff),
            ).limit(1)
        ).first()
        if busy is not None:
            if reserved is not None:
                # Своя заявка API осталась бы PENDING до срока и запирала
                # этап — закрыть её в той же транзакции.
                db.execute(update(ProcessingStage).where(
                    ProcessingStage.id == reserved).values(
                    status=StageStatus.SKIPPED,
                    error_message=f"stage busy: {busy[1]}"))
            if reserved is not None or lost:
                db.commit()
            else:
                db.rollback()
            logger.warning(
                "stage busy: uid=%s stage=%s уже ведёт задача %s (стадия %s) — "
                "задача %s снята", uid, stage_type.value, busy[1], busy[0], task_id,
                extra={"uid": str(uid), "event": "stage_busy",
                       "stage": stage_type.value, "task_id": task_id,
                       "busy_task_id": busy[1]})
            raise Ignore(f"stage {stage_type.value} of {uid} busy: {busy[1]}")
        attempt = db.execute(
            select(func.count(ProcessingStage.id)).where(
                ProcessingStage.diagram_uid == sheet,
                ProcessingStage.stage_type == stage_type)
        ).scalar() or 0
        if reserved is not None:
            # Заявка API — номер попытки ставится здесь (сама строка в счёте).
            db.execute(update(ProcessingStage).where(
                ProcessingStage.id == reserved).values(attempt=attempt))
            db.commit()
            _claim.set(reserved)
            return reserved
        row = ProcessingStage(diagram_uid=sheet, stage_type=stage_type,
                              status=StageStatus.PENDING, attempt=attempt + 1,
                              celery_task_id=task_id)
        db.add(row)
        db.commit()
        _claim.set(row.id)
        return row.id
    finally:
        db.close()


def fail_task_stage(session_factory, uid, task_id, reason: str) -> int:
    """Задача не начнётся (сторож отказал) — её незавершённую стадию в FAILED.

    Иначе заявка API (`note_dispatched`) или заявка воркера висела бы PENDING
    до срока жизни: лист «в работе», кнопка — 409. БД может быть всё ещё
    недоступна — тогда warning, строку закроет срок или откат.
    -> число закрытых строк.
    """
    if uid is None or task_id is None:
        return 0
    from sqlalchemy import update
    from sqlalchemy.exc import SQLAlchemyError

    from app.models.stage import ProcessingStage, StageStatus

    db = session_factory()
    try:
        res = db.execute(update(ProcessingStage).where(
            ProcessingStage.diagram_uid == _uuid.UUID(str(uid)),
            ProcessingStage.celery_task_id == task_id,
            ProcessingStage.status.in_([StageStatus.PENDING, StageStatus.RUNNING]),
        ).values(status=StageStatus.FAILED, error_message=reason[:500],
                 completed_at=datetime.utcnow()))
        db.commit()
        n = res.rowcount or 0
        logger.error("stage of task %s (uid=%s) закрыта FAILED: %s", task_id, uid,
                     reason, extra={"uid": str(uid), "event": "stage_failed_before_start",
                                    "task_id": task_id})
        return n
    except SQLAlchemyError as exc:
        db.rollback()
        logger.warning("stage of task %s (uid=%s) не закрыта (%s): %s", task_id, uid,
                       exc, reason, extra={"uid": str(uid), "task_id": task_id,
                                           "event": "stage_fail_unsaved"})
        return 0
    finally:
        db.close()


def adopt(db, diagram_uid, stage_type, celery_task_id):
    """Строка-заявка этой задачи (PENDING с её id), если есть, — для `start_stage`."""
    if celery_task_id is None:
        return None
    from app.models.stage import ProcessingStage, StageStatus

    return (
        db.query(ProcessingStage)
        .filter(
            ProcessingStage.diagram_uid == diagram_uid,
            ProcessingStage.stage_type == stage_type,
            ProcessingStage.celery_task_id == celery_task_id,
            ProcessingStage.status == StageStatus.PENDING,
        )
        .order_by(ProcessingStage.id.desc())
        .first()
    )


def release(session_factory=None) -> None:
    """После задачи: заявка, так и не ставшая стадией (ранний выход), — долой."""
    claim_id = _claim.get()
    _claim.set(None)
    if claim_id is None:
        return
    from sqlalchemy import delete
    from sqlalchemy.exc import SQLAlchemyError

    from app.models.stage import ProcessingStage, StageStatus

    if session_factory is None:
        from app.db.session import SessionLocal as session_factory
    db = session_factory()
    try:
        db.execute(delete(ProcessingStage).where(
            ProcessingStage.id == claim_id,
            ProcessingStage.status == StageStatus.PENDING))
        db.commit()
    except SQLAlchemyError as exc:
        # Не снятая заявка перестанет мешать по сроку (`_TTL_MARGIN_S`).
        db.rollback()
        logger.warning("stage claim %s не снята: %s", claim_id, exc,
                       extra={"event": "stage_claim_release_failed",
                              "stage_id": claim_id})
    finally:
        db.close()
