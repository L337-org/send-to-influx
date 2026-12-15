"""Storage and structural validation for control configurations.

A control is a closed loop that holds something at a target by actuating a device: a
conservatory at a temperature, a room at a brightness. Each one is a YAML document, one
file per control, under the installation's state directory rather than ``/etc``, because
these are created and edited by the running service (and by an MCP client on its behalf)
rather than by an admin with a text editor.

This module owns where those documents live, how they are read and written, and whether
their *shape* is right. It deliberately does not understand rule expressions: the strings
in ``setpoint``, ``acting.when`` and the rest are checked to be strings here and parsed
elsewhere, so that a syntax error in a rule and a missing key are reported by the code
that actually knows about each.
"""

__author__ = "Gavin Lucas"
__copyright__ = "Copyright (C) 2026 Gavin Lucas"
__license__ = "MIT"

import logging
import math
import os
import re
import stat
import tempfile
from dataclasses import dataclass
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import yaml
from johomu.exceptions import ConfigError
from johomu.general import render_external, render_values, resolve_state_dir

# Where control documents live inside the state directory.
CONTROL_DIR_NAME = "controls"

# The cycle window a control uses when its document does not say. Homed here, with the
# document format, because three readers need it - the loop, the process and the
# supervisor's stall threshold - and they disagreed: two defaulted to 900 and the
# controller left it None, so a document that passed --check-config raised ConfigError on
# its first cycle. A default with three spellings is a default with none.
DEFAULT_CYCLE_SECONDS = 900.0

#: How long a hold may last and still be resumed from. A fail-safe lasts one cycle and a
#: gated-off control lasts until its window reopens, which is the distinction that matters: a
#: blip must not cost the loop what it learned, and the integral from the last window must not
#: be handed to the next. Generous against the first and far short of the second.
#:
#: Homed here rather than with the loop that applies it because the schema's notes on
#: `pid.starting_output` state it, and a figure restated by hand is one that drifts.
RESUMABLE_HOLD_SECONDS = 1800.0
RESUMABLE_HOLD_MINUTES = RESUMABLE_HOLD_SECONDS / 60

CONTROL_SUFFIX = ".yaml"

#: How much staler than its own cycle a control's feedback may be before it is worth saying
#: so. Two, because at that point the loop is certain to command twice on one reading rather
#: than merely able to; one would fire on a control whose max_age is a few seconds over its
#: window, which is a rounding difference rather than a problem.
STALE_FEEDBACK_MULTIPLE = 2

# A control's name is also its filename, and an MCP client can choose it. Anything
# outside this set is refused rather than sanitised: silently rewriting a name would
# make the control the caller asked for and the control that exists two different
# things, and quietly mapping two requested names onto one file is worse than an error.
# Lowercase because the store must behave the same on a case-insensitive filesystem.
CONTROL_NAME_PATTERN = r"^[a-z0-9][a-z0-9_-]{0,62}$"

# What an active period's boundary looks like. Shared with johomu.schedule, which parses
# the same strings: strptime("%H:%M") accepts "9:00" and "9:0", so a parser left to itself
# would be laxer than the validator and a document could pass one and not the other.
CLOCK_TIME_PATTERN = r"([01]\d|2[0-3]):[0-5]\d"

# What a control may leave its devices in when it stops actuating - at startup, on failure,
# on the way out, and at the end of an active period.
#
# `unenergised` and `energised` both name every device in the control's own device list
# directly, rather than meaning "the lowest stage" or "the highest" - that way neither
# depends on the operator having declared their ladder correctly, and a mis-declared stage
# cannot make a control energise something while trying to make itself safe.
#
# **`energised` is here because the device is not necessarily a heater.** A circulation pump
# whose stopping lets a boiler overheat, a valve held open by power, frost protection, an
# extractor that must not stop: for those, off is the dangerous state and the safe one is on.
# Refusing the option would not have made any of them safer, only unexpressible. It stays
# opt-in and `unenergised` stays the default, because a device failing to energised keeps
# drawing power with nothing supervising it and that has to be chosen knowingly.
#
# `leave_unchanged` is the absence of a safe state rather than a safe state, and is opt-in
# for the same reason: it must never be reached by omission.
SAFE_STATE_UNENERGISED = "unenergised"
SAFE_STATE_ENERGISED = "energised"
SAFE_STATE_LEAVE_UNCHANGED = "leave_unchanged"
#: Deterministic ones first, then the opt-out. The order is what every message and the
#: schema tool render, so it is the order an operator reads them in.
BUILT_IN_SAFE_STATES = (SAFE_STATE_UNENERGISED, SAFE_STATE_ENERGISED, SAFE_STATE_LEAVE_UNCHANGED)

# Keys a control document may carry at the top level. Checked as a closed set: a
# mistyped key that was merely ignored would leave the operator looking at a setting
# they believe is in force and is not.
# What each nested section may contain. Unknown keys are refused rather than ignored, for
# the same reason the top-level set below refuses them: a misspelt key is a setting the
# operator meant to make, so falling back to the default silently gives them a control that
# does something other than what the document in front of them says. `output.cycle_secconds`
# validated cleanly and then ran a 900-second window nobody asked for.
#
# `parameters` is deliberately not here - its keys are the operator's own names - and
# neither is a stage's `set`, whose keys are checked against the device list instead.
INPUT_KEYS = frozenset({"source", "field", "instance", "max_age", "difference", "fallback"})
DEVICE_KEYS = frozenset({"source", "device", "instance", "min_transition_seconds", "parameter", "power"})
PID_KEYS = frozenset({"setpoint", "kp", "ki", "kd", "starting_output"})
OUTPUT_KEYS = frozenset({"cycle_seconds", "min_transition_seconds", "max_level", "stages"})
STAGE_KEYS = frozenset({"level", "set"})
ACTING_KEYS = frozenset({"period", "when", "safe_state"})
ACTIVE_PERIOD_KEYS = frozenset({"from", "to", "end_state", "also_when"})
MODEL_KEYS = frozenset({"constant", "self", "noise", "devices", "inputs"})
PLAN_KEYS = frozenset({"step_minutes", "horizon_hours", "lower", "upper", "cost", "penalty", "bias_hours"})

#: The key naming the reading a control holds: a rule, usually one input's name. Top-level
#: because both controllers work on it - the PID steers it and the plan predicts it.
CONTROLLED_KEY = "controls"

#: The name a rule reads each of the model's numbers by, from its key in ``model``. The names
#: are those the numbers had when they sat in ``parameters``, so no rule needed rewriting when
#: they moved.
MODEL_RULE_NAMES = {"constant": "model_constant", "self": "model_self", "noise": "model_noise"}
MODEL_DEVICE_PREFIX = "model_device_"
MODEL_INPUT_PREFIX = "model_input_"

#: The plan's step length where the document names none, in minutes. Short against most plants'
#: time constants, which is what a step must be to see the reading move within it, and half a
#: half-hourly price slot, so a tariff's changes fall on step boundaries.
DEFAULT_PLAN_STEP_MINUTES = 15

#: The input source built into a control rather than collected: the local time, in the
#: control's own timezone. Not a `DataHandler`, and deliberately not a collector, because
#: nothing about it is stored or fetched - so it is checked by name before any source lookup,
#: and `tests/test_controls.py` fails if a collector of the same name ever appears.
CLOCK_SOURCE = "clock"

#: The fields the clock gives, and what each means. Numbers only, because a rule handles
#: nothing else. Minutes rather than decimal hours because 05:20 is 5.333... as an hour and
#: exactly 320 as a minute; ISO weekdays because conventions disagree on what day zero is.
CLOCK_FIELDS = {
    "minute_of_day": "the local time as minutes since midnight, 0 to 1439",
    "day_of_week": "the local day, ISO 8601: 1 is Monday and 7 is Sunday",
}

#: The keys a clock input may carry. The others an input takes describe a reading that can
#: be old, missing or from one of several producers, and the clock is none of those.
CLOCK_INPUT_KEYS = frozenset({"source", "field"})

CONTROL_KEYS = frozenset(
    {
        "name",
        "enabled",
        "timezone",
        CONTROLLED_KEY,
        "inputs",
        "parameters",
        "devices",
        "output",
        "acting",
        "model",
        "plan",
        "pid",
    }
)

REQUIRED_CONTROL_KEYS = (CONTROLLED_KEY, "inputs", "devices", "output", "pid")

#: The order a document's keys are written in when :func:`upgrade_layout` converts one: what
#: both controllers share, then the model, the plan and the PID. CONTROLS.md explains a
#: document in this order, and its examples are written in it.
CONTROL_KEY_ORDER = (
    "name",
    "enabled",
    "timezone",
    CONTROLLED_KEY,
    "inputs",
    "parameters",
    "devices",
    "output",
    "acting",
    "model",
    "plan",
    "pid",
)

#: One line per permitted key, for a client that has to write a control document rather
#: than read one. Beside CONTROL_KEYS rather than in prose somewhere, and checked against it
#: by tests/test_repo_hygiene.py: a key added to the closed set above and not described here
#: is a key nobody can use, because the only way to learn the format is to be told it.
CONTROL_KEY_HELP = {
    "name": "the control's own name, which must match the file it is stored as",
    "enabled": "true or false; false keeps the document without running the loop",
    "timezone": "an IANA zone name for acting.period; absent means this machine's local time",
    CONTROLLED_KEY: (
        "a rule giving the reading the control holds, usually one input's name. Shared: the pid "
        "steers it and a plan predicts it"
    ),
    "inputs": (
        "name -> {source, field, instance, max_age, difference, fallback}: the readings the rules "
        "may use, including a collected forecast field such as temperature_2m_forecast_4h. "
        "difference: true gives the newest value minus the one before it, sign kept. fallback: a "
        "number the rules use where the reading is unusable, rather than failing the cycle; "
        f"refused on any input {CONTROLLED_KEY} reads. Source "
        f"{CLOCK_SOURCE!r} is built in and gives the local time, as field "
        + " or ".join(repr(field) for field in CLOCK_FIELDS)
    ),
    "parameters": "your own constants the rules may read, such as a target temperature, adjustable at runtime",
    "devices": (
        "name -> {source, device, instance, min_transition_seconds, parameter, power}: what the control "
        "drives. A device with no `parameter` is switched on and off; one that names a parameter "
        "is set to a value on it, and its stage entries are numbers rather than true/false. power, "
        "required where there is a plan, is what it draws in the unit plan.cost prices: a number "
        "for a switched device (its draw when on), or value -> draw for a driven one"
    ),
    "output": "cycle_seconds, min_transition_seconds, an optional max_level rule, and the stage ladder",
    "acting": (
        "{period, when, safe_state}: when the control may act, and what its devices do when it may "
        "not. period is {from, to, end_state, also_when}, a daily wall-clock window in the control's "
        "own timezone; also_when is a rule, and while it holds the control also acts outside the "
        "window, returning to end_state when it stops holding. when is a rule gating actuation: the "
        "control acts only while it evaluates non-zero. safe_state is what the devices do at "
        "startup, on failure and at shutdown"
    ),
    "model": (
        "{constant, self, noise, devices, inputs}: the plant model fit_control_model returns, which "
        "a plan needs: the rate the reading changes at per hour is constant + self * reading + each "
        "device's coefficient (devices: device -> number) times its output + each input's "
        "(inputs: input -> number) times its value. noise is the sensor's noise variance; the plan "
        "filters the reading by it. Rules read these as model_constant, model_self, model_noise, "
        "model_device_<device> and model_input_<input>"
    ),
    "plan": (
        "{lower, upper, cost, penalty, step_minutes, horizon_hours, bias_hours}: drive the devices from a plan made "
        "ahead from the model and stored forecasts; each cycle commands the plan's first step, "
        "and the pid section runs only on a cycle no plan can be made. lower and upper are rules on the "
        "reading, held at every step where the plant can; write them with the clock for the hours they "
        "matter. cost is a rule pricing a unit of power for an hour at each step; without one the plan "
        "draws least. penalty is a rule giving a cost per hour, in cost's units, for the reading the plan "
        f"predicts at each step's end, whatever the devices draw: it reads the input {CONTROLLED_KEY} names, "
        "and lets a plan weigh being away from where the reading should be against what it costs to stay "
        "there, where a limit is kept at any cost. A plan needs lower, upper or penalty. "
        f"step_minutes is {DEFAULT_PLAN_STEP_MINUTES} where absent and no shorter than output.cycle_seconds. "
        "bias_hours is how quickly the plan corrects a model that is consistently off, the model's own "
        "time constant where absent. Every input the plan "
        f"reads ahead but the one {CONTROLLED_KEY} names, including what the gate and cap read, needs a "
        "forecast this installation collects, to be the clock, or a fallback. Without a usable model or "
        "stored forecasts the control runs on its pid section. The gate and output.max_level are honoured "
        f"at every step; one that reads the input {CONTROLLED_KEY} names is worked out at the reading the "
        "plan predicts, and lower and upper may not read it. Where the devices are left unchanged while "
        "the control may not act (leave_unchanged), the plan decides what they are left at, and commands "
        "it before the control stops; that is refused where acting.when or acting.period.also_when reads "
        f"the input {CONTROLLED_KEY} names. "
        "Choose a plan to keep a reading within a limit at least cost, above all where prices vary or a "
        "window closes; the pid section alone to hold a target, or without a model that fits. A plan "
        "holds the reading just inside its limit, so put any margin wanted in the limit"
    ),
    "pid": (
        "the PID, which drives the devices where there is no plan and on any cycle a plan cannot be "
        "made: a setpoint rule, the kp, ki and kd gains, and an optional starting_output rule giving "
        "the integral to start from when there is no memory to resume"
    ),
}

#: The name a rule reads to get the setpoint as evaluated this cycle. Reserved: no input or
#: parameter may be called this, because a rule reading it must get the setpoint and nothing
#: else, and a declared name would shadow it in some slots and not others.
SETPOINT_NAME = "setpoint"

#: Why each slot that may not read :data:`SETPOINT_NAME` may not, so the refusal names the
#: actual reason for the slot in front of the operator rather than one that is true of another.
_SETPOINT_REFUSED = {
    "pid.setpoint": "the setpoint would be defined in terms of itself",
    CONTROLLED_KEY: (
        "a reading defined in terms of the setpoint would make the error a function of the "
        "setpoint rather than a measurement"
    ),
    "output.max_level": (
        "a cap that moves with the setpoint is no cap, because the setpoint can rise to any value, "
        "and a plan choosing the setpoint would be moving its own limit; read a parameter instead"
    ),
    "acting.when": "the gate decides it before the setpoint is worked out",
    "acting.period.also_when": "the gate decides it before the setpoint is worked out",
    "plan.lower": "it is worked out at future steps, where the setpoint is what the plan decides",
    "plan.upper": "it is worked out at future steps, where the setpoint is what the plan decides",
    "plan.cost": "it is worked out at future steps, where the setpoint is what the plan decides",
    "plan.penalty": "it is worked out at future steps, where the setpoint is what the plan decides",
}

#: Every slot in a control document holding a rule expression: where it lives, the name to call
#: it in a message, whether it may be absent, and whether it may read :data:`SETPOINT_NAME`.
#: Only ``pid.starting_output`` can, because starting near the output the setpoint needs is
#: what it is for - see `_SETPOINT_REFUSED` for why each of the others cannot.
#:
#: One table, because the runtime parses these in two other modules and a validator with its
#: own private list would be a second copy that drifts - a rule slot the runtime honours and
#: the validator has never heard of passes `--check-config` and kills the control at startup,
#: which is the failure this table exists to make impossible. ``tests/test_repo_hygiene.py``
#: fails the build where the runtime parses a number of slots this table does not describe.
CONTROL_RULE_SLOTS = (
    (("pid", "setpoint"), "pid.setpoint", False, False),
    ((CONTROLLED_KEY,), CONTROLLED_KEY, False, False),
    (("pid", "starting_output"), "pid.starting_output", True, True),
    (("output", "max_level"), "output.max_level", True, False),
    (("acting", "when"), "acting.when", True, False),
    (("acting", "period", "also_when"), "acting.period.also_when", True, False),
    (("plan", "lower"), "plan.lower", True, False),
    (("plan", "upper"), "plan.upper", True, False),
    (("plan", "cost"), "plan.cost", True, False),
    (("plan", "penalty"), "plan.penalty", True, False),
)


