"""Флаги «лист проверен полностью» по слоям (Ф1-Д.3 плана работ; колонки 0014).

GET  /api/diagrams/{uid}/verified               → флаги слоёв и поколение
PUT  /api/diagrams/{uid}/verified/{layer}?value= → поставить/снять (только оператор)

Слои: detection, graph, binding (`app/services/sheet_pairs.py::LAYERS`). Флаг —
не статус: `diagram.status` здесь не меняется. Ставит его только оператор через
этот эндпоинт (сторож — `tests/test_sheet_pairs.py`); снимают оператор и откат
(слои после точки отката, RT16-С16).

Отметка замораживает пару «до/после» слоя текущего поколения в
`pairs/<поколение>/` — откат её не трогает. Запись идёт под блокировкой строки
листа (`lock_sheet`), как откат: откат либо раньше (и флаг уже нельзя поставить —
статус раньше точки подтверждения), либо позже (и снимает флаг, оставив пару).
"""

import asyncio
import logging
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.session import get_async_db
from app.models import Diagram
from app.services import sheet_pairs
from app.services.sheet_generation import lock_sheet

logger = logging.getLogger(__name__)

router = APIRouter()


def _layer_or_400(layer: str) -> str:
    if layer not in sheet_pairs.LAYERS:
        raise HTTPException(status_code=400, detail=(
            f"Неизвестный слой '{layer}'. Допустимо: {sorted(sheet_pairs.LAYERS)}"))
    return layer


def _primary_after_ready(uid, layer: str) -> bool:
    """Главные файлы «после» слоя на диске: без них пары нет (OCR выключен — нет
    привязки; лист до подтверждения — нет graph_validated)."""
    stage = sheet_pairs.LAYERS[layer]["primary"]
    sheet = sheet_pairs._base() / str(uid)
    return all((sheet / sub / name).is_file()
               for sub, name, required in sheet_pairs.STAGE_FILES[stage][sheet_pairs.AFTER]
               if required)


@router.get("/{uid}/verified")
async def get_verified(uid: UUID, db: AsyncSession = Depends(get_async_db)):
    result = await db.execute(select(Diagram).where(Diagram.uid == uid))
    diagram = result.scalar_one_or_none()
    if not diagram:
        raise HTTPException(status_code=404, detail="Diagram not found")
    return {"uid": str(uid), "generation": diagram.generation,
            "verified": sheet_pairs.flags(diagram),
            "can_verify": {layer: sheet_pairs.can_verify(diagram, layer)
                           for layer in sheet_pairs.LAYERS}}


@router.put("/{uid}/verified/{layer}")
async def set_verified(
    uid: UUID,
    layer: str,
    value: bool = Query(..., description="true — проверен полностью, false — снять"),
    db: AsyncSession = Depends(get_async_db),
):
    _layer_or_400(layer)
    diagram = await lock_sheet(db, uid)
    if not diagram:
        raise HTTPException(status_code=404, detail="Diagram not found")
    column = sheet_pairs.LAYERS[layer]["column"]
    generation = diagram.generation

    if value:
        if not sheet_pairs.can_verify(diagram, layer):
            raise HTTPException(status_code=409, detail=(
                f"Слой '{layer}' ещё не подтверждён (статус '{diagram.status.value}'): "
                f"отметить «проверен полностью» можно после «Подтвердить»."))
        if not await asyncio.to_thread(_primary_after_ready, uid, layer):
            raise HTTPException(status_code=409, detail=(
                f"Слой '{layer}': нет подтверждённых файлов на диске — отмечать нечего."))
        stage = sheet_pairs.LAYERS[layer]["primary"]
        after_meta = sheet_pairs._read_json(
            sheet_pairs.stage_dir(uid, stage, sheet_pairs.AFTER) / sheet_pairs.SNAPSHOT_META)
        image = await asyncio.to_thread(sheet_pairs.image_sha256, uid)
        if after_meta is None or after_meta.get("image_sha256") != image:
            # Лист подтверждён до появления снимков, снимок не записался или
            # снят с прежней картинки: «после» — с текущих подтверждённых
            # файлов; «до» может не быть.
            await sheet_pairs.arecord_after(uid, stage, "verified.backfill", diagram)
        # Пара — на диск ДО коммита, под блокировкой строки: откат ждёт нас и
        # не снимет снимки на середине копии. Коммит упал — копию убираем.
        frozen = await asyncio.to_thread(sheet_pairs.freeze_layer, uid, generation, layer)
        if stage not in frozen:
            await asyncio.to_thread(sheet_pairs.unfreeze_layer, uid, generation, layer)
            raise HTTPException(status_code=409, detail=(
                f"Слой '{layer}': подтверждённые файлы сняты не с текущей картинки листа — "
                f"подтвердите этап заново."))
        setattr(diagram, column, True)
        try:
            await db.commit()
        except Exception:
            await asyncio.to_thread(sheet_pairs.unfreeze_layer, uid, generation, layer)
            logger.error("verified %s: флаг %s не записан, пара снята", uid, layer, exc_info=True)
            raise
    else:
        setattr(diagram, column, False)
        await db.commit()
        # Диск — после коммита, как у отката: копию не вернуть.
        await asyncio.to_thread(sheet_pairs.unfreeze_layer, uid, generation, layer)

    logger.info("verified %s: %s=%s (поколение %s)", uid, layer, value, generation,
                extra={"uid": str(uid), "event": "verified", "layer": layer, "value": value})
    return {"uid": str(uid), "layer": layer, "value": value, "generation": generation,
            "verified": sheet_pairs.flags(diagram)}
