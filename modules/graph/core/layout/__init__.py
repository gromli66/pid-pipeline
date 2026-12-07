# -*- coding: utf-8 -*-
"""layout — автоматическая раскладка P&ID-графа на холсте 1920x1080.

Единственный вход: `layout(graph, params) -> (graph, stats)`. Вход — граф уже
В КООРДИНАТАХ ХОЛСТА (выход `pretransform`), не в пикселях растра.

Два слоя:
  1. РАССТАНОВКА (`axial`) — переменные решателя это координаты рядов и
     колонок, а не узлов: узел стоит там, где стоит его ось. Отсюда
     сохраняются ряды и колонки исходной схемы (узнаваемость).
  2. РАЗДВИГАНИЕ (`spread`) — расстановка оставляет часть труб невидимыми
     (зазор между формами < FLOOR); слой чинит их лестницей механизмов, каждый
     ход проходит приёмку из 10 условий, любое нарушение — откат.

Меняются только `centroid`, `bbox`, `segmentation`, `source_point`/
`target_point`, `waypoints`. Топология, связность, классы, id — не трогаются.

Происхождение, замеры и отвергнутые гипотезы — `_scratch/layout_align/
SOLUTION.md`; порядок интеграции — `docs/planning/AUTO_LAYOUT_INTEGRATION.md`.
"""
from __future__ import annotations

import logging
import math
from copy import deepcopy

from . import _shapes, axial, spread, valve_turn
from ..graph_access import edges, nodes_by_id
from ._avoid_binding import avoid_available
from .params import LayoutParams
from ..seating import reseat_all_endpoints, straighten_unrouted

__all__ = ["layout", "LayoutParams"]

_log = logging.getLogger(__name__)
# Отказы свёртки, при которых задача не падает, а уходит на штатный путь по
# нетронутому входу (холст всё равно будет), причина — в stats["fold_failed"]
# и в лог. Узкий список: ошибки данных и решателя, неверное имя (ValueError),
# отсутствующий модуль (ImportError), нехватка памяти под растр/LP свёртки
# (MemoryError: numpy отказывает в выделении массива; штатному пути этот
# растр не нужен). Таймаут Celery (SoftTimeLimitExceeded), прерывания и
# прочее сюда НЕ входят — их обрабатывает воркер (docs/AUTO_LAYOUT.md,
# «Свёртка vc4»).
_FOLD_ERRORS = (RuntimeError, ValueError, KeyError, IndexError, TypeError,
                AttributeError, ArithmeticError, MemoryError, ImportError)

_AUTO = object()   # сентинел: построить ShapeIndex самому (None — валидное
                   # значение «считать по габаритам», поэтому не годится)


# Пороги, которые слой раздвигания читает из модульных констант в теле
# функций: подмена присвоением работает (так их менял и CLI стенда).
_WIRED = {
    "margin": ("MARGIN", float),
    "skew_max": ("SKEW_MAX", float),
    "compound_max": ("COMPOUND_MAX", float),
    "tail_max": ("TAIL_MAX", int),
    "band_reach": ("BAND_REACH", float),
    "band_tries": ("BAND_TRIES", int),
}
# Пороги, захваченные ДЕФОЛТАМИ АРГУМЕНТОВ на импорте модуля (`def try_shift(
# ..., pen_tol=PEN_TOL)`): присвоение константы на них уже не влияет. Пока
# значение равно перенесённому — всё честно. Как только их понадобится менять
# (Э7, вынос в configs), придётся править сигнатуры в spread.py — и лучше
# узнать об этом исключением здесь, чем получить молча проигнорированный порог.
_FROZEN = {"grow_max": "GROW_MAX", "pen_tol": "PEN_TOL",
           "order_tie": "ORDER_TIE", "order_near": "ORDER_NEAR",
           "band_rounds": "BAND_ROUNDS", "canvas": "CANVAS"}


