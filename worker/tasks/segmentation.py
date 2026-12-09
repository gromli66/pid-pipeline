"""
Segmentation Task — U2-Net++ сегментация труб.

Этапы:
1. Генерация node_mask из coco_validated.json
2. U2-Net++ tiled inference → pipe_mask
3. Сохранение артефактов: NODE_MASK, PIPE_MASK
4. Auto-chain → task_skeletonize
"""

import json
import math
import os
import traceback
from pathlib import Path

import cv2
import numpy as np
from PIL import Image, ImageDraw
from celery.exceptions import SoftTimeLimitExceeded

from worker.celery_app import celery_app
from worker.utils.db_helpers import set_diagram_error, check_deleted, upsert_artifact, start_stage, complete_stage, fail_stage, persist_failed_attempt, make_step_reporter
from app.core import obs
from app.core.errors import (
    ArtifactMissingError,
    ConfigError,
    ModelLoadError,
    PipelineError,
)
from app.core.logging import get_logger

logger = get_logger(__name__)


# ---------------------------------------------------------------------------
# Utility: генерация node_mask из COCO JSON
# ---------------------------------------------------------------------------

# Категории, исключаемые из node_mask (эталон: pipe_segmentation.config.defaults)
COCO_PIPE_CATEGORY = "truba"
COCO_ANNOTATION_CATEGORY = "annotation"
# napravlenie — стрелка направления НА трубе: труба проходит сквозь её bbox.
# НЕ должна попадать в node_mask, иначе bbox вырезается из pipe_mask и
# раздувается постобработкой → труба под боксом пропадает. Направление —
# атрибут спец-узла в графе (см. napravlenie_integration_plan #3/#4).
# ВАЖНО: strelka НЕ исключаем — для неё поведение не меняем.
COCO_DIRECTION_CATEGORY = "napravlenie"


def _polygon_to_mask(segmentation, height: int, width: int) -> np.ndarray:
    """Конвертирует полигон(ы) в бинарную маску (PIL — как в pipe module)."""
    mask = Image.new("L", (width, height), 0)
    draw = ImageDraw.Draw(mask)

    if isinstance(segmentation, list):
        for polygon in segmentation:
            if len(polygon) >= 6:  # минимум 3 точки
                coords = [
                    (polygon[i], polygon[i + 1])
                    for i in range(0, len(polygon), 2)
                ]
                draw.polygon(coords, outline=1, fill=1)

    return np.array(mask, dtype=np.uint8)


def _bbox_to_mask(bbox, height: int, width: int) -> np.ndarray:
    """Конвертирует COCO bbox [x,y,w,h] в маску (numpy slicing — как в pipe module)."""
    mask = np.zeros((height, width), dtype=np.uint8)
    x, y, w, h = [int(val) for val in bbox]
    # Exclusive end — ровно w×h пикселей (как в pipe module)
    x2 = min(x + w, width)
    y2 = min(y + h, height)
    x = max(0, x)
    y = max(0, y)
    mask[y:y2, x:x2] = 1
    return mask


def _rle_to_mask(segmentation, height: int, width: int) -> np.ndarray:
    """Конвертирует RLE в бинарную маску."""
    try:
        from pycocotools import mask as mask_utils

        if isinstance(segmentation, dict) and "counts" in segmentation:
            counts = segmentation["counts"]

            # Compressed RLE (строка)
            if isinstance(counts, str):
                return mask_utils.decode(segmentation)

            # Uncompressed RLE (список)
            elif isinstance(counts, list):
                rle_obj = {"counts": counts, "size": [height, width]}
                compressed_rle = mask_utils.frPyObjects(rle_obj, height, width)
                return mask_utils.decode(compressed_rle)

    except Exception:
        logger.warning("rle decode failed, using empty mask", exc_info=True)

    return np.zeros((height, width), dtype=np.uint8)


