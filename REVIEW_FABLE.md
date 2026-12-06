🔴 0 · 🟡 6 · старое 0

# Ревью Fable — ветка `road/sw-fd5`

Независимое ревью модели Fable (субагент). База `06e1e74`. Круги:
1. Полный дифф `a04a42f`.
2. Правки `a04a42f..0ce5fbc`.
3. Правка `0ce5fbc..89eb915`.

## Итог
Блокирующих нет. Найдено шесть 🟡 в инструменте выгрузки пар (`tools/pair_bench.py --export`). Пять из них исправлены: четыре в круге 1 и одно, найденное в круге 2, в круге 3. Шестое (R5) зависит от окружения и оставлено. Третий круг ревью замечаний не дал.

## Замечания и что сделано

**R1 [🟡, исправлено `7cf3605`]** `tools/pair_bench.py:1421` — пустой результат выгрузки затирал прошлую.
- Сценарий: в `out/` лежит прошлая выгрузка. Запуск `--storage <опечатка> --export out/` сносил `out/`, оставался только `index.json` с `sheets: []`, код возврата 2. То же было, когда все листы отсеяны.
- Теперь при пустом результате непустой `out` не трогается, код возврата по-прежнему 2.
- Тесты: `test_typo_in_storage_does_not_wipe_the_previous_export`, `test_all_sheets_dropped_does_not_wipe_the_previous_export`.

**R2 [🟡, исправлено `73a32a5`]** `tools/pair_bench.py:1176` — `inf` в поле класса YOLO роняло всю выгрузку.
- Причина: `int(float("inf"))` бросает `OverflowError`, а ловились только `(OSError, ValueError)`.
- Теперь inf/nan в любом из 5 полей делает слой битым (null + причина), соседние слои и листы выгружаются.
- Побочный эффект: inf/nan в координатах тоже считается битым слоем.
- Тест: `test_yolo_with_inf_class_is_broken_not_a_crash`.

**R3 [🟡, исправлено `37150fc`]** `tools/pair_bench.py:1234` — при наличии `image_raw.png` сам `image.png` не проверялся, а битый raw снимал исправный оригинал.
- Теперь `image.png` декодируется всегда.
- Отпечаток по raw снимается отдельной попыткой; если она не удалась, причина пишется в `broken["original.raw"]`.
- Тесты: `test_broken_raw_does_not_drop_a_good_original`, `test_truncated_original_is_broken_even_with_a_good_raw`.

**R4 [🟡, исправлено `0ce5fbc`, затем `89eb915`]** `tools/pair_bench.py:1224` — в `meta.json` попадал абсолютный путь машины.
- Круг 2 показал, что вырезание подстроки из `str(exc)` не работает, если путь экранирован через `%r`: Windows `C:\\…`, каталоги с `\` и кавычками.
- Теперь причину собирает код: тип исключения + `strerror` для OSError + путь слоя относительно каталога листа (`.as_posix()`).
- Тесты: `test_broken_reason_has_no_machine_paths`, `test_broken_reason_survives_paths_that_repr_escapes[st\\or|st'or"x]`, `test_broken_reason_on_windows_paths`.
- Сообщения не-OSError исключений (JSON, ValueError из `_check_layer`, SyntaxError PIL) оставлены: они строятся из содержимого файла, а не из пути. Фазз из 10 видов битых картинок и 4 видов битого текста дал 0 вхождений пути хранилища.

## Осталось
**R5 [🟡, не правилось]** `tools/pair_bench.py:969` — `--export` импортирует `app.models.diagram`, а вместе с ним `app/db/session.py`, который создаёт движки из `DATABASE_URL`.
- Сценарий: без драйвера под URL или с `sqlite:///…` получаем трейсбек после обработки листов (`ModuleNotFoundError: psycopg` или «asyncio extension requires an async driver»). Тесты это не ловят: их спасает подмена в `tests/conftest.py`.
- При пинах репозитория (SQLAlchemy 2.0.x + psycopg2 + asyncpg) и URL по умолчанию сценарий не воспроизводился.
- Как чинить: не импортировать `app.models`; держать порядок статусов в инструменте со сторожевым тестом на совпадение с `DiagramStatus`.

## Проверено и чисто
- Все 6 тестов круга 1 на `a04a42f` красные, на `0ce5fbc` зелёные.
- 3 теста круга 3 на `0ce5fbc` красные, на `89eb915` зелёные.
- Нормальные листы: `diff -r` выгрузок кодом `a04a42f` и `0ce5fbc` пуст (42 файла). Между `0ce5fbc` и `89eb915` отличается только формат причины в `meta.broken` у листа с битыми слоями.
- Тесты отчёта (`tests/test_pair_export.py`, `tests/test_pair_bench.py`, `tests/test_docs_match_code.py`): 94 passed, 2 skipped. Эталоны `tools/bench/*` не тронуты.
- Гейт `suite_baseline.py --check --fast` на `89eb915` совпадает с прогоном базы в той же облачной среде.
- Не проверено: запуск на настоящем Windows (сценарий покрыт тестом на `PureWindowsPath`).
