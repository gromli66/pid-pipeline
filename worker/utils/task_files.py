"""Файлы результатов задач: черновик + `os.replace` при совпадении поколения листа.

Шаг 2 сторожа поколения (В4 16.10, дорожка A 08.12). Задачи писали выходы
`open(path, "w")` / `cv2.imwrite(path)` прямо в цель:

* обрыв посреди записи (таймаут, OOM, диск) оставлял усечённый файл, который
  следующий этап или вкладка читали как настоящий;
* задача, бегущая после отката листа, дописывала свой файл поверх нового
  поколения — строки БД ей не даст закоммитить сторож, а файл он не охранял.

Здесь: черновик рядом с целью (свой у процесса и потока, расширение цели
сохранено — по нему `cv2` выбирает формат), перед `os.replace` — сверка номера
поколения задачи с листом в БД. Не совпал — черновик удаляется,
`StaleGenerationError`, цель не тронута. Вне задачи (номер не привязан) —
просто атомарная запись. Байты файла те же, что у прежней прямой записи.
"""
from __future__ import annotations

import contextlib
import json
import logging
import os
import threading
from pathlib import Path
from typing import Callable, Union

logger = logging.getLogger(__name__)

PathLike = Union[str, Path]


#: Черновик старше этого — сирота процесса, убитого посреди записи (SIGKILL,
#: OOM, жёсткий лимит): живая запись черновика длится секунды.
STALE_TMP_S = 600


def _tmp_path(path: Path) -> Path:
    return path.with_name(
        f"{path.stem}.{os.getpid()}.{threading.get_ident()}.tmp{path.suffix}")


def _sweep_stale_tmp(path: Path) -> None:
    """Снять черновики этой цели, брошенные убитым процессом (red-team 08.12).

    `except BaseException` в `atomic_write` не исполняется при SIGKILL, и
    `*.tmp*` копились бы в папке листа. Свежие не трогаем — это может быть
    черновик соседнего потока, пишущего ту же цель прямо сейчас.
    """
    import time

    now = time.time()
    for tmp in path.parent.glob(f"{glob_escape(path.stem)}.*.tmp{path.suffix}"):
        try:
            if now - tmp.stat().st_mtime > STALE_TMP_S:
                tmp.unlink()
                logger.info("stale draft removed: %s", tmp,
                            extra={"event": "stale_tmp_removed"})
        except FileNotFoundError:
            continue
        except OSError as exc:
            logger.warning("stale draft %s not removed: %s", tmp, exc,
                           extra={"event": "stale_tmp_left"})


def glob_escape(text: str) -> str:
    import glob

    return glob.escape(text)


def check_generation(path: Path) -> None:
    """Номер поколения задачи всё ещё равен номеру листа — иначе отказ."""
    from worker.utils import generation_guard

    bound = generation_guard.current()
    if bound is None:
        return
    uid, expected = bound
    from app.db.session import SessionLocal

    db = SessionLocal()
    try:
        found, actual = generation_guard.read_generation(db, uid)
    finally:
        db.close()
    if found and actual != expected:
        logger.warning(
            "stale task file rejected: uid=%s file=%s task_generation=%s "
            "sheet_generation=%s", uid, path.name, expected, actual,
            extra={"uid": uid, "event": "stale_generation_file",
                   "task_generation": expected, "sheet_generation": actual})
        raise generation_guard.StaleGenerationError(uid, expected, actual)


def atomic_write(path: PathLike, writer: Callable[[Path], None]) -> Path:
    """`writer(tmp)` пишет черновик; затем сверка поколения и `os.replace`."""
    path = Path(path)
    tmp = _tmp_path(path)
    _sweep_stale_tmp(path)
    try:
        writer(tmp)
        check_generation(path)
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(FileNotFoundError):
            tmp.unlink()
        raise
    return path


def write_json(path: PathLike, obj, *, encoding=None, **dump_kw) -> Path:
    """`json.dump(obj, f, **dump_kw)` в `open(path, "w", encoding=...)`."""
    def _w(tmp: Path) -> None:
        with open(tmp, "w", encoding=encoding) as f:
            json.dump(obj, f, **dump_kw)
    return atomic_write(path, _w)


def write_text(path: PathLike, text: str, *, encoding=None) -> Path:
    return atomic_write(path, lambda tmp: tmp.write_text(text, encoding=encoding))


def imwrite(path: PathLike, image, params=None) -> Path:
    """`cv2.imwrite` атомарно. Отказ кодека (`False`) — `OSError`, не молчание."""
    import cv2

    def _w(tmp: Path) -> None:
        ok = (cv2.imwrite(str(tmp), image) if params is None
              else cv2.imwrite(str(tmp), image, params))
        if not ok:
            raise OSError(f"cv2.imwrite не записал {Path(path).name}")
    return atomic_write(path, _w)


def imwrite_optional(path: PathLike, image, params=None):
    """Необязательная картинка (визуализация): отказ записи — warning, не отказ этапа.

    До атомарной записи `cv2.imwrite` визуализаций возвращал `False` молча и
    стадию не ронял; так и остаётся. Отказ сторожа поколения
    (`StaleGenerationError`, не `OSError`) по-прежнему наружу.
    -> путь или None.
    """
    try:
        return imwrite(path, image, params)
    except OSError as exc:
        logger.warning("optional image %s not written: %s", Path(path).name, exc,
                       extra={"event": "optional_image_failed"})
        return None
