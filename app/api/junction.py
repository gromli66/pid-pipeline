"""
Junction API — ручной запуск/перезапуск детекции перекрёстков.

POST /{uid}/detect-junctions — запускает junction segmentation (CenterNet).
"""

from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import obs
from app.core.logging import get_logger
from app.db import get_async_db
from app.models import Diagram, DiagramStatus
from app.services.sheet_generation import dispatch_headers
from app.services.stage_busy import ensure_stage_free, note_dispatched

router = APIRouter()

logger = get_logger(__name__)


@router.post("/{uid}/detect-junctions")
async def start_junction_detection(
    uid: UUID,
    db: AsyncSession = Depends(get_async_db),
):
    """
    Запустить детекцию перекрёстков и мостов (ручной запуск / retry).

    Preconditions:
    - status == skeletonized_final (нормальный путь)
    - status == error + error_stage == 'detecting_junctions' (retry)

    Returns:
        task_id, status
    """
    result = await db.execute(select(Diagram).where(Diagram.uid == uid))
    diagram = result.scalar_one_or_none()

    if not diagram:
        raise HTTPException(status_code=404, detail="Diagram not found")

    allowed = diagram.status == DiagramStatus.SKELETONIZED_FINAL or (
        diagram.status == DiagramStatus.ERROR
        and diagram.error_stage == "detecting_junctions"
    )

    if not allowed:
        raise HTTPException(
            status_code=400,
            detail=(
                f"Cannot start junction detection: status is '{diagram.status.value}'"
                + (f", error_stage='{diagram.error_stage}'" if diagram.error_stage else "")
            ),
        )

    # Обновляем статус
    # Состояние до перехода держим целиком: если отправка упадёт, вернуть надо
    # всё, что переход записал, а не один статус — иначе диаграмма останется
    # в ERROR с пустым error_stage, и клиент погасит ВСЕ кнопки
    # (ui/widgets/diagram_workspace.py: _error_key).
    # Этап уже идёт (живая стадия) — 409 с текстом, до перехода статуса.
    await ensure_stage_free(db, uid, "worker.tasks.junction.task_detect_junctions")

    obs.bind(uid=str(uid), phase="junction")
    previous_state = (diagram.status, diagram.error_stage, diagram.error_message)
    diagram.status = DiagramStatus.DETECTING_JUNCTIONS
    diagram.error_message = None
    diagram.error_stage = None
    await db.commit()

    # Dispatch через send_task
    from worker.celery_app import celery_app

    try:
        async_result = celery_app.send_task(
            "worker.tasks.junction.task_detect_junctions",
            args=[str(uid), diagram.project_code],
            queue="gpu",
            headers=dispatch_headers(diagram, uid),
        )
    except Exception as exc:
        # Брокер недоступен — возвращаем состояние, каким оно было до вызова.
        # След — ДО коммита возврата: на бою БД падает вместе с брокером, и тогда
        # исключение коммита унесло бы наружу единственную запись об отказе ОТПРАВКИ.
        logger.exception(
            "Отправка детекции перекрёстков не удалась (%s) — возвращаю состояние в '%s'",
            exc, previous_state[0].value, extra={"event": "dispatch_failed"},
        )
        diagram.status, diagram.error_stage, diagram.error_message = previous_state
        await db.commit()
        raise HTTPException(
            status_code=503,
            detail=f"Worker unavailable: {exc}",
        )

    await note_dispatched(db, uid, "worker.tasks.junction.task_detect_junctions",
                          async_result.id, generation=getattr(diagram, "generation", None))
    return {
        "status": "detecting_junctions",
        "task_id": async_result.id,
        "diagram_uid": str(uid),
    }
