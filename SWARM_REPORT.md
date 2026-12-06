# SWARM_REPORT — поток п. 43 / п. 51 (граф в срезах, лимит PIL)

База `06e1e74`. Первый заход (ветка `road/sw-p43`, коммиты `2b00bce`…`b96a225`) оборвался
по сроку. Второй заход — облачная сессия без срока; работа продолжена от `road/sw-p43`
в ветке **`claude/relaxed-heisenberg-40j0f2`** (единственная ветка, в которую этой
сессии разрешён push; `road/sw-p43` не тронута — для слияния брать эту ветку,
она содержит всю историю `road/sw-p43` плюс коммиты ниже).

## Что сделано

### 1. Сквозная побайтность полного `GraphBuilder.build` против `06e1e74`
- `tests/graph_synth.py` — генератор входов конвейера (`node_mask`, `junction_mask_validated`,
  `bridge_mask_validated`, `skeleton_final`, `coco_validated.json`, `original/image.png`):
  синтетические листы любого размера по зерну (оборудование с дырками, стыки, трубы-ломаные
  и диагонали, мосты 2+2 и битые, боксы napravlenie с направлением) с объектами **на краю
  листа**, в углах, вплотную друг к другу, трубами по крайним строкам/столбцам; режим пустых
  масок; растеризация графов-фикстур `tests/fixtures/graph/*.json` (до 3509×4964) обратно в маски.
- `tools/graph_build_parity.py` — стенд: две рабочие копии (`git worktree add /tmp/base 06e1e74`),
  каждая в своём процессе, параметры `worker/tasks/graph.py`; сравнение md5 `graph.json`,
  `graph_raw_preprocess.json`, verbose-вывода (пути/время нормализованы), всех массивов
  результата (в т.ч. ленивых `labeled_nodes`, `original_image`), PNG оверлея на части случаев.
  Наборы `quick`/`full`/`redteam`/`big`, `--sheet <каталог листа>` — для реального листа.
- `tests/test_graph_builder_lazy.py::test_golden_graph_vs_06e1e74` — 8 эталонов md5, снятых
  кодом `06e1e74` (зелёные и на `06e1e74`, и в ветке).

### 2. `builder.py`
- `original_image` (декод листа) и `labeled_nodes` (int32 H×W) — **лениво**: считаются при
  первом обращении `result[k]`/`result.get(k)` (`_LazyResult`, `dict` с `__missing__`), то
  есть только когда `save()` рисует визуализацию/отладочные картинки. Конвейер (worker
  сохраняет без визуализации) их больше не считает. Наличие файла оригинала проверяется,
  как раньше, в `build()` (та же строка verbose).
- Отладочный дамп `graph/graph_raw_preprocess.json` — под флагом **`PID_GRAPH_SKIP_RAW_DUMP=1`**
  (не писать). Флаг не задан/≠`1` — дамп пишется побайтно как раньше (таблица отката
  `_ARTIFACT_FILES` и её сторож не меняются: новых файлов нет). Запись вынесена в
  `_dump_raw_graph`; сбой записи — `logger.warning` с каталогом (раньше без пути).
- verbose-счётчики `np.sum(mask)` → `_px(mask)`: у `bool` — `np.count_nonzero` (то же число
  и та же строка вывода), иначе `np.sum` как раньше. Под verbose они и были; worker зовёт
  с `verbose=True`, поэтому проход суммой по 26 Мп × 8 масок теперь дешевле.

### 3. П51 — лимит PIL
- Проверено тестами в чистых подпроцессах: `import app.api.diagrams`, `app.services.storage`,
  `modules.graph.core.builder`, `worker.tasks.graph` — лимит снят.
- **Эндпоинт загрузки** `upload_diagram`: тест с PNG 15000×12000 (180 Мп) — только заголовок,
  перекодирование `im.save` подменено, БД/хранилище — заглушки, память под растр не выделяется.
  На `06e1e74` тест красный ровно так: `400 Invalid image: Image size (180000000 pixels)
  exceeds limit of 178956970 pixels, could be decompression bomb`. В ветке — зелёный, размеры
  15000×12000 пишутся в `Diagram`.
