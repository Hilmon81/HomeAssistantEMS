# Architecture

## Status

Implementation has started. The integration creates a named site entry and supports configurable,
read-only entity mappings for site measurements, inverters, and associated
batteries. It mirrors numeric values and source units as Home Assistant sensors.
A pure per-battery simulator evaluates explicit schedules. A separate offline
MILP planner coordinates all configured batteries using caller-supplied
forecasts. The on-demand `plan_schedule` service reads Recorder history,
hourly weather forecasts, and combined Solcast data, then returns a candidate
schedule. No component writes to devices.

## Proposed boundaries

```text
Configured Home Assistant input entities
        |
        v
Read-only sensor mirrors and a push coordinator with an in-memory site model
        |
        v
Explicit sign-convention metadata (no normalization or conversion yet)
        |
        v
Site model: grid, load, PV, multiple inverters, and associated batteries
        |
        +---- Nordpool price series (forecast input UNKNOWN)
        |
        v
EMS planning and control policy (runs inside the Home Assistant integration)
        |
        v
Safety validation: freshness, units, configured limits, and armed state
        |
        v
Configured settable Home Assistant entities (domains and command semantics UNKNOWN)
        |
        v
Applied state and independent feedback
        |
        v
Home Assistant diagnostics and alerts
```

Home Assistant remains the I/O layer. Do not create parallel device or Modbus connections when an existing Home Assistant integration owns the device connection.

Control is in the first-milestone scope, but live physical output remains disabled until its target, semantics, constraints, feedback, failure behavior, and rollback are verified. Test planning and command handling with simulation and fakes first. Require explicit human approval before a bounded live test. The controller must not bypass safety validation or the serialized control path.

## Confirmed decisions

- The Home Assistant domain is `homeassistant_ems`.
- The initial mapping scope is site measurements plus named inverters and their associated batteries.
- Site measurements include grid power, PV power, load power, and electricity price.
- Each inverter has an AC power sensor and can be associated with zero or more named batteries.
- Battery mappings can include state of charge, battery power, or both.
- Optional operating parameters are stored without defaults: aggregate site import/export limits in W; per-inverter maximum AC power in W; and per-battery usable capacity in kWh, minimum/reserve/maximum SoC in %, maximum charge/discharge power in W, and separate charge/discharge efficiencies in %. They are available in the in-memory site model and do not enable control.
- Minimum SoC is the hard lower bound; reserve SoC is the normal planning floor. When configured, enforce `minimum <= reserve <= maximum`. Capacity must be positive, power limits nonnegative, and efficiencies greater than 0% and at most 100%.
- Grid power is export-positive; battery power is discharge-positive. The integration records these conventions but does not change sensor values.
- Mapped sensor values and units are mirrored from their source entities; no conversion is performed.
- The site-data model flags missing or unexpected units: W or kW for power, % for SoC, and SEK/kWh for price. Values remain unchanged, and unit mismatches do not make numeric readings unavailable.
- Source update timestamps are informational only. Some source entities update only when their value changes, so an unchanged value or old `last_updated` timestamp alone must not mark a reading stale or unavailable.
- A selected Nordpool price sensor's `raw_today` and `raw_tomorrow` attributes are
  mirrored when present. The owner-provided sample confirms timezone-aware ISO
  8601 `start`/`end` values, numeric `value` fields, and 15-minute intervals.
  `raw_tomorrow` may be absent until around 13:00-14:00 on the preceding day;
  absence is represented as an empty series, not a parse error. Each interval's
  source bounds are preserved; duration is not inferred from list length.
