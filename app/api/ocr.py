"""
OCR API — распознавание текста и привязка к графу.

Endpoints:
  POST /api/ocr/{uid}/start          — ручной запуск/retry OCR
  GET  /api/ocr/{uid}/status         — статус OCR
  GET  /api/ocr/{uid}/result         — скачать ocr_final.json
  POST /api/ocr/{uid}/binding/save   — сохранить привязки
  GET  /api/ocr/{uid}/binding        — скачать привязки
  POST /api/ocr/{uid}/binding/apply  — применить привязки к graph_validated
"""

import asyncio
import json
import logging
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, UploadFile, File, Body
from fastapi.responses import FileResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.build_gate import require_graph_ready
from app.db import get_async_db
from app.models import Diagram, DiagramStatus, Artifact, ArtifactType
from app.services import graph_store
from app.services import sheet_pairs
from app.services.storage import StorageService
from app.services.sheet_generation import dispatch_headers
from app.services.stage_busy import ensure_stage_free, note_dispatched
from modules.graph.core import text_binding

logger = logging.getLogger(__name__)

router = APIRouter()


async def _rerun_blocked_reason(uid: UUID, db: AsyncSession, *,
                                accept_differs: bool = False) -> str | None:
    """Почему повторный OCR на листе запрещён (привязка v3, п. 23), или None.

    Граф — тот же, куда воркер будет сливать текст (`pick_graph_artifact`):
    правленый оператором вперёд сырого. Запрет — только у листа старого
    формата (позиционные `block_N`) с правками оператора: новый прогон
    переставил бы блоки, и привязки уехали бы на чужие подписи.
    `accept_differs` — оператор подтвердил замену текста (`force`).
    """
    inputs = await _rerun_inputs(uid, db)
    if inputs is None:
        return None
    graph, raw_blocks, tab_saved = inputs
    return text_binding.legacy_rerun_blocked(
        graph, raw_blocks=raw_blocks, tab_saved=tab_saved,
        accept_differs=accept_differs)


async def _rerun_forceable(uid: UUID, db: AsyncSession) -> bool:
    """Запрет снимается подтверждением «текст будет заменён» (ревью R2-1)."""
    inputs = await _rerun_inputs(uid, db)
    if inputs is None:
        return False
    graph, raw_blocks, tab_saved = inputs
    return text_binding.legacy_rerun_forceable(
        graph, raw_blocks=raw_blocks, tab_saved=tab_saved)


async def _rerun_inputs(uid: UUID, db: AsyncSession):
    """(граф, сырой OCR, след вкладки) старого листа или None (не старый)."""
    art = None
    for kind in (ArtifactType.GRAPH_VALIDATED, ArtifactType.GRAPH_JSON):
        res = await db.execute(
            select(Artifact).where(
                Artifact.diagram_uid == uid,
                Artifact.artifact_type == kind,
            )
        )
        art = res.scalar_one_or_none()
        if art is not None:
            break
    if art is None:
        return None
    path = StorageService().base_path / art.file_path
    if not path.exists():
        return None
    try:
        graph = json.loads(await asyncio.to_thread(path.read_text, "utf-8"))
    except (OSError, ValueError) as exc:
        # Нечитаемый граф воркер всё равно не перепишет (слияние пропустит
        # его с предупреждением) — запрет тут ничего не защищает.
        logger.warning("[%s] формат привязки не определён: граф %s не "
                       "прочитан: %s", uid, path, exc)
        return None
    if not isinstance(graph, dict):
        return None
    if text_binding.format_of(graph) != "legacy":
        return None
    # Старый лист: правка оператора видна и без привязок — по расхождению с
    # сырым OCR, из которого лист собран (ревью Fable R1). Нет сырого OCR —
    # в пользу оператора решает след сохранения вкладки (OCR_BINDING).
    raw_blocks = None
    res = await db.execute(select(Artifact).where(
        Artifact.diagram_uid == uid,
        Artifact.artifact_type == ArtifactType.OCR_RESULT,
    ))
    ocr_art = res.scalar_one_or_none()
    if ocr_art is not None:
        ocr_path = StorageService().base_path / ocr_art.file_path
        try:
            from app.services.ocr_graph_merge import ocr_target_blocks
            ocr = json.loads(await asyncio.to_thread(ocr_path.read_text,
                                                     "utf-8"))
            if isinstance(ocr, dict):
                raw_blocks = ocr_target_blocks(ocr)
        except (OSError, ValueError) as exc:
            logger.warning("[%s] сырой OCR %s не прочитан, сверка правок "
                           "старого листа — по следу вкладки: %s",
                           uid, ocr_path, exc)
    res = await db.execute(select(Artifact).where(
        Artifact.diagram_uid == uid,
        Artifact.artifact_type == ArtifactType.OCR_BINDING,
    ))
    tab_saved = res.scalar_one_or_none() is not None
    return graph, raw_blocks, tab_saved

