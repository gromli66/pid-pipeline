"""
Validation API — валидация масок и графа.

Mask validation endpoints:
- POST /{uid}/masks/start — начать валидацию масок (SKELETONIZED → VALIDATING_MASKS)
- POST /{uid}/masks/upload — загрузить валидированную маску
- POST /{uid}/masks/complete — завершить валидацию → VALIDATED_MASKS → auto-dispatch skeletonize_simple
"""

import asyncio
import json
import logging
import shutil
from uuid import UUID

import cv2
import numpy as np
from typing import Annotated, Optional

from fastapi import APIRouter, Depends, Header, HTTPException, Query, UploadFile, File, Form
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.build_gate import require_graph_ready
from app.core import obs
from app.db import get_async_db
from app.models import Diagram, DiagramStatus, Artifact, ArtifactType
from app.models.stage import StageType
from app.services import graph_store
from app.services import sheet_pairs
from app.services.dispatch import async_safe_dispatch
from app.services.layout_dispatch import dispatch_layout
from app.services.storage import StorageService
from app.services.sheet_locks import sheet_lock
from app.services.sheet_generation import dispatch_headers
from app.services.stage_busy import auto_ocr_blocked, note_dispatched, skip_if_busy
from modules.graph.core import canvas_state

logger = logging.getLogger(__name__)

router = APIRouter()

# Допустимые типы масок для загрузки
VALID_MASK_TYPES = {
    "junction_mask_validated": ArtifactType.JUNCTION_MASK_VALIDATED,
    "bridge_mask_validated": ArtifactType.BRIDGE_MASK_VALIDATED,
    "pipe_mask_validated": ArtifactType.PIPE_MASK_VALIDATED,
    # Не маска, а JSON с центрами квадратов — едет тем же эндпоинтом
    # (см. JSON_MASK_TYPES ниже: у него другой content-type и mime).
    "junction_points_validated": ArtifactType.JUNCTION_POINTS_VALIDATED,
}

# Типы, которые приезжают JSON'ом, а не PNG.
JSON_MASK_TYPES = {"junction_points_validated"}

# Фаза B («Проверка схемы» ⇄ «Контуры» ⇄ «Распознавание» ⇄ «Привязка»)
# ходится свободно: вход в пройденный этап откатом не является (решения
# Максима №7/№8). Для эндпоинтов, которые двигают статус ВПЕРЁД, это значит
# «принять подтверждение, но статус не трогать» — иначе повторный проход
# оказывается скрытым откатом.
#
# ⛔ Список нужен ОБЕИМ сторонам: и гейту (пустить), и обработчику (не
# двигать). Разъедься они — гейт пустит, а обработчик увезёт схему назад,
# и это ровно тот дефект, ради которого пункт делался.
_SIMPLE_ALREADY_PAST = (
    DiagramStatus.EXTRACTING_CONTOURS,
    DiagramStatus.CONTOURS_EXTRACTED,
    DiagramStatus.CONTOURS_VALIDATED,
    DiagramStatus.OCR_PROCESSING,
    DiagramStatus.OCR_COMPLETED,
    DiagramStatus.OCR_BOUND,
    DiagramStatus.GENERATING_FXML,
    DiagramStatus.COMPLETED,
)

# Подмножество ветки выше, при котором контуры уже закрыты, а значит геометрия
# финальная и холст «Ручной правки» имеет смысл. Повторное подтверждение здесь
# могло сменить ИСТИНУ (оператор правил граф), и холст надо пересчитать —
# иначе вкладка честно предупреждает «Схема изменилась, холст будет пересобран
# заново», пересобирает его локальным pretransform БЕЗ раскладки, и оператор
# получает ту самую жалобу «ничего не изменилось» (приёмка глазами 2026-08-25).
#
# ⛔ Раньше контуров не раскладываем: они ещё поменяют геометрию, и диспетчер
# позовёт `complete_contour_validation` сам («Контуры закрыты — геометрия
# финальная, можно раскладывать»). Тот же порог, с которого раскладку зовёт
# соседняя дверь `/graph/complete`.
_SIMPLE_LAYOUT_AFTER = (
    DiagramStatus.CONTOURS_VALIDATED,
    DiagramStatus.OCR_PROCESSING,
    DiagramStatus.OCR_COMPLETED,
    DiagramStatus.OCR_BOUND,
    DiagramStatus.GENERATING_FXML,
    DiagramStatus.COMPLETED,
)

# Маппинг mask_type → (stage_folder, filename)
MASK_STORAGE_MAP = {
    "junction_mask_validated": ("junction", "junction_mask_validated.png"),
    "bridge_mask_validated": ("junction", "bridge_mask_validated.png"),
    "pipe_mask_validated": ("segmentation", "pipe_mask_validated.png"),
    "junction_points_validated": ("junction", "points_validated.json"),
}


async def _restore_and_fail(db, diagram, previous_state, what: str):
    """Отправка не удалась: вернуть состояние до вызова и сказать правду.

    `async_safe_dispatch` глотает исключение брокера и отдаёт `None` (причина —
    строкой выше, в логе `app.services.dispatch`). Здесь принимается решение,
    а не ловится исключение: работа не начиналась, значит откатывать некуда,
    кроме исходной точки — она заведомо внутри `Precondition` эндпоинта,
    поэтому повтор после подъёма брокера проходит.

    Возвращаются ВСЕ ТРИ поля, которые записал переход, а не один статус: вход
    `error` иначе вернулся бы с пустым `error_stage`, а на этом сочетании клиент
    гасит все кнопки разом (`_error_key → None`).

    След кладётся ДО коммита возврата: на бою БД умирает вместе с брокером
    (одна машина, один рестарт), и тогда коммит падает сам — след, стоящий
    после него, не ляжет никогда (замер ноги 1.13, §91).
    """
    logger.warning(
        "Отправка %s не удалась — возвращаю состояние в '%s'",
        what, previous_state[0].value, extra={"event": "dispatch_failed"},
    )
    diagram.status, diagram.error_stage, diagram.error_message = previous_state
    await db.commit()
    raise HTTPException(
        status_code=503,
        detail=f"Worker unavailable: не удалось поставить задачу ({what})",
    )


@router.post("/{uid}/masks/start")
async def start_mask_validation(
    uid: UUID,
    db: AsyncSession = Depends(get_async_db),
):
    """
    Начать валидацию масок.

    Переводит диаграмму из SKELETONIZED → VALIDATING_MASKS.
    После этого UI может загружать артефакты и редактировать маски.
    """
    result = await db.execute(select(Diagram).where(Diagram.uid == uid))
    diagram = result.scalar_one_or_none()

    if not diagram:
        raise HTTPException(status_code=404, detail="Diagram not found")

    if diagram.status != DiagramStatus.SKELETONIZED:
        raise HTTPException(
            status_code=400,
            detail=f"Cannot start mask validation: status is '{diagram.status.value}', expected 'skeletonized'",
        )

    diagram.status = DiagramStatus.VALIDATING_MASKS
    diagram.error_message = None
    diagram.error_stage = None
    await db.commit()

    await sheet_pairs.acount_edit(uid, "masks", "open")  # Ф1-Д.6.6
    return {
        "status": "validating_masks",
        "message": "Mask validation started",
        "uid": str(uid),
    }


