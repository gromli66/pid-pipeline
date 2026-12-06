# INTEGRATION_REPORT — пробная интеграция роя (`road/sw-integrate`)

База `06e1e74` (= `road/waist-seat`). Все 15 потоков влиты через `git merge --no-ff` в заданном порядке:
small, p52, p47, p42, p49, p48, p44, p46, p43, api, det, p11, ocr, gen, vc4. **Ни одна ветка не отложена.**
Потом был второй заход: новые коммиты p52, p47, p49, p44, p46, ocr влиты повторно.

Задача этой ветки — заранее найти стыки для финального слияния в `road/swarm-1206`. Сама она в `road/swarm-1206` не идёт.
Её правки стыков (раздел 2) главной сессии нужно повторить при слиянии или забрать cherry-pick.

## Вершины, которые влиты (последний заход)

| поток | вершина | | поток | вершина |
|---|---|---|---|---|
| small | `f9b8a26` | | p43 | `b96a225` |
| p52 | `ee31859` | | api | `8c53dcb` |
| p47 | `8a3a72e` | | det | `3f6433d` |
| p42 | `191dc65` | | p11 | `c5fdf59` |
| p49 | `c87bbff` | | ocr | `4b382e4` |
| p48 | `0b0c1dc` | | gen | `b0bd260` |
| p44 | `707ef69` | | vc4 | `8f4d485` |
| p46 | `0fa5abb` | | | |

## 1. Текстовые конфликты

Текстовых конфликтов кода два. Остальные ожидаемые стыки слились автоматически, и смысл каждого проверен вручную.

| файл | пара | разрешение |
|---|---|---|
| `ui/editors/polyline_mask_editor.py`, `ui/editors/square_mask_editor.py` | p49 ↔ p48 | Конфликт только в импортах. Оставлены оба: `region_undo` (П49) и `mask_prep` (П48). |
| `app/services/storage.py` | p43 ↔ api | Конфликт только в импортах. Оставлены оба: `logging` (П43) и `asyncio` (api). |
| `SWARM_REPORT.md` | все | Конфликт add/add в каждом слиянии. В ветке теперь сводка: отчёт каждой вершины по порядку. **При финальном слиянии решить, что делать с этим файлом**, иначе он конфликтует 14 раз. |

Ожидаемые стыки, которые слились без конфликта, проверены по смыслу:
- `app/api/rollback.py` (gen ↔ api). Правки в разных местах: `bump_generation` перед `commit`, а `os.replace` вместо `copy2+unlink` стоит после коммита. В `diagrams.py` и `validation.py` sw-gen ничего не меняет, конфликта там нет.
- `modules/yolo_detector/{detector,ensemble}.py` (p46 ↔ det). `img_height/img_width` после слияния вычисляются один раз до `del img` (П46), и хвост сырья sw-det читает их корректно. NodeDetector на PIL-пути зовёт `_finish_detections`, а обратная переиндексация там уже по правилу sw-det (имя по финальному id).
- `app/services/project_loader.py` (det ↔ p11 ↔ small). Три независимых поля: `raw_confidence`, `nms_radius`, дефолты `use_tta/binarize=False`.
- `modules/junction_segmentation/inference.py`, `worker/tasks/junction.py` (p46 ↔ p11). Нормализация на месте (П46) идёт до извлечения пиков, NMS по радиусу (П11) — после. `result.pop("heatmaps")` (П46) стоит после вызова с `nms_radius`.
- `worker/tasks/segmentation.py` (api ↔ p46). Правки в разных функциях: окно аннотации у `generate_node_mask` и `del image_bgr` в задаче.

## 2. Новые красные от стыка — найдены и починены в этой ветке

| коммит | пара | что ломалось | починка |
|---|---|---|---|
| `bafaede` | **gen ↔ ocr** | `tests/test_worker/test_ocr_ready_after_merge.py`: 3 теста из базы и новый тест sw-ocr `test_stage_metrics_carry_model_sha`. Сторож поколения (sw-gen) перед стартом любой задачи читает `select(Diagram.generation)`, а у `FakeDB` теста нет `execute`, отсюда `AttributeError`. Три теста из базы красные уже на одной sw-gen: свой гейт поток не прогонял. | В `FakeDB.execute` отдаётся поколение листа. Код задач не тронут. |
| `527c99c` | **p46 ↔ p11** | Новый тест sw-p46 `test_worker_tasks_p46_free_bgr.py::test_junction_drops_bgr_and_heatmaps[*]`. Подделка `junction_seg` без поля `nms_radius` (П11), задача падает с `AttributeError`. | В подделку добавлено `nms_radius=0` (дефолт П11). |
| `37be66b` | **p46 ↔ p43 / api** | `test_pil_limit_global.py::test_storage_non_image_logged_not_swallowed` (П43) и `test_node_mask_crop.py::test_size_unreadable_is_none` (api) падают, если идут в одном процессе после нового `test_detector_p46_real_stack.py`. Причина: импорт ultralytics подменяет `PIL.Image.open` на весь процесс. На не-картинке подменённый `open` пытается доставить pi-heif и бросает `ModuleNotFoundError` вместо `UnidentifiedImageError`, а узкий `except (OSError, ValueError, …)` П43/api его не ловит. | Тест П46 возвращает исходный `PIL.Image.open` после импорта ultralytics. |

