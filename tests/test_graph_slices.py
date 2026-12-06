"""П. 43 плана работ: граф в срезах — результат побайтно тот же, что полнокадровый.

Эталон каждой функции — прежний полнокадровый код (переписан здесь дословно),
новый — работа в окне bbox метки. Плюс золотой прогон GraphBuilder на листе R
(если на машине есть storage) — `graph.json` и `graph_raw_preprocess.json`
по md5 базы `speed_audit/scripts/d26_base/`.
"""
import copy
import hashlib
import os
import random
import shutil
import subprocess
import sys
import textwrap
from pathlib import Path

import numpy as np
import pytest

cv2 = pytest.importorskip("cv2")
from scipy import ndimage  # noqa: E402

from modules.graph.core import bridge_preprocessing as BP  # noqa: E402
from modules.graph.core import direction_nodes as DN  # noqa: E402
from modules.graph.core import nodes as N  # noqa: E402

REPO = Path(__file__).resolve().parents[1]
KERNEL = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (3, 3))


# --------------------------------------------------------------------------- #
# Эталоны: прежний полнокадровый код
# --------------------------------------------------------------------------- #
def _old_contacts(labeled, label_id, skeleton, dilation):
    height, width = skeleton.shape
    node_mask = (labeled == label_id).astype(np.uint8) * 255
    dilated_node = cv2.dilate(node_mask, KERNEL, iterations=dilation)
    contours, _ = cv2.findContours(dilated_node, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_NONE)
    boundary_mask = np.zeros((height, width), dtype=np.uint8)
    cv2.drawContours(boundary_mask, contours, -1, 255, 1)
    skeleton_uint8 = (skeleton.astype(np.uint8)) * 255
    contact_mask = cv2.bitwise_and(skeleton_uint8, boundary_mask)
    return np.argwhere(contact_mask > 0)


def _old_preprocess_bridges(bridge_mask, connection_mask, skeleton, dilation):
    valid = np.zeros_like(bridge_mask, dtype=bool)
    invalid = np.zeros_like(bridge_mask, dtype=bool)
    routing_all, info_all = {}, {}
    labeled, nb = ndimage.label(bridge_mask)
    for bid in range(1, nb + 1):
        single = labeled == bid
        rr = BP.route_single_bridge(bridge_mask=single, skeleton=skeleton, dilation=dilation)
        if rr is not None:
            valid |= single
            routing_all[bid] = rr["routing"]
            info_all[bid] = rr["info"]
        else:
            invalid |= single
    return {"valid_bridges_mask": valid, "invalid_bridges_mask": invalid,
            "bridge_routing": routing_all, "bridge_info": info_all,
            "updated_connections_mask": np.logical_or(connection_mask, invalid)}


def _random_sheet(rng, h, w, n_blobs, touch_edges=True):
    """Метки-кляксы (в т.ч. прижатые ко всем четырём краям) + скелет-сетка."""
    lab = np.zeros((h, w), dtype=np.int32)
    k = 0
    if touch_edges:
        # компоненты, касающиеся каждого края и углов листа
        for (y0, y1, x0, x1) in ((0, 5, 10, 30), (h - 6, h, 15, 40), (20, 45, 0, 4),
                                 (25, 50, w - 3, w), (0, 7, 0, 7), (h - 4, h, w - 9, w)):
            k += 1
            lab[y0:y1, x0:x1] = k
    for _ in range(n_blobs):
        k += 1
        cy, cx = rng.randrange(h), rng.randrange(w)
        ry, rx = rng.randrange(1, 9), rng.randrange(1, 9)
        cv2.ellipse(lab, (cx, cy), (rx, ry), rng.randrange(180), 0, 360, k, -1)
    # «перекрытая» метка: была на листе, затёрта следующей (как бокс napravlenie)
    lab[lab == 3] = k + 1
    skel = np.zeros((h, w), dtype=bool)
    for y in range(0, h, 7):
        skel[y, :] = True
    for x in range(0, w, 11):
        skel[:, x] = True
    skel[0, :] = skel[-1, :] = True
    skel[:, 0] = skel[:, -1] = True
    return lab, skel


# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("seed", range(4))
@pytest.mark.parametrize("dilation", [0, 1, 2])
def test_slice_equals_fullframe_at_border(seed, dilation):
    """Контакты в окне = полнокадровые, в т.ч. у всех четырёх краёв листа и
    при дилатации через край (главный риск findContours)."""
    rng = random.Random(seed)
    lab, skel = _random_sheet(rng, 97, 131, n_blobs=40)
    slices = N.label_slices(lab)
    skel_u8 = skel.astype(np.uint8) * 255
    for label_id in range(1, int(lab.max()) + 1):
        old = _old_contacts(lab, label_id, skel, dilation)
        sl = N._label_window(slices, label_id)
        if sl is None:
            assert old.shape[0] == 0
            continue
        new = N._contact_coords_in_window(lab, label_id, sl, skel_u8, KERNEL, dilation)
        assert np.array_equal(old, new), label_id
        assert np.array_equal(np.argwhere(lab == label_id),
                              N.label_coords(lab, slices, label_id))


def test_label_coords_missing_label_falls_back():
    lab = np.zeros((10, 10), dtype=np.int32)
    lab[2:4, 2:4] = 2           # метки 1 нет на листе
    sl = N.label_slices(lab)
    assert N.label_coords(lab, sl, 1).shape == (0, 2)
    assert N.label_coords(lab, sl, 99).shape == (0, 2)   # вне таблицы окон
    assert np.array_equal(N.label_coords(lab, None, 2), np.argwhere(lab == 2))


@pytest.mark.parametrize("seed", range(6))
@pytest.mark.parametrize("dilation", [0, 1])
def test_bridge_slice_center_of_mass(seed, dilation):
    """Мосты в окне: routing, info (int() центра масс) и маски — как в полном кадре,
    включая мосты у края листа."""
    rng = random.Random(100 + seed)
    h, w = 120, 150
    skel = np.zeros((h, w), dtype=bool)
    bridges = np.zeros((h, w), dtype=bool)
    for _ in range(25):
        cy, cx = rng.randrange(h), rng.randrange(w)
        r = rng.randrange(2, 6)
        skel[max(0, cy - 3 * r):cy + 3 * r, cx] = True     # вертикальная труба
        skel[cy, max(0, cx - 3 * r):cx + 3 * r] = True     # горизонтальная труба
        if rng.random() < 0.8:
            bridges[max(0, cy - r):cy + r + rng.randrange(2), max(0, cx - r):cx + r] = True
        else:   # неправильной формы — дробный центр масс
            cv2.circle(bridges.view(np.uint8), (cx, cy), r, 1, -1)
    bridges[0:4, 0:5] = True          # угол листа
    bridges[h - 5:h, w - 3:w] = True  # противоположный угол
    conn = np.zeros((h, w), dtype=bool)
    conn[50:55, 60:65] = True
    old = _old_preprocess_bridges(bridges, conn, skel, dilation)
    new = BP.preprocess_bridges(bridges, conn, skel, dilation=dilation, verbose=False)
    assert old["bridge_routing"] == new["bridge_routing"]
    assert list(old["bridge_routing"]) == list(new["bridge_routing"])
    for bid in old["bridge_routing"]:
        assert list(old["bridge_routing"][bid].items()) == list(new["bridge_routing"][bid].items())
    assert old["bridge_info"] == new["bridge_info"]
    for k in ("valid_bridges_mask", "invalid_bridges_mask", "updated_connections_mask"):
        assert np.array_equal(old[k], new[k]), k
    assert new["bridge_routing"], "в наборе должны быть валидные мосты"


def test_bridge_verbose_path_runs(capsys):
    bridges = np.zeros((20, 20), dtype=bool)
    bridges[5:8, 5:8] = True
    skel = np.zeros((20, 20), dtype=bool)
    BP.preprocess_bridges(bridges, np.zeros_like(bridges), skel, dilation=1, verbose=True)
    assert "INVALID (0 контактов" in capsys.readouterr().out


