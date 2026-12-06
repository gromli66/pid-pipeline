# SWARM_REPORT — сводка отчётов потоков (собрана в road/sw-integrate)

Каждый раздел — SWARM_REPORT.md вершины своей ветки road/sw-* на момент последнего вливания.
Отчёт интеграции — INTEGRATION_REPORT.md.

---

<!-- road/sw-small @ 17035de -->

# SWARM_REPORT — road/sw-small (облачная проверка 06.12)

## Что сделано
- п. 7: умолчания загрузчика сегментации `use_tta`/`binarize` = False (`app/services/project_loader.py`).
- п. 33: shapely в `requirements/ui.txt` и в обе спеки PyInstaller.
- п. 53: один `opencv-contrib-python-headless==4.11.0.86` в `requirements/worker.lock.txt`; `Dockerfile.worker` снимает лишние opencv и ставит contrib заново с проверкой `cv2.ximgproc`.
- WIP b777fc5 разобран и ПРИНЯТ: чинит реальный баг — в RUN-строке Dockerfile стояли буквальные `\n` вместо переносов (sh дал бы `pip install ... n` — сборка падает); тест-страж в `tests/test_requirements_pins.py` ловит буквальный `\n` и проверяет перенос «\».

## Как проверено
- Чтение диффа; тесты веток — см. раздел «Результаты» ниже (дописано по факту прогона).
- `cv2.ximgproc` при установке по lock: см. «Результаты».

## Риск
- Низкий: умолчания и упаковка. Если кто-то полагался на неявный `use_tta=True` — поведение меняется (это и есть цель п. 7).

## Как откатить
- `git revert` нужного коммита (4518b3a п.7, f869d78 п.33, 89e1ea4 п.53, b777fc5 исправление Dockerfile).

## Что осталось
- Реальная сборка образа `docker build -f Dockerfile.worker` в облаке не выполнялась (нет docker) — проверить на машине с docker.
- ~~`tools/suite_baseline.py --check --fast` не прогнан~~ — прогнан во втором заходе (ниже).

## Результаты (облако, 06.12 ~21:45 UTC)
- `pytest tests/test_requirements_pins.py tests/test_project_loader_defaults.py tests/test_client_spec.py`: 11 passed, 2 skipped (нет `vendor/adaptagrams/linux` — платформенный пропуск).
- Установка по lock (`opencv-contrib-python-headless==4.11.0.86`, `numpy==1.26.4`) в чистое окружение: `cv2.__version__ == 4.11.0`, `cv2.ximgproc.thinning` доступен.
- WIP-коммит b777fc5 проверен и оставлен (не WIP по сути: тест-страж зелёный).

## Второй заход (облако, 06.12, полное окружение)
Окружение набора: CPython 3.11 venv, torch 2.6.0 (PyPI, исполнение на CPU), `worker.txt -c worker.lock.txt`
+ api/ui/dev с `-c constraints-ci.txt` (PySide6 6.11.2, numpy 1.26.4), `QT_QPA_PLATFORM=offscreen`;
из venv удалён чужой `site-packages/tests` (ultralytics/pybboxes перекрывали `tests/` проекта).
libavoid для Linux собран штатным `vendor/adaptagrams/build/build_linux.sh` (swig 4.2) и положен в
`vendor/adaptagrams/linux/` (в .gitignore, в git не идёт) — без него гейт «усыхал» на 42 теста.

### cv2.ximgproc при установке по lock — проверено имитацией слоёв Dockerfile.worker
Чистый venv python3.11, слои по порядку: torch 2.6.0 → `sam2 --no-build-isolation` →
`pip install -r worker.txt -c worker.lock.txt` (lock ветки) → слой OpenCV ветки → ensemble → lxml → flower.
- После слоя worker.txt стоят ВСЕ ТРИ пакета (`opencv-python`, `-headless`, `-contrib-headless`, все
  4.11.0.86 — их тянут ultralytics/albumentations/sahi, lock их больше не пинит, резолвер всё равно
  берёт 4.11.0.86 из-за numpy 1.26.4). Слой OpenCV снимает три и ставит один contrib →
  `4.11.0 ximgproc ok`; в финале один `opencv-contrib-python-headless`, `cv2.ximgproc.thinning` есть.
  `pip check` ругается, что ultralytics/albumentations/albucore/sahi «требуют» opencv-python(-headless) —
  ожидаемо, модуль `cv2` у них тот же.
- **Пробой (найден имитацией):** слой `pip install ensemble-boxes==1.0.9 numba==0.60.0 llvmlite==0.43.0`
  отдельным вызовом не видит ни lock, ни `numpy<2.0.0` из worker.txt; ensemble-boxes тянет pandas без пина,
  свежий pandas 3.1.2 требует numpy>=2 — и образ тихо уезжал на **numpy 2.0.2** (мимо `numpy==1.26.4` lock и
  комментария «numba/llvmlite запинены под numpy<2.0»). Было и до ветки (слой не менялся), но это тот же
  класс дефекта, что п. 53: состав образа решает порядок/дата сборки, а не lock. Решил чинить здесь.
- Починка: слои ensemble-boxes и flower идут с `-c requirements/worker.lock.txt` (lock лежит в /app к этому
  моменту, стадия flower наследует его). Повторная имитация: numpy 1.26.4, pandas 3.0.6 (последний под
  numpy 1.26), numba 0.60.0, celery 5.6.3/kombu 5.6.2 как в lock, один contrib, ximgproc есть; импорт
  cv2/numpy/pandas/numba/ensemble_boxes/torch/ultralytics/albumentations/sahi — без ошибок.
  Остаток: pandas по-прежнему без пина (подберётся под numpy 1.26). Реальный `docker build` не делался.

### Red-team «сборка без contrib» (добавлено в `tests/test_requirements_pins.py`)
- Код проверки `python -c "..."` вынимается из RUN-слоя Dockerfile и исполняется против заглушки `cv2`
  БЕЗ `ximgproc` → обязан упасть (AttributeError про ximgproc), с ним → `ximgproc ok`. Мутация проверки
  на `getattr(cv2, 'ximgproc', None)` (сборка прошла бы молча) — тест красный.
- То же вживую в имитации: venv только с `opencv-python-headless` → команда из Dockerfile падает.
- Без contrib рантайм не падает, а молча уходит на запасной путь: `_fast_skeletonize`
  (морфологический скелет вместо Zhang-Suen — другой результат), `dataset.py`, junction —
  skimage. Поэтому падение именно СБОРКИ — единственная защита; оно проверено.
- Переустановка contrib в Dockerfile — с тем же пином, что lock, и с `--no-deps`.
- Слой OpenCV — после `-r requirements/worker.txt`, поздние RUN не ставят opencv заново.
- `test_redteam_later_layers_keep_lock_numpy`: каждый поздний `pip install` — с `-c worker.lock.txt` или
  `--no-deps` (lxml без зависимостей — исключение). До починки красный (ensemble и flower), после — зелёный.

### П. 7 и п. 33 — сверено
- Единственный YAML проекта с секцией segmentation (`thermohydraulics.yaml`) задаёт `use_tta`/`binarize`
  явно false — боевое поведение не меняется; других потребителей умолчаний загрузчика нет.
- shapely в ui.txt == worker.txt == dev.txt (2.1.2); спеки PyInstaller — `tests/test_client_spec.py`
  (с Linux-биндингом libavoid теперь не пропускается) — зелёный.

### Прогоны
- Все тесты, касающиеся изменённых файлов (project_loader, требования, спеки; 30 файлов) — красные только
  из базы (22, все в 32 известных).
- `python -X utf8 tools/suite_baseline.py --check --fast` → **exit 0, «новых красных нет»**
  (собрано 5498; «позеленел» `test_t10_corpus_chain[c78e1f02]` — нет корпуса вне git). Гейт базы 06e1e74 в
  том же окружении — тоже exit 0.

---

<!-- road/sw-p52 @ 91fd646 -->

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

---

<!-- road/sw-p47 @ 221df15 -->

# SWARM_REPORT — road/sw-p47 (П47, облачная проверка 06.12)

## Что сделано
- `compute_bridge_cuts` в `modules/graph_to_fxml.py` и `modules/canvas_to_fxml.py`: пары с непересекающимися рамками отбрасываются до дорогой проверки, рёбра узла берутся из индекса инцидентности вместо перебора всех рёбер.
- Тест эквивалентности `tests/test_fxml_speed_equiv.py`: строка FXML сравнивается побайтно с эталонной (код с 06e1e74) на фикстурах и синтетике.

## Как проверено
- См. «Результаты» ниже.

## Риск
- Средний: граничные случаи отсечения по рамкам (касание ровно по границе, нулевая ширина). Отсечение должно быть нестрогим (касание = пересечение), иначе разрез пропадёт.

## Как откатить
- `git revert d15146a`.

## Что осталось
- ~~`tools/suite_baseline.py --check --fast` не прогнан~~ — прогнан во втором заходе (ниже).

## Результаты (облако, 06.12 ~21:45 UTC)
- `pytest tests/test_fxml_speed_equiv.py`: 33 passed, 2 skipped (листы storage `pid_pipeline_deploy` недоступны в облаке).
- Покрыты: побайтное равенство FXML с кодом 06e1e74 на фикстурах и синтетике, касание торцом (зазор 0) и зазор ≤ 1e-3 px, сохранение касания по границе рамки в префильтре, порядок индекса инцидентности.
- НЕ успел своими пробами: рамки нулевой ширины и мосты на краю листа отдельно — проверить (срок 00:50 МСК).

## Второй заход (облако, 06.12, полное окружение)
Окружение: CPython 3.11 venv, torch 2.6.0 (PyPI, исполнение на CPU), `worker.txt -c worker.lock.txt`
+ api/ui/dev с `-c constraints-ci.txt` (PySide6 6.11.2, numpy 1.26.4), `QT_QPA_PLATFORM=offscreen`;
из venv удалён чужой `site-packages/tests` (ultralytics/pybboxes перекрывали `tests/` проекта).

### Red-team (добавлено в `tests/test_fxml_speed_equiv.py`, эталон — прежние функции из того же файла)
- Касание рамок ровно по границе: угол в угол, торец в торец на одной прямой (denom=0), вершина на
  середине чужого отрезка, касание только по x / только по y — разрезы те же, где мост есть — он есть.
- Нулевая ширина/высота рамки: вертикаль × горизонталь, полилиния-точка на чужой трубе, две
  горизонтали на одной y, две вертикали внахлёст, все вершины в одной точке.
- Мосты на краю листа: пересечения ровно на x=0 / y=0, на правой и нижней кромке image_size и за
  ними (отрицательные координаты, waypoint ровно на кромке); масштабы 1.0 и 0.25 — словарь разрезов
  и вся строка FXML (`generate_fxml` с page_size None/A3, `generate_canvas_fxml`) побайтно.
- Дробный фазз: 1600 листов по 5 рёбер, сдвиги до 1e7 px, почти коллинеарные пары (наклон до 1e-12).
  Отдельной пробой вне набора — 600 тыс. почти параллельных пар со сдвигом до 1e9 и зазором 2–10 px:
  `_segment_intersection` ни разу не дал точку разнесённым рамкам — отсев с запасом 1 px не меняет
  состав разрезов.
- Битое ребро без `target`: прежний обход ронял KeyError на любом узле-оборудовании, индекс — только на
  инцидентном; проверено, что снаружи (`generate_fxml`, `generate_canvas_fxml`) падение то же — тот же
  тип и текст исключения.
- Тесты не пустые: мутация «строгое сравнение рамок» (`<=` вместо `<`, запас 0) даёт 6 красных.
  Мутация «запас 0, сравнение нестрогое» — все зелёные: касание по границе держит уже нестрогость,
  запас 1 px — лишь подстраховка от округления.
Пробоя не нашлось — починка кода не понадобилась.

### Прогоны
- `tests/test_fxml_speed_equiv.py` — 51 passed, 2 skipped (листы storage только на машине Максима);
  все тесты, импортирующие `graph_to_fxml`/`canvas_to_fxml` (16 файлов, в т.ч. golden холста и UI-паритет)
  — 469 passed, 7 skipped, 2 failed: `ui/test_smooth_redteam::test_button_keeps_nodes_on_the_sheet[слева|справа]`
  — падают так же на базе 06e1e74 в этом окружении (нет Linux-сборки vendored libavoid).
- `python -X utf8 tools/suite_baseline.py --check --fast` → exit 1 с тем же составом, что у гейта на
  базе 06e1e74 в том же окружении: усыхание на 42 (`test_avoid_router`, `test_edit_avoid`,
  `ui/test_drag_avoid` → skip без libavoid), «новые» `test_collection_clean::test_suite_does_not_shrink`,
  `test_layout_smoke::test_invariants_not_worse_than_base`, 2× `test_smooth_redteam` — все четыре
  красные и на базе; «позеленел» `test_t10_corpus_chain[c78e1f02]` (нет корпуса вне git).
  Новых красных от ветки нет. Окончательный гейт — локально на win32.

### Гейт повторно — с Linux-сборкой libavoid
Позже в этом же заходе libavoid собран штатным `vendor/adaptagrams/build/build_linux.sh` (swig 4.2) и положен
в `vendor/adaptagrams/linux/` (в .gitignore). С ним гейт базы 06e1e74 — exit 0, и на ветке:
`python -X utf8 tools/suite_baseline.py --check --fast` → **exit 0, «новых красных нет»** (собрано 5539; усыхания нет;
«позеленел» только `test_t10_corpus_chain[c78e1f02]` — нет корпуса вне git). Четыре «новых» красных и
усыхание из прогона выше были целиком из-за отсутствия libavoid.

---

<!-- road/sw-p42 @ 6f2439c -->

# SWARM_REPORT — road/sw-p42 (п. 42 плана работ)

## Что сделано
- `ui/services/status_provider.py`: опрос `get_status` + `get_stages` вынесен в фоновую нить
  (`threading.Thread`, daemon); результат уходит в GUI-поток через внутренний сигнал
  `_poll_result` (QueuedConnection, FIFO). Логика кэша, сигналов и unwatch осталась в GUI-потоке,
  порядок прежний (`stages_updated` → `status_updated` → при необходимости unwatch).
- Наложение опросов исключено: пока прошлая нить жива, тик пропускается.
- Гонки unwatch/watch: на каждый watch заводится новая эпоха, ответ с чужой эпохой отбрасывается.
- Исключения не-APIError в нити пишутся в лог с uid и превращаются в `error_occurred`; нить не умирает молча.
- Провайдер удалён во время опроса: `RuntimeError` на emit перехватывается, в лог пишется warning.
- `wait_for_poll(timeout)` — для тестов и закрытия.
- Спорное решение: `threading.Thread` вместо QThread/QThreadPool. Нить не трогает Qt-объекты,
  кроме emit сигнала, и проще останавливается (daemon, не держит выход приложения).

## Как проверено
- `QT_QPA_PLATFORM=offscreen python -X utf8 -m pytest tests/ui/test_status_provider_thread.py tests/ui/test_confirm_wakes_status_watch.py -q`: всё зелёное.
- Тесты: фейк со `sleep(5)` — цикл Qt отвечает; сервер упал — окно не замерзает; порядок сигналов прежний;
  unwatch во время опроса. Red-team (добавлено в этой сессии): опросы не накладываются; unwatch+watch во время опроса
  не доставляет старый ответ; неожиданное исключение приходит как error; удаление провайдера во время опроса не роняет приложение.
- Red-team не нашёл ни одного пробоя (ни один тест не покраснел), поэтому чинить ничего не пришлось.
- `tools/suite_baseline.py --check --fast` НЕ прогонялся: не хватило времени до срока.

## Риск
- Нить daemon: при выходе из приложения запрос «в полёте» обрывается. Он только читает, поэтому данные не страдают.
- `force_update` по-прежнему синхронный и идёт в GUI-потоке. Его вызывает действие оператора, а не таймер.

