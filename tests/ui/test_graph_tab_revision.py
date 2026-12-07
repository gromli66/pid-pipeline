# -*- coding: utf-8 -*-
"""Графовая вкладка пишет `graph_validated` с ревизией (self-review п. 23).

Вторая дверь того же дефекта, что у вкладки привязки: модель редактора
сохраняет ВСЕ ключи графа, и «Проверка схемы» / «Контуры», открытые до
того, как воркер влил прогон OCR, своим сохранением возвращали в граф
старые `text_blocks` — молча. Теперь ревизия загруженного графа уходит в
`If-Match`, и 409 показывается оператору, а не глотается.
"""
import json
import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest                                                    # noqa: E402

pytest.importorskip("PySide6")

from ui.services.api_client import APIError                      # noqa: E402
from tests.ui.test_download_failure_is_visible import (          # noqa: E402,F401
    FakeAPI, _graph, _simple, dialogs, open_tab, qapp, raster,
)

REV = 5


class RevAPI(FakeAPI):
    def __init__(self, blobs, rev=REV):
        super().__init__(blobs)
        self.rev = rev
        self.bases = []

    def upload_validated_graph(self, uid, path, base_revision=None,
                               keep_text_layer=False):
        self.bases.append(base_revision)
        if base_revision is not None and base_revision != self.rev:
            raise APIError("Граф на сервере изменён", 409)
        self.rev += 1
        return {"status": "saved", "revision": self.rev}


def _api(raster, *, saved=True):
    g = _graph(3)
    g["graph_revision"] = REV
    blobs = {"original_image": raster,
             "graph_json": json.dumps(_graph(2)).encode()}
    if saved:
        blobs["graph_validated"] = json.dumps(g).encode()
    # Без сохранённого графа на сервере ревизия «файла» — 0 (graph_store).
    return RevAPI(blobs, rev=REV if saved else 0)


def test_graph_tab_sends_loaded_revision_and_adopts_new(open_tab, raster,
                                                        dialogs):
    api = _api(raster)
    tab = open_tab(_simple(), api)
    assert tab._save_graph() is True
    assert tab._save_graph() is True
    assert api.bases == [REV, REV + 1]


def test_graph_tab_conflict_is_shown_not_swallowed(open_tab, raster, dialogs):
    api = _api(raster)
    tab = open_tab(_simple(), api)
    api.rev += 1                          # воркер влил прогон OCR
    assert tab._save_graph() is False
    assert len(dialogs) == 1
    title, text = dialogs[0]
    assert "изменён" in title.lower()
    assert "откройте" in text.lower()
    assert "Граф сохранён" not in tab.status_label.text()


def test_graph_tab_conflict_on_autosave_is_a_line(open_tab, raster, dialogs):
    api = _api(raster)
    tab = open_tab(_simple(), api)
    api.rev += 1
    with tab.non_interactive_save():
        assert tab._save_graph() is False
    assert dialogs == []
    assert "изменён" in (tab.save_refusal or "")


def test_first_save_from_raw_graph_is_unconditional_on_absent_target(
        open_tab, raster, dialogs):
    """Сохранённого графа нет (404 -> фолбэк на сырой): ревизия 0 — и сервер
    без файла её не судит (затирать нечего)."""
    api = _api(raster, saved=False)
    tab = open_tab(_simple(), api)
    assert tab._save_graph() is True
    assert api.bases == [0]
