# -*- coding: utf-8 -*-
"""Пункт 48 плана работ — вкладки «Трубы» и «Перекрёстки» не замерзают.

Тяжёлая подготовка листа (пороги масок, серый, рамки COCO, медианная толщина,
первый проход эндпоинтов, пятна перекрёстков) ушла в поток загрузчика; в
GUI-потоке — только `QPixmap.fromImage` и сцена. Результат обязан быть
побайтно прежним: здесь эталон — дословные копии прежних функций (06e1e74),
на листе R то же сверено скриптом `_scratch/swarm_2026-12-06/work_p48/golden_R.py`.
"""
import os
import threading

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import numpy as np                                               # noqa: E402
import pytest                                                    # noqa: E402

pytest.importorskip("PySide6")

from PySide6.QtCore import QThread                               # noqa: E402
from PySide6.QtGui import QColor, QImage, QPainter, QPen         # noqa: E402
from PySide6.QtWidgets import QApplication                       # noqa: E402

from ui.editors import mask_prep                                 # noqa: E402
from ui.editors import polyline_mask_editor as pme               # noqa: E402
from ui.editors import square_mask_editor as sme                 # noqa: E402

W, H = 257, 173


@pytest.fixture(scope="module")
def qapp():
    return QApplication.instance() or QApplication([])


# ── эталон: прежние функции дословно (06e1e74) ──────────────────────────

def _old_to_np(qimg):
    qimg = qimg.convertToFormat(QImage.Format.Format_ARGB32)
    w, h = qimg.width(), qimg.height()
    return np.frombuffer(qimg.bits(), dtype=np.uint8).reshape((h, w, 4)).copy()


def _old_to_q(arr):
    h, w = arr.shape[:2]
    return QImage(arr.data, w, h, w * 4, QImage.Format.Format_ARGB32).copy()


def _old_mask_colored(mask_qimage, color):
    arr = _old_to_np(mask_qimage)
    brightness = arr[:, :, :3].mean(axis=2)
    result = np.zeros_like(arr)
    mask = brightness >= 128
    result[mask, 0] = color.blue()
    result[mask, 1] = color.green()
    result[mask, 2] = color.red()
    result[mask, 3] = 255
    return _old_to_q(result)


def _old_darkened(original, brightness=0.4):
    arr = _old_to_np(original)
    gray = (
        0.114 * arr[:, :, 0].astype(np.float32)
        + 0.587 * arr[:, :, 1].astype(np.float32)
        + 0.299 * arr[:, :, 2].astype(np.float32)
    )
    gray = (gray * brightness).clip(0, 255).astype(np.uint8)
    result = np.zeros((arr.shape[0], arr.shape[1], 4), dtype=np.uint8)
    result[:, :, 0] = gray
    result[:, :, 1] = gray
    result[:, :, 2] = gray
    result[:, :, 3] = 255
    return _old_to_q(result)


def _old_median_thickness(mask_qimage):
    import cv2
    from skimage.morphology import skeletonize
    arr = _old_to_np(mask_qimage)
    binary = (arr[:, :, :3].mean(axis=2) >= 128).astype(np.uint8)
    if binary.sum() < 10:
        return None
    dist = cv2.distanceTransform(binary, cv2.DIST_L2, 5)
    vals = dist[skeletonize(binary > 0)]
    if vals.size == 0:
        return None
    return max(1, int(round(float(np.median(vals)) * 2.0)))


def _bytes(img):
    img = img.convertToFormat(QImage.Format.Format_ARGB32)
    return bytes(img.constBits())


# ── данные ───────────────────────────────────────────────────────────────

def _from_bgra(arr):
    return _old_to_q(np.ascontiguousarray(arr))


