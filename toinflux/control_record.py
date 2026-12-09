"""The history of what each control's loop did, written to InfluxDB one point per cycle.

A control keeps its integral on disk so a restart can resume, and ``get_control_state``
reports the present moment, but neither keeps the past - and tuning a loop is a question
about the past: the input against the setpoint, the demand split into its terms, and what
the devices were told to do, on one time axis. A P term swinging from side to side is too
much ``kp``, an I term creeping for an hour is too little ``ki``, and an I term pinned at the
top of the ladder is a plant that cannot deliver what is asked, which no tuning fixes.

**One measurement, ``control``, with the control's name as its ``control`` tag.** The tag is
the measurement's instance axis, so the existing read tools list the controls, scope to one
and report per control without a tool of their own, and a Grafana variable selects between
them.

**Configured once, as ``controls.db``**, the same setting every source has and resolved the same
way by ``resolve_db()``: on InfluxDB 2 it names the bucket unless ``bucket`` is set too. Unset
means no record, which the control subsystem says once as it starts.

**Recording never affects control.** Points go through the process's writer, which spools
them to disk and posts them from its own thread, so neither an outage nor a slow InfluxDB
reaches the cycle - see ``toinflux/writer.py``.

Not a collector, and deliberately not registered as one: there is nothing to poll, and a
``sources:`` entry naming it would pass validation and then fail at its first collection.
The MCP read layer is the only other thing that constructs it.
"""

__author__ = "Gavin Lucas"
__copyright__ = "Copyright (C) 2026 Gavin Lucas"
__license__ = "MIT"

import logging
import math

from toinflux.influx import DataHandler, escape_key_or_tag_value, resolve_db

#: The settings section the record is configured in, and the name the MCP read tools know
#: it by. The section already existed, holding the subsystem's own switches.
RECORD_SOURCE = "controls"

#: The measurement every control's points are written to.
RECORD_MEASUREMENT = "control"

#: The tag naming which control a point belongs to.
RECORD_TAG = "control"

#: The measurement each device's share of a cycle is written to, one point per device.
DEVICE_MEASUREMENT = "control_device"

#: The tag naming the device, as the control document names it.
DEVICE_TAG = "device"

#: The tag naming a driven device's parameter, so values on different scales stay apart.
PARAMETER_TAG = "parameter"

#: The measurement a control's plan is written to, one point per step, stamped at the step's
#: start, which is in the future. Its own measurement, never ``control``: a future-stamped point
#: there would be the newest, and every read of the present would take it for now.
PLAN_MEASUREMENT = "control_plan"

#: The name the MCP read tools know the plans by: read-only, offered wherever the history is.
PLAN_SOURCE = "controls_plan"

#: Each input a plan reads ahead is recorded as ``input_<name>``, and where its value came from
#: as ``from_<name>``. Two prefixes rather than a prefix and a suffix, so no two inputs' names
#: can make the same field: with a suffix, an input ``x_from`` wrote ``input_x_from`` as well.
INPUT_FIELD_PREFIX = "input_"
INPUT_SOURCE_PREFIX = "from_"

#: ``state`` for a cycle that ran the loop.
ACTIVE = "active"

#: ``state`` for a cycle inside the active period, or outside it deciding whether
#: ``acting.period.also_when`` held, that could not run the loop - an input
#: stale or unreadable, a rule that could not be evaluated - and fell to the safe state.
#: Not ``held``: that word already means a device inside its ``min_transition_seconds``, in
#: the ``-v`` line and in ``get_control_state``, and one word with two meanings in the same
#: tuning session is how a conclusion gets drawn from the wrong one.
FAIL_SAFE = "fail_safe"

#: The fields a cycle that ran the loop writes, in the order they are written. A fail-safe
#: point carries ``state`` alone, because none of the rest was computed.
TERM_FIELDS = ("input", "setpoint", "demand", "p", "i", "d", "kp", "ki", "kd")