# Статусы, при которых у привязки подписей есть что сохранять: граф уже
# проверен, `graph_validated.json` существует. Набор — весь «хвост» конвейера
# начиная с `VALIDATED_GRAPH`, и это НЕ вкусовщина: ровно на этот список
# ссылается клиентский порог кнопки `_binding_reachable`
# (`ui/widgets/diagram_workspace.py`), а сведение обеих сторон поэлементно
# держит `tests/test_phase_b_reentry.py`. Раньше список был уже клиентского
# на пять клеток — кнопка горела, вкладка открывалась, сохранение отвечало 400.
# Статусы, при которых перезапуск распознавания имеет смысл.
#
# ⛔ Список СВЕДЁН ПОЭЛЕМЕНТНО с клиентским множеством «кнопка Распознавание
# зелёная» (`ALL_GREEN` в `tests/ui/test_ocr_restart_asks.py`, снятое чтением
# обеих веток `_apply_status`), и сведение заперто тестом — тем же приёмом,
# которым пункт 3.1в свёл `/binding/save` с `_binding_reachable`. Возврат
# ревизии связки 3+5: из ОДИННАДЦАТИ «зелёных» статусов ТРИ отвечали 400 уже
# ПОСЛЕ вопроса «Перезапустить распознавание?» и ответа «Да» —
# `generating_fxml` и `completed` (блок 3 расширил под них семь списков и не
# тронул восьмой) плюс `building_graph`.
#
# ⚠ `BUILDING_GRAPH` — ЕДИНСТВЕННОЕ намеренное расхождение, и оно в силе:
# эндпоинт первым же делом СНОСИТ `OCR_RESULT` (ниже), а сборка графа текст
# НЕ ждёт и не берёт (в `task_build_graph` OCR нет, п. 23 / П23): текст в граф
# вливает только конец OCR-таска (`worker/tasks/ocr.py`) — в тот граф, что
# лежит на диске в этот момент. Пока граф собирается, графа ещё нет или его
# перепишет сборка (`graph.json` пишет builder мимо `graph_store`), и влитый
# текст пропадёт. Решением Максима 2026-08-25 кнопка на этом статусе
# ПОГАШЕНА (`_light_ocr_button`); этот отказ — страховка прямых путей (API,
# гонка тика) и обязан оставаться ПО-РУССКИМ, а не английской строкой про
# 'validated_junctions'.
_OCR_START_STATUSES = (
    DiagramStatus.VALIDATED_JUNCTIONS,
    DiagramStatus.BUILT,
    DiagramStatus.VALIDATING_GRAPH,
    DiagramStatus.VALIDATED_GRAPH,
    DiagramStatus.EXTRACTING_CONTOURS,
    DiagramStatus.CONTOURS_EXTRACTED,
    DiagramStatus.CONTOURS_VALIDATED,
    DiagramStatus.OCR_COMPLETED,
    DiagramStatus.OCR_BOUND,
    # Свободный вход обещает перезапуск и из готовой схемы (возврат ревизии).
    DiagramStatus.GENERATING_FXML,
    DiagramStatus.COMPLETED,
    DiagramStatus.ERROR,
)

_BINDING_SAVE_STATUSES = (
    DiagramStatus.VALIDATED_GRAPH,
    DiagramStatus.EXTRACTING_CONTOURS,
    DiagramStatus.CONTOURS_EXTRACTED,
    DiagramStatus.CONTOURS_VALIDATED,
    DiagramStatus.OCR_PROCESSING,
    DiagramStatus.OCR_COMPLETED,
    DiagramStatus.OCR_BOUND,
    # Повторный проход фазы B из уже готовой схемы (пункт 3.1в): без этих двух
    # свободный вход во вкладку упирался в 400 на кнопке «Сохранить».
    DiagramStatus.GENERATING_FXML,
    DiagramStatus.COMPLETED,
)