def _process_annotation(ann: dict, height: int, width: int) -> np.ndarray:
    """
    Обрабатывает одну аннотацию и возвращает маску.

    Поддерживает: polygon, RLE, bbox (с fallback).
    Логика полностью повторяет pipe_segmentation.data.coco_parser.process_annotation.
    """
    mask = np.zeros((height, width), dtype=np.uint8)

    try:
        has_segmentation = "segmentation" in ann and ann["segmentation"]

        if has_segmentation:
            seg = ann["segmentation"]

            # RLE формат
            if isinstance(seg, dict) and "counts" in seg:
                mask = _rle_to_mask(seg, height, width)

            # Polygon формат
            elif isinstance(seg, list):
                if len(seg) == 0:
                    # Пустой список — fallback на bbox
                    if "bbox" in ann:
                        mask = _bbox_to_mask(ann["bbox"], height, width)
                elif isinstance(seg[0], (list, tuple)):
                    mask = _polygon_to_mask(seg, height, width)
                elif isinstance(seg[0], (int, float)):
                    mask = _polygon_to_mask([seg], height, width)

        # Fallback на bbox если маска пустая
        if mask.sum() == 0 and "bbox" in ann:
            mask = _bbox_to_mask(ann["bbox"], height, width)

    except Exception:
        logger.warning("annotation processing failed, falling back to bbox", exc_info=True)
        if "bbox" in ann:
            try:
                mask = _bbox_to_mask(ann["bbox"], height, width)
            except Exception:
                logger.warning("bbox fallback failed for annotation", exc_info=True)

    return mask


# ---------------------------------------------------------------------------
# Быстрый путь node_mask: работа в окне аннотации (п. 40 плана работ)
# ---------------------------------------------------------------------------
# Раньше на КАЖДУЮ аннотацию строилась маска во весь лист и `np.maximum` по
# листу — O(N·H·W), на A0 до 93 с. Теперь пишем только в окно аннотации.
# ⚠ Полигоны рисуются PIL на ОДНОМ полноразмерном черновом холсте в
# АБСОЛЮТНЫХ координатах: PIL не инвариантен к сдвигу при дробных координатах
# (28 из 3 000 полигонов ±1 px), рисовать в кропе со сдвигом нельзя. Из
# холста читается и обнуляется только окно — холст между аннотациями нулевой.
# Результат побайтно равен старому (тест tests/test_node_mask_crop.py).

#: Запас окна вокруг крайних координат: PIL округляет вершины и обводку,
#: поэтому пиксель может лечь на 1 за floor/ceil; 2 — с запасом.
_WINDOW_PAD = 2
#: Дальше этого координаты считаем «битыми» и считаем старым путём (PIL на
#: огромных числах ведёт себя по-своему, переполнения не воспроизводим).
_COORD_LIMIT = 1_000_000


class _ScratchCanvas:
    """Черновой холст PIL во весь лист, создаётся лениво, нулевой между вызовами."""

    def __init__(self, height: int, width: int):
        self.height = height
        self.width = width
        self._img = None
        self._draw = None

    def draw(self):
        if self._img is None:
            self._img = Image.new("L", (self.width, self.height), 0)
            self._draw = ImageDraw.Draw(self._img)
        return self._draw

    def read_and_clear(self, box) -> np.ndarray:
        window = np.array(self._img.crop(box), dtype=np.uint8)
        self._img.paste(0, box)
        return window


def _polygon_coords_window(polygons, height: int, width: int):
    """Окно (x0, y0, x1, y1) под набор полигонов; None — координаты не для быстрого пути."""
    xs_min = ys_min = float("inf")
    xs_max = ys_max = float("-inf")
    for coords in polygons:
        for px, py in coords:
            for v in (px, py):
                if not isinstance(v, (int, float)) or not math.isfinite(v) or abs(v) > _COORD_LIMIT:
                    return None
            xs_min = min(xs_min, px)
            xs_max = max(xs_max, px)
            ys_min = min(ys_min, py)
            ys_max = max(ys_max, py)
    x0 = max(0, math.floor(xs_min) - _WINDOW_PAD)
    y0 = max(0, math.floor(ys_min) - _WINDOW_PAD)
    x1 = min(width, math.ceil(xs_max) + _WINDOW_PAD + 1)
    y1 = min(height, math.ceil(ys_max) + _WINDOW_PAD + 1)
    return x0, y0, x1, y1


def _bbox_into(mask: np.ndarray, bbox) -> None:
    """`np.maximum(mask, _bbox_to_mask(bbox))` без маски во весь лист — та же арифметика срезов."""
    height, width = mask.shape
    x, y, w, h = [int(val) for val in bbox]
    x2 = min(x + w, width)
    y2 = min(y + h, height)
    x = max(0, x)
    y = max(0, y)
    region = mask[y:y2, x:x2]
    np.maximum(region, 1, out=region)


