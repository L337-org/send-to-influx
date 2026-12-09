Control loops
=============

A control is a closed loop that holds something at a target by switching devices: a
conservatory at a temperature using dumb heaters on smart plugs, a room at a light level using
a dimmable lamp, or a seed tray at a temperature using a heat mat. It reads its inputs from
the data this installation already collects, runs a PID, and picks rungs from a ladder of
device combinations.

This file is the reference for writing one. The README covers whether controls run at all;
`architecture/mcp-server.md` covers how the MCP layer is built.

**Everything here is also available at runtime from the `get_control_schema` MCP tool**,
which builds it from the same constants this file is checked against - so a model composing
a control is not guessing, and is not reading something that has drifted from the code.

Switching them on
-----------------

Two separate opt-ins, and neither is a collector's `mcp_read_write` flag:

```yaml
controls:
  enabled: true      # run the stored controls
  mcp_write: true    # let an MCP client write them for you
```

`enabled` runs the controls you have. Controls are off unless you switch them on, because a
control actuates devices with nobody watching. Wanting a heating loop is not the same as
granting a connected model device-write access, and one setting governing both would force
anyone wanting the first to accept the second.

`mcp_write` lets a connected model create, change and delete controls, effective
immediately. It is a bigger grant than it looks, and bigger than `mcp_read_write`: that
permits an action now, where this permits a *standing rule* that keeps acting, unattended,
for as long as it exists.

Neither implies the other, and both are exactly `true` - a quoted `"true"` is a string, and
`--check-config` will say so rather than leaving you with a switch that reads as off.

**With `mcp_write` off, an assistant can still help.** The read tools stay available, so it
can describe your controls, explain one, and compose a document for you to save by hand - it
is told where to tell you to put it. What it cannot do is save it for you. If you find an
assistant repeatedly handing you YAML instead of installing it, this switch is why.

Where they live
---------------

One YAML document per control, under the state directory - `/var/lib/send-to-influx/controls`
on a packaged install, beside `settings.yaml` in a source checkout. They are written by the
running service, and by an MCP client on its behalf where `mcp_write` permits it, though
hand-editing works and `--check-config` will tell you if you got it wrong.

**A change made through the MCP tools** is picked up without restarting the service: the
supervisor reconciles a control with its document, so a saved edit restarts that loop, a
deleted document stops it and makes its devices safe, and a document that will not parse
leaves the running control alone rather than killing it over a half-finished edit.

**A file edited by hand needs a restart.** Nothing watches this directory; the reconcile is
triggered by the write tools, not by the filesystem.

The document
------------

A document groups its keys by what they belong to, and is written in this order: what both
controllers share, then the plant model, then the plan, then the PID. Where there is a plan,
it drives the devices and the PID is its fallback; without one the PID is the only
controller. The worked examples below are all written this way.

