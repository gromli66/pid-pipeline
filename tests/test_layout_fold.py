# -*- coding: utf-8 -*-
"""Свёртка vc4 в раскладке (п. 32 плана работ, блок F1): крючок, отказ, флаг,
инварианты выхода, детерминизм. Контракт — docs/AUTO_LAYOUT.md, «Свёртка vc4».

Крючок `layout.layout`: свёртка запрошена (`FOLD` из окружения, если не пуста,
иначе `LayoutParams.fold`) — `_fold_module` + `_layout_fold` под `try`; отказ
из `_FOLD_ERRORS` — штатный путь по НЕТРОНУТОМУ входу, причина — в
`stats["fold_failed"]`; прочее (`SoftTimeLimitExceeded`) — наружу, воркеру.
Координаты: точки данных [y, x], bbox [x1, y1, x2, y2].
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import types
from copy import deepcopy
from pathlib import Path

import pytest

pytest.importorskip("shapely", reason="раскладка судит наложения через shapely")
pytest.importorskip("numpy")
pytest.importorskip("scipy", reason="свёртка решает LP через scipy (HiGHS)")

from modules.graph.core import contact  # noqa: E402
from modules.graph.core import layout as L  # noqa: E402
from modules.graph.core.canvas_input import to_canvas  # noqa: E402
from modules.graph.core.layout import LayoutParams, layout  # noqa: E402
from modules.graph.core.pretransform import FIXED_SIZES, _fixed_wh  # noqa: E402

REPO = Path(__file__).resolve().parents[1]
FIXTURES = ([REPO / "tests" / "fixtures" / "layout" / "synth_med.json"]
            + sorted((REPO / "tests" / "fixtures" / "graph").glob("*.json")))
FIELD = 12.0          # px: внешний ярус поля листа свёртки (M_HARD)
FAKE = "zz_fold_probe"   # имя модуля-пробы: layout/fold_zz_fold_probe


def _canvas(path):
    g, _t = to_canvas(json.loads(Path(path).read_text(encoding="utf-8")))
    return g


def _dump(*objs):
    return json.dumps(objs, sort_keys=True, ensure_ascii=False, default=str)


def _standard(graph, monkeypatch):
    """Эталон отката: штатный путь (FOLD=none) по копии входа."""
    g = deepcopy(graph)
    stages = {}
    with monkeypatch.context() as mp:
        mp.setenv("FOLD", "none")
        out, st = layout(g, LayoutParams(fold=""), stages=stages)
    return out, st, stages


def _probe(monkeypatch, fold, finish="none"):
    """Подложить модуль свёртки `fold_<FAKE>` и включить его через FOLD."""
    mod = types.ModuleType(f"{L.__name__}.fold_{FAKE}")
    mod.fold = fold
    mod.FINISH = finish
    monkeypatch.setitem(sys.modules, mod.__name__, mod)
    monkeypatch.setenv("FOLD", FAKE)
    return mod


@pytest.fixture(scope="module")
def small():
    return _canvas(REPO / "tests" / "fixtures" / "graph" / "d74eb9f1.json")


# ─────────────────────────── отказ свёртки ───────────────────────────

def _err(cls):
    if cls is KeyError:
        return cls("centroid")
    return cls("проба отказа")


@pytest.mark.parametrize("cls", L._FOLD_ERRORS, ids=lambda c: c.__name__)
def test_each_fold_error_falls_back_to_standard(cls, small, monkeypatch):
    """Каждый класс `_FOLD_ERRORS`, брошенный ПОСРЕДИ свёртки (вход уже
    испорчен: узлы сдвинуты, рёбра стёрты, служебные ключи `_fold*`
    навешаны), — штатный путь по нетронутому входу, побайтно как FOLD=none;
    причина — в stats["fold_failed"], имя свёртки — в stats["fold"]."""
    want, want_st, want_stages = _standard(small, monkeypatch)

    def boom(graph, params):
        for n in graph["nodes"]:
            n["centroid"] = [0.0, 0.0]
            n["_fold_mark"] = 1
        graph["links"].clear()
        graph["graph"]["_fold_tmp"] = True
        raise _err(cls)

    _probe(monkeypatch, boom)
    g = deepcopy(small)
    stages = {"stale": 1}
    out, st = layout(g, LayoutParams(), stages=stages)
    assert out is g, "контракт: тот же объект"
    assert st["fold"] == FAKE
    assert st["fold_failed"].startswith(f"{cls.__name__}: ")
    st = {k: v for k, v in st.items() if k not in ("fold", "fold_failed")}
    assert _dump(out, st, stages) == _dump(want, want_st, want_stages)


def test_missing_module_falls_back(small, monkeypatch):
    """Нет модуля `fold_<имя>.py` (ImportError) — штатный путь + fold_failed."""
    want, _st, _stages = _standard(small, monkeypatch)
    monkeypatch.setenv("FOLD", "net_takogo_modulya")
    out, st = layout(deepcopy(small), LayoutParams())
    assert st["fold"] == "net_takogo_modulya"
    assert st["fold_failed"].startswith("ModuleNotFoundError: ")
    assert _dump(out) == _dump(want)


@pytest.mark.parametrize("bad", ["../etc/passwd", "vlsi-compact", "a b",
                                 "fold.vlsi", "1abc"])
def test_invalid_fold_name_falls_back(bad, small, monkeypatch):
    """Неверное имя в FOLD (не идентификатор, путь) — ничего не грузится,
    штатный путь + fold_failed (ValueError)."""
    want, _st, _stages = _standard(small, monkeypatch)
    monkeypatch.setenv("FOLD", bad)
    out, st = layout(deepcopy(small), LayoutParams())
    assert st["fold"] == bad
    assert st["fold_failed"].startswith("ValueError: fold: недопустимое имя")
    assert _dump(out) == _dump(want)


def test_bad_finish_falls_back(small, monkeypatch):
    """FINISH модуля вне server|seat|none — отказ (ValueError), не молчание."""
    want, _st, _stages = _standard(small, monkeypatch)
    _probe(monkeypatch, lambda g, p: (g, {}), finish="libavoid")
    out, st = layout(deepcopy(small), LayoutParams())
    assert st["fold_failed"].startswith("ValueError: fold FINISH=")
    assert _dump(out) == _dump(want)


def test_soft_time_limit_is_not_swallowed(small, monkeypatch):
    """Таймаут Celery — не отказ свёртки: летит наружу, воркер пишет понятный
    отказ стадии; штатный путь не запускается (его время уже не наше)."""
    SoftTimeLimitExceeded = pytest.importorskip(
        "celery.exceptions").SoftTimeLimitExceeded

    def slow(graph, params):
        raise SoftTimeLimitExceeded()

    _probe(monkeypatch, slow)
    called = []
    monkeypatch.setattr(L, "_layout_standard",
                        lambda *a, **k: called.append(1))
    with pytest.raises(SoftTimeLimitExceeded):
        layout(deepcopy(small), LayoutParams())
    assert not called


@pytest.mark.parametrize("cls", [OSError, KeyboardInterrupt, SystemExit],
                         ids=lambda c: c.__name__)
def test_foreign_errors_are_not_swallowed(cls, small, monkeypatch):
    """Список узкий: что не в `_FOLD_ERRORS`, то не глотается."""
    def other(graph, params):
        raise cls("не наша")

    _probe(monkeypatch, other)
    with pytest.raises(cls):
        layout(deepcopy(small), LayoutParams())


def test_fold_failure_is_logged_with_context(small, monkeypatch, caplog):
    """Отказ — в лог уровнем ERROR: имя свёртки, класс, текст, трейсбек."""
    def boom(graph, params):
        raise RuntimeError("решатель не сошёлся")

    _probe(monkeypatch, boom)
    with caplog.at_level("ERROR", logger=L.__name__):
        layout(deepcopy(small), LayoutParams())
    rec = [r for r in caplog.records if r.name == L.__name__]
    assert rec and FAKE in rec[0].getMessage()
    assert "RuntimeError: решатель не сошёлся" in rec[0].getMessage()
    assert rec[0].exc_info is not None


def test_success_strips_fold_keys_and_keeps_identity(small, monkeypatch):
    """Свёртка вернула НОВЫЙ объект со служебными ключами `_fold*` на всех
    уровнях: выход — тот же объект, что вход, ключей нет, хвост "none"."""
    def fold(graph, params):
        g = deepcopy(graph)
        for n in g["nodes"]:
            n["_fold_wall"] = ["x", "T", False]
        for e in g["links"]:
            e["_fold_tag"] = 1
        g["graph"]["_fold_meta"] = {}
        return g, {"probe": True}

    _probe(monkeypatch, fold)
    g = deepcopy(small)
    out, st = layout(g, LayoutParams())
    assert out is g
    assert st["fold"] == FAKE and st["fold_failed"] is None
    assert st["fold_stats"] == {"probe": True} and st["finish"] == "none"
    assert not [p for p, k in _keys(out) if str(k).startswith("_fold")]


# ─────────────────────────── флаг ───────────────────────────

def test_default_is_vc4():
    assert LayoutParams().fold == "vlsi_compact"


def test_fold_none_is_standard_path_bytewise(monkeypatch):
    """FOLD=none — штатный путь побайтно (выход, stats, stages) как
    LayoutParams(fold="") без FOLD; ни одного ключа свёртки в stats."""
    for path in FIXTURES:
        g = _canvas(path)
        monkeypatch.delenv("FOLD", raising=False)
        st1 = {}
        a, sa = layout(deepcopy(g), LayoutParams(fold=""), stages=st1)
        monkeypatch.setenv("FOLD", "none")
        st2 = {}
        b, sb = layout(deepcopy(g), LayoutParams(), stages=st2)
        assert _dump(a, sa, st1) == _dump(b, sb, st2), path.name
        assert not {"fold", "fold_failed", "t_fold"} & set(sb), path.name


def test_fold_param_none_is_standard(small, monkeypatch):
    """LayoutParams(fold="none") без FOLD — тоже штатный путь."""
    monkeypatch.delenv("FOLD", raising=False)
    a, sa = layout(deepcopy(small), LayoutParams(fold="none"))
    b, sb = layout(deepcopy(small), LayoutParams(fold=""))
    assert _dump(a, sa) == _dump(b, sb)
    assert "fold" not in sa


@pytest.mark.parametrize("env", ["", "   "])
def test_empty_fold_env_means_unset_so_vc4(env, small, monkeypatch):
    """Пустая FOLD (у воркера `FOLD=${FOLD:-}`) = «не задана»: путь по
    LayoutParams.fold, то есть vc4."""
    monkeypatch.setenv("FOLD", env)
    out, st = layout(deepcopy(small), LayoutParams())
    assert st["fold"] == "vlsi_compact" and st["fold_failed"] is None
    assert st["t_fold"] >= 0.0


def test_fold_env_overrides_params(small, monkeypatch):
    """FOLD=none — выключатель поверх LayoutParams.fold; FOLD=<имя> — поверх
    fold=""."""
    monkeypatch.setenv("FOLD", "none")
    _o, st = layout(deepcopy(small), LayoutParams(fold="vlsi_compact"))
    assert "fold" not in st
    monkeypatch.setenv("FOLD", "vlsi_compact")
    _o, st = layout(deepcopy(small), LayoutParams(fold=""))
    assert st["fold"] == "vlsi_compact"


# ─────────────────────────── инварианты выхода ───────────────────────────

@pytest.fixture(scope="module", params=FIXTURES, ids=lambda p: p.stem)
def folded(request):
    g = _canvas(request.param)
    src = deepcopy(g)
    stages = {}
    with pytest.MonkeyPatch.context() as mp:
        mp.delenv("FOLD", raising=False)
        out, st = layout(g, LayoutParams(), stages=stages)
    return {"src": src, "out": out, "stats": st, "stages": stages}


def test_fold_ran_without_failure(folded):
    st = folded["stats"]
    assert st["fold"] == "vlsi_compact"
    assert st["fold_failed"] is None
    assert st["defects_after"] <= st["defects_before"]


def test_ids_and_order_kept(folded):
    """id, порядок, классы узлов; id, порядок, концы рёбер; graph.* — как во
    входе. Свёртка меняет только геометрию."""
    src, out = folded["src"], folded["out"]
    assert ([(n["id"], n.get("class_name"), n.get("type")) for n in src["nodes"]]
            == [(n["id"], n.get("class_name"), n.get("type")) for n in out["nodes"]])
    assert ([(e["id"], e["source"], e["target"]) for e in src["links"]]
            == [(e["id"], e["source"], e["target"]) for e in out["links"]])
    assert out["graph"] == src["graph"]


def test_fixed_sizes_kept(folded):
    """Рамка словарного класса — по FIXED_SIZES (±0.01 px) в одной из осей."""
    seen = 0
    for n in folded["out"]["nodes"]:
        cn, bb = n.get("class_name"), n.get("bbox")
        if cn not in FIXED_SIZES or not bb:
            continue
        w, h = bb[2] - bb[0], bb[3] - bb[1]
        ok = any(abs(w - fw) <= 0.01 and abs(h - fh) <= 0.01
                 for fw, fh in (_fixed_wh(cn, "H"), _fixed_wh(cn, "V")))
        assert ok, f"{n['id']} {cn}: {w:.3f}x{h:.3f}"
        seen += 1
    assert seen or not any(n.get("class_name") in FIXED_SIZES
                           for n in folded["src"]["nodes"])


def _keys(obj, path=""):
    if isinstance(obj, dict):
        for k, v in obj.items():
            yield f"{path}.{k}", k
            yield from _keys(v, f"{path}.{k}")
    elif isinstance(obj, list):
        for i, v in enumerate(obj):
            yield from _keys(v, f"{path}[{i}]")


def test_no_fold_keys_leak(folded):
    """Служебные ключи свёртки `_fold*` не выходят ни на каком уровне."""
    leak = [p for p, k in _keys(folded["out"]) if str(k).startswith("_fold")]
    assert not leak, leak[:5]


def test_frames_inside_field(folded):
    """Рамки узлов — в [12, W−12]×[12, H−12] (поле листа)."""
    W, H = LayoutParams().canvas
    for n in folded["out"]["nodes"]:
        bb = n.get("bbox")
        if bb:
            assert (bb[0] >= FIELD - 1e-6 and bb[1] >= FIELD - 1e-6
                    and bb[2] <= W - FIELD + 1e-6
                    and bb[3] <= H - FIELD + 1e-6), f"{n['id']}: {bb}"


def test_valve_centroid_is_waist(folded):
    """Центроид клапана — точка талии (`contact.box_around_waist`): вдоль
    оси — центр рамки, поперёк — центр плюс смещение талии (±0.01 px)."""
    seen = 0
    for n in folded["out"]["nodes"]:
        if (not contact.is_valve(n) or n.get(contact.LEGACY_KEY)
                or not n.get("bbox") or n.get("_axis") not in ("H", "V")):
            continue
        bb = n["bbox"]
        want = contact.box_around_waist(n, n["centroid"], bb[2] - bb[0],
                                        bb[3] - bb[1])
        assert all(abs(a - b) <= 0.01 for a, b in zip(bb, want)), (
            f"{n['id']}: рамка {bb}, по талии {want}")
        seen += 1
    if folded["src"]["nodes"] and any(contact.is_valve(n)
                                      for n in folded["src"]["nodes"]):
        assert seen


def test_stages_for_bench(folded):
    """stages: orig — вход как есть, placed — выход свёртки."""
    assert _dump(folded["stages"]["orig"]) == _dump(folded["src"])
    assert "placed" in folded["stages"]


# ─────────────────────────── детерминизм ───────────────────────────

_DET = r"""
import hashlib, json, sys
sys.path.insert(0, sys.argv[1])
from modules.graph.core.canvas_input import to_canvas
from modules.graph.core.layout import LayoutParams, layout
for p in sys.argv[2:]:
    g, _ = to_canvas(json.load(open(p, encoding="utf-8")))
    out, st = layout(g, LayoutParams())
    assert st.get("fold") == "vlsi_compact" and st.get("fold_failed") is None, st
    def notime(o):   # время — единственное, чему позволено расходиться
        if isinstance(o, dict):
            return {k: notime(v) for k, v in o.items() if k not in ("t", "t_fold")}
        if isinstance(o, list):
            return [notime(v) for v in o]
        return o
    st = notime(st)
    blob = json.dumps([out, st], sort_keys=True, default=str)
    print(p.rsplit("/", 1)[-1], hashlib.sha256(blob.encode()).hexdigest())
