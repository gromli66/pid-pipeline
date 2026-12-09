# -*- coding: utf-8 -*-
"""Выгрузка набора «выход автомата / правка оператора» (Ф1-Д.5).

`tools/pair_bench.py --export DIR` — на синтетическом хранилище
`storage/diagrams/<uid>/<stage>/` по `docs/DATA_FORMATS.md` (реальных листов в
CI нет). Фиксируются утверждения, ошибка в которых испортила бы набор ТИХО:

1. **Воспроизводимость.** Два запуска на тех же данных → побайтно те же файлы.
2. **Перекрёстки по маскам.** Правка маски видна, даже когда точки равны.
3. **Двойники.** Повторно загруженный лист (те же пиксели в другом PNG)
   отсеян, а не выгружен второй раз.
4. **Неполный лист.** Слоя нет или он битый → в meta null, файла нет;
   соседние слои при этом выгружены.
5. **Тождество узлов графа** — по геометрии и классу, `id` не трогаются.
"""
import json
import sqlite3
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tools import pair_bench  # noqa: E402

np = pytest.importorskip("numpy")
Image = pytest.importorskip("PIL.Image")

UID_A = "aaaa0001-0000-0000-0000-000000000000"
UID_B = "bbbb0002-0000-0000-0000-000000000000"
UID_C = "cccc0003-0000-0000-0000-000000000000"


# --------------------------------------------------------------------------
# Синтетическое хранилище
# --------------------------------------------------------------------------