def _apply(params):
    """Пороги -> модульные константы слоя раздвигания.

    Слой перенесён со стенда как есть, а там пороги живут модульными
    константами. Раскладка считается в prefork-воркере по одной задаче на
    процесс, поэтому подмена безопасна; протаскивать параметры через полторы
    тысячи строк — тот самый «заодно улучшил», который Э2 запрещает.
    """
    stuck = []
    for field, const in _FROZEN.items():
        want, have = getattr(params, field), getattr(spread, const)
        if type(want)(have) != want:
            stuck.append(f"{field}={want!r} (в spread.{const} — {have!r})")
    if stuck:
        raise ValueError(
            "эти пороги нельзя задать через LayoutParams: перенесённый код "
            "захватил их дефолтами аргументов на импорте, присвоение молча не "
            "подействует. Нужна правка сигнатур в layout/spread.py (Э7). "
            "Запрошено: " + "; ".join(stuck))

    for field, (const, cast) in _WIRED.items():
        setattr(spread, const, cast(getattr(params, field)))
    spread.DEBUG_COMP = False


def shape_index(graph, params=None):
    """`_shapes.ShapeIndex` по графу, либо None, если сверка по габаритам.

    Таблица легальных пар считается по ДЕТЕКТИРОВАННЫМ габаритам, которые
    `canvas_input.to_canvas` кладёт в `graph.detected_bbox`. Их нет — значит
    граф пришёл не штатным путём (синтетика, тест, старый артефакт); тогда
    амнистировать нечего и пары считаются пустыми, а форма всё равно
    учитывается.
    """
    p = params or LayoutParams()
    if not p.shape_overlaps:
        return None
    detected = graph.get("graph", {}).get("detected_bbox")
    legal = _shapes.legal_pairs(graph, detected, p.border_tol) if detected \
        else ()
    return _shapes.ShapeIndex(graph, legal)


def place(graph, params=None, shapes=_AUTO):
    """Только расстановка (слой 1). Мутирует graph, возвращает статистику.

    Рёбра становятся прямыми: маршрут раскладка не сохраняет — `waypoints` и
    `path` очищаются, это «пересобрать раскладку», а не «подправить».
    """
    p = params or LayoutParams()
    if shapes is _AUTO:
        shapes = shape_index(graph, p)
    bands = None
    if p.band_block:
        # ось полосы берётся по НАРИСОВАННОЙ ориентации ребра, то есть по
        # холсту, который видит оператор: концы там посажены, а не
        # спроецированы. Вход раскладки для этого пересаживается на копии.
        drawn = deepcopy(graph)
        reseat_all_endpoints(drawn)
        bands = axial.build_bands(graph, drawn)
    for e in edges(graph):
        e["waypoints"] = []
        if "path" in e:
            e["path"] = []
        e.pop("_slack", None)      # метка вынужденной прямой прошлого прогона
    stats = axial.place(graph, canvas=tuple(p.canvas), fill=p.fill,
                        inset=float(p.margin), shapes=shapes, bands=bands)
    reseat_all_endpoints(graph)
    return stats


def _fold_name(p):
    """Имя свёртки: непустая FOLD из окружения, иначе `params.fold`. "" — не задана."""
    import os

    name = (os.environ.get("FOLD") or "").strip()   # пустой FOLD = «не задан»
    return name or (p.fold or "").strip()


def _fold_requested(p):
    """Свёртка запрошена (имя не "" и не "none") — путь через `_fold_module`."""
    return _fold_name(p) not in ("", "none")


def _fold_module(p):
    """Модуль свёртки (docs/AUTO_LAYOUT.md, «Свёртка vc4»); None — штатный путь.

    Имя: `params.fold` (`LayoutParams.fold`); переменная окружения FOLD,
    если задана и не пуста, его переопределяет ("none" — выключатель на случай
    отката). "" / "none" — штатный путь. Модуль — только `layout/fold_<имя>.py`
    из дерева: произвольный файл по пути из окружения не грузится. Неверное
    имя — ValueError, нет модуля — ImportError (оба в _FOLD_ERRORS: зовётся
    под `try` в `layout`).
    """
    import importlib

    name = _fold_name(p)
    if name in ("", "none"):
        return None
    if not name.isidentifier():
        raise ValueError(f"fold: недопустимое имя модуля {name!r}")
    return importlib.import_module(f"{__name__}.fold_{name}")


