# -*- coding: utf-8 -*-
"""Смоук авто-раскладки: отрабатывает, инвариантов не ломает, считает секунды.

Данных заказчика здесь нет. Фикстура `fixtures/layout/synth_med.json` —
синтетическая схема (208 узлов / 239 рёбер), сгенерированная детерминированно
(фиксированный seed) генератором `_scratch/layout_align/synthetic/gen_synth.py`:
горизонтальные магистрали, вертикальные стояки, арматура на трубах, гребёнки
параллельной арматуры, крупные аппараты, джиттер растра. Числовой эталон
корпуса тут не проверяется — это `tools/layout_bench.py` и
`tools/cmp_bitexact.py`, они гоняются руками по данным, которых нет в git.

Главное правило этих проверок (стоило стенду многих итераций): **любой запрет
сравнивается с БАЗОЙ ВХОДА, а не с нулём.** Поэтому `_gate.verify(...)["ok"]`
здесь не утверждается: у базы `new_diagonals` уже 8 — это диагонали исходной
схемы, а не брак раскладки. Сравнивается «после» с «после расстановки».

Два пути (п. 32 плана работ, vc4 F1): `vc4` — свёртка (`LayoutParams.fold`,
боевой путь), `std` — штатная расстановка+раздвигание (откат при отказе
свёртки и `FOLD=none`). У свёртки расстановки нет — её `placed` это её же
выход, поэтому база её приёмки — ВХОД (`orig`), а поле листа — не меньше
12 px со всех сторон (внешний ярус поля свёртки, docs/AUTO_LAYOUT.md,
«Свёртка vc4»).
"""
from __future__ import annotations

import json
import time
from copy import deepcopy
from pathlib import Path

import pytest

pytest.importorskip("shapely",
                    reason="раскладка судит наложения через shapely (worker.txt)")
pytest.importorskip("numpy")

FIXTURE = Path(__file__).parent / "fixtures" / "layout" / "synth_med.json"
TIME_BUDGET_S = 60.0     # смоук, не бенчмарк: на dev-машине ~4 с

# Объявленные «стороны входа» синтетики — разобраны поимённо и приняты
# (эталон переснят в гейте блока 5 модели точек прикрепления, решение
# Максима «не позеленеет после блока 5 — переснять», MEASUREMENTS §130.2).
# Все концы — осевые грани клапанов, вход раскладки был в неосевую:
# - edge_111: коннектор -> regulator_electro node_60 (степень 3), рамка
#   вокруг талии уехала на 6.2 px (Р6, aab3642): на `placed` конец на R,
#   на выходе в талию T, с коленом;
# - остальные 13 — Р5 (82cc3c3): клапан степени 2 с осью V на
#   горизонтальной трубе (armatura_ruchn node_3/5/37, klapan_obratn
#   node_33/43/63/68) — на входе обе трубы в L, на выходе по трубе в T и B
#   крючком (степень 2 не поворачивается). У edge_2/40/57 вход партнёра
#   (predohran node_2, armatura_seroprivod node_44, vodostruiniy_nasos
#   node_62) сменил грань вслед за крючком.
# Три прогона PYTHONHASHSEED 1..3 — состав тот же. Сверх списка — регрессия.
ACCEPTED_SIDE_CHANGED = {
    "edge_111", "edge_2", "edge_3", "edge_4", "edge_30", "edge_31", "edge_33",
    "edge_34", "edge_39", "edge_40", "edge_57", "edge_58", "edge_62",
    "edge_63"}


# Свёртка vc4 на синтетике, против ВХОДА (сняты PYTHONHASHSEED 1..3 — одни
# и те же). Прямая входа, ставшая коленом L/Z своего ортогонального роутера
# (05.10 (в)): центроиды «наискось», судья `new_diagonals` их считает, но
# нарисованный путь ортогонален (проверяется отдельно, для КАЖДОГО ребра):
# edge_118 (regulator_electro node_55 — node_108), edge_158 (node_9 —
# node_138, Z), edge_163 (node_143 — node_15), edge_174 (armatura_seroprivod
# node_6 — node_150). Сверх списка — регрессия.
ACCEPTED_KNEES_FOLD = {"edge_118", "edge_158", "edge_163", "edge_174"}
# Порядок соседей у свёртки мягкий (LP, картограмма двигает ряды): локальных
# перестановок против входа — 20 (замер в облаке, Linux); рост — регрессия.
# 07.12: на win32 (CPython 3.11.9) тот же вход даёт 23 — HiGHS в scipy
# linprog решает LP с другим равноценным оптимумом на другой платформе
# (графы корпуса совпали с облаком один в один, разошлась только синтетика).
# Порог — по худшей из платформ, на которых гоняется набор.
ORDER_LOCAL_FOLD = 23
FOLD_FIELD = 12.0        # px: внешний ярус поля листа свёртки (M_HARD)


