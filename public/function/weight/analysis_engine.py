"""Read-only weighing analysis. Derived rows live in a disposable SQLite cache.

No GUI, acquisition globals, device commands, or writes to source experiments.
Imported results are explicitly distinguished from independently recomputed data.
"""
from __future__ import annotations

import csv
import hashlib
import json
import math
import os
import re
import sqlite3
import tempfile
from collections import deque
from contextlib import closing
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime, timedelta
from pathlib import Path
from statistics import median
from uuid import uuid4
from .intake_processing import IntakePacketDecoder, StableIntakeFilter, LegacyIntakeProcessor, load_intake_filter_mode, storage_value, sample_values

VERSION = "weighing-analysis-4"
KINDS = ("weight", "food", "water")
LABELS = {"weight": "称重", "food": "饮食", "water": "饮水"}


def number(value):
    try:
        n = (
            float(value)
            if value is not None and not isinstance(value, bool)
            else math.nan
        )
        return n if math.isfinite(n) else None
    except (ValueError, TypeError):
        return None


def stamp(value):
    if isinstance(value, datetime):
        return value.timestamp()
    if isinstance(value, (float, int)):
        return number(value)
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()
    except (ValueError, TypeError, OverflowError):
        return None


def time_text(t):
    return (
        datetime.fromtimestamp(t).strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]
        if t is not None
        else "—"
    )


def channel(value):
    match = re.search(r"\d+", str(value))
    return int(match[0]) if match else 0


def sample_std(values):
    """Welford sample SD: stable for large offsets, cheap in 1 Hz hot loops."""
    center = m2 = 0.0
    for n, value in enumerate(values, 1):
        delta = value - center
        center += delta / n
        m2 += delta * (value - center)
    return math.sqrt(max(0.0, m2 / (len(values) - 1))) if len(values) > 1 else 0.0


@dataclass(frozen=True)
class AnalysisConfig:
    intake_filter_mode: str = field(default_factory=lambda: load_intake_filter_mode())
    legacy_stable_count: int = 3
    glitch_zero_thresh: float = 0.05
    food_threshold: float = 0.03
    water_threshold: float = 0.03
    stable_count: int = 5
    spill_g: float = 1.5
    water_spill_g: float = 2.0
    food_stability_g: float = 0.02
    water_stability_g: float = 0.02
    min_weight: float = 14.0
    max_weight: float = 45.0
    window_seconds: int = 10
    max_std: float = 0.15
    plateau_std: float = 0.12
    max_block_seconds: int = 300
    max_base_jump: float = 2.5
    outlier_g: float = 4.0
    gap_seconds: float = 120.0
    day_hour: int = 7
    night_hour: int = 19
    timing: str = "packet_end"

    def validate(self):
        if not all(
            math.isfinite(float(v)) for k, v in asdict(self).items() if k not in {"timing", "intake_filter_mode"}
        ):
            raise ValueError("参数必须是有限数值")
        if (
            min(
                self.food_threshold,
                self.water_threshold,
                self.glitch_zero_thresh,
                self.spill_g,
                self.water_spill_g,
                self.food_stability_g,
                self.water_stability_g,
                self.max_std,
                self.plateau_std,
                self.max_base_jump,
                self.outlier_g,
                self.gap_seconds,
            )
            <= 0
        ):
            raise ValueError("阈值和时间间隔必须大于零")
        if not 0 < self.min_weight < self.max_weight or self.stable_count < 3:
            raise ValueError("体重范围或稳定次数无效")
        if self.window_seconds < 5 or self.max_block_seconds < self.window_seconds:
            raise ValueError("体重窗口至少5秒，分块时长不得小于窗口")
        if not 0 <= self.day_hour < self.night_hour <= 23:
            raise ValueError("白天开始时间必须早于夜间开始时间")
        if self.timing not in {"packet_end", "previous_start"}:
            raise ValueError("未知时间对齐方式")
        if self.intake_filter_mode not in {"stable", "legacy"} or self.legacy_stable_count < 2:
            raise ValueError("饮食饮水模式必须为stable或legacy，原逻辑稳定次数至少2次")


class PacketUnpacker:
    """Clean a packet stream using the documented zero look-ahead-free rules."""

    def __init__(self, zero_threshold=0.05, timing="packet_end"):
        self.zero_threshold = zero_threshold
        self.timing = timing
        self.previous_tail = []
        self.previous_time = None

    @staticmethod
    def _values(raw):
        values = []
        for item in str(raw).split(","):
            item = item.strip()
            values.append(None if item.lower() in {"", "none", "nan"} else number(item))
        return values

    def push(self, acquired, raw):
        """Return (original index, aligned time, value, quality) for every raw point."""
        if acquired is None or raw is None:
            return []
        values = self._values(raw)
        if not values:
            return []

        previous_time = self.previous_time
        dt = acquired - previous_time if previous_time is not None else 30.0
        self.previous_time = acquired
        rows = {
            i: [acquired - (len(values) - 1) + i, value, "有效" if value is not None else "缺失"]
            for i, value in enumerate(values)
        }

        start = 0
        if self.previous_tail and len(values) >= len(self.previous_tail):
            count = len(self.previous_tail)
            pairs = zip(self.previous_tail, values[:count])
            differences = [
                abs(left - right)
                for left, right in pairs
                if left is not None and right is not None
            ]
            if len(differences) == count and all(x < 1e-6 for x in differences):
                start = count
                for i in range(count):
                    rows[i][2] = "跨轮重复，已剔除"

        zero_indices = [
            i for i in range(15, min(30, len(values))) if values[i] == 0.0
        ]
        clean = None
        next_tail = []
        if zero_indices:
            first_zero, last_zero = zero_indices[0], zero_indices[-1]
            left = values[first_zero - 1] if first_zero > 0 else None
            if left is not None and abs(left) > self.zero_threshold:
                clean = [
                    (i, values[i]) for i in range(start, first_zero)
                ] + [
                    (i, values[i]) for i in range(last_zero + 1, len(values))
                ]
                next_tail = values[last_zero + 1 :]
                for i in range(first_zero, last_zero + 1):
                    rows[i][2] = "通信空洞，已剔除"

        if clean is None:
            count = min(len(values), max(1, int(round(dt)))) if dt < 30.5 else len(values)
            stop = min(len(values), count)
            clean = [(i, values[i]) for i in range(start, stop)]
            for i in range(stop, len(values)):
                if rows[i][2] == "有效":
                    rows[i][2] = "超出轮次时间范围，未纳入"

        self.previous_tail = next_tail
        length = len(clean)
        if length:
            if self.timing == "previous_start" and previous_time is not None:
                base_time = previous_time + 1.0
            else:
                base_time = acquired - (length - 1)
            nonzero = [v for _, v in clean if v is not None and v != 0.0]
            center = median(nonzero) if nonzero else 0.0
            for j, (i, value) in enumerate(clean):
                t = base_time + j
                if value is None:
                    rows[i] = [t, value, "缺失"]
                elif value == 0.0 and abs(center) > self.zero_threshold:
                    rows[i] = [t, value, "通信零点，已剔除"]
                else:
                    rows[i] = [t, value, "有效"]

        return [(i, *rows[i]) for i in range(len(values))]


