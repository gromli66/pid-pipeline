# -*- coding: utf-8 -*-
"""Синхронная работа в `async def` уходит в поток (п. 41 плана работ).

Что заперто:
- тяжёлое (маска аппаратов, декод/кодирование PNG загрузки, чтение и base64
  скана для .prtx, `rmtree` папки листа) исполняется НЕ в потоке цикла
  событий — шпион фиксирует поток вызова;
- результат побайтно тот же: `node_mask.png` из `update_nodes` равен маске
  прежнего кода (`tests/test_node_mask_crop.py::_old_api`) через тот же
  `cv2.imencode`;
- откат за рамку: `os.replace` вместо `copy2`+`unlink` даёт в `image.png` те же
  байты, mtime и права, что дал бы `copy2`.

Red-team: два `update_nodes` одного листа разом — с потоком между записью
COCO и записью маски они перемешивались (COCO от одного, маска от другого).
"""
import asyncio
import io
import json
import os
import shutil
import stat
import threading
import time
import types
import uuid

import cv2
import numpy as np
import pytest
from fastapi import UploadFile
from PIL import Image

import app.api.rollback as rollback_api
import app.api.validation as val_mod
import app.services.storage as storage_mod
from app.models import Artifact, ArtifactType, Diagram, DiagramStatus
from app.models.stage import ProcessingStage

UID = uuid.UUID("11112222-3333-4444-8555-666677778888")
H, W = 97, 131


class _Result:
    def __init__(self, obj=None, rowcount=0):
        self._obj = obj
        self.rowcount = rowcount

    def scalar_one_or_none(self):
        return self._obj

    def scalars(self):
        # close_stale_stages (sw-gen): незавершённых стадий задач у листа нет
        return types.SimpleNamespace(all=lambda: [])


class FakeDB:
    def __init__(self, diagram):
        self.diagram = diagram
        self.artifacts: dict = {}
        self.commits = 0
        self.row_locks = 0

    async def execute(self, stmt):
        from sqlalchemy.sql.dml import Delete

        if getattr(stmt, "_for_update_arg", None) is not None:
            self.row_locks += 1
        if isinstance(stmt, Delete):
            hit = 0
            for _k, value in stmt.compile().params.items():
                for v in value if isinstance(value, (list, tuple)) else [value]:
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


@pytest.fixture
def store(tmp_path, monkeypatch):
    from app.config import settings

    monkeypatch.setattr(settings, "STORAGE_PATH", str(tmp_path))
    monkeypatch.setattr(storage_mod.settings, "STORAGE_PATH", str(tmp_path))
    diagram = Diagram()
    diagram.uid = UID
    diagram.status = DiagramStatus.VALIDATING_MASKS
    return FakeDB(diagram), tmp_path / str(UID)


def _coco(box, images=True):
    x, y = box
    coco = {
        "categories": [{"id": 1, "name": "valve"}, {"id": 2, "name": "truba"}],
        "annotations": [
            {"id": 1, "category_id": 1, "bbox": [x, y, 9, 7]},
            {"id": 2, "category_id": 1, "segmentation": [[x + 0.5, y + 20.5, x + 30.25, y + 22, x + 12, y + 40.75]]},
            {"id": 3, "category_id": 2, "bbox": [0, 0, W, H]},
        ],
    }
    if images:
        coco["images"] = [{"id": 1, "width": W, "height": H}]
    return coco


def _upload(obj):
    return UploadFile(file=io.BytesIO(json.dumps(obj).encode()), filename="coco.json")


def _old_mask_png(coco):
    """Маска прежним кодом (во весь лист на каждую аннотацию) → тот же imencode."""
    from tests.test_node_mask_crop import _old_api

    ok, buf = cv2.imencode(".png", _old_api(coco, H, W))
    assert ok
    return buf.tobytes()


def _spy_thread(monkeypatch, module, name):
    """Подменить module.name шпионом: запоминает, в каком потоке его звали."""
    real = getattr(module, name)
    seen = []

    def spy(*a, **k):
        seen.append(threading.current_thread() is threading.main_thread())
        return real(*a, **k)

    monkeypatch.setattr(module, name, spy)
    return seen


# ── update_nodes ─────────────────────────────────────────────────────────

def test_update_nodes_mask_off_loop_and_bytes_same(store, monkeypatch):
    db, root = store
    on_main = _spy_thread(monkeypatch, val_mod, "_generate_node_mask_from_coco")
    coco = _coco((20, 10))
    asyncio.run(val_mod.update_nodes(UID, file=_upload(coco), db=db))
    assert on_main == [False]
    assert (root / "segmentation" / "node_mask.png").read_bytes() == _old_mask_png(coco)
    assert json.loads((root / "detection" / "coco_validated.json").read_bytes()) == coco


