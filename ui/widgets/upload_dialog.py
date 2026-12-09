"""
Upload Dialog - диалог загрузки новой диаграммы.

Поддерживает изображения (PNG/JPG/TIFF) и PDF. Для PDF можно выбрать страницу;
если страниц несколько — показывается предупреждение. Рендер PDF→PNG @300 DPI
выполняется на сервере при загрузке.

Станция, тип листа и тип обозначений (Ф1-Д.4, В10) — из `/upload-options`
сервера; первый пункт каждого списка — «не указано» (на сервере NULL,
«станция неизвестна»). Пустой список (старый сервер, нет файла станций) —
строка скрыта.
"""

from pathlib import Path
from typing import List, Optional

from PySide6.QtWidgets import (
    QDialog, QDialogButtonBox, QFormLayout,
    QComboBox, QLineEdit, QPushButton, QFileDialog,
    QSpinBox, QLabel, QHBoxLayout, QWidget,
)

from ui.services.ui_settings import UISettings

_PDF_EXT = ".pdf"


# Подпись пункта «станция не указана»: в фазе 1 это «Универсальная» —
# лист без станционных настроек, в БД станция NULL.
STATION_UNKNOWN_LABEL = "Универсальная (станция не указана)"
TYPE_UNKNOWN_LABEL = "Не указан"


