"""`GraphBuilder.build` (п. 43 плана работ): ленивые поля результата, флаг
отладочного дампа, verbose-счётчики — и сквозная побайтность на синтетике.

* `original_image` и `labeled_nodes` считаются при первом обращении (нужны только
  визуализации `save()`), значение — то же, что раньше считал build();
* `PID_GRAPH_SKIP_RAW_DUMP=1` — `graph_raw_preprocess.json` не пишется; флаг не
  задан — пишется, как раньше; `graph.json` от флага не зависит;
* выход побайтно равен выходу кода `06e1e74` (до срезов п. 43) в ТОЙ ЖЕ среде
  (`git archive`, отдельные процессы) на синтетических листах `tests/graph_synth.py`
  — объекты на краю листа и вплотную, мосты, napravlenie, пустые маски, растры
  фикстур графа; без git/коммита базы — skip.
"""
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
# Побайтность с кодом 06e1e74 (до срезов п. 43) В ТОЙ ЖЕ среде.
# Замороженные md5 зависели от numpy/cv2/scipy среды съёмки (ревью Fable R1):
# в другой среде их не давал и сам код 06e1e74. Поэтому код базы достаётся
# `git archive 06e1e74 modules` во временный каталог, и обе копии собирают граф
# одних и тех же входов в ОТДЕЛЬНЫХ процессах функцией стенда
# `tools/graph_build_parity.py::run_one` (параметры worker/tasks/graph.py);
# сравниваются байты graph.json, graph_raw_preprocess.json, verbose-вывода и
# md5 массивов результата (вкл. ленивые labeled_nodes/original_image).
# Здесь только малые случаи (секунды); большие — стендом: --set full|redteam|big.
# --------------------------------------------------------------------------- #
BASE_COMMIT = "06e1e74"
CASES = ('synth:120:90:0:0', 'synth:777:1003:1:0', 'synth:1500:2000:0:0', 'synth:300:400:5:2',
         'empty:equipment+connection', 'empty:equipment+connection+bridge+skeleton',
         'fixture:d74eb9f1:0', 'fixture:089feca2:1')
PARITY_FILES = ("graph/graph.json", "graph/graph_raw_preprocess.json", "stdout.txt", "arrays.txt")


def _case_inputs(name, d):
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
    gs.write_inputs(d, masks, anns, orig)
    return dil


def _base_tree(dst):
    """Код 06e1e74 (`modules/`) в dst; причина пропуска строкой, если достать нельзя."""
    import shutil
    import subprocess
    import tarfile
    git = shutil.which("git")
    if git is None:
        return "git не найден в PATH"
    run = lambda *a, **kw: subprocess.run([git, "-C", str(REPO), *a], capture_output=True, **kw)
    p = run("rev-parse", "--git-dir")
    if p.returncode:
        return f"{REPO} не git-репозиторий: {p.stderr.decode(errors='replace').strip()}"
    if run("cat-file", "-e", f"{BASE_COMMIT}^{{commit}}").returncode:
        return f"коммит {BASE_COMMIT} недоступен (мелкий клон?) — git fetch --unshallow"
    tar = dst.parent / "base.tar"
    p = run("archive", "--format=tar", "-o", str(tar), BASE_COMMIT, "modules")
    if p.returncode:
        return f"git archive {BASE_COMMIT} modules: {p.stderr.decode(errors='replace').strip()}"
    with tarfile.open(tar) as t:
        t.extractall(dst, filter="data")
    return None


def _run_copy(repo, dirs, cwd):
    """Собрать все случаи кодом `repo` в одном отдельном процессе."""
    import subprocess
    code = ("import sys, json; sys.path.insert(0, sys.argv[1]); import graph_build_parity as p\n"
            "for d, dil in json.loads(sys.argv[3]): p.run_one(sys.argv[2], d, dil, False)\n")
    import json
    env = dict(os.environ, MPLBACKEND="Agg")
    env.pop("PID_GRAPH_SKIP_RAW_DUMP", None)
    return subprocess.run([sys.executable, "-X", "utf8", "-c", code, str(REPO / "tools"), str(repo),
                           json.dumps(dirs)], capture_output=True, text=True, cwd=str(cwd), env=env)


@pytest.fixture(scope="module")
def parity_runs(tmp_path_factory):
    import shutil
    root = tmp_path_factory.mktemp("parity_06e1e74")
    base = root / "base"
    base.mkdir()
    why = _base_tree(base)
    if why:
        pytest.skip(f"побайтность с {BASE_COMMIT} не проверить: {why}")
    dils = {}
    for k, name in enumerate(CASES):
        src = root / f"c{k}" / "in"
        dils[name] = _case_inputs(name, src)
        for tag in ("base", "new"):
            shutil.copytree(src, root / f"c{k}" / tag)
    for tag, repo in (("base", base), ("new", REPO)):
        dirs = [(str(root / f"c{k}" / tag), dils[n]) for k, n in enumerate(CASES)]
        p = _run_copy(repo, dirs, root)
        assert p.returncode == 0, f"сборка кодом {tag} ({repo}) упала:\n{p.stderr[-3000:]}"
    return {n: (root / f"c{k}" / "base", root / f"c{k}" / "new") for k, n in enumerate(CASES)}


@pytest.mark.parametrize("name", CASES)
def test_graph_bytes_equal_06e1e74(name, parity_runs):
    base, new = parity_runs[name]
    for f in PARITY_FILES:
        a, b = (base / f).read_bytes(), (new / f).read_bytes()
        if a != b:
            pos = next((i for i, (x, y) in enumerate(zip(a, b)) if x != y), min(len(a), len(b)))
            pytest.fail(f"{name} {f}: HEAD не побайтно равен {BASE_COMMIT} (длины {len(a)}/{len(b)}, "
                        f"первое расхождение @{pos}: base={a[pos:pos + 80]!r} head={b[pos:pos + 80]!r})")
