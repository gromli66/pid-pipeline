# -*- coding: utf-8 -*-
"""Отпечаток OCR в заголовке листа — от СЫРОГО результата (хвост п. 23, 08.12).

Вкладка «Привязка подписей», переводя лист без текста в v3, пишет в заголовок
`ocr_sha` — отпечаток результата OCR, из которого собран лист. Сервер по нему
узнаёт «этот результат уже влит» (`merge_ocr_result_into_graph`) и считает его
от сырого `ocr_result.json`. Вкладка считала отпечаток от `_ocr_blocks`, а
туда при старом файле привязки v2 подставляются ПРАВЛЕНЫЕ блоки
(`edited_blocks`): отпечатки расходились, и страховочное слияние «Проверки
схемы» вливало тот же результат OCR ещё раз — новым прогоном.
"""
import json
import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest                                                    # noqa: E402

pytest.importorskip("PySide6")

from modules.graph.core import text_binding                      # noqa: E402
from tests.ui.test_binding_tab_download_failure import (         # noqa: E402,F401
    FakeAPI, _graph, dialogs, open_tab, qapp, raster,
)

RAW = [{"bbox": [20.0, 20.0, 70.0, 32.0], "text": "1OLAC1OAP001",
        "confidence": 0.6}]
EDITED = [dict(RAW[0], text="10LAC10AP001")]


def test_sha_is_taken_from_raw_ocr_not_edited_blocks(open_tab, raster):
    api = FakeAPI({
        "original_image": raster,
        "ocr_result": json.dumps({"target": RAW, "secondary": []}).encode(),
        "ocr_binding": json.dumps(
            {"bindings": [], "edited_blocks": EDITED}).encode(),
        "graph_validated": json.dumps(_graph(3)).encode(),
    })
    tab = open_tab(api)
    assert tab._ocr_blocks[0]["text"] == "10LAC10AP001"   # правка на месте
    assert tab._raw_ocr_sha == text_binding.ocr_fingerprint(RAW)
