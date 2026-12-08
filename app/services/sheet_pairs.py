"""Пары «до/после» и флаги «лист проверен полностью» (Ф1-Д.1, Ф1-Д.3 плана работ).

Зачем: из работы оператора для обучения и проверки этапов почти ничего не
сохранялось. Здесь — только файлы на диске (В9 16.10: без строк `Artifact`, без
новых значений перечислений, без миграций); флаги — колонки 0014
`diagrams.verified_*`.

Раскладка в папке листа `storage/diagrams/{uid}/`:

    snapshots/<этап>/before/<файлы выхода автомата> + snapshot.json
    snapshots/<этап>/after/<файлы после «Подтвердить»> + snapshot.json
    snapshots/<этап>/edits.json        — счётчики правок этапа (6.6)
    pairs/<поколение>/<этап>/...       — замороженная копия snapshots/<этап>/
    pairs/<поколение>/verified.json    — какие слои и когда отмечены

* «до» пишет ВОРКЕР в момент, когда автомат записал выход этапа
  (`snapshot_before`, решение Максима 20.10 Q2), с версией кода и sha весов;
* «после» пишет ОДНА функция `record_after`, её зовёт каждая дверь
  «Подтвердить» (сторож — `tests/test_sheet_pairs.py`, RT16-С15);
* `snapshots/` — текущее поколение: файлы стоят в таблице отката
  (`app/api/rollback.py::_ARTIFACT_FILES`) рядом с файлами своего этапа и
  уходят вместе с ними;
* `pairs/` — пары листов «проверен полностью»: откат их НЕ трогает (архива
  версий нет, решение 15.10; Q3 20.10), снимает только сам оператор, сняв флаг.

Сбой записи снимка — предупреждение в лог с uid и этапом, а не отказ двери или
задачи: сбор данных не должен останавливать оператора и конвейер. Выход этапа
снимок не меняет — он только КОПИРУЕТ готовые файлы (блок П).
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import shutil
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Tuple

logger = logging.getLogger(__name__)

FORMAT_VERSION = 1

SNAPSHOTS_DIR = "snapshots"
PAIRS_DIR = "pairs"
SNAPSHOT_META = "snapshot.json"
EDITS_FILE = "edits.json"
VERIFIED_FILE = "verified.json"
#: Снимок графа, ушедшего в FXML (6.2): пишется из памяти задачи экспорта.
FXML_GRAPH_FILE = "graph_fxml.json"

BEFORE = "before"
AFTER = "after"

#: Файлы этапов: `(подкаталог листа, имя, обязателен)`. Необязательный файл, которого
#: нет, попадает в `missing` метаданных снимка.
STAGE_FILES: Dict[str, Dict[str, Tuple[Tuple[str, str, bool], ...]]] = {
    "detection": {
        BEFORE: (("detection", "yolo_predicted.txt", True),
                 ("detection", "yolo_raw.json", False)),
        # До задачи направлений (6.4): `direction.py` переписывает coco_validated
        # после CVAT — дверь CVAT снимает «после» раньше, чем ставит её.
        AFTER: (("detection", "coco_validated.json", True),
                ("detection", "yolo_validated.txt", True)),
    },
    "masks": {
        BEFORE: (("segmentation", "pipe_mask.png", True),),
        AFTER: (("segmentation", "pipe_mask_validated.png", True),),
    },
    "junction": {
        BEFORE: (("junction", "junction_mask.png", True),
                 ("junction", "bridge_mask.png", True),
                 ("junction", "points.json", False)),
        AFTER: (("junction", "junction_mask_validated.png", True),
                ("junction", "bridge_mask_validated.png", True),
                ("junction", "points_validated.json", False)),
    },
    "graph": {
        BEFORE: (("graph", "graph.json", True),),
        AFTER: (("graph", "graph_validated.json", True),),
    },
    "contours": {
        BEFORE: (("contours", "contours_auto.json", True),),
        AFTER: (("contours", "contours_validated.json", True),),
    },
    "binding": {
        BEFORE: (("ocr", "ocr_result.json", True),),
        AFTER: (("ocr_binding", "ocr_binding.json", True),
                ("graph", "graph_validated.json", True),
                ("ocr_validation", "ocr_validation.json", False)),
    },
    # 6.2: «после» без «до» — граф, который реально ушёл в конвертер FXML.
    "fxml": {
        BEFORE: (),
        AFTER: (),
    },
}

#: Слой флага → колонка `diagrams`, статус «подтверждено», этапы его пары и
#: главный этап (его «после» обязано быть, чтобы слой можно было отметить).
LAYERS: Dict[str, dict] = {
    "detection": {"column": "verified_detection", "confirmed": "validated_bbox",
                  "stages": ("detection",), "primary": "detection"},
    "graph": {"column": "verified_graph", "confirmed": "validated_graph",
              "stages": ("masks", "junction", "graph", "contours", "fxml"),
              "primary": "graph"},
    "binding": {"column": "verified_binding", "confirmed": "ocr_bound",
                "stages": ("binding",), "primary": "binding"},
}

STAGE_LAYER = {stage: layer for layer, spec in LAYERS.items() for stage in spec["stages"]}

#: Владелец снимка в таблице отката: снимок уходит вместе с файлами этого типа
#: (и выживает вместе с ними под `preserve_*`). `None` — снимок живёт, как его
#: источник: «до» привязки — копия `ocr_result.json`, а тот откат до п. 27а не
#: снимает (`_FILES_KEPT_ON_ROLLBACK`).
ROLLBACK_OWNER = {
    ("detection", BEFORE): "yolo_predicted",
    ("detection", AFTER): "coco_validated",
    ("masks", BEFORE): "pipe_mask",
    ("masks", AFTER): "pipe_mask_validated",
    ("junction", BEFORE): "junction_mask",
    ("junction", AFTER): "junction_mask_validated",
    ("graph", BEFORE): "graph_json",
    ("graph", AFTER): "graph_validated",
    ("contours", BEFORE): "contours_auto",
    ("contours", AFTER): "contours_validated",
    ("binding", BEFORE): None,
    ("binding", AFTER): "ocr_binding",
    ("fxml", AFTER): "fxml",
}


# ── окружение: база хранилища, версия кода, sha весов ─────────────────────

def _base(base_path=None) -> Path:
    if base_path is not None:
        return Path(base_path)
    from app.config import settings
    return Path(settings.STORAGE_PATH)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


_CODE_VERSION: Optional[str] = None


def _git_head(repo: Path) -> Optional[str]:
    """sha HEAD чтением файлов `.git` (без процесса git); рабочая копия-дерево тоже."""
    git = repo / ".git"
    if git.is_file():
        line = git.read_text(encoding="utf-8").strip()
        if not line.startswith("gitdir:"):
            return None
        git = (repo / line.split(":", 1)[1].strip()).resolve()
    head = (git / "HEAD").read_text(encoding="utf-8").strip()
    if not head.startswith("ref:"):
        return head
    ref = head.split(":", 1)[1].strip()
    common = git
    if (git / "commondir").is_file():
        common = (git / (git / "commondir").read_text(encoding="utf-8").strip()).resolve()
    for root in (git, common):
        if (root / ref).is_file():
            return (root / ref).read_text(encoding="utf-8").strip()
    packed = common / "packed-refs"
    if packed.is_file():
        for row in packed.read_text(encoding="utf-8").splitlines():
            if row.endswith(" " + ref):
                return row.split(" ", 1)[0]
    return None


def code_version() -> str:
    """Версия кода для снимка: `PID_CODE_VERSION` образа, иначе sha HEAD рабочей
    копии, иначе версия пакета `app` с пометкой — образ git не несёт."""
    global _CODE_VERSION
    if _CODE_VERSION is None:
        env = os.environ.get("PID_CODE_VERSION")
        if env:
            _CODE_VERSION = env
        else:
            sha = None
            try:
                sha = _git_head(Path(__file__).resolve().parents[2])
            except OSError as exc:
                logger.debug("sheet_pairs: git HEAD не читается: %s", exc)
            if sha:
                _CODE_VERSION = f"git:{sha}"
            else:
                from app import __version__
                _CODE_VERSION = f"app:{__version__}"
    return _CODE_VERSION


_WEIGHTS_SHA: Dict[tuple, str] = {}


def weights_sha256(path, what: str = "весов") -> Optional[str]:
    """sha256 большого файла (веса, картинка листа) с кэшем по (путь, размер, mtime).

    Тот же приём, что `modules/yolo_detector/raw.py::weights_sha256`; свой —
    потому что импорт того модуля тянет пакет детектора в процессы других этапов.
    """
    p = Path(path)
    try:
        st = p.stat()
        key = (str(p), st.st_size, st.st_mtime_ns)
        if key not in _WEIGHTS_SHA:
            _WEIGHTS_SHA[key] = _sha256(p)
        return _WEIGHTS_SHA[key]
    except OSError as exc:
        logger.warning("sheet_pairs: sha %s недоступен path=%s: %s", what, p, exc)
        return None


def image_sha256(uid, base_path=None) -> Optional[str]:
    """sha активной картинки листа `original/image.png` — к ней привязана пара:
    перезагрузка оригинала или очистка рамки меняют пиксели, и снимки прежней
    картинки в пару новой не идут."""
    return weights_sha256(_base(base_path) / str(uid) / "original" / "image.png", "картинки")


def _abs_weights(weights: Optional[dict]) -> Dict[str, Path]:
    out = {}
    for name, p in (weights or {}).items():
        if not p:
            continue
        p = Path(p)
        out[name] = p if p.is_absolute() else Path("/app") / p
    return out


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _task_binding(uid) -> Tuple[bool, Optional[int]]:
    """(задача воркера привязана к листу, её поколение) — из сторожа поколения."""
    try:
        from worker.utils import generation_guard
    except ImportError:
        return False, None
    cur = generation_guard.current()
    if cur and cur[0] == str(uid):
        return True, cur[1]
    return False, None


def _task_generation(uid) -> Optional[int]:
    """Поколение, при котором стартовала задача воркера (сторож поколения)."""
    return _task_binding(uid)[1]


def _stale_task(uid, db) -> bool:
    """Задача старого поколения: её снимок затёр бы снимки и счётчики нового.

    Сторож поколения охраняет только коммиты БД, а снимок — файл; поэтому
    перед записью номер задачи сверяется с номером листа в БД. Не смогли
    прочитать — снимок не пишем (без снимка пара просто неполна, а чужой
    снимок — ложь)."""
    bound, gen = _task_binding(uid)
    if not bound or db is None:
        return False
    from sqlalchemy.exc import SQLAlchemyError

    from worker.utils.generation_guard import read_generation
    try:
        found, current = read_generation(db, str(uid))
    except SQLAlchemyError as exc:
        logger.warning("sheet_pairs %s: поколение листа не прочитано (%s) — снимок не пишу",
                       uid, exc, extra={"uid": str(uid), "event": "snapshot_skipped"})
        return True
    if not found or current != gen:
        logger.warning("sheet_pairs %s: задача поколения %s, лист — %s: снимок не пишу",
                       uid, gen, current,
                       extra={"uid": str(uid), "event": "snapshot_stale_generation",
                              "task_generation": gen, "sheet_generation": current})
        return True
    return False


# ── запись файлов ──────────────────────────────────────────────────────────

def _write_json(path: Path, data) -> None:
    """tmp с PID + `os.replace`: читатель не увидит недописанный файл."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2, default=str)
    os.replace(tmp, path)


