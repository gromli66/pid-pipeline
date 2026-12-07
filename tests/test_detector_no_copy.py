"""
П. 46 плана работ: детекция — кадр без ``.copy()`` и один PIL-образ на все
модели ансамбля.

До правки каждая модель делала ``image.copy()`` (NodeDetector.detect), а SAHI —
свой ``Image.fromarray`` и ``np.asarray`` (три копии листа на модель). Теперь
ансамбль строит PIL-образ один раз той же функцией SAHI (``read_image_as_pil``)
и отдаёт его всем моделям.

Проверяем: кадр не меняется (хеш до/после), все модели получают ОДИН и тот же
PIL-образ (красный до правки — получали ndarray), детекции по моделям те же,
что у старого пути «ndarray → SAHI сам строит PIL».

SAHI-инференс подменён детерминированной заглушкой, которая считает «детекции»
из байтов кадра так же, как настоящий SAHI их видит (``read_image_as_pil`` →
``np.asarray``). Если пакет sahi не установлен (локальная .venv311), его
``read_image_as_pil`` воспроизводится по sahi 0.11.36 (``sahi/utils/cv.py``).
"""

import hashlib
import importlib
import sys
import types
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

np = pytest.importorskip("numpy")
Image = pytest.importorskip("PIL.Image")


def _read_image_as_pil_0_11_36(image, exif_fix=True):
    """Ветки PIL/ndarray из sahi 0.11.36 utils/cv.py (без str/URL)."""
    Image.MAX_IMAGE_PIXELS = None
    if isinstance(image, Image.Image):
        return image
    if isinstance(image, np.ndarray):
        if image.shape[0] < 5:  # image in CHW
            image = image[:, :, ::-1]
        return Image.fromarray(image)
    raise TypeError("read image with 'pillow' using 'Image.open()'")


_CALLS = []


def _fake_sliced_prediction(image, detection_model=None, slice_height=None,
                            slice_width=None, **_kw):
    """Детерминированная «модель»: тёмные пиксели в каждой клетке слайса → бокс."""
    cv = sys.modules["sahi.utils.cv"]
    _CALLS.append(image)
    arr = np.asarray(cv.read_image_as_pil(image))
    preds = []
    h, w = arr.shape[:2]
    for y0 in range(0, h, slice_height):
        for x0 in range(0, w, slice_width):
            cell = arr[y0:y0 + slice_height, x0:x0 + slice_width]
            ys, xs = np.where(cell.min(axis=2) < 40)
            if len(ys) == 0:
                continue
            preds.append(SimpleNamespace(
                bbox=SimpleNamespace(minx=float(x0 + xs.min()), miny=float(y0 + ys.min()),
                                     maxx=float(x0 + xs.max() + 1), maxy=float(y0 + ys.max() + 1)),
                category=SimpleNamespace(id=int(cell[ys[0], xs[0], 1]) % 3),
                score=SimpleNamespace(value=float(cell[ys, xs].mean()) / 255.0),
            ))
    return SimpleNamespace(object_prediction_list=preds)


@pytest.fixture
def yd(monkeypatch):
    try:
        import sahi.utils.cv  # noqa: F401  настоящий, если есть
    except ImportError:
        sahi = types.ModuleType("sahi")
        utils = types.ModuleType("sahi.utils")
        cv = types.ModuleType("sahi.utils.cv")
        cv.read_image_as_pil = _read_image_as_pil_0_11_36
        sahi.utils = utils
        utils.cv = cv
        monkeypatch.setitem(sys.modules, "sahi", sahi)
        monkeypatch.setitem(sys.modules, "sahi.utils", utils)
        monkeypatch.setitem(sys.modules, "sahi.utils.cv", cv)
    predict = types.ModuleType("sahi.predict")
    predict.get_sliced_prediction = _fake_sliced_prediction
    monkeypatch.setitem(sys.modules, "sahi.predict", predict)

    for name in ("modules.yolo_detector.ensemble", "modules.yolo_detector.detector"):
        sys.modules.pop(name, None)
    det_mod = importlib.import_module("modules.yolo_detector.detector")
    ens_mod = importlib.import_module("modules.yolo_detector.ensemble")
    monkeypatch.setattr(det_mod.NodeDetector, "_load_sahi_model",
                        lambda self: setattr(self, "_sahi_model", object()))
    _CALLS.clear()
    yield SimpleNamespace(det=det_mod, ens=ens_mod)
    for name in ("modules.yolo_detector.ensemble", "modules.yolo_detector.detector"):
        sys.modules.pop(name, None)