## Как откатить
`git revert` коммитов ветки поверх `06e1e74` (файлы `ui/services/status_provider.py`, `tests/ui/test_status_provider_thread.py`, этот отчёт).

## Что осталось
- Прогнать `suite_baseline --check --fast`.
- Решить, переводить ли `force_update` в фон.
- Возможно, добавить явный `unwatch_all()` + `wait_for_poll()` в closeEvent окон. Сейчас без него можно обойтись: нить daemon, а RuntimeError перехватывается.

---

<!-- road/sw-p49 @ ab65536 -->

# SWARM_REPORT — п. 49 (отмена хранит кусок, а не лист)

Ветка `road/sw-p49`, база `06e1e74`. Диф против базы — только `ui/editors/{frame_editor,polyline_mask_editor,square_mask_editor,region_undo}.py`, `tests/ui/test_undo_region{,_redteam}.py`, этот отчёт (нет `app/`, `alembic/`, `worker/`).

## Что сделано
- `ui/editors/region_undo.py` — стек отмены кусками (RectPatch / TilePatch / DiffPatch), редакторы рамки, полилинейной и квадратной масок переведены на него (заход 1).
- **Red-team (заход 2, облако)** — `tests/ui/test_undo_region_redteam.py`, 16 тестов; 7 покраснели на коде захода 1 (коммит `8e437f6`), починка — `c87bbff`.

### Найденные пробои и починка
Отмена кусками верна только при инварианте «текущая картинка == картинка сразу после верхней записи стека». Полная копия листа этого не требовала — она затирала всё. Нарушителей нашлось четыре:

1. **Сохранение (ручное и автосейв) впекало квадраты-кисти / полилинии в маску НА МЕСТЕ** (`save_masks`, `save_mask`). Сценарий: заливка → квадрат → сохранение → Ctrl+Z ×2 — квадрат оставался в маске и уходил на сервер следующим сохранением. С полной копией вторая отмена его затирала; с куском — нет.
   Починка: сохранение рисует в КОПИЮ маски (`_with_squares`, `_paint_polylines(out)`); маска редактора не меняется, файл побайтно тот же (те же примитивы тем же пером поверх той же маски — тест `test_square_save_does_not_touch_masks` + все тесты сохранения вкладок).
   Попутно ушли два старых бага того же корня: после сохранения Ctrl+ПКМ по квадрату убирал объект, а впечённые пиксели оставались; «изменить размер» после сохранения оставлял впечённый квадрат старого размера рядом с новым.
2. **Ластик впекал полилинии мимо стека** (`_bake_polylines_to_mask` выкидывал их записи). Отмена мазка кусками вырезала впечённые линии плитками ластика (дыры по 256 px).
   Починка: впёк — запись стека `("bake", TilePatch, линии)`: коридор плиток 64×64 вдоль каждого отрезка (`TilePatch.grab_segment`, не bbox: диагональ листа ≠ лист). Отмена возвращает маску до впёка, линии — объектами со своими записями, и сразу снимает последнюю линию, чтобы Ctrl+Z был виден (сам возврат линий картинку не меняет).
3. **Ctrl+Z с зажатой кнопкой ластика**: продолжение мазка писало в уже снятый кусок и не имело записи (а следующий Ctrl+Z съедал чужую). Починка: `undo()` заканчивает мазок; продолжение — новое действие.
4. **Кусок мог лечь в лист другой геометрии** молча (новый лист больше) или частично (TilePatch/DiffPatch). Сейчас так не бывает — загрузка чистит стек, — но защиты не было. Починка: куски помнят (ширина, высота, Б/px) листа и `restore` отказывает `ValueError` ДО любой записи; у квадратов обе маски проверяются до записи в первую. Редакторы ловят ТОЛЬКО этот `ValueError`, пишут `logger.error` с размерами и числом записей, сбрасывают стек и говорят оператору «история отмены сброшена». Без `except Exception`.

### Что проверено и не пробилось
- смена листа (другого размера) при непустом стеке — во всех трёх редакторах стек пуст, Ctrl+Z ничего не трогает;
- перекрывающиеся действия: прямоугольники внахлёст, тянутые «назад», мазки по границе плиток 512, угол листа, за край листа — каждый шаг отмены побайтно;
- «изменить размер» → заливка того же пятна → удаление пятна → «изменить размер» обратно → отмена ×4: маски, центры (`_points`) и применённый размер — побайтно на каждом шаге;
- длинная серия: 120 действий ластика — в стеке ровно 50, память стека < 3 листов (было бы 50), отмена всех 50 — побайтно; рамка — 45 боксов, в стеке 30, < 1 листа;
- отмена после сохранения у рамки (обрезка + бокс + полигон с сохранениями между ними).

## Как проверено (Linux, offscreen, синтетика)
- `QT_QPA_PLATFORM=offscreen python -X utf8 -m pytest tests/ui/test_undo_region.py tests/ui/test_undo_region_redteam.py -q` — **30 passed** (длинные серии держат хеши шагов, не листы — ~37 с на весь файл).
- Полный UI-набор редакторов и вкладок масок/рамки (всё, что трогает `frame_editor` / `polyline_mask_editor` / `square_mask_editor` / `save_mask*` / `undo_stack`: 25 файлов) — **460 passed** (201 + 259).
- `tools/suite_baseline.py --check --fast` — см. ниже.

## Гейт
`python -X utf8 tools/suite_baseline.py --check --fast` (Linux, CPython 3.13, PySide6 6.12.1, torch 2.15 с PyPI — CPU-индекс download.pytorch.org закрыт прокси облака): **exit 1**, но вердикт **тот же, что на чистой базе `06e1e74`** в этом же окружении (прогнан отдельно, worktree):
- сейчас: собрано 5474, `failed 26 / passed 5426 / skipped 15 / errors 9`; база 06e1e74 здесь же: 5444, `failed 26 / passed 5396 / skipped 15 / errors 9` (+30 — новые тесты ветки, все зелёные);
- «усохло» 42 теста — `test_avoid_router.py`, `test_edit_avoid.py`, `ui/test_drag_avoid.py` (15+15+12 → 0): adaptagrams есть только как `vendor/adaptagrams/win/_adaptagrams.pyd`, на Linux пропуск;
- «новые красные» 4 — `test_collection_clean::test_suite_does_not_shrink` (то же усыхание), `test_layout_smoke::test_invariants_not_worse_than_base`, `ui/test_smooth_redteam::test_button_keeps_nodes_on_the_sheet[слева|справа]` — все четыре красные и на базе 06e1e74 (раскладка/числа платформенные; база снята на win32);
- «позеленел» `test_canvas_pipeline_golden::test_t10_corpus_chain[c78e1f02]` — и на базе тоже.
Множество красных ветки = множество красных базы (сверено скриптом по двум логам). Новых красных от п. 49 нет. Окончательный гейт — на Windows-машине Максима.

## Риск
Высокий по-прежнему (данные оператора). Поведение сохранения изменилось по форме (маска в памяти больше не содержит квадраты/линии после сохранения), но не по содержанию файла. Где-то вне редакторов могли читать `editor.mask1_image`/`mask_image` после сохранения, рассчитывая на впечённые квадраты: grep по `ui/` таких мест не нашёл (`export_points` берёт `_points`, а не маску).

## Конфликт с п. 48
`road/sw-p48` переписывает загрузку тех же двух редакторов (`load_prepared`, `mask_prep`). Диф п. 49 их загрузку не трогает, но файлы общие — при слиянии будет текстовый конфликт в `polyline_mask_editor.py` / `square_mask_editor.py` (импорты, `_qimage_to_numpy`). Разрешение механическое; после слияния гонять оба набора тестов.

## Найдено, но не чинилось (вне п. 49)
- `PipeTab`/`JunctionTab.has_unsaved_changes()` = `len(undo_stack) > baseline`: (а) после сохранения и Ctrl+Z изменения есть, а вкладка говорит «нет»; (б) при полном стеке (50) новое действие длину не меняет; (в) `_saved` после первого успешного сохранения назад не сбрасывается. Это флаг «сохранено» — тема п. 48 (там же «флаг сохранено только после успеха»); здесь не трогал, чтобы не плодить конфликт.

## Как откатить
`git revert` коммитов ветки после `06e1e74` (или просто не мержить ветку). Только red-team: `git revert c87bbff 8e437f6`.

## Что осталось
- Ревью Максима; ручной прогон на реальном листе A0 (замер памяти стека на 30–50 шагах).

---

<!-- road/sw-p48 @ e126e1d -->

# SWARM_REPORT — поток П48 (ветка road/sw-p48)

База `06e1e74`. Диф против базы — только `ui/` и `tests/ui/` (нет `app/`, `alembic/`, `worker/`).

## Что сделано
### Заход 1 (WIP `eaf67db`, проверен в `0b0c1dc`)
- `ui/editors/mask_prep.py`: подготовка numpy→QImage вне GUI; порог `B+G+R>=384` в uint16 вместо `mean>=128`.
- Редакторы «Труб»/«Перекрёстков»: подготовка листа в потоке загрузчика (`prepare_*_load` → `load_prepared`), в GUI — `QPixmap.fromImage` и сцена; подложка `Grayscale8` из кэша серого.
- `artifact_downloader.py`: хук `prepare`; `appearance_panel.py`: debounce ползунка затемнения (80 мс), подложка не пересчитывается при той же яркости.

### Заход 2 (облако): red-team + доделки
Red-team — `tests/ui/test_mask_tabs_redteam.py` (24 теста). **9 красных** на коде захода 1 (коммит `83e8670`), починка — `77436f5`:

| # | Пробой | Починка |
|---|---|---|
| 1–2 | Вкладку закрыли, пока лист **готовился**: загрузчик всё равно испускал `finished` с листом (получателя нет — Qt его выкидывал, но подготовка шла до конца секундами, мимо потолка ожидания на выходе `EXIT_WAIT_MS`, и лист A0 жил в памяти) | после подготовки — проверка остановки → `Stopped` (тот же исход, что при остановке во время скачивания); `prepare_*_load(should_stop=…)` проверяет остановку между шагами (`mask_prep.stop_point`) |
| 3–4 | **PNG не записался** (диск/права) → `QImage.save` вернул `False`, его глотали; на сервер уходил файл **прошлого** сохранения, вкладка ставила «сохранено» | `mask_prep.save_png` поднимает `OSError`; вкладка — отказ, на сервер не уходит ничего |
| 5–6 | Правка **после** сохранения не считалась несохранённой: `_saved` после первого успеха назад не сбрасывался → при закрытии не спрашивали | флаг по ревизии стека: `RevisionDeque.revision` растёт на каждом действии и каждой отмене; `has_unsaved_changes() = revision != _saved_revision`; `_saved` сбрасывается в начале сохранения |
| 7–8 | Ctrl+Z после сохранения — «изменений нет» (длина стека меньше базы) | то же — ревизия |
| 9 | У квадратной маски нет плиток: каждая правка перегоняла в `QPixmap` весь лист | `SquareMaskEditor`: маски плитками `MASK_TILE_SIZE = 512` (как у `polyline_mask_editor`), заливка/удаление пятна перекрашивают только плитки под bbox правки |

Проверено и не пробилось: двойное открытие этапа во время подготовки (первая вкладка закрыта, её поток кончился, вторая открыла СВОЙ лист); закрыл–открыл заново во время подготовки (лист первой не доезжает до второй); QImage из `mask_prep` и из подготовки в потоке после `del` массивов + `gc` + перезаписи памяти — пиксели те же (везде `.copy()`; grep по `ui/` других `QImage(<buffer>…)` без копии не нашёл); debounce: 20 тиков ползунка → 1 пересчёт последним значением, настройка пишется сразу.

**Сохранение и автосейв в рабочем потоке** (`ui/services/off_gui.py: run_off_gui`): кодирование PNG и выгрузка (маски, COCO, центры) идут в рабочем потоке; GUI-поток ждёт во вложенном цикле событий **без ввода оператора** (`ExcludeUserInputEvents`) — окно перерисовывается, таймеры идут, а маска под кодированием не меняется. Контракт «сохранение вернуло True/False» синхронный, как был (на нём стоят автосейв, «Подтвердить», вопрос при закрытии). Повторный вход (тик автосейва во время ручного сохранения — таймер не ввод) отсечён флагом `_saving`, автосейв пишет «сохранение уже идёт». Тесты: выгрузка ждёт события, которое ставит таймер GUI-потока (сохранение в GUI-потоке дало бы тупик); поток выгрузки ≠ GUI; ручное и автосейв; повторный вход.

Сохранение больше не впекает квадраты/полилинии в маски редактора: `masks_for_save()` / `mask_for_save()` отдают копии с ними (файл побайтно тот же — те же примитивы поверх тех же масок). Это та же починка, что в п. 49 (там она нужна отмене кусками); здесь — чтобы рабочий поток кодировал свою картинку.

**Спорное (решил сам):**
- Вложенный цикл вместо полностью асинхронного сохранения: асинхронное ломает синхронный контракт `_save_*() -> bool` (`AutoSaveService._call_save`, «Подтвердить», вопрос при закрытии). Ввод оператора на время сохранения откладывается — раньше окно в это время вообще стояло.
- `tests/ui/test_unsaved_question.py::test_pipe_save_opens_a_modal_when_the_operator_saves` подставлял редактор со старым методом `save_mask`; подстановка обновлена под новый шов (`mask_for_save` / `write_mask`), утверждения теста (отказ → модалка у оператора, `False`) не тронуты.

## Как проверено (Linux, offscreen, синтетика)
- `tests/ui/test_mask_tabs_redteam.py` — 24 passed; `test_mask_tabs_off_gui.py` — 9 passed; `test_square_size_ops.py` — зелёный.
- Смежные наборы (автосейв, отказы записи центров, отказы загрузки, закрытие вкладок с потоками, вопрос о несохранённом, Ctrl+S, completion, типы артефактов, прогресс загрузки, мусор Qt в потоках, страж потоков, ловушки открытия, загрузчик, undo-to-save-point) — 245 passed.
- `python -X utf8 tools/lint_gate.py --check` — `[OK] долг не вырос`, mypy 0.

## Гейт
`python -X utf8 tools/suite_baseline.py --check --fast` (Linux, CPython 3.13, PySide6 6.12.1, torch 2.15 с PyPI — CPU-индекс pytorch закрыт прокси облака): **exit 1, вердикт тот же, что на чистой базе `06e1e74` в этом же окружении** (база прогнана отдельно):
- сейчас: собрано 5477, `failed 26 / passed 5429 / skipped 15 / errors 9`; база здесь же: 5444, `failed 26 / passed 5396` (+33 — новые тесты ветки, зелёные);
- «усохло» 42 (`test_avoid_router` / `test_edit_avoid` / `ui/test_drag_avoid`: adaptagrams есть только `win/_adaptagrams.pyd`) и 4 «новых красных» (`test_collection_clean::test_suite_does_not_shrink`, `test_layout_smoke::test_invariants_not_worse_than_base`, `ui/test_smooth_redteam::test_button_keeps_nodes_on_the_sheet[слева|справа]`) — те же на базе; база гейта снята на win32.
Множество красных ветки = множество красных базы. Окончательный гейт — на Windows.

## Риск
Средний: меняется путь открытия и сохранения вкладок «Трубы»/«Перекрёстки». Самое заметное оператору — на время сохранения ввод откладывается (окно при этом живое). Отображение квадратной маски — плитками; визуально то же (тест «сложенные плитки == маска»).