class IntakeProcessor:
    """Keep 30-point decoding while selecting the new or original analysis rules."""

    def __init__(self, threshold, config, emit, kind="food"):
        self.kind = kind
        self.filter_mode = config.intake_filter_mode
        if self.filter_mode == "legacy":
            self.processor = LegacyIntakeProcessor(threshold, replace(config, stable_count=config.legacy_stable_count), emit)
            if kind == "food":
                self.processor.limit = config.spill_g
            return
        self.processor = StableIntakeFilter(
            threshold, config.food_stability_g if kind == "food" else config.water_stability_g,
            config.stable_count, config.gap_seconds,
            config.spill_g if kind == "food" else config.water_spill_g,
            emit=lambda event: emit((*event[:-1],
                ("疑似洒料，待复核" if kind == "food" else "疑似洒水/漏水，待复核")
                if event[-1] == "大幅减重，待复核" else event[-1])),
        )

    def push(self, t, value, confirmed):
        if self.filter_mode == "legacy":
            if value is not None:
                self.processor.push(t, value, confirmed)
            floor = self.processor.floor
            return {
                "filtered_weight": floor if self.processor.active is None else None,
                "baseline_weight": floor,
                "net_weight": value - floor if value is not None and floor is not None else None,
                "cumulative_amount": self.processor.total,
                "status": "missing" if value is None else "waiting_tare" if floor is None else "unstable" if self.processor.active is not None else "ready",
            }
        return self.processor.push(t, value, confirmed)


class BodyProcessor:
    """Causal plateau/step tare, bounded cold-start buffer, low-variance windows."""

    def __init__(self, config, emit):
        self.c, self.emit = config, emit
        self.recent = deque(maxlen=15)
        self.pending = deque(maxlen=600)
        self.history = deque(maxlen=30)
        self.base = self.platform = self.previous_platform = None
        self.base_validated = False
        self.stable = 0
        self.stay = []
        self.pre_base = None
        self.last_t = None

    def push(self, t, v, confirmed):
        if self.last_t is not None and t - self.last_t > 1.6:
            # A packet boundary or a short removed communication hole is not
            # evidence that the animal left the scale. Reset only the local
            # plateau detector; keep the current stay block across the gap.
            self.recent.clear()
            self.stable = 0
            self.platform = None
            if t - self.last_t > self.c.gap_seconds:
                self.base = self.previous_platform = None
                self.stay.clear()
                self.pending.clear()
        self.last_t = t
        self.recent.append((t, v))
        vals = [x[1] for x in list(self.recent)[-5:]]
        stable = len(vals) == 5 and sample_std(vals) <= self.c.plateau_std
        self.stable = self.stable + 1 if stable else 0
        if not stable and self.platform is not None:
            self.previous_platform = self.platform
            self.platform = None
        if self.stable == 5:
            current = (t, median(vals))
            previous = self.previous_platform
            if previous and t - previous[0] <= 600:
                delta = current[1] - previous[1]
                if self.c.min_weight <= delta <= self.c.max_weight:
                    # An upward mouse-sized step confirms the previous
                    # plateau as empty when it is not a mouse-height load
                    # above the tracked baseline. This also permits negative
                    # zero drift to be followed on channels such as CH07.
                    if self.base is None or previous[1] <= self.base + self.c.max_base_jump:
                        if (
                            self.base is not None
                            and abs(previous[1] - self.base) <= self.c.max_base_jump
                        ):
                            self.base_validated = True
                        self._set_base(previous[1])
                elif -self.c.max_weight <= delta <= -self.c.min_weight:
                    new_base = current[1]
                    confirmed_empty = (
                        self.base is None
                        or new_base <= self.base + self.c.max_base_jump
                    )
                    if self.stay and confirmed_empty:
                        if (
                            self.base is not None
                            and abs(new_base - self.base) <= self.c.max_base_jump
                        ):
                            self.base_validated = True
                        usable = (
                            self.base is None
                            or abs(new_base - self.pre_base) <= self.c.max_base_jump
                        )
                        if usable:
                            self._finish(
                                confirmed,
                                (new_base + self.pre_base) / 2
                                if self.pre_base is not None
                                else new_base,
                            )
                    # A downward step confirms the current empty platform.
                    if confirmed_empty:
                        self._set_base(new_base)
            self.platform = current
            if self.base is not None and self.pending:
                pending = list(self.pending)
                self.pending.clear()
                for pt, pv in pending:
                    self._collect(pt, pv, confirmed)
        elif self.platform and stable:
            self.platform = (t, median(vals))
            if (
                self.base is not None
                and abs(median(vals) - self.base) <= self.c.max_base_jump
            ):
                self.base = median([x[1] for x in self.recent])
        if self.base is None:
            self.pending.append((t, v))
        else:
            self._collect(t, v, confirmed)

    def _set_base(self, candidate):
        if self.base is not None and abs(candidate - self.base) > self.c.max_base_jump:
            # A newly identified tare invalidates early weight estimates that
            # were calculated against the rejected zero point.
            self.history.clear()
            self.base_validated = False
        self.base = candidate

    def _collect(self, t, v, confirmed):
        net = v - self.base
        if self.c.min_weight <= net <= self.c.max_weight:
            if not self.stay:
                self.pre_base = self.base
            self.stay.append((t, v))
            if t - self.stay[0][0] >= self.c.max_block_seconds:
                self._finish(confirmed, self.pre_base)
        elif self.stay and self.stable >= 5:
            self._finish(confirmed, self.pre_base)

    def _finish(self, confirmed, base, status="有效"):
        block, self.stay = self.stay, []
        if len(block) < 5:
            return
        n = min(self.c.window_seconds, len(block))
        best = None
        for i in range(len(block) - n + 1):
            window = block[i : i + n]
            sd = sample_std([p[1] for p in window])
            if best is None or sd < best[0]:
                best = (sd, window)
        if best is None or best[0] > self.c.max_std:
            return
        sd, window = best
        w = median([p[1] for p in window])
        m = w - base
        if not self.c.min_weight <= m <= self.c.max_weight:
            return
        if status == "有效" and not self.base_validated:
            status = "初始基线待确认"
        if len(self.history) >= 5 and abs(m - median(self.history)) > self.c.outlier_g:
            status = "突变待复核"
        if status == "有效":
            self.history.append(m)
        self.emit(
            (window[0][0], confirmed, block[0][0], block[-1][0], w, base, m, sd, status)
        )


# Explicit aliases prevent accidentally reading a derived column as raw input.
ALIASES = {
    "ch": ("mouse_cage_number", "鼠笼号", "通道"),
    "seq": ("id", "序号"),
    "t": ("time", "获取时间"),
    "start": ("epoch_start_time", "轮次开始时间"),
    "end": ("epoch_end_time", "轮次结束时间"),
    "food": ("DWM_weight_num", "食物重量测量值(g)"),
    "water": ("EM_weight_num", "饮水重量测量值(g)"),
    "body": ("WM_raw_weight_num", "称重原始重量(g)", "处理前_称重原始重量30点(g)"),
    "legacy_body": ("processed_body_weight", "有效体重(g)", "处理前_有效体重(g)"),
}


def mapped(headers, values, sheet=""):
    d = dict(
        zip(
            (str(h).strip() for h in headers),
            [*values, *([None] * max(0, len(headers) - len(values)))],
        )
    )
    out = {
        k: next((d[a] for a in names if a in d), None) for k, names in ALIASES.items()
    }
    out["ch"] = channel(out["ch"]) or channel(sheet)
    out["comparison"] = {
        k: v
        for k, v in d.items()
        if (
            (
                k.startswith(("处理前_", "处理后_"))
                and k != "处理前_称重原始重量30点(g)"
            )
            or k in {"进食累积量(g)", "饮水累积量(g)", "进食处理状态", "饮水处理状态", "体重处理状态"}
        )
    }
    out["comparison"]["_intake"] = {
        "food_time": stamp(d.get("DWM_packet_time", d.get("食物采样包时间"))),
        "water_time": stamp(d.get("EM_packet_time", d.get("饮水采样包时间"))),
        "interval": number(d.get("intake_sample_interval_seconds", d.get("饮食饮水采样间隔(s)"))) or 1.0,
        "order": d.get("intake_points_order", d.get("饮食饮水采样点顺序")) or "oldest_first",
        "start_time": stamp(d.get("intake_started_at", d.get("饮食饮水实验开始时间"))),
    }
    # Use the measuring series only when the original series column is absent.
    out["raw_source"] = "原始称重序列"
    if not any(a in d for a in ALIASES["body"]):
        out["body"] = d.get("WM_weight_num", d.get("称重重量测量值(g)"))
        out["raw_source"] = "旧称重测量序列（原始列缺失）"
    return out


