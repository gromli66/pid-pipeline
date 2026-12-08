"""Сторож поколения листа в воркере (В4 16.10, п. 25 плана работ; миграция 0014).

Поздняя запись: откат/переоткрытие CVAT не останавливают бегущую задачу, и она
после отката пишет старый статус и строки (`worker/tasks/graph.py`, `junction.py`,
OCR). Сторож:

1. Перед телом задачи (`GenerationGuardedTask.before_start`) запоминает, при каком
   поколении листа задача работает: из заголовка `pid_generation` (повтор и
   следующий этап цепочки несут номер породившей задачи), иначе — текущий номер
   листа из БД. Заголовок с номером, который уже не равен номеру листа, — задача
   из прошлого поколения: она снимается до начала работы (`Ignore`), без ERROR.
2. На каждый `commit` любой сессии процесса, пока идёт задача, сверяет номер с БД;
   не совпал — коммит не проходит (`StaleGenerationError`), строки и статус
   откатывает транзакция. Исключение — коммит, который только закрывает
   стадию ЭТОЙ задачи (её celery id) на листе FAILED/SKIPPED (ветка отказа задачи): иначе стадия
   навсегда RUNNING и этап больше не ставится (ревью R1). Сессия, которая сама меняет строку листа, читает номер
   с `FOR UPDATE` — встаёт в очередь за транзакцией отката и видит её итог.
3. Задачи, которые задача ставит сама (повтор, следующий этап), получают её номер
   заголовком (`before_task_publish`).

Пока номер листа NULL и его никто не увеличивал, сторож ничего не меняет:
NULL == NULL — поколение то же.

Шаг 2 (дорожка A 08.12): номер ставится заголовком уже при ПОСТАНОВКЕ задачи из API
(`sheet_generation.dispatch_headers`, сторож `tests/test_generation_dispatch.py`) —
задача, дождавшаяся очереди после отката, снимается до начала работы; файлы задач —
черновик + `os.replace` при совпадении номера (`worker/utils/task_files.py`). БД
недоступна на старте — повтор задачи (`GUARD_DB_MAX_RETRIES` × `GUARD_DB_RETRY_S`),
затем `GenerationUnavailable` с uid в логе.
"""

import logging
import uuid as _uuid
from contextvars import ContextVar
from typing import Optional, Tuple

from celery import Task
from celery.exceptions import Ignore

from app.services.sheet_generation import GENERATION_HEADER

logger = logging.getLogger(__name__)

_UNSET = object()

#: (uid листа, номер поколения) задачи, которая сейчас идёт в этом процессе.
_current: ContextVar[Optional[Tuple[str, Optional[int]]]] = ContextVar(
    "pid_task_generation", default=None
)


class StaleGenerationError(RuntimeError):
    """Запись задачи из прошлого поколения листа — коммит отклонён."""

    code = "stale_generation"

    def __init__(self, uid: str, expected: Optional[int], actual: Optional[int]):
        super().__init__(
            f"sheet {uid}: task generation {expected} != sheet generation {actual} "
            f"(лист откатили, пока задача шла) — запись отброшена"
        )
        self.uid = uid
        self.expected = expected
        self.actual = actual


#: celery id задачи, которая сейчас идёт: «своя стадия» сторожа — только её
#: строка (ревью Fable круга 3, R2 С4), а не любая стадия листа.
_current_task: ContextVar[Optional[str]] = ContextVar("pid_task_id", default=None)


def current() -> Optional[Tuple[str, Optional[int]]]:
    return _current.get()


def current_task_id() -> Optional[str]:
    return _current_task.get()


def bind(uid: str, generation: Optional[int], task_id: Optional[str] = None):
    """Запомнить поколение (и celery id) задачи; вернуть токен для `release`."""
    _current_task.set(str(task_id) if task_id is not None else None)
    return _current.set((str(uid), generation))


