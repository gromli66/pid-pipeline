"""
Diagrams API - CRUD операции с диаграммами.
"""

import asyncio
import hashlib
import os
import threading
from collections import OrderedDict
from uuid import UUID
from pathlib import Path
from typing import Annotated, Optional
import re

from fastapi import APIRouter, Depends, HTTPException, UploadFile, File, Query, Form, Header
from fastapi.responses import Response
from sqlalchemy import select, func, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import get_async_db
from app.models import Diagram, DiagramStatus, Artifact, ArtifactType, Project
from app.models.stage import ProcessingStage
from app.schemas.diagram import (
    DiagramResponse,
    DiagramListResponse,
    DiagramStatusResponse,
    DiagramUploadResponse,
    ProcessingStageResponse,
    StagesResponse,
    UploadOption,
    UploadOptionsResponse,
)
from app.services.storage import StorageService
from app.services.sheet_locks import sheet_lock
from app.services.sheet_meta import (
    DESIGNATION_TYPES, SHEET_TYPES, SheetMetaError,
    load_stations, resolve_code, resolve_station, stations_file_path,
)
from app.services.project_loader import get_project_loader, ProjectLoader
from app.services.sheet_generation import (
    bump_generation, close_stale_stages, revoke_stale_tasks,
)
from app.config import settings
from app.core import obs
from app.core.errors import InvalidUploadError, PipelineError
from app.core.logging import get_logger

router = APIRouter()

logger = get_logger(__name__)

MAX_FILE_SIZE = 200 * 1024 * 1024  # 200MB


def sanitize_filename(filename: str) -> str:
    """Очистить имя файла от опасных символов (path traversal, спецсимволы)."""
    # Убрать path traversal
    filename = filename.replace("\\", "/").split("/")[-1]
    # Убрать спецсимволы, оставить буквы, цифры, пробелы, -, _, .
    filename = re.sub(r'[^\w\s\-\.]', '', filename)
    # Убрать множественные точки (защита от ..)
    filename = re.sub(r'\.{2,}', '.', filename)
    return filename.strip() or "unnamed"


class _UploadDecodeError(Exception):
    """Файл не разобран: текст — готовое сообщение клиенту, причина — в __cause__."""


def _to_canonical_png(data: bytes, is_pdf: bool, page: int):
    """Байты загрузки → (PNG канонического original/image.png, (ширина, высота)).

    Синхронная и тяжёлая — звать через `asyncio.to_thread`. Общая для
    `upload` и `reupload_original` (п. 54): оба пишут один и тот же
    `original/image.png`.

    PDF → выбранная страница в PNG @300 DPI (модели обучались на 300 DPI
    сканах). Любое изображение нормализуется в PNG, чтобы этап рамки и все
    downstream-этапы работали с одним именем файла (раньше JPG/TIFF
    сохранялись как image.jpg и часть читателей их не находила).
    """
    if is_pdf:
        from app.services.pdf_render import render_pdf_page_to_png
        try:
            png_bytes, dimensions, _n_pages = render_pdf_page_to_png(
                data,
                page=page,
                dpi=settings.PDF_RENDER_DPI,
                max_side=settings.PDF_MAX_SIDE,
            )
        except ValueError as exc:
            raise _UploadDecodeError(f"PDF render failed: {exc}") from exc
        return png_bytes, dimensions

    import io as _io
    from PIL import Image as _Image
    try:
        im = _Image.open(_io.BytesIO(data))
        dimensions = im.size
        if im.mode not in ("RGB", "L"):
            im = im.convert("RGB")
        buf = _io.BytesIO()
        im.save(buf, format="PNG")
        return buf.getvalue(), dimensions
    except Exception as exc:  # noqa: BLE001 — любой сбой декодера = «не картинка», уходит клиенту 400
        raise _UploadDecodeError(f"Invalid image: {exc}") from exc


#: Бэкап сырого листа, который пишет `/frame/save` (app/api/frame.py).
_RAW_BACKUP_NAME = "image_raw.png"


