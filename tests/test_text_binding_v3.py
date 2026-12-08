# -*- coding: utf-8 -*-
"""Привязка v3 с устойчивыми id (п. 23 плана работ, Ф1-Д.2).

Дефект. id текстового блока был ПОЗИЦИОННЫМ — `block_N` по порядку выдачи
OCR (`app/services/ocr_graph_merge.py`), а вкладка привязки при каждом
сохранении перенумеровывала блоки заново. Повторный прогон OCR отдаёт блоки
в другом порядке, и привязка оператора `{block_id: "block_2", node_id: ...}`
молча указывала на ЧУЖУЮ подпись: KKS уезжал на соседний элемент.

Клетки (каждая красная до правки):
  1. повторный прогон с другим порядком -> привязки на местах;
  2. блок, пропавший из нового прогона, помечен, а не выброшен;
  3. старый файл (позиционные id) читается без потери привязок оператора,
     а повторный OCR на нём запрещён — сервером;
  4. хеш текста холста не меняется от новых полей (иначе текст
     переимпортировался бы на ВСЕХ холстах);
  5. обе двери (вкладка привязки и OCR-слой ручной правки) пишут одинаково.
Red-team: два прогона подряд, совпавшие рамки двух блоков, сдвиг на 1 px.
"""
import asyncio
import copy
import json
import uuid

import pytest

from app.core.errors import OcrRerunBlockedError
from app.services.ocr_graph_merge import merge_ocr_result_into_graph
from modules.graph.core import canvas_state, text_binding as tb

# ───────────────────────────── данные ─────────────────────────────

NODES = [{"id": "pump_1"}, {"id": "valve_2"}, {"id": "tank_3"}]

RUN1 = [
    {"bbox": [100, 100, 180, 114], "text": "10LAC10AP001", "confidence": 0.9},
    {"bbox": [300, 200, 380, 214], "text": "10LAC20AA101", "confidence": 0.8},
    {"bbox": [500, 300, 560, 314], "text": "10LAC30BB001", "confidence": 0.7},
]


def _ocr(blocks):
    return {"target": copy.deepcopy(blocks), "secondary": []}


def _write(path, obj):
    path.write_text(json.dumps(obj, ensure_ascii=False), encoding="utf-8")


def _read(path):
    return json.loads(path.read_text(encoding="utf-8"))


def _run(tmp_path, graph_path, blocks, name):
    p = tmp_path / f"{name}.json"
    _write(p, _ocr(blocks))
    return merge_ocr_result_into_graph(graph_path, p, new_run=True)


def _block_by_text(graph, text):
    hits = [b for b in graph["text_blocks"] if b["text"] == text]
    assert len(hits) == 1, (text, graph["text_blocks"])
    return hits[0]


def _bound_text(graph, node_id):
    """Текст БЛОКА, на который сейчас указывает привязка узла."""
    byid = {b["id"]: b for b in graph["text_blocks"]}
    (bnd,) = [b for b in graph["bindings"] if b.get("node_id") == node_id]
    return byid[bnd["block_id"]]["text"]


@pytest.fixture
def sheet(tmp_path):
    """Лист после первого прогона OCR + привязки оператора к двум узлам."""
    gp = tmp_path / "graph_validated.json"
    _write(gp, {"nodes": NODES, "links": []})
    assert _run(tmp_path, gp, RUN1, "ocr1") == 3
    g = _read(gp)
    a = _block_by_text(g, "10LAC10AP001")
    b = _block_by_text(g, "10LAC20AA101")
    g["bindings"] = [
        tb.make_binding(a["id"], node_id="pump_1", text=a["text"]),
        tb.make_binding(b["id"], node_id="valve_2", text=b["text"]),
    ]
    _write(gp, g)
    return gp


# ───────────────────── 1. повторный прогон, другой порядок ─────────────────────

def test_rerun_in_another_order_keeps_bindings_in_place(tmp_path, sheet):
    before = _read(sheet)
    ids_before = {b["text"]: b["id"] for b in before["text_blocks"]}

    run2 = list(reversed(copy.deepcopy(RUN1)))      # другой порядок выдачи
    run2[0]["confidence"] = 0.95                    # и другой результат
    assert _run(tmp_path, sheet, run2, "ocr2") == 3

    g = _read(sheet)
    assert tb.current_run(g) == 2
    assert {b["text"]: b["id"] for b in g["text_blocks"]} == ids_before
    assert _bound_text(g, "pump_1") == "10LAC10AP001"
    assert _bound_text(g, "valve_2") == "10LAC20AA101"
    assert all(b["origin"] == tb.ORIGIN_OPERATOR for b in g["bindings"])


def test_id_is_place_on_sheet_plus_run():
    g = {"text_blocks": []}
    tb.merge_run(g, RUN1)
    ids = sorted(b["id"] for b in g["text_blocks"])
    assert ids == ["r1_100_100_180_114", "r1_300_200_380_214",
                   "r1_500_300_560_314"]
    # Новый блок второго прогона получает номер СВОЕГО прогона.
    tb.merge_run(g, RUN1 + [{"bbox": [700, 50, 760, 64], "text": "DN100"}])
    assert _block_by_text(g, "DN100")["id"] == "r2_700_50_760_64"


# ───────────────────── 2. удалённый блок помечен ─────────────────────