def _bbox_fallback_into(ann: dict, mask: np.ndarray) -> None:
    """Запасной bbox, как в `_process_annotation`: сбой — повтор в except, затем лог."""
    if "bbox" not in ann:
        return
    try:
        _bbox_into(mask, ann["bbox"])
    except Exception:
        logger.warning("annotation processing failed, falling back to bbox", exc_info=True)
        try:
            _bbox_into(mask, ann["bbox"])
        except Exception:
            logger.warning("bbox fallback failed for annotation id=%s", ann.get("id"), exc_info=True)


def _paint_annotation_fast(ann: dict, mask: np.ndarray, canvas: _ScratchCanvas) -> bool:
    """Дорисовать аннотацию в `mask` (0/1) только в её окне.

    Повторяет `_process_annotation` побайтно. False — случай не для быстрого
    пути (RLE, нестандартная сегментация, битые координаты): вызывающий
    считает старым путём во весь лист.
    """
    has_segmentation = "segmentation" in ann and ann["segmentation"]
    if not has_segmentation:
        _bbox_fallback_into(ann, mask)
        return True

    seg = ann["segmentation"]
    if not isinstance(seg, list):
        return False
    if isinstance(seg[0], (list, tuple)):
        polygons_in = seg
    elif isinstance(seg[0], (int, float)):
        polygons_in = [seg]
    else:
        return False

    try:
        polygons = []
        for polygon in polygons_in:
            if len(polygon) >= 6:  # минимум 3 точки
                polygons.append([
                    (polygon[i], polygon[i + 1])
                    for i in range(0, len(polygon), 2)
                ])
    except (TypeError, IndexError, KeyError, ValueError):
        # Битый полигон: старый путь ловит то же исключение и уходит в bbox —
        # пусть он и решает, чтобы совпасть с ним во всех мелочах.
        return False

    if not polygons:
        _bbox_fallback_into(ann, mask)
        return True

    box = _polygon_coords_window(polygons, mask.shape[0], mask.shape[1])
    if box is None:
        return False
    x0, y0, x1, y1 = box
    if x0 >= x1 or y0 >= y1:
        # Полигон целиком вне листа — PIL не нарисует ни пикселя.
        _bbox_fallback_into(ann, mask)
        return True

    draw = canvas.draw()
    try:
        for coords in polygons:
            draw.polygon(coords, outline=1, fill=1)
    except Exception:
        # Холст чистим (рисовать PIL мог только в окне) и отдаём аннотацию
        # старому пути: он поймает то же исключение и уйдёт в bbox с логом.
        logger.warning("fast polygon draw failed for annotation id=%s, recomputing full-frame",
                       ann.get("id"), exc_info=True)
        canvas.read_and_clear(box)
        return False
    window = canvas.read_and_clear(box)

    if window.any():
        region = mask[y0:y1, x0:x1]
        np.maximum(region, window, out=region)
    else:
        _bbox_fallback_into(ann, mask)
    return True


def generate_node_mask(
    coco_json_path: Path,
    image_height: int,
    image_width: int,
) -> np.ndarray:
    """
    Создать бинарную маску узлов из COCO JSON.

    Логика:
    - Исключаются 'truba', 'annotation' и 'napravlenie'
    - Все остальные категории (включая background) → node_mask
    - Поддерживает polygon, RLE, bbox (с fallback)

    napravlenie исключается, чтобы труба под её bbox не вырезалась из pipe_mask
    (направление обрабатывается отдельно как атрибут спец-узла в графе).

    Returns:
        node_mask [H, W] uint8, 0 | 255
    """
    with open(coco_json_path, "r", encoding="utf-8") as f:
        coco = json.load(f)

    categories = {cat["id"]: cat["name"] for cat in coco.get("categories", [])}

    # ID категорий, исключаемых из node_mask: truba, annotation, napravlenie.
    excluded_names = {
        COCO_PIPE_CATEGORY,
        COCO_ANNOTATION_CATEGORY,
        COCO_DIRECTION_CATEGORY,
    }
    excluded_ids = {
        cat_id for cat_id, cat_name in categories.items()
        if cat_name.lower() in excluded_names
    }

    mask = np.zeros((image_height, image_width), dtype=np.uint8)
    canvas = _ScratchCanvas(image_height, image_width)

    for ann in coco.get("annotations", []):
        cat_id = ann.get("category_id")

        if cat_id in excluded_ids:
            # truba → pipe_mask; annotation → текст; napravlenie → труба насквозь
            continue

        # Все остальные категории = узлы оборудования
        if not _paint_annotation_fast(ann, mask, canvas):
            # Редкий путь (RLE, битые координаты) — старый расчёт во весь лист.
            ann_mask = _process_annotation(ann, image_height, image_width)
            mask = np.maximum(mask, ann_mask)

    return mask * 255