| Key | Required | What it is |
| --- | --- | --- |
| `name` | no | the control's own name, which must match the file it is stored as |
| `enabled` | no | true or false; false keeps the document and runs no process for it at all |
| `timezone` | no | an IANA zone name for `acting.period`; absent means this machine's local time |
| **Shared by both controllers** | | |
| `controls` | yes | a rule giving the reading the control holds, usually one input's name: the PID steers it and a plan predicts it |
| `inputs` | yes | name -> {source, field, instance, max_age, difference, fallback}: the readings the rules may use, including collected forecasts; source `clock` is built in and gives the local time |
| `parameters` | no | your own constants the rules may read, such as a target temperature, adjustable at runtime |
| `devices` | yes | name -> {source, device, instance, min_transition_seconds, parameter, power}: what the control drives, and what each draws where there is a plan |
| `output` | yes | cycle_seconds, min_transition_seconds, an optional max_level rule, and the stage ladder |
| `acting` | no | {period, when, safe_state}: when the control may act, and what its devices do when it may not - see [When a control may act](#when-a-control-may-act) |
| **The plant model** | | |
| `model` | no | {constant, self, noise, devices, inputs}: how the reading responds to the devices and inputs, as `fit_control_model` returns it; a plan needs it - see [The model](#the-model) |
| **The plan** | | |
| `plan` | no | {lower, upper, cost, penalty, step_minutes, horizon_hours, bias_hours}: drive the devices from a plan made ahead from the model and stored forecasts - see [Planning ahead](#planning-ahead) |
| **The PID** | | |
| `pid` | yes | setpoint rule, the kp, ki and kd gains, and an optional `starting_output`: drives the devices where there is no plan, and on any cycle a plan cannot be made |

A document written for 7.0 keeps working as it is; [Updating from the 7.0
layout](#updating-from-the-70-layout) says what moved and how to convert one.

A key the store does not permit is refused rather than ignored, in the nested sections as
well as at the top level: a mistyped key that was quietly dropped would leave you looking at
a setting you believe is in force and is not. The exceptions are the two places whose keys
are yours to choose - `parameters`, and the device names inside a stage's `set`.

Every source a control names needs a settings section on the machine running it, for its
devices and its inputs alike: an input is read through a source handler too, which resolves
the database to query from that source's own section.

**It must also be enabled: listed in `sources:` in `settings.yaml`.** Leaving a source out of
that list is how you switch it off, and a control respects that even where the source's
section, credentials and all, is still in the file. A control naming a disabled source is
refused, with a message naming the source, by `--check-config`, when it is saved (including
over MCP), and when the service starts; every other control and every collector carries on.
To use the source, add it back to `sources:` and restart the service. (Saving the control
again over MCP also starts it without a restart, but the collectors only start collecting the
source at the next restart, so until then nothing records what its devices are doing.)

A running control keeps the sources that were enabled when it started until it stops. That is
what makes disabling a source safe: the control being stopped by the restart still puts its
devices into their safe state on the way out, and the service that comes up then refuses it.
Which sources are enabled is the only thing fixed at start; a changed credential in a source's
section still reaches a running control without a restart.

A required key that is present with nothing under it - `inputs:` with the block unindented
beneath it - is refused too, and says so specifically, because that is what the mistake
actually looks like.

How old an input may be
-----------------------

Each input reads the newest stored point of its field (and the one before it, for a `difference`).
Where that point is older than the larger of the input's `max_age` and the source's
`minimum_interval`, the control asks the source live, and a reading still older than `max_age` is
not acted on: the cycle is `fail_safe` and the devices go to their `acting.safe_state` - unless the input
has a `fallback`, below. An input with no `max_age` takes the source section's `max_age` where the
settings set one, and otherwise the source's own default: for a field of Octopus's current plan of
dispatches, two hours (see "Reading Octopus's smart-charging dispatches"), and for every other field
its class's `DEFAULT_MAX_AGE`, which the commented `max_age` line in each source's section of
`example_settings.yaml` also shows.

So an input's `max_age` answers one question: how old can this reading be and still be
better than stopping? The answer differs by input:

* **The PID's own `input`**, the thing being controlled, should be fresh. Steering on an old
  room temperature is worse than stopping, so keep its `max_age` to a few cycles.
* **An input that only shapes the setpoint or a cap** - outside temperature, dew point, grid
  intensity - moves slowly, and a reading a few hours old still gives a sound setpoint. Give
  it room: three hours (`10800`) rides out a typical outage of a free weather API, where a
  bound of an hour or less turns a heater off for the rest of the night.
* **Which way is safe depends on the devices.** Stopping is the risky direction for a heater
  keeping a conservatory above freezing, so its setpoint inputs want a long `max_age`. For a
  device where acting on old information is worse than doing nothing, keep it short. No one
  default suits both, which is why the sources' defaults stay modest and the choice is the
  control's.

When a reading is unusable
--------------------------

Without a fallback, an input that cannot give a usable reading fails the cycle and sends the
devices to their safe state, so every input a control adds is another way to stop it.
`fallback: <number>` is the value the rules use instead:

```yaml
inputs:
  surplus:
    source: zappi
    field: gen
    max_age: 600
    fallback: 0            # a solar diverter: no reading means no surplus
  charging:
    source: zappi
    field: che
    difference: true
    fallback: 0            # a car charger signal: no reading means not charging
  outside:
    source: openmeteo
    field: temperature_2m
    fallback: -5           # a frost-protection pump: assume it is cold
```

Choose the value that errs safe for the devices: a cold outside temperature for a heater or a
frost pump, a hot one for a cooler, no surplus for a solar diverter, not charging for a car.

* **It covers an unusable reading**: one older than `max_age` even after a live fetch, no
  point at all for a field that has been written before, a source that cannot be reached, a
  `difference` with fewer than two points, and a value that is not a finite number. The
  cycle then runs normally on the fallback.
* **It never covers a configuration fault**, which still stops the control, **nor a misspelt
  field**, which a fallback would hide for ever. Where an input has no point at all, the
  control asks InfluxDB whether its measurement has ever held that field. If it never has,
  the cycle fails and the devices go to their safe state, with an error naming the field
  as probably misspelt; the cycle is retried, so a new source starts working as soon as its
  first point arrives. Until then, on a fresh install, the control waits in its safe state.
* **It is refused on any input `controls` reads.** Steering on a guessed measurement of the
  thing being controlled is worse than stopping, so the loop's own reading still goes to the
  safe state when it is unusable.
* **It is said once when it starts and once when it ends**, in the log, naming the input, why
  it had no reading and the value used. The control's history does not record it: a fallback
  happens because the input's own source has a gap, and that gap is in the source's history.
* Holding the last good value instead was considered and rejected: for a signal that enables
  cheap or free running, such as a surplus or a charging state, it errs the dangerous way,
  keeping the devices running at full price after the signal has gone.

Reading a forecast
------------------

An input can name a forecast field (`<field>_forecast_<N>h`) that the installation collects,
and reads it from the source's forecast measurement:

```yaml
inputs:
  outside_4h:
    source: openmeteo
    field: temperature_2m_forecast_4h   # a pump: start before a frost, not during it
  grid_2h:
    source: carbonintensity
    field: intensity_forecast_2h        # a charger: wait for a cleaner hour
```

**A forecast must be collected to be used.** A control never fetches one itself, so
everything it acts on is in the history and can be read back. Collecting it is the source's
`forecast_hours` setting (see [UNITS.md](UNITS.md#forecasts)), and a control naming a lead
time or a field that is not collected is refused, with a message naming the setting to change.

**A forecast field is a look-ahead.** `temperature_2m_forecast_4h` is the temperature four
hours after the moment it is read at: four hours from now in a live cycle, four hours after
each step in a plan. To read the temperature at the moment itself, name `temperature_2m`. A
document whose plan reads a look-ahead is warned about when it is saved or checked, naming the
base field to read instead, because a plan step holding a value hours later is rarely intended.

**It takes the freshest forecast covering that moment**, from the shortest collected lead
time whose slot covers it, so normally the four-hour lead itself. Where that lead has stopped
being written, a longer lead still covering the moment is used; only where none covers it is
the stored four-hour point judged against its `max_age`, its age measured from the time it is
for. A forecast is never fetched live, however old it is.

**A reading too old to act on gives way to the forecast for now.** An input on a field the
installation forecasts, such as `dew_point_2m`, whose reading is past its `max_age`, takes the
freshest stored forecast covering now instead of failing the cycle or taking its `fallback`.
The journal says so once, at WARNING, when that starts, and once when it stops, naming what
took over: a young enough reading, or the `fallback` where no forecast covers now any more.
Where no forecast covers now either, the cycle fails, or takes the `fallback` if there is one.
A plan's future steps choose the same way (see "Where each future step's inputs come from").

Reading whether a car is plugged in
-----------------------------------

A rule reads only numbers and booleans, so it cannot read the zappi's plug status `pst`, which
is a text code. It reads `plug_state` instead, the same status as a number, which the zappi
collector writes whenever `pst` is collected (see [UNITS.md](UNITS.md#myenergi-zappi-zappi)):

```yaml
inputs:
  plugged:
    source: zappi
    field: plug_state
    max_age: 900
acting:
  period:
    also_when: "plugged > 0"   # a car is plugged in, charging or not
```

`plugged > 0` is "a car is plugged in" and `plugged == 2` "charging". `che` cannot tell a car
plugged in and waiting for a charging slot from no car, because it moves only while the car
draws power. A fault is -1 and a code nobody has documented is -2, so `> 0` treats both as no
car; `plugged < 0` catches either.

Reading Octopus's smart-charging dispatches
-------------------------------------------

With `octopus.charging_slots: true` (see [UNITS.md](UNITS.md#octopus-energy-octopus)), an input on
source `octopus` can name a field of the latest plan, `dispatches` or `energy_added_kwh`, or of the
completed dispatches, `delta_kwh` or `duration_s`. With it off, a control naming one is refused,
with a message naming the setting.

```yaml
inputs:
  car_slot:
    source: octopus
    field: dispatches   # above zero where Octopus plans to charge in this half-hour
    fallback: 0         # an old plan, or none, is no planned charging
```

* **The plan is read for now**: the half-hour now, not its furthest point ahead, and a plan reads it
  ahead at each step as it reads a published rate.
* **How old it is** is how long since the plan was last collected, because each collection writes
  it a day ahead and the point for now was written before now. Its `max_age` is two hours unless
  the input, or the `octopus` section, says otherwise; Octopus's class default suits consumption
  a day behind.
* **A plan is not a promise.** A car can charge in half-hours the last plan before them did not
  contain, and not in some it did. Use it where planned charging should only ever lower a cost,
  never as the only reason something runs.
* **Completed dispatches arrive about an hour after they end**, so they say what was charged, not
  what is charging now; a plan reads them ahead only through a `fallback`. For charging now, the
  zappi's `che` with `difference: true` (below) is the signal.

Reporting a change
------------------

`difference: true` makes an input report its field's newest value minus the one before it,
with the sign kept. A cumulative counter only means something as a change: energy delivered,
energy exported, litres pumped, the number of times a door has opened.

```yaml
inputs:
  charging:
    source: zappi
    field: che        # energy delivered this charging session
    difference: true  # above zero while a car is charging
```

A zappi's `che` rising means a car is charging now, which on some tariffs makes the half-hour
cheap; no single collected zappi field says that on its own. A pump's litre count rising means
it is running, and a door counter rising means somebody came in.

* **The sign is kept.** This is InfluxQL's `difference()`, not `non_negative_difference()`.
  A counter that restarts reads negative for one cycle, which a rule testing `> 0` treats as
  not rising, so no special handling is needed. A value that is not a counter, such as a
  temperature, reads negative while it falls, which is useful in its own right.
* **It is a difference, not a rate.** Its size depends on the gap between the two points, and
  that gap varies: a control's live fetch writes its value back between the collector's own
  writes. Write rules that test its sign, `charging > 0`, rather than its size.
* **Only the newest point is held to `max_age`.** The one before it is used however old it is,
  so the first run of a pump that last ran a week ago still reads as a rise.
* **After a live fetch** the difference is between the value the device gave and the newest
  stored point.
* **Fewer than two points** makes the input unreadable, exactly as no point at all does.

The clock
---------

`source: clock` is built in rather than collected: the local time in the control's own
`timezone`, as numbers, because a rule handles numbers only.

```yaml
inputs:
  time:
    source: clock
    field: minute_of_day   # 0 to 1439, midnight is 0, never 24
  weekday:
    source: clock
    field: day_of_week     # ISO 8601: 1 is Monday, 7 is Sunday
```

* `minute_of_day` is exact for every minute, and a window reads naturally in a rule:
  `time >= 23*60 + 30 or time < 5*60 + 30` for half past eleven until half past five.
  Decimal hours were not used because most minutes are not exact fractions of one (05:20 is
  5.333...), and separate hour and minute fields make a window clumsy to write.
* `day_of_week` changes at local midnight, so a weekend is `weekday >= 6`. There is no zero,
  because conventions disagree on whether day zero is Sunday or Monday.
* Both follow the wall clock through daylight saving exactly as `acting.period` does: the
  minutes in the hour the clocks skip do not occur that day, and those in the hour they repeat
  occur twice.

Any fixed schedule can be written this way - a cheap tariff window, quiet hours for a noisy
pump, a weekday-only timer for an office lamp - so it stays in the document rather than in
code. The clock needs no settings section and no entry in `sources:`, it is never stale, and
it takes no `max_age` or `instance`; a document giving either is refused.

The rule language
-----------------

These slots hold an expression:

| Slot | | May read `setpoint` |
| --- | --- | --- |
| `controls` | required | no |
| `pid.setpoint` | required | no |
| `pid.starting_output` | optional, and may be a plain number | yes |
| `output.max_level` | optional | no |
| `acting.when` | optional | no |
| `acting.period.also_when` | optional | no |
| `plan.lower`, `plan.upper`, `plan.cost`, `plan.penalty` | optional | no |

Rules are **parsed, never evaluated as code**. The grammar is arithmetic over numbers and
nothing else: no strings, no attribute access, no indexing, no assignment. There is no path
from a rule to an object, an import or the filesystem, because the language cannot express
one.

A rule may read the keys of `inputs` and `parameters`, and the model's numbers by the names
`model_constant`, `model_self`, `model_noise`, `model_device_<device>` and
`model_input_<input>`, and nothing else. A name nothing declares is refused when the document
is validated, not discovered at three in the morning.

The one exception is `setpoint`, which is the setpoint in force this cycle - the value
`pid.setpoint` produced, or the plan's where a plan set it - rather than a copy of the rule's
text, so a rule reading it follows the setpoint when the setpoint rule is edited. Only `pid.starting_output` can read it, because starting near the output the setpoint
needs is what it is for. `pid.setpoint` would be defined in terms of itself; `controls` would
make the error a function of the setpoint rather than a measurement; `output.max_level` would
be no cap, because the setpoint can rise to any value and a plan choosing the setpoint would be
moving its own limit, so write the cap against a parameter instead; and `acting.when` and
`acting.period.also_when` are decided before the setpoint is worked out. A plan's rules are
worked out at future steps, where the setpoint is what the plan decides. The name is reserved,
so an input or parameter called `setpoint` is refused.

| Function | |
| --- | --- |
| `abs` | 1 to 1 arguments |
| `clamp` | 3 to 3 arguments |
| `if` | 3 to 3 arguments |
| `max` | 2 or more arguments |
| `min` | 2 or more arguments |

Operators: `<=` `>=` `==` `!=` `<` `>` `+` `-` `*` `/`, and the keywords `and`, `not`, `or`.

Five things that are not obvious:

* **Truth is a number.** A comparison yields 1 or 0, `if` treats non-zero as true, and a
  gate acts while its rule evaluates non-zero. `and` and `or` return 1 or 0 rather than one
  of their operands, so a non-truth value cannot leak out of a gate into a sum.
* **`and`, `or` and `if` short-circuit**, so a rule can guard its own arithmetic:
  `divisor != 0 and total / divisor > 5` never divides by zero.
* **Comparisons do not chain.** Python reads `a < b < c` as a chain and C reads it as
  `(a < b) < c`. Both are defensible and they disagree, so it is refused and the message
  names the `and` form to write instead.
* **Precedence is Python's**: `or`, `and`, `not`, comparison, `+ -`, `* /`, unary minus.
* **A number may not run straight into a name.** Write `1 and 2`, not `1and 2`. The cost of
  making `1e` report a broken number literal rather than a stray identifier.

A rule is at most 2000 characters and 40 levels of nesting.
Both are far beyond any real rule; they exist because a rule arrives from an MCP client and
unbounded nesting exhausts the interpreter's stack, which escapes as a crash rather than as
a report about a bad rule.

When a control may act
----------------------

The `acting` section says when a control may act, and what its devices do when it may not.
Its three settings are separate because they answer different questions:

| Setting | When it applies |
| --- | --- |
| `acting.safe_state` | at startup, on failure, and at shutdown |
| `acting.period` | a daily window; its `end_state` applies when the window closes |
| `acting.when` | a rule gating actuation while everything else is running |

```yaml
acting:
  period:
    from: "23:30"
    to: "05:30"
    end_state: unenergised
  when: outside < 15
  safe_state: unenergised
```

Each is optional, and so is the section: a control with none of them acts whenever it is
enabled, and its safe state is `unenergised`.

The safe states are `unenergised`, `energised` and `leave_unchanged`.

`unenergised` is the default and switches every device the control owns off **by name**,
rather than meaning "the lowest stage" - so it does not depend on a zero stage having been
declared correctly.

`energised` is its mirror and switches them all on, named the same way. It is there because
the device is not necessarily a heater: for a circulation pump whose stopping lets a boiler
overheat, a valve held open by power, frost protection, or an extractor that must not stop,
off is the dangerous state and on is the safe one. **The consequence to weigh is that the
device then keeps drawing power with nothing supervising it** - the control is not running,
which is why its safe state applied - so it holds until somebody or something else
intervenes. That is the right trade for a pump and the wrong one for a heater, which is why
`unenergised` remains the default and this is opt-in.

`leave_unchanged` is the opt-out and means exactly that: the devices keep whatever state they
were in. **It also removes the startup assertion**, which is what would otherwise clear the
mess a crash left, so after a SIGKILL or a power cut the device stays where it was and
nothing will correct it. The right trade for a light you do not want going out because a
server rebooted, and the wrong one for a heater. **With a plan, the plan decides what the
devices are left at** when the control stops acting; see [Planning ahead](#planning-ahead).

All three apply to `acting.period.end_state` as well, so a control can hold a room at
temperature overnight and leave its pump running when the window closes.

**A number is a state too**, for controls with driven devices: a `safe_state` of 40 leaves a lamp
at 40%, and any switched device in the same control on, since a value above zero means on for
something that has only two of them. Zero means off for both. `unenergised` is 0 and false,
`energised` is 100 and true - and `energised` is refused for a device driven by something
without a full scale, such as a colour temperature, where 100 would be a nonsense rather than
a bright light; give the value outright instead.

**A control that starts outside its active period starts in its `end_state`, not its
`safe_state`.** The two answer different questions - `safe_state` is "something is wrong, or
nothing is known yet", `end_state` is "the control is deliberately not acting" - and a
process starting outside its window is the second. Without this a pump with
`safe_state: energised` and a window of 23:30 to 05:30, restarted at noon, would run all
afternoon in its failure state and nothing would correct it until the window had opened and
closed again. `acting.when` does not take part, because answering it needs a sensor read and
the whole point of the startup assertion is that it happens before anything is read; the
active period needs only the clock. On the way out the `safe_state` applies whatever the
clock says, because a process that is ending leaves nothing supervising the devices.

An active period is a wall-clock window in the control's own timezone, and it follows
daylight saving the way a wall clock does: a window inside the hour the clocks skip does not
happen that day, and one inside the hour they repeat happens twice.

**Quote the times.** YAML reads a colon-separated value with no leading zero as sexagesimal,
so an unquoted `23:35` is the number 1415 while `05:25` survives as the string it looks like.
Both are refused, and the error says so, but the rule is not one anyone should have to carry -
so quote every boundary and the question never arises.

A disabled control has no process. That is not the same as a running one held back by its
gate: a control asserts its safe state before its first cycle, so a disabled document that
was started would command its devices off - and `save_control` deliberately stores a document
clashing with a running control *disabled* rather than refusing it, so a disabled replacement
would switch off the live control's heater on arrival. Enabling one starts it without a
restart; disabling a running one stops it and puts its devices in their safe state.

A control actuates when `enabled` **and** inside the active period **and** `acting.when`
holds. Any falling edge applies the end state and holds the loop; any rising edge resumes it
without the integral jumping. A cycle that fails puts the devices in their `safe_state`, and
counts as acting for this: the next cycle that is not acting applies the end state again, so a
failure never leaves them in the safe state through time the control should be idle.

### Acting outside the active period

Every condition above narrows; `acting.period.also_when` is the one that widens. It is a rule,
and while it holds the control also acts outside its daily window, returning to its
`end_state` when it stops holding, exactly as it does when the window closes:

```yaml
acting:
  period:
    from: "23:30"
    to: "05:30"
    end_state: unenergised
    also_when: surplus > 0 or charging > 0   # spare solar power, or a car charging cheaply
```

A pool pump that runs overnight on a cheap tariff can also run whenever there is spare solar
power; a water heater can also heat while a car's charging makes the half-hour cheap.

* `acting.when` still applies to every cycle, extended or not.
* It sits inside `acting.period` because it widens that window, so a control without one
  cannot have it: `acting.period` needs its `from` and `to`.
* It is read only outside the window, which means a control that has it reads its inputs
  every cycle by day as well as by night. One without it reads nothing outside its window.
* A control that starts outside its window starts in its `end_state` without asking it, for
  the reason `acting.when` is not asked either; it acts from its first cycle that finds the
  rule holding, and the log says when it begins acting outside its window.
* A rule that cannot be evaluated - an input with no usable reading and no `fallback` - fails
  the cycle like any other, and the devices go to their `safe_state` for that cycle. The next
  cycle that finds the rule not holding returns them to the `end_state`. Give the inputs it
  reads a `fallback` that means "not now", and an outage keeps the control in its `end_state`
  throughout instead.

The stage ladder
----------------

Devices that can only be switched give a ladder of discrete levels, not a continuous output:
two independently switchable heaters, for example, give off, one, the other and both. The PID
produces a demand on the level scale, and the cycle window is split between the two stages
bracketing it: a demand of 1237 with rungs at 750 and 1500 spends 65% of the
window at 1500 and 35% at 750.

* Stages sort by declared `level`, and "the next stage up" is by level rather than list
  order.
* Among stages of equal level the earliest declared wins. Declaration order is how you say
  which element should do the steady-state work: with two heaters, the far one first, so the
  near one, sitting next to the sensor, only trims.
* **Every stage must assign every device the control owns.** A stage saying nothing about a
  device is not a stage turning it off, and this is refused - an operator reading the ladder
  would assume it was off, which is how a heater stays on.
* `level` must be a number. `true` would validate and then sort as 1, inserting a rung.
* `min_transition_seconds` protects hardware that objects to frequent switching - a relay, a
  compressor - rather than smoothing the loop, which is the PID's job. It is enforced per
  device, and only for devices that actually change between the two rungs.
* **It may be longer than `cycle_seconds`**, and the two are unrelated settings: how often the
  loop recomputes, and how often a given piece of hardware may be switched. A device still
  inside its minimum is held where it is, and the window is planned from the rungs that leave
  it there - so a fast loop can drive a responsive device while a slow one beside it is
  protected. The record of when each device last moved is kept in the state directory, one
  file per control, and survives a restart, because the supervisor restarts a control on every
  document edit and a guarantee that lapsed there would be no guarantee at all.
* **A safe state overrides it in both directions.** Going in, the safe state is commanded
  whatever the clock says. Coming out, the control may act immediately rather than waiting a
  full minimum - otherwise a heater forced off by a transient fault would sit there long after
  the fault had cleared, which is the setting protecting the hardware from the safety
  mechanism. The next ordinary command restores the normal rule.
* `max_level` caps the **ladder**, not the demand. Capping the demand still proportions
  between rungs above the cap; capping the ladder does not.

### A level is an output, not a position

`level` is how much the rung delivers, on whatever scale you choose, and the PID's demand is
on the same scale. It is not the rung's place in the list. A ladder written `0, 1, 2, 3` for
"off, small heater, large heater, both" says the large heater gives exactly twice the small
one, and the loop proportions between rungs on that assumption: if the heaters are really
750 W and 2000 W, a demand meant to be met by the small heater lands on the wrong mix. Use the
real figures - watts, or each device's share of the total - and the time-proportioning comes
out right.

The gains are in the same units, so changing the levels changes what `kp` and `ki` mean.
Multiply the levels by ten and multiply both gains by ten too, or the loop becomes ten times
gentler. See *Choosing the gains* below.

### How often a device switches

A switched device has no middle setting, so a demand between two rungs is met by spending part
of each cycle on each. With a device on at one rung and off at the other, that is one on and
one off per cycle: at a 300-second cycle, up to 24 changes an hour, for as long as the demand sits
between those two rungs. **That is the ladder working, not the loop hunting.**

`get_control_devices` shows which you have. A device with a high `changes_per_active_hour` and
an `on_share` between 0 and 1 is being time-proportioned; read `demand` from the history to
confirm it sits between two rungs that differ by that device.

Where that is more switching than the hardware or the household wants, three settings govern
it, and each trades something:

* **`cycle_seconds`** sets how many on-off pairs there are. Doubling it halves the switching,
  and doubles how long the device stays on or off at a stretch, so the reading swings further
  either side of the setpoint.
* **The device's `min_transition_seconds`** stops short bursts. Where either share of the cycle
  would be shorter than the minimum, the whole cycle goes to the nearer rung instead. With a
  60-second minimum on a 300-second cycle, a demand within a fifth of the gap from either rung
  holds that rung all cycle; a longer minimum widens that band, at the cost of the demand being
  met less closely within each cycle (the integral makes up the difference over several).
* **The order of the rungs.** Each step up the ladder should change as few devices as possible.
  Between a rung with only one device on and one with only the other on, every cycle switches
  *both*. Where that is the ladder you need, give the device you want left alone
  the longer `min_transition_seconds`, as the *Slow response* example does: it is then held
  while the other one trims, and the cycles are planned around it.

Three other mechanisms are sometimes suggested for this, and none is provided, for these
reasons:

* **A hysteresis band** around each rung, moving to a new rung only once the demand is well
  past it. The ladder does not move from rung to rung; it splits every cycle between the two
  rungs either side of the demand. Near a rung, `min_transition_seconds` already merges a short
  share into the nearer rung, which is the effect a band would have.
* **A separate output weight on each rung.** That is what `level` already is - see above.
* **Smoothing an input** before the PID sees it. It makes the demand steadier from cycle to
  cycle, but a demand between two rungs still switches the device twice a cycle, and the
  smoothing delays the reading the loop acts on, which costs stability. A noisy input is better
  met by `kd` staying at zero, and by an input that refreshes at least once a cycle.

Choosing the gains
------------------

`level` is a scale you choose - watts, percent, anything - and **the PID's gains are in that
scale per unit of input**. Get this wrong and the loop looks broken rather than mistuned: a
`kp` three orders of magnitude too small delivers nothing at any realistic error, and the
integral takes hours to make up the difference, which reads as a control that does not work.

The starting point is one division:

```
kp = top rung level / the error at which you want full output
```

For a ladder topping out at 1500 and full output three degrees below setpoint, `kp` is 500.
The shipped examples are all set this way, and each carries a `tuning` note saying which error
it was chosen for, so scaling one to your own plant is a matter of changing that number.

### Measure the plant before choosing the error

That leaves the question the division does not answer: *which* error should give full output?
It is not a preference, it is a property of your installation, and guessing it is how a lamp
ends up oscillating.

Measure it. Set the device to one value, wait for the reading to settle, set it to another,
and divide the change in reading by the change in output. That number - the **plant gain** -
is how far your reading moves per unit the loop commands.

What decides stability is `kp` times the plant gain. **Keep it well below 1.** At 1 the loop
answers each error with a correction that recreates it inverted, so instead of settling it
swings harder every cycle. This is not theoretical: a lamp tuned to a loop gain of 1.04
diverged within a quarter of an hour, having looked perfectly reasonable on paper.

One real room moved 14 to 21 lux per percent of lamp. The shipped `dimming` example asks for
full brightness 200 lux short of target, which is right for a lamp that changes the reading by
about that much at full, and twenty-five times too aggressive in that room. Neither number is
wrong; they describe different rooms.

Start below your estimate and raise it. Too low converges slowly, which you can see and live
with. Too high is neither.

Two things make a loop look overgeared when it is not. An input allowed to be much older than
`cycle_seconds` lets the loop command several times before seeing the effect of the first -
`--check-config` warns about that on the PID's own input. And a sensor that reports only when
its reading changes by some threshold, as Hue's light sensors do, leaves the loop steering
blind between reports. Detuning is the wrong answer to both.

### Further reading, and what does not transfer

Wikipedia's [PID controller](https://en.wikipedia.org/wiki/Proportional%E2%80%93integral%E2%80%93derivative_controller)
article is the best general starting point: its *Loop tuning* section has a table of what
increasing each of `kp`, `ki` and `kd` does to rise time, overshoot, settling time,
steady-state error and stability, which is the right mental model for deciding which one to
reach for. The [Ziegler-Nichols method](https://en.wikipedia.org/wiki/Ziegler%E2%80%93Nichols_method)
is the classic recipe and worth knowing by name.

Read both for *what each term does*, not for *which values to use here*. Three things do not
carry across:

* **Classic Ziegler-Nichols aims at quarter-amplitude decay**, which is deliberate
  oscillation. Its own article says the tuning "yields an aggressive gain and overshoot" and
  that "some applications wish to instead minimize or eliminate overshoot, and for these this
  method is inappropriate". A room and a lamp are both of those; if you use it, use the
  "no overshoot" variants it gives rather than the classic row.
* **Both methods start by driving the loop into sustained oscillation** to find the ultimate
  gain. That is a reasonable thing to do on a bench and a poor one in an occupied
  conservatory, and with a 300-second cycle it takes hours to find.
* **The literature assumes a continuous actuator and a fast fixed sample interval.** Here the
  output is a ladder of discrete rungs on a scale you chose, reached by time-proportioning
  across a window of 30 to 300 seconds, and the input may not refresh every cycle. A `kp`
  quoted anywhere else is not in the same units as yours until you have divided through by
  your own top rung.

The method in this section - measure the plant gain, keep `kp` times it well below 1, start
low - needs none of that and costs one deliberate change to the device.

`ki` then trims the residual offset that proportional action alone always leaves. It is
applied per second, so a useful starting value is roughly `kp / 3000` for a slow plant like a
room and more for something small and fast; the output limits follow the ladder, so it cannot
wind up beyond what the devices can deliver. `kd` is usually best left at zero, because a
temperature or light reading is noisy and differentiating noise amplifies it.

Switched devices and driven ones
--------------------------------

A device with no `parameter` is switched on and off, and its stage entries are `true` or
`false`. A device that names one is **set to a value**, and its stage entries are numbers on
that parameter's own scale:

```yaml
devices:
  lamp: {source: hue, device: Office Lamp, parameter: brightness_pct}
output:
  stages:
  - {level: 0, set: {lamp: 0}}
  - {level: 1000, set: {lamp: 100}}
```

The reason the two behave differently is that a heater has no middle setting and a dimmer
does. A switched device is **time-proportioned**: the window is split between two rungs so
that it averages out at the demand. A driven device takes the value the ladder describes *at*
the demand and holds it for the whole window, because proportioning a dimmer would be flicker
rather than control. So the ladder is a set of rungs for one and a transfer curve for the
other, and one control can hold both, each driven by the method its own hardware supports.

`min_transition_seconds` means the same thing in both cases once you read it as "how often
this device may change": for a switch that is how often it may flip, and for a dimmer how
often it is adjusted. A driven device inside its minimum is commanded the value it already
has, and it never constrains how the window is split, because its value is the same in both
halves.

Which parameters exist is a property of the source. Hue drives `brightness_pct` and
`color_temp_k`; `--check-config` refuses a parameter the source does not know, and whether a
*particular* lamp is dimmable is checked against the bridge when the control first commands
it, where the error can name the device.

Worked examples
---------------

A complete document for each situation, and `get_control_schema` hands out all of
them. CI validates every one of them, so they are known to work rather than known to
have been checked once.

**Copy one whole rather than taking values from several.** These are templates, not
illustrations: every number in them is one you would actually run. Mixing them is how a
control ends up with a transition minimum that belonged to neither - which is a real
incident, not a hypothetical one.

### Normal

The usual case: devices that can be switched as often as the loop likes, and one
transition minimum covering all of them. Start here.

```yaml
name: conservatory
enabled: true
timezone: Europe/London
controls: inside
inputs:
  inside:
    source: hue
    field: temperature_conservatory
    instance: bridge1
    max_age: 300
  dew:
    source: openmeteo
    field: dew_point_2m
    max_age: 1800
  outside:
    source: openmeteo
    field: temperature_2m
    max_age: 1800
  grid_co2:
    source: carbonintensity
    field: intensity_actual
    max_age: 3600
parameters:
  target: 18.0
devices:
  heater_far:
    source: hue
    device: Conservatory heater far
  heater_near:
    source: hue
    device: Conservatory heater near
output:
  cycle_seconds: 300
  min_transition_seconds: 60
  max_level: if(grid_co2 > 300, 750, 2250)
  stages:
  - level: 0
    set:
      heater_far: false
      heater_near: false
  - level: 750
    set:
      heater_far: true
      heater_near: false
  - level: 1500
    set:
      heater_far: true
      heater_near: true
acting:
  period:
    from: '23:35'
    to: '05:25'
    end_state: unenergised
  when: outside < 15
  safe_state: unenergised
pid:
  setpoint: max(target, dew + 5)
  kp: 500.0
  ki: 0.15
  kd: 0.0
```

### Slow response

One device's effect takes longer to show up at the sensor than another's - a heater
across the room from it, or a larger load - so it should be held while the nearer one
trims. `heater_far` gets its own longer minimum, and that binds **only at the rungs
where `heater_far` itself changes**: at a demand between 0 and 750 the window collapses
onto one rung rather than switching it twice, while a demand between 750 and 1500 still
splits at `heater_near`'s own 60 seconds. That is the whole reason a per-device minimum
is worth having, and the only example here that carries one.

```yaml
name: conservatory_staged
enabled: true
timezone: Europe/London
controls: inside
inputs:
  inside:
    source: hue
    field: temperature_conservatory
    max_age: 300
  outside:
    source: openmeteo
    field: temperature_2m
    max_age: 1800
parameters:
  target: 18.0
devices:
  heater_far:
    source: hue
    device: Conservatory heater far
    min_transition_seconds: 120
  heater_near:
    source: hue
    device: Conservatory heater near
output:
  cycle_seconds: 300
  min_transition_seconds: 60
  stages:
  - level: 0
    set:
      heater_far: false
      heater_near: false
  - level: 750
    set:
      heater_far: true
      heater_near: false
  - level: 1500
    set:
      heater_far: true
      heater_near: true
acting:
  when: outside < 15
  safe_state: unenergised
pid:
  setpoint: target
  kp: 500.0
  ki: 0.15
  kd: 0.0
```

### Dimming

A device set to a value rather than switched. The lamp holds the brightness the ladder
describes at the demand, adjusted at most every 30 seconds. Worth knowing before tuning one:
a lamp driven by a sensor that can see the lamp is a feedback loop, so the sensor wants to be
reading the ambient you care about rather than the lamp itself.

```yaml
name: office_lamp
enabled: true
timezone: Europe/London
controls: brightness
inputs:
  brightness:
    source: hue
    field: light_level_office
    max_age: 30
parameters:
  target: 300.0
devices:
  lamp:
    source: hue
    device: Office Lamp
    parameter: brightness_pct
output:
  cycle_seconds: 30
  min_transition_seconds: 30
  stages:
  - level: 0
    set:
      lamp: 0
  - level: 1000
    set:
      lamp: 100
acting:
  safe_state: unenergised
pid:
  setpoint: target
  kp: 5.0
  ki: 0.02
  kd: 0.0
```

### Fast adjustment

A small thermal mass and a device with nothing to protect. The loop recomputes every
minute and the window splits as finely as ten seconds.

```yaml
name: propagator
enabled: true
timezone: Europe/London
controls: tray
inputs:
  tray:
    source: hue
    field: temperature_propagator
    max_age: 60
parameters:
  target: 21.0
devices:
  mat:
    source: hue
    device: Propagator mat
output:
  cycle_seconds: 60
  min_transition_seconds: 10
  stages:
  - level: 0
    set:
      mat: false
  - level: 1000
    set:
      mat: true
acting:
  safe_state: unenergised
pid:
  setpoint: target
  kp: 1000.0
  ki: 2.0
  kd: 0.0
```

### With a fallback

An input that only gates or shapes the control, with a value that errs safe when it cannot be
read. A grow lamp tops up daylight over a seed tray during the seedlings' day, but only while
the grid is reasonably clean. `grid` has a `fallback` of 300: if the carbon-intensity feed is
down, the control assumes a dirty grid, `acting.when` keeps the lamp off, and the cycle is not
a failure. `light`, the reading the loop steers on, has no fallback - the store refuses one
there - so if the sensor cannot be read the lamp goes to its safe state instead.

```yaml
name: grow_lamp
enabled: true
timezone: Europe/London
controls: light
inputs:
  light:
    source: hue
    field: light_level_seedlings
    max_age: 60
  grid:
    source: carbonintensity
    field: intensity_actual
    max_age: 3600
    fallback: 300
parameters:
  target: 2000.0
devices:
  lamp:
    source: hue
    device: Seedling lamp
    parameter: brightness_pct
output:
  cycle_seconds: 60
  min_transition_seconds: 60
  stages:
  - level: 0
    set:
      lamp: 0
  - level: 1000
    set:
      lamp: 100
acting:
  period:
    from: '06:00'
    to: '22:00'
    end_state: unenergised
  when: grid < 250
  safe_state: unenergised
pid:
  setpoint: target
  kp: 2.0
  ki: 0.01
  kd: 0.0
```

### With a plan

A workshop heater on a cheap overnight tariff, held above a floor from 23:30 to 08:00 though it
may only run until 05:30, so the plan heats before then to carry the room past it. The model
coefficients are placeholders for the ones `fit_control_model` gives for your own room, and
`outside` is read ahead from Open-Meteo's stored forecast where one is collected, its fallback
otherwise. See [Planning ahead](#planning-ahead).

```yaml
name: overnight_heater
enabled: true
timezone: Europe/London
controls: inside
inputs:
  inside:
    source: hue
    field: workshop_temperature
    max_age: 300
  outside:
    source: openmeteo
    field: temperature_2m
    max_age: 10800
    fallback: 5.0
  time:
    source: clock
    field: minute_of_day
parameters:
  floor: 8.0
devices:
  heater:
    source: hue
    device: Workshop heater
    power: 2.0
output:
  cycle_seconds: 300
  min_transition_seconds: 300
  stages:
  - level: 0
    set:
      heater: false
  - level: 1000
    set:
      heater: true
acting:
  period:
    from: '23:30'
    to: '05:30'
    end_state: unenergised
  safe_state: unenergised
model:
  constant: 0.0
  self: -0.9
  devices:
    heater: 1.2
  inputs:
    outside: 0.9
plan:
  lower: if(time >= 1410 or time < 480, floor, 0)
  cost: if(time >= 1410 or time < 330, 6.6, 36.3)
  horizon_hours: 24
pid:
  setpoint: floor
  kp: 500.0
  ki: 0.1
  kd: 0.0
```

Watching one run
----------------

A control says nothing during a healthy cycle, which is right for a service that runs for
months and wrong when you are tuning one. Run with `-v`, or set `loglevel: DEBUG`, and each
cycle records what it read, what it was chasing, what the PID asked for, and what the ladder
could actually give it:

```
input=16.000 setpoint=20.000 demand=400.0 (p=400.0 i=0.0 d=-0.0) plan=level 0 for 140s, level 750 for 160s
```

`held=` appears when a device is inside its `min_transition_seconds` and the window had to be
planned around it. That is the line worth knowing about, because a held device makes a control
look like it is doing the opposite of what it was told - a demand of 150 commanding level 750
for the whole window is correct when the far heater may not switch off yet, and inexplicable
without it.

Recording the PID history
-------------------------

The `-v` line above is gone as soon as it scrolls. To keep it, give the controls somewhere to
write in `settings.yaml`:

```yaml
controls:
  enabled: true
  db: "control_db"
```

The same `db` setting every source has, on either version of InfluxDB. Leave it out and nothing
is recorded; the service says so once at startup.

Every control then writes one point per cycle to the `control` measurement, tagged
`control=<name>`, stamped with the moment the cycle began:

| Field | What it is |
|---|---|
| `input` | the `controls` rule as evaluated this cycle |
| `setpoint` | where `planned` is true, where the plan wants the reading - see [How a plan drives the devices](#how-a-plan-drives-the-devices); otherwise the `pid.setpoint` rule as evaluated |
| `predicted` | where `planned` is true, the reading the plan intends by the end of the cycle |
| `demand` | the level asked of the ladder: where `planned` is true, the plan's first step's; otherwise what the PID asked for, `p + i + d`, limited to the ladder and any `max_level` |
| `p`, `i`, `d` | each term's share of `demand`. `i` is the integral, in levels. Only where the PID decided: absent where `planned` is true |
| `kp`, `ki`, `kd` | the gains in effect for the cycle; absent where `planned` is true, since none is |
| `delivered` | the level the devices were commanded to over the window |
| `state` | `active`, or `fail_safe` - see below |
| `planned` | a control with a plan: whether the plan decided this cycle's level (true) or the PID did (false) - see [Planning ahead](#planning-ahead) |
| `prediction_error` | a control with a plan and a model: how far the model, corrected by `model_bias`, missed - see [Judging whether it helps](#judging-whether-it-helps) |
| `model_bias` | a control with a plan and a model: how far the model is off the plant, in the reading's units per hour - see [When the model is off](#when-the-model-is-off) |
| `estimate` | where `planned` is true: where the plan took the reading to be - `input` filtered by `model.noise`, the same as `input` where the model has none - see [When the reading is noisy](#when-the-reading-is-noisy) |
| `backoff` | where `planned` is true and the plan has a `lower` or `upper`: how far the plan moves its limits in, in the reading's units, where a `lower` and `upper` are no closer than twice it; closer, they meet in the middle - see [When the reading is noisy](#when-the-reading-is-noisy) |
| `rule_setpoint` | where `planned` is true: what the `pid.setpoint` rule gave, which the PID would aim for were there no plan. Left out where `planned` is false, since `setpoint` is then the rule's |
| `shortfall` | where `planned` is true and the plan has a `lower` or `upper`: how far outside its limits, moved in by `backoff`, the plan expects the reading to go over its whole horizon, in the reading's units times hours; 0 where it expects to keep them |
| `shortfall_in` | where `shortfall` is above 0: how long from the cycle until the plan first expects the reading outside its limits, in seconds |
| `plan_cost` | where `planned` is true: what the plan expects to spend over its whole horizon, in whatever units `cost` prices; any penalty is apart |
| `plan_penalty` | where `planned` is true and the plan has a `penalty`: what the plan expects the penalty to come to over its whole horizon, in the same units |

**`delivered` is what was commanded, as a level.** For switched devices it is the rungs used,
weighted by how long each was held: level 0 for 140s then level 750 for 160s delivers 400. A
driven device is read off the ladder at the value it was set to, so a lamp at 40% on a 0 to
1000 ladder delivers 400, even though its window was planned on the level-0 rung. Where two
driven devices on one control are held at values that put the window at different places on
the ladder, the average of the two is recorded. It is what the devices were *told*;
whether they obeyed is for their own source's data to show.

**A held driven device shows only where it is what places the window.** Where the window is
split between two rungs, the switched devices are what move between them, and a lamp held at
its old value changes neither rung: `delivered` still reads the demand. One number cannot say
both where the switched devices put the window and where a held lamp would, so it says the
first.

**`state` is `active`** for a cycle that ran the loop, and **`fail_safe`** for a cycle inside
the active period, or outside it deciding whether `also_when` held, that could not - an input too old or unreadable, a rule that could not be
evaluated - and put the devices in their safe state instead. A `fail_safe` point carries
`state` alone, because none of the rest was worked out. It is recorded so that a dip in the
history is explained rather than read as the loop misbehaving. Not `held`, which already means
a device inside its `min_transition_seconds`.

**Nothing is written while a control is not acting**: disabled, outside its active period (and
not widened by `also_when`), or gated off by `acting.when`. Which of those it was can be read from the document, and points
while nothing is happening would say nothing.

**Recording never affects control.** Each control process writes its points to a buffer on disk
of its own and sends them from a separate thread, so a slow or unreachable InfluxDB delays neither
the devices nor the next cycle, and the points are sent once it is back - see the README on the
InfluxDB buffer.

### Each device's share

The same cycles also write one point per device to the `control_device` measurement, tagged
`control=<name>` and `device=<name>` as the document names it, and for a driven device
`parameter=<parameter>`, with the cycle's own timestamp:

| Field | What it is |
|---|---|
| `seconds` | the window's length |
| `on_seconds` | a switched device: how long it was commanded on |
| `value` | a driven device: the value it was commanded to, averaged over the window, on its `parameter`'s scale |
| `changes` | commands in the window that changed its state, counting the first against what it was last set to |
| `held` | whether its `min_transition_seconds` had not yet run out, so it was not allowed to change; with `changes` above 0 as well, the ladder had no rung that kept it still and moved it anyway |

This is what tuning the ladder needs and `delivered` folds away: which device did the work, how
often each switched, and whether a minimum kept one still. The devices' own sources show what
each ended up doing; this shows what the control decided. A `fail_safe` cycle writes no device
points, since the devices went to their safe state rather than to a plan.

`parameter` is a tag so that a device moved to another scale by an edit is a separate series,
rather than one averaged across two. Not written for a device whose name contains a line break,
which no InfluxDB tag can hold; the control logs that once and records the rest.

### Using it to tune

Plot `input` against `setpoint`, and below it `demand` split into `p`, `i` and `d`, with
`delivered` beside `demand`. The MCP server's `suggest_dashboard_panels` produces the queries
for source `controls`, one series per control. An assistant connected over MCP reads the same
history with `list_fields` and `query_history`, scoped to one control with `instance`, and
`list_fields` with `detail` gives it what each field means.

* **`p` swinging from side to side cycle after cycle**: `kp` is too high - see *Choosing the
  gains* above.
* **`i` creeping for an hour while `input` sits below `setpoint`**: `ki` is too low.
* **`i` pinned at the top of the ladder**: the devices cannot deliver what is asked. That is
  capacity, not tuning, and no gain fixes it.
* **`delivered` apart from `demand`**: the ladder could not do what was asked this window - a
  device held by `min_transition_seconds`, a window too short to split between two rungs, or
  a `max_level` cap. A held driven device shows here only where no switched device is moving
  in the same window.
* **Once `input` sits on `setpoint`, `i` is the level it takes to hold it there** under the
  conditions of the moment. Watch it across a few days and it shows how much that varies.
* **For the ladder rather than the gains**, `get_control_devices` over MCP summarises each
  device over a period: a switched one's share of active time on, a driven one's mean, lowest
  and highest value, and for each how many times it changed, how many times an hour, the
  share of cycles its minimum held it, and how many changes it was given while held. That last
  is the ladder moving a device its minimum said not to, because no rung kept it where it was:
  the stages do not describe a combination the devices keep ending up in. A heater beside the
  sensor doing all the work while the far one never comes on is a ladder whose equal-level
  rungs are in the wrong order; one
  changing many times an hour wants a longer `min_transition_seconds` or a longer
  `cycle_seconds` - see *How often a device switches* above for which, and what each costs;
  a driven value that sits at its highest is a device at the end of its range.
* **A step in `kp`, `ki` or `kd`** marks a retune. The gains are written on every point, so
  any window of the history says which tuning produced it.

What a control remembers
------------------------

Each control keeps a small file in the state directory - `transitions/<name>.json` - holding
what it had done when it last ran. Two halves, both there for the same reason: a restart
should not cost the control what it already knew. A control that plans also notes there what
its planner last did, which nothing in the control reads back: it is for `get_control_state`.

The **device half** records what each device was last commanded to and when, which is what
makes `min_transition_seconds` survive a restart. Without it, a heater switched off a second
before a service restart could be switched on again immediately, because the process that
knew about it had gone.

The **loop half** records the PID's integral. That is the part a slow plant spends a long
time earning, and rebuilding it from nothing is why a restarted control can sit short of its
target for many cycles having already learned the answer once. It is put back only when the stored
memory still describes the present, on two tests: the gains, ladder and cycle must be
unchanged, because an integral is in the output's units and means something else under a
different tuning; and it must be recent, within a few cycles, because a machine that has been
down long enough for the reading to have moved on should look at it rather than at what it
remembered. Failing either, the control starts afresh: from `pid.starting_output` where the
document has one, and from zero where it does not. The log says which happened.

A control with a `plan` keeps two more things here. On a planned cycle the loop half holds the
level the plan commanded, which is what the PID starts from if it takes over (see
[When no plan can be made](#when-no-plan-can-be-made)). And a **bias half** holds the plan's
estimate of how far its model is off the plant, which is kept far longer than the integral and
judged only on whether the model and the plant are the same - see
[When the model is off](#when-the-model-is-off).

The file is written whenever a device actually changes, and once per cycle for the loop
half. Deleting it costs nothing but the memory; the control rebuilds each half. A damaged file
costs no more than that: an entry the control cannot use is dropped on its own, and a key it
does not write, or a half that is not the shape it writes, is ignored with a warning in the
log.

The same memory survives a **momentary** failure within one run. A cycle that cannot read its
input falls to the safe state and stops actuating, and the loop is held; resuming keeps the
integral where the pause was short, and starts afresh where it was long. That distinction is
the difference between a single flaky reading, which must not cost the control what it knew,
and the end of an active period, after which the integral from the last window says nothing
about this one.

`get_control_state` over MCP reports the loop and device halves - the integral, its age,
whether it still matches the document, what the integral started from (`started_from`:
`resumed`, `plan`, `starting_output` or `zero`, with `starting_integral`), what each device was
last commanded to, and which devices are currently held by their `min_transition_seconds`. That
is the tool to reach for when an output moves against its input, because the integral is the
usual explanation and is invisible from the device side.  For a control with a plan, its
`plan` carries the bias half as `model_bias`: how far the model is off the plant `per_hour`, and
whether it `matches_document`, so a restart would keep it.  Where `controls.db` is set it also names where the
control's cycles are recorded, as a `source` and `instance` for `query_history`, so a caller
tuning the gains can read the loop over time rather than only as it stands, and names
`get_control_devices` for each device's share and `fit_control_model` for a model of the plant;
where it is not, it names that setting. For a
control with a `plan` it reports the planner too - see
[Tuning it with an assistant](#tuning-it-with-an-assistant).

Starting from a configured output
---------------------------------

A control with an active period is held between its windows, usually for far longer than the
30 minutes a hold may last and still be resumed, so it starts afresh each time its window opens.
Started from zero, its output is carried by the proportional term alone until the integral
builds up to what holding the setpoint takes, and on a slow plant that can be many cycles.
`pid.starting_output` gives it somewhere better to start.

For heating, added to the *Normal* example above, it reads:

```yaml
parameters:
  target: 18.0
  k_env: 60.0
pid:
  setpoint: max(target, dew + 5)
  kp: 500.0
  ki: 0.15
  kd: 0.0
  starting_output: k_env * (setpoint - outside)
```

At a setpoint of 18 and 5 degrees outside, that starts the integral at 780, just above the far
heater's rung, before the proportional term adds whatever the error asks for. `k_env` is a
figure for that example's plant, not yours - see below.

* **It is used only where nothing was carried in**: a fresh start, a stored integral that
  failed the age or document test above, or a resume after a hold longer than 30 minutes, such
  as the active period opening. A stored integral that passes its tests always wins, and a
  brief hold within a run keeps what the loop had.
* **A control with a plan runs its PID only on a cycle the plan cannot be made**, and then
  starts it from the level the plan last commanded where that was recent; `starting_output` is
  what it starts from only where there is no such level. See
  [When no plan can be made](#when-no-plan-can-be-made).
* **It is the integral, on the ladder's level scale**, so it is clamped to the ladder after any
  `max_level` cap, exactly as a resumed integral is. The proportional term is added on top as
  usual.
* **A plain number works** - `starting_output: 750` on the example above - and is the
  simplest place to begin.
* **Editing it keeps a stored integral.** It is not part of what a stored integral is checked
  against, because it matters only when there is no integral to keep.
* Absent, the loop starts from zero.

### Choosing a value

The number to aim for is in the control's own history. Once `input` has sat on `setpoint` long
enough to settle, the integral `i` is the output it takes to hold it there under the conditions
of the moment - see *Recording the PID history* above. Read `i` from a few such stretches with
`query_history`, at the `source` and `instance` that `get_control_state` names.

Where the output needed depends on something the control already reads, make it a rule over
that input: outside temperature for a heater, daylight for a lamp topping up a room's light.
For heating, the heat lost is roughly proportional to how much warmer inside is than outside,
so `k * (setpoint - outside)` follows the same shape, with `k` read off the history as
`i / (setpoint - outside)` at a settled moment. Where the control reads nothing that moves the
output it needs, a constant is the honest answer.

Start low. Too low costs settling time, which is what having no starting output costs; too high
overshoots the setpoint before the loop can take it back. `get_control_state` reports which
start a control actually used, and the log says so once each time it starts afresh.

Fitting a model of the plant
----------------------------

A control's recorded history says how its reading responds to its devices and to whatever else
moves it. The `fit_control_model` MCP tool reads that history and fits a model of it: numbers to
check a plant is predictable at all, to choose a `starting_output`, and to give a planner
something based on evidence rather than guesses. It needs `controls.db`, and it reads only: it
proposes a `model` section, and you approve it by putting it in the document yourself.

### The model

How fast the reading changes, in its own units per hour, with each name a key in the
document's `model` section:

```
rate = constant
     + self * reading
     + devices.<device> * output of that device     (one term per device)
     + inputs.<input> * value of that input         (one term per input fitted)
```

A rule reads these by the names they had before they had a section of their own:
`model_constant`, `model_self`, `model_noise`, `model_device_<device>` and
`model_input_<input>`. The model is its own section rather than part of `plan` because it
describes the plant rather than the planning, and a control without a plan can still use it,
as the `starting_output` below does.

* **A device's output** is the share of the cycle it was on, 0 to 1, for a switched device, and
  the value it was set to, on its `parameter`'s scale, for a driven one. So a device coefficient
  is how fast that device moves the reading at full output: positive where it raises the reading
  (a heater, a humidifier), negative where it lowers it (a cooler, a fridge's compressor, a
  dehumidifier). Nothing assumes which: the sign comes from the history.
* **`self`** is how the rate depends on the reading itself. Negative means the reading
  settles toward a balance, as a room drifts toward the temperature outside; the result's
  `time_constant_hours`, `-1 / self`, is roughly how long it takes to get most of the way
  there.
* **An input's coefficient** is its effect per unit. A loss toward the outside shows as a
  positive `inputs.outside` of about the same size as a negative `self`.
* **`constant`** is what is left over: heat from people, a fridge's own leak, an offset
  between two sensors.

One model per device rather than per rung, because a rung's level is a number on the author's
own scale, not a measure of effect: on a ladder of the far heater at 500, the near one at 750 and
both at 1000, the level is not proportional to the heat. The result's `rungs` adds the device
terms up for each rung instead, so the effect of each rung on the rate is there to read.

### Calling it

| Argument | What it is |
|---|---|
| `name` | the control |
| `start`, `end` | the period, `-14d` to `now` by default |
| `fields` | declared input names to fit terms for; by default every declared input except the clock and whatever `controls` reads |
| `extra_inputs` | name -> an input declaration (`source`, `field`, `instance`, `max_age`, `difference`) for a field the document does not declare |

**What it reads.** Every pair of consecutive cycles that both ran the loop (`state` `active`),
no further apart than one and a half times the first one's window, is one step. The reading at
each end gives the rate; `control_device` gives each device's output over the step; and each
input is read at the start of the step: the newest point at or before then, no older than the
input's `max_age`, its change from the point before for a `difference` input, and the clock in
the control's time zone. That is what the control saw, except for a forecast field: a cycle reads
the newest forecast, for a lead time ahead, while the fit reads the forecast stamped for the step
itself, which is the value a plan would use for it. A forecast input whose `max_age` is shorter
than the forecast's slot spacing therefore loses steps in a fit. A step missing any of that is
left out, and `skipped` says how many and why.

The reading `controls` gives is not a term: it is the reading being modelled. The clock is left out by default
because minute of day is a sawtooth that a straight-line term only fits by accident; name it in
`fields` to try it.

### What comes back

* **`model`**: the fitted model, as the control's `model` section should hold it, with `noise`
  where the sensor's noise could be measured.
* **`terms`**, one per term of the model: its `key` in that section, such as
  `model.devices.heater`; its `coefficient` and `standard_error`; its `typical_effect`,
  the coefficient times how much the term varied, in the reading's units per hour; its
  `holdout_error_without`, the one-step error below with the model refitted without it; and
  `evidence`, false where the coefficient is within two standard errors of zero.
* **`prediction`**, measured on the last quarter of the period, which the fit never saw:
  * `one_step_error` - the root mean square error, in the reading's units, of predicting each
    cycle's reading from the one before, with `one_step_error_no_change` for predicting no
    change at all;
  * `free_run_error` - the same, but predicting each unbroken run from its first reading alone,
    using the recorded outputs and inputs, with `free_run_error_no_change` and
    `longest_free_run_hours`. This is the planner's question - where will the reading be in a
    few hours - and the one to judge a model by: a one-step error is small on any slow plant.
* **`rungs`**, one per stage in declared order: its `level`, its devices' combined effect on the
  `rate`, and the level that rate suggests - `suggested_level`, with `order_differs` where the
  stage is declared below another that it measures above, or the other way about - or
  `no_suggestion` saying why there is none; and `indistinguishable_from`, the positions in
  `output.stages`, counted from 0, of any stage whose rate is within two standard errors of its
  own. Stages at one level have nothing else to tell them apart by.
* **`sensor_noise`**: the sensor's noise as a `standard_deviation`, in the reading's units, and
  the `pairs` of consecutive steps it was measured on; or, where it could not be measured, a
  `note` saying why, and `noise` is left out of `model`. See
  [When the reading is noisy](#when-the-reading-is-noisy).
* **`samples`**, **`skipped`**, **`inputs`**: how many steps were fitted and held out, why
  others were left out, and what each fitted input read.
* **`apply_with`**: `save_control`, where `controls.mcp_write` offers it.

### Reading it

* **A model worth using beats no change by a wide margin** in `free_run_error`. Where it does not,
  something that moves the reading is missing from the fit, or the plant does not behave
  linearly over the period.
* **A term with `evidence: false`** and a `holdout_error_without` no worse than `one_step_error`
  explains nothing: drop it and fit again.
* **Check the signs against the plant.** A heater with a negative coefficient, or an outside
  temperature that cools a room as it rises, is a fit to something else that moved with it -
  two devices switched together, a sunny afternoon that is also a warm one. Fit a period where
  they varied apart.
* **`suggested_level` maps the measured rates onto your own scale**, keeping the lowest and
  highest declared levels where they are: a stage whose rate is 70% of the way from the lowest
  stage's to the highest's is suggested 70% of the way between their levels. The PID and a plan
  both treat a level as how much a stage does, so levels far from these have the loop
  proportioning between stages on a false premise. `order_differs` means the order is wrong as
  well as the spacing: the near heater, say, declared above the far one and warming less. There is
  no suggestion for a stage with a device that has no `evidence`, and none at all where the ladder
  has one level, or a device on its lowest or highest stage has no evidence, or the rates of those
  two differ by no more than two standard errors, since a scale that is mostly noise suggests
  levels anywhere. Nothing is changed: edit the ladder if you agree.
* **Stages listed in each other's `indistinguishable_from`** do the same as far as the history
  can tell, such as two identical heaters each on alone. Neither is marked `order_differs`
  against the other, since the fit cannot order them, and different levels for them rest on
  nothing it measured. Declared at one level, only the earliest of them runs.
* **Plants change with the seasons.** Fit again from recent history rather than trusting last
  winter's numbers in summer.

### Examples

**A heated room**, with a heater, the outside temperature and solar radiation declared as
inputs, fitted against both:

```yaml
model:
  constant: 0.12
  self: -0.21        # settles toward balance in about five hours
  devices:
    heater: 1.6      # degrees an hour at full output
  inputs:
    outside: 0.19    # about -self: a loss toward the outside
    solar: 0.004     # degrees an hour per W/m2
```

The values also give a `starting_output` for an ordinary PID: holding the setpoint needs a rate
of zero, so the heater's share of the cycle is
`-(model_constant + model_self*setpoint + model_input_outside*outside) / model_device_heater`,
and on a one-device ladder whose top rung is level 1000, that share times 1000 is the level:

```yaml
pid:
  starting_output: -1000 * (model_constant + model_self*setpoint + model_input_outside*outside) / model_device_heater
```

**A fridge**, whose compressor lowers the reading, against the room temperature and a door
contact counter read as a `difference`, so a door opening in the cycle reads as one:

```yaml
model:
  constant: -0.3
  self: -0.08
  devices:
    compressor: -9.5    # negative: it cools
  inputs:
    room: 0.08
    door_opened: 0.6    # degrees an hour per opening
```

**A dehumidifier**, on a relative humidity reading, against the outside dew point named in
`extra_inputs` because the control does not declare it:

```yaml
model:
  constant: 1.1
  self: -0.05
  devices:
    dehumidifier: -4.0    # negative: it dries
  inputs:
    dew_outside: 0.4
```

The result notes that `dew_outside` is undeclared: declare it under `inputs` with that name
before anything uses its term.

### When it refuses

Rather than return numbers the history cannot support, it refuses and says what is missing:

* `controls.db` is not set, or the control recorded no cycles in the period;
* too few usable steps: ten for each term to fit on, plus a quarter of the period, at least ten,
  held back to measure the error on. The refusal says how many it needs, and why any steps were
  left out, since a longer period does not help where an input is too sparse for its `max_age`;
* a device or input that never varied, or moved in step with another, so its effect cannot be
  told apart from theirs - the refusal names it;
* an input with no history in the period;
* a device in the record that the document no longer has, a device recorded switched that is now
  driven or the other way round, one recorded on another `parameter` or on two, or a device the
  record holds no points for: what acted on the reading then is not what the document describes
  now, so choose a period after the edit;
* more than 100,000 points of any one series: choose a shorter period.

**Accepted limitations.** The model is first order and linear: a plant with a long delay, such
as underfloor heating, or one whose effect depends on the reading, fits less well, and the
prediction error says so. A device's output is its share of the cycle, not when in the cycle it
was on.

Planning ahead
--------------

A control holds its reading at a setpoint, and decides with its active period and rules when it
may act. That only sees the present. A plan looks ahead: from a fitted model of the plant, the
forecasts the installation stores and a cost you write, it works out the cheapest way to keep the
reading within limits over the next day or so, and **drives the devices itself**: each cycle the
level of its first step is what the devices are commanded to, through the same ladder, cap and
transition minimums as a PID's demand. The PID runs only on a cycle the plan cannot be made. See
[How a plan drives the devices](#how-a-plan-drives-the-devices).

It is opt-in per control, and a control without a `plan` section behaves exactly as before.

### A plan or the PID alone

**A plan suits keeping a reading within a limit at least cost**: a floor or ceiling rather than a
target, on a plant slow enough that acting ahead pays, and above all where the cost of running
varies - a tariff, grid carbon - or a window closes when the control may not act. It chooses
between devices by what each delivers for its draw, and holds the reading just inside the limit
rather than around a setpoint, so it draws less than a PID aimed far enough inside the limit to
stay there. It needs a fitted model that describes the plant, and forecasts of what the model
and rules read.

**The PID alone suits the rest**: holding a target rather than staying within a limit; a plant
with no model, or one that changes too much for a fit to keep up with; a device whose effect is
far from proportional to its output; and anything with nothing to plan for - one device, a flat
price, no window. It needs tuning instead.

**A plan rides its limit**, so anything it cannot foresee - a door left open, a bridge outage that
forces the devices off - costs time outside the limit. Where that matters, set the limit with the
margin you want, as you would set a PID's setpoint inside it.

```yaml
plan:
  lower: "if(time >= 1410 or time < 480, dew + dew_margin, 0)"   # hold above the dew point, 23:30 to 08:00
  upper: "max_temp"
  cost: "if(time >= 1410 or time < 330, 6.6, 36.3)"               # pence per kWh: a cheap overnight window
  step_minutes: 15
devices:
  heater1: {source: hue, device: Heater 1, power: 1.0}           # kW when on
  heater2: {source: hue, device: Heater 2, power: 1.5}
```

| Key | Required | What it is |
| --- | --- | --- |
| `lower`, `upper` | at least one of these or `penalty` | rules on the reading, worked out at every future step with that step's inputs: the plan keeps the reading at or above `lower` and at or below `upper` wherever the plant can. **One left out is no limit on that side**, not a default: without `upper` nothing stops the reading rising but the plant itself, and `output.max_level` or `acting.when` are where to cap a heater |
| `cost` | no | a rule worked out at every future step: the cost of drawing one unit of power for an hour. A price, a carbon intensity, a cheap window written with the clock, a negative figure for spare solar, or any mix. Absent, every step costs 1, so the plan keeps the limits drawing least |
| `penalty` | no | a rule on the reading, worked out at the reading the plan predicts for the end of every future step: what being there costs for an hour, in `cost`'s units, whatever the devices draw. See [Pricing the reading](#pricing-the-reading) |
| `step_minutes` | no | how long each planned step is; 15 where absent, and no shorter than `output.cycle_seconds` |
| `horizon_hours` | where nothing is forecast | a cap on how far ahead to plan, at least two steps; required only where the plan reads no input this installation forecasts |
| `bias_hours` | no | how quickly the plan corrects a model that is consistently off, in hours; the model's own time constant, 1 / \|`model.self`\|, where absent. See [When the model is off](#when-the-model-is-off) |

**Each device needs a `power`**, in whatever unit `cost` prices, and without a `cost` what the plan
keeps to a minimum: a number for a switched device, its draw when on, and for a driven one a table
of the values it is set to and what it draws at each, such as `{0: 0, 50: 0.018, 100: 0.04}`, read
in a straight line between them. A rung's draw, and the draw of the state the devices are left in
while the control may not act, is the sum of its devices'. A value outside a driven device's table
is refused rather than guessed.

**Where the devices are left unchanged while the control may not act** (`end_state`, or
`acting.safe_state` where there is no period, is `leave_unchanged`), a plan decides what they are left at. It
chooses the rung for the last step before the control stops acting knowing that rung runs on, at
its cost, until it acts again, so running a heater on through a night it cannot switch is weighed
against the reading it keeps. **Through that last step, and on the last cycle before the control
stops acting where the period ends between step boundaries, the control commands that rung**
rather than its first step's (a window written on the clock, such as an `acting.when` of `time < 1307`,
counts as known in advance too). A cap or a device's
`min_transition_seconds` still applies to that command. The rung is a whole one, or a mix only
where the stages it mixes differ just in driven devices, since a mix that switches a device is
time-shared within each cycle and is never what the devices are left at. The plan can do this only
where it knows in advance which steps those are, so `leave_unchanged` with a gate that reads the
input `controls` names is refused; a gate on the clock or a forecast is fine.

**It needs a model.** The plan steps the document's `model` section - `constant`, `self`,
`devices`, `inputs` and, where the fit gives one, `noise` - so fit one with `fit_control_model`
first and save the `model` it returns. Until then the control runs on its
PID, and saving it warns (`--check-config`, and the `warnings` in `save_control`'s result).

### Pricing the reading

**A limit is kept at any cost; a `penalty` is weighed against cost.** Where the plant can keep
`lower` and `upper`, the plan does, whatever it spends, so a floor that matters at hours the
control may not act, or a small miss far ahead, can buy full power for hours. A `penalty` says
what being at a reading is worth instead: a cost per hour, in the units `cost` prices, for the
reading the plan predicts at the end of each step. The plan then takes the least `cost` plus
`penalty` among the plans that keep any limits it also has.

```yaml
plan:
  cost: "if(time >= 1410 or time < 330, 6.6, 36.3)"            # pence per kWh
  penalty: "max(dew + dew_margin - inside, 0) * 20"            # 20p an hour per degree below
```

With 2.2 kW of heaters, an hour at full power at the dearer rate costs about 80p, so this plan runs
them then only where that saves more than four degree-hours below the dew point plus its margin,
and heats more freely in the cheap window. The exchange rate is yours to write: nothing in the
plan invents one.

* **It must read the input `controls` names**; one that does not is the same for every plan and
  changes nothing, and saving warns.
* **It is worked out at the reading the plan predicts**, as a cost that reads the reading is,
  so a plan with a penalty is worked out approximately (see the accepted limitations below).
* **A limit kept with it is still kept first.** Keep a hard `lower` or `upper` only where
  crossing it is never worth any price, and let the penalty price the rest.
* **It is recorded**: `plan_penalty` on each planned cycle, what the plan expects the penalty to
  come to over its horizon beside `plan_cost`, and `penalty` on each step of `control_plan`.

### How a plan drives the devices

**Each cycle the plan is made afresh from the reading now, and its first step's level is
commanded**: a rung, or a mix of two neighbouring rungs, time-shared within each cycle as a
demand between two rungs is. Planning again from the measured reading every cycle is the
feedback: a room colder than the last plan expected is planned from where it actually is.

**The first steps are a cycle each**, up to the first boundary at least a whole `step_minutes`
away, and then on the fixed boundaries: what runs now is chosen for the cycle it runs, not
committed for a whole step. Over a cycle a mix comes in twentieths, run lower rung first as the
window runs it, and the limits hold through the cycle as well as at its end.

**The plan only offers what the devices can do.** No mix is offered that a switched device's
`min_transition_seconds` would collapse onto one rung: with five-minute cycles and a heater that
may switch every ten minutes, no mix switches that heater. And the plan knows how long each
device must still hold, so it plans no switch the window would refuse, and weighs that switching
now rules out switching back for the next ten minutes. `output.max_level` is honoured at every
step.

**The reading the plan ends at counts**, at what it would cost to put back, so a plan does not
let the reading sag over its last steps for the next plan to pay for - except where the plan is
worked out approximately, as one with a `penalty` always is (see the accepted limitations below).

**The setpoint recorded on a planned cycle is where the plan wants the reading**, as
`pid.setpoint` is where the PID wants it: whether or not the devices can take it there now. That
they cannot is what `shortfall` says, and where the reading will get to is `predicted`. Each
step's target is the reading that would cost least to hold under that step's conditions: the
`penalty` on it plus the `cost` price times the least power that would hold it there, from the
model, its bias and the step's inputs. Readings inside the limits (moved in by `backoff`) come
first; of readings that cost the same, the lowest for a heater (the highest for a cooler), so a
room warm enough sits above its target rather than the target following the room. Readings out
of the devices' reach are costed as if they could reach them. A gate or `max_level` does not move
a step's target, nor a device held by its minimum: they limit what the control may do now, not
where it wants to be. They can only decide whether anything runs now, which is what chooses the
targets below.

**While the plan runs its devices, the setpoint is the most demanding target from now until it
next starts them again**: heat bought now is for the steps it runs over and those it coasts
through after. So the setpoint stands above the room while a heater runs, even where the heat is
for a colder or clearer hour ahead. While it runs nothing, the setpoint is the target for now.
The plan decides all its heat together and records no hour a run is for, so where it heats now
and tops up shortly before the hour that needs it, the setpoint during the first run stops at
the top-up and can read the target for now; during the top-up it reads the hour's.

So a heater with a floor and no penalty has its floor plus `backoff` as its setpoint, out of
reach or not, wherever the room settles unheated; with a penalty, it is where the penalty and the
cost of heating balance, such as the edge of a margin above the dew point. With nothing bounding
the readings that cost the same, as with no floor or penalty below where the room settles
unheated, it is the nearest of them to `estimate`, as it is where the devices push both ways.
Where the model's `self` is zero the room settles nowhere, every reading costs the same to hold,
and the limits and penalty alone choose. A `penalty` or negative price that rewards the reading
further and further out with no limit on that side has no cheapest reading: the setpoint is then
where the search stopped, and the log says so once, naming the fix.

**`predicted` is the reading the plan intends by the end of the cycle**: its own prediction, from
where it takes the reading to be (`estimate`) and the level it commands. It means the same thing
every cycle, so the next cycle's `input` can be read straight against it: a room whose `input`
keeps landing below the last `predicted` is cooling faster than the plan thinks. A room coasting
towards a floor of 7 from 11 has a `predicted` a little under 11, then a little under that, as the
plan expects it to fall, while its setpoint stays near 7.

**Beside it, what the plan expects over its whole horizon.** `shortfall` is how far outside its
limits it expects the reading to go, in reading-hours, and `shortfall_in` how long until that
first happens; `plan_cost` is what it expects to spend, and `plan_penalty` what it expects its
penalty to come to. A plan that expects a shortfall spends to make
it as small as it can, wherever in the horizon it falls, so a control heating a room that is
already warm, or running at full power for a miss hours away, shows it here. The log says when a
plan starts expecting a shortfall, and when it stops.

#### When the model is off

A model that is consistently wrong - a room that loses heat a fifth faster than its fit says -
would otherwise leave the reading sitting off its limit, because every plan would expect heat
the devices do not deliver. **The plan corrects it with a bias estimate**: each cycle's
`prediction_error` is turned into the rate that would have explained it, and folded into an
estimate added to `model.constant` for planning and for the next prediction. A persistent error
moves the estimate; noise mostly does not. It is recorded each cycle as `model_bias`.

* **How quickly** is `plan.bias_hours`, and the model's own time constant, 1 / |`model.self`|,
  where it is absent, so a plant that settles in minutes corrects in minutes and one that
  settles over hours over hours. A plant with no time constant (`model.self` zero or above)
  takes an hour.
* **It never passes what every device at full output could move the reading by**, either way. A
  bias that large means the model no longer describes the plant, and wants refitting rather
  than correcting.
* **It is kept while the control is not acting**, through the day between two nights or an
  `also_when` stretch, and across a restart however long ago it was learned: it describes how
  this plant differs from its model, which mostly holds from one night to the next, and a stale
  one only nudges a plan that still starts from the measured reading. It is not learned while
  the control is not acting, since the devices may then be in a state it did not choose.
* **It starts again from zero only where the model or the plant's description changes**: the
  model's coefficients, the devices, what the model's inputs read, `controls` and any input or
  parameter it names, or the ladder. An edit to the gains, `pid.setpoint`,
  `pid.starting_output`, the plan's limits, cost, step, horizon or `bias_hours`, any other
  parameter (such as the `floor` a limit reads), any other input (such as one only a limit or
  `acting` reads, added, removed or changed), a device's `power`, `output.max_level`,
  `output.cycle_seconds` or anything in `acting` keeps it. The log says when it starts again
  from zero, and when it is resumed.

A `model_bias` that is large, or keeps drifting one way, is the sign to refit with
`fit_control_model`: the bias corrects a model, it does not replace one.

#### When the reading is noisy

A plan made from a reading that reads high heats too little, and one that keeps its limit exactly
then misses it. **Where the model has a `noise`, the plan starts from the reading filtered
by what the model predicted of it**, recorded as `estimate`. `model.noise` is the variance of the
sensor's reading, in its units squared: `fit_control_model` measures it, given enough
consecutive cycles, and says in `sensor_noise` how many it needs when it could not. Without one the plan uses the
reading as it is.

**The limits are moved in for what is still uncertain**, recorded as `backoff`: for the noise,
and for any miss the bias has not yet absorbed where the plant is doing worse than the model - a
room losing heat faster than its model says, before the bias catches up. For more margin than
that, set a more cautious limit. A `lower` and `upper` closer together than twice `backoff` meet
in the middle instead.

#### When no plan can be made

**No plan never means no control.** On a cycle the plan cannot be made - no usable model, no
stored forecast reaching far enough, InfluxDB unreachable for the forecasts, or planning not
finishing in time - the PID drives the devices towards `pid.setpoint`, exactly as for a control
without a plan, and `planned` is recorded false. The log says why once, and says again when
planning resumes.

**`pid.setpoint` and `plan.lower`/`upper` are separate on purpose.** They serve different
controllers at different times: the plan keeps its limits on every cycle it can be made, and the
PID aims for its setpoint on the cycles it cannot. Similar but separate values are expected, and
the gains tune only the PID.

**The PID takes over from where the plan had the devices.** On a planned cycle the PID is not
stepped, and is held at the level the plan commanded. Where the next cycle cannot plan, the PID's
integral starts from that level, so the devices carry on as they were rather than starting from
zero or from `pid.starting_output`, and the log says the PID took over from its plan;
`get_control_state` reports `started_from` `plan`. Where the plan last commanded longer ago than
a hold may be resumed from (see [Starting from a configured output](#starting-from-a-configured-output)),
the PID starts as it would without a plan. When planning resumes, the plan simply takes the
devices back.

**A restart is as transparent as it is for the PID.** The plan itself carries nothing from one
cycle to the next, the bias estimate is kept as above, and the level the plan last commanded is
kept with the loop's memory, so a PID taking over just after a restart starts from it too. As for
every control, a process that starts puts its devices in their safe state before its first cycle.

### Limits, and when they apply

The plan puts keeping its limits before cost: of the plans that keep the reading within them,
it takes the cheapest, and where none can, the one that strays least. That makes a limit a
limit, but it also means **a limit that applies at times the control can never act** is chased
at any cost. A dew-point floor written as plain `dew + dew_margin` applies all day, while a
heater with a night-time active period can only act at night; the room drifts below the floor
by day whatever happens, and the plan heats flat out all night to make that drift a little
smaller. Write the limit for the hours it matters, with a [clock](#the-clock) input, as the
example does: held from 23:30 to 08:00, the plan heats just enough before 05:30 to carry the
room to 08:00. Saving a control warns where a limit reads no clock and its active period cannot
widen.

Limits can follow forecasts. `dew + dew_margin` at 03:00 is worked out with the dew point
forecast for 03:00, so the floor rises where the dew point is forecast to.

### Other kinds of plant

Nothing in a plan assumes heating. A device raises or lowers the reading according to the sign
of its fitted term, and a limit may be a floor, a ceiling or both.

A fridge or cold store kept below a ceiling, run hardest when there is spare solar power:

```yaml
plan:
  upper: "4"
  cost: "if(solar_surplus > 0.5, -1, 30)"   # spare power is better used than exported
devices:
  compressor: {source: hue, device: Compressor, power: 0.15}
```

A greenhouse held in a band by a dehumidifier, charged by grid carbon intensity:

```yaml
plan:
  lower: "60"
  upper: "80"                                # relative humidity, %
  cost: "grid"                               # gCO2/kWh, from carbonintensity's intensity_actual
devices:
  dehumidifier: {source: hue, device: Dehumidifier, power: 0.3}
```

### Where each future step's inputs come from

Every input the plan reads at a future step - the model's inputs, and what `lower`, `upper`,
`cost`, `penalty`, `acting.when`, `acting.period.also_when` and `output.max_level` read - takes one of:

* **a stored forecast of its field**, from the shortest collected lead time whose series reaches
  the step. An input on `temperature_2m` takes the stored `temperature_2m_forecast_<N>h` series;
  one on carbonintensity's `intensity_actual` takes `intensity_forecast_<N>h`. An input that
  names a forecast field itself is a look-ahead, and takes the freshest forecast for that far
  past each step;
* **a published value of its field**, where its source publishes values ahead and the
  installation collects them: an input on octopus's `unit_rate_p_per_kwh` takes the rate stored
  for each step's half-hour with `octopus.rates_ahead` on, and one on `dispatches` or
  `energy_added_kwh` the latest plan's value for it with `octopus.charging_slots` on. Recorded as
  `published`;
* **the clock**, exactly;
* **its `fallback`**, for any other input. A signal seen now, such as a car charging, so counts up
  to the first boundary and no further.

An input the plan reads ahead with none of these is refused when the control is saved, and
that includes one only the gate reads. A heater that also runs while a car charges, because the
tariff is cheap then, plans with the charging signal as seen now and as not charging after it:

```yaml
inputs:
  charging:
    source: zappi
    field: che
    difference: true
    fallback: 0            # needed: there is no forecast of it, and also_when is read ahead
acting:
  period:
    from: "23:30"
    to: "05:30"
    end_state: unenergised
    also_when: charging > 0
plan:
  lower: if(time >= 1410 or time < 330, floor, 0)   # held while the control may act
```

An input with `difference: true` whose field is forecast takes the forecast's change over the
source's collection `interval`, which is how far apart its own points are. The input `controls`
names is neither: the plan predicts it.

A slot the collector missed, from a failed fetch, is taken from a longer lead time that covers
it, or where none does, read across between the slots either side, so a missed fetch or two does
not cost the plan. A longer outage leaves no plan until the forecasts are stored again.

The steps up to the first boundary are the present, and take this cycle's readings, as one step
running to that boundary would. Nothing is fetched: a plan is made only from what is stored, so
everything it was made from is in the history.

**How far ahead it plans** is as far as those forecasts reach: the soonest end among the forecast
inputs it reads, from what is stored rather than what is configured. Collect a lead time as long
as the horizon you want - `forecast_hours: [3, 8, 24]` plans a day ahead - and shorter ones as
well, because each step takes the shortest lead that reaches it, which is the freshest forecast
for that step. Published values reach only as far as they are published, which for Octopus's
rates can be well short of a day, so a plan reading them looks no further ahead than that,
whatever the weather forecast reaches. A collector that has stopped shortens the horizon,
and one stopped long enough leaves no plan at all.

**Choosing a step.** What runs now is chosen a cycle at a time whatever the step. Further ahead the
limits are held at each step's end and the devices choose once per step, so a step should be short
enough that the reading cannot leave the limits and come back within one - a fraction of the plant's
time constant, `-1 / model.self` hours - and no longer than the price changes: a half-hourly tariff
wants steps of 30 minutes or shorter. Each step is predicted exactly from the model, so a long step
is coarse but never unstable. Those steps start on fixed boundaries of the step length, so each
cycle's plan lands on the same times as the last. Planning time grows with the number of steps, and
a plan that does not finish within a quarter of the cycle is not used: see [When there is no
plan](#when-there-is-no-plan).

### The gate, the cap and the controlled reading

A plan honours everything the control does in the present, at every step ahead: the active
period, `acting.period.also_when`, `acting.when` and `output.max_level`. A cap on grid carbon read
from its stored forecast removes the rungs above it at the steps where the grid is forecast dirty,
and the plan heats earlier, while it is clean, to make up for it.

**A rule may read the reading the control steers on.** At a future step there is no stored value
of it: the plan predicts it. So a gate, a cap or a cost that reads the input `controls` names is
worked out at every reading the plan considers, and the plan knows, say, that with an
`acting.when` of `inside < 25` the heaters stop once it has heated the room to 25. That input needs no
forecast and no fallback. These are refused when the control is saved:

* a `plan.lower` or `plan.upper` that reads it - the plan keeps the reading within its limits by
  predicting it, so a limit is a rule on everything else;
* where `controls` combines several inputs, such as an average of two sensors, any rule the plan
  works out ahead that reads one of them - the plan predicts the reading, not the inputs it is
  made of;
* a `model.inputs` term for it - the plan has no future value to give the term, and the
  model's own term for the reading is `model.self`;
* devices left unchanged (`leave_unchanged`) where `acting.when` or `acting.period.also_when`
  reads it - see [Planning ahead](#planning-ahead).

### When there is no plan

The control runs on its `pid.setpoint` rule, exactly as one without a plan, and records
`planned` false, wherever no plan can be made this cycle. Among the reasons:

* there is no usable model;
* the stored forecasts are too short to measure, end before now, reach too little for a whole
  step, or miss a step by more than a short gap;
* InfluxDB cannot be read for them;
* a rule cannot be worked out at a future step, or the model predicts something that is not a
  number;
* the readings that can keep the limits, or the cost of what follows from them, break into too
  many separate ranges to follow, which takes a gate or cap that switches back and forth with the
  reading;
* reading the forecasts and planning together take more than a quarter of the cycle.

Why goes to the log, said once when planning stops, again if the reason changes, and once when
it resumes - not every cycle. `get_control_state` reports the current reason too.

### Judging whether it helps

* **`model_bias`** on the `control` measurement is how far the model is off the plant, as the
  plan corrects it. Near zero means the model describes the plant; large, or drifting steadily one
  way, means it needs refitting, which is a `fit_control_model` over a recent period.
* **`prediction_error`** is what the bias has not yet explained: the reading minus what the
  corrected model expected it to be a cycle on, from the last reading and what the devices were
  actually told to do. It should hover around zero; a step in it is something the model does not
  know about, such as a door left open.
* **`estimate`** and **`backoff`**, on a planned cycle, are where the plan took the reading to be
  and how far it moves its limits in, the latter only where it has a `lower` or `upper`: see [When
  the reading is noisy](#when-the-reading-is-noisy).
* **`planned`** says which cycles the plan decided. A control often false is not planning, and
  `get_control_state` says why. A plan that runs out of time is logged at ERROR, and one taking
  three quarters of its time at WARNING, each saying how long reading the forecasts and planning
  took and what to look at: InfluxDB where the reads took most of it, and otherwise the plan's
  size, since a shorter `horizon_hours` or a longer `step_minutes` plans faster.
* **`rule_setpoint`**, beside `setpoint` on a planned cycle, is what the `pid.setpoint` rule would
  set. Graphed together they show where the plan's target departs from what the PID would aim
  for; whether the plan helped is in the two points below.
* **`shortfall`**, **`shortfall_in`**, **`plan_cost`** and **`plan_penalty`** say what the plan expected over its
  horizon each cycle: a cycle that heats a room already within its limits usually has a
  `shortfall` above 0, and `shortfall_in` says how far ahead the miss it is spending against lies.
* **`control_plan`** holds the plan, one point per step on a boundary at the time it is for: the expected
  `reading`, the `lower` and `upper` limits, the `price`, any `penalty`, the `rung` and its `power`, whether the
  control may act, and each input it read ahead as `input_<name>` with where it came from in
  `from_<name>`. Graph `reading` against the control's `input` to see the plan and what
  happened; a past slot holds the last plan made for it. See [UNITS.md](UNITS.md). Over MCP it is
  the source `controls_plan`.
* **What it cost** is each device's on-time from `control_device` times its `power` times the
  price at the time, on nights with a plan and nights without one alike. Compare those, and how
  long the reading spent outside the limits, before and after.

**What it can run at a step.** Each rung, and mixes of two neighbouring rungs, each held for a
share of the step, as the controller time-proportions between them, so a plan can say how hard to
run as well as which rungs. Planning time grows with the options: each rung, and for each pair of
neighbours one mix per share the planner offers - twentieths over a cycle, quarters further ahead.

**Accepted limitations.** Mixes come in fixed shares rather than any share. Where the limits
cannot be kept from the reading now, `cost` reads the input `controls` names, or there is a
`penalty`, the plan is worked out approximately - within about one step's price of the cheapest -
knows the devices' minimums only for its first step, and puts no value on the reading it ends its
horizon at, so its last steps may let the reading sag where only the next plan would pay for it. A rule
on the controlled reading whose answer changes back and forth within a narrow range of readings
can have that range missed. The model is
first order and linear, and a plan is only as good as it and the forecasts.

### Tuning it with an assistant

An assistant connected over MCP can tune a plan without reading the service log or the
database directly:

1. **`get_control_state`** - its `plan` says whether the plan is driving the devices (`planning`) and,
   where it did not, the `reason`, `since` when, when it `last_planned_at`, how far ahead that
   plan `reaches`, and whether the report `matches_document`. It is written each cycle the
   control acts, so its `age_seconds` grows outside the active period. Its `model_bias` says
   how far the model is off the plant; one that is large, or keeps drifting one way, is the
   sign to refit.
2. **`fit_control_model`**, offered where `controls.db` is set - where there is no usable model,
   or `prediction_error` drifts, fit one from the recorded cycles. Its `model` is the document's `model` section, and its
   `rungs` give each stage's measured rate and the level it suggests.
3. **`save_control`**, offered with `controls.mcp_write` - write the model, or a changed
   ladder or limits. The control
   restarts on the new document; nothing is applied without it.
4. **`query_history`** - on the `controls` source for `planned`, `setpoint`, `predicted`,
   `rule_setpoint` and `prediction_error`, and on `controls_plan` for what the plan then intended.

What is checked, and when
-------------------------

`--check-config` validates every stored control and reports **all** of their problems at
once, not the first, because fixing one typo per run is not a review. It checks three things:

* **the shape** - unknown keys at any level, missing or empty required sections, a stage
  that omits a device, a device referenced by no stage;
* **the rules** - every slot parses, and every name it reads is declared;
* **the sources** - every source named is one this build collects from, is enabled in
  `sources:`, has a settings section on this machine, and, in `devices`, can actually switch
  a device on and off;
* **the plan** - a limit to keep, a step no shorter than a cycle, a `power` for every device
  covering every value it is set to, devices left unchanged while the control may not act only
  where whether it acts does not read the controlled reading, and a forecast, the clock or a
  fallback for every input it reads ahead.

Left to a control's startup: whether the device exists on the bridge, and whether it has a
capability a stage asks for. Those need the far end, and they fail that control only.

Reading them over MCP
---------------------

With `controls.enabled` and the MCP server both on, the read-only tools appear:
`list_controls` (names, enabled, devices, cycle length, and whether each process is running),
`get_control` (one document as stored), `get_control_state` (what a running control has since
worked out), `get_control_devices` (each device's share of a period, from the recorded
history), `fit_control_model` (a model of the plant, fitted from the recorded history - see
*Fitting a model of the plant*) and `get_control_schema` (this format). The two that read the
history are offered only where `controls.db` is set. The read tools also list the history
itself as the source `controls`, and the plans of controls that plan as `controls_plan`, read
with `query_history` over the period wanted; `get_current_state` refuses `controls_plan`, whose
newest points are in the future.
They are not behind any write flag: a control document holds no secrets, and being able to
ask what is being controlled and whether it is running should not require granting the
ability to change it.

Add `controls.mcp_write` and three more appear: `save_control` (create or replace a document,
validated before anything is written), `set_control_enabled` (turn one on or off without
changing anything else in it) and `delete_control`. Each takes effect without restarting the service. With the
flag off, those three are not registered at all rather than present and refusing, and
`get_control_schema` says so and names the setting - so an assistant can tell "this install
has not enabled writing" from "this build cannot", and tell you which.

With the subsystem switched off they are not registered at all, so a connected model does not
see tools it cannot use.

Updating from the 7.0 layout
----------------------------

7.1 grouped a document's keys by what they belong to. Three things moved: the controlled
reading out of `pid`, the fitted model out of `parameters`, and the three settings saying when
a control may act into `acting`. Nothing else changed, and nothing about what a control does.

| 7.0 location | Now |
| --- | --- |
| `pid.input` | `controls` |
| `parameters.model_constant` | `model.constant` |
| `parameters.model_self` | `model.self` |
| `parameters.model_noise` | `model.noise` |
| `parameters.model_device_<device>` | `model.devices.<device>` |
| `parameters.model_input_<input>` | `model.inputs.<input>` |
| `active_period` | `acting.period` |
| `enable_when` | `acting.when` |
| `safe_state` | `acting.safe_state` |

**A 7.0 document keeps working as it is.** Each moved key is read from its new location where it
is there, and otherwise from its old one, and the control runs exactly as it did. A key found
only at its old location is reported once each time the control starts, at WARNING, and by
`--check-config`, naming both locations:

```
control 'room_heating': pid.input was read from where a 7.0 document put it; move it to controls
```

**A key at both locations takes the new one**, and the old is reported as ignored, so an edit
made to the old copy is not lost without a word. Remove the old one.

A rule that reads the model keeps working without being rewritten: `model_constant`,
`model_device_heater` and the rest are still the names a rule reads the model by. A parameter of
your own whose name merely starts with `model_`, such as `model_year`, stays a parameter.

**What a control remembers starts afresh once, at the upgrade to 7.1.** Its integral, its plan's
bias estimate and its plan report are matched against the document as it loads, and that changed
shape with 7.1, so the integral starts again, the bias is re-learned, and the report says it does
not match the document until the next planned cycle. A control with a `pid.starting_output`
starts close to where it was anyway. After that,
converting a document keeps them, since both layouts load the same, and an edit that kept them
before still keeps them.

### Converting a document

**By hand**, move each key using the table, and the warnings stop. The same control before and
after, every key not shown unchanged:

```yaml
# 7.0
parameters:
  dew_margin: 2
  model_constant: 3.9
  model_self: -0.79
  model_device_heater1: 1.79
  model_input_outside: 0.46
pid:
  input: inside
  setpoint: dew + dew_margin
  kp: 1
  ki: 0.0002
  kd: 0
active_period:
  from: "23:30"
  to: "05:30"
  end_state: unenergised
enable_when: outside < 12
safe_state: unenergised
```

```yaml
# now
controls: inside
parameters:
  dew_margin: 2
acting:
  period:
    from: "23:30"
    to: "05:30"
    end_state: unenergised
  when: outside < 12
  safe_state: unenergised
model:
  constant: 3.9
  self: -0.79
  devices:
    heater1: 1.79
  inputs:
    outside: 0.46
pid:
  setpoint: dew + dew_margin
  kp: 1
  ki: 0.0002
  kd: 0
```

**Over MCP**, read the control with `get_control` and save it back unchanged with
`save_control`. `get_control` returns the document as stored, with `warnings` naming each key
still at its 7.0 location.

**Any document saved over MCP is stored in the current layout**, whatever layout it was sent
in, by `save_control` and by `set_control_enabled` alike: the stored file then differs from what
was sent, its meaning does not, and the result's `warnings` lists each key that was moved. The
keys are written in the order this guide describes them in. Nothing is lost by the rewrite:
`save_control` already takes the document as parsed data and writes it back out, so a document
saved over MCP never kept its comments. Nor does one enabled or disabled with
`set_control_enabled`, which rewrites the whole file to change that one key: a hand-written
document loses its comments the first time it is switched over MCP.

