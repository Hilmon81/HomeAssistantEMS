"""Tests for the pure, per-battery schedule simulator."""

import importlib
import sys
import unittest
from datetime import datetime
from pathlib import Path
from types import ModuleType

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
_simulation = importlib.import_module("custom_components.homeassistant_ems.simulation")
BatteryData = _site_data.BatteryData
BatteryParameters = _site_data.BatteryParameters
SourceMeasurement = _site_data.SourceMeasurement
BatteryScheduleInterval = _simulation.BatteryScheduleInterval
simulate_configured_battery_schedule = _simulation.simulate_configured_battery_schedule
simulate_battery_schedule = _simulation.simulate_battery_schedule


def _parameters(
    *,
    capacity_kwh: float | None = 10,
    min_soc_percent: float | None = 10,
    reserve_soc_percent: float | None = 20,
    max_soc_percent: float | None = 90,
    max_charge_power_w: float | None = 2000,
    max_discharge_power_w: float | None = 2000,
    charge_efficiency_percent: float | None = 90,
    discharge_efficiency_percent: float | None = 80,
) -> BatteryParameters:
    """Create documented fixture parameters for a test battery."""
    return BatteryParameters(
        capacity_kwh=capacity_kwh,
        min_soc_percent=min_soc_percent,
        reserve_soc_percent=reserve_soc_percent,
        max_soc_percent=max_soc_percent,
        max_charge_power_w=max_charge_power_w,
        max_discharge_power_w=max_discharge_power_w,
        charge_efficiency_percent=charge_efficiency_percent,
        discharge_efficiency_percent=discharge_efficiency_percent,
    )


def _interval(start: str, end: str, power_w: float) -> BatteryScheduleInterval:
    """Build an interval from timezone-aware ISO timestamps."""
    return BatteryScheduleInterval(
        start=datetime.fromisoformat(start),
        end=datetime.fromisoformat(end),
        power_w=power_w,
    )


def _battery(
    state_of_charge: SourceMeasurement | None,
) -> BatteryData:
    """Create a configured battery fixture."""
    return BatteryData(
        identifier="battery-a",
        name="Battery A",
        state_of_charge=state_of_charge,
        power=None,
        parameters=_parameters(),
    )


