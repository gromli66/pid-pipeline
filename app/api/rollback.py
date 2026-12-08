"""
Rollback API — откат диаграммы на предыдущий этап.

POST /api/diagrams/{uid}/rollback?target_status=detected
  → Удаляет артефакты всех этапов ПОСЛЕ target_status
  → Устанавливает статус = target_status
"""

import asyncio
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import select, delete
from sqlalchemy.ext.asyncio import AsyncSession

import logging

from app.db.session import get_async_db
from app.models import Diagram, DiagramStatus, Artifact, ArtifactType
from app.services import sheet_pairs as _sheet_pairs
from app.services.layout_dispatch import dispatch_layout
from app.services.sheet_generation import (
    bump_generation, close_stale_stages, lock_sheet, revoke_stale_tasks,
)

logger = logging.getLogger(__name__)

router = APIRouter()

# Порядок этапов пайплайна
_STAGE_ORDER = [
    DiagramStatus.UPLOADED,
    DiagramStatus.FRAME_CLEANED,        # frame/stamp removal (UI)
    DiagramStatus.DETECTED,
    DiagramStatus.VALIDATED_BBOX,
    DiagramStatus.SKELETONIZED,           # segmentation + skeleton #1
    DiagramStatus.VALIDATED_MASKS,
    DiagramStatus.SKELETONIZED_FINAL,     # skeleton #2 (from validated mask)
    DiagramStatus.DETECTED_JUNCTIONS,     # junction/bridge segmentation
    DiagramStatus.VALIDATED_JUNCTIONS,    # junction/bridge validation (UI)
    DiagramStatus.BUILT,
    DiagramStatus.VALIDATED_GRAPH,
    DiagramStatus.CONTOURS_EXTRACTED,     # SAM2 (parallel, but UX after graph)
    DiagramStatus.CONTOURS_VALIDATED,     # contour review in editor
    DiagramStatus.OCR_COMPLETED,
    DiagramStatus.OCR_BOUND,
    DiagramStatus.COMPLETED,
]

# Какие артефакты принадлежат каждому этапу (создаются НА этом этапе)
_STAGE_ARTIFACTS = {
    DiagramStatus.FRAME_CLEANED: [
        ArtifactType.ORIGINAL_CLEANED,
    ],
    DiagramStatus.DETECTED: [
        ArtifactType.YOLO_PREDICTED,
        ArtifactType.COCO_PREDICTED,
        ArtifactType.DETECTION_OVERLAY,
    ],
    DiagramStatus.VALIDATED_BBOX: [
        ArtifactType.YOLO_VALIDATED,
        ArtifactType.COCO_VALIDATED,
    ],
    DiagramStatus.SKELETONIZED: [
        # Segmentation + Skeleton #1 (combined phase)
        ArtifactType.NODE_MASK,
        ArtifactType.PIPE_MASK,
        ArtifactType.SEGMENTATION_OVERLAY,
        ArtifactType.SKELETON,
        ArtifactType.SKELETON_MASK,
    ],
    DiagramStatus.VALIDATED_MASKS: [
        ArtifactType.PIPE_MASK_VALIDATED,
    ],
    DiagramStatus.SKELETONIZED_FINAL: [
        ArtifactType.SKELETON_FINAL,
        ArtifactType.PIPE_MASK_REFINED,
    ],
    DiagramStatus.DETECTED_JUNCTIONS: [
        ArtifactType.JUNCTION_MASK,
        ArtifactType.BRIDGE_MASK,
        ArtifactType.JUNCTION_POINTS,
    ],
    DiagramStatus.VALIDATED_JUNCTIONS: [
        ArtifactType.JUNCTION_MASK_VALIDATED,
        ArtifactType.BRIDGE_MASK_VALIDATED,
        # Клиент берёт эти точки РАНЬШЕ модельных (`ui/tabs/junction_tab.py`):
        # переживший откат файл показывал центры прошлого поколения (п. 25).
        ArtifactType.JUNCTION_POINTS_VALIDATED,
    ],
    DiagramStatus.BUILT: [
        ArtifactType.GRAPH_JSON,
        ArtifactType.GRAPH_OVERLAY,
    ],
    DiagramStatus.VALIDATED_GRAPH: [
        ArtifactType.GRAPH_VALIDATED,
    ],
    DiagramStatus.CONTOURS_EXTRACTED: [
        ArtifactType.CONTOURS_AUTO,
    ],
    DiagramStatus.CONTOURS_VALIDATED: [
        ArtifactType.CONTOURS_VALIDATED,
    ],
    DiagramStatus.OCR_COMPLETED: [
        ArtifactType.OCR_CLEANED,
        ArtifactType.OCR_RESULT,
        ArtifactType.OCR_BINDING,
    ],
    DiagramStatus.OCR_BOUND: [
        ArtifactType.OCR_VALIDATION,
    ],
    DiagramStatus.COMPLETED: [
        ArtifactType.FXML,
        ArtifactType.PRTX,   # строится из GRAPH_VALIDATED на финале; без отката оставался «готовым»
    ],
}

