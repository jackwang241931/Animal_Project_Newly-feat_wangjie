from datetime import datetime, timedelta


DAILY_MODE = "daily"
STAGE_MODE = "stage"
MIN_LIGHT_LEVEL = 1
MAX_LIGHT_LEVEL = 9

# Stable preset IDs used in experiment templates.
LIGHTING_COLOR_PRESETS = (
    (1, "红光（R）"),
    (2, "橙光（R+G/2）"),
    (3, "黄光（R+G）"),
    (4, "绿光（G）"),
    (5, "蓝光（B）"),
    (6, "紫光（R+B）"),
    (7, "暖光（W）"),
    (8, "冷光（C）"),
    (9, "中性光（W+C）"),
)

# Order matches the new lamp's R, G, B, warm white and cool white registers.
LIGHTING_PRESET_CHANNELS = {
    1: (255, 0, 0, 0, 0),
    2: (255, 128, 0, 0, 0),
    3: (255, 255, 0, 0, 0),
    4: (0, 255, 0, 0, 0),
    5: (0, 0, 255, 0, 0),
    6: (255, 0, 255, 0, 0),
    7: (0, 0, 0, 255, 0),
    8: (0, 0, 0, 0, 255),
    9: (0, 0, 0, 255, 255),
}
LIGHTS_OFF_CHANNELS = (0, 0, 0, 0, 0)


def validate_light_channels(values, *, count=5):
    if (
        not isinstance(values, (list, tuple))
        or len(values) != count
        or any(type(value) is not int or not 0 <= value <= 255 for value in values)
    ):
        raise ValueError(f"需要输入 {count} 个 0～255 的整数")
    return tuple(values)


def lighting_preview_color(channels):
    red, green, blue, warm, cool = validate_light_channels(channels)
    # The independent white emitters are represented by approximate RGB swatches.
    rgb = tuple(
        min(255, primary + round(warm * warm_weight / 255 + cool * cool_weight / 255))
        for primary, warm_weight, cool_weight in zip(
            (red, green, blue), (255, 196, 125), (200, 224, 255),
        )
    )
    return "#" + "".join(f"{value:02X}" for value in rgb)


def resolve_light_channels(stage):
    if "custom_rgb" in stage:
        return (*validate_light_channels(stage["custom_rgb"], count=3), 0, 0)
    if "preset_channels" in stage:
        return validate_light_channels(stage["preset_channels"])
    return LIGHTING_PRESET_CHANNELS[_clamp_level(stage.get("color_temperature"), 7)]


def legacy_light_brightness(stage):
    if "brightness" in stage:
        return _clamp_level(stage["brightness"] or 7, 7)
    # Recover levels saved by the earlier migration to RGB preset channels.
    channels = stage.get("preset_channels")
    if channels is not None:
        preset = LIGHTING_PRESET_CHANNELS[_clamp_level(stage.get("color_temperature"), 7)]
        for level in range(MIN_LIGHT_LEVEL, MAX_LIGHT_LEVEL + 1):
            if list(channels) == [round(value * level / MAX_LIGHT_LEVEL) for value in preset]:
                return level
    return 7


def edit_legacy_light_color(stage, color_temperature, brightness):
    color = {"color_temperature": color_temperature}
    if "custom_rgb" in stage:
        color["custom_rgb"] = stage["custom_rgb"]
    if color_temperature == stage.get("color_temperature") and brightness == legacy_light_brightness(stage):
        for key in ("brightness", "preset_channels", "rgb_full_preset"):
            if key in stage:
                color[key] = stage[key]
    else:
        color["brightness"] = brightness
    return color


def default_lighting_schedule():
    return {
        "version": 1,
        "enabled": False,
        "mode": DAILY_MODE,
        # Retained in the persisted schema for backward compatibility.  The
        # controller now applies each stage directly without intermediate
        # brightness steps.
        "transition_minutes": 0,
        "repeat": True,
        "start_at": "",
        "stages": [
            {
                "time": "07:00",
                "power": True,
                "color_temperature": 7,
                "duration_minutes": 720,
            },
            {
                "time": "19:00",
                "power": False,
                "color_temperature": 7,
                "duration_minutes": 720,
            },
        ],
    }


