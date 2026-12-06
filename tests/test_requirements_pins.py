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
