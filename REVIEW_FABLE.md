🔴 2 · 🟡 2 · старое 0

# Ревью Fable — ветка `road/sw-vc4`

Независимое ревью модели Fable (субагент), координатор — облачная сессия-ревьюер роя. База `06e1e74`.
Проверенные вершины: `8f4d485` (круг 1; автор потом переписал историю), `d3b9a22` (правка + финальное ревью по полному диффу).

## Итог
Оба 🔴 и одно 🟡 закрыты (правкой ревью и автором). Остаётся одно 🟡 по документации.

## Замечания и что с ними сделано

**R1 [🔴, правило 6; исправлено `d3b9a22`]** `modules/graph/core/layout/spread.py:1129` (+ `worker/tasks/layout.py:249-250`). Правка штатного пути вне флага: при выключенной свёртке поведение изменилось, метрики стадии получили новые ключи.
Сценарий: `fold=""`, FOLD не задан, у ребра конец на несуществующий узел → база: KeyError в knee_pass, fail_stage; ветка: раскладка проходит, холст пишется. Метрики LAYOUT получали `"fold": null, "fold_failed": null`.
Правка: `spread.py` побайтно = база; ключи `fold*` в метриках только при запрошенной свёртке (`worker/tasks/layout.py:260`). Тест `tests/test_layout_fold.py::test_fold_off_dangling_edge_raises_like_base[None|none]`; авторский `test_worker/test_layout_fold_metrics.py::test_standard_path_metrics` переписан (закреплял нарушение). sha256 холста/stats/stages на 4 фикстурах = база при `fold=""` и `FOLD=none`.

**R2 [🔴, правило 5; закрыто автором `dafc5f2` + `416c963`]** `modules/graph/core/layout/__init__.py:247`. Отказ свёртки проглатывался с логом без uid листа. Сценарий: FOLD=vlsi_compact, KeyError внутри свёртки → лог без uid и этапа, при параллельных задачах лист не найти. Теперь WARNING с uid, именем свёртки и причиной (`worker/tasks/layout.py:190`); тест `test_fold_failure_is_in_metrics_and_log`.

**R3 [🟡; закрыто автором `44c5223`]** `modules/graph/core/layout/__init__.py:238`. `_fold_module()` вне try: неверный FOLD (`None`, `vlsi_compakt`, `a-b`) валил каждую задачу раскладки. Теперь под try → штатный путь + `fold_failed` + лог; тесты `test_missing_module_falls_back`, `test_invalid_fold_name_falls_back`.

## Осталось
- **R4 [🟡, документация]** Исходно `docs/AUTO_LAYOUT.md:625` утверждал, что у воркера в `docker-compose.yml` стоит `FOLD=${FOLD:-}`, а переменной не было. Автор добавил её в `dafc5f2` (`docker-compose.yml:173`). Отдельной проверки, что `FOLD=none` из `.env` хоста доходит до контейнера, в облаке не было (нет docker).
- **На заметку Максиму (правило 8):** новый эталон `EXPECT_FOLD` добавлен в том же коммите `dafc5f2`, что включение свёртки по умолчанию (`fold="vlsi_compact"`). Старые эталоны `tools/bench/*.json` и `EXPECT` не менялись, поэтому координатор не считает это нарушением, но эталон и код пришли вместе. Перед слиянием — сверить `EXPECT_FOLD` независимым прогоном.
- Включение свёртки по умолчанию меняет выход этапа раскладки на всех листах; `LAYOUT_CODE_VERSION` при этом не меняли (при `FOLD=none` выход = база). Решение о включении — за Максимом.

## Проверено и чисто
- Тесты: `test_layout_fold`, `test_worker/test_layout_fold_metrics`, `test_layout_smoke`, `test_valve_turn`, `test_layout_determinism`, `test_spread_axis_tie`, `test_spread_conn_in_valve` — 172 passed, 1 failed (`test_layout_smoke[std]`, straight_broken 16 — тот же красный у облачной базы; `[vc4]` зелёный).
- Фазз свёртки: 37 сценариев на 3 фикстурах — отказы уходят на штатный путь; `tools/layout_determinism.py --git-only --runs 6 --check` — exit 0.
- Гейт `tools/suite_baseline.py --check --fast` на `d3b9a22`: совпадает с облачной базой `06e1e74`; единственное отличие — имя того же средового красного `test_layout_smoke.py::test_invariants_not_worse_than_base` получило суффикс `[std]` (ветка параметризовала тест). Новых красных нет.

## Оговорки среды
Python 3.13, numpy 2.x (пин `<2` не ставится на 3.13), torch CPU с PyPI, нет libavoid. Реальных листов и весов нет — только синтетика и фикстуры `tests/`.

Одобрение агента ≠ одобрение Максима.
