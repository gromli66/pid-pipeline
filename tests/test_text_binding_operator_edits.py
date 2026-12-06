# -*- coding: utf-8 -*-
"""Повторный OCR не трогает правки оператора (починка ревью п. 23, 07.12).

Дефект 2. Повторный прогон молча затирал правки оператора на НЕПРИВЯЗАННЫХ
блоках (`blk.update(text=..., bbox=...)` в `merge_run`): исправленный
«10LAC1OAP001» -> «10LAC10AP001» снова становился «10LAC1OAP001», так же
откатывались сдвинутая рамка и слияние двух блоков.

Дефект 3. KKS оператора пропадал из FXML после повторного OCR: пара ищется
только при IoU >= 0.5, новый прогон режет «10LAB20 AA101» на два блока ->
надгробие `by=ocr` -> привязка-сирота -> `live_bindings` выбрасывает её из
`build_node_kks_map` -> узел без KKS. Оператор об этом не узнавал (только
строка в логе).

Клетки:
  2a. исправленный текст непривязанного блока переживает прогон;
  2b. сдвинутая рамка переживает прогон;
  2c. слияние двух блоков переживает прогон (часть «B» — под надгробием
      оператора, «A» — с общим текстом и рамкой);
  2d. правка помечается источником (`edited: true`) во вкладке, и
      нетронутый блок не помечается;
  3a. прогон, разрезавший подпись с привязкой оператора, не теряет KKS
      в FXML, а куски не плодят дубли поверх блока оператора;
  3b. оператору видно, что прогон не подтвердил его подпись (заголовок
      `attention`, его читает вкладка);
  3c. старое надгробие `by=ocr` под привязкой оператора лечится прогоном.
"""
import copy

from modules.graph.core import canvas_state, text_binding as tb
from modules.graph_to_fxml import build_node_kks_map

NODES = [{"id": "pump_1"}, {"id": "valve_2"}]

RUN1 = [
    {"bbox": [100, 100, 180, 114], "text": "10LAC1OAP001", "confidence": 0.6},
    {"bbox": [300, 200, 400, 214], "text": "10LAB20 AA101", "confidence": 0.8},
    {"bbox": [500, 300, 540, 314], "text": "10LAC30", "confidence": 0.7},
    {"bbox": [545, 300, 590, 314], "text": "BB001", "confidence": 0.7},
]


def _sheet():
    g = {"nodes": copy.deepcopy(NODES), "links": [], "bindings": []}
    tb.merge_run(g, copy.deepcopy(RUN1))
    return g


def _by_text(g, text):
    hits = [b for b in g["text_blocks"] if b["text"] == text]
    assert len(hits) == 1, (text, g["text_blocks"])
    return hits[0]


def _by_id(g, bid):
    return next(b for b in g["text_blocks"] if b["id"] == bid)


def _tab_edit(g, edit):
    """Правка оператора дверью вкладки: граф -> редактор -> правка -> граф."""
    blocks, bindings, deferred = tb.editor_view(g)
    baseline = tb.edit_baseline(blocks)
    edit(blocks, bindings)
    text_blocks, out_bindings, _active, _ = tb.graph_text_layer(
        blocks, bindings, deferred=deferred, baseline=baseline)
    g = copy.deepcopy(g)
    g["text_blocks"] = text_blocks
    g["bindings"] = out_bindings
    return g


def _idx(blocks, text):
    return next(i for i, b in enumerate(blocks) if b["text"] == text)


# ───────────────────────── дефект 2 ─────────────────────────

def test_operator_text_fix_survives_rerun():
    g = _sheet()
    bid = _by_text(g, "10LAC1OAP001")["id"]

    def fix(blocks, _b):
        blocks[_idx(blocks, "10LAC1OAP001")]["text"] = "10LAC10AP001"

    g = _tab_edit(g, fix)
    assert _by_id(g, bid)[tb.EDITED_KEY] is True

    tb.merge_run(g, copy.deepcopy(RUN1) + [
        {"bbox": [700, 50, 760, 64], "text": "DN100"}])  # прогон новый
    blk = _by_id(g, bid)
    assert blk["text"] == "10LAC10AP001"
    assert blk.get("deleted") is None and blk["merged_into"] is None
    assert [b["text"] for b in g["text_blocks"]].count("10LAC1OAP001") == 0


def test_operator_moved_frame_survives_rerun():
    g = _sheet()
    bid = _by_text(g, "10LAC1OAP001")["id"]

    def move(blocks, _b):
        blk = blocks[_idx(blocks, "10LAC1OAP001")]
        blk["bbox"] = [104, 98, 186, 116]
        tb.mark_edited(blk)          # так помечает жест двери (сдвиг бокса)

    g = _tab_edit(g, move)
    tb.merge_run(g, list(reversed(copy.deepcopy(RUN1))))
    assert _by_id(g, bid)["bbox"] == [104, 98, 186, 116]


