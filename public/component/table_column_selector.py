"""A searchable column-visibility popup for the local experiment table."""

from __future__ import annotations

import json

from PyQt6.QtCore import QEvent, QPoint, QRectF, QSettings, QSize, Qt
from PyQt6.QtGui import QColor, QPainter, QPainterPath, QPen
from PyQt6.QtWidgets import (
    QAbstractItemView,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QPushButton,
    QStyle,
    QStyledItemDelegate,
    QTableWidget,
    QVBoxLayout,
)


class _ColumnCheckDelegate(QStyledItemDelegate):
    """Draw a visible check mark even when the application theme replaces indicators."""

    def paint(self, painter, option, index):
        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        if option.state & QStyle.StateFlag.State_MouseOver:
            painter.fillRect(option.rect, QColor("#eef7ff"))
        checked = index.data(Qt.ItemDataRole.CheckStateRole) == Qt.CheckState.Checked.value
        size = max(18, option.fontMetrics.height())
        box = QRectF(option.rect.left() + 5, option.rect.center().y() - size / 2, size, size)
        painter.setPen(QPen(QColor("#2389da" if checked else "#879bb0"), 1.2))
        painter.setBrush(QColor("#2389da" if checked else "#ffffff"))
        painter.drawRoundedRect(box, 4, 4)
        if checked:
            tick = QPainterPath()
            tick.moveTo(box.left() + size * 0.22, box.top() + size * 0.51)
            tick.lineTo(box.left() + size * 0.43, box.top() + size * 0.72)
            tick.lineTo(box.left() + size * 0.79, box.top() + size * 0.28)
            painter.setPen(QPen(QColor("#ffffff"), 2, Qt.PenStyle.SolidLine,
                                Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin))
            painter.drawPath(tick)
        text_rect = option.rect.adjusted(size + 14, 0, -6, 0)
        painter.setPen(QColor("#17395c"))
        painter.setFont(option.font)
        text = option.fontMetrics.elidedText(str(index.data() or ""), Qt.TextElideMode.ElideRight, text_rect.width())
        painter.drawText(text_rect, Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft, text)
        painter.restore()

    def sizeHint(self, option, index):
        return QSize(0, max(32, option.fontMetrics.height() + 14))

    def editorEvent(self, event, model, option, index):
        if not index.flags() & Qt.ItemFlag.ItemIsEnabled:
            return False
        mouse_toggle = (
            event.type() == QEvent.Type.MouseButtonRelease
            and event.button() == Qt.MouseButton.LeftButton
            and option.rect.contains(event.position().toPoint())
        )
        key_toggle = (
            event.type() == QEvent.Type.KeyPress
            and event.key() in (Qt.Key.Key_Space, Qt.Key.Key_Select)
        )
        if mouse_toggle or key_toggle:
            checked = index.data(Qt.ItemDataRole.CheckStateRole) == Qt.CheckState.Checked.value
            state = Qt.CheckState.Unchecked if checked else Qt.CheckState.Checked
            return model.setData(index, state.value, Qt.ItemDataRole.CheckStateRole)
        return False


