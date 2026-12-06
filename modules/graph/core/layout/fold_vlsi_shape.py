# -*- coding: utf-8 -*-
"""fold_vlsi_shape — формы крупных блоков для свёртки fold_vlsi_compact (vc4, правило Максима 06.10).

Правило: блок или труба внутри формы КРУПНОГО блока (контур segmentation — как <Polygon> FXML, иначе рамка)
законны, только если в ОРИГИНАЛЕ (letterbox растра — вход свёртки) они тоже были внутри этой формы; наложение
рамок обычных блоков законно, только если было в оригинале.

Здесь — то, чего не видит LP свёртки (она работает с прямоугольниками-полосами контура):
* `original(graph)` — отношения оригинала по ТОЧНЫМ формам: чей центр стоял внутри формы крупного блока
  (содержимое), какие формы налезали, какие хорды труб заходили внутрь;
* `repair_poly_ends(graph, rel)` — конец трубы на контуре, который посадка (`seating._poly_hit`: луч замка из
  центроида контура, ДАЛЬНЕЕ пересечение) уводит на дальнюю грань: труба от узла в кармане контура (стрелка
  под выступом турбины, в «чаше» днища бака) шла сквозь тело контура к его дальнему краю (54a60fd1 edge_manual_15,
  089feca2 edge_manual_2/4). Конец переносится в ближнюю точку контура, куда посадка попадает сама: прямой
  отрезок от грани узла по нормали до первой встречи с контуром, если дальнее пересечение линии замка — эта же
  точка (иначе — другая грань узла или колено «грань узла -> линия -> контур»). Средняя точка на линии задаёт
  замок обоим концам — открытие вкладкой его не сдвигает;
* `wall_connectors(graph)` — коннекторы «на стенке» крупной рамки: центр внутри (содержимое), а трубы в оригинале к
  рамке не заходят и подходят к одной грани; свёртка ставит их на эту грань (иначе трубы шли сквозь тело хозяина);
* `illegal(N, X, Y, oi)` — незаконные наложения решения LP теми же отношениями, что у детектора правила.
"""
from __future__ import annotations

import logging
import math

from modules.graph.core import contact
from modules.graph.core.graph_access import degrees, edge_ends, edges as g_edges, is_connector, nodes_by_id

log = logging.getLogger(__name__)

TOL = 3.0                 # px: «на краю» (как детектор и BORDER_TOL layout/_shapes)
BIG_AREA = 2500.0         # px²: крупный блок без стандарта (как детектор)
REPAIR_IN = 6.0           # px: пробег трубы внутри контура (форма, усаженная на 2 px), с которого чиним конец
SEAT_TOL = 1.0            # px: посадка попала в ту же точку
FACE_M = 4.0              # px: порт рамки не ближе к углу (как свёртка)
PORT_STEP = 2.0           # px: шаг перебора порта вдоль грани
STUB = 8.0                # px: стаб колена от грани узла
MIN_PIPE = 2.0            # px: труба короче — не строим (склейка)
CLEAR = 1.0               # px: усадка чужой формы при проверке «сквозь»


def _seg_of(n):
    """Контур узла, на который сажается конец (полигон без скина), иначе None (как `_node_poly` свёртки)."""
    from modules.graph.core.pretransform import FIXED_SIZES
    seg = n.get("segmentation")
    if (seg and isinstance(seg, list) and len(seg) >= 6 and not isinstance(seg[0], (list, tuple))
            and n.get("class_name") not in FIXED_SIZES and not n.get("_axis")):
        return seg
    return None


def _rect(n):
    bb = n.get("bbox")
    if is_connector(n) or not bb or len(bb) != 4 or bb[2] <= bb[0] or bb[3] <= bb[1]:
        return None
    return tuple(float(v) for v in bb)


def _shape(n):
    """Нарисованная форма блока (shapely): контур segmentation, иначе рамка; None — коннектор."""
    from shapely.geometry import Polygon, box
    seg = n.get("segmentation")
    if seg and isinstance(seg, list) and len(seg) >= 6 and not isinstance(seg[0], (list, tuple)):
        P = Polygon(list(zip([float(v) for v in seg[0::2]], [float(v) for v in seg[1::2]])))
        if not P.is_valid:
            P = P.buffer(0)
        if not P.is_empty and P.area > 1.0:
            return P
    r = _rect(n)
    return box(*r) if r else None


