"""1227 calibration rules for the 05-01 branch."""

from collections import deque
from math import isfinite
from time import monotonic, sleep

from public.config_class.global_setting import global_setting
from public.function.ufc_flow_control import m1_co2_tolerances_ppm


M1_O2_POINTS = 25
M1_O2_MAX_ROUNDS = M1_O2_POINTS + 5


def read_m1_o2_sample(board):
    values = board.read().values
    fields = {
        "o2_partial": "ZOS_oxygen_partial_pressure",
        "zos_temp": "ZOS_zos_temperature_num",
        "gas_pressure": "ZOS_gas_pressure",
        "o2_percent": "ZOS_oxygen_num",
        "sht_temp": "ZOS_oxygen_temperature_2_num",
        "sht_rh": "ZOS_oxygen_humidity_num",
    }
    sample = {key: values.get(source) for key, source in fields.items()}
    # The new frame has one RH field. Do not mix it with an old M1 snapshot.
    sample["zos_rh"] = sample["sht_rh"]
    if values.get("ZOS_fault_code") != 0 or any(
        value is None or not isfinite(value) for value in sample.values()
    ):
        return None
    return sample


def m1_o2_missing_points(counts):
    missing = [f"{channel} {count}/{M1_O2_POINTS}" for channel, count in counts.items()
               if count < M1_O2_POINTS]
    return "05-01 O₂校准补采结束，缺少有效点：" + "，".join(missing) if missing else None


class M1Co2Calibration:
    def __init__(self, board, phase, stop_requested):
        self.board = board
        self.phase = phase
        self.stop_requested = stop_requested
        self.label = "CO₂校零" if phase == "zero" else "CO₂ Span"
        self.target = 0
        config = global_setting.get_setting("UFC_UGC_ZOS_config", {}) or {}
        zero_tolerance, span_tolerance = m1_co2_tolerances_ppm(config)
        self.tolerance = zero_tolerance if phase == "zero" else span_tolerance
        self.standard_pressure = float(config.get("PARAM", {}).get("standard_atmospheric_pressure", 101.325))
        self.max_variation = 1 if phase == "zero" else 5
        self.samples = deque()
        self.stable_since = None
        self.deadline = None
        self._record("等待采样", f"新一轮校准，允许偏差 {self.tolerance:g} ppm")

    def _record(self, status, detail):
        self.status = status
        self.board.co2_calibration_status[self.phase] = status
        self.board._report(
            f"05-01 {self.label}{status}：{detail}", failed=status in {"未确认", "失败"},
        )

    def abort(self):
        if self.status in {"等待采样", "等待确认"}:
            self._record("未确认", "校准阶段已终止")

    def _cancelled(self):
        return self.stop_requested() or self.board.is_stopping()

    def set_standard(self, ppm):
        self.target = ppm
        if not self.board.set_co2_standard(ppm):
            self._record("未确认", "0112 标气浓度写入无匹配回显")

    def _read_ppm(self):
        values = self.board.read().values
        co2, pressure = values.get("UGC_CO2_num"), values.get("ZOS_gas_pressure")
        if co2 is None or pressure is None or pressure <= 0:
            return None
        return round(co2 * 10000 * self.standard_pressure / pressure, 4)

    def observe_purge(self):
        if self.status == "等待采样" and not self._cancelled():
            return self._read_ppm()
        return None

    def sample(self):
        if self.status != "等待采样":
            return
        if self._cancelled():
            self._record("未确认", "流程已取消")
            return
        stamp = monotonic()
        if self.deadline is None:
            self.deadline = stamp + 300
        if stamp >= self.deadline:
            self._record("失败", "置换后 5 分钟内未满足浓度和稳定性要求")
            return
        value = self._read_ppm()
        if value is None or abs(value - self.target) > self.tolerance:
            self.samples.clear()
            self.stable_since = None
            return
        if self.samples and stamp - self.samples[-1][0] >= 30:
            self.samples.clear()
            self.stable_since = None
        self.samples.append((stamp, value))
        while len(self.samples) > 1 and stamp - self.samples[0][0] > 30:
            self.samples.popleft()
        readings = [sample for _, sample in self.samples]
        if max(readings) - min(readings) >= self.max_variation:
            self.samples.clear()
            self.samples.append((stamp, value))
            self.stable_since = stamp
            return
        if self.stable_since is None:
            self.stable_since = stamp
        if len(readings) >= 2 and stamp - self.stable_since >= 30:
            self._trigger_and_verify()

    def finish_sampling(self, sample_interval, sample_pair):
        while self.status == "等待采样":
            sample_pair()
            if self.status == "等待采样":
                remaining = max(sample_interval, 0.05)
                while remaining > 0 and not self._cancelled():
                    delay = min(remaining, 0.2)
                    sleep(delay)
                    remaining -= delay

    def _trigger_and_verify(self):
        if self._cancelled():
            self._record("未确认", "触发前已收到停止请求")
            return
        baseline = self.board.read_co2_calibration_status()
        if baseline in (1, 3):
            self._record("未确认", "01A1 显示探头仍有指令正在处理")
            return
        if self._cancelled() or not self.board.trigger_co2_calibration(self.phase):
            self._record("未确认", "未取得本次校准写入回显")
            return
        self._record("等待确认", "已收到本次写入回显，等待 01A1 和 D0 确认")
        # A station can retain 0004 across writes. Require evidence of a new
        # result if the previous status was already complete or unreadable.
        saw_fresh_state = baseline == 0
        deadline = monotonic() + 3
        sleep(1)
        while not self._cancelled() and monotonic() < deadline:
            status = self.board.read_co2_calibration_status()
            if monotonic() > deadline:
                break
            if status in (1, 3):
                saw_fresh_state = True
            elif status == 4 and saw_fresh_state:
                if self._cancelled():
                    break
                value = self._read_ppm()
                if value is None or abs(value - self.target) > self.tolerance:
                    self._record("未确认", f"D0复核未通过，补偿浓度={value} ppm，目标={self.target} ppm")
                else:
                    self._record("已确认", f"本次状态为0004，D0补偿浓度={value} ppm")
                return
            elif status not in (None, 4):
                self._record("未确认", f"01A1返回未识别状态 {status:04X}")
                return
            sleep(max(0, min(0.5, deadline - monotonic())))
        self._record("未确认", "01A1 未能确认本次操作完成")
