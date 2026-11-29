"""Offline, exact site dispatch optimization using SciPy's MILP solver."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from math import isfinite
from types import MappingProxyType
from typing import TYPE_CHECKING

import numpy as np
from scipy.optimize import Bounds, LinearConstraint, milp
from scipy.sparse import coo_matrix

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant

from .price_series import PriceInterval
from .simulation import (
    BatteryScheduleInterval,
    simulate_battery_schedule,
)
from .site_data import SiteData


@dataclass(frozen=True)
class SiteForecastInterval:
    """Caller-supplied load and per-inverter PV power for one interval."""

    start: datetime
    end: datetime
    load_power_w: float
    pv_power_by_inverter_w: Mapping[str, float]

    def __post_init__(self) -> None:
        """Snapshot the inverter forecasts so callers cannot mutate a solve."""
        if not isinstance(self.pv_power_by_inverter_w, Mapping):
            raise TypeError("per-inverter PV forecast must be a mapping")
        object.__setattr__(
            self,
            "pv_power_by_inverter_w",
            MappingProxyType(dict(self.pv_power_by_inverter_w)),
        )


@dataclass(frozen=True)
class OptimizedSiteInterval:
    """Modeled site grid flows and PV self-consumption for one interval."""

    start: datetime
    end: datetime
    grid_import_power_w: float
    grid_export_power_w: float
    pv_self_consumed_power_w: float


@dataclass(frozen=True)
class OptimizedSiteSchedule:
    """Exact candidate schedule; it is not connected to any control entity."""

    battery_schedules: Mapping[str, tuple[BatteryScheduleInterval, ...]]
    intervals: tuple[OptimizedSiteInterval, ...]
    modeled_cost_sek: float
    pv_self_consumed_kwh: float


class OptimizationError(ValueError):
    """Raised when input data is invalid or the solver cannot find an optimum."""


async def async_optimize_site_schedule(
    hass: HomeAssistant,
    site: SiteData,
    forecasts: Sequence[SiteForecastInterval],
) -> OptimizedSiteSchedule:
    """Run the synchronous MILP solver outside Home Assistant's event loop."""
    forecast_snapshot = tuple(forecasts)
    return await hass.async_add_executor_job(
        optimize_site_schedule, site, forecast_snapshot
    )