def _center(n, det=None):
    """Центр узла как у детектора: центр рамки (детекции, если дана), у коннектора — центроид. -> (x, y)."""
    d = (det or {}).get(n.get("id"))
    if d and len(d) == 4 and not is_connector(n):
        return (float(d[0]) + float(d[2])) / 2.0, (float(d[1]) + float(d[3])) / 2.0
    r = _rect(n)
    if r is not None:
        return (r[0] + r[2]) / 2.0, (r[1] + r[3]) / 2.0
    c = n.get("centroid") or [0.0, 0.0]
    return float(c[1]), float(c[0])


def original(graph):
    """Отношения оригинала (вход свёртки — letterbox растра; рамки — детекции `graph.detected_bbox`, контуры —
    segmentation входа). -> {"inside": {хозяин: {узлы, чей центр внутри его формы с допуском TOL}},
    "big": {крупные блоки}}. Крупный — с контуром или без стандарта с рамкой детекции ≥ BIG_AREA."""
    from shapely.geometry import Point, Polygon, box
    from modules.graph.core.pretransform import FIXED_SIZES
    det = (graph.get("graph") or {}).get("detected_bbox") or {}
    nodes = graph.get("nodes") or []
    big, shp = set(), {}
    for n in nodes:
        if is_connector(n) or _rect(n) is None:
            continue
        nid = n.get("id")
        seg = n.get("segmentation")
        has_poly = bool(seg) and isinstance(seg, list) and len(seg) >= 6 and not isinstance(seg[0], (list, tuple))
        d = det.get(nid)
        r = tuple(float(v) for v in d) if d and len(d) == 4 else _rect(n)
        area = max(r[2] - r[0], 0.0) * max(r[3] - r[1], 0.0)
        if not (has_poly or (n.get("class_name") not in FIXED_SIZES and area >= BIG_AREA)):
            continue
        big.add(nid)
        if has_poly:
            P = Polygon(list(zip([float(v) for v in seg[0::2]], [float(v) for v in seg[1::2]])))
            if not P.is_valid:
                P = P.buffer(0)
        else:
            P = box(*r)
        shp[nid] = P
    inside = {}
    for hid in sorted(shp, key=str):
        P = shp[hid].buffer(TOL)
        got = set()
        for n in nodes:
            nid = n.get("id")
            if nid == hid:
                continue
            if P.contains(Point(*_center(n, det))):
                got.add(nid)
        inside[hid] = got
    return {"inside": inside, "big": big}


# ───────────────────────────── концы на контуре ─────────────────────────────

def _poly_pts(seg):
    return [(float(seg[k]), float(seg[k + 1])) for k in range(0, len(seg) - 1, 2)]


def _axis_hits(pts, vertical, line):
    """Пересечения прямой x = line (vertical) или y = line с контуром: координаты вдоль прямой (по возрастанию)."""
    out = []
    for (x1, y1), (x2, y2) in zip(pts, pts[1:] + pts[:1]):
        if vertical:
            a1, a2, b1, b2 = x1, x2, y1, y2
        else:
            a1, a2, b1, b2 = y1, y2, x1, x2
        if (a1 - line) * (a2 - line) > 0 or abs(a2 - a1) < 1e-12:
            continue
        out.append(b1 + (b2 - b1) * (line - a1) / (a2 - a1))
    return sorted(out)


def _first_hit(pts, p0, d):
    """Первая встреча луча p0 + t·d (t > 0, d — ось) с контуром. -> (x, y) | None."""
    vertical = d[0] == 0
    line = p0[0] if vertical else p0[1]
    o = p0[1] if vertical else p0[0]
    s = d[1] if vertical else d[0]
    best = None
    for v in _axis_hits(pts, vertical, line):
        t = (v - o) * s
        if t > 1e-6 and (best is None or t < best):
            best = t
    if best is None:
        return None
    return (p0[0], o + s * best) if vertical else (o + s * best, p0[1])


def _seat_sim(P, seg, end, mid, vertical):
    """Куда посадка (`seating._poly_hit` с замком отрезка end->mid) положит конец на контуре P."""
    from modules.graph.core.seating import _poly_hit
    lock = ("V", end[0]) if vertical else ("H", end[1])
    return _poly_hit(P, seg, mid[0], mid[1], lock)


