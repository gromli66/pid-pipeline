"""Замок на лист (Ф9, п. 25 плана работ): две задачи/запроса не пишут в один лист разом.

Механизм — как уже принято в проекте (`app/api/diagrams.py`, номер листа):
транзакционный advisory-замок Postgres `pg_advisory_xact_lock`. Он держится до
конца транзакции (commit/rollback снимают его сами — забыть отпустить нельзя,
упавший процесс отпускает его вместе с соединением). Отдельной таблицы, Redis и
миграции не нужно.

Ключ — ДВА int4 `(SHEET_LOCK_NS, crc32(uid))`, а не питоновский `hash()`: тот
солится на процесс (PYTHONHASHSEED) и у двух процессов разный. Пространство
двух int4 в Postgres не пересекается с одноключевым `bigint`, которым берёт
замок `diagrams.py`. Коллизия crc32 двух листов лишь заставит их писать по
очереди — ошибки не даёт.

Кто берёт:
- воркер — сторож задачи (`worker/utils/generation_guard.py`): перед первой
  записью транзакции (flush / DML / commit) сессии, работающей на лист задачи.
  Ждёт сколько нужно: держатель — короткая транзакция записи;
- API — писатели, которые меняют поколение листа (откат, переоткрытие CVAT,
  сохранение рамки): ДО чтения листа, чтобы проверки статуса шли уже под
  замком. API не висит: `pg_try_advisory_xact_lock` с опросом до
  `SHEET_LOCK_API_WAIT_SEC`, потом 409 «лист занят».

Два уровня (два пространства ключей, друг друга не ждут):
- ЗАМОК ЗАПИСИ `SHEET_LOCK_NS` — транзакционный, короткий: API-писатели и
  транзакции записи задачи. Разводит запрос API и коммит задачи (откат не
  вклинится между сверкой поколения и коммитом задачи) и два запроса между собой;
- ЗАМОК ЗАДАЧИ `SHEET_TASK_NS` — на всё время задачи, на отдельном соединении
  (`TaskSheetLock`). Разводит две задачи одного листа: повторную доставку
  брокером (окно невидимости, потерянный воркер), двойной запуск. Замка записи
  мало: копия задачи читает «артефакта нет» до первой записи (upsert) и потом
  вставляет второй. API этот замок не берёт — откат бегущую задачу не ждёт,
  её записи отбрасывает сторож поколения.

Не Postgres (SQLite тестов, подделки сессий) — замок не берётся, поведение
прежнее. Флаг `SHEET_WRITE_LOCK=false` — то же самое на бою: ни одного лишнего
запроса, побайтно старое поведение.
"""

import asyncio
import logging
import time
import uuid as _uuid
import zlib
from typing import Optional

from sqlalchemy import text

logger = logging.getLogger(__name__)

#: Пространство ключей замка ЗАПИСИ листа ('PID1'); второе число — crc32 uid.
SHEET_LOCK_NS = 0x50494431
#: Пространство ключей замка ЗАДАЧИ листа ('PIDT').
SHEET_TASK_NS = 0x50494454

_LOCK_SQL = text("SELECT pg_advisory_xact_lock(:ns, :key)")
_TRY_SQL = text("SELECT pg_try_advisory_xact_lock(:ns, :key)")


class SheetBusyError(RuntimeError):
    """Лист занят другой записью дольше, чем запрос API готов ждать."""

    code = "sheet_busy"

    def __init__(self, uid, waited: float):
        super().__init__(f"sheet {uid}: write lock busy for {waited:.1f}s")
        self.uid = str(uid)
        self.waited = waited


def lock_key(uid) -> int:
    """Второе число ключа: crc32 байтов UUID как знаковый int4."""
    raw = zlib.crc32(_uuid.UUID(str(uid)).bytes)
    return raw - (1 << 32) if raw >= (1 << 31) else raw


def enabled() -> bool:
    from app.config import settings

    return bool(getattr(settings, "SHEET_WRITE_LOCK", True))


def _dialect_name(db) -> Optional[str]:
    """Диалект сессии (Session/AsyncSession) или None у подделки без `get_bind`."""
    get_bind = getattr(db, "get_bind", None)
    if get_bind is None:
        return None
    bind = get_bind()
    dialect = getattr(bind, "dialect", None)
    return getattr(dialect, "name", None)


