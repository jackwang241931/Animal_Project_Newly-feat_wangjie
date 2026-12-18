"""Persistent analysis navigation and one shared, read-only weighing workspace."""
from __future__ import annotations

import json
import os
import sqlite3
from time import monotonic
from dataclasses import replace
from pathlib import Path

from PyQt6.QtCore import (
    QAbstractTableModel,
    QDateTime,
    QModelIndex,
    QSettings,
    QThread,
    QTimer,
    Qt,
    pyqtSignal,
)
from PyQt6.QtGui import QPixmap
from PyQt6.QtWidgets import (
    QWidget,
    QFrame,
    QLabel,
    QPushButton,
    QToolButton,
    QVBoxLayout,
    QHBoxLayout,
    QGridLayout,
    QComboBox,
    QFileDialog,
    QDateTimeEdit,
    QDoubleSpinBox,
    QSpinBox,
    QTableView,
    QHeaderView,
    QScrollArea,
    QAbstractItemView,
    QMessageBox,
    QProgressBar,
    QButtonGroup,
    QSizePolicy,
)
from public.function.weight.analysis_engine import (
    AnalysisConfig,
    build_analysis,
    KINDS,
    LABELS,
    time_text,
    default_cache_directory,
    source_revision,
    analysis_data_revision,
)
from public.function.weight.analysis_queries import view_payload
from public.component.weighing_charts import WeighingCharts

TITLES = {
    "id": "记录ID",
    "ch": "通道",
    "seq": "轮次",
    "t": "采样/体重时间",
    "hour": "小时起始时间",
    "start": "轮次/停留开始",
    "end": "轮次/停留结束",
    "food": "食物原始读数(g)",
    "water": "饮水原始读数(g)",
    "body": "称重原始序列(g)",
    "legacy_body": "原有效体重(g)",
    "raw_source": "读数来源",
    "kind": "类型",
    "packet": "内部数据包ID",
    "idx": "包内采样点",
    "acquired": "获取时间",
    "raw": "逐点原始读数(g)",
    "filtered": "滤波稳定值(g)",
    "w0": "空盘基准(g)",
    "net": "净读数(g)",
    "status": "质量状态",
    "time_source": "时间来源",
    "t1": "事件开始",
    "t2": "事件结束",
    "confirmed": "确认出数时间",
    "duration": "单段时长(s)",
    "event_no": "事件序号",
    "delay": "确认延迟(s)",
    "period": "昼夜时段",
    "x": "锚定基线(g)",
    "y": "结束稳态值(g)",
    "amount": "单段消耗量(g)",
    "cumulative": "累计消耗量(g)",
    "count": "事件/有效读数个数",
    "w": "原始平台值(g)",
    "weight": "净体重(g)",
    "sd": "窗口标准差(g)",
    "value": "小时汇总值(g)",
}
TIME_KEYS = {"t", "hour", "start", "end", "t1", "t2", "confirmed", "acquired"}


def module_packet_columns(kind, available):
    """Keep each module's raw readings and comparison fields on its own page."""
    unrelated = {"food", "water", "body", "legacy_body", "raw_source"} - {
        "food": {"food"},
        "water": {"water"},
        "weight": {"body", "legacy_body", "raw_source"},
    }[kind]
    words = {
        "food": ("进食", "食物"),
        "water": ("饮水",),
        "weight": ("体重", "称重", "空盘", "净重", "去空洞"),
    }[kind]
    return [
        key
        for key in available
        if key not in unrelated
        and (
            not key.startswith(("处理前_", "处理后_"))
            and key not in {"进食累积量(g)", "饮水累积量(g)", "进食处理状态", "饮水处理状态", "体重处理状态"}
            or any(word in key for word in words)
        )
    ]


def display(key, value):
    if value is None:
        return "—"
    if key in TIME_KEYS:
        return time_text(value)
    if key == "ch":
        return f"CH{int(value):02d}"
    if key == "kind":
        return LABELS.get(value, value)
    if isinstance(value, float):
        return f"{value:.3f}".rstrip("0").rstrip(".")
    return str(value)


class RecordsModel(QAbstractTableModel):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.rows = []
        self.columns = []
        self.title_overrides = {}

    def set_rows(self, rows, columns=None, title_overrides=None):
        self.beginResetModel()
        self.rows = rows
        self.columns = list(columns or (rows[0].keys() if rows else []))
        self.title_overrides = dict(title_overrides or {})
        self.endResetModel()

    def rowCount(self, parent=QModelIndex()):
        return 0 if parent.isValid() else len(self.rows)

    def columnCount(self, parent=QModelIndex()):
        return 0 if parent.isValid() else len(self.columns)

    def data(self, index, role=Qt.ItemDataRole.DisplayRole):
        if (
            not index.isValid()
            or index.row() < 0
            or index.row() >= len(self.rows)
            or index.column() < 0
            or index.column() >= len(self.columns)
        ):
            return None
        key = self.columns[index.column()]
        v = self.rows[index.row()].get(key)
        if role in (Qt.ItemDataRole.DisplayRole, Qt.ItemDataRole.ToolTipRole):
            return display(key, v)
        if role == Qt.ItemDataRole.TextAlignmentRole:
            return Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft

    def headerData(self, section, orientation, role=Qt.ItemDataRole.DisplayRole):
        if role != Qt.ItemDataRole.DisplayRole or section < 0:
            return None
        if orientation == Qt.Orientation.Vertical:
            return section + 1 if section < len(self.rows) else None
        if orientation != Qt.Orientation.Horizontal or section >= len(self.columns):
            return None
        key = self.columns[section]
        if key.startswith("文件总览·"):
            raw_key = key[len("文件总览·"):]
            return "文件总览·" + TITLES.get(raw_key, raw_key)
        return self.title_overrides.get(key) or TITLES.get(key, key)


def content_width(table, key, rows):
    """Size raw sequence columns for their full value; the table can scroll sideways."""
    base = 205 if key in TIME_KEYS else 70 if key in {"ch", "seq", "id", "idx"} else 140
    is_sequence = key in {"body", "food", "water"} or "30点" in key or "序列" in key
    if not is_sequence:
        return base
    metrics = table.fontMetrics()
    longest = max((str(row.get(key) or "") for row in rows), key=len, default="")
    return max(base, metrics.horizontalAdvance(longest) + 32)