- A push coordinator keeps an in-memory site data model of mapped readings and parsed Nordpool intervals. It refreshes on mapped source state changes without polling, keeps source values, units, timestamps, and sign metadata, and does not apply age-based staleness rules.
- Future integration consumers can subscribe through `entry.runtime_data.site_data` and read the current snapshot from the coordinator's `data`.
- Config-entry diagnostics include numeric readings and price intervals, but omit site/device names, configured IDs, and source entity IDs.
- Operating limits and battery parameters are optional and editable without replacing existing inverter or battery IDs and sensor mappings. The offline optimizer consumes configured battery parameters and site/inverter limits; no device writes consume them.
- The offline battery simulator takes contiguous, timezone-aware intervals with signed AC-side power in W: positive is discharge and negative is charge. It uses UTC elapsed duration and configured one-way efficiency values to update SoC. Its configured-battery entry point requires a numeric mapped SoC with a verified `%` unit, but does not infer staleness from its timestamp. It reports configured power and SoC breaches without clamping; it does not produce a schedule or validate site/inverter interactions.
- The offline site planner uses SciPy MILP to minimize modeled Nordpool spot-price cost, then maximize PV self-consumption among cost-equivalent schedules. It coordinates all configured batteries, site import/export limits, and configured inverter absolute AC power limits. Inputs require contiguous, timezone-aware price intervals plus caller-provided load and per-inverter PV forecasts in W. Each battery requires an available numeric SoC in %, complete operating parameters, and starting SoC at or above its planning floor. The floor is reserve SoC when configured, otherwise minimum SoC. Import/export values use the same Nordpool spot-price proxy; tariffs, taxes, and fees are not modeled. The Home Assistant async wrapper runs the solver in an executor. Planner output is simulation-only and is not connected to a control path.
- The owner selected a history-based site-load forecast with temperature and weather features, using Home Assistant Recorder observations for up to 365 days where available. The adapter calculates UTC-hour load averages from recorded power-state changes and pairs each hour with its latest recorded weather state; unsupported or incomplete hours are omitted. Owner reports that historical weather data is available. The weather-sensitive site loads are a heat pump, a pool heater that is off in winter, and an EV charger. Future weather is available from the configured Home Assistant weather entity through its hourly forecast action. The prototype uses regularized regression with hour-of-week, month, temperature, and weather-condition features. It compares a 14-day holdout MAE against a month/hour baseline and marks validation successful only when its MAE is no worse. The planner integration must reject a forecast that fails this comparison. Generate forecasts on demand; do not write device controls or persist additional history. The model and acceptance criterion need further review before planner integration.
- The owner confirmed one configured inverter and selected the combined Solcast forecast as its PV input. The adapter preserves interval timing and converts the provider's kW power estimates to W without converting power to interval energy.
- The `plan_schedule` service accepts a configured site name and returns its simulation-only schedule in a service response. It uses only complete future price intervals, averages held hourly load and 30-minute PV power over each price interval, and refuses to optimize unless the weather model's 14-day holdout MAE is no worse than the month/hour baseline. The combined Solcast source is supported only with one configured inverter. The service does not persist forecasts or issue device commands.
- The owner reports Nordpool prices in SEK/kWh at 15-minute intervals. The price sensor is selected in the integration options; the sample from the installed Nordpool entity matches the parser's expected interval fields.

## Decisions still required

- Source measurement semantics and a reliable freshness signal (such as a source-provided heartbeat) before stale-data handling is introduced.
- Control-target entities, semantics, feedback, and rollback requirements.
- Which settable entity domains and command semantics are supported by the selected device integrations.
- Load-forecast acceptance thresholds beyond comparison with the seasonal baseline.
- Control-cycle behavior.
- Validate real Nordpool interval data against site billing and export compensation before relying on modeled cost.
- Supported Home Assistant version range and release/update policy.
- Data persistence and retention requirements.

## Marketplace constraints

The target is a custom integration published through the Home Assistant Marketplace, not an AppDaemon app. Marketplace publication requires the expected custom integration layout, a root `hacs.json` and README, a versioned manifest, published releases, and passing Marketplace and hassfest checks. See the [Marketplace custom integration guide](https://contributors.home-assistant.io/marketplace/guides/integrations/) and [validation reference](https://contributors.home-assistant.io/marketplace/reference/validation/).