def release(token=None) -> None:
    _current_task.set(None)
    if token is not None:
        try:
            _current.reset(token)
            return
        except ValueError:
            # токен из другого контекста (Celery зовёт хуки в одном потоке, но
            # на всякий случай) — просто обнуляем
            logger.debug("generation token from another context; clearing")
    _current.set(None)


def _diagram_uid(args, kwargs) -> Optional[str]:
    """uid листа задачи: `diagram_uid=` или первый позиционный аргумент-UUID."""
    raw = (kwargs or {}).get("diagram_uid")
    if raw is None and args:
        raw = args[0]
    if raw is None:
        return None
    try:
        return str(_uuid.UUID(str(raw)))
    except (ValueError, TypeError, AttributeError):
        return None


def _header_from_request(request) -> object:
    """Номер из заголовка задачи или `_UNSET`, если заголовка нет."""
    value = getattr(request, GENERATION_HEADER, None)
    if value is None:
        value = (getattr(request, "headers", None) or {}).get(GENERATION_HEADER)
    if isinstance(value, dict) and "gen" in value:
        return value["gen"]
    return _UNSET


#: режим `read_generation(lock=...)`: блокировка, совместимая с записью строки
#: листа другой сессией ТОЙ ЖЕ задачи, но не с `FOR UPDATE` транзакции отката.
KEY_SHARE = "key_share"


def read_generation(session, uid: str, lock=False) -> Tuple[bool, Optional[int]]:
    """(лист найден, номер поколения) из БД в транзакции `session`.

    `lock=True` — `FOR UPDATE`; `lock=KEY_SHARE` — `FOR KEY SHARE`: ждёт
    транзакцию с `FOR UPDATE` на листе (откат, `lock_sheet`) и читает номер,
    который она закоммитила, но не конфликтует с UPDATE строки листа другой
    сессией (свой репортер под-шага не встанет в очередь за своей же задачей).
    """
    from sqlalchemy import select

    from app.models import Diagram

    stmt = select(Diagram.generation).where(Diagram.uid == _uuid.UUID(uid))
    if lock == KEY_SHARE:
        stmt = stmt.with_for_update(read=True, key_share=True)
    elif lock:
        stmt = stmt.with_for_update()
    row = session.execute(stmt).first()
    if row is None:
        return False, None
    return True, row[0]


def _session_touches_diagram(session) -> bool:
    from app.models import Diagram

    return any(isinstance(obj, Diagram) for obj in (*session.new, *session.dirty, *session.deleted))


#: ключи `session.info` на одну внешнюю транзакцию сессии задачи:
#: в ней уже ушла запись помимо закрытия стадии листа (flush, bulk, text) —
_FOREIGN_WRITE = "pid_generation_foreign_write"
#: в ней flush'ем ушло закрытие стадии задачи FAILED/SKIPPED — множество id строк.
_STAGE_CLOSED = "pid_generation_stage_closed"
#: перед таким flush хоть одна закрываемая строка в БД уже была закрыта
#: (SKIPPED откатом) — закрытие задачи поверх неё не коммитится.
_CLOSED_BY_OTHER = "pid_generation_stage_closed_by_other"


def _closes_own_stage(obj, uid: str) -> bool:
    """Строка — стадия ЭТОЙ задачи (её celery id) на этом листе, переведённая в
    FAILED/SKIPPED. Стадия другой задачи листа — например, раскладки нового
    поколения, поставленной откатом, — не своя: её закрытие устаревшей задачей
    отклоняется (ревью Fable круга 3, R2 С4)."""
    from app.models.stage import ProcessingStage, StageStatus

    task_id = _current_task.get()
    return (
        isinstance(obj, ProcessingStage)
        and str(obj.diagram_uid) == uid
        and task_id is not None
        and obj.celery_task_id == task_id
        and obj.status in (StageStatus.FAILED, StageStatus.SKIPPED)
    )


def _pending_only_closes_own_stage(session, uid: str) -> bool:
    """Незаписанные изменения сессии — только закрытие стадий листа (или их нет)."""
    if session.new or session.deleted:
        return False
    return all(_closes_own_stage(obj, uid) for obj in session.dirty)


