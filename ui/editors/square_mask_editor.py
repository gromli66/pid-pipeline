"""
Square Mask Editor — редактор масок с квадратами.

Используется для валидации junction/bridge масок.
Ctrl+ЛКМ: добавить квадрат, Ctrl+ПКМ: flood-fill удаление.
Клавиши 1/2: переключение класса (белая/красная маска).

Оптимизации vs прототип:
- numpy vectorized mask ↔ RGBA конверсии (~100x быстрее)
- Grayscale 8-bit подложка (28 MB vs 112 MB на 7000×4000)
"""

import json
import logging
import numpy as np
from pathlib import Path

from PySide6.QtWidgets import (
    QGraphicsView, QGraphicsScene, QGraphicsPixmapItem,
    QGraphicsRectItem,
)
from PySide6.QtGui import (
    QPixmap, QImage, QPainter, QColor, QPen, QBrush,
    QPainterPath, QWheelEvent, QMouseEvent, QKeyEvent,
)
from PySide6.QtCore import Qt, QRect, QRectF

from ui.editors.region_undo import DiffPatch, RectPatch
from ui.editors.revision_deque import RevisionDeque
from ui.editors.mask_prep import (
    qimage_to_bgra, bgra_to_qimage, mask_to_rgba,
    gray_f32, darken_gray8, gray8_to_qimage, gray8_to_bgra,
    read_coco, render_bbox_frames, save_png, stop_point,
)

logger = logging.getLogger(__name__)

# Значение по умолчанию. Держится в связке с растеризацией конвейера
# (configs/projects/*/thermohydraulics.yaml → junction.square_size, дефолты 15
# в трёх местах): «фикс 15» здесь верен, пока конфиг 15.
SQUARE_SIZE = 15
MAX_UNDO_STEPS = 50
#: Сторона плитки отображения масок — как у `polyline_mask_editor` (п. 48):
#: правка перекрашивает плитки под собой, а не перегоняет в QPixmap весь лист.
MASK_TILE_SIZE = 512

# Цвет пикселя маски в BGRA (порядок как у _qimage_to_numpy).
_CLASS_BGRA = {
    1: (255, 255, 255, 255),   # junction — белый
    2: (0, 0, 255, 255),       # bridge — красный
}


_qimage_to_numpy = qimage_to_bgra
_numpy_to_qimage = bgra_to_qimage


def _make_mask_rgba_fast(mask_qimage: QImage, color: QColor) -> QImage:
    """
    Бинарная маска → RGBA: чёрный→прозрачный, белый→color.
    Порог `mean>=128` считается как `B+G+R>=384` в uint16 (побайтно, п. 48).
    """
    return mask_to_rgba(mask_qimage, color.blue(), color.green(), color.red())


def _save_binary_mask_fast(mask_qimage: QImage, path: str):
    """
    RGBA маска → бинарный PNG (alpha > 128 → белый, иначе чёрный).
    Numpy vectorized: <0.1 сек на 7000×4000 (vs 35 сек в прототипе).
    """
    arr = _qimage_to_numpy(mask_qimage)  # (H, W, 4) BGRA
    alpha = arr[:, :, 3]

    # Бинарная маска
    binary = np.zeros((arr.shape[0], arr.shape[1], 4), dtype=np.uint8)
    white = alpha > 128
    binary[white, 0] = 255
    binary[white, 1] = 255
    binary[white, 2] = 255
    binary[white, 3] = 255
    # Чёрные пиксели: alpha=255 (не прозрачный)
    binary[~white, 3] = 255

    qimg = _numpy_to_qimage(binary)
    save_png(qimg, path)


def _make_grayscale_darkened(original: QImage, brightness: float = 0.4) -> QImage:
    """
    Original → grayscale → затемнение, ARGB32 (g, g, g, 255).

    Редактор сам этим больше не пользуется (подложка — `Format_Grayscale8`
    из кэша серого, п. 48); функция оставлена для `tools/` и тестов.
    """
    return bgra_to_qimage(gray8_to_bgra(darken_gray8(gray_f32(original), brightness)))


def _blob_boxes(mask_rgba: QImage) -> list[tuple]:
    """Рамки пятен маски (alpha > 128) — то же, что `_detect_blobs`."""
    arr = qimage_to_bgra(mask_rgba)
    binary = (arr[:, :, 3] > 128).astype(np.uint8)
    del arr
    return SquareMaskEditor._find_connected_components(binary)


def prepare_junction_load(
    original_path: str,
    mask1_path: str,
    mask2_path: str = "",
    skeleton_path: str = "",
    coco_path: str = "",
    brightness: float = 0.4,
    skeleton_color: QColor | None = None,
    should_stop=None,
) -> dict | None:
    """Вся тяжёлая подготовка вкладки «Перекрёстки» — без виджетов и `QPixmap`.

    Можно звать из потока загрузчика (п. 48): только `QImage`, `QPainter` по
    `QImage` и numpy; картинки — со своими буферами (`.copy()`).
    None — оригинал или маска перекрёстков не читаются (прежнее False).
    """
    original = QImage(original_path)
    if original.isNull():
        return None
    w, h = original.width(), original.height()
    skeleton_color = QColor(0, 255, 0) if skeleton_color is None else QColor(skeleton_color)
    data: dict = {"original_image": original, "img_width": w, "img_height": h,
                  "skeleton_color": skeleton_color}

    if coco_path and Path(coco_path).exists():
        coco = read_coco(coco_path)
        data["coco_annotations"] = coco.get("annotations", []) if coco else []
    else:
        data["coco_annotations"] = []

    if skeleton_path and Path(skeleton_path).exists():
        data["skel_raw"] = QImage(skeleton_path)
        data["skeleton_image"] = _make_mask_rgba_fast(data["skel_raw"], skeleton_color)
    else:
        data["skel_raw"] = None
        data["skeleton_image"] = None

    stop_point(should_stop, "маска перекрёстков")
    mask1_raw = QImage(mask1_path)
    if mask1_raw.isNull():
        return None
    data["mask1_image"] = _make_mask_rgba_fast(mask1_raw, QColor(255, 255, 255))
    del mask1_raw

    if mask2_path and Path(mask2_path).exists():
        mask2_raw = QImage(mask2_path)
        data["mask2_image"] = _make_mask_rgba_fast(mask2_raw, QColor(255, 0, 0))
        del mask2_raw
    else:
        mask2 = QImage(w, h, QImage.Format.Format_ARGB32)
        mask2.fill(QColor(0, 0, 0, 0))
        data["mask2_image"] = mask2

    stop_point(should_stop, "подложка")
    gray = gray_f32(original)
    data["gray"] = gray
    data["bg_brightness"] = brightness
    data["bg_image"] = gray8_to_qimage(darken_gray8(gray, brightness))

    if data["coco_annotations"]:
        data["bbox_frames"] = render_bbox_frames(w, h, data["coco_annotations"])

    stop_point(should_stop, "пятна")
    data["blob_boxes"] = [(cls, _blob_boxes(data[key]))
                          for cls, key in ((1, "mask1_image"), (2, "mask2_image"))]
    return data


