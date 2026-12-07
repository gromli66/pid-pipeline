"""Отмена кусками: в стеке отмены — изменённые пиксели, а не копия листа (п. 49).

Раньше каждое действие в редакторах рамки и масок клало в стек полную
глубокую копию листа ARGB32: на рамке +105 МБ на действие (замер), на A0 —
до ~17 ГБ за 30 шагов (оценка) → клиент падал по памяти. Здесь три вида
«куска», все — старые байты, которые при отмене пишутся обратно В ТОТ ЖЕ
QImage (формат и размер обязаны совпадать — отмена идёт строго LIFO, так что
текущая картинка равна той, что получилась сразу после действия):

* ``RectPatch`` — старые байты прямоугольника, когда область известна заранее
  (удаление пятна, заливка, прямоугольный ластик, полосы обрезки);
* ``TilePatch`` — ленивый набор плиток для мазка ластика: плитка снимается
  при первом касании, дальше мазок её не трогает;
* ``DiffPatch`` — старые пиксели там, где старая и новая картинка различаются
  (полигон рамки, бокс, «изменить размер», «удалить все»): маска различий
  упакована ``np.packbits`` полосами по строкам, старые пиксели — только
  в изменённых точках.

Оси: снаружи — прямоугольники ``(x1, y1, x2, y2)`` (полуинтервалы),
внутри — numpy ``[y, x]``.

Каждый кусок помнит геометрию листа, с которого снят (ширина, высота, байт
на пиксель), и ``restore`` в лист другой геометрии отказывает ValueError ДО
записи (red-team п. 49): иначе кусок старого листа молча лёг бы в новый, а
у TilePatch/DiffPatch — частично. Полная копия листа такой ошибки не знала:
она заменяла картинку целиком.

Инвариант, на котором держится отмена кусками: всё, что меняет картинку,
идёт через стек отмены. Изменение мимо стека (сохранение «на месте», впёк
полилиний без записи) кусок не затрёт — это обязанность редакторов.
"""

from __future__ import annotations

import numpy as np
from PySide6.QtGui import QImage

#: Высота полосы строк для DiffPatch: держит временную bool-маску сравнения
#: малой (256 × 14 000 × 4 ≈ 14 МБ на A0), а не размером в лист.
DIFF_BAND_ROWS = 256

#: Сторона плитки TilePatch: 256×256×4 = 256 КБ на плитку.
STROKE_TILE = 256


def _bytes_per_pixel(img: QImage) -> int:
    depth = img.depth()
    if depth % 8:
        raise ValueError(f"region_undo: формат {img.format()} с глубиной {depth} бит "
                         f"не кратен байту — кусочная отмена не применима")
    return depth // 8


def image_view(img: QImage, writable: bool) -> np.ndarray:
    """numpy-вид (H, W, bpp) на пиксели QImage БЕЗ копии.

    ``writable=True`` берёт ``bits()`` — Qt отделяет (detach) общий буфер,
    так что запись не заденет неявно разделённые копии. Вид живёт, пока жив
    QImage и пока его не пересоздали — держать только локально.
    """
    h, w = img.height(), img.width()
    bpp = _bytes_per_pixel(img)
    bpl = img.bytesPerLine()
    buf = img.bits() if writable else img.constBits()
    flat = np.frombuffer(buf, dtype=np.uint8, count=bpl * h).reshape(h, bpl)
    return flat[:, : w * bpp].reshape(h, w, bpp)


def _geometry(img: QImage) -> tuple[int, int, int]:
    return img.width(), img.height(), _bytes_per_pixel(img)