class AnalysisSidebar(QFrame):
    requested = pyqtSignal(str)
    workflow_requested = pyqtSignal(int)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("analysisSidebar")
        self.setFixedWidth(208)
        self.setStyleSheet(
            """QFrame#analysisSidebar{background:#f4f7fb;border:1px solid #dbe6f0;border-radius:12px}
        QLabel#analysisBrandName{color:#173e65;font-size:16px;font-weight:700}
        QLabel#analysisBrandCaption{color:#8195aa;font-size:10px}
        QFrame#analysisDivider{color:#dce6f0;background:#dce6f0;max-height:1px}
        QPushButton#analysisNavItem{border:0;background:transparent;text-align:left;padding:6px 14px;color:#526d89;border-radius:8px;font-size:14px;min-height:32px}
        QPushButton#analysisNavItem:hover{background:#e8f1fa}
        QPushButton#analysisNavItem:checked{background:#2788d6;color:#ffffff;font-weight:700}
        QPushButton#analysisSubNavItem{border:0;background:transparent;text-align:left;padding:6px 12px 6px 30px;color:#526d89;border-radius:8px;font-size:14px;min-height:32px}
        QPushButton#analysisSubNavItem:hover{background:#e8f1fa}
        QPushButton#analysisSubNavItem:checked{background:#2788d6;color:#ffffff;font-weight:700}
        QWidget#analysisDataViewRow{background:transparent;border-radius:8px}
        QWidget#analysisDataViewRow[active="true"]{background:#2788d6}
        QWidget#analysisDataViewRow:hover{background:#e8f1fa}
        QWidget#analysisDataViewRow[active="true"]:hover{background:#2788d6}
        QPushButton#analysisDataView{border:0;background:transparent;text-align:left;padding:6px 14px;color:#526d89;border-radius:8px;font-size:14px;min-height:32px}
        QPushButton#analysisDataView:hover{background:transparent}
        QPushButton#analysisDataView:checked{background:transparent;color:#ffffff;font-weight:700}
        QToolButton#analysisExpandButton{border:0;background:transparent;color:#526d89;border-radius:8px;min-width:36px;min-height:32px;font-size:17px}
        QToolButton#analysisExpandButton:hover{background:transparent}
        QToolButton#analysisExpandButton[expanded="true"]{color:#526d89;background:transparent}
        QToolButton#analysisExpandButton[active="true"]{color:#ffffff;background:transparent}
        QPushButton#analysisChannelButton:checked{background:#1979c6;color:#ffffff;border:2px solid #105e9d;font-weight:700}"""
        )
        layout = QVBoxLayout(self)
        layout.setContentsMargins(10, 12, 10, 12)
        layout.setSpacing(6)

        brand = QWidget(self)
        brand_layout = QHBoxLayout(brand)
        brand_layout.setContentsMargins(2, 3, 2, 5)
        brand_layout.setSpacing(9)
        logo = QLabel()
        logo.setFixedSize(38, 38)
        pixmap = QPixmap("resource/logo.png")
        if not pixmap.isNull():
            logo.setPixmap(pixmap.scaled(
                38, 38, Qt.AspectRatioMode.KeepAspectRatio,
                Qt.TransformationMode.SmoothTransformation,
            ))
        else:
            logo.setText("达")
            logo.setAlignment(Qt.AlignmentFlag.AlignCenter)
            logo.setStyleSheet("background:#e4f1ff;color:#1979c6;border-radius:10px;font-weight:700")
        brand_layout.addWidget(logo)
        brand_text_widget = QWidget(brand)
        brand_text = QVBoxLayout(brand_text_widget)
        brand_text.setContentsMargins(0, 0, 0, 0)
        brand_text.setSpacing(1)
        brand_name = QLabel("达燊科技")
        brand_name.setObjectName("analysisBrandName")
        brand_caption = QLabel("DASHEN TECH · 动物箱平台")
        brand_caption.setObjectName("analysisBrandCaption")
        brand_text.addWidget(brand_name)
        brand_text.addWidget(brand_caption)
        brand_layout.addWidget(brand_text_widget, 1)
        self.brand_layout = brand_layout
        self.brand_text_widget = brand_text_widget
        self.brand_logo = logo
        layout.addWidget(brand)

        divider = QFrame()
        divider.setObjectName("analysisDivider")
        divider.setFrameShape(QFrame.Shape.HLine)
        divider.setFrameShadow(QFrame.Shadow.Plain)
        layout.addWidget(divider)

        self.workflow_buttons = {}
        self.buttons = {}
        for step, title in ((1, "系统状态"), (2, "实验配置"), (3, "实验控制")):
            button = self._workflow_button(step, title)
            layout.addWidget(button)

        self.data_view_row = QWidget(self)
        self.data_view_row.setObjectName("analysisDataViewRow")
        self.data_view_row.setAttribute(Qt.WidgetAttribute.WA_Hover, True)
        self.data_view_row.setSizePolicy(
            QSizePolicy.Policy.Expanding,
            QSizePolicy.Policy.Fixed,
        )
        data_view_layout = QHBoxLayout(self.data_view_row)
        data_view_layout.setContentsMargins(0, 0, 0, 0)
        data_view_layout.setSpacing(0)
        self.data_view_button = QPushButton("▤    数据查看", self.data_view_row)
        self.data_view_button.setObjectName("analysisDataView")
        self.data_view_button.setCheckable(True)
        self.data_view_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.data_view_button.clicked.connect(
            lambda _checked=False: self.workflow_requested.emit(4)
        )
        data_view_layout.addWidget(self.data_view_button, 1)
        self.data_view_arrow = QToolButton(self.data_view_row)
        self.data_view_arrow.setObjectName("analysisExpandButton")
        self.data_view_arrow.setText("›")
        self.data_view_arrow.setCursor(Qt.CursorShape.PointingHandCursor)
        self.data_view_arrow.setFixedWidth(36)
        self.data_view_arrow.setToolTip("展开或收起数据分析子项")
        self.data_view_arrow.clicked.connect(self._toggle_data_view)
        data_view_layout.addWidget(self.data_view_arrow)
        self.workflow_buttons[4] = self.data_view_button
        layout.addWidget(self.data_view_row)

        self.children = QWidget()
        self.children.setSizePolicy(
            QSizePolicy.Policy.Expanding,
            QSizePolicy.Policy.Maximum,
        )
        sub = QVBoxLayout(self.children)
        sub.setContentsMargins(0, 0, 0, 0)
        sub.setSpacing(3)
        nav_marks = {"weight": "⚖", "food": "▤", "water": "◉"}
        for kind in ("weight", "food", "water"):
            button = QPushButton(f"{nav_marks[kind]}    {LABELS[kind]}数据", self.children)
            button.setObjectName("analysisSubNavItem")
            button.setCheckable(True)
            button.setCursor(Qt.CursorShape.PointingHandCursor)
            button.setSizePolicy(
                QSizePolicy.Policy.Expanding,
                QSizePolicy.Policy.Fixed,
            )
            button.clicked.connect(lambda checked=False, k=kind: self.requested.emit(k))
            sub.addWidget(button)
            self.buttons[kind] = button
        self.children.hide()
        layout.addWidget(self.children)

        button = self._workflow_button(5, "机器视觉")
        layout.addWidget(button)
        button = self._workflow_button(6, "数据分析")
        layout.addWidget(button)
        layout.addStretch()

    def _workflow_button(self, step, title):
        icons = {1: "◉", 2: "⚙", 3: "▶", 5: "◈", 6: "◧"}
        button = QPushButton(f"{icons.get(step, '')}    {title}", self)
        button.setObjectName("analysisNavItem")
        button.setCheckable(True)
        button.setCursor(Qt.CursorShape.PointingHandCursor)
        button.setSizePolicy(
            QSizePolicy.Policy.Expanding,
            QSizePolicy.Policy.Fixed,
        )
        button.clicked.connect(
            lambda _checked=False, requested=step:
            self.workflow_requested.emit(requested)
        )
        self.workflow_buttons[step] = button
        return button

    def _set_data_view_expanded(self, expanded):
        self.children.setVisible(expanded)
        self.data_view_arrow.setText("⌄" if expanded else "›")
        self.data_view_arrow.setProperty("expanded", expanded)
        self.data_view_arrow.setProperty("active", self.data_view_button.isChecked())
        self.data_view_arrow.style().unpolish(self.data_view_arrow)
        self.data_view_arrow.style().polish(self.data_view_arrow)

    def _toggle_data_view(self):
        self._set_data_view_expanded(not self.children.isVisible())

    def set_active_step(self, step, kind=None):
        step = int(step or 0)
        for item_step, button in self.workflow_buttons.items():
            if item_step != 4:
                button.setChecked(item_step == step)
        self.data_view_button.setChecked(step == 4 or kind in self.buttons)
        self.data_view_row.setProperty(
            "active", step == 4 or kind in self.buttons
        )
        self.data_view_row.style().unpolish(self.data_view_row)
        self.data_view_row.style().polish(self.data_view_row)
        self._set_data_view_expanded(step == 4 or kind in self.buttons)
        for name, button in self.buttons.items():
            button.setChecked(name == kind)

    def set_active(self, kind=None):
        """Compatibility helper for callers that only know the analysis kind."""
        self.set_active_step(4, kind)


class AnalysisWorker(QThread):
    ready = pyqtSignal(int, object)
    failed = pyqtSignal(int, str)
    progress = pyqtSignal(str)
    preview = pyqtSignal(int, object, str)

    def __init__(self, generation, work, parent=None):
        super().__init__(parent)
        self.generation = generation
        self.work = work

    def run(self):
        try:
            value = self.work(self.isInterruptionRequested, self.progress.emit)
            if not self.isInterruptionRequested():
                self.ready.emit(self.generation, value)
        except InterruptedError:
            pass
        except Exception as error:
            if not self.isInterruptionRequested():
                self.failed.emit(self.generation, str(error))


