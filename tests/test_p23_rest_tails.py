# -*- coding: utf-8 -*-
"""Хвосты п. 23 (одна точка записи графа), дорожка A шага 3, 08.12.

Клетки (каждая красная до правки):
  1. битый граф при слиянии OCR — исключение `OcrGraphMergeError`, а не `0`
     (прежний `return 0` был неотличим от «сливать нечего»: этап зеленел без
     текста в графе);
  2. повторный прогон на листе старого формата с правками оператора —
     `OcrRerunBlockedError` с причиной, а не молча зелёный этап;
  3. задача OCR на такой ошибке: стадия FAILED, `error_stage='ocr'`, БЕЗ
     автоповтора (повтор пересчитал бы весь OCR — граф от этого не починится);
  4. запись графа без `If-Match` — warning с uid и ревизией (не 428: решение
     главной сессии 08.12);
  5. `/binding/apply` на битом JSON привязки или графа — 422 с причиной и
     логом контекста вместо голого 500;
  6. строка `GRAPH_VALIDATED` правится на месте под строкой листа, а не
     «удалить + вставить» (у двух одновременных сохранений — 500 второму).
"""
import asyncio
import copy
import json
import logging
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from app.core.errors import OcrGraphMergeError, OcrRerunBlockedError
from app.services import graph_store
from app.services.ocr_graph_merge import merge_ocr_result_into_graph
from tests.test_graph_store_revision import (  # noqa: F401
    RUN1, _read, _save, _write, server,
)
from tests.test_text_binding_v3 import RUN1 as LEGACY_RUN, _legacy_graph
from tests.test_worker.test_ocr_ready_after_merge import UID, bench  # noqa: F401


def _ocr_file(tmp_path, blocks, name="ocr.json"):
    p = tmp_path / name
    _write(p, {"target": copy.deepcopy(blocks), "secondary": []})
    return p


# ───────────────────────── 1–2. слияние ─────────────────────────

def test_broken_graph_merge_raises_not_zero(tmp_path):
    gp = tmp_path / "graph_validated.json"
    gp.write_text('{"nodes": [', encoding="utf-8")       # обрыв записи
    before = gp.read_bytes()
    with pytest.raises(OcrGraphMergeError) as exc:
        merge_ocr_result_into_graph(gp, _ocr_file(tmp_path, RUN1), new_run=True)
    assert exc.value.code == "ocr_graph_merge_failed"
    assert exc.value.retryable is False
    assert gp.read_bytes() == before, "битый граф перезаписан вслепую"


def test_legacy_rerun_blocked_is_an_error_with_reason(tmp_path):
    gp = tmp_path / "graph_validated.json"
    legacy = _legacy_graph()
    _write(gp, legacy)
    with pytest.raises(OcrRerunBlockedError) as exc:
        merge_ocr_result_into_graph(
            gp, _ocr_file(tmp_path, list(reversed(LEGACY_RUN))), new_run=True)
    assert "правки оператора" in str(exc.value)
    assert _read(gp) == legacy, "граф оператора тронут"


# ───────────────────────── 3. задача OCR ─────────────────────────

@pytest.mark.parametrize("err", [
    OcrGraphMergeError("граф не читается", stage="ocr"),
    OcrRerunBlockedError("старый лист с правками", stage="ocr"),
])
def test_ocr_task_merge_error_fails_stage_without_retry(bench, err):
    calls, db, task_module, set_merge, _tmp = bench

    def _boom(graph_path, ocr_path, **_kw):
        calls.append("merge")
        raise err

    set_merge(_boom)
    result = task_module.task_run_ocr.apply(args=[UID], throw=False)

    assert result.failed(), result.result
    assert "persist_failed_attempt" not in calls, (
        "ошибка слияния ушла в автоповтор — весь OCR считался бы заново")
    assert "fail_stage" in calls and "set_diagram_error:ocr" in calls, calls
    assert "complete_stage" not in calls, calls
    assert db.committed == [], db.committed


# ───────────────────────── 4. запись без If-Match ─────────────────────────

def test_save_without_if_match_logs_uid_and_revision(server, caplog):
    g = _read(server.gp)
    with caplog.at_level(logging.WARNING, logger="app.api.validation"):
        out = _save(server, copy.deepcopy(g))
    hits = [r for r in caplog.records
            if getattr(r, "event", None) == "graph_save_without_if_match"]
    assert hits, [r.getMessage() for r in caplog.records]
    msg = hits[0].getMessage()
    assert str(server.uid) in msg and str(out["revision"]) in msg, msg


def test_save_with_if_match_does_not_warn(server, caplog):
    g = _read(server.gp)
    with caplog.at_level(logging.WARNING, logger="app.api.validation"):
        _save(server, copy.deepcopy(g),
              if_match=str(graph_store.revision_of(g)))
    assert not [r for r in caplog.records
                if getattr(r, "event", None) == "graph_save_without_if_match"]


# ───────────────────────── 5. binding/apply ─────────────────────────

def _binding(server, text):
    from app.models import ArtifactType
    bp = server.tmp / str(server.uid) / "ocr_binding" / "ocr_binding.json"
    bp.parent.mkdir(parents=True, exist_ok=True)
    bp.write_text(text, encoding="utf-8")
    server.db.arts[ArtifactType.OCR_BINDING] = SimpleNamespace(
        file_path=str(bp.relative_to(server.tmp)))


def test_binding_apply_on_broken_binding_json_is_422_with_log(server, caplog):
    import app.api.ocr as api_ocr
    _binding(server, '{"bindings": [')
    before = server.gp.read_bytes()
    with caplog.at_level(logging.ERROR, logger="app.api.ocr"):
        with pytest.raises(HTTPException) as exc:
            asyncio.run(api_ocr.apply_ocr_binding(server.uid, db=server.db))
    assert exc.value.status_code == 422
    assert any(str(server.uid) in r.getMessage() for r in caplog.records)
    assert server.gp.read_bytes() == before


def test_binding_apply_on_non_object_bindings_is_422(server):
    import app.api.ocr as api_ocr
    _binding(server, json.dumps({"bindings": ["pump_1"]}))
    with pytest.raises(HTTPException) as exc:
        asyncio.run(api_ocr.apply_ocr_binding(server.uid, db=server.db))
    assert exc.value.status_code == 422


def test_binding_apply_on_broken_graph_is_422_with_log(server, caplog):
    import app.api.ocr as api_ocr
    _binding(server, json.dumps({"bindings": [
        {"node_id": "pump_1", "text": "10LAC10AP001"}]}))
    server.gp.write_text('{"nodes": [', encoding="utf-8")
    with caplog.at_level(logging.ERROR, logger="app.api.ocr"):
        with pytest.raises(HTTPException) as exc:
            asyncio.run(api_ocr.apply_ocr_binding(server.uid, db=server.db))
    assert exc.value.status_code == 422
    assert any(str(server.uid) in r.getMessage() for r in caplog.records)
    assert server.gp.read_text(encoding="utf-8") == '{"nodes": ['


# ───────────────────────── 6. строка артефакта ─────────────────────────

def test_graph_validated_row_is_updated_in_place(server):
    from app.models import ArtifactType
    row = server.db.arts[ArtifactType.GRAPH_VALIDATED]
    _save(server, _read(server.gp))
    assert server.db.deleted == [], "строку снесли и вставили заново"
    assert server.db.added == []
    assert row.file_size == server.gp.stat().st_size
