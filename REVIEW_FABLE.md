🔴 0 · 🟡 4 · старое 2 — пересмотри подход (3 круга исчерпаны)

# Ревью Fable — ветка `road/sw-p43`

Независимое ревью модели Fable (субагент), координатор — облачная сессия-ревьюер роя. База `06e1e74`.
Проверенные вершины: круг 1 (полный дифф), `bcea82d` (круг 2), `aa21e9a` (круг 3) и разбор гейта на `aa21e9a`.

## Итог
Блокирующих (🔴) нет. Найдено четыре 🟡: три исправлены правками ревью, четвёртое и замечание по CI остались. Все 3 круга правок исчерпаны, четвёртого нет — **пересмотри подход** к проверке побайтности в CI и к лимиту PIL в тестах.
Гейт на `aa21e9a` **не совпадает с облачной базой**: два новых красных (см. R5).

## Замечания и что с ними сделано

**R1 [🟡, исправлено `309c476`]** `app/services/storage.py:92`. `except Exception` был сужен до `(OSError, ValueError, DecompressionBombError)`, а PIL на битом содержимом бросает и другие типы.
Сценарий: `reupload-original` с повреждённым AVIF/DDS/SPIDER под видом `x.png` → RuntimeError/NotImplementedError/AttributeError → 500; `original/image.png` уже перезаписан, `db.commit()` не выполнен. В базе: размеры None, статус UPLOADED, 200.
Правка: снова ловится любое исключение PIL, с логом и контекстом; тест `test_storage_corrupt_image_any_pil_error_logged`.

**R2 [🟡, исправлено `bcea82d`]** `modules/pil_limits.py:19`. Лимит PIL был снят полностью (None).
Сценарий: PNG 100000×100000 1-бит сплошной фон (единицы МБ) → `Image.open` проходит, `im.save` декодирует ~10 Гп → OOM процесса API. В базе — `DecompressionBombError` → `InvalidUploadError`.
Правка: потолок 16000² (`apply_pil_pixel_limit()`); в чистом процессе после импорта app/worker/modules PNG 100000² отклоняется, 16000² открывается.

**R3 [🟡, исправлено `aa21e9a`]** `tests/test_graph_builder_lazy.py:153`. Эталоны md5 были сняты в другой среде: в среде гейта их не даёт и код базы → 4 ложных красных при побайтно равном выходе.
Правка: тест собирает `06e1e74` через `git archive` и сравнивает с HEAD в той же среде; подмены `_px+1`, `labeled_nodes+1`, `centroid+1e-9` ловятся.

**R4 [🟡, осталось]** `tests/test_graph_builder_lazy.py:193` (+ `.github/workflows/tests.yml:72`). В CI `actions/checkout@v4` без `fetch-depth` клонирует на глубину 1 → коммита `06e1e74` нет → 8 тестов побайтности skip → CI зелёный при сломанной побайтности (до `aa21e9a` они исполнялись). Побочно `tools/suite_baseline.py:671` (`skip_conversion_suspected`) может уронить гейт.
Как чинить: `fetch-depth: 0` у checkout в `tests.yml` (или шаг `git fetch --depth=1 origin 06e1e74225dcd282a8893106c8afe3aee676a237`); в CI превращать этот skip в провал.

**R5 [🟡, осталось; найдено гейтом]** `tests/test_pil_limit_global.py:60`, `:276`. Новые тесты читают глобальный `Image.MAX_IMAGE_PIXELS`, а в том же процессе раньше его сбрасывают в None `tools/napravlenie_audit.py:194` (через `tests/test_napravlenie_audit.py`) и `tools/pair_bench.py:265` (через `tests/test_pair_bench.py`).
Сценарий: не-UI часть гейта одним процессом → после `test_napravlenie_audit.py` лимит None → `test_load_binary_mask_large_header_not_bomb` (None ≠ 16000²) и `test_storage_png_bomb_dimensions_none_logged` («бомба» 100000² открылась) красные. Отдельно файл зелёный (21 passed); пары `test_napravlenie_audit.py`+`test_pil_limit_global.py` и `test_pair_bench.py`+`test_pil_limit_global.py` дают 2 failed.
В бою (API, воркер, клиент) лимит не теряется: эти сбросы там не исполняются. Но инвариант ветки «единый потолок на процесс независимо от порядка импортов» неверен.
Как чинить: в обоих `tools/` заменить `Image.MAX_IMAGE_PIXELS = None` на `apply_pil_pixel_limit()`; в `tests/test_pil_limit_global.py` — autouse-фикстура, ставящая потолок перед каждым тестом и восстанавливающая после.

## Осталось (старое, ветка не вносит)
- **[старое, правило 3]** `app/api/diagrams.py:552` — `diagram.status = DiagramStatus.UPLOADED` инлайном в `reupload_original`; есть в базе.
- **[старое]** `modules/ocr/utils.py:20` — `Image.MAX_IMAGE_PIXELS = None` на уровне модуля (есть в базе), опровергает докстринг `modules/pil_limits.py:15-17`. Импортёр только мёртвый `modules/ocr/paddle_recognize.py:23`; сработает, как только модуль импортируют в воркере. Чинить: удалить строку.

## Проверено и чисто
- Тесты отчёта: `test_graph_slices`, `test_pil_limit_global`, `test_graph_builder_lazy`, `test_graph_redteam_p43` — существуют, зелёные по отдельности (`test_graph_builder_lazy` — 14 passed).
- Блок П: `GraphBuilder.build`+save `06e1e74` vs HEAD в одной среде (`tools/graph_build_parity.py`): quick 39/39 побайтно, redteam 19/19, big 1 из 2 (5000×5200, 5716 узлов, база 397 с, ветка 82 с; второй остановлен по времени). Фазз 600 синтетических листов по `preprocess_bridges`/`prepare_tracing_data`/`trace_edges_v3` — 0 расхождений; `flag_connector_clusters`, `merge_straight_chains` — 1500 наборов, 0 расхождений.
- Гейт `tools/suite_baseline.py --check --fast` на `aa21e9a`: отличия от облачной базы `06e1e74` — ровно два красных из R5; остальное совпадает (см. оговорку про среду в `REVIEW_FABLE_ALL.md` ветки `road/sw-review`).
- `SWARM_REPORT.md` не обновлён после второго захода (`builder.py` «не тронуто», тесты второго захода не названы).

## Оговорки среды
Python 3.13, numpy 2.x (пин `<2` не ставится на 3.13), torch CPU с PyPI, нет libavoid. Реальных листов и весов нет — только синтетика и фикстуры `tests/`.

Одобрение агента ≠ одобрение Максима.
