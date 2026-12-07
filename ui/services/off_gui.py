"""Тяжёлая работа сохранения — в рабочем потоке, окно не замерзает (пункт 48).

Сохранение вкладок «Трубы» / «Перекрёстки» (ручное и автосейв) кодировало
PNG листа и грузило его на сервер прямо в GUI-потоке: на A0 — секунды
кодирования плюс сеть, и всё это время окно не перерисовывалось.

`run_off_gui(fn)` исполняет `fn()` в рабочем потоке, а GUI-поток ждёт его
во ВЛОЖЕННОМ цикле событий БЕЗ ввода оператора
(`QEventLoop.ExcludeUserInputEvents`):

* окно перерисовывается, таймеры и сигналы других потоков доставляются;
* оператор в это время ничего не правит и не закрывает — ввод копится и
  доезжает после сохранения, поэтому маска, которую кодирует рабочий поток,
  не меняется под ним, а контракт «сохранение вернуло True/False» остаётся
  синхронным (автосейв, «Подтвердить», вопрос при закрытии от него зависят);
* исключение `fn` поднимается в вызывающем потоке как есть.

Повторный вход (тик автосейва, пока идёт ручное сохранение — таймер не ввод)
вкладки отсекают сами: см. `_saving` у `PipeTab` / `JunctionTab`.

⛔ В `fn` — только то, что разрешено вне GUI-потока: numpy, `QImage`
(в том числе `save`), файлы, HTTP. Ни виджетов, ни `QPixmap`, ни сцены.
"""

from __future__ import annotations

import logging
import threading
from typing import Callable, TypeVar

from PySide6.QtCore import QCoreApplication, QEventLoop, QObject, QThread, Qt, Signal

logger = logging.getLogger(__name__)

T = TypeVar("T")


class _Relay(QObject):
    """Живёт в GUI-потоке: сигнал из рабочего потока приходит очередью."""

    done = Signal()


def run_off_gui(fn: Callable[[], T], *, name: str) -> T:
    """Выполнить ``fn()`` в рабочем потоке и дождаться, не замораживая окно."""
    app = QCoreApplication.instance()
    if app is None or QThread.currentThread() is not app.thread():
        # Нет цикла событий (юнит-тест без приложения) или мы уже не в GUI —
        # ждать в цикле нечем и незачем.
        return fn()

    box: dict = {}
    finished = threading.Event()
    relay = _Relay()
    loop = QEventLoop()
    relay.done.connect(loop.quit, Qt.ConnectionType.QueuedConnection)

    def target() -> None:
        try:
            box["result"] = fn()
        except BaseException as exc:  # noqa: BLE001 — уходит вызывающему как есть
            box["exc"] = exc
        finally:
            finished.set()
            relay.done.emit()

    worker = threading.Thread(target=target, name=f"off-gui: {name}", daemon=True)
    worker.start()
    if not finished.is_set():
        loop.exec(QEventLoop.ProcessEventsFlag.ExcludeUserInputEvents)
    worker.join()
    if "exc" in box:
        logger.debug("run_off_gui %s: исключение уходит вызывающему: %r", name, box["exc"])
        raise box["exc"]
    return box.get("result")
