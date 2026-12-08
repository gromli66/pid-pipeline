"""Отметка «Проверен полностью» слоя листа (Ф1-Д.3 плана работ).

Галочка в тулбаре вкладки рядом с «Подтвердить». Это НАМЕРЕНИЕ оператора:
на сервер оно уходит после того, как дверь «Подтвердить» прошла
(`commit`) — флаг можно поставить только у подтверждённого слоя. Открыли вкладку
повторно — галочка показывает флаг с сервера (`load`).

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
        self.setToolTip(
            f"Отметьте, если {_LAYER_TEXT.get(layer, layer)}.\n"
            "Отметка сохраняется при «Подтвердить». Такой лист идёт в эталон\n"
            "для проверки и обучения; откат этапа отметку снимает.")

    def load(self, api_client, uid: str) -> None:
        """Показать флаг с сервера. Сервер старый/недоступен — галочка как была."""
        from ui.services.api_client import APIError
        getter = getattr(api_client, "get_verified", None)
        if getter is None:      # клиент без метода (подделка в тестах UI)
            return
        try:
            reply = getter(uid)
        except APIError as exc:
            logger.warning("verified %s: флаг слоя %s не прочитан: %s", uid, self.layer, exc)
            return
        if not isinstance(reply, dict):
            return
        self._server = (reply.get("verified") or {}).get(self.layer) is True
        self.setChecked(self._server)

    def commit(self, api_client, uid: str) -> Optional[str]:
        """После прошедшей двери «Подтвердить»: отправить отметку, если она
        отличается от серверной. Вернуть строку для статусбара или None."""
        from ui.services.api_client import APIError
        want = self.isChecked()
        if want == bool(self._server):
            return None
        try:
            api_client.set_verified(uid, self.layer, want)
        except APIError as exc:
            logger.warning("verified %s: отметка слоя %s не сохранена: %s",
                           uid, self.layer, exc)
            return f"⚠️ Отметка «проверен полностью» не сохранена: {exc.message}"
        self._server = want
        return ("✅ Отмечено: проверен полностью" if want
                else "Отметка «проверен полностью» снята")