def _read_json(path: Path) -> Optional[dict]:
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as exc:
        logger.warning("sheet_pairs: %s не читается: %s", path, exc)
        return None
    return data if isinstance(data, dict) else None


def stage_dir(uid, stage: str, side: Optional[str] = None, base_path=None) -> Path:
    d = _base(base_path) / str(uid) / SNAPSHOTS_DIR / stage
    return d / side if side else d


def pair_dir(uid, generation: Optional[int], base_path=None) -> Path:
    return _base(base_path) / str(uid) / PAIRS_DIR / str(generation or 0)


def _copy_files(uid, stage: str, side: str, base: Path) -> Tuple[dict, list]:
    """Скопировать файлы стороны этапа в снимок. Вернуть (files, missing)."""
    out = stage_dir(uid, stage, side, base)
    out.mkdir(parents=True, exist_ok=True)
    files, missing = {}, []
    sheet = base / str(uid)
    for subdir, name, required in STAGE_FILES[stage][side]:
        src = sheet / subdir / name
        if not src.is_file():
            missing.append(f"{subdir}/{name}")
            if required:
                logger.warning("sheet_pairs %s: нет %s/%s для снимка %s/%s",
                               uid, subdir, name, stage, side)
            continue
        dst = out / name
        tmp = dst.with_name(f"{name}.{os.getpid()}.tmp")
        shutil.copyfile(src, tmp)
        os.replace(tmp, dst)
        files[name] = {"source": f"{subdir}/{name}", "sha256": _sha256(dst),
                       "size": dst.stat().st_size}
    # файл прошлого снимка, которого теперь нет у источника, — не оставлять
    for _subdir, name, _required in STAGE_FILES[stage][side]:
        if name not in files and (out / name).exists():
            (out / name).unlink()
    return files, missing


