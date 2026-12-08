"""
Project Loader - загрузка конфигурации проектов из YAML файлов.
"""

import logging

import yaml
from pathlib import Path
from typing import Dict, List, Optional
from dataclasses import dataclass, field
from functools import lru_cache

from app.config import settings
from app.services import class_display

logger = logging.getLogger(__name__)

# Порог confidence модели детекции, если ключ выпал из YAML: = боевому значению
# ансамбля (порог после WBF, thermohydraulics.yaml; п. 39). Одно значение для
# dataclass, формата detection.models и legacy-формата yolo:.
DEFAULT_DETECTION_CONFIDENCE = 0.5


@dataclass
class ClassInfo:
    """Информация о классе."""
    id: int
    name: str


@dataclass
class YoloConfig:
    """Конфигурация YOLO модели (legacy, для backward compat)."""
    weights: str
    num_classes: int
    confidence: float
    class_mapping: Dict[int, int]  # YOLO class_id → CVAT category_id


@dataclass
class EnsembleMemberConfig:
    """Одна модель внутри ансамбля (type: ensemble)."""
    weights: str = ""                   # Путь к весам
    tile_size: int = 1280               # Размер тайла, на котором обучена (= SAHI slice)
    weight: float = 1.0                 # Вес модели при слиянии
    sahi_overlap: float = 0.25          # Overlap для SAHI


@dataclass
class DetectionModelConfig:
    """Конфигурация одной модели детекции."""
    name: str = ""                      # Human-readable name (для UI)
    type: str = "yolo"                  # Тип модели: "yolo" | "ensemble"
    weights: str = ""                   # Путь к весам (для type=yolo)
    num_classes: int = 39
    confidence: float = DEFAULT_DETECTION_CONFIDENCE  # Глобальный порог confidence
    class_mapping: Dict[int, int] = field(default_factory=dict)
    description: str = ""               # Описание для UI tooltip
    # TODO: Настроить per-class пороги по результатам валидации.
    #       Ключ — имя класса (str), значение — порог confidence (float).
    #       Классы без записи используют глобальный `confidence`.
    #       Пример: {"strelka": 0.6, "datchik": 0.5}
    per_class_confidence: Dict[str, float] = field(default_factory=dict)
    # Адаптивный ансамбль: per-class веса моделей.
    #   Ключ — class_id (int, в финальной нумерации модели),
    #   значение — {model_label: weight}, где model_label = "tile{tile_size}".
    #   Пусто → обычный WBF с равными весами (текущее поведение).
    per_class_weights: Dict[int, Dict[str, float]] = field(default_factory=dict)
    sahi_slice_size: int = 1280
    sahi_overlap_ratio: float = 0.25
    # ─── Поля ансамбля (type: ensemble) ─────────────────────
    ensemble_models: List[EnsembleMemberConfig] = field(default_factory=list)
    merge_strategy: str = "wbf"         # "wbf" | "nms" | "soft_nms"
    iou_threshold: float = 0.5          # Порог IoU при слиянии боксов
    skip_box_thr: float = 0.01          # Минимальный confidence для WBF
    # Сырьё детекции (п. 1 плана работ): порог прогона голов, например 0.05.
    # Голоса голов, слитый прогон при нём, sha весов и финальный выход с
    # уверенностью пишутся в detection/yolo_raw.json; yolo_predicted.txt и CVAT —
    # побайтно прежние. None (нет ключа) — сырья нет, путь прежний.
    raw_confidence: Optional[float] = None
    # п. 4: боевой порог `confidence` — ПОСЛЕ слияния голов (WBF), а не на
    # каждой голове до него. Головы гоняются при raw_confidence (без него 0.05).
    # Выход меняется намеренно; false (по умолчанию) — прежний выход побайтно.
    filter_after_merge: bool = False
    # п. 3: «плотный лист» — детекций слитого сырья с уверенностью
    # [raw_confidence, confidence) не меньше порога. None — число пишется в
    # метрики этапа, флаг не судится (dense_sheet = null) до калибровки.
    dense_sheet_threshold: Optional[int] = None