## Конфликт с п. 49
`road/sw-p49` тоже меняет `save_mask`/`save_masks` (копия вместо впёка — то же решение), конструкцию стека и впёк полилиний. При слиянии — текстовые конфликты в `polyline_mask_editor.py` / `square_mask_editor.py`. Разрешение: взять `mask_for_save`/`masks_for_save` отсюда (п. 49 рисует так же), стек — `RevisionDeque` отсюда; впёк п. 49 строит стек через `self.undo_stack = deque(...)` — заменить на `self.undo_stack.rebuilt(...)`, иначе ревизия потеряется. `_restore_mask` п. 49 зовёт `_update_mask{1,2}_display()` без области — с плитками работает (перекрашивает все), можно сузить до bbox куска. После слияния — оба набора red-team.

## Как откатить
`git revert 77436f5 83e8670` (заход 2); весь п. 48 — плюс `0b0c1dc eaf67db`.

## Что осталось по П48 (из плана захода 1, не брал)
1. «Рамка» — скачивание через `ArtifactDownloader`.
2. Графовый редактор — декод подложки только при показе.
3. Замер на реальном A0 (лаг GUI при открытии/сохранении) на Windows.

---

<!-- road/sw-p44 @ d3ff157 -->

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

---

<!-- road/sw-p46 @ 0fa5abb -->

# SWARM_REPORT — поток П46 «меньше копий листа в памяти» (ветка `road/sw-p46`)

Второй (облачный) заход, 2026-12-06. Прошлый заход оставил непроверенный WIP-коммит `47a9e46`; отчёта не было.

## Что сделано

Выход побайтно тот же; меньше одновременных копий листа.

| место | было | стало |
|---|---|---|
| `modules/yolo_detector/detector.py` `NodeDetector.detect(ndarray)` на SAHI/предобработке | `image.copy()` на каждую модель | **read-only вид** кадра (0 байт). Прямой путь ultralytics (без SAHI) — с копией, как было |
| `NodeDetector.detect(PIL)` (новое, зовёт только ансамбль) | — | SAHI берёт PIL как есть; иначе `np.asarray` тех же байтов |
| `modules/yolo_detector/ensemble.py` `EnsembleDetector.detect` | ndarray в каждую модель → у каждой своя копия + свой PIL (sahi 0.11) | `_shared_frame`: на sahi 0.11 (прод) — **один PIL-образ** на все модели той же функцией SAHI `read_image_as_pil`; свой бинаризованный кадр после этого удаляется. На sahi ≥ 0.12 — ndarray (там `slice_image` режет без копии, а PIL заставил бы копировать). Откат на ndarray и при сбое сборки PIL (float-кадр) или несовпадении размера |
| `modules/pipe_segmentation/inference/engine.py` склейка | `np.maximum(w,…)` и `prob/w` — две новые float32-карты листа; маска `astype(uint8)*255` — ещё две | нормировка на месте (`out=`), маска — `bool.view(uint8)` и `*=255` на месте; `fg` считается один раз |
| `modules/junction_segmentation/inference.py` склейка | новые `[H,W]` и `[2,H,W]` float32 | на месте (`out=`) |
| `worker/tasks/segmentation.py` | BGR-копия листа живёт всю задачу | `del image_bgr` сразу после `cvtColor`, **только если** `save_visualizations` выключен (оверлей рисуется из BGR) |
| `worker/tasks/junction.py` | BGR-копия и тепловые карты `[2,H,W]` float32 живут до конца | `del img_bgr` (дальше нужен только RGB), `result.pop("heatmaps")` после инференса |

