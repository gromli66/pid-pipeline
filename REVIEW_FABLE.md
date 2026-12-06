🔴 0 · 🟡 7 · старое 1 — пересмотри подход (3 круга исчерпаны)

# Ревью Fable — ветка `road/sw-gen`

Независимое ревью модели Fable (субагент), координатор — облачная сессия-ревьюер роя. База `06e1e74`.
Проверенные вершины: круг 1 (`b0bd260`), круг 2 (`54459e3`), круг 3 по полному диффу (`406c70c`), проверка правок круга 3 (`55b2776`).

## Итог
Блокирующих (🔴) нет. Из семи 🟡 пять закрыты (правками ревью и автором), два остаются: обход сторожа через `connection().execute`/bulk и **взаимный замок отката с задачей, внесённый правкой круга 3**. Три круга исчерпаны — **пересмотри подход**: сторож поколений держится на перехвате ORM-событий и порядке замков; надёжнее закрывать стадию самим сторожем отдельной короткой сессией и брать замки в одном порядке «лист → стадия».

## Замечания и что с ними сделано

**1. [🟡, закрыто `54459e3` + автором `2f667ac`]** `worker/utils/generation_guard.py:147`. Откат во время бегущей задачи оставлял стадию RUNNING навсегда.
Сценарий: бежит раскладка поколения N → откат → N+1; `dispatch_layout` видит RUNNING → ALREADY_RUNNING даже с force; коммит задачи и затем `fail_stage` отклоняются сторожем → стадия RUNNING, `GRAPH_CANVAS` нет, «Ручная правка» заперта. На базе стадия закрывалась.
Закрыто: сторож пропускает коммит устаревшей задачи, если тот только закрывает её стадию; откат сам закрывает активные стадии SKIPPED. Тест `test_stale_task_closes_own_stage_after_rollback`.

**2. [🟡, закрыто автором `2f667ac`]** `worker/tasks/ocr.py:256-258` и аналоги во всех задачах. Откат во время последней попытки или мягкого лимита: `fail_stage` + `set_diagram_error` одним коммитом → отклонён → RUNNING навсегда. Закрыто тем, что откат закрывает стадии сам.

**3. [🟡, закрыто `54283d9`]** Откат и коммит задачи не были сериализованы (`app/api/rollback.py`, `app/api/cvat.py`, `app/api/frame.py`, `worker/utils/generation_guard.py`).
Сценарии на PostgreSQL 16: (А) откат сделал purge, ещё не закоммитил → задача поколения NULL добавила артефакт и `node_count=123` → оба пережили откат; (Б) откат прочитал стадии → задача `start_stage` → последняя попытка отклонена → RUNNING навсегда.
Правка: `lock_sheet()` (`SELECT … FOR UPDATE`) первым запросом во всех трёх точках увеличения поколения; сторож на каждом коммите читает номер под `FOR KEY SHARE`/`FOR UPDATE`. Номер по-прежнему увеличивается в Python (читается под замком с `populate_existing`). Тесты `tests/test_generation_serialization.py`; `race_pg_locked.py`: А и Б отклонены.

**4. [🟡, закрыто `632a24b`]** `worker/utils/generation_guard.py:136-223`. (С2) при `autoflush=True` закрытие своей стадии всегда отклонялось — RUNNING навсегда; (С4) «своя стадия» = любая стадия листа — устаревшая задача ставила FAILED на стадию нового поколения. (С3) flush между `fail_stage` и commit давал FAILED поверх SKIPPED.
Правка: «своя стадия» по `celery_task_id` задачи; номер и «уже закрыто» читаются в `no_autoflush`, слушатель `before_flush` запоминает закрытые строки. С трёх тестов `test_verify_gen_redteam.py` честно снят xfail.

**5. [🟡, закрыто `55b2776`]** `app/services/sheet_generation.py:108-109`. Сбой отзыва задачи логировался без uid листа и этапа. Теперь uid и причина в сообщении и `extra`.