- `storage.save_upload`: размеры > 179 Мп возвращаются (тест), не-картинка — `None` с
  warning (uid, stage, файл, байты, тип ошибки), не молча.
- **Red-team нашёл дыру**: автономный CLI графа (`cd modules && python -m graph …`) поднимает
  пакет `graph` верхнего уровня, `modules/__init__.py` не исполняется → лимит оставался
  89 Мп, `load_binary_mask` упал бы на листе > 179 Мп. Красный тест
  `test_limit_lifted_in_standalone_graph_cli` → починка в `modules/graph/__init__.py`
  (импорт `modules.pil_limits`, при `ImportError` — то же снятие на месте).

### 4. Red-team
- **Пробой (общий для `06e1e74` и ветки, не регрессия п. 43):** бокс napravlenie, целиком
  закрытый другим боксом napravlenie (дубль разметки) или объединением нескольких, не получает
  своей метки; `prepare_tracing_data` падал `xs.min()` на пустом массиве — `PipelineError`
  на весь этап графа. На синтетике 5000×5200 случается на обоих зёрнах. Красный тест
  `test_duplicate_napravlenie_box_does_not_crash` → починка в `nodes.py`: пустой бокс
  пропускается (контактов у него нет). Выход на любом листе, где база не падала, не меняется
  (ветка срабатывает только при метке без пикселей). Правила графа не тронуты.
- Окна срезов на вырожденных входах: `dilation` −1, 0, 1, 4, 7; листы 1×1, 2×2, 1×50, 50×1,
  3×400, 400×3 — контакты и мосты в окне == полный кадр (зонд; расхождений 0).
- Полный `build`: тонкие листы 6×500/500×6/12×13, стыки/оборудование/мосты вплотную к четырём
  углам и скелет по всем краям (dilation 0 и 2), **транспонированные листы** (ось [y,x]/[x,y]:
  те же входы с переставленными осями и направлениями), плотный лист 922 узла/1379 рёбер —
  всё побайтно (`--set redteam`, 19/19).
- Тесты `tests/test_graph_redteam_p43.py`: дубль napravlenie (2), вырожденные листы (6),
  пустые маски (5), ось [y,x] на неквадратном листе в углу.

## Как проверено
- Сквозное сравнение `06e1e74` ↔ ветка (`tools/graph_build_parity.py`, py3.12, пины CI):
  - `full`: 43 случая — синтетика 40×60…3000×4200 (по 2–4 зерна), dilation 0–3, 6 вариантов
    пустых масок, лист без объектов на краях, 3 фикстуры графа × dilation 0/1 — **41 побайтно**
    по `graph.json`, `graph_raw_preprocess.json`, stdout, массивам (и PNG оверлея на 777×1003
    и фикстуре `d74eb9f1`). 2 оставшихся — 5000×5200, где **падает сама база** (пробой
    napravlenie выше), сравнивать нечего;
  - `big`: 5000×5200 (26 Мп, ~5700 узлов / ~9800 рёбер) × 2 зерна, убран 1 закрытый бокс
    napravlenie на зерно (иначе падает база) — **2/2 побайтно**, база 306 / 295 с → ветка 68 / 71 с;
  - `redteam`: 19/19 побайтно.
  - Время (одно ядро, облако; база → ветка): синтетика 26 Мп 295–306 → 68–71 с; фикстура 6e7144d5 (17,4 Мп) 10,3 → 1,2–1,4 с;
    синтетика 3000×4200 123–129 → 25 с; 1500×2000 7,1–7,7 → 1,4–1,6 с.
- Тесты пункта: `tests/test_graph_slices.py tests/test_graph_builder_lazy.py
  tests/test_graph_redteam_p43.py tests/test_pil_limit_global.py tests/test_direction_nodes.py
  tests/observability/test_graph_errors.py tests/test_rollback_stage_files.py` — зелёные.