_MODELS = [
    {"weights": "t64.pt", "tile_size": 64, "weight": 2.0, "confidence": 0.3, "sahi_overlap": 0.25},
    {"weights": "t128.pt", "tile_size": 128, "weight": 1.0, "confidence": 0.3, "sahi_overlap": 0.25},
    {"weights": "t256.pt", "tile_size": 256, "weight": 1.0, "confidence": 0.3, "sahi_overlap": 0.25},
]


def _frame():
    rng = np.random.default_rng(46)
    img = rng.integers(60, 256, size=(300, 420, 3), dtype=np.uint8)
    for k in range(25):
        y, x = rng.integers(0, 280), rng.integers(0, 400)
        img[y:y + rng.integers(3, 20), x:x + rng.integers(3, 20)] = rng.integers(0, 40, 3)
    return img


def _sha(a):
    return hashlib.sha256(a.tobytes()).hexdigest()


def test_frame_not_mutated_and_same_detections(yd, monkeypatch):
    frame = _frame()
    before = _sha(frame)

    ens = yd.ens.EnsembleDetector(models=_MODELS, merge_strategy="wbf", device="cpu",
                                  class_names={0: "a", 1: "b", 2: "c"})
    # слияние (ensemble_boxes) вне пункта — подменяем тождественным
    monkeypatch.setattr(ens, "_merge_wbf", lambda b, s, l, w, thr=None: [])
    _, per_model = ens.detect(frame, apply_grayscale=False, apply_reverse_mapping=False,
                              return_per_model=True)

    # кадр не тронут
    assert _sha(frame) == before
    assert len(_CALLS) == 3
    cv = sys.modules["sahi.utils.cv"]
    if yd.ens._sahi_slices_ndarray_without_copy(cv.read_image_as_pil):
        # sahi >= 0.12 режет ndarray без копии: каждой модели — read-only вид
        # кадра вызывающего (ни байта копии; PIL здесь был бы +копией)
        assert all(isinstance(c, np.ndarray) and c.base is frame
                   and not c.flags.writeable for c in _CALLS)
    else:
        # sahi 0.11 (прод): один PIL-образ на все три модели
        # (до правки — ndarray-копия в каждую, и свой PIL в каждой)
        assert all(isinstance(c, Image.Image) for c in _CALLS)
        assert _CALLS[0] is _CALLS[1] is _CALLS[2]
        assert np.asarray(_CALLS[0]).tobytes() == frame.tobytes()

    # детекции = старый путь (ndarray → SAHI сам строит PIL) для каждой модели
    _CALLS.clear()
    for cfg, got in zip(_MODELS, per_model):
        old = yd.det.NodeDetector(
            weights=cfg["weights"], confidence=cfg["confidence"], device="cpu",
            use_sahi=True, sahi_slice_size=cfg["tile_size"],
            sahi_overlap_ratio=cfg["sahi_overlap"], apply_preprocessing=False,
            class_names={0: "a", 1: "b", 2: "c"},
        )
        ref = old.detect(frame.copy(), return_absolute=False, apply_reverse_mapping=False)
        assert got == ref
        assert ref  # тест не пустой
    assert all(isinstance(c, np.ndarray) for c in _CALLS)


def test_node_detector_ndarray_sahi_no_copy(yd):
    """NodeDetector.detect(ndarray) на SAHI-пути отдаёт кадр как есть, без копии."""
    frame = _frame()
    before = _sha(frame)
    d = yd.det.NodeDetector(weights="x.pt", device="cpu", use_sahi=True,
                            sahi_slice_size=128, apply_preprocessing=False)
    d.detect(frame)
    seen = _CALLS[-1]
    # тот же буфер (ни байта копии), но read-only вид: sahi >= 0.12 режет
    # ndarray без копии, и запись модели в срез испортила бы кадр вызывающего
    assert isinstance(seen, np.ndarray) and seen.base is frame
    assert np.shares_memory(seen, frame)
    assert not seen.flags.writeable
    assert frame.flags.writeable  # кадр вызывающего не тронут и флагом
    assert _sha(frame) == before


def test_pil_input_falls_back_to_same_bytes_for_direct_path(yd, monkeypatch):
    """PIL на прямом пути (без SAHI) — обратно в numpy тех же байтов."""
    frame = _frame()
    seen = []
    d = yd.det.NodeDetector(weights="x.pt", device="cpu", use_sahi=False,
                            apply_preprocessing=False)
    monkeypatch.setattr(d, "_detect_direct",
                        lambda img, w, h: seen.append((img, w, h)) or [])
    d.detect(Image.fromarray(frame))
    img, w, h = seen[0]
    assert isinstance(img, np.ndarray) and img.tobytes() == frame.tobytes()
    assert (w, h) == (frame.shape[1], frame.shape[0])
