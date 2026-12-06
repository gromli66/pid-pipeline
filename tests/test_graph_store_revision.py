# -*- coding: utf-8 -*-
"""Одна точка записи графа: ревизия + замок (починка ревью п. 23, 07.12).

Дефект. Граф `graph_validated.json` писали трое — `/graph/save` (вкладка
«Привязка подписей» льёт его ЦЕЛИКОМ, в том числе автосохранением),
`/ocr/binding/apply` и слияние OCR в воркере — и ни у кого не было ни
ревизии, ни замка. Вкладка, открытая с прогоном OCR №1, после перезапуска
OCR молча затирала прогон №2 (блоки `r2_*`, надгробия).

Клетки:
  1. сохранение со старой ревизией -> 409, граф на диске не тронут;
  2. слияние OCR идёт через ту же точку (поднимает ревизию), и сценарий
     «вкладка открыта -> повторный OCR -> вкладка сохраняет» отбивается 409;
  3. `binding/apply` пишет через ту же точку;
  4. замок разводит писателей (запись под чужим замком ждёт, а не пишет);
  5. клиент шлёт ревизию заголовком `If-Match`.
"""
import asyncio
import copy
import json
import threading
import time
import uuid
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from app.services import graph_store
from app.services.ocr_graph_merge import merge_ocr_result_into_graph
from modules.graph.core import text_binding as tb

RUN1 = [
    {"bbox": [100, 100, 180, 114], "text": "10LAC10AP001", "confidence": 0.9},
    {"bbox": [300, 200, 380, 214], "text": "10LAC20AA101", "confidence": 0.8},
]
RUN2 = RUN1[:1] + [
    {"bbox": [600, 400, 680, 414], "text": "10LAC40CC001", "confidence": 0.9},
]


def _write(path, obj):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj, ensure_ascii=False), encoding="utf-8")


def _read(path):
    return json.loads(path.read_text(encoding="utf-8"))


def _merge(tmp_path, gp, blocks, name):
    p = tmp_path / f"{name}.json"
    _write(p, {"target": copy.deepcopy(blocks), "secondary": []})
    return merge_ocr_result_into_graph(gp, p, new_run=True)


# ───────────────────────── харнесс сервера ─────────────────────────

class _Res:
    def __init__(self, obj):
        self._obj = obj

    def scalar_one_or_none(self):
        return self._obj


class _DB:
    def __init__(self, diagram, arts):
        self.diagram, self.arts = diagram, arts
        self.commits, self.added, self.deleted = 0, [], []

    async def execute(self, stmt):
        from app.models import Diagram
        if stmt.column_descriptions[0]["entity"] is Diagram:
            return _Res(self.diagram)
        kind = stmt.compile().params.get("artifact_type_1")
        return _Res(self.arts.get(kind))

    async def commit(self):
        self.commits += 1

    async def flush(self):
        pass

    def add(self, obj):
        self.added.append(obj)

    async def delete(self, obj):
        self.deleted.append(obj)


class _Upload:
    def __init__(self, obj):
        self._b = json.dumps(obj, ensure_ascii=False).encode("utf-8")

    async def read(self):
        return self._b


@pytest.fixture
def server(tmp_path, monkeypatch):
    """Хранилище в tmp + диаграмма в `ocr_completed` с графом после прогона 1."""
    import app.services.storage as storage_mod
    from app.models import ArtifactType, DiagramStatus

    monkeypatch.setattr(storage_mod.settings, "STORAGE_PATH", str(tmp_path))
    uid = uuid.uuid4()
    gp = tmp_path / str(uid) / "graph" / "graph_validated.json"
    _write(gp, {"nodes": [{"id": "pump_1"}], "links": []})
    assert _merge(tmp_path, gp, RUN1, "ocr1") == 2
    diagram = SimpleNamespace(status=DiagramStatus.OCR_COMPLETED,
                              error_message=None, error_stage=None,
                              project_code=None)
    rel = str(gp.relative_to(tmp_path))
    arts = {ArtifactType.GRAPH_VALIDATED: SimpleNamespace(file_path=rel)}
    return SimpleNamespace(uid=uid, gp=gp, db=_DB(diagram, arts),
                           tmp=tmp_path)