"""


def test_deterministic_across_hash_seeds():
    """Один вход — один холст при разных PYTHONHASHSEED (подпроцессы):
    порядок обхода множеств строк не должен влиять на выход."""
    paths = [str(p) for p in FIXTURES]
    got = {}
    for seed in ("0", "1", "2"):
        env = dict(os.environ, PYTHONHASHSEED=seed)
        env.pop("FOLD", None)
        r = subprocess.run([sys.executable, "-X", "utf8", "-c", _DET,
                            str(REPO), *paths], env=env, cwd=str(REPO),
                           capture_output=True, text=True, timeout=600)
        assert r.returncode == 0, r.stderr[-2000:]
        got[seed] = r.stdout
    assert got["0"] == got["1"] == got["2"], got
    assert len(got["0"].splitlines()) == len(paths)


# ─────────────────────────── red-team: края входа ───────────────────────────

def _conn(nid, cy, cx):
    return {"id": nid, "type": "connector", "class_name": "connection",
            "centroid": [cy, cx]}


@pytest.mark.parametrize("graph", [
    {"nodes": [], "links": []},
    {},
    {"nodes": [], "links": [], "graph": {"canvas_transform": {"s": 1.0}}},
], ids=["empty", "no-keys", "empty-with-graph"])
def test_empty_graph(graph, monkeypatch):
    """Пустой граф — свёртка отрабатывает без отказа, вход не портится."""
    monkeypatch.delenv("FOLD", raising=False)
    g = deepcopy(graph)
    out, st = layout(g, LayoutParams())
    assert out is g and st["fold_failed"] is None
    assert out.get("nodes", []) == [] and out.get("graph") == graph.get("graph")
    assert (st["defects_before"], st["defects_after"]) == (0, 0)


@pytest.mark.parametrize("node", [
    _conn("a", 5.0, 5.0),
    {"id": "v", "type": "equipment", "class_name": "armatura_ruchn",
     "_axis": "H", "centroid": [1070.0, 1910.0],
     "bbox": [1889.0, 1059.5, 1931.0, 1080.5]},
    {"id": "b", "type": "block", "class_name": "nasos",
     "centroid": [5.0, 5.0], "bbox": [-45.0, -45.0, 55.0, 55.0]},
], ids=["connector", "valve", "block"])
def test_single_node_lands_inside_field(node, monkeypatch):
    """Граф из одного узла у самого края (и за краем) — без отказа, узел в
    поле листа, рамка не меняет размера."""
    monkeypatch.delenv("FOLD", raising=False)
    g = {"nodes": [deepcopy(node)], "links": []}
    out, st = layout(g, LayoutParams())
    assert st["fold_failed"] is None
    n = out["nodes"][0]
    W, H = LayoutParams().canvas
    cy, cx = n["centroid"]
    assert FIELD <= cx <= W - FIELD and FIELD <= cy <= H - FIELD, n
    if "bbox" in node:
        bb, b0 = n["bbox"], node["bbox"]
        assert abs((bb[2] - bb[0]) - (b0[2] - b0[0])) <= 0.01
        assert abs((bb[3] - bb[1]) - (b0[3] - b0[1])) <= 0.01
        assert bb[0] >= FIELD and bb[1] >= FIELD
        assert bb[2] <= W - FIELD and bb[3] <= H - FIELD


def test_dangling_and_self_loop_edges(monkeypatch):
    """Висячее ребро (второго узла нет) и петля — без отказа, рёбра на месте."""
    monkeypatch.delenv("FOLD", raising=False)
    g = {"nodes": [_conn("a", 500.0, 900.0), _conn("b", 500.0, 1100.0)],
         "links": [{"id": "e1", "source": "a", "target": "zz", "waypoints": []},
                   {"id": "e2", "source": "b", "target": "b", "waypoints": []},
                   {"id": "e3", "source": "a", "target": "b", "waypoints": []}]}
    out, st = layout(g, LayoutParams())
    assert st["fold_failed"] is None
    assert [e["id"] for e in out["links"]] == ["e1", "e2", "e3"]


def test_nan_centroid_falls_back(monkeypatch):
    """Битая геометрия (NaN в центроиде) роняет свёртку ошибкой данных —
    задача не падает, холст считает штатный путь, причина — в fold_failed."""
    monkeypatch.delenv("FOLD", raising=False)
    g = {"nodes": [_conn("a", float("nan"), 900.0), _conn("b", 500.0, 900.0)],
         "links": [{"id": "e", "source": "a", "target": "b", "waypoints": []}]}
    out, st = layout(g, LayoutParams())
    assert st["fold"] == "vlsi_compact"
    assert st["fold_failed"] and st["fold_failed"].split(":")[0] in {
        c.__name__ for c in L._FOLD_ERRORS} | {"ValueError"}
    assert [n["id"] for n in out["nodes"]] == ["a", "b"]


def _tiled(k):
    """Синтетика synth_med, размноженная k×k по растру (k² копий)."""
    src = json.loads(FIXTURES[0].read_text(encoding="utf-8"))
    H, W = src["graph"]["image_size"]
    out = {"graph": {"image_size": [H * k, W * k]}, "nodes": [], "links": []}
    for i in range(k):
        for j in range(k):
            dy, dx, suf = i * H, j * W, f"_{i}{j}"
            for n in src["nodes"]:
                m = deepcopy(n)
                m["id"] += suf
                m["centroid"] = [m["centroid"][0] + dy, m["centroid"][1] + dx]
                if "bbox" in m:
                    b = m["bbox"]
                    m["bbox"] = [b[0] + dx, b[1] + dy, b[2] + dx, b[3] + dy]
                m.pop("segmentation", None)
                out["nodes"].append(m)
            for e in src["links"]:
                f = deepcopy(e)
                f["id"] += suf
                f["source"] += suf
                f["target"] += suf
                for key in ("source_point", "target_point"):
                    if f.get(key):
                        f[key] = [f[key][0] + dy, f[key][1] + dx]
                f["waypoints"] = [[p[0] + dy, p[1] + dx]
                                  for p in f.get("waypoints") or []]
                out["links"].append(f)
    return out


def test_large_graph_folds_in_budget(monkeypatch):
    """Крупный граф (832 узла, synth_med ×4): свёртка не отказывает, рамки в
    поле листа, укладывается в бюджет. Замер облака: 832 узла — 5 с,
    1872 — 24 с (штатному пути 1872 узлов не хватило 20 мин)."""
    import time

    monkeypatch.delenv("FOLD", raising=False)
    g, _t = to_canvas(_tiled(2))
    t0 = time.perf_counter()
    out, st = layout(g, LayoutParams())
    assert time.perf_counter() - t0 < 120.0
    assert st["fold"] == "vlsi_compact" and st["fold_failed"] is None
    assert len(out["nodes"]) == 832
    W, H = LayoutParams().canvas
    for n in out["nodes"]:
        bb = n.get("bbox")
        if bb:
            assert bb[0] >= FIELD - 1e-6 and bb[2] <= W - FIELD + 1e-6, n["id"]
            assert bb[1] >= FIELD - 1e-6 and bb[3] <= H - FIELD + 1e-6, n["id"]


# ─────────────────────── red-team: контракт выхода свёртки ───────────────────────

def _drop_node(g):
    g["nodes"].pop()


def _swap_links(g):
    g["links"][0], g["links"][1] = g["links"][1], g["links"][0]


def _rewire(g):
    g["links"][0]["target"] = g["nodes"][0]["id"]


def _reclass(g):
    g["nodes"][0]["class_name"] = "nasos"


def _nan_centroid(g):
    g["nodes"][0]["centroid"] = [float("nan"), 10.0]


def _inf_point(g):
    g["links"][0]["waypoints"] = [[float("inf"), 5.0]]


def _str_bbox(g):
    n = next(n for n in g["nodes"] if n.get("bbox"))
    n["bbox"] = ["1", "2", "3", "4"]


def _graph_meta(g):
    g["graph"]["image_size"] = [1, 1]


@pytest.mark.parametrize("spoil", [_drop_node, _swap_links, _rewire, _reclass,
                                   _nan_centroid, _inf_point, _str_bbox,
                                   _graph_meta],
                         ids=lambda f: f.__name__.strip("_"))
def test_contract_violation_falls_back(spoil, small, monkeypatch):
    """Свёртка, вернувшая граф с нарушенным контрактом (узел потерян, порядок
    или концы рёбер сменились, класс сменился, геометрия не конечна или не
    число, graph.* тронут), — отказ: штатный путь побайтно + fold_failed.
    Прежде такой выход уходил в холст молча (red-team п. 32)."""
    want, _st, _stages = _standard(small, monkeypatch)

    def bad(graph, params):
        spoil(graph)
        return graph, {}

    _probe(monkeypatch, bad)
    out, st = layout(deepcopy(small), LayoutParams())
    assert st["fold_failed"] and st["fold_failed"].startswith(
        "RuntimeError: fold: нарушен контракт"), st.get("fold_failed")
    assert _dump(out) == _dump(want)


def test_input_odd_geometry_untouched_is_not_a_violation(small, monkeypatch):
    """Поле входа не числами (иной формат контура), которое свёртка не
    трогала, — не нарушение: ложного отката нет."""
    g = deepcopy(small)
    g["nodes"][0]["segmentation"] = {"counts": "rle", "size": [4, 4]}
    _probe(monkeypatch, lambda graph, params: (graph, {}))
    out, st = layout(g, LayoutParams())
    assert st["fold"] == FAKE and st["fold_failed"] is None
    assert out["nodes"][0]["segmentation"] == {"counts": "rle", "size": [4, 4]}


# ─────────────── выключенная свёртка = база 06e1e74 (ревью Fable R1) ───────────────

@pytest.mark.parametrize("env", [None, "none"])
def test_fold_off_dangling_edge_raises_like_base(env, monkeypatch):
    """Свёртка выключена (fold="" без FOLD или FOLD=none): висячее ребро
    (edge_20 с концом на несуществующий узел) — KeyError в knee_pass, как в
    базе 06e1e74. Штатный путь вне флага не меняется (класс 6)."""
    if env is None:
        monkeypatch.delenv("FOLD", raising=False)
    else:
        monkeypatch.setenv("FOLD", env)
    g = _canvas(REPO / "tests" / "fixtures" / "graph" / "089feca2.json")
    for e in g["links"]:
        if e.get("id") == "edge_20":
            e["source"] = "ghost_zz"
    with pytest.raises(KeyError, match="ghost_zz"):
        layout(g, LayoutParams(fold=""))
