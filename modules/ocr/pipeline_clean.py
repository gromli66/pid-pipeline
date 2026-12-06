"""
pipeline_clean.py — ЧИСТЫЙ OCR для P&ID (доменная детекция YOLO + Surya из коробки).

Порт боевого pid_detect/pid_yolo_ocr.py в воркер, БЕЗ конфигов/профилей/reclustering:
    YOLO best.pt (тайлинг + merge_overlap)  ->  Surya 0.17.1 (расширение бокса + паддинг/
    опц.выбеление, вертикаль->вправо)  ->  cleanup  ->  фильтр мусора (junk_reason + dedup).

Выход совместим со старым контрактом UI (ocr_result.json):
    {"profile", "target": [{bbox,text,source,confidence}], "secondary": [], "stats": {...}}
Все распознанные блоки кладём в "target"; "secondary" пуст.
"""
from __future__ import annotations

import hashlib
import os
import threading
import time
from pathlib import Path

import cv2

from modules.ocr.text_detect_yolo import predict_tiled, merge_overlap
from modules.ocr.recognize_surya import load_surya_recognizer, recognize_boxes
from modules.ocr.text_filter import junk_reason, dedup

# --- Наблюдаемость (Волна 3: ocr/junction/contours/fxml): под-под-шаги COMPUTE --
# pipeline_clean исполняется в worker_ocr (app на PYTHONPATH); слой obs импортится
# опционально (как engine.py/builder.py) — при standalone-запуске modules/ocr он
# вырождается в no-op, OCR не ломается.
try:
    from app.core.logging import get_logger
    from app.core.obs import step as _obs_step
    from app.core.errors import (
        ArtifactMissingError,
        ModelLoadError,
        OcrError,
        PipelineError,
    )

    logger = get_logger(__name__)
except Exception:  # standalone modules/ocr: app не на PYTHONPATH
    import logging as _logging
    from contextlib import contextmanager

    logger = _logging.getLogger(__name__)

    @contextmanager
    def _obs_step(_name, _logger, **_fields):
        yield

    class PipelineError(Exception):
        pass

    class ArtifactMissingError(PipelineError):
        pass

    class ModelLoadError(PipelineError):
        pass

    class OcrError(PipelineError):
        pass


def _yolo_device(device: str):
    """resolve_device() -> формат ultralytics: 0 для GPU, 'cpu' для процессора."""
    return 0 if str(device).lower().startswith("cuda") else "cpu"


def _ensure_torch_device(device: str):
    """Surya читает TORCH_DEVICE; выставим, если воркер ещё не проставил."""
    if str(device).lower().startswith("cuda"):
        os.environ.setdefault("TORCH_DEVICE", "cuda")
    else:
        os.environ.setdefault("TORCH_DEVICE", "cpu")


# --- Кэш моделей на процесс (п. 45 плана работ) -----------------------------------
# YOLO-text и Surya строились заново на каждый лист и каждый ручной вызов. Воркер OCR —
# prefork --concurrency=1 без max-tasks-per-child, процесс живёт → модели держим в нём.
# Ключ YOLO — путь + mtime_ns + размер файла (веса, положенные поверх старых по тому же
# пути, перечитываются; решение Максима 20.10, Q7); sha256 реально загруженного файла
# уходит в метрики стадии (loaded_models_info()). Surya грузится не из одного файла, а
# из кэша datalab по имени чекпойнта — ключ: чекпойнт + устройство + dtype.
# Выключатель отката: OCR_MODEL_CACHE=0 → прежнее поведение (сборка на каждый вызов).
_MODEL_CACHE: dict = {}
_MODEL_INFO: dict = {}
_MODEL_LOCK = threading.Lock()


def _model_cache_enabled() -> bool:
    return os.getenv("OCR_MODEL_CACHE", "1") != "0"


def _file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _file_key(path: Path) -> tuple:
    st = path.stat()
    # ctime_ns и inode — red-team П45: `cp -p`/rsync восстанавливают mtime, размер тот же;
    # ctime пользователь выставить не может, замена через os.replace меняет inode.
    return (str(path.resolve()), st.st_mtime_ns, st.st_size, st.st_ctime_ns, st.st_ino)