def _drop_stale_original_files(uid, original_dir: Path, extra: tuple) -> None:
    """Снять файлы прежнего листа из `original/` после перезагрузки (п. 54).

    `image_raw.png` — бэкап сырого ПРЕЖНЕГО листа от очистки рамки: оставь его,
    и `/frame/save` нового листа не сделал бы своего бэкапа (бэкап «уже есть»),
    а откат за рамку вернул бы в `image.png` старый лист поверх нового.
    `extra` — `source.pdf`, когда новый лист не из PDF.
    """
    for name in (_RAW_BACKUP_NAME, *extra):
        path = original_dir / name
        try:
            path.unlink()
        except FileNotFoundError:
            continue
        logger.info("reupload %s: снят устаревший original/%s", uid, name)


def _require_pdf_renderer() -> None:
    """PyMuPDF ставится не везде: без него PDF — 500 с понятным текстом, а не падение API."""
    try:
        from app.services.pdf_render import render_pdf_page_to_png  # noqa: F401
    except ImportError:
        raise HTTPException(
            status_code=500,
            detail="PDF upload requires PyMuPDF on the server (pip install PyMuPDF).",
        )


@router.post("/upload", response_model=DiagramUploadResponse)
async def upload_diagram(
    file: UploadFile = File(...),
    project_code: str = Form(..., description="Код проекта"),
    page: int = Form(1, description="Страница PDF (1-based); игнорируется для изображений"),
    # Annotated + `= None`: при прямом вызове функции (тесты, старые
    # вызывающие без этих полей) значение — None, а не объект `Form`.
    station: Annotated[Optional[str], Form(
        description="Станция из списка сервера (`/upload-options`); "
                    "нет поля / пусто — «станция неизвестна» (NULL)")] = None,
    sheet_type: Annotated[Optional[str], Form(
        description="Тип листа: scan | raster | vector; нет — NULL")] = None,
    designation_type: Annotated[Optional[str], Form(
        description="Тип обозначений: kks | station_tags | isa; нет — NULL")] = None,
    db: AsyncSession = Depends(get_async_db),
    loader: ProjectLoader = Depends(get_project_loader),
):
    """
    Загрузить новую диаграмму.

    Требует указания project_code. Станция, тип листа и тип обозначений
    (колонки 0014) — необязательны: старый клиент их не шлёт, лист
    грузится со «станция неизвестна». Значение не из списка — 400.
    """
    # Метаданные листа — до любых записей: опечатка не должна оставить лист.
    try:
        station_value = resolve_station(station, load_stations(stations_file_path(settings.STATIONS_FILE, settings.STORAGE_PATH)))
        sheet_type_value = resolve_code(sheet_type, SHEET_TYPES, "тип листа")
        designation_value = resolve_code(
            designation_type, DESIGNATION_TYPES, "тип обозначений")
    except SheetMetaError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    # Проверка проекта
    config = loader.load(project_code)
    if not config:
        raise HTTPException(status_code=400, detail=f"Unknown project: {project_code}")

    # Проверяем/создаём проект в БД
    result = await db.execute(select(Project).where(Project.code == project_code))
    project = result.scalar_one_or_none()

    if not project:
        project = Project(
            code=config.code,
            name=config.name,
            cvat_project_name=config.cvat_project_name,
            config_path=config.config_path,
        )
        db.add(project)
        await db.flush()

    # Проверка типа файла по РАСШИРЕНИЮ (UI-клиент шлёт content_type=image/png
    # для всех файлов, поэтому ориентируемся на имя файла).
    ext = (Path(file.filename).suffix.lower() if file.filename else "")
    ALLOWED_IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".tiff", ".tif"}
    is_pdf = ext == ".pdf"
    if not is_pdf and ext not in ALLOWED_IMAGE_EXTS:
        raise HTTPException(
            status_code=400,
            detail=f"Invalid file type '{ext}'. Allowed: {sorted(ALLOWED_IMAGE_EXTS)} or .pdf",
        )

    # Проверка размера файла (чанками, без загрузки всего в RAM)
    size = 0
    while chunk := await file.read(1024 * 1024):  # 1MB чанки
        size += len(chunk)
        if size > MAX_FILE_SIZE:
            raise HTTPException(
                status_code=413,
                detail=f"File too large. Maximum: {MAX_FILE_SIZE // (1024 * 1024)}MB"
            )
    await file.seek(0)  # Сбрасываем позицию для дальнейшего чтения

    # Следующий номер (advisory lock per-project предотвращает race condition)
    lock_key = hash(project_code) % (2**31)
    await db.execute(text(f"SELECT pg_advisory_xact_lock({lock_key})"))

    # Проверка дубликата по имени файла в проекте
    sanitized_name = sanitize_filename(file.filename or "unnamed")
    dup_result = await db.execute(
        select(Diagram).where(
            Diagram.project_code == project_code,
            Diagram.original_filename == sanitized_name,
            Diagram.is_deleted == False,  # noqa: E712
        )
    )
    existing = dup_result.scalars().first()
    if existing:
        raise HTTPException(
            status_code=409,
            detail=f"Диаграмма с именем '{sanitized_name}' уже существует в проекте (#{existing.number})",
        )

    result = await db.execute(
        select(func.max(Diagram.number)).where(Diagram.project_code == project_code)
    )
    max_number = result.scalar() or 0

    # Создаём диаграмму
    diagram = Diagram(
        number=max_number + 1,
        project_code=project_code,
        original_filename=sanitized_name,
        status=DiagramStatus.UPLOADED,
        station=station_value,
        sheet_type=sheet_type_value,
        designation_type=designation_value,
    )
    db.add(diagram)
    await db.flush()

    obs.bind(uid=str(diagram.uid), phase="upload")
    logger.info(
        "Starting upload for %s (project=%s, pdf=%s, filename=%s)",
        diagram.uid, project_code, is_pdf, sanitized_name,
    )

    # Сохраняем файл. PDF → рендерим выбранную страницу в PNG @300 DPI
    # (модели обучались на 300 DPI сканах); изображение сохраняем как есть.
    storage = StorageService()
    if is_pdf:
        # Ленивый импорт: отсутствие PyMuPDF не должно ронять весь API на старте —
        # ошибка проявится только при загрузке PDF.
        _require_pdf_renderer()

    try:
        with obs.step("compute", logger):
            raw_bytes = await file.read()
            pdf_bytes = raw_bytes if is_pdf else None
            try:
                # Декод и PNG-кодирование (A0 ~9 с), рендер PDF — вне цикла
                # событий: иначе стоит весь API (п. 41 плана работ).
                png_bytes, dimensions = await asyncio.to_thread(
                    _to_canonical_png, raw_bytes, is_pdf, page,
                )
            except _UploadDecodeError as exc:
                raise InvalidUploadError(
                    str(exc), stage="upload", diagram_uid=str(diagram.uid),
                ) from exc.__cause__

        with obs.step("persist_artifacts", logger):
            if is_pdf:
                # PNG — основное изображение pipeline (downstream читает original/image.png)
                file_path, file_size = await storage.save_file(
                    diagram.uid, "original", "image.png", png_bytes
                )
                # Исходный PDF сохраняем рядом (на случай перерендера в другом DPI)
                await storage.save_file(diagram.uid, "original", "source.pdf", pdf_bytes)
                mime_type = "image/png"
            else:
                file_path, file_size = await storage.save_file(
                    diagram.uid, "original", "image.png", png_bytes
                )
                mime_type = "image/png"

            diagram.image_width = dimensions[0] if dimensions else None
            diagram.image_height = dimensions[1] if dimensions else None

            # Артефакт (для PDF указывает на отрендеренный PNG)
            artifact = Artifact(
                diagram_uid=diagram.uid,
                artifact_type=ArtifactType.ORIGINAL_IMAGE,
                file_path=file_path,
                file_size=file_size,
                mime_type=mime_type,
            )
            db.add(artifact)

            await db.commit()
            await db.refresh(diagram)

    except InvalidUploadError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except PipelineError as exc:
        raise HTTPException(status_code=500, detail=f"Upload processing failed: {exc}") from exc

    return DiagramUploadResponse(
        uid=diagram.uid,
        number=diagram.number,
        project_code=diagram.project_code,
        status=diagram.status,
        filename=diagram.original_filename,
        station=diagram.station,
        sheet_type=diagram.sheet_type,
        designation_type=diagram.designation_type,
    )


