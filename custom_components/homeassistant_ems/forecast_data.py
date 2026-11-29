"""Convert recorded and forecast data into explicit planner intervals."""

from __future__ import annotations

from bisect import bisect_left, bisect_right
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from math import isfinite
from typing import Any, Protocol, runtime_checkable

from homeassistant.const import UnitOfTemperature
from homeassistant.util.unit_conversion import TemperatureConverter

from .load_forecast import LoadObservation, WeatherForecastPoint

_HOUR = timedelta(hours=1)
_SOLCAST_INTERVAL = timedelta(minutes=30)
_POWER_TO_WATTS = {"W": 1.0, "kW": 1000.0}


class ForecastDataError(ValueError):
    """Raised when forecast source data cannot produce aligned intervals."""


@runtime_checkable
class RecordedState(Protocol):
    """Recorder state fields used by the forecast adapter."""

    state: str
    attributes: Mapping[str, Any]
    last_updated: datetime


@dataclass(frozen=True)
class PVForecastPoint:
    """Solcast combined power estimate at an explicit 30-minute start."""

    timestamp: datetime
    power_w: float


def build_hourly_observations(
    load_states: Sequence[RecordedState],
    weather_states: Sequence[RecordedState],
    start_time: datetime,
    end_time: datetime,
) -> tuple[LoadObservation, ...]:
    """Join complete UTC-hour load averages with recorded weather observations."""
    start = _utc(start_time, "history start")
    end = _utc(end_time, "history end")
    if end <= start:
        raise ForecastDataError("history end must be after start")

    loads = _ordered_states(load_states, "load")
    weather = _ordered_states(weather_states, "weather")
    load_times = [state.last_updated.astimezone(UTC) for state in loads]
    weather_times = [state.last_updated.astimezone(UTC) for state in weather]

    first_hour = start.replace(minute=0, second=0, microsecond=0)
    if first_hour < start:
        first_hour += _HOUR
    observations: list[LoadObservation] = []
    hour_start = first_hour
    while hour_start + _HOUR <= end:
        load_power = _hourly_average(loads, load_times, hour_start)
        weather_index = bisect_left(weather_times, hour_start + _HOUR) - 1
        weather_observation: tuple[float, str] | None = None
        if weather_index >= 0 and weather_times[weather_index] >= hour_start:
            weather_observation = _weather_values(weather[weather_index])
        if load_power is not None and weather_observation is not None:
            temperature_c, condition = weather_observation
            observations.append(
                LoadObservation(hour_start, load_power, temperature_c, condition)
            )
        hour_start += _HOUR
    return tuple(observations)


def parse_weather_forecast(
    response: object,
    entity_id: str,
    temperature_unit: str,
) -> tuple[WeatherForecastPoint, ...]:
    """Parse the response from Home Assistant's hourly weather action."""
    if not isinstance(response, Mapping):
        raise ForecastDataError("weather forecast response must be a mapping")
    entity_response = response.get(entity_id)
    if not isinstance(entity_response, Mapping):
        raise ForecastDataError(f"weather forecast is missing for {entity_id}")
    raw_forecasts = entity_response.get("forecast")
    if not isinstance(raw_forecasts, Sequence) or isinstance(
        raw_forecasts, (str, bytes, bytearray)
    ):
        raise ForecastDataError("weather forecast points must be a sequence")

    points: list[WeatherForecastPoint] = []
    for index, raw_point in enumerate(raw_forecasts):
        if not isinstance(raw_point, Mapping):
            raise ForecastDataError(f"weather forecast item {index} must be a mapping")
        timestamp = _parse_timestamp(
            raw_point.get("datetime"), f"weather forecast item {index} datetime"
        )
        temperature = _finite_number(
            raw_point.get("temperature"), f"weather forecast item {index} temperature"
        )
        condition = raw_point.get("condition")
        if not isinstance(condition, str) or not condition:
            raise ForecastDataError(
                f"weather forecast item {index} condition must be nonempty"
            )
        points.append(
            WeatherForecastPoint(
                timestamp,
                _temperature_to_celsius(temperature, temperature_unit),
                condition,
            )
        )
    _validate_ordered_timestamps(
        [point.timestamp for point in points], "weather forecast"
    )
    return tuple(points)


def parse_solcast_forecast(
    attributes: Mapping[str, Any],
) -> tuple[PVForecastPoint, ...]:
    """Parse combined Solcast ``detailedForecast`` power estimates from kW."""
    detailed_forecast = attributes.get("detailedForecast")
    if not isinstance(detailed_forecast, Sequence) or isinstance(
        detailed_forecast, (str, bytes, bytearray)
    ):
        raise ForecastDataError("Solcast detailedForecast must be a sequence")

    points: list[PVForecastPoint] = []
    for index, raw_point in enumerate(detailed_forecast):
        if not isinstance(raw_point, Mapping):
            raise ForecastDataError(f"Solcast item {index} must be a mapping")
        timestamp = _parse_timestamp(
            raw_point.get("period_start"), f"Solcast item {index} period_start"
        )
        estimate_kw = _finite_number(
            raw_point.get("pv_estimate"), f"Solcast item {index} pv_estimate"
        )
        if estimate_kw < 0:
            raise ForecastDataError(
                f"Solcast item {index} pv_estimate must be nonnegative"
            )
        points.append(PVForecastPoint(timestamp, estimate_kw * 1000))
    _validate_ordered_timestamps([point.timestamp for point in points], "Solcast")
    if not points:
        raise ForecastDataError("Solcast detailedForecast is empty")
    return tuple(points)


