"""Этап листа уже идёт — сказать оператору до постановки, а не снять молча.

Решение Максима 08.12 по Ф9: повторный запуск этапа, занятого живой (или
зависшей от убитого процесса) стадией, не отбрасывается молча. Первая линия —
здесь, в API, до `send_task`: дверь по кнопке отвечает 409 с текстом «какой
этап, с какого времени идёт, когда можно повторить или откатите этап»;
автоцепочка (подтверждение) задачу не ставит, пишет warning и кладёт тот же
текст в ответ полем `stage_busy`, не роняя само подтверждение.

Вторая линия остаётся в воркере (`worker/utils/stage_claim.claim_stage`): она
ловит то, чего API не видит, — окно очереди (строки стадии ещё нет) и гонку
двух запросов. Правило живости у обеих линий одно — `stage_claim.live_window_s`:
срок, после которого воркер перестаёт снимать задачу, и есть срок, который
сервер называет оператору.

Живость судится в Python по самой свежей незавершённой строке этапа: старше
неё строки не моложе. Строка без `started_at` и без `created_at` по возрасту
неотличима от вечной и не блокирует (то же правило, что у прежнего
`running_graph_build`).
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Iterable, Optional
from uuid import UUID

from fastapi import HTTPException
from sqlalchemy import select

from app.models.stage import ProcessingStage, StageStatus, StageType
from worker.utils.stage_claim import TASK_STAGES, TASK_TIME_LIMITS, live_window_s

logger = logging.getLogger(__name__)

#: Подписи этапов для оператора (как на кнопках «Ручной правки»).
STAGE_LABELS = {
    "ocr": "Распознавание текста (OCR)",
    "graph_building": "Сборка схемы",
    "junction_classification": "Детекция перекрёстков",
    "skeletonization": "Скелетизация",
    "final_skeletonization": "Финальная скелетизация",
    "segmentation": "Выделение труб",
    "direction_classification": "Классификация направления",
}


@dataclass(frozen=True)
class BusyStage:
    """Живая стадия этапа листа."""

    stage: str
    stage_id: int
    celery_task_id: Optional[str]
    since: datetime
    until: datetime

    @property
    def message(self) -> str:
        now = datetime.utcnow()
        ran = max(0, int((now - self.since).total_seconds() // 60))
        left = max(1, int((self.until - now).total_seconds() // 60) + 1)
        label = STAGE_LABELS.get(self.stage, self.stage)
        return (
            f"Этап «{label}» этого листа уже идёт с {self.since:%H:%M} UTC "
            f"({ran} мин). Повторный запуск не поставлен. Дождитесь окончания; "
            f"если этап завис — повторить можно после {self.until:%H:%M} UTC "
            f"(через {left} мин) или откатите этап."
        )

    def as_dict(self) -> dict:
        return {"stage": self.stage, "message": self.message,
                "since": self.since.isoformat(), "until": self.until.isoformat()}


async def find_busy_stage(db, uid: UUID, task_names: Iterable[str]) -> Optional[BusyStage]:
    """Первая живая стадия среди этапов задач `task_names`, иначе None."""
    now = datetime.utcnow()
    for task_name in task_names:
        value = TASK_STAGES.get(task_name)
        if value is None:
            continue
        result = await db.execute(
            select(ProcessingStage)
            .where(
                ProcessingStage.diagram_uid == uid,
                ProcessingStage.stage_type == StageType(value),
                ProcessingStage.status.in_([StageStatus.PENDING, StageStatus.RUNNING]),
            )
            .order_by(ProcessingStage.id.desc())
            .limit(1)
        )
        stage = result.scalar_one_or_none()
        # Тип и статус перепроверяются здесь же, а не только в `where`: судится
        # сама строка, и подделки сессии в тестах (отдают одну строку на любой
        # запрос) не выдают чужой этап за занятый.
        if (not isinstance(stage, ProcessingStage)
                or stage.stage_type != StageType(value)
                or stage.status not in (StageStatus.PENDING, StageStatus.RUNNING)):
            continue
        stamps = [t for t in (stage.started_at, stage.created_at) if t is not None]
        if not stamps:
            continue
        since = max(stamps)
        until = since + timedelta(seconds=live_window_s(TASK_TIME_LIMITS.get(task_name)))
        if until <= now:
            logger.info(
                "Стадия %s (%s) старше срока жизни — сиротой не блокирует",
                stage.id, value, extra={"event": "stale_stage", "uid": str(uid)})
            continue
        return BusyStage(stage=value, stage_id=stage.id,
                         celery_task_id=stage.celery_task_id,
                         since=since, until=until)
    return None


async def ensure_stage_free(db, uid: UUID, *task_names: str) -> None:
    """Дверь по кнопке: этап занят — 409 с текстом для оператора."""
    busy = await find_busy_stage(db, uid, task_names)
    if busy is None:
        return
    logger.warning(
        "Запуск отклонён: uid=%s этап %s уже идёт (стадия %s, задача %s)",
        uid, busy.stage, busy.stage_id, busy.celery_task_id,
        extra={"event": "stage_busy", "uid": str(uid), "stage": busy.stage,
               "busy_task_id": busy.celery_task_id})
    raise HTTPException(status_code=409, detail=busy.message)


async def skip_if_busy(db, uid: UUID, *task_names: str) -> Optional[dict]:
    """Автоцепочка: этап занят — warning и след для клиента, задачу не ставить.

    -> `None` (ставить) или словарь для поля ответа `stage_busy`.
    """
    busy = await find_busy_stage(db, uid, task_names)
    if busy is None:
        return None
    logger.warning(
        "Автозапуск пропущен: uid=%s этап %s уже идёт (стадия %s, задача %s)",
        uid, busy.stage, busy.stage_id, busy.celery_task_id,
        extra={"event": "stage_busy", "uid": str(uid), "stage": busy.stage,
               "busy_task_id": busy.celery_task_id})
    return busy.as_dict()