# ── артефакты «Ручной правки» ────────────────────────────────────────────
#
# Своей стадии в `_STAGE_ORDER` у холста нет (его `done_status` —
# GENERATING_FXML), и раньше он числился за COMPLETED вместе с FXML — то есть
# погибал при ЛЮБОЙ цели отката. Это и есть жалоба фронта 2: оператор вернулся
# на бусину «Привязка подписей», чтобы поправить одну подпись, и потерял часы
# ручной раскладки.
#
# Граница названа явно: возврат НА привязку холст переживает, всё, что глубже,
# — сносит. Основание не вкусовое: при целях раньше `OCR_BOUND` меняется сам
# `graph_validated`, из которого холст производен, а обратно он не
# конвертируется (pretransform необратим — фикс-размеры затирают детекционные,
# declust двигает символы).
_CANVAS_ARTIFACTS = [
    ArtifactType.GRAPH_CANVAS,
    # ЛЕГАСИ (подсветка очагов вырезана 2026-08-02): артефакт больше не
    # производится, но на старых установках лежит рядом с холстом и
    # обязан сноситься вместе с ним.
    ArtifactType.RESIDUAL_DEFECTS,
]

#: Файлы холста на диске. Строка БД и файл сносятся ВМЕСТЕ — см. `purge_artifacts`.
_CANVAS_FILES = ("graph_canvas.json", "residual_defects.json")