class UploadDialog(QDialog):
    """Диалог выбора файла, проекта (и страницы для PDF) для загрузки."""

    def __init__(self, projects: List[dict], parent=None,
                 options: Optional[dict] = None):
        super().__init__(parent)
        self.setWindowTitle("Загрузить диаграмму")
        self.setMinimumWidth(420)

        layout = QFormLayout(self)

        # Файл
        self.file_input = QLineEdit()
        self.file_input.setReadOnly(True)
        self.file_input.setPlaceholderText("Выберите файл...")

        btn_browse = QPushButton("📁")
        btn_browse.setFixedWidth(30)
        btn_browse.clicked.connect(self._browse_file)

        file_widget = QWidget()
        file_layout = QHBoxLayout(file_widget)
        file_layout.setContentsMargins(0, 0, 0, 0)
        file_layout.addWidget(self.file_input)
        file_layout.addWidget(btn_browse)

        layout.addRow("Файл:", file_widget)

        # Проект
        self.project_combo = QComboBox()
        for proj in projects:
            self.project_combo.addItem(proj["name"], proj["code"])
        layout.addRow("Проект:", self.project_combo)

        # Метаданные листа (0014): данные None = «не указано». Списки могут
        # доехать позже открытия диалога (`set_options`, запрос вне GUI-потока).
        self._form = layout
        self.station_combo = QComboBox()
        self.sheet_type_combo = QComboBox()
        self.designation_combo = QComboBox()
        for label, combo in (("Станция:", self.station_combo),
                             ("Тип листа:", self.sheet_type_combo),
                             ("Тип обозначений:", self.designation_combo)):
            layout.addRow(label, combo)
        # Выбор оператора пропал из свежего списка сервера — сказать, а не
        # молча сбросить на «не указано» (red-team, круг 2).
        self.meta_warn_label = QLabel("")
        self.meta_warn_label.setStyleSheet("color: #E65100;")
        self.meta_warn_label.setWordWrap(True)
        layout.addRow("", self.meta_warn_label)
        self._lost: dict = {}
        self.set_options(options)
        for combo in (self.station_combo, self.sheet_type_combo, self.designation_combo):
            # Оператор выбрал заново — предупреждение по этой строке снято.
            combo.activated.connect(lambda _i, c=combo: self._forget_lost(c))

        # Страница PDF (скрыто по умолчанию, показывается при выборе PDF)
        self.page_spin = QSpinBox()
        self.page_spin.setMinimum(1)
        self.page_spin.setMaximum(1)
        self.page_label = QLabel("Страница PDF:")
        layout.addRow(self.page_label, self.page_spin)

        self.warn_label = QLabel("")
        self.warn_label.setStyleSheet("color: #E65100;")
        self.warn_label.setWordWrap(True)
        layout.addRow("", self.warn_label)

        self._set_pdf_controls_visible(False)

        # Кнопки
        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel
        )
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addRow(buttons)

    def set_options(self, options: Optional[dict]) -> None:
        """Заполнить списки станций и типов честным ответом сервера.

        Выбор, который есть в новом списке, сохраняется; пропавший —
        сбрасывается на «не указано» с предупреждением в диалоге. Пустой
        список — строка скрыта (если нет предупреждения по ней). Сбой
        запроса сюда не приходит: при сбое списки остаются прежними.
        """
        options = options or {}
        stations = [(name, name) for name in options.get("stations") or []]
        self._fill(self.station_combo, STATION_UNKNOWN_LABEL, stations, "Станция")
        for combo, key, what in ((self.sheet_type_combo, "sheet_types", "Тип листа"),
                                 (self.designation_combo, "designation_types",
                                  "Тип обозначений")):
            items = [(item.get("name") or item["code"], item["code"])
                     for item in options.get(key) or []]
            self._fill(combo, TYPE_UNKNOWN_LABEL, items, what)
        self._show_lost()

    def _forget_lost(self, combo: QComboBox) -> None:
        if self._lost.pop(id(combo), None) is not None:
            self._show_lost()

    def _show_lost(self) -> None:
        self.meta_warn_label.setText(
            "\n".join(f"⚠ {what} «{label}» больше нет в списке сервера — "
                      f"выберите заново." for what, label in self._lost.values()))
        self.meta_warn_label.setVisible(bool(self._lost))

    def _fill(self, combo: QComboBox, unknown_label: str, items, what: str) -> None:
        chosen, chosen_label = combo.currentData(), combo.currentText()
        combo.clear()
        combo.addItem(unknown_label, None)
        for label, code in items:
            combo.addItem(label, code)
        index = combo.findData(chosen) if chosen is not None else 0
        if index < 0:
            self._lost[id(combo)] = (what, chosen_label)
            index = 0
        elif chosen is not None:
            self._lost.pop(id(combo), None)
        combo.setCurrentIndex(index)
        self._form.setRowVisible(combo, combo.count() > 1 or id(combo) in self._lost)

    def get_sheet_meta(self) -> dict:
        """{station, sheet_type, designation_type}; None — «не указано»."""
        return {
            "station": self.station_combo.currentData(),
            "sheet_type": self.sheet_type_combo.currentData(),
            "designation_type": self.designation_combo.currentData(),
        }

    def _set_pdf_controls_visible(self, visible: bool):
        self.page_label.setVisible(visible)
        self.page_spin.setVisible(visible)
        self.warn_label.setVisible(visible)

    def _browse_file(self):
        # Стартовая папка — из последнего импорта (несуществующий путь
        # QFileDialog молча заменит дефолтной папкой).
        file_path, _ = QFileDialog.getOpenFileName(
            self, "Выберите файл", UISettings.instance().last_import_dir,
            "P&ID файлы (*.png *.jpg *.jpeg *.tiff *.tif *.pdf)"
        )
        if not file_path:
            return
        UISettings.instance().last_import_dir = str(Path(file_path).parent)
        self.file_input.setText(file_path)

        if Path(file_path).suffix.lower() == _PDF_EXT:
            self._configure_pdf(file_path)
        else:
            self._set_pdf_controls_visible(False)
            self.page_spin.setValue(1)

    def _configure_pdf(self, file_path: str):
        """Показать выбор страницы для PDF; число страниц — через PyMuPDF."""
        n_pages = self._pdf_page_count(file_path)
        self._set_pdf_controls_visible(True)
        if n_pages and n_pages > 0:
            self.page_spin.setMaximum(n_pages)
            self.page_spin.setValue(1)
            if n_pages > 1:
                self.warn_label.setText(
                    f"⚠ В PDF {n_pages} страниц. Будет загружена выбранная страница "
                    f"(по умолчанию — первая)."
                )
            else:
                self.warn_label.setText("")
        else:
            # Не удалось прочитать число страниц — ручной ввод
            self.page_spin.setMaximum(9999)
            self.page_spin.setValue(1)
            self.warn_label.setText(
                "Не удалось определить число страниц PDF. Укажите номер вручную."
            )

    @staticmethod
    def _pdf_page_count(file_path: str) -> int:
        try:
            import fitz  # PyMuPDF
            with fitz.open(file_path) as doc:
                return doc.page_count
        except Exception:
            return 0

    def get_values(self) -> tuple:
        """Вернуть (file_path, project_code, page)."""
        page = self.page_spin.value() if self.page_spin.isVisible() else 1
        return Path(self.file_input.text()), self.project_combo.currentData(), page
