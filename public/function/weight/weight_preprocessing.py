"""Causal software tare and weighing filters. Raw sensor/Epoch rows stay intact."""

from __future__ import annotations

import configparser
import json
import math
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path
from statistics import median


CONFIG_TABLE = "Weight_preprocess_config_meta"
STATE_TABLE = "Weight_preprocess_state_meta"
SAMPLE_TABLE = "Weight_preprocess_samples_meta"
TARE_TABLE = "Weight_tare_history_meta"
STATUS_TEXT = {
    "waiting_tare": "等待稳定读数自动去皮", "unstable": "读数不稳定", "missing": "缺少有效读数",
    "before_tare": "去皮前数据", "ready": "有效", "empty": "空台", "increase": "增重干扰/可能补料",
    "large_drop": "大幅减重，待复核", "residual_load": "疑似垫料或残留负载，待复核",
    "body_shift": "体重突变/疑似附加载荷，待复核", "out_of_range": "超出有效体重范围",
    "tare": "已确认并记录基准", "auto_tare": "已自动建立基准",
    "auto_tare_correction": "已自动修正去皮基准", "stale": "当前轮次无有效读数",
}
DISPLAY_COLUMNS = (
    ("WM_raw_weight_num", "称重原始重量(g)"),
    ("processed_body_weight", "有效体重(g)"),
    ("food_preprocess_status", "进食处理状态"),
    ("water_preprocess_status", "饮水处理状态"),
    ("body_preprocess_status", "体重处理状态"),
)


@dataclass(frozen=True)
class WeightPreprocessConfig:
    enabled: bool = True
    stable_points: int = 5
    stable_seconds: float = 2.0
    food_stability_g: float = 0.05
    water_stability_g: float = 0.05
    body_stability_g: float = 0.20
    consumption_deadband_g: float = 0.05
    increase_tolerance_g: float = 0.10
    maximum_consumption_step_g: float = 2.0
    body_empty_tolerance_g: float = 0.20
    minimum_body_weight_g: float = 5.0
    maximum_body_weight_g: float = 80.0
    body_jump_g: float = 2.0
    maximum_sample_gap_seconds: float = 120.0
    candidate_max_age_seconds: float = 30.0
    auto_tare_startup_seconds: float = 60.0


def load_weight_preprocess_config(path=None):
    parser = configparser.ConfigParser(interpolation=None)
    parser.read(path or Path(__file__).resolve().parents[3] / "config/monitor_datas_config.ini", encoding="utf-8-sig")
    section = "WEIGHT_PREPROCESS"
    defaults = WeightPreprocessConfig()
    values = {}
    for name, default in asdict(defaults).items():
        getter = parser.getboolean if isinstance(default, bool) else parser.getint if isinstance(default, int) else parser.getfloat
        values[name] = getter(section, name, fallback=default)
    result = WeightPreprocessConfig(**values)
    if result.stable_points < 3 or result.stable_seconds < 0:
        raise ValueError("称重预处理至少需要3个稳定点，稳定时长不能为负")
    for name, value in asdict(result).items():
        if isinstance(value, float) and (not math.isfinite(value) or value < 0):
            raise ValueError(f"无效称重预处理参数：{name}")
    if result.maximum_body_weight_g <= result.minimum_body_weight_g:
        raise ValueError("最大体重必须大于最小体重")
    if result.minimum_body_weight_g <= result.body_empty_tolerance_g:
        raise ValueError("最小体重必须大于空台容差")
    if result.maximum_consumption_step_g <= result.consumption_deadband_g:
        raise ValueError("最大单次消耗量必须大于消耗死区")
    if min(result.body_jump_g, result.maximum_sample_gap_seconds, result.candidate_max_age_seconds) <= 0:
        raise ValueError("体重突变阈值、采样最大间隔和候选有效时长必须大于0")
    return result


def number(value):
    if value is None or isinstance(value, bool):
        return None
    try:
        result = float(value)
        return result if math.isfinite(result) else None
    except (ValueError, TypeError):
        return None


def timestamp(value):
    if isinstance(value, (int, float)):
        return number(value)
    if isinstance(value, datetime):
        return value.timestamp()
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()
    except (ValueError, TypeError):
        return None


def has_weight_preprocessing(connection):
    return connection.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (CONFIG_TABLE,)).fetchone() is not None