@pytest.fixture(scope="module")
def images(qapp, tmp_path_factory):
    rng = np.random.default_rng(48)
    root = tmp_path_factory.mktemp("p48")
    orig = rng.integers(0, 256, (H, W, 4), dtype=np.uint8)
    orig[:, :, 3] = 255
    # маска: линии пером 7 + пиксели у самого порога (суммы 383/384/385)
    m = QImage(W, H, QImage.Format.Format_ARGB32)
    m.fill(QColor(0, 0, 0))
    p = QPainter(m)
    p.setPen(QPen(QColor(255, 255, 255), 7))
    p.drawLine(30, 30, 220, 30)
    p.drawLine(120, 30, 120, 150)
    p.drawLine(30, 150, 200, 150)
    p.end()
    marr = _old_to_np(m)
    for i, bgr in enumerate([(127, 128, 128), (128, 128, 128), (129, 128, 128),
                             (255, 0, 128), (255, 0, 129), (0, 255, 128)]):
        marr[5:9, 5 + 6 * i:9 + 6 * i, :3] = bgr
    paths = {}
    paths["original"] = root / "original.png"
    assert _from_bgra(orig).save(str(paths["original"]))
    paths["mask"] = root / "mask.png"
    assert _from_bgra(marr).save(str(paths["mask"]))
    seg = marr.copy()
    seg[60:64, 20:200, :3] = 255
    paths["seg"] = root / "seg.png"
    assert _from_bgra(seg).save(str(paths["seg"]))
    sq = np.zeros_like(marr)
    sq[:, :, 3] = 255
    sq[40:55, 40:55, :3] = 255
    sq[100:104, 100:150, :3] = 200
    sq[10:12, 10:12, :3] = 255         # мельче 3 px — не пятно
    paths["junction"] = root / "junction.png"
    assert _from_bgra(sq).save(str(paths["junction"]))
    br = np.zeros_like(marr)
    br[:, :, 3] = 255
    br[120:140, 60:80, 2] = 255
    br[120:140, 60:80, 1] = 200        # сумма 455 → белый
    paths["bridge"] = root / "bridge.png"
    assert _from_bgra(br).save(str(paths["bridge"]))
    paths["coco"] = root / "coco.json"
    import json
    paths["coco"].write_text(json.dumps({
        "categories": [{"id": 1, "name": "valve"}, {"id": 2, "name": "truba"}],
        "annotations": [
            {"id": 1, "category_id": 1, "bbox": [100.4, 20.6, 40.2, 20.1]},
            {"id": 2, "category_id": 1, "bbox": [10, 10, 5, 5],
             "segmentation": [[60.5, 60, 90, 62.5, 80, 90.2]]},
            {"id": 3, "category_id": 2, "bbox": [5, 5, 30, 4]},
        ]}), encoding="utf-8")
    return {k: str(v) for k, v in paths.items()}


# ── тесты ────────────────────────────────────────────────────────────────

def test_threshold_uint16_exhaustive():
    """`mean>=128` ≡ `B+G+R>=384` в uint16 на всех 256³ сочетаниях."""
    v = np.arange(256, dtype=np.uint8)
    b, g, r = np.meshgrid(v, v, v, indexing="ij")
    arr = np.stack([b, g, r, np.zeros_like(b)], axis=-1).reshape(256 * 256, 256, 4)
    old = arr[:, :, :3].mean(axis=2) >= 128
    assert np.array_equal(mask_prep.white_ge128(arr), old)


def test_qimage_equal(qapp, images):
    """Пороги масок и подложка — побайтно как прежде (включая 8-бит серый)."""
    mask = QImage(images["mask"])
    assert _bytes(pme._make_black_transparent_fast(mask)) == _bytes(
        _old_mask_colored(mask, QColor(255, 255, 255)))
    for c in (QColor(0, 120, 255), QColor(0, 255, 0), QColor(255, 0, 0)):
        assert _bytes(pme._make_mask_colored(mask, c)) == _bytes(_old_mask_colored(mask, c))
        assert _bytes(sme._make_mask_rgba_fast(mask, c)) == _bytes(_old_mask_colored(mask, c))
    orig = QImage(images["original"])
    for bright in (0.05, 0.4, 0.7, 1.0):
        assert _bytes(pme._make_grayscale_darkened(orig, bright)) == _bytes(
            _old_darkened(orig, bright))


def test_dim_slider_grayscale8_equal(qapp, images):
    """Путь `Format_Grayscale8` из кэша серого = прежний ARGB32 побайтно."""
    orig = QImage(images["original"])
    gray = mask_prep.gray_f32(orig)
    for d in range(0, 96, 5):
        bright = max(0.05, min(1.0, 1.0 - d / 100.0))
        g8 = mask_prep.gray8_to_qimage(mask_prep.darken_gray8(gray, bright))
        assert g8.format() == QImage.Format.Format_Grayscale8
        assert _bytes(g8) == _bytes(_old_darkened(orig, bright)), d


def test_median_thickness_equal(qapp, images):
    for key in ("mask", "seg"):
        img = QImage(images[key])
        assert pme._estimate_median_thickness(img) == _old_median_thickness(img)


def _prepare_in_thread(fn, **kw):
    """Подготовка в чужом потоке — как в загрузчике."""
    out = {}
    t = threading.Thread(target=lambda: out.update(d=fn(**kw)))
    t.start()
    t.join()
    return out["d"]


def _pipe_kw(images):
    return dict(original_path=images["original"], mask_path=images["mask"],
                coco_path=images["coco"], pipe_mask_path=images["seg"])


