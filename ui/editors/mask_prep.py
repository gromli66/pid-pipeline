"""
Подготовка картинок редакторов масок («Трубы», «Перекрёстки») без виджетов.

Пункт 48 плана работ: тяжёлая numpy/QImage-работа уходит в поток загрузчика,
в GUI-потоке остаются только `QPixmap.fromImage` и сцена. Здесь — только то,
что разрешено вне GUI-потока: `QImage`, `QPainter` по `QImage`, numpy, cv2.
Ни `QPixmap`, ни `QGraphics*` сюда не попадают.

⛔ Картинка, собранная поверх буфера numpy, отдаётся ТОЛЬКО копией
(`QImage(...).copy()`): без копии `QImage` держит указатель на массив,
который сборщик мусора рабочего потока освобождает, пока GUI ещё рисует —
класс крашей `0xC0000005` (П29, 20.10; RT16-М29).

Все функции побайтно повторяют прежние расчёты редакторов (тесты
`tests/ui/test_mask_tabs_off_gui.py`).
"""

from __future__ import annotations

import json
import logging

import numpy as np
from PySide6.QtCore import Qt
from PySide6.QtGui import QColor, QImage, QPainter, QPainterPath, QPen

logger = logging.getLogger(__name__)

#: ключ, под которым загрузчик кладёт подготовленные данные в словарь артефактов
PREPARED_KEY = "__prepared__"


def qimage_to_bgra(qimg: QImage) -> np.ndarray:
    """QImage → numpy (H, W, 4) BGRA, своя копия буфера."""
    qimg = qimg.convertToFormat(QImage.Format.Format_ARGB32)
    w, h = qimg.width(), qimg.height()
    ptr = qimg.bits()
    return np.frombuffer(ptr, dtype=np.uint8).reshape((h, w, 4)).copy()


def bgra_to_qimage(arr: np.ndarray) -> QImage:
    """numpy (H, W, 4) BGRA → QImage ARGB32 со СВОИМ буфером (`.copy()`)."""
    h, w = arr.shape[:2]
    return QImage(arr.data, w, h, w * 4, QImage.Format.Format_ARGB32).copy()


def white_ge128(arr: np.ndarray) -> np.ndarray:
    """`arr[..., :3].mean(axis=2) >= 128` без float64: `B+G+R >= 384` в uint16.

    Равенство точное: среднее трёх целых = s/3, а s/3 >= 128 ⇔ s >= 384
    (проверено перебором всех 256³ сочетаний в тесте).
    """
    s = arr[:, :, 0].astype(np.uint16)
    s += arr[:, :, 1]
    s += arr[:, :, 2]
    return s >= 384


def mask_to_rgba(mask_qimage: QImage, b: int, g: int, r: int) -> QImage:
    """Бинарная маска → ARGB32: белый → (b, g, r, 255), чёрный → прозрачный."""
    arr = qimage_to_bgra(mask_qimage)
    white = white_ge128(arr)
    del arr
    h, w = white.shape
    result = np.zeros((h, w, 4), dtype=np.uint8)
    result[white] = (b, g, r, 255)
    return bgra_to_qimage(result)


def gray_f32(original: QImage) -> np.ndarray:
    """Серый float32 листа — ровно та же формула, что у `_make_grayscale_darkened`."""
    arr = qimage_to_bgra(original)
    return (
        0.114 * arr[:, :, 0].astype(np.float32)
        + 0.587 * arr[:, :, 1].astype(np.float32)
        + 0.299 * arr[:, :, 2].astype(np.float32)
    )


def darken_gray8(gray: np.ndarray, brightness: float) -> np.ndarray:
    """Затемнённый серый uint8 (H, W) из кэша `gray_f32`."""
    return (gray * brightness).clip(0, 255).astype(np.uint8)


