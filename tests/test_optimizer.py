"""Tests for exact offline site schedule optimization."""

import importlib
import sys
import unittest
from datetime import datetime
from pathlib import Path
from types import MappingProxyType, ModuleType
from unittest.mock import AsyncMock, patch, sentinel

from homeassistant.core import HomeAssistant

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

_site_data = importlib.import_module("custom_components.homeassistant_ems.site_data")
_price_series = importlib.import_module(
    "custom_components.homeassistant_ems.price_series"
)
_optimizer = importlib.import_module("custom_components.homeassistant_ems.optimizer")

BatteryData = _site_data.BatteryData
BatteryParameters = _site_data.BatteryParameters
InverterData = _site_data.InverterData
SiteData = _site_data.SiteData
SiteLimits = _site_data.SiteLimits
SourceMeasurement = _site_data.SourceMeasurement
PriceInterval = _price_series.PriceInterval
SiteForecastInterval = _optimizer.SiteForecastInterval
async_optimize_site_schedule = _optimizer.async_optimize_site_schedule
optimize_site_schedule = _optimizer.optimize_site_schedule


def _battery(identifier: str, soc: float = 50) -> BatteryData:
    return BatteryData(
        identifier=identifier,
        name=identifier,
        state_of_charge=SourceMeasurement(
            source_entity_id=f"sensor.{identifier}_soc",
            value=soc,
            unit="%",
            source_last_updated=None,
        ),
        power=None,
        parameters=BatteryParameters(
            capacity_kwh=10,
            min_soc_percent=10,
            reserve_soc_percent=20,
            max_soc_percent=90,
            max_charge_power_w=1000,
            max_discharge_power_w=1000,
            charge_efficiency_percent=100,
            discharge_efficiency_percent=100,
        ),
    )


def _site(
    batteries: tuple[BatteryData, ...],
    *,
    import_limit: float | None = None,
    inverter_limit: float = 10000,
    prices: tuple[PriceInterval, ...] | None = None,
) -> SiteData:
    inverter = InverterData(
        identifier="inverter-a",
        name="Inverter A",
        ac_power=SourceMeasurement(
            source_entity_id="sensor.inverter_power",
            value=0,
            unit="W",
            source_last_updated=None,
        ),
        max_ac_power_w=inverter_limit,
        batteries=batteries,
    )
    return SiteData(
        site_name="Site",
        measurements=MappingProxyType({}),
        limits=SiteLimits(import_limit, None),
        inverters=(inverter,),
        price_today=prices
        if prices is not None
        else (
            PriceInterval(
                datetime.fromisoformat("2026-11-24T11:00:00+01:00"),
                datetime.fromisoformat("2026-11-24T12:00:00+01:00"),
                0.1,
                "SEK/kWh",
            ),
            PriceInterval(
                datetime.fromisoformat("2026-11-24T12:00:00+01:00"),
                datetime.fromisoformat("2026-11-24T13:00:00+01:00"),
                1.0,
                "SEK/kWh",
            ),
        ),
        price_tomorrow=(),
        price_series_errors=MappingProxyType({}),
    )


def _forecasts(
    *,
    load: tuple[float, float] = (1000, 1000),
    pv: tuple[float, float] = (0, 0),
) -> tuple[SiteForecastInterval, ...]:
    starts = ("2026-11-24T11:00:00+01:00", "2026-11-24T12:00:00+01:00")
    ends = ("2026-11-24T12:00:00+01:00", "2026-11-24T13:00:00+01:00")
    return tuple(
        SiteForecastInterval(
            datetime.fromisoformat(start),
            datetime.fromisoformat(end),
            load[index],
            {"inverter-a": pv[index]},
        )
        for index, (start, end) in enumerate(zip(starts, ends, strict=True))
    )


def _forecast_intervals(
    bounds: tuple[tuple[str, str], ...],
    *,
    load: tuple[float, ...],
    pv: tuple[float, ...],
) -> tuple[SiteForecastInterval, ...]:
    return tuple(
        SiteForecastInterval(
            datetime.fromisoformat(start),
            datetime.fromisoformat(end),
            load[index],
            {"inverter-a": pv[index]},
        )
        for index, (start, end) in enumerate(bounds)
    )


