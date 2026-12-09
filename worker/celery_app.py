"""
Celery Application Configuration.
"""

import logging
import os
import sys

from celery import Celery
from celery.signals import (
    setup_logging as celery_setup_logging, worker_process_init, task_prerun, task_postrun,
    before_task_publish,
)

from app.core.logging import get_logger, setup_logging
from app.core import obs

# Получаем настройки из переменных окружения
CELERY_BROKER_URL = os.getenv("CELERY_BROKER_URL", "redis://localhost:6380/0")
CELERY_RESULT_BACKEND = os.getenv("CELERY_RESULT_BACKEND", "redis://localhost:6380/0")

# Ручное распознавание текста (п. 21 плана работ) — ЕДИНСТВЕННОЕ место, где заданы
# очередь, имя задачи и сроки. Оператор выделил область в клиенте и ждёт ответа,
# поэтому задача идёт не в общую очередь `ocr` (там автоматический OCR листа до
# ~55 мин в однопоточном воркере), а в свою, которую слушает отдельный сервис
# `worker_ocr_manual` (docker-compose.yml; `-Q` там сверяется тестом
# tests/test_ocr_manual_queue.py).
OCR_MANUAL_QUEUE = "ocr_manual"
OCR_MANUAL_TASK = "worker.tasks.ocr.task_recognize_boxes"
#
# Сроки связаны одним неравенством (его держит тест):
#     EXPIRES + TIME_LIMIT + 3 <= TIMEOUT,  SOFT_LIMIT < TIME_LIMIT
# (запас 3 с — на запись результата: без него задача, снятая жёстким лимитом
# на границе, отвечала бы позже, чем API перестаёт ждать)
# Задача, начатая не позже срока жизни сообщения, сама останавливается мягким
# лимитом и отдаёт оператору понятную ошибку раньше, чем API перестанет ждать.
# Поэтому API бегущую задачу НЕ прерывает (revoke без terminate): сигнал в
# дочерний процесс billiard оставляет в нём флаги «завершение под контролем», и
# его последующая настоящая гибель (OOM, segfault) не логируется (red-team п. 21).
#: Сколько API ждёт ответа воркера, считая от постановки в очередь.
OCR_MANUAL_TIMEOUT_S = 180
#: Мягкий лимит задачи: `SoftTimeLimitExceeded` → «выделите меньше областей».
OCR_MANUAL_SOFT_LIMIT_S = 157
#: Жёсткий лимит — страховка, если мягкий не сработал (Surya в C-коде долго не
#: отдаёт управление интерпретатору). Убивает дочерний процесс вместе с кэшем Surya.
OCR_MANUAL_TIME_LIMIT_S = 167
#: Срок жизни сообщения. Воркер проверяет его, когда ЗАБИРАЕТ сообщение из Redis
#: и когда отдаёт его в пул, но не после: сообщение, уже переданное в пул, ждёт
#: свободного процесса и выполнится, даже просроченное. Поэтому у задачи
#: `acks_late=True` (worker/tasks/ocr.py): пока процесс занят, неподтверждённое
#: сообщение держит единственный слот предвыборки (prefetch 1 × concurrency 1), и
#: следующее не забирается до освобождения — тогда срок и отзыв проверяются.
#: Но занятый воркер проверит срок лишь после конца чужой задачи, поэтому API
#: не ждёт этого: не STARTED к EXPIRES + 2 с — отзыв и отказ «занят» сразу
#: (app/api/ocr.py). Пока сервис лежит, запросы не копятся. Сравнение — по
#: часам API и воркера; на одном сервере это одни часы.
OCR_MANUAL_EXPIRES_S = 10
#: Предел одного обращения API к брокеру/хранилищу результатов (постановка,
#: чтение состояния, отзыв). Мёртвый Redis держит такой вызов ~64 с (повторы
#: переподключения celery), а клиент ждёт ответа 200 с (ui/services/api_client.py).
OCR_MANUAL_BROKER_CALL_S = 5

# Создаём Celery приложение
celery_app = Celery(
    "pid_pipeline",
    broker=CELERY_BROKER_URL,
    backend=CELERY_RESULT_BACKEND,
    include=[
        "worker.tasks.detection",
        "worker.tasks.direction",
        "worker.tasks.segmentation",
        "worker.tasks.skeleton",
        "worker.tasks.junction",
        "worker.tasks.graph",
        "worker.tasks.ocr",
        "worker.tasks.contours",
        "worker.tasks.layout",
    ],
    # Поколение листа (В4, 0014): задача из прошлого поколения не коммитит записи.
    task_cls="worker.utils.generation_guard:GenerationGuardedTask",
)

