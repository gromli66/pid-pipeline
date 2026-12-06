"""Эталон до п. 44 плана работ: дословные копии функций с базы 06e1e74 (road/waist-seat).

Только для тестов эквивалентности tests/test_skeleton_speed_equiv.py: новая быстрая версия
обязана давать побайтно тот же результат. Не править — это эталон.
"""
import time
from collections import deque

import cv2
import numpy as np
from skimage.morphology import skeletonize


def trace_from_endpoint(skeleton_binary, endpoint, max_length):
    """Трассировка от endpoint"""
    h, w = skeleton_binary.shape
    visited = np.zeros_like(skeleton_binary, dtype=bool)

    path = [tuple(endpoint)]
    visited[endpoint[0], endpoint[1]] = True

    current = tuple(endpoint)

    for step in range(max_length):
        neighbors = []
        for dy in [-1, 0, 1]:
            for dx in [-1, 0, 1]:
                if dy == 0 and dx == 0:
                    continue

                ny, nx = current[0] + dy, current[1] + dx

                if not (0 <= ny < h and 0 <= nx < w):
                    continue

                if skeleton_binary[ny, nx] > 0 and not visited[ny, nx]:
                    neighbors.append((ny, nx))

        if len(neighbors) == 0:
            return path, True

        if len(neighbors) > 1:
            return path, True

        current = neighbors[0]
        path.append(current)
        visited[current[0], current[1]] = True

    return path, False


