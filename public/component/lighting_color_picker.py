"""Shared color picker for scheduled and per-cage lighting."""

from PyQt6.QtCore import pyqtSignal
from PyQt6.QtGui import QColor, QIcon, QPixmap
from PyQt6.QtWidgets import (
    QComboBox, QDialog, QDialogButtonBox, QFormLayout, QHBoxLayout,
    QLabel, QPushButton, QSpinBox, QVBoxLayout, QWidget,
)

from public.util.lighting_schedule import (
    LIGHTING_COLOR_PRESETS, LIGHTING_PRESET_CHANNELS,
    lighting_preview_color, resolve_light_channels, validate_light_channels,
)


def _paint_preview(label, channels):
    color = lighting_preview_color(channels)
    label.setStyleSheet(f"background-color: {color}; border: 1px solid #8093a6; border-radius: 2px;")
    label.setToolTip(f"屏幕颜色预览 {color}")
    label.setAccessibleName(f"颜色预览 {color}")
    return color


def _color_icon(channels):
    pixmap = QPixmap(14, 14)
    pixmap.fill(QColor(lighting_preview_color(channels)))
    return QIcon(pixmap)


class LightingColorPicker(QWidget):
    colorChanged = pyqtSignal()

    def __init__(self, stage=None, parent=None):
        super().__init__(parent)
        stage = stage or {}
        self._preset = int(stage.get("color_temperature", 7))
        self._preset_channels = stage.get("preset_channels")
        self._legacy_brightness = stage.get("brightness")
        self._custom_rgb = stage.get("custom_rgb")
        self._custom_index = -1

        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(6)
        self.presets = QComboBox(self)
        self.presets.setAccessibleName("灯光颜色")
        for number, label in LIGHTING_COLOR_PRESETS:
            self.presets.addItem(_color_icon(LIGHTING_PRESET_CHANNELS[number]), label, number)
        self.presets.setCurrentIndex(self.presets.findData(self._preset))
        self.presets.activated.connect(self._select_color)
        layout.addWidget(self.presets, 1)

        self.preview = QLabel(self)
        self.preview.setFixedSize(20, 20)
        layout.addWidget(self.preview)
        custom = QPushButton("自定义", self)
        custom.setToolTip("输入自定义 RGB 颜色")
        custom.clicked.connect(self._edit_custom_color)
        layout.addWidget(custom)
        if self._custom_rgb is not None:
            self._select_custom_color()
        self._refresh_preview()
        self.presets.currentIndexChanged.connect(self._refresh_preview)

    def stage_color(self):
        color = {"color_temperature": self._preset}
        if self._legacy_brightness is not None:
            color["brightness"] = self._legacy_brightness
            color["rgb_full_preset"] = self._preset_channels is None
        if self._preset_channels is not None:
            color["preset_channels"] = list(self._preset_channels)
        if self.presets.currentIndex() == self._custom_index and self._custom_rgb is not None:
            color["custom_rgb"] = list(self._custom_rgb)
        return color

    def channels(self):
        return resolve_light_channels(self.stage_color())

    def _select_color(self, _index):
        preset = self.presets.currentData()
        if preset is not None:
            self._preset = preset
            self._preset_channels = None
        self.colorChanged.emit()

    def _select_custom_color(self):
        label = "自定义 " + "/".join(str(value) for value in self._custom_rgb)
        icon = _color_icon((*self._custom_rgb, 0, 0))
        if self._custom_index < 0:
            self._custom_index = self.presets.count()
            self.presets.addItem(icon, label)
        else:
            self.presets.setItemText(self._custom_index, label)
            self.presets.setItemIcon(self._custom_index, icon)
        self.presets.setCurrentIndex(self._custom_index)

    def _refresh_preview(self):
        preset = self.presets.currentData()
        if preset in LIGHTING_PRESET_CHANNELS:
            channels = LIGHTING_PRESET_CHANNELS[preset]
        elif self._custom_rgb is not None:
            channels = (*self._custom_rgb, 0, 0)
        else:
            channels = LIGHTING_PRESET_CHANNELS[self._preset]
        _paint_preview(self.preview, channels)

    def _edit_custom_color(self):
        dialog = QDialog(self)
        dialog.setWindowTitle("自定义 RGB")
        layout = QVBoxLayout(dialog)
        form = QFormLayout()
        editors = []
        initial = self._custom_rgb if self.presets.currentIndex() == self._custom_index else None
        for name, value in zip(("R 红", "G 绿", "B 蓝"), initial or self.channels()[:3]):
            editor = QSpinBox(dialog)
            editor.setRange(0, 255)
            editor.setValue(value)
            form.addRow(name, editor)
            editors.append(editor)
        layout.addLayout(form)
        row = QHBoxLayout()
        swatch = QLabel(dialog)
        swatch.setFixedSize(44, 44)
        row.addWidget(swatch)
        hex_label = QLabel(dialog)
        row.addWidget(hex_label)
        row.addStretch()
        layout.addLayout(row)

        def update_preview():
            channels = (*(editor.value() for editor in editors), 0, 0)
            hex_label.setText(_paint_preview(swatch, channels))

        for editor in editors:
            editor.valueChanged.connect(update_preview)
        update_preview()
        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel, parent=dialog,
        )
        buttons.button(QDialogButtonBox.StandardButton.Ok).setText("确定")
        buttons.button(QDialogButtonBox.StandardButton.Cancel).setText("取消")
        buttons.accepted.connect(dialog.accept)
        buttons.rejected.connect(dialog.reject)
        layout.addWidget(buttons)
        if dialog.exec() == QDialog.DialogCode.Accepted:
            self._custom_rgb = validate_light_channels(
                tuple(editor.value() for editor in editors), count=3,
            )
            self._select_custom_color()
            self._refresh_preview()
            self.colorChanged.emit()
