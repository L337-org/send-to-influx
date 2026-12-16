# Data Units Reference

This document lists the fields collected by each source and the units they are reported in.
It reflects what the API returns; `johomu` does not convert or rescale any values
unless explicitly noted below.

The optional MCP server's read tools surface these units and coded-value meanings to Claude
(see each source class's `MCP_FIELD_METADATA` in `johomu/`). The two are kept in step by
`tests/test_field_metadata.py` rather than by anyone remembering: it fails if a declared field is
missing from this file, or if the unit or a coded value here disagrees with the metadata. The check
is one-way, since this file legitimately documents things that are not field keys - Hue's rows are
by device class, because its field keys are your own device names, and `gen_<fuel>` is a pattern.

Alongside a unit and coded values, the metadata carries two things this file does not tabulate: how
each field may be aggregated (`gauge`, `interval`, `counter` or `state` - see `list_fields` in the
README), and
a short description where a field's name does not say what it is. Those are prose for a model to
read, where the Notes column below is prose for you; neither is generated from the other, and no
test compares them. The server's `get_documentation` tool / `docs://reference` resource generate the
model-facing view from `MCP_FIELD_METADATA` plus each source's `MCP_DESCRIPTION`, so those class
attributes - not this file - are what the model actually reads.

## Hue Bridge (`hue`)

| Field | Unit | Notes |
|---|---|---|
| Temperature sensors | °C, °F or K | Set via `temperature_units` in settings (default `C`), rounded to 2 decimal places |
| Light level sensors | lux | Converted from the Hue `lightlevel` raw value |
| Motion/presence sensors | boolean (0/1) | 1 = movement detected |
| Smart plugs | boolean (0/1) | 1 = on |
| Dimmable lights | % (0-100) | Brightness percentage |

Every **Hue** point carries a `host` tag holding the bridge it came from, exactly as written
in `settings.yaml` (this tag is specific to Hue - other sources are unaffected). With more than one bridge configured, that tag is what separates them:
field names are unchanged and unprefixed, so two bridges with a light of the same name write
the same field key under different `host` tags. Filter or group by `host` to separate them,
and note that replacing a bridge with one at a different address starts a new series - see
the README's "Multiple Hue bridges" section.

Hue also writes a second measurement, **`hue_devices`**, saying which class each device is:
one point per device, tagged `host` and `device`, with a single string field `class` holding the
bridge's own type (`ZLLTemperature`, `On/Off plug-in unit` and so on). It exists because Hue's field
keys are your device names, so no static table can say that `Conservatory_Temperature_Sensor` is a
temperature in °C - the bridge knows, and this records it. The MCP server reads it to give those
fields a unit; `HUE_DEVICE_CLASSES` in `johomu/philipshue.py` maps a class to the rows above, and
a test holds the two in step.

It is a separate measurement, so nothing that queries `hue` sees it and no existing dashboard is
affected. It is rewritten every collection, so a renamed or removed device corrects itself, and it
expires under the same retention as everything else - by which point there is no data left to
describe either.

The `collector_status` heartbeat for `hue` also carries a `host` tag, so each bridge's
`ok`/`consecutive_failures` are recorded separately. Grouping by `source` alone aggregates
across bridges, which can hide a failing one behind a healthy one - group by `source, host`
(or `*`) for a series per bridge.

Every **MyEnergi** point carries a `device` tag. With a single device configured per type it
holds the type name (`zappi`, `eddi`, `harvi`), exactly as it always has. Configure more than
one device of a type and the tag holds the `label` you gave each one, so the tag identifies
the device rather than the type - filter or group by `device` to separate them. Labels must be
unique across the three blocks, since all three types write to the one `myenergi` measurement.
Note that renaming a label starts a new series, and that a decommissioned device's history
stays under its old label.

The `collector_status` heartbeat for a MyEnergi source also carries the `device` tag, so each
device's `ok`/`consecutive_failures` are recorded separately rather than several devices
overwriting one another at second precision. Heartbeat points written before this existed sit
in an untagged series.

## MyEnergi Zappi (`zappi`)

| Field | Unit | Notes |
|---|---|---|
| `frq` | Hz | Supply frequency |
| `vol` | raw MyEnergi API value | Supply voltage, passed through unconverted; some MyEnergi docs describe this field as deciVolts (divide by 10 for volts), but this project does not rescale it - verify against your device's actual voltage |
| `gen` | W | Generated (solar) power |
| `grd` | W | Power from/to the grid |
| `che` | kWh | Energy transferred so far this session |
| `sta` | numeric status code | Not a physical unit |
| `pst` | text code | Plug status, passed through exactly as it arrived; see the codes below |
| `plug_state` | numeric code | `pst` as a number, written whenever `pst` is collected, so a control's rule can read it; see the codes below |
| `wifiLink`, `ethernetLink` | N/A | Diagnostic/status fields, not documented as physical units |
| `newAppAvailable`, `newBootloaderAvailable` | boolean (0/1) | Update-available flags |
| `Charge`, `Import`, `Export`, `Genera` | kWh | Energy for the **current hour**, not a daily total - always collected regardless of `fields`; see below |

Those four are computed by this project from the day/hour endpoint's raw values (divided by
3,600,000 and rounded to 4 dp), and they are **hourly, not daily** despite coming from an endpoint
named for the day. Each accumulates through the hour and drops back at the top of the next, so read
the last value within an hour rather than a mean across several - a mean spans a reset and means
nothing. An hour the API has no entry for reads as 0, meaning nothing has been recorded in it yet.