def source_rows(path, cancel=lambda: False, channels=None):
    """Stream raw workbooks or a stable read-only SQLite snapshot."""
    path = Path(path)
    if path.suffix.lower() == ".xlsx":
        from .analysis_xlsx import AnalysisWorkbook

        with AnalysisWorkbook(path, cancel) as book:
            for name in book.sheets:
                if not re.search(r"通道\s*[1-8]|cage_[1-8]", name, re.I):
                    continue
                if channels and channel(name) not in channels:
                    continue
                headers = None
                for i, row in enumerate(book.rows(name)):
                    if cancel():
                        raise InterruptedError()
                    if headers is None:
                        if "获取时间" in row or "time" in row:
                            headers = row
                        elif i > 20:
                            break
                        continue
                    p = mapped(headers, row, name)
                    if (not channels or p["ch"] in channels) and 1 <= p["ch"] <= 8 and stamp(p["t"]) is not None:
                        yield p
    else:
        with closing(
            sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=5)
        ) as origin:
            origin.execute("PRAGMA busy_timeout=5000")
            journal_mode = str(origin.execute("PRAGMA journal_mode").fetchone()[0]).lower()
            if journal_mode == "wal":
                # A WAL read transaction pins one consistent snapshot while the
                # acquisition writer continues committing. Stream only the Epoch
                # tables instead of backing up unrelated tables and large files.
                origin.execute("BEGIN")
                try:
                    yield from _database_rows_from_connection(origin, cancel, channels)
                finally:
                    origin.rollback()
            else:
                # Keep the safe backup path for databases that are not in WAL mode;
                # a long read transaction could otherwise delay their writer.
                with tempfile.TemporaryDirectory(prefix="weighing-source-") as directory:
                    snapshot = Path(directory) / "source.sqlite"

                    def check(status, remaining, total):
                        if cancel():
                            raise InterruptedError()

                    with closing(sqlite3.connect(snapshot)) as copy:
                        origin.backup(copy, pages=128, progress=check, sleep=0.01)
                    yield from _database_rows(snapshot, cancel, channels)


def _database_rows(path, cancel, channels=None):
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        yield from _database_rows_from_connection(db, cancel, channels)


def _database_rows_from_connection(db, cancel, channels=None):
    tables = [
        r[0]
        for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")
    ]
    selected = ["Epoch_data_all"] if "Epoch_data_all" in tables else [
        t for t in tables if re.fullmatch(r"Epoch_data_cage_[1-8]", t)
        and (not channels or channel(t) in channels)
    ]
    protocol = {"interval": 1.0, "order": "oldest_first"}
    if "Weight_preprocess_config_meta" in tables:
        saved = db.execute("SELECT config_json FROM Weight_preprocess_config_meta WHERE id=1").fetchone()
        if saved:
            config = json.loads(saved[0])
            protocol.update(interval=config.get("intake_sample_interval_seconds", 1.0),
                            order=config.get("intake_points_order", "oldest_first"))
    raw_sources = {}
    for table in tables:
        match = re.fullmatch(r"(DWM|EM)_monitor_data_cage_([1-8])", table)
        if not match or channels and int(match[2]) not in channels:
            continue
        if db.execute(f"SELECT 1 FROM {_quote(table)} WHERE weight_num IS NOT NULL LIMIT 1").fetchone():
            raw_sources[(int(match[2]), "food" if match[1] == "DWM" else "water")] = table
    for table in selected:
        headers = [row[1] for row in db.execute(f'PRAGMA table_info({_quote(table)})')]
        channel_column = next((name for name in ALIASES["ch"] if name in headers), None)
        sql = f'SELECT * FROM {_quote(table)}'
        args = []
        if channels and channel_column:
            sql += f' WHERE {_quote(channel_column)} IN ({",".join("?" for _ in channels)})'
            args.extend(sorted(channels))
        cur = db.execute(sql, args)
        try:
            headers = [c[0] for c in cur.description]
            for row in cur:
                if cancel():
                    raise InterruptedError()
                p = mapped(headers, row, table)
                if 1 <= p["ch"] <= 8 and stamp(p["t"]) is not None:
                    p["comparison"]["_intake"].update(protocol)
                    for kind in ("food", "water"):
                        if (p["ch"], kind) in raw_sources:
                            p[kind] = None
                    yield p
        finally:
            cur.close()
    # Sensor packet times precede Epoch aggregation. Read each raw stream once,
    # so shared Epoch/all-cage rows cannot double count a rolling buffer.
    for (cage, kind), table in sorted(raw_sources.items()):
        source_protocol = dict(protocol)
        if "Weight_preprocess_state_meta" in tables:
            saved = db.execute("SELECT state_json FROM Weight_preprocess_state_meta WHERE cage=? AND module=?",
                               (cage, "DWM" if kind == "food" else "EM")).fetchone()
            if saved:
                source_protocol["start_time"] = json.loads(saved[0]).get("packet_clock", {}).get("start_time")
        cursor = db.execute(f"SELECT * FROM {_quote(table)} ORDER BY time,rowid")
        headers = [column[0] for column in cursor.description]
        target = "DWM_weight_num" if kind == "food" else "EM_weight_num"
        headers = [target if name == "weight_num" else name for name in headers]
        try:
            for row in cursor:
                if cancel():
                    raise InterruptedError()
                packet = mapped(headers, row, table)
                packet["ch"] = cage
                if stamp(packet["t"]) is None:
                    continue
                packet["seq"] = f"{kind}:{packet['seq']}"
                packet["comparison"]["_intake"].update(source_protocol)
                yield packet
        finally:
            cursor.close()


def _quote(name):
    return '"' + name.replace('"', '""') + '"'


