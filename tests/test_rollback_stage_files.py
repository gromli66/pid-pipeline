# -*- coding: utf-8 -*-
"""Откат снимает ФАЙЛЫ этапов, а не только строки (п. 25 плана работ 17.10, Ф3).

До пункта откат удалял строки `Artifact` у 30 типов, а файлы — только у четырёх
(`_ORPHAN_FILES`: холст и контуры). Остальное лежало на диске без строки, и часть
читается ПО ПУТИ: `pipe_mask_refined.png` берут первым перекрёстки, граф и контуры,
`points_validated.json` клиент берёт раньше модельных точек. После отката и
пересчёта такой файл приезжал из прошлого поколения. Типы `JUNCTION_POINTS`,
`JUNCTION_POINTS_VALIDATED` и `PRTX` откат не трогал вовсе.

Что судится:
  * таблица файлов покрывает каждый `ArtifactType` (или называет причину, почему нет);
  * каждое имя файла, которое код сервера пишет в хранилище, в таблице есть;
  * откат к любой цели снимает файлы этапов ПОСЛЕ неё и не трогает остальные;
  * `original/` откат не удаляет никогда: строка `ORIGINAL_CLEANED` указывает на
    сам `original/image.png`, и удаление «по пути строки» снесло бы лист.

Ожидания — независимые литералы, снятые чтением кода (опись писателей 17.10),
а не вычисленные из проверяемых таблиц.
"""
import ast
import asyncio
import pathlib
import re

import pytest

import app.api.rollback as rollback_api
import app.services.storage as storage_mod
from app.models import ArtifactType

from tests.test_rollback_endpoint import FakeDB, UID, _diagram, _rollback, layout  # noqa: F401

REPO = pathlib.Path(__file__).resolve().parents[1]

# Файлы каждого этапа на диске, как их пишет код (опись 17.10: писатели в
# `worker/tasks/*`, `app/api/*`, `modules/graph/core/builder.py`). Холст — отдельно:
# у него своя граница (`CANVAS_SURVIVES_FROM` в соседнем модуле).
FILES_BY_STAGE = {
    "detected": ["detection/yolo_predicted.txt", "detection/coco_predicted.json"],
    "validated_bbox": ["detection/yolo_validated.txt", "detection/coco_validated.json"],
    "skeletonized": ["segmentation/node_mask.png", "segmentation/pipe_mask.png",
                     "segmentation/segmentation_overlay.png",
                     "skeleton/skeleton.png", "skeleton/skeleton_mask.png"],
    "validated_masks": ["segmentation/pipe_mask_validated.png"],
    "skeletonized_final": ["skeleton/skeleton_final.png", "segmentation/pipe_mask_refined.png"],
    "detected_junctions": ["junction/junction_mask.png", "junction/bridge_mask.png",
                           "junction/points.json", "junction/visualization.png"],
    "validated_junctions": ["junction/junction_mask_validated.png",
                            "junction/bridge_mask_validated.png",
                            "junction/points_validated.json"],
    "built": ["graph/graph.json", "graph/graph_raw_preprocess.json", "graph/graph_overlay.png"],
    "validated_graph": ["graph/graph_validated.json"],
    "contours_extracted": ["contours/contours_auto.json"],
    "contours_validated": ["contours/contours_validated.json"],
    "ocr_completed": ["ocr_binding/ocr_binding.json"],
    "ocr_bound": [],
    "completed": ["fxml/diagram.fxml", "fxml/diagram.prtx"],
}
CANVAS_FILES = ["graph/graph_canvas.json", "graph/residual_defects.json"]
ORIGINALS = ["original/image.png", "original/source.pdf"]
# Ручной труд и дорогой счёт: откат снимает их строки, но файлы оставляет —
# решение Максима 18.10 «сохранять до п. 27а» (там правило «текст снимается только
# откатом к рамке/загрузке или поворотом»). Обучающая выгрузка контуров —
# последняя копия ручных полигонов; правки текста оператора; распознавание —
# ~17 мин CPU на лист.
KEPT_FILES = ["contours/contours_training.json", "ocr/ocr_result.json",
              "ocr_validation/ocr_validation.json"]