def test_vanished_block_is_marked_not_dropped(tmp_path, sheet):
    g = _read(sheet)
    c = _block_by_text(g, "10LAC30BB001")
    g["bindings"].append(tb.make_binding(
        c["id"], node_id="tank_3", text=c["text"], origin=tb.ORIGIN_AUTO))
    a = _block_by_text(g, "10LAC10AP001")
    _write(sheet, g)

    # Второй прогон не видит ни привязанный оператором блок, ни блок с
    # авто-привязкой.
    _run(tmp_path, sheet, [RUN1[1]], "ocr2")
    g = _read(sheet)

    assert len(g["text_blocks"]) == 3               # ничего не выброшено
    gone_c = next(b for b in g["text_blocks"] if b["id"] == c["id"])
    assert gone_c["merged_into"] == -1              # читатели его фильтруют
    assert gone_c["deleted"] == {"by": "ocr", "run": 2}
    # Блок с привязкой оператора не хоронится (ревью Fable R3): иначе KKS
    # пропал бы из выгрузки, а редактор показывал бы его по-прежнему.
    kept_a = next(b for b in g["text_blocks"] if b["id"] == a["id"])
    assert kept_a["merged_into"] is None and "deleted" not in kept_a
    # Привязка оператора — в файле; авто-привязка снята.
    assert any(b["block_id"] == a["id"] for b in g["bindings"])
    assert not any(b["block_id"] == c["id"] for b in g["bindings"])
    assert sorted(b["node_id"] for b in tb.live_bindings(g)) == [
        "pump_1", "valve_2"]
    # Оператору — предупреждение в заголовке листа (починка ревью п. 23).
    assert [x["block_id"] for x in tb.attention(g)] == [a["id"]]

    # Блок вернулся в следующем прогоне — id прежний, предупреждение снято.
    _run(tmp_path, sheet, RUN1, "ocr3")
    g = _read(sheet)
    back = next(b for b in g["text_blocks"] if b["id"] == a["id"])
    assert back["merged_into"] is None and "deleted" not in back
    assert _bound_text(g, "pump_1") == "10LAC10AP001"
    assert tb.attention(g) == []


def test_operator_deleted_block_does_not_come_back(tmp_path, sheet):
    g = _read(sheet)
    c = _block_by_text(g, "10LAC30BB001")
    tb.tombstone(c, tb.DELETED_BY_OPERATOR)
    _write(sheet, g)
    _run(tmp_path, sheet, list(reversed(RUN1)), "ocr2")
    g = _read(sheet)
    assert len(g["text_blocks"]) == 3               # без дубля
    again = next(b for b in g["text_blocks"] if b["id"] == c["id"])
    assert again["deleted"]["by"] == "operator"


def test_manual_block_survives_rerun(tmp_path, sheet):
    g = _read(sheet)
    g["text_blocks"].append({"id": tb.manual_block_id([10, 10, 50, 22]),
                             "bbox": [10, 10, 50, 22], "text": "РУЧНОЙ",
                             "confidence": 1, "source": "manual",
                             "merged_into": None})
    _write(sheet, g)
    _run(tmp_path, sheet, RUN1[:1], "ocr2")
    manual = _block_by_text(_read(sheet), "РУЧНОЙ")
    assert manual["merged_into"] is None and "deleted" not in manual


# ───────────────────── 3. старый файл ─────────────────────

def _legacy_graph():
    return {
        "nodes": NODES, "links": [],
        "text_blocks": [
            {"id": f"block_{i + 1}", "bbox": b["bbox"], "text": b["text"],
             "confidence": b["confidence"], "source": "target",
             "merged_into": None}
            for i, b in enumerate(RUN1)],
        "bindings": [
            {"block_id": "block_2", "node_id": "valve_2", "kind": "node",
             "text": "10LAC20AA101"},
            {"block_id": "block_3", "edge_key": "pump_1|valve_2",
             "kind": "edge", "text": "10LAC30BB001"},
        ],
    }


def test_legacy_file_reads_without_losing_operator_bindings():
    g = _legacy_graph()
    assert tb.format_of(g) == "legacy"
    blocks, bindings, deferred = tb.editor_view(g)
    assert [b["id"] for b in blocks] == ["block_1", "block_2", "block_3"]
    assert deferred == []
    # Оператор удаляет первый блок — до v3 вкладка перенумеровывала
    # остальные, и привязки съезжали на соседей.
    blocks[0]["merged_into"] = -1
    text_blocks, out, _active, _ = tb.graph_text_layer(
        blocks, bindings, legacy=True)
    assert [b["id"] for b in text_blocks] == ["block_2", "block_3"]
    g2 = dict(g, text_blocks=text_blocks, bindings=out)
    assert _bound_text(g2, "valve_2") == "10LAC20AA101"
    assert {b["block_id"]: b["origin"] for b in out} == {
        "block_2": "operator", "block_3": "operator"}
    assert tb.format_of(g2) == "legacy"             # формат не подменён


def test_legacy_sheet_with_operator_edits_refuses_rerun(tmp_path):
    gp = tmp_path / "graph_validated.json"
    legacy = _legacy_graph()
    _write(gp, legacy)
    assert tb.legacy_rerun_blocked(legacy)
    # п. 23 (08.12): не «слили 0» (зелёный этап без текста), а отказ стадии.
    with pytest.raises(OcrRerunBlockedError):
        _run(tmp_path, gp, list(reversed(RUN1)), "ocr2")
    assert _read(gp) == legacy                      # граф не тронут
    with pytest.raises(tb.LegacyRerunBlocked):
        tb.merge_run(copy.deepcopy(legacy), RUN1)