@router.post("/{uid}/start")
async def start_ocr(
    uid: UUID,
    db: AsyncSession = Depends(get_async_db),
    force: bool = False,
):
    """
    Запустить OCR pipeline (ручной запуск или retry).

    Допустимые статусы: VALIDATED_GRAPH, OCR_COMPLETED, ERROR.
    `?force=true` — оператор подтвердил «текст листа будет заменён свежим
    OCR»: снимает запрет старого листа, который лишь расходится с прежним
    OCR (ревью Fable R2-1). Прочие запреты (привязки, правки вкладки) в силе.
    """
    result = await db.execute(select(Diagram).where(Diagram.uid == uid))
    diagram = result.scalar_one_or_none()

    if not diagram:
        raise HTTPException(status_code=404, detail="Diagram not found")

    if diagram.status not in _OCR_START_STATUSES:
        # ⛔ Отказ ПО-РУССКИ: его читает оператор в модалке клиента («Не удалось
        # запустить OCR: …»), а не разработчик в логе. Прежний английский текст
        # прилетал ПОСЛЕ вопроса «Перезапустить распознавание?» и ответа «Да» —
        # то есть после того, как оператор согласился потерять результат.
        raise HTTPException(
            status_code=400,
            detail=(
                f"Распознавание сейчас не запустить: схема в состоянии "
                f"'{diagram.status.value}'. Дождитесь конца сборки графа "
                f"и повторите."
            ),
        )

    # Привязка v3 (п. 23): на листе старого формата с правками оператора
    # повторный прогон запрещён. ДО сноса OCR_RESULT — отказ ничего не ломает.
    blocked = await _rerun_blocked_reason(uid, db, accept_differs=force)
    if blocked:
        raise HTTPException(status_code=409, detail=blocked)
    # OCR этого листа уже идёт — 409 с текстом. ДО сноса OCR_RESULT: иначе
    # отказ стёр бы результат, который бегущая задача вот-вот перепишет.
    await ensure_stage_free(db, uid, "worker.tasks.ocr.task_run_ocr")
    if force:
        logger.info("[%s] повторный OCR с заменой текста старого листа "
                    "(подтверждение оператора)", uid)

    # Удалить существующий OCR результат (retry case),
    # чтобы worker не пропустил из-за idempotency check
    old_result = await db.execute(
        select(Artifact).where(
            Artifact.diagram_uid == uid,
            Artifact.artifact_type == ArtifactType.OCR_RESULT,
        )
    )
    old_artifact = old_result.scalar_one_or_none()
    if old_artifact:
        await db.delete(old_artifact)
        await db.commit()

    # Dispatch task
    task_id = None
    try:
        from worker.celery_app import celery_app

        extra = {"kwargs": {"force_replace": True}} if force else {}
        result = celery_app.send_task(
            "worker.tasks.ocr.task_run_ocr",
            args=[str(uid)],
            queue="ocr",
            headers=dispatch_headers(diagram, uid),
            **extra,
        )
        task_id = result.id
    except Exception as e:
        raise HTTPException(
            status_code=500,
            detail=f"Failed to dispatch OCR task: {e}",
        )

    await note_dispatched(db, uid, "worker.tasks.ocr.task_run_ocr", task_id, generation=getattr(diagram, "generation", None))
    return {
        "status": "dispatched",
        "task_id": task_id,
        "uid": str(uid),
    }


@router.get("/{uid}/status")
async def get_ocr_status(
    uid: UUID,
    db: AsyncSession = Depends(get_async_db),
):
    """Получить статус OCR для диаграммы."""
    result = await db.execute(select(Diagram).where(Diagram.uid == uid))
    diagram = result.scalar_one_or_none()

    if not diagram:
        raise HTTPException(status_code=404, detail="Diagram not found")

    # Проверить наличие OCR артефактов
    ocr_result = await db.execute(
        select(Artifact).where(
            Artifact.diagram_uid == uid,
            Artifact.artifact_type == ArtifactType.OCR_RESULT,
        )
    )
    has_result = ocr_result.scalar_one_or_none() is not None

    binding_result = await db.execute(
        select(Artifact).where(
            Artifact.diagram_uid == uid,
            Artifact.artifact_type == ArtifactType.OCR_BINDING,
        )
    )
    has_binding = binding_result.scalar_one_or_none() is not None

    return {
        "uid": str(uid),
        "status": diagram.status.value,
        "has_ocr_result": has_result,
        "has_binding": has_binding,
        # Причина запрета повторного OCR (None — можно). Клиент гасит по ней
        # кнопку распознавания с пояснением; `POST /start` — страховка.
        "rerun_blocked": await _rerun_blocked_reason(uid, db),
        # Запрет снимается подтверждением «текст листа будет заменён свежим
        # OCR» (`POST /start?force=true`, ревью Fable R2-1).
        "rerun_forceable": await _rerun_forceable(uid, db),
        "error_message": diagram.error_message,
        "error_stage": diagram.error_stage,
    }


@router.get("/{uid}/result")
async def get_ocr_result(
    uid: UUID,
    db: AsyncSession = Depends(get_async_db),
):
    """Скачать OCR результат (ocr_final.json)."""
    result = await db.execute(
        select(Artifact).where(
            Artifact.diagram_uid == uid,
            Artifact.artifact_type == ArtifactType.OCR_RESULT,
        )
    )
    artifact = result.scalar_one_or_none()

    if not artifact:
        raise HTTPException(status_code=404, detail="OCR result not found")

    storage = StorageService()
    file_path = storage.base_path / artifact.file_path

    if not file_path.exists():
        raise HTTPException(status_code=404, detail="OCR result file not found on disk")

    return FileResponse(
        path=str(file_path),
        filename="ocr_result.json",
        media_type="application/json",
    )