def _commit_only_closes_own_stage(session, uid: str) -> bool:
    """Вся транзакция — закрытие стадии листа FAILED/SKIPPED и ничего больше."""
    if session.info.get(_FOREIGN_WRITE):
        return False
    if not _pending_only_closes_own_stage(session, uid):
        return False
    return bool(session.dirty) or bool(session.info.get(_STAGE_CLOSED))


def track_flush(session, flush_context) -> None:
    """Слушатель `after_flush`: что ушло в БД в этой транзакции задачи."""
    bound = _current.get()
    if bound is None:
        return
    if not _pending_only_closes_own_stage(session, bound[0]):
        session.info[_FOREIGN_WRITE] = True
    elif session.dirty:
        # в after_flush session.dirty ещё в состоянии до flush — это и есть
        # строки, которые закрыла САМА транзакция задачи
        session.info.setdefault(_STAGE_CLOSED, set()).update(
            obj.id for obj in session.dirty if _closes_own_stage(obj, bound[0]))


def track_before_flush(session, flush_context, instances) -> None:
    """Слушатель `before_flush`: закрытие своей стадии уходит в БД раньше коммита
    (autoflush, явный flush) — состояние строки в БД смотрим ДО него, пока там не
    наша запись (ревью Fable круга 3, R2 С2)."""
    bound = _current.get()
    if bound is None or not session.dirty:
        return
    if not _pending_only_closes_own_stage(session, bound[0]):
        return
    # строку, чьё закрытие уже ушло прошлым flush этой транзакции, проверили тогда:
    # сейчас в БД наша же запись
    own_flushed = session.info.get(_STAGE_CLOSED) or set()
    ids = [obj.id for obj in session.dirty
           if _closes_own_stage(obj, bound[0]) and obj.id not in own_flushed]
    if _already_closed(session, ids):
        session.info[_CLOSED_BY_OTHER] = True


def track_execute(orm_execute_state) -> None:
    """Слушатель `do_orm_execute`: UPDATE/INSERT/DELETE мимо unit of work (bulk,
    text) — чужая запись, исключение для закрытия стадии на неё не распространяется."""
    if _current.get() is None or orm_execute_state.is_select:
        return
    orm_execute_state.session.info[_FOREIGN_WRITE] = True


def reset_write_marks(session, transaction) -> None:
    """Слушатель `after_transaction_end`: метки живут одну внешнюю транзакцию."""
    if transaction.parent is None:
        session.info.pop(_FOREIGN_WRITE, None)
        session.info.pop(_STAGE_CLOSED, None)
        session.info.pop(_CLOSED_BY_OTHER, None)


def _already_closed(session, stage_ids) -> bool:
    """Хоть одна из закрываемых строк в БД уже не PENDING/RUNNING.

    Без autoflush: незаписанное закрытие самой задачи не должно попасть в ответ.
    """
    if not stage_ids:
        return False
    from sqlalchemy import select

    from app.models.stage import ProcessingStage, StageStatus

    with session.no_autoflush:
        statuses = session.execute(
            select(ProcessingStage.status).where(ProcessingStage.id.in_(stage_ids))
        ).scalars().all()
    return any(s not in (StageStatus.PENDING, StageStatus.RUNNING) for s in statuses)


