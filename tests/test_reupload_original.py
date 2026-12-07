# -*- coding: utf-8 -*-
"""Перезагрузка оригинала пишет то же, что загрузка (п. 54 плана работ).

До пункта `reupload_original` клал файл как `image{ext}` без нормализации:
JPEG/TIFF/PDF ложились мимо `original/image.png`, и все этапы молча читали
прежний лист. Теперь — тот же канонический PNG, что у `upload`
(`_to_canonical_png`), обновлённая строка ORIGINAL_IMAGE и чистая папка
`original/`: без бэкапа рамки и маркера очистки ПРЕЖНЕГО листа.

«Старый == новый» для загрузки: `_to_canonical_png` сверяется побайтно с
прежним кодом `upload_diagram`, переписанным сюда дословно (п. 41 вынес его в
поток, байты не должны были сдвинуться).

Red-team: очистка рамки → перезагрузка → очистка нового листа → откат за
рамку. С забытым `image_raw.png` откат вернул бы в `image.png` СТАРЫЙ лист.
"""
import asyncio
import io
import uuid
from types import SimpleNamespace

import pytest
from fastapi import HTTPException, UploadFile
from PIL import Image

import app.api.diagrams as diagrams_api
import app.api.frame as frame_api
import app.api.rollback as rollback_api
import app.services.storage as storage_mod
from app.models import Artifact, ArtifactType, Diagram, DiagramStatus
from app.models.stage import ProcessingStage

UID = uuid.UUID("0badcafe-1111-4222-8333-444455556666")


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


def _png(color, size=(37, 23), mode="RGB"):
    buf = io.BytesIO()
    Image.new(mode, size, color).save(buf, format="PNG")
    return buf.getvalue()


def _jpeg(color, size=(41, 29)):
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, format="JPEG", quality=90)
    return buf.getvalue()


def _upload(data, name):
    return UploadFile(file=io.BytesIO(data), filename=name)


@pytest.fixture
def sheet(tmp_path, monkeypatch):
    from app.config import settings

    monkeypatch.setattr(settings, "STORAGE_PATH", str(tmp_path))
    monkeypatch.setattr(storage_mod.settings, "STORAGE_PATH", str(tmp_path))
    orig = tmp_path / str(UID) / "original"
    orig.mkdir(parents=True)
    first = _png((10, 20, 30))
    (orig / "image.png").write_bytes(first)

    diagram = Diagram()
    diagram.uid = UID
    diagram.status = DiagramStatus.UPLOADED
    diagram.original_filename = "sheet.png"
    diagram.project_code = "thermohydraulics"
    diagram.image_width, diagram.image_height = 37, 23
    db = FakeDB(diagram)
    art = Artifact()
    art.diagram_uid = UID
    art.artifact_type = ArtifactType.ORIGINAL_IMAGE
    art.file_path = f"{UID}/original/image.png"
    art.file_size = len(first)
    art.mime_type = "image/png"
    db.artifacts[ArtifactType.ORIGINAL_IMAGE] = art
    return db, orig


def _reupload(db, data, name, page=1):
    return asyncio.run(diagrams_api.reupload_original(UID, file=_upload(data, name), page=page, db=db))


def _old_upload_png(img_bytes):
    """Прежний `upload_diagram` (до п. 41/54) — ветка изображения дословно."""
    import io as _io
    from PIL import Image as _Image
    im = _Image.open(_io.BytesIO(img_bytes))
    dimensions = im.size
    if im.mode not in ("RGB", "L"):
        im = im.convert("RGB")
    buf = _io.BytesIO()
    im.save(buf, format="PNG")
    return buf.getvalue(), dimensions


@pytest.mark.parametrize("data", [
    _png((1, 2, 3)), _png(7, mode="L"), _png((1, 2, 3, 4), mode="RGBA"), _png(5, mode="P"),
    _png(3, mode="1"), _png(300, mode="I;16"), _jpeg((200, 100, 50)),
], ids=["rgb", "l", "rgba", "p", "1", "i16", "jpeg"])
def test_canonical_png_equals_old_upload_bytes(data):
    assert diagrams_api._to_canonical_png(data, False, 1) == _old_upload_png(data)


def test_jpeg_reupload_becomes_image_png(sheet):
    db, orig = sheet
    data = _jpeg((200, 100, 50))
    assert _reupload(db, data, "new.JPG")["status"] == "uploaded"

    expected, dims = _old_upload_png(data)
    assert (orig / "image.png").read_bytes() == expected
    assert not (orig / "image.jpg").exists()
    art = db.artifacts[ArtifactType.ORIGINAL_IMAGE]
    # save_file отдаёт str(Path) — на win32 разделитель «\» (так с первого коммита)
    assert (art.file_path.replace("\\", "/"), art.file_size, art.mime_type) == (
        f"{UID}/original/image.png", len(expected), "image/png")
    assert (db.diagram.image_width, db.diagram.image_height) == dims
    assert db.diagram.status == DiagramStatus.UPLOADED