# ── «до»: воркер ───────────────────────────────────────────────────────────

def snapshot_before(uid, stage: str, weights: Optional[dict] = None,
                    extra: Optional[dict] = None, base_path=None, db=None) -> Optional[Path]:
    """Снимок выхода автомата — звать из задачи воркера сразу после записи файлов.

    `weights` — {имя: путь к файлу весов}; в метаданные идёт sha256 каждого.
    Относительный путь — от `/app`, как его читают задачи воркера.
    Перезаписывает прошлый снимок этапа: новый прогон автомата — новое «до».
    Счётчики правок этапа (6.6) обнуляются: правки считаются от этого выхода.
    `db` — сессия задачи: задача старого поколения снимок не пишет (`_stale_task`).
    """
    try:
        if _stale_task(uid, db):
            return None
        base = _base(base_path)
        files, missing = _copy_files(uid, stage, BEFORE, base)
        meta = {
            "format": FORMAT_VERSION, "uid": str(uid), "stage": stage, "side": BEFORE,
            "generation": _task_generation(uid), "created_at": _now(),
            "code_version": code_version(), "image_sha256": image_sha256(uid, base),
            "weights": {name: {"path": str(p), "sha256": weights_sha256(p)}
                        for name, p in _abs_weights(weights).items()},
            "files": files, "missing": missing,
        }
        if extra:
            meta["extra"] = extra
        out = stage_dir(uid, stage, BEFORE, base)
        _write_json(out / SNAPSHOT_META, meta)
        edits = stage_dir(uid, stage, base_path=base) / EDITS_FILE
        if edits.exists():
            edits.unlink()
        return out
    except (OSError, TypeError, ValueError) as exc:
        logger.warning("sheet_pairs %s: снимок «до» этапа %s не записан: %s", uid, stage, exc,
                       extra={"uid": str(uid), "event": "snapshot_failed", "stage": stage})
        return None


