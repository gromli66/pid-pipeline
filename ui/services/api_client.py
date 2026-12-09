"""
API Client - HTTP клиент для взаимодействия с backend.

Persistent connection + retry при потере связи.
"""

import httpx
import hashlib
import os
import re
import shutil
import tempfile
import threading
import time
import logging
from pathlib import Path
from typing import Optional, List, Dict, Any
from dataclasses import dataclass
from enum import Enum

logger = logging.getLogger(__name__)

# TTL кэша бюджетов прогресса на клиенте (сек): p50-длительности стадий меняются
# медленно, тянем раз в ~10 мин на инстанс APIClient (= на сессию).
_STAGE_DURATIONS_TTL_SEC = 600.0

# Сессионный кэш скачанных артефактов (п. 50 плана работ): тип → кэшируется.
# Только оригинал листа — он большой (A0 — сотни МБ) и качается каждой
# вкладкой заново, а меняется редко (очистка рамки, откат, перезагрузка).
# Свежесть решает сервер: запрос идёт всегда, с If-None-Match, и неизменный
# лист приходит ответом 304 без тела.
_CACHED_ARTIFACT_TYPES = frozenset({"original_image"})
_SAFE_NAME = re.compile(r"[^A-Za-z0-9_.-]")


def _unlink_cache_copy(path, key: tuple) -> None:
    """Убрать копию из сессионного кэша; занятую — оставить до `close()`.

    На Windows файл, который соседний поток сейчас копирует, не удаляется
    (`PermissionError`). Это не отказ загрузки: копия ляжет в каталог кэша,
    который `close()` сносит целиком.
    """
    try:
        os.unlink(path)
    except FileNotFoundError:
        pass
    except OSError as exc:
        logger.info("download %s/%s: копию кэша %s не удалил (%s) — уберёт close()",
                    key[0], key[1], path, exc)


def _etag_is_digest_of(etag: Optional[str], content: bytes) -> bool:
    """Сильный ETag сервера — `"<sha256 hex>"` содержимого (diagrams.py::_file_etag).

    Тег считается отдельным чтением до отдачи файла: запись между хэшем и
    отдачей даёт тег старых байтов при новом теле. Такую пару кэшировать нельзя.
    """
    if not etag or len(etag) != 66 or etag[0] != '"' or etag[-1] != '"':
        return False
    return etag[1:-1] == hashlib.sha256(content).hexdigest()


# ── Политика повторов ────────────────────────────────────────────────────
#
# Повтор запроса, который МОГ БЫТЬ ДОСТАВЛЕН, безопасен только для
# идемпотентных методов. У POST такой гарантии нет: клиент делает ими 36
# вызовов, из которых 14 отправляют задачу в брокер, — повтор там означает
# вторую задачу Celery, а на пути «завершить валидацию» ещё и второй
# конкурентный обработчик (замер §104е/§107.5: он восстанавливал тупик).
#
# ⛔ Вопрос задаётся СОСТОЯНИЮ, а не перечню эндпоинтов: «было ли соединение
# установлено?». Соединения не было — сервер запроса не видел, дубль
# невозможен по построению, и повтор безопасен любому методу. Поэтому новый
# POST, добавленный завтра, защищён автоматически, и ошибка в числе 36
# перестаёт быть дефектом. Перечень остаётся доказательством в
# `MEASUREMENTS.md §118`, а не несущей конструкцией.
#
# ⚠ `ReadError` лежит на стороне «мог дойти» ЗАМЕРОМ, а не по интуиции: обрыв
# keep-alive даёт именно его, а не `ConnectError` (§118).
_NEVER_DELIVERED = (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout)
_IDEMPOTENT_METHODS = frozenset({"GET", "HEAD", "OPTIONS", "PUT", "DELETE"})


def _may_retry(method: str, exc: httpx.RequestError) -> bool:
    """Можно ли повторить запрос, не рискуя продублировать эффект."""
    if isinstance(exc, _NEVER_DELIVERED):
        return True
    return method.upper() in _IDEMPOTENT_METHODS


class DiagramStatus(str, Enum):
    """Статусы диаграммы (зеркало backend)."""
    UPLOADED = "uploaded"
    CLEANING_FRAME = "cleaning_frame"
    FRAME_CLEANED = "frame_cleaned"
    DETECTING = "detecting"
    DETECTED = "detected"
    VALIDATING_BBOX = "validating_bbox"
    VALIDATED_BBOX = "validated_bbox"
    SEGMENTING = "segmenting"
    SKELETONIZING = "skeletonizing"
    SKELETONIZED = "skeletonized"
    VALIDATING_MASKS = "validating_masks"
    VALIDATED_MASKS = "validated_masks"
    SKELETONIZING_FINAL = "skeletonizing_final"
    SKELETONIZED_FINAL = "skeletonized_final"
    DETECTING_JUNCTIONS = "detecting_junctions"
    DETECTED_JUNCTIONS = "detected_junctions"
    VALIDATING_JUNCTIONS = "validating_junctions"
    VALIDATED_JUNCTIONS = "validated_junctions"
    BUILDING_GRAPH = "building_graph"
    BUILT = "built"
    VALIDATING_GRAPH = "validating_graph"
    VALIDATED_GRAPH = "validated_graph"
    EXTRACTING_CONTOURS = "extracting_contours"
    CONTOURS_EXTRACTED = "contours_extracted"
    CONTOURS_VALIDATED = "contours_validated"
    OCR_PROCESSING = "ocr_processing"
    OCR_COMPLETED = "ocr_completed"
    OCR_BOUND = "ocr_bound"
    GENERATING_FXML = "generating_fxml"
    COMPLETED = "completed"
    ERROR = "error"