def _validate_forecasts(
    site: SiteData,
    forecasts: Sequence[SiteForecastInterval],
) -> tuple[tuple[SiteForecastInterval, ...], tuple[PriceInterval, ...]]:
    """Validate interval alignment, units, and configured inverter coverage."""
    if not isinstance(forecasts, Sequence) or isinstance(
        forecasts, (str, bytes, bytearray)
    ):
        raise TypeError("forecasts must be a sequence")
    if not forecasts:
        raise ValueError("forecasts must contain at least one interval")

    prices = (*site.price_today, *site.price_tomorrow)
    if len(prices) != len(forecasts):
        raise ValueError("forecast and price interval counts must match")

    inverter_ids = {inverter.identifier for inverter in site.inverters}
    if len(inverter_ids) != len(site.inverters):
        raise ValueError("inverter identifiers must be unique")
    if not inverter_ids:
        raise ValueError("at least one inverter is required")
    for key, limit in (
        ("grid import", site.limits.grid_import_limit_w),
        ("grid export", site.limits.grid_export_limit_w),
    ):
        if limit is not None and (
            isinstance(limit, bool)
            or not isinstance(limit, (int, float))
            or not isfinite(limit)
            or limit < 0
        ):
            raise ValueError(f"{key} limit must be finite and nonnegative")
    for inverter in site.inverters:
        limit = inverter.max_ac_power_w
        if limit is not None and (
            isinstance(limit, bool)
            or not isinstance(limit, (int, float))
            or not isfinite(limit)
            or limit < 0
        ):
            raise ValueError(
                f"inverter {inverter.identifier} AC limit must be finite and nonnegative"
            )

    validated: list[SiteForecastInterval] = []
    previous_end: datetime | None = None
    for index, (forecast, price) in enumerate(zip(forecasts, prices, strict=True)):
        if not isinstance(forecast, SiteForecastInterval):
            raise TypeError(f"forecast interval {index} has an invalid type")
        for field_name, timestamp in (("start", forecast.start), ("end", forecast.end)):
            if not isinstance(timestamp, datetime):
                raise TypeError(
                    f"forecast interval {index} {field_name} must be a datetime"
                )
            if timestamp.tzinfo is None or timestamp.utcoffset() is None:
                raise ValueError(
                    f"forecast interval {index} {field_name} must include a timezone"
                )
        start = forecast.start.astimezone(timezone.utc)
        end = forecast.end.astimezone(timezone.utc)
        if end <= start:
            raise ValueError(f"forecast interval {index} end must be after start")
        if previous_end is not None and start != previous_end:
            raise ValueError("forecast intervals must be contiguous and ordered")
        if start != price.start.astimezone(timezone.utc) or end != price.end.astimezone(
            timezone.utc
        ):
            raise ValueError(f"forecast interval {index} does not match price bounds")
        if price.unit != "SEK/kWh":
            raise ValueError(f"price interval {index} must use SEK/kWh")
        if isinstance(forecast.load_power_w, bool) or not isinstance(
            forecast.load_power_w, (int, float)
        ):
            raise TypeError(f"forecast interval {index} load power must be numeric")
        if not isfinite(forecast.load_power_w) or forecast.load_power_w < 0:
            raise ValueError(
                f"forecast interval {index} load power must be finite and nonnegative"
            )
        if not isinstance(forecast.pv_power_by_inverter_w, Mapping):
            raise TypeError("per-inverter PV forecast must be a mapping")
        if set(forecast.pv_power_by_inverter_w) != inverter_ids:
            raise ValueError(
                f"forecast interval {index} must provide PV power for every configured inverter"
            )
        for inverter_id, power in forecast.pv_power_by_inverter_w.items():
            if isinstance(power, bool) or not isinstance(power, (int, float)):
                raise TypeError(
                    f"PV forecast for inverter {inverter_id} must be numeric"
                )
            if not isfinite(power) or power < 0:
                raise ValueError(
                    f"PV forecast for inverter {inverter_id} must be finite and nonnegative"
                )
        validated.append(forecast)
        previous_end = end
    return tuple(validated), prices


