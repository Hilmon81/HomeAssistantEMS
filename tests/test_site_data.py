"""Tests for the pure in-memory site data model."""

import importlib
import sys
import unittest
from datetime import datetime
from pathlib import Path
from types import ModuleType, SimpleNamespace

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
SiteDataStore = _site_data.SiteDataStore
_operating_parameters = importlib.import_module(
    "custom_components.homeassistant_ems.operating_parameters"
)


def _state(
    value: str, *, unit: str | None = None, **attributes: object
) -> SimpleNamespace:
    state_attributes = dict(attributes)
    if unit is not None:
        state_attributes["unit_of_measurement"] = unit
    return SimpleNamespace(
        state=value,
        attributes=state_attributes,
        last_updated=datetime.fromisoformat("2026-11-24T11:00:00+01:00"),
    )


class SiteDataTests(unittest.TestCase):
    """Verify source values, units, grouping, and interval updates."""

    def test_builds_mapped_site_inverter_battery_and_price_data(self) -> None:
        options = {
            "site_entities": {
                "grid_power": "sensor.grid",
                "pv_power": "sensor.pv",
                "load_power": "sensor.load",
                "electricity_price": "sensor.price",
            },
            "grid_power_sign": "export_positive",
            "site_limits": {
                "grid_import_limit_w": 12000,
                "grid_export_limit_w": 8000,
            },
            "inverters": [
                {
                    "id": "inv-1",
                    "name": "Inverter A",
                    "ac_power_entity_id": "sensor.inverter",
                    "max_ac_power_w": 10000,
                    "batteries": [
                        {
                            "id": "bat-1",
                            "name": "Battery A",
                            "soc_entity_id": "sensor.soc",
                            "power_entity_id": "sensor.battery_power",
                            "capacity_kwh": 10.2,
                            "min_soc_percent": 10,
                            "reserve_soc_percent": 20,
                            "max_soc_percent": 90,
                            "max_charge_power_w": 4000,
                            "max_discharge_power_w": 5000,
                            "charge_efficiency_percent": 96,
                            "discharge_efficiency_percent": 95,
                        }
                    ],
                }
            ],
        }
        store = SiteDataStore("North house", options)
        store.update_sources(
            {
                "sensor.grid": _state("-125.5", unit="W"),
                "sensor.pv": _state("2.1", unit="kW"),
                "sensor.load": _state("850", unit="W"),
                "sensor.price": _state(
                    "0.31",
                    unit="SEK/kWh",
                    raw_today=[
                        {
                            "start": "2026-11-24T11:00:00+01:00",
                            "end": "2026-11-24T11:15:00+01:00",
                            "value": 0.31,
                        }
                    ],
                ),
                "sensor.inverter": _state("0.85", unit="kW"),
                "sensor.soc": _state("72", unit="%"),
                "sensor.battery_power": _state("-100", unit="W"),
            }
        )

        snapshot = store.snapshot
        self.assertEqual(snapshot.site_name, "North house")
        self.assertEqual(snapshot.measurements["grid_power"].value, -125.5)
        self.assertEqual(
            snapshot.measurements["grid_power"].sign_convention, "export_positive"
        )
        self.assertEqual(snapshot.measurements["grid_power"].unit, "W")
        self.assertIsNone(snapshot.measurements["grid_power"].unit_error)
        self.assertIsNotNone(snapshot.measurements["grid_power"].source_last_updated)
        self.assertEqual(snapshot.measurements["pv_power"].value, 2.1)
        self.assertIsNone(snapshot.measurements["pv_power"].unit_error)
        self.assertEqual(snapshot.measurements["load_power"].value, 850)
        self.assertIsNone(snapshot.measurements["load_power"].unit_error)
        self.assertEqual(snapshot.limits.grid_import_limit_w, 12000)
        self.assertEqual(snapshot.limits.grid_export_limit_w, 8000)
        self.assertEqual(snapshot.inverters[0].ac_power.value, 0.85)
        self.assertEqual(snapshot.inverters[0].ac_power.unit, "kW")
        self.assertIsNone(snapshot.inverters[0].ac_power.unit_error)
        self.assertEqual(snapshot.inverters[0].max_ac_power_w, 10000)
        battery = snapshot.inverters[0].batteries[0]
        self.assertEqual(battery.parameters.capacity_kwh, 10.2)
        self.assertEqual(battery.parameters.min_soc_percent, 10)
        self.assertEqual(battery.parameters.reserve_soc_percent, 20)
        self.assertEqual(battery.parameters.max_soc_percent, 90)
        self.assertEqual(battery.parameters.max_charge_power_w, 4000)
        self.assertEqual(battery.parameters.max_discharge_power_w, 5000)
        self.assertEqual(battery.parameters.charge_efficiency_percent, 96)
        self.assertEqual(battery.parameters.discharge_efficiency_percent, 95)
        self.assertEqual(battery.state_of_charge.value, 72)
        self.assertIsNone(battery.state_of_charge.unit_error)
        self.assertEqual(battery.power.value, -100)
        self.assertIsNone(battery.power.unit_error)
        self.assertEqual(battery.power.sign_convention, "discharge_positive")
        self.assertEqual(len(snapshot.price_today), 1)
        self.assertEqual(snapshot.price_today[0].duration.total_seconds(), 900)
        self.assertIsNone(snapshot.measurements["electricity_price"].unit_error)
        self.assertEqual(dict(snapshot.price_series_errors), {})

    def test_flags_unit_mismatches_without_converting_readings(self) -> None:
        options = {
            "site_entities": {
                "grid_power": "sensor.grid",
                "electricity_price": "sensor.price",
            },
            "inverters": [
                {
                    "id": "inv-1",
                    "name": "Inverter A",
                    "ac_power_entity_id": "sensor.inverter",
                    "batteries": [
                        {
                            "id": "bat-1",
                            "name": "Battery A",
                            "soc_entity_id": "sensor.soc",
                            "power_entity_id": "sensor.battery_power",
                        }
                    ],
                }
            ],
        }
        store = SiteDataStore("North house", options)

        self.assertIsNone(store.snapshot.measurements["grid_power"].unit_error)
        store.update_sources(
            {
                "sensor.grid": _state("-125.5", unit="V"),
                "sensor.price": _state("2.68", unit="EUR/MWh"),
                "sensor.inverter": _state("0.85", unit="kW"),
                "sensor.soc": _state("72", unit="W"),
                "sensor.battery_power": _state("-100"),
            }
        )

        snapshot = store.snapshot
        grid = snapshot.measurements["grid_power"]
        price = snapshot.measurements["electricity_price"]
        battery = snapshot.inverters[0].batteries[0]
        self.assertEqual(grid.value, -125.5)
        self.assertTrue(grid.available)
        self.assertEqual(grid.unit_error, "Expected W or kW; received 'V'")
        self.assertEqual(price.value, 2.68)
        self.assertEqual(
            price.unit_error, "Expected SEK/kWh; received 'EUR/MWh'"
        )
        self.assertEqual(battery.state_of_charge.value, 72)
        self.assertEqual(
            battery.state_of_charge.unit_error,
            "Expected %; received 'W'",
        )
        self.assertEqual(battery.power.value, -100)
        self.assertEqual(
            battery.power.unit_error, "Missing unit; expected W or kW"
        )

    def test_source_and_attribute_only_updates_refresh_snapshot(self) -> None:
        store = SiteDataStore(
            "North house",
            {"site_entities": {"electricity_price": "sensor.price"}},
        )
        initial = _state(
            "0.31",
            unit="SEK/kWh",
            raw_today=[
                {
                    "start": "2026-11-24T11:00:00+01:00",
                    "end": "2026-11-24T11:15:00+01:00",
                    "value": 0.31,
                }
            ],
        )
        store.update_source("sensor.price", initial)
        self.assertEqual(len(store.snapshot.price_today), 1)

        updated = _state(
            "unknown",
            unit="SEK/kWh",
            raw_today=[
                {
                    "start": "2026-11-24T11:00:00+01:00",
                    "end": "2026-11-24T11:15:00+01:00",
                    "value": 0.31,
                },
                {
                    "start": "2026-11-24T11:15:00+01:00",
                    "end": "2026-11-24T11:30:00+01:00",
                    "value": 0.29,
                },
            ],
        )
        store.update_source("sensor.price", updated)

        snapshot = store.snapshot
        self.assertFalse(snapshot.measurements["electricity_price"].available)
        self.assertEqual(len(snapshot.price_today), 2)

    def test_invalid_price_data_is_reported_without_hiding_source_reading(self) -> None:
        store = SiteDataStore(
            "North house",
            {"site_entities": {"electricity_price": "sensor.price"}},
        )
        store.update_source(
            "sensor.price",
            _state(
                "0.31",
                unit="SEK/kWh",
                raw_today=[{"start": "invalid", "end": "invalid", "value": 0.31}],
            ),
        )

        snapshot = store.snapshot
        self.assertEqual(snapshot.measurements["electricity_price"].value, 0.31)
        self.assertEqual(snapshot.price_today, ())
        self.assertIn("raw_today", snapshot.price_series_errors)

    def test_operating_parameters_remain_unset_when_not_configured(self) -> None:
        """Missing limits and battery parameters do not acquire guessed defaults."""
        store = SiteDataStore(
            "North house",
            {
                "inverters": [
                    {
                        "id": "inv-1",
                        "name": "Inverter A",
                        "ac_power_entity_id": "sensor.inverter",
                        "batteries": [{"id": "bat-1", "name": "Battery A"}],
                    }
                ]
            },
        )

        snapshot = store.snapshot
        battery = snapshot.inverters[0].batteries[0]
        self.assertIsNone(snapshot.limits.grid_import_limit_w)
        self.assertIsNone(snapshot.limits.grid_export_limit_w)
        self.assertIsNone(snapshot.inverters[0].max_ac_power_w)
        self.assertIsNone(battery.parameters.capacity_kwh)
        self.assertIsNone(battery.parameters.reserve_soc_percent)
        self.assertIsNone(battery.parameters.charge_efficiency_percent)


