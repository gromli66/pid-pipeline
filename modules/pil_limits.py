"""Лимит PIL на число пикселей снят для всего процесса (п. 51 плана работ).

PIL по умолчанию считает картинку больше ~179 Мп (2 × MAX_IMAGE_PIXELS)
«бомбой» и бросает DecompressionBombError уже на `Image.open`. Листы A0 и PDF,
отрендеренные с PDF_MAX_SIDE=16000 (до ~181 Мп), — легальный вход конвейера:
без снятия лимита падают граф (`load_binary_mask`, `builder.py`), загрузка в API
(«Invalid image») и размеры в storage. Раньше лимит снимался только в
`modules/ocr/utils.py`, и действовал лишь в процессах, где тот импортирован.

Модуль импортируется из `modules/__init__.py`, `app/__init__.py` и
`worker/__init__.py` — т.е. в любом процессе API, воркера и клиента, который
трогает пакеты проекта, независимо от порядка импортов.
"""
from PIL import Image


def lift_pil_pixel_limit() -> None:
    """Снять проверку PIL на «бомбу распаковки» (идемпотентно)."""
    Image.MAX_IMAGE_PIXELS = None


lift_pil_pixel_limit()
