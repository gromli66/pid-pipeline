"""Замер пика памяти п. 46 плана работ: копии листа до/после, на синтетическом листе.

Каждый случай — в СВОЁМ подпроцессе (ru_maxrss монотонен): строим входы,
прогреваем импорт/модель, снимаем текущий RSS, гоняем шаг, снимаем пик.
Число в отчёте — прирост пика над RSS перед шагом, МБ, и он же в «листах»
(uint8 H×W×3).

Случаи (весов нет — модели случайные/тождественные, вывод не важен, важна память):
  ensemble — EnsembleDetector.detect: настоящий sahi + ultralytics YOLO из
             yolov8n.yaml (imgsz 64, порог 0.99 → ноль детекций), тайлы
             640/1280/2048 как в thermohydraulics.yaml, apply_grayscale=False;
  pipe     — TiledInference.predict (U2-Net++ подменён тождеством, tile 1024);
  junction — junction_segmentation.inference.run_inference (модель «−10», tile 512).

Запуск (сравнение двух деревьев, например старого через git worktree):
  python -X utf8 tools/bench/p46_memory_probe.py --root /path/old --root . \
      --h 5000 --w 7000
"""
import argparse
import json
import os
import resource
import subprocess
import sys
import time


def _rss_mb():
    with open("/proc/self/statm") as f:
        return int(f.read().split()[1]) * os.sysconf("SC_PAGE_SIZE") / 2**20


def _peak_mb():
    return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024


def _sheet(h, w):
    import numpy as np

    rng = np.random.default_rng(46)
    img = np.full((h, w, 3), 235, np.uint8)
    for _ in range(4000):
        y, x = int(rng.integers(0, h - 40)), int(rng.integers(0, w - 40))
        img[y:y + int(rng.integers(2, 40)), x:x + int(rng.integers(2, 40))] = int(rng.integers(0, 60))
    return img


def _case_ensemble(h, w):
    import torch
    import ultralytics
    from sahi.models.ultralytics import UltralyticsDetectionModel
    from modules.yolo_detector import detector as det
    from modules.yolo_detector.ensemble import EnsembleDetector

    torch.manual_seed(0)
    yolo = ultralytics.YOLO("yolov8n.yaml")

    def _load(self):
        if self._sahi_model is None:
            self._sahi_model = UltralyticsDetectionModel(
                model=yolo, confidence_threshold=0.99, device="cpu", image_size=64)

    det.NodeDetector._load_sahi_model = _load
    models = [{"weights": f"t{t}.pt", "tile_size": t, "weight": 1.0,
               "confidence": 0.99, "sahi_overlap": 0.25} for t in (640, 1280, 2048)]
    ens = EnsembleDetector(models=models, device="cpu")
    small = _sheet(400, 500)
    ens.detect(small, apply_grayscale=False)  # прогрев: импорт sahi, модель
    frame = _sheet(h, w)
    return lambda: ens.detect(frame, apply_grayscale=False), frame


def _case_pipe(h, w):
    import numpy as np
    import torch
    from pipe_segmentation.inference.engine import TiledInference

    eng = TiledInference(model=torch.nn.Identity(), device="cpu", tile_size=1024,
                         overlap=128, batch_size=2, threshold=0.5, use_tta=False,
                         binarize=False, in_channels=4)
    eng.use_amp = False
    eng.predict(_sheet(300, 400), np.zeros((300, 400), np.uint8), postprocess=False)
    frame = _sheet(h, w)
    node = np.zeros((h, w), np.uint8)
    return lambda: eng.predict(frame, node, postprocess=False), frame


def _case_junction(h, w):
    import numpy as np
    import torch
    from modules.junction_segmentation.inference import run_inference

    class _M(torch.nn.Module):
        def forward(self, x):
            # низкие логиты: ни одного пика (иначе плато синтетики над порогом
            # даёт миллионы точек в питоновском списке — это не про склейку)
            return x[:, :2] * 0.0 - 10.0, None

    m = _M()
    mask = np.zeros((300, 400), np.uint8)
    run_inference(m, _sheet(300, 400), mask, mask, torch.device("cpu"),
                  tile_size=512, overlap=64, batch_size=4, use_amp=False)
    frame = _sheet(h, w)
    pm = np.zeros((h, w), np.uint8)
    pm[::50] = 255
    sk = pm.copy()
    return (lambda: run_inference(m, frame, pm, sk, torch.device("cpu"), tile_size=512,
                                  overlap=64, batch_size=4, use_amp=False)), frame


_CASES = {"ensemble": _case_ensemble, "pipe": _case_pipe, "junction": _case_junction}


def _child(root, case, h, w):
    sys.path[:0] = [root, os.path.join(root, "modules")]
    os.chdir(root)
    import logging
    logging.disable(logging.WARNING)
    fn, frame = _CASES[case](h, w)
    import gc
    gc.collect()
    before, peak0 = _rss_mb(), _peak_mb()
    t = time.time()
    fn()
    dt = time.time() - t
    peak = _peak_mb()
    sheet_mb = frame.nbytes / 2**20
    # если прогрев дал пик выше текущего RSS, прирост считаем от него (консервативно)
    base = max(before, peak0)
    print(json.dumps({"case": case, "root": root, "sheet_mb": round(sheet_mb, 1),
                      "peak_delta_mb": round(peak - base, 1),
                      "peak_delta_sheets": round((peak - base) / sheet_mb, 2),
                      "sec": round(dt, 1)}))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", action="append", default=None)
    ap.add_argument("--case", action="append", choices=sorted(_CASES), default=None)
    ap.add_argument("--h", type=int, default=5000)
    ap.add_argument("--w", type=int, default=7000)
    ap.add_argument("--child", action="store_true")
    a = ap.parse_args()
    roots = a.root or ["."]
    cases = a.case or sorted(_CASES)
    if a.child:
        _child(os.path.abspath(roots[0]), cases[0], a.h, a.w)
        return
    for case in cases:
        for root in roots:
            out = subprocess.run(
                [sys.executable, "-X", "utf8", os.path.abspath(__file__), "--child",
                 "--root", os.path.abspath(root), "--case", case,
                 "--h", str(a.h), "--w", str(a.w)],
                capture_output=True, text=True,
                # фиксированный порог mmap: большие массивы (лист, карты) идут в
                # mmap и возвращаются ОС сразу при free — иначе glibc поднимает
                # порог динамически, память оседает в аренах и пик RSS врёт
                env={**os.environ, "MALLOC_MMAP_THRESHOLD_": "131072"})
            line = [ln for ln in out.stdout.splitlines() if ln.startswith("{")]
            if out.returncode or not line:
                print(f"[{case} @ {root}] сбой rc={out.returncode}\n{out.stderr[-2000:]}",
                      file=sys.stderr)
                continue
            print(line[-1], flush=True)


if __name__ == "__main__":
    main()