def _scanline_components(binary: np.ndarray, min_size: int = 3) -> list[tuple]:
    """Connected component bounding boxes without scipy.
    Uses cv2 if available, otherwise pure numpy row-projection."""
    try:
        import cv2
        n, labels, stats, _ = cv2.connectedComponentsWithStats(binary, connectivity=8)
        bboxes = []
        for i in range(1, n):  # skip background
            x1 = int(stats[i, cv2.CC_STAT_LEFT])
            y1 = int(stats[i, cv2.CC_STAT_TOP])
            w = int(stats[i, cv2.CC_STAT_WIDTH])
            h = int(stats[i, cv2.CC_STAT_HEIGHT])
            if w >= min_size and h >= min_size:
                bboxes.append((x1, y1, x1 + w, y1 + h))
        return bboxes
    except ImportError:
        pass

    # Pure numpy fallback: project rows/cols to find bounding boxes of non-zero regions
    # Less accurate (merges close blobs) but works without dependencies
    rows = np.any(binary, axis=1)
    cols = np.any(binary, axis=0)
    if not rows.any():
        return []
    y1, y2 = np.where(rows)[0][[0, -1]]
    x1, x2 = np.where(cols)[0][[0, -1]]
    return [(int(x1), int(y1), int(x2 + 1), int(y2 + 1))]


