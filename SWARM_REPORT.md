# SWARM_REPORT — П46 (детекция, трубы, перекрёстки: меньше копий листа)

Ветка-основа: `road/sw-p46` (база `06e1e74`, WIP `47a9e46`). Запушено в `claude/stoic-pasteur-xhnzqw`
(ветка, назначенная облачной сессии; в `road/sw-p46` не пушил — правило «не пушить в другие ветки»).

## Что сделано
- `modules/yolo_detector/detector.py`: ndarray в SAHI/с предобработкой — без `.copy()`; PIL-вход (от ансамбля) идёт в SAHI как есть; хвост вынесен в `_finish_detections`.
- `modules/yolo_detector/ensemble.py`: один PIL-образ (`sahi.utils.cv.read_image_as_pil`) на все модели, если все — SAHI без предобработки.
- `pipe_segmentation/inference/engine.py`, `junction_segmentation/inference.py`: нормализация накопителей на месте (`out=`), бинаризация через `view(np.uint8)` и `*=255`.
- `worker/tasks/segmentation.py`: `del image_bgr` только при `save_visualizations=False` (оверлей при включённой визуализации использует BGR — сохранён).
- `worker/tasks/junction.py`: `del img_bgr` (визуализация строится из RGB), `result.pop("heatmaps")` (дальше не используется — проверено grep).

## Как проверено
- Поставлены base-зависимости, greenlet, opencv-headless, sahi, torch (CPU-сборка с PyPI).
- `python -X utf8 -m pytest tests/test_detector_no_copy.py tests/test_tiled_inference_inplace.py -q` → 9 passed.
  Тесты: кадр не мутируется и детекции те же (мутация входа); ndarray без копии; PIL→тот же массив байтов;
  склейка out= побайтно равна старой формуле (с постобработкой и без), пустая маска → mean_conf 0, пиковая память ниже.
- Red-team вручную: визуализация включена — в segmentation BGR не удаляется (del под флагом), в junction визуализация из RGB;
  порядок голов — все модели получают один и тот же неизменяемый кадр/PIL-образ, порядок слияния не тронут.

## Чего НЕ проверено (риск)
- `tools/suite_baseline.py --check --fast` не прогнан — не хватило времени до срока (начал в 00:41 МСК).
- Нет отдельного теста задач worker (segmentation/junction) с включённой/выключенной визуализацией — только чтение кода.
- Побайтность SAHI на PIL-входе против ndarray-входа проверена тестом на моках, не на реальных весах.
- Риск низкий: все правки — удаление копий; при ошибке — лишняя память/ NameError на `image_bgr` только если флаг визуализации поменяется между шагами задачи (не меняется).

## Как откатить
`git revert 47a9e46` (весь П46 — один коммит кода+тесты). Новых файлов этапов (артефактов на диске) нет — таблица отката не затрагивается.

## Что осталось
- Прогнать suite_baseline; тест worker-задач с `save_visualizations=True/False`; сверка на реальном листе с весами (локально у Максима).
