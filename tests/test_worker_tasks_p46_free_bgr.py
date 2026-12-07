"""
П. 46 плана работ: задачи сегментации и перекрёстков не держат лишних копий листа.

- ``task_segment_pipes``: BGR-кадр нужен только оверлею визуализации. При
  ``save_visualizations=False`` к началу инференса его уже нет; при ``True`` —
  жив, и оверлей побайтно тот же, что у старой формулы.
- ``task_detect_junctions``: BGR-кадр не нужен вовсе (дальше только RGB),
  тепловые карты [2, H, W] float32 задаче не нужны — к постобработке их нет.
  Визуализация (из RGB) при включённом флаге — та же.

Задачи гоняются по-настоящему (``task.run``), подменены только БД, загрузчик
конфигурации, модели и их инференс. Живость кадра проверяется слабой ссылкой
на ndarray-подкласс, который отдаёт подменённый ``cv2.imread``.
"""

import sys
import types
import uuid
import weakref
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

np = pytest.importorskip("numpy")
cv2 = pytest.importorskip("cv2")


class _W(np.ndarray):
    """ndarray, на который можно взять weakref."""


H, W = 60, 80


def _sheet():
    rng = np.random.default_rng(46)
    img = np.full((H, W, 3), 230, np.uint8)
    for _ in range(12):
        y, x = rng.integers(0, H - 8), rng.integers(0, W - 8)
        img[y:y + 6, x:x + 6] = rng.integers(0, 90, 3)
    return img


@pytest.fixture
def storage(tmp_path, monkeypatch):
    uid = str(uuid.UUID("46464646-0000-0000-0000-000000000046"))
    d = tmp_path / uid
    for sub in ("original", "segmentation", "skeleton"):
        (d / sub).mkdir(parents=True)
    sheet = _sheet()
    cv2.imwrite(str(d / "original" / "image.png"), sheet)
    cv2.imwrite(str(d / "segmentation" / "pipe_mask.png"),
                ((sheet[:, :, 0] < 128) * 255).astype(np.uint8))
    sk = np.zeros((H, W), np.uint8)
    sk[30, 5:75] = 255
    cv2.imwrite(str(d / "skeleton" / "skeleton_final.png"), sk)
    weights = tmp_path / "w.pt"
    weights.write_bytes(b"\0")
    monkeypatch.setenv("STORAGE_PATH", str(tmp_path))

    # cv2.imread исходного листа → weakref-able ndarray; остальное — как есть
    seen = {}
    real_imread = cv2.imread

    def imread(path, *a, **k):
        arr = real_imread(path, *a, **k)
        if arr is not None and str(path).replace("\\", "/").endswith("original/image.png") and not a:
            arr = arr.view(_W)
            seen["bgr"] = weakref.ref(arr)
        return arr

    monkeypatch.setattr(cv2, "imread", imread)
    return SimpleNamespace(uid=uid, dir=d, sheet=sheet, weights=weights, seen=seen)


def _fake_db(diagram):
    db = MagicMock()

    def query(model):
        q = MagicMock()
        q.filter.return_value.first.return_value = (
            diagram if getattr(model, "__name__", "") == "Diagram" else None)
        return q

    db.query.side_effect = query
    return db


def _common(monkeypatch, mod, status, cfg):
    from app.models import DiagramStatus
    import app.db.session as session_mod
    import app.services.project_loader as pl

    diagram = SimpleNamespace(status=getattr(DiagramStatus, status), error_message=None,
                              error_stage=None)
    monkeypatch.setattr(session_mod, "SessionLocal", lambda: _fake_db(diagram))
    monkeypatch.setattr(pl, "get_project_loader",
                        lambda: SimpleNamespace(load=lambda code: cfg))
    for name in ("check_deleted",):
        monkeypatch.setattr(mod, name, lambda *a, **k: False)
    monkeypatch.setattr(mod, "start_stage", lambda *a, **k: SimpleNamespace(id=1))
    monkeypatch.setattr(mod, "make_step_reporter", lambda *a, **k: (lambda *_: None))
    for name in ("complete_stage", "fail_stage", "set_diagram_error", "persist_failed_attempt"):
        monkeypatch.setattr(mod, name, MagicMock())
    import worker.utils.device as dev
    monkeypatch.setattr(dev, "resolve_device", lambda: "cpu")
    # torch задачи берут лениво (внутри функции); в CI-окружении (api+ui+dev) его
    # нет — заглушка той поверхности, что задачам нужна на cpu
    fake_torch = types.ModuleType("torch")
    fake_torch.device = lambda name: SimpleNamespace(type=str(name))
    fake_torch.load = lambda *a, **k: {"config": {}, "model_state_dict": {}, "epoch": 1}
    fake_torch.cuda = SimpleNamespace(empty_cache=lambda: None)
    monkeypatch.setitem(sys.modules, "torch", fake_torch)
    return diagram


