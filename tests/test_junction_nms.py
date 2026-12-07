"""П. 11 плана работ (J-S1): подавление повторов перекрёстков по радиусу.

Жадный NMS по радиусу внутри одной головы (перекрёстки отдельно от мостов):
точки идут по убыванию уверенности, точка гасит все более слабые в радиусе R
(евклидово, включительно — как `cKDTree.query_ball_point` в судье
`_scratch/junction_2026-09/scripts/judge_j1.py --nms`). Погашенная точка
никого не гасит. Ключ `junction_seg.nms_radius` по умолчанию отсутствует → выход
прежний бит в бит.
"""

import json
import os
from pathlib import Path

import numpy as np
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


# ------------------------------------------------- red-team (второй заход) ----

@pytest.mark.parametrize("val", [True, "true", "yes", [15], {"r": 15}])
def test_redteam_bool_and_containers_are_off(val):
    """`nms_radius: true` / `yes` в YAML (булево вместо числа): float(True) == 1.0 —
    без защиты тихо включился бы NMS радиусом 1 px. Не число → выкл (с предупреждением)."""
    from modules.junction_segmentation.nms import normalize_radius
    pts = [_p(0, 0, 0.9), _p(1, 0, 0.8)]
    assert normalize_radius(val) == 0.0
    assert suppress_within_radius(pts, val) is pts


def test_redteam_negative_and_zero_strings_off():
    from modules.junction_segmentation.nms import normalize_radius
    for v in (-15, "-15", "0", 0.0, "  ", ""):
        assert normalize_radius(v) == 0.0


def _stub_model_and_sheet(torch):
    """Модель-заглушка: логиты головы 0 — из канала маски, головы 1 — из канала скелета.
    Лист 176x176, тайлы 64/16: пики в разных тайлах и на швах."""
    import cv2

    class _Stub(torch.nn.Module):
        def forward(self, x):
            return torch.stack([12.0 * (x[:, 3] - 0.5), 12.0 * (x[:, 4] - 0.5)], 1), None

    h = w = 176
    mask = np.zeros((h, w), np.float32)
    skel = np.zeros((h, w), np.float32)

    def blob(a, x, y, peak):
        g = np.zeros_like(a)
        g[y, x] = 1.0
        g = cv2.GaussianBlur(g, (0, 0), 2.0)
        a[:] = np.maximum(a, g / g.max() * peak)

    # перекрёстки: пара в 10 px (сольётся при R=15), пара в 16 px по y (нет), одиночка на шве тайлов
    blob(mask, 30, 30, 0.97); blob(mask, 40, 30, 0.95)
    blob(mask, 120, 40, 0.96); blob(mask, 120, 56, 0.94)
    blob(mask, 48, 112, 0.93)
    # мост ровно на месте слабого перекрёстка — другая голова, не гасится им
    blob(skel, 40, 30, 0.92); blob(skel, 150, 150, 0.91); blob(skel, 158, 150, 0.90)
    img = np.full((h, w, 3), 255, np.uint8)
    return _Stub(), img, (mask * 255).astype(np.uint8), (skel * 255).astype(np.uint8)


def _run_real(ji, torch, radius):
    model, img, mask, skel = _stub_model_and_sheet(torch)
    return ji.run_inference(model, img, mask, skel, torch.device("cpu"), tile_size=64,
                            overlap=16, batch_size=3, junction_threshold=0.55,
                            bridge_threshold=0.6, use_amp=False, nms_radius=radius)


def test_real_torch_run_inference_off_and_on():
    """С настоящим torch (CPU): выкл — точки те же, что до NMS; R=15 — пара в 10 px
    слилась в сильную, пара в 16 px и одиночки живы, головы независимы, тепловые карты те же."""
    torch = pytest.importorskip("torch")
    ji = pytest.importorskip("modules.junction_segmentation.inference")
    off = _run_real(ji, torch, 0)
    j_xy = [(p["x"], p["y"]) for p in off["junction_points"]]
    b_xy = [(p["x"], p["y"]) for p in off["bridge_points"]]
    assert {(30, 30), (40, 30), (120, 40), (120, 56), (48, 112)} <= set(j_xy), j_xy
    assert {(40, 30), (150, 150), (158, 150)} <= set(b_xy), b_xy
    for r in (None, float("nan"), "0", True):
        other = _run_real(ji, torch, r)
        assert other["junction_points"] == off["junction_points"]
        assert other["bridge_points"] == off["bridge_points"]
        assert set(other) == set(off)
    on = _run_real(ji, torch, 15)
    assert np.array_equal(on["heatmaps"], off["heatmaps"])
    j_on = [(p["x"], p["y"]) for p in on["junction_points"]]
    b_on = [(p["x"], p["y"]) for p in on["bridge_points"]]
    assert (30, 30) in j_on and (40, 30) not in j_on
    assert (120, 40) in j_on and (120, 56) in j_on and (48, 112) in j_on
    assert (40, 30) in b_on, "мост погашен перекрёстком из другой головы"
    assert (150, 150) in b_on and (158, 150) not in b_on
    conf = [p["confidence"] for p in on["junction_points"]]
    assert conf == sorted(conf, reverse=True)


