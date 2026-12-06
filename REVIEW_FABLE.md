🔴 0 · 🟡 2 · старое 0

# Ревью Fable — ветка `road/sw-det`

Независимое ревью модели Fable (субагент), координатор — облачная сессия-ревьюер роя. База `06e1e74`.
Проверенные вершины: круг 1 (предварительно, ветка ещё менялась), `6c16300` (полный дифф, круг 2), `ea798c8` (правка, круг 3).

## Итог
Блокирующих (🔴) нет. Два 🟡 найдены, оба закрыты: первое автором (`902322b`), второе правкой ревью (`ea798c8`).

## Замечания и что с ними сделано

**R1 круга 1 [🟡, закрыто автором `902322b`]** `app/services/project_loader.py:70`, `worker/tasks/detection.py:196`. Ключ `raw_confidence` читался из YAML проекта, но до детектора не доходил; сырьё никуда не писалось, хотя комментарий обещал файлы.
Сценарий: `raw_confidence: 0.05` в модели проекта → `EnsembleDetector` строится без него → файлов нет, в логе ни слова, ключ молча не действует.
Закрыто: `worker/tasks/detection.py:282-283`, `_persist_raw` пишет `detection/yolo_raw.json`; файл внесён в таблицу отката `_ARTIFACT_FILES[YOLO_PREDICTED]` (`app/api/rollback.py:168-169`). Тесты `test_rollback_removes_raw_with_yolo_predicted`, `test_worker_off_after_on_removes_stale_raw`.

**R1 круга 2 [🟡, исправлено `ea798c8`]** `worker/tasks/detection.py:77`, `modules/yolo_detector/raw.py:138`. Путь и sha256 весов головы в `yolo_raw.json` брались из словаря по метке `tile{tile_size}`; у голов с одинаковым `tile_size` метка совпадает.
Сценарий: две головы с `tile_size: 1280` (`a.pt`, `b.pt`), `raw_confidence: 0.05` → у обеих в `yolo_raw.json` записаны `weights: b.pt` и sha256 от `b.pt`; голоса первой приписаны чужим весам (порча данных сырья).
Правка: путь берётся из `h["weights"]` (`raw.py:139`). Тест `tests/test_detection_raw_weights.py` — 2 passed (на старом коде падает). Для голов с разными `tile_size` `yolo_raw.json` побайтно равен `6c16300`; при выключенном сырье файла нет, как раньше.

## Осталось / на заметку
- В ветке нет `SWARM_REPORT.md` (тесты брались из сообщений коммитов).
- `tests/test_detection_raw.py` (32 теста) в облаке целиком skip: нет `ensemble_boxes`. С `ensemble_boxes` 1.0.11 из временной папки — 89 passed.
- Равенство боевого выхода «головы на 0.05 + фильтр `>`» = «головы на боевом пороге» проверено на ultralytics 8.4.228 + sahi 0.14.2 со случайными весами (8 пар, 664–4428 боксов, списки идентичны с порядком). На боевых весах не проверялось — их нет в облаке.

## Проверено и чисто
- Правило 4: новый файл один (`detection/yolo_raw.json`), он в таблице отката.
- Правила 6/7: при выключенных флагах выход ансамбля = база на 400 случайных наборах (wbf/nms/soft_nms/адаптивный WBF, пустые головы). Отличается только `class_name` после переиндексации (намеренно, `5d1c486`; в `yolo_predicted.txt` и CVAT не идёт).
- Штатные тесты: `test_class_names_reindex`, `test_rollback_stage_files`, `observability/test_detection_errors`, `test_detection_v2_migration` — 55 passed, 1 skipped.
- Гейт `tools/suite_baseline.py --check --fast` на `ea798c8`: результат совпадает с прогоном базы `06e1e74` в том же облачном окружении (см. оговорку про среду в `REVIEW_FABLE_ALL.md` ветки `road/sw-review`). Новых красных нет.

## Оговорки среды
Python 3.13, numpy 2.x (пин `<2` не ставится на 3.13), torch CPU с PyPI, нет libavoid и ensemble_boxes. Реальных листов и весов нет — только синтетика и фикстуры `tests/`.

Одобрение агента ≠ одобрение Максима.