@router.post("/{uid}/masks/upload")
async def upload_validated_mask(
    uid: UUID,
    mask_type: str = Form(
        ...,
        description=(
            "Тип маски: junction_mask_validated, bridge_mask_validated, "
            "pipe_mask_validated; либо junction_points_validated (JSON с "
            "центрами квадратов)"
        ),
    ),
    file: UploadFile = File(...),
    db: AsyncSession = Depends(get_async_db),
):
    """
    Загрузить валидированную маску.

    Можно вызывать несколько раз для разных типов масок.
    Перезаписывает предыдущую версию.
    """
    result = await db.execute(select(Diagram).where(Diagram.uid == uid))
    diagram = result.scalar_one_or_none()

    if not diagram:
        raise HTTPException(status_code=404, detail="Diagram not found")

    if diagram.status not in (
        DiagramStatus.SKELETONIZED,
        DiagramStatus.VALIDATING_MASKS,
        DiagramStatus.DETECTED_JUNCTIONS,
        DiagramStatus.VALIDATING_JUNCTIONS,
        DiagramStatus.BUILT,
        DiagramStatus.VALIDATED_GRAPH,
        DiagramStatus.OCR_COMPLETED,
    ):
        raise HTTPException(
            status_code=400,
            detail=f"Cannot upload mask: status is '{diagram.status.value}'",
        )

    # Валидация mask_type
    if mask_type not in VALID_MASK_TYPES:
        raise HTTPException(
            status_code=400,
            detail=f"Invalid mask_type '{mask_type}'. Valid: {list(VALID_MASK_TYPES.keys())}",
        )

    # Проверка типа файла
    is_json = mask_type in JSON_MASK_TYPES
    allowed = ({"application/json", "text/json", "application/octet-stream"}
               if is_json else {"image/png", "application/octet-stream"})
    if file.content_type not in allowed:
        raise HTTPException(
            status_code=400,
            detail=f"Invalid file type '{file.content_type}'. Expected: {sorted(allowed)}",
        )

    # Автоматически переводим в VALIDATING_MASKS при первой загрузке
    if diagram.status == DiagramStatus.SKELETONIZED:
        diagram.status = DiagramStatus.VALIDATING_MASKS

    # Сохраняем файл
    art_type = VALID_MASK_TYPES[mask_type]
    stage, filename = MASK_STORAGE_MAP[mask_type]

    storage = StorageService()
    content = await file.read()
    file_path, file_size = await storage.save_file(
        uid, stage, filename, content
    )

    # Удаляем старый артефакт если есть
    old_result = await db.execute(
        select(Artifact).where(
            Artifact.diagram_uid == uid,
            Artifact.artifact_type == art_type,
        )
    )
    old_artifact = old_result.scalar_one_or_none()
    if old_artifact:
        await db.delete(old_artifact)
        await db.flush()

    # Создаём новый артефакт
    artifact = Artifact(
        diagram_uid=uid,
        artifact_type=art_type,
        file_path=file_path,
        file_size=file_size,
        mime_type="application/json" if is_json else "image/png",
    )
    db.add(artifact)

    await db.commit()

    await sheet_pairs.acount_edit(  # Ф1-Д.6.6
        uid, "masks" if mask_type == "pipe_mask_validated" else "junction")
    return {
        "status": "uploaded",
        "mask_type": mask_type,
        "file_size": file_size,
        "uid": str(uid),
    }


# ---------------------------------------------------------------------------
# Node mask regeneration helper
# ---------------------------------------------------------------------------

#: Запас окна вокруг крайних координат полигона: PIL округляет вершины и
#: обводку, пиксель может лечь на 1 за floor/ceil; 2 — с запасом.
_NODE_WINDOW_PAD = 2
#: Дальше этого координаты — «битые»: такую аннотацию считаем старым путём.
_NODE_COORD_LIMIT = 1_000_000


def _node_ann_mask_full(ann: dict, height: int, width: int) -> np.ndarray:
    """Маска одной аннотации во весь лист — прежний расчёт (редкий путь, эталон)."""
    from PIL import Image, ImageDraw

    ann_mask = np.zeros((height, width), dtype=np.uint8)

    seg = ann.get("segmentation")
    if seg and isinstance(seg, list):
        pil_mask = Image.new("L", (width, height), 0)
        draw = ImageDraw.Draw(pil_mask)
        for polygon in seg:
            if len(polygon) >= 6:
                coords = [(polygon[i], polygon[i + 1]) for i in range(0, len(polygon), 2)]
                draw.polygon(coords, outline=1, fill=1)
        ann_mask = np.array(pil_mask, dtype=np.uint8)

    if ann_mask.max() == 0 and "bbox" in ann and ann["bbox"]:
        x, y, w, h = [int(v) for v in ann["bbox"]]
        x2 = min(x + w, width)
        y2 = min(y + h, height)
        x = max(0, x)
        y = max(0, y)
        ann_mask[y:y2, x:x2] = 1
    return ann_mask


def _node_polygons_window(polygons, height: int, width: int):
    """Окно (x0, y0, x1, y1) под полигоны; None — координаты не для быстрого пути."""
    import math

    x_min = y_min = float("inf")
    x_max = y_max = float("-inf")
    for coords in polygons:
        for px, py in coords:
            for v in (px, py):
                if not isinstance(v, (int, float)) or not math.isfinite(v) or abs(v) > _NODE_COORD_LIMIT:
                    return None
            x_min = min(x_min, px)
            x_max = max(x_max, px)
            y_min = min(y_min, py)
            y_max = max(y_max, py)
    return (
        max(0, math.floor(x_min) - _NODE_WINDOW_PAD),
        max(0, math.floor(y_min) - _NODE_WINDOW_PAD),
        min(width, math.ceil(x_max) + _NODE_WINDOW_PAD + 1),
        min(height, math.ceil(y_max) + _NODE_WINDOW_PAD + 1),
    )


def _image_size_hw(path) -> "tuple[int, int] | None":
    """(высота, ширина) оригинала по заголовку, без декодирования листа (п. 40, 1б).

    Раньше ради `shape` декодировался весь оригинал `cv2.imread` (A0 ~1.4 с).
    Заголовок PIL даёт тот же размер, кроме случаев, где `cv2.imread` поворачивает
    по EXIF; там и при любом сбое чтения заголовка — прежний `cv2.imread`.
    """
    from PIL import Image, UnidentifiedImageError

    try:
        with Image.open(path) as im:
            orientation = im.getexif().get(0x0112, 1)
            if orientation in (None, 1):
                width, height = im.size
                return int(height), int(width)
    except (OSError, ValueError, UnidentifiedImageError, Image.DecompressionBombError) as exc:
        logger.warning("node_mask: размер %s по заголовку не прочитан (%s) — читаем лист целиком",
                       path, exc)
    img = cv2.imread(str(path))
    if img is None:
        return None
    return img.shape[0], img.shape[1]


def _generate_node_mask_from_coco(coco_data: dict, height: int, width: int) -> np.ndarray:
    """Generate node_mask from COCO dict (same logic as segmentation.generate_node_mask).

    Синхронная и тяжёлая — звать через `asyncio.to_thread` (п. 41 плана работ).

    Работа в окне аннотации (п. 40): раньше на каждую аннотацию — маска во весь
    лист и `np.maximum` по листу (A0: 36 с, всё это время API стоял).
    ⚠ Полигоны рисуются на ОДНОМ полноразмерном черновом холсте PIL в
    АБСОЛЮТНЫХ координатах: PIL не инвариантен к сдвигу при дробных координатах
    (28 из 3 000 полигонов ±1 px), рисовать в кропе со сдвигом нельзя. Из
    холста читается и обнуляется только окно. «Пустой полигон → bbox» —
    по каждой аннотации. Результат побайтно равен прежнему
    (`tests/test_node_mask_crop.py`). С копией в `worker/tasks/segmentation.py`
    не сводить: там другие правила (RLE, плоский полигон, перехват ошибок).
    """
    from PIL import Image, ImageDraw

    categories = {cat["id"]: cat["name"] for cat in coco_data.get("categories", [])}

    # Исключаем из node_mask: truba, annotation, napravlenie.
    # napravlenie — стрелка направления НА трубе: труба должна проходить сквозь
    # её bbox, поэтому bbox не вырезаем из pipe_mask (направление обрабатывается
    # как атрибут спец-узла в графе). ВАЖНО держать список синхронным с
    # worker/tasks/segmentation.py::generate_node_mask, иначе правка теряется
    # при ревалидации детекции. strelka НЕ исключаем.
    excluded_names = {"truba", "annotation", "napravlenie"}
    excluded_ids = {
        cat_id for cat_id, cat_name in categories.items()
        if cat_name.lower() in excluded_names
    }

    mask = np.zeros((height, width), dtype=np.uint8)
    canvas = None
    draw = None

    for ann in coco_data.get("annotations", []):
        cat_id = ann.get("category_id")
        if cat_id in excluded_ids:
            continue

        drawn = False
        seg = ann.get("segmentation")
        if seg and isinstance(seg, list):
            polygons = []
            for polygon in seg:
                if len(polygon) >= 6:
                    polygons.append([(polygon[i], polygon[i + 1]) for i in range(0, len(polygon), 2)])
            box = _node_polygons_window(polygons, height, width) if polygons else None
            if polygons and box is None:
                # Битые координаты — прежний расчёт во весь лист, без догадок.
                mask = np.maximum(mask, _node_ann_mask_full(ann, height, width))
                continue
            if box is not None and box[0] < box[2] and box[1] < box[3]:
                if canvas is None:
                    canvas = Image.new("L", (width, height), 0)
                    draw = ImageDraw.Draw(canvas)
                for coords in polygons:
                    draw.polygon(coords, outline=1, fill=1)
                window = np.array(canvas.crop(box), dtype=np.uint8)
                canvas.paste(0, box)
                if window.any():
                    x0, y0, x1, y1 = box
                    region = mask[y0:y1, x0:x1]
                    np.maximum(region, window, out=region)
                    drawn = True

        if not drawn and "bbox" in ann and ann["bbox"]:
            x, y, w, h = [int(v) for v in ann["bbox"]]
            x2 = min(x + w, width)
            y2 = min(y + h, height)
            x = max(0, x)
            y = max(0, y)
            region = mask[y:y2, x:x2]
            np.maximum(region, 1, out=region)

    return mask * 255