def check_before_commit(session) -> None:
    """Слушатель `before_commit`: запись из прошлого поколения не коммитится."""
    bound = _current.get()
    if bound is None:
        return
    uid, expected = bound
    # Номер читается ВСЕГДА под блокировкой строки листа (ревью Fable круга 3,
    # R1): иначе коммит задачи (start_stage, результат) проскакивает между
    # чтением стадий откатом и его коммитом — стадия RUNNING навсегда, строки
    # задачи переживают purge. FOR UPDATE — сессии, которая сама пишет строку
    # листа (она её всё равно заблокирует на flush). Остальные (start_stage,
    # репортер под-шага — отдельная сессия той же задачи) — FOR KEY SHARE: ждёт
    # FOR UPDATE отката, но не UPDATE строки листа первой сессией этой же задачи.
    closes_stage_only = _commit_only_closes_own_stage(session, uid)
    # Строки, чьё закрытие уже ушло flush'ем этой же транзакции (autoflush при
    # дочитывании истёкшей строки в `stage.fail` после rollback), в БД уже FAILED
    # её собственной записью — «уже закрыто» о них сказать нельзя (R2 С2).
    own_flushed = session.info.get(_STAGE_CLOSED) or set()
    closing_ids = [obj.id for obj in session.dirty
                   if _closes_own_stage(obj, uid) and obj.id not in own_flushed]
    # Без autoflush (ревью Fable круга 3, R2 С2): на сессии autoflush=True чтение
    # номера сбрасывало FAILED задачи в БД, и `_already_closed` принимал её же
    # незаписанное закрытие за закрытие откатом — закрытие отклонялось всегда,
    # стадия RUNNING навсегда. Заодно порядок замков как у отката: сначала строка
    # листа, потом строки стадий (flush — уже на коммите).
    with session.no_autoflush:
        found, actual = read_generation(
            session, uid, lock=True if _session_touches_diagram(session) else KEY_SHARE)
        if not found:
            return  # лист удалён — это решает check_deleted, не сторож поколения
        already_closed = (actual != expected and closes_stage_only
                          and (bool(session.info.get(_CLOSED_BY_OTHER))
                               or _already_closed(session, closing_ids)))
    if already_closed:
        # Строку уже закрыло событие нового поколения (`close_stale_stages`:
        # откат, сохранение рамки) — SKIPPED с причиной. Её FAILED поверх был бы
        # ложью: прогресс клиента берёт последнюю строку этапа и показал бы лист
        # упавшим (ревью 07.12, red-team R1). Закрывать нечего — запись отклоняем.
        closes_stage_only = False
    if actual != expected and closes_stage_only:
        # Ревью R1: задача прошлого поколения закрывает СВОЮ стадию (ветка
        # except/skip: rollback → fail_stage → commit). Без этого стадия
        # оставалась RUNNING навсегда, и диспетчер раскладки отвечал
        # already_running даже при force. Прочие её записи отклоняются ниже.
        logger.warning(
            "stale task closes its stage only: uid=%s task_generation=%s sheet_generation=%s",
            uid, expected, actual,
            extra={"uid": uid, "event": "stale_generation_stage_closed",
                   "task_generation": expected, "sheet_generation": actual},
        )
        return
    if actual != expected:
        logger.warning(
            "stale task write rejected: uid=%s task_generation=%s sheet_generation=%s",
            uid, expected, actual,
            extra={"uid": uid, "event": "stale_generation",
                   "task_generation": expected, "sheet_generation": actual},
        )
        raise StaleGenerationError(uid, expected, actual)


_installed = False


def install() -> None:
    """Повесить слушатель на все сессии процесса (идемпотентно)."""
    global _installed
    if _installed:
        return
    from sqlalchemy import event
    from sqlalchemy.orm import Session

    event.listen(Session, "before_commit", check_before_commit)
    event.listen(Session, "before_flush", track_before_flush)
    event.listen(Session, "after_flush", track_flush)
    event.listen(Session, "do_orm_execute", track_execute)
    event.listen(Session, "after_transaction_end", reset_write_marks)
    _installed = True


def stamp_publish(headers: dict, body) -> None:
    """`before_task_publish`: задача, поставленная из задачи, наследует её номер."""
    bound = _current.get()
    if bound is None or headers is None or GENERATION_HEADER in headers:
        return
    try:
        args, kwargs = body[0], body[1]
    except (TypeError, IndexError, KeyError):
        return
    uid = _diagram_uid(args, kwargs)
    if uid != bound[0]:
        return
    headers[GENERATION_HEADER] = {"uid": bound[0], "gen": bound[1]}