class AnalysisResult:
    def __init__(self, source, config):
        self.directory = tempfile.TemporaryDirectory(prefix="weighing-analysis-")
        self.db_path = str(Path(self.directory.name) / "analysis.sqlite")
        self.source, self.config = str(source), config
        self.mode = "原始数据重算（饮食饮水：" + ("原处理逻辑" if config.intake_filter_mode == "legacy" else "新滤波") + "）"
        self.bounds = (0.0, 0.0)
        self.count = 0
        self.source_parameters = []
        self.comparison_columns = []
        self.ready_kinds = set()
        self.ready_channels = set()
        self.ready_pairs = set()
        self.raw_loaded = True
        self.cache_hit = False

    def close(self):
        if self.directory is not None:
            self.directory.cleanup()

    def __del__(self):
        try:
            self.close()
        except OSError:
            pass

    def connect(self):
        db = sqlite3.connect(Path(self.db_path).as_uri() + "?mode=ro", uri=True)
        db.row_factory = sqlite3.Row
        return db

    def select(self, table, kind, channels, start, end, limit=None, offset=0):
        sql, args = self._query(table, kind, channels, start, end, limit, offset)
        with closing(self.connect()) as db:
            return [self._expand(table, dict(row)) for row in db.execute(sql, args)]

    @staticmethod
    def _expand(table, row):
        if table == "packets":
            row.update({key: value for key, value in json.loads(row.pop("comparison") or "{}").items()
                        if not key.startswith("_")})
        return row

    def stream(self, table, kind, channels, start, end):
        sql, args = self._query(table, kind, channels, start, end)
        with closing(self.connect()) as db:
            for row in db.execute(sql, args):
                yield self._expand(table, dict(row))

    @staticmethod
    def _query(table, kind, channels, start, end, limit=None, offset=0):
        if table not in {"packets", "samples", "events", "weights", "hourly"}:
            raise ValueError(table)
        cols = ",".join("?" for _ in channels)
        t = "t1" if table == "events" else "hour" if table == "hourly" else "t"
        if table == "hourly":
            clauses = [f"ch IN ({cols})", "hour<?", "hour+3600>?" ]
            args = [*channels, end, start]
        else:
            clauses = [f"ch IN ({cols})", f"{t}>=?", f"{t}<?"]
            args = [*channels, start, end]
        if table in {"samples", "events", "hourly"}:
            clauses.append("kind=?")
            args.append(kind)
        if table == "packets":
            column = {"food": "food", "water": "water", "weight": "body"}[kind]
            clauses.append(f"{column} IS NOT NULL")
        sql = f"SELECT * FROM {table} WHERE {' AND '.join(clauses)} ORDER BY {t},id"
        if limit is not None:
            sql += " LIMIT ? OFFSET ?"
            args += [limit, offset]
        return sql, args

    def page(self, table, kind, channels, start, end, page=0, size=100):
        # LIMIT queries do not materialize a million-row sample table in the GUI.
        rows = self.select(table, kind, channels, start, end, size + 1, page * size)
        return rows[:size], len(rows) > size

    def metadata(self):
        return {
            "source": self.source,
            "mode": self.mode,
            "algorithm": VERSION,
            "intake_filter_mode": self.config.intake_filter_mode,
            "parameters": asdict(self.config),
            "source_parameters": self.source_parameters,
            "parameters_role": "读取已有结果时，算法阈值以source_parameters为准；parameters仅控制本程序重算与展示",
            "local_timezone": str(datetime.now().astimezone().tzinfo),
            "records": self.count if self.raw_loaded else None,
            "start": time_text(self.bounds[0]),
            "end": time_text(self.bounds[1]),
            "ready_kinds": sorted(self.ready_kinds),
            "ready_channels": sorted(self.ready_channels),
            "ready_pairs": [list(pair) for pair in sorted(self.ready_pairs)],
            "raw_loaded": self.raw_loaded,
        }

    def export(
        self,
        destination,
        table,
        kind,
        channels,
        start,
        end,
        cancel=lambda: False,
        titles=None,
    ):
        # Publish only a complete CSV; provenance is a separate JSON sidecar.
        target = Path(destination)
        temp = target.with_name(target.name + ".partial")
        titles = titles or {}
        try:
            if target.suffix.lower() == ".xlsx":
                self._excel(temp, table, kind, channels, start, end, cancel, titles)
                temp.replace(target)
                self._export_meta(target, table, kind, channels, start, end)
                return
            with temp.open("w", newline="", encoding="utf-8-sig") as f:
                if table not in {"packets", "samples", "events", "weights", "hourly"}:
                    raise ValueError(table)
                with closing(self.connect()) as db:
                    fields = [r[1] for r in db.execute(f"PRAGMA table_info({table})")]
                if table == "packets":
                    fields.remove("comparison")
                    fields.extend(self.comparison_columns)
                writer = csv.DictWriter(f, fieldnames=fields)
                writer.writerow({key: titles.get(key, key) for key in fields})
                for row in self.stream(table, kind, channels, start, end):
                    if cancel():
                        raise InterruptedError()
                    for key in (
                        "t",
                        "acquired",
                        "t1",
                        "t2",
                        "confirmed",
                        "start",
                        "end",
                        "hour",
                    ):
                        if key in row:
                            row[key] = time_text(row[key])
                    writer.writerow(row)
            temp.replace(target)
            self._export_meta(target, table, kind, channels, start, end)
        finally:
            temp.unlink(missing_ok=True)

    def _export_meta(self, target, table, kind, channels, start, end):
        meta = self.metadata() | {
            "channels": channels,
            "range": [time_text(start), time_text(end)],
            "table": table,
            "kind": kind,
            "period_rule": "事件开始时刻归属，区间左闭右开",
        }
        target.with_suffix(target.suffix + ".json").write_text(
            json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8"
        )

    def _excel(self, temp, table, kind, channels, start, end, cancel, titles):
        from openpyxl import Workbook
        from openpyxl.cell import WriteOnlyCell
        from openpyxl.styles import Font, PatternFill

        book = Workbook(write_only=True)
        meta = book.create_sheet("分析说明")
        for key, value in self.metadata().items():
            meta.append(
                [
                    key,
                    json.dumps(value, ensure_ascii=False)
                    if isinstance(value, (dict, list))
                    else value,
                ]
            )
        with closing(self.connect()) as db:
            fields = [r[1] for r in db.execute(f"PRAGMA table_info({_quote(table)})")]
        if table == "packets":
            fields.remove("comparison")
            fields.extend(self.comparison_columns)
        sheet = None
        try:
            for i, row in enumerate(self.stream(table, kind, channels, start, end)):
                if cancel():
                    raise InterruptedError()
                if i % 1000000 == 0:
                    sheet = book.create_sheet("明细" + str(i // 1000000 + 1))
                    sheet.freeze_panes = "A2"
                    header = []
                    for key in fields:
                        cell = WriteOnlyCell(sheet, value=titles.get(key, key))
                        cell.font = Font(
                            name="Microsoft YaHei", bold=True, color="234C6F"
                        )
                        cell.fill = PatternFill("solid", fgColor="EAF1F8")
                        header.append(cell)
                    sheet.append(header)
                cells = []
                for key in fields:
                    value = row.get(key)
                    if (
                        key
                        in {"t", "hour", "acquired", "t1", "t2", "confirmed", "start", "end"}
                        and value is not None
                    ):
                        cell = WriteOnlyCell(sheet, value=datetime.fromtimestamp(value))
                        cell.number_format = "yyyy-mm-dd hh:mm:ss.000"
                        cells.append(cell)
                    else:
                        cells.append(value)
                sheet.append(cells)
            if sheet is None:
                sheet = book.create_sheet("明细1")
                sheet.append([titles.get(key, key) for key in fields])
            book.save(temp)
        finally:
            book.close()


def build_analysis(
    source,
    config=None,
    use_existing=True,
    cancel=lambda: False,
    progress=lambda s: None,
    *,
    kinds=None,
    channels=None,
    load_details=True,
    cache_dir=None,
    preview=lambda p: None,
):
    config = config or AnalysisConfig()
    config.validate()
    requested = set(KINDS if kinds is None else kinds)
    kinds = tuple(k for k in KINDS if k in requested)
    channels = tuple(sorted(set(range(1, 9) if channels is None else channels)))
    if not kinds:
        raise ValueError("请选择至少一种分析类型。")
    if not channels or any(ch not in range(1, 9) for ch in channels):
        raise ValueError("请选择有效通道。")
    if cancel():
        raise InterruptedError()
    revision = source_revision(source)
    cache = None
    if cache_dir is not None:
        try:
            cache = Path(cache_dir)
            cache.mkdir(parents=True, exist_ok=True)
        except OSError:
            cache = None
            progress("本机缓存暂不可用，本次继续分析。")
    cache_key = _digest(
        [
            "analysis-cache-7",
            revision,
            asdict(config),
            use_existing,
            kinds,
            channels,
            load_details,
        ]
    )
    target = cache / (cache_key + ".sqlite") if cache else None
    if target and target.is_file():
        cached = _cached_result(target, source, config)
        if cached is not None:
            if cancel():
                raise InterruptedError()
            progress("已载入本机保存的分析结果。")
            return cached
    result = AnalysisResult(source, config)
    try:
        _populate_analysis(
            result,
            source,
            config,
            use_existing,
            cancel,
            progress,
            kinds,
            channels,
            load_details,
            cache,
            revision,
            preview,
        )
        if cancel():
            raise InterruptedError()
        # Never publish a partial result or cache a source that changed mid-read.
        if target and revision == source_revision(source):
            _publish_result(result, target)
        return result
    except BaseException:
        # A partial result can already be visible in the UI. Keep its committed
        # channels alive while the page still holds a reference to it.
        if not result.ready_pairs:
            result.close()
        raise


def default_cache_directory():
    return (
        Path(os.environ.get("LOCALAPPDATA", tempfile.gettempdir()))
        / "DashenTech"
        / "analysis-cache-v4"
    )


def source_revision(source):
    path = Path(source).resolve()
    stat = path.stat()
    revision = [
        str(path),
        stat.st_size,
        stat.st_mtime_ns,
        str(datetime.now().astimezone().tzinfo),
    ]
    if path.suffix.lower() != ".xlsx":
        wal = Path(str(path) + "-wal")
        try:
            wal_stat = wal.stat()
            revision += [wal_stat.st_size, wal_stat.st_mtime_ns]
        except FileNotFoundError:
            revision += [None, None]
    return revision


def analysis_data_revision(source):
    """Cheap signature for the newest rows in tables used by analysis.

    The full source revision remains the correctness fallback because weight
    backfill can update an older row without changing the newest row IDs.
    """
    path = Path(source).resolve()
    if path.suffix.lower() == ".xlsx":
        return source_revision(path)
    with closing(
        sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=5)
    ) as db:
        db.execute("PRAGMA busy_timeout=5000")
        db.execute("BEGIN")
        try:
            tables = [
                row[0]
                for row in db.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                )
            ]
            selected = ["Epoch_data_all"] if "Epoch_data_all" in tables else [
                table for table in tables
                if re.fullmatch(r"Epoch_data_cage_[1-8]", table)
            ]
            selected.extend(table for table in tables if re.fullmatch(r"(?:DWM|EM)_monitor_data_cage_[1-8]", table))
            fields = ("weight_num",) + tuple(dict.fromkeys(
                name for aliases in ALIASES.values() for name in aliases
            ))
            signature = [str(path)]
            for table in selected:
                headers = {
                    row[1]
                    for row in db.execute(f"PRAGMA table_info({_quote(table)})")
                }
                columns = [name for name in fields if name in headers]
                projection = ",".join(_quote(name) for name in columns)
                if projection:
                    rows = db.execute(
                        f"SELECT {projection} FROM {_quote(table)} "
                        "ORDER BY rowid DESC LIMIT 2"
                    ).fetchall()
                else:
                    rows = db.execute(
                        f"SELECT rowid FROM {_quote(table)} "
                        "ORDER BY rowid DESC LIMIT 2"
                    ).fetchall()
                normalized_rows = [
                    tuple(None if value is None else str(value) for value in row)
                    for row in rows
                ]
                signature.append((table, columns, normalized_rows))
            return _digest(signature)
        finally:
            db.rollback()


