"""graph_store.py — ЕДИНСТВЕННАЯ точка записи `graph_validated.json`.

Зачем (починка ревью п. 23, 07.12). Граф пишут трое: вкладки через
`POST /validation/{uid}/graph/save` (вкладка «Привязка подписей» льёт его
ЦЕЛИКОМ, в том числе автосохранением), `POST /ocr/{uid}/binding/apply` и
слияние OCR в конце воркерного таска. Без ревизии и замка выигрывал
последний: вкладка, открытая с прогоном OCR №1, молча затирала прогон №2,
влитый воркером, пока она была открыта.

Правила:

* **Ревизия** — целое число в самом графе (`graph["graph_revision"]`).
  Лежит в том же файле, что и содержимое, поэтому клиент получает её вместе
  с графом одним скачиванием — без второго запроса и без гонки «скачал
  граф, потом спросил ревизию». Файл без поля — ревизия 0 (всё, что записано
  до точки). Каждая запись через точку поднимает ревизию на 1.
* **Условная запись** (`base_revision`, у HTTP — заголовок `If-Match`):
  ревизия на диске не равна базовой -> `RevisionConflict` (у HTTP — 409),
  файл не трогается. Без базовой ревизии запись безусловная — так пишут
  клиенты, которые ещё не передают ревизию (см. отчёт); замок и подъём
  ревизии действуют и для них.
* **Замок** — файловый (`<граф>.lock`, `flock` / `msvcrt.locking`): API и
  воркер — разные процессы (и контейнеры на одном томе), `asyncio.Lock`
  их не разводит. Под замком — весь цикл «прочитать — сверить — записать».
* **Атомарность** — черновик с PID и id потока + `os.replace`.

Модуль синхронный (воркер зовёт напрямую, API — через `asyncio.to_thread`).
"""
from __future__ import annotations

import contextlib
import json
import logging
import os
import threading
import time
from pathlib import Path
from typing import Callable, Optional, Union

# Чтение ревизии — общее с клиентом (вкладка шлёт её в `If-Match`).
from modules.graph.core.graph_revision import (  # noqa: F401
    REVISION_KEY, STRUCT_REVISION_KEY, TEXT_LAYER_KEYS, revision_of,
    struct_revision_of,
)

logger = logging.getLogger(__name__)

PathLike = Union[str, Path]


#: Сколько ждать замок. Запись графа — доли секунды; дольше держит только
#: зависший процесс, и тогда честный отказ лучше вечного ожидания.
LOCK_TIMEOUT_S = 30.0
_LOCK_POLL_S = 0.05


class RevisionConflict(RuntimeError):
    """Граф на диске изменился после того, как писатель его прочитал."""

    def __init__(self, current: int, expected: int):
        self.current = current
        self.expected = expected
        super().__init__(
            f"ревизия графа на сервере {current}, запись основана на {expected}")


class GraphLockTimeout(RuntimeError):
    """Замок графа не взят за `LOCK_TIMEOUT_S`."""


# ───────────────────────────── ревизия ─────────────────────────────

def parse_if_match(value: Optional[str]) -> Optional[int]:
    """`If-Match` -> базовая ревизия. `"5"`, `5`, `W/"5"`; пусто/`*` -> None.

    Нечисловое значение — `ValueError`: молча записать безусловно значило бы
    отключить защиту опечаткой клиента.
    """
    if value is None:
        return None
    v = value.strip()
    if not v or v == "*":
        return None
    if v.startswith("W/"):
        v = v[2:]
    v = v.strip().strip('"')
    return int(v)


# ───────────────────────────── замок ─────────────────────────────

def _lock_path(path: Path) -> Path:
    return path.with_name(path.name + ".lock")


def _counter_path(path: Path) -> Path:
    """Последняя выданная ревизия — переживает удаление графа (откат).

    Без неё граф, удалённый откатом и записанный заново, начинал бы снова с
    ревизии 1, и вкладка, когда-то открытая на ревизии 1 старого графа,
    совпала бы с новым и молча его затёрла (ABA).
    """
    return path.with_name(path.name + ".rev")