def test_legacy_sheet_without_edits_migrates(tmp_path):
    gp = tmp_path / "graph_validated.json"
    legacy = _legacy_graph()
    legacy["bindings"] = []
    _write(gp, legacy)
    assert tb.legacy_rerun_blocked(legacy) is None
    # Страховка «Проверки схемы» (без нового прогона) старый лист не трогает.
    p = tmp_path / "ocr_old.json"
    _write(p, _ocr(RUN1))
    assert merge_ocr_result_into_graph(gp, p) == 0
    assert _read(gp) == legacy
    # Новый прогон переводит в v3.
    assert _run(tmp_path, gp, RUN1, "ocr2") == 3
    assert tb.is_v3(_read(gp))


class _Res:
    def __init__(self, obj):
        self._obj = obj

    def scalar_one_or_none(self):
        return self._obj


class _DB:
    """Поверхность AsyncSession для `/ocr/start` и `/ocr/status`."""

    def __init__(self, diagram, graph_art):
        self.diagram, self.graph_art = diagram, graph_art
        self.deleted, self.commits = [], 0

    async def execute(self, stmt):
        from app.models import ArtifactType, Diagram
        if stmt.column_descriptions[0]["entity"] is Diagram:
            return _Res(self.diagram)
        kind = stmt.compile().params.get("artifact_type_1")
        if kind == ArtifactType.GRAPH_VALIDATED:
            return _Res(self.graph_art)
        return _Res(None)

    async def delete(self, obj):
        self.deleted.append(obj)

    def add(self, obj):
        # Строка стадии на постановке (`stage_busy.note_dispatched`).
        self.added = getattr(self, "added", []) + [obj]

    async def commit(self):
        self.commits += 1


def _server(tmp_path, monkeypatch, graph):
    from types import SimpleNamespace

    import app.api.ocr as api_ocr
    from app.models import DiagramStatus

    _write(tmp_path / "graph_validated.json", graph)
    monkeypatch.setattr(api_ocr, "StorageService",
                        lambda: SimpleNamespace(base_path=tmp_path))
    diagram = SimpleNamespace(status=DiagramStatus.OCR_BOUND,
                              error_message=None, error_stage=None)
    art = SimpleNamespace(file_path="graph_validated.json")
    return api_ocr, _DB(diagram, art)


def test_server_refuses_ocr_restart_on_legacy_sheet(tmp_path, monkeypatch):
    from fastapi import HTTPException

    api_ocr, db = _server(tmp_path, monkeypatch, _legacy_graph())
    uid = uuid.uuid4()
    status = asyncio.run(api_ocr.get_ocr_status(uid, db))
    assert "старом формате" in status["rerun_blocked"]
    with pytest.raises(HTTPException) as exc:
        asyncio.run(api_ocr.start_ocr(uid, db))
    assert exc.value.status_code == 409
    assert "старом формате" in exc.value.detail
    assert db.deleted == []                         # OCR_RESULT не снесён


def test_server_allows_ocr_restart_on_v3_sheet(tmp_path, monkeypatch):
    g = {"nodes": NODES, "links": [], "bindings": []}
    tb.merge_run(g, RUN1)
    api_ocr, db = _server(tmp_path, monkeypatch, g)
    status = asyncio.run(api_ocr.get_ocr_status(uuid.uuid4(), db))
    assert status["rerun_blocked"] is None


# ───────────────────── 4. хеш текста холста ─────────────────────

def test_canvas_text_hash_ignores_new_fields():
    legacy = _legacy_graph()
    sha = canvas_state.text_projection_sha(legacy)

    # Старый файл, прочитанный и сохранённый вкладкой без правок.
    blocks, bindings, deferred = tb.editor_view(legacy)
    text_blocks, out, _a, _m = tb.graph_text_layer(
        blocks, bindings, deferred=deferred, legacy=True)
    resaved = dict(legacy, text_blocks=text_blocks, bindings=out)
    assert all("origin" in b for b in resaved["bindings"])
    assert canvas_state.text_projection_sha(resaved) == sha

    # Заголовок формата (номер прогона) в хеш не входит.
    assert canvas_state.text_projection_sha(
        dict(legacy, text_binding={"version": 3, "ocr_run": 7})) == sha


def test_canvas_text_hash_tombstone_equals_removal():
    g = {"nodes": NODES, "links": [], "bindings": []}
    tb.merge_run(g, RUN1)
    gone = _block_by_text(g, "10LAC30BB001")
    removed = dict(g, text_blocks=[b for b in g["text_blocks"]
                                   if b is not gone])
    tb.tombstone(gone, tb.DELETED_BY_OPERATOR)
    assert canvas_state.text_projection_sha(g) == \
        canvas_state.text_projection_sha(removed)


def test_identical_rerun_does_not_touch_canvas_hash(tmp_path, sheet):
    sha = canvas_state.text_projection_sha(_read(sheet))
    _run(tmp_path, sheet, list(reversed(RUN1)), "ocr2")
    assert canvas_state.text_projection_sha(_read(sheet)) == sha


# ───────────────────── 5. обе двери пишут одинаково ─────────────────────

