"""Pure validation helpers for optional EMS operating parameters."""

from collections.abc import Mapping, Sequence
from math import isfinite
from typing import Any

from .const import (
    CONF_BATTERY_CAPACITY_KWH,
    CONF_BATTERY_CHARGE_EFFICIENCY_PERCENT,
    CONF_BATTERY_DISCHARGE_EFFICIENCY_PERCENT,
    CONF_BATTERY_MAX_SOC_PERCENT,
    CONF_BATTERY_MIN_SOC_PERCENT,
    CONF_BATTERY_RESERVE_SOC_PERCENT,
)


def parse_optional_numbers(
    user_input: Mapping[str, Any], keys: Sequence[str]
) -> dict[str, float | None] | None:
    """Parse optional finite numbers, rejecting booleans and non-numeric values."""
    values: dict[str, float | None] = {}
    for key in keys:
        value = user_input.get(key)
        if value is None:
            values[key] = None
        elif (
            isinstance(value, bool)
            or not isinstance(value, (int, float))
            or not isfinite(value)
        ):
            return None
        else:
            values[key] = float(value)
    return values


def nonnegative_values(values: Mapping[str, float | None]) -> bool:
    """Return whether every configured value is nonnegative."""
    return all(value is None or value >= 0 for value in values.values())


def valid_battery_parameters(values: Mapping[str, float | None]) -> bool:
    """Validate battery bounds and reserve-floor semantics."""
    capacity = values.get(CONF_BATTERY_CAPACITY_KWH)
    if capacity is not None and capacity <= 0:
        return False

    min_soc = values.get(CONF_BATTERY_MIN_SOC_PERCENT)
    reserve_soc = values.get(CONF_BATTERY_RESERVE_SOC_PERCENT)
    max_soc = values.get(CONF_BATTERY_MAX_SOC_PERCENT)
    for value in (min_soc, reserve_soc, max_soc):
        if value is not None and not 0 <= value <= 100:
            return False
    if min_soc is not None and reserve_soc is not None and min_soc > reserve_soc:
        return False
    if reserve_soc is not None and max_soc is not None and reserve_soc > max_soc:
        return False
    if min_soc is not None and max_soc is not None and min_soc > max_soc:
        return False

    for key in (
        CONF_BATTERY_CHARGE_EFFICIENCY_PERCENT,
        CONF_BATTERY_DISCHARGE_EFFICIENCY_PERCENT,
    ):
        value = values.get(key)
        if value is not None and not 0 < value <= 100:
            return False
    return nonnegative_values(values)
