# SWARM_REPORT — road/sw-p52 (П52, облачная проверка 06.12)

## Что сделано
- `worker/tasks/contours.py` + `modules/sam2_contour.py`: при выборочном пересчёте (`ann_ids`) соседи для канала 5 берутся из ВСЕХ подходящих аннотаций листа, как при полном запуске; контуры считаются только для выбранных.
- Тест `tests/test_worker/test_contours_selective.py`: выборочный запуск по одной аннотации даёт тот же канал 5 и тот же контур, что полный.

## Как проверено
- См. «Результаты» ниже.

## Риск
- Низкий–средний: выборочный пересчёт теперь грузит все аннотации листа (чуть дольше), результат меняется — становится равным полному (это цель).

## Как откатить
- `git revert b706b30`.

## Что осталось
- ~~`tools/suite_baseline.py --check --fast` не прогнан~~ — прогнан во втором заходе (ниже).

## Результаты (облако, 06.12 ~21:46 UTC)
- `pytest tests/test_worker/test_contours_selective.py`: 4 passed (нужны scipy, celery).
- Проба «тест ловит баг»: с `worker/tasks/contours.py` и `modules/sam2_contour.py` с 06e1e74 — 2 failed, 2 passed; с веткой — 4 passed. Тест настоящий.

## Второй заход (облако, 06.12, полное окружение)
Окружение: CPython 3.11 venv, torch 2.6.0 (PyPI, исполнение на CPU), `worker.txt -c worker.lock.txt`
+ api/ui/dev с `-c constraints-ci.txt` (PySide6 6.11.2, numpy 1.26.4), `QT_QPA_PLATFORM=offscreen`;
из venv удалён чужой `site-packages/tests` (ultralytics/pybboxes перекрывали `tests/` проекта).

### Red-team (добавлено в `tests/test_worker/test_contours_selective.py`)
Стенду `_run` добавлены параметры `anns` (аннотации листа) и `expect` (статус задачи); старые тесты не менялись.
- Лист без соседей (одна подходящая аннотация + skip-класс поверх неё): канал 5 пуст и при полном, и при
  выборочном запуске, контуры равны.
- Выбранную аннотацию удалили до пересчёта: задача не падает, статус `empty`, контуров нет.
- В выборке удалённая (99), живая (1) и повтор (1): для живой канал 5 и контур = полному запуску, узел один.
- Соседа удалили между запусками: выборочный пересчёт видит лист как он есть — канал 5 = полному
  запуску по листу без соседа (и отличается от канала 5 с соседом — стенд не пустой).
- Выбрана только аннотация skip-класса: `empty`, как при полном (там она тоже не считается).
Пробоя нет. Проба «тесты ловят баг»: с `contours.py`/`sam2_contour.py` из 06e1e74 красные 4 — два
прежних и два новых (`selected_plus_deleted`, `neighbour_deleted_between_runs`); остальные три
red-team теста про пограничные входы и на старом коде зелёные (поведение не менялось).

### Наблюдение вне пункта (код не трогал)
- Выборочный пересчёт пишет `contours_auto.json` ТОЛЬКО с выбранными узлами (а при удалённой выбранной —
  пустой), затирая результат полного запуска; клиент (`ContourTab._on_recognition_done`) грузит файл
  целиком. Так было и до ветки — п. 52 это не меняет. Если предложения по остальным узлам должны
  сохраняться после выборочного пересчёта — это отдельный пункт (слияние в `_save_and_register`).

### Прогоны
- `tests/test_worker/test_contours_selective.py` — 9 passed; `tests/observability/test_contours_errors.py`
  — зелёный (все тесты, импортирующие `sam2_contour`/`worker.tasks.contours`).
- `python -X utf8 tools/suite_baseline.py --check --fast` → exit 1 с тем же составом, что у гейта на
  базе 06e1e74 в том же окружении: усыхание на 42 (`test_avoid_router`, `test_edit_avoid`,
  `ui/test_drag_avoid` → skip без Linux-сборки vendored libavoid), «новые»
  `test_collection_clean::test_suite_does_not_shrink`, `test_layout_smoke::test_invariants_not_worse_than_base`,
  2× `ui/test_smooth_redteam` — все четыре красные и на базе; «позеленел» `test_t10_corpus_chain[c78e1f02]`
  (нет корпуса вне git). Новых красных от ветки нет. Окончательный гейт — локально на win32.

### Гейт повторно — с Linux-сборкой libavoid
Позже в этом же заходе libavoid собран штатным `vendor/adaptagrams/build/build_linux.sh` (swig 4.2) и положен
в `vendor/adaptagrams/linux/` (в .gitignore). С ним гейт базы 06e1e74 — exit 0, и на ветке:
`python -X utf8 tools/suite_baseline.py --check --fast` → **exit 0, «новых красных нет»** (собрано 5495; усыхания нет;
«позеленел» только `test_t10_corpus_chain[c78e1f02]` — нет корпуса вне git). Четыре «новых» красных и
усыхание из прогона выше были целиком из-за отсутствия libavoid.
