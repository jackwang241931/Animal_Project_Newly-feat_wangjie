"""Indirect-calorimetry values for one completed cage sampling epoch.

Flow is stored in sccm and gas concentrations in percent.  The calculation
uses the matched reference-gas readings already attached to the epoch.
Missing or non-physical inputs must not become a plausible zero result.
"""

import math
import statistics
from collections import defaultdict, deque
from collections.abc import Mapping


METABOLISM_COLUMNS = (
    ("vo2_consumption", "VO2氧耗量(L/min)"),
    ("vco2_production", "VCO2二氧化碳产生量(L/min)"),
    ("rer_rq", "RER呼吸熵"),
    ("ee_energy_expenditure", "EE能量消耗(kcal/hr)"),
)
RER_FILTERED_COLUMN = ("rer_rq_filtered", "RER呼吸熵（5点中位数）")


class RerMedianFilter:
    """Smooth RER per cage without changing the original calculated value."""

    def __init__(self, window_size=5):
        if window_size < 1 or window_size % 2 == 0:
            raise ValueError("window_size must be a positive odd number")
        self._window_size = window_size
        self._windows = defaultdict(lambda: deque(maxlen=self._window_size))

    def reset(self):
        self._windows.clear()

    def update(self, cage_number, raw_rer):
        value = _number(raw_rer)
        if value is None:
            self._windows.pop(cage_number, None)
            return None
        window = self._windows[cage_number]
        window.append(value)
        return float(statistics.median(window))


def _number(value):
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def adjust_reference_co2(reference_co2, subtract_value=0.0125):
    """Apply the configured percentage-point correction to reference CO2."""
    reference = _number(reference_co2)
    subtraction = _number(subtract_value)
    if reference is None or subtraction is None:
        return None
    return reference - subtraction


def calculate_epoch_metabolism(values: Mapping):
    """Return VO2, VCO2, RER and EE, preserving calculated negative values.

    Haldane nitrogen balance: Vi = Vo * (1-FeO2-FeCO2)/(1-FiO2-FiCO2).
    EE uses the CV1=3.941 and CV2=1.106: 60 * (CV1*VO2 + CV2*VCO2).
    """
    unavailable = {name: None for name, _ in METABOLISM_COLUMNS}
    flow = _number(values.get("UFC_flow_num"))
    fi_o2 = _number(values.get("reference_dry_basis_oxygen_num"))
    fi_co2 = _number(values.get("reference_CO2_num"))
    fe_o2 = _number(values.get("ZOS_dry_basis_oxygen_num"))
    fe_co2 = _number(values.get("UGC_CO2_num"))
    if any(value is None for value in (flow, fi_o2, fi_co2, fe_o2, fe_co2)):
        return unavailable
    if flow <= 0 or any(not 0 <= value <= 100 for value in (fi_o2, fi_co2, fe_o2, fe_co2)):
        return unavailable

    vo = flow / 1000.0  # sccm -> L/min
    fi_o2, fi_co2, fe_o2, fe_co2 = (value / 100.0 for value in (fi_o2, fi_co2, fe_o2, fe_co2))
    ni = 1.0 - fi_o2 - fi_co2
    no = 1.0 - fe_o2 - fe_co2
    if ni <= 0 or no <= 0:
        return unavailable
    vi = vo * no / ni
    vo2 = vi * fi_o2 - vo * fe_o2
    vco2 = vo * fe_co2 - vi * fi_co2
    return {
        "vo2_consumption": vo2,
        "vco2_production": vco2,
        "rer_rq": vco2 / vo2 if vo2 != 0 else None,
        "ee_energy_expenditure": 60.0 * (3.941 * vo2 + 1.106 * vco2),
    }