# ---------------------------------------------------------------------------
# Celery Task
# ---------------------------------------------------------------------------
@celery_app.task(
    bind=True,
    name="worker.tasks.segmentation.task_segment_pipes",
    max_retries=2,
    default_retry_delay=60,
    time_limit=3600,
    soft_time_limit=3540,
    acks_late=True,
)
def task_segment_pipes(
    self,
    diagram_uid: str,
    project_code: str = "thermohydraulics",
):
    """
    U2-Net++ сегментация труб (tiled inference).

    Args:
        diagram_uid: UUID диаграммы
        project_code: Код проекта для загрузки конфигурации
    """
    from app.db.session import SessionLocal

    db = SessionLocal()
    stage = None

    # Корреляционный контекст фазы: uid/phase/task_id/attempt в каждой строке
    # лога (в т.ч. под-под-шаги engine) через ContextFilter (Волна 0).
    obs.bind(
        uid=str(diagram_uid),
        phase="segmenting",
        task_id=self.request.id,
        attempt=self.request.retries,
    )

    try:
        logger.info("Starting pipe segmentation for %s", diagram_uid)

        # --- lazy imports (avoid circular / heavy at module level) ---
        import torch
        from app.models import Diagram, DiagramStatus, Artifact, ArtifactType
        from app.services.project_loader import get_project_loader

        from pipe_segmentation.model.architecture import create_model, load_checkpoint
        from pipe_segmentation.inference.engine import TiledInference

        # ===== 1. Project config =====
        project_loader = get_project_loader()
        project_config = project_loader.load(project_code)
        if not project_config:
            raise ConfigError(
                f"Project config '{project_code}' not found", stage="segmenting"
            )

        seg_cfg = project_config.segmentation
        logger.info("Project: %s, weights: %s", project_config.name, seg_cfg.weights)

        # ===== 2. Diagram from DB =====
        diagram = db.query(Diagram).filter(Diagram.uid == diagram_uid).first()
        if not diagram:
            raise PipelineError(
                f"Diagram {diagram_uid} not found",
                stage="segmenting", diagram_uid=str(diagram_uid),
            )

        if check_deleted(db, diagram_uid):
            logger.info("Diagram %s is deleted, aborting", diagram_uid)
            return {"status": "deleted", "diagram_uid": diagram_uid}

        # Idempotency
        if diagram.status in (
            DiagramStatus.SKELETONIZING,
            DiagramStatus.SKELETONIZED,
            DiagramStatus.VALIDATING_MASKS,
            DiagramStatus.VALIDATED_MASKS,
        ):
            logger.info("Diagram %s already past segmentation, skipping", diagram_uid)
            return {"status": "already_completed", "diagram_uid": diagram_uid}

        if diagram.status not in (DiagramStatus.SEGMENTING, DiagramStatus.ERROR):
            logger.warning(
                "Diagram %s status is %s, expected SEGMENTING",
                diagram_uid,
                diagram.status.value,
            )
            return {"status": "skipped", "diagram_uid": diagram_uid}

        # ===== Processing Stage tracking =====
        from app.models.stage import StageType
        stage = start_stage(db, diagram_uid, StageType.SEGMENTATION, celery_task_id=self.request.id)
        obs.bind_step_sink(make_step_reporter(stage.id))  # current_step → клиент (Волна B)

        # ===== 3. LOAD_INPUTS: изображение + node_mask из COCO =====
        storage_path = Path(os.getenv("STORAGE_PATH", "./storage/diagrams"))
        diagram_dir = storage_path / str(diagram_uid)
        seg_dir = diagram_dir / "segmentation"

        with obs.step("load_inputs", logger, artifact="image"):
            image_path = diagram_dir / "original" / "image.png"
            if not image_path.exists():
                for ext in (".jpg", ".jpeg", ".tiff", ".tif"):
                    alt = image_path.with_suffix(ext)
                    if alt.exists():
                        image_path = alt
                        break
                else:
                    raise ArtifactMissingError(
                        f"Image not found: {image_path}", stage="segmenting"
                    )

            seg_dir.mkdir(parents=True, exist_ok=True)

            # node_mask из COCO (validated → predicted fallback)
            coco_path = diagram_dir / "detection" / "coco_validated.json"
            if not coco_path.exists():
                coco_path = diagram_dir / "detection" / "coco_predicted.json"
                if coco_path.exists():
                    logger.warning("coco_validated.json not found, using coco_predicted.json")

            image_bgr = cv2.imread(str(image_path))
            if image_bgr is None:
                raise ArtifactMissingError(
                    f"Failed to read image: {image_path}", stage="segmenting"
                )

            h, w = image_bgr.shape[:2]
            image_rgb = cv2.cvtColor(image_bgr, cv2.COLOR_BGR2RGB)
            if not project_config.save_visualizations:
                # BGR нужен только оверлею визуализации — без неё не держать
                # вторую копию листа всю задачу (п. 46)
                del image_bgr

            if coco_path.exists():
                node_mask = generate_node_mask(coco_path, h, w)
                node_pixels = int(np.sum(node_mask > 0))
                logger.info("Node mask generated: %d non-zero pixels", node_pixels)
            else:
                logger.warning("No COCO annotations found, using empty node mask")
                node_mask = np.zeros((h, w), dtype=np.uint8)

            node_mask_path = seg_dir / "node_mask.png"
            from worker.utils import task_files
            task_files.imwrite(node_mask_path, node_mask)

        # ===== 4. LOAD_MODEL: чекпоинт + U2-Net++ + движок tiled inference =====
        with obs.step("load_model", logger):
            from worker.utils.device import resolve_device

            weights_a = Path(seg_cfg.weights)
            if not weights_a.is_absolute():
                weights_a = Path("/app") / weights_a
            if not weights_a.exists():
                raise ModelLoadError(
                    f"Checkpoint not found: {weights_a}", stage="segmenting"
                )

            device = resolve_device()

            model = create_model(
                architecture=seg_cfg.architecture,
                encoder_name=seg_cfg.encoder_name,
                encoder_weights=None,
                in_channels=seg_cfg.in_channels,
                classes=seg_cfg.classes,
                decoder_attention_type=seg_cfg.decoder_attention_type,
                dual_head=seg_cfg.dual_head_a,
                verbose=False,
            )
            load_checkpoint(str(weights_a), model, device=device, verbose=False)

            engine = TiledInference(
                model=model,
                device=device,
                tile_size=seg_cfg.tile_size,
                overlap=seg_cfg.overlap,
                batch_size=seg_cfg.batch_size,
                threshold=seg_cfg.threshold,
                use_tta=seg_cfg.use_tta,
                binarize=seg_cfg.binarize,
                binarize_method=seg_cfg.binarize_method,
                in_channels=seg_cfg.in_channels,
            )

        # ===== Баннер: входы / размеры / модель (DoD §4) =====
        logger.info(
            "segmentation: start image=%s wh=%dx%d model=%s(%s/%s in_ch=%d) "
            "tile=%d overlap=%d tta=%s device=%s",
            image_path.name, w, h,
            weights_a.name, seg_cfg.architecture, seg_cfg.encoder_name,
            seg_cfg.in_channels, seg_cfg.tile_size, seg_cfg.overlap,
            seg_cfg.use_tta, device,
            extra={"event": "banner"},
        )

        # ===== 5. COMPUTE: tiled inference (tiling/inference/stitch внутри engine) =====
        with obs.step("compute", logger, tile=seg_cfg.tile_size, overlap=seg_cfg.overlap):
            result = engine.predict(
                image_rgb, node_mask,
                postprocess=seg_cfg.postprocess,
                postprocess_config=seg_cfg.postprocess_config or None,
            )

        # Освобождение GPU (у TiledInference нет free_memory())
        del engine, model
        if device == "cuda":
            torch.cuda.empty_cache()

        pipe_mask = result["mask"]  # [H, W] uint8 0-255
        logger.info(
            "Segmentation done: %d tiles, %.1fs, coverage %.1f%%",
            result["n_tiles"], result["time_sec"], result.get("coverage_pct", 0),
        )

        # ===== 6. PERSIST_ARTIFACTS: pipe_mask + overlay + запись в БД =====
        with obs.step("persist_artifacts", logger):
            pipe_mask_path = seg_dir / "pipe_mask.png"
            from worker.utils import task_files
            task_files.imwrite(pipe_mask_path, pipe_mask)

            # Overlay визуализация (best-effort — не роняет стадию)
            overlay_path = None
            if project_config.save_visualizations:
                overlay_path = seg_dir / "segmentation_overlay.png"
                try:
                    overlay = image_bgr.copy()
                    # Зелёный полупрозрачный overlay на pipe_mask
                    green = np.zeros_like(overlay)
                    green[:, :, 1] = 255  # зелёный канал
                    mask_bool = pipe_mask > 127
                    alpha = 0.4
                    overlay[mask_bool] = cv2.addWeighted(
                        overlay[mask_bool], 1 - alpha,
                        green[mask_bool], alpha, 0,
                    )
                    # Красный контур node_mask
                    node_bool = node_mask > 127
                    node_contours, _ = cv2.findContours(
                        node_bool.astype(np.uint8), cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE,
                    )
                    cv2.drawContours(overlay, node_contours, -1, (0, 0, 255), 2)
                    task_files.imwrite(overlay_path, overlay)
                    logger.info("Segmentation overlay saved: %s", overlay_path.name)
                except Exception as viz_exc:
                    logger.warning("Failed to create overlay: %s", viz_exc, exc_info=True)
                    overlay_path = None

            # Артефакты в БД
            artifacts_to_save = [
                (ArtifactType.NODE_MASK, node_mask_path),
                (ArtifactType.PIPE_MASK, pipe_mask_path),
            ]
            if overlay_path and overlay_path.exists():
                artifacts_to_save.append((ArtifactType.SEGMENTATION_OVERLAY, overlay_path))

            for art_type, art_path in artifacts_to_save:
                upsert_artifact(db, diagram_uid, art_type, str(art_path), storage_path, "image/png")

        # Ф1-Д.1: снимок «до» — выход автомата как есть + версия кода и sha весов.
        from app.services import sheet_pairs
        sheet_pairs.snapshot_before(diagram_uid, "masks", base_path=storage_path,
                                    weights={"pipe_segmentation": weights_a}, db=db)

        # ===== 7. Обновление статуса =====
        diagram.segmentation_pixels = int(np.sum(pipe_mask > 0))
        diagram.status = DiagramStatus.SKELETONIZING
        diagram.error_message = None
        diagram.error_stage = None
        complete_stage(stage, {
            "n_tiles": result["n_tiles"],
            "time_sec": round(result["time_sec"], 2),
            "coverage_pct": round(result.get("coverage_pct", 0), 2),
        })
        db.commit()

        logger.info("Segmentation complete, dispatching skeletonization")

        # ===== 8. Auto-chain → skeleton =====
        from worker.tasks.skeleton import task_skeletonize

        task_skeletonize.delay(diagram_uid, project_code)

        return {
            "status": "success",
            "diagram_uid": diagram_uid,
            "n_tiles": result["n_tiles"],
            "time_sec": round(result["time_sec"], 2),
            "coverage_pct": round(result.get("coverage_pct", 0), 2),
        }

    except SoftTimeLimitExceeded:
        logger.error("Segmentation timed out (59 min limit)", exc_info=True)
        fail_stage(stage, "Segmentation timed out (59 min limit)", traceback.format_exc())
        set_diagram_error(db, diagram_uid, "Segmentation timed out (59 min limit)", "segmenting")
        raise

    except Exception as exc:
        # exc_info=True + exc= в fail_stage → error_code/failed_step/traceback
        # доезжают до /stages (DoD §4). Под-под-шаг сбоя (tiling/inference/stitch)
        # проставляется obs.step() и всплывает в failed_step.
        logger.error("Segmentation failed: %s", exc, exc_info=True)

        if self.request.retries < self.max_retries:
            persist_failed_attempt(db, stage, str(exc)[:500], traceback.format_exc(), exc=exc)
            logger.warning("Retrying (%d/%d)", self.request.retries + 1, self.max_retries)
            raise self.retry(exc=exc)

        fail_stage(stage, str(exc)[:500], traceback.format_exc(), exc=exc)
        set_diagram_error(db, diagram_uid, str(exc)[:500], "segmenting")
        raise

    finally:
        db.close()