def test_both_doors_write_the_same_binding_and_tombstone():
    """Одно и то же действие оператора — одна и та же запись в графе.

    Дверь 1: вкладка «Привязка подписей» (индексы редактора -> граф).
    Дверь 2: OCR-слой ручной правки (`GraphDataModel` под `OcrLayerMixin`).
    Действие: привязать подпись к узлу и удалить другую подпись.
    """
    pytest.importorskip("PySide6")
    from ui.editors.graph_data import GraphDataModel

    g = {"nodes": NODES, "links": [], "bindings": []}
    tb.merge_run(g, RUN1)
    a = _block_by_text(g, "10LAC10AP001")
    c = _block_by_text(g, "10LAC30BB001")

    # Дверь 1.
    blocks, bindings, deferred = tb.editor_view(g)
    ia = next(i for i, b in enumerate(blocks) if b["id"] == a["id"])
    ic = next(i for i, b in enumerate(blocks) if b["id"] == c["id"])
    bindings.append({"ocr_block_idx": ia, "node_id": "pump_1",
                     "text": a["text"], "bbox": a["bbox"]})
    blocks[ic]["merged_into"] = -1
    tab_blocks, tab_bindings, _a, _m = tb.graph_text_layer(
        blocks, bindings, deferred=deferred)

    # Дверь 2.
    m = GraphDataModel()
    m.text_blocks = copy.deepcopy(g["text_blocks"])
    m.set_binding(tb.make_binding(a["id"], node_id="pump_1", text=a["text"]))
    m.remove_text_block(c["id"])

    assert tab_bindings == m.bindings
    norm = (lambda bl: sorted(json.dumps(b, sort_keys=True) for b in bl))
    assert norm(tab_blocks) == norm(m.text_blocks)
    gone = next(b for b in m.text_blocks if b["id"] == c["id"])
    assert gone["deleted"] == {"by": "operator"}


def test_mixin_bind_writes_through_make_binding():
    """`bind_block_at` OCR-слоя кладёт запись `make_binding` (с origin)."""
    pytest.importorskip("PySide6")
    from types import SimpleNamespace

    from ui.editors.graph_data import GraphDataModel
    from ui.editors.ocr_layer_mixin import OcrLayerMixin

    g = {"text_blocks": []}
    tb.merge_run(g, RUN1)
    a = _block_by_text(g, "10LAC10AP001")
    m = GraphDataModel()
    m.text_blocks = copy.deepcopy(g["text_blocks"])
    fake = SimpleNamespace(
        model=m, find_node_at=lambda x, y: "pump_1",
        _attach_binding_position=lambda binding, blk, origin: False,
        refresh_ocr_layer=lambda: None, _redraw_all=lambda: None,
        update_status=lambda msg: None)
    assert OcrLayerMixin.bind_block_at(fake, a["id"], 0, 0)
    assert m.bindings == [tb.make_binding(a["id"], node_id="pump_1",
                                          text=a["text"])]


def test_manual_block_id_is_not_positional():
    pytest.importorskip("PySide6")
    from ui.editors.graph_data import GraphDataModel

    m = GraphDataModel()
    m.text_blocks = [{"id": "block_1", "bbox": [0, 0, 10, 10], "text": "x",
                      "merged_into": None}]
    blk = m.create_text_block([20, 20, 60, 32], text="РУЧНОЙ")
    assert blk["id"] == "m_20_20_60_32"
    assert not tb.is_legacy_id(blk["id"])


# ───────────────────── red-team ─────────────────────

def test_redteam_two_runs_in_a_row(tmp_path, sheet):
    """Тот же результат ещё раз — не прогон; новый — прогон с теми же id."""
    g0 = _read(sheet)
    p = tmp_path / "same.json"
    _write(p, _ocr(list(reversed(RUN1))))
    assert merge_ocr_result_into_graph(sheet, p, new_run=True) == 0
    assert merge_ocr_result_into_graph(sheet, p) == 0     # страховка B
    assert _read(sheet) == g0                       # номер прогона не потрачен

    run2 = copy.deepcopy(RUN1)
    run2[2]["text"] = "10LAC30BB002"                # OCR перечитал подпись
    for name in ("ocr2", "ocr3"):                   # два прогона подряд
        _run(tmp_path, sheet, run2, name)
    g = _read(sheet)
    assert tb.current_run(g) == 2
    assert {b["id"] for b in g["text_blocks"]} == \
        {b["id"] for b in g0["text_blocks"]}
    assert g["bindings"] == g0["bindings"]
    assert _block_by_text(g, "10LAC30BB002")["id"] == \
        _block_by_text(g0, "10LAC30BB001")["id"]


def test_redteam_two_blocks_with_the_same_frame(tmp_path):
    """Совпавшие рамки: суффиксы по содержимому, пары — по тексту."""
    twin = [
        {"bbox": [100, 100, 180, 114], "text": "AAA", "confidence": 0.9},
        {"bbox": [100.2, 99.8, 180.1, 114.3], "text": "BBB",
         "confidence": 0.9},
    ]
    g = {"nodes": NODES, "links": [], "bindings": []}
    tb.merge_run(g, twin)
    ids = {b["text"]: b["id"] for b in g["text_blocks"]}
    assert len(set(ids.values())) == 2              # id уникальны
    g2 = {"nodes": NODES, "links": [], "bindings": []}
    tb.merge_run(g2, list(reversed(twin)))
    assert {b["text"]: b["id"] for b in g2["text_blocks"]} == ids

    g["bindings"] = [tb.make_binding(ids["BBB"], node_id="pump_1",
                                     text="BBB")]
    tb.merge_run(g, list(reversed(copy.deepcopy(twin))))
    assert _bound_text(g, "pump_1") == "BBB"
    assert {b["text"]: b["id"] for b in g["text_blocks"]} == ids


