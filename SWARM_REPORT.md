# SWARM_REPORT — road/sw-p11 (п. 11: NMS перекрёстков по радиусу 15 px)

**Сделано.** Взят WIP прошлого агента (d40b96b): `modules/junction_segmentation/nms.py` (жадный NMS по радиусу, по уверенности, отдельно для перекрёстков и мостов), `apply_radius_nms` в `inference.py`, проброс `jcfg.nms_radius` в `worker/tasks/junction.py`, ключ `junction_seg.nms_radius` в `app/services/project_loader.py` (существующий загрузчик, по умолчанию 0 = ВЫКЛ). Боевой YAML не трогал — флаг не включён.
- Починил синтаксис теста прошлого агента (неэкранированные `\n` в литерале — файл не собирался).
- Добавил тесты: выкл = points.json побайтно (синтетика, т.к. лист R в облаке недоступен), граница по осям x/y (15 включительно сливается, 16 — нет), red-team.
- Red-team: `nms_radius: .nan` гасил все точки кроме первой; `nms_radius: "15"` падал TypeError. Красный коммит → починка `normalize_radius` (NaN/inf/мусор → выкл с warning, строка → float).

**Проверено.** `python -X utf8 -m pytest tests/test_junction_nms.py -q` → 9 passed, 3 skipped (skip: нет torch — `inference.apply_radius_nms` и лист R). Ветка воркера проверена только синтаксически. `suite_baseline --check --fast` запущен: «СУДИТЬ НЕЧЕМ — сбор pytest сломан (exit 2)» — в облаке не стоят torch/PySide6 и прочие зависимости, база не сверена.

**Риск.** Низкий: при выключенном флаге код возвращает исходные списки (тот же объект), ключ `nms_radius` в points.json не пишется. Не проверено с torch — тесты на `apply_radius_nms` пропущены.

**Откат.** `git revert` трёх коммитов p11 (d40b96b и два следующих) или просто не задавать `nms_radius`. Новый файл `modules/junction_segmentation/nms.py` в таблицу отката этапов не внесён — это код, а не файл этапа на диске (решение моё).

**Осталось.** Прогнать тесты с torch CPU; `suite_baseline --check --fast`; перемер на новой модели и включение `nms_radius: 15` в проектном YAML (по решению владельца).
