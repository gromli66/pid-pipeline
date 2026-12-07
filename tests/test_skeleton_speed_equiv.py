"""П. 44 плана работ: скелет без полнокадровых проходов — новая версия побайтно = старой.

Эталон — дословные копии функций базы 06e1e74 в tests/_skeleton_legacy_ref.py.
Золотой тест на реальном листе R — вне pytest (скрипт стенда swarm_2026-12-06/work_p44/).
"""
import importlib
import sys
from pathlib import Path

import cv2
import numpy as np
import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tests"))

import _skeleton_legacy_ref as legacy  # noqa: E402
from modules.skeleton_extension import core  # noqa: E402
from modules.skeleton_extension import fast_ops  # noqa: E402
from modules.skeleton_extension import mask_generation  # noqa: E402
from modules import mask_refinement  # noqa: E402


# ---------------------------------------------------------------- синтетика
def _scene(seed, h=700, w=900):
    """Лист: линии разной толщины и цвета, маска труб с разрывами, узлы-прямоугольники."""
    rng = np.random.default_rng(seed)
    img = np.full((h, w, 3), 255, np.uint8)
    pipe = np.zeros((h, w), np.uint8)
    for _ in range(40):
        y0, x0 = int(rng.integers(0, h)), int(rng.integers(0, w))
        if rng.random() < 0.5:
            y1, x1 = y0, int(rng.integers(0, w))
        else:
            y1, x1 = int(rng.integers(0, h)), x0
        t = int(rng.integers(1, 7))
        color = tuple(int(c) for c in rng.integers(0, 90, 3))
        cv2.line(img, (x0, y0), (x1, y1), color, t)
        cv2.line(pipe, (x0, y0), (x1, y1), 255, t + 2)
    # разрывы маски труб — чтобы были концы и BFS/направленные линии
    for _ in range(60):
        y, x = int(rng.integers(0, h)), int(rng.integers(0, w))
        pipe[max(0, y - 4):y + 4, max(0, x - 4):x + 4] = 0
    nodes = np.zeros((h, w), np.uint8)
    for _ in range(8):
        y, x = int(rng.integers(0, h - 40)), int(rng.integers(0, w - 40))
        cv2.rectangle(img, (x, y), (x + 30, y + 25), (0, 0, 0), 2)
        nodes[y:y + 25, x:x + 30] = 255
    return img, pipe, nodes


def _random_skeleton(seed, h=300, w=400):
    from skimage.morphology import skeletonize
    rng = np.random.default_rng(seed)
    m = np.zeros((h, w), np.uint8)
    for _ in range(25):
        pts = rng.integers(0, [w, h], size=(2, 2))
        cv2.line(m, tuple(int(v) for v in pts[0]), tuple(int(v) for v in pts[1]), 1, int(rng.integers(1, 5)))
    return skeletonize(m > 0).astype(np.uint8)


# ---------------------------------------------------------------- trace_from_endpoint
@pytest.mark.parametrize("seed", range(5))
def test_trace_from_endpoint_set_equiv(seed):
    sk = _random_skeleton(seed)
    ys, xs = np.where(sk > 0)
    rng = np.random.default_rng(100 + seed)
    pick = rng.choice(len(ys), size=min(400, len(ys)), replace=False)
    for i in pick:
        for ep in ((ys[i], xs[i]), (int(ys[i]), int(xs[i]))):
            for L in (1, 5, 15, 600):
                assert core.trace_from_endpoint(sk, ep, L) == legacy.trace_from_endpoint(sk, ep, L)


def test_trace_from_endpoint_no_fullframe_alloc(monkeypatch):
    sk = _random_skeleton(7)
    ys, xs = np.where(sk > 0)

    def boom(*a, **k):
        raise AssertionError("полнокадровый zeros_like в trace_from_endpoint")

    monkeypatch.setattr(core.np, "zeros_like", boom)
    core.trace_from_endpoint(sk, (ys[0], xs[0]), 15)