class SquareMaskEditor(QGraphicsView):
    """
    Редактор масок с квадратами.

    Два класса (mask1=белый, mask2=красный):
    - Ctrl+ЛКМ: добавить квадрат текущего класса
    - Ctrl+ПКМ: flood-fill удаление (квадрат или маска)
    - 1/2: переключение класса
    - Ctrl+Z: undo
    - Ctrl+S: save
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
        self.skeleton_image: QImage | None = None
        self.mask1_image: QImage | None = None
        self.mask2_image: QImage | None = None
        # Кэш серого float32 и текущая затемнённость подложки (п. 48)
        self._gray: np.ndarray | None = None
        self._bg_brightness: float | None = None
        self._prepared: dict | None = None
        self.img_width = 0
        self.img_height = 0

        # Display items
        #: плитки отображения масок по классу: {cls: [row][col]} (п. 48)
        self._mask_tiles: dict[int, list[list[QGraphicsPixmapItem]]] = {1: [], 2: []}
        self.skeleton_item: QGraphicsPixmapItem | None = None
        self.bbox_frames_item: QGraphicsPixmapItem | None = None
        self.bg_item: QGraphicsPixmapItem | None = None

        # Скелет: исходник (для перекраски) и текущий цвет — меняются в «Вид»
        self._skel_raw: QImage | None = None
        self._skeleton_color = QColor(0, 255, 0)

        # COCO annotations (для рамок узлов оборудования)
        self.coco_annotations: list[dict] = []

        # Current class (1 = white/junction, 2 = red/bridge)
        self.current_class = 1

        # Squares overlay
        self.squares_white: list[QGraphicsRectItem] = []
        self.squares_red: list[QGraphicsRectItem] = []
        self.square_size = SQUARE_SIZE

        # Undo
        self.undo_stack: RevisionDeque = RevisionDeque(maxlen=MAX_UNDO_STEPS)

        # Setup view
        self.setRenderHint(QPainter.RenderHint.Antialiasing)
        self.setDragMode(QGraphicsView.DragMode.ScrollHandDrag)
        self.setTransformationAnchor(QGraphicsView.ViewportAnchor.AnchorUnderMouse)
        self.setResizeAnchor(QGraphicsView.ViewportAnchor.AnchorUnderMouse)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setBackgroundBrush(QBrush(QColor(30, 30, 30)))

        # Оптимизации отрисовки (аналогично polyline_mask_editor / ocr_binding_editor)
        self.setViewportUpdateMode(QGraphicsView.ViewportUpdateMode.SmartViewportUpdate)
        self.setOptimizationFlag(QGraphicsView.OptimizationFlag.DontAdjustForAntialiasing)

        self.ctrl_pressed = False
        self.status_callback = None

        # Shift+drag selection
        self._shift_pressed = False
        self._drag_start = None
        self._drag_rect_item = None

        # Blob tracking: list of (bbox, class, confirmed, rect_item)
        self._blobs: list[dict] = []  # {x1,y1,x2,y2, cls, confirmed, rect_item}

        # Центры квадратов — источник истины операции «изменить размер».
        # {1: [(x, y), ...], 2: [...]}; приходят из points_validated.json,
        # иначе из модельного points.json, иначе доопределяются экстрактором.
        self._points: dict[int, list[tuple[int, int]]] = {1: [], 2: []}
        # Последний применённый размер квадрата — с ним, а не с дефолтной 15,
        # экстрактор разбивает слипшиеся компоненты (см. point_extraction).
        self._applied_size: dict[int, int] = {1: SQUARE_SIZE, 2: SQUARE_SIZE}

        # Ctrl+S: сохранение — дело вкладки (ей известны пути и сервер).
        # Без колбэка шорткат ничего не делает (раньше save_masks() без путей
        # ронял PNG в CWD процесса, на сервер они не уходили).
        self.save_requested_callback = None

        # Placeholder
        self._show_placeholder()

    def _show_placeholder(self):
        self.scene.clear()
        text = self.scene.addText("Выберите диаграмму для валидации перекрёстков")
        text.setDefaultTextColor(QColor(150, 150, 150))

    # ==================== LOADING ====================

    def load_images(
        self,
        original_path: str,
        mask1_path: str,
        mask2_path: str = "",
        skeleton_path: str = "",
        coco_path: str = "",
    ) -> bool:
        """
        Загрузить изображения.

        Args:
            original_path: путь к оригиналу (подложка)
            mask1_path: junction_mask.png (белый)
            mask2_path: bridge_mask.png (красный, опционально)
            skeleton_path: skeleton.png (зелёный, опционально)
            coco_path: coco_validated.json (рамки узлов, опционально)
        """
        return self.load_prepared(prepare_junction_load(
            original_path, mask1_path, mask2_path, skeleton_path, coco_path,
            skeleton_color=self._skeleton_color))

    def load_prepared(self, data: dict | None) -> bool:
        """Собрать сцену из `prepare_junction_load` — только GUI-поток (п. 48)."""
        if data is None:
            return False
        self.original_image = data["original_image"]
        self.img_width = data["img_width"]
        self.img_height = data["img_height"]
        self.coco_annotations = data["coco_annotations"]
        self._skel_raw = data["skel_raw"]
        self.skeleton_image = data["skeleton_image"]
        if self._skel_raw is not None and data["skeleton_color"] != self._skeleton_color:
            # цвет скелета сменили, пока лист готовился в потоке
            self.skeleton_image = _make_mask_rgba_fast(self._skel_raw, self._skeleton_color)
        self.mask1_image = data["mask1_image"]
        self.mask2_image = data["mask2_image"]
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
            self.coco_annotations = coco_data.get("annotations", [])
            return True
        except Exception:
            self.coco_annotations = []
            return False

    def _render_bbox_frames(self) -> QImage:
        """Отрисовать рамки узлов из COCO (bbox/полигоны) красным контуром."""
        return render_bbox_frames(self.img_width, self.img_height, self.coco_annotations)

    def _setup_scene(self):
        self.scene.clear()
        self.squares_white.clear()
        self.squares_red.clear()
        self.undo_stack.clear()

        prep = self._prepared or {}

        # Z=0: Grayscale darkened background (Format_Grayscale8 — те же пиксели, п. 48)
        if "bg_image" in prep:
            bg = prep["bg_image"]
            self._bg_brightness = prep["bg_brightness"]
        else:
            bg = self._gray8_image(0.4)
        self.bg_item = QGraphicsPixmapItem(QPixmap.fromImage(bg))
        self.bg_item.setZValue(0)
        self.scene.addItem(self.bg_item)

        # Z=0.5: рамки узлов из COCO (красные контуры)
        if self.coco_annotations:
            bbox_img = (prep["bbox_frames"] if "bbox_frames" in prep
                        else self._render_bbox_frames())
            self.bbox_frames_item = QGraphicsPixmapItem(QPixmap.fromImage(bbox_img))
            self.bbox_frames_item.setZValue(0.5)
            self.scene.addItem(self.bbox_frames_item)
        else:
            self.bbox_frames_item = None

        # Z=1: Skeleton (green, 50%)
        if self.skeleton_image:
            self.skeleton_item = QGraphicsPixmapItem(
                QPixmap.fromImage(self.skeleton_image)
            )
            self.skeleton_item.setZValue(1)
            self.skeleton_item.setOpacity(0.5)
            self.scene.addItem(self.skeleton_item)

        # Z=2: Mask1 (white, 50%), Z=3: Mask2 (red, 50%) — плитками 512 (п. 48)
        self._build_mask_tiles(1, z=2)
        self._build_mask_tiles(2, z=3)

        self.setSceneRect(QRectF(0, 0, self.img_width, self.img_height))
        self.fitInView(self.sceneRect(), Qt.AspectRatioMode.KeepAspectRatio)

        # Найти пятна (blobs) на масках — посчитанные в потоке, если есть
        self._detect_blobs(prep.get("blob_boxes"))

    # ==================== EDITING ====================

    def _mask_of(self, cls: int) -> QImage:
        return self.mask1_image if cls == 1 else self.mask2_image

    def _build_mask_tiles(self, cls: int, z: float) -> None:
        """Сетка плиток маски класса (сцена только что очищена)."""
        ts = MASK_TILE_SIZE
        mask = self._mask_of(cls)
        rows = (self.img_height + ts - 1) // ts
        cols = (self.img_width + ts - 1) // ts
        grid = []
        for row in range(rows):
            line = []
            for col in range(cols):
                x0, y0 = col * ts, row * ts
                w = min(ts, self.img_width - x0)
                h = min(ts, self.img_height - y0)
                item = QGraphicsPixmapItem(QPixmap.fromImage(mask.copy(QRect(x0, y0, w, h))))
                item.setPos(x0, y0)
                item.setZValue(z)
                item.setOpacity(0.5)
                self.scene.addItem(item)
                line.append(item)
            grid.append(line)
        self._mask_tiles[cls] = grid

    def _update_mask_display(self, cls: int, rect=None) -> None:
        """Перекрасить плитки маски класса, задетые ``rect`` = (x1, y1, x2, y2)
        (полуинтервал); None — все."""
        grid = self._mask_tiles.get(cls) or []
        if not grid:
            return
        ts = MASK_TILE_SIZE
        rows, cols = len(grid), len(grid[0])
        if rect is None:
            r0, r1, c0, c1 = 0, rows - 1, 0, cols - 1
        else:
            x1, y1, x2, y2 = (int(v) for v in rect)
            if x2 <= x1 or y2 <= y1:
                return
            c0, c1 = max(0, x1 // ts), min(cols - 1, (x2 - 1) // ts)
            r0, r1 = max(0, y1 // ts), min(rows - 1, (y2 - 1) // ts)
        mask = self._mask_of(cls)
        for row in range(r0, r1 + 1):
            for col in range(c0, c1 + 1):
                x0, y0 = col * ts, row * ts
                w = min(ts, self.img_width - x0)
                h = min(ts, self.img_height - y0)
                grid[row][col].setPixmap(
                    QPixmap.fromImage(mask.copy(QRect(x0, y0, w, h))))

    def _update_mask1_display(self, rect=None):
        self._update_mask_display(1, rect)

    def _update_mask2_display(self, rect=None):
        self._update_mask_display(2, rect)

    def _gray8_image(self, brightness: float) -> QImage:
        """Затемнённая подложка `Format_Grayscale8` из кэша серого (считается раз)."""
        if self._gray is None:
            self._gray = gray_f32(self.original_image)
        self._bg_brightness = brightness
        return gray8_to_qimage(darken_gray8(self._gray, brightness))

    def set_background_darkness(self, darkness: float):
        """Затемнение фоновой подложки. darkness 0..1 (0 — оригинал, 1 — чёрный)."""
        if self.original_image is None or self.bg_item is None:
            return
        brightness = max(0.05, min(1.0, 1.0 - float(darkness)))
        if brightness == self._bg_brightness:
            return  # та же затемнённость — подложка уже такая (п. 48)
        self.bg_item.setPixmap(QPixmap.fromImage(self._gray8_image(brightness)))

    def set_skeleton_color(self, color: QColor):
        """Цвет отображения скелета труб."""
        self._skeleton_color = QColor(color)
        if self._skel_raw is None or self.skeleton_item is None:
            return
        self.skeleton_image = _make_mask_rgba_fast(self._skel_raw, self._skeleton_color)
        self.skeleton_item.setPixmap(QPixmap.fromImage(self.skeleton_image))

    def set_square_size(self, size: int):
        """Размер квадрата-КИСТИ (ставится по Ctrl+ЛКМ). Существующие пятна
        не трогает — для них есть apply_square_size."""
        self.square_size = max(3, size)

    def add_square(self, x: int, y: int):
        """Добавить квадрат текущего класса."""
        half = self.square_size // 2
        if self.current_class == 1:
            color = QColor(255, 255, 255, 127)
            squares_list = self.squares_white
        else:
            color = QColor(255, 0, 0, 127)
            squares_list = self.squares_red

        rect = QGraphicsRectItem(x - half, y - half, self.square_size, self.square_size)
        rect.setBrush(QBrush(color))
        rect.setPen(QPen(Qt.PenStyle.NoPen))
        rect.setZValue(4)
        self.scene.addItem(rect)
        squares_list.append(rect)
        self.undo_stack.append(("add_square", self.current_class, rect))
        self._update_status(f"Квадрат ({x}, {y})")

    def flood_fill_delete(self, x: int, y: int, threshold: int = 128) -> bool:
        """Ctrl+ПКМ удаление: все подтверждённые blobs, квадрат или маска."""
        # Проверяем: клик по любому confirmed blob → удалить ВСЕ confirmed
        for blob in self._blobs:
            if not blob["confirmed"]:
                continue
            if blob["x1"] <= x <= blob["x2"] and blob["y1"] <= y <= blob["y2"]:
                self._delete_all_confirmed_blobs()
                return True

        # Проверяем квадраты ОБОИХ классов
        for cls, squares_list in [(1, self.squares_white), (2, self.squares_red)]:
            for rect in squares_list:
                if rect.rect().contains(x, y):
                    self.scene.removeItem(rect)
                    squares_list.remove(rect)
                    self.undo_stack.append(("remove_square", cls, rect))
                    label = "junction" if cls == 1 else "bridge"
                    self._update_status(f"Квадрат {label} удалён")
                    return True

        # Flood-fill на маске — проверяем обе, начиная с той что непрозрачна
        for cls, mask in [(1, self.mask1_image), (2, self.mask2_image)]:
            if x < 0 or x >= self.img_width or y < 0 or y >= self.img_height:
                continue

            pixel = mask.pixelColor(x, y)
            if pixel.alpha() < threshold:
                continue

            # BFS flood fill: сначала собрать область (только чтение) —
            # visited не даёт вернуться в точку, поэтому порядок «собрать,
            # потом обнулить» даёт ту же область, что обнуление на ходу.
            visited = set()
            queue = [(x, y)]
            ptr = mask.constBits()
            bpl = mask.bytesPerLine()

            while queue:
                cx, cy = queue.pop()
                if (cx, cy) in visited:
                    continue
                if cx < 0 or cx >= self.img_width or cy < 0 or cy >= self.img_height:
                    continue

                idx = cy * bpl + cx * 4
                if ptr[idx + 3] < threshold:
                    continue

                visited.add((cx, cy))
                queue.extend([
                    (cx + 1, cy), (cx - 1, cy),
                    (cx, cy + 1), (cx, cy - 1),
                ])
            del ptr

            # Отмена — только bbox залитой области, не копия маски (п. 49)
            xs = [p[0] for p in visited]
            ys = [p[1] for p in visited]
            patch = RectPatch.grab(mask, min(xs), min(ys), max(xs) + 1, max(ys) + 1)
            self.undo_stack.append(("flood_fill", cls, patch))

            ptr = mask.bits()
            for cx, cy in visited:
                idx = cy * bpl + cx * 4
                ptr[idx] = ptr[idx + 1] = ptr[idx + 2] = ptr[idx + 3] = 0
            del ptr

            self._update_mask_display(
                cls, (min(xs), min(ys), max(xs) + 1, max(ys) + 1))

            label = "junction" if cls == 1 else "bridge"
            self._update_status(f"Удалено {len(visited)} px ({label})")
            return True

        self._update_status("Пустая область")
        return False

    # ==================== UNDO ====================

    def undo(self):
        if not self.undo_stack:
            self._update_status("Нечего отменять")
            return

        action = self.undo_stack.pop()
        try:
            self._check_undo_entry(action)
        except ValueError as exc:
            # Кусок от другого листа: не писать ничего, ни в одну маску
            logger.error(
                "SquareMaskEditor: отмена %r не применена, стек отмены (%d записей) "
                "сброшен; маски %d×%d: %s",
                action[0], len(self.undo_stack), self.mask1_image.width(),
                self.mask1_image.height(), exc,
            )
            self.undo_stack.clear()
            self._update_status("Отмена невозможна: лист сменился — история отмены сброшена")
            return
        if action[0] == "add_square":
            _, cls, rect = action
            self.scene.removeItem(rect)
            (self.squares_white if cls == 1 else self.squares_red).remove(rect)
            self._update_status("Undo: квадрат удалён")
        elif action[0] == "remove_square":
            _, cls, rect = action
            self.scene.addItem(rect)
            (self.squares_white if cls == 1 else self.squares_red).append(rect)
            self._update_status("Undo: квадрат восстановлен")
        elif action[0] == "flood_fill":
            _, cls, saved = action
            self._restore_mask(cls, saved)
            self._update_status("Undo: маска восстановлена")
        elif action[0] == "delete_blob":
            _, cls, saved, blob_data = action
            self._restore_mask(cls, saved)
            blob_data["rect_item"] = None
            blob_data["confirmed"] = True
            self._blobs.append(blob_data)
            self._draw_blob_highlight(blob_data)
            self._update_status("Undo: пятно восстановлено")
        elif action[0] == "resize_squares":
            _, saved1, saved2, rect_geoms, points, sizes = action
            self._restore_mask(1, saved1)
            self._restore_mask(2, saved2)
            # Геометрия свежепоставленных квадратов живёт отдельно от масок —
            # снимка масок для отмены недостаточно.
            for rect, geom in rect_geoms:
                rect.setRect(geom)
            self._points = {c: list(v) for c, v in points.items()}
            self._applied_size = dict(sizes)
            self._redetect_blobs()
            self._update_status("Undo: размер квадратов восстановлен")
        elif action[0] == "delete_all_blobs":
            _, saved1, saved2, blobs_data = action
            self._restore_mask(1, saved1)
            self._restore_mask(2, saved2)
            for bd in blobs_data:
                bd["rect_item"] = None
                bd["confirmed"] = True
                self._blobs.append(bd)
                self._draw_blob_highlight(bd)
            self._update_status(f"Undo: {len(blobs_data)} пятен восстановлено")

    def _check_undo_entry(self, action) -> None:
        """ValueError, если кусок записи снят не с текущих масок. Проверка
        ДО любой записи — у resize/delete_all кусков два, и частичная
        отмена (одна маска вернулась, другая нет) хуже отказа."""
        kind = action[0]
        if kind in ("flood_fill", "delete_blob"):
            pairs = [(action[1], action[2])]
        elif kind in ("resize_squares", "delete_all_blobs"):
            pairs = [(1, action[1]), (2, action[2])]
        else:
            return
        for cls, saved in pairs:
            if saved is not None and not isinstance(saved, QImage):
                saved.check(self.mask1_image if cls == 1 else self.mask2_image)

    def _restore_mask(self, cls: int, saved):
        """Вернуть маску класса из записи отмены.

        ``saved`` — полный снимок QImage (старый формат записи), кусок из
        region_undo (пишется в текущую маску на месте, п. 49) или None
        (действие эту маску не меняло).
        """
        if isinstance(saved, QImage):
            if cls == 1:
                self.mask1_image = saved
            else:
                self.mask2_image = saved
        elif saved is not None:
            saved.restore(self.mask1_image if cls == 1 else self.mask2_image)
        if cls == 1:
            self._update_mask1_display()
        else:
            self._update_mask2_display()

    # ==================== SAVE ====================

    def masks_for_save(self) -> tuple[QImage, QImage] | None:
        """Маски с вмерженными квадратами — ровно то, что уходит в файлы.

        Только GUI-поток (читает квадраты сцены); результат — СВОИ картинки
        (копии по записи), их можно кодировать в рабочем потоке (п. 48).
        Маски редактора не меняются: раньше квадраты впекались в них на
        месте мимо стека отмены. None — листа нет.
        """
        if not self.original_image:
            return None
        return (self._with_squares(self.mask1_image, self.squares_white),
                self._with_squares(self.mask2_image, self.squares_red))

    @staticmethod
    def _with_squares(mask: QImage, squares) -> QImage:
        """Маска с квадратами-кистями поверх — в КОПИИ: сохранение маски
        редактора не меняет (red-team п. 49), копию можно кодировать в рабочем
        потоке (п. 48). Без квадратов — неглубокая копия (копия по записи)."""
        out = QImage(mask) if not squares else mask.copy()
        for rect in squares:
            painter = QPainter(out)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QBrush(QColor(255, 255, 255, 255)))
            r = rect.rect()
            painter.drawRect(int(r.x()), int(r.y()), int(r.width()), int(r.height()))
            painter.end()
        return out

    @staticmethod
    def write_masks(masks: tuple[QImage, QImage], mask1_path, mask2_path) -> None:
        """Бинарные PNG из `masks_for_save()`; любой поток; OSError при отказе."""
        _save_binary_mask_fast(masks[0], str(mask1_path))
        _save_binary_mask_fast(masks[1], str(mask2_path))

    def save_masks(self, mask1_path: str = "", mask2_path: str = ""):
        """
        Сохранить маски с вмерженными квадратами (синхронно, в этом потоке).

        Returns:
            (mask1_path, mask2_path) или None, если листа нет
        Raises:
            OSError: PNG не записан.
        """
        masks = self.masks_for_save()
        if masks is None:
            self._update_status("Нечего сохранять")
            return None

        p1 = mask1_path or "junction_mask_validated.png"
        p2 = mask2_path or "bridge_mask_validated.png"
        self.write_masks(masks, p1, p2)

        self._update_status(f"Сохранено: {Path(p1).name}, {Path(p2).name}")
        return (p1, p2)


    # ==================== EVENTS ====================

    def _update_status(self, msg: str):
        if self.status_callback:
            self.status_callback(msg)

    def wheelEvent(self, event: QWheelEvent):
        factor = 1.15 if event.angleDelta().y() > 0 else 1 / 1.15
        self.scale(factor, factor)

    def keyPressEvent(self, event: QKeyEvent):
        if event.key() == Qt.Key.Key_Control:
            self.ctrl_pressed = True
            self.setDragMode(QGraphicsView.DragMode.NoDrag)
            self.setCursor(Qt.CursorShape.CrossCursor)
        elif event.key() == Qt.Key.Key_Shift:
            self._shift_pressed = True
            self.setDragMode(QGraphicsView.DragMode.NoDrag)
            self.setCursor(Qt.CursorShape.CrossCursor)
        elif event.key() == Qt.Key.Key_Escape:
            self._cancel_drag_rect()
        elif event.key() == Qt.Key.Key_1:
            self.current_class = 1
            self._update_status("Класс: белая (junction)")
        elif event.key() == Qt.Key.Key_2:
            self.current_class = 2
            self._update_status("Класс: красная (bridge)")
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
            if not self._shift_pressed:
                self.setDragMode(QGraphicsView.DragMode.ScrollHandDrag)
                self.setCursor(Qt.CursorShape.ArrowCursor)
        elif event.key() == Qt.Key.Key_Shift:
            self._shift_pressed = False
            if not self.ctrl_pressed:
                self.setDragMode(QGraphicsView.DragMode.ScrollHandDrag)
                self.setCursor(Qt.CursorShape.ArrowCursor)
        else:
            super().keyReleaseEvent(event)

    def mousePressEvent(self, event: QMouseEvent):
        if self._shift_pressed and self.original_image and event.button() == Qt.MouseButton.LeftButton:
            # Начать обводку прямоугольника
            pos = self.mapToScene(event.pos())
            x, y = int(pos.x()), int(pos.y())
            if 0 <= x < self.img_width and 0 <= y < self.img_height:
                self._drag_start = (x, y)
                # Предпросмотр
                color = QColor(255, 255, 255, 80) if self.current_class == 1 else QColor(255, 0, 0, 80)
                border = QColor(255, 255, 255, 200) if self.current_class == 1 else QColor(255, 0, 0, 200)
                self._drag_rect_item = QGraphicsRectItem(x, y, 0, 0)
                self._drag_rect_item.setBrush(QBrush(color))
                self._drag_rect_item.setPen(QPen(border, 1, Qt.PenStyle.DashLine))
                self._drag_rect_item.setZValue(10)
                self.scene.addItem(self._drag_rect_item)
            event.accept()
            return
        if self.ctrl_pressed and self.original_image:
            pos = self.mapToScene(event.pos())
            x, y = int(pos.x()), int(pos.y())
            if 0 <= x < self.img_width and 0 <= y < self.img_height:
                if event.button() == Qt.MouseButton.LeftButton:
                    self.add_square(x, y)
                elif event.button() == Qt.MouseButton.RightButton:
                    self.flood_fill_delete(x, y)
        else:
            super().mousePressEvent(event)

    def mouseMoveEvent(self, event: QMouseEvent):
        if self._drag_start and self._drag_rect_item:
            pos = self.mapToScene(event.pos())
            x, y = int(pos.x()), int(pos.y())
            sx, sy = self._drag_start
            rx = min(sx, x)
            ry = min(sy, y)
            rw = abs(x - sx)
            rh = abs(y - sy)
            self._drag_rect_item.setRect(rx, ry, rw, rh)
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event: QMouseEvent):
        if self._drag_start and self._drag_rect_item and event.button() == Qt.MouseButton.LeftButton:
            # Завершить обводку — создать финальный прямоугольник
            r = self._drag_rect_item.rect()
            self.scene.removeItem(self._drag_rect_item)
            self._drag_rect_item = None
            self._drag_start = None

            # Выделить пятна, попавшие в рамку
            if r.width() >= 3 and r.height() >= 3:
                self._select_blobs_in_rect(r)
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def _cancel_drag_rect(self):
        """Отменить текущую обводку и снять все выделения."""
        if self._drag_rect_item:
            self.scene.removeItem(self._drag_rect_item)
            self._drag_rect_item = None
        self._drag_start = None
        # Снять все жёлтые рамки
        count = 0
        for blob in self._blobs:
            if blob["confirmed"]:
                self._remove_blob_highlight(blob)
                count += 1
        if count:
            self._update_status(f"Снято выделение с {count} пятен")
        else:
            self._update_status("Обводка отменена")

    # ==================== BLOB DETECTION ====================

    def _detect_blobs(self, boxes_by_cls=None):
        """Найти связные компоненты (пятна) на масках, создать bbox'ы.

        `boxes_by_cls` — [(cls, рамки)], посчитанные `prepare_junction_load`
        в потоке загрузчика по тем же маскам (п. 48); без них — счёт здесь.
        """
        self._blobs.clear()
        if boxes_by_cls is None:
            boxes_by_cls = [(cls, _blob_boxes(mask))
                            for cls, mask in [(1, self.mask1_image), (2, self.mask2_image)]
                            if mask is not None]
        for cls, blobs in boxes_by_cls:
            for x1, y1, x2, y2 in blobs:
                # Минимальный размер
                if (x2 - x1) < 3 or (y2 - y1) < 3:
                    continue
                self._blobs.append({
                    "x1": x1, "y1": y1, "x2": x2, "y2": y2,
                    "cls": cls,
                    "confirmed": False,
                    "rect_item": None,
                })
        self._update_status(f"Найдено {len(self._blobs)} пятен (junction + bridge)")

    def _redetect_blobs(self):
        """Пере-детектить blob'ы из текущего состояния масок.
        Убирает рамки старых, строит новый список."""
        # Убрать все highlight'ы
        for blob in self._blobs:
            if blob["rect_item"]:
                self.scene.removeItem(blob["rect_item"])
                blob["rect_item"] = None
        self._blobs.clear()
        # Детектить заново
        self._detect_blobs()

    @staticmethod
    def _labeled_components(binary: np.ndarray):
        """(labels, {bbox: label}) — та же разметка, что у _find_connected_components.

        Порядок предпочтения библиотек обязан совпадать с ним: у scipy.label
        связность по умолчанию 4, у cv2 здесь 8 — разойдясь, мы получили бы
        bbox'ы, для которых нет метки.
        """
        try:
            from scipy.ndimage import label, find_objects
            labeled, _n = label(binary)
            index = {}
            for i, slc in enumerate(find_objects(labeled), start=1):
                if slc is None:
                    continue
                index[(slc[1].start, slc[0].start, slc[1].stop, slc[0].stop)] = i
            return labeled, index
        except ImportError:
            pass
        import cv2
        n, labeled, stats, _c = cv2.connectedComponentsWithStats(binary, connectivity=8)
        index = {}
        for i in range(1, n):
            x1 = int(stats[i, cv2.CC_STAT_LEFT])
            y1 = int(stats[i, cv2.CC_STAT_TOP])
            index[(x1, y1,
                   x1 + int(stats[i, cv2.CC_STAT_WIDTH]),
                   y1 + int(stats[i, cv2.CC_STAT_HEIGHT]))] = i
        return labeled, index

    @staticmethod
    def _find_connected_components(binary: np.ndarray) -> list[tuple]:
        """Найти bbox связных компонентов. Возвращает [(x1,y1,x2,y2), ...]."""
        try:
            from scipy.ndimage import label, find_objects
            labeled, n = label(binary)
            bboxes = []
            for slc in find_objects(labeled):
                if slc is None:
                    continue
                y1, y2 = slc[0].start, slc[0].stop
                x1, x2 = slc[1].start, slc[1].stop
                bboxes.append((x1, y1, x2, y2))
            return bboxes
        except ImportError:
            # Fallback без scipy: простой scanline
            return _scanline_components(binary)

    def _select_blobs_in_rect(self, rect: QRectF):
        """Выделить пятна, bbox которых пересекается с rect."""
        rx1, ry1 = rect.x(), rect.y()
        rx2, ry2 = rx1 + rect.width(), ry1 + rect.height()
        count = 0
        for blob in self._blobs:
            # Проверить пересечение
            if (blob["x1"] < rx2 and blob["x2"] > rx1
                    and blob["y1"] < ry2 and blob["y2"] > ry1):
                if not blob["confirmed"]:
                    blob["confirmed"] = True
                    self._draw_blob_highlight(blob)
                    count += 1
        self._update_status(f"Выделено {count} пятен")

    def _draw_blob_highlight(self, blob: dict):
        """Нарисовать жёлтую рамку вокруг подтверждённого пятна."""
        if blob["rect_item"]:
            return  # уже нарисована
        x1, y1, x2, y2 = blob["x1"], blob["y1"], blob["x2"], blob["y2"]
        pad = 2
        rect = QGraphicsRectItem(x1 - pad, y1 - pad, x2 - x1 + pad*2, y2 - y1 + pad*2)
        rect.setBrush(QBrush(Qt.NoBrush))
        rect.setPen(QPen(QColor(255, 215, 0, 220), 2))  # золотой
        rect.setZValue(5)
        self.scene.addItem(rect)
        blob["rect_item"] = rect

    def _remove_blob_highlight(self, blob: dict):
        """Убрать жёлтую рамку."""
        if blob["rect_item"]:
            self.scene.removeItem(blob["rect_item"])
            blob["rect_item"] = None
        blob["confirmed"] = False

    def _delete_all_confirmed_blobs(self):
        """Удалить ВСЕ подтверждённые пятна с масок."""
        confirmed = [b for b in self._blobs if b["confirmed"]]
        if not confirmed:
            return

        # Данные пятен для undo — до снятия подсветки (она сбрасывает confirmed)
        blobs_data = [b.copy() for b in confirmed]

        # Очистить пиксели для каждого blob
        arr1 = _qimage_to_numpy(self.mask1_image)
        arr2 = _qimage_to_numpy(self.mask2_image)

        for blob in confirmed:
            x1, y1, x2, y2 = blob["x1"], blob["y1"], blob["x2"], blob["y2"]
            if blob["cls"] == 1:
                arr1[y1:y2, x1:x2, :] = 0
            else:
                arr2[y1:y2, x1:x2, :] = 0
            self._remove_blob_highlight(blob)

        # Undo (одна операция) — только изменённые пиксели обеих масок (п. 49)
        self.undo_stack.append((
            "delete_all_blobs",
            DiffPatch.capture(self.mask1_image, arr1),
            DiffPatch.capture(self.mask2_image, arr2),
            blobs_data,
        ))

        self.mask1_image = _numpy_to_qimage(arr1)
        self.mask2_image = _numpy_to_qimage(arr2)
        self._update_mask1_display()
        self._update_mask2_display()

        # Убрать из списка
        self._blobs = [b for b in self._blobs if not b["confirmed"]]

        # Пере-детектить blob'ы (старые bbox могут быть пустыми)
        self._redetect_blobs()

        self._update_status(f"Удалено {len(confirmed)} пятен")

    # ==================== РАЗМЕР КВАДРАТОВ ====================

    def load_points(self, data: dict):
        """Загрузить центры из points-файла ({junctions:[...], bridges:[...]}).

        Точки — [x, y] или {x, y}; необязательное поле size запоминается как
        последний применённый размер класса.
        """
        for cls, key in ((1, "junctions"), (2, "bridges")):
            pts = []
            for p in (data.get(key) or []):
                if isinstance(p, dict):
                    x, y, size = p.get("x"), p.get("y"), p.get("size")
                else:
                    if not p or len(p) < 2:
                        continue
                    x, y, size = p[0], p[1], None
                if x is None or y is None:
                    continue
                pts.append((int(x), int(y)))
                if size:
                    self._applied_size[cls] = max(3, int(size))
            self._points[cls] = pts

    def export_points(self) -> dict:
        """Центры для сохранения: {"junctions": [{x,y,size}], "bridges": [...]}.

        size хранится, потому что оператор может применить разный размер к
        разным наборам, а при следующем открытии экстрактору нужен именно
        последний применённый (с дефолтной 15 он не разберёт ужатые квадраты).
        """
        out = {}
        for cls, key in ((1, "junctions"), (2, "bridges")):
            size = self._applied_size[cls]
            out[key] = [{"x": int(x), "y": int(y), "size": int(size)}
                        for x, y in self._points[cls]]
        return out

    def _blob_component(self, blob: dict, labels, index):
        """(маска компоненты в bbox пятна, x1, y1) или None."""
        key = (blob["x1"], blob["y1"], blob["x2"], blob["y2"])
        lbl = index.get(key)
        if lbl is None:
            return None
        sub = labels[blob["y1"]:blob["y2"], blob["x1"]:blob["x2"]]
        return (sub == lbl).astype(np.uint8) * 255, blob["x1"], blob["y1"]

    def _centers_of_component(self, comp: np.ndarray, x0: int, y0: int,
                              cls: int, bbox: tuple) -> list[tuple[int, int]]:
        """Центры квадратов внутри компоненты.

        Правило выбора: точка модели выигрывает ТОЛЬКО для merged-компонент.
        Для одиночного квадрата центроид пятна надёжнее устаревшей точки —
        оператор мог передвинуть квадрат.
        """
        try:
            from modules.junction_segmentation.point_extraction import (
                extract_points_from_mask,
            )
        except ImportError:
            # cv2 недоступен — фолбэк на центр bbox (одна точка на компоненту)
            return [((bbox[0] + bbox[2]) // 2, (bbox[1] + bbox[3]) // 2)]

        pts, summary = extract_points_from_mask(
            comp, merged_square_size=self._applied_size[cls]
        )
        if summary.get("merged"):
            x1, y1, x2, y2 = bbox
            saved = [(x, y) for x, y in self._points[cls]
                     if x1 <= x < x2 and y1 <= y < y2]
            if saved:
                return saved
        return [(x + x0, y + y0) for x, y in pts]

    @staticmethod
    def _paint_square(arr: np.ndarray, cx: int, cy: int, size: int, cls: int):
        """Нарисовать квадрат size×size с центром (cx, cy) в BGRA-массиве."""
        h, w = arr.shape[:2]
        half = size // 2
        y1, y2 = max(0, cy - half), min(h, cy - half + size)
        x1, x2 = max(0, cx - half), min(w, cx - half + size)
        if y2 <= y1 or x2 <= x1:
            return
        arr[y1:y2, x1:x2] = _CLASS_BGRA[cls]

    def apply_square_size(self, size: int, only_selected: bool | None = None) -> int:
        """Пересобрать квадраты под новый размер. Returns число изменённых пятен.

        Правило операции: есть выделение — меняем выделенные; нет выделения —
        все пятна ТЕКУЩЕГО класса (подтверждение спрашивает вкладка).

        Механика (важно, оба шага обязательны):
          1. стереть по СВЯЗНОЙ КОМПОНЕНТЕ, не по bbox — у L-образных клякс
             bbox'ы соседних компонент перекрываются, и стирание по bbox
             уничтожило бы чужие пиксели, которые никто не перерисует;
          2. нарисовать заново квадраты size×size ПО ЦЕНТРАМ — только это
             разъединяет слипшиеся при сжатии и сохраняет квадратность.

        Свежепоставленные квадраты (QGraphicsRectItem) Shift-выделение не видит
        никогда, поэтому ветка «все пятна класса» меняет и их.
        """
        if self.mask1_image is None:
            return 0
        size = max(3, int(size))
        confirmed = [b for b in self._blobs if b["confirmed"]]
        if only_selected is None:
            only_selected = bool(confirmed)

        if only_selected:
            targets = confirmed
            classes = sorted({b["cls"] for b in targets})
            rects = []
        else:
            classes = [self.current_class]
            targets = [b for b in self._blobs if b["cls"] == self.current_class]
            rects = (self.squares_white if self.current_class == 1
                     else self.squares_red)
        if not targets and not rects:
            self._update_status("Нечего изменять")
            return 0

        # Undo: обе маски + геометрия свежепоставленных квадратов + центры.
        # Снимка масок недостаточно — rect-итемы живут отдельно от масок.
        # Маски — кусками (DiffPatch по классу, п. 49): слоты 1 и 2 записи
        # заполняются в цикле ниже до замены маски; None — класс не менялся.
        # Запись встаёт в стек сразу (как раньше) — список, чтобы заполнить.
        undo_entry = [
            "resize_squares",
            None, None,
            [(r, QRectF(r.rect())) for r in rects],
            {c: list(self._points[c]) for c in (1, 2)},
            dict(self._applied_size),
        ]
        self.undo_stack.append(undo_entry)

        changed = 0
        for cls in classes:
            mask = self.mask1_image if cls == 1 else self.mask2_image
            arr = _qimage_to_numpy(mask)
            binary = (arr[:, :, 3] > 128).astype(np.uint8)
            labels, index = self._labeled_components(binary)

            centers: list[tuple[int, int]] = []
            for blob in [b for b in targets if b["cls"] == cls]:
                comp = self._blob_component(blob, labels, index)
                if comp is None:
                    continue
                comp_mask, x0, y0 = comp
                bbox = (blob["x1"], blob["y1"], blob["x2"], blob["y2"])
                centers.extend(self._centers_of_component(comp_mask, x0, y0, cls, bbox))
                # стереть ТОЛЬКО пиксели этой компоненты
                region = arr[blob["y1"]:blob["y2"], blob["x1"]:blob["x2"]]
                region[comp_mask > 0] = 0
                changed += 1

            for cx, cy in centers:
                self._paint_square(arr, int(cx), int(cy), size, cls)

            undo_entry[cls] = DiffPatch.capture(mask, arr)
            new_mask = _numpy_to_qimage(arr)
            if cls == 1:
                self.mask1_image = new_mask
                self._update_mask1_display()
            else:
                self.mask2_image = new_mask
                self._update_mask2_display()
            self._applied_size[cls] = size

        # Свежепоставленные квадраты — тем же размером вокруг их центров
        for rect in rects:
            r = rect.rect()
            cx, cy = r.center().x(), r.center().y()
            rect.setRect(cx - size / 2.0, cy - size / 2.0, size, size)
            changed += 1

        # self.square_size (размер КИСТИ) намеренно не трогаем: слайдер кисти
        # остаётся отдельным регулятором, у него свой потолок 15.
        self._redetect_blobs()
        self._resync_points()
        self._update_status(f"Размер {size}px применён к {changed} объектам")
        return changed

    def _resync_points(self):
        """Пере-сопоставить центры с пятнами после _redetect_blobs.

        Идемпотентность операции держится только на НЕЗАВИСИМОМ списке
        центров: _redetect_blobs строит _blobs с нуля (и сбрасывает
        confirmed — выделение после операции пропадает, повторное применение
        требует новой обводки).
        """
        for cls in (1, 2):
            mask = self.mask1_image if cls == 1 else self.mask2_image
            if mask is None:
                continue
            arr = _qimage_to_numpy(mask)
            binary = (arr[:, :, 3] > 128).astype(np.uint8)
            labels, index = self._labeled_components(binary)
            pts: list[tuple[int, int]] = []
            for blob in [b for b in self._blobs if b["cls"] == cls]:
                comp = self._blob_component(blob, labels, index)
                if comp is None:
                    continue
                comp_mask, x0, y0 = comp
                bbox = (blob["x1"], blob["y1"], blob["x2"], blob["y2"])
                pts.extend(self._centers_of_component(comp_mask, x0, y0, cls, bbox))
            self._points[cls] = pts

    def ensure_points(self):
        """Доопределить центры из масок там, где их не дали файлы."""
        if not self._points[1] and not self._points[2]:
            self._resync_points()

    def _delete_blob(self, blob: dict):
        """Удалить подтверждённое пятно с маски (flood-fill в bbox)."""
        cls = blob["cls"]
        mask = self.mask1_image if cls == 1 else self.mask2_image

        # Очистить пиксели маски внутри bbox
        x1, y1, x2, y2 = blob["x1"], blob["y1"], blob["x2"], blob["y2"]

        # Сохранить для undo — только bbox пятна, не копия маски (п. 49)
        self.undo_stack.append(
            ("delete_blob", cls, RectPatch.grab(mask, x1, y1, x2, y2), blob.copy())
        )
        arr = _qimage_to_numpy(mask)
        arr[y1:y2, x1:x2, :] = 0  # прозрачный
        new_mask = _numpy_to_qimage(arr)

        if cls == 1:
            self.mask1_image = new_mask
        else:
            self.mask2_image = new_mask
        self._update_mask_display(cls, (x1, y1, x2, y2))

        # Убрать рамку и пометить как удалённый
        self._remove_blob_highlight(blob)
        self._blobs.remove(blob)
        self._redetect_blobs()

        label = "junction" if cls == 1 else "bridge"
        self._update_status(f"Удалено пятно {label} ({x2-x1}×{y2-y1})")
