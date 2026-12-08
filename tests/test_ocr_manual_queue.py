"""Ручное распознавание текста — своя очередь и свой процесс (п. 21 плана работ).

Оператор выделил область в клиенте и ждёт ответа. Раньше задача шла в общую
очередь `ocr`, которую слушает однопроцессный `worker_ocr` (`--concurrency=1`),
и стояла за автоматическим OCR листа — до ~55 минут. Теперь:

* задача маршрутизируется в очередь `OCR_MANUAL_QUEUE`, её слушает отдельный
  сервис compose `worker_ocr_manual` (тот же образ, свой healthcheck);
* у сообщения есть срок жизни (`expires`) — пока сервис лежит, запросы не
  копятся и не выполняются вхолостую после подъёма;
* задача останавливается своим мягким лимитом раньше, чем API перестанет
  ждать, и оператор получает понятное «выделите меньше областей» (504);
* не начатую к сроку жизни сообщения (+2 с) задачу API отзывает сразу и
  отвечает «сервис занят» — воркер сам проверил бы срок лишь после чужой задачи;
* начатую API ждёт до общего срока; не дождался — сервис умер (живую
  остановил бы её лимит): отзыв (revoke БЕЗ terminate: сигнал в дочерний
  процесс billiard ломал бы учёт его гибели) и 504 с причиной по состоянию,
  прочитанному до отзыва; Redis недоступен — 503, и ответ приходит раньше
  таймаута клиента;
* имя очереди, имя задачи и сроки заданы одним местом — `worker/celery_app.py`.
  Тесты ниже краснеют, если литерал всплывёт где-то ещё или `-Q` сервиса
  разойдётся с константой.
"""
import ast
import asyncio
import re
import sys
import time
import types
import uuid
import warnings
from pathlib import Path

import pytest
from fastapi import HTTPException

yaml = pytest.importorskip("yaml")

from celery.exceptions import (  # noqa: E402
    SoftTimeLimitExceeded, TaskRevokedError, TimeLimitExceeded,
    TimeoutError as CeleryTimeout,
)
from redis.exceptions import ConnectionError as RedisConnectionError  # noqa: E402

import app.api.ocr as ocr_api  # noqa: E402
from app.models import Diagram, DiagramStatus  # noqa: E402
from worker import celery_app as celery_mod  # noqa: E402
from worker.celery_app import (  # noqa: E402
    OCR_MANUAL_BROKER_CALL_S, OCR_MANUAL_EXPIRES_S, OCR_MANUAL_QUEUE,
    OCR_MANUAL_SOFT_LIMIT_S, OCR_MANUAL_TASK, OCR_MANUAL_TIME_LIMIT_S,
    OCR_MANUAL_TIMEOUT_S, celery_app,
)

REPO = Path(__file__).resolve().parents[1]
COMPOSE = REPO / "docker-compose.yml"
SERVICE = "worker_ocr_manual"
AUTO_SERVICE = "worker_ocr"
UID = uuid.UUID("c5000000-2121-2222-3333-444455556666")

# Абсолютные числа брифа п. 21 — записаны отдельно от кода, чтобы тест краснел
# при расхождении, а не подстраивался под него.
TIMEOUT_S = 180


# ── маршрут и константы ────────────────────────────────────────────────────

def test_manual_task_routes_to_its_own_queue():
    route = celery_app.amqp.router.route({}, OCR_MANUAL_TASK)
    assert route["queue"].name == OCR_MANUAL_QUEUE
    assert OCR_MANUAL_QUEUE != "ocr", "ручной OCR снова в общей очереди авто-OCR"
    assert OCR_MANUAL_QUEUE in celery_app.conf.task_queues


def test_auto_ocr_stays_in_ocr_queue():
    route = celery_app.amqp.router.route({}, "worker.tasks.ocr.task_run_ocr")
    assert route["queue"].name == "ocr"


