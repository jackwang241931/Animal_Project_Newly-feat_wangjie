"""Gas measurement and control for station 05, channel 01."""

from dataclasses import dataclass, field, replace
from math import isfinite
from struct import unpack
from threading import Event
from time import monotonic

from loguru import logger

from public.config_class.global_setting import global_setting
from public.function.Modbus.response_match import matches_ufc_status_response
from public.function.ufc_flow_control import MAX_M1_FLOW, MIN_M1_FLOW, flow_value


BOARD_KEY = "parallel_m1_board"
BOARD_SOURCE = "05-01"
STARTUP_WARMUP_SECONDS = 60.0
PUMP_CONFIRM_TIMEOUT_SECONDS = 10.0
PUMP_CONFIRM_POLL_SECONDS = 1.0
M1_EPOCH_COLUMNS = (
    ("m1_gas_source", "M1气体来源", " TEXT "),
    ("m1_gas_status", "M1气体采集状态", " TEXT "),
    ("m1_flow_target", "M1目标流量(mL/min)", " INTEGER "),
    ("m1_gas_frame", "M1原始气体报文", " TEXT "),
)


@dataclass(frozen=True)
class M1Reading:
    status: str
    values: dict = field(default_factory=dict)
    frame: str | None = None
    target_flow: int | None = None


def decode_m1_frame(frame, calculate_crc):
    if len(frame) != 47 or frame[:3] != b"\x05\x04\x2a":
        raise ValueError("站点、功能码或数据长度错误")
    if calculate_crc(frame[:-2]) != frame[-2:]:
        raise ValueError("CRC错误")

    pp_o2, probe_temp, pressure, oxygen, oxygen_status, sht_temp, humidity = unpack(
        ">IiIIIiI", frame[3:31]
    )
    co2_ready = frame[31] == 1
    co2_ppm = int.from_bytes(frame[39:41], "big")
    flow, = unpack(">f", frame[41:45])
    # 原系统区分故障和有效读数。无效字段留空，零流量仍是实测值。
    temperature_missing = {0, -1, -2147483648, 2147483647}
    values = {
        "UFC_flow_num": flow if isfinite(flow) and flow >= 0 else None,
        "UGC_flow_num_1": "正常" if co2_ready else "故障",
        "UGC_CO2_num": co2_ppm / 10000 if co2_ready else None,
        "ZOS_oxygen_partial_pressure": pp_o2 / 10 if oxygen_status == 0 and 0 < pp_o2 <= pressure else None,
        "ZOS_zos_temperature_num": probe_temp / 10 if probe_temp not in temperature_missing else None,
        # 新板压力为 mbar，现有 M1 补偿和气压计算用 kPa。
        "ZOS_gas_pressure": pressure / 100 if 0 < pressure < 0x7fffffff else None,
        "ZOS_oxygen_num": oxygen / 10000 if oxygen_status == 0 and 0 < oxygen <= 1000000 else None,
        "ZOS_fault_code": oxygen_status,
        "ZOS_oxygen_temperature_2_num": sht_temp / 10 if sht_temp not in temperature_missing else None,
        "ZOS_oxygen_humidity_num": humidity / 10 if 0 < humidity <= 1000 else None,
    }
    status = "正常" if all(value is not None for value in values.values()) else "部分测量无效"
    return M1Reading(status, values, frame.hex(" ").upper())