- Гейт `python -X utf8 tools/suite_baseline.py --check --fast` (QT offscreen): exit 1 —
  4 «новых красных» и «усыхание» 42 тестов; **все — окружение облака, доказано прогоном тех
  же тестов на чистой `06e1e74` в этом же окружении (там они красные так же)**:
  - усыхание `test_avoid_router.py` 15→0, `test_edit_avoid.py` 15→0, `ui/test_drag_avoid.py`
    12→0: биндинг libavoid есть только под Windows (`vendor/adaptagrams/win/_adaptagrams.pyd`),
    на Linux тесты пропускаются; отсюда же красный `test_collection_clean::test_suite_does_not_shrink`;
  - `test_layout_smoke::test_invariants_not_worse_than_base`, `ui/test_smooth_redteam.py::
    test_button_keeps_nodes_on_the_sheet[слева|справа]` — раскладка без libavoid идёт запасным
    путём; на `06e1e74` здесь те же 3 красных;
  - позеленел `test_canvas_pipeline_golden::test_t10_corpus_chain[c78e1f02]` (окружение;
    базу не переснимал — снимать надо на win32, где база снята).
  - Первый прогон гейта дал ещё 5-й красный — мой `test_labeled_nodes_lazy_equals_eager`:
    `observability/test_graph_errors.py` перезагружает `builder` в `sys.modules`, патч уходил в
    прежний экземпляр. Починено (модуль через `importlib`), во втором прогоне его нет.
- Окружение: python 3.12 venv с `requirements/constraints-ci.txt` (api+ui+dev+shapely) +
  worker-пакеты и torch с PyPI (download.pytorch.org закрыт прокси облака; системный
  python 3.13 не ставит numpy<2).

## Риск
Низкий. Сквозная побайтность подтверждена на 62 листах до 26 Мп,
включая края, углы, транспонирование и пустые маски; эталоны md5 базы — в наборе.
Остаточный риск — реальные листы с формами, которых нет в синтетике (сложные полигоны
оборудования): `test_golden_graph_on_sheet_r` (лист R) в облаке пропущен — прогнать на
машине разработки (`pytest tests/test_graph_slices.py -k golden`) или
`tools/graph_build_parity.py --sheet storage/diagrams/<uid>`.
Поведенческие изменения (не побайтные по определению):
- `result` сборщика — подкласс `dict`; `len(result)`, `result.keys()`, `dict(result)` до
  обращения не содержат `labeled_nodes`/`original_image` (в репозитории так никто не читает);
- битый файл оригинала раньше ронял `build()`, теперь — только `save()` с визуализацией;
- лист с закрытым боксом napravlenie раньше падал, теперь строится.

## Как откатить
- Всё: не мержить ветку / `git revert` коммитов поверх `06e1e74`.
- По частям: `7afdc2e` (ленивые поля, флаг дампа, лимит в CLI), `90e49ee` (пустой бокс
  napravlenie), `917159f` (эталоны тестов), `tools/graph_build_parity.py` — отдельный коммит.
- Без отката кода: `PID_GRAPH_SKIP_RAW_DUMP` не задавать — дамп пишется как раньше.
- Новые файлы: `modules/pil_limits.py`, `tests/graph_synth.py`, `tests/test_graph_slices.py`,
  `tests/test_pil_limit_global.py`, `tests/test_graph_builder_lazy.py`,
  `tests/test_graph_redteam_p43.py`, `tools/graph_build_parity.py`, `SWARM_REPORT.md` —
  ни один не пишется этапом конвейера на диск листа, в таблицу отката не вносятся.

## Что осталось
- Лист R (реальный, 26 Мп): золотой тест и замер 139 → ? с — только на машине со storage.
- Повторная загрузка оригинала (`app/api/diagrams.py`, reupload через `storage.save_upload`)
  на битом файле по-прежнему пишет `image_width/height = None` и статус UPLOADED (теперь с
  warning). Отклонять ли такой файл 400, как при первой загрузке, — решение API, не п. 51.
- UI-клиент (PySide6) открывает листы своим путём; лимит PIL там проверен только через
  импорт `modules` — отдельной проверки клиента на листе > 179 Мп не было.
- Базу набора переснять на win32 (позеленевший `c78e1f02`) — не в облаке.