@router.put("/{uid}/result")
async def update_ocr_result(
    uid: UUID,
    file: UploadFile = File(...),
    db: AsyncSession = Depends(get_async_db),
):
    """
    Обновить OCR результат (ocr_final.json).

    Используется после слияния блоков в UI.
    """
    result = await db.execute(select(Diagram).where(Diagram.uid == uid))
    diagram = result.scalar_one_or_none()

    if not diagram:
        raise HTTPException(status_code=404, detail="Diagram not found")

    require_graph_ready(diagram)

    storage = StorageService()
    content = await file.read()

    # Validate JSON before saving
    try:
        json.loads(content)
    except (json.JSONDecodeError, UnicodeDecodeError) as e:
        raise HTTPException(status_code=400, detail=f"Invalid JSON: {e}")

    file_path, file_size = await storage.save_file(
        uid, "ocr", "ocr_result.json", content
    )

    # Upsert artifact
    old_result = await db.execute(
        select(Artifact).where(
            Artifact.diagram_uid == uid,
            Artifact.artifact_type == ArtifactType.OCR_RESULT,
        )
    )
    old = old_result.scalar_one_or_none()
    if old:
        old.file_path = file_path
        old.file_size = file_size
    else:
        artifact = Artifact(
            diagram_uid=uid,
            artifact_type=ArtifactType.OCR_RESULT,
            file_path=file_path,
            file_size=file_size,
            mime_type="application/json",
        )
        db.add(artifact)

    await db.commit()
    await sheet_pairs.acount_edit(uid, "binding")  # Ф1-Д.6.6: слияние блоков в UI

    return {"status": "updated", "file_size": file_size, "uid": str(uid)}


@router.post("/{uid}/binding/save")
async def save_ocr_binding(
    uid: UUID,
    file: UploadFile = File(...),
    db: AsyncSession = Depends(get_async_db),
):
    """
    Сохранить привязки OCR → граф.

    Принимает JSON файл с привязками.
    """
    result = await db.execute(select(Diagram).where(Diagram.uid == uid))
    diagram = result.scalar_one_or_none()

    if not diagram:
        raise HTTPException(status_code=404, detail="Diagram not found")

    # Гейт пересборки — перед собственным списком (тот в него ВЛОЖЕН, сторож —
    # `test_graph_rebuild_gate.py`): пускаемое множество не меняется, меняется
    # текст отказа. Сюда приходит первая из ТРЁХ записей вкладки привязки,
    # поэтому без этой строки признак пересборки клиенту не доезжает вовсе.
    require_graph_ready(diagram)

    # Binding требует: 1) граф провалидирован, 2) OCR результат есть
    if diagram.status not in _BINDING_SAVE_STATUSES:
        raise HTTPException(
            status_code=400,
            detail=f"Cannot save binding: status is '{diagram.status.value}', "
            f"expected 'validated_graph' or later",
        )

    # Проверить что OCR результат существует (OCR мог ещё не закончиться)
    ocr_check = await db.execute(
        select(Artifact).where(
            Artifact.diagram_uid == uid,
            Artifact.artifact_type == ArtifactType.OCR_RESULT,
        )
    )
    if not ocr_check.scalar_one_or_none():
        raise HTTPException(
            status_code=400,
            detail="OCR result not available yet, cannot save binding",
        )

    storage = StorageService()
    content = await file.read()
    file_path, file_size = await storage.save_file(
        uid, "ocr_binding", "ocr_binding.json", content
    )

    # Upsert artifact
    old_result = await db.execute(
        select(Artifact).where(
            Artifact.diagram_uid == uid,
            Artifact.artifact_type == ArtifactType.OCR_BINDING,
        )
    )
    old = old_result.scalar_one_or_none()
    if old:
        old.file_path = file_path
        old.file_size = file_size
    else:
        artifact = Artifact(
            diagram_uid=uid,
            artifact_type=ArtifactType.OCR_BINDING,
            file_path=file_path,
            file_size=file_size,
            mime_type="application/json",
        )
        db.add(artifact)

    await db.commit()
    await sheet_pairs.acount_edit(uid, "binding")  # Ф1-Д.6.6

    return {
        "status": "saved",
        "file_size": file_size,
        "uid": str(uid),
    }


@router.get("/{uid}/binding")
async def get_ocr_binding(
    uid: UUID,
    db: AsyncSession = Depends(get_async_db),
):
    """Скачать привязки OCR."""
    result = await db.execute(
        select(Artifact).where(
            Artifact.diagram_uid == uid,
            Artifact.artifact_type == ArtifactType.OCR_BINDING,
        )
    )
    artifact = result.scalar_one_or_none()

    if not artifact:
        raise HTTPException(status_code=404, detail="OCR binding not found")

    storage = StorageService()
    file_path = storage.base_path / artifact.file_path

    if not file_path.exists():
        raise HTTPException(status_code=404, detail="OCR binding file not found on disk")

    return FileResponse(
        path=str(file_path),
        filename="ocr_binding.json",
        media_type="application/json",
    )