class TableColumnSelector(QPushButton):
    """Hide table sections while keeping all cells available for export."""

    SETTINGS_KEY = "local_data/hidden_columns"

    def __init__(self, table: QTableWidget, parent=None, *, settings: QSettings | None = None):
        super().__init__("显示列", parent)
        self.table = table
        self.settings = settings if settings is not None else QSettings("DashenTech", "AnimalMonitor")
        self._hidden_keys = self._load_hidden_keys()
        self._column_keys: list[tuple[str, int]] = []
        self.setToolTip("勾选需要显示的列；自动记住选择")
        self.setAccessibleName("选择表格显示列")

        self.popup = QFrame(self, Qt.WindowType.Popup)
        self.popup.setObjectName("columnVisibilityPopup")
        self.popup.setStyleSheet("""
            QFrame#columnVisibilityPopup { background:#fff; border:1px solid #cfe1f1; border-radius:8px; }
            QLabel { color:#17395c; }
            QLabel#columnVisibilityNote { color:#7191b2; font-size:11px; }
            QLineEdit { background:#fff; color:#17395c; border:1px solid #cfe1f1; border-radius:5px; padding:6px; }
            QListWidget { background:#fff; color:#17395c; border:0; outline:0; }
            QListWidget::item { min-height:28px; padding:2px 4px; }
            QListWidget::item:hover { background:#eef7ff; }
            QPushButton { background:#fff; color:#1767ad; border:1px solid #b9d7f1; border-radius:5px; padding:4px 8px; min-height:24px; }
            QPushButton:hover { background:#eef7ff; }
        """)
        layout = QVBoxLayout(self.popup)
        layout.setContentsMargins(12, 12, 12, 12)
        title = QLabel("选择显示列")
        title.setStyleSheet("font-weight:700;")
        layout.addWidget(title)
        self.search_edit = QLineEdit()
        self.search_edit.setPlaceholderText("搜索列名…")
        self.search_edit.setClearButtonEnabled(True)
        layout.addWidget(self.search_edit)
        self.column_list = QListWidget()
        self.column_list.setItemDelegate(_ColumnCheckDelegate(self.column_list))
        self.column_list.setSelectionMode(QAbstractItemView.SelectionMode.NoSelection)
        self.column_list.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        layout.addWidget(self.column_list, 1)
        self.count_label = QLabel()
        layout.addWidget(self.count_label)
        actions = QHBoxLayout()
        self.select_all_button = QPushButton("全选")
        self.select_none_button = QPushButton("全不选")
        self.reset_button = QPushButton("恢复默认")
        actions.addWidget(self.select_all_button)
        actions.addWidget(self.select_none_button)
        actions.addWidget(self.reset_button)
        layout.addLayout(actions)
        note = QLabel("仅影响表格显示；导出包含全部列。")
        note.setObjectName("columnVisibilityNote")
        note.setWordWrap(True)
        layout.addWidget(note)

        self.clicked.connect(self._show_popup)
        self.search_edit.textChanged.connect(self._filter_columns)
        self.column_list.itemChanged.connect(self._on_item_changed)
        self.select_all_button.clicked.connect(lambda: self._set_all_visible(True))
        self.select_none_button.clicked.connect(lambda: self._set_all_visible(False))
        self.reset_button.clicked.connect(self._restore_defaults)
        self.sync_columns()

    def _load_hidden_keys(self) -> set[tuple[str, int]]:
        try:
            values = json.loads(self.settings.value(self.SETTINGS_KEY, "[]"))
        except (TypeError, ValueError):
            return set()
        if not isinstance(values, list):
            return set()
        return {
            (item[0], item[1]) for item in values
            if isinstance(item, list) and len(item) == 2
            and isinstance(item[0], str) and isinstance(item[1], int) and item[1] >= 0
        }

    def _save(self) -> None:
        self.settings.setValue(self.SETTINGS_KEY, json.dumps(sorted(self._hidden_keys), ensure_ascii=False))
        self.settings.sync()

    def sync_columns(self) -> None:
        """Reapply preferences after the table is rebuilt, without resetting an open popup."""
        occurrences: dict[str, int] = {}
        keys = []
        for column in range(self.table.columnCount()):
            header = self.table.horizontalHeaderItem(column)
            title = header.text() if header is not None else f"列{column + 1}"
            occurrence = occurrences.get(title, 0)
            occurrences[title] = occurrence + 1
            keys.append((title, occurrence))
        if keys != self._column_keys:
            self._column_keys = keys
            self.column_list.blockSignals(True)
            try:
                self.column_list.clear()
                for key in keys:
                    item = QListWidgetItem(key[0])
                    item.setToolTip(key[0])
                    item.setFlags(Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsUserCheckable | Qt.ItemFlag.ItemIsSelectable)
                    item.setCheckState(Qt.CheckState.Unchecked if key in self._hidden_keys else Qt.CheckState.Checked)
                    self.column_list.addItem(item)
            finally:
                self.column_list.blockSignals(False)
            self._filter_columns(self.search_edit.text())
        self.setEnabled(bool(keys))
        if not keys:
            self.popup.hide()
        for column, key in enumerate(keys):
            self.table.setColumnHidden(column, key in self._hidden_keys)
        self._update_count()

    def _filter_columns(self, text: str) -> None:
        query = text.strip().casefold()
        for index in range(self.column_list.count()):
            item = self.column_list.item(index)
            item.setHidden(query not in item.text().casefold())

    def _on_item_changed(self, item: QListWidgetItem) -> None:
        column = self.column_list.row(item)
        key = self._column_keys[column]
        hidden = item.checkState() != Qt.CheckState.Checked
        if hidden:
            self._hidden_keys.add(key)
        else:
            self._hidden_keys.discard(key)
        self.table.setColumnHidden(column, hidden)
        self._update_count()
        self._save()

    def _update_count(self) -> None:
        total = len(self._column_keys)
        visible = sum(key not in self._hidden_keys for key in self._column_keys)
        self.count_label.setText(f"已显示 {visible} / {total} 列")
        self.setText(f"显示列 {visible}/{total}" if total else "显示列")

    def _set_all_visible(self, visible: bool) -> None:
        self.column_list.blockSignals(True)
        try:
            for column, key in enumerate(self._column_keys):
                if visible:
                    self._hidden_keys.discard(key)
                else:
                    self._hidden_keys.add(key)
                self.column_list.item(column).setCheckState(
                    Qt.CheckState.Checked if visible else Qt.CheckState.Unchecked
                )
                self.table.setColumnHidden(column, not visible)
        finally:
            self.column_list.blockSignals(False)
        self._update_count()
        self._save()

    def _restore_defaults(self) -> None:
        self._hidden_keys.clear()
        self.search_edit.clear()
        self._set_all_visible(True)

    def _show_popup(self) -> None:
        self.search_edit.clear()
        screen = self.screen().availableGeometry()
        width = min(380, screen.width())
        height = min(520, screen.height())
        self.popup.resize(width, height)
        below = self.mapToGlobal(QPoint(0, self.height() + 4))
        x = max(screen.left(), min(below.x(), screen.right() - width + 1))
        y = below.y()
        if y + height > screen.bottom() + 1:
            y = self.mapToGlobal(QPoint(0, 0)).y() - height - 4
        y = max(screen.top(), min(y, screen.bottom() - height + 1))
        self.popup.move(x, y)
        self.popup.show()
        self.search_edit.setFocus()
