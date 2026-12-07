"""
П. 46 плана работ: склейка тайлов труб и перекрёстков — на месте (``out=``).

Проверяем две вещи на фиктивной модели (torch подменён, numpy настоящий):
1. Побайтность: маска труб, ``coverage_pct``, ``mean_confidence`` и карта
   вероятностей; тепловые карты и точки перекрёстков — те же, что у старой
   формулы склейки (эталон старой формулы — в самом тесте, ``_old_*``).
   ``mean_confidence`` считается по маске ПОСЛЕ постобработки (RT16-М26).
2. Память: пик tracemalloc за ``predict`` / ``run_inference`` не выше
   заданного числа «плоскостей» листа (до правки склейка создавала две новые
   float32-карты на лист — красный тест).

Изоляция — как у tests/observability/test_{segmentation,junction}_errors.py:
заглушки ставятся фикстурой через monkeypatch.setitem, модуль импортится
заново и выгружается на teardown (ноль протечки в соседей).
"""

import importlib
import os
import sys
import tracemalloc
from unittest.mock import MagicMock

import pytest

np = pytest.importorskip("numpy")

_MODULES = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "modules"))
if _MODULES not in sys.path:
    sys.path.insert(0, _MODULES)

_PIPE_LEAVES = (
    "pipe_segmentation.data",
    "pipe_segmentation.data.tiling",
    "pipe_segmentation.inference.preprocessing",
    "pipe_segmentation.inference.postprocessing",
    "pipe_segmentation.inference.tta",
)


class _FakeTensor:
    """.cpu().numpy() → настоящий ndarray (мимикрия torch.Tensor)."""

    def __init__(self, arr):
        self._arr = arr

    def cpu(self):
        return self

    def numpy(self):
        return self._arr


class _NoGradCM:
    def __call__(self, fn):
        return fn

    def __enter__(self):
        return None

    def __exit__(self, *a):
        return False


def _grid(h, w, ts, stride):
    """Позиции тайлов (y, x) с краями — как у движков (порядок фиксирован)."""
    ys = sorted(set(list(range(0, max(1, h - ts + 1), stride)) + [max(0, h - ts)]))
    xs = sorted(set(list(range(0, max(1, w - ts + 1), stride)) + [max(0, w - ts)]))
    return [(y, x) for y in ys for x in xs]


def _blend(ts):
    yy, xx = np.mgrid[0:ts, 0:ts].astype(np.float32)
    c = (ts - 1) / 2.0
    g = np.exp(-(((yy - c) ** 2 + (xx - c) ** 2) / (2 * (ts * 0.25) ** 2)))
    return g.astype(np.float32)


# =============================================================================
# Трубы: TiledInference.predict
# =============================================================================

@pytest.fixture
def eng(monkeypatch):
    for _mod in ("cv2", "torch", "tqdm", *_PIPE_LEAVES):
        monkeypatch.setitem(sys.modules, _mod, MagicMock())
    sys.modules.pop("pipe_segmentation.inference.engine", None)
    mod = importlib.import_module("pipe_segmentation.inference.engine")
    yield mod
    sys.modules.pop("pipe_segmentation.inference.engine", None)


def _pp_fake(mask, **_k):
    """Нетривиальная постобработка: гасит каждый 7-й столбец (новый массив)."""
    out = mask.copy()
    out[:, ::7] = 0
    return out


def _pipe_engine(eng, monkeypatch, h, w, ts, stride):
    blend = _blend(ts)
    positions = _grid(h, w, ts, stride)
    monkeypatch.setattr(eng, "create_blending_mask", lambda *a, **k: blend)
    monkeypatch.setattr(eng, "calculate_tile_positions", lambda *a, **k: list(positions))
    monkeypatch.setattr(eng, "extract_tile",
                        lambda *a, **k: np.zeros((1, 1, 3), dtype=np.uint8))
    monkeypatch.setattr(eng, "prepare_batch_from_tiles", lambda *a, **k: MagicMock())
    monkeypatch.setattr(eng, "post_process_mask", _pp_fake)
    inst = eng.TiledInference(
        model=MagicMock(), device="cpu", tile_size=ts, overlap=ts - stride,
        batch_size=1, threshold=0.5, use_tta=False, binarize=False, in_channels=4,
    )
    return inst, positions, blend


def _tile_preds(n, ts, seed, dtype=np.float32):
    """dtype=float16 — выход модели под AMP (autocast) на GPU."""
    rng = np.random.default_rng(seed)
    return [rng.random((1, 1, ts, ts), dtype=np.float32).astype(dtype) for _ in range(n)]


