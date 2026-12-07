"""Layout Task — авто-раскладка графа на холсте 1920x1080.

task_run_layout:
    Вход: graph_validated (координаты растра) -> холст без declust
    (`canvas_input.to_canvas`) -> осевая расстановка -> раздвигание.
    Выход: graph/graph_canvas.json (артефакт GRAPH_CANVAS).

    НЕ МЕНЯЕТ DiagramStatus: операция идёт внутри одного этапа. Состояние —
    стадия ProcessingStage типа LAYOUT, её читает клиент через GET /{uid}/stages.

Запускается диспетчером (`app/services/layout_dispatch.py`) в момент закрытия
контуров и считается, пока оператор работает во вкладке «Привязка подписей».
Полный контекст — docs/planning/AUTO_LAYOUT_INTEGRATION.md, §3.2/§3.3 и Э5.

ДВЕ ЗАЩИТЫ ПЕРЕД ЗАПИСЬЮ, без них задача портит работу оператора:

1. Сверка входа. `task_acks_late` + `task_reject_on_worker_lost` означают, что
   задача, потерянная вместе с воркером, штатно передоставляется брокером и
   допишет результат позже; а `time_limit`, равный дефолтному redis
   visibility_timeout, допускает дубль и вовсе без падения. Поэтому досчитав,
   задача перечитывает graph_validated и сверяет sha-проекцию со своим входом.
   Не сошлось — результат выбрасывается, писать его уже некуда.

2. Флаг operator_saved. Если оператор успел сохранить холст руками, «воскресшая»
   задача не имеет права его затереть. Флаг ставит сервер на POST canvas/save;
   диспетчер снимает его, когда истина сменилась и раскладка считается заново.

Запись атомарная (tmp + os.replace): клиентский автосейв ходит в тот же файл,
а StorageService пишет напрямую, без tmp.
"""

import json
import os
import traceback
from pathlib import Path

from celery.exceptions import SoftTimeLimitExceeded

from app.core import obs
from app.core.errors import ArtifactMissingError
from app.core.logging import get_logger
from worker.celery_app import celery_app
from worker.utils.db_helpers import (
    check_deleted, complete_stage, fail_stage,
)

logger = get_logger(__name__)

# Бюджет времени. Замер на dev-CPU: 936 узлов — 72 с, корпус целиком меньше
# двух минут. План оценивает боевой CPU-only в 2-5 мин, но модели
# «время от размера» нет, а 936 узлов — максимум корпуса. Поэтому лимит взят с
# большим запасом, и он ОБЯЗАН быть перемерян на боевом железе и на синтетике
# крупнее корпуса (gen_synth.py, 2-5 тыс. узлов) — Э5 плана.
LAYOUT_TIME_LIMIT = 1800        # 30 мин: жёсткий предел
LAYOUT_SOFT_TIME_LIMIT = 1500   # 25 мин: мягкий, даёт записать понятный отказ


def _skip_stage(stage, reason: str) -> None:
    """Стадия завершена БЕЗ записи результата — это штатный исход, не отказ.

    Отдельно от complete_stage: гейт вкладки различает «раскладка готова» и
    «раскладка не применилась», и SKIPPED для него значит «жди не её».
    """
    import json as _json
    from datetime import datetime

    from app.models.stage import StageStatus

    if stage is None:
        return
    stage.status = StageStatus.SKIPPED
    stage.completed_at = datetime.utcnow()
    stage.current_step = None
    if stage.started_at:
        stage.duration_seconds = (
            stage.completed_at - stage.started_at).total_seconds()
    stage.metrics_json = _json.dumps({"skipped": reason}, ensure_ascii=False)


