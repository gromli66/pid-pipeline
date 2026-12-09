"""
OCR Binding Tab — вкладка привязки OCR текста к узлам графа.

НОВАЯ АРХИТЕКТУРА (v2):
  3 подвкладки вместо единого пространства:
  1) KKS — коррекция и привязка названия KKS
  2) Диаметр — привязка диаметров к рёбрам
  3) Другое — прочие блоки + финальное подтверждение

Классификация запускается автоматически при загрузке.
Цвета OCR-боксов = соответствие паттерну (зелёный/жёлтый/оранжевый/серый).
На каждой подвкладке: добавить, удалить, перенести, корректировать.
Навигация между подвкладками без потери прогресса.
"""

import json
import logging
import tempfile
from pathlib import Path
from typing import Optional

from PySide6.QtWidgets import (
    QWidget, QVBoxLayout, QHBoxLayout,
    QPushButton, QLabel, QMessageBox, QApplication,
    QTabWidget, QTabBar,
)
from PySide6.QtCore import Signal, Slot, Qt, QThread, QTimer
from PySide6.QtGui import QColor
from ui.tabs.blind_overwrite import BlindOverwriteGuard
from modules.graph.core import graph_revision, text_binding
from ui.tabs.save_mode import NonInteractiveSaveMixin
from ui.widgets.appearance_panel import AppearanceMixin

from ui.services.api_client import APIClient, APIError
from ui.services.artifact_downloader import (
    ArtifactDownloader, Job, artifact, endpoint, one,
)
from ui.services.recognize_worker import RecognizeWorker
from ui.services.thread_lifetime import hand_over
from ui.editors.ocr_binding_editor import OcrBindingEditor
from ui.widgets.toolbar_buttons import (
    make_undo_button, make_save_button, make_confirm_button,
)
from ui.tabs.scene_lifetime import adopt_editor_scene

logger = logging.getLogger(__name__)


def _bbox_to_bbox_dist(a: list, b: list) -> float:
    """Расстояние между границами двух bbox."""
    dx = max(0, max(a[0] - b[2], b[0] - a[2]))
    dy = max(0, max(a[1] - b[3], b[1] - a[3]))
    return (dx * dx + dy * dy) ** 0.5


def _sorted_edge_key(ek: str) -> str:
    """Нормализовать edge_key: 'B|A' → 'A|B' (sorted)."""
    parts = ek.split("|", 1)
    if len(parts) == 2:
        return f"{min(parts[0], parts[1])}|{max(parts[0], parts[1])}"
    return ek


#: Что вкладка тянет с сервера. OCR-артефакты идут своими эндпоинтами
#: APIClient, а не общим download_artifact.
#:
#: ⛔ `failure_key` у графа (пункт 1.x8, механизм 1.23) — различение 404/прочее:
#: 404 = сохранённой работы законно нет (первый заход), любой другой отказ =
#: она могла быть. Молча взять фолбэк здесь дороже, чем кажется: `_save_binding`
#: кладёт `_graph_data` обратно в `graph_validated`, то есть первое же
#: «Сохранить» (или тик автосохранения) затрёт сохранённый граф исходным.
#:
#: ⛔ `swallow=(APIError,)` у необязательных (пункт 1.x10, решение 0.5) — то же
#: правило, что у графовой вкладки: отказ СЕРВЕРА терпим (артефакта может
#: законно не быть), отказ ЛОКАЛЬНОГО ДИСКА — нет. Граница проходит по
#: `APIError`: сетевые сбои и коды HTTP в него завёрнуты, а запись в файл лежит
#: за обёрткой, поэтому не-`APIError` = «скачанное не легло на диск». Молча
#: проглоченный `ocr_binding` = вкладка открыта с ПУСТЫМИ привязками, а
#: `_save_binding` пишет их обратно безусловно — работа оператора стирается
#: и без его участия (автосохранение зовёт тот же метод по таймеру).
#:
#: ⛔ `failure_key` у привязок (пункт 1.x12, механизм 1.23) — остаток той же
#: истории с другой стороны границы: 5xx ЗАВЁРНУТ в `APIError`, поэтому
#: `swallow` его не берёт и вкладка открывается пустой так же молча, как при
#: законном 404. Различение то же, что у графа: 404 = привязок законно нет
#: (первый заход), любой другой отказ сервера = они МОГЛИ лежать.
_ARTIFACTS = (
    one(artifact("original_image", "original.png"), required=True),
    one(endpoint("download_ocr_result", "ocr_result.json", "ocr_result"),
        required=True),
    Job((artifact("graph_validated", "graph_validated.json", key="graph"),
         artifact("graph_json", "graph_validated.json", key="graph")),
        required=True, failure_key="saved_graph_download_failed"),
    Job((artifact("coco_validated", "coco_validated.json", key="coco"),
         artifact("coco_predicted", "coco_predicted.json", key="coco")),
        swallow=(APIError,),
        silent_ok="COCO обратно на сервер эта вкладка не пишет: подмена "
                  "validated на predicted стоит оператору только рамок узлов "
                  "на подложке, а не его работы"),
    one(endpoint("download_ocr_binding", "ocr_binding.json", "binding"),
        swallow=(APIError,), failure_key="binding_download_failed"),
    one(endpoint("download_ocr_validation", "ocr_validation.json",
                 "ocr_validation"),
        swallow=(APIError,), failure_key="ocr_validation_download_failed"),
)


# =====================================================================
# Sub-tab toolbar widget (shared toolbar template)
# =====================================================================

#: Инструкция по диаметрам: tooltip кнопки и текст окна — один и тот же,
#: чтобы подсказка на наведении и по клику не разъезжались.
DIAMETER_HELP = """Диаметры (Ду) — как проставить

Подписью с чертежа:
• Ctrl+drag подписи на трубу — Ду встаёт на ВСЮ линию сразу;
• «Ду50», «Dy150», «0y50» берутся без вопроса;
• «VTB-107», «РОУ.С 25/13» — спросим, какое число диаметр;
• ответ «не диаметр» — к трубе не привяжется ничего;
• привязанный бокс исчезает, число остаётся квадратом на трубе.

Вручную:
• Ctrl+2×клик по трубе — ввести число;
• Ctrl+2×клик по квадрату с числом — поправить;
• пустое значение при правке — снять Ду.

Обход линий без Ду:
• Пробел или F3 — следующая линия, от самой длинной;
• Enter — окно ввода, поле уже с прошлым числом;
• Enter в окне — поставить и сразу шагнуть дальше;
• Esc — выйти из обхода.

Снять:
• Ctrl+ПКМ по линии — снять метку, бокс вернётся на своё место;
• Ctrl+Z — отменить последнее действие.

Цвета:
• фиолетовая линия и квадрат — Ду есть (одинаково, как бы ни привязали);
• красный квадрат — на линию привязаны РАЗНЫЕ Ду, клик по нему — выбрать;
• серый пунктир — Ду не требуется;
• жёлтая линия — та, на которой стоит обход."""

#: Что значат цифры счётчика покрытия.
STATS_HELP = """Покрытие диаметрами.

• линии N/M — у скольких линий из требующих Ду он уже есть;
• длина % — какая доля ДЛИНЫ труб закрыта: одна длинная магистраль
  весит больше десятка коротких перемычек, поэтому смотреть надо сюда;
• не требуется — линии, которым Ду не нужен по классу (дренажи и т.п.).

Линия — это цепочка труб между развилками и арматурой: один Ду
закрывает её целиком."""


class _SubTabToolbar(QWidget):
    """Панель OCR: Добавить бокс | Распознать | ...инструкция... | Отменить | Сохранить | Подтвердить."""

    add_clicked = Signal()
    delete_clicked = Signal()
    move_clicked = Signal()
    undo_clicked = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        layout = QHBoxLayout(self)
        layout.setContentsMargins(8, 4, 8, 4)
        layout.setSpacing(8)

        # «Добавить бокс» (рисование прямоугольника)
        self.btn_add = QPushButton("Добавить бокс")
        self.btn_add.setToolTip(
            "Добавить бокс для ручного распознавания.\n"
            "• нажми кнопку — включить режим;\n"
            "• зажми ЛКМ и обведи прямоугольником текст на схеме;\n"
            "• повтори для каждого нужного участка;\n"
            "• затем нажми «Распознать вручную»;\n"
            "• Esc или повторное нажатие — выйти из режима."
        )
        self.btn_add.setCheckable(True)
        self.btn_add.clicked.connect(self.add_clicked.emit)
        layout.addWidget(self.btn_add)

        # левая группа доп. кнопок (Распознать)
        self.custom_layout = QHBoxLayout()
        self.custom_layout.setSpacing(4)
        layout.addLayout(self.custom_layout)

        # Скрытые кнопки удаления/перемещения (совместимость с обработчиками).
        # Родитель обязателен: в раскладку они не кладутся, а виджет без
        # родителя и без раскладки — ВЕРХНЕУРОВНЕВЫЙ и живёт до конца
        # процесса. `setVisible(False)` ниже держит их скрытыми и при
        # показе родителя (пункт 1.x17).
        self.btn_del = QPushButton(self)
        self.btn_del.setCheckable(True)
        self.btn_del.setVisible(False)
        self.btn_del.clicked.connect(self.delete_clicked.emit)
        self.btn_move = QPushButton(self)
        self.btn_move.setCheckable(True)
        self.btn_move.setVisible(False)
        self.btn_move.clicked.connect(self.move_clicked.emit)

        # инструкция
        self.hint_label = QLabel("")
        self.hint_label.setStyleSheet("color: #999; font-size: 11px;")
        self.hint_label.setWordWrap(False)
        layout.addWidget(self.hint_label)

        layout.addStretch()

        self.stats_label = QLabel("")
        self.stats_label.setStyleSheet("color: #aaa; font-size: 11px;")
        layout.addWidget(self.stats_label)

        # правая группа: Отменить | Сохранить | Подтвердить
        self.btn_undo = make_undo_button(self.undo_clicked.emit)
        layout.addWidget(self.btn_undo)

        self.right_layout = QHBoxLayout()
        self.right_layout.setSpacing(4)
        layout.addLayout(self.right_layout)

    def reset_modes(self):
        self.btn_add.setChecked(False)
        self.btn_del.setChecked(False)
        self.btn_move.setChecked(False)


# =====================================================================
# Main OcrBindingTab
# =====================================================================