def test_redteam_block_shifted_by_one_pixel(tmp_path, sheet):
    ids = {b["text"]: b["id"] for b in _read(sheet)["text_blocks"]}
    shifted = copy.deepcopy(RUN1)
    for b in shifted:
        b["bbox"] = [v + 1 for v in b["bbox"]]
    _run(tmp_path, sheet, shifted, "ocr2")
    g = _read(sheet)
    assert {b["text"]: b["id"] for b in g["text_blocks"]} == ids
    assert not any(b.get("deleted") for b in g["text_blocks"])
    assert _bound_text(g, "pump_1") == "10LAC10AP001"
    # Блок без привязки оператора берёт рамку нового прогона.
    c = _block_by_text(g, "10LAC30BB001")
    assert c["bbox"] == [501.0, 301.0, 561.0, 315.0]


def test_redteam_bound_block_moved_by_binding_is_still_found(tmp_path, sheet):
    """Привязка двигает рамку к цели — сопоставление идёт по месту из id."""
    g = _read(sheet)
    a = _block_by_text(g, "10LAC10AP001")
    a["bbox"] = [900.0, 900.0, 980.0, 914.0]        # уехал к узлу
    _write(sheet, g)
    _run(tmp_path, sheet, list(reversed(RUN1)), "ocr2")
    g = _read(sheet)
    assert len(g["text_blocks"]) == 3               # без дубля
    a2 = _block_by_text(g, "10LAC10AP001")
    assert a2["id"] == a["id"] and a2["bbox"] == a["bbox"]


def test_tab_raw_ids_match_server_and_block_a_second_merge(tmp_path):
    """Вкладка раздаёт id сырому OCR сама (граф без текста) — тем же правилом,
    что сервер, и с тем же отпечатком: страховка «Проверки схемы» после
    этого не вливает тот же результат поверх правок оператора."""
    from app.services.ocr_graph_merge import ocr_target_blocks

    raw = copy.deepcopy(list(reversed(RUN1)))       # как лежит в ocr_result
    tab_ids = tb.assign_ocr_ids(raw, 1)
    server = {"text_blocks": []}
    tb.merge_run(server, ocr_target_blocks(_ocr(raw)))
    assert sorted(tab_ids) == sorted(b["id"] for b in server["text_blocks"])

    gp = tmp_path / "graph_validated.json"
    g = {"nodes": NODES, "links": [], "bindings": [],
         "text_blocks": [dict(b, id=i, text=b["text"] + " (правка)",
                              merged_into=None)
                         for b, i in zip(raw, tab_ids)],
         "text_binding": {"version": 3, "ocr_run": 1,
                          "ocr_sha": tb.ocr_fingerprint(raw)}}
    _write(gp, g)
    p = tmp_path / "ocr.json"
    _write(p, _ocr(raw))
    assert merge_ocr_result_into_graph(gp, p) == 0
    assert _read(gp) == g


# ───────────────────── ревью Fable (R1–R3): данные оператора ─────────────────────
#
# Принцип: повторный OCR не теряет правок оператора. Сомнение — в пользу
# оператора: старый лист со следами правок вкладки не перепрогоняется, блок
# склейки и блок с привязкой оператора прогон не перезаписывает и не хоронит.

R1_TAB_EDITED = [
    # Текст исправлен во вкладке — источник остался OCR-ный.
    {"id": "block_1", "bbox": [10, 10, 60, 22], "text": "10LAB10 ИСПРАВЛЕНО",
     "confidence": .9, "source": "yolo_surya", "merged_into": None},
    # Нарисован во вкладке (редактор не ставит source -> "unknown").
    {"id": "block_2", "bbox": [200, 10, 260, 22],
     "text": "НАРИСОВАНО ВО ВКЛАДКЕ", "confidence": 1.0, "source": "unknown",
     "merged_into": None},
    # Склейка «A» + «B» во вкладке.
    {"id": "block_3", "bbox": [300, 10, 400, 22], "text": "A B",
     "confidence": .9, "source": "merged", "merged_into": None},
]
R1_OCR = [
    {"bbox": [10, 10, 60, 22], "text": "1OLAB1O", "confidence": .9,
     "source": "yolo_surya"},
    {"bbox": [300, 10, 340, 22], "text": "A", "confidence": .9,
     "source": "yolo_surya"},
    {"bbox": [350, 10, 400, 22], "text": "B", "confidence": .9,
     "source": "yolo_surya"},
    {"bbox": [500, 10, 540, 22], "text": "МУСОР, УДАЛЁННЫЙ ОПЕРАТОРОМ",
     "confidence": .9, "source": "yolo_surya"},
]


def _legacy_raw_graph(raw):
    """Старый лист, как его оставило слияние до v3: block_N по выдаче OCR."""
    return {"nodes": NODES, "links": [], "bindings": [], "text_blocks": [
        {"id": f"block_{i + 1}", "bbox": [float(v) for v in b["bbox"]],
         "text": b["text"], "confidence": float(b["confidence"]),
         "source": b.get("source") or "target", "merged_into": None}
        for i, b in enumerate(raw)]}


