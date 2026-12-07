"""П. 51 плана работ: лист > 179 Мп не роняет граф, API и storage.

Лимит PIL снимается в общем месте (`modules/pil_limits.py`), импортируемом из
пакетов `modules`, `app`, `worker` — в любом процессе, независимо от порядка
импортов (проверка в чистом подпроцессе).
"""
import asyncio
import io
import logging
import os
import struct
import subprocess
import sys
import uuid
import zlib
from pathlib import Path

import numpy as np
import pytest
from PIL import Image

REPO = Path(__file__).resolve().parents[1]
DEFAULT_LIMIT = 89478485   # PIL: 1024*1024*1024 // 4 // 3; «бомба» — вдвое больше


def _png_header_only(w: int, h: int) -> bytes:
    """PNG с заголовком w×h без данных: Image.open читает только заголовок —
    хватает проверить размеры/лимит без 200 МБ в памяти."""
    def chunk(tag, data):
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)
    ihdr = struct.pack(">IIBBBBB", w, h, 1, 0, 0, 0, 0)   # 1 бит, серый
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IEND", b"")


@pytest.mark.parametrize("pkg", ["modules.graph.core.utils", "app", "worker", "modules"])
def test_limit_lifted_on_package_import(pkg):
    code = (f"import sys; sys.path.insert(0, {str(REPO)!r}); import {pkg}; "
            "from PIL import Image; print(Image.MAX_IMAGE_PIXELS)")
    res = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=120)
    assert res.returncode == 0, res.stderr[-2000:]
    assert res.stdout.strip().splitlines()[-1] == str(16000 * 16000)


def test_open_over_179mp_after_import():
    import modules  # noqa: F401
    data = _png_header_only(15000, 12000)   # 180 Мп > 2 × лимит по умолчанию
    im = Image.open(io.BytesIO(data))
    assert im.size == (15000, 12000)


def test_load_binary_mask_large_header_not_bomb(tmp_path, monkeypatch):
    """`load_binary_mask` графа не падает DecompressionBombError на открытии."""
    from modules.graph.core import utils as U
    p = tmp_path / "m.png"
    # настоящий маленький PNG + проверка, что лимит не вернулся после импорта utils
    Image.fromarray((np.eye(8) * 255).astype(np.uint8)).save(p)
    assert U.load_binary_mask(str(p)).sum() == 8
    assert Image.MAX_IMAGE_PIXELS == 16000 * 16000


class _Upload:
    def __init__(self, content, filename):
        self._c, self.filename = content, filename

    async def read(self):
        return self._c


def test_storage_dimensions_over_179mp(tmp_path):
    from app.services.storage import StorageService
    st = StorageService(base_path=str(tmp_path))
    rel, size, dims = asyncio.run(st.save_upload(uuid.uuid4(), _Upload(_png_header_only(15000, 12000), "big.png")))
    assert dims == (15000, 12000)


def test_storage_non_image_logged_not_swallowed(tmp_path, caplog):
    from app.services.storage import StorageService
    st = StorageService(base_path=str(tmp_path))
    uid = uuid.uuid4()
    with caplog.at_level(logging.WARNING, logger="app.services.storage"):
        rel, size, dims = asyncio.run(st.save_upload(uid, _Upload(b"not an image", "x.png")))
    assert dims is None
    msgs = [r.getMessage() for r in caplog.records if r.name == "app.services.storage"]
    assert any(str(uid) in m and "UnidentifiedImageError" in m for m in msgs), msgs


# --------------------------------------------------------------------------- #
# Red-team п. 51 (второй заход роя)
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("pkg", ["app.api.diagrams", "app.services.storage",
                                 "modules.graph.core.builder", "worker.tasks.graph"])