def _digest(value):
    return hashlib.sha256(
        json.dumps(value, ensure_ascii=False, sort_keys=True).encode("utf-8")
    ).hexdigest()


def _state(result):
    return {
        key: sorted(value) if isinstance(value, set) else value
        for key, value in vars(result).items()
        if key
        in {
            "mode",
            "bounds",
            "count",
            "source_parameters",
            "comparison_columns",
            "ready_kinds",
            "ready_channels",
            "ready_pairs",
            "raw_loaded",
        }
    }


def _cached_result(path, source, config):
    try:
        with closing(
            sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
        ) as db:
            state = json.loads(
                db.execute(
                    "SELECT value FROM metadata WHERE key='cache_state'"
                ).fetchone()[0]
            )
        if (
            not {
                "mode",
                "bounds",
                "count",
                "source_parameters",
                "comparison_columns",
                "ready_kinds",
                "ready_channels",
                "raw_loaded",
            }
            <= state.keys()
        ):
            return None
        result = AnalysisResult(source, config)
        result.close()
        result.directory = None
        result.db_path = str(path.resolve())
        for key, value in state.items():
            setattr(
                result,
                key,
                set(value)
                if key == "ready_kinds" or key == "ready_channels"
                else tuple(value)
                if key == "bounds"
                else value,
            )
        result.ready_pairs = {
            tuple(pair)
            for pair in state.get(
                "ready_pairs",
                [
                    (kind, ch)
                    for kind in result.ready_kinds
                    for ch in result.ready_channels
                ],
            )
        }
        result.cache_hit = True
        return result
    except (OSError, sqlite3.Error, ValueError, TypeError, AttributeError, KeyError):
        return None


def _publish_result(result, target):
    partial = target.with_name(target.stem + "." + uuid4().hex + ".partial")
    try:
        # Copy before atomic replace, including when the cache lives on another disk.
        import shutil

        shutil.copyfile(result.db_path, partial)
        partial.replace(target)
        result.close()
        result.directory = None
        result.db_path = str(target.resolve())
    except OSError:
        pass  # Caching is optional; a complete temporary result is still usable.
    finally:
        partial.unlink(missing_ok=True)


def _create_schema(db):
    db.executescript(
        """
        CREATE TABLE packets(id INTEGER PRIMARY KEY,ch INT,seq TEXT,t REAL,start REAL,end REAL,food TEXT,water TEXT,body TEXT,legacy_body REAL,raw_source TEXT,comparison TEXT);
        CREATE TABLE samples(id INTEGER PRIMARY KEY,ch INT,kind TEXT,packet INT,seq TEXT,idx INT,t REAL,acquired REAL,raw REAL,w0 REAL,net REAL,status TEXT,time_source TEXT,filtered REAL);
        CREATE TABLE events(id INTEGER PRIMARY KEY,ch INT,kind TEXT,event_no INT,t1 REAL,t2 REAL,confirmed REAL,duration REAL,delay REAL,x REAL,y REAL,amount REAL,cumulative REAL,period TEXT,status TEXT);
        CREATE TABLE weights(id INTEGER PRIMARY KEY,ch INT,t REAL,confirmed REAL,delay REAL,start REAL,end REAL,w REAL,w0 REAL,weight REAL,sd REAL,status TEXT);
        CREATE TABLE hourly(id INTEGER PRIMARY KEY,ch INT,kind TEXT,hour REAL,period TEXT,value REAL,count INT);
        CREATE TABLE metadata(key TEXT PRIMARY KEY,value TEXT);
        """
    )


