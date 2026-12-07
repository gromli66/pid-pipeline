"""
Polyline Mask Editor — редактор масок полилиниями.

Используется для валидации pipe_mask (маска труб).
Ctrl+ЛКМ: добавить точку полилинии.
2×ЛКМ / ПКМ / Enter: завершить полилинию.
Escape: отменить текущую полилинию.

Инструменты: Полилиния (рисование) / Ластик (стирание).

Оптимизации vs прототип:
- numpy vectorized mask конверсии
- Grayscale 8-bit подложка
- COCO bbox рисуются через QPainter (быстро)
"""

import json
import logging
import numpy as np
from pathlib import Path
from enum import Enum, auto

from PySide6.QtWidgets import (
    QGraphicsView, QGraphicsScene, QGraphicsPixmapItem,
    QGraphicsPathItem, QGraphicsEllipseItem, QGraphicsRectItem,
)
from PySide6.QtGui import (
    QPixmap, QImage, QPainter, QColor, QPen, QBrush,
    QPainterPath, QWheelEvent, QMouseEvent, QKeyEvent,
)
from PySide6.QtCore import Qt, QRectF, QPointF

from ui.editors.region_undo import RectPatch, TilePatch
from ui.editors.revision_deque import RevisionDeque
from ui.editors.mask_prep import (
    qimage_to_bgra, bgra_to_qimage, white_ge128, mask_to_rgba,
    gray_f32, darken_gray8, gray8_to_qimage, gray8_to_bgra,
    read_coco, render_bbox_frames, save_png, stop_point,
)

logger = logging.getLogger(__name__)

MAX_UNDO_STEPS = 50
MASK_TILE_SIZE = 512
#: Плитка куска отмены для впёка полилиний (64×64×4 = 16 КБ)
BAKE_TILE = 64


class PolylineTool(Enum):
    POLYLINE = auto()
    ERASER = auto()
    ADD_NODE = auto()


_qimage_to_numpy = qimage_to_bgra
_numpy_to_qimage = bgra_to_qimage


def _make_black_transparent_fast(mask_qimage: QImage) -> QImage:
    """
    Бинарная маска → ARGB: чёрный→прозрачный, белый→белый непрозрачный.
    Порог `mean>=128` считается как `B+G+R>=384` в uint16 (побайтно, п. 48).
    """
    return mask_to_rgba(mask_qimage, 255, 255, 255)


def _save_binary_mask_fast(mask_qimage: QImage, path: str):
    """RGBA маска → бинарный PNG (alpha > 128 → белый)."""
    arr = _qimage_to_numpy(mask_qimage)
    alpha = arr[:, :, 3]

    binary = np.zeros((arr.shape[0], arr.shape[1], 4), dtype=np.uint8)
    white = alpha > 128
    binary[white, :3] = 255
    binary[:, :, 3] = 255  # Все пиксели непрозрачные

    qimg = _numpy_to_qimage(binary)
    save_png(qimg, path)


def _make_mask_colored(mask_qimage: QImage, color: QColor) -> QImage:
    """Бинарная маска → RGBA: белый→color, чёрный→прозрачный."""
    return mask_to_rgba(mask_qimage, color.blue(), color.green(), color.red())


def _make_grayscale_darkened(original: QImage, brightness: float = 0.4) -> QImage:
    """Original → grayscale darkened, ARGB32 (g, g, g, 255).

    Редактор сам этим больше не пользуется (подложка — `Format_Grayscale8`
    из кэша серого, п. 48); функция оставлена для `tools/` и тестов.
    """
    return bgra_to_qimage(gray8_to_bgra(darken_gray8(gray_f32(original), brightness)))


def prepare_pipe_load(
    original_path: str,
    mask_path: str,
    coco_path: str = "",
    pipe_mask_path: str = "",
    brightness: float = 0.4,
    should_stop=None,
) -> dict | None:
    """Вся тяжёлая подготовка вкладки «Трубы» — без виджетов и `QPixmap`.

    Можно звать из потока загрузчика (п. 48): здесь только `QImage`, `QPainter`
    по `QImage` и numpy; все картинки — со своими буферами (`.copy()`).
    None — оригинал или маска не читаются (прежний `load_images` → False).
    """
    original = QImage(original_path)
    if original.isNull():
        return None
    w, h = original.width(), original.height()

    data: dict = {"original_image": original, "img_width": w, "img_height": h}

    # COCO: «файла нет» оставляет прежний `coco_full_data` (как раньше),
    # «файл битый» — сбрасывает в None.
    if coco_path and Path(coco_path).exists():
        coco = read_coco(coco_path)
        data["coco_loaded"] = True
        data["coco_full_data"] = coco
        data["coco_annotations"] = coco.get("annotations", []) if coco else []
    else:
        data["coco_loaded"] = False
        data["coco_annotations"] = []

    stop_point(should_stop, "маска сегментации")
    data["pipe_mask_image"] = None
    data["median_thickness"] = None
    if pipe_mask_path and Path(pipe_mask_path).exists():
        pipe_raw = QImage(pipe_mask_path)
        if not pipe_raw.isNull():
            data["pipe_mask_image"] = _make_mask_colored(pipe_raw, QColor(0, 120, 255))
            data["median_thickness"] = _estimate_median_thickness(pipe_raw)

    stop_point(should_stop, "маска труб")
    if mask_path and Path(mask_path).exists():
        mask_raw = QImage(mask_path)
        if mask_raw.isNull():
            return None
        mask_image = _make_black_transparent_fast(mask_raw)
    else:
        mask_image = QImage(w, h, QImage.Format.Format_ARGB32)
        mask_image.fill(QColor(0, 0, 0, 0))
    data["mask_image"] = mask_image

    stop_point(should_stop, "подложка")
    gray = gray_f32(original)
    data["gray"] = gray
    data["bg_brightness"] = brightness
    data["bg_image"] = gray8_to_qimage(darken_gray8(gray, brightness))

    if data["coco_annotations"]:
        data["bbox_frames"] = render_bbox_frames(w, h, data["coco_annotations"])

    stop_point(should_stop, "эндпоинты")
    # Первый полный проход эндпоинтов: полилиний ещё нет, сцена не нужна.
    from ui.editors.endpoint_overlay import EndpointOverlay, build_node_region
    node_region = build_node_region(
        data.get("coco_full_data") if data["coco_loaded"] else None, w, h)
    data["node_region"] = node_region
    probe = EndpointOverlay(None, w, h)
    probe.set_node_region(node_region)
    data["endpoint_zone"] = probe.compute_zone(mask_image, None, None)
    return data