#: Файлы на диске по типу артефакта: `(подкаталог, имя)`. Файл сносится ВМЕСТЕ
#: со строкой, иначе он остаётся сиротой: клиент его не покажет (он ходит по
#: БД), а конвейер прочитает ПО ПУТИ.
#:
#: До п. 25 плана работ 17.10 таблица знала четыре типа (холст и контуры), и
#: после отката на диске оставались файлы ещё 26 типов. Часть из них читается
#: по пути: `pipe_mask_refined.png` перекрёстки, граф и контуры берут первым,
#: `points_validated.json` клиент берёт раньше модельных точек, — после отката
#: и пересчёта такой файл приезжал из прошлого поколения.
#:
#: ⛔ Контуры попали сюда возвратом ревизии связки 3+5: блок 5 убрал `graph` из
#: `_PRESERVE_CONTOURS_KEYS` («после пересборки контуры сбрасываются»), но
#: сбросил только СТРОКУ — `contours_validated.json` и `contours_auto.json`
#: оставались лежать, а читают их ТРИ потребителя по пути:
#: `worker/tasks/layout.py` (влив в холст), `app/services/layout_dispatch.py`
#: (sha), `worker/tasks/graph.py` (растровый enrich). Влив идёт по IoU, то есть
#: контуры прошлого поколения молча садились на узлы нового.
#:
#: ⛔ Путь — канонический, из этой таблицы, а НЕ `Artifact.file_path`: строка
#: `ORIGINAL_CLEANED` хранит путь к САМОМУ `original/image.png`
#: (`app/api/frame.py`), и удаление «по пути строки» при откате к загрузке
#: снесло бы лист. Папку `original/` таблица не содержит (заперто тестом).
#:
#: Файлы БЕЗ строки идут с типом своего этапа: отладочный дамп сборки
#: `graph_raw_preprocess.json` — с графом, `visualization.png` — с перекрёстками.
#: Новый выход этапа обязан попасть сюда (или в `_FILES_KEPT_ON_ROLLBACK` с
#: причиной) тем же коммитом — сторож
#: `tests/test_rollback_stage_files.py::test_every_written_file_is_registered`.
_ARTIFACT_FILES = {
    # yolo_raw.json — сырьё детекции (п. 1 плана работ): строки нет, живёт и
    # уходит вместе с yolo_predicted.txt, пару сверяет его yolo_predicted_sha256.
    ArtifactType.YOLO_PREDICTED: (("detection", "yolo_predicted.txt"),
                                  ("detection", "yolo_raw.json")),
    ArtifactType.COCO_PREDICTED: (("detection", "coco_predicted.json"),),
    ArtifactType.YOLO_VALIDATED: (("detection", "yolo_validated.txt"),),
    ArtifactType.COCO_VALIDATED: (("detection", "coco_validated.json"),),
    ArtifactType.NODE_MASK: (("segmentation", "node_mask.png"),),
    ArtifactType.PIPE_MASK: (("segmentation", "pipe_mask.png"),),
    ArtifactType.SEGMENTATION_OVERLAY: (("segmentation", "segmentation_overlay.png"),),
    ArtifactType.SKELETON: (("skeleton", "skeleton.png"),),
    ArtifactType.SKELETON_MASK: (("skeleton", "skeleton_mask.png"),),
    ArtifactType.PIPE_MASK_VALIDATED: (("segmentation", "pipe_mask_validated.png"),),
    ArtifactType.SKELETON_FINAL: (("skeleton", "skeleton_final.png"),),
    ArtifactType.PIPE_MASK_REFINED: (("segmentation", "pipe_mask_refined.png"),),
    ArtifactType.JUNCTION_MASK: (("junction", "junction_mask.png"),
                                 ("junction", "visualization.png")),
    ArtifactType.BRIDGE_MASK: (("junction", "bridge_mask.png"),),
    ArtifactType.JUNCTION_POINTS: (("junction", "points.json"),),
    ArtifactType.JUNCTION_MASK_VALIDATED: (("junction", "junction_mask_validated.png"),),
    ArtifactType.BRIDGE_MASK_VALIDATED: (("junction", "bridge_mask_validated.png"),),
    ArtifactType.JUNCTION_POINTS_VALIDATED: (("junction", "points_validated.json"),),
    ArtifactType.GRAPH_JSON: (("graph", "graph.json"),
                              ("graph", "graph_raw_preprocess.json")),
    ArtifactType.GRAPH_OVERLAY: (("graph", "graph_overlay.png"),),
    ArtifactType.GRAPH_VALIDATED: (("graph", "graph_validated.json"),),
    ArtifactType.GRAPH_CANVAS: (("graph", "graph_canvas.json"),),
    ArtifactType.RESIDUAL_DEFECTS: (("graph", "residual_defects.json"),),
    ArtifactType.CONTOURS_AUTO: (("contours", "contours_auto.json"),),
    ArtifactType.CONTOURS_VALIDATED: (("contours", "contours_validated.json"),),
    ArtifactType.OCR_BINDING: (("ocr_binding", "ocr_binding.json"),),
    ArtifactType.FXML: (("fxml", "diagram.fxml"),),
    ArtifactType.PRTX: (("fxml", "diagram.prtx"),),
}

#: Файлы этапов, которые откат оставляет на диске, хотя их строки снимает.
#: Решение Максима 2026-10-18 «сохранять до п. 27а»: ручной труд и дорогой счёт
#: не должны пропадать без копии, пока не действует правило 27а.3 («текст
#: снимается только откатом к рамке/загрузке или поворотом листа»). Строки
#: уходят как раньше, следующий прогон этапа файл перезапишет; читателей по пути,
#: которые взяли бы его без строки, нет (опись 2026-10-17).
_FILES_KEPT_ON_ROLLBACK = {
    ("contours", "contours_training.json"): "обучающая выгрузка ручных полигонов SAM2 — "
                                            "последняя копия контуров оператора",
    ("ocr", "ocr_result.json"): "распознавание — ~17 мин CPU на лист",
    ("ocr_validation", "ocr_validation.json"): "правки текста оператором",
}