def _faces(O, deg, plan_face):
    """Грани выхода из узла O и опорные точки: [(грань, (x, y) | None — по всей грани)]. Коннектор — центроид
    по четырём направлениям; клапан Р5 — осевые грани (из плана, если он есть), талия; прочая рамка — 4 грани."""
    if is_connector(O):
        c = O.get("centroid") or [0.0, 0.0]
        p = (float(c[1]), float(c[0]))
        return [(f, p) for f in ("L", "R", "T", "B")]
    r = _rect(O)
    if r is None:
        return []
    if contact.is_valve(O) and O.get("_axis") in ("H", "V"):
        refs = contact.face_refs(O, r) or {}
        if contact.axial_only(O, deg.get(O.get("id"), 0)):
            fs = ("L", "R") if O["_axis"] == "H" else ("T", "B")
            if plan_face in fs:
                fs = (plan_face,)
        else:
            fs = ("L", "R", "T", "B")
        out = []
        for f in fs:
            if f in refs:
                out.append((f, (r[0] if f == "L" else r[2], refs[f]) if f in ("L", "R")
                            else (refs[f], r[1] if f == "T" else r[3])))
            else:
                out.append((f, None))
        return out
    return [(f, None) for f in ("L", "R", "T", "B")]


_DIR = {"L": (-1, 0), "R": (1, 0), "T": (0, -1), "B": (0, 1)}


def _face_points(r, f, fixed):
    """Точки выхода на грани f рамки r: опорная (fixed) или середина, затем от середины в обе стороны с шагом."""
    if fixed is not None:
        return [fixed]
    if f in ("T", "B"):
        y = r[1] if f == "T" else r[3]
        lo, hi, mid = r[0] + FACE_M, r[2] - FACE_M, (r[0] + r[2]) / 2.0
        mk = lambda v: (v, y)  # noqa: E731
    else:
        x = r[0] if f == "L" else r[2]
        lo, hi, mid = r[1] + FACE_M, r[3] - FACE_M, (r[1] + r[3]) / 2.0
        mk = lambda v: (x, v)  # noqa: E731
    if lo > hi:
        return [mk(mid)]
    vals = [mid]
    k = 1
    while mid - k * PORT_STEP >= lo or mid + k * PORT_STEP <= hi:
        for v in (mid - k * PORT_STEP, mid + k * PORT_STEP):
            if lo <= v <= hi:
                vals.append(v)
        k += 1
    return [mk(v) for v in vals]


def _polyline(e):
    sp, tp = e.get("source_point"), e.get("target_point")
    return [(float(sp[1]), float(sp[0]))] + [(float(w[1]), float(w[0])) for w in (e.get("waypoints") or [])] \
        + [(float(tp[1]), float(tp[0]))]