class OperatingParameterValidationTests(unittest.TestCase):
    """Verify optional values and battery parameter constraints."""

    def test_optional_numbers_accept_finite_values_and_unset_fields(self) -> None:
        values = _operating_parameters.parse_optional_numbers(
            {"limit": 12000, "unset": None}, ("limit", "unset", "missing")
        )

        self.assertEqual(values, {"limit": 12000.0, "unset": None, "missing": None})
        assert values is not None
        self.assertTrue(_operating_parameters.nonnegative_values(values))

    def test_optional_numbers_reject_non_numeric_and_non_finite_values(self) -> None:
        for value in (True, "12000", float("inf"), float("nan")):
            with self.subTest(value=value):
                self.assertIsNone(
                    _operating_parameters.parse_optional_numbers(
                        {"limit": value}, ("limit",)
                    )
                )

    def test_battery_parameters_enforce_soc_order_and_physical_bounds(self) -> None:
        valid = {
            "capacity_kwh": 10,
            "min_soc_percent": 10,
            "reserve_soc_percent": 20,
            "max_soc_percent": 90,
            "max_charge_power_w": 4000,
            "max_discharge_power_w": 5000,
            "charge_efficiency_percent": 95,
            "discharge_efficiency_percent": 94,
        }
        self.assertTrue(_operating_parameters.valid_battery_parameters(valid))

        invalid_values = (
            {**valid, "capacity_kwh": 0},
            {**valid, "min_soc_percent": 30},
            {**valid, "reserve_soc_percent": 95},
            {**valid, "max_soc_percent": 15},
            {**valid, "max_charge_power_w": -1},
            {**valid, "charge_efficiency_percent": 0},
            {**valid, "discharge_efficiency_percent": 101},
        )
        for values in invalid_values:
            with self.subTest(values=values):
                self.assertFalse(_operating_parameters.valid_battery_parameters(values))


if __name__ == "__main__":
    unittest.main()
