# -*- coding: utf-8 -*-
"""Точные пины не расходятся между файлами требований (пункт 0.3x дороги).

`shapely==2.1.2` нужен и воркеру (арбитр наложений в раскладке зависит от API
STRtree), и НАБОРУ тестов (без него 22 теста раскладки молча уходят из сбора).
Общего файла у них нет: `dev.txt` не может тянуть `worker.txt` — там торч.
Значит пин физически живёт в двух местах, и разъехаться он может молча: воркер
поедет на одной версии, гейт — на другой. Сторож на это и стоит.

Проверяются ТОЛЬКО точные пины (`==`) и только те имена, что есть в обоих
файлах: `>=` — намеренно свободные требования, их сверять нечего.
"""
import re
from pathlib import Path

REQUIREMENTS = Path(__file__).resolve().parent.parent / "requirements"

_PIN = re.compile(r"^([A-Za-z0-9._-]+)==([^\s;#]+)")


def _pins(name: str) -> dict[str, str]:
    text = (REQUIREMENTS / name).read_text(encoding="utf-8")
    out = {}
    for line in text.splitlines():
        if m := _PIN.match(line.strip()):
            out[m.group(1).lower().replace("_", "-")] = m.group(2)
    return out


def test_exact_pins_agree_between_worker_and_dev():
    worker, dev = _pins("worker.txt"), _pins("dev.txt")
    common = sorted(set(worker) & set(dev))
    assert common, "ни одного общего точного пина — перенос shapely в dev.txt потерян?"

    mismatched = {name: (worker[name], dev[name]) for name in common
                  if worker[name] != dev[name]}
    assert not mismatched, (
        "точный пин разъехался между requirements/worker.txt и requirements/dev.txt "
        f"(воркер поедет на одной версии, гейт набора — на другой): {mismatched}"
    )


def test_shapely_is_pinned_for_the_suite():
    """Именно shapely: без него набор усыхает на 22 теста, а гейт видит только пол."""
    assert _pins("dev.txt").get("shapely"), (
        "shapely пропал из requirements/dev.txt — тесты раскладки уйдут из сбора "
        "через importorskip (docs/TESTING.md §7.1)"
    )


def test_ui_has_shapely_pin():
    """П. 33: клиент тянет пакет раскладки («Выровнять»), а он импортирует shapely.

    Без пина в ui.txt сборка клиента (build_client.ps1, Dockerfile.manylinux
    Astra) ставит окружение без shapely — «Выровнять» в .exe падает ImportError.
    Версия — та же, что у воркера и набора.
    """
    ui = _pins("ui.txt").get("shapely")
    assert ui, "shapely нет в requirements/ui.txt — «Выровнять» упадёт в собранном клиенте"
    assert ui == _pins("worker.txt")["shapely"], (
        f"shapely в ui.txt ({ui}) разъехался с worker.txt ({_pins('worker.txt')['shapely']})"
    )


def _lock_names(name: str) -> list[str]:
    return [n for n in _pins(name) if n.startswith("opencv")]


def test_single_opencv_package():
    """П. 53: три пакета OpenCV пишут в одну папку cv2 — есть ли cv2.ximgproc,
    решает порядок установки. В lock — ровно один, contrib-headless.

    Текст lock — только половина: ultralytics/albumentations тянут свои opencv
    всё равно, поэтому Dockerfile.worker после установки снимает лишние,
    переставляет contrib и проверяет `cv2.ximgproc` (сборка падает, если нет).
    Окончательная проверка — `pip list` в собранном образе (TESTS.md §53).
    """
    assert _lock_names("worker.lock.txt") == ["opencv-contrib-python-headless"], (
        f"в requirements/worker.lock.txt не один OpenCV: {_lock_names('worker.lock.txt')}"
    )
    docker = (REQUIREMENTS.parent / "Dockerfile.worker").read_text(encoding="utf-8")
    assert re.search(r"pip uninstall -y opencv-python opencv-python-headless", docker), (
        "Dockerfile.worker не снимает opencv-python/-headless, притянутые ultralytics/albumentations"
    )
    assert "cv2.ximgproc" in docker, "Dockerfile.worker не проверяет cv2.ximgproc при сборке"
    # Ревью 06.12: буквальное «\n» внутри строки — не перенос; sh превращает его
    # в «n», и pip пытается поставить несуществующий пакет `n` — сборка падает.
    # Перенос строки в Dockerfile — только «\» в самом конце физической строки.
    lines = docker.splitlines()
    bad = [(no, ln) for no, ln in enumerate(lines, 1)
           if "\\n" in ln and not ln.lstrip().startswith("#")]
    assert not bad, f"Dockerfile.worker: буквальное \\n вместо переноса строки: {bad}"
    run_idx = next(i for i, ln in enumerate(lines) if "pip uninstall -y opencv-python" in ln)
    assert lines[run_idx].rstrip().endswith("\\"), "RUN снятия opencv не продолжен переносом «\\»"
    assert lines[run_idx + 1].lstrip().startswith(
        "&& pip install --no-cache-dir --no-deps opencv-contrib-python-headless=="
    ), "после снятия opencv нет отдельной строки установки contrib-headless"


# ------------------------------------------------- red-team (второй заход) ----

