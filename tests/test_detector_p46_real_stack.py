"""
П. 46 плана работ, red-team детекции на НАСТОЯЩЕМ стеке: sahi + ultralytics.

Вес не нужен: YOLO собирается из ``yolov8n.yaml`` со случайной инициализацией
(seed), конфиденс-порог крошечный — детекций сотни, вывод детерминирован.
Модель SAHI обёрнута записывающей прослойкой: на каждый слайс пишем хеш
байтов, делит ли он память с кадром вызывающего и можно ли в него писать.

Что держим:
1. Побайтность ансамбля: per-model детекции и слитый итог = «старому пути»
   (ndarray-копия кадра в каждую модель), и последовательность байтов
   слайсов, которые видела модель, — та же.
2. Кадр вызывающего не меняется (хеш), а слайсы, которые видит модель, либо
   не делят с ним память, либо read-only (sahi >= 0.12 режет без копии).
3. Модель, пишущая во вход (худший случай), не портит ни кадр, ни вход
   следующей модели: порядок голов не влияет на детекции каждой головы.
4. dtype/каналы: серый 2D, BGRA, float32 — как старый путь (float — та же
   InferenceError, а не сырое TypeError из сборки общего PIL-образа).

Пропускается, если нет sahi/ultralytics/torch (локальная .venv без ML-стека);
тесты ансамбля — ещё и без ensemble_boxes (слияние).
"""

import hashlib
import importlib
import sys

import pytest

np = pytest.importorskip("numpy")
torch = pytest.importorskip("torch")
pytest.importorskip("sahi")
Image = pytest.importorskip("PIL.Image")
# Импорт ultralytics подменяет PIL.Image.open на весь процесс (HEIC через pi-heif:
# не-картинка → попытка доставить pi-heif → ModuleNotFoundError вместо
# UnidentifiedImageError). Детекции подмена не нужна, а тестам, которые идут
# в том же процессе позже (storage/validation: «не картинка → размеры None»),
# она ломает исход. Возвращаем PIL как был (стык sw-p46 ↔ sw-p43/sw-api).
_pil_open = Image.open
try:
    ultralytics = pytest.importorskip("ultralytics")
    from sahi.models.ultralytics import UltralyticsDetectionModel  # noqa: E402
finally:
    Image.open = _pil_open

_TILES = (96, 128, 160)


def _sha(a):
    return hashlib.sha256(np.ascontiguousarray(a).tobytes()).hexdigest()


@pytest.fixture(scope="module")
def yolo():
    torch.manual_seed(46)
    return ultralytics.YOLO("yolov8n.yaml")


class _Recorder:
    """Журнал слайсов, которые увидела модель SAHI."""

    def __init__(self):
        self.frame = None
        self.calls = []  # (tile, sha, shares_frame, writeable)


@pytest.fixture
def stack(monkeypatch, yolo):
    for name in ("modules.yolo_detector.ensemble", "modules.yolo_detector.detector"):
        sys.modules.pop(name, None)
    det = importlib.import_module("modules.yolo_detector.detector")
    ens = importlib.import_module("modules.yolo_detector.ensemble")
    rec = _Recorder()
    mode = {"mutate": False}

    class _RecModel(UltralyticsDetectionModel):
        """Пишет журнал входов модели. sahi 0.11 зовёт perform_inference на
        слайс, sahi >= 0.12 — perform_batch_inference (а тот, в свою очередь,
        может звать perform_inference): пишем один раз на верхнем уровне."""

        tile = None
        _depth = 0

        def _see(self, image):
            rec.calls.append((
                self.tile, _sha(image),
                rec.frame is not None and np.shares_memory(image, rec.frame),
                bool(image.flags.writeable),
            ))
            if mode["mutate"]:
                # худшая модель: пишет во вход. Read-only → ValueError (громко);
                # копия → портит только себя.
                image[...] = 0

        def perform_inference(self, image):
            if self._depth == 0:
                self._see(image)
            self._depth += 1
            try:
                return super().perform_inference(image)
            finally:
                self._depth -= 1

        def perform_batch_inference(self, images):
            if self._depth == 0:
                for im in images:
                    self._see(im)
            self._depth += 1
            try:
                return super().perform_batch_inference(images)
            finally:
                self._depth -= 1

    def _load(self):
        if self._sahi_model is None:
            m = _RecModel(model=yolo, confidence_threshold=1e-6, device="cpu",
                          image_size=128)
            m.tile = self.sahi_slice_size
            self._sahi_model = m

    monkeypatch.setattr(det.NodeDetector, "_load_sahi_model", _load)
    yield det, ens, rec, mode
    for name in ("modules.yolo_detector.ensemble", "modules.yolo_detector.detector"):
        sys.modules.pop(name, None)


