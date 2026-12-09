"""
OCR Tasks — чистый OCR pipeline для P&ID (П2).

task_run_ocr:
    Доменная детекция текста YOLO (тайлинг + merge) -> Surya 0.17.1 (из коробки,
    расширение бокса/паддинг/опц. выбеление, вертикаль -> вправо) -> cleanup -> фильтр мусора.
    Входы: original_image. Выходы: ocr/ocr_result.json

    ПАРАЛЛЕЛЬНЫЙ ЗАПУСК: может работать одновременно с task_build_graph.
    НЕ МЕНЯЕТ DiagramStatus — готовность определяется по артефакту OCR_RESULT.
"""

import gc
import json
import logging
import os
import traceback
from pathlib import Path

from celery.exceptions import SoftTimeLimitExceeded

from worker.celery_app import (
    OCR_MANUAL_SOFT_LIMIT_S, OCR_MANUAL_TASK, OCR_MANUAL_TIME_LIMIT_S, celery_app,
)
from worker.utils.db_helpers import set_diagram_error, check_deleted, start_stage, complete_stage, fail_stage, persist_failed_attempt, make_step_reporter
from app.core import obs
from app.core.errors import ArtifactMissingError, OcrError
from app.core.logging import get_logger

logger = get_logger(__name__)


def pick_graph_artifact(db, diagram_uid):
    """Куда сливать текст: правленый оператором граф ВПЕРЁД сырого.

    Отдельной функцией — чтобы решение о ПРЕДПОЧТЕНИИ было проверяемо: внутри
    задачи его закрывают подмены тяжёлых модулей, и ошибка направления
    сортировки там не видна ничему (блок 5).

    ⛔ `.desc()` обязателен: `ORDER BY <bool>` идёт ПО ВОЗРАСТАНИЮ, то есть
    `False` (`graph.json`) первым, — и при обеих строках merge лил текст
    в СЫРОЙ граф сборки, а не в тот, что правил оператор. Молча: `n_merged`
    при этом честно ненулевой, а `graph_validated` оставался без текста.
    """
    from app.models import Artifact, ArtifactType

    return (
        db.query(Artifact)
        .filter(
            Artifact.diagram_uid == diagram_uid,
            Artifact.artifact_type.in_((
                ArtifactType.GRAPH_VALIDATED, ArtifactType.GRAPH_JSON,
            )),
        )
        .order_by((Artifact.artifact_type == ArtifactType.GRAPH_VALIDATED).desc())
        .first()
    )


def ocr_code_fixes(project_code) -> bool:
    """Флаг проекта `ocr.code_fixes` (п. 20). Один для авто- и ручного пути.

    Проекта нет в конфигах → выкл (прежнее поведение). Кривое значение флага
    (не bool) — ValueError из загрузчика, этап падает честно, а не включается молча.
    """
    from app.services.project_loader import get_project_loader
    pc = get_project_loader().load(project_code) if project_code else None
    # Только настоящий True: truthy-значение (строка "false", заглушка конфига)
    # не включает лечение молча — red-team п. 20.
    return pc is not None and pc.ocr.code_fixes is True


def _diagram_project_code(diagram_uid):
    """project_code листа — ручному пути нужен флаг проекта (п. 20)."""
    import uuid

    from app.db.session import SessionLocal
    from app.models import Diagram

    db = SessionLocal()
    try:
        d = db.query(Diagram).filter(Diagram.uid == uuid.UUID(str(diagram_uid))).first()
        if d is None:
            raise ArtifactMissingError(f"Diagram not found: {diagram_uid}")
        return d.project_code
    finally:
        db.close()


