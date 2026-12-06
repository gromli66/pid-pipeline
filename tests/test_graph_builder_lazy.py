"""`GraphBuilder.build` (п. 43 плана работ): ленивые поля результата, флаг
отладочного дампа, verbose-счётчики — и сквозная побайтность на синтетике.

* `original_image` и `labeled_nodes` считаются при первом обращении (нужны только
  визуализации `save()`), значение — то же, что раньше считал build();
* `PID_GRAPH_SKIP_RAW_DUMP=1` — `graph_raw_preprocess.json` не пишется; флаг не
  задан — пишется, как раньше; `graph.json` от флага не зависит;
* эталоны md5 `graph.json`/`graph_raw_preprocess.json` сняты кодом `06e1e74`
  (до срезов п. 43) на синтетических листах `tests/graph_synth.py` — объекты на
  краю листа и вплотную, мосты, napravlenie, пустые маски, растры фикстур графа.
"""
import hashlib
import os
import sys
from pathlib import Path

import numpy as np
import pytest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(Path(__file__).resolve().parent))
import graph_synth as gs  # noqa: E402

pytest.importorskip("cv2")
pytest.importorskip("matplotlib")


def _sheet(tmp_path, h=300, w=400, seed=0, **kw):
    masks, anns, orig = gs.make_synthetic_sheet(h, w, seed, **kw)
    return gs.write_inputs(tmp_path / "sheet", masks, anns, orig)


def _bm():
    """Модуль сборщика ровно тот, что в sys.modules: другие тесты
    (observability/test_graph_errors.py) перезагружают его, и атрибут пакета
    `modules.graph.core.builder` может указывать на прежний экземпляр."""
    import importlib
    return importlib.import_module("modules.graph.core.builder")


def _build(d, builder=None, original=True):
    b = builder or _bm().GraphBuilder(node_dilation=0, verbose=False, debug=False)
    return b.build(equipment_mask_path=str(d / gs.MASK_FILES["equipment"]),
                   connection_mask_path=str(d / gs.MASK_FILES["connection"]),
                   bridge_mask_path=str(d / gs.MASK_FILES["bridge"]),
                   skeleton_path=str(d / gs.MASK_FILES["skeleton"]),
                   original_image_path=str(d / gs.ORIGINAL_FILE) if original else None,
                   coco_path=str(d / gs.COCO_FILE), image_filename="image.png")


def test_labeled_nodes_lazy_equals_eager(tmp_path, monkeypatch):
    """labeled_nodes не считается в build(); при обращении — ровно то, что
    раньше считал build() до трассировки (трассировка метки не портит)."""
    B = _bm()
    seen = {}
    real = B.prepare_tracing_data

    def spy(**kw):
        le, lc, off = kw["labeled_equipment"], kw["labeled_connectors"], kw["connector_offset"]
        eager = le.copy()                      # старый код build(), до трассировки
        eager[lc > 0] = lc[lc > 0] + off
        seen["eager"] = eager
        return real(**kw)

    monkeypatch.setattr(B, "prepare_tracing_data", spy)
    r = _build(_sheet(tmp_path, seed=3))
    assert not dict.__contains__(r, "labeled_nodes")       # не посчитан
    assert "labeled_nodes" in r                            # но ключ есть
    got = r["labeled_nodes"]
    assert got.dtype == seen["eager"].dtype and np.array_equal(got, seen["eager"])
    assert r.get("labeled_nodes") is got                   # второй раз — тот же объект
    assert seen["eager"].max() > 0


def test_original_image_lazy(tmp_path, monkeypatch):
    from PIL import Image
    B = _bm()
    d = _sheet(tmp_path, seed=4)
    calls = []
    real = B._decode_original
    monkeypatch.setattr(B, "_decode_original", lambda p: calls.append(p) or real(p))
    r = _build(d)
    assert calls == []                                     # build() не декодирует
    img = r["original_image"]
    assert calls == [str(d / gs.ORIGINAL_FILE)]
    assert np.array_equal(img, np.array(Image.open(d / gs.ORIGINAL_FILE).convert("L")))
    # файла нет / путь не задан — None, как раньше
    assert _build(d, original=False)["original_image"] is None
    (d / gs.ORIGINAL_FILE).unlink()
    assert _build(d).get("original_image") is None


def test_lazy_result_missing_key_still_keyerror(tmp_path):
    r = _build(_sheet(tmp_path, seed=5))
    with pytest.raises(KeyError):
        r["no_such_key"]
    assert r.get("no_such_key", 7) == 7


def test_raw_dump_flag(tmp_path, monkeypatch):
    d = _sheet(tmp_path, seed=6)
    b = _bm().GraphBuilder(node_dilation=0, verbose=False, debug=False)
    raw = d / "graph" / "graph_raw_preprocess.json"

    monkeypatch.delenv("PID_GRAPH_SKIP_RAW_DUMP", raising=False)
    r = _build(d, b)
    b.save(r, str(d / "graph"), str(d / "graph" / "graph.json"), "graph", save_visualization=False)
    assert raw.exists()
    on = (d / "graph" / "graph.json").read_bytes()
    raw.unlink()

    monkeypatch.setenv("PID_GRAPH_SKIP_RAW_DUMP", "1")
    r = _build(d, b)
    b.save(r, str(d / "graph"), str(d / "graph" / "graph.json"), "graph", save_visualization=False)
    assert not raw.exists()
    assert (d / "graph" / "graph.json").read_bytes() == on

    monkeypatch.setenv("PID_GRAPH_SKIP_RAW_DUMP", "0")     # не «1» — пишется
    _build(d, b)
    assert raw.exists()