def _models(order=_TILES):
    return [{"weights": f"t{t}.pt", "tile_size": t, "weight": 1.0 + (t == 96),
             "confidence": 1e-6, "sahi_overlap": 0.25} for t in order]


def _frame(shape=(224, 288, 3), dtype=np.uint8):
    rng = np.random.default_rng(46)
    img = np.full(shape, 225, dtype=np.uint8)
    for _ in range(30):
        y, x = rng.integers(0, shape[0] - 20), rng.integers(0, shape[1] - 20)
        img[y:y + rng.integers(3, 20), x:x + rng.integers(3, 20)] = rng.integers(0, 60)
    return img.astype(dtype)


def _ref_per_model(det, frame, order=_TILES):
    """Старый путь: каждая модель получает свою ndarray-копию кадра."""
    out = []
    for cfg in _models(order):
        d = det.NodeDetector(
            weights=cfg["weights"], confidence=cfg["confidence"], device="cpu",
            use_sahi=True, sahi_slice_size=cfg["tile_size"],
            sahi_overlap_ratio=cfg["sahi_overlap"], apply_preprocessing=False,
        )
        out.append(d.detect(frame.copy(), return_absolute=False, apply_reverse_mapping=False))
    return out


@pytest.fixture
def wbf():
    """Слияние ансамбля (любая стратегия, в т.ч. nms) идёт через ensemble_boxes;
    его нет в requirements/worker*.txt (ставится слоем Dockerfile.worker) —
    без него skip только тестов ансамбля, одиночный NodeDetector проверяется."""
    pytest.importorskip("ensemble_boxes")


def _run_ensemble(ens, frame, order=_TILES, **kw):
    # пороги слияния — в ноль: у случайной сети уверенности ~1e-4
    e = ens.EnsembleDetector(models=_models(order), merge_strategy="wbf", device="cpu",
                             confidence_threshold=0.0, skip_box_thr=0.0)
    return e.detect(frame, apply_reverse_mapping=False, return_per_model=True, **kw)


@pytest.mark.parametrize("grayscale", [False, True])
def test_ensemble_bytes_equal_old_path_real_sahi(stack, wbf, grayscale):
    det, ens, rec, _ = stack
    frame = _frame()
    before = _sha(frame)
    rec.frame = frame

    merged, per_model = _run_ensemble(ens, frame, apply_grayscale=grayscale)
    new_calls = [(t, h) for t, h, _, _ in rec.calls]
    assert _sha(frame) == before
    # слайсы, которые видит модель, не пишут в кадр вызывающего
    assert all(not shares or not wr for _, _, shares, wr in rec.calls)

    # эталон: те же входы ансамбля (бинаризация — один раз), ndarray-копия в модель
    from modules.yolo_detector.preprocessing import binarize_for_yolo
    src = binarize_for_yolo(frame) if grayscale else frame
    rec.calls.clear()
    rec.frame = None
    ref = _ref_per_model(det, src)
    assert [(t, h) for t, h, _, _ in rec.calls] == new_calls
    assert per_model == ref
    assert all(len(r) > 0 for r in ref)  # тест не пустой
    assert merged  # слияние отработало на непустом входе
    assert _sha(frame) == before


def test_node_detector_ndarray_real_sahi_frame_safe(stack):
    """Одиночный NodeDetector (без копии кадра): кадр цел, вход модели не пишет в него."""
    det, _, rec, _ = stack
    frame = _frame()
    before = _sha(frame)
    rec.frame = frame
    d = det.NodeDetector(weights="x.pt", confidence=1e-6, device="cpu", use_sahi=True,
                         sahi_slice_size=128, apply_preprocessing=False)
    got = d.detect(frame)
    assert _sha(frame) == before and frame.flags.writeable
    assert rec.calls and all(not s or not w for _, _, s, w in rec.calls)
    rec.frame = None
    assert got == d.detect(frame.copy())


