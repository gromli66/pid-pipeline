"""Отметка «Проверен полностью» слоя листа (Ф1-Д.3 плана работ).

Галочка в тулбаре вкладки рядом с «Подтвердить». Это НАМЕРЕНИЕ оператора:
на сервер оно уходит после того, как дверь «Подтвердить» прошла
(`commit`) — флаг можно поставить только у подтверждённого слоя. Открыли вкладку
повторно — галочка показывает флаг с сервера (`load`).

Сеть — не в GUI-потоке (red-team 08.12): чтение — `OffGuiFetch` (вкладка
открывается сразу, флаг доезжает сигналом; пока оператор сам не тронул галочку),
запись — `run_off_gui` (окно перерисовывается, контракт синхронный). Любой отказ
клиента — `APIError`, не-JSON, обрыв — строка в лог/статусбар, не исключение.

Без флага лист в эталон не идёт: частично проверенный лист даёт ложные «нет связи».
"""

import logging
from typing import Optional

from PySide6.QtWidgets import QCheckBox

logger = logging.getLogger(__name__)

_LAYER_TEXT = {
    "detection": "элементы (рамки) проверены все до одного",
    "graph": "схема проверена целиком: все узлы, трубы и перекрёстки",
    "binding": "все подписи проверены и привязаны",
}


class VerifiedCheck(QCheckBox):
    """Галочка слоя `detection | graph | binding`."""

    def __init__(self, layer: str, parent=None):
        super().__init__("Проверен полностью", parent)
        self.layer = layer
        self._server: Optional[bool] = None
        self._touched = False
        self._fetch = None
        self.clicked.connect(self._on_clicked)
        self.setToolTip(
            f"Отметьте, если {_LAYER_TEXT.get(layer, layer)}.\n"
            "Отметка сохраняется при «Подтвердить». Такой лист идёт в эталон\n"
            "для проверки и обучения; откат этапа отметку снимает.")

    def _on_clicked(self, _checked=False) -> None:
        self._touched = True

    def load(self, api_client, uid: str) -> None:
        """Запросить флаг с сервера вне GUI-потока. Сервер старый, недоступен,
        ответ не JSON — галочка остаётся как была."""
        getter = getattr(api_client, "get_verified", None)
        if getter is None:      # клиент без метода (подделка в тестах UI)
            return
        from ui.services.off_gui import OffGuiFetch
        if self._fetch is None:
            self._fetch = OffGuiFetch(lambda: getter(uid), name=f"verified-{self.layer}",
                                      parent=self)
            self._fetch.finished.connect(self._on_loaded)
        self._fetch.start()

    def _on_loaded(self, reply, error) -> None:
        if error is not None:
            logger.warning("verified: флаг слоя %s не прочитан: %r", self.layer, error)
            return
        if not isinstance(reply, dict) or not isinstance(reply.get("verified"), dict):
            logger.warning("verified: флаг слоя %s — ответ не тот: %r", self.layer, reply)
            return
        self._server = reply["verified"].get(self.layer) is True
        if not self._touched:
            self.setChecked(self._server)

    def commit(self, api_client, uid: str) -> Optional[str]:
        """После прошедшей двери «Подтвердить»: отправить отметку, если она
        отличается от серверной. Вернуть строку для статусбара или None."""
        want = self.isChecked()
        if want == bool(self._server):
            return None
        setter = getattr(api_client, "set_verified", None)
        if setter is None:
            return None
        from ui.services.off_gui import run_off_gui
        try:
            run_off_gui(lambda: setter(uid, self.layer, want), name=f"verified-set-{self.layer}")
        except Exception as exc:  # noqa: BLE001 — отказ сети/сервера/формата: статусбар, не падение
            logger.warning("verified %s: отметка слоя %s не сохранена: %r",
                           uid, self.layer, exc, exc_info=True)
            return f"⚠️ Отметка «проверен полностью» не сохранена: {getattr(exc, 'message', exc)}"
        self._server = want
        self._touched = False
        return ("✅ Отмечено: проверен полностью" if want
                else "Отметка «проверен полностью» снята")