def repair_poly_ends(graph, rel):
    """Концы на контуре, которые посадка увела на дальнюю грань (труба идёт сквозь своё тело), — в ближнюю
    точку контура, куда посадка попадает сама (см. шапку). Узлы не двигаются. -> число починенных труб."""
    try:
        from shapely.geometry import LineString, Point, Polygon
        from shapely.strtree import STRtree
    except ImportError:
        log.warning("fold_vlsi_shape: shapely недоступен — концы на контуре не чинятся")
        return 0
    from modules.graph.core.seating import axial_plan, reseat_all_endpoints
    byid = nodes_by_id(graph)
    deg = degrees(graph)
    plan = axial_plan(graph, byid)
    inside0 = rel.get("inside") or {}
    shp = {nid: _shape(n) for nid, n in byid.items() if not is_connector(n)}
    shp = {k: v for k, v in shp.items() if v is not None}
    sids = sorted(shp, key=str)
    stree = STRtree([shp[k] for k in sids]) if sids else None
    edges_ = list(g_edges(graph))
    lines = [LineString(_polyline(e)) if e.get("source_point") and e.get("target_point") else None for e in edges_]
    fixed = []
    for k, e in enumerate(edges_):
        if not e.get("source_point") or not e.get("target_point"):
            continue
        s, t = edge_ends(e)
        for P_id, O_id, pkey, okey, role_o in ((s, t, "source_point", "target_point", "target"),
                                               (t, s, "target_point", "source_point", "source")):
            P, O = byid.get(P_id), byid.get(O_id)
            if P is None or O is None or P_id == O_id:
                continue
            seg = _seg_of(P)
            if not seg or _seg_of(O):
                continue
            if O_id in inside0.get(P_id, ()):
                continue                         # содержимое контура: труба внутри законна
            poly = shp.get(P_id)
            if poly is None:
                continue
            pts = _polyline(e)
            inner = poly.buffer(-2.0)
            L_in = LineString(pts).intersection(inner).length if not inner.is_empty else 0.0
            if L_in < REPAIR_IN:
                continue
            cand = _best_entry(e, P, seg, poly, O, deg, plan.get((id(e), role_o)), shp, stree, sids,
                               lines, k, P_id, O_id)
            if cand is None:
                continue
            p0, E, mids = cand
            old = (e.get(okey), e.get(pkey), e.get("waypoints"), e.get("_slack"), e.get("_auto_route"))
            e[okey] = [p0[1], p0[0]]
            e[pkey] = [E[1], E[0]]
            wps = [[m[1], m[0]] for m in mids]
            e["waypoints"] = wps if okey == "source_point" else wps[::-1]
            e.pop("_slack", None)
            e["_auto_route"] = True
            fixed.append((k, e, old, okey, pkey))
            lines[k] = LineString(_polyline(e))
            break
    if not fixed:
        return 0
    # посадка (как хвост и открытие) — починенный конец обязан остаться на месте
    snap = [(e.get("source_point"), e.get("target_point"), [list(w) for w in e.get("waypoints") or []])
            for _k, e, _o, _a, _b in fixed]
    reseat_all_endpoints(graph, model=True, slots=True, axial=True)
    n_ok = 0
    for (k, e, old, okey, pkey), (sp, tp, wps) in zip(fixed, snap):
        moved = any(abs(float(a[i]) - float(b[i])) > 0.75 for a, b in ((e["source_point"], sp),
                                                                     (e["target_point"], tp)) for i in (0, 1))
        if moved:
            e[okey], e[pkey], e["waypoints"] = old[0], old[1], old[2] if old[2] is not None else []
            if old[3] is not None:
                e["_slack"] = old[3]
            if old[4] is None:
                e.pop("_auto_route", None)
            else:
                e["_auto_route"] = old[4]
            continue
        n_ok += 1
    if n_ok < len(fixed):
        reseat_all_endpoints(graph, model=True, slots=True, axial=True)
    return n_ok


def _best_entry(e, P, seg, poly, O, deg, plan_face, shp, stree, sids, lines, k, P_id, O_id):
    """Лучший вход в контур P от узла O: прямой отрезок от грани O по нормали до первой встречи с контуром
    (посадка попадает туда же), иначе колено «стаб от грани O -> поворот -> прямой вход в контур».
    -> (точка выхода из O, точка на контуре, [изломы/средняя точка]) | None."""
    from shapely.geometry import LineString, Point
    pts = _poly_pts(seg)
    rO = _rect(O)
    cur = None
    ok_ = e.get("source_point") if e.get("source") == O_id else e.get("target_point")
    if ok_ is not None:
        cur = (float(ok_[1]), float(ok_[0]))
    if rO is not None and cur is not None:
        from modules.graph.core.seating import _end_side
        cur_face = _end_side(rO, cur[0], cur[1])
    else:
        cur_face = None
    others = [ln for kk, ln in enumerate(lines) if kk != k and ln is not None]

    def foreign_hit(a, b):
        """Отрезок a-b заходит в чужую форму (не O и не P) глубже CLEAR."""
        if stree is None:
            return False
        ln = LineString([a, b])
        if ln.length < 1e-6:
            return False
        for q in stree.query(ln):
            nid = sids[int(q)]
            if nid in (P_id, O_id):
                continue
            g = shp[nid]
            inner = g.buffer(-CLEAR) if g.area > 4 * CLEAR * CLEAR else g
            if not inner.is_empty and ln.intersection(inner).length > 0.5:
                return True
        return False

    def poly_in(a, b):
        ln = LineString([a, b])
        inner = poly.buffer(-1.0)
        return (ln.intersection(inner).length if not inner.is_empty else 0.0) > 0.5

    def crossings(path):
        ln = LineString(path)
        return sum(1 for o in others if ln.crosses(o))

    cands = []
    for f, fixed_pt in _faces(O, deg, plan_face):
        d = _DIR[f]
        starts = [fixed_pt] if (fixed_pt is not None or rO is None) else _face_points(rO, f, None)
        if is_connector(O):
            starts = [fixed_pt]
        for i_s, p0 in enumerate(starts):
            if poly.buffer(-0.5).contains(Point(p0)):
                continue                     # выход уже внутри контура
            E = _first_hit(pts, p0, d)
            if E is None:
                continue
            L = abs(E[0] - p0[0]) + abs(E[1] - p0[1])
            if L < MIN_PIPE:
                continue
            mid = ((p0[0] + E[0]) / 2.0, (p0[1] + E[1]) / 2.0)
            sim = _seat_sim(P, seg, E, mid, d[0] == 0)
            if sim is None or abs(sim[0] - E[0]) > SEAT_TOL or abs(sim[1] - E[1]) > SEAT_TOL:
                continue
            if foreign_hit(p0, E) or poly_in(p0, E):
                continue
            # цена: смена грани узла, длина, пересечения с готовыми трубами, уход порта от середины грани
            key = (0 if f == cur_face else 1, crossings([p0, E]), round(L / 40.0, 1), i_s)
            cands.append((key, p0, E, [mid]))
            break                            # ближайший к середине годный порт этой грани
    if not cands:
        # колено: стаб от грани O, поворот, прямой вход в контур по второй оси
        for f, fixed_pt in _faces(O, deg, plan_face):
            d = _DIR[f]
            p0 = fixed_pt if fixed_pt is not None else (
                _face_points(rO, f, None)[0] if rO is not None else None)
            if p0 is None:
                continue
            for d2 in ((0, -1), (0, 1)) if d[1] == 0 else ((-1, 0), (1, 0)):
                for stub in (STUB, 16.0, 24.0, 40.0, 64.0):
                    c = (p0[0] + d[0] * stub, p0[1] + d[1] * stub)
                    if poly.buffer(-0.5).contains(Point(c)):
                        break
                    E = _first_hit(pts, c, d2)
                    if E is None:
                        continue
                    L2 = abs(E[0] - c[0]) + abs(E[1] - c[1])
                    if L2 < MIN_PIPE:
                        continue
                    sim = _seat_sim(P, seg, E, c, d2[0] == 0)
                    if sim is None or abs(sim[0] - E[0]) > SEAT_TOL or abs(sim[1] - E[1]) > SEAT_TOL:
                        continue
                    if foreign_hit(p0, c) or foreign_hit(c, E) or poly_in(p0, c) or poly_in(c, E):
                        continue
                    key = (1 + (0 if f == cur_face else 1), crossings([p0, c, E]), round((stub + L2) / 40.0, 1), 0)
                    cands.append((key, p0, E, [c]))
                    break
    if not cands:
        return None
    best = min(cands, key=lambda t: t[0])
    return best[1], best[2], best[3]


