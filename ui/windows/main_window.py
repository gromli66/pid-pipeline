"""
Main Window — главное окно P&ID Pipeline.

Два уровня навигации:
- Page 0: Список диаграмм (DiagramListWidget)
- Page 1: Рабочее пространство диаграммы (DiagramWorkspace)
"""

import logging
import time
from typing import Optional

from PySide6.QtWidgets import (
    QMainWindow, QWidget, QVBoxLayout,
    QLabel, QMessageBox, QStatusBar, QToolBar,
    QProgressBar, QFrame, QHBoxLayout,
    QStackedWidget, QDialog,
)
from PySide6.QtCore import Qt, Slot, QTimer
from PySide6.QtGui import QAction

from ui.services.api_client import APIClient, APIError, DiagramStatus
from ui.services.off_gui import OffGuiFetch
from ui.services.progress_model import substep_status_line
from ui.services.status_provider import StatusProvider
from ui.widgets.diagram_list import DiagramListWidget
from ui.widgets.diagram_workspace import DiagramWorkspace
from ui.widgets.upload_dialog import UploadDialog
from ui._version import __version__ as APP_VERSION

logger = logging.getLogger(__name__)

# Базовый заголовок окна: в собранном клиенте показываем версию-дату,
# из исходников (dev) — исполняемый git-коммит: «какой код я гоняю»
# проверяется взглядом на заголовок, а не верой (запрос заказчика после
# путаницы с перезапусками во время правок).
APP_TITLE = "P&ID Pipeline" if APP_VERSION == "dev" else f"P&ID Pipeline {APP_VERSION}"
if APP_VERSION == "dev":
    try:
        import subprocess
        from pathlib import Path as _Path
        _r = subprocess.run(
            ["git", "log", "-1", "--format=%h %cd", "--date=format:%d.%m %H:%M"],
            cwd=_Path(__file__).resolve().parents[2],
            capture_output=True, text=True, timeout=3)
        if _r.returncode == 0 and _r.stdout.strip():
            APP_TITLE = f"P&ID Pipeline [dev {_r.stdout.strip()}]"
    except (OSError, subprocess.SubprocessError):
        pass  # без git заголовок остаётся прежним


#: Проекты, если сервер их не отдал (прежний запасной список).
_FALLBACK_PROJECTS = [{"code": "thermohydraulics", "name": "Термогидравлика"}]

#: Коды ответа, которые означают «до API не достучались» (шлюз перед ним), а
#: не отказ самого API. 503 сюда не входит: API отдаёт его сам («модель не
#: загружена» и т.п.) — значит, он жив.
_GATEWAY_DOWN_CODES = (502, 504)


def _is_connection_failure(error) -> bool:
    """Отказ запроса — это отказ СВЯЗИ с API (а не ответ API с ошибкой)?

    `APIClient` даёт `status_code == 0` ровно тогда, когда HTTP-ответа не
    было вовсе (обрыв, отказ соединения, таймаут после повторов).
    """
    return isinstance(error, APIError) and (
        not error.status_code or error.status_code in _GATEWAY_DOWN_CODES)


