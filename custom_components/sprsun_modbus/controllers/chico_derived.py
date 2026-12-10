"""Calculated/derived sensor definitions and stateful trackers for CHICO controllers."""
from __future__ import annotations

from collections.abc import Mapping
import time
from typing import Any

from .derived_common import (
    DEFROST_AMBIENT_HOLD_SECONDS as DEFROST_AMBIENT_HOLD_SECONDS,
    DEFROST_AMBIENT_MAX_HOLD_SECONDS as DEFROST_AMBIENT_MAX_HOLD_SECONDS,
    IDLE_AMBIENT_MAX_HOLD_SECONDS as IDLE_AMBIENT_MAX_HOLD_SECONDS,
    OPERATING_STATE_OPTIONS,
    BaseCycleDerivedTracker,
    compute_coil_ambient_delta_value,
    compute_diff as _compute_diff,
    get_bit as _get_bit,
    get_filtered_ambient as _get_filtered_ambient,
    get_float as _get_float,
    get_int as _get_int,
    interpolate_piecewise_linear,
)
from .models import DerivedSensorSpec

_ECO_CURVE_KEYS: dict[str, tuple[tuple[str, ...], tuple[str, ...]]] = {
    "hot_water": (
        ("econ_water_ambi_1", "econ_water_ambi_2", "econ_water_ambi_3", "econ_water_ambi_4"),
        ("econ_water_temp_1", "econ_water_temp_2", "econ_water_temp_3", "econ_water_temp_4"),
    ),
    "cooling": (
        ("econ_cool_ambi_1", "econ_cool_ambi_2", "econ_cool_ambi_3", "econ_cool_ambi_4"),
        ("econ_cool_temp_1", "econ_cool_temp_2", "econ_cool_temp_3", "econ_cool_temp_4"),
    ),
    "heating": (
        ("econ_heat_ambi_1", "econ_heat_ambi_2", "econ_heat_ambi_3", "econ_heat_ambi_4"),
        ("econ_heat_temp_1", "econ_heat_temp_2", "econ_heat_temp_3", "econ_heat_temp_4"),
    ),
}


def compute_coil_ambient_delta(data: Mapping[str, Any] | None) -> float | None:
    """Return non-negative outdoor-to-coil frost delta (ambient - coil), 0.0 during defrost."""
    return compute_coil_ambient_delta_value(
        data,
        is_defrost=bool(_get_bit(data, "working_status_register", 7)),
    )


def compute_operating_state(data: Mapping[str, Any] | None) -> str | None:
    """Resolve human-readable CHICO operating state from status/output/control registers."""
    ws = _get_int(data, "working_status_register")
    out1 = _get_int(data, "output_symbol_1")
    if ws is None or out1 is None:
        return None

    if ws & (1 << 6):
        return "alarm"

    power_word = _get_int(data, "_control_0032")
    if power_word is not None and not (power_word & 1):
        return "off"

    if ws & (1 << 7):
        return "defrost"
    if ws & (1 << 4):
        return "antilegionella"

    out2 = _get_int(data, "output_symbol_2") or 0
    comp_on = bool(out1 & 1)
    heater_on = bool(out2 & ((1 << 5) | (1 << 7)))
    if not comp_on and not heater_on:
        return "idle"

    hw_demand = bool(ws & (1 << 0))
    heat_demand = bool(ws & (1 << 1))
    cool_demand = bool(ws & (1 << 5))

    if hw_demand and heat_demand:
        return "heating_hot_water"
    if hw_demand and cool_demand:
        return "cooling_hot_water"
    if hw_demand:
        return "hot_water"
    if heat_demand:
        return "heating"
    if cool_demand:
        return "cooling"

    if out2 & (1 << 6):
        return "hot_water"

    unit_mode = _get_int(data, "unit_mode")
    if unit_mode in (2, 4):
        return "cooling"
    if unit_mode == 0:
        return "hot_water"
    return "heating"


def _resolve_active_curve(data: Mapping[str, Any] | None) -> str:
    """Select active ECO curve ('hot_water', 'cooling', or 'heating') from current state."""
    ws = _get_int(data, "working_status_register") or 0
    out2 = _get_int(data, "output_symbol_2") or 0
    unit_mode = _get_int(data, "unit_mode")

    if (ws & (1 << 0)) or (out2 & (1 << 6)) or unit_mode == 0:
        return "hot_water"
    if (ws & (1 << 5)) or unit_mode in (2, 4):
        return "cooling"
    return "heating"