# Ф1-Д.1: снимки «до/после» текущего поколения (`snapshots/<этап>/…`) уходят и
# выживают вместе с файлами своего этапа — владелец назван в
# `app/services/sheet_pairs.py::ROLLBACK_OWNER`. Снимок «до» привязки — копия
# `ocr_result.json` и живёт, как он (до п. 27а).
for _owner, _paths in _sheet_pairs.rollback_files().items():
    _ARTIFACT_FILES[ArtifactType(_owner)] += _paths
_FILES_KEPT_ON_ROLLBACK.update(_sheet_pairs.rollback_kept_files())

#: Папки листа, которые откат не трогает НИКОГДА, — с причиной. Сторож —
#: `tests/test_sheet_pairs.py::test_rollback_keeps_verified_pairs`.
_DIRS_KEPT_ON_ROLLBACK = {
    _sheet_pairs.PAIRS_DIR: "пары «до/после» поколений, отмеченных «проверен полностью» "
                            "(Ф1-Д.1/Ф1-Д.3, Q3 20.10): архива версий нет, это единственная копия",
}

#: Типы, файлы которых откат НЕ сносит, — с причиной.
_NO_FILE_ON_ROLLBACK = {
    ArtifactType.ORIGINAL_IMAGE: "оригинал листа: откат его не удаляет никогда",
    ArtifactType.ORIGINAL_CLEANED: "указывает на сам original/image.png; сырой "
                                   "возвращается из image_raw.png в rollback_diagram",
    ArtifactType.DETECTION_OVERLAY: "не пишется нигде (опись 2026-10-17)",
    ArtifactType.OCR_CLEANED: "не пишется нигде (опись 2026-10-17)",
    ArtifactType.OCR_RESULT: "файл живёт до п. 27а — _FILES_KEPT_ON_ROLLBACK",
    ArtifactType.OCR_VALIDATION: "файл живёт до п. 27а — _FILES_KEPT_ON_ROLLBACK",
}

#: Цель отката, начиная с которой холст переживает возврат.
_CANVAS_SURVIVES_FROM = DiagramStatus.OCR_BOUND


def canvas_dies(target: DiagramStatus) -> bool:
    """Гибнет ли холст при откате до `target` — цель СТРОГО РАНЬШЕ привязки.

    Один предикат на два решения сразу: что удалять и звать ли раскладку
    с `force`. Разъедься они — Н1 аннулировал бы сам себя (см. `rollback_diagram`).
    """
    if target not in _STAGE_ORDER:
        return False
    return _STAGE_ORDER.index(target) < _STAGE_ORDER.index(_CANVAS_SURVIVES_FROM)


# Порядок конвейера для статусов, которых нет в `_STAGE_ORDER`. Промежуточные
# `*ING` — штатные состояния (в `generating_fxml` диаграмма живёт минутами), и
# без их позиции гейт цели пропускал ЛЮБУЮ цель, включая движение ВПЕРЁД.
# Порядок объявления `DiagramStatus` — тот же конвейерный, что и `_STAGE_ORDER`
# (сторож — `test_stage_order_is_a_subsequence_of_the_enum`).
# `ERROR` объявлен последним и позиции в конвейере НЕ означает: из него откат
# разрешён куда угодно, это штатный выход из тупика (`docs/STATUS_MACHINE.md §5`).
_PIPELINE_RANK = {
    status: idx for idx, status in enumerate(DiagramStatus)
    if status is not DiagramStatus.ERROR
}


def _stages_after(target: DiagramStatus) -> list:
    """Этапы ПОСЛЕ target (не включая target)."""
    try:
        idx = _STAGE_ORDER.index(target)
    except ValueError:
        return []
    return _STAGE_ORDER[idx + 1:]