#: One control document that is known to be valid, because CI validates it. Handed out by
#: the schema tool so a client writing its first control has something that works to start
#: from, and used as the fixture every test builds on, so there is one example rather than
#: a shipped one and a tested one that drift.
#:
#: It is the design note's conservatory example. That example was wrong for as long as it
#: existed - it read `outside` in `acting.when` and declared no such input - and nothing
#: could see it until rules were validated. Being the thing tests are built on is what
#: keeps this one honest.
CONTROL_EXAMPLE = {
    "name": "conservatory",
    "enabled": True,
    "timezone": "Europe/London",
    "controls": "inside",
    "inputs": {
        # At or under `output.cycle_seconds`, and it is the *feedback* input that has to be:
        # a loop acting three times on one reading looks exactly like three times the gain,
        # and detuning to compensate is chasing the wrong thing.  The others below stay long
        # on purpose - an outdoor temperature and a grid carbon figure are legitimately old.
        "inside": {"source": "hue", "field": "temperature_conservatory", "instance": "bridge1", "max_age": 300},
        "dew": {"source": "openmeteo", "field": "dew_point_2m", "max_age": 1800},
        # `outside` and `grid_co2` are declared because `acting.when` and `max_level`
        # read them. They were missing until the rule check existed, so this fixture -
        # and the design-note example it mirrors - described a control that passed
        # every structural check and would have died at startup naming them.
        "outside": {"source": "openmeteo", "field": "temperature_2m", "max_age": 1800},
        "grid_co2": {"source": "carbonintensity", "field": "intensity_actual", "max_age": 3600},
    },
    "parameters": {"target": 18.0},
    "devices": {
        "heater_far": {"source": "hue", "device": "Conservatory heater far"},
        "heater_near": {"source": "hue", "device": "Conservatory heater near"},
    },
    "output": {
        "cycle_seconds": 300,
        "min_transition_seconds": 60,
        "max_level": "if(grid_co2 > 300, 750, 2250)",
        "stages": [
            {"level": 0, "set": {"heater_far": False, "heater_near": False}},
            {"level": 750, "set": {"heater_far": True, "heater_near": False}},
            {"level": 1500, "set": {"heater_far": True, "heater_near": True}},
        ],
    },
    "acting": {
        "period": {"from": "23:35", "to": "05:25", "end_state": "unenergised"},
        "when": "outside < 15",
        "safe_state": "unenergised",
    },
    # **Gains are in the ladder's own units.** `level` is a scale the operator chooses - here
    # watts, since the rungs are a 750W heater and a pair of them - so a gain has to be in
    # that scale per degree, and `kp = top rung / the error you want full output at` is the
    # whole of it. This example shipped kp=12 against a ladder topping out at 1500, which
    # needed a 125-degree error to reach the top and delivered nothing at all below four
    # degrees: numbers that look like a tuning and are three orders of magnitude out.
    # 500 puts full output at three degrees below setpoint.
    "pid": {"setpoint": "max(target, dew + 5)", "kp": 500.0, "ki": 0.15, "kd": 0.0},
}


#: A complete document for each situation, handed out together by the schema tool.
#:
#: **Separate documents rather than one annotated with alternatives.** An example is copied,
#: not read: an agent writing a control took this example's `min_transition_seconds: 300` at
#: the output level and `900` on a device override and wrote 600, which is the average of two
#: numbers and belonged to neither. Anything present to demonstrate a mechanism rather than
#: to be run is a hazard, and two values for one setting within reach at once is the specific
#: shape of it. So each of these is internally coherent and says when it applies, and a
#: per-device override appears only where the situation justifies keeping it.
#:
#: Every one is validated by CI, because an example nothing exercises is a document that
#: stops working the first time the format moves.
#: How to arrive at gains, published with the schema rather than left in comments here.
#:
#: **The examples are copied, so what they do not say is what goes wrong.** A client composing
#: a control takes the shape *and the numbers* from whichever example fits, and a gain is the
#: one field in a control document that cannot be right in the abstract: it depends on how far
#: the device moves the reading, which is a property of the room. Every example says which
#: error it was tuned for; none of that reasoning reached the client, because it lived in
#: Python comments and the payload ships the documents as data.
TUNING_NOTES = [
    "a gain is not portable: kp is output per unit of error, and the right value depends on how "
    "far your device moves your reading, which no example can know",
    "kp = the top rung divided by the error you want full output at, so a ladder of 0-1500 with "
    "full output wanted at 3 degrees gives kp 500. Change a ladder and you must change kp with it",
    "measure the plant gain before choosing: set the device to one value, wait for the reading to "
    "settle, set it to another, and divide the change in reading by the change in output",
    "keep kp times the plant gain well below 1. At 1 the loop answers each error with a correction "
    "that recreates it inverted and swings harder every cycle - measured at 1.04 on a real lamp, "
    "which diverged within a quarter of an hour",
    "too low is visible and harmless, too high is neither: start below your estimate and raise it",
    "ki is what closes the last of the error, and it is slow by design. It is applied per second, "
    "so a useful starting point is around kp/3000 for a slow plant like a room, and more for "
    "something small and fast. Raise kp for a loop that never arrives, raise ki for one that stops "
    "just short",
    "a sensor that reports only when its reading changes leaves the loop steering blind between "
    "reports, which looks like too much gain and is usually met by detuning",
    "a level is what the rung delivers, not its place in the list: give each rung its real "
    "output, such as watts, or the loop proportions between rungs on a mix the devices do not "
    "make. Scale kp and ki with the levels",
    "a switched device turns on and off once each cycle while the demand sits between two rungs "
    "that differ by it - up to 24 changes an hour at a 300-second cycle. That is the ladder "
    "working, not the loop hunting. Fewer changes need a longer cycle_seconds (a wider swing in "
    "the reading) or a longer min_transition_seconds on that device (the whole cycle goes to the "
    "nearer rung when a share would be shorter than it); gain changes do not reduce it",
    "order the rungs so each step changes as few devices as possible: between a rung with only one "
    "device on and one with only the other on, every cycle switches both",
    "general PID references - Ziegler-Nichols, the usual manual method - are for understanding "
    "what each term does, not for values to use here: they aim at quarter-amplitude decay, which "
    "is deliberate oscillation, they start by driving the loop into it, and they assume a "
    "continuous output rather than a ladder on a scale you chose",
]

#: How to choose `pid.starting_output`, published with the schema for the same reason as
#: `TUNING_NOTES`: a client composing one needs to know what the number means and where to
#: read it from, and none of that is in the document format itself.
STARTING_OUTPUT_NOTES = [
    "optional, in `pid`: a number or a rule giving the integral to start from when the loop has "
    "nothing to resume - a fresh start, a stored integral that failed its age or document test, or "
    f"a hold longer than {RESUMABLE_HOLD_MINUTES:g} minutes such as the active period closing. A "
    "stored integral that passes its tests is always used instead",
    "a control with a `plan` runs its PID only on a cycle the plan cannot be made, and then starts it "
    f"from the level the plan last commanded where that was within {RESUMABLE_HOLD_MINUTES:g} minutes; "
    "starting_output applies there only where the PID starts with no plan to take over from",
    "on the ladder's level scale, and clamped to the ladder after any max_level cap",
    "the value to aim for is the integral `i` once `input` has sat on `setpoint` long enough to "
    "settle: that is the output needed to hold it. Read `i` from the control's history with "
    "`query_history`, at the source and instance `get_control_state` names",
    "where that value depends on something the control already reads, a rule can scale it: for "
    "heating against outside temperature, `k * (setpoint - outside)` with k = i / (setpoint - "
    "outside) read from the same moment. "
    "`setpoint` here is the setpoint as evaluated this cycle",
    "start low: too low costs settling time, as having no starting output does; too high overshoots",
    "editing it does not discard a stored integral, and `get_control_state` reports which "
    "start the loop used as `started_from`",
]

CONTROL_EXAMPLES = {
    "normal": {
        "use_when": (
            "the usual case: devices that can be switched as often as the loop likes, and one "
            "transition minimum covering all of them"
        ),
        "tuning": (
            "kp 500 against a ladder topping out at 1500 means full output at 3 degrees below "
            "setpoint. That suits a conservatory whose two heaters lift it a few degrees; a "
            "smaller room, a bigger heater or better insulation all want a smaller number. Work "
            "out your own before copying this one - see `tuning` in the schema"
        ),
        "document": CONTROL_EXAMPLE,
    },
    "slow_response": {
        "use_when": (
            "one device's effect takes longer to show up at the sensor than another's - a heater "
            "across the room from it, or a larger load - so it should be left alone while the "
            "nearer one trims. Give that device its own longer minimum: it binds only at the rungs "
            "where that device actually changes, so the nearer one still moves at its own rate"
        ),
        "tuning": (
            "kp 500 against a ladder topping out at 1500 means full output at 3 degrees below "
            "setpoint, chosen for that conservatory rather than for yours. The staging decides "
            "which device moves when, not how hard the loop pushes, so tune the gain exactly as "
            "you would without it - see `tuning` in the schema"
        ),
        "document": {
            "name": "conservatory_staged",
            "enabled": True,
            "timezone": "Europe/London",
            "controls": "inside",
            "inputs": {
                "inside": {"source": "hue", "field": "temperature_conservatory", "max_age": 300},
                "outside": {"source": "openmeteo", "field": "temperature_2m", "max_age": 1800},
            },
            "parameters": {"target": 18.0},
            "devices": {
                # The far heater carries the steady load and is slow to read, so it is held
                # for longer. This governs only the 0 <-> 750 rungs, which are the ones it
                # changes at; heater_near still trims at the 60 above.
                "heater_far": {
                    "source": "hue",
                    "device": "Conservatory heater far",
                    "min_transition_seconds": 120,
                },
                "heater_near": {"source": "hue", "device": "Conservatory heater near"},
            },
            "output": {
                "cycle_seconds": 300,
                "min_transition_seconds": 60,
                "stages": [
                    {"level": 0, "set": {"heater_far": False, "heater_near": False}},
                    {"level": 750, "set": {"heater_far": True, "heater_near": False}},
                    {"level": 1500, "set": {"heater_far": True, "heater_near": True}},
                ],
            },
            "acting": {"when": "outside < 15", "safe_state": "unenergised"},
            # Same ladder, same units: full output three degrees below setpoint.
            "pid": {"setpoint": "target", "kp": 500.0, "ki": 0.15, "kd": 0.0},
        },
    },
    "dimming": {
        "use_when": (
            "the device is set to a value rather than switched - a dimmable lamp, a variable "
            "output. Name the parameter on the device and give each rung a number on it; the "
            "control then holds the value the ladder describes at the demand, instead of "
            "switching between rungs to average it out over the window"
        ),
        "tuning": (
            "kp 5.0 against a ladder topping out at 1000 means full brightness at 200 lux short "
            "of target, which suits a lamp that moves the reading by about that much at full. "
            "**Measure yours.** One real room moved 14 to 21 lux per percent of lamp, where this "
            "same number is twenty-five times too aggressive: the loop answers each error with a "
            "correction that overshoots it, and swings harder every cycle instead of settling. "
            "A light sensor reporting only on change makes it worse, because the loop is steering "
            "blind between reports. See `tuning` in the schema for how to measure it"
        ),
        "document": {
            "name": "office_lamp",
            "enabled": True,
            "timezone": "Europe/London",
            "controls": "brightness",
            "inputs": {"brightness": {"source": "hue", "field": "light_level_office", "max_age": 30}},
            "parameters": {"target": 300.0},
            "devices": {"lamp": {"source": "hue", "device": "Office Lamp", "parameter": "brightness_pct"}},
            "output": {
                "cycle_seconds": 30,
                # How often the lamp is adjusted, which is what a minimum means for a device
                # that is set rather than switched. A dimmer chasing every reading is as
                # unpleasant to sit under as one that never moves.
                "min_transition_seconds": 30,
                "stages": [
                    {"level": 0, "set": {"lamp": 0}},
                    {"level": 1000, "set": {"lamp": 100}},
                ],
            },
            "acting": {"safe_state": "unenergised"},
            # The input is lux, so the gain is per lux: 1000 of ladder over the 200 lux
            # short of target at which the lamp should be fully up.
            "pid": {"setpoint": "target", "kp": 5.0, "ki": 0.02, "kd": 0.0},
        },
    },
    "fast_adjustment": {
        "tuning": (
            "kp 1000 against a ladder topping out at 1000 means full output at 1 degree below "
            "setpoint, which is aggressive and suits a propagator tray: small, fast to respond, "
            "and nothing that minds being switched often. On anything with real thermal mass the "
            "same number would overshoot and hunt"
        ),
        "use_when": (
            "a small thermal mass and a device with nothing to protect, where the loop should "
            "recompute often and the window should split finely"
        ),
        "document": {
            "name": "propagator",
            "enabled": True,
            "timezone": "Europe/London",
            "controls": "tray",
            "inputs": {"tray": {"source": "hue", "field": "temperature_propagator", "max_age": 60}},
            "parameters": {"target": 21.0},
            "devices": {"mat": {"source": "hue", "device": "Propagator mat"}},
            "output": {
                "cycle_seconds": 60,
                "min_transition_seconds": 10,
                "stages": [
                    {"level": 0, "set": {"mat": False}},
                    {"level": 1000, "set": {"mat": True}},
                ],
            },
            "acting": {"safe_state": "unenergised"},
            # A seed tray has almost no thermal mass, so full output one degree down.
            "pid": {"setpoint": "target", "kp": 1000.0, "ki": 2.0, "kd": 0.0},
        },
    },
    "with_a_fallback": {
        "use_when": (
            "an input only gates or shapes the control and has a value that errs safe when it "
            "cannot be read. Give that input a `fallback` and an outage of its source leaves the "
            "control running on that value; leave it off the input the loop steers on, which "
            "still sends the devices to their safe state when it cannot be read"
        ),
        "tuning": (
            "kp 2.0 against a ladder topping out at 1000 means a fully lit lamp at 500 lux short "
            "of target, which suits a grow lamp hung close over a tray, where it moves the "
            "reading by about that much at full. **Measure yours**, as for the dimming example: "
            "the same lamp a metre higher moves it far less. See `tuning` in the schema"
        ),
        "document": {
            "name": "grow_lamp",
            "enabled": True,
            "timezone": "Europe/London",
            "controls": "light",
            "inputs": {
                # No fallback: the loop steers on this, so without a reading the lamp goes to
                # its safe state, and the store refuses a fallback here anyway.
                "light": {"source": "hue", "field": "light_level_seedlings", "max_age": 60},
                # A fallback: an outage of the grid feed assumes a dirty grid, which keeps the
                # lamp off through acting.when rather than failing the cycle.
                "grid": {"source": "carbonintensity", "field": "intensity_actual", "max_age": 3600, "fallback": 300},
            },
            "parameters": {"target": 2000.0},
            "devices": {"lamp": {"source": "hue", "device": "Seedling lamp", "parameter": "brightness_pct"}},
            "output": {
                "cycle_seconds": 60,
                "min_transition_seconds": 60,
                "stages": [
                    {"level": 0, "set": {"lamp": 0}},
                    {"level": 1000, "set": {"lamp": 100}},
                ],
            },
            "acting": {
                # The seedlings' day: the lamp tops up daylight only inside it.
                "period": {"from": "06:00", "to": "22:00", "end_state": "unenergised"},
                "when": "grid < 250",
                "safe_state": "unenergised",
            },
            "pid": {"setpoint": "target", "kp": 2.0, "ki": 0.01, "kd": 0.0},
        },
    },
    "with_a_plan": {
        "use_when": (
            "the cost of running varies through the day and the plant holds heat or cold for a while, so "
            "acting early at a cheap time can replace acting later at a dear one. Needs a model fitted with "
            "fit_control_model; until its coefficients are in model the control runs on its pid section"
        ),
        "tuning": (
            "kp 500 against a ladder topping out at 1000 means full output at 2 degrees below the planned "
            "setpoint, which the plan moves cycle by cycle, so the PID only has to correct the model's error. "
            "The model here is a placeholder: fit your own. See `tuning` in the schema"
        ),
        "document": {
            "name": "overnight_heater",
            "enabled": True,
            "timezone": "Europe/London",
            "controls": "inside",
            "inputs": {
                "inside": {"source": "hue", "field": "workshop_temperature", "max_age": 300},
                # Read ahead from the stored forecast where Open-Meteo collects one; the fallback
                # stands in where it does not.
                "outside": {"source": "openmeteo", "field": "temperature_2m", "max_age": 10800, "fallback": 5.0},
                "time": {"source": "clock", "field": "minute_of_day"},
            },
            "parameters": {"floor": 8.0},
            "devices": {"heater": {"source": "hue", "device": "Workshop heater", "power": 2.0}},
            "output": {
                "cycle_seconds": 300,
                "min_transition_seconds": 300,
                "stages": [
                    {"level": 0, "set": {"heater": False}},
                    {"level": 1000, "set": {"heater": True}},
                ],
            },
            "acting": {
                # The cheap overnight hours, when the heater may run.
                "period": {"from": "23:30", "to": "05:30", "end_state": "unenergised"},
                "safe_state": "unenergised",
            },
            # Placeholders for the model fit_control_model returns for your own plant.
            "model": {"constant": 0.0, "self": -0.9, "devices": {"heater": 1.2}, "inputs": {"outside": 0.9}},
            "plan": {
                # Held from 23:30 to 08:00: the plan heats before 05:30 to carry it past then.
                "lower": "if(time >= 1410 or time < 480, floor, 0)",
                "cost": "if(time >= 1410 or time < 330, 6.6, 36.3)",
                "horizon_hours": 24,
            },
            "pid": {"setpoint": "floor", "kp": 500.0, "ki": 0.1, "kd": 0.0},
        },
    },
}