def _interpolate_eco_curve(data: Mapping[str, Any] | None, curve_name: str) -> float | None:
    """Compute piecewise-linear ECO curve setpoint for the given curve ('heating'/'cooling'/'hot_water')."""
    amb = _get_filtered_ambient(data)
    if amb is None:
        return None

    ambi_keys, temp_keys = _ECO_CURVE_KEYS[curve_name]

    points: list[tuple[float, float]] = []
    for ak, tk in zip(ambi_keys, temp_keys):
        x = _get_float(data, ak)
        y = _get_float(data, tk)
        if x is None or y is None:
            return None
        points.append((x, y))

    return interpolate_piecewise_linear(amb, points)


def compute_eco_curve_setpoint(data: Mapping[str, Any] | None) -> float | None:
    """Compute piecewise-linear ECO curve setpoint (E01-E24) for active mode & outdoor temp."""
    return _interpolate_eco_curve(data, _resolve_active_curve(data))


def compute_eco_heating_setpoint(data: Mapping[str, Any] | None) -> float | None:
    """Compute space heating ECO curve setpoint (E01-E04 / E13-E16) regardless of DHW charging."""
    return _interpolate_eco_curve(data, "heating")


def compute_eco_setpoint_delta(data: Mapping[str, Any] | None) -> float | None:
    """Return return-water (inlet) offset relative to space heating/cooling ECO curve setpoint."""
    inlet = _get_float(data, "inlet_temp")
    if inlet is None:
        return None
    active_curve = _resolve_active_curve(data)
    if active_curve == "cooling":
        eco = _interpolate_eco_curve(data, "cooling")
    else:
        eco = _get_float(data, "eco_heating_setpoint")
        if eco is None:
            eco = compute_eco_heating_setpoint(data)
    if eco is None:
        return None
    return round(inlet - eco, 2)


def compute_estimated_power(data: Mapping[str, Any] | None) -> float | None:
    """Estimate electrical input power (W) using an empirical 2-state physical model."""
    hz = _get_float(data, "compressor_frequency")
    if hz is None:
        return None

    chassis_on = bool(_get_bit(data, "output_symbol_2", 0))
    chassis_w = 43.0 if chassis_on else 0.0

    if hz <= 0:
        return round(90.0 + chassis_w, 1)

    tcond = _get_float(data, "cond_temp")
    tamb = _get_filtered_ambient(data)
    if tcond is None or tamb is None:
        return None

    lift = max(0.0, tcond - tamb)
    est = 256.85 - (5.51 * hz) + (26.11 * hz * (lift / 30.0)) + chassis_w
    return round(max(0.0, est), 1)


class ChicoDerivedTracker(BaseCycleDerivedTracker):
    """Stateful per-controller tracker for time-dependent CHICO derived sensors."""

    def update_ambient_filtered(self, data: Mapping[str, Any], now: float) -> float | None:
        """Freeze ambient temp during defrost and hold post-defrost for 7m of fan runtime (45m cap)."""
        return self.filter_ambient(
            _get_float(data, "ambient_temp"),
            defrost=bool(_get_bit(data, "working_status_register", 7)),
            fan_running=_get_bit(data, "output_symbol_1", 5),
            now=now,
        )

    def update_ambient_filtered_enhanced(self, data: Mapping[str, Any], now: float) -> float | None:
        """Filter upward ambient spikes during defrost and idle/standby (fan OFF) with 7m fan cooldown."""
        return self.filter_ambient_enhanced(
            _get_float(data, "ambient_temp"),
            defrost=bool(_get_bit(data, "working_status_register", 7)),
            fan_running=_get_bit(data, "output_symbol_1", 5),
            now=now,
        )

    def compute(self, data: Mapping[str, Any], now: float | None = None) -> dict[str, Any]:
        """Compute all derived sensor values from the current coordinator snapshot."""
        ts = time.time() if now is None else float(now)
        defrost_bit = _get_bit(data, "working_status_register", 7)
        comp_bit = _get_bit(data, "output_symbol_1", 0)
        fan_bit = _get_bit(data, "output_symbol_1", 5)
        heat_h = _get_bit(data, "output_symbol_2", 5)
        hw_h = _get_bit(data, "output_symbol_2", 7)
        heaters_on = None if (heat_h is None and hw_h is None) else bool(heat_h or hw_h)

        results = self.compute_cycle_metrics(
            _get_float(data, "ambient_temp"),
            defrost=defrost_bit,
            comp_on=comp_bit,
            fan_running=fan_bit,
            heaters_on=heaters_on,
            now=ts,
        )

        merged: dict[str, Any] = dict(data)
        if "ambient_temp_filtered" in results:
            merged["ambient_temp_filtered"] = results["ambient_temp_filtered"]
        if "ambient_temp_filtered_enhanced" in results:
            merged["ambient_temp_filtered_enhanced"] = results["ambient_temp_filtered_enhanced"]

        for spec in CHICO_DERIVED_SENSORS:
            if spec.key in results:
                continue
            val = spec.value_fn(merged)
            if val is not None:
                results[spec.key] = val
                merged[spec.key] = val

        return results