def _last_issued(path: Path) -> int:
    try:
        return int(_counter_path(path).read_text(encoding="ascii").strip() or 0)
    except FileNotFoundError:
        return 0
    except (OSError, ValueError) as exc:
        logger.warning("graph_store: счётчик ревизий %s не читается (%s)",
                       _counter_path(path), exc)
        return 0


def _next_revision(path: Path, current: int) -> int:
    rev = max(current, _last_issued(path)) + 1
    tmp = _tmp_path(_counter_path(path))
    tmp.write_text(str(rev), encoding="ascii")
    os.replace(tmp, _counter_path(path))
    return rev


if os.name == "nt":  # pragma: no cover — Windows-ветка, на CI Linux
    import msvcrt

    def _try_lock(fd: int) -> bool:
        try:
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            return True
        except OSError:
            return False

    def _unlock(fd: int) -> None:
        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
else:
    import fcntl

    def _try_lock(fd: int) -> bool:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except BlockingIOError:
            return False

    def _unlock(fd: int) -> None:
        fcntl.flock(fd, fcntl.LOCK_UN)


@contextlib.contextmanager
def graph_lock(path: PathLike, timeout: float = None):
    """Эксклюзивный замок графа между процессами и потоками."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    limit = LOCK_TIMEOUT_S if timeout is None else timeout
    fd = os.open(str(_lock_path(path)), os.O_RDWR | os.O_CREAT, 0o644)
    try:
        deadline = time.monotonic() + limit
        while not _try_lock(fd):
            if time.monotonic() >= deadline:
                raise GraphLockTimeout(
                    f"замок графа {path} не освободился за {limit:.0f} с")
            time.sleep(_LOCK_POLL_S)
        try:
            yield
        finally:
            _unlock(fd)
    finally:
        os.close(fd)


# ───────────────────────────── чтение/запись ─────────────────────────────

def read_graph(path: PathLike) -> Optional[dict]:
    """Граф с диска или None, если файла нет. Битый JSON — `ValueError`."""
    path = Path(path)
    if not path.exists():
        return None
    with open(path, encoding="utf-8") as f:
        graph = json.load(f)
    if not isinstance(graph, dict):
        raise ValueError(f"граф {path} — не JSON-объект")
    return graph


def _tmp_path(path: Path) -> Path:
    """Черновик рядом с целью: свой у каждого процесса и потока."""
    return path.with_name(
        f"{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")


def _atomic_dump(path: Path, graph: dict) -> None:
    tmp = _tmp_path(path)
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(graph, f, ensure_ascii=False, indent=2)
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(FileNotFoundError):
            tmp.unlink()
        raise


def _current_revision(path: Path) -> int:
    """Ревизия графа на диске; нет файла -> 0. Битый файл -> 0 с логом:
    затереть нечитаемый файл новой записью законно (иначе лист заперт
    навсегда), но молча это делать нельзя."""
    try:
        return revision_of(read_graph(path))
    except (OSError, ValueError) as exc:
        logger.warning("graph_store: граф %s не читается (%s) — ревизия 0",
                       path, exc)
        return 0


def _drop_bindings_to_missing(graph: dict) -> None:
    """Привязки к узлам/рёбрам, которых нет в структуре графа, — долой.

    Графовая вкладка, удалив узел или ребро, снимает и привязки к ним; при
    `keep_text_layer` привязки берутся с диска, и без этой чистки остались бы
    висеть на несуществующем узле (так же, как `GraphDataModel.remove_node`).
    """
    bindings = graph.get("bindings")
    if not isinstance(bindings, list):
        return
    nodes = {str(n.get("id")) for n in graph.get("nodes") or []
             if isinstance(n, dict)}
    edges = set()
    for e in graph.get("links") or graph.get("edges") or []:
        if isinstance(e, dict) and "source" in e and "target" in e:
            edges.add(frozenset((str(e["source"]), str(e["target"]))))

    def _alive(b) -> bool:
        if not isinstance(b, dict):
            return True
        if b.get("node_id"):
            return str(b["node_id"]) in nodes
        ek = b.get("edge_key")
        if ek and "|" in str(ek):
            return frozenset(str(ek).split("|", 1)) in edges
        return True

    graph["bindings"] = [b for b in bindings if _alive(b)]


def write_graph(path: PathLike, graph: dict, *,
                base_revision: Optional[int] = None,
                keep_text_layer: bool = False) -> int:
    """Записать граф целиком. -> новая ревизия.

    `base_revision` — ревизия, от которой писатель строил `graph`. Не совпала
    с диском -> `RevisionConflict`, файл не тронут. Файла нет -> пишем при
    любой базе: затирать на этом пути нечего. (Ужесточить «нет файла, а база
    > 0 -> 409» нельзя: вкладка без сохранённого графа открывается на
    `graph.json`, у которого своя ревизия — слияние OCR, идущего параллельно
    сборке, пишет и в него; такая вкладка не сохранилась бы никогда. Откат,
    удаливший граф, отсекает гейт статуса `/graph/save`, а ревизия после
    удаления не начинается заново — см. `_counter_path`.)

    `keep_text_layer` — писатель текстовый слой не правит (графовые вкладки
    «Контуры» и простой редактор): `base_revision` сверяется с ревизией
    СТРУКТУРЫ, а `text_blocks`/`bindings`/заголовок привязки берутся с диска.
    Слияние OCR под открытой вкладкой тогда не даёт 409 и не затирается.
    """
    if not isinstance(graph, dict):
        raise ValueError("граф — не JSON-объект")
    path = Path(path)
    with graph_lock(path):
        exists = path.exists()
        on_disk = None
        if exists and keep_text_layer:
            on_disk = read_graph(path)     # битый файл — наружу: слой не взять
        current = _current_revision(path) if exists else 0
        if on_disk is not None:
            struct = struct_revision_of(on_disk)
            if base_revision is not None and base_revision != struct:
                raise RevisionConflict(struct, base_revision)
            for key in TEXT_LAYER_KEYS:
                if key in on_disk:
                    graph[key] = on_disk[key]
                else:
                    graph.pop(key, None)
            _drop_bindings_to_missing(graph)
        elif exists and base_revision is not None and base_revision != current:
            raise RevisionConflict(current, base_revision)
        # Выше базы писателя: вкладка, открытая на `graph.json` (свой счётчик:
        # в него вливается OCR, пока `graph_validated` нет), иначе получила бы
        # ту же ревизию, что и вторая такая вкладка, и та молча затёрла бы
        # первую (red-team F1 проверки 07.12).
        new_rev = _next_revision(path, max(current, base_revision or 0))
        graph[REVISION_KEY] = new_rev
        graph[STRUCT_REVISION_KEY] = new_rev
        _atomic_dump(path, graph)
    return new_rev


def update_graph(path: PathLike,
                 mutate: Callable[[dict], bool]) -> Optional[int]:
    """Прочитать — изменить — записать под одним замком.

    `mutate(graph)` правит граф на месте и возвращает True, если есть что
    записать (False — no-op, файл и ревизия не трогаются). -> новая ревизия
    или None (нет файла / no-op). Нечитаемый граф — `ValueError`/`OSError`
    наружу: изменять его вслепую нельзя.
    """
    path = Path(path)
    with graph_lock(path):
        graph = read_graph(path)
        if graph is None:
            return None
        current = revision_of(graph)
        # Правка текстового слоя структуру не меняет: её номер остаётся тем,
        # что был до записи (у старого файла без поля — его ревизия).
        struct = struct_revision_of(graph)
        if not mutate(graph):
            return None
        graph[STRUCT_REVISION_KEY] = struct
        new_rev = _next_revision(path, current)
        graph[REVISION_KEY] = new_rev
        _atomic_dump(path, graph)
    return new_rev
