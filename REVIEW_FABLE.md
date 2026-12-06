править нечего

# Ревью Fable — ветка `road/sw-p44`

Независимое ревью модели Fable (субагент), координатор — облачная сессия-ревьюер роя. База `06e1e74`. Проверенная вершина: `d3ff157` (полный дифф).

## Итог
Блокирующих (🔴) и прочих замечаний со сценарием отказа нет.

## Проверено и чисто
- Тесты отчёта: `tests/test_skeleton_speed_equiv.py` — 55 passed; вместе с `test_mask_refinement.py` и `observability/test_skeleton_extension_substeps.py` — 63 passed; `observability/test_progress_model.py`, `test_worker/test_imports.py`, `test_rollback_stage_files.py`, `ui/test_stage_maps_invariant.py` — 66 passed.
- Блок П (фазз против базы, 0 расхождений): BFS и `trace_from_endpoint` — 400 сцен (2297 путей); `dilate_groups_tiled` — 300 случаев (тайлы 1..1024, диаметры 1–90); `min_channels`; `read_mask_gray` на PNG с gAMA/sRGB/eXIf/bKGD/tRNS/sBIT/pHYs; несовпадение размеров — False в обеих версиях; `bg_mask=None` — потребитель (`skeleton_extension/core.py:577`, `:1278`) ведёт себя как при пустой маске.
- Гейт `tools/suite_baseline.py --check --fast` на итоговой вершине: результат совпадает с прогоном базы `06e1e74` в том же облачном окружении (см. оговорку про среду в `REVIEW_FABLE_ALL.md` ветки `road/sw-review`). Новых красных нет.

## Заметка (без сценария отказа)
Отчёт заявляет «одно чтение/бинаризация оригинала за задачу», в диффе этого нет — в `worker/tasks/skeleton.py` только вынос `_build_background_node_mask`. Поправить формулировку SWARM_REPORT.md.

## Оговорки среды
Python 3.13, numpy 2.x (пин `<2` не ставится на 3.13), torch CPU с PyPI, нет libavoid. Реальных листов и весов нет — только синтетика и фикстуры `tests/`.

Одобрение агента ≠ одобрение Максима.