def _read_packets(result, source, db, cancel, progress, cache, revision, preview, channels):
    db.commit()
    target = (
        cache / ("raw-" + _digest(["raw-cache-4", revision, sorted(channels)]) + ".sqlite")
        if cache
        else None
    )
    if target and target.is_file():
        try:
            db.execute(
                "ATTACH DATABASE ? AS raw_store",
                (target.resolve().as_uri() + "?mode=ro",),
            )
            state = json.loads(
                db.execute(
                    "SELECT value FROM raw_store.metadata WHERE key='raw_state'"
                ).fetchone()[0]
            )
            db.execute("INSERT INTO packets SELECT * FROM raw_store.packets")
            db.commit()
            db.execute("DETACH DATABASE raw_store")
            result.comparison_columns = state["comparison_columns"]
            progress("已复用全部通道原始记录，开始称重、饮食、饮水分析…")
            _raw_preview(db, preview, channels)
            return
        except (sqlite3.Error, ValueError, TypeError, KeyError):
            db.rollback()
            try:
                db.execute("DETACH DATABASE raw_store")
            except sqlite3.Error:
                pass
            db.execute("DELETE FROM packets")
    progress("首次读取实验记录，后续将复用本机缓存…")
    per_channel_counts = {}
    for i, p in enumerate(source_rows(source, cancel, channels)):
        for key in p["comparison"]:
            if not key.startswith("_") and key not in result.comparison_columns:
                result.comparison_columns.append(key)
        db.execute(
            "INSERT INTO packets VALUES(NULL,?,?,?,?,?,?,?,?,?,?,?)",
            (
                p["ch"],
                str(p["seq"] or i + 1),
                stamp(p["t"]),
                stamp(p["start"]),
                stamp(p["end"]),
                storage_value(p["food"]),
                storage_value(p["water"]),
                str(p["body"]) if p["body"] is not None else None,
                number(p["legacy_body"]),
                p["raw_source"],
                json.dumps(p["comparison"], ensure_ascii=False, default=str),
            ),
        )
        per_channel_counts[p["ch"]] = per_channel_counts.get(p["ch"], 0) + 1
        if per_channel_counts[p["ch"]] in {1, 100}:
            _raw_preview(db, preview, tuple(sorted(per_channel_counts)))
        if i % 2000 == 0:
            progress(f"正在读取 CH{p['ch']:02d}：已读取 {i+1:,} 轮…")
    _raw_preview(db, preview, channels)
    if cancel():
        raise InterruptedError()
    db.commit()
    if target and revision == source_revision(source):
        partial = target.with_name(target.stem + "." + uuid4().hex + ".partial")
        try:
            db.execute("ATTACH DATABASE ? AS raw_store", (str(partial),))
            db.execute("CREATE TABLE raw_store.packets AS SELECT * FROM packets")
            db.execute(
                "CREATE TABLE raw_store.metadata(key TEXT PRIMARY KEY,value TEXT)"
            )
            db.execute(
                "INSERT INTO raw_store.metadata VALUES('raw_state',?)",
                (
                    json.dumps(
                        {"comparison_columns": result.comparison_columns},
                        ensure_ascii=False,
                    ),
                ),
            )
            db.commit()
            db.execute("DETACH DATABASE raw_store")
            if cancel():
                raise InterruptedError()
            partial.replace(target)
        except (OSError, sqlite3.Error):
            db.rollback()
            try:
                db.execute("DETACH DATABASE raw_store")
            except sqlite3.Error:
                pass
        finally:
            partial.unlink(missing_ok=True)


def _raw_preview(db, preview, channels):
    if not channels:
        return
    rows = []
    present_channels = []
    for ch in channels:
        cursor = db.execute(
            "SELECT * FROM packets WHERE ch=? ORDER BY t,id LIMIT 100", (ch,)
        )
        keys = [column[0] for column in cursor.description]
        channel_rows = [
            AnalysisResult._expand("packets", dict(zip(keys, row)))
            for row in cursor
        ]
        if channel_rows:
            present_channels.append(ch)
            rows.extend(channel_rows)
    preview({"table": "packets", "channels": present_channels, "rows": rows})