@router.post("/{uid}/validation/save")
async def save_ocr_validation(
    uid: UUID,
    file: UploadFile = File(...),
    db: AsyncSession = Depends(get_async_db),
):
    """Сохранить результаты валидации OCR-блоков."""
    result = await db.execute(select(Diagram).where(Diagram.uid == uid))
    diagram = result.scalar_one_or_none()
    if not diagram:
        raise HTTPException(status_code=404, detail="Diagram not found")

    require_graph_ready(diagram)

    storage = StorageService()
    content = await file.read()
    file_path, file_size = await storage.save_file(
        uid, "ocr_validation", "ocr_validation.json", content
    )

    # Upsert artifact
    old_result = await db.execute(
        select(Artifact).where(
            Artifact.diagram_uid == uid,
            Artifact.artifact_type == ArtifactType.OCR_VALIDATION,
        )
    )
    old = old_result.scalar_one_or_none()
    if old:
        old.file_path = file_path
        old.file_size = file_size
    else:
        artifact = Artifact(
            diagram_uid=uid,
            artifact_type=ArtifactType.OCR_VALIDATION,
            file_path=file_path,
            file_size=file_size,
            mime_type="application/json",
        )
        db.add(artifact)

    await db.commit()
    await sheet_pairs.acount_edit(uid, "binding")  # Ф1-Д.6.6: правка текста
    return {"status": "saved", "file_size": file_size, "uid": str(uid)}


@router.get("/{uid}/validation")
async def get_ocr_validation(
    uid: UUID,
    db: AsyncSession = Depends(get_async_db),
):
    """Скачать результаты валидации OCR-блоков."""
    result = await db.execute(
        select(Artifact).where(
            Artifact.diagram_uid == uid,
            Artifact.artifact_type == ArtifactType.OCR_VALIDATION,
        )
    )
    artifact = result.scalar_one_or_none()
    if not artifact:
        raise HTTPException(status_code=404, detail="OCR validation not found")

    storage = StorageService()
    file_path = storage.base_path / artifact.file_path
    if not file_path.exists():
        raise HTTPException(status_code=404, detail="OCR validation file not found on disk")

    return FileResponse(
        path=str(file_path),
        filename="ocr_validation.json",
        media_type="application/json",
    )