def test_limit_lifted_for_upload_storage_graph(pkg):
    """Модули загрузки, storage и сборщика графа — каждый сам по себе в чистом
    процессе: лимит снят импортом пакета, а не порядком импортов в тестах."""
    code = (f"import sys; sys.path.insert(0, {str(REPO)!r}); import {pkg}; "
            "from PIL import Image; print(Image.MAX_IMAGE_PIXELS)")
    # conftest ставит DATABASE_URL=sqlite (синхронный) — асинхронный движок
    # app.db на нём не импортируется; подпроцессу — asyncpg-URL (движок создаётся
    # без соединения, сеть не нужна)
    env = dict(os.environ, DATABASE_URL="postgresql+asyncpg://u:p@127.0.0.1:1/x")
    res = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True,
                         timeout=180, cwd=str(REPO), env=env)
    # пакеты воркера и сборщик графа (matplotlib) — не в окружении набора (api+ui+dev)
    if res.returncode != 0 and "ModuleNotFoundError" in res.stderr and (
            pkg.startswith("worker") or "matplotlib" in res.stderr):
        pytest.skip(f"{pkg}: нет зависимостей воркера в окружении: {res.stderr[-300:]}")
    assert res.returncode == 0, res.stderr[-2000:]
    assert res.stdout.strip().splitlines()[-1] == str(16000 * 16000)


def test_limit_lifted_in_standalone_graph_cli():
    """Автономный CLI графа (`cd modules && python -m graph ...`): пакет `graph`
    верхнего уровня, `modules/__init__.py` НЕ исполняется — лимит обязан сниматься
    и здесь, иначе `load_binary_mask` падает на листе > 179 Мп."""
    mods = REPO / "modules"
    code = ("import sys; sys.path[:] = [p for p in sys.path if p not in ('', %r)]; "
            "sys.path.insert(0, %r); import graph.core.utils; "
            "assert 'modules' not in sys.modules, 'пакет modules импортирован — тест не про автономный CLI'; "
            "from PIL import Image; print(Image.MAX_IMAGE_PIXELS)") % (str(REPO), str(mods))
    res = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True,
                         timeout=120, cwd=str(mods))
    assert res.returncode == 0, res.stderr[-2000:]
    assert res.stdout.strip().splitlines()[-1] == str(16000 * 16000)


class _UploadFile:
    """Минимум UploadFile для эндпоинта: чанковое чтение, seek, filename."""

    def __init__(self, content: bytes, filename: str):
        self._buf, self.filename = io.BytesIO(content), filename

    async def read(self, n: int = -1):
        return self._buf.read(n)

    async def seek(self, pos: int):
        self._buf.seek(pos)


class _Result:
    def __init__(self, value=None):
        self._v = value

    def scalar_one_or_none(self):
        return self._v

    def scalar(self):
        return self._v

    def scalars(self):
        return self

    def first(self):
        return self._v


class _Db:
    """AsyncSession-заглушка: проект есть, дубликатов нет, max(number)=None."""

    def __init__(self):
        self.added = []

    async def execute(self, stmt):
        return _Result(object() if "project" in str(stmt).lower() and "FROM projects" in str(stmt) else None)

    def add(self, obj):
        self.added.append(obj)

    async def flush(self):
        for o in self.added:
            if getattr(o, "uid", None) is None and hasattr(o, "uid"):
                o.uid = uuid.uuid4()

    async def commit(self):
        pass

    async def refresh(self, obj):
        pass


def test_upload_over_179mp_not_invalid_image(monkeypatch, tmp_path):
    """Эндпоинт загрузки: лист 15000×12000 (180 Мп) не отклоняется как
    «Invalid image» (DecompressionBombError на Image.open), размеры пишутся в
    Diagram. Данных пикселей нет и память не выделяется: PNG — только заголовок,
    перекодирование `im.save` подменено записью заглушки (оно грузило бы растр)."""
    from fastapi import HTTPException
    from app.api import diagrams as D
    from app.models import Diagram, DiagramStatus

    saved = {}

    class _Storage:
        async def save_file(self, uid, stage, filename, content):
            saved[(stage, filename)] = content
            return f"{uid}/{stage}/{filename}", len(content)

    def _save_stub(self, fp, format=None, **kw):     # без im.load(): растра нет
        saved["encoded_size"] = self.size
        fp.write(b"\x89PNG-stub")

    class _Loader:
        def load(self, code):
            from types import SimpleNamespace
            return SimpleNamespace(code=code, name=code, cvat_project_name=code, config_path="x")

    monkeypatch.setattr(D, "StorageService", _Storage)
    monkeypatch.setattr(Image.Image, "save", _save_stub)
    # PNG 8 бит серый (mode L — без convert): заголовок 180 Мп
    def chunk(tag, data):
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)
    png = (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", 15000, 12000, 8, 0, 0, 0, 0))
           + chunk(b"IEND", b""))
    db = _Db()
    try:
        resp = asyncio.run(D.upload_diagram(file=_UploadFile(png, "big.png"), project_code="P",
                                            page=1, db=db, loader=_Loader()))
    except HTTPException as exc:      # «Invalid image: ... exceeds limit ...» — регрессия п. 51
        pytest.fail(f"лист 180 Мп отклонён: {exc.status_code} {exc.detail}")
    diag = next(o for o in db.added if isinstance(o, Diagram))
    assert (diag.image_width, diag.image_height) == (15000, 12000)
    assert saved["encoded_size"] == (15000, 12000)
    assert ("original", "image.png") in saved
    assert resp.status == DiagramStatus.UPLOADED


