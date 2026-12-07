"""
Status Provider — получение обновлений статуса диаграмм.

MVP: HTTP Polling каждые 2 секунды.

Запросы опроса идут в фоновой нити (п. 42 плана работ): раньше `get_status` +
`get_stages` звались синхронно в GUI-потоке, и стоп сервера или обрыв сети
(timeout 60 с × повтор) морозил окно оператора. Нить только ходит в сеть;
вся логика (кэш статусов, сигналы, снятие слежения) осталась в GUI-потоке и
идёт в прежнем порядке.
"""

import itertools
import logging
import threading
from typing import Optional, Set

from PySide6.QtCore import QCoreApplication, QObject, Qt, Signal, QTimer, Slot

from ui.services.api_client import APIClient, DiagramStatusInfo, DiagramStatus, APIError

logger = logging.getLogger(__name__)


class StatusProvider(QObject):
    """
    Провайдер обновлений статуса диаграмм через polling.

    Signals:
        status_updated(uid, status_info): Статус диаграммы изменился
        error_occurred(uid, message): Ошибка при опросе
    """

    status_updated = Signal(str, object)  # uid, DiagramStatusInfo
    stages_updated = Signal(str, object)  # uid, list[stage dict] — для прогресса/ETA
    error_occurred = Signal(str, str)     # uid, error_message

    # Внутренний мост нить опроса → GUI-поток (очередь Qt, порядок FIFO):
    # epoch, uid, status_info | None, stages | None, error_message | None.
    _poll_result = Signal(int, str, object, object, object)

    # Статусы, после которых polling останавливается.
    # Это статусы, требующие действия пользователя или финальные.
    #
    # НЕ финальные (после них автозапуск следующего этапа):
    #   SEGMENTING → auto skeletonize → SKELETONIZED
    #   VALIDATED_MASKS → auto skeletonize_simple → detect_junctions → DETECTED_JUNCTIONS
    #   VALIDATED_GRAPH → auto task_generate_fxml → COMPLETED
    _FINAL_STATUSES = frozenset({
        DiagramStatus.DETECTED,
        DiagramStatus.VALIDATED_BBOX,
        DiagramStatus.SKELETONIZED,
        DiagramStatus.DETECTED_JUNCTIONS,
        DiagramStatus.BUILT,
        DiagramStatus.VALIDATED_GRAPH,      # ждёт оператора (контуры)
        DiagramStatus.CONTOURS_EXTRACTED,   # SAM2 done (parallel)
        DiagramStatus.CONTOURS_VALIDATED,   # ждёт оператора (привязка)
        DiagramStatus.OCR_COMPLETED,
        DiagramStatus.OCR_BOUND,
        DiagramStatus.COMPLETED,
        DiagramStatus.ERROR,
    })

    def __init__(
        self,
        api_client: APIClient,
        poll_interval_ms: int = 2000,
        parent: Optional[QObject] = None,
    ):
        super().__init__(parent)

        self.api_client = api_client
        self.poll_interval_ms = poll_interval_ms

        self._watched_uids: Set[str] = set()
        self._last_status: dict[str, DiagramStatus] = {}

        # Эпоха слежения по uid: меняется на каждом watch, снимается на unwatch.
        # Ответ, снятый при другой эпохе, отбрасывается — иначе ответ «в полёте»
        # прошёл бы мимо unwatch, а после повторного watch (оператор только что
        # подтвердил этап) доставил бы статус ДО действия и мог снять слежение.
        self._epoch: dict[str, int] = {}
        self._epoch_counter = itertools.count(1)
        self._poll_thread: Optional[threading.Thread] = None

        # Закрытие (red-team п. 42): выход клиента или снос провайдера во
        # время опроса. Нить проверяет `_closed` и испускает ответ ПОД ОДНИМ
        # замком с тем, кто закрывает, — после закрытия она объекта Qt не
        # трогает вовсе. Раньше защитой был только перехват `RuntimeError`
        # на `emit`, то есть обращение к уже сносимому объекту из чужого потока.
        self._closed = threading.Event()
        self._emit_lock = threading.Lock()
        closed, lock = self._closed, self._emit_lock

        def _close_on_destroy(*_):
            # Получатель — питонья функция без `self`: обёртка провайдера
            # в этот момент уже наполовину снесена.
            with lock:
                closed.set()

        self.destroyed.connect(_close_on_destroy)
        app = QCoreApplication.instance()
        if app is not None:
            app.aboutToQuit.connect(self.shutdown)

        self._poll_result.connect(self._on_poll_result, Qt.QueuedConnection)

        self._timer = QTimer(self)
        self._timer.timeout.connect(self._poll)

    def watch(self, uid: str) -> None:
        """Начать отслеживание диаграммы."""
        self._watched_uids.add(uid)
        self._epoch[uid] = next(self._epoch_counter)
        # Сбросить кеш чтобы первый poll гарантированно emitил
        self._last_status.pop(uid, None)

        if not self._timer.isActive():
            self._timer.start(self.poll_interval_ms)

    def unwatch(self, uid: str) -> None:
        """Остановить отслеживание диаграммы."""
        self._watched_uids.discard(uid)
        self._last_status.pop(uid, None)
        self._epoch.pop(uid, None)

        if not self._watched_uids:
            self._timer.stop()

    def unwatch_all(self) -> None:
        """Остановить отслеживание всех диаграмм."""
        self._watched_uids.clear()
        self._last_status.clear()
        self._epoch.clear()
        self._timer.stop()

    def shutdown(self) -> None:
        """Выход клиента: опрос остановлен, ответ «в полёте» не испускается.

        Нить опроса не ждём: она может стоять в сетевом вызове до таймаута
        клиента, а выход не должен её ждать. Она daemon и ничего не пишет —
        только читает статус; после закрытия она молча уходит.
        """
        if self._closed.is_set():
            return
        self._timer.stop()
        with self._emit_lock:
            self._closed.set()
        in_flight = self._poll_thread is not None and self._poll_thread.is_alive()
        logger.info("опрос статуса остановлен (выход клиента), запрос в полёте: %s",
                    "да" if in_flight else "нет")

    def is_watching(self, uid: str) -> bool:
        return uid in self._watched_uids

    def wait_for_poll(self, timeout: Optional[float] = None) -> bool:
        """Дождаться конца текущего опроса. `True` — нити опроса нет."""
        thread = self._poll_thread
        if thread is None:
            return True
        thread.join(timeout)
        return not thread.is_alive()

    @Slot()
    def _poll(self) -> None:
        """Запустить опрос статусов отслеживаемых диаграмм в фоновой нити.

        Пока предыдущий опрос не вернулся (сервер висит), новый не начинается:
        тики таймера пропускаются, запросы не копятся.
        """
        if self._closed.is_set():
            return
        if self._poll_thread is not None and self._poll_thread.is_alive():
            logger.debug("Опрос статуса: прошлый ещё в полёте, тик пропущен")
            return
        batch = [(uid, self._epoch[uid]) for uid in list(self._watched_uids)
                 if uid in self._epoch]
        if not batch:
            return
        self._poll_thread = threading.Thread(
            target=self._poll_worker, args=(batch,),
            name="status-poll", daemon=True,
        )
        self._poll_thread.start()

    def _poll_worker(self, batch: list) -> None:
        """Фоновая нить: только сеть. Результат по uid — в GUI-поток очередью.

        Порядок прежний: по uid подряд `get_status`, затем `get_stages`; при
        отказе статуса стадии не запрашиваются.
        """
        closed, lock = self._closed, self._emit_lock
        for uid, epoch in batch:
            if closed.is_set():
                return
            # Снят/перевзведён, пока ждали предыдущий uid — не ходить зря.
            # (Чтение словаря из нити атомарно под GIL; решение всё равно
            # принимает GUI-поток в `_on_poll_result`.)
            if self._epoch.get(uid) != epoch:
                continue
            status_info = stages = error = None
            try:
                status_info = self.api_client.get_status(uid)
                # Стадии — для детерминированного прогресс-бара / окна ошибки.
                stages = self.api_client.get_stages(uid)
            except APIError as exc:
                error = exc.message
            except Exception as exc:  # noqa: BLE001 — нить не должна умирать молча
                # Раньше такое исключение вылетало из слота Qt и обрывало опрос
                # остальных uid; теперь — след с uid и сигнал ошибки читателю.
                logger.exception("Опрос статуса %s упал вне APIError", uid)
                error = f"{type(exc).__name__}: {exc}"
            with lock:
                if closed.is_set():
                    # Выход клиента / снос провайдера, пока шёл запрос.
                    logger.debug("Опрос статуса %s: провайдер закрыт, ответ "
                                 "отброшен", uid[:8])
                    return
                try:
                    self._poll_result.emit(epoch, uid, status_info, stages, error)
                except RuntimeError as exc:
                    # Не должно случаться: снос закрывает провайдер под этим
                    # же замком раньше, чем объект Qt исчезнет. Оставлено
                    # второй линией и громко — это был бы новый путь сноса.
                    logger.warning("Опрос статуса %s: результат некуда отдать (%s)",
                                   uid, exc)
                    return

    @Slot(int, str, object, object, object)
    def _on_poll_result(self, epoch: int, uid: str, status_info, stages,
                        error) -> None:
        """GUI-поток: применить ответ опроса одного uid (логика прежнего `_poll`)."""
        if uid not in self._watched_uids or self._epoch.get(uid) != epoch:
            logger.debug("Опрос статуса %s: ответ устарел (unwatch/watch), "
                         "отброшен", uid[:8])
            return

        if error is not None:
            self.error_occurred.emit(uid, error)
            return

        # Эмитим каждый опрос: ETA пересчитывается по elapsed (динамично).
        self.stages_updated.emit(uid, stages)
        busy = any((s.get("status") or "").lower() in
                   ("running", "pending") for s in (stages or []))

        last = self._last_status.get(uid)
        if last != status_info.status:
            logger.info(
                "Status %s: %s → %s",
                uid[:8], last, status_info.status.value,
            )
            self._last_status[uid] = status_info.status
            self.status_updated.emit(uid, status_info)

            # НЕ БРОСАЕМ ОПРОС, ПОКА ЕСТЬ БЕГУЩАЯ СТАДИЯ. Статус и
            # стадии — разные оси: `OCR_BOUND` числится финальным
            # («ждёт оператора»), а под ним в это время считается
            # раскладка. Первый же опрос снимал слежение, кнопка
            # «Ручной правки» оставалась заглушенной той стадией,
            # которая давно завершилась, и оператор ждал вечно
            # (замер 8d517a35: опрос в 13:16:07 -> unwatch, раскладка
            # закончилась в 13:16:13, узнать об этом было некому).
            if status_info.status in self._FINAL_STATUSES and not busy:
                self.unwatch(uid)

    def force_update(self, uid: str) -> Optional[DiagramStatusInfo]:
        """Принудительно обновить статус."""
        try:
            status_info = self.api_client.get_status(uid)
            self._last_status[uid] = status_info.status
            self.status_updated.emit(uid, status_info)
            self.stages_updated.emit(uid, self.api_client.get_stages(uid))
            return status_info
        except APIError as exc:
            self.error_occurred.emit(uid, exc.message)
            return None