def _estimate_median_thickness(mask_qimage: QImage) -> int | None:
    """Оценить медианную толщину труб (px) по бинарной маске сегментации.

    Метод: distanceTransform даёт расстояние до фона; на скелете значение ≈
    половина локальной толщины. Медиана(2 × dist по скелету) → типичная ширина.
    Возвращает int или None, если посчитать нельзя.
    """
    try:
        arr = _qimage_to_numpy(mask_qimage)
        binary = white_ge128(arr).astype(np.uint8)
        del arr
        if binary.sum() < 10:
            return None

        import cv2
        from skimage.morphology import skeletonize

        dist = cv2.distanceTransform(binary, cv2.DIST_L2, 5)
        skel = skeletonize(binary > 0)
        vals = dist[skel]
        if vals.size == 0:
            return None

        thickness = int(round(float(np.median(vals)) * 2.0))
        return max(1, thickness)
    except Exception:
        return None


class PolylineMaskEditor(QGraphicsView):
    """
    Редактор масок полилиниями.

    Инструменты:
    - Полилиния: Ctrl+ЛКМ добавляет точки, завершение 2×ЛКМ/ПКМ/Enter
    - Ластик: Ctrl+ЛКМ зажать и водить, стирает маску

    Слои:
    - Z=0: Grayscale darkened original
    - Z=0.5: COCO bbox frames (красные контуры узлов)
    - Z=1: Маска труб (белая, 90%)
    - Z=2+: Полилинии (зелёные при рисовании, белые завершённые)
    """

    def __init__(self):
        super().__init__()

        # Родитель — сам вид: сцена обязана умирать ВМЕСТЕ с виджетом,
        # который её показывает (пункт 1-46, замеры §119в-§119е).
        # Без родителя сцена переживала разрушенную вкладку и умирала
        # по воле сборщика мусора — с взведённым НУЛЕВЫМ таймером
        # своего BSP-индекса, тик которого диспетчер доставлял
        # по освобождённой памяти: это и есть `access violation`
        # базового гейта (4 краха из 4 на паре наборов -> 0 из 4).
        self.scene = QGraphicsScene(self)
        self.setScene(self.scene)

        # Images
        self.original_image: QImage | None = None
        self.mask_image: QImage | None = None
        # Кэш серого float32 и текущая затемнённость подложки (п. 48):
        # ползунок «Затемнение фона» больше не перегоняет лист целиком.
        self._gray: np.ndarray | None = None
        self._bg_brightness: float | None = None
        self._prepared: dict | None = None
        self.img_width = 0
        self.img_height = 0

        # Display items
        self.original_item: QGraphicsPixmapItem | None = None
        self._mask_tiles: list[list[QGraphicsPixmapItem]] = []  # [row][col] tile grid
        self._mask_tile_rows = 0
        self._mask_tile_cols = 0
        self.bbox_frames_item: QGraphicsPixmapItem | None = None

        # Отображение маски: цвет, яркость, прозрачность (живо меняются в «Вид»)
        self._mask_color = QColor(255, 255, 255)
        self._mask_brightness = 1.0
        self._mask_opacity = 0.5

        # Current tool
        self.current_tool = PolylineTool.POLYLINE
        self.line_width = 3
        self.median_thickness: int | None = None  # медианная толщина труб (px)
        self.width_changed_callback = None         # вызывается при Ctrl+колесо
        self.min_line_width = 2
        self.max_line_width = 12

        # Polyline state
        self.current_polyline_points: list[QPointF] = []
        self.current_path_item: QGraphicsPathItem | None = None
        self.preview_line_item: QGraphicsPathItem | None = None

        # Completed polylines
        self.polylines: list[QGraphicsPathItem] = []

        # Undo
        self.undo_stack: RevisionDeque = RevisionDeque(maxlen=MAX_UNDO_STEPS)

        # Eraser
        self.eraser_cursor: QGraphicsEllipseItem | None = None
        self._erasing = False
        # Плитки маски, снятые текущим мазком ластика (отмена кусками, п. 49)
        self._erase_patch: TilePatch | None = None

        # Rectangle erase (Shift+LMB drag)
        self._rect_erasing = False
        self._rect_start: QPointF | None = None
        self._rect_preview = None  # QGraphicsRectItem
        self.shift_pressed = False

        # COCO annotations
        self.coco_annotations: list[dict] = []
        self.coco_full_data: dict | None = None  # Full COCO JSON for saving

        # Live-эндпоинты (разрывы цепи бокс→бокс)
        self.endpoint_overlay = None
        self._endpoints_visible = True
        self._erase_bbox = None

        # Add node mode
        self._pending_node_class: dict | None = None  # {"id": N, "name": "..."}
        self._node_drawing = False
        self._node_rect_start: QPointF | None = None
        self._node_rect_preview: QGraphicsRectItem | None = None
        self._added_node_items: list[QGraphicsRectItem] = []  # visual items for added nodes
        self._coco_dirty = False  # True when COCO was modified

        # View setup
        self.setRenderHint(QPainter.RenderHint.Antialiasing)
        self.setDragMode(QGraphicsView.DragMode.ScrollHandDrag)
        self.setTransformationAnchor(QGraphicsView.ViewportAnchor.AnchorUnderMouse)
        self.setResizeAnchor(QGraphicsView.ViewportAnchor.AnchorUnderMouse)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setBackgroundBrush(QBrush(QColor(30, 30, 30)))
        self.setMouseTracking(True)

        # Оптимизации отрисовки (аналогично ocr_binding_editor)
        self.setViewportUpdateMode(QGraphicsView.ViewportUpdateMode.SmartViewportUpdate)
        self.setOptimizationFlag(QGraphicsView.OptimizationFlag.DontAdjustForAntialiasing)

        self.ctrl_pressed = False
        self.status_callback = None

        # Ctrl+S: сохранение — дело вкладки (ей известны пути и сервер).
        # Без колбэка шорткат ничего не сохраняет: раньше он звал `save_mask()`
        # без пути, и PNG падал в CWD процесса, минуя сервер (1.19).
        self.save_requested_callback = None

        self._show_placeholder()

    def _show_placeholder(self):
        self.scene.clear()
        text = self.scene.addText("Выберите диаграмму для валидации труб")
        text.setDefaultTextColor(QColor(150, 150, 150))

    # ==================== LOADING ====================

    def load_images(
        self,
        original_path: str,
        mask_path: str,
        coco_path: str = "",
        pipe_mask_path: str = "",
    ) -> bool:
        """
        Загрузить изображения.

        Args:
            original_path: путь к оригиналу
            mask_path: skeleton_mask.png (маска труб)
            coco_path: coco_validated.json (для bbox рамок, опционально)
            pipe_mask_path: segmentation_mask.png (маска сегментации, опционально)
        """
        return self.load_prepared(prepare_pipe_load(
            original_path, mask_path, coco_path, pipe_mask_path))

    def load_prepared(self, data: dict | None) -> bool:
        """Собрать сцену из `prepare_pipe_load` — только GUI-поток (п. 48).

        Тяжёлое уже посчитано (в потоке загрузчика или прямо перед вызовом);
        здесь `QPixmap.fromImage` и элементы сцены.
        """
        if data is None:
            return False
        self.original_image = data["original_image"]
        self.img_width = data["img_width"]
        self.img_height = data["img_height"]
        if data["coco_loaded"]:
            self.coco_full_data = data["coco_full_data"]
        self.coco_annotations = data["coco_annotations"]
        self.pipe_mask_image = data["pipe_mask_image"]
        self.median_thickness = data["median_thickness"]
        self.mask_image = data["mask_image"]
        self._gray = data["gray"]
        self._prepared = data
        try:
            self._setup_scene()
        finally:
            self._prepared = None
        return True

    def _load_coco(self, path: str) -> bool:
        try:
            with open(path, "r", encoding="utf-8") as f:
                coco_data = json.load(f)
            self.coco_full_data = coco_data
            self.coco_annotations = coco_data.get("annotations", [])
            return True
        except Exception:
            self.coco_full_data = None
            self.coco_annotations = []
            return False

    def _render_bbox_frames(self) -> QImage:
        """Render COCO bbox/polygon frames as red outlines."""
        return render_bbox_frames(self.img_width, self.img_height, self.coco_annotations)

    def _setup_scene(self):
        self.scene.clear()
        self.polylines.clear()
        self.current_polyline_points.clear()
        self.current_path_item = None
        self.preview_line_item = None
        self.undo_stack.clear()

        prep = self._prepared or {}

        # Z=0: Grayscale darkened (Format_Grayscale8 — те же пиксели, п. 48)
        if "bg_image" in prep:
            bg = prep["bg_image"]
            self._bg_brightness = prep["bg_brightness"]
        else:
            bg = self._gray8_image(0.4)
        self.original_item = QGraphicsPixmapItem(QPixmap.fromImage(bg))
        self.original_item.setZValue(0)
        self.scene.addItem(self.original_item)

        # Z=0.5: COCO bbox frames
        if self.coco_annotations:
            bbox_img = (prep["bbox_frames"] if "bbox_frames" in prep
                        else self._render_bbox_frames())
            self.bbox_frames_item = QGraphicsPixmapItem(QPixmap.fromImage(bbox_img))
            self.bbox_frames_item.setZValue(0.5)
            self.scene.addItem(self.bbox_frames_item)
        else:
            self.bbox_frames_item = None

        # Z=1: Mask tiles (тайловая маска для быстрого ластика)
        self._mask_tiles = []
        ts = MASK_TILE_SIZE
        self._mask_tile_rows = (self.img_height + ts - 1) // ts
        self._mask_tile_cols = (self.img_width + ts - 1) // ts
        for row in range(self._mask_tile_rows):
            tile_row = []
            for col in range(self._mask_tile_cols):
                x0, y0 = col * ts, row * ts
                w = min(ts, self.img_width - x0)
                h = min(ts, self.img_height - y0)
                region = self.mask_image.copy(x0, y0, w, h)
                item = QGraphicsPixmapItem(self._tile_pixmap(region))
                item.setPos(x0, y0)
                item.setZValue(1)
                item.setOpacity(self._mask_opacity)
                self.scene.addItem(item)
                tile_row.append(item)
            self._mask_tiles.append(tile_row)

        # Eraser cursor
        self.eraser_cursor = QGraphicsEllipseItem()
        self.eraser_cursor.setPen(
            QPen(QColor(255, 100, 100), 1, Qt.PenStyle.DashLine)
        )
        self.eraser_cursor.setBrush(QBrush(QColor(255, 0, 0, 50)))
        self.eraser_cursor.setZValue(100)
        self.eraser_cursor.hide()
        self.scene.addItem(self.eraser_cursor)

        from ui.editors.endpoint_overlay import EndpointOverlay, build_node_region
        self.endpoint_overlay = EndpointOverlay(self.scene, self.img_width, self.img_height)
        # Посчитанное в потоке годится, только если COCO то же, что у редактора:
        # «файла нет» оставляет прежний `coco_full_data`, а поток его не видел.
        fresh = "endpoint_zone" in prep and (
            prep["coco_loaded"] or self.coco_full_data is None)
        if fresh:
            self.endpoint_overlay.set_node_region(prep["node_region"])
        else:
            self.endpoint_overlay.set_node_region(
                build_node_region(self.coco_full_data, self.img_width, self.img_height)
            )
        self.endpoint_overlay.set_visible(self._endpoints_visible)
        if fresh and not self.polylines:
            if prep["endpoint_zone"] is not None:
                self.endpoint_overlay.apply_zone(*prep["endpoint_zone"])
        else:
            self._ep_refresh()

        self.setSceneRect(QRectF(0, 0, self.img_width, self.img_height))
        self.fitInView(self.sceneRect(), Qt.AspectRatioMode.KeepAspectRatio)

    # ==================== APPEARANCE ====================

    def _gray8_image(self, brightness: float) -> QImage:
        """Затемнённая подложка `Format_Grayscale8` из кэша серого (считается раз)."""
        if self._gray is None:
            self._gray = gray_f32(self.original_image)
        self._bg_brightness = brightness
        return gray8_to_qimage(darken_gray8(self._gray, brightness))

    def set_background_darkness(self, darkness: float):
        """Затемнение фоновой подложки. darkness 0..1 (0 — оригинал, 1 — чёрный)."""
        if self.original_image is None or self.original_item is None:
            return
        brightness = max(0.05, min(1.0, 1.0 - float(darkness)))
        if brightness == self._bg_brightness:
            return  # та же затемнённость — подложка уже такая (п. 48)
        self.original_item.setPixmap(QPixmap.fromImage(self._gray8_image(brightness)))

    def _tile_pixmap(self, region: QImage) -> QPixmap:
        """Перекрасить регион маски (белый+alpha) в текущий цвет×яркость."""
        if (self._mask_color.red() == 255 and self._mask_color.green() == 255
                and self._mask_color.blue() == 255 and self._mask_brightness >= 1.0):
            return QPixmap.fromImage(region)  # быстрый путь: белый без изменений
        arr = _qimage_to_numpy(region)  # BGRA
        alpha = arr[:, :, 3]
        b = min(255, int(self._mask_color.blue() * self._mask_brightness))
        g = min(255, int(self._mask_color.green() * self._mask_brightness))
        r = min(255, int(self._mask_color.red() * self._mask_brightness))
        out = np.zeros_like(arr)
        m = alpha > 0
        out[m, 0] = b
        out[m, 1] = g
        out[m, 2] = r
        out[:, :, 3] = alpha
        return QPixmap.fromImage(_numpy_to_qimage(out))

    def set_mask_color(self, color: QColor):
        """Цвет отображения маски труб (данные не меняются — только вид)."""
        self._mask_color = QColor(color)
        if self._mask_tiles:
            self.update_mask_display()

    def set_mask_brightness(self, pct: float):
        """Яркость цвета маски, % (множитель цвета)."""
        self._mask_brightness = max(0.0, float(pct) / 100.0)
        if self._mask_tiles:
            self.update_mask_display()

    def set_mask_opacity(self, pct: float):
        """Прозрачность слоя маски, % (100 — непрозрачно)."""
        self._mask_opacity = max(0.0, min(1.0, float(pct) / 100.0))
        for row in self._mask_tiles:
            for item in row:
                item.setOpacity(self._mask_opacity)

    # ==================== TOOL SWITCHING ====================

    def set_tool(self, tool: PolylineTool):
        if self.current_tool == PolylineTool.POLYLINE and tool != PolylineTool.POLYLINE:
            self._finish_polyline()

        # Cancel node drawing if switching away
        if self.current_tool == PolylineTool.ADD_NODE and tool != PolylineTool.ADD_NODE:
            self._cancel_node_drawing()

        self.current_tool = tool

        if tool == PolylineTool.ERASER:
            if self.eraser_cursor:
                self.eraser_cursor.show()
            self._update_eraser_cursor_size()
        else:
            if self.eraser_cursor:
                self.eraser_cursor.hide()

        tool_names = {
            PolylineTool.POLYLINE: "Полилиния",
            PolylineTool.ERASER: "Ластик",
            PolylineTool.ADD_NODE: "Добавить узел",
        }
        self._update_status(f"Инструмент: {tool_names.get(tool, '?')}")

    def set_line_width(self, width: int):
        self.line_width = width
        self._update_eraser_cursor_size()

        if self.current_path_item:
            pen = self.current_path_item.pen()
            pen.setWidth(width)
            self.current_path_item.setPen(pen)

    def _update_eraser_cursor_size(self):
        if self.eraser_cursor:
            r = self.line_width / 2
            self.eraser_cursor.setRect(-r, -r, self.line_width, self.line_width)

    def update_mask_display(self):
        """Полное обновление всех тайлов маски (для undo/bake/rect-erase)."""
        ts = MASK_TILE_SIZE
        for row in range(self._mask_tile_rows):
            for col in range(self._mask_tile_cols):
                x0, y0 = col * ts, row * ts
                w = min(ts, self.img_width - x0)
                h = min(ts, self.img_height - y0)
                region = self.mask_image.copy(x0, y0, w, h)
                self._mask_tiles[row][col].setPixmap(self._tile_pixmap(region))

    def _update_mask_region(self, x: int, y: int, radius: int):
        """Обновить только тайлы, задетые областью (x±radius, y±radius)."""
        self._update_mask_rect(x - radius, y - radius, x + radius, y + radius)

    def _update_mask_rect(self, x1: int, y1: int, x2: int, y2: int):
        """Обновить только тайлы, пересекающие прямоугольник (x1,y1)-(x2,y2)."""
        ts = MASK_TILE_SIZE
        col_min = max(0, x1 // ts)
        col_max = min(self._mask_tile_cols - 1, x2 // ts)
        row_min = max(0, y1 // ts)
        row_max = min(self._mask_tile_rows - 1, y2 // ts)
        for row in range(row_min, row_max + 1):
            for col in range(col_min, col_max + 1):
                x0, y0 = col * ts, row * ts
                w = min(ts, self.img_width - x0)
                h = min(ts, self.img_height - y0)
                region = self.mask_image.copy(x0, y0, w, h)
                self._mask_tiles[row][col].setPixmap(self._tile_pixmap(region))

    # ==================== POLYLINE ====================

    def _add_polyline_point(self, pos: QPointF):
        self.current_polyline_points.append(pos)

        if len(self.current_polyline_points) == 1:
            self.current_path_item = QGraphicsPathItem()
            pen = QPen(QColor(0, 255, 0), self.line_width)
            pen.setCapStyle(Qt.PenCapStyle.RoundCap)
            pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
            self.current_path_item.setPen(pen)
            self.current_path_item.setZValue(2)
            self.scene.addItem(self.current_path_item)

        self._update_polyline_path()
        self._update_status(f"Точка {len(self.current_polyline_points)}")

    def _update_polyline_path(self):
        if not self.current_path_item or not self.current_polyline_points:
            return

        path = QPainterPath()
        path.moveTo(self.current_polyline_points[0])
        for pt in self.current_polyline_points[1:]:
            path.lineTo(pt)
        self.current_path_item.setPath(path)

    def _update_preview_line(self, mouse_pos: QPointF):
        if not self.current_polyline_points:
            return

        last_pt = self.current_polyline_points[-1]

        if not self.preview_line_item:
            self.preview_line_item = QGraphicsPathItem()
            pen = QPen(QColor(0, 255, 0, 128), self.line_width)
            pen.setStyle(Qt.PenStyle.DashLine)
            pen.setCapStyle(Qt.PenCapStyle.RoundCap)
            self.preview_line_item.setPen(pen)
            self.preview_line_item.setZValue(3)
            self.scene.addItem(self.preview_line_item)

        path = QPainterPath()
        path.moveTo(last_pt)
        path.lineTo(mouse_pos)
        self.preview_line_item.setPath(path)

    def _finish_polyline(self):
        if self.preview_line_item:
            self.scene.removeItem(self.preview_line_item)
            self.preview_line_item = None

        if not self.current_path_item or len(self.current_polyline_points) < 2:
            if self.current_path_item:
                self.scene.removeItem(self.current_path_item)
                self.current_path_item = None
            self.current_polyline_points.clear()
            self._update_status("Нужно минимум 2 точки")
            return

        # Финальный цвет — белый, полупрозрачный как маска
        pen = QPen(QColor(255, 255, 255, 255), self.line_width)
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
        self.current_path_item.setPen(pen)
        self.current_path_item.setOpacity(0.5)  # как маска

        self.polylines.append(self.current_path_item)
        self.undo_stack.append(("polyline", self.current_path_item))

        self._update_status(
            f"Полилиния завершена ({len(self.current_polyline_points)} точек)"
        )

        if self.endpoint_overlay is not None and self.polylines:
            _it = self.polylines[-1]
            br = _it.path().boundingRect()
            pad = _it.pen().width()
            self._ep_refresh((br.left() - pad, br.top() - pad, br.right() + pad, br.bottom() + pad))

        self.current_path_item = None
        self.current_polyline_points.clear()

    def _cancel_polyline(self):
        if self.preview_line_item:
            self.scene.removeItem(self.preview_line_item)
            self.preview_line_item = None

        if self.current_path_item:
            self.scene.removeItem(self.current_path_item)
            self.current_path_item = None

        self.current_polyline_points.clear()
        self._update_status("Полилиния отменена")

    # ==================== ERASER ====================

    def _bake_polylines_to_mask(self):
        """Merge polylines into mask image before erasing."""
        if not self.polylines:
            return

        count = len(self.polylines)

        _ep_rect = None
        for _it in self.polylines:
            br = _it.path().boundingRect()
            pad = _it.pen().width()
            r = (br.left() - pad, br.top() - pad, br.right() + pad, br.bottom() + pad)
            _ep_rect = r if _ep_rect is None else (
                min(_ep_rect[0], r[0]), min(_ep_rect[1], r[1]),
                max(_ep_rect[2], r[2]), max(_ep_rect[3], r[3]),
            )

        # Впёк меняет маску — значит, идёт через стек (red-team п. 49): кусок
        # под линиями (коридор плиток) + сами линии. Без записи отмена
        # ластика кусками вырезала бы впечённые линии плитками ластика.
        # Плитка мельче, чем у мазка: линия тонкая и длинная, коридор
        # плиток 256 на диагонали листа занимал бы его заметную долю.
        patch = TilePatch(tile=BAKE_TILE)
        for item in self.polylines:
            path = item.path()
            pad = item.pen().width() / 2.0 + 3
            pts = [path.elementAt(i) for i in range(path.elementCount())]
            for a, b in zip(pts, pts[1:] or pts):
                patch.grab_segment(self.mask_image, a.x, a.y, b.x, b.y, pad)

        self._paint_polylines(self.mask_image)

        baked = list(self.polylines)
        for item in baked:
            self.scene.removeItem(item)
        self.polylines.clear()

        # Записи полилиний уходят из стека — их заменяет одна запись впёка.
        # rebuilt (П48): тот же maxlen, ревизия продолжается — вкладка видит
        # правку и после пересборки стека.
        self.undo_stack = self.undo_stack.rebuilt(
            [a for a in self.undo_stack if a[0] != "polyline"])
        self.undo_stack.append(("bake", patch, baked))

        self.update_mask_display()
        if _ep_rect is not None:
            self._ep_refresh(_ep_rect)
        self._update_status(f"{count} полилиний объединены с маской")

    def _paint_polylines(self, target: QImage) -> None:
        """Нарисовать полилинии белым в ``target`` (впёк и сохранение)."""
        painter = QPainter(target)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        for item in self.polylines:
            pen = QPen(QColor(255, 255, 255, 255), item.pen().width())
            pen.setCapStyle(Qt.PenCapStyle.RoundCap)
            pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
            painter.setPen(pen)
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.drawPath(item.path())
        painter.end()

    def _erase_at(self, pos: QPointF):
        x, y = int(pos.x()), int(pos.y())
        radius = self.line_width // 2

        if not self._erasing:
            if self.polylines:
                self._bake_polylines_to_mask()
            # Отмена — только задетые мазком плитки, не копия листа (п. 49)
            self._erase_patch = TilePatch()
            self.undo_stack.append(("erase_patch", self._erase_patch))
            self._erasing = True
        else:
            # Мазок продолжается одной записью стека. Сохранение могло пройти
            # посреди мазка (тик автосейва, пока ЛКМ зажата): остаток мазка —
            # новая несохранённая правка (проверка починки 07.12).
            self.undo_stack.touch()

        # Снять плитки под мазком ДО стирания (запас 2 px на растеризацию круга)
        self._erase_patch.grab(
            self.mask_image, x - radius - 2, y - radius - 2, x + radius + 3, y + radius + 3,
        )

        # Стираем на QImage (данные)
        painter = QPainter(self.mask_image)
        painter.setCompositionMode(QPainter.CompositionMode.CompositionMode_Clear)
        painter.setBrush(QBrush(QColor(0, 0, 0, 0)))
        painter.setPen(Qt.PenStyle.NoPen)
        painter.drawEllipse(QPointF(x, y), radius, radius)
        painter.end()

        # Обновляем только задетые тайлы (~512×512 вместо 14K×10K)
        self._update_mask_region(x, y, radius + 1)

        r = (x - radius - 1, y - radius - 1, x + radius + 1, y + radius + 1)
        self._erase_bbox = r if self._erase_bbox is None else (
            min(self._erase_bbox[0], r[0]), min(self._erase_bbox[1], r[1]),
            max(self._erase_bbox[2], r[2]), max(self._erase_bbox[3], r[3]),
        )

    def _stop_erasing(self):
        self._erasing = False
        self._erase_patch = None
        if self._erase_bbox is not None:
            self._ep_refresh(self._erase_bbox)
        self._erase_bbox = None

    # ==================== RECTANGLE ERASE (Shift+LMB) ====================

    def _start_rect_erase(self, pos: QPointF):
        """Start rectangle selection for erasing."""
        self._rect_start = pos
        self._rect_erasing = True

        # Create preview rectangle
        pen = QPen(QColor(255, 0, 0, 200), 2)
        pen.setStyle(Qt.PenStyle.DashLine)
        brush = QBrush(QColor(255, 0, 0, 40))
        self._rect_preview = self.scene.addRect(
            QRectF(pos, pos), pen, brush,
        )

    def _update_rect_preview(self, pos: QPointF):
        """Update rectangle preview during drag."""
        if not self._rect_preview or not self._rect_start:
            return
        rect = QRectF(self._rect_start, pos).normalized()
        self._rect_preview.setRect(rect)

    def _finish_rect_erase(self, pos: QPointF):
        """Apply rectangle erase to mask."""
        if not self._rect_start or not self.mask_image:
            self._cancel_rect_erase()
            return

        rect = QRectF(self._rect_start, pos).normalized()

        # Clamp to image bounds
        x1 = max(0, int(rect.left()))
        y1 = max(0, int(rect.top()))
        x2 = min(self.img_width, int(rect.right()))
        y2 = min(self.img_height, int(rect.bottom()))

        if x2 - x1 < 2 or y2 - y1 < 2:
            self._cancel_rect_erase()
            return

        # Bake pending polylines first
        if self.polylines:
            self._bake_polylines_to_mask()

        # Save undo — только стираемый прямоугольник (+1 px запаса), не копия листа (п. 49)
        patch = RectPatch.grab(self.mask_image, x1 - 1, y1 - 1, x2 + 1, y2 + 1)
        self.undo_stack.append(("erase_patch", patch))

        # Erase rectangle area
        painter = QPainter(self.mask_image)
        painter.setCompositionMode(QPainter.CompositionMode.CompositionMode_Clear)
        painter.setBrush(QBrush(QColor(0, 0, 0, 0)))
        painter.setPen(Qt.PenStyle.NoPen)
        painter.drawRect(x1, y1, x2 - x1, y2 - y1)
        painter.end()

        # Обновить только задетые тайлы
        self._update_mask_rect(x1, y1, x2, y2)
        self._ep_refresh((x1, y1, x2, y2))
        self._update_status(f"Область {x2-x1}×{y2-y1} px стёрта")

        self._cancel_rect_erase()

    def _cancel_rect_erase(self):
        """Cancel/cleanup rectangle selection."""
        if self._rect_preview:
            self.scene.removeItem(self._rect_preview)
            self._rect_preview = None
        self._rect_start = None
        self._rect_erasing = False

    # ==================== ADD NODE (bbox drawing) ====================

    def set_pending_node_class(self, cls: dict):
        """Set equipment class for next node placement.

        Args:
            cls: {"id": N, "name": "..."} from NodeListDialog
        """
        self._pending_node_class = cls

    def _start_node_drawing(self, pos: QPointF):
        """Start drawing a new node bbox rectangle."""
        if not self._pending_node_class:
            self._update_status("Сначала выберите класс оборудования")
            return
        self._node_drawing = True
        self._node_rect_start = pos

        pen = QPen(QColor(0, 200, 0, 220), 2)
        pen.setStyle(Qt.PenStyle.DashLine)
        brush = QBrush(QColor(0, 200, 0, 40))
        self._node_rect_preview = self.scene.addRect(
            QRectF(pos, pos), pen, brush,
        )
        self._node_rect_preview.setZValue(50)

    def _update_node_preview(self, pos: QPointF):
        """Update node bbox preview during drag."""
        if not self._node_rect_preview or not self._node_rect_start:
            return
        rect = QRectF(self._node_rect_start, pos).normalized()
        self._node_rect_preview.setRect(rect)

    def _finish_node_drawing(self, pos: QPointF):
        """Finish drawing node bbox and add annotation to COCO."""
        if not self._node_rect_start or not self._pending_node_class:
            self._cancel_node_drawing()
            return

        rect = QRectF(self._node_rect_start, pos).normalized()

        # Minimum size check
        if rect.width() < 5 or rect.height() < 5:
            self._cancel_node_drawing()
            self._update_status("Слишком маленький bbox — отменено")
            return

        # Clamp to image
        x1 = max(0, rect.left())
        y1 = max(0, rect.top())
        x2 = min(self.img_width, rect.right())
        y2 = min(self.img_height, rect.bottom())
        w = x2 - x1
        h = y2 - y1

        cls = self._pending_node_class

        # Create COCO annotation
        new_ann_id = max((a.get("id", 0) for a in self.coco_annotations), default=0) + 1
        annotation = {
            "id": new_ann_id,
            "image_id": 1,
            "category_id": cls["id"],
            "segmentation": [],
            "area": round(w * h, 2),
            "bbox": [round(x1, 2), round(y1, 2), round(w, 2), round(h, 2)],
            "iscrowd": 0,
            "attributes": {"occluded": False, "rotation": 0.0},
        }
        self.coco_annotations.append(annotation)
        if self.coco_full_data is not None:
            self.coco_full_data["annotations"] = self.coco_annotations
        self._coco_dirty = True

        # Remove preview, draw permanent green bbox
        if self._node_rect_preview:
            self.scene.removeItem(self._node_rect_preview)
            self._node_rect_preview = None

        pen = QPen(QColor(0, 200, 0, 255), 2)
        brush = QBrush(QColor(0, 200, 0, 30))
        node_item = self.scene.addRect(x1, y1, w, h, pen, brush)
        node_item.setZValue(0.6)
        self._added_node_items.append(node_item)

        # Also update the existing bbox_frames layer (re-render)
        self._refresh_bbox_frames()

        # Undo support
        self.undo_stack.append(("add_node", annotation, node_item))

        if self.endpoint_overlay is not None:
            self.endpoint_overlay.add_node_box(x1, y1, w, h)
            self._ep_refresh((x1 - 8, y1 - 8, x2 + 8, y2 + 8))

        self._node_drawing = False
        self._node_rect_start = None
        self._update_status(
            f"Добавлен узел: {cls['name']} ({int(w)}×{int(h)}px) — id={new_ann_id}"
        )

    def _cancel_node_drawing(self):
        """Cancel current node bbox drawing."""
        if self._node_rect_preview:
            self.scene.removeItem(self._node_rect_preview)
            self._node_rect_preview = None
        self._node_drawing = False
        self._node_rect_start = None

    def _refresh_bbox_frames(self):
        """Re-render the bbox frames layer after COCO changes."""
        if self.bbox_frames_item:
            self.scene.removeItem(self.bbox_frames_item)
        bbox_img = self._render_bbox_frames()
        self.bbox_frames_item = QGraphicsPixmapItem(QPixmap.fromImage(bbox_img))
        self.bbox_frames_item.setZValue(0.5)
        self.scene.addItem(self.bbox_frames_item)

    def save_coco(self, output_path: str) -> bool:
        """Save updated COCO JSON to file.

        Returns:
            True on success.
        """
        if not self.coco_full_data:
            return False
        try:
            with open(output_path, "w", encoding="utf-8") as f:
                json.dump(self.coco_full_data, f, indent=2, ensure_ascii=False)
            return True
        except Exception:
            return False

    @property
    def has_coco_changes(self) -> bool:
        """True if COCO annotations were modified (nodes added/removed)."""
        return self._coco_dirty

    # ==================== UNDO ====================

    def _ep_refresh(self, rect=None):
        if self.endpoint_overlay is None:
            return
        strokes = [(it.path(), it.pen().width()) for it in self.polylines]
        self.endpoint_overlay.refresh(self.mask_image, rect, strokes)

    def set_endpoints_visible(self, visible: bool):
        self._endpoints_visible = visible
        if self.endpoint_overlay is not None:
            self.endpoint_overlay.set_visible(visible)

    def undo(self):
        if not self.undo_stack:
            self._update_status("Нечего отменять")
            return

        if self._erasing:
            # Ctrl+Z с зажатой кнопкой: мазок заканчивается здесь, его
            # продолжение — новое действие со своей записью (red-team п. 49)
            self._stop_erasing()

        action = self.undo_stack.pop()

        if action[0] == "polyline":
            item = action[1]
            self.scene.removeItem(item)
            if item in self.polylines:
                self.polylines.remove(item)
            self._update_status("Undo: полилиния удалена")

        elif action[0] == "erase":
            # Полный снимок маски (старый формат записи)
            self.mask_image = action[1]
            self.update_mask_display()
            self._update_status("Undo: ластик отменён")

        elif action[0] == "erase_patch":
            if not self._restore_patch(action[1]):
                return
            self._update_status("Undo: ластик отменён")

        elif action[0] == "bake":
            # Маска — как до впёка, линии — снова отдельными объектами со
            # своими записями; и сразу отмена последней линии, чтобы Ctrl+Z
            # был виден (сам по себе возврат линий результата не меняет).
            _, patch, baked = action
            if not self._restore_patch(patch):
                return
            for item in baked:
                self.scene.addItem(item)
                self.polylines.append(item)
                self.undo_stack.append(("polyline", item))
            self.undo()
            return

        elif action[0] == "add_node":
            annotation = action[1]
            node_item = action[2]
            # Remove from scene
            self.scene.removeItem(node_item)
            if node_item in self._added_node_items:
                self._added_node_items.remove(node_item)
            # Remove from COCO
            if annotation in self.coco_annotations:
                self.coco_annotations.remove(annotation)
            if self.coco_full_data is not None:
                self.coco_full_data["annotations"] = self.coco_annotations
            # Re-render bbox frames
            self._refresh_bbox_frames()
            self._coco_dirty = True
            self._update_status("Undo: узел удалён")

        if self.endpoint_overlay is not None:
            if action[0] == "add_node":
                from ui.editors.endpoint_overlay import build_node_region
                self.endpoint_overlay.set_node_region(
                    build_node_region(self.coco_full_data, self.img_width, self.img_height)
                )
            self._ep_refresh()

    def _restore_patch(self, patch) -> bool:
        """Записать кусок отмены в маску. False — кусок от другого листа:
        маска не тронута, стек сброшен (его записи о том же листе)."""
        if patch is None:
            return True
        try:
            patch.restore(self.mask_image)
        except ValueError as exc:
            logger.error(
                "PolylineMaskEditor: отмена не применена, стек отмены (%d записей) "
                "сброшен; маска %d×%d: %s",
                len(self.undo_stack), self.mask_image.width(),
                self.mask_image.height(), exc,
            )
            self.undo_stack.clear()
            self._update_status("Отмена невозможна: лист сменился — история отмены сброшена")
            return False
        bbox = patch.bbox()
        if bbox is not None:
            x1, y1, x2, y2 = bbox
            self._update_mask_rect(x1, y1, x2 - 1, y2 - 1)
        return True

    # ==================== SAVE ====================

    def mask_for_save(self) -> QImage | None:
        """Маска с вмерженными полилиниями — ровно то, что уходит в файл.

        Только GUI-поток (читает полилинии сцены); результат — СВОЯ картинка
        (копия по записи), её можно кодировать в рабочем потоке, пока
        редактор живёт дальше (п. 48). Маска редактора не меняется: раньше
        полилинии впекались в неё на месте мимо стека отмены. None — листа нет.
        """
        if not self.original_image:
            return None
        if not self.polylines:
            return QImage(self.mask_image)
        # Полилинии — в КОПИЮ маски: сохранение маску редактора не меняет
        # (red-team п. 49), а копию можно кодировать в рабочем потоке (п. 48).
        # Файл — тот же: те же линии тем же пером поверх той же маски.
        out = self.mask_image.copy()
        self._paint_polylines(out)
        return out

    @staticmethod
    def write_mask(mask: QImage, path) -> None:
        """Бинарный PNG из `mask_for_save()`; любой поток; OSError при отказе."""
        _save_binary_mask_fast(mask, str(path))

    def save_mask(self, output_path: str = "") -> str | None:
        """
        Сохранить маску с вмерженными полилиниями (синхронно, в этом потоке).

        Returns:
            путь к сохранённому файлу или None
        Raises:
            OSError: PNG не записан.
        """
        mask = self.mask_for_save()
        if mask is None:
            self._update_status("Нечего сохранять")
            return None

        path = output_path or "pipe_mask_validated.png"
        self.write_mask(mask, path)

        self._update_status(f"Сохранено: {Path(path).name}")
        return path

    # ==================== EVENTS ====================

    def _update_status(self, msg: str):
        if self.status_callback:
            self.status_callback(msg)

    def wheelEvent(self, event: QWheelEvent):
        # Ctrl+колесо — менять толщину линии/кисти (а не зумить)
        if event.modifiers() & Qt.KeyboardModifier.ControlModifier:
            delta = 1 if event.angleDelta().y() > 0 else -1
            new_width = max(
                self.min_line_width,
                min(self.max_line_width, self.line_width + delta),
            )
            if new_width != self.line_width:
                self.set_line_width(new_width)
                if self.width_changed_callback:
                    self.width_changed_callback(new_width)
            event.accept()
            return

        factor = 1.15 if event.angleDelta().y() > 0 else 1 / 1.15
        self.scale(factor, factor)

    def keyPressEvent(self, event: QKeyEvent):
        if event.key() == Qt.Key.Key_Control:
            self.ctrl_pressed = True
            self.setDragMode(QGraphicsView.DragMode.NoDrag)
            self.setCursor(Qt.CursorShape.CrossCursor)
        elif event.key() == Qt.Key.Key_Shift:
            self.shift_pressed = True
            self.setDragMode(QGraphicsView.DragMode.NoDrag)
            self.setCursor(Qt.CursorShape.CrossCursor)
        elif event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            if self.current_tool == PolylineTool.POLYLINE:
                self._finish_polyline()
        elif event.key() == Qt.Key.Key_Escape:
            if self.current_tool == PolylineTool.POLYLINE:
                self._cancel_polyline()
            elif self.current_tool == PolylineTool.ADD_NODE:
                self._cancel_node_drawing()
        elif (
            event.key() == Qt.Key.Key_Z
            and event.modifiers() & Qt.KeyboardModifier.ControlModifier
        ):
            self.undo()
        elif (
            event.key() == Qt.Key.Key_S
            and event.modifiers() & Qt.KeyboardModifier.ControlModifier
        ):
            if self.save_requested_callback:
                self.save_requested_callback()
            else:
                self._update_status("Сохранение доступно кнопкой на панели")
        else:
            super().keyPressEvent(event)

    def keyReleaseEvent(self, event: QKeyEvent):
        if event.key() == Qt.Key.Key_Control:
            self.ctrl_pressed = False
            if not self.shift_pressed:
                self.setDragMode(QGraphicsView.DragMode.ScrollHandDrag)
                self.setCursor(Qt.CursorShape.ArrowCursor)
        elif event.key() == Qt.Key.Key_Shift:
            self.shift_pressed = False
            self._cancel_rect_erase()
            if not self.ctrl_pressed:
                self.setDragMode(QGraphicsView.DragMode.ScrollHandDrag)
                self.setCursor(Qt.CursorShape.ArrowCursor)
        else:
            super().keyReleaseEvent(event)

    def mousePressEvent(self, event: QMouseEvent):
        # Shift+LMB: rectangle erase
        if self.shift_pressed and self.original_image and event.button() == Qt.MouseButton.LeftButton:
            pos = self.mapToScene(event.pos())
            if 0 <= pos.x() < self.img_width and 0 <= pos.y() < self.img_height:
                self._start_rect_erase(pos)
            return

        # ADD_NODE: Ctrl+LMB starts bbox drawing
        if self.ctrl_pressed and self.original_image and self.current_tool == PolylineTool.ADD_NODE:
            pos = self.mapToScene(event.pos())
            if (
                event.button() == Qt.MouseButton.LeftButton
                and 0 <= pos.x() < self.img_width
                and 0 <= pos.y() < self.img_height
            ):
                self._start_node_drawing(pos)
            return

        if self.ctrl_pressed and self.original_image:
            pos = self.mapToScene(event.pos())

            if 0 <= pos.x() < self.img_width and 0 <= pos.y() < self.img_height:
                if event.button() == Qt.MouseButton.LeftButton:
                    if self.current_tool == PolylineTool.POLYLINE:
                        self._add_polyline_point(pos)
                    elif self.current_tool == PolylineTool.ERASER:
                        self._erase_at(pos)
                elif event.button() == Qt.MouseButton.RightButton:
                    if self.current_tool == PolylineTool.POLYLINE:
                        self._finish_polyline()
        else:
            super().mousePressEvent(event)

    def mouseDoubleClickEvent(self, event: QMouseEvent):
        if self.ctrl_pressed and self.current_tool == PolylineTool.POLYLINE:
            if event.button() == Qt.MouseButton.LeftButton:
                self._finish_polyline()
                return
        super().mouseDoubleClickEvent(event)

    def mouseMoveEvent(self, event: QMouseEvent):
        pos = self.mapToScene(event.pos())

        # Rectangle erase preview
        if self._rect_erasing and self.shift_pressed:
            self._update_rect_preview(pos)

        # Node bbox preview
        if self._node_drawing and self.current_tool == PolylineTool.ADD_NODE:
            self._update_node_preview(pos)

        if self.current_tool == PolylineTool.ERASER and self.eraser_cursor:
            self.eraser_cursor.setPos(pos)

        if self.ctrl_pressed:
            if (
                self.current_tool == PolylineTool.POLYLINE
                and self.current_polyline_points
            ):
                self._update_preview_line(pos)

            if (
                self.current_tool == PolylineTool.ERASER
                and event.buttons() & Qt.MouseButton.LeftButton
            ):
                if 0 <= pos.x() < self.img_width and 0 <= pos.y() < self.img_height:
                    self._erase_at(pos)

        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event: QMouseEvent):
        if self._rect_erasing and event.button() == Qt.MouseButton.LeftButton:
            pos = self.mapToScene(event.pos())
            self._finish_rect_erase(pos)
            return
        if self._node_drawing and event.button() == Qt.MouseButton.LeftButton:
            pos = self.mapToScene(event.pos())
            self._finish_node_drawing(pos)
            return
        if self.current_tool == PolylineTool.ERASER:
            self._stop_erasing()
        super().mouseReleaseEvent(event)
