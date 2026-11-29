"""Tests for the Home Assistant EMS config flow."""

from homeassistant import config_entries
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.homeassistant_ems.const import (
    CONF_BATTERIES,
    CONF_BATTERY_CAPACITY_KWH,
    CONF_BATTERY_CHARGE_EFFICIENCY_PERCENT,
    CONF_BATTERY_DISCHARGE_EFFICIENCY_PERCENT,
    CONF_BATTERY_ID,
    CONF_BATTERY_MAX_CHARGE_POWER_W,
    CONF_BATTERY_MAX_DISCHARGE_POWER_W,
    CONF_BATTERY_MAX_SOC_PERCENT,
    CONF_BATTERY_MIN_SOC_PERCENT,
    CONF_BATTERY_NAME,
    CONF_BATTERY_POWER_ENTITY,
    CONF_BATTERY_RESERVE_SOC_PERCENT,
    CONF_BATTERY_SOC_ENTITY,
    CONF_FORECAST_SETTINGS,
    CONF_GRID_EXPORT_LIMIT_W,
    CONF_GRID_IMPORT_LIMIT_W,
    CONF_INVERTER_ID,
    CONF_INVERTER_MAX_AC_POWER_W,
    CONF_INVERTER_NAME,
    CONF_INVERTER_POWER_ENTITY,
    CONF_INVERTERS,
    CONF_SITE_LIMITS,
    CONF_SITE_NAME,
    CONF_SOLCAST_ENTITY,
    CONF_WEATHER_ENTITY,
    DOMAIN,
)


async def test_user_flow_creates_site_entry(hass: HomeAssistant) -> None:
    """A valid site name creates a config entry."""
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )

    assert result["type"] is FlowResultType.FORM
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], user_input={CONF_SITE_NAME: "North house"}
    )

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == "North house"
    assert result["data"] == {CONF_SITE_NAME: "North house"}


async def test_user_flow_rejects_duplicate_site_name(hass: HomeAssistant) -> None:
    """Site names are unique within this integration."""
    MockConfigEntry(
        domain=DOMAIN,
        title="North house",
        data={CONF_SITE_NAME: "North house"},
    ).add_to_hass(hass)

    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], user_input={CONF_SITE_NAME: "NORTH HOUSE"}
    )

    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "already_configured"}


async def test_user_flow_rejects_blank_site_name(hass: HomeAssistant) -> None:
    """A blank site name does not create an entry."""
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], user_input={CONF_SITE_NAME: "  "}
    )

    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "invalid_site_name"}