def rule_names(document):
    """Return the names a control's rules may reference, in the order the runtime builds them.

    Inputs then parameters, which is the order both the controller and the gate use. The
    order is not arbitrary even though the parser only needs the set: the store refuses a
    name declared as both - see `_check_no_name_is_both_an_input_and_a_parameter`, which was
    written after these docstrings had claimed it for some time without it being true - and
    if that were ever relaxed this ordering is what decides which one wins, so the three
    places that build it must agree, which is why they share this one.

    Args:
        document (dict): the control document

    The model's numbers follow, by the names :func:`model_parameters` gives them, so a rule
    reads them as it did when they sat in ``parameters``.

    Returns:
        tuple: the declared input and parameter names, and the model's, or empty where none is a
        mapping
    """
    names: tuple = ()
    for key in ("inputs", "parameters"):
        section = document.get(key)
        if isinstance(section, dict):
            names += tuple(section)
    return names + tuple(model_parameters(document))


def model_parameters(document):
    """Return the model's numbers by the names a rule reads them by.

    ``model.constant`` as ``model_constant``, ``model.devices.heater`` as
    ``model_device_heater`` and so on: the names they had as parameters, which is also the
    form :meth:`johomu.plant_model.PlantModel.from_parameters` reads. Whatever is not a
    mapping where one belongs is passed over, for validation to report.

    Args:
        document (dict): the control document, in the current layout

    Returns:
        dict: rule name -> value
    """
    model = section(document, "model")
    named = {MODEL_RULE_NAMES[key]: model[key] for key in MODEL_RULE_NAMES if key in model}
    for key, prefix in (("devices", MODEL_DEVICE_PREFIX), ("inputs", MODEL_INPUT_PREFIX)):
        named.update({f"{prefix}{name}": value for name, value in section(model, key).items()})
    return named


def rule_constants(document):
    """Return what a rule reads besides the inputs: the parameters, and the model's numbers.

    Args:
        document (dict): the control document, in the current layout

    Returns:
        dict: name -> value
    """
    return {**section(document, "parameters"), **model_parameters(document)}


@dataclass(frozen=True)
class LayoutMove:
    """One key a document held where the 7.0 layout put it.

    Attributes:
        old (str): where it was, such as ``pid.input``
        new (str): where it belongs now, such as ``controls``
        ignored (bool): True where the new location was also set, so this one was dropped
            rather than moved
    """

    old: str
    new: str
    ignored: bool = False

    def at_load(self):
        """Say what reading a document with this key in it did, for the log and ``--check-config``.

        Returns:
            str: one line naming both locations
        """
        if self.ignored:
            return f"{self.old} is ignored because {self.new} is also set; remove {self.old}"
        return f"{self.old} was read from where a 7.0 document put it; move it to {self.new}"

    def on_save(self):
        """Say what storing a document with this key in it did, for ``save_control``'s warnings.

        Returns:
            str: one line naming both locations
        """
        if self.ignored:
            return f"{self.old} was not stored because {self.new} is also set, and {self.new} is the one in force"
        return f"{self.old} was stored as {self.new}, where it now belongs; it means the same there"


#: Where each top-level key of the 7.0 layout went, and where in ``acting``.
_ACTING_MOVES = (("active_period", "period"), ("enable_when", "when"), ("safe_state", "safe_state"))


def upgrade_layout(document):
    """Return a control document in the current layout, and what had to move to get it there.

    **A 7.0 document keeps working because of this**, and nothing else reads the old
    locations: every key that moved is read from its new place if present and otherwise from
    its old one, and where both are set the new one is kept and the old dropped, so an edit to
    the old copy is reported rather than silently lost. The mapping:

    - ``pid.input`` -> ``controls``
    - ``parameters.model_constant``, ``model_self`` and ``model_noise`` -> ``model.constant``,
      ``model.self`` and ``model.noise``
    - ``parameters.model_device_<device>`` -> ``model.devices.<device>``, and
      ``parameters.model_input_<input>`` -> ``model.inputs.<input>``
    - ``active_period``, ``enable_when`` and ``safe_state`` -> ``acting.period``,
      ``acting.when`` and ``acting.safe_state``

    Only shape moves, never a value, so a document runs the same in either layout. A key
    whose new container is there but is not a mapping is left where it is, for validation to
    report the container. A converted document's keys are put in :data:`CONTROL_KEY_ORDER`;
    one with nothing to move is returned as it was, in its own order.

    Args:
        document (dict): a parsed control document, in either layout. Not changed

    Returns:
        tuple: ``(document, moves)``, the document in the current layout and a list of
        :class:`LayoutMove`, empty where it was already in it
    """
    if not isinstance(document, dict):
        return document, []
    current = dict(document)
    moves: list = []
    _move_controlled(current, moves)
    _move_model(current, moves)
    _move_acting(current, moves)
    if not moves:
        return document, []
    if isinstance(current.get("model"), dict):
        current["model"] = {key: current["model"][key] for key in sorted(current["model"], key=_model_order)}
    return {key: current[key] for key in sorted(current, key=_key_order)}, moves


def _place(holder, key, value, old, new, moves) -> None:
    """Put one moved value at its new location, unless that is already set.

    Args:
        holder (dict): the mapping the new location is in
        key (object): the key there
        value (object): the value from the old location
        old (str): the old location, for the report
        new (str): the new location, for the report
        moves (list): appended to with the :class:`LayoutMove`
    """
    if key in holder:
        moves.append(LayoutMove(old, new, ignored=True))
    else:
        holder[key] = value
        moves.append(LayoutMove(old, new))


def _move_controlled(current, moves) -> None:
    """Move ``pid.input`` to ``controls``.

    Args:
        current (dict): the document being converted, a copy changed in place
        moves (list): appended to with what moved
    """
    pid = current.get("pid")
    if isinstance(pid, dict) and "input" in pid:
        pid = dict(pid)
        current["pid"] = pid
        _place(current, CONTROLLED_KEY, pid.pop("input"), "pid.input", CONTROLLED_KEY, moves)


def _move_model(current, moves) -> None:
    """Move the model's ``parameters`` into ``model``.

    Args:
        current (dict): the document being converted, a copy changed in place
        moves (list): appended to with what moved
    """
    parameters = current.get("parameters")
    # A `model:` with nothing under it is no model, and the terms still in `parameters` must
    # move into it rather than be left there unread. Only None: an empty value of the wrong
    # type, such as `[]`, is left for validation to name, not replaced without a word.
    model = current.get("model")
    model = {} if model is None else model
    if not (isinstance(parameters, dict) and isinstance(model, dict)):
        return
    model = {key: dict(value) if isinstance(value, dict) else value for key, value in model.items()}
    kept = {}
    for name, value in parameters.items():
        target = _model_target(name, model)
        if target is None:
            kept[name] = value
        else:
            holder, key, new = target
            _place(holder, key, value, f"parameters.{name}", new, moves)
    if len(kept) == len(parameters):
        return
    current["model"] = model
    if kept:
        current["parameters"] = kept
    else:
        # Emptied by the move: `parameters: {}` would say nothing, and was not written.
        del current["parameters"]


def _move_acting(current, moves) -> None:
    """Move ``active_period``, ``enable_when`` and ``safe_state`` into ``acting``.

    Args:
        current (dict): the document being converted, a copy changed in place
        moves (list): appended to with what moved
    """
    acting = current.get("acting")
    acting = {} if acting is None else acting
    if not (isinstance(acting, dict) and any(old in current for old, _new in _ACTING_MOVES)):
        return
    acting = dict(acting)
    for old, key in _ACTING_MOVES:
        if old in current:
            _place(acting, key, current.pop(old), old, f"acting.{key}", moves)
    current["acting"] = {key: acting[key] for key in sorted(acting, key=_acting_order)}


def _model_target(name, model):
    """Return where in ``model`` a 7.0 parameter belongs, or None for one of the user's own.

    Args:
        name (object): the parameter's name
        model (dict): the model section being built, changed in place to hold any sub-mapping
            the parameter needs

    Returns:
        tuple or None: ``(mapping, key, new location)``
    """
    if not isinstance(name, str):
        return None
    for key, rule_name in MODEL_RULE_NAMES.items():
        if name == rule_name:
            return model, key, f"model.{key}"
    for key, prefix in (("devices", MODEL_DEVICE_PREFIX), ("inputs", MODEL_INPUT_PREFIX)):
        if name.startswith(prefix) and len(name) > len(prefix):
            terms = model.setdefault(key, {})
            if not isinstance(terms, dict):
                # A `model.devices` that is not a mapping cannot take the term: left where it
                # is, and validation reports the section.
                return None
            item = name[len(prefix) :]
            return terms, item, f"model.{key}.{item}"
    return None


def _key_order(key):
    """Sort key putting a document's keys in :data:`CONTROL_KEY_ORDER`, unknown ones last.

    Args:
        key (object): a top-level key

    Returns:
        int: its place
    """
    return CONTROL_KEY_ORDER.index(key) if key in CONTROL_KEY_ORDER else len(CONTROL_KEY_ORDER)


def _acting_order(key):
    """Sort key for ``acting``: period, when, safe_state.

    Args:
        key (object): a key in ``acting``

    Returns:
        int: its place
    """
    order = ("period", "when", "safe_state")
    return order.index(key) if key in order else len(order)


def _model_order(key):
    """Sort key for ``model``: constant, self, noise, devices, inputs.

    Args:
        key (object): a key in ``model``

    Returns:
        int: its place
    """
    order = ("constant", "self", "noise", "devices", "inputs")
    return order.index(key) if key in order else len(order)


def control_dir(settings_file=None):
    """Return the directory control documents are stored in.

    Args:
        settings_file (str or None): the settings path the process was started with,
            used to anchor the location when not running under systemd

    Returns:
        str: the directory holding one YAML document per control
    """
    return os.path.join(resolve_state_dir(settings_file), CONTROL_DIR_NAME)


def control_path(name, settings_file=None):  # noqa: DOC502
    """Return the path of one control's document.

    Args:
        name (str): the control's name, already validated
        settings_file (str or None): the settings path the process was started with

    Returns:
        str: the absolute path of that control's YAML document

    Raises:
        ConfigError: the name is not one this store will accept
    """
    require_valid_control_name(name)
    return os.path.join(control_dir(settings_file), f"{name}{CONTROL_SUFFIX}")


def require_valid_control_name(name) -> None:
    """Refuse a control name that cannot safely become a filename.

    The check is here rather than at each call site because a control name reaches this
    module from an MCP client, and a name is concatenated into a path. A traversal
    sequence, an absolute path or a separator would otherwise choose the file that gets
    written, so the pattern is an allow-list rather than a list of things to strip.

    Args:
        name (str): the candidate name

    Raises:
        ConfigError: the name is empty, not a string, or outside the accepted pattern
    """
    # fullmatch, not match: `$` matches before a trailing newline, so "conservatory\n" passed
    # this allow-list - and a control name becomes a filename an MCP client chooses, which is
    # the whole reason the allow-list exists.
    if not isinstance(name, str) or not re.fullmatch(CONTROL_NAME_PATTERN, name):
        raise ConfigError(
            f"invalid control name {name!r}: use 1-63 characters, lower-case letters, "
            f"digits, underscore or hyphen, starting with a letter or digit"
        )


def list_controls(settings_file=None):
    """Return the names of every stored control.

    A file whose name this store would refuse is skipped with a warning rather than
    raising: one unreadable document must not make every other control invisible, and
    the operator still needs telling that something in the directory is being ignored.

    Args:
        settings_file (str or None): the settings path the process was started with

    Returns:
        list: control names, sorted

    Raises:
        ConfigError: the control directory exists but could not be read
    """
    directory = control_dir(settings_file)
    try:
        entries = os.listdir(directory)
    except FileNotFoundError:
        # No controls have ever been created. Not a fault: the subsystem is optional.
        return []
    except OSError as exc:
        raise ConfigError(f"cannot read the control directory {directory!r}: {render_external(exc)}") from exc

    names = []
    for entry in sorted(entries):
        if not entry.endswith(CONTROL_SUFFIX):
            continue
        name = entry[: -len(CONTROL_SUFFIX)]
        try:
            require_valid_control_name(name)
        except ConfigError as exc:
            logging.warning("Ignoring %r in the control directory: %r", entry, exc)
            continue
        names.append(name)
    return names


def load_control(name, settings_file=None):  # noqa: DOC502
    """Read one control's document, in the current layout whatever layout it is stored in.

    What everything that runs or checks a control reads. A document stored in the 7.0 layout
    comes back converted by :func:`upgrade_layout`; :func:`load_control_moves` says what moved,
    and :func:`load_stored_control` gives the file as it is.

    Args:
        name (str): the control's name
        settings_file (str or None): the settings path the process was started with

    Returns:
        dict: the parsed document, in the current layout

    Raises:
        ConfigError: the control does not exist, cannot be read, is not valid YAML, or
            does not parse to a mapping
    """
    return load_control_moves(name, settings_file)[0]


def load_control_moves(name, settings_file=None):  # noqa: DOC502
    """Read one control's document in the current layout, with what was at a 7.0 location.

    Args:
        name (str): the control's name
        settings_file (str or None): the settings path the process was started with

    Returns:
        tuple: ``(document, moves)``, as :func:`upgrade_layout` returns them

    Raises:
        ConfigError: as :func:`load_control`
    """
    return upgrade_layout(load_stored_control(name, settings_file))


def load_stored_control(name, settings_file=None):
    """Read one control's document exactly as it is stored, in whichever layout that is.

    Args:
        name (str): the control's name
        settings_file (str or None): the settings path the process was started with

    Returns:
        dict: the parsed document

    Raises:
        ConfigError: the control does not exist, cannot be read, is not valid YAML, or
            does not parse to a mapping
    """
    path = control_path(name, settings_file)
    try:
        with open(path, encoding="utf-8") as handle:
            document = yaml.safe_load(handle)
    except FileNotFoundError as exc:
        raise ConfigError(f"no control named {name!r} at {path!r}") from exc
    except OSError as exc:
        raise ConfigError(f"cannot read control {name!r} from {path!r}: {render_external(exc)}") from exc
    except yaml.YAMLError as exc:
        raise ConfigError(f"control {name!r} at {path!r} is not valid YAML: {render_external(exc)}") from exc

    if document is None:
        # An empty file. Distinguished from a malformed one because the cause differs:
        # this is usually a half-finished edit rather than a syntax mistake.
        raise ConfigError(f"control {name!r} at {path!r} is empty")
    if not isinstance(document, dict):
        raise ConfigError(f"control {name!r} at {path!r} must be a mapping, got {type(document).__name__}")
    return document