# ───────────────────────────── стенные коннекторы ─────────────────────────────
WALL_D = 8.0              # px: хорда подходит к грани рамки хозяина не дальше (внутрь или наружу)
WALL_DEPTH = 1.0          # px: стенной коннектор — на грани, на столько внутри (содержимое; труба в стенку — стаб)
WALL_SPAN = 2.0           # px: конец хорды за краем грани вдоль неё не дальше
WALL_SMALL = True         # vc4_v2: и у мелкой рамки без стандарта (блок под трубой: узел графа в центре рамки, труба —
                          # по её грани; без этого блок садился на трубу «наездником» и труба шла сквозь него, app-470a-05)


def wall_connectors(graph):
    """Коннекторы «на стенке» крупного блока-рамки (без контура): центр в оригинале глубже TOL внутри рамки хозяина
    (по правилу Максима — его содержимое), а все его трубы в оригинале к хозяину не заходят (хорда внутри рамки,
    усаженной на TOL, короче PIPE_REF = 2 px) и подходят к ОДНОЙ грани рамки (конец хорды у коннектора — не дальше
    WALL_D от грани). Так граф строит узел турбины/шкафа: точка в центре рамки, трубы — у её стенки (app-470a-20
    node_70: центр цилиндра, обе трубы — у нижней грани). Свёртка держала такой коннектор в центре, и его трубы шли
    сквозь тело хозяина, где в оригинале их не было (незаконно). Место коннектора — точка грани у концов его хорд,
    WALL_DEPTH внутри (содержимое остаётся внутри). -> {id коннектора: {"host", "face", "pt": (x, y)}}."""
    from modules.graph.core.pretransform import FIXED_SIZES
    det = (graph.get("graph") or {}).get("detected_bbox") or {}
    nodes = graph.get("nodes") or []
    hosts = {}
    for n in nodes:
        if is_connector(n) or _rect(n) is None or _seg_of(n) or n.get("segmentation"):
            continue
        if n.get("class_name") in FIXED_SIZES or n.get("_axis"):
            continue
        d = det.get(n.get("id"))
        r = tuple(float(v) for v in d) if d and len(d) == 4 else _rect(n)
        if (r[2] - r[0]) * (r[3] - r[1]) >= BIG_AREA or (WALL_SMALL and min(r[2] - r[0], r[3] - r[1]) > 2.0 * TOL):
            hosts[n.get("id")] = r
    if not hosts:
        return {}
    inc = {}
    for e in g_edges(graph):
        s, t = edge_ends(e)
        for nid, key in ((s, "source_point"), (t, "target_point")):
            if nid is not None:
                inc.setdefault(nid, []).append((e, key))
    out = {}
    for n in nodes:
        if not is_connector(n):
            continue
        cid = n.get("id")
        cx, cy = _center(n)
        own = [(hid, r) for hid, r in hosts.items()
               if r[0] + TOL < cx < r[2] - TOL and r[1] + TOL < cy < r[3] - TOL]
        if not own:
            continue
        hid, r = min(own, key=lambda t: ((t[1][2] - t[1][0]) * (t[1][3] - t[1][1]), str(t[0])))
        ends = inc.get(cid) or []
        if not ends:
            continue
        faces, along, along_fix = set(), [], []
        ok = True
        ri = (r[0] + TOL, r[1] + TOL, r[2] - TOL, r[3] - TOL)
        for e, key in ends:
            sp, tp = e.get("source_point"), e.get("target_point")
            if not sp or not tp:
                ok = False
                break
            a = (float(sp[1]), float(sp[0]))
            b = (float(tp[1]), float(tp[0]))
            if _seg_in_rect(a, b, ri) >= 2.0:
                ok = False               # хорда заходит в хозяина — труба внутри законна, коннектор не стенной
                break
            px, py = (a if key == "source_point" else b)
            dist = {"L": abs(px - r[0]), "R": abs(px - r[2]), "T": abs(py - r[1]), "B": abs(py - r[3])}
            f = min(sorted(dist), key=lambda k: dist[k])
            span_ok = (r[1] - WALL_SPAN <= py <= r[3] + WALL_SPAN) if f in ("L", "R") else \
                (r[0] - WALL_SPAN <= px <= r[2] + WALL_SPAN)
            if dist[f] > WALL_D or not span_ok:
                ok = False
                break
            faces.add(f)
            along.append(py if f in ("L", "R") else px)
            if None not in edge_ends(e):
                along_fix.append(along[-1])  # висячая хорда у сырых данных бывает развёрнута — место по прочим
        if not ok or len(faces) != 1:
            continue
        f = faces.pop()
        a = sum(along_fix or along) / len(along_fix or along)
        if f in ("L", "R"):
            a = min(max(a, r[1] + FACE_M), r[3] - FACE_M)
            pt = (r[0] + WALL_DEPTH if f == "L" else r[2] - WALL_DEPTH, a)
        else:
            a = min(max(a, r[0] + FACE_M), r[2] - FACE_M)
            pt = (a, r[1] + WALL_DEPTH if f == "T" else r[3] - WALL_DEPTH)
        own = any(hid in edge_ends(e) for e, _key in ends)
        out[cid] = {"host": hid, "face": f, "pt": pt, "own": own}
    return out