# ── Ревью Fable R1/R2 ──────────────────────────────────────────

@pytest.mark.parametrize("exc_type", [RuntimeError, NotImplementedError, AttributeError])
def test_storage_corrupt_image_any_pil_error_logged(tmp_path, caplog, monkeypatch, exc_type):
    """R1: PIL на битом AVIF/DDS/SPIDER бросает RuntimeError/NotImplementedError/
    AttributeError (фазз ревью, Pillow 13). save_upload не должен ронять запрос
    после записи файла: размеры None, предупреждение в лог с uid."""
    from app.services import storage as S

    def boom(*a, **k):
        raise exc_type("corrupt payload")

    monkeypatch.setattr(S.Image, "open", boom)
    st = S.StorageService(base_path=str(tmp_path))
    uid = uuid.uuid4()
    with caplog.at_level(logging.WARNING, logger="app.services.storage"):
        rel, size, dims = asyncio.run(st.save_upload(uid, _Upload(b"\x00" * 16, "x.png")))
    assert dims is None and size == 16
    msgs = [r.getMessage() for r in caplog.records if r.name == "app.services.storage"]
    assert any(str(uid) in m and exc_type.__name__ in m for m in msgs), msgs


@pytest.mark.parametrize("pkg", ["app", "worker", "modules"])
def test_png_bomb_rejected_on_open_in_clean_process(pkg):
    """R2: PNG 100000×100000 (заголовок, ~60 байт) отклоняется на Image.open —
    до декодирования, без выделения гигабайт; легальный лист 16000×16000
    (PDF_MAX_SIDE) открывается без ошибки и без предупреждения."""
    code = (
        f"import sys, io, warnings; sys.path.insert(0, {str(REPO)!r}); "
        f"sys.path.insert(0, {str(Path(__file__).parent)!r}); import {pkg}; "
        "from PIL import Image; from test_pil_limit_global import _png_header_only as h; "
        "warnings.simplefilter('error'); "
        "assert Image.open(io.BytesIO(h(16000, 16000))).size == (16000, 16000)\n"
        "try:\n"
        "    Image.open(io.BytesIO(h(100000, 100000)))\n"
        "except Image.DecompressionBombError:\n"
        "    print('BOMB')\n"
        "else:\n"
        "    print('OPENED')\n"
    )
    res = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=120)
    assert res.returncode == 0, res.stderr[-2000:]
    assert res.stdout.strip().splitlines()[-1] == "BOMB"


def test_storage_png_bomb_dimensions_none_logged(tmp_path, caplog):
    """R2: storage на «бомбе» не читает размеры (None) и пишет в лог с uid."""
    import modules  # noqa: F401
    from app.services.storage import StorageService
    st = StorageService(base_path=str(tmp_path))
    uid = uuid.uuid4()
    with caplog.at_level(logging.WARNING, logger="app.services.storage"):
        _, _, dims = asyncio.run(st.save_upload(uid, _Upload(_png_header_only(100000, 100000), "x.png")))
    assert dims is None
    msgs = [r.getMessage() for r in caplog.records if r.name == "app.services.storage"]
    assert any(str(uid) in m and "DecompressionBombError" in m for m in msgs), msgs