def capture_for_task(request, args, kwargs, session_factory) -> Optional[object]:
    """Запомнить поколение задачи. Вернуть токен или None (задача не про лист).

    Бросает `Ignore`, если задача пришла с номером прошлого поколения.
    """
    uid = _diagram_uid(args, kwargs)
    if uid is None:
        return None
    header = _header_from_request(request)
    db = session_factory()
    try:
        found, actual = read_generation(db, uid)
    finally:
        db.close()
    if not found:
        return None  # удалённый/несуществующий лист — решает check_deleted задачи
    task_id = getattr(request, "id", None)
    if header is _UNSET:
        return bind(uid, actual, task_id)
    if header != actual:
        logger.warning(
            "stale task skipped before start: uid=%s task_generation=%s sheet_generation=%s",
            uid, header, actual,
            extra={"uid": uid, "event": "stale_generation",
                   "task_generation": header, "sheet_generation": actual},
        )
        raise Ignore(f"stale generation {header} != {actual}")
    return bind(uid, header, task_id)


class GenerationGuardedTask(Task):
    """Базовый класс задач воркера: поколение листа на время задачи."""

    # Сброс — сигналами `task_prerun`/`task_postrun` (`worker/celery_app.py`), а не
    # `after_return`: тот не зовётся для Retry/Ignore, и номер утёк бы в следующую
    # задачу процесса.

    def before_start(self, task_id, args, kwargs):
        from sqlalchemy.exc import OperationalError

        from app.db.session import SessionLocal

        try:
            capture_for_task(self.request, args, kwargs, SessionLocal)
            # Ф9: одна задача этапа на лист и поколение — после номера
            # поколения (задача прошлого поколения снята раньше и заявку не кладёт).
            from worker.utils import stage_claim
            stage_claim.claim_stage(SessionLocal, self.name, task_id,
                                    _diagram_uid(args, kwargs),
                                    ttl_s=self.time_limit)
        except OperationalError as exc:
            # БД недоступна (перезапуск, сеть) — номер листа не прочесть. Без
            # номера задача либо писала бы вслепую, либо падала голым
            # исключением до тела без следа, какой лист и почему. Повтор с
            # паузой; кончились попытки — внятный отказ (дорожка A 08.12).
            uid = _diagram_uid(args, kwargs)
            attempt = getattr(self.request, "retries", 0) or 0
            if attempt < GUARD_DB_MAX_RETRIES:
                logger.warning(
                    "generation: номер листа не прочитан (uid=%s, задача %s, "
                    "попытка %s из %s), повтор через %s с: %s",
                    uid, self.name, attempt + 1, GUARD_DB_MAX_RETRIES + 1,
                    GUARD_DB_RETRY_S, exc,
                    extra={"uid": uid, "event": "generation_db_retry",
                           "task_id": task_id})
                raise self.retry(exc=exc, countdown=GUARD_DB_RETRY_S,
                                 max_retries=GUARD_DB_MAX_RETRIES)
            logger.error(
                "generation: номер листа не прочитан за %s попыток (uid=%s, "
                "задача %s) — задача не выполняется: %s",
                attempt + 1, uid, self.name, exc,
                extra={"uid": uid, "event": "generation_db_unavailable",
                       "task_id": task_id})
            refusal = GenerationUnavailable(uid, self.name, exc)
            # Строка стадии этой задачи (заявка API/воркера) не должна висеть
            # «в работе» до срока: закрыть FAILED с причиной (red-team 08.12).
            from worker.utils import stage_claim
            stage_claim.fail_task_stage(SessionLocal, uid, task_id, str(refusal))
            raise refusal from exc


#: Повторы задачи, когда сторож не смог прочесть номер листа из-за БД.
GUARD_DB_MAX_RETRIES = 3
GUARD_DB_RETRY_S = 10


class GenerationUnavailable(RuntimeError):
    """Номер поколения листа не прочитан (БД недоступна) — задача не начата."""

    code = "generation_unavailable"

    def __init__(self, uid, task_name, cause):
        super().__init__(
            f"sheet {uid}: задача {task_name} не начата — БД недоступна, номер "
            f"поколения листа не прочитан ({cause})")
        self.uid = uid
