"""Red-team п. 43 (второй заход роя): края листа и среза, пустые маски, ось.

Сквозная побайтность срезов против `06e1e74` — `tests/test_graph_builder_lazy.py`
(эталоны md5) и стенд из SWARM_REPORT.md. Здесь — пробои, найденные red-team, и
вырожденные листы, на которых сборщик обязан не падать.
"""
import sys
from pathlib import Path

import numpy as np
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import graph_synth as gs  # noqa: E402

cv2 = pytest.importorskip("cv2")
pytest.importorskip("matplotlib")


def _build(d, dilation=0):
    import importlib
    b = importlib.import_module("modules.graph.core.builder").GraphBuilder(node_dilation=dilation, verbose=False, debug=False)
    return b.build(equipment_mask_path=str(d / gs.MASK_FILES["equipment"]),
                   connection_mask_path=str(d / gs.MASK_FILES["connection"]),
                   bridge_mask_path=str(d / gs.MASK_FILES["bridge"]),
                   skeleton_path=str(d / gs.MASK_FILES["skeleton"]),
                   original_image_path=str(d / gs.ORIGINAL_FILE),
                   coco_path=str(d / gs.COCO_FILE), image_filename="image.png")


def _pipe_sheet(h=120, w=200):
    """Горизонтальная труба y=60 от оборудования слева до стыка справа."""
    eq = np.zeros((h, w), bool); cn = np.zeros((h, w), bool)
    br = np.zeros((h, w), bool); sk = np.zeros((h, w), bool)
    eq[50:71, 5:26] = True
    cn[57:64, 170:177] = True
    sk[60, 26:171] = True
    anns = [gs._ann(1, 5, 5, 50, 26, 71)]
    return {"equipment": eq, "connection": cn, "bridge": br, "skeleton": sk}, anns


@pytest.mark.parametrize("dup", ["same", "inner"])
def test_duplicate_napravlenie_box_does_not_crash(tmp_path, dup):
    """Бокс napravlenie, целиком перекрытый другим боксом napravlenie (дубль
    разметки в CVAT): его собственная метка не получает ни одного пикселя.
    Раньше `prepare_tracing_data` падал `xs.min()` на пустом массиве
    («zero-size array to reduction operation minimum») — весь этап графа.
    Пустой бокс контактов не имеет: пропускается, второй бокс работает."""
    masks, anns = _pipe_sheet()
    box = (90, 52, 106, 68)                              # x1, y1, x2, y2 на трубе
    inner = box if dup == "same" else (94, 56, 102, 64)
    anns.append(gs._ann(2, gs.NAPRAVLENIE_CATEGORY, *inner, direction="right"))
    anns.append(gs._ann(3, gs.NAPRAVLENIE_CATEGORY, *box, direction="right"))
    d = gs.write_inputs(tmp_path / "s", masks, anns, np.full((120, 200), 255, np.uint8))
    r = _build(d)
    napr = [n for n in r["nodes"] if n.get("class_name") == "napravlenie"]
    assert napr, [n.get("class_name") for n in r["nodes"]]
    # труба проходит через бокс: у бокса оба осевых ребра
    assert any(n.get("degree", 0) >= 2 for n in napr), napr


@pytest.mark.parametrize("hw", [(1, 1), (2, 2), (1, 40), (40, 1), (6, 500), (500, 6)])
def test_degenerate_sheets_build(tmp_path, hw):
    """Вырожденные листы (1 px, полоска): сборка не падает; узлы из масок
    (стыки) — внутри листа. Centroid оборудования берётся из COCO-бокса и на
    таком листе может выходить за край — это не про срезы."""
    h, w = hw
    masks, anns, orig = gs.make_synthetic_sheet(h, w, 11, n_equipment=3, n_pipes=3)
    d = gs.write_inputs(tmp_path / "s", masks, anns, orig)
    r = _build(d)
    for n in r["nodes"]:
        c = n.get("centroid")
        if c and n.get("type") == "connector" and not str(n["id"]).startswith(("cap", "bend")):
            assert 0 <= c[0] < h and 0 <= c[1] < w, (n["id"], c, hw)   # centroid — [y, x]


@pytest.mark.parametrize("empty", [("equipment",), ("connection",), ("bridge",), ("skeleton",),
                                   ("equipment", "connection", "bridge", "skeleton")])
def test_empty_masks_build(tmp_path, empty):
    masks, anns, orig = gs.make_synthetic_sheet(200, 300, 7, empty=empty)
    d = gs.write_inputs(tmp_path / "s", masks, anns, orig)
    r = _build(d)
    if "skeleton" in empty:
        assert r["edges"] == [] or all(not e.get("path") for e in r["edges"])


def test_axis_yx_on_nonsquare_corner(tmp_path):
    """Ось [y, x] на неквадратном листе: стык в правом нижнем углу (y=H-1,
    x=W-1) и оборудование в левом нижнем — centroid [y, x], bbox [x1, y1, x2, y2]."""
    h, w = 90, 300
    eq = np.zeros((h, w), bool); cn = np.zeros((h, w), bool)
    sk = np.zeros((h, w), bool)
    eq[h - 20:h, 0:15] = True                            # левый нижний угол
    cn[h - 5:h, w - 5:w] = True                          # правый нижний угол
    sk[h - 3, 5:w - 2] = True                            # заходит в оба узла
    anns = [gs._ann(1, 5, 0, h - 20, 15, h)]
    d = gs.write_inputs(tmp_path / "s", {"equipment": eq, "connection": cn,
                                         "bridge": np.zeros((h, w), bool), "skeleton": sk},
                        anns, np.full((h, w), 255, np.uint8))
    r = _build(d)
    eqn = [n for n in r["nodes"] if n.get("type") == "equipment"]
    assert len(eqn) == 1
    x1, y1, x2, y2 = eqn[0]["bbox"]
    assert (x1, y1) == (0, h - 20) and x2 <= 15 and y2 <= h
    cy, cx = eqn[0]["centroid"]
    assert h - 20 <= cy < h and 0 <= cx < 15
    con = [n for n in r["nodes"] if n.get("type") == "connector"
           and n["centroid"][0] >= h - 6 and n["centroid"][1] >= w - 6]
    assert con, [(n["id"], n.get("type"), n.get("centroid")) for n in r["nodes"]]
    assert r["edges"], "труба вдоль нижнего края не трассирована"
