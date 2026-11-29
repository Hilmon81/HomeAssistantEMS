"""On-demand Home Assistant service for forecast-backed site planning."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from functools import partial

import voluptuous as vol
from homeassistant.components import weather
from homeassistant.components.recorder import history
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import ATTR_ENTITY_ID
from homeassistant.core import (
    HomeAssistant,
    ServiceCall,
    ServiceResponse,
    State,
    SupportsResponse,
)
from homeassistant.exceptions import HomeAssistantError
from homeassistant.util import dt as dt_util

from .const import (
    CONF_FORECAST_SETTINGS,
    CONF_SITE_NAME,
    CONF_SOLCAST_ENTITY,
    CONF_WEATHER_ENTITY,
    DOMAIN,
    KEY_LOAD_POWER,
    SERVICE_PLAN_SCHEDULE,
)
from .forecast_data import (
    ForecastDataError,
    LoadPredictionPoint,
    average_held_power,
    build_hourly_observations,
    parse_solcast_forecast,
    parse_weather_forecast,
)
from .load_forecast import LoadForecastError, forecast_site_load
from .optimizer import (
    OptimizationError,
    SiteForecastInterval,
    async_optimize_site_schedule,
)
from .price_series import PriceInterval
from .site_data import SiteData

_HISTORY_WINDOW = timedelta(days=365)
_HOUR = timedelta(hours=1)
_SOLCAST_INTERVAL = timedelta(minutes=30)


def register_planner_service(hass: HomeAssistant) -> None:
    """Register one response-only service for all configured EMS sites."""
    if hass.services.has_service(DOMAIN, SERVICE_PLAN_SCHEDULE):
        return

    async def handle_plan_schedule(call: ServiceCall) -> ServiceResponse:
        site_name = call.data[CONF_SITE_NAME]
        entries = [
            entry
            for entry in hass.config_entries.async_entries(DOMAIN)
            if entry.title == site_name
        ]
        if not entries:
            raise HomeAssistantError(f"No EMS site named {site_name!r} is configured")
        if len(entries) != 1:
            raise HomeAssistantError(f"EMS site name {site_name!r} is ambiguous")

        entry = entries[0]
        runtime_data = entry.runtime_data
        site_data_coordinator = getattr(runtime_data, "site_data", None)
        if site_data_coordinator is None:
            raise HomeAssistantError(f"EMS site {site_name!r} is not loaded")
        return await async_plan_schedule(
            hass,
            entry,
            site_data_coordinator.snapshot,
        )

    hass.services.async_register(
        DOMAIN,
        SERVICE_PLAN_SCHEDULE,
        handle_plan_schedule,
        schema=vol.Schema({vol.Required(CONF_SITE_NAME): str}),
        supports_response=SupportsResponse.ONLY,
    )


async def async_plan_schedule(
    hass: HomeAssistant,
    entry: ConfigEntry,
    site: SiteData,
) -> ServiceResponse:
    """Collect read-only forecasts, validate the model, and run the offline planner."""
    settings = entry.options.get(CONF_FORECAST_SETTINGS, {})
    if not isinstance(settings, Mapping):
        raise HomeAssistantError("Forecast source settings are invalid")
    weather_entity = settings.get(CONF_WEATHER_ENTITY)
    solcast_entity = settings.get(CONF_SOLCAST_ENTITY)
    if not isinstance(weather_entity, str) or not weather_entity:
        raise HomeAssistantError("Select a weather entity in EMS forecast settings")
    if not isinstance(solcast_entity, str) or not solcast_entity:
        raise HomeAssistantError(
            "Select a combined Solcast sensor in EMS forecast settings"
        )
    if len(site.inverters) != 1:
        raise HomeAssistantError(
            "The combined Solcast forecast requires exactly one configured inverter"
        )

    load_measurement = site.measurements.get(KEY_LOAD_POWER)
    if load_measurement is None:
        raise HomeAssistantError("Map a site load power sensor before planning")
    if load_measurement.unit_error is not None:
        raise HomeAssistantError(
            f"Site load sensor has an invalid unit: {load_measurement.unit_error}"
        )

    weather_state = hass.states.get(weather_entity)
    if weather_state is None or weather_state.state in ("unknown", "unavailable"):
        raise HomeAssistantError(f"Weather entity {weather_entity!r} is unavailable")
    temperature_unit = weather_state.attributes.get("temperature_unit")
    if not isinstance(temperature_unit, str):
        raise HomeAssistantError(
            f"Weather entity {weather_entity!r} has no temperature unit"
        )
    solcast_state = hass.states.get(solcast_entity)
    if solcast_state is None or solcast_state.state in ("unknown", "unavailable"):
        raise HomeAssistantError(f"Solcast entity {solcast_entity!r} is unavailable")

    timezone_name = hass.config.time_zone
    if not timezone_name:
        raise HomeAssistantError("Home Assistant time zone is not configured")
    now = dt_util.utcnow()
    history_start = now - _HISTORY_WINDOW
    history_states = await hass.async_add_executor_job(
        partial(
            history.get_significant_states,
            hass,
            history_start,
            now,
            entity_ids=[load_measurement.source_entity_id, weather_entity],
            include_start_time_state=True,
            significant_changes_only=False,
        )
    )
    load_states = _require_states(
        history_states.get(load_measurement.source_entity_id, []),
        load_measurement.source_entity_id,
    )
    weather_states = _require_states(
        history_states.get(weather_entity, []),
        weather_entity,
    )

    try:
        observations = build_hourly_observations(
            load_states,
            weather_states,
            history_start,
            now,
        )
        weather_response = await hass.services.async_call(
            weather.DOMAIN,
            weather.SERVICE_GET_FORECASTS,
            {ATTR_ENTITY_ID: weather_entity, "type": "hourly"},
            blocking=True,
            return_response=True,
        )
        weather_forecast = parse_weather_forecast(
            weather_response,
            weather_entity,
            temperature_unit,
        )
        load_forecast = forecast_site_load(
            observations,
            weather_forecast,
            timezone_name,
        )
        if not load_forecast.validation_passed:
            raise HomeAssistantError(
                "Weather-aware load forecast failed holdout validation "
                f"(model MAE {load_forecast.weather_model_mae_w:.1f} W; "
                f"baseline MAE {load_forecast.baseline_mae_w:.1f} W)"
            )
        pv_forecast = parse_solcast_forecast(solcast_state.attributes)
        if site.price_series_errors:
            raise HomeAssistantError("Price source contains invalid intervals")
        prices = _future_prices(site, now)
        inverter_id = site.inverters[0].identifier
        load_points = tuple(
            LoadPredictionPoint(prediction.timestamp, prediction.power_w)
            for prediction in load_forecast.predictions
        )
        forecasts = tuple(
            SiteForecastInterval(
                price.start,
                price.end,
                average_held_power(
                    load_points,
                    price.start,
                    price.end,
                    _HOUR,
                    "load",
                ),
                {
                    inverter_id: average_held_power(
                        pv_forecast,
                        price.start,
                        price.end,
                        _SOLCAST_INTERVAL,
                        "Solcast",
                    )
                },
            )
            for price in prices
        )
        planning_site = replace(site, price_today=prices, price_tomorrow=())
        optimized = await async_optimize_site_schedule(
            hass,
            planning_site,
            forecasts,
        )
    except (
        ForecastDataError,
        LoadForecastError,
        OptimizationError,
        TypeError,
        ValueError,
    ) as err:
        raise HomeAssistantError(str(err)) from err

    battery_names = {
        battery.identifier: battery.name
        for inverter in site.inverters
        for battery in inverter.batteries
    }
    return {
        "site_name": site.site_name,
        "load_forecast": {
            "weather_model_mae_w": load_forecast.weather_model_mae_w,
            "baseline_mae_w": load_forecast.baseline_mae_w,
            "history_sample_count": load_forecast.history_sample_count,
            "validation_sample_count": load_forecast.validation_sample_count,
            "validation_passed": load_forecast.validation_passed,
        },
        "modeled_cost_sek": optimized.modeled_cost_sek,
        "pv_self_consumed_kwh": optimized.pv_self_consumed_kwh,
        "intervals": [
            {
                "start": forecast.start.isoformat(),
                "end": forecast.end.isoformat(),
                "load_power_w": forecast.load_power_w,
                "pv_power_by_inverter_w": dict(forecast.pv_power_by_inverter_w),
                "grid_import_power_w": interval.grid_import_power_w,
                "grid_export_power_w": interval.grid_export_power_w,
                "pv_self_consumed_power_w": interval.pv_self_consumed_power_w,
            }
            for forecast, interval in zip(forecasts, optimized.intervals, strict=True)
        ],
        "battery_schedules": {
            battery_names[identifier]: [
                {
                    "start": interval.start.isoformat(),
                    "end": interval.end.isoformat(),
                    "power_w": interval.power_w,
                }
                for interval in schedule
            ]
            for identifier, schedule in optimized.battery_schedules.items()
        },
    }


def _require_states(states: Sequence[object], entity_id: str) -> tuple[State, ...]:
    if any(not isinstance(state, State) for state in states):
        raise HomeAssistantError(
            f"Recorder returned an unsupported state format for {entity_id!r}"
        )
    return tuple(state for state in states if isinstance(state, State))


def _future_prices(site: SiteData, now: datetime) -> tuple[PriceInterval, ...]:
    prices = tuple(
        price
        for price in (*site.price_today, *site.price_tomorrow)
        if price.start.astimezone(UTC) >= now.astimezone(UTC)
    )
    if not prices:
        raise HomeAssistantError("No future price intervals are available")
    return prices