@dataclass
class DiagramInfo:
    """Информация о диаграмме."""
    uid: str
    number: int
    project_code: str
    status: DiagramStatus
    filename: str
    detection_count: Optional[int] = None
    validated_detection_count: Optional[int] = None
    cvat_task_id: Optional[int] = None
    cvat_job_id: Optional[int] = None
    error_message: Optional[str] = None
    # Этап, на котором остановилась обработка. Сервер его отдаёт всегда
    # (`DiagramResponse.error_stage`), а поля здесь не было — и воркспейс,
    # читающий его через `getattr(diagram, 'error_stage', None)`, молча
    # получал `None` при ЛЮБОМ значении на сервере. Для диаграммы, открытой
    # уже сломанной, это единственный источник: слежение `load_diagram`
    # не включает, полинг молчит (пункт 1.x11 дороги).
    error_stage: Optional[str] = None
    created_at: Optional[str] = None
    updated_at: Optional[str] = None


@dataclass
class DiagramStatusInfo:
    """Статус диаграммы."""
    status: DiagramStatus
    error_message: Optional[str] = None
    error_stage: Optional[str] = None
    cvat_task_id: Optional[int] = None
    cvat_job_id: Optional[int] = None
    detection_count: Optional[int] = None
    updated_at: Optional[str] = None


class APIError(Exception):
    """Ошибка API."""
    def __init__(self, message: str, status_code: int = 0):
        self.message = message
        self.status_code = status_code
        super().__init__(message)