@celery_app.task(
    bind=True,
    name="worker.tasks.ocr.task_run_ocr",
    max_retries=1,
    default_retry_delay=60,
    time_limit=3600,       # 60 мин max
    soft_time_limit=3300,  # 55 мин warning
    acks_late=True,
)
def task_run_ocr(self, diagram_uid: str, force_replace: bool = False):
    """
    Чистый OCR pipeline для одной диаграммы.

    Запускается параллельно с task_build_graph после complete_junction_validation,
    или отдельно через start_ocr endpoint. Не меняет DiagramStatus.
    `force_replace` — оператор подтвердил замену текста старого листа,
    расходящегося с прежним OCR (`POST /ocr/start?force=true`, ревью R2-1).
    """
    # Surya читает TORCH_DEVICE из окружения — проставляем по PID_DEVICE
    from worker.utils.device import apply_torch_device_env
    apply_torch_device_env()

    from app.db.session import SessionLocal
    from app.models import Diagram, Artifact, ArtifactType

    storage_path = Path(os.getenv("STORAGE_PATH", "./storage/diagrams"))
    diagram_dir = storage_path / str(diagram_uid)
    ocr_dir = diagram_dir / "ocr"

    db = SessionLocal()
    stage = None

    # Корреляционный контекст фазы (Волна 3): uid/phase/task_id/attempt → в каждую
    # строку лога через ContextFilter (Волна 0).
    obs.bind(
        uid=str(diagram_uid),
        phase="ocr",
        task_id=self.request.id,
        attempt=self.request.retries,
    )

    try:
        diagram = db.query(Diagram).filter(Diagram.uid == diagram_uid).first()
        if not diagram:
            logger.error("Diagram %s not found", diagram_uid)
            return

        if check_deleted(db, diagram_uid):
            logger.info("Diagram %s is deleted, aborting OCR", diagram_uid)
            return

        # Idempotency: уже есть результат?
        existing = db.query(Artifact).filter(
            Artifact.diagram_uid == diagram_uid,
            Artifact.artifact_type == ArtifactType.OCR_RESULT,
        ).first()
        if existing:
            logger.info("OCR result already exists for %s, skipping", diagram_uid)
            return

        # OCR disabled в конфиге проекта -> skip (defense-in-depth)
        from app.services.project_loader import get_project_loader as _gpl
        _pc = _gpl().load(diagram.project_code)
        if _pc and not getattr(_pc.ocr, "enabled", True):
            logger.info("OCR disabled for project '%s', skipping", diagram.project_code)
            return {"status": "disabled", "diagram_uid": diagram_uid}

        from app.models.stage import StageType
        stage = start_stage(db, diagram_uid, StageType.OCR, celery_task_id=self.request.id)
        obs.bind_step_sink(make_step_reporter(stage.id))  # current_step → клиент (Волна B)

        logger.info("OCR started for %s", diagram_uid)
        ocr_dir.mkdir(parents=True, exist_ok=True)

        # Прежний сырой результат — ДО перезаписи: из него собран лист
        # старого формата, и только по нему видна правка текста оператора без
        # привязок (ревью Fable R1). `POST /ocr/start` сносит строку
        # OCR_RESULT, файл остаётся на диске.
        prior_ocr = None
        prior_path = ocr_dir / "ocr_result.json"
        if prior_path.exists():
            try:
                with open(prior_path, encoding="utf-8") as f:
                    prior_ocr = json.load(f)
            except (OSError, ValueError) as exc:
                logger.warning("[%s] прежний OCR %s не прочитан: %s",
                               diagram_uid, prior_path, exc)

        # === П2: ЧИСТЫЙ OCR — доменная детекция YOLO (тайлинг+merge) + Surya из коробки ===
        # Старый путь (профили/конфиг/reclustering/маски/3 итерации) отключён.
        # Логика: modules/ocr/pipeline_clean.py. Модель детекции — TEXT_YOLO_WEIGHTS.
        from worker.utils.device import resolve_device
        from modules.ocr.pipeline_clean import loaded_model_info, run_ocr_pipeline_clean

        with obs.step("load_inputs", logger):
            original_image = diagram_dir / "original" / "image.png"
            if not original_image.exists():
                raise ArtifactMissingError(
                    f"Original image not found: {original_image}", stage="ocr"
                )

        model_path = os.getenv("TEXT_YOLO_WEIGHTS", "/models/text_detect/best.pt")
        device = resolve_device()
        whiten = os.getenv("OCR_WHITEN", "0") == "1"
        expand_frac = float(os.getenv("OCR_EXPAND_FRAC", "0.07"))
        pad_frac = float(os.getenv("OCR_PAD_FRAC", "0.25"))
        code_fixes = ocr_code_fixes(diagram.project_code)
        logger.info(
            "[%s] Clean OCR: model=%s device=%s whiten=%s expand=%.2f pad=%.2f code_fixes=%s",
            diagram_uid, model_path, device, whiten, expand_frac, pad_frac, code_fixes,
        )

        with obs.step("compute", logger):
            result = run_ocr_pipeline_clean(
                image_path=original_image,
                output_dir=ocr_dir,
                model_path=model_path,
                device=device,
                expand_frac=expand_frac,
                pad_frac=pad_frac,
                whiten=whiten,
                code_fixes=code_fixes,
            )

        # === Освободить GPU ===
        logger.info("[%s] Releasing GPU memory", diagram_uid)
        import torch
        if torch.cuda.is_available():
            torch.cuda.empty_cache()
        gc.collect()

        # === Сохранить результат ===
        import numpy as np

        class _NumpyEncoder(json.JSONEncoder):
            def default(self, obj):
                if isinstance(obj, (np.integer,)):
                    return int(obj)
                if isinstance(obj, (np.floating,)):
                    return float(obj)
                if isinstance(obj, np.ndarray):
                    return obj.tolist()
                return super().default(obj)

        with obs.step("persist_artifacts", logger):
            ocr_result_path = ocr_dir / "ocr_result.json"
            # Черновик + `os.replace` при совпадении поколения листа (В4,
            # шаг 2): ни усечённого файла при обрыве, ни записи поверх отката.
            from worker.utils import task_files
            task_files.write_json(ocr_result_path, result, encoding="utf-8",
                                  ensure_ascii=False, indent=2, cls=_NumpyEncoder)
            logger.info(
                "[%s] OCR result saved: %d target, %d secondary",
                diagram_uid,
                len(result.get("target", [])),
                len(result.get("secondary", [])),
            )

            # === Слияние OCR -> общий граф (чистая схема) ===
            # ДО завершения стадии и до коммита артефакта: готовность OCR
            # клиент читает СТРОКОЙ В БД (`has_ocr_result`, `app/api/ocr.py`),
            # поэтому «готово» обязано наступать после слияния — иначе оператор
            # уходит в «Привязку подписей» по графу БЕЗ текстовых блоков.
            # Граф уже создан (graph_validated при simple-валидации) — переносим
            # блоки в graph["text_blocks"]. Идемпотентно; сырой ocr_result остаётся.
            # ⛔ Падение слияния НЕ ГЛОТАЕТСЯ — ни здесь (решение №8 от
            # 2026-08-25), ни внутри `merge_ocr_result_into_graph` (п. 23):
            # битый/незаписываемый граф — `OcrGraphMergeError`, повторный
            # прогон на старом листе с правками оператора —
            # `OcrRerunBlockedError`, замок не взят — `GraphLockTimeout`.
            # Итог один: стадия `failed` с причиной, `error_stage='ocr'`,
            # артефакт не закоммичен; файл ocr_result.json на диске остаётся.
            # Ошибки слияния не повторяются автоматически (`retryable=False`):
            # повтор пересчитал бы весь OCR, а граф от этого не починится.
            from app.services.ocr_graph_merge import merge_ocr_result_into_graph
            graph_art = pick_graph_artifact(db, diagram_uid)
            if graph_art:
                # `new_run=True`: результат свежий — повторный прогон
                # сопоставляется со старым по месту (привязка v3, п. 23).
                tab_saved = db.query(Artifact).filter(
                    Artifact.diagram_uid == diagram_uid,
                    Artifact.artifact_type == ArtifactType.OCR_BINDING,
                ).first() is not None
                n_merged = merge_ocr_result_into_graph(
                    storage_path / graph_art.file_path, ocr_result_path,
                    new_run=True, prior_ocr=prior_ocr, tab_saved=tab_saved,
                    accept_differs=force_replace,
                )
                if n_merged:
                    logger.info("[%s] merged %d OCR blocks into graph", diagram_uid, n_merged)

            # Ф1-Д.1: снимок «до» привязки — сырой выход OCR (его потом правит
            # «Слияние блоков» `PUT /ocr/{uid}/result`) + версия кода и sha весов.
            # ПОСЛЕ слияния: упавшее слияние — этап упал, и прежнее «до» со
            # счётчиками не должен затирать невлитый результат (red-team 08.12).
            from app.services import sheet_pairs
            sheet_pairs.snapshot_before(diagram_uid, "binding", base_path=storage_path,
                                        extra={"models": loaded_model_info()}, db=db)

            # === Регистрация артефакта ===
            rel_path = str(ocr_result_path.relative_to(storage_path))

            old = db.query(Artifact).filter(
                Artifact.diagram_uid == diagram_uid,
                Artifact.artifact_type == ArtifactType.OCR_RESULT,
            ).first()
            if old:
                db.delete(old)
                db.flush()

            artifact = Artifact(
                diagram_uid=diagram_uid,
                artifact_type=ArtifactType.OCR_RESULT,
                file_path=rel_path,
                file_size=ocr_result_path.stat().st_size,
            )
            db.add(artifact)
            # sha весов YOLO-text и чекпойнт Surya, реально загруженные в процессе (п. 45)
            complete_stage(stage, {"result_path": rel_path, "models": loaded_model_info()})
            db.commit()

        logger.info("[%s] OCR completed successfully", diagram_uid)

    except SoftTimeLimitExceeded:
        # exc_info=True → traceback в лог; fail_stage без exc= (STL — не PipelineError,
        # error_code/failed_step остаются NULL, как в skeleton/segmentation).
        logger.error("[%s] OCR timed out (soft limit)", diagram_uid, exc_info=True)
        fail_stage(stage, "OCR timed out", traceback.format_exc())
        set_diagram_error(db, diagram_uid, "OCR timed out", "ocr")
        db.rollback()
        raise

    except Exception as exc:
        # exc_info=True + exc= в fail_stage → error_code/failed_step/traceback
        # доезжают до /stages (DoD §4).
        logger.error("[%s] OCR failed: %s", diagram_uid, exc, exc_info=True)
        if (self.request.retries < self.max_retries
                and getattr(exc, "retryable", True)):
            # rollback теперь ВНУТРИ (и ДО fail_stage): прежний порядок стирал сам фейл
            persist_failed_attempt(db, stage, str(exc)[:500], traceback.format_exc(), exc=exc)
            raise self.retry(exc=exc)
        fail_stage(stage, str(exc)[:500], traceback.format_exc(), exc=exc)
        set_diagram_error(db, diagram_uid, str(exc)[:500], "ocr")
        db.rollback()
        raise

    finally:
        db.close()


