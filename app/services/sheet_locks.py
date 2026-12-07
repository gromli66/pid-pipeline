"""Замки листа внутри процесса api (red-team п. 41/54 плана работ).

С уходом тяжёлой работы в `asyncio.to_thread` между записью одного файла листа
и записью связанного с ним (COCO → маска аппаратов, PNG → размеры и строка
артефакта) цикл событий отдаёт управление, и второй запрос к тому же листу
вклинивается: на диске остаётся смесь двух правок. Замок — по (операция, uid),
живёт, пока его кто-то держит (`WeakValueDictionary`).

Это замок ОДНОГО процесса. Запросы других воркеров uvicorn упорядочивает БД:
вызывающий под замком берёт строку листа `SELECT ... FOR UPDATE`.
"""
import asyncio
import weakref
from uuid import UUID

_LOCKS: "weakref.WeakValueDictionary[tuple, asyncio.Lock]" = weakref.WeakValueDictionary()


def sheet_lock(scope: str, uid: UUID) -> asyncio.Lock:
    """Замок операции `scope` над листом `uid` в этом процессе."""
    key = (scope, str(uid))
    lock = _LOCKS.get(key)
    if lock is None:
        lock = asyncio.Lock()
        _LOCKS[key] = lock
    return lock