Правки поверх WIP (найдены red-team'ом, каждая — красный тест → починка):

1. **Мутация входа на sahi ≥ 0.12** (`test_single_detector_mutating_model_frame_intact[shape1]`). WIP отдавал SAHI сам кадр
   без копии. В sahi 0.14 `slice_image` режет ndarray без копии, и на узком кадре (ширина = слайсу) `np.ascontiguousarray`
   тоже не копирует → модель получает **вид кадра вызывающего**, запись модели тихо портит кадр (а в ансамбле — вход
   следующей модели). Починка: read-only вид — запись становится громкой ошибкой, копии по-прежнему ноль.
2. **float32-кадр в ансамбле** (`test_dtype_channels_match_old_path[float32]`). WIP строил PIL вне `try` → сырое `TypeError`
   вместо `InferenceError(step="inference")`, как было. Починка: при сбое сборки PIL — откат на старый путь (warning с
   shape/dtype), та же ошибка всплывает в `detector.detect` и типизируется как раньше.
3. **Регресс памяти на sahi ≥ 0.12** (зонд, не тест): общий PIL-образ на sahi 0.14.2 давал +200 МБ против старого кода
   (337.9 против 135.4 МБ на листе 5000×7000). Починка: выбор по наличию `read_image_as_pil(..., return_arr=)`.
4. Тест старого WIP `test_node_detector_ndarray_sahi_no_copy` переписан под read-only вид (`base is frame`, не `is frame`).

## Как проверено

Окружение облака: Python 3.13, numpy 2.5, torch 2.15 (с PyPI — индекс download.pytorch.org закрыт прокси, CPU-режим),
**sahi 0.11.36 и ultralytics 8.4.34 — как в `requirements/worker.lock.txt`** (прод), плюс прогон под sahi 0.14.2 через
`PYTHONPATH`. Весов и реальных листов нет — синтетика.

- `tests/test_detector_p46_real_stack.py` (новый, 10 тестов) — **настоящий** sahi + ultralytics: YOLO из `yolov8n.yaml`
  со случайной инициализацией (seed), порог 1e-6 → сотни детекций. Модель SAHI обёрнута журналом слайсов (хеш байтов,
  делит ли память с кадром, можно ли писать; учтён и пакетный путь sahi ≥ 0.12). Держит: per-model детекции и
  последовательность байтов слайсов = старому пути (ndarray-копия в каждую модель), с бинаризацией и без; кадр не
  меняется; слайсы либо не делят память с кадром, либо read-only; модель, пишущая во вход, не портит ни кадр, ни
  соседнюю голову; порядок голов не влияет на детекции каждой головы; серый 2D / BGRA / float32 — тот же исход, что у
  старого пути (детекции или та же причина ошибки).
- `tests/test_detector_no_copy.py` (WIP, доработан) — заглушка SAHI: один PIL на три модели (0.11) / read-only вид (≥ 0.12),
  детекции = старому пути.
- `tests/test_tiled_inference_inplace.py` (WIP, доработан) — склейка труб и перекрёстков побайтно = старой формуле
  (маска, карта вероятностей, `coverage_pct`/`mean_confidence` через `repr`, тепловые карты, точки), с постобработкой и
  без, **float16-тайлы (AMP)**; маска — писабельный C-непрерывный uint8; пик tracemalloc ≤ 3/4 плоскостей.
- `tests/test_worker_tasks_p46_free_bgr.py` (новый, 4 теста) — задачи `task_segment_pipes` / `task_detect_junctions`
  гоняются по-настоящему (`task.run`), подменены БД/конфиг/модели/torch. Weakref на BGR-лист и тепловые карты: без
  визуализации BGR к инференсу уже освобождён; **с визуализацией** — жив, оверлей побайтно = формуле; у перекрёстков
  BGR и карты освобождены при любом флаге, визуализация из RGB та же.
- Краснота доказана: на старом коде (`06e1e74`, git worktree) красные — 3 теста `no_copy`, 2 теста пика памяти, 3 теста
  задач (сегментация без визуализации, перекрёстки ×2); на WIP (`47a9e46`) — float32 (sahi 0.11 и 0.14), узкий кадр с
  пишущей моделью (sahi 0.14), `no_copy` (0.14). Мутация «`del image_bgr` безусловно» краснит кейс «визуализация вкл».
- Итог по файлам пункта: **26 passed** на sahi 0.11.36; детекционные — 13 passed и на sahi 0.14.2.

Замер пика памяти (`tools/bench/p46_memory_probe.py`, лист 5000×7000×3 = 100.1 МБ, свой подпроцесс на случай,
`MALLOC_MMAP_THRESHOLD_` фиксирован; два повтора совпали до 0.1 МБ; подробно — `MEASUREMENTS.md` §153):

| шаг | до | после |
|---|---|---|
| ансамбль, sahi 0.11.36 (прод) | 438.0 МБ | 337.8 МБ (−1 лист) |
| ансамбль, sahi 0.14.2 | 135.4 МБ | 35.6 МБ (−1 лист) |
| трубы `predict` | 666.2 МБ | 402.5 МБ |
| перекрёстки `run_inference` | 709.3 МБ | 477.2 МБ |

Гейт `python -X utf8 tools/suite_baseline.py --check --fast` (QT offscreen): **rc 1, но все отклонения — окружение
облака, не пункт**; доказано прогоном тех же тестов на чистом дереве `06e1e74` (до пункта, git worktree) — те же
красные и та же усушка:
- усушка 42 тестов: `test_avoid_router.py` 15→0, `test_edit_avoid.py` 15→0, `ui/test_drag_avoid.py` 12→0 — skip
  «vendored-биндинг libavoid недоступен»: в `vendor/adaptagrams` лежит только Windows-сборка (`win/`), облако — Linux/py3.13;
- новые красные (4): `test_collection_clean::test_suite_does_not_shrink` (та же усушка),
  `test_layout_smoke::test_invariants_not_worse_than_base`, `ui/test_smooth_redteam::test_button_keeps_nodes_on_the_sheet[слева|справа]`
  — на `06e1e74` красные так же (раскладка без libavoid);
- позеленел 1 (`test_canvas_pipeline_golden::test_t10_corpus_chain[c78e1f02]`) — базу НЕ переснимал: окружение не
  эталонное (Windows/py3.11), пересъём — решение на эталонной машине.
Ни один файл П46 в этих тестах не участвует. На Windows-эталоне гейт стоит перепрогнать перед слиянием.

## Риск

- **Низкий** для склейки и задач воркера: те же float32-операции в том же порядке, побайтность держат тесты.
  Маска труб теперь — вид bool-массива (`mask.base` — bool); для потребителей это обычный писабельный C-непрерывный
  uint8 (проверено тестом), но код, который смотрит в `.base`/`OWNDATA`, увидит разницу (в репозитории такого нет).
- **Низкий/средний** для детекции: кадр, переданный в `NodeDetector.detect(ndarray)` с SAHI/предобработкой, модель
  теперь видит как read-only. Если когда-нибудь модель/SAHI начнёт писать во вход — будет громкая ошибка вместо копии
  (раньше `.copy()` молча это допускал). Настоящий ultralytics 8.4.34 во вход не пишет (тест на настоящем стеке).
- Выбор пути в ансамбле зависит от версии sahi (`return_arr` в сигнатуре). Прод запинен на 0.11.36; обе ветки покрыты.
- `NodeDetector.detect` теперь принимает и `PIL.Image` (до правки — только путь/ndarray); вне ансамбля так не зовут.

## Как откатить

Код: `git revert` коммитов ветки `road/sw-p46` поверх `06e1e74` (WIP `47a9e46` и все последующие) — флагов нет,
поведение до пункта восстанавливается целиком. Новых файлов-артефактов этапов нет (таблица отката `_ARTIFACT_FILES`
п. 25 не затронута: пункт не пишет новых файлов на диск листа). Новые файлы — только тесты, зонд
`tools/bench/p46_memory_probe.py` и разделы `MEASUREMENTS.md` §153 / этот отчёт.

## Что осталось / заметки

- Ансамбль на sahi 0.11 всё ещё держит общий PIL-образ + `np.asarray` от него внутри SAHI на каждую модель (по очереди) —
  это −1 лист, но не 0. Дальше — только обновлением sahi (на 0.14 — 0.36 листа) или своим слайсингом; вне пункта.
- Под-шаг `stitch` трубного движка: пик теперь задаёт инференс, а не склейка; следующий кандидат — батч тайлов.
- Окружение облака: пакеты ultralytics 8.4.34 и pybboxes кладут в site-packages верхнеуровневый пакет `tests`, который
  затеняет `tests/` проекта (сбор pytest падает на `from tests.… import`). Здесь удалён вручную; в CI-окружении
  (api+ui+dev) ultralytics нет. Если гейт будут гонять в воркер-образе — это надо учесть.
- Номер раздела `MEASUREMENTS.md` §153 может совпасть с соседним потоком роя — при слиянии перенумеровать.
- Спорное, решённое самостоятельно: read-only вид вместо «просто без копии» (громкая ошибка лучше тихой порчи);
  выбор пути по версии sahi вместо безусловного PIL (иначе обновление sahi превращает пункт в регресс).

---

<!-- road/sw-p43 @ bcea82d -->

# SWARM_REPORT — ветка road/sw-p43 (п. 43, п. 51)

База `06e1e74`. Агент облачной сессии получил ветку в 21:41 UTC при сроке 21:50 UTC — на доработку было ~8 минут.

## Что сделано
- Прогнан WIP прошлого агента (`2b00bce`): `nodes.py`, `bridge_preprocessing.py`, `tracing.py`, `direction_nodes.py` (срезы по `find_objects`, `bincount`, `np.zeros` вместо `zeros_like`, кэш отклонения), `modules/pil_limits.py` (снятие `MAX_IMAGE_PIXELS` глобально, подключено в `app/`, `modules/`, `worker/__init__.py`), `storage.py` (без глотания ошибки и размеров None).
- Починен тест `test_buried_connector_bincount_equiv[3]`: на seed 3 случайная синтетика даёт пустой набор; равенство старого (`ndimage.sum`) и нового (`bincount`) путей выполнялось, падало только утверждение «набор не пустой». Теперь оно проверяется для остальных seed.

## Как проверено
- `pytest tests/test_graph_slices.py tests/test_pil_limit_global.py` — 76 passed, 1 skipped (сравнения старый/новый на синтетике, вкл. объекты на краю листа и среза).
- Тесты графа/трассировки/мостов/направлений: 632 passed; 5 failed — все `ModuleNotFoundError: PySide6` (UI-тесты, PySide6 в облаке не поставлен), не регрессия.
- `tools/suite_baseline.py --check --fast` запущен: «СУДИТЬ НЕЧЕМ — сбор pytest сломан (exit 2)»: в облаке не поставлены torch и PySide6, поэтому весь набор не собирается. С базой (32 красных) не сравнено.
- Побайтность `graph.json`/`graph_raw_preprocess.json` на полном `GraphBuilder.build` против `06e1e74` НЕ проверена — только поузловые сравнения из `test_graph_slices.py`.

## Не сделано (осталось)
- `builder.py`: ленивый декод и `labeled_nodes` под визуализацию, отладочный дамп под флаг, `np.sum` под verbose — не тронуто.
- П51: `app/api/diagrams.py` (PIL `Image.open` при загрузке) и `modules/graph/builder.py` закрыты глобальным снятием лимита: `app/__init__.py` и `modules/__init__.py` импортируют `modules/pil_limits.py` до любого кода пакета (проверено чтением; тест `test_pil_limit_global.py` зелёный). Сквозной загрузки > 179 Мп через API в облаке не было.
- Red-team (края листа, пустые маски, касание края среза, ось [y,x]/[x,y]) — только то, что уже есть в `test_graph_slices.py`.
- Сквозная побайтность полного сборщика графа на фикстурах `tests/` и синтетике разных размеров.
- Замер 139 → 4 с на 26 Мп не выполнен.

## Риск
Средний: код срезов покрыт поузловыми сравнениями, но не сквозным сравнением JSON графа. Главный риск — `findContours` у объекта на краю листа/среза (поле `dilation+2`). Не мержить до сквозной побайтной проверки.

## Как откатить
`git revert` коммитов ветки поверх `06e1e74` (или просто не мержить ветку). Новые файлы: `modules/pil_limits.py`, `tests/test_graph_slices.py`, `tests/test_pil_limit_global.py`, `SWARM_REPORT.md` — артефактов этапов на диске не создают, в таблицу отката не вносились.

---

<!-- road/sw-api @ 646abd2 -->

# SWARM_REPORT — поток `api` (п. 40, 41, 50, 54 плана работ), второй заход

База: `road/sw-api` @ `8c53dcb` (WIP прошлого захода, не проверенный) поверх `06e1e74`.
Коммиты этого захода запушены в ветку сессии `claude/upbeat-dirac-iz3e42`
(fast-forward от `road/sw-api`; системные правила облачной сессии разрешают push
только в неё). `road/sw-api` не тронута — влить `claude/upbeat-dirac-iz3e42` в неё
или сразу по маршруту доски.

## Что сделано

### П40 — маска аппаратов в окне аннотации
- `worker/tasks/segmentation.py::generate_node_mask` и
  `app/api/validation.py::_generate_node_mask_from_coco` — WIP прошлого захода
  проверен и оставлен: рисование PIL на ОДНОМ полноразмерном черновом холсте в
  абсолютных координатах, чтение/обнуление только окна (крайние координаты ±2 px),
  «пустой рисунок → bbox» по каждой аннотации, редкие ветки (RLE, битые/NaN/огромные
  координаты, мусор в сегментации) — прежним расчётом во весь лист. Копии cv2/PIL
  НЕ сведены; `bg_mask` в `worker/tasks/skeleton.py` не тронут.
- API: размеры листа без `cv2.imread` оригинала — из `images` COCO, иначе из
  заголовка PIL (`_image_size_hw`); при EXIF-повороте или сбое заголовка — прежний
  `cv2.imread` (у него свои правила поворота).

### П41 — синхронное из `async def` — в `asyncio.to_thread`
- `update_nodes` (расчёт маски, размеры по заголовку), `upload`/`reupload`
  (декод и PNG-кодирование, рендер PDF — общая `_to_canonical_png`),
  `build_prtx` (чтение артефактов, base64 скана; ответ сервиса декодируется в
  потоке), `storage.delete_diagram_folder` (`rmtree`).
- `rollback.py`: `copy2`+`unlink` → `os.replace` — **инлайн**, без `await` между
  коммитом и восстановлением (иначе `/frame/save` того же листа вклинивается и
  затирается сырым). Сбой — `logger.error` с uid и прежний 500.
- `build_prtx`: между проверкой `_PRTX_JOBS` и записью «building» `await` нет;
  `to_thread` стоит ДО проверки. `--workers` не тронут.
- **Red-team нашёл гонку, починено:** с расчётом маски в потоке два `update_nodes`
  одного листа перемешивались (COCO одной правки, `node_mask.png` другой).
  Новый `app/services/sheet_locks.py` — per-(операция, uid) `asyncio.Lock`
  (WeakValueDictionary); под замком — `SELECT … FOR UPDATE` строки листа, чтобы
  ждали и запросы других воркеров uvicorn.

### П54 — `reupload_original` как `upload`
- Канонический `original/image.png` (PDF — страница `page` @ `PDF_RENDER_DPI`,
  исходник `source.pdf`), размеры, строка ORIGINAL_IMAGE обновляется/создаётся
  (раньше не обновлялась вовсе — `file_size` оставался от прежнего листа).
- Решено самостоятельно (спорное): перезагрузка снимает следы ПРЕЖНЕГО листа —
  `image_raw.png` (бэкап очистки рамки), `source.pdf` (если новый лист не PDF) и
  маркер `ORIGINAL_CLEANED`. Без этого: `/frame/save` нового листа не делал своего
  бэкапа («уже есть»), а откат за рамку возвращал в `image.png` СТАРЫЙ лист;
  `/frame/complete` пропускал новый лист без очистки. Заперто сквозным тестом.
- **Red-team нашёл гонку, починено:** две перезагрузки разом давали файл от одной
  и размеры от другой — запись под `sheet_lock("original", uid)` + FOR UPDATE.
- Не тронуто (правило «статус листа не менять инлайном»): прежняя строка
  `diagram.status = UPLOADED` в reupload осталась как была — пункт её не касается.

### П50 — ETag и сессионный кэш оригинала
- Сервер `download_artifact`: `ETag` = sha256 СОДЕРЖИМОГО (в потоке; кэш тега по
  stat-ключу inode/размер/mtime_ns/ctime_ns, LRU 512), `If-None-Match` (список,
  `W/`, `*`) → `304` без тела. Файл, изменившийся во время подсчёта, отдаётся без
  тега. Почему не mtime+размер (как штатный тег Starlette): откат рамки возвращает
  бэкап со СТАРЫМ mtime, `/frame/save` пишет на месте — тег по stat полагался бы на
  зернистость часов ФС; тест с подделанным mtime того же размера это запирает.
- Клиент `APIClient.download_artifact`: для `original_image` — кэш
  (uid, тип) → (ETag, копия в своём temp-каталоге), запрос всегда идёт с
  `If-None-Match`; 304 → копия в `dest`. Пропавшая копия → полная перекачка; ответ
  без тега → запись забыта; каталог снимается в `close()`. Остальные типы — как раньше.

## Как проверено
- Тесты пункта (все зелёные):
  `tests/test_node_mask_crop.py` (41: старый == новый побайтно на случайных и
  краевых COCO, 3 000 дробных полигонов в абсолютных координатах, доказательство
  неинвариантности PIL к сдвигу, листы 1×1/1×7/5×1, края/углы, пустой полигон,
  инвариант «всё нарисованное — в окне»);
  `tests/test_api_offload.py` (6: не в главном потоке, цикл не стоит,
  `node_mask.png` == прежний код + тот же `imencode`, гонка `update_nodes`,
  `os.replace` == `copy2`+`unlink` по байтам/mtime/правам);
  `tests/test_reupload_original.py` (13: PNG == прежний код `upload` на 7 режимах,
  JPEG/PDF, строка артефакта, 400 без записи, сквозная цепочка
  очистка→перезагрузка→очистка→откат, гонка двух перезагрузок);
  `tests/test_download_etag.py` (13: приёмка «два скачивания → второе 304; после
  `/frame/save` → 200» на настоящем HTTP клиент↔сервер, ETag после отката рамки,
  тот же размер+mtime, запись посреди хэша, параллельные скачивания одного листа);
  `tests/test_prtx_build_endpoint.py` (+2: два `build_prtx` разом → одно задание,
  скан читается/кодируется вне цикла).
- Мутации: «`await` между проверкой и записью `_PRTX_JOBS`» → красный; «запас окна
  0» → 21 красный; «без 304» → 7 красных; «копия кэша не та» → 3 красных; оба
  red-team теста гонок были красными до починки.
- `python -X utf8 tools/lint_gate.py --check` → долг не вырос (mypy 0).
- Гейт `python -X utf8 tools/suite_baseline.py --check --fast`: см. ниже.

## Гейт и окружение облака
`python -X utf8 tools/suite_baseline.py --check --fast` на итоговом коде →
**rc=0, «[OK] новых красных нет»**, усыхания нет (база — 32 известных красных).
Позеленел 1 тест вне потока — `tests/test_canvas_pipeline_golden.py::test_t10_corpus_chain[c78e1f02]`
(корпусный, зависит от окружения); базу не переснимал — по Д6 это отдельный
коммит на машине владельца. Правка лога в `rollback.py` и `docs/API.md` легли после
старта гейта — их файлы прогнаны отдельно (`test_rollback_endpoint`,
`test_api_offload`, `test_download_etag`: 82 passed).

Окружение облака: Python 3.11 venv (системный 3.13 не держит `numpy<2`),
torch — с PyPI (индекс download.pytorch.org закрыт прокси), Qt-библиотеки apt.
**libavoid** собран штатным `vendor/adaptagrams/build/build_linux.sh` в
`vendor/adaptagrams/linux/` (в .gitignore): без него гейт давал 4 «новых
красных» (`test_collection_clean::test_suite_does_not_shrink`,
`test_layout_smoke::test_invariants_not_worse_than_base`, два
`test_smooth_redteam::test_button_keeps_nodes_on_the_sheet`) и «усыхание» на
42 теста (`test_avoid_router`, `test_edit_avoid`, `ui/test_drag_avoid` → skip) —
это окружение, не код: с биндингом все 61 зелёные.

## Риск
- П40: низкий — побайтность заперта эталоном (прежний код дословно в тесте) и
  инвариантом окна; редкие ветки идут прежним путём.
- П41: замки листа — новое поведение под нагрузкой: вторая правка того же листа
  теперь ЖДЁТ первую (раньше шла вперемешку). FOR UPDATE держится до коммита
  (после расчёта маски — секунды; до П40 — десятки). `os.replace` на Windows
  падает при открытом `image.png` — api в Linux-контейнере, на Windows-dev — риск.
- П50: первая отдача файла после изменения читает его дважды (хэш + отправка);
  для A0 это доли секунды из page cache против секунд сети. Кэш клиента — копия
  оригинала на диске на каждый открытый лист до закрытия клиента.
- П54: перезагрузка теперь снимает бэкап рамки и маркер очистки прежнего листа —
  после неё рамку нового листа надо чистить заново (это и есть правильное
  поведение; раньше этап молча считался пройденным).

## Как откатить
Пофайлово, все изменения в `app/`, `ui/services/api_client.py`, `worker/tasks/segmentation.py`:
- П50: `git revert` коммита «ETag по содержимому…» (`490cdeb`) — сервер снова без
  304, клиент без кэша; совместимо в любую сторону (клиент без кэша просто не
  шлёт `If-None-Match`, старый сервер его игнорирует и отвечает 200).
- П54: `git revert d433b59` (вместе с ним уходит и замок reupload).
- П41-замки: `git revert 291907f` (+ `app/services/sheet_locks.py`).
- П40/П41-to_thread: WIP-коммит `8c53dcb` (revert вернёт полнокадровую маску и
  синхронный код). Новых файлов этапов (артефактов на диске) поток не заводит —
  таблица `_ARTIFACT_FILES` не менялась.

## Что осталось
- Замер на реальном A0 (в облаке листов и весов нет): время `update_nodes`
  до/после, время 304 против полной отдачи — в MEASUREMENTS.
- Перезагрузка оригинала со статуса далеко за рамкой оставляет артефакты
  последующих этапов (было и до пункта; статус сбрасывается в `uploaded`) —
  кандидат в отдельный пункт: снимать их через `purge_artifacts` +
  `unlink_artifact_files`.
- `unlink_artifact_files` в откате остаётся синхронным в `async def` (в пункт не
  входил; перенос в поток открывает окно «коммит → чужой запрос → наш unlink
  сносит свежий файл» — нужен тот же замок листа).
- `/frame/save` пишет `image.png` на месте (`save_file`): параллельное скачивание
  может получить смесь байтов (было и до пункта; ETag такой ответ не помечает).

---

<!-- road/sw-det @ 6c16300 -->

# SWARM_REPORT — поток det (детекция), второй заход 06.12

Ветка работы: `road/sw-det` → запушено в `claude/amazing-newton-ojxiar` (ветка
сессии; `road/sw-det` не тронута). Пункты плана работ: 1, 3, 4 (п. 2 был готов:
5d1c486, db530ae).

## Что сделано

| П. | Что | Где |
|----|-----|-----|
| WIP | Непроверенный WIP 3f6433d **доведён, не откачен**. Найдены и починены дефекты WIP: у слитого сырья не было `bbox`; сырьё делило списки `bbox` с боевой веткой (мелкая копия); воркер флаг не читал и ничего не писал; ссылка «gate1 §61.1: 41/41» в докстринге — на чужой раздел MEASUREMENTS (заменена разбором `nms.py`). Файлы `detector.py`/`test_class_names_reindex.py` из описания WIP в коммите не менялись. | `modules/yolo_detector/ensemble.py` |
| 1 | Сырьё детекции → `detection/yolo_raw.json`: голоса трёх голов при пороге 0.05 (в нумерации модели), слитый прогон при 0.05 (в нумерации выхода), уверенность каждой детекции, sha256 файла весов каждой головы, финальный выход строка в строку с `yolo_predicted.txt` + уверенность, `yolo_predicted_sha256` (по байтам файла) для сверки пары. bbox — `[x1, y1, x2, y2]` в пикселях (`bbox_format: xyxy_px`). Включается ключом проекта `raw_confidence: 0.05`; нет ключа — путь прежний, файла нет. | `modules/yolo_detector/raw.py` (новый), `ensemble.py`, `worker/tasks/detection.py`, `app/services/project_loader.py` |
| 1 | `yolo_predicted.txt` и разметка CVAT — побайтно прежние: головы гоняются ОДИН раз при 0.05, боевой выход головы восстанавливается фильтром `> порога головы` (ultralytics режет `> conf_thres`, SAHI поверх не фильтрует, NMS обоих жадный по уверенности → слабый бокс не гасит сильный). Новой строки `Artifact` нет, `detection_count`/статус/результат задачи те же. | `ensemble.py` |
| 4 | Флаг `filter_after_merge` (по умолчанию `false`): головы при сыром пороге, все голоса в WBF, порог 0.5 — по слитым боксам. Одно слияние: боевой выход = слитое сырьё с порогом. Выкл — прежний путь побайтно. | `ensemble.py`, `project_loader.py` |
| 3 | «Плотный лист»: в метрики этапа (только при включённом сырье) — `low_conf_count` (детекций слитого сырья с уверенностью `[raw_confidence, confidence)`), `low_conf_band`, `dense_sheet` (`>= dense_sheet_threshold`; порог не задан → `null`). Те же поля — в `yolo_raw.json["dense"]`. | `raw.py`, `detection.py` |
| — | Таблица отката: `yolo_raw.json` уходит вместе с `yolo_predicted.txt` (`_ARTIFACT_FILES[YOLO_PREDICTED]`). Флаги выкл после прогона с флагом — устаревший `yolo_raw.json` снимается (иначе рядом с новым выходом лежало бы чужое поколение). | `app/api/rollback.py`, `detection.py` |
| — | `except Exception: pass` в баннере воркера → предупреждение с путём листа (правило «Ревью»). Флаг проекта — строгий YAML-bool (`"false"` строкой — ошибка загрузки, а не молчаливое «вкл»). | `detection.py`, `project_loader.py` |
| — | Документация: `CONFIG_REFERENCE` (3 ключа), `WORKER_TASKS`, `CVAT`; закомментированные ключи в `thermohydraulics.yaml` (поведение конфига не меняется). | `docs/`, `configs/` |

## Как проверено

- `tests/test_detection_raw.py` — 32 теста, головы — фейк с таблицей голосов и порогом `>` как у ultralytics; воркер гоняется целиком (`task_detect_yolo.apply`) с фейковыми БД/CVAT/весами.
  - **Флаг выкл = старое:** эталон `yolo_predicted.txt` и `obj_train_data/image.txt` CVAT снят на коде ДО пункта (worktree `db530ae`, без WIP) тем же стендом и вписан литералом; тот же тест зелёный и на `db530ae`, и на новой ветке. Метрики — ровно `{detection_count, model}`, `yolo_raw.json` нет, головы при 0.5.
  - **Сырьё вкл:** `yolo_predicted.txt`, zip CVAT (по содержимому файлов), результат задачи, строки артефактов — равны выкл-прогону; для `wbf`/`nms`/`soft_nms` и адаптивного WBF.
  - **Red-team (сначала красные на WIP — 15 падений, затем починка):** пустые предсказания; неизвестный класс (`class_77`); голос ровно 0.50 (отсекается в обоих путях); ось bbox на НЕквадратном листе 400×200 (бокс у правого края с x > H — при [y, x] вылетел бы за лист); изоляция сырья от мутаций боевой ветки; устаревший `yolo_raw.json` после выключения; `raw_confidence` вне (0, 1) → `ConfigError`; `"false"` строкой; читатели `detection/` не ходят по маске каталога; таблица отката.
- Соседние наборы: `test_rollback_stage_files`, `observability/test_detection_errors`, `test_class_names_reindex`, `tests/test_worker`, `test_detection_v2_migration`, cvat/rollback — 224 passed.
- `tools/lint_gate.py --check` — OK (долг не вырос, mypy 0).
- `tools/suite_baseline.py --check --fast` — см. ниже.

### Гейт `suite_baseline --check --fast`

`exit 1` — и **ровно тот же** вердикт на исходной ветке до моих правок (прогон на 3f6433d в этом же облаке; блоки «усох»/«новые красные»/«позеленело» сравнены `diff` — совпадают построчно). Счёт: до правок `failed 26 · passed 5410 · skipped 15 · errors 9`, после — `failed 26 · passed 5442 · skipped 15 · errors 9` (+32 — новые тесты пункта, все зелёные). Новых красных от этого потока нет; причина расхождений с базой — окружение облака (раздел ниже). База не переснималась: она снята на win32, переснимать её из Linux-облака нельзя.

## Окружение облака (что не так, как у Максима)

- `download.pytorch.org` закрыт сетью облака → torch поставлен из PyPI (`2.15.0+cu132`, CPU-ветка работает). `ensemble-boxes` нет в `requirements/*.txt` (ставится в `Dockerfile.worker` отдельным слоем) — поставлен руками. `matplotlib` из `worker.txt` с numpy<2 на Python 3.13 не собирается (нет доступа к savannah.gnu.org) — поставлена колёсная версия. numpy возвращён на 1.26.4.
- Qt: `libegl1` и др. доставлены `apt-get` (без них 84 UI-файла не собирались).
- Расхождения с базой (база снята на win32 · CPython 3.11) — **те же на исходной ветке до моих правок** (прогон на 3f6433d): `vendor/adaptagrams` содержит только Windows-сборку libavoid → `test_avoid_router`, `test_edit_avoid`, `ui/test_drag_avoid` пропускаются (усыхание 42), отсюда красные `test_collection_clean::test_suite_does_not_shrink`, `test_layout_smoke::test_invariants_not_worse_than_base`, `ui/test_smooth_redteam::test_button_keeps_nodes_on_the_sheet[слева/справа]`; позеленел `test_canvas_pipeline_golden::test_t10_corpus_chain[c78e1f02]`. К детекции отношения не имеют.

## Риск

- **Главный (п. 1, не проверяемо в облаке без весов):** равенство «прогон при 0.05 + фильтр `> 0.5`» и «прогон при 0.5» держится на жадности NMS. Две оговорки ultralytics: `max_det=300` на тайл (оставляет старшие — безопасно, пока на тайле ≤300 боксов выше 0.5) и **`time_limit` NMS** (2 с + …): при тысячах кандидатов на CPU NMS может оборваться, и выход станет другим. Поэтому сырьё в проекте **не включено** — ключи в YAML закомментированы.
- Время: при сыром пороге больше кандидатов в SAHI/NMS и второе слияние WBF (на сырьё) — этап дольше; на реальном листе не мерено. Лимит задачи 89 мин.
- П. 4 при включении меняет выход намеренно (слабые голоса тянут координаты и уверенность WBF: в тесте 0.607 → 0.740); порог и смысл калибровать на размеченных листах.
- П. 3: порог `dense_sheet_threshold` не выбран (данных нет) — флаг `null`, пока не задан.

## Как откатить

- Выключить без отката кода: убрать из YAML проекта `raw_confidence` / `filter_after_merge` / `dense_sheet_threshold` (по умолчанию их нет) — прежнее поведение побайтно; устаревший `yolo_raw.json` снимется следующим прогоном детекции.
- Код: `git revert` коммитов этого потока (`git log --oneline db530ae..`): WIP 3f6433d, 902322b (код), docs-коммит, коммит отчёта. Миграций БД нет, новых типов артефактов нет.

## Как включить на реальном листе (Максиму)

1. На одном листе прогнать детекцию без флагов, сохранить `detection/yolo_predicted.txt`.
2. Добавить в модель `raw_confidence: 0.05`, откатить лист к рамке, прогнать снова.
3. `cmp` двух `yolo_predicted.txt` — побайтно равны (иначе — сработал `time_limit`/`max_det`, см. Риск; в лог ultralytics пишет «NMS time limit exceeded»). Сверить `yolo_raw.json["yolo_predicted_sha256"]` с файлом и время этапа.

## Что осталось

- Сверка п. 1 на реальных весах (шаги выше) и замер времени этапа с сырьём.
- Калибровка `dense_sheet_threshold` (п. 3) и решения по п. 4 на размеченных листах (сравнение с `yolo_validated.txt`: `tools/pair_bench.py`).
- Потребители сырья (следующие этапы) — пока только писатель; формат `schema: 1` описан в `modules/yolo_detector/raw.py` и `docs/CONFIG_REFERENCE.md`.

---

<!-- road/sw-p11 @ 65d77ad -->

# SWARM_REPORT — road/sw-p11 (п. 11: NMS перекрёстков по радиусу 15 px)

**Сделано.** Взят WIP прошлого агента (d40b96b): `modules/junction_segmentation/nms.py` (жадный NMS по радиусу, по уверенности, отдельно для перекрёстков и мостов), `apply_radius_nms` в `inference.py`, проброс `jcfg.nms_radius` в `worker/tasks/junction.py`, ключ `junction_seg.nms_radius` в `app/services/project_loader.py` (существующий загрузчик, по умолчанию 0 = ВЫКЛ). Боевой YAML не трогал — флаг не включён.
- Починил синтаксис теста прошлого агента (неэкранированные `\n` в литерале — файл не собирался).
- Добавил тесты: выкл = points.json побайтно (синтетика, т.к. лист R в облаке недоступен), граница по осям x/y (15 включительно сливается, 16 — нет), red-team.
- Red-team: `nms_radius: .nan` гасил все точки кроме первой; `nms_radius: "15"` падал TypeError. Красный коммит → починка `normalize_radius` (NaN/inf/мусор → выкл с warning, строка → float).

**Проверено.** `python -X utf8 -m pytest tests/test_junction_nms.py -q` → 9 passed, 3 skipped (skip: нет torch — `inference.apply_radius_nms` и лист R). Ветка воркера проверена только синтаксически. `suite_baseline --check --fast` запущен: «СУДИТЬ НЕЧЕМ — сбор pytest сломан (exit 2)» — в облаке не стоят torch/PySide6 и прочие зависимости, база не сверена.

**Риск.** Низкий: при выключенном флаге код возвращает исходные списки (тот же объект), ключ `nms_radius` в points.json не пишется. Не проверено с torch — тесты на `apply_radius_nms` пропущены.

**Откат.** `git revert` трёх коммитов p11 (d40b96b и два следующих) или просто не задавать `nms_radius`. Новый файл `modules/junction_segmentation/nms.py` в таблицу отката этапов не внесён — это код, а не файл этапа на диске (решение моё).

**Осталось.** ~~Прогнать тесты с torch CPU; `suite_baseline --check --fast`~~ (сделано во втором заходе, ниже); перемер на новой модели и включение `nms_radius: 15` в проектном YAML (по решению владельца).

## Второй заход (облако, 06.12, полное окружение)
Окружение: CPython 3.11 venv, torch 2.6.0 (PyPI, исполнение на CPU), `worker.txt -c worker.lock.txt`
+ api/ui/dev с `-c constraints-ci.txt` (PySide6 6.11.2, numpy 1.26.4), `QT_QPA_PLATFORM=offscreen`;
из venv удалён чужой `site-packages/tests` (ultralytics/pybboxes перекрывали `tests/` проекта); libavoid для
Linux собран штатным `vendor/adaptagrams/build/build_linux.sh` в `vendor/adaptagrams/linux/` (в .gitignore).

### Тесты, пропускавшиеся без torch
- `test_per_head`, `test_off_points_json_byte_identical_synthetic` (`inference.apply_radius_nms`) — теперь
  идут и зелёные. Пропуск остался один: `test_points_json_byte_identical_when_off` — лист R только у Максима.

### Пробой и починка
- **`nms_radius: true` / `yes` в YAML** (булево вместо числа): `float(True) == 1.0` — NMS тихо включался
  радиусом 1 px. Красный тест — коммит «red-team NMS … (красный)»; починка в `normalize_radius`: булево →
  выкл с предупреждением (как NaN/мусор). Строки `"true"`, списки, словари уже давали выкл.
- Чистка: воркер считал `normalize_radius` дважды (двойное предупреждение на мусоре) — один раз.

### Red-team и e2e (добавлено в `tests/test_junction_nms.py`)
- Булево/контейнеры/отрицательные/пустые строки радиуса → выкл.
- `run_inference` с НАСТОЯЩИМ torch (CPU), модель-заглушка (логиты из каналов маски/скелета), лист 176x176,
  тайлы 64/16 (пики в разных тайлах и на шве): выкл (0/None/NaN/"0"/True) — точки и ключи результата те же;
  R=15 — пара в 10 px слилась в сильную, пара в 16 px по y жива, мост в той же точке, что слабый перекрёсток,
  НЕ гасится (головы независимы), тепловые карты побайтно те же, порядок по убыванию уверенности.
- Уровень воркера: `task_detect_junctions.run` синхронно (БД/загрузчик/веса/модель — заглушки, `run_inference` —
  заглушка через настоящий `apply_radius_nms`): при выкл (0, None, NaN, True, «мусор») `points.json` побайтно
  = формату 06e1e74 (тот же порядок ключей, без `nms_radius`); при `"15"` — ключ `nms_radius: 15.0`, точки
  подавлены, `junction_count` = 2. Мутация «ключ пишется всегда» → 5 красных.

### Прогоны
- `tests/test_junction_nms.py` — 24 passed, 1 skipped; все тесты, импортирующие изменённые модули
  (`observability/test_junction_errors.py`, `test_progress_model.py`, гейты статусов/диспетчеризации,
  `test_worker/test_imports.py`) — 464 passed, 1 skipped.
- `python -X utf8 tools/suite_baseline.py --check --fast` → **exit 0, «новых красных нет»** (собрано 5511;
  «позеленел» только `test_t10_corpus_chain[c78e1f02]` — нет корпуса вне git). Гейт базы 06e1e74 в том же
  окружении — тоже exit 0.

### Осталось
- Перемер на новой модели и включение `nms_radius: 15` в проектном YAML — по решению владельца.
- Золотой тест на листе R (`test_points_json_byte_identical_when_off`) — локально.

---

<!-- road/sw-ocr @ 4b382e4 -->

# SWARM_REPORT — road/sw-ocr

Два захода. Первый (9 минут) — ревью П45 и одна починка ключа кэша. Второй (без срока) —
п. 20, red-team всего диффа ветки (П45 + п. 20) и гейт.

## Что сделано

### П45 — модели OCR в памяти процесса (первый заход, проверен)
- Кэш на процесс в `modules/ocr/pipeline_clean.py`: `get_yolo_text_model`, `get_surya_recognizer`.
  Ключ YOLO-text: путь + mtime_ns + размер + ctime_ns + inode. sha256 загруженного файла
  уходит в метрики стадии (`loaded_model_info`). Работают оба пути: авто и ручной.
- Выключатель отката: `OCR_MODEL_CACHE=0`.
- Пропуск непересекающихся пар в `dedup` и `merge_overlap` уже был в 19c299f. Выход
  совпадает со старым, это проверено рандомизированными тестами.

### П. 20 — лечение OCR кодом в боевом пути (85c2fe9, d2b46c1)
Всё под флагом проекта `ocr.code_fixes` (загрузчик `app/services/project_loader.py`),
**по умолчанию выкл**. Логика вынесена в новый модуль `modules/ocr/ocr_fixes.py`. При
выключенном флаге `pipeline_clean` его даже не импортирует.
1. **Двойники до `junk_reason`** — `normalize_homoglyphs`. Греческие, латинские и
   кириллические двойники в слове (слово — до пробела) приводятся к алфавиту, который в нём
   преобладает. Перевес считается сначала по недвусмысленным буквам (L, N, Д, П…), при
   равенстве — по всем латинским против всех кириллических. Слово из одних греческих букв
   уходит в латиницу: KKS — боевой профиль, а кириллический профиль сам переводит лат.→кир.
   в своих поправках. Цифры (0/О, 3/З) и знак диаметра Φ не трогаются. Пример: «ΡΤΚ-101»
   раньше уходил в мусор как `foreign_script`, теперь выходит как «PTK-101». Нормализованный
   текст идёт и в выход.
2. **`max_tokens=64`** передаётся в `RecognitionPredictor.__call__` у Surya. Сигнатуру
   сверил по исходнику surya-ocr 0.17.1: параметр есть, по умолчанию 224 для
   `ocr_with_boxes`. При упоре в потолок Surya обрывает строку, а не выкидывает её.
   Когда `max_tokens=None`, аргумент в Surya не передаётся вовсе.
3. **Второй проход по повёрнутому листу** — `rotated_pass_boxes`. Лист поворачивается на
   90° по часовой (`cv2.ROTATE_90_CLOCKWISE`), и тот же объект YOLO-text из кэша П45
   проходит его тайлами. `merge_overlap` работает в повёрнутых координатах, затем рамки
   возвращаются в координаты листа. Отсев: рамка остаётся, только если она вертикальна в
   листе (h > 1.4·w — тот же порог, по которому `recognize_boxes` поворачивает кроп
   вправо) и не перекрыта на ≥30 % ни рамкой первого прохода, ни уже взятой.
- Ручной путь (`task_recognize_boxes`) тоже читает флаг проекта листа: в нём работают
  двойники и max_tokens. Второго прохода там нет — детекции в ручном пути нет вовсе. Флаг
  читает воркер, а не API: смешанный деплой (новый API со старым воркером) не получит
  незнакомый аргумент задачи.
- При включённом флаге в `stats` добавляется ключ `code_fixes`
  (`rotated_pass{raw,kept,not_vertical,covered}`, `homoglyph_fixed`, `max_tokens`).
  `boxes_merged` при этом включает рамки второго прохода. При выключенном флаге ключей и
  порядка `stats` не меняю.
- Флаг принимает только `true`/`false` без кавычек. `"false"` в кавычках, `0`, `1` дают
  `ValueError` при загрузке проекта. Строка в `docs/CONFIG_REFERENCE.md` §3.8.

## Как проверено
- Тесты пункта:
  `python -X utf8 -m pytest tests/test_ocr_code_fixes.py tests/test_ocr_redteam_p20.py tests/test_ocr_model_cache.py tests/observability/test_ocr_errors.py tests/test_worker/test_ocr_ready_after_merge.py tests/test_docs_match_code.py -q`
  → 264 passed, 2 skipped.
- **Флаг выкл = побайтно старое.** Эталоны `GOLDEN_OFF` (авто, `json.dumps` целиком) и
  `GOLDEN_MANUAL_OFF` (ручной путь) **сняты прогоном кода 26f9fb3**, то есть до п. 20, на
  тех же заглушках, а не написаны вручную. Первая ручная догадка эталона, кстати, была
  неверной. Тесты дополнительно проверяют: прежний набор kwargs у `recognize_boxes`; один
  проход детектора; `ocr_fixes` не импортирован; модуль `ocr_fixes`, сломанный нарочно, не
  задевает выход; порядок ключей `stats`; настоящий `recognize_surya.recognize_boxes` с
  `max_tokens=None` зовёт Surya прежними kwargs.
- Геометрия поворота проверена на настоящих пикселях: прямоугольник на листе →
  `cv2.rotate` → `unrotate_box` → та же рамка.
- Моделей и листов в облаке нет. YOLO, Surya и детектор заменены заглушками (канон
  `docs/TESTING.md §6`). **Качество на реальном листе не мерилось**: сколько вертикальных
  подписей добавит второй проход, сколько мусора он принесёт, не режет ли 64 токена
  длинные строки — всё это мерить на листе R до включения флага.

## Red-team (всего диффа ветки: П45 + п. 20)
| Атака | Результат |
|---|---|
| Подмена весов поверх (`cp -p`: тот же размер, прежний mtime) | первый заход: **красный** → ключ дополнен ctime+inode (26f9fb3) |
| Подмена весов посреди листа, между первым и вторым проходом | зелёный: оба прохода идут одной моделью, sha в метриках — её; следующий лист перечитывает (`test_rt_weights_swapped_between_passes`) |
| Два процесса держат модель; веса меняют через `os.replace`, затем на месте с возвратом mtime | зелёный: каждый процесс на следующем вызове перечитывает, sha в метриках = реально загруженный (`test_rt_two_processes_see_replaced_weights`, настоящие подпроцессы) |
| Ручной и авто-путь на одной рамке | зелёный, при флаге выкл и вкл текст совпадает |
| Флаг выкл ≠ старое: truthy-значение флага (заглушка конфига, строка `"false"` мимо загрузчика) | **КРАСНЫЙ** (2717337): `bool(pc.ocr.code_fixes)` включал лечение. Починка (d2b46c1): `is True` |
| Флаг выкл ≠ старое: `code_fixes: "false"` в YAML | закрыто до red-team: загрузчик сразу требует настоящий bool. Найдено при написании, не атакой — честно |
| Нормализация не сходится: слово без перевеса с греческим двойником («ΝBХаPЕa», «TКΟ») | **КРАСНЫЙ** (2717337): первый вызов давал N/O латиницей, перевес сдвигался, второй вызов переводил кириллицу. Повторное распознавание дало бы другой текст. Починка (d2b46c1): нормализация до неподвижной точки, рандом-тест на 20 000 строк |
| Пустой лист: авто и ручной путь, флаг выкл/вкл; настоящий `predict_tiled` + `cv2.rotate` на белом листе 2000×3000, 20×20, 1×1 | зелёный |
| Затирание засечки времени в своей же правке (`t2` в цикле постфильтра) | пойман тестом флага вкл до первого коммита и исправлен |

## Риск
- **Флаг выкл.** Риск в ручном пути: `task_recognize_boxes` теперь ходит в БД за
  `project_code`, чтобы узнать флаг. Если строки листа нет (удалили между проверкой в API
  и задачей), выйдет честная `ArtifactMissingError`, а раньше вернулся бы текст. API
  проверяет лист перед отправкой, так что окно узкое. Выход при выключенном флаге
  побайтно прежний.
- Флаг с опечаткой (`"false"` в кавычках) роняет загрузку проекта. `ProjectLoader.load_all`
  такие проекты пропускает с предупреждением, то есть проект пропадёт из списка. Это
  нарочно: молча включённое лечение хуже.
- Флаг вкл, качество не замерено:
  - второй проход — ещё один полный прогон YOLO по листу (время детекции ×2) и копия
    листа в памяти (A0 ≈ 200 МБ);
  - текст, который читается сверху вниз, после поворота по часовой станет вверх ногами и,
    скорее всего, уйдёт в мусор, а не в выход;
  - `max_tokens=64` может обрезать длинный кусок. Куски ≤350 px, но токены
    `ocr_with_boxes` на символ не мерились;
  - нормализация двойников может перевести в другой алфавит намеренно смешанную строку.
    Цифры не трогаются.
- П45: `ProjectLoader` кэширует конфиг на процесс, поэтому смена флага в YAML действует
  после рестарта `worker_ocr`. Авто- и ручной путь крутятся в одном воркере (очередь
  `ocr`), так что между собой не разойдутся.

## Как откатить
- П. 20 без деплоя: `ocr.code_fixes: false` или убрать ключ, затем рестарт `worker_ocr`.
- П. 20 целиком: `git revert d2b46c1 2717337 85c2fe9` (+ строка документации в коммите
  отчёта).
- П45 без деплоя: `OCR_MODEL_CACHE=0`. Целиком: `git revert 26f9fb3 19c299f`.

## Гейт
- Тесты пункта (7 файлов, команда выше): **264 passed, 2 skipped**.
- `python -X utf8 tools/suite_baseline.py --check --fast` → **rc=1**. Собрано 5681:
  failed 26, passed 5633, skipped 15, errors 9. База — win32 · CPython 3.11.9; облако —
  Linux · CPython 3.13.
  - Усыхание: `test_avoid_router.py` 15→0, `test_edit_avoid.py` 15→0, `ui/test_drag_avoid.py`
    12→0. Это пропуск «vendored-биндинг libavoid недоступен»: в `vendor/adaptagrams` есть
    только `win/_adaptagrams.pyd`, Linux-сборки нет.
  - Новые красные (4): `test_collection_clean::test_suite_does_not_shrink` (следствие того же
    усыхания), `test_layout_smoke::test_invariants_not_worse_than_base` («сломана прямая»,
    16 ≠ 0 — раскладка без libavoid), `ui/test_smooth_redteam::test_button_keeps_nodes_on_the_sheet`
    [слева] и [справа].
  - **Это окружение, а не дифф. Доказательство:** в git worktree на коммите **26f9fb3**, то
    есть до п. 20, на той же машине эти 3 теста красные так же, а 3 файла libavoid так же
    пропущены. Дифф п. 20 не трогает раскладку, UI и libavoid: правки только в
    `modules/ocr/*`, `worker/tasks/ocr.py`, `app/services/project_loader.py`, тестах OCR и
    документации.
  - Позеленел 1 (`test_canvas_pipeline_golden::test_t10_corpus_chain[c78e1f02]`) — тоже
    окружение. Базу из облака не переснимаю: она снята на win32.
- Окружение пришлось чинить по ходу:
  - `download.pytorch.org` закрыт прокси, поэтому torch 2.15 взят с PyPI;
  - `requirements/worker.txt` и `worker.lock.txt` на Python 3.13 не ставятся целиком: нет
    колёс `numpy<2`, не собираются PyGObject/dbus-python и другие. Пакеты worker.txt
    поставлены по одному, numpy вышел 2.5;
  - для PySide6 доставлены системные `libegl1`, `libgl1` и др. Без них сбор падал с 84
    ошибками `libEGL.so.1`, и гейт отвечал «судить нечем».

## Что осталось
- Замер п. 20 на листе R с настоящими весами: md5 `ocr_result.json` при выключенном флаге
  (ожидается совпадение) и диф при включённом (+вертикальные, −foreign_script, время).
  Решение о включении флага в `thermohydraulics.yaml` — за Максимом.
- Surya в кэше ключуется без sha файлов: подмена весов в кэше HF внутри одного процесса не
  заметится (из первого захода, не менялось).

---

<!-- road/sw-gen @ 54459e3 -->

# SWARM_REPORT — поток `road/sw-gen` (поколение листа + миграция 0014)

База: `06e1e74` (= `road/waist-seat`). Облачная сессия 06.12, у агента было около 10 минут до срока.

## Что сделано
- Проверен WIP прошлого агента (`807f007`). Все требования задачи в нём уже были:
  - `alembic/versions/0014_sheet_meta_generation.py`: в таблицу `diagrams` добавлены 8 колонок, все допускают NULL: `station`, `station_profile_version`,
    `verified_detection/graph/binding`, `sheet_type`, `designation_type` (строкой), `generation`. Перечисления не трогаются, `ALTER TYPE` нет.
  - `app/services/sheet_generation.py`: `bump_generation` вызывается в той же транзакции, что откат (`app/api/rollback.py`),
    переоткрытие CVAT (`app/api/cvat.py`) и сохранение рамки (`app/api/frame.py`).
  - `worker/utils/generation_guard.py` + `worker/celery_app.py` (`task_cls`): задача, у которой заголовок несёт старое поколение,
    снимается до старта через `Ignore` с WARNING `stale_generation`. Commit задачи, начатой в старом поколении, отклоняется
    (`StaleGenerationError` + WARNING с uid и обоими номерами), молча ничего не теряется. Повтор задачи и следующий этап
    наследуют номер через заголовок `pid_generation`.
- Добавлено мной: `tools/deploy_check.sh` теперь ждёт ревизию `0014_sheet_meta_generation`.

## Как проверено
- `python -X utf8 -m pytest tests/test_sheet_generation.py -q`: **14 passed**. Покрыто: миграция вверх/вниз (SQLite),
  цепочка ревизий без enum, модель совпадает с миграцией, лист без станции открывается, запрос проверенных листов станции,
  поколение растёт при откате, переоткрытии CVAT и сохранении рамки, поздняя запись после отката отброшена, запись того же
  поколения проходит, вне задачи сторож молчит, устаревшая задача из очереди снята до старта, дочерняя задача наследует
  номер, все задачи воркера под сторожем.
- Соседние области (`-k "rollback or cvat or frame or celery or task"`, без `tests/ui`): **518 passed**, 12 skipped.
  5 ошибок сбора — в окружении нет torch и других тяжёлых зависимостей, к диффу не относятся.
- `tools/suite_baseline.py --check --fast` **не отработал**: выдал «сбор pytest сломан (exit 2)» из-за тех же отсутствующих
  зависимостей (torch, PySide6), ставить их до срока было некогда. Полный прогон базы нужно сделать локально.
- То, что тесты 0014 были красными до правки, отдельно не проверялось: код уже был в WIP-коммите.

## Red-team (по рассуждению, тестами покрыто частично)
- **Повторная доставка задачи** после отката: заголовок несёт старый номер → `Ignore` до старта. Покрыто тестами `test_stale_queued_task_skipped_before_start`
  и `test_child_task_inherits_generation`.
- **Откат посреди задачи**: commit задачи отклоняется (`test_late_writer_after_rollback`).
- **NULL у старых листов**: NULL == NULL — то же поколение, поведение не меняется (`test_same_generation_commits_as_before`, `test_no_task_no_guard`).
  Первое увеличение даёт NULL → 1.
- **ПРОБОЙ, не закрыт:** задача, поставленная из API **до** отката, но стартовавшая **после** него, заголовка не несёт. Она берёт текущий номер
  листа при старте и считается новой. Починка: ставить `generation_header(...)` при `send_task` в API (`app/services/layout_dispatch.py`
  и другие места, где ставятся задачи). Красный тест на это не написан, не успел.
- **Две задачи одновременно в одном поколении**: сторож их не разводит. Это Ф9, замок на лист, **не сделано**.
- Файлы на диске: поздняя задача может записать файл, хотя её строки отброшены. Нужен временный файл + `os.replace` при совпадении номера
  (это шаг 2 в docstring сторожа), **не сделано**.

## Риск
- Сторож вешает `before_commit` на **все** сессии процесса воркера. Пока ни один лист не откатывали (generation NULL), поведение прежнее.
  После отката к каждому commit задачи по листу добавляется один SELECT (или SELECT FOR UPDATE, если сессия сама пишет строку листа).
- Если на проде под задачей окажется необычная сессия, она может получить `StaleGenerationError`. Так и задумано, но из-за этого
  задача падает, а не уходит в retry. Проверить логи по событию `event=stale_generation`.

## Как откатить
- Код: `git revert` коммитов этой ветки после `06e1e74`.
- БД: `alembic downgrade 0013_add_prtx` снимает все 8 колонок. Старый код новые колонки не читает, поэтому откат релиза
  без downgrade тоже безопасен.

## Что осталось
1. Заголовок поколения при постановке задачи из API (пробой выше) + красный тест.
2. Ф9 — замок на лист (advisory lock по uid в задаче/запросе) с тестом на гонку.
3. Атомарная запись файлов задачи при совпадении поколения.
4. Полный `tools/suite_baseline.py --check --fast` в окружении с torch и PySide6.

---

<!-- road/sw-vc4 @ 8f4d485 -->

# SWARM_REPORT — road/sw-vc4 (vc4 F1, п. 32 плана работ)

Сессия облака стартовала в 00:41 МСК при сроке 00:50 — на задачу было ~9 минут. Сделано только то, что успевалось.

## Что сделано (один коммит «WIP:», поверх 06e1e74)
- История ветки переписана: `reset --soft 06e1e74`, сырой aa6e1be заменён одним WIP-коммитом.
- `layout/__init__.py`: пустой `FOLD` = «не задан»; удалены неиспользуемые `_FOLD_OK_*`;
  `defects_before` считается по `orig` (вход), а не по выходу свёртки; ссылки на `scratchpad/fold/SPEC.md`
  → `docs/AUTO_LAYOUT.md`, «Свёртка vc4». Крючок `try/_FOLD_ERRORS` → штатный путь + `fold_failed` был в патче.
- `params.fold = ""` — свёртка ВЫКЛЮЧЕНА; `LAYOUT_CODE_VERSION` возвращён к "5" (патч поднимал до "6").
- `spread.py` — защита от висячего ребра (из патча). Модули `fold_vlsi_*` — как в патче.
- `docs/AUTO_LAYOUT.md` — раздел «Свёртка vc4».

## Как проверено
- `ast.parse` всех модулей `layout/`.
- Тесты раскладки (determinism, smoke, spread_axis_tie, spread_conn_in_valve, valve_turn): 82 зелёных, 1 красный —
  `test_layout_smoke::test_invariants_not_worse_than_base` (straight_broken 16). На чистой 06e1e74 в том же
  окружении — тот же красный, 82/1: дело в окружении (numpy 2.x вместо 1.26.4 из lock), не в правке.
  `test_layout_gate.py` не собирается без PySide6.
- Побайтная сверка выхода `layout()` (FOLD не задан) на 4 json-фикстурах из `tests/`: sha256 совпадает с 06e1e74.
- `suite_baseline.py --check --fast` не гонялся. Коммит всё равно «WIP:» — блок F1 не доделан.

## Риск
- При `fold=""` и без `FOLD` путь идёт в `_layout_standard` — по коду должен совпадать с 06e1e74, но побайтно не проверено.
- `_FOLD_ERRORS` включает `ImportError`, `MemoryError` — спорно (MemoryError лучше бы не глотать); оставлено как в патче.
- Если в окружении воркера уже стоит `FOLD=vlsi_compact` — свёртка включится без проверки.

## Как откатить
- `FOLD=none` у воркера, либо `git revert` WIP-коммита (база 06e1e74 не тронута).

## Что осталось (весь блок F1 по сути)
1. Прогнать тесты раскладки на коммите с выключенным флагом, разбить на 3 коммита (крючок / модули / включение).
2. Докстринг `FINISH` в `fold_vlsi_compact.py`; не проверен.
3. Включение: `params.fold="vlsi_compact"`, метрики воркера `fold`, `fold_failed`, `t_fold` (сейчас пишутся
   только `fold`, `fold_failed`) + строка лога с uid; `docker-compose.yml` `FOLD=${FOLD:-}` — НЕ сделано;
   `test_valve_turn` закрепить на `fold=""`; смоук против `orig`, поле ≥ 12.
4. `tests/test_layout_fold.py` — не написан; починка `layout_bench` (EXPECT) и
   `test_valve_turn::test_bench_check_flags_nonaxial_and_names_blocked` — не сделана.
5. Red-team (исключение посреди свёртки, неверный FOLD, пустой граф, 1 узел, таймаут) — не сделан.
6. `tools/suite_baseline.py --check --fast` — не гонялся.
7. Сверка на корпусе из 108 листов — только на локальном стенде (в облаке корпуса нет).


---

# SWARM_REPORT — поток `road/sw-gen` (поколение листа + миграция 0014)

База: `06e1e74` (= `road/waist-seat`). Облачная сессия 06.12, у агента было около 10 минут до срока.

## Что сделано
- Проверен WIP прошлого агента (`807f007`). Все требования задачи в нём уже были:
  - `alembic/versions/0014_sheet_meta_generation.py`: в таблицу `diagrams` добавлены 8 колонок, все допускают NULL: `station`, `station_profile_version`,
    `verified_detection/graph/binding`, `sheet_type`, `designation_type` (строкой), `generation`. Перечисления не трогаются, `ALTER TYPE` нет.
  - `app/services/sheet_generation.py`: `bump_generation` вызывается в той же транзакции, что откат (`app/api/rollback.py`),
    переоткрытие CVAT (`app/api/cvat.py`) и сохранение рамки (`app/api/frame.py`).
  - `worker/utils/generation_guard.py` + `worker/celery_app.py` (`task_cls`): задача, у которой заголовок несёт старое поколение,
    снимается до старта через `Ignore` с WARNING `stale_generation`. Commit задачи, начатой в старом поколении, отклоняется
    (`StaleGenerationError` + WARNING с uid и обоими номерами), молча ничего не теряется. Повтор задачи и следующий этап
    наследуют номер через заголовок `pid_generation`.
- Добавлено мной: `tools/deploy_check.sh` теперь ждёт ревизию `0014_sheet_meta_generation`.

## Как проверено
- `python -X utf8 -m pytest tests/test_sheet_generation.py -q`: **14 passed**. Покрыто: миграция вверх/вниз (SQLite),
  цепочка ревизий без enum, модель совпадает с миграцией, лист без станции открывается, запрос проверенных листов станции,
  поколение растёт при откате, переоткрытии CVAT и сохранении рамки, поздняя запись после отката отброшена, запись того же
  поколения проходит, вне задачи сторож молчит, устаревшая задача из очереди снята до старта, дочерняя задача наследует
  номер, все задачи воркера под сторожем.
- Соседние области (`-k "rollback or cvat or frame or celery or task"`, без `tests/ui`): **518 passed**, 12 skipped.
  5 ошибок сбора — в окружении нет torch и других тяжёлых зависимостей, к диффу не относятся.
- `tools/suite_baseline.py --check --fast` **не отработал**: выдал «сбор pytest сломан (exit 2)» из-за тех же отсутствующих
  зависимостей (torch, PySide6), ставить их до срока было некогда. Полный прогон базы нужно сделать локально.
- То, что тесты 0014 были красными до правки, отдельно не проверялось: код уже был в WIP-коммите.

## Red-team (по рассуждению, тестами покрыто частично)
- **Повторная доставка задачи** после отката: заголовок несёт старый номер → `Ignore` до старта. Покрыто тестами `test_stale_queued_task_skipped_before_start`
  и `test_child_task_inherits_generation`.
- **Откат посреди задачи**: commit задачи отклоняется (`test_late_writer_after_rollback`).
- **NULL у старых листов**: NULL == NULL — то же поколение, поведение не меняется (`test_same_generation_commits_as_before`, `test_no_task_no_guard`).
  Первое увеличение даёт NULL → 1.
- **ПРОБОЙ, не закрыт:** задача, поставленная из API **до** отката, но стартовавшая **после** него, заголовка не несёт. Она берёт текущий номер
  листа при старте и считается новой. Починка: ставить `generation_header(...)` при `send_task` в API (`app/services/layout_dispatch.py`
  и другие места, где ставятся задачи). Красный тест на это не написан, не успел.
- **Две задачи одновременно в одном поколении**: сторож их не разводит. Это Ф9, замок на лист, **не сделано**.
- Файлы на диске: поздняя задача может записать файл, хотя её строки отброшены. Нужен временный файл + `os.replace` при совпадении номера
  (это шаг 2 в docstring сторожа), **не сделано**.

## Риск
- Сторож вешает `before_commit` на **все** сессии процесса воркера. Пока ни один лист не откатывали (generation NULL), поведение прежнее.
  После отката к каждому commit задачи по листу добавляется один SELECT (или SELECT FOR UPDATE, если сессия сама пишет строку листа).
- Если на проде под задачей окажется необычная сессия, она может получить `StaleGenerationError`. Так и задумано, но из-за этого
  задача падает, а не уходит в retry. Проверить логи по событию `event=stale_generation`.

## Как откатить
- Код: `git revert` коммитов этой ветки после `06e1e74`.
- БД: `alembic downgrade 0013_add_prtx` снимает все 8 колонок. Старый код новые колонки не читает, поэтому откат релиза
  без downgrade тоже безопасен.

## Что осталось
1. Заголовок поколения при постановке задачи из API (пробой выше) + красный тест.
2. Ф9 — замок на лист (advisory lock по uid в задаче/запросе) с тестом на гонку.
3. Атомарная запись файлов задачи при совпадении поколения.
4. Полный `tools/suite_baseline.py --check --fast` в окружении с torch и PySide6.

## Починка ревью 07.12

Дефект 🔴: откат при бегущей раскладке навсегда оставлял лист в состоянии «пересчитывается». Строка LAYOUT оставалась RUNNING,
потому что сторож поколения отклонял и `fail_stage` старой задачи. После этого `dispatch_layout(force=True)` и каждый следующий вызов
отвечали `already_running`.

### Что поменял
- **Выбран вариант «закрыть в транзакции поколения».** `close_stale_stages` в `app/services/sheet_generation.py` закрывает
  незавершённые (PENDING/RUNNING) стадии задач воркера: ставит SKIPPED, причину и `duration_seconds`. Это происходит в той же
  транзакции, что `bump_generation`. После коммита `revoke_stale_tasks` отзывает задачи без terminate; сбой брокера только пишет
  warning. Вызывается при откате (`app/api/rollback.py`) и при сохранении рамки (`app/api/frame.py`). Переоткрытие CVAT уже
  закрывало стадии само, его не трогал.
  - Почему так: решение принимается в момент, когда ясно, какие задачи устарели, и в одной транзакции с поколением. Задача из
    очереди снимается до старта, иначе она стартовала бы при НОВОМ номере. Диспетчер сразу ставит новую раскладку, а сторож
    не ослабляется.
  - Закрываются только строки с `celery_task_id`. Операторские строки (рамка `/start`, CVAT-операция) задачи не имеют, и сторож
    их не касается. Если закрыть RUNNING-строку рамки при сохранении, `/complete` её бы потерял.
- **Параллельно ревьюер Fable запушил вариант Б (`54459e3`, R1).** Сторож пропускает коммит, который только закрывает свою стадию
  FAILED/SKIPPED. Оба механизма оставлены: Б страхует гонку, описанную ниже. Сочетание дало дефект, его нашёл red-team: старая задача
  перезаписывала SKIPPED отката на FAILED. `ui/services/progress_model.py` берёт последнюю строку этапа и показал бы лист упавшим.
  Исправлено в `worker/utils/generation_guard.py` (`_already_closed`): пропуск по R1 работает, только пока строка в БД ещё
  PENDING/RUNNING. Иначе запись отклоняется, и строка остаётся SKIPPED с причиной отката.
- `worker/tasks/layout.py`: задача, которую revoke не догнал в очереди, видит свою строку SKIPPED и выходит без счёта. Строку
  обратно в RUNNING она не переводит. Повторная доставка (acks_late) RUNNING-строки идёт как раньше.
- `docs/STATUS_MACHINE.md`: добавлен абзац «Стадии бегущих задач».
- Тот же класс дефекта в остальных этапах (`fail_stage`/`persist_failed_attempt` в graph, skeleton, ocr, junction, detection,
  direction, contours, segmentation) закрыт тем же `close_stale_stages`: строку закрывает сам откат, а не задача. Повтор
  (`persist_failed_attempt` → retry) несёт старый номер в заголовке и снимается `Ignore` до старта.

### Тесты
- `tests/test_rollback_running_stages.py`, 5 тестов на SQLite. Настоящие `rollback_diagram` и `dispatch_layout` работают через
  обёртку AsyncSession над Session; заглушены только вход раскладки, брокер и revoke.
  - Откат при бегущей раскладке: новая задача поставлена, старая строка SKIPPED, запись старой задачи (холст, затем `fail_stage`)
    отклонена, строка остаётся SKIPPED.
  - Откат ниже контуров тоже закрывает строку.
  - Операторская строка без задачи не тронута.
  - Сбой брокера на revoke не ломает откат.
  - Задача раскладки из очереди не воскрешает строку.
  - Красный до правки подтверждён на каждом: первый тест ответил `already_running` с `task-old`. Тесты на ранний выход раскладки и
    на «FAILED поверх SKIPPED» краснеют, если отключить свою правку.
- Обновлены стенды, которым теперь нужен запрос стадий: `tests/test_rollback_endpoint.py`, `tests/test_sheet_generation.py`,
  `tests/test_frame_status_gate.py`.
- Затронутые файлы (rollback_running_stages, sheet_generation, frame_status_gate, rollback_endpoint, layout_dispatch_policy,
  rollback_stage_files, docs_match_code): **292 passed**, 2 skipped. `ruff` чистый.

### Гейт `suite_baseline --check --fast` (Linux, Python 3.13; база снята на win32 / 3.11)
Сбор: 5463 теста. Красные, которые не от правки:
- `test_avoid_router.py`, `test_edit_avoid.py`, `ui/test_drag_avoid.py` дают 0 тестов: нет libavoid (Windows-only .pyd). Отсюда
  «набор усох на 42» и красный `test_collection_clean::test_suite_does_not_shrink`.
- `test_worker/test_ocr_ready_after_merge.py` (3), `test_layout_smoke.py::test_invariants_not_worse_than_base`,
  `ui/test_smooth_redteam.py` (2) красные и на `54459e3`, то есть до моей правки. Проверено в отдельном worktree. Это окружение или
  база, снятая на Windows.
- torch CPU не поставился: хост download.pytorch.org закрыт прокси окружения. Для PySide6 пришлось поставить системную libEGL.
- `test_frame_status_gate.py` (9) покраснел от моей правки и починен.
- `test_canvas_pipeline_golden.py::test_t10_corpus_chain[c78e1f02]` позеленел. Базу не переснимал: позеленение на Linux — не повод.

### Остаток (red-team, осознанно не закрыто)
1. **Гонка на PostgreSQL в миллисекунды.** `start_stage` задачи может пройти проверку номера до коммита отката, а закоммититься
   после SELECT стадий откатом. Тогда строку не закроет откат, её закроет сама задача: `fail_stage` пропустит R1. Навсегда RUNNING
   она остаётся, только если процесс убит (time_limit или падение). Это ловит лимит ожидания гейта клиента.
2. **Файлы.** Бегущая устаревшая раскладка всё равно пишет `graph_canvas.json` до коммита строки и может перезаписать холст новой
   задачи. Это шаг 2 сторожа (запись при совпадении поколения), ни этой, ни прошлой починкой не сделан.
3. **Две политики.** Переоткрытие CVAT закрывает и операторские строки и отзывает с terminate, откат — нет. Унифицировать стоит
   отдельно.
4. **revoke без брокера.** `revoke` — широковещательная команда только живым воркерам. Воркер, поднятый позже, выполнит задачу
   из очереди: раскладку остановит ранний выход по SKIPPED, другие этапы нет (они стартуют при новом номере).
5. CLAUDE.md в клоне нет: он не в git. Self-review шёл по заданию: статус листа только существующими функциями (новый код
   `diagram.status` не трогает), без `except Exception: pass`, публичный репо (без станций и планов).


---

# SWARM_REPORT — road/sw-p42 (п. 42 плана работ)

База `06e1e74`. Диф против базы — только `ui/services/{status_provider,api_client}.py`, `tests/ui/test_status_provider_{thread,exit}.py`, `tests/ui/test_api_client_shared_threads.py` и этот отчёт (нет `app/`, `alembic/`, `worker/`).

## Что сделано
### Заход 1 (WIP `24f1da1`, проверен в `191dc65`)
- `ui/services/status_provider.py`: опрос `get_status` + `get_stages` вынесен в фоновую нить
  (`threading.Thread`, daemon); результат уходит в GUI-поток через внутренний сигнал
  `_poll_result` (QueuedConnection, FIFO). Кэш, сигналы и unwatch остались в GUI-потоке,
  порядок прежний (`stages_updated` → `status_updated` → при необходимости unwatch).
- Опросы не накладываются: пока прошлая нить жива, тик пропускается.
- Гонки unwatch/watch: на каждый watch — новая эпоха, ответ чужой эпохи отбрасывается.
- Исключения не-APIError в нити → лог с uid и `error_occurred`; нить не умирает молча.
- `wait_for_poll(timeout)` — для тестов и закрытия.
- Спорное решение: `threading.Thread` вместо QThread/QThreadPool. Нить не трогает Qt-объекты,
  кроме emit сигнала, и не держит выход приложения (daemon).

### Заход 2 (облако): red-team выхода клиента во время опроса
`tests/ui/test_status_provider_exit.py` — 5 тестов, **все 5 красные на коде захода 1** (коммит `f777eba`), починка — `6f2439c`.

**Пробой.** Окно закрыли, пока запрос «в полёте». Приложение выходит, провайдер сносится, а daemon-нить, дождавшись ответа сервера, делает `emit` в снесённый объект. Единственной защитой был перехват `RuntimeError` на emit — то есть поведение зависело от того, успел ли PySide заметить снос (между проверкой и записью — окно гонки; если провайдер снесён частично, `RuntimeError` может и не быть). Плюс таймер опроса после выхода оставался живым, а `_poll` мог стартовать новую нить после закрытия.

Замер на старом коде (настоящий клиент `ui.main` в подпроцессе, сервер отвечает ровно в момент `aboutToQuit`, 52 прогона): падений процесса 0, но в каждом прогоне ответ испускался в снесённый провайдер и спасал только `except RuntimeError`.

**Починка.**
- `self._closed = threading.Event()` + `self._emit_lock`. `shutdown()` (подключён к `app.aboutToQuit`) останавливает таймер, ставит `_closed` под замком и пишет в лог «опрос статуса остановлен (выход клиента), запрос в полёте: да/нет».
- `destroyed` провайдера тоже ставит `_closed` (замыкание без `self` — в момент `destroyed` обёртка уже ненадёжна).
- Нить проверяет `_closed` и испускает ответ **под тем же замком** — между проверкой и emit закрыться нельзя.
- `_poll` не стартует нить после закрытия.
- Перехват `RuntimeError` остался второй линией, теперь с `warning` и uid (не `except Exception: pass`).

После починки — 30 прогонов подпроцесса: падений 0, «некуда отдать» 0, «опрос статуса остановлен» в 30 из 30.

Тесты (`test_status_provider_exit.py`): выход (`aboutToQuit`) во время опроса — нить ничего не испускает, таймер стоит; снос провайдера во время опроса — закрыт, ничего не испущено; опрос после закрытия не начинается; настоящий клиент закрывается во время опроса (задержка ответа 0 и 20 мс) — rc 0, в логе нет «некуда отдать», есть «опрос статуса остановлен».

### Заход 2: red-team общего HTTP-клиента
После п. 42 один `APIClient` (один `httpx.Client`) зовут два потока: нить опроса и GUI-поток (сохранение масок, «Подтвердить», списки). При обрыве связи `_send` пересоздавал клиент «закрыть старый → создать новый → поставить» — рассчитано на один поток.
`tests/ui/test_api_client_shared_threads.py` — 3 теста, **2 красных** на коде выше (коммит `ca836df`), починка — `2bac78a`:

| # | Пробой | Починка |
|---|---|---|
| 1 | Нить опроса поймала обрыв и пересоздаёт клиент; GUI-поток в окно «старый закрыт, новый не поставлен» берёт закрытый клиент → `RuntimeError: Cannot send a request, as the client has been closed` — это **не `APIError`**, вызывающие его не ловят (исключение в слоте) | новый клиент ставится под замком **до** закрытия старого; запрос, у которого клиент закрыли при пересоздании другим потоком, повторяется на новом (не считается попыткой) |
| 2 | Оба потока на одном соединении поймали один обрыв → клиент пересоздан **дважды**, второй поток закрыл свежий клиент первого посреди его повтора | пересоздаёт только поток, чей клиент ещё стоит (`_renew_client(used)` сверяет идентичность); второй просто повторяет на новом |

Не изменилось: после `close()` (выход) запрос даёт `RuntimeError`, клиент молча не воскресает (третий тест). Попутно `except Exception: pass` при закрытии старого клиента заменён на `except httpx.HTTPError` с warning.

## Как проверено (Linux, offscreen)
- `tests/ui/test_status_provider_thread.py`, `test_status_provider_exit.py`, `test_confirm_wakes_status_watch.py` — 25 passed.
- `test_api_client_shared_threads.py` — 3 passed, 30 прогонов подряд — 30 зелёных. Все тест-файлы, что трогают `APIClient` / `api_client` (2077 тестов) — 9 красных, и все 9 — известные красные базы гейта (`test_export_client` ×3, `test_canvas_gate_instead_of_fallback` ×6 — последний зависит от календаря: `started_at` зашит 2026-08-26, на базе `06e1e74` те же 6 красных).
- Тест выхода под нагрузкой: 25 прогонов рядом с не-UI частью набора, а также весь `tests/ui` по файлу в 8 процессов — зелёный.
- `python -X utf8 tools/lint_gate.py --check` — `[OK] долг не вырос`.

## Гейт
`python -X utf8 tools/suite_baseline.py --check --fast` на `2bac78a` (Linux, CPython 3.13, PySide6 6.12.1, torch 2.15 с PyPI): **exit 1, вердикт тот же, что на чистой базе `06e1e74`** в этом же окружении:
- сейчас: собрано 5461, `failed 26 / passed 5413 / skipped 15 / errors 9`; база здесь же: 5444, `failed 26 / passed 5396` (+17 — новые тесты ветки, зелёные);
- «усохло» 42 (`test_avoid_router` / `test_edit_avoid` / `ui/test_drag_avoid`: adaptagrams есть только `win/_adaptagrams.pyd`) и 4 «новых красных» (`test_collection_clean::test_suite_does_not_shrink`, `test_layout_smoke::test_invariants_not_worse_than_base`, `ui/test_smooth_redteam::test_button_keeps_nodes_on_the_sheet[слева|справа]`) — те же на базе; база гейта снята на win32.

Множество красных ветки = множество красных базы (сверено скриптом по двум логам).

⚠ Один промежуточный прогон гейта (на `6f2439c`) показал ещё 2 красных — `test_status_provider_exit::test_closing_client_during_poll[0.0|0.02]`. Причина — моя: пока гейт шёл, я на ~2 с подменил `status_provider.py` в том же worktree старой версией (проверял, что red-team краснеет на старом коде), и подпроцессы теста импортировали её. Повтор: 25 прогонов рядом с не-UI частью набора + весь `tests/ui` в 8 процессов — зелёные; гейт перезапущен начисто — красных нет.

Окончательный гейт — на Windows.

## Риск
Низкий. Нить daemon: при выходе запрос «в полёте» обрывается — он только читает. Наблюдаемое изменение: после `aboutToQuit` провайдер больше не шлёт сигналов (раньше мог прислать последний ответ в уже закрывающееся окно).

## Как откатить
`git revert 2bac78a ca836df 6f2439c f777eba` (заход 2); весь п. 42 — плюс `191dc65 24f1da1`.

## Что осталось
- `force_update` по-прежнему синхронный в GUI-потоке (вызывается действием оператора, не таймером): при лежащем сервере окно постоит до таймаута httpx. Перевести на ту же нить — отдельный шаг.
- `close()` на выходе при запросе опроса в полёте: запрос нити падает (`RuntimeError`/`httpx`-ошибка) — нить пишет это в лог, а ответ после `shutdown()` не испускается; данные не страдают (опрос только читает).
- Окончательный гейт — на Windows.


---

# SWARM_REPORT — поток П48 (ветка road/sw-p48)

База `06e1e74`. Диф против базы — только `ui/` и `tests/ui/` (нет `app/`, `alembic/`, `worker/`).

## Что сделано
### Заход 1 (WIP `eaf67db`, проверен в `0b0c1dc`)
- `ui/editors/mask_prep.py`: подготовка numpy→QImage вне GUI; порог `B+G+R>=384` в uint16 вместо `mean>=128`.
- Редакторы «Труб»/«Перекрёстков»: подготовка листа в потоке загрузчика (`prepare_*_load` → `load_prepared`), в GUI — `QPixmap.fromImage` и сцена; подложка `Grayscale8` из кэша серого.
- `artifact_downloader.py`: хук `prepare`; `appearance_panel.py`: debounce ползунка затемнения (80 мс), подложка не пересчитывается при той же яркости.

### Заход 2 (облако): red-team + доделки
Red-team — `tests/ui/test_mask_tabs_redteam.py` (24 теста). **9 красных** на коде захода 1 (коммит `83e8670`), починка — `77436f5`:

| # | Пробой | Починка |
|---|---|---|
| 1–2 | Вкладку закрыли, пока лист **готовился**: загрузчик всё равно испускал `finished` с листом (получателя нет — Qt его выкидывал, но подготовка шла до конца секундами, мимо потолка ожидания на выходе `EXIT_WAIT_MS`, и лист A0 жил в памяти) | после подготовки — проверка остановки → `Stopped` (тот же исход, что при остановке во время скачивания); `prepare_*_load(should_stop=…)` проверяет остановку между шагами (`mask_prep.stop_point`) |
| 3–4 | **PNG не записался** (диск/права) → `QImage.save` вернул `False`, его глотали; на сервер уходил файл **прошлого** сохранения, вкладка ставила «сохранено» | `mask_prep.save_png` поднимает `OSError`; вкладка — отказ, на сервер не уходит ничего |
| 5–6 | Правка **после** сохранения не считалась несохранённой: `_saved` после первого успеха назад не сбрасывался → при закрытии не спрашивали | флаг по ревизии стека: `RevisionDeque.revision` растёт на каждом действии и каждой отмене; `has_unsaved_changes() = revision != _saved_revision`; `_saved` сбрасывается в начале сохранения |
| 7–8 | Ctrl+Z после сохранения — «изменений нет» (длина стека меньше базы) | то же — ревизия |
| 9 | У квадратной маски нет плиток: каждая правка перегоняла в `QPixmap` весь лист | `SquareMaskEditor`: маски плитками `MASK_TILE_SIZE = 512` (как у `polyline_mask_editor`), заливка/удаление пятна перекрашивают только плитки под bbox правки |

Проверено и не пробилось: двойное открытие этапа во время подготовки (первая вкладка закрыта, её поток кончился, вторая открыла СВОЙ лист); закрыл–открыл заново во время подготовки (лист первой не доезжает до второй); QImage из `mask_prep` и из подготовки в потоке после `del` массивов + `gc` + перезаписи памяти — пиксели те же (везде `.copy()`; grep по `ui/` других `QImage(<buffer>…)` без копии не нашёл); debounce: 20 тиков ползунка → 1 пересчёт последним значением, настройка пишется сразу.

**Сохранение и автосейв в рабочем потоке** (`ui/services/off_gui.py: run_off_gui`): кодирование PNG и выгрузка (маски, COCO, центры) идут в рабочем потоке; GUI-поток ждёт во вложенном цикле событий **без ввода оператора** (`ExcludeUserInputEvents`) — окно перерисовывается, таймеры идут, а маска под кодированием не меняется. Контракт «сохранение вернуло True/False» синхронный, как был (на нём стоят автосейв, «Подтвердить», вопрос при закрытии). Повторный вход (тик автосейва во время ручного сохранения — таймер не ввод) отсечён флагом `_saving`, автосейв пишет «сохранение уже идёт». Тесты: выгрузка ждёт события, которое ставит таймер GUI-потока (сохранение в GUI-потоке дало бы тупик); поток выгрузки ≠ GUI; ручное и автосейв; повторный вход.

Сохранение больше не впекает квадраты/полилинии в маски редактора: `masks_for_save()` / `mask_for_save()` отдают копии с ними (файл побайтно тот же — те же примитивы поверх тех же масок). Это та же починка, что в п. 49 (там она нужна отмене кусками); здесь — чтобы рабочий поток кодировал свою картинку.

**Спорное (решил сам):**
- Вложенный цикл вместо полностью асинхронного сохранения: асинхронное ломает синхронный контракт `_save_*() -> bool` (`AutoSaveService._call_save`, «Подтвердить», вопрос при закрытии). Ввод оператора на время сохранения откладывается — раньше окно в это время вообще стояло.
- `tests/ui/test_unsaved_question.py::test_pipe_save_opens_a_modal_when_the_operator_saves` подставлял редактор со старым методом `save_mask`; подстановка обновлена под новый шов (`mask_for_save` / `write_mask`), утверждения теста (отказ → модалка у оператора, `False`) не тронуты.

## Как проверено (Linux, offscreen, синтетика)
- `tests/ui/test_mask_tabs_redteam.py` — 24 passed; `test_mask_tabs_off_gui.py` — 9 passed; `test_square_size_ops.py` — зелёный.
- Смежные наборы (автосейв, отказы записи центров, отказы загрузки, закрытие вкладок с потоками, вопрос о несохранённом, Ctrl+S, completion, типы артефактов, прогресс загрузки, мусор Qt в потоках, страж потоков, ловушки открытия, загрузчик, undo-to-save-point) — 245 passed.
- `python -X utf8 tools/lint_gate.py --check` — `[OK] долг не вырос`, mypy 0.

## Гейт
`python -X utf8 tools/suite_baseline.py --check --fast` (Linux, CPython 3.13, PySide6 6.12.1, torch 2.15 с PyPI — CPU-индекс pytorch закрыт прокси облака): **exit 1, вердикт тот же, что на чистой базе `06e1e74` в этом же окружении** (база прогнана отдельно):
- сейчас: собрано 5477, `failed 26 / passed 5429 / skipped 15 / errors 9`; база здесь же: 5444, `failed 26 / passed 5396` (+33 — новые тесты ветки, зелёные);
- «усохло» 42 (`test_avoid_router` / `test_edit_avoid` / `ui/test_drag_avoid`: adaptagrams есть только `win/_adaptagrams.pyd`) и 4 «новых красных» (`test_collection_clean::test_suite_does_not_shrink`, `test_layout_smoke::test_invariants_not_worse_than_base`, `ui/test_smooth_redteam::test_button_keeps_nodes_on_the_sheet[слева|справа]`) — те же на базе; база гейта снята на win32.
Множество красных ветки = множество красных базы. Окончательный гейт — на Windows.

## Риск
Средний: меняется путь открытия и сохранения вкладок «Трубы»/«Перекрёстки». Самое заметное оператору — на время сохранения ввод откладывается (окно при этом живое). Отображение квадратной маски — плитками; визуально то же (тест «сложенные плитки == маска»).

## Конфликт с п. 49
`road/sw-p49` тоже меняет `save_mask`/`save_masks` (копия вместо впёка — то же решение), конструкцию стека и впёк полилиний. При слиянии — текстовые конфликты в `polyline_mask_editor.py` / `square_mask_editor.py`. Разрешение: взять `mask_for_save`/`masks_for_save` отсюда (п. 49 рисует так же), стек — `RevisionDeque` отсюда; впёк п. 49 строит стек через `self.undo_stack = deque(...)` — заменить на `self.undo_stack.rebuilt(...)`, иначе ревизия потеряется. `_restore_mask` п. 49 зовёт `_update_mask{1,2}_display()` без области — с плитками работает (перекрашивает все), можно сузить до bbox куска. После слияния — оба набора red-team.

## Как откатить
`git revert 77436f5 83e8670` (заход 2); весь п. 48 — плюс `0b0c1dc eaf67db`.

## Что осталось по П48 (из плана захода 1, не брал)
1. «Рамка» — скачивание через `ArtifactDownloader`.
2. Графовый редактор — декод подложки только при показе.
3. Замер на реальном A0 (лаг GUI при открытии/сохранении) на Windows.

## Починка ревью 07.12
К старту сессии починка 9 красных red-team уже лежала на ветке (`77436f5`, авторская сессия) — заход только проверял и дописывал.

**9 тестов** (`tests/ui/test_mask_tabs_redteam.py`, коммит `83e8670`): `test_close_during_prepare_stops_without_delivering[pipe|junction]`, `test_png_write_failure_is_not_saved[pipe|junction]`, `test_edit_after_save_is_unsaved[pipe|junction]`, `test_undo_after_save_is_unsaved[pipe|junction]`, `test_square_mask_tiles`.
- На коде `83e8670` (отдельный worktree) — ровно эти 9 failed, 9 passed; на вершине ветки — все зелёные.
- Тесты не ослаблены: дифф `83e8670..77436f5` по `tests/` только добавляет; единственная изменённая подстановка — `test_unsaved_question.py::test_pipe_save_opens_a_modal_when_the_operator_saves` (шов `save_mask` → `mask_for_save`/`write_mask`), утверждения те же (см. «Спорное» выше).

**Self-review дифа п. 48** (сохранение вне GUI, ревизия стека, `save_png`, остановка подготовки, плитки):
- найдено и починено: повторный вход в сохранение по **жесту оператора** (не тик автосейва — например «Сохранить» в вопросе при закрытии окна, пока идёт первое сохранение) возвращал `False` молча — строки статуса не было, модалки тоже. Теперь обе вкладки пишут «💾 Сохранение уже идёт — дождитесь его конца». Тест `test_operator_save_during_save_is_refused_aloud[pipe|junction]` — красный без правки, зелёный с ней;
- проверено и не трогал: `RevisionDeque` — все записи в стек идут через `append`/`pop`/`clear`/`rebuilt` (впёк полилиний всегда предваряет действие, ложного «несохранено» нет); `mask_for_save` без полилиний отдаёт COW-копию `QImage` — пока рабочий поток читает, GUI при записи отделяется, гонки нет; `_save_binary_mask_fast` в обоих редакторах идёт через `save_png` (отказ записи не глотается); `APIClient` — обычный `httpx.Client`, без QObject, из рабочего потока можно.

**Гейт** (Linux, CPython 3.13, PySide6 6.12.1, torch 2.15 с PyPI — CPU-индекс pytorch закрыт прокси облака; для Qt доставлены `libegl1`/`libgl1`):
- затронутое: `test_mask_tabs_redteam.py` 26 passed; UI-подборка `-k "mask or unsaved or autosave or junction or pipe or save"` — 314 passed, 1 skipped;
- `tools/lint_gate.py --check` — `[OK] долг не вырос`, mypy 0;
- `suite_baseline.py --check --fast` — exit 1, вердикт тот же, что в заходе 2 и на базе `06e1e74` в этом окружении: собрано 5479 (+2 — новые тесты), `failed 26 / passed 5431 / skipped 15 / errors 9`; «усохло» 42 (`test_avoid_router` / `test_edit_avoid` / `ui/test_drag_avoid` — adaptagrams только `win/_adaptagrams.pyd`, окружение) и те же 4 «новых красных» базы (`test_collection_clean::test_suite_does_not_shrink` — следствие усыхания, `test_layout_smoke::test_invariants_not_worse_than_base`, `ui/test_smooth_redteam::test_button_keeps_nodes_on_the_sheet[слева|справа]`). Окончательный гейт — на Windows.

**Остаток:**
- Закрытие окна крестиком во время сохранения: вложенный цикл отсекает ввод, но не событие закрытия от оконной системы (по исходникам Qt: `Close` в `QWindowSystemInterface` не помечен как пользовательский ввод; живьём не замерено). Вопрос о несохранённом всплывёт (ревизия ещё не записана); «Сохранить» теперь отказывает вслух, «Не сохранять» закроет клиент, пока рабочий поток выгружает (поток daemon — выгрузка оборвётся). Отдельный пункт, если нужно блокировать закрытие до конца сохранения; замер на Windows.
- Пункты «Что осталось по П48» выше — без изменений.
