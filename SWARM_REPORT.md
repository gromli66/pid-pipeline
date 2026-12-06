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