**6. [🟡, осталось]** `worker/utils/generation_guard.py:162-179` (С1). Исключение «только закрытие своей стадии» не видит `db.connection().execute(...)` и `bulk_insert_mappings`/`bulk_save_objects`/`bulk_update_mappings`: чужая запись (например `node_count=77`, артефакт `GRAPH_CANVAS`) проходит вместе с закрытием стадии. Обратно: `db.execute(text("SELECT 1"))` перед `fail_stage` считается записью. В `worker/` и `modules/` таких вызовов сейчас нет — дыра скрытая. Два xfail в `test_verify_gen_redteam.py`.
Как чинить: закрывать стадию самим сторожем отдельной короткой сессией (`UPDATE processing_stages … WHERE id=:id AND status IN (PENDING,RUNNING)`), коммит задачи — строго отклоняемый.

**7. [🟡, осталось; регрессия правки 3]** `worker/utils/generation_guard.py:288-289` (+ `worker/utils/db_helpers.py:257-260`, `app/services/sheet_generation.py:110-111`, `app/api/frame.py:157-209`). Взаимный замок: репортер под-шага делает UPDATE строки стадии, затем на коммите ждёт `FOR KEY SHARE` листа; откат держит лист `FOR UPDATE` и на flush ждёт ту же строку стадии.
Сценарий: откат дольше `deadlock_timeout` (1 с) после замка — `/save` рамки копирует и пишет PNG под замком, `cvat reopen` ждёт брокер → PostgreSQL обрывает откат: 500 DeadlockDetected, лист `building_graph`, поколение не увеличено, стадия running, задача считает дальше; в `/save` `image.png` уже перезаписан без `ORIGINAL_CLEANED`. Тот же цикл даёт `db.flush()` удаления артефакта задачей (`ocr.py:225`, `graph.py:386`, `contours.py:427`, `skeleton.py:645`). До правки цикла не было. Подтверждение: `rv4_deadlock.py` на PG16 (пауза 2.5 с → откат упал DeadlockDetected).
Как чинить: единый порядок «лист → стадия» (репортер читает `read_generation(lock=KEY_SHARE)` до UPDATE, или сторож берёт замок листа в `after_begin`); повтор транзакции при DeadlockDetected в трёх эндпоинтах; в `/save` `lock_sheet` после файловых операций, прямо перед увеличением номера.

## Осталось (старое)
- **[старое]** `worker/utils/generation_guard.py:300-301` — `generation_header` из `app/` не вызывается: задача, поставленная из API до отката и стартовавшая после, несёт текущий номер и пишет на откаченный лист. Раскладку прикрыл `2f667ac`. Комментарий `app/api/cvat.py:573-575` для таких задач неверен. Чинить: `headers=generation_header(uid, diagram.generation)` во всех `send_task`/`apply_async` из API.
- На заметку: при раннем коммите задачи (до отката) `node_count` листа откат не сбрасывает — так и на базе.

## Проверено и чисто
- Тесты: `tests/test_generation_serialization.py` + `test_sheet_generation`, `test_rollback_running_stages`, `test_verify_gen_redteam`, `test_verify_gen_redteam_e2e`, `test_verify_gen_rollback_redispatch`, `test_frame_status_gate`, `test_rollback_endpoint`, `test_layout_dispatch_policy`, `test_rollback_stage_files`, `test_docs_match_code`, `test_worker/test_ocr_ready_after_merge` — 314 passed, 2 skipped, 5 xfailed.
- Настоящий воркер Celery (брокер в памяти): заголовок `pid_generation` доходит до дочерней задачи и повтора, устаревшие снимаются через Ignore.
- Обычный путь без зависаний (репортер под-шага не ждёт главную сессию той же задачи); при совпадении номера сторож ничего не отклоняет; без привязки задачи (процесс API) слушатели выходят сразу.
- Гейт `tools/suite_baseline.py --check --fast` на `55b2776`: совпадает с облачной базой `06e1e74` (см. оговорку про среду в `REVIEW_FABLE_ALL.md` ветки `road/sw-review`). Новых красных нет.

## Оговорки среды
Python 3.13, numpy 2.x (пин `<2` не ставится на 3.13), torch CPU с PyPI, нет libavoid. Гонки проверялись на временном PostgreSQL 16 синтетикой. Реальных листов и весов нет.

Одобрение агента ≠ одобрение Максима.
