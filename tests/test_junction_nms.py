"""П. 11 плана работ (J-S1): подавление повторов перекрёстков по радиусу.

Жадный NMS по радиусу внутри одной головы (перекрёстки отдельно от мостов):
точки идут по убыванию уверенности, точка гасит все более слабые в радиусе R
(евклидово, включительно — как `cKDTree.query_ball_point` в судье
`_scratch/junction_2026-09/scripts/judge_j1.py --nms`). Погашенная точка
никого не гасит. Ключ `junction_seg.nms_radius` по умолчанию отсутствует → выход
прежний бит в бит.
"""

import json
from pathlib import Path

import pytest

from modules.junction_segmentation.nms import suppress_within_radius


def _p(x, y, c):
    return {"x": x, "y": y, "confidence": c}


def test_radius_15_greedy():
    pts = [
        _p(100, 100, 0.9),   # A — сильнейшая
        _p(110, 100, 0.8),   # B — 10 px от A → гаснет
        _p(120, 100, 0.7),   # C — 20 px от A, 10 px от погашенной B → жива
        _p(100, 115, 0.6),   # D — ровно 15 px от A → гаснет (граница включительно)
        _p(300, 300, 0.5),   # E — далеко → жива
    ]
    out = suppress_within_radius(pts, 15)
    assert out == [pts[0], pts[2], pts[4]]
    # вход не мутирован
    assert len(pts) == 5


def test_greedy_by_confidence_not_list_order():
    # слабая стоит первой — гасить должна сильная
    pts = [_p(0, 0, 0.5), _p(5, 0, 0.9)]
    out = suppress_within_radius(pts, 15)
    assert out == [pts[1]]


def test_per_head():
    """Перекрёсток и мост в одной точке не гасят друг друга: NMS — внутри головы."""
    ji = pytest.importorskip("modules.junction_segmentation.inference")
    j = [_p(50, 50, 0.9), _p(55, 50, 0.8)]
    b = [_p(50, 50, 0.95)]
    out_j, out_b = ji.apply_radius_nms(j, b, 15)
    assert out_j == [j[0]]
    assert out_b == b


def test_key_absent_noop(tmp_path):
    """Без ключа в YAML радиус 0 → точки те же объекты, тот же порядок."""
    from app.services.project_loader import JunctionSegConfig
    assert JunctionSegConfig().nms_radius == 0
    pts = [_p(0, 0, 0.9), _p(3, 0, 0.8), _p(1, 1, 0.8)]
    assert suppress_within_radius(pts, 0) is pts
    assert suppress_within_radius(pts, None) is pts
    assert suppress_within_radius(pts, -5) is pts


def test_loader_reads_nms_radius_and_default(tmp_path):
    """Ключ доходит из YAML; боевой проект его не задаёт → выкл."""
    from app.services.project_loader import ProjectLoader
    root = Path(__file__).resolve().parents[1]
    prod_yaml = root / "configs/projects/thermohydraulics/thermohydraulics.yaml"
    loader = ProjectLoader(configs_dir=prod_yaml.parent.parent)
    prod = loader._parse_yaml(prod_yaml)
    assert prod.junction_seg.nms_radius == 0  # включение — после перемера на новой модели

    text = prod_yaml.read_text(encoding="utf-8")
    on = text.replace("  nms_kernel: 3\n", "  nms_kernel: 3\n  nms_radius: 15\n", 1)
    assert on != text
    y = tmp_path / "p.yaml"
    y.write_text(on, encoding="utf-8")
    assert loader._parse_yaml(y).junction_seg.nms_radius == 15


def test_not_kernel_31():
    """Радиус — круг и цепочка жадности, а не квадратное окно max_pool 31×31."""
    # диагональ 14,14: |dx|,|dy| ≤ 15 (в окне 31×31), но расстояние 19.8 > 15 → обе живы
    pts = [_p(100, 100, 0.9), _p(114, 114, 0.8)]
    assert suppress_within_radius(pts, 15) == pts


def test_empty_and_single():
    assert suppress_within_radius([], 15) == []
    one = [_p(1, 2, 0.5)]
    assert suppress_within_radius(one, 15) == one


def test_points_json_byte_identical_when_off():
    """Ф4: выкл → points.json листа R собирается побайтно тем же (только чтение storage)."""
    ji = pytest.importorskip("modules.junction_segmentation.inference")
    src = Path("C:/project/pid_pipeline_deploy/storage/diagrams/"
               "26747a10-dbe5-4232-a4b2-b628f90e6631/junction/points.json")
    if not src.exists():
        pytest.skip("лист R недоступен")
    raw = src.read_bytes()
    d = json.loads(raw)
    j, b = ji.apply_radius_nms(d["junctions"], d["bridges"], 0)
    rebuilt = json.dumps({
        "junctions": j,
        "bridges": b,
        "junction_threshold": d["junction_threshold"],
        "bridge_threshold": d["bridge_threshold"],
        "n_tiles": d["n_tiles"],
        "time_sec": d["time_sec"],
    }, indent=2).encode()
    assert rebuilt == raw


def test_off_points_json_byte_identical_synthetic():
    """Выкл → points.json собирается побайтно тем же (синтетика, без листа R)."""
    ji = pytest.importorskip("modules.junction_segmentation.inference")
    j0 = [_p(10, 20, 0.9), _p(12, 21, 0.8), _p(500, 7, 0.7)]
    b0 = [_p(3, 4, 0.66), _p(4, 4, 0.61)]
    def dump(j, b):
        return json.dumps({"junctions": j, "bridges": b, "junction_threshold": 0.5,
                           "bridge_threshold": 0.6, "n_tiles": 4, "time_sec": 1.23}, indent=2).encode()
    for r in (0, None, -1):
        j, b = ji.apply_radius_nms(j0, b0, r)
        assert dump(j, b) == dump(j0, b0)


def test_axis_border_xy_vs_yx():
    """Ось: dx=14 по x, dy=14 по y — не сливаются; dx=15 по одной оси — сливаются (граница включительно)."""
    a = [_p(0, 0, 0.9), _p(15, 0, 0.8)]
    assert suppress_within_radius(a, 15) == [a[0]]
    b = [_p(0, 0, 0.9), _p(0, 15, 0.8)]
    assert suppress_within_radius(b, 15) == [b[0]]
    c = [_p(0, 0, 0.9), _p(0, 16, 0.8), _p(16, 0, 0.7)]
    assert suppress_within_radius(c, 15) == c


def test_redteam_nan_radius_is_off():
    """Red-team: radius=NaN (.nan в YAML) не должен гасить все точки кроме первой."""
    pts = [_p(0, 0, 0.9), _p(1000, 1000, 0.8)]
    assert suppress_within_radius(pts, float("nan")) is pts


def test_redteam_string_radius_from_yaml():
    """Red-team: radius строкой ("15" в YAML) — не падение сравнения str<=int."""
    pts = [_p(0, 0, 0.9), _p(5, 0, 0.8)]
    assert suppress_within_radius(pts, "15") == [pts[0]]