# ---------------------------------------------------------------- BFS
def _bfs_inputs(seed, with_bg):
    img, pipe, nodes = _scene(seed)
    from skimage.morphology import skeletonize
    gray = cv2.adaptiveThreshold(np.min(img, axis=2), 255, cv2.ADAPTIVE_THRESH_GAUSSIAN_C,
                                 cv2.THRESH_BINARY, 51, 10)
    skel = skeletonize(pipe > 127).astype(np.uint8) * 255
    skel[nodes > 0] = 0
    ends = core.find_skeleton_endpoints(skel > 0) if hasattr(core, "find_skeleton_endpoints") else []
    ends = [tuple(e) for e in ends]
    n_lab, labels = cv2.connectedComponents((skel > 127).astype(np.uint8), connectivity=8)
    ep2c = {i: int(labels[e[0], e[1]]) for i, e in enumerate(ends)}
    rng = np.random.default_rng(seed)
    prot = np.zeros_like(pipe)
    for e in ends[::3]:
        prot[max(0, e[0] - 6):e[0] + 6, max(0, e[1] - 6):e[1] + 6] = 255
    connected = set(int(i) for i in rng.choice(len(ends), size=len(ends) // 5, replace=False)) if ends else set()
    remaining = [e for i, e in enumerate(ends) if i not in connected]
    rem_idx = [i for i in range(len(ends)) if i not in connected]
    cfg = {"bfs_max_depth": 400, "bfs_mask_tolerance": 5}
    if with_bg:
        bg = np.zeros_like(nodes)
        bg[:, : nodes.shape[1] // 2] = nodes[:, : nodes.shape[1] // 2]
        cfg["background_node_mask"] = bg
    return (remaining, rem_idx, skel, nodes, gray, prot, ep2c, ends, connected, labels, cfg)


@pytest.mark.parametrize("seed", [0, 1, 3, 4])  # сид 2 с bg — путей нет, проверять нечего
@pytest.mark.parametrize("with_bg", [False, True])
def test_bfs_flat_index_equal(seed, with_bg):
    args = _bfs_inputs(seed, with_bg)
    assert len(args[0]) > 5, "синтетика без концов — тест ничего не проверяет"
    old = legacy.bfs_connect_endpoints(*args, verbose=False)
    new = core.bfs_connect_endpoints(*args, verbose=False)
    assert np.array_equal(old[0], new[0])
    assert old[1] == new[1]
    assert old[2] == new[2]
    assert [(p["type"], p["ep_idx"], [tuple(map(int, q)) for q in p["points"]]) for p in old[3]] == \
           [(p["type"], p["ep_idx"], [tuple(map(int, q)) for q in p["points"]]) for p in new[3]]
    assert any(p["type"] != "no_path" for p in new[3]), "ни одного найденного пути — тест слабый"


# ---------------------------------------------------------------- min / dilate / refine
@pytest.mark.parametrize("shape", [(37, 53, 3), (5, 7, 3), (64, 64, 4), (16, 16, 2)])
def test_cv2_min_equals_np_min(shape):
    rng = np.random.default_rng(1)
    img = rng.integers(0, 256, size=shape, dtype=np.uint8)
    assert np.array_equal(fast_ops.min_channels(img), np.min(img, axis=2))
    img_nc = np.asfortranarray(img)
    assert np.array_equal(fast_ops.min_channels(img_nc), np.min(img_nc, axis=2))


@pytest.mark.parametrize("tile", [1024, 64, 37])
def test_adaptive_dilate_tiled_equal(tile):
    rng = np.random.default_rng(tile)
    H, W = 300, 420
    n = 3000
    # точки у краёв листа и у границ тайлов
    ys = np.concatenate([rng.integers(0, H, n), np.array([0, H - 1, 0, H - 1, tile - 1, tile, tile + 1])])
    xs = np.concatenate([rng.integers(0, W, n), np.array([0, 0, W - 1, W - 1, tile, tile - 1, tile + 2])])
    ys = np.clip(ys, 0, H - 1)
    xs = np.clip(xs, 0, W - 1)
    pts = np.unique(ys * W + xs)
    ys, xs = pts // W, pts % W
    diam = rng.choice(np.arange(3, 42, 2), size=len(ys))
    old = np.zeros((H, W), np.uint8)
    for d in np.unique(diam):
        g = np.zeros((H, W), np.uint8)
        g[ys[diam == d], xs[diam == d]] = 1
        old = np.maximum(old, cv2.dilate(g, cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (d, d))))
    new = fast_ops.dilate_groups_tiled((H, W), ys, xs, diam, tile=tile)
    assert np.array_equal(old, new)


def test_adaptive_dilate_function_equal():
    sk = _random_skeleton(3, 500, 600)
    rng = np.random.default_rng(3)
    tm = rng.uniform(0, 41, sk.shape).astype(np.float32)
    o_mask, o_st = legacy._adaptive_dilate(sk, tm)
    n_mask, n_st = mask_generation._adaptive_dilate(sk, tm)
    assert np.array_equal(o_mask, n_mask) and o_st == n_st


@pytest.mark.parametrize("seed", range(3))
def test_thickness_vectorized_equal(seed):
    """refine_pipe_mask целиком: векторная толщина + тайлы + cv2.min = старому."""
    img, pipe, nodes = _scene(seed)
    pm = (pipe > 127).astype(np.uint8)
    nm = (nodes > 127).astype(np.uint8)
    o, o_st = legacy.refine_pipe_mask(pm, img, nm)
    n, n_st = mask_refinement.refine_pipe_mask(pm, img, nm)
    assert np.array_equal(o, n)
    o_st.pop("time"); n_st.pop("time")
    assert o_st == n_st


# ---------------------------------------------------------------- чтение масок
def _old_read(p):
    m = cv2.imread(str(p))
    return cv2.cvtColor(m, cv2.COLOR_BGR2GRAY) if m is not None and len(m.shape) == 3 else m


def test_grayscale_read_equal(tmp_path):
    rng = np.random.default_rng(5)
    for name, arr in {
        "bin.png": (rng.random((80, 90)) > 0.5).astype(np.uint8) * 255,
        "gray_any.png": rng.integers(0, 256, (80, 90), dtype=np.uint8),  # не только 0/255 — тоже точно
    }.items():
        p = tmp_path / name
        cv2.imwrite(str(p), arr)
        assert fast_ops._png_is_gray8(str(p))
        assert np.array_equal(fast_ops.read_mask_gray(str(p)), _old_read(p))


def test_mask_only_0_255(tmp_path, monkeypatch):
    """Цветной PNG (upload_validated_mask принимает любой) — быстрый путь не берётся, результат старый."""
    rng = np.random.default_rng(6)
    color = rng.integers(0, 256, (60, 70, 3), dtype=np.uint8)
    p = tmp_path / "color.png"
    cv2.imwrite(str(p), color)
    assert not fast_ops._png_is_gray8(str(p))
    # IMREAD_GRAYSCALE на цветном PNG расходится со старым путём на пороге — поэтому и нужна проверка
    calls = []
    real = cv2.imread

    def spy(path, flags=cv2.IMREAD_COLOR):
        calls.append(flags)
        return real(path, flags)

    monkeypatch.setattr(fast_ops.cv2, "imread", spy)
    assert np.array_equal(fast_ops.read_mask_gray(str(p)), _old_read(p))
    assert cv2.IMREAD_GRAYSCALE not in calls
    # 16-битный серый и JPEG — тоже старый путь
    p16 = tmp_path / "g16.png"
    cv2.imwrite(str(p16), (rng.integers(0, 65535, (20, 20))).astype(np.uint16))
    assert not fast_ops._png_is_gray8(str(p16))
    pj = tmp_path / "m.jpg"
    cv2.imwrite(str(pj), (rng.random((20, 20)) > 0.5).astype(np.uint8) * 255)
    assert not fast_ops._png_is_gray8(str(pj))
    assert np.array_equal(fast_ops.read_mask_gray(str(pj)), _old_read(pj))
    assert fast_ops.read_mask_gray(str(tmp_path / "missing.png")) is None


# ---------------------------------------------------------------- весь process_single_image
@pytest.mark.parametrize("simple", [False, True])
def test_process_single_image_equal(tmp_path, monkeypatch, simple):
    """Конвейер skeleton_extension целиком: новая версия = старой (эталонные функции подставлены)."""
    proc = importlib.import_module("modules.skeleton_extension.processing")
    img, pipe, nodes = _scene(11, 600, 800)
    po, pp, pn = tmp_path / "o.png", tmp_path / "p.png", tmp_path / "n.png"
    cv2.imwrite(str(po), img)
    cv2.imwrite(str(pp), pipe)
    cv2.imwrite(str(pn), nodes)
    cfg = dict(simple_mode=simple, node_boundary_expansion=1, trim_length=10, trim_protection=15, mask_width=8,
               extend_radius=5, direction_trace_length=5, max_line_length=600, endpoint_search_radius=5,
               endpoint_line_white_tolerance=2, skeleton_search_radius=5, skeleton_line_white_tolerance=2,
               bfs_max_depth=1000, bfs_iterations=1, bfs_mask_tolerance=5, remove_orphans=False,
               orphan_trim_length=5, orphan_touch_distance=3, debug=False)
    assert proc.process_single_image(str(po), str(pp), str(pn), str(tmp_path / "m_new.png"),
                                     str(tmp_path / "s_new.png"), dict(cfg))
    with monkeypatch.context() as m:
        m.setattr(core, "trace_from_endpoint", legacy.trace_from_endpoint)
        m.setattr(proc, "bfs_connect_endpoints", legacy.bfs_connect_endpoints)
        m.setattr(proc, "read_mask_gray", _old_read)
        m.setattr(proc, "min_channels", lambda a: np.min(a, axis=2))
        assert proc.process_single_image(str(po), str(pp), str(pn), str(tmp_path / "m_old.png"),
                                         str(tmp_path / "s_old.png"), dict(cfg))
    for a, b in (("s_new.png", "s_old.png"), ("m_new.png", "m_old.png")):
        assert (tmp_path / a).read_bytes() == (tmp_path / b).read_bytes(), a


# ---------------------------------------------------------------- bg_mask (из п. 40)
def test_no_background_ann_gives_none(tmp_path):
    from worker.tasks.skeleton import _build_background_node_mask
    nm = tmp_path / "node_mask.png"
    cv2.imwrite(str(nm), np.zeros((50, 60), np.uint8))
    coco = {"annotations": [{"category_id": 1, "bbox": [1, 2, 10, 10]}]}
    assert _build_background_node_mask(coco, {7}, nm) is None
    assert _build_background_node_mask(coco, set(), nm) is None
    m = _build_background_node_mask(coco, {1}, nm)
    assert m.shape == (50, 60) and m.dtype == np.uint8 and set(np.unique(m)) <= {0, 255} and m.any()


def test_bg_none_equals_zero_mask():
    """None и пустая маска background дают тот же выход BFS."""
    args = list(_bfs_inputs(2, False))
    cfg_none = dict(args[-1])
    cfg_zero = dict(args[-1], background_node_mask=np.zeros_like(args[3]))
    a = core.bfs_connect_endpoints(*args[:-1], cfg_none, verbose=False)
    b = core.bfs_connect_endpoints(*args[:-1], cfg_zero, verbose=False)
    assert np.array_equal(a[0], b[0]) and a[1] == b[1] and a[2] == b[2]


# ---------------------------------------------------------------- red-team (п. 44)
def test_redteam_trace_endpoint_on_border():
    """Концы на краю/в углу листа: соседи за кадром не должны ломать set-версию."""
    sk = np.zeros((20, 30), np.uint8)
    sk[0, :] = 1          # верхний край
    sk[:, 29] = 1         # правый край
    sk[19, 0:5] = 1       # нижний левый угол
    for ep in ((0, 0), (19, 29), (19, 0), (19, 4), (0, 29)):
        for L in (1, 3, 40):
            assert core.trace_from_endpoint(sk, ep, L) == legacy.trace_from_endpoint(sk, ep, L)


def test_redteam_trace_empty_and_single_pixel():
    sk = np.zeros((10, 10), np.uint8)
    sk[5, 5] = 1
    for L in (1, 10):
        assert core.trace_from_endpoint(sk, (5, 5), L) == legacy.trace_from_endpoint(sk, (5, 5), L)


@pytest.mark.parametrize("kind", ["empty", "gray_noisy", "color", "edge"])
def test_redteam_process_single_image_masks(tmp_path, monkeypatch, kind):
    """Маска не 0/255, цветная, пустая, трубы у края листа — новая версия = старой побайтно."""
    proc = importlib.import_module("modules.skeleton_extension.processing")
    img, pipe, nodes = _scene(13, 300, 400)
    rng = np.random.default_rng(21)
    if kind == "empty":
        pipe = np.zeros_like(pipe)
    elif kind == "gray_noisy":
        pipe = np.where(pipe > 0, rng.integers(100, 256, pipe.shape), rng.integers(0, 60, pipe.shape)).astype(np.uint8)
    elif kind == "color":
        pipe = np.dstack([pipe, pipe // 2, pipe]).astype(np.uint8)
    elif kind == "edge":
        pipe = np.zeros_like(pipe)
        pipe[0:3, :] = 255
        pipe[:, -3:] = 255
        pipe[-3:, 0:150] = 255
        pipe[-3:, 160:] = 255
    po, pp, pn = tmp_path / "o.png", tmp_path / "p.png", tmp_path / "n.png"
    cv2.imwrite(str(po), img)
    cv2.imwrite(str(pp), pipe)
    cv2.imwrite(str(pn), nodes)
    cfg = dict(simple_mode=False, node_boundary_expansion=1, trim_length=10, trim_protection=15, mask_width=8,
               extend_radius=5, direction_trace_length=5, max_line_length=600, endpoint_search_radius=5,
               endpoint_line_white_tolerance=2, skeleton_search_radius=5, skeleton_line_white_tolerance=2,
               bfs_max_depth=1000, bfs_iterations=1, bfs_mask_tolerance=5, remove_orphans=False,
               orphan_trim_length=5, orphan_touch_distance=3, debug=False)
    r_new = proc.process_single_image(str(po), str(pp), str(pn), str(tmp_path / "m_new.png"),
                                      str(tmp_path / "s_new.png"), dict(cfg))
    with monkeypatch.context() as m:
        m.setattr(core, "trace_from_endpoint", legacy.trace_from_endpoint)
        m.setattr(proc, "bfs_connect_endpoints", legacy.bfs_connect_endpoints)
        m.setattr(proc, "read_mask_gray", _old_read)
        m.setattr(proc, "min_channels", lambda a: np.min(a, axis=2))
        r_old = proc.process_single_image(str(po), str(pp), str(pn), str(tmp_path / "m_old.png"),
                                          str(tmp_path / "s_old.png"), dict(cfg))
    assert bool(r_new) == bool(r_old)
    for a, b in (("s_new.png", "s_old.png"), ("m_new.png", "m_old.png")):
        pa, pb = tmp_path / a, tmp_path / b
        assert pa.exists() == pb.exists()
        if pa.exists():
            assert pa.read_bytes() == pb.read_bytes(), a


# ---------------------------------------------------------------- red-team 2 (облако, второй заход)
def _old_dilate(shape, ys, xs, diam):
    old = np.zeros(shape, np.uint8)
    for d in np.unique(diam):
        g = np.zeros(shape, np.uint8)
        g[ys[diam == d], xs[diam == d]] = 1
        old = np.maximum(old, cv2.dilate(g, cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (int(d), int(d)))))
    return old


@pytest.mark.parametrize("tile", [16, 17, 1024])
def test_redteam_dilate_even_and_unit_diameters(tile):
    """Чётный диаметр (якорь эллипса не в центре: справа на 1 меньше) и d=1, 2 —
    поле тайла d//2 обязано покрыть и их; точки ровно на шве тайлов и у края листа."""
    rng = np.random.default_rng(tile + 7)
    H, W = 61, 83
    ys = np.concatenate([rng.integers(0, H, 400), [0, H - 1, tile - 1, tile, 0, H - 1]])
    xs = np.concatenate([rng.integers(0, W, 400), [0, W - 1, tile, tile - 1, W - 1, 0]])
    ys, xs = np.clip(ys, 0, H - 1), np.clip(xs, 0, W - 1)
    pts = np.unique(ys * W + xs)
    ys, xs = pts // W, pts % W
    diam = rng.choice(np.array([1, 2, 3, 4, 8, 15, 40]), size=len(ys))
    assert np.array_equal(_old_dilate((H, W), ys, xs, diam),
                          fast_ops.dilate_groups_tiled((H, W), ys, xs, diam, tile=tile))


def test_redteam_dilate_diameter_larger_than_sheet():
    """Эллипс больше листа (узкий лист 5x300, d=41): поле тайла режется краем листа."""
    H, W = 5, 300
    ys = np.array([0, 2, 4, 4])
    xs = np.array([0, 150, 299, 37])
    diam = np.array([41, 41, 9, 41])
    assert np.array_equal(_old_dilate((H, W), ys, xs, diam),
                          fast_ops.dilate_groups_tiled((H, W), ys, xs, diam, tile=32))


def _write_png_pil(path, arr, mode):
    from PIL import Image
    Image.fromarray(arr).convert(mode).save(path) if mode != "I;16" else \
        Image.fromarray(arr.astype(np.uint16) * 257).save(path)


@pytest.mark.parametrize("mode", ["P", "LA", "RGBA", "RGB", "1", "I;16"])
def test_redteam_read_mask_nongray8_png_old_path(tmp_path, mode):
    """Палитра, серый+альфа, RGBA, RGB, 1 бит, 16 бит: не «серый 8 бит» — старый путь, побайтно."""
    pytest.importorskip("PIL")
    rng = np.random.default_rng(11)
    arr = (rng.random((40, 50)) > 0.5).astype(np.uint8) * 255
    arr[5:9, 5:9] = 128
    p = tmp_path / f"m_{mode.replace(';', '_')}.png"
    _write_png_pil(str(p), arr, mode)
    got = fast_ops.read_mask_gray(str(p))
    assert got is not None and np.array_equal(got, _old_read(p))


def test_redteam_read_mask_gray8_with_alpha_chunk(tmp_path):
    """Серый 8 бит с tRNS (прозрачность одним значением) — заголовок «серый 8», путь быстрый; = старому."""
    pytest.importorskip("PIL")
    from PIL import Image
    arr = np.tile(np.arange(0, 250, 5, dtype=np.uint8), (30, 1))
    p = tmp_path / "trns.png"
    Image.fromarray(arr, "L").save(str(p), transparency=0)
    assert fast_ops._png_is_gray8(str(p))
    assert np.array_equal(fast_ops.read_mask_gray(str(p)), _old_read(p))


@pytest.mark.parametrize("kind", ["jpeg", "missing", "short", "truncated_png", "fake_header"])
def test_redteam_read_mask_bad_files(tmp_path, kind):
    """JPEG, нет файла, файл короче заголовка, обрезанный PNG, мусор с подписью PNG:
    результат тот же, что у старого чтения (None там, где старое давало None)."""
    rng = np.random.default_rng(3)
    arr = rng.integers(0, 256, (30, 40), dtype=np.uint8)
    p = tmp_path / "m.png"
    if kind == "jpeg":
        p = tmp_path / "m.jpg"
        cv2.imwrite(str(p), arr)
    elif kind == "short":
        p.write_bytes(b"\x89PNG\r\n")
    elif kind == "truncated_png":
        ok, buf = cv2.imencode(".png", arr)
        p.write_bytes(buf.tobytes()[:60])
    elif kind == "fake_header":
        ok, buf = cv2.imencode(".png", arr)
        p.write_bytes(buf.tobytes()[:26] + b"\x00" * 100)
    got = fast_ops.read_mask_gray(str(p))
    old = _old_read(p)
    if old is None:
        assert got is None
    else:
        assert np.array_equal(got, old)


@pytest.mark.parametrize("target", ["endpoint", "skeleton"])
def test_redteam_bfs_target_at_origin(target):
    """Цель BFS в пикселе (0, 0): плоский индекс 0 ложен — «нашли» обязано
    проверяться `is not None`, иначе путь теряется. Лист 12x12, труба — верхняя строка."""
    h, w = 12, 12
    gray = np.full((h, w), 255, np.uint8)
    gray[0, :] = 0                       # труба по верхней строке
    skel = np.zeros((h, w), np.uint8)
    skel[0, 8:12] = 255                  # компонента 1: конец (0, 8)
    if target == "skeleton":
        skel[0, 0:2] = 255               # компонента 2 доходит до (0, 0)
    else:
        skel[0, 0] = 255                 # компонента 2 — одиночный конец в (0, 0)
    nodes = np.zeros((h, w), np.uint8)
    prot = np.zeros((h, w), np.uint8)
    n_lab, labels = cv2.connectedComponents((skel > 127).astype(np.uint8), connectivity=8)
    ends = [(0, 8), (0, 0)]
    ep2c = {i: int(labels[e]) for i, e in enumerate(ends)}
    args = ([ends[0]], [0], skel, nodes, gray, prot, ep2c, ends, set(), labels,
            {"bfs_max_depth": 50, "bfs_mask_tolerance": 5})
    old = legacy.bfs_connect_endpoints(*args, verbose=False)
    new = core.bfs_connect_endpoints(*args, verbose=False)
    assert np.array_equal(old[0], new[0])
    assert old[1] == new[1] and old[2] == new[2]
    assert [(p["type"], [tuple(map(int, q)) for q in p["points"]]) for p in old[3]] == \
           [(p["type"], [tuple(map(int, q)) for q in p["points"]]) for p in new[3]]
    assert new[3][0]["type"] != "no_path"
