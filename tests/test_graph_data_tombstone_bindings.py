# -*- coding: utf-8 -*-
"""«Ручная правка» не показывает привязки на надгробиях (хвост п. 23, 08.12).

Привязка оператора на блоке, помеченном удалённым (надгробие `deleted`),
хранится в файле — повторный прогон OCR лечит такое надгробие, — но FXML её не
берёт (`text_binding.live_bindings`). Модель редактора отдавала её как живую:
узел светил KKS удалённой подписи и золотился «привязан». Теперь редактор
видит только живые привязки, а при сохранении надгробные возвращаются в граф.
"""
import json

from ui.editors.graph_data import GraphDataModel

GRAPH = {
    "nodes": [{"id": "pump_1", "centroid": [10, 10]},
              {"id": "valve_2", "centroid": [50, 50]}],
    "links": [{"source": "pump_1", "target": "valve_2"}],
    "text_blocks": [
        {"id": "r1_100_100", "bbox": [100, 100, 180, 114], "text": "10LAC10AP001"},
        {"id": "r1_300_200", "bbox": [300, 200, 380, 214], "text": "10LAC20AA101",
         "merged_into": -1, "deleted": {"by": "operator"}},
    ],
    "bindings": [
        {"block_id": "r1_100_100", "node_id": "pump_1", "kind": "node",
         "text": "10LAC10AP001", "origin": "operator"},
        {"block_id": "r1_300_200", "node_id": "valve_2", "kind": "node",
         "text": "10LAC20AA101", "origin": "operator"},
    ],
}


def _model(tmp_path):
    p = tmp_path / "graph_validated.json"
    p.write_text(json.dumps(GRAPH, ensure_ascii=False), encoding="utf-8")
    m = GraphDataModel()
    assert m.load(str(p))
    return m, p


def test_tombstone_binding_is_not_visible(tmp_path):
    m, _ = _model(tmp_path)
    assert [b["block_id"] for b in m.bindings] == ["r1_100_100"]


def test_tombstone_binding_survives_save(tmp_path):
    m, p = _model(tmp_path)
    out = tmp_path / "out.json"
    assert m.save(str(out))
    saved = json.loads(out.read_text(encoding="utf-8"))
    assert sorted(b["block_id"] for b in saved["bindings"]) == [
        "r1_100_100", "r1_300_200"]


def test_removed_node_drops_its_hidden_binding_and_undo_restores_it(tmp_path):
    m, _ = _model(tmp_path)
    snap = m.snapshot()
    m.remove_node("valve_2")
    assert not [b for b in m.all_bindings() if b.get("node_id") == "valve_2"]
    m.restore(snap)
    assert [b["block_id"] for b in m.bindings] == ["r1_100_100"]
    assert sorted(b["block_id"] for b in m.all_bindings()) == [
        "r1_100_100", "r1_300_200"]
