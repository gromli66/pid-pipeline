"""
Ensemble Detector — ансамблевая YOLO-детекция для P&ID Pipeline.

Объединяет предсказания нескольких YOLO моделей, обученных на разных
размерах тайлов (например, 640, 1280, 2048). Каждая модель запускается
через SAHI со своим slice_size, результаты сливаются через WBF
(Weighted Boxes Fusion), NMS или Soft-NMS.

ИДЕЯ:
-----
Разные tile_size дают модели разный "масштаб зрения":
- Мелкие тайлы (640): лучше мелкие объекты
- Средние тайлы (1280): сбалансированный вариант (baseline)
- Крупные тайлы (2048): больше контекста, лучше крупные объекты, меньше FP

ИСПОЛЬЗОВАНИЕ:
-------------
    from modules.yolo_detector import EnsembleDetector

    detector = EnsembleDetector(
        models=[
            {"weights": "exp_640/best.pt",  "tile_size": 640,  "weight": 1.0},
            {"weights": "exp_1280/best.pt", "tile_size": 1280, "weight": 1.0},
            {"weights": "exp_2048/best.pt", "tile_size": 2048, "weight": 1.0},
        ],
        merge_strategy="wbf",
        confidence_threshold=0.5,
    )
    detections = detector.detect(Path("scheme.png"))

Формат детекций на выходе идентичен NodeDetector.detect()
(нормализованные координаты), поэтому вся постобработка
(per_class_confidence, resolve_overlaps, CVAT-экспорт) работает без изменений.
"""

import numpy as np
import cv2
from pathlib import Path
from typing import Dict, List, Optional, Tuple, Union

from modules.pil_limits import apply_pil_pixel_limit
from modules.yolo_detector.detector import NodeDetector
from modules.yolo_detector.preprocessing import binarize_for_yolo
from modules.yolo_detector.config import CLASS_NAMES, REVERSE_REINDEX
from modules.yolo_detector.raw import DEFAULT_RAW_CONFIDENCE

# Наблюдаемость (Волна 3, §9 #7): под-под-шаги COMPUTE ансамбля видимы в логах.
# `obs.step` — тонкий лог-примитив без ML-зависимостей; связность modules→app.core
# осознанная (детектор всегда исполняется внутри worker'а, app на PYTHONPATH).
from app.core.logging import get_logger
from app.core.obs import step
from app.core.errors import ConfigError, InferenceError, PipelineError

logger = get_logger(__name__)


def _sahi_slices_ndarray_without_copy(read_image_as_pil) -> bool:
    """sahi >= 0.12: slice_image читает ndarray через ``return_arr=True`` — без копии.

    В sahi 0.11.x (прод, worker.lock.txt) параметра нет: slice_image всегда
    строит PIL-образ (``Image.fromarray`` — копия) и ``np.asarray`` от него.
    """
    import inspect

    try:
        return "return_arr" in inspect.signature(read_image_as_pil).parameters
    except (TypeError, ValueError) as exc:
        logger.warning("ensemble: сигнатура sahi read_image_as_pil не читается (%s) — "
                       "считаем sahi 0.11 (общий PIL-образ)", exc)
        return False


def _copy_dets(dets: List[Dict]) -> List[Dict]:
    """Копия детекций с собственным списком ``bbox`` (сырьё не делит его с боевой)."""
    out = []
    for d in dets:
        c = dict(d)
        if c.get("bbox") is not None:
            c["bbox"] = list(c["bbox"])
        out.append(c)
    return out


def _add_bbox(dets: List[Dict], img_width: int, img_height: int) -> None:
    """Проставить ``bbox`` = [x1, y1, x2, y2] в пикселях: x по ширине, y по высоте."""
    for det in dets:
        x1 = (det["x_center"] - det["width"] / 2) * img_width
        y1 = (det["y_center"] - det["height"] / 2) * img_height
        x2 = (det["x_center"] + det["width"] / 2) * img_width
        y2 = (det["y_center"] + det["height"] / 2) * img_height
        det["bbox"] = [float(x1), float(y1), float(x2), float(y2)]


