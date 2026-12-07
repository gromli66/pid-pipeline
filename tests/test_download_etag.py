# -*- coding: utf-8 -*-
"""ETag скачивания и сессионный кэш оригинала в клиенте (п. 50 плана работ).

Сервер (`app/api/diagrams.py::download_artifact`) отдаёт ETag по СОДЕРЖИМОМУ и
на совпавший If-None-Match отвечает 304 без тела. Клиент
(`ui/services/api_client.py::APIClient.download_artifact`) держит оригинал листа
в сессионном кэше по (uid, тип) и переспрашивает с If-None-Match.

Судится настоящий HTTP: FastAPI-приложение с настоящими роутерами скачивания и
рамки, `AsyncSession` подделана, `StorageService` смотрит во временный каталог.
Клиент ходит в это приложение через `TestClient` (он и есть `httpx.Client`),
поэтому сквозной тест видит реальные коды ответов, а не наши ожидания о них.

Red-team: ETag после отката рамки (бэкап возвращается со старым mtime), правка
файла посреди подсчёта тега, пропавшая копия в кэше клиента, параллельные
скачивания одного листа.
"""
import asyncio
import hashlib
import threading
import uuid
from types import SimpleNamespace
from pathlib import Path

import sys

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import app.api.diagrams as diagrams_api
import app.api.frame as frame_api
import app.api.rollback as rollback_api
import app.services.storage as storage_mod
from app.db import get_async_db
from app.models import Artifact, ArtifactType, Diagram, DiagramStatus
from app.models.stage import ProcessingStage
from ui.services import api_client as api_mod

UID = uuid.UUID("5e7a9c11-2222-4333-8444-555566667777")
RAW = b"\x89PNG RAW ORIGINAL " + bytes(range(256)) * 64
CLEANED = b"\x89PNG CLEANED " + bytes(range(255, -1, -1)) * 64


# ── харнесс ──────────────────────────────────────────────────────────────

class _Result:
    def __init__(self, obj=None, rowcount=0):
        self._obj = obj
        self.rowcount = rowcount

    def scalar_one_or_none(self):
        return self._obj

    def scalars(self):
        # close_stale_stages (sw-gen): незавершённых стадий задач у листа нет
        return SimpleNamespace(all=lambda: [])


class FakeDB:
    """Поверхность `AsyncSession` скачивания, рамки и отката: строки — в словаре."""

    def __init__(self, diagram):
        self.diagram = diagram
        self.artifacts: dict = {}
        self.commits = 0

    async def execute(self, stmt):
        from sqlalchemy.sql.dml import Delete

        if isinstance(stmt, Delete):
            hit = 0
            for _k, value in stmt.compile().params.items():
                values = value if isinstance(value, (list, tuple)) else [value]
                for v in values:
                    if isinstance(v, ArtifactType) and self.artifacts.pop(v, None) is not None:
                        hit += 1
            return _Result(rowcount=hit)
        entity = stmt.column_descriptions[0]["entity"]
        if entity is Diagram:
            return _Result(self.diagram)
        if entity is ProcessingStage:
            return _Result()
        wanted = list(stmt.whereclause.clauses)[1].right.value
        return _Result(self.artifacts.get(wanted))

    def add(self, obj):
        if isinstance(obj, Artifact):
            self.artifacts[obj.artifact_type] = obj

    async def delete(self, obj):
        self.artifacts.pop(obj.artifact_type, None)

    async def flush(self):
        pass

    async def commit(self):
        self.commits += 1


def _artifact(art_type, rel):
    art = Artifact()
    art.diagram_uid = UID
    art.artifact_type = art_type
    art.file_path = rel
    art.file_size = 0
    art.mime_type = "image/png"
    return art


