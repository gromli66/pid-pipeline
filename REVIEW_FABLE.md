🔴 0 · 🟡 1 · старое 0

# Ревью Fable — ветка `road/sw-p46`

Независимое ревью модели Fable (субагент). База `06e1e74`. Круг 1 — полный дифф `0fa5abb`, круг 2 — правка `0fa5abb..0ace72c`.

## Итог
Блокирующих нет. Одно 🟡 в тестах — файл падал без `ensemble_boxes` вместо пропуска. Исправлено коммитом `0ace72c`. В коде `modules/` и `worker/` дефектов не найдено.

## Замечания и что сделано
**R1 [🟡, исправлено `0ace72c`]** `tests/test_detector_p46_real_stack.py:147`. Тесты на настоящем стеке сливают детекции через `ensemble_boxes`: в `modules/yolo_detector/ensemble.py` его импортируют все стратегии, wbf, nms и soft_nms (строки 247, 272, 332, 345). Но среди `importorskip` его не было.
- Сценарий: окружение с sahi и ultralytics, но без ensemble-boxes. Его нет в `requirements/worker*.txt`, ставится он отдельным слоем `Dockerfile.worker:67`. В таком окружении 7 тестов падали с `ModuleNotFoundError` вместо skip.
- Правка: фикстура `wbf` с `importorskip("ensemble_boxes")` подключена ровно к 4 функциям (7 случаев), которые вызывают ансамбль. Тесты одиночного `NodeDetector` по-прежнему выполняются.
- Результат без ensemble_boxes: было 7 failed, стало 19 passed, 7 skipped. С ensemble-boxes 1.0.11 и numba 0.68.1: 26 passed, на sahi 0.14.2 и 0.11.36.

## Проверено и чисто
- Склейка труб и перекрёстков: нормировка на месте выполняет те же float32-операции; `fg.any()` равносильно прежнему `max() > 0`.
- После `del` массивы `image_bgr`, `img_bgr`, `heatmaps` и `img` нигде не читаются. Исключение — `image_bgr` под тем же флагом `save_visualizations`, `worker/tasks/segmentation.py:425`. Размеры кадра берутся до удаления.
- Тесты ансамбля с заблокированным импортом sahi (`tests/test_detection_v2_migration.py`, `tests/observability/test_detection_errors.py`): 17 passed.
- Правила 4, 6, 8: эталоны `tools/bench/*.json` не тронуты (добавлен только `p46_memory_probe.py`), флагов нет, новых файлов-артефактов этапов нет.
- Гейт `suite_baseline.py --check --fast` на `0fa5abb` совпадает с прогоном базы в той же облачной среде. Правка `0ace72c` меняет только условие пропуска в одном тестовом файле.
- Не проверено: ultralytics 8.4.34 из lock (в облаке 8.4.228).