def get_yolo_text_model(model_path, device: str = "cpu"):
    """YOLO-детектор текста, закэшированный на процесс (ключ: путь + mtime + размер)."""
    from ultralytics import YOLO

    model_path = Path(model_path)
    with _MODEL_LOCK:
        for _attempt in range(3):
            fkey = _file_key(model_path)
            key = fkey + (str(_yolo_device(device)),)
            ent = _MODEL_CACHE.get("yolo_text")
            if _model_cache_enabled() and ent is not None and ent[0] == key:
                return ent[1]
            sha = _file_sha256(model_path)
            model = YOLO(str(model_path))
            if _file_key(model_path) != fkey:
                # Файл весов подменили во время загрузки — sha мог не совпасть
                # с загруженным; читаем заново.
                logger.warning("OCR model cache: weights changed during load, retry: %s",
                               model_path)
                continue
            _MODEL_INFO["yolo_text"] = {
                "path": fkey[0], "mtime_ns": fkey[1], "size": fkey[2], "sha256": sha,
            }
            if _model_cache_enabled():
                _MODEL_CACHE["yolo_text"] = (key, model)
            logger.info("OCR model cache: YOLO-text loaded %s sha256=%s (was cached: %s)",
                        fkey[0], sha[:12], ent is not None)
            return model
        raise ModelLoadError(f"YOLO text-detector weights keep changing: {model_path}")


def _surya_key() -> tuple:
    dev = os.environ.get("TORCH_DEVICE", "")
    try:
        from surya.settings import settings as _ss
    except ImportError:
        logger.debug("surya.settings unavailable, cache key by TORCH_DEVICE only",
                     exc_info=True)
        return ("surya", dev, None, None, None)
    return ("surya", dev, str(_ss.TORCH_DEVICE_MODEL), str(_ss.MODEL_DTYPE),
            str(_ss.FOUNDATION_MODEL_CHECKPOINT))


def get_surya_recognizer():
    """Surya RecognitionPredictor, закэшированный на процесс."""
    with _MODEL_LOCK:
        key = _surya_key()
        ent = _MODEL_CACHE.get("surya")
        if _model_cache_enabled() and ent is not None and ent[0] == key:
            return ent[1]
        rec = load_surya_recognizer()
        _MODEL_INFO["surya"] = {"device": key[1] or key[2], "dtype": key[3],
                                "checkpoint": key[4]}
        if _model_cache_enabled():
            _MODEL_CACHE["surya"] = (key, rec)
        logger.info("OCR model cache: Surya loaded checkpoint=%s device=%s (was cached: %s)",
                    key[4], key[1] or key[2], ent is not None)
        return rec


def loaded_model_info() -> dict:
    """Что реально загружено в процессе (для метрик стадии): sha весов YOLO-text, чекпойнт Surya."""
    with _MODEL_LOCK:
        return {k: dict(v) for k, v in _MODEL_INFO.items()}


def clear_model_cache() -> None:
    with _MODEL_LOCK:
        _MODEL_CACHE.clear()
        _MODEL_INFO.clear()


def _rec_fix_kw(code_fixes: bool) -> dict:
    """Добавочные аргументы recognize_boxes под флагом п. 20; выкл — пусто (прежний вызов)."""
    if not code_fixes:
        return {}
    from modules.ocr.ocr_fixes import MAX_TOKENS
    return {"max_tokens": MAX_TOKENS}


def _fix_text(t: str) -> str:
    from modules.ocr.ocr_fixes import normalize_homoglyphs
    return normalize_homoglyphs(t)