def test_reupload_creates_missing_artifact_row(sheet):
    db, orig = sheet
    del db.artifacts[ArtifactType.ORIGINAL_IMAGE]
    _reupload(db, _png((9, 9, 9)), "x.png")
    art = db.artifacts[ArtifactType.ORIGINAL_IMAGE]
    assert art.file_path.replace("\\", "/") == f"{UID}/original/image.png"
    assert art.file_size == (orig / "image.png").stat().st_size


def test_pdf_reupload_renders_page_and_keeps_source(sheet):
    fitz = pytest.importorskip("fitz")
    db, orig = sheet
    doc = fitz.open()
    doc.new_page(width=72, height=36)
    doc.new_page(width=36, height=72)
    pdf = doc.tobytes()

    _reupload(db, pdf, "scheme.pdf", page=2)
    from app.services.pdf_render import render_pdf_page_to_png
    from app.config import settings
    png, dims, _n = render_pdf_page_to_png(pdf, page=2, dpi=settings.PDF_RENDER_DPI,
                                           max_side=settings.PDF_MAX_SIDE)
    assert (orig / "image.png").read_bytes() == png
    assert (orig / "source.pdf").read_bytes() == pdf
    assert (db.diagram.image_width, db.diagram.image_height) == dims

    # картинкой поверх PDF — исходник прежнего листа не остаётся
    _reupload(db, _png((4, 4, 4)), "next.png")
    assert not (orig / "source.pdf").exists()


def test_broken_image_is_400_and_sheet_untouched(sheet):
    db, orig = sheet
    before = (orig / "image.png").read_bytes()
    with pytest.raises(HTTPException) as exc:
        _reupload(db, b"definitely not an image", "x.png")
    assert exc.value.status_code == 400
    assert (orig / "image.png").read_bytes() == before
    assert db.commits == 0


def test_red_team_rollback_after_reupload_keeps_new_sheet(sheet, monkeypatch):
    """Очистка → перезагрузка → очистка → откат за рамку: в image.png НОВЫЙ сырой лист."""
    db, orig = sheet
    old_raw = (orig / "image.png").read_bytes()

    async def _no_layout(uid, db, force=False):
        return None

    monkeypatch.setattr(rollback_api, "dispatch_layout", _no_layout)

    def _frame_save(data):
        up = UploadFile(file=io.BytesIO(data), filename="c.png",
                        headers={"content-type": "image/png"})
        asyncio.run(frame_api.save_cleaned_image(UID, file=up, db=db))

    _frame_save(_png((0, 0, 0)))                         # очистка старого листа
    assert (orig / "image_raw.png").read_bytes() == old_raw
    assert ArtifactType.ORIGINAL_CLEANED in db.artifacts

    new_data = _png((250, 250, 250), size=(53, 31))
    _reupload(db, new_data, "fresh.png")
    new_raw = (orig / "image.png").read_bytes()
    assert not (orig / "image_raw.png").exists(), "бэкап прежнего листа пережил перезагрузку"
    assert ArtifactType.ORIGINAL_CLEANED not in db.artifacts, "маркер очистки прежнего листа остался"

    _frame_save(_png((1, 1, 1), size=(53, 31)))          # очистка нового листа
    assert (orig / "image_raw.png").read_bytes() == new_raw
    db.diagram.status = DiagramStatus.FRAME_CLEANED
    asyncio.run(rollback_api.rollback_diagram(
        UID, target_status="uploaded", db=db, preserve_ocr=False, preserve_contours=False))
    assert (orig / "image.png").read_bytes() == new_raw


def test_red_team_concurrent_reuploads_leave_consistent_sheet(sheet):
    """Два reupload одного листа разом: файл и строка — от одного и того же."""
    db, orig = sheet
    a, b = _png((1, 1, 1), size=(11, 7)), _png((2, 2, 2), size=(13, 5))

    async def both():
        await asyncio.gather(
            diagrams_api.reupload_original(UID, file=_upload(a, "a.png"), page=1, db=db),
            diagrams_api.reupload_original(UID, file=_upload(b, "b.png"), page=1, db=db),
        )

    asyncio.run(both())
    # между воркерами uvicorn общего asyncio.Lock нет — строку листа держит БД
    assert db.row_locks == 2
    on_disk = (orig / "image.png").read_bytes()
    assert on_disk in (_old_upload_png(a)[0], _old_upload_png(b)[0])
    art = db.artifacts[ArtifactType.ORIGINAL_IMAGE]
    assert art.file_size == len(on_disk)
    with Image.open(io.BytesIO(on_disk)) as im:
        assert (db.diagram.image_width, db.diagram.image_height) == im.size