def save_control(name, document, settings_file=None) -> None:
    """Write one control's document, replacing any existing one atomically.

    Written to a temporary file in the same directory and renamed into place, so a reader
    sees either the old document or the new one and never a half-written file. That
    matters more here than for most configuration: the writer is the running service, and
    a control process may be reading the same document at the moment it changes.

    Args:
        name (str): the control's name
        document (dict): the document to store
        settings_file (str or None): the settings path the process was started with

    Raises:
        ConfigError: the name is unacceptable, or the document could not be written
    """
    path = control_path(name, settings_file)
    directory = os.path.dirname(path)
    try:
        os.makedirs(directory, exist_ok=True)
        # 0700: the directory sits under the state directory, which systemd already
        # creates 0700, but a source checkout puts it beside settings.yaml where the
        # default would be whatever the umask allows.
        os.chmod(directory, stat.S_IRWXU)
    except OSError as exc:
        raise ConfigError(f"cannot create the control directory {directory!r}: {render_external(exc)}") from exc

    handle = None
    temporary = None
    try:
        file_descriptor, temporary = tempfile.mkstemp(dir=directory, prefix=f".{name}.", suffix=CONTROL_SUFFIX)
        handle = os.fdopen(file_descriptor, "w", encoding="utf-8")
        yaml.safe_dump(document, handle, default_flow_style=False, sort_keys=False)
        handle.flush()
        # The rename is only atomic with respect to what actually reached the disk, so
        # the flush and fsync are what make the guarantee hold across a power loss
        # rather than only across a concurrent read.
        os.fsync(handle.fileno())
        handle.close()
        handle = None
        os.chmod(temporary, stat.S_IRUSR | stat.S_IWUSR)
        os.replace(temporary, path)
        temporary = None
    except (OSError, yaml.YAMLError) as exc:
        raise ConfigError(f"cannot write control {name!r} to {path!r}: {render_external(exc)}") from exc
    finally:
        if handle is not None:
            handle.close()
        if temporary is not None and os.path.exists(temporary):
            # A failed write must not leave a dot-file behind for every attempt.
            os.unlink(temporary)


def delete_control(name, settings_file=None) -> None:
    """Remove one control's document.

    Args:
        name (str): the control's name
        settings_file (str or None): the settings path the process was started with

    Raises:
        ConfigError: the control does not exist, or could not be removed
    """
    # Imported here because johomu.transitions imports this module for the name rules, and
    # a module-level import would be circular. Here rather than at the two callers so a third
    # one cannot forget: a log left behind is read by the next control to take the name, which
    # would then hold devices frozen on the strength of what a different control did.
    from johomu.transitions import forget_control

    path = control_path(name, settings_file)
    try:
        os.unlink(path)
    except FileNotFoundError as exc:
        raise ConfigError(f"no control named {name!r} at {path!r}") from exc
    except OSError as exc:
        raise ConfigError(f"cannot delete control {name!r} at {path!r}: {render_external(exc)}") from exc
    # After the document is gone: the log is bookkeeping, and failing to remove it must not
    # leave a control that is half-deleted.
    forget_control(name, settings_file)


def _render_names(values):
    """Render a set of document keys for a message, whatever they turn out to be.

    Two problems in one place. YAML keys are not necessarily strings - ``1:`` is a
    perfectly legal mapping key - so sorting them directly raises ``TypeError`` on mixed
    types and joining them raises on anything that is not a string, which would crash
    validation instead of reporting the document that caused it. And a key is external
    input: one containing a newline would forge a second line in the diagnostic, which
    reaches the journal and any connected MCP client.

    Sorting by ``repr`` gives a total order across mixed types, and rendering each as
    ``repr`` escapes a newline rather than obeying it.

    Args:
        values (collections.abc.Iterable): keys taken from a parsed document

    Returns:
        str: a comma-separated, quoted, safely-ordered list
    """
    return ", ".join(repr(value) for value in sorted(values, key=repr))


def section(document, key):
    """Return one section of a control document, or an empty mapping where it is not one.

    For code that may meet a document before its shape is known good - validation, and the read
    tools, which report what is stored - so a section that is a string or a list is reported by
    the structural check rather than raising AttributeError on the way to it.

    Args:
        document (dict): the control document
        key (str): the section

    Returns:
        dict: the section, or an empty one
    """
    value = document.get(key)
    return value if isinstance(value, dict) else {}


def _is_number(value):
    """Whether a value is a number rather than something YAML merely allows.

    ``bool`` is excluded on purpose: it is a subclass of ``int`` in Python, so a stage
    written as ``level: true`` would otherwise validate and then sort as 1.

    So are ``.nan`` and ``.inf``, which YAML represents and which are floats to
    ``isinstance``. A nan level compares False against everything, so it neither sorts nor
    brackets: a ladder containing one silently stops being ordered, and a demand can land
    anywhere in it.

    Args:
        value (object): the parsed value

    Returns:
        bool: True for a finite int or float that is not a bool
    """
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _check_no_unknown_keys(where, mapping, allowed, errors) -> None:
    """Refuse keys a section does not define.

    Args:
        where (str): the section's position, for the message
        mapping (dict): the section as parsed
        allowed (frozenset): every key the section defines
        errors (list): appended to with any problems found
    """
    unknown = set(mapping) - allowed
    if unknown:
        errors.append(f"{where}: unknown key(s): {_render_names(unknown)}")


def _check_mapping_of(document, key, errors, required_fields, optional_numbers=(), allowed=frozenset()):
    """Check one mapping-of-mappings section: inputs, devices.

    Args:
        document (dict): the control document
        key (str): the section's key
        errors (list): appended to with any problems found
        required_fields (tuple): field names each entry must carry as a non-empty string
        optional_numbers (tuple): field names that must be positive numbers if present
        allowed (frozenset): every key an entry may carry; anything else is refused

    Returns:
        dict: the section, or an empty mapping when it was missing or the wrong shape
    """
    section = document.get(key)
    if section is None:
        return {}
    if not isinstance(section, dict):
        errors.append(f"{key}: must be a mapping, got {type(section).__name__}")
        return {}
    for entry_name, entry in section.items():
        if not isinstance(entry_name, str):
            # Reported rather than rendered: an operator who wrote `1:` needs telling
            # that the name is the problem, not shown a message about a key called 1.
            errors.append(f"{key}: entry names must be strings, got {entry_name!r}")
            continue
        where = f"{key}[{entry_name!r}]"
        if not isinstance(entry, dict):
            errors.append(f"{where}: must be a mapping, got {type(entry).__name__}")
            continue
        for field in required_fields:
            value = entry.get(field)
            if not isinstance(value, str) or not value.strip():
                errors.append(f"{where}: {field} is required and must be a non-empty string")
        for field in optional_numbers:
            if field in entry and not (_is_number(entry[field]) and entry[field] > 0):
                errors.append(f"{where}: {field} must be a positive number, got {entry[field]!r}")
        _check_no_unknown_keys(where, entry, allowed, errors)
    return section


def _check_pid(document, errors) -> None:
    """Check the pid section's shape, not its rules.

    Args:
        document (dict): the control document
        errors (list): appended to with any problems found
    """
    pid = document.get("pid")
    if not isinstance(pid, dict):
        if pid is not None:
            errors.append(f"pid: must be a mapping, got {type(pid).__name__}")
        return
    if not isinstance(pid.get("setpoint"), str) or not pid["setpoint"].strip():
        errors.append("pid.setpoint: is required and must be a rule expression")
    for field in ("kp", "ki", "kd"):
        if field in pid and not _is_number(pid[field]):
            errors.append(f"pid.{field}: must be a number, got {pid[field]!r}")
    # A number as well as a rule, unlike every other slot, because the plain form - one
    # figure read off the history - is the commoner one, and `starting_output: 0.5` refused
    # as "not a rule" would be a trap set by YAML rather than by anything the operator meant.
    if "starting_output" in pid:
        value = pid["starting_output"]
        if not ((isinstance(value, str) and value.strip()) or _is_number(value)):
            errors.append(f"pid.starting_output: must be a number or a rule expression, got {value!r}")
    _check_no_unknown_keys("pid", pid, PID_KEYS, errors)


def _check_stages(document, devices, errors) -> None:
    """Check the output section and its stage ladder.

    Every stage must assign every device the control owns. Omission is how a heater
    silently stays on: a stage that simply does not mention a device says nothing about
    what that device should be doing, and the operator reading the ladder would assume
    it was off.

    Args:
        document (dict): the control document
        devices (dict): the validated devices section, for cross-checking
        errors (list): appended to with any problems found
    """
    output = document.get("output")
    if not isinstance(output, dict):
        if output is not None:
            errors.append(f"output: must be a mapping, got {type(output).__name__}")
        return

    _check_no_unknown_keys("output", output, OUTPUT_KEYS, errors)
    for field in ("cycle_seconds", "min_transition_seconds"):
        if field in output and not (_is_number(output[field]) and output[field] > 0):
            errors.append(f"output.{field}: must be a positive number, got {output[field]!r}")
    if "max_level" in output and not isinstance(output["max_level"], str):
        errors.append("output.max_level: must be a rule expression")

    stages = output.get("stages")
    if not isinstance(stages, list) or not stages:
        errors.append("output.stages: must be a non-empty list")
        return

    device_names = set(devices)
    driven = parameter_devices(devices)
    for index, stage in enumerate(stages):
        _check_one_stage(f"output.stages[{index}]", stage, device_names, driven, errors)


#: What a device declaration says that does *not* change the meaning of a state recorded
#: against it. A transition minimum is a promise about how often the device may move, not
#: about what the recorded value means, so editing it must not discard the record and with it
#: the very timing the setting is about.
_DEVICE_IRRELEVANT = frozenset({"min_transition_seconds", "power"})


def device_identity(spec):
    """Return what a recorded state for this device is only meaningful against.

    **Everything the declaration says, less a named few**, for the reason the loop's own
    fingerprint is built that way: this started as "the parameter", became "the parameter and
    the actuator" a review later, and there is no reason to think that list was finished.

    A recorded state is a number or a boolean, and it means something only alongside what it
    was sent to and how that thing is driven - 40 is a percentage or a colour temperature, and
    it belongs to one bulb on one bridge rather than to the name in the document that happened
    to point there.

    Args:
        spec (dict): the device's declaration, or anything at all

    Returns:
        tuple: a comparable identity, empty where the declaration is unusable
    """
    if not isinstance(spec, dict):
        return ()
    return tuple(sorted((key, str(value)) for key, value in spec.items() if key not in _DEVICE_IRRELEVANT))


def holdable_value(state):
    """Whether a recorded state is one a driven device could be pinned to.

    A driven device holds a number, so a boolean or a non-finite value is a record of
    something that never happened - a leftover from when the device was switched, or a file
    somebody edited. Shared rather than restated: `_hold` decides whether to pin and
    `get_control_state` reports what is held, and when those two asked the question
    separately they gave different answers.

    Args:
        state (object): the value as it was recorded

    Returns:
        bool: True where it can be commanded again
    """
    return isinstance(state, (int, float)) and not isinstance(state, bool) and math.isfinite(state)


def held_by_minimum(frozen, driven, states):
    """Return the devices their ``min_transition_seconds`` does not allow to change this cycle.

    Frozen, and for a driven device a recorded value it could actually be pinned to - the other
    half of what `_hold` requires. **Whether it was allowed to change, not whether it did.** A
    frozen switched device in states no rung describes is moved anyway, since there is no rung
    that keeps it where it is; it is still held, and its changes say the minimum was overridden.
    Shared by `get_control_state`'s ``held_by_minimum`` and the record's ``held``, so the two
    cannot come to mean different things.

    Args:
        frozen (set): devices still inside their minimum
        driven (dict or set): the devices set to a value rather than switched
        states (dict): device name -> the state it was last commanded to

    Returns:
        set: the devices held
    """
    return {device for device in frozen if device not in driven or holdable_value(states.get(device))}


def parameter_devices(devices):
    """Return the devices driven by a continuous parameter rather than switched.

    One place, because four readers need the same answer and disagreeing about which devices
    are dimmers and which are switches would have a stage validated one way and commanded
    another.

    Args:
        devices (dict or None): the devices section

    Returns:
        dict: device name -> the parameter it is driven by
    """
    return {
        name: spec["parameter"]
        for name, spec in (devices or {}).items()
        if isinstance(spec, dict) and isinstance(spec.get("parameter"), str) and spec["parameter"].strip()
    }


def _check_one_stage(where, stage, device_names, driven, errors) -> None:
    """Check a single rung of the ladder.

    Args:
        where (str): the stage's position, for the message
        stage (object): the parsed stage
        device_names (set): the devices this control owns
        driven (dict): device name -> parameter, for the ones set to a value rather than
            switched, whose rung entries are numbers instead of true/false
        errors (list): appended to with any problems found
    """
    if not isinstance(stage, dict):
        errors.append(f"{where}: must be a mapping, got {type(stage).__name__}")
        return
    _check_no_unknown_keys(where, stage, STAGE_KEYS, errors)
    if not _is_number(stage.get("level")):
        errors.append(f"{where}.level: is required and must be a number")
    assignments = stage.get("set")
    if not isinstance(assignments, dict):
        errors.append(f"{where}.set: is required and must be a mapping of device to state")
        return
    unknown = set(assignments) - device_names
    if unknown:
        errors.append(f"{where}.set: names no such device: {_render_names(unknown)}")
    missing = device_names - set(assignments)
    if missing:
        errors.append(
            f"{where}.set: does not say what to do with {_render_names(missing)} - every stage must assign every device"
        )
    # **The state must be a real boolean, and this is the dangerous direction.** The loop
    # commands `on=bool(state)`, and every non-empty string is truthy - so a quoted
    # `"false"` or `"no"`, which is what somebody writes when they are being careful with
    # YAML, energised the device. On the level 0 rung that turned the everything-off rung
    # into an everything-on rung, and it passed --check-config clean. Unquoted `off`/`no`/
    # `false` are YAML booleans and were always right; quoting them silently inverted the
    # meaning. `level` above has been guarded against the same class since it was written.
    switched = device_names - set(driven)
    wrong = {name for name, state in assignments.items() if name in switched and not isinstance(state, bool)}
    if wrong:
        errors.append(
            f"{where}.set: must be true or false for {_render_names(wrong)} - "
            f"a quoted 'false' is a string, and every non-empty string switches the device on"
        )
    # A driven device takes a value on its parameter instead. The *range* belongs to the far
    # end - a percentage and a colour temperature have nothing in common - so it is checked
    # there, where the refusal can name the device and say what it can do.
    unusable = {
        name for name, state in assignments.items() if name in driven and not (_is_number(state) and state >= 0)
    }
    if unusable:
        errors.append(
            f"{where}.set: must be a number for {_render_names(unusable)}, which "
            f"{'is' if len(unusable) == 1 else 'are'} set to a value rather than switched"
        )


def _check_acting(document, errors) -> None:
    """Check when a control may act: its period, its gate and its safe state.

    Args:
        document (dict): the control document
        errors (list): appended to with any problems found
    """
    acting = document.get("acting")
    if acting is not None and not isinstance(acting, dict):
        errors.append(f"acting: must be a mapping, got {type(acting).__name__}")
        return
    acting = acting or {}
    _check_no_unknown_keys("acting", acting, ACTING_KEYS, errors)
    if "when" in acting and not isinstance(acting["when"], str):
        errors.append("acting.when: must be a rule expression")
    safe_state = acting.get("safe_state", SAFE_STATE_UNENERGISED)
    before = len(errors)
    _check_safe_state("acting.safe_state", safe_state, errors)
    if len(errors) == before:
        _check_state_reaches_the_devices("acting.safe_state", safe_state, document, errors)
    _check_active_period(document, errors)


def _check_active_period(document, errors) -> None:
    """Check the active period's shape and its time format.

    Args:
        document (dict): the control document
        errors (list): appended to with any problems found
    """
    period = section(document, "acting").get("period")
    if period is None:
        return
    if not isinstance(period, dict):
        errors.append(f"acting.period: must be a mapping, got {type(period).__name__}")
        return
    _check_no_unknown_keys("acting.period", period, ACTIVE_PERIOD_KEYS, errors)
    if "also_when" in period and not isinstance(period["also_when"], str):
        errors.append("acting.period.also_when: must be a rule expression")
    for field in ("from", "to"):
        value = period.get(field)
        # fullmatch: `$` matches before a trailing newline, so "23:35\n" passed this and
        # became an active-period boundary carrying a line break.
        if not isinstance(value, str) or not re.fullmatch(CLOCK_TIME_PATTERN, value):
            errors.append(
                f"acting.period.{field}: is required and must be a 24-hour HH:MM time, got {value!r}"
                + (_unquoted_time_hint(value) if isinstance(value, int) and not isinstance(value, bool) else "")
            )
    end_state = period.get("end_state", SAFE_STATE_UNENERGISED)
    before = len(errors)
    _check_safe_state("acting.period.end_state", end_state, errors)
    if len(errors) == before:
        # Only where the value itself is usable: asking the runtime about a state already
        # known to be wrong would name the same fault twice in different words.
        _check_state_reaches_the_devices("acting.period.end_state", end_state, document, errors)