class EnsembleDetector:
    """
    Ансамблевый детектор, объединяющий несколько YOLO моделей.

    Каждая модель обучена на тайлах своего размера и запускается
    через SAHI с соответствующим slice_size.

    Attributes:
        models_config: Конфигурации моделей [{weights, tile_size, weight}]
        merge_strategy: Стратегия объединения ("wbf", "nms", "soft_nms")
        iou_threshold: Порог IoU для слияния боксов
        confidence_threshold: Порог уверенности после слияния
        skip_box_thr: Порог для WBF (боксы ниже отбрасываются)
    """

    def __init__(
        self,
        models: List[Dict],
        merge_strategy: str = "wbf",
        iou_threshold: float = 0.5,
        confidence_threshold: float = 0.5,
        skip_box_thr: float = 0.01,
        device: str = "cuda",
        class_names: Optional[Dict[int, str]] = None,
        reverse_reindex: Optional[Dict[int, int]] = None,
        per_class_weights: Optional[Dict[int, Dict[str, float]]] = None,
        raw_confidence: Optional[float] = None,
        filter_after_merge: bool = False,
    ):
        """
        Args:
            models: Список моделей, каждая — словарь:
                - weights (str|Path): путь к весам
                - tile_size (int): размер тайла, на котором обучена модель
                - weight (float): вес модели в ансамбле (default 1.0)
                - confidence (float): порог conf этой модели (default общий)
                - sahi_overlap (float): overlap для SAHI (default 0.25)
            merge_strategy: "wbf" | "nms" | "soft_nms"
            iou_threshold: Порог IoU для слияния
            confidence_threshold: Порог уверенности после слияния
            skip_box_thr: Минимальный confidence для WBF
            device: Устройство для инференса ("cuda", "cpu")
            class_names: Маппинг id → имя класса (default: из config)
            reverse_reindex: Обратная переиндексация классов (default: из config)
            per_class_weights: Адаптивный ансамбль — per-class веса моделей.
                {class_id: {model_label: weight}}, где model_label = "tile{tile_size}".
                class_id — в финальной нумерации модели (ДО reverse_reindex).
                None/пусто → обычный WBF с равными весами (текущее поведение).
                Активируется только при merge_strategy="wbf".
            raw_confidence: Сырьё этапа (п. 1 плана работ): головы гоняются при
                этом пороге (например 0.05), их голоса и слитый прогон при нём же
                кладутся в ``self.last_raw``. Боевой выход считается из голосов,
                отфильтрованных своим порогом головы (строго ``>``, как
                ``conf_thres`` ultralytics: ``nms.py`` режет ``> conf_thres``,
                SAHI поверх не фильтрует). NMS ultralytics (torchvision) и NMS
                SAHI (``postprocess_type="NMS"``) жадные по уверенности: бокс ниже
                порога не гасит бокс выше, ``max_det`` оставляет старшие — значит,
                это тот же прогон, что при боевом пороге. Оговорка — лимит времени
                NMS ultralytics (``time_limit``) на CPU при тысячах кандидатов
                (SWARM_REPORT, риск). None или порог не ниже боевого — прежний
                путь, ``last_raw`` = None.
            filter_after_merge: п. 4 плана работ — боевой порог ПОСЛЕ слияния
                голов: головы гоняются при сыром пороге (``raw_confidence``, без
                него ``DEFAULT_RAW_CONFIDENCE`` = 0.05), в WBF идут все голоса,
                порог ``confidence_threshold`` режет уже слитые боксы. Выход
                меняется намеренно; False — прежний путь побайтно.
        """
        self.models_config = []
        for m in models:
            self.models_config.append({
                "weights": Path(m["weights"]),
                "tile_size": int(m.get("tile_size", 1280)),
                "weight": float(m.get("weight", 1.0)),
                "confidence": float(m.get("confidence", confidence_threshold)),
                "sahi_overlap": float(m.get("sahi_overlap", 0.25)),
            })

        self.merge_strategy = merge_strategy
        self.iou_threshold = iou_threshold
        self.confidence_threshold = confidence_threshold
        self.skip_box_thr = skip_box_thr
        self.device = device
        self.class_names = class_names if class_names is not None else CLASS_NAMES
        self.reverse_reindex = (
            reverse_reindex if reverse_reindex is not None else REVERSE_REINDEX
        )
        self.per_class_weights = per_class_weights or {}
        self.filter_after_merge = bool(filter_after_merge)
        if raw_confidence is not None:
            self.raw_confidence: Optional[float] = float(raw_confidence)
        elif self.filter_after_merge:
            self.raw_confidence = DEFAULT_RAW_CONFIDENCE
        else:
            self.raw_confidence = None
        # Сырьё последнего detect(): {"heads": [...], "merged": [...]} или None
        self.last_raw: Optional[Dict] = None
        # Метки моделей для адаптивных весов: "tile640", "tile1280", ...
        self.model_labels = [f"tile{cfg['tile_size']}" for cfg in self.models_config]

        # Ленивая загрузка детекторов
        self._detectors = None

    def _load_detectors(self) -> None:
        """Инициализировать детекторы всех моделей."""
        if self._detectors is not None:
            return

        self._detectors = []
        for cfg in self.models_config:
            detector = NodeDetector(
                weights=cfg["weights"],
                confidence=self._inference_confidence(cfg),
                iou_threshold=self.iou_threshold,
                device=self.device,
                use_sahi=True,
                sahi_slice_size=cfg["tile_size"],
                sahi_overlap_ratio=cfg["sahi_overlap"],
                apply_preprocessing=False,  # бинаризация делается один раз в detect()
                class_names=self.class_names,
                reverse_reindex=self.reverse_reindex,
            )
            self._detectors.append((detector, cfg))

    def _raw_active(self, cfg: Dict) -> bool:
        """Гонять ли эту голову при сыром пороге (он задан и ниже боевого)."""
        return self.raw_confidence is not None and self.raw_confidence < cfg["confidence"]

    def _inference_confidence(self, cfg: Dict) -> float:
        return self.raw_confidence if self._raw_active(cfg) else cfg["confidence"]

    # ------------------------------------------------------------------
    # Конвертация детекций <-> массивы для ensemble_boxes
    # ------------------------------------------------------------------

    def _detections_to_arrays(
        self,
        all_model_detections: List[Tuple[List[Dict], float]],
    ) -> Tuple[List[np.ndarray], List[np.ndarray], List[np.ndarray], List[float]]:
        """
        Конвертировать детекции в формат для WBF/NMS.

        Returns:
            boxes_list: [array(N,4)] — нормализованные [x1, y1, x2, y2]
            scores_list: [array(N,)]
            labels_list: [array(N,)]
            weights: веса моделей
        """
        boxes_list, scores_list, labels_list, weights = [], [], [], []

        for detections, model_weight in all_model_detections:
            if not detections:
                boxes_list.append(np.empty((0, 4), dtype=np.float32))
                scores_list.append(np.empty(0, dtype=np.float32))
                labels_list.append(np.empty(0, dtype=np.int32))
                weights.append(model_weight)
                continue

            boxes, scores, labels = [], [], []
            for det in detections:
                xc, yc = det["x_center"], det["y_center"]
                w, h = det["width"], det["height"]
                boxes.append([
                    max(0.0, xc - w / 2),
                    max(0.0, yc - h / 2),
                    min(1.0, xc + w / 2),
                    min(1.0, yc + h / 2),
                ])
                scores.append(det.get("confidence", 1.0))
                labels.append(det["class_id"])

            boxes_list.append(np.array(boxes, dtype=np.float32))
            scores_list.append(np.array(scores, dtype=np.float32))
            labels_list.append(np.array(labels, dtype=np.int32))
            weights.append(model_weight)

        return boxes_list, scores_list, labels_list, weights

    def _arrays_to_detections(
        self,
        boxes: np.ndarray,
        scores: np.ndarray,
        labels: np.ndarray,
        thr: Optional[float] = None,
    ) -> List[Dict]:
        """Конвертировать массивы обратно в список детекций (порог — ``thr``,
        по умолчанию боевой ``confidence_threshold``)."""
        thr = self.confidence_threshold if thr is None else thr
        detections = []
        for i in range(len(boxes)):
            if scores[i] < thr:
                continue

            x1, y1, x2, y2 = boxes[i]
            class_id = int(labels[i])
            detections.append({
                "class_id": class_id,
                "class_name": self.class_names.get(class_id, f"class_{class_id}"),
                "x_center": float((x1 + x2) / 2),
                "y_center": float((y1 + y2) / 2),
                "width": float(x2 - x1),
                "height": float(y2 - y1),
                "confidence": float(scores[i]),
            })
        return detections

    # ------------------------------------------------------------------
    # Стратегии слияния
    # ------------------------------------------------------------------

    def _merge_wbf(self, boxes_list, scores_list, labels_list, weights, thr=None) -> List[Dict]:
        """
        Weighted Boxes Fusion: усредняет координаты боксов с весами
        вместо выбора одного лучшего — точнее локализация.
        """
        from ensemble_boxes import weighted_boxes_fusion

        if all(len(b) == 0 for b in boxes_list):
            return []

        fused_boxes, fused_scores, fused_labels = weighted_boxes_fusion(
            boxes_list,
            scores_list,
            labels_list,
            weights=weights,
            iou_thr=self.iou_threshold,
            skip_box_thr=self.skip_box_thr,
            conf_type="avg",
        )
        return self._arrays_to_detections(fused_boxes, fused_scores, fused_labels, thr)

    def _merge_wbf_adaptive(self, boxes_list, scores_list, labels_list, weights, thr=None) -> List[Dict]:
        """
        Адаптивный WBF: для каждого класса своё слияние с per-class весами моделей.

        Запускает WBF отдельно по каждому классу, подставляя веса из
        self.per_class_weights[class_id] = {model_label: weight}. Классы без
        записи используют общие веса моделей (`weights`). Эквивалентно обычному
        WBF, если все per-class веса равны общим.
        """
        from ensemble_boxes import weighted_boxes_fusion

        if all(len(b) == 0 for b in boxes_list):
            return []

        # Все классы, присутствующие в предсказаниях
        present_classes = set()
        for labels in labels_list:
            present_classes.update(int(c) for c in labels.tolist())

        agg_boxes, agg_scores, agg_labels = [], [], []

        for cls_id in present_classes:
            # Веса моделей для этого класса (default — общие веса)
            if cls_id in self.per_class_weights:
                cls_weights = [
                    float(self.per_class_weights[cls_id].get(label, w))
                    for label, w in zip(self.model_labels, weights)
                ]
            else:
                cls_weights = list(weights)

            # Боксы только этого класса из каждой модели
            cls_boxes, cls_scores, cls_labels = [], [], []
            for boxes, scores, labels in zip(boxes_list, scores_list, labels_list):
                mask = labels == cls_id
                if mask.any():
                    cls_boxes.append(boxes[mask])
                    cls_scores.append(scores[mask])
                    cls_labels.append(labels[mask])
                else:
                    cls_boxes.append(np.empty((0, 4), dtype=np.float32))
                    cls_scores.append(np.empty(0, dtype=np.float32))
                    cls_labels.append(np.empty(0, dtype=np.int32))

            if all(len(b) == 0 for b in cls_boxes):
                continue

            fb, fs, fl = weighted_boxes_fusion(
                cls_boxes, cls_scores, cls_labels,
                weights=cls_weights,
                iou_thr=self.iou_threshold,
                skip_box_thr=self.skip_box_thr,
                conf_type="avg",
            )
            agg_boxes.append(fb)
            agg_scores.append(fs)
            agg_labels.append(fl)

        if not agg_boxes:
            return []

        return self._arrays_to_detections(
            np.concatenate(agg_boxes, axis=0),
            np.concatenate(agg_scores, axis=0),
            np.concatenate(agg_labels, axis=0),
            thr,
        )

    def _merge_nms(self, boxes_list, scores_list, labels_list, weights, thr=None) -> List[Dict]:
        """NMS: из перекрывающихся боксов остаётся бокс с max confidence."""
        from ensemble_boxes import nms

        if all(len(b) == 0 for b in boxes_list):
            return []

        weighted_scores = [s * w for s, w in zip(scores_list, weights)]
        merged_boxes, merged_scores, merged_labels = nms(
            boxes_list, weighted_scores, labels_list, iou_thr=self.iou_threshold
        )
        return self._arrays_to_detections(merged_boxes, merged_scores, merged_labels, thr)

    def _merge_soft_nms(self, boxes_list, scores_list, labels_list, weights, thr=None) -> List[Dict]:
        """Soft-NMS: вместо удаления перекрывающихся боксов снижает их confidence."""
        from ensemble_boxes import soft_nms

        if all(len(b) == 0 for b in boxes_list):
            return []

        weighted_scores = [s * w for s, w in zip(scores_list, weights)]
        merged_boxes, merged_scores, merged_labels = soft_nms(
            boxes_list,
            weighted_scores,
            labels_list,
            iou_thr=self.iou_threshold,
            sigma=0.5,
            thresh=self.skip_box_thr,
        )
        return self._arrays_to_detections(merged_boxes, merged_scores, merged_labels, thr)

    # ------------------------------------------------------------------
    # Детекция
    # ------------------------------------------------------------------

    def _apply_reverse_reindex(self, detections: List[Dict]) -> List[Dict]:
        """Обратная переиндексация классов (финальные 34..38 → сырые 35, 37, 38, 40, 41).

        Меняется только номер; имя — класса, который увидела модель, то есть
        по финальному id (``class_names`` — карта выхода модели). Раньше имя
        брали по сырому id, и ``unknow`` назывался ``napravlenie`` (п. 2 плана).
        """
        if not self.reverse_reindex:
            return detections

        for det in detections:
            class_id = det["class_id"]
            if class_id in self.reverse_reindex:
                det["class_id"] = self.reverse_reindex[class_id]
                det["class_name"] = self.class_names.get(class_id, f"class_{class_id}")
        return detections

    def _shared_frame(self, img: np.ndarray, img_width: int, img_height: int):
        """Один PIL-образ кадра на все модели ансамбля (п. 46 плана работ).

        Раньше каждая модель делала ``.copy()`` кадра (NodeDetector.detect), а
        SAHI — свой ``Image.fromarray`` (sahi 0.11.x, slice_image). Теперь образ
        строится один раз ТОЙ ЖЕ функцией SAHI (``read_image_as_pil``), что и
        внутри ``get_sliced_prediction`` → модели видят те же байты.

        Возвращает ``img`` как есть (старый путь «ndarray в каждую модель»), если:
        - не все детекторы — SAHI без предобработки (в ансамбле так не бывает,
          но NodeDetector можно подменить);
        - SAHI не смог собрать образ (float-кадр и т.п.) — тогда та же ошибка
          случится внутри ``detector.detect`` и станет InferenceError, как было;
        - размер образа не совпал с кадром (транспонирование CHW в новых sahi) —
          нормировка координат шла по форме ndarray, её и держим;
        - sahi >= 0.12 (``read_image_as_pil(..., return_arr=)``): там slice_image
          режет ndarray БЕЗ копии, а PIL-образ, наоборот, заставил бы его
          скопировать (+2 листа на модель, замер MEASUREMENTS §153). ndarray
          уходит в NodeDetector, тот отдаёт SAHI read-only вид — 0 копий.
        """
        if not all(isinstance(d, NodeDetector) and d.use_sahi and not d.apply_preprocessing
                   for d, _ in self._detectors):
            return img
        from sahi.utils.cv import read_image_as_pil

        if _sahi_slices_ndarray_without_copy(read_image_as_pil):
            return img

        try:
            frame = read_image_as_pil(img)
        except Exception as exc:  # noqa: BLE001 — откат на старый путь, ошибка всплывёт в detect
            logger.warning(
                "ensemble: общий PIL-образ кадра не собран (shape=%s dtype=%s): %s — "
                "кадр уходит в модели как ndarray (старый путь п. 46)",
                getattr(img, "shape", None), getattr(img, "dtype", None), exc,
            )
            return img
        finally:
            # SAHI ставит PIL `MAX_IMAGE_PIXELS = None` на весь процесс —
            # потолок п. 51 (modules/pil_limits.py) вернуть.
            apply_pil_pixel_limit()
        if tuple(frame.size) != (img_width, img_height):
            logger.warning(
                "ensemble: PIL-образ %s не совпал с кадром %dx%d — кадр уходит в "
                "модели как ndarray (старый путь п. 46)",
                frame.size, img_width, img_height,
            )
            return img
        return frame

    def detect(
        self,
        image: Union[str, Path, np.ndarray],
        apply_grayscale: bool = True,
        apply_reverse_mapping: bool = True,
        return_per_model: bool = False,
    ) -> Union[List[Dict], Tuple[List[Dict], List[List[Dict]]]]:
        """
        Ансамблевая детекция на одном изображении.

        1. Бинаризация изображения (один раз для всех моделей)
        2. Каждая модель делает детекцию через SAHI со своим tile_size
        3. Результаты объединяются через WBF/NMS/Soft-NMS
        4. Финальный порог confidence + обратная переиндексация

        Args:
            image: Путь к изображению или numpy array (BGR)
            apply_grayscale: Бинаризовать изображение (как при обучении)
            apply_reverse_mapping: Применять обратную переиндексацию классов
            return_per_model: Также вернуть детекции каждой модели отдельно

        Returns:
            Список объединённых детекций (нормализованные координаты);
            при return_per_model=True — (объединённые, [по моделям]).
        """
        self._load_detectors()

        # Подготовить изображение ОДИН раз (не 3 раза на модель)
        if isinstance(image, (str, Path)):
            if apply_grayscale:
                img = binarize_for_yolo(Path(image), method="full")
            else:
                img = cv2.imread(str(image))
                if img is None:
                    raise ValueError(f"Не удалось загрузить: {image}")
        else:
            img = binarize_for_yolo(image) if apply_grayscale else image

        img_height, img_width = img.shape[:2]
        frame = self._shared_frame(img, img_width, img_height)
        if frame is not img and img is not image:
            # свой бинаризованный кадр дальше не нужен — только PIL-образ
            del img

        # Собрать детекции от всех моделей
        all_model_detections = []
        per_model_results = []
        raw_heads: List[List[Dict]] = []  # голоса при сыром пороге (п. 1)
        raw_weights: List[float] = []
        raw_on = any(self._raw_active(cfg) for _d, cfg in self._detectors)
        self.last_raw = None
        for detector, cfg in self._detectors:
            # Под-под-шаг COMPUTE: инференс одной модели ансамбля (SAHI tiling+
            # inference внутри одного вызова get_sliced_prediction). Логируем
            # границы → на CPU видно движение по моделям (RUNBOOK §9 #7);
            # неожиданный сбой → InferenceError с проставленным step.
            with step("inference", logger, model=f"tile{cfg['tile_size']}",
                      tile=cfg["tile_size"], weight=cfg["weight"]):
                try:
                    dets = detector.detect(
                        frame,
                        return_absolute=False,
                        apply_reverse_mapping=False,  # reverse mapping после слияния
                    )
                except PipelineError:
                    raise
                except Exception as exc:
                    raise InferenceError(
                        f"inference failed (tile={cfg['tile_size']})",
                        step="inference", cause=exc,
                    ) from exc
            fused_input = dets
            if raw_on:
                # Сырьё — глубокие копии: боевая ветка дальше мутирует словари
                # (bbox, переиндексация), сырьё от этого не меняется.
                raw_heads.append(_copy_dets(dets))
                raw_weights.append(cfg["weight"])
                if self._raw_active(cfg):
                    # Строго `>`: так режет conf_thres ultralytics (nms.py),
                    # SAHI поверх не фильтрует — это выход головы при её пороге.
                    dets = [d for d in dets if d.get("confidence", 1.0) > cfg["confidence"]]
                # п. 4: в слияние идут ВСЕ голоса сырого прогона, порог — после
                fused_input = raw_heads[-1] if self.filter_after_merge else dets
            all_model_detections.append((fused_input, cfg["weight"]))
            per_model_results.append(dets)

        # Слияние
        boxes_list, scores_list, labels_list, weights = self._detections_to_arrays(
            all_model_detections
        )

        # Под-под-шаг COMPUTE: слияние предсказаний моделей (WBF/NMS/Soft-NMS).
        with step("fusion", logger, strategy=self.merge_strategy,
                  n_models=len(self._detectors)):
            merge_fn = {
                "wbf": self._merge_wbf,
                "nms": self._merge_nms,
                "soft_nms": self._merge_soft_nms,
            }
            if self.merge_strategy not in merge_fn:
                raise ConfigError(
                    f"Неизвестная стратегия: {self.merge_strategy}. "
                    f"Доступные: {list(merge_fn.keys())}",
                    step="fusion",
                )

            def _fuse(b, s_, l_, w_, thr=None):
                # Адаптивный per-class WBF, если заданы per-class веса (только для wbf)
                if self.merge_strategy == "wbf" and self.per_class_weights:
                    return self._merge_wbf_adaptive(b, s_, l_, w_, thr=thr)
                return merge_fn[self.merge_strategy](b, s_, l_, w_, thr=thr)

            raw_merged: List[Dict] = []
            if raw_on and self.filter_after_merge:
                # п. 4: одно слияние всех голосов при сыром пороге; боевой выход —
                # его же боксы с порогом после слияния (сравнение то же, что в
                # _arrays_to_detections: отбрасывается `score < порога`).
                raw_merged = _fuse(boxes_list, scores_list, labels_list, weights,
                                   thr=self.raw_confidence)
                merged = [
                    dict(d) for d in raw_merged
                    if not d["confidence"] < self.confidence_threshold
                ]
            else:
                merged = _fuse(boxes_list, scores_list, labels_list, weights)
                if raw_on:
                    # Слитый прогон при сыром пороге — той же стратегией, на сырьё
                    rb, rs, rl, rw = self._detections_to_arrays(
                        list(zip(raw_heads, raw_weights))
                    )
                    raw_merged = _fuse(rb, rs, rl, rw, thr=self.raw_confidence)

        # Добавить bbox в абсолютных координатах [x1, y1, x2, y2] (x — по ширине)
        # (его проставляет одиночный NodeDetector; нужен resolve_overlaps и др.)
        # img_width/img_height посчитаны до общего PIL-образа (П46: `img` к этому
        # месту уже может быть удалён) — тот же размер кадра.
        _add_bbox(merged, img_width, img_height)

        # Обратная переиндексация
        if apply_reverse_mapping:
            merged = self._apply_reverse_reindex(merged)
            per_model_results = [
                self._apply_reverse_reindex(dets) for dets in per_model_results
            ]

        if raw_on:
            # Голоса — в нумерации модели (до переиндексации: на ней per_class_weights
            # и реплей слияния); слитый прогон — в нумерации выхода, как yolo_predicted.
            raw_merged = _copy_dets(raw_merged)
            _add_bbox(raw_merged, img_width, img_height)
            if apply_reverse_mapping:
                raw_merged = self._apply_reverse_reindex(raw_merged)
            self.last_raw = {
                "confidence": self.raw_confidence,
                "filter_after_merge": self.filter_after_merge,
                "image_wh": [int(img_width), int(img_height)],
                "heads": [
                    {"label": f"tile{cfg['tile_size']}", "tile_size": cfg["tile_size"],
                     "weight": cfg["weight"], "confidence": cfg["confidence"],
                     "weights": str(cfg["weights"]), "detections": h}
                    for h, (_d, cfg) in zip(raw_heads, self._detectors)
                ],
                "heads_class_ids": "model",
                "merged": raw_merged,
                "merged_class_ids": "output" if apply_reverse_mapping else "model",
            }

        if return_per_model:
            return merged, per_model_results
        return merged

    def get_model_info(self) -> List[Dict]:
        """Информация о моделях в ансамбле (для логов/отладки)."""
        return [
            {
                "weights": str(cfg["weights"]),
                "tile_size": cfg["tile_size"],
                "weight": cfg["weight"],
                "confidence": cfg["confidence"],
                "sahi_overlap": cfg["sahi_overlap"],
            }
            for cfg in self.models_config
        ]