def _seg_in_rect(a, b, r):
    """Длина отрезка a-b внутри прямоугольника r (x1, y1, x2, y2) — отсечение Лианга–Барски."""
    if r[2] <= r[0] or r[3] <= r[1]:
        return 0.0
    dx, dy = b[0] - a[0], b[1] - a[1]
    t0, t1 = 0.0, 1.0
    for p, q in ((-dx, a[0] - r[0]), (dx, r[2] - a[0]), (-dy, a[1] - r[1]), (dy, r[3] - a[1])):
        if abs(p) < 1e-12:
            if q < 0:
                return 0.0
            continue
        t = q / p
        if p < 0:
            t0 = max(t0, t)
        else:
            t1 = min(t1, t)
        if t0 > t1:
            return 0.0
    return (t1 - t0) * math.hypot(dx, dy)


# ───────────────────────────── наложения в решении LP ─────────────────────────────
# Те же отношения, что у детектора правила Максима (fold4/detect/overlap.py): форма — контур (иначе рамка), крупный —
# с контуром или без стандарта с рамкой детекции ≥ BIG_AREA; «гость в хозяине»: c — центр гостя глубже TOL внутри
# формы хозяина (в оригинале — с допуском TOL наружу), frac — доля площади гостя внутри, depth — заход вглубь.
DEEP = 6.0                # px: заметно вглубь
FRAC = 0.15               # доля площади гостя — заметная часть
DEPTH_MAX = 64.0