class BatteryScheduleSimulationTests(unittest.TestCase):
    """Verify signed AC-side power, SoC dynamics, and hard constraints."""

    def test_simulates_15_minute_charge_and_hourly_discharge(self) -> None:
        result = simulate_battery_schedule(
            _parameters(),
            50,
            (
                _interval(
                    "2026-11-24T11:00:00+01:00",
                    "2026-11-24T11:15:00+01:00",
                    -1000,
                ),
                _interval(
                    "2026-11-24T11:15:00+01:00",
                    "2026-11-24T12:15:00+01:00",
                    1000,
                ),
            ),
        )

        self.assertTrue(result.feasible)
        self.assertAlmostEqual(result.steps[0].energy_change_kwh, 0.225)
        self.assertAlmostEqual(result.steps[0].end_soc_percent, 52.25)
        self.assertAlmostEqual(result.steps[1].energy_change_kwh, -1.25)
        self.assertAlmostEqual(result.final_soc_percent, 39.75)

    def test_uses_elapsed_time_across_daylight_saving_transition(self) -> None:
        result = simulate_battery_schedule(
            _parameters(),
            50,
            (
                _interval(
                    "2026-10-25T02:45:00+02:00",
                    "2026-10-25T02:15:00+01:00",
                    -1000,
                ),
            ),
        )

        self.assertTrue(result.feasible)
        self.assertAlmostEqual(result.steps[0].energy_change_kwh, 0.45)
        self.assertAlmostEqual(result.final_soc_percent, 54.5)

    def test_reports_reserve_breach_without_clamping_state(self) -> None:
        result = simulate_battery_schedule(
            _parameters(
                min_soc_percent=10,
                reserve_soc_percent=25,
                discharge_efficiency_percent=100,
            ),
            30,
            (
                _interval(
                    "2026-11-24T11:00:00+01:00",
                    "2026-11-24T12:00:00+01:00",
                    1000,
                ),
            ),
        )

        self.assertFalse(result.feasible)
        self.assertEqual(result.steps[0].violations, ("below_reserve_soc",))
        self.assertAlmostEqual(result.final_soc_percent, 20)

    def test_reports_power_and_maximum_soc_breaches_without_clamping(self) -> None:
        result = simulate_battery_schedule(
            _parameters(
                max_soc_percent=90,
                max_charge_power_w=1000,
                charge_efficiency_percent=100,
            ),
            90,
            (
                _interval(
                    "2026-11-24T11:00:00+01:00",
                    "2026-11-24T12:00:00+01:00",
                    -1500,
                ),
            ),
        )

        self.assertFalse(result.feasible)
        self.assertEqual(
            result.steps[0].violations,
            ("maximum_charge_power_exceeded", "above_maximum_soc"),
        )
        self.assertAlmostEqual(result.final_soc_percent, 105)

    def test_rejects_missing_required_parameters(self) -> None:
        with self.assertRaisesRegex(ValueError, "missing battery parameters"):
            simulate_battery_schedule(
                _parameters(capacity_kwh=None),
                50,
                (
                    _interval(
                        "2026-11-24T11:00:00+01:00",
                        "2026-11-24T12:00:00+01:00",
                        0,
                    ),
                ),
            )

    def test_rejects_non_finite_parameters(self) -> None:
        interval = (
            _interval(
                "2026-11-24T11:00:00+01:00",
                "2026-11-24T12:00:00+01:00",
                0,
            ),
        )
        with self.assertRaisesRegex(ValueError, "capacity_kwh must be finite"):
            simulate_battery_schedule(
                _parameters(capacity_kwh=float("inf")), 50, interval
            )

    def test_configured_battery_uses_only_numeric_percent_soc(self) -> None:
        schedule = (
            _interval(
                "2026-11-24T11:00:00+01:00",
                "2026-11-24T11:15:00+01:00",
                0,
            ),
        )
        battery = _battery(
            SourceMeasurement(
                source_entity_id="sensor.battery_soc",
                value=50,
                unit="%",
                source_last_updated=None,
            )
        )

        result = simulate_configured_battery_schedule(battery, schedule)

        self.assertTrue(result.feasible)
        self.assertEqual(result.initial_soc_percent, 50)

    def test_configured_battery_rejects_missing_unavailable_or_wrong_unit_soc(
        self,
    ) -> None:
        schedule = (
            _interval(
                "2026-11-24T11:00:00+01:00",
                "2026-11-24T11:15:00+01:00",
                0,
            ),
        )
        cases = (
            (_battery(None), "not configured"),
            (
                _battery(
                    SourceMeasurement(
                        source_entity_id="sensor.battery_soc",
                        value=None,
                        unit="%",
                        source_last_updated=None,
                    )
                ),
                "unavailable",
            ),
            (
                _battery(
                    SourceMeasurement(
                        source_entity_id="sensor.battery_soc",
                        value=50,
                        unit="W",
                        source_last_updated=None,
                        unit_error="Expected %; received 'W'",
                    )
                ),
                "must use %",
            ),
        )
        for battery, error in cases:
            with self.subTest(error=error), self.assertRaisesRegex(ValueError, error):
                simulate_configured_battery_schedule(battery, schedule)

    def test_rejects_gaps_and_non_finite_power(self) -> None:
        with self.assertRaisesRegex(ValueError, "contiguous and ordered"):
            simulate_battery_schedule(
                _parameters(),
                50,
                (
                    _interval(
                        "2026-11-24T11:00:00+01:00",
                        "2026-11-24T11:15:00+01:00",
                        0,
                    ),
                    _interval(
                        "2026-11-24T11:30:00+01:00",
                        "2026-11-24T11:45:00+01:00",
                        0,
                    ),
                ),
            )

        with self.assertRaisesRegex(ValueError, "power_w must be finite"):
            simulate_battery_schedule(
                _parameters(),
                50,
                (
                    _interval(
                        "2026-11-24T11:00:00+01:00",
                        "2026-11-24T12:00:00+01:00",
                        float("inf"),
                    ),
                ),
            )


if __name__ == "__main__":
    unittest.main()
