# -*- coding: utf-8 -*-
"""Проверка починки 07.12 (road/sw-fd2), red-team: дыры ревизии graph_validated (If-Match).

F1. Ревизии graph.json и graph_validated.json — два независимых счётчика.
    Вкладка, открытая на СЫРОМ graph.json (сохранённого графа ещё нет), шлёт
    If-Match = ревизия graph.json. Слияние OCR в graph.json поднимает её до 1;
    первое же сохранение другой вкладки создаёт graph_validated тоже с
    ревизией 1 -> вторая вкладка проходит If-Match и молча затирает первую.
F2. Файла нет -> любая база принимается. После отката + пересборки (статус
    снова BUILT) вкладка прошлого поколения с If-Match старой ревизии пишет
    свой граф как graph_validated нового поколения.
"""
import copy

import pytest
from fastapi import HTTPException

from app.services import graph_store
from tests.test_graph_store_revision import (  # noqa: F401
    RUN1, _merge, _read, _save, _write, server,
)


def test_f1_two_tabs_opened_on_raw_graph_second_save_must_conflict(server):
    from app.models import ArtifactType, DiagramStatus

    # Лист до первого сохранения: есть только graph.json, OCR влит в него.
    server.gp.unlink()
    for side in (".rev", ".lock"):
        p = server.gp.with_name(server.gp.name + side)
        if p.exists():
            p.unlink()
    raw = server.gp.with_name("graph.json")
    _write(raw, {"nodes": [{"id": "pump_1"}], "links": []})
    assert _merge(server.tmp, raw, RUN1, "ocr_raw") == 2   # воркер: graph.json
    server.db.arts.pop(ArtifactType.GRAPH_VALIDATED)
    server.db.diagram.status = DiagramStatus.BUILT

    tab_a = _read(raw)                       # обе вкладки скачали graph.json
    tab_b = copy.deepcopy(tab_a)
    base = graph_store.revision_of(tab_a)
    assert base == 1

    tab_a["nodes"][0]["class_name"] = "правка вкладки A"
    _save(server, tab_a, if_match=str(base))
    after_a = _read(server.gp)

    tab_b["nodes"][0]["class_name"] = "правка вкладки B"
    with pytest.raises(HTTPException) as exc:        # ждём 409
        _save(server, tab_b, if_match=str(base))
    assert exc.value.status_code == 409
    assert _read(server.gp) == after_a


@pytest.mark.xfail(strict=True, reason="🟡 F2 открыто: нет файла графа -> любая база; вкладка прошлого поколения после отката и пересборки пишет свой граф (дыра старше починки)")
def test_f2_stale_tab_after_rollback_and_rebuild_must_not_write(server):
    from app.api.rollback import unlink_artifact_files
    from app.models import ArtifactType, DiagramStatus

    stale = _read(server.gp)                 # вкладка открыта до отката
    base = graph_store.revision_of(stale)
    assert base >= 1

    # Откат к перекрёсткам сносит граф; пересборка кладёт новый graph.json
    # с другими id узлов, статус снова BUILT.
    unlink_artifact_files(server.uid, [ArtifactType.GRAPH_VALIDATED,
                                       ArtifactType.GRAPH_JSON])
    assert not server.gp.exists()
    _write(server.gp.with_name("graph.json"),
           {"nodes": [{"id": "node_0"}, {"id": "node_1"}], "links": []})
    server.db.arts.pop(ArtifactType.GRAPH_VALIDATED)
    server.db.diagram.status = DiagramStatus.BUILT

    stale["nodes"][0]["kks_full"] = "правка вкладки прошлого поколения"
    with pytest.raises(HTTPException) as exc:
        _save(server, stale, if_match=str(base))
    assert exc.value.status_code in (400, 409)
    assert not server.gp.exists(), (
        "граф прошлого поколения (узел pump_1) записан как graph_validated "
        "новой сборки")