def _save(server, graph, if_match=None):
    from app.api.validation import save_validated_graph
    kw = {} if if_match is None else {"if_match": if_match}
    return asyncio.run(save_validated_graph(
        server.uid, file=_Upload(graph), db=server.db, **kw))


# ───────────────────────── клетки ─────────────────────────

def test_ocr_merge_raises_revision(server):
    """Слияние OCR пишет через точку: ревизия растёт с каждым прогоном."""
    r1 = graph_store.revision_of(_read(server.gp))
    assert r1 >= 1
    assert _merge(server.tmp, server.gp, RUN2, "ocr2") == 2
    assert graph_store.revision_of(_read(server.gp)) == r1 + 1


def test_tab_open_then_ocr_rerun_then_save_is_409(server):
    """Сценарий ревью: вкладка открыта с прогоном 1 -> перезапуск OCR ->
    воркер вливает прогон 2 -> вкладка сохраняет. Прогон 2 обязан выжить."""
    opened = _read(server.gp)                       # вкладка скачала граф
    base = graph_store.revision_of(opened)
    assert _merge(server.tmp, server.gp, RUN2, "ocr2") == 2
    after_ocr = _read(server.gp)
    assert any(b["id"].startswith("r2_") for b in after_ocr["text_blocks"])

    opened["nodes"][0]["kks_full"] = "правка вкладки"
    with pytest.raises(HTTPException) as exc:
        _save(server, opened, if_match=f'"{base}"')
    assert exc.value.status_code == 409
    assert "изменён" in exc.value.detail
    assert _read(server.gp) == after_ocr            # прогон 2 не затёрт


def test_save_with_current_revision_passes_and_bumps(server):
    g = _read(server.gp)
    base = graph_store.revision_of(g)
    g["nodes"][0]["kks_full"] = "10LAC10AP001"
    out = _save(server, g, if_match=str(base))
    assert out["revision"] == base + 1
    disk = _read(server.gp)
    assert graph_store.revision_of(disk) == base + 1
    assert disk["nodes"][0]["kks_full"] == "10LAC10AP001"
    # Повторное сохранение той же (уже устаревшей) базой — 409.
    with pytest.raises(HTTPException) as exc:
        _save(server, g, if_match=str(base))
    assert exc.value.status_code == 409


def test_save_without_revision_still_goes_through_the_point(server):
    """Клиенты без ревизии (графовые вкладки) пишут безусловно, но через ту
    же точку: ревизия растёт, и вкладка привязки увидит конфликт."""
    g = _read(server.gp)
    base = graph_store.revision_of(g)
    out = _save(server, copy.deepcopy(g))
    assert out["revision"] == base + 1
    with pytest.raises(HTTPException) as exc:
        _save(server, g, if_match=str(base))
    assert exc.value.status_code == 409


def test_garbage_if_match_is_400_not_blind_write(server):
    g = _read(server.gp)
    before = server.gp.read_bytes()
    with pytest.raises(HTTPException) as exc:
        _save(server, g, if_match='"abc"')
    assert exc.value.status_code == 400
    assert server.gp.read_bytes() == before


def test_binding_apply_goes_through_the_point(server):
    import app.api.ocr as api_ocr
    from app.models import ArtifactType

    bp = server.tmp / str(server.uid) / "ocr_binding" / "ocr_binding.json"
    _write(bp, {"version": 2, "bindings": [
        {"node_id": "pump_1", "text": "10LAC10AP001"}]})
    server.db.arts[ArtifactType.OCR_BINDING] = SimpleNamespace(
        file_path=str(bp.relative_to(server.tmp)))
    base = graph_store.revision_of(_read(server.gp))
    out = asyncio.run(api_ocr.apply_ocr_binding(server.uid, db=server.db))
    assert out["updated_nodes"] == 1
    assert out["revision"] == base + 1
    assert out["base_revision"] == base
    disk = _read(server.gp)
    assert disk["nodes"][0]["kks_full"] == "10LAC10AP001"
    assert graph_store.revision_of(disk) == base + 1


