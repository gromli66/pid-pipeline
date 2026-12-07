# -*- coding: utf-8 -*-
"""Откат за рамку не затирает очистку, сохранённую сразу после его коммита.

Ревью Fable R1 (интеграция road/sw-integrate): слияние sw-gen поверх sw-api
поставило `await asyncio.to_thread(revoke_stale_tasks, …)` между коммитом
отката и возвратом `image_raw.png → image.png`. В это окно `/frame/save` того
же листа (статус уже `uploaded`) писал новое очищенное в `image.png`, а
откат, вернувшись, затирал его сырым: `image.png` = сырой лист, бэкапа
`image_raw.png` нет, маркер ORIGINAL_CLEANED стоит — очистка оператора
потеряна, `/frame/complete` пропустит неочищенный лист.

Инвариант (red-team п. 41): между коммитом отката и диском нет `await`.
"""
import asyncio
import io
import time

from fastapi import UploadFile
from starlette.datastructures import Headers

import app.api.frame as frame_api
import app.api.rollback as rollback_api
from app.models import Artifact, ArtifactType, DiagramStatus
from tests.test_api_offload import UID, store  # noqa: F401  (фикстура)


def test_frame_save_after_rollback_commit_survives(store, monkeypatch):
    db, sheet = store
    db.diagram.status = DiagramStatus.DETECTED
    orig = sheet / "original"
    orig.mkdir(parents=True)
    (orig / "image_raw.png").write_bytes(b"RAW-SHEET")
    (orig / "image.png").write_bytes(b"old-cleaned")
    db.artifacts[ArtifactType.ORIGINAL_CLEANED] = Artifact(
        diagram_uid=UID, artifact_type=ArtifactType.ORIGINAL_CLEANED, file_path="x")

    async def _no_layout(uid, db, force=False):
        return None

    monkeypatch.setattr(rollback_api, "dispatch_layout", _no_layout)
    # Отзыв задач у брокера занимает время (в жизни — сеть до Redis).
    monkeypatch.setattr(rollback_api, "revoke_stale_tasks",
                        lambda ids, *a, **k: time.sleep(0.3))  # подпись sw-gen R3: (ids, uid, reason)

    async def saver():
        # До коммита отката статус detected — /frame/save ответил бы 400.
        while db.commits < 1:
            await asyncio.sleep(0)
        f = UploadFile(file=io.BytesIO(b"NEW-CLEANED"), filename="c.png",
                       headers=Headers({"content-type": "image/png"}))
        await frame_api.save_cleaned_image(UID, file=f, db=db)

    async def main():
        await asyncio.gather(
            rollback_api.rollback_diagram(
                UID, target_status="uploaded", db=db,
                preserve_ocr=False, preserve_contours=False),
            saver())

    asyncio.run(main())

    # Откат вернул сырое в image.png ДО того, как /frame/save его увидел:
    # save сделал бэкап с сырого и записал новое очищенное поверх.
    assert (orig / "image.png").read_bytes() == b"NEW-CLEANED"
    assert (orig / "image_raw.png").read_bytes() == b"RAW-SHEET"
    assert ArtifactType.ORIGINAL_CLEANED in db.artifacts
    assert db.diagram.status == DiagramStatus.CLEANING_FRAME