def test_timeout_and_expiry_numbers():
    assert OCR_MANUAL_TIMEOUT_S == TIMEOUT_S
    assert 0 < OCR_MANUAL_EXPIRES_S
    # Мягкий лимит заметно короче ожидания API: оператор получает «долго,
    # выделите меньше» от самой задачи, а не немой таймаут API.
    assert OCR_MANUAL_SOFT_LIMIT_S <= OCR_MANUAL_TIMEOUT_S - 10
    assert OCR_MANUAL_SOFT_LIMIT_S < OCR_MANUAL_TIME_LIMIT_S
    # Задача, начатая к сроку жизни сообщения, кончается (даже жёстким лимитом)
    # не позже, чем API перестаёт ждать — API её прерывать незачем.
    # Запас ≥3 с — на запись результата после жёсткого лимита на границе.
    assert OCR_MANUAL_EXPIRES_S + OCR_MANUAL_TIME_LIMIT_S + 3 <= OCR_MANUAL_TIMEOUT_S


def _client_timeout_s() -> float:
    src = (REPO / "ui" / "services" / "api_client.py").read_text(encoding="utf-8")
    body = src[src.index("def recognize_boxes("):]
    body = body[:body.index("\n    def ", 1)]
    return float(re.search(r"timeout=([0-9.]+)", body).group(1))


def test_api_answers_before_client_gives_up():
    """Худший путь API: общий срок (постановка, первое ожидание и чтение
    состояния — внутри него) + до 1 с минимального второго ожидания + 2 с
    внешнего предела + чтение состояния и отзыв (каждое — не дольше
    OCR_MANUAL_BROKER_CALL_S). Мёртвый Redis держит вызов celery ~64 с — без
    пределов ответ ушёл бы после таймаута клиента."""
    worst = OCR_MANUAL_TIMEOUT_S + 1 + 2 + 2 * OCR_MANUAL_BROKER_CALL_S
    assert worst < _client_timeout_s()


def test_manual_task_options():
    import worker.tasks.ocr  # noqa: F401 — регистрация задач

    task = celery_app.tasks[OCR_MANUAL_TASK]
    assert task.name == OCR_MANUAL_TASK
    assert task.soft_time_limit == OCR_MANUAL_SOFT_LIMIT_S
    assert task.time_limit == OCR_MANUAL_TIME_LIMIT_S
    # Подтверждение после выполнения: пока процесс занят, следующее сообщение
    # остаётся в Redis, и воркер при выдаче проверит его срок/отзыв (а не
    # выполнит просроченным из буфера пула).
    assert task.acks_late is True
    # Гибель процесса — ошибка оператору, а не повтор.
    assert task.reject_on_worker_lost is False
    # STARTED различает «сервис не взял» и «не уложился» в ответе API.
    assert task.track_started is True


def test_broker_window_scanner_sees_the_real_limit():
    """Статический сканер окна брокера читает лимит ручной задачи верно."""
    import worker.tasks.ocr  # noqa: F401
    from tools.redelivery_bench import task_time_limits

    assert task_time_limits()[OCR_MANUAL_TASK] == celery_app.tasks[OCR_MANUAL_TASK].time_limit


def _string_constants(path: Path):
    with warnings.catch_warnings():  # чужие `\p` в строках репозитория — не наш шум
        warnings.simplefilter("ignore")
        tree = ast.parse(path.read_text(encoding="utf-8"))
    return [n for n in ast.walk(tree)
            if isinstance(n, ast.Constant) and isinstance(n.value, str)]


def test_queue_and_task_names_live_in_one_place():
    """Литерал очереди/имени задачи — только в worker/celery_app.py."""
    offenders = []
    for path in sorted(list((REPO / "app").rglob("*.py"))
                       + list((REPO / "worker").rglob("*.py"))
                       + list((REPO / "modules").rglob("*.py"))):
        if path == Path(celery_mod.__file__).resolve():
            continue
        for node in _string_constants(path):
            if node.value in (OCR_MANUAL_QUEUE, OCR_MANUAL_TASK):
                offenders.append(f"{path.relative_to(REPO)}:{node.lineno} {node.value!r}")
    assert not offenders, "имя ручного OCR задано вне worker/celery_app.py:\n" + "\n".join(offenders)


