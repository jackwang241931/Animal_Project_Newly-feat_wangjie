"""Presentation units for Epoch tables; stored metabolism values remain in L/min."""

import math

from public.util.consumption import cage_number, cumulative_amount


L_MIN_TO_ML_HR = 60_000.0
OXYGEN_DIFFERENCE_TITLE = "氧浓度差（pp）"
OXYGEN_DIFFERENCE_TOOLTIP = "参考气干基氧浓度－样本干基氧浓度；pp 表示百分点。"
SENSOR_STATUS_TITLE = "传感器状态"
EPOCH_DISPLAY_TITLES = {
    "oxygen_consumption_num": OXYGEN_DIFFERENCE_TITLE,
    "UGC_flow_num_1": SENSOR_STATUS_TITLE,
}
FLOW_DISPLAY_TITLES = {
    "vo2_consumption": "VO2氧耗量(mL/hr)",
    "vco2_production": "VCO2二氧化碳产生量(mL/hr)",
}
CUMULATIVE_DISPLAY_COLUMNS = (
    ("cumulative_food_amount", "进食累积量(g)", "DWM_weight_num"),
    ("cumulative_drinking_amount", "饮水累积量(g)", "EM_weight_num"),
)
CUMULATIVE_DISPLAY_TITLES = {title for _key, title, _source in CUMULATIVE_DISPLAY_COLUMNS}
EPOCH_PREPROCESS_HIDDEN_COLUMNS = {
    "DWM_packet_time", "EM_packet_time", "intake_sample_interval_seconds",
    "intake_points_order", "intake_started_at", "intake_filter_mode",
    "processed_food_weight", "processed_water_weight", "processed_body_weight",
}
M1_HIDDEN_COLUMNS = {"m1_gas_frame", "M1原始气体报文", "m1_flow_target", "M1目标流量(mL/min)"}


def visible_epoch_columns(columns):
    """Keep protocol metadata out of the table and group the two weighing columns."""
    from public.function.weight.weight_preprocessing import DISPLAY_COLUMNS
    aliases = {title: key for key, title in DISPLAY_COLUMNS}
    aliases["称重重量测量值(g)"] = "WM_weight_num"
    columns = [key for key in columns
               if key not in M1_HIDDEN_COLUMNS and aliases.get(key, key) not in EPOCH_PREPROCESS_HIDDEN_COLUMNS]
    raw = next((key for key in columns if aliases.get(key, key) == "WM_raw_weight_num"), None)
    measured = next((key for key in columns if aliases.get(key, key) == "WM_weight_num"), None)
    if raw is not None and measured is not None:
        columns.remove(raw)
        columns.insert(columns.index(measured) + 1, raw)
    return columns


def flow_display_value(value, source_title=""):
    """Convert a stored L/min sample once; preserve missing and negative values."""
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(number):
        return None
    factor = 1.0 if "ml/hr" in str(source_title).casefold().replace(" ", "") else L_MIN_TO_ML_HR
    return number * factor


def sensor_status_display_value(value):
    """Display both legacy UGC codes and stored status text consistently."""
    normalized = str(value).strip().casefold()
    if normalized in {"1", "1.0", "正常", "ok", "normal", "true"}:
        return "正常"
    if normalized in {"0", "0.0", "故障", "错误", "fault", "error", "false"}:
        return "故障"
    return value


def prepare_epoch_display(columns, titles, rows, baselines=None, fallback_cage=None, connection=None, table_name=None):
    """Project readable units and baseline-minus-current amounts without changing raw records."""
    columns = list(columns)
    if not columns:
        return [], [], list(rows)
    title_by_key = {key: titles[index] if index < len(titles) else key
                    for index, key in enumerate(columns)}
    title_by_key.update(EPOCH_DISPLAY_TITLES)
    from public.function.weight.weight_preprocessing import project_weight_rows, DISPLAY_COLUMNS
    display_rows = (project_weight_rows(connection, rows, table_name, fallback_cage)
                    if connection is not None else [dict(row) for row in rows])
    if "UGC_flow_num_1" in columns:
        for row in display_rows:
            row["UGC_flow_num_1"] = sensor_status_display_value(row.get("UGC_flow_num_1"))
    if any(row.get("_weight_preprocessed") for row in display_rows):
        for key, title in DISPLAY_COLUMNS:
            if key not in columns:
                columns.append(key)
            title_by_key[key] = title
    for key, title in FLOW_DISPLAY_TITLES.items():
        if key not in columns:
            continue
        source_title = title_by_key[key]
        for row in display_rows:
            row[key] = flow_display_value(row.get(key), source_title)
        title_by_key[key] = title
    for key, title, source in CUMULATIVE_DISPLAY_COLUMNS:
        if key not in columns:
            insert_at = columns.index(source) + 1 if source in columns else next(
                (i for i, item in enumerate(columns) if item in {"epoch_start_time", "remarks", "time"}),
                len(columns),
            )
            columns.insert(insert_at, key)
        title_by_key[key] = title
        for row in display_rows:
            if row.get("_weight_preprocessed"):
                row.setdefault(key, None)
            elif baselines is None:
                row.setdefault(key, None)
            else:
                cage = cage_number(row.get("mouse_cage_number"), fallback_cage)
                baseline = baselines.get((cage, source))
                row[key] = cumulative_amount(baseline[0] if baseline is not None else None, row.get(source))
    columns = visible_epoch_columns(columns)
    return columns, [title_by_key.get(key, key) for key in columns], display_rows