## 3. Red-team стыков

**Поколение листа + откат + `asyncio.to_thread` (gen × api).**
- **Найден пробой, починен (`3e2a105`).** После sw-api (п. 54) `reupload_original` полностью заменяет `original/image.png` и сбрасывает статус в UPLOADED, но поколение листа не увеличивал. Задача, начатая на прежнем листе, после перезагрузки коммитила строки и статус поверх неё, и сторож её не отличал. Теперь `bump_generation` вызывается в той же транзакции. Тест `test_generation_bumps_on_reupload_original` без правки красный.
- **Открыто (не чинил, это Ф9 / шаг 2 sw-gen).** `bump_generation` делает read-modify-write без замка строки. sw-api добавил `await asyncio.to_thread(...)` между чтением листа и `commit` в `upload` и `reupload_original`. Откат, закоммиченный в этом окне, даёт двум транзакциям один и тот же номер `g+1` (потерянное обновление). Последний коммит при этом перетирает статус: перезагрузка затирает откат или наоборот. Починка: `SELECT … FOR UPDATE` листа перед правкой (или `generation = generation + 1` в SQL) во всех точках увеличения.
- **Открыто.** Сторож не охраняет файлы: поздняя задача пишет файлы этапа после отката (п. 3 «Что осталось» sw-gen). Номер задачи из API при постановке (`generation_header` в `send_task`) не ставится — тоже отмечено самим sw-gen.
- Проверено: `asyncio.to_thread` копирует контекст, но в API привязки поколения нет (`_current` = None), так что слушатель `before_commit` в процессе API ничего не делает. Потоков без копии контекста (ThreadPoolExecutor с коммитом в БД) в воркере нет.

**Кэш моделей OCR + п. 20 (ocr).**
- `max_tokens` (п. 20) передаётся в каждый вызов `rec(...)` (`recognize_boxes`). Закэшированный предиктор Surya не мутируется, поэтому флаг одного проекта не протекает в другой в том же процессе.
- Второй проход по повёрнутому листу зовёт закэшированный YOLO через тот же `predict_tiled` с теми же kwargs. ultralytics сливает kwargs в `predictor.args`, но набор ключей в каждом вызове одинаковый, так что после задачи с флагом ВКЛ ничего не остаётся. Пробоя нет. Тесты sw-ocr (`test_ocr_redteam_p20.py`, `test_ocr_code_fixes.py`, флаг `code_fixes` только при `True`) на интеграции зелёные.

**Граф в срезах + vc4 (p43 × vc4).**
- Прямой связи в коде нет: vc4 трогает `layout/*` и `worker/tasks/layout.py`, П43 — `graph/core/{nodes,tracing,bridge_preprocessing,direction_nodes}`. Связь только через данные: граф П43 идёт на вход раскладки.
- Сквозная проверка, которой не было у П43: `GraphBuilder.build` с параметрами `worker/tasks/graph.py` на 4 синтетических листах (400×600, 257×513, 800×300, 1000×1000; узлы прижаты к краю листа, мосты, перекрёстки). Результат (без `elapsed_time`) **побайтно равен** `06e1e74`. При одинаковом графе раскладка vc4 с выключенной свёрткой совпадает (сверка sha самого vc4 на 4 фикстурах). Тесты раскладки в гейте — как в базе.
- Замечание к vc4 (не стык): в метрики стадии раскладки теперь пишутся ключи `fold: None, fold_failed: None` и при выключенном флаге. Это расходится с правилом «флаг выкл = старое поведение побайтно», если метрики стадии считаются выходом.

**Детекция пп. 1/4 + П46 (det × p46).** Новый тест `tests/test_swarm_junction_detection.py` (`cebbe7d`): ансамбль с `raw_confidence` (п. 1) на пути П46 (один PIL-образ кадра на все головы). Проверено:
- боевой выход равен выходу без сырья;
- все головы получают один образ, кадр не тронут;
- `last_raw["image_wh"]` — размеры кадра;
- сырьё несёт голоса ниже боевого порога.

