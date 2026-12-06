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
   откатывает транзакция. Сессия, которая сама меняет строку листа, читает номер
   с `FOR UPDATE` — встаёт в очередь за транзакцией отката и видит её итог.
3. Задачи, которые задача ставит сама (повтор, следующий этап), получают её номер
   заголовком (`before_task_publish`).

Пока номер листа NULL и его никто не увеличивал, сторож ничего не меняет:
NULL == NULL — поколение то же.

Задача, поставленная из API, несёт номер листа на момент постановки
(`stamp_publish` читает его из БД). Ф9 — замок на лист — ниже в этом же модуле
(`ensure_sheet_lock`, `acquire_task_lock`; сам замок — `app/services/sheet_lock.py`).

Остаётся: файлы задач через временный файл + `os.replace` при совпадении номера.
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


def current() -> Optional[Tuple[str, Optional[int]]]:
    return _current.get()


def bind(uid: str, generation: Optional[int]):
    """Запомнить поколение задачи; вернуть токен для `release`."""
    return _current.set((str(uid), generation))


def release(token=None) -> None:
    if token is not None:
        try:
            _current.reset(token)
            return
        except ValueError:
            # токен из другого контекста (Celery зовёт хуки в одном потоке, но
            # на всякий случай) — просто обнуляем
            logger.debug("generation token from another context; clearing")
    _current.set(None)
    _holder.set(None)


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


def read_generation(session, uid: str, lock: bool = False) -> Tuple[bool, Optional[int]]:
    """(лист найден, номер поколения) из БД в транзакции `session`."""
    from sqlalchemy import select

    from app.models import Diagram

    stmt = select(Diagram.generation).where(Diagram.uid == _uuid.UUID(uid))
    if lock:
        stmt = stmt.with_for_update()
    row = session.execute(stmt).first()
    if row is None:
        return False, None
    return True, row[0]


def _session_touches_diagram(session) -> bool:
    from app.models import Diagram

    return any(isinstance(obj, Diagram) for obj in (*session.new, *session.dirty, *session.deleted))


# --- Ф9: замок на лист ------------------------------------------------------------
#
# Сессия задачи берёт транзакционный замок листа (`app/services/sheet_lock.py`)
# перед первой записью транзакции: flush с изменениями, DML (`query.update`,
# `delete(...)`) или commit. Замок держится до конца транзакции, так что две
# задачи (повторная доставка брокером, двойной запуск) и запрос API пишут лист
# по очереди, а не вперемешку.
#
# Повторный вход: у задачи бывает вторая сессия (репортер под-шага —
# `make_step_reporter`), которая коммитит, пока главная держит замок. Advisory-
# замок принадлежит соединению, вторая сессия ждала бы первую вечно (Postgres
# этот цикл не видит: он через питон). Поэтому, пока замок держит одна сессия
# процесса, остальные сессии этой же задачи его не берут — задача уже владелец.

_LOCK_INFO = "pid_sheet_lock"

#: id сессии процесса, которая держит замок листа задачи (None — никто).
_holder: ContextVar[Optional[int]] = ContextVar("pid_sheet_lock_holder", default=None)


def ensure_sheet_lock(session) -> None:
    """Взять замок листа задачи в транзакции `session`, если он здесь нужен."""
    bound = _current.get()
    if bound is None or session.info.get(_LOCK_INFO):
        return
    holder = _holder.get()
    if holder is not None and holder != id(session):
        return  # замок уже у другой сессии этой задачи
    from app.services import sheet_lock

    if not sheet_lock.applies(session):
        return
    sheet_lock.lock_sheet_sync(session.connection(), bound[0])
    session.info[_LOCK_INFO] = True
    _holder.set(id(session))


def _lock_before_flush(session, flush_context, instances) -> None:
    ensure_sheet_lock(session)


def _lock_before_dml(orm_execute_state) -> None:
    if orm_execute_state.is_insert or orm_execute_state.is_update or orm_execute_state.is_delete:
        ensure_sheet_lock(orm_execute_state.session)


def _lock_released(session, transaction) -> None:
    """Конец корневой транзакции — замок снят самим Postgres; забываем держателя."""
    if transaction.parent is not None:
        return
    if session.info.pop(_LOCK_INFO, None) and _holder.get() == id(session):
        _holder.set(None)


def check_before_commit(session) -> None:
    """Слушатель `before_commit`: запись из прошлого поколения не коммитится."""
    bound = _current.get()
    if bound is None:
        return
    # Ф9: под замком листа — тогда откат из API (берёт тот же замок) не
    # вклинится между сверкой номера и коммитом.
    ensure_sheet_lock(session)
    uid, expected = bound
    # FOR UPDATE — только сессии, которая сама пишет строку листа (она эту строку
    # всё равно заблокирует на flush). Остальные (репортер под-шага — отдельная
    # сессия той же задачи) читают без блокировки: иначе вторая сессия ждала бы
    # замок, который держит первая сессия этой же задачи.
    found, actual = read_generation(session, uid, lock=_session_touches_diagram(session))
    if not found:
        return  # лист удалён — это решает check_deleted, не сторож поколения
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
    event.listen(Session, "before_flush", _lock_before_flush)
    event.listen(Session, "do_orm_execute", _lock_before_dml)
    event.listen(Session, "after_transaction_end", _lock_released)
    _installed = True


