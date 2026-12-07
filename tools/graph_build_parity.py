# -*- coding: utf-8 -*-
"""graph_build_parity.py — сквозная побайтность `GraphBuilder.build` двух рабочих копий (п. 43).

Сборщик графа ускорен срезами (`find_objects`, окна bbox) с обещанием «выход
побайтно тот же». Этот стенд собирает граф ОДНИМ И ТЕМ ЖЕ входом кодом двух
рабочих копий (каждая — в своём процессе, параметры `worker/tasks/graph.py`) и
сравнивает md5: `graph.json`, `graph_raw_preprocess.json`, verbose-вывод (пути и
время нормализованы), массивы результата (в т.ч. ленивые `labeled_nodes`,
`original_image`), для части случаев — PNG визуализации.

Входы — синтетика `tests/graph_synth.py` (края листа, вплотную, мосты, napravlenie,
пустые маски, растры фикстур `tests/fixtures/graph/`) или каталог реального листа.

    git worktree add /tmp/base 06e1e74
    python -X utf8 tools/graph_build_parity.py --base /tmp/base --out /tmp/parity --set quick
    python -X utf8 tools/graph_build_parity.py --base /tmp/base --out /tmp/parity --set full
    python -X utf8 tools/graph_build_parity.py --base /tmp/base --out /tmp/parity --set redteam
    python -X utf8 tools/graph_build_parity.py --base /tmp/base --out /tmp/parity --set big
    # реальный лист (storage/diagrams/<uid>, нужны файлы tests/graph_synth.MASK_FILES и др.):
    python -X utf8 tools/graph_build_parity.py --base /tmp/base --out /tmp/parity --sheet storage/diagrams/<uid>

Exit 0 — все случаи побайтно; 1 — есть расхождение или падение одной из копий.
Случай, где падают ОБЕ копии одинаково, печатается как FAILED и считается
расхождением: судить побайтность на нём нечем.
"""
from __future__ import annotations

import argparse
import contextlib
import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "tests"))
import graph_synth as gs  # noqa: E402

FILES = ("graph/graph.json", "graph/graph_raw_preprocess.json", "stdout.txt", "arrays.txt")
VIZ_FILES = ("graph/graph_graph.png",)
SHEET_INPUTS = tuple(gs.MASK_FILES.values()) + (gs.COCO_FILE, gs.ORIGINAL_FILE)


# --------------------------------------------------------------------------- #
# Один прогон одной копии (дочерний процесс)
# --------------------------------------------------------------------------- #
def run_one(repo: str, d: str, dil: int, viz: bool) -> None:
    sys.path.insert(0, repo)
    import numpy as np
    from modules.graph.core.builder import GraphBuilder
    import modules.graph.core.builder as bm
    if not bm.__file__.startswith(repo):
        raise SystemExit(f"сборщик не из {repo}: {bm.__file__}")
    t = time.time()
    b = GraphBuilder(min_spur_length=5, max_path_length=10000, node_dilation=dil, dpi=60,
                     show_labels=False, save_stats=False, debug_isolated=False,
                     debug_contacts=False, json_format="node-link", include_paths=False,
                     verbose=True, debug=False)
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        r = b.build(equipment_mask_path=os.path.join(d, gs.MASK_FILES["equipment"]),
                    connection_mask_path=os.path.join(d, gs.MASK_FILES["connection"]),
                    bridge_mask_path=os.path.join(d, gs.MASK_FILES["bridge"]),
                    skeleton_path=os.path.join(d, gs.MASK_FILES["skeleton"]),
                    original_image_path=os.path.join(d, gs.ORIGINAL_FILE),
                    coco_path=os.path.join(d, gs.COCO_FILE), image_filename="image.png")
        elapsed = time.time() - t
        b.save(result=r, output_dir=os.path.join(d, "graph"),
               graph_path=os.path.join(d, "graph", "graph.json"),
               scheme_name="graph", save_visualization=viz)
    s = out.getvalue().replace(d, "<D>")
    s = re.sub(r"Время выполнения: [0-9.]+ сек", "Время выполнения: X сек", s)
    Path(d, "stdout.txt").write_text(s, encoding="utf-8")

    def h(a):
        if a is None:
            return "None"
        a = np.ascontiguousarray(a)
        return f"{a.dtype}{a.shape}:{hashlib.md5(a.tobytes()).hexdigest()}"

    with open(os.path.join(d, "arrays.txt"), "w", encoding="utf-8") as f:
        for k in ("labeled_nodes", "original_image", "skeleton", "skeleton_cleaned",
                  "equipment_mask", "connection_mask", "valid_bridges_mask", "invalid_bridges_mask"):
            f.write(f"{k} {h(r[k])}\n")
        f.write(f"bridge_routing {sorted(map(str, r['bridge_routing'].items()))!r}\n")
        f.write(f"bridge_info {sorted(map(str, r['bridge_info'].items()))!r}\n")
        f.write(f"metadata {r['metadata']!r}\n")
    print(f"{elapsed:.2f}")


