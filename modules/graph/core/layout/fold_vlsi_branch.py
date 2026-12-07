# -*- coding: utf-8 -*-
"""fold_vlsi_branch — перенос целых веток в пустые зоны листа для свёртки fold_vlsi_compact.

Решение Максима 05.10 (а): ветка, связанная с остальным одной трубой (мост графа), может целиком переехать в
пустую зону листа; труба к ней перепрокладывается, внутри ветки порядок соседей сохраняется. Картограмма
заполняет пустое непрерывной деформацией, но жёсткие прямые и ряды держат схему — пустая зона остаётся.

По готовой раскладке (первый проход свёртки): сетка занятости (рамки с полем, трубы), крупнейший пустой
прямоугольник поля листа; ветки на мостах (2+ блока, не больше BR_MAX_NODES узлов, без чужих рамок внутри
своей), чья рамка с полем входит в зону, а крепление (узел на другом конце моста) не дальше MAX_DIST от
места в зоне; из них — самая крупная. Место в зоне — ближайшее к креплению. Перенос пишется во ВХОД
второго прохода (координаты оригинала ветки сдвинуты на вектор переноса, делённый на растяжение листа):
свёртка заново считает картограмму, порядок и трубы так, будто ветка стояла там в растре. Мост становится
косой трубой оригинала — его ведёт роутер. Принимается второй проход вызывающим (мера зоны и наложений).
"""
from __future__ import annotations

import math

import networkx as nx
import numpy as np

CELL = 16.0              # px: клетка сетки занятости
BLOCK_PAD = 16.0         # px: рамка занимает и поле вокруг
PIPE_PAD = 6.0           # px: труба занимает полосу
ZONE_MIN = (220.0, 160.0)  # px: пустая зона не меньше (ш, в)
FIT_PAD = 30.0           # px: ветка в зоне с полем от краёв зоны
BR_MIN_BLOCKS = 2        # блоков в ветке не меньше
BR_MAX_NODES = 30        # узлов в ветке не больше
MAX_DIST = 450.0         # px: крепление ветки не дальше от её места в зоне
MAX_MOVES = 2            # веток за свёртку
MAX_SHIFT = 300.0        # px: ветка переезжает не дальше
PATTERN_TOL = 3.0        # px: блок ветки на одной линии с однотипным блоком вне ветки — ветка часть узора


def _poly(e):
    sp, tp = e.get("source_point"), e.get("target_point")
    if not sp or not tp:
        return []
    return [(float(sp[1]), float(sp[0]))] + [(float(w[1]), float(w[0])) for w in (e.get("waypoints") or [])] + \
           [(float(tp[1]), float(tp[0]))]


def _rect(n):
    bb = n.get("bbox")
    if bb and len(bb) == 4 and n.get("type") != "connector":
        return tuple(float(v) for v in bb)
    c = n.get("centroid") or [0.0, 0.0]
    return (float(c[1]), float(c[0]), float(c[1]), float(c[0]))