@router.get("/upload-options", response_model=UploadOptionsResponse)
async def upload_options():
    """Что выбрать при загрузке: станции (файл `STATIONS_FILE`), типы листа и обозначений.

    Объявлен до `/{uid}`: иначе путь ушёл бы в разбор uid и вернул 422.
    """
    return UploadOptionsResponse(
        stations=load_stations(stations_file_path(settings.STATIONS_FILE, settings.STORAGE_PATH)),
        sheet_types=[UploadOption(code=c, name=n) for c, n in SHEET_TYPES.items()],
        designation_types=[UploadOption(code=c, name=n)
                           for c, n in DESIGNATION_TYPES.items()],
    )


@router.get("/", response_model=DiagramListResponse)
async def list_diagrams(
    skip: int = Query(0, ge=0),
    limit: int = Query(50, ge=1, le=100),
    project_code: Optional[str] = Query(None, description="Фильтр по проекту"),
    status: Optional[DiagramStatus] = None,
    db: AsyncSession = Depends(get_async_db),
):
    """Получить список диаграмм."""
    query = select(Diagram).where(
        Diagram.is_deleted == False  # noqa: E712
    ).order_by(Diagram.number.desc())

    if project_code:
        query = query.where(Diagram.project_code == project_code)
    if status:
        query = query.where(Diagram.status == status)

    count_query = select(func.count()).select_from(query.subquery())
    total = (await db.execute(count_query)).scalar()

    query = query.offset(skip).limit(limit)
    result = await db.execute(query)
    diagrams = result.scalars().all()

    return DiagramListResponse(
        items=[DiagramResponse.model_validate(d) for d in diagrams],
        total=total,
        skip=skip,
        limit=limit,
    )


