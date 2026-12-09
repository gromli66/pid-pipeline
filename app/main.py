"""
P&ID Pipeline API - FastAPI Application.
"""

import asyncio
import threading
from contextlib import asynccontextmanager
from fastapi import FastAPI, Request, Depends
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from kombu.exceptions import KombuError
from redis.exceptions import RedisError
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.core.logging import setup_logging, get_logger
from app.db import async_engine, get_async_db
from app.api import projects, diagrams, detection, cvat, segmentation, skeleton, junction, graph, validation, ocr, rollback, contours, frame, stats, verified

# Настройка логирования (DEBUG по умолчанию, переключается через LOG_LEVEL в .env)
setup_logging(level=settings.LOG_LEVEL)

logger = get_logger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Lifecycle events."""
    logger.info("Starting P&ID Pipeline API v1.0.0")
    yield
    logger.info("Shutting down P&ID Pipeline API")
    await async_engine.dispose()


app = FastAPI(
    title="P&ID Pipeline API",
    description="API для обработки P&ID диаграмм",
    version="1.0.0",
    lifespan=lifespan,
)

# CORS
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,  # UI десктопный, credentials не нужны
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.exception_handler(Exception)
async def global_exception_handler(request: Request, exc: Exception):
    """Глобальный обработчик исключений."""
    logger.error(f"Unhandled exception: {request.url.path} - {exc}", exc_info=True)
    return JSONResponse(status_code=500, content={"detail": "Internal server error"})


#: Потолок Celery ping внутри `/health`, с. Сам ping ждёт воркеров 2 с, но
#: при лежащем брокере kombu добавляет свои попытки соединения (замер
#: red-team: ответ `/health` за 6,3 с). Клиент ждёт `/health` 5 с
#: (`APIClient.HEALTH_TIMEOUT_S`) и считал бы живой API мёртвым — поэтому
#: сервер отвечает не дольше потолка: брокер не ответил — `redis: unhealthy`,
#: статус `degraded` (API жив). Нить ping дорабатывает сама.
HEALTH_PING_BUDGET_S = 3.0

#: Ping — «один в полёте» в своей daemon-нити. Брокер, который принял TCP
#: и молчит, держит ping сколь угодно долго: потолок отменяет только
#: ожидание, нить живёт — и каждый `/health` оставлял бы ещё одну (замер
#: red-team: 46 запросов → 46 нитей). Пока прошлый ping висит, новый не
#: запускается: `redis: unhealthy` сразу. Нить — daemon, а не пул
#: `concurrent.futures`: нить пула интерпретатор join-ит на выходе, и
#: висящий ping делал бы остановку сервера вечной (до SIGKILL). Таймауты
#: сокета брокера в `worker/celery_app.py` не трогаем — они общие с воркерами.
_PING_IN_FLIGHT = threading.Lock()


def _deliver(fut: asyncio.Future, result, exc) -> None:
    """В цикле событий: итог ping → future, если его ещё ждут."""
    if fut.cancelled():
        return  # потолок истёк — итог никому не нужен
    if exc is not None:
        fut.set_exception(exc)
    else:
        fut.set_result(result)


def _ping_thread(control, loop: asyncio.AbstractEventLoop, fut: asyncio.Future) -> None:
    """Нить ping: итог — в цикл; замок «в полёте» снимается в любом случае."""
    result = exc = None
    try:
        result = control.ping(timeout=2)
    except BaseException as e:  # noqa: BLE001 — уходит в корутину как есть
        exc = e
    finally:
        _PING_IN_FLIGHT.release()
    if loop.is_closed():
        return
    try:
        loop.call_soon_threadsafe(_deliver, fut, result, exc)
    except RuntimeError:
        pass  # цикл закрылся между проверкой и вызовом — ждать некому


def _start_ping(control) -> asyncio.Future:
    """Запустить ping в daemon-нити (замок уже взят); future — в текущем цикле."""
    loop = asyncio.get_running_loop()
    fut = loop.create_future()
    threading.Thread(target=_ping_thread, args=(control, loop, fut),
                     name="health-ping", daemon=True).start()
    return fut


# Health
@app.get("/health", tags=["Health"])
async def health_check(db: AsyncSession = Depends(get_async_db)):
    """Проверка здоровья API и зависимостей."""
    checks = {"api": "healthy"}

    # Проверка PostgreSQL
    try:
        await db.execute(text("SELECT 1"))
        checks["database"] = "healthy"
    except Exception as e:
        checks["database"] = f"unhealthy: {e}"

    # Проверка Redis (через Celery ping). `control.ping` синхронный и ждёт
    # ответа воркеров до `timeout`: прямо в корутине он держал цикл событий
    # uvicorn (воркер один) — все запросы сервера стояли по 2 с на каждый
    # `/health`. Поэтому — в своей нити, один в полёте, под потолком.
    try:
        from worker.celery_app import celery_app
        if not _PING_IN_FLIGHT.acquire(blocking=False):
            logger.warning("/health: прошлый Celery ping ещё висит — новый не запускаю")
            checks["redis"] = "unhealthy"
        else:
            try:
                fut = _start_ping(celery_app.control)
            except BaseException:
                _PING_IN_FLIGHT.release()
                raise
            # Потолок отменяет ожидание (future), а не сам ping: нить
            # дорабатывает, снимает замок, поздний итог `_deliver` отбросит.
            result = await asyncio.wait_for(fut, timeout=HEALTH_PING_BUDGET_S)
            checks["redis"] = "healthy" if result else "no workers"
    except asyncio.TimeoutError:
        logger.warning(f"/health: Celery ping не уложился в {HEALTH_PING_BUDGET_S} с")
        checks["redis"] = "unhealthy"
    except (KombuError, RedisError, OSError) as exc:
        # Брокер недоступен (kombu/redis оборачивают отказ связи по-разному).
        # Прочее — дефект, уходит в общий обработчик с трассой.
        logger.warning(f"/health: Celery ping не прошёл: {type(exc).__name__}: {exc}")
        checks["redis"] = "unhealthy"

    status = "healthy" if all(v == "healthy" for v in checks.values()) else "degraded"
    return {"status": status, "checks": checks}


# Routers
app.include_router(projects.router, prefix="/api/projects", tags=["Projects"])
app.include_router(diagrams.router, prefix="/api/diagrams", tags=["Diagrams"])
app.include_router(frame.router, prefix="/api/frame", tags=["Frame"])
app.include_router(detection.router, prefix="/api/detection", tags=["Detection"])
app.include_router(cvat.router, prefix="/api/cvat", tags=["CVAT"])
app.include_router(segmentation.router, prefix="/api/segmentation", tags=["Segmentation"])
app.include_router(skeleton.router, prefix="/api/skeleton", tags=["Skeleton"])
app.include_router(junction.router, prefix="/api/junction", tags=["Junction"])
app.include_router(graph.router, prefix="/api/graph", tags=["Graph"])
app.include_router(validation.router, prefix="/api/validation", tags=["Validation"])
app.include_router(ocr.router, prefix="/api/ocr", tags=["OCR"])
app.include_router(contours.router, prefix="/api/contours", tags=["Contours"])
app.include_router(rollback.router, prefix="/api/diagrams", tags=["Rollback"])
app.include_router(verified.router, prefix="/api/diagrams", tags=["Verified"])
app.include_router(stats.router, prefix="/api/stats", tags=["Stats"])


@app.get("/", tags=["Root"])
async def root():
    """Корневой endpoint."""
    return {"name": "P&ID Pipeline API", "version": "1.0.0", "docs": "/docs"}
