# Home Assistant EMS

A configurable Energy Management System for Home Assistant, intended for
distribution through the Home Assistant Marketplace.

## Status

This project is at an early development stage. The integration lets users
configure read-only site, inverter, and battery sensor mappings and publishes
mirror sensors. An offline site planner coordinates configured batteries and
generates candidate schedules from explicit forecasts. It does not send control
commands. Live control is not implemented or authorized.

The intended initial compatibility target is Home Assistant Core 2026.11.2.
CI currently runs the full integration test suite against 2026.10.4, the Core
version bundled with `pytest-homeassistant-custom-component` 0.13.375.
Compatibility with 2026.11.2 is not verified yet; update the CI test runtime
when the test plugin supports it. The minimum supported version and release
policy are not yet defined.

## Development

The custom integration is in `custom_components/homeassistant_ems`. Its
configuration flow records a unique site name. In the entry's **Configure**
options, map grid power, PV power, load power, electricity price, named
inverters' AC power, and zero or more named batteries per inverter with optional
SoC and power sensors. Optional operating parameters include aggregate site
import/export limits, per-inverter AC power limits, and per-battery usable
capacity, SoC bounds, charge/discharge power limits, and separate one-way
efficiencies. These values have no defaults and should only be entered from
verified equipment or site documentation. Existing battery parameters can be
edited without replacing their mappings or IDs.
Configure an hourly Home Assistant weather entity and a combined Solcast
forecast sensor in **Configure forecast sources** before using the planner
service.

The offline simulator accepts contiguous, timezone-aware intervals with signed
AC-side power in W: positive means discharge and negative means charge. It uses
elapsed duration and configured one-way efficiencies to calculate SoC, then
reports limit breaches without clamping results.

The offline site planner uses SciPy's MILP solver. It minimizes modeled
Nordpool spot-price cost first, then maximizes PV self-consumption among
cost-equivalent schedules. It coordinates configured batteries, site
import/export limits, and inverter absolute AC limits. The lower-level planner
accepts caller-provided load and per-inverter PV power forecasts aligned to
each price interval. The `homeassistant_ems.plan_schedule` service builds those
forecasts on demand from up to 365 days of Recorder history, the selected
weather entity's hourly forecast, and the combined Solcast sensor. It holds
30-minute Solcast power estimates across shorter price intervals, preserving
estimated energy. The service refuses to plan when the weather-aware load model
does not beat the month/hour baseline on a 14-day holdout. It returns the
simulation-only schedule as a service response; it does not create persistent
forecast entities or write to devices.

Planning requires every battery to have a numeric SoC reading with a verified
`%` unit and documented capacity, SoC bounds, power limits, and efficiencies.
Missing reserve SoC uses configured minimum SoC as the planning floor. The
import/export price is a spot-price proxy, not a full tariff model.

Mapped sensors mirror numeric source values and units without conversion,
include the source entity and last-updated timestamp as attributes, and become
unavailable when their source is missing or non-numeric. Grid power is
documented as export-positive and battery power as discharge-positive; these
conventions are metadata only and values are not sign-adjusted. A stale-data
threshold is not applied: some source entities update only when their value
changes, so an unchanged value or old update timestamp alone does not mean the
reading is stale. The site-data model flags missing or unexpected units (W/kW
for power, % for SoC, SEK/kWh for price) without converting values or making
otherwise numeric readings unavailable. Source semantics and an independent
freshness signal remain to be established.

For a Nordpool price sensor, `raw_today` and `raw_tomorrow` attributes are
mirrored when present. Their interval `start` and `end` values are preserved;
the integration does not infer interval duration from the number of prices.
The owner-provided sample confirms timezone-aware ISO 8601 timestamps, numeric
`value` fields, and 15-minute intervals. `raw_tomorrow` may be absent until
around 13:00-14:00 on the preceding day; absence is treated as an empty series,
not a parse error.
A push coordinator keeps an in-memory site data model of mapped measurements,
inverters, batteries, and parsed price intervals. It updates on source state
changes without polling, preserves source units, timestamps, and sign metadata,
and does not apply age-based staleness rules. Invalid interval attributes are
reported in the model without discarding the source price reading.

The diagnostics download includes numeric readings and price intervals for
troubleshooting. It omits the site, inverter, and battery names and IDs, as well
as source entity IDs.

The tests use `pytest-homeassistant-custom-component` and `scipy==1.18.1`. CI
runs the full suite on Linux with Python 3.14 and Home Assistant 2026.10.4. On
Windows, the test plugin cannot load because Home Assistant imports the
Unix-only `fcntl` module; run the full suite in Linux CI or a Linux container.
