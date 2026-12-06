# VERIFY_FIXES — road/sw-gen (независимая проверка починки ревью 07.12)

**Вердикт: можно вливать.**
Счёт: **🔴 0 · 🟡 4 · старое 2**. 🟡 открыты: это усиления сторожа, из нынешнего кода воркера они недостижимы. Оба старых дефекта починены в этой проверке.

Проверялось: `b0bd260` (вершина до починки) → `7c70339` (починка: `54459e3` Fable R1, `2f667ac`, `1d805d1`, `7c70339`).
Ветка затихла: последний коммит в 22:37 UTC, раздел «Починка ревью 07.12» в `SWARM_REPORT.md` есть.

## Исходный дефект закрыт
Откат при бегущей раскладке больше не вешает лист в «пересчитывается».

- `tests/test_verify_gen_rollback_redispatch.py`, свой стенд, независимый от стенда ветки:
  - откат ниже контуров → старая задача закрывает строку штатным `fail_stage` воркера → лист снова у раскладки → `dispatch_layout(force=True)` ставит задачу; повторный вызов отвечает `already_running` про **новую** задачу, а не про мёртвую;
  - откат на бусину OCR сам ставит раскладку, FAILED старой задачи не ложится поверх SKIPPED.
  - **На `b0bd260` оба теста красные:** `already_running`, строка `old-task` висит в RUNNING. На починке оба зелёные.
- Red-team-субагент прогнал сквозной сценарий (`tests/test_verify_gen_redteam_e2e.py`, 2 теста): настоящая `task_run_layout` на боевой конфигурации сессии (`autoflush=False`, `expire_on_commit=True`), откат посреди счёта. Проверено так:
  - старая строка остаётся SKIPPED, холст и `fail_stage` старой задачи отклонены, новая задача доходит до конца;
  - в варианте гонки (номер поднят, строка не закрыта) R1 закрывает строку FAILED без строки Artifact.

## Найдено и починено здесь (старое, не от починки)
1. **Гейт был красным от самой ветки, а не от окружения.** В отчёте ветки `test_worker/test_ocr_ready_after_merge.py` (3 теста) записаны как «окружение». На деле они красные с `b0bd260` и зелёные на базе `06e1e74`. Причина: сторож поколения в `before_start` зовёт `session.execute`, а у подделки сессии в стенде такого метода нет. Починка: у `FakeDB` появился `execute`, поколение NULL. Продакшен-код не тронут.
2. **Строка LAYOUT в PENDING без `celery_task_id`.** `dispatch_layout` коммитит строку, шлёт задачу и только вторым коммитом пишет id. Если API умер между этими коммитами, строка остаётся сиротой: откат её не закрывает (фильтр `celery_task_id IS NOT NULL`), и `force=True` навсегда отвечает `already_running`. Дефект старый, но симптом тот же, что чинили. Починка в `close_stale_stages`: строки LAYOUT закрываются всегда, раскладка не бывает операторской стадией. Тест `test_orphan_layout_row_without_task_id_is_closed_by_rollback` до правки красный, после неё зелёный.

## 🟡 Открыто (red-team; тесты `xfail(strict=True)` в `tests/test_verify_gen_redteam.py`)
1. **FAILED поверх SKIPPED после flush.** `_already_closed` смотрит только на `session.dirty`: если между `fail_stage` и `commit` был flush или autoflush, проверка «строка уже закрыта» пропускается. Боевой `SessionLocal` работает с `autoflush=False`, нынешние пути делают rollback → fail → commit без flush, так что сегодня это недостижимо. Направление починки: запоминать id закрытых строк до flush, в `before_flush`.
2. **R1 «своя стадия» = любая стадия листа.** Устаревшая задача может закрыть FAILED строку нового поколения. Кода, который трогает чужую стадию, сейчас нет. Починка: привязать к контексту сторожа `celery_task_id` или id стадии.
3. **R1 пропускает записи мимо unit of work.** `bulk_insert_mappings` и `session.connection().execute` не вызывают ни `after_flush`, ни `do_orm_execute`. В воркере таких вызовов нет (проверено grep). Починка: метка в `before_cursor_execute`.
4. **Неточность в остатке №1 отчёта ветки.** В мс-гонке на PG финальная ветка отказа не-раскладочных этапов (graph, fxml, skeleton, ocr, junction, detection, direction, contours, segmentation) коммитит `fail_stage` вместе с `set_diagram_error`. В транзакции есть Diagram, поэтому R1 не срабатывает, и строка остаётся RUNNING при живом процессе. Последствие только в показе: на PENDING/RUNNING блокируется лишь `dispatch_layout`, а он читает только LAYOUT.
- nit: `text("SELECT 1")` и чужая запись в откаченном savepoint считаются чужой записью и выключают R1. В воркере таких шаблонов нет.
- nit: стенд `test_rollback_running_stages.py` собран на `autoflush=True, expire_on_commit=False`, а у воркера наоборот. Из-за этого 🟡 1 там не видно.

## Тесты и гейт (Linux, CPython 3.13, PySide6 6.12, без torch)
- Затронутое (`rollback_running_stages`, `sheet_generation`, `frame_status_gate`, `rollback_endpoint`, `layout_dispatch_policy`, `rollback_stage_files`, `docs_match_code`, `test_ocr_ready_after_merge`, мои `test_verify_gen_*`): **301 passed, 2 skipped, 8 xfailed**. `ruff` чистый.
- `python -X utf8 tools/suite_baseline.py --check --fast` с правками проверки: **rc=0, `[OK] новых красных нет`**. Собрано 5521: `failed 22 / passed 5472 / xfailed 8 / errors 9`. Позеленел `test_canvas_pipeline_golden.py::test_t10_corpus_chain[c78e1f02]`, и на базе тоже; базу не переснимал.
- Окружение: libavoid собран `vendor/adaptagrams/build/build_linux.sh` (каталог `linux/` не в git). Без него набор «усыхает» на 42 теста avoid, и появляются 4 «новых красных» базы. На базе `06e1e74` с libavoid гейт тоже зелёный. torch не ставился: download.pytorch.org закрыт прокси окружения.

## Что не проверено
- Гонки на настоящем PostgreSQL (`FOR UPDATE`, READ COMMITTED): всё шло на SQLite.
- Живой Celery-брокер: доходит ли `revoke` и что делает воркер, поднятый позже (остаток №4 отчёта ветки).
- Запись файлов устаревшей задачей (остаток №2 отчёта ветки, шаг 2 сторожа).
- Ревью по разделу «Ревью» в CLAUDE.md: файла нет ни в клоне, ни в ветках. Self-review шёл по заданию: без `except Exception: pass`, статус листа не трогается, в публичный репо не попали станции и планы.
- Финальный гейт на Windows (база снята на win32 / CPython 3.11).
