# -*- coding: utf-8 -*-
"""П. 47 плана работ: ускорение FXML без смены результата.

* compute_bridge_cuts — пары рёбер с непересекающимися рамками полилиний
  пропускаются, не перебирая сегменты;
* get_node_connections / napravlenie_incoming_color /
  _infer_napravlenie_direction — рёбра узла из индекса инцидентности
  (build_incidence) вместо обхода всех рёбер на каждый узел.

Эталон — копии прежних функций (до п. 47) ниже. Строка FXML обоих путей
(generate_fxml, generate_canvas_fxml) с прежними функциями и с новыми должна
совпасть побайтно на корпусе: фикстуры git, smooth_corpus, синтетика с
касаниями и зазором ≤ 1e-3 px, их размножение ×3, листы storage (если есть).
"""
import contextlib
import copy
import io
import json
import math
import random
from pathlib import Path

import pytest

import modules.canvas_to_fxml as C
import modules.graph_to_fxml as G

ROOT = Path(__file__).resolve().parents[1]
_STORAGE = Path(r"C:/project/pid_pipeline_deploy/storage/diagrams")
# Лист R (Ф13) и ещё два реальных листа — только чтение.
_STORAGE_UIDS = (
    "26747a10-dbe5-4232-a4b2-b628f90e6631",
    "5df8dea9-0833-469d-984c-46b5af46bb3b",
    "0aea61c0-c957-47a7-9438-4ac06c6180fb",
)


# ---------------------------------------------------------------- эталон ----
# Прежние реализации (af96721 … 06e1e74), дословно; incidence игнорируется.

def _old_get_node_connections(node_id, edges, nodes, incidence=None):
    connections = []
    node = nodes.get(node_id)
    if not node or node['type'] != 'equipment' or not node.get('bbox'):
        return connections
    bbox = node['bbox']
    for edge in edges:
        for role, pt_key, id_key in [
            ('source', 'source_point', 'source'),
            ('target', 'target_point', 'target')
        ]:
            if edge[id_key] != node_id:
                continue
            pt_raw = edge.get(pt_key)
            if not pt_raw:
                continue
            pt = G.convert_point(pt_raw)
            if not pt:
                continue
            side, rel_pos = G.determine_side(pt, bbox)
            connections.append(G.Connection(
                edge_id=edge['id'], role=role, side=side, point=pt,
                rel_pos=rel_pos))
    return connections


def _old_napravlenie_incoming_color(node, node_id, edges, nodes, direction,
                                    incidence=None):
    b = G.parse_bbox(node.get('bbox'))
    if not b or direction not in ('up', 'down', 'left', 'right'):
        return None
    x1, y1, x2, y2 = b['x1'], b['y1'], b['x2'], b['y2']
    cx, cy = (x1 + x2) / 2.0, (y1 + y2) / 2.0
    face = {
        'right': (x1, cy),
        'left': (x2, cy),
        'down': (cx, y1),
        'up': (cx, y2),
    }[direction]
    incident = [e for e in (edges or [])
                if e.get('source') == node_id or e.get('target') == node_id]
    best, best_d = None, None
    for e in incident:
        p = e.get('source_point') if e.get('source') == node_id else e.get('target_point')
        if not p:
            continue
        d = (p[1] - face[0]) ** 2 + (p[0] - face[1]) ** 2
        if best_d is None or d < best_d:
            best_d, best = d, e
    if best is not None and best.get('render_color'):
        return best['render_color']
    for e in incident:
        if e.get('render_color'):
            return e['render_color']
    return None


_ORIG_INFER = G._infer_napravlenie_direction


def _old_infer_napravlenie_direction(node, node_id, edges, nodes, incidence=None):
    # Новая функция без индекса — прежний обход всех рёбер.
    return _ORIG_INFER(node, node_id, edges, nodes)