@dataclass
class DetectionConfig:
    """Конфигурация детекции (мульти-модель)."""
    default_model: str = "default"
    models: Dict[str, DetectionModelConfig] = field(default_factory=dict)

    def get_model(self, model_id: Optional[str] = None) -> DetectionModelConfig:
        """Получить конфиг модели по ID (None → default)."""
        key = model_id or self.default_model
        if key not in self.models:
            raise ValueError(
                f"Detection model '{key}' not found. "
                f"Available: {list(self.models.keys())}"
            )
        return self.models[key]

    @property
    def model_choices(self) -> List[tuple]:
        """Список (model_id, name, description) для UI."""
        return [
            (mid, m.name or mid, m.description)
            for mid, m in self.models.items()
        ]


@dataclass
class SegmentationConfig:
    """Конфигурация сегментации труб (ensemble из двух моделей)."""
    # ─── Чекпоинты (оба обязательны) ─────────────────────
    weights: str = ""                 # Чекпоинт A: plain UNet++
    weights_b: str = ""               # Чекпоинт B: DualHeadModel

    # ─── Архитектура модели (для одиночной модели) ───
    architecture: str = "UnetPlusPlus"
    encoder_name: str = "efficientnet-b3"
    in_channels: int = 3              # A_600 = 3 (RGB)
    classes: int = 1
    decoder_attention_type: Optional[str] = None

    # ─── Параметры модели ─────────────────────────────────
    dual_head_a: bool = False         # Model A — DualHeadModel?
    dual_head_b: bool = True          # Model B — DualHeadModel?
    ensemble_strategy: str = "or"     # "or" | "and" | "mean" | "weighted_mean"

    # ─── Тайлинг и инференс ───────────────────────────────
    tile_size: int = 1024
    overlap: int = 128
    batch_size: int = 4
    threshold: float = 0.5
    # П. 7 плана работ: закрытые варианты не включаются тихо, если ключ выпал
    # из YAML (TTA — x4 времени на CPU; A_600 обучена на сыром RGB).
    use_tta: bool = False
    binarize: bool = False
    binarize_method: str = "adaptive"

    # ─── Постобработка ────────────────────────────────────
    postprocess: bool = True
    postprocess_config: dict = field(default_factory=lambda: {})

    # ─── Категории для node_mask ──────────────────────────
    # Эталон (pipe_segmentation): исключаются ТОЛЬКО truba и annotation.
    # background включается в node_mask (skeleton_extension продлевает скелет
    # ко всем узлам, graph_module затем исключает background через EXCLUDED_CLASS_IDS).
    pipe_categories: List[str] = field(
        default_factory=lambda: ["truba"]
    )
    # П. 39: умолчание = боевому YAML (background тоже вне node_mask скелета).
    ignore_categories: List[str] = field(
        default_factory=lambda: ["annotation", "background"]
    )


@dataclass
class SkeletonConfig:
    """Конфигурация скелетизации.

    Передаётся как dict в skeleton_extension.process_single_image().
    """
    simple_mode: bool = False
    node_boundary_expansion: int = 1
    trim_length: int = 10
    trim_protection: int = 15
    mask_width: int = 8
    extend_radius: int = 5
    direction_trace_length: int = 5
    max_line_length: int = 600              # п. 39: = боевому YAML
    endpoint_search_radius: int = 5
    endpoint_line_white_tolerance: int = 2
    skeleton_search_radius: int = 5
    skeleton_line_white_tolerance: int = 2
    bfs_max_depth: int = 1000               # п. 39: = боевому YAML
    bfs_iterations: int = 1
    bfs_mask_tolerance: int = 5
    remove_orphans: bool = False
    orphan_trim_length: int = 5
    orphan_touch_distance: int = 3
    # Параметры mask_generation (skeleton → mask)
    mask_thickness: int = 4                 # п. 39: = боевому YAML
    mask_adaptive: bool = True
    mask_min_thickness: int = 2
    mask_max_thickness: int = 40
    mask_prune_spurs: int = 5
    mask_smooth_size: int = 5

    def to_process_config(self) -> dict:
        """Конфиг для skeleton_extension.process_single_image()."""
        return {
            "simple_mode": self.simple_mode,
            "node_boundary_expansion": self.node_boundary_expansion,
            "trim_length": self.trim_length,
            "trim_protection": self.trim_protection,
            "mask_width": self.mask_width,
            "extend_radius": self.extend_radius,
            "direction_trace_length": self.direction_trace_length,
            "max_line_length": self.max_line_length,
            "endpoint_search_radius": self.endpoint_search_radius,
            "endpoint_line_white_tolerance": self.endpoint_line_white_tolerance,
            "skeleton_search_radius": self.skeleton_search_radius,
            "skeleton_line_white_tolerance": self.skeleton_line_white_tolerance,
            "bfs_max_depth": self.bfs_max_depth,
            "bfs_iterations": self.bfs_iterations,
            "bfs_mask_tolerance": self.bfs_mask_tolerance,
            "remove_orphans": self.remove_orphans,
            "orphan_trim_length": self.orphan_trim_length,
            "orphan_touch_distance": self.orphan_touch_distance,
            "debug": False,  # production: без визуализаций
        }