class SiteScheduleOptimizationTests(unittest.TestCase):
    """Verify coordinated dispatch, objective priority, and configured limits."""

    def test_arbitrages_spot_prices_with_signed_battery_schedule(self) -> None:
        result = optimize_site_schedule(
            _site((_battery("battery-a", soc=20),)), _forecasts()
        )

        schedule = result.battery_schedules["battery-a"]
        self.assertAlmostEqual(schedule[0].power_w, -1000)
        self.assertAlmostEqual(schedule[1].power_w, 1000)
        self.assertAlmostEqual(result.modeled_cost_sek, 0.2)
        self.assertAlmostEqual(result.intervals[1].grid_import_power_w, 0)

    def test_coordinates_multiple_batteries_under_site_import_limit(self) -> None:
        result = optimize_site_schedule(
            _site((_battery("battery-a"), _battery("battery-b")), import_limit=1000),
            _forecasts(load=(0, 2000)),
        )

        self.assertEqual(set(result.battery_schedules), {"battery-a", "battery-b"})
        self.assertAlmostEqual(result.battery_schedules["battery-a"][1].power_w, 1000)
        self.assertAlmostEqual(result.battery_schedules["battery-b"][1].power_w, 1000)
        self.assertAlmostEqual(result.intervals[1].grid_import_power_w, 0)

    def test_uses_pv_for_battery_charge_on_cost_tie(self) -> None:
        site = _site((_battery("battery-a", soc=20),))
        site = SiteData(
            site_name=site.site_name,
            measurements=site.measurements,
            limits=site.limits,
            inverters=site.inverters,
            price_today=(
                PriceInterval(
                    site.price_today[0].start,
                    site.price_today[0].end,
                    0,
                    "SEK/kWh",
                ),
            ),
            price_tomorrow=(),
            price_series_errors=site.price_series_errors,
        )
        forecast = (
            SiteForecastInterval(
                datetime.fromisoformat("2026-11-24T11:00:00+01:00"),
                datetime.fromisoformat("2026-11-24T12:00:00+01:00"),
                0,
                {"inverter-a": 1000},
            ),
        )

        result = optimize_site_schedule(site, forecast)

        self.assertAlmostEqual(result.battery_schedules["battery-a"][0].power_w, -1000)
        self.assertAlmostEqual(result.pv_self_consumed_kwh, 1)
        self.assertAlmostEqual(result.intervals[0].grid_export_power_w, 0)

    def test_enforces_absolute_inverter_power_limit(self) -> None:
        result = optimize_site_schedule(
            _site((_battery("battery-a", soc=20),), inverter_limit=1000),
            _forecasts(load=(0, 1000), pv=(0, 1000)),
        )

        self.assertAlmostEqual(result.battery_schedules["battery-a"][1].power_w, 0)
        self.assertAlmostEqual(result.intervals[1].grid_export_power_w, 0)

    def test_rejects_negative_site_limit_before_solving(self) -> None:
        site = _site((_battery("battery-a"),), import_limit=-1)

        with self.assertRaisesRegex(ValueError, "grid import limit"):
            optimize_site_schedule(site, _forecasts())

    def test_forecast_copies_pv_mapping(self) -> None:
        pv = {"inverter-a": 1000}
        forecast = SiteForecastInterval(
            datetime.fromisoformat("2026-11-24T11:00:00+01:00"),
            datetime.fromisoformat("2026-11-24T12:00:00+01:00"),
            0,
            pv,
        )
        pv["inverter-a"] = 2000

        self.assertEqual(forecast.pv_power_by_inverter_w["inverter-a"], 1000)

    def test_arbitrages_across_15_minute_intervals(self) -> None:
        prices = (
            PriceInterval(
                datetime.fromisoformat("2026-11-24T11:00:00+01:00"),
                datetime.fromisoformat("2026-11-24T11:15:00+01:00"),
                0.1,
                "SEK/kWh",
            ),
            PriceInterval(
                datetime.fromisoformat("2026-11-24T11:15:00+01:00"),
                datetime.fromisoformat("2026-11-24T11:30:00+01:00"),
                1.0,
                "SEK/kWh",
            ),
        )
        forecasts = _forecast_intervals(
            (
                ("2026-11-24T11:00:00+01:00", "2026-11-24T11:15:00+01:00"),
                ("2026-11-24T11:15:00+01:00", "2026-11-24T11:30:00+01:00"),
            ),
            load=(1000, 1000),
            pv=(0, 0),
        )

        result = optimize_site_schedule(
            _site((_battery("battery-a", soc=20),), prices=prices),
            forecasts,
        )

        self.assertAlmostEqual(result.battery_schedules["battery-a"][0].power_w, -1000)
        self.assertAlmostEqual(result.battery_schedules["battery-a"][1].power_w, 1000)
        self.assertAlmostEqual(result.modeled_cost_sek, 0.05)

    def test_uses_elapsed_time_across_dst_transition(self) -> None:
        start = datetime.fromisoformat("2026-10-25T02:45:00+02:00")
        end = datetime.fromisoformat("2026-10-25T02:15:00+01:00")
        prices = (PriceInterval(start, end, 0, "SEK/kWh"),)
        forecasts = (
            SiteForecastInterval(
                start,
                end,
                0,
                {"inverter-a": 1000},
            ),
        )
        site = _site(
            (_battery("battery-a", soc=20),),
            prices=prices,
        )

        result = optimize_site_schedule(site, forecasts)

        self.assertAlmostEqual(result.battery_schedules["battery-a"][0].power_w, -1000)
        self.assertAlmostEqual(result.pv_self_consumed_kwh, 0.5)

    def test_respects_efficiency_and_terminal_reserve(self) -> None:
        battery = _battery("battery-a", soc=20)
        battery = BatteryData(
            identifier=battery.identifier,
            name=battery.name,
            state_of_charge=battery.state_of_charge,
            power=battery.power,
            parameters=BatteryParameters(
                capacity_kwh=10,
                min_soc_percent=10,
                reserve_soc_percent=20,
                max_soc_percent=90,
                max_charge_power_w=1000,
                max_discharge_power_w=1000,
                charge_efficiency_percent=90,
                discharge_efficiency_percent=80,
            ),
        )

        result = optimize_site_schedule(_site((battery,)), _forecasts())

        self.assertAlmostEqual(result.battery_schedules["battery-a"][0].power_w, -1000)
        self.assertAlmostEqual(result.battery_schedules["battery-a"][1].power_w, 720)


async def test_async_optimizer_delegates_to_executor(
    hass: HomeAssistant,
) -> None:
    """Submit the solver to Home Assistant's executor API."""
    site = _site((_battery("battery-a"),))
    forecasts = _forecasts()
    executor = AsyncMock(return_value=sentinel.result)

    with patch.object(hass, "async_add_executor_job", executor):
        result = await async_optimize_site_schedule(hass, site, forecasts)

    assert result is sentinel.result
    executor.assert_awaited_once_with(
        optimize_site_schedule,
        site,
        forecasts,
    )


if __name__ == "__main__":
    unittest.main()