def _schema(connection, config):
    connection.execute(f'CREATE TABLE IF NOT EXISTS {CONFIG_TABLE} (id INTEGER PRIMARY KEY, config_json TEXT NOT NULL)')
    connection.execute(f'INSERT OR IGNORE INTO {CONFIG_TABLE} VALUES (1, ?)', (json.dumps(asdict(config)),))
    connection.execute(f'''CREATE TABLE IF NOT EXISTS {STATE_TABLE} (
        cage INTEGER NOT NULL, module TEXT NOT NULL, state_json TEXT NOT NULL, PRIMARY KEY(cage,module))''')
    connection.execute(f'''CREATE TABLE IF NOT EXISTS {SAMPLE_TABLE} (
        cage INTEGER NOT NULL, module TEXT NOT NULL, sample_key TEXT NOT NULL, sample_ts REAL NOT NULL,
        raw_weight REAL, filtered_weight REAL, net_weight REAL, cumulative_amount REAL,
        baseline_weight REAL, status TEXT NOT NULL, PRIMARY KEY(cage,module,sample_key))''')
    connection.execute(f'CREATE INDEX IF NOT EXISTS weight_preprocessed_time ON {SAMPLE_TABLE}(cage,module,sample_ts)')
    connection.execute(f'''CREATE TABLE IF NOT EXISTS {TARE_TABLE} (
        id INTEGER PRIMARY KEY, cage INTEGER NOT NULL, module TEXT NOT NULL, confirmed_at REAL NOT NULL,
        baseline_weight REAL NOT NULL, retained_consumption REAL NOT NULL,
        confirmation TEXT NOT NULL)''')


def stored_config(connection):
    row = connection.execute(f'SELECT config_json FROM {CONFIG_TABLE} WHERE id=1').fetchone()
    return WeightPreprocessConfig(**json.loads(row[0]))


def _state(connection, cage, module):
    row = connection.execute(f'SELECT state_json FROM {STATE_TABLE} WHERE cage=? AND module=?', (cage, module)).fetchone()
    return json.loads(row[0]) if row else {
        "window": [], "baseline": None, "last_weight": None, "total": 0.0,
        "last_ts": None, "tare_ts": None, "blocked": None, "last_body": None,
        "auto_tare_origin": None,
    }


def _save_state(connection, cage, module, state):
    connection.execute(f'INSERT OR REPLACE INTO {STATE_TABLE} VALUES (?,?,?)', (cage, module, json.dumps(state)))


def stable_candidate(state, module, config, now=None):
    window = state["window"]
    if len(window) < config.stable_points:
        return None
    if now is not None and now - window[-1][0] > config.candidate_max_age_seconds:
        return None
    if window[-1][0] - window[0][0] + 1e-6 < config.stable_seconds:
        return None
    values = [point[1] for point in window]
    tolerance = {"DWM": config.food_stability_g, "EM": config.water_stability_g, "WM": config.body_stability_g}[module]
    return float(median(values)) if max(values) - min(values) <= tolerance + 1e-9 else None


def _automatic_tare(state, module, candidate, sample_ts, reason):
    """Freeze a stable baseline; never clear previously measured consumption."""
    initial = state["baseline"] is None
    state.update(baseline=candidate, last_weight=candidate, tare_ts=sample_ts,
                 blocked=None, last_body=None)
    if initial:
        state["auto_tare_origin"] = sample_ts
    return {"filtered_weight": 0.0 if module == "WM" else candidate,
            "net_weight": 0.0, "cumulative_amount": None if module == "WM" else state["total"],
            "baseline_weight": candidate, "status": "auto_tare" if initial else "auto_tare_correction",
            "_tare_reason": reason}