`pst` is the only field that says a car is plugged in: `che` moves only while the car draws power,
so a car plugged in and waiting for a charging slot looks the same as no car. MyEnergi publishes no
meanings for its codes; these are the community's. A code not in the table is still written as it
arrived.

`pst` codes:

| Value | Meaning |
|---|---|
| `A` | car disconnected |
| `B1` | car connected |
| `B2` | waiting for the car |
| `C1` | car ready to charge |
| `C2` | charging |
| `F` | fault |

`plug_state` codes, from the letter of `pst` and, for `C` and `D`, its digit: `A` 0, `B` 1, `C2` or
`D2` 2, any other `C` or `D` 1, `E` or `F` -1, any other -2. The codes appear to be the IEC 61851
control-pilot states, the letter the state and the digit whether the charger is offering power, so
`C1` is a car ready to charge with nothing delivered, and a digit not in the table maps by its
letter's state without power:

| Value | Meaning |
|---|---|
| -2 | unknown code |
| -1 | fault |
| 0 | no car |
| 1 | car connected, not charging |
| 2 | charging |

`plug_state > 0` reads "a car is plugged in" and `plug_state == 2` "charging"; a fault and an
unknown code are both below zero, so `> 0` treats them as no car. An unknown code is written as -2
rather than left out, because a control reads the newest value within its `max_age`, and leaving it
out would keep the previous state in force until then.

Releases before 6.0 got this wrong in two ways: they described these fields as daily totals, and
where the current hour had no entry the value silently became the day so far - so at 13:00 on a day
importing 1 kWh an hour, "this hour" read 13 kWh. Both are fixed, and both are now covered by
tests.

## MyEnergi Eddi (`eddi`)

| Field | Unit | Notes |
|---|---|---|
| `frq` | Hz | Supply frequency |
| `vol` | raw MyEnergi API value | Supply voltage, passed through unconverted; some MyEnergi docs describe this field as deciVolts (divide by 10 for volts), but this project does not rescale it - verify against your device's actual voltage |
| `div` | W | Diversion (heating) power |
| `sta` | numeric status code | Not a physical unit |
| `hno` | 1 or 2 | Currently active heater number |
| `che` | kWh | Energy diverted so far today |
| `tp1`, `tp2` | °C | Tank temperature probes |

## MyEnergi Harvi (`harvi`)

| Field | Unit | Notes |
|---|---|---|
| `ectp1`, `ectp2`, `ectp3` | W | CT clamp power readings |
| `ectt1`, `ectt2`, `ectt3` | text label | CT clamp channel names (e.g. `"Grid"`), not numeric |

## UK National Grid Carbon Intensity (`carbonintensity`)

