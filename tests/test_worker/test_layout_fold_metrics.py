# -*- coding: utf-8 -*-
"""Свёртка vc4 в задаче раскладки (п. 32 плана работ, vc4 F1): что воркер
пишет в метрики стадии и в лог.

Метрики стадии `layout`, когда свёртка запрошена, — `fold` (имя свёртки),
`fold_failed` (None | причина отката на штатный путь), `t_fold` (с); при
выключенной (FOLD=none / fold="") ключей свёртки нет, как в 06e1e74; строка
лога с uid: отказ свёртки — WARNING с причиной, успех — INFO со временем.
`SoftTimeLimitExceeded` посреди свёртки — честный отказ стадии, не откат.

Изоляция (канон `docs/TESTING.md §6`, как `test_ocr_ready_after_merge.py`):
БД — поддельная сессия, файлы — `tmp_path`; задача и раскладка настоящие.
"""
import json
import logging
import sys
import types
import uuid
from pathlib import Path

import pytest

pytest.importorskip("celery")
pytest.importorskip("shapely", reason="раскладка судит наложения через shapely")
pytest.importorskip("scipy", reason="свёртка решает LP через scipy (HiGHS)")

from app.models import Diagram                              # noqa: E402

UID = "f01d0000-1111-2222-3333-444455556666"
GRAPH = (Path(__file__).resolve().parents[1] / "fixtures" / "graph"
         / "d74eb9f1.json")


class FakeQuery:
    def __init__(self, answer):
        self._answer = answer

    def filter(self, *args, **kwargs):
        return self

    def first(self):
        return self._answer


class FakeDB:
    def __init__(self, diagram):
        self.diagram = diagram
        self.added = []

    def query(self, model):
        return FakeQuery(self.diagram if model is Diagram else None)

    def execute(self, stmt):
        # Сторож поколения (sw-gen, `generation_guard.capture_for_task` и
        # `check_before_commit`) читает номер листа: лист есть, поколение NULL.
        from unittest.mock import MagicMock
        result = MagicMock()
        result.first.return_value = (None,)
        result.scalars.return_value.all.return_value = []
        return result

    def add(self, obj):
        self.added.append(obj)

    def commit(self):
        pass

    def rollback(self):
        pass

    def close(self):
        pass


class FakeStage:
    id = 7
    status = None


@pytest.fixture
def bench(tmp_path, monkeypatch):
    monkeypatch.setenv("STORAGE_PATH", str(tmp_path))
    gdir = tmp_path / UID / "graph"
    gdir.mkdir(parents=True)
    (gdir / "graph_validated.json").write_text(
        GRAPH.read_text(encoding="utf-8"), encoding="utf-8")

    import worker.tasks.layout as task_module
    import worker.utils.db_helpers as helpers
    import app.db.session as session_module

    diagram = Diagram()
    diagram.uid = uuid.UUID(UID)
    db = FakeDB(diagram)
    monkeypatch.setattr(session_module, "SessionLocal", lambda: db)
    monkeypatch.setattr(task_module, "check_deleted", lambda *a, **kw: False)
    monkeypatch.setattr(helpers, "start_stage", lambda *a, **kw: FakeStage())

    seen = {"complete": None, "fail": None}
    monkeypatch.setattr(task_module, "complete_stage",
                        lambda stage, payload=None: seen.update(complete=payload))
    monkeypatch.setattr(task_module, "fail_stage",
                        lambda stage, msg, trace=None, exc=None:
                        seen.update(fail=msg))
    return task_module, seen, gdir / "graph_canvas.json"


def _run(task_module):
    return task_module.task_run_layout.apply(args=[UID], throw=False)


def _records(caplog):
    return [r for r in caplog.records if UID in r.getMessage()]


def test_vc4_metrics_and_log(bench, monkeypatch, caplog):
    """По умолчанию (FOLD не задана) — свёртка: имя, отказа нет, время."""
    task_module, seen, canvas = bench
    monkeypatch.delenv("FOLD", raising=False)
    with caplog.at_level(logging.INFO):
        res = _run(task_module)
    assert res.successful(), res.result
    m = seen["complete"]
    assert m["fold"] == "vlsi_compact" and m["fold_failed"] is None
    assert isinstance(m["t_fold"], float) and m["t_fold"] >= 0.0
    assert canvas.exists()
    assert any("свёртка vlsi_compact" in r.getMessage()
               for r in _records(caplog)), [r.getMessage() for r in caplog.records]


@pytest.mark.parametrize("env", ["none", None])
def test_standard_path_metrics(env, bench, monkeypatch):
    """Свёртка выключена (FOLD=none или fold="" без FOLD) — штатный путь:
    метрики стадии как в базе 06e1e74, ключей свёртки нет (ревью Fable R1)."""
    import functools

    from modules.graph.core import layout as L

    task_module, seen, _canvas = bench
    if env is None:
        monkeypatch.delenv("FOLD", raising=False)
        monkeypatch.setattr(L, "LayoutParams",
                            functools.partial(L.LayoutParams, fold=""))
    else:
        monkeypatch.setenv("FOLD", env)
    assert _run(task_module).successful()
    assert set(seen["complete"]) == {"defects_before", "defects_after",
                                     "nodes", "source_sha"}


def test_fold_failure_is_in_metrics_and_log(bench, monkeypatch, caplog):
    """Отказ свёртки — холст всё равно записан (штатным путём), причина — в
    метриках стадии и строкой WARNING с uid."""
    task_module, seen, canvas = bench
    monkeypatch.setenv("FOLD", "../evil")
    with caplog.at_level(logging.INFO):
        res = _run(task_module)
    assert res.successful(), res.result
    m = seen["complete"]
    assert m["fold"] == "../evil"
    assert m["fold_failed"].startswith("ValueError: fold: недопустимое имя")
    assert m["t_fold"] is None
    assert canvas.exists()
    warn = [r for r in _records(caplog) if r.levelno == logging.WARNING]
    assert warn and "ValueError" in warn[0].getMessage()


def test_soft_time_limit_inside_fold_fails_the_stage(bench, monkeypatch):
    """Таймаут Celery посреди свёртки — не откат на штатный путь: стадия
    честно отказывает, холст не пишется."""
    from celery.exceptions import SoftTimeLimitExceeded

    from modules.graph.core import layout as L

    task_module, seen, canvas = bench
    mod = types.ModuleType(f"{L.__name__}.fold_zz_slow")

    def fold(graph, params):
        raise SoftTimeLimitExceeded()

    mod.fold = fold
    monkeypatch.setitem(sys.modules, mod.__name__, mod)
    monkeypatch.setenv("FOLD", "zz_slow")
    res = _run(task_module)
    assert res.failed()
    assert isinstance(res.result, SoftTimeLimitExceeded)
    assert seen["complete"] is None
    assert seen["fail"] == "Раскладка не уложилась в лимит времени"
    assert not canvas.exists()