def average_held_power(
    points: Sequence[PVForecastPoint | LoadPredictionPoint],
    start_time: datetime,
    end_time: datetime,
    source_interval: timedelta,
    description: str,
) -> float:
    """Return time-weighted average power over a fully covered target interval."""
    start = _utc(start_time, f"{description} interval start")
    end = _utc(end_time, f"{description} interval end")
    if end <= start:
        raise ForecastDataError(f"{description} interval end must be after start")
    if not points:
        raise ForecastDataError(f"{description} forecast is empty")
    timestamps = [
        _utc(point.timestamp, f"{description} forecast timestamp") for point in points
    ]
    _validate_ordered_timestamps(timestamps, description)

    index = bisect_right(timestamps, start) - 1
    cursor = start
    weighted_power = 0.0
    while cursor < end:
        if index < 0:
            raise ForecastDataError(f"{description} forecast does not cover interval")
        point_start = timestamps[index]
        point_end = point_start + source_interval
        if cursor < point_start or cursor >= point_end:
            raise ForecastDataError(f"{description} forecast does not cover interval")
        segment_end = min(end, point_end)
        power_w = points[index].power_w
        weighted_power += power_w * (segment_end - cursor).total_seconds()
        cursor = segment_end
        if cursor < end:
            index += 1
            if index >= len(points) or timestamps[index] != cursor:
                raise ForecastDataError(
                    f"{description} forecast has a gap within the interval"
                )
    return weighted_power / (end - start).total_seconds()


@dataclass(frozen=True)
class LoadPredictionPoint:
    """Hourly load power used by the interval alignment helper."""

    timestamp: datetime
    power_w: float


def _hourly_average(
    states: Sequence[RecordedState],
    timestamps: Sequence[datetime],
    hour_start: datetime,
) -> float | None:
    hour_end = hour_start + _HOUR
    index = bisect_right(timestamps, hour_start) - 1
    if index < 0:
        return None
    cursor = hour_start
    weighted_power = 0.0
    while cursor < hour_end:
        next_time = timestamps[index + 1] if index + 1 < len(timestamps) else hour_end
        segment_end = min(hour_end, next_time)
        if segment_end <= cursor:
            index += 1
            if index >= len(states):
                return None
            continue
        power_w = _state_power_w(states[index])
        if power_w is None:
            return None
        weighted_power += power_w * (segment_end - cursor).total_seconds()
        cursor = segment_end
        if cursor < hour_end:
            index += 1
            if index >= len(states):
                return None
    return weighted_power / _HOUR.total_seconds()


def _ordered_states(
    states: Sequence[RecordedState], description: str
) -> tuple[RecordedState, ...]:
    if not isinstance(states, Sequence) or isinstance(states, (str, bytes, bytearray)):
        raise ForecastDataError(f"{description} history must be a sequence")
    for index, state in enumerate(states):
        if not isinstance(state, RecordedState):
            raise ForecastDataError(f"{description} history item {index} is invalid")
        _utc(state.last_updated, f"{description} history item {index} timestamp")
    return tuple(sorted(states, key=lambda state: state.last_updated.astimezone(UTC)))


def _state_power_w(state: RecordedState) -> float | None:
    power = _numeric_state(state.state)
    unit = state.attributes.get("unit_of_measurement")
    if power is None or unit not in _POWER_TO_WATTS:
        return None
    power_w = power * _POWER_TO_WATTS[unit]
    return power_w if power_w >= 0 else None


def _weather_values(state: RecordedState) -> tuple[float, str] | None:
    temperature = state.attributes.get("temperature")
    unit = state.attributes.get("temperature_unit")
    condition = state.state
    if (
        isinstance(temperature, bool)
        or not isinstance(temperature, (int, float))
        or not isfinite(temperature)
        or not isinstance(unit, str)
        or not isinstance(condition, str)
        or not condition
        or condition in ("unknown", "unavailable")
    ):
        return None
    try:
        temperature_c = _temperature_to_celsius(temperature, unit)
    except ForecastDataError:
        return None
    return temperature_c, condition


def _temperature_to_celsius(value: float, unit: str) -> float:
    if unit not in {item.value for item in UnitOfTemperature}:
        raise ForecastDataError(f"unsupported temperature unit: {unit!r}")
    return TemperatureConverter.convert(value, unit, UnitOfTemperature.CELSIUS)


def _numeric_state(value: str) -> float | None:
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return None
    return parsed if isfinite(parsed) else None


def _finite_number(value: object, description: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ForecastDataError(f"{description} must be numeric")
    if not isfinite(value):
        raise ForecastDataError(f"{description} must be finite")
    return float(value)


def _parse_timestamp(value: object, description: str) -> datetime:
    if isinstance(value, datetime):
        timestamp = value
    elif isinstance(value, str):
        try:
            timestamp = datetime.fromisoformat(value)
        except ValueError as err:
            raise ForecastDataError(f"{description} is invalid") from err
    else:
        raise ForecastDataError(f"{description} must be a datetime or ISO timestamp")
    return _utc(timestamp, description)


def _utc(timestamp: datetime, description: str) -> datetime:
    if timestamp.tzinfo is None or timestamp.utcoffset() is None:
        raise ForecastDataError(f"{description} must include a timezone")
    return timestamp.astimezone(UTC)


def _validate_ordered_timestamps(
    timestamps: Sequence[datetime], description: str
) -> None:
    previous: datetime | None = None
    for timestamp in timestamps:
        current = _utc(timestamp, f"{description} timestamp")
        if previous is not None and current <= previous:
            raise ForecastDataError(f"{description} timestamps must be ordered")
        previous = current