def _json(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")


def _sheet_pixels(seed: int):
    rng = np.random.default_rng(seed)
    return (rng.random((60, 80)) > 0.5).astype(np.uint8) * 255


def _image(path: Path, pixels, mode="L", compress=6) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    img = Image.fromarray(pixels)
    if mode != "L":
        img = img.convert(mode)
    img.save(path, compress_level=compress)


def _mask(path: Path, points, shape=(60, 80), size=5) -> None:
    arr = np.zeros(shape, dtype=np.uint8)
    half = size // 2
    for x, y in points:
        arr[y - half:y + half + 1, x - half:x + half + 1] = 255
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.fromarray(arr).save(path)


def _node(nid, x, y, cls="armatura_ruchn", w=80, h=80, **extra):
    node = {"id": nid, "type": "equipment", "class_name": cls,
            "centroid": [y, x],                       # ⚠ [y, x]
            "bbox": [x - w / 2, y - h / 2, x + w / 2, y + h / 2]}
    node.update(extra)
    return node


def _full_sheet(diagram: Path, seed: int = 1) -> None:
    """Лист со всеми слоями. Граф оператора ПЕРЕНУМЕРОВАН (как после
    пересборки): тождество узлов обязано держаться на геометрии."""
    _image(diagram / "original" / "image.png", _sheet_pixels(seed))
    det = diagram / "detection"
    det.mkdir(parents=True)
    (det / "yolo_predicted.txt").write_text(
        "1 0.100000 0.100000 0.020000 0.020000\n", encoding="utf-8")
    (det / "yolo_validated.txt").write_text(
        "1 0.100000 0.100000 0.020000 0.020000\n"
        "2 0.500000 0.500000 0.020000 0.020000\n", encoding="utf-8")
    j = diagram / "junction"
    same = [(10, 10), (30, 30)]
    _json(j / "points.json", {"junctions": [list(p) for p in same], "bridges": []})
    _json(j / "points_validated.json",
          {"junctions": [{"x": x, "y": y, "size": 5} for x, y in same],
           "bridges": []})
    _mask(j / "junction_mask.png", same)
    _mask(j / "bridge_mask.png", [])
    _mask(j / "junction_mask_validated.png", same + [(60, 40)])
    _mask(j / "bridge_mask_validated.png", [(50, 10)])
    _json(diagram / "graph" / "graph.json", {"nodes": [
        _node("node_1", 100, 100),
        _node("node_2", 300, 100),
        _node("parconn_1", 200, 200, cls=None, w=0, h=0, type="connector"),
        _node("node_3", 500, 500, cls="klapan"),
    ], "links": [
        {"id": "edge_1", "source": "node_1", "target": "node_2",
         "diameter_text": "Dv50"},
        {"id": "edge_2", "source": "node_2", "target": "parconn_1"},
    ]})
    _json(diagram / "graph" / "graph_validated.json", {"nodes": [
        _node("node_7", 100, 100),                         # тот же, новый id
        _node("node_8", 320, 100),                         # сдвинут на 20 px
        _node("parconn_4", 200, 200, cls=None, w=0, h=0, type="connector"),
        _node("node_9", 500, 500, cls="zadvizhka"),        # сменён класс
        _node("node_10", 900, 900),                        # дорисован
    ], "links": [
        {"id": "edge_5", "source": "node_8", "target": "node_7",
         "diameter_text": "Dv80"},                         # Ду исправлен
        {"id": "edge_6", "source": "parconn_4", "target": "node_8"},
        {"id": "edge_7", "source": "node_10", "target": "node_7"},
    ]})
    _json(diagram / "ocr" / "ocr_result.json",
          {"target": [{"bbox": [0, 0, 10, 5], "text": "10LAA01"}],
           "secondary": []})
    _json(diagram / "ocr_binding" / "ocr_binding.json",
          {"version": 2, "bindings": [{"node_id": "node_7", "text": "10LAA01"}],
           "edited_blocks": []})


def _tree(root: Path) -> dict:
    return {p.relative_to(root).as_posix(): p.read_bytes()
            for p in sorted(root.rglob("*")) if p.is_file()}


def _meta(out: Path, uid: str) -> dict:
    return json.loads((out / uid / "meta.json").read_text(encoding="utf-8"))


@pytest.fixture()
def storage(tmp_path):
    root = tmp_path / "diagrams"
    _full_sheet(root / UID_A)
    return root


# --------------------------------------------------------------------------
# 1. Воспроизводимость
# --------------------------------------------------------------------------

def test_two_runs_give_identical_files(storage, tmp_path):
    first, second = tmp_path / "out1", tmp_path / "out2"
    pair_bench.export_dataset(storage, first, code="c0ffee")
    pair_bench.export_dataset(storage, second, code="c0ffee")

    a, b = _tree(first), _tree(second)
    assert a == b
    assert f"{UID_A}/graph/edits.json" in a           # сравнивали не пустоту


def test_rerun_into_the_same_dir_replaces_the_previous_export(storage, tmp_path):
    out = tmp_path / "out"
    pair_bench.export_dataset(storage, out, code="c0ffee")
    before = _tree(out)
    (storage / UID_A / "ocr" / "ocr_result.json").unlink()   # слой исчез

    pair_bench.export_dataset(storage, out, code="c0ffee")

    after = _tree(out)
    assert f"{UID_A}/ocr/result.json" in before
    assert f"{UID_A}/ocr/result.json" not in after    # не остался от прошлого
    assert _meta(out, UID_A)["layers"]["ocr.result"] is None


def test_foreign_non_empty_dir_is_not_overwritten(storage, tmp_path):
    out = tmp_path / "precious"
    out.mkdir()
    (out / "thesis.docx").write_bytes(b"x")

    assert pair_bench.main(["--storage", str(storage), "--export", str(out)]) == 2
    assert (out / "thesis.docx").exists()


def test_layout_of_the_sheet_dir(storage, tmp_path):
    out = tmp_path / "out"
    pair_bench.export_dataset(storage, out, code="c0ffee")

    assert sorted(_tree(out / UID_A)) == [
        "detection/predicted.txt", "detection/validated.txt",
        "graph/auto.json", "graph/edits.json", "graph/operator.json",
        "junction/auto.json", "junction/operator.json",
        "meta.json", "ocr/binding.json", "ocr/result.json", "original.png"]
    # Копии байт в байт: id и parconn_* графа не тронуты.
    src = storage / UID_A
    assert (out / UID_A / "graph" / "auto.json").read_bytes() == \
        (src / "graph" / "graph.json").read_bytes()
    assert (out / UID_A / "graph" / "operator.json").read_bytes() == \
        (src / "graph" / "graph_validated.json").read_bytes()
    assert (out / UID_A / "original.png").read_bytes() == \
        (src / "original" / "image.png").read_bytes()


# --------------------------------------------------------------------------
# 2. Перекрёстки по маскам
# --------------------------------------------------------------------------

def test_junction_layers_come_from_masks_not_points(storage, tmp_path):
    """points_validated == points, а маска правлена: правка обязана доехать."""
    out = tmp_path / "out"
    pair_bench.export_dataset(storage, out, code="c0ffee")

    auto = json.loads((out / UID_A / "junction" / "auto.json").read_text("utf-8"))
    oper = json.loads((out / UID_A / "junction" / "operator.json").read_text("utf-8"))
    assert auto["junctions"] == [[10.0, 10.0], [30.0, 30.0]]
    assert oper["junctions"] == [[10.0, 10.0], [30.0, 30.0], [60.0, 40.0]]
    assert (auto["bridges"], oper["bridges"]) == ([], [[50.0, 10.0]])
    assert oper["source"] == "mask"


def test_junction_masks_of_different_size_still_export(storage, tmp_path):
    _mask(storage / UID_A / "junction" / "junction_mask_validated.png",
          [(10, 10)], shape=(90, 120))
    out = tmp_path / "out"
    pair_bench.export_dataset(storage, out, code="c0ffee")

    oper = json.loads((out / UID_A / "junction" / "operator.json").read_text("utf-8"))
    assert oper["shape_hw"] == [90, 120]
    assert oper["bridge_shape_hw"] == [60, 80]        # расхождение видно


# --------------------------------------------------------------------------
# 3. Двойники
# --------------------------------------------------------------------------

def test_reuploaded_sheet_is_dropped_by_pixel_fingerprint(storage, tmp_path):
    """Тот же лист, пересохранённый RGB с другим сжатием — двойник."""
    _image(storage / UID_B / "original" / "image.png", _sheet_pixels(1),
           mode="RGB", compress=1)
    _json(storage / UID_B / "graph" / "graph.json", {"nodes": [], "links": []})
    _full_sheet(storage / UID_C, seed=2)              # другой лист
    out = tmp_path / "out"

    index = pair_bench.export_dataset(storage, out, code="c0ffee")

    assert index["sheets"] == [UID_A, UID_C]
    assert index["dropped"] == {UID_B: {"reason": "duplicate", "of": UID_A}}
    assert not (out / UID_B).exists()
    assert _meta(out, UID_A)["duplicates"] == [UID_B]


def test_twin_with_more_operator_work_wins(tmp_path):
    """Остаётся лист, где слоёв больше, а не тот, у кого uid меньше."""
    root = tmp_path / "diagrams"
    _image(root / UID_A / "original" / "image.png", _sheet_pixels(1))
    _full_sheet(root / UID_B, seed=1)

    index = pair_bench.export_dataset(root, tmp_path / "out", code="c0ffee")

    assert index["sheets"] == [UID_B]
    assert index["dropped"][UID_A] == {"reason": "duplicate", "of": UID_B}


def test_frame_cleaning_does_not_hide_a_twin(storage, tmp_path):
    """Отпечаток — по загрузке до очистки рамки (`image_raw.png`)."""
    sheet_a = storage / UID_A / "original"
    (sheet_a / "image_raw.png").write_bytes((sheet_a / "image.png").read_bytes())
    cleaned = _sheet_pixels(1)
    cleaned[:5, :] = 0                                  # рамку стёрли
    _image(sheet_a / "image.png", cleaned)
    _image(storage / UID_B / "original" / "image.png", _sheet_pixels(1))

    index = pair_bench.export_dataset(storage, tmp_path / "out", code="c0ffee")

    assert index["dropped"] == {UID_B: {"reason": "duplicate", "of": UID_A}}
    meta = _meta(tmp_path / "out", UID_A)
    assert meta["image"]["fingerprint_of"] == "original/image_raw.png"


# --------------------------------------------------------------------------
# 4. Неполный и битый лист
# --------------------------------------------------------------------------

def test_sheet_without_layers_gets_null(tmp_path):
    root = tmp_path / "diagrams"
    _image(root / UID_A / "original" / "image.png", _sheet_pixels(1))
    _json(root / UID_A / "graph" / "graph.json", {"nodes": [], "links": []})
    out = tmp_path / "out"

    pair_bench.export_dataset(root, out, code=None)

    meta = _meta(out, UID_A)
    layers = meta["layers"]
    assert layers["original"] == "original.png"
    assert layers["graph.auto"] == "graph/auto.json"
    for name in ("detection.predicted", "detection.validated", "graph.operator",
                 "graph.edits", "junction.auto", "junction.operator",
                 "ocr.result", "ocr.binding"):
        assert layers[name] is None, name
    assert sorted(_tree(out / UID_A)) == ["graph/auto.json", "meta.json",
                                          "original.png"]
    # Без БД — всё, что из БД, null; версии кода нет — тоже null.
    for field in ("project", "station", "station_profile_version", "album",
                  "sheet_type", "designation_type", "number", "status"):
        assert meta[field] is None, field
    assert meta["versions"] == {"code": None, "detection_model": None,
                                "weights": None}
    assert set(meta["verified"].values()) == {None}
    assert meta["in_db"] is False


def test_sheet_without_original_is_exported_without_fingerprint(tmp_path):
    root = tmp_path / "diagrams"
    _json(root / UID_A / "graph" / "graph.json", {"nodes": [], "links": []})

    index = pair_bench.export_dataset(root, tmp_path / "out", code=None)

    meta = _meta(tmp_path / "out", UID_A)
    assert index["sheets"] == [UID_A]
    assert meta["layers"]["original"] is None
    assert meta["image"]["sha256_pixels"] is None


def test_empty_sheet_dir_is_dropped_not_exported(tmp_path):
    root = tmp_path / "diagrams"
    (root / UID_A / "detection").mkdir(parents=True)

    index = pair_bench.export_dataset(root, tmp_path / "out", code=None)

    assert index["sheets"] == []
    assert index["dropped"] == {UID_A: {"reason": "no_layers"}}


def test_broken_json_becomes_null_with_reason(storage, tmp_path):
    (storage / UID_A / "graph" / "graph_validated.json").write_text(
        '{"nodes": [', encoding="utf-8")
    (storage / UID_A / "ocr_binding" / "ocr_binding.json").write_text(
        "", encoding="utf-8")
    out = tmp_path / "out"

    pair_bench.export_dataset(storage, out, code="c0ffee")

    meta = _meta(out, UID_A)
    assert meta["layers"]["graph.operator"] is None
    assert meta["layers"]["graph.edits"] is None      # не из чего строить
    assert meta["layers"]["ocr.binding"] is None
    assert meta["broken"]["graph.operator"].startswith("JSONDecodeError")
    assert meta["broken"]["ocr.binding"].startswith("JSONDecodeError")
    assert meta["layers"]["graph.auto"] == "graph/auto.json"   # сосед цел
    assert not (out / UID_A / "graph" / "operator.json").exists()


def test_json_that_is_not_a_graph_is_broken(storage, tmp_path):
    _json(storage / UID_A / "graph" / "graph.json", [1, 2, 3])
    pair_bench.export_dataset(storage, tmp_path / "out", code="c0ffee")

    assert "nodes" in _meta(tmp_path / "out", UID_A)["broken"]["graph.auto"]


def test_broken_yolo_and_broken_png_are_null(storage, tmp_path):
    (storage / UID_A / "detection" / "yolo_validated.txt").write_text(
        "1 0.1 nan-ish\n", encoding="utf-8")
    (storage / UID_A / "junction" / "bridge_mask.png").write_bytes(b"not a png")
    out = tmp_path / "out"

    pair_bench.export_dataset(storage, out, code="c0ffee")

    meta = _meta(out, UID_A)
    assert meta["layers"]["detection.validated"] is None
    assert meta["layers"]["junction.auto"] is None
    assert meta["layers"]["junction.operator"] == "junction/operator.json"
    assert set(meta["broken"]) == {"detection.validated", "junction.auto"}


def test_broken_original_does_not_kill_the_sheet(storage, tmp_path):
    (storage / UID_A / "original" / "image.png").write_bytes(b"\x89PNG broken")
    index = pair_bench.export_dataset(storage, tmp_path / "out", code="c0ffee")

    meta = _meta(tmp_path / "out", UID_A)
    assert index["sheets"] == [UID_A]
    assert meta["layers"]["original"] is None
    assert "original" in meta["broken"]
    assert meta["image"]["sha256_pixels"] is None


# --------------------------------------------------------------------------
# 5. Журнал правок графа
# --------------------------------------------------------------------------

def test_graph_edit_log_matches_nodes_by_geometry_and_class(storage, tmp_path):
    out = tmp_path / "out"
    pair_bench.export_dataset(storage, out, code="c0ffee")
    log = json.loads((out / UID_A / "graph" / "edits.json").read_text("utf-8"))

    # Перенумерация — не правка: узлы сопоставлены, id остались как в файлах.
    assert log["node_map"] == [["node_1", "node_7"], ["node_2", "node_8"],
                               ["node_3", "node_9"], ["parconn_1", "parconn_4"]]
    assert log["counts"] == {"node_added": 1, "node_moved": 1,
                             "node_retyped": 1, "edge_added": 1,
                             "edge_diameter_changed": 1}
    moved = [e for e in log["edits"] if e["op"] == "node_moved"]
    assert moved == [{"op": "node_moved", "before": "node_2", "after": "node_8",
                      "class": "armatura_ruchn", "shift_xy": [20.0, 0.0]}]
    added = [e for e in log["edits"] if e["op"] == "node_added"]
    assert added[0]["after"] == "node_10"
    assert added[0]["xy"] == [900.0, 900.0]


def test_centroid_axis_is_read_as_y_x():
    """⚠ `centroid` — `[y, x]`: сдвиг по y обязан выйти сдвигом по y."""
    before = {"nodes": [{"id": "a", "type": "junction", "centroid": [100, 50]}],
              "links": []}
    after = {"nodes": [{"id": "b", "type": "junction", "centroid": [104, 50]}],
             "links": []}

    log = pair_bench.graph_edit_log(before, after)

    assert log["edits"] == [{"op": "node_moved", "before": "a", "after": "b",
                             "class": "junction", "shift_xy": [0.0, 4.0]}]


def test_removed_node_takes_its_edges_with_it():
    before = {"nodes": [_node("n1", 0, 0), _node("n2", 100, 0)],
              "links": [{"id": "e1", "source": "n1", "target": "n2"}]}
    after = {"nodes": [_node("m1", 0, 0)], "links": []}

    log = pair_bench.graph_edit_log(before, after)

    assert log["counts"] == {"node_removed": 1, "edge_removed": 1}


def test_parallel_edges_are_counted_with_multiplicity():
    nodes = [_node("n1", 0, 0, cls="unknow"), _node("n2", 100, 0, cls="unknow")]
    before = {"nodes": nodes, "links": [
        {"id": "e1", "source": "n1", "target": "n2"}]}
    after = {"nodes": nodes, "links": [
        {"id": "e1", "source": "n1", "target": "n2"},
        {"id": "e2", "source": "n2", "target": "n1"}]}

    log = pair_bench.graph_edit_log(before, after)

    assert log["counts"] == {"edge_added": 1}


# --------------------------------------------------------------------------
# OCR: source
# --------------------------------------------------------------------------

def test_ocr_source_defaults_to_surya_and_binding_inherits(storage, tmp_path):
    out = tmp_path / "out"
    pair_bench.export_dataset(storage, out, code="c0ffee")

    res = json.loads((out / UID_A / "ocr" / "result.json").read_text("utf-8"))
    bnd = json.loads((out / UID_A / "ocr" / "binding.json").read_text("utf-8"))
    assert res["source"] == "surya"
    assert res["target"][0]["text"] == "10LAA01"
    assert bnd["source"] == "surya"
    assert bnd["bindings"] == [{"node_id": "node_7", "text": "10LAA01"}]


def test_ocr_from_portal_is_marked_portal(storage, tmp_path):
    _json(storage / UID_A / "ocr" / "ocr_result.json",
          {"source": "portal", "target": [], "secondary": []})
    _json(storage / UID_A / "ocr_binding" / "ocr_binding.json",
          [{"node_id": "node_7", "text": "X"}])         # legacy: список
    out = tmp_path / "out"
    pair_bench.export_dataset(storage, out, code="c0ffee")

    res = json.loads((out / UID_A / "ocr" / "result.json").read_text("utf-8"))
    bnd = json.loads((out / UID_A / "ocr" / "binding.json").read_text("utf-8"))
    assert res["source"] == "portal"
    assert bnd == {"source": "portal",
                   "bindings": [{"node_id": "node_7", "text": "X"}]}


# --------------------------------------------------------------------------
# meta.json из БД
# --------------------------------------------------------------------------

def _sqlite_db(path: Path, rows) -> str:
    """Схема `diagrams`/`projects` в объёме, который читает выгрузка."""
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE projects (code TEXT PRIMARY KEY, name TEXT)")
    con.execute("CREATE TABLE diagrams (uid TEXT PRIMARY KEY, project_code TEXT,"
                " number INTEGER, original_filename TEXT, status TEXT,"
                " detection_model TEXT, is_deleted BOOLEAN, album TEXT)")
    con.execute("INSERT INTO projects VALUES ('thermohydraulics', 'Термогидравлика')")
    con.executemany("INSERT INTO diagrams VALUES (?,?,?,?,?,?,?,?)", rows)
    con.commit()
    con.close()
    return f"sqlite:///{path}"


def test_meta_reads_db_and_leaves_absent_columns_null(storage, tmp_path):
    url = _sqlite_db(tmp_path / "db.sqlite", [
        (UID_A, "thermohydraulics", 7, "лист 7.pdf", "validated_graph",
         "ensemble_v1", 0, "Альбом 3")])
    db = pair_bench.load_db_meta(url)
    out = tmp_path / "out"

    pair_bench.export_dataset(storage, out, db, code="c0ffee")

    meta = _meta(out, UID_A)
    assert (meta["project"], meta["project_name"]) == ("thermohydraulics",
                                                       "Термогидравлика")
    assert (meta["number"], meta["original_filename"]) == (7, "лист 7.pdf")
    assert meta["album"] == "Альбом 3"               # колонка есть — значение
    for field in ("station", "sheet_type", "designation_type"):
        assert meta[field] is None, field            # колонки нет — null
    assert meta["versions"]["code"] == "c0ffee"
    assert meta["versions"]["detection_model"] == "ensemble_v1"
    weights = meta["versions"]["weights"]
    assert weights["segmentation.weights"]["path"].endswith(".pth")
    assert weights["segmentation.weights"]["sha256"] is None   # файла нет тут
    # БД до 0014: колонок verified_* нет — флаги неизвестны, а не выведены
    # из статуса `validated_graph`.
    assert meta["verified"] == {"detection": None, "graph": None, "binding": None}
    assert meta["in_db"] is True


def _sqlite_db_0014(path: Path, rows) -> str:
    """Схема `diagrams` с колонками миграции 0014 (`app/models/diagram.py`)."""
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE projects (code TEXT PRIMARY KEY, name TEXT)")
    con.execute("CREATE TABLE diagrams (uid TEXT PRIMARY KEY, project_code TEXT,"
                " status TEXT, is_deleted BOOLEAN, station TEXT,"
                " station_profile_version INTEGER, verified_detection BOOLEAN,"
                " verified_graph BOOLEAN, verified_binding BOOLEAN,"
                " sheet_type TEXT, designation_type TEXT)")
    con.executemany("INSERT INTO diagrams VALUES (?,?,?,?,?,?,?,?,?,?,?)", rows)
    con.commit()
    con.close()
    return f"sqlite:///{path}"


def test_0014_columns_reach_meta(storage, tmp_path):
    """Ф1-Д.5: `designation_type` (а не `notation_type`) и флаги из `verified_*`."""
    url = _sqlite_db_0014(tmp_path / "db.sqlite", [
        (UID_A, "thermohydraulics", "validated_bbox", 0, "station_a", None,
         1, 0, None, "scan", "kks")])
    out = tmp_path / "out"

    pair_bench.export_dataset(storage, out, pair_bench.load_db_meta(url), code=None)

    meta = _meta(out, UID_A)
    assert (meta["station"], meta["sheet_type"], meta["designation_type"]) == (
        "station_a", "scan", "kks")
    assert meta["station_profile_version"] is None
    assert "notation_type" not in meta
    # Флаги — ровно колонки: graph=false при статусе, «дошедшем» до детекции,
    # binding NULL → null; из статуса ничего не выводится.
    assert meta["verified"] == {"detection": True, "graph": False, "binding": None}


def test_deleted_in_db_is_not_exported(storage, tmp_path):
    url = _sqlite_db(tmp_path / "db.sqlite", [
        (UID_A, "thermohydraulics", 7, "x.pdf", "completed", None, 1, None)])
    index = pair_bench.export_dataset(storage, tmp_path / "out",
                                      pair_bench.load_db_meta(url), code=None)

    assert index["sheets"] == []
    assert index["dropped"] == {UID_A: {"reason": "deleted_in_db"}}


@pytest.mark.parametrize("row, expected", [
    (None, {"detection": None, "graph": None, "binding": None}),
    ({"status": "completed"}, {"detection": None, "graph": None, "binding": None}),
    ({"status": "detected", "verified_detection": True, "verified_graph": False,
      "verified_binding": None}, {"detection": True, "graph": False, "binding": None}),
    ({"verified_detection": 1, "verified_graph": 0, "verified_binding": 1},
     {"detection": True, "graph": False, "binding": True}),
], ids=["no-row", "status-only", "columns", "sqlite-ints"])
def test_verified_flags_come_from_columns_not_status(row, expected):
    flags = pair_bench.verified_flags(row)
    assert flags == expected
    for value in flags.values():
        assert value is None or isinstance(value, bool)


def test_unreachable_db_refuses_instead_of_exporting_nulls(storage, tmp_path):
    url = f"sqlite:///{tmp_path / 'nope' / 'db.sqlite'}"
    out = tmp_path / "out"

    assert pair_bench.main(["--storage", str(storage), "--export", str(out),
                            "--db-url", url]) == 2
    assert not out.exists()


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------

def test_cli_export_end_to_end(storage, tmp_path, capsys):
    out = tmp_path / "out"
    assert pair_bench.main(["--storage", str(storage), "--export", str(out)]) == 0
    assert "выгружено листов: 1" in capsys.readouterr().out
    index = json.loads((out / "index.json").read_text("utf-8"))
    assert index["kind"] == "pair_bench_export"


def test_cli_export_of_nothing_is_not_green(tmp_path):
    empty = tmp_path / "diagrams"
    empty.mkdir()
    assert pair_bench.main(["--storage", str(empty),
                            "--export", str(tmp_path / "out")]) == 2


def test_cli_export_is_a_separate_mode(storage, tmp_path):
    with pytest.raises(SystemExit):
        pair_bench.main(["--storage", str(storage), "--export",
                         str(tmp_path / "out"), "--check"])


# --------------------------------------------------------------------------
# Red-team
# --------------------------------------------------------------------------

def test_export_inside_storage_is_refused(storage):
    """Иначе второй запуск увидел бы выгрузку как ещё один лист."""
    with pytest.raises(FileExistsError):
        pair_bench.export_dataset(storage, storage / "out", code=None)
    with pytest.raises(FileExistsError):
        pair_bench.export_dataset(storage, storage.parent, code=None)


def test_export_onto_a_file_is_refused(storage, tmp_path):
    target = tmp_path / "file.txt"
    target.write_text("x", encoding="utf-8")
    assert pair_bench.main(["--storage", str(storage), "--export",
                            str(target)]) == 2
    assert target.read_text(encoding="utf-8") == "x"


def test_garbage_inside_a_valid_graph_does_not_kill_the_export(storage, tmp_path):
    _json(storage / UID_A / "graph" / "graph_validated.json",
          {"nodes": [{"id": "n", "centroid": [None, 5]}], "links": []})
    _full_sheet(storage / UID_C, seed=2)

    index = pair_bench.export_dataset(storage, tmp_path / "out", code=None)

    meta = _meta(tmp_path / "out", UID_A)
    assert index["sheets"] == [UID_A, UID_C]
    assert meta["layers"]["graph.operator"] == "graph/operator.json"
    assert meta["layers"]["graph.edits"] is None
    assert meta["broken"]["graph.edits"].startswith("TypeError")


@pytest.mark.parametrize("mode", ["1", "P", "LA"])
def test_masks_in_other_png_modes_are_not_read_as_empty(tmp_path, mode):
    """Маска в `1`/`P`/`LA` раньше читалась бы пустой («> 127» по индексам)."""
    arr = np.zeros((40, 40), dtype=np.uint8)
    arr[10:15, 10:15] = 255
    path = tmp_path / f"mask_{mode}.png"
    Image.fromarray(arr).convert(mode).save(path)

    assert pair_bench.mask_points(pair_bench._binary_mask(path)) == [(12.0, 12.0)]


# --------------------------------------------------------------------------
# Ревью Fable (R1–R4): случаи из probe.py ревьюера
# --------------------------------------------------------------------------

def test_typo_in_storage_does_not_wipe_the_previous_export(storage, tmp_path):
    """R1: `--storage <опечатка>` → ни одного листа; прошлая выгрузка цела."""
    out = tmp_path / "out"
    assert pair_bench.main(["--storage", str(storage), "--export", str(out)]) == 0
    before = _tree(out)

    assert pair_bench.main(["--storage", str(tmp_path / "nope"),
                            "--export", str(out)]) == 2

    assert _tree(out) == before


def test_all_sheets_dropped_does_not_wipe_the_previous_export(storage, tmp_path):
    """R1: все листы отсеяны (удалены в БД) → прошлая выгрузка цела."""
    out = tmp_path / "out"
    pair_bench.export_dataset(storage, out, code="c0ffee")
    before = _tree(out)

    index = pair_bench.export_dataset(
        storage, out, db_meta={UID_A: {"is_deleted": True}}, code="c0ffee")

    assert index["sheets"] == []
    assert _tree(out) == before


def test_yolo_with_inf_class_is_broken_not_a_crash(storage, tmp_path):
    """R2: `int(float("inf"))` — OverflowError, а не ValueError."""
    _full_sheet(storage / UID_C, seed=2)
    (storage / UID_C / "detection" / "yolo_predicted.txt").write_text(
        "inf 0.5 0.5 0.1 0.1\n", encoding="utf-8")
    out = tmp_path / "out"

    index = pair_bench.export_dataset(storage, out, code="c0ffee")

    assert index["sheets"] == [UID_A, UID_C]
    meta = _meta(out, UID_C)
    assert meta["layers"]["detection.predicted"] is None
    assert "detection.predicted" in meta["broken"]
    assert meta["layers"]["detection.validated"] == "detection/validated.txt"


def test_broken_raw_does_not_drop_a_good_original(storage, tmp_path):
    """R3-Б: битый image_raw.png не снимает исправный image.png.

    Отпечаток при этом null, а не по очищенному image.png (Ф1-Д.5: отпечаток
    всегда по пикселям загрузки — одно пространство для всех листов).
    """
    (storage / UID_A / "original" / "image_raw.png").write_bytes(b"not a png")
    out = tmp_path / "out"

    pair_bench.export_dataset(storage, out, code="c0ffee")

    meta = _meta(out, UID_A)
    assert meta["layers"]["original"] == "original.png"
    assert (out / UID_A / "original.png").read_bytes() == \
        (storage / UID_A / "original" / "image.png").read_bytes()
    assert meta["image"]["fingerprint_of"] is None
    assert meta["image"]["sha256_pixels"] is None
    assert "original" not in meta["broken"]
    assert "original.raw" in meta["broken"]


def test_fingerprint_is_always_of_the_upload_pixels(storage, tmp_path):
    """Отпечаток не скачет между image_raw и image: при битом raw очищенный
    image.png не подставляется и ложного двойника не даёт."""
    sheet_a = storage / UID_A / "original"
    cleaned = _sheet_pixels(1)
    cleaned[:5, :] = 0                                  # рамку стёрли
    _image(sheet_a / "image.png", cleaned)
    (sheet_a / "image_raw.png").write_bytes(b"not a png")
    # B — другой лист, чья ЗАГРУЗКА совпала с очищенным A пиксель в пиксель.
    _image(storage / UID_B / "original" / "image.png", cleaned)
    _json(storage / UID_B / "graph" / "graph.json", {"nodes": [], "links": []})
    out = tmp_path / "out"

    index = pair_bench.export_dataset(storage, out, code="c0ffee")

    assert UID_B in index["sheets"] and UID_A in index["sheets"]
    assert UID_B not in index["dropped"] and UID_A not in index["dropped"]
    assert _meta(out, UID_A)["image"]["sha256_pixels"] is None
    meta_b = _meta(out, UID_B)
    assert meta_b["image"]["fingerprint_of"] == "original/image.png"
    assert meta_b["image"]["sha256_pixels"] is not None


def test_export_version_marks_the_meta_format():
    assert pair_bench.EXPORT_VERSION == 2


def test_truncated_original_is_broken_even_with_a_good_raw(storage, tmp_path):
    """R3-А: при целом image_raw.png обрезанный image.png не едет в набор."""
    orig = storage / UID_A / "original"
    (orig / "image_raw.png").write_bytes((orig / "image.png").read_bytes())
    data = (orig / "image.png").read_bytes()
    (orig / "image.png").write_bytes(data[:len(data) // 2])
    out = tmp_path / "out"

    index = pair_bench.export_dataset(storage, out, code="c0ffee")

    meta = _meta(out, UID_A)
    assert index["sheets"] == [UID_A]
    assert meta["layers"]["original"] is None
    assert not (out / UID_A / "original.png").exists()
    assert "original" in meta["broken"]


def test_broken_reason_has_no_machine_paths(storage, tmp_path):
    """R4: две машины (два пути хранилища) → побайтно одна выгрузка."""
    import shutil

    (storage / UID_A / "original" / "image_raw.png").write_bytes(b"not a png")
    (storage / UID_A / "junction" / "bridge_mask.png").write_bytes(b"not a png")
    other = tmp_path / "elsewhere" / "deeper" / "diagrams"
    shutil.copytree(storage, other)

    pair_bench.export_dataset(storage, tmp_path / "out1", code="c0ffee")
    pair_bench.export_dataset(other, tmp_path / "out2", code="c0ffee")

    meta_bytes = (tmp_path / "out1" / UID_A / "meta.json").read_text("utf-8")
    assert str(tmp_path) not in meta_bytes
    assert _meta(tmp_path / "out1", UID_A)["broken"]  # сравнивали не пустоту
    assert _tree(tmp_path / "out1") == _tree(tmp_path / "out2")


# --------------------------------------------------------------------------
# Ревью Fable, круг 2 (R2-1): причину собирает код, а не str(exc)
# --------------------------------------------------------------------------

@pytest.mark.parametrize("name", ["st\\or", pytest.param("st'or\"x", marks=pytest.mark.skipif(
    sys.platform == "win32", reason="кавычка в имени папки недопустима на win32"))])
def test_broken_reason_survives_paths_that_repr_escapes(tmp_path, name):
    """R2-1: PIL кладёт путь через %r — с экранированием он не вырезался бы.

    Linux-аналог Windows (`C:\\...` у repr — с удвоенными косыми): каталог
    хранилища с обратной косой или кавычками в имени.
    """
    import shutil

    plain = tmp_path / "plain" / "diagrams"
    _full_sheet(plain / UID_A, seed=1)
    (plain / UID_A / "original" / "image_raw.png").write_bytes(b"not a png")
    (plain / UID_A / "junction" / "bridge_mask.png").write_bytes(b"not a png")
    (plain / UID_A / "graph" / "graph_validated.json").write_text(
        '{"nodes": [', encoding="utf-8")
    odd = tmp_path / name / "diagrams"
    shutil.copytree(plain, odd)

    pair_bench.export_dataset(plain, tmp_path / "out1", code="c0ffee")
    pair_bench.export_dataset(odd, tmp_path / "out2", code="c0ffee")

    broken = _meta(tmp_path / "out2", UID_A)["broken"]
    assert set(broken) == {"original.raw", "junction.auto", "graph.operator"}
    for reason in broken.values():
        assert tmp_path.name not in reason       # ни одного абсолютного пути
        assert "diagrams" not in reason and UID_A not in reason
    assert broken["original.raw"] == \
        "UnidentifiedImageError (original/image_raw.png)"
    assert broken["graph.operator"].startswith("JSONDecodeError: ")
    assert broken["graph.operator"].endswith(" (graph/graph_validated.json)")
    assert _tree(tmp_path / "out1") == _tree(tmp_path / "out2")


def test_broken_reason_on_windows_paths():
    """R2-1: путь Windows в сообщении PIL — в причине только путь слоя."""
    from pathlib import PureWindowsPath

    from PIL import UnidentifiedImageError

    sheet = PureWindowsPath(r"C:\data\storage\diagrams") / UID_A
    path = sheet / "original" / "image_raw.png"
    exc = UnidentifiedImageError("cannot identify image file %r" % str(path))

    assert pair_bench._broken_reason(exc, path, sheet) == \
        "UnidentifiedImageError (original/image_raw.png)"
    assert pair_bench._broken_reason(
        PermissionError(13, "Permission denied", str(path)), path, sheet) == \
        "PermissionError: Permission denied (original/image_raw.png)"