def record_destination(settings):
    """Return the database or bucket the record goes to, or None where there is none.

    Args:
        settings (dict): the parsed settings document

    Returns:
        str or None: the db or bucket name, None where the record is not configured
    """
    block = settings.get(RECORD_SOURCE)
    if not isinstance(block, dict):
        return None
    return resolve_db(block, settings.get("influx") or {}) or None


def record_settings_errors(settings):
    """Return errors for the record's own settings, empty where they are usable or absent.

    Args:
        settings (dict): the parsed settings document

    Returns:
        list: error strings naming the setting at fault
    """
    block = settings.get(RECORD_SOURCE)
    if not isinstance(block, dict):
        # The block's own shape is reported by the settings validation that owns it.
        return []
    return [
        f"{RECORD_SOURCE}.{key} must be the name of an InfluxDB database or bucket (got {block[key]!r})"
        for key in ("db", "bucket")
        if key in block
        and (not isinstance(block[key], str) or not block[key].strip() or any(char in block[key] for char in "\r\n"))
    ]


class ControlRecord(DataHandler):
    """Writes one control's cycles to the ``control`` measurement, and describes them to readers.

    Built with the control's name as its instance by the control process, which writes
    through it; built with no instance by the MCP read layer, which only reads the class's
    description of the data. The instance also keys the write buffer, so each control has
    its own backlog - though each control runs in a process of its own, so they could not
    share one anyway.

    Attributes:
        MCP_MEASUREMENT (str): "control" - one measurement for every control.
        MCP_INSTANCE_TAG (str): "control" - the control's name, which is how the read tools
            list the controls and scope a read to one.
        MCP_LIVE_STATE (bool): False - the latest point is what the loop last did.
        MCP_DESCRIPTION (str): what this history advertises to an MCP client.
        MCP_FIELD_METADATA (dict): every field's aggregation kind and what it means for tuning.
    """

    MCP_MEASUREMENT = RECORD_MEASUREMENT
    MCP_INSTANCE_TAG = RECORD_TAG
    # Nothing to read live: the control's own process holds the loop, and what it last did is
    # exactly the latest point.
    MCP_LIVE_STATE = False
    MCP_DESCRIPTION = (
        "Each control loop's history, one point per cycle while it is acting: input against "
        "setpoint, the level asked for and the level delivered; on a cycle its PID decided, the demand's "
        "P, I and D terms and the gains; on a cycle its plan decided, the model's bias and planning time. "
        "Use it to tune a control's gains or check its model; get_control_devices summarises each device, "
        "for tuning its ladder."
    )
    # Every field carries a description, because none of them is self-describing to somebody
    # who has not read CONTROLS.md, and the agent tuning a loop is exactly that somebody. No
    # units: the input and setpoint are in whatever the control's rules produce, and the
    # level scale is the operator's own.
    MCP_FIELD_METADATA = {
        "input": {
            "kind": "gauge",
            "description": "The control's input rule as evaluated this cycle: the value being controlled, "
            "in the units of whatever it reads.",
        },
        "setpoint": {
            "kind": "gauge",
            "description": "The setpoint this cycle, in the same units as input. Where planned is false, the "
            "pid.setpoint rule as evaluated, which the PID works to bring input to. Where planned is true, the "
            "reading the plan wants, whether or not it can get there: the one that would cost least to hold, "
            "plan.penalty plus the plan.cost price times the power that would hold it, from the model with its "
            "bias, keeping the plan's limits as backoff moved them first, and of readings that cost the same "
            "the lowest for a heater. While the plan runs its devices, the most demanding such target from now "
            "until it next starts them, so it usually stands above input while a heater runs; otherwise the "
            "one for now. Its target, as the rule is the PID's; "
            "shortfall says when it cannot get there, and predicted where it expects to be by the end of the "
            "cycle.",
        },
        "predicted": {
            "kind": "gauge",
            "description": "The reading the plan intends by the end of this cycle, in input's units: its "
            "prediction, from estimate and the level it commands, so the next cycle's input can be read "
            "against it. Written only where planned is true.",
        },
        "demand": {
            "kind": "gauge",
            "description": "The level asked of the ladder, on the control's own level scale (its stage levels). "
            "Where planned is true, the level of the plan's first step; otherwise what the PID asked for, "
            "p + i + d, limited to the ladder's range and any max_level cap.",
        },
        "p": {
            "kind": "gauge",
            "description": "The proportional term's share of demand, kp x (setpoint - input). "
            "Swinging from side to side cycle after cycle means kp is too high. "
            "Written only where the PID decided: absent where planned is true.",
        },
        "i": {
            "kind": "gauge",
            "description": "The integral term's share of demand, on the level scale: ki x error accumulated "
            "over time, limited to the ladder's range. Creeping for a long time means ki is too low; pinned "
            "at the top of the ladder means the devices cannot deliver what is asked. Once input sits on "
            "setpoint it is the level needed to hold it there. Absent where planned is true.",
        },
        "d": {
            "kind": "gauge",
            "description": "The derivative term's share of demand, from how fast input is changing. "
            "Zero while kd is zero. Absent where planned is true.",
        },
        "kp": {
            "kind": "gauge",
            "description": "The proportional gain in effect this cycle. A step is a retune. Absent where planned "
            "is true, since no gain is in effect then.",
        },
        "ki": {
            "kind": "gauge",
            "description": "The integral gain in effect this cycle: level added per unit of error per second. "
            "Absent where planned is true.",
        },
        "kd": {
            "kind": "gauge",
            "description": "The derivative gain in effect this cycle: level per unit of input change per second. "
            "Absent where planned is true.",
        },
        "delivered": {
            "kind": "gauge",
            "description": "The level the devices were commanded to over the cycle's window, on demand's scale: "
            "switched devices time-weighted across the stages used, a dimmable device read off the ladder "
            "at the value it was set to. Apart from demand where the ladder could not reach it, a "
            "switched device was held, or a dimmable one that sets the level on its own was held by "
            "min_transition_seconds; a dimmable one held while switched devices share the window does "
            "not show here, and get_control_devices shows each device's holds and share. What was "
            "commanded, not confirmed; the device's own source shows whether it switched.",
        },
        "planned": {
            "kind": "state",
            "description": "Whether the control's plan decided this cycle's level (true) or its PID did, towards "
            "the pid.setpoint rule (false), where it has a plan section. False while the plan cannot be made - for "
            "example no usable model, no stored forecast, a rule failing ahead, or planning not finishing in time - "
            "and the log says why. "
            "Absent for a control with no plan.",
        },
        "rule_setpoint": {
            "kind": "gauge",
            "description": "What the pid.setpoint rule gave this cycle, in input's units, written only where "
            "planned is true: what the PID would aim for if the plan could not be made. Compare it with "
            "setpoint to see where the plan's target departs from it.",
        },
        "prediction_error": {
            "kind": "gauge",
            "description": "How far the model missed: this cycle's input minus what the model, corrected by "
            "model_bias, expected it to be, stepped from the last cycle's input and inputs with what the "
            "devices were actually told to do over the window. What model_bias has not yet explained, so it "
            "should hover around zero; a consistent miss shows in model_bias instead. Written for a control "
            "with a plan and a model, planned or not.",
        },
        "model_bias": {
            "kind": "gauge",
            "description": "How far the model is off the plant, in input's units per hour, learned from "
            "prediction_error and added to model.constant for planning: the planned control's integral action. "
            "Negative where the reading falls faster than the model says. Settles where the corrected model "
            "predicts the plant; a large or steadily drifting value means the model wants refitting. Kept "
            "across idle hours and restarts; starts from zero after the model or the plant's description "
            "changes. Written for a control with a plan and a model, planned or not.",
        },
        "estimate": {
            "kind": "gauge",
            "description": "Where the plan took input to be, in input's units: input filtered by what the "
            "model predicted of it, by the sensor's noise the fit measured (model.noise). The same as input "
            "where the model has no model.noise. Written only where planned is true.",
        },
        "backoff": {
            "kind": "gauge",
            "description": "How far the plan moves its limits in, in input's units, for how far input may truly "
            "be from estimate: twice the uncertainty a cycle on, from model.noise, plus any miss model_bias "
            "has not yet absorbed where the plant is doing worse than the model. The plan keeps lower plus "
            "this, and upper less it; where they are closer than twice this, they meet in the middle "
            "instead. Written only where planned is true and the plan has a plan.lower or plan.upper.",
        },
        "shortfall": {
            "kind": "gauge",
            "description": "How far outside its limits the plan expects input to go over its whole horizon, in "
            "input's units times hours, against the limits moved in by backoff: 0 where it expects to keep "
            "them. Above 0, the plan is spending to make the miss as small as it can, which may be hours "
            "ahead. Written only where planned is true and the plan has a plan.lower or plan.upper.",
        },
        "shortfall_in": {
            "unit": "s",
            "kind": "gauge",
            "description": "How long from this cycle until the plan first expects input outside its limits: to "
            "the end of the first plan step whose predicted reading lies outside them. Small means the miss "
            "is close; hours means the plan is spending now against a miss far ahead. Written only where "
            "planned is true and shortfall is above 0.",
        },
        "plan_cost": {
            "kind": "gauge",
            "description": "What the plan expects to spend over its whole horizon: each step's cost rule times "
            "the power its devices draw times the step's hours, in whatever units cost prices; without a "
            "cost rule, power times hours. The penalty is apart, in plan_penalty. Written only where planned "
            "is true.",
        },
        "plan_penalty": {
            "kind": "gauge",
            "description": "What the plan expects its penalty on the reading to come to over its whole horizon: "
            "each step's plan.penalty at the reading predicted for its end, times the step's hours, in "
            "whatever units cost prices. The plan chooses the least plan_cost plus plan_penalty among the "
            "plans that keep its limits. Written only where planned is true and the plan has a penalty.",
        },
        "planning_share": {
            "kind": "gauge",
            "description": "How much of its allowance this cycle's planning took, reading the stored forecasts "
            "included: 1 is all of it, at which planning gives up and the PID decides. Approaching 1 means a "
            "shorter horizon or longer plan steps are wanted. Written only where planned is true.",
        },
        "state": {
            "kind": "state",
            "description": "Whether the loop ran: 'active' where it did this cycle, 'fail_safe' where the "
            "cycle was inside the active period, or outside it deciding whether acting.period.also_when held, "
            "but could not run the loop (an input stale or unreadable, "
            "or a rule that could not be evaluated), so the devices went to their safe state and no other "
            "field was written. No point at all is written while a control is disabled, outside its active "
            "period or gated off by acting.when.",
        },
    }

    def __init__(self, settings_file=None, instance=None):
        """Build the record for one control, or for reading every control's.

        Args:
            settings_file (str or None): the settings path the process was started with
            instance (str or None): the control whose cycles this writes, or None to read

        Raises:
            ConfigError: where the settings have no ``controls`` section
        """
        super().__init__(RECORD_SOURCE, settings_file=settings_file, instance=instance)
        self._unwritable: set = set()

    def write(self, state, terms=None, delivered=None, timestamp=None, plan=None) -> None:
        """Hand one cycle's point to the writer, which commits it and sends it.

        Returns without waiting on InfluxDB and never raises for an outage: the point is
        spooled and the writer's own thread posts it, so recording a cycle cannot delay the
        next one. See ``toinflux/writer.py``.

        Args:
            state (str): :data:`ACTIVE` or :data:`FAIL_SAFE`
            terms (StepTerms or None): the step's terms, for an active point
            delivered (float or None): the level the window's plan delivers, for an active point
            timestamp (int or None): the cycle's own time, in epoch seconds
            plan (dict or None): ``planned``; ``model_bias`` where the control has a model;
                where a plan decided, ``estimate``, ``backoff``, ``planning_share`` and
                ``rule_setpoint`` (where the rule could be evaluated); and where the last cycle
                predicted this one, ``prediction_error``. None for a control without a plan
        """
        fields = {}
        if terms is not None:
            # A planned cycle has no PID terms: the plan decided, and the PID was not stepped.
            fields.update(
                {name: float(getattr(terms, name)) for name in TERM_FIELDS if getattr(terms, name) is not None}
            )
            if delivered is not None:
                fields["delivered"] = float(delivered)
            for name, value in (plan or {}).items():
                fields[name] = value if isinstance(value, bool) else float(value)
        fields["state"] = state
        # The control's name is the tag. Names are refused at the store if they could not be
        # one, so the escape cannot raise here.
        self.influx_header = f"{RECORD_MEASUREMENT},{RECORD_TAG}={escape_key_or_tag_value(self.instance)} "
        self.send_data(fields, timestamp=timestamp)

    def write_devices(self, windows, held, driven, timestamp=None) -> None:
        """Hand one point per device to the writer, saying what each was commanded to this cycle.

        **A separate measurement, because this is what tuning the ladder needs and the gains do
        not.** Which heater did the work, how often each switched, and whether a minimum kept one
        where it was are per device; the loop's own point says how much the ladder gave in one
        number, and folding a device each into it would give every control its own schema.

        Args:
            windows (dict): device name -> DeviceWindow for this cycle
            held (set): devices whose ``min_transition_seconds`` had not run out, so were not
                allowed to change - see ``controls.held_by_minimum``
            driven (dict): device name -> its parameter, for devices set to a value
            timestamp (int or None): the cycle's own time, in epoch seconds, the same as its
                ``control`` point
        """
        control = escape_key_or_tag_value(self.instance)
        for device, window in sorted(windows.items()):
            if any(char in device for char in "\r\n"):
                # Nothing in the store constrains a device's key, and a newline cannot be escaped
                # in a tag. Said once per device rather than every cycle, and the cycle goes on.
                if device not in self._unwritable:
                    self._unwritable.add(device)
                    logging.warning(
                        "Control %r cannot record device %r: a line break cannot be written as an "
                        "InfluxDB tag, so rename it in the control's devices section",
                        self.instance,
                        device,
                    )
                continue
            header = f"{DEVICE_MEASUREMENT},{RECORD_TAG}={control},{DEVICE_TAG}={escape_key_or_tag_value(device)}"
            fields = {"seconds": window.seconds}
            if device in driven:
                header += f",{PARAMETER_TAG}={escape_key_or_tag_value(str(driven[device]))}"
                fields["value"] = window.value
            else:
                fields["on_seconds"] = window.on_seconds
            fields["changes"] = window.changes
            fields["held"] = device in held
            self.influx_header = header + " "
            self.send_data(fields, timestamp=timestamp)

    def write_plan(self, outlook, inputs) -> None:
        """Hand a plan's steps to the writer, one point each, stamped at each step's start.

        **A rewrite keeps any field the new point leaves out**, as InfluxDB merges a point into
        one at the same series and time, so what the plan always has is always written; a limit
        or an input the document stops having survives at the slots already written, until they
        pass out of the horizon.

        **Only the steps that start on a boundary**, a whole multiple of the plan's step length
        since the epoch. The steps from now to the boundaries are a cycle each, so their starts
        move with every cycle; those on boundaries land on the same timestamps as the last
        cycle's plan and overwrite it, so the measurement grows by a step's worth, not a plan's
        worth, per step length. A past slot holds the last plan made for it.

        Args:
            outlook (Outlook): the plan and what it was made from
            inputs (collections.abc.Iterable): the inputs the plan read ahead, whose values and
                sources each point records as ``input_<name>`` and ``from_<name>``; each
                is an identifier, because a rule or the model reads it
        """
        control = escape_key_or_tag_value(self.instance)
        self.influx_header = f"{PLAN_MEASUREMENT},{RECORD_TAG}={control} "
        steps = outlook.plan.steps
        for index in range(1, len(steps)):
            planned, before = steps[index], steps[index - 1]
            if not _on_boundary(planned.step.start, outlook.step_seconds):
                continue
            step = planned.step
            fields = {
                "reading": float(before.reading),
                # At the reading the step starts from, which is the price it was costed at where
                # the cost reads the controlled reading and `price` alone is not.
                "price": float(step.price_at(before.reading)),
                "power": float(planned.option.power),
            }
            # Always written, -1 where the control may not act and the devices are put in their end
            # state: a rewrite keeps any field the new point leaves out, so a rung written only where
            # acting would survive at a slot a later plan found not acting. A step that holds runs
            # the rung chosen before it, so it carries that rung, but the control does not act there.
            fields["acting"] = planned.option.rung is not None and not step.holds
            fields["rung"] = -1 if planned.option.rung is None else float(planned.option.rung)
            # The limits the reading at this moment was held to, which are the ones the step before
            # bound at its end, so the point shows reading and limit for the same moment. As the
            # rules give them: the back-off that moves them in is on the control point.
            limits = before.step.limits or (before.step.lower, before.step.upper)
            for name, value in zip(("lower", "upper"), limits):
                if value is not None:
                    fields[name] = float(value)
            # Likewise the penalty on the reading at this moment, which the step before was priced at.
            if before.step.penalty is not None:
                fields["penalty"] = float(before.step.penalty(before.reading))
            # Prefixed, so an input named after one of the fields above cannot overwrite it.
            for name in sorted(inputs):
                origin = outlook.sources[index].get(name)
                if origin is not None:
                    fields[f"{INPUT_FIELD_PREFIX}{name}"] = float(outlook.values[index][name])
                    fields[f"{INPUT_SOURCE_PREFIX}{name}"] = origin
            self.send_data(fields, timestamp=int(step.start))


