# -*- coding: utf-8 -*-
"""Вкладка привязки: правка оператора помечена, предупреждение прогона видно.

Починка ревью п. 23, дефекты 2 и 3 — дверь вкладки (настоящий загрузчик и
живой `_save_binding`; ядро правил — `tests/test_text_binding_operator_edits.py`).

  2. исправленный оператором текст уходит в граф с `edited: true`,
     нетронутый блок — без пометки; повторный прогон после такого
     сохранения текст оператора не откатывает;
  3. прогон, не подтвердивший подпись с привязкой оператора, оставил
     `attention` — вкладка при открытии показывает его оператору (диалог +
     строка), а сохранение снимает показанное.
"""
import copy
import json
import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest                                                    # noqa: E402

pytest.importorskip("PySide6")

from modules.graph.core import text_binding as tb               # noqa: E402
from modules.graph_to_fxml import build_node_kks_map            # noqa: E402
from tests.ui.test_binding_tab_download_failure import (         # noqa: E402,F401
    FakeAPI, _graph, dialogs, open_tab, qapp, raster,
)

RUN1 = [
    {"bbox": [20.0, 20.0, 70.0, 32.0], "text": "10LAC1OAP001",
     "confidence": 0.6},
    {"bbox": [120.0, 20.0, 190.0, 32.0], "text": "10LAB20 AA101",
     "confidence": 0.8},
]
SPLIT = [RUN1[0],
         {"bbox": [120.0, 20.0, 150.0, 32.0], "text": "10LAB20",
          "confidence": 0.8},
         {"bbox": [156.0, 20.0, 190.0, 32.0], "text": "AA1O1",
          "confidence": 0.8}]
# Разрез с ошибкой чтения: склейка кусков ("10LAB20 AA1O1") не равна тексту
# оператора — прогон подпись не подтвердил. Чистый разрез, склейка которого
# даёт ровно текст оператора, предупреждения не даёт (red-team 07.12).


def _api(raster, graph):
    ocr = json.dumps({"target": RUN1, "secondary": []}).encode()
    return FakeAPI({"original_image": raster, "ocr_result": ocr,
                    "graph_validated": json.dumps(graph).encode()})


def _sheet():
    g = _graph(2)
    tb.merge_run(g, copy.deepcopy(RUN1))
    return g


def _saved(api):
    return json.loads(api.blobs["graph_validated"])


def test_tab_marks_operator_text_fix_and_rerun_keeps_it(open_tab, raster,
                                                        dialogs):
    g = _sheet()
    api = _api(raster, g)
    tab = open_tab(api)
    ed = tab.editor
    i = next(k for k, b in enumerate(ed._ocr_blocks)
             if b["text"] == "10LAC1OAP001")
    bid = ed._ocr_blocks[i]["id"]
    ed._ocr_blocks[i]["text"] = "10LAC10AP001"
    tab._saved = False
    assert tab._save_binding() is True

    out = _saved(api)
    fixed = next(b for b in out["text_blocks"] if b["id"] == bid)
    assert fixed[tb.EDITED_KEY] is True
    other = next(b for b in out["text_blocks"] if b["id"] != bid)
    assert tb.EDITED_KEY not in other

    tb.merge_run(out, list(reversed(copy.deepcopy(RUN1))))   # повторный OCR
    assert next(b for b in out["text_blocks"]
                if b["id"] == bid)["text"] == "10LAC10AP001"


def test_tab_shows_rerun_attention_and_save_clears_it(open_tab, raster,
                                                      dialogs):
    g = _sheet()
    blk = next(b for b in g["text_blocks"] if b["text"] == "10LAB20 AA101")
    g["bindings"] = [tb.make_binding(blk["id"], node_id="n1",
                                     text=blk["text"])]
    tb.merge_run(g, copy.deepcopy(SPLIT))          # разрезал и ошибся
    assert build_node_kks_map(g) == {"n1": "10LAB20 AA101"}

    api = _api(raster, g)
    tab = open_tab(api)

    assert len(dialogs) == 1
    title, text = dialogs[0]
    assert "проверьте" in title.lower()
    assert "10LAB20 AA101" in text and "n1" in text
    assert "не подтвердил" in tab.status_label.text()
    # Привязка оператора в редакторе (а не в отложенных) — узел привязан.
    assert any(b.get("node_id") == "n1" for b in tab.editor._bindings)

    tab._saved = False
    assert tab._save_binding() is True
    out = _saved(api)
    assert tb.attention(out) == []
    assert build_node_kks_map(out) == {"n1": "10LAB20 AA101"}