def stamp_publish(headers: dict, body, session_factory=None) -> None:
    """`before_task_publish`: задача несёт номер поколения, при котором её поставили.

    Задача, поставленная из задачи того же листа (повтор, следующий этап), —
    номер породившей задачи. Иначе (постановка из API) — номер листа из БД на
    момент постановки (`session_factory`): задача, дождавшаяся очереди уже после
    отката, снимется до старта, а не сочтётся новой. Номер не прочитался — задача
    уходит без заголовка (прежнее поведение: номер возьмётся на старте) и WARNING.
    """
    if headers is None or GENERATION_HEADER in headers:
        return
    try:
        args, kwargs = body[0], body[1]
    except (TypeError, IndexError, KeyError):
        return
    uid = _diagram_uid(args, kwargs)
    if uid is None:
        return
    bound = _current.get()
    if bound is not None and bound[0] == uid:
        headers[GENERATION_HEADER] = {"uid": bound[0], "gen": bound[1]}
        return
    if session_factory is None:
        return
    from sqlalchemy.exc import SQLAlchemyError

    try:
        db = session_factory()
        try:
            found, gen = read_generation(db, uid)
        finally:
            db.close()
    except SQLAlchemyError:
        logger.warning(
            "generation not stamped at publish: uid=%s (task will take it at start)", uid,
            exc_info=True, extra={"uid": uid, "event": "generation_stamp_failed"},
        )
        return
    if found:
        headers[GENERATION_HEADER] = {"uid": uid, "gen": gen}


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
    if header is _UNSET:
        return bind(uid, actual)
    if header != actual:
        logger.warning(
            "stale task skipped before start: uid=%s task_generation=%s sheet_generation=%s",
            uid, header, actual,
            extra={"uid": uid, "event": "stale_generation",
                   "task_generation": header, "sheet_generation": actual},
        )
        raise Ignore(f"stale generation {header} != {actual}")
    return bind(uid, header)


class GenerationGuardedTask(Task):
    """Базовый класс задач воркера: поколение листа на время задачи."""

    # Сброс — сигналами `task_prerun`/`task_postrun` (`worker/celery_app.py`), а не
    # `after_return`: тот не зовётся для Retry/Ignore, и номер утёк бы в следующую
    # задачу процесса.

    def before_start(self, task_id, args, kwargs):
        from app.db.session import SessionLocal

        capture_for_task(self.request, args, kwargs, SessionLocal)
        acquire_task_lock(SessionLocal)

    def retry(self, args=None, kwargs=None, exc=None, *rest, **options):
        """Запись отклонена сторожем поколения — повторять нечего: лист откатили.

        Задачи зовут `self.retry(exc=exc)` из общего `except Exception`; повтор
        ушёл бы в очередь лишь затем, чтобы сняться до старта. Снимаем сразу
        (`Ignore`), с WARNING вместо второго круга ERROR.
        """
        if isinstance(exc, StaleGenerationError):
            logger.warning(
                "stale task not retried: uid=%s task_generation=%s sheet_generation=%s",
                exc.uid, exc.expected, exc.actual,
                extra={"uid": exc.uid, "event": "stale_generation",
                       "task_generation": exc.expected, "sheet_generation": exc.actual},
            )
            raise Ignore(str(exc))
        return super().retry(args, kwargs, exc, *rest, **options)


# --- Ф9: замок задачи на лист -----------------------------------------------------

#: Замок задачи этого процесса (None — задача не про лист или замок не нужен).
_task_lock: ContextVar[Optional[object]] = ContextVar("pid_sheet_task_lock", default=None)


def acquire_task_lock(session_factory) -> Optional[object]:
    """Взять замок задачи на лист (после сверки поколения). Ждёт другую задачу."""
    bound = _current.get()
    if bound is None:
        return None
    from app.services import sheet_lock

    probe = session_factory()
    try:
        if not sheet_lock.applies(probe):
            return None
        engine = probe.get_bind()
    finally:
        probe.close()
    lock = sheet_lock.TaskSheetLock(bound[0], engine)
    lock.acquire()
    _task_lock.set(lock)
    # Пока ждали другую задачу листа, лист могли откатить: сверка поколения в
    # `capture_for_task` была ДО ожидания. Сверить ещё раз уже под замком.
    db = session_factory()
    try:
        found, actual = read_generation(db, bound[0])
    finally:
        db.close()
    if found and actual != bound[1]:
        logger.warning(
            "stale task skipped after waiting for sheet: uid=%s task_generation=%s sheet_generation=%s",
            bound[0], bound[1], actual,
            extra={"uid": bound[0], "event": "stale_generation",
                   "task_generation": bound[1], "sheet_generation": actual},
        )
        release_task_lock()
        release()
        raise Ignore(f"stale generation {bound[1]} != {actual}")
    return lock


def release_task_lock() -> None:
    """`task_postrun`: отпустить замок задачи (идемпотентно)."""
    lock = _task_lock.get()
    if lock is None:
        return
    _task_lock.set(None)
    lock.release()