def normalize_lighting_schedule(schedule):
    normalized = default_lighting_schedule()
    if not isinstance(schedule, dict):
        return normalized

    normalized["enabled"] = bool(schedule.get("enabled", False))
    mode = str(schedule.get("mode", DAILY_MODE)).lower()
    normalized["mode"] = mode if mode in {DAILY_MODE, STAGE_MODE} else DAILY_MODE
    normalized["transition_minutes"] = 0
    normalized["repeat"] = bool(schedule.get("repeat", normalized["mode"] == DAILY_MODE))
    normalized["start_at"] = str(schedule.get("start_at") or "")

    raw_stages = schedule.get("stages")
    if isinstance(raw_stages, list) and raw_stages:
        stages = []
        for index, raw_stage in enumerate(raw_stages):
            if not isinstance(raw_stage, dict):
                continue
            power = bool(raw_stage.get("power", False))
            stage = {
                "time": _normalize_time(raw_stage.get("time"), f"{index * 12 % 24:02d}:00"),
                "power": power,
                "color_temperature": _clamp_level(raw_stage.get("color_temperature"), 7),
                "duration_minutes": max(1, _safe_int(raw_stage.get("duration_minutes"), 60)),
            }
            if "brightness" in raw_stage:
                stage["brightness"] = legacy_light_brightness(raw_stage)
            if raw_stage.get("rgb_full_preset") is True:
                stage["rgb_full_preset"] = True
            try:
                if "custom_rgb" in raw_stage:
                    stage["custom_rgb"] = list(validate_light_channels(raw_stage["custom_rgb"], count=3))
            except ValueError:
                pass
            if "preset_channels" in raw_stage:
                try:
                    stage["preset_channels"] = list(validate_light_channels(raw_stage["preset_channels"]))
                except ValueError:
                    pass
            elif "brightness" in raw_stage and raw_stage.get("rgb_full_preset") is not True:
                # Convert the intensity in saved plans to RGB register values.
                level = _clamp_level(raw_stage.get("brightness") or 7, 7)
                preset = LIGHTING_PRESET_CHANNELS[stage["color_temperature"]]
                stage["preset_channels"] = [
                    round(value * level / MAX_LIGHT_LEVEL) for value in preset
                ]
            stages.append(stage)
        if stages:
            normalized["stages"] = stages

    if normalized["mode"] == DAILY_MODE:
        normalized["repeat"] = True
        normalized["stages"].sort(key=lambda item: item["time"])
    return normalized


def validate_lighting_schedule(schedule):
    normalized = normalize_lighting_schedule(schedule)
    if not normalized["enabled"]:
        return normalized

    stages = normalized["stages"]
    if not stages:
        raise ValueError("光照时间表至少需要一个阶段")

    if normalized["mode"] == DAILY_MODE:
        times = [stage["time"] for stage in stages]
        if len(times) != len(set(times)):
            raise ValueError("每日定时模式不能设置重复时间")
    else:
        if not normalized["start_at"]:
            raise ValueError("阶段模式必须设置开始时间")
        _parse_start_at(normalized["start_at"])
    return normalized


def resolve_lighting_state(schedule, now=None, *, use_rgb=True):
    schedule = normalize_lighting_schedule(schedule)
    if not schedule["enabled"]:
        return None

    now = now or datetime.now()
    if schedule["mode"] == DAILY_MODE:
        stage, previous, elapsed_seconds, stage_key = _resolve_daily_stage(schedule["stages"], now)
    else:
        resolved = _resolve_duration_stage(schedule, now)
        if resolved is None:
            return None
        stage, previous, elapsed_seconds, stage_key = resolved

    state = {"power": stage["power"], "stage_key": stage_key}
    if use_rgb:
        state["rgb_channels"] = resolve_light_channels(stage) if stage["power"] else LIGHTS_OFF_CHANNELS
    else:
        state["color_temperature"] = stage["color_temperature"]
        state["brightness"] = legacy_light_brightness(stage) if stage["power"] else 0
    return state


