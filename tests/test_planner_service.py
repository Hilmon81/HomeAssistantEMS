"""Tests for the on-demand, read-only planner service."""

from datetime import UTC, datetime, timedelta
from types import MappingProxyType, SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.const import UnitOfTemperature
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.homeassistant_ems import async_setup
from custom_components.homeassistant_ems.const import (
    CONF_FORECAST_SETTINGS,
    CONF_SITE_NAME,
    CONF_SOLCAST_ENTITY,
    CONF_WEATHER_ENTITY,
    DOMAIN,
    KEY_LOAD_POWER,
    SERVICE_PLAN_SCHEDULE,
)
from custom_components.homeassistant_ems.load_forecast import LoadForecastResult
from custom_components.homeassistant_ems.planner_service import async_plan_schedule
from custom_components.homeassistant_ems.site_data import (
    InverterData,
    SiteData,
    SiteLimits,
    SourceMeasurement,
)


async def test_registered_service_returns_planner_response(
    hass: HomeAssistant,
) -> None:
    """The service selects a configured site and returns the planner response."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="North house",
        data={CONF_SITE_NAME: "North house"},
    )
    entry.add_to_hass(hass)
    snapshot = object()
    entry.runtime_data = SimpleNamespace(site_data=SimpleNamespace(snapshot=snapshot))
    await async_setup(hass, {})

    with patch(
        "custom_components.homeassistant_ems.planner_service.async_plan_schedule",
        new=AsyncMock(return_value={"modeled_cost_sek": 1.25}),
    ) as plan:
        response = await hass.services.async_call(
            DOMAIN,
            SERVICE_PLAN_SCHEDULE,
            {CONF_SITE_NAME: "North house"},
            blocking=True,
            return_response=True,
        )

    assert response == {"modeled_cost_sek": 1.25}
    plan.assert_awaited_once_with(hass, entry, snapshot)


async def test_failed_load_validation_stops_before_optimization(
    hass: HomeAssistant,
) -> None:
    """A model that loses to baseline must never reach the optimizer."""
    weather_entity = "weather.home"
    solcast_entity = "sensor.solcast"
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="North house",
        data={CONF_SITE_NAME: "North house"},
        options={
            CONF_FORECAST_SETTINGS: {
                CONF_WEATHER_ENTITY: weather_entity,
                CONF_SOLCAST_ENTITY: solcast_entity,
            }
        },
    )
    hass.states.async_set(
        weather_entity,
        "cloudy",
        {"temperature_unit": UnitOfTemperature.CELSIUS},
    )
    hass.states.async_set(solcast_entity, "1", {"detailedForecast": []})
    site = SiteData(
        site_name="North house",
        measurements=MappingProxyType(
            {KEY_LOAD_POWER: SourceMeasurement("sensor.load", 1000, "W", None)}
        ),
        limits=SiteLimits(None, None),
        inverters=(
            InverterData(
                "inverter-a",
                "Inverter A",
                SourceMeasurement("sensor.inverter", 0, "W", None),
                None,
                (),
            ),
        ),
        price_today=(),
        price_tomorrow=(),
        price_series_errors=MappingProxyType({}),
    )
    future = datetime.now(UTC) + timedelta(hours=1)
    forecast_result = LoadForecastResult(
        predictions=(),
        weather_model_mae_w=120,
        baseline_mae_w=100,
        history_sample_count=1000,
        validation_sample_count=168,
        validation_passed=False,
    )

    with (
        patch.object(hass, "async_add_executor_job", new=AsyncMock(return_value={})),
        patch.object(
            hass.services,
            "async_call",
            new=AsyncMock(
                return_value={
                    weather_entity: {
                        "forecast": [
                            {
                                "datetime": future.isoformat(),
                                "temperature": 5,
                                "condition": "cloudy",
                            }
                        ]
                    }
                }
            ),
        ),
        patch(
            "custom_components.homeassistant_ems.planner_service.build_hourly_observations",
            return_value=(),
        ),
        patch(
            "custom_components.homeassistant_ems.planner_service.forecast_site_load",
            return_value=forecast_result,
        ),
        patch(
            "custom_components.homeassistant_ems.planner_service.async_optimize_site_schedule",
            new=AsyncMock(),
        ) as optimize,
        pytest.raises(HomeAssistantError, match="failed holdout validation"),
    ):
        await async_plan_schedule(hass, entry, site)

    optimize.assert_not_awaited()