# Конфигурация
celery_app.conf.update(
    # Сериализация
    task_serializer="json",
    accept_content=["json"],
    result_serializer="json",

    # Временная зона
    timezone="UTC",
    enable_utc=True,

    # Таймауты
    task_time_limit=3600,  # 1 час максимум на задачу
    task_soft_time_limit=3300,  # Мягкий лимит 55 минут

    # Окно невидимости брокера (пункт 1.2 · Б10). До его истечения Redis не
    # выдаёт сообщение второй раз; при task_acks_late подтверждение приходит
    # только по завершении задачи. Значение ОБЯЗАНО быть больше самого длинного
    # time_limit (детекция — 5400, detection.py:56), иначе брокер переоткрывает
    # длинную задачу и на CPU-сервере считаются две сразу. Дефолт kombu — 3600,
    # то есть меньше детекции в 1.5 раза и ровно на границе у сегментации и OCR.
    # Стенд: tools/redelivery_bench.py, инвариант заперт тестом.
    broker_transport_options={"visibility_timeout": 7200},

    # Retry
    task_acks_late=True,  # Подтверждение после выполнения
    task_reject_on_worker_lost=True,
    # Обрыв связи воркера с Redis (перезапуск контейнера redis, сеть): kombu
    # возвращает неподтверждённые сообщения в очередь, а дочерний процесс по
    # умолчанию продолжает считать — после переподключения тот же id берёт
    # второй процесс, и этап считается дважды. С этим флагом Celery снимает
    # (SIGTERM) свои незавершённые acks_late-задачи при обрыве, поэтому
    # повторная доставка с тем же id значит «прежний исполнитель мёртв» —
    # на этом стоит `worker/utils/stage_claim.py` («своя RUNNING-строка =
    # исполнитель потерян»). Red-team шага 3, круг 3; инвариант заперт тестом.
    worker_cancel_long_running_tasks_on_connection_loss=True,

    # Очереди
    task_default_queue="default",
    task_queues={
        "default": {},
        "gpu": {},   # GPU detection/segmentation/junction
        "ocr": {},   # OCR worker (separate container)
        OCR_MANUAL_QUEUE: {},  # ручной OCR (п. 21) — сервис worker_ocr_manual
        "sam2": {},  # SAM2 contour extraction (same worker as gpu)
    },

    # Worker
    worker_prefetch_multiplier=1,  # Для GPU задач лучше 1
    worker_concurrency=2,
)

# Роутинг задач по очередям
celery_app.conf.task_routes = {
    # Точное имя сильнее шаблона `worker.tasks.ocr.*` ниже (п. 21).
    OCR_MANUAL_TASK: {"queue": OCR_MANUAL_QUEUE},
    "worker.tasks.detection.*": {"queue": "gpu"},
    "worker.tasks.direction.*": {"queue": "gpu"},
    "worker.tasks.segmentation.*": {"queue": "gpu"},
    "worker.tasks.skeleton.*": {"queue": "default"},
    "worker.tasks.junction.*": {"queue": "gpu"},
    "worker.tasks.graph.*": {"queue": "default"},
    "worker.tasks.ocr.*": {"queue": "ocr"},
    "worker.tasks.contours.*": {"queue": "sam2"},
    "worker.tasks.layout.*": {"queue": "default"},
}


class _StdoutToLogger:
    """Мост stdout→logging: строки print() уходят в лог (тегируются ContextFilter).

    fileno/isatty делегируются исходному потоку, чтобы не ломать библиотеки,
    которым нужен реальный дескриптор (subprocess, C-расширения).
    """

    def __init__(self, logger: logging.Logger, original, level: int = logging.INFO):
        self._logger = logger
        self._original = original
        self._level = level
        self._buf = ""

    def write(self, msg: str) -> int:
        self._buf += msg
        while "\n" in self._buf:
            line, self._buf = self._buf.split("\n", 1)
            if line.strip():
                self._logger.log(self._level, line)
        return len(msg)

    def flush(self) -> None:
        if self._buf.strip():
            self._logger.log(self._level, self._buf.rstrip())
        self._buf = ""

    def isatty(self) -> bool:
        return False

    def fileno(self) -> int:
        return self._original.fileno()

    def __getattr__(self, name):
        return getattr(self._original, name)


@celery_setup_logging.connect
def _use_project_logging(**_kwargs) -> None:
    """Забрать настройку логов у Celery целиком.

    Без этого Celery хайджекает root-логгер и наш формат/ContextFilter в задачах
    теряется (видно по смоуку: логи задач в celery-формате, без блока uid=...).
    """
    setup_logging()


@worker_process_init.connect
def _init_worker_logging(**_kwargs) -> None:
    """После fork: наш формат/фильтр логов + мост stdout→logging в каждом воркере.

    Порядок важен: setup_logging() сначала (хендлер захватывает реальный stdout),
    только потом подменяем sys.stdout — иначе цикл лог→stdout→лог.
    """
    setup_logging()
    sys.stdout = _StdoutToLogger(get_logger("worker.stdout"), sys.stdout)


@task_prerun.connect
def _reset_obs_context(**_kwargs) -> None:
    """Обнулить корреляционный контекст перед каждой задачей.

    ``contextvars`` в prefork-воркере не сбрасывается между задачами → без этого
    неинструментированная стадия наследует uid/phase/task предыдущей (смоук Волны 4:
    skeleton логировался с контекстом detection). Инструментированные задачи затем
    зовут ``obs.bind`` поверх чистого контекста — поведение то же.
    """
    obs.reset()
    # Поколение листа — тоже с чистого листа (контекст процесса переживает задачу).
    from worker.utils import generation_guard, stage_claim
    generation_guard.release()
    stage_claim._claim.set(None)


@task_postrun.connect
def _release_generation(**_kwargs) -> None:
    """Номер поколения задачи — только на время задачи (В4, 0014).

    `after_return` для Retry/Ignore не зовётся — поэтому сигнал, он в `finally`.
    Заявка этапа (Ф9), не ставшая стадией, снимается ПОСЛЕ номера: удаление
    своей PENDING-строки — не запись результата, сторож её не судит.
    """
    from worker.utils import generation_guard, stage_claim
    generation_guard.release()
    stage_claim.release()


@before_task_publish.connect
def _stamp_generation(headers=None, body=None, **_kwargs) -> None:
    """Повтор и следующий этап, поставленные из задачи, несут её номер поколения."""
    from worker.utils import generation_guard
    generation_guard.stamp_publish(headers, body)


def _install_generation_guard() -> None:
    from worker.utils import generation_guard
    generation_guard.install()


_install_generation_guard()