Пробоя нет. Заметки:
- В воркер сырьё ещё не подключено (`raw_confidence` читается конфигом, но `EnsembleDetector` в `worker/tasks/detection.py` его не получает). Когда будут писаться `detection/heads_005.json` и `merged_005.json`, их **нужно внести в таблицу отката**.
- Пакета `ensemble_boxes` нет ни в одном `requirements/*.txt`, хотя `EnsembleDetector` без него не сливает. Для теста ставил вручную, тест делает `importorskip`.

**П48 + П49 + П50.** Ветки для П50 в рое нет (`road/sw-*` его не несут), поэтому проверен стык П48 × П49. Новый тест `tests/ui/test_swarm_junction_mask_undo.py` (`4df07cd`):
- лист готовится в другом потоке (П48), подготовка удаляется и собирается сборщиком, после этого действие и отмена дают побайтно исходную маску (П49), в редакторах труб и перекрёстков;
- смена листа через `load_prepared` при непустом стеке очищает стек, и отмена не пишет куски прежнего листа в новый (размеры разные);
- смена яркости подложки между действием и отменой отмену не ломает.

Пробоя нет. Тесты обоих потоков (`test_undo_region.py`, `test_mask_tabs_off_gui.py`) на интеграции зелёные.

## 4. Как проверено

- Окружение облака: Python 3.13, torch 2.15 CPU (с PyPI: download.pytorch.org закрыт прокси), всё из `requirements/{dev,ui,worker,api}.txt`, PySide6 offscreen. Доставлены системные `libegl1/libgl1/libxkbcommon0` и пакет `greenlet` (без него не собирается `tests/conftest.py`).
- Тесты всех потоков (все файлы `tests/`, добавленные или изменённые относительно `06e1e74`, плюс 3 файла стыков): **600 passed, 6 skipped, 0 failed**.
- `python -X utf8 tools/suite_baseline.py --check --fast` на `road/sw-integrate` и **на чистом `06e1e74` в том же окружении**. Итог одинаковый:
  - 4 «новых» красных: `test_collection_clean::test_suite_does_not_shrink`, `test_layout_smoke::test_invariants_not_worse_than_base`, `ui/test_smooth_redteam::test_button_keeps_nodes_on_the_sheet[слева|справа]`;
  - «усыхание» 42: `test_avoid_router`, `test_edit_avoid`, `ui/test_drag_avoid` — libavoid есть только win `.pyd`.

  Всё это — окружение (Linux, numpy 1.26.4 из lock, нет libavoid), а не код. Новых красных от интеграции **0**; счёт: 6038 собрано / 26 failed / 9 errors (база в облаке: 5444 / 26 / 9). Против записанной базы (32 красных, win32) сверить можно только на Windows-стенде.

## 5. Красные внутри потоков (не стыки, в ветке не чинились)

- sw-gen сам по себе краснит 3 теста OCR (см. раздел 2). Починка в этой ветке тестовая, её стоит перенести в sw-gen.
- sw-p44 на первом заходе (`bd0b349`) краснил `tests/observability/test_skeleton_extension_substeps.py::test_substeps_log_start_end_duration`: подделка `cv2.imread` не доходила до `read_mask_gray`. Во втором заходе поток это починил (`707ef69`, «пробой изоляции фикстуры»).
- Не код роя, но риск рядом с П46/П43: в процессе воркера ultralytics (8.4.34 из lock тоже) на ЛЮБОЙ не-картинке в `PIL.Image.open` пытается доставить pi-heif во время работы (`check_requirements`). Код с узким `except (OSError, ValueError, …)` в процессе с загруженным ultralytics получит `ModuleNotFoundError` или попытку `pip install`. Сейчас такие места (`storage.save_upload`, `validation._image_size_hw`) работают только в API, где ultralytics не грузится.

## 6. Что сделать при финальном слиянии в `road/swarm-1206`

1. Порядок тот же. Конфликты разрешаются как в разделе 1. Для `SWARM_REPORT.md` нужно принять решение: в этой ветке сводка собирается скриптом из вершин веток.
2. Перенести 4 правки стыков: `bafaede`, `527c99c`, `37be66b` (тесты) и `3e2a105` (поколение при перезагрузке оригинала). Тесты стыков `cebbe7d` и `4df07cd` — по желанию.
3. До включения флагов: замок строки листа при увеличении поколения (раздел 3); таблица отката для сырья детекции; `ensemble_boxes` в requirements.
