# -*- coding: utf-8 -*-
"""Red-team fd2, F3: рамка, сдвинутая ПРИВЯЗКОЙ, глотает новую подпись,
если оператор ещё и поправил текст блока.

Починка «сдвинутая привязкой рамка не съедает новую подпись» смотрит на
`edited`: у правленого блока текущая рамка считается выбором оператора. Но
`edited` ставит и правка ТЕКСТА, а рамку такого блока двигала привязка
(бокс садится к узлу). Самый частый жест — исправить опечатку OCR в KKS и
привязать — даёт блок, под сдвинутой рамкой которого новый прогон теряет
впервые прочитанную подпись: в лист (и в FXML как <Text>) она не попадает.
"""
import pytest

from modules.graph.core import text_binding as tb


def _b(x1, y1, x2, y2, t):
    return {"bbox": [x1, y1, x2, y2], "text": t, "confidence": 0.9}


@pytest.mark.xfail(strict=True, reason="🟡 F3 открыто: правка текста ставит edited, и рамка, сдвинутая привязкой, поглощает новую подпись прогона (видно в attention)")
def test_new_label_under_binding_moved_frame_of_text_edited_block_survives():
    g = {"nodes": [{"id": "n1"}], "links": []}
    tb.merge_run(g, [_b(100, 100, 180, 114, "10LAC1OAP001")])
    blk = g["text_blocks"][0]
    # Оператор исправил опечатку (правка ТЕКСТА) и привязал: рамку к узлу
    # сдвинула привязка (`_auto_bind_bbox`), не оператор.
    blk["text"] = "10LAC10AP001"
    tb.mark_edited(blk)
    blk["bbox"] = [500, 300, 580, 314]
    g["bindings"].append(tb.make_binding(blk["id"], node_id="n1",
                                         text=blk["text"]))

    # Повторный прогон: старая подпись на месте + новая «DN50» там, куда
    # привязка поставила рамку.
    tb.merge_run(g, [_b(100, 100, 180, 114, "10LAC1OAP001"),
                     _b(505, 301, 575, 313, "DN50")])

    live = [b["text"] for b in g["text_blocks"] if not tb.is_deleted(b)]
    assert "10LAC10AP001" in live                 # правка оператора цела
    assert "DN50" in live, "новая подпись проглочена сдвинутой привязкой рамкой"
