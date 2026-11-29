"""Config flow for Home Assistant EMS."""

from copy import deepcopy
from typing import Any
from uuid import uuid4

import probatio
from homeassistant.config_entries import (
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlowWithReload,
)
from homeassistant.core import callback
from homeassistant.helpers import selector

from .const import (
    BATTERY_POWER_DISCHARGE_POSITIVE,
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
    CONF_BATTERY_POWER_SIGN,
    CONF_BATTERY_RESERVE_SOC_PERCENT,
    CONF_BATTERY_SOC_ENTITY,
    CONF_FORECAST_SETTINGS,
    CONF_GRID_EXPORT_LIMIT_W,
    CONF_GRID_IMPORT_LIMIT_W,
    CONF_GRID_POWER_SIGN,
    CONF_INVERTER_ID,
    CONF_INVERTER_MAX_AC_POWER_W,
    CONF_INVERTER_NAME,
    CONF_INVERTER_POWER_ENTITY,
    CONF_INVERTERS,
    CONF_SITE_ENTITIES,
    CONF_SITE_LIMITS,
    CONF_SITE_NAME,
    CONF_SOLCAST_ENTITY,
    CONF_WEATHER_ENTITY,
    DOMAIN,
    GRID_POWER_EXPORT_POSITIVE,
    SITE_MEASUREMENTS,
)
from .operating_parameters import (
    nonnegative_values,
    parse_optional_numbers,
    valid_battery_parameters,
)


def _number_field(
    *,
    unit: str,
    step: float,
    minimum: float | None = None,
    maximum: float | None = None,
) -> selector.NumberSelector:
    """Create an optional, explicitly unit-labeled numeric field."""
    config: selector.NumberSelectorConfig = {
        "mode": selector.NumberSelectorMode.BOX,
        "step": step,
        "unit_of_measurement": unit,
    }
    if minimum is not None:
        config["min"] = minimum
    if maximum is not None:
        config["max"] = maximum
    return selector.NumberSelector(config)


_SITE_LIMIT_FIELDS = {
    CONF_GRID_IMPORT_LIMIT_W: _number_field(unit="W", step=100, minimum=0),
    CONF_GRID_EXPORT_LIMIT_W: _number_field(unit="W", step=100, minimum=0),
}
_INVERTER_LIMIT_FIELD = {
    CONF_INVERTER_MAX_AC_POWER_W: _number_field(unit="W", step=100, minimum=0)
}
_BATTERY_PARAMETER_FIELDS = {
    CONF_BATTERY_CAPACITY_KWH: _number_field(unit="kWh", step=0.1, minimum=0.001),
    CONF_BATTERY_MIN_SOC_PERCENT: _number_field(
        unit="%", step=0.1, minimum=0, maximum=100
    ),
    CONF_BATTERY_RESERVE_SOC_PERCENT: _number_field(
        unit="%", step=0.1, minimum=0, maximum=100
    ),
    CONF_BATTERY_MAX_SOC_PERCENT: _number_field(
        unit="%", step=0.1, minimum=0, maximum=100
    ),
    CONF_BATTERY_MAX_CHARGE_POWER_W: _number_field(unit="W", step=100, minimum=0),
    CONF_BATTERY_MAX_DISCHARGE_POWER_W: _number_field(unit="W", step=100, minimum=0),
    CONF_BATTERY_CHARGE_EFFICIENCY_PERCENT: _number_field(
        unit="%", step=0.1, minimum=0.1, maximum=100
    ),
    CONF_BATTERY_DISCHARGE_EFFICIENCY_PERCENT: _number_field(
        unit="%", step=0.1, minimum=0.1, maximum=100
    ),
}
_BATTERY_PARAMETER_KEYS = tuple(_BATTERY_PARAMETER_FIELDS)


def _apply_optional_values(
    target: dict[str, Any], values: dict[str, float | None]
) -> None:
    """Set configured values and remove fields the user left blank."""
    for key, value in values.items():
        if value is None:
            target.pop(key, None)
        else:
            target[key] = value


