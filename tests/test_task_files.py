# -*- coding: utf-8 -*-
"""Файлы задач: черновик + `os.replace` при совпадении поколения (В4, шаг 2; 08.12).

Клетки:
  1. задача прошлого поколения (лист откатили, пока она шла) файл не пишет:
     цель не тронута, черновика не осталось, `StaleGenerationError`;
  2. то же поколение — файл записан, байты те же, что у прежней прямой записи;
  3. обрыв посреди записи — цель цела (прежний `open("w")` её усекал);
  4. сторож по коду: задачи воркера пишут выходы только через `task_files`
     (прямые `cv2.imwrite` / `open(..., "w")` / `write_text` — по списку
     исключений, у каждого своя атомарная запись).
"""
import json
import re
from pathlib import Path

import pytest

from tests.test_sheet_generation import _add_sheet, _sqlite_session
from worker.utils import generation_guard, task_files

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def sheet(monkeypatch):
    factory, engine = _sqlite_session()
    s = factory()
    uid = str(_add_sheet(s, 1, generation=2).uid)
    s.close()
    import app.db.session as session_mod
    monkeypatch.setattr(session_mod, "SessionLocal", factory)
    yield uid
    generation_guard.release()
    engine.dispose()


def test_stale_task_does_not_replace_file(tmp_path, sheet):
    target = tmp_path / "points.json"
    target.write_text('{"new": "generation"}', encoding="utf-8")
    generation_guard.bind(sheet, 1)                       # задача поколения 1
    with pytest.raises(generation_guard.StaleGenerationError):
        task_files.write_json(target, {"old": 1}, indent=2)
    assert target.read_text(encoding="utf-8") == '{"new": "generation"}'
    assert list(tmp_path.iterdir()) == [target], "черновик остался"


def test_same_generation_writes_identical_bytes(tmp_path, sheet):
    doc = {"junctions": [[1, 2]], "bridges": [], "имя": "т"}
    ref = tmp_path / "ref.json"
    with open(ref, "w", encoding="utf-8") as f:
        json.dump(doc, f, ensure_ascii=False, indent=2)
    generation_guard.bind(sheet, 2)
    out = task_files.write_json(tmp_path / "out.json", doc, encoding="utf-8",
                                ensure_ascii=False, indent=2)
    assert out.read_bytes() == ref.read_bytes()


def test_imwrite_keeps_format_and_bytes(tmp_path):
    cv2 = pytest.importorskip("cv2")
    np = pytest.importorskip("numpy")
    img = np.zeros((8, 8), dtype=np.uint8)
    img[2:5, 3:6] = 255
    ref = tmp_path / "ref.png"
    assert cv2.imwrite(str(ref), img)
    out = task_files.imwrite(tmp_path / "mask.png", img)
    assert out.read_bytes() == ref.read_bytes()


def test_crash_mid_write_keeps_target(tmp_path):
    target = tmp_path / "ocr_result.json"
    target.write_text("прежний", encoding="utf-8")

    def _boom(tmp):
        tmp.write_text('{"target": [', encoding="utf-8")
        raise OSError("нет места")

    with pytest.raises(OSError):
        task_files.atomic_write(target, _boom)
    assert target.read_text(encoding="utf-8") == "прежний"
    assert list(tmp_path.iterdir()) == [target]


#: Прямые записи, у которых своя атомарность (черновик + replace) — не выход этапа
#: по месту. Остальное — через `worker/utils/task_files.py`.
_ALLOWED = {
    ("graph.py", "open(tmp_fxml_path, 'w'"),
    ("direction.py", 'open(tmp_path, "w"'),
}
_DIRECT = re.compile(
    r"cv2\.imwrite\(|\bopen\([^)]*['\"]w['\"]|(?<!task_files)\.write_text\(|\.write_bytes\(")


def test_worker_tasks_write_outputs_through_task_files():
    offenders = []
    for path in sorted((ROOT / "worker" / "tasks").glob("*.py")):
        for no, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            code = line.split("#", 1)[0]
            if not _DIRECT.search(code):
                continue
            if any(path.name == f and frag in code for f, frag in _ALLOWED):
                continue
            if path.name == "layout.py":      # свой `_atomic_write_json`
                continue
            offenders.append(f"{path.name}:{no}: {code.strip()}")
    assert not offenders, "\n".join(offenders)