def _strip_fold_keys(graph):
    """Служебные ключи варианта (`_fold*`) в выход не попадают (docs/AUTO_LAYOUT.md, «Свёртка vc4»)."""
    for coll in (graph.get("nodes") or [], edges(graph),
                 [graph.get("graph") or {}]):
        for it in coll:
            for k in [k for k in it if str(k).startswith("_fold")]:
                del it[k]


_GEOM_NODE = ("centroid", "bbox", "segmentation")
_GEOM_EDGE = ("source_point", "target_point")


def _finite_numbers(v):
    """Плоский или вложенный список — только конечные числа (bool — не число)."""
    if isinstance(v, (list, tuple)):
        return all(_finite_numbers(x) for x in v)
    return (isinstance(v, (int, float)) and not isinstance(v, bool)
            and math.isfinite(v))


def _check_fold_contract(orig, graph):
    """Контракт выхода свёртки (docs/AUTO_LAYOUT.md, «Свёртка vc4»): id,
    порядок, классы и типы узлов, id, порядок и концы рёбер, `graph.*` — как
    во входе; геометрия — конечные числа. Нарушение — RuntimeError (в
    `_FOLD_ERRORS`: откат на штатный путь), а не молча в холст (red-team
    п. 32: потерянный узел или NaN доезжали до файла холста)."""
    def nodes_key(g):
        return [(n.get("id"), n.get("class_name"), n.get("type"))
                for n in g.get("nodes") or []]

    def edges_key(g):
        return [(e.get("id"), e.get("source"), e.get("target"))
                for e in edges(g)]

    bad = []
    if nodes_key(graph) != nodes_key(orig):
        bad.append("узлы (id, порядок, класс, тип)")
    if edges_key(graph) != edges_key(orig):
        bad.append("рёбра (id, порядок, концы)")
    if graph.get("graph") != orig.get("graph"):
        bad.append("graph.*")
    if bad:   # без совпадения состава поэлементная сверка геометрии бессмысленна
        raise RuntimeError("fold: нарушен контракт выхода — " + "; ".join(bad))

    def spoiled(after, before, keys):
        # геометрия, испорченная свёрткой: во входе была числами (или её не
        # было), на выходе — не числа. Вход, битый сам по себе (поле не
        # числами, иной формат), — не вина свёртки и не повод для отката.
        return [k for k in keys
                if after.get(k) is not None and not _finite_numbers(after[k])
                and (before.get(k) is None or _finite_numbers(before[k]))]

    for n, n0 in zip(graph.get("nodes") or [], orig.get("nodes") or []):
        for k in spoiled(n, n0, _GEOM_NODE):
            bad.append(f"узел {n.get('id')}: {k} — не конечные числа")
    for e, e0 in zip(edges(graph), edges(orig)):
        for k in spoiled(e, e0, _GEOM_EDGE + ("waypoints",)):
            bad.append(f"ребро {e.get('id')}: {k} — не конечные числа")
    if bad:
        raise RuntimeError("fold: нарушен контракт выхода — "
                           + "; ".join(bad[:5]))


