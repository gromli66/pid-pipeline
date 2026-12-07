# -*- coding: utf-8 -*-
"""Две двери записи привязки пишут одинаково (п. 23 плана, Ф1-Д.2).

Дверь 1 — вкладка «Привязка подписей» (`OcrBindingTab._save_binding`, живой
путь сохранения с подставным сервером). Дверь 2 — OCR-слой «Ручной правки»
(`GraphDataModel`, через который пишет `OcrLayerMixin`). Одно и то же
действие оператора — привязать подпись к узлу и удалить другую подпись — на
одном и том же листе v3 обязано дать один и тот же граф.

До правки вкладка перенумеровывала блоки в `block_{i+1}` (id переставали
совпадать с id листа) и выбрасывала удалённый блок, а OCR-слой выбрасывал
его тоже — следующий прогон OCR вернул бы его дублем.
"""
import copy
import json
import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest                                              # noqa: E402

pytest.importorskip("PySide6")

from modules.graph.core import canvas_state, text_binding as tb  # noqa: E402
from tests.ui.test_ocr_save_failure_is_visible import (    # noqa: E402,F401
    FakeAPI, qapp, dialogs,
)

UID = "0d000000-1111-2222-3333-444455556666"

RUN1 = [
    {"bbox": [100, 100, 180, 114], "text": "10LAC10AP001", "confidence": 0.9},
    {"bbox": [300, 200, 380, 214], "text": "10LAC20AA101", "confidence": 0.8},
    {"bbox": [500, 300, 560, 314], "text": "10LAC30BB001", "confidence": 0.7},
]


def _sheet():
    g = {"nodes": [{"id": "pump_1", "class_name": "nasos",
                    "centroid": [107.0, 140.0],
                    "bbox": [120.0, 90.0, 160.0, 125.0]}],
         "links": [], "bindings": []}
    tb.merge_run(g, RUN1)
    return g


def _ids(g):
    return {b["text"]: b["id"] for b in g["text_blocks"]}


@pytest.fixture
def tab(qapp, monkeypatch):
    from ui.tabs.ocr_binding_tab import OcrBindingTab

    monkeypatch.setattr(OcrBindingTab, "_start_download", lambda self: None)
    api = FakeAPI()
    t = OcrBindingTab(UID, "двери", api)
    yield t, api
    t.cleanup()


def _load_like_the_tab(t, graph):
    """Состояние после боевой загрузки из графа (`_on_artifacts_ready`)."""
    t._graph_data = copy.deepcopy(graph)
    blocks, bindings, deferred = tb.editor_view(t._graph_data)
    t._deferred_bindings = deferred
    t._text_legacy = not tb.is_v3(t._graph_data)
    ed = t.editor
    ed._ocr_blocks = blocks
    ed._bindings = bindings
    ed._diameter_marks = []
    ed._kks_bindings = []
    ed._validation_results = []
    t._classifications = []
    t._saved = False


def test_tab_and_ocr_layer_write_the_same_graph(tab, dialogs):
    from ui.editors.graph_data import GraphDataModel

    t, api = tab
    g = _sheet()
    ids = _ids(g)
    a_id, c_id = ids["10LAC10AP001"], ids["10LAC30BB001"]

    # Дверь 1: вкладка.
    _load_like_the_tab(t, g)
    ed = t.editor
    ia = next(i for i, b in enumerate(ed._ocr_blocks) if b["id"] == a_id)
    ic = next(i for i, b in enumerate(ed._ocr_blocks) if b["id"] == c_id)
    ed._bindings.append({"ocr_block_idx": ia, "node_id": "pump_1",
                         "text": "10LAC10AP001",
                         "bbox": ed._ocr_blocks[ia]["bbox"]})
    ed._ocr_blocks[ic]["merged_into"] = -1
    assert t._save_binding() is True
    door1 = api.uploads["graph"]

    # Дверь 2: OCR-слой ручной правки.
    m = GraphDataModel()
    m.text_blocks = copy.deepcopy(g["text_blocks"])
    m.bindings = copy.deepcopy(g["bindings"])
    m.set_binding(tb.make_binding(a_id, node_id="pump_1",
                                  text="10LAC10AP001"))
    m.remove_text_block(c_id)

    norm = (lambda bl: sorted(json.dumps(b, sort_keys=True) for b in bl))
    assert norm(door1["bindings"]) == norm(m.bindings)
    assert norm(door1["text_blocks"]) == norm(m.text_blocks)
    assert _ids(door1) == ids                       # без перенумерации
    assert door1["text_binding"]["version"] == 3    # формат не потерян
    gone = next(b for b in door1["text_blocks"] if b["id"] == c_id)
    assert gone["deleted"] == {"by": "operator"}
    assert canvas_state.text_projection_sha(door1) == \
        canvas_state.text_projection_sha(
            dict(g, text_blocks=m.text_blocks, bindings=m.bindings))