class OrigIndex:
    """Формы оригинала по индексам узлов свёртки (`_N`): рамка детекции, контур входа, центр, крупный ли."""

    def __init__(self, N, graph):
        from shapely.geometry import Polygon, box
        from modules.graph.core.pretransform import FIXED_SIZES
        det = (graph.get("graph") or {}).get("detected_bbox") or {}
        self.shape, self.center, self.big, self.poly = {}, {}, set(), set()
        for m in N:
            n = m.node
            if m.kind == "conn":
                self.center[m.i] = (m.cx, m.cy)
                continue
            d = det.get(m.id)
            r = tuple(float(v) for v in d) if d and len(d) == 4 else (m.cx + m.l, m.cy + m.t, m.cx + m.r,
                                                                      m.cy + m.b)
            self.center[m.i] = ((r[0] + r[2]) / 2.0, (r[1] + r[3]) / 2.0)
            seg = n.get("segmentation")
            P = None
            if seg and isinstance(seg, list) and len(seg) >= 6 and not isinstance(seg[0], (list, tuple)):
                P = Polygon(list(zip([float(v) for v in seg[0::2]], [float(v) for v in seg[1::2]])))
                if not P.is_valid:
                    P = P.buffer(0)
                if P.is_empty or P.area <= 1.0:
                    P = None
            if P is not None:
                self.poly.add(m.i)
            self.shape[m.i] = P if P is not None else box(*r)
            area = max(r[2] - r[0], 0.0) * max(r[3] - r[1], 0.0)
            if P is not None or (n.get("class_name") not in FIXED_SIZES and area >= BIG_AREA):
                self.big.add(m.i)
        self._rel = {}
        # содержимое крупных (центр оригинала глубже TOL внутри формы) — один раз: {хозяин: [узлы]}
        import shapely
        self.content = {}
        ids = sorted(self.center)
        xs = [self.center[i][0] for i in ids]
        ys = [self.center[i][1] for i in ids]
        for h in sorted(self.big):
            rin = self.shape[h].buffer(-TOL)
            if rin.is_empty:
                continue
            hit = shapely.contains_xy(rin, xs, ys)
            mem = [i for i, f in zip(ids, hit) if f and i != h
                   and not (i in self.shape and self.shape[i].area >= self.shape[h].area)]
            if mem:
                self.content[h] = mem

    def rel(self, g, h):
        """Отношение оригинала «гость g в хозяине h» (с допуском в сторону законности), с кэшем."""
        k = (g, h)
        if k not in self._rel:
            self._rel[k] = _rel(self.shape[g], self.center[g], self.shape[h], True)
        return self._rel[k]


def _depth(Gs, Hs):
    if not Gs.intersects(Hs):
        return -Gs.distance(Hs)
    if Gs.intersects(Hs.buffer(-DEPTH_MAX)):
        return DEPTH_MAX
    lo, hi = 0.0, DEPTH_MAX
    for _ in range(8):
        mid = (lo + hi) / 2
        if Gs.intersects(Hs.buffer(-mid)):
            lo = mid
        else:
            hi = mid
    return lo


def _rel(Gs, gc, Hs, orig):
    from shapely.geometry import Point
    c = Hs.buffer(TOL if orig else -TOL).contains(Point(gc))
    if not Gs.intersects(Hs):
        return {"c": c, "frac": 0.0, "depth": -Gs.distance(Hs)}
    return {"c": c, "frac": Gs.intersection(Hs).area / max(Gs.area, 1e-9), "depth": _depth(Gs, Hs)}


def _noticeable(o):
    return o["c"] or o["depth"] >= DEEP or (o["frac"] >= FRAC and o["depth"] > TOL)


def _stronger(o, r):
    if r["c"]:
        return False
    d0 = max(r["depth"], 0.0)
    return o["c"] or (o["frac"] - r["frac"] >= FRAC and o["depth"] - d0 >= TOL) or o["depth"] - d0 >= DEEP