@router.post("/{uid}/nodes/update")
async def update_nodes(
    uid: UUID,
    file: UploadFile = File(...),
    db: AsyncSession = Depends(get_async_db),
):
    """
    Update coco_validated.json and regenerate node_mask.png.

    Used by pipe_tab when user adds new equipment nodes during mask validation.
    Accepts updated COCO JSON, saves as coco_validated artifact,
    regenerates node_mask from it.
    """
    result = await db.execute(select(Diagram).where(Diagram.uid == uid))
    diagram = result.scalar_one_or_none()

    if not diagram:
        raise HTTPException(status_code=404, detail="Diagram not found")

    if diagram.status not in (
        DiagramStatus.SKELETONIZED,
        DiagramStatus.VALIDATING_MASKS,
        DiagramStatus.VALIDATED_MASKS,
        DiagramStatus.SKELETONIZED_FINAL,
        DiagramStatus.DETECTED_JUNCTIONS,
        DiagramStatus.VALIDATING_JUNCTIONS,
        DiagramStatus.BUILT,
        DiagramStatus.VALIDATED_GRAPH,
        DiagramStatus.OCR_COMPLETED,
    ):
        raise HTTPException(
            status_code=400,
            detail=f"Cannot update nodes: status is '{diagram.status.value}'",
        )

    # Read and validate JSON
    content = await file.read()
    try:
        coco_data = json.loads(content)
    except json.JSONDecodeError:
        raise HTTPException(status_code=400, detail="Invalid JSON")

    if "annotations" not in coco_data or "categories" not in coco_data:
        raise HTTPException(status_code=400, detail="Invalid COCO format: missing annotations or categories")

    # COCO → маска → строки — под замком листа (red-team п. 41): расчёт маски
    # ушёл в поток, и вторая правка того же листа вклинивалась между записью
    # COCO и записью маски — на диске оставались COCO одной правки и маска
    # другой. Другие воркеры uvicorn ждут на FOR UPDATE строки листа.
    async with sheet_lock("nodes", uid):
        await db.execute(select(Diagram).where(Diagram.uid == uid).with_for_update())
        storage = StorageService()

        # 1. Save updated coco_validated.json
        coco_path, coco_size = await storage.save_file(
            uid, "detection", "coco_validated.json", content
        )

        # Update or create COCO_VALIDATED artifact
        old = await db.execute(
            select(Artifact).where(
                Artifact.diagram_uid == uid,
                Artifact.artifact_type == ArtifactType.COCO_VALIDATED,
            )
        )
        old_art = old.scalar_one_or_none()
        if old_art:
            old_art.file_path = coco_path
            old_art.file_size = coco_size
        else:
            db.add(Artifact(
                diagram_uid=uid,
                artifact_type=ArtifactType.COCO_VALIDATED,
                file_path=coco_path,
                file_size=coco_size,
                mime_type="application/json",
            ))

        # 2. Regenerate node_mask from updated COCO
        # Get image dimensions from coco_data
        images = coco_data.get("images", [])
        if images:
            img_w = images[0].get("width", 0)
            img_h = images[0].get("height", 0)
        else:
            img_w, img_h = 0, 0

        # Fallback: read from original image
        if img_w == 0 or img_h == 0:
            orig_result = await db.execute(
                select(Artifact).where(
                    Artifact.diagram_uid == uid,
                    Artifact.artifact_type == ArtifactType.ORIGINAL_IMAGE,
                )
            )
            orig_art = orig_result.scalar_one_or_none()
            if orig_art:
                orig_full = storage.base_path / orig_art.file_path
                dims = await asyncio.to_thread(_image_size_hw, orig_full)
                if dims is not None:
                    img_h, img_w = dims

        if img_w == 0 or img_h == 0:
            raise HTTPException(
                status_code=400,
                detail="Cannot determine image dimensions for node_mask generation",
            )

        # Синхронный расчёт — вне цикла событий: иначе стоит весь API (п. 41).
        node_mask = await asyncio.to_thread(_generate_node_mask_from_coco, coco_data, img_h, img_w)

        # Encode and save
        _, mask_buf = await asyncio.to_thread(cv2.imencode, ".png", node_mask)
        mask_bytes = mask_buf.tobytes()
        mask_path, mask_size = await storage.save_file(
            uid, "segmentation", "node_mask.png", mask_bytes
        )

        # Update or create NODE_MASK artifact
        old_mask = await db.execute(
            select(Artifact).where(
                Artifact.diagram_uid == uid,
                Artifact.artifact_type == ArtifactType.NODE_MASK,
            )
        )
        old_mask_art = old_mask.scalar_one_or_none()
        if old_mask_art:
            old_mask_art.file_path = mask_path
            old_mask_art.file_size = mask_size
        else:
            db.add(Artifact(
                diagram_uid=uid,
                artifact_type=ArtifactType.NODE_MASK,
                file_path=mask_path,
                file_size=mask_size,
                mime_type="image/png",
            ))

        await db.commit()

    await sheet_pairs.acount_edit(uid, "masks")  # Ф1-Д.6.6: узлы при проверке масок
    return {
        "status": "updated",
        "uid": str(uid),
        "annotations_count": len(coco_data.get("annotations", [])),
        "node_mask_size": mask_size,
    }