class MainWindow(QMainWindow):
    """Главное окно приложения."""

    #: Значок «API» ведут прежде всего исходы обычных запросов (список,
    #: проекты): успех — зелёный, отказ связи — красный. `GET /health` —
    #: только когда обычные запросы молчат: таймер раз в
    #: `CONNECTION_CHECK_MS`, проверка уходит, если последнего исхода не было
    #: `CONNECTION_IDLE_S` (ревью ветки 08.12: опрос `/health` раз в 10 с бил
    #: по серверу, где `/health` держал цикл событий на Celery ping).
    CONNECTION_CHECK_MS = 30_000
    CONNECTION_IDLE_S = 30.0

    def __init__(self):
        super().__init__()

        self.setWindowTitle(APP_TITLE)
        self.setMinimumSize(1200, 700)

        # Shared services
        import os
        self.api_client = APIClient(os.environ.get("PID_API_URL", "http://localhost:8000"))
        self.status_provider = StatusProvider(self.api_client, parent=self)
        self.status_provider.status_updated.connect(self._on_status_updated)
        self.status_provider.stages_updated.connect(self._on_stages_updated)
        self.status_provider.error_occurred.connect(self._on_status_error)

        # State
        self._projects: list = []
        #: Последнее известное состояние связи; `None` — ещё не знаем.
        self._api_up: Optional[bool] = None
        #: `time.monotonic()` последнего исхода, решившего значок (запрос
        #: или `/health`); `None` — исходов не было.
        self._last_contact: Optional[float] = None

        # Запросы вне GUI-потока (механизм п. 42 — `OffGuiFetch`): без API
        # окно не замирает, в полёте не больше одного запроса каждого вида.
        api = self.api_client
        self._health_fetch = OffGuiFetch(
            lambda: api.health_check(), name="api-health", parent=self)
        self._health_fetch.finished.connect(self._on_health_checked)
        self._projects_fetch = OffGuiFetch(
            lambda: api.list_projects(), name="project-list", parent=self)
        self._projects_fetch.finished.connect(self._on_projects_loaded)

        # UI
        self._setup_ui()
        self._setup_toolbar()
        self._setup_statusbar()

        # Load data
        QTimer.singleShot(100, self._load_initial_data)

    def _setup_ui(self):
        central = QWidget()
        self.setCentralWidget(central)
        layout = QVBoxLayout(central)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)

        # === Progress bar ===
        self.progress_frame = QFrame()
        progress_layout = QHBoxLayout(self.progress_frame)
        progress_layout.setContentsMargins(10, 5, 10, 5)

        self.progress_label = QLabel("Обработка...")
        progress_layout.addWidget(self.progress_label)

        self.progress_bar = QProgressBar()
        self.progress_bar.setRange(0, 0)
        self.progress_bar.setMaximumWidth(200)
        progress_layout.addWidget(self.progress_bar)

        progress_layout.addStretch()
        self.progress_frame.hide()
        layout.addWidget(self.progress_frame)

        # === Stacked Widget ===
        self.stack = QStackedWidget()
        layout.addWidget(self.stack)

        # Page 0: Diagram List
        self.diagram_list = DiagramListWidget(
            api_client=self.api_client,
            status_provider=self.status_provider,
        )
        self.diagram_list.diagram_selected.connect(self._on_diagram_selected)
        self.diagram_list.status_message.connect(self._on_status_message)
        self.diagram_list.show_progress.connect(self._show_progress)
        self.diagram_list.hide_progress.connect(self._hide_progress)
        self.diagram_list.list_loaded.connect(self._on_list_loaded)
        self.stack.addWidget(self.diagram_list)

        # Page 1: Diagram Workspace
        self.workspace = DiagramWorkspace(
            api_client=self.api_client,
            status_provider=self.status_provider,
        )
        self.workspace.back_requested.connect(self._on_back_to_list)
        self.workspace.status_message.connect(self._on_status_message)
        self.stack.addWidget(self.workspace)

    def _setup_toolbar(self):
        self.toolbar = QToolBar("Main")
        self.toolbar.setMovable(False)
        self.addToolBar(self.toolbar)

        self.action_upload = QAction("📁 Загрузить", self)
        self.action_upload.triggered.connect(self._on_upload_clicked)
        self.toolbar.addAction(self.action_upload)

        self.toolbar.addSeparator()

        self.action_refresh = QAction("🔄 Обновить", self)
        self.action_refresh.triggered.connect(self._on_refresh)
        self.toolbar.addAction(self.action_refresh)

        self.toolbar.addSeparator()

        # Проверка лицензии САПФИР — до начала работы, а не на экспорте:
        # раньше про неверный путь к ключу оператор узнавал в конце пайплайна.
        self.action_license = QAction("🔑 Лицензия САПФИР", self)
        self.action_license.setToolTip(
            "Проверить, видит ли программа ключ лицензии и готов ли конвертер")
        self.action_license.triggered.connect(self._on_license_clicked)
        self.toolbar.addAction(self.action_license)

    def _on_license_clicked(self):
        from ui.widgets.license_dialog import show_license_dialog
        show_license_dialog(self, self.api_client)

    def _setup_statusbar(self):
        self.statusbar = QStatusBar()
        self.setStatusBar(self.statusbar)

        # Подстадия бегущей авто-стадии открытой диаграммы (Волна B, current_step):
        # «Выделение труб · прогон модели» — слева от значка API.
        self.substep_label = QLabel()
        self.substep_label.setStyleSheet("color: gray;")
        self.statusbar.addPermanentWidget(self.substep_label)

        self.connection_label = QLabel("⚪ API: проверка…")
        self.connection_label.setStyleSheet("color: gray;")
        self.statusbar.addPermanentWidget(self.connection_label)

        # Значок обязан следить за API всё время сеанса, а не только на
        # старте: раньше при упавшем API он так и оставался зелёным. Первый
        # исход даёт стартовая загрузка списка и проектов (`_load_initial_data`);
        # таймер нужен, когда запросов нет (окно стоит, открыт лист).
        self._connection_timer = QTimer(self)
        self._connection_timer.setInterval(self.CONNECTION_CHECK_MS)
        self._connection_timer.timeout.connect(self._on_connection_tick)
        self._connection_timer.start()

    # === Navigation ===

    @Slot(str, str)
    def _on_diagram_selected(self, uid: str, name: str):
        """Двойной клик по диаграмме → открыть workspace."""
        self.workspace.load_diagram(uid, name)
        self.stack.setCurrentIndex(1)
        self.action_upload.setVisible(False)
        self.substep_label.clear()  # не показывать подстадию прошлой диаграммы
        self.setWindowTitle(f"{APP_TITLE} — {name}")

    @Slot()
    def _on_back_to_list(self):
        """Вернуться в список диаграмм."""
        self.stack.setCurrentIndex(0)
        self.action_upload.setVisible(True)
        self.substep_label.clear()
        self.setWindowTitle(APP_TITLE)
        self.diagram_list.load_diagrams()

    # === Connection ===

    @Slot()
    def _on_connection_tick(self):
        """Таймер: `/health`, только если обычные запросы молчат."""
        last = self._last_contact
        if last is not None and time.monotonic() - last < self.CONNECTION_IDLE_S:
            return
        self._check_connection()

    def _check_connection(self):
        """Запустить проверку связи в фоне (прошлая в полёте — пропуск)."""
        self._health_fetch.start()

    @Slot(object, object)
    def _on_health_checked(self, healthy, error):
        """GUI-поток: ответ `health_check` → значок «API»."""
        if error is not None:
            # `health_check` сам отвечает `False` на отказ сети и сервера;
            # сюда доходит только неожиданное — значок красный, след в логе.
            logger.warning("Проверка связи с API упала: %r", error)
        self._note_contact(error is None and bool(healthy), source="health")

    def _note_outcome(self, error, *, source: str) -> None:
        """Исход обычного запроса → значок. Успех — связь есть; отказ связи —
        её нет; ответ API с ошибкой (4xx/5xx) о связи не говорит — значок
        не трогаем, при долгом молчании его сверит `/health`."""
        if error is None:
            self._note_contact(True, source=source)
        elif _is_connection_failure(error):
            self._note_contact(False, source=source)

    def _note_contact(self, ok: bool, *, source: str) -> None:
        """Известное состояние связи → значок; API вернулся — догрузить.

        Отказ, пока API лежал, оставил на экране старый список и запасной
        перечень проектов, а просьбы того времени сброшены, — поэтому при
        возврате перезагружается всё, кроме того, чей успех и показал
        возврат.
        """
        self._last_contact = time.monotonic()
        came_back = ok and self._api_up is False
        self._set_connection(ok)
        if came_back:
            logger.info("API снова доступен (%s) — перезагружаю список и проекты",
                        source)
            if source != "projects":
                self._load_projects()
            if source != "list":
                self.diagram_list.load_diagrams()

    def _set_connection(self, ok: bool) -> None:
        self._api_up = ok
        if ok:
            self.connection_label.setText("🟢 API")
            self.connection_label.setStyleSheet("color: green;")
        else:
            self.connection_label.setText("🔴 API недоступен")
            self.connection_label.setStyleSheet("color: red;")

    @Slot(object)
    def _on_list_loaded(self, error):
        """Исход загрузки списка решает значок сам — без внеочередного
        `/health` (список грузится на каждый `status_updated`)."""
        self._note_outcome(error, source="list")

    # === Progress ===

    @Slot(str)
    def _show_progress(self, message: str):
        # Ad-hoc операции (загрузка и т.п.) — неопределённый «бегунок».
        self.progress_bar.setRange(0, 0)
        self.progress_label.setText(message)
        self.progress_frame.show()

    @Slot()
    def _hide_progress(self):
        self.progress_frame.hide()

    # === Data loading ===

    def _load_initial_data(self):
        self._load_projects()
        self.diagram_list.load_diagrams()

    def _load_projects(self):
        """Проекты — в фоне: без API старт окна не замирает на ~14 с."""
        self._projects_fetch.start()

    @Slot(object, object)
    def _on_projects_loaded(self, projects, error):
        if error is None:
            self._projects = projects
        else:
            if isinstance(error, APIError):
                logger.warning("Проекты не загружены, запасной список: %s",
                               error.message)
            else:
                logger.error("Проекты: отказ вне APIError, запасной список",
                             exc_info=(type(error), error, error.__traceback__))
            self._projects = [dict(p) for p in _FALLBACK_PROJECTS]
        self.diagram_list.set_projects(self._projects)
        self._note_outcome(error, source="projects")

    # === Upload ===

    @Slot()
    def _on_upload_clicked(self):
        if not self._projects:
            self._projects = [dict(p) for p in _FALLBACK_PROJECTS]

        dialog = UploadDialog(self._projects, self)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return

        file_path, project_code, pdf_page = dialog.get_values()
        if not file_path or not str(file_path):
            QMessageBox.warning(self, "Ошибка", "Файл не выбран")
            return

        try:
            self._show_progress("Загрузка файла...")
            info = self.api_client.upload_diagram(file_path, project_code, page=pdf_page)
            self._hide_progress()
            self.statusbar.showMessage(f"Загружено: {info.filename}", 3000)
            self.diagram_list.load_diagrams()
        except APIError as exc:
            self._hide_progress()
            QMessageBox.warning(
                self, "Ошибка",
                f"Не удалось загрузить:\n{exc.message}",
            )

    # === Refresh ===

    @Slot()
    def _on_refresh(self):
        if self.stack.currentIndex() == 0:
            self.diagram_list.load_diagrams()
        else:
            self.workspace._refresh_status()

    # === Callbacks ===

    @Slot(str, int)
    def _on_status_message(self, message: str, timeout_ms: int = 3000):
        self.statusbar.showMessage(message, timeout_ms)

    @Slot(str, object)
    def _on_status_updated(self, uid: str, status_info):
        if self.stack.currentIndex() == 0:
            self.diagram_list.load_diagrams()

    @Slot(str, object)
    def _on_stages_updated(self, uid: str, stages):
        """Подстадия бегущей авто-стадии → статусбар у значка API (Волна B).

        Только для диаграммы, открытой в workspace; ручные стадии/нет бегущей →
        пустая строка (label очищается).
        """
        if self.stack.currentIndex() != 1 or uid != getattr(self.workspace, "_uid", None):
            return
        self.substep_label.setText(substep_status_line(stages))

    @Slot(str, str)
    def _on_status_error(self, uid: str, error_message: str):
        self.statusbar.showMessage(f"Ошибка: {error_message}", 5000)

    # === Закрытие клиента ===

    def closeEvent(self, event):
        """Спросить о несохранённом, погасить фон, оставить след в логе.

        Обработчика не было вовсе, и крестик окна убивал процесс мимо всего:
        правки открытой вкладки уходили молча (вопрос задавал только путь
        «← Назад» — `DiagramWorkspace._close_active_tab`), `cleanup()` не
        звался, а о конце сеанса в логе клиента не оставалось ни строки —
        в собранном `.exe` (`console=False`) файл лога единственный след,
        `sys.stdout` там `None`.

        Это же единственная точка, где накопленное клиентом успевает уйти:
        отсюда пункт 10.15 (активное время оператора) шлёт последний батч.
        """
        if not self._confirm_unsaved():
            logger.info("Закрытие клиента отменено — несохранённые изменения")
            event.ignore()
            return

        self.workspace.cleanup()
        # Фоновые запросы окна: ответ «в полёте» на закрытое окно не ляжет и
        # новых не уйдёт (тот же замок `OffGuiFetch.shutdown`, что на выходе
        # клиента; здесь — раньше, чем `aboutToQuit`).
        self._connection_timer.stop()
        self._health_fetch.shutdown()
        self._projects_fetch.shutdown()
        self.diagram_list.shutdown()
        logger.info("Клиент закрывается")
        event.accept()

    def _confirm_unsaved(self) -> bool:
        """Вопрос об открытой вкладке с правками. `False` — не закрывать.

        Дверь одна и живёт в воркспейсе (`confirm_discard_active_tab`, пункт
        1.21): вкладка его, контракт `has_unsaved_changes()` и метод сохранения
        — тоже его. Здесь остаётся ровно то, что своё у этого пути: слово
        о действии, которое читает оператор — закрывается КЛИЕНТ, а не вкладка.

        Пока дверей было две (эту завёл пункт 1.18, вторую — «← Назад»), они
        успели разойтись в четырёх клетках; замер и перечень — в §81.
        """
        return self.workspace.confirm_discard_active_tab("выходом")