CHICO_DERIVED_SENSORS: tuple[DerivedSensorSpec, ...] = (
    DerivedSensorSpec(
        key="ambient_temp_filtered",
        name="Filtered Ambient Temperature",
        value_fn=lambda data: _get_float(data, "ambient_temp_filtered")
        if _get_float(data, "ambient_temp_filtered") is not None
        else _get_float(data, "ambient_temp"),
        unit="°C",
        device_class="temperature",
        state_class="measurement",
        diagnostic=False,
        enabled_default=True,
        suggested_display_precision=1,
        description=(
            "Outdoor temperature with defrost heat spikes filtered out: freezes the last valid "
            "ambient reading during defrost and for up to 7 minutes afterward until the sensor cools down."
        ),
        formula="ambient_temp held while defrost_active or within 7 min cooldown",
    ),
    DerivedSensorSpec(
        key="ambient_temp_filtered_enhanced",
        name="Filtered Ambient Temperature (Enhanced)",
        value_fn=lambda data: _get_float(data, "ambient_temp_filtered_enhanced")
        if _get_float(data, "ambient_temp_filtered_enhanced") is not None
        else _get_float(data, "ambient_temp"),
        unit="°C",
        device_class="temperature",
        state_class="measurement",
        diagnostic=False,
        enabled_default=True,
        suggested_display_precision=1,
        description=(
            "Outdoor temperature with both defrost and idle/standby heat-soak spikes filtered out: "
            "freezes upward spikes whenever the outdoor fan is off (defrost or idle, up to 4h idle cap) "
            "while still tracking real downward cooling, then holds for up to 7 minutes of fan runtime "
            "after restart until the sensor cools down."
        ),
        formula=(
            "ambient_temp held on upward spikes while defrost_active or fan_off "
            "(4h idle cap) and during 7 min fan-runtime cooldown"
        ),
    ),
    DerivedSensorSpec(
        key="operating_state",
        name="Operating State",
        value_fn=compute_operating_state,
        unit=None,
        device_class="enum",
        state_class="none",
        options=OPERATING_STATE_OPTIONS,
        diagnostic=False,
        enabled_default=True,
        description=(
            "Human-readable heat pump operating state derived from power, alarm, defrost, "
            "antilegionella, compressor, heater, and demand flags."
        ),
        formula="priority(alarm -> off -> defrost -> antilegionella -> active demand -> idle)",
    ),
    DerivedSensorSpec(
        key="eco_active_setpoint",
        name="ECO Curve Target Setpoint",
        value_fn=compute_eco_curve_setpoint,
        unit="°C",
        device_class="temperature",
        state_class="measurement",
        diagnostic=False,
        enabled_default=True,
        suggested_display_precision=1,
        description=(
            "Target water temperature calculated from CHICO Economic Mode curves (E01-E24) "
            "using the enhanced filtered ambient temperature and active mode (switches to DHW curve during hot water)."
        ),
        formula="linear_interp(E01..E12, E13..E24, ambient_temp_filtered_enhanced)",
    ),
    DerivedSensorSpec(
        key="eco_heating_setpoint",
        name="ECO Curve Heating Target",
        value_fn=compute_eco_heating_setpoint,
        unit="°C",
        device_class="temperature",
        state_class="measurement",
        diagnostic=False,
        enabled_default=True,
        suggested_display_precision=1,
        description=(
            "Space heating target water temperature calculated from CHICO Economic Mode curve "
            "(E01-E04 / E13-E16) using the enhanced filtered ambient temperature, independent of DHW charging."
        ),
        formula="linear_interp(E01..E04, E13..E16, ambient_temp_filtered_enhanced)",
    ),
    DerivedSensorSpec(
        key="eco_setpoint_delta",
        name="ECO Curve Setpoint Delta",
        value_fn=compute_eco_setpoint_delta,
        unit="°C",
        device_class="temperature",
        state_class="measurement",
        diagnostic=False,
        enabled_default=True,
        suggested_display_precision=1,
        description=(
            "Difference between return water temperature (inlet) and the space ECO weather curve "
            "setpoint (heating curve E01-E04/E13-E16, or cooling curve when cooling). "
            "CHICO regulates Economic mode against return water."
        ),
        formula="inlet_temp - (eco_cooling_setpoint if cooling else eco_heating_setpoint)",
    ),
    DerivedSensorSpec(
        key="compressor_last_run_duration",
        name="Compressor Last Run Duration",
        value_fn=lambda data: _get_float(data, "compressor_last_run_duration"),
        unit="min",
        device_class="duration",
        state_class="measurement",
        diagnostic=False,
        enabled_default=True,
        suggested_display_precision=1,
        description=(
            "Live duration of the active compressor cycle in minutes, or the held duration of the "
            "most recently completed cycle (tracked since HA startup)."
        ),
        formula="(now - compressor_start_ts) / 60",
    ),
    DerivedSensorSpec(
        key="defrost_last_duration",
        name="Last Defrost Duration",
        value_fn=lambda data: _get_float(data, "defrost_last_duration"),
        unit="min",
        device_class="duration",
        state_class="measurement",
        diagnostic=False,
        enabled_default=True,
        suggested_display_precision=1,
        description=(
            "Live duration of the active defrost cycle in minutes, or the held duration of the "
            "last completed defrost (tracked since HA startup)."
        ),
        formula="(now - defrost_start_ts) / 60",
    ),
    DerivedSensorSpec(
        key="defrost_last_interval",
        name="Defrost Interval",
        value_fn=lambda data: _get_float(data, "defrost_last_interval"),
        unit="min",
        device_class="duration",
        state_class="measurement",
        diagnostic=False,
        enabled_default=True,
        suggested_display_precision=1,
        description=(
            "Elapsed minutes since the previous defrost ended, or the held interval between "
            "consecutive defrosts while defrosting (tracked since HA startup)."
        ),
        formula="(now - last_defrost_end_ts) / 60",
    ),
    DerivedSensorSpec(
        key="defrost_count_24h",
        name="Defrost Count (24h)",
        value_fn=lambda data: _get_int(data, "defrost_count_24h"),
        unit=None,
        device_class=None,
        state_class="measurement",
        diagnostic=False,
        enabled_default=True,
        suggested_display_precision=0,
        description="Number of defrost cycles observed over the rolling 24-hour window.",
        formula="count(defrost_active intervals overlapping [now - 24h, now])",
    ),
    DerivedSensorSpec(
        key="defrost_time_24h",
        name="Defrost Time (24h)",
        value_fn=lambda data: _get_float(data, "defrost_time_24h"),
        unit="min",
        device_class="duration",
        state_class="measurement",
        diagnostic=False,
        enabled_default=True,
        suggested_display_precision=1,
        description="Total defrost duration in minutes over the rolling 24-hour window.",
        formula="sum(defrost_active duration overlapping [now - 24h, now]) / 60",
    ),
    DerivedSensorSpec(
        key="compressor_starts_24h",
        name="Compressor Starts (24h)",
        value_fn=lambda data: _get_int(data, "compressor_starts_24h"),
        unit=None,
        device_class=None,
        state_class="measurement",
        diagnostic=False,
        enabled_default=True,
        suggested_display_precision=0,
        description="Number of compressor run cycles observed over the rolling 24-hour window.",
        formula="count(compressor intervals overlapping [now - 24h, now])",
    ),
    DerivedSensorSpec(
        key="heaters_time_24h",
        name="Electric Heaters Time (24h)",
        value_fn=lambda data: _get_float(data, "heaters_time_24h"),
        unit="min",
        device_class="duration",
        state_class="measurement",
        diagnostic=False,
        enabled_default=True,
        suggested_display_precision=1,
        description="Total electric backup heater runtime in minutes over the rolling 24-hour window.",
        formula="sum((heating_heater or hotwater_heater) overlapping [now - 24h, now]) / 60",
    ),
    DerivedSensorSpec(
        key="coil_ambient_delta",
        name="Coil-Ambient Temperature Delta",
        value_fn=compute_coil_ambient_delta,
        unit="°C",
        device_class="temperature",
        state_class="measurement",
        diagnostic=False,
        enabled_default=True,
        suggested_display_precision=1,
        description=(
            "Non-negative temperature difference between filtered outdoor air and evaporator coil "
            "(0.0 °C during defrost or when coil >= ambient). Rising values indicate frost accumulation "
            "approaching defrost thresholds (H07/H10/H13)."
        ),
        formula="0.0 if defrost else max(0.0, ambient_temp_filtered_enhanced - coil_temp)",
    ),
    DerivedSensorSpec(
        key="water_delta_t",
        name="Water Delta T",
        value_fn=lambda data: _compute_diff(data, "outlet_temp", "inlet_temp"),
        unit="°C",
        device_class="temperature",
        state_class="measurement",
        diagnostic=False,
        enabled_default=True,
        suggested_display_precision=1,
        description="Temperature difference across the water heat exchanger (outlet minus inlet).",
        formula="outlet_temp - inlet_temp",
    ),
    DerivedSensorSpec(
        key="condenser_approach_temp",
        name="Condenser Approach Temperature",
        value_fn=lambda data: _compute_diff(data, "cond_temp", "outlet_temp"),
        unit="°C",
        device_class="temperature",
        state_class="measurement",
        diagnostic=True,
        enabled_default=True,
        suggested_display_precision=1,
        description=(
            "Temperature gap between refrigerant condensation and leaving water. "
            "High values may indicate heat exchanger fouling or low water flow."
        ),
        formula="cond_temp - outlet_temp",
    ),
    DerivedSensorSpec(
        key="suction_superheat",
        name="Suction Superheat",
        value_fn=lambda data: _compute_diff(data, "suction_gas_temp", "evap_temp"),
        unit="°C",
        device_class="temperature",
        state_class="measurement",
        diagnostic=True,
        enabled_default=True,
        suggested_display_precision=1,
        description="Evaporator suction superheat indicating EEV expansion valve regulation health.",
        formula="suction_gas_temp - evap_temp",
    ),
    DerivedSensorSpec(
        key="discharge_superheat",
        name="Discharge Superheat",
        value_fn=lambda data: _compute_diff(data, "exhaust_temp", "cond_temp"),
        unit="°C",
        device_class="temperature",
        state_class="measurement",
        diagnostic=True,
        enabled_default=True,
        suggested_display_precision=1,
        description="Compressor discharge superheat above condensation temperature.",
        formula="exhaust_temp - cond_temp",
    ),
    DerivedSensorSpec(
        key="estimated_power",
        name="Estimated Electrical Power (Experimental)",
        value_fn=compute_estimated_power,
        unit="W",
        device_class="power",
        state_class="measurement",
        diagnostic=False,
        enabled_default=True,
        suggested_display_precision=0,
        experimental=True,
        description=(
            "Experimental electrical input power estimate derived from compressor frequency, "
            "condensation-to-ambient temperature lift, and chassis heater state."
        ),
        formula=(
            "idle: 90 + 43*chassis_heater; run: 256.85 - 5.51*Hz + "
            "26.11*Hz*max(cond_temp - ambient_temp_filtered_enhanced, 0)/30 + 43*chassis_heater"
        ),
        disclaimer=(
            "EXPERIMENTAL APPROXIMATION ONLY: Calibrated empirically on a single 3-phase unit "
            "without backup immersion heaters. Do not rely on this value for billing, protection, "
            "or accurate energy accounting across different heat pump capacities."
        ),
    ),
)