@dataclass
class JunctionSegConfig:
    """Конфигурация CenterNet junction/bridge detection."""
    weights: str = ""
    tile_size: int = 512
    overlap: int = 128
    batch_size: int = 8
    # П. 39: умолчания = боевому YAML (пороги под текущую модель перекрёстков).
    junction_threshold: float = 0.40
    bridge_threshold: float = 0.45
    nms_kernel: int = 3
    square_size: int = 15
    # П. 11 (J-S1): жадный NMS по радиусу (px) внутри головы; 0 = выкл (выход прежний).
    # Включать только после перемера на новой модели перекрёстков (31а.4).
    nms_radius: float = 0


@dataclass
class ContourExtractionConfig:
    """Конфигурация SAM2 contour extraction (Phase 7b)."""
    enabled: bool = False
    checkpoint: str = ""
    base_weights: str = ""
    confidence_threshold: float = 0.85
    snap_dp_eps: float = 0.15
    snap_threshold: float = 0.08
    snap_min_edge: float = 0.03
    skip_classes: list = field(default_factory=list)


@dataclass
class DirectionClassificationConfig:
    """Конфигурация классификатора направления (↑ → ↓ ←).

    Отдельный worker-шаг после валидации детекции: классифицирует направление
    указанных классов и пишет direction/confidence в coco_validated.json.
    """
    enabled: bool = False
    weights: str = ""                       # путь к best.pt (YOLOv8-cls)
    device: str = "cuda"                    # не читается: воркер берёт resolve_device() (п. 39)
    img_size: int = 128                     # должен совпадать с обучением
    pad_frac: float = 0.20                  # паддинг кропа (как extract_crops.py)
    # Имена классов объектов, для которых проставляем направление.
    # napravlenie — треугольник по потоку; nasos/rashodomernaya_shaiba —
    # разворот скина в FXML по направлению. strelka исключена из графа.
    classes: list = field(default_factory=lambda: [
        "napravlenie", "nasos", "rashodomernaya_shaiba",
    ])
    # Ниже этого порога direction записывается, но помечается low_confidence.
    confidence_threshold: float = 0.5


@dataclass
class OcrConfig:
    """Конфигурация OCR из project YAML (Phase B)."""
    enabled: bool = True                  # можно отключить OCR целиком (ocr.enabled: false)
    profile_module: str = ""              # Legacy: importlib module path (пустой = не используется)
    profile_class: str = "KKSProfile"
    profile_path: Optional[str] = None    # 1.x: путь к .py файлу профиля (приоритет над profile_module)
    profile_yaml: Optional[str] = None
    # 2.0: путь к доменному профилю (domain_profile_kks/_cyrillic.yaml), только явный
    domain_profile_path: Optional[str] = None
    no_protection: bool = True
    tile2_size: int = 1536
    tile2_overlap: int = 256
    tile3_size: int = 2560
    tile3_overlap: int = 384
    # П. 20 плана работ: лечение OCR кодом в pipeline_clean (двойники до junk_reason,
    # max_tokens Surya, второй проход по повёрнутому листу). Выкл = прежний выход.
    code_fixes: bool = False


