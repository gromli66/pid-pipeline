"""Ручное распознавание текста — своя очередь и свой процесс (п. 21 плана работ).

Оператор выделил область в клиенте и ждёт ответа. Раньше задача шла в общую
очередь `ocr`, которую слушает однопроцессный `worker_ocr` (`--concurrency=1`),
и стояла за автоматическим OCR листа — до ~55 минут. Теперь:

* задача маршрутизируется в очередь `OCR_MANUAL_QUEUE`, её слушает отдельный
  сервис compose `worker_ocr_manual` (тот же образ, свой healthcheck);
* у сообщения есть срок жизни (`expires`) — пока сервис лежит, запросы не
  копятся и не выполняются вхолостую после подъёма;
* API ждёт `OCR_MANUAL_TIMEOUT_S` и по истечении ОТЗЫВАЕТ задачу, отвечая
  клиенту понятной ошибкой (504; брокер недоступен при постановке — 503);
* имя очереди, имя задачи и сроки заданы одним местом — `worker/celery_app.py`.
  Тесты ниже краснеют, если литерал всплывёт где-то ещё или `-Q` сервиса
  разойдётся с константой.
"""
import ast
import asyncio
import uuid
import warnings
from pathlib import Path

import pytest
from fastapi import HTTPException

yaml = pytest.importorskip("yaml")

from celery.exceptions import TaskRevokedError, TimeoutError as CeleryTimeout  # noqa: E402

import app.api.ocr as ocr_api  # noqa: E402
from app.models import Diagram, DiagramStatus  # noqa: E402
from worker import celery_app as celery_mod  # noqa: E402
from worker.celery_app import (  # noqa: E402
    OCR_MANUAL_EXPIRES_S, OCR_MANUAL_QUEUE, OCR_MANUAL_TASK, OCR_MANUAL_TIMEOUT_S,
    celery_app,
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
    # Срок жизни есть и не дольше ожидания: позже ответа его никто не заберёт.
    assert 0 < OCR_MANUAL_EXPIRES_S <= OCR_MANUAL_TIMEOUT_S


def test_manual_task_options():
    import worker.tasks.ocr  # noqa: F401 — регистрация задач

    task = celery_app.tasks[OCR_MANUAL_TASK]
    assert task.name == OCR_MANUAL_TASK
    # Дольше ожидания API не считаем; hard-лимит выше soft, чтобы soft успел.
    assert task.soft_time_limit == OCR_MANUAL_TIMEOUT_S
    assert task.time_limit > task.soft_time_limit
    # Без побочных эффектов; повторная доставка после гибели воркера не нужна.
    assert task.acks_late is False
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


#: Переменные авто-OCR, которые ручному пути не нужны (детекции в нём нет).
AUTO_ONLY_ENV = {"SKIP_SURYA_CROPS", "TEXT_YOLO_WEIGHTS"}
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


class _AsyncResult:
    id = "manual-task"

    def __init__(self, *, get=None, state="PENDING", revoke_error=None):
        self._get = get
        self._state = state
        self._revoke_error = revoke_error
        self.revoked = []
        self.get_timeouts = []

    def get(self, timeout=None):
        self.get_timeouts.append(timeout)
        if isinstance(self._get, BaseException):
            raise self._get
        return self._get

    def revoke(self, **kwargs):
        if self._revoke_error:
            raise self._revoke_error
        self.revoked.append(kwargs)

    @property
    def state(self):
        if isinstance(self._state, BaseException):
            raise self._state
        return self._state


@pytest.fixture
def broker(monkeypatch):
    sent = []
    holder = {"result": _AsyncResult(get=[]), "error": None}

    def _send_task(name, *args, **kwargs):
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


def test_recognize_sends_to_manual_queue_with_expiry(broker):
    items = [{"bbox": [1, 2, 3, 4], "text": "KKS", "confidence": 0.9}]
    broker["result"] = _AsyncResult(get=items)
    assert _call() == {"results": items}
    [(name, kwargs)] = broker["sent"]
    assert name == OCR_MANUAL_TASK
    assert kwargs["queue"] == OCR_MANUAL_QUEUE
    assert kwargs["expires"] == OCR_MANUAL_EXPIRES_S
    assert kwargs["args"] == [str(UID), [[1, 2, 3, 4]]]
    assert broker["result"].get_timeouts == [OCR_MANUAL_TIMEOUT_S]
    assert broker["result"].revoked == []


@pytest.mark.parametrize("state, phrase", [
    ("PENDING", "не начато"),
    ("STARTED", "не уложилось"),
    ("SUCCESS", "не получен"),
])
def test_timeout_revokes_task_and_explains(broker, state, phrase):
    broker["result"] = _AsyncResult(get=CeleryTimeout("t"), state=state)
    with pytest.raises(HTTPException) as exc:
        _call()
    assert exc.value.status_code == 504
    assert phrase in exc.value.detail
    assert str(TIMEOUT_S) in exc.value.detail
    # Начатую — сигналом мягкого лимита: SIGTERM убил бы процесс и Surya в нём.
    assert broker["result"].revoked == [{"terminate": True, "signal": "SIGUSR1"}]


def test_expired_by_worker_is_the_same_refusal(broker):
    broker["result"] = _AsyncResult(get=TaskRevokedError("expired"), state="REVOKED")
    with pytest.raises(HTTPException) as exc:
        _call()
    assert exc.value.status_code == 504
    assert "не начато" in exc.value.detail
    assert broker["result"].revoked == [{"terminate": True, "signal": "SIGUSR1"}]


def test_timeout_with_dead_broker_still_answers(broker):
    broker["result"] = _AsyncResult(get=CeleryTimeout("t"),
                                    state=ConnectionError("backend down"),
                                    revoke_error=ConnectionError("broker down"))
    with pytest.raises(HTTPException) as exc:
        _call()
    assert exc.value.status_code == 504
    assert "не получен" in exc.value.detail


def test_dead_broker_on_dispatch_is_503(broker):
    broker["error"] = ConnectionError("broker down")
    with pytest.raises(HTTPException) as exc:
        _call()
    assert exc.value.status_code == 503
    assert "брокер" in exc.value.detail
    assert "broker down" not in exc.value.detail, "сырая ошибка брокера ушла оператору"


def test_task_failure_is_500(broker):
    broker["result"] = _AsyncResult(get=RuntimeError("boom"))
    with pytest.raises(HTTPException) as exc:
        _call()
    assert exc.value.status_code == 500
    assert broker["result"].revoked == []


def test_no_boxes_sends_nothing(broker):
    assert _call(boxes=()) == {"results": []}
    assert broker["sent"] == []