def test_fable_r1_legacy_tab_edits_without_bindings_block_rerun(tmp_path):
    """Сценарий ревью: правки вкладки без привязок — прогон их не стирает."""
    gp = tmp_path / "graph_validated.json"
    legacy = {"nodes": [], "links": [], "bindings": [],
              "text_blocks": copy.deepcopy(R1_TAB_EDITED)}
    _write(gp, legacy)
    assert tb.legacy_rerun_blocked(legacy)
    assert "старом формате" in tb.legacy_rerun_blocked(legacy)
    with pytest.raises(OcrRerunBlockedError):       # п. 23: не «0», а отказ
        _run(tmp_path, gp, R1_OCR, "ocr2")
    assert _read(gp) == legacy                      # граф не тронут
    with pytest.raises(tb.LegacyRerunBlocked):
        tb.merge_run(copy.deepcopy(legacy), R1_OCR)


def test_fable_r1_legacy_text_fix_is_seen_against_raw_ocr(tmp_path):
    """Исправлен только текст (source OCR-ный): видно по сырому OCR."""
    raw = [dict(b, text=t) for b, t in zip(
        RUN1, ("10LAC10AP001", "1OLAC2OAA1O1", "10LAC30BB001"))]
    g = _legacy_raw_graph(raw)
    assert tb.legacy_rerun_blocked(g, raw_blocks=raw) is None   # без правок
    g["text_blocks"][1]["text"] = "10LAC20AA101"     # оператор поправил
    assert tb.legacy_rerun_blocked(g, raw_blocks=raw)
    # Сырого OCR нет, но вкладка лист сохраняла — сомнение в пользу оператора.
    assert tb.legacy_rerun_blocked(g, tab_saved=True)

    gp = tmp_path / "graph_validated.json"
    _write(gp, g)
    p = tmp_path / "ocr_new.json"
    _write(p, _ocr(RUN1))
    with pytest.raises(OcrRerunBlockedError):       # п. 23: не «0», а отказ
        merge_ocr_result_into_graph(gp, p, new_run=True, prior_ocr=_ocr(raw))
    assert _read(gp) == g


def test_fable_r1_legacy_deleted_block_is_an_edit():
    """Удалённый во вкладке блок — дыра в нумерации block_N."""
    g = _legacy_raw_graph(RUN1)
    assert tb.legacy_rerun_blocked(g) is None
    del g["text_blocks"][1]                          # block_1, block_3
    assert tb.legacy_rerun_blocked(g)


def test_fable_r1_legacy_without_edits_still_migrates(tmp_path):
    """Лист без правок: сырой OCR совпал, вкладка сохраняла без правок."""
    raw = copy.deepcopy(RUN1)
    g = _legacy_raw_graph(raw)
    assert tb.legacy_rerun_blocked(g, raw_blocks=raw, tab_saved=True) is None
    gp = tmp_path / "graph_validated.json"
    _write(gp, g)
    p = tmp_path / "ocr_new.json"
    _write(p, _ocr(list(reversed(RUN1))))
    assert merge_ocr_result_into_graph(gp, p, new_run=True, prior_ocr=_ocr(raw),
                                       tab_saved=True) == 3
    assert tb.is_v3(_read(gp))


class _DBArtifacts(_DB):
    """`_DB` + артефакты OCR_RESULT / OCR_BINDING."""

    def __init__(self, diagram, graph_art, ocr_art=None, binding_art=None):
        super().__init__(diagram, graph_art)
        self.ocr_art, self.binding_art = ocr_art, binding_art

    async def execute(self, stmt):
        from app.models import ArtifactType, Diagram
        if stmt.column_descriptions[0]["entity"] is Diagram:
            return _Res(self.diagram)
        kind = stmt.compile().params.get("artifact_type_1")
        return _Res({ArtifactType.GRAPH_VALIDATED: self.graph_art,
                     ArtifactType.OCR_RESULT: self.ocr_art,
                     ArtifactType.OCR_BINDING: self.binding_art}.get(kind))


def test_fable_r1_server_refuses_rerun_on_legacy_text_fix(tmp_path,
                                                          monkeypatch):
    from types import SimpleNamespace

    from fastapi import HTTPException

    raw = copy.deepcopy(RUN1)
    g = _legacy_raw_graph(raw)
    g["text_blocks"][0]["text"] = "10LAC10AP001 (правка)"
    api_ocr, db0 = _server(tmp_path, monkeypatch, g)
    _write(tmp_path / "ocr_result.json", _ocr(raw))
    ocr_art = SimpleNamespace(file_path="ocr_result.json")
    db = _DBArtifacts(db0.diagram, db0.graph_art, ocr_art=ocr_art)
    uid = uuid.uuid4()
    assert "старом формате" in asyncio.run(
        api_ocr.get_ocr_status(uid, db))["rerun_blocked"]
    with pytest.raises(HTTPException) as exc:
        asyncio.run(api_ocr.start_ocr(uid, db))
    assert exc.value.status_code == 409
    assert db.deleted == []

    # Сырого OCR нет, а вкладка лист сохраняла — тоже запрет.
    db = _DBArtifacts(db0.diagram, db0.graph_art,
                      binding_art=SimpleNamespace(file_path="b.json"))
    assert asyncio.run(api_ocr.get_ocr_status(uid, db))["rerun_blocked"]

    # Без правок (сырой OCR совпал) — прогон разрешён, даже после вкладки.
    _write(tmp_path / "graph_validated.json", _legacy_raw_graph(raw))
    db = _DBArtifacts(db0.diagram, db0.graph_art, ocr_art=ocr_art,
                      binding_art=SimpleNamespace(file_path="b.json"))
    assert asyncio.run(api_ocr.get_ocr_status(uid, db))["rerun_blocked"] \
        is None