# ── счётчики правок (6.6) ─────────────────────────────────────────────────

def _bump_edits(uid, stage: str, key: str, base_path=None) -> None:
    path = stage_dir(uid, stage, base_path=base_path) / EDITS_FILE
    data = _read_json(path) or {"stage": stage, "saves": 0}
    now = _now()
    if key == "save":
        data["saves"] = int(data.get("saves", 0)) + 1
        data.setdefault("first_save_at", now)
        data["last_save_at"] = now
    elif key == "open":
        data.setdefault("opened_at", now)
        data["last_opened_at"] = now
    _write_json(path, data)


def count_edit(uid, stage: str, kind: str = "save", base_path=None) -> None:
    """+1 к счётчику сохранений этапа (`kind="save"`) или отметка входа в правку
    (`kind="open"`). Только счётчики и время — действия мышью не пишутся (6.6).
    Гонка двух сохранений может потерять единицу: это статистика, не учёт."""
    try:
        _bump_edits(uid, stage, kind, base_path)
    except OSError as exc:
        logger.warning("sheet_pairs %s: счётчик правок %s не записан: %s", uid, stage, exc,
                       extra={"uid": str(uid), "event": "edits_failed", "stage": stage})


async def acount_edit(uid, stage: str, kind: str = "save") -> None:
    import asyncio
    await asyncio.to_thread(count_edit, uid, stage, kind)


# ── «после»: одна функция для всех дверей «Подтвердить» ───────────────────

#: Допуск рамки YOLO (доля листа): путь через CVAT (6 знаков → пиксели с
#: сотыми → обратно) даёт расхождение ~1e-6; 1e-4 — меньше 1.5 px даже на A0.
YOLO_TOL = 1e-4
#: Допуск геометрии графа и полигонов контуров, px.
GEOM_TOL = 1.0


def _yolo_rows(path: Path) -> Optional[list]:
    try:
        rows = []
        for line in path.read_text(encoding="utf-8").splitlines():
            parts = line.split()
            if len(parts) < 5:
                continue
            rows.append((int(parts[0]), *(float(v) for v in parts[1:5])))
        return rows
    except (OSError, ValueError):
        return None


def _detection_diff(before: Path, after: Path, class_mapping: Optional[dict]) -> Optional[dict]:
    """Детекцию правят в CVAT, мимо сервера: сравнить рамки «до» и «после».

    Пространства классов разные: «до» — индексы модели YOLO, «после» — индексы
    классов проекта (`category_id - 1`, `app/api/cvat.py`). `class_mapping`
    (YOLO → индекс проекта, тот же, по которому разметка уходит в CVAT)
    переводит «до» в пространство «после»; классы вне таблицы в CVAT не
    уходят и в сравнении не участвуют. Без таблицы — сравнения нет (None).
    Рамки сопоставляются по классу с допуском `YOLO_TOL`, а не округлением.
    """
    if not class_mapping:
        return None
    a = _yolo_rows(before / "yolo_predicted.txt")
    b = _yolo_rows(after / "yolo_validated.txt")
    if a is None or b is None:
        return None
    mapped = [(class_mapping[c], *r) for c, *r in a if c in class_mapping]
    left = list(b)
    matched = 0
    for cls, *box in mapped:
        for i, (c2, *box2) in enumerate(left):
            if c2 == cls and all(abs(u - v) <= YOLO_TOL for u, v in zip(box, box2)):
                del left[i]
                matched += 1
                break
    return {"before": len(mapped), "after": len(b), "matched": matched,
            "unmapped_before": len(a) - len(mapped),
            "unchanged": matched == len(mapped) == len(b)}