_J0 = [{"x": 30, "y": 30, "confidence": 0.97}, {"x": 40, "y": 30, "confidence": 0.95},
       {"x": 120, "y": 40, "confidence": 0.9}]
_B0 = [{"x": 40, "y": 30, "confidence": 0.92}]


def _run_worker_task(tmp_path, monkeypatch, nms_radius):
    """task_detect_junctions синхронно: БД, загрузчик, веса и модель — заглушки;
    run_inference — заглушка с фиксированными точками, но через НАСТОЯЩИЙ apply_radius_nms."""
    torch = pytest.importorskip("torch")
    pytest.importorskip("segmentation_models_pytorch")  # пакет воркера (модель junction)
    import sys
    from unittest.mock import MagicMock

    import cv2

    modules_dir = str(Path(__file__).resolve().parents[1] / "modules")
    if modules_dir not in sys.path:
        monkeypatch.syspath_prepend(modules_dir)
    import junction_segmentation.inference as wji
    import junction_segmentation.model as wjm
    import app.db.session as session_mod
    import worker.tasks.junction as tj
    from app.models import DiagramStatus

    uid = "p11-worker"
    d = tmp_path / uid
    for sub in ("original", "segmentation", "skeleton"):
        (d / sub).mkdir(parents=True)
    cv2.imwrite(str(d / "original" / "image.png"), np.full((200, 200, 3), 255, np.uint8))
    cv2.imwrite(str(d / "segmentation" / "pipe_mask.png"), np.zeros((200, 200), np.uint8))
    cv2.imwrite(str(d / "skeleton" / "skeleton_final.png"), np.zeros((200, 200), np.uint8))
    weights = tmp_path / "w.pth"
    weights.write_bytes(b"x")
    monkeypatch.setenv("STORAGE_PATH", str(tmp_path))
    monkeypatch.setenv("PID_DEVICE", "cpu")

    diagram = MagicMock(project_code="thermohydraulics", status=DiagramStatus.SKELETONIZED_FINAL)
    session = MagicMock()
    session.query.return_value.filter.return_value.first.side_effect = [diagram] + [None] * 10
    monkeypatch.setattr(session_mod, "SessionLocal", MagicMock(return_value=session))
    jcfg = MagicMock(weights=str(weights), tile_size=64, overlap=16, batch_size=2,
                     junction_threshold=0.55, bridge_threshold=0.6, nms_kernel=3,
                     square_size=15, nms_radius=nms_radius)
    loader = MagicMock()
    loader.load.return_value = MagicMock(junction_seg=jcfg, save_visualizations=False)
    monkeypatch.setattr("app.services.project_loader.get_project_loader", lambda: loader)
    for name in ("check_deleted",):
        monkeypatch.setattr(tj, name, lambda *a, **k: False)
    monkeypatch.setattr(tj, "start_stage", lambda *a, **k: MagicMock(id=1))
    monkeypatch.setattr(tj, "make_step_reporter", lambda _id: (lambda _s: None))
    monkeypatch.setattr(tj, "complete_stage", lambda *a, **k: None)
    monkeypatch.setattr(torch, "load", lambda *a, **k: {"config": {}, "model_state_dict": {}})
    monkeypatch.setattr(wjm, "JunctionSegModel", MagicMock())

    def _fake_run_inference(model, img, pm, sk, device, **kw):
        j, b = wji.apply_radius_nms([dict(p) for p in _J0], [dict(p) for p in _B0],
                                    kw.get("nms_radius", 0))
        return {"junction_points": j, "bridge_points": b, "heatmaps": None,
                "n_tiles": 9, "time_sec": 1.23456}

    monkeypatch.setattr(wji, "run_inference", _fake_run_inference)
    res = tj.task_detect_junctions.run(uid)
    assert res["status"] == "success", res
    return (d / "junction" / "points.json").read_bytes(), res


def _legacy_points_json(j, b):
    """Формат файла до п. 11 (06e1e74) — словарь в том же порядке ключей, json.dump indent=2."""
    return json.dumps({"junctions": j, "bridges": b, "junction_threshold": 0.55,
                       "bridge_threshold": 0.6, "n_tiles": 9, "time_sec": 1.23},
                      indent=2).replace("\n", os.linesep).encode()  # воркер пишет в текстовом режиме


@pytest.mark.parametrize("radius", [0, None, float("nan"), True, "мусор"])
def test_worker_points_json_byte_identical_when_off(tmp_path, monkeypatch, radius):
    """Воркер, флаг выкл (в т.ч. мусор в YAML): points.json побайтно прежнего формата, ключа нет."""
    raw, res = _run_worker_task(tmp_path, monkeypatch, radius)
    assert raw == _legacy_points_json(_J0, _B0)
    assert res["junction_count"] == 3


def test_worker_points_json_on_has_key_and_suppressed(tmp_path, monkeypatch):
    raw, res = _run_worker_task(tmp_path, monkeypatch, "15")
    doc = json.loads(raw)
    assert doc["nms_radius"] == 15.0
    assert [(p["x"], p["y"]) for p in doc["junctions"]] == [(30, 30), (120, 40)]
    assert [(p["x"], p["y"]) for p in doc["bridges"]] == [(40, 30)]
    assert res["junction_count"] == 2