@router.get("/{uid}", response_model=DiagramResponse)
async def get_diagram(uid: UUID, db: AsyncSession = Depends(get_async_db)):
    """Получить диаграмму по UID."""
    result = await db.execute(select(Diagram).where(Diagram.uid == uid))
    diagram = result.scalar_one_or_none()

    if not diagram:
        raise HTTPException(status_code=404, detail="Diagram not found")

    return DiagramResponse.model_validate(diagram)


@router.get("/{uid}/status", response_model=DiagramStatusResponse)
async def get_diagram_status(uid: UUID, db: AsyncSession = Depends(get_async_db)):
    """Статус диаграммы для polling."""
    result = await db.execute(
        select(
            Diagram.status,
            Diagram.error_message,
            Diagram.error_stage,
            Diagram.cvat_task_id,
            Diagram.cvat_job_id,
            Diagram.detection_count,
            Diagram.updated_at,
        ).where(Diagram.uid == uid)
    )
    row = result.one_or_none()

    if not row:
        raise HTTPException(status_code=404, detail="Diagram not found")

    return DiagramStatusResponse(
        status=row.status,
        error_message=row.error_message,
        error_stage=row.error_stage,
        cvat_task_id=row.cvat_task_id,
        cvat_job_id=row.cvat_job_id,
        detection_count=row.detection_count,
        updated_at=row.updated_at,
    )


@router.get("/{uid}/stages", response_model=StagesResponse)
async def get_diagram_stages(uid: UUID, db: AsyncSession = Depends(get_async_db)):
    """Пер-этапные данные обработки диаграммы (для UI)."""
    result = await db.execute(
        select(ProcessingStage)
        .where(ProcessingStage.diagram_uid == uid)
        .order_by(ProcessingStage.id)
    )
    stages = result.scalars().all()

    return StagesResponse(
        stages=[
            ProcessingStageResponse(
                id=stage.id,
                stage_type=stage.stage_type.value,
                status=stage.status.value,
                attempt=stage.attempt,
                celery_task_id=stage.celery_task_id,
                error_message=stage.error_message,
                error_traceback=stage.error_traceback,
                error_code=stage.error_code,
                failed_step=stage.failed_step,
                current_step=stage.current_step,
                started_at=stage.started_at,
                completed_at=stage.completed_at,
                duration_seconds=stage.duration_seconds,
            )
            for stage in stages
        ]
    )