def _check_plan(document, devices, errors) -> None:
    """Check the plan section, and what having one asks of the rest of the document.

    A plan needs each device's draw to cost a step, and something to plan towards: a limit on
    the reading, or a penalty pricing it. It plans in steps no shorter than a cycle, because the setpoint it sets is
    followed for a cycle at a time. Where the devices are left unchanged while the control may
    not act, it needs to know in advance which steps those are.

    Args:
        document (dict): the control document
        devices (dict): the validated devices section
        errors (list): appended to with any problems found
    """
    plan = document.get("plan")
    if plan is None:
        return
    if not isinstance(plan, dict):
        errors.append(f"plan: must be a mapping, got {type(plan).__name__}")
        return
    _check_no_unknown_keys("plan", plan, PLAN_KEYS, errors)
    for field in ("step_minutes", "horizon_hours", "bias_hours"):
        if field in plan and not (_is_number(plan[field]) and 0 < plan[field] < math.inf):
            errors.append(f"plan.{field}: must be a positive number, got {plan[field]!r}")
    for field in ("lower", "upper", "cost", "penalty"):
        if field in plan and not isinstance(plan[field], str):
            errors.append(f"plan.{field}: must be a rule expression")
    if not any(key in plan for key in ("lower", "upper", "penalty")):
        errors.append(
            "plan: needs lower, upper or penalty - a limit on the reading, or a price on it, is what a plan "
            "plans towards"
        )
    _check_plan_step(document, plan, errors)
    _check_plan_knows_what_is_held(document, errors)
    _check_no_model_term_for_the_reading(document, errors)
    driven = parameter_devices(devices)
    for name, spec in devices.items():
        if isinstance(spec, dict):
            _check_power(name, spec, name in driven, document, errors)


def _check_no_model_term_for_the_reading(document, errors) -> None:
    """Refuse a model term for the input ``controls`` names, which a plan has no future value of.

    Args:
        document (dict): the control document
        errors (list): appended to with any problems found
    """
    from johomu.lookahead import controlled_input, controlled_model_term_problem

    controlled = controlled_input(document)
    if controlled is not None and controlled in section(section(document, "model"), "inputs"):
        errors.append(f"model.inputs.{controlled}: {controlled_model_term_problem(controlled)}")


def _check_plan_step(document, plan, errors) -> None:
    """Refuse a plan step shorter than a cycle, or a horizon shorter than two steps.

    Args:
        document (dict): the control document
        plan (dict): its plan section
        errors (list): appended to with any problems found
    """
    step = plan.get("step_minutes", DEFAULT_PLAN_STEP_MINUTES)
    cycle = section(document, "output").get("cycle_seconds", DEFAULT_CYCLE_SECONDS)
    if _is_number(step) and _is_number(cycle) and 0 < step * 60 < cycle:
        errors.append(
            f"plan.step_minutes: is {step!r}, shorter than output.cycle_seconds ({cycle!r}s); the setpoint a "
            f"plan sets is followed for a whole cycle, so a step must be at least one"
        )
    # Two steps, not one: a plan needs one whole step after the next boundary, which can be
    # almost a step away, so a horizon shorter than two plans only in the cycles that happen to
    # start near a boundary.
    horizon = plan.get("horizon_hours")
    if _is_number(step) and _is_number(horizon) and 0 < horizon * 60 < 2 * step:
        errors.append(
            f"plan.horizon_hours: is {horizon!r}, shorter than two {step!r}-minute steps; a plan needs one whole "
            f"step after the next step boundary, so make it at least two"
        )


def _check_plan_knows_what_is_held(document, errors) -> None:
    """Refuse a plan whose devices are left unchanged where it cannot know when that happens.

    Left unchanged, the devices run whatever the plan last chose before the control stopped
    acting, and the planner models that where the steps the control may not act at are known in
    advance. Where the gate reads the controlled reading, they depend on the reading the plan
    predicts, and which steps hold what cannot be known before choosing them.

    See :func:`_plan_closing_state` for which state that is, and when there is none.

    Args:
        document (dict): the control document
        errors (list): appended to with any problems found
    """
    from johomu.lookahead import gate_reads_reading

    if _plan_closing_state(document) == SAFE_STATE_LEAVE_UNCHANGED and gate_reads_reading(document):
        errors.append(
            "plan: the devices are left unchanged while the control may not act, and whether it acts depends on "
            f"the reading {CONTROLLED_KEY} gives, so a plan cannot know in advance which steps hold what; use "
            f"{SAFE_STATE_UNENERGISED!r}, {SAFE_STATE_ENERGISED!r} or a value, or a gate on something else"
        )


def _plan_closing_state(document):
    """Return the state a plan costs at steps where the control may not act, or None.

    The active period's ``end_state`` where there is a period; ``acting.safe_state`` where only
    ``acting.when`` can stop the control; None where nothing can, because such a control always
    acts and its safe state then governs only startup, failure and shutdown, none of which a plan
    costs. As the gate has it, in ``closing_state()``.

    Args:
        document (dict): the control document

    Returns:
        str or float or None: the state
    """
    acting = section(document, "acting")
    period = acting.get("period")
    if isinstance(period, dict):
        return period.get("end_state", SAFE_STATE_UNENERGISED)
    if acting.get("when") is not None:
        return acting.get("safe_state", SAFE_STATE_UNENERGISED)
    return None


def _values_states_give(name, document):
    """Return the value the plan's closing state sets a driven device to, as a list.

    Through the gate's own ``commands_for``, so a named state counts as the value it commands:
    ``unenergised`` is 0, and ``energised`` the parameter's full scale where that is known
    without asking the device. Only the closing state a plan costs: see
    :func:`_plan_closing_state`.

    Args:
        name (str): the device
        document (dict): the control document

    Returns:
        list: the value, or nothing
    """
    from johomu.gating import commands_for

    state = _plan_closing_state(document)
    if state is None:
        return []
    try:
        commanded = commands_for(state, document.get("devices") or {})
    except ConfigError:
        # A state that is unusable, or a full scale only the device can say, is reported, or
        # checked at the far end, elsewhere.
        return []
    return [commanded[name]] if commanded is not None and _is_number(commanded.get(name)) else []


def _power_table(power):
    """Return a driven device's power table with its values as numbers, or None where it is not one.

    **A key may arrive as text.** A document saved over MCP is JSON, whose object keys are always
    strings, so ``{0: 0, 100: 40}`` written in YAML arrives as ``{"0": 0, "100": 40}`` from a
    client, and a read-modify-write of a YAML document turns one into the other. The planner
    reads keys with ``float()`` too, so a key is a value wherever it reads as a finite number.

    Args:
        power (object): the ``power`` as written

    Returns:
        dict or None: value -> draw, or None where it is not a mapping of numbers to draws of at
        least zero
    """
    if not isinstance(power, dict):
        return None
    table = {}
    for value, drawn in power.items():
        if isinstance(value, bool) or not (_is_number(drawn) and drawn >= 0):
            return None
        try:
            number = float(value)
        except (TypeError, ValueError):
            return None
        if not math.isfinite(number):
            return None
        table[number] = drawn
    return table


def _check_power(name, spec, driven, document, errors) -> None:
    """Check one device's ``power``, which a plan needs to cost a step.

    Args:
        name (str): the device's name
        spec (dict): its declaration
        driven (bool): whether it is set to a value rather than switched
        document (dict): the control document, for the values its stages and states give it
        errors (list): appended to with any problems found
    """
    where = f"devices[{name!r}].power"
    power = spec.get("power")
    if power is None:
        errors.append(f"{where}: is required where there is a plan, to cost the steps it plans")
        return
    if not driven:
        if not (_is_number(power) and 0 <= power < math.inf):
            errors.append(f"{where}: must be a number of at least zero, its draw when on; got {power!r}")
        return
    table = _power_table(power)
    if table is None or len(table) < 2:
        errors.append(
            f"{where}: must map at least two of its values to what it draws there, such as {{0: 0, 100: 40}}, "
            f"because it is set to a value; got {power!r}"
        )
        return
    low, high = min(table), max(table)
    values = [
        stage["set"][name]
        for stage in section(document, "output").get("stages") or []
        if isinstance(stage, dict) and isinstance(stage.get("set"), dict) and _is_number(stage["set"].get(name))
    ]
    values += _values_states_give(name, document)
    outside = sorted({value for value in values if not low <= value <= high})
    if outside:
        errors.append(
            f"{where}: runs {low:g} to {high:g}, but the device is set to {render_values(outside)}; a draw "
            f"outside the table would be a guess"
        )


def _unquoted_time_hint(value):
    """Return the explanation for a time that YAML turned into a number, or nothing.

    **An unquoted `23:35` is the integer 1415.** YAML 1.1 reads a colon-separated number as
    sexagesimal, so an hour with no leading zero becomes minutes-since-midnight while
    `05:25` survives as the string it looks like - which is why the shipped examples appear
    to quote inconsistently and why a hand-edited document can fail on one boundary and not
    the other. Without this, the error reads "got 1415" against a document that plainly says
    23:35, and the reader has to know the trap to see it.

    Args:
        value (int): what the document holds

    Returns:
        str: a sentence naming the cause, empty where the number is not a plausible time
    """
    hours, minutes = divmod(value, 60)
    if not 0 <= value < 24 * 60 or minutes > 59:
        return ""
    return (
        f". An unquoted {hours:02d}:{minutes:02d} is read by YAML as the number {value}, "
        f"because a colon-separated value with no leading zero is sexagesimal - quote it"
    )


def _check_timezone_and_parameters(document, errors) -> None:
    """Check the time zone name and the adjustable parameter block.

    The time zone is validated by asking the platform's database rather than matching a
    pattern, because a plausible-looking name that no database knows is exactly the case
    that would otherwise fail at the first daylight-saving boundary instead of at load.

    Args:
        document (dict): the parsed document
        errors (list): appended to with any problems found
    """
    timezone = document.get("timezone")
    if timezone is not None:
        try:
            ZoneInfo(timezone)
        except (ZoneInfoNotFoundError, ValueError, TypeError):
            errors.append(f"timezone: {timezone!r} is not a known time zone name")

    parameters = document.get("parameters")
    if parameters is None:
        return
    if not isinstance(parameters, dict):
        errors.append(f"parameters: must be a mapping, got {type(parameters).__name__}")
        return
    for parameter, value in parameters.items():
        if not _is_number(value):
            errors.append(f"parameters[{parameter!r}]: must be a number, got {value!r}")


def _check_model(document, errors) -> None:
    """Check the model section: numbers, and a term per device or input by name.

    A term naming no device or input is a warning rather than a refusal (see
    :func:`_warn_about_the_model`): a 7.0 document could hold one in ``parameters``, where it
    did nothing, and refusing it now would stop a control that ran.

    Args:
        document (dict): the control document
        errors (list): appended to with any problems found
    """
    model = document.get("model")
    if model is None:
        return
    if not isinstance(model, dict):
        errors.append(f"model: must be a mapping, got {type(model).__name__}")
        return
    _check_no_unknown_keys("model", model, MODEL_KEYS, errors)
    for key in MODEL_RULE_NAMES:
        if key in model and not _is_number(model[key]):
            errors.append(f"model.{key}: must be a number, got {model[key]!r}")
    for key in ("devices", "inputs"):
        terms = model.get(key)
        if terms is None:
            continue
        if not isinstance(terms, dict):
            errors.append(f"model.{key}: must be a mapping of name -> number, got {type(terms).__name__}")
            continue
        for name, value in terms.items():
            if not _is_number(value):
                errors.append(f"model.{key}[{name!r}]: must be a number, got {value!r}")


def _check_scalars(name, document, errors) -> None:
    """Check the document's own top-level values, as distinct from its sections.

    Args:
        name (str): the control's name, taken from the filename
        document (dict): the parsed document
        errors (list): appended to with any problems found
    """
    if "name" in document and document["name"] != name:
        # The filename is the identity; a name key that disagrees means one of the two is
        # about a different control, and guessing which would be worse than refusing.
        errors.append(f"name: is {document['name']!r} but the file is named {name!r}")
    if "enabled" in document and not isinstance(document["enabled"], bool):
        errors.append(f"enabled: must be true or false, got {document['enabled']!r}")
    controlled = document.get(CONTROLLED_KEY)
    if controlled is not None and (not isinstance(controlled, str) or not controlled.strip()):
        errors.append(f"{CONTROLLED_KEY}: must be a rule expression giving the reading the control holds")

    _check_timezone_and_parameters(document, errors)
    _check_model(document, errors)


def validate_control(name, document, settings=None):
    """Check one control document completely: its shape, then its rules, then its sources.

    The one call a caller should make. Everything that reads a stored document goes
    through here - ``--check-config``, the supervisor, a control process starting, the
    test harness - so that "is this document usable" has a single answer rather than each
    caller assembling its own and getting a different one.

    Three halves, each answering a question the others cannot:
    :func:`validate_control_structure` for the shape the store requires,
    :func:`validate_control_rules` for what the rule parser will accept, and
    :func:`validate_control_sources` for whether the sources named exist and can do what is
    asked of them. A caller wanting only one of those can call it directly.

    Args:
        name (str): the control's name, which its ``name`` key must agree with
        document (dict): the parsed document
        settings (dict or None): the parsed settings, so a source can be checked against
            this installation and not only against the build. Omitted means structural and
            rule validity only; every caller that could actually run the control passes it.

    Returns:
        list: human-readable problems, empty when the document is sound
    """
    return (
        validate_control_structure(name, document)
        + validate_control_rules(document)
        + validate_control_sources(document, settings)
    )


def validate_control_sources(document, settings=None):
    """Check that every source a control names exists and can do what is asked of it.

    The third half, and the one that asks a question the document cannot answer about
    itself: whether ``hue`` is a source this build knows, and whether it can switch a
    device, are facts about the code rather than about the file.

    **A devices entry needs more than a readable source.** ``MCP_ACTUATES_DEVICES`` is the
    narrow claim - this source can switch a named device on and off - and it is not implied
    by a source being writable at all. Without this check, a control naming a source that
    cannot actuate passed ``--check-config``, started, and failed on its first command, a
    cycle window after being told the configuration was fine.

    Structure is not re-reported here. A section that is not a mapping, an entry that is
    not a mapping, a missing or non-string ``source``: each is named precisely by the
    structural check, and saying it twice has an operator looking for two faults.

    Args:
        document (dict): the parsed document
        settings (dict or None): the parsed settings, for the configured-here check;
            omitted means the build-level checks only

    Returns:
        list: human-readable problems, empty where every source named can do its job
    """
    errors = []
    for key, must_actuate in (("inputs", False), ("devices", True)):
        entries = document.get(key)
        if not isinstance(entries, dict):
            continue
        for entry_name, entry in sorted(entries.items(), key=lambda item: str(item[0])):
            # An entry name that is not a string is the structural check's to report, and it
            # does. Reporting a source fault against it as well would name the same broken
            # key twice, in two different vocabularies.
            if not isinstance(entry_name, str) or not isinstance(entry, dict):
                continue
            _check_entry_source(f"{key}[{entry_name!r}]", entry, must_actuate, settings, errors)
    if settings is not None:
        _check_plan_inputs(document, settings, errors)
    return errors