def gray8_to_qimage(g8: np.ndarray) -> QImage:
    """uint8 (H, W) → QImage `Format_Grayscale8` со своим буфером.

    Отрисовка = прежней ARGB32 (g, g, g, 255): `convertToFormat(ARGB32)` даёт
    те же байты (тест), а памяти подложке нужно вчетверо меньше.
    """
    g8 = np.ascontiguousarray(g8)
    h, w = g8.shape
    return QImage(g8.data, w, h, w, QImage.Format.Format_Grayscale8).copy()


def gray8_to_bgra(g8: np.ndarray) -> np.ndarray:
    """uint8 (H, W) → BGRA (g, g, g, 255) — прежний формат подложки."""
    h, w = g8.shape
    result = np.empty((h, w, 4), dtype=np.uint8)
    result[:, :, 0] = g8
    result[:, :, 1] = g8
    result[:, :, 2] = g8
    result[:, :, 3] = 255
    return result


def stop_point(should_stop, what: str) -> None:
    """Точка остановки подготовки листа (red-team п. 48).

    Подготовка A0 идёт секунды; вкладку за это время могли закрыть. Тогда
    дальше считать незачем, а выход клиента ждёт поток не дольше
    `thread_lifetime.EXIT_WAIT_MS` — поэтому между шагами проверяем.
    """
    if should_stop is not None and should_stop():
        from ui.services.thread_lifetime import Stopped
        raise Stopped(f"подготовка листа прервана перед шагом «{what}» — вкладки больше нет")


def save_png(img: QImage, path) -> None:
    """Записать PNG или поднять OSError (пункт 48).

    `QImage.save` об отказе (нет места, нет прав, путь — каталог) говорит
    только `False`. Его глотали: вкладка грузила на сервер то, что лежало
    под тем же именем с ПРОШЛОГО сохранения, и ставила «сохранено».
    """
    if not img.save(str(path)):
        raise OSError(f"PNG не записан: {path} ({img.width()}×{img.height()})")


def read_coco(path: str) -> dict | None:
    """COCO JSON или None (битый/нечитаемый файл — как прежний `_load_coco`)."""
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        data.get("annotations", [])  # не-словарь → тот же отказ, что раньше
        return data
    except Exception as exc:  # noqa: BLE001 — прежняя политика: рамки не рисуем
        logger.warning("COCO %s не прочитан, рамки узлов не рисуются: %s", path, exc)
        return None


def render_bbox_frames(img_w: int, img_h: int, annotations: list) -> QImage:
    """Рамки узлов COCO (полигон, иначе bbox) красным контуром на прозрачном.

    Только `QImage` + `QPainter` — допустимо вне GUI-потока.
    """
    frames = QImage(img_w, img_h, QImage.Format.Format_ARGB32)
    frames.fill(QColor(0, 0, 0, 0))
    if not annotations:
        return frames

    painter = QPainter(frames)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, False)
    pen = QPen(QColor(255, 0, 0, 255))
    pen.setWidth(2)
    pen.setJoinStyle(Qt.PenJoinStyle.MiterJoin)
    painter.setPen(pen)
    painter.setBrush(Qt.BrushStyle.NoBrush)

    for ann in annotations:
        drawn = False
        # Рисуем только список полигонов [[x,y,...]]; RLE-словарь и прочее -> bbox.
        seg = ann.get("segmentation")
        if isinstance(seg, list):
            for poly_coords in seg:
                if isinstance(poly_coords, (list, tuple)) and len(poly_coords) >= 6:
                    path = QPainterPath()
                    path.moveTo(poly_coords[0], poly_coords[1])
                    for i in range(2, len(poly_coords) - 1, 2):
                        path.lineTo(poly_coords[i], poly_coords[i + 1])
                    path.closeSubpath()
                    painter.drawPath(path)
                    drawn = True
        if not drawn and "bbox" in ann and ann["bbox"]:
            x, y, w, h = ann["bbox"]
            painter.drawRect(round(x), round(y), round(w), round(h))

    painter.end()
    return frames