@router.post("/{uid}/masks/complete")
async def complete_mask_validation(
    uid: UUID,
    db: AsyncSession = Depends(get_async_db),
):
    """
    Завершить валидацию масок.

    Проверяет наличие всех трёх валидированных масок.
    Переводит VALIDATING_MASKS → VALIDATED_MASKS.
    Автоматически запускает task_skeletonize_simple для перестройки скелета.
    """
    result = await db.execute(select(Diagram).where(Diagram.uid == uid))
    diagram = result.scalar_one_or_none()

    if not diagram:
        raise HTTPException(status_code=404, detail="Diagram not found")

    if diagram.status not in (
        DiagramStatus.VALIDATING_MASKS,
        DiagramStatus.SKELETONIZED,
        DiagramStatus.VALIDATED_MASKS,
        # Idempotent: chain already moved past mask validation
        DiagramStatus.SKELETONIZING_FINAL,
        DiagramStatus.SKELETONIZED_FINAL,
        DiagramStatus.DETECTING_JUNCTIONS,
        DiagramStatus.DETECTED_JUNCTIONS,
        DiagramStatus.BUILT,
        DiagramStatus.VALIDATED_GRAPH,
        DiagramStatus.OCR_COMPLETED,
    ):
        raise HTTPException(
            status_code=400,
            detail=f"Cannot complete validation: status is '{diagram.status.value}'",
        )

    # Проверяем наличие валидированной pipe mask.
    # Если маска не загружена — копируем оригинальную как validated.
    # Junction/bridge маски теперь на ОТДЕЛЬНОМ шаге (после junction detection).
    ORIGINAL_TO_VALIDATED = {
        ArtifactType.PIPE_MASK_VALIDATED: (ArtifactType.PIPE_MASK, "pipe_mask_validated.png"),
    }

    storage = StorageService()

    for validated_type, (original_type, validated_filename) in ORIGINAL_TO_VALIDATED.items():
        result = await db.execute(
            select(Artifact).where(
                Artifact.diagram_uid == uid,
                Artifact.artifact_type == validated_type,
            )
        )
        if result.scalar_one_or_none():
            continue  # уже загружена

        # Найти оригинальную маску в DB
        result = await db.execute(
            select(Artifact).where(
                Artifact.diagram_uid == uid,
                Artifact.artifact_type == original_type,
            )
        )
        original_artifact = result.scalar_one_or_none()
        if not original_artifact:
            raise HTTPException(
                status_code=400,
                detail=f"Original mask '{original_type.value}' not found in DB. "
                       f"Cannot auto-approve.",
            )

        # Копируем файл
        original_path = storage.base_path / original_artifact.file_path
        validated_path = original_path.parent / validated_filename

        if not original_path.exists():
            raise HTTPException(
                status_code=400,
                detail=f"Original mask file not found: {original_artifact.file_path}",
            )

        await asyncio.to_thread(shutil.copy2, str(original_path), str(validated_path))

        # Создаём артефакт
        artifact = Artifact(
            diagram_uid=uid,
            artifact_type=validated_type,
            file_path=str(validated_path.relative_to(storage.base_path)),
            file_size=validated_path.stat().st_size,
            mime_type="image/png",
        )
        db.add(artifact)
        await db.flush()

    # Ф1-Д.1: снимок «после» — одна точка для всех дверей «Подтвердить».
    await sheet_pairs.arecord_after(uid, "masks", "validation.complete_mask_validation", diagram)

    # Обновляем статус — только если ещё не ушли вперёд
    already_past = diagram.status in (
        DiagramStatus.SKELETONIZING_FINAL,
        DiagramStatus.SKELETONIZED_FINAL,
        DiagramStatus.DETECTING_JUNCTIONS,
        DiagramStatus.DETECTED_JUNCTIONS,
        DiagramStatus.VALIDATED_JUNCTIONS,
        DiagramStatus.BUILDING_GRAPH,
        DiagramStatus.BUILT,
        DiagramStatus.VALIDATED_GRAPH,
        DiagramStatus.OCR_COMPLETED,
    )

    task_id = None
    stage_busy: list[dict] = []
    if not already_past:
        obs.bind(uid=str(uid), phase="validation")
        previous_state = (diagram.status, diagram.error_stage, diagram.error_message)
        diagram.status = DiagramStatus.VALIDATED_MASKS
        diagram.error_message = None
        diagram.error_stage = None
        await db.commit()

        # Скелетизация уже идёт — второй не ставим, оператору след полем
        # `stage_busy` (решение Максима 08.12), подтверждение не роняем.
        busy = await skip_if_busy(db, uid, "worker.tasks.skeleton.task_skeletonize_simple")
        if busy is not None:
            stage_busy.append(busy)
        else:
            task_id = await async_safe_dispatch(
                "worker.tasks.skeleton.task_skeletonize_simple",
                args=[str(uid)],
                headers=dispatch_headers(diagram, uid),
            )
            await note_dispatched(db, uid, "worker.tasks.skeleton.task_skeletonize_simple", task_id, generation=getattr(diagram, "generation", None))
        if task_id is None and not stage_busy:
            # Молчаливый `None` здесь дороже всего: `validated_masks` не лежит
            # в `_MANUAL_INPROGRESS`, а бусина перекрёстков при нём «в процессе»,
            # то есть доступных кнопок у оператора не остаётся ни одной.
            await _restore_and_fail(db, diagram, previous_state, "скелетизации")

    return {
        "status": "validated_masks",
        "message": "Mask validation completed",
        "task_id": task_id,
        "stage_busy": stage_busy,
        "uid": str(uid),
    }


# ==================== Phase 6 (Junction Validation) ====================


@router.post("/{uid}/junctions/start")
async def start_junction_validation(
    uid: UUID,
    db: AsyncSession = Depends(get_async_db),
):
    """
    Начать валидацию перекрёстков/мостов.

    Переводит DETECTED_JUNCTIONS → VALIDATING_JUNCTIONS.
    После этого UI может загружать junction_mask/bridge_mask и редактировать.
    """
    result = await db.execute(select(Diagram).where(Diagram.uid == uid))
    diagram = result.scalar_one_or_none()

    if not diagram:
        raise HTTPException(status_code=404, detail="Diagram not found")

    if diagram.status not in (
        DiagramStatus.DETECTED_JUNCTIONS,
        DiagramStatus.VALIDATING_JUNCTIONS,
    ):
        raise HTTPException(
            status_code=400,
            detail=f"Cannot start junction validation: status is '{diagram.status.value}', "
                   f"expected 'detected_junctions'",
        )

    if diagram.status == DiagramStatus.DETECTED_JUNCTIONS:
        diagram.status = DiagramStatus.VALIDATING_JUNCTIONS
        diagram.error_message = None
        diagram.error_stage = None
        await db.commit()

    await sheet_pairs.acount_edit(uid, "junction", "open")  # Ф1-Д.6.6
    return {
        "status": "validating_junctions",
        "message": "Junction validation started",
        "uid": str(uid),
    }