def _old_pipe(preds, positions, blend, h, w, ts, threshold, postprocess):
    """Старая склейка engine.py (af96721:261-265, 281-282) — эталон."""
    prob_accumulator = np.zeros((h, w), dtype=np.float32)
    weight_accumulator = np.zeros((h, w), dtype=np.float32)
    for p, (y, x) in zip(preds, positions):
        pred_tile = p[0, 0]
        y_end, x_end = min(y + ts, h), min(x + ts, w)
        th, tw = y_end - y, x_end - x
        prob_accumulator[y:y_end, x:x_end] += pred_tile[:th, :tw] * blend[:th, :tw]
        weight_accumulator[y:y_end, x:x_end] += blend[:th, :tw]
    weight_accumulator = np.maximum(weight_accumulator, 1e-8)
    prob_map = prob_accumulator / weight_accumulator
    binary_mask = (prob_map > threshold).astype(np.uint8) * 255
    if postprocess:
        binary_mask = _pp_fake(binary_mask)
    return {
        "mask": binary_mask,
        "coverage_pct": np.mean(binary_mask > 0) * 100,
        "mean_confidence": float(prob_map[binary_mask > 0].mean()) if binary_mask.max() > 0 else 0.0,
        "probmap": prob_map,
    }


@pytest.mark.parametrize("dtype", [np.float32, np.float16])
@pytest.mark.parametrize("postprocess", [False, True])
def test_pipe_stitch_out_equal(eng, monkeypatch, postprocess, dtype):
    h, w, ts, stride = 157, 233, 64, 48
    inst, positions, blend = _pipe_engine(eng, monkeypatch, h, w, ts, stride)
    preds = _tile_preds(len(positions), ts, seed=46, dtype=dtype)
    it = iter(preds)
    monkeypatch.setattr(inst, "_run_inference", lambda batch: _FakeTensor(next(it)))

    img = np.zeros((h, w, 3), dtype=np.uint8)
    node = np.zeros((h, w), dtype=np.uint8)
    got = inst.predict(img, node, postprocess=postprocess, return_probmap=True)
    ref = _old_pipe(preds, positions, blend, h, w, ts, 0.5, postprocess)

    assert got["mask"].dtype == ref["mask"].dtype == np.uint8
    assert got["mask"].shape == ref["mask"].shape
    assert got["mask"].tobytes() == ref["mask"].tobytes()
    # маска — вид bool-массива (без копии), но для потребителей (cv2.imwrite,
    # skimage, запись на месте) обычный писабельный C-непрерывный uint8
    assert got["mask"].flags.c_contiguous and got["mask"].flags.writeable
    assert got["probmap"].dtype == np.float32
    assert got["probmap"].tobytes() == ref["probmap"].tobytes()
    # float-побайтно (repr), а не approx
    assert repr(got["coverage_pct"]) == repr(ref["coverage_pct"])
    assert repr(got["mean_confidence"]) == repr(ref["mean_confidence"])
    assert 0 < got["coverage_pct"] < 100  # маска непустая и неполная


def test_pipe_empty_mask_mean_conf_zero(eng, monkeypatch):
    h, w, ts, stride = 40, 50, 32, 24
    inst, positions, _ = _pipe_engine(eng, monkeypatch, h, w, ts, stride)
    monkeypatch.setattr(inst, "_run_inference",
                        lambda batch: _FakeTensor(np.zeros((1, 1, ts, ts), np.float32)))
    got = inst.predict(np.zeros((h, w, 3), np.uint8), np.zeros((h, w), np.uint8),
                       postprocess=False)
    assert got["mean_confidence"] == 0.0 and got["coverage_pct"] == 0.0
    assert not got["mask"].any()


def test_pipe_stitch_peak_memory(eng, monkeypatch):
    """Пик за predict ≤ 3 плоскостей float32 листа (накопители — 2).
    До правки склейка добавляла ещё две float32-карты (≥ 4 плоскостей)."""
    h, w, ts, stride = 1500, 2000, 500, 500
    inst, positions, _ = _pipe_engine(eng, monkeypatch, h, w, ts, stride)
    tile = np.full((1, 1, ts, ts), 0.75, dtype=np.float32)
    monkeypatch.setattr(inst, "_run_inference", lambda batch: _FakeTensor(tile))
    # высоту/ширину движок берёт из image.shape — «лёгкий» кадр нужной формы
    img = np.lib.stride_tricks.as_strided(
        np.zeros((1, 1, 3), np.uint8), shape=(h, w, 3), strides=(0, 0, 1))
    node = np.lib.stride_tricks.as_strided(
        np.zeros((1, 1), np.uint8), shape=(h, w), strides=(0, 0))
    plane = h * w * 4
    tracemalloc.start()
    try:
        tracemalloc.reset_peak()
        inst.predict(img, node, postprocess=False)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert peak < 3.0 * plane, f"peak {peak / plane:.2f} planes"


# =============================================================================
# Перекрёстки: run_inference
# =============================================================================

@pytest.fixture
def ji(monkeypatch):
    _torch = MagicMock()
    _torch.no_grad.return_value = _NoGradCM()
    _torch.sigmoid = lambda x: x
    _tqdm = MagicMock()
    _tqdm.tqdm = (lambda x, *a, **k: x)
    monkeypatch.setitem(sys.modules, "torch", _torch)
    monkeypatch.setitem(sys.modules, "cv2", MagicMock())
    monkeypatch.setitem(sys.modules, "tqdm", _tqdm)
    for _sib in ("config", "dataset", "metrics", "model"):
        monkeypatch.setitem(sys.modules, f"modules.junction_segmentation.{_sib}", MagicMock())
    sys.modules.pop("modules.junction_segmentation.inference", None)
    mod = importlib.import_module("modules.junction_segmentation.inference")
    yield mod
    sys.modules.pop("modules.junction_segmentation.inference", None)