def _on_boundary(moment, step_seconds):
    """Return whether a step starts on one of the plan's fixed boundaries.

    Args:
        moment (float): unix seconds the step starts
        step_seconds (float): the plan's step length; zero where not known, when every step counts

    Returns:
        bool: True where it does
    """
    if step_seconds <= 0:
        return True
    offset = math.fmod(moment, step_seconds)
    return min(offset, step_seconds - offset) < 1e-6


class PlanRecord(DataHandler):
    """Describes the controls' plans to the MCP read tools, as a source of their own.

    Read-only, and built on the ``controls`` section, so it reads the database the plans were
    written to. **Its newest points are in the future**, stamped at the time each step is for,
    so the current-state read refuses it as it refuses a forecast; history reads work, and
    plan against what happened is one read of this and one of ``controls``.

    Attributes:
        MCP_MEASUREMENT (str): "control_plan"
        MCP_INSTANCE_TAG (str): "control" - which control's plan, as for the history.
        MCP_LIVE_STATE (bool): False - nothing to read live.
        MCP_FORECAST (bool): True - the current-state read refuses it.
        MCP_FORECAST_KIND (str): what the refusal says it holds.
        MCP_FORECAST_BESIDE (str): what the refusal says to compare it with.
        MCP_DESCRIPTION (str): what this source advertises to an MCP client.
        MCP_FIELD_METADATA (dict): every fixed field's aggregation kind and meaning.
    """

    MCP_MEASUREMENT = PLAN_MEASUREMENT
    MCP_INSTANCE_TAG = RECORD_TAG
    MCP_LIVE_STATE = False
    MCP_FORECAST = True
    MCP_FORECAST_KIND = "each control's plan, stamped at the time each step is for"
    MCP_FORECAST_BESIDE = f"the {RECORD_SOURCE} source's input"
    MCP_DESCRIPTION = (
        "Each planning control's plan, one point per step at the time the step is for, rewritten every "
        "cycle, so the newest points are in the future and a past point holds the last plan made for it. "
        "Read it beside the controls history: reading against input shows the plan against what happened."
    )
    MCP_FIELD_METADATA = {
        "reading": {
            "kind": "gauge",
            "description": "The reading the plan expected at the step's start, in the control's input units.",
        },
        "lower": {
            "kind": "gauge",
            "description": "The plan's lower limit on the reading at the step, where it has one.",
        },
        "upper": {
            "kind": "gauge",
            "description": "The plan's upper limit on the reading at the step, where it has one.",
        },
        "price": {
            "kind": "gauge",
            "description": "The value of plan.cost at the step: the cost of drawing one unit of power for an "
            "hour, in the author's own unit. 1 where the plan has no cost, which it then keeps to the least draw.",
        },
        "penalty": {
            "kind": "gauge",
            "description": "The value of plan.penalty at the reading the plan expected at the step's start: its "
            "cost per hour for being at that reading, in the units cost prices. Only where the plan has a penalty.",
        },
        "power": {
            "kind": "gauge",
            "description": "What the planned rung, or the state the devices are left in, draws over the step, "
            "in the unit the devices' power is given in.",
        },
        "acting": {
            "kind": "state",
            "description": "Whether the control may act at the step; false where its active period or gate "
            "would stop it, and its devices are in their end state.",
        },
        "rung": {
            "kind": "state",
            "description": "Where the plan runs on the ladder, its stages ordered by level and counted from 0, one "
            "per level (the earliest declared where stages share one, as a level runs only that). A "
            "fraction is a mix of two neighbouring stages: 1.25 is a quarter of the step at the stage above 1. "
            "Where acting is false it is -1, or the rung left in place where the devices are left unchanged.",
        },
    }

    def __init__(self, settings_file=None):
        """Build the reader for every control's plan.

        Args:
            settings_file (str or None): the settings path the reader was started with

        Raises:
            ConfigError: where the settings have no ``controls`` section
        """
        super().__init__(RECORD_SOURCE, settings_file=settings_file)
        self.source = PLAN_SOURCE

    def mcp_field_metadata(self):
        """Describe the fixed fields, and each input field a plan has written, by its own key.

        Each input a plan reads ahead is two fields named after the control's own input,
        ``input_<name>`` and ``from_<name>``, so no static table can hold them. They are read
        from InfluxDB, as Hue reads its device names, and described **by their exact keys**: the
        read layer falls back to the longest ``_``-suffix match, so an input named ``price`` would
        otherwise be described as the step's price.

        **Best-effort, and never raises**, as the hook's contract requires: a failure leaves the
        input fields undescribed, which is a smaller fault than a schema call that errors.

        Returns:
            dict: field key -> metadata
        """
        # Imported here: mcp_read reaches the handlers through toinflux.general, so a module-level
        # import would be circular.
        from toinflux.mcp_read import resolve_db, run_query

        described = dict(self.MCP_FIELD_METADATA)
        try:
            influx_settings = self.settings["influx"]
            db = resolve_db(self.source_settings, influx_settings)
            # Every part is a literal: nothing from a caller or a document reaches the query.
            series = run_query(self.session, influx_settings, db, f'SHOW FIELD KEYS FROM "{PLAN_MEASUREMENT}"')
            keys = {row[0] for one in series for row in one.values if row and isinstance(row[0], str)}
        except Exception as exc:  # noqa: BLE001 - the hook's contract: annotation only, never an error
            logging.debug("Could not read the plan's input fields: %r", exc)
            return described
        for key in keys:
            if key in described:
                continue
            if key.startswith(INPUT_SOURCE_PREFIX):
                name = key[len(INPUT_SOURCE_PREFIX) :]
                described[key] = {
                    "kind": "state",
                    "description": f"Where the value of the control's input {name!r} at the step came from: "
                    "'clock', 'fallback', or 'forecast <N>h' (the stored forecast from that lead time).",
                }
            elif key.startswith(INPUT_FIELD_PREFIX):
                name = key[len(INPUT_FIELD_PREFIX) :]
                described[key] = {
                    "kind": "gauge",
                    "description": f"The value the plan used for the control's input {name!r} at the step.",
                }
        return described


def log_record_destination(settings) -> None:
    """Say once, as the control subsystem starts, where the controls' history goes.

    Args:
        settings (dict): the parsed settings document
    """
    destination = record_destination(settings)
    if destination is None:
        logging.info(
            "Controls are not recording their PID history: set %s.db to keep it for tuning",
            RECORD_SOURCE,
        )
    else:
        logging.info("Controls are recording their PID history to %r, measurement %r", destination, RECORD_MEASUREMENT)