def test_qimage_equal_pipe_prepared_in_thread(qapp, images):
    """Редактор труб, собранный из подготовленного в потоке, = прежнему пути."""
    data = _prepare_in_thread(pme.prepare_pipe_load, **_pipe_kw(images))
    ed = pme.PolylineMaskEditor()
    assert ed.load_prepared(data)
    orig = QImage(images["original"])
    assert _bytes(ed.original_item.pixmap().toImage()) == _bytes(_old_darkened(orig, 0.4))
    assert _bytes(ed.mask_image) == _bytes(
        _old_mask_colored(QImage(images["mask"]), QColor(255, 255, 255)))
    assert _bytes(ed.pipe_mask_image) == _bytes(
        _old_mask_colored(QImage(images["seg"]), QColor(0, 120, 255)))
    assert ed.median_thickness == _old_median_thickness(QImage(images["seg"]))
    # эндпоинты из потока = полному проходу в GUI (прежний `_ep_refresh`)
    got = set(ed.endpoint_overlay.items)
    ed.endpoint_overlay.clear()
    ed._ep_refresh()
    assert got == set(ed.endpoint_overlay.items)
    # рамки COCO = прежней отрисовке методом редактора
    assert _bytes(ed.bbox_frames_item.pixmap().toImage()) == _bytes(ed._render_bbox_frames())


def test_junction_prepared_in_thread_equal(qapp, images):
    kw = dict(original_path=images["original"], mask1_path=images["junction"],
              mask2_path=images["bridge"], skeleton_path=images["mask"],
              coco_path=images["coco"])
    data = _prepare_in_thread(sme.prepare_junction_load, **kw)
    ed = sme.SquareMaskEditor()
    assert ed.load_prepared(data)
    assert _bytes(ed.bg_item.pixmap().toImage()) == _bytes(
        _old_darkened(QImage(images["original"]), 0.4))
    assert _bytes(ed.mask1_image) == _bytes(
        _old_mask_colored(QImage(images["junction"]), QColor(255, 255, 255)))
    assert _bytes(ed.mask2_image) == _bytes(
        _old_mask_colored(QImage(images["bridge"]), QColor(255, 0, 0)))
    assert _bytes(ed.skeleton_image) == _bytes(
        _old_mask_colored(QImage(images["mask"]), QColor(0, 255, 0)))
    from_thread = [(b["x1"], b["y1"], b["x2"], b["y2"], b["cls"]) for b in ed._blobs]
    ed._detect_blobs()          # прежний счёт по маскам в GUI
    here = [(b["x1"], b["y1"], b["x2"], b["y2"], b["cls"]) for b in ed._blobs]
    assert from_thread == here and len(here) == 3


def test_underlay_not_recomputed_same_dim(qapp, images, monkeypatch):
    """`apply_saved_appearance` с той же затемнённостью лист не пересчитывает."""
    calls = []
    real = mask_prep.gray8_to_qimage

    def spy(g8):
        calls.append(1)
        return real(g8)

    for mod, ed_cls, kw in (
        (pme, pme.PolylineMaskEditor, _pipe_kw(images)),
        (sme, sme.SquareMaskEditor, dict(original_path=images["original"],
                                         mask1_path=images["junction"])),
    ):
        monkeypatch.setattr(mod, "gray8_to_qimage", spy)
        ed = ed_cls()
        ed.load_images(**kw)
        calls.clear()
        ed.set_background_darkness(0.6)     # дефолт «Затемнение фона» 60 %
        assert calls == [], mod.__name__
        ed.set_background_darkness(0.3)
        assert calls == [1], mod.__name__


def test_downloader_prepare_runs_off_gui_thread(qapp, tmp_path):
    """Подготовка идёт в потоке загрузчика, итог приезжает в `finished`."""
    from ui.services.artifact_downloader import ArtifactDownloader, artifact, one

    class Api:
        def download_artifact(self, uid, art_type, dest):
            dest.write_bytes(b"x")

    seen = {}

    def prepare(arts):
        seen["thread"] = threading.get_ident()
        seen["keys"] = set(arts)
        return {"img": QImage(4, 4, QImage.Format.Format_ARGB32), "arr": np.ones(3)}

    def run(prep):
        th = QThread()
        dl = ArtifactDownloader(Api(), "u48", tmp_path,
                                (one(artifact("original_image", "o.png"), required=True),),
                                prepare=prep)
        dl.moveToThread(th)
        got = {}
        dl.finished.connect(got.update)
        dl.finished.connect(th.quit)
        th.started.connect(dl.run)
        th.start()
        while not th.wait(10):
            qapp.processEvents()
        qapp.processEvents()
        return got

    got = run(prepare)
    assert seen["thread"] != threading.get_ident()
    assert seen["keys"] == {"original_image"}
    prepared = got[mask_prep.PREPARED_KEY]
    assert isinstance(prepared["img"], QImage) and prepared["arr"].tolist() == [1, 1, 1]

    def broken(arts):
        raise RuntimeError("сбой подготовки")

    got = run(broken)       # сбой подготовки загрузку не валит
    assert "original_image" in got and mask_prep.PREPARED_KEY not in got


def test_gui_lag_on_open(qapp, images):
    """В GUI-потоке после подготовки — только сцена (порог с запасом на CI)."""
    import time
    data = _prepare_in_thread(pme.prepare_pipe_load, **_pipe_kw(images))
    ed = pme.PolylineMaskEditor()
    t = time.perf_counter()
    ed.load_prepared(data)
    assert time.perf_counter() - t < 0.5
