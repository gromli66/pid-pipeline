"""
Test configuration — neutralize async engine before any app imports.
"""
import os
import sys
from pathlib import Path
from unittest.mock import MagicMock

# test_ocr_phase0.py — не pytest-модуль, а скрипт-проверка: печатает отчёт и
# зовёт sys.exit() на УРОВНЕ МОДУЛЯ. Pytest ловит это как INTERNALERROR и
# ОБРЫВАЕТ сбор целиком, поэтому всё, что идёт после него по алфавиту, в
# обычный прогон не попадало вовсе — test_phase7_cyrillic, test_refactoring,
# test_refactoring_v2, test_stage7_graph_flow, test_text_import, tests/ui,
# tests/test_worker. Запускать руками: python tests/test_ocr_phase0.py
# (в pytest.ini такая попытка уже была, но там collect_ignore не действует —
# это переменная conftest, а не опция ini, отсюда и PytestConfigWarning).
collect_ignore = ["test_ocr_phase0.py"]

# Add project root
PROJECT_ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

# Set test env vars BEFORE any app import
os.environ["DATABASE_URL"] = "sqlite:///test.db"
os.environ["STORAGE_PATH"] = "/tmp/test_storage"
os.environ["PROJECTS_CONFIG_DIR"] = "/tmp/test_configs"
os.environ["CELERY_BROKER_URL"] = "redis://localhost:6380/0"

# Monkeypatch create_async_engine to return a mock
# This prevents the crash when app.db.session is imported
import sqlalchemy.ext.asyncio as _asyncio_mod
_original_create_async_engine = _asyncio_mod.create_async_engine
_asyncio_mod.create_async_engine = lambda *a, **kw: MagicMock()

# Also patch async_sessionmaker
import sqlalchemy.ext.asyncio as _asyncio_mod2
if hasattr(_asyncio_mod2, 'async_sessionmaker'):
    _original_async_sessionmaker = _asyncio_mod2.async_sessionmaker
    _asyncio_mod2.async_sessionmaker = lambda *a, **kw: MagicMock()

# Now safe to import app modules
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

_test_engine = create_engine("sqlite:///:memory:", echo=False)
_test_session_factory = sessionmaker(bind=_test_engine)

# Patch session module after it's imported
import app.db.session as _session_mod
_session_mod.engine = _test_engine
_session_mod.SessionLocal = _test_session_factory


# --- маркеры (пункт 0.3) -----------------------------------------------------
# Ставятся автоматически, чтобы не править 22 тест-файла и не разъезжаться с
# ними дальше: признак маркера `ui` — модуль импортирует PySide6. Смотрим
# исходник модуля, а не sys.modules: sys.modules глобален, и первый же
# Qt-импорт пометил бы весь набор.
_UI_MODULES: dict[str, bool] = {}


def _needs_qt(path: str) -> bool:
    if path not in _UI_MODULES:
        try:
            _UI_MODULES[path] = "PySide6" in Path(path).read_text(encoding="utf-8", errors="replace")
        except OSError:
            _UI_MODULES[path] = False
    return _UI_MODULES[path]


def pytest_collection_modifyitems(config, items):
    import pytest

    for item in items:
        path = getattr(item, "path", None)
        if path is not None and _needs_qt(str(path)):
            item.add_marker(pytest.mark.ui)


# --- Qt-мусор не-UI наборов убирается в главном потоке -----------------------
# Механизм — тот же, что разобран в `tests/ui/conftest.py` (крах 0xC0000005:
# питоний сборщик уносит Qt-объект чужой нитью). Там уборка стоит только на
# `tests/ui`, а не-UI наборы с Qt (`ui`-маркер: модуль импортирует PySide6 —
# test_export_client, test_prtx_*, test_seat_contract…) оставляли свой мусор
# до первого UI-теста. Между ними идут наборы с рабочими нитями (asyncio-
# порталы TestClient, `asyncio_0`): журнал `gc.callbacks` полного не-UI
# прогона — 68 проходов сборщика вне главного потока. Какой из них заберёт
# Qt-мусор, решают пороги сборщика, то есть объём ЛЮБЫХ аллокаций до него:
# добавленный набор сдвигает их, и крах всплывает у первого, кто крутит
# очередь Qt (`test_apply_resize_undo_invariant.py::ed`, `processEvents`).
# Лечение то же, что в `tests/ui`: после Qt-теста — доставить отложенные
# удаления и собрать мусор здесь, в главном потоке. Только для `ui`-модулей
# вне `tests/ui` (там своя уборка): полный `gc.collect` после каждого из
# ~4800 не-UI тестов стоил бы минуты.
_UI_DIR = str(Path(__file__).resolve().parent / "ui")


def _sweep_qt_garbage() -> None:
    import gc

    try:
        from PySide6.QtCore import QEvent
        from PySide6.QtWidgets import QApplication
    except ImportError:
        return
    if QApplication.instance() is not None:
        QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    gc.collect()


import pytest as _pytest_for_hooks  # noqa: E402


@_pytest_for_hooks.hookimpl(wrapper=True)
def pytest_runtest_teardown(item, nextitem):
    """Обёртка: уборка ПОСЛЕ всех финализаторов теста, как в `tests/ui`."""
    try:
        return (yield)
    finally:
        path = getattr(item, "path", None)
        if (path is not None and _needs_qt(str(path))
                and not (str(Path(path).resolve()) + os.sep).startswith(_UI_DIR + os.sep)):
            # Упавший тест держит свой кадр (а с ним Qt-объекты) в sys.last_*
            # до call-фазы СЛЕДУЮЩЕГО теста — уборка его не увидела бы, и мусор
            # достался бы нити чужого набора. Отладчик (--pdb) уже отработал
            # в call-фазе, так что ссылки здесь больше не нужны.
            for _name in ("last_type", "last_value", "last_traceback", "last_exc"):
                if hasattr(sys, _name):
                    setattr(sys, _name, None)
            _sweep_qt_garbage()