def _tab_merge(g, keep_text, gone_text):
    """То, что делает `OcrBindingEditor._merge_blocks` + сохранение вкладки."""
    blocks, binds, deferred = tb.editor_view(g)
    i0 = next(i for i, b in enumerate(blocks) if b["text"] == keep_text)
    i1 = next(i for i, b in enumerate(blocks) if b["text"] == gone_text)
    x1 = min(blocks[i0]["bbox"][0], blocks[i1]["bbox"][0])
    y1 = min(blocks[i0]["bbox"][1], blocks[i1]["bbox"][1])
    x2 = max(blocks[i0]["bbox"][2], blocks[i1]["bbox"][2])
    y2 = max(blocks[i0]["bbox"][3], blocks[i1]["bbox"][3])
    blocks[i0].update(bbox=[x1, y1, x2, y2],
                      text=f"{keep_text} {gone_text}", source="merged")
    blocks[i1]["merged_into"] = i0
    g["text_blocks"], g["bindings"], *_ = tb.graph_text_layer(
        blocks, binds, deferred=deferred, legacy=False)
    return g


R2_RUN = [
    {"bbox": [10, 10, 60, 22], "text": "10LAB", "confidence": .9,
     "source": "yolo_surya"},
    {"bbox": [62, 10, 120, 22], "text": "20AA001", "confidence": .9,
     "source": "yolo_surya"},
    {"bbox": [300, 300, 360, 312], "text": "DN50", "confidence": .9,
     "source": "yolo_surya"},
]


def _live_texts(g):
    return sorted(b["text"] for b in g["text_blocks"]
                  if b.get("merged_into") is None)


def test_fable_r2_tab_merge_survives_rerun(tmp_path):
    """Склейка вкладки: повторный прогон не возвращает приёмнику половину."""
    gp = tmp_path / "graph_validated.json"
    _write(gp, {"nodes": [], "links": []})
    _run(tmp_path, gp, R2_RUN, "ocr1")
    _write(gp, _tab_merge(_read(gp), "10LAB", "20AA001"))
    assert _live_texts(_read(gp)) == ["10LAB 20AA001", "DN50"]

    run2 = copy.deepcopy(R2_RUN)
    run2[2].update(bbox=[300, 300, 361, 312], confidence=.91)
    _run(tmp_path, gp, run2, "ocr2")
    g = _read(gp)
    assert _live_texts(g) == ["10LAB 20AA001", "DN50"]
    merged = _block_by_text(g, "10LAB 20AA001")
    assert merged["bbox"] == [10, 10, 120, 22]

    # Новый прогон не нашёл ни одной половины — склейка всё равно жива.
    _run(tmp_path, gp, [run2[2]], "ocr3")
    assert _live_texts(_read(gp)) == ["10LAB 20AA001", "DN50"]


def test_fable_r3_operator_bound_block_missed_by_rerun_keeps_kks(tmp_path):
    from modules.graph_to_fxml import build_node_kks_map

    gp = tmp_path / "graph_validated.json"
    _write(gp, {"nodes": [{"id": "n1"}], "links": []})
    _run(tmp_path, gp, [
        {"bbox": [10, 10, 60, 22], "text": "10LAB10AA001", "confidence": .9},
        {"bbox": [300, 300, 360, 312], "text": "DN50", "confidence": .9}],
        "ocr1")
    g = _read(gp)
    bid = _block_by_text(g, "10LAB10AA001")["id"]
    g["bindings"] = [tb.make_binding(bid, node_id="n1", text="10LAB10AA001")]
    _write(gp, g)
    assert build_node_kks_map(g) == {"n1": "10LAB10AA001"}

    _run(tmp_path, gp, [{"bbox": [300, 300, 360, 312], "text": "DN50",
                         "confidence": .9}], "ocr2")
    g = _read(gp)
    assert build_node_kks_map(g) == {"n1": "10LAB10AA001"}
    blk = _block_by_text(g, "10LAB10AA001")
    assert blk["merged_into"] is None and "deleted" not in blk
    assert [b["node_id"] for b in tb.live_bindings(g)] == ["n1"]


# ───────── ревью Fable R2-2: правка текста/рамки без привязки ─────────

R22_RUN = [{"bbox": [10, 10, 60, 22], "text": "1OLAB1O", "confidence": .9,
            "source": "yolo_surya"},
           {"bbox": [300, 300, 360, 312], "text": "DN50", "confidence": .9,
            "source": "yolo_surya"}]


def _r22_sheet():
    g = {"nodes": [], "links": []}
    tb.merge_run(g, copy.deepcopy(R22_RUN))
    return g, next(b for b in g["text_blocks"] if b["text"] == "1OLAB1O")


def test_fable_r2_2_edited_text_survives_rerun():
    """«1OLAB1O» исправлен на «10LAB10» без привязки — прогон не возвращает."""
    g, blk = _r22_sheet()
    blk["text"] = "10LAB10"
    tb.mark_edited(blk)
    run2 = copy.deepcopy(R22_RUN)
    run2[0].update(bbox=[10, 10, 61, 22], confidence=.91)
    tb.merge_run(g, run2)
    assert _live_texts(g) == ["10LAB10", "DN50"]
    # Прогон, не нашедший блок вовсе, правленый блок не хоронит.
    tb.merge_run(g, run2[1:])
    assert _live_texts(g) == ["10LAB10", "DN50"]