class APIClient:
    """
    HTTP клиент для P&ID Pipeline API.

    Persistent connection с автоматическим retry при потере связи.
    """

    def __init__(
        self,
        base_url: str = "http://localhost:8000",
        timeout: float = 60.0,
        max_retries: int = 3,
        retry_delay: float = 1.0,
    ):
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self.max_retries = max_retries
        self.retry_delay = retry_delay

        # Persistent client с connection pooling. С п. 42 его зовут два потока
        # (нить опроса статуса и GUI-поток): пересоздание после обрыва идёт
        # под замком и только один раз на обрыв — см. `_renew_client`.
        self._client_lock = threading.Lock()
        self._closed = False
        self._client = self._new_client()

        # Кэш бюджетов прогресса (p50 из /api/stats/stage-durations): на сессию,
        # с TTL — реальный HTTP раз в _STAGE_DURATIONS_TTL_SEC, даже если метод
        # дёргают на каждом обновлении стадий.
        self._stage_durations_cache: Optional[Dict[str, float]] = None
        self._stage_durations_expiry: float = 0.0

        # Сессионный кэш артефактов (п. 50): (uid, тип) → (ETag, копия на диске).
        # Копия — в своём временном каталоге, а не `dest_path` вызывающего: тот
        # файл чужой, его могут перезаписать. Каталог живёт до `close()`.
        self._artifact_cache: Dict[tuple, tuple] = {}
        self._artifact_cache_lock = threading.Lock()
        self._artifact_cache_dir: Optional[Path] = None

    def _new_client(self) -> httpx.Client:
        return httpx.Client(
            base_url=self.base_url,
            timeout=self.timeout,
            limits=httpx.Limits(
                max_connections=10,
                max_keepalive_connections=5,
            ),
        )

    def close(self):
        """Закрыть HTTP соединения и сессионный кэш артефактов."""
        with self._client_lock:
            self._closed = True
            client = self._client
        client.close()
        with self._artifact_cache_lock:
            cache_dir = self._artifact_cache_dir
            self._artifact_cache_dir = None
            self._artifact_cache.clear()
        if cache_dir is not None:
            shutil.rmtree(cache_dir, ignore_errors=True)

    def _renew_client(self, used: httpx.Client) -> None:
        """Пересоздать клиент после обрыва связи на клиенте ``used``.

        Пересоздаёт только тот поток, чей клиент ещё стоит: второй поток,
        поймавший тот же обрыв, видит, что клиент уже новый, и просто
        повторяет на нём. Новый клиент ставится ДО закрытия старого: другой
        поток, взявший ``self._client`` в это время, получает рабочий клиент,
        а не закрытый. После ``close()`` не пересоздаёт ничего.
        """
        with self._client_lock:
            if self._closed or self._client is not used:
                return
            self._client = self._new_client()
        try:
            used.close()
        except httpx.HTTPError as exc:
            # Закрывается уже оборванный пул — отказ закрытия не мешает
            # повтору на новом клиенте, но след остаётся.
            logger.warning("старый HTTP-клиент не закрылся после обрыва %s: %r",
                           self.base_url, exc)

    def _request_once(self, used: list, method: str, endpoint: str,
                      **kwargs) -> httpx.Response:
        """Один запрос на текущем клиенте.

        Клиент закрыли под запросом (другой поток пересоздал его после обрыва)
        — повтор на новом, это не попытка и не ошибка оператора. Закрыт сам
        `APIClient` (`close()` на выходе) — `RuntimeError` уходит как есть.
        В ``used[0]`` — клиент, на котором ушёл последний запрос: по нему
        `_renew_client` решает, пересоздавать ли.
        """
        for _ in range(3):
            client = used[0] = self._client
            try:
                return client.request(method, endpoint, **kwargs)
            except RuntimeError:
                with self._client_lock:
                    renewed = not self._closed and self._client is not client
                if not (client.is_closed and renewed):
                    raise
                logger.info("%s %s: HTTP-клиент пересоздан другим потоком — "
                            "повтор на новом", method.upper(), endpoint)
        client = used[0] = self._client
        return client.request(method, endpoint, **kwargs)

    def _send(
        self,
        method: str,
        endpoint: str,
        retries: Optional[int] = None,
        **kwargs,
    ) -> httpx.Response:
        """HTTP запрос с retry при потере соединения. Ответ >= 400 → APIError.

        Ретраим ТОЛЬКО обрыв связи: ответ сервера с кодом ошибки повторять
        нечего — он придёт таким же.
        """
        max_retries = retries if retries is not None else self.max_retries

        last_error = None
        attempts_made = 0
        for attempt in range(max_retries + 1):
            used: list = [self._client]
            try:
                response = self._request_once(used, method, endpoint, **kwargs)

                if response.status_code >= 400:
                    try:
                        error_data = response.json()
                        message = error_data.get("detail", str(error_data))
                    except Exception:
                        message = response.text or f"HTTP {response.status_code}"
                    raise APIError(message, response.status_code)

                return response

            except httpx.RequestError as exc:
                last_error = exc
                attempts_made = attempt + 1
                if not _may_retry(method, exc):
                    # Д2: у неповторённого запроса обязан остаться след с
                    # адресом (в нём uid), иначе «клиент просто не дошёл»
                    # и «клиент сдался нарочно» в логе неразличимы.
                    logger.warning(
                        "%s %s: %s — повтора не будет, запрос мог дойти до "
                        "сервера, а метод неидемпотентен; повтор за оператором",
                        method.upper(), endpoint, type(exc).__name__,
                    )
                    break
                if attempt < max_retries:
                    delay = self.retry_delay * (2 ** attempt)  # exponential backoff
                    logger.warning(
                        f"Connection error (attempt {attempt + 1}/{max_retries + 1}), "
                        f"retrying in {delay:.1f}s: {exc}"
                    )
                    time.sleep(delay)
                    # Пересоздаём client при connection reset — один раз на
                    # обрыв, даже если его поймали оба потока.
                    self._renew_client(used[0])

        # Число ФАКТИЧЕСКИХ попыток, а не потолок: после отказа без повтора
        # «after 4 attempts» было бы неправдой ровно в том сообщении, по
        # которому потом разбирают инцидент.
        raise APIError(f"Connection failed after {attempts_made} attempts: {last_error}")

    def _request(
        self,
        method: str,
        endpoint: str,
        retries: Optional[int] = None,
        **kwargs,
    ) -> Dict[str, Any]:
        """Выполнить HTTP запрос с retry при потере соединения."""
        return self._send(method, endpoint, retries=retries, **kwargs).json()

    def _request_raw(
        self,
        method: str,
        endpoint: str,
        **kwargs,
    ) -> httpx.Response:
        """Выполнить HTTP запрос и вернуть raw response (для скачивания файлов).

        Ретраи те же, что у `_request`: раньше их здесь не было, и один обрыв на
        скачивании уже готового .prtx (80 КБ) ронял весь экспорт — файл на
        сервере лежал, а оператор видел «не удалось сохранить».
        """
        return self._send(method, endpoint, **kwargs)

    # === Health ===

    #: Таймаут `GET /health`: значок «API» проверяется периодически в фоне,
    #: и чёрная дыра в сети не должна держать проверку общие 60 с.
    HEALTH_TIMEOUT_S = 5.0

    def health_check(self) -> bool:
        """Проверить доступность API."""
        try:
            result = self._request("GET", "/health", retries=0,
                                   timeout=self.HEALTH_TIMEOUT_S)
            return result.get("status") in ("healthy", "degraded")
        except (APIError, ValueError) as exc:
            # Отказ сети/сервера или не-JSON ответ — «недоступен». Остальное
            # (дефект клиента) уходит вызывающему: фоновая проверка значка
            # пишет его в лог, а не прячет в красный значок.
            logger.debug("health_check: API недоступен: %s", exc)
            return False

    # === Diagrams ===

    _MIME_BY_EXT = {
        ".pdf": "application/pdf",
        ".png": "image/png",
        ".jpg": "image/jpeg",
        ".jpeg": "image/jpeg",
        ".tiff": "image/tiff",
        ".tif": "image/tiff",
    }

    def upload_diagram(
        self,
        file_path: Path,
        project_code: str = "thermohydraulics",
        page: int = 1,
        station: Optional[str] = None,
        sheet_type: Optional[str] = None,
        designation_type: Optional[str] = None,
    ) -> DiagramInfo:
        """Загрузить диаграмму (PDF рендерится на сервере; page — страница PDF, 1-based).

        `station`/`sheet_type`/`designation_type` (колонки 0014) — None не
        шлётся вовсе: сервер пишет NULL («станция неизвестна»), а старый
        сервер лишних полей формы не видит.
        """
        file_path = Path(file_path)
        mime = self._MIME_BY_EXT.get(file_path.suffix.lower(), "application/octet-stream")

        with open(file_path, "rb") as f:
            files = {"file": (file_path.name, f, mime)}
            data = {"project_code": project_code, "page": str(page)}
            for key, value in (("station", station), ("sheet_type", sheet_type),
                               ("designation_type", designation_type)):
                if value:
                    data[key] = value

            result = self._request(
                "POST",
                "/api/diagrams/upload",
                files=files,
                data=data,
                timeout=180.0,
            )

        return DiagramInfo(
            uid=result["uid"],
            number=result["number"],
            project_code=result["project_code"],
            status=DiagramStatus(result["status"]),
            filename=result["filename"],
        )

    def get_upload_options(self) -> Optional[Dict[str, Any]]:
        """Станции и типы листа/обозначений для диалога загрузки (В10).

        Сбой (старый сервер без `/upload-options`, связь, не-JSON, не словарь)
        — None, «неизвестно»: вызывающий оставляет прежние списки и выбор
        оператора. Честно пустой список сервера — словарь с пустыми списками.
        """
        keys = ("stations", "sheet_types", "designation_types")
        try:
            # Обычная политика повторов: отказ от повторов — только у /health
            # (`tests/test_post_retry_policy.py`); GET идемпотентен.
            result = self._request("GET", "/api/diagrams/upload-options")
        except (APIError, ValueError) as exc:
            # ValueError — не-JSON ответ (чужой прокси, старый сервер).
            logger.warning("upload-options недоступны (%s) — списки прежние", exc)
            return None
        if not isinstance(result, dict):
            logger.warning("upload-options: ответ не словарь (%r) — списки прежние",
                           type(result).__name__)
            return None
        return {key: list(result.get(key) or []) for key in keys}

    def list_diagrams(
        self,
        project_code: Optional[str] = None,
        status: Optional[str] = None,
        skip: int = 0,
        limit: int = 100,
    ) -> List[DiagramInfo]:
        """Получить список диаграмм."""
        params = {"skip": skip, "limit": limit}
        if project_code:
            params["project_code"] = project_code
        if status:
            params["status"] = status

        result = self._request("GET", "/api/diagrams/", params=params)

        # API возвращает {"items": [...], "total": ...}
        items = result.get("items", []) if isinstance(result, dict) else result

        diagrams = []
        for item in items:
            diagrams.append(DiagramInfo(
                uid=item["uid"],
                number=item["number"],
                project_code=item["project_code"],
                status=DiagramStatus(item["status"]),
                filename=item["original_filename"],
                detection_count=item.get("detection_count"),
                cvat_task_id=item.get("cvat_task_id"),
                cvat_job_id=item.get("cvat_job_id"),
                error_message=item.get("error_message"),
                created_at=item.get("created_at"),
                updated_at=item.get("updated_at"),
            ))

        return diagrams

    def get_diagram(self, uid: str) -> DiagramInfo:
        """Получить информацию о диаграмме."""
        result = self._request("GET", f"/api/diagrams/{uid}")

        return DiagramInfo(
            uid=result["uid"],
            number=result["number"],
            project_code=result["project_code"],
            status=DiagramStatus(result["status"]),
            filename=result["original_filename"],
            detection_count=result.get("detection_count"),
            validated_detection_count=result.get("validated_detection_count"),
            cvat_task_id=result.get("cvat_task_id"),
            cvat_job_id=result.get("cvat_job_id"),
            error_message=result.get("error_message"),
            error_stage=result.get("error_stage"),
            created_at=result.get("created_at"),
            updated_at=result.get("updated_at"),
        )

    def get_status(self, uid: str) -> DiagramStatusInfo:
        """Получить статус диаграммы."""
        result = self._request("GET", f"/api/diagrams/{uid}/status", retries=1)

        return DiagramStatusInfo(
            status=DiagramStatus(result["status"]),
            error_message=result.get("error_message"),
            error_stage=result.get("error_stage"),
            cvat_task_id=result.get("cvat_task_id"),
            cvat_job_id=result.get("cvat_job_id"),
            detection_count=result.get("detection_count"),
            updated_at=result.get("updated_at"),
        )

    def get_stages(self, uid: str) -> list:
        """Список этапов обработки (ProcessingStage) — для по-этапной изоляции ошибок.

        Каждый элемент: stage_type, status (pending/running/completed/failed/skipped),
        attempt, error_message, error_traceback, started_at, completed_at,
        duration_seconds, current_step (под-шаг бегущей стадии, Волна B).

        Отказ сервера отдаётся как пустой список — так удобнее всем читателям, но
        ЗДЕСЬ теряется различие: «стадий нет» и «сервер отказал» ведут читателя
        по разным веткам (вторая уводит `_apply_error_status` в фолбэк), а наружу
        уходит одно и то же. Различить их можно только по этой строке лога,
        поэтому причина называется, а не глотается (находка ноги 1.12,
        закрыта в 1.16).
        """
        try:
            result = self._request("GET", f"/api/diagrams/{uid}/stages", retries=1)
            return result.get("stages", [])
        except APIError as exc:
            logger.warning("Стадии %s не прочитаны (%s) — читателю уйдёт пустой "
                           "список, как будто их нет", uid, exc)
            return []

    def get_stage_durations(self) -> Dict[str, float]:
        """p50 длительностей стадий (сек) по stage_type — бюджеты прогресса.

        Клиентский прогресс/ETA берёт бюджеты с боевого железа (CPU), а не
        статический GPU-сид (§52). Кэш на сессию с TTL: метод зовут при обновлении
        стадий (часто), но реальный HTTP — раз в _STAGE_DURATIONS_TTL_SEC.
        Недоступность/ошибка → {} (progress_model берёт свой _DEFAULT_BUDGETS);
        кэш не портим, повторим на следующем обновлении.
        """
        now = time.monotonic()
        if self._stage_durations_cache is not None and now < self._stage_durations_expiry:
            return self._stage_durations_cache
        try:
            result = self._request("GET", "/api/stats/stage-durations", retries=1)
        except APIError:
            return {}
        budgets = result.get("budgets", {}) or {}
        self._stage_durations_cache = budgets
        self._stage_durations_expiry = now + _STAGE_DURATIONS_TTL_SEC
        return budgets

    def delete_diagram(self, uid: str) -> bool:
        """Удалить диаграмму."""
        self._request("DELETE", f"/api/diagrams/{uid}")
        return True

    # === Download ===

    def download_artifact(self, uid: str, artifact_type: str, dest_path: Path) -> Path:
        """
        Скачать артефакт через API (не обращается к filesystem напрямую).

        Args:
            uid: UUID диаграммы
            artifact_type: Тип артефакта (original_image, yolo_predicted, etc.)
            dest_path: Путь для сохранения файла

        Returns:
            Path к сохранённому файлу
        """
        dest_path = Path(dest_path)
        endpoint = f"/api/diagrams/{uid}/download/{artifact_type}"
        if artifact_type not in _CACHED_ARTIFACT_TYPES:
            response = self._request_raw("GET", endpoint, timeout=120.0)
            dest_path.parent.mkdir(parents=True, exist_ok=True)
            dest_path.write_bytes(response.content)
            return dest_path

        key = (str(uid), artifact_type)
        with self._artifact_cache_lock:
            cached = self._artifact_cache.get(key)
        if cached is not None:
            etag, cached_path = cached
            response = self._request_raw(
                "GET", endpoint, timeout=120.0, headers={"If-None-Match": etag},
            )
            if response.status_code == 304:
                try:
                    dest_path.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copyfile(cached_path, dest_path)
                    return dest_path
                except OSError as exc:
                    # Копию снял параллельный поток или чистильщик temp —
                    # качаем заново, без условия.
                    logger.warning(
                        "download %s/%s: 304, но копии в кэше нет (%s) — качаю заново",
                        uid, artifact_type, exc,
                    )
                    self._forget_cached(key)
                    response = self._request_raw("GET", endpoint, timeout=120.0)
        else:
            response = self._request_raw("GET", endpoint, timeout=120.0)

        content = response.content
        dest_path.parent.mkdir(parents=True, exist_ok=True)
        dest_path.write_bytes(content)
        self._remember_cached(key, response.headers.get("etag"), content)
        return dest_path

    def _forget_cached(self, key: tuple) -> None:
        with self._artifact_cache_lock:
            entry = self._artifact_cache.pop(key, None)
        if entry is not None:
            _unlink_cache_copy(entry[1], key)

    def _remember_cached(self, key: tuple, etag: Optional[str], content: bytes) -> None:
        """Положить ответ в сессионный кэш. Без ETag — забыть прежнюю запись.

        Имя копии зависит от тега: два потока с разными версиями листа не
        перепишут файл друг друга, и запись (тег, файл) всегда согласована.
        """
        if not etag:
            self._forget_cached(key)
            return
        if not _etag_is_digest_of(etag, content):
            # Тело не от этого тега (лист писали между хэшем и отдачей) —
            # отдаём как есть, но не кэшируем: иначе 304 закрепит чужие байты.
            logger.info("download %s/%s: ETag не совпал с sha256 тела — без кэша",
                        key[0], key[1])
            self._forget_cached(key)
            return
        try:
            with self._artifact_cache_lock:
                if self._artifact_cache_dir is None:
                    self._artifact_cache_dir = Path(
                        tempfile.mkdtemp(prefix="pid_artifact_cache_"))
                cache_dir = self._artifact_cache_dir
            tag = hashlib.sha1(etag.encode("utf-8", "replace")).hexdigest()[:16]
            name = _SAFE_NAME.sub("_", f"{key[0]}_{key[1]}_{tag}.bin")
            path = cache_dir / name
            # Имя — от тега, тег проверен как sha256 тела: копия с этим именем
            # уже несёт ровно эти байты. Не перезаписываем её — на Windows
            # os.replace поверх файла, который соседний поток сейчас копирует,
            # падает «Отказано в доступе» (вкладки качают лист одновременно).
            if not path.exists():
                tmp = path.with_suffix(f".{threading.get_ident()}.tmp")
                tmp.write_bytes(content)
                try:
                    os.replace(tmp, path)
                except OSError:
                    _unlink_cache_copy(tmp, key)
                    if not path.exists():
                        raise
                    # Соседний поток положил ту же копию первым — она годится.
        except OSError as exc:
            # Кэш — ускорение, не зависимость: без него следующий раз просто
            # скачаем лист целиком, как до п. 50.
            logger.warning("download %s/%s: не положил в кэш (%s)", key[0], key[1], exc)
            self._forget_cached(key)
            return
        with self._artifact_cache_lock:
            old = self._artifact_cache.get(key)
            self._artifact_cache[key] = (etag, path)
        if old is not None and old[1] != path:
            _unlink_cache_copy(old[1], key)

    # === Frame removal (Phase 0) ===

    def start_frame_removal(self, uid: str) -> Dict[str, Any]:
        """Начать очистку рамки (UPLOADED → CLEANING_FRAME)."""
        return self._request("POST", f"/api/frame/{uid}/start")

    def save_cleaned_image(self, uid: str, file_path: Path) -> Dict[str, Any]:
        """Загрузить очищенный PNG (становится каноническим original/image.png)."""
        file_path = Path(file_path)
        with open(file_path, "rb") as f:
            files = {"file": (file_path.name, f, "image/png")}
            return self._request(
                "POST", f"/api/frame/{uid}/save", files=files, timeout=120.0
            )

    def complete_frame_removal(self, uid: str) -> Dict[str, Any]:
        """Завершить очистку рамки (→ FRAME_CLEANED)."""
        return self._request("POST", f"/api/frame/{uid}/complete")

    def skip_frame_removal(self, uid: str) -> Dict[str, Any]:
        """Пропустить очистку («рамки нет», → FRAME_CLEANED)."""
        return self._request("POST", f"/api/frame/{uid}/skip")

    # === Detection ===

    def start_detection(self, uid: str, model_id: str = None) -> Dict[str, Any]:
        """Запустить YOLO детекцию."""
        params = {}
        if model_id:
            params["model_id"] = model_id
        return self._request("POST", f"/api/detection/{uid}/detect", params=params)

    def get_detection_models(self, project_code: str) -> Dict[str, Any]:
        """Получить список доступных моделей детекции."""
        return self._request("GET", f"/api/projects/{project_code}/detection-models")

    # === CVAT ===

    def open_cvat_validation(self, uid: str) -> Dict[str, Any]:
        """Открыть валидацию в CVAT."""
        return self._request("POST", f"/api/cvat/{uid}/open-validation")

    def fetch_cvat_annotations(self, uid: str) -> Dict[str, Any]:
        """Получить валидированные аннотации из CVAT."""
        return self._request("POST", f"/api/cvat/{uid}/fetch-annotations")

    def get_cvat_url(self, uid: str) -> str:
        """Получить URL CVAT задачи."""
        result = self._request("GET", f"/api/cvat/{uid}/cvat-url")
        return result.get("cvat_url", "")

    def reopen_bbox_validation(self, uid: str) -> Dict[str, Any]:
        """Жёсткий возврат к проверке bbox с позднего этапа (§9 #4).

        Стоп текущей стадии (revoke) + сброс артефактов после `detected` +
        статус `validating_bbox` + переоткрытие ТОЙ ЖЕ CVAT-job (ручная разметка
        сохраняется). Возвращает {status, cvat_url, revoked_tasks, deleted_artifacts}.
        """
        return self._request("POST", f"/api/cvat/{uid}/reopen-bbox-validation")

    def create_cvat_task(self, uid: str) -> Dict[str, Any]:
        """Создать CVAT task для диаграммы."""
        return self._request("POST", f"/api/cvat/{uid}/create-task")

    # === Segmentation / Skeleton ===

    def start_segmentation(self, uid: str) -> Dict[str, Any]:
        """Запустить сегментацию."""
        return self._request("POST", f"/api/segmentation/{uid}/segment")

    def start_skeletonization(self, uid: str) -> Dict[str, Any]:
        """Запустить скелетизацию."""
        return self._request("POST", f"/api/skeleton/{uid}/skeletonize")

    # === Mask Validation (Phase 4) ===

    def start_mask_validation(self, uid: str) -> Dict[str, Any]:
        """Начать валидацию масок (SKELETONIZED → VALIDATING_MASKS)."""
        return self._request("POST", f"/api/validation/{uid}/masks/start")

    def upload_validated_mask(
        self, uid: str, mask_type: str, file_path: Path
    ) -> Dict[str, Any]:
        """
        Загрузить валидированную маску (или JSON-артефакт того же эндпоинта).

        Args:
            uid: UUID диаграммы
            mask_type: junction_mask_validated | bridge_mask_validated |
                pipe_mask_validated | junction_points_validated
            file_path: путь к PNG (или .json для junction_points_validated)
        """
        file_path = Path(file_path)
        mime = ("application/json" if file_path.suffix.lower() == ".json"
                else "image/png")
        with open(file_path, "rb") as f:
            files = {"file": (file_path.name, f, mime)}
            data = {"mask_type": mask_type}
            return self._request(
                "POST",
                f"/api/validation/{uid}/masks/upload",
                files=files,
                data=data,
                timeout=120.0,
            )

    def upload_updated_nodes(
        self, uid: str, file_path: Path
    ) -> Dict[str, Any]:
        """
        Upload updated coco_validated.json and regenerate node_mask.

        Used when user adds/removes equipment nodes during pipe mask validation.

        Args:
            uid: UUID диаграммы
            file_path: путь к обновлённому coco_validated.json
        """
        file_path = Path(file_path)
        with open(file_path, "rb") as f:
            files = {"file": (file_path.name, f, "application/json")}
            return self._request(
                "POST",
                f"/api/validation/{uid}/nodes/update",
                files=files,
                timeout=120.0,
            )

    def complete_mask_validation(self, uid: str) -> Dict[str, Any]:
        """
        Завершить валидацию масок.

        Проверяет наличие pipe mask, переводит в VALIDATED_MASKS,
        автоматически запускает task_skeletonize_simple → task_detect_junctions.
        """
        return self._request("POST", f"/api/validation/{uid}/masks/complete")

    # === Junction Validation ===

    def start_junction_validation(self, uid: str) -> Dict[str, Any]:
        """Начать валидацию перекрёстков (DETECTED_JUNCTIONS → VALIDATING_JUNCTIONS)."""
        return self._request("POST", f"/api/validation/{uid}/junctions/start")

    def complete_junction_validation(self, uid: str) -> Dict[str, Any]:
        """
        Завершить валидацию перекрёстков.

        Копирует junction/bridge маски как validated, переводит в VALIDATED_JUNCTIONS,
        автоматически запускает task_build_graph.
        """
        return self._request("POST", f"/api/validation/{uid}/junctions/complete")

    # === Graph ===

    def build_graph(self, uid: str) -> Dict[str, Any]:
        """
        Запустить построение графа.

        Проверяет наличие SKELETON_FINAL, переводит в BUILDING_GRAPH,
        запускает task_build_graph через Celery.
        """
        return self._request("POST", f"/api/graph/{uid}/build")

    def get_graph_result(self, uid: str) -> Dict[str, Any]:
        """Получить результат построения графа (node_count, edge_count, artifacts)."""
        return self._request("GET", f"/api/graph/{uid}/result")

    # === Graph Validation (Phase 5) ===

    def start_graph_validation(self, uid: str) -> Dict[str, Any]:
        """Начать валидацию графа (BUILT → VALIDATING_GRAPH)."""
        return self._request("POST", f"/api/validation/{uid}/graph/start")

    def upload_validated_graph(self, uid: str, file_path: Path,
                               base_revision: Optional[int] = None,
                               keep_text_layer: bool = False,
                               ) -> Dict[str, Any]:
        """
        Загрузить валидированный граф.

        Args:
            uid: UUID диаграммы
            file_path: путь к JSON файлу графа
            base_revision: ревизия графа (`graph_revision`), от которой
                строилась правка. Уходит заголовком `If-Match`: граф на
                сервере успел измениться -> `APIError` с кодом 409, файл на
                сервере не тронут. None — безусловная запись.
            keep_text_layer: вкладка текстовый слой не правит — сервер берёт
                его с диска, а `base_revision` сверяет с ревизией структуры
                (`graph_struct_revision`).

        Returns:
            ответ сервера; `revision` — ревизия записанного графа.
        """
        file_path = Path(file_path)
        kwargs: Dict[str, Any] = {}
        if base_revision is not None:
            kwargs["headers"] = {"If-Match": f'"{int(base_revision)}"'}
        if keep_text_layer:
            kwargs["params"] = {"keep_text_layer": "true"}
        with open(file_path, "rb") as f:
            files = {"file": (file_path.name, f, "application/json")}
            return self._request(
                "POST",
                f"/api/validation/{uid}/graph/save",
                files=files,
                timeout=120.0,
                **kwargs,
            )

    def upload_canvas_graph(self, uid: str, file_path: Path) -> Dict[str, Any]:
        """
        Загрузить граф «Ручной правки» (холст 1920x1080) как graph_canvas.

        Отдельный артефакт — graph_validated остаётся в оригинальных координатах.

        Args:
            uid: UUID диаграммы
            file_path: путь к JSON файлу графа в холсте
        """
        file_path = Path(file_path)
        with open(file_path, "rb") as f:
            files = {"file": (file_path.name, f, "application/json")}
            return self._request(
                "POST",
                f"/api/validation/{uid}/graph/canvas/save",
                files=files,
                timeout=120.0,
            )

    def complete_graph_validation(self, uid: str,
                                   bridge_gap: float = None) -> Dict[str, Any]:
        """
        Завершить валидацию графа.

        Проверяет наличие graph_validated, переводит в VALIDATED_GRAPH,
        автоматически запускает генерацию FXML.

        bridge_gap: ширина разрыва мостов из настроек диаграммы — та же, что
        уходит в `generate_fxml`; None — дефолт конвертера.
        """
        params = {}
        if bridge_gap is not None:
            params["bridge_gap"] = bridge_gap
        return self._request("POST", f"/api/validation/{uid}/graph/complete",
                             params=params)

    def generate_fxml(self, uid: str, page_size: str = None, bridge_gap: float = None) -> Dict[str, Any]:
        """
        Запустить генерацию FXML из валидированного графа.

        Args:
            uid: UUID диаграммы
            page_size: 'A4'..'A0', '1920x1080' (экран) или None (оригинал)

        VALIDATED_GRAPH → GENERATING_FXML → COMPLETED.
        """
        params = {}
        if page_size:
            params["page_size"] = page_size
        if bridge_gap is not None:
            params["bridge_gap"] = bridge_gap
        return self._request("POST", f"/api/graph/{uid}/generate-fxml", params=params)

    def prtx_health(self) -> Dict[str, Any]:
        """Готов ли конвертер расчётных схем на сервере.

        Зовётся проверкой лицензии (ui/services/prtx_license.py) до начала
        работы — короткий таймаут, оператор ждёт ответа в диалоге.
        """
        return self._request("GET", "/api/graph/prtx/health", timeout=15.0)

    def build_prtx(self, uid: str, license_key: bytes) -> Dict[str, Any]:
        """Запустить сборку .prtx на сервере, отдав ему ключ лицензии САПФИР.

        Движок крутится в контейнере `prtx`; ключа у сервера нет, он приезжает
        этим запросом на один прогон и там не сохраняется (docker/prtx/server.py).
        Ключ в лог не пишем.

        Запрос КОРОТКИЙ: сервер отвечает сразу, а считает в фоне. Ждать ответа
        всю сборку нельзя — она идёт минутами, и промежуточные узлы рвут такое
        соединение по бездействию (замер 2026-08-22: схема собиралась на сервере
        2 минуты, клиент к тому времени уже получал WinError 10054/10060 и
        считал, что всё упало). Готовность забирается `prtx_status`.
        """
        files = {"license": (".S$lk$.bin", license_key, "application/octet-stream")}
        return self._request(
            "POST", f"/api/graph/{uid}/prtx/build", files=files, timeout=60.0
        )

    def prtx_status(self, uid: str) -> Dict[str, Any]:
        """Чем закончилась фоновая сборка: building | done | error | idle."""
        return self._request("GET", f"/api/graph/{uid}/prtx/status", timeout=15.0)

    def upload_prtx(self, uid: str, file_path: Path) -> Dict[str, Any]:
        """Залить готовый .prtx (ляжет рядом с FXML: fxml/diagram.prtx).

        Путь для машин, где конвертер стоит локально коробкой. Штатный путь —
        build_prtx: считает сервер, клиент отдаёт только ключ лицензии.
        """
        file_path = Path(file_path)
        with open(file_path, "rb") as f:
            files = {"file": (file_path.name, f, "application/octet-stream")}
            return self._request(
                "POST", f"/api/graph/{uid}/prtx/upload", files=files, timeout=120.0
            )

    # === OCR ===

    def complete_simple_graph_validation(self, uid: str) -> Dict[str, Any]:
        """
        Завершить Simple-валидацию графа → запустить OCR.

        VALIDATING_GRAPH → VALIDATED_GRAPH → auto-start OCR.
        """
        return self._request("POST", f"/api/validation/{uid}/graph/complete-simple")

    def start_ocr(self, uid: str, force: bool = False) -> Dict[str, Any]:
        """Ручной запуск/retry OCR.

        `force` — оператор подтвердил «текст листа будет заменён свежим OCR»
        (старый лист, расходящийся с прежним OCR; ревью Fable R2-1).
        """
        if force:
            return self._request("POST", f"/api/ocr/{uid}/start",
                                 params={"force": "true"})
        return self._request("POST", f"/api/ocr/{uid}/start")

    def get_ocr_status(self, uid: str) -> Dict[str, Any]:
        """Получить статус OCR."""
        return self._request("GET", f"/api/ocr/{uid}/status")

    def download_ocr_result(self, uid: str, dest: Path) -> Path:
        """Скачать OCR результат."""
        response = self._request_raw("GET", f"/api/ocr/{uid}/result", timeout=60.0)
        dest = Path(dest)
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(response.content)
        return dest

    def upload_ocr_result(self, uid: str, path: Path) -> Dict[str, Any]:
        """Обновить OCR результат (после слияния блоков)."""
        path = Path(path)
        with open(path, "rb") as f:
            files = {"file": (path.name, f, "application/json")}
            return self._request("PUT", f"/api/ocr/{uid}/result", files=files)

    def save_ocr_binding(self, uid: str, path: Path) -> Dict[str, Any]:
        """Сохранить привязки OCR → граф."""
        path = Path(path)
        with open(path, "rb") as f:
            files = {"file": (path.name, f, "application/json")}
            return self._request("POST", f"/api/ocr/{uid}/binding/save", files=files)

    def download_ocr_binding(self, uid: str, dest: Path) -> Path:
        """Скачать привязки OCR."""
        response = self._request_raw("GET", f"/api/ocr/{uid}/binding", timeout=60.0)
        dest = Path(dest)
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(response.content)
        return dest

    def apply_ocr_binding(self, uid: str) -> Dict[str, Any]:
        """Применить привязки к графу."""
        return self._request("POST", f"/api/ocr/{uid}/binding/apply")

    def recognize_boxes(self, uid: str, boxes: list) -> Dict[str, Any]:
        """П3: распознать вручную добавленные боксы (батчем). boxes: [[x0,y0,x1,y1], ...]."""
        return self._request("POST", f"/api/ocr/{uid}/recognize",
                             json={"boxes": boxes}, timeout=200.0)

    def save_ocr_validation(self, uid: str, path: Path) -> Dict[str, Any]:
        """Сохранить результаты валидации OCR-блоков."""
        path = Path(path)
        with open(path, "rb") as f:
            files = {"file": (path.name, f, "application/json")}
            return self._request("POST", f"/api/ocr/{uid}/validation/save", files=files)

    def download_ocr_validation(self, uid: str, dest: Path) -> Path:
        """Скачать результаты валидации OCR."""
        response = self._request_raw("GET", f"/api/ocr/{uid}/validation", timeout=60.0)
        dest = Path(dest)
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(response.content)
        return dest

    def rollback_diagram(self, uid: str, target_status: str,
                         preserve_ocr: bool = False,
                         preserve_contours: bool = False) -> Dict[str, Any]:
        """Откатить диаграмму до указанного этапа."""
        url = f"/api/diagrams/{uid}/rollback?target_status={target_status}"
        if preserve_ocr:
            url += "&preserve_ocr=true"
        if preserve_contours:
            url += "&preserve_contours=true"
        return self._request("POST", url)

    # === Contours ===

    def get_contours_status(self, uid: str) -> Dict[str, Any]:
        """Проверить наличие контуров и статистику."""
        return self._request("GET", f"/api/contours/{uid}/status")

    def extract_contours(self, uid: str, ann_ids=None) -> Dict[str, Any]:
        """Запустить распознавание контуров по требованию.

        ann_ids: список COCO id выбранных элементов (None = все подходящие).
        Возвращает {"status": "started", "task_id": ...}.
        """
        return self._request("POST", f"/api/contours/{uid}/extract", json={"ann_ids": ann_ids})

    def download_contours_auto(self, uid: str, dest: Path) -> Path:
        """Скачать contours_auto.json."""
        response = self._request_raw("GET", f"/api/contours/{uid}/auto", timeout=60.0)
        dest = Path(dest)
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(response.content)
        return dest

    def download_contours_validated(self, uid: str, dest: Path) -> Path:
        """Скачать contours_validated.json."""
        response = self._request_raw("GET", f"/api/contours/{uid}/validated", timeout=60.0)
        dest = Path(dest)
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(response.content)
        return dest

    def upload_contours_validated(self, uid: str, path: Path) -> Dict[str, Any]:
        """Загрузить contours_validated.json."""
        path = Path(path)
        with open(path, "rb") as f:
            files = {"file": (path.name, f, "application/json")}
            return self._request("PUT", f"/api/contours/{uid}/validated", files=files)

    def upload_contours_training(self, uid: str, path: Path) -> Dict[str, Any]:
        """Загрузить contours_training.json (approved polygons for SAM2 fine-tuning)."""
        path = Path(path)
        with open(path, "rb") as f:
            files = {"file": (path.name, f, "application/json")}
            return self._request("PUT", f"/api/contours/{uid}/training", files=files)

    def auto_accept_contours(self, uid: str) -> Dict[str, Any]:
        """Auto-accept всех контуров."""
        return self._request("POST", f"/api/contours/{uid}/auto-accept")

    def complete_contour_validation(self, uid: str) -> Dict[str, Any]:
        """Завершить валидацию контуров."""
        return self._request("POST", f"/api/contours/{uid}/complete")

    # === «Проверен полностью» (Ф1-Д.3) ===

    def get_verified(self, uid: str) -> Dict[str, Any]:
        """Флаги слоёв detection/graph/binding и можно ли их ставить."""
        return self._request("GET", f"/api/diagrams/{uid}/verified")

    def set_verified(self, uid: str, layer: str, value: bool) -> Dict[str, Any]:
        """Поставить/снять «проверен полностью» у подтверждённого слоя."""
        return self._request("PUT", f"/api/diagrams/{uid}/verified/{layer}",
                             params={"value": "true" if value else "false"})

    # === Projects ===

    def list_projects(self) -> List[Dict[str, Any]]:
        """Получить список проектов."""
        try:
            result = self._request("GET", "/api/projects/")
            return result.get("items", result) if isinstance(result, dict) else result
        except APIError:
            # Fallback если API проектов не работает
            return [{"code": "thermohydraulics", "name": "Термогидравлика"}]

    def get_project_classes(self, project_code: str) -> Dict[str, Any]:
        """Получить список классов проекта.

        Returns:
            {"project_code": "...", "num_classes": N, "classes": [{"id": N, "name": "..."}, ...]}
        """
        return self._request("GET", f"/api/projects/{project_code}/classes")

    # === Operations ===

    def retry_operation(self, uid: str) -> Dict[str, Any]:
        """Повторить операцию после ошибки."""
        return self._request("POST", f"/api/diagrams/{uid}/retry")

    def reupload_original(self, uid: str, file_path: Path) -> Dict[str, Any]:
        """Перезагрузить оригинальное изображение."""
        file_path = Path(file_path)

        with open(file_path, "rb") as f:
            files = {"file": (file_path.name, f, "image/png")}

            return self._request(
                "POST",
                f"/api/diagrams/{uid}/reupload-original",
                files=files,
            )
