import json
import os
import time
from pathlib import Path
from typing import Iterable, List

from loguru import logger

from public.util.time_util import time_util
from public.function.Modbus.Modbus_Type import Modbus_Slave_Ids
from public.util.lighting_schedule import validate_light_channels


CAGE_CONFIG_DIR = Path.home() / ".mouse_experiment_config" / "cage_configs"


def build_cage_rgb_light_command(cage_number, channels, port=None):
    cage = int(cage_number)
    if not 1 <= cage <= 8:
        raise ValueError("RGB 灯带笼号必须在 1～8 之间")
    if not port:
        raise ValueError("请先确认串口")
    slave_id = int(Modbus_Slave_Ids.ENM.value["address"]) + 16 * cage
    return {
        "port": port,
        "slave_id": f"{slave_id:02X}",
        "mouse_cage_number": cage,
        "rgb_light_channels": validate_light_channels(channels),
        "switch_step": "light_rgb",
        "no_response": True,
    }


def apply_cage_rgb_light(modbus, command, check=None):
    """Confirm the six-word protocol before writing any color registers."""
    slave = command["slave_id"]
    slave_byte = int(slave, 16)
    target = validate_light_channels(command["rgb_light_channels"])

    def request(function, payload):
        if check is not None:
            check()
        response, _, ok, _ = modbus.send_command(
            slave_id=slave,
            function_code=f"{function:02X}",
            data_hex_list=[f"{value:02X}" for value in payload],
            is_parse_response=False,
        )
        return response if ok and response else b""

    def read_channels(detail):
        frame = request(0x03, b"\x00\x00\x00\x06")
        if (
            len(frame) != 17
            or frame[:3] != bytes((slave_byte, 0x03, 12))
            or modbus.calculate_crc(frame[:-2]) != frame[-2:]
            or any(frame[3:15:2])
        ):
            raise RuntimeError(detail)
        return tuple(frame[4:14:2]), frame

    current, frame = read_channels("设备未返回有效的 RGB 六寄存器数据，未写入颜色")
    if current == target:
        return frame

    # Clear disabled emitters before raising others, particularly white emitters
    # when switching from white to a pure RGB color.
    changes = [
        (register, old, new)
        for register, (old, new) in enumerate(zip(current, target), 1)
        if old != new
    ]
    changes.sort(key=lambda change: change[2] > change[1])
    for register, _, value in changes:
        payload = bytes((0, register, 0, value))
        prefix = bytes((slave_byte, 0x06)) + payload
        if request(0x06, payload) != prefix + modbus.calculate_crc(prefix):
            raise RuntimeError(f"RGB 寄存器 0x{register:04X} 写入未确认")

    applied, frame = read_channels("RGB 写入后的读回未确认")
    if applied != target:
        raise RuntimeError("RGB 灯带读回值与目标颜色不一致")
    return frame


def save_cage_light_state(cage_numbers, rgb_channels):
    rgb_channels = validate_light_channels(rgb_channels)
    return _save_cage_light_fields(cage_numbers, {
        "config_0_value_1": "on" if any(rgb_channels) else "off",
        "rgb_light_channels": list(rgb_channels),
    })


def save_legacy_cage_light_state(cage_numbers, power, color_temperature=None, brightness=None):
    fields = {"config_0_value_1": "on" if power else "off"}
    if power:
        fields.update(config_1_value_0=color_temperature, config_1_value_1=brightness)
    return _save_cage_light_fields(cage_numbers, fields)


def _save_cage_light_fields(cage_numbers, fields):
    saved_cages = []
    for cage_number in _normalize_cage_numbers(cage_numbers):
        config_path = CAGE_CONFIG_DIR / f"cage_{cage_number}_config.json"
        config_data = _load_cage_config(config_path)
        config_data["timestamp"] = time_util.get_format_from_time(time.time())
        config_data["cage_id"] = cage_number

        enm_module = config_data.setdefault("ENM", {})
        if not isinstance(enm_module, dict):
            enm_module = {}
            config_data["ENM"] = enm_module
        enm_module.update(fields)

        _atomic_write_json(config_path, config_data)
        saved_cages.append(cage_number)
    return saved_cages


def _normalize_cage_numbers(cage_numbers: Iterable) -> List[int]:
    cages = []
    if cage_numbers is None:
        return cages
    for cage_number in cage_numbers:
        try:
            cage_number = int(cage_number)
        except (TypeError, ValueError):
            continue
        if cage_number > 0 and cage_number not in cages:
            cages.append(cage_number)
    return cages


def _load_cage_config(path: Path) -> dict:
    if not path.exists():
        return {}
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception as e:
        logger.warning(f"load cage light config failed: path={path}, error={e}")
        return {}


def _atomic_write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_suffix(path.suffix + ".tmp")
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
        f.flush()
        os.fsync(f.fileno())
    tmp_path.replace(path)