def test_constants_defined_once_in_celery_app():
    consts = [n.value for n in _string_constants(Path(celery_mod.__file__))]
    assert consts.count(OCR_MANUAL_QUEUE) == 1
    assert consts.count(OCR_MANUAL_TASK) == 1


# ── compose ────────────────────────────────────────────────────────────────

@pytest.fixture(scope="module")
def services():
    return yaml.safe_load(COMPOSE.read_text(encoding="utf-8"))["services"]


@pytest.fixture(scope="module")
def manual(services):
    assert SERVICE in services, "сервис ручного OCR исчез из docker-compose.yml"
    return services[SERVICE]


def _opt(command, flag):
    return command[command.index(flag) + 1]


def test_manual_service_uses_the_ocr_image(manual, services):
    assert manual["build"] == services[AUTO_SERVICE]["build"]
    assert "image" not in manual


def test_manual_service_listens_only_its_queue(manual):
    command = manual["command"]
    assert isinstance(command, list)
    assert command[:4] == ["celery", "-A", "worker.celery_app", "worker"]
    assert _opt(command, "-Q") == OCR_MANUAL_QUEUE, (
        "-Q сервиса разошёлся с OCR_MANUAL_QUEUE (worker/celery_app.py)")
    assert "--concurrency=1" in command
    # Кэш Surya на процесс (п. 45): перезапуск дочернего процесса его терял бы.
    assert not any(c.startswith("--max-tasks-per-child") for c in command)


def test_auto_ocr_worker_does_not_listen_manual_queue(services):
    auto = services[AUTO_SERVICE]
    assert "command" not in auto, "CMD образа worker_ocr перебит в compose"
    dockerfile = (REPO / auto["build"]["dockerfile"]).read_text(encoding="utf-8")
    cmd = " ".join(dockerfile.split('CMD ["celery"', 1)[1].split())
    assert '"-Q", "ocr"]' in cmd
    assert OCR_MANUAL_QUEUE not in cmd


def test_manual_service_has_healthcheck(manual):
    hc = manual["healthcheck"]
    test = " ".join(hc["test"])
    node = _opt(manual["command"], "-n").split("@")[0]
    assert "inspect ping" in test
    assert f"-d {node}@$$HOSTNAME" in test, "healthcheck пингует не тот узел"
    for key in ("interval", "timeout", "retries"):
        assert key in hc


#: Переменные авто-OCR, которые ручному пути не нужны (детекции в нём нет)
#: или заданы у него сознательно иначе (батч — см. ниже).
AUTO_ONLY_ENV = {"SKIP_SURYA_CROPS", "TEXT_YOLO_WEIGHTS", "RECOGNITION_BATCH_SIZE"}
#: Ручные области мелкие и их единицы; меньший батч держит пик памяти второй
#: копии Surya ниже, не замедляя обычный запрос (red-team п. 21, предел не замерен).
MANUAL_RECOGNITION_BATCH = 16
AUTO_ONLY_VOLUMES = {"./models/text_detect:/models/text_detect:ro"}


def test_manual_and_auto_ocr_share_configuration(manual, services):
    """Окружение и тома скопированы с worker_ocr — расхождение даст разный текст
    в ручном и авто-режиме (OCR_WHITEN, батчи, устройство, кэши моделей)."""
    auto = services[AUTO_SERVICE]
    manual_env = set(manual["environment"])
    for e in auto["environment"]:
        if e.split("=", 1)[0] not in AUTO_ONLY_ENV:
            assert e in manual_env, f"worker_ocr_manual разошёлся с worker_ocr: {e}"
    manual_vols = set(manual["volumes"])
    for v in auto["volumes"]:
        if v not in AUTO_ONLY_VOLUMES:
            assert v in manual_vols, f"том worker_ocr не смонтирован в ручном: {v}"


