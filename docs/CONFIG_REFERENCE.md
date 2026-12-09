# CONFIG_REFERENCE.md

**Аудитория:** DEV / OPS
**Версия:** 1.2
**Обновлено:** 2026-08-25
**Связанные документы:** ARCHITECTURE.md, MODELS.md, OCR_PIPELINE.md, WORKER_TASKS.md, DEPLOYMENT.md

---

## Оглавление

1. [Обзор системы конфигурации](#1-обзор-системы-конфигурации)
2. [Environment Variables](#2-environment-variables)
3. [Project YAML](#3-project-yaml)
   - 3.1 project / cvat
   - 3.2 classes
   - 3.2.1 display_labels
   - 3.2.2 class_colors
   - 3.3 detection
   - 3.4 segmentation
   - 3.5 skeleton
   - 3.6 junction_seg
   - 3.7 contour_extraction
   - 3.8 ocr
   - 3.9 text_recognition (legacy)
4. [Domain Profiles](#4-domain-profiles)
   - 4.1 Архитектура domain profile
   - 4.2 KKS профиль
   - 4.3 Кириллический профиль
   - 4.4 Переключение профиля
5. [UI Settings](#5-ui-settings)
6. [Dataclass-маппинг](#6-dataclass-маппинг)

---

## 1. Обзор системы конфигурации

Конфигурация P&ID Pipeline состоит из четырёх уровней, каждый из которых отвечает за свою область:

```
.env / ENV vars          ← инфраструктура (БД, Redis, CVAT, пути)
  └─ app/config.py         ← Settings (pydantic-settings), загрузка из .env
      └─ project YAML      ← параметры pipeline по проекту (модели, пороги, тайлинг)
          └─ domain profile ← OCR: regex, classify, grouping, binding (отдельный YAML)

ui/services/ui_settings.py ← настройки UI (QSettings, хранятся в реестре / ~/.config)
```

**Механизм загрузки.** Класс `ProjectLoader` (`app/services/project_loader.py`) при старте сканирует `PROJECTS_CONFIG_DIR` (по умолчанию `./configs/projects`). Для каждого проекта ищет YAML двумя способами: подпапка `configs/projects/{code}/{code}.yaml` или плоский файл `configs/projects/{code}.yaml`. Результат парсится в дерево dataclass'ов (`ProjectConfig` → `DetectionConfig`, `SegmentationConfig` и т.д.) и кэшируется через `lru_cache`.

**Файлы конфигурации проекта "Термогидравлика":**

| Файл | Назначение |
|------|-----------|
| `configs/projects/thermohydraulics/thermohydraulics.yaml` | Основной конфиг проекта: классы, модели, пороги всех этапов |
| `configs/projects/thermohydraulics/domain_profile_kks.yaml` | OCR domain profile для KKS-кодов (Росатом) |
| `configs/projects/thermohydraulics/domain_profile_cyrillic.yaml` | OCR domain profile для кириллических кодов (ТЭЦ/Котельные) |
| `app/config.py` | Env-переменные инфраструктуры |
| `ui/services/ui_settings.py` | Настройки UI-приложения |

Проектом считается только каталог с одноимённым YAML (`{code}/{code}.yaml`) или плоский `{code}.yaml`: `ProjectLoader.load_all()`/`list_codes()` видят лишь их. Сейчас проект один — `thermohydraulics`; бывший каталог `tec_boiler/` (только domain profile, без project YAML) снят в п. 39 — его OCR-часть один в один лежит в начале `domain_profile_cyrillic.yaml`.

---

## 2. Environment Variables

Загружаются из `.env` файла через `pydantic-settings` (`app/config.py` → класс `Settings`). Все переменные `case_sensitive=True`, лишние переменные в `.env` игнорируются (`extra="ignore"`).

| Переменная | Тип | Default | Описание |
|-----------|-----|---------|----------|
| `DATABASE_URL` | str | `postgresql://pid_user:changeme@localhost:5433/pid_pipeline` | PostgreSQL connection string |
| `CELERY_BROKER_URL` | str | `redis://localhost:6380/0` | Redis URL для Celery broker |
| `CELERY_RESULT_BACKEND` | str | `redis://localhost:6380/0` | Redis URL для Celery result backend |
| `CELERY_TASK_TIME_LIMIT` | int | `3600` | Таймаут задачи Celery (секунды) |
| `CVAT_URL` | str | `http://localhost:8080` | URL CVAT API (для серверных вызовов) |
| `CVAT_BROWSER_URL` | str | `http://localhost:8080` | URL CVAT для открытия в браузере пользователя |
| `CVAT_TOKEN` | str \| None | `None` | Токен авторизации CVAT (опционально) |
| `STORAGE_PATH` | str | `./storage/diagrams` | Корневой путь хранилища артефактов (схемы, маски, JSON) |
| `PROJECTS_CONFIG_DIR` | str | `./configs/projects` | Директория с YAML-конфигами проектов |
| `STATIONS_FILE` | str | пусто → `<родитель STORAGE_PATH>/stations.txt` | Плоский список станций для выбора при загрузке листа (В10); см. ниже |
| `API_HOST` | str | `0.0.0.0` | Хост FastAPI сервера |
| `API_PORT` | int | `8000` | Порт FastAPI сервера |
| `DEBUG` | bool | `False` | Режим отладки |
| `LOG_LEVEL` | str | `DEBUG` | Уровень логирования (DEBUG, INFO, WARNING, ERROR) |

Глобальный singleton доступен через `from app.config import settings`.

### Список станций (`STATIONS_FILE`, Ф1-Д.4 / В10)

Плоский текстовый файл: одна станция на строку, `#` — комментарий, пустые строки и повторы пропускаются,
имя длиннее 100 символов (ширина колонки `diagrams.station`) пропускается с предупреждением в логе.
Реальный файл — `stations.txt` в папке данных сервера, рядом с `diagrams/` (родитель `STORAGE_PATH`: в контейнерах
`/storage/stations.txt`, на хосте `./storage/stations.txt`; там же в фазе 2 лягут профили станций — В10). Он **вне git**
(в `.gitignore`: репозиторий публичный, названия станций в него не кладём); в git — шаблон
`configs/stations.example.txt`, скопировать его в `storage/stations.txt`. Папка `storage/` смонтирована томом, поэтому
файл с хоста виден без пересборки образа. Явный `STATIONS_FILE` перекрывает этот путь. Файл читается на каждый запрос —
правка списка не требует перезапуска. Нет файла или он не читается — список пуст (ошибка в логе), загрузка
идёт со «станция неизвестна». Чтение и проверка — `app/services/sheet_meta.py`.

### Переменные из `.env.example` (вспомогательные)

Следующие переменные используются в `.env.example` и `docker-compose.yml`, но **не** входят в класс `Settings` (Pydantic). Они подставляются через shell-interpolation в `docker-compose.yml` или используются напрямую в Docker environment:

| Переменная | Тип | Default | Описание |
|-----------|-----|---------|----------|
| `DB_HOST` | str | `postgres` | Хост PostgreSQL (используется в `DATABASE_URL` через `${DB_HOST}`) |
| `DB_PORT` | int | `5432` | Порт PostgreSQL |
| `DB_USER` | str | `pid_user` | Пользователь БД |
| `DB_PASSWORD` | str | — | Пароль БД |
| `DB_NAME` | str | `pid_pipeline` | Имя базы данных |
| `REDIS_HOST` | str | `redis` | Хост Redis |
| `REDIS_PORT` | int | `6379` | Порт Redis |
| `REDIS_DB` | int | `0` | Номер Redis DB |
| `CVAT_PROJECT_ID` | int | `1` | ID проекта в CVAT (для начальной настройки) |
| `CVAT_NETWORK_NAME` | str | `cvat_cvat` | Имя Docker network для CVAT |
| `YOLO_WEIGHTS` | str | `/models/yolo/best.pt` | Путь к весам YOLO (env для Docker) |
| `JUNCTION_WEIGHTS` | str | `/models/junction/best.pth` | Путь к весам Junction CNN (env для Docker) |
| `CELERY_CONCURRENCY` | int | `2` | Число worker-процессов Celery |
| `API_DEBUG` | bool | `true` | Режим отладки для Docker. **Примечание:** класс `Settings` использует поле `DEBUG` (не `API_DEBUG`). В `.env.example` используется `API_DEBUG` — это **не** то же самое поле. При использовании `Settings` следует задавать `DEBUG=true` |
| `STATUS_POLL_INTERVAL` | int | `2000` | Интервал polling статуса (мс), используется UI |
| `STATUS_PROVIDER` | str | `polling` | Провайдер статуса (для UI) |

---

## 3. Project YAML

Основной файл: `configs/projects/thermohydraulics/thermohydraulics.yaml`. Парсится в `ProjectConfig` dataclass через `ProjectLoader._parse_yaml()`.

### 3.1 `project` / `cvat`

```yaml
project:
  name: "Термогидравлика"
  code: "thermohydraulics"

cvat:
  project_name: "P&ID Термогидравлика (RU)"
```

| Параметр | Тип | Описание |
|----------|-----|----------|
| `project.name` | str | Человекочитаемое название проекта |
| `project.code` | str | Уникальный код проекта (используется в путях, API, БД) |
| `cvat.project_name` | str | Имя проекта в CVAT. Проект ищется по **точному** совпадению имени и создаётся автоматически, если не найден (`get_or_create_project`) |

> **Смена этого имени заводит НОВЫЙ проект в CVAT.** Так и было сделано при переходе на русские
> метки: `«P&ID Термогидравлика»` → `«P&ID Термогидравлика (RU)»`. Старый проект остаётся
> нетронутым, созданные в нём задачи продолжают работать — возврат аннотаций узнаёт и английские
> имена (см. [CVAT.md §7](CVAT.md)). Менять имя на уже существующий проект с другим набором
> меток нельзя: `ensure_project_labels()` дольёт туда недостающие метки, не удаляя чужие.

### 3.2 `classes`

Реестр классов оборудования. ID 1-based — это **канонический `class_id + 1`** проекта, на нём
строятся `_shared_class_mapping` (§3.3) и разбор аннотаций. Порядок объявления менять нельзя.

```yaml
classes:
  - {id: 1, name: "armatura_ruchn"}
  - {id: 2, name: "klapan_obratn"}
  # ... всего 42 класса
  - {id: 40, name: "background"}
  - {id: 41, name: "napravlenie"}
  - {id: 42, name: "vozdushnik"}
```

Парсится в список `ClassInfo(id, name)`. Полный перечень — 42 класса, от `armatura_ruchn` (1) до `vozdushnik` (42). Специальные классы: `annotation` (35) — текстовые аннотации, `output` (36) — выходы со схемы, `truba` (37) — трубы (используются для сегментации, а не детекции как оборудование), `unknow` (38) — нераспознанное оборудование (кандидат на реклассификацию по KKS-коду), `strelka` (39) — стрелки направления потока, `background` (40) — фон, `napravlenie` (41) — стрелка направления на трубе (см. [NAPRAVLENIE.md](NAPRAVLENIE.md)), `vozdushnik` (42) — воздушник.

> **`id` класса ≠ `category_id` в выгрузке CVAT.** CVAT нумерует категории **позицией метки в
> проекте** (`1 + индекс`), а не их id. Пока метки создавались в порядке `classes:`, позиция
> совпадала с `id` случайно. Соответствие восстанавливает `denormalize_coco_labels()`
> (`app/api/cvat.py`) — она сопоставляет категории **по имени** и возвращает канонические id
> до того, как что-либо запишется на диск. См. [CVAT.md §7](CVAT.md).

### 3.2.1 `display_labels`

Отображаемые названия классов (en → ru). Применяются **только на границах отображения**: имена
меток в CVAT и списки классов в клиенте. Внутри системы, в артефактах на диске и во всех
остальных конфигах класс всегда зовётся английским `name` из §3.2.

```yaml
display_labels:
  armatura_ruchn: "Арматура ручная"
  klapan_obratn: "Клапан обратный"
  # ... всего 42 записи
```

| Параметр | Тип | Default | Описание |
|----------|-----|---------|----------|
| `display_labels` | dict[str, str] | `{}` | `name` класса → отображаемое название. Пустой словарь (или отсутствие блока) = показывать английские имена, то есть прежнее поведение |

Парсится в `ProjectConfig.display_labels`; работа с ним — `app/services/class_display.py`
(`display_name`, `display_order`, `to_internal`, `sort_key`). Порядок показа — алфавит по
названию, ключ сортировки без учёта регистра и с «ё» = «е».

`ProjectLoader._parse_yaml()` проверяет блок на загрузке и **падает**, если: перевод есть не у
всех классов; перевод ведёт на несуществующий класс; два класса названы одинаково; название
совпадает с внутренним именем какого-либо класса; название длиннее 64 символов (CVAT хранит имя
метки в `SafeCharField(max_length=64)` и обрезает лишнее молча).

> **Это не копия `description` из `class_to_kks_config.yaml`.** Там техническое описание для
> KKS-привязки («Неизвестный объект — переклассифицируется по KKS»), здесь — короткая метка для
> человека («Неизвестный объект»). Синхронизировать их не нужно.

> **Менять названия после того, как CVAT-проект создан, нельзя.** `ensure_project_labels()`
> сверяет метки по имени и умеет только добавлять: правка приедет в CVAT как ещё одна метка,
> старая останется, а уже размеченные задачи начнут возвращать имя, которого в конфиге больше
> нет, — возврат аннотаций встанет с кодом `cvat_label_unknown`. Список закрыт тестом
> `tests/test_class_display.py::test_display_labels_are_frozen`.

### 3.2.2 `class_colors`

Цвет метки класса в CVAT. Ключ — английское `name` из §3.2, значение — строка `#rrggbb`.

```yaml
class_colors:
  armatura_ruchn: "#ff6b6b"
  klapan_obratn: "#33ddff"
  # ... всего 42 записи
```

| Параметр | Тип | Default | Описание |
|----------|-----|---------|----------|
| `class_colors` | dict[str, str] | `{}` | `name` класса → цвет метки CVAT. Пустой словарь (или отсутствие блока) = цвет выбирает сам CVAT |

Парсится в `ProjectConfig.class_colors`, проверяется `class_display.validate_colors()`, уходит в
CVAT через `create_labels_from_config()` (`app/services/cvat_client.py`). `ProjectLoader._parse_yaml()`
**падает**, если непустой блок покрывает не все классы, задаёт цвет несуществующему классу или
значение не в формате `#rrggbb`.

> **Без этого блока раскраска классов не воспроизводится.** Цвет метки CVAT назначает сам, если его
> не передали при создании, — поэтому у нового проекта те же классы выглядят иначе, чем у старого.
> Цвет действует при **создании** метки: существующие метки ни `create_project()`, ни
> `ensure_project_labels()` не перекрашивают (для этого нужен `PATCH /api/labels/{id}`). Снять
> цвета с уже существующего проекта CVAT: `tools/cvat_dump_label_colors.py`.

### 3.3 `detection`

Мульти-модельная детекция YOLOv8m + SAHI. Поддерживает несколько моделей с переключением через `default_model`.

```yaml
detection:
  default_model: "thermo"
  models:
    thermo:
      name: "Термогидравлика"
      weights: "/models/yolo/best.pt"
      num_classes: 36
      confidence: 0.8
      description: "Основная модель (термогидравлика)"
      class_mapping: *class_mapping
    paksh:
      name: "Пакш"
      weights: "/models/yolo/best_pakh.pt"
      # ... аналогичная структура
```

| Параметр | Тип | Default | Описание |
|----------|-----|---------|----------|
| `default_model` | str | `"default"` | ID модели по умолчанию |
| `models.{id}.name` | str | `""` | Название для UI |
| `models.{id}.weights` | str | `""` | Путь к весам (внутри Docker: `/models/...`) |
| `models.{id}.num_classes` | int | `39` | Количество YOLO-классов |
| `models.{id}.confidence` | float | `0.5` | Глобальный порог confidence (умолчание = боевому порогу ансамбля после WBF, п. 39; то же умолчание и у legacy-формата `yolo:`) |
| `models.{id}.class_mapping` | dict | `{}` | YOLO class_id → CVAT category_id (1-based) |
| `models.{id}.description` | str | `""` | Описание для UI tooltip |
| `models.{id}.per_class_confidence` | dict | `{}` | Пороги confidence per-class (имя класса → float) |
| `models.{id}.sahi_slice_size` | int | `1280` | Размер тайла SAHI (px) |
| `models.{id}.sahi_overlap_ratio` | float | `0.25` | Перекрытие тайлов SAHI |
| `models.{id}.raw_confidence` | float \| null | `null` | Сырьё детекции (п. 1 плана работ): головы ансамбля гоняются при этом пороге (0.05), голоса, слитый прогон, sha весов и финал с уверенностью пишутся в `detection/yolo_raw.json`. `yolo_predicted.txt` и CVAT побайтно прежние. Строго в `(0, 1)`, иначе `ConfigError`; не ниже порога голов — сырья нет (предупреждение в логе) |
| `models.{id}.filter_after_merge` | bool | `false` | п. 4: боевой порог `confidence` — ПОСЛЕ слияния голов (WBF), слабые голоса участвуют в слиянии. Головы при `raw_confidence` (без него 0.05). Выход меняется намеренно; `false` — прежний побайтно. Только YAML-булево (`"false"` строкой — ошибка загрузки) |
| `models.{id}.dense_sheet_threshold` | int \| null | `null` | п. 3: «плотный лист» — в метрики этапа идут `low_conf_count` (детекций слитого сырья с уверенностью `[raw_confidence, confidence)`), `low_conf_band`, `dense_sheet` (`low_conf_count >= порога`; без порога `null`). Только при включённом сырье |

**class_mapping.** Маппинг YOLO class_id (0-based, после reverse_reindex) в CVAT category_id (1-based). Для 36 классов: class_id 0–33 → category_id 1–34 (прямое +1), class_id 35 → category_id 36 (output), class_id 38 → category_id 39 (strelka). Классы 34, 36, 37 (annotation, truba, background) отсутствуют — они не детектируются YOLO.

**Legacy-совместимость.** Если вместо `detection.models` в YAML есть секция `yolo`, `ProjectLoader` автоматически конвертирует её в `detection.models.default`.

### 3.4 `segmentation`

UNet++ ensemble из двух моделей для сегментации труб.

```yaml
segmentation:
  weights: "/models/segmentation/best.pth"        # Model A: plain UNet++
  weights_b: "/models/segmentation/best_dual.pth"  # Model B: DualHeadModel
  dual_head_a: false
  dual_head_b: true
  ensemble_strategy: "or"
  # ...
```

| Параметр | Тип | Default | Описание |
|----------|-----|---------|----------|
| `weights` | str | `""` | Чекпоинт Model A (plain UNet++) |
| `weights_b` | str | `""` | Чекпоинт Model B (DualHeadModel) |
| `dual_head_a` | bool | `false` | Model A — DualHeadModel? |
| `dual_head_b` | bool | `true` | Model B — DualHeadModel? |
| `ensemble_strategy` | str | `"or"` | Стратегия ensemble: `"or"` / `"and"` / `"mean"` / `"weighted_mean"`. OR даёт +4% recall |
| `tile_size` | int | `1024` | Размер тайла (px) |
| `overlap` | int | `128` | Перекрытие тайлов (px) |
| `batch_size` | int | `4` | Batch size инференса |
| `threshold` | float | `0.5` | Порог бинаризации предсказания |
| `use_tta` | bool | `false` | Test-Time Augmentation (flip-аугментации). Выкл: x4 времени на CPU (п. 7) |
| `binarize` | bool | `false` | Бинаризовать вход (A_600 обучена на сыром RGB — выкл, п. 7) |
| `binarize_method` | str | `"adaptive"` | Метод бинаризации: `"adaptive"` / `"global"` |
| `postprocess` | bool | `true` | Включить постобработку |
| `ignore_categories` | list | `["annotation", "background"]` | Категории, исключаемые из node mask |

**postprocess_config** — вложенная структура постобработки сегментации:

| Параметр | Тип | Default | Описание |
|----------|-----|---------|----------|
| `skeleton_gap_fill.enabled` | bool | `true` | Заполнение разрывов скелета |
| `skeleton_gap_fill.max_gap` | int | `40` | Макс. длина заполняемого разрыва (px) |
| `skeleton_gap_fill.direction_tolerance` | int | `20` | Допуск направления (градусы) |
| `skeleton_gap_fill.verify_path` | bool | `true` | Верификация пути через маску |
| `remove_border_frame.enabled` | bool | `true` | Удаление рамки чертежа |
| `remove_border_frame.margin` | int | `30` | Отступ от края (px) |
| `fill_holes.enabled` | bool | `true` | Заполнение дыр в маске |
| `fill_holes.max_hole_size` | int | `500` | Макс. площадь заполняемой дыры (px²) |

### 3.5 `skeleton`

Скелетизация труб и генерация маски из скелета. Параметры передаются как dict в `skeleton_extension.process_single_image()` через метод `SkeletonConfig.to_process_config()`.

| Параметр | Тип | Default | Описание |
|----------|-----|---------|----------|
| `simple_mode` | bool | `false` | Упрощённый режим (без trim/directed/BFS). `false` = полный режим |
| `node_boundary_expansion` | int | `1` | Расширение границ узлов (px) |
| `trim_length` | int | `10` | Длина обрезки концов скелета (px) |
| `trim_protection` | int | `15` | Минимальная длина ветки, защищённой от trim (px) |
| `mask_width` | int | `8` | Ширина маски для extend (px) |
| `extend_radius` | int | `5` | Радиус поиска при extension скелета к узлам (px) |
| `direction_trace_length` | int | `5` | Длина трассировки для определения направления (px) |
| `max_line_length` | int | `600` | Макс. длина ребра графа (px). Умолчание загрузчика = боевому YAML (п. 39) |
| `endpoint_search_radius` | int | `5` | Радиус поиска endpoint'ов (px) |
| `endpoint_line_white_tolerance` | int | `2` | Допуск белых пикселей при поиске endpoint (px) |
| `skeleton_search_radius` | int | `5` | Радиус поиска пикселей скелета (px) |
| `skeleton_line_white_tolerance` | int | `2` | Допуск белых пикселей на скелете (px) |
| `bfs_max_depth` | int | `1000` | Макс. глубина BFS при трассировке |
| `bfs_iterations` | int | `1` | Количество итераций BFS |
| `bfs_mask_tolerance` | int | `5` | Допуск маски при BFS (px) |
| `remove_orphans` | bool | `false` | Удалять orphan-ветки |
| `orphan_trim_length` | int | `5` | Длина обрезки orphan'ов (px) |
| `orphan_touch_distance` | int | `3` | Дистанция "касания" orphan до основного скелета (px) |

**Параметры генерации маски** (skeleton → mask):

| Параметр | Тип | Default | Описание |
|----------|-----|---------|----------|
| `mask_adaptive` | bool | `true` | Адаптивная толщина из реальной ширины труб |
| `mask_min_thickness` | int | `2` | Минимальный диаметр (px) |
| `mask_max_thickness` | int | `40` | Максимальный диаметр (px) |
| `mask_thickness` | int | `4` | Fallback толщина для фиксированного режима |
| `mask_prune_spurs` | int | `5` | Длина шпор для удаления (0 = отключить) |
| `mask_smooth_size` | int | `5` | Ядро closing-сглаживания (0 = отключить) |

### 3.6 `junction_seg`

CenterNet-модель для классификации junction (T/X/L-соединений) и bridge (пересечений без соединения).

| Параметр | Тип | Default | Описание |
|----------|-----|---------|----------|
| `weights` | str | `""` | Путь к чекпоинту CenterNet |
| `tile_size` | int | `512` | Размер тайла (px) |
| `overlap` | int | `128` | Перекрытие тайлов (px) |
| `batch_size` | int | `8` | Batch size |
| `junction_threshold` | float | `0.40` | Порог heatmap для junction |
| `bridge_threshold` | float | `0.45` | Порог heatmap для bridge |
| `nms_kernel` | int | `3` | Ядро NMS (px) |
| `square_size` | int | `15` | Размер квадрата junction-области (px) |

### 3.7 `contour_extraction`

SAM2-модель для извлечения контуров оборудования. Работает параллельно с graph/OCR этапами (Phase 7b). См. MODELS.md для деталей архитектуры.

```yaml
contour_extraction:
  enabled: true
  checkpoint: "/models/sam2/sam2_pid_best.pth"
  confidence_threshold: 0.85
  snap_dp_eps: 0.15
  snap_threshold: 0.08
  snap_min_edge: 0.03
  skip_classes:
    - background
    - truba
    - annotation
    - strelka
    - connector
```

| Параметр | Тип | Default | Описание |
|----------|-----|---------|----------|
| `enabled` | bool | `false` | Включить контурную экстракцию. Задавайте явно: нет ключа или секции — этап выключен, при заданной секции без ключа — warning в лог (п. 39) |
| `checkpoint` | str | `""` | Путь к fine-tuned SAM2 чекпоинту |
| `confidence_threshold` | float | `0.85` | Минимальный confidence для принятия контура |
| `snap_dp_eps` | float | `0.15` | Douglas-Peucker epsilon как доля периметра bbox |
| `snap_threshold` | float | `0.08` | Порог "smart snap" для H/V-привязки рёбер (доля стороны bbox) |
| `snap_min_edge` | float | `0.03` | Минимальная длина ребра полигона после snap (доля периметра) |
| `skip_classes` | list | `[]` | Классы, для которых контуры не извлекаются |

### 3.8 `ocr`

Боевой OCR — `modules/ocr/pipeline_clean.py` (YOLO-text + Surya) в `worker_ocr`. Из секции `ocr` сервер читает только `enabled` и `code_fixes`; доменных профилей боевой OCR не открывает.

```yaml
ocr:
  enabled: true
  domain_profile_path: "configs/projects/thermohydraulics/domain_profile_kks.yaml"
```

| Параметр | Тип | Default | Описание |
|----------|-----|---------|----------|
| `enabled` | bool | `true` | `false` — этап OCR пропускается (после контуров сразу привязка/правка) |
| `code_fixes` | bool | `false` | П. 20: лечение OCR кодом в боевом `modules/ocr/pipeline_clean.py` — двойники Α/A/А приводятся к алфавиту слова до фильтра мусора, Surya с `max_tokens=64`, второй проход YOLO-text по листу, повёрнутому на 90° (вертикальный текст). Авто- и ручной путь. Только `true`/`false` без кавычек, иначе ошибка загрузки проекта. Выкл — выход прежний побайтно. Нужен рестарт `worker_ocr` |
| `domain_profile_path` | str \| None | `None` | Доменный профиль привязки (`domain_profile_kks.yaml` / `domain_profile_cyrillic.yaml`). Читает только legacy-путь клиента во вкладке привязки текста; на распознавание не влияет. Только явный путь: автопоиска `domain_profile.yaml` рядом с project YAML нет (снят в п. 39) |

Ключи `profile_path`, `profile_class` (legacy 1.x), `no_protection`, `tile2_*`, `tile3_*` сняты из YAML в п. 39: читателя у них не было (тайлинг и защита текста — параметры старого 3-проходного `modules/ocr/pipeline.py`, который боевой путь не вызывает). Поля `OcrConfig` с прежними умолчаниями в загрузчике пока остались.

### 3.9 `text_recognition` (legacy)

Секция `text_recognition` внутри project YAML — legacy-механизм привязки OCR-результатов к графу. В v2.0 эта логика перенесена в domain profile (секции `code_types` и `binding`). Читается только подсекция `pipe_diameter` (`TextRecognitionConfig.from_dict`, legacy-путь клиента) и только когда domain profile не загрузился. Подсекция `kks` снята в п. 39 — её не читал никто.

```yaml
text_recognition:
  pipe_diameter:
    ocr_corrections:
      - pattern: "^0([yYvVуУ])"
        replace: "D\\1"
    patterns:
      - name: "dy_dn_format"
        regex: "..."
    binding:
      target: "edge"
      method: "nearest_edge_boundary"
      max_distance: 150
```

---

## 4. Domain Profiles

### 4.1 Архитектура domain profile

Domain profile — единый YAML-файл, заменивший legacy-набор из 4+ файлов (ocr_profile.py, kks_config.yaml, class_to_kks_config.yaml и секцию text_recognition). Содержит полную конфигурацию OCR-пайплайна: от regex-паттернов до правил привязки к графу.

Секции domain profile:

| Секция | Назначение |
|--------|-----------|
| `meta` | Метаданные: имя, версия, языки, направление нормализации |
| `code_types` | Типы кодов (equipment_code, pipeline_code, diameter) с match_patterns и binding |
| `units` | Список юнитов/систем (подставляются в `%%UNITS%%` placeholder в regex) |
| `patterns` | Regex-паттерны для classify engine (full_code, head_code, tail_code, diameter и т.д.) |
| `classify` | Правила классификации OCR-текста → категория (FULL, HEAD, TAIL, DN, MULTI, FRAG, OTHER) |
| `grouping` | Пространственная сборка блоков (head→tail merge, orphan attach, emit) |
| `noise` | Фильтрация шума (даты, boilerplate, instrument tags) |
| `char_normalization` | Посимвольная замена визуально похожих символов (кириллица↔латиница) |
| `ocr_corrections` | Исправление типичных OCR-ошибок (O→0, кириллица→латиница в digit позициях) |
| `postprocess` | Хуки пост-обработки (split_multi, promote_from_secondary, merge_secondary) |
| `binding` | Привязка кодов к графу: unit_to_classes, class_rules, reclassify |

### 4.2 KKS профиль (`domain_profile_kks.yaml`)

**Назначение:** OCR-профиль для схем Росатома. Коды оборудования — Kraftwerk-Kennzeichensystem (KKS).

**Структура KKS-кода:**

```
{block}{system}{fn}{unit}{num}{suffix}
  │       │     │     │     │     └─ опциональная буква (A, B, ...)
  │       │     │     │     └─ счётчик (2-4 цифры): 017, 201, 002
  │       │     │     └─ агрегат (2 буквы): AA, AP, CT, BR ...
  │       │     └─ функциональный номер (2-3 цифры): 10, 30, 03
  │       └─ система (2-3 буквы): LFN, LAB, LAC ...
  └─ блок (0-2 цифры): 10, 2, 50

Примеры: 10LFN10 AA017, 10LAB30AA201, 2LAC03CT002
```

**meta:**

| Параметр | Значение | Описание |
|----------|---------|----------|
| `name` | `"KKS (Росатом)"` | Человекочитаемое имя |
| `version` | `"2.0"` | Версия формата |
| `languages` | `["en", "ru"]` | Поддерживаемые языки |
| `normalization_direction` | `"cyr_to_lat"` | Нормализация: кириллица → латиница (А→A, С→C) |
| `secondary_script` | `"cyrillic"` | Вторичный скрипт (описания, не коды) |

**units.** Список допустимых 2-буквенных юнитов KKS: AA, AC, AH, AP, AT, AX, BB, BR, BP, BQ, CF, CG, CL, CM, CP, CQ, CR, CT, CY, GF, GH. Подставляются в regex через placeholder `%%UNITS%%`.

**patterns.** Regex-паттерны с ролями:

| Паттерн | Роль | Что ищет |
|---------|------|----------|
| `full_code` | full | Полный KKS-код: блок + система + fn + unit + num |
| `head_code` | head | Головная часть: блок + система + fn |
| `tail_code` | tail | Хвостовая часть: unit + num |
| `diameter` | standalone | Начало строки: Dy/DN/Dv + цифра |
| `diameter_inline` | standalone | Dy/DN внутри строки |
| `fragment_head` | fragment | Неполный head: блок + система + 0-1 цифра |
| `head_loose` | head | Ослабленный head (без word boundary слева) |

**classify.rules.** Цепочка правил (if/elif логика, декларативно):

```
full_code match_count >= 2  → MULTI
full_code matches           → FULL
head_code matches (без tail):
  head_code count >= 2      → MULTI
  + diameter                → HEAD_DN
  иначе                    → HEAD
tail_code matches           → TAIL
diameter match_only         → DN
fragment_head match_only    → FRAG
иначе                      → OTHER
```

Роли для grouping engine: full → [FULL, FULL_BR, MULTI], head → [HEAD, HEAD_DN], tail → [TAIL], standalone → [DN], fragment → [FRAG].

**grouping.passes.** Последовательные проходы пространственной сборки:

| Проход | Source | Target | Действие | Параметры |
|--------|--------|--------|----------|-----------|
| `fragment_completion` | FRAG | HEAD, FULL, TAIL, OTHER | merge + reclassify | max_distance=2.0, direction=any |
| `full_codes` | FULL, FULL_BR | — | emit | — |
| `head_to_tail` | HEAD, HEAD_DN | TAIL | merge + emit | max_distance=3.0, below_only, x_overlap≥0.25, chain (chain_max=2.0, head_between_check) |
| `orphan_tail` | TAIL | HEAD, FULL | attach | max_distance=3.0, any direction |
| `diameters` | DN | — | emit | — |
| `multi_codes` | MULTI | — | emit | — |
| `remaining_heads` | HEAD | — | emit | — |

Расстояния в `max_distance` — в единицах высоты bbox блока (не пиксели).

**noise.rules:**

| Правило | Что фильтрует |
|---------|--------------|
| `instrument_tag` | Коды КИП: FI, LI, TI, PI, LISAC, PISA, FIDA |
| `date` | Даты: 01.01.2024 |
| `company_boilerplate` | Юридический boilerplate: "shall not be disclosed", "Проектная документ..." |
| `file_extension` | Расширения файлов: .pdf, .dwg, .doc |

Пороги шума: `min_length_without_target=2`, `max_length_text_only=25`, `max_word_count_no_target=4`, `max_special_char_ratio_short=0.5`, `short_text_max_length=5`.

**char_normalization.** Направление: `cyr_to_lat`. Заменяет визуально похожие кириллические символы латинскими: А→A, В→B, С→C, Е→E, Н→H, К→K, М→M, О→O, Р→P, Т→T, У→Y, Х→X (+ строчные).

**ocr_corrections:**

| Секция | Назначение |
|--------|-----------|
| `cyrillic_to_latin` | Буквенные позиции: А→A, В→B, С→C и т.д. (полный набор upper+lower) |
| `digit_corrections` | Цифровые позиции: O→0, о→0, О→0, I→1, l→1 |
| `symbol_fixes` | Спецсимволы: (→C, [→C, )→D, ]→J, \|→I |
| `unit_blacklist` | Юниты-исключения (совпадают с диаметрами): DY, DV, DN, DН |
| `known_blocks` | Известные блоки для коррекции "0"→"10": [10, 50] |

**binding.** Привязка распознанных кодов к элементам графа:

| Параметр | Значение | Описание |
|----------|---------|----------|
| `node_max_distance` | `30.0` | Макс. расстояние привязки к узлу (px) |
| `edge_max_distance` | `150.0` | Макс. расстояние привязки к ребру (px) |
| `edge_binding_units` | `["BR"]` | Юниты, привязываемые к рёбрам (трубопроводы) |

**unit_to_classes** — маппинг юнит → допустимые классы оборудования. Примеры: AA → арматура, клапаны, регуляторы, дросселя; AP → насосы; AC → теплообменники, сепараторы, деаэраторы; CF/CG/CL/CM/CP/CQ/CR/CT/CY → датчики; BR → [] (привязка к ребру, не к узлу).

**class_rules** — для каждого класса оборудования определяет: `kks_target` (node/edge/none/reclassify) и `expected_units` (допустимые юниты). Класс `unknow` имеет `kks_target: "reclassify"` с маппингом unit → целевой класс (AA→armatura_electro, AP→nasos, AC→teploobmen и т.д.).

### 4.3 Кириллический профиль (`domain_profile_cyrillic.yaml`)

**Назначение:** OCR-профиль для схем ТЭЦ/Котельных с кириллическими кодами.

**Структура кода:**

```
{блок}-{система}-{номер}{суффикс}
  │        │        │       └─ опционально: К, Р, А, Б, Л, Н, СК
  │        │        └─ 1-4 цифры: 585, 601, 32
  │        └─ 2 кириллические буквы: ПД, ПО, ПП, ВП, КТ ...
  └─ буква + цифра: Т1, Е1, Г1 (может отсутствовать)

Примеры: Т1-ПД-585, ПД-601Р, Е1-ПД-32Л, Т1-ПО-45СК
Диаметры: ⌀50, Ø125, ø20
```

**Ключевые отличия от KKS-профиля:**

| Аспект | KKS | Кириллический |
|--------|-----|--------------|
| Направление нормализации | `cyr_to_lat` (А→A) | `lat_to_cyr` (T→Т) + греческий→кирилл. |
| Разделитель | без разделителя | дефис `-` (+ юникод-варианты) |
| Юниты (системы) | 2 латинские буквы (AA, AP, CT) | 2 кириллические буквы (ПД, ПО, ВП) |
| unit_to_classes | unit определяет тип оборудования | все системы → все классы |
| Формат диаметра | Dy/DN + число | ⌀/Ø + число |
| OCR corrections | cyrillic_to_latin, digit, symbol fixes | block_fixes (71→Т1, [1→Т1 и т.д.) |
| Classify preprocess | нет | clean_html, normalize, block_fixes |
| Classify patterns | single pattern rules | combined `[full_code, bare_code]` с `total_count` |
| Postprocess split | `head_tail_join` | `inline_split` |
| promote_from_secondary | enabled | disabled |

**systems.** 18 кириллических систем: ПД, ПО, ПП, ПР, ВП, КТ, НК, ТК, ВД, НД, КД, ДП, ДР, РД, СК, КН, ПВ, ОК.

**binding.** В кириллическом профиле код системы (ПД, ПО, ...) обозначает функциональную систему станции, а не тип оборудования. Поэтому `unit_to_classes` маппит каждую систему на все типы оборудования (через YAML-якорь `&all_eq`). `edge_binding_units` пуст — трубопроводных кодов (аналог BR) в кириллических схемах нет.

### 4.4 Переключение профиля

Переключение между KKS и кириллическим профилем — одна строка в `thermohydraulics.yaml`. Действует только на legacy-путь привязки в клиенте (вкладка привязки текста): боевой OCR (`worker_ocr`) профиля не читает, распознавание от строки не меняется.

```yaml
ocr:
  # KKS (Росатом):
  domain_profile_path: "configs/projects/thermohydraulics/domain_profile_kks.yaml"
  # Кириллический (ТЭЦ):
# domain_profile_path: "configs/projects/thermohydraulics/domain_profile_cyrillic.yaml"
```

Рестарт воркеров не нужен; клиент перечитывает project YAML при открытии вкладки (в собранном клиенте — `configs/` рядом с exe).

---

## 5. UI Settings

Файл: `ui/services/ui_settings.py`. Класс `UISettings` — singleton-обёртка над `QSettings` (PySide6). Хранилище: реестр Windows (`HKCU\Software\PID\P&ID Pipeline`) или `~/.config/PID/P&ID Pipeline.conf` на Linux.

| Параметр | Тип | Default | Описание |
|----------|-----|---------|----------|
| `autosave/enabled` | bool | `true` | Автосохранение редактора включено |
| `autosave/interval_sec` | int | `120` | Интервал автосохранения (секунды) |

Доступ: `UISettings.instance().autosave_enabled`, `UISettings.instance().autosave_interval_sec`.

**Примечание:** `QSettings` может содержать дополнительные ключи (window geometry, last project и др.), которые управляются Qt автоматически. Здесь документированы только программно используемые параметры pipeline.

---

## 6. Dataclass-маппинг

Каждая секция project YAML парсится в соответствующий dataclass из `app/services/project_loader.py`:

| YAML-секция | Dataclass | Ключевые потребители |
|------------|-----------|---------------------|
| `project` + `cvat` + `classes` + `display_labels` | `ProjectConfig` | Все worker'ы, API, UI |
| `detection.models.{id}` | `DetectionModelConfig` | `worker_detection` (YOLO + SAHI) |
| `detection` | `DetectionConfig` | `ProjectConfig.yolo` (backward compat), UI model selector |
| `segmentation` | `SegmentationConfig` | `worker_segmentation` (UNet++ ensemble) |
| `skeleton` | `SkeletonConfig` | `worker_skeleton` (через `.to_process_config()`) |
| `junction_seg` | `JunctionSegConfig` | `worker_junction` (CenterNet) |
| `contour_extraction` | `ContourExtractionConfig` | `worker_contour` (SAM2) |
| `ocr` | `OcrConfig` | `worker_ocr` (Surya + PaddleOCR) |
| `classes[i]` | `ClassInfo` | Маппинг class_id ↔ name |

**ProjectConfig** агрегирует все вышеперечисленные dataclass'ы и предоставляет convenience-методы: `yolo` (property → default DetectionModelConfig), `num_classes`, `get_cvat_category_id(yolo_class_id)`, `get_class_name(cvat_category_id)`.

**ProjectLoader** — загрузчик с кэшированием. Ключевые методы: `load(project_code)` → `ProjectConfig | None`, `load_all()` → `List[ProjectConfig]`, `list_codes()` → `List[str]`. Глобальный singleton: `get_project_loader()`.