# ─────────────────────────── сегментация ───────────────────────────

def _old_overlay(image_bgr, pipe_mask, node_mask):
    """Оверлей worker/tasks/segmentation.py (старая и новая формула одна)."""
    overlay = image_bgr.copy()
    green = np.zeros_like(overlay)
    green[:, :, 1] = 255
    mask_bool = pipe_mask > 127
    overlay[mask_bool] = cv2.addWeighted(overlay[mask_bool], 0.6, green[mask_bool], 0.4, 0)
    node_contours, _ = cv2.findContours((node_mask > 127).astype(np.uint8),
                                        cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    cv2.drawContours(overlay, node_contours, -1, (0, 0, 255), 2)
    return overlay


@pytest.mark.parametrize("vis", [False, True])
def test_segmentation_frees_bgr_only_without_visualization(storage, monkeypatch, vis):
    import worker.tasks.segmentation as seg

    cfg = SimpleNamespace(
        name="t", save_visualizations=vis,
        segmentation=SimpleNamespace(
            weights=str(storage.weights), architecture="a", encoder_name="e",
            in_channels=4, classes=1, decoder_attention_type=None, dual_head_a=False,
            tile_size=32, overlap=8, batch_size=1, threshold=0.5, use_tta=False,
            binarize=False, binarize_method="otsu", postprocess=False,
            postprocess_config=None,
        ),
    )
    _common(monkeypatch, seg, "SEGMENTING", cfg)
    alive = {}

    class _Engine:
        def __init__(self, **kw):
            pass

        def predict(self, image_rgb, node_mask, **kw):
            alive["bgr_at_predict"] = storage.seen["bgr"]() is not None
            mask = ((image_rgb[:, :, 2] < 128) * 255).astype(np.uint8)
            return {"mask": mask, "n_tiles": 1, "time_sec": 0.0, "coverage_pct": 1.0}

    arch = types.ModuleType("pipe_segmentation.model.architecture")
    arch.create_model = lambda **k: MagicMock()
    arch.load_checkpoint = lambda *a, **k: None
    eng = types.ModuleType("pipe_segmentation.inference.engine")
    eng.TiledInference = _Engine
    monkeypatch.setitem(sys.modules, "pipe_segmentation.model.architecture", arch)
    monkeypatch.setitem(sys.modules, "pipe_segmentation.inference.engine", eng)
    skel = types.ModuleType("worker.tasks.skeleton")
    skel.task_skeletonize = MagicMock()
    monkeypatch.setitem(sys.modules, "worker.tasks.skeleton", skel)
    upserts = []
    monkeypatch.setattr(seg, "upsert_artifact", lambda *a, **k: upserts.append(a[2]))

    res = seg.task_segment_pipes.run(storage.uid, "t")
    assert res["status"] == "success"

    seg_dir = storage.dir / "segmentation"
    pipe_mask = cv2.imread(str(seg_dir / "pipe_mask.png"), cv2.IMREAD_GRAYSCALE)
    assert pipe_mask.tobytes() == ((storage.sheet[:, :, 0] < 128) * 255).astype(np.uint8).tobytes()
    overlay_path = seg_dir / "segmentation_overlay.png"
    if vis:
        # визуализация включена: BGR держим, оверлей — та же формула
        assert alive["bgr_at_predict"] is True
        node = cv2.imread(str(seg_dir / "node_mask.png"), cv2.IMREAD_GRAYSCALE)
        ref = _old_overlay(storage.sheet, pipe_mask, node)
        assert cv2.imread(str(overlay_path)).tobytes() == ref.tobytes()
        assert len(upserts) == 3
    else:
        # без визуализации вторая копия листа к инференсу уже освобождена
        assert alive["bgr_at_predict"] is False
        assert not overlay_path.exists() and len(upserts) == 2


# ─────────────────────────── перекрёстки ───────────────────────────

def _fake_vis(img_rgb, skeleton, junctions, bridges, square_size):
    out = img_rgb.copy()
    out[skeleton > 0] = (255, 0, 0)
    for p in junctions:
        cv2.rectangle(out, (p["x"] - 2, p["y"] - 2), (p["x"] + 2, p["y"] + 2), (0, 255, 0), 1)
    return out


@pytest.mark.parametrize("vis", [False, True])
def test_junction_drops_bgr_and_heatmaps(storage, monkeypatch, vis):
    import worker.tasks.junction as jt

    cfg = SimpleNamespace(
        name="t", save_visualizations=vis,
        junction_seg=SimpleNamespace(
            weights=str(storage.weights), tile_size=32, overlap=8, batch_size=1,
            junction_threshold=0.5, bridge_threshold=0.5, nms_kernel=3, square_size=5,
            nms_radius=0,  # поле П11 (sw-p11), 0 = NMS по радиусу выключен
        ),
    )
    _common(monkeypatch, jt, "SKELETONIZED_FINAL", cfg)
    alive = {}
    hm_ref = {}
    rgb_seen = {}

    def run_inference(model, img_rgb, pipe_mask, skeleton, device, **kw):
        alive["bgr_at_inference"] = storage.seen["bgr"]() is not None
        rgb_seen["rgb"] = img_rgb.copy()
        hm = np.zeros((2, H, W), np.float32).view(_W)
        hm_ref["hm"] = weakref.ref(hm)
        return {"junction_points": [{"x": 10, "y": 30, "confidence": 0.9}],
                "bridge_points": [], "heatmaps": hm, "n_tiles": 1, "time_sec": 0.0}

    def create_binary_mask(h, w, pts, sq):
        alive.setdefault("heatmaps_at_postprocess", hm_ref["hm"]() is not None)
        m = np.zeros((h, w), np.uint8)
        for p in pts:
            m[p["y"], p["x"]] = 255
        return m

    inf = types.ModuleType("junction_segmentation.inference")
    inf.run_inference = run_inference
    inf.create_binary_mask = create_binary_mask
    inf.create_visualization = _fake_vis
    inf.skeletonize_mask = lambda m: m
    cfgmod = types.ModuleType("junction_segmentation.config")
    cfgmod.Config = lambda: SimpleNamespace()
    model_mod = types.ModuleType("junction_segmentation.model")
    model_mod.JunctionSegModel = lambda cfg: MagicMock()
    for name, m in (("junction_segmentation.inference", inf),
                    ("junction_segmentation.config", cfgmod),
                    ("junction_segmentation.model", model_mod)):
        monkeypatch.setitem(sys.modules, name, m)

    res = jt.task_detect_junctions.run(storage.uid, "t")
    assert res["status"] == "success" and res["junction_count"] == 1

    assert alive["bgr_at_inference"] is False
    assert alive["heatmaps_at_postprocess"] is False
    # RGB, который получила модель, — тот же лист
    assert rgb_seen["rgb"].tobytes() == cv2.cvtColor(storage.sheet, cv2.COLOR_BGR2RGB).tobytes()
    jdir = storage.dir / "junction"
    assert (jdir / "junction_mask.png").exists() and (jdir / "points.json").exists()
    vis_path = jdir / "visualization.png"
    if vis:
        sk = cv2.imread(str(storage.dir / "skeleton" / "skeleton_final.png"), cv2.IMREAD_GRAYSCALE)
        ref = cv2.cvtColor(_fake_vis(cv2.cvtColor(storage.sheet, cv2.COLOR_BGR2RGB), sk,
                                     [{"x": 10, "y": 30}], [], 5), cv2.COLOR_RGB2BGR)
        assert cv2.imread(str(vis_path)).tobytes() == ref.tobytes()
    else:
        assert not vis_path.exists()