def occupancy(g, W, H, M, skip=()):
    """Сетка занятости поля листа: True — занято (рамки с полем BLOCK_PAD, трубы полосой PIPE_PAD).
    skip — id узлов, чьи рамки и трубы не учитываются. -> (occ, x0, y0)."""
    nx_, ny_ = int(math.ceil((W - 2 * M) / CELL)), int(math.ceil((H - 2 * M) / CELL))
    occ = np.zeros((ny_, nx_), dtype=bool)

    def mark(x1, y1, x2, y2):
        i0 = max(int((x1 - M) // CELL), 0)
        i1 = min(int((x2 - M) // CELL), nx_ - 1)
        j0 = max(int((y1 - M) // CELL), 0)
        j1 = min(int((y2 - M) // CELL), ny_ - 1)
        if i0 <= i1 and j0 <= j1:
            occ[j0:j1 + 1, i0:i1 + 1] = True
    for n in g.get("nodes") or []:
        if n.get("id") in skip:
            continue
        r = _rect(n)
        p = BLOCK_PAD if n.get("type") != "connector" else PIPE_PAD
        mark(r[0] - p, r[1] - p, r[2] + p, r[3] + p)
    for e in g.get("links") or []:
        if e.get("source") in skip or e.get("target") in skip:
            continue
        pts = _poly(e)
        for a, b in zip(pts, pts[1:]):
            mark(min(a[0], b[0]) - PIPE_PAD, min(a[1], b[1]) - PIPE_PAD,
                 max(a[0], b[0]) + PIPE_PAD, max(a[1], b[1]) + PIPE_PAD)
    return occ


def largest_empty(free):
    """Крупнейший прямоугольник True на сетке (гистограммы по строкам). -> (площадь клеток, (j0, i0, j1, i1))."""
    ny_, nx_ = free.shape
    h = np.zeros(nx_, dtype=int)
    best, where = 0, None
    for j in range(ny_):
        h = np.where(free[j], h + 1, 0)
        st = []
        for i in range(nx_ + 1):
            cur = int(h[i]) if i < nx_ else 0
            start = i
            while st and st[-1][1] >= cur:
                s, hh = st.pop()
                if hh * (i - s) > best:
                    best, where = hh * (i - s), (j - hh + 1, s, j, i - 1)
                start = s
            st.append((start, cur))
    return best, where


def branches(g):
    """Ветки на мостах: [(узлы ветки, крепление, ребро моста)]; ветка — меньшая сторона моста."""
    byid = {n.get("id"): n for n in g.get("nodes") or []}
    G = nx.Graph()
    G.add_nodes_from(sorted(byid))
    mult = {}
    eid = {}
    for e in g.get("links") or []:
        s, t = e.get("source"), e.get("target")
        if s in byid and t in byid and s != t:
            k = (min(s, t), max(s, t))
            mult[k] = mult.get(k, 0) + 1
            eid[k] = e.get("id")
            G.add_edge(s, t)
    out = []
    for a, b in sorted(nx.bridges(G)):
        k = (min(a, b), max(a, b))
        if mult.get(k, 0) != 1:
            continue
        G.remove_edge(a, b)
        ca = nx.node_connected_component(G, a)
        cb = nx.node_connected_component(G, b)
        G.add_edge(a, b)
        S, att = (ca, b) if len(ca) <= len(cb) else (cb, a)
        if len(S) > BR_MAX_NODES:
            continue
        nb = sum(1 for v in S if byid[v].get("type") != "connector" and byid[v].get("bbox"))
        if nb < BR_MIN_BLOCKS:
            continue
        out.append((frozenset(S), att, eid[k]))
    return out


def _in_pattern(S, byid, blocks):
    """Есть ли у блока ветки однотипный (тот же класс) блок вне ветки на той же вертикали или горизонтали
    (центры ближе PATTERN_TOL)."""
    outside = {}
    for r, nid in blocks:
        if nid in S:
            continue
        outside.setdefault(byid[nid].get("class_name"), []).append(((r[0] + r[2]) / 2.0, (r[1] + r[3]) / 2.0))
    for v in S:
        n = byid[v]
        if n.get("type") == "connector" or not n.get("bbox"):
            continue
        r = _rect(n)
        cx, cy = (r[0] + r[2]) / 2.0, (r[1] + r[3]) / 2.0
        for ox, oy in outside.get(n.get("class_name"), ()):
            if abs(ox - cx) <= PATTERN_TOL or abs(oy - cy) <= PATTERN_TOL:
                return True
    return False


def plan(g, W, H, M):
    """Переносы веток по раскладке g (координаты листа). -> ([(узлы, (dx, dy))], stats)."""
    byid = {n.get("id"): n for n in g.get("nodes") or []}
    cands = branches(g)
    if not cands:
        return [], {"branches": 0}
    blocks = [(_rect(n), n.get("id")) for n in g.get("nodes") or []
              if n.get("type") != "connector" and n.get("bbox")]
    moves = []
    placed = []
    used = set()
    st = {"branches": len(cands), "zones": []}
    for _k in range(MAX_MOVES):
        occ = occupancy(g, W, H, M)
        for r in placed:
            occ[max(int((r[1] - M) // CELL), 0):int((r[3] - M) // CELL) + 1,
                max(int((r[0] - M) // CELL), 0):int((r[2] - M) // CELL) + 1] = True
        area, where = largest_empty(~occ)
        if not where:
            break
        j0, i0, j1, i1 = where
        Z = (M + i0 * CELL, M + j0 * CELL, M + (i1 + 1) * CELL, M + (j1 + 1) * CELL)
        if Z[2] - Z[0] < ZONE_MIN[0] or Z[3] - Z[1] < ZONE_MIN[1]:
            break
        st["zones"].append([round(v) for v in Z])
        best = None
        for S, att, beid in cands:
            if S & used:
                continue
            rs = [_rect(byid[v]) for v in S]
            bx0, by0 = min(r[0] for r in rs), min(r[1] for r in rs)
            bx1, by1 = max(r[2] for r in rs), max(r[3] for r in rs)
            w, h = bx1 - bx0, by1 - by0
            if w + 2 * FIT_PAD > Z[2] - Z[0] or h + 2 * FIT_PAD > Z[3] - Z[1]:
                continue
            # чужая рамка внутри рамки ветки (контейнер, наложение) — ветку не трогаем
            if any(nid not in S and r[0] < bx1 and r[2] > bx0 and r[1] < by1 and r[3] > by0
                   for r, nid in blocks):
                continue
            # ветка — звено узора (однотипный блок вне ветки на той же вертикали/горизонтали: ряды
            # одинаковых линий, гребёнки стопок) — перенос ломал бы узор (c78e1f02, 70701271)
            if _in_pattern(S, byid, blocks):
                continue
            ar = _rect(byid[att])
            ax, ay = (ar[0] + ar[2]) / 2.0, (ar[1] + ar[3]) / 2.0
            cx = min(max(ax, Z[0] + FIT_PAD + w / 2.0), Z[2] - FIT_PAD - w / 2.0)
            cy = min(max(ay, Z[1] + FIT_PAD + h / 2.0), Z[3] - FIT_PAD - h / 2.0)
            dx_, dy_ = cx - (bx0 + bx1) / 2.0, cy - (by0 + by1) / 2.0
            # ветка не переезжает через своё крепление (vc3: стопка над развилкой, перенесённая под неё,
            # разворачивала мост и шла трубами сквозь развилку — слитые линии): по каждой оси ветка, стоявшая
            # целиком по одну сторону центра крепления, остаётся по эту сторону
            flip = False
            for lo0, hi0, d_, c_ in ((bx0, bx1, dx_, ax), (by0, by1, dy_, ay)):
                if hi0 <= c_ and hi0 + d_ > c_ or lo0 >= c_ and lo0 + d_ < c_:
                    flip = True
            if flip:
                continue
            d = max(abs(ax - cx) - w / 2.0, 0.0) + max(abs(ay - cy) - h / 2.0, 0.0)
            if d > MAX_DIST or math.hypot(dx_, dy_) > MAX_SHIFT:
                continue
            key = (w * h, -d, sorted(S)[0])
            if best is None or key > best[0]:
                best = (key, S, (dx_, dy_), (cx - w / 2.0, cy - h / 2.0, cx + w / 2.0, cy + h / 2.0))
        if best is None:
            break
        _key, S, v, r = best
        moves.append((S, v))
        placed.append(r)
        used |= S
    st["moves"] = [[len(S), round(v[0]), round(v[1])] for S, v in moves]
    return moves, st


def apply_moves(g, moves, kx, ky):
    """Сдвинуть ветки во ВХОДЕ свёртки (координаты оригинала): вектор листа / растяжение. Узлы (центроид, рамка,
    контур), концы рёбер у узлов ветки и рамки детекции (graph.detected_bbox — копия, вызывающий
    восстанавливает исходную)."""
    from modules.graph.core.graph_access import move_node
    det = ((g.get("graph") or {}).get("detected_bbox")) or {}
    sh = {}
    for S, (dx, dy) in moves:
        for v in S:
            sh[v] = (dx / max(kx, 1e-6), dy / max(ky, 1e-6))
    for n in g.get("nodes") or []:
        d = sh.get(n.get("id"))
        if d is None:
            continue
        move_node(n, d[0], d[1])
        b = det.get(n.get("id"))
        if b and len(b) == 4:
            det[n.get("id")] = [b[0] + d[0], b[1] + d[1], b[2] + d[0], b[3] + d[1]]
    for e in g.get("links") or []:
        for key, nid in (("source_point", e.get("source")), ("target_point", e.get("target"))):
            d = sh.get(nid)
            p = e.get(key)
            if d is not None and p:
                e[key] = [float(p[0]) + d[1], float(p[1]) + d[0]]
    return len(sh)


def empty_area(g, W, H, M):
    """Доля поля под крупнейшим пустым прямоугольником (мера приёмки переноса)."""
    occ = occupancy(g, W, H, M)
    area, _w = largest_empty(~occ)
    return area / float(occ.size or 1)