def _layout_fold(graph, p, mod, stages):
    """Ветка свёртки-варианта: fold(graph, p) вместо расстановки+раздвигания,
    затем общий хвост по `mod.FINISH` (docs/AUTO_LAYOUT.md, «Свёртка vc4»):
      "server" (по умолчанию) — финальная посадка по модели (Р5) -> обход
               libavoid с гейтом «не хуже входа» -> страховка-выпрямление;
      "seat"   — посадка + страховка, без libavoid (свой роутер варианта);
      "none"   — хвоста нет, выход варианта окончательный.
    """
    import time

    shapes = shape_index(graph, p)
    orig = deepcopy(graph)
    t0 = time.perf_counter()
    out = mod.fold(graph, p)
    fold_stats = {}
    if isinstance(out, tuple):
        out, fold_stats = out
    graph = out if out is not None else graph
    t_fold = time.perf_counter() - t0
    _strip_fold_keys(graph)
    _check_fold_contract(orig, graph)
    base = deepcopy(graph)
    if stages is not None:
        stages["orig"] = deepcopy(orig)
        stages["placed"] = deepcopy(base)
    before = len(spread.defects(orig, nodes_by_id(orig), p.floor))   # база — вход
    finish = getattr(mod, "FINISH", "server")
    if finish not in ("server", "seat", "none"):
        raise ValueError(f"fold FINISH={finish!r}: ждём server|seat|none")
    routing_stats = None
    straightened = yielded = 0
    if finish != "none":
        reseat_all_endpoints(graph, model=True, slots=True, axial=True)
        if finish == "server" and p.routing and avoid_available():
            from . import avoid_router
            routing_stats = avoid_router.apply_routing(
                graph, orig, base, p,
                legal=shapes.legal if shapes is not None else None)
        for _round in range(3):
            if routing_stats is not None or _round or finish == "seat":
                reseat_all_endpoints(graph, model=True, slots=True, axial=True)
            step = {}
            n = straighten_unrouted(graph, stats=step, axial=True)
            straightened += n
            yielded += step.get("ports_yielded", 0)
            if not n:
                break
    after = len(spread.defects(graph, nodes_by_id(graph), p.floor))
    return graph, {"defects_before": before, "defects_after": after,
                   "fold": _fold_name(p), "fold_failed": None,
                   "finish": finish,
                   "fold_stats": fold_stats, "t_fold": round(t_fold, 3),
                   "routing": routing_stats, "straightened": straightened,
                   "ports_yielded": yielded}


def layout(graph, params=None, stages=None):
    """Полная раскладка: расстановка + раздвигание. -> (graph, stats).

    graph мутируется на месте и возвращается тем же объектом.

    stages: если передан dict, в него кладутся промежуточные геометрии —
    `orig` (вход, до раскладки) и `placed` (после расстановки, до
    раздвигания). Нужны приёмке `tools/layout_bench.py`: все запреты
    сравниваются с базой входа, а не с нулём, поэтому база должна быть под
    рукой. На результат не влияет. При свёртке `placed` — выход свёртки до
    общего хвоста.

    Свёртка: `params.fold` (FOLD=<имя>|none в окружении, если не пуста,
    переопределяет) — свёртка растра в лист вместо расстановки и
    раздвигания (`_layout_fold`, docs/AUTO_LAYOUT.md, «Свёртка vc4»). Отказ свёртки
    (_FOLD_ERRORS) — откат на штатный путь, причина — в stats["fold_failed"].
    """
    p = params or LayoutParams()
    _apply(p)
    if not _fold_requested(p):
        return _layout_standard(graph, p, stages)
    keep = deepcopy(graph)
    try:
        g2, st = _layout_fold(graph, p, _fold_module(p), stages)
    except _FOLD_ERRORS as exc:
        # отказ свёртки — не отказ задачи: штатный путь по нетронутому входу,
        # причина — в лог и в stats (воркер кладёт её в метрики стадии)
        name = _fold_name(p)
        _log.error("свёртка %r упала, откат на штатную раскладку: %s: %s",
                   name, type(exc).__name__, exc, exc_info=True)
        graph.clear()
        graph.update(keep)
        if stages is not None:
            stages.clear()
        graph, st = _layout_standard(graph, p, stages)
        st["fold"] = name
        st["fold_failed"] = f"{type(exc).__name__}: {exc}"[:300]
        return graph, st
    if g2 is not graph:                  # контракт «тот же объект» для вызывающих
        graph.clear()
        graph.update(g2)
    return graph, st


