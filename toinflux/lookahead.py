"""What a control expects over the steps ahead, for its planner.

Turns a control document, this cycle's readings and the forecasts the installation has stored
into the :class:`~toinflux.planner.Step` list :func:`~toinflux.planner.make_plan` plans over,
and records where each step's values came from.

**Each input at a future step comes from one of three places, and nowhere else.** An input
whose field the installation forecasts takes the stored forecast for that step, from the
shortest collected lead time that reaches it; the clock takes its exact value; any other input
takes its ``fallback``. The first step is the present and takes this cycle's readings, so a
signal seen now - a car charging, a door open - counts for the step it was seen in and no
further. Nothing is fetched: a plan is made only from what is stored, so everything it was
made from can be read back.

**The horizon is what the stored forecasts reach**, the soonest end among the forecast inputs
the plan reads, so it can never run past the data; ``plan.horizon_hours`` caps it, and is the
only bound where the plan reads no forecast at all.

**The plan respects the gate.** A step where ``active_period``, ``also_when`` or
``enable_when`` would stop the control offers only the state its devices are left in, costed
from what they draw there, so a plan acts ahead of a window closing rather than planning output
it will never be allowed to deliver.

Imports nothing from the MCP layer, so a control process can use it without the SDK.
"""

__author__ = "Gavin Lucas"
__copyright__ = "Copyright (C) 2026 Gavin Lucas"
__license__ = "MIT"

import datetime
import math
from dataclasses import dataclass

from toinflux.controls import DEFAULT_PLAN_STEP_MINUTES, is_clock_input, rule_names
from toinflux.exceptions import ConfigError, ToolParamError
from toinflux.gating import Gate, commands_for
from toinflux.general import render_external
from toinflux.influx import forecast_field_name, forecast_field_parts
from toinflux.inputs import history_points, source_handler
from toinflux.plant_model import INPUT_PREFIX, PlantModel, rule_reads
from toinflux.planner import Option, PlanningError, Step, draw, forecast_reach, forecast_value, make_plan
from toinflux.rules import RuleEvaluationError, RuleSyntaxError, parse_rule
from toinflux.schedule import clock_reading, control_zone
from toinflux.staging import build_ladder

#: The key a control document plans under.
PLAN_KEY = "plan"

#: The step length where a plan names none: see ``controls.DEFAULT_PLAN_STEP_MINUTES``.
DEFAULT_STEP_MINUTES = DEFAULT_PLAN_STEP_MINUTES

#: Where a value at a future step came from, as recorded: this cycle's reading, the clock, a
#: stored forecast (with its lead time appended), or the input's fallback.
FROM_READING = "reading"
FROM_CLOCK = "clock"
FROM_FORECAST = "forecast"
FROM_FALLBACK = "fallback"

#: How far before now a forecast series is read from, so the slot covering now is included
#: whatever its spacing.
_LOOKBACK_SECONDS = 3 * 3600

#: The most points read from one forecast series: more than this is a series to refuse rather
#: than buffer. ``tests/test_lookahead.py`` holds it above what the longest lead any source
#: allows (``FORECAST_MAX_LEAD_HOURS``) can hold at quarter-hour slots, plus the lookback.
MAX_FORECAST_POINTS = 2000


@dataclass(frozen=True)
class Outlook:
    """A plan, with what it was made from.

    Attributes:
        plan (Plan): the plan
        sources (tuple): per step, input name -> where its value came from: ``reading``,
            ``clock``, ``fallback``, or ``forecast <N>h``
        values (tuple): per step, input name -> the value it was planned with, for the same
            inputs as ``sources``
        horizon (float): unix seconds the horizon ends at
    """

    plan: object
    sources: tuple
    values: tuple
    horizon: float

    def predicted_at(self, moment):
        """Return the reading the plan expects at a moment, between its steps' ends.

        Linear between the predicted readings at the steps' ends, from the reading it was
        planned from at its start; the planner steps the model in whole steps, so this is what
        a moment within one is expected to read.

        Args:
            moment (float): unix seconds, within the plan

        Returns:
            float: the predicted reading
        """
        start, reading = self.plan.steps[0].step.start, self.plan.start
        for planned in self.plan.steps:
            end = planned.step.start + planned.step.seconds
            if moment <= end:
                share = (moment - start) / (end - start) if end > start else 1.0
                return reading + max(0.0, min(1.0, share)) * (planned.reading - reading)
            start, reading = end, planned.reading
        return reading