# --------------------------------------------------------------------------- #
def _chain_graph(rng, n_chains):
    nodes, edges = [], []
    eid = 0
    for c in range(n_chains):
        a, b = f"a{c}", f"b{c}"
        nodes += [{"id": a, "type": "equipment"}, {"id": b, "type": "equipment"}]
        k = rng.randrange(1, 8)
        pts = []
        y, x = rng.randrange(0, 500), rng.randrange(0, 500)
        dev = rng.choice([0, 5, 30, 60])
        for i in range(k + 1):
            pts.append([y + rng.randrange(-dev, dev + 1) if 0 < i < k else y, x + 30 * i])
        ids = [a] + [f"n{c}_{i}" for i in range(1, k)] + [b]
        for nid in ids[1:-1]:
            nodes.append({"id": nid, "type": "connector", "bend": True})
        for i in range(k):
            p0, p1 = pts[i], pts[i + 1]
            path = [[p0[0] + (p1[0] - p0[0]) * t // 10, p0[1] + (p1[1] - p0[1]) * t // 10]
                    for t in range(11)]
            fr, to = (ids[i], ids[i + 1]) if rng.random() < 0.5 else (ids[i + 1], ids[i])
            if fr != ids[i]:
                path = path[::-1]
            edges.append({"id": f"edge_{eid}", "from": fr, "to": to, "path": path,
                          "source_point": path[0], "target_point": path[-1]})
            eid += 1
    # ветвление: лишнее ребро к внутреннему узлу — он перестаёт быть «movable»
    if len(nodes) > 5:
        edges.append({"id": f"edge_{eid}", "from": nodes[0]["id"], "to": nodes[4]["id"],
                      "path": [[0, 0], [1, 1]]})
    rng.shuffle(edges)
    return nodes, edges


@pytest.mark.parametrize("seed", range(12))
def test_merge_straight_chains_cache_equiv(seed, monkeypatch):
    rng = random.Random(seed)
    nodes, edges = _chain_graph(rng, n_chains=rng.randrange(3, 12))
    n_old, e_old = copy.deepcopy(nodes), copy.deepcopy(edges)
    n_new, e_new = copy.deepcopy(nodes), copy.deepcopy(edges)
    s_new = DN.merge_straight_chains(n_new, e_new)
    calls = []
    with monkeypatch.context() as m:   # эталон: отклонение считается каждый раз
        m.setattr(DN, "_chain_deviation",
                  lambda cache, anchor, chain, path: calls.append(1) or DN._max_deviation(path))
        s_old = DN.merge_straight_chains(n_old, e_old)
    assert s_old == s_new
    assert n_old == n_new
    assert e_old == e_new


def test_merge_straight_chains_cache_hits():
    """Отвергнутая цепочка после чужого слияния заново не считается."""
    rng = random.Random(7)
    nodes, edges = _chain_graph(rng, n_chains=10)
    seen = []
    orig = DN._max_deviation
    try:
        DN._max_deviation = lambda p: seen.append(1) or orig(p)
        DN.merge_straight_chains(nodes, edges)
    finally:
        DN._max_deviation = orig
    assert len(seen) <= 2 * 10 * 2   # не квадрат от числа слияний


# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("seed", range(8))
@pytest.mark.parametrize("radius", [30, 7, 12.5])
def test_connector_clusters_grid_equiv(seed, radius, monkeypatch):
    rng = random.Random(seed)
    nodes = []
    for i in range(300):
        y, x = rng.randrange(-50, 400), rng.randrange(-50, 400)
        nodes.append({"id": f"c{i}", "type": "connector", "centroid": [y, x]})
    # точки ровно на расстоянии radius (предикат <=) и на границах ячеек
    r = radius
    for base in ([0, 0], [r, r], [-r, 0], [3 * r, 2 * r]):
        nodes.append({"id": f"e{len(nodes)}", "type": "connector", "centroid": list(base)})
        nodes.append({"id": f"e{len(nodes)}", "type": "connector", "centroid": [base[0] + r, base[1]]})
        nodes.append({"id": f"e{len(nodes)}", "type": "connector", "centroid": [base[0], base[1] - r]})
    nodes.append({"id": "eq", "type": "equipment", "centroid": [0, 0]})
    nodes.append({"id": "nocent", "type": "connector"})
    a, b = copy.deepcopy(nodes), copy.deepcopy(nodes)
    s_new = DN.flag_connector_clusters(a, radius=radius)
    monkeypatch.setattr(DN, "_near_counts_grid", lambda conns, radius: None)
    s_old = DN.flag_connector_clusters(b, radius=radius)
    assert s_new == s_old
    assert a == b


def test_connector_clusters_grid_falls_back_on_bad_input():
    assert DN._near_counts_grid([{"centroid": [float("nan"), 1]}], 30) is None
    assert DN._near_counts_grid([{"centroid": [1, 1]}], 0) is None


# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("seed", range(4))
def test_buried_connector_bincount_equiv(seed):
    rng = random.Random(seed)
    lab, _ = _random_sheet(rng, 80, 90, n_blobs=50)
    lab_c, n = ndimage.label(lab > 0)
    eq = np.zeros(lab.shape, dtype=bool)
    for _ in range(30):
        y, x = rng.randrange(80), rng.randrange(90)
        eq[y:y + rng.randrange(1, 12), x:x + rng.randrange(1, 12)] = True
    new = N.buried_connector_labels(eq, lab_c, n)
    old = N.buried_connector_labels(eq.astype(np.uint8), lab_c, n)   # путь ndimage.sum
    assert new == old
    # seed 3 даёт пустой набор на случайной синтетике — проверяем только равенство путей
    if seed != 3:
        assert new  # набор не пустой


# --------------------------------------------------------------------------- #
# Золотой прогон на листе R (только чтение storage; пишем в tmp_path)
# --------------------------------------------------------------------------- #
R_UID = "26747a10-dbe5-4232-a4b2-b628f90e6631"
R_INPUTS = ("segmentation/node_mask.png", "junction/junction_mask_validated.png",
            "junction/bridge_mask_validated.png", "skeleton/skeleton_final.png",
            "original/image.png", "detection/coco_validated.json")
# база снята старым кодом (06e1e74 = d26_base af96721): GraphBuilder как в worker/tasks/graph.py
GOLD_MD5 = {"graph.json": "c659fe06d7d46ab738c3858727452c8c",
            "graph_raw_preprocess.json": "1fff41d87ddbc0b2812c675143a9e555"}


def _find_r_sheet():
    for root in (os.environ.get("PID_STORAGE_DIAGRAMS"), REPO / "storage" / "diagrams",
                 Path("C:/project/pid_pipeline_deploy/storage/diagrams")):
        if root and (Path(root) / R_UID / R_INPUTS[0]).exists():
            return Path(root) / R_UID
    return None


def test_golden_graph_on_sheet_r(tmp_path):
    src = _find_r_sheet()
    if src is None or not all((src / f).exists() for f in R_INPUTS):
        pytest.skip("лист R (storage) недоступен на этой машине")
    d = tmp_path / "R"
    for f in R_INPUTS:
        (d / f).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src / f, d / f)
    script = textwrap.dedent(f"""
        import sys, types, io, contextlib
        sys.path.insert(0, {str(REPO)!r})
        try:
            import matplotlib  # noqa
        except ImportError:
            for m in ("matplotlib", "matplotlib.pyplot", "matplotlib.patches",
                      "matplotlib.collections", "matplotlib.lines", "matplotlib.colors", "matplotlib.cm"):
                sys.modules[m] = types.ModuleType(m)
            sys.modules["matplotlib"].use = lambda *a, **k: None
        from modules.graph.core.builder import GraphBuilder
        D = {str(d)!r}
        b = GraphBuilder(min_spur_length=5, max_path_length=10000, node_dilation=0, dpi=150,
                         show_labels=False, save_stats=False, debug_isolated=False,
                         debug_contacts=False, json_format="node-link", include_paths=False,
                         verbose=True, debug=False)
        with contextlib.redirect_stdout(io.StringIO()):
            r = b.build(equipment_mask_path=D + "/segmentation/node_mask.png",
                        connection_mask_path=D + "/junction/junction_mask_validated.png",
                        bridge_mask_path=D + "/junction/bridge_mask_validated.png",
                        skeleton_path=D + "/skeleton/skeleton_final.png",
                        original_image_path=D + "/original/image.png",
                        coco_path=D + "/detection/coco_validated.json", image_filename="image.png")
            b.save(result=r, output_dir=D + "/graph", graph_path=D + "/graph/graph.json",
                   scheme_name="graph", save_visualization=False)
    """)
    res = subprocess.run([sys.executable, "-X", "utf8", "-c", script], capture_output=True,
                         text=True, timeout=900)
    assert res.returncode == 0, res.stderr[-3000:]
    for name, md5 in GOLD_MD5.items():
        got = hashlib.md5((d / "graph" / name).read_bytes()).hexdigest()
        assert got == md5, f"{name}: {got} != {md5}"
