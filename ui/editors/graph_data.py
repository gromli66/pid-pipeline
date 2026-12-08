"""
Graph Data Model — модель данных графа P&ID.

Единственный source of truth для узлов, рёбер, метаданных.
Без Qt-зависимостей.
"""

import json
import statistics
from collections import Counter
from copy import deepcopy
from pathlib import Path
from typing import Optional

from modules.graph.core import contact, text_binding

_EDITOR_COMMIT: Optional[str] = None


def _editor_commit() -> str:
    """Исполняемый git-коммит (кэш процесса) — провенанс сейвов."""
    global _EDITOR_COMMIT
    if _EDITOR_COMMIT is None:
        _EDITOR_COMMIT = "unknown"
        try:
            import subprocess
            r = subprocess.run(
                ["git", "log", "-1", "--format=%h"],
                cwd=Path(__file__).resolve().parents[2],
                capture_output=True, text=True, timeout=3)
            if r.returncode == 0 and r.stdout.strip():
                _EDITOR_COMMIT = r.stdout.strip()
        except (OSError, subprocess.SubprocessError):
            pass
    return _EDITOR_COMMIT


# резолв ПРИ ИМПОРТЕ (== старту приложения): коммит в сейве обязан
# соответствовать загруженному коду, а не HEAD на момент сейва
_editor_commit()


