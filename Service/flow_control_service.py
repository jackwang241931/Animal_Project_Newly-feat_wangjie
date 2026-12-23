"""Asynchronous flow operations sharing the monitor service's serial queue."""

from __future__ import annotations

import json
import threading
import time
from datetime import datetime
from pathlib import Path

from loguru import logger

from public.function.ufc_flow_control import (
    build_flow_command, channel_number, flow_value, parse_flow_response,
    remember_m1_flow_target, save_flow_defaults, save_m1_flow_target,
)


class FlowControlService:
    def __init__(self, exchange, publish, guard, port_provider, config_path, audit_directory, defaults_saved=None,
                 setpoints_confirmed=None, m1_target_setter=None):
        self.exchange, self.publish, self.guard, self.port_provider = exchange, publish, guard, port_provider
        self.config_path, self.audit_directory = Path(config_path), Path(audit_directory)
        self.defaults_saved = defaults_saved
        self.setpoints_confirmed = setpoints_confirmed
        self.m1_target_setter = m1_target_setter
        self.cache = {}
        self._busy = threading.Lock()
        self._generation = 0

    def cancel(self):
        self._generation += 1

    def check_command(self, command):
        self._check(command["flow_action"], command["flow_generation"])

    def submit(self, request):
        request = dict(request) if isinstance(request, dict) else {}
        if not self._busy.acquire(blocking=False):
            self.publish({"request_id": request.get("request_id"), "action": request.get("action"), "complete": True,
                          "success": False, "message": "上一项流量操作尚未完成，请稍后再试", "rows": []})
            return
        generation = self._generation

        def work():
            try:
                result = self.execute(request, generation)
            except Exception as error:
                logger.exception(f"流量控制任务异常：{error}")
                result = {"request_id": request.get("request_id"), "action": request.get("action"),
                          "complete": True, "success": False, "message": str(error), "rows": []}
            finally:
                self._busy.release()
            self.publish(result)

        threading.Thread(target=work, name="ufc-flow-control", daemon=True).start()

    def _check(self, action, generation):
        if generation != self._generation:
            raise RuntimeError("实验状态已改变，当前流量操作已取消")
        self.guard(action)

    def _request(self, action, generation, channel=None, value=None):
        self._check(action, generation)
        command = build_flow_command(action, self.port_provider(), channel, value)
        command["flow_generation"] = generation
        response = self.exchange(command)
        self._check(action, generation)
        return parse_flow_response(command, response)

    def _audit(self, data):
        try:
            self.audit_directory.mkdir(parents=True, exist_ok=True)
            record = {"time": datetime.now().astimezone().isoformat(timespec="milliseconds"), **data}
            path = self.audit_directory / f"flow_control_{datetime.now():%Y-%m-%d}.jsonl"
            with path.open("a", encoding="utf-8") as stream:
                stream.write(json.dumps(record, ensure_ascii=False) + "\n")
                stream.flush()
        except OSError as error:
            logger.error(f"流量控制操作日志保存失败：{error}")

    def execute(self, request, generation=None):
        generation = self._generation if generation is None else generation
        action = str(request.get("action") or "")
        result = {"request_id": request.get("request_id"), "action": action, "complete": True,
                  "success": False, "message": "", "rows": []}
        if action not in {"read", "set", "save_defaults", "save_m1_target", "set_m1_target", "ufc_enable", "pump"}:
            result["message"] = "不支持的流量操作"
            return result
        try:
            self._check(action, generation)
            if action == "save_m1_target":
                target = save_m1_flow_target(self.config_path, request.get("value"))
                remember_m1_flow_target(target)
                result.update(success=True, value=target, message=f"已保存 {target} mL/min，下次启动新板时生效。")
                self._audit({"action": action, "value": target, "success": True, "request_id": request.get("request_id")})
                return result
            port = self.port_provider()
            result["port"] = port
            if request.get("port") is not None and request["port"] != port:
                raise RuntimeError("串口已切换，请重新读取后再操作")
            if action == "set_m1_target":
                if not port or self.m1_target_setter is None:
                    raise RuntimeError("05-01 流量控制未就绪")

                def check_running_target():
                    self._check(action, generation)
                    if port != self.port_provider():
                        raise RuntimeError("串口已切换，05-01 流量设定已取消")

                target = self.m1_target_setter(request.get("value"), check=check_running_target)
                result.update(success=True, value=target, message=f"05-01 当前目标已确认 {target} mL/min。")
                self._audit({"action": action, "value": target, "success": True, "request_id": request.get("request_id")})
                return result
            if action in {"pump", "ufc_enable"}:
                value = request.get("value")
                self._request(action, generation, value=value)
                result.update(success=True, value=value, message="开关指令已获得匹配回包")
                self._audit({"action": action, "value": value, "success": True, "request_id": request.get("request_id")})
                return result
            channels = list(range(1, 10)) if action == "save_defaults" else sorted({channel_number(value) for value in request.get("channels", [])})
            if not channels:
                raise ValueError("请先勾选需要操作的通道")
            target = flow_value(request.get("value")) if action == "set" else None
            for channel in channels:
                self._check(action, generation)
                row = {"channel": channel, "setpoint": None, "flow": None, "success": False, "updated_at": time.time()}
                old = self.cache.get(channel, {}).get("setpoint")
                try:
                    if action == "set":
                        old = self._request("read_setpoint", generation, channel)
                        self._request("set", generation, channel, target)
                        row["setpoint"] = self._request("read_setpoint", generation, channel)
                        if row["setpoint"] != target:
                            raise RuntimeError(f"写后读回不一致：目标{target}，设备返回{row['setpoint']}")
                        if self.setpoints_confirmed:
                            self.setpoints_confirmed(port, {channel: row["setpoint"]})
                    else:
                        row["setpoint"] = self._request("read_setpoint", generation, channel)
                    row["success"] = True
                    row["message"] = "设定已确认；后续启动沿用" if action == "set" else "已读取设备设定"
                    if action != "save_defaults":
                        try:
                            row["flow"] = self._request("read_flow", generation, channel)
                        except Exception as error:
                            row["message"] += f"；流量读取失败：{error}"
                            # A confirmed setpoint remains confirmed even when
                            # the independent measurement read fails.
                            if action == "read":
                                row["success"] = False
                except Exception as error:
                    row["message"] = str(error)
                    row["success"] = False
                row["updated_at"] = time.time()
                self.cache[channel] = dict(row)
                result["rows"].append(row)
                if action == "set":
                    self._audit({"action": action, "channel": channel, "old_setpoint": old, "new_setpoint": target,
                                 "readback": row["setpoint"], "success": row["success"], "message": row["message"],
                                 "request_id": request.get("request_id")})
                self.publish({**result, "complete": False, "rows": [dict(row)]})
            result["success"] = all(row["success"] for row in result["rows"])
            if action == "save_defaults" and result["success"]:
                self._check(action, generation)
                defaults = save_flow_defaults(self.config_path, {row["channel"]: row["setpoint"] for row in result["rows"]})
                if self.defaults_saved:
                    self.defaults_saved(defaults)
                if self.setpoints_confirmed:
                    self.setpoints_confirmed(port, defaults)
                result["defaults"] = defaults
                self._audit({"action": action, "values": defaults, "success": True})
                result["message"] = "九路设备设定已保存为启动默认值"
            elif action == "save_defaults":
                result["message"] = "部分通道设定读取失败，未覆盖启动默认值"
            else:
                count = sum(row["success"] for row in result["rows"])
                result["message"] = f"已完成{count}/{len(channels)}路" + ("，详情见各行结果" if count < len(channels) else "")
        except Exception as error:
            result["success"], result["message"] = False, str(error)
            if action in {"pump", "ufc_enable", "save_defaults", "save_m1_target", "set_m1_target"}:
                self._audit({"action": action, "value": request.get("value"), "success": False, "message": str(error)})
        return result
