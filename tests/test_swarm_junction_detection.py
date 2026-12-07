"""Стык sw-det (п. 1 — сырьё детекции при низком пороге) ↔ sw-p46 (один PIL-образ кадра).

Потоки правили `EnsembleDetector.detect` порознь: sw-det гоняет головы при
`raw_confidence` и отфильтровывает боевые голоса порогом головы, sw-p46 отдаёт
головам вместо ndarray общий PIL-образ кадра. Проверяем вместе:

* боевой выход при включённом сырье равен выходу без сырья (контракт sw-det)
  и на PIL-пути sw-p46;
* все головы при этом получили один и тот же PIL-образ, кадр не тронут;
* размеры в `last_raw["image_wh"]` — размеры кадра (sw-p46 убрал `img` из
  области видимости хвоста, sw-det читает `img_width/img_height` там же).

SAHI подменён заглушкой из `tests/test_detector_no_copy.py`, дополненной порогом
модели (`> confidence_threshold`, как `conf_thres` ultralytics).
"""

import hashlib
import importlib
import sys
import types
from types import SimpleNamespace

import pytest

np = pytest.importorskip("numpy")
Image = pytest.importorskip("PIL.Image")
pytest.importorskip("ensemble_boxes")

from tests.test_detector_no_copy import (  # noqa: E402
    _CALLS,
    _MODELS,
    _fake_sliced_prediction,
    _frame,
    _read_image_as_pil_0_11_36,
)


def _thresholded_prediction(image, detection_model=None, **kw):
    res = _fake_sliced_prediction(image, detection_model=detection_model, **kw)
    thr = detection_model.confidence_threshold
    res.object_prediction_list = [
        p for p in res.object_prediction_list if p.score.value > thr
    ]
    return res


@pytest.fixture
def yd(monkeypatch):
    try:
        import sahi.utils.cv  # noqa: F401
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
    predict.get_sliced_prediction = _thresholded_prediction
    monkeypatch.setitem(sys.modules, "sahi.predict", predict)

    for name in ("modules.yolo_detector.ensemble", "modules.yolo_detector.detector"):
        sys.modules.pop(name, None)
    det_mod = importlib.import_module("modules.yolo_detector.detector")
    ens_mod = importlib.import_module("modules.yolo_detector.ensemble")
    monkeypatch.setattr(
        det_mod.NodeDetector, "_load_sahi_model",
        lambda self: setattr(self, "_sahi_model",
                             SimpleNamespace(confidence_threshold=self.confidence)),
    )
    _CALLS.clear()
    yield SimpleNamespace(det=det_mod, ens=ens_mod)
    for name in ("modules.yolo_detector.ensemble", "modules.yolo_detector.detector"):
        sys.modules.pop(name, None)


#: Пороги под заглушку: её «уверенность» — яркость тёмных пятен (~0.04..0.1).
_HEADS = [dict(m, confidence=0.06) for m in _MODELS]


def _ens(yd, raw):
    return yd.ens.EnsembleDetector(
        models=_HEADS, merge_strategy="wbf", device="cpu",
        confidence_threshold=0.03,
        class_names={0: "a", 1: "b", 2: "c"}, raw_confidence=raw,
    )


def test_raw_capture_on_shared_pil_frame_keeps_combat_output(yd):
    frame = _frame()
    before = hashlib.sha256(frame.tobytes()).hexdigest()

    ref = _ens(yd, None).detect(frame, apply_grayscale=False, apply_reverse_mapping=True)
    _CALLS.clear()

    ens = _ens(yd, 0.02)
    got = ens.detect(frame, apply_grayscale=False, apply_reverse_mapping=True)

    assert ref, "тест не пустой"
    assert got == ref
    # один PIL-образ на все головы и на сырой прогон
    assert len(_CALLS) == len(_MODELS)
    assert all(isinstance(c, Image.Image) for c in _CALLS)
    assert all(c is _CALLS[0] for c in _CALLS)
    assert hashlib.sha256(frame.tobytes()).hexdigest() == before

    raw = ens.last_raw
    assert raw is not None
    assert raw["image_wh"] == [frame.shape[1], frame.shape[0]]
    n_raw = sum(len(h["detections"]) for h in raw["heads"])
    n_combat = sum(
        1 for h in raw["heads"] for d in h["detections"] if d["confidence"] > h["confidence"]
    )
    assert n_raw > n_combat, "сырьё должно нести голоса ниже боевого порога"


def test_sahi_does_not_lift_pil_pixel_ceiling(yd):
    """Стык sw-p43 (потолок PIL 16000², modules/pil_limits.py) ↔ детекция SAHI.

    `sahi.utils.cv.read_image_as_pil` ставит `Image.MAX_IMAGE_PIXELS = None` на
    весь процесс: после первой детекции воркер (граф, маски — тот же процесс)
    молча оставался без потолка п. 51. Детектор возвращает потолок после SAHI.
    """
    from modules.pil_limits import PIL_MAX_IMAGE_PIXELS

    Image.MAX_IMAGE_PIXELS = PIL_MAX_IMAGE_PIXELS
    frame = _frame()
    _ens(yd, 0.02).detect(frame, apply_grayscale=False, apply_reverse_mapping=True)
    assert Image.MAX_IMAGE_PIXELS == PIL_MAX_IMAGE_PIXELS

    # одиночный NodeDetector (SAHI-путь без ансамбля)
    d = yd.det.NodeDetector(weights="x.pt", confidence=0.06, device="cpu", use_sahi=True,
                            sahi_slice_size=128, apply_preprocessing=False)
    d.detect(frame, return_absolute=False, apply_reverse_mapping=False)
    assert Image.MAX_IMAGE_PIXELS == PIL_MAX_IMAGE_PIXELS