def applies(db) -> bool:
    """Брать ли замок в этой сессии: флаг включён и под сессией Postgres."""
    return enabled() and _dialect_name(db) == "postgresql"


def _params(uid) -> dict:
    return {"ns": SHEET_LOCK_NS, "key": lock_key(uid)}


def lock_sheet_sync(connection, uid) -> None:
    """Воркер: ждать замок листа в транзакции `connection` (Connection/Session)."""
    connection.execute(_LOCK_SQL, _params(uid))


async def lock_sheet(db, uid, wait_sec: Optional[float] = None, poll_sec: float = 0.2) -> bool:
    """API: взять замок листа в транзакции `db` (AsyncSession) или `SheetBusyError`.

    Возвращает True, если замок взят, False — если он здесь не применяется
    (флаг выключен, не Postgres). Ждёт без блокировки цикла событий.
    """
    if not applies(db):
        return False
    if wait_sec is None:
        from app.config import settings

        wait_sec = float(getattr(settings, "SHEET_LOCK_API_WAIT_SEC", 15))
    params = _params(uid)
    started = time.monotonic()
    while True:
        got = (await db.execute(_TRY_SQL, params)).scalar()
        if got:
            return True
        waited = time.monotonic() - started
        if waited >= wait_sec:
            logger.warning(
                "sheet write lock busy: uid=%s waited=%.1fs", uid, waited,
                extra={"uid": str(uid), "event": "sheet_busy", "waited_sec": round(waited, 1)},
            )
            raise SheetBusyError(uid, waited)
        await asyncio.sleep(poll_sec)


async def lock_sheet_or_409(db, uid, wait_sec: Optional[float] = None) -> bool:
    """`lock_sheet` для эндпоинта: занятый лист — HTTP 409, а не 500."""
    from fastapi import HTTPException

    try:
        return await lock_sheet(db, uid, wait_sec=wait_sec)
    except SheetBusyError as exc:
        raise HTTPException(
            status_code=409,
            detail="Лист сейчас записывает другая задача или запрос — повторите через несколько секунд",
        ) from exc


class TaskSheetLock:
    """Замок задачи на лист: сессионный advisory-замок на отдельном соединении.

    Держится от старта задачи до `task_postrun`. Соединение в AUTOCOMMIT — оно не
    висит «idle in transaction». Упал процесс — Postgres снимает замок вместе с
    соединением.
    """

    def __init__(self, uid, engine):
        self.uid = str(uid)
        self.key = lock_key(uid)
        self._engine = engine
        self._conn = None

    def acquire(self) -> None:
        conn = self._engine.connect().execution_options(isolation_level="AUTOCOMMIT")
        params = {"ns": SHEET_TASK_NS, "key": self.key}
        try:
            got = conn.execute(text("SELECT pg_try_advisory_lock(:ns, :key)"), params).scalar()
            if not got:
                logger.info(
                    "sheet busy with another task, waiting: uid=%s", self.uid,
                    extra={"uid": self.uid, "event": "sheet_task_lock_wait"},
                )
                started = time.monotonic()
                conn.execute(text("SELECT pg_advisory_lock(:ns, :key)"), params)
                logger.info(
                    "sheet task lock acquired after %.1fs: uid=%s",
                    time.monotonic() - started, self.uid,
                    extra={"uid": self.uid, "event": "sheet_task_lock_acquired"},
                )
        except BaseException:
            conn.close()
            raise
        self._conn = conn

    def release(self) -> None:
        conn, self._conn = self._conn, None
        if conn is None:
            return
        try:
            conn.execute(text("SELECT pg_advisory_unlock(:ns, :key)"),
                         {"ns": SHEET_TASK_NS, "key": self.key})
        except Exception:
            # Замок всё равно снимется при закрытии соединения ниже; но если и
            # закрыть не выйдет — соединение вернётся в пул С ЗАМКОМ. Поэтому
            # не в пул: invalidate рвёт соединение, Postgres снимает замок.
            logger.warning(
                "sheet task lock unlock failed, dropping connection: uid=%s", self.uid,
                exc_info=True, extra={"uid": self.uid, "event": "sheet_task_lock_unlock_failed"},
            )
            conn.invalidate()
        finally:
            conn.close()