def test_manual_service_recognition_batch_is_small(manual, services):
    env = dict(e.split("=", 1) for e in manual["environment"])
    auto = dict(e.split("=", 1) for e in services[AUTO_SERVICE]["environment"])
    assert int(env["RECOGNITION_BATCH_SIZE"]) == MANUAL_RECOGNITION_BATCH
    assert int(env["RECOGNITION_BATCH_SIZE"]) < int(auto["RECOGNITION_BATCH_SIZE"])
    # предел памяти не ставим, пока он не замерен (п. 35)
    assert "mem_limit" not in manual


def test_manual_service_sees_surya_weights_and_sheets(manual, services):
    vols = set(manual["volumes"])
    for v in services[AUTO_SERVICE]["volumes"]:
        if "datalab" in v or "hf_cache" in v or v.startswith("./storage"):
            assert v in vols, v
    env = {e.split("=", 1)[0] for e in manual["environment"]}
    for name in ("DATABASE_URL", "CELERY_BROKER_URL", "CELERY_RESULT_BACKEND",
                 "STORAGE_PATH", "PROJECTS_CONFIG_DIR", "HF_HOME"):
        assert name in env, name


def test_compose_config_is_valid():
    import shutil
    import subprocess

    if shutil.which("docker") is None:
        pytest.skip("docker не установлен")
    proc = subprocess.run(["docker", "compose", "config", "-q"], cwd=REPO,
                          capture_output=True, text=True, timeout=60)
    if proc.returncode != 0 and "docker compose" in proc.stderr and "unknown" in proc.stderr:
        pytest.skip("нет плагина docker compose")
    assert proc.returncode == 0, proc.stderr


# ── эндпоинт /recognize ────────────────────────────────────────────────────

class _FakeResult:
    def __init__(self, value):
        self._value = value

    def scalar_one_or_none(self):
        return self._value


class _FakeDB:
    def __init__(self, diagram):
        self.diagram = diagram

    async def execute(self, _stmt):
        return _FakeResult(self.diagram)


def _diagram():
    d = Diagram()
    d.uid = UID
    d.status = DiagramStatus("ocr_completed")
    d.error_stage = None
    d.error_message = None
    d.project_code = "thermohydraulics"
    return d


class _Fail:
    """Задача упала на воркере: `get(propagate=False)` возвращает исключение
    значением (а с propagate=True бросил бы его)."""

    def __init__(self, exc):
        self.exc = exc


class _AsyncResult:
    """Подделка AsyncResult. `gets` — исходы вызовов get по порядку (последний
    повторяется): значение, `_Fail(exc)` или исключение инфраструктуры (бросается)."""
    id = "manual-task"

    def __init__(self, *gets, state="PENDING", revoke_error=None,
                 state_delay=0.0, revoke_delay=0.0, sleep_on_timeout=False):
        self._gets = list(gets) or [[]]
        self._state = state
        self._revoke_error = revoke_error
        self._state_delay = state_delay
        self._revoke_delay = revoke_delay
        self._sleep_on_timeout = sleep_on_timeout
        self.revoked = []
        self.get_timeouts = []

    def get(self, timeout=None, propagate=True):
        self.get_timeouts.append(timeout)
        out = self._gets.pop(0) if len(self._gets) > 1 else self._gets[0]
        if isinstance(out, _Fail):
            if propagate:
                raise out.exc
            return out.exc
        if isinstance(out, CeleryTimeout) and self._sleep_on_timeout:
            time.sleep(timeout)
        if isinstance(out, BaseException):
            raise out
        return out

    def revoke(self, **kwargs):
        time.sleep(self._revoke_delay)
        if self._revoke_error:
            raise self._revoke_error
        self.revoked.append(kwargs)
        # celery 5.6: отзыв сам пишет REVOKED в хранилище результатов.
        if not isinstance(self._state, BaseException):
            self._state = "REVOKED"

    @property
    def state(self):
        time.sleep(self._state_delay)
        if isinstance(self._state, BaseException):
            raise self._state
        return self._state


