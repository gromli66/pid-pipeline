# DATA_FORMATS.md — Форматы данных P&ID Pipeline

**Аудитория:** DEV / ML
**Версия:** 1.6
**Обновлено:** 2026-08-26
**Связанные документы:** [ARCHITECTURE.md](ARCHITECTURE.md), [STATUS_MACHINE.md](STATUS_MACHINE.md), [MODULES.md](MODULES.md)

---

## Содержание

1. [Координатные системы](#1-координатные-системы)
2. [COCO format](#2-coco-format)
3. [Graph format](#3-graph-format)
4. [Contours format](#4-contours-format)
5. [OCR format](#5-ocr-format)
6. [FXML output](#6-fxml-output)
7. [Image артефакты](#7-image-артефакты)

---

## 1. Координатные системы

В pipeline используются **четыре разных формата координат**. Несоблюдение формата — частый источник багов.

| Формат | Порядок | Используется в | Пример |
|--------|---------|----------------|--------|
| **centroid** | `[y, x]` (row, col) | graph nodes, skeleton | `[450, 320]` |
| **bbox (graph)** | `[x1, y1, x2, y2]` | graph nodes | `[100, 200, 300, 400]` |
| **bbox (COCO)** | `[x, y, w, h]` | COCO annotations | `[100, 200, 200, 200]` |
| **segmentation** | flat `[x1, y1, x2, y2, ...]` | graph nodes, contours | `[100, 200, 150, 210, ...]` |
| **source_point / target_point** | `[y, x]` (row, col) | graph edges | `[450, 320]` |
| **waypoints** | `[[y, x], [y, x], ...]` | graph edges | `[[100, 200], [100, 300]]` |

**Важно:** `centroid`, `source_point`, `target_point`, `waypoints` — формат `[y, x]` (row, col). `bbox` и `segmentation` — формат `[x, ...]` (col first). Это историческое соглашение, унаследованное от OpenCV (row-first) и COCO (col-first).

---

## 2. COCO format

Файлы: `coco_predicted.json` (после YOLO), `coco_validated.json` (после CVAT). Стандартный COCO формат.

### Структура

```json
{
  "images": [
    {
      "id": 1,
      "file_name": "image.png",
      "width": 6000,
      "height": 4200
    }
  ],
  "categories": [
    {"id": 1, "name": "armatura_ruchn"},
    {"id": 2, "name": "klapan_obratn"},
    {"id": 3, "name": "regulator_ruchn"},
    {"id": 4, "name": "armatura_electro"}
  ],
  "annotations": [
    {
      "id": 1,
      "image_id": 1,
      "category_id": 1,
      "bbox": [1200, 850, 180, 160],
      "area": 28800,
      "segmentation": [[1200, 850, 1380, 850, 1380, 1010, 1200, 1010]],
      "iscrowd": 0,
      "score": 0.92
    }
  ]
}
```

### Поля annotation

| Поле | Тип | Обязательное | Описание |
|------|-----|-------------|----------|
| `id` | int | ✅ | Уникальный ID аннотации (ann_id). Ключ связи с graph node и contour |
| `image_id` | int | ✅ | Ссылка на `images[].id` |
| `category_id` | int | ✅ | Ссылка на `categories[].id`. **1-based**: `class_id = category_id - 1` |
| `bbox` | `[x, y, w, h]` | ✅ | Bounding box в формате COCO |
| `area` | float | ✅ | Площадь аннотации (пикселей) |
| `segmentation` | `[[x1, y1, ...]]` | ✅ | Список полигонов (обычно один) |
| `iscrowd` | int | ✅ | Всегда `0` |
| `score` | float | — | Confidence YOLO (только в `coco_predicted.json`) |

**Особые категории:** `truba` (трубопровод) и `annotation` (текстовые подписи) исключаются при генерации `node_mask` и при SAM2 inference — они не являются узлами оборудования. Отбор идёт **по имени класса**, поэтому имена в `categories` обязаны быть каноническими английскими.

**Категории в `coco_validated.json` всегда канонические:** 42 записи, id 1..42 в порядке `classes:` из `thermohydraulics.yaml`, имена английские. Это гарантирует `denormalize_coco_labels()` (`app/api/cvat.py`) — CVAT сам нумерует категории позицией метки в проекте и, начиная с русских меток, отдаёт другие имена и номера. См. [CVAT.md §7](CVAT.md).

---

## 3. Graph format

Файлы: `graph.json` (автоматический), `graph_validated.json` (после валидации). Формат: NetworkX node-link. Холст «Ручной правки» — `graph/graph_canvas.json` (и его локальные сейвы `graph_edited*.json`) — тот же node-link в системе холста 1920x1080 плюс ключи пинов у рёбер (см. «Пины входа» ниже) и служебные метки в `graph.canvas_transform` (см. «Метки холста» ниже).

### Верхний уровень

```json
{
  "directed": false,
  "multigraph": false,
  "graph": {},
  "nodes": [ ... ],
  "links": [ ... ]
}
```

**Ревизия `graph_validated.json`** (`graph_revision`, целое; нет поля — 0). Поднимает её только одна точка записи — `app/services/graph_store.py` (файловый замок `<файл>.lock` + атомарная запись): `POST /validation/{uid}/graph/save`, `POST /ocr/{uid}/binding/apply` и слияние OCR воркера. Клиент берёт ревизию из скачанного графа и возвращает её заголовком `If-Match`; изменившийся граф — 409 (см. [API.md](API.md)). Номер ревизии уникален на всю папку `graph/` листа (счётчики `<файл>.rev` переживают откат, новая ревизия выдаётся выше наибольшего из них) — ревизия `graph_validated` прошлого поколения не совпадёт с ревизией `graph.json` новой сборки. Чтение — `modules/graph/core/graph_revision.py` (общее для сервера и клиента). **Ревизия структуры** (`graph_struct_revision`; нет поля — `graph_revision`) — номер последней записи графа целиком; слияние OCR и `binding/apply` правят только текстовый слой и её не поднимают. Графовые вкладки, которые текст не правят, сверяются с ней (`keep_text_layer`), и слияние OCR под открытой вкладкой «Контуры» не запирает сохранение контуров.

**Текстовый слой (привязка v3, `modules/graph/core/text_binding.py`).** `text_blocks[]` — `{id, bbox:[x1,y1,x2,y2], text, confidence, source, merged_into}`; служебные поля: `deleted: {by: ocr|operator, run}` (надгробие), `edited: true` (оператор поправил текст/рамку или слил блоки — жест двери или расхождение со снимком при загрузке; повторный OCR такой блок не перезаписывает и не хоронит). `bindings[]` — `{block_id, node_id|edge_key, kind, text, origin: auto|operator}`. Заголовок `text_binding: {version: 3, ocr_run, ocr_sha, attention?}`; `attention: [{block_id, text, reason: "not_confirmed", absorbed: [тексты]}]` — подписи оператора, которых последний прогон не подтвердил (сохранены как были; вкладка привязки показывает их при открытии и снимает после сохранения). Служебные поля в хеш текста холста не входят.

**Одно ребро на пару узлов** (решение Р7, `modules/graph/core/parallel_edges.py`): между двумя узлами не больше одного ребра, кроме пар, где один из узлов класса `unknow`. Дубль (точки прикрепления ближе 8 px к оставленному ребру с обеих сторон) удаляется; настоящая вторая труба — цепочка из двух рёбер через узел `connector` `parconn_N` степени 2 (все поля ребра, в том числе Ду, в обеих половинах; исходный id остаётся у половины со стороны source, вторая получает `edge_<max+1>`). У пар с `unknow` дубль не удаляется, лишнее ребро только рассекается. Нормализуют сервер (`builder.build` → `graph.json`) и `canvas_input.to_canvas` (новый холст со старого `graph_validated`). В старых `graph_validated.json` и холстах кратные рёбра возможны до пересборки.

### Node (узел)

```json
{
  "id": "node_5",
  "type": "equipment",
  "centroid": [1250, 3400],
  "area": 28800,
  "bbox": [3310, 1170, 3490, 1330],
  "degree": 2,
  "class_id": 0,
  "class_name": "armatura_ruchn",
  "yolo_idx": 5,
  "ann_idx": 42,
  "segmentation": [3310, 1170, 3490, 1170, 3490, 1330, 3310, 1330],
  "kks_full": "10LAA01AA101"
}
```

| Поле | Тип | Обязательное | Описание |
|------|-----|-------------|----------|
| `id` | string | ✅ | Уникальный ID (`node_N` или `junction_N`) |
| `type` | string | ✅ | `"equipment"`, `"junction"`, `"bridge"` |
| `centroid` | `[y, x]` | ✅ | Центр узла (row, col). ⚠ На ХОЛСТЕ у клапана (скин `ValveControl`) это точка **талии** на линии трубы, а не центр рамки: бокс сдвинут на долю `SKIN_CONTACT_OFFSET` (`pretransform.apply_fixed_sizes`, 2026-09-22; доли сняты JavaFX-рендером на рабочем размере `FIXED_SIZES` — `tools/skin_waist_probe.py`, Р6 2026-09-28; доля знаковая: у klapan_obratn_seroprivod талия ВЫШЕ центра рамки, бокс ниже трубы) — по центроидам ведут ряды раскладки, раздвигание, судьи и посадка, поэтому талия держится на трубе сама (на старом холсте без метки `attach_model` — центр рамки, как в deploy 238fe6b). То же у клапана, созданного, изменённого «Размерами»/оверлеем или вставленного в «Ручной правке» холста: там же ставится `_axis` (по рамке, сверенной с рамкой сервера класса: у armatura_seroprivod 28×42 — `H`), а новому клапану — `_axis_free: true` (ось ещё не закреплена первым ребром; у predohran не ставится; сервер поле не читает). Первое ребро снимает `_axis_free`; пришедшее поперёк оси ещё и поворачивает клапан (`_axis` меняется, рамка w↔h вокруг талии; повёрнутая рамка задевает соседей — поворота нет, `_axis` прежний) и сдвигает его талией на трубу, если сдвинутая рамка не задевает соседей (Р3). Раскладка сервера так же поворачивает клапан степени 1 (по рёбрам) с трубой поперёк оси — `_axis` на холсте может отличаться от оси растра (`layout/valve_turn`, Р5) |
| `area` | int | ✅ | Площадь в пикселях |
| `bbox` | `[x1, y1, x2, y2]` | ✅ | Bounding box (graph format, НЕ COCO) |
| `degree` | int | ✅ | Степень узла (количество рёбер) |
| `class_id` | int | — | ID категории из COCO |
| `class_name` | string | — | Имя категории из COCO |
| `yolo_idx` | int | — | Индекс в предсказаниях YOLO |
| `ann_idx` | int | — | COCO annotation ID (ключ связи с contours) |
| `segmentation` | `[x1, y1, ...]` | — | Полигон контура (flat list, из SAM2 или legacy) |
| `kks_full` | string | — | Полный KKS-код оборудования (после OCR binding) |

### Link (ребро)

```json
{
  "id": "edge_12",
  "source": "node_5",
  "target": "node_8",
  "source_point": [1250, 3490],
  "target_point": [1400, 3490],
  "length": 150.0,
  "is_terminal": false,
  "color": null,
  "straight_line_distance": 150.0,
  "waypoints": [[1250, 3490], [1400, 3490]],
  "diameter_text": "Dv50",
  "diameter_value": 50
}
```

| Поле | Тип | Обязательное | Описание |
|------|-----|-------------|----------|
| `id` | string | ✅ | Уникальный ID ребра |
| `source` | string | ✅ | ID узла-источника (пара `source`–`target` уникальна, кроме пар с `unknow` — см. «Одно ребро на пару узлов») |
| `target` | string | ✅ | ID узла-цели (null для terminal → ребро пропускается в export) |
| `source_point` | `[y, x]` | — | Точка контакта с source узлом (row, col) |
| `target_point` | `[y, x]` | — | Точка контакта с target узлом (row, col) |
| `length` | float | ✅ | Длина ребра (пиксели) |
| `is_terminal` | bool | ✅ | Терминальное ребро (конец трубопровода) |
| `color` | string/null | — | Цвет (для bridge-рёбер) |
| `straight_line_distance` | float | — | Расстояние по прямой |
| `waypoints` | `[[y, x], ...]` | — | Промежуточные точки (для L-routing в UI) |
| `diameter_text` | string | — | Текст диаметра (`"Dv50"`, `"Dn100"`) — после OCR binding |
| `diameter_value` | float | — | Числовое значение диаметра (для FXML strokeWidth) |

### Пины входа (только холст «Ручной правки»)

Модель «пин на ребре» (2026-08-03): единственное персистентное намерение оператора — пин входа. Встречается только в файлах холста (`graph/graph_canvas.json`, локальные сейвы `graph_edited*.json`).

| Поле | Тип | Описание |
|------|-----|----------|
| `pin_source` | `{"dx": float, "dy": float}` | Пин конца source: локальное смещение **(x, y)** от центроида узла-источника |
| `pin_target` | `{"dx": float, "dy": float}` | Пин конца target: то же для узла-цели |

Смещение едет с узлом и масштабируется при resize (`rescale_edge_pins`); на коннекторном конце пин запрещён (конец коннектора — всегда центроид). Посадка сажает конец в пин первее всего (`seat_end`); API — `modules/graph/core/ports.py`, секция «пины на ребре». Пины не входят в sha-проекцию холста (`graph_projection_sha`) и не экспортируются в FXML. `waypoints` в холсте — кэш последнего расчёта маршрута, не намерение.

**Метка `_slack`** (`1 | 2`, только холст): вынужденная прямая сервера — ступеньке в талию не нашлось места у роутера, и страховка `seating.straighten_unrouted` выпрямила ребро (1 — уступила середина грани, 2 — и порт клапана). Повторная посадка при открытии держит такое ребро прямым, в слоты грани оно не входит (`seating._face_groups`); вне sha-проекции. Жизненный цикл: ставит сервер; открытие и запись без жестов метку сохраняют; жест «Ручной правки», пересчитавший ребро (перенос узла или конца, «Размеры», угловой оверлей, «Оптимизировать», цикл стороны, ход сглаживания, вставка копии), её снимает — геометрия теперь редактора (по модели, `_waist_model()`; в растре не трогается); Ctrl+Z/Ctrl+Y возвращают и снимают её вместе с геометрией (`ResizeNodeCommand.ROUTE_KEYS`, `DragNodeCommand`, `OptimizeEdgeCommand`, снимки). Откат гейта «не хуже входа» к прямой сервера возвращает и метку — иначе открытие посадило бы порт в талию и развалило прямую в косую. Перезапуск раскладки снимает метку прошлого прогона (`layout/__init__.py`).

**Легаси до 2026-08-03** (мигрируются в пины один раз при открытии вкладки, `ui/tabs/base_graph_tab.py::_reseat_canvas_endpoints`): `edge["_manual_route"]`, `edge["_auto_route"]`, `node["_ports"]`. Серверная подпись `_auto_route` (`layout/avoid_router.py`) продолжает писаться в свежих холстах, но редактор её не читает и стирает.

### Метки холста (`graph.canvas_transform`)

Только в файлах холста. Геометрию кладёт `pretransform`, метки свежести — `modules/graph/core/canvas_state.py` и `contours_merge.py`:

| Ключ | Кто пишет | Описание |
|------|-----------|----------|
| `s`, `offx`, `offy`, `orig_image_size`, `canvas` | `pretransform` | Трансформ растр → холст 1920x1080 (обратный путь нужен OCR-распознаванию) |
| `source_sha` | `canvas_state.stamp` | Sha-проекция `graph_validated`, из которого собран холст; расхождение = холст устарел, пересборка с нуля |
| `layout_version` | `canvas_state.stamp` | Версия алгоритма раскладки (вида `1+fs…`) |
| `layout_applied` | `canvas_state.stamp` | `true` — продукт авто-раскладки; `false` — UI-фолбэк без неё |
| `operator_saved` | сервер, POST canvas/save | Оператор сохранял холст руками — раскладка не имеет права его затереть |
| `text_imported_sha`, `text_edited` | `text_import` / `canvas_state.stamp` | Свежесть зеркала подписей из `graph_validated` |
| `attach_model` | `canvas_state.stamp` | Модель точек прикрепления (`contact.ATTACH_MODEL`, сейчас `waist-1`; Р1, 2026-09-28): холст собран сервером по модели (порт-талия клапана, центроид клапана — талия, выгрузка без поправки). **Нет ключа — старый холст**: живёт по правилам deploy 238fe6b, пока его не пересоберёт сервер — открытие каноном (`seat_edge_endpoints(legacy=True)`: без слотов, порты в середине граней, старая рамка скина — letterbox), выгрузка `canvas_to_fxml` со старой поправкой контрола по замороженной `SKIN_CONTACT_OFFSET_LEGACY`. С меткой открытие сажает по модели вместе с осевыми входами клапана степени 1–2 (Р5: `seat_edge_endpoints` с `axial = not legacy` и гейтом «не хуже входа» — сдвинутое правилом в косую ребро сажается без правила; план граней фильтрует миграции открытия); без метки осевого правила нет. `to_canvas` метку не ставит. В `is_stale`, sha-проекцию и `layout_version` не входит: старый холст от её отсутствия не устаревает. Таблица талий — СВОЕЙ метки: реестр `contact.WAIST_TABLES` {метка: таблица}, запись не правится никогда — новый замер = новая запись и новая метка (сторож `tests/test_attach_mark.py`: sha каждой записи и правил клапанов заморожены); холст прежней известной метки идёт по её таблице (ключ узла `_attach_table`), метка вне реестра (клиент старше сервера) — текущая таблица и предупреждение в лог. До `contact.face_refs` признаки доходят производными ключами узла `_attach_legacy` / `_attach_table` (`contact.apply_attach_mode`), в файл ключи не пишутся (`strip_attach_mode`, `GraphDataModel.save`). Решение и порядок выката — `docs/ADR/009-attach-model-mark.md` |
| `contours_merged_sha` | `contours_merge.stamp_contours` | Sha-проекция выбранных SAM2-контуров (bbox + `polygon_validated`, канон `canvas_state._canon`), влитых при сборке холста (2026-08-03) |

`contours_merged_sha` — контурная свежесть отдельно от геометрической: контуры — единственный вход холста, не покрытый `source_sha` (сама sha-проекция включает `segmentation`, поэтому влив идёт строго в копию графа, а штамп считается от исходного `graph_validated`). Если оператор переиграл контуры после сборки, `contours_are_stale` объявляет холст устаревшим: диспетчер (`app/services/layout_dispatch.py`) перезапускает раскладку, UI пересобирает холст фолбэком. Холст без метки (собран до механизма) устаревает только когда выбранные контуры существуют.

---

## 4. Contours format

Файлы: `contours_auto.json` (SAM2), `contours_validated.json` (после редактирования). Генерируется `worker/tasks/contours.py`.

### Верхний уровень

```json
{
  "version": "1.0",
  "diagram_uid": "a1b2c3d4-...",
  "nodes": [ ... ],
  "stats": {
    "total": 134,
    "eligible": 134,
    "auto": 130,
    "manual_review": 4,
    "skipped": 0,
    "mean_confidence": 0.96
  }
}
```

### Node (контур)

```json
{
  "ann_id": 42,
  "category_id": 0,
  "class_name": "armatura_ruchn",
  "bbox": [1200, 850, 180, 160],
  "polygon_auto": [1205, 855, 1375, 855, 1378, 1005, ...],
  "polygon_validated": null,
  "confidence": 0.97,
  "status": "auto",
  "was_edited": false,
  "n_points": 12,
  "K": 0.85
}
```

| Поле | Тип | Обязательное | Описание |
|------|-----|-------------|----------|
| `ann_id` | int | ✅ | COCO annotation ID — ключ связи с graph node |
| `category_id` | int | ✅ | COCO category ID |
| `class_name` | string | ✅ | Имя класса |
| `bbox` | `[x, y, w, h]` | ✅ | COCO-формат bbox |
| `polygon_auto` | `[x1, y1, ...]` | ✅ | Автоматический полигон (SAM2 + smart snap), flat list |
| `polygon_validated` | `[x1, y1, ...]` / null | ✅ | Полигон после ручной правки (null если не редактировался) |
| `confidence` | float | ✅ | SAM2 confidence (0..1) |
| `status` | string | ✅ | `"auto"` (confidence ≥ threshold) или `"manual_review"` |
| `was_edited` | bool | ✅ | Был ли отредактирован оператором |
| `n_points` | int | — | Количество вершин полигона |
| `K` | float | — | Adaptive K — коэффициент кропа (зависит от размера bbox) |

### Stats

| Поле | Тип | Описание |
|------|-----|----------|
| `total` | int | Общее число обработанных аннотаций |
| `eligible` | int | Число аннотаций, подходящих для SAM2 (без skip_classes) |
| `auto` | int | Автоматически принятых (confidence ≥ threshold) |
| `manual_review` | int | Требующих ручной проверки |
| `skipped` | int | Пропущенных (skip_classes) |
| `mean_confidence` | float | Средняя confidence |

### Связь с графом

Прямой ссылки узел → контур в данных нет; влив — по IoU bounding box (bbox графа `[x1, y1, x2, y2]` против COCO-bbox контура `[x, y, w, h]`, порог IoU > 0.5), только для equipment-узлов и только `polygon_validated` (выбранные оператором; `polygon_auto` не применяется — иначе SAM2-контур лёг бы и на невыбранные узлы). Полигон пишется в `node["segmentation"]` flat-списком. Два момента влива:

1. **При построении холста** (2026-08-03, `modules/graph/core/contours_merge.py`) — в задаче раскладки (`worker/tasks/layout.py`, до `to_canvas`) и в UI-фолбэке пересборки (`ui/tabs/base_graph_tab.py::_pretransform_to_canvas`, до `pretransform`). Влив в координатах растра, дальше полигон масштабируется вместе с графом; свежесть — метка `contours_merged_sha` (см. §3 «Метки холста»). Скиновым классам влив безвреден: `apply_fixed_sizes` контур снимает.
2. **При генерации FXML** (`task_generate_fxml`) — только для не-canvas входа (`graph_validated.json` в пикселях растра). Для холста этот влив пропускается целиком: контуры уже в нём, а склейка «px растра против холста 1920x1080» давала IoU≈0 и молча теряла полигоны (причина переноса влива на построение холста).

---

## 5. OCR format

### ocr_result.json

Результат `run_ocr_pipeline()`. Содержит два списка блоков: `target` (основные: KKS, диаметры) и `secondary` (прочие тексты).

```json
{
  "target": [
    {
      "text": "10LAA01AA101",
      "bbox": [1200, 850, 1380, 880],
      "confidence": 0.95,
      "class": "kks",
      "source": "surya_pass1"
    },
    {
      "text": "Dv50",
      "bbox": [2100, 900, 2200, 930],
      "confidence": 0.88,
      "class": "diameter",
      "source": "surya_pass2"
    }
  ],
  "secondary": [
    {
      "text": "Линия подпитки",
      "bbox": [3000, 100, 3400, 130],
      "confidence": 0.91,
      "class": "other",
      "source": "surya_pass1"
    }
  ]
}
```

| Поле | Тип | Описание |
|------|-----|----------|
| `text` | string | Распознанный текст |
| `bbox` | `[x1, y1, x2, y2]` | Bounding box текста |
| `confidence` | float | Confidence распознавания |
| `class` | string | Классификация: `"kks"`, `"diameter"`, `"other"`, `"noise"` |
| `source` | string | Источник: `"surya_pass1"`, `"surya_pass2"`, `"surya_pass3"`, `"paddle"` |

### ocr_binding.json

Результат привязки текста к узлам/рёбрам графа (автоматической или ручной).

```json
{
  "node_bindings": [
    {
      "node_id": "node_5",
      "kks_full": "10LAA01AA101",
      "kks_block": "10",
      "kks_system": "LAA",
      "kks_fn": "01",
      "kks_unit": "AA101",
      "confidence": 0.95,
      "source": "auto"
    }
  ],
  "edge_bindings": [
    {
      "edge_id": "edge_12",
      "diameter_text": "Dv50",
      "diameter_value": 50,
      "confidence": 0.88,
      "source": "auto"
    }
  ]
}
```

### ocr_validation.json

Результат ручной валидации OCR оператором. Формат аналогичен `ocr_binding.json` с добавлением полей `validated_by`, `validated_at`, правок оператора.

---

## 6. FXML output

Файл: `fxml/diagram.fxml`. FXML — XML-формат JavaFX, используемый в САПР. Содержит визуальные элементы: контролы оборудования (со скинами), полигоны (для элементов без скинов), линии соединений.

Два конвертера (выбирает `task_generate_fxml` по признаку `is_canvas`: есть `graph.canvas_transform`, либо `image_size == [1080, 1920]` у холстов до его появления):

| Путь | Модуль | Вход |
|------|--------|------|
| **1:1-экспорт холста** (WYSIWYG, 2026-08-03) | `modules/canvas_to_fxml.py` (`generate_canvas_fxml`) | `graph/graph_canvas.json` — холст «Ручной правки» 1920x1080 |
| **Пересборка сцены** (старый путь) | `modules/graph_to_fxml.py` (`generate_fxml`) | `graph_validated.json` в пикселях растра; поддерживает `page_size` A0–A4 и `1920x1080` + `tools/fxml_standardize.py` |

Подсекции ниже («Маппинг», «Атрибуты контрола», «Линии», «Масштабирование») описывают **старый путь**; семантика скинов/каскада у 1:1-экспорта та же, отличия перечислены в подразделе «1:1-экспорт холста».

### Маппинг graph → FXML

4 ветки выбора FXML-элемента для каждого узла графа (проверяются последовательно):

| Graph node | FXML элемент | Критерий |
|-----------|-------------|----------|
| `class_name` в `CLASS_NAME_TO_SKIN` | `<ValveControl>`, `<PumpControl>`, `<HeaterControl>` и т.д. | Скин найден |
| `node["contours_all"]` присутствует | Множественные `<Polygon>` из contour_extractor | Для drossel/voronka — несколько полигонов на один узел |
| `node["segmentation"]` присутствует | `<Polygon>` из `node["segmentation"]` | Один полигон контура |
| Нет скина, нет segmentation | `<Rectangle>` по bbox | Fallback |

`SKIP_CLASS_NAMES` = `{'connector', 'voronka', 'annotation', 'truba', 'background'}` — классы, для которых `get_skin_info()` возвращает `None`. Это не «элементы без скина», а структурные / служебные узлы графа (коннекторы, аннотации, трубы-как-узлы). Для них branching идёт по `contours_all` → `segmentation` → `Rectangle`.

### Атрибуты контрола

| Атрибут | Источник |
|---------|---------|
| `layoutX`, `layoutY` | `bbox[0]`, `bbox[1]` (масштабированные) |
| `prefWidth`, `prefHeight` | `bbox[2]-bbox[0]`, `bbox[3]-bbox[1]` |
| `skinType` | `CLASS_NAME_TO_SKIN[class_name][1]` |
| `kks` | `node["kks_full"]` |
| `kksVisible` | `"true"` если `kks_full` присутствует |
| `kksFontSize` | `TEXT_STYLES['kks'].size` = **18.0** — константа, одна на оба пути выгрузки (было `min(w,h)*0.35` с ограничениями; см. §«Подписи: одна таблица стилей») |
| `orientation` | `"HORIZONTAL"` / `"VERTICAL"` по соотношению сторон |

### Линии (рёбра)

Каждое ребро → `<Line>` или `<Polyline>` (если есть waypoints). Атрибуты: `startX/Y`, `endX/Y`, `strokeWidth` (масштабируется по `diameter_value`), `stroke="#333333"`.

### Масштабирование

При указании page_size (A3, A4 и т.д.) координаты масштабируются из пиксельных в миллиметры: `graph_scale = target_mm / image_pixels`.

### 1:1-экспорт холста (`generate_canvas_fxml`)

Конвертер — сериализатор холста, не пересборщик сцены: FXML повторяет то, что оператор видел в «Ручной правке». Отличия от старого пути:

- **Identity-геометрия:** координаты и размеры строго из bbox холста, посаженных концов и `waypoints`; без растяжки скина между точками подключения, без масштабов и без `fxml_standardize`.
- **Ось/orientation** — каскад: направление классификатора (`nasos`, `rashodomernaya_shaiba`) > `node["_axis"]` холста > стороны подключения рёбер > пропорции bbox; `REVERSE_VERTICAL_CLASSES` в вертикали → `VERTICAL_REVERSE`.
- **Датчики** всегда `HORIZONTAL` и в родном размере холста 30x30 (без ужатия /3); авто-датчик расхода у шайбы без датчика — тот же размер (`FIXED_SIZES['datchik']`).
- **Поправки талии НЕТ** (снята 2026-09-22, решение заказчика «порт выверенный, если скин есть»): труба приходит в талию ещё на холсте — конец сидит в выверенном порту клапана (`modules/graph/core/contact.py::face_refs`, доли `SKIN_CONTACT_OFFSET`), а бокс поставлен так, что талия лежит на линии трубы (`pretransform.apply_fixed_sizes`). Выгрузка снова пиксельно 1:1 с холстом. Исключение — старый холст без метки `attach_model` (§3 «Метки холста», Р1): его трубы посажены в середину грани, и контрол сдвигается старой поправкой по `SKIN_CONTACT_OFFSET_LEGACY` — строка в строку как deploy 238fe6b (в логе воркера строка «холст: модель прикрепления нет — старая поправка талии»). Растровый путь (`graph_to_fxml`, вне холста) поправку по-прежнему применяет — по замороженной старой таблице `SKIN_CONTACT_OFFSET_LEGACY` (побайтово deploy 238fe6b; Р6: доля рабочего размера к рамке детекции неприложима, растровый FXML не меняется).
- **Посадка конца трубы на контур (B2) выключена** (`contour_snap=False` у `generate_fxml_line`) — концы уже посажены редактором.
- **KKS** только из `graph.bindings`; кегль — не формула, а `KKS_FONT_SIZE`, и с 2026-08-25 это не своё число, а `TEXT_STYLES['kks'].size` = **18.0** (см. §«Подписи: одна таблица стилей»). С 2026-08-26 подпись привязанного блока печатается **своим `<Text>`**, а на контроле гасится (`kksVisible="false"`); атрибут `kks=` остаётся — связь узел↔код не трогается. `kksVisible="true"` остаётся там, где печатать нечего: заглушка датчика `fff` и ручной KKS (`nodekks_*`) текст-блока не имеют.
- **Контуры** не вливаются на экспорте — они уже в холсте (см. §4 «Связь с графом»).
- **Мосты «— | —»** — геометрией, как в старом пути. Терминальные рёбра пропускаются; пины (`pin_source`/`pin_target`) не экспортируются; `text_blocks` → `<Text>` Tahoma 18 обычного начертания (см. ниже) — и свободные, и привязанные к узлу, каждый в рамке своего блока; привязанные к ребру (диаметр) по-прежнему не печатаются.
- **Порядок слоёв:** параметр `node_order='sections' | 'document'` (открытый вопрос №35, решается глазами в SceneBuilder); линии в обоих случаях первыми (под узлами), тексты — последними.

CLI: `python -m modules.canvas_to_fxml graph_canvas.json -o out.fxml [--order document]`.

### Подписи: одна таблица стилей (блок 3 линии «Ручная правка + FXML», 2026-08-25)

Кегль подписи, **уходящей в файл**, — фиксированное число **18**, одно на все её виды и на оба пути выгрузки (решение Максима 2026-08-25 №3). Таблица — `modules/graph_to_fxml.TEXT_STYLES` (`text_block` / `kks`), её же читает редактор у подписи текст-блока (`ocr_layer_mixin._LABEL_PX`). ⛔ Подписи диаметра в таблице нет — см. врезку в конце раздела. Было четыре числа: `_TEXT_FONT_SIZE = 40.0` у `<Text>`, `KKS_FONT_SIZE = 10.0` у холстового пути и две доли от размера бокса (`0.35·min(w,h)`, `0.4·min(w,h)`) у растрового — на одном листе `d74eb9f1` последние давали 5.1 и 7.2, отсюда жалоба «на одном листе подписи разного размера».

⛔ **Коэффициентов в FXML не осталось.** Пятый, `_TEXT_CHAR_W_FACTOR = 0.55`, был ОЦЕНКОЙ ширины строки: из неё считался `layoutX`, и подпись уезжала по X тем сильнее, чем длиннее текст. Он **удалён**, а не перекалиброван: выравнивание отдано формату — `layoutX` = левый край рамки, `wrappingWidth` = её ширина, дальше работает `textAlignment="CENTER"` (вариант Б решения Максима). ⚠ `textAlignment` стоял в выгрузке и раньше, но для однострочного `<Text>` **без `wrappingWidth` он мёртв** — потому и жила оценка. У вертикального блока (поворот −90°) роль ширины играет высота рамки, а `layoutY` садится на её нижнюю грань.

⚠ **Шрифт фиксируется ТОЛЬКО в FXML** (решение №7): `<Font name="Tahoma" size="18.0"/>`; начертание — **обычное у любой подписи**, привязанной и свободной (решение Максима 2026-08-26; до него уходил `style="-fx-font-weight: bold;"`, замеры ниже сняты на нём). ⛔ Атрибут `name` несёт **семейство, а не начертание**: полное имя начертания («Tahoma Bold») JavaFX молча подменяет на System — баг JDK-8089450, и файл при этом остаётся валидным. Проверено рендером в JavaFX 18 (движок SceneBuilder), замер `MEASUREMENTS §MEFX3`: после `applyCss` у всех 48 подписей листа `Tahoma 18.0 Bold`, промах центра по X упал с **33.85 px до 1.58 px**, площадь подписи против площади рамки — с 5.4× до 1.5×. Шрифты в клиент не бандлим: у экрана и у выгрузки общий только **кегль**, семейство на экране прежнее.

⚠ **Границы охвата.** У скиновой KKS-подписи семейство и начертание атрибутами не задаются вовсе — в файл уходит только `kksFontSize` (развязка с атрибутом `kks=` — волна 4, не здесь).

⛔ **Подписи диаметра в таблице НЕТ, и в FXML она не печатается** (решение Максима 2026-08-25, доработка mefx-3). В файл от диаметра уходит только `strokeWidth` плюс XML-комментарий. Держит это исключение по привязке к РЕБРУ: в холстовом пути в `<Text>` не идут только такие блоки (`edge_bound_block_ids`), в старом — любые привязанные (`bound_block_ids`). Следствие: паритета с файлом у неё нет, поэтому файловому кеглю 18 она **не подчиняется** — кегль у неё свой, внутренний, одинаковый во всех вкладках клиента (`base_graph_editor._create_edge_label`). Новой эмиссии не заводить: она напечатала бы подпись дважды (второй раз — из привязки, волна 4).

---

## 7. Image артефакты

Все маски — PNG, одноканальные (grayscale), бинарные (0 или 255). Размер совпадает с оригинальным изображением.

| Файл | Формат | Содержимое |
|------|--------|-----------|
| `original/image.png` | PNG (RGB) | Исходный скан P&ID |
| `segmentation/node_mask.png` | PNG (grayscale, binary) | Маска узлов оборудования: белый = оборудование, чёрный = фон. Генерируется из COCO annotations (исключая `truba` и `annotation`) |
| `segmentation/pipe_mask.png` | PNG (grayscale, binary) | Маска трубопроводов: белый = труба. UNet++ ensemble (OR strategy) |
| `segmentation/pipe_mask_validated.png` | PNG (grayscale, binary) | Pipe mask после коррекции оператором |
| `segmentation/pipe_mask_refined.png` | PNG (grayscale, binary) | Pipe mask после adaptive dilate correction (OCR preprocessing) |
| `skeleton/skeleton.png` | PNG (grayscale, binary) | Начальный скелет (skeletonize из pipe_mask + node_mask) |
| `skeleton/skeleton_mask.png` | PNG (grayscale, binary) | Маска, восстановленная из скелета (для сравнения в UI) |
| `skeleton/skeleton_final.png` | PNG (grayscale, binary) | Финальный скелет (из validated масок) |
| `junction/junction_mask.png` | PNG (grayscale, binary) | Маска перекрёстков (CenterNet) |
| `junction/bridge_mask.png` | PNG (grayscale, binary) | Маска мостов (CenterNet) |
| `junction/junction_mask_validated.png` | PNG (grayscale, binary) | Перекрёстки после валидации |
| `junction/bridge_mask_validated.png` | PNG (grayscale, binary) | Мосты после валидации |
| `junction/points.json` | JSON | Центры перекрёстков/мостов от модели (см. ниже) |
| `junction/points_validated.json` | JSON | Центры после правки оператором (см. ниже) |
| `ocr/ocr_cleaned.png` | PNG (RGB) | Очищенное изображение для OCR (удалены pipe/node маски) |
| `detection/detection_overlay.png` | PNG (RGB) | Визуализация bbox поверх оригинала (debug) |
| `segmentation/segmentation_overlay.png` | PNG (RGB) | Визуализация масок поверх оригинала (debug) |
| `graph/graph_overlay.png` | PNG (RGB) | Визуализация графа поверх оригинала (debug) |

---

## Центры перекрёстков и мостов (`junction/points*.json`)

Два файла одного назначения — координаты центров квадратов, которыми
растеризуются перекрёстки и мосты.

**`points.json` — вариант воркера** (`worker/tasks/junction.py`,
`ArtifactType.JUNCTION_POINTS`). Точки — плоские пары `[x, y]`:

```json
{
  "junctions": [[1520, 880], [1533, 880]],
  "bridges": [[402, 1190]],
  "junction_threshold": 0.5,
  "bridge_threshold": 0.5,
  "n_tiles": 42,
  "time_sec": 18.7
}
```

Ключей `width` / `height` здесь **нет** (в отличие от CLI-варианта из
`modules/junction_segmentation/prepare_dataset.py`, где аннотации датасета их
содержат) — полагаться можно только на `junctions` / `bridges`.

**`points_validated.json` — вариант UI** (вкладка «Проверка узлов»,
`ArtifactType.JUNCTION_POINTS_VALIDATED`). Точки — объекты, у каждой хранится
последний применённый к ней размер квадрата:

```json
{
  "junctions": [{"x": 1520, "y": 880, "size": 9}],
  "bridges": [{"x": 402, "y": 1190, "size": 15}]
}
```

`size` обязателен: без него при следующем открытии вкладки экстрактор центров
работал бы с дефолтным окном 15 px и не нашёл бы ни одного окна в квадратах,
ужатых до меньшего размера — слипшаяся пара снова свернулась бы в один центр.
Редактор понимает оба формата (`SquareMaskEditor.load_points`).

---

## Остаток авто-раскладки (`graph/residual_defects.json`) — легаси

Артефакт `ArtifactType.RESIDUAL_DEFECTS`. **Легаси:** подсветка очагов
вырезана 2026-08-02 — артефакт больше никем не производится и UI его не
читает. На старых установках файл сносится при откате вместе с холстом
(`app/api/rollback.py`). Формат ниже — для чтения файлов, оставшихся от
прежних установок.

```json
{
  "floor": 6.0,
  "invisible_edges": [
    {"edge_id": "e12", "nodes": ["n3", "n7"], "gap": 2.4, "point": [811.0, 402.5]}
  ],
  "box_on_magi": [
    {"node_id": "n9", "point": [520.0, 331.0]}
  ],
  "overlaps": [
    {"nodes": ["n2", "n5"], "area_px2": 84.0, "point": [1010.0, 640.0]}
  ],
  "total": 3,
  "canvas_sha": "5f1c…"
}
```

Пояснения:

- `point` — координаты очага `[x, y]` в системе холста 1920x1080.
- `invisible_edges` — рёбра с зазором форм меньше `floor` (труба невидима);
  `gap` — фактический зазор в px.
- `box_on_magi` — боксы, лежащие на чужих нарисованных магистралях.
- `overlaps` — нелегальные наложения пар блоков (наложения, унаследованные из
  детекции, легальны и в остаток не входят); `area_px2` — площадь пересечения.
- `total` — сумма очагов всех трёх видов.
- `canvas_sha` — проекция холста, для которого посчитан остаток (сверка с
  холстом делалась вкладкой «Ручная правка» до вырезания 2026-08-02).

---

## Пары «до/после» и «проверен полностью» (Ф1-Д.1, Ф1-Д.3)

Код — `app/services/sheet_pairs.py`; флаги — колонки 0014 `diagrams.verified_detection|graph|binding`
(NULL — не отмечен в текущем поколении, `true` — отмечен оператором, `false` — снят оператором).
Только файлы, без строк `Artifact` и новых значений перечислений (В9).

```
{uid}/snapshots/<этап>/before/<файлы> + snapshot.json   — выход автомата (пишет воркер)
{uid}/snapshots/<этап>/after/<файлы>  + snapshot.json   — при «Подтвердить» (record_after)
{uid}/snapshots/<этап>/edits.json                        — счётчики правок этапа (6.6)
{uid}/pairs/<поколение>/<этап>/...                       — копия snapshots/<этап>/ при отметке слоя
{uid}/pairs/<поколение>/verified.json                    — какие слои отмечены/сняты и когда
```

`<поколение>` — `diagrams.generation` (NULL → `0`).

| этап | before (файлы, кто пишет) | after (файлы, дверь) |
|---|---|---|
| `detection` | `yolo_predicted.txt`, `yolo_raw.json`? — `task_detect_yolo` | `coco_validated.json`, `yolo_validated.txt` — `POST /cvat/{uid}/fetch-annotations`, ДО задачи направлений (6.4) |
| `masks` | `pipe_mask.png` — `task_segment_pipes` | `pipe_mask_validated.png` — `/validation/{uid}/masks/complete` |
| `junction` | `junction_mask.png`, `bridge_mask.png`, `points.json`? — `task_detect_junctions` | `junction_mask_validated.png`, `bridge_mask_validated.png`, `points_validated.json`? — `/junctions/complete` |
| `graph` | `graph.json` — `task_build_graph` | `graph_validated.json` — `/graph/complete-simple` (до страховочного слияния OCR), `/graph/complete` |
| `contours` | `contours_auto.json` — `task_extract_contours` | `contours_validated.json` — `/contours/{uid}/auto-accept`, `/complete` |
| `binding` | `ocr_result.json` (сырой, до «слияния блоков») — `task_run_ocr` | `ocr_binding.json`, `graph_validated.json`, `ocr_validation.json`? — `/ocr/{uid}/binding/apply` |
| `fxml` | — | `graph_fxml.json` — граф из памяти `task_generate_fxml` (вход конвертера, 6.2) |

`?` — необязательный файл: нет его — имя в `missing`. Слои флагов: `detection` → этап `detection`;
`graph` → `masks`, `junction`, `graph`, `contours`, `fxml`; `binding` → `binding`.

**`snapshot.json`** (общие поля): `format` (1), `uid`, `stage`, `side` (`before|after`), `generation`,
`created_at` (UTC ISO), `code_version` (`PID_CODE_VERSION` образа → `git:<sha>` рабочей копии →
`app:<версия>`), `image_sha256` — sha `original/image.png`, с которой снят снимок, `files` —
`{имя: {source: "<подкаталог>/<имя>", sha256, size}}`, `missing`, `extra`. Задача старого
поколения снимок не пишет (номер задачи сверяется с `diagrams.generation`, warning в лог); «до»
привязки пишется только после успешного слияния OCR в граф.
Только у `before`: `weights` — `{имя: {path, sha256}}` (у `binding` версии моделей в `extra.models`,
у `detection` — `extra.model`). Только у `after`: `door` (модуль.функция двери; `verified.backfill` —
снят при отметке листа, подтверждённого до появления снимков или с другой картинки),
`status_at_confirm`, `edits` (копия `edits.json`), `saves`, `before_generation`, `before_present`,
`confirmed_without_edits` + `diff` (6.1) — «после» совпало с «до» ПО СМЫСЛУ, не по числу сохранений
(клиент сохраняет безусловно перед «Подтвердить» и автосейвом): `detection` — рамки YOLO с допуском
1e-4 доли листа, классы «до» переведены `project.yolo.class_mapping` в индексы проекта (вне таблицы —
`unmapped_before`, без таблицы — `null`); `masks`/`junction` — пиксели масок (>0), `changed_pixels`;
`graph` — поля свежести холста (`canvas_state._NODE_KEYS/_EDGE_KEYS`: centroid, bbox,
segmentation, source/target, source_point/target_point, waypoints, path) плюс направление
(`flow_direction`/`direction`) и `is_terminal`, числа ±1 px; ревизия и текстовый слой не в счёт; `contours` — `polygon_validated` против `polygon_auto` ±1 px; `binding` —
нет привязок `origin: operator`, правленых, ручных (`m_…`) и удалённых оператором блоков; `null` —
«до» нет, оно с другой картинки или сравнение упало (лог `snapshot_diff_failed`; дверь не падает).
Одинаковые байты масок не декодируются.

**`edits.json`** (6.6): `saves` — число сохранений этапа (`masks/upload`, `nodes/update`, `graph/save`,
`graph/canvas/save` → этап `fxml`, `contours PUT validated`, `ocr binding/save`, `validation/save`,
`PUT result`), `first_save_at`, `last_save_at`, `opened_at`/`last_opened_at` (`masks/start`,
`junctions/start`, `graph/start`, `cvat open-validation`). Обнуляется новым «до». Гонка двух
сохранений может потерять единицу — статистика, не учёт.

**`verified.json`**: `format`, `uid`, `generation`, `image_sha256` (картинка, с которой сняты пары),
`layers` — `{слой: {verified, at, stages}}`. Этап, чьи снимки сняты с другой картинки, в пару не
копируется; без главного этапа слоя отметка — 409.

**Жизнь при откате.** `snapshots/` — в таблице отката рядом с файлами своего этапа (владелец —
`ROLLBACK_OWNER`): откат, переоткрытие CVAT и `preserve_*` обращаются с ними как с файлами этапа;
`snapshots/binding/before/` живёт, как `ocr_result.json` (до п. 27а). `pairs/` откат не трогает
никогда (`_DIRS_KEPT_ON_ROLLBACK`); откат снимает флаги слоёв, чья точка подтверждения позже цели.
Сменились пиксели листа (повторная загрузка оригинала, откат за рамку) — `snapshots/` снимается
целиком после коммита (`drop_snapshots`).
Оператор, сняв отметку, удаляет копии этапов слоя из `pairs/<поколение>/` (в `verified.json` —
`verified: false`). Выгрузка берёт пару слоя, только если в `verified.json` он `verified: true`.

---

## Новые термины для GLOSSARY.md

| Термин | Описание |
|--------|----------|
| **node-link format** | Формат экспорта графа NetworkX: верхний уровень `{nodes: [], links: []}` |
| **smart snap** | Регуляризация полигонов SAM2: Douglas-Peucker simplification + выравнивание H/V рёбер |
| **skip_classes** | Классы COCO-аннотаций, исключаемые из SAM2 inference (настраивается в project config) |
| **domain profile** | YAML-конфигурация OCR для конкретного домена: regex паттерны, правила классификации, привязки |
| **auto / manual_review** | Статусы контура: `auto` = confidence ≥ threshold (принят автоматически), `manual_review` = требует ручной проверки |

---

## Реестр документации (обновление)

| # | Документ | Статус | Версия | Чат |
|---|---------|--------|--------|-----|
| 3 | `ARCHITECTURE.md` | ✅ Done | 1.0 | 2 |
| 4 | `STATUS_MACHINE.md` | ✅ Done | 1.0 | 3 |
| 5 | `DB_SCHEMA.md` | ✅ Done | 1.0 | 3 |
| 6 | `DATA_FORMATS.md` | ✅ Done | 1.0 | 4 |