def run_ocr_pipeline_clean(
    image_path,
    output_dir,
    model_path,
    *,
    device: str = "cpu",
    tile: int = 1280,
    overlap: int = 256,
    conf: float = 0.3,
    merge: bool = True,
    expand_frac: float = 0.15,
    pad_frac: float = 0.25,
    whiten: bool = False,
    filter_junk: bool = True,
    rec_batch=None,
    code_fixes: bool = False,
) -> dict:
    """Полный чистый OCR одного листа. Возвращает dict в формате ocr_result.json.

    code_fixes — лечение OCR кодом (п. 20, флаг проекта `ocr.code_fixes`, по умолчанию
    выкл): двойники до junk_reason, max_tokens Surya, второй проход по повёрнутому
    листу. False — ни одна функция modules/ocr/ocr_fixes не зовётся, выход прежний.
    """
    image_path = Path(image_path)
    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)

    model_path = Path(model_path)
    if not model_path.exists():
        raise ModelLoadError(f"YOLO text-detector weights not found: {model_path}")

    _ensure_torch_device(device)
    bgr = cv2.imread(str(image_path))
    if bgr is None:
        raise ArtifactMissingError(f"Cannot read image: {image_path}")

    t0 = time.perf_counter()

    # -- Детекция: YOLO тайлинг + схлопывание фрагментов/вложенных (text_detect) --
    with _obs_step("text_detect", logger):
        try:
            ymodel = get_yolo_text_model(model_path, device)
            boxes = predict_tiled(ymodel, bgr, tile, overlap, conf, _yolo_device(device))
            n_raw = len(boxes)
            if merge:
                boxes = merge_overlap(boxes)
            rot_stats = None
            if code_fixes:
                from modules.ocr import ocr_fixes
                extra, rot_stats = ocr_fixes.rotated_pass_boxes(
                    ymodel, bgr, boxes, predict_tiled=predict_tiled,
                    merge_overlap=merge_overlap, tile=tile, overlap=overlap,
                    conf=conf, device=_yolo_device(device), merge=merge)
                boxes = list(boxes) + extra
        except PipelineError:
            raise
        except Exception as exc:
            raise OcrError(str(exc), step="text_detect", cause=exc) from exc
    t1 = time.perf_counter()

    # -- Распознавание: Surya (расширение/паддинг/выбеление, вертикаль->вправо) --
    with _obs_step("recognize", logger):
        try:
            rec = get_surya_recognizer()
            texts = recognize_boxes(rec, bgr, boxes, expand_frac=expand_frac,
                                    pad_frac=pad_frac, whiten=whiten, batch=rec_batch,
                                    **_rec_fix_kw(code_fixes))
        except PipelineError:
            raise
        except Exception as exc:
            raise OcrError(str(exc), step="recognize", cause=exc) from exc
    t2 = time.perf_counter()

    # -- Сборка + фильтр мусора (postfilter) --
    with _obs_step("postfilter", logger):
        items = []
        n_junk = 0
        n_homoglyph = 0
        for b, (t, cf) in zip(boxes, texts):
            if code_fixes:
                fixed = _fix_text(t)
                n_homoglyph += fixed != t
                t = fixed
            jr = junk_reason(t, cf) if filter_junk else None
            if jr:
                n_junk += 1
                continue
            items.append({
                "bbox": [int(v) for v in b],
                "text": t,
                "source": "yolo_surya",
                "confidence": round(float(cf), 3),
                "conf": round(float(cf), 3),   # служебный для dedup
            })

        # -- Дедупликация вложенных/дублей --
        if filter_junk:
            items, dropped = dedup(items)
        else:
            dropped = []

        for it in items:
            it.pop("conf", None)  # служебный ключ убираем из результата

    elapsed = time.perf_counter() - t0
    logger.info(
        "OCR clean: raw=%d merged=%d kept=%d junk=%d dup=%d | det %.1fs + rec %.1fs = %.1fs",
        n_raw, len(boxes), len(items), n_junk, len(dropped),
        t1 - t0, t2 - t1, elapsed,
    )

    stats = {
        "boxes_detected": n_raw,
        "boxes_merged": len(boxes),
        "boxes_kept": len(items),
        "boxes_junk": n_junk,
        "boxes_dup": len(dropped),
        "time_det_sec": round(t1 - t0, 1),
        "time_rec_sec": round(t2 - t1, 1),
        "time_total_sec": round(elapsed, 1),
    }
    if code_fixes:
        # Только при флаге: выкл — ключи и порядок stats прежние побайтно.
        stats["code_fixes"] = {
            "rotated_pass": rot_stats,
            "homoglyph_fixed": n_homoglyph,
            "max_tokens": _rec_fix_kw(True)["max_tokens"],
        }
    return {
        "profile": "clean_yolo_surya",
        "target": items,
        "secondary": [],
        "stats": stats,
    }


def recognize_given_boxes(
    image_path,
    boxes,
    *,
    device: str = "cpu",
    expand_frac: float = 0.15,
    pad_frac: float = 0.25,
    whiten: bool = False,
    filter_junk: bool = False,
    code_fixes: bool = False,
) -> list:
    """РУЧНОЙ режим (П3): распознать переданные боксы БЕЗ детекции и merge.

    boxes: [[x0,y0,x1,y1], ...]. Возврат: [{bbox,text,source,confidence,junk}].
    Те же правила, что в авто: расширение/паддинг/выбеление -> Surya -> cleanup.
    code_fixes (флаг проекта, п. 20) — как в авто: max_tokens и двойники до junk_reason;
    второго прохода нет — детекции в ручном режиме нет.
    """
    _ensure_torch_device(device)
    bgr = cv2.imread(str(image_path))
    if bgr is None:
        raise ArtifactMissingError(f"Cannot read image: {image_path}")
    if not boxes:
        return []

    rec = get_surya_recognizer()
    texts = recognize_boxes(rec, bgr, boxes, expand_frac=expand_frac,
                            pad_frac=pad_frac, whiten=whiten, **_rec_fix_kw(code_fixes))

    out = []
    for b, (t, cf) in zip(boxes, texts):
        if code_fixes:
            t = _fix_text(t)
        jr = junk_reason(t, cf) if filter_junk else None
        out.append({
            "bbox": [int(v) for v in b],
            "text": t,
            "source": "manual",
            "confidence": round(float(cf), 3),
            "junk": jr,
        })
    return out