ITEMS = [{"bbox": [1, 2, 3, 4], "text": "KKS", "confidence": 0.9}]


@pytest.fixture
def broker(monkeypatch):
    sent = []
    holder = {"result": _AsyncResult([]), "error": None, "delay": 0.0}

    def _send_task(name, *args, **kwargs):
        time.sleep(holder["delay"])
        if holder["error"]:
            raise holder["error"]
        sent.append((name, kwargs))
        return holder["result"]

    monkeypatch.setattr(celery_app, "send_task", _send_task)
    holder["sent"] = sent
    return holder


def _call(boxes=((1, 2, 3, 4),)):
    return asyncio.run(ocr_api.recognize_ocr_boxes(
        UID, payload={"boxes": [list(b) for b in boxes]}, db=_FakeDB(_diagram())))


def _run_timed(coro):
    """Время до ОТВЕТА. `asyncio.run` в конце ждёт брошенные потоки
    (`shutdown_default_executor`), а uvicorn — нет; поэтому свой цикл."""
    loop = asyncio.new_event_loop()
    t0 = time.monotonic()
    try:
        return loop.run_until_complete(coro), time.monotonic() - t0
    except HTTPException as e:
        return e, time.monotonic() - t0
    finally:
        loop.close()  # исполнитель — shutdown(wait=False)


def _call_timed():
    out, elapsed = _run_timed(ocr_api.recognize_ocr_boxes(
        UID, payload={"boxes": [[1, 2, 3, 4]]}, db=_FakeDB(_diagram())))
    assert isinstance(out, HTTPException), "ожидался отказ API"
    return out, elapsed


def test_recognize_sends_to_manual_queue_with_expiry(broker):
    broker["result"] = _AsyncResult(ITEMS)
    assert _call() == {"results": ITEMS}
    [(name, kwargs)] = broker["sent"]
    assert name == OCR_MANUAL_TASK
    assert kwargs["queue"] == OCR_MANUAL_QUEUE
    assert kwargs["expires"] == OCR_MANUAL_EXPIRES_S
    assert kwargs["args"] == [str(UID), [[1, 2, 3, 4]]]
    assert broker["result"].revoked == []


# ── 🟡1: не начато к сроку жизни сообщения — отказ сразу ─────────────────────

@pytest.mark.parametrize("state", ["PENDING", "REVOKED"])
def test_not_started_by_expiry_is_refused_fast(broker, monkeypatch, state, caplog):
    """Воркер занят чужой задачей (PENDING) или уже снял сообщение (REVOKED) к сроку
    жизни. API не ждёт 180 с (воркер снимет просроченное лишь после чужой
    задачи), а отзывает его, пишет warning и сразу отвечает «занят»."""
    monkeypatch.setattr(celery_mod, "OCR_MANUAL_EXPIRES_S", 0.2)
    broker["result"] = ar = _AsyncResult(CeleryTimeout("t"), state=state,
                                         sleep_on_timeout=True)
    with caplog.at_level("WARNING"):
        exc, elapsed = _call_timed()
    assert exc.status_code == 504
    assert "не начато" in exc.detail and "занят" in exc.detail
    assert str(TIMEOUT_S) not in exc.detail, "ложное «180 с»: ждали ~срок жизни"
    assert elapsed < 0.2 + 2 + 1, elapsed
    assert ar.revoked == [{}]
    assert len(ar.get_timeouts) == 1
    warn = [r.getMessage() for r in caplog.records
            if r.levelname == "WARNING" and "not started" in r.getMessage()]
    assert warn and str(UID) in warn[0] and ar.id in warn[0] and state in warn[0]


