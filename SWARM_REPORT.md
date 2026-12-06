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
