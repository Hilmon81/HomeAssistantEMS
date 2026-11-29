"""Tests for Home Assistant forecast data conversion."""

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

import pytest
from homeassistant.const import UnitOfTemperature

from custom_components.homeassistant_ems.forecast_data import (
    ForecastDataError,
    LoadPredictionPoint,
    PVForecastPoint,
    average_held_power,
    build_hourly_observations,
    parse_solcast_forecast,
    parse_weather_forecast,
)


@dataclass(frozen=True)
class _RecordedState:
    state: str
    attributes: dict[str, object]
    last_updated: datetime


def test_builds_hourly_power_averages_and_converts_recorded_weather() -> None:
    start = datetime(2026, 1, 1, tzinfo=UTC)
    load_states = (
        _RecordedState("1", {"unit_of_measurement": "kW"}, start),
        _RecordedState(
            "2",
            {"unit_of_measurement": "kW"},
            start + timedelta(minutes=30),
        ),
    )
    weather_states = (
        _RecordedState(
            "cloudy",
            {"temperature": 68, "temperature_unit": UnitOfTemperature.FAHRENHEIT},
            start + timedelta(minutes=30),
        ),
        _RecordedState(
            "sunny",
            {"temperature": 50, "temperature_unit": UnitOfTemperature.FAHRENHEIT},
            start + timedelta(hours=1, minutes=30),
        ),
    )

    observations = build_hourly_observations(
        load_states, weather_states, start, start + timedelta(hours=2)
    )

    assert [observation.power_w for observation in observations] == [1500, 2000]
    assert [observation.temperature_c for observation in observations] == [20, 10]
    assert [observation.condition for observation in observations] == [
        "cloudy",
        "sunny",
    ]


def test_parses_hourly_weather_action_response() -> None:
    timestamp = datetime(2026, 1, 1, tzinfo=UTC)
    response = {
        "weather.home": {
            "forecast": [
                {
                    "datetime": timestamp.isoformat(),
                    "temperature": 68,
                    "condition": "cloudy",
                }
            ]
        }
    }

    points = parse_weather_forecast(
        response, "weather.home", UnitOfTemperature.FAHRENHEIT
    )

    assert points[0].timestamp == timestamp
    assert points[0].temperature_c == 20
    assert points[0].condition == "cloudy"


def test_holds_solcast_power_across_price_intervals() -> None:
    attributes = {
        "detailedForecast": [
            {"period_start": "2026-01-01T00:00:00+00:00", "pv_estimate": 1.0},
            {"period_start": "2026-01-01T00:30:00+00:00", "pv_estimate": 3.0},
        ]
    }
    points = parse_solcast_forecast(attributes)

    average_power = average_held_power(
        points,
        datetime(2026, 1, 1, 0, 15, tzinfo=UTC),
        datetime(2026, 1, 1, 0, 45, tzinfo=UTC),
        timedelta(minutes=30),
        "Solcast",
    )

    assert average_power == 2000


def test_rejects_gaps_in_held_power_forecast() -> None:
    points = (
        PVForecastPoint(datetime(2026, 1, 1, tzinfo=UTC), 1000),
        PVForecastPoint(datetime(2026, 1, 1, 1, tzinfo=UTC), 1000),
    )

    with pytest.raises(ForecastDataError, match="has a gap"):
        average_held_power(
            points,
            datetime(2026, 1, 1, 0, 15, tzinfo=UTC),
            datetime(2026, 1, 1, 0, 45, tzinfo=UTC),
            timedelta(minutes=30),
            "Solcast",
        )


def test_holds_hourly_load_prediction_for_shorter_price_interval() -> None:
    points = (LoadPredictionPoint(datetime(2026, 1, 1, tzinfo=UTC), 1200),)

    average_power = average_held_power(
        points,
        datetime(2026, 1, 1, 0, 15, tzinfo=UTC),
        datetime(2026, 1, 1, 0, 30, tzinfo=UTC),
        timedelta(hours=1),
        "load",
    )

    assert average_power == 1200
