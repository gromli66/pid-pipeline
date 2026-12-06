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