def _artifacts_to_delete(
    target: DiagramStatus,
    preserve_ocr: bool = False,
    preserve_contours: bool = False,
) -> list:
    """Типы артефактов, которые нужно удалить при откате до target.

    Args:
        target: target status to rollback to
        preserve_ocr: if True, keep OCR artifacts even if in stages after target.
            Use when rolling back graph without losing independent OCR results.
        preserve_contours: if True, keep contour artifacts (CONTOURS_AUTO,
            CONTOURS_VALIDATED). SAM2 depends on image + COCO + pipe_mask,
            not on graph — contours survive graph rollback.
    """
    # ⛔ `OCR_BINDING` в этом множестве НЕТ, и это блок 5 (решение Максима
    # 2026-08-25). Флаг `preserve_ocr` носят только кнопки, чья цель отката
    # РАНЬШЕ сборки, — а между сборками не выживают `id` узлов: они порядковые
    # `node_N` от порядка компонент маски (`modules/graph/core/nodes.py`).
    # Привязка держит `binding_map[node_id]`, то есть после пересборки она
    # вешает KKS не на тот элемент. «Сохранить» её означало сохранить ложь.
    #
    # Что при этом ЖИВЁТ и почему:
    #   • OCR_RESULT / OCR_CLEANED — сырые пиксельные блоки, к графу не
    #     привязаны вовсе: распознавание считается параллельно сборке;
    #   • OCR_VALIDATION — правки текстов с ключами `block_N` от ТЕХ ЖЕ сырых
    #     блоков (решение №4 редтима): труд оператора переживает пересборку
    #     легитимно, потому что зависит от блоков, а не от узлов.
    _OCR_ARTIFACTS = {
        ArtifactType.OCR_CLEANED,
        ArtifactType.OCR_RESULT,
        ArtifactType.OCR_VALIDATION,
    }
    _CONTOUR_ARTIFACTS = {
        ArtifactType.CONTOURS_AUTO,
        ArtifactType.CONTOURS_VALIDATED,
    }
    types = []
    for stage in _stages_after(target):
        types.extend(_STAGE_ARTIFACTS.get(stage, []))
    if canvas_dies(target):
        types.extend(_CANVAS_ARTIFACTS)
    if preserve_ocr:
        types = [t for t in types if t not in _OCR_ARTIFACTS]
    if preserve_contours:
        types = [t for t in types if t not in _CONTOUR_ARTIFACTS]
    return types


def unlink_artifact_files(uid: UUID, art_types) -> None:
    """Снести с диска файлы артефактов, чьи строки сняты. Звать ПОСЛЕ коммита.

    Раньше удалялась только строка `Artifact`, а `graph_canvas.json` оставался
    лежать — и вместе с ним флаг `operator_saved`. Задача раскладки читает флаг
    из ФАЙЛА (`worker/tasks/layout.py`) и при нём выбрасывает свой результат:
    откат звал пересчёт с force=True, тот честно считал и молча ничего не писал.

    Тот же счёт у контуров (возврат ревизии связки 3+5), а с п. 25 — у всех
    типов, поэтому перечень — таблица `_ARTIFACT_FILES`: сносится ровно то, чья
    СТРОКА в этом же вызове снимается, — «файл без строки» опаснее удалённого.

    ⛔ Только после `commit` (red-team 17.10): строку откатит транзакция, а файл
    не вернуть. Удаление до коммита при сбое БД оставляло лист со строками и
    статусом, но без файлов — в том числе плодов ручного труда. Сбой удаления
    после коммита оставляет сироту, которую снимет следующий откат.
    """
    from app.services.storage import StorageService
    base = StorageService().base_path / str(uid)
    for art_type in art_types:
        for subdir, name in _ARTIFACT_FILES.get(art_type, ()):
            f = base / subdir / name
            try:
                f.unlink()
                logger.info("rollback %s: снят %s/%s", uid, subdir, name)
            except FileNotFoundError:
                pass
            except OSError as exc:
                logger.warning("rollback %s: %s/%s не удалён (%s)", uid, subdir, name, exc)


