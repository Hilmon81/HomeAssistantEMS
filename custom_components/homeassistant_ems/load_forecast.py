"""Pure history-based site-load forecasting."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from math import isfinite
from zoneinfo import ZoneInfo

import numpy as np


@dataclass(frozen=True)
class LoadObservation:
    """Hourly historical load paired with observed weather."""

    timestamp: datetime
    power_w: float
    temperature_c: float
    condition: str


@dataclass(frozen=True)
class WeatherForecastPoint:
    """Future weather features at a forecast timestamp."""

    timestamp: datetime
    temperature_c: float
    condition: str


@dataclass(frozen=True)
class LoadPrediction:
    """Predicted average load power for one forecast timestamp."""

    timestamp: datetime
    power_w: float


@dataclass(frozen=True)
class LoadForecastResult:
    """Weather model predictions and holdout validation metrics."""

    predictions: tuple[LoadPrediction, ...]
    weather_model_mae_w: float
    baseline_mae_w: float
    history_sample_count: int
    validation_sample_count: int
    validation_passed: bool


class LoadForecastError(ValueError):
    """Raised when history cannot support a validated load forecast."""


_VALIDATION_WINDOW = timedelta(days=14)
_MIN_TRAINING_SAMPLES = 24 * 30
_MIN_VALIDATION_SAMPLES = 24 * 7
_RIDGE_ALPHA = 1.0


def _validate_timestamp(timestamp: datetime, description: str) -> None:
    if timestamp.tzinfo is None or timestamp.utcoffset() is None:
        raise LoadForecastError(f"{description} must include a timezone")


def _hour_of_week(timestamp: datetime, timezone: ZoneInfo) -> int:
    local = timestamp.astimezone(timezone)
    return local.weekday() * 24 + local.hour


def _month(timestamp: datetime, timezone: ZoneInfo) -> int:
    return timestamp.astimezone(timezone).month - 1


def _validate_history(
    history: Sequence[LoadObservation],
) -> tuple[LoadObservation, ...]:
    if not isinstance(history, Sequence) or isinstance(
        history, (str, bytes, bytearray)
    ):
        raise TypeError("history must be a sequence")
    if not history:
        raise LoadForecastError("load history is empty")

    for index, observation in enumerate(history):
        if not isinstance(observation, LoadObservation):
            raise TypeError(f"history item {index} has an invalid type")
        _validate_timestamp(observation.timestamp, f"history item {index} timestamp")
    ordered = tuple(
        sorted(
            history,
            key=lambda observation: observation.timestamp.astimezone(UTC),
        )
    )
    previous_timestamp: datetime | None = None
    for index, observation in enumerate(ordered):
        if previous_timestamp is not None and (
            observation.timestamp.astimezone(UTC) == previous_timestamp.astimezone(UTC)
        ):
            raise LoadForecastError("load history contains duplicate timestamps")
        if (
            isinstance(observation.power_w, bool)
            or not isinstance(observation.power_w, (int, float))
            or not isfinite(observation.power_w)
            or observation.power_w < 0
        ):
            raise LoadForecastError(
                f"history item {index} load power must be finite and nonnegative"
            )
        if (
            isinstance(observation.temperature_c, bool)
            or not isinstance(observation.temperature_c, (int, float))
            or not isfinite(observation.temperature_c)
        ):
            raise LoadForecastError(f"history item {index} temperature must be finite")
        if not isinstance(observation.condition, str) or not observation.condition:
            raise LoadForecastError(
                f"history item {index} weather condition must be nonempty"
            )
        previous_timestamp = observation.timestamp
    return ordered


def _features(
    timestamps: Sequence[datetime],
    temperatures: Sequence[float],
    conditions: Sequence[str],
    timezone: ZoneInfo,
    *,
    temperature_mean: float,
    temperature_scale: float,
    condition_index: dict[str, int],
) -> np.ndarray:
    condition_count = len(condition_index)
    matrix = np.zeros((len(timestamps), 1 + 168 + 12 + 2 + condition_count))
    matrix[:, 0] = 1
    for row, timestamp in enumerate(timestamps):
        matrix[row, 1 + _hour_of_week(timestamp, timezone)] = 1
        matrix[row, 1 + 168 + _month(timestamp, timezone)] = 1
        temperature_z = (temperatures[row] - temperature_mean) / temperature_scale
        matrix[row, 181] = temperature_z
        matrix[row, 182] = temperature_z**2
        if (condition := condition_index.get(conditions[row])) is not None:
            matrix[row, 183 + condition] = 1
    return matrix


def _baseline(
    training: Sequence[LoadObservation],
    targets: Sequence[datetime],
    timezone: ZoneInfo,
) -> np.ndarray:
    month_hour_values: dict[tuple[int, int], list[float]] = defaultdict(list)
    hour_values: dict[int, list[float]] = defaultdict(list)
    for observation in training:
        hour = _hour_of_week(observation.timestamp, timezone)
        month_hour_values[(_month(observation.timestamp, timezone), hour)].append(
            observation.power_w
        )
        hour_values[hour].append(observation.power_w)

    result: list[float] = []
    for timestamp in targets:
        hour = _hour_of_week(timestamp, timezone)
        values = month_hour_values.get((_month(timestamp, timezone), hour))
        if not values:
            values = hour_values.get(hour)
        if not values:
            raise LoadForecastError(
                "load history does not cover the forecast time-of-week"
            )
        result.append(sum(values) / len(values))
    return np.asarray(result)


def _fit_ridge(
    observations: Sequence[LoadObservation], timezone: ZoneInfo
) -> tuple[np.ndarray, float, float, dict[str, int]]:
    temperatures = np.asarray(
        [observation.temperature_c for observation in observations]
    )
    temperature_mean = float(np.mean(temperatures))
    temperature_scale = float(np.std(temperatures)) or 1.0
    conditions = sorted({observation.condition for observation in observations})
    condition_index = {condition: index for index, condition in enumerate(conditions)}
    features = _features(
        [observation.timestamp for observation in observations],
        [observation.temperature_c for observation in observations],
        [observation.condition for observation in observations],
        timezone,
        temperature_mean=temperature_mean,
        temperature_scale=temperature_scale,
        condition_index=condition_index,
    )
    loads = np.asarray([observation.power_w for observation in observations])
    regularization = np.eye(features.shape[1]) * _RIDGE_ALPHA
    regularization[0, 0] = 0
    coefficients = np.linalg.solve(
        features.T @ features + regularization,
        features.T @ loads,
    )
    return coefficients, temperature_mean, temperature_scale, condition_index


def _observation_features(
    observations: Sequence[LoadObservation],
    timezone: ZoneInfo,
    *,
    temperature_mean: float,
    temperature_scale: float,
    condition_index: dict[str, int],
) -> np.ndarray:
    return _features(
        [observation.timestamp for observation in observations],
        [observation.temperature_c for observation in observations],
        [observation.condition for observation in observations],
        timezone,
        temperature_mean=temperature_mean,
        temperature_scale=temperature_scale,
        condition_index=condition_index,
    )


def forecast_site_load(
    history: Sequence[LoadObservation],
    weather_forecast: Sequence[WeatherForecastPoint],
    timezone_name: str,
) -> LoadForecastResult:
    """Fit a weather model, validate it against a seasonal baseline, and forecast."""
    timezone = ZoneInfo(timezone_name)
    observations = _validate_history(history)
    if not isinstance(weather_forecast, Sequence) or isinstance(
        weather_forecast, (str, bytes, bytearray)
    ):
        raise TypeError("weather forecast must be a sequence")
    if not weather_forecast:
        raise LoadForecastError("weather forecast is empty")

    targets: list[WeatherForecastPoint] = []
    previous_target: datetime | None = None
    for index, point in enumerate(weather_forecast):
        if not isinstance(point, WeatherForecastPoint):
            raise TypeError(f"weather forecast item {index} has an invalid type")
        _validate_timestamp(point.timestamp, f"weather forecast item {index} timestamp")
        if previous_target is not None and (
            point.timestamp.astimezone(UTC) <= previous_target.astimezone(UTC)
        ):
            raise LoadForecastError("weather forecast timestamps must be ordered")
        if (
            isinstance(point.temperature_c, bool)
            or not isinstance(point.temperature_c, (int, float))
            or not isfinite(point.temperature_c)
        ):
            raise LoadForecastError(
                f"weather forecast item {index} temperature must be finite"
            )
        if not isinstance(point.condition, str) or not point.condition:
            raise LoadForecastError(
                f"weather forecast item {index} condition must be nonempty"
            )
        targets.append(point)
        previous_target = point.timestamp

    validation_start = observations[-1].timestamp.astimezone(UTC) - _VALIDATION_WINDOW
    training = tuple(
        observation
        for observation in observations
        if observation.timestamp.astimezone(UTC) < validation_start
    )
    validation = tuple(
        observation
        for observation in observations
        if observation.timestamp.astimezone(UTC) >= validation_start
    )
    if len(training) < _MIN_TRAINING_SAMPLES:
        raise LoadForecastError(
            f"at least {_MIN_TRAINING_SAMPLES} hourly training samples are required"
        )
    if len(validation) < _MIN_VALIDATION_SAMPLES:
        raise LoadForecastError(
            f"at least {_MIN_VALIDATION_SAMPLES} hourly validation samples are required"
        )

    coefficients, temperature_mean, temperature_scale, condition_index = _fit_ridge(
        training,
        timezone,
    )
    validation_features = _observation_features(
        validation,
        timezone,
        temperature_mean=temperature_mean,
        temperature_scale=temperature_scale,
        condition_index=condition_index,
    )
    validation_load = np.asarray([observation.power_w for observation in validation])
    validation_predictions = np.maximum(validation_features @ coefficients, 0)
    weather_model_mae = float(np.mean(np.abs(validation_predictions - validation_load)))
    baseline_predictions = _baseline(
        training,
        [observation.timestamp for observation in validation],
        timezone,
    )
    baseline_mae = float(np.mean(np.abs(baseline_predictions - validation_load)))

    final_coefficients, final_mean, final_scale, final_condition_index = _fit_ridge(
        observations,
        timezone,
    )
    target_features = _features(
        [point.timestamp for point in targets],
        [point.temperature_c for point in targets],
        [point.condition for point in targets],
        timezone,
        temperature_mean=final_mean,
        temperature_scale=final_scale,
        condition_index=final_condition_index,
    )
    predictions = np.maximum(target_features @ final_coefficients, 0)
    return LoadForecastResult(
        predictions=tuple(
            LoadPrediction(point.timestamp, float(power_w))
            for point, power_w in zip(targets, predictions, strict=True)
        ),
        weather_model_mae_w=weather_model_mae,
        baseline_mae_w=baseline_mae,
        history_sample_count=len(observations),
        validation_sample_count=len(validation),
        validation_passed=weather_model_mae <= baseline_mae,
    )