def _mask_diff(pairs) -> Optional[dict]:
    """Маски — по пикселям (бинарно, >0): клиент пересохраняет PNG, байты
    различаются и без правок. Те же байты — без декодирования (самый частый
    случай: «Подтвердить» без правки копирует маску автомата). Иначе обе маски
    декодируются (A0 — ~2 × 140 МБ), сравнение — полосами по 1024 строки, без
    временных массивов листа целиком."""
    changed = 0
    for before, after in pairs:
        if not before.is_file() or not after.is_file():
            return None
        if _sha256(before) == _sha256(after):
            continue
        try:
            import cv2
            import numpy as np
        except ImportError:
            return None
        a = cv2.imread(str(before), cv2.IMREAD_GRAYSCALE)
        b = cv2.imread(str(after), cv2.IMREAD_GRAYSCALE)
        if a is None or b is None:
            return None
        if a.shape != b.shape:
            return {"changed_pixels": None, "unchanged": False, "shape_changed": True}
        for row in range(0, a.shape[0], 1024):
            changed += int(np.count_nonzero(
                (a[row:row + 1024] > 0) != (b[row:row + 1024] > 0)))
        del a, b
    return {"changed_pixels": changed, "unchanged": changed == 0}


def _empty_as_none(v):
    """«Поля нет» = пусто: автомат не пишет `waypoints`, клиент после
    сохранения пишет `waypoints: []`; `is_terminal` нет = False. Числа (в т.ч.
    координата 0) не трогаются; `bool` проверяется раньше `int`."""
    if v is False or v is None:
        return None
    if isinstance(v, (list, tuple, dict, str)) and len(v) == 0:
        return None
    return v


def _close(u, v, tol=GEOM_TOL) -> bool:
    u, v = _empty_as_none(u), _empty_as_none(v)
    if u is None or v is None:
        return u is v
    if isinstance(u, (int, float)) and isinstance(v, (int, float)):
        return abs(u - v) <= tol
    if isinstance(u, (list, tuple)) and isinstance(v, (list, tuple)):
        return len(u) == len(v) and all(_close(x, y, tol) for x, y in zip(u, v))
    return u == v


def _graph_keys():
    """Значимые поля узла и ребра — те же, по которым устаревает холст
    (`modules/graph/core/canvas_state.py::_NODE_KEYS/_EDGE_KEYS`: у половины
    узлов живых листов `bbox` пуст и положение — в `centroid`; точки
    подключения рёбер), плюс направление потока (узел `flow_direction`/
    `direction`, ребро `direction`) и `is_terminal` — раскладку они не
    двигают, но это правка оператора."""
    from modules.graph.core.canvas_state import _EDGE_KEYS, _NODE_KEYS
    return (tuple(_NODE_KEYS) + ("flow_direction", "direction"),
            tuple(_EDGE_KEYS) + ("direction", "is_terminal"))


GRAPH_NODE_KEYS, GRAPH_EDGE_KEYS = _graph_keys()


def _graph_diff(before: dict, after: dict) -> dict:
    """Граф по смыслу: значимые поля узлов и рёбер (`GRAPH_*_KEYS`) с допуском
    `GEOM_TOL` px. Ревизия, текстовый слой, служебные поля не в счёт — их пишут
    сервер и OCR, а не правка схемы. Ребро опознаётся парой узлов (порядок —
    в поле `source`/`target`, его разворот — правка)."""
    def nodes(g):
        return {str(n.get("id")): n for n in g.get("nodes") or []}

    def links(g):
        out = {}
        for e in g.get("links") or g.get("edges") or []:
            key = tuple(sorted((str(e.get("source")), str(e.get("target")))))
            out.setdefault(key, []).append(e)
        return out

    def same(x, y, keys):
        return all(_close(x.get(k), y.get(k)) for k in keys)

    na, nb = nodes(before), nodes(after)
    la, lb = links(before), links(after)
    nodes_changed = [k for k in set(na) | set(nb)
                     if k not in na or k not in nb or not same(na[k], nb[k], GRAPH_NODE_KEYS)]
    edge_keys = tuple(k for k in GRAPH_EDGE_KEYS if k != "id")
    links_changed = [k for k in set(la) | set(lb)
                     if len(la.get(k, ())) != len(lb.get(k, ()))
                     or not all(same(x, y, edge_keys)
                                for x, y in zip(la.get(k, ()), lb.get(k, ())))]
    return {"nodes_changed": len(nodes_changed), "links_changed": len(links_changed),
            "unchanged": not nodes_changed and not links_changed}


def _contours_diff(after: dict) -> dict:
    """Контуры: в `contours_validated.json` у каждого узла лежат и автомат
    (`polygon_auto`), и подтверждённое (`polygon_validated`)."""
    changed = sum(1 for n in after.get("nodes") or []
                  if not _close(n.get("polygon_auto"), n.get("polygon_validated")))
    return {"nodes_changed": changed, "unchanged": changed == 0}


def _binding_diff(graph: dict) -> dict:
    """Привязка v3 (Ф1-Д.2) сама несёт след оператора: привязки `origin:
    operator`, правленые (`edited`), ручные (`m_…`) и удалённые оператором блоки."""
    from modules.graph.core import text_binding as tb
    ops = sum(1 for b in graph.get("bindings") or [] if tb.binding_origin(b) != "auto")
    blocks = graph.get("text_blocks") or []
    edited = sum(1 for b in blocks if tb.is_operator_edited(b))
    manual = sum(1 for b in blocks if str(b.get("id", "")).startswith("m_"))
    deleted = sum(1 for b in blocks
                  if (b.get("deleted") or {}).get("by") == tb.DELETED_BY_OPERATOR)
    return {"operator_bindings": ops, "edited_blocks": edited, "manual_blocks": manual,
            "deleted_by_operator": deleted,
            "unchanged": not (ops or edited or manual or deleted)}