def test_operator_merge_of_two_blocks_survives_rerun():
    g = _sheet()
    a_id = _by_text(g, "10LAC30")["id"]
    b_id = _by_text(g, "BB001")["id"]

    def merge(blocks, _b):
        ia, ib = _idx(blocks, "10LAC30"), _idx(blocks, "BB001")
        blocks[ia]["text"] = "10LAC30BB001"
        blocks[ia]["bbox"] = [500, 300, 590, 314]
        blocks[ib]["merged_into"] = ia

    g = _tab_edit(g, merge)
    assert _by_id(g, b_id)["deleted"]["by"] == tb.DELETED_BY_OPERATOR

    tb.merge_run(g, list(reversed(copy.deepcopy(RUN1))))
    a = _by_id(g, a_id)
    assert (a["text"], a["bbox"]) == ("10LAC30BB001", [500, 300, 590, 314])
    assert _by_id(g, b_id)["deleted"]["by"] == tb.DELETED_BY_OPERATOR
    live = [b["text"] for b in g["text_blocks"] if not tb.is_deleted(b)]
    assert "BB001" not in live and "10LAC30" not in live


def test_untouched_block_is_not_marked_and_still_follows_ocr():
    g = _sheet()
    bid = _by_text(g, "10LAB20 AA101")["id"]
    g = _tab_edit(g, lambda blocks, b: None)
    assert tb.EDITED_KEY not in _by_id(g, bid)
    run2 = copy.deepcopy(RUN1)
    run2[1]["text"] = "10LAB20AA101"                # OCR прочёл лучше
    tb.merge_run(g, run2)
    assert _by_id(g, bid)["text"] == "10LAB20AA101"


def test_edit_mark_does_not_change_canvas_text_hash():
    """Пометка — служебное поле: сама по себе текст холста не устаревает."""
    g = _sheet()
    h = canvas_state.text_projection_sha(g)
    g2 = copy.deepcopy(g)
    g2["text_blocks"][0][tb.EDITED_KEY] = True
    assert canvas_state.text_projection_sha(g2) == h


# ───────────────────────── дефект 3 ─────────────────────────

SPLIT = [RUN1[0], RUN1[2], RUN1[3],
         {"bbox": [300, 200, 345, 214], "text": "10LAB20", "confidence": 0.8},
         {"bbox": [352, 200, 400, 214], "text": "AA101", "confidence": 0.8}]
# Тот же разрез, но куски прочитаны иначе, чем выбрал оператор.
SPLIT_MISREAD = SPLIT[:3] + [
    {"bbox": [300, 200, 345, 214], "text": "10LAB2O", "confidence": 0.5},
    {"bbox": [352, 200, 400, 214], "text": "AA1O1", "confidence": 0.5}]


def _bound_sheet():
    g = _sheet()
    blk = _by_text(g, "10LAB20 AA101")
    g["bindings"] = [tb.make_binding(blk["id"], node_id="valve_2",
                                     text="10LAB20AA101")]
    return g, blk["id"]


def test_split_by_rerun_keeps_operator_kks_in_fxml():
    g, bid = _bound_sheet()
    assert build_node_kks_map(g) == {"valve_2": "10LAB20AA101"}

    tb.merge_run(g, copy.deepcopy(SPLIT))

    assert build_node_kks_map(g) == {"valve_2": "10LAB20AA101"}
    blk = _by_id(g, bid)
    assert not tb.is_deleted(blk) and blk["merged_into"] is None
    live = [b["text"] for b in g["text_blocks"] if not tb.is_deleted(b)]
    assert "10LAB20" not in live and "AA101" not in live   # без дублей


def test_split_read_the_same_is_a_confirmation_not_an_alarm():
    """Куски подряд дают ровно текст оператора — прогон его подтвердил."""
    g, bid = _bound_sheet()
    tb.merge_run(g, copy.deepcopy(SPLIT))
    assert tb.attention(g) == []
    assert build_node_kks_map(g) == {"valve_2": "10LAB20AA101"}


def test_split_by_rerun_is_visible_to_operator():
    g, bid = _bound_sheet()
    stats = tb.merge_run(g, copy.deepcopy(SPLIT_MISREAD))
    att = tb.attention(g)
    assert [a["block_id"] for a in att] == [bid]
    assert att[0]["reason"] == tb.ATTN_NOT_CONFIRMED
    assert sorted(att[0]["absorbed"]) == ["10LAB2O", "AA1O1"]
    assert stats["operator_kept"] == 1
    msg = tb.attention_message(g)
    assert "10LAB20 AA101" in msg and "valve_2" in msg