class GraphDataModel:
    """Модель данных графа P&ID. Без Qt-зависимостей.

    Все мутации данных — только через этот класс.
    Синхронизация graph_data['nodes'] и graph_data['links'] —
    внутри CRUD-методов.
    """

    def __init__(self):
        self.graph_data: dict = {}
        self.nodes: dict[str, dict] = {}
        self.edges: set[tuple[str, str]] = set()
        self.edges_data: list[dict] = []
        self.coco_annotations: dict[int, dict] = {}
        self.manual_node_counter: int = 0
        self.manual_edge_counter: int = 0
        self._edge_data_index: dict[tuple[str, str], dict] = {}
        # Единый граф-JSON: OCR текст-блоки и их привязки к узлам/рёбрам.
        #   text_blocks — список dict: {id, bbox:[x1,y1,x2,y2], text, confidence,
        #                 source, merged_into}
        #   bindings    — список dict: {block_id, node_id|edge_key, kind, text, ...}
        self.text_blocks: list[dict] = []
        self.bindings: list[dict] = []
        # Привязки на надгробиях (блок помечен удалённым — оператором или
        # прогоном OCR). В файле их хранят ради повторного прогона (`merge_run`
        # лечит надгробие под привязкой оператора), но показывать их нельзя:
        # узел светил бы KKS удалённой подписи, хотя FXML её уже не берёт
        # (`text_binding.live_bindings`, п. 23). Редактор видит только живые
        # `bindings`; эти возвращаются в граф при сохранении.
        self._hidden_bindings: list[dict] = []
        self.manual_block_counter: int = 0
        # Холст без метки модели прикрепления (Р1): узлы несут производный
        # ключ `contact.LEGACY_KEY`, жесты — по правилам 238fe6b. Ставит
        # редактор при загрузке холста (`load_data`).
        self.attach_legacy: bool = False

    # =================================================================
    # I/O
    # =================================================================

    def load(self, graph_path: str, coco_path: str = "") -> bool:
        """Загрузка графа и опционально COCO аннотаций.

        Восстанавливает manual_node_counter / manual_edge_counter
        из ID вида 'node_manual_N' / 'edge_manual_N'.

        Returns:
            True при успехе, False при ошибке.
        """
        # 1. Graph JSON
        try:
            with open(graph_path, 'r', encoding='utf-8') as f:
                self.graph_data = json.load(f)
        except Exception:
            return False

        # 2. COCO annotations (optional)
        self.coco_annotations.clear()
        if coco_path and Path(coco_path).exists():
            try:
                with open(coco_path, 'r', encoding='utf-8') as f:
                    coco_data = json.load(f)
                for ann in coco_data.get('annotations', []):
                    ann_id = ann.get('id')
                    if ann_id is not None:
                        self.coco_annotations[ann_id] = ann
            except Exception:
                pass

        # 3. Parse nodes
        self.nodes.clear()
        self.manual_node_counter = 0
        for node in self.graph_data.get('nodes', []):
            node_id = node.get('id')
            if not node_id:
                continue
            self.nodes[node_id] = node
            if node_id.startswith('node_manual_'):
                try:
                    n = int(node_id.split('_')[-1])
                    self.manual_node_counter = max(self.manual_node_counter, n)
                except ValueError:
                    pass

        # 4. Parse edges (ключ 'links' в формате NetworkX)
        self.edges.clear()
        self.manual_edge_counter = 0
        raw_edges = self.graph_data.get('links', [])

        # Фильтруем рёбра с None source/target
        self.edges_data = [e for e in raw_edges if e.get('source') and e.get('target')]

        for edge in self.edges_data:
            a, b = edge['source'], edge['target']
            self.edges.add(self.edge_key(a, b))
            # Обратная совместимость: гарантируем наличие waypoints
            if 'waypoints' not in edge:
                edge['waypoints'] = []
            # Восстановить manual_edge_counter
            edge_id = edge.get('id', '')
            if edge_id.startswith('edge_manual_'):
                try:
                    n = int(edge_id.split('_')[-1])
                    self.manual_edge_counter = max(self.manual_edge_counter, n)
                except ValueError:
                    pass

        # 5. Build index
        self.rebuild_edge_data_index()

        # 6. OCR текст-блоки и привязки (единый граф-JSON).
        #    Устойчиво к старым файлам без этих ключей.
        self.text_blocks = list(self.graph_data.get('text_blocks', []) or [])
        all_bindings = list(self.graph_data.get('bindings', []) or [])
        live = text_binding.live_bindings(
            {"text_blocks": self.text_blocks, "bindings": all_bindings})
        live_ids = {id(b) for b in live}
        self.bindings = live
        self._hidden_bindings = [b for b in all_bindings if id(b) not in live_ids]
        self.manual_block_counter = 0
        for blk in self.text_blocks:
            bid = str(blk.get('id', ''))
            if bid.startswith('block_'):
                try:
                    n = int(bid.split('_')[-1])
                    self.manual_block_counter = max(self.manual_block_counter, n)
                except ValueError:
                    pass

        return True

    def save(self, path: str) -> bool:
        """Сохранить граф в JSON.

        Синхронизирует graph_data['graph'] метаданные:
        - links, num_edges, num_nodes, num_isolated_nodes.
        """
        if not self.graph_data:
            return False

        # Sync
        self.graph_data['links'] = self.edges_data
        self.graph_data['nodes'] = list(self.nodes.values())
        # OCR текст-блоки и привязки — часть единого графа.
        self.graph_data['text_blocks'] = self.text_blocks
        self.graph_data['bindings'] = self.all_bindings()

        # Метаданные
        graph_meta = self.graph_data.setdefault('graph', {})
        graph_meta['num_edges'] = len(self.edges)
        graph_meta['num_nodes'] = len(self.nodes)

        stats = self.compute_statistics()
        graph_meta['num_isolated_nodes'] = stats['isolated']
        # Провенанс (2026-08-01, после серии «результата нет» из-за клиента
        # со старым кодом): каждый сейв несёт исполняемый коммит — спор
        # «какой код это писал» решается взглядом на файл, не верой.
        graph_meta['_editor_commit'] = _editor_commit()

        # Производные ключи метки (`contact.LEGACY_KEY`, `contact.TABLE_KEY`)
        # в файл не пишутся: они пересчитываются из метки при каждой
        # загрузке. Живые узлы не мутируются — пишется копия списка.
        out = dict(self.graph_data)
        out['nodes'] = [{k: v for k, v in n.items()
                         if k not in (contact.LEGACY_KEY, contact.TABLE_KEY)}
                        for n in self.graph_data['nodes']]
        try:
            with open(path, 'w', encoding='utf-8') as f:
                json.dump(out, f, indent=2, ensure_ascii=False)
            return True
        except Exception:
            return False

    # =================================================================
    # Snapshot / Restore
    # =================================================================

    def snapshot(self) -> tuple:
        """Глубокая копия для undo.

        Формат: (nodes, edges_data, edges, graph_meta, text_blocks, bindings,
        hidden_bindings) — последние: привязки на надгробиях (не видны).
        """
        return (
            deepcopy(self.nodes),
            deepcopy(self.edges_data),
            deepcopy(self.edges),
            deepcopy(self.graph_data.get('graph', {})),
            deepcopy(self.text_blocks),
            deepcopy(self.bindings),
            deepcopy(self._hidden_bindings),
        )

    def restore(self, snap: tuple):
        """Восстановить из snapshot + перестроить индексы + sync graph_data.

        Снапшот копируется: он остаётся жить в undo-стеке
        (SnapshotCommand._before/_after), и без копии модель алиасила бы
        историю — следующий жест мутировал бы отменённые состояния
        задним числом (redo прыгал бы через жест).
        """
        snap = deepcopy(snap)
        if len(snap) == 7:
            (self.nodes, self.edges_data, self.edges, graph_meta,
             self.text_blocks, self.bindings, self._hidden_bindings) = snap
            self.graph_data['graph'] = graph_meta
        elif len(snap) == 6:
            (self.nodes, self.edges_data, self.edges, graph_meta,
             self.text_blocks, self.bindings) = snap
            self.graph_data['graph'] = graph_meta
        elif len(snap) == 4:
            self.nodes, self.edges_data, self.edges, graph_meta = snap
            self.graph_data['graph'] = graph_meta
        else:
            # Backward compatibility with old 3-tuple snapshots
            self.nodes, self.edges_data, self.edges = snap
        self.graph_data['nodes'] = list(self.nodes.values())
        self.graph_data['links'] = self.edges_data
        self.graph_data['text_blocks'] = self.text_blocks
        self.graph_data['bindings'] = self.all_bindings()
        self.rebuild_edge_data_index()

    # =================================================================
    # Ключи и индексы
    # =================================================================

    def edge_key(self, a: str, b: str) -> tuple[str, str]:
        """Создаёт отсортированный ключ для ребра."""
        return (min(a, b), max(a, b))

    def find_edge_data(self, key: tuple[str, str]) -> Optional[dict]:
        """O(1) поиск edge_data по ключу."""
        return self._edge_data_index.get(key)

    def _edge_refs(self) -> list:
        """Адреса `edge_ref` всех рёбер `edges_data`, по порядку списка."""
        pairs = [self.edge_key(e['source'], e['target'])
                 for e in self.edges_data]
        base = [e.get('id') or p for e, p in zip(self.edges_data, pairs)]
        count = Counter(base)
        seen = Counter()
        refs = []
        for e, p, b in zip(self.edges_data, pairs, base):
            if count[b] == 1:
                refs.append(b)
                continue
            group = (e.get('id'), p)
            refs.append(group + (seen[group],))
            seen[group] += 1
        return refs

    def edge_ref(self, edge: dict):
        """Адрес ребра в снимках жеста для undo, однозначный в `edges_data`.

        Обычно — id ребра, без id — ключ пары. Ключ пары у кратной пары (Р7,
        пары с unknow) один на все её рёбра, а индекс `find_edge_data`
        хранит последнее: снимок по ключу пары возвращал по Ctrl+Z одно
        ребро пары из двух. Если и этот адрес не единственный (один id у
        двух рёбер, два ребра одной пары без id), адрес — (id, ключ пары,
        номер среди рёбер с тем же id и той же парой в порядке списка):
        id и пара у ребра постоянны, а порядок внутри такой группы не
        меняют ни жест, ни откат чужих команд (`remove_edge` снимает пару
        целиком). Сквозная позиция в списке и номер среди рёбер с тем же
        id не годятся: откат `RemoveEdgeCommand` дописывает ребро в конец.
        Ребро не из `edges_data` (копия) — прежний адрес id / ключ пары."""
        for e, ref in zip(self.edges_data, self._edge_refs()):
            if e is edge:
                return ref
        return edge.get('id') or self.edge_key(edge['source'], edge['target'])

    def find_edge_by_ref(self, ref) -> Optional[dict]:
        """Ребро по адресу `edge_ref` — сверкой адресов, не индексом пары:
        у пары, где одно ребро без id, индекс отдал бы другое."""
        return next((e for e, r in zip(self.edges_data, self._edge_refs())
                     if r == ref), None)

    def rebuild_edge_data_index(self):
        """Пересоздать индекс edge_key → edge_data."""
        self._edge_data_index.clear()
        for edge in self.edges_data:
            key = self.edge_key(edge['source'], edge['target'])
            self._edge_data_index[key] = edge

    # =================================================================
    # CRUD — Nodes
    # =================================================================

    def add_node(self, node: dict) -> str:
        """Добавить узел. Обновляет nodes + graph_data['nodes'].

        Returns:
            node_id
        """
        node_id = node['id']
        # узел старого холста (Р1) — без порта-талии, как все его соседи
        if self.attach_legacy:
            node[contact.LEGACY_KEY] = True
        else:
            node.pop(contact.LEGACY_KEY, None)
        # холст прежней метки — таблица талий его метки, как у соседей
        contact.mark_table(node, self.graph_data)
        self.nodes[node_id] = node
        nodes_list = self.graph_data.setdefault('nodes', [])
        # Avoid duplicate — node may already be in list after undo/redo
        if node not in nodes_list and not any(n.get('id') == node_id for n in nodes_list):
            nodes_list.append(node)
        return node_id

    def remove_node(self, node_id: str) -> tuple[Optional[dict], list[dict]]:
        """Удалить узел + все связанные рёбра.

        Returns:
            (node_backup, edges_backup) — для undo.
            node_backup = None если узел не найден.
        """
        if node_id not in self.nodes:
            return None, []

        # Найти и удалить связанные рёбра
        edges_backup = []
        connected_keys = [key for key in self.edges if node_id in key]
        for key in connected_keys:
            edge_data = self.find_edge_data(key)
            if edge_data:
                edges_backup.append(edge_data.copy())
            self.edges.discard(key)
            self._edge_data_index.pop(key, None)

        self.edges_data = [
            e for e in self.edges_data
            if self.edge_key(e['source'], e['target']) not in set(connected_keys)
        ]

        # Удалить узел
        node_backup = self.nodes.pop(node_id)
        self.graph_data['nodes'] = [
            n for n in self.graph_data.get('nodes', []) if n.get('id') != node_id
        ]

        # Привязки текст-блоков к удалённому узлу и его рёбрам слетают
        # (блоки остаются непривязанными на последней позиции).
        removed_keys = set(connected_keys)
        self.bindings = [
            b for b in self.bindings
            if b.get('node_id') != node_id
            and self.binding_edge_key(b) not in removed_keys
        ]
        self._hidden_bindings = [
            b for b in self._hidden_bindings
            if b.get('node_id') != node_id
            and self.binding_edge_key(b) not in removed_keys
        ]

        return node_backup, edges_backup

    def update_node(self, node_id: str, updates: dict):
        """Частичное обновление узла."""
        if node_id in self.nodes:
            self.nodes[node_id].update(updates)

    # =================================================================
    # CRUD — Edges
    # =================================================================

    def add_edge(self, source: str, target: str, edge_data: dict) -> tuple[str, str]:
        """Добавить ребро.

        Обновляет edges + edges_data + index + graph_data['links'].

        Returns:
            edge_key
        """
        key = self.edge_key(source, target)
        self.edges.add(key)
        self.edges_data.append(edge_data)
        self._edge_data_index[key] = edge_data
        # graph_data['links'] — тот же список self.edges_data
        self.graph_data['links'] = self.edges_data
        return key

    def remove_edge(self, key: tuple[str, str]) -> Optional[dict]:
        """Удалить ребро.

        Returns:
            removed edge_data или None.
        """
        self.edges.discard(key)
        removed = self._edge_data_index.pop(key, None)
        if removed:
            self.edges_data = [
                e for e in self.edges_data
                if self.edge_key(e['source'], e['target']) != key
            ]
            self.graph_data['links'] = self.edges_data
            # Привязки текст-блоков к удалённому ребру слетают
            self.bindings = [
                b for b in self.bindings if self.binding_edge_key(b) != key
            ]
            self._hidden_bindings = [
                b for b in self._hidden_bindings
                if self.binding_edge_key(b) != key
            ]
        return removed

    def update_edge(self, key: tuple[str, str], updates: dict):
        """Частичное обновление ребра."""
        edge_data = self.find_edge_data(key)
        if edge_data:
            edge_data.update(updates)

    # =================================================================
    # Запросы
    # =================================================================

    def get_connected_edges(self, node_id: str) -> list[tuple[str, str]]:
        """Все рёбра, связанные с узлом."""
        return [key for key in self.edges if node_id in key]

    def edge_exists(self, a: str, b: str) -> bool:
        """Проверка существования ребра."""
        return self.edge_key(a, b) in self.edges

    def compute_statistics(self) -> dict:
        """Подсчёт статистики графа.

        Returns:
            {'total_nodes': N, 'total_edges': N, 'connected': N, 'isolated': N}
        """
        if not self.nodes:
            return {
                'total_nodes': 0, 'total_edges': 0,
                'connected': 0, 'isolated': 0,
            }

        adjacency: dict[str, set[str]] = {nid: set() for nid in self.nodes}
        for a, b in self.edges:
            if a in adjacency:
                adjacency[a].add(b)
            if b in adjacency:
                adjacency[b].add(a)

        isolated = sum(1 for nid in self.nodes if len(adjacency.get(nid, set())) == 0)
        connected = len(self.nodes) - isolated

        return {
            'total_nodes': len(self.nodes),
            'total_edges': len(self.edges),
            'connected': connected,
            'isolated': isolated,
        }

    # =================================================================
    # Фабрики
    # =================================================================

    def create_connector_node(self, x: float, y: float) -> dict:
        """Создаёт connector-узел. Инкрементирует manual_node_counter.

        Args:
            x, y: координаты в пространстве изображения

        Returns:
            node dict (ещё не добавлен в модель — вызвать add_node()).
        """
        self.manual_node_counter += 1
        return {
            "id": f"node_manual_{self.manual_node_counter}",
            "type": "connector",
            "centroid": [y, x],  # [y, x] формат
            "area": 225,
            "bbox": None,
            "degree": 0,
            "class_id": -1,
            "class_name": "connector",
            "yolo_idx": None,
            "segmentation": None,
            "manual": True,
        }

    def create_equipment_node(self, x: float, y: float,
                              width: float, height: float,
                              class_id: int, class_name: str) -> dict:
        """Создаёт equipment-узел с bbox. Инкрементирует manual_node_counter.

        bbox центрируется вокруг (x, y).

        Returns:
            node dict (ещё не добавлен в модель).
        """
        self.manual_node_counter += 1
        x1, y1 = x - width / 2, y - height / 2
        node = {
            "id": f"node_manual_{self.manual_node_counter}",
            "type": "equipment",
            "centroid": [y, x],
            "area": width * height,
            "bbox": [x1, y1, x1 + width, y1 + height],
            "degree": 0,
            "class_id": class_id,
            "class_name": class_name,
            "yolo_idx": None,
            "segmentation": None,
            "manual": True,
        }
        if self.attach_legacy:
            # старый холст (Р1): ключ — ДО расчёта оси и талии клапана
            node[contact.LEGACY_KEY] = True
        # холст прежней метки: таблица талий — тоже ДО расчёта талии
        contact.mark_table(node, self.graph_data)
        return node

    def create_edge_data(self, source: str, target: str,
                         source_point: Optional[list] = None,
                         target_point: Optional[list] = None) -> dict:
        """Создаёт edge_data dict. Инкрементирует manual_edge_counter.

        Returns:
            edge_data dict (ещё не добавлено — вызвать add_edge()).
        """
        self.manual_edge_counter += 1
        return {
            "id": f"edge_manual_{self.manual_edge_counter}",
            "source": source,
            "target": target,
            "source_point": source_point or [0, 0],
            "target_point": target_point or [0, 0],
            "waypoints": [],
            "length": 0,
            "is_terminal": False,
            "render_color": None,   # manual edge color (hex) for "size&color" mode; None -> default
            "render_width": None,   # manual line width for "size&color" mode; None -> auto
            "straight_line_distance": 0,
            "manual": True,
        }

    # =================================================================
    # OCR текст-блоки и привязки (единый граф-JSON)
    # =================================================================

    def create_text_block(self, bbox: list, text: str = "",
                          confidence: float = 0.0,
                          source: str = "manual") -> dict:
        """Создать текст-блок с устойчивым id (привязка v3, п. 23).

        id — место блока, а не счётчик: позиционный `block_N` совпадал с id
        OCR-блоков старого формата, и ручной блок мог «стать» чужим.

        Returns:
            block dict (ещё не добавлен — вызвать add_text_block()).
        """
        return {
            "id": text_binding.manual_block_id(
                bbox, {b.get("id") for b in self.text_blocks}),
            "bbox": [float(v) for v in bbox],
            "text": text or "",
            "confidence": float(confidence),
            "source": source,
            "merged_into": None,  # None — активен; иначе id блока-приёмника
        }

    def add_text_block(self, block: dict) -> str:
        """Добавить текст-блок в модель. Returns block id."""
        bid = block.get("id")
        if not bid:
            bid = text_binding.manual_block_id(
                block.get("bbox") or [0, 0, 0, 0],
                {b.get("id") for b in self.text_blocks})
            block["id"] = bid
        self.text_blocks.append(block)
        return bid

    def all_bindings(self) -> list[dict]:
        """Все привязки для записи в граф: живые + на надгробиях."""
        return list(self.bindings) + list(self._hidden_bindings)

    def hidden_bindings_touching(self, node_id=None, edge_keys=()) -> list[dict]:
        """Надгробные привязки к узлу/рёбрам — их снимут `remove_node`/`remove_edge`.

        Команды удаления запоминают их для undo вместе с живыми: иначе отмена
        удаления узла возвращала только живые, а надгробия (след удаления
        привязки оператором, `deleted={by}`) пропадали из графа насовсем.
        """
        keys = set(edge_keys)
        return [b for b in self._hidden_bindings
                if (node_id is not None and b.get('node_id') == node_id)
                or self.binding_edge_key(b) in keys]

    def restore_hidden_bindings(self, items) -> None:
        """Undo удаления: вернуть надгробные привязки (без дублей)."""
        for b in items:
            if not any(b is h or b == h for h in self._hidden_bindings):
                self._hidden_bindings.append(b)

    def find_text_block(self, block_id: str) -> Optional[dict]:
        """O(n) поиск блока по id."""
        for blk in self.text_blocks:
            if blk.get("id") == block_id:
                return blk
        return None

    def remove_text_block(self, block_id: str) -> Optional[dict]:
        """Удалить блок и все его привязки. Returns удалённый блок или None.

        Блок прогона OCR (id v3) не выбрасывается, а помечается удалённым
        оператором (`text_binding.tombstone`): иначе следующий прогон OCR нашёл
        бы его на том же месте и вернул дублем. Так же пишет и вкладка
        «Привязка подписей» — двери обязаны писать одинаково.
        """
        removed = None
        kept = []
        for blk in self.text_blocks:
            if blk.get("id") == block_id and not text_binding.is_deleted(blk):
                removed = blk
                if text_binding.keeps_tombstone(blk):
                    kept.append(text_binding.tombstone(
                        blk, text_binding.DELETED_BY_OPERATOR))
            else:
                kept.append(blk)
        if removed is None:
            return None
        self.text_blocks = kept
        self.bindings = [b for b in self.bindings if b.get("block_id") != block_id]
        return removed

    def set_binding(self, binding: dict):
        """Добавить/заменить привязку блока (один блок — одна привязка).

        Необязательные поля авто-позиции блока у цели:
          side ∈ {top, right, left, bottom} — сторона bbox цели;
          gap (float) — отступ блока от границы цели, px.
        Без них блок лежит где лежал (обратная совместимость).

        `origin` (привязка v3): запись без поля — жест оператора; так пишут все
        вызывающие модели (привязка, вставка, ручной KKS).
        """
        if binding.get("origin") not in text_binding.ORIGINS:
            binding["origin"] = text_binding.ORIGIN_OPERATOR
        side = binding.get("side")
        if side is not None and side not in ("top", "right", "left", "bottom"):
            binding.pop("side", None)
        if binding.get("gap") is not None:
            try:
                binding["gap"] = float(binding["gap"])
            except (TypeError, ValueError):
                binding.pop("gap", None)
        bid = binding.get("block_id")
        self.bindings = [b for b in self.bindings if b.get("block_id") != bid]
        self.bindings.append(binding)

    def remove_binding(self, block_id: str) -> Optional[dict]:
        """Убрать привязку блока. Returns удалённую привязку или None."""
        removed = None
        kept = []
        for b in self.bindings:
            if b.get("block_id") == block_id:
                removed = b
            else:
                kept.append(b)
        self.bindings = kept
        return removed

    def find_binding(self, block_id: str) -> Optional[dict]:
        """Найти привязку по block_id."""
        for b in self.bindings:
            if b.get("block_id") == block_id:
                return b
        return None

    def binding_edge_key(self, binding: dict) -> Optional[tuple]:
        """edge_key привязки ('a|b') → канонический tuple-ключ ребра или None."""
        ek = binding.get("edge_key")
        if ek and "|" in str(ek):
            a, b = str(ek).split("|", 1)
            return self.edge_key(a, b)
        return None
