"""Поколение листа (В4 16.10, п. 25 плана работ; колонка `diagrams.generation`, миграция 0014).

Откат бегущие задачи не останавливает: задача, запущенная до отката, дописывает
статус и строки уже ПОСЛЕ него («поздняя запись»). Поэтому у листа есть номер
поколения: каждое событие, обесценивающее бегущие задачи (откат, переоткрытие
CVAT, сохранение рамки; поворот — когда появится, п. 37), увеличивает номер, а
задача, начавшая работу при другом номере, свои записи не коммитит — сторож
`worker/utils/generation_guard.py`.

Номер увеличивается в ТОЙ ЖЕ транзакции, что и сам откат: либо оба видны, либо
ни одного. Транзакция bump ПЕРВЫМ запросом берёт строку листа `FOR UPDATE`
(`lock_sheet`) — до purge и до чтения стадий; сторож задачи на каждом коммите
читает номер под блокировкой той же строки. Откат и коммит задачи поэтому идут
строго по очереди (ревью Fable круга 3, R1): либо задача закоммитила раньше, и
откат видит и сносит её строки и стадию, либо откат раньше, и коммит задачи
видит новый номер и отклоняется.
"""

import logging
from datetime import datetime
from typing import Optional

logger = logging.getLogger(__name__)

#: Имя заголовка Celery, которым задача несёт номер поколения (повторы и
#: следующие этапы цепочки наследуют его от породившей задачи).
GENERATION_HEADER = "pid_generation"


def next_generation(current: Optional[int]) -> int:
    """Следующий номер: NULL (лист ни разу не откатывали) → 1."""
    return (current or 0) + 1