def _rfc3339(moment):
    """Return unix seconds as an RFC3339 time for a range query.

    Args:
        moment (float): unix seconds

    Returns:
        str: the time, UTC
    """
    return datetime.datetime.fromtimestamp(moment, datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class Lookahead:
    """One control's planning, to be built once per process from its document and asked each cycle.

    Parses everything the document says about planning when built, so a rule that does not
    parse is a configuration fault at start rather than a failed plan every cycle.
    """

    def __init__(self, document):
        """Read the plan, the model and the rules from a control document.

        Args:
            document (dict): the control document, with a ``plan`` section

        Raises:
            ConfigError: where the plan section is not a mapping, its step or horizon is not a
                positive number, or a rule it names does not parse
        """
        self.document = document
        plan = document.get(PLAN_KEY)
        if not isinstance(plan, dict):
            raise ConfigError(f"{PLAN_KEY} must be a mapping, got {type(plan).__name__}")
        self.step_seconds = _positive(plan.get("step_minutes", DEFAULT_STEP_MINUTES), "plan.step_minutes") * 60.0
        horizon = plan.get("horizon_hours")
        self.horizon_seconds = None if horizon is None else _positive(horizon, "plan.horizon_hours") * 3600.0
        names = rule_names(document)
        # The plan's own three slots and nothing else: the controlled reading comes from the
        # caller, which has already evaluated `pid.input`, and `output.max_level` is a guard on
        # the ladder in the present that the plan deliberately does not foresee.
        self.lower = _rule(plan.get("lower"), names, "plan.lower")
        self.upper = _rule(plan.get("upper"), names, "plan.upper")
        self.cost = _rule(plan.get("cost"), names, "plan.cost")
        self.ladder = build_ladder((document.get("output") or {}).get("stages") or [])
        self.devices = document.get("devices") or {}
        self.inputs = document.get("inputs") or {}
        self.gate = Gate(document)
        self.zone = control_zone(document)
        # The model is read here rather than per cycle because its parameters are part of the
        # document, and an edit restarts the process. A model that cannot be built is not a
        # configuration fault: the control runs on its setpoint rule and says why.
        try:
            self.model = PlantModel.from_parameters(document.get("parameters") or {}, self.devices, self.inputs)
            self.model_problem = None
        except ToolParamError as exc:
            self.model, self.model_problem = None, str(exc)
        self.reads = self._inputs_read()

    def _inputs_read(self):
        """Return the inputs a plan reads at future steps.

        The model's input terms, and every input a rule the plan evaluates ahead reads: the
        limits, the cost and the gate's rules. An input nothing here reads is not asked for a
        future value, so it neither shortens the horizon nor needs a fallback.

        Returns:
            frozenset: input names
        """
        return inputs_read(self.document, set(self.model.inputs) if self.model is not None else set())

    def forecast_inputs(self):
        """Return the inputs the plan reads that are not the clock, whose forecasts to look for.

        Returns:
            list: input names, sorted
        """
        return sorted(name for name in self.reads if not is_clock_input(self.inputs[name]))

    def horizon(self, forecasts, now):
        """Return when the plan's horizon ends.

        Args:
            forecasts (dict): from :func:`stored_forecasts`
            now (float): unix seconds

        Returns:
            float: unix seconds

        Raises:
            PlanningError: where nothing bounds the horizon, an input's stored forecasts hold
                fewer than two points at every lead time so how far they reach cannot be told,
                or they end at or before now
        """
        ends = []
        for name, (offset, series) in sorted(forecasts.items()):
            reaches = [reach for reach in (forecast_reach(points) for points in series.values()) if reach is not None]
            if not reaches:
                raise PlanningError(
                    f"input {name!r}: no collected lead time of its forecast has two stored points around now, so "
                    f"how far it reaches cannot be told"
                )
            end = max(reaches) - offset * 3600.0
            if end <= now:
                raise PlanningError(f"input {name!r}: its stored forecasts end at {_rfc3339(end)}, before now")
            ends.append(end)
        if self.horizon_seconds is not None:
            ends.append(now + self.horizon_seconds)
        if not ends:
            raise PlanningError(
                "nothing bounds the horizon: the plan reads no collected forecast, so plan.horizon_hours must say "
                "how far ahead to plan"
            )
        return min(ends)

    def outlook(self, reading, bindings, now, forecasts, fallen_back=(), deadline=None, clock=None):
        """Plan from this cycle's readings and the stored forecasts.

        **Steps after the first start on fixed boundaries** - whole multiples of the step length
        since the epoch - so the plan a cycle records lands on the same future timestamps as the
        last one's and overwrites them, rather than adding a plan's worth of points every cycle.
        The first step runs from now to the first boundary, so it is a full step only where now
        is one.

        Args:
            reading (float): the controlled reading now, ``pid.input`` as this cycle evaluated it
            bindings (dict): name -> value, as this cycle gathered them
            now (float): unix seconds, the start of this cycle
            forecasts (dict): from :func:`stored_forecasts`
            fallen_back (collections.abc.Iterable): the inputs this cycle used a fallback for
            deadline (float or None): when planning must finish, on ``clock``
            clock (callable or None): what the deadline is measured on; the planner's default
                where None

        Returns:
            Outlook: the plan and what it was made from

        Raises:
            PlanningError: where no plan can be made, saying why
        """
        if self.model is None:
            raise PlanningError(f"the parameters hold no usable model: {self.model_problem}")
        end = self.horizon(forecasts, now)
        starts = self._starts(now, end)
        if not starts:
            raise PlanningError(
                f"the stored forecasts reach {max(0.0, end - now) / 60:.0f} minutes ahead, less than one "
                f"{self.step_seconds / 60:g}-minute step"
            )
        fallen = set(fallen_back)
        present = {
            name: (FROM_FALLBACK if name in fallen else _present_source(spec)) for name, spec in self.inputs.items()
        }
        steps, sources, used = [], [], []
        for index, (start, seconds) in enumerate(starts):
            values, origin = (dict(bindings), present) if index == 0 else self._future_bindings(start, forecasts)
            steps.append(self._step(start, seconds, values))
            sources.append(origin)
            used.append({name: values[name] for name in origin if name in values})
        kwargs = {} if clock is None else {"clock": clock}
        plan = make_plan(self.model, reading, steps, deadline=deadline, **kwargs)
        return Outlook(plan=plan, sources=tuple(sources), values=tuple(used), horizon=end)

    def _starts(self, now, end):
        """Return each step's start and length, from now to the last whole step before the end.

        Args:
            now (float): unix seconds
            end (float): unix seconds the horizon ends at

        Returns:
            list: ``(start, seconds)`` pairs; empty where not one whole step fits
        """
        step = self.step_seconds
        boundary = (math.floor(now / step) + 1) * step
        starts = [(now, boundary - now)] if boundary <= end else []
        while boundary + step <= end:
            starts.append((boundary, step))
            boundary += step
        # A plan needs at least one whole step: the first alone is short unless now is a boundary.
        return starts if any(seconds == step for _, seconds in starts) else []

    def _future_bindings(self, start, forecasts):
        """Return the bindings a future step is planned with, and where each input's came from.

        Args:
            start (float): unix seconds the step begins
            forecasts (dict): from :func:`stored_forecasts`

        Returns:
            tuple: (name -> value, input name -> where it came from)

        Raises:
            PlanningError: where an input the plan reads has no value for the step
        """
        values = dict(self.document.get("parameters") or {})
        origin = {}
        for name in sorted(self.reads):
            spec = self.inputs[name]
            if is_clock_input(spec):
                values[name], origin[name] = clock_reading(spec.get("field"), start, self.zone), FROM_CLOCK
            elif name in forecasts:
                offset, series = forecasts[name]
                found = forecast_value(series, start + offset * 3600.0)
                if found is None:
                    raise PlanningError(f"input {name!r} has no stored forecast for {_rfc3339(start)}")
                values[name], origin[name] = float(found[0]), f"{FROM_FORECAST} {found[1]}h"
            elif "fallback" in spec:
                values[name], origin[name] = float(spec["fallback"]), FROM_FALLBACK
            else:
                raise PlanningError(
                    f"input {name!r} has no collected forecast and no fallback, so the plan has no value for it "
                    f"after now"
                )
        return values, origin

    def _step(self, start, seconds, values):
        """Return one Step, evaluating the plan's rules and the gate with its bindings.

        Args:
            start (float): unix seconds the step begins
            seconds (float): its length
            values (dict): name -> value for the step

        Returns:
            Step: the step

        Raises:
            PlanningError: where a rule cannot be evaluated, or the state the devices are left
                in cannot be costed or predicted
        """
        moment = datetime.datetime.fromtimestamp(start, datetime.timezone.utc)
        try:
            lower = None if self.lower is None else self.lower.evaluate(values)
            upper = None if self.upper is None else self.upper.evaluate(values)
            price = 0.0 if self.cost is None else self.cost.evaluate(values)
            acting = self.gate.would_act(values, moment)
            options = self._rungs() if acting else (self._left_in(),)
        except RuleEvaluationError as exc:
            raise PlanningError(f"at {_rfc3339(start)}: {render_external(exc)}") from exc
        inputs = {name: values[name] for name in self.model.inputs}
        return Step(start, seconds, inputs, lower, upper, price, options)

    def _rungs(self):
        """Return the rungs open at a step where the control may act: the whole ladder.

        ``output.max_level`` is not applied: it stays a guard on the ladder in the present,
        enforced by the controller, and a plan does not foresee it.

        Returns:
            tuple: Options

        Raises:
            PlanningError: where a device's draw cannot be read
        """
        return tuple(self._option(stage.declared, stage.states) for stage in self.ladder)

    def _left_in(self):
        """Return the state the devices are left in while the control may not act.

        Returns:
            Option: with ``rung`` None

        Raises:
            PlanningError: where the devices are left unchanged, so nothing says what they do
        """
        states = commands_for(self.gate.closing_state(), self.devices)
        if states is None:
            raise PlanningError(
                "the devices are left unchanged while the control may not act, so a plan cannot say what they "
                "do then"
            )
        return self._option(None, states)

    def _option(self, rung, states):
        """Return an Option for a set of device states.

        Args:
            rung (int or None): the stage's position in the document, or None
            states (collections.abc.Mapping): device name -> state

        Returns:
            Option: the option

        Raises:
            PlanningError: where a device declares no power, or a value lies outside its table
        """
        outputs, power = {}, 0.0
        for device, state in states.items():
            outputs[device] = float(state)
            declared = (self.devices.get(device) or {}).get("power")
            if declared is None:
                raise PlanningError(f"device {device!r} declares no power, so its cost cannot be planned")
            try:
                power += draw(declared, state)
            except PlanningError as exc:
                raise PlanningError(f"device {device!r}: {render_external(exc)}") from exc
        return Option(rung=rung, outputs=outputs, power=power)


def inputs_read(document, model_inputs=None):
    """Return the inputs a control's plan reads at future steps.

    Shared by the plan and by validation, so what one asks for and what the other checks are
    the same set.

    Args:
        document (dict): the control document
        model_inputs (set or None): the inputs the model has terms for; read from the
            document's ``model_input_<input>`` parameters where None

    Returns:
        frozenset: input names
    """
    inputs = document.get("inputs") or {}
    names = rule_names(document)
    if model_inputs is None:
        parameters = document.get("parameters") or {}
        model_inputs = {name for name in inputs if f"{INPUT_PREFIX}{name}" in parameters}
    read = set(model_inputs)
    plan = document.get(PLAN_KEY) or {}
    texts = [plan.get(key) for key in ("lower", "upper", "cost")] + [
        document.get("enable_when"),
        (document.get("active_period") or {}).get("also_when"),
    ]
    for text in texts:
        if isinstance(text, str):
            read |= rule_reads(text, names)
    return frozenset(name for name in read if name in inputs)


def _present_source(spec):
    """Return where an input's value at the first step came from, where it did not fall back.

    Args:
        spec (dict): the input's declaration

    Returns:
        str: ``clock`` or ``reading``
    """
    return FROM_CLOCK if is_clock_input(spec) else FROM_READING


def _positive(value, where):
    """Return a setting that must be a positive number.

    Args:
        value (object): the setting as written
        where (str): its place in the document, for the message

    Returns:
        float: the value

    Raises:
        ConfigError: where it is not a positive finite number
    """
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 < value < float("inf"):
        raise ConfigError(f"{where} must be a positive number, got {value!r}")
    return float(value)


def _rule(text, names, where):
    """Parse a rule that may be absent.

    Args:
        text (object): the rule text, or None
        names (tuple): the names it may read
        where (str): its place in the document, for the message

    Returns:
        Rule or None: the rule

    Raises:
        ConfigError: where it does not parse
    """
    if text is None:
        return None
    try:
        return parse_rule(str(text), allowed_names=names)
    except RuleSyntaxError as exc:
        raise ConfigError(f"{where}: {render_external(exc)}") from exc


def forecast_of(handler, section, spec):
    """Return what an input's future values are read from, or None where it has no forecast.

    The one answer to "is this input forecast here", shared by the reads and by validation so
    they cannot disagree. **No forecast for a ``difference`` input**: it reads a change between
    two of its points, and a forecast series holds levels, where the change between two slots
    is over a slot rather than a cycle. **Both of the source's lists are asked**, the lead times
    first, because a source reports which fields it would forecast whether or not forecasting
    is switched on. A live field may be forecast under another name, as carbon intensity's
    measured ``intensity_actual`` is as ``intensity``: the source's ``FORECAST_OF`` says so.

    Args:
        handler (DataHandler or type): the source's handler, or its class
        section (dict): the source's settings section
        spec (dict): the input's declaration

    Returns:
        tuple or None: ``(base field, lead hours of the input's own field or 0, collected lead
        hours)``, or None
    """
    field = spec.get("field")
    # A field that is not a string is the structural check's to report; it names no forecast.
    if spec.get("difference") is True or not isinstance(section, dict) or not isinstance(field, str):
        return None
    parts = forecast_field_parts(handler, field)
    base, offset = (handler.FORECAST_OF.get(field, field), 0) if parts is None else parts
    leads = handler.forecast_lead_hours_for(section)
    if not leads or base not in handler.forecast_fields_for(section):
        return None
    return base, offset, leads


def stored_forecasts(session, settings, lookahead, now, enabled, settings_file=None, deadline=None, clock=None):
    """Return the stored forecasts for every input the plan reads that has them.

    Read from InfluxDB, never fetched: one range query per input and collected lead time, from a
    little before now to as far as that lead reaches.

    Args:
        session (requests.Session): the session to query through
        settings (dict): the whole parsed settings document
        lookahead (Lookahead): the control's planning
        now (float): unix seconds
        enabled (frozenset): the sources enabled when the control started
        settings_file (str or None): the settings path the process was started with
        deadline (float or None): when planning must finish, on ``clock``; checked before each
            read, so reads that use the allowance stop rather than delay the window further. A
            read under way cannot be stopped, so the overrun is at most one read's timeout
        clock (callable or None): what the deadline is measured on

    Returns:
        dict: input name -> (lead hours of the input's own field, or 0 for a live one;
        lead hours -> ``(unix seconds, value)`` oldest first). An input is left out, and takes
        its fallback ahead, where its field is not forecast here, forecasting is off, or it
        reports a difference

    Raises:
        SourceConnectionError: where InfluxDB cannot be read
        PlanningError: where a series is longer than :data:`MAX_FORECAST_POINTS`, or the deadline
            passes before the reads are done
        ConfigError: where a source is disabled or its section unusable
    """
    found = {}
    for name in lookahead.forecast_inputs():
        spec = lookahead.inputs[name]
        if spec.get("difference") is True:
            continue
        with source_handler(
            spec["source"], enabled, settings_file=settings_file, instance=spec.get("instance")
        ) as handler:
            # The handler's own section, which is also what the reads resolve the database from.
            forecast = forecast_of(handler, handler.source_settings, spec)
            if forecast is None:
                continue
            base, offset, leads = forecast
            series = {}
            for lead in leads:
                if deadline is not None and clock() > deadline:
                    raise PlanningError("reading the stored forecasts took longer than planning may take")
                points = history_points(
                    session,
                    settings,
                    handler,
                    forecast_field_name(base, lead),
                    _rfc3339(now - _LOOKBACK_SECONDS),
                    _rfc3339(now + (lead + 1) * 3600.0),
                    MAX_FORECAST_POINTS + 1,
                )
                if len(points) > MAX_FORECAST_POINTS:
                    raise PlanningError(
                        f"input {name!r}: the {lead}h forecast of {base!r} holds more than {MAX_FORECAST_POINTS} "
                        f"points ahead, more than a plan reads"
                    )
                series[lead] = points
        found[name] = (offset, series)
    return found