@router.post("/{uid}/binding/apply")
async def apply_ocr_binding(
    uid: UUID,
    db: AsyncSession = Depends(get_async_db),
):
    """
    Применить привязки к graph_validated.json.

    Читает ocr_binding.json, обновляет node labels в graph_validated.json.
    """
    # Гейт статуса — ПЕРВЫМ, до всякой работы с файлами: `binding_map[node_id]`
    # ложится на узлы ТОГО поколения, что лежит на диске сейчас, и во время
    # пересборки это KKS не на тот элемент либо тихий `updated: 0` (блок 5).
    # Белый список взят у соседа по вкладке — `/binding/save`: разъедься они,
    # оператор снова получил бы «сохранить можно, применить нельзя».
    result = await db.execute(select(Diagram).where(Diagram.uid == uid))
    diagram = result.scalar_one_or_none()
    if not diagram:
        raise HTTPException(status_code=404, detail="Diagram not found")

    require_graph_ready(diagram, _BINDING_SAVE_STATUSES)

    storage = StorageService()

    # Загрузить binding
    binding_result = await db.execute(
        select(Artifact).where(
            Artifact.diagram_uid == uid,
            Artifact.artifact_type == ArtifactType.OCR_BINDING,
        )
    )
    binding_art = binding_result.scalar_one_or_none()
    if not binding_art:
        raise HTTPException(status_code=404, detail="OCR binding not found")

    # Загрузить graph_validated
    graph_result = await db.execute(
        select(Artifact).where(
            Artifact.diagram_uid == uid,
            Artifact.artifact_type == ArtifactType.GRAPH_VALIDATED,
        )
    )
    graph_art = graph_result.scalar_one_or_none()
    if not graph_art:
        raise HTTPException(status_code=404, detail="Graph validated not found")

    binding_path = storage.base_path / binding_art.file_path
    graph_path = storage.base_path / graph_art.file_path

    if not binding_path.exists() or not graph_path.exists():
        raise HTTPException(status_code=404, detail="Files not found on disk")

    # Применить привязки
    # Битый файл привязки (п. 23): прежде голый 500 без следа, какой лист и
    # какой файл. Теперь 422 с причиной оператору и лог с контекстом.
    try:
        binding_text = await asyncio.to_thread(binding_path.read_text, "utf-8")
        binding_raw = json.loads(binding_text)
    except (OSError, ValueError) as exc:
        logger.error("[%s] binding/apply: файл привязки %s не читается: %s",
                     uid, binding_path, exc,
                     extra={"uid": str(uid), "event": "binding_apply_bad_file"})
        raise HTTPException(
            status_code=422 if isinstance(exc, ValueError) else 500, detail=(
            "Файл привязки подписей на сервере не читается и не применён: "
            f"{exc}. Сохраните привязку заново во вкладке «Привязка подписей»."))
    # Поддержка формата v2 {bindings, edited_blocks} и legacy (list)
    if isinstance(binding_raw, dict) and "bindings" in binding_raw:
        bindings = binding_raw["bindings"]
    elif isinstance(binding_raw, list):
        bindings = binding_raw
    else:
        bindings = []
    if not isinstance(bindings, list) or not all(
            isinstance(b, dict) for b in bindings):
        logger.error("[%s] binding/apply: в %s привязки — не список объектов",
                     uid, binding_path,
                     extra={"uid": str(uid), "event": "binding_apply_bad_file"})
        raise HTTPException(status_code=422, detail=(
            "Файл привязки подписей на сервере повреждён (привязки — не список "
            "объектов) и не применён. Сохраните привязку заново."))
    # Обновить node labels
    binding_map = {}
    for b in bindings:
        node_id = b.get("node_id")
        text = b.get("text", "")
        if node_id and text:
            binding_map[str(node_id)] = text

    # ⛔ Запись — через одну точку `graph_store` (ревизия + файловый замок,
    # починка ревью п. 23): чтение, правка и запись — под одним замком, так
    # что слияние OCR или сохранение вкладки между ними не теряется, а
    # ревизия растёт. Атомарность (черновик с PID + `os.replace`, рабочий и
    # на Windows) — там же.
    counts = {"updated": 0, "base": 0}

    def _apply(graph: dict) -> bool:
        counts["base"] = graph_store.revision_of(graph)
        for node in graph.get("nodes", []):
            nid = str(node.get("id", ""))
            if nid in binding_map:
                node["kks_full"] = binding_map[nid]
                counts["updated"] += 1
        # Ничего не вписано — не пишем и ревизию не тратим: иначе открытые
        # графовые вкладки получили бы пустой 409 (red-team 07.12).
        return counts["updated"] > 0

    try:
        revision = await asyncio.to_thread(
            graph_store.update_graph, graph_path, _apply)
    except graph_store.GraphLockTimeout as exc:
        raise HTTPException(status_code=503, detail=(
            f"Граф сейчас записывает другой процесс, повторите: {exc}"))
    except (OSError, ValueError) as exc:
        # ValueError — битый JSON графа (422: данные листа, не сбой сервера);
        # OSError — диск/права (500, но с причиной, а не голый).
        logger.error("[%s] binding/apply: граф %s не прочитан/не записан: %s",
                     uid, graph_path, exc, exc_info=True,
                     extra={"uid": str(uid), "event": "binding_apply_bad_graph"})
        raise HTTPException(
            status_code=422 if isinstance(exc, ValueError) else 500,
            detail=(f"Граф листа на сервере не прочитан или не записан "
                    f"({exc}); привязки не применены, граф не изменён."))
    updated = counts["updated"]

    # Перевести статус → OCR_BOUND (диаграмма уже прочитана гейтом выше)
    if diagram.status in (
        DiagramStatus.OCR_COMPLETED,
        DiagramStatus.VALIDATED_GRAPH,
        DiagramStatus.CONTOURS_VALIDATED,
    ):
        diagram.status = DiagramStatus.OCR_BOUND
        await db.commit()

    # Ф1-Д.1: снимок «после» — одна точка для всех дверей «Подтвердить».
    await sheet_pairs.arecord_after(uid, "binding", "ocr.apply_ocr_binding", diagram)

    return {
        "status": "applied",
        "updated_nodes": updated,
        "total_bindings": len(binding_map),
        # Ревизия графа после записи и та, поверх которой писали: вкладка,
        # чья ревизия равна `base_revision`, может принять новую без
        # перечитывания — между её сохранением и apply граф никто не трогал.
        "revision": revision,
        "base_revision": counts["base"],
        "uid": str(uid),
    }