def test_fable_r2_2_edited_frame_survives_rerun():
    g, blk = _r22_sheet()
    blk["bbox"] = [10.0, 10.0, 90.0, 22.0]          # оператор подтянул рамку
    tb.mark_edited(blk)
    tb.merge_run(g, copy.deepcopy(R22_RUN))
    (kept,) = [b for b in g["text_blocks"] if b["id"] == blk["id"]]
    assert kept["bbox"] == [10.0, 10.0, 90.0, 22.0]
    assert kept["merged_into"] is None
    # Неправленый блок прогон по-прежнему обновляет.
    run2 = copy.deepcopy(R22_RUN)
    run2[1]["text"] = "DN65"
    tb.merge_run(g, run2)
    assert _live_texts(g) == ["1OLAB1O", "DN65"]


def test_fable_r2_2_edited_mark_round_trips_through_the_tab():
    """Метка `edited` переживает загрузку/сохранение вкладки; у неправленых
    блоков ключа нет (граф листа без правок не меняется)."""
    g, blk = _r22_sheet()
    tb.mark_edited(blk)
    blocks, binds, deferred = tb.editor_view(g)
    text_blocks, *_ = tb.graph_text_layer(blocks, binds, deferred=deferred)
    by_id = {b["id"]: b for b in text_blocks}
    assert by_id[blk["id"]].get("edited") is True
    assert all("edited" not in b for i, b in by_id.items() if i != blk["id"])


# ───────── ревью Fable R2-1: выход для листа, расходящегося с прежним OCR ─────────

def _r21_sheet():
    """Граф от 1-го прогона, ocr_result.json уже от 2-го (рамка +1 px):
    в базе `/ocr/start` переписывал ocr_result.json, граф не трогал."""
    raw2 = copy.deepcopy(RUN1)
    raw2[1]["bbox"] = [300, 200, 381, 214]
    return _legacy_raw_graph(RUN1), raw2


def test_fable_r2_1_diverged_sheet_reason_and_forced_exit(tmp_path):
    g, raw2 = _r21_sheet()
    reason = tb.legacy_rerun_blocked(g, raw_blocks=raw2)
    assert "расходится с прежним OCR" in reason
    assert "исправлены" not in reason
    assert "заменён свежим OCR" in reason
    assert tb.legacy_rerun_forceable(g, raw_blocks=raw2)
    assert tb.legacy_rerun_blocked(g, raw_blocks=raw2,
                                   accept_differs=True) is None

    gp = tmp_path / "graph_validated.json"
    _write(gp, g)
    p = tmp_path / "ocr_new.json"
    _write(p, _ocr(RUN1))
    with pytest.raises(OcrRerunBlockedError):       # п. 23: не «0», а отказ
        merge_ocr_result_into_graph(gp, p, new_run=True, prior_ocr=_ocr(raw2))
    assert _read(gp) == g                           # без подтверждения — нет
    assert merge_ocr_result_into_graph(gp, p, new_run=True,
                                       prior_ocr=_ocr(raw2),
                                       accept_differs=True) == 3
    assert tb.is_v3(_read(gp))


def test_fable_r2_1_force_does_not_lift_real_operator_edits():
    g, raw2 = _r21_sheet()
    g["bindings"] = [{"block_id": "block_1", "node_id": "pump_1",
                      "text": "10LAC10AP001"}]
    assert not tb.legacy_rerun_forceable(g, raw_blocks=raw2)
    assert tb.legacy_rerun_blocked(g, raw_blocks=raw2, accept_differs=True)
    g, raw2 = _r21_sheet()
    g["text_blocks"][0]["source"] = "manual"
    assert tb.legacy_rerun_blocked(g, raw_blocks=raw2, accept_differs=True)


def test_fable_r2_1_server_409_then_force(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from fastapi import HTTPException
    from worker.celery_app import celery_app

    g, raw2 = _r21_sheet()
    api_ocr, db0 = _server(tmp_path, monkeypatch, g)
    _write(tmp_path / "ocr_result.json", _ocr(raw2))
    ocr_art = SimpleNamespace(file_path="ocr_result.json")
    db = _DBArtifacts(db0.diagram, db0.graph_art, ocr_art=ocr_art)
    uid = uuid.uuid4()
    st = asyncio.run(api_ocr.get_ocr_status(uid, db))
    assert "расходится с прежним OCR" in st["rerun_blocked"]
    assert st["rerun_forceable"] is True

    with pytest.raises(HTTPException) as exc:
        asyncio.run(api_ocr.start_ocr(uid, db))
    assert exc.value.status_code == 409
    assert "расходится с прежним OCR" in exc.value.detail
    assert db.deleted == []

    sent = []
    monkeypatch.setattr(celery_app, "send_task", lambda *a, **kw: (
        sent.append((a, kw)) or SimpleNamespace(id="t-1")))
    out = asyncio.run(api_ocr.start_ocr(uid, db, force=True))
    assert out["status"] == "dispatched"
    assert db.deleted == [ocr_art]
    ((args, kw),) = sent
    assert args == ("worker.tasks.ocr.task_run_ocr",)
    assert kw["args"] == [str(uid)]
    assert kw["kwargs"] == {"force_replace": True}

    # Лист с привязкой оператора force не открывает.
    g["bindings"] = [{"block_id": "block_1", "node_id": "pump_1",
                      "text": "10LAC10AP001"}]
    _write(tmp_path / "graph_validated.json", g)
    assert asyncio.run(api_ocr.get_ocr_status(uid, db))[
        "rerun_forceable"] is False
    with pytest.raises(HTTPException) as exc:
        asyncio.run(api_ocr.start_ocr(uid, db, force=True))
    assert exc.value.status_code == 409