STAGES = ["uploaded", "frame_cleaned", *FILES_BY_STAGE]
CANVAS_SURVIVES_FROM = "ocr_bound"


@pytest.fixture
def full_storage(tmp_path, monkeypatch):
    """Лист, прошедший весь конвейер: на диске лежит каждый файл каждого этапа."""
    monkeypatch.setattr(storage_mod.settings, "STORAGE_PATH", str(tmp_path))
    root = tmp_path / str(UID)
    for rel in [*ORIGINALS, *CANVAS_FILES, *KEPT_FILES,
                *(f for fs in FILES_BY_STAGE.values() for f in fs)]:
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(rel, encoding="utf-8")
    return root


def _left(root):
    return {p.relative_to(root).as_posix() for p in root.rglob("*") if p.is_file()}


@pytest.mark.parametrize("target", STAGES[:-1])
def test_rollback_removes_every_stage_file(target, full_storage, layout):
    """Откат к цели снимает файлы всех этапов ПОСЛЕ неё — и только их."""
    _rollback(_diagram("error"), target)

    later = STAGES[STAGES.index(target) + 1:]
    doomed = {f for stage in later for f in FILES_BY_STAGE.get(stage, ())}
    if STAGES.index(target) < STAGES.index(CANVAS_SURVIVES_FROM):
        doomed |= set(CANVAS_FILES)
    everything = set(ORIGINALS) | set(CANVAS_FILES) | set(KEPT_FILES) | {
        f for fs in FILES_BY_STAGE.values() for f in fs}

    left = _left(full_storage)
    assert not (doomed & left), f"пережили откат к {target}: {sorted(doomed & left)}"
    assert everything - doomed <= left, f"снято лишнее: {sorted((everything - doomed) - left)}"


def test_manual_work_files_survive_every_rollback(full_storage, layout):
    """Самый глубокий откат — к загрузке — ручной труд на диске не трогает.

    Решение Максима 18.10: до п. 27а файлы ручного труда и дорогого счёта
    живут; строки снимаются как раньше, новый прогон перезапишет файлы.
    """
    _, db = _rollback(_diagram("error"), "uploaded")
    assert {ArtifactType.OCR_RESULT, ArtifactType.OCR_VALIDATION,
            ArtifactType.CONTOURS_VALIDATED} <= set(db.deleted[0]), "строки снимаются как раньше"
    assert set(KEPT_FILES) <= _left(full_storage)


def test_rollback_removes_junction_points_and_prtx(full_storage, layout):
    """Три типа, которые откат не трогал вовсе: строки И файлы.

    `points_validated.json` клиент берёт РАНЬШЕ модельных точек
    (`ui/tabs/junction_tab.py:64-65`): переживший откат файл показывал оператору
    центры прошлого поколения.
    """
    _, db = _rollback(_diagram("error"), "skeletonized_final")
    asked = set(db.deleted[0])
    assert {ArtifactType.JUNCTION_POINTS, ArtifactType.JUNCTION_POINTS_VALIDATED,
            ArtifactType.PRTX} <= asked
    left = _left(full_storage)
    assert not {"junction/points.json", "junction/points_validated.json", "fxml/diagram.prtx"} & left


def test_rollback_never_touches_the_original(full_storage, layout):
    """Откат к загрузке возвращает сырое изображение и не удаляет ничего в `original/`.

    ⛔ `ORIGINAL_CLEANED` хранит путь к САМОМУ `original/image.png`
    (`app/api/frame.py:190`): удаление по пути строки снесло бы лист.
    """
    original = full_storage / "original"
    (original / "image.png").write_text("cleaned", encoding="utf-8")
    (original / "image_raw.png").write_text("raw", encoding="utf-8")

    _rollback(_diagram("error"), "uploaded")

    assert (original / "image.png").read_text(encoding="utf-8") == "raw"
    assert (original / "source.pdf").exists()
    assert not (original / "image_raw.png").exists()


