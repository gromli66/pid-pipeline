# SWARM_REPORT — ветка road/sw-p44 (п. 44 плана работ + bg_mask из п. 40)

## Что сделано
- Проверен WIP прошлого агента (коммит 14c3910): `task_skeletonize` без полнокадровых проходов —
  `trace_from_endpoint` на `set` вместо `zeros_like` на каждый конец; BFS на плоском индексе;
  `mask_refinement` векторно; дилатация только тайлов с точками группы (`fast_ops.dilate_groups_tiled`);
  `np.min(axis=2)` → `cv2.min` (только 3-канальный uint8, иначе старый путь); маски через
  `IMREAD_GRAYSCALE` только если PNG — 8-битный серый (`_png_is_gray8`), иначе старый путь;
  одно чтение/бинаризация оригинала за задачу; `bg_mask`: нет аннотаций «background» → `None`.
- Добавлены red-team тесты (`tests/test_skeleton_speed_equiv.py`, конец файла): концы скелета на
  краю/в углу листа, одиночный пиксель, весь `process_single_image` на пустой маске, полутоновой
  маске не 0/255, цветной маске, трубах вдоль края листа. Пробоя не нашлось — починка не понадобилась.

## Как проверено
- `python -X utf8 -m pytest tests/test_skeleton_speed_equiv.py -q` → 37 passed (эталон — дословные
  копии функций базы 06e1e74 в `tests/_skeleton_legacy_ref.py`; сравнение PNG побайтно).
- `tests/test_mask_refinement.py` — зелёный. Падения `tests/test_refactoring.py` — нет fastapi в
  облачном окружении (ModuleNotFoundError), к П44 не относятся.
- `tools/suite_baseline.py --check --fast` запущен: «СУДИТЬ НЕЧЕМ — сбор pytest сломан (exit 2)» из-за неполного
  облачного окружения (нет fastapi/torch/PySide6), не из-за ветки. Прогнать при приёмке локально.
- Замер A0 138 → 31 с в облаке не повторён (реальных листов нет).

## Риск
- Сквозной тест `process_single_image` подменяет на эталон только `trace_from_endpoint`,
  BFS, чтение маски и min по каналам; тайловая дилатация и `mask_refinement` сверены с эталоном
  отдельными юнит-тестами (тайлы 1024/64/37), а не внутри сквозного прогона.
- Побайтность проверена на синтетике, не на реальных листах — золотой тест на листе R
  (скрипт стенда swarm_2026-12-06/work_p44/) нужно прогнать локально.

## Как откатить
- `git revert` коммитов ветки поверх 06e1e74 (WIP 14c3910 + коммит тестов/отчёта);
  новые файлы: `modules/skeleton_extension/fast_ops.py`, `tests/_skeleton_legacy_ref.py`,
  `tests/test_skeleton_speed_equiv.py` — код, не файлы этапа, в таблицу отката не входят.

## Что осталось
- Полный suite_baseline, золотой тест на реальном листе, замер времени A0.

## Второй заход (облако, 06.12, полное окружение)
Окружение: CPython 3.11 venv, torch 2.6.0 (сборка с PyPI, исполнение на CPU — download.pytorch.org
закрыт прокси облака), всё из `requirements/worker.txt -c worker.lock.txt` + api/ui/dev с
`-c constraints-ci.txt` (PySide6 6.11.2, numpy 1.26.4), `QT_QPA_PLATFORM=offscreen`.
Из venv удалён `site-packages/tests` (его ставят ultralytics и pybboxes; перекрывал `tests/` проекта
и ронял сбор `from tests.test_rollback_endpoint import ...`).

