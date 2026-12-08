# -*- coding: utf-8 -*-
"""Номер поколения листа — на ПОСТАНОВКЕ задачи из API (В4, шаг 2; дорожка A 08.12).

Сторож поколения (`worker/utils/generation_guard.py`) снимает задачу прошлого
поколения до начала работы, только если она несёт номер заголовком. Из API
номер не передавался: задача, поставленная до отката и дождавшаяся очереди
после него, брала номер листа при старте и считалась новой — считала и писала
поверх отката.

Клетки:
  1. сторож по коду: каждый вызов `send_task` / `apply_async` /
     `async_safe_dispatch` в `app/` передаёт `headers=`;
  2. `async_safe_dispatch` доносит заголовки до `send_task`;
  3. `POST /ocr/{uid}/start` ставит OCR с номером листа;
  4. `dispatch_headers` — номер из строки листа, NULL — тоже номер.
"""
import ast
import asyncio
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
_CALLS = {"send_task", "apply_async", "async_safe_dispatch"}


def _dispatch_calls():
    for path in sorted((ROOT / "app").rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            fn = node.func
            name = (fn.attr if isinstance(fn, ast.Attribute)
                    else fn.id if isinstance(fn, ast.Name) else None)
            # `asyncio.to_thread(celery_app.send_task, ...)` — отправка тоже
            if name == "to_thread" and node.args:
                inner = node.args[0]
                if isinstance(inner, ast.Attribute) and inner.attr == "send_task":
                    yield path, node
                continue
            if name in _CALLS:
                yield path, node


def test_every_api_dispatch_carries_generation():
    calls = list(_dispatch_calls())
    assert len(calls) >= 15, calls       # сторож не ослеп
    missing = [f"{p.relative_to(ROOT)}:{n.lineno}" for p, n in calls
               if not any(k.arg == "headers" for k in n.keywords)
               and not p.name == "dispatch.py"]
    assert not missing, f"постановка без номера поколения: {missing}"


def test_async_safe_dispatch_passes_headers(monkeypatch):
    from app.services import dispatch
    from worker.celery_app import celery_app

    seen = {}

    def _send(name, **kw):
        seen.update(kw)
        return SimpleNamespace(id="t-1")

    monkeypatch.setattr(celery_app, "send_task", _send)
    h = {"pid_generation": {"uid": "u", "gen": 4}}
    assert asyncio.run(dispatch.async_safe_dispatch(
        "worker.tasks.ocr.task_run_ocr", ["u"], queue="ocr", headers=h)) == "t-1"
    assert seen["headers"] == h


def test_ocr_start_sends_sheet_generation(monkeypatch):
    import app.api.ocr as api_ocr
    from app.models import DiagramStatus
    from worker.celery_app import celery_app

    uid = uuid.uuid4()
    diagram = SimpleNamespace(uid=uid, status=DiagramStatus.OCR_COMPLETED,
                              generation=5, project_code=None)

    class _Res:
        def __init__(self, obj):
            self._obj = obj

        def scalar_one_or_none(self):
            return self._obj

    class _DB:
        async def execute(self, stmt):
            from app.models import Diagram
            if stmt.column_descriptions[0]["entity"] is Diagram:
                return _Res(diagram)
            return _Res(None)

        async def commit(self):
            pass

        async def delete(self, obj):
            pass

        def add(self, obj):
            pass

    async def _no_block(*a, **kw):
        return None

    monkeypatch.setattr(api_ocr, "_rerun_blocked_reason", _no_block)
    seen = {}

    def _send(name, **kw):
        seen.update(kw)
        return SimpleNamespace(id="t-2")

    monkeypatch.setattr(celery_app, "send_task", _send)
    asyncio.run(api_ocr.start_ocr(uid, db=_DB()))
    assert seen["headers"] == {"pid_generation": {"uid": str(uid), "gen": 5}}


@pytest.mark.parametrize("gen", [None, 0, 7])
def test_dispatch_headers_from_sheet(gen):
    from app.services.sheet_generation import dispatch_headers
    uid = uuid.uuid4()
    assert dispatch_headers(SimpleNamespace(uid=uid, generation=gen)) == {
        "pid_generation": {"uid": str(uid), "gen": gen}}


# ───────────── сторож на старте: БД недоступна (дорожка A 08.12) ─────────────

def _db_down(*_a, **_kw):
    from sqlalchemy.exc import OperationalError
    raise OperationalError("SELECT generation", {}, Exception("server closed"))


def test_before_start_retries_when_db_is_down(monkeypatch):
    import worker.tasks.ocr as ocr_tasks
    from worker.utils import generation_guard as gg

    task = ocr_tasks.task_run_ocr
    monkeypatch.setattr(gg, "capture_for_task", _db_down)
    asked = []

    class _Retry(Exception):
        pass

    def _retry(**kw):
        asked.append(kw)
        return _Retry()

    monkeypatch.setattr(task, "retry", _retry)
    uid = str(uuid.uuid4())
    task.push_request(id="t-1", retries=0)
    try:
        with pytest.raises(_Retry):
            task.before_start("t-1", [uid], {})
    finally:
        task.pop_request()
    assert asked and asked[0]["countdown"] == gg.GUARD_DB_RETRY_S
    assert asked[0]["max_retries"] == gg.GUARD_DB_MAX_RETRIES


def test_before_start_gives_a_clear_refusal_after_retries(monkeypatch, caplog):
    import logging

    import worker.tasks.ocr as ocr_tasks
    from worker.utils import generation_guard as gg

    task = ocr_tasks.task_run_ocr
    monkeypatch.setattr(gg, "capture_for_task", _db_down)
    uid = str(uuid.uuid4())
    task.push_request(id="t-2", retries=gg.GUARD_DB_MAX_RETRIES)
    try:
        with caplog.at_level(logging.ERROR, logger=gg.logger.name):
            with pytest.raises(gg.GenerationUnavailable) as exc:
                task.before_start("t-2", [uid], {})
    finally:
        task.pop_request()
    assert uid in str(exc.value)
    assert any(uid in r.getMessage() for r in caplog.records)
