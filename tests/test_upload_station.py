# -*- coding: utf-8 -*-
"""Станция, тип листа и тип обозначений при загрузке (Ф1-Д.4, В9, В10).

Список станций — плоский файл `settings.STATIONS_FILE` вне git; значения
пишутся в колонки 0014. Старый клиент поля не шлёт → «станция неизвестна»
(NULL), а не отказ. Значение не из списка — 400 до любых записей.
"""
import asyncio
import io
import uuid
from types import SimpleNamespace

import pytest
from fastapi import HTTPException, UploadFile
from PIL import Image

import app.api.diagrams as diagrams_api
import app.services.storage as storage_mod
from app.models import Artifact, Diagram, Project
from app.services import sheet_meta


class _Result:
    def __init__(self, obj=None):
        self._obj = obj

    def scalar_one_or_none(self):
        return self._obj

    def scalars(self):
        return SimpleNamespace(first=lambda: None, all=lambda: [])

    def scalar(self):
        return 0


class FakeDB:
    """Сколько нужно `upload_diagram`: проект есть, дубликатов нет, номер 1."""

    def __init__(self):
        self.added = []
        self.commits = 0

    async def execute(self, stmt):
        descr = getattr(stmt, "column_descriptions", None)
        if descr and descr[0].get("entity") is Project:
            return _Result(SimpleNamespace(code="thermohydraulics"))
        return _Result()

    def add(self, obj):
        if isinstance(obj, Diagram) and obj.uid is None:
            obj.uid = uuid.uuid4()
        self.added.append(obj)

    async def flush(self):
        pass

    async def commit(self):
        self.commits += 1

    async def refresh(self, obj):
        pass

    @property
    def diagram(self):
        return next(o for o in self.added if isinstance(o, Diagram))


class _Loader:
    def load(self, code):
        return SimpleNamespace(code=code, name=code, cvat_project_name=code,
                               config_path="x")


def _png():
    buf = io.BytesIO()
    Image.new("RGB", (17, 11), (1, 2, 3)).save(buf, format="PNG")
    return buf.getvalue()


@pytest.fixture
def server(tmp_path, monkeypatch):
    from app.config import settings

    monkeypatch.setattr(settings, "STORAGE_PATH", str(tmp_path / "storage"))
    monkeypatch.setattr(storage_mod.settings, "STORAGE_PATH", str(tmp_path / "storage"))
    stations = tmp_path / "stations.txt"
    stations.write_text("# комментарий\nstation_a\n\nstation_b  # хвост\nstation_a\n",
                        encoding="utf-8")
    monkeypatch.setattr(settings, "STATIONS_FILE", str(stations))
    return stations


def _upload(db, **form):
    return asyncio.run(diagrams_api.upload_diagram(
        file=UploadFile(file=io.BytesIO(_png()), filename="sheet.png"),
        project_code="thermohydraulics", page=1, db=db, loader=_Loader(),
        **{"station": None, "sheet_type": None, "designation_type": None, **form}))


def test_station_list_is_a_flat_file_with_comments(server):
    assert sheet_meta.load_stations(server) == ["station_a", "station_b"]


def test_missing_station_file_is_an_empty_list_not_an_error(tmp_path):
    assert sheet_meta.load_stations(tmp_path / "nope.txt") == []


def test_station_from_the_list_is_written_to_the_0014_column(server):
    db = FakeDB()
    resp = _upload(db, station="station_b", sheet_type="scan",
                   designation_type="kks")

    d = db.diagram
    assert (d.station, d.sheet_type, d.designation_type) == ("station_b", "scan", "kks")
    assert (resp.station, resp.sheet_type, resp.designation_type) == (
        "station_b", "scan", "kks")
    assert d.station_profile_version is None        # фаза 1: версия профиля NULL
    assert db.commits == 1


def test_old_client_without_station_uploads_as_unknown_station(server):
    db = FakeDB()
    resp = _upload(db)          # старый клиент: полей нет вовсе

    assert db.diagram.station is None
    assert db.diagram.sheet_type is None and db.diagram.designation_type is None
    assert resp.station is None
    assert any(isinstance(o, Artifact) for o in db.added)


def test_blank_station_is_unknown_station(server):
    db = FakeDB()
    _upload(db, station="   ")
    assert db.diagram.station is None


@pytest.mark.parametrize("form", [
    {"station": "station_z"},
    {"sheet_type": "photo"},
    {"designation_type": "KKS-ish"},
])
def test_value_outside_the_list_is_400_before_any_write(server, form):
    db = FakeDB()
    with pytest.raises(HTTPException) as exc:
        _upload(db, **form)
    assert exc.value.status_code == 400
    assert db.added == [] and db.commits == 0


def test_station_list_change_needs_no_restart(server):
    server.write_text("station_c\n", encoding="utf-8")
    db = FakeDB()
    _upload(db, station="station_c")
    assert db.diagram.station == "station_c"


def test_upload_options_lists_stations_and_codes(server):
    opts = asyncio.run(diagrams_api.upload_options())
    assert opts.stations == ["station_a", "station_b"]
    assert [o.code for o in opts.sheet_types] == list(sheet_meta.SHEET_TYPES)
    assert [o.code for o in opts.designation_types] == list(sheet_meta.DESIGNATION_TYPES)


def test_upload_options_route_is_not_swallowed_by_uid_route():
    paths = [r.path for r in diagrams_api.router.routes]
    assert paths.index("/upload-options") < paths.index("/{uid}")


def test_station_template_is_in_git_and_real_list_is_ignored():
    from pathlib import Path
    root = Path(__file__).resolve().parents[1]
    assert (root / "configs" / "stations.example.txt").is_file()
    assert "storage/stations.txt" in (root / ".gitignore").read_text(encoding="utf-8")


def test_stations_file_defaults_to_server_data_folder():
    from pathlib import Path
    from app.services.sheet_meta import stations_file_path
    assert stations_file_path("", "/storage/diagrams") == Path("/storage/stations.txt")
    assert stations_file_path("  ", "./storage/diagrams") == Path("./storage/stations.txt")
    assert stations_file_path("/etc/pid/st.txt", "/storage/diagrams") == Path("/etc/pid/st.txt")