class ParallelM1Board:
    def __init__(self, target_flow, report_status, *, confirm_pump_after_start=True):
        self.target_flow = flow_value(target_flow, minimum=MIN_M1_FLOW, maximum=MAX_M1_FLOW)
        self.report_status = report_status
        self.confirm_pump_after_start = confirm_pump_after_start
        self._cancelled = Event()
        self._prepared = False
        self._enable_requested = False
        self._enable_attempted = False
        self._ready = False
        self._warmup_until = 0.0
        self._touched = False
        self._close_attempted = False
        self._close_confirmed = None
        self._startup_status = "新板尚未启动"
        self._calibration_q1 = None
        self.co2_calibration_status = {}

    def cancel(self):
        self._cancelled.set()

    def is_stopping(self):
        return self._cancelled.is_set() or bool(global_setting.get_setting("ufc_emergency_shutdown_active"))

    def _report(self, message, *, failed=False):
        log = logger.warning if failed else logger.info
        log(message)
        try:
            self.report_status(message)
        except Exception:
            logger.exception("05-01 状态无法发送到界面")

    @staticmethod
    def _send(modbus, slave, function, payload):
        data = [f"{byte:02X}" for byte in bytes.fromhex(payload)]
        response, _, ok, _ = modbus.send_command(
            slave_id=slave, function_code=function, data_hex_list=data, is_parse_response=False,
        )
        return (response or b""), ok, data

    def _write(self, modbus, function, payload, *, shutdown=False, attempts=2):
        for attempt in range(attempts):
            if not shutdown and self.is_stopping():
                return False
            try:
                response, ok, data = self._send(modbus, "05", function, payload)
                request = modbus.build_frame("05", function, data)
                if ok and response and response == request:
                    return True
            except Exception:
                logger.exception("05-01 指令 {} {} 收发异常", function, payload)
            if attempt + 1 < attempts:
                logger.warning("05-01 指令 {} {} 未获得匹配回显，重试一次", function, payload)
        return False

    def _run_locked(self, operation, *, shutdown=False):
        modbus = global_setting.get_setting("modbus")
        lock = global_setting.get_setting("serial_lock")
        if modbus is None or lock is None or not lock.acquire(timeout=1.0):
            return False
        try:
            if self.is_stopping() and not shutdown:
                return False
            return operation(modbus)
        except Exception:
            logger.exception("05-01 操作失败")
            return False
        finally:
            lock.release()

    def _start_failed(self, step, *, message=None):
        self._startup_status = message or f"新板启动未确认，需现场重启（{step}）"
        self._report(self._startup_status, failed=True)
        raise RuntimeError(self._startup_status)

    @property
    def startup_complete(self):
        return self._ready and not self.is_stopping() and monotonic() >= self._warmup_until

    def prepare(self):
        """After the legacy reference setpoint and before starting the pump."""
        def write_setup(modbus):
            self._touched = True
            for function, payload in (("05", "01000000"), ("06", "013D0000"),
                                      ("06", f"0130{self.target_flow:04X}")):
                if not self._write(modbus, function, payload):
                    return False
            self._prepared = True
            return True

        if not self._run_locked(write_setup) and not self.is_stopping():
            self._start_failed("抽笼、旁路或目标流量设置")

    def enable(self, pump_already_on, *, pump_start_acknowledged=False):
        """Use the UFC pump state, or a matching start echo in test mode."""
        if not self._prepared or self._enable_attempted or self.is_stopping():
            return
        self._enable_requested = True
        self._enable_attempted = True

        skip_pump_poll = not self.confirm_pump_after_start and pump_start_acknowledged
        # Poll outside the serial lock while the pump reports its new state.
        if not pump_already_on and not skip_pump_poll:
            deadline = monotonic() + PUMP_CONFIRM_TIMEOUT_SECONDS
            while not self.is_stopping():
                result = self._run_locked(lambda modbus: self._send(modbus, "02", "01", "0000000C"))
                if result:
                    response, ok, _ = result
                    if ok and matches_ufc_status_response(response) and response[3] & 0x04:
                        break
                remaining = deadline - monotonic()
                if remaining <= 0:
                    self._start_failed(
                        "UFC 气泵状态未确认",
                        message="UFC 气泵状态未确认，请检查气泵及通讯",
                    )
                self._cancelled.wait(min(PUMP_CONFIRM_POLL_SECONDS, remaining))
            if self.is_stopping():
                return
        elif not pump_already_on:
            self._report("UFC 开泵指令已收到匹配回显，按联调配置跳过开泵后的状态复查")

        def enable_after_pump_check(modbus):
            enabled = self._write(modbus, "05", "0108FF00") and self._write(modbus, "05", "0104FF00")
            if enabled:
                self._warmup_until = monotonic() + STARTUP_WARMUP_SECONDS
            self._ready = enabled
            return "enabled" if enabled else "write_failed"

        result = self._run_locked(enable_after_pump_check)
        if self.is_stopping():
            return
        if result == "write_failed":
            self._start_failed("运行使能或开启闭环")
        elif result == "enabled":
            self._report(f"05-01 已启动，M1目标流量 {self.target_flow} mL/min")
        else:
            self._start_failed("获取串口或执行启动指令")

    def confirm_pump_on(self):
        """Continue a pending startup when the periodic UFC check reports the pump on."""
        if self._enable_requested:
            self.enable(pump_already_on=True)

    def set_target_flow(self, value, *, check):
        target = flow_value(value, minimum=MIN_M1_FLOW, maximum=MAX_M1_FLOW)
        if not self._ready or monotonic() < self._warmup_until:
            raise RuntimeError("05-01 尚未完成启动或预热，暂不能调流")

        def write_target(modbus):
            check()
            if self._calibration_q1 is not None:
                raise RuntimeError("05-01 正在校准，请在校准结束后调整目标流量")
            if target == self.target_flow:
                return True
            if not self._write(modbus, "06", f"0130{target:04X}"):
                return False
            self.target_flow = target
            return True

        if not self._run_locked(write_target):
            raise RuntimeError("05-01 流量设定未获得确认")
        return target

    @property
    def calibration_active(self):
        return self._calibration_q1 is not None

    def begin_calibration(self, *, reduce_flow):
        if not self._ready and self._enable_requested and not self._enable_attempted:
            self.enable(pump_already_on=False)
        if not self._ready or self.is_stopping():
            raise RuntimeError(f"05-01 无法进入校准：{self._startup_status}")

        def prepare(modbus):
            if self.calibration_active:
                return False
            self._calibration_q1 = self.target_flow
            if not reduce_flow or self.target_flow == 900:
                return True
            if not self._write(modbus, "06", "01300384"):
                return False
            self.target_flow = 900
            return True

        if not self._run_locked(prepare):
            raise RuntimeError("05-01 校准降流未确认")

    def switch_to_calibration_gas(self):
        if not self.calibration_active or not self._run_locked(
                lambda modbus: self._write(modbus, "05", "0100FF00")):
            raise RuntimeError("05-01 P2 切换汇流未确认")

    def _restore_calibration(self, modbus, *, shutdown=False):
        q1 = self._calibration_q1
        if q1 is None:
            return True
        cage_ok = self._write(modbus, "05", "01000000", shutdown=shutdown)
        # A timed-out write can still have reached the board. Always restore Q1.
        flow_ok = self._write(modbus, "06", f"0130{q1:04X}", shutdown=shutdown)
        if flow_ok:
            self.target_flow = q1
        if cage_ok and flow_ok:
            self._calibration_q1 = None
            self._report(f"05-01 已切回抽笼并恢复 Q1 {q1} mL/min")
            return True
        self._report(
            f"05-01 校准收尾未确认（切回抽笼={cage_ok}，恢复 Q1={flow_ok}）",
            failed=True,
        )
        return False

    def finish_calibration(self):
        if self.calibration_active and not self.is_stopping():
            if not self._run_locked(self._restore_calibration):
                raise RuntimeError("05-01 切回抽笼或恢复 Q1 未确认")

    def set_co2_standard(self, ppm):
        if not 0 <= ppm <= 0xFFFF:
            raise ValueError("05-01 CO₂ 标气浓度超出寄存器范围")
        return self._run_locked(
            lambda modbus: self._write(modbus, "06", f"0112{ppm:04X}", attempts=1)
        )

    def trigger_co2_calibration(self, phase):
        register = {"zero": "0110", "span": "0111"}[phase]
        return self._run_locked(
            lambda modbus: self._write(modbus, "06", f"{register}0000", attempts=1)
        )

    def read_co2_calibration_status(self):
        def read_status(modbus):
            frame, ok, _ = self._send(modbus, "05", "04", "01A10001")
            if ok and len(frame) == 7 and frame[:3] == b"\x05\x04\x02":
                if modbus.calculate_crc(frame[:-2]) == frame[-2:]:
                    return int.from_bytes(frame[3:5], "big")
            return None

        status = self._run_locked(read_status)
        return None if status is False else status

    def read(self):
        if not self._ready:
            return M1Reading(self._startup_status)
        if monotonic() < self._warmup_until:
            return M1Reading("05-01 气路预热中")

        def read_measurements(modbus):
            frame, ok, _ = self._send(modbus, "05", "04", "01D00015")
            if not ok:
                return M1Reading("05-01回包超时或通信错误", frame=frame.hex(" ").upper() or None)
            try:
                return replace(decode_m1_frame(frame, modbus.calculate_crc), target_flow=self.target_flow)
            except ValueError as error:
                return M1Reading(f"05-01回包无效：{error}", frame=frame.hex(" ").upper() or None)

        return self._run_locked(read_measurements) or M1Reading("05-01采集已取消或串口忙")

    def close(self):
        """Try the board shutdown once plus one retry across all stop callers."""
        self.cancel()
        if not self._touched:
            return None
        if self._close_attempted:
            return bool(self._close_confirmed)

        def write_shutdown(modbus):
            if self._close_attempted:
                return None
            self._close_attempted = True
            self._ready = False
            restored = self._restore_calibration(modbus, shutdown=True)
            closed = self._write(modbus, "06", "012BA55A", shutdown=True)
            return restored and closed

        result = self._run_locked(write_shutdown, shutdown=True)
        if result is not None:
            self._close_confirmed = bool(result)
            if result:
                self._report("05-01 已确认关断")
            else:
                self._report("新板关断未确认，需现场重启", failed=True)
        return self._close_confirmed
