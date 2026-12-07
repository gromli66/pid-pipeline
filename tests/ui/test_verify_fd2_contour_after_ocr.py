# -*- coding: utf-8 -*-
"""Проверка починки 07.12 (road/sw-fd2), red-team F4: OCR, влившийся под
открытой вкладкой «Контуры», не запирает сохранение контуров оператора.

`ContourTab._save_graph` пишет граф (`super()`), и только потом
`contours_validated.json`. С ревизией по ВСЕМУ графу слияние OCR (меняет
только текстовый слой, вкладка контуров его не правит) давало 409 навсегда:
графовые вкладки граф не перечитывают — контуры оператора не уходили никогда.

Сервер здесь — настоящая одна точка записи `graph_store` на временном файле.
"""
import json
import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest                                                    # noqa: E402

pytest.importorskip("PySide6")

from app.services import graph_store                             # noqa: E402
from ui.services.api_client import APIError                      # noqa: E402
from tests.ui.test_contour_partial_save import (                 # noqa: E402,F401
    CONTOURS_AUTO, FakeAPI, N_NODES, _approved_on_server, _graph,
    _operator_applies_contours, dialogs, open_contours, qapp, raster,
)

OCR_TEXT = [{"id": "r1_10_10_60_24", "bbox": [10, 10, 60, 24],
             "text": "10LAC10AP001", "confidence": 0.9, "source": "target",
             "merged_into": None}]


class StoreAPI(FakeAPI):
    """`graph/save` -> `graph_store.write_graph`, как на сервере."""

    def __init__(self, blobs, server_graph):
        super().__init__(blobs)
        self.server_graph = server_graph

    def _sync(self):
        self.blobs["graph_validated"] = self.server_graph.read_bytes()

    def upload_validated_graph(self, uid, path, base_revision=None,
                               keep_text_layer=False):
        graph = json.loads(open(path, encoding="utf-8").read())
        try:
            kw = {"keep_text_layer": True} if keep_text_layer else {}
            rev = graph_store.write_graph(
                self.server_graph, graph, base_revision=base_revision, **kw)
        except graph_store.RevisionConflict as exc:
            raise APIError(str(exc), 409)
        self._sync()
        self.saves.append("graph_validated")
        return {"status": "saved", "revision": rev}

    def ocr_worker_merges_text(self):
        def _mutate(g):
            g["text_blocks"] = list(OCR_TEXT)
            g["bindings"] = []
            g["text_binding"] = {"version": 3, "ocr_run": 1, "ocr_sha": "x"}
            return True
        graph_store.update_graph(self.server_graph, _mutate)
        self._sync()


def test_contours_survive_ocr_merge_under_open_contour_tab(
        raster, open_contours, dialogs, tmp_path):
    server_graph = tmp_path / "server" / "graph_validated.json"
    graph_store.write_graph(server_graph, _graph())
    blob = server_graph.read_bytes()
    api = StoreAPI({"original_image": raster, "graph_validated": blob,
                    "graph_json": blob, "contours_auto": CONTOURS_AUTO},
                   server_graph)
    tab = open_contours(api)
    assert _operator_applies_contours(tab) == N_NODES   # работа оператора

    api.ocr_worker_merges_text()                        # OCR закончил прогон

    tab._save_graph()                                   # «Подтвердить»
    assert "contours_validated" in api.saves, (
        f"контуры оператора не записаны: диалоги={dialogs}")
    assert _approved_on_server(api) == N_NODES
    on_server = graph_store.read_graph(server_graph)
    assert on_server["text_blocks"] == OCR_TEXT          # прогон не затёрт
    assert on_server["text_binding"]["ocr_run"] == 1
