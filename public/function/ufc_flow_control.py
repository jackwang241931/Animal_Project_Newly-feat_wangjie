"""UFC flow-control protocol from MFCControl.py; no serial port ownership."""

from __future__ import annotations

import math
import os
import re
import struct
import tempfile
import threading
from pathlib import Path

from public.config_class.global_setting import global_setting

DEFAULT_SETPOINTS = (870, 870, 990, 800, 940, 870, 810, 920, 920)
MIN_FLOW = 0
MAX_FLOW = 5000
_session_lock = threading.Lock()
_SESSION_SETPOINTS_KEY = "ufc_confirmed_session_setpoints"


def confirmed_flow_setpoints(port):
    """Return this process session's confirmed overrides for one serial port.

    Keep these separate from the INI configuration: the gas controller reloads
    that configuration at every startup. A fresh application uses INI defaults.
    """
    with _session_lock:
        sessions = global_setting.get_setting(_SESSION_SETPOINTS_KEY, {}) or {}
        return dict(sessions.get(port, {}))


def remember_flow_setpoints(port, values):
    """Called only after matching write acknowledgement AND setpoint readback."""
    if not port:
        raise ValueError("记录本次流量设定需要已确认的串口")
    normalized = {channel_number(ch): flow_value(value) for ch, value in values.items()}
    with _session_lock:
        sessions = dict(global_setting.get_setting(_SESSION_SETPOINTS_KEY, {}) or {})
        sessions[port] = {**sessions.get(port, {}), **normalized}
        global_setting.set_setting(_SESSION_SETPOINTS_KEY, sessions)


def control_options(config=None):
    section = (config or {}).get("FLOW_CONTROL", {})
    values = {}
    for key, default in (("auto_refresh_seconds", 2.0), ("command_timeout_seconds", 8.0)):
        try:
            value = float(section.get(key, default))
        except (TypeError, ValueError) as error:
            raise ValueError(f"流量控制配置{key}无效") from error
        if not math.isfinite(value) or not .1 <= value <= 300:
            raise ValueError(f"流量控制配置{key}必须在0.1～300秒之间")
        values[key] = value
    return values


def flow_value(value):
    if isinstance(value, bool):
        raise ValueError("流量必须是0～5000之间的整数，单位mL/min")
    try:
        numeric = float(value)
    except (ValueError, TypeError, OverflowError) as error:
        raise ValueError("流量必须是0～5000之间的整数，单位mL/min") from error
    if not math.isfinite(numeric) or not numeric.is_integer() or not MIN_FLOW <= numeric <= MAX_FLOW:
        raise ValueError("流量必须是0～5000之间的整数，单位mL/min")
    return int(numeric)


def channel_number(value):
    if isinstance(value, bool):
        raise ValueError("流量通道必须为1～9，第9路为参考气")
    try:
        numeric = float(value)
    except (ValueError, TypeError, OverflowError) as error:
        raise ValueError("流量通道必须为1～9，第9路为参考气") from error
    if not math.isfinite(numeric) or not numeric.is_integer() or not 1 <= numeric <= 9:
        raise ValueError("流量通道必须为1～9，第9路为参考气")
    return int(numeric)


def crc16(data):
    result = 0xFFFF
    for byte in data:
        result ^= byte
        for _ in range(8):
            result = (result >> 1) ^ 0xA001 if result & 1 else result >> 1
    return result.to_bytes(2, "little")


def build_flow_command(action, port, channel=None, value=None):
    if not port:
        raise ValueError("请先确认串口")
    if action in {"read_setpoint", "read_flow", "set"}:
        channel = channel_number(channel)
    if action == "set":
        function, address, operand = 6, 0x0F + channel, flow_value(value)
    elif action == "read_setpoint":
        function, address, operand = 3, 0x0F + channel, 1
    elif action == "read_flow":
        # The firmware uses channel-1, NOT 2*(channel-1), for this map.
        function, address, operand = 4, channel - 1, 2
    elif action in {"ufc_enable", "pump"}:
        if not isinstance(value, bool):
            raise ValueError("UFC和气泵开关值必须为布尔值")
        function, address, operand = 5, 0x000B if action == "ufc_enable" else 0x000A, 0x00FF if value else 0
    else:
        raise ValueError(f"不支持的流量操作：{action}")
    payload = struct.pack(">HH", address, operand)
    return {
        "port": port, "slave_id": "02", "function_code": f"{function:02X}",
        "data": [f"{byte:02X}" for byte in payload], "timeout": 1,
        "no_response": True, "flow_control_raw": True, "flow_action": action,
        "flow_channel": channel,
    }


