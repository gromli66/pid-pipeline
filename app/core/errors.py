"""
Доменная иерархия ошибок пайплайна (Волна 0 — фундамент).

Базовый ``PipelineError`` несёт корреляцию (``stage`` / ``diagram_uid`` / ``step``)
и стабильный ``code``, который позже пишется в ``processing_stages.error_code`` и
в строку лога. Листовые типы добавляются в своих волнах по мере надобности
(см. RUNBOOK §5) — здесь только минимальный скелет семейств.
"""

from typing import Optional


class PipelineError(Exception):
    """Базовая ошибка пайплайна.

    Attributes:
        code: стабильный доменный код (пишется в ``error_code`` и в лог).
        message: человекочитаемое сообщение.
        stage: StageType/фаза, где произошёл сбой.
        diagram_uid: диаграмма — для грепаемости по логам.
        step: под-шаг; проставляется ``obs.step()`` при всплытии.
        cause: исходное исключение (при оборачивании неожиданного).
    """

    code: str = "pipeline_error"

    def __init__(
        self,
        message: str,
        *,
        stage: Optional[str] = None,
        diagram_uid: Optional[str] = None,
        step: Optional[str] = None,
        cause: Optional[BaseException] = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.stage = stage
        self.diagram_uid = diagram_uid
        self.step = step
        self.cause = cause


# --- Артефактный I/O ---------------------------------------------------------

class ArtifactMissingError(PipelineError):
    """Ожидаемый входной артефакт не найден на диске."""

    code = "artifact_missing"


class ArtifactWriteError(PipelineError):
    """Не удалось сохранить артефакт фазы."""

    code = "artifact_write_failed"


# --- Модель / инференс -------------------------------------------------------

class ModelLoadError(PipelineError):
    """Не удалось загрузить веса/модель."""

    code = "model_load_failed"


class InferenceError(PipelineError):
    """Сбой во время инференса модели."""

    code = "inference_failed"


class GpuOutOfMemoryError(InferenceError):
    """OOM на устройстве во время инференса."""

    code = "gpu_oom"


# --- Конфигурация проекта/модели (Волна 3) -----------------------------------

class ConfigError(PipelineError):
    """Неверная/отсутствующая конфигурация проекта или модели.

    Пример (detection): проект не найден, или модель детекции не `ensemble`,
    или неизвестная стратегия слияния ансамбля. Ожидаемое предусловие — сбой
    видимый и типизированный, а не сырой ``ValueError``.
    """

    code = "config_invalid"


# --- Скелетизация (Волна 3 — skeleton/graph) ---------------------------------

class SkeletonizationError(PipelineError):
    """Сбой вычисления скелета в COMPUTE-под-шаге.

    Поднимается, когда вход есть, но `skeleton_extension` вернул неуспех, либо
    скелет не создан/нечитаем. Отличается от `ArtifactMissingError` (нет ВХОДА):
    здесь вход валиден, но вычисление не дало корректного выхода. Граф своего
    листа не заводит — внутренние сбои `builder.build()` типизирует `obs.step`.
    """

    code = "skeletonization_failed"


# --- OCR (Волна 3 — ocr/junction/contours/fxml) ------------------------------

class OcrError(PipelineError):
    """Сбой распознавания текста в COMPUTE-под-шаге OCR.

    Поднимается, когда вход валиден (образ/веса на месте), но детекция текста
    (`text_detect`) или распознавание Surya (`recognize`) упали. Отдельный
    воркер `worker_ocr` / отдельная стадия → доменный код `ocr_failed` в
    `/stages` и логах, греппаемый как `skeletonization_failed`. Пустой результат
    (текста нет) — НЕ ошибка; лист только для сбоя вычисления.
    """

    code = "ocr_failed"


class OcrGraphMergeError(OcrError):
    """Свежий результат OCR не влит в граф: граф не читается или не пишется.

    Раньше слияние гасило это и отдавало `0` — тот же ответ, что «сливать
    нечего», и этап зеленел без текста в графе (п. 23, red-team С11). Теперь
    стадия OCR падает с причиной. Повтор задачи бесполезен (граф от него не
    починится, а распознавание заняло бы ещё до ~17 мин CPU): `retryable=False`.
    """

    code = "ocr_graph_merge_failed"
    retryable = False


class OcrRerunBlockedError(OcrGraphMergeError):
    """Повторный OCR на листе старого формата с правками оператора не влит.

    Сервер отказывает в таком прогоне ещё на `POST /ocr/start` (409); сюда
    доходит только мимо гейта (гонка, прямой вызов задачи). Граф не тронут,
    оператор видит причину в упавшей стадии, а не «готово» без нового текста.
    """

    code = "ocr_rerun_blocked"


# --- CVAT (Волна 1) ----------------------------------------------------------

class CVATError(PipelineError):
    """Базовая ошибка интеграции с CVAT."""

    code = "cvat_error"


class CVATConnectionError(CVATError):
    """Не удалось соединиться с CVAT."""

    code = "cvat_connection"


class CVATTimeoutError(CVATError):
    """Таймаут при обращении к CVAT."""

    code = "cvat_timeout"


class CVATRequestError(CVATError):
    """CVAT вернул ошибочный HTTP-статус (4xx/5xx)."""

    code = "cvat_request"


class CVATImportError(CVATError):
    """Сбой импорта аннотаций в CVAT."""

    code = "cvat_import"


class CVATExportError(CVATError):
    """Сбой экспорта/скачивания аннотаций из CVAT."""

    code = "cvat_export"


class CVATLabelMismatchError(PipelineError):
    """Метка из выгрузки CVAT не сопоставилась ни с одним классом проекта.

    Намеренно НЕ наследник `CVATError`: транспорт отработал, аннотации получены —
    разошлись метки проекта в CVAT и `classes`/`display_labels` в YAML (метку
    переименовали руками, добавили свою, либо правили `display_labels` после
    создания проекта). Чинится оператором в CVAT, а не повтором запроса, поэтому
    семейство отдельное — как у `StageStateError`.
    """

    code = "cvat_label_unknown"


# --- Состояние пайплайна -----------------------------------------------------

class StageStateError(PipelineError):
    """Операция запрошена в неверном статусе диаграммы (нарушено предусловие).

    Пример: подтверждение bbox, когда статус уже `skeletonizing`, а не
    `validating_bbox`. Ожидаемая ситуация — логируется как warning, без traceback.
    """

    code = "stage_state_invalid"


# --- Upload (Волна 3 — upload/frame) -----------------------------------------

class InvalidUploadError(PipelineError):
    """Загруженный файл нечитаем/повреждён.

    Не ``ArtifactMissingError`` — файл ЕСТЬ (получен в теле запроса), но контент
    невалиден: битый/пустой PDF, номер страницы вне диапазона, изображение не
    декодируется PIL. Пользовательский upload — единственное место пайплайна,
    где вход не был провалидирован предыдущей стадией.
    """

    code = "invalid_upload"