def test_started_task_is_waited_for_until_deadline(broker):
    """Задача начата к сроку жизни — ждём до общего срока, не отзываем."""
    broker["result"] = ar = _AsyncResult(CeleryTimeout("t"), ITEMS, state="STARTED")
    assert _call() == {"results": ITEMS}
    first, second = ar.get_timeouts
    assert first == pytest.approx(OCR_MANUAL_EXPIRES_S + 2)
    assert second > OCR_MANUAL_TIMEOUT_S - OCR_MANUAL_EXPIRES_S - 5
    assert ar.revoked == []


def test_second_wait_counts_from_dispatch(broker):
    """Общий срок — от постановки: медленная постановка и первое ожидание
    вычитаются, иначе ответ уйдёт позже таймаута клиента."""
    broker["delay"] = 0.5
    broker["result"] = ar = _AsyncResult(CeleryTimeout("t"), ITEMS, state="STARTED")
    assert _call() == {"results": ITEMS}
    assert ar.get_timeouts[1] <= OCR_MANUAL_TIMEOUT_S - 0.4


# ── 🟡2: начатая и без ответа к общему сроку — сервис умер ───────────────────

@pytest.mark.parametrize("state, phrase", [
    ("STARTED", "перестал отвечать"),
    ("SUCCESS", "не получен"),
])
def test_deadline_after_start_revokes_and_explains(broker, state, phrase, caplog):
    broker["result"] = ar = _AsyncResult(CeleryTimeout("t"), state=state)
    with pytest.raises(HTTPException) as exc, caplog.at_level("WARNING"):
        _call()
    assert exc.value.status_code == 504
    assert phrase in exc.value.detail
    assert "меньше областей" not in exc.value.detail
    # Отзыв без terminate: живую задачу останавливает её лимит.
    assert ar.revoked == [{}]
    assert len(ar.get_timeouts) == 2
    if state == "STARTED":
        rec = [r for r in caplog.records if r.levelname == "ERROR"]
        assert rec and str(UID) in rec[0].getMessage() and ar.id in rec[0].getMessage()


def test_reason_is_taken_before_revoke():
    """Отзыв сам пишет REVOKED: причина по состоянию ПОСЛЕ него назвала бы
    начатую задачу «не начато». Состояние читается до отзыва."""
    for before, phrase, wrong in (("STARTED", "перестал отвечать", "не начато"),
                                  ("PENDING", "не начато", "перестал отвечать")):
        ar = _AsyncResult(CeleryTimeout("t"), state=before)
        detail = asyncio.run(ocr_api._abandon_manual_ocr(ar, UID))
        assert phrase in detail and wrong not in detail, (before, detail)
        assert ar.revoked == [{}]


def test_received_is_not_a_known_state():
    """RECEIVED без событий воркера не пишется — в причинах ему не место."""
    assert '"RECEIVED"' not in (REPO / "app" / "api" / "ocr.py").read_text(encoding="utf-8")


def test_api_never_sends_terminate():
    """Ни один вызов revoke в API ручного OCR не несёт terminate/signal."""
    tree = ast.parse((REPO / "app" / "api" / "ocr.py").read_text(encoding="utf-8"))
    uses = 0
    for call in (n for n in ast.walk(tree) if isinstance(n, ast.Call)):
        # прямой вызов x.revoke(...)
        if getattr(call.func, "attr", None) == "revoke":
            uses += 1
            assert not call.args and not call.keywords, ast.unparse(call)
        # передача метода в поток: to_thread(x.revoke, ...)
        if any(getattr(a, "attr", None) == "revoke" for a in call.args):
            uses += 1
            assert len(call.args) == 1 and not call.keywords, ast.unparse(call)
    assert uses, "отзыв пропал из API"
    # и сигнала мягкого лимита в API больше нет ни в каком виде
    assert "SIGUSR1" not in (REPO / "app" / "api" / "ocr.py").read_text(encoding="utf-8")