def test_update_nodes_dims_from_header_not_imread(store, monkeypatch):
    """Нет `images` в COCO — размер из заголовка оригинала, без декодирования листа."""
    db, root = store
    (root / "original").mkdir(parents=True)
    Image.new("RGB", (W, H), "white").save(root / "original" / "image.png")
    art = Artifact()
    art.artifact_type = ArtifactType.ORIGINAL_IMAGE
    art.file_path = f"{UID}/original/image.png"
    db.artifacts[ArtifactType.ORIGINAL_IMAGE] = art

    def no_imread(*_a, **_k):
        raise AssertionError("оригинал декодирован целиком ради размеров")

    monkeypatch.setattr(val_mod.cv2, "imread", no_imread)
    coco = _coco((40, 30), images=False)
    asyncio.run(val_mod.update_nodes(UID, file=_upload(coco), db=db))
    assert (root / "segmentation" / "node_mask.png").read_bytes() == _old_mask_png(coco)


def test_red_team_concurrent_update_nodes_same_sheet(store, monkeypatch):
    """Две правки узлов одного листа разом: COCO на диске и маска — от одной правки."""
    db, root = store
    real = val_mod._generate_node_mask_from_coco
    slow_x = 5

    def uneven(coco_data, h, w):
        # первая правка считается дольше — без замка её маска ляжет последней
        if coco_data["annotations"][0]["bbox"][0] == slow_x:
            time.sleep(0.3)
        return real(coco_data, h, w)

    monkeypatch.setattr(val_mod, "_generate_node_mask_from_coco", uneven)
    a, b = _coco((slow_x, 5)), _coco((70, 40))

    async def both():
        first = asyncio.create_task(val_mod.update_nodes(UID, file=_upload(a), db=db))
        await asyncio.sleep(0)
        second = asyncio.create_task(val_mod.update_nodes(UID, file=_upload(b), db=db))
        await asyncio.gather(first, second)

    asyncio.run(both())
    coco_on_disk = json.loads((root / "detection" / "coco_validated.json").read_bytes())
    mask_on_disk = (root / "segmentation" / "node_mask.png").read_bytes()
    assert mask_on_disk == _old_mask_png(coco_on_disk), "COCO от одной правки, маска от другой"
    assert db.row_locks == 2


def test_update_nodes_loop_stays_responsive(store, monkeypatch):
    """Пока считается маска, другие корутины идут (раньше API стоял весь расчёт)."""
    db, _root = store
    real = val_mod._generate_node_mask_from_coco

    def slow(*a, **k):
        time.sleep(0.3)
        return real(*a, **k)

    monkeypatch.setattr(val_mod, "_generate_node_mask_from_coco", slow)
    ticks = []

    async def ticker():
        for _ in range(20):
            ticks.append(time.monotonic())
            await asyncio.sleep(0.01)

    async def main():
        await asyncio.gather(val_mod.update_nodes(UID, file=_upload(_coco((3, 3))), db=db), ticker())

    asyncio.run(main())
    gaps = np.diff(ticks)
    assert gaps.max() < 0.2, f"цикл событий стоял {gaps.max():.2f} с"


# ── storage / rollback ───────────────────────────────────────────────────

def test_delete_diagram_folder_off_loop(store, monkeypatch):
    _db, root = store
    (root / "x").mkdir(parents=True)
    (root / "x" / "f.bin").write_bytes(b"1")
    on_main = _spy_thread(monkeypatch, storage_mod.shutil, "rmtree")
    asyncio.run(storage_mod.StorageService().delete_diagram_folder(UID))
    assert on_main == [False]
    assert not root.exists()


def test_rollback_restore_same_as_copy2(store, tmp_path, monkeypatch):
    """`os.replace` даёт в image.png то же, что прежние `copy2`+`unlink`."""
    db, root = store
    orig = root / "original"
    orig.mkdir(parents=True)
    raw_bytes = os.urandom(4096)
    (orig / "image_raw.png").write_bytes(raw_bytes)
    os.chmod(orig / "image_raw.png", 0o640)
    os.utime(orig / "image_raw.png", ns=(1_600_000_000_123_456_789, 1_600_000_000_987_654_321))
    (orig / "image.png").write_bytes(b"cleaned")

    # эталон — прежний путь на копии
    ref = tmp_path / "ref"
    ref.mkdir()
    shutil.copy2(orig / "image_raw.png", ref / "image_raw.png")
    (ref / "image.png").write_bytes(b"cleaned")
    shutil.copy2(str(ref / "image_raw.png"), str(ref / "image.png"))
    (ref / "image_raw.png").unlink()

    async def _no_layout(uid, db, force=False):
        return None

    monkeypatch.setattr(rollback_api, "dispatch_layout", _no_layout)
    db.diagram.status = DiagramStatus.FRAME_CLEANED
    asyncio.run(rollback_api.rollback_diagram(
        UID, target_status="uploaded", db=db, preserve_ocr=False, preserve_contours=False))

    new, old = (orig / "image.png").stat(), (ref / "image.png").stat()
    assert (orig / "image.png").read_bytes() == (ref / "image.png").read_bytes() == raw_bytes
    assert new.st_mtime_ns == old.st_mtime_ns
    assert stat.S_IMODE(new.st_mode) == stat.S_IMODE(old.st_mode)
    assert not (orig / "image_raw.png").exists()