@router.post("/{uid}/junctions/complete")
async def complete_junction_validation(
    uid: UUID,
    db: AsyncSession = Depends(get_async_db),
):
    """
    Завершить валидацию перекрёстков/мостов.

    Если validated маски не загружены — копирует оригинальные как validated.
    Переводит → VALIDATED_JUNCTIONS.
    Автоматически запускает task_build_graph.
    """
    result = await db.execute(select(Diagram).where(Diagram.uid == uid))
    diagram = result.scalar_one_or_none()

    if not diagram:
        raise HTTPException(status_code=404, detail="Diagram not found")

    if diagram.status not in (
        DiagramStatus.DETECTED_JUNCTIONS,
        DiagramStatus.VALIDATING_JUNCTIONS,
        # Idempotent: chain already moved past junction validation
        DiagramStatus.VALIDATED_JUNCTIONS,
        DiagramStatus.BUILDING_GRAPH,
        DiagramStatus.BUILT,
    ):
        raise HTTPException(
            status_code=400,
            detail=f"Cannot complete junction validation: status is '{diagram.status.value}'",
        )

    # Если validated маски не загружены — копируем оригинальные
    ORIGINAL_TO_VALIDATED = {
        ArtifactType.JUNCTION_MASK_VALIDATED: (ArtifactType.JUNCTION_MASK, "junction_mask_validated.png"),
        ArtifactType.BRIDGE_MASK_VALIDATED: (ArtifactType.BRIDGE_MASK, "bridge_mask_validated.png"),
    }

    storage = StorageService()

    for validated_type, (original_type, validated_filename) in ORIGINAL_TO_VALIDATED.items():
        result = await db.execute(
            select(Artifact).where(
                Artifact.diagram_uid == uid,
                Artifact.artifact_type == validated_type,
            )
        )
        if result.scalar_one_or_none():
            continue  # уже загружена

        # Найти оригинальную маску
        result = await db.execute(
            select(Artifact).where(
                Artifact.diagram_uid == uid,
                Artifact.artifact_type == original_type,
            )
        )
        original_artifact = result.scalar_one_or_none()
        if not original_artifact:
            raise HTTPException(
                status_code=400,
                detail=f"Original mask '{original_type.value}' not found. "
                       f"Junction detection may not have completed.",
            )

        # Копируем файл
        original_path = storage.base_path / original_artifact.file_path
        validated_path = original_path.parent / validated_filename

        if not original_path.exists():
            raise HTTPException(
                status_code=400,
                detail=f"Original mask file not found: {original_artifact.file_path}",
            )

        await asyncio.to_thread(shutil.copy2, str(original_path), str(validated_path))

        artifact = Artifact(
            diagram_uid=uid,
            artifact_type=validated_type,
            file_path=str(validated_path.relative_to(storage.base_path)),
            file_size=validated_path.stat().st_size,
            mime_type="image/png",
        )
        db.add(artifact)
        await db.flush()

    # Ф1-Д.1: снимок «после» — одна точка для всех дверей «Подтвердить».
    await sheet_pairs.arecord_after(uid, "junction", "validation.complete_junction_validation",
                                    diagram)

    # Обновляем статус — только если ещё не ушли вперёд
    already_past = diagram.status in (
        DiagramStatus.VALIDATED_JUNCTIONS,
        DiagramStatus.BUILDING_GRAPH,
        DiagramStatus.BUILT,
    )

    task_id = None
    contour_task_id = None
    ocr_task_id = None
    # Хвост сообщения про OCR: он единственный, чей отказ НЕ откатывается,
    # поэтому про него надо сказать словами, а не молчаливым `null`.
    ocr_note = ""
    # ...и то же самое МАШИНЕ. Прозы клиенту мало: `ocr_task_id: null` одинаков
    # у трёх исходов (ушёл / выключен конфигом / не ушёл), поэтому различить их
    # можно было только подстрокой в англоязычном `message` — и клиент не
    # различал (пункт 1-48, red-team №9 ревизии связки, MEASUREMENTS §104з).
    # Этап называется словарём `ProcessingStage.stage_type`: этой же картой
    # клиент уже читает `/stages`, поэтому новый этап веера доедет до своей
    # бусины без правки клиента.
    dispatch_failed: list[str] = []
    # Этапы, уже шедшие на момент подтверждения: задача не поставлена, текст
    # для оператора (`app/services/stage_busy.py`).
    stage_busy: list[dict] = []
    # Что именно сделано со сборкой графа — тем же правилом, что и с OCR ниже:
    # `task_id: null` у Б13 и у отказа брокера выглядит одинаково, поэтому исход
    # называется словами.
    graph_note = ""
    if not already_past:
        obs.bind(uid=str(uid), phase="validation")
        previous_state = (diagram.status, diagram.error_stage, diagram.error_message)
        diagram.status = DiagramStatus.VALIDATED_JUNCTIONS
        diagram.error_message = None
        diagram.error_stage = None
        await db.commit()

        # Б13: тот же заслон, что в `app/api/graph.py`. Точек диспатча сборки
        # ровно две, и гонка между ними дала 7 замеренных пар одновременного
        # `graph_building` (1-23, 344.5 с CPU); гард задачи обе копии пропускает.
        # Занятый этап — след полем `stage_busy` (решение Максима 08.12).
        running_build = await skip_if_busy(db, uid, "worker.tasks.graph.task_build_graph")
        if running_build is not None:
            stage_busy.append(running_build)
            graph_note = ", graph build already running"
        else:
            # Auto-dispatch graph build + OCR (parallel)
            task_id = await async_safe_dispatch(
                "worker.tasks.graph.task_build_graph",
                args=[str(uid)],
                queue="gpu",
                headers=dispatch_headers(diagram, uid),
            )
            if task_id is None:
                await _restore_and_fail(db, diagram, previous_state, "сборки графа")
            await note_dispatched(db, uid, "worker.tasks.graph.task_build_graph", task_id, generation=getattr(diagram, "generation", None))
            graph_note = ", graph build started"

        # SAM2 contours are NOT auto-run anymore -- they are triggered on
        # demand from the contours step (optionally for a selected subset of
        # elements) via POST /api/contours/{uid}/extract.
        contour_task_id = None

        # OCR -- parallel with graph and SAM2 (separate worker, queue "ocr").
        # Skip entirely if disabled in project config (ocr.enabled: false).
        from app.services.project_loader import get_project_loader as _gpl
        _pc_ocr = _gpl().load(diagram.project_code)
        ocr_busy = None
        if _pc_ocr and getattr(_pc_ocr.ocr, "enabled", True):
            ocr_busy = (await skip_if_busy(db, uid, "worker.tasks.ocr.task_run_ocr")
                        or await auto_ocr_blocked(db, uid))
        if ocr_busy is not None:
            stage_busy.append(ocr_busy)
            ocr_note = ", OCR skipped"
        elif _pc_ocr and getattr(_pc_ocr.ocr, "enabled", True):
            ocr_task_id = await async_safe_dispatch(
                "worker.tasks.ocr.task_run_ocr",
                args=[str(uid)],
                queue="ocr",
                headers=dispatch_headers(diagram, uid),
            )
            if ocr_task_id is None:
                # Возвращать состояние ЗДЕСЬ нельзя: сборка графа уже в брокере,
                # и возврат осиротил бы бегущую задачу. Поэтому граница — отказ
                # OCR не откат, а честный ответ плюс след; штатное восстановление
                # даёт тот же OCR из `graph/complete-simple` (docs/API.md §7
                # называет его idempotent safety net).
                logger.warning(
                    "Отправка OCR не удалась — состояние НЕ возвращаю, "
                    "сборка графа уже поставлена (%s)", task_id,
                    extra={"event": "dispatch_failed"},
                )
                ocr_note = ", OCR NOT started (broker unavailable)"
                dispatch_failed.append(StageType.OCR.value)
            else:
                ocr_note = ", OCR started"
                await note_dispatched(db, uid, "worker.tasks.ocr.task_run_ocr", ocr_task_id, generation=getattr(diagram, "generation", None))
        else:
            ocr_note = ", OCR disabled"

    return {
        "status": "validated_junctions",
        # Сообщение обещает ровно то, что сделано. Прежняя редакция обещала
        # «graph build + contours + OCR started» всегда — при том что
        # `contour_task_id` захардкожен `None` (SAM2 давно ручной), а OCR мог
        # не уйти вовсе.
        "message": (
            "Junction validation completed"
            if already_past
            else f"Junction validation completed{graph_note}{ocr_note}"
        ),
        "task_id": task_id,
        "contour_task_id": contour_task_id,
        "ocr_task_id": ocr_task_id,
        # Пусто = отказов отправки не было. Не `null`: отсутствие отказа —
        # такой же факт, как отказ, и клиент обязан отличать его от «поля нет».
        "dispatch_failed": dispatch_failed,
        "stage_busy": stage_busy,
        "uid": str(uid),
    }