def _old_compute_bridge_cuts(edges, nodes, base_stroke, use_diameter, graph_scale,
                             bridge_gap_factor=G.BRIDGE_GAP_STROKE_FACTOR):
    node_xy = [(n['centroid'][1], n['centroid'][0])
               for n in nodes.values() if n.get('centroid')]
    clearance_sq = (G.BRIDGE_NODE_CLEARANCE_PX * graph_scale) ** 2
    min_gap = G.BRIDGE_GAP_MIN_MM * G.PX_PER_MM
    info = []
    for e in edges:
        pl = G._edge_polyline_xy(e, nodes)
        if pl and len(pl) >= 2:
            info.append((e, pl, G._edge_stroke_width(e, base_stroke, use_diameter, graph_scale)))

    def near_node(px, py):
        for nx, ny in node_xy:
            dx = px - nx
            dy = py - ny
            if dx * dx + dy * dy < clearance_sq:
                return True
        return False

    cuts = {}
    n = len(info)
    for i in range(n):
        ea, pa, wa = info[i]
        a_ends = {ea['source'], ea['target']}
        for j in range(i + 1, n):
            eb, pb, wb = info[j]
            if a_ends & {eb['source'], eb['target']}:
                continue
            for ai in range(len(pa) - 1):
                for bj in range(len(pb) - 1):
                    p = G._segment_intersection(pa[ai], pa[ai + 1], pb[bj], pb[bj + 1])
                    if not p or near_node(p[0], p[1]):
                        continue
                    if wa > wb:
                        under_e, under_pl, seg_idx, over_w = ea, pa, ai, wb
                    elif wb > wa:
                        under_e, under_pl, seg_idx, over_w = eb, pb, bj, wa
                    elif G._horizontality(pa[ai], pa[ai + 1]) >= G._horizontality(pb[bj], pb[bj + 1]):
                        under_e, under_pl, seg_idx, over_w = ea, pa, ai, wb
                    else:
                        under_e, under_pl, seg_idx, over_w = eb, pb, bj, wa
                    under_w = wa if under_e is ea else wb
                    gap = max(bridge_gap_factor * over_w,
                              bridge_gap_factor * under_w, min_gap)
                    ucum = G._cumulative_lengths(under_pl)
                    s = ucum[seg_idx] + math.hypot(
                        p[0] - under_pl[seg_idx][0], p[1] - under_pl[seg_idx][1])
                    cuts.setdefault(under_e['id'], []).append((s, gap))
    return cuts


@contextlib.contextmanager
def _old_impl(monkeypatch):
    """Подменить новые функции прежними в обоих модулях (C импортирует имена)."""
    with monkeypatch.context() as m:
        for mod in (G, C):
            m.setattr(mod, 'compute_bridge_cuts', _old_compute_bridge_cuts)
            m.setattr(mod, 'get_node_connections', _old_get_node_connections)
            m.setattr(mod, '_infer_napravlenie_direction',
                      _old_infer_napravlenie_direction)
        m.setattr(G, 'napravlenie_incoming_color', _old_napravlenie_incoming_color)
        yield


# ---------------------------------------------------------------- корпус ----

def _tile(g, k):
    """k копий графа со сдвигом по x — синтетический большой лист."""
    out = copy.deepcopy(g)
    out['nodes'], out['links'] = [], []
    w = ((g.get('graph') or {}).get('image_size') or [4000, 6000])[1]
    for t in range(k):
        m = {}
        for n in g['nodes']:
            nn = copy.deepcopy(n)
            nn['id'] = f"{n['id']}_t{t}"
            m[n['id']] = nn['id']
            if nn.get('centroid'):                       # [y, x]
                nn['centroid'] = [nn['centroid'][0], nn['centroid'][1] + t * w]
            if nn.get('bbox'):                           # [x1, y1, x2, y2]
                b = nn['bbox']
                nn['bbox'] = [b[0] + t * w, b[1], b[2] + t * w, b[3]]
            out['nodes'].append(nn)
        for e in g['links']:
            ee = copy.deepcopy(e)
            ee['id'] = f"{e.get('id')}_t{t}"
            ee['source'] = m.get(e['source'], e['source'])
            ee['target'] = m.get(e['target'], e['target'])
            for key in ('source_point', 'target_point'):  # [y, x]
                if ee.get(key):
                    ee[key] = [ee[key][0], ee[key][1] + t * w]
            for key in ('waypoints', 'path'):
                if ee.get(key):
                    ee[key] = [[p[0], p[1] + t * w] for p in ee[key]]
            out['links'].append(ee)
    return out


