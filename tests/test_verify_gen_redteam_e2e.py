"""Red-team e2e: настоящая task_run_layout на боевой конфигурации сессии, откат посреди счёта."""
import json

import pytest
from sqlalchemy import select

from test_verify_gen_redteam import (  # noqa: F401
    GRAPH, SHA, world, _rollback, _bump_only, _status, _row, guard,
)
from app.models import Artifact
from app.models.stage import ProcessingStage, StageStatus, StageType


def _prep(world, tmp_path, monkeypatch, during):
    import app.db.session as session_mod
    import modules.graph.core.layout as layout_mod
    import modules.graph.core.canvas_input as ci

    monkeypatch.setenv("STORAGE_PATH", str(tmp_path))
    gdir = tmp_path / str(world["uid"]) / "graph"
    gdir.mkdir(parents=True)
    (gdir / "graph_validated.json").write_text(json.dumps(GRAPH), encoding="utf-8")
    monkeypatch.setattr(session_mod, "SessionLocal", world["worker"])
    monkeypatch.setattr(ci, "to_canvas", lambda g: ({"graph": {}, "nodes": list(g["nodes"]), "edges": []}, None))

    calls = {"n": 0}

    def _layout(graph, params, stages=None):
        calls["n"] += 1
        if calls["n"] == 1:
            bound = guard.current()      # API — другой процесс: без привязки задачи
            task_id = guard.current_task_id()
            guard.release()
            try:
                during()
            finally:
                guard.bind(*bound, task_id=task_id)
        return graph, {"defects_before": 1, "defects_after": 0}

    monkeypatch.setattr(layout_mod, "layout", _layout)
    s = world["api"]()
    st = ProcessingStage(diagram_uid=world["uid"], stage_type=StageType.LAYOUT,
                         status=StageStatus.PENDING, attempt=1, celery_task_id="task-old",
                         metrics_json=json.dumps({"source_sha": SHA}))
    s.add(st)
    s.commit()
    sid = st.id
    s.close()
    return sid


def _run(world, sid, task_id='task-old'):
    from worker.tasks import layout as layout_task
    db = world["worker"]()
    _, gen = guard.read_generation(db, str(world["uid"]))
    db.close()
    guard.bind(str(world["uid"]), gen, task_id=task_id)
    layout_task.task_run_layout.push_request(id=task_id, retries=0)
    try:
        return layout_task.task_run_layout.run(world["uid"], sid, SHA)
    finally:
        layout_task.task_run_layout.pop_request()
        guard.release()


def test_e2e_rollback_mid_layout_then_new_task_completes(world, tmp_path, monkeypatch):
    out = {}
    sid = _prep(world, tmp_path, monkeypatch,
                lambda: out.update(_rollback(world, "ocr_completed")))
    with pytest.raises(guard.StaleGenerationError):
        _run(world, sid)
    assert _status(world, sid) is StageStatus.SKIPPED
    assert out["layout"]["status"] == "dispatched", out["layout"]
    new_id = out["layout"]["stage_id"]
    res = _run(world, new_id, 'task-new-1')                       # новая задача
    assert res["status"] == "ok", res
    assert _status(world, new_id) is StageStatus.COMPLETED
    assert _status(world, sid) is StageStatus.SKIPPED
    s = world["api"]()
    assert len(s.execute(select(Artifact)).scalars().all()) == 1
    s.close()


def test_e2e_race_stage_not_closed_r1_closes_it(world, tmp_path, monkeypatch):
    sid = _prep(world, tmp_path, monkeypatch, lambda: _bump_only(world))
    with pytest.raises(guard.StaleGenerationError):
        _run(world, sid)
    assert _status(world, sid) is StageStatus.FAILED, _row(world, sid)
    s = world["api"]()
    assert s.execute(select(Artifact)).scalars().all() == []
    s.close()