def test_tab_keeps_operator_binding_on_ocr_deleted_block(tab, dialogs):
    """Привязка оператора на надгробии (`deleted.by = ocr`) в редактор
    не идёт (узел не должен выглядеть привязанным к невидимой подписи), но
    из графа сохранением вкладки не пропадает.

    С ревью Fable R3 прогон такой блок больше не хоронит (см. ниже), так что
    надгробие с привязкой оператора — лист, записанный до правки."""
    t, api = tab
    g = _sheet()
    a_id = _ids(g)["10LAC10AP001"]
    g["bindings"] = [tb.make_binding(a_id, node_id="pump_1",
                                     text="10LAC10AP001")]
    tb.tombstone(next(b for b in g["text_blocks"] if b["id"] == a_id),
                 tb.DELETED_BY_OCR, 2)
    _load_like_the_tab(t, g)
    assert t.editor._bindings == []
    assert t._save_binding() is True
    out = api.uploads["graph"]
    assert out["bindings"] == g["bindings"]
    assert next(b for b in out["text_blocks"]
                if b["id"] == a_id)["deleted"]["by"] == "ocr"


def test_tab_shows_operator_binding_on_block_missed_by_rerun(tab, dialogs):
    """Ревью Fable R3: блок с привязкой оператора, не найденный прогоном,
    остаётся живым — привязка видна во вкладке и сохраняется."""
    t, api = tab
    g = _sheet()
    a_id = _ids(g)["10LAC10AP001"]
    g["bindings"] = [tb.make_binding(a_id, node_id="pump_1",
                                     text="10LAC10AP001")]
    tb.merge_run(g, RUN1[1:])                       # блок пропал
    _load_like_the_tab(t, g)
    assert [b["node_id"] for b in t.editor._bindings] == ["pump_1"]
    assert t._save_binding() is True
    out = api.uploads["graph"]
    assert out["bindings"] == g["bindings"]
    kept = next(b for b in out["text_blocks"] if b["id"] == a_id)
    assert kept["merged_into"] is None and "deleted" not in kept


# ───────── ревью Fable R2-2: обе двери помечают правку оператора ─────────

def _rerun_same(graph):
    """Повторный прогон OCR, видящий лист как первый (рамка ±1 px)."""
    run = copy.deepcopy(RUN1)
    run[0]["bbox"] = [100, 100, 181, 114]
    g = copy.deepcopy(graph)
    tb.merge_run(g, run)
    return g


def test_tab_text_edit_survives_rerun(tab, dialogs, monkeypatch):
    import ui.editors.ocr_binding_editor as obe

    t, api = tab
    g = _sheet()
    a_id = _ids(g)["10LAC10AP001"]
    _load_like_the_tab(t, g)
    ed = t.editor
    ia = next(i for i, b in enumerate(ed._ocr_blocks) if b["id"] == a_id)
    monkeypatch.setattr(obe.QInputDialog, "getText",
                        staticmethod(lambda *a, **k: ("10LAC10AP002", True)))
    ed._edit_text(ia)
    assert t._save_binding() is True
    out = _rerun_same(api.uploads["graph"])
    assert next(b for b in out["text_blocks"]
                if b["id"] == a_id)["text"] == "10LAC10AP002"


def test_tab_frame_move_survives_rerun(tab, dialogs):
    t, api = tab
    g = _sheet()
    a_id = _ids(g)["10LAC10AP001"]
    _load_like_the_tab(t, g)
    ed = t.editor
    ia = next(i for i, b in enumerate(ed._ocr_blocks) if b["id"] == a_id)
    ed._drag_origin_bbox = list(ed._ocr_blocks[ia]["bbox"])
    ed._drag_offset = (0.0, 0.0)
    ed._commit_drag_pos(ia, 150.0, 117.0)           # центр сдвинут на +10/+10
    moved = list(ed._ocr_blocks[ia]["bbox"])
    assert t._save_binding() is True
    out = _rerun_same(api.uploads["graph"])
    assert next(b for b in out["text_blocks"]
                if b["id"] == a_id)["bbox"] == moved


class _LayerStub:
    """Поверхность `OcrLayerMixin`, нужная правке текста и перемещению."""

    def __init__(self, model):
        self.model = model

    def _ocr_push_snapshot(self, _label):
        return object()

    def _ocr_commit(self, _cmd):
        pass

    def refresh_ocr_layer(self):
        pass

    def _redraw_all(self):
        pass

    def update_status(self, _msg):
        pass


def test_ocr_layer_text_edit_and_move_survive_rerun(qapp, monkeypatch):
    import ui.editors.ocr_layer_mixin as olm
    from PySide6.QtWidgets import QInputDialog
    from ui.editors.graph_data import GraphDataModel

    g = _sheet()
    ids = _ids(g)
    a_id, b_id = ids["10LAC10AP001"], ids["10LAC20AA101"]
    m = GraphDataModel()
    m.text_blocks = copy.deepcopy(g["text_blocks"])
    m.bindings = []
    stub = _LayerStub(m)
    monkeypatch.setattr(QInputDialog, "getText",
                        staticmethod(lambda *a, **k: ("10LAC10AP002", True)))
    olm.OcrLayerMixin.edit_ocr_block_text(stub, a_id)
    olm.OcrLayerMixin.move_ocr_block(stub, b_id, 310.0, 210.0)
    out = _rerun_same(dict(g, text_blocks=m.text_blocks, bindings=m.bindings))
    by_id = {b["id"]: b for b in out["text_blocks"]}
    assert by_id[a_id]["text"] == "10LAC10AP002"
    assert by_id[b_id]["bbox"] == [310.0, 210.0, 390.0, 224.0]