def _check_rules_on_the_reading(document, plan, errors) -> None:
    """Refuse a rule a plan cannot work out ahead because it reads the controlled reading.

    The plan predicts the reading ``controls`` gives. A gate, a cap or a cost that reads the one
    input ``controls`` names is worked out at the reading the plan predicts. A limit cannot
    be: the plan keeps the reading within its limits by predicting it, so a limit that moved
    with the reading would have no fixed place to keep it. And where ``controls`` combines
    several inputs, none of them is the reading, so no rule the plan works out ahead may read
    one.

    Args:
        document (dict): the control document
        plan (dict): its plan section
        errors (list): appended to with any problems found
    """
    from johomu.lookahead import controlled_input, pid_inputs
    from johomu.plant_model import rule_reads

    steered = pid_inputs(document)
    if not steered:
        return
    names = rule_names(document)
    acting = section(document, "acting")
    period = section(acting, "period")
    for where, text in (("plan.lower", plan.get("lower")), ("plan.upper", plan.get("upper"))):
        read = sorted(rule_reads(text, names) & steered) if isinstance(text, str) else []
        if read:
            errors.append(
                f"{where}: reads {_render_names(read)}, which {CONTROLLED_KEY} reads; the plan keeps the reading "
                f"within its limits by predicting it, so a limit is a rule on everything else"
            )
    if controlled_input(document) is not None:
        return
    cap = section(document, "output").get("max_level")
    ahead = [
        ("plan.cost", plan.get("cost")),
        ("plan.penalty", plan.get("penalty")),
        ("acting.when", acting.get("when")),
        ("acting.period.also_when", period.get("also_when")),
        ("output.max_level", cap),
    ]
    for where, text in ahead:
        read = sorted(rule_reads(text, names) & steered) if isinstance(text, str) else []
        if read:
            errors.append(
                f"{where}: reads {_render_names(read)}, which {CONTROLLED_KEY} combines into the reading; the plan "
                f"predicts the reading, not the inputs it is made of, so it cannot work this rule out ahead. "
                f"Have {CONTROLLED_KEY} name a single input, or write the rule without it"
            )


def _check_plan_inputs(document, settings, errors) -> None:
    """Check that a plan has a value for every input it reads at future steps.

    Each needs a forecast this installation collects, a ``fallback``, or to be the clock; and
    where none of those it reads is forecast, nothing bounds the horizon but
    ``plan.horizon_hours``. Said here rather than left to the first cycle, where the control
    would quietly run on its setpoint rule for ever.

    Args:
        document (dict): the control document
        settings (dict): the parsed settings
        errors (list): appended to with any problems found
    """
    from johomu.general import source_class
    from johomu.lookahead import forecast_of, inputs_read

    plan = document.get("plan")
    inputs = document.get("inputs")
    if not isinstance(plan, dict) or not isinstance(inputs, dict):
        return
    forecast = False
    for name in sorted(inputs_read(document)):
        spec = inputs[name]
        if not isinstance(spec, dict) or is_clock_input(spec) or not isinstance(spec.get("source"), str):
            continue
        try:
            handler = source_class(spec["source"])
        except ConfigError:
            continue  # named by the source check above
        if forecast_of(handler, settings.get(spec["source"].lower()), spec) is not None:
            forecast = True
        elif "fallback" not in spec:
            errors.append(_no_forecast_ahead(name, spec, handler))
    if not forecast and "horizon_hours" not in plan:
        errors.append(
            "plan.horizon_hours: is required, because the plan reads no input this installation forecasts, so "
            "nothing else says how far ahead to plan"
        )


def _no_forecast_ahead(name, spec, handler):
    """Say that a plan reads an input ahead with nothing to read it from, and what would fix it.

    Args:
        name (str): the input's name
        spec (dict): its declaration
        handler (type): its source's class

    Returns:
        str: the problem, naming the setting that would collect values ahead where there is one
    """
    from johomu.general import FORECAST_LEADS_KEY

    where = f"inputs[{name!r}]: the plan reads it at future steps"
    source = spec["source"]
    side = handler.side_input_of(spec.get("field"))
    if side is not None and side.ahead_hours is None:
        return f"{where}, but {side.measurement!r} holds nothing ahead and it has no fallback; give it one"
    if side is not None:
        switch = f"collect it ahead with {source.lower()}.{side.setting}"
    elif handler.PUBLISHED_SETTING is not None and spec.get("field") in handler.PUBLISHED_FIELDS:
        switch = f"collect its published values ahead with {source.lower()}.{handler.PUBLISHED_SETTING}"
    elif handler.FORECAST_MAX_LEAD_HOURS is not None:
        switch = f"collect its forecast with {source.lower()}.{FORECAST_LEADS_KEY}"
    else:
        # Pointing at a setting for a source that has none sends the author to look for
        # something that does not exist.
        return f"{where}, but {source!r} has no forecasts and it has no fallback; give it one"
    why = f"{source!r} collects no forecast of {spec.get('field')!r} here"
    return f"{where}, but {why} and it has no fallback; give it a fallback, or {switch}"


def _check_entry_source(where, entry, must_actuate, settings, errors) -> None:
    """Check one inputs or devices entry against the source it names.

    Args:
        where (str): the entry's position, for the message
        entry (dict): the entry
        must_actuate (bool): True for a devices entry, which has to switch something
        settings (dict or None): the parsed settings, or None for the build-level checks only
        errors (list): appended to with any problems found
    """
    from johomu.general import source_class

    source = entry.get("source")
    if not isinstance(source, str) or not source.strip():
        return
    if not must_actuate and is_clock_input(entry):
        # Built in, so there is no class, section or `sources:` entry to check, and its own
        # rules are the structural check's: `_check_clock_inputs`.
        return
    try:
        handler = source_class(source)
    except ConfigError:
        errors.append(f"{where}: source {source!r} is not one this build collects from{_forecast_source_hint(source)}")
        return
    if must_actuate and _check_actuation(where, entry, source, handler, errors):
        return
    unusable = (
        (_installation_problem(source, settings) if settings is not None else None)
        or (None if must_actuate else _forecast_input_problem(entry, handler, settings))
        or (None if must_actuate else _side_input_problem(entry, handler, settings))
    )
    if unusable:
        errors.append(f"{where}: {unusable}")


def _side_input_problem(entry, handler, settings):
    """Return why an input naming a field of a side measurement cannot be read, or None.

    A side measurement is collected only with its own switch on, so an input naming one of its
    fields with the switch off would never have a reading, and the control would sit unable to
    act with nothing in the document to say why. Said here, naming the switch.

    Args:
        entry (dict): the input's entry in the document
        handler (type): the source's class
        settings (dict or None): the parsed settings; None checks only the build

    Returns:
        str or None: the problem, or None where the field is not a side measurement's or is
            collected
    """
    side = handler.side_input_of(entry.get("field"))
    if side is None or settings is None:
        return None
    section = settings.get(entry["source"].lower())
    if not isinstance(section, dict) or handler.side_input_of(entry.get("field"), section) is not None:
        # A missing section is the installation check's to report, in its own words.
        return None
    return (
        f"field {entry['field']!r} is collected into {side.measurement!r} only with "
        f"{entry['source'].lower()}.{side.setting}: true, which this installation does not set"
    )


def _forecast_source_hint(source):
    """Return how to read a forecast or side measurement where a source is named as MCP names it, or nothing.

    The MCP tools offer a source's forecasts as ``<source>_forecast``, and each side measurement
    as ``<source>_<key>``, so an assistant that has browsed them reaches for that name here,
    where either is a field of the source itself.

    Args:
        source (str): the source the entry named

    Returns:
        str: the hint, starting with its separator, or an empty string
    """
    from johomu.general import FORECAST_SOURCE_SUFFIX, side_sources, source_class

    for parent, side in side_sources():
        if source.lower() == f"{parent}_{side.key}" and side.inputs:
            return (
                f"; {side.measurement!r} is read through source {parent!r} itself, so name source {parent!r} "
                f"and the field: {render_values(side.inputs)}"
            )
    base = source[: -len(FORECAST_SOURCE_SUFFIX)] if source.lower().endswith(FORECAST_SOURCE_SUFFIX) else None
    if not base:
        return ""
    try:
        source_class(base)
    except ConfigError:
        return ""
    return f"; its forecasts are fields of {base!r} itself, so name source {base!r} and the forecast field"


def _forecast_input_problem(entry, handler, settings):
    """Return why an input naming a forecast field cannot be read, or None.

    A forecast is read from what the installation collects and never fetched by the control,
    so everything a control acts on is in the history. A forecast this installation does not
    collect would therefore never have a reading, and the control would sit unable to act
    with nothing in the document to say why. Said here instead, where ``--check-config`` and
    a save over MCP both see it, naming the setting that would collect it.

    Args:
        entry (dict): the input's entry in the document
        handler (type): the source's class
        settings (dict or None): the parsed settings; None checks only what the build can
            forecast, not what this installation collects

    Returns:
        str or None: the problem, or None where the field is not a forecast or is collected
    """
    from johomu.general import FORECAST_LEADS_KEY
    from johomu.influx import forecast_field_parts

    field = entry.get("field")
    parts = forecast_field_parts(handler, field)
    if parts is None:
        return None
    base, lead = parts
    if handler.FORECAST_MAX_LEAD_HOURS is not None and lead > handler.FORECAST_MAX_LEAD_HOURS:
        return (
            f"field {field!r} is a forecast {lead} hours ahead, and {entry['source']!r} forecasts at "
            f"most {handler.FORECAST_MAX_LEAD_HOURS}"
        )
    if settings is None:
        return None
    section = settings.get(entry["source"].lower())
    if not isinstance(section, dict):
        # The missing section is the installation check's to report, in its own words.
        return None
    leads = handler.forecast_lead_hours_for(section)
    if lead not in leads:
        return (
            f"field {field!r} is a forecast {lead} hours ahead, which this installation does not "
            f"collect: add {lead} to {entry['source'].lower()}.{FORECAST_LEADS_KEY} "
            # Joined rather than rendered: render_values orders by repr, which puts 12 before 4,
            # and these are integers validate_settings has already checked.
            f"(now {', '.join(str(hours) for hours in leads) or 'none'}). A control reads only "
            f"forecasts that are collected"
        )
    if base not in handler.forecast_fields_for(section):
        return (
            f"field {field!r} is a forecast of {base!r}, which this installation does not forecast: "
            f"it forecasts {render_values(handler.forecast_fields_for(section))}. A control reads only "
            f"forecasts that are collected"
        )
    return None


def _installation_problem(source, settings):
    """Return why this installation cannot give a control this source, or None.

    Args:
        source (str): a source this build knows, any case
        settings (dict): the parsed settings

    Returns:
        str or None: the one problem to report
    """
    from johomu.general import disabled_source_problem, enabled_sources, source_block_problem

    # Before the section, because a disabled source's section is not one to judge: an
    # operator switches a source off by leaving it out of `sources:`, often with its section
    # still in place, and "fix the section" would send them the wrong way.
    disabled = disabled_source_problem(source, enabled_sources(settings))
    if disabled:
        return disabled
    # Knowing the class is not knowing the installation. Without this, a control naming
    # `hue` on a machine whose settings have no `hue` block passed --check-config, started,
    # and died on its first safe-state command - then again on every restart the backoff
    # allowed, each time reporting a fault that was really a missing settings section. The
    # same question settings validation already asks, asked with the same function so the
    # two cannot drift.
    return source_block_problem(source.lower(), settings)


def _check_actuation(where, entry, source, handler, errors):
    """Check a devices entry against what its source can actually do.

    Args:
        where (str): the entry's position, for the message
        entry (dict): the device's declaration
        source (str): the source it names
        handler (type): the source's class
        errors (list): appended to with any problems found

    Returns:
        bool: True where the source cannot actuate at all, so nothing further applies
    """
    _check_device_parameter(where, entry, source, handler, errors)
    if not getattr(handler, "MCP_ACTUATES_DEVICES", False):
        errors.append(f"{where}: source {source!r} cannot switch a device on and off, so a control cannot actuate it")
        return True
    return False


def _check_device_parameter(where, entry, source, handler, errors) -> None:
    """Refuse a device parameter the source does not understand.

    Whether a *particular* lamp is dimmable is a question for the bridge, asked at the moment
    of use, where the refusal can name the device. Whether the source drives brightness at all
    is a fact about the code, so it is answered here - the same split as the rest of this
    function, and it is the half `--check-config` can answer without touching anything.

    Args:
        where (str): the entry's position, for the message
        entry (dict): the device's declaration
        source (str): the source it names
        handler (type): the source's class
        errors (list): appended to with any problems found
    """
    if "parameter" not in entry:
        return
    parameter = entry["parameter"]
    drivable = getattr(handler, "MCP_DEVICE_PARAMETERS", ())
    if not isinstance(parameter, str) or not parameter.strip():
        errors.append(
            f"{where}: parameter must be a name where it is given, got {parameter!r} - "
            f"omit it entirely for a device that is only switched on and off"
        )
        return
    if parameter not in drivable:
        errors.append(
            f"{where}: source {source!r} cannot drive {parameter!r} - it drives "
            f"{_render_names(drivable) if drivable else 'nothing but on and off'}"
        )


def validate_control_rules(document):
    """Parse every rule a control declares, returning what would not parse.

    Separate from the structural check because the two are answered by different code: the
    store knows which keys must be present and what shape they take, and the parser knows
    what a rule may say. They were separate before this existed too - the difference is
    that the parser was only reached when a control process started, so a document with a
    malformed expression passed ``--check-config``, was written, and killed the control at
    startup instead.

    **Skipped entirely where a name source is unusable.** Names come from the ``inputs``,
    ``parameters`` and ``model`` sections, so without them every rule reports every name it
    uses as undeclared - a cascade of consequences from one fault the structural check
    already names precisely.

    Unusable means two different things, because one section is required and the others are
    not. ``inputs`` must be a mapping, and a document without it has none of the names its
    rules will read; ``parameters`` and ``model`` are optional, so an absent one is ordinary
    and must not suppress anything.

    Takes no ``name``: a rule does not know which control it is in, and every message here
    names its slot instead, which is what an operator needs to find it.

    Args:
        document (dict): the parsed document

    Returns:
        list: human-readable problems, empty when every rule parses
    """
    from johomu.rules import RuleSyntaxError, parse_rule

    for key in ("inputs", "parameters", "model"):
        section = document.get(key)
        if not isinstance(section, dict) and (key in REQUIRED_CONTROL_KEYS or section is not None):
            return []
    names = rule_names(document)
    errors = []
    for path, where, _optional, reads_setpoint in CONTROL_RULE_SLOTS:
        text = document
        for key in path:
            text = text.get(key) if isinstance(text, dict) else None
        # A slot that is absent, or holds something that is not text, is the structural
        # check's to report - and it already does, naming the same slot. Reporting it twice
        # would have an operator looking for two faults.
        if not isinstance(text, str):
            continue
        try:
            parse_rule(text, allowed_names=names + ((SETPOINT_NAME,) if reads_setpoint else ()))
        except RuleSyntaxError as exc:
            errors.append(f"{where}: {_setpoint_hint(text, names, where, reads_setpoint) or exc}")
    _check_no_fallback_steers(document, names, errors)
    if isinstance(document.get("plan"), dict):
        _check_rules_on_the_reading(document, document["plan"], errors)
    return errors


def _check_no_fallback_steers(document, names, errors) -> None:
    """Refuse a ``fallback`` on any input the ``controls`` rule reads.

    A fallback is a guess, and steering on a guessed measurement of the very thing being
    controlled is worse than stopping: the loop would drive the devices for as long as the
    reading stayed unusable, against a value nobody measured. Every other input only shapes
    the setpoint, a cap or a gate, where a value that errs safe is a sound answer.

    Which inputs the rule reads is asked of the parser rather than worked out from the text:
    the rule is parsed once without each input with a fallback, and a refusal means it reads
    that one.

    Args:
        document (dict): the control document, whose rules already parse
        names (tuple): the names the rules may read
        errors (list): appended to with any problems found
    """
    from johomu.rules import RuleSyntaxError, parse_rule

    text = document.get(CONTROLLED_KEY)
    if not isinstance(text, str):
        return
    try:
        parse_rule(text, allowed_names=names)
    except RuleSyntaxError:
        # Reported above, as a broken rule; it reads nothing a fallback could matter to.
        return
    inputs = document.get("inputs") or {}
    for name, spec in sorted(inputs.items(), key=lambda item: repr(item[0])):
        if not (isinstance(spec, dict) and "fallback" in spec):
            continue
        try:
            parse_rule(text, allowed_names=tuple(other for other in names if other != name))
        except RuleSyntaxError:
            errors.append(
                f"inputs[{name!r}]: has a fallback, but {CONTROLLED_KEY} reads it - steering on a guessed "
                f"measurement of the thing being controlled is worse than stopping, so a reading "
                f"the loop steers on goes to the safe state when it is unusable instead"
            )


