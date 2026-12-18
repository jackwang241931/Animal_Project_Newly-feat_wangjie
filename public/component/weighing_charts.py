"""Interactive, bounded analysis plots for intake, weight and channel overview."""
from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path
import re

from PyQt6.QtCore import pyqtSignal, QTimer
from PyQt6.QtWidgets import (
    QFileDialog,
    QLabel,
    QMessageBox,
    QInputDialog,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

COLORS = (
    "#1679c4",
    "#e38b30",
    "#269d72",
    "#d95757",
    "#9470c9",
    "#8f6254",
    "#d65fa5",
    "#77889c",
)
FOOD_COLOR = "#1679c4"
WATER_COLOR = "#269d72"
WEIGHT_COLOR = "#d95757"


class WeighingCharts(QWidget):
    range_selected = pyqtSignal(float, float)
    channel_toggled = pyqtSignal(int)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.payload = None
        self.cursor = []
        self._has_plot_data = False
        self._render_enabled = True
        self.figure = self.canvas = self.toolbar = None
        self._span = None
        self._figures = []
        self._canvases = []
        self._toolbars = []
        self._figure_sizes = []
        self._canvas_min_heights = []
        self._main_axes = []
        self._render_signatures = []
        self._available = False
        self.font_name = "DejaVu Sans"

        layout = QVBoxLayout(self)
        layout.setContentsMargins(4, 4, 4, 4)
        self.tabs = QTabWidget(self)
        layout.addWidget(self.tabs)
        try:
            from matplotlib import font_manager
            from matplotlib.figure import Figure
            from matplotlib.backends.backend_qtagg import (
                FigureCanvasQTAgg,
                NavigationToolbar2QT,
            )
            from PyQt6.QtGui import QResizeEvent

            class HighResolutionFigureCanvas(FigureCanvasQTAgg):
                """Render above screen resolution, then let Qt downsample smoothly."""

                render_scale = 1.5

                def _update_pixel_ratio(self):
                    screen_ratio = self.devicePixelRatioF() or 1.0
                    ratio = screen_ratio * self.render_scale
                    if self._set_device_pixel_ratio(ratio):
                        event = QResizeEvent(self.size(), self.size())
                        self.resizeEvent(event)

            for file in ("C:/Windows/Fonts/msyh.ttc", "C:/Windows/Fonts/simhei.ttf"):
                if Path(file).is_file():
                    font_manager.fontManager.addfont(file)
                    self.font_name = font_manager.FontProperties(fname=file).get_name()
                    break
            for index, (name, size) in enumerate(
                (("全通道汇总图", (12, 8.5)), ("分通道趋势图", (14, 7)))
            ):
                page = QWidget(self.tabs)
                page_layout = QVBoxLayout(page)
                page_layout.setContentsMargins(4, 4, 4, 4)
                figure = Figure(figsize=size, dpi=120, facecolor="white", layout="constrained")
                canvas = HighResolutionFigureCanvas(figure)
                canvas.render_scale = 2.0 if index == 0 else 1.5
                canvas.setMinimumHeight(620 if index == 0 else 560)
                toolbar = NavigationToolbar2QT(canvas, page)
                toolbar.addSeparator()
                single_plot_action = toolbar.addAction("保存单图")
                single_plot_action.setToolTip("选择当前分析图中的一个子图，另存为独立图片")
                single_plot_action.triggered.connect(
                    lambda _checked=False, chart_index=index:
                    self._save_single_plot(chart_index)
                )
                page_layout.addWidget(toolbar)
                page_layout.addWidget(canvas)
                canvas.mpl_connect("pick_event", self._pick)
                self.tabs.addTab(page, name)
                self._figures.append(figure)
                self._canvases.append(canvas)
                self._toolbars.append(toolbar)
                self._figure_sizes.append(size)
                self._canvas_min_heights.append(620 if index == 0 else 560)
                self._main_axes.append(None)
                self._render_signatures.append(None)
            self._available = True
            self.tabs.currentChanged.connect(self._activate_tab)
            self._activate_tab(0)
        except ImportError as exc:
            self.tabs.addTab(QLabel(f"图表依赖未就绪：{exc}"), "图表")

    def _activate_tab(self, index):
        if not self._available:
            return
        self._disconnect_span()
        self.figure = self._figures[index]
        self.canvas = self._canvases[index]
        self.main_axis = self._main_axes[index]
        self.toolbar = self._toolbars[index]
        if self.payload:
            if self._render_signatures[index] == self._signature(self.payload):
                if self.main_axis is not None:
                    self._add_span(self.main_axis)
            else:
                self.render(self.payload)
        self._schedule_canvas_draw(index)

    def showEvent(self, event):
        super().showEvent(event)
        if self._available:
            self._schedule_canvas_draw(self.tabs.currentIndex())

    def _schedule_canvas_draw(self, index):
        QTimer.singleShot(0, lambda selected=index: self._draw_visible_canvas(selected))

    def _draw_visible_canvas(self, index):
        if (
            not self._available
            or not self.isVisible()
            or self.tabs.currentIndex() != index
        ):
            return
        self._canvases[index].draw()

    def set_rendering_enabled(self, enabled):
        self._render_enabled = bool(enabled)
        if not self._render_enabled:
            self._disconnect_span()

    def show_message(self, title, message):
        self.payload = None
        self.cursor = []
        self._has_plot_data = False
        self._disconnect_span()
        if not self._available or not self._render_enabled:
            return
        for index, (figure, canvas) in enumerate(zip(self._figures, self._canvases)):
            figure.clear()
            canvas.setMinimumHeight(180)
            ratio = getattr(canvas, "device_pixel_ratio", 1.0) or 1.0
            width_px = max(canvas.width(), 1) * ratio
            figure.set_size_inches(
                width_px / figure.dpi,
                2.5,
                forward=False,
            )
            figure.text(
                0.5, 0.55, title, ha="center", color="#234c6f", fontsize=16,
                fontfamily=self.font_name,
            )
            if message:
                figure.text(
                    0.5, 0.48, message, ha="center", color="#7b8da1", fontsize=10,
                    fontfamily=self.font_name,
                )
            canvas.updateGeometry()
            canvas.draw_idle()
        self._main_axes = [None, None]
        self._render_signatures = [None, None]
        self.main_axis = None

    def render(self, payload, mode="overview"):
        self.payload = payload
        if not self._available or not self._render_enabled:
            return
        index = self.tabs.currentIndex()
        signature = self._signature(payload)
        if self._render_signatures[index] == signature:
            return
        self.figure.set_size_inches(*self._figure_sizes[index], forward=True)
        self.canvas.setMinimumHeight(self._canvas_min_heights[index])
        self.canvas.updateGeometry()
        self._render_current()
        self._schedule_canvas_draw(index)

    def render_channel_trend(self, kind, channel, dashboard, start, end, config, source=""):
        """Render one or more selected channels using the existing trend view."""
        if not self._available or not self._render_enabled:
            return
        channels = (
            sorted({int(value) for value in channel})
            if isinstance(channel, (list, tuple, set, frozenset))
            else [int(channel)]
        )
        if isinstance(dashboard, dict) and any(
            key in dashboard or str(key) in dashboard for key in channels
        ):
            dashboard_by_channel = {
                key: dashboard.get(key, dashboard.get(str(key), {}))
                for key in channels
            }
        else:
            dashboard_by_channel = {
                channels[0]: dashboard or {},
            } if channels else {}
        self.tabs.setTabVisible(0, False)
        self.tabs.tabBar().hide()
        if self.tabs.currentIndex() != 1:
            self.tabs.setCurrentIndex(1)
        payload = {
            "kind": kind,
            "selected_channels": channels,
            "dashboard": dashboard_by_channel,
            "series": {},
            "statistics": [],
            "start": float(start),
            "end": float(end),
            "config": config,
            "source": str(source or ""),
            "mode": "channel-trend",
        }
        self.render(payload)

    @staticmethod
    def _signature(payload):
        return (
            payload.get("result_id"),
            payload.get("kind"),
            payload.get("start"),
            payload.get("end"),
            payload.get("mode"),
            payload.get("include_spill"),
            tuple(payload.get("selected_channels", [])),
            # A result can be updated in place while analysis is running. The
            # projection objects change when that data is refreshed even when
            # the result id and channel keys remain the same.
            id(payload.get("series")),
            id(payload.get("dashboard")),
            tuple(
                (
                    item.get("ch"), item.get("count"), item.get("total"),
                    item.get("mean"), item.get("last"), item.get("day"),
                    item.get("night"),
                )
                for item in payload.get("statistics", [])
            ),
            tuple(sorted(payload.get("series", {}))),
            tuple(sorted(payload.get("dashboard", {}), key=str)),
        )

    def _render_current(self):
        index = self.tabs.currentIndex()
        self._disconnect_span()
        self.cursor = []
        self._has_plot_data = False
        if index == 0:
            self._draw_domain()
        else:
            self._draw_dashboard()
        if self.payload is not None:
            self._render_signatures[index] = self._signature(self.payload)

    def _style_axes(self, axes):
        for ax in axes:
            ax.set_facecolor("#ffffff")
            for side in ("top", "right"):
                ax.spines[side].set_visible(False)
            for side in ("bottom", "left"):
                ax.spines[side].set_color("#cfdae5")
            ax.grid(axis="y", color="#e4ebf2", linewidth=0.65, linestyle="--")
            ax.set_axisbelow(True)
            ax.tick_params(labelsize=8, colors="#65768a")

    def _add_span(self, axis):
        from matplotlib.widgets import SpanSelector

        self.main_axis = axis
        self._main_axes[self.tabs.currentIndex()] = axis
        self._span = SpanSelector(
            axis,
            self._selected,
            "horizontal",
            useblit=False,
            props={"facecolor": "#438fc5", "alpha": 0.15},
            minspan=1 / 86400,
        )

    def _disconnect_span(self):
        if self._span is not None:
            try:
                self._span.disconnect_events()
            except (AttributeError, RuntimeError):
                pass
            self._span = None

    def _draw_domain(self):
        payload = self.payload
        if not payload:
            return
        figure = self.figure
        figure.clear()
        kind = payload["kind"]
        if kind == "weight":
            axes = list(figure.subplots(3, 1, sharex=False))
            self._draw_weight(axes, payload)
            main = axes[0]
            for axis in axes:
                self._time_axis(axis, payload, shade=True)
            axes[-1].set_xlabel("监测时间")
            axes[0].set_ylabel("原有效体重 / g")
            axes[1].set_ylabel("净体重 / g")
            axes[2].set_ylabel("原始读数 / g")
            axes[2].set_xlabel("监测时间")
            figure.suptitle(
                "称重分析 · 原始有效体重、处理后净体重与动态空盘基准",
                x=0.02, ha="left", fontsize=14, fontweight="bold", color="#153b61",
            )
        else:
            axes = list(figure.subplots(2, 2).flat)
            self._style_axes(axes)
            main = self._draw_intake(axes, payload)
            for axis in axes[:2]:
                self._time_axis(axis, payload, shade=True)
            label = "进食" if kind == "food" else "饮水"
            figure.suptitle(
                f"{label}分析 · 累计量、时段分布、事件次数与单次摄入量",
                x=0.02, ha="left", fontsize=14, fontweight="bold", color="#153b61",
            )
        self._style_axes(axes)
        self._format_legends(axes)
        if not self._has_plot_data:
            main.text(
                0.5, 0.5, "所选时间范围暂无可绘制数据", ha="center", va="center",
                transform=main.transAxes, color="#8b9baa", fontsize=12,
            )
        self._set_fonts(figure)
        self._add_span(main)
        self.canvas.draw_idle()

    def _draw_weight(self, axes, payload):
        self._style_axes(axes)
        original, processed, tare = axes
        original.set_title("① 处理前：文件中的原系统有效体重", loc="left", pad=10)
        processed.set_title("② 处理后：各通道净体重与小时中位趋势", loc="left", pad=10)
        tare.set_title("③ 动态空盘示例：原始读数、w0 基准与扣皮净体重", loc="left", pad=10)
        stats = {item["ch"]: item for item in payload.get("statistics", [])}
        series = payload.get("series", {})

        original_points = 0
        for ch, data in sorted(series.items()):
            color = COLORS[ch - 1]
            values = data.get("legacy", [])
            if values:
                original.scatter(
                    [datetime.fromtimestamp(row[0]) for row in values],
                    [row[1] for row in values],
                    s=13, color=color, alpha=0.72, rasterized=True,
                    label=f"CH{ch:02d} (n={len(values)})",
                )
                original_points += len(values)
        if original_points:
            self._has_plot_data = True
        if not original_points:
            original.text(
                0.5, 0.5, "读入文件未提供原系统有效体重序列",
                ha="center", va="center", transform=original.transAxes,
                color="#8b9baa", fontsize=11,
            )

        for ch, data in sorted(series.items()):
            color = COLORS[ch - 1]
            stat = stats.get(ch, {})
            valid = [
                row for row in data.get("weights", [])
                if row["status"] == "有效" and row["weight"] is not None
            ]
            if not valid:
                continue
            self._has_plot_data = True
            count = stat.get("count", len(valid))
            average = stat.get("mean")
            sd = stat.get("sd")
            summary = f"{average:.2f}±{sd:.2f}g" if average is not None and sd is not None else "—"
            label = f"CH{ch:02d} (n={count}, {summary})"
            processed.scatter(
                [datetime.fromtimestamp(row["t"]) for row in valid],
                [row["weight"] for row in valid],
                s=8, color=color, alpha=0.28, rasterized=True,
            )
            trend = data.get("trend", [])
            tx, ty = [], []
            previous = None
            for timestamp, value in trend:
                if previous is not None and timestamp - previous > 7200:
                    tx.append(datetime.fromtimestamp(timestamp))
                    ty.append(float("nan"))
                tx.append(datetime.fromtimestamp(timestamp))
                ty.append(value)
                previous = timestamp
            processed.plot(tx, ty, color=color, lw=1.8, label=label)

        diagnostic = 7 if 7 in series and series[7].get("raw") else next(
            (ch for ch, data in sorted(series.items()) if data.get("raw")), None
        )
        if diagnostic is not None:
            data = series[diagnostic]
            raw = [row for row in data.get("raw", []) if row[1] is not None]
            if raw:
                self._has_plot_data = True
                tare.plot(
                    [datetime.fromtimestamp(row[0]) for row in raw],
                    [row[1] for row in raw],
                    color="#aeb8c1", lw=0.8, alpha=0.78,
                    label="平台原始读数（分桶均值）",
                )
                base = [(row[0], row[2]) for row in raw if row[2] is not None]
                net = [(row[0], row[3]) for row in raw if row[3] is not None]
                if base:
                    tare.plot(
                        [datetime.fromtimestamp(row[0]) for row in base],
                        [row[1] for row in base],
                        color="#df5555", lw=1.45, ls="--", label="动态空盘基准 w0",
                    )
                if net:
                    tare.plot(
                        [datetime.fromtimestamp(row[0]) for row in net],
                        [row[1] for row in net],
                        color="#d65fa5", lw=1.5, label="扣皮后净读数",
                    )
                tare.text(
                    0.99, 0.96, f"示例通道 CH{diagnostic:02d}",
                    ha="right", va="top", transform=tare.transAxes,
                    fontsize=8, color="#61768b",
                )
        else:
            available = next(
                (ch for ch, data in sorted(series.items()) if data.get("weights")), None
            )
            if available is not None:
                data = series[available]
                valid = [
                    row for row in data["weights"]
                    if row["status"] == "有效" and row["weight"] is not None
                ]
                base = [row for row in valid if row["w0"] is not None]
                if base:
                    self._has_plot_data = True
                    tare.plot(
                        [datetime.fromtimestamp(row["t"]) for row in base],
                        [row["w0"] for row in base],
                        color="#df5555", ls="--", label="空盘基准 w0",
                    )
                if valid:
                    self._has_plot_data = True
                    tare.plot(
                        [datetime.fromtimestamp(row["t"]) for row in valid],
                        [row["weight"] for row in valid],
                        color="#d65fa5", label="处理后净体重",
                    )
                tare.text(
                    0.99, 0.96,
                    f"CH{available:02d}；文件未含逐点原始空盘序列",
                    ha="right", va="top", transform=tare.transAxes,
                    fontsize=8, color="#61768b",
                )
            else:
                tare.text(
                    0.5, 0.5, "没有可用于动态空盘示例的称重数据",
                    ha="center", va="center", transform=tare.transAxes,
                    color="#8b9baa", fontsize=10,
                )
        original.set_ylabel("有效体重 / g")
        processed.set_ylabel("净体重 / g")
        tare.set_ylabel("读数 / g")

    def _draw_intake(self, axes, payload):
        main, hourly_axis, period_axis, count_axis = axes
        kind = payload["kind"]
        label = "进食" if kind == "food" else "饮水"
        main.set_title(f"① 各通道{label}累计量", loc="left", pad=10)
        hourly_axis.set_title(f"② 各通道每小时{label}量", loc="left", pad=10)
        period_axis.set_title(f"③ 各通道昼夜{label}量拆分", loc="left", pad=10)
        count_axis.set_title(f"④ 有效{label}事件次数与平均单次量", loc="left", pad=10)
        stats = {item["ch"]: item for item in payload.get("statistics", [])}
        channels = sorted(payload.get("series", {}))
        positions = list(range(len(channels)))

        for index, ch in enumerate(channels):
            data = payload["series"][ch]
            color = COLORS[ch - 1]
            events = sorted(data.get("events", []), key=lambda row: row["t2"])
            grouped = self._bounded_events(events)
            cumulative = 0.0
            xs = [datetime.fromtimestamp(payload["start"])]
            ys = [0.0]
            for timestamp, amount in grouped:
                cumulative += amount
                xs.append(datetime.fromtimestamp(timestamp))
                ys.append(cumulative)
            if grouped:
                self._has_plot_data = True
                main.step(
                    xs, ys, where="post", color=color, lw=1.75,
                    label=f"CH{ch:02d} ({cumulative:.1f}g)",
                )
            hours = data.get("hourly", [])
            if hours:
                self._has_plot_data = True
                hourly_axis.step(
                    [datetime.fromtimestamp(t) for t, _ in hours],
                    [value for _, value in hours],
                    where="mid", color=color, lw=1.4, label=f"CH{ch:02d}",
                )
            stat = stats.get(ch, {})
            night_value = stat.get("night") or 0.0
            day_value = stat.get("day") or 0.0
            period_axis.bar(
                index, night_value, width=0.62, color=color, alpha=0.88,
                label="夜间" if index == 0 else None,
            )
            period_axis.bar(
                index, day_value, bottom=night_value, width=0.62,
                color=color, alpha=0.38, label="白天" if index == 0 else None,
            )
            total = night_value + day_value
            period_axis.annotate(
                f"{total:.1f}", (index, total), xytext=(0, 3),
                textcoords="offset points", ha="center", fontsize=7, color="#536b80",
            )
            count_axis.bar(
                index, stat.get("count", 0), width=0.58, color=color, alpha=0.72,
            )

        if channels:
            tick_labels = [f"CH{ch:02d}" for ch in channels]
            for axis in (period_axis, count_axis):
                axis.set_xticks(positions, tick_labels, rotation=0)
            period_axis.legend(loc="upper left", frameon=False, fontsize=8, ncol=2)
            extra = count_axis.twinx()
            extra.spines["top"].set_visible(False)
            extra.set_ylabel("平均单次量 / g", color="#b64b4b", fontsize=8)
            extra.tick_params(axis="y", colors="#b64b4b", labelsize=8)
            extra.plot(
                positions,
                [stats.get(ch, {}).get("single") for ch in channels],
                color=WEIGHT_COLOR, marker="o", ms=4, lw=1.5,
                label="平均单次量",
            )
            handles, labels = count_axis.get_legend_handles_labels()
            handles2, labels2 = extra.get_legend_handles_labels()
            if handles or handles2:
                count_axis.legend(
                    handles + handles2, labels + labels2,
                    loc="upper right", frameon=False, fontsize=8,
                )
        main.set_ylabel(f"累计{label}量 / g")
        hourly_axis.set_ylabel(f"每小时{label}量 / g")
        period_axis.set_ylabel(f"累计{label}量 / g")
        count_axis.set_ylabel("事件次数 / 次")
        return main

    def _draw_dashboard(self):
        payload = self.payload
        if not payload:
            return
        figure = self.figure
        figure.clear()
        axes = [figure.subplots(1, 1)]
        self._style_axes(axes)
        dashboard = payload.get("dashboard", {})
        kind = payload["kind"]
        label = {"weight": "称重", "food": "饮食", "water": "饮水"}[kind]
        selected_channels = sorted({int(ch) for ch in payload.get("selected_channels", [])})
        axis = axes[0]
        if not selected_channels:
            axis.text(
                0.5, 0.5, "请至少选择一个通道",
                ha="center", va="center", transform=axis.transAxes,
                color="#8b9baa", fontsize=11,
            )
            self._time_axis(axis, payload, shade=True, show_xlabel=True)
            self._set_fonts(figure)
            self._add_span(axis)
            self.canvas.draw_idle()
            return
        display_channels = (
            "、".join(f"CH{ch:02d}" for ch in selected_channels)
            if len(selected_channels) <= 4
            else f"{len(selected_channels)} 个通道"
        )
        axis.set_title(
            f"{display_channels} · {label}趋势",
            loc="left", pad=10, fontsize=13, fontweight="bold",
        )
        axis.set_ylabel("体重 / g" if kind == "weight" else f"累计{label}量 / g")
        has_data_channels = []
        missing_channels = []
        for ch in selected_channels:
            data = dashboard.get(ch, dashboard.get(str(ch)))
            has_data = bool(data) and (
                bool(data.get("weights") or data.get("legacy"))
                if kind == "weight"
                else bool(data.get("events"))
            )
            if not has_data:
                missing_channels.append(ch)
                continue
            has_data_channels.append(ch)
            color = COLORS[(ch - 1) % len(COLORS)]
            if kind == "weight":
                weights = data.get("weights", [])
                legacy = data.get("legacy", [])
                if weights:
                    times = [datetime.fromtimestamp(row[0]) for row in weights]
                    values = [row[1] for row in weights]
                    axis.plot(
                        times, values, color=color, lw=1.35,
                        label=f"CH{ch:02d} 处理后净体重",
                    )
                    axis.scatter(
                        times, values, s=7, color=color, alpha=0.2,
                        rasterized=True,
                    )
                if legacy:
                    axis.plot(
                        [datetime.fromtimestamp(row[0]) for row in legacy],
                        [row[1] for row in legacy],
                        color=color, lw=0.95, ls="--", alpha=0.68,
                        label=f"CH{ch:02d} 文件原有效体重",
                    )
            else:
                points = data.get("events", [])
                x, y = self._cumulative(points, payload["start"])
                if points:
                    total = y[-1]
                    axis.step(
                        x, y, where="post", color=color, lw=1.7,
                        label=f"CH{ch:02d} 累计{label}量 {total:.1f}g",
                    )
        if not has_data_channels:
            axis.text(
                0.5, 0.5, f"所选通道当前没有可绘制的{label}数据",
                ha="center", va="center", transform=axis.transAxes,
                color="#8b9baa", fontsize=11,
            )
        else:
            self._has_plot_data = True
            axis.legend(
                loc="upper left", fontsize=8, frameon=True, framealpha=0.82,
                ncol=2 if len(has_data_channels) > 4 else 1,
            )
        if missing_channels and has_data_channels:
            axis.text(
                0.99, 0.02,
                "无数据：" + "、".join(f"CH{ch:02d}" for ch in missing_channels),
                ha="right", va="bottom", transform=axis.transAxes,
                color="#8b9baa", fontsize=8,
            )
        self._time_axis(axis, payload, shade=True, show_xlabel=True)

        figure.suptitle(
            f"{display_channels} {label}趋势图" + (" · 实线：处理后净体重，虚线：文件原有效体重" if kind == "weight" else " · 灰底：夜间"),
            x=0.02, ha="left", fontsize=14, fontweight="bold", color="#153b61",
        )
        self._set_fonts(figure)
        self._add_span(axis)
        self.canvas.draw_idle()

    @staticmethod
    def _bounded_events(events, limit=5000):
        if len(events) <= limit:
            return [(row["t2"], row["amount"]) for row in events]
        stride = (len(events) + limit - 1) // limit
        output = []
        for offset in range(0, len(events), stride):
            batch = events[offset : offset + stride]
            output.append((batch[-1]["t2"], sum(row["amount"] for row in batch)))
        return output

    @staticmethod
    def _cumulative(points, start):
        x = [datetime.fromtimestamp(start)]
        y = [0.0]
        total = 0.0
        for timestamp, amount in points:
            total += amount
            x.append(datetime.fromtimestamp(timestamp))
            y.append(total)
        return x, y

    def _time_axis(self, axis, payload, *, shade=True, show_xlabel=True):
        from matplotlib import dates as mdates

        start = datetime.fromtimestamp(payload["start"])
        end = datetime.fromtimestamp(payload["end"])
        axis._weighing_time_axis = True
        axis.set_xlim(start, end if end > start else start + timedelta(seconds=1))
        locator = mdates.AutoDateLocator(minticks=3, maxticks=5)
        axis.xaxis.set_major_locator(locator)
        axis.xaxis.set_major_formatter(mdates.DateFormatter("%Y-%m-%d\n%H:%M"))
        if show_xlabel:
            axis.set_xlabel("监测时间", fontsize=8, color="#738397")
        if shade and (end - start).days < 180:
            day = start.replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(days=1)
            while day < end:
                night_start = day.replace(hour=payload["config"].night_hour)
                night_end = (day + timedelta(days=1)).replace(hour=payload["config"].day_hour)
                if night_end > start and night_start < end:
                    axis.axvspan(
                        night_start, night_end, color="#e4ebf3", alpha=0.42,
                        zorder=0,
                    )
                day += timedelta(days=1)

    def _format_legends(self, axes):
        for axis in axes:
            legend = axis.get_legend()
            if legend is None:
                continue
            for text in legend.get_texts():
                text.set_picker(True)

    @staticmethod
    def _single_plot_groups(figure):
        """Group overlaid axes (such as twinx) into one selectable subplot."""
        groups = []
        by_position = {}
        for axis in figure.axes:
            position = tuple(round(value, 5) for value in axis.get_position().bounds)
            group = by_position.get(position)
            if group is None:
                group = {"axes": [], "main": axis, "title": ""}
                by_position[position] = group
                groups.append(group)
            group["axes"].append(axis)
            title = next(
                (axis.get_title(loc=loc).strip() for loc in ("left", "center", "right")
                 if axis.get_title(loc=loc).strip()),
                "",
            )
            if title and not group["title"]:
                group["main"] = axis
                group["title"] = title
        return [group for group in groups if group["title"]]

    def _save_single_plot(self, figure_index):
        figure = self._figures[figure_index]
        canvas = self._canvases[figure_index]
        canvas.draw()
        groups = self._single_plot_groups(figure)
        if not groups:
            QMessageBox.information(self, "保存单图", "当前没有可保存的子图。")
            return

        labels = [group["title"] for group in groups]
        title, accepted = QInputDialog.getItem(
            self, "保存单图", "选择要单独保存的图：", labels, 0, False
        )
        if not accepted:
            return
        group = groups[labels.index(title)]
        safe_title = re.sub(r'[\\/:*?"<>|]+', "_", title).strip(" _")[:64]
        suggested_path = f"{safe_title or '分析图'}.png"
        file_path, selected_filter = QFileDialog.getSaveFileName(
            self,
            "保存单图",
            suggested_path,
            "PNG 图片 (*.png);;SVG 矢量图 (*.svg);;PDF 文档 (*.pdf)",
        )
        if not file_path:
            return
        if not Path(file_path).suffix:
            extension = ".svg" if "SVG" in selected_filter else ".pdf" if "PDF" in selected_filter else ".png"
            file_path += extension

        all_axes = list(figure.axes)
        selected_axes = set(group["axes"])
        axis_state = []
        for axis in all_axes:
            axis_state.append((
                axis,
                axis.get_visible(),
                axis.get_position().frozen(),
                [(label, label.get_visible()) for label in axis.get_xticklabels()],
                axis.get_xlabel(),
                axis.xaxis.label.get_visible(),
                any(label.get_visible() for label in axis.get_xticklabels()),
            ))
        suptitle = getattr(figure, "_suptitle", None)
        suptitle_visible = suptitle.get_visible() if suptitle is not None else None
        layout_engine = figure.get_layout_engine()
        try:
            figure.set_layout_engine(None)
            for axis in all_axes:
                visible = axis in selected_axes
                axis.set_visible(visible)
                if visible:
                    axis.set_position([0.14, 0.18, 0.76, 0.70], which="both")
            if suptitle is not None:
                suptitle.set_visible(False)
            main_axis = group["main"]
            if getattr(main_axis, "_weighing_time_axis", False):
                if not main_axis.get_xlabel():
                    main_axis.set_xlabel("监测时间")
                main_axis.tick_params(axis="x", labelbottom=True)
            for label in group["main"].get_xticklabels():
                label.set_visible(True)
            canvas.draw()
            figure.savefig(
                file_path,
                dpi=300,
                bbox_inches="tight",
                pad_inches=0.18,
                facecolor="white",
            )
        except Exception as exc:
            QMessageBox.warning(self, "保存失败", f"单图保存失败：{exc}")
        finally:
            for axis, visible, position, tick_labels, xlabel, xlabel_visible, labels_visible in axis_state:
                axis.set_visible(visible)
                axis.set_position(position, which="both")
                axis.set_xlabel(xlabel)
                axis.xaxis.label.set_visible(xlabel_visible)
                if getattr(axis, "_weighing_time_axis", False):
                    axis.tick_params(axis="x", labelbottom=labels_visible)
                for label, was_visible in tick_labels:
                    label.set_visible(was_visible)
            if suptitle is not None:
                suptitle.set_visible(suptitle_visible)
            figure.set_layout_engine(layout_engine)
            canvas.draw_idle()

    def _set_fonts(self, figure):
        for text in figure.findobj(match=lambda artist: hasattr(artist, "set_fontfamily")):
            text.set_fontfamily(self.font_name)

    def _selected(self, start, end):
        from matplotlib import dates as mdates

        self.range_selected.emit(
            mdates.num2date(start).timestamp(), mdates.num2date(end).timestamp()
        )

    def focus_time(self, timestamp):
        if self.figure is None or not self.payload or timestamp is None or self.main_axis is None:
            return
        for artist in self.cursor:
            artist.remove()
        self.cursor = [
            self.main_axis.axvline(
                datetime.fromtimestamp(timestamp), color="#cf7455", lw=1, ls="--"
            )
        ]
        self.canvas.draw_idle()

    def _pick(self, event):
        if not self.payload or self.tabs.currentIndex() != 0:
            return
        label = event.artist.get_text() if hasattr(event.artist, "get_text") else ""
        match = re.match(r"CH(\d+)", label)
        if match:
            self.channel_toggled.emit(int(match[1]))