class _Tiled:
    def __init__(self, positions):
        self._pos = positions

    def __len__(self):
        return len(self._pos)

    def get_tile_tensor(self, i):
        return (None, self._pos[i])


def _np_local_maxima(heatmap, threshold=0.7, nms_kernel=3):
    """numpy-аналог metrics.extract_local_maxima (3×3 max + порог)."""
    if heatmap.max() < threshold:
        return []
    pad = nms_kernel // 2
    p = np.pad(heatmap, pad, mode="constant", constant_values=-np.inf)
    hmax = np.full_like(heatmap, -np.inf)
    for dy in range(nms_kernel):
        for dx in range(nms_kernel):
            np.maximum(hmax, p[dy:dy + heatmap.shape[0], dx:dx + heatmap.shape[1]], out=hmax)
    ys, xs = np.where((heatmap == hmax) & (heatmap >= threshold))
    return [(int(x), int(y), float(heatmap[y, x])) for x, y in zip(xs, ys)]


def _junction_run(ji, monkeypatch, h, w, ts, stride, preds, extract):
    positions = _grid(h, w, ts, stride)
    blend = _blend(ts)
    monkeypatch.setattr(ji, "gaussian_blend_mask", lambda *a, **k: blend)
    monkeypatch.setattr(ji, "TiledInferenceDataset", lambda *a, **k: _Tiled(positions))
    monkeypatch.setattr(ji, "extract_local_maxima", extract)
    it = iter(preds)
    model = MagicMock(side_effect=lambda b: (_FakeTensor(next(it)), None))
    img = np.lib.stride_tricks.as_strided(
        np.zeros((1, 1, 3), np.uint8), shape=(h, w, 3), strides=(0, 0, 1))
    mask = np.zeros((1, 1), np.uint8)
    res = ji.run_inference(model, img, mask, mask, "cpu",
                           tile_size=ts, overlap=ts - stride, batch_size=1,
                           junction_threshold=0.55, bridge_threshold=0.6)
    return res, positions, blend


def _old_junction_hm(preds, positions, blend, h, w, ts):
    """Старая склейка inference.py (af96721:203-204) — эталон."""
    prob_acc = np.zeros((2, h, w), dtype=np.float32)
    weight_acc = np.zeros((h, w), dtype=np.float32)
    for p, (ty, tx) in zip(preds, positions):
        th, tw = min(ts, h - ty), min(ts, w - tx)
        prob_acc[:, ty:ty + th, tx:tx + tw] += p[0, :, :th, :tw] * blend[:th, :tw]
        weight_acc[ty:ty + th, tx:tx + tw] += blend[:th, :tw]
    weight_acc = np.maximum(weight_acc, 1e-8)
    return prob_acc / weight_acc


@pytest.mark.parametrize("dtype", [np.float32, np.float16])
def test_junction_stitch_inplace_equal(ji, monkeypatch, dtype):
    h, w, ts, stride = 150, 230, 64, 48
    n = len(_grid(h, w, ts, stride))
    rng = np.random.default_rng(4646)
    preds = [rng.random((1, 2, ts, ts), dtype=np.float32).astype(dtype) for _ in range(n)]

    res, positions, blend = _junction_run(ji, monkeypatch, h, w, ts, stride, preds,
                                          _np_local_maxima)
    ref_hm = _old_junction_hm(preds, positions, blend, h, w, ts)
    assert res["heatmaps"].dtype == np.float32
    assert res["heatmaps"].tobytes() == ref_hm.tobytes()

    def pts(peaks):
        return [{"x": int(x), "y": int(y), "confidence": round(float(c), 4)}
                for x, y, c in sorted(peaks, key=lambda p: -p[2])]

    ref_points = {"junctions": pts(_np_local_maxima(ref_hm[0], 0.55, 3)),
                  "bridges": pts(_np_local_maxima(ref_hm[1], 0.6, 3))}
    assert {"junctions": res["junction_points"], "bridges": res["bridge_points"]} == ref_points
    assert ref_points["junctions"] and ref_points["bridges"]  # тест не пустой


def test_junction_stitch_peak_memory(ji, monkeypatch):
    """Пик ≤ 4 плоскостей float32 (накопители: 2 + 1 = 3). До правки — ≥ 6."""
    h, w, ts, stride = 1500, 2000, 500, 500
    n = len(_grid(h, w, ts, stride))
    tile = np.full((1, 2, ts, ts), 0.3, dtype=np.float32)
    plane = h * w * 4
    tracemalloc.start()
    try:
        tracemalloc.reset_peak()
        _junction_run(ji, monkeypatch, h, w, ts, stride, [tile] * n,
                      lambda *a, **k: [])
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert peak < 4.0 * plane, f"peak {peak / plane:.2f} planes"
