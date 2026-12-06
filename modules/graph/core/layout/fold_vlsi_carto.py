# -*- coding: utf-8 -*-
"""fold_vlsi_carto — плотностная деформация листа (картограмма) для свёртки fold_vlsi_compact.

Решение Максима 05.10 (а): пустые зоны листа заполняются НЕРАВНОМЕРНОЙ деформацией — тесное
раздувается, пустое сжимается («подтянуть рисунок адаптивно»). Цели раскладки (растянутый на лист
оригинал) переносятся потоком, выравнивающим плотность (fast flow-based cartogram, Gastner — Seguy —
More, PNAS 2018):

* плотность rho0 — площадь рамок блоков (с полем HALO) и коннекторов на растянутом оригинале, по клеткам
  сетки поля листа, размытая (SIGMA), плюс фон BG — доля средней плотности занятых клеток (пустое
  сжимается, но не схлопывается в ноль);
* rho(r, t) = (1 - t)·rho0(r) + t·rho_bar; поток J = -grad(phi), lap(phi) = rho_bar - rho0 с отражающими
  краями (DCT-II, собственные числа 5-точечного лапласиана — решение точное для конечных разностей);
* точка движется со скоростью v = J / rho(r, t), t от 0 до 1 (средняя точка, шаг не больше полклетки).

В пределе t = 1 плотность рамок ровная по листу. Отображение непрерывно: соседи остаются соседями,
порядок и выравнивание держит LP свёртки (цели — только мягкое притяжение). Всё детерминировано:
numpy, без случайности и отсечек по времени.
"""
from __future__ import annotations

import math

import numpy as np
from scipy.fft import dctn, idctn
from scipy.ndimage import gaussian_filter, map_coordinates

CELL = 16.0          # px: клетка сетки поля
SIGMA = 2.0          # клеток: размытие плотности
HALO = 6.0           # px: поле вокруг рамки (полпола зазора «не тесно»)
CONN = 8.0           # px: сторона квадрата коннектора в плотности
BG = 0.25            # фон: доля средней плотности занятых клеток
STEPS = 160          # шагов интегрирования потока по t
MAX_STEP = 0.5       # клетки: шаг точки за итерацию не больше


def _cover(rects, x0, y0, nx, ny, cx, cy):
    """Доля клетки (шаг cx × cy) под прямоугольниками (x1, y1, x2, y2)."""
    cov = np.zeros((ny, nx))
    for l, t, r, b in rects:
        i0 = max(int(math.floor((l - x0) / cx)), 0)
        i1 = min(int(math.floor((r - x0) / cx)), nx - 1)
        j0 = max(int(math.floor((t - y0) / cy)), 0)
        j1 = min(int(math.floor((b - y0) / cy)), ny - 1)
        for j in range(j0, j1 + 1):
            ya = y0 + j * cy
            oy = min(b, ya + cy) - max(t, ya)
            if oy <= 0:
                continue
            for i in range(i0, i1 + 1):
                xa = x0 + i * cx
                ox = min(r, xa + cx) - max(l, xa)
                if ox > 0:
                    cov[j, i] += ox * oy
    return cov / (cx * cy)


def warp(pts, rects, field, cell=CELL, sigma=SIGMA, bg=BG, steps=STEPS, alpha=1.0):
    """pts — [(x, y)] точки (цели центроидов); rects — [(x1, y1, x2, y2)] занятые площади (рамки с полем,
    коннекторы); field — (x0, y0, x1, y1) поле листа. -> ([(x, y)] перенесённые точки, stats)."""
    x0, y0, x1, y1 = field
    nx = max(int(round((x1 - x0) / cell)), 4)
    ny = max(int(round((y1 - y0) / cell)), 4)
    cx, cy = (x1 - x0) / nx, (y1 - y0) / ny            # фактический шаг клетки по осям
    cov = _cover(rects, x0, y0, nx, ny, cx, cy)
    rho = gaussian_filter(cov, sigma, mode="reflect")
    occ = rho > 1e-3
    if not occ.any() or len(pts) < 2:
        return list(pts), {"carto": "пусто"}
    mean_occ = float(rho[occ].mean())
    rho0 = rho + bg * mean_occ
    rbar = float(rho0.mean())
    # lap(phi) = rbar - rho0, края отражающие: DCT-II диагонализует 5-точечный лапласиан
    R = rho0 - rbar
    Rk = dctn(R, type=2, norm="ortho")
    lx = (2.0 * np.cos(np.pi * np.arange(nx) / nx) - 2.0) / (cx * cx)
    ly = (2.0 * np.cos(np.pi * np.arange(ny) / ny) - 2.0) / (cy * cy)
    lam = ly[:, None] + lx[None, :]
    lam[0, 0] = 1.0
    pk = -Rk / lam
    pk[0, 0] = 0.0
    phi = idctn(pk, type=2, norm="ortho")
    gy, gx = np.gradient(phi, cy, cx)
    # поток через край — ноль: нормальная составляющая на крайних клетках вполовину (грань — полклетки дальше)
    gx[:, 0] *= 0.5
    gx[:, -1] *= 0.5
    gy[0, :] *= 0.5
    gy[-1, :] *= 0.5
    P = np.array(pts, dtype=float).reshape(-1, 2)
    P[:, 0] -= x0
    P[:, 1] -= y0
    W_, H_ = x1 - x0, y1 - y0

    def clamp(Q):
        Q[:, 0] = np.clip(Q[:, 0], 0.0, W_)
        Q[:, 1] = np.clip(Q[:, 1], 0.0, H_)
        return Q

    def vel(Q, t):
        u = Q[:, 0] / cx - 0.5
        v = Q[:, 1] / cy - 0.5
        coords = np.vstack([v, u])
        fx = map_coordinates(gx, coords, order=1, mode="nearest")
        fy = map_coordinates(gy, coords, order=1, mode="nearest")
        r0 = map_coordinates(rho0, coords, order=1, mode="nearest")
        den = (1.0 - t) * r0 + t * rbar
        return np.stack([-fx / den, -fy / den], axis=1)

    P = clamp(P)
    start = P.copy()
    dt = 1.0 / steps
    lim = MAX_STEP * min(cx, cy)
    capped = 0
    for k in range(steps):
        t = k * dt
        v1 = vel(P, t)
        Pm = clamp(P + 0.5 * dt * v1)
        v2 = vel(Pm, t + 0.5 * dt)
        st = dt * v2
        n = np.hypot(st[:, 0], st[:, 1])
        over = n > lim
        if over.any():
            capped += int(over.sum())
            st[over] *= (lim / n[over])[:, None]
        P = clamp(P + st)
    if alpha != 1.0:
        P = start + alpha * (P - start)
    d = np.hypot(P[:, 0] - start[:, 0], P[:, 1] - start[:, 1])
    out = [(float(p[0] + x0), float(p[1] + y0)) for p in P]
    return out, {"grid": [nx, ny], "rho_occ": round(mean_occ, 4), "rho_bar": round(rbar, 4),
                 "occ": round(float(occ.mean()), 3), "move_med": round(float(np.median(d)), 1),
                 "move_max": round(float(d.max()), 1), "capped": capped}