async def test_options_flow_maps_forecast_entities(hass: HomeAssistant) -> None:
    """Forecast sources are optional settings saved independently of sensor mappings."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="North house",
        data={CONF_SITE_NAME: "North house"},
    )
    entry.add_to_hass(hass)
    flow = await hass.config_entries.options.async_init(entry.entry_id)
    flow_id = flow["flow_id"]

    flow = await hass.config_entries.options.async_configure(
        flow_id, user_input={"next_step_id": "forecast_settings"}
    )
    flow = await hass.config_entries.options.async_configure(
        flow_id,
        user_input={
            CONF_WEATHER_ENTITY: "weather.home",
            CONF_SOLCAST_ENTITY: "sensor.solcast",
        },
    )
    flow = await hass.config_entries.options.async_configure(
        flow_id, user_input={"next_step_id": "finish"}
    )

    assert flow["type"] is FlowResultType.CREATE_ENTRY
    assert flow["data"][CONF_FORECAST_SETTINGS] == {
        CONF_WEATHER_ENTITY: "weather.home",
        CONF_SOLCAST_ENTITY: "sensor.solcast",
    }


async def test_options_flow_maps_site_and_multiple_batteries(
    hass: HomeAssistant,
) -> None:
    """Mappings retain the confirmed signs and battery-to-inverter grouping."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="North house",
        data={CONF_SITE_NAME: "North house"},
    )
    entry.add_to_hass(hass)
    flow = await hass.config_entries.options.async_init(entry.entry_id)
    flow_id = flow["flow_id"]

    flow = await hass.config_entries.options.async_configure(
        flow_id, user_input={"next_step_id": "site_limits"}
    )
    flow = await hass.config_entries.options.async_configure(
        flow_id,
        user_input={
            CONF_GRID_IMPORT_LIMIT_W: 12000,
            CONF_GRID_EXPORT_LIMIT_W: 8000,
        },
    )
    flow = await hass.config_entries.options.async_configure(
        flow_id, user_input={"next_step_id": "site_mapping"}
    )
    flow = await hass.config_entries.options.async_configure(
        flow_id,
        user_input={
            "grid_power": "sensor.grid_power",
            "pv_power": "sensor.pv_power",
            "load_power": "sensor.load_power",
            "electricity_price": "sensor.electricity_price",
        },
    )
    flow = await hass.config_entries.options.async_configure(
        flow_id, user_input={"next_step_id": "add_inverter"}
    )
    flow = await hass.config_entries.options.async_configure(
        flow_id,
        user_input={
            "name": "Inverter A",
            "ac_power_entity_id": "sensor.inverter_a_power",
            CONF_INVERTER_MAX_AC_POWER_W: 10000,
        },
    )

    flow = await hass.config_entries.options.async_configure(
        flow_id, user_input={"next_step_id": "add_battery"}
    )
    flow = await hass.config_entries.options.async_configure(
        flow_id, user_input={"name": "Battery A"}
    )
    assert flow["type"] is FlowResultType.FORM
    assert flow["errors"] == {"base": "battery_measurement_required"}
    flow = await hass.config_entries.options.async_configure(
        flow_id,
        user_input={
            "name": "Battery A",
            "soc_entity_id": "sensor.battery_a_soc",
            "power_entity_id": "sensor.battery_a_power",
            CONF_BATTERY_CAPACITY_KWH: 10.2,
            CONF_BATTERY_MIN_SOC_PERCENT: 10,
            CONF_BATTERY_RESERVE_SOC_PERCENT: 20,
            CONF_BATTERY_MAX_SOC_PERCENT: 90,
            CONF_BATTERY_MAX_CHARGE_POWER_W: 4000,
            CONF_BATTERY_MAX_DISCHARGE_POWER_W: 5000,
            CONF_BATTERY_CHARGE_EFFICIENCY_PERCENT: 96,
            CONF_BATTERY_DISCHARGE_EFFICIENCY_PERCENT: 95,
        },
    )
    flow = await hass.config_entries.options.async_configure(
        flow_id, user_input={"next_step_id": "add_battery"}
    )
    flow = await hass.config_entries.options.async_configure(
        flow_id,
        user_input={
            "name": "Battery B",
            "soc_entity_id": "sensor.battery_b_soc",
            "power_entity_id": "sensor.battery_b_power",
        },
    )
    flow = await hass.config_entries.options.async_configure(
        flow_id, user_input={"next_step_id": "finish_inverter"}
    )
    flow = await hass.config_entries.options.async_configure(
        flow_id, user_input={"next_step_id": "finish"}
    )

    assert flow["type"] is FlowResultType.CREATE_ENTRY
    assert flow["data"]["site_entities"] == {
        "grid_power": "sensor.grid_power",
        "pv_power": "sensor.pv_power",
        "load_power": "sensor.load_power",
        "electricity_price": "sensor.electricity_price",
    }
    assert flow["data"]["grid_power_sign"] == "export_positive"
    assert flow["data"]["battery_power_sign"] == "discharge_positive"
    assert flow["data"][CONF_SITE_LIMITS] == {
        CONF_GRID_IMPORT_LIMIT_W: 12000.0,
        CONF_GRID_EXPORT_LIMIT_W: 8000.0,
    }
    inverter = flow["data"]["inverters"][0]
    assert inverter["name"] == "Inverter A"
    assert inverter["ac_power_entity_id"] == "sensor.inverter_a_power"
    assert inverter[CONF_INVERTER_MAX_AC_POWER_W] == 10000.0
    assert [battery["name"] for battery in inverter["batteries"]] == [
        "Battery A",
        "Battery B",
    ]
    assert inverter["batteries"][0][CONF_BATTERY_CAPACITY_KWH] == 10.2
    assert CONF_BATTERY_CAPACITY_KWH not in inverter["batteries"][1]
    await hass.async_block_till_done()
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_options_flow_edits_battery_parameters_without_changing_mapping(
    hass: HomeAssistant,
) -> None:
    """Battery bounds are editable without replacing its identity or sensors."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="North house",
        data={CONF_SITE_NAME: "North house"},
        options={
            CONF_INVERTERS: [
                {
                    CONF_INVERTER_ID: "inverter-a",
                    CONF_INVERTER_NAME: "Inverter A",
                    CONF_INVERTER_POWER_ENTITY: "sensor.inverter_a_power",
                    CONF_INVERTER_MAX_AC_POWER_W: 10000,
                    CONF_BATTERIES: [
                        {
                            CONF_BATTERY_ID: "battery-a",
                            CONF_BATTERY_NAME: "Battery A",
                            CONF_BATTERY_SOC_ENTITY: "sensor.battery_a_soc",
                            CONF_BATTERY_POWER_ENTITY: "sensor.battery_a_power",
                        }
                    ],
                }
            ]
        },
    )
    entry.add_to_hass(hass)
    flow = await hass.config_entries.options.async_init(entry.entry_id)
    flow_id = flow["flow_id"]

    flow = await hass.config_entries.options.async_configure(
        flow_id, user_input={"next_step_id": "manage_inverter"}
    )
    flow = await hass.config_entries.options.async_configure(
        flow_id, user_input={CONF_INVERTER_ID: "inverter-a"}
    )
    flow = await hass.config_entries.options.async_configure(
        flow_id, user_input={"next_step_id": "configure_inverter_limit"}
    )
    flow = await hass.config_entries.options.async_configure(
        flow_id, user_input={CONF_INVERTER_MAX_AC_POWER_W: 9000}
    )
    flow = await hass.config_entries.options.async_configure(
        flow_id, user_input={"next_step_id": "edit_battery"}
    )
    flow = await hass.config_entries.options.async_configure(
        flow_id, user_input={CONF_BATTERY_ID: "battery-a"}
    )

    invalid = {
        CONF_BATTERY_CAPACITY_KWH: 10,
        CONF_BATTERY_MIN_SOC_PERCENT: 30,
        CONF_BATTERY_RESERVE_SOC_PERCENT: 20,
        CONF_BATTERY_MAX_SOC_PERCENT: 90,
        CONF_BATTERY_MAX_CHARGE_POWER_W: 4000,
        CONF_BATTERY_MAX_DISCHARGE_POWER_W: 5000,
        CONF_BATTERY_CHARGE_EFFICIENCY_PERCENT: 95,
        CONF_BATTERY_DISCHARGE_EFFICIENCY_PERCENT: 94,
    }
    flow = await hass.config_entries.options.async_configure(
        flow_id, user_input=invalid
    )
    assert flow["type"] is FlowResultType.FORM
    assert flow["step_id"] == "battery_parameters"
    assert flow["errors"] == {"base": "invalid_battery_parameters"}

    valid = dict(invalid)
    valid[CONF_BATTERY_MIN_SOC_PERCENT] = 10
    valid[CONF_BATTERY_RESERVE_SOC_PERCENT] = 20
    flow = await hass.config_entries.options.async_configure(flow_id, user_input=valid)
    flow = await hass.config_entries.options.async_configure(
        flow_id, user_input={"next_step_id": "finish_inverter"}
    )
    flow = await hass.config_entries.options.async_configure(
        flow_id, user_input={"next_step_id": "finish"}
    )

    assert flow["type"] is FlowResultType.CREATE_ENTRY
    inverter = flow["data"][CONF_INVERTERS][0]
    battery = inverter[CONF_BATTERIES][0]
    assert inverter[CONF_INVERTER_ID] == "inverter-a"
    assert inverter[CONF_INVERTER_MAX_AC_POWER_W] == 9000.0
    assert inverter[CONF_INVERTER_POWER_ENTITY] == "sensor.inverter_a_power"
    assert battery[CONF_BATTERY_ID] == "battery-a"
    assert battery[CONF_BATTERY_SOC_ENTITY] == "sensor.battery_a_soc"
    assert battery[CONF_BATTERY_POWER_ENTITY] == "sensor.battery_a_power"
    assert battery[CONF_BATTERY_MIN_SOC_PERCENT] == 10
    assert battery[CONF_BATTERY_RESERVE_SOC_PERCENT] == 20
    await hass.async_block_till_done()
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_options_flow_removes_battery_from_existing_inverter(
    hass: HomeAssistant,
) -> None:
    """A battery can be removed without replacing its inverter."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="North house",
        data={CONF_SITE_NAME: "North house"},
        options={
            CONF_INVERTERS: [
                {
                    CONF_INVERTER_ID: "inverter-a",
                    CONF_INVERTER_NAME: "Inverter A",
                    CONF_INVERTER_POWER_ENTITY: "sensor.inverter_a_power",
                    CONF_BATTERIES: [
                        {
                            CONF_BATTERY_ID: "battery-a",
                            CONF_BATTERY_NAME: "Battery A",
                            CONF_BATTERY_POWER_ENTITY: "sensor.battery_a_power",
                        }
                    ],
                }
            ]
        },
    )
    entry.add_to_hass(hass)
    flow = await hass.config_entries.options.async_init(entry.entry_id)
    flow_id = flow["flow_id"]

    flow = await hass.config_entries.options.async_configure(
        flow_id, user_input={"next_step_id": "manage_inverter"}
    )
    flow = await hass.config_entries.options.async_configure(
        flow_id, user_input={CONF_INVERTER_ID: "inverter-a"}
    )
    flow = await hass.config_entries.options.async_configure(
        flow_id, user_input={"next_step_id": "remove_battery"}
    )
    flow = await hass.config_entries.options.async_configure(
        flow_id, user_input={CONF_BATTERY_ID: "battery-a"}
    )
    assert entry.options[CONF_INVERTERS][0][CONF_BATTERIES][0][CONF_BATTERY_ID] == (
        "battery-a"
    )
    flow = await hass.config_entries.options.async_configure(
        flow_id, user_input={"next_step_id": "finish_inverter"}
    )
    flow = await hass.config_entries.options.async_configure(
        flow_id, user_input={"next_step_id": "finish"}
    )

    assert flow["type"] is FlowResultType.CREATE_ENTRY
    inverter = flow["data"][CONF_INVERTERS][0]
    assert inverter[CONF_INVERTER_ID] == "inverter-a"
    assert inverter[CONF_BATTERIES] == []
    await hass.async_block_till_done()
    assert await hass.config_entries.async_unload(entry.entry_id)