def _touch_graph(seed=0):
    """Синтетика: крестовины, касания торцом (зазор 0) и зазор ≤ 1e-3 px."""
    rnd = random.Random(seed)
    nodes, links = [], []

    def conn(nid, y, x):
        nodes.append({'id': nid, 'type': 'connector', 'centroid': [y, x],
                      'bbox': None})

    k = 0
    for row in range(6):
        for col in range(6):
            oy, ox = 400.0 * row, 400.0 * col
            gap = (0.0, 1e-3, 5e-4, 1e-4, 0.0, 2.0)[(row + col) % 6]
            # горизонталь с изломом
            a, b = f'h{k}a', f'h{k}b'
            conn(a, oy + 100, ox + 10)
            conn(b, oy + 120, ox + 390)
            links.append({'id': f'H{k}', 'source': a, 'target': b,
                          'source_point': [oy + 100, ox + 10],
                          'target_point': [oy + 120, ox + 390],
                          'waypoints': [[oy + 100, ox + 200], [oy + 120, ox + 200]],
                          'diameter_value': rnd.choice([None, 50, 100])})
            # вертикаль — торцом в горизонталь на зазоре gap (касание/почти);
            # начало — оборудование с центром в стороне (вне BRIDGE_NODE_
            # CLEARANCE_PX), иначе точку касания отсёк бы near_node
            c, d = f'v{k}a', f'v{k}b'
            nodes.append({'id': c, 'type': 'equipment', 'class_name': 'bak',
                          'centroid': [oy + 160, ox + 60],
                          'bbox': [ox + 40, oy + 140, ox + 80, oy + 180]})
            conn(d, oy + 390, ox + 100)
            links.append({'id': f'V{k}', 'source': c, 'target': d,
                          'source_point': [oy + 100 + gap, ox + 100],
                          'target_point': [oy + 390, ox + 100]})
            # сквозная вертикаль — настоящий мост
            e, f = f'x{k}a', f'x{k}b'
            conn(e, oy + 5, ox + 300 + rnd.random())
            conn(f, oy + 300, ox + 300 + rnd.random())
            links.append({'id': f'X{k}', 'source': e, 'target': f,
                          'source_point': nodes[-2]['centroid'],
                          'target_point': nodes[-1]['centroid'],
                          'render_width': rnd.choice([None, 2, 4])})
            k += 1
    # napravlenie без направления и шайба — пути через индекс
    nodes.append({'id': 'n1', 'type': 'equipment', 'class_name': 'napravlenie',
                  'centroid': [110.0, 60.0], 'bbox': [50.0, 100.0, 70.0, 120.0]})
    links.append({'id': 'N1', 'source': 'h0a', 'target': 'n1',
                  'source_point': [100.0, 10.0], 'target_point': [110.0, 50.0],
                  'render_color': '#00AA00'})
    nodes.append({'id': 's1', 'type': 'equipment',
                  'class_name': 'rashodomernaya_shaiba',
                  'centroid': [800.0, 1030.0], 'bbox': [1000.0, 790.0, 1060.0, 810.0]})
    links.append({'id': 'S1', 'source': 's1', 'target': 'h5b',
                  'source_point': [800.0, 1060.0], 'target_point': [100.0, 2380.0]})
    links.append({'id': 'S2', 'source': 's1', 'target': 's1',   # петля
                  'source_point': [790.0, 1030.0], 'target_point': [810.0, 1030.0]})
    return {'directed': False, 'multigraph': False,
            'graph': {'image_size': [2400, 2400]},
            'nodes': nodes, 'links': links, 'text_blocks': [], 'bindings': []}


def _corpus():
    items = []
    for p in sorted((ROOT / 'tests' / 'fixtures' / 'graph').glob('*.json')):
        items.append((f'fx:{p.stem}', json.loads(p.read_text(encoding='utf-8'))))
    for p in sorted((ROOT / 'tools' / 'bench' / 'smooth_corpus' / 'edited').glob('*.json'))[:6]:
        items.append((f'sc:{p.stem}', json.loads(p.read_text(encoding='utf-8'))))
    items.append(('touch', _touch_graph()))
    return items


def _storage_graphs(name):
    out = []
    for uid in _STORAGE_UIDS:
        p = _STORAGE / uid / 'graph' / name
        if p.is_file():
            out.append((uid[:8], json.loads(p.read_text(encoding='utf-8'))))
    return out


def _quiet(fn, *a, **kw):
    with contextlib.redirect_stdout(io.StringIO()):
        return fn(*a, **kw)


def _both(monkeypatch, fn, g, **kw):
    new = _quiet(fn, copy.deepcopy(g), **kw)
    with _old_impl(monkeypatch):
        old = _quiet(fn, copy.deepcopy(g), **kw)
    return old, new


# ----------------------------------------------------------------- тесты ----

@pytest.mark.parametrize('name,g', _corpus(), ids=lambda v: v if isinstance(v, str) else '')
@pytest.mark.parametrize('k', (1, 3))
def test_bridge_cuts_equal(monkeypatch, name, g, k):
    """generate_fxml и generate_canvas_fxml: строка побайтно та же."""
    gg = _tile(g, k) if k > 1 else g
    for kw in ({'page_size': None}, {'page_size': 'A3'}):
        old, new = _both(monkeypatch, G.generate_fxml, gg, **kw)
        assert new == old, (name, k, kw)
    old, new = _both(monkeypatch, C.generate_canvas_fxml, gg)
    assert new == old, (name, k, 'canvas')