@pytest.fixture(scope="module", params=["vc4", "std"])
def run(request):
    """Одна раскладка на путь на весь модуль: она не бесплатная."""
    from modules.graph.core.layout import LayoutParams, layout
    from modules.graph.core.canvas_input import to_canvas

    src = json.loads(FIXTURE.read_text(encoding="utf-8"))
    src_copy = deepcopy(src)
    graph, transform = to_canvas(src)
    assert src == src_copy, "to_canvas обязан не мутировать вход"

    fold = "vlsi_compact" if request.param == "vc4" else "none"
    stages = {}
    with pytest.MonkeyPatch.context() as mp:
        mp.setenv("FOLD", fold)
        t0 = time.perf_counter()
        out, stats = layout(graph, LayoutParams(fold=fold), stages=stages)
        elapsed = time.perf_counter() - t0
    if request.param == "vc4":
        assert stats.get("fold") == "vlsi_compact", stats.get("fold")
        assert stats.get("fold_failed") is None, stats.get("fold_failed")
    else:
        assert "fold" not in stats
    return {"mode": request.param, "src": src, "out": out, "stats": stats,
            "stages": stages, "transform": transform, "elapsed": elapsed}


def test_canvas_transform_is_recorded(run):
    """Связь с исходным растром не теряется — без неё не развернуть координаты."""
    tr = run["out"]["graph"]["canvas_transform"]
    assert tr["canvas"] == [1920, 1080]
    assert tr["orig_image_size"] == run["src"]["graph"]["image_size"]
    assert tr["s"] > 0
    # метку модели прикрепления пишет только canvas_state.stamp (Р1):
    # to_canvas + layout без stamp — холст без метки
    assert "attach_model" not in tr


def test_runs_in_seconds(run):
    assert run["elapsed"] < TIME_BUDGET_S, (
        f"раскладка синтетики на 208 узлов заняла {run['elapsed']:.1f} с")


def test_defects_reduced(run):
    st = run["stats"]
    assert st["defects_before"] > 0, "фикстура обязана содержать дефекты"
    assert st["defects_after"] <= st["defects_before"]


def test_topology_untouched(run):
    """Раскладка меняет геометрию. Связность, классы и id — не её дело."""
    before, after = run["stages"]["orig"], run["out"]
    assert ([n["id"] for n in before["nodes"]]
            == [n["id"] for n in after["nodes"]])
    assert ([(n["id"], n.get("class_name"), n.get("type")) for n in before["nodes"]]
            == [(n["id"], n.get("class_name"), n.get("type")) for n in after["nodes"]])
    assert ([(e["source"], e["target"]) for e in before["links"]]
            == [(e["source"], e["target"]) for e in after["links"]])


def test_geometry_actually_changed(run):
    """Иначе «отработала» означало бы «ничего не сделала»."""
    before, after = run["stages"]["orig"], run["out"]
    moved = sum(1 for a, b in zip(before["nodes"], after["nodes"])
                if a.get("centroid") != b.get("centroid"))
    assert moved > len(after["nodes"]) // 2


def test_invariants_not_worse_than_base(run):
    """Приёмка: сравнение с базой входа, а не с нулём."""
    from modules.graph.core.layout import _gate

    orig, placed, after = (run["stages"]["orig"], run["stages"]["placed"],
                           run["out"])
    if run["mode"] == "vc4":
        _fold_invariants(orig, after)
        return
    base = _gate.verify(placed, orig, placed)
    now = _gate.verify(after, orig, placed)

    assert now["new_diagonals"] <= base["new_diagonals"], "новые диагонали"
    assert now["overlaps"] <= base["overlaps"], "новые наложения боксов"
    assert now["box_on_magistral"] <= 0, "бокс выехал на чужую магистраль"
    from modules.graph.core.graph_access import edges, nodes_by_id
    oe = {e["id"]: e for e in edges(orig)}
    pe = {e["id"]: e for e in edges(placed)}
    ab, ob, pb = nodes_by_id(after), nodes_by_id(orig), nodes_by_id(placed)
    side = {e["id"] for e in edges(after) if _gate.side_changed_edge(
        e, oe.get(e["id"]), pe.get(e["id"]), ab, ob, pb)}
    assert side <= ACCEPTED_SIDE_CHANGED, (
        f"сменилась сторона входа трубы: {sorted(side - ACCEPTED_SIDE_CHANGED)}")
    assert now["straight_broken"] == 0, "сломана прямая"
    assert not now["connectivity_changed"], "изменилась связность"