def test_lock_serialises_writers(tmp_path):
    """Под чужим замком запись ждёт; с коротким сроком — честный отказ."""
    gp = tmp_path / "graph_validated.json"
    _write(gp, {"nodes": []})
    held, release = threading.Event(), threading.Event()

    def holder():
        with graph_store.graph_lock(gp):
            held.set()
            release.wait(5)

    th = threading.Thread(target=holder)
    th.start()
    assert held.wait(5)
    with pytest.raises(graph_store.GraphLockTimeout):
        with graph_store.graph_lock(gp, timeout=0.2):
            pass
    done = []
    writer = threading.Thread(target=lambda: done.append(
        graph_store.write_graph(gp, {"nodes": [1]})))
    writer.start()
    time.sleep(0.2)
    assert done == []                               # ждёт замок
    release.set()
    th.join(5)
    writer.join(5)
    assert done == [1]
    assert _read(gp)["nodes"] == [1]


def test_conflict_leaves_file_byte_identical(tmp_path):
    gp = tmp_path / "g.json"
    graph_store.write_graph(gp, {"a": 1})
    graph_store.write_graph(gp, {"a": 2})
    before = gp.read_bytes()
    with pytest.raises(graph_store.RevisionConflict) as exc:
        graph_store.write_graph(gp, {"a": 3}, base_revision=1)
    assert (exc.value.current, exc.value.expected) == (2, 1)
    assert gp.read_bytes() == before
    assert not list(tmp_path.glob("*.tmp"))


def test_if_match_parsing():
    assert graph_store.parse_if_match(None) is None
    assert graph_store.parse_if_match("*") is None
    assert graph_store.parse_if_match('"7"') == 7
    assert graph_store.parse_if_match('W/"7"') == 7
    assert graph_store.parse_if_match("7") == 7
    with pytest.raises(ValueError):
        graph_store.parse_if_match('"r7"')


def test_client_sends_if_match(tmp_path, monkeypatch):
    from ui.services.api_client import APIClient

    gp = tmp_path / "g.json"
    _write(gp, {"nodes": []})
    c = APIClient("http://x")
    seen = {}

    def fake(method, endpoint, **kw):
        seen.clear()
        seen.update(kw, endpoint=endpoint)
        return {"status": "saved", "revision": 4}

    monkeypatch.setattr(c, "_request", fake)
    out = c.upload_validated_graph("u", gp, base_revision=3)
    assert seen["headers"] == {"If-Match": '"3"'}
    assert out["revision"] == 4
    c.upload_validated_graph("u", gp)
    assert "If-Match" not in (seen.get("headers") or {})
    c.close()


# ───────────────────── red-team 07.12 ─────────────────────

def test_revision_never_reused_after_file_removed(tmp_path):
    """ABA: файл удалён откатом и записан заново — ревизия не начинается с
    1, иначе вкладка, открытая на старой «1», прошла бы If-Match."""
    gp = tmp_path / "graph_validated.json"
    graph_store.write_graph(gp, {"a": 1})
    stale = graph_store.write_graph(gp, {"a": 2})
    gp.unlink()
    fresh = graph_store.write_graph(gp, {"a": 3})
    assert fresh > stale
    with pytest.raises(graph_store.RevisionConflict):
        graph_store.write_graph(gp, {"a": 4}, base_revision=stale)


def test_noop_binding_apply_does_not_bump_revision(server):
    import app.api.ocr as api_ocr
    from app.models import ArtifactType

    bp = server.tmp / str(server.uid) / "ocr_binding" / "ocr_binding.json"
    _write(bp, {"version": 2, "bindings": []})
    server.db.arts[ArtifactType.OCR_BINDING] = SimpleNamespace(
        file_path=str(bp.relative_to(server.tmp)))
    before = server.gp.read_bytes()
    base = graph_store.revision_of(_read(server.gp))
    out = asyncio.run(api_ocr.apply_ocr_binding(server.uid, db=server.db))
    assert out["updated_nodes"] == 0
    assert out["revision"] is None
    assert server.gp.read_bytes() == before
    assert graph_store.revision_of(_read(server.gp)) == base