def _stage_enabled(project: str, section: str, data: dict) -> bool:
    """`enabled` этапа, который в бою включён (контуры, направление; п. 39).

    Нет секции или нет ключа `enabled` — этап выключен (`False`), как было до
    п. 39: ошибка здесь роняла бы загрузку всего проекта (500 на API). Если
    секция задана, а ключ выпал или пуст (`enabled:` / `~`), — warning: так
    боевой этап не выключится молча.
    """
    if not data:
        return False
    if data.get("enabled") is None:
        logger.warning(
            "Проект %s: в секции %s нет значения enabled — этап выключен "
            "(задайте %s.enabled: true/false явно)", project, section, section,
        )
        return False
    return _strict_bool(section, "enabled", data["enabled"], False)


def _strict_bool(section: str, key: str, value, default: bool) -> bool:
    """Флаг из YAML — только настоящий bool. Строка "false" в кавычках иначе
    молча превратилась бы в True."""
    if value is None:
        return default
    if not isinstance(value, bool):
        raise ValueError(
            f"{section}.{key}: ожидается true/false без кавычек, получено {value!r}"
        )
    return value


@dataclass
class ProjectConfig:
    """Полная конфигурация проекта из YAML."""
    code: str
    name: str
    cvat_project_name: str
    classes: List[ClassInfo]
    detection: DetectionConfig
    segmentation: SegmentationConfig
    skeleton: SkeletonConfig
    junction_seg: JunctionSegConfig
    contour_extraction: ContourExtractionConfig
    direction_classification: DirectionClassificationConfig
    ocr: OcrConfig
    config_path: str
    save_visualizations: bool = False
    # en_name → отображаемое название класса. Пустой словарь = показывать англ. имена.
    display_labels: Dict[str, str] = field(default_factory=dict)
    # en_name → цвет метки CVAT '#rrggbb'. Пустой словарь = цвет выбирает CVAT.
    class_colors: Dict[str, str] = field(default_factory=dict)

    @property
    def yolo(self) -> DetectionModelConfig:
        """Backward compat: возвращает default модель детекции."""
        return self.detection.get_model()

    @property
    def num_classes(self) -> int:
        return len(self.classes)

    def get_cvat_category_id(self, yolo_class_id: int) -> int:
        """YOLO class_id → CVAT category_id."""
        return self.yolo.class_mapping.get(yolo_class_id, yolo_class_id + 1)

    def get_class_name(self, cvat_category_id: int) -> Optional[str]:
        """CVAT category_id → class name."""
        for cls in self.classes:
            if cls.id == cvat_category_id:
                return cls.name
        return None