def test_expired_by_worker_is_the_same_refusal(broker):
    broker["result"] = ar = _AsyncResult(_Fail(TaskRevokedError("expired")), state="REVOKED")
    with pytest.raises(HTTPException) as exc:
        _call()
    assert exc.value.status_code == 504
    assert "не начато" in exc.value.detail
    assert ar.revoked == []


@pytest.mark.parametrize("error", [
    SoftTimeLimitExceeded("Ручное распознавание 40 обл. не уложилось в 160 с"),
    TimeLimitExceeded(170),
], ids=["soft", "hard"])
def test_time_limit_gives_operator_a_clear_answer(broker, error):
    """Задача остановлена своим лимитом — оператору «долго, выделите меньше»,
    API ничего не отзывает."""
    broker["result"] = ar = _AsyncResult(_Fail(error), state="FAILURE")
    with pytest.raises(HTTPException) as exc:
        _call()
    assert exc.value.status_code == 504
    assert str(OCR_MANUAL_SOFT_LIMIT_S) in exc.value.detail
    assert "меньше областей" in exc.value.detail
    assert ar.revoked == []


def test_timeout_with_dead_broker_still_answers(broker):
    broker["result"] = ar = _AsyncResult(CeleryTimeout("t"),
                                         state=ConnectionError("backend down"),
                                         revoke_error=ConnectionError("broker down"))
    with pytest.raises(HTTPException) as exc:
        _call()
    assert exc.value.status_code == 504
    assert "не получен" in exc.value.detail
    assert ar.revoked == []


def _result_store_down():
    """То, что реально бросает celery 5.6 при мёртвом Redis-бэкенде (замер:
    send_task и get(), ~64 с повторов переподключения): RuntimeError с
    ошибкой соединения redis в __cause__."""
    try:
        try:
            raise RedisConnectionError("Error 111 connecting to redis:6379. Connection refused.")
        except RedisConnectionError as conn:
            raise RuntimeError(
                "\nRetry limit exceeded while trying to reconnect to the Celery result store\n"
                "backend. The Celery application must be restarted.\n") from conn
    except RuntimeError as e:
        return e


@pytest.mark.parametrize("error", [
    _result_store_down(),
    RedisConnectionError("Error 111 connecting to redis:6379."),
], ids=["retry-limit", "redis-conn"])
def test_dead_broker_on_dispatch_is_503(broker, error, caplog):
    broker["error"] = error
    with pytest.raises(HTTPException) as exc, caplog.at_level("ERROR"):
        _call()
    assert exc.value.status_code == 503
    assert "брокер" in exc.value.detail
    assert "Retry limit" not in exc.value.detail and "Error 111" not in exc.value.detail
    assert str(UID) in caplog.text


def test_unrelated_error_on_dispatch_is_not_called_broker_down(broker):
    """Чужой RuntimeError при постановке — не «брокер недоступен»."""
    broker["error"] = RuntimeError("boom in send")
    with pytest.raises(RuntimeError, match="boom in send"):
        _call()


@pytest.mark.parametrize("error", [
    _result_store_down(),
    RedisConnectionError("Error 111 connecting to redis:6379."),
], ids=["retry-limit", "redis-conn"])
def test_dead_result_store_while_waiting_is_503(broker, error, caplog):
    broker["result"] = ar = _AsyncResult(error)
    with pytest.raises(HTTPException) as exc, caplog.at_level("ERROR"):
        _call()
    assert exc.value.status_code == 503
    assert "Redis" in exc.value.detail
    assert "Retry limit" not in exc.value.detail
    # контекст в логе: лист и задача
    assert str(UID) in caplog.text and ar.id in caplog.text
    assert ar.revoked == []


class _HangingResult(_AsyncResult):
    """get() висит в переподключении дольше своего срока (мёртвый Redis)."""

    def get(self, timeout=None, propagate=True):
        self.get_timeouts.append(timeout)
        time.sleep(timeout + 3)
        return []