def solution_shapes(N, X, Y):
    """Формы узлов в решении LP: {i: shapely}, центры {i: (x, y)} (контур — масштаб m.f вокруг центроида входа)."""
    from shapely.geometry import Polygon, box
    shp, cen = {}, {}
    for m in N:
        x, y = X[m.i], Y[m.i]
        if m.kind == "conn":
            cen[m.i] = (x, y)
            continue
        r = (x + m.l, y + m.t, x + m.r, y + m.b)
        cen[m.i] = ((r[0] + r[2]) / 2.0, (r[1] + r[3]) / 2.0)
        seg = m.node.get("segmentation")
        P = None
        if seg and isinstance(seg, list) and len(seg) >= 6 and not isinstance(seg[0], (list, tuple)):
            pts = [(x + (float(seg[k]) - m.cx) * m.f[0], y + (float(seg[k + 1]) - m.cy) * m.f[1])
                   for k in range(0, len(seg) - 1, 2)]
            P = Polygon(pts)
            if not P.is_valid:
                P = P.buffer(0)
            if P.is_empty or P.area <= 1.0:
                P = None
        shp[m.i] = P if P is not None else box(*r)
    return shp, cen


def _cin(c, r, t):
    return r[0] + t < c[0] < r[2] - t and r[1] + t < c[1] < r[3] - t


def illegal(N, X, Y, oi, with_content=True):
    """Незаконные наложения решения по правилу Максима. -> [(вид 'a'|'b'|'g', гость, хозяин, сведения)].
    a — блок заметно в форме крупного (и сильнее, чем в оригинале); b — рамки обычных блоков перекрыты глубже TOL
    по обеим осям, а в оригинале не перекрывались (или перекрытие заметно усилилось); g — содержимое крупного
    (центр в оригинале глубже TOL внутри) выпало: центр снаружи формы дальше TOL."""
    from shapely.geometry import Point
    from shapely.strtree import STRtree
    shp, cen = solution_shapes(N, X, Y)
    ids = sorted(shp)
    out = []
    if not ids:
        return out
    tree = STRtree([shp[k] for k in ids])
    seen = set()
    for a in ids:
        for q in tree.query(shp[a]):
            b = ids[int(q)]
            if b == a:
                continue
            key = (min(a, b), max(a, b))
            if key in seen:
                continue
            seen.add(key)
            a_, b_ = key
            if a_ in oi.big or b_ in oi.big:
                if a_ in oi.big and b_ in oi.big:
                    g, h = (a_, b_) if oi.shape[a_].area <= oi.shape[b_].area else (b_, a_)
                else:
                    g, h = (b_, a_) if a_ in oi.big else (a_, b_)
                ro = _rel(shp[g], cen[g], shp[h], False)
                if not _noticeable(ro) or not _stronger(ro, oi.rel(g, h)):
                    continue
                out.append(("a", g, h, ro))
            else:
                ra, rb = shp[a_].bounds, shp[b_].bounds
                ix = min(ra[2], rb[2]) - max(ra[0], rb[0])
                iy = min(ra[3], rb[3]) - max(ra[1], rb[1])
                if not (ix > TOL and iy > TOL):
                    continue
                oa, ob = oi.shape[a_].bounds, oi.shape[b_].bounds
                jx = min(oa[2], ob[2]) - max(oa[0], ob[0])
                jy = min(oa[3], ob[3]) - max(oa[1], ob[1])
                if jx > 0 and jy > 0:
                    amin = min((ra[2] - ra[0]) * (ra[3] - ra[1]), (rb[2] - rb[0]) * (rb[3] - rb[1]))
                    omin = min((oa[2] - oa[0]) * (oa[3] - oa[1]), (ob[2] - ob[0]) * (ob[3] - ob[1]))
                    o = {"c": _cin(cen[a_], rb, TOL) or _cin(cen[b_], ra, TOL), "frac": ix * iy / max(amin, 1e-9),
                         "depth": min(ix, iy)}
                    r = {"c": _cin(oi.center[a_], ob, -TOL) or _cin(oi.center[b_], oa, -TOL),
                         "frac": jx * jy / max(omin, 1e-9), "depth": min(jx, jy)}
                    if not _stronger(o, r):
                        continue
                out.append(("b", a_, b_, {"ix": ix, "iy": iy}))
    if with_content:
        import shapely
        for h, mem in sorted(oi.content.items()):
            if h not in shp:
                continue
            oout = shp[h].buffer(TOL)
            mem = [i for i in mem if i in cen]
            hit = shapely.contains_xy(oout, [cen[i][0] for i in mem], [cen[i][1] for i in mem])
            for i, f in zip(mem, hit):
                if not f:
                    out.append(("g", i, h, {}))
    return out