def _populate_analysis(
    result,
    source,
    config,
    use_existing,
    cancel,
    progress,
    kinds,
    channels,
    load_details,
    cache,
    revision,
    preview,
):
    with closing(sqlite3.connect(result.db_path, uri=True)) as db:
        _create_schema(db)
        imported = (
            _import_results(source, db, cancel, result.source_parameters, kinds, channels, config)
            if use_existing
            else set()
        )
        if imported & {"food", "water"}:
            recompute = _raw_intake_kinds(source, cancel) & set(kinds)
            if recompute:
                imported -= recompute
                for kind in recompute:
                    db.execute("DELETE FROM events WHERE kind=?", (kind,))
                    db.execute("DELETE FROM hourly WHERE kind=?", (kind,))
                supplied = db.execute("SELECT value FROM metadata WHERE key='source_hourly_kinds'").fetchone()
                if supplied:
                    db.execute("UPDATE metadata SET value=? WHERE key='source_hourly_kinds'",
                               (json.dumps(sorted(set(json.loads(supplied[0])) - recompute)),))
                db.execute("DELETE FROM metadata WHERE key='source_summary'")
                progress("检测到饮食/饮水原始30点，按新版稳定窗口重新分析…")
        if imported:
            result.mode = "附件已有结果：" + "、".join(
                LABELS[k] for k in kinds if k in imported
            )
            result.mode += "（未经本程序重算）" if set(kinds) <= imported else "（其余按原始数据重算）"
        if imported:
            result.ready_kinds = set(imported)
            result.ready_pairs = {(kind, ch) for kind in imported for ch in channels}
            db.commit()
            _refresh_bounds(result, db)
            result.ready_channels = {
                ch for ch in channels if all((kind, ch) in result.ready_pairs for kind in kinds)
            }
            preview({"table": "analysis_ready", "result": result})
        result.raw_loaded = load_details or not set(kinds) <= imported
        if result.raw_loaded:
            _read_packets(
                result, source, db, cancel, progress, cache, revision, preview, channels
            )
        # Index the packet lookup before the per-channel loop, not after eight scans.
        db.execute("CREATE INDEX packet_time ON packets(ch,t)")
        db.execute("CREATE INDEX IF NOT EXISTS sample_time ON samples(kind,ch,t)")
        db.execute("CREATE INDEX IF NOT EXISTS event_time ON events(kind,ch,t1)")
        db.execute("CREATE INDEX IF NOT EXISTS weight_time ON weights(ch,t)")
        db.execute("CREATE INDEX IF NOT EXISTS hourly_time ON hourly(kind,ch,hour)")
        db.commit()
        result.count = db.execute("SELECT COUNT(*) FROM packets").fetchone()[0]
        _refresh_bounds(result, db)
        if not result.count and not imported:
            raise ValueError("没有找到可识别的数据。支持原始实验数据库、通道记录表或含事件/体重明细的结果工作簿。")
        for ch in channels:
            if cancel():
                raise InterruptedError()
            progress(f"正在分析{'、'.join(LABELS[k] for k in kinds)}：CH{ch:02d}…")

            def event_writer(kind):
                event_no = 0

                def write(r):
                    nonlocal event_no
                    event_no += 1
                    t1, t2, confirmed, duration, x, y, amount, cumulative, status = r
                    delay = confirmed - t2 if confirmed is not None and t2 is not None else None
                    db.execute(
                        "INSERT INTO events VALUES(NULL,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        (
                            ch,
                            kind,
                            event_no,
                            t1,
                            t2,
                            confirmed,
                            duration,
                            delay,
                            x,
                            y,
                            amount,
                            cumulative,
                            _period_label(t1, config),
                            status,
                        ),
                    )

                return write

            def weight_writer(r):
                t, confirmed, start, end, w, w0, weight, sd, status = r
                delay = confirmed - t if confirmed is not None and t is not None else None
                db.execute(
                    "INSERT INTO weights VALUES(NULL,?,?,?,?,?,?,?,?,?,?,?)",
                    (ch, t, confirmed, delay, start, end, w, w0, weight, sd, status),
                )

            body = (
                BodyProcessor(
                    config,
                    weight_writer,
                )
                if "weight" in kinds and "weight" not in imported
                else None
            )
            intake = {
                k: IntakeProcessor(
                    getattr(config, k + "_threshold"), config, event_writer(k), k
                )
                for k in kinds
                if k in {"food", "water"} and k not in imported
            }
            unpackers = {
                "weight": PacketUnpacker(config.glitch_zero_thresh, config.timing)
            }
            for packet in db.execute(
                "SELECT * FROM packets WHERE ch=? ORDER BY t,id", (ch,)
            ):
                (
                    pid,
                    _,
                    seq,
                    acquired,
                    start,
                    end,
                    food,
                    water,
                    raw_body,
                    legacy,
                    raw_source,
                    comparison,
                ) = packet
                if cancel():
                    raise InterruptedError()
                for kind, raw in (
                    ("food", food),
                    ("water", water),
                    ("weight", raw_body),
                ):
                    if kind not in kinds:
                        continue
                    if raw is None:
                        continue
                    intake_meta = json.loads(comparison or "{}").get("_intake", {})
                    sample_acquired = (intake_meta.get(kind + "_time") or acquired) if kind != "weight" else acquired
                    arr = str(raw).split(",") if raw is not None else []
                    series = len(arr) > 1
                    if series:
                        if kind != "weight":
                            unpackers.setdefault(kind, IntakePacketDecoder(intake_meta.get("interval", 1.0), intake_meta.get("order", "oldest_first"), start_time=intake_meta.get("start_time")))
                        points = unpackers[kind].push(sample_acquired, raw)
                    elif raw is not None:
                        value = number(raw)
                        if kind != "weight":
                            unpackers.setdefault(kind, IntakePacketDecoder())
                            points = unpackers[kind].push(sample_acquired, raw)
                        else:
                            points = [(0, acquired, value, "有效" if value is not None else "缺失")]
                    else:
                        points = []
                    for index, t, v, status in points:
                        filtered = None
                        filtered_state = None
                        if kind in intake:
                            intake[kind].processor.sample_interval = unpackers[kind].interval if series else None
                        if v is not None and status == "有效" and kind not in imported:
                            if kind == "weight":
                                body.push(t, v, acquired)
                            else:
                                filtered_state = intake[kind].push(t, v, sample_acquired)
                        elif status == "缺失" and kind in intake:
                            filtered_state = intake[kind].push(t, None, sample_acquired)
                        if filtered_state is not None:
                            filtered = filtered_state["filtered_weight"]
                        w0 = (
                            body.base
                            if kind == "weight" and kind not in imported
                            else filtered_state["baseline_weight"] if filtered_state is not None else None
                        )
                        db.execute(
                            "INSERT INTO samples VALUES(NULL,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                            (
                                ch,
                                kind,
                                pid,
                                str(seq or ""),
                                index + 1,
                                t,
                                sample_acquired,
                                v,
                                w0,
                                v - w0 if v is not None and w0 is not None else None,
                                ({"unstable": "等待稳定确认", "waiting_tare": "等待稳定基准", "large_drop": "大幅减重，待复核", "increase": "增重待确认", "zero_fault": "零值突降，待复核"}.get(filtered_state["status"], status)
                                 if filtered_state is not None else status),
                                ("按采样间隔还原（饮食饮水）" if kind != "weight" else "软件推定：" + config.timing) if series else "轮次获取时间",
                                filtered,
                            ),
                        )
            # Unconfirmed tails deliberately remain uncounted, never fabricated events.
            _build_hourly(db, config, kinds, (ch,))
            result.ready_pairs.update((kind, ch) for kind in kinds)
            result.ready_kinds = set(kinds)
            if all((kind, ch) in result.ready_pairs for kind in kinds):
                result.ready_channels.add(ch)
            db.commit()
            _refresh_bounds(result, db)
            preview({"table": "analysis_ready", "channel": ch, "result": result})
        # Include reconstructed first-packet samples as well as all imported
        # event/weight records. 'Full experiment' must not silently lose a tail.
        bounds = db.execute(
            "SELECT MIN(t),MAX(t) FROM (SELECT MIN(t) t FROM packets UNION ALL SELECT MAX(t) FROM packets "
            "UNION ALL SELECT MIN(t) FROM samples UNION ALL SELECT MAX(t) FROM samples "
            "UNION ALL SELECT MIN(t1) FROM events UNION ALL SELECT MAX(t2) FROM events "
            "UNION ALL SELECT MIN(t) FROM weights UNION ALL SELECT MAX(t) FROM weights "
            "UNION ALL SELECT MIN(hour) FROM hourly UNION ALL SELECT MAX(hour)+3600 FROM hourly)"
        ).fetchone()
        result.bounds = (bounds[0] or 0.0, bounds[1] or 0.0)
        result.ready_kinds = set(kinds)
        result.ready_channels = set(channels)
        result.ready_pairs = {(kind, ch) for kind in kinds for ch in channels}
        # Record the source revision and processed bounds. These provenance
        # fields are not a cryptographic signature or a tamper-proof archive.
        p = Path(source)
        meta = result.metadata() | {
            "source_size": p.stat().st_size,
            "source_mtime_ns": p.stat().st_mtime_ns,
        }
        db.execute(
            "INSERT INTO metadata VALUES('analysis',?)",
            (json.dumps(meta, ensure_ascii=False),),
        )
        db.execute(
            "INSERT INTO metadata VALUES('cache_state',?)",
            (json.dumps(_state(result), ensure_ascii=False),),
        )
        db.commit()
    return result


def _raw_intake_kinds(source, cancel):
    """Existing event sheets must not bypass the new filter when raw series exist."""
    if Path(source).suffix.lower() != ".xlsx":
        return set()
    found = set()
    for packet in source_rows(source, cancel):
        for kind in ("food", "water"):
            if packet[kind] is not None and len(sample_values(packet[kind])) > 1:
                found.add(kind)
        if len(found) == 2:
            break
    return found


def _refresh_bounds(result, db):
    start, end = db.execute(
        "SELECT MIN(value),MAX(value) FROM ("
        "SELECT MIN(t) value FROM packets UNION ALL SELECT MAX(t) FROM packets "
        "UNION ALL SELECT MIN(t) FROM samples UNION ALL SELECT MAX(t) FROM samples "
        "UNION ALL SELECT MIN(t1) FROM events UNION ALL SELECT MAX(t2) FROM events "
        "UNION ALL SELECT MIN(t) FROM weights UNION ALL SELECT MAX(t) FROM weights "
        "UNION ALL SELECT MIN(hour) FROM hourly UNION ALL SELECT MAX(hour)+3600 FROM hourly)"
    ).fetchone()
    result.bounds = (start or 0.0, end or 0.0)


def _period_label(value, config):
    if value is None:
        return "未知"
    hour = datetime.fromtimestamp(value).hour
    if hour >= config.night_hour or hour < config.day_hour:
        return f"夜间({config.night_hour:02d}-{config.day_hour:02d})"
    return f"白天({config.day_hour:02d}-{config.night_hour:02d})"


def _sheet_stamp(value):
    # Excel serial dates are already converted by AnalysisWorkbook when styled
    # as dates. Handle unstyled serials too, which occur in exported hourly tabs.
    if isinstance(value, (int, float)) and 20000 <= value <= 80000:
        return (datetime(1899, 12, 30) + timedelta(days=float(value))).timestamp()
    return stamp(value)