def _layout_standard(graph, p, stages):
    """Штатная расстановка + раздвигание + хвост (путь до свёртки; откат при её отказе)."""
    shapes = shape_index(graph, p)

    # до-раскладочная геометрия: источник оси «оригинал» в лестнице ходов
    # (§4.5 SOLUTION.md) — у ребра к крупному блоку центроид лежит глубоко
    # внутри, и по центроидам получается диагональ, хотя труба входит по оси.
    orig = deepcopy(graph)

    axial_stats = place(graph, p, shapes=shapes)
    base_v16 = deepcopy(graph)
    if stages is not None:
        # снимки, а не сами объекты: `orig` и `base_v16` уходят в раздвигание
        # как базы сравнения, и приёмка обязана видеть их такими, какими они
        # были на входе слоя
        stages["orig"] = deepcopy(orig)
        stages["placed"] = deepcopy(base_v16)

    byid = nodes_by_id(graph)
    before = len(spread.defects(graph, byid, p.floor))

    spread_stats = spread.spread(
        graph, orig, p.floor, p.target, p.passes,
        base_v16=base_v16, band=p.band, unlock_zero=p.unlock_zero,
        compound=p.compound, comp_push=p.comp_push,
        legal=shapes.legal if shapes is not None else None)
    # Р5: клапан степени 1 с трубой поперёк оси поворачивается по трубе и
    # сдвигается талией на её линию (`valve_turn`) — до финальной посадки,
    # чтобы она уже видела новую ось; не повернуть — крючок в осевую талию.
    turn_stats = valve_turn.turn_single_valves(
        graph, shapes.legal if shapes is not None else None, p)
    # Финальная посадка — по модели точек прикрепления (решение заказчика
    # 2026-09-22): выверенный порт клапана, середина рамки с допуском,
    # слоты вокруг опорной точки. Внутренние стадии (расстановка, пробы
    # раздвигания) сажают каноном со слабиной — раскладка не теряет ходов.
    # Сервер — всегда с правилом Р5 (axial): клапан степени 1–2 принимает
    # трубы только на осевых гранях, в талию (`seating.axial_faces`); тот же
    # план граней у пинов роутера и у страховки.
    reseat_all_endpoints(graph, model=True, slots=True, axial=True)

    # Э7-b: этап роутинга — обход чужих форм libavoid. Только waypoints рёбер,
    # узлы не двигаются; хуже входа — полный откат внутри apply_routing.
    # Без биндинга (или routing=False) раскладка работает как раньше.
    routing_stats = None
    if p.routing and avoid_available():
        from . import avoid_router
        routing_stats = avoid_router.apply_routing(
            graph, orig, base_v16, p,
            legal=shapes.legal if shapes is not None else None)

    # Роутер переводит часть концов в порты других граней, страховка
    # выпрямляет неразведённые ступеньки (и выводит их из слотов): занятость
    # граней меняется, разложенные слоты устаревают. Посадка по модели
    # (рёбра с маршрутом — по осям своих стабов, колено едет за слотом) и
    # страховка по кругу, пока страховке нечего выпрямлять — итог неподвижен
    # для той же посадки при открытии холста (`seat_edge_endpoints`).
    # Страховка: ступенька, которую роутер не развёл, выпрямляется, а не
    # остаётся косой (середина рамки уступает на всю грань; порт клапана —
    # только последним рубежом, счётчик ports_yielded).
    straight_stats = {}
    straightened = yielded = 0
    for _round in range(3):
        if routing_stats is not None or _round:
            reseat_all_endpoints(graph, model=True, slots=True, axial=True)
        step = {}
        n = straighten_unrouted(graph, stats=step, axial=True)
        straightened += n
        yielded += step.get("ports_yielded", 0)
        if not n:
            break
    straight_stats["ports_yielded"] = yielded

    after = len(spread.defects(graph, nodes_by_id(graph), p.floor))
    return graph, {"defects_before": before, "defects_after": after,
                   "axial": axial_stats, "spread": spread_stats,
                   "routing": routing_stats, "straightened": straightened,
                   "valve_turn": turn_stats,
                   "ports_yielded": straight_stats.get("ports_yielded", 0)}