def test_preserve_flags_keep_their_files(full_storage, layout):
    """Сохранённые флагом строки сохраняют и свои файлы: файл идёт за строкой."""
    _rollback(_diagram("error"), "validated_junctions", preserve_ocr=True, preserve_contours=True)
    left = _left(full_storage)
    assert {"ocr/ocr_result.json", "contours/contours_auto.json",
            "contours/contours_validated.json", "contours/contours_training.json"} <= left
    assert "ocr_binding/ocr_binding.json" not in left, "привязка не сохраняется флагом (блок 5)"


def test_guard_covers_all_artifact_types():
    """Каждый тип — либо с файлами в таблице и достижим откатом, либо назван исключением.

    Новый тип без строки здесь краснеет: он либо переживёт любой откат
    (как жили `JUNCTION_POINTS*` и `PRTX`), либо оставит файл без хозяина.
    """
    files = rollback_api._ARTIFACT_FILES
    exempt = rollback_api._NO_FILE_ON_ROLLBACK
    assert not set(files) & set(exempt), "тип и с файлами, и в исключениях"
    assert set(files) | set(exempt) == set(ArtifactType), (
        f"без решения: {sorted(t.value for t in set(ArtifactType) - set(files) - set(exempt))}")
    reachable = {t for ts in rollback_api._STAGE_ARTIFACTS.values() for t in ts}
    reachable |= set(rollback_api._CANVAS_ARTIFACTS)
    assert set(files) <= reachable, (
        f"файлы есть, а откат тип не снимает: {sorted(t.value for t in set(files) - reachable)}")
    for art_type, paths in files.items():
        assert all(sub != "original" for sub, _name in paths), f"{art_type.value} лезет в original/"


class _CommitFails(FakeDB):
    async def commit(self):
        raise RuntimeError("обрыв соединения с PG")


def test_commit_failure_keeps_every_file(full_storage, layout):
    """Коммит упал — файлы на месте: строки откатятся транзакцией, а файл не вернуть.

    Red-team 17.10: удаление файлов шло ДО коммита, и при сбое БД лист оставался
    со строками и статусом, но без файлов — в том числе плодов ручного труда
    (`graph_validated.json`, `points_validated.json`), которые задачей не пересчитать.
    """
    before = _left(full_storage)
    with pytest.raises(RuntimeError):
        _rollback(_diagram("error"), "validated_junctions", db=_CommitFails(_diagram("error")))
    assert _left(full_storage) == before


def test_cvat_reopen_commit_failure_keeps_every_file(full_storage, monkeypatch):
    """То же у переоткрытия проверки элементов: оно зовёт ту же общую функцию."""
    import app.api.cvat as cvat_api
    from tests.test_rollback_endpoint import CvatDB

    class _CvatCommitFails(CvatDB):
        async def commit(self):
            raise RuntimeError("обрыв соединения с PG")

    diagram = _diagram("skeletonized")
    diagram.cvat_task_id, diagram.cvat_job_id = 42, 43
    before = _left(full_storage)
    with pytest.raises(Exception):      # obs.step оборачивает сбой в PipelineError
        asyncio.run(cvat_api.reopen_bbox_validation(UID, db=_CvatCommitFails(diagram)))
    assert _left(full_storage) == before