def _build_hourly(db, config, kinds, channels=None):
    row = db.execute(
        "SELECT value FROM metadata WHERE key='source_hourly_kinds'"
    ).fetchone()
    supplied = set(json.loads(row[0])) if row else set()
    channels = tuple(sorted(set(range(1, 9) if channels is None else channels)))
    if not channels:
        return
    marks = ",".join("?" for _ in channels)
    for kind in kinds:
        if kind in supplied:
            continue
        db.execute(
            f"DELETE FROM hourly WHERE kind=? AND ch IN ({marks})",
            (kind, *channels),
        )
        if kind in {"food", "water"}:
            grouped = {}
            for ch, t1, amount, period in db.execute(
                f"SELECT ch,t1,amount,period FROM events WHERE kind=? AND ch IN ({marks}) "
                "AND status='有效' AND amount IS NOT NULL ORDER BY ch,t1",
                (kind, *channels),
            ):
                if t1 is None:
                    continue
                hour = datetime.fromtimestamp(t1).replace(
                    minute=0, second=0, microsecond=0
                )
                key = (ch, hour.timestamp())
                entry = grouped.setdefault(key, [0.0, 0, period])
                entry[0] += amount
                entry[1] += 1
            db.executemany(
                "INSERT INTO hourly(ch,kind,hour,period,value,count) VALUES(?,?,?,?,?,?)",
                [
                    (ch, kind, hour, period or _period_label(hour, config), value, count)
                    for (ch, hour), (value, count, period) in grouped.items()
                ],
            )
        elif kind == "weight":
            rows = db.execute(
                f"SELECT ch,strftime('%Y-%m-%d %H:00:00',t,'unixepoch','localtime'),"
                "COUNT(*),AVG(weight) FROM weights WHERE status='有效' AND weight IS NOT NULL "
                f"AND ch IN ({marks}) GROUP BY ch,2 ORDER BY ch,2",
                channels,
            )
            values = []
            for ch, hour_text, count, avg_weight in rows:
                hour = datetime.strptime(hour_text, "%Y-%m-%d %H:%M:%S").timestamp()
                values.append(
                    (ch, kind, hour, _period_label(hour, config), avg_weight, count)
                )
            db.executemany(
                "INSERT INTO hourly(ch,kind,hour,period,value,count) VALUES(?,?,?,?,?,?)",
                values,
            )


def _import_results(source, db, cancel, source_parameters, kinds=KINDS, channels=None, config=None):
    if Path(source).suffix.lower() != ".xlsx":
        return set()
    from .analysis_xlsx import AnalysisWorkbook

    book = AnalysisWorkbook(source, cancel)
    imported = set()
    event_numbers = {}
    try:
        if "参数与方法说明" in book.sheets:
            source_parameters.extend([list(r) for r in book.rows("参数与方法说明")])
        if "总览汇总" in book.sheets:
            rows = iter(book.rows("总览汇总"))
            headers = next((r for r in rows if r and r[0] == "通道"), None)
            summaries = {}
            if headers:
                for row in rows:
                    if cancel():
                        raise InterruptedError()
                    data = dict(zip(headers, row))
                    ch = channel(data.get("通道"))
                    if 1 <= ch <= 8 and (not channels or ch in channels):
                        summaries[str(ch)] = data
            if summaries:
                db.execute(
                    "INSERT OR REPLACE INTO metadata VALUES('source_summary',?)",
                    (json.dumps(summaries, ensure_ascii=False, default=str),),
                )
        if "分小时汇总" in book.sheets:
            rows = iter(book.rows("分小时汇总"))
            headers = next((r for r in rows if r and r[0] == "小时时段"), None)
            if headers:
                columns = []
                supplied = set()
                for name in headers[2:]:
                    match = re.fullmatch(r"通道\s*(\d+)_(进食|饮水|体重)\(g\)", str(name or ""))
                    if not match:
                        continue
                    ch = int(match.group(1))
                    kind = {"进食": "food", "饮水": "water", "体重": "weight"}[match.group(2)]
                    columns.append((name, ch, kind))
                    supplied.add(kind)
                for row in rows:
                    if cancel():
                        raise InterruptedError()
                    data = dict(zip(headers, row))
                    hour = _sheet_stamp(data.get("小时时段"))
                    if hour is None:
                        continue
                    period = str(data.get("昼夜时段") or "未知")
                    for name, ch, kind in columns:
                        if channels and ch not in channels:
                            continue
                        value = number(data.get(name))
                        if value is not None:
                            db.execute(
                                "INSERT OR REPLACE INTO hourly(ch,kind,hour,period,value,count) "
                                "VALUES(?,?,?,?,?,NULL)",
                                (ch, kind, hour, period, value),
                            )
                db.execute(
                    "INSERT OR REPLACE INTO metadata VALUES('source_hourly_kinds',?)",
                    (json.dumps(sorted(supplied)),),
                )
        for kind, name in (
            ("food", "饮食事件明细"),
            ("water", "饮水事件明细"),
            ("weight", "有效体重明细"),
        ):
            if name not in book.sheets or kind not in kinds:
                continue
            rows = book.rows(name)
            headers = next(rows, ())
            if not headers or headers[0] != "通道":
                continue
            imported.add(kind)
            for row in rows:
                if cancel():
                    raise InterruptedError()
                d = dict(zip(headers, row))
                ch = channel(d.get("通道"))
                if not 1 <= ch <= 8 or channels and ch not in channels:
                    continue
                if kind == "weight":
                    t = stamp(d.get("体重时间戳"))
                    confirmed = stamp(d.get("出数时刻"))
                    if t is not None:
                        delay = number(d.get("实时延迟(s)"))
                        if delay is None and confirmed is not None:
                            delay = confirmed - t
                        db.execute(
                            "INSERT INTO weights VALUES(NULL,?,?,?,?,?,?,?,?,?,?,?)",
                            (
                                ch,
                                t,
                                confirmed,
                                delay,
                                None,
                                None,
                                number(d.get("原始平台值w(g)")),
                                number(d.get("动态空盘基准w0(g)")),
                                number(d.get("净体重(g)")),
                                number(d.get("最优窗口标准差(g)")),
                                str(d.get("质控状态") or "待复核"),
                            ),
                        )
                else:
                    t1, t2 = stamp(d.get("开始时间t1")), stamp(d.get("结束时间t2"))
                    if t1 is None or t2 is None:
                        continue
                    note = str(d.get("质控备注") or "待复核")
                    status = "有效" if note in {"正常", "有效"} else note
                    event_no = number(d.get("事件序号"))
                    key = (ch, kind)
                    event_numbers[key] = max(event_numbers.get(key, 0), int(event_no or 0))
                    if event_no is None:
                        event_numbers[key] += 1
                        event_no = event_numbers[key]
                    delay = number(d.get("确认延迟(s)"))
                    confirmed = stamp(d.get("确认出数时刻"))
                    if delay is None and confirmed is not None:
                        delay = confirmed - t2
                    period = str(d.get("时段") or _period_label(t1, config or AnalysisConfig()))
                    db.execute(
                        "INSERT INTO events VALUES(NULL,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        (
                            ch,
                            kind,
                            int(event_no),
                            t1,
                            t2,
                            confirmed,
                            number(d.get("单段时长(s)")),
                            delay,
                            number(d.get("前锚定基线x(g)")),
                            number(d.get("结束稳态值y(g)")),
                            number(d.get("单段消耗量(g)")),
                            number(d.get("累计消耗量(g)")),
                            period,
                            status,
                        ),
                    )
    finally:
        book.close()
    return imported