@router.post("/{uid}/graph/complete-simple")
async def complete_simple_graph_validation(
    uid: UUID,
    db: AsyncSession = Depends(get_async_db),
):
    """
    Завершить Simple-валидацию графа → запустить OCR.

    Отличие от complete: НЕ запускает FXML, а запускает task_run_ocr.
    Переводит VALIDATING_GRAPH → VALIDATED_GRAPH → auto-start OCR.
    """
    result = await db.execute(select(Diagram).where(Diagram.uid == uid))
    diagram = result.scalar_one_or_none()

    if not diagram:
        raise HTTPException(status_code=404, detail="Diagram not found")

    if diagram.status not in (
        DiagramStatus.VALIDATING_GRAPH,
        DiagramStatus.BUILT,
        DiagramStatus.VALIDATED_GRAPH,
    ) and diagram.status not in _SIMPLE_ALREADY_PAST:
        raise HTTPException(
            status_code=400,
            detail=f"Cannot complete simple validation: status is '{diagram.status.value}'",
        )

    # Проверить наличие GRAPH_VALIDATED.
    # Раньше здесь молча копировался GRAPH_JSON — дальше пайплайн шёл по
    # устаревшему графу без ручных правок. Теперь требуем сохранение.
    validated_result = await db.execute(
        select(Artifact).where(
            Artifact.diagram_uid == uid,
            Artifact.artifact_type == ArtifactType.GRAPH_VALIDATED,
        )
    )
    if not validated_result.scalar_one_or_none():
        raise HTTPException(
            status_code=400,
            detail="Граф не сохранён — сначала сохраните правки "
                   "(кнопка «Сохранить»), затем подтвердите.",
        )

    # Ф1-Д.1: снимок «после» — граф оператора ДО страховочного слияния OCR ниже
    # (иначе текст автомата попал бы в «правки оператора»).
    await sheet_pairs.arecord_after(uid, "graph", "validation.complete_simple_graph_validation",
                                    diagram)

    # === Safety-net слияния OCR -> граф ===
    # Основное слияние — в конце OCR-таска. Здесь на случай, если OCR уже готов
    # (альтернативный параллельный путь): переносим блоки в graph_validated.
    try:
        from app.services.ocr_graph_merge import merge_ocr_result_into_graph
        gv_res = await db.execute(
            select(Artifact).where(
                Artifact.diagram_uid == uid,
                Artifact.artifact_type == ArtifactType.GRAPH_VALIDATED,
            )
        )
        gv_art = gv_res.scalar_one_or_none()
        ocr_res = await db.execute(
            select(Artifact).where(
                Artifact.diagram_uid == uid,
                Artifact.artifact_type == ArtifactType.OCR_RESULT,
            )
        )
        ocr_art = ocr_res.scalar_one_or_none()
        if gv_art and ocr_art:
            _storage = StorageService()
            await asyncio.to_thread(
                merge_ocr_result_into_graph,
                str(_storage.base_path / gv_art.file_path),
                str(_storage.base_path / ocr_art.file_path),
            )
    except Exception as exc:  # noqa: BLE001 — страховка, не основной путь
        # Основное слияние — в конце OCR-таска; провал страховки не должен
        # ронять подтверждение схемы, но и молчать ему нельзя.
        logger.warning("[%s] safety-net слияния OCR -> граф не прошло: %s",
                       uid, exc, exc_info=True)

    # Статус → VALIDATED_GRAPH. Контуры идут СЛЕДУЮЩИМ шагом; авто-пропуск
    # OCR (если отключён) происходит ПОСЛЕ контуров — в complete_contour_validation.
    #
    # Повторный проход фазы B (Н2с): статус НЕ двигаем и OCR НЕ переотправляем.
    # Тупое расширение гейта здесь было бы хуже 400: обработчик увёл бы готовую
    # схему назад в `validated_graph` И запустил распознавание заново, стерев
    # привязку подписей. Семантика та же, что у `/masks/complete` выше.
    already_past = diagram.status in _SIMPLE_ALREADY_PAST

    from app.services.project_loader import get_project_loader as _gpl
    _pc = _gpl().load(diagram.project_code)
    _ocr_on = bool(_pc and getattr(_pc.ocr, "enabled", True))

    task_id = None
    stage_busy: list[dict] = []
    if already_past and diagram.status in _SIMPLE_LAYOUT_AFTER:
        # Истина фазы B могла смениться — холст на неё больше не годится.
        # Диспетчер идемпотентен по sha: на неизменённом графе ответит
        # ALREADY_FRESH и не сделает НИ ЕДИНОЙ минуты работы, на изменённом —
        # поставит пересчёт, о котором вкладка и предупреждает.
        # ⛔ Без `force`: решение №9 в силе — холст законно затирает СМЕНА
        # ИСТИНЫ, а её видно и без флага. С `force` метка `operator_saved`
        # слетала бы и на неизменённом графе (та же ловушка, что закрыта в Н1).
        # ⚠ Свежесть считает ОДИН модуль (`modules/graph/core/canvas_state`) —
        # проверять её здесь вторым кодом нельзя: две реализации канона дают
        # расходящиеся sha и ложное «устарело».
        await dispatch_layout(uid, db)
    if not already_past:
        obs.bind(uid=str(uid), phase="validation")
        previous_state = (diagram.status, diagram.error_stage, diagram.error_message)
        diagram.status = DiagramStatus.VALIDATED_GRAPH
        diagram.error_message = None
        diagram.error_stage = None
        await db.commit()

        # Занятый OCR или запрет повторного прогона на старом листе с правками
        # оператора (red-team 08.12: иначе 17 мин CPU -> OcrRerunBlockedError ->
        # ERROR -> «повтор» в validated_graph -> снова) — не ставить, сказать.
        busy = ((await skip_if_busy(db, uid, "worker.tasks.ocr.task_run_ocr")
                 or await auto_ocr_blocked(db, uid))
                if _ocr_on else None)
        if busy is not None:
            # OCR уже идёт — второй не ставим, след полем `stage_busy`.
            stage_busy.append(busy)
        elif _ocr_on:
            # Auto-dispatch OCR (NOT FXML!)
            task_id = await async_safe_dispatch(
                "worker.tasks.ocr.task_run_ocr",
                args=[str(uid)],
                queue="ocr",
                headers=dispatch_headers(diagram, uid),
            )
            await note_dispatched(db, uid, "worker.tasks.ocr.task_run_ocr", task_id, generation=getattr(diagram, "generation", None))
            if task_id is None:
                # Здесь OCR — единственная задача шага, и возвращать есть куда:
                # точка входа `validating_graph` лежит в `_MANUAL_INPROGRESS`,
                # то есть вкладка открывается повторно и подтверждение уходит снова.
                await _restore_and_fail(db, diagram, previous_state, "OCR")

    return {
        "status": diagram.status.value,
        "message": "Simple validation completed" + ("" if _ocr_on else ", OCR disabled (skipped after contours)"),
        "task_id": task_id,
        "stage_busy": stage_busy,
        "uid": str(uid),
    }


# ==================== Phase 5 (Graph) ====================


@router.post("/{uid}/graph/start")
async def start_graph_validation(
    uid: UUID,
    db: AsyncSession = Depends(get_async_db),
):
    """
    Начать валидацию графа.

    Переводит диаграмму из BUILT → VALIDATING_GRAPH.
    После этого UI может загружать graph_json и редактировать граф.
    """
    result = await db.execute(select(Diagram).where(Diagram.uid == uid))
    diagram = result.scalar_one_or_none()

    if not diagram:
        raise HTTPException(status_code=404, detail="Diagram not found")

    # Н8+: единственный в семействе, кто не пускал после `validated_graph`.
    # Набор сведён с `/graph/save`; при уже пройденных статусах отвечаем OK
    # БЕЗ смены статуса — иначе «начать валидацию» превратилось бы в скрытый
    # откат готовой схемы в `validating_graph`.
    if diagram.status not in (
        DiagramStatus.BUILT,
        DiagramStatus.VALIDATING_GRAPH,
        DiagramStatus.VALIDATED_GRAPH,
        DiagramStatus.CONTOURS_VALIDATED,
        DiagramStatus.OCR_COMPLETED,
        DiagramStatus.OCR_BOUND,
        DiagramStatus.GENERATING_FXML,
        DiagramStatus.COMPLETED,
    ):
        raise HTTPException(
            status_code=400,
            detail=f"Cannot start graph validation: status is '{diagram.status.value}', expected 'built'",
        )

    if diagram.status == DiagramStatus.BUILT:
        diagram.status = DiagramStatus.VALIDATING_GRAPH
        diagram.error_message = None
        diagram.error_stage = None
        await db.commit()

    await sheet_pairs.acount_edit(uid, "graph", "open")  # Ф1-Д.6.6
    return {
        "status": diagram.status.value,
        "message": "Graph validation started",
        "uid": str(uid),
    }