class ProjectLoader:
    """Загрузчик конфигураций проектов из YAML."""

    def __init__(self, configs_dir: Optional[Path] = None):
        self.configs_dir = configs_dir or Path(settings.PROJECTS_CONFIG_DIR)
        self._cache: Dict[str, ProjectConfig] = {}

    def _parse_yaml(self, yaml_path: Path) -> ProjectConfig:
        """Парсинг YAML в ProjectConfig."""
        with open(yaml_path, "r", encoding="utf-8") as f:
            data = yaml.safe_load(f)

        project = data.get("project", {})
        project_code = project.get("code", yaml_path.stem)
        cvat = data.get("cvat", {})
        classes_data = data.get("classes", [])
        seg_data = data.get("segmentation", {})
        skel_data = data.get("skeleton", {})
        jseg_data = data.get("junction_seg", {})

        classes = [ClassInfo(id=c["id"], name=c["name"]) for c in classes_data]

        display_labels = data.get("display_labels") or {}
        class_display.validate([c.name for c in classes], display_labels)

        class_colors = data.get("class_colors") or {}
        class_display.validate_colors([c.name for c in classes], class_colors)

        # ─── Detection config (backward compat: yolo → detection.models.default) ───
        detection_data = data.get("detection", {})
        yolo_data = data.get("yolo", {})

        if detection_data and "models" in detection_data:
            # Новый формат: detection.models
            models = {}
            for mid, mdata in detection_data["models"].items():
                models[mid] = DetectionModelConfig(
                    name=mdata.get("name", mid),
                    type=mdata.get("type", "yolo"),
                    weights=mdata.get("weights", ""),
                    num_classes=mdata.get("num_classes", 39),
                    confidence=mdata.get("confidence", DEFAULT_DETECTION_CONFIDENCE),
                    class_mapping={
                        int(k): int(v)
                        for k, v in mdata.get("class_mapping", {}).items()
                    },
                    description=mdata.get("description", ""),
                    per_class_confidence={
                        str(k): float(v)
                        for k, v in mdata.get("per_class_confidence", {}).items()
                    },
                    per_class_weights={
                        int(cls_id): {
                            str(label): float(w) for label, w in model_w.items()
                        }
                        for cls_id, model_w in mdata.get("per_class_weights", {}).items()
                    },
                    sahi_slice_size=mdata.get("sahi_slice_size", 1280),
                    sahi_overlap_ratio=mdata.get("sahi_overlap_ratio", 0.25),
                    ensemble_models=[
                        EnsembleMemberConfig(
                            weights=em.get("weights", ""),
                            tile_size=int(em.get("tile_size", 1280)),
                            weight=float(em.get("weight", 1.0)),
                            sahi_overlap=float(em.get("sahi_overlap", 0.25)),
                        )
                        for em in mdata.get("ensemble_models", [])
                    ],
                    merge_strategy=mdata.get("merge_strategy", "wbf"),
                    iou_threshold=float(mdata.get("iou_threshold", 0.5)),
                    skip_box_thr=float(mdata.get("skip_box_thr", 0.01)),
                    raw_confidence=(
                        float(mdata["raw_confidence"])
                        if mdata.get("raw_confidence") is not None else None
                    ),
                    filter_after_merge=_strict_bool(
                        f"detection.models.{mid}", "filter_after_merge",
                        mdata.get("filter_after_merge"), False,
                    ),
                    dense_sheet_threshold=(
                        int(mdata["dense_sheet_threshold"])
                        if mdata.get("dense_sheet_threshold") is not None else None
                    ),
                )
            detection = DetectionConfig(
                default_model=detection_data.get("default_model", "default"),
                models=models,
            )
        elif yolo_data:
            # Legacy формат: yolo → автоконвертация в detection.models.default
            default_model = DetectionModelConfig(
                name=yolo_data.get("name", "YOLO (default)"),
                type="yolo",
                weights=yolo_data.get("weights", ""),
                num_classes=yolo_data.get("num_classes", 36),
                confidence=yolo_data.get("confidence", DEFAULT_DETECTION_CONFIDENCE),
                class_mapping={
                    int(k): int(v)
                    for k, v in yolo_data.get("class_mapping", {}).items()
                },
                description=yolo_data.get("description", ""),
                per_class_confidence={
                    str(k): float(v)
                    for k, v in yolo_data.get("per_class_confidence", {}).items()
                },
                sahi_slice_size=yolo_data.get("sahi_slice_size", 1280),
                sahi_overlap_ratio=yolo_data.get("sahi_overlap_ratio", 0.25),
            )
            detection = DetectionConfig(
                default_model="default",
                models={"default": default_model},
            )
        else:
            # Нет конфигурации — пустой default
            detection = DetectionConfig(
                default_model="default",
                models={"default": DetectionModelConfig(name="YOLO (default)")},
            )

        segmentation = SegmentationConfig(
            weights=seg_data.get("weights", ""),
            weights_b=seg_data.get("weights_b", ""),
            architecture=seg_data.get("architecture", "UnetPlusPlus"),
            encoder_name=seg_data.get("encoder_name", "efficientnet-b3"),
            in_channels=seg_data.get("in_channels", 3),
            classes=seg_data.get("classes", 1),
            decoder_attention_type=seg_data.get("decoder_attention_type", None),
            dual_head_a=seg_data.get("dual_head_a", False),
            dual_head_b=seg_data.get("dual_head_b", True),
            ensemble_strategy=seg_data.get("ensemble_strategy", "or"),
            tile_size=seg_data.get("tile_size", 1024),
            overlap=seg_data.get("overlap", 128),
            batch_size=seg_data.get("batch_size", 4),
            threshold=seg_data.get("threshold", 0.5),
            use_tta=seg_data.get("use_tta", False),
            binarize=seg_data.get("binarize", False),
            binarize_method=seg_data.get("binarize_method", "adaptive"),
            postprocess=seg_data.get("postprocess", True),
            postprocess_config=seg_data.get("postprocess_config", {}),
            pipe_categories=seg_data.get("pipe_categories", ["truba"]),
            ignore_categories=seg_data.get(
                "ignore_categories", ["annotation", "background"]
            ),
        )

        skeleton = SkeletonConfig(
            simple_mode=skel_data.get("simple_mode", False),
            node_boundary_expansion=skel_data.get("node_boundary_expansion", 1),
            trim_length=skel_data.get("trim_length", 10),
            trim_protection=skel_data.get("trim_protection", 15),
            mask_width=skel_data.get("mask_width", 8),
            extend_radius=skel_data.get("extend_radius", 5),
            direction_trace_length=skel_data.get("direction_trace_length", 5),
            max_line_length=skel_data.get("max_line_length", 600),
            endpoint_search_radius=skel_data.get("endpoint_search_radius", 5),
            endpoint_line_white_tolerance=skel_data.get(
                "endpoint_line_white_tolerance", 2
            ),
            skeleton_search_radius=skel_data.get("skeleton_search_radius", 5),
            skeleton_line_white_tolerance=skel_data.get(
                "skeleton_line_white_tolerance", 2
            ),
            bfs_max_depth=skel_data.get("bfs_max_depth", 1000),
            bfs_iterations=skel_data.get("bfs_iterations", 1),
            bfs_mask_tolerance=skel_data.get("bfs_mask_tolerance", 5),
            remove_orphans=skel_data.get("remove_orphans", False),
            orphan_trim_length=skel_data.get("orphan_trim_length", 5),
            orphan_touch_distance=skel_data.get("orphan_touch_distance", 3),
            mask_thickness=skel_data.get("mask_thickness", 4),
            mask_adaptive=skel_data.get("mask_adaptive", True),
            mask_min_thickness=skel_data.get("mask_min_thickness", 2),
            mask_max_thickness=skel_data.get("mask_max_thickness", 40),
            mask_prune_spurs=skel_data.get("mask_prune_spurs", 5),
            mask_smooth_size=skel_data.get("mask_smooth_size", 5),
        )

        junction_seg = JunctionSegConfig(
            weights=jseg_data.get("weights", ""),
            tile_size=jseg_data.get("tile_size", 512),
            overlap=jseg_data.get("overlap", 128),
            batch_size=jseg_data.get("batch_size", 8),
            junction_threshold=jseg_data.get("junction_threshold", 0.40),
            bridge_threshold=jseg_data.get("bridge_threshold", 0.45),
            nms_kernel=jseg_data.get("nms_kernel", 3),
            square_size=jseg_data.get("square_size", 15),
            nms_radius=jseg_data.get("nms_radius", 0),
        )

        ocr_data = data.get("ocr", {})

        # Профиль — только явный ocr.domain_profile_path. Автопоиска
        # domain_profile.yaml рядом с project YAML больше нет (п. 39): файл был
        # байтовой копией domain_profile_kks.yaml и снят, а подхват по имени
        # тихо менял бы профиль от лишнего файла в каталоге.
        domain_profile_path = ocr_data.get("domain_profile_path", None)

        ocr = OcrConfig(
            enabled=ocr_data.get("enabled", True),
            profile_module=ocr_data.get("profile_module", ""),
            profile_class=ocr_data.get("profile_class", "KKSProfile"),
            profile_path=ocr_data.get("profile_path", None),
            profile_yaml=ocr_data.get("profile_yaml", None),
            domain_profile_path=domain_profile_path,
            no_protection=ocr_data.get("no_protection", True),
            tile2_size=ocr_data.get("tile2_size", 1536),
            tile2_overlap=ocr_data.get("tile2_overlap", 256),
            tile3_size=ocr_data.get("tile3_size", 2560),
            tile3_overlap=ocr_data.get("tile3_overlap", 384),
            code_fixes=_strict_bool("ocr", "code_fixes",
                                    ocr_data.get("code_fixes"), False),
        )

        ce_data = data.get("contour_extraction", {})
        contour_extraction = ContourExtractionConfig(
            enabled=_stage_enabled(project_code, "contour_extraction", ce_data),
            checkpoint=ce_data.get("checkpoint", ""),
            base_weights=ce_data.get("base_weights", ""),
            confidence_threshold=ce_data.get("confidence_threshold", 0.85),
            snap_dp_eps=ce_data.get("snap_dp_eps", 0.15),
            snap_threshold=ce_data.get("snap_threshold", 0.08),
            snap_min_edge=ce_data.get("snap_min_edge", 0.03),
            skip_classes=ce_data.get("skip_classes", []),
        )

        dc_data = data.get("direction_classification", {})
        direction_classification = DirectionClassificationConfig(
            enabled=_stage_enabled(project_code, "direction_classification", dc_data),
            weights=dc_data.get("weights", ""),
            device=dc_data.get("device", "cuda"),
            img_size=dc_data.get("img_size", 128),
            pad_frac=dc_data.get("pad_frac", 0.20),
            classes=dc_data.get(
                "classes",
                ["napravlenie", "nasos", "rashodomernaya_shaiba"],
            ),
            confidence_threshold=dc_data.get("confidence_threshold", 0.5),
        )

        return ProjectConfig(
            code=project_code,
            name=project.get("name", yaml_path.stem),
            cvat_project_name=cvat.get(
                "project_name", f"P&ID {project.get('name', '')}"
            ),
            classes=classes,
            detection=detection,
            segmentation=segmentation,
            skeleton=skeleton,
            junction_seg=junction_seg,
            contour_extraction=contour_extraction,
            direction_classification=direction_classification,
            ocr=ocr,
            config_path=str(yaml_path),
            save_visualizations=project.get("save_visualizations", False),
            display_labels=display_labels,
            class_colors=class_colors,
        )

    def load(self, project_code: str) -> Optional[ProjectConfig]:
        """Загрузить конфигурацию проекта по коду."""
        if project_code in self._cache:
            return self._cache[project_code]

        for ext in [".yaml", ".yml"]:
            # Подпапка: configs/projects/thermohydraulics/thermohydraulics.yaml
            yaml_path = self.configs_dir / project_code / f"{project_code}{ext}"
            if yaml_path.exists():
                config = self._parse_yaml(yaml_path)
                self._cache[project_code] = config
                return config
            # Плоская: configs/projects/thermohydraulics.yaml
            yaml_path = self.configs_dir / f"{project_code}{ext}"
            if yaml_path.exists():
                config = self._parse_yaml(yaml_path)
                self._cache[project_code] = config
                return config

        return None

    def load_all(self) -> List[ProjectConfig]:
        """Загрузить все конфигурации."""
        configs = []
        if not self.configs_dir.exists():
            return configs

        # Плоские файлы
        for yaml_path in self.configs_dir.glob("*.yaml"):
            try:
                config = self._parse_yaml(yaml_path)
                self._cache[config.code] = config
                configs.append(config)
            except Exception as e:
                print(f"Warning: failed to load {yaml_path}: {e}")

        for yaml_path in self.configs_dir.glob("*.yml"):
            if yaml_path.stem not in self._cache:
                try:
                    config = self._parse_yaml(yaml_path)
                    self._cache[config.code] = config
                    configs.append(config)
                except Exception as e:
                    print(f"Warning: failed to load {yaml_path}: {e}")

        # Подпапки: configs/projects/code/code.yaml
        for subdir in self.configs_dir.iterdir():
            if subdir.is_dir() and subdir.name not in self._cache:
                for ext in [".yaml", ".yml"]:
                    yaml_path = subdir / f"{subdir.name}{ext}"
                    if yaml_path.exists():
                        try:
                            config = self._parse_yaml(yaml_path)
                            self._cache[config.code] = config
                            configs.append(config)
                        except Exception as e:
                            print(f"Warning: failed to load {yaml_path}: {e}")
                        break

        return configs

    def list_codes(self) -> List[str]:
        """Список кодов доступных проектов."""
        codes = set()
        if self.configs_dir.exists():
            for p in self.configs_dir.glob("*.yaml"):
                codes.add(p.stem)
            for p in self.configs_dir.glob("*.yml"):
                codes.add(p.stem)
            # Подпапки
            for subdir in self.configs_dir.iterdir():
                if subdir.is_dir():
                    for ext in [".yaml", ".yml"]:
                        if (subdir / f"{subdir.name}{ext}").exists():
                            codes.add(subdir.name)
                            break
        # Исключить kks_config и class_to_kks_config — это не проекты
        codes.discard("kks_config")
        codes.discard("class_to_kks_config")
        return sorted(codes)


@lru_cache()
def get_project_loader() -> ProjectLoader:
    """Глобальный экземпляр ProjectLoader."""
    return ProjectLoader()