# --------------------------------------------------------------------------- #
# Наборы случаев
# --------------------------------------------------------------------------- #
def _transposed(maker):
    import numpy as np
    masks, anns, orig = maker()
    masks = {k: np.ascontiguousarray(v.T) for k, v in masks.items()}
    swap = {"left": "up", "up": "left", "right": "down", "down": "right"}
    for a in anns:
        x, y, w, h = a["bbox"]
        a["bbox"] = [y, x, h, w]
        d = (a.get("attributes") or {}).get("direction")
        if d:
            a["attributes"]["direction"] = swap[d]
    return masks, anns, np.ascontiguousarray(orig.T)


def _corners(h, w, seed):
    """Стыки в самих углах, оборудование и мосты вплотную к углам, скелет по краям."""
    import cv2
    masks, anns, orig = gs.make_synthetic_sheet(h, w, seed)
    eq, cn, br, sk = (masks[k].astype("uint8") for k in ("equipment", "connection", "bridge", "skeleton"))
    for (y, x) in ((0, 0), (0, w - 1), (h - 1, 0), (h - 1, w - 1)):
        cv2.rectangle(cn, (x - 2, y - 2), (x + 2, y + 2), 1, -1)
        xx = 3 if x == 0 else w - 9
        yy = 3 if y == 0 else h - 9
        cv2.rectangle(eq, (xx, yy), (xx + 5, yy + 5), 1, -1)
        bx = 20 if x == 0 else w - 21
        by = 20 if y == 0 else h - 21
        cv2.rectangle(br, (bx - 3, by - 3), (bx + 3, by + 3), 1, -1)
        cv2.line(sk, (bx - 9, by), (bx + 9, by), 1, 1)
        cv2.line(sk, (bx, by - 9), (bx, by + 9), 1, 1)
    sk[0, :] = 1; sk[-1, :] = 1; sk[:, 0] = 1; sk[:, -1] = 1
    return {"equipment": eq > 0, "connection": cn > 0, "bridge": br > 0, "skeleton": sk > 0}, anns, orig


def _without_hidden_napravlenie(maker):
    """Убрать боксы napravlenie, чья метка целиком закрыта последующими боксами:
    на таком листе 06e1e74 падает (`xs.min()` на пустом), сравнивать нечего."""
    import numpy as np
    masks, anns, orig = maker()
    H, W = masks["skeleton"].shape

    def clip(a):
        x, y, w, h = a["bbox"]
        return max(0, x), max(0, y), min(W, x + w), min(H, y + h)

    napr = [a for a in anns if a["category_id"] == gs.NAPRAVLENIE_CATEGORY]
    lab = np.zeros((H, W), np.int32)
    for k, a in enumerate(napr, start=1):
        x1, y1, x2, y2 = clip(a)
        if x2 > x1 and y2 > y1:
            lab[y1:y2, x1:x2] = k
    present = set(np.unique(lab).tolist())
    drop = set()
    for k, a in enumerate(napr, start=1):
        x1, y1, x2, y2 = clip(a)
        if k not in present and x2 > x1 and y2 > y1:
            drop.add(a["id"])
    if drop:
        print(f"  (снято закрытых боксов napravlenie: {len(drop)})", flush=True)
    return masks, [a for a in anns if a["id"] not in drop], orig


def cases_for(name: str):
    fx = sorted((REPO / "tests" / "fixtures" / "graph").glob("*.json"))
    c = []
    if name in ("quick", "full"):
        sizes = [(40, 60), (120, 90), (300, 400), (777, 1003), (1500, 2000)]
        if name == "full":
            sizes += [(3000, 4200)]
        for (h, w) in sizes:
            for seed in ([0, 1] if h * w > 3e6 else [0, 1, 2, 3]):
                c.append((f"synth_{h}x{w}_s{seed}", lambda h=h, w=w, s=seed: gs.make_synthetic_sheet(h, w, s), 0))
        for dil in (1, 2, 3):
            c.append((f"synth_300x400_s5_dil{dil}", lambda: gs.make_synthetic_sheet(300, 400, 5), dil))
            c.append((f"synth_777x1003_s6_dil{dil}", lambda: gs.make_synthetic_sheet(777, 1003, 6), dil))
        for e in (("equipment",), ("connection",), ("bridge",), ("skeleton",),
                  ("equipment", "connection"), ("equipment", "connection", "bridge", "skeleton")):
            c.append(("empty_" + "+".join(e), lambda e=e: gs.make_synthetic_sheet(300, 400, 7, empty=e), 0))
        c.append(("noedge_600x800", lambda: gs.make_synthetic_sheet(600, 800, 8, edge_objects=False), 0))
        for f in fx:
            for dil in (0, 1):
                c.append((f"fixture_{f.stem}_dil{dil}", lambda f=f: gs.rasterize_graph_fixture(f), dil))
    elif name == "redteam":
        for (h, w) in [(6, 500), (500, 6), (12, 13)]:
            c.append((f"thin_{h}x{w}", lambda h=h, w=w: gs.make_synthetic_sheet(h, w, 11, n_equipment=3, n_pipes=3), 0))
        for seed in range(4):
            c.append((f"corners_300x500_s{seed}", lambda s=seed: _corners(300, 500, s), 0))
            c.append((f"corners_300x500_s{seed}_dil2", lambda s=seed: _corners(300, 500, s), 2))
            c.append((f"T_synth_777x1003_s{seed}",
                      lambda s=seed: _transposed(lambda: gs.make_synthetic_sheet(777, 1003, s)), 0))
        for f in fx:
            c.append((f"T_fixture_{f.stem}", lambda f=f: _transposed(lambda: gs.rasterize_graph_fixture(f)), 0))
        c.append(("dense_1200x900", lambda: gs.make_synthetic_sheet(1200, 900, 21, n_equipment=200, n_pipes=150), 0))
    elif name == "big":
        for seed in (0, 1):
            c.append((f"big_5000x5200_s{seed}", lambda s=seed: _without_hidden_napravlenie(
                lambda: gs.make_synthetic_sheet(5000, 5200, s)), 0))
    else:
        raise SystemExit(f"неизвестный набор {name!r}")
    return c