def filter_sample(state, module, raw, sample_ts, config):
    """Establish each module's zero automatically, then filter causally."""
    raw = number(raw)
    previous_ts = state["last_ts"]
    state["last_ts"] = sample_ts
    result = {"raw_weight": raw, "filtered_weight": None, "net_weight": None,
              "cumulative_amount": None, "baseline_weight": state["baseline"], "status": "unstable"}
    if raw is None:
        state["window"] = []
        result["status"] = "missing"
        return result
    if state["tare_ts"] is not None and sample_ts <= state["tare_ts"]:
        result["status"] = "before_tare"
        return result
    if previous_ts is not None and sample_ts - previous_ts > config.maximum_sample_gap_seconds:
        state["window"] = []
    # Keep both the minimum point count and the configured duration. A fixed
    # five-point window at 0.2 s/sample would never reach a 2 s stable duration.
    window = state["window"] + [[sample_ts, raw]]
    drop = 0
    while len(window) - drop > config.stable_points and window[drop + 1][0] <= sample_ts - config.stable_seconds:
        drop += 1
    state["window"] = window[drop:]
    candidate = stable_candidate(state, module, config)
    if state["baseline"] is None:
        if candidate is not None:
            result.update(_automatic_tare(state, module, candidate, sample_ts, "automatic_stable_initial"))
            return result
        result["status"] = "waiting_tare"
        return result
    if candidate is None:
        return result
    baseline = state["baseline"]
    if module in {"DWM", "EM"}:
        difference = state["last_weight"] - candidate
        if difference < -config.increase_tolerance_g:
            result["status"] = "increase"
            return result
        if difference > config.maximum_consumption_step_g:
            # A mouse may be resting on the container when the experiment
            # starts. Correct a subsequent large unloading only during startup,
            # before any consumption has been accepted; do not keep re-zeroing
            # normal consumption, refills or later disturbances.
            origin = state.get("auto_tare_origin")
            if origin is not None and sample_ts - origin <= config.auto_tare_startup_seconds and state["total"] == 0:
                result.update(_automatic_tare(state, module, candidate, sample_ts, "automatic_startup_unload"))
                return result
            result["status"] = "large_drop"
            return result
        if difference > config.consumption_deadband_g:
            state["total"] = round(state["total"] + difference, 6)
            state["last_weight"] = candidate
        result.update(filtered_weight=state["last_weight"], net_weight=state["last_weight"] - baseline,
                      cumulative_amount=state["total"], status="ready")
    else:
        net = candidate - baseline
        if net < -config.body_empty_tolerance_g:
            # A stable reading below the initial platform baseline means that
            # baseline included an extra load. Lower it, never raise it merely
            # because a mouse/possible bedding is now resting on the platform.
            result.update(_automatic_tare(state, module, candidate, sample_ts, "automatic_lower_empty"))
            return result
        if abs(net) <= config.body_empty_tolerance_g:
            state["blocked"] = None
            result.update(filtered_weight=0.0, net_weight=0.0, status="empty")
        elif state["blocked"]:
            result["status"] = state["blocked"]
        elif abs(net) < config.minimum_body_weight_g:
            state["blocked"] = result["status"] = "residual_load"
        elif not config.minimum_body_weight_g <= net <= config.maximum_body_weight_g:
            result["status"] = "out_of_range"
        elif state["last_body"] is not None and abs(net - state["last_body"]) >= config.body_jump_g:
            state["blocked"] = result["status"] = "body_shift"
        else:
            state["last_body"] = net
            result.update(filtered_weight=round(net, 6), net_weight=round(net, 6), status="ready")
    return result


def _insert_sample(connection, cage, module, key, ts, result):
    fields = ("raw_weight", "filtered_weight", "net_weight", "cumulative_amount", "baseline_weight", "status")
    connection.execute(f'INSERT OR IGNORE INTO {SAMPLE_TABLE} VALUES (?,?,?,?,?,?,?,?,?,?)',
                       (cage, module, key, ts, *(result[field] for field in fields)))


def process_weight_message(connection, data, config=None):
    """Called within the storage transaction. No sensor/epoch record is rewritten."""
    module = data.get("module_name")
    if module not in {"DWM", "EM", "WM", "WeightBackfill"}:
        return
    config = config or load_weight_preprocess_config()
    if not config.enabled:
        return
    if module == "WeightBackfill":
        cage, module = int(data["cage_number"]), "WM"
        origin, interval = float(data["origin_time"]), float(data["sample_interval_seconds"])
        if interval <= 0:
            raise ValueError("Invalid weight sample interval")
        start = int(data["packet_tick"]) - len(data["values"])
        samples = [(origin + tick * interval, f"tick:{origin}:{tick}", value)
                   for tick, value in enumerate(data["values"], start=start) if tick >= 0]
    else:
        if data.get("table_name") != "monitor_data":
            return
        cage = int(data.get("mouse_cage_number", -1))
        if cage <= 0:
            return
        value = next((item.get("value") for item in data.get("data", []) if item.get("desc") == "重量测量值(g)"), None)
        # The existing 30-point assembler provides deduplicated sample times
        # through WeightBackfill; do not count overlapping raw packets again.
        if module == "WM" and (isinstance(value, (list, tuple)) or isinstance(value, str) and "," in value):
            return
        ts = timestamp(data.get("time"))
        if ts is None:
            return
        samples = [(ts, f"read:{ts}", value)]
    if not 1 <= cage <= 8:
        return
    _schema(connection, config)
    config = stored_config(connection)
    state = _state(connection, cage, module)
    for ts, key, value in samples:
        if state["last_ts"] is not None and ts <= state["last_ts"] + 1e-6:
            continue
        result = filter_sample(state, module, value, ts, config)
        reason = result.pop("_tare_reason", None)
        if reason:
            connection.execute(f'INSERT INTO {TARE_TABLE}(cage,module,confirmed_at,baseline_weight,retained_consumption,confirmation) VALUES (?,?,?,?,?,?)',
                               (cage, module, ts, state["baseline"], state["total"], reason))
        _insert_sample(connection, cage, module, key, ts, result)
    _save_state(connection, cage, module, state)