def _atomic_write_json(path: Path, payload: str) -> int:
    """Записать JSON атомарно: tmp рядом + os.replace.

    Прецедент в проекте — binding/apply. os.replace (а не Path.rename) потому,
    что rename на Windows падает при существующей цели; на бою Linux, но
    разработка идёт на Windows.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    data = payload.encode("utf-8")
    tmp.write_bytes(data)
    os.replace(tmp, path)
    return len(data)


@celery_app.task(
    bind=True,
    name="worker.tasks.layout.task_run_layout",
    max_retries=0,          # повтор не нужен: диспетчер поставит задачу заново
    time_limit=LAYOUT_TIME_LIMIT,
    soft_time_limit=LAYOUT_SOFT_TIME_LIMIT,
    acks_late=True,
)
def task_run_layout(self, diagram_uid: str, stage_id: int = None,
                    dispatch_sha: str = None):
    """Посчитать раскладку и записать холст.

    stage_id: строка ProcessingStage, созданная диспетчером (он же владеет
        идемпотентностью и revoke). Без неё задача заведёт стадию сама.
    dispatch_sha: sha-проекция графа на момент постановки — только для лога:
        истину задача берёт из файла, который читает сама.
    """
    from copy import deepcopy

    from app.db.session import SessionLocal
    from app.models import Artifact, ArtifactType, Diagram
    from app.models.stage import ProcessingStage, StageStatus, StageType
    from modules.graph.core import canvas_state
    from modules.graph.core.contours_merge import (
        load_validated_contours, merge_validated_contours, stamp_contours,
    )
    from modules.graph.core.layout import LayoutParams, layout
    from modules.graph.core.canvas_input import to_canvas

    storage_path = Path(os.getenv("STORAGE_PATH", "./storage/diagrams"))
    graph_dir = storage_path / str(diagram_uid) / "graph"
    validated_path = graph_dir / "graph_validated.json"
    canvas_path = graph_dir / "graph_canvas.json"

    db = SessionLocal()
    stage = None
    obs.bind(uid=str(diagram_uid), phase="layout", task_id=self.request.id,
             attempt=self.request.retries)

    try:
        diagram = db.query(Diagram).filter(Diagram.uid == diagram_uid).first()
        if not diagram:
            logger.error("Diagram %s not found", diagram_uid)
            return {"status": "not_found"}
        if check_deleted(db, diagram_uid):
            logger.info("Diagram %s is deleted, aborting layout", diagram_uid)
            return {"status": "deleted"}

        if stage_id is not None:
            stage = db.query(ProcessingStage).filter(
                ProcessingStage.id == stage_id).first()
        if stage is not None and stage.status is StageStatus.SKIPPED:
            # Строку уже закрыли (откат листа или новая истина), а revoke задачу
            # в очереди не догнал. Не воскрешаем её в RUNNING и не считаем:
            # на текущую истину диспетчер поставил свою задачу.
            logger.info("[%s] стадия %s закрыта до старта (%s) — раскладка снята",
                        diagram_uid, stage.id, stage.error_message)
            return {"status": "revoked", "diagram_uid": diagram_uid}
        if stage is None:
            from worker.utils.db_helpers import start_stage
            stage = start_stage(db, diagram_uid, StageType.LAYOUT,
                                celery_task_id=self.request.id)
        else:
            stage.celery_task_id = self.request.id
            stage.start()
            db.commit()

        if not validated_path.exists():
            raise ArtifactMissingError(
                f"graph_validated.json not found: {validated_path}",
                stage="layout")

        with obs.step("load_input", logger):
            validated = json.loads(validated_path.read_text(encoding="utf-8"))
            source_sha = canvas_state.graph_projection_sha(validated)
            if dispatch_sha and dispatch_sha != source_sha:
                # Не отказ: истина сменилась между постановкой и стартом, и
                # считать надо по текущей. Сверка перед записью всё равно
                # защитит от гонки.
                logger.info("[%s] истина сменилась после постановки: %s -> %s",
                            diagram_uid, dispatch_sha, source_sha)

            # Ручные SAM2-контуры — на холст (ещё в координатах растра).
            # Влив строго в КОПИЮ: sha-проекция включает segmentation, и штамп
            # ниже обязан считаться от validated, каким он лежит в файле, —
            # иначе холст рождается «устаревшим» (см. contours_merge).
            contour_nodes = load_validated_contours(
                graph_dir.parent / "contours" / "contours_validated.json")
            layout_src = validated
            if contour_nodes:
                layout_src = deepcopy(validated)
                n_merged = merge_validated_contours(layout_src, contour_nodes)
                logger.info("[%s] контуры влиты в холст: %d (выбрано %d)",
                            diagram_uid, n_merged, len(contour_nodes))
            graph, _transform = to_canvas(layout_src)

        with obs.step("compute", logger):
            layout_stages = {}
            graph, stats = layout(graph, LayoutParams(), stages=layout_stages)
            logger.info("[%s] раскладка: дефектов %s -> %s, узлов %d",
                        diagram_uid, stats["defects_before"],
                        stats["defects_after"], len(graph.get("nodes", [])))
            if stats.get("fold_failed"):
                logger.warning("[%s] свёртка %s отказала, холст — штатной "
                               "раскладкой: %s", diagram_uid, stats.get("fold"),
                               stats["fold_failed"])
            elif stats.get("fold"):
                logger.info("[%s] свёртка %s: %.3f с", diagram_uid,
                            stats["fold"], stats.get("t_fold") or 0.0)

        # ─── защита 1: истина не изменилась, пока мы считали ───
        fresh = json.loads(validated_path.read_text(encoding="utf-8"))
        if canvas_state.graph_projection_sha(fresh) != source_sha:
            logger.warning(
                "[%s] graph_validated изменился за время счёта — результат "
                "выброшен без записи", diagram_uid)
            _skip_stage(stage, "источник изменился за время счёта")
            db.commit()
            return {"status": "stale_input", "diagram_uid": diagram_uid}

        # ─── защита 2: оператор правил холст руками ───
        if canvas_path.exists():
            try:
                existing = json.loads(canvas_path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                existing = {}
            if canvas_state.read_state(existing)["operator_saved"]:
                logger.warning(
                    "[%s] холст правился оператором — результат раскладки "
                    "выброшен без записи", diagram_uid)
                _skip_stage(stage, "холст правился оператором")
                db.commit()
                return {"status": "operator_saved", "diagram_uid": diagram_uid}

        # ─── запись ───
        canvas_state.stamp(graph, validated, layout_applied=True)
        stamp_contours(graph, contour_nodes)
        size = _atomic_write_json(
            canvas_path, json.dumps(graph, ensure_ascii=False))

        rel_path = str(canvas_path.relative_to(storage_path))
        old = db.query(Artifact).filter(
            Artifact.diagram_uid == diagram_uid,
            Artifact.artifact_type == ArtifactType.GRAPH_CANVAS,
        ).first()
        if old:
            old.file_path = rel_path
            old.file_size = size
        else:
            db.add(Artifact(
                diagram_uid=diagram_uid,
                artifact_type=ArtifactType.GRAPH_CANVAS,
                file_path=rel_path,
                file_size=size,
                mime_type="application/json",
            ))

        # Холст и его строка артефакта фиксируются ДО расчёта остатка: сбой
        # вспомогательного блока ниже не должен ни откатить их, ни оставить
        # PG-транзакцию в аварийном состоянии перед complete_stage.
        db.commit()


        metrics = {
            "defects_before": stats["defects_before"],
            "defects_after": stats["defects_after"],
            "nodes": len(graph.get("nodes", [])),
            "source_sha": source_sha,
        }
        # свёртка vc4 (docs/AUTO_LAYOUT.md, «Свёртка vc4»): имя, отказ (откат на
        # штатную раскладку) и время — только когда свёртка запрашивалась; при
        # выключенной (fold="" / FOLD=none) набор ключей как до неё (06e1e74)
        if "fold" in stats:
            for k in ("fold", "fold_failed", "t_fold"):
                metrics[k] = stats.get(k)
        complete_stage(stage, metrics)
        db.commit()
        logger.info("[%s] холст записан (%d байт)", diagram_uid, size)
        return {"status": "ok", "diagram_uid": diagram_uid,
                "defects_after": stats["defects_after"]}

    except SoftTimeLimitExceeded:
        # Явный отказ, а не молчаливый таймаут: гейт вкладки читает стадию и
        # обязан показать оператору причину, а не висеть.
        logger.error("[%s] раскладка не уложилась в лимит времени",
                     diagram_uid, exc_info=True)
        db.rollback()
        fail_stage(stage, "Раскладка не уложилась в лимит времени",
                   traceback.format_exc())
        db.commit()
        raise

    except Exception as exc:
        logger.error("[%s] раскладка упала: %s", diagram_uid, exc, exc_info=True)
        db.rollback()
        fail_stage(stage, str(exc)[:500], traceback.format_exc(), exc=exc)
        db.commit()
        raise

    finally:
        db.close()