| Field | Unit | Notes |
|---|---|---|
| `intensity_actual`, `intensity_forecast` | gCO2/kWh | From the `/intensity` endpoint; `fields` selects which, both by default. `intensity_forecast` is the forecast for the same half-hour `intensity_actual` describes, which has usually already happened when it is read - not a look ahead |
| `gen_<fuel>` (e.g. `gen_wind`, `gen_gas`) | % (0-100) | Generation fuel mix share; only collected if `include_generation: true` |

With `forecast_hours` set, the forward forecast is also written, to its own
`carbonintensity_forecast` measurement - see [Forecasts](#forecasts) below:

| Field | Unit | Notes |
|---|---|---|
| `intensity_forecast_<N>h` | gCO2/kWh | The last forecast made at least N hours before the half-hour it is stamped at, from the `/intensity/{from}/fw48h` endpoint |

## Open-Meteo (`openmeteo`)

No unit-override parameters (`temperature_unit`, `wind_speed_unit`, `precipitation_unit`, etc.) are sent to
the API, so every field uses Open-Meteo's own default unit. For the fields in the example settings:

| Field | Unit |
|---|---|
| `temperature_2m` | °C |
| `dew_point_2m` | °C |
| `relative_humidity_2m` | % |
| `precipitation` | mm |
| `cloud_cover` | % |
| `wind_speed_10m` | km/h |
| `direct_radiation` | W/m² |

If you configure other `fields` from the [Open-Meteo variable list](https://open-meteo.com/en/docs), check that
page for the default unit of each one.

With `forecast_hours` set, the hourly forecast of the same `fields` is also written, to its own
`weather_forecast` measurement - see [Forecasts](#forecasts) below:

| Field | Unit | Notes |
|---|---|---|
| `<field>_forecast_<N>h` (e.g. `temperature_2m_forecast_3h`) | The field's own unit | The last forecast made at least N hours before the hour it is stamped at |

A field Open-Meteo has no hourly forecast of is left out of the forecast, with a warning in the log
giving Open-Meteo's reason, and the other fields are forecast as usual. It is asked for again a day
later. Its current reading is collected either way.

## Forecasts

Open-Meteo and carbon intensity can also record forecasts, switched on per source with
`forecast_hours`, a list of whole hours ahead. Each forecast point is **stamped at the time the
forecast is for**, not when it was fetched, so it lines up with the actual reading at the same time:
plot `temperature_2m_forecast_3h` from `weather_forecast` beside `temperature_2m` from `weather` and
the gap between the two lines is how wrong the three-hour forecast was. No time shift is needed, and
each lead time is a separate field, so the three-hour and the day-ahead forecasts can be judged
separately.

A forecast is rewritten on every collection until it is less than its lead time away, then left
alone, so once that time has passed the stored value is the last forecast made at least that far
ahead. Points for the hours still to come are in the future, which is why they are kept in a
measurement of their own: a read of the live measurement's newest point never finds a forecast.

Forecast fields are read over MCP through `openmeteo_forecast` and `carbonintensity_forecast`, which
are offered only where forecasting is switched on. Those two names are only how MCP offers them:
a control input names the source itself, `openmeteo` or `carbonintensity`, with a forecast field
the installation collects, and reads it from the forecast measurement; see
[CONTROLS.md](CONTROLS.md#reading-a-forecast).

**A control takes the value for a moment from the freshest data covering it**: a reading young
enough for the input's `max_age`, otherwise the forecast from the shortest lead time with a slot
covering the moment. So `dew_point_2m` read when its reading is stale, or at a plan's future step,
is the newest forecast for that time, and `dew_point_2m_forecast_8h` is the value eight hours
after the moment it is read at, not the eight-hour forecast of the moment itself.

## Octopus Energy (`octopus`)

| Field | Unit | Notes |
|---|---|---|
| `consumption_kwh` | kWh | Electricity used in the half-hour the point is stamped at |
| `gas_consumption` | kWh or m³ | Gas used in the half-hour the point is stamped at. Unit depends on meter type (kWh for SMETS1 Secure, m³ for SMETS2); sent unconverted |
| `unit_rate_p_per_kwh` | pence/kWh (inc. VAT) | The price for the half-hour the point is stamped at, recorded while it is the current one. For the tariff looked up from the account, or named by `product_code`/`tariff_code` where the lookup fails; absent, with a warning, where the tariff publishes no rate |

Octopus publishes a day's readings together, typically up to a day late, so each collection reads the
last seven days and writes every half-hour that is new or revised at its own start. The two meters'
newest readings can be for different half-hours, and the unit rate is for the current one, so the
newest point may hold only some of the fields.

With `rates_ahead: true` as well, every unit rate the tariff has published ahead is also written,
to its own `octopus_rates` measurement:

| Field | Unit | Notes |
|---|---|---|
| `unit_rate_p_per_kwh` | pence/kWh (inc. VAT) | The published rate for the half-hour the point is stamped at, from the current half-hour to as far ahead as Octopus has published, at most 48 hours. Nothing is written for a tariff that publishes none |

These are published prices, not forecasts, so there is no lead time and no `_forecast_<N>h`
field. A tariff whose rates come in longer periods, such as Intelligent Octopus Go's 23:30 to
05:30, is written as every half-hour each period covers, so the series has one point per half-hour
whatever the tariff. A rate Octopus revises is rewritten at the same time, which replaces it.
Points ahead are in the future, which is why they have a measurement of their own, as forecasts
do. They are read over MCP through `octopus_forecast`, offered only where `rates_ahead` is on. A
control's input names `octopus` and `unit_rate_p_per_kwh` as usual, and a plan reads the rates
ahead for it; see [CONTROLS.md](CONTROLS.md#where-each-future-steps-inputs-come-from).

With `charging_slots: true` as well, the smart-charging dispatches Octopus plans and completes for
the account's devices (a car, a battery, anything Octopus controls) are written to three
measurements of their own, read through the account's GraphQL API with the same key. Use them to
see from the history how far the plan can be relied on, and in a control's rules; whether a
half-hour was billed cheap is a tariff rule, which is left to configuration rather than worked out
here. Octopus revises a plan about every half-hour, so set `interval` to between 300 and 900
seconds to catch each revision. Octopus drops a completed dispatch about 12 hours after it ends,
so a collection gap longer than that loses it.

## Octopus planned dispatches (`octopus_planned_dispatches`)

The latest plan, summed over devices, one point per half-hour from the half-hour collected in to
24 hours ahead, rewritten on every collection. A past half-hour holds the last plan seen during
it. A control reads the value for now, and a plan reads it ahead; a reading counts as old once the
plan has not been collected for `max_age`, two hours by default.

| Field | Unit | Notes |
|---|---|---|
| `energy_added_kwh` | kWh | Energy the plan draws in the half-hour, with Octopus's sign: import is negative, so a planned charge reads below 0. Each planned dispatch's `energyAddedKwh` is split equally across the half-hours it touches. 0 where nothing is planned |
| `dispatches` | - | How many planned dispatches touch the half-hour; 0 where none, which is the test to use where a dispatch's energy may be missing |

## Octopus plan revisions (`octopus_planned_dispatch_revisions`)

Every revision of each device's plan, written once, when a collection first sees it. Each revision
is its own series, tagged `device` (Octopus's device ID) and `issued` (the time it was first seen,
RFC3339), so a later revision never replaces an earlier one and a half-hour's revisions can be read
back side by side. A plan that is unchanged is not written again; one that a restart of the service
interrupts is written again at the first collection after it.

| Field | Unit | Notes |
|---|---|---|
| `energy_added_kwh` | kWh | As in the current plan, for this device, negative for import; absent where Octopus gave no energy |
| `type` | - | Octopus's type of the dispatch: `SMART`, `BOOST` or `TEST` |
| `slots` | - | On the point stamped at the issue time only: how many dispatches the revision plans, 0 for an empty plan |
| `issued_at` | s | Unix time the revision was first seen, on every point, so rows from different revisions can be told apart where the tag is not shown |

## Octopus completed dispatches (`octopus_completed_dispatches`)

One point per dispatch Octopus reports as completed, stamped at its start, including charging no
plan contained. Octopus revises a completed dispatch's energy for several hours, and each revision
is rewritten at the same time, which replaces it, so each dispatch holds the latest value seen.

| Field | Unit | Notes |
|---|---|---|
| `delta_kwh` | kWh | Octopus's `delta` for the dispatch, sign kept: import is negative |
| `duration_s` | s | From the dispatch's start to its end |

## Nuki Smart Lock (`nuki`)

Every **Nuki** point carries a `device` tag holding the lock's own name from the Nuki app (give
each lock a distinct name), and every lock provisioned to the broker is reported as its own
point. Field keys are the bare names below, the same for every lock, so filter or group by
`device` to separate them. A lock that has not published its name to the broker is reported
under its Nuki device ID instead.

The broker is deliberately not recorded: every lock arrives through one broker, so it
identifies nothing, and moving to a different broker should not start a new series.

> **Breaking change in 5.3:** before 5.3 each lock's fields were prefixed with its name into a
> single shared point - `Front_Door_stateValue` rather than `stateValue` tagged
> `device=Front_Door` - and the point carried a `host` tag naming the broker. The lock could
> not be queried as a dimension that way. Existing history stays in the old shape and keeps
> working; `UPGRADING.md` describes the supplied migration that converts it, in two phases with
> the irreversible one separately invoked.

| Field | Unit | Notes |
|---|---|---|
| `stateValue` | - | Lock state, numeric (see table below); a code not in the table is still written through as its raw number - Nuki firmware may add new ones |
| `doorsensorStateValue` | - | Door sensor state, numeric (see table below); same raw-passthrough rule for undocumented codes |
| `batteryChargeState` | % | Battery charge level |
| `batteryCritical`, `batteryCharging`, `keypadBatteryCritical`, `doorsensorBatteryCritical` | bool | Battery status flags (keypad/door-sensor flags only present when those accessories are paired) |
| `mode`, `deviceType`, `firmware` | - | Device metadata |
| `connected` | bool | Broker-maintained liveness flag (MQTT Last Will) - `false` when the lock has dropped off the network, making stale state detectable |
| `serverConnected` | bool | Whether the lock currently has a connection to Nuki's cloud |
| `ringactionTimestamp` | - | ISO8601 time of the last ring action (string; Nuki Opener only - not published by locks) |
| `timestamp` | - | ISO8601 time of the lock's last state update (string) |

`stateValue` codes (Nuki MQTT API spec v1.6):

| Value | Meaning |
|---|---|
| 0 | uncalibrated |
| 1 | locked |
| 2 | unlocking |
| 3 | unlocked |
| 4 | locking |
| 5 | unlatched |
| 6 | unlocked (lock 'n' go) |
| 7 | unlatching |
| 254 | motor blocked |
| 255 | undefined |

`doorsensorStateValue` codes:

| Value | Meaning |
|---|---|
| 1 | deactivated |
| 2 | door closed |
| 3 | door opened |
| 4 | door state unknown |
| 5 | calibrating |
| 16 | uncalibrated |
| 240 | tampered |
| 255 | unknown |

## Speedtest (`speedtest`)

| Field | Unit | Notes |
|---|---|---|
| `download`, `upload` | bits/s | Bits per second, from `speedtest-cli` |
| `ping` | ms | Round-trip time to the test server |

Other fields available from `speedtest-cli`'s results (e.g. `bytes_sent`, `bytes_received`, `server.*`) can also
be selected via `fields` in settings; see the [speedtest-cli](https://github.com/sivel/speedtest-cli) project for
their meaning and units.

Every **Speedtest** point carries a `host` tag holding the short hostname of the machine that ran
the test. That is the point of it: running a collector on several hosts into one database is how
their connections are compared, so the tag is what separates them. Filter or group by `host`, and
note that renaming a machine starts a new series.

The `collector_status` heartbeat for `speedtest` carries the same `host` tag, so each collector's
`ok`/`consecutive_failures` are recorded separately. Before this existed every host wrote the same
`collector_status,source=speedtest` series and overwrote the others at second precision, so one
collector dying looked exactly like a healthy estate - if you have heartbeat history from before
that change, it sits in an untagged series and cannot be attributed to a host.

## Control loop history (`controls`)

Written by the control loops themselves rather than collected, one point per cycle to the `control`
measurement, tagged `control=<name>`, where `controls.db` is set. See
[CONTROLS.md](CONTROLS.md#recording-the-pid-history) for when points are written and how to use them
for tuning.

| Field | Unit | Notes |
|---|---|---|
| `input`, `setpoint` | - | In whatever units the control's `controls` and `pid.setpoint` rules produce; `setpoint` is where the plan wants the reading where `planned` is true |
| `predicted` | - | A control with a plan, on a planned cycle: the reading the plan intends by the end of the cycle, in `input`'s units |
| `rule_setpoint` | - | A control with a plan, on a planned cycle: what the `pid.setpoint` rule gave, in `input`'s units |
| `demand`, `delivered` | - | On the control's own level scale, the `level` of its stages; `demand` is the plan's first step's where `planned` is true |
| `p`, `i`, `d` | - | Each term's share of `demand`, on the same level scale; `i` is the integral. Absent, with the gains, where `planned` is true |
| `kp` | - | Levels per unit of input error |
| `ki` | - | Levels per unit of input error per second |
| `kd` | - | Levels per unit of input change per second |
| `planned` | - | A control with a plan: whether the plan decided this cycle's level (true) or the PID did, towards `pid.setpoint` (false) |
| `prediction_error` | - | A control with a plan and a model: this cycle's `input` minus what the model, corrected by `model_bias`, expected from what the devices were actually told to do, in `input`'s units |
| `model_bias` | - | A control with a plan and a model: how far the model is off the plant, in `input`'s units per hour, added to `model.constant` for planning |
| `estimate` | - | Where `planned` is true: where the plan took `input` to be, filtered by `model.noise`, in `input`'s units |
| `backoff` | - | Where `planned` is true and the plan has a `lower` or `upper`: how far the plan moves its limits in, in `input`'s units; a band narrower than twice it meets in the middle |
| `shortfall` | - | Where `planned` is true and the plan has a `lower` or `upper`: how far outside its limits, moved in by `backoff`, the plan expects `input` to go over its horizon, in `input`'s units times hours |
| `shortfall_in` | s | Where `shortfall` is above 0: how long from the cycle until the plan first expects `input` outside its limits |
| `plan_cost` | - | Where `planned` is true: what the plan expects to spend over its horizon, in the units `plan.cost` prices, or power x hours without one; any penalty is apart |
| `plan_penalty` | - | Where `planned` is true and the plan has a `plan.penalty`: what the plan expects the penalty to come to over its horizon, in the same units |

Each cycle also writes one point per device to the `control_device` measurement, tagged `control`,
`device` and, for a driven device, `parameter`:

| Field | Unit | Notes |
|---|---|---|
| `seconds`, `on_seconds` | s | The window's length, and how long a switched device was commanded on |
| `value` | - | A driven device's commanded value averaged over the window, on the scale its `parameter` tag names |
| `changes` | count | Commands that changed the device's state this window |
| `held` | bool | Whether `min_transition_seconds` had not run out, so it was not allowed to change |
| `state` | - | `active` or `fail_safe`, as a string |

## Control plans (`controls_plan`)

Written by a control with a plan, to the `control_plan` measurement, tagged `control`, one point per
step stamped at the step's start, which is in the future. Steps start on fixed boundaries, so each
cycle overwrites the last cycle's points; a past point holds the last plan made for it. A
field a later plan leaves out - a limit or an input the document no longer has - survives at the
slots already written, because InfluxDB merges a point into one at the same time.

| Field | Unit | Notes |
|---|---|---|
| `reading` | - | The reading the plan expects at the step's start, in `input`'s units |
| `lower`, `upper` | - | The plan's limits for the step, where it has them, in the same units |
| `price` | - | The value of `plan.cost` at the step: the author's cost of a unit of power for an hour |
| `penalty` | - | Where the plan has a `plan.penalty`: its value at the reading the plan expects at the step's start, the author's cost of an hour there |
| `power` | - | What the planned rung or state draws, in the unit the devices' `power` is given in |
| `acting` | - | Whether the control may act at the step; where it may not, the devices are in their end state |
| `rung` | - | Where the plan runs on the ladder, its stages ordered by level and counted from 0, one per level (the earliest declared where stages share one, as a level runs only that): a fraction is a mix, so 1.25 is a quarter of the step at the stage above 1; where `acting` is false, -1, or the rung left in place where the end state is `leave_unchanged` |
| `input_<name>`, `from_<name>` | - | Each input the plan read ahead: its value, and where it came from (`clock`, `fallback`, `published` or `forecast <N>h`) |