async def purge_artifacts(uid: UUID, art_types: list, db) -> int:
    """Снять строки артефактов в открытой транзакции. Вернуть число строк.

    Общая точка для отката по бусине и для переоткрытия валидации CVAT
    (`app/api/cvat.py`), который раньше сносил только строки. Файлы тех же
    типов вызывающий сносит `unlink_artifact_files` ПОСЛЕ своего коммита:
    осиротевший `graph_canvas.json` опаснее удалённого — раскладка читает холст
    С ДИСКА и МИМО строки (`app/services/layout_dispatch.py`), — но файл,
    удалённый до неудавшегося коммита, не вернуть.
    """
    if not art_types:
        return 0
    result = await db.execute(
        delete(Artifact).where(
            Artifact.diagram_uid == uid,
            Artifact.artifact_type.in_(art_types),
        )
    )
    return result.rowcount


@router.post("/{uid}/rollback")
async def rollback_diagram(
    uid: UUID,
    target_status: str = Query(..., description="Target status to rollback to"),
    preserve_ocr: bool = Query(False, description="Keep OCR artifacts when rolling back graph"),
    preserve_contours: bool = Query(False, description="Keep contour artifacts when rolling back graph"),
    db: AsyncSession = Depends(get_async_db),
):
    """
    Откатить диаграмму до указанного этапа.

    Удаляет артефакты всех последующих этапов и устанавливает статус.
    """
    # Валидация target_status
    try:
        target = DiagramStatus(target_status)
    except ValueError:
        raise HTTPException(
            status_code=400,
            detail=f"Invalid target_status: '{target_status}'. "
                   f"Valid: {[s.value for s in _STAGE_ORDER]}",
        )

    if target not in _STAGE_ORDER:
        raise HTTPException(
            status_code=400,
            detail=f"Cannot rollback to '{target_status}' — not a stable stage",
        )

    # Найти диаграмму и взять её строку FOR UPDATE — первым запросом транзакции,
    # до purge: коммит бегущей задачи (сторож читает номер под блокировкой) ждёт
    # нас, а мы — его (ревью Fable круга 3, R1).
    diagram = await lock_sheet(db, uid)
    if not diagram:
        raise HTTPException(status_code=404, detail="Diagram not found")

    # Нельзя откатить вперёд.
    #
    # ⛔ Считать по `_STAGE_ORDER` нельзя: промежуточных `*ING` там нет, и у
    # штатного `generating_fxml` индекс получался -1 — проверка не срабатывала
    # вовсе, проходила ЛЮБАЯ цель, включая движение ВПЕРЁД («откат» из
    # `generating_fxml` в `completed` сносил артефакты и ставил статус готовой
    # схемы). Позицию даёт порядок объявления `DiagramStatus`, для стабильных
    # этапов он тот же, что в `_STAGE_ORDER`.
    current_rank = _PIPELINE_RANK.get(diagram.status)
    if current_rank is not None and _PIPELINE_RANK[target] >= current_rank:
        raise HTTPException(
            status_code=400,
            detail=f"Cannot rollback: current '{diagram.status.value}' "
                   f"is not ahead of target '{target_status}'",
        )

    # Собрать типы артефактов для удаления и снять их строки; файлы — после коммита.
    art_types = _artifacts_to_delete(target, preserve_ocr=preserve_ocr, preserve_contours=preserve_contours)
    deleted_count = await purge_artifacts(uid, art_types, db)

    # Установить статус
    diagram.status = target
    diagram.error_message = None
    diagram.error_stage = None
    # Новое поколение листа (В4): бегущая задача старого поколения свои записи
    # уже не закоммитит. В той же транзакции, что и откат. Её незавершённую
    # стадию закрываем здесь же: свой `fail_stage` она тоже не закоммитит, и
    # строка осталась бы RUNNING навсегда (диспетчер раскладки отвечал бы
    # ALREADY_RUNNING на каждый вызов — ревью road/sw-gen 07.12).
    bump_generation(diagram)
    # Флаги «проверен полностью» слоёв ПОСЛЕ цели — снять (RT16-С16, Q3 20.10);
    # их пары в `pairs/` откат не трогает (`_DIRS_KEPT_ON_ROLLBACK`).
    cleared = _sheet_pairs.clear_verified_after(diagram, target)
    if cleared:
        logger.info("rollback %s -> %s: сняты флаги проверки %s", uid, target.value, cleared)
    stale_reason = f"stopped: rollback to {target.value}"
    stale_tasks = await close_stale_stages(db, uid, stale_reason)
    await db.commit()

    # Диск — только после коммита: строку откатит транзакция, файл не вернуть.
    unlink_artifact_files(uid, art_types)

    # Откат за этап рамки: вернуть сырое изображение в канонический image.png из
    # бэкапа image_raw.png (при очистке мы перезаписали image.png очищенным).
    if ArtifactType.ORIGINAL_CLEANED in art_types:
        import os
        from app.services.storage import StorageService
        orig = StorageService().base_path / str(uid) / "original"
        raw = orig / "image_raw.png"
        canon = orig / "image.png"
        if raw.exists():
            # Переименование вместо copy2+unlink (п. 41): мгновенно и атомарно —
            # без копии сотен МБ в цикле событий и без окна, где image.png
            # недописан. Байты и mtime — те же, что дал бы copy2.
            # ⛔ Инлайн, не `to_thread` (red-team п. 41): между коммитом и
            # восстановлением не должно быть `await` — иначе `/frame/save`
            # того же листа успевает записать очищенное, и мы затираем его сырым.
            # Поэтому и отзыв задач брокера (`revoke_stale_tasks`, сеть до
            # Redis в потоке) стоит НИЖЕ, после диска, а не сразу за коммитом:
            # он остаётся после коммита (поколение уже новое), но не открывает
            # окно между коммитом и восстановлением (ревью Fable R1).
            # ⚠ На Windows `os.replace` падает, если image.png кто-то держит
            # открытым (скачивание); api живёт в Linux-контейнере.
            try:
                os.replace(raw, canon)
            except OSError:
                logger.error("rollback %s: image_raw.png не вернулся в image.png", uid,
                             exc_info=True)
                raise

    if ArtifactType.ORIGINAL_CLEANED in art_types:
        # Откат за рамку меняет пиксели: снимки прежней картинки — прочь (пары
        # `pairs/` живут, их sha картинки — в `verified.json`). В потоке и ПОСЛЕ
        # восстановления image.png: между коммитом и им `await` нельзя (п. 41).
        await asyncio.to_thread(_sheet_pairs.drop_snapshots, uid)

    # Отзыв задач старого поколения — после коммита И после диска (см. выше).
    await asyncio.to_thread(revoke_stale_tasks, stale_tasks, uid, stale_reason)

    # Откат проходит мимо точек запуска раскладки: вернуться можно на бусину
    # привязки, а она ПОСЛЕ контуров, и `complete_contour_validation` второй
    # раз не позовётся. Без этого оператор шёл вперёд и получал в «Ручной
    # правке» pretransform-холст БЕЗ раскладки — молча.
    #
    # ⚠ `force` — ровно тот же предикат, что и гибель холста, и это не
    # совпадение: force снимает `operator_saved`
    # (`app/services/layout_dispatch.py`), после чего воркер через 1-2 минуты
    # перезаписывает сохранённый оператором холст (`worker/tasks/layout.py`).
    # Позови мы force при цели «привязка» — Н1 аннулировался бы собственным
    # пунктом: строку и файл сберегли, а правки всё равно затёрли. Когда холст
    # погиб, force осмыслен: пересчитывать надо всегда, даже если истина не
    # менялась (§3.2). Когда холст жив, диспетчер без force ответит
    # ALREADY_FRESH на свежем, а устаревший пересчитается штатной stale-проверкой.
    # Индекс берём от САМОГО target: он гарантированно в списке (проверено выше).
    layout = None
    if _STAGE_ORDER.index(target) >= _STAGE_ORDER.index(
            DiagramStatus.CONTOURS_VALIDATED):
        layout = await dispatch_layout(uid, db, force=canvas_dies(target))
        logger.info("rollback %s -> %s: раскладка %s", uid, target.value,
                    (layout or {}).get("status"))

    return {
        "status": target.value,
        "deleted_artifacts": deleted_count,
        "uid": str(uid),
        "layout": layout,
    }
