"""Pure battery schedule simulation with no Home Assistant I/O."""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from math import isfinite

from .operating_parameters import valid_battery_parameters
from .site_data import BatteryData, BatteryParameters, SourceMeasurement

_REQUIRED_PARAMETERS = (
    "capacity_kwh",
    "min_soc_percent",
    "max_soc_percent",
    "max_charge_power_w",
    "max_discharge_power_w",
    "charge_efficiency_percent",
    "discharge_efficiency_percent",
)


@dataclass(frozen=True)
class BatteryScheduleInterval:
    """AC-side battery power for one explicitly bounded time interval."""

    start: datetime
    end: datetime
    power_w: float


@dataclass(frozen=True)
class BatteryScheduleStep:
    """Simulated SoC change and any constraint breaches for one interval."""

    start: datetime
    end: datetime
    power_w: float
    start_soc_percent: float
    end_soc_percent: float
    energy_change_kwh: float
    violations: tuple[str, ...]


@dataclass(frozen=True)
class BatteryScheduleResult:
    """Simulation output; infeasible values are reported without clamping."""

    initial_soc_percent: float
    final_soc_percent: float
    initial_violations: tuple[str, ...]
    steps: tuple[BatteryScheduleStep, ...]

    @property
    def feasible(self) -> bool:
        """Return whether this battery satisfies configured power and SoC limits."""
        return not self.initial_violations and all(
            not step.violations for step in self.steps
        )


def _validate_parameters(parameters: BatteryParameters) -> None:
    """Require documented limits needed to check an explicit schedule."""
    values = {
        "capacity_kwh": parameters.capacity_kwh,
        "min_soc_percent": parameters.min_soc_percent,
        "reserve_soc_percent": parameters.reserve_soc_percent,
        "max_soc_percent": parameters.max_soc_percent,
        "max_charge_power_w": parameters.max_charge_power_w,
        "max_discharge_power_w": parameters.max_discharge_power_w,
        "charge_efficiency_percent": parameters.charge_efficiency_percent,
        "discharge_efficiency_percent": parameters.discharge_efficiency_percent,
    }
    for key, value in values.items():
        if value is None:
            continue
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise TypeError(f"{key} must be numeric")
        if not isfinite(value):
            raise ValueError(f"{key} must be finite")
    missing = [key for key in _REQUIRED_PARAMETERS if values[key] is None]
    if missing:
        raise ValueError(f"missing battery parameters: {', '.join(missing)}")
    if not valid_battery_parameters(values):
        raise ValueError("battery parameters are outside supported bounds")


def _validate_schedule(
    schedule: Sequence[BatteryScheduleInterval],
) -> tuple[BatteryScheduleInterval, ...]:
    """Require non-empty, contiguous, ordered intervals with aware timestamps."""
    if not isinstance(schedule, Sequence) or isinstance(
        schedule, (str, bytes, bytearray)
    ):
        raise TypeError("schedule must be a sequence of battery intervals")
    if not schedule:
        raise ValueError("schedule must contain at least one interval")

    validated: list[BatteryScheduleInterval] = []
    previous_end: datetime | None = None
    for index, interval in enumerate(schedule):
        if not isinstance(interval, BatteryScheduleInterval):
            raise TypeError(f"schedule interval {index} has an invalid type")
        for field_name, timestamp in (("start", interval.start), ("end", interval.end)):
            if not isinstance(timestamp, datetime):
                raise TypeError(f"interval {index} {field_name} must be a datetime")
            if timestamp.tzinfo is None or timestamp.utcoffset() is None:
                raise ValueError(
                    f"interval {index} {field_name} must include a timezone"
                )
        start_utc = interval.start.astimezone(timezone.utc)
        end_utc = interval.end.astimezone(timezone.utc)
        if end_utc <= start_utc:
            raise ValueError(f"interval {index} end must be after start")
        if previous_end is not None and start_utc != previous_end:
            raise ValueError("schedule intervals must be contiguous and ordered")
        if isinstance(interval.power_w, bool) or not isinstance(
            interval.power_w, (int, float)
        ):
            raise TypeError(f"interval {index} power_w must be numeric")
        if not isfinite(interval.power_w):
            raise ValueError(f"interval {index} power_w must be finite")
        validated.append(interval)
        previous_end = end_utc
    return tuple(validated)