### Пробой и починка
- **Новый красный, найден гейтом и прогоном соседей:** `tests/observability/test_skeleton_extension_substeps.py::
  test_substeps_log_start_end_duration`. Причина — изоляция фикстуры `proc`: она подменяет `cv2` моком и
  делает свежий импорт `processing`, а новый модуль `skeleton_extension.fast_ops` (п. 44) оставался в
  `sys.modules` привязанным к моку ПЕРВОГО теста — во втором тесте `read_mask_gray` читал маску через
  мёртвый мок → `MagicMock > 127` → `process_single_image` = False. Заодно модуль с моком протекал
  соседям по сессии. Код этапа ни при чём — побайтность не затронута.
- Починка (коммит 49e2c87): фикстура снимает `skeleton_extension.fast_ops` из кэша до импорта и
  возвращает прежний после теста. Красные до починки (проверено на старой фикстуре): сам тест +
  новые `test_fast_ops_cv2_is_this_tests_mock_and_does_not_leak[1,2]`,
  `test_fast_ops_not_left_mocked_after_fixture` — 4 failed; после — 6 passed.

### Red-team (добавлено, пробоя нет)
- `dilate_groups_tiled`: чётные диаметры и d=1/2 (якорь эллипса смещён), точки ровно на шве тайлов
  (тайлы 16/17/1024), эллипс больше листа (лист 5x300, d=41).
- `read_mask_gray`: PNG палитра / серый+альфа / RGBA / RGB / 1 бит / 16 бит → старый путь, побайтно;
  серый 8 бит с tRNS → быстрый путь, побайтно; JPEG, нет файла, файл короче заголовка, обрезанный PNG,
  мусор с подписью PNG → то же, что старое чтение (None там, где было None).
- BFS: цель в пикселе (0, 0) — плоский индекс 0 ложен; проверено, что `is not None` держит путь
  (и для конца, и для скелета чужой компоненты), побайтно = эталону.

### Прогоны
- `tests/test_skeleton_speed_equiv.py` — 55 passed; `test_mask_refinement.py`, `observability/*skeleton*`,
  `test_progress_model.py`, гейты статусов/диспетчеризации, `test_worker/test_imports.py`,
  `test_rollback_stage_files.py`, `ui/test_stage_maps_invariant.py` (все тесты, импортирующие изменённые
  модули) — зелёные; `test_refactoring.py` — 11 красных, все в базе (32 известных).
- `python -X utf8 tools/suite_baseline.py --check --fast` → exit 1, но **состав красных совпадает
  с прогоном того же гейта на базе 06e1e74 в том же окружении** (отдельный worktree):
  - усыхание на 42: `test_avoid_router.py` 15→0, `test_edit_avoid.py` 15→0, `ui/test_drag_avoid.py` 12→0 —
    нет Linux-сборки vendored libavoid (`vendor/adaptagrams`), тесты уходят в skip;
  - 4 «новых» красных: `test_collection_clean::test_suite_does_not_shrink` (следствие того же усыхания),
    `test_layout_smoke::test_invariants_not_worse_than_base` и `ui/test_smooth_redteam::
    test_button_keeps_nodes_on_the_sheet[слева|справа]` (раскладка без libavoid);
  - «позеленел» `test_canvas_pipeline_golden::test_t10_corpus_chain[c78e1f02]` (корпуса вне git нет).
  На ветке собрано 5502 против 5444 на базе — +58 новых тестов ветки, все зелёные.
  Вывод: новых красных от ветки нет. Окончательный гейт — локально на win32 (там есть libavoid).

### Гейт повторно — с Linux-сборкой libavoid
Позже в этом же заходе libavoid собран штатным `vendor/adaptagrams/build/build_linux.sh` (swig 4.2) и положен
в `vendor/adaptagrams/linux/` (в .gitignore). С ним гейт базы 06e1e74 — exit 0, и на ветке:
`python -X utf8 tools/suite_baseline.py --check --fast` → **exit 0, «новых красных нет»** (собрано 5544; усыхания нет;
«позеленел» только `test_t10_corpus_chain[c78e1f02]` — нет корпуса вне git). Четыре «новых» красных и
усыхание из прогона выше были целиком из-за отсутствия libavoid.
