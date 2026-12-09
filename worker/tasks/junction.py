"""
Junction/Bridge Detection — CenterNet heatmap segmentation.

Input:  original image + validated pipe mask + skeleton_final
Output: junction_mask.png, bridge_mask.png, points.json, visualization.png
Status: SKELETONIZED_FINAL → DETECTING_JUNCTIONS → DETECTED_JUNCTIONS
"""

import logging
import os
import traceback
from pathlib import Path

import cv2
import numpy as np
from celery.exceptions import SoftTimeLimitExceeded

from worker.celery_app import celery_app
from worker.utils.db_helpers import set_diagram_error, check_deleted, start_stage, complete_stage, fail_stage, persist_failed_attempt, make_step_reporter
from app.core import obs
from app.core.errors import (
    ArtifactMissingError,
    ConfigError,
    ModelLoadError,
    PipelineError,
)
from app.core.logging import get_logger

logger = get_logger(__name__)


@celery_app.task(
    bind=True,
    name="worker.tasks.junction.task_detect_junctions",
    max_retries=2,
    default_retry_delay=60,
    time_limit=1200,
    soft_time_limit=1140,
    acks_late=True,
)
def task_detect_junctions(
    self,
    diagram_uid: str,
    project_code: str = "thermohydraulics",
):
    """
    Junction/Bridge detection via CenterNet heatmap segmentation.

    Uses 5-channel input: RGB + pipe_mask + skeleton.
    Produces junction_mask.png, bridge_mask.png, points.json, visualization.png.

    Args:
        diagram_uid: UUID диаграммы
        project_code: Код проекта для загрузки конфигурации
    """
    from app.db.session import SessionLocal

    db = SessionLocal()
    stage = None

    # Корреляционный контекст фазы (Волна 3): uid/phase/task_id/attempt → в каждую
    # строку лога через ContextFilter (Волна 0).
    obs.bind(
        uid=str(diagram_uid),
        phase="detecting_junctions",
        task_id=self.request.id,
        attempt=self.request.retries,
    )

    try:
        logger.info("Starting junction detection for %s", diagram_uid)

        import torch
        from app.models import Diagram, DiagramStatus, Artifact, ArtifactType
        from app.services.project_loader import get_project_loader

        from junction_segmentation.config import Config as JunctConfig
        from junction_segmentation.model import JunctionSegModel
        from junction_segmentation.inference import (
            run_inference,
            create_binary_mask,
            create_visualization,
            skeletonize_mask,
        )

        # ===== 1. Project config =====
        project_loader = get_project_loader()
        project_config = project_loader.load(project_code)
        if not project_config:
            raise ConfigError(
                f"Project config '{project_code}' not found",
                stage="detecting_junctions",
            )

        jcfg = project_config.junction_seg

        # ===== 2. Diagram from DB =====
        diagram = db.query(Diagram).filter(Diagram.uid == diagram_uid).first()
        if not diagram:
            raise PipelineError(
                f"Diagram {diagram_uid} not found",
                stage="detecting_junctions", diagram_uid=str(diagram_uid),
            )

        if check_deleted(db, diagram_uid):
            logger.info("Diagram %s is deleted, aborting", diagram_uid)
            return {"status": "deleted", "diagram_uid": diagram_uid}

        # Idempotency
        if diagram.status == DiagramStatus.DETECTED_JUNCTIONS:
            logger.info("Diagram %s already detected junctions, skipping", diagram_uid)
            return {"status": "already_completed", "diagram_uid": diagram_uid}

        if diagram.status not in (
            DiagramStatus.SKELETONIZED_FINAL,
            DiagramStatus.DETECTING_JUNCTIONS,
            DiagramStatus.ERROR,
        ):
            logger.warning(
                "Diagram %s status is %s, expected SKELETONIZED_FINAL or DETECTING_JUNCTIONS",
                diagram_uid,
                diagram.status.value,
            )
            return {"status": "skipped", "diagram_uid": diagram_uid}

        # ===== Processing Stage tracking =====
        from app.models.stage import StageType
        stage = start_stage(db, diagram_uid, StageType.JUNCTION_CLASSIFICATION, celery_task_id=self.request.id)
        obs.bind_step_sink(make_step_reporter(stage.id))  # current_step → клиент (Волна B)

        diagram.status = DiagramStatus.DETECTING_JUNCTIONS
        db.commit()

        # ===== 3. Paths =====
        storage_path = Path(os.getenv("STORAGE_PATH", "./storage/diagrams"))
        diagram_dir = storage_path / str(diagram_uid)

        with obs.step("load_inputs", logger):
            image_path = diagram_dir / "original" / "image.png"
            if not image_path.exists():
                for ext in (".jpg", ".jpeg", ".tiff", ".tif"):
                    alt = image_path.with_suffix(ext)
                    if alt.exists():
                        image_path = alt
                        break
                else:
                    raise ArtifactMissingError(f"Image not found: {image_path}", stage="detecting_junctions")

            # Prefer refined > validated > original pipe mask
            pipe_mask_path = diagram_dir / "segmentation" / "pipe_mask_refined.png"
            if not pipe_mask_path.exists():
                pipe_mask_path = diagram_dir / "segmentation" / "pipe_mask_validated.png"
            if not pipe_mask_path.exists():
                pipe_mask_path = diagram_dir / "segmentation" / "pipe_mask.png"
            if not pipe_mask_path.exists():
                raise ArtifactMissingError(f"Pipe mask not found in {diagram_dir / 'segmentation'}", stage="detecting_junctions")

            skeleton_path = diagram_dir / "skeleton" / "skeleton_final.png"
            if not skeleton_path.exists():
                raise ArtifactMissingError(f"skeleton_final.png not found: {skeleton_path}", stage="detecting_junctions")

            junction_dir = diagram_dir / "junction"
            junction_dir.mkdir(parents=True, exist_ok=True)

            # ===== 4. Load inputs =====
            img_bgr = cv2.imread(str(image_path))
            if img_bgr is None:
                raise ArtifactMissingError(f"Cannot read image: {image_path}", stage="detecting_junctions")
            img_rgb = cv2.cvtColor(img_bgr, cv2.COLOR_BGR2RGB)
            del img_bgr  # дальше только RGB (и визуализация из него) — п. 46
            h, w = img_rgb.shape[:2]

            pipe_mask = cv2.imread(str(pipe_mask_path), cv2.IMREAD_GRAYSCALE)
            if pipe_mask is None:
                raise ArtifactMissingError(f"Cannot read pipe mask: {pipe_mask_path}", stage="detecting_junctions")

            skeleton = cv2.imread(str(skeleton_path), cv2.IMREAD_GRAYSCALE)
            if skeleton is None:
                raise ArtifactMissingError(f"Cannot read skeleton: {skeleton_path}", stage="detecting_junctions")

        # ===== 5. Load model =====
        with obs.step("load_model", logger):
            from worker.utils.device import resolve_device
            device = torch.device(resolve_device())
            weights = Path(jcfg.weights)
            if not weights.is_absolute():
                weights = Path("/app") / weights
            if not weights.exists():
                raise ModelLoadError(f"Junction seg weights not found: {weights}")

            logger.info("Loading junction segmentation model on %s ...", device)

            ckpt = torch.load(str(weights), map_location="cpu", weights_only=True)
            cfg = JunctConfig()
            for k, v in ckpt.get("config", {}).items():
                if hasattr(cfg, k):
                    setattr(cfg, k, v)

            model = JunctionSegModel(cfg).to(device)
            model.load_state_dict(ckpt["model_state_dict"])
            model.eval()

        logger.info(
            "Model loaded (epoch %d), running tiled inference (tile=%d, overlap=%d) ...",
            ckpt.get("epoch", -1),
            jcfg.tile_size,
            jcfg.overlap,
        )

        # ===== 6. Run inference =====
        with obs.step("compute", logger):
            result = run_inference(
                model, img_rgb, pipe_mask, skeleton, device,
                tile_size=jcfg.tile_size,
                overlap=jcfg.overlap,
                batch_size=jcfg.batch_size,
                junction_threshold=jcfg.junction_threshold,
                bridge_threshold=jcfg.bridge_threshold,
                nms_kernel=jcfg.nms_kernel,
                use_amp=True,
                nms_radius=jcfg.nms_radius,
            )
        # Тепловые карты [2, H, W] float32 задаче не нужны — не держать до конца (п. 46)
        result.pop("heatmaps", None)

        junctions = result["junction_points"]
        bridges = result["bridge_points"]
        logger.info(
            "Found %d junctions, %d bridges in %.1fs (%d tiles)",
            len(junctions), len(bridges), result["time_sec"], result["n_tiles"],
        )

        # ===== 7. Save outputs =====
        with obs.step("postprocess", logger):
            j_mask = create_binary_mask(h, w, junctions, jcfg.square_size)
            b_mask = create_binary_mask(h, w, bridges, jcfg.square_size)
            from worker.utils import task_files
            task_files.imwrite(junction_dir / "junction_mask.png", j_mask)
            task_files.imwrite(junction_dir / "bridge_mask.png", b_mask)

            points_doc = {
                "junctions": junctions,
                "bridges": bridges,
                "junction_threshold": jcfg.junction_threshold,
                "bridge_threshold": jcfg.bridge_threshold,
                "n_tiles": result["n_tiles"],
                "time_sec": round(result["time_sec"], 2),
            }
            # П. 11: ключ пишется только при включённом NMS — выкл = прежний файл бит в бит.
            from modules.junction_segmentation.nms import normalize_radius
            _nms_r = normalize_radius(jcfg.nms_radius)
            if _nms_r > 0:
                points_doc["nms_radius"] = _nms_r
            task_files.write_json(junction_dir / "points.json", points_doc,
                                  indent=2)

        if project_config.save_visualizations:
            vis = create_visualization(img_rgb, skeleton, junctions, bridges, jcfg.square_size)
            from worker.utils import task_files
            task_files.imwrite_optional(
                junction_dir / "visualization.png",
                cv2.cvtColor(vis, cv2.COLOR_RGB2BGR),
            )

        # Free GPU memory
        del model
        if device.type == "cuda":
            torch.cuda.empty_cache()

        # ===== 8. Артефакты в БД =====
        with obs.step("persist_artifacts", logger):
            # Remove old artifacts if re-running.
            # JUNCTION_POINTS обязателен в этом кортеже: повторный прогон иначе
            # создаст дубль, а download делает scalar_one_or_none → 500.
            for art_type in (ArtifactType.JUNCTION_MASK, ArtifactType.BRIDGE_MASK,
                             ArtifactType.JUNCTION_POINTS):
                old = (
                    db.query(Artifact)
                    .filter(
                        Artifact.diagram_uid == diagram_uid,
                        Artifact.artifact_type == art_type,
                    )
                    .first()
                )
                if old:
                    db.delete(old)
                    db.flush()

            for art_type, art_path, mime in [
                (ArtifactType.JUNCTION_MASK, junction_dir / "junction_mask.png",
                 "image/png"),
                (ArtifactType.BRIDGE_MASK, junction_dir / "bridge_mask.png",
                 "image/png"),
                # Центры квадратов: вкладка «Проверка узлов» меняет размер
                # перекрёстков ПО ЦЕНТРАМ, ей нужен модельный points.json.
                (ArtifactType.JUNCTION_POINTS, junction_dir / "points.json",
                 "application/json"),
            ]:
                artifact = Artifact(
                    diagram_uid=diagram_uid,
                    artifact_type=art_type,
                    file_path=str(art_path.relative_to(storage_path)),
                    file_size=art_path.stat().st_size,
                    mime_type=mime,
                )
                db.add(artifact)

        # Ф1-Д.1: снимок «до» — выход автомата как есть + версия кода и sha весов.
        from app.services import sheet_pairs
        sheet_pairs.snapshot_before(diagram_uid, "junction", base_path=storage_path,
                                    weights={"junction_segmentation": weights}, db=db)

        # ===== 9. Обновление статуса =====
        diagram.junction_count = len(junctions)
        diagram.bridge_count = len(bridges)
        diagram.status = DiagramStatus.DETECTED_JUNCTIONS
        diagram.error_message = None
        diagram.error_stage = None
        complete_stage(stage, {"junction_count": len(junctions), "bridge_count": len(bridges)})
        db.commit()

        # НЕ чейним — ждём UI валидации перекрёстков

        logger.info(
            "Junction detection complete for %s: %d junctions, %d bridges",
            diagram_uid,
            len(junctions),
            len(bridges),
        )

        return {
            "status": "success",
            "diagram_uid": diagram_uid,
            "junction_count": len(junctions),
            "bridge_count": len(bridges),
            "n_tiles": result["n_tiles"],
        }

    except SoftTimeLimitExceeded:
        logger.error("Junction detection timed out for %s", diagram_uid, exc_info=True)
        fail_stage(stage, "Junction detection timed out (19 min limit)", traceback.format_exc())
        set_diagram_error(db, diagram_uid, "Junction detection timed out (19 min limit)", "detecting_junctions")
        raise

    except Exception as exc:
        # exc_info=True + exc= в fail_stage → error_code/failed_step/traceback
        # доезжают до /stages (DoD §4).
        logger.error("Junction detection failed for %s: %s", diagram_uid, exc, exc_info=True)

        if self.request.retries < self.max_retries:
            persist_failed_attempt(db, stage, str(exc)[:500], traceback.format_exc(), exc=exc)
            logger.info("Retrying (%d/%d) ...", self.request.retries + 1, self.max_retries)
            raise self.retry(exc=exc)

        fail_stage(stage, str(exc)[:500], traceback.format_exc(), exc=exc)
        set_diagram_error(db, diagram_uid, str(exc)[:500], "detecting_junctions")
        raise

    finally:
        db.close()
