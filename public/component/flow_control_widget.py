"""P3 flow controls. Device values are populated only by verified replies."""

from __future__ import annotations

import time
import uuid
from datetime import datetime

from PyQt6.QtCore import Qt, QTimer
from PyQt6.QtWidgets import (
    QAbstractItemView, QCheckBox, QFrame, QGridLayout, QHeaderView, QHBoxLayout,
    QLabel, QPushButton, QSpinBox, QTableWidget, QTableWidgetItem, QVBoxLayout, QWidget,
)

from public.config_class.global_setting import global_setting
from public.function.ufc_flow_control import (
    DEFAULT_M1_FLOW, DEFAULT_SETPOINTS, MAX_FLOW, MAX_M1_FLOW, MIN_M1_FLOW, control_options, m1_flow_target,
)


class FlowControlWidget(QFrame):
    def __init__(self, context_provider, send_request, parent=None):
        super().__init__(parent)
        self.setProperty("card", True)
        self._context_provider, self._send_request = context_provider, send_request
        self._pending = None
        self._pending_deadline = 0
        self._port = None
        self._last_success = None
        self._poll_index = 0
        self._rows = {}
        self._last_debug = {}
        self._can_send = False
        try:
            self._options = control_options(global_setting.get_setting("UFC_UGC_ZOS_config", {}))
        except ValueError:
            self._options = control_options()
        layout = QVBoxLayout(self)
        layout.setContentsMargins(14, 12, 14, 12)
        header = QHBoxLayout()
        title = QLabel("气路流量控制")
        title.setProperty("title", True)
        header.addWidget(title)
        units = QLabel("单位 mL/min · 1000 mL/min = 1 L/min")
        units.setProperty("hint", True)
        header.addWidget(units)
        header.addStretch(1)
        self.link_label = QLabel("请先确认串口")
        self.link_label.setProperty("hint", True)
        header.addWidget(self.link_label)
        layout.addLayout(header)
        toolbar = QGridLayout()
        self.select_cages = QCheckBox("全选笼位")
        self.select_cages.setChecked(True)
        self.select_cages.clicked.connect(self._toggle_cages)
        toolbar.addWidget(self.select_cages, 0, 0)
        toolbar.addWidget(QLabel("统一目标"), 0, 1)
        self.batch_value = QSpinBox()
        self.batch_value.setRange(0, MAX_FLOW)
        self.batch_value.setValue(900)
        self.batch_value.setSuffix(" mL/min")
        toolbar.addWidget(self.batch_value, 0, 2)
        self.apply_selected = QPushButton("应用到勾选通道")
        self.apply_selected.clicked.connect(self._apply_selected)
        toolbar.addWidget(self.apply_selected, 0, 3)
        self.read_button = QPushButton("刷新读数")
        self.read_button.clicked.connect(self._read_all)
        toolbar.addWidget(self.read_button, 0, 4)
        self.auto_refresh = QCheckBox(f"自动刷新（{self._options['auto_refresh_seconds']:g}秒轮询一路）")
        toolbar.addWidget(self.auto_refresh, 0, 5)
        toolbar.setColumnStretch(6, 1)
        layout.addLayout(toolbar)
        m1_controls = QHBoxLayout()
        m1_title = QLabel("1 号笼新板（05-01）目标流量")
        m1_controls.addWidget(m1_title)
        self.m1_target = QSpinBox()
        self.m1_target.setRange(MIN_M1_FLOW, MAX_M1_FLOW)
        self.m1_target.setSuffix(" mL/min")
        self.m1_target.setAccessibleName(m1_title.text())
        self.m1_feedback = QLabel("可保存启动值，实验运行时可应用当前目标。")
        self.m1_feedback.setProperty("hint", True)
        self.m1_feedback.setWordWrap(True)
        try:
            self.m1_target.setValue(m1_flow_target(global_setting.get_setting("UFC_UGC_ZOS_config", {})))
        except ValueError:
            self.m1_target.setValue(DEFAULT_M1_FLOW)
            self.m1_feedback.setText("已保存的目标值无效，请重新设置并保存。")
        m1_controls.addWidget(self.m1_target)
        self.m1_save_button = QPushButton("保存启动目标")
        self.m1_save_button.clicked.connect(lambda: self._request("save_m1_target", value=self.m1_target.value()))
        m1_controls.addWidget(self.m1_save_button)
        self.m1_apply_button = QPushButton("应用到运行新板")
        self.m1_apply_button.clicked.connect(lambda: self._request("set_m1_target", value=self.m1_target.value()))
        m1_controls.addWidget(self.m1_apply_button)
        m1_controls.addWidget(self.m1_feedback, 1)
        layout.addLayout(m1_controls)
        self.table = QTableWidget(9, 8)
        self.table.setHorizontalHeaderLabels(["批量", "通道", "设备当前设定", "实测流量", "目标值", "操作", "执行结果", "读取时间"])
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.NoSelection)
        self.table.setAlternatingRowColors(True)
        self.table.verticalHeader().hide()
        self.table.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
        self.table.horizontalHeader().setSectionResizeMode(6, QHeaderView.ResizeMode.Stretch)
        self.table.horizontalHeader().setMinimumSectionSize(45)
        defaults = (global_setting.get_setting("UFC_UGC_ZOS_config", {}) or {}).get("UFC", {})
        for channel in range(1, 10):
            row = channel - 1
            check = QCheckBox()
            check.setChecked(channel < 9)
            check.stateChanged.connect(self._scope_changed)
            check_cell = QWidget()
            check_layout = QHBoxLayout(check_cell)
            check_layout.setContentsMargins(8, 0, 8, 0)
            check_layout.setAlignment(Qt.AlignmentFlag.AlignCenter)
            check_layout.addWidget(check)
            self.table.setCellWidget(row, 0, check_cell)
            name = QTableWidgetItem(f"CH{channel:02d}" if channel < 9 else "参考气（第9路）")
            self.table.setItem(row, 1, name)
            for column in (2, 3, 6, 7):
                self.table.setItem(row, column, QTableWidgetItem("None" if column in (2, 3, 7) else "待读取"))
            target = QSpinBox()
            target.setRange(0, MAX_FLOW)
            target.setMinimumWidth(85)
            try:
                target.setValue(int(defaults.get(f"flow_setpoint_channel_{channel}", DEFAULT_SETPOINTS[row])))
            except (TypeError, ValueError):
                target.setValue(DEFAULT_SETPOINTS[row])
            target.setAccessibleName(f"{name.text()}目标流量，单位mL/min")
            self.table.setCellWidget(row, 4, target)
            apply = QPushButton("应用")
            apply.clicked.connect(lambda _=False, ch=channel: self._apply_one(ch))
            self.table.setCellWidget(row, 5, apply)
            self.table.setRowHeight(row, 40)
            self._rows[channel] = {"check": check, "target": target, "apply": apply}
        self.table.setMinimumHeight(9 * 40 + 56)
        self.table.setMaximumHeight(9 * 40 + 56)
        layout.addWidget(self.table)
        footer = QHBoxLayout()
        self.scope_label = QLabel("")
        self.scope_label.setProperty("hint", True)
        footer.addWidget(self.scope_label, 1)
        self.save_button = QPushButton("保存当前设定为启动默认值")
        self.save_button.setToolTip("重新读取九路设备设定，全部成功后再保存；输入框中的未应用值不参与保存")
        self.save_button.clicked.connect(lambda: self._request("save_defaults"))
        footer.addWidget(self.save_button)
        layout.addLayout(footer)
        self.feedback = QLabel("点击“刷新读数”读取设备设定及实测流量；目标输入框初始显示启动默认值。")
        self.feedback.setWordWrap(True)
        self.feedback.setProperty("hint", True)
        layout.addWidget(self.feedback)
        startup_hint = QLabel("应用成功的设定用于本次程序运行中的后续启动；重启软件后使用已保存的启动默认值。")
        startup_hint.setProperty("hint", True)
        startup_hint.setWordWrap(True)
        layout.addWidget(startup_hint)
        self.debug_toggle = QPushButton("展开气路调试 · UFC与气泵开关")
        self.debug_toggle.setCheckable(True)
        self.debug_toggle.toggled.connect(self._toggle_debug)
        layout.addWidget(self.debug_toggle)
        self.debug_panel = QWidget()
        debug_layout = QGridLayout(self.debug_panel)
        debug_layout.setContentsMargins(0, 0, 0, 0)
        self.debug_buttons = []
        for index, (action, value, text) in enumerate((
            ("ufc_enable", True, "打开UFC使能"), ("ufc_enable", False, "关闭UFC使能"),
            ("pump", True, "打开气泵"), ("pump", False, "关闭气泵"),
        )):
            button = QPushButton(text)
            button.clicked.connect(lambda _=False, a=action, v=value: self._request(a, value=v))
            debug_layout.addWidget(button, 0, index)
            self.debug_buttons.append(button)
        self.debug_hint = QLabel("未进行实验或校准时可调试；运行期间由现有流程管理开关。")
        self.debug_hint.setProperty("hint", True)
        self.debug_hint.setWordWrap(True)
        debug_layout.addWidget(self.debug_hint, 1, 0, 1, 4)
        layout.addWidget(self.debug_panel)
        self.debug_panel.hide()
        self._timer = QTimer(self)
        self._timer.setInterval(max(100, round(self._options["auto_refresh_seconds"] * 1000)))
        self._timer.timeout.connect(self._poll)
        self._timer.start()
        self.refresh_context()

    def _context(self):
        return dict(self._context_provider() or {})

    @property
    def has_pending_operation(self):
        return self._pending is not None

    def refresh_context(self):
        context = self._context()
        port = context.get("port")
        if port != self._port:
            self._port, self._last_success = port, None
            if self._pending is not None and self._pending["action"] != "save_m1_target":
                self._pending = None
            self._last_debug.clear()
            for channel in self._rows:
                for column in (2, 3, 7):
                    self.table.item(channel - 1, column).setText("None")
                self.table.item(channel - 1, 6).setText("待读取")
        enabled = set(context.get("enabled_cages", range(1, 9)))
        phase = context.get("experiment_status", "unknown")
        busy = phase in {"starting", "stopping"} or context.get("calibrating", False)
        ready = bool(port and context.get("backend_ready") and context.get("gas_enabled", True))
        can_send = ready and not busy and self._pending is None
        self._can_send = can_send
        for channel, row in self._rows.items():
            available = channel == 9 or channel in enabled
            row["check"].setEnabled(available)
            if not available:
                row["check"].setChecked(False)
            row["target"].setEnabled(available and ready and not busy)
            row["apply"].setEnabled(available and can_send)
        self.select_cages.setEnabled(bool(enabled))
        self.apply_selected.setEnabled(can_send and any(row["check"].isChecked() for row in self._rows.values()))
        self.read_button.setEnabled(can_send)
        self.save_button.setEnabled(can_send)
        pending_m1 = self._pending is not None and self._pending["action"] in {"save_m1_target", "set_m1_target"}
        self.m1_target.setEnabled(not busy and not pending_m1)
        self.m1_save_button.setEnabled(bool(context.get("backend_ready")) and not busy and self._pending is None)
        self.m1_apply_button.setEnabled(can_send and phase == "running" and 1 in enabled)
        for button in self.debug_buttons:
            button.setEnabled(can_send and phase not in {"running", "monitoring"})
        state = f"UFC最近响应 {datetime.fromtimestamp(self._last_success):%H:%M:%S}" if self._last_success is not None else "待读取设备"
        self.link_label.setText(f"串口：{port or '未确认'} · {state}")
        if busy:
            self.link_label.setText(f"串口：{port or '未确认'} · 启停/校准期间暂不操作")
        self._scope_changed()

    def _scope_changed(self):
        selected = [channel for channel, row in self._rows.items() if row["check"].isChecked()]
        self.scope_label.setText(f"已勾选{sum(ch < 9 for ch in selected)}个笼位" + ("＋参考气" if 9 in selected else " · 不含参考气"))
        available = [row for ch, row in self._rows.items() if ch < 9 and row["check"].isEnabled()]
        self.select_cages.blockSignals(True)
        self.select_cages.setChecked(bool(available) and all(row["check"].isChecked() for row in available))
        self.select_cages.blockSignals(False)
        self.apply_selected.setEnabled(self._can_send and bool(selected))

    def _toggle_cages(self, checked):
        for channel, row in self._rows.items():
            if channel < 9 and row["check"].isEnabled():
                row["check"].setChecked(checked)
        self.refresh_context()

    def _toggle_debug(self, checked):
        self.debug_panel.setVisible(checked)
        self.debug_toggle.setText(("收起" if checked else "展开") + "气路调试 · UFC与气泵开关")

    def _apply_one(self, channel):
        self._request("set", channels=[channel], value=self._rows[channel]["target"].value())

    def _apply_selected(self):
        channels = [channel for channel, row in self._rows.items() if row["check"].isChecked() and row["check"].isEnabled()]
        self._request("set", channels=channels, value=self.batch_value.value())

    def _read_all(self):
        enabled = set(self._context().get("enabled_cages", range(1, 9)))
        self._request("read", channels=sorted(enabled | {9}))

    def _request(self, action, channels=None, value=None):
        self.refresh_context()
        context = self._context()
        phase = context.get("experiment_status", "unknown")
        saves_m1 = action == "save_m1_target"
        adjusts_m1 = action == "set_m1_target"
        feedback = self.m1_feedback if saves_m1 or adjusts_m1 else self.feedback
        if self._pending is not None:
            return
        if saves_m1 and not context.get("backend_ready"):
            feedback.setText("后台采集服务未连接，暂时无法保存。")
            return
        if not saves_m1 and (not context.get("port") or not context.get("backend_ready") or not context.get("gas_enabled", True)):
            feedback.setText("操作未发送：请确认串口、后台采集服务及气路模块。")
            return
        if phase in {"starting", "stopping"} or context.get("calibrating", False):
            feedback.setText("启停或校准流程进行中，请等待完成后再操作。")
            return
        if action in {"pump", "ufc_enable"} and phase in {"running", "monitoring"}:
            self.feedback.setText("实验运行期间由现有流程管理UFC和气泵开关。")
            return
        if adjusts_m1 and phase != "running":
            feedback.setText("实验运行时才可调整新板的当前目标。")
            return
        if action == "set" and not channels:
            self.feedback.setText("请先勾选需要设置的通道。")
            return
        request = {"request_id": uuid.uuid4().hex, "action": action, "channels": channels or [],
                   "value": value, "port": None if saves_m1 else context["port"]}
        self._pending = request
        count = 9 if action == "save_defaults" else max(1, len(channels or []))
        self._pending_deadline = time.monotonic() + count * self._options["command_timeout_seconds"] * 4 + 15
        if not self._send_request(request):
            self._pending = None
            feedback.setText("操作请求未发送，请确认后台采集服务。")
        else:
            feedback.setText("正在保存…" if saves_m1 else "请求已发送，等待设备确认。")
        self.refresh_context()

    def on_response(self, response):
        self.refresh_context()
        if not isinstance(response, dict) or self._pending is None or response.get("request_id") != self._pending["request_id"]:
            return
        for row in response.get("rows") or []:
            channel = row.get("channel")
            if channel not in self._rows:
                continue
            index = channel - 1
            self.table.item(index, 2).setText("None" if row.get("setpoint") is None else str(row["setpoint"]))
            if response.get("action") != "save_defaults":
                self.table.item(index, 3).setText("None" if row.get("flow") is None else f"{row['flow']:.3f}")
            message = str(row.get("message") or "")
            self.table.item(index, 6).setText(message)
            self.table.item(index, 6).setToolTip(message)
            updated = row.get("updated_at")
            self.table.item(index, 7).setText(datetime.fromtimestamp(updated).strftime("%H:%M:%S") if updated else "None")
            if row.get("setpoint") is not None:
                self._last_success = updated
            if response.get("action") == "set" and row.get("success"):
                self._rows[channel]["target"].setValue(row["setpoint"])
        if response.get("complete"):
            if response.get("action") in {"ufc_enable", "pump"} and response.get("success"):
                action = response["action"]
                self._last_debug[action] = response.get("value")
                title = "UFC使能" if action == "ufc_enable" else "气泵"
                self.debug_hint.setText(f"{title}{'开启' if response.get('value') else '关闭'}指令已确认；状态以设备反馈为准。")
                self._last_success = time.time()
            if response.get("defaults"):
                config = global_setting.get_setting("UFC_UGC_ZOS_config", {}) or {}
                config.setdefault("UFC", {}).update({f"flow_setpoint_channel_{ch}": value for ch, value in response["defaults"].items()})
                global_setting.set_setting("UFC_UGC_ZOS_config", config)
            feedback = self.m1_feedback if response.get("action") in {"save_m1_target", "set_m1_target"} else self.feedback
            feedback.setText(str(response.get("message") or ("操作完成" if response.get("success") else "操作失败")))
            self._pending = None
            self.refresh_context()

    def _poll(self):
        if self._pending is not None and time.monotonic() > self._pending_deadline:
            if self._pending["action"] == "save_m1_target":
                self.m1_feedback.setText("保存等待超时，请确认后台采集服务。")
            elif self._pending["action"] == "set_m1_target":
                self.m1_feedback.setText("等待新板回显超时。")
            else:
                self.feedback.setText("等待流量操作响应超时，请检查后台和设备连接。")
            self._pending = None
            self.refresh_context()
        if not self.isVisible() or not self.auto_refresh.isChecked() or self._pending is not None:
            return
        context = self._context()
        if context.get("experiment_status") in {"starting", "stopping"} or context.get("calibrating"):
            return
        channels = sorted(set(context.get("enabled_cages", range(1, 9))) | {9})
        channel = channels[self._poll_index % len(channels)]
        self._poll_index += 1
        self._request("read", channels=[channel])
