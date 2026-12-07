# -*- coding: utf-8 -*-
"""Проверка починки 07.12 (road/sw-fd2), red-team F4: слияние OCR под открытой
графовой вкладкой, которая текст не правит («Контуры», простой редактор).

До правки проверки: вкладка сверялась с полной ревизией графа, слияние OCR
(меняет только текстовый слой) её поднимало -> 409 навсегда (графовые вкладки
не перечитывают граф) -> контуры оператора не уходили на сервер. Правка: такая
вкладка пишет с `keep_text_layer` — сервер сверяет ревизию СТРУКТУРЫ и берёт
текстовый слой с диска.
"""
import copy

import pytest

from app.services import graph_store
from modules.graph.core.graph_revision import struct_revision_of

TEXT = [{"id": "r1_10_10_60_24", "bbox": [10, 10, 60, 24], "text": "10LAC10AP001",
         "confidence": 0.9, "source": "target", "merged_into": None}]


def _graph():
    return {"nodes": [{"id": "n1"}, {"id": "n2"}],
            "links": [{"source": "n1", "target": "n2"}],
            "text_blocks": [], "bindings": []}


def _ocr_merge(path):
    def _mutate(g):
        g["text_blocks"] = copy.deepcopy(TEXT)
        g["bindings"] = [{"block_id": TEXT[0]["id"], "node_id": "n1",
                          "kind": "node", "text": "10LAC10AP001"}]
        g["text_binding"] = {"version": 3, "ocr_run": 1, "ocr_sha": "x"}
        return True
    return graph_store.update_graph(path, _mutate)


@pytest.fixture
def path(tmp_path):
    p = tmp_path / "graph_validated.json"
    graph_store.write_graph(p, _graph())
    return p


def test_contour_save_after_ocr_merge_keeps_text_and_writes_structure(path):
    tab = graph_store.read_graph(path)
    base = struct_revision_of(tab)
    _ocr_merge(path)
    tab["nodes"][0]["segmentation"] = [[1, 2, 3, 4]]   # контур оператора
    rev = graph_store.write_graph(path, tab, base_revision=base,
                                  keep_text_layer=True)
    g = graph_store.read_graph(path)
    assert g["nodes"][0]["segmentation"] == [[1, 2, 3, 4]]
    assert g["text_blocks"] == TEXT                     # прогон OCR не затёрт
    assert g["text_binding"]["ocr_run"] == 1
    assert struct_revision_of(g) == rev


def test_two_structure_writers_still_conflict(path):
    """Ревизия структуры охраняет и от второй графовой вкладки."""
    a = graph_store.read_graph(path)
    b = graph_store.read_graph(path)
    base = struct_revision_of(a)
    graph_store.write_graph(path, a, base_revision=base, keep_text_layer=True)
    before = path.read_bytes()
    with pytest.raises(graph_store.RevisionConflict):
        graph_store.write_graph(path, b, base_revision=base, keep_text_layer=True)
    assert path.read_bytes() == before


def test_text_owner_still_conflicts_on_ocr_merge(path):
    """Вкладка, которая сама правит текст, по-прежнему получает 409."""
    tab = graph_store.read_graph(path)
    _ocr_merge(path)
    with pytest.raises(graph_store.RevisionConflict):
        graph_store.write_graph(path, tab,
                                base_revision=graph_store.revision_of(tab))


def test_deleted_node_drops_its_binding_from_kept_layer(path):
    _ocr_merge(path)
    tab = graph_store.read_graph(path)
    tab["nodes"] = [{"id": "n2"}]                       # оператор удалил n1
    tab["links"] = []
    graph_store.write_graph(path, tab, base_revision=struct_revision_of(tab),
                            keep_text_layer=True)
    assert graph_store.read_graph(path)["bindings"] == []


def test_legacy_file_without_struct_key(tmp_path):
    """Граф, записанный до поля структуры, и слияние OCR поверх него."""
    import json
    p = tmp_path / "g.json"
    g = _graph()
    g["graph_revision"] = 4
    p.write_text(json.dumps(g), encoding="utf-8")
    tab = graph_store.read_graph(p)
    _ocr_merge(p)
    graph_store.write_graph(p, tab, base_revision=struct_revision_of(tab),
                            keep_text_layer=True)
    assert graph_store.read_graph(p)["text_blocks"] == TEXT