def bfs_connect_endpoints(remaining_endpoints, remaining_ep_indices, skeleton_final, nodes_mask,
                          original_gray, protection_mask, endpoint_to_component, all_endpoints,
                          connected_eps, labels, config, verbose=True):
    """
    ЭТАП 5: BFS поиск соединений для оставшихся endpoints

    BFS по реальной трубе с приоритетом целей: node > endpoint > skeleton
    Допускается до BFS_MASK_TOLERANCE пикселей по защитной маске (суммарно за путь)
    Присоединение только к ЧУЖОЙ компоненте скелета

    Args:
        remaining_endpoints: список оставшихся endpoints [(y,x), ...]
        remaining_ep_indices: индексы оставшихся endpoints
        skeleton_final: финальный скелет
        nodes_mask: маска узлов
        original_gray: оригинальное изображение
        protection_mask: защитная маска
        endpoint_to_component: маппинг endpoint → component_id
        all_endpoints: все endpoints
        connected_eps: set уже соединённых endpoints
        labels: метки связных компонент
        config: конфигурация

    Returns:
        bfs_connections_mask: маска BFS соединений
        bfs_info: информация о соединениях
        newly_connected: set новых соединённых endpoints
        all_bfs_paths: все пути для визуализации
    """
    BFS_MAX_DEPTH = config.get('bfs_max_depth', 1000)
    BFS_MASK_TOLERANCE = config.get('bfs_mask_tolerance', 5)

    if verbose:
        print(f"\n🔎 ЭТАП 5 - BFS поиск соединений:")
        print(f"   Оставшихся endpoints: {len(remaining_endpoints)}")
        print(f"   Допуск по маске: {BFS_MASK_TOLERANCE}px")

    if len(remaining_endpoints) == 0:
        if verbose:
            print("   Нет оставшихся endpoints для BFS")
        return np.zeros(skeleton_final.shape, dtype=np.uint8), [], set(), []

    h, w = skeleton_final.shape

    skeleton_binary = (skeleton_final > 127).astype(np.uint8)
    nodes_binary = (nodes_mask > 127).astype(np.uint8)
    pipe_mask = (original_gray < 128).astype(np.uint8)
    protection_binary = (protection_mask > 127).astype(np.uint8)

    # Контур узлов
    contours, _ = cv2.findContours(nodes_binary, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    node_contour = np.zeros_like(nodes_binary)
    cv2.drawContours(node_contour, contours, -1, 1, thickness=1)

    # Контур background-узлов — к ним НЕ продлевать
    bg_mask = config.get('background_node_mask')
    background_contour = np.zeros_like(nodes_binary)
    if bg_mask is not None:
        bg_binary = (bg_mask > 127).astype(np.uint8)
        bg_contours, _ = cv2.findContours(bg_binary, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
        cv2.drawContours(background_contour, bg_contours, -1, 1, thickness=1)
    endpoint_mask = np.zeros((h, w), dtype=np.int32)
    for ep_idx, ep in enumerate(all_endpoints):
        y, x = ep[0], ep[1]
        endpoint_mask[y, x] = ep_idx + 1

    # 4-связность
    directions = [(-1, 0), (1, 0), (0, -1), (0, 1)]

    bfs_connections_mask = np.zeros(skeleton_final.shape, dtype=np.uint8)
    bfs_info = []
    newly_connected = set()
    all_bfs_paths = []

    debug_stats = {
        'total_bfs': 0,
        'found_node': 0,
        'found_endpoint': 0,
        'found_skeleton': 0,
        'no_path': 0
    }

    t_start = time.time()

    for i, (ep, ep_idx) in enumerate(zip(remaining_endpoints, remaining_ep_indices)):
        if ep_idx in newly_connected:
            continue

        if i % 20 == 0:
            print(f"      BFS {i}/{len(remaining_endpoints)}...", end='\r')

        debug_stats['total_bfs'] += 1

        start_y, start_x = ep[0], ep[1]
        start_component = endpoint_to_component[ep_idx]

        # BFS с подсчётом пикселей по маске
        # visited хранит минимальное количество mask_count для достижения точки
        visited = {}  # (y, x) → min_mask_count
        parent = {}  # (y, x) → (parent_y, parent_x)

        queue = deque()
        # (y, x, depth, mask_count)
        start_mask = 1 if protection_binary[start_y, start_x] > 0 else 0
        queue.append((start_y, start_x, 0, start_mask))
        visited[(start_y, start_x)] = start_mask
        parent[(start_y, start_x)] = None

        found_target = None
        found_type = None
        found_data = None

        while queue:
            cy, cx, depth, mask_count = queue.popleft()

            if depth >= BFS_MAX_DEPTH:
                continue

            # Пропускаем если уже нашли лучший путь к этой точке
            if (cy, cx) in visited and visited[(cy, cx)] < mask_count:
                continue

            for dy, dx in directions:
                ny, nx = cy + dy, cx + dx

                # Границы
                if not (0 <= ny < h and 0 <= nx < w):
                    continue

                # Должны быть на трубе
                if pipe_mask[ny, nx] == 0:
                    continue

                # Считаем mask_count для нового пикселя
                new_mask_count = mask_count
                if protection_binary[ny, nx] > 0:
                    new_mask_count += 1
                    # Превысили лимит
                    if new_mask_count > BFS_MASK_TOLERANCE:
                        continue

                # Проверяем посещение с учётом mask_count
                if (ny, nx) in visited and visited[(ny, nx)] <= new_mask_count:
                    continue

                visited[(ny, nx)] = new_mask_count
                parent[(ny, nx)] = (cy, cx)

                # ========================================
                # ПРОВЕРКА ЦЕЛЕЙ С ПРИОРИТЕТОМ
                # Присоединение только к ЧУЖОЙ компоненте
                # ========================================

                # 1. Node contour (высший приоритет)
                if node_contour[ny, nx] > 0:
                    # Пропустить background-узлы
                    if background_contour[ny, nx] > 0:
                        continue
                    found_target = (ny, nx)
                    found_type = 'node_contour'
                    break

                # 2. Endpoint другой компоненты
                ep_at = endpoint_mask[ny, nx]
                if ep_at > 0:
                    target_ep_idx = ep_at - 1
                    if target_ep_idx != ep_idx:
                        target_component = endpoint_to_component.get(target_ep_idx, -1)
                        if target_component != start_component and target_ep_idx not in connected_eps and target_ep_idx not in newly_connected:
                            found_target = (ny, nx)
                            found_type = 'endpoint'
                            found_data = target_ep_idx
                            break

                # 3. Скелет ДРУГОЙ компоненты (только чужой!)
                if skeleton_binary[ny, nx] > 0:
                    pixel_component = labels[ny, nx]
                    if pixel_component != start_component and pixel_component > 0:
                        found_target = (ny, nx)
                        found_type = 'other_skeleton'
                        found_data = pixel_component
                        break

                queue.append((ny, nx, depth + 1, new_mask_count))

            if found_target:
                break

        # Восстановить путь
        if found_target:
            path = []
            current = found_target
            while current is not None:
                path.append(current)
                current = parent.get(current)
            path.reverse()

            # Нарисовать путь
            for p in path:
                bfs_connections_mask[p[0], p[1]] = 255

            all_bfs_paths.append({
                'points': path,
                'type': found_type,
                'ep_idx': ep_idx
            })

            bfs_info.append({
                'endpoint': ep_idx,
                'target': found_type,
                'path_length': len(path),
                'target_data': found_data
            })

            newly_connected.add(ep_idx)

            if found_type == 'node_contour':
                debug_stats['found_node'] += 1
            elif found_type == 'endpoint':
                debug_stats['found_endpoint'] += 1
                newly_connected.add(found_data)  # Оба endpoints
            elif found_type == 'other_skeleton':
                debug_stats['found_skeleton'] += 1
        else:
            debug_stats['no_path'] += 1
            all_bfs_paths.append({
                'points': [],
                'type': 'no_path',
                'ep_idx': ep_idx
            })

    if verbose:
        print()

    elapsed = time.time() - t_start

    if verbose:
        print(f"\n   ⏱️  Время BFS: {elapsed:.1f}s")
        print(f"   ✓ Соединений построено: {len(bfs_info)}")
        print(f"   Endpoints соединено: {len(newly_connected)}")

    total = debug_stats['total_bfs']
    if verbose and total > 0:
        print(f"\n🔍 DEBUG - Статистика BFS:")
        print(f"   Всего BFS запущено: {total}")
        print(f"   Результаты:")
        print(
            f"      ✅ Нашли контур узла: {debug_stats['found_node']} ({debug_stats['found_node'] / total * 100:.1f}%)")
        print(
            f"      ✅ Нашли endpoint: {debug_stats['found_endpoint']} ({debug_stats['found_endpoint'] / total * 100:.1f}%)")
        print(
            f"      ✅ Нашли скелет другой компоненты: {debug_stats['found_skeleton']} ({debug_stats['found_skeleton'] / total * 100:.1f}%)")
        print(f"      ❌ Путь не найден: {debug_stats['no_path']} ({debug_stats['no_path'] / total * 100:.1f}%)")

    return bfs_connections_mask, bfs_info, newly_connected, all_bfs_paths


def _adaptive_dilate(skeleton_binary, thickness_map, min_thickness=2):
    """
    Адаптивное утолщение: группирует пиксели скелета по толщине,
    делает dilate для каждой группы. Значительно быстрее поточечной отрисовки.

    Args:
        skeleton_binary: бинарный скелет (uint8, 0/1)
        thickness_map: карта диаметров (float32)
        min_thickness: минимальный диаметр

    Returns:
        mask: бинарная маска (uint8, 0/1)
        stats: dict
    """
    h, w = skeleton_binary.shape
    mask = np.zeros((h, w), dtype=np.uint8)

    skel_ys, skel_xs = np.where(skeleton_binary > 0)
    if len(skel_ys) == 0:
        return mask, {'method': 'adaptive', 'groups': 0}

    # Квантизация толщин до целых
    diameters = thickness_map[skel_ys, skel_xs]
    diameters_int = np.clip(np.round(diameters).astype(int), min_thickness, None)
    # Нечётные диаметры для симметричного ядра
    diameters_int = diameters_int | 1  # make odd

    unique_diams = np.unique(diameters_int)

    for d in unique_diams:
        # Маска пикселей скелета с этим диаметром
        group_mask = (diameters_int == d)
        group_skel = np.zeros((h, w), dtype=np.uint8)
        group_skel[skel_ys[group_mask], skel_xs[group_mask]] = 1

        # Dilate этой группы
        kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (d, d))
        dilated = cv2.dilate(group_skel, kernel)
        mask = np.maximum(mask, dilated)

    stats = {
        'method': 'adaptive',
        'groups': len(unique_diams),
        'thickness_range': (int(unique_diams.min()), int(unique_diams.max())),
        'thickness_median': int(np.median(diameters_int)),
    }

    return mask, stats


def refine_pipe_mask(pipe_mask_bin, image_bgr, node_mask_bin=None,
                     min_thickness=2, max_thickness=30):
    """
    Коррекция маски труб: skeleton → adaptive dilate по реальной толщине
    из оригинального изображения.

    Args:
        pipe_mask_bin: бинарная маска труб (uint8, 0/1)
        image_bgr: оригинальное изображение (BGR, uint8)
        node_mask_bin: маска узлов (uint8, 0/1), вычитается из результата.
                       None — не вычитать.
        min_thickness: минимальный диаметр трубы (px)
        max_thickness: максимальный диаметр трубы (px)

    Returns:
        (refined_mask, stats):
            refined_mask: uint8, 0/255
            stats: dict с метриками
    """
    t0 = time.time()
    H, W = pipe_mask_bin.shape

    # ── 1. Скелетизация ──
    skel = skeletonize(pipe_mask_bin > 0).astype(np.uint8)
    skel_ys, skel_xs = np.where(skel > 0)
    if len(skel_ys) == 0:
        print("Empty skeleton — returning zero mask")
        return np.zeros((H, W), dtype=np.uint8), {"time": 0, "skeleton_px": 0}

    # ── 2. Бинаризация оригинала → DT → карта толщин ──
    gray = np.min(image_bgr, axis=2)
    binary = cv2.adaptiveThreshold(
        gray, 255, cv2.ADAPTIVE_THRESH_GAUSSIAN_C,
        cv2.THRESH_BINARY, 51, 10)
    # binary: 255 = фон, 0 = линии
    lines = (binary == 0).astype(np.uint8)
    dt = cv2.distanceTransform(lines, cv2.DIST_L2, cv2.DIST_MASK_PRECISE)
    # dt[y,x] = расстояние от линии до фона = half-width
    thickness_map = np.clip(dt * 2, 0, max_thickness).astype(np.float32)

    # ── 3. Propagate толщину на extension-участки ──
    skel_thick = thickness_map[skel_ys, skel_xs]
    covered = skel_thick > 0
    fallback = float(np.median(skel_thick[covered])) if np.any(covered) else 6.0

    if not np.all(covered) and np.any(covered):
        from scipy.spatial import cKDTree
        covered_pts = np.column_stack((skel_ys[covered], skel_xs[covered]))
        uncovered_idx = np.where(~covered)[0]
        uncovered_pts = np.column_stack(
            (skel_ys[uncovered_idx], skel_xs[uncovered_idx]))
        tree = cKDTree(covered_pts)
        _, nearest = tree.query(uncovered_pts)
        for i, idx in enumerate(uncovered_idx):
            thickness_map[skel_ys[idx], skel_xs[idx]] = \
                skel_thick[covered][nearest[i]]
    elif not np.any(covered):
        thickness_map[skel_ys, skel_xs] = fallback

    # ── 4. Adaptive dilate ──
    mask = np.zeros((H, W), dtype=np.uint8)
    diameters = thickness_map[skel_ys, skel_xs]
    diameters_int = np.clip(
        np.round(diameters).astype(int), min_thickness, max_thickness)
    diameters_int = diameters_int | 1  # нечётные для симметричного ядра

    for d in np.unique(diameters_int):
        group = (diameters_int == d)
        group_skel = np.zeros((H, W), dtype=np.uint8)
        group_skel[skel_ys[group], skel_xs[group]] = 1
        kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (d, d))
        mask = np.maximum(mask, cv2.dilate(group_skel, kernel))

    # ── 5. Clip к реальным линиям + исходной маске ──
    clip_expand = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (3, 3))
    lines_expanded = cv2.dilate(lines, clip_expand)
    clip_zone = np.maximum(lines_expanded, pipe_mask_bin)
    before_clip = int(np.sum(mask))
    mask = mask & clip_zone
    after_clip = int(np.sum(mask))

    # ── 6. Вычитаем node_mask ──
    if node_mask_bin is not None:
        mask[node_mask_bin > 0] = 0

    # Closing для сглаживания
    kern = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (3, 3))
    mask = cv2.morphologyEx(mask, cv2.MORPH_CLOSE, kern)

    elapsed = time.time() - t0
    stats = {
        "time": round(elapsed, 2),
        "skeleton_px": len(skel_ys),
        "original_px": int(np.sum(pipe_mask_bin)),
        "refined_px": int(np.sum(mask)),
        "clipped_px": before_clip - after_clip,
        "median_thickness": round(float(np.median(diameters)), 1),
        "thickness_groups": len(np.unique(diameters_int)),
    }

    return mask * 255, stats