def test_raw_dump_failure_logged_with_path(tmp_path, monkeypatch, caplog):
    """Сбой записи дампа сборку не роняет, но и не молчит: warning с каталогом."""
    import logging
    B = _bm()
    d = _sheet(tmp_path, seed=7)
    (d / "graph").write_text("файл на месте каталога")     # mkdir упадёт
    monkeypatch.delenv("PID_GRAPH_SKIP_RAW_DUMP", raising=False)
    with caplog.at_level(logging.WARNING):
        r = _build(d)
    assert r["nodes"]
    msgs = [rec.getMessage() for rec in caplog.records if "raw preprocess dump failed" in rec.getMessage()]
    assert msgs and str(d / "graph") in msgs[0]


def test_px_counts_like_np_sum():
    _px = _bm()._px
    rng = np.random.default_rng(0)
    m = rng.random((37, 53)) > 0.6
    assert _px(m) == np.sum(m) and f"{_px(m)}" == f"{np.sum(m)}"
    u = (m * 255).astype(np.uint8)                          # не bool — как раньше np.sum
    assert _px(u) == np.sum(u)
    e = np.zeros((0, 5), bool)
    assert _px(e) == 0


# --------------------------------------------------------------------------- #
# Эталоны: md5 выхода кода 06e1e74 (до срезов п. 43) на тех же входах.
# Сняты стендом второго захода роя (SWARM_REPORT.md: «как проверено»):
# обе рабочие копии, отдельные процессы, параметры worker/tasks/graph.py.
# --------------------------------------------------------------------------- #
GOLDEN = {
    'synth:120:90:0:0': {"graph.json": '7f0fefe644b1374337d92e3d1cea0603',
        "graph_raw_preprocess.json": 'e515528c30fb478b1fd61e0ab9027338'},
    'synth:777:1003:1:0': {"graph.json": 'dcf172a2bc6bae5622bddad4f1eb34f4',
        "graph_raw_preprocess.json": '8a8d7373213640782b16d84097f847dd'},
    'synth:1500:2000:0:0': {"graph.json": 'a300d7aeb09b14afd5af87a537380a5d',
        "graph_raw_preprocess.json": 'b3e8ca4234e2808e97d05d55cc7614fa'},
    'synth:300:400:5:2': {"graph.json": 'ae5fe0cae3d9ed02f63aee7dd1a41a4d',
        "graph_raw_preprocess.json": '3de91e72bf70c210fd78b3f4e077e4bd'},
    'empty:equipment+connection': {"graph.json": 'c9886eb21af8b6dee4e648dec35ecb40',
        "graph_raw_preprocess.json": '9bd6743225f993708106d24d1e4785bb'},
    'empty:equipment+connection+bridge+skeleton': {"graph.json": 'ba1adeaa8740ee2949ef313ec8fac889',
        "graph_raw_preprocess.json": '3bf4ee99583798382783b922fc5a65d1'},
    'fixture:d74eb9f1:0': {"graph.json": '010b74897b581cfcfeb7c55840998ee3',
        "graph_raw_preprocess.json": '656492293843c9fbbcfa0f3bcdff7afd'},
    'fixture:089feca2:1': {"graph.json": 'da27e88afc1100fb7484bc55b4a5668c',
        "graph_raw_preprocess.json": '2c2ec0ea3e93a0d03778933a0dc7fa50'},
}


def _case_inputs(name, tmp_path):
    kind, *rest = name.split(":")
    if kind == "synth":
        h, w, seed, dil = (int(x) for x in rest)
        masks, anns, orig = gs.make_synthetic_sheet(h, w, seed)
    elif kind == "empty":
        masks, anns, orig = gs.make_synthetic_sheet(300, 400, 7, empty=tuple(rest[0].split("+")))
        dil = 0
    else:   # fixture
        masks, anns, orig = gs.rasterize_graph_fixture(REPO / "tests/fixtures/graph" / f"{rest[0]}.json")
        dil = int(rest[1])
    return gs.write_inputs(tmp_path / "in", masks, anns, orig), dil


@pytest.mark.parametrize("name", sorted(GOLDEN))
def test_golden_graph_vs_06e1e74(name, tmp_path, monkeypatch):
    monkeypatch.delenv("PID_GRAPH_SKIP_RAW_DUMP", raising=False)
    d, dil = _case_inputs(name, tmp_path)
    gs.build_and_save(REPO, d, node_dilation=dil)
    for f, md5 in GOLDEN[name].items():
        got = hashlib.md5((d / "graph" / f).read_bytes()).hexdigest()
        assert got == md5, f"{name} {f}: {got} != {md5} (эталон 06e1e74)"
