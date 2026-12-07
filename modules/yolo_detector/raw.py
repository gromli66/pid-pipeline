"""Сырьё детекции (п. 1, 3 плана работ): сериализация, sha весов, плотный лист.

Сырьё — то, что ансамбль видел ДО боевого порога: голоса каждой головы при
низком пороге (по умолчанию 0.05), слитый прогон при нём же и финальный выход
этапа с уверенностью. Лежит отдельным файлом ``detection/yolo_raw.json`` рядом
с ``yolo_predicted.txt``; сам ``yolo_predicted.txt`` и разметка CVAT не меняются
ни на байт (боевой выход восстанавливается из прогона при низком пороге
фильтром ``> порога головы`` — см. ``EnsembleDetector``).

Формат bbox в файле — ``[x1, y1, x2, y2]`` в пикселях листа: x — столбец (по
ширине W), y — строка (по высоте H). Ось [x, y], как у SAHI и ``bbox``
детектора, а не [y, x] массивов numpy.

Модуль без тяжёлых зависимостей (numpy не нужен) — его читают и воркер, и тесты.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Sequence, Tuple, Union

from modules.yolo_detector.config import CLASS_NAMES

logger = logging.getLogger(__name__)

#: Имя файла сырья в ``<uid>/detection/`` (в таблице отката — с yolo_predicted).
RAW_FILE_NAME = "yolo_raw.json"
#: Версия формата: растёт при несовместимой правке полей.
RAW_SCHEMA = 1
#: Порог прогона голов, когда фильтр после слияния включён без явного порога.
DEFAULT_RAW_CONFIDENCE = 0.05

# Кэш sha весов в процессе воркера: (путь, размер, mtime_ns) → sha256.
# Веса ~100 МБ на голову, лист за листом одни и те же — читать их каждый раз
# незачем; ключ с размером и mtime не даёт кэшу врать после замены файла.
_SHA_CACHE: Dict[Tuple[str, int, int], str] = {}


def weights_sha256(path: Union[str, Path]) -> Optional[str]:
    """sha256 файла весов; файла нет или не читается — None и предупреждение."""
    p = Path(path)
    try:
        st = p.stat()
        key = (str(p.resolve()), st.st_size, st.st_mtime_ns)
        cached = _SHA_CACHE.get(key)
        if cached is not None:
            return cached
        h = hashlib.sha256()
        with p.open("rb") as fh:
            for chunk in iter(lambda: fh.read(1 << 20), b""):
                h.update(chunk)
    except OSError as exc:
        logger.warning("detection raw: weights sha unavailable path=%s: %s", p, exc)
        return None
    digest = h.hexdigest()
    _SHA_CACHE[key] = digest
    return digest


def serialize_detection(
    det: Dict, image_wh: Optional[Sequence[int]] = None
) -> Dict:
    """Детекция → JSON-словарь с python-типами (numpy-скаляры приводятся).

    ``bbox`` берётся из детекции (``[x1, y1, x2, y2]`` в пикселях); если его нет,
    а размер листа ``image_wh = (W, H)`` известен — считается из нормированных
    координат, иначе ``None``.
    """
    class_id = int(det["class_id"])
    xc, yc = float(det["x_center"]), float(det["y_center"])
    w, h = float(det["width"]), float(det["height"])
    bbox = det.get("bbox")
    if bbox is not None:
        bbox = [float(v) for v in bbox]
    elif image_wh is not None:
        iw, ih = int(image_wh[0]), int(image_wh[1])
        bbox = [(xc - w / 2) * iw, (yc - h / 2) * ih,
                (xc + w / 2) * iw, (yc + h / 2) * ih]
    return {
        "class_id": class_id,
        "class_name": str(det.get("class_name")
                          or CLASS_NAMES.get(class_id, f"class_{class_id}")),
        "x_center": xc,
        "y_center": yc,
        "width": w,
        "height": h,
        "confidence": float(det.get("confidence", 1.0)),
        "bbox": bbox,
    }


def count_low_confidence(dets: Iterable[Dict], lo: float, hi: float) -> int:
    """Сколько детекций с уверенностью в полуинтервале ``[lo, hi)``."""
    return sum(1 for d in dets if lo <= float(d.get("confidence", 1.0)) < hi)


def dense_metrics(
    merged_raw: Iterable[Dict], lo: float, hi: float, threshold: Optional[int]
) -> Dict:
    """Метрики «плотного листа» (п. 3): число слабых детекций слитого сырья.

    ``dense_sheet`` — ``low_conf_count >= threshold``; порог не задан в проекте —
    ``None`` (флаг не судится: калибровать на реальных листах).
    """
    n = count_low_confidence(merged_raw, lo, hi)
    return {
        "low_conf_count": n,
        "low_conf_band": [float(lo), float(hi)],
        "dense_sheet": None if threshold is None else bool(n >= int(threshold)),
    }


def build_payload(
    raw: Dict,
    final: List[Dict],
    *,
    model_id: str,
    base_confidence: float,
    merge_strategy: str,
    iou_threshold: float,
    skip_box_thr: float,
    yolo_predicted_bytes: bytes,
    dense: Dict,
) -> Dict:
    """Собрать содержимое ``yolo_raw.json`` из ``EnsembleDetector.last_raw``.

    ``yolo_predicted_sha256`` — по БАЙТАМ файла на диске (на Windows текстовый
    режим пишет ``\r\n``), чтобы читатель мог сверить пару «сырьё ↔ выход».
    Путь весов — из самой головы (``h["weights"]``), не по метке ``tile{N}``:
    у голов с одинаковым ``tile_size`` метка совпадает.
    """
    wh = raw["image_wh"]
    heads = []
    for h in raw["heads"]:
        wpath = h.get("weights")
        heads.append({
            "label": h["label"],
            "tile_size": int(h["tile_size"]),
            "weight": float(h["weight"]),
            "confidence": float(h["confidence"]),
            "weights": wpath,
            "weights_sha256": weights_sha256(wpath) if wpath else None,
            "detections": [serialize_detection(d, wh) for d in h["detections"]],
        })
    return {
        "schema": RAW_SCHEMA,
        "model": model_id,
        "raw_confidence": float(raw["confidence"]),
        "base_confidence": float(base_confidence),
        "filter_after_merge": bool(raw["filter_after_merge"]),
        "merge_strategy": merge_strategy,
        "iou_threshold": float(iou_threshold),
        "skip_box_thr": float(skip_box_thr),
        "image_wh": [int(wh[0]), int(wh[1])],
        "bbox_format": "xyxy_px",
        "heads_class_ids": raw["heads_class_ids"],
        "merged_class_ids": raw["merged_class_ids"],
        "heads": heads,
        "merged": [serialize_detection(d, wh) for d in raw["merged"]],
        "final": [serialize_detection(d, wh) for d in final],
        "yolo_predicted_sha256": hashlib.sha256(yolo_predicted_bytes).hexdigest(),
        "dense": dense,
    }


def write_payload(path: Path, payload: Dict) -> None:
    """Записать сырьё атомарно (tmp + replace): читатель не увидит половину."""
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, path)