def optimize_site_schedule(
    site: SiteData,
    forecasts: Sequence[SiteForecastInterval],
) -> OptimizedSiteSchedule:
    """Minimize spot-proxy cost, then maximize PV self-consumption.

    The MILP coordinates every configured battery, site grid limits, and
    configured inverter absolute AC limits. Positive battery power is discharge.
    This is synchronous pure Python; Home Assistant callers must use an executor.
    """
    if not isinstance(site, SiteData):
        raise TypeError("site must be SiteData")
    forecasts, prices = _validate_forecasts(site, forecasts)
    inverters = site.inverters
    batteries = [
        (inverter, battery) for inverter in inverters for battery in inverter.batteries
    ]
    if not batteries:
        raise ValueError("at least one configured battery is required")
    battery_ids = [battery.identifier for _, battery in batteries]
    if len(set(battery_ids)) != len(battery_ids):
        raise ValueError("battery identifiers must be unique")
    if any(battery.state_of_charge is None for _, battery in batteries):
        raise ValueError("every battery must have a configured SoC measurement")
    zero_schedule = tuple(
        BatteryScheduleInterval(forecast.start, forecast.end, 0)
        for forecast in forecasts
    )
    for _, battery in batteries:
        state = battery.state_of_charge
        assert state is not None
        if state.value is None or state.unit != "%" or state.unit_error is not None:
            raise ValueError(
                f"battery {battery.identifier} needs an available SoC in %"
            )
        validation = simulate_battery_schedule(
            battery.parameters,
            state.value,
            zero_schedule,
        )
        if not validation.feasible:
            raise ValueError(
                f"battery {battery.identifier} SoC is outside configured bounds"
            )

    battery_count = len(batteries)
    lower: list[float] = []
    upper: list[float] = []
    integrality: list[int] = []
    cost: list[float] = []
    pv_loss: list[float] = []
    indices: dict[tuple[str, int, int], int] = {}

    def add(
        name: str,
        owner: int,
        step: int,
        *,
        lb: float = 0.0,
        ub: float = np.inf,
        integer: bool = False,
        cost_coefficient: float = 0.0,
        pv_coefficient: float = 0.0,
    ) -> int:
        key = (name, owner, step)
        index = len(lower)
        indices[key] = index
        lower.append(lb)
        upper.append(ub)
        integrality.append(int(integer))
        cost.append(cost_coefficient)
        pv_loss.append(pv_coefficient)
        return index

    def idx(name: str, owner: int, step: int) -> int:
        return indices[(name, owner, step)]

    # Flow variables are bounded by the forecast or the configured equipment limit.
    for t, (forecast, price) in enumerate(zip(forecasts, prices, strict=True)):
        hours = (
            price.end.astimezone(timezone.utc) - price.start.astimezone(timezone.utc)
        ).total_seconds() / 3600
        for i, inverter in enumerate(inverters):
            pv = float(forecast.pv_power_by_inverter_w[inverter.identifier])
            add("pv_load", i, t, ub=min(pv, forecast.load_power_w))
            add("pv_export", i, t, ub=pv, pv_coefficient=hours / 1000)
            add("pv_curtail", i, t, ub=pv, pv_coefficient=hours / 1000)
        add("grid_load", 0, t, ub=forecast.load_power_w)
        for b, (inverter, battery) in enumerate(batteries):
            charge_max = battery.parameters.max_charge_power_w
            discharge_max = battery.parameters.max_discharge_power_w
            if charge_max is None or discharge_max is None:
                raise ValueError(f"battery {battery.identifier} requires power limits")
            add("pv_charge", b, t, ub=charge_max)
            add("grid_charge", b, t, ub=charge_max)
            add("discharge_load", b, t, ub=discharge_max)
            add("discharge_grid", b, t, ub=discharge_max)
            add("battery_mode", b, t, ub=1, integer=True)
        total_pv = sum(float(v) for v in forecast.pv_power_by_inverter_w.values())
        total_charge = sum(
            float(battery.parameters.max_charge_power_w or 0)
            for _, battery in batteries
        )
        total_discharge = sum(
            float(battery.parameters.max_discharge_power_w or 0)
            for _, battery in batteries
        )
        import_limit = site.limits.grid_import_limit_w
        export_limit = site.limits.grid_export_limit_w
        import_max = (
            float(import_limit)
            if import_limit is not None
            else forecast.load_power_w + total_charge
        )
        export_max = (
            float(export_limit)
            if export_limit is not None
            else total_pv + total_discharge
        )
        add(
            "grid_import",
            0,
            t,
            ub=import_max,
            cost_coefficient=price.price * hours / 1000,
        )
        add(
            "grid_export",
            0,
            t,
            ub=export_max,
            cost_coefficient=-price.price * hours / 1000,
        )
        add("grid_mode", 0, t, ub=1, integer=True)
        for b, (_, battery) in enumerate(batteries):
            state = battery.state_of_charge
            assert state is not None
            if state.value is None or state.unit != "%" or state.unit_error is not None:
                raise ValueError(
                    f"battery {battery.identifier} needs an available SoC in %"
                )
            parameters = battery.parameters
            if parameters.min_soc_percent is None or parameters.max_soc_percent is None:
                raise ValueError(f"battery {battery.identifier} requires SoC bounds")
            floor = (
                parameters.reserve_soc_percent
                if parameters.reserve_soc_percent is not None
                else parameters.min_soc_percent
            )
            if state.value < floor or state.value > parameters.max_soc_percent:
                raise ValueError(
                    f"battery {battery.identifier} SoC must be within planning bounds"
                )
            if parameters.capacity_kwh is None:
                raise ValueError(f"battery {battery.identifier} requires capacity")
            add(
                "soc",
                b,
                t,
                lb=parameters.capacity_kwh * floor / 100,
                ub=parameters.capacity_kwh * parameters.max_soc_percent / 100,
            )

    # Initial and terminal energy state variables.
    for b, (_, battery) in enumerate(batteries):
        params = battery.parameters
        assert params.capacity_kwh is not None
        assert params.max_soc_percent is not None
        floor = (
            params.reserve_soc_percent
            if params.reserve_soc_percent is not None
            else params.min_soc_percent
        )
        assert floor is not None
        state = battery.state_of_charge
        assert state is not None and state.value is not None
        add(
            "soc_start",
            b,
            0,
            lb=params.capacity_kwh * state.value / 100,
            ub=params.capacity_kwh * state.value / 100,
        )

    rows: list[dict[int, float]] = []
    row_lower: list[float] = []
    row_upper: list[float] = []

    def constraint(coefficients: Mapping[int, float], lb: float, ub: float) -> None:
        rows.append(dict(coefficients))
        row_lower.append(lb)
        row_upper.append(ub)

    for t, forecast in enumerate(forecasts):
        for i, inverter in enumerate(inverters):
            pv = float(forecast.pv_power_by_inverter_w[inverter.identifier])
            pv_row = {
                idx("pv_load", i, t): 1,
                idx("pv_export", i, t): 1,
                idx("pv_curtail", i, t): 1,
            }
            pv_row.update(
                {
                    idx("pv_charge", b, t): 1
                    for b, (battery_inverter, _) in enumerate(batteries)
                    if battery_inverter.identifier == inverter.identifier
                }
            )
            constraint(pv_row, pv, pv)
        load_row = {idx("grid_load", 0, t): 1}
        load_row.update({idx("pv_load", i, t): 1 for i in range(len(inverters))})
        load_row.update({idx("discharge_load", b, t): 1 for b in range(battery_count)})
        constraint(load_row, forecast.load_power_w, forecast.load_power_w)

        import_row = {idx("grid_import", 0, t): 1, idx("grid_load", 0, t): -1}
        import_row.update({idx("grid_charge", b, t): -1 for b in range(battery_count)})
        constraint(import_row, 0, 0)
        export_row = {idx("grid_export", 0, t): 1}
        export_row.update({idx("pv_export", i, t): -1 for i in range(len(inverters))})
        export_row.update(
            {idx("discharge_grid", b, t): -1 for b in range(battery_count)}
        )
        constraint(export_row, 0, 0)

        import_max = upper[idx("grid_import", 0, t)]
        export_max = upper[idx("grid_export", 0, t)]
        grid_mode = idx("grid_mode", 0, t)
        constraint({idx("grid_import", 0, t): 1, grid_mode: -import_max}, -np.inf, 0)
        constraint(
            {idx("grid_export", 0, t): 1, grid_mode: export_max}, -np.inf, export_max
        )

        for b, (inverter, battery) in enumerate(batteries):
            charge_max = float(battery.parameters.max_charge_power_w or 0)
            discharge_max = float(battery.parameters.max_discharge_power_w or 0)
            mode = idx("battery_mode", b, t)
            constraint(
                {
                    idx("pv_charge", b, t): 1,
                    idx("grid_charge", b, t): 1,
                    mode: -charge_max,
                },
                -np.inf,
                0,
            )
            constraint(
                {
                    idx("discharge_load", b, t): 1,
                    idx("discharge_grid", b, t): 1,
                    mode: discharge_max,
                },
                -np.inf,
                discharge_max,
            )

            next_state = idx("soc", b, t)
            previous_state = idx("soc_start", b, 0) if t == 0 else idx("soc", b, t - 1)
            hours = (
                forecast.end.astimezone(timezone.utc)
                - forecast.start.astimezone(timezone.utc)
            ).total_seconds() / 3600
            charge_eff = float(battery.parameters.charge_efficiency_percent or 0) / 100
            discharge_eff = (
                float(battery.parameters.discharge_efficiency_percent or 0) / 100
            )
            constraint(
                {
                    next_state: 1,
                    previous_state: -1,
                    idx("pv_charge", b, t): -hours * charge_eff / 1000,
                    idx("grid_charge", b, t): -hours * charge_eff / 1000,
                    idx("discharge_load", b, t): hours / (1000 * discharge_eff),
                    idx("discharge_grid", b, t): hours / (1000 * discharge_eff),
                },
                0,
                0,
            )

        for i, inverter in enumerate(inverters):
            cap = inverter.max_ac_power_w
            if cap is None:
                continue
            net = {
                idx("pv_load", i, t): 1,
                idx("pv_export", i, t): 1,
            }
            net.update(
                {
                    idx("grid_charge", b, t): -1
                    for b, (battery_inverter, _) in enumerate(batteries)
                    if battery_inverter.identifier == inverter.identifier
                }
            )
            net.update(
                {
                    idx("discharge_load", b, t): 1
                    for b, (battery_inverter, _) in enumerate(batteries)
                    if battery_inverter.identifier == inverter.identifier
                }
            )
            net.update(
                {
                    idx("discharge_grid", b, t): 1
                    for b, (battery_inverter, _) in enumerate(batteries)
                    if battery_inverter.identifier == inverter.identifier
                }
            )
            constraint(net, -cap, cap)

    matrix = coo_matrix(
        (
            [value for row in rows for value in row.values()],
            (
                [r for r, row in enumerate(rows) for _ in row],
                [column for row in rows for column in row],
            ),
        ),
        shape=(len(rows), len(lower)),
    ).tocsr()
    bounds = Bounds(np.asarray(lower), np.asarray(upper))
    integrality_array = np.asarray(integrality)
    flow_constraints = LinearConstraint(
        matrix, np.asarray(row_lower), np.asarray(row_upper)
    )
    primary = milp(
        np.asarray(cost),
        integrality=integrality_array,
        bounds=bounds,
        constraints=flow_constraints,
        options={"mip_rel_gap": 0.0},
    )
    if not primary.success or primary.x is None:
        raise OptimizationError(f"cost optimization failed: {primary.message}")
    cost_row = coo_matrix(np.asarray(cost).reshape(1, -1)).tocsr()
    lexicographic_constraint = LinearConstraint(
        cost_row,
        -np.inf,
        float(primary.fun) + max(1e-8, abs(float(primary.fun)) * 1e-9),
    )
    secondary = milp(
        np.asarray(pv_loss),
        integrality=integrality_array,
        bounds=bounds,
        constraints=(flow_constraints, lexicographic_constraint),
        options={"mip_rel_gap": 0.0},
    )
    if not secondary.success or secondary.x is None:
        raise OptimizationError(
            f"PV self-consumption optimization failed: {secondary.message}"
        )
    solution = secondary.x

    battery_schedules: dict[str, tuple[BatteryScheduleInterval, ...]] = {}
    pv_self_consumed_kwh = 0.0
    result_intervals: list[OptimizedSiteInterval] = []
    modeled_cost = 0.0
    for t, (forecast, price) in enumerate(zip(forecasts, prices, strict=True)):
        hours = (
            price.end.astimezone(timezone.utc) - price.start.astimezone(timezone.utc)
        ).total_seconds() / 3600
        grid_import = solution[idx("grid_import", 0, t)]
        grid_export = solution[idx("grid_export", 0, t)]
        pv_used = sum(
            solution[idx("pv_load", i, t)] for i in range(len(inverters))
        ) + sum(solution[idx("pv_charge", b, t)] for b in range(battery_count))
        pv_self_consumed_kwh += pv_used * hours / 1000
        modeled_cost += (grid_import - grid_export) * hours / 1000 * price.price
        result_intervals.append(
            OptimizedSiteInterval(
                forecast.start,
                forecast.end,
                float(grid_import),
                float(grid_export),
                float(pv_used),
            )
        )
    for b, (_, battery) in enumerate(batteries):
        schedule = tuple(
            BatteryScheduleInterval(
                forecast.start,
                forecast.end,
                float(
                    solution[idx("discharge_load", b, t)]
                    + solution[idx("discharge_grid", b, t)]
                    - solution[idx("pv_charge", b, t)]
                    - solution[idx("grid_charge", b, t)]
                ),
            )
            for t, forecast in enumerate(forecasts)
        )
        state = battery.state_of_charge
        assert state is not None and state.value is not None
        result = simulate_battery_schedule(battery.parameters, state.value, schedule)
        if not result.feasible:
            raise OptimizationError(
                f"solver returned an infeasible schedule for battery {battery.identifier}"
            )
        battery_schedules[battery.identifier] = schedule

    return OptimizedSiteSchedule(
        battery_schedules=MappingProxyType(battery_schedules),
        intervals=tuple(result_intervals),
        modeled_cost_sek=float(modeled_cost),
        pv_self_consumed_kwh=float(pv_self_consumed_kwh),
    )
