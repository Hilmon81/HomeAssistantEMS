"""Tests for the pure weather-aware load forecaster."""

import importlib
import sys
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from math import pi, sin
from pathlib import Path
from types import ModuleType
from zoneinfo import ZoneInfo

import pytest

_PROJECT_ROOT = Path(__file__).resolve().parents[1]
_INTEGRATION_PATH = _PROJECT_ROOT / "custom_components" / "homeassistant_ems"
for _name, _path in (
    ("custom_components", _PROJECT_ROOT / "custom_components"),
    ("custom_components.homeassistant_ems", _INTEGRATION_PATH),
):
    if _name not in sys.modules:
        _package = ModuleType(_name)
        _package.__path__ = [str(_path)]
        sys.modules[_name] = _package

_load_forecast = importlib.import_module(
    "custom_components.homeassistant_ems.load_forecast"
)
LoadForecastError = _load_forecast.LoadForecastError
LoadObservation = _load_forecast.LoadObservation
WeatherForecastPoint = _load_forecast.WeatherForecastPoint
forecast_site_load = _load_forecast.forecast_site_load


def _history() -> tuple[LoadObservation, ...]:
    timezone = ZoneInfo("Europe/Stockholm")
    start = datetime(2025, 1, 1, tzinfo=UTC)
    history = []
    for hour_index in range(365 * 24):
        timestamp = start + timedelta(hours=hour_index)
        local = timestamp.astimezone(timezone)
        day_of_year = local.timetuple().tm_yday
        temperature = (
            8 + 12 * sin(2 * pi * day_of_year / 365) + 2 * sin(2 * pi * local.hour / 24)
        )
        condition = "rainy" if hour_index % 4 == 0 else "sunny"
        baseline = 800 + local.hour * 10 + local.weekday() * 100 + local.month * 150
        heating = max(18 - temperature, 0) * 80
        weather_load = 100 if condition == "rainy" else 0
        history.append(
            LoadObservation(
                timestamp,
                baseline + heating + weather_load,
                temperature,
                condition,
            )
        )
    return tuple(history)


def test_weather_features_improve_validation_and_predict_heat_pump_load() -> None:
    history = _history()
    start = history[-1].timestamp + timedelta(hours=1)
    forecast = (
        WeatherForecastPoint(start, 0, "rainy"),
        WeatherForecastPoint(start + timedelta(hours=1), 20, "sunny"),
    )

    result = forecast_site_load(history, forecast, "Europe/Stockholm")

    assert result.validation_passed
    assert result.weather_model_mae_w < result.baseline_mae_w
    assert result.predictions[0].power_w > result.predictions[1].power_w
    assert all(prediction.power_w >= 0 for prediction in result.predictions)
    assert result.history_sample_count == len(history)
    assert result.validation_sample_count >= 24 * 7


def test_rejects_naive_history_timestamp() -> None:
    history = (
        LoadObservation(
            datetime.fromisoformat("2025-01-01T00:00:00"), 1000, 5, "cloudy"
        ),
    )

    with pytest.raises(LoadForecastError, match="must include a timezone"):
        forecast_site_load(
            history,
            (WeatherForecastPoint(datetime(2026, 1, 1, tzinfo=UTC), 5, "cloudy"),),
            "Europe/Stockholm",
        )


def test_rejects_duplicate_instants_with_different_offsets() -> None:
    history = (
        LoadObservation(
            datetime.fromisoformat("2025-10-26T02:30:00+02:00"), 1000, 5, "cloudy"
        ),
        LoadObservation(
            datetime.fromisoformat("2025-10-26T01:30:00+01:00"), 1000, 5, "cloudy"
        ),
    )
    forecast = (WeatherForecastPoint(datetime(2026, 1, 1, tzinfo=UTC), 5, "cloudy"),)

    with pytest.raises(LoadForecastError, match="duplicate timestamps"):
        forecast_site_load(history, forecast, "Europe/Stockholm")


def test_refits_final_model_using_holdout_history() -> None:
    history = _history()
    target = (
        WeatherForecastPoint(history[-1].timestamp + timedelta(hours=1), 5, "sunny"),
    )
    updated_holdout = tuple(
        replace(observation, power_w=observation.power_w + 400)
        for observation in history[-24 * 14 :]
    )
    changed_history = (*history[: -24 * 14], *updated_holdout)

    original = forecast_site_load(history, target, "Europe/Stockholm")
    updated = forecast_site_load(changed_history, target, "Europe/Stockholm")

    assert abs(updated.predictions[0].power_w - original.predictions[0].power_w) > 1


def test_requires_sufficient_validation_history() -> None:
    history = _history()[: 24 * 20]
    forecast = (
        WeatherForecastPoint(history[-1].timestamp + timedelta(hours=1), 5, "cloudy"),
    )

    with pytest.raises(LoadForecastError, match="hourly training samples"):
        forecast_site_load(history, forecast, "Europe/Stockholm")
