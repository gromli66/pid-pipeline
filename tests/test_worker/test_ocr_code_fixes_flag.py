# -*- coding: utf-8 -*-
"""П. 20: авто-задача `task_run_ocr` передаёт флаг проекта `ocr.code_fixes` в
`run_ocr_pipeline_clean` — только настоящий True включает лечение.

Стенд — `bench` из `test_ocr_ready_after_merge.py` (настоящая задача, поддельные БД,
torch и pipeline_clean)."""
import sys
from pathlib import Path
from unittest.mock import MagicMock

import pytest

pytest.importorskip("celery")
sys.path.insert(0, str(Path(__file__).parent))
from test_ocr_ready_after_merge import UID, _ok_merge, bench  # noqa: E402,F401


@pytest.mark.parametrize("value, expected", [
    (True, True), (False, False), (MagicMock(), False), ("false", False),
])
def test_auto_task_passes_project_flag(bench, monkeypatch, value, expected):
    calls, db, task_module, set_merge, _tmp = bench
    set_merge(_ok_merge(calls))
    import app.services.project_loader as project_loader

    class _Loader:
        def load(self, code):
            cfg = MagicMock()
            cfg.ocr.enabled = True
            cfg.ocr.code_fixes = value
            return cfg

    monkeypatch.setattr(project_loader, "get_project_loader", lambda: _Loader())
    task_module.task_run_ocr.apply(args=[UID], throw=True)
    pipeline = sys.modules["modules.ocr.pipeline_clean"]
    assert pipeline.run_ocr_pipeline_clean.call_args.kwargs["code_fixes"] is expected