async def lock_sheet(db, diagram_uid):
    """Строка листа `SELECT ... FOR UPDATE` — первым запросом транзакции bump.

    Держит строку до коммита: коммит задачи (сторож читает номер под блокировкой)
    ждёт конца отката, а откат — конца коммита задачи. `populate_existing` —
    значения из БД под блокировкой, а не из карты сессии: на них считается
    следующий номер. None — листа нет.
    """
    from sqlalchemy import select

    from app.models import Diagram

    result = await db.execute(
        select(Diagram)
        .where(Diagram.uid == diagram_uid)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    return result.scalar_one_or_none()


def bump_generation(diagram) -> int:
    """Увеличить поколение листа в текущей транзакции; коммит — за вызывающим.

    Только под блокировкой строки (`lock_sheet` в начале транзакции): номер
    прочитан под `FOR UPDATE`, конкурентной записи номера до коммита нет, и
    `+1` здесь равен `coalesce(generation, 0) + 1` в SQL.
    """
    diagram.generation = next_generation(diagram.generation)
    return diagram.generation


def generation_header(diagram_uid, generation: Optional[int]) -> dict:
    """Заголовок для `send_task(..., headers=...)`: номер, при котором задачу поставили."""
    return {GENERATION_HEADER: {"uid": str(diagram_uid), "gen": generation}}


def dispatch_headers(diagram, uid=None) -> dict:
    """Заголовки постановки задачи листа из API: номер поколения НА ПОСТАНОВКЕ.

    Без него номер задачи брался при её старте, и задача, поставленная до
    отката и дождавшаяся очереди после него, считалась новой (шаг 2 сторожа,
    дорожка A 08.12). Все `send_task`/`apply_async` из `app/` идут с ним —
    сторож `tests/test_generation_dispatch.py`.
    """
    return generation_header(diagram.uid if uid is None else uid,
                             getattr(diagram, "generation", None))


async def read_dispatch_headers(db, diagram_uid) -> dict:
    """`dispatch_headers` для места, где строки листа под рукой нет (раскладка)."""
    from sqlalchemy import select

    from app.models import Diagram

    result = await db.execute(select(Diagram).where(Diagram.uid == diagram_uid))
    diagram = result.scalar_one_or_none()
    if diagram is None:
        return {}
    return generation_header(diagram_uid, getattr(diagram, "generation", None))


async def close_stale_stages(db, diagram_uid, reason: str) -> list:
    """Закрыть SKIPPED незавершённые стадии задач листа — в транзакции нового поколения.

    Зовётся рядом с `bump_generation`, до коммита (ревью road/sw-gen 07.12). Задача,
    начавшая работу при прежнем номере, свою запись не закоммитит — сторож поколения
    отклонит и результат, и её собственный `fail_stage`. Без этого строка стадии
    навсегда оставалась RUNNING, а диспетчер раскладки на каждый вызов отвечал
    ALREADY_RUNNING («пересчитывается» без конца).

    Возвращает celery id закрытых стадий: отозвать их — `revoke_stale_tasks`, ПОСЛЕ
    коммита (не отзывать задачи, если откат не состоялся).
    """
    from sqlalchemy import or_, select

    from app.models.stage import ProcessingStage, StageStatus, StageType

    result = await db.execute(
        select(ProcessingStage).where(
            ProcessingStage.diagram_uid == diagram_uid,
            ProcessingStage.status.in_([StageStatus.PENDING, StageStatus.RUNNING]),
            # Только стадии задач воркера. Строки без задачи — операторские
            # (рамка `/start`, CVAT-операция в запросе API): сторож поколения их
            # не трогает, их закрывает собственный эндпоинт. Закрой мы RUNNING-
            # строку рамки при сохранении очистки, `/complete` её бы не нашёл.
            # Раскладка — всегда задача воркера: строка PENDING без id — сирота
            # диспетчера (API умер между коммитом строки и записью id); оставь
            # её — `dispatch_layout(force=True)` навсегда отвечал бы
            # already_running (проверка починки 07.12).
            or_(ProcessingStage.celery_task_id.isnot(None),
                ProcessingStage.stage_type == StageType.LAYOUT),
        )
    )
    task_ids = []
    now = datetime.utcnow()
    for stage in result.scalars().all():
        stage.status = StageStatus.SKIPPED
        stage.completed_at = now
        stage.current_step = None
        stage.error_message = reason
        if stage.started_at:
            stage.duration_seconds = (now - stage.started_at).total_seconds()
        if stage.celery_task_id:
            task_ids.append(stage.celery_task_id)
    return task_ids


def _revoke_one(task_id: str) -> None:
    """Отозвать задачу без terminate: строки БД ей не даст записать сторож
    поколения, а убивать процесс на полпути опаснее (прецедент —
    `layout_dispatch._revoke`). Задачу из очереди revoke снимает до старта —
    иначе она стартовала бы с НОВЫМ номером листа (номер задачи из API берётся
    при старте) и считала бы зря.

    ⚠ Файлы сторож не охраняет: уже бегущая задача допишет свой файл (холст
    раскладки пишется до коммита строки). Это шаг 2 сторожа — запись файла при
    совпадении поколения, — не сделано."""
    from worker.celery_app import celery_app

    celery_app.control.revoke(task_id)


def revoke_stale_tasks(task_ids, diagram_uid=None, reason: Optional[str] = None) -> None:
    """Отозвать задачи закрытых стадий. Сбой брокера — warning, не ошибка отката:
    строки уже закрыты и закоммичены, а запись задачи отклонит сторож.

    `diagram_uid` и `reason` (та же причина, что в `close_stale_stages`: какое
    событие и до какого этапа) — в сообщение и `extra` лога (ревью Fable R3)."""
    uid = str(diagram_uid) if diagram_uid is not None else None
    for task_id in task_ids:
        try:
            _revoke_one(task_id)
        except Exception as exc:  # noqa: BLE001 — брокер может быть недоступен
            logger.warning(
                "generation: не удалось отозвать %s (uid=%s, %s): %s",
                task_id, uid, reason, exc,
                extra={"uid": uid, "event": "revoke_failed", "task_id": task_id,
                       "reason": reason, "error": str(exc)},
            )