def _content_diff(stage: str, before_dir: Path, after_dir: Path,
                  class_mapping: Optional[dict]) -> Optional[dict]:
    """6.1: совпадает ли «после» с «до» ПО СМЫСЛУ (None — сравнить нечем).
    Не число сохранений: клиент сохраняет безусловно перед каждой дверью и
    автосейвом, счётчик — только статистика 6.6."""
    if stage == "detection":
        return _detection_diff(before_dir, after_dir, class_mapping)
    if stage == "masks":
        return _mask_diff([(before_dir / "pipe_mask.png", after_dir / "pipe_mask_validated.png")])
    if stage == "junction":
        return _mask_diff([(before_dir / "junction_mask.png", after_dir / "junction_mask_validated.png"),
                           (before_dir / "bridge_mask.png", after_dir / "bridge_mask_validated.png")])
    if stage == "graph":
        a, b = _read_json(before_dir / "graph.json"), _read_json(after_dir / "graph_validated.json")
        return None if a is None or b is None else _graph_diff(a, b)
    if stage == "contours":
        b = _read_json(after_dir / "contours_validated.json")
        return None if b is None else _contours_diff(b)
    if stage == "binding":
        b = _read_json(after_dir / "graph_validated.json")
        return None if b is None else _binding_diff(b)
    return None


def record_after(uid, stage: str, door: str, diagram=None,
                 extra: Optional[dict] = None, base_path=None,
                 class_mapping: Optional[dict] = None) -> Optional[Path]:
    """Снимок «после» — ЕДИНСТВЕННАЯ точка для всех дверей «Подтвердить» (RT16-С15).

    Копирует подтверждённые файлы этапа, пишет счётчики правок и отметку
    «подтверждено без правок» (6.1). Слой листа уже отмечен «проверен полностью»
    в этом поколении — пара обновляется и в `pairs/` (оператор подтвердил снова).
    Синхронная: из async-двери — `arecord_after`. `class_mapping` — только у
    детекции: YOLO-индекс модели → индекс класса проекта (`_detection_diff`).
    """
    try:
        base = _base(base_path)
        files, missing = _copy_files(uid, stage, AFTER, base)
        edits = _read_json(stage_dir(uid, stage, base_path=base) / EDITS_FILE) or {}
        saves = int(edits.get("saves", 0))
        before_dir = stage_dir(uid, stage, BEFORE, base)
        before_meta = _read_json(before_dir / SNAPSHOT_META)
        img = image_sha256(uid, base)
        diff = None
        if before_meta is not None and before_meta.get("image_sha256") == img:
            try:
                diff = _content_diff(stage, before_dir, stage_dir(uid, stage, AFTER, base),
                                     class_mapping)
            except Exception as exc:  # noqa: BLE001 — сравнение best-effort: дверь не роняем
                # MemoryError на A0, cv2.error, битый граф — статистика не должна
                # отвечать 500 на «Подтвердить»; снимок «после» пишется с null.
                logger.warning("sheet_pairs %s: сравнение «до/после» этапа %s (%s) не "
                               "удалось: %r", uid, stage, door, exc, exc_info=True,
                               extra={"uid": str(uid), "event": "snapshot_diff_failed",
                                      "stage": stage, "door": door})
                diff = None
        generation = getattr(diagram, "generation", None) if diagram is not None else None
        meta = {
            "format": FORMAT_VERSION, "uid": str(uid), "stage": stage, "side": AFTER,
            "generation": generation, "created_at": _now(), "code_version": code_version(),
            "door": door,
            "status_at_confirm": getattr(getattr(diagram, "status", None), "value", None),
            "files": files, "missing": missing,
            "image_sha256": img,
            "edits": edits, "saves": saves,
            # 6.1: «проверил и согласился» отличимо от «не смотрел»: сама дверь —
            # факт просмотра, `confirmed_without_edits` — содержимое «после»
            # совпало с «до» по смыслу (None — сравнить нечем: «до» нет, оно с
            # другой картинки, или формат не читается).
            "confirmed_without_edits": None if diff is None else diff["unchanged"],
            "diff": diff,
            "before_generation": (before_meta or {}).get("generation"),
            "before_present": before_meta is not None,
        }
        if extra:
            meta["extra"] = extra
        out = stage_dir(uid, stage, AFTER, base)
        _write_json(out / SNAPSHOT_META, meta)
        if diagram is not None and _layer_verified(diagram, STAGE_LAYER.get(stage)):
            _freeze_stage(uid, generation, stage, base)
        return out
    except (OSError, TypeError, ValueError) as exc:
        logger.warning("sheet_pairs %s: снимок «после» этапа %s (%s) не записан: %s",
                       uid, stage, door, exc,
                       extra={"uid": str(uid), "event": "snapshot_failed", "stage": stage,
                              "door": door})
        return None