class HomeAssistantEMSConfigFlow(ConfigFlow, domain=DOMAIN):
    """Handle a config flow for Home Assistant EMS."""

    VERSION = 1

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Create a site config entry."""
        errors: dict[str, str] = {}

        if user_input is not None:
            site_name = user_input[CONF_SITE_NAME].strip()

            if not site_name:
                errors["base"] = "invalid_site_name"
            elif any(
                entry.data.get(CONF_SITE_NAME, "").casefold() == site_name.casefold()
                for entry in self.hass.config_entries.async_entries(DOMAIN)
            ):
                errors["base"] = "already_configured"
            else:
                return self.async_create_entry(
                    title=site_name,
                    data={CONF_SITE_NAME: site_name},
                )

        return self.async_show_form(
            step_id="user",
            data_schema=probatio.Schema(
                {
                    probatio.Required(CONF_SITE_NAME): selector.TextSelector(),
                }
            ),
            errors=errors,
        )

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlowWithReload:
        """Return the site mapping options flow."""
        return HomeAssistantEMSOptionsFlow()


class HomeAssistantEMSOptionsFlow(OptionsFlowWithReload):
    """Manage a site's read-only entity mappings."""

    def __init__(self) -> None:
        """Initialize the options flow state."""
        self._site_entities: dict[str, str] = {}
        self._site_limits: dict[str, Any] = {}
        self._forecast_settings: dict[str, str] = {}
        self._inverters: list[dict[str, Any]] = []
        self._grid_power_sign = GRID_POWER_EXPORT_POSITIVE
        self._battery_power_sign = BATTERY_POWER_DISCHARGE_POSITIVE
        self._pending_inverter: dict[str, Any] | None = None
        self._active_inverter: dict[str, Any] | None = None
        self._active_battery: dict[str, Any] | None = None
        self._initialized = False

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Show the mapping menu."""
        if not self._initialized:
            self._site_entities = dict(
                self.config_entry.options.get(CONF_SITE_ENTITIES, {})
            )
            self._site_limits = deepcopy(
                self.config_entry.options.get(CONF_SITE_LIMITS, {}) or {}
            )
            self._forecast_settings = dict(
                self.config_entry.options.get(CONF_FORECAST_SETTINGS, {}) or {}
            )
            self._inverters = deepcopy(
                self.config_entry.options.get(CONF_INVERTERS, [])
            )
            self._grid_power_sign = self.config_entry.options.get(
                CONF_GRID_POWER_SIGN, GRID_POWER_EXPORT_POSITIVE
            )
            self._battery_power_sign = self.config_entry.options.get(
                CONF_BATTERY_POWER_SIGN, BATTERY_POWER_DISCHARGE_POSITIVE
            )
            self._initialized = True
        menu_options = [
            "site_mapping",
            "site_limits",
            "forecast_settings",
            "add_inverter",
        ]
        if self._inverters:
            menu_options.extend(["manage_inverter", "remove_inverter"])
        menu_options.append("finish")
        return self.async_show_menu(step_id="init", menu_options=menu_options)

    async def async_step_site_limits(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Configure optional aggregate site import and export limits."""
        errors: dict[str, str] = {}
        if user_input is not None:
            values = parse_optional_numbers(user_input, tuple(_SITE_LIMIT_FIELDS))
            if values is None or not nonnegative_values(values):
                errors["base"] = "invalid_limit"
            else:
                self._site_limits = {
                    key: value for key, value in values.items() if value is not None
                }
                return await self.async_step_init()

        schema = {
            probatio.Optional(key): field for key, field in _SITE_LIMIT_FIELDS.items()
        }
        return self.async_show_form(
            step_id="site_limits",
            data_schema=self.add_suggested_values_to_schema(
                probatio.Schema(schema), self._site_limits
            ),
            errors=errors,
        )

    async def async_step_site_mapping(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Configure the site's read-only measurement entities."""
        if user_input is not None:
            self._site_entities = {
                key: entity_id for key, entity_id in user_input.items() if entity_id
            }
            return await self.async_step_init()

        schema: dict[Any, Any] = {}
        for key in SITE_MEASUREMENTS:
            schema[probatio.Optional(key)] = selector.EntitySelector(
                selector.EntitySelectorConfig(domain="sensor")
            )
        return self.async_show_form(
            step_id="site_mapping",
            data_schema=self.add_suggested_values_to_schema(
                probatio.Schema(schema), self._site_entities
            ),
        )

    async def async_step_forecast_settings(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Select the historical-weather and combined Solcast entities."""
        if user_input is not None:
            self._forecast_settings = {
                key: entity_id for key, entity_id in user_input.items() if entity_id
            }
            return await self.async_step_init()

        schema = {
            probatio.Optional(CONF_WEATHER_ENTITY): selector.EntitySelector(
                selector.EntitySelectorConfig(domain="weather")
            ),
            probatio.Optional(CONF_SOLCAST_ENTITY): selector.EntitySelector(
                selector.EntitySelectorConfig(domain="sensor")
            ),
        }
        return self.async_show_form(
            step_id="forecast_settings",
            data_schema=self.add_suggested_values_to_schema(
                probatio.Schema(schema), self._forecast_settings
            ),
        )

    async def async_step_add_inverter(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Add a named inverter and its AC power measurement."""
        errors: dict[str, str] = {}
        if user_input is not None:
            name = user_input[CONF_INVERTER_NAME].strip()
            values = parse_optional_numbers(user_input, (CONF_INVERTER_MAX_AC_POWER_W,))
            if not name:
                errors["base"] = "invalid_name"
            elif any(
                inverter[CONF_INVERTER_NAME].casefold() == name.casefold()
                for inverter in self._inverters
            ):
                errors["base"] = "duplicate_inverter"
            elif values is None or not nonnegative_values(values):
                errors["base"] = "invalid_limit"
            else:
                self._pending_inverter = {
                    CONF_INVERTER_ID: uuid4().hex,
                    CONF_INVERTER_NAME: name,
                    CONF_INVERTER_POWER_ENTITY: user_input[CONF_INVERTER_POWER_ENTITY],
                    CONF_BATTERIES: [],
                }
                _apply_optional_values(self._pending_inverter, values)
                self._active_inverter = self._pending_inverter
                return await self.async_step_battery_menu()

        schema: dict[Any, Any] = {
            probatio.Required(CONF_INVERTER_NAME): selector.TextSelector(),
            probatio.Required(CONF_INVERTER_POWER_ENTITY): selector.EntitySelector(
                selector.EntitySelectorConfig(domain="sensor")
            ),
        }
        schema.update(
            {
                probatio.Optional(key): field
                for key, field in _INVERTER_LIMIT_FIELD.items()
            }
        )
        return self.async_show_form(
            step_id="add_inverter",
            data_schema=probatio.Schema(schema),
            errors=errors,
        )

    async def async_step_manage_inverter(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Select an existing inverter to manage its settings and batteries."""
        if user_input is not None:
            inverter_id = user_input[CONF_INVERTER_ID]
            self._active_inverter = next(
                inverter
                for inverter in self._inverters
                if inverter[CONF_INVERTER_ID] == inverter_id
            )
            return await self.async_step_battery_menu()

        return self.async_show_form(
            step_id="manage_inverter",
            data_schema=probatio.Schema(
                {
                    probatio.Required(CONF_INVERTER_ID): selector.SelectSelector(
                        selector.SelectSelectorConfig(
                            options=[
                                {
                                    "value": inverter[CONF_INVERTER_ID],
                                    "label": inverter[CONF_INVERTER_NAME],
                                }
                                for inverter in self._inverters
                            ]
                        )
                    )
                }
            ),
        )

    async def async_step_battery_menu(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Choose how to manage batteries for the selected inverter."""
        assert self._active_inverter is not None
        menu_options = ["add_battery"]
        if self._active_inverter[CONF_BATTERIES]:
            menu_options.extend(["edit_battery", "remove_battery"])
        menu_options.append("configure_inverter_limit")
        menu_options.append("finish_inverter")
        return self.async_show_menu(
            step_id="battery_menu",
            menu_options=menu_options,
        )

    async def async_step_add_battery(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Add a named battery and its available read-only measurements."""
        assert self._active_inverter is not None
        errors: dict[str, str] = {}
        if user_input is not None:
            name = user_input[CONF_BATTERY_NAME].strip()
            if not name:
                errors["base"] = "invalid_name"
            elif any(
                battery[CONF_BATTERY_NAME].casefold() == name.casefold()
                for battery in self._active_inverter[CONF_BATTERIES]
            ):
                errors["base"] = "duplicate_battery"
            elif not (
                user_input.get(CONF_BATTERY_SOC_ENTITY)
                or user_input.get(CONF_BATTERY_POWER_ENTITY)
            ):
                errors["base"] = "battery_measurement_required"
            else:
                values = parse_optional_numbers(user_input, _BATTERY_PARAMETER_KEYS)
                if values is None or not valid_battery_parameters(values):
                    errors["base"] = "invalid_battery_parameters"
                    return self.async_show_form(
                        step_id="add_battery",
                        data_schema=self._battery_schema(),
                        errors=errors,
                    )
                battery = {
                    CONF_BATTERY_ID: uuid4().hex,
                    CONF_BATTERY_NAME: name,
                }
                if soc_entity_id := user_input.get(CONF_BATTERY_SOC_ENTITY):
                    battery[CONF_BATTERY_SOC_ENTITY] = soc_entity_id
                if power_entity_id := user_input.get(CONF_BATTERY_POWER_ENTITY):
                    battery[CONF_BATTERY_POWER_ENTITY] = power_entity_id
                _apply_optional_values(battery, values)
                self._active_inverter[CONF_BATTERIES].append(battery)
                return await self.async_step_battery_menu()

        return self.async_show_form(
            step_id="add_battery",
            data_schema=self._battery_schema(),
            errors=errors,
        )

    @staticmethod
    def _battery_schema() -> probatio.Schema:
        """Return the optional measurement and operating-parameter fields."""
        schema: dict[Any, Any] = {
            probatio.Required(CONF_BATTERY_NAME): selector.TextSelector()
        }
        for key in (CONF_BATTERY_SOC_ENTITY, CONF_BATTERY_POWER_ENTITY):
            schema[probatio.Optional(key)] = selector.EntitySelector(
                selector.EntitySelectorConfig(domain="sensor")
            )
        schema.update(
            {
                probatio.Optional(key): field
                for key, field in _BATTERY_PARAMETER_FIELDS.items()
            }
        )
        return probatio.Schema(schema)

    async def async_step_edit_battery(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Select a battery whose operating parameters should be edited."""
        assert self._active_inverter is not None
        batteries = self._active_inverter[CONF_BATTERIES]
        if user_input is not None:
            battery_id = user_input[CONF_BATTERY_ID]
            self._active_battery = next(
                battery
                for battery in batteries
                if battery[CONF_BATTERY_ID] == battery_id
            )
            return await self.async_step_battery_parameters()

        return self.async_show_form(
            step_id="edit_battery",
            data_schema=probatio.Schema(
                {
                    probatio.Required(CONF_BATTERY_ID): selector.SelectSelector(
                        selector.SelectSelectorConfig(
                            options=[
                                {
                                    "value": battery[CONF_BATTERY_ID],
                                    "label": battery[CONF_BATTERY_NAME],
                                }
                                for battery in batteries
                            ]
                        )
                    )
                }
            ),
        )

    async def async_step_battery_parameters(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Edit optional operating parameters for the selected battery."""
        assert self._active_battery is not None
        errors: dict[str, str] = {}
        if user_input is not None:
            values = parse_optional_numbers(user_input, _BATTERY_PARAMETER_KEYS)
            if values is None or not valid_battery_parameters(values):
                errors["base"] = "invalid_battery_parameters"
            else:
                _apply_optional_values(self._active_battery, values)
                self._active_battery = None
                return await self.async_step_battery_menu()

        return self.async_show_form(
            step_id="battery_parameters",
            data_schema=self.add_suggested_values_to_schema(
                probatio.Schema(
                    {
                        probatio.Optional(key): field
                        for key, field in _BATTERY_PARAMETER_FIELDS.items()
                    }
                ),
                self._active_battery,
            ),
            errors=errors,
        )

    async def async_step_configure_inverter_limit(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Edit the selected inverter's optional AC power limit."""
        assert self._active_inverter is not None
        errors: dict[str, str] = {}
        if user_input is not None:
            values = parse_optional_numbers(user_input, (CONF_INVERTER_MAX_AC_POWER_W,))
            if values is None or not nonnegative_values(values):
                errors["base"] = "invalid_limit"
            else:
                _apply_optional_values(self._active_inverter, values)
                return await self.async_step_battery_menu()

        return self.async_show_form(
            step_id="configure_inverter_limit",
            data_schema=self.add_suggested_values_to_schema(
                probatio.Schema(
                    {
                        probatio.Optional(key): field
                        for key, field in _INVERTER_LIMIT_FIELD.items()
                    }
                ),
                self._active_inverter,
            ),
            errors=errors,
        )

    async def async_step_finish_inverter(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Finish managing batteries and return to the mapping menu."""
        if self._pending_inverter is not None:
            self._inverters.append(self._pending_inverter)
        self._pending_inverter = None
        self._active_battery = None
        self._active_inverter = None
        return await self.async_step_init()

    async def async_step_remove_battery(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Remove a battery mapping from the selected inverter."""
        assert self._active_inverter is not None
        batteries = self._active_inverter[CONF_BATTERIES]
        if user_input is not None:
            battery_id = user_input[CONF_BATTERY_ID]
            self._active_inverter[CONF_BATTERIES] = [
                battery
                for battery in batteries
                if battery[CONF_BATTERY_ID] != battery_id
            ]
            return await self.async_step_battery_menu()

        return self.async_show_form(
            step_id="remove_battery",
            data_schema=probatio.Schema(
                {
                    probatio.Required(CONF_BATTERY_ID): selector.SelectSelector(
                        selector.SelectSelectorConfig(
                            options=[
                                {
                                    "value": battery[CONF_BATTERY_ID],
                                    "label": battery[CONF_BATTERY_NAME],
                                }
                                for battery in batteries
                            ]
                        )
                    )
                }
            ),
        )

    async def async_step_remove_inverter(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Remove an inverter and its associated battery mappings."""
        if user_input is not None:
            inverter_id = user_input[CONF_INVERTER_ID]
            self._inverters = [
                inverter
                for inverter in self._inverters
                if inverter[CONF_INVERTER_ID] != inverter_id
            ]
            return await self.async_step_init()

        return self.async_show_form(
            step_id="remove_inverter",
            data_schema=probatio.Schema(
                {
                    probatio.Required(CONF_INVERTER_ID): selector.SelectSelector(
                        selector.SelectSelectorConfig(
                            options=[
                                {
                                    "value": inverter[CONF_INVERTER_ID],
                                    "label": inverter[CONF_INVERTER_NAME],
                                }
                                for inverter in self._inverters
                            ]
                        )
                    )
                }
            ),
        )

    async def async_step_finish(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Save the mappings and confirmed power sign conventions."""
        options = {
            CONF_SITE_ENTITIES: self._site_entities,
            CONF_SITE_LIMITS: self._site_limits,
            CONF_FORECAST_SETTINGS: self._forecast_settings,
            CONF_INVERTERS: self._inverters,
            CONF_GRID_POWER_SIGN: self._grid_power_sign,
            CONF_BATTERY_POWER_SIGN: self._battery_power_sign,
        }
        return self.async_create_entry(data=options)