# --------------------------------------------------------------------------- #
def compare(base: str, new: str, out: Path, cases) -> int:
    bad = 0
    for name, maker, dil in cases:
        case = out / name
        if case.exists():
            shutil.rmtree(case)
        src = case / "in"
        if callable(maker):
            masks, anns, orig = maker()
            gs.write_inputs(src, masks, anns, orig)
        else:                                   # каталог реального листа
            for rel in SHEET_INPUTS:
                (src / rel).parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(Path(maker) / rel, src / rel)
        viz = name.startswith(("synth_777x1003_s", "fixture_d74eb9f1_dil0"))
        res = {}
        for tag, repo in (("base", base), ("new", new)):
            d = case / tag
            shutil.copytree(src, d)
            cmd = [sys.executable, "-X", "utf8", __file__, "--one", repo, str(d), str(dil)] + (["--viz"] if viz else [])
            p = subprocess.run(cmd, capture_output=True, text=True, cwd=str(out))
            if p.returncode != 0:
                print(f"{name} {tag} FAILED\n{p.stderr[-1500:]}", flush=True)
                res[tag] = None
                continue
            files = FILES + tuple(v for v in (VIZ_FILES if viz else ()) if (d / v).exists())
            res[tag] = (float(p.stdout.strip().splitlines()[-1]),
                        {f: hashlib.md5((d / f).read_bytes()).hexdigest() for f in files})
        if res["base"] is None or res["new"] is None:
            bad += 1
            continue
        keys = set(res["base"][1]) | set(res["new"][1])
        same = {k: res["base"][1].get(k) == res["new"][1].get(k) for k in sorted(keys)}
        ok = all(same.values())
        bad += not ok
        g = json.loads((case / "new" / "graph/graph.json").read_text(encoding="utf-8"))
        print(f"{'OK ' if ok else 'DIFF'} {name:34s} n={len(g['nodes']):5d} e={len(g['links']):5d} "
              f"base={res['base'][0]:7.2f}s new={res['new'][0]:7.2f}s "
              + " ".join(f"{k.split('/')[-1]}{'=' if v else '≠'}" for k, v in same.items()), flush=True)
    print("ИТОГ:", "ВСЕ ПОБАЙТНО" if bad == 0 else f"РАСХОЖДЕНИЙ/ПАДЕНИЙ {bad}", f"случаев {len(cases)}")
    return 0 if bad == 0 else 1


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--one", nargs=3, metavar=("REPO", "DIR", "DILATION"), help=argparse.SUPPRESS)
    ap.add_argument("--viz", action="store_true", help=argparse.SUPPRESS)
    ap.add_argument("--base", help="рабочая копия эталона (git worktree add /tmp/base 06e1e74)")
    ap.add_argument("--new", default=str(REPO), help="рабочая копия проверяемого кода (по умолчанию эта)")
    ap.add_argument("--out", help="каталог для входов/выходов случаев")
    ap.add_argument("--set", default="quick", help="quick | full | redteam | big")
    ap.add_argument("--sheet", help="каталог реального листа вместо синтетики")
    ap.add_argument("--dilation", type=int, default=0, help="для --sheet (worker: 0)")
    a = ap.parse_args(argv)
    if a.one:
        run_one(a.one[0], a.one[1], int(a.one[2]), a.viz)
        return 0
    if not a.base or not a.out:
        ap.error("нужны --base и --out")
    out = Path(a.out).resolve()
    out.mkdir(parents=True, exist_ok=True)
    cases = ([(f"sheet_{Path(a.sheet).name}", str(Path(a.sheet).resolve()), a.dilation)]
             if a.sheet else cases_for(a.set))
    return compare(str(Path(a.base).resolve()), str(Path(a.new).resolve()), out, cases)


if __name__ == "__main__":
    sys.exit(main())