# ---------------------------------------------------------------------------
# ETag скачивания (п. 50 плана работ)
# ---------------------------------------------------------------------------
# ETag — sha256 СОДЕРЖИМОГО, а не mtime/размер: «те же байты → тот же тег»
# держится при любом пути записи. Откат за рамку возвращает в image.png бэкап
# с его прежним mtime (`os.replace`), `/frame/save` пишет файл на месте — тег по
# stat в этих местах полагался бы на зернистость часов ФС. Хэш считается в
# потоке и запоминается по stat-ключу (inode, размер, mtime_ns, ctime_ns):
# повторный запрос неизменного файла его не перечитывает.

_ETAG_CACHE: "OrderedDict[tuple, str]" = OrderedDict()
_ETAG_CACHE_MAX = 512
_ETAG_LOCK = threading.Lock()
_ETAG_CHUNK = 1 << 20


def _etag_stat_key(path: Path) -> tuple:
    st = os.stat(path)
    return (str(path), st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)


def _file_etag(path: Path) -> Optional[str]:
    """Сильный ETag файла по содержимому. None — файл меняли во время чтения.

    Синхронная (полное чтение файла при промахе) — звать через `asyncio.to_thread`.
    """
    key = _etag_stat_key(path)
    with _ETAG_LOCK:
        cached = _ETAG_CACHE.get(key)
        if cached is not None:
            _ETAG_CACHE.move_to_end(key)
            return cached
    digest = hashlib.sha256()
    with open(path, "rb") as f:
        while chunk := f.read(_ETAG_CHUNK):
            digest.update(chunk)
    if _etag_stat_key(path) != key:
        # Писали поверх, пока читали (`save_file` пишет на месте): тег был бы
        # от смеси байтов. Без тега клиент просто не закэширует ответ.
        logger.info("etag %s: файл менялся во время чтения — ответ без ETag", path)
        return None
    etag = f'"{digest.hexdigest()}"'
    with _ETAG_LOCK:
        _ETAG_CACHE[key] = etag
        _ETAG_CACHE.move_to_end(key)
        while len(_ETAG_CACHE) > _ETAG_CACHE_MAX:
            _ETAG_CACHE.popitem(last=False)
    return etag


def _etag_matches(if_none_match: Optional[str], etag: str) -> bool:
    """If-None-Match по RFC 9110 §13.1.2: слабое сравнение, список, «*»."""
    if not if_none_match:
        return False
    if if_none_match.strip() == "*":
        return True
    for candidate in if_none_match.split(","):
        candidate = candidate.strip()
        if candidate.startswith("W/"):
            candidate = candidate[2:]
        if candidate == etag:
            return True
    return False


@router.get("/{uid}/download/{artifact_type}")
async def download_artifact(
    uid: UUID,
    artifact_type: str,
    db: AsyncSession = Depends(get_async_db),
    if_none_match: Optional[str] = Header(None, alias="If-None-Match"),
):
    """
    Скачать артефакт диаграммы.

    artifact_type: original_image, yolo_predicted, yolo_validated, coco_validated,
                   node_mask, pipe_mask, skeleton, skeleton_mask,
                   junction_mask, bridge_mask
    """
    from fastapi.responses import FileResponse
    from app.config import settings

    # Проверяем диаграмму
    result = await db.execute(select(Diagram).where(Diagram.uid == uid))
    diagram = result.scalar_one_or_none()
    if not diagram:
        raise HTTPException(status_code=404, detail="Diagram not found")

    # Валидация типа артефакта
    try:
        art_type = ArtifactType(artifact_type)
    except ValueError:
        valid_types = [t.value for t in ArtifactType]
        raise HTTPException(
            status_code=400,
            detail=f"Invalid artifact type. Valid: {valid_types}"
        )

    # Ищем артефакт
    result = await db.execute(
        select(Artifact).where(
            Artifact.diagram_uid == uid,
            Artifact.artifact_type == art_type,
        )
    )
    artifact = result.scalar_one_or_none()
    if not artifact:
        raise HTTPException(
            status_code=404,
            detail=f"Artifact '{artifact_type}' not found for diagram {uid}"
        )

    # Собираем полный путь
    storage_path = Path(settings.STORAGE_PATH)
    file_path = storage_path / artifact.file_path
    if not file_path.exists():
        raise HTTPException(status_code=404, detail="File not found on disk")

    # ETag по содержимому (п. 50): клиент держит оригинал в сессионном кэше и
    # переспрашивает с If-None-Match — неизменный лист не едет по сети заново.
    if not isinstance(if_none_match, str):
        if_none_match = None        # прямой вызов функции, не через FastAPI
    try:
        etag = await asyncio.to_thread(_file_etag, file_path)
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail="File not found on disk")
    except OSError as exc:
        # Без тега отвечаем как до п. 50 — полным файлом.
        logger.warning("download %s/%s: ETag не посчитан (%s: %s) — отдаём без него",
                       uid, artifact_type, type(exc).__name__, exc)
        etag = None

    if etag is not None and _etag_matches(if_none_match, etag):
        return Response(status_code=304, headers={"ETag": etag})

    # Имя файла для скачивания
    suffix = file_path.suffix
    download_name = f"{diagram.original_filename}_{artifact_type}{suffix}"

    return FileResponse(
        path=file_path,
        filename=download_name,
        media_type="application/octet-stream",
        headers={"ETag": etag} if etag is not None else None,
    )


