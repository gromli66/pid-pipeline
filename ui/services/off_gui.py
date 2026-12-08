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

from PySide6.QtCore import QCoreApplication, QEventLoop, QObject, QThread, Qt, Signal, Slot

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


class OffGuiFetch(QObject):
    """Запрос вне GUI-потока, НЕ дожидаясь его: окно живёт, ввод не копится.

    Механизм — тот же, что у фонового опроса статусов (п. 42,
    `StatusProvider._poll` / `_poll_worker`), вынесенный, чтобы его не
    переписывать на каждом месте:

    * сеть — в daemon-нити, результат — в GUI-поток сигналом через очередь Qt;
    * в полёте не больше ОДНОГО запроса: `start()` при живой нити отвечает
      `False` и ничего не запускает — повторные клики не плодят загрузки;
    * закрытие (снос владельца или выход клиента) и испускание ответа идут
      ПОД ОДНИМ замком: после закрытия нить объекта Qt не трогает вовсе
      (red-team п. 42). Нить не ждём — она может стоять в сетевом вызове
      до таймаута клиента, а daemon и только читает.

    `finished(result, error)` приходит в GUI-потоке: при успехе
    ``error is None``, при отказе ``result is None`` и ``error`` — исключение
    как есть (решать, `APIError` это или что-то хуже, — получателю).

    ⛔ В `fn` — только то, что разрешено вне GUI-потока (см. шапку модуля).
    """

    finished = Signal(object, object)  # result, error (Exception | None)

    # Мост нить → GUI-поток (очередь Qt).
    _done = Signal(object, object)

    def __init__(self, fn: Callable[[], object], *, name: str,
                 parent: QObject | None = None):
        super().__init__(parent)
        self._fn = fn
        self._name = name
        self._thread: threading.Thread | None = None
        #: От `start()` до доставки ответа в GUI-поток (`_on_done`). Не по
        #: живости нити: нить уже кончилась, а ответ ещё лежит в очереди Qt —
        #: в этом окне новый запрос обогнал бы старый ответ (ревью ветки).
        self._in_flight = False
        self._closed = threading.Event()
        self._emit_lock = threading.Lock()
        closed, lock = self._closed, self._emit_lock

        def _close_on_destroy(*_):
            # Получатель без `self`: обёртка в этот момент уже наполовину снесена.
            with lock:
                closed.set()

        self.destroyed.connect(_close_on_destroy)
        app = QCoreApplication.instance()
        if app is not None:
            app.aboutToQuit.connect(self.shutdown)
        self._done.connect(self._on_done, Qt.ConnectionType.QueuedConnection)

    def busy(self) -> bool:
        """Запрос в полёте: начат и его ответ ещё не доставлен."""
        return self._in_flight

    def start(self) -> bool:
        """Запустить запрос. `False` — закрыт или прошлый ещё в полёте."""
        if self._closed.is_set():
            return False
        if self.busy():
            logger.debug("%s: прошлый запрос ещё в полёте, новый не начат", self._name)
            return False
        self._in_flight = True
        try:
            self._thread = threading.Thread(target=self._worker, name=self._name,
                                            daemon=True)
            self._thread.start()
        except BaseException:
            # Нить не стартовала (нет ресурсов, прерывание) — ответа не будет,
            # и взведённый флаг навсегда запер бы этот вид запроса.
            self._in_flight = False
            self._thread = None
            raise
        return True

    def shutdown(self) -> None:
        """Выход клиента: ответ «в полёте» не испускается."""
        if self._closed.is_set():
            return
        with self._emit_lock:
            self._closed.set()
        alive = self._thread is not None and self._thread.is_alive()
        logger.info("%s остановлен (выход клиента), запрос в полёте: %s",
                    self._name, "да" if alive else "нет")

    def wait(self, timeout: float | None = None) -> bool:
        """Дождаться конца запроса (для тестов). `True` — нити нет."""
        thread = self._thread
        if thread is None:
            return True
        thread.join(timeout)
        return not thread.is_alive()

    def _worker(self) -> None:
        closed, lock, name = self._closed, self._emit_lock, self._name
        result = error = None
        try:
            result = self._fn()
        except BaseException as exc:  # noqa: BLE001 — уходит получателю как есть
            # И `BaseException` (`SystemExit`, `KeyboardInterrupt` в нити):
            # без ответа `_in_flight` не снялся бы никогда — вид запроса
            # заперт до перезапуска клиента. Нить на этом и так кончается;
            # след с трассой оставляет получатель (отказ вне `APIError`).
            error = exc
        with lock:
            if closed.is_set():
                logger.debug("%s: закрыт, пока шёл запрос — ответ отброшен", name)
            else:
                try:
                    self._done.emit(result, error)
                except RuntimeError as exc:
                    # Не должно случаться: снос закрывает под этим же замком
                    # раньше, чем объект Qt исчезнет. Вторая линия — громко.
                    logger.warning("%s: результат некуда отдать (%s)", name, exc)

    @Slot(object, object)
    def _on_done(self, result, error) -> None:
        self._in_flight = False
        if self._closed.is_set():
            return
        self.finished.emit(result, error)