class WeighingAnalysisPage(QWidget):
    """All modules share experiment selection, cache, filters and worker lifetime."""

    LIVE_SOURCE_KEY = "__LIVE_EXPERIMENT__"
    LIVE_EXPERIMENT_STATES = {"starting", "running", "monitoring", "stopping"}

    analysis_requested = pyqtSignal()
    analysis_completed = pyqtSignal(bool, str)

    def __init__(self, context_provider=None, parent=None):
        super().__init__(parent)
        self._keep_alive_when_detached = True
        self.context_provider = context_provider
        self.kind = "weight"
        self.result = None
        self.payload = None
        self._workers = set()
        self._generation = 0
        self._query_generation = 0
        self._page = 0
        self._more = False
        self._build_worker = self._query_worker = None
        self._building = False
        self._building_source = None
        self._analysis_enabled = False
        self._explicit_analysis_pending = False
        self._analysis_busy = False
        self._analysis_sources_locked = False
        self._selected_source_path = None
        self._live_source_path = None
        self._live_context_active = False
        self._live_analysis_attempted_for = None
        self._building_revision = None
        self._building_data_revision = None
        self._last_analyzed_revision = None
        self._last_analysis_data_revision = None
        self._last_live_analysis_at = 0.0
        self._visible_refresh = True
        self._projection_cache = {}
        self._view_payload_cache = {}
        self._prefetch_generation = 0
        self._prefetch_worker = None
        self._prefetch_queue = []
        self._prefetch_context = None
        self._dirty_params = False
        self.cache_directory = default_cache_directory()
        self._pending_range = None
        self._range_source = None
        self._range_user_changed = False
        self._busy_since = None
        self._stage_text = ""
        self._selected_channel = 1
        self._raw_preview_payload = None
        self._partial_range_initialized = False
        self._partial_range_bounds = None
        self.settings = QSettings("DashenTech", "WeighingAnalysis")
        self._live_refresh_timer = QTimer(self)
        self._live_refresh_timer.setInterval(60_000)
        self._live_refresh_timer.timeout.connect(self._refresh_live_analysis)
        self._live_mode_watch_timer = QTimer(self)
        self._live_mode_watch_timer.setInterval(1500)
        self._live_mode_watch_timer.timeout.connect(self._poll_live_experiment)
        self._build_ui()
        self.source.currentIndexChanged.connect(self._source_changed)
        for path in self.settings.value("recent_sources", [], type=list):
            if Path(str(path)).is_file():
                self._add_source(str(path), select=False)
        self._source_changed()

    def _button(self, text, slot):
        b = QPushButton(text)
        b.setCursor(Qt.CursorShape.PointingHandCursor)
        b.clicked.connect(slot)
        return b

    def _build_ui(self):
        self.setObjectName("weighingWorkspace")
        self.setStyleSheet(
            """QWidget#weighingWorkspace{background:#f3f7fc;color:#173b5c}
        QFrame[card="true"]{background:white;border:1px solid #dce7f2;border-radius:12px}
        QLabel{color:#234c6f} QPushButton,QComboBox,QDateTimeEdit,QSpinBox,QDoubleSpinBox{min-height:29px;border:1px solid #d7e3ef;border-radius:6px;padding:2px 9px;background:white;color:#294f73}
        QPushButton:hover{border-color:#4596d9;background:#f1f7ff} QPushButton:checked{background:#e2f0fd;color:#1268af;border-color:#71ace0}
        QPushButton#primary{background:#1979c6;color:white;border:0;padding:3px 18px}
        QPushButton#liveAnalysisDisabled:disabled{background:#e7edf3;color:#7c8b99;border:1px solid #d8e1ea;padding:3px 18px}
        QTableView{background:white;alternate-background-color:#f5f8fc;gridline-color:#edf2f7;border:0;color:#294a68;selection-background-color:#dceefe;selection-color:#143e63}
        QHeaderView::section{background:#eef4fa;color:#496982;border:0;border-bottom:1px solid #dce6f0;padding:8px;font-weight:600}"""
        )
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.scroll = scroll
        surface = QWidget()
        surface.setObjectName("analysisSurface")
        surface.setStyleSheet("QWidget#analysisSurface{background:#f3f7fc}")
        self.layout = QVBoxLayout(surface)
        self.layout.setContentsMargins(20, 15, 20, 20)
        self.layout.setSpacing(14)
        scroll.setWidget(surface)
        outer.addWidget(scroll)
        heading = QHBoxLayout()
        titles = QVBoxLayout()
        self.title = QLabel("称重分析")
        self.title.setStyleSheet("font-size:24px;font-weight:700;color:#173e65")
        titles.addWidget(self.title)
        titles.addWidget(QLabel("实验明细、质量追溯与时间序列"))
        heading.addLayout(titles)
        heading.addStretch()
        self.layout.addLayout(heading)
        card, form = self._card()
        row = QHBoxLayout()
        self.source = QComboBox()
        self.source.setMinimumWidth(230)
        self.source.setSizeAdjustPolicy(
            QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon
        )
        self.source.addItem("实时数据（自动分析）", self.LIVE_SOURCE_KEY)
        row.addWidget(QLabel("实验"))
        row.addWidget(self.source, 1)
        self.open_file_button = self._button("打开实验文件", self._open)
        row.addWidget(self.open_file_button)
        self.analyze = self._button(
            "开始分析", lambda _checked=False: self.analysis_requested.emit()
        )
        self.analyze.setObjectName("primary")
        row.addWidget(self.analyze)
        row.addWidget(self._button("取消", self._cancel_clicked))
        form.addLayout(row)
        row = QHBoxLayout()
        row.addWidget(QLabel("通道（单选）"))
        self.channels = {}
        self.channel_group = QButtonGroup(self)
        self.channel_group.setExclusive(True)
        for ch in range(1, 9):
            b = self._button(f"{ch:02d}", self._channel_selected)
            b.setObjectName("analysisChannelButton")
            b.setCheckable(True)
            b.setChecked(ch == 1)
            b.setFixedWidth(42)
            self.channel_group.addButton(b, ch)
            row.addWidget(b)
            self.channels[ch] = b
        row.addStretch()
        form.addLayout(row)
        self.weight_note = QLabel("体重统计：仅使用通过质量检查的净体重；异常值保留在明细中，标注为待复核。")
        self.weight_note.setStyleSheet("color:#8799aa;font-size:11px")
        form.addWidget(self.weight_note)
        time_filter_panel = QWidget(self)
        time_row = QHBoxLayout(time_filter_panel)
        time_row.setContentsMargins(0, 0, 0, 0)
        time_row.addWidget(QLabel("时间"))
        self.start = QDateTimeEdit()
        self.end = QDateTimeEdit()
        for edit in (self.start, self.end):
            edit.setCalendarPopup(True)
            edit.setDisplayFormat("yyyy-MM-dd HH:mm:ss")
            edit.setMinimumWidth(300)
            edit.setReadOnly(False)
            edit.setKeyboardTracking(False)
            edit.setDateTime(QDateTime.currentDateTime())
            edit.dateTimeChanged.connect(self._range_changed)
        time_row.addWidget(self.start)
        time_row.addWidget(QLabel("至"))
        time_row.addWidget(self.end)
        time_row.addWidget(self._button("全实验", self._full_range))
        self.parameter_button = self._button(
            "算法参数", lambda: self.parameters.setVisible(not self.parameters.isVisible())
        )
        time_row.addWidget(self.parameter_button)
        time_filter_panel.hide()
        form.addWidget(time_filter_panel)
        self.parameters = QWidget()
        grid = QGridLayout(self.parameters)
        self.parameter_controls = {}
        fields = [
            ("food_threshold", "饮食阈值(g)", 0.03, 0.001, 5),
            ("water_threshold", "饮水阈值(g)", 0.03, 0.001, 5),
            ("stable_count", "稳定窗口点数", 5, 3, 30),
            ("food_stability_g", "饮食稳定波动(g)", 0.02, 0.001, 5),
            ("water_stability_g", "饮水稳定波动(g)", 0.02, 0.001, 5),
            ("water_spill_g", "饮水大幅减重(g)", 2.0, 0.1, 100),
            ("spill_g", "疑似洒料阈值(g)", 1.5, 0.1, 100),
            ("min_weight", "体重下限(g)", 14, 1, 1000),
            ("max_weight", "体重上限(g)", 45, 2, 2000),
            ("max_std", "体重窗口SD(g)", 0.15, 0.001, 10),
            ("max_block_seconds", "长停留分块(s)", 300, 10, 3600),
            ("day_hour", "白天开始(时)", 7, 0, 22),
            ("night_hour", "夜间开始(时)", 19, 1, 23),
        ]
        for i, (key, label, default, lo, hi) in enumerate(fields):
            control = QSpinBox() if isinstance(default, int) else QDoubleSpinBox()
            control.setRange(lo, hi)
            if isinstance(control, QDoubleSpinBox):
                control.setDecimals(3)
                control.setSingleStep(0.01)
            control.setValue(default)
            control.valueChanged.connect(self._parameters_changed)
            self.parameter_controls[key] = control
            grid.addWidget(QLabel(label), i // 3, (i % 3) * 2)
            grid.addWidget(control, i // 3, (i % 3) * 2 + 1)
        self.timing = QComboBox()
        self.timing.addItem("末点对齐获取时间（FIFO推定）", "packet_end")
        self.timing.addItem("上轮获取时间顺推（推定）", "previous_start")
        self.timing.currentIndexChanged.connect(self._parameters_changed)
        grid.addWidget(QLabel("多点时间规则"), 4, 0)
        grid.addWidget(self.timing, 4, 1, 1, 5)
        grid.addWidget(
            QLabel("参数修改后需重新分析；文件中已有结果会优先显示，缺少的分析类型按原始数据计算。多点采样时间须结合下位机协议确认。"), 5, 0, 1, 6
        )
        form.addWidget(self.parameters)
        self.parameters.hide()
        self.layout.addWidget(card)
        self.status = QLabel("请选择实验文件，再点击“开始分析”。分析不会改写原始数据。")
        self.status.setWordWrap(True)
        self.status.setStyleSheet("color:#64819a;padding:2px 3px")
        status_row = QHBoxLayout()
        status_row.addWidget(self.status, 1)
        self.loading_status = QLabel("加载中…")
        self.loading_status.setStyleSheet(
            "background:#e2f1ff;color:#156fc1;border-radius:10px;padding:5px 10px;font-weight:700"
        )
        self.loading_status.setVisible(False)
        status_row.addWidget(self.loading_status)
        self.layout.addLayout(status_row)
        self.activity = QProgressBar()
        self.activity.setRange(0, 0)
        self.activity.setTextVisible(False)
        self.activity.setFixedHeight(4)
        self.activity.setStyleSheet(
            "QProgressBar{border:0;background:#e5edf6;border-radius:2px} QProgressBar::chunk{background:#3695db;border-radius:2px}"
        )
        self.activity.hide()
        self.layout.addWidget(self.activity)
        self._activity_timer = QTimer(self)
        self._activity_timer.setInterval(1000)
        self._activity_timer.timeout.connect(self._activity_tick)
        card, body = self._card()
        top = QHBoxLayout()
        self.table_title = QLabel("分析数据")
        self.table_title.setStyleSheet("font-weight:700;font-size:15px")
        top.addWidget(self.table_title)
        top.addStretch()
        self.export_button = self._button("导出当前分析数据", self._export)
        top.addWidget(self.export_button)
        body.addLayout(top)
        self.model = RecordsModel(self)
        self.table = QTableView()
        self.table.setModel(self.model)
        self.table.setAlternatingRowColors(True)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        # Keep the analysis table comfortably tall like the local-data page;
        # the old 340px cap left only a few rows visible at a time.
        self.table.setMinimumHeight(560)
        self.table.setSizePolicy(
            QSizePolicy.Policy.Expanding,
            QSizePolicy.Policy.Expanding,
        )
        self.table.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self.table.horizontalHeader().setSectionResizeMode(
            QHeaderView.ResizeMode.Interactive
        )
        self.table.horizontalHeader().setDefaultSectionSize(155)
        self.table.clicked.connect(self._record_selected)
        body.addWidget(self.table, 1)
        paging = QHBoxLayout()
        self.page_label = QLabel("每页 100 条")
        paging.addWidget(self.page_label)
        paging.addStretch()
        self.prev = self._button("上一页", lambda: self._move(-1))
        self.next = self._button("下一页", lambda: self._move(1))
        paging.addWidget(self.prev)
        paging.addWidget(self.next)
        body.addLayout(paging)
        self.layout.addWidget(card)
        card, body = self._card()
        parameter_heading = QHBoxLayout()
        self.parameter_title = QLabel("参数 · 当前通道")
        self.parameter_title.setStyleSheet("font-weight:700;font-size:15px")
        parameter_heading.addWidget(self.parameter_title)
        parameter_heading.addStretch()
        body.addLayout(parameter_heading)
        self.parameter_grid = QGridLayout()
        self.parameter_grid.setHorizontalSpacing(12)
        self.parameter_grid.setVerticalSpacing(10)
        self.parameter_values = []
        for index in range(8):
            tile, col = self._card()
            tile.setMinimumHeight(78)
            name = QLabel("—")
            name.setStyleSheet("color:#7a90a6;font-size:12px")
            value = QLabel("—")
            value.setWordWrap(True)
            value.setStyleSheet("color:#146aae;font-size:19px;font-weight:700")
            col.addWidget(name)
            col.addWidget(value)
            self.parameter_grid.addWidget(tile, index // 4, index % 4)
            self.parameter_values.append((name, value, tile))
        body.addLayout(self.parameter_grid)
        # Per-channel summary metrics duplicate the table and chart data, so
        # keep their internal values available while omitting this panel.
        self.parameter_summary = card
        self.layout.addWidget(self.parameter_summary)
        self.parameter_summary.hide()
        # Keep the chart model available for analysis payload/cache handling;
        # the dedicated data pages now focus on the table and its filters.
        self.charts = WeighingCharts(self)
        self.charts.set_rendering_enabled(False)
        self.charts.hide()
        self.charts.range_selected.connect(self._chart_range)
        self.charts.channel_toggled.connect(self._toggle_channel)
        self.layout.addStretch()
        self._debounce = QTimer(self)
        self._debounce.setSingleShot(True)
        self._debounce.setInterval(180)
        self._debounce.timeout.connect(self._query)
        self.set_kind("weight")

    def _card(self):
        frame = QFrame()
        frame.setProperty("card", True)
        layout = QVBoxLayout(frame)
        layout.setContentsMargins(16, 14, 16, 14)
        layout.setSpacing(10)
        return frame, layout

    def set_kind(self, kind):
        if kind not in LABELS:
            return
        changed = kind != self.kind
        self.kind = kind
        self.title.setText(LABELS[kind] + "分析")
        self.weight_note.setVisible(kind == "weight")
        self.table_title.setText(LABELS[kind] + "分析数据")
        if changed:
            self._invalidate_view_query()
            self._page = 0
            cached = self._view_payload_cache.get(self._view_cache_key(kind))
            if self._cached_payload_matches_current(cached):
                self._view_ready(self._query_generation, cached, schedule_prefetch=False)
                if not self._building:
                    self.status.setText(
                        self.status.text() + " ｜ 已显示上次结果；点击开始分析可重新处理。"
                    )
            else:
                self.payload = None
                self._show_primary_columns()
                idle = self.result is None and not self._building and not self._analysis_enabled
                self.page_label.setText(
                    "点击“开始分析”后显示当前通道数据。"
                    if idle else f"正在载入 CH{self._selected_channel:02d} 的{LABELS[kind]}数据…"
                )
                self.parameter_title.setText(
                    "参数" if idle else f"参数 · CH{self._selected_channel:02d} · 正在载入"
                )
                self._set_parameter_values([])
                if not self._chart_matches_current():
                    if idle:
                        if self.is_live_mode():
                            self.charts.show_message(
                                "等待实时实验", "开始实验后自动生成各通道分析结果。"
                            )
                            self.status.setText(
                                "实时模式已选中；当前未运行实验，开始实验后将自动分析。"
                            )
                        else:
                            self.charts.show_message(
                                "等待开始分析", "选择实验后点击“开始分析”生成图表。"
                            )
                            self.status.setText("实验已选中，点击“开始分析”后处理数据。")
                    else:
                        self.charts.show_message(
                            f"正在载入{LABELS[kind]}图表", "显示当前分析类型的数据。"
                        )
                        self.status.setText(f"正在载入{LABELS[kind]}分析数据。")
        if self.result is None:
            self._show_primary_columns()
        self._page = 0
        if changed and self._building:
            if self._current_pair_ready():
                self._query()
            else:
                self._show_waiting_for_pair()
            return
        if not self._current_pair_ready():
            if self.result is None and not self._building:
                return
            self._show_waiting_for_pair()
            return
        self._query()

    def _current_pair_ready(self):
        if self.result is None:
            return False
        return (self.kind, self._selected_channel) in getattr(
            self.result, "ready_pairs", set()
        )

    def _view_cache_key(self, kind=None):
        source = self.analysis_source_path()
        if not source and self.result is not None:
            source = self.result.source
        return (str(source or ""), kind or self.kind)

    def _cached_payload_matches_current(self, payload):
        if not payload or self.result is None:
            return False
        channels, start, end = self._filters()
        source, _kind = self._view_cache_key()
        return (
            payload.get("kind") == self.kind
            and payload.get("source") == source
            and payload.get("result_id") == id(self.result)
            and payload.get("selected_channels") == channels
            and abs(float(payload.get("start", 0)) - start) <= 0.001
            and abs(float(payload.get("end", 0)) - end) <= 0.001
            and self._payload_covers_ready_channels(payload, self.kind, self.result)
        )

    @staticmethod
    def _payload_covers_ready_channels(payload, kind, result):
        """A partial preview must not be reused after more channels are ready."""
        ready_pairs = getattr(result, "ready_pairs", set())
        expected_series = {
            channel
            for channel in range(1, 9)
            if (kind, channel) in ready_pairs
        }

        def channel_keys(mapping):
            output = set()
            for key in (mapping or {}):
                try:
                    output.add(int(key))
                except (TypeError, ValueError):
                    continue
            return output

        if channel_keys(payload.get("series")) != expected_series:
            return False
        selected = payload.get("selected_channels") or []
        expected_dashboard = {
            int(selected[0])
        } if selected and (kind, int(selected[0])) in ready_pairs else set()
        return channel_keys(payload.get("dashboard")) == expected_dashboard

    def _payload_matches_context(self, payload, kind, channels, start, end, result):
        source, _ = self._view_cache_key(kind)
        return bool(
            payload
            and result is self.result
            and payload.get("kind") == kind
            and payload.get("source") == source
            and payload.get("result_id") == id(result)
            and payload.get("selected_channels") == list(channels)
            and abs(float(payload.get("start", 0)) - start) <= 0.001
            and abs(float(payload.get("end", 0)) - end) <= 0.001
            and self._payload_covers_ready_channels(payload, kind, result)
        )

    @staticmethod
    def _projection_key(result, payload):
        return (
            id(result),
            payload["kind"],
            payload["table"],
            tuple(payload["series"]),
            tuple(payload.get("dashboard", {})),
            payload["start"],
            payload["end"],
            payload["include_spill"],
        )

    def _cache_view_payload(self, payload):
        self._view_payload_cache[self._view_cache_key(payload["kind"])] = payload
        while len(self._view_payload_cache) > 12:
            self._view_payload_cache.pop(next(iter(self._view_payload_cache)))
        if self.result is not None:
            self._projection_cache[self._projection_key(self.result, payload)] = payload
            while len(self._projection_cache) > 6:
                self._projection_cache.pop(next(iter(self._projection_cache)))

    def _cancel_prefetch(self):
        self._prefetch_generation += 1
        worker = self._prefetch_worker
        if worker is not None and worker.isRunning():
            worker.requestInterruption()
        self._prefetch_worker = None
        self._prefetch_queue = []
        self._prefetch_context = None

    def _schedule_prefetch(self):
        if self.result is None or self._building or self._dirty_params:
            return
        channels, start, end = self._filters()
        if not channels or end <= start:
            return
        ready_pairs = getattr(self.result, "ready_pairs", set())
        context = (
            id(self.result),
            tuple(channels),
            start,
            end,
            tuple(sorted(ready_pairs)),
        )
        if context == self._prefetch_context:
            return
        self._cancel_prefetch()
        self._prefetch_context = context
        self._prefetch_queue = [
            kind
            for kind in KINDS
            if kind != self.kind
            and all((kind, channel) in ready_pairs for channel in channels)
            and not self._payload_matches_context(
                self._view_payload_cache.get(self._view_cache_key(kind)),
                kind,
                channels,
                start,
                end,
                self.result,
            )
        ]
        self._run_next_prefetch()

    def _run_next_prefetch(self):
        context = self._prefetch_context
        result = self.result
        if (
            context is None
            or result is None
            or self._building
            or self._dirty_params
            or not self._prefetch_queue
            or (self._prefetch_worker is not None and self._prefetch_worker.isRunning())
        ):
            return
        kind = self._prefetch_queue.pop(0)
        _, channels, start, end, _ready_signature = context
        channels = list(channels)
        ready_pairs = getattr(result, "ready_pairs", set())
        chart_channels = tuple(
            channel for channel in range(1, 9) if (kind, channel) in ready_pairs
        )
        dashboard_channels = tuple(
            channel for channel in channels if (kind, channel) in ready_pairs
        )
        if not chart_channels:
            QTimer.singleShot(0, self._run_next_prefetch)
            return
        table = "weights" if kind == "weight" else "events"
        include_spill = False
        projection_key = (
            id(result),
            kind,
            table,
            chart_channels,
            dashboard_channels,
            start,
            end,
            include_spill,
        )
        projection = self._projection_cache.get(projection_key)
        generation = self._prefetch_generation

        def work(cancel, _progress):
            return view_payload(
                result,
                kind,
                channels,
                start,
                end,
                table,
                0,
                cancel,
                include_spill,
                projection,
                summary_channels=chart_channels,
                chart_channels=chart_channels,
                dashboard_channels=dashboard_channels,
            )

        worker = AnalysisWorker(generation, work, self)
        self._prefetch_worker = worker
        self._track(worker)
        worker.ready.connect(
            lambda token, payload, ctx=context, view_kind=kind:
            self._prefetch_ready(token, ctx, view_kind, payload)
        )
        worker.failed.connect(
            lambda token, error, ctx=context:
            self._prefetch_failed(token, ctx, error)
        )
        worker.finished.connect(
            lambda ctx=context, token=generation:
            self._prefetch_finished(token, ctx)
        )
        worker.start()

    def _prefetch_ready(self, generation, context, kind, payload):
        if generation != self._prefetch_generation or context != self._prefetch_context:
            return
        _, channels, start, end, _ready_signature = context
        if not self._payload_matches_context(
            payload, kind, list(channels), start, end, self.result
        ):
            return
        self._cache_view_payload(payload)

    def _prefetch_failed(self, generation, context, _error):
        if generation != self._prefetch_generation or context != self._prefetch_context:
            return

    def _prefetch_finished(self, generation, context):
        if generation != self._prefetch_generation or context != self._prefetch_context:
            return
        self._prefetch_worker = None
        QTimer.singleShot(0, self._run_next_prefetch)

    def _chart_matches_current(self):
        payload = self.charts.payload
        if not payload or payload.get("kind") != self.kind:
            return False
        if payload.get("source") != self._view_cache_key()[0]:
            return False
        channels, start, end = self._filters()
        if (
            payload.get("selected_channels") != channels
            or abs(float(payload.get("start", 0)) - start) > 0.001
            or abs(float(payload.get("end", 0)) - end) > 0.001
        ):
            return False
        return self.result is None or (
            payload.get("result_id") == id(self.result)
            and self._payload_covers_ready_channels(payload, self.kind, self.result)
        )

    def _ready_channel_count(self, kind=None):
        if self.result is None:
            return 0
        kind = kind or self.kind
        pairs = getattr(self.result, "ready_pairs", set())
        return sum((kind, channel) in pairs for channel in range(1, 9))

    def _show_waiting_for_pair(self):
        self._invalidate_view_query()
        channel = self._selected_channel
        self._show_primary_columns()
        if self.result is None and not self._building:
            self.table_title.setText(f"{LABELS[self.kind]}分析数据")
            self.page_label.setText("选择实验文件并开始分析后，这里会显示当前通道的数据。")
            self.parameter_title.setText("参数")
            self._set_parameter_values([])
            if not self._chart_matches_current():
                self.charts.show_message("请选择实验文件", "选择文件后显示对应分析图表与明细。")
            return
        self.table_title.setText(f"{LABELS[self.kind]}分析数据 · 等待本通道")
        self.page_label.setText(f"CH{channel:02d} 的{LABELS[self.kind]}结果正在后台处理中。")
        self.parameter_title.setText(f"参数 · CH{channel:02d} · 等待结果")
        self._set_parameter_values([])
        if not self._chart_matches_current():
            cached = self._view_payload_cache.get(self._view_cache_key())
            if cached is not None:
                self.charts.render(cached)
            else:
                self.charts.show_message(
                    f"CH{channel:02d} 的{LABELS[self.kind]}图表正在准备",
                    "后台继续处理其他通道；本通道就绪后会自动显示。",
                )
        if self._raw_preview_payload and not self._current_pair_ready():
            self._render_raw_preview()
        else:
            self._show_primary_columns()
        if self._building:
            self._stage(f"后台处理中 · 当前等待 CH{channel:02d} {LABELS[self.kind]}…")

    def _channel_selected(self, *args):
        selected = next((ch for ch, button in self.channels.items() if button.isChecked()), None)
        if selected is None or selected == self._selected_channel:
            return
        self._selected_channel = selected
        self._page = 0
        self._invalidate_view_query()
        self.payload = None
        self.table_title.setText(f"{LABELS[self.kind]}分析数据 · CH{selected:02d}")
        self._show_primary_columns()
        self.page_label.setText(f"正在载入 CH{selected:02d} 的数据…")
        self.parameter_title.setText(f"参数 · CH{selected:02d} · 正在载入")
        self.status.setText(f"正在载入 CH{selected:02d} 的{LABELS[self.kind]}数据…")
        self._set_parameter_values([])
        self.export_button.setEnabled(False)
        self.prev.setEnabled(False)
        self.next.setEnabled(False)
        if self.result is None and not self._building:
            self.table_title.setText(f"{LABELS[self.kind]}分析数据")
            self.page_label.setText("选择实验文件并开始分析后，这里会显示当前通道的数据。")
            self.parameter_title.setText("参数")
            if not self._chart_matches_current():
                self.charts.show_message("请选择实验文件", "选择文件后显示对应分析图表与明细。")
            return
        if self._building:
            if self._current_pair_ready():
                self._query()
            else:
                self._show_waiting_for_pair()
        else:
            self._query()

    def _activity_tick(self):
        if self._busy_since is not None:
            elapsed = int(monotonic() - self._busy_since)
            self.status.setText(f"{self._stage_text}  ｜ 已用时 {elapsed} 秒，可取消或切换分析页")

    def _stage(self, text):
        self._stage_text = text
        self._activity_tick()

    def _stop_activity(self):
        self._activity_timer.stop()
        self._busy_since = None
        self.activity.hide()

    def _preview_ready(self, generation, payload, kind):
        if generation != self._generation or not self._building:
            return
        if payload.get("table") == "analysis_ready":
            result = payload["result"]
            self.result = result
            self._range_source = result.source
            bounds_changed_from_empty = (
                self._partial_range_bounds == (0.0, 0.0)
                and result.bounds != (0.0, 0.0)
                and not self._range_user_changed
            )
            if not self._partial_range_initialized or bounds_changed_from_empty:
                if self._pending_range:
                    bounds = self._pending_range
                else:
                    bounds = (result.bounds[0], result.bounds[1] + 0.001)
                for control, value in zip((self.start, self.end), bounds):
                    control.blockSignals(True)
                    control.setDateTime(
                        QDateTime.fromMSecsSinceEpoch(round(value * 1000))
                    )
                    control.blockSignals(False)
                self._partial_range_initialized = True
                self._partial_range_bounds = tuple(result.bounds)
            ready_channel = payload.get("channel")
            # The worker publishes one readiness event for every channel. Only
            # refresh the view when the selected channel became ready; otherwise
            # eight identical all-channel queries race and cancel one another.
            if self._current_pair_ready():
                if ready_channel is None or ready_channel == self._selected_channel:
                    self._stage(
                        f"CH{self._selected_channel:02d} 的{LABELS[self.kind]}结果已就绪 · 后台继续处理其余通道…"
                    )
                    self._query()
                else:
                    # Keep the selected channel's plot visible while unrelated
                    # channels finish. _built() refreshes the complete summary.
                    self._stage(
                        f"CH{self._selected_channel:02d} 已就绪 · 本页 {self._ready_channel_count()}/8 个通道已就绪，后台继续处理…"
                    )
            else:
                self._show_waiting_for_pair()
            return
        self._raw_preview_payload = payload
        if not self._current_pair_ready():
            self._render_raw_preview()

    def _primary_columns(self):
        if self.kind == "weight":
            return [
                "ch", "t", "confirmed", "delay", "start", "end", "w", "w0",
                "weight", "sd", "status",
            ]
        return [
            "ch", "event_no", "t1", "t2", "confirmed", "duration", "delay",
            "x", "y", "amount", "cumulative", "period", "status",
        ]

    def _primary_table(self):
        return "weights" if self.kind == "weight" else "events"

    def _show_primary_columns(self):
        columns = self._primary_columns()
        self.model.set_rows([], columns)
        for i, key in enumerate(columns):
            self.table.setColumnWidth(i, content_width(self.table, key, []))

    def _render_raw_preview(self):
        payload = self._raw_preview_payload or {}
        rows = [
            row
            for row in payload.get("rows", [])
            if row.get("ch") == self._selected_channel
        ]
        available = list(rows[0]) if rows else []
        columns = module_packet_columns(self.kind, available)
        if rows and columns:
            self.model.set_rows(rows, columns)
            for index, key in enumerate(columns):
                self.table.setColumnWidth(index, content_width(self.table, key, rows))
            self.table_title.setText(f"{LABELS[self.kind]}分析数据 · 文件数据预览")
            self.page_label.setText(
                f"CH{self._selected_channel:02d} 已读到 {len(rows)} 条原始记录（最多预览前 100 条）；长序列可左右滑动查看。"
            )
            return
        self._show_primary_columns()
        self.table_title.setText(f"{LABELS[self.kind]}分析数据 · 等待文件数据")
        self.page_label.setText(f"正在读取 CH{self._selected_channel:02d} 的文件数据。")

    def _add_source(self, path, *, select=True):
        path = str(Path(path).resolve())
        index = self.source.findData(path)
        if index < 0:
            source = Path(path)
            self.source.addItem(source.name, path)
            index = self.source.count() - 1
            self.source.setItemData(index, path, Qt.ItemDataRole.ToolTipRole)
        if select:
            self.source.setCurrentIndex(index)

    def is_live_mode(self):
        return self.source.currentData() == self.LIVE_SOURCE_KEY

    def _live_context(self):
        if not callable(self.context_provider):
            return "", None
        try:
            context = self.context_provider() or {}
            status = str(context.get("experiment_status") or "").strip().lower()
            if status not in self.LIVE_EXPERIMENT_STATES:
                return status, None
            source = context.get("experiment_db_path")
            if not source:
                return status, None
            source_path = str(Path(source).resolve())
            if Path(source_path).suffix.lower() not in {".db", ".sqlite", ".sqlite3"}:
                return status, None
            return status, source_path if os.path.isfile(source_path) else None
        except (OSError, TypeError, ValueError, AttributeError):
            return "", None

    def analysis_source_path(self):
        if self.is_live_mode():
            _status, source = self._live_context()
            return source
        selected = self.source.currentData()
        if selected and Path(str(selected)).suffix.lower() in {".xlsx", ".db", ".sqlite", ".sqlite3"}:
            return str(selected)
        return None

    def select_live_source(self):
        index = self.source.findData(self.LIVE_SOURCE_KEY)
        if index < 0:
            self.source.insertItem(0, "实时数据（自动分析）", self.LIVE_SOURCE_KEY)
            index = 0
        if self.source.currentIndex() != index:
            self.source.setCurrentIndex(index)
        else:
            self._source_changed()
        return True

    def select_experiment_source(self, path):
        """Select a shared experiment; analysis starts only on explicit request."""
        if not path:
            return False
        try:
            source_path = Path(path).resolve()
        except (OSError, TypeError, ValueError):
            return False
        if source_path.suffix.lower() not in {".xlsx", ".db", ".sqlite", ".sqlite3"}:
            return False
        if not source_path.is_file():
            return False

        source = str(source_path)
        self._add_source(source)
        return True

    def _update_analysis_button(self):
        live_mode = self.is_live_mode()
        if live_mode:
            self.analyze.setText("开始分析")
            self.analyze.setEnabled(False)
            target_name = "liveAnalysisDisabled"
        else:
            selected = self.source.currentData()
            self.analyze.setText("分析中…" if self._building else "开始分析")
            self.analyze.setEnabled(bool(
                selected
                and not self._analysis_busy
                and not self._building
                and not self._analysis_sources_locked
            ))
            target_name = "primary"
        if self.analyze.objectName() != target_name:
            self.analyze.setObjectName(target_name)
            self.analyze.style().unpolish(self.analyze)
            self.analyze.style().polish(self.analyze)
            self.analyze.update()

    def set_analysis_busy(self, busy):
        self._analysis_busy = bool(busy)
        self.loading_status.setVisible(bool(busy))
        self._update_analysis_button()

    def set_analysis_sources_locked(self, locked):
        self._analysis_sources_locked = bool(locked)
        self.source.setEnabled(not self._analysis_sources_locked)
        self.open_file_button.setEnabled(not self._analysis_sources_locked)
        self._update_analysis_button()

    def start_analysis(self):
        """Start a selected historical source or a live source requested by the coordinator."""
        if self._building:
            return False
        live_mode = self.is_live_mode()
        path = self.analysis_source_path()
        if not path:
            if live_mode:
                self.status.setText("实时模式已选中；当前未运行实验，开始实验后将自动分析。")
                return False
            self.status.setText("请先选择或打开实验文件，再开始分析。")
            return False
        self._analysis_enabled = True
        self._explicit_analysis_pending = True
        if live_mode:
            self._live_source_path = path
            self._live_context_active = True
            self._live_analysis_attempted_for = path
            self.status.setText("已检测到当前实验，正在自动分析称重、饮食和饮水数据…")
        if callable(self.context_provider) and not self._live_refresh_timer.isActive():
            self._live_refresh_timer.start()
        self._build(source_path=path)
        if not self._building:
            self._explicit_analysis_pending = False
            return False
        return True

    def _source_changed(self, *args):
        selected_source = str(self.source.currentData() or "")
        if self._building:
            if selected_source == str(self._building_source or ""):
                return
            self._cancel()
        if selected_source == str(self._selected_source_path or ""):
            return
        self._selected_source_path = selected_source or None
        self._analysis_enabled = False
        self._explicit_analysis_pending = False
        self._live_refresh_timer.stop()
        self._live_source_path = None
        self._live_context_active = False
        self._live_analysis_attempted_for = None
        self._last_analyzed_revision = None
        self._last_analysis_data_revision = None
        self._last_live_analysis_at = 0.0
        self._update_analysis_button()
        if self.result is not None and selected_source == self.result.source:
            return
        self._projection_cache.clear()
        self._view_payload_cache.clear()
        if self.result is not None:
            self._cancel()
            self.result = None
            self.payload = None
            self._show_primary_columns()
            self.export_button.setEnabled(False)
            self._set_parameter_values([])
        if selected_source == self.LIVE_SOURCE_KEY:
            self.status.setText("实时模式已选中；当前未运行实验，开始实验后将自动分析。")
            self.page_label.setText("开始实验后自动分析称重、饮食和饮水数据。")
            self.charts.show_message("等待实时实验", "启动实验后自动生成各通道分析结果。")
            self._update_analysis_button()
            if self._visible_refresh:
                self._live_mode_watch_timer.start()
                QTimer.singleShot(0, self._poll_live_experiment)
            return
        self._live_mode_watch_timer.stop()
        self._update_analysis_button()
        if selected_source:
            self.charts.show_message(
                "实验文件已选择", "点击“开始分析”后生成称重、饮食和饮水图表。"
            )
            self.status.setText("实验文件已选中，点击“开始分析”后处理数据。")
            self.page_label.setText("点击“开始分析”后显示当前通道数据。")
        else:
            self.charts.show_message("请选择实验文件", "选择文件后显示对应分析图表与明细。")
            self.status.setText("请选择实验文件，再点击“开始分析”。")

    def _open(self):
        path, _ = QFileDialog.getOpenFileName(
            self, "选择实验原始数据或处理结果", "", "实验数据 (*.xlsx *.db *.sqlite *.sqlite3)"
        )
        if path:
            self._add_source(path)
            self.status.setText("实验文件已选中，点击“开始分析”后处理数据。")
            self.page_label.setText("点击“开始分析”后显示当前通道数据。")

    def _track(self, worker):
        self._workers.add(worker)
        worker.finished.connect(lambda w=worker: self._retire(w))

    def _retire(self, worker):
        self._workers.discard(worker)
        worker.deleteLater()

    def _config(self):
        return replace(
            AnalysisConfig(),
            **{k: w.value() for k, w in self.parameter_controls.items()},
            timing=self.timing.currentData(),
        )

    def _build(
        self,
        *,
        source_path=None,
        load_details=False,
        preserve_range=False,
        preserve_existing=False,
    ):
        path = source_path or self.analysis_source_path()
        if not path:
            return
        try:
            config = self._config()
            config.validate()
        except ValueError as error:
            QMessageBox.warning(self, "参数检查", str(error))
            return
        self._pending_range = (
            self._filters()[1:]
            if preserve_range and self.result and self._range_source == str(path)
            else None
        )
        self._range_user_changed = False
        if (
            self._pending_range
            and abs(self._pending_range[0] - self.result.bounds[0]) < 0.002
            and abs(self._pending_range[1] - self.result.bounds[1] - 0.001) < 0.002
        ):
            self._pending_range = (
                None  # Keep "full experiment" full after lazy loading.
            )
        self._cancel()
        self._generation += 1
        generation = self._generation
        try:
            self._building_revision = source_revision(path)
        except (OSError, TypeError, ValueError):
            self._building_revision = None
        try:
            self._building_data_revision = analysis_data_revision(path)
        except (OSError, sqlite3.Error, TypeError, ValueError):
            self._building_data_revision = None
        use_existing = True
        kind = self.kind
        channels = tuple(range(1, 9))
        self._build_params = (config, use_existing)
        self._building = True
        if not preserve_existing:
            self.result = None
            self.payload = None
            self._raw_preview_payload = None
        self._partial_range_initialized = False
        self._partial_range_bounds = None
        if not preserve_existing:
            self._show_primary_columns()
            self._projection_cache.clear()
            self._set_parameter_values([])
            self.parameter_title.setText(
                f"参数 · CH{self._selected_channel:02d} · 正在分析"
            )
            if not self._chart_matches_current():
                self.charts.show_message("正在读取实验文件", "")
        self._update_analysis_button()
        self.export_button.setEnabled(False)
        self.prev.setEnabled(False)
        self.next.setEnabled(False)
        self._busy_since = monotonic()
        self._building_source = str(path)
        self.activity.show()
        self._activity_timer.start()
        self.table_title.setText(f"{LABELS[self.kind]}分析数据")
        self.page_label.setText(
            "实时数据有更新，正在后台刷新称重、饮食和饮水结果；当前结果继续显示。"
            if preserve_existing
            else "正在读取实验文件；已有结果或已完成通道会先显示在此表。"
        )
        self._stage("正在读取 8 个通道并同时准备称重、饮食、饮水分析…")
        worker = AnalysisWorker(
            generation,
            lambda cancel, progress: build_analysis(
                path,
                config,
                use_existing,
                cancel,
                progress,
                kinds=KINDS,
                channels=channels,
                load_details=load_details,
                cache_dir=self.cache_directory,
                preview=lambda payload: worker.preview.emit(generation, payload, kind),
            ),
            self,
        )
        self._build_worker = worker
        self._track(worker)
        worker.progress.connect(
            lambda text, g=generation: self._stage(text)
            if g == self._generation
            else None
        )
        worker.preview.connect(self._preview_ready)
        worker.ready.connect(self._built)
        worker.failed.connect(self._failed)
        worker.finished.connect(lambda g=generation: self._build_finished(g))
        worker.start()

    def _build_finished(self, generation):
        if generation == self._generation:
            self._building = False
            self._building_source = None
            self._update_analysis_button()
            if self.result is None:
                self._stop_activity()
            if self._explicit_analysis_pending:
                self._explicit_analysis_pending = False
                success = self.result is not None
                self.analysis_completed.emit(
                    success,
                    "称重、饮食、饮水分析已完成。" if success else "分析未完成，请查看页面提示。",
                )

    def _built(self, generation, result):
        if generation != self._generation:
            return
        self.result = result
        self._building = False
        self._building_source = None
        self._last_analyzed_revision = self._building_revision
        self._building_revision = None
        self._last_analysis_data_revision = self._building_data_revision
        self._building_data_revision = None
        self._last_live_analysis_at = monotonic()
        self._adjust_live_refresh_interval(result.count)
        if not set(KINDS) <= result.ready_kinds or not set(range(1, 9)) <= result.ready_channels:
            # A completed job should contain every analysis type and channel.
            # Rebuild only if an older or incomplete cache was encountered.
            self._build(preserve_range=True)
            return
        self._dirty_params = self._build_params != (
            self._config(),
            True,
        )
        self._building = True
        if self._pending_range:
            for control, value in zip((self.start, self.end), self._pending_range):
                control.blockSignals(True)
                control.setDateTime(QDateTime.fromMSecsSinceEpoch(round(value * 1000)))
                control.blockSignals(False)
        elif not self._range_user_changed:
            self._full_range()
        self._building = False
        self._range_source = result.source
        self._remember(result.source)
        self._stage("结果已就绪，正在更新表格…")
        self._query()

    def _remember(self, path):
        existing = [self.source.itemData(i) for i in range(self.source.count())]
        self.settings.setValue(
            "recent_sources",
            ([path] + [x for x in existing if x != path and x != self.LIVE_SOURCE_KEY])[:12],
        )

    def _cancel(self):
        self._generation += 1
        self._query_generation += 1
        self._cancel_prefetch()
        for worker in self._workers:
            worker.requestInterruption()
        self._building = False
        self._building_source = None
        self._update_analysis_button()
        self._stop_activity()

    def _cancel_clicked(self):
        self._cancel()
        if self._explicit_analysis_pending:
            self._explicit_analysis_pending = False
            self.analysis_completed.emit(False, "称重、饮食、饮水分析已取消。")
        if self.payload is None and not self._chart_matches_current():
            self.charts.show_message("分析已取消", "点击开始分析后重新生成本页图表。")
        self.status.setText("已请求取消后台任务。原始数据保持不变；可重新选择实验或开始分析。")

    def _failed(self, generation, error):
        if generation in {self._generation, self._query_generation, 0}:
            self._stop_activity()
            if self.payload is None and not self._chart_matches_current():
                self.charts.show_message("图表尚未生成", "本次分析未完成，请查看上方提示。")
            self.status.setText("未完成：" + error)
            self._update_analysis_button()

    def _parameters_changed(self, *args):
        if self.result:
            self._dirty_params = True
            self._cancel_prefetch()
            self.status.setText(
                "算法参数已改变。点击开始分析后，文件中已有的结果仍优先使用；缺少的结果类型按新参数计算。"
            )

    def _changed(self, *args):
        self._page = 0
        if hasattr(self, "_debounce"):
            self._invalidate_view_query()
            self._debounce.start()

    def _invalidate_view_query(self):
        """Prevent an old kind/channel query from repainting the current page."""
        self._query_generation += 1
        self._cancel_prefetch()
        if self._debounce.isActive():
            self._debounce.stop()
        worker = self._query_worker
        if worker is not None and worker in self._workers:
            worker.requestInterruption()
        self._query_worker = None

    def _range_changed(self, *args):
        if self._building:
            self._range_user_changed = True
        self._changed()

    def _full_range(self):
        if not self.result:
            return
        for control, t in (
            (self.start, self.result.bounds[0]),
            (self.end, self.result.bounds[1] + 0.001),
        ):
            control.blockSignals(True)
            control.setDateTime(QDateTime.fromMSecsSinceEpoch(round(t * 1000)))
            control.blockSignals(False)
        self._page = 0
        if not self._building:
            self._query()

    def _filters(self):
        return (
            [ch for ch, b in self.channels.items() if b.isChecked()],
            self.start.dateTime().toMSecsSinceEpoch() / 1000,
            self.end.dateTime().toMSecsSinceEpoch() / 1000,
        )

    def _query(self):
        if self.result is None:
            return
        channels, start, end = self._filters()
        ready_pairs = getattr(self.result, "ready_pairs", set())
        if not channels or not all((self.kind, ch) in ready_pairs for ch in channels):
            self._show_waiting_for_pair()
            return
        if end <= start:
            self._invalidate_view_query()
            self.payload = None
            self._show_primary_columns()
            self.export_button.setEnabled(False)
            self._set_parameter_values([])
            if not self._chart_matches_current():
                self.charts.show_message("没有可绘制的数据范围", "请选择至少一个通道，并设置有效时间范围。")
            self.status.setText("请选择至少一个通道，并设置有效时间范围。")
            return
        if self._query_worker is not None and self._query_worker in self._workers:
            self._query_worker.requestInterruption()
        self._query_generation += 1
        generation = self._query_generation
        result = self.result
        kind = self.kind
        table = self._primary_table()
        page = self._page
        include_spill = False
        chart_channels = tuple(
            ch for ch in range(1, 9) if (kind, ch) in ready_pairs
        )
        dashboard_channels = tuple(
            ch for ch in channels if (self.kind, ch) in ready_pairs
        )
        key = (
            id(result), kind, table, chart_channels, dashboard_channels,
            start, end, include_spill,
        )
        projection = self._projection_cache.get(key)
        worker = AnalysisWorker(
            generation,
            lambda cancel, progress: view_payload(
                result,
                kind,
                channels,
                start,
                end,
                table,
                page,
                cancel,
                include_spill,
                projection,
                summary_channels=chart_channels,
                chart_channels=chart_channels,
                dashboard_channels=dashboard_channels,
            ),
            self,
        )
        self._query_worker = worker
        self._track(worker)
        worker.ready.connect(self._view_ready)
        worker.failed.connect(self._failed)
        worker.start()

    def _view_ready(self, generation, payload, schedule_prefetch=True):
        if generation != self._query_generation:
            return
        if payload.get("kind") != self.kind or payload.get("selected_channels") != [
            self._selected_channel
        ]:
            return
        elapsed = (
            monotonic() - self._busy_since if self._busy_since is not None else None
        )
        if not self._building:
            self._stop_activity()
        channel = payload.get("selected_channels", [self._selected_channel])[0]
        self.table_title.setText(f"{LABELS[payload['kind']]}分析数据 · CH{channel:02d}")
        self.export_button.setEnabled(True)
        self.payload = payload
        self._cache_view_payload(payload)
        orders = {
            "events": [
                "ch",
                "event_no",
                "t1",
                "t2",
                "confirmed",
                "duration",
                "delay",
                "x",
                "y",
                "amount",
                "cumulative",
                "period",
                "status",
                "id",
                "kind",
            ],
            "weights": [
                "ch",
                "t",
                "confirmed",
                "delay",
                "start",
                "end",
                "w",
                "w0",
                "weight",
                "sd",
                "status",
                "id",
            ],
            "samples": [
                "ch",
                "seq",
                "idx",
                "t",
                "raw",
                "filtered",
                "acquired",
                "w0",
                "net",
                "status",
                "time_source",
                "packet",
                "id",
            ],
            "packets": [
                "ch",
                "seq",
                "t",
                "start",
                "end",
                "food",
                "water",
                "body",
                "legacy_body",
                "raw_source",
                "id",
            ],
            "hourly": ["ch", "hour", "period", "value", "count", "id"],
        }
        available = (
            list(payload["rows"][0])
            if payload["rows"]
            else self._primary_columns()
        )
        available = [key for key in available if key in self._primary_columns()]
        order = [k for k in orders[payload["table"]] if k in available] + [
            k for k in available if k not in orders[payload["table"]]
        ]
        hourly_title = {
            "food": "每小时进食量(g)",
            "water": "每小时饮水量(g)",
            "weight": "每小时净体重均值(g)",
        }.get(payload["kind"])
        self.model.set_rows(
            payload["rows"],
            order,
            {"value": hourly_title} if payload["table"] == "hourly" else None,
        )
        self._more = payload["more"]
        for i, key in enumerate(order):
            self.table.setColumnWidth(i, content_width(self.table, key, payload["rows"]))
        if self.result:
            self.status.setText(
                f"{Path(self.result.source).name} ｜ {self.result.mode} ｜ "
                + (
                    "体重统计仅含通过检查的净体重"
                    if payload["kind"] == "weight"
                    else "饮食饮水统计仅纳入有效事件"
                )
            )
            if self._dirty_params:
                self.status.setText(self.status.text() + " ｜ 参数已改变，待重新分析")
            if self._building:
                self.status.setText(
                    self.status.text()
                    + f" ｜ 本页 {self._ready_channel_count(payload['kind'])}/8 个通道已就绪，后台继续处理其他结果"
                )
        self.prev.setEnabled(self._page > 0)
        self.next.setEnabled(self._more)
        self.page_label.setText(
            f"第 {self._page+1} 页 · 每页最多 100 条 · 当前仅显示 CH{self._selected_channel:02d}"
        )
        self._update_parameter_display(payload)
        self.charts.render(payload)
        if schedule_prefetch:
            self._schedule_prefetch()
        if elapsed is not None and not self._building:
            self.status.setText(
                self.status.text()
                + f" ｜ {'复用缓存' if self.result.cache_hit else '本次分析'} {elapsed:.1f} 秒"
            )

    def _set_parameter_values(self, values):
        for index, (name, value, tile) in enumerate(self.parameter_values):
            if index < len(values):
                label, text = values[index]
                name.setText(label)
                value.setText(text)
                tile.show()
            else:
                name.setText("—")
                value.setText("—")
                tile.hide()

    def _update_parameter_display(self, payload):
        channel = self._selected_channel
        stats = next(
            (item for item in payload.get("selected_statistics", []) if item["ch"] == channel),
            None,
        )
        self.parameter_title.setText(f"参数 · CH{channel:02d} · 当前时间范围")
        if stats is None:
            self._set_parameter_values([])
            return

        def amount(value, digits=3):
            return "—" if value is None else f"{value:.{digits}f} g"

        def number(value, digits=2, suffix=""):
            return "—" if value is None else f"{value:.{digits}f}{suffix}"

        def source_number(terms):
            summary = stats.get("source_summary", {})
            raw = next(
                (value for key, value in summary.items() if any(term in str(key) for term in terms)),
                None,
            )
            try:
                return float(str(raw).replace(",", ""))
            except (TypeError, ValueError):
                return None

        if payload["kind"] == "weight":
            coverage = stats["coverage"]
            if coverage is None:
                coverage = source_number(("覆盖时长", "覆盖时长(h)"))
            mean_sd = (
                f"{amount(stats['mean'])} ± {amount(stats['sd'])}"
                if stats["mean"] is not None
                else "—"
            )
            values = [
                ("有效体重次数", str(stats["count"])),
                ("净体重均值 ± 标准差", mean_sd),
                ("净体重中位数", amount(stats["median"])),
                ("动态空盘基准 w₀ 均值", amount(stats["baseline_mean"])),
                ("中位确认延迟", number(stats["median_delay"], 2, " s")),
                ("有效覆盖时长", number(coverage, 2, " h")),
                ("最新净体重", amount(stats["last"])),
                ("待复核记录", str(stats["review"])),
            ]
        else:
            label = "进食" if payload["kind"] == "food" else "饮水"
            total = stats["total"]
            night = stats["night"]
            day = stats["day"]
            coverage = stats["coverage"]
            if coverage is None:
                coverage = source_number(("覆盖时长",))
            frequency = stats["frequency"]
            if frequency is None and coverage:
                frequency = stats["count"] / coverage
            values = [
                (f"累计有效{label}量", amount(total)),
                (f"{label}事件次数", str(stats["count"])),
                (f"累计{label}时间", number(stats["duration"] / 60, 2, " min")),
                (f"夜间{label}量", amount(night)),
                (f"白天{label}量", amount(day)),
                (
                    f"夜间{label}占比",
                    number(100 * night / total if night is not None and total else None, 1, "%"),
                ),
                (f"平均单次{label}量", amount(stats["single"])),
                (f"{label}频率", number(frequency, 2, " 次/h")),
            ]
        self._set_parameter_values(values)

    def _move(self, amount):
        self._page = max(0, self._page + amount)
        self._query()

    def _record_selected(self, index):
        if index.isValid():
            row = self.model.rows[index.row()]
            self.scroll.ensureWidgetVisible(self.table)

    def _chart_range(self, start, end):
        self.start.setDateTime(QDateTime.fromMSecsSinceEpoch(round(start * 1000)))
        self.end.setDateTime(QDateTime.fromMSecsSinceEpoch(round(end * 1000)))
        self.scroll.ensureWidgetVisible(self.table)

    def _toggle_channel(self, ch):
        button = self.channels.get(ch)
        if button is not None and not button.isChecked():
            button.setChecked(True)
            self._selected_channel = ch
            self._changed()

    def _export(self):
        if self.result is None:
            return
        path, selected = QFileDialog.getSaveFileName(
            self, "导出当前分析数据", LABELS[self.kind] + "分析结果", "CSV (*.csv);;Excel (*.xlsx)"
        )
        if not path:
            return
        suffix = ".xlsx" if "xlsx" in selected else ".csv"
        if not path.lower().endswith(suffix):
            path += suffix
        channels, start, end = self._filters()
        result = self.result
        table = self._primary_table()
        kind = self.kind
        include_spill = False

        def export(cancel, progress):
            result.export(
                path, table, kind, channels, start, end, cancel, titles=TITLES
            )
            sidecar = Path(path).with_suffix(Path(path).suffix + ".json")
            meta = json.loads(sidecar.read_text(encoding="utf-8"))
            meta["chart_intake_policy"] = "仅有效事件"
            meta["export_policy"] = "明细保留所有质量状态；统计和图形按chart_intake_policy纳入"
            sidecar.write_text(
                json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8"
            )
            return path

        worker = AnalysisWorker(0, export, self)
        self._track(worker)
        worker.ready.connect(lambda gen, p: self.status.setText("已导出当前分析数据及来源参数说明：" + p))
        worker.failed.connect(self._failed)
        worker.start()

    def start_refresh(self):
        self._visible_refresh = True
        if self.is_live_mode():
            self._live_mode_watch_timer.start()
            QTimer.singleShot(0, self._poll_live_experiment)

    def stop_refresh(self):
        self._visible_refresh = False
        self._live_mode_watch_timer.stop()
        self._debounce.stop()
        if self._query_worker in self._workers:
            self._query_worker.requestInterruption()
            self._query_generation += 1

    def _poll_live_experiment(self):
        if not self.is_live_mode():
            self._live_mode_watch_timer.stop()
            return
        status, source = self._live_context()
        if status not in self.LIVE_EXPERIMENT_STATES:
            self._live_context_active = False
            self._live_refresh_timer.stop()
            if self.result is None and not self._building:
                self.status.setText(
                    "实时模式已选中；当前未运行实验，开始实验后将自动分析。"
                )
                self.page_label.setText("开始实验后自动分析称重、饮食和饮水数据。")
            elif self.result is not None:
                self.status.setText("当前无运行实验；保留最近一次实时分析结果。")
            self._update_analysis_button()
            return
        if source is None:
            self._live_context_active = True
            self.status.setText("实验正在启动，等待当前实验数据库就绪…")
            return

        was_active = self._live_context_active
        source_changed = os.path.normcase(source) != os.path.normcase(
            self._live_source_path or ""
        )
        self._live_context_active = True
        self._live_source_path = source
        if source_changed:
            self._last_analyzed_revision = None
            self._last_analysis_data_revision = None
            self._live_analysis_attempted_for = None
        needs_initial_analysis = (
            was_active is False
            or source_changed
            or self._live_analysis_attempted_for != source
        )
        if not needs_initial_analysis:
            return
        if self._analysis_sources_locked or self._analysis_busy:
            self.status.setText("实时实验已就绪，等待当前分析任务结束后自动开始…")
            return
        if self._building:
            return
        self.status.setText("检测到运行中的实验，正在自动开始分析…")
        self.analysis_requested.emit()

    def _refresh_live_analysis(self):
        if not self._analysis_enabled or self._building or self.result is None or self._dirty_params:
            return
        if not callable(self.context_provider):
            return
        try:
            context = self.context_provider() or {}
            status = str(context.get("experiment_status") or "").strip().lower()
            if status not in self.LIVE_EXPERIMENT_STATES:
                return
            live_path = context.get("experiment_db_path")
            selected_path = self.analysis_source_path()
            if not live_path or not selected_path:
                return
            live_path = os.path.normcase(str(Path(live_path).resolve()))
            selected_path = os.path.normcase(str(Path(selected_path).resolve()))
            if live_path != selected_path or Path(selected_path).suffix.lower() == ".xlsx":
                return
            revision = source_revision(selected_path)
            data_revision = analysis_data_revision(selected_path)
        except (OSError, sqlite3.Error, TypeError, ValueError, AttributeError):
            return

        relevant_data_changed = data_revision != self._last_analysis_data_revision
        source_changed = revision != self._last_analyzed_revision
        old_row_safety_refresh = (
            source_changed
            and monotonic() - self._last_live_analysis_at >= 300
        )
        if not relevant_data_changed and not old_row_safety_refresh:
            return
        self.status.setText("实时实验数据已更新，正在后台刷新称重、饮食和饮水分析…")
        self._build(
            source_path=selected_path,
            preserve_range=True,
            preserve_existing=True,
        )

    def _adjust_live_refresh_interval(self, record_count):
        # Full rebuilds are deliberately less frequent as the experiment grows.
        # New rows are detected by the lightweight Epoch signature on each tick.
        interval = (
            300_000 if record_count >= 200_000
            else 120_000 if record_count >= 50_000
            else 60_000
        )
        if self._live_refresh_timer.interval() != interval:
            self._live_refresh_timer.setInterval(interval)

    def shutdown_background_tasks(self, timeout_ms=5000):
        self._cancel()
        self._debounce.stop()
        self._live_refresh_timer.stop()
        self._live_mode_watch_timer.stop()
        return all([worker.wait(timeout_ms) for worker in tuple(self._workers)])