@celery_app.task(
    name=OCR_MANUAL_TASK,
    # Очередь — по маршруту в celery_app (п. 21): отдельный сервис worker_ocr_manual.
    # Сроки и их неравенство — в celery_app: задача останавливается сама раньше,
    # чем API перестанет ждать, и API её не прерывает.
    soft_time_limit=OCR_MANUAL_SOFT_LIMIT_S,
    time_limit=OCR_MANUAL_TIME_LIMIT_S,
    # Подтверждение ПОСЛЕ выполнения: пока процесс занят, неподтверждённое
    # сообщение держит единственный слот предвыборки, и следующий запрос остаётся
    # в Redis, где воркер при выдаче проверит его срок и отзыв. С подтверждением
    # сразу воркер забрал бы следующий в буфер пула, и тот выполнился бы
    # просроченным (red-team п. 21).
    acks_late=True,
    # Гибель процесса (OOM) — сразу ошибка оператору, а не повтор: повтор упал бы
    # так же. Сообщение после гибели всего контейнера вернётся через окно
    # невидимости и будет снято по сроку `expires` без работы.
    reject_on_worker_lost=False,
    # STARTED отличает «сервис не взял задачу» от «не уложился» в ответе API.
    track_started=True,
)
def task_recognize_boxes(diagram_uid: str, boxes: list):
    """П3: распознать переданные ВРУЧНУЮ боксы (ручной режим валидации OCR), батчем.

    boxes: [[x0,y0,x1,y1], ...] или [{"bbox":[...]}, ...].
    Возврат: [{"bbox":[...], "text": "...", "confidence": ..., "junk": ...}].
    """
    from worker.utils.device import apply_torch_device_env, resolve_device
    apply_torch_device_env()

    from modules.ocr.pipeline_clean import recognize_given_boxes

    storage_path = Path(os.getenv("STORAGE_PATH", "./storage/diagrams"))
    image = storage_path / str(diagram_uid) / "original" / "image.png"
    if not image.exists():
        raise ArtifactMissingError(f"Original image not found: {image}")

    bxs = [b.get("bbox") if isinstance(b, dict) else b for b in (boxes or [])]
    bxs = [b for b in bxs if b]
    if not bxs:
        return []

    device = resolve_device()
    whiten = os.getenv("OCR_WHITEN", "0") == "1"
    expand_frac = float(os.getenv("OCR_EXPAND_FRAC", "0.07"))
    pad_frac = float(os.getenv("OCR_PAD_FRAC", "0.25"))
    code_fixes = ocr_code_fixes(_diagram_project_code(diagram_uid))
    try:
        items = recognize_given_boxes(
            image, bxs, device=device,
            expand_frac=expand_frac, pad_frac=pad_frac, whiten=whiten,
            code_fixes=code_fixes,
        )
    except SoftTimeLimitExceeded:
        # Свой лимит, а не отзыв из API (п. 21): процесс и Surya в нём живы.
        # Тип оставляем — API узнаёт по нему «долго» и отвечает оператору.
        logger.warning("[%s] manual OCR stopped by soft limit %ss, boxes=%d",
                       diagram_uid, OCR_MANUAL_SOFT_LIMIT_S, len(bxs))
        raise SoftTimeLimitExceeded(
            f"Ручное распознавание {len(bxs)} обл. не уложилось в "
            f"{OCR_MANUAL_SOFT_LIMIT_S} с") from None
    try:
        import torch
        if torch.cuda.is_available():
            torch.cuda.empty_cache()
        gc.collect()
    except Exception:
        logger.debug("GPU cleanup skipped", exc_info=True)
    return items
