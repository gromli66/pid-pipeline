# -*- coding: utf-8 -*-
"""Вкладка «Привязка подписей» пишет граф с ревизией (починка ревью п. 23).

Дефект. Вкладка заливала ВЕСЬ граф через `POST /graph/save` без ревизии.
Сценарий ревью: вкладка открыта с прогоном OCR №1 -> оператор перезапускает
OCR -> воркер вливает прогон №2 в `graph_validated` -> вкладка сохраняет
(кнопкой или автосохранением) -> прогон №2 затёрт молча.

Клетки (сервер — подставной, загрузка — НАСТОЯЩИЙ загрузчик вкладки):
  1. ревизия берётся из скачанного графа и уходит в `If-Match`; после
     успешной записи вкладка принимает новую ревизию сервера;
  2. 409 при сохранении кнопкой -> оператор видит диалог, вкладка
     перечитывает граф (не «✅ Сохранено», не тихий провал);
  3. 409 при автосохранении -> строка отказа без модалки и без
     перечитывания посреди работы (правило 1-38), вкладка остаётся грязной;
  4. `binding/apply` поверх ровно нашей ревизии -> вкладка принимает его
     ревизию (иначе следующее сохранение ложно упёрлось бы в 409).
"""
import json
import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest                                                    # noqa: E402

pytest.importorskip("PySide6")

from ui.services.api_client import APIError                      # noqa: E402
from tests.ui.test_binding_tab_download_failure import (         # noqa: E402,F401
    FakeAPI, _graph, dialogs, open_tab, qapp, raster,
)

REV = 7

#: Один блок OCR: без текста и без рёбер вкладка граф не заливает вовсе.
OCR_RESULT = json.dumps({"target": [
    {"bbox": [20.0, 20.0, 70.0, 32.0], "text": "10LAC10AP001",
     "confidence": 0.9}], "secondary": []}).encode()


class RevAPI(FakeAPI):
    """Сервер с ревизией графа: условная запись, как у `graph_store`."""

    def __init__(self, blobs, rev=REV):
        super().__init__(blobs)
        self.rev = rev
        self.bases = []
        self.applied = []

    def upload_validated_graph(self, uid, path, base_revision=None):
        self.bases.append(base_revision)
        if base_revision is not None and base_revision != self.rev:
            raise APIError(
                "Граф на сервере изменён после того, как вкладка его открыла",
                409)
        self._store("graph_validated", path)
        self.rev += 1
        return {"status": "saved", "revision": self.rev}

    def apply_ocr_binding(self, uid):
        base = self.rev
        self.rev += 1
        self.applied.append(base)
        return {"status": "applied", "updated_nodes": 0,
                "revision": self.rev, "base_revision": base}


def _api(raster):
    g = _graph(3)
    g["graph_revision"] = REV
    return RevAPI({"original_image": raster, "ocr_result": OCR_RESULT,
                   "graph_validated": json.dumps(g).encode()})


def _dirty(tab):
    tab._saved = False


def test_revision_from_download_goes_to_if_match(open_tab, raster, dialogs):
    api = _api(raster)
    tab = open_tab(api)
    _dirty(tab)
    assert tab._save_binding() is True
    assert api.bases == [REV]
    assert tab._graph_revision == REV + 1
    # Второе сохранение — уже от новой ревизии, без ложного 409.
    _dirty(tab)
    assert tab._save_binding() is True
    assert api.bases == [REV, REV + 1]


def test_conflict_on_button_save_shows_and_reloads(open_tab, raster, dialogs,
                                                   monkeypatch):
    api = _api(raster)
    tab = open_tab(api)
    reloads = []
    monkeypatch.setattr(tab, "_start_download", lambda: reloads.append(1))
    api.rev += 1                         # воркер влил прогон OCR №2
    _dirty(tab)
    before = api.blobs["graph_validated"]

    assert tab._save_binding() is False

    assert api.blobs["graph_validated"] == before       # прогон 2 цел
    assert len(dialogs) == 1
    title, text = dialogs[0]
    assert "изменён" in title.lower() or "изменён" in text
    assert "перечита" in text
    assert reloads == [1]                               # вкладка перечитывает
    assert "✅" not in tab.status_label.text()


def test_conflict_on_autosave_is_a_line_not_a_modal(open_tab, raster, dialogs,
                                                    monkeypatch):
    api = _api(raster)
    tab = open_tab(api)
    reloads = []
    monkeypatch.setattr(tab, "_start_download", lambda: reloads.append(1))
    api.rev += 1
    _dirty(tab)

    with tab.non_interactive_save():
        assert tab._save_binding() is False

    assert dialogs == []
    assert reloads == []                 # посреди работы буфер не сносим
    assert "изменён" in (tab.save_refusal or "")
    assert tab.has_unsaved_changes() is True


def test_apply_on_top_of_our_revision_is_adopted(open_tab, raster, dialogs):
    api = _api(raster)
    tab = open_tab(api)
    tab._confirm_diameter_conflicts = lambda: True
    _dirty(tab)
    tab._on_confirm()
    assert api.applied == [REV + 1]
    assert tab._graph_revision == REV + 2
    _dirty(tab)
    assert tab._save_binding() is True                  # без ложного 409