def test_hanging_result_store_answers_before_client_timeout(broker, monkeypatch):
    monkeypatch.setattr(celery_mod, "OCR_MANUAL_TIMEOUT_S", 1)
    broker["result"] = _HangingResult()
    exc, elapsed = _call_timed()
    assert exc.status_code == 503
    assert elapsed < 1 + 2 + 1, elapsed


def test_hanging_dispatch_is_bounded(broker, monkeypatch):
    monkeypatch.setattr(celery_mod, "OCR_MANUAL_BROKER_CALL_S", 0.3)
    broker["delay"] = 2
    exc, elapsed = _call_timed()
    assert exc.status_code == 503
    assert elapsed < 1.5, elapsed


@pytest.mark.parametrize("hang", ["state", "revoke"])
def test_hanging_state_or_revoke_is_bounded(monkeypatch, hang):
    """Зависший Redis на чтении состояния или отзыве держит API не дольше
    OCR_MANUAL_BROKER_CALL_S на вызов."""
    monkeypatch.setattr(celery_mod, "OCR_MANUAL_BROKER_CALL_S", 0.3)
    ar = _AsyncResult(CeleryTimeout("t"), state="STARTED",
                      **{f"{hang}_delay": 3.0})
    detail, elapsed = _run_timed(ocr_api._abandon_manual_ocr(ar, UID))
    assert isinstance(detail, str)
    assert elapsed < 1.5, elapsed


def test_task_error_is_not_called_redis_down(broker):
    """Задача упала со встроенным ConnectionError (её исключение пересоздано
    celery) — это 500 «ошибка задачи», а не 503 «Redis не отвечает»."""
    broker["result"] = ar = _AsyncResult(_Fail(ConnectionError("db refused")))
    with pytest.raises(HTTPException) as exc:
        _call()
    assert exc.value.status_code == 500
    assert "Redis" not in exc.value.detail
    assert ar.revoked == []


def test_unrelated_runtime_error_is_not_called_broker_down(broker):
    broker["result"] = ar = _AsyncResult(_Fail(RuntimeError("boom in task")))
    with pytest.raises(HTTPException) as exc:
        _call()
    assert exc.value.status_code == 500
    assert "boom in task" not in exc.value.detail, "сырая ошибка ушла оператору"
    assert "RuntimeError" in exc.value.detail
    assert ar.revoked == []


def test_task_failure_is_500(broker):
    broker["result"] = ar = _AsyncResult(_Fail(ValueError("boom")))
    with pytest.raises(HTTPException) as exc:
        _call()
    assert exc.value.status_code == 500
    assert ar.revoked == []


# ── задача на воркере: свой мягкий лимит ────────────────────────────────────

def test_task_soft_limit_raises_clear_error(monkeypatch, tmp_path):
    import worker.tasks.ocr as tasks

    (tmp_path / str(UID) / "original").mkdir(parents=True)
    (tmp_path / str(UID) / "original" / "image.png").write_bytes(b"x")
    monkeypatch.setenv("STORAGE_PATH", str(tmp_path))
    monkeypatch.setenv("PID_DEVICE", "cpu")
    monkeypatch.setenv("TORCH_DEVICE", "cpu")
    monkeypatch.setattr(tasks, "_diagram_project_code", lambda uid: "thermohydraulics")

    def _slow(*a, **k):
        raise SoftTimeLimitExceeded()

    fake = types.ModuleType("modules.ocr.pipeline_clean")
    fake.recognize_given_boxes = _slow
    monkeypatch.setitem(sys.modules, "modules.ocr.pipeline_clean", fake)

    with pytest.raises(SoftTimeLimitExceeded) as exc:
        tasks.task_recognize_boxes.run(str(UID), [[1, 2, 3, 4], [5, 6, 7, 8]])
    assert str(OCR_MANUAL_SOFT_LIMIT_S) in str(exc.value)
    assert "2 обл." in str(exc.value)


def test_no_boxes_sends_nothing(broker):
    assert _call(boxes=()) == {"results": []}
    assert broker["sent"] == []
