"""Shared causal food/water packet decoding and stable-platform filtering."""

from __future__ import annotations

import json
import math
import configparser
from pathlib import Path
from statistics import median


def load_intake_filter_mode(path=None):
    """One switch for processing only; packet collection has its own settings."""
    parser = configparser.ConfigParser(interpolation=None)
    parser.read(path or Path(__file__).resolve().parents[3] / "config/monitor_datas_config.ini", encoding="utf-8-sig")
    mode = parser.get("INTAKE_PROCESSING", "filter_mode", fallback="stable").strip().lower()
    if mode not in {"stable", "legacy"}:
        raise ValueError("饮食饮水 filter_mode 仅支持 stable（新滤波）或 legacy（原处理逻辑）")
    return mode


def load_intake_protocol(path=None):
    parser = configparser.ConfigParser(interpolation=None)
    parser.read(path or Path(__file__).resolve().parents[3] / "config/monitor_datas_config.ini", encoding="utf-8-sig")
    section = "INTAKE_PROTOCOL"
    result = {
        "read_30_points": parser.getboolean(section, "read_30_points", fallback=True),
        "sample_interval_seconds": parser.getfloat(section, "sample_interval_seconds", fallback=1.0),
        "points_order": parser.get(section, "points_order", fallback=parser.get("WEIGHT_PROTOCOL", "points_order", fallback="oldest_first")),
        "zero_padded_tail": parser.getboolean(section, "zero_padded_tail", fallback=False),
    }
    if not math.isfinite(result["sample_interval_seconds"]) or result["sample_interval_seconds"] <= 0:
        raise ValueError("饮食饮水采样间隔必须大于零")
    if result["points_order"] not in {"oldest_first", "newest_first"}:
        raise ValueError("未知饮食饮水采样点顺序")
    return result


def finite(value):
    try:
        result = float(value) if value is not None and not isinstance(value, bool) else math.nan
        return result if math.isfinite(result) else None
    except (ValueError, TypeError, OverflowError):
        return None


def sample_values(raw):
    if isinstance(raw, (list, tuple)):
        return [finite(value) for value in raw]
    if isinstance(raw, str):
        text = raw.strip()
        if text.startswith("["):
            try:
                values = json.loads(text)
                if isinstance(values, list):
                    return [finite(value) for value in values]
            except (ValueError, TypeError):
                pass
        if "," in text:
            return [finite(value.strip()) for value in text.split(",")]
    return [finite(raw)]


def storage_value(raw):
    """Keep every supplied point, including missing points; never pad with zeros."""
    values = sample_values(raw)
    if len(values) == 1:
        return values[0]
    return ",".join("None" if value is None else format(value, ".12g") for value in values)


class IntakePacketDecoder:
    """Decode latest-N rolling buffers on a fixed clock, with a persisted watermark."""

    def __init__(self, interval=1.0, points_order="oldest_first", state=None, start_time=None):
        if not math.isfinite(interval) or interval <= 0:
            raise ValueError("饮食饮水采样间隔必须大于零")
        if points_order not in {"oldest_first", "newest_first"}:
            raise ValueError("未知饮食饮水采样点顺序")
        self.interval, self.points_order = interval, points_order
        self.state = state if state is not None else {}
        if start_time is not None:
            self.state.setdefault("start_time", start_time)

    def push(self, acquired, raw):
        values = sample_values(raw)
        if len(values) > 1 and self.points_order == "newest_first":
            values.reverse()
        if len(values) == 1:
            end = acquired
        else:
            origin = self.state.setdefault("origin", acquired)
            end = origin + round((acquired - origin) / self.interval) * self.interval
        previous = self.state.get("last_time")
        rows = []
        for index, value in enumerate(values):
            sampled = end - (len(values) - 1 - index) * self.interval
            status = "缺失" if value is None else "有效"
            if previous is not None and sampled <= previous + 1e-6:
                status = "跨包重复，已剔除"
            if self.state.get("start_time") is not None and sampled < self.state["start_time"] - 1e-6:
                status = "实验开始前，未纳入"
            rows.append((index, sampled, value, status))
        if previous is None or end > previous:
            self.state["last_time"] = end
        return rows