def _setpoint_hint(text, names, where, reads_setpoint):
    """Return a clearer refusal for `setpoint` read where it does not exist, or None.

    The parser's own message calls it an undeclared name, which sends an operator to
    declare it - and declaring it is refused too, because the name is reserved. Said
    specifically instead, naming the slots that can read it.

    Args:
        text (str): the rule as written
        names (tuple): the declared names
        where (str): the slot, which decides the reason given
        reads_setpoint (bool): whether this slot may read it

    Returns:
        str or None: the message, or None where the fault is something else
    """
    from johomu.rules import RuleSyntaxError, parse_rule

    if reads_setpoint:
        return None
    try:
        parse_rule(text, allowed_names=names + (SETPOINT_NAME,))
    except RuleSyntaxError:
        return None
    readers = ", ".join(where for _path, where, _optional, reads in CONTROL_RULE_SLOTS if reads)
    reason = _SETPOINT_REFUSED.get(where, "this slot is not one of them")
    return f"reads {SETPOINT_NAME!r}, which only {readers} can read: here, {reason}"


def validate_control_structure(name, document):
    """Check one control document's shape, returning every problem found.

    Structure only. A rule expression is checked to be a string and nothing more: the
    parser reports its own syntax errors, so that a missing key and a malformed
    expression are each described by the code that understands them. See
    :func:`validate_control_rules` for the other half, and :func:`validate_control` for
    both together, which is what a caller normally wants.

    Every problem is collected rather than raising on the first, because an operator
    writing a control by hand would otherwise fix one typo per run.

    Args:
        name (str): the control's name, which its ``name`` key must agree with
        document (dict): the parsed document

    Returns:
        list: human-readable problems, empty when the document is structurally sound
    """
    errors = []

    unknown = set(document) - CONTROL_KEYS
    if unknown:
        errors.append(f"unknown key(s): {_render_names(unknown)}")
    for key in REQUIRED_CONTROL_KEYS:
        if key not in document:
            errors.append(f"{key}: is required")
        elif document[key] is None:
            # `inputs:` with nothing indented under it is a mapping key whose value is None,
            # so the presence check above is satisfied by a section that is not there. Every
            # shape check further down then treats None as "absent" and says nothing, and
            # the document passes with no inputs, no devices or no loop at all. Named as its
            # own case because the cause is almost always a block that was not indented,
            # which "is required" alone does not point at.
            errors.append(f"{key}: is required and has nothing under it")

    _check_scalars(name, document, errors)
    _check_inputs(document, errors)
    devices = _check_mapping_of(
        document, "devices", errors, ("source", "device"), ("min_transition_seconds",), DEVICE_KEYS
    )
    _check_no_name_is_both_an_input_and_a_parameter(document, errors)
    _check_no_name_is_reserved(document, errors)
    _check_instances_are_names("devices", devices, errors)
    _check_one_key_per_actuator(document, devices, errors)
    _check_pid(document, errors)
    _check_stages(document, devices, errors)
    _check_acting(document, errors)
    _check_plan(document, devices, errors)
    return errors


def _check_inputs(document, errors):
    """Check every declaration in a document's ``inputs`` section.

    Args:
        document (dict): the document, or anything holding an ``inputs`` mapping
        errors (list): appended to with any problems found

    Returns:
        dict: the section, or an empty mapping when it was missing or the wrong shape
    """
    inputs = _check_mapping_of(document, "inputs", errors, ("source", "field"), ("max_age",), INPUT_KEYS)
    _check_instances_are_names("inputs", inputs, errors)
    _check_clock_inputs(inputs, errors)
    _check_input_options(inputs, errors)
    return inputs


def input_problems(inputs):
    """Return every problem with some input declarations, checked as the store checks them.

    For declarations that arrive outside a control document, such as the extra fields a model
    fit is asked to read, so they are held to exactly what a declared input is.

    Args:
        inputs (dict): name -> input declaration

    Returns:
        list: human-readable problems, empty where every declaration is usable
    """
    errors: list = []
    _check_inputs({"inputs": inputs}, errors)
    return errors


def actuator_identity(spec):
    """Return what identifies one device entry at the far end, or None where it cannot.

    ``(source, instance, device)``, because that triple is what reaches the bridge: two
    entries differing only in an absent versus explicit instance are one actuator to it.

    **The source is lower-cased and the other two are not**, which follows what each one
    means rather than being a general tidy-up. ``source_class`` resolves a source name
    case-insensitively, so ``Hue`` and ``hue`` are one handler commanding one device - left
    verbatim they produced two identities and slipped past both the duplicate-device check
    and the one-enabled-owner rule. A device name is the bridge's own, and the bridge tells
    two lights apart by case. Folding it would invent a clash between two real devices, which
    is the opposite failure and the worse one, since it refuses a configuration that works.

    **An absent instance is not normalised here and is not comparable by equality.** ``None``
    means "the first configured target" (see ``Hue.bridge``), so an entry omitting it and one
    naming that bridge explicitly are the same actuator while comparing unequal. Resolving it
    would need the settings document, which validation does not have, so the comparison is
    done by :func:`actuators_may_be_one` rather than by matching tuples.

    Args:
        spec (object): a ``devices`` entry

    Returns:
        tuple or None: the identity, or None where the entry is unusable
    """
    if not isinstance(spec, dict):
        return None
    source, device = spec.get("source"), spec.get("device")
    if source is None or device is None:
        return None
    return (source.lower() if isinstance(source, str) else source, spec.get("instance"), device)


def actuators_may_be_one(first, second):
    """Whether two actuator identities may name the same physical device.

    Not equality, because an absent instance is ambiguous rather than distinct: ``None``
    means "the first configured target", so an entry that omits it and one that names that
    target explicitly are the same actuator and compare unequal. Resolving the default would
    need the settings document, which the validators do not have.

    So an absent instance is treated as possibly matching any instance of the same source and
    device. That errs toward refusing - two controls on different bridges, one of which omits
    its instance, are reported as a clash they may not have - and that is the right direction
    here: the alternative is two loops commanding one heater, and the refusal names the fix,
    which is to say which target each one means.

    Args:
        first (tuple): ``(source, instance, device)``
        second (tuple): the identity to compare it with

    Returns:
        bool: True where they may be one actuator
    """
    if first[0] != second[0] or first[2] != second[2]:
        return False
    return first[1] is None or second[1] is None or first[1] == second[1]


def control_is_enabled(document):
    """Whether a stored document will actuate.

    ``get(..., True)`` because an omitted key means enabled - the same reading
    :class:`johomu.gating.Gate` uses, and the one that decides whether devices move.

    Args:
        document (object): a parsed control document

    Returns:
        bool: True where the control is enabled
    """
    return isinstance(document, dict) and document.get("enabled", True) is True


def actuators_owned(document):
    """Return the actuator identities one control commands.

    Args:
        document (object): a parsed control document

    Returns:
        set: the identities, empty where the document has no usable devices section
    """
    devices = document.get("devices") if isinstance(document, dict) else None
    if not isinstance(devices, dict):
        return set()
    return {identity for identity in (actuator_identity(spec) for spec in devices.values()) if identity is not None}


def enabled_owner_of(actuators, documents, excluding=None):
    """Return the first enabled control already commanding any of these actuators.

    **One enabled control per actuator, ever.** Two loops sharing a heater fight: each runs
    its own PID against its own setpoint, each applies its own safe state, and whichever
    commanded last wins until the other's next cycle. Nothing in either one can detect it.

    Names are considered in sorted order so the answer does not depend on directory listing
    order - the same pair must give the same answer on every machine and every start.

    Args:
        actuators (set): the identities being claimed
        documents (dict): name to parsed document, the stored controls to check against
        excluding (str or None): a control to ignore, being the one doing the claiming

    Returns:
        tuple or None: ``(owner name, actuator)`` for the first clash, or None where there
        is none
    """
    for name in sorted(documents):
        if name == excluding or not control_is_enabled(documents[name]):
            continue
        for theirs in sorted(actuators_owned(documents[name]), key=repr):
            for ours in sorted(actuators, key=repr):
                if actuators_may_be_one(ours, theirs):
                    return name, ours
    return None


def control_warnings(document, settings=None):
    """Return what is worth saying about a valid control, without refusing it.

    Separate from validation because none of this makes a document wrong. A control that
    reads staler data than its own cycle still runs, still holds a target, and may well be
    exactly what its operator meant - a heater against an outdoor temperature that changes by
    the hour has no use for a fresher reading. It is only the *feedback* variable where the
    combination bites, and even then it is a judgement rather than a fault.

    Args:
        document (dict): a control document already known to be valid
        settings (dict or None): the parsed settings, for a source's own bounds

    Returns:
        list: human-readable warnings, empty where there is nothing to say
    """
    warnings = []
    _warn_about_stale_feedback(document, settings, warnings)
    _warn_about_the_model(document, warnings)
    _warn_about_the_plan(document, warnings)
    _warn_about_look_aheads(document, settings, warnings)
    return warnings


def _warn_about_the_model(document, warnings) -> None:
    """Warn about a model term naming no device or input, which has no effect.

    A warning and not a refusal: a 7.0 document held its model in ``parameters``, where a
    term for a device since removed did nothing and stopped nothing, and the move must not
    stop a control that ran.

    Args:
        document (dict): the control document
        warnings (list): appended to with anything worth saying
    """
    model = section(document, "model")
    for key in ("devices", "inputs"):
        declared = section(document, key)
        unknown = [name for name in section(model, key) if name not in declared]
        if unknown:
            warnings.append(
                f"model.{key}: {_render_names(unknown)} names no entry in {key}, so it has no effect; "
                f"remove it, or fit the model again"
            )


def _warn_about_the_plan(document, warnings) -> None:
    """Warn where a plan will not plan yet, or will plan in a way its author may not mean.

    **A limit that applies where the control can never act.** The plan puts keeping its limits
    before cost, so where a limit holds at times the control may not act and the plant cannot
    keep it there, the plan acts as hard as it can beforehand to shorten that breach. Written
    with the clock for the hours it matters, the same limit plans what was meant. Judged
    narrowly: an active period with nothing to widen it, and limits that read no clock input.

    **A penalty that does not read the reading** prices every plan the same at each step, so it
    changes nothing a plan chooses.

    Args:
        document (dict): the control document
        warnings (list): appended to with anything worth saying
    """
    plan = document.get("plan")
    if not isinstance(plan, dict):
        return
    model = section(document, "model")
    if not ("constant" in model and "self" in model):
        warnings.append(
            "plan: there is no model, so the control runs on its pid section until one is fitted "
            "(fit_control_model) and saved as the model section"
        )
    penalty = plan.get("penalty")
    if isinstance(penalty, str):
        from johomu.lookahead import controlled_input

        controlled = controlled_input(document)
        if controlled is None:
            warnings.append(
                f"plan.penalty: {CONTROLLED_KEY} combines several inputs, so the plan has no single input to "
                f"price and the penalty changes nothing it chooses. Have {CONTROLLED_KEY} name a single input, "
                f"or remove the penalty"
            )
        elif not _reads_any(penalty, rule_names(document), (controlled,)):
            warnings.append(
                f"plan.penalty: does not read {controlled!r}, the input {CONTROLLED_KEY} names, so it is the "
                f"same for every plan and changes nothing the plan chooses; write it on that input"
            )
    period = section(document, "acting").get("period")
    if not isinstance(period, dict) or "also_when" in period:
        return
    inputs = document.get("inputs") or {}
    clocks = tuple(name for name, spec in inputs.items() if isinstance(spec, dict) and is_clock_input(spec))
    for key in ("lower", "upper"):
        text = plan.get(key)
        if isinstance(text, str) and not _reads_any(text, rule_names(document), clocks):
            warnings.append(
                f"plan.{key}: applies around the clock, but the control acts only within its active period; "
                f"where the plant cannot hold it outside, the plan acts as hard as it can beforehand to shorten the "
                f"breach. Write it with a clock input for the hours it matters"
            )


def _warn_about_look_aheads(document, settings, warnings) -> None:
    """Warn where a plan reads an input whose field is a look-ahead.

    **At each step a look-ahead is the value that long after the step.** A field naming a lead,
    ``dew_point_2m_forecast_8h``, is the forecast eight hours on from whenever it is read: in a
    PID rule that is the point, acting now on what is coming. In what a plan reads at each step
    it is rarely what was meant: a floor written as ``dew_forecast_8h + 2`` holds each step to
    the dew point eight hours later. The field's own quantity is read at each step from the
    freshest forecast covering it.

    Args:
        document (dict): the control document
        settings (dict or None): the parsed settings, for which leads are collected; without
            them a field is judged by its name's shape
        warnings (list): appended to with anything worth saying
    """
    from johomu.influx import FORECAST_FIELD_RE
    from johomu.lookahead import inputs_read, is_look_ahead

    if not isinstance(document.get("plan"), dict):
        return
    inputs = document.get("inputs") or {}
    for name in sorted(inputs_read(document)):
        spec = inputs[name]
        field = spec.get("field") if isinstance(spec, dict) else None
        if not isinstance(field, str):
            continue
        shaped = FORECAST_FIELD_RE.fullmatch(field)
        if shaped is None or (settings is not None and not is_look_ahead(spec, settings)):
            continue
        base, lead = shaped.group("field"), shaped.group("hours")
        warnings.append(
            f"inputs.{name}: {field!r} is a look-ahead, so at each plan step it is the forecast {lead} hours after "
            f"the step, not at it; to plan with the value at each step, read {base!r} instead"
        )


def _reads_any(text, names, wanted):
    """Return whether a rule reads any of some names.

    Args:
        text (str): the rule
        names (tuple): every name it may read
        wanted (tuple): the names asked about

    Returns:
        bool: True where it reads at least one
    """
    from johomu.plant_model import rule_reads

    return bool(rule_reads(text, names) & set(wanted))


def _warn_about_stale_feedback(document, settings, warnings) -> None:
    """Warn where the loop acts faster than its own input can refresh.

    **A loop cannot react to what it cannot yet see.** Where the PID's input may be older
    than the window, the control acts, acts again, and acts a third time on one reading -
    each time on evidence that predates its own last command - then discovers it overshot and
    drives as hard the other way. The symptom is an oscillation that looks like too much gain,
    so the usual response is to detune until it stops, which buys stability by making the
    control slow instead of making it informed.

    Only the controlled reading. Every other input is an observation rather than feedback: an
    outdoor temperature, a dew point or a grid carbon figure is legitimately hours old, and
    warning about those would be noise that teaches people to skim warnings.

    Args:
        document (dict): the control document
        settings (dict or None): the parsed settings, for the source's own max_age default
        warnings (list): appended to with anything worth saying
    """
    from johomu.inputs import input_max_age

    feedback = document.get(CONTROLLED_KEY)
    spec = (section(document, "inputs").get(feedback)) if isinstance(feedback, str) else None
    if not isinstance(spec, dict):
        return
    cycle = section(document, "output").get("cycle_seconds", DEFAULT_CYCLE_SECONDS)
    if not (_is_number(cycle) and cycle > 0):
        return
    try:
        limit = input_max_age(spec, settings or {})
    except ConfigError:
        # Reported precisely by validation; a second complaint here would name one fault twice.
        return
    if limit < cycle * STALE_FEEDBACK_MULTIPLE:
        return
    warnings.append(
        f"inputs.{feedback}: may be up to {limit:.0f}s old while the loop acts every {cycle:.0f}s, "
        f"so it can command {limit / cycle:.0f} times before seeing the effect of the first. That "
        f"reads as too much gain and is usually met by detuning. Lower its max_age towards "
        f"output.cycle_seconds, or lengthen the cycle to match the data"
    )


def safe_state_problem(where, value):
    """Return why a safe or end state is unusable, or None where it is fine.

    **One predicate because there were three, and they disagreed.** The validator learned to
    accept a number when driven devices arrived; `Gate` and `parse_active_period` did not,
    so a document naming a safe state of 40 passed `--check-config` and every MCP tool, and
    then refused to start - with the code that handles the number sitting downstream, correct
    and unreachable.  A rule stated once cannot drift from itself.

    A number is permitted because a device driven by a parameter has more than two states to
    be left in: 40 for a lamp is 40%, and for a switched device in the same control it means
    on above zero. Negative and non-finite are refused here rather than at the far end, where
    the message would be about a bridge rather than about the document.

    Args:
        where (str): the setting's position, for the message
        value (object): what the document holds

    Returns:
        str or None: the problem, phrased for whoever reads it, or None
    """
    if _is_number(value):
        if value < 0:
            return f"{where}: a value must be at least zero, got {value!r}"
        return None
    if value not in BUILT_IN_SAFE_STATES:
        return f"{where}: must be one of {', '.join(BUILT_IN_SAFE_STATES)}, or a value to set, got {value!r}"
    return None