@pytest.fixture
def sheet(tmp_path, monkeypatch):
    """Лист в хранилище: оригинал на диске, строка ORIGINAL_IMAGE, статус uploaded."""
    from app.config import settings

    monkeypatch.setattr(settings, "STORAGE_PATH", str(tmp_path))
    monkeypatch.setattr(storage_mod.settings, "STORAGE_PATH", str(tmp_path))
    diagrams_api._ETAG_CACHE.clear()
    orig = tmp_path / str(UID) / "original"
    orig.mkdir(parents=True)
    (orig / "image.png").write_bytes(RAW)

    diagram = Diagram()
    diagram.uid = UID
    diagram.status = DiagramStatus.UPLOADED
    diagram.original_filename = "sheet.png"
    diagram.project_code = "thermohydraulics"
    db = FakeDB(diagram)
    db.artifacts[ArtifactType.ORIGINAL_IMAGE] = _artifact(
        ArtifactType.ORIGINAL_IMAGE, f"{UID}/original/image.png")
    return db, orig


@pytest.fixture
def http(sheet):
    db, _orig = sheet
    app = FastAPI()
    app.include_router(diagrams_api.router, prefix="/api/diagrams")
    app.include_router(frame_api.router, prefix="/api/frame")

    async def _db():
        yield db

    app.dependency_overrides[get_async_db] = _db
    with TestClient(app, base_url="http://testserver") as client:
        yield client


URL = f"/api/diagrams/{UID}/download/original_image"


# ── сервер ───────────────────────────────────────────────────────────────

def test_second_download_is_304(http):
    first = http.get(URL)
    assert first.status_code == 200
    assert first.content == RAW
    etag = first.headers["etag"]
    assert etag.startswith('"') and etag.endswith('"')

    second = http.get(URL, headers={"If-None-Match": etag})
    assert second.status_code == 304
    assert second.content == b""
    assert second.headers["etag"] == etag


def test_frame_save_makes_it_200_again(http):
    etag = http.get(URL).headers["etag"]
    saved = http.post(f"/api/frame/{UID}/save",
                      files={"file": ("clean.png", CLEANED, "image/png")})
    assert saved.status_code == 200, saved.text

    after = http.get(URL, headers={"If-None-Match": etag})
    assert after.status_code == 200
    assert after.content == CLEANED
    assert after.headers["etag"] != etag


def test_if_none_match_forms(http):
    etag = http.get(URL).headers["etag"]
    assert http.get(URL, headers={"If-None-Match": f"W/{etag}"}).status_code == 304
    assert http.get(URL, headers={"If-None-Match": f'"x", {etag}'}).status_code == 304
    assert http.get(URL, headers={"If-None-Match": "*"}).status_code == 304
    assert http.get(URL, headers={"If-None-Match": '"other"'}).status_code == 200


def test_etag_follows_bytes_not_file(sheet, tmp_path):
    """Те же байты другим файлом — тот же тег; другие байты того же размера — другой."""
    a = tmp_path / "a.bin"
    b = tmp_path / "b.bin"
    a.write_bytes(RAW)
    b.write_bytes(RAW)
    assert diagrams_api._file_etag(a) == diagrams_api._file_etag(b)
    b.write_bytes(RAW[:-1] + b"\x00")
    assert diagrams_api._file_etag(a) != diagrams_api._file_etag(b)