class OcrBindingTab(BlindOverwriteGuard, NonInteractiveSaveMixin,
                    AppearanceMixin, QWidget):
    """
    Вкладка привязки OCR текста к узлам графа.

    Содержит 3 подвкладки:
    1) KKS — коррекция и привязка
    2) Диаметр — привязка Ø к рёбрам
    3) Другое — финальное подтверждение

    Сигналы:
        confirmed — пользователь подтвердил привязку
        status_message(str) — сообщение для statusbar
    """

    confirmed = Signal()
    status_message = Signal(str)

    # Sub-tab indices
    TAB_KKS = 0
    TAB_DIAMETER = 1
    TAB_OTHER = 2

    def __init__(
        self,
        diagram_uid: str,
        diagram_name: str,
        api_client: APIClient,
        project_config_path: str = "",
        parent=None,
    ):
        super().__init__(parent)
        self.uid = diagram_uid
        self.diagram_name = diagram_name
        self.api_client = api_client
        self._project_config_path = project_config_path

        self._temp_dir_obj = tempfile.TemporaryDirectory(prefix="ocr_binding_")
        self.temp_dir = Path(self._temp_dir_obj.name)

        # Данные
        self._ocr_blocks = []
        self._graph_data = {}
        self._bindings = []
        self._saved = True
        # Привязка v3 (п. 23): формат листа и привязки оператора на блоках,
        # помеченных удалёнными (в редактор не идут, в граф возвращаются).
        self._text_legacy = False
        self._deferred_bindings: list[dict] = []
        # Отпечаток сырого OCR, из которого вкладка сама раздала id (лист без
        # текста в графе): с ним серверное слияние того же результата —
        # no-op, а не повторный прогон поверх правок оператора.
        self._raw_ocr_sha: Optional[str] = None
        # Ревизия графа, от которой строится правка (починка ревью п. 23):
        # уходит в `If-Match` при сохранении, и сервер отвечает 409, если
        # граф успел измениться (повторный OCR влил новый прогон). None —
        # граф с сервера не прочитан (запись вслепую подтверждена оператором
        # дверью `BlindOverwriteGuard`) — тогда запись безусловная.
        self._graph_revision: Optional[int] = None
        # После 409 (red-team 07.12): пока граф перечитывается, буфер в
        # редакторе устаревший — запись запрещена совсем (а не «без
        # If-Match»); конфликт, пойманный таймером, держится до кнопки, чтобы
        # тики не лили `ocr_binding.json` и не ловили 409 снова и снова.
        self._reloading = False
        self._graph_conflict: Optional[str] = None
        # Что `binding/apply` впишет в `kks_full` узлов — для зеркала в буфере.
        self._apply_kks: dict = {}
        # Снимок блоков при загрузке (`text_binding.edit_baseline`): по нему
        # сохранение помечает блоки, которые оператор поправил, — повторный
        # OCR их не перезапишет (починка ревью п. 23, дефект 2).
        self._edit_baseline: dict = {}
        # Предупреждение повторного прогона (`text_binding.attention`) было
        # показано оператору — следующее сохранение его снимает.
        self._attention_shown = False

        # Classification / validation
        self._classifications = []       # list[BlockClassification]
        self._kks_config = None
        self._cls_to_kks_config = None
        self._diameter_matcher = None
        self._retry_count = 0

        #: артефакты, чью серверную копию прочитать не удалось: запись в них
        #: заперта до явного «да» оператора (пункт 1.x14, механизм 1.x9)
        self._init_blind_overwrite()

        # Confirmation flags per sub-tab
        self._kks_confirmed = False

        # Block ownership: idx → subtab name
        self._block_subtab: dict[int, str] = {}  # "kks"/"diameter"/"other"
        # Derived index sets
        self._kks_indices = set()
        self._diameter_indices = set()
        self._other_indices = set()

        self._setup_ui()
        self._start_download()

    # =================================================================
    # UI Setup
    # =================================================================

    def _setup_ui(self):
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)

        # === Тулбар первой строкой (QHBoxLayout) — workspace вставит «← Назад»/⚙
        #     в этот же ряд, как в базовых вкладках ===
        toolbar = QHBoxLayout()
        toolbar.setContentsMargins(8, 4, 8, 4)
        toolbar.setSpacing(8)

        self.btn_add = QPushButton("Добавить бокс")
        self.btn_add.setCheckable(True)
        self.btn_add.setToolTip(
            "Добавить бокс для ручного распознавания.\n"
            "• нажми кнопку — включить режим;\n"
            "• зажми ЛКМ и обведи прямоугольником текст на схеме;\n"
            "• повтори для каждого нужного участка;\n"
            "• затем нажми «Распознать вручную»;\n"
            "• Esc или повторное нажатие — выйти из режима."
        )
        self.btn_add.clicked.connect(self._toggle_add_mode_btn)
        toolbar.addWidget(self.btn_add)

        self.btn_recognize = QPushButton("Распознать вручную")
        self.btn_recognize.setToolTip(
            "Распознать текст во всех вручную добавленных (пустых) боксах одним прогоном.\n"
            "После распознавания режим добавления выключается."
        )
        self.btn_recognize.clicked.connect(self._run_recognize)
        toolbar.addWidget(self.btn_recognize)

        # Жесты Ду нигде не подписаны, а их десяток: без этой подсказки
        # оператор узнаёт их только из чужого рассказа. Кнопка ФИКТИВНАЯ —
        # ничего не вызывает, живёт ради tooltip'а (решение оператора 26.08):
        # лишнее окно в тулбаре не нужно, а место для наведения — нужно.
        # `NoFocus` обязателен: сфокусированная кнопка перехватила бы Пробел и
        # Enter, а это клавиши обхода линий без Ду.
        self.btn_diam_help = QPushButton("Ø")
        self.btn_diam_help.setToolTip(DIAMETER_HELP)
        self.btn_diam_help.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        toolbar.addWidget(self.btn_diam_help)

        toolbar.addStretch()

        self.stats_label = QLabel("")
        self.stats_label.setStyleSheet("color: #aaa; font-size: 11px;")
        self.stats_label.setToolTip(STATS_HELP)
        toolbar.addWidget(self.stats_label)

        self.btn_undo = QPushButton("Undo")
        self.btn_undo.setToolTip("Отменить последнее действие (Ctrl+Z)")
        self.btn_undo.clicked.connect(self._undo)
        toolbar.addWidget(self.btn_undo)

        # «Проверен полностью» (Ф1-Д.3): уходит на сервер после «Подтвердить»
        from ui.widgets.verified_check import VerifiedCheck
        self.verified_check = VerifiedCheck("binding")
        toolbar.addWidget(self.verified_check)

        self.btn_save = make_save_button(self._save_binding, "Сохранить привязки на сервер")
        toolbar.addWidget(self.btn_save)

        self.btn_confirm_all = make_confirm_button(
            self._on_confirm,
            tooltip="Финальное подтверждение — сохранить и применить привязки")
        toolbar.addWidget(self.btn_confirm_all)

        layout.addLayout(toolbar)

        # Loading label (под тулбаром)
        self.loading_label = QLabel("Загрузка артефактов...")
        self.loading_label.setAlignment(Qt.AlignCenter)
        self.loading_label.setStyleSheet("color: #888; font-size: 14px; padding: 40px;")
        layout.addWidget(self.loading_label)

        # === Sub-tab 1: KKS ===
        # ⛔ Родитель и явное `hide()` обязательны: подвкладку убрал П3
        # (`addTab` ниже закомментирован, самого `sub_tabs` в коде уже нет),
        # то есть панель не попадает ни в чью раскладку и без родителя
        # остаётся ВЕРХНЕУРОВНЕВЫМ виджетом до конца процесса — по две штуки
        # на каждое открытие вкладки, у оператора (пункт 1.x17).
        self.kks_toolbar = _SubTabToolbar(self)
        self.kks_toolbar.hide()
        self.kks_toolbar.hint_label.setText(
            "Ctrl+drag: привязка/слияние | Ctrl+ПКМ: отвязка | Ctrl+2×клик: текст | Shift+клик: подтвердить"
        )
        # Custom KKS buttons
        self.btn_auto_bind_kks = QPushButton("🏷 Авто-привязка KKS")
        self.btn_auto_bind_kks.setToolTip("Привязать подтверждённые KKS к узлам оборудования")
        self.btn_auto_bind_kks.clicked.connect(self._auto_bind_kks)
        self.kks_toolbar.custom_layout.addWidget(self.btn_auto_bind_kks)

        self.btn_confirm_kks = QPushButton("✅ Подтвердить KKS")
        self.btn_confirm_kks.setToolTip("Подтвердить привязку KKS и перейти к диаметрам")
        self.btn_confirm_kks.setStyleSheet(
            "QPushButton { background-color: #4CAF50; color: white; "
            "font-weight: bold; padding: 4px 12px; border-radius: 3px; }"
            "QPushButton:hover { background-color: #45a049; }"
        )
        self.btn_confirm_kks.clicked.connect(self._confirm_kks_step)
        self.kks_toolbar.custom_layout.addWidget(self.btn_confirm_kks)

        self.btn_clear_kks = QPushButton("🗑 Очистить KKS")
        self.btn_clear_kks.setToolTip("Очистить все KKS-привязки")
        self.btn_clear_kks.clicked.connect(self._clear_kks_bindings)
        self.kks_toolbar.custom_layout.addWidget(self.btn_clear_kks)

        self.kks_toolbar.add_clicked.connect(lambda: self._toggle_add_mode(self.kks_toolbar))
        self.kks_toolbar.delete_clicked.connect(lambda: self._toggle_del_mode(self.kks_toolbar))
        self.kks_toolbar.move_clicked.connect(lambda: self._toggle_move_mode(self.kks_toolbar))
        self.kks_toolbar.undo_clicked.connect(self._undo)
        # П3: подвкладка KKS убрана
        # self.sub_tabs.addTab(self.kks_toolbar, "🏷 KKS")

        # ⛔ Тулбар «Ø Диаметр» СНЯТ (решение Максима 26.08.2026: подвкладок
        # не делаем). Он висел сиротой: `sub_tabs` в коде нет, оба `addTab`
        # закомментированы, в раскладку он не попадал никогда. Вместе с ним ушли
        # «Авто-привязка Ø» (решение №1 — авто-привязки не будет, а живая кнопка
        # под выключенным решением зальёт лист автоматикой), «Подтвердить Ø»
        # (`pass`, статус диаграммы не двигала) и «Очистить Ø» (решение 26.08:
        # не нужна, отмена — Ctrl+ПКМ и Undo).
        #
        # Ду теперь живёт в жестах редактора: Ctrl+drag подписи на ребро,
        # Ctrl+2×клик — ввод/правка, Ctrl+ПКМ — снять с линии
        # (`ui/editors/ocr_binding_editor.py`, `modules/binding/diameter_lines.py`).

        # kks/diam-тулбары создаются выше (не показываются) — тулбар OCR построен в начале _setup_ui


        # Editor (shared across sub-tabs)
        self.editor = OcrBindingEditor(self)
        adopt_editor_scene(self.editor)   # сцена умирает с виджетом (1-46)
        self.editor.setVisible(False)
        self.editor.binding_changed.connect(self._on_binding_changed)
        self.editor.blocks_changed.connect(self._on_blocks_changed)
        self.editor.status_message.connect(self._on_editor_status)
        self.editor.diameter_stats_changed.connect(self._update_current_stats)
        self.editor.mode_changed.connect(self._on_mode_changed)
        self.editor.validation_exit_requested.connect(self._on_validation_esc)
        if self._project_config_path:
            self.editor._project_config_dir = str(Path(self._project_config_path).parent)
        layout.addWidget(self.editor, stretch=1)

        # Status
        self.status_label = QLabel("")
        self.status_label.setStyleSheet("color: #aaa; padding: 4px 8px;")
        layout.addWidget(self.status_label)

    # =================================================================
    # Sub-tab switching — filter blocks
    # =================================================================

    @Slot(int)
    def _on_sub_tab_changed(self, index: int):
        """П3: подвкладки убраны — всегда простой режим, все блоки видны."""
        self._reset_all_modes()
        self.editor._bind_mode = None
        self.editor.set_block_filter(None)

    def _run_recognize(self):
        """П3: распознать вручную добавленные (пустые) боксы В ФОНЕ — вкладка не блокируется,
        можно продолжать править/привязывать/удалять."""
        if getattr(self, "_recog_thread", None) is not None:
            QMessageBox.information(self, "Распознавание",
                                    "Распознавание уже идёт, подождите.")
            return
        # держим ССЫЛКИ на dict-блоки (устойчиво к сдвигу индексов при правках)
        pending = [
            b for b in self.editor._ocr_blocks
            if b.get("merged_into") != -1
            and not (b.get("text") or "").strip()
            and b.get("bbox")
        ]
        if not pending:
            QMessageBox.information(self, "Распознавание",
                                    "Нет пустых блоков для распознавания.")
            return
        self._recog_pending = pending
        boxes = [[int(v) for v in b["bbox"]] for b in pending]

        # выйти из режима добавления, чтобы можно было сразу править
        self.editor._add_mode = False
        self.btn_add.setChecked(False)
        self.btn_recognize.setEnabled(False)
        self.status_label.setText(
            f"Распознавание {len(boxes)} боксов в фоне… можно продолжать править")

        self._recog_thread = QThread()
        self._recog_worker = RecognizeWorker(self.api_client, self.uid, boxes)
        self._recog_worker.moveToThread(self._recog_thread)
        self._recog_thread.started.connect(self._recog_worker.run)
        self._recog_worker.finished.connect(self._on_recognize_done)
        self._recog_worker.error.connect(self._on_recognize_error)
        # Гасит поток САМ поток: `_cleanup_recog_thread` зовут только слоты
        # выше, а связи с ними Qt рвёт вместе с разрушаемой вкладкой
        # (пункт 1.x17).
        self._recog_worker.finished.connect(self._recog_thread.quit)
        self._recog_worker.error.connect(self._recog_thread.quit)
        # ⛔ И уносит СЕБЯ САМ, в СВОЁМ потоке (пункт 1-46, замер §119а):
        # иначе рабочий объект переживает разрушенную вкладку сиротой
        # в кончившемся потоке — тот же шов, что у загрузчика.
        self._recog_worker.finished.connect(self._recog_worker.deleteLater)
        self._recog_worker.error.connect(self._recog_worker.deleteLater)
        # ⛔ И, наконец, поток обязан КОНЧИТЬСЯ раньше, чем процесс начнёт
        # разрушать объекты (пункт 1-50, замер §127): гашение выше
        # срабатывает только когда работник ДОРАБОТАЛ, а на молчащем
        # сервере он не дорабатывает вовсе — уход из вкладки давал тогда
        # 4 краха процесса из 4 (`0xC0000409`).
        hand_over(self, self._recog_thread, self._recog_worker,
                  name="распознавание привязки OCR", uid=self.uid)
        self._recog_thread.start()

    def _cleanup_recog_thread(self):
        t = getattr(self, "_recog_thread", None)
        if t is not None:
            t.quit()
            t.wait()
        self._recog_thread = None
        self._recog_worker = None

    @Slot(list)
    def _on_recognize_done(self, results):
        self._cleanup_recog_thread()
        pending = getattr(self, "_recog_pending", [])
        n = 0
        for b, r in zip(pending, results):
            # блок могли удалить за время распознавания
            if b.get("merged_into") == -1:
                continue
            txt = (r.get("text") or "").strip()
            b["text"] = txt
            if txt:
                n += 1
        self._recog_pending = []
        self.btn_recognize.setEnabled(True)
        # Распознанный текст — несохранённое изменение (autosave + close-guard)
        self._saved = False
        self.editor.refresh_ocr_layer()
        self.status_label.setText(f"Распознано {n}/{len(results)} блоков")

    @Slot(str)
    def _on_recognize_error(self, msg):
        self._cleanup_recog_thread()
        self._recog_pending = []
        self.btn_recognize.setEnabled(True)
        self.status_label.setText("Ошибка распознавания")
        QMessageBox.warning(self, "Ошибка", f"Не удалось распознать:\n{msg}")

    # === Панель оформления (⚙) ===
    def _appearance_editor(self):
        return getattr(self, "editor", None)

    def _build_appearance_controls(self, panel):
        self._add_bg_darkness_slider(panel)
        ed = self._appearance_editor()
        if ed is None:
            return
        self._add_color_setting(panel, "Цвет рамки текста", "text_border",
                                QColor(80, 160, 255), ed.set_text_border_color)
        self._add_color_setting(panel, "Цвет рамки бокса", "box_border",
                                QColor(235, 235, 235), ed.set_box_border_color)
        self._add_color_setting(panel, "Цвет ребра", "edge_color",
                                QColor(0, 255, 220), ed.set_edge_color)
        self._add_pct_setting(panel, "Размер подписи", "label_size",
                              float(getattr(ed, "_label_pt", 9)),
                              ed.set_label_font_size, lo=6, hi=24)
        # Субъективные размеры (только визуал; геометрия привязки — П4а).
        self._add_size_setting(panel, "Размер узлов", "size_node",
                               ed.set_node_size_factor)
        self._add_size_setting(panel, "Толщина рамки текст-боксов", "size_ocr_border",
                               ed.set_text_border_factor)

    def apply_saved_appearance(self):
        super().apply_saved_appearance()
        ed = self._appearance_editor()
        if ed is None:
            return
        self._apply_saved_color("text_border", QColor(80, 160, 255), ed.set_text_border_color)
        self._apply_saved_color("box_border", QColor(235, 235, 235), ed.set_box_border_color)
        self._apply_saved_color("edge_color", QColor(0, 255, 220), ed.set_edge_color)
        self._apply_saved_pct("label_size", 9.0, ed.set_label_font_size)
        self._apply_saved_size("size_node", ed.set_node_size_factor)
        self._apply_saved_size("size_ocr_border", ed.set_text_border_factor)

    def apply_default_appearance(self):
        super().apply_default_appearance()
        ed = self._appearance_editor()
        if ed is None:
            return
        ed.set_text_border_color(QColor(80, 160, 255))
        ed.set_box_border_color(QColor(235, 235, 235))
        ed.set_edge_color(QColor(0, 255, 220))
        ed.set_label_font_size(9)
        ed.set_node_size_factor(1.0)
        ed.set_text_border_factor(1.0)

    def _classify_blocks_into_groups(self):
        """Разбить classifications на 3 группы по типу для подвкладок.

        Заполняет _block_subtab для блоков у которых ещё нет назначения.
        Блоки, уже назначенные (вручную добавленные), не переназначаются.
        """
        from modules.ocr_validation.result import BlockType

        for cl in self._classifications:
            idx = cl.block_idx
            # Не переназначать блоки с явным назначением
            if idx in self._block_subtab:
                continue
            if cl.block_type == BlockType.KKS:
                self._block_subtab[idx] = "kks"
            elif cl.block_type == BlockType.DIAMETER:
                self._block_subtab[idx] = "diameter"
            else:
                self._block_subtab[idx] = "other"

        # Блоки без classification → "other"
        for idx, block in enumerate(self._ocr_blocks):
            if block.get("merged_into") is not None:
                continue
            if idx not in self._block_subtab:
                self._block_subtab[idx] = "other"

        self._rebuild_indices_from_subtab()

    def _rebuild_indices_from_subtab(self):
        """Пересчитать _kks_indices/_diameter_indices/_other_indices из _block_subtab."""
        self._kks_indices = {idx for idx, st in self._block_subtab.items() if st == "kks"}
        self._diameter_indices = {idx for idx, st in self._block_subtab.items() if st == "diameter"}
        self._other_indices = {idx for idx, st in self._block_subtab.items() if st == "other"}
        logger.info(
            "Block groups: KKS=%d, Diameter=%d, Other=%d",
            len(self._kks_indices), len(self._diameter_indices), len(self._other_indices),
        )

    # =================================================================
    # Stats per sub-tab
    # =================================================================

    def _update_kks_stats(self):
        kks_total = len(self._kks_indices)
        kks_bound = len(self.editor.get_kks_bindings()) if self.editor.isVisible() else 0
        status = f"KKS блоков: {kks_total} | Привязано: {kks_bound}"
        if self._kks_confirmed:
            status += " | ✅ Подтверждено"
        self.kks_toolbar.stats_label.setText(status)

    def _confirm_diameter_conflicts(self) -> bool:
        """Замок: не выпускать схему с неразрешёнными конфликтами Ду.

        Конфликт — линия, на которой висят два разных диаметра. Она уедет
        проставленной ЧАСТИЧНО: залиты только помеченные рёбра, остальные
        пустые, а пустое ребро в расчётной схеме — заводские 0.3 м, то есть
        честный Ду300 в САПФИР. Ошибка молчаливая и дорогая, а снимается одним
        кликом по красному квадрату, поэтому дверь закрыта наглухо: сначала
        разрешить, потом подтверждать.
        """
        conflicts = self.editor.diameter_conflicts()
        if not conflicts:
            return True
        where = ", ".join("Ø" + "/".join(str(v) for v in vals)
                          for _li, vals in conflicts[:5])
        if len(conflicts) > 5:
            where += ", …"
        box = QMessageBox(self)
        box.setIcon(QMessageBox.Icon.Warning)
        box.setWindowTitle("Разные Ду на одной линии")
        box.setText("Линий с двумя разными диаметрами: %d (%s)."
                    % (len(conflicts), where))
        box.setInformativeText(
            "Такая линия уедет проставленной наполовину, а пустое ребро в "
            "расчётной схеме превращается в заводской Ду300. Кликните по "
            "красному квадрату на линии, выберите нужное значение — и "
            "подтвердите снова.")
        box.exec()
        self.status_label.setText(
            "Подтверждение остановлено: линий с разными Ду — %d" % len(conflicts))
        return False

    def _update_diameter_stats(self):
        """Строка покрытия Ду в общем `stats_label` (О-8).

        Подвкладок нет (решение 26.08), отдельной панели тоже: счётчик живёт в
        той же строке, что и остальные. Список непокрытых линий не нужен —
        режим обхода И ЕСТЬ этот список, только без прокрутки глазами.
        """
        c = self.editor.diameter_coverage()
        if not c["lines_need"]:
            self._diam_stats_text = ""
            return
        pct = 100.0 * c["len_done"] / c["len_need"] if c["len_need"] else 0.0
        parts = ["Ду: линии %d/%d" % (c["lines_done"], c["lines_need"]),
                 "длина %.0f%%" % pct]
        if c["lines_skip"]:
            parts.append("не требуется %d" % c["lines_skip"])
        self._diam_stats_text = " · ".join(parts)

    def _update_other_stats(self):
        other_total = len(self._other_indices)
        bound = len(self._bindings)
        self._update_diameter_stats()
        text = f"Прочих блоков: {other_total} | Привязок: {bound}"
        if getattr(self, "_diam_stats_text", ""):
            text += " | " + self._diam_stats_text
        self.stats_label.setText(text)

    # =================================================================
    # Editor callbacks
    # =================================================================

    def _on_binding_changed(self):
        self._bindings = self.editor.get_bindings()
        self._saved = False
        self._update_current_stats()

    def _on_blocks_changed(self):
        # П3: подвкладок нет — просто держим все блоки видимыми
        self._ocr_blocks = self.editor._ocr_blocks
        self._saved = False
        self.editor.set_block_filter(None)
        self._update_other_stats()

    def _on_editor_status(self, msg: str):
        self.status_label.setText(msg)

    def _on_mode_changed(self, mode: str):
        self._reset_all_modes()

    def _on_validation_esc(self):
        """Esc в editor — просто сбросить режимы."""
        self._reset_all_modes()

    def _update_current_stats(self):
        # П3: единственная панель — статистика по привязкам
        self._update_other_stats()

    # =================================================================
    # Download
    # =================================================================

    def _start_download(self):
        self._download_thread = QThread()
        self._downloader = ArtifactDownloader(
            self.api_client, self.uid, self.temp_dir, _ARTIFACTS
        )
        self._downloader.moveToThread(self._download_thread)

        self._download_thread.started.connect(self._downloader.run)
        self._downloader.finished.connect(self._on_download_finished)
        self._downloader.error.connect(self._on_download_error)
        self._downloader.progress.connect(self._on_download_progress)
        # Гасит поток САМ поток, а не слот вкладки: связи со слотами Qt рвёт
        # вместе с разрушаемой вкладкой, и уйти из неё до конца загрузки
        # значило оставить бегущий `QThread` навсегда (пункт 1.x17).
        self._downloader.finished.connect(self._download_thread.quit)
        self._downloader.error.connect(self._download_thread.quit)
        # ⛔ И уносит СЕБЯ САМ, в СВОЁМ потоке (пункт 1-46, замер §119а):
        # вкладку РАЗРУШАЮТ, а рабочий объект держит только её словарь —
        # без этого он остаётся жить сиротой в потоке, которого больше нет,
        # и снести его сможет лишь питоний сборщик и лишь ЧУЖИМ потоком.
        # Взводить снос ПОСЛЕ конца потока бесполезно: `deleteLater()` для
        # объекта в кончившемся потоке не доставляется вовсе (замер §119б).
        self._downloader.finished.connect(self._downloader.deleteLater)
        self._downloader.error.connect(self._downloader.deleteLater)

        # ⛔ И, наконец, поток обязан КОНЧИТЬСЯ раньше, чем процесс начнёт
        # разрушать объекты (пункт 1-50, замер §127): гашение выше
        # срабатывает только когда работник ДОРАБОТАЛ, а на молчащем
        # сервере он не дорабатывает вовсе — уход из вкладки давал тогда
        # 4 краха процесса из 4 (`0xC0000409`).
        hand_over(self, self._download_thread, self._downloader,
                  name="загрузка привязки OCR", uid=self.uid)
        self._download_thread.start()

    @Slot(str)
    def _on_download_progress(self, msg: str):
        """Ход загрузки — в GUI-потоке (пункт 1.x17).

        Лямбда, связанная БЕЗ получателя-`QObject`, принадлежит отправителю,
        а отправитель переехал `moveToThread` в рабочий поток — то есть
        `setText` красил виджет оттуда, на каждом артефакте. Со `@Slot`-ом
        вкладки `Qt.AutoConnection` разворачивается в очередь GUI-потока.
        """
        self.loading_label.setText(msg)

    @Slot(dict)
    def _on_download_finished(self, artifacts: dict):
        self._download_thread.quit()
        self._download_thread.wait()

        # Не-404 при загрузке = на сервере МОГЛА лежать работа оператора,
        # которую прочитать не удалось, а открытое собрано вслепую. Запись
        # в такой артефакт запирается до явного «да» (пункт 1.x14): у графовых
        # вкладок это сделал 1.x9, а сюда запрет не доехал — эта вкладка
        # не наследует `BaseGraphTab`, и предупреждения ниже записи не мешали.
        # ⛔ Третий записываемый артефакт (`ocr_validation`) добавлен 1-41:
        # популяция закрывалась по ДВУМ, а `_save_binding` пишет ТРИ.
        self._note_unreadable(artifacts)

        try:
            # Загрузить OCR данные
            with open(artifacts["ocr_result"], encoding="utf-8") as f:
                ocr_raw = json.load(f)

            secondary_blocks = []
            # Сырой результат — отдельно от `_ocr_blocks`: туда ниже могут
            # встать правленые блоки старого файла привязки (`edited_blocks`),
            # а отпечаток `ocr_sha` сервер считает от сырого (хвост п. 23).
            raw_target = []
            if isinstance(ocr_raw, dict) and "target" in ocr_raw:
                self._ocr_blocks = ocr_raw["target"]
                raw_target = list(ocr_raw["target"] or [])
                secondary_blocks = ocr_raw.get("secondary", [])
                logger.info("Loaded new OCR format: %d target, %d secondary",
                            len(self._ocr_blocks), len(secondary_blocks))
            elif isinstance(ocr_raw, list):
                self._ocr_blocks = ocr_raw
                raw_target = list(ocr_raw)
                logger.info("Loaded legacy OCR format: %d blocks", len(self._ocr_blocks))
            else:
                raise ValueError(f"Unknown OCR format: {type(ocr_raw)}")

            with open(artifacts["graph"], encoding="utf-8") as f:
                self._graph_data = json.load(f)
            # Ревизия — из того же файла, что и граф: второй запрос дал бы
            # гонку «скачал граф, потом спросил ревизию». Граф, не скачанный
            # не по 404, неизвестен: запись вслепую подтверждает оператор
            # (`BlindOverwriteGuard`), ревизии у неё нет.
            self._graph_revision = (
                None if artifacts.get("saved_graph_download_failed")
                else graph_revision.revision_of(self._graph_data))

            if "binding" in artifacts:
                with open(artifacts["binding"], encoding="utf-8") as f:
                    binding_raw = json.load(f)
                if isinstance(binding_raw, dict) and "bindings" in binding_raw:
                    self._bindings = binding_raw["bindings"]
                    edited_blocks = binding_raw.get("edited_blocks")
                    if edited_blocks:
                        self._ocr_blocks = edited_blocks
                        logger.info("Loaded edited blocks from binding (v2): %d blocks",
                                    len(edited_blocks))
                elif isinstance(binding_raw, list):
                    self._bindings = binding_raw
                else:
                    logger.warning("Unknown binding format: %s", type(binding_raw))

            # Единый граф-JSON: если граф несёт text_blocks/bindings (сделано в
            # ручной правке или ранее здесь) — берём их как источник правды.
            # Привязка v3 (п. 23): блоки несут устойчивые `id` графа, и
            # сохранение возвращает их как есть — ни перенумерации, ни
            # «привязка уехала на соседнюю подпись» после повторного OCR.
            _gtb = self._graph_data.get("text_blocks") or []
            self._deferred_bindings = []
            if _gtb:
                (self._ocr_blocks, self._bindings,
                 self._deferred_bindings) = text_binding.editor_view(
                    self._graph_data)
                self._text_legacy = not text_binding.is_v3(self._graph_data)
                logger.info("Загружено из графа (единый источник): %d блоков / "
                            "%d привязок (+%d на удалённых блоках), формат %s",
                            len(self._ocr_blocks), len(self._bindings),
                            len(self._deferred_bindings),
                            text_binding.format_of(self._graph_data))
            elif self._bindings:
                # Граф без текста, привязки — из старого ocr_binding.json:
                # индексы привязок позиционные, лист остаётся старого формата.
                self._text_legacy = True
            else:
                # Граф без текста, сырой OCR: блоки получают id первого
                # прогона по месту на листе — тем же правилом, что у сервера.
                self._text_legacy = False
                _boxed = [b for b in self._ocr_blocks
                          if b.get("bbox") and len(b["bbox"]) == 4]
                for _blk, _bid in zip(_boxed,
                                      text_binding.assign_ocr_ids(_boxed, 1)):
                    _blk["id"] = _bid
                # Отпечаток — от СЫРОГО OCR, как у сервера
                # (`ocr_target_blocks` → `ocr_fingerprint`): от правленых
                # блоков он не совпал бы, и страховочное слияние влило бы
                # тот же результат ещё раз новым прогоном.
                self._raw_ocr_sha = text_binding.ocr_fingerprint(
                    [b for b in raw_target
                     if isinstance(b, dict) and b.get("bbox")
                     and len(b["bbox"]) == 4])
            self._edit_baseline = text_binding.edit_baseline(self._ocr_blocks)

            # COCO
            coco_data = {}
            if "coco" in artifacts:
                with open(artifacts["coco"], encoding="utf-8") as f:
                    coco_data = json.load(f)

            # Предыдущие результаты валидации
            if "ocr_validation" in artifacts:
                try:
                    with open(artifacts["ocr_validation"], encoding="utf-8") as f:
                        val_data = json.load(f)
                    from modules.ocr_validation.result import (
                        BlockClassification, BlockType, MatchQuality,
                        ValidationColor, ConfirmStatus,
                    )
                    self._classifications = []
                    for d in val_data.get("classifications", []):
                        cl = BlockClassification(
                            block_idx=d["block_idx"],
                            block_type=BlockType(d["block_type"]),
                            match_quality=MatchQuality(d["match_quality"]),
                            color=ValidationColor(d["color"]),
                            confirm_status=ConfirmStatus(d.get("confirm_status", "unconfirmed")),
                        )
                        cl.kks_full = d.get("kks_full")
                        cl.kks_block = d.get("kks_block")
                        cl.kks_system = d.get("kks_system")
                        cl.kks_fn = d.get("kks_fn")
                        cl.kks_unit = d.get("kks_unit")
                        cl.kks_num = d.get("kks_num")
                        cl.kks_suffix = d.get("kks_suffix")
                        cl.kks_span = tuple(d["kks_span"]) if d.get("kks_span") else None
                        cl.diameter_text = d.get("diameter_text")
                        cl.diameter_value = d.get("diameter_value")
                        cl.diameter_prefix = d.get("diameter_prefix")
                        cl.diameter_suffix = d.get("diameter_suffix")
                        cl.remaining_text = d.get("remaining_text", "")
                        cl.original_text = d.get("original_text", "")
                        cl.corrected_text = d.get("corrected_text", "")
                        self._classifications.append(cl)
                    logger.info("Loaded %d previous classifications", len(self._classifications))
                except Exception as exc:
                    # «Файл лёг, но не читается» — отказ того же смысла, что
                    # 5xx: серверная копия НЕИЗВЕСТНА, а `_save_binding` пишет
                    # `ocr_validation` обратно. До пункта 1-41 этот класс шёл
                    # мимо всех слоёв семьи: она закрывала сеть, диск и сервер,
                    # а порчу СОДЕРЖИМОГО скачанного — нет.
                    logger.warning("Failed to load ocr_validation: %s", exc)
                    self._classifications = []
                    self._note_unreadable(
                        {"ocr_validation_download_failed": True})

            # П3: подтянуть контуры узлов (реальная форма после этапа контуров)
            node_contours = {}
            try:
                cpath = self.temp_dir / "contours_validated.json"
                self.api_client.download_contours_validated(self.uid, cpath)
                cdata = json.load(open(cpath, encoding="utf-8"))
                for cn in cdata.get("nodes", []):
                    ann = cn.get("ann_id")
                    poly = cn.get("polygon_validated") or cn.get("polygon_auto")
                    if ann is not None and poly and len(poly) >= 3:
                        node_contours[ann] = poly
                logger.info("Контуры узлов подтянуты: %d", len(node_contours))
            except Exception as exc:
                logger.info("Контуры не подтянуты (нет/ошибка): %s", exc)

            # Загрузить данные в визуальный редактор
            image_path = str(artifacts["original_image"])
            self.editor.load_data(
                image_path,
                self._ocr_blocks,
                self._graph_data,
                self._bindings,
                coco_data=coco_data,
                secondary_blocks=secondary_blocks,
                node_contours=node_contours,
            )
            self.apply_saved_appearance()

            # Метки Ду (и KKS) живут в самом графе — поднять их сразу после
            # загрузки. ⛔ Вызов был снят вместе с подвкладками 2026-07-01 и
            # не вернулся: без него вкладка открывалась пустой, а следующее
            # сохранение сносило Ду с сервера (`_stamp_diameters` без меток
            # чистит своё). Замер редтима: сеанс 2 уезжал на сервер с `[{}, {}]`.
            self._restore_bindings_from_graph()

            # П3: авто-классификация KKS/диаметр и цветовая валидация убраны
            self.loading_label.setVisible(False)
            self.editor.setVisible(True)
            self._on_sub_tab_changed(0)
            if self._reloading:
                # Перечитано после 409: буфер снова равен серверу.
                self._reloading = False
                self._graph_conflict = None
                self._saved = True
            self._show_rerun_attention()

        except Exception as exc:
            logger.error("Failed to load OCR data: %s", exc, exc_info=True)
            QMessageBox.critical(
                self, "Ошибка",
                f"Не удалось загрузить OCR данные:\n{exc}"
            )

    def _show_rerun_attention(self) -> None:
        """Повторный OCR не подтвердил подписи оператора — сказать ему.

        Прогон их не хоронит (KKS остаётся в выгрузке), но оператор обязан
        знать, что на этих местах новый OCR прочёл другое или ничего: лог
        клиента оператор не читает (починка ревью п. 23, дефект 3).
        """
        msg = text_binding.attention_message(self._graph_data)
        if not msg:
            return
        n = len(text_binding.attention(self._graph_data))
        self.status_label.setText(
            f"⚠ Повторный OCR не подтвердил {n} подпис(ь/и) оператора — "
            "проверьте их")
        QMessageBox.warning(self, "Повторное распознавание: проверьте подписи",
                            msg)
        self._attention_shown = True

    @Slot(str)
    def _on_download_error(self, error_msg: str):
        self._download_thread.quit()
        self._download_thread.wait()
        # Ждать имеет смысл только отказа СЕРВЕРА: «OCR ещё не готов» приходит
        # 404-м, и следующая попытка его застанет. Отказ ЛОКАЛЬНОГО диска —
        # та же граница по `APIError`, что у `swallow`, — повторами не лечится,
        # а десять попыток по 5 с показывают «⏳ OCR в процессе» почти минуту:
        # оператор всё это время видит ложь о работе вместо причины отказа.
        exc = self._downloader.last_error
        if isinstance(exc, APIError) and self._retry_count < 10:
            self._retry_count += 1
            if exc.status_code == 404:
                self.loading_label.setText(
                    f"⏳ OCR в процессе... (попытка {self._retry_count}/10)")
            else:
                # ⛔ Пункт 1.x14: «в процессе» правдиво ровно у 404 — там
                # артефакта ПОКА нет. Сервер, который ответил и отказал
                # (5xx, обрыв связи, отказ прав), про работу OCR не говорит
                # ничего, и выдавать его отказ за неё — ложь на всё время
                # ретраев. Повтор при этом оставлен: шлюзовой отказ и обрыв
                # проходят со следующей попытки, лжёт не он, а текст.
                logger.warning("артефакт не отдался (%s) — повтор %d/10",
                               exc, self._retry_count)
                self.loading_label.setText(
                    f"⚠ Сервер не отдаёт данные: {error_msg}\n"
                    f"повтор через 5 с (попытка {self._retry_count}/10)")
            QTimer.singleShot(5000, self._start_download)
        else:
            self.loading_label.setText(f"❌ Ошибка: {error_msg}")

    # =================================================================
    # Auto-classification (runs at load)
    # =================================================================

    def _run_auto_classification(self):
        """Классифицировать все OCR-блоки автоматически при загрузке."""
        if not self._ocr_blocks:
            return

        try:
            from modules.kks_binding.matcher import KksMatcher
            from modules.ocr_validation.classifier import OcrBlockClassifier
            from modules.text_binding.matcher import DiameterMatcher

            # Попробовать domain_profile (v2.0) — единый конфиг
            bcfg = self._try_load_domain_binding_config()
            if bcfg:
                self._kks_config = bcfg
                self._domain_binding_config = bcfg
                kks_matcher = KksMatcher(bcfg)
                if self._diameter_matcher is None:
                    self._diameter_matcher = DiameterMatcher(bcfg)
                logger.info("Auto-classification: using DomainBindingConfig")
            else:
                # Fallback: legacy configs
                from modules.kks_binding.config import KksConfig
                kks_config_path = self._resolve_config_path("kks_config.yaml")
                self._kks_config = KksConfig.from_yaml(kks_config_path)
                kks_matcher = KksMatcher(self._kks_config)
                if self._diameter_matcher is None:
                    cfg = self._load_text_recognition_config()
                    self._diameter_matcher = DiameterMatcher(cfg.diameter)

            # Classify
            classifier = OcrBlockClassifier(self._diameter_matcher, kks_matcher)
            report = classifier.classify_all(self._ocr_blocks)

            self._classifications = report.classifications
            self.editor._ocr_classifier = classifier

            self.status_label.setText(
                f"Классификация: KKS {report.kks_exact}✓ {report.kks_corrected}~ | "
                f"Ø {report.diameter_exact + report.diameter_corrected} | "
                f"? {report.orange_count} | текст {report.annotation_count}"
            )
            logger.info(
                "Auto-classification: %d KKS exact, %d corrected, %d diameters, %d orange, %d annotations",
                report.kks_exact, report.kks_corrected,
                report.diameter_exact + report.diameter_corrected,
                report.orange_count, report.annotation_count,
            )

        except ImportError as exc:
            logger.warning("Classification modules not available: %s", exc)
        except Exception as exc:
            logger.error("Auto-classification failed: %s", exc, exc_info=True)

    def _get_classifier(self):
        """Получить или создать OcrBlockClassifier."""
        if hasattr(self.editor, '_ocr_classifier') and self.editor._ocr_classifier is not None:
            return self.editor._ocr_classifier
        try:
            from modules.kks_binding.matcher import KksMatcher
            from modules.ocr_validation.classifier import OcrBlockClassifier
            from modules.text_binding.matcher import DiameterMatcher

            self._ensure_kks_config()
            kks_matcher = KksMatcher(self._kks_config)
            if self._diameter_matcher is None:
                bcfg = getattr(self, '_domain_binding_config', None)
                if bcfg:
                    self._diameter_matcher = DiameterMatcher(bcfg)
                else:
                    cfg = self._load_text_recognition_config()
                    self._diameter_matcher = DiameterMatcher(cfg.diameter)
            classifier = OcrBlockClassifier(self._diameter_matcher, kks_matcher)
            self.editor._ocr_classifier = classifier
            return classifier
        except Exception as exc:
            logger.warning("Cannot create classifier: %s", exc)
            return None

    def _load_text_recognition_config(self):
        """Загрузить TextRecognitionConfig."""
        from modules.text_binding.config import TextRecognitionConfig
        if self._project_config_path:
            try:
                return TextRecognitionConfig.from_project_yaml(self._project_config_path)
            except Exception as exc:
                logger.warning("Failed to load config from %s: %s", self._project_config_path, exc)
        # Fallback: поиск project yaml рядом с kks_config
        from pathlib import Path as _Path
        kks_dir = _Path(self._resolve_config_path("kks_config.yaml")).parent
        project_yamls = list(kks_dir.glob("*.yaml"))
        project_yamls = [y for y in project_yamls
                         if "kks_config" not in y.name
                         and "class_to_kks" not in y.name]
        for y in project_yamls:
            test_cfg = TextRecognitionConfig.from_project_yaml(str(y))
            if test_cfg.diameter.patterns:
                logger.info("Loaded diameter config from %s", y)
                return test_cfg
        return TextRecognitionConfig()

    # =================================================================
    # KKS sub-tab actions
    # =================================================================

    def _auto_bind_kks(self):
        """Привязать подтверждённые KKS к equipment nodes."""
        if self.editor._validation_results:
            self._classifications = self.editor._validation_results
        if not self._classifications:
            QMessageBox.information(self, "Info", "Нет классификации блоков")
            return

        from modules.ocr_validation.result import ConfirmStatus, BlockType

        # Все KKS-блоки уже валидированы по конфигу — автоматически подтверждаем
        kks_count = 0
        for cl in self._classifications:
            if cl.block_type == BlockType.KKS:
                cl.confirm_status = ConfirmStatus.CONFIRMED
                kks_count += 1

        if kks_count == 0:
            QMessageBox.information(
                self, "Info",
                "Нет KKS-блоков для привязки."
            )
            return

        try:
            from modules.kks_binding.config import ClassToKksConfig
            from modules.kks_binding.binder import KksBinder

            self._ensure_kks_config()

            # ClassToKksConfig: из domain_profile (v2.0) или legacy yaml
            bcfg = getattr(self, '_domain_binding_config', None)
            if bcfg:
                self._cls_to_kks_config = self._domain_binding_to_cls_config(bcfg)
            else:
                cls_config_path = self._resolve_config_path("class_to_kks_config.yaml")
                self._cls_to_kks_config = ClassToKksConfig.from_yaml(cls_config_path)

            binder = KksBinder(self._kks_config, self._cls_to_kks_config)
            report = binder.bind(
                self._classifications,
                self._ocr_blocks,
                self._graph_data.get("nodes", []),
            )

            kks_dicts = []
            for kb in report.bindings:
                kks_dicts.append({
                    "ocr_block_idx": kb.ocr_block_idx,
                    "node_id": kb.node_id,
                    "node_class": kb.node_class,
                    "kks_full": kb.kks_full,
                    "confidence": kb.confidence,
                    "distance": kb.distance,
                    "unit_valid": kb.unit_valid,
                    "validation_msg": kb.validation_msg,
                    "reclassify_to": kb.reclassify_to,
                })

            self.editor.set_kks_bindings(kks_dicts)
            self._saved = False

            parts = [f"KKS: {report.bound} привязано"]
            if report.skipped_br:
                parts.append(f"{report.skipped_br} BR пропущено")
            if report.unit_mismatches:
                parts.append(f"{report.unit_mismatches} несовпадений unit↔class")
            if report.reclassified:
                parts.append(f"{report.reclassified} реклассифицировано")
            self.status_label.setText(" | ".join(parts))

        except ImportError as exc:
            logger.warning("KKS binding modules not available: %s", exc)
            QMessageBox.warning(self, "Ошибка", f"Модули KKS недоступны:\n{exc}")
        except Exception as exc:
            logger.error("KKS binding failed: %s", exc, exc_info=True)
            QMessageBox.warning(self, "Ошибка", f"Привязка KKS не удалась:\n{exc}")

    def _confirm_kks_step(self):
        """Подтвердить KKS-привязку, перейти к диаметрам."""
        self._kks_confirmed = True
        self._saved = False
        self._update_kks_stats()
        self.status_label.setText("✅ KKS привязка подтверждена")
        # Перейти к следующей подвкладке
        pass  # (подвкладки убраны)

    # =================================================================
    # Diameter sub-tab actions
    # =================================================================

    # ⛔ `_run_auto_bind_diameters` / `_auto_bind_diameters` сняты: авто-привязка
    # Ø выключена решением заказчика, а её единственная кнопка жила в
    # тулбаре-сироте. Вместе с ними осиротел `TextBinder` целиком.
    # `_confirm_diam_step` был `pass` — статус диаграммы он не двигал, этап
    # подтверждает `_on_confirm` на главном тулбаре.


    # =================================================================
    # Other sub-tab / clear / modes
    # =================================================================

    def _clear_kks_bindings(self):
        """Очистить только KKS-привязки."""
        reply = QMessageBox.question(
            self, "Очистка KKS",
            "Удалить все KKS-привязки?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
        )
        if reply == QMessageBox.StandardButton.Yes:
            self._kks_confirmed = False
            self._saved = False
            if self.editor.isVisible():
                self.editor.set_kks_bindings([])
            self._update_current_stats()

    def _clear_other_bindings(self):
        """Очистить прочие привязки (text→node)."""
        reply = QMessageBox.question(
            self, "Очистка",
            "Удалить все прочие привязки?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
        )
        if reply == QMessageBox.StandardButton.Yes:
            self._bindings = []
            self._saved = False
            if self.editor.isVisible():
                self.editor.clear_bindings()
            self._update_current_stats()

    def _reset_all_modes(self):
        """Сброс всех режимов → idle (pan)."""
        for tb in (self.kks_toolbar,):
            tb.reset_modes()
        self.btn_add.setChecked(False)
        self.editor._add_mode = False
        self.editor._del_mode = False
        self.editor._move_mode = False
        from PySide6.QtWidgets import QGraphicsView
        self.editor.setDragMode(QGraphicsView.DragMode.ScrollHandDrag)
        self.editor.setCursor(Qt.CursorShape.ArrowCursor)

    def _toggle_add_mode_btn(self):
        """Toggle режима «Добавить бокс» (кнопка в главном тулбаре)."""
        active = self.btn_add.isChecked()
        self._reset_all_modes()
        if active:
            self.btn_add.setChecked(True)
            self.editor._add_mode = True
            from PySide6.QtWidgets import QGraphicsView
            self.editor.setDragMode(QGraphicsView.DragMode.NoDrag)
            self.editor.setCursor(Qt.CursorShape.CrossCursor)
            self.status_label.setText("Режим добавления: обведите текст прямоугольником")

    def _toggle_add_mode(self, toolbar: _SubTabToolbar):
        active = toolbar.btn_add.isChecked()
        self._reset_all_modes()
        if active:
            toolbar.btn_add.setChecked(True)
            self.editor._add_mode = True
            from PySide6.QtWidgets import QGraphicsView
            self.editor.setDragMode(QGraphicsView.DragMode.NoDrag)
            self.editor.setCursor(Qt.CursorShape.CrossCursor)
            self.status_label.setText("Режим добавления: кликните на сцене")

    def _toggle_del_mode(self, toolbar: _SubTabToolbar):
        active = toolbar.btn_del.isChecked()
        self._reset_all_modes()
        if active:
            toolbar.btn_del.setChecked(True)
            self.editor._del_mode = True
            from PySide6.QtWidgets import QGraphicsView
            self.editor.setDragMode(QGraphicsView.DragMode.NoDrag)
            self.editor.setCursor(Qt.CursorShape.PointingHandCursor)
            self.status_label.setText("Режим удаления: кликните на бокс")

    def _toggle_move_mode(self, toolbar: _SubTabToolbar):
        active = toolbar.btn_move.isChecked()
        self._reset_all_modes()
        if active:
            toolbar.btn_move.setChecked(True)
            self.editor._move_mode = True
            from PySide6.QtWidgets import QGraphicsView
            self.editor.setDragMode(QGraphicsView.DragMode.NoDrag)
            self.editor.setCursor(Qt.CursorShape.SizeAllCursor)
            self.status_label.setText("Режим перемещения: перетащите бокс")

    # =================================================================
    # Restore bindings from graph
    # =================================================================

    def _restore_bindings_from_graph(self):
        """Восстановить KKS и diameter привязки из graph_validated.json."""
        nodes = self._graph_data.get("nodes", [])
        edges = self._graph_data.get("links", [])
        ocr_blocks = self._ocr_blocks
        n_blocks = len(ocr_blocks)

        # --- KKS ---
        kks_dicts = []
        guessed = 0
        for node in nodes:
            kks_full = node.get("kks_full")
            if not kks_full:
                continue
            node_id = node.get("id", "")
            # ⛔ Восстанавливаем ТОЛЬКО записанную связь. Прежде здесь стоял
            # `_find_ocr_near_node` — поиск ближайшего блока в 100 px, — и он
            # при открытии вкладки СОЗДАВАЛ привязки, которых оператор не делал.
            # Это не восстановление, а авто-привязка по догадке, а её решением
            # заказчика быть не должно. Если граф не помнит, какой блок дал KKS,
            # связь не выдумываем: сам `kks_full` на узле при этом цел.
            ocr_idx = node.get("kks_ocr_block_idx", -1)
            if not isinstance(ocr_idx, int) or ocr_idx < 0 or ocr_idx >= n_blocks:
                guessed += 1
                continue
            kks_dicts.append({
                "ocr_block_idx": ocr_idx,
                "node_id": node_id,
                "node_class": node.get("class_name", ""),
                "kks_full": kks_full,
                "confidence": node.get("kks_confidence", 1.0),
                "distance": 0.0,
                "unit_valid": True,
                "validation_msg": "",
                "reclassify_to": None,
            })

        if kks_dicts:
            self.editor.set_kks_bindings(kks_dicts)
            logger.info("Восстановлено KKS-привязок из графа: %d", len(kks_dicts))
        if guessed:
            logger.info("Узлов с KKS без записанного блока: %d — связь не "
                        "восстановлена (угадывать блок нельзя)", guessed)

        # --- Диаметры ---
        # Хранилище меток одно — сам граф. Второго (записи в `ocr_binding.json`)
        # сознательно нет: два ответа на вопрос «что показать при открытии»
        # дают дубли и расхождения.
        #
        # Поток (`diameter_source == "line"`) метками не считается и не
        # восстанавливается — он пересчитывается по правилу линии. Хранить его
        # было нельзя: после правки графа он устаревал молча.
        #
        # Связь метки с ОКР-блоком (`ocr_block_idx`) при перезагрузке не
        # восстанавливается: угадывать блок по тексту и расстоянию значит иногда
        # погасить ЧУЖОЙ блок. Цена — после открытия исходный текст показан в
        # полную силу, что оператору скорее на пользу.
        from modules.binding.diameter_lines import marks_from_edges

        marks = marks_from_edges(edges)
        if marks:
            self.editor.set_diameter_marks(marks)
            logger.info("Восстановлено меток Ду из графа: %d", len(marks))


    # ⛔ `_find_ocr_near_node` снят: он искал «ближайший блок в 100 px» и
    # создавал этим KKS-привязки, которых оператор не делал. Восстановление
    # работает только по ЗАПИСАННОЙ связи (`kks_ocr_block_idx`).


    #: Сколько линий уехало на сервер с конфликтом Ду — для строки состояния.
    _diameter_conflicts = 0

    def _stamp_diameters(self) -> int:
        """Записать Ду в рёбра графа: метки оператора + поток по линиям.

        Разбиение считается ЗАНОВО от того графа, который сейчас уходит на диск,
        а не берётся готовым у редактора: `Lines` держит индексы рёбер, и если
        списки успели разойтись, Ду лёг бы на чужие рёбра. Расхождение поймал бы
        отпечаток (`LinesOutOfDateError`), но дешевле его не создавать.

        Чужие записи Ду (источник не наш) не трогаются — ни при записи, ни при
        очистке: снести диаметр, которого мы не ставили, значит молча стереть
        чью-то работу.
        """
        from modules.binding.diameter_lines import (
            apply_marks, build_lines, clear_diameters,
        )

        edges = self._graph_data.get("links") or []
        nodes = self._graph_data.get("nodes") or []
        if not edges or not getattr(self.editor, "_graph_edges", None):
            # Редактор не загружен — своего мнения о диаметрах у нас нет,
            # и чистить чужую разметку не за что.
            return 0

        marks = self.editor.get_diameter_marks()
        if not marks:
            kept = clear_diameters(edges)
            if kept:
                logger.info("Ду: своих меток нет, чужих записей оставлено %d", kept)
            return 0

        rules = self.editor._diameter_line_rules()
        if rules is None:
            logger.error("Ду: таблица классов не прочитана — диаметры НЕ записаны, "
                         "чтобы не сохранить их по неверному правилу")
            return 0

        lines_ = build_lines(nodes, edges, rules)
        report = apply_marks(edges, lines_, marks, nodes)

        self._diameter_conflicts = len(report.conflicts)
        if report.conflicts:
            logger.warning("Ду: линий с двумя разными значениями: %d %s",
                           len(report.conflicts), report.conflicts[:5])
        if report.orphan_marks:
            logger.warning("Ду: меток на исчезнувших рёбрах: %d %s",
                           len(report.orphan_marks), report.orphan_marks[:5])
        if report.ineffective_marks:
            logger.warning("Ду: метки ничего не изменили (линия занята чужой "
                           "записью): %s", report.ineffective_marks[:5])
        logger.info("Ду: меток %d -> линий %d, рёбер %d (чужих оставлено %d)",
                    len(marks), report.lines_covered, report.edges_stamped,
                    report.kept_foreign_edges)
        return report.edges_stamped


    def _try_load_domain_binding_config(self):
        """Попробовать загрузить DomainBindingConfig из ocr.domain_profile_path.

        Возвращает DomainBindingConfig или None (если профиль не задан/не найден).
        Это нужно чтобы UI работал и с KKS (Latin), и с кириллическим профилем.

        П. 39: только явный путь из project YAML. Автопоиска domain_profile.yaml
        рядом с project YAML нет (файл был байтовой копией domain_profile_kks.yaml
        и снят). Относительный путь пишется от корня, где лежит `configs/`:
        в собранном клиенте это каталог exe (configs кладётся рядом с ним), а
        рабочий каталог — `_internal`/_MEIPASS (client_main.py), поэтому
        разрешение от cwd там промахивалось и спасал только автопоиск.
        """
        try:
            from modules.binding.config import DomainBindingConfig

            if not self._project_config_path:
                return None
            import yaml
            with open(self._project_config_path, encoding="utf-8") as f:
                proj = yaml.safe_load(f) or {}
            dp_path = (proj.get("ocr", {}) or {}).get("domain_profile_path")
            if not dp_path:
                return None
            p = self._resolve_profile_path(dp_path)
            if p is None:
                tried = OcrBindingTab._profile_candidates(self, dp_path)
                logger.warning(
                    "ocr.domain_profile_path=%r из %s не найден (пробовал: %s) — "
                    "привязка уйдёт на legacy kks_config.yaml",
                    dp_path, self._project_config_path,
                    "; ".join(str(c) for c in tried),
                )
                return None
            cfg = DomainBindingConfig.from_yaml(str(p))
            if cfg.code_types:
                logger.info("Loaded DomainBindingConfig from %s (%d code_types)",
                            p, len(cfg.code_types))
                return cfg

        except Exception as exc:
            logger.debug("DomainBindingConfig not available: %s", exc)
        return None

    def _resolve_profile_path(self, dp_path):
        """Путь профиля из project YAML → существующий файл или None.

        Кандидаты — `_profile_candidates`; первый существующий.
        """
        for c in OcrBindingTab._profile_candidates(self, dp_path):
            if c.exists():
                return c
        return None

    def _profile_candidates(self, dp_path):
        """Где искать профиль из project YAML (по порядку, без повторов).

        Абсолютный — только он. Иначе: от корня, где лежит `configs/` (ближний
        предок `configs` в пути project YAML); от каталога project YAML (как до
        п. 39 — путь, привязанный к самому проекту, важнее мест, зависящих от
        запуска); от каталога exe (собранный клиент, configs рядом с exe); от
        cwd; от корня репо. Пути — через abspath, а не resolve(): `configs`
        рядом с exe может быть junction/symlink на каталог с другим именем, и
        resolve() стёр бы предка `configs` из пути.
        """
        import os
        import sys
        from pathlib import Path as _Path
        p = _Path(dp_path)
        if p.is_absolute():
            return [p]
        proj = _Path(os.path.abspath(self._project_config_path))
        roots = [a.parent for a in proj.parents if a.name == "configs"][:1]
        roots.append(proj.parent)
        if getattr(sys, "frozen", False):
            roots.append(_Path(os.path.abspath(sys.executable)).parent)
        roots.append(_Path(os.path.abspath(os.getcwd())))
        roots.append(_Path(os.path.abspath(__file__)).parents[2])
        out = []
        for c in [r / p for r in roots]:
            if c not in out:
                out.append(c)
        return out

    def _domain_binding_to_cls_config(self, bcfg):
        """Адаптер: DomainBindingConfig → ClassToKksConfig для legacy KksBinder."""
        from modules.kks_binding.config import ClassToKksConfig, ClassKksRule
        cls_cfg = ClassToKksConfig()
        cls_cfg.unit_to_classes = dict(bcfg.unit_to_classes)
        for class_name, rule in bcfg.class_rules.items():
            cls_cfg.class_to_kks[class_name] = ClassKksRule(
                description="",
                kks_target=rule.kks_target,
                expected_units=list(rule.expected_units),
                reclassify_rules=dict(rule.reclassify_rules),
            )
        return cls_cfg

    def _ensure_kks_config(self):
        if self._kks_config is not None:
            return
        # Попробовать domain_profile (v2.0) — для кириллического и любого нового профиля
        bcfg = self._try_load_domain_binding_config()
        if bcfg:
            self._kks_config = bcfg  # KksMatcher принимает DomainBindingConfig
            self._domain_binding_config = bcfg
            return
        # Fallback: legacy kks_config.yaml
        from modules.kks_binding.config import KksConfig
        kks_config_path = self._resolve_config_path("kks_config.yaml")
        self._kks_config = KksConfig.from_yaml(kks_config_path)

    def _resolve_config_path(self, filename: str) -> str:
        from pathlib import Path as _Path
        if self._project_config_path:
            p = _Path(self._project_config_path).parent / filename
            if p.exists():
                return str(p)
        p = _Path("configs/projects") / filename
        if p.exists():
            return str(p)
        return filename

    # =================================================================
    # Save & Confirm
    # =================================================================

    #: чем грозит запись в артефакт, чью серверную копию не прочитали
    _BLIND_WRITE_WARNING = {
        "ocr_binding":
            "Сохранённые привязки не удалось скачать — вкладка открыта БЕЗ "
            "них.\n\n"
            "Сохранение затрёт на сервере привязки, в которых могла остаться "
            "ваша прежняя работа.",
        "graph_validated":
            "Сохранённый граф не удалось скачать — открыт ИСХОДНЫЙ, без ваших "
            "прежних правок.\n\n"
            "Сохранение затрёт на сервере сохранённый граф, в котором могла "
            "остаться ваша прежняя валидация.",
        "ocr_validation":
            "Сохранённые подтверждения блоков прочитать не удалось — вкладка "
            "открыта БЕЗ них.\n\n"
            "Сохранение затрёт на сервере подтверждения, сделанные вами "
            "в прошлый заход.",
    }

    #: артефакты, в которые пишет `_save_binding`; вопрос задаётся сразу за все
    #: — частичная запись оставила бы вкладку «сохранённой» при непрошедшей
    #: половине. Третий, `ocr_validation`, добавлен пунктом 1-41: множество
    #: ЗАПИСЫВАЕМЫХ вкладкой артефактов шире двух, которые закрыл 1.x14.
    _BLIND_WRITE_ARTIFACTS = ("ocr_binding", "graph_validated", "ocr_validation")

    #: что вкладка считает «серверную копию прочитать не удалось» (см. §5.7
    #: `UI_GUIDE`). Ключи — `Job.failure_key` из `_ARTIFACTS`.
    _UNREADABLE_FLAGS = (
        ("saved_graph_download_failed", "graph_validated",
         "Сохранённый граф не загружен",
         "Не удалось скачать сохранённый граф — открыт ИСХОДНЫЙ, "
         "без ваших прежних правок.\n\n"
         "Сохранение из этой вкладки затрёт сохранённый граф на сервере. "
         "Закройте вкладку и откройте её заново, когда связь восстановится."),
        ("binding_download_failed", "ocr_binding",
         "Сохранённые привязки не загружены",
         "Не удалось скачать сохранённые привязки — вкладка открыта БЕЗ "
         "них.\n\n"
         "Сохранение из этой вкладки затрёт привязки на сервере. Закройте "
         "вкладку и откройте её заново, когда связь восстановится."),
        ("ocr_validation_download_failed", "ocr_validation",
         "Сохранённые подтверждения не загружены",
         "Не удалось прочитать сохранённые подтверждения блоков — вкладка "
         "открыта БЕЗ них.\n\n"
         "Сохранение из этой вкладки затрёт их на сервере. Закройте вкладку "
         "и откройте её заново, когда связь восстановится."),
    )

    # `_confirm_blind_overwrite` — общая дверь `BlindOverwriteGuard`
    # (`ui/tabs/blind_overwrite.py`, пункт 1-41). До него дверь была
    # реализована здесь вторично: эта вкладка не наследует `BaseGraphTab`,
    # и запрет 1.x9 пришлось повторять — готовое расхождение того класса,
    # что 1-18 нашёл у дверей вопроса о несохранённом (4 клетки из 4).
    # Сюда сходятся все три боевых входа на запись: кнопка 💾, «Подтвердить»
    # и автосохранение (`_SAVE_METHODS["OcrBindingTab"] = "_save_binding"`).

    def _save_binding(self) -> bool:
        """Сохранить привязки и обновлённые OCR-блоки на сервер."""
        # Буфер уже помечен несвежим гейтом пересборки — писать некуда.
        if self.save_blocked_reason:
            self.status_label.setText(self.save_blocked_reason)
            return False

        # Граф перечитывается после 409 — в редакторе устаревший буфер.
        if self._reloading:
            msg = ("⚠️ Граф перечитывается с сервера — сохранение недоступно "
                   "до окончания загрузки")
            if not self._save_interactive:
                self._refuse_save(msg)
            self.status_label.setText(msg)
            return False
        # Конфликт уже известен: таймер молчит, кнопка ведёт к перечитыванию
        # без лишних заливок, заведомо получающих 409.
        if self._graph_conflict:
            return self._on_graph_conflict(APIError(self._graph_conflict, 409))

        if not self._confirm_blind_overwrite(*self._BLIND_WRITE_ARTIFACTS):
            self.status_label.setText("Сохранение отменено")
            return False

        try:
            QApplication.setOverrideCursor(Qt.WaitCursor)

            self._bindings = self.editor.get_bindings()
            ocr_blocks = self.editor._ocr_blocks

            # === 1-2. Блоки и привязки: один перевод на обе двери ===
            # Привязка v3 (п. 23): id блоков не перенумеровываются, удалённый
            # блок прогона OCR остаётся надгробием, у привязки есть `origin`.
            # П3: пустые боксы (без текста) не сохраняем — как и раньше.
            (graph_text_blocks, graph_bindings, active_blocks,
             idx_map) = text_binding.graph_text_layer(
                ocr_blocks, self._bindings,
                deferred=self._deferred_bindings, legacy=self._text_legacy,
                baseline=self._edit_baseline)
            clean_bindings = []
            for b in self._bindings:
                old_idx = b.get("ocr_block_idx")
                if old_idx is None or old_idx not in idx_map:
                    continue
                cb = dict(b)
                new_idx = idx_map[old_idx]
                cb["ocr_block_idx"] = new_idx
                cb["text"] = active_blocks[new_idx]["text"]
                cb["bbox"] = active_blocks[new_idx]["bbox"]
                clean_bindings.append(cb)

            # То же правило, что у `POST /ocr/binding/apply` (app/api/ocr.py).
            self._apply_kks = {str(b["node_id"]): b["text"]
                               for b in clean_bindings
                               if b.get("node_id") and b.get("text")}
            binding_payload = {
                "version": 2,
                "bindings": clean_bindings,
                "edited_blocks": active_blocks,
            }
            binding_path = self.temp_dir / "ocr_binding.json"
            with open(binding_path, "w", encoding="utf-8") as f:
                json.dump(binding_payload, f, ensure_ascii=False, indent=2)
            self.api_client.save_ocr_binding(self.uid, binding_path)

            # === 3. Записать диаметры в рёбра графа ===
            diameter_count = self._stamp_diameters()


            # === 4. Записать KKS в узлы графа ===
            kks_bindings = self.editor.get_kks_bindings()
            kks_count = 0
            node_by_id = {n["id"]: n for n in self._graph_data.get("nodes", [])}
            for kb in (kks_bindings or []):
                node = node_by_id.get(kb.get("node_id"))
                if not node:
                    continue
                node["kks_full"] = kb.get("kks_full", "")
                node["kks_confidence"] = kb.get("confidence", 1.0)
                for _old_key in ("kks_block", "kks_system", "kks_fn",
                                 "kks_unit", "kks_num", "kks_suffix",
                                 "label"):
                    node.pop(_old_key, None)
                old_idx = kb.get("ocr_block_idx")
                node["kks_ocr_block_idx"] = idx_map.get(old_idx, -1)
                if kb.get("reclassify_to"):
                    node["class_name"] = kb["reclassify_to"]
                kks_count += 1

            # === Единый граф-JSON: text_blocks + bindings (общий источник) ===
            # Ручная правка читает эти ключи → её «ОКР привязка» увидит то,
            # что сделано здесь, в «бусине».
            self._graph_data["text_blocks"] = graph_text_blocks
            self._graph_data["bindings"] = graph_bindings
            # Предупреждение повторного прогона оператор видел при открытии.
            if self._attention_shown:
                text_binding.clear_attention(self._graph_data)
            if not self._text_legacy and not text_binding.is_v3(self._graph_data):
                self._graph_data[text_binding.HEADER_KEY] = {
                    "version": text_binding.FORMAT_VERSION, "ocr_run": 1,
                    "ocr_sha": self._raw_ocr_sha}

            # === 5. Сохранить обновлённый граф ===
            if self._graph_data.get("links") or kks_count or active_blocks:
                graph_path = self.temp_dir / "graph_validated.json"
                with open(graph_path, "w", encoding="utf-8") as f:
                    json.dump(self._graph_data, f, ensure_ascii=False, indent=2)
                # ⛔ С ревизией (починка ревью п. 23): вкладка льёт граф
                # ЦЕЛИКОМ, и без `If-Match` её сохранение (в том числе по
                # таймеру) молча затирало прогон OCR, влитый воркером, пока
                # вкладка была открыта. Конфликт — 409, разбор — в `except`.
                saved = self.api_client.upload_validated_graph(
                    self.uid, graph_path, base_revision=self._graph_revision)
                self._adopt_graph_revision(saved)

            # === 6. Сохранить ocr_validation.json ===
            if self.editor._validation_results:
                self._classifications = self.editor._validation_results
            if self._classifications:
                from dataclasses import asdict
                val_path = self.temp_dir / "ocr_validation.json"
                val_data = {
                    "version": 1,
                    "classifications": [asdict(cl) for cl in self._classifications],
                }
                with open(val_path, "w", encoding="utf-8") as f:
                    json.dump(val_data, f, ensure_ascii=False, indent=2)
                # Отказ этого шага — такой же отказ сохранения, как и любого
                # другого: раньше он глотался предупреждением, и вкладка ниже
                # объявляла «✅ Сохранено» при непрошедшей записи (пункт 1.9).
                self.api_client.save_ocr_validation(self.uid, val_path)

            self._saved = True
            parts = [
                f"{len(clean_bindings)} привязок",
                f"{len(active_blocks)} блоков",
            ]
            if diameter_count:
                parts.append(f"{diameter_count} диаметров")
            if kks_count:
                parts.append(f"{kks_count} KKS")
            # Конфликт Ду уезжает на сервер как есть (каждое помеченное ребро
            # при своём значении), и оператор обязан это увидеть: линия с двумя
            # диаметрами превращается в расчётной схеме в канал БЕЗ диаметра,
            # то есть в заводские 0.3 м = Ду300.
            if self._diameter_conflicts:
                parts.append(f"⚠ {self._diameter_conflicts} линий с двумя Ду")
            self.status_label.setText(f"✅ Сохранено: {', '.join(parts)}")
            return True

        except APIError as exc:
            if exc.status_code != 409:
                return self._save_failed(exc)
            return self._on_graph_conflict(exc)
        except Exception as exc:
            return self._save_failed(exc)
        finally:
            QApplication.restoreOverrideCursor()

    def _adopt_graph_revision(self, reply) -> None:
        """Принять ревизию, которую сервер присвоил нашей записи."""
        rev = reply.get("revision") if isinstance(reply, dict) else None
        if rev is None:
            return
        self._graph_revision = int(rev)
        self._graph_data[graph_revision.REVISION_KEY] = int(rev)

    #: что сказать оператору, когда граф на сервере изменился под вкладкой
    _GRAPH_CONFLICT_TEXT = (
        "Граф на сервере изменился, пока вкладка была открыта (например, "
        "повторное распознавание текста влило новый прогон). Сохранение "
        "отклонено, чтобы не затереть эти изменения.")

    def _on_graph_conflict(self, exc: APIError) -> bool:
        """409 на записи графа: показать оператору и перечитать граф.

        По таймеру — строкой и БЕЗ перечитывания (правило 1-38: модалка и
        снос буфера посреди работы — не дело тика). Вкладка остаётся грязной,
        и ближайшее сохранение кнопкой получит тот же 409 уже с диалогом.
        """
        logger.warning("Граф изменён на сервере, сохранение вкладки привязки "
                       "отклонено (ревизия вкладки %s): %s",
                       self._graph_revision, exc.message)
        if not self._save_interactive:
            self._graph_conflict = exc.message
            self._refuse_save(
                "⚠️ Граф изменён на сервере (например, повторным "
                "распознаванием) — автосохранение остановлено. Правки этой "
                "вкладки после последнего сохранения записать уже нельзя: "
                "при сохранении вкладка перечитает граф с сервера.")
            self.status_label.setText(self.save_refusal)
            return False
        QMessageBox.warning(
            self, "Граф изменён на сервере",
            self._GRAPH_CONFLICT_TEXT + "\n\n"
            "Вкладка перечитает граф с сервера. Правки, сделанные здесь "
            "после последнего сохранения, придётся повторить.\n\n"
            f"Ответ сервера: {exc.message}")
        self.status_label.setText(
            "⚠️ Граф изменён на сервере — вкладка перечитывает его")
        self._reload_from_server()
        return False

    def _reload_from_server(self) -> None:
        """Перечитать артефакты вкладки с сервера (тем же загрузчиком).

        ⛔ Ревизия и «грязность» НЕ сбрасываются здесь (red-team 07.12): пока
        загрузка идёт (или упала), в редакторе старый буфер, и запись без
        `If-Match` молча затёрла бы новый прогон. Запись заперта флагом
        `_reloading` до успешной загрузки — она и обновит всё разом.
        """
        self._reloading = True
        self._retry_count = 0
        self.editor.setVisible(False)
        self.loading_label.setText("⏳ Граф изменён на сервере — загрузка...")
        self.loading_label.setVisible(True)
        self._start_download()

    def _save_failed(self, exc: Exception) -> bool:
        """Отказ записи (не конфликт ревизии): показать и остаться грязной."""
        # Единственный след ошибки — файл лога клиента: в собранном .exe
        # sys.stderr = None, и печать трассировки в консоль пропадает.
        logger.error("Не удалось сохранить привязки OCR: %s", exc, exc_info=True)
        # Гейт пересборки — не «не удалось», а «больше некуда»: привязка
        # держит `node_id`, а узлы нового поколения о них не знают (блок 5).
        # ⚠ Эта вкладка льёт ВЕСЬ граф через `/graph/save` (шаг 5 выше),
        # то есть отбитой может оказаться любая из трёх её записей.
        banner = self.rebuild_banner(exc)
        # По таймеру — строкой, а не модалкой посреди работы (1-38).
        if self._save_interactive:
            QMessageBox.warning(
                self, "Схема пересобрана" if banner else "Ошибка",
                banner or f"Не удалось сохранить привязки:\n{exc}"
            )
        else:
            self._refuse_save(
                banner or f"⚠️ Автосохранение не удалось: {exc}")
        if banner:
            self.status_label.setText(banner)
        return False

    @Slot()
    def _on_confirm(self):
        """Финальное подтверждение: сохранить + применить к графу + emit confirmed."""
        if not self._confirm_diameter_conflicts():
            return
        if not self._save_binding():
            return

        try:
            result = self.api_client.apply_ocr_binding(self.uid)
            updated = result.get("updated_nodes", 0)
            # apply пишет граф через ту же точку и поднимает ревизию. Легла
            # ровно поверх нашей записи — принимаем её (иначе следующее
            # сохранение ложно упёрлось бы в 409); иначе между нами успел
            # писать кто-то ещё, и 409 на следующем сохранении — правда.
            if (isinstance(result, dict) and self._graph_revision is not None
                    and result.get("revision") is not None
                    and result.get("base_revision") == self._graph_revision):
                self._adopt_graph_revision(result)
                # ...и её правку — в буфер, иначе следующее сохранение
                # стёрло бы `kks_full`, вписанный apply (red-team 07.12).
                for node in self._graph_data.get("nodes", []):
                    text = self._apply_kks.get(str(node.get("id", "")))
                    if text:
                        node["kks_full"] = text
            self.status_message.emit(f"✅ Привязки применены ({updated} узлов обновлено)")
        except APIError as exc:
            QMessageBox.warning(
                self, "Ошибка",
                f"Не удалось применить привязки:\n{exc.message}"
            )
            return

        # Ф1-Д.3: отметка «проверен полностью» — после прошедшего apply
        note = self.verified_check.commit(self.api_client, self.uid)
        if note:
            self.status_message.emit(note)

        self.confirmed.emit()

    # =================================================================
    # Undo
    # =================================================================

    def _undo(self):
        """Отменить последнее действие в editor."""
        if self.editor and self.editor.isVisible():
            self.editor._undo()

    # =================================================================
    # Workspace integration
    # =================================================================

    def has_unsaved_changes(self) -> bool:
        return not self._saved

    def _save_graph(self) -> bool:
        return self._save_binding()

    # =================================================================
    # Public accessors
    # =================================================================

    # ⛔ `get_propagated_diameters` снят вместе со свойством, которое он читал:
    # вызывающих не было ни одного. Поток по линии больше не хранится — он
    # вычисляется при каждой правке, и «отдать его наружу» значило бы отдать
    # снимок, устаревающий на следующем жесте.

    # =================================================================
    # Cleanup
    # =================================================================

    def cleanup(self):
        if hasattr(self, "_download_thread") and self._download_thread.isRunning():
            self._download_thread.quit()
            self._download_thread.wait(3000)
        if hasattr(self, "_temp_dir_obj"):
            self._temp_dir_obj.cleanup()