@router.post("/{uid}/recognize")
async def recognize_ocr_boxes(
    uid: UUID,
    payload: dict = Body(...),
    db: AsyncSession = Depends(get_async_db),
):
    """П3: распознать переданные вручную боксы через OCR-воркер (батчем).

    Body: {"boxes": [[x0,y0,x1,y1], ...]}.
    Возврат: {"results": [{"bbox":[...], "text": "...", "confidence": ...}]}.
    """
    result = await db.execute(select(Diagram).where(Diagram.uid == uid))
    diagram = result.scalar_one_or_none()
    if not diagram:
        raise HTTPException(status_code=404, detail="Diagram not found")

    require_graph_ready(diagram)

    boxes = payload.get("boxes", []) if isinstance(payload, dict) else []
    if not boxes:
        return {"results": []}

    from worker.celery_app import (
        OCR_MANUAL_BROKER_CALL_S, OCR_MANUAL_EXPIRES_S, OCR_MANUAL_QUEUE,
        OCR_MANUAL_TASK, OCR_MANUAL_TIMEOUT_S, celery_app,
    )

    # П. 21: своя очередь (отдельный сервис worker_ocr_manual, не ждёт
    # автоматический OCR листа) и срок жизни сообщения — пока сервис лежит,
    # запросы не копятся и не выполняются вхолостую после его подъёма.
    # Каждое обращение к Redis ограничено по времени: мёртвый Redis держит вызов
    # celery ~64 с, а ответ API обязан прийти раньше таймаута клиента (200 с).
    loop = asyncio.get_running_loop()
    deadline = loop.time() + OCR_MANUAL_TIMEOUT_S
    try:
        async_result = await asyncio.wait_for(asyncio.to_thread(
            celery_app.send_task,
            OCR_MANUAL_TASK,
            args=[str(uid), boxes],
            queue=OCR_MANUAL_QUEUE,
            expires=OCR_MANUAL_EXPIRES_S,
            headers=dispatch_headers(diagram, uid),
        ), timeout=OCR_MANUAL_BROKER_CALL_S)
    except (*_REDIS_DOWN_ERRORS, RuntimeError) as e:
        if not _redis_down(e):
            raise
        logger.error("[%s] manual OCR dispatch failed, broker/result store down: %r",
                     uid, e, exc_info=True)
        raise HTTPException(status_code=503, detail=(
            "Не удалось поставить ручное распознавание в очередь: брокер задач "
            "недоступен. Повторите позже или сообщите администратору."))

    task_id = async_result.id
    # Два этапа ожидания. Срок жизни сообщения воркер проверяет, только когда
    # берёт его — то есть после конца чужой задачи, — поэтому «не начато к
    # сроку» API решает сам: не STARTED к EXPIRES + 2 с — отказ сразу, а не
    # через 180 с. Начатую — ждём до общего срока: её остановит мягкий лимит.
    # Известный остаток: задача, стартовавшая сразу после чтения PENDING, получит
    # отзыв без terminate, отработает до своего лимита, а оператор увидит «занят».
    items = await _collect_manual_ocr(
        async_result, uid, min(OCR_MANUAL_EXPIRES_S + 2, max(1.0, deadline - loop.time())))
    if items is _TIMED_OUT:
        state = await _manual_ocr_state(async_result, uid)
        if state in ("PENDING", "REVOKED"):
            await _revoke_manual_ocr(async_result, uid)
            logger.warning("[%s] manual OCR task %s not started within %ss (state=%s), "
                           "revoked", uid, task_id, OCR_MANUAL_EXPIRES_S + 2, state)
            raise HTTPException(status_code=504, detail=_not_started_detail())
        # STARTED/готово/состояние не прочитано — дожидаемся общего срока.
        items = await _collect_manual_ocr(
            async_result, uid, max(1.0, deadline - loop.time()))
        if items is _TIMED_OUT:
            detail = await _abandon_manual_ocr(async_result, uid)
            raise HTTPException(status_code=504, detail=detail)
    return {"results": items}


_TIMED_OUT = object()


async def _collect_manual_ocr(async_result, uid, wait_s: float):
    """Ждать результат ручной задачи `wait_s` с. Возврат: список областей или
    `_TIMED_OUT`; остальные исходы — `HTTPException` с понятным текстом.

    `get(propagate=False)`: исключение ЗАДАЧИ возвращается значением, а бросает
    `get` только инфраструктура (таймаут celery, Redis). Так упавшая на воркере
    задача со встроенным `ConnectionError` не выдаётся за падение Redis.
    Внешний предел на 2 с длиннее своего срока celery ловит только зависание в
    переподключении к мёртвому Redis (~64 с).
    """
    from celery.exceptions import (
        SoftTimeLimitExceeded, TaskRevokedError, TimeLimitExceeded,
        TimeoutError as CeleryTimeout,
    )
    from worker.celery_app import OCR_MANUAL_SOFT_LIMIT_S

    task_id = async_result.id
    try:
        value = await asyncio.wait_for(
            asyncio.to_thread(async_result.get, timeout=wait_s, propagate=False),
            timeout=wait_s + 2)
    except CeleryTimeout:
        return _TIMED_OUT
    except (*_REDIS_DOWN_ERRORS, RuntimeError) as e:
        if not _redis_down(e):
            raise
        logger.error("[%s] manual OCR task %s: result store (Redis) down: %r",
                     uid, task_id, e, exc_info=True)
        raise HTTPException(status_code=503, detail=(
            "Ручное распознавание недоступно: хранилище результатов задач (Redis) "
            "не отвечает. Повторите позже или сообщите администратору."))
    if not isinstance(value, BaseException):
        return value
    if isinstance(value, TaskRevokedError):
        # Воркер снял сообщение по `expires` (или по отзыву): задача не начиналась.
        logger.warning("[%s] manual OCR task %s expired before start", uid, task_id)
        raise HTTPException(status_code=504, detail=_not_started_detail())
    if isinstance(value, (SoftTimeLimitExceeded, TimeLimitExceeded)):
        logger.warning("[%s] manual OCR task %s stopped by its time limit: %r",
                       uid, task_id, value)
        raise HTTPException(status_code=504, detail=(
            f"Ручное распознавание идёт дольше {OCR_MANUAL_SOFT_LIMIT_S} с и остановлено: "
            f"выделено слишком много областей. Выделите меньше областей и повторите."))
    # Задача упала на воркере — в лог целиком, оператору понятный текст с типом
    # ошибки, без сырого сообщения.
    logger.error("[%s] manual OCR task %s failed: %r", uid, task_id, value,
                 exc_info=(type(value), value, value.__traceback__))
    raise HTTPException(status_code=500, detail=(
        f"Ручное распознавание завершилось ошибкой ({type(value).__name__}). "
        f"Повторите; если ошибка повторится — сообщите администратору."))