def test_bridge_cuts_dict_equal_with_touches():
    """Разрезы (состав и порядок) те же, включая касания и зазор ≤ 1e-3 px."""
    g = _touch_graph(seed=3)
    nodes = {n['id']: n for n in g['nodes']}
    for scale in (1.0, 0.37):
        old = _old_compute_bridge_cuts(g['links'], nodes, 1.5, True, scale)
        new = G.compute_bridge_cuts(g['links'], nodes, 1.5, True, scale)
        assert old, 'в синтетике должны быть мосты'
        assert list(new.items()) == list(old.items())


def test_bbox_prefilter_keeps_boundary_touch():
    """Торец ровно на линии другой трубы (рамки касаются) — разрез остаётся."""
    nodes = {
        'a': {'id': 'a', 'type': 'connector', 'centroid': [100.0, 0.0]},
        'b': {'id': 'b', 'type': 'connector', 'centroid': [100.0, 400.0]},
        # оборудование: торец — source_point, центр — в стороне от касания
        'c': {'id': 'c', 'type': 'equipment', 'class_name': 'bak',
              'centroid': [150.0, 260.0], 'bbox': [250.0, 140.0, 270.0, 160.0]},
        'd': {'id': 'd', 'type': 'connector', 'centroid': [400.0, 200.0]},
    }
    links = [
        {'id': 'h', 'source': 'a', 'target': 'b',
         'source_point': [100.0, 0.0], 'target_point': [100.0, 400.0]},
        {'id': 'v', 'source': 'c', 'target': 'd',
         'source_point': [100.0, 200.0], 'target_point': [400.0, 200.0]},
    ]
    old = _old_compute_bridge_cuts(links, nodes, 1.5, False, 0.01)
    new = G.compute_bridge_cuts(links, nodes, 1.5, False, 0.01)
    assert new == old and new


@pytest.mark.parametrize('name,g', _corpus(), ids=lambda v: v if isinstance(v, str) else '')
def test_incidence_index_order_equal(name, g):
    """get_node_connections / napravlenie_incoming_color: рёбра и порядок те же."""
    nodes = {n['id']: n for n in g['nodes']}
    edges = g['links']
    inc = G.build_incidence(edges)
    for nid, node in nodes.items():
        assert G.get_node_connections(nid, edges, nodes, inc) == \
            _old_get_node_connections(nid, edges, nodes)
        assert G.get_node_connections(nid, edges, nodes) == \
            _old_get_node_connections(nid, edges, nodes)
        for d in ('up', 'down', 'left', 'right'):
            assert G.napravlenie_incoming_color(node, nid, edges, nodes, d, incidence=inc) == \
                _old_napravlenie_incoming_color(node, nid, edges, nodes, d)
        assert G._infer_napravlenie_direction(node, nid, edges, nodes, inc) == \
            G._infer_napravlenie_direction(node, nid, edges, nodes)


def test_build_incidence_loop_once_and_order():
    edges = [{'id': 1, 'source': 'a', 'target': 'b'},
             {'id': 2, 'source': 'b', 'target': 'b'},
             {'id': 3, 'source': 'c', 'target': 'a'},
             {'id': 4, 'source': 'b', 'target': None}]
    inc = G.build_incidence(edges)
    assert [e['id'] for e in inc['a']] == [1, 3]
    assert [e['id'] for e in inc['b']] == [1, 2, 4]
    assert [e['id'] for e in inc['c']] == [3]


@pytest.mark.skipif(not _storage_graphs('graph_validated.json'),
                    reason='storage pid_pipeline_deploy недоступен')
@pytest.mark.parametrize('k', (1, 2))
def test_storage_sheets_equal(monkeypatch, k):
    """Реальные листы (R и ещё два), граф и холст — строка FXML побайтно."""
    for name, g in _storage_graphs('graph_validated.json'):
        gg = _tile(g, k) if k > 1 else g
        old, new = _both(monkeypatch, G.generate_fxml, gg, page_size=None)
        assert new == old, (name, k)
    for name, g in _storage_graphs('graph_canvas.json'):
        gg = _tile(g, k) if k > 1 else g
        old, new = _both(monkeypatch, C.generate_canvas_fxml, gg)
        assert new == old, (name, k, 'canvas')