def parse_flow_response(command, response):
    """Match CRC, slave, function, length and write echo before using a value."""
    try:
        raw = bytes.fromhex(response) if isinstance(response, str) else bytes(response or b"")
    except (TypeError, ValueError) as error:
        raise RuntimeError("UFC响应报文无效") from error
    if len(raw) < 5 or crc16(raw[:-2]) != raw[-2:]:
        raise RuntimeError("UFC响应为空、长度不足或CRC错误")
    function = int(command["function_code"], 16)
    if raw[0] != 2:
        raise RuntimeError("UFC响应从机地址不匹配")
    if raw[1] & 0x80:
        raise RuntimeError(f"UFC异常响应：功能码0x{raw[1]:02X}，异常码0x{raw[2]:02X}")
    if raw[1] != function:
        raise RuntimeError("UFC响应功能码不匹配")
    if function in {5, 6}:
        expected = bytes([2, function]) + bytes(int(part, 16) for part in command["data"])
        if len(raw) != 8 or raw[:-2] != expected:
            raise RuntimeError("UFC写入回包与请求地址或数值不匹配")
        return True
    count = 2 if function == 3 else 4
    if len(raw) != count + 5 or raw[2] != count:
        raise RuntimeError("UFC读取响应长度不匹配")
    result = int.from_bytes(raw[3:5], "big") if function == 3 else struct.unpack(">f", raw[3:7])[0]
    if not math.isfinite(result):
        raise RuntimeError("UFC实测流量不是有效数值")
    return result


def save_flow_defaults(path, values):
    """Atomically update nine UFC keys while preserving unrelated INI content."""
    normalized = {channel_number(key): flow_value(value) for key, value in values.items()}
    if set(normalized) != set(range(1, 10)):
        raise ValueError("保存默认值需要九路已确认的设备设定")
    path = Path(path)
    original = path.read_bytes()
    bom = original.startswith(b"\xef\xbb\xbf")
    content = original.decode("utf-8-sig")
    newline = "\r\n" if "\r\n" in content else "\n"
    lines = content.splitlines(keepends=True)
    output, in_ufc, found_section, written = [], False, False, set()

    def append_missing():
        if output and not output[-1].endswith(("\n", "\r")):
            output[-1] += newline
        for channel in range(1, 10):
            if channel not in written:
                output.append(f"flow_setpoint_channel_{channel} = {normalized[channel]}{newline}")
                written.add(channel)

    for line in lines:
        section = re.match(r"^\s*\[([^]]+)]", line)
        if section:
            if in_ufc:
                append_missing()
            in_ufc = section.group(1).strip().upper() == "UFC"
            found_section |= in_ufc
        match = re.match(r"^(\s*flow_setpoint_channel_([1-9])\s*=\s*)([^;\r\n]*)(.*)$", line, re.IGNORECASE)
        if in_ufc and match:
            channel = int(match.group(2))
            suffix = match.group(4).rstrip("\r\n")
            ending = newline if line.endswith(("\n", "\r")) else ""
            output.append(f"{match.group(1)}{normalized[channel]}{(' ' + suffix.lstrip()) if suffix else ''}{ending}")
            written.add(channel)
        else:
            output.append(line)
    if not found_section:
        if output and not output[-1].endswith(("\n", "\r")):
            output[-1] += newline
        output.append(f"[UFC]{newline}")
    append_missing()
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".ufc-flow-", suffix=".tmp", delete=False) as stream:
            temporary = Path(stream.name)
            stream.write("".join(output).encode("utf-8-sig" if bom else "utf-8"))
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if temporary is not None and temporary.exists():
            temporary.unlink()
    return normalized