async def arecord_after(uid, stage: str, door: str, diagram=None,
                        extra: Optional[dict] = None,
                        class_mapping: Optional[dict] = None) -> Optional[Path]:
    import asyncio
    return await asyncio.to_thread(record_after, uid, stage, door, diagram, extra,
                                   None, class_mapping)


def snapshot_fxml(uid, graph_data: dict, diagram=None, extra: Optional[dict] = None,
                  base_path=None, db=None) -> Optional[Path]:
    """6.2: граф, ушедший в FXML, — из памяти задачи экспорта (после подмешивания
    текста и обогащения — ровно то, что получил конвертер). FXML не трогает."""
    try:
        if _stale_task(uid, db):
            return None
        base = _base(base_path)
        out = stage_dir(uid, "fxml", AFTER, base)
        _write_json(out / FXML_GRAPH_FILE, graph_data)
        generation = getattr(diagram, "generation", None) if diagram is not None else None
        meta = {
            "format": FORMAT_VERSION, "uid": str(uid), "stage": "fxml", "side": AFTER,
            "generation": generation if diagram is not None else _task_generation(uid),
            "created_at": _now(), "code_version": code_version(), "door": "worker.task_generate_fxml",
            "image_sha256": image_sha256(uid, base),
            "files": {FXML_GRAPH_FILE: {"source": "memory", "sha256": _sha256(out / FXML_GRAPH_FILE),
                                        "size": (out / FXML_GRAPH_FILE).stat().st_size}},
        }
        if extra:
            meta["extra"] = extra
        _write_json(out / SNAPSHOT_META, meta)
        if diagram is not None and _layer_verified(diagram, "graph"):
            _freeze_stage(uid, generation, "fxml", base)
        return out
    except (OSError, TypeError, ValueError) as exc:
        logger.warning("sheet_pairs %s: снимок графа FXML не записан: %s", uid, exc,
                       extra={"uid": str(uid), "event": "snapshot_failed", "stage": "fxml"})
        return None


# ── флаги «проверен полностью» (Ф1-Д.3) ───────────────────────────────────

def _layer_verified(diagram, layer: Optional[str]) -> bool:
    return bool(layer) and getattr(diagram, LAYERS[layer]["column"], None) is True


def _rank(status) -> Optional[int]:
    from app.models import DiagramStatus
    if status is None or status is DiagramStatus.ERROR:
        return None
    return list(DiagramStatus).index(status)


def can_verify(diagram, layer: str) -> bool:
    """Слой можно отметить, только когда он подтверждён в текущем поколении:
    статус не раньше его «подтверждено» (и не ERROR)."""
    from app.models import DiagramStatus
    rank = _rank(diagram.status)
    return rank is not None and rank >= _rank(DiagramStatus(LAYERS[layer]["confirmed"]))


def flags(diagram) -> dict:
    return {layer: getattr(diagram, spec["column"], None) for layer, spec in LAYERS.items()}


def clear_verified_after(diagram, target) -> List[str]:
    """Снять флаги слоёв, чья точка подтверждения ПОЗЖЕ цели отката (RT16-С16, Q3).

    Только колонки, в открытой транзакции вызывающего; `pairs/` на диске не
    трогаются — пара проверенного поколения переживает откат. Вернуть снятые слои.
    """
    from app.models import DiagramStatus
    target_rank = _rank(target)
    cleared = []
    for layer, spec in LAYERS.items():
        confirmed = _rank(DiagramStatus(spec["confirmed"]))
        if target_rank is not None and confirmed <= target_rank:
            continue
        if getattr(diagram, spec["column"], None) is not None:
            setattr(diagram, spec["column"], None)
            if layer not in cleared:
                cleared.append(layer)
    return cleared


def _stage_image_ok(uid, stage: str, base: Path, img: Optional[str]) -> bool:
    """Все снимки этапа сняты с ТЕКУЩЕЙ картинки листа. Снимок без sha (до
    этой правки) или с другим — с прежнего листа: в пару не идёт."""
    metas = [_read_json(stage_dir(uid, stage, side, base) / SNAPSHOT_META)
             for side in (BEFORE, AFTER)]
    metas = [m for m in metas if m is not None]
    return bool(metas) and img is not None and all(m.get("image_sha256") == img for m in metas)