def _soc_violations(
    soc_percent: float, parameters: BatteryParameters
) -> tuple[str, ...]:
    """Return configured SoC limit violations without changing the value."""
    assert parameters.min_soc_percent is not None
    assert parameters.max_soc_percent is not None
    violations: list[str] = []
    if soc_percent < parameters.min_soc_percent:
        violations.append("below_minimum_soc")
    if (
        parameters.reserve_soc_percent is not None
        and soc_percent < parameters.reserve_soc_percent
    ):
        violations.append("below_reserve_soc")
    if soc_percent > parameters.max_soc_percent:
        violations.append("above_maximum_soc")
    return tuple(violations)


def simulate_battery_schedule(
    parameters: BatteryParameters,
    initial_soc_percent: float,
    schedule: Sequence[BatteryScheduleInterval],
) -> BatteryScheduleResult:
    """Simulate signed AC-side battery power against explicit bounds.

    Positive power means discharge; negative power means charge. Charge
    efficiency reduces energy stored, while discharge efficiency increases
    energy removed from the battery. This convention is for simulation only.
    """
    if not isinstance(parameters, BatteryParameters):
        raise TypeError("parameters must be BatteryParameters")
    _validate_parameters(parameters)
    if isinstance(initial_soc_percent, bool) or not isinstance(
        initial_soc_percent, (int, float)
    ):
        raise TypeError("initial SoC must be numeric")
    if not isfinite(initial_soc_percent):
        raise ValueError("initial SoC must be finite")
    if not 0 <= initial_soc_percent <= 100:
        raise ValueError("initial SoC must be between 0 and 100 percent")

    intervals = _validate_schedule(schedule)
    capacity_kwh = parameters.capacity_kwh
    assert capacity_kwh is not None
    assert parameters.min_soc_percent is not None
    assert parameters.max_soc_percent is not None
    assert parameters.max_charge_power_w is not None
    assert parameters.max_discharge_power_w is not None
    assert parameters.charge_efficiency_percent is not None
    assert parameters.discharge_efficiency_percent is not None
    charge_efficiency = parameters.charge_efficiency_percent / 100
    discharge_efficiency = parameters.discharge_efficiency_percent / 100
    assert charge_efficiency > 0
    assert discharge_efficiency > 0

    current_soc = float(initial_soc_percent)
    initial_violations = _soc_violations(current_soc, parameters)
    steps: list[BatteryScheduleStep] = []
    for interval in intervals:
        start_utc = interval.start.astimezone(timezone.utc)
        end_utc = interval.end.astimezone(timezone.utc)
        duration_hours = (end_utc - start_utc).total_seconds() / 3600
        power_w = float(interval.power_w)
        violations: list[str] = []

        if power_w < 0:
            if -power_w > parameters.max_charge_power_w:
                violations.append("maximum_charge_power_exceeded")
            energy_change_kwh = -power_w / 1000 * duration_hours * charge_efficiency
        elif power_w > 0:
            if power_w > parameters.max_discharge_power_w:
                violations.append("maximum_discharge_power_exceeded")
            energy_change_kwh = -power_w / 1000 * duration_hours / discharge_efficiency
        else:
            energy_change_kwh = 0.0

        if not isfinite(energy_change_kwh):
            raise ValueError("simulated energy change must be finite")
        start_soc = current_soc
        current_soc += energy_change_kwh / capacity_kwh * 100
        if not isfinite(current_soc):
            raise ValueError("simulated SoC must be finite")
        violations.extend(_soc_violations(current_soc, parameters))
        steps.append(
            BatteryScheduleStep(
                start=interval.start,
                end=interval.end,
                power_w=power_w,
                start_soc_percent=start_soc,
                end_soc_percent=current_soc,
                energy_change_kwh=energy_change_kwh,
                violations=tuple(violations),
            )
        )

    return BatteryScheduleResult(
        initial_soc_percent=float(initial_soc_percent),
        final_soc_percent=current_soc,
        initial_violations=initial_violations,
        steps=tuple(steps),
    )


def simulate_configured_battery_schedule(
    battery: BatteryData,
    schedule: Sequence[BatteryScheduleInterval],
) -> BatteryScheduleResult:
    """Simulate a configured battery using its verified mapped SoC reading."""
    measurement: SourceMeasurement | None = battery.state_of_charge
    if measurement is None:
        raise ValueError("battery state-of-charge measurement is not configured")
    if measurement.value is None:
        raise ValueError("battery state-of-charge measurement is unavailable")
    if measurement.unit != "%" or measurement.unit_error is not None:
        raise ValueError("battery state-of-charge measurement must use %")

    return simulate_battery_schedule(
        battery.parameters,
        measurement.value,
        schedule,
    )