def test_queued_direction_after_cvat_reopen_leaves_quietly(monkeypatch):
    """Задача направлений, дождавшаяся очереди после переоткрытия CVAT, уходит тихо.

    Red-team 17.10: подтверждение разметки ставит цепочку «направление →
    сегментация» при статусе `segmenting`; переоткрытие CVAT отзывает только
    задачи со строкой стадии, а у задачи в очереди её нет. С п. 25 переоткрытие
    снимает `coco_validated.json`, и задача падала `ArtifactMissingError` →
    `set_diagram_error` ставил ERROR листу, который оператор правит в CVAT.
    Сегментация такую проверку статуса имеет (`worker/tasks/segmentation.py`),
    направление — нет.
    """
    import app.db.session as session_mod
    import app.services.project_loader as loader_mod
    import worker.tasks.direction as direction_mod
    from app.models import DiagramStatus

    diagram = _diagram("validating_bbox")

    class _Query:
        def filter(self, *a, **k):
            return self

        def first(self):
            return diagram

    class _Session:
        def query(self, *a):
            return _Query()

        def close(self):
            pass

        def rollback(self):
            pass

    loaded = []

    class _Loader:
        def load(self, code):
            loaded.append(code)
            raise AssertionError("конфиг грузится раньше проверки статуса")

    monkeypatch.setattr(session_mod, "SessionLocal", _Session)
    monkeypatch.setattr(direction_mod, "check_deleted", lambda db, uid: False)
    monkeypatch.setattr(loader_mod, "get_project_loader", lambda: _Loader())
    monkeypatch.setattr(direction_mod, "set_diagram_error",
                        lambda *a, **k: pytest.fail("лист уведён в ERROR"))

    result = direction_mod.task_classify_direction.run(str(UID))

    assert result["status"] == "skipped"
    assert not loaded
    assert diagram.status is DiagramStatus.VALIDATING_BBOX


# Имена-литералы в коде сервера, которые НЕ являются выходами этапов листа.
NOT_STAGE_OUTPUTS = {
    "image.png": "оригинал листа — откат его не трогает",
    "image_raw.png": "резервная копия сырого оригинала — возвращается при откате за рамку",
    "source.pdf": "исходный PDF загрузки",
    "graph_graph.png": "временное имя оверлея графа, сразу переименовывается в graph_overlay.png",
    "skin_geometry.json": "словарь геометрии скинов из configs/, не файл листа",
    "train.txt": "файл внутри архива выгрузки в CVAT, не файл листа",
    "verified.json": "отметка пар «проверен полностью» в pairs/ — откат её не трогает "
                     "(_DIRS_KEPT_ON_ROLLBACK, Ф1-Д.3)",
    "stations.txt": "список станций в папке данных сервера (родитель STORAGE_PATH), не файл листа",
}
# Суффиксы отладочных картинок: пишутся только при `config.debug` и во временную
# папку ОС (`modules/skeleton_extension/processing.py`, `modules/graph/core/builder.py`).
DEBUG_SUFFIX = re.compile(r"^_[a-z0-9_]+\.png$")
WRITERS = ["worker/tasks/*.py", "worker/utils/*.py", "app/api/*.py", "app/services/*.py",
           "modules/graph/core/builder.py", "modules/skeleton_extension/processing.py"]
FILE_NAME = re.compile(r"^[A-Za-z0-9_.-]+\.(png|json|txt|fxml|prtx|pdf|jpg)$")


def test_every_written_file_is_registered():
    """Каждое имя файла, которое код сервера пишет в хранилище, есть в таблице отката.

    Сторож по ЛИТЕРАЛАМ кода: новый выход этапа (п. 1, 5, 8, 11, Ф1-Д.1, 27)
    краснеет здесь в момент, когда его имя появилось в коде, а не после первого
    прогона. Имена, собранные на лету (f-строки), сторож не видит — их писатель
    обязан положить имя в константу.
    """
    registered = {name for paths in rollback_api._ARTIFACT_FILES.values() for _sub, name in paths}
    registered |= {name for _sub, name in rollback_api._FILES_KEPT_ON_ROLLBACK}
    seen = {}
    for pattern in WRITERS:
        for path in REPO.glob(pattern):
            for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
                if (isinstance(node, ast.Constant) and isinstance(node.value, str)
                        and FILE_NAME.match(node.value)):
                    seen.setdefault(node.value, path.relative_to(REPO).as_posix())
    assert len(seen) > 30, "сторож ослеп: литералов почти нет — сменились пути писателей?"
    stray = {name: where for name, where in seen.items()
             if name not in registered and name not in NOT_STAGE_OUTPUTS
             and not DEBUG_SUFFIX.match(name)}
    assert not stray, f"файлы без записи в таблице отката: {stray}"
