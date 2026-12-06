"""П. 51 плана работ: лист > 179 Мп не роняет граф, API и storage.

Лимит PIL снимается в общем месте (`modules/pil_limits.py`), импортируемом из
пакетов `modules`, `app`, `worker` — в любом процессе, независимо от порядка
импортов (проверка в чистом подпроцессе).
"""
import asyncio
import io
import logging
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
    assert res.stdout.strip().splitlines()[-1] == "None"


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
    assert Image.MAX_IMAGE_PIXELS is None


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
