# -*- coding: utf-8 -*-
"""Независимая проверка починки ревью 07.12 (road/sw-fd2) — сквозь файл графа.

Стенды ветки гоняют `text_binding.merge_run` в памяти. Здесь — тот же путь, что
на сервере: правка дверью вкладки (`editor_view` → `graph_text_layer`) →
запись через одну точку `graph_store.write_graph` → повторный OCR слиянием
`merge_ocr_result_into_graph(new_run=True)` (как конец OCR-таска) →
`generate_fxml` по графу с диска.

Сценарии из ревью:
  1. сохранение вкладки со старой ревизией после повторного OCR — отказ,
     файл не тронут;
  2. правка текста оператором переживает повторный OCR;
  3. KKS привязки оператора переживает разрезание блока и попадает в FXML.
"""
import copy
import json
import os

import pytest

from app.services import graph_store
from app.services.ocr_graph_merge import merge_ocr_result_into_graph
from modules.graph.core import text_binding as tb
from modules.graph_to_fxml import generate_fxml

FIXTURE = os.path.join(os.path.dirname(__file__), "fixtures", "graph", "d74eb9f1.json")

#: Прогон №1: подпись узла (будет привязана) и подпись с ошибкой распознавания.
RUN1 = [
    {"bbox": [1600, 40, 1700, 54], "text": "10LAB20 AA1O1", "confidence": 0.8},
    {"bbox": [400, 600, 480, 614], "text": "10LAC1OAP001", "confidence": 0.6},
]
#: Прогон №2 в ДРУГОМ порядке: подпись узла разрезана и прочитана иначе,
#: ошибочная подпись прочитана с той же ошибкой.
RUN2 = [
    {"bbox": [400, 600, 480, 614], "text": "10LAC1OAP001", "confidence": 0.6},
    {"bbox": [1652, 40, 1700, 54], "text": "AA1O1", "confidence": 0.5},
    {"bbox": [1600, 40, 1646, 54], "text": "10LAB2O", "confidence": 0.5},
]
KKS = "10LAB20AA101"
FIXED = "10LAC10AP001"


def _ocr_file(tmp_path, name, blocks):
    p = tmp_path / name
    p.write_text(json.dumps({"target": blocks, "secondary": []}), encoding="utf-8")
    return p


@pytest.fixture
def sheet(tmp_path):
    with open(FIXTURE, encoding="utf-8") as f:
        g = json.load(f)
    g["text_blocks"], g["bindings"] = [], []
    gp = tmp_path / "graph" / "graph_validated.json"
    graph_store.write_graph(gp, g)
    assert merge_ocr_result_into_graph(gp, _ocr_file(tmp_path, "r1.json", RUN1),
                                       new_run=True) == 2
    return gp


def _tab_save(gp):
    """Вкладка открыла граф (ревизия r), оператор исправил текст и привязал
    подпись к узлу; сохранение — `If-Match: r`. -> ревизия вкладки до записи."""
    g = graph_store.read_graph(gp)
    rev = graph_store.revision_of(g)
    blocks, bindings, deferred = tb.editor_view(g)
    baseline = tb.edit_baseline(blocks)
    for i, b in enumerate(blocks):
        if b["text"] == "10LAC1OAP001":
            b["text"] = FIXED
        if b["text"] == "10LAB20 AA1O1":
            b["text"] = KKS
            # привязка в формате редактора вкладки (индекс блока, origin operator)
            bindings.append({"ocr_block_idx": i, "node_id": "node_3", "text": KKS,
                             "bbox": b["bbox"], "origin": "operator"})
    text_blocks, out_bindings, _active, _ = tb.graph_text_layer(
        blocks, bindings, deferred=deferred, baseline=baseline)
    g["text_blocks"], g["bindings"] = text_blocks, out_bindings
    graph_store.write_graph(gp, g, base_revision=rev)
    return rev


def _kks_of(xml, node_id):
    import re
    for m in re.finditer(r"<[^>]*\bid=\"([^\"]+)\"[^>]*>", xml):
        if m.group(1).endswith(node_id) and 'kks="' in m.group(0):
            return re.search(r'kks="([^"]*)"', m.group(0)).group(1)
    return None


def test_stale_tab_save_after_rerun_is_refused(sheet, tmp_path):
    g = graph_store.read_graph(sheet)
    stale_rev = graph_store.revision_of(g)
    # Пока вкладка открыта — повторный OCR (конец OCR-таска).
    assert merge_ocr_result_into_graph(sheet, _ocr_file(tmp_path, "r2.json", RUN2),
                                       new_run=True) > 0
    before = sheet.read_bytes()
    g["text_blocks"] = []                      # вкладка затёрла бы прогон №2
    with pytest.raises(graph_store.RevisionConflict):
        graph_store.write_graph(sheet, g, base_revision=stale_rev)
    assert sheet.read_bytes() == before


def test_operator_text_fix_survives_rerun(sheet, tmp_path):
    _tab_save(sheet)
    merge_ocr_result_into_graph(sheet, _ocr_file(tmp_path, "r2.json", RUN2), new_run=True)
    g = graph_store.read_graph(sheet)
    live = [b["text"] for b in g["text_blocks"] if not tb.is_deleted(b)]
    assert FIXED in live
    assert "10LAC1OAP001" not in live


def test_operator_kks_survives_split_and_reaches_fxml(sheet, tmp_path):
    _tab_save(sheet)
    assert _kks_of(generate_fxml(graph_store.read_graph(sheet)), "node_3") == KKS

    merge_ocr_result_into_graph(sheet, _ocr_file(tmp_path, "r2.json", RUN2), new_run=True)
    g = graph_store.read_graph(sheet)
    assert _kks_of(generate_fxml(copy.deepcopy(g)), "node_3") == KKS
    # Куски разреза не легли дублями поверх подписи оператора, а прогон,
    # прочитавший её иначе, виден оператору.
    live = [b["text"] for b in g["text_blocks"] if not tb.is_deleted(b)]
    assert "10LAB2O" not in live and "AA1O1" not in live
    assert [a["reason"] for a in tb.attention(g)] == [tb.ATTN_NOT_CONFIRMED]
