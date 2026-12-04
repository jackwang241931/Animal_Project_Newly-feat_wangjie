"""Per-experiment food/water baselines and initial-minus-current consumption."""

import math
import re


BASELINE_TABLE = "Consumption_baseline_meta"
WEIGHT_SOURCES = {"DWM_weight_num": "DWM", "EM_weight_num": "EM"}


def numeric_weight(value):
    if value is None or isinstance(value, bool):
        return None
    try:
        value = float(value)
    except (TypeError, ValueError):
        return None
    return value if math.isfinite(value) else None


def cage_number(value, fallback=None):
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError):
        return fallback


def cumulative_amount(initial, current):
    initial, current = numeric_weight(initial), numeric_weight(current)
    if initial is None or current is None:
        return None
    return round(max(0.0, initial - current), 6)


def _first_weight(connection, table, column, cage=None):
    columns = {row[1] for row in connection.execute(f'PRAGMA table_info("{table}")')}
    if column not in columns:
        return None
    where = f'"{column}" IS NOT NULL'
    params = ()
    if cage is not None:
        if "mouse_cage_number" not in columns:
            return None
        where += ' AND mouse_cage_number = ?'
        params = (cage,)
    order = '"time" ASC, rowid ASC' if "time" in columns else 'rowid ASC'
    stamp = '"time"' if "time" in columns else "NULL"
    for weight, sampled_at in connection.execute(
        f'SELECT "{column}", {stamp} FROM "{table}" WHERE {where} ORDER BY {order}', params
    ):
        weight = numeric_weight(weight)
        if weight is not None:
            return weight, sampled_at
    return None


def load_consumption_baselines(connection, cages=None):
    """Read fixed baselines; recover old experiments from their complete stored history."""
    from public.function.weight.weight_preprocessing import has_weight_preprocessing, STATE_TABLE
    if has_weight_preprocessing(connection):
        import json
        sources = {module: source for source, module in WEIGHT_SOURCES.items()}
        result = {}
        for cage, module, state_json in connection.execute(f'SELECT cage,module,state_json FROM {STATE_TABLE}'):
            state = json.loads(state_json)
            if module in sources and state["baseline"] is not None and (cages is None or cage in cages):
                result[(cage, sources[module])] = (state["baseline"], state["tare_ts"])
        return result
    tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    wanted = set(cages) if cages is not None else {
        int(match.group(1)) for table in tables
        if (match := re.fullmatch(r"(?:DWM_monitor_data|EM_monitor_data|Epoch_data)_cage_(\d+)", table))
    }
    if cages is None and "Epoch_data_all" in tables:
        columns = {row[1] for row in connection.execute('PRAGMA table_info("Epoch_data_all")')}
        if "mouse_cage_number" in columns:
            wanted.update(cage_number(row[0]) for row in connection.execute(
                'SELECT DISTINCT mouse_cage_number FROM Epoch_data_all'
            ))
    wanted.discard(None)
    result = {}
    if BASELINE_TABLE in tables:
        for cage, source, initial, sampled_at in connection.execute(
            f'SELECT cage_number, source_column, initial_weight, sampled_at FROM "{BASELINE_TABLE}"'
        ):
            if cage in wanted and source in WEIGHT_SOURCES and numeric_weight(initial) is not None:
                result[(cage, source)] = (float(initial), sampled_at)
    for cage in wanted:
        for source, module in WEIGHT_SOURCES.items():
            key = (cage, source)
            if key in result:
                continue
            candidates = (
                (f"{module}_monitor_data_cage_{cage}", "weight_num", None),
                (f"Epoch_data_cage_{cage}", source, None),
                ("Epoch_data_all", source, cage),
            )
            for table, column, row_cage in candidates:
                if table not in tables:
                    continue
                initial = _first_weight(connection, table, column, row_cage)
                if initial is not None:
                    result[key] = initial
                    break
    return result


def record_consumption_baseline(connection, cage, module):
    """Persist the first successful raw reading once, including after a process restart."""
    from public.function.weight.weight_preprocessing import load_weight_preprocess_config
    if load_weight_preprocess_config().enabled:
        # The acquisition preprocessor establishes a stable zero automatically
        # instead of freezing the first (possibly unstable/loaded) sample.
        return False
    source = next((source for source, name in WEIGHT_SOURCES.items() if name == module), None)
    if source is None:
        return False
    baseline = load_consumption_baselines(connection, [cage]).get((cage, source))
    if baseline is None:
        return False
    connection.execute(f'''CREATE TABLE IF NOT EXISTS "{BASELINE_TABLE}" (
        cage_number INTEGER NOT NULL,
        source_column TEXT NOT NULL,
        initial_weight REAL NOT NULL,
        sampled_at TEXT,
        PRIMARY KEY (cage_number, source_column)
    )''')
    connection.execute(
        f'INSERT OR IGNORE INTO "{BASELINE_TABLE}" VALUES (?, ?, ?, ?)',
        (cage, source, baseline[0], baseline[1]),
    )
    return True