@router.delete("/{uid}")
async def delete_diagram(uid: UUID, db: AsyncSession = Depends(get_async_db)):
    """Удалить диаграмму."""
    result = await db.execute(select(Diagram).where(Diagram.uid == uid))
    diagram = result.scalar_one_or_none()

    if not diagram:
        raise HTTPException(status_code=404, detail="Diagram not found")

    storage = StorageService()
    await storage.delete_diagram_folder(uid)

    diagram.is_deleted = True
    await db.commit()

    return {"status": "deleted", "uid": str(uid)}


@router.post("/{uid}/retry")
async def retry_operation(
        uid: UUID,
        db: AsyncSession = Depends(get_async_db),
):
    """
    Повторить операцию после ошибки.
    Сбрасывает статус на предыдущий шаг в зависимости от error_stage.
    """
    result = await db.execute(select(Diagram).where(Diagram.uid == uid))
    diagram = result.scalar_one_or_none()

    if not diagram:
        raise HTTPException(status_code=404, detail="Diagram not found")

    if diagram.status != DiagramStatus.ERROR:
        raise HTTPException(
            status_code=400,
            detail=f"Cannot retry: status is '{diagram.status.value}', expected 'error'"
        )

    # Маппинг error_stage → предыдущий статус для retry.
    # Этой картой оператор выходит из тупика «ноль кнопок из 13»: клиент не
    # гадает, куда откатывать, а спрашивает сервер (страховка
    # `ui/widgets/diagram_workspace.py: _on_error_retry`). Значения, которых
    # здесь нет, уходят в дефолт `UPLOADED` — то есть в САМОЕ НАЧАЛО
    # конвейера, где у оператора остаётся одна кнопка «Очистка рамки», хотя
    # артефакты лежат нетронутыми. Поэтому карта обязана покрывать всё, что
    # пишется в `error_stage`; перебор держит `tests/test_retry_target_table.py`.
    stage_to_status = {
        # Phase 1: Detection
        "detecting": DiagramStatus.FRAME_CLEANED,
        "creating_cvat_task": DiagramStatus.DETECTED,
        "fetching_annotations": DiagramStatus.VALIDATING_BBOX,
        # Phase 2: Segmentation + skeleton #1
        # Направление — первое звено цепочки `POST /segment`, вход которой
        # ровно `validated_bbox`; оттуда та же кнопка «Выделение труб»
        # перезапускает цепочку С НАПРАВЛЕНИЯ (`app/api/segmentation.py:109`).
        "direction_classification": DiagramStatus.VALIDATED_BBOX,
        "segmenting": DiagramStatus.VALIDATED_BBOX,
        "skeletonizing": DiagramStatus.SEGMENTING,
        # Phase 3: Mask Validation
        "validating_masks": DiagramStatus.SKELETONIZED,
        # Phase 4: Final skeleton + junction detection
        "skeletonizing_simple": DiagramStatus.VALIDATED_MASKS,
        "skeletonizing_final": DiagramStatus.VALIDATED_MASKS,
        "detecting_junctions": DiagramStatus.SKELETONIZED_FINAL,
        # Phase 7: Graph
        "building_graph": DiagramStatus.VALIDATED_JUNCTIONS,
        # Phase 8: контуры, OCR и FXML. Цели — те же, что у отката по кнопке
        # в клиенте (`_ROLLBACK_TARGET`, «статус ПЕРЕД этим этапом»).
        # ⚠ У OCR своей кнопки в `validated_graph` нет — она появляется только
        # с `ocr_completed`, а это была бы неправда. Дверь там ДРУГАЯ, и она
        # снята исполнением (§107): OCR переотправляет `POST /graph/
        # complete-simple` (кнопка «Проверка схемы», `val_graph`) — его гейт
        # `validated_graph` пускает и перехода «ушли вперёд» у него нет.
        # Прежняя редакция этого комментария называла дверью подтверждение
        # перекрёстков: его гейт `validated_graph` НЕ пускает вовсе — 400
        # (`app/api/validation.py: complete_junction_validation`).
        "contour_extraction": DiagramStatus.VALIDATED_GRAPH,
        "ocr": DiagramStatus.VALIDATED_GRAPH,
        "generating_fxml": DiagramStatus.OCR_BOUND,
    }

    # ⚠ Дефолт оставлен как есть: `None` и незнакомое значение по-прежнему
    # уводят в начало. Честная починка требует считать точку отката из
    # `ProcessingStage`, то есть серверного реестра «стадия → статус»,
    # которого в `app/` нет вовсе (волна 5 дороги).
    new_status = stage_to_status.get(diagram.error_stage, DiagramStatus.UPLOADED)

    diagram.status = new_status
    diagram.error_message = None
    diagram.error_stage = None

    await db.commit()

    return {
        "status": new_status.value,
        "message": f"Status reset to {new_status.value}",
    }


