# -*- coding: utf-8 -*-
"""fold_vlsi_route — детерминированный ортогональный роутер свёртки
fold_vlsi_compact: A* по сетке Ханана (координаты граней препятствий с
клиренсом, концов и стабов) с ценой «длина + штраф за излом». Препятствия —
рамки блоков, раздутые на клиренс; свои концевые блоки — без раздутия
(внутрь не заходить). Выход из грани и вход в грань — прямо, стабом. Порядок
обхода и разрывы ничьих фиксированы — один вход даёт один маршрут при любом
PYTHONHASHSEED (libavoid этого не гарантирует: замер стенда — два прогона
одного входа расходятся на 2 рёбрах из 758).
"""
from __future__ import annotations

import bisect
import heapq

BEND = 30.0          # px: цена излома
STUB = 8.0           # px: отход от грани прямо
DIRS = ((1, 0), (-1, 0), (0, 1), (0, -1))
ALONG_D = 6.0        # px (vc3): ход параллельно готовой трубе ближе — на экране слитые/почти слитые линии
ALONG_W = 3.0        # цена за px такого хода (излом стоит BEND = 30 px длины: 10 px вдоль ≈ излом)
MAX_POPS = 60000     # vc4: раскрытий A* не больше — поиск без пути в плотном окне раскрывал всю сетку (до 240 тыс.,
                     # 6 с на вызов, app-470a-31 25 с роутера); удачные поиски корпуса — до 41 тыс., кроме
                     # обходов в 9 изломов (150 тыс.), которые всё равно отбрасывает проверка обхода


def _near(segs, c, lo_w, hi_w):
    """Отрезки (c2, lo, hi) готовых труб на линии ближе ALONG_D к c, пересекающие [lo_w, hi_w]."""
    return [(lo, hi) for c2, lo, hi in segs if abs(c2 - c) < ALONG_D and hi > lo_w and lo < hi_w]


def _q(v):
    return round(float(v), 6)


def _inside(pt, box):
    return box[0] < pt[0] < box[2] and box[1] < pt[1] < box[3]