def test_mutating_model_cannot_corrupt_frame_or_next_head(stack, wbf):
    """Модель пишет во вход: кадр цел, а итог — как у старого пути.

    Старый путь (ndarray-копия + PIL внутри sahi 0.11): запись в срез
    np.asarray(PIL) → ValueError (read-only) → InferenceError. Новый путь обязан
    дать ровно то же, а не «тихо» отработать на испорченном кадре.
    """
    det, ens, rec, mode = stack
    from app.core.errors import InferenceError

    frame = _frame()
    before = _sha(frame)

    def outcome(fn):
        try:
            return ("ok", fn())
        except InferenceError as exc:
            return ("InferenceError", type(exc.__cause__).__name__)
        except ValueError as exc:
            return ("ValueError", "")

    mode["mutate"] = True
    new = outcome(lambda: _run_ensemble(ens, frame, apply_grayscale=False))
    assert _sha(frame) == before
    single = outcome(lambda: det.NodeDetector(
        weights="x.pt", confidence=1e-6, device="cpu", use_sahi=True,
        sahi_slice_size=128, apply_preprocessing=False).detect(frame))
    assert _sha(frame) == before, "одиночный детектор без копии отдал кадр на запись"
    ref = outcome(lambda: _ref_per_model(det, frame))
    mode["mutate"] = False
    # одинаковый исход: либо все ошибки read-only, либо (если sahi копирует в
    # писабельный буфер) копия портит лишь себя — и тогда детекции равны
    assert new[0] in ("InferenceError", "ok")
    if new[0] == "ok":
        assert ref[0] == "ok" and new[1][1] == ref[1]
    else:
        assert ref[0] in ("ValueError", "InferenceError")
    assert single[0] != "ok" or ref[0] == "ok"


def test_head_order_does_not_change_each_head(stack, wbf):
    """Общий PIL-образ: порядок голов не влияет на детекции каждой головы."""
    _, ens, _, _ = stack
    frame = _frame()
    _, fwd = _run_ensemble(ens, frame, apply_grayscale=False)
    _, rev = _run_ensemble(ens, frame, order=tuple(reversed(_TILES)), apply_grayscale=False)
    assert fwd == list(reversed(rev))


@pytest.mark.parametrize("kind", ["gray2d", "bgra", "float32"])
def test_dtype_channels_match_old_path(stack, wbf, kind):
    """Нестандартный кадр: исход (детекции или тип исходной ошибки) — как у старого пути.

    Серый 2D и BGRA на sahi 0.11 + ultralytics падают в самой модели, float32 —
    в PIL. Новый путь обязан упасть ТАК ЖЕ (InferenceError с той же причиной),
    а не сырым исключением из сборки общего PIL-образа вне try ансамбля.
    """
    det, ens, rec, _ = stack
    from app.core.errors import InferenceError

    base = _frame()
    if kind == "gray2d":
        frame = np.ascontiguousarray(base[:, :, 0])
    elif kind == "bgra":
        frame = np.dstack([base, np.full(base.shape[:2], 255, np.uint8)])
    else:
        frame = base.astype(np.float32)
    before = _sha(frame)

    try:
        _, per_model = _run_ensemble(ens, frame, apply_grayscale=False)
        new = ("ok", per_model)
    except InferenceError as exc:
        new = ("err", type(exc.__cause__).__name__)
    new_calls = [(t, h) for t, h, _, _ in rec.calls]
    assert _sha(frame) == before

    rec.calls.clear()
    try:
        ref = ("ok", _ref_per_model(det, frame))
    except Exception as exc:  # noqa: BLE001 — эталон: тип исходной ошибки старого пути
        ref = ("err", type(exc).__name__)
    assert new == ref
    assert [(t, h) for t, h, _, _ in rec.calls] == new_calls
    assert _sha(frame) == before


@pytest.mark.parametrize("shape", [(224, 288, 3), (224, 128, 3)])
def test_single_detector_mutating_model_frame_intact(stack, shape):
    """Худшая модель + одиночный NodeDetector без копии кадра.

    Узкий кадр (ширина = слайсу) — самый опасный: в sahi >= 0.12 срез тогда
    непрерывен, ``np.ascontiguousarray`` не копирует, и модель получает ВИД
    кадра вызывающего. Без read-only вида запись модели тихо портит кадр
    (до правки п. 46 спасал ``.copy()``). Сейчас запись — громкая ошибка.
    """
    det, _, rec, mode = stack
    frame = _frame(shape)
    before = _sha(frame)
    d = det.NodeDetector(weights="x.pt", confidence=1e-6, device="cpu", use_sahi=True,
                         sahi_slice_size=128, apply_preprocessing=False)
    mode["mutate"] = True
    try:
        d.detect(frame)
    except ValueError:
        pass  # read-only вход: запись модели отбита — ровно то, что нужно
    finally:
        mode["mutate"] = False
    assert rec.calls
    assert _sha(frame) == before