@router.post("/{uid}/reupload-original")
async def reupload_original(
        uid: UUID,
        file: UploadFile = File(...),
        page: int = Form(1, description="Страница PDF (1-based); игнорируется для изображений"),
        db: AsyncSession = Depends(get_async_db),
):
    """Перезагрузить оригинальное изображение.

    Пишет то же, что `upload` (п. 54 плана работ): канонический
    `original/image.png` (PDF — отрендеренная страница, исходник рядом
    `source.pdf`), размеры и строку артефакта ORIGINAL_IMAGE. Раньше файл
    ложился как `image{ext}` без нормализации: JPEG/TIFF/PDF уходили мимо
    `image.png`, и все этапы молча продолжали читать прежний лист.
    """
    result = await db.execute(select(Diagram).where(Diagram.uid == uid))
    diagram = result.scalar_one_or_none()

    if not diagram:
        raise HTTPException(status_code=404, detail="Diagram not found")

    # Проверка типа файла по РАСШИРЕНИЮ (UI-клиент шлёт content_type=image/png
    # для всех файлов, поэтому ориентируемся на имя файла).
    ext = (Path(file.filename).suffix.lower() if file.filename else "")
    ALLOWED_IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".tiff", ".tif"}
    is_pdf = ext == ".pdf"
    if not is_pdf and ext not in ALLOWED_IMAGE_EXTS:
        raise HTTPException(
            status_code=400,
            detail=f"Invalid file type '{ext}'. Allowed: {sorted(ALLOWED_IMAGE_EXTS)} or .pdf",
        )

    # Проверка размера файла (чанками, без загрузки всего в RAM)
    size = 0
    while chunk := await file.read(1024 * 1024):
        size += len(chunk)
        if size > MAX_FILE_SIZE:
            raise HTTPException(
                status_code=413,
                detail=f"File too large. Maximum: {MAX_FILE_SIZE // (1024 * 1024)}MB"
            )
    await file.seek(0)

    if is_pdf:
        _require_pdf_renderer()

    raw_bytes = await file.read()
    try:
        png_bytes, dimensions = await asyncio.to_thread(_to_canonical_png, raw_bytes, is_pdf, page)
    except _UploadDecodeError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc.__cause__

    # Запись листа — под замком (red-team п. 54): две перезагрузки одного листа
    # разом иначе перемешивались — файл от одной, размеры и строка от другой.
    # asyncio.Lock — запросы одного процесса api; FOR UPDATE строки листа —
    # запросы других воркеров uvicorn (ждут здесь до коммита первого).
    # Декодирование выше — вне замка: оно долгое и ничего общего не пишет.
    async with sheet_lock("original", diagram.uid):
        # populate_existing: номер поколения и статус — те, что видны под
        # замком, а не прочитанные до него (иначе откат, закоммиченный пока шло
        # декодирование, и перезагрузка дали бы листу один и тот же номер).
        await db.execute(
            select(Diagram).where(Diagram.uid == diagram.uid).with_for_update()
            .execution_options(populate_existing=True)
        )
        storage = StorageService()
        file_path, file_size = await storage.save_file(diagram.uid, "original", "image.png", png_bytes)
        if is_pdf:
            await storage.save_file(diagram.uid, "original", "source.pdf", raw_bytes)
        # Файлы прежнего листа рядом с новым — как после `upload`, их нет (п. 54).
        await asyncio.to_thread(
            _drop_stale_original_files,
            diagram.uid,
            storage.get_stage_path(diagram.uid, "original"),
            () if is_pdf else ("source.pdf",),
        )

        diagram.image_width = dimensions[0] if dimensions else None
        diagram.image_height = dimensions[1] if dimensions else None

        orig_result = await db.execute(
            select(Artifact).where(
                Artifact.diagram_uid == diagram.uid,
                Artifact.artifact_type == ArtifactType.ORIGINAL_IMAGE,
            )
        )
        orig_art = orig_result.scalar_one_or_none()
        if orig_art:
            orig_art.file_path = file_path
            orig_art.file_size = file_size
            orig_art.mime_type = "image/png"
        else:
            db.add(Artifact(
                diagram_uid=diagram.uid,
                artifact_type=ArtifactType.ORIGINAL_IMAGE,
                file_path=file_path,
                file_size=file_size,
                mime_type="image/png",
            ))

        # Маркер «очистка рамки сохранена» относился к прежнему листу: с ним
        # `/frame/complete` пропустил бы новый лист без очистки, а откат за рамку
        # искал бы бэкап, которого больше нет.
        cleaned_result = await db.execute(
            select(Artifact).where(
                Artifact.diagram_uid == diagram.uid,
                Artifact.artifact_type == ArtifactType.ORIGINAL_CLEANED,
            )
        )
        cleaned_art = cleaned_result.scalar_one_or_none()
        if cleaned_art:
            await db.delete(cleaned_art)
            logger.info("reupload %s: снят маркер очистки рамки прежнего листа", diagram.uid)

        # Сбрасываем статус на UPLOADED
        diagram.status = DiagramStatus.UPLOADED
        diagram.error_message = None
        diagram.error_stage = None
        # Новый лист под тем же uid — новое поколение (В4, как откат): задача,
        # начатая на прежнем image.png, свои записи уже не закоммитит.
        # Под замком строки и в той же транзакции, что и сброс статуса.
        bump_generation(diagram)
        # Новый лист — флаги «проверен полностью» прежнего сняты (RT16-С16).
        from app.services import sheet_pairs
        sheet_pairs.clear_verified_after(diagram, DiagramStatus.UPLOADED)
        # Стадии задач прежнего листа — закрыть тут же, как при откате и
        # сохранении рамки (sw-gen): их `fail_stage` сторож не пропустит,
        # и строка осталась бы RUNNING навсегда.
        stale_tasks = await close_stale_stages(db, diagram.uid, "stopped: original reuploaded")

        await db.commit()
        # Снимки «до/после» прежней картинки — после коммита (пары `pairs/` живут).
        await asyncio.to_thread(sheet_pairs.drop_snapshots, diagram.uid)
    # Отзыв — только после коммита (откат транзакции задачи не отзывает).
    await asyncio.to_thread(revoke_stale_tasks, stale_tasks)

    return {
        "status": "uploaded",
        "message": "Original image reuploaded successfully",
    }