def _freeze_stage(uid, generation: Optional[int], stage: str, base: Path) -> bool:
    """Скопировать `snapshots/<этап>/` в `pairs/<поколение>/<этап>/` (замена
    целиком). Снимки с другой картинки не копируются — вернуть False."""
    src = stage_dir(uid, stage, base_path=base)
    if not src.is_dir():
        return False
    if not _stage_image_ok(uid, stage, base, image_sha256(uid, base)):
        logger.warning("sheet_pairs %s: снимки этапа %s сняты с другой картинки листа — "
                       "в пару не идут", uid, stage,
                       extra={"uid": str(uid), "event": "pair_image_mismatch", "stage": stage})
        return False
    dst = pair_dir(uid, generation, base) / stage
    tmp = dst.with_name(f"{stage}.{os.getpid()}.tmp")
    if tmp.exists():
        shutil.rmtree(tmp)
    shutil.copytree(src, tmp, ignore=shutil.ignore_patterns("*.tmp"))
    if dst.exists():
        shutil.rmtree(dst)
    os.replace(tmp, dst)
    return True


def _write_verified(uid, generation, layer: str, value: bool, base: Path) -> None:
    path = pair_dir(uid, generation, base) / VERIFIED_FILE
    data = _read_json(path) or {"format": FORMAT_VERSION, "uid": str(uid),
                                "generation": generation, "layers": {}}
    # Картинка, с которой сняты пары: перезагрузка оригинала после отметки
    # меняет image.png, а пара остаётся парой ПРЕЖНЕЙ картинки.
    data["image_sha256"] = image_sha256(uid, base)
    data["layers"][layer] = {"verified": value, "at": _now(),
                             "stages": list(LAYERS[layer]["stages"])}
    _write_json(path, data)


def freeze_layer(uid, generation: Optional[int], layer: str, base_path=None) -> List[str]:
    """Отметка слоя: пара текущего поколения — в `pairs/<поколение>/`. Вернуть
    заморожённые этапы. Сбой диска — исключение: вызывающий откатит флаг."""
    base = _base(base_path)
    frozen = []
    for stage in LAYERS[layer]["stages"]:
        if _freeze_stage(uid, generation, stage, base):
            frozen.append(stage)
    _write_verified(uid, generation, layer, True, base)
    return frozen


def unfreeze_layer(uid, generation: Optional[int], layer: str, base_path=None) -> None:
    """Оператор снял отметку: пара слоя этого поколения — не эталон. Копии
    этапов слоя уходят; `verified.json` хранит снятие. Рабочие `snapshots/` живут."""
    base = _base(base_path)
    pdir = pair_dir(uid, generation, base)
    if not pdir.is_dir():
        return
    for stage in LAYERS[layer]["stages"]:
        if (pdir / stage).is_dir():
            shutil.rmtree(pdir / stage)
    _write_verified(uid, generation, layer, False, base)


def drop_snapshots(uid, base_path=None) -> None:
    """Сменилась картинка листа (перезагрузка оригинала, откат за рамку): все
    рабочие снимки — с прежних пикселей, их больше не к чему прикладывать.
    `pairs/` не трогаются: там пары прежней картинки с её sha в `verified.json`.
    Звать после коммита."""
    d = _base(base_path) / str(uid) / SNAPSHOTS_DIR
    try:
        if d.is_dir():
            shutil.rmtree(d)
            logger.info("sheet_pairs %s: снимки прежней картинки сняты", uid)
    except OSError as exc:
        logger.warning("sheet_pairs %s: снимки прежней картинки не сняты: %s", uid, exc,
                       extra={"uid": str(uid), "event": "snapshots_drop_failed"})


# ── таблица отката (п. 25, В9) ─────────────────────────────────────────────

def _snapshot_paths(stage: str, side: str) -> Iterable[Tuple[str, str]]:
    sub = f"{SNAPSHOTS_DIR}/{stage}/{side}"
    names = [name for _s, name, _r in STAGE_FILES[stage][side]]
    if stage == "fxml":
        names = [FXML_GRAPH_FILE]
    for name in names + [SNAPSHOT_META]:
        yield sub, name
    if side == AFTER:
        # счётчики правок живут и умирают с «после» этапа: откат, снявший
        # подтверждение, начинает счёт заново
        yield f"{SNAPSHOTS_DIR}/{stage}", EDITS_FILE


def rollback_files() -> Dict[str, Tuple[Tuple[str, str], ...]]:
    """{значение ArtifactType: ((подкаталог, имя), ...)} — снимки с файлами владельца."""
    out: Dict[str, list] = {}
    for (stage, side), owner in ROLLBACK_OWNER.items():
        if owner is not None:
            out.setdefault(owner, []).extend(_snapshot_paths(stage, side))
    return {k: tuple(v) for k, v in out.items()}


def rollback_kept_files() -> Dict[Tuple[str, str], str]:
    """Снимки, которые откат оставляет (как и их источник) — с причиной."""
    return {path: "снимок «до» привязки — копия ocr_result.json, живёт вместе с ним до п. 27а"
            for (stage, side), owner in ROLLBACK_OWNER.items() if owner is None
            for path in _snapshot_paths(stage, side)}