def _opencv_run_block() -> str:
    """RUN-слой снятия/переустановки OpenCV из Dockerfile.worker одной строкой (склейка «\\»)."""
    lines = (REQUIREMENTS.parent / "Dockerfile.worker").read_text(encoding="utf-8").splitlines()
    i = next(i for i, ln in enumerate(lines) if "pip uninstall -y opencv-python" in ln)
    block = []
    while True:
        ln = lines[i].rstrip()
        block.append(ln[:-1] if ln.endswith("\\") else ln)
        if not ln.endswith("\\"):
            break
        i += 1
    return " ".join(part.strip() for part in block)


def _ximgproc_check_cmd() -> str:
    """Код проверки `python -c "..."` из слоя OpenCV."""
    m = re.search(r'python -c "([^"]+)"', _opencv_run_block())
    assert m, "в слое OpenCV нет проверки python -c \"...\""
    return m.group(1)


def _run_check_with_stub_cv2(tmp_path, with_ximgproc: bool):
    import subprocess
    import sys
    stub = tmp_path / ("with" if with_ximgproc else "without")
    (stub / "cv2").mkdir(parents=True)
    body = "__version__ = '4.11.0-stub'\n"
    if with_ximgproc:
        body += "import types\nximgproc = types.SimpleNamespace(thinning=lambda *a, **k: None)\n"
    (stub / "cv2" / "__init__.py").write_text(body, encoding="utf-8")
    import os
    env = dict(os.environ)          # SYSTEMROOT и пр. нужны питону на win32
    env["PYTHONPATH"] = str(stub)   # заглушка cv2 раньше site-packages
    return subprocess.run([sys.executable, "-c", _ximgproc_check_cmd()],
                          env=env, capture_output=True, text=True, timeout=60)


def test_redteam_build_check_fails_without_contrib(tmp_path):
    """Сборка без contrib (cv2 из opencv-python/-headless, без ximgproc): проверка из
    Dockerfile ОБЯЗАНА упасть — иначе воркер молча уедет на морфологический
    fallback `_fast_skeletonize` (другой скелет, не Zhang-Suen)."""
    res = _run_check_with_stub_cv2(tmp_path, with_ximgproc=False)
    assert res.returncode != 0, ("проверка cv2.ximgproc в Dockerfile.worker прошла на cv2 без "
                                 f"contrib — сборка не упадёт: {res.stdout!r}")
    assert "ximgproc" in res.stderr


def test_redteam_build_check_passes_with_contrib(tmp_path):
    res = _run_check_with_stub_cv2(tmp_path, with_ximgproc=True)
    assert res.returncode == 0, res.stderr
    assert "ximgproc ok" in res.stdout


def test_redteam_contrib_reinstall_pinned_like_lock():
    """Переустановка contrib в Dockerfile — той же версии, что в lock (а не «последней»)."""
    m = re.search(r"opencv-contrib-python-headless==([^\s&]+)", _opencv_run_block())
    assert m, "contrib в Dockerfile.worker ставится без точного пина"
    assert m.group(1) == _pins("worker.lock.txt")["opencv-contrib-python-headless"]
    assert "--no-deps" in _opencv_run_block(), (
        "без --no-deps переустановка contrib может потянуть numpy>=2 мимо пина lock")


def test_redteam_opencv_layer_after_worker_requirements():
    """Слой OpenCV — ПОСЛЕ установки worker.txt (иначе ultralytics/albumentations вернут
    свои opencv поверх contrib) и ни один RUN после него не ставит opencv заново."""
    lines = (REQUIREMENTS.parent / "Dockerfile.worker").read_text(encoding="utf-8").splitlines()
    req = next(i for i, ln in enumerate(lines)
               if ln.startswith("RUN") and "-r requirements/worker.txt" in ln)
    cv = next(i for i, ln in enumerate(lines) if "pip uninstall -y opencv-python" in ln)
    assert req < cv
    later = [ln for ln in lines[cv + 3:] if "pip install" in ln and not ln.lstrip().startswith("#")]
    assert not [ln for ln in later if "opencv" in ln or "-r requirements" in ln], later


def test_redteam_later_layers_keep_lock_numpy():
    """Слой ensemble-boxes ставится ПОСЛЕ worker.txt отдельным `pip install`: ни lock, ни
    `numpy<2` из worker.txt он не видит. ensemble-boxes тянет pandas без пина, pandas 3.x
    требует numpy>=2 — и образ тихо уезжал на numpy 2.0.2 мимо `numpy==1.26.4` lock
    (сборка-имитация в облаке 06.12). Любой поздний `pip install` пакетов с зависимостями
    обязан идти с `-c requirements/worker.lock.txt` (или `--no-deps`)."""
    lines = (REQUIREMENTS.parent / "Dockerfile.worker").read_text(encoding="utf-8").splitlines()
    req = next(i for i, ln in enumerate(lines)
               if ln.startswith("RUN") and "-r requirements/worker.txt" in ln)
    unpinned = []
    for ln in lines[req + 1:]:
        s = ln.strip()
        if s.startswith("#") or "pip install" not in s:
            continue
        if "--no-deps" in s or "-c requirements/worker.lock.txt" in s:
            continue
        pkgs = s.split("pip install", 1)[1].split()
        if [p for p in pkgs if not p.startswith("-")] == ["lxml"]:
            continue                    # у lxml нет зависимостей — numpy не тронет
        unpinned.append(s)
    assert not unpinned, f"поздний pip install без -c worker.lock.txt: {unpinned}"