def project_weight_rows(connection, rows, table_name=None, fallback_cage=None):
    """Read-only projection used by both the table and the Excel exporter."""
    rows = [dict(row) for row in rows]
    if not has_weight_preprocessing(connection):
        return rows
    from public.function.weight.weight_series_formatter import format_weight_series_for_storage
    config = stored_config(connection)
    tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    for row in rows:
        cage = int(row.get("mouse_cage_number") or fallback_cage or 0)
        end = timestamp(row.get("epoch_end_time")) or timestamp(row.get("time"))
        start = timestamp(row.get("epoch_start_time"))
        row["_weight_preprocessed"] = True
        for module, key, status_key in (("DWM", "cumulative_food_amount", "food_preprocess_status"),
                                        ("EM", "cumulative_drinking_amount", "water_preprocess_status")):
            sample = None if end is None else connection.execute(
                f'SELECT cumulative_amount,status FROM {SAMPLE_TABLE} WHERE cage=? AND module=? AND sample_ts>=? AND sample_ts<=? ORDER BY sample_ts DESC LIMIT 1',
                (cage, module, start if start is not None else end - config.maximum_sample_gap_seconds, end + 1e-6)).fetchone()
            row[key] = sample[0] if sample else None
            row[status_key] = STATUS_TEXT.get(sample[1], sample[1]) if sample else STATUS_TEXT["stale"]
        raw = row.get("WM_weight_num")
        row["WM_raw_weight_num"] = raw
        window_start, window_end = row.get("_weight_start_time"), row.get("_weight_end_time")
        if window_start is None and table_name and "Weight_window_state_meta" in tables and row.get("id") is not None:
            window = connection.execute('SELECT start_time,end_time FROM Weight_window_state_meta WHERE epoch_table=? AND row_id=?',
                                        (table_name, row["id"])).fetchone()
            if window:
                window_start, window_end = window
        if isinstance(raw, str) and "," in raw and window_start is not None:
            samples = connection.execute(
                f'SELECT sample_ts,filtered_weight,status FROM {SAMPLE_TABLE} WHERE cage=? AND module=\'WM\' AND sample_ts>=? AND sample_ts<? AND sample_key NOT LIKE \'tare:%\' ORDER BY sample_ts',
                (cage, float(window_start) - 1e-6, float(window_end))).fetchall()
            by_index = {round(ts - float(window_start)): (value, status) for ts, value, status in samples}
            raw_values = raw.split(",")
            values = [by_index.get(index, (None, "missing"))[0] if number(value) is not None else None
                      for index, value in enumerate(raw_values)]
            row["WM_weight_num"] = format_weight_series_for_storage(values)
            row["processed_body_weight"] = values[-1] if values else None
            statuses = [status for _, _, status in samples]
        else:
            sample = None if end is None else connection.execute(
                f'SELECT filtered_weight,status FROM {SAMPLE_TABLE} WHERE cage=? AND module=\'WM\' AND sample_ts>=? AND sample_ts<=? ORDER BY sample_ts DESC LIMIT 1',
                (cage, start if start is not None else end - config.maximum_sample_gap_seconds, end + 1e-6)).fetchone()
            row["WM_weight_num"] = sample[0] if sample else None
            row["processed_body_weight"] = sample[0] if sample else None
            statuses = [sample[1]] if sample else []
        row["body_preprocess_status"] = STATUS_TEXT.get(statuses[-1], statuses[-1]) if statuses else STATUS_TEXT["stale"]
    return rows