def next_lighting_change(schedule, now=None):
    schedule = normalize_lighting_schedule(schedule)
    if not schedule["enabled"] or not schedule["stages"]:
        return None
    now = now or datetime.now()

    if schedule["mode"] == DAILY_MODE:
        candidates = []
        for stage in schedule["stages"]:
            hour, minute = _time_parts(stage["time"])
            candidate = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
            if candidate <= now:
                candidate += timedelta(days=1)
            candidates.append(candidate)
        return min(candidates)

    start_at = _parse_start_at(schedule["start_at"])
    if now < start_at:
        return start_at
    total_seconds = sum(stage["duration_minutes"] * 60 for stage in schedule["stages"])
    if total_seconds <= 0:
        return None
    elapsed = (now - start_at).total_seconds()
    if not schedule["repeat"] and elapsed >= total_seconds:
        return None
    cycle_elapsed = elapsed % total_seconds
    cursor = 0
    for stage in schedule["stages"]:
        cursor += stage["duration_minutes"] * 60
        if cycle_elapsed < cursor:
            return now + timedelta(seconds=cursor - cycle_elapsed)
    return None


def _resolve_daily_stage(stages, now):
    ordered = sorted(stages, key=lambda item: item["time"])
    current_minutes = now.hour * 60 + now.minute + now.second / 60.0
    selected_index = len(ordered) - 1
    selected_start = None
    for index, stage in enumerate(ordered):
        hour, minute = _time_parts(stage["time"])
        if hour * 60 + minute <= current_minutes:
            selected_index = index
            selected_start = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
        else:
            break
    if selected_start is None:
        hour, minute = _time_parts(ordered[selected_index]["time"])
        selected_start = (
            now.replace(hour=hour, minute=minute, second=0, microsecond=0)
            - timedelta(days=1)
        )
    previous = ordered[selected_index - 1]
    stage = ordered[selected_index]
    return stage, previous, max(0, (now - selected_start).total_seconds()), (
        f"daily:{selected_start.isoformat()}:{selected_index}"
    )


def _resolve_duration_stage(schedule, now):
    stages = schedule["stages"]
    start_at = _parse_start_at(schedule["start_at"])
    elapsed = (now - start_at).total_seconds()
    if elapsed < 0:
        return None

    total_seconds = sum(stage["duration_minutes"] * 60 for stage in stages)
    if total_seconds <= 0:
        return None

    cycle = int(elapsed // total_seconds)
    if not schedule["repeat"] and cycle > 0:
        last = stages[-1]
        return last, stages[-2] if len(stages) > 1 else last, total_seconds, "stage:complete"

    cycle_elapsed = elapsed % total_seconds
    cursor = 0
    for index, stage in enumerate(stages):
        duration_seconds = stage["duration_minutes"] * 60
        if cycle_elapsed < cursor + duration_seconds:
            previous = stages[index - 1] if index > 0 else stages[-1]
            return stage, previous, cycle_elapsed - cursor, f"stage:{cycle}:{index}"
        cursor += duration_seconds
    return None


def _parse_start_at(value):
    text = str(value).strip()
    try:
        return datetime.fromisoformat(text)
    except ValueError as exc:
        raise ValueError("阶段模式开始时间格式无效") from exc


def _time_parts(value):
    hour_text, minute_text = str(value).split(":", 1)
    return int(hour_text), int(minute_text)


def _normalize_time(value, default):
    try:
        hour, minute = _time_parts(value)
        if 0 <= hour <= 23 and 0 <= minute <= 59:
            return f"{hour:02d}:{minute:02d}"
    except (TypeError, ValueError):
        pass
    return default


def _safe_int(value, default):
    try:
        return int(value)
    except (TypeError, ValueError):
        return int(default)


def _clamp_level(value, default):
    return max(MIN_LIGHT_LEVEL, min(MAX_LIGHT_LEVEL, _safe_int(value, default)))