@router.post("/{uid}/graph/save")
async def save_validated_graph(
    uid: UUID,
    file: UploadFile = File(...),
    db: AsyncSession = Depends(get_async_db),
    if_match: Annotated[Optional[str], Header(alias="If-Match")] = None,
    keep_text_layer: Annotated[bool, Query()] = False,
):
    """
    Сохранить валидированный граф.

    Принимает JSON файл графа, сохраняет как GRAPH_VALIDATED артефакт.
    Автоматически переводит в VALIDATING_GRAPH если ещё BUILT.

    Запись — через одну точку `graph_store` (ревизия + файловый замок).
    `If-Match: "<ревизия>"` — ревизия графа, от которой строил клиент: граф
    на сервере успел измениться (повторный OCR влил новый прогон, сохранила
    другая вкладка) -> 409, файл не тронут. Без заголовка запись безусловная
    (клиенты, которые ещё не передают ревизию). Ответ несёт новую `revision`.
    """
    result = await db.execute(select(Diagram).where(Diagram.uid == uid))
    diagram = result.scalar_one_or_none()

    if not diagram:
        raise HTTPException(status_code=404, detail="Diagram not found")

    # Гейт пересборки — ПЕРЕД собственным списком, и это не дубль: список ниже
    # ВЛОЖЕН в `GRAPH_READY_STATUSES` (сторож — `test_graph_rebuild_gate.py`),
    # поэтому пускаемое множество не меняется ни на клетку. Меняется ТЕКСТ
    # отказа: у пересборки он несёт машинный признак, по которому вкладка
    # морозит буфер и глушит автосохранение (блок 5). Без этого правка жила бы
    # на пути, которого клиент не потребляет: сохранение «Проверки схемы»
    # и «Привязки» приходит СЮДА, а не на гейты `contours`/`ocr`.
    require_graph_ready(diagram)

    if diagram.status not in (
        DiagramStatus.BUILT,
        DiagramStatus.VALIDATING_GRAPH,
        DiagramStatus.VALIDATED_GRAPH,
        DiagramStatus.CONTOURS_VALIDATED,
        DiagramStatus.OCR_COMPLETED,
        DiagramStatus.OCR_BOUND,
        # Свободный вход в пройденный этап без права сохранить — это тот же
        # «400 после часа работы», только перенесённый с подтверждения на
        # кнопку «Сохранить». Вкладка открывается и из готовой схемы.
        DiagramStatus.GENERATING_FXML,
        DiagramStatus.COMPLETED,
        # ⛔ `ERROR` — решение №3 редтима, доведённое до конца возвратом ревизии
        # связки 3+5: «упавший OCR фазу B не запирает, оператор обязан
        # сохранить контуры, которые считал руками». Не сохранял: ПЕРВАЯ запись
        # вкладки «Контуры» приходит СЮДА (`ContourTab._save_graph` зовёт
        # `super()` раньше `PUT /contours/validated`), и 400 здесь обрывал
        # сохранение до контуров. Упавшую СБОРКУ это не пускает — её отбивает
        # гейт выше по `error_stage`.
        DiagramStatus.ERROR,
    ):
        raise HTTPException(
            status_code=400,
            detail=f"Cannot save graph: status is '{diagram.status.value}', "
            f"expected 'built' or 'validating_graph'",
        )

    # Ревизия и тело разбираются ДО смены статуса: отказ (400/409) не должен
    # оставлять за собой полузаписанное состояние.
    try:
        base_revision = graph_store.parse_if_match(if_match)
    except ValueError:
        raise HTTPException(
            status_code=400,
            detail=f"If-Match: ожидался номер ревизии графа, пришло {if_match!r}")
    content = await file.read()
    try:
        graph = json.loads(content)
    except ValueError as exc:
        raise HTTPException(status_code=400,
                            detail=f"Граф не читается как JSON: {exc}")
    if not isinstance(graph, dict):
        raise HTTPException(status_code=400, detail="Граф — не JSON-объект")

    # Сохраняем файл — через одну точку записи графа (ревизия + замок).
    storage = StorageService()
    stage_path = storage.get_stage_path(uid, "graph")
    graph_path = stage_path / "graph_validated.json"
    try:
        revision = await asyncio.to_thread(
            graph_store.write_graph, graph_path, graph,
            base_revision=base_revision, keep_text_layer=keep_text_layer,
            # Пока `graph_validated` нет, вкладка открыта на сыром графе
            # сборки — его ревизию база и обязана повторить (F2).
            source_path=stage_path / "graph.json")
    except graph_store.RevisionConflict as exc:
        raise HTTPException(status_code=409, detail=(
            "Граф на сервере изменён после того, как вкладка его открыла "
            f"(ревизия {exc.current}, у вкладки {exc.expected}): например, "
            "повторное распознавание текста влило новый прогон. Сохранение "
            "отклонено, чтобы не затереть эти изменения; вкладка перечитает "
            "граф."))
    except graph_store.GraphLockTimeout as exc:
        raise HTTPException(status_code=503, detail=(
            f"Граф сейчас записывает другой процесс, повторите сохранение: {exc}"))
    if if_match is None:
        # Решение главной сессии 08.12: 428 — после обновления всех клиентов,
        # пока — след в логе, чтобы видеть, кто ещё пишет вслепую.
        logger.warning(
            "graph/save без If-Match: uid=%s, записана ревизия %s "
            "(keep_text_layer=%s) — запись безусловная",
            uid, revision, keep_text_layer,
            extra={"uid": str(uid), "event": "graph_save_without_if_match",
                   "revision": revision})
    file_path = str(graph_path.relative_to(storage.base_path))
    file_size = graph_path.stat().st_size

    # Строка артефакта — под строкой листа `FOR UPDATE` и правкой на месте
    # (старое, п. 23): прежнее «удалить + вставить» без замка у двух
    # одновременных сохранений давало второму 500 (StaleDataError на DELETE
    # уже снятой строки или нарушение `uq_artifact_diagram_type`), хотя файл
    # он уже записал. Блокировка — до смены статуса: она перечитывает лист.
    from app.services.sheet_generation import lock_sheet
    await lock_sheet(db, uid)

    # Автоматически переводим в VALIDATING_GRAPH
    if diagram.status == DiagramStatus.BUILT:
        diagram.status = DiagramStatus.VALIDATING_GRAPH

    old_result = await db.execute(
        select(Artifact).where(
            Artifact.diagram_uid == uid,
            Artifact.artifact_type == ArtifactType.GRAPH_VALIDATED,
        )
    )
    artifact = old_result.scalar_one_or_none()
    if artifact is None:
        artifact = Artifact(
            diagram_uid=uid,
            artifact_type=ArtifactType.GRAPH_VALIDATED,
            mime_type="application/json",
        )
        db.add(artifact)
    artifact.file_path = file_path
    artifact.file_size = file_size
    artifact.mime_type = "application/json"

    await db.commit()

    await sheet_pairs.acount_edit(uid, "graph")  # Ф1-Д.6.6
    return {
        "status": "saved",
        "file_size": file_size,
        "revision": revision,
        "uid": str(uid),
    }