class StableIntakeFilter:
    """Confirm decreases between stable medians, retaining state across packets.

    A short spike cannot establish a new level. Increases remain unconfirmed
    loads until explicitly acknowledged as a refill; they never raise the floor
    merely because an animal rests on a trough. Only valid decreases add intake.
    """

    def __init__(self, threshold=0.03, tolerance=0.02, points=5,
                 gap_seconds=120.0, maximum_drop=1.5, state=None, emit=None,
                 sample_interval=1.0):
        parameters = (threshold, tolerance, gap_seconds, maximum_drop) + (() if sample_interval is None else (sample_interval,))
        if points < 3 or any(not math.isfinite(value) or value <= 0 for value in parameters):
            raise ValueError("饮食饮水滤波窗口至少3点，阈值必须大于零")
        self.threshold, self.tolerance, self.points = threshold, tolerance, int(points)
        self.gap_seconds, self.maximum_drop = gap_seconds, maximum_drop
        self.sample_interval = sample_interval
        self.state = state if state is not None else {}
        for key, value in {"window": [], "baseline": None, "total": 0.0,
                           "last_t": None, "active": None, "reported_rise": False,
                           "reported_zero": False}.items():
            self.state.setdefault(key, value)
        self.emit = emit or (lambda event: None)

    def confirm_refill(self):
        window = self.state["window"]
        if len(window) < self.points:
            return False
        values = [point[1] for point in window]
        if max(values) - min(values) > self.tolerance + 1e-9:
            return False
        self.state.update(baseline=median(values), active=None, reported_rise=False)
        return True

    def push(self, sampled, value, confirmed):
        state = self.state
        before = state["baseline"]
        result = {"filtered_weight": None, "net_weight": None,
                  "baseline_weight": before, "cumulative_amount": state["total"],
                  "status": "unstable"}
        previous = state["last_t"]
        if previous is not None and sampled <= previous + 1e-6:
            result["status"] = "duplicate"
            return result
        if previous is not None and sampled - previous > self.gap_seconds:
            state.update(window=[], baseline=None, active=None, reported_rise=False)
        elif previous is not None and self.sample_interval is not None and sampled - previous > self.sample_interval * 1.6:
            state["window"] = []
        state["last_t"] = sampled
        value = finite(value)
        if value is None:
            state["window"] = []
            result["status"] = "missing"
            return result
        # Keep physical gaps: a later reading cannot complete an old stable run.
        state["window"] = (state["window"] + [[sampled, value]])[-self.points:]
        baseline = state["baseline"]
        if baseline is not None and abs(value - baseline) >= self.threshold - 1e-9:
            if state["active"] is None:
                state["active"] = sampled
        window = state["window"]
        if len(window) < self.points or max(p[1] for p in window) - min(p[1] for p in window) > self.tolerance + 1e-9:
            result["status"] = "waiting_tare" if baseline is None else "unstable"
            return result
        level = float(median(p[1] for p in window))
        if baseline is None:
            state.update(baseline=level, active=None, reported_rise=False)
            result.update(filtered_weight=level, net_weight=0.0, baseline_weight=level, status="auto_tare")
            return result
        drop = baseline - level
        result.update(filtered_weight=level, net_weight=level - baseline, baseline_weight=baseline, status="ready")
        if level == 0.0 and baseline > self.maximum_drop:
            # A loaded container suddenly reporting exact zero may be a device
            # hole or removal. Keep the last confirmed level for recovery.
            if not state["reported_zero"]:
                self._event(window, confirmed, level, "零值突降，待复核", 0.0)
                state["reported_zero"] = True
            result.update(filtered_weight=None, net_weight=None, status="zero_fault")
            return result
        state["reported_zero"] = False
        if drop >= self.threshold - 1e-9:
            status = "有效" if drop <= self.maximum_drop + 1e-9 else "大幅减重，待复核"
            if status == "有效":
                state["total"] = round(state["total"] + drop, 9)
            self._event(window, confirmed, level, status, drop)
            # An excluded large drop still starts a new segment, so it cannot
            # be counted repeatedly or hide later small decreases forever.
            state.update(baseline=level, active=None, reported_rise=False)
            result.update(cumulative_amount=state["total"], status="ready" if status == "有效" else "large_drop")
        elif drop <= -self.threshold + 1e-9:
            result["status"] = "increase"
            if not state["reported_rise"]:
                self._event(window, confirmed, level, "增重待确认", 0.0)
                state["reported_rise"] = True
        else:
            if state["active"] is not None:
                self._event(window, confirmed, level, "轻微触碰/已恢复", 0.0)
            state.update(active=None, reported_rise=False)
        return result

    def _event(self, window, confirmed, level, status, amount):
        start = self.state["active"]
        start = window[0][0] if start is None else start
        end = max(start, window[0][0])
        self.emit((start, end, confirmed, max(0.0, end - start),
                   self.state["baseline"], level, max(0.0, amount), self.state["total"], status))


class LegacyIntakeProcessor:
    """Anchored baseline: stable positive loads never raise the food/water floor."""

    def __init__(self, threshold, config, emit):
        self.threshold, self.config, self.emit = threshold, config, emit
        self.floor = self.last = self.last_t = None
        self.stable = 0
        self.active = self.candidate = None
        self.total = 0.0

    def push(self, t, value, confirmed):
        if self.last_t is not None and t - self.last_t > self.config.gap_seconds:
            if self.active is not None:
                self._event(t, confirmed, value, "断连截断", 0.0)
            self.floor = self.last = self.active = self.candidate = None
            self.stable = 0
        stable = (
            self.last is not None and abs(value - self.last) <= self.threshold + 1e-9
        )
        self.last, self.last_t = value, t
        if self.floor is None:
            self.stable = self.stable + 1 if stable else 0
            if self.stable >= self.config.stable_count:
                self.floor = value
            return
        if self.active is None:
            if stable and abs(value - self.floor) < self.threshold - 1e-9:
                return
            self.active, self.candidate, self.stable = t, None, 0
            return
        if not stable:
            self.stable, self.candidate = 0, None
            return
        if self.candidate is None:
            self.candidate = (t, value)
        self.stable += 1
        if self.stable < self.config.stable_count:
            return
        end, y = self.candidate
        amount = self.floor - y
        status = (
            "有效"
            if amount >= self.threshold - 1e-9
            else "轻微触碰"
            if amount > 0
            else "增重忽略"
        )
        # Food spill exclusion is passed by the caller as a kind-specific limit.
        limit = getattr(self, "limit", math.inf)
        if amount > limit:
            status = "疑似洒料，待复核"
        if status == "有效":
            self.total += amount
        self._event(end, confirmed, y, status, amount)
        if amount >= self.threshold - 1e-9:
            self.floor = y
        self.active = self.candidate = None
        self.stable = 0

    def _event(self, end, confirmed, y, status, amount):
        self.emit(
            (
                self.active,
                end,
                confirmed,
                max(0.0, end - self.active),
                self.floor,
                y,
                max(0.0, amount),
                self.total,
                status,
            )
        )