def _check_geometry(src: tuple[int, int, int], img: QImage, what: str) -> None:
    dst = (img.width(), img.height(), img.depth() // 8 if img.depth() % 8 == 0 else -1)
    if dst != src:
        raise ValueError(
            f"region_undo: {what} снят с листа {src[0]}×{src[1]} ({src[2]} Б/px), "
            f"а пишется в {dst[0]}×{dst[1]} ({dst[2]} Б/px) — лист сменили мимо "
            f"стека отмены, запись не применена"
        )


def _clamp_rect(img: QImage, x1: int, y1: int, x2: int, y2: int):
    w, h = img.width(), img.height()
    x1, x2 = max(0, min(int(x1), w)), max(0, min(int(x2), w))
    y1, y2 = max(0, min(int(y1), h)), max(0, min(int(y2), h))
    if x2 <= x1 or y2 <= y1:
        return None
    return x1, y1, x2, y2


class RectPatch:
    """Старые байты прямоугольника ``[y1:y2, x1:x2]``."""

    __slots__ = ("x", "y", "data", "src")

    def __init__(self, x: int, y: int, data: np.ndarray,
                 src: tuple[int, int, int] | None = None):
        self.x, self.y, self.data = x, y, data
        #: (ширина, высота, Б/px) листа, с которого снят кусок
        self.src = src

    @classmethod
    def grab(cls, img: QImage, x1: int, y1: int, x2: int, y2: int) -> "RectPatch | None":
        r = _clamp_rect(img, x1, y1, x2, y2)
        if r is None:
            return None
        x1, y1, x2, y2 = r
        return cls(x1, y1, image_view(img, writable=False)[y1:y2, x1:x2].copy(),
                   _geometry(img))

    def bbox(self) -> tuple[int, int, int, int]:
        h, w = self.data.shape[:2]
        return self.x, self.y, self.x + w, self.y + h

    def check(self, img: QImage) -> None:
        """ValueError, если ``img`` — не тот лист, с которого снят кусок."""
        if self.src is not None:
            _check_geometry(self.src, img, "RectPatch")
            return
        h, w = self.data.shape[:2]
        bpp = self.data.shape[2]
        if (self.x + w > img.width() or self.y + h > img.height()
                or img.depth() != bpp * 8):
            raise ValueError(
                f"region_undo: RectPatch {w}×{h} в ({self.x}, {self.y}), {bpp} Б/px "
                f"не помещается в лист {img.width()}×{img.height()} "
                f"({img.depth()} бит) — запись не применена")

    def restore(self, img: QImage) -> None:
        self.check(img)
        h, w = self.data.shape[:2]
        image_view(img, writable=True)[self.y:self.y + h, self.x:self.x + w] = self.data

    @property
    def nbytes(self) -> int:
        return int(self.data.nbytes)


class TilePatch:
    """Набор плиток, снятых до первого касания (мазок ластика)."""

    __slots__ = ("tile", "tiles", "src")

    def __init__(self, tile: int = STROKE_TILE):
        self.tile = int(tile)
        self.tiles: dict[tuple[int, int], RectPatch] = {}
        self.src: tuple[int, int, int] | None = None

    def grab(self, img: QImage, x1: int, y1: int, x2: int, y2: int) -> None:
        """Снять ещё не снятые плитки, пересекающие ``[x1, x2) × [y1, y2)``."""
        if self.src is None:
            self.src = _geometry(img)
        else:
            _check_geometry(self.src, img, "TilePatch.grab")
        r = _clamp_rect(img, x1, y1, x2, y2)
        if r is None:
            return
        x1, y1, x2, y2 = r
        t = self.tile
        for row in range(y1 // t, (y2 - 1) // t + 1):
            for col in range(x1 // t, (x2 - 1) // t + 1):
                if (row, col) in self.tiles:
                    continue
                p = RectPatch.grab(img, col * t, row * t, (col + 1) * t, (row + 1) * t)
                if p is not None:
                    self.tiles[(row, col)] = p

    def grab_segment(self, img: QImage, x0: float, y0: float,
                     x1: float, y1: float, pad: float) -> None:
        """Снять плитки коридора шириной ``2*pad`` вокруг отрезка.

        Отрезок проходится с шагом в полплитки; точка отрезка не дальше
        полшага от отсчёта, поэтому коробка ``отсчёт ± (pad + шаг/2)``
        накрывает круг радиуса ``pad`` вокруг любой его точки. Длинная
        диагональ даёт коридор плиток, а не bbox во весь лист.
        """
        step = max(1.0, self.tile / 2.0)
        length = float(np.hypot(x1 - x0, y1 - y0))
        n = int(np.ceil(length / step))
        r = pad + step / 2.0 + 1.0
        for i in range(n + 1):
            f = i / n if n else 0.0
            cx, cy = x0 + (x1 - x0) * f, y0 + (y1 - y0) * f
            self.grab(img, int(np.floor(cx - r)), int(np.floor(cy - r)),
                      int(np.ceil(cx + r)) + 1, int(np.ceil(cy + r)) + 1)

    def bbox(self) -> tuple[int, int, int, int] | None:
        if not self.tiles:
            return None
        boxes = [p.bbox() for p in self.tiles.values()]
        return (min(b[0] for b in boxes), min(b[1] for b in boxes),
                max(b[2] for b in boxes), max(b[3] for b in boxes))

    def check(self, img: QImage) -> None:
        """ValueError, если ``img`` — не тот лист (проверка ДО любой записи)."""
        if self.src is not None:
            _check_geometry(self.src, img, "TilePatch")
        for p in self.tiles.values():
            p.check(img)

    def restore(self, img: QImage) -> None:
        self.check(img)
        for p in self.tiles.values():
            p.restore(img)

    @property
    def nbytes(self) -> int:
        return sum(p.nbytes for p in self.tiles.values())


class DiffPatch:
    """Старые пиксели в точках, где ``old`` и ``new`` различаются."""

    __slots__ = ("bands", "src")

    def __init__(self, bands: list, src: tuple[int, int, int] | None = None):
        # [(y, x, h, w, packed_mask, old_pixels)]
        self.bands = bands
        #: (ширина, высота, Б/px) листа, с которого снят кусок
        self.src = src

    @classmethod
    def capture(cls, old_img: QImage, new) -> "DiffPatch":
        """``new`` — numpy (H, W, bpp) или QImage того же размера и формата."""
        old = image_view(old_img, writable=False)
        new_arr = image_view(new, writable=False) if isinstance(new, QImage) else new
        if new_arr.shape != old.shape:
            raise ValueError(f"region_undo: размеры до/после различаются: "
                             f"{old.shape} vs {new_arr.shape}")
        bands = []
        h = old.shape[0]
        for y0 in range(0, h, DIFF_BAND_ROWS):
            o = old[y0:y0 + DIFF_BAND_ROWS]
            changed = (o != new_arr[y0:y0 + DIFF_BAND_ROWS]).any(axis=2)
            if not changed.any():
                continue
            rows = np.flatnonzero(changed.any(axis=1))
            cols = np.flatnonzero(changed.any(axis=0))
            r0, r1 = int(rows[0]), int(rows[-1]) + 1
            c0, c1 = int(cols[0]), int(cols[-1]) + 1
            sub = changed[r0:r1, c0:c1]
            bands.append((
                y0 + r0, c0, r1 - r0, c1 - c0,
                np.packbits(sub),
                o[r0:r1, c0:c1][sub].copy(),
            ))
        return cls(bands, _geometry(old_img))

    def bbox(self) -> tuple[int, int, int, int] | None:
        if not self.bands:
            return None
        return (min(b[1] for b in self.bands), min(b[0] for b in self.bands),
                max(b[1] + b[3] for b in self.bands), max(b[0] + b[2] for b in self.bands))

    def check(self, img: QImage) -> None:
        """ValueError, если ``img`` — не тот лист, с которого снят кусок."""
        if self.src is not None:
            _check_geometry(self.src, img, "DiffPatch")

    def restore(self, img: QImage) -> None:
        self.check(img)
        view = image_view(img, writable=True)
        for y, x, h, w, packed, old in self.bands:
            sub = np.unpackbits(packed, count=h * w).reshape(h, w).astype(bool)
            view[y:y + h, x:x + w][sub] = old

    @property
    def nbytes(self) -> int:
        return sum(int(b[4].nbytes + b[5].nbytes) for b in self.bands)