def test_red_team_etag_after_frame_rollback(sheet, http, monkeypatch):
    """Откат за рамку возвращает бэкап со СТАРЫМ mtime (`os.replace`).

    Тег по mtime/размеру тут полагался бы на зернистость часов ФС; по
    содержимому — клиент, державший очищенный лист, получает сырой (200), а
    державший сырой до очистки — честный 304 (байты те же).
    """
    db, orig = sheet

    async def _no_layout(uid, db, force=False):
        return None

    monkeypatch.setattr(rollback_api, "dispatch_layout", _no_layout)

    raw_tag = http.get(URL).headers["etag"]
    assert http.post(f"/api/frame/{UID}/save",
                     files={"file": ("c.png", CLEANED, "image/png")}).status_code == 200
    db.diagram.status = DiagramStatus.FRAME_CLEANED
    clean = http.get(URL)
    assert clean.content == CLEANED
    clean_tag = clean.headers["etag"]
    assert (orig / "image_raw.png").read_bytes() == RAW

    asyncio.run(rollback_api.rollback_diagram(
        UID, target_status="uploaded", db=db, preserve_ocr=False, preserve_contours=False))
    assert (orig / "image.png").read_bytes() == RAW
    assert not (orig / "image_raw.png").exists()

    after_clean = http.get(URL, headers={"If-None-Match": clean_tag})
    assert after_clean.status_code == 200
    assert after_clean.content == RAW
    assert http.get(URL, headers={"If-None-Match": raw_tag}).status_code == 304


@pytest.mark.skipif(sys.platform == "win32", reason="на win32 подмену «тот же размер + mtime» не видно: st_ctime на NTFS — время создания, inode при записи на месте прежний; сервер и воркер — Linux (сводка роя 07.12)")
def test_red_team_same_size_same_mtime_is_not_304(sheet, http):
    """Другие байты того же размера с тем же mtime — Starlette-тег (mtime+размер)
    совпал бы и отдал клиенту устаревший лист. Наш — по содержимому."""
    import os

    _db, orig = sheet
    path = orig / "image.png"
    etag = http.get(URL).headers["etag"]
    st = os.stat(path)
    forged = bytes(reversed(RAW))
    assert len(forged) == len(RAW) and forged != RAW
    path.write_bytes(forged)
    os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns))

    after = http.get(URL, headers={"If-None-Match": etag})
    assert after.status_code == 200
    assert after.content == forged


def test_red_team_file_rewritten_while_hashing(sheet, monkeypatch):
    """Запись поверх посреди подсчёта: тега нет, в кэш ничего не легло."""
    _db, orig = sheet
    path = orig / "image.png"
    real = diagrams_api._etag_stat_key
    calls = {"n": 0}

    def flaky(p):
        calls["n"] += 1
        key = real(p)
        return key if calls["n"] == 1 else key + ("changed",)

    monkeypatch.setattr(diagrams_api, "_etag_stat_key", flaky)
    assert diagrams_api._file_etag(path) is None
    assert diagrams_api._ETAG_CACHE == {}


def test_missing_file_is_404(sheet, http):
    _db, orig = sheet
    (orig / "image.png").unlink()
    assert http.get(URL).status_code == 404


# ── клиент ───────────────────────────────────────────────────────────────

@pytest.fixture
def api(http):
    client = api_mod.APIClient(base_url="http://testserver", max_retries=0)
    client._client.close()
    client._client = http
    seen = []
    http.event_hooks = {"request": [], "response": [lambda r: seen.append(r.status_code)]}
    client.seen = seen
    yield client
    cache_dir = client._artifact_cache_dir
    client.close()
    assert cache_dir is None or not Path(cache_dir).exists()


def test_client_two_downloads_second_is_304_then_200_after_frame_save(api, tmp_path):
    """Приёмка п. 50: два скачивания → второе 304; после `/frame/save` → 200."""
    d1, d2, d3 = tmp_path / "1.png", tmp_path / "2.png", tmp_path / "3.png"
    api.download_artifact(str(UID), "original_image", d1)
    api.download_artifact(str(UID), "original_image", d2)
    assert api.seen == [200, 304]
    assert d1.read_bytes() == d2.read_bytes() == RAW

    api.save_cleaned_image(str(UID), _write(tmp_path / "c.png", CLEANED))
    api.download_artifact(str(UID), "original_image", d3)
    assert api.seen[-1] == 200
    assert d3.read_bytes() == CLEANED
    # и снова из кэша, уже новой версии
    api.download_artifact(str(UID), "original_image", d1)
    assert api.seen[-1] == 304
    assert d1.read_bytes() == CLEANED