def route(sp, tp, ds, dt_in, obstacles, own, window, max_cells=200000, stub=STUB, pipes=None, max_pops=None):
    """sp, tp — (x, y) концов; ds — направление выхода из sp (или None),
    dt_in — направление движения при входе в tp (или None); obstacles —
    [(x1, y1, x2, y2)] раздутые чужие рамки; own — свои рамки (не входить);
    window — (x1, y1, x2, y2) поле поиска; pipes — (горизонтальные, вертикальные)
    отрезки готовых труб [(c, lo, hi)] (vc3: ход вдоль них ближе ALONG_D дорог,
    сетка получает линии в стороне от них). -> [точки изломов] (без концов)
    или None. max_pops — потолок раскрытий (None — MAX_POPS): не нашёл за потолок — None."""
    # координаты сетки — с округлением: почти равные (1e-13) не дают лишних рядов
    q = _q
    sp, tp = (q(sp[0]), q(sp[1])), (q(tp[0]), q(tp[1]))
    s1 = (q(sp[0] + ds[0] * stub), q(sp[1] + ds[1] * stub)) if ds else sp
    t1 = (q(tp[0] - dt_in[0] * stub), q(tp[1] - dt_in[1] * stub)) if dt_in else tp
    wx1, wy1, wx2, wy2 = (q(v) for v in window)
    wx1, wx2 = min(wx1, s1[0], t1[0]), max(wx2, s1[0], t1[0])
    wy1, wy2 = min(wy1, s1[1], t1[1]), max(wy2, s1[1], t1[1])
    obs = [tuple(q(v) for v in o) for o in obstacles
           if o[2] > wx1 and o[0] < wx2 and o[3] > wy1 and o[1] < wy2]
    obs += [tuple(q(v) for v in o) for o in own
            if o[2] > wx1 and o[0] < wx2 and o[3] > wy1 and o[1] < wy2]
    # стаб не должен уходить внутрь препятствия
    for o in obs:
        if _inside(s1, o) or _inside(t1, o):
            return None
    xs = {s1[0], t1[0], wx1, wx2}
    ys = {s1[1], t1[1], wy1, wy2}
    for x1, y1, x2, y2 in obs:
        for v in (x1, x2):
            if wx1 <= v <= wx2:
                xs.add(v)
        for v in (y1, y2):
            if wy1 <= v <= wy2:
                ys.add(v)
    hp = vp = ()
    if pipes:
        hp = [(c, lo, hi) for c, lo, hi in pipes[0] if wy1 - ALONG_D <= c <= wy2 + ALONG_D and hi > wx1 and lo < wx2]
        vp = [(c, lo, hi) for c, lo, hi in pipes[1] if wx1 - ALONG_D <= c <= wx2 + ALONG_D and hi > wy1 and lo < wy2]
        # линии сетки в стороне от готовых труб: обойти параллель, а не лечь на неё
        for c, _lo, _hi in hp:
            for d in (-ALONG_D - 2.0, ALONG_D + 2.0):
                if wy1 <= c + d <= wy2:
                    ys.add(q(c + d))
        for c, _lo, _hi in vp:
            for d in (-ALONG_D - 2.0, ALONG_D + 2.0):
                if wx1 <= c + d <= wx2:
                    xs.add(q(c + d))
    xs = sorted(xs)
    ys = sorted(ys)
    nx, ny = len(xs), len(ys)
    if nx * ny > max_cells:
        return None
    bh = [bytearray(ny) for _ in range(nx)]
    bv = [bytearray(ny) for _ in range(nx)]
    for x1, y1, x2, y2 in obs:
        i0 = bisect.bisect_left(xs, x1)
        i1 = bisect.bisect_right(xs, x2)
        j0 = bisect.bisect_left(ys, y1)
        j1 = bisect.bisect_right(ys, y2)
        for i in range(max(i0 - 1, 0), min(i1, nx - 1)):
            if xs[i + 1] <= x1 or xs[i] >= x2:
                continue
            row = bh[i]
            for j in range(j0, j1):
                if y1 < ys[j] < y2:
                    row[j] = 1
        for i in range(i0, i1):
            if not (x1 < xs[i] < x2):
                continue
            col = bv[i]
            for j in range(max(j0 - 1, 0), min(j1, ny - 1)):
                if ys[j + 1] <= y1 or ys[j] >= y2:
                    continue
                col[j] = 1
    rowp = [_near(hp, y, wx1, wx2) for y in ys] if hp else None
    colp = [_near(vp, x, wy1, wy2) for x in xs] if vp else None

    def along(i, j, ni, nj):
        """Длина хода (i,j)->(ni,nj) вдоль готовых труб ближе ALONG_D."""
        if ni != i:
            if not rowp or not rowp[j]:
                return 0.0
            a, b = (xs[i], xs[ni]) if xs[i] < xs[ni] else (xs[ni], xs[i])
            return sum(max(0.0, min(b, hi) - max(a, lo)) for lo, hi in rowp[j])
        if not colp or not colp[i]:
            return 0.0
        a, b = (ys[j], ys[nj]) if ys[j] < ys[nj] else (ys[nj], ys[j])
        return sum(max(0.0, min(b, hi) - max(a, lo)) for lo, hi in colp[i])

    si, sj = bisect.bisect_left(xs, s1[0]), bisect.bisect_left(ys, s1[1])
    ti, tj = bisect.bisect_left(xs, t1[0]), bisect.bisect_left(ys, t1[1])
    tx, ty = t1

    def h(i, j):
        return abs(xs[i] - tx) + abs(ys[j] - ty)

    heap = []
    best = {}
    for d in ([ds] if ds else list(DIRS)):
        st = (si, sj, d)
        best[st] = 0.0
        heapq.heappush(heap, (h(si, sj), 0.0, si, sj, d, None))
    came = {}
    goal = None
    pops = 0
    cap = MAX_POPS if max_pops is None else max_pops
    while heap:
        pops += 1
        if cap and pops > cap:
            return None
        f, g, i, j, d, prev = heapq.heappop(heap)
        st = (i, j, d)
        if st in came:
            continue
        came[st] = prev
        if i == ti and j == tj:
            if dt_in is None or d == dt_in:
                goal = st
                break
            if d[0] == -dt_in[0] and d[1] == -dt_in[1]:
                continue                 # разворот на месте — не вход
            # излом на t1: поворот в направление входа
            fin = (i, j, dt_in)
            ng = g + BEND
            if ng + 1e-9 < best.get(fin, 1e18):
                best[fin] = ng
                heapq.heappush(heap, (ng, ng, i, j, dt_in, st))
            continue
        for nd in DIRS:
            if nd[0] == -d[0] and nd[1] == -d[1]:
                continue                 # без разворота на месте
            ni, nj = i + nd[0], j + nd[1]
            if not (0 <= ni < nx and 0 <= nj < ny):
                continue
            if nd[0]:
                if bh[min(i, ni)][j]:
                    continue
                step = abs(xs[ni] - xs[i])
            else:
                if bv[i][min(j, nj)]:
                    continue
                step = abs(ys[nj] - ys[j])
            ng = g + step + (BEND if nd != d else 0.0) + ALONG_W * along(i, j, ni, nj)
            nst = (ni, nj, nd)
            if ng + 1e-9 < best.get(nst, 1e18):
                best[nst] = ng
                heapq.heappush(heap, (ng + h(ni, nj), ng, ni, nj, nd, st))
    if goal is None:
        return None
    pts = []
    st = goal
    while st is not None:
        p = (xs[st[0]], ys[st[1]])
        if not pts or pts[-1] != p:
            pts.append(p)
        st = came[st]
    pts.reverse()
    raw = [sp] + pts + [tp]
    pts = []
    for p in raw:
        if not pts or pts[-1] != p:
            pts.append(p)
    out = []
    for k in range(1, len(pts) - 1):
        a, b, c = pts[k - 1], pts[k], pts[k + 1]
        if (a[0] == b[0] == c[0]) or (a[1] == b[1] == c[1]):
            continue
        out.append(b)
    # путь обязан быть ортогональным: соседние точки делят x или y
    chain = [sp] + out + [tp]
    if any(a[0] != b[0] and a[1] != b[1] for a, b in zip(chain, chain[1:])):
        return None
    return out