def _redis_errors() -> tuple:
    from kombu.exceptions import OperationalError
    from redis.exceptions import ConnectionError as RedisConnectionError
    from redis.exceptions import TimeoutError as RedisTimeoutError

    # Встроенные ConnectionError (сокет) и TimeoutError (он же asyncio — наш
    # предел обращения к Redis). Исключения задачи сюда не попадают: их `get`
    # возвращает значением (propagate=False), а не бросает.
    return (OperationalError, RedisConnectionError, RedisTimeoutError,
            ConnectionError, TimeoutError)


_REDIS_DOWN_ERRORS = _redis_errors()


def _redis_down(exc: BaseException) -> bool:
    """Брокер или хранилище результатов (Redis) недоступны.

    Celery при мёртвом хранилище результатов после ~64 с повторов бросает
    `RuntimeError("Retry limit exceeded while trying to reconnect to the Celery
    result store backend...")` с ошибкой соединения в `__cause__`; kombu — свой
    `OperationalError`; redis-py — `ConnectionError`/`TimeoutError`. Прочий
    `RuntimeError` — не наш случай.
    """
    if isinstance(exc, _REDIS_DOWN_ERRORS):
        return True
    return (isinstance(exc, RuntimeError) and exc.__cause__ is not None
            and isinstance(exc.__cause__, _REDIS_DOWN_ERRORS))


def _not_started_detail() -> str:
    return ("Ручное распознавание не начато: сервис ручного OCR (worker_ocr_manual) "
            "занят другим запросом или не запущен. Повторите через минуту; если "
            "повторяется — сообщите администратору.")


async def _manual_ocr_state(async_result, uid):
    """Состояние задачи из хранилища результатов, не дольше
    OCR_MANUAL_BROKER_CALL_S; Redis недоступен — None."""
    from worker.celery_app import OCR_MANUAL_BROKER_CALL_S

    try:
        return await asyncio.wait_for(
            asyncio.to_thread(lambda: async_result.state),
            timeout=OCR_MANUAL_BROKER_CALL_S)
    except (*_REDIS_DOWN_ERRORS, RuntimeError) as e:
        if not _redis_down(e):
            raise
        logger.warning("[%s] manual OCR task %s: state unavailable: %r",
                       uid, async_result.id, e)
        return None


async def _revoke_manual_ocr(async_result, uid) -> None:
    """Отзыв БЕЗ terminate, не дольше OCR_MANUAL_BROKER_CALL_S.

    Начатую задачу останавливает её собственный мягкий лимит
    (worker/celery_app.py), а сигнал из API в дочерний процесс billiard оставлял
    бы в нём флаги «завершение под контролем» — его последующая гибель (OOM) не
    логировалась бы. Не начатую воркер снимет при выдаче.
    """
    from worker.celery_app import OCR_MANUAL_BROKER_CALL_S

    try:
        await asyncio.wait_for(asyncio.to_thread(async_result.revoke),
                               timeout=OCR_MANUAL_BROKER_CALL_S)
    except (*_REDIS_DOWN_ERRORS, RuntimeError) as e:
        if not _redis_down(e):
            raise
        # Брокер умер — не начатое сообщение всё равно истечёт по expires.
        logger.warning("[%s] manual OCR task %s: revoke failed: %r",
                       uid, async_result.id, e)


async def _abandon_manual_ocr(async_result, uid) -> str:
    """API перестал ждать начатую задачу (п. 21): отозвать и сказать, почему.

    Причина — по состоянию, прочитанному ДО отзыва: отзыв сам пишет в хранилище
    результатов REVOKED (celery 5.6, `worker/control.py:_revoke`).

    Живая начатая задача сюда не доходит: её мягкий/жёсткий лимит кончается
    раньше общего срока API (неравенство в worker/celery_app.py). Значит,
    STARTED здесь — воркер умер или результат потерян, а не «много областей».
    """
    from worker.celery_app import OCR_MANUAL_TIMEOUT_S

    task_id = async_result.id
    state = await _manual_ocr_state(async_result, uid)
    await _revoke_manual_ocr(async_result, uid)
    if state == "STARTED":
        logger.error("[%s] manual OCR task %s STARTED but no result in %ss: worker "
                     "died or result lost; revoked", uid, task_id, OCR_MANUAL_TIMEOUT_S)
        return ("Сервис ручного OCR перестал отвечать (перезапуск или падение). "
                "Повторите; если повторяется — сообщите администратору.")
    logger.warning("[%s] manual OCR timed out after %ss, task %s state=%s, revoked",
                   uid, OCR_MANUAL_TIMEOUT_S, task_id, state)
    if state in ("PENDING", "REVOKED"):
        return _not_started_detail()
    return (f"Ответ ручного распознавания не получен за {OCR_MANUAL_TIMEOUT_S} с, "
            f"задача отменена. Повторите позже или сообщите администратору.")
