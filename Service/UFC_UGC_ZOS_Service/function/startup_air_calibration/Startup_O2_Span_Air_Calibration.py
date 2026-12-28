import threading
import time

from loguru import logger

from Service.UFC_UGC_ZOS_Service.function.Send_Message.Send_Message import Send_Message
from Service.UFC_UGC_ZOS_Service.function.calibration_channels import (
    get_enabled_calibration_channels,
    hardware_channel_to_handler_name,
)
from Service.UFC_UGC_ZOS_Service.function.gas_calibration.parallel_m1_calibration import (
    M1_O2_MAX_ROUNDS, M1_O2_POINTS, m1_o2_missing_points, read_m1_o2_sample,
)
from Service.UFC_UGC_ZOS_Service.function.o2_compensation import (
    get_o2_calibration_handler,
    reload_o2_compensation_config,
    start_span_o2_calibration,
)
from public.config_class.global_setting import global_setting
from public.entity.enum.Public_Enum import GapSystem_Running_Type
from public.function.Modbus.parallel_m1 import BOARD_KEY
from public.util.calibration_config_backup import snapshot_calibration_config
from public.util.number_util import number_util
from public.util.time_util import time_util


class Startup_O2_Span_Air_Calibration:
    """Run the supplied O2 Span-then-Air calibration sequence before experiment sampling."""

    CHANNELS = tuple(range(9))
    SPAN_PURGE_SECONDS = 300
    AIR_PURGE_SECONDS = 300

    def __init__(self, title=GapSystem_Running_Type.STARTUP_AIR_CALIBRATION):
        self.title = title
        self.name = "O2 Span+空气校准"
        self.update_status_main_signal_gui_update = None
        self.send_message = {
            "port": "",
            "data": "",
            "slave_id": 0,
            "function_code": 0,
            "timeout": 1,
        }
        self.send_thread = Send_Message(
            update_status_main_signal_gui_update=None,
            send_message=self.send_message,
            update_status_main_signal_gui_update_type=title,
        )
        self._stop_event = threading.Event()
        self._finished_event = threading.Event()
        self._state_lock = threading.Lock()
        self._running = False
        self._handler = None
        self._active_channels = self.CHANNELS

    def update(self):
        self.send_thread.update_status_main_signal_gui_update = self.update_status_main_signal_gui_update

    @property
    def is_running(self):
        with self._state_lock:
            return self._running

    def request_stop(self):
        with self._state_lock:
            self._stop_event.set()

    def reset_stop(self):
        """Clear a prior run's cancellation only at a new experiment start."""
        with self._state_lock:
            if not self._running:
                self._stop_event.clear()

    def is_stop_requested(self):
        return self._stop_event.is_set()

    def wait_until_finished(self, timeout=None):
        return self._finished_event.wait(timeout)

    def _send_text(self, message):
        logger.info(f"{self.name}: {message}")
        if self.update_status_main_signal_gui_update is not None:
            self.update_status_main_signal_gui_update.send(
                f"{time_util.get_format_from_time(time.time())} | {self.name}：{message}",
                title=self.title,
            )

    def _send_span_values(self, oxygen_value):
        """Publish the certified Span concentration actually used this run."""
        if self.update_status_main_signal_gui_update is not None:
            self.update_status_main_signal_gui_update.send(
                {
                    "type": "set_calibration_span_values",
                    "value": {"oxygen_value": oxygen_value},
                },
                title=self.title,
            )

    @staticmethod
    def _calibration_config():
        config = global_setting.get_setting("UFC_UGC_ZOS_config", {}) or {}
        return config.get("Calibration", {}) or {}

    def _target_points(self):
        raw = self._calibration_config().get("o2_span_air_target_points", 25)
        try:
            return max(5, int(float(raw)))
        except (TypeError, ValueError):
            return 25

    def _sample_interval(self):
        raw = self._calibration_config().get("startup_air_calibration_channel_interval", 2)
        try:
            return max(0.5, float(raw))
        except (TypeError, ValueError):
            return 2.0

    @staticmethod
    def _span_value():
        raw = global_setting.get_setting("span_standard_oxygen_value", 20.56)
        try:
            value = float(raw)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"Span标准气氧浓度无效：{raw!r}") from exc
        if not 15.0 <= value < 20.93:
            raise ValueError(
                f"Span标准气氧浓度必须低于空气参考值20.93%且不低于15.0%，当前为{value}%"
            )
        return value

    @staticmethod
    def _channel_name(channel):
        return hardware_channel_to_handler_name(channel)

    @staticmethod
    def _get_active_channels():
        # The calibration protocol scans REF before M1..M8 in both Span and Air.
        channels = get_enabled_calibration_channels()
        return [channel for channel in channels if int(channel) == 8] + sorted(
            (channel for channel in channels if int(channel) != 8), key=int
        )

    @staticmethod
    def _extract_value(items, predicate):
        for item in items or []:
            description = str(item.get("desc", ""))
            if predicate(description):
                return item.get("value")
        return None

    def _read_channel(self, port, channel):
        self.send_message = {
            "port": port,
            "data": number_util.set_int_to_4_bytes_list(f"00{channel:02X}000E"),
            "slave_id": "4",
            "function_code": "4",
            "timeout": 1,
        }
        self.send_thread.send_message = self.send_message
        result, _ = self.send_thread.Send_no_promise()
        if not result or "data" not in result:
            return None

        items = result.get("data", [])
        values = {
            "o2_partial": self._extract_value(items, lambda text: "氧分压" in text),
            "gas_pressure": self._extract_value(items, lambda text: "气体压力" in text or "气压" in text),
            "o2_percent": self._extract_value(items, lambda text: "氧浓度" in text),
            "zos_temp": self._extract_value(items, lambda text: "ZOS温度2" in text),
            "zos_rh": self._extract_value(items, lambda text: "ZOS湿度" in text),
            "sht_temp": self._extract_value(
                items, lambda text: "SHT" in text.upper() and "温度" in text
            ),
            "sht_rh": self._extract_value(
                items, lambda text: "SHT" in text.upper() and ("湿度" in text or "RH" in text.upper())
            ),
        }
        required = ("gas_pressure", "o2_percent", "zos_temp", "zos_rh")
        if any(values[key] is None for key in required):
            return None
        try:
            for key, value in values.items():
                if value is not None:
                    values[key] = float(value)
            if values["o2_percent"] > 100:
                values["o2_percent"] /= 100.0
            if values["o2_partial"] is None:
                values["o2_partial"] = 0.0
            return values
        except (TypeError, ValueError, OverflowError):
            return None

    def _send_command(self, slave_id, function_code, data_hex, description):
        port = global_setting.get_setting("port", None)
        if port is None:
            raise RuntimeError("未选择串口")
        self.send_message = {
            "port": port,
            "data": number_util.set_int_to_4_bytes_list(data_hex),
            "slave_id": str(slave_id),
            "function_code": str(function_code),
            "timeout": 1,
        }
        self.send_thread.send_message = self.send_message
        result = {}
        errors = []
        self.send_thread.Send(result.update, errors.append)
        if errors:
            raise RuntimeError(f"{description}失败：{errors[0]}")
        if result.get("send_state") is not True:
            raise RuntimeError(f"{description}未收到设备确认")
        self._send_text(f"{description}完成")

    def _set_coil(self, slave_id, address, enabled, description):
        value = "FF00" if enabled else "0000"
        self._send_command(slave_id, "5", f"{address:04X}{value}", description)

    def _emit_calibration_time(self, event_type, outcome=None):
        if self.update_status_main_signal_gui_update is not None:
            event_time = time_util.get_format_from_time(time.time())
            value = (
                {"time": event_time, "outcome": outcome}
                if outcome is not None
                else event_time
            )
            self.update_status_main_signal_gui_update.send(
                {"type": event_type, "value": value},
                title=self.title,
            )

    def _wait_for_gas_flush(self, phase, seconds):
        self._send_text(f"{phase}气体置换等待 {seconds} 秒")
        deadline = time.monotonic() + seconds
        while True:
            if self._stop_event.is_set():
                raise RuntimeError("用户停止校准")
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return
            waited = seconds - int(remaining)
            if waited == 0 or waited % 30 == 0:
                self._send_text(f"{phase}置换中 {waited}/{seconds} 秒")
            self._stop_event.wait(min(1.0, remaining))

    def _sample_phase(self, phase, target_points, sample_interval, m1_board=None):
        port = global_setting.get_setting("port", None)
        if port is None:
            raise RuntimeError("未选择串口")
        active_channels = self._active_channels
        timeout = max(target_points * sample_interval * len(active_channels) * 4, 900)
        started = time.monotonic()
        last_log = 0.0
        rounds = 0

        while True:
            if self._stop_event.is_set():
                raise RuntimeError("用户停止校准")
            for channel in active_channels:
                if self._stop_event.is_set():
                    raise RuntimeError("用户停止校准")
                sample = self._read_channel(port, channel)
                if m1_board is not None and channel == 0:
                    sample = read_m1_o2_sample(m1_board)
                if sample is not None:
                    self._handler.add_data(
                        channel=self._channel_name(channel),
                        o2_partial=sample["o2_partial"],
                        zos_temp=sample["zos_temp"],
                        gas_pressure=sample["gas_pressure"],
                        o2_percent=sample["o2_percent"],
                        zos_rh=sample["zos_rh"],
                        sht_temp=sample["sht_temp"],
                        sht_rh=sample["sht_rh"],
                    )

                status = self._handler.get_status()
                if phase == "span" and status.get("need_air"):
                    self._log_phase_final_progress(phase, target_points, status)
                    return
                if phase == "air" and status.get("completed"):
                    self._log_phase_final_progress(phase, target_points, status)
                    return

                elapsed = time.monotonic() - started
                if elapsed > timeout:
                    counts = status.get("phase_counts", {}).get(phase, {})
                    raise TimeoutError(
                        f"{phase}采样超时；各通道点数：{counts}"
                    )
                self._stop_event.wait(sample_interval)

            rounds += 1
            if m1_board is not None and rounds >= M1_O2_MAX_ROUNDS:
                counts = self._handler.get_status().get("phase_counts", {}).get(phase, {})
                missing = m1_o2_missing_points({
                    self._channel_name(ch): counts.get(self._channel_name(ch), 0)
                    for ch in active_channels
                })
                if missing:
                    raise RuntimeError(missing)

            # Report only after one full REF + M1..M8 scan. Logging inside the
            # channel loop exposed a mid-scan snapshot and made later channels
            # appear to be one sample behind even when the scan was healthy.
            elapsed = time.monotonic() - started
            if elapsed - last_log >= 10:
                counts = self._handler.get_status().get("phase_counts", {}).get(phase, {})
                progress = "，".join(
                    f"{self._channel_name(ch)}={counts.get(self._channel_name(ch), 0)}/{target_points}"
                    for ch in active_channels
                )
                self._send_text(f"{phase}采样进度（整轮扫描完成）：{progress}")
                last_log = elapsed

    def _log_phase_final_progress(self, phase, target_points, status=None):
        """Log an explicit per-channel snapshot when a sampling phase finishes."""
        status = status or self._handler.get_status()
        counts = status.get("phase_counts", {}).get(phase, {})
        channel_counts = {
            self._channel_name(channel): counts.get(self._channel_name(channel), 0)
            for channel in self._active_channels
        }
        progress = "，".join(
            f"{name}={count}/{target_points}" for name, count in channel_counts.items()
        )
        incomplete = [
            f"{name}({count}/{target_points})"
            for name, count in channel_counts.items()
            if count < target_points
        ]
        result = (
            "全部通道达到目标点数"
            if not incomplete
            else f"未达标通道：{'、'.join(incomplete)}"
        )
        phase_label = "Span" if phase == "span" else "空气"
        self._send_text(f"{phase_label}采样最终进度：{progress}；{result}")

    def _restore_safe_gas_state(self):
        first_error = None
        for args in (
            (4, 9, False, "退出ZOS校准态"),
            (3, 2, False, "关闭UGC Span阀"),
            (3, 1, False, "关闭UGC N2阀"),
            (3, 0, True, "恢复UGC空气阀"),
        ):
            try:
                self._set_coil(*args)
            except Exception as exc:
                logger.exception(f"{self.name}: 安全收尾命令失败")
                first_error = first_error or exc
        return first_error

    def _finish_running_state(self):
        global_setting.set_setting("is_calibrating", False)
        global_setting.set_setting("current_calibration_type", None)
        with self._state_lock:
            self._running = False
        self._finished_event.set()

    def _backup_o2_config(self, handler, calibration_type, snapshot_label):
        """Create a best-effort O2 snapshot outside the calibration handler."""
        config_path = getattr(handler, "config_path", None)
        if not config_path:
            logger.warning(f"{self.name}: O2校准处理器未提供config_path，跳过配置备份")
            return None
        try:
            backup_path = snapshot_calibration_config(
                config_path,
                calibration_type,
                "o2",
                snapshot_label,
            )
            if backup_path is not None:
                logger.info(f"{self.name}: O2配置快照已保存: {backup_path}")
            return backup_path
        except Exception:
            logger.exception(f"{self.name}: O2配置快照保存失败，不中断校准")
            return None

    def abort_pending_calibration(self):
        """Release an unfinished Span→Air calibration after a downstream failure."""
        self._stop_event.set()
        handler = self._handler
        if handler is not None and getattr(handler, "is_active", False):
            try:
                handler.reset()
            except Exception:
                logger.exception(f"{self.name}: 清理未完成O2校准状态失败")
        self._finish_running_state()

    def run_span_only(self, resolve, reject):
        """Collect Span data, then hand the active handler to the full Air workflow."""
        self._run_span_only(resolve, reject, switch_to_air=True)

    def run_span_only_keep_span(self, resolve, reject):
        """Reuse the CO2 Span path, then keep it open until the Air switch."""
        self._run_span_only(
            resolve,
            reject,
            switch_to_air=False,
            span_path_prepared=True,
        )

    def run_span_standalone(self, resolve, reject):
        """Run and save only O2 Span, without continuing into the Air stage."""

        def finish_span(handler):
            failure = None
            try:
                self._backup_o2_config(handler, "span", "before_overwrite")
                handler.finish_span_only()
                status = handler.get_status()
                if status.get("failed"):
                    raise RuntimeError(
                        "O2 Span独立校准全部通道失败："
                        f"{status.get('failure_reason') or '未知原因'}"
                    )
                self._backup_o2_config(
                    handler,
                    "span",
                    (
                        "result_partial_pending_air"
                        if status.get("partial_success")
                        else "result_success_pending_air"
                    ),
                )
                reload_o2_compensation_config()
                if status.get("partial_success"):
                    self._send_text(
                        "O2 Span独立校准部分通道成功；"
                        f"成功={status.get('passed_channels', [])}，"
                        f"失败={status.get('failed_channels', {})}。"
                        "成功通道进入待Air配对状态，失败通道保留原配置"
                    )
                else:
                    self._send_text(
                        "O2 Span独立校准采样完成，状态为PENDING_AIR；"
                        "必须在配对时限内继续执行一次独立Air空气校准"
                    )
            except Exception as exc:
                failure = exc
                logger.exception(f"{self.name}: 保存独立O2 Span结果失败")
            finally:
                cleanup_error = self._restore_safe_gas_state()
                self._finish_running_state()
                if cleanup_error is not None and failure is None:
                    failure = RuntimeError(f"O2 Span安全收尾失败：{cleanup_error}")

            if failure is not None:
                reject(failure)
            else:
                resolve(True)

        self._run_span_only(
            finish_span,
            reject,
            switch_to_air=False,
        )

    def _run_span_only(
        self,
        resolve,
        reject,
        switch_to_air,
        span_path_prepared=False,
    ):
        with self._state_lock:
            if self._running:
                reject("O2 Span+空气校准正在运行")
                return
            if (
                self._stop_event.is_set()
                or global_setting.get_setting("calibration_cancel_requested", False)
            ):
                self._finished_event.set()
                reject("实验停止，取消启动O2 Span校准")
                return
            self._running = True
        self._finished_event.clear()
        failure = None
        try:
            port = global_setting.get_setting("port", None)
            if port is None:
                raise RuntimeError("未选择串口，无法执行O2 Span校准")
            active_channels = self._get_active_channels()
            m1_board = global_setting.get_setting(BOARD_KEY) if 0 in active_channels else None
            target_points = M1_O2_POINTS if m1_board is not None else self._target_points()
            sample_interval = self._sample_interval()
            span_value = self._span_value()
            self._send_span_values(span_value)
            if not active_channels:
                raise RuntimeError("未配置已启用笼位，无法执行O2 Span校准")
            self._active_channels = tuple(active_channels)
            handler_channels = [self._channel_name(channel) for channel in active_channels]
            start_span_o2_calibration(
                target_points=target_points,
                span_value=span_value,
                channels=handler_channels,
            )
            self._handler = get_o2_calibration_handler(
                target_points=target_points,
                channels=handler_channels,
            )

            global_setting.set_setting("is_calibrating", True)
            global_setting.set_setting("current_calibration_type", self.name)
            self._send_text(
                f"开始 O2 Span阶段；Span标准气 {span_value:g}%，"
                f"每路目标 {target_points} 点，通道间隔 {sample_interval:g} 秒"
            )

            if not span_path_prepared:
                if m1_board is not None:
                    m1_board.begin_calibration(reduce_flow=True)
                self._set_coil(4, 9, True, "切换ZOS校准采样状态")
                if m1_board is not None:
                    m1_board.switch_to_calibration_gas()
                self._set_coil(3, 2, True, "开启UGC Span标准气")
                self._set_coil(3, 0, False, "关闭UGC空气阀")
                self._set_coil(3, 1, False, "关闭UGC N2阀")
            else:
                if m1_board is not None and not m1_board.calibration_active:
                    m1_board.begin_calibration(reduce_flow=True)
                    m1_board.switch_to_calibration_gas()
                self._send_text("复用CO2 Span阶段已稳定的气路，不重复切阀")
            self._emit_calibration_time("set_start_span_calibration_time")
            if not span_path_prepared:
                self._wait_for_gas_flush("Span", self.SPAN_PURGE_SECONDS)
            self._sample_phase("span", target_points, sample_interval, m1_board=m1_board)
            if m1_board is not None:
                m1_board.finish_calibration()
            self._emit_calibration_time("set_stop_span_calibration_time")

            status = self._handler.get_status()
            if not status.get("need_air"):
                raise RuntimeError("O2 Span采样未完成，不能进入Air空气校准")

            if switch_to_air:
                # Backward-compatible route used by the historical O2-only
                # startup mode.
                self._set_coil(3, 0, True, "开启UGC空气阀")
                self._set_coil(3, 2, False, "关闭UGC Span阀")
                self._set_coil(3, 1, False, "关闭UGC N2阀")
                self._send_text("O2 Span采样完成，移交完整Air空气校准流程")
            else:
                self._send_text(
                    "O2 Span采样完成，保持Span气路，准备切换Air空气校准"
                )
        except Exception as exc:
            failure = exc
            logger.exception(f"{self.name} Span阶段失败")

        if failure is not None:
            self._restore_safe_gas_state()
            self.abort_pending_calibration()
            reject(failure)
            return
        resolve(self._handler)

    def prepare_air_path(self, resolve, reject):
        """Switch from the completed O2 Span stage to the shared Air stage."""
        if self.is_stop_requested():
            reject("已收到停止请求，取消切换Air空气校准气路")
            return
        try:
            self._set_coil(3, 0, True, "开启UGC空气阀")
            self._set_coil(3, 2, False, "关闭UGC Span阀")
            self._set_coil(3, 1, False, "关闭UGC N2阀")
            # The CO2 Span worker clears the shared calibration flag during
            # its own finish callback.  Restore ownership for the remaining
            # O2 Span -> shared Air transition; UFC stays running throughout.
            global_setting.set_setting("is_calibrating", True)
            global_setting.set_setting("current_calibration_type", self.name)
            self._send_text(
                "O2 Span完成，已切换空气气路，开始O2/CO2同时Air采集"
            )
        except Exception as exc:
            reject(exc)
            return
        resolve()

    def complete_after_full_air(self, resolve, reject):
        """Validate and finish the combined workflow after full Air calibration."""
        failure = None
        try:
            status = self._handler.get_status() if self._handler is not None else {}
            if not status.get("completed"):
                raise RuntimeError("完整Air空气校准结束，但O2校准配置未完成")
            reload_o2_compensation_config()
            if status.get("failed"):
                self._send_text(
                    "O2 Span+Air流程结束，但O2校准失败；"
                    f"原因：{status.get('failure_reason') or '未知'}；"
                    "不得显示为完整校准完成"
                )
            elif status.get("partial_success"):
                self._send_text(
                    "O2 Span+Air仅部分通道校准成功；"
                    f"成功={status.get('passed_channels', [])}，"
                    f"失败={status.get('failed_channels', {})}；"
                    "失败通道保留原配置"
                )
            elif status.get("validation_status") == "PENDING_AIR":
                self._send_text(
                    "O2 Span+Air两点参数已生成，状态为PENDING_AIR；"
                    "请再执行一次独立Air空气复核后启用新参数"
                )
            elif status.get("calibrated"):
                self._send_text(
                    f"O2 Span+完整Air空气校准完成，干基空气锁定值 "
                    f"{status.get('air_lock')}%"
                )
            else:
                self._send_text(
                    "O2 Span+Air流程结束，但O2最终状态未确认；"
                    "不得显示为完整校准完成"
                )
        except Exception as exc:
            failure = exc
            logger.exception(f"{self.name}: 完整Air空气校准收尾失败")
        finally:
            self._finish_running_state()

        if failure is not None:
            reject(failure)
        else:
            resolve(True)

    def run(self, resolve, reject):
        with self._state_lock:
            if self._running:
                reject("O2 Span+空气校准正在运行")
                return
            if (
                self._stop_event.is_set()
                or global_setting.get_setting("calibration_cancel_requested", False)
            ):
                self._finished_event.set()
                reject("实验停止，取消启动O2 Span+空气校准")
                return
            self._running = True
        self._finished_event.clear()
        failure = None
        with_co2 = bool(global_setting.get_setting("startup_calibration_mode") == "co2_o2_span_air")
        try:
            port = global_setting.get_setting("port", None)
            if port is None:
                raise RuntimeError("未选择串口，无法执行O2 Span+空气校准")
            target_points = self._target_points()
            sample_interval = self._sample_interval()
            span_value = self._span_value()
            self._send_span_values(span_value)
            active_channels = self._get_active_channels()
            if not active_channels:
                raise RuntimeError("未配置已启用笼位，无法执行O2 Span+空气校准")
            self._active_channels = tuple(active_channels)
            handler_channels = [self._channel_name(channel) for channel in active_channels]
            start_span_o2_calibration(
                target_points=target_points,
                span_value=span_value,
                channels=handler_channels,
            )
            self._handler = get_o2_calibration_handler(
                target_points=target_points,
                channels=handler_channels,
            )
            self._backup_o2_config(
                self._handler,
                "air",
                "before_overwrite",
            )

            global_setting.set_setting("is_calibrating", True)
            global_setting.set_setting("current_calibration_type", self.name)
            self._send_text(
                f"开始 O₂ Span+空气校准；Span标准气 {span_value:g}%，"
                f"每路目标 {target_points} 点，通道间隔 {sample_interval:g} 秒"
            )

            # Span phase: use the certified concentration configured by the operator.
            self._set_coil(4, 9, True, "切换ZOS校准采样状态")
            self._set_coil(3, 2, True, "开启UGC Span标准气")
            self._set_coil(3, 0, False, "关闭UGC空气阀")
            self._set_coil(3, 1, False, "关闭UGC N2阀")
            self._emit_calibration_time("set_start_span_calibration_time")
            self._wait_for_gas_flush("Span", self.SPAN_PURGE_SECONDS)
            self._sample_phase("span", target_points, sample_interval)
            self._emit_calibration_time("set_stop_span_calibration_time")
            self._send_text("Span采样完成，切换空气阶段")

            # Air phase starts only after every channel has enough Span points.
            self._set_coil(3, 0, True, "开启UGC空气阀")
            self._set_coil(3, 2, False, "关闭UGC Span阀")
            self._set_coil(3, 1, False, "关闭UGC N2阀")
            self._emit_calibration_time("set_start_air_calibration_time")
            self._wait_for_gas_flush("空气", self.AIR_PURGE_SECONDS)
            self._sample_phase("air", target_points, sample_interval)

            status = self._handler.get_status()
            if not status.get("completed"):
                raise RuntimeError("O2校准未完成，配置文件未更新")
            reload_o2_compensation_config()
            if status.get("failed"):
                outcome = {
                    "status": "o2_failed",
                    "display_status": "Air空气校准结束（O2失败）",
                    "message": (
                        "O2 Span+Air流程结束，但O2校准失败："
                        f"{status.get('failure_reason') or '未知'}"
                    ),
                }
            elif status.get("partial_success"):
                self._backup_o2_config(
                    self._handler,
                    "air",
                    "result_partial",
                )
                outcome = {
                    "status": "partial_success",
                    "display_status": "Air空气校准部分成功",
                    "message": (
                        "O2 Span+Air仅部分通道校准成功："
                        f"成功={status.get('passed_channels', [])}，"
                        f"失败={status.get('failed_channels', {})}；"
                        "失败通道保留原配置"
                    ),
                }
            elif status.get("validation_status") == "PENDING_AIR":
                self._backup_o2_config(
                    self._handler,
                    "air",
                    "result_pending_air",
                )
                outcome = {
                    "status": "pending_air",
                    "display_status": "Air空气校准待独立Air复核",
                    "message": (
                        "O2 Span+Air两点参数已生成，状态为PENDING_AIR；"
                        "请再执行一次独立Air空气复核后启用新参数"
                    ),
                }
            elif status.get("calibrated"):
                self._backup_o2_config(
                    self._handler,
                    "air",
                    "result_success",
                )
                outcome = {
                    "status": "passed",
                    "display_status": "Air空气校准完成",
                    "message": "O2 Span+Air校准已通过",
                }
            else:
                outcome = {
                    "status": "o2_failed",
                    "display_status": "Air空气校准结束（O2状态未确认）",
                    "message": "O2 Span+Air流程结束，但O2最终状态未确认",
                }
            self._emit_calibration_time(
                "set_stop_air_calibration_time",
                outcome=outcome,
            )
            if status.get("validation_status") == "PENDING_AIR":
                self._send_text(
                    "Span+空气两点参数已生成，状态为PENDING_AIR；"
                    "请再执行一次独立Air空气复核后启用新参数"
                )
            elif status.get("partial_success"):
                self._send_text(
                    "Span+空气校准部分成功；"
                    f"成功={status.get('passed_channels', [])}，"
                    f"失败={status.get('failed_channels', {})}；"
                    "失败通道保留原配置"
                )
            elif status.get("calibrated"):
                self._send_text(
                    f"Span+空气校准完成，干基空气锁定值 "
                    f"{status.get('air_lock')}%"
                )
            else:
                self._send_text(
                    "Span+空气流程结束，但O2校准失败或状态未确认"
                )
        except Exception as exc:
            failure = exc
            logger.exception(f"{self.name}失败")
        finally:
            cleanup_error = self._restore_safe_gas_state()
            global_setting.set_setting("is_calibrating", False)
            global_setting.set_setting("current_calibration_type", None)
            with self._state_lock:
                self._running = False
            self._finished_event.set()
            if cleanup_error is not None and failure is None:
                failure = RuntimeError(f"校准安全收尾失败：{cleanup_error}")

        if failure is not None:
            reject(failure)
        else:
            resolve(True)