def _check_state_reaches_the_devices(where, value, document, errors) -> None:
    """Refuse a safe or end state the devices in this document cannot be put into.

    **By asking the runtime rather than restating its rule.** `energised` means full scale,
    and full scale is something only a percentage has: a light driven by `color_temp_k` has
    no "all of it", because 100 kelvin is not a bright light but a nonsense. `commands_for`
    knew that and refused at startup, while validation accepted the document and every MCP
    tool saved it - so the first sign of trouble was a control that would not run.

    Calling the real thing is what keeps the two from drifting a second time: any state the
    runtime will not build commands for is refused here, including ones added later that
    nobody remembers to mirror.

    Args:
        where (str): the setting's position, for the message
        value (object): what the document holds, already known to be a usable state
        document (dict): the parsed document, for its devices
        errors (list): appended to with any problems found
    """
    # Imported here because gating imports this module, and at module level that is circular.
    from johomu.gating import commands_for, static_full_scale

    devices = document.get("devices")
    if not isinstance(devices, dict) or not devices:
        # No devices, or a shape validation has already complained about. Nothing to ask.
        return
    try:
        commands_for(value, devices)
    except ConfigError as exc:
        errors.append(f"{where}: {exc}")
        return
    if not _is_number(value):
        return
    # **Only the bound a name settles.** A percentage runs 0 to 100 wherever it is
    # implemented, so 150 is a typo that can be refused here, while the caller is still
    # listening and can fix it. A colour temperature's range belongs to the bulb and is left
    # to the far end, which clamps it - there is nobody to tell at the moment a safe state is
    # asserted, and a control that will not start is a worse answer than a light at its
    # brightest.
    for device, entry in devices.items():
        if not isinstance(entry, dict):
            continue
        full = static_full_scale(entry.get("parameter"))
        if full is not None and value > full:
            errors.append(
                f"{where}: {value!r} is past the {full:g} that {entry['parameter']!r} tops out at, "
                f"for device {device!r}"
            )


def _check_safe_state(where, value, errors) -> None:
    """Refuse a safe or end state that is neither a named state nor a usable value.

    A number is permitted because a device driven by a parameter has more than two states to
    be left in: 40 for a lamp is 40%, and for a switched device in the same control it means
    on above zero. Negative and non-finite are refused here rather than at the far end, where
    the message would be about a bridge rather than about the document.

    Args:
        where (str): the setting's position, for the message
        value (object): what the document holds
        errors (list): appended to with any problems found
    """
    problem = safe_state_problem(where, value)
    if problem:
        errors.append(problem)


def _check_no_name_is_both_an_input_and_a_parameter(document, errors) -> None:
    """Refuse a name declared as an input and as a parameter.

    Two docstrings said the store already refused this - :func:`rule_names` and
    ``control_process.gather`` - and it did not. The consequence is silent: ``gather``
    builds the bindings as parameters and then overwrites them with inputs, so the constant
    the operator wrote is shadowed permanently by the live reading, the rules all evaluate,
    and nothing anywhere says the parameter is doing nothing. Adjusting it at runtime then
    changes nothing either, which is the point at which somebody starts doubting the
    machinery rather than the document.

    Refused rather than resolved by ordering, because there is no reading of the document
    where declaring one name twice is what somebody meant.

    Args:
        document (dict): the control document
        errors (list): appended to with any problems found
    """
    inputs = document.get("inputs")
    parameters = document.get("parameters")
    if not isinstance(inputs, dict):
        # Whichever is the wrong shape is reported by its own check, and a comparison
        # against something that is not a mapping would invent a second complaint.
        return
    if isinstance(parameters, dict):
        both = set(inputs) & set(parameters)
        if both:
            errors.append(
                f"inputs and parameters both declare {_render_names(both)}: a rule reads one set "
                f"of names, so the parameter would be shadowed by the reading and never used"
            )
    # The model's numbers are read by the names they had as parameters, so an input of one of
    # those names would shadow it in the same way.
    shadowed = set(inputs) & set(model_parameters(document))
    if shadowed:
        errors.append(f"inputs: {_render_names(shadowed)} is also the name a rule reads the model by; rename the input")


def _check_no_name_is_reserved(document, errors) -> None:
    """Refuse an input or parameter named :data:`SETPOINT_NAME`.

    A rule reading `setpoint` is given the setpoint as evaluated this cycle. A declared name
    of the same spelling would either shadow that or be shadowed by it depending on the slot,
    so the same text would mean two things in one document.

    Args:
        document (dict): the control document
        errors (list): appended to with any problems found
    """
    for key in ("inputs", "parameters"):
        section = document.get(key)
        if isinstance(section, dict) and SETPOINT_NAME in section:
            errors.append(
                f"{key}: {SETPOINT_NAME!r} is reserved - a rule reading it gets the evaluated "
                f"pid.setpoint - so rename this {key[:-1]}"
            )


def _check_instances_are_names(section, entries, errors) -> None:
    """Refuse an ``instance`` that is not a usable name.

    It is optional and was never shape-checked, so a list or a mapping validated cleanly and
    then reached ``command_devices``, which groups devices by ``(source, instance)`` - and a
    tuple containing a list cannot be hashed, so the control died with a TypeError rather
    than the "cannot run" a configuration fault is supposed to produce. An empty string is
    refused too: it is not ``None``, so it does not mean "the first configured target", and
    it names nothing.

    **Both sections, not just devices.** ``inputs`` takes the same key and hands it to the
    same ``source_handler``, so an input instance of the wrong shape fails the same way one
    cycle later, while resolving the handler or quoting the value into a query. Checking one
    section and not the other made the same mistake report itself in two different ways
    depending on where it was written.

    Args:
        section (str): the section being checked, for the message
        entries (dict or None): that section, where it was usable
        errors (list): appended to with any problems found
    """
    for key, spec in sorted((entries or {}).items(), key=lambda item: repr(item[0])):
        if not isinstance(spec, dict) or "instance" not in spec:
            continue
        instance = spec["instance"]
        if not isinstance(instance, str) or not instance.strip():
            errors.append(
                f"{section}.{key}.instance: must be a non-empty name where it is given, got {instance!r} - "
                f"omit it entirely to mean the first configured target"
            )


def is_clock_input(spec):
    """Whether an input declaration reads the built-in clock rather than a collected source.

    Case-insensitive, as every other source name in this project is, so ``Clock`` is the
    clock rather than an unknown source with a confusing complaint attached.

    Args:
        spec (object): one entry of a control's ``inputs``

    Returns:
        bool: True where it names :data:`CLOCK_SOURCE`
    """
    source = spec.get("source") if isinstance(spec, dict) else None
    return isinstance(source, str) and source.strip().lower() == CLOCK_SOURCE


def _check_clock_inputs(entries, errors) -> None:
    """Refuse a clock input naming a field the clock does not give, or a key it cannot use.

    ``max_age`` and ``instance`` are refused rather than ignored, for the reason every
    unknown key is: an operator who wrote one believes it is doing something, and on the
    clock it cannot be.

    Args:
        entries (dict or None): the ``inputs`` section, where it was usable
        errors (list): appended to with any problems found
    """
    for key, spec in sorted((entries or {}).items(), key=lambda item: repr(item[0])):
        if not is_clock_input(spec):
            continue
        field = spec.get("field")
        if isinstance(field, str) and field not in CLOCK_FIELDS:
            errors.append(
                f"inputs[{key!r}]: the {CLOCK_SOURCE!r} source has no field {field!r} - it gives "
                f"{_render_names(CLOCK_FIELDS)}"
            )
        refused = (set(spec) & INPUT_KEYS) - CLOCK_INPUT_KEYS
        if refused:
            errors.append(
                f"inputs[{key!r}]: {_render_names(refused)} cannot apply to the {CLOCK_SOURCE!r} "
                f"source, which is read from this machine's own clock every cycle"
            )


def _check_input_options(entries, errors) -> None:
    """Refuse an input option of the wrong type.

    ``fallback`` is a finite number, because it is handed to the rules as a reading would be,
    and a nan there defeats every comparison a rule makes. ``difference`` is exactly true or
    false. A quoted ``"true"`` is a string, and read as
    truthy it would report a difference the operator may not have meant; read as false it
    would report a counter's raw total to a rule written for its change.

    Args:
        entries (dict or None): the ``inputs`` section, where it was usable
        errors (list): appended to with any problems found
    """
    for key, spec in sorted((entries or {}).items(), key=lambda item: repr(item[0])):
        if not isinstance(spec, dict):
            continue
        if "difference" in spec and not isinstance(spec["difference"], bool):
            errors.append(f"inputs[{key!r}]: difference must be true or false, got {spec['difference']!r}")
        if "fallback" in spec and not _is_number(spec["fallback"]):
            errors.append(f"inputs[{key!r}]: fallback must be a number, got {spec['fallback']!r}")


def _check_one_key_per_actuator(document, devices, errors) -> None:
    """Refuse two device keys that name the same physical actuator.

    Two keys pointing at one light are not two devices, and the ladder treats them as if
    they were: a stage may set one true and the other false, and both commands are sent in
    whatever order the mapping yields. The rung's effect is then decided by dict ordering,
    which is not a thing a control should depend on and not a thing an operator reading the
    ladder would expect. It validated cleanly before this.

    Identity is ``(source, instance, device)`` because that is what reaches the far end -
    two keys differing only in an absent versus explicit instance are the same actuator to
    the bridge, so the instance is normalised rather than compared as written.

    Args:
        document (dict): the parsed control document
        devices (dict or None): the devices section, where it was usable
        errors (list): appended to with any problems found
    """
    if not devices:
        return
    # Through `actuator_identity` rather than rebuilding the triple here. It was built in
    # both places, so canonicalising the source fixed the cross-document rule and left this
    # one still treating `Hue` and `hue` as two actuators - one concept with two
    # implementations diverges the first time either is corrected.
    # Pairwise rather than keyed on the identity, because an absent instance is ambiguous
    # rather than distinct - see `actuators_may_be_one`. A dict keyed on the tuple put
    # `(hue, None, far)` and `(hue, bridge1, far)` in different buckets, which is the same
    # actuator in two entries and exactly what this refuses.
    entries = []
    for key, spec in sorted(devices.items(), key=lambda item: repr(item[0])):
        identity = actuator_identity(spec)
        if identity is None:
            # A missing source or device is already reported by the shape check above, and
            # guessing an identity from half of one would invent a second complaint.
            continue
        entries.append((key, identity))
    for index, (key, identity) in enumerate(entries):
        for other_key, other in entries[index + 1 :]:
            if actuators_may_be_one(identity, other):
                errors.append(
                    f"devices: {_render_names([key, other_key])} name the same actuator "
                    f"({identity[2]!r} on {identity[0]!r}) - a stage could set them to opposite "
                    f"states and which one wins would depend on ordering"
                )


def stored_control_problems(settings_file=None, settings=None):
    """Return every stored control's problems, and its warnings, without raising.

    Args:
        settings_file (str or None): the settings path the process was started with
        settings (dict or None): the parsed settings, so each control's sources can be
            checked against this installation as well as against the build

    Returns:
        tuple: ``(problems, warnings)``, two lists of strings; no problems means every stored
        control can start
    """
    problems: list = []
    warnings: list = []
    documents = {}
    for name in list_controls(settings_file):
        try:
            document, moves = load_control_moves(name, settings_file)
        except ConfigError as exc:
            problems.append(str(exc))
            continue
        warnings.extend(f"control {name!r}: {move.at_load()}" for move in moves)
        errors = validate_control(name, document, settings)
        problems.extend(f"control {name!r}: {error}" for error in errors)
        if not errors:
            # Only for a document that is otherwise sound: a warning about the tuning of a
            # control that will not start is noise on top of the reason it will not start.
            warnings.extend(f"control {name!r}: {note}" for note in control_warnings(document, settings))
            # Only documents that are usable on their own. A broken one has already said so,
            # and reading actuators out of it would add a second complaint about the same
            # fault - or invent one, since its devices section may be the thing that is wrong.
            documents[name] = document
    problems.extend(shared_actuator_problems(documents))
    return problems, warnings


def validate_stored_controls(settings_file=None, settings=None):
    """Check every stored control, reporting all of their problems at once.

    Args:
        settings_file (str or None): the settings path the process was started with
        settings (dict or None): the parsed settings, so each control's sources can be
            checked against this installation as well as against the build

    Returns:
        list: warnings about controls that are valid but worth a second look, empty where
        there is nothing to say. Returned rather than logged, because this runs before
        logging is configured on the --check-config path and the caller knows where its
        output goes

    Raises:
        ConfigError: one or more stored controls is unreadable or structurally wrong
    """
    problems, warnings = stored_control_problems(settings_file, settings)
    if problems:
        raise ConfigError("\n  ".join(["control configuration is invalid:"] + problems))
    return warnings


def shared_actuator_problems(documents):
    """Return one problem per pair of enabled controls commanding the same actuator.

    Checked across documents because nothing inside one can see it: each control validates
    perfectly, starts its own process, runs its own PID against its own setpoint and applies
    its own safe state. Whichever commanded last wins until the other's next cycle, and
    neither can tell. A heater that will not hold a temperature and a journal showing two
    healthy controls is a long evening.

    Reported for enabled controls only. A duplicate stored *disabled* is how somebody
    prepares a replacement before switching over, which is a workflow rather than a fault.

    Args:
        documents (dict): name to parsed document, already individually valid

    Returns:
        list: a problem per clash, naming both controls and the actuator
    """
    problems = []
    claimed = []
    for name in sorted(documents):
        if not control_is_enabled(documents[name]):
            continue
        for identity in sorted(actuators_owned(documents[name]), key=repr):
            owner = next((who for who, held in claimed if actuators_may_be_one(identity, held)), None)
            if owner is not None:
                source, instance, device = identity
                where = f"{device!r} on {source!r}" + (f" ({instance!r})" if instance else "")
                problems.append(
                    f"controls {owner!r} and {name!r} are both enabled and both "
                    f"command {where} - two loops commanding one device fight, so disable one"
                )
            else:
                claimed.append((name, identity))
    return problems


def controls_enabled(settings):
    """Whether this installation runs the control subsystem at all.

    Off unless it is switched on. Controls actuate devices unattended, so an installation
    that has not said it wants that does not get it - and this is deliberately not the
    collector's ``mcp_read_write`` flag, because wanting a heating loop is not the same as
    granting a model device-write access.

    Exactly ``true`` and nothing else. ``enabled: "true"`` is a string, and a string is
    truthy, so a loose check would start unattended actuation for somebody who quoted a
    YAML boolean.

    Args:
        settings (dict): the parsed settings document

    Returns:
        bool: True where ``controls.enabled`` is exactly true
    """
    block = settings.get("controls")
    return isinstance(block, dict) and block.get("enabled") is True


def control_writes_enabled(settings):
    """Whether an MCP client may create, change or remove controls here.

    A second opt-in on top of :func:`controls_enabled`, because the two grant different
    things. ``controls.enabled`` runs the loops the operator wrote; this hands a model
    authorship of them, and an authored control actuates devices repeatedly and unattended
    for as long as it exists. Granting the first is not granting the second.

    **Both, checked here rather than left to the caller.** ``mcp_write`` alone describes an
    installation that has not asked for controls at all, and writing documents nothing will
    ever run is not a capability worth granting. The one caller does check
    ``controls_enabled`` first, so this conjunction changes nothing today - it is here so
    that the answer cannot become wrong by being asked somewhere new, which is the failure
    a predicate that half-answers its own question invites.

    It is also not the collector's ``mcp_read_write``: that permits an action now (turn
    this light on), where this permits a standing rule that keeps acting.

    Exactly ``true`` and nothing else, for the same reason as ``controls.enabled`` - a
    quoted ``"true"`` is a truthy string, and a loose check would hand out write access to
    somebody who quoted a YAML boolean.

    Off does not mean the model is stuck: the read tools still describe the format, so it
    can compose a document for the operator to save by hand. :func:`johomu.mcp_controls`
    reports that state in ``get_control_schema`` so it can say so rather than guess.

    Args:
        settings (dict): the parsed settings document

    Returns:
        bool: True where ``controls.enabled`` and ``controls.mcp_write`` are both exactly true
    """
    block = settings.get("controls")
    return controls_enabled(settings) and isinstance(block, dict) and block.get("mcp_write") is True