@router.post("/{uid}/graph/canvas/save")
async def save_canvas_graph(
    uid: UUID,
    file: UploadFile = File(...),
    db: AsyncSession = Depends(get_async_db),
):
    """
    Сохранить граф «Ручной правки» (холст 1920x1080) как GRAPH_CANVAS.

    Отдельный артефакт: GRAPH_VALIDATED остаётся в ОРИГИНАЛЬНЫХ координатах и
    принадлежит вкладкам 7-10, которые его читают и пишут. Холст — производная
    от него, назад не конвертируется (pretransform необратим). Устаревание холста
    ловит клиент по source_sha в canvas_transform; чистку при откате — rollback.
    """
    result = await db.execute(select(Diagram).where(Diagram.uid == uid))
    diagram = result.scalar_one_or_none()

    if not diagram:
        raise HTTPException(status_code=404, detail="Diagram not found")

    # Гейт пересборки — перед собственным списком (см. `/graph/save` выше):
    # множество не меняется, меняется текст отказа.
    require_graph_ready(diagram)

    # «Ручная правка» доступна с OCR_COMPLETED и переоткрывается после экспорта
    if diagram.status not in (
        DiagramStatus.OCR_COMPLETED,
        DiagramStatus.OCR_BOUND,
        DiagramStatus.GENERATING_FXML,
        DiagramStatus.COMPLETED,
    ):
        raise HTTPException(
            status_code=400,
            detail=f"Cannot save canvas graph: status is '{diagram.status.value}', "
            f"expected 'ocr_completed' or later",
        )

    storage = StorageService()
    content = await file.read()

    # Отметка «холст правился руками». Этим путём пишет ТОЛЬКО клиент (автосейв
    # шлёт запрос лишь при несохранённых правках), воркер холст пишет напрямую
    # и флага не ставит. На флаге стоят запрет молчаливо перезаписать правки
    # результатом раскладки и сверка перед записью (§3.3/§3.6 плана
    # docs/planning/AUTO_LAYOUT_INTEGRATION.md).
    try:
        canvas = json.loads(content.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise HTTPException(status_code=400,
                            detail=f"Invalid canvas JSON: {exc}") from exc
    # Флаг ставится, только если ГЕОМЕТРИЯ и правда отличается от лежащего
    # холста. Раньше он ставился на каждое сохранение, а автосейв шлёт запрос
    # по таймеру (120 с) — то есть один заход во вкладку НАВСЕГДА запрещал
    # пересчёт раскладки (`worker/tasks/layout.py` выбрасывает результат при
    # `operator_saved`). Замер на c2f79462: холст улетел на сервер через два
    # тика автосейва, оператор ничего не сохранял.
    same, was_saved = False, False
    if await storage.file_exists(uid, "graph", "graph_canvas.json"):
        try:
            prev = json.loads(await storage.read_text(uid, "graph",
                                                      "graph_canvas.json"))
            same = (canvas_state.graph_projection_sha(prev)
                    == canvas_state.graph_projection_sha(canvas))
            was_saved = canvas_state.read_state(prev)["operator_saved"]
        except (OSError, UnicodeDecodeError, ValueError) as exc:
            logger.warning("canvas/save: прежний холст не прочитан (%s)", exc)
    if not same:
        canvas_state.mark_operator_saved(canvas)
    elif was_saved:
        canvas_state.mark_operator_saved(canvas)   # правки были раньше, несём
    content = json.dumps(canvas, ensure_ascii=False).encode("utf-8")

    file_path, file_size = await storage.save_file(
        uid, "graph", "graph_canvas.json", content
    )

    old_result = await db.execute(
        select(Artifact).where(
            Artifact.diagram_uid == uid,
            Artifact.artifact_type == ArtifactType.GRAPH_CANVAS,
        )
    )
    old_artifact = old_result.scalar_one_or_none()
    if old_artifact:
        await db.delete(old_artifact)
        await db.flush()

    artifact = Artifact(
        diagram_uid=uid,
        artifact_type=ArtifactType.GRAPH_CANVAS,
        file_path=file_path,
        file_size=file_size,
        mime_type="application/json",
    )
    db.add(artifact)

    await db.commit()

    await sheet_pairs.acount_edit(uid, "fxml")  # Ф1-Д.6.6: «Ручная правка» холста
    return {
        "status": "saved",
        "file_size": file_size,
        "uid": str(uid),
    }


@router.post("/{uid}/graph/complete")
async def complete_graph_validation(
    uid: UUID,
    bridge_gap: float | None = None,
    db: AsyncSession = Depends(get_async_db),
):
    """
    Завершить валидацию графа.

    Проверяет наличие GRAPH_VALIDATED артефакта.
    Переводит VALIDATING_GRAPH → VALIDATED_GRAPH.
    Автоматически запускает генерацию FXML.

    bridge_gap (query) — ширина разрыва мостов из настроек клиента;
    None = дефолт конвертера. ⛔ Голый `None` вместо `Query(default=None)`
    намеренно: FastAPI и так читает скаляр из query, а с `Query(...)` прямой
    вызов корутины (все серверные наборы зовут её так) получал бы дефолтом
    объект `Query`, и в Celery уезжал бы он, а не число.
    """
    result = await db.execute(select(Diagram).where(Diagram.uid == uid))
    diagram = result.scalar_one_or_none()

    if not diagram:
        raise HTTPException(status_code=404, detail="Diagram not found")

    if diagram.status not in (
        DiagramStatus.VALIDATING_GRAPH,
        DiagramStatus.BUILT,
        DiagramStatus.VALIDATED_GRAPH,
        DiagramStatus.OCR_COMPLETED,
        DiagramStatus.OCR_BOUND,
        # Повторное подтверждение с уже готовой (или собираемой) схемы: вкладка
        # «Проверка схемы» открывается и после экспорта, и её «Подтвердить»
        # приходит сюда. До этого оно отвечало 400 после часа работы.
        # ⛔ CONTOURS_* сюда НЕ добавлять: подтверждение отсюда уходит прямо
        # в FXML-задачу (`worker/tasks/graph.py`), то есть перепрыгивает
        # распознавание и привязку. Полный набор фазы B — только у
        # `/graph/complete-simple`.
        DiagramStatus.GENERATING_FXML,
        DiagramStatus.COMPLETED,
    ):
        raise HTTPException(
            status_code=400,
            detail=f"Cannot complete graph validation: status is '{diagram.status.value}'",
        )

    # Проверяем наличие GRAPH_VALIDATED.
    # Раньше здесь молча копировался GRAPH_JSON — FXML генерировался из
    # устаревшего графа без ручных правок. Теперь требуем сохранение.
    validated_result = await db.execute(
        select(Artifact).where(
            Artifact.diagram_uid == uid,
            Artifact.artifact_type == ArtifactType.GRAPH_VALIDATED,
        )
    )
    if not validated_result.scalar_one_or_none():
        raise HTTPException(
            status_code=400,
            detail="Граф не сохранён — сначала сохраните правки "
                   "(кнопка «Сохранить»), затем подтвердите.",
        )

    # Ф1-Д.1: снимок «после» — одна точка для всех дверей «Подтвердить».
    await sheet_pairs.arecord_after(uid, "graph", "validation.complete_graph_validation", diagram)

    # Возврат в «Проверку схемы» уже ПОСЛЕ контуров — единственный путь, на
    # котором геометрия меняется после запуска раскладки. Истина сменилась,
    # значит холст невалиден и пересчитывается (§3.2 плана). На прямом пути
    # (BUILT/VALIDATING_GRAPH) раскладку звать рано: контуры ещё впереди, и
    # они снова поменяют segmentation.
    # GENERATING_FXML/COMPLETED здесь обязательны наравне с OCR_*: без них
    # else-ветка ниже молча УВОДИТ статус готовой схемы назад, в
    # `validated_graph`, — оператор подтвердил правку и потерял этап.
    returned_after_contours = diagram.status in (
        DiagramStatus.OCR_BOUND, DiagramStatus.OCR_COMPLETED,
        DiagramStatus.GENERATING_FXML, DiagramStatus.COMPLETED)

    # Обновляем статус
    # Если пришли из OCR_BOUND (после привязки + редактор) → сразу GENERATING_FXML
    # Если из более ранних статусов → VALIDATED_GRAPH (Simple flow → OCR)
    obs.bind(uid=str(uid), phase="validation")
    previous_state = (diagram.status, diagram.error_stage, diagram.error_message)
    if returned_after_contours:
        diagram.status = DiagramStatus.GENERATING_FXML
    else:
        diagram.status = DiagramStatus.VALIDATED_GRAPH
    diagram.error_message = None
    diagram.error_stage = None
    await db.commit()

    if returned_after_contours:
        await dispatch_layout(uid, db)

    # Auto-dispatch FXML generation.
    # Ширина разрыва мостов — регулятор «Ручной правки»: он живёт в настройках
    # клиента, поэтому приходит параметром отсюда. Без этого авто-сборка после
    # «Подтвердить» всегда считала разрывы на дефолте, а настройку оператора
    # применяла только кнопка «Пересобрать чертёж» (`/graph/{uid}/generate-fxml`).
    task_id = await async_safe_dispatch(
        "worker.tasks.graph.task_generate_fxml",
        args=[str(uid)],
        task_kwargs=({"bridge_gap": bridge_gap} if bridge_gap is not None else None),
        headers=dispatch_headers(diagram, uid),
    )
    if task_id is None:
        # Путь «после контуров» — второй тупик пункта: `generating_fxml` не лежит
        # в `_MANUAL_INPROGRESS`, кнопка FXML при нём «в процессе», и клиент
        # (`diagram_workspace.py:2378`) сам красит этот статус после 200.
        # Возврат состояния НЕ отменяет уже поставленную раскладку — она
        # идемпотентна по `source_sha` и на повторе ответит «та же истина».
        await _restore_and_fail(db, diagram, previous_state, "генерации FXML")

    return {
        "status": "validated_graph",
        "message": "Graph validation completed",
        "task_id": task_id,
        "uid": str(uid),
    }