def test_client_dest_file_tampering_does_not_poison_cache(api, tmp_path):
    """Вызывающий портит свой `dest` — кэш живёт в своём каталоге."""
    dest = tmp_path / "x.png"
    api.download_artifact(str(UID), "original_image", dest)
    dest.write_bytes(b"edited by someone")
    api.download_artifact(str(UID), "original_image", dest)
    assert api.seen == [200, 304]
    assert dest.read_bytes() == RAW


def test_client_lost_cache_copy_refetches(api, tmp_path):
    dest = tmp_path / "x.png"
    api.download_artifact(str(UID), "original_image", dest)
    (_etag, cached_path) = api._artifact_cache[(str(UID), "original_image")]
    Path(cached_path).unlink()
    api.download_artifact(str(UID), "original_image", dest)
    assert api.seen == [200, 304, 200]
    assert dest.read_bytes() == RAW


def test_client_other_types_not_cached(api, sheet, tmp_path):
    db, orig = sheet
    (orig / "m.png").write_bytes(b"MASK")
    db.artifacts[ArtifactType.NODE_MASK] = _artifact(ArtifactType.NODE_MASK, f"{UID}/original/m.png")
    for _ in range(2):
        api.download_artifact(str(UID), "node_mask", tmp_path / "m.png")
    assert api.seen == [200, 200]
    assert api._artifact_cache == {}


def test_client_parallel_downloads_of_one_sheet(api, tmp_path):
    """Вкладки качают лист одновременно: у всех верные байты, запись кэша согласована."""
    errors = []

    def worker(i):
        try:
            for j in range(5):
                d = tmp_path / f"p{i}_{j}.png"
                api.download_artifact(str(UID), "original_image", d)
                assert d.read_bytes() == RAW
        except Exception as exc:  # noqa: BLE001 — собрать и упасть в главном потоке
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == []
    etag, path = api._artifact_cache[(str(UID), "original_image")]
    assert Path(path).read_bytes() == RAW
    assert 304 in api.seen


def _write(path, data):
    path.write_bytes(data)
    return path


def test_red_team_write_between_hash_and_send_not_cached(api, sheet, tmp_path, monkeypatch):
    """Ревью R1: `/frame/save` лёг между хэшем и отдачей — тело C пришло с ETag(RAW).

    Клиент не должен класть такую пару в кэш: после отката рамки (на сервере
    снова RAW) If-None-Match: ETag(RAW) дал бы 304 и клиент показал бы C.
    """
    db, orig = sheet
    real = diagrams_api._file_etag
    hit = {"on": True}

    def etag_then_frame_save(path):
        tag = real(path)                                   # тег по RAW
        if hit["on"]:
            (orig / "image.png").write_bytes(CLEANED)      # запись после хэша, до отдачи
        return tag

    monkeypatch.setattr(diagrams_api, "_file_etag", etag_then_frame_save)
    dest = tmp_path / "out.png"
    api.download_artifact(str(UID), "original_image", dest)
    hit["on"] = False
    assert dest.read_bytes() == CLEANED                    # тело отдано как есть
    assert (str(UID), "original_image") not in api._artifact_cache

    (orig / "image.png").write_bytes(RAW)                  # откат рамки
    api.download_artifact(str(UID), "original_image", dest)
    assert api.seen == [200, 200]
    assert dest.read_bytes() == RAW


def test_client_caches_only_sha256_strong_etag():
    content = b"PNG-BYTES"
    good = '"' + hashlib.sha256(content).hexdigest() + '"'
    assert api_mod._etag_is_digest_of(good, content)
    assert not api_mod._etag_is_digest_of(good, content + b"x")
    assert not api_mod._etag_is_digest_of("W/" + good, content)
    assert not api_mod._etag_is_digest_of(good.strip('"'), content)
    assert not api_mod._etag_is_digest_of('"abc"', content)