def _fold_invariants(orig, after):
    """Свёртка против ВХОДА: те же запреты, что у штатного пути, кроме
    «стороны входа» — грани концов свёртка планирует по решению (ближняя к
    партнёру, 05.10 (б)); вместо неё правило Р5 — осевые входы клапанов
    степени 1–2 (судья стенда `layout_bench.valve_ends`)."""
    import importlib.util

    from modules.graph.core.graph_access import edges, nodes_by_id
    from modules.graph.core.layout import _gate

    base = _gate.verify(orig, orig, orig)
    now = _gate.verify(after, orig, orig)
    ob, ab = nodes_by_id(orig), nodes_by_id(after)
    oe = {e["id"]: e for e in edges(orig)}
    knees = {e["id"] for e in edges(after)
             if _gate._edge_orient(oe[e["id"]], ob) in ("H", "V")
             and _gate._edge_orient(e, ab) == "D"}
    assert now["new_diagonals"] == len(knees)
    assert knees <= ACCEPTED_KNEES_FOLD, (
        f"новые диагонали: {sorted(knees - ACCEPTED_KNEES_FOLD)}")
    slanted = sorted(e["id"] for e in edges(after) if not _gate._edge_ortho(e))
    assert not slanted, f"косой нарисованный путь: {slanted[:10]}"
    assert now["overlaps"] <= base["overlaps"], "новые наложения боксов"
    assert now["box_on_magistral"] <= 0, "бокс выехал на чужую магистраль"
    assert now["straight_broken"] == 0, "сломана прямая"
    assert not now["connectivity_changed"], "изменилась связность"

    spec = importlib.util.spec_from_file_location(
        "lb_smoke", Path(__file__).resolve().parents[1] / "tools"
        / "layout_bench.py")
    lb = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(lb)
    assert lb.valve_ends(after)["nonaxial_12"] == [], "неосевой вход клапана"


def test_no_local_order_swaps(run):
    """Узнаваемость: локальных перестановок нет.

    Судья именно локальный: глобальный `order_broken` из гейта на этой же
    фикстуре даёт 25, потому что считает парами узлов, разнесёнными на
    пол-листа (SOLUTION.md §6.3).
    """
    from modules.graph.core.layout import spread

    if run["mode"] == "vc4":
        assert spread.order_broken_local(
            run["out"], run["stages"]["orig"]) <= ORDER_LOCAL_FOLD
        return
    assert spread.order_broken_local(run["out"], run["stages"]["placed"]) == 0


def test_stays_inside_canvas_with_margin(run):
    """Рамка листа — требование заказчика («плохо читается ровно к краям»)."""
    from modules.graph.core.layout import LayoutParams

    m = LayoutParams().margin
    w, h = LayoutParams().canvas
    if run["mode"] == "vc4":
        for n in run["out"]["nodes"]:
            bb = n.get("bbox")
            if not bb:
                continue
            assert (bb[0] >= FOLD_FIELD and bb[1] >= FOLD_FIELD
                    and bb[2] <= w - FOLD_FIELD and bb[3] <= h - FOLD_FIELD), (
                f"{n['id']} в поле листа: {bb}")
        return
    for n in run["out"]["nodes"]:
        bb = n.get("bbox")
        if not bb:
            continue
        assert bb[0] >= -0.5 and bb[1] >= -0.5, f"{n['id']} вышел за холст"
        assert bb[2] <= w + 0.5 and bb[3] <= h + 0.5, f"{n['id']} вышел за холст"
    ys = [n["bbox"][1] for n in run["out"]["nodes"] if n.get("bbox")]
    assert min(ys) >= m - 0.5, "рамка сверху не выдержана"


def test_frozen_params_fail_loudly():
    """Порог, захваченный дефолтом аргумента, обязан падать, а не игнорироваться."""
    from modules.graph.core.layout import LayoutParams, layout

    with pytest.raises(ValueError, match="дефолтами аргументов"):
        layout({"nodes": [], "links": []}, LayoutParams(pen_tol=20.0))