def test_operator_block_not_seen_at_all_is_kept_and_reported():
    g, bid = _bound_sheet()
    tb.merge_run(g, [RUN1[0], RUN1[2], RUN1[3]])
    assert build_node_kks_map(g) == {"valve_2": "10LAB20AA101"}
    assert [a["block_id"] for a in tb.attention(g)] == [bid]
    assert tb.attention(g)[0]["absorbed"] == []


def test_attention_is_replaced_by_the_next_run():
    g, bid = _bound_sheet()
    tb.merge_run(g, copy.deepcopy(SPLIT_MISREAD))
    assert tb.attention(g)
    tb.merge_run(g, copy.deepcopy(RUN1))           # подпись снова цела
    assert tb.attention(g) == []


def test_old_ocr_tombstone_under_operator_binding_is_healed():
    g, bid = _bound_sheet()
    tb.tombstone(_by_id(g, bid), tb.DELETED_BY_OCR, 2)
    g[tb.HEADER_KEY]["ocr_run"] = 2
    assert build_node_kks_map(g) == {}              # так было до починки
    tb.merge_run(g, copy.deepcopy(SPLIT))
    assert build_node_kks_map(g) == {"valve_2": "10LAB20AA101"}
    assert not tb.is_deleted(_by_id(g, bid))


def test_unprotected_block_split_still_follows_ocr():
    """Без правок и привязок оператора — как раньше: OCR главнее."""
    g = _sheet()
    bid = _by_text(g, "10LAB20 AA101")["id"]
    tb.merge_run(g, copy.deepcopy(SPLIT))
    assert _by_id(g, bid)["deleted"]["by"] == tb.DELETED_BY_OCR
    live = [b["text"] for b in g["text_blocks"] if not tb.is_deleted(b)]
    assert "10LAB20" in live and "AA101" in live
    assert tb.attention(g) == []


# ───────────────────── red-team 07.12 ─────────────────────

def test_binding_moved_frame_does_not_swallow_a_new_label():
    """Привязка увела рамку к узлу; новый прогон нашёл под ней НОВУЮ подпись
    (DN100). Её нельзя глотать молча: она — не кусок подписи оператора."""
    g = {"nodes": [{"id": "n1"}], "links": [], "bindings": []}
    run1 = [{"bbox": [20.0, 20.0, 120.0, 32.0], "text": "10LAB20AA101",
             "confidence": .9}]
    tb.merge_run(g, copy.deepcopy(run1))
    a = g["text_blocks"][0]
    a["bbox"] = [300.0, 90.0, 400.0, 102.0]          # сдвинута привязкой
    g["bindings"] = [tb.make_binding(a["id"], node_id="n1", text=a["text"])]
    x = {"bbox": [310.0, 91.0, 360.0, 101.0], "text": "DN100",
         "confidence": .9}
    tb.merge_run(g, copy.deepcopy(run1) + [x])
    live = [b["text"] for b in g["text_blocks"] if not tb.is_deleted(b)]
    assert "DN100" in live


def test_bind_moved_frame_is_not_an_operator_edit():
    """Рамку двигает привязка — это не правка: снятая потом привязка не
    должна навсегда исключить блок из обновлений OCR."""
    g = _sheet()
    bid = _by_text(g, "10LAC1OAP001")["id"]

    def bind_then_unbind(blocks, _b):
        blocks[_idx(blocks, "10LAC1OAP001")]["bbox"] = [92, 74, 172, 88]

    g = _tab_edit(g, bind_then_unbind)
    assert tb.EDITED_KEY not in _by_id(g, bid)
    run2 = copy.deepcopy(RUN1)
    run2[0]["text"] = "10LAC10AP001"
    tb.merge_run(g, run2)
    assert _by_id(g, bid)["text"] == "10LAC10AP001"


def test_rerun_reading_exactly_the_operator_merge_raises_no_alarm():
    g = {"nodes": [], "links": [], "bindings": []}
    run1 = [{"bbox": [20.0, 20.0, 50.0, 32.0], "text": "AAA", "confidence": .9},
            {"bbox": [56.0, 20.0, 90.0, 32.0], "text": "BBB", "confidence": .9}]
    tb.merge_run(g, copy.deepcopy(run1))
    a = _by_text(g, "AAA")
    tb.tombstone(_by_text(g, "BBB"), tb.DELETED_BY_OPERATOR, 1)
    a.update(bbox=[20.0, 20.0, 90.0, 32.0], text="AAA BBB")
    tb.mark_edited(a)
    tb.merge_run(g, [{"bbox": [20.0, 20.0, 90.0, 32.0], "text": "AAA BBB",
                      "confidence": .9}])
    assert tb.attention(g) == []
    live = [b["text"] for b in g["text_blocks"] if not tb.is_deleted(b)]
    assert live == ["AAA BBB"]                      # без дубля склейки
