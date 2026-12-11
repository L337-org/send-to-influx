"""What a control expects over the steps ahead, for its planner.

Turns a control document, this cycle's readings and the forecasts the installation has stored
into the :class:`~toinflux.planner.Step` list :func:`~toinflux.planner.make_plan` plans over,
and records where each step's values came from.

**Each input at a future step comes from one of three places, and nowhere else.** An input
whose field the installation forecasts takes the stored forecast for that step, from the
shortest collected lead time that reaches it; the clock takes its exact value; any other input
takes its ``fallback``. The steps up to the first boundary are the present and take this
cycle's readings, so a signal seen now - a car charging, a door open - counts that far and no
further. Nothing is fetched: a plan is made only from what is stored, so everything it was
made from can be read back.

**The horizon is what the stored forecasts reach**, the soonest end among the forecast inputs
the plan reads, so it can never run past the data; ``plan.horizon_hours`` caps it, and is the
only bound where the plan reads no forecast at all.

**The plan respects the gate.** A step where ``acting.period``, its ``also_when`` or
``acting.when`` would stop the control offers only the state its devices are left in, costed
from what they draw there, so a plan acts ahead of a window closing rather than planning output
it will never be allowed to deliver.

Imports nothing from the MCP layer, so a control process can use it without the SDK.
"""

__author__ = "Gavin Lucas"
__copyright__ = "Copyright (C) 2026 Gavin Lucas"
__license__ = "MIT"

import dataclasses
import datetime
import functools
import math
import time
from dataclasses import dataclass

from toinflux.controller import Controller
from toinflux.controls import (
    CONTROLLED_KEY,
    DEFAULT_PLAN_STEP_MINUTES,
    is_clock_input,
    model_parameters,
    parameter_devices,
    rule_constants,
    rule_names,
    section,
)
from toinflux.exceptions import ConfigError, ToolParamError
from toinflux.gating import Gate, commands_for
from toinflux.general import render_external, source_class
from toinflux.influx import forecast_field_name, forecast_field_parts
from toinflux.inputs import history_points, source_handler
from toinflux.lookup import FORECAST, MISSING, PUBLISHED_LEAD, Value, value_at
from toinflux.plant_model import PlantModel, rule_reads
from toinflux.planner import (
    Commitment,
    Option,
    Plan,
    PlanningError,
    PlanningTimeout,
    Step,
    cheapest_hold,
    draw,
    drift_of,
    forecast_change,
    forecast_reach,
    forecast_spacing,
    make_plan,
)
from toinflux.rules import RuleEvaluationError, RuleSyntaxError, parse_rule
from toinflux.schedule import clock_reading, control_zone
from toinflux.staging import build_ladder, first_at_each_level, minimum_transition

#: The key a control document plans under.
PLAN_KEY = "plan"

#: The shares of a step a mix of two neighbouring rungs spends at the upper one, over a step longer
#: than a cycle: fine enough for a plan to say how hard to run, few enough to keep the options a
#: step - each rung, and one mix per share for each pair of neighbours - small, since planning
#: time grows with them. Such a step is planned again before it runs, so its mix is never carried
#: out as planned and coarse shares cost little.
MIX_SHARES = (0.25, 0.5, 0.75)

#: The same over a step one cycle long, which is what runs: the window carries out any share a
#: device's minimum allows, so finer shares let the plan run no more than it needs.
CYCLE_MIX_SHARES = tuple(index / 20 for index in range(1, 20))

#: Seconds, or a share of a cycle, that is only rounding: a step a hair short of a cycle is a cycle.
_ROUNDING = 1e-6

#: The price of a unit of power at every step where a plan has no ``cost``, so of the plans that
#: keep the limits it takes the one that draws least.
NO_COST_PRICE = 1.0

#: The step length where a plan names none: see ``controls.DEFAULT_PLAN_STEP_MINUTES``.
DEFAULT_STEP_MINUTES = DEFAULT_PLAN_STEP_MINUTES

#: Where a value at a future step came from, as recorded: this cycle's reading, the clock, a
#: stored forecast (with its lead time appended), or the input's fallback.
FROM_READING = "reading"
FROM_CLOCK = "clock"
FROM_FORECAST = "forecast"
FROM_PUBLISHED = "published"


#: How far past now a published series is read. Each source bounds what it stores; this only
#: has to reach past that, and stays well inside MAX_FORECAST_POINTS at half-hour slots.
_PUBLISHED_READ_HOURS = 7 * 24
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
            ``clock``, ``fallback``, ``published``, or ``forecast <N>h``
        values (tuple): per step, input name -> the value it was planned with, for the same
            inputs as ``sources``
        horizon (float): unix seconds the horizon ends at
        step_seconds (float): the plan's step length; the steps that start on a whole multiple
            of it since the epoch are the ones every cycle's plan shares
        setpoint (float): where the control wants the reading, from
            :func:`~toinflux.planner.cheapest_hold`
        setpoint_unbounded (bool): True where the cost was still falling at the edge of the
            setpoint's widest search, so ``setpoint`` is where it stopped rather than the cheapest
    """

    plan: Plan
    sources: tuple
    values: tuple
    horizon: float
    step_seconds: float = 0.0
    setpoint: float = math.nan
    setpoint_unbounded: bool = False


def _rfc3339(moment):
    """Return unix seconds as an RFC3339 time for a range query.

    Args:
        moment (float): unix seconds

    Returns:
        str: the time, UTC
    """
    return datetime.datetime.fromtimestamp(moment, datetime.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


class Lookahead:
    """One control's planning, to be built once per process from its document and asked each cycle.

    Parses everything the document says about planning when built, so a rule that does not
    parse is a configuration fault at start rather than a failed plan every cycle.
    """

    def __init__(self, document, controller=None):
        """Read the plan, the model and the rules from a control document.

        Args:
            document (dict): the control document, with a ``plan`` section
            controller (Controller or None): the control's own controller, whose parsed
                ``output.max_level`` the plan works out ahead; one is built from the document
                where None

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
        # The plan's own slots, which `CONTROL_RULE_SLOTS` lists. `output.max_level` is the
        # controller's, parsed once there and worked out ahead here, so no rule slot is parsed twice.
        self.lower = _rule(plan.get("lower"), names, "plan.lower")
        self.upper = _rule(plan.get("upper"), names, "plan.upper")
        self.cost = _rule(plan.get("cost"), names, "plan.cost")
        self.penalty = _rule(plan.get("penalty"), names, "plan.penalty")
        controller = controller or Controller(document)
        self.max_level = controller.max_level_rule
        # What the window can deliver, for offering only the mixes it can: a mix is time-shared
        # within each cycle, so a share shorter than a changing device's minimum is collapsed
        # onto one rung by `staging.plan_window` and never runs as planned.
        self._min_transition_for = controller.min_transition_for
        self._cycle_seconds = float(controller.cycle_seconds)
        bias = plan.get("bias_hours")
        self.bias_hours = None if bias is None else _positive(bias, "plan.bias_hours")
        self.ladder = first_at_each_level(build_ladder(section(document, "output").get("stages") or []))
        self.devices = document.get("devices") or {}
        self._driven = parameter_devices(self.devices)
        self.inputs = document.get("inputs") or {}
        self.gate = Gate(document)
        self.zone = control_zone(document)
        # The model is read here rather than per cycle because it is part of the document, and
        # an edit restarts the process. A model that cannot be built is not a configuration
        # fault: the control runs on its setpoint rule and says why.
        # The input the plan predicts rather than reads: `controls` where it names one input. A
        # gate, cap or cost that reads it is worked out at each reading the plan considers.
        self.controlled = controlled_input(document)
        try:
            self.model = PlantModel.from_parameters(model_parameters(document), self.devices, self.inputs)
            self.model_problem = None
        except ToolParamError as exc:
            self.model, self.model_problem = None, str(exc)
        if self.model is not None and self.controlled in self.model.inputs:
            # The plan predicts this input, so it has no value of it at a future step to give the
            # term; validation refuses it, and this keeps a document that got past that planless
            # rather than failing every cycle.
            self.model, self.model_problem = None, controlled_model_term_problem(self.controlled)
        self.reads = self._inputs_read()
        reading_dependent = (lambda text: _reads_controlled(text, document)) if self.controlled else (lambda _: False)
        self.gate_reads_reading = gate_reads_reading(document)
        self.cap_reads_reading = self.max_level is not None and reading_dependent(self.max_level.source)
        self.cost_reads_reading = self.cost is not None and reading_dependent(self.cost.source)
        # Devices left as they are while the control may not act: the step before chooses for the
        # stretch, which the planner models where the stretch is known in advance.
        self.leaves_unchanged = commands_for(self.gate.closing_state(), self.devices) is None
        # What the control may run where it acts, built once for each kind of step, and the
        # level each option's top stage sits at, for a cap.
        self._acting = {}
        self._top = {}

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
        for name, (offset, series, *_) in sorted(forecasts.items()):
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

    def outlook(
        self,
        reading,
        bindings,
        now,
        forecasts,
        fallen_back=(),
        deadline=None,
        clock=None,
        model=None,
        frozen=frozenset(),
        states=None,
        remaining=None,
        backoff=0.0,
    ):
        """Plan from this cycle's readings and the stored forecasts.

        **The steps begin a cycle each**, from now to the first fixed boundary at least a whole
        step away, and then run on the fixed boundaries - whole multiples of the step length
        since the epoch. A choice in a one-cycle step is committed for as long as it really is,
        since the plan is made again next cycle, and across those steps the plan knows which
        rung is in force and how long a device a switch commits must still hold
        (:class:`~toinflux.planner.Commitment`). The steps on boundaries land on the same
        future timestamps as the last cycle's plan, so the plan a cycle records overwrites the
        last one's rather than adding a plan's worth of points every cycle.

        Args:
            reading (float): the controlled reading now, ``controls`` as this cycle evaluated it
            bindings (dict): name -> value, as this cycle gathered them
            now (float): unix seconds, the start of this cycle
            forecasts (dict): from :func:`stored_forecasts`
            fallen_back (collections.abc.Iterable): the inputs this cycle used a fallback for
            deadline (float or None): when planning must finish, on ``clock``
            clock (callable or None): what the deadline is measured on; the planner's default
                where None
            model (PlantModel or None): the model to plan with, the document's corrected by its
                bias estimate; the document's own where None
            frozen (frozenset): switched devices still inside their ``min_transition_seconds``,
                which the first step may not move
            states (dict or None): device name -> the state it is in now, which is what "may not
                move" is measured against
            remaining (dict or None): switched device name -> seconds it must still hold its
                state, for each device inside its ``min_transition_seconds`` now
            backoff (float): how far to move the limits in, each toward the other, for how far the
                reading may truly be from what the plan starts from

        Returns:
            Outlook: the plan and what it was made from

        Raises:
            PlanningError: where no plan can be made, saying why
        """
        if self.model is None:
            raise PlanningError(f"there is no usable model: {self.model_problem}")
        end = self.horizon(forecasts, now)
        starts = self._starts(now, end)
        if not starts:
            capped = self.horizon_seconds is not None and end >= now + self.horizon_seconds - 1e-6
            reach = "plan.horizon_hours reaches" if capped else "the stored forecasts reach"
            raise PlanningError(
                f"{reach} {max(0.0, end - now) / 60:.0f} minutes ahead, less than one whole "
                f"{self.step_seconds / 60:g}-minute step"
            )
        fallen = set(fallen_back)
        present = {
            name: (FROM_FALLBACK if name in fallen else _present_source(spec)) for name, spec in self.inputs.items()
        }
        # This cycle's readings stand for the present up to the first boundary, as they would for
        # one step running to it: a signal seen now counts that far and no further.
        boundary = (math.floor(now / self.step_seconds) + 1) * self.step_seconds
        steps, sources, used = [], [], []
        for start, seconds in starts:
            if start < boundary:
                values, origin = self._present_bindings(bindings, start), present
            else:
                values, origin = self._future_bindings(start, forecasts, now)
            steps.append(self._step(start, seconds, values, backoff))
            sources.append(origin)
            used.append({name: values[name] for name in origin if name in values})
        # **A limit binds at the end of a step, so it is the limit in force then**: the one worked
        # out at the next step's start. Worked out at its own start, a floor from 23:30 would bind
        # first on the reading at 23:45. The last step, with nothing after it, keeps its own.
        for index in range(len(steps) - 1):
            following = steps[index + 1]
            steps[index] = dataclasses.replace(
                steps[index], lower=following.lower, upper=following.upper, limits=following.limits
            )
        planning_model = self.model if model is None else model
        # The setpoint is worked out from the steps before they are narrowed below.
        aimed = tuple(steps)
        # The step that chooses for a stretch the devices are left in chooses only what can be left
        # in place: a mix of two stages that switch something is time-shared within each cycle,
        # so after the last one the devices sit at one stage or the other, never the mix.
        for index in range(len(steps) - 1):
            if steps[index + 1].holds and not steps[index].holds:
                kept = tuple(option for option in steps[index].options if self._can_be_left(option))
                steps[index] = dataclasses.replace(steps[index], options=kept)
        # **The first step offers only what can run now.** A device still inside its minimum keeps
        # the state it is in for this cycle whatever the plan says - `reachable_ladder` sees to
        # that - so a first step that moved it would be commanded as something else, and the plan
        # would carry on from a level that never ran. Only the first: later steps start after the
        # minimum has run out, and are planned again before then anyway.
        if frozen and steps[0].options:
            reachable = tuple(option for option in steps[0].options if self._leaves(option, frozen, states or {}))
            # As `reachable_ladder` does: where nothing leaves them as they are, the devices are in
            # a combination the ladder does not describe, and holding them is not possible.
            if any(option.rung is not None for option in reachable):
                steps[0] = dataclasses.replace(steps[0], options=reachable)
        kwargs = {} if clock is None else {"clock": clock}
        plan = make_plan(
            planning_model,
            reading,
            steps,
            deadline=deadline,
            commitment=self._commitment(states, remaining),
            **kwargs,
        )
        target = self._setpoint(planning_model, aimed, plan, reading)
        return Outlook(
            plan=plan,
            sources=tuple(sources),
            values=tuple(used),
            horizon=end,
            step_seconds=self.step_seconds,
            setpoint=target.reading,
            setpoint_unbounded=target.unbounded,
        )

    def _setpoint(self, model, steps, plan, reading):  # noqa: DOC502
        """Return where the control wants the reading: the target its devices are running for.

        **Each step's target is the reading cheapest to hold under that step's conditions**
        (:func:`~toinflux.planner.cheapest_hold`), with every rung on the ladder, so not narrowed
        by a gate or cap, by what can be left in place, or by a device inside its minimum. A
        heater the gate keeps off above 5 does not make holding 6 free, and one that must stay on
        two more minutes does not move the target.

        **Where the plan runs its devices now, the most demanding target from now until it next
        starts them again**: heat bought now is for the steps it runs over and those it carries
        the reading through after, up to where the next heat is bought. So the setpoint stands
        past the reading while the plan pushes, even where the push is for a colder hour ahead
        than this one. Where the plan runs nothing now, this step's target alone: nothing now is
        working towards a later one. Where the devices push both ways, so "running" has no one
        direction, likewise this step's alone.

        Args:
            model (PlantModel): the model planned with
            steps (tuple): the Steps, before the plan's narrowing
            plan (Plan): the plan made from them
            reading (float): the reading now

        Returns:
            Target: the setpoint, and whether its search found a cheapest reading

        Raises:
            PlanningError: where a step's target cannot be worked out
        """
        drift = drift_of(model)
        rungs = self._rungs(cycle=True)

        def target(index):
            whole = dataclasses.replace(steps[index], options=rungs, allowed=None)
            return cheapest_hold(model, whole, reading, drift)

        def pushes(index):
            # Further the devices' way than the ladder's least push under the same inputs.
            planned = plan.steps[index]
            if planned.option.rung is None:
                return False
            inputs = planned.step.inputs
            least = min(drift * model.rate(0.0, option.outputs, inputs) for option in rungs)
            return drift * model.rate(0.0, planned.option.outputs, inputs) > least + 1e-12

        if not drift or not pushes(0):
            return target(0)
        end = 1
        while end < len(plan.steps) and pushes(end):
            end += 1
        while end < len(plan.steps) and not pushes(end):
            end += 1
        return max((target(index) for index in range(end)), key=lambda found: drift * found.reading)

    def _commitment(self, states, remaining):
        """Return what the devices are committed to now, for the plan's one-cycle steps.

        Args:
            states (dict or None): device name -> the state it is in now
            remaining (dict or None): switched device name -> seconds it must still hold

        Returns:
            Commitment: the commitment
        """
        cycle = self._cycle_seconds
        cycles = {}
        for device in self.devices:
            minimum = float(self._min_transition_for(device))
            # A switch held for less than a cycle is free again by the next one; a driven device
            # holds no switch, and the window never splits it.
            if device not in self._driven and minimum > cycle:
                cycles[device] = math.ceil(minimum / cycle - _ROUNDING)
        # Matched on the devices a switch commits and nothing else: a driven device mixed between
        # two stages sits at a value neither sets, and is no commitment.
        rung = None
        if states:
            for position, stage in enumerate(self.ladder):
                if all(
                    states.get(device) == state
                    for device, state in stage.states.items()
                    if device in states and device in cycles
                ):
                    rung = float(position)
                    break
        held = {
            device: math.ceil(max(float(seconds), 0.0) / cycle - _ROUNDING)
            for device, seconds in (remaining or {}).items()
            if device in cycles
        }
        return Commitment(cycle_seconds=cycle, cycles=cycles, rung=rung, remaining=held)

    def _starts(self, now, end):
        """Return each step's start and length, from now to the last whole step before the end.

        Args:
            now (float): unix seconds
            end (float): unix seconds the horizon ends at

        Returns:
            list: ``(start, seconds)`` pairs; empty where not one whole step fits
        """
        step, cycle = self.step_seconds, self._cycle_seconds
        # The first boundary at least a whole step away: a one-cycle step must not be all that
        # stands between now and the first whole step.
        boundary = (math.floor(now / step) + 1) * step
        if boundary - now < step:
            boundary += step
        starts, moment = [], now
        while moment < min(boundary, end) - _ROUNDING:
            seconds = min(cycle, boundary - moment)
            if moment + seconds > end + _ROUNDING:
                break
            starts.append((moment, seconds))
            moment += seconds
        while boundary + step <= end + _ROUNDING:
            starts.append((boundary, step))
            boundary += step
        # A plan needs to reach at least one whole step ahead.
        return starts if starts and starts[-1][0] + starts[-1][1] - now >= step - _ROUNDING else []

    def _present_bindings(self, bindings, start):
        """Return the bindings a step before the first boundary is planned with.

        This cycle's, but the clock at the step's own start: it is known exactly, and a limit or
        a cost written on it binds then, not at the minute the cycle began.

        Args:
            bindings (dict): this cycle's bindings
            start (float): unix seconds the step begins

        Returns:
            dict: name -> value
        """
        values = dict(bindings)
        for name, spec in self.inputs.items():
            if is_clock_input(spec):
                values[name] = clock_reading(spec.get("field"), start, self.zone)
        return values

    def _future_bindings(self, start, forecasts, now):
        """Return the bindings a future step is planned with, and where each input's came from.

        **Each input's value from :func:`toinflux.lookup.value_at`**: the freshest forecast
        covering the step's start, or for an input whose field names a lead, covering that long
        after it. ``temperature_2m_forecast_4h`` is a look-ahead, the value four hours on: what
        the same input reads live when the step arrives.

        Args:
            start (float): unix seconds the step begins
            forecasts (dict): from :func:`stored_forecasts`
            now (float): unix seconds the plan is made at

        Returns:
            tuple: (name -> value, input name -> where it came from)

        Raises:
            PlanningError: where an input the plan reads has no value for the step
        """
        values = rule_constants(self.document)
        origin = {}
        for name in sorted(self.reads):
            spec = self.inputs[name]
            if is_clock_input(spec):
                values[name], origin[name] = clock_reading(spec.get("field"), start, self.zone), FROM_CLOCK
            elif name in forecasts:
                offset, series, *span = forecasts[name]
                moment = start + offset * 3600.0
                if span:
                    change = forecast_change(series, moment, span[0])
                    found = Value(MISSING) if change is None else Value(FORECAST, float(change[0]), lead=change[1])
                else:
                    found = value_at(moment, now, forecasts=series)
                # A value is None only where nothing covered the moment, so this is the found test too.
                if found.value is None:
                    reach = "" if found.reaches is None else f"; its forecasts reach {_rfc3339(found.reaches)}"
                    raise PlanningError(f"input {name!r} has no stored forecast for {_rfc3339(moment)}{reach}")
                values[name] = float(found.value)
                origin[name] = FROM_PUBLISHED if found.lead == PUBLISHED_LEAD else f"{FROM_FORECAST} {found.lead}h"
            elif "fallback" in spec:
                values[name], origin[name] = float(spec["fallback"]), FROM_FALLBACK
            else:
                raise PlanningError(
                    f"input {name!r} has no collected forecast and no fallback, so the plan has no value for it "
                    f"after now"
                )
        return values, origin

    def _step(self, start, seconds, values, backoff=0.0):
        """Return one Step, evaluating the plan's rules and the gate with its bindings.

        **A gate, cap or cost that reads the controlled reading is worked out at each reading the
        plan considers**, by the Step's ``allowed`` and ``pricing``, with that reading in place
        of the input; anything else is worked out once for the step. **The penalty always is**,
        at the reading the plan predicts for the step's end, since pricing that reading is what
        it is for.

        Args:
            start (float): unix seconds the step begins
            seconds (float): its length
            values (dict): name -> value for the step
            backoff (float): how far to move each limit in, toward the other

        Returns:
            Step: the step

        Raises:
            PlanningError: where a rule cannot be evaluated, or the state the devices are left
                in cannot be costed or predicted
        """
        moment = datetime.datetime.fromtimestamp(start, datetime.UTC)
        when = _rfc3339(start)
        try:
            lower = None if self.lower is None else self.lower.evaluate(values)
            upper = None if self.upper is None else self.upper.evaluate(values)
            limits = (lower, upper)
            if lower is not None and upper is not None:
                # No further than they meet: crossed, every reading between them would be equally
                # far outside both, and the cheapest would lie beyond the limit the devices push
                # away from.
                backoff = min(backoff, max(0.0, (upper - lower) / 2))
            lower = None if lower is None else lower + backoff
            upper = None if upper is None else upper - backoff
            # Without a cost every plan that keeps the limits would tie at zero, and the first
            # option tried, the lowest whole rung that suffices, would win even where a mix below
            # it would do: a price of one makes the cheapest plan the one that draws least.
            if self.cost is None:
                price = NO_COST_PRICE
            else:
                price = 0.0 if self.cost_reads_reading else self.cost.evaluate(values)
            acting = None if self.gate_reads_reading else self.gate.would_act(values, moment)
            static_cap = None if self.cap_reads_reading else self._cap(values)
        except RuleEvaluationError as exc:
            raise PlanningError(f"at {when}: {render_external(exc)}") from exc
        inputs = {name: values[name] for name in self.model.inputs}  # pyright: ignore[reportOptionalMemberAccess] - only `outlook` steps, and it refuses a missing model first
        # Each bound once to this step's inputs, so the planner, which asks at many
        # readings, works out only what the reading changes.
        pricing = None
        # The cost test repeats what cost_reads_reading already holds, so the type checker sees it.
        if self.cost is not None and self.cost_reads_reading:
            pricing = _guarded(self.cost.bind(values, self.controlled).evaluate, when)
        penalty = None
        if self.penalty is not None:
            penalty = _guarded(self.penalty.bind(values, self.controlled).evaluate, when)
        made = functools.partial(
            Step, start, seconds, inputs, lower, upper, price, pricing=pricing, penalty=penalty, limits=limits
        )
        rungs = self._rungs(seconds <= self._cycle_seconds + _ROUNDING)
        if acting is False:
            if self.leaves_unchanged:
                return made(rungs, holds=True)
            return made((self._left_in(),))
        if acting is True and not self.cap_reads_reading:
            return made(tuple(option for option in rungs if self._under(option, static_cap)))
        return made(*self._open_by_reading(values, moment, when, acting, static_cap, rungs))

    def _open_by_reading(self, values, moment, when, acting, static_cap, rungs):
        """Return a step's options, and which are open from each reading, where that depends on it.

        Args:
            values (dict): the step's bindings
            moment (datetime.datetime): when the step begins
            when (str): the same, for messages
            acting (bool or None): whether the control acts, or None where the gate reads the reading
            static_cap (float or None): the cap, where it does not read the reading
            rungs (tuple): what the control may run over the step where it acts

        Returns:
            tuple: (options, ``allowed``), as a Step takes them

        Raises:
            PlanningError: where the devices are left unchanged and the gate reads the reading
        """
        if acting is None and self.leaves_unchanged:
            raise PlanningError(
                "the devices are left unchanged while the control may not act, and whether it acts depends on the "
                "reading the plan predicts, so which steps hold what cannot be known in advance"
            )
        options = rungs + ((self._left_in(),) if acting is None else ())
        # Whether the control acts and where the cap is, at a reading: worked out once per reading
        # and shared by every option asked about there, since the planner asks for each in turn.
        answers = {}

        def at_reading(reading):
            if reading not in answers:
                at = self._at(values, reading)
                acts = acting if acting is not None else self.gate.would_act(at, moment)
                cap = static_cap if not self.cap_reads_reading else (self._cap(at) if acts else None)
                answers[reading] = (acts, cap)
            return answers[reading]

        def open_(reading, option):
            acts, cap = at_reading(reading)
            if option.rung is None:
                return not acts
            return acts and self._under(option, cap)

        return options, _guarded(open_, when)

    def _at(self, values, reading):
        """Return a step's bindings with the controlled input at a reading the plan considers.

        Args:
            values (dict): the step's bindings
            reading (float): the reading

        Returns:
            dict: the bindings
        """
        return {**values, self.controlled: reading}

    def _cap(self, values):  # noqa: DOC502
        """Return ``output.max_level`` at a step, or None where there is no cap.

        Args:
            values (dict): the step's bindings

        Returns:
            float or None: the cap

        Raises:
            RuleEvaluationError: where the cap cannot be evaluated
        """
        if self.max_level is None:
            return None
        return self.max_level.evaluate(values)

    def _under(self, option, cap):
        """Return whether an option is within a cap, as ``staging.cap_ladder`` reads one.

        A rung above the cap is removed, and so is a mix that spends part of the step on one; where
        no rung is at or below the cap, the lowest is kept.

        Args:
            option (Option): a rung or a mix
            cap (float or None): the cap

        Returns:
            bool: whether it is open
        """
        if cap is None:
            return True
        top = self._top[id(option)]
        lowest = self.ladder[0].level
        return top <= cap or (lowest > cap and top == lowest)

    def _rungs(self, cycle=False):  # noqa: DOC502
        """Return what the control may run over a step where it acts: each rung, and mixes.

        **A mix of two neighbouring rungs**, each held for a share of the step, as the controller
        time-proportions between them in the present: a plan that could only name whole rungs
        could not say "60% for the next hour". A mix's outputs and draw are the shares' weighted
        sum, which is what the model, linear in the outputs, makes of the step. Its ``rung`` is
        its place on the ladder the plan works from, one stage per level: 1.25 is a quarter of
        the step at the rung above 1. Over a step one cycle long the shares are finer
        (:data:`CYCLE_MIX_SHARES`), and each mix carries the dwells the window runs it as.

        Args:
            cycle (bool): whether the step is one cycle long

        Returns:
            tuple: Options, built once for each kind of step

        Raises:
            PlanningError: where a device's draw cannot be read
        """
        if cycle not in self._acting:
            whole = [self._option(float(position), stage.states) for position, stage in enumerate(self.ladder)]
            options = list(whole)
            for position, option in enumerate(whole):
                self._top[id(option)] = self.ladder[position].level
            for position in range(len(whole) - 1):
                below, above = whole[position], whole[position + 1]
                minimum = minimum_transition(
                    self.ladder[position], self.ladder[position + 1], self._min_transition_for, self._driven
                )
                for share in CYCLE_MIX_SHARES if cycle else MIX_SHARES:
                    if min(share, 1 - share) * self._cycle_seconds < minimum:
                        # Collapsed onto one rung by the window every cycle, so never run: offered,
                        # the plan would choose a level and predict from a mix the devices do not do.
                        continue
                    mixed = Option(
                        rung=position + share,
                        outputs={
                            device: below.outputs[device] * (1 - share) + above.outputs[device] * share
                            for device in below.outputs
                        },
                        power=self._mix_power(position, share),
                        dwells=self._dwells(position, share) if cycle else (),
                    )
                    options.append(mixed)
                    self._top[id(mixed)] = max(self.ladder[position].level, self.ladder[position + 1].level)
            self._acting[cycle] = tuple(options)
        return self._acting[cycle]

    def _dwells(self, position, share):
        """Return how the window runs a mix of a stage and the one above it within a cycle.

        As ``staging.plan_window`` commands it: the lower stage first, then the upper, each for
        its share, a driven device holding the value between the two throughout. Where only
        driven devices differ between the stages nothing switches, and it is one dwell.

        Args:
            position (int): the lower stage's place on the ladder
            share (float): the share of the cycle at the stage above

        Returns:
            tuple: ``(share, outputs)`` pairs, as an Option's ``dwells``; empty for one dwell
        """
        below, above = self.ladder[position].states, self.ladder[position + 1].states
        switching = [device for device in below if device not in self._driven and below[device] != above[device]]
        if not switching:
            return ()
        held = {
            device: float(below[device]) * (1 - share) + float(above[device]) * share
            for device in below
            if device in self._driven
        }
        lower = {**{device: float(state) for device, state in below.items()}, **held}
        upper = {**{device: float(state) for device, state in above.items()}, **held}
        return ((1 - share, lower), (share, upper))

    def level_to_leave(self, outlook, closing=None):
        """Return the level to command now, where the devices are about to be left as they are.

        The step before the first that holds is the one that chose for the stretch, and the
        devices must be at its rung when the control stops acting: the PID does not know the
        stretch is coming, so its demand is not the plan's choice. A mix's level lies between its
        two stages', as its share says.

        **Two ways a cycle is the one to command it.** Where the present step is that choosing
        step; and where this is the control's last cycle before it stops acting (``closing``) and
        the choosing step has begun by then. The second is needed because the gate is asked
        only at each step's start: a period ending at 20:32 holds from the 20:45 step, so the
        20:30 step chooses, and a cycle at 20:27 is the last that acts, though the step after
        its own does not hold.

        Args:
            outlook (Outlook): this cycle's plan
            closing (float or None): unix seconds the next cycle begins, where the control will
                not act then; None where it will, or cannot tell

        Returns:
            float or None: the level, or None where this cycle is not the one to command it
        """
        steps = outlook.plan.steps
        # Only a step whose devices are left unchanged holds, so nothing else need be asked.
        choosing = next(
            (index for index in range(len(steps) - 1) if steps[index + 1].step.holds and not steps[index].step.holds),
            None,
        )
        if choosing is None:
            return None
        if choosing == 0 or (closing is not None and steps[choosing].step.start < closing):
            return self._level_of(steps[choosing].option.rung)
        return None

    def first_level(self, outlook):
        """Return the level the plan runs over its first step, which a planned cycle commands.

        Args:
            outlook (Outlook): this cycle's plan

        Returns:
            float or None: the level, a mix's lying between its two stages'; None where the first
            step runs the state the devices are left in, which is no level on the ladder
        """
        rung = outlook.plan.steps[0].option.rung
        return None if rung is None else self._level_of(rung)

    def _leaves(self, option, frozen, states):
        """Return whether an option leaves every frozen device in the state it is in now.

        Args:
            option (Option): a rung, a mix, or the state the devices are left in
            frozen (frozenset): devices that may not change
            states (dict): device name -> the state it is in now

        Returns:
            bool: True where it does; the state the devices are left in always does, since it
            is not commanded while the control acts
        """
        if option.rung is None:
            return True
        position = int(option.rung)
        stages = [self.ladder[position]] + ([self.ladder[position + 1]] if option.rung != position else [])
        return all(
            stage.states.get(device) == states[device] for stage in stages for device in frozen if device in states
        )

    def closes_before(self, bindings, moment):
        """Return whether the control will not act at a moment, judged with this cycle's bindings.

        For the last cycle before the devices are left unchanged. The clock is known ahead, so the
        active period and every clock input are taken at that moment, as a plan's step takes
        them; so a window written as ``acting.when: time < 1307`` closes when it says. Other
        inputs are taken as they stand, since the next cycle's readings are not yet known.

        Args:
            bindings (dict): this cycle's bindings
            moment (float): unix seconds

        Returns:
            bool: True where it will not act; False where it will, or where the gate cannot be
            evaluated, which leaves the level to the step that holds
        """
        then = dict(bindings)
        for name, spec in self.inputs.items():
            if is_clock_input(spec):
                then[name] = clock_reading(spec.get("field"), moment, self.zone)
        try:
            return not self.gate.would_act(then, datetime.datetime.fromtimestamp(moment, datetime.UTC))
        except RuleEvaluationError:
            # Said by the cycle's own gate, which evaluates the same rules for this moment.
            return False

    def _level_of(self, rung):
        """Return the level that commands a rung, a mix's lying between its two stages' levels.

        Args:
            rung (float): a ladder position, a fraction for a mix

        Returns:
            float: the level
        """
        position = int(rung)
        level = self.ladder[position].level
        if rung != position:
            level += (self.ladder[position + 1].level - level) * (rung - position)
        return float(level)

    def _can_be_left(self, option):
        """Return whether the devices can be left running an option once the control stops acting.

        A whole rung can, and a mix only where every device that differs between its two stages
        is driven, because a driven device holds one interpolated value across the window rather
        than switching between the two. Every option is already one a level reaches: see
        :func:`staging.first_at_each_level`.

        Args:
            option (Option): a rung, a mix, or the state the devices are left in

        Returns:
            bool: True where it can
        """
        if option.rung is None:
            return True
        position = int(option.rung)
        if option.rung == position:
            return True
        below, above = dict(self.ladder[position].states), dict(self.ladder[position + 1].states)
        driven = parameter_devices(self.devices)
        return all(device in driven for device in below.keys() | above.keys() if below.get(device) != above.get(device))

    def _left_in(self):
        """Return the state the devices are put in while the control may not act.

        Not called where they are left unchanged: those steps hold the step before's choice.

        Returns:
            Option: with ``rung`` None

        Raises:
            PlanningError: where the devices are left unchanged, so nothing says what they do
        """
        states = commands_for(self.gate.closing_state(), self.devices)
        if states is None:
            raise PlanningError(
                "the devices are left unchanged while the control may not act, so a plan cannot say what they do then"
            )
        return self._option(None, states)

    def _mix_power(self, position, share):  # noqa: DOC502
        """Return what a mix of a stage and the one above it draws over a step.

        **Per device, as the controller runs it.** A switched device is time-shared between the
        two stages, so it draws each stage's draw for its share of the step. A driven device is
        not: it holds one value between the two for the whole window (``staging.interpolated``),
        so it draws what its table gives at that value, which is not the average of the two ends
        where the table is not a straight line.

        Args:
            position (int): the lower stage's place on the ladder
            share (float): the share of the step at the stage above

        Returns:
            float: the draw

        Raises:
            PlanningError: where a device declares no power, or a value lies outside its table
        """
        below, above = self.ladder[position].states, self.ladder[position + 1].states
        driven = parameter_devices(self.devices)
        power = 0.0
        for device in below:
            if device in driven:
                value = float(below[device]) * (1 - share) + float(above[device]) * share
                power += self._option(None, {device: value}).power
            else:
                power += self._option(None, {device: below[device]}).power * (1 - share)
                power += self._option(None, {device: above[device]}).power * share
        return power

    def _option(self, rung, states):
        """Return an Option for a set of device states.

        Args:
            rung (float or None): the option's place on the ladder, or None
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
    the same set. The model's input terms, and every input read by the limits, the cost, the
    gate's rules and the cap - less
    the input ``controls`` names, which the plan predicts rather than reads.

    Args:
        document (dict): the control document
        model_inputs (set or None): the inputs the model has terms for; read from the
            document's ``model.inputs`` where None

    Returns:
        frozenset: input names
    """
    inputs = document.get("inputs") or {}
    names = rule_names(document)
    if model_inputs is None:
        model_inputs = {name for name in section(section(document, "model"), "inputs") if name in inputs}
    read = set(model_inputs)
    plan = document.get(PLAN_KEY) or {}
    acting = section(document, "acting")
    texts = [plan.get(key) for key in ("lower", "upper", "cost", "penalty")] + [
        acting.get("when"),
        section(acting, "period").get("also_when"),
    ]
    texts.append(section(document, "output").get("max_level"))
    for text in texts:
        if isinstance(text, str):
            read |= rule_reads(text, names)
    return frozenset(name for name in read if name in inputs and name != controlled_input(document))


def controlled_model_term_problem(name):
    """Return why a model term for the controlled input cannot be planned with.

    One message for validation and the running plan.

    Args:
        name (str): the input ``controls`` names

    Returns:
        str: the reason
    """
    return (
        f"model.inputs.{name} is a term for the input {CONTROLLED_KEY} names, which the plan predicts rather "
        f"than reads, so it has no value of it ahead; the model's own term for the reading is model.self, so "
        f"remove model.inputs.{name} and fit the model again"
    )


def controlled_input(document):
    """Return the input ``controls`` names, where it names exactly one, or None.

    The plan predicts the controlled reading rather than reading it, so a rule that reads this
    input is worked out at the reading the plan considers. Where ``controls`` combines inputs,
    no single input is the reading, and validation refuses a rule the plan works out ahead that
    reads one of them.

    Args:
        document (dict): the control document

    Returns:
        str or None: the input's name; None too where ``controls`` is not text, which structural
        validation reports
    """
    text = document.get(CONTROLLED_KEY)
    if isinstance(text, str) and text.strip() in section(document, "inputs"):
        return text.strip()
    return None


def pid_inputs(document):
    """Return the inputs ``controls`` reads.

    Args:
        document (dict): the control document

    Returns:
        set: input names, empty where ``controls`` is not text
    """
    text = document.get(CONTROLLED_KEY)
    inputs = document.get("inputs") or {}
    return (
        {name for name in rule_reads(text, rule_names(document)) if name in inputs} if isinstance(text, str) else set()
    )


def gate_reads_reading(document):
    """Return whether the gate, ``acting.when`` or ``acting.period.also_when``, reads the controlled reading.

    One answer for validation and the running plan, so the two cannot disagree about which
    documents can be planned.

    Args:
        document (dict): the control document

    Returns:
        bool: True where either reads an input ``controls`` reads; False where ``controls`` does
            not name one input, which validation refuses separately for a gate that reads it
    """
    if controlled_input(document) is None:
        return False
    acting = section(document, "acting")
    texts = (acting.get("when"), section(acting, "period").get("also_when"))
    return any(_reads_controlled(text, document) for text in texts)


def _reads_controlled(text, document):
    """Return whether a rule reads an input ``controls`` reads.

    Args:
        text (object): the rule, or None
        document (dict): the control document

    Returns:
        bool: True where it does
    """
    return isinstance(text, str) and bool(rule_reads(text, rule_names(document)) & pid_inputs(document))


def _guarded(function, when):
    """Return a function that reports a rule failure at a step as no plan.

    Args:
        function (callable): evaluates rules at a reading
        when (str): the step's time, for the message

    Returns:
        callable: the same function, raising PlanningError for a RuleEvaluationError
    """

    def guarded(*args):
        try:
            return function(*args)
        except RuleEvaluationError as exc:
            raise PlanningError(f"at {when}: {render_external(exc)}") from exc

    return guarded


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
    they cannot disagree. A ``difference`` input has the same forecast as its field; what it
    takes from it is the forecast's change, by :func:`stored_forecasts`. **Both of the source's
    lists are asked**, the lead times
    first, because a source reports which fields it would forecast whether or not forecasting
    is switched on. A live field may be forecast under another name, as carbon intensity's
    measured ``intensity_actual`` is as ``intensity``: the source's ``FORECAST_OF`` says so.
    A live field whose values ahead the source publishes, and this installation collects, is
    read from those instead, as the one series :data:`PUBLISHED_LEAD`. So is a field of a side
    measurement written ahead (``SideMeasurement.ahead_hours``) and switched on; one of a side
    measurement that is not written ahead has no values ahead.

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
    if not isinstance(section, dict) or not isinstance(field, str):
        return None
    parts = forecast_field_parts(handler, field)
    if parts is None and field in handler.published_fields_for(section):
        return field, 0, [PUBLISHED_LEAD]
    side = handler.side_input_of(field, section)
    if side is not None:
        # Written ahead and overwritten, as published values are, so read the same way.
        return (field, 0, [PUBLISHED_LEAD]) if side.ahead_hours is not None else None
    base, offset = (handler.FORECAST_OF.get(field, field), 0) if parts is None else parts
    leads = handler.forecast_lead_hours_for(section)
    if not leads or base not in handler.forecast_fields_for(section):
        return None
    return base, offset, leads


def is_look_ahead(spec, settings):
    """Return whether an input's field names a forecast lead, and so reads that far ahead.

    ``temperature_2m_forecast_4h`` is the temperature four hours after the moment it is read
    at, live or at a plan's step; ``temperature_2m`` is the temperature at it.

    Args:
        spec (dict): the input's declaration
        settings (dict): the whole parsed settings document

    Returns:
        bool: True for a field naming a lead this installation collects
    """
    source = spec.get("source")
    if not isinstance(source, str):
        return False
    try:
        handler = source_class(source)
    except ConfigError:
        return False
    forecast = forecast_of(handler, settings.get(source.lower()), spec)
    return forecast is not None and forecast[1] > 0


def stored_forecasts(  # noqa: DOC502
    session, settings, lookahead, now, enabled, settings_file=None, deadline=None, clock=time.monotonic
):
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
        clock (callable): what the deadline is measured on, ``time.monotonic`` as the planner's is

    Returns:
        dict: input name -> (lead hours of the input's own field, or 0 for a live one;
        lead hours, or :data:`PUBLISHED_LEAD` for published values, -> ``(unix seconds, value)``
        oldest first; and, for an input that reports a difference, the seconds the difference
        spans). An input is left out, and takes its fallback ahead, where its field is not
        forecast here or forecasting is off

    Raises:
        SourceConnectionError: where InfluxDB cannot be read
        PlanningError: where a series is longer than :data:`MAX_FORECAST_POINTS`, or the deadline
            passes before the reads are done
        ConfigError: where a source is disabled or its section unusable
    """
    found = {}
    for name in lookahead.forecast_inputs():
        spec = lookahead.inputs[name]
        with source_handler(
            spec["source"], enabled, settings_file=settings_file, instance=spec.get("instance")
        ) as handler:
            read = input_forecasts(session, settings, handler, name, spec, now, deadline, clock)
            section = handler.source_settings
        if read is None:
            continue
        offset, series = read
        if spec.get("difference") is True:
            # A difference reads the change between two of the field's points, which the collector
            # writes an interval apart, so the forecast's change over that interval stands for it.
            found[name] = (offset, series, _collection_interval(section, series))
        else:
            found[name] = (offset, series)
    return found


def input_forecasts(session, settings, handler, name, spec, now, deadline=None, clock=time.monotonic):  # noqa: DOC503
    """Return one input's stored forecasts around now, or None where its field is not forecast here.

    One range query per collected lead time, from a little before now to as far as that lead
    reaches. Shared by :func:`stored_forecasts`, for a plan, and by a live cycle whose reading
    is too old or whose field is a look-ahead, so both read the same series.

    Args:
        session (requests.Session): the session to query through
        settings (dict): the whole parsed settings document
        handler (DataHandler): the input's source handler, scoped to its instance
        name (str): the input's name, for messages
        spec (dict): the input's declaration
        now (float): unix seconds
        deadline (float or None): when the reads must finish, on ``clock``
        clock (callable): what the deadline is measured on

    Returns:
        tuple or None: ``(lead hours of the input's own field or 0, lead hours -> (unix seconds,
        value) slots oldest first)``

    Raises:
        SourceConnectionError: where InfluxDB cannot be read
        PlanningError: where a series is longer than :data:`MAX_FORECAST_POINTS`, or the deadline
            passes before the reads are done
    """
    # The handler's own section, which is also what the reads resolve the database from.
    forecast = forecast_of(handler, handler.source_settings, spec)
    if forecast is None:
        return None
    base, offset, leads = forecast
    series = {}
    for lead in leads:
        if deadline is not None and clock() > deadline:
            raise PlanningTimeout("reading the stored forecasts took longer than planning may take")
        published = lead == PUBLISHED_LEAD
        points = history_points(
            session,
            settings,
            handler,
            base if published else forecast_field_name(base, lead),
            _rfc3339(now - _LOOKBACK_SECONDS),
            _rfc3339(now + (_PUBLISHED_READ_HOURS if published else lead + 1) * 3600.0),
            MAX_FORECAST_POINTS + 1,
            ahead=published,
        )
        if len(points) > MAX_FORECAST_POINTS:
            raise PlanningError(
                f"input {name!r}: the {'published values' if published else f'{lead}h forecast'} of "
                f"{base!r} hold more than {MAX_FORECAST_POINTS} points ahead, more than a plan reads"
            )
        series[lead] = points
    return offset, series


def _collection_interval(section, series):
    """Return the seconds between a source's collections, which a difference spans.

    Args:
        section (dict): the source's settings section
        series (dict): its forecast series, whose slot spacing stands in where the section names no
            interval

    Returns:
        float: seconds
    """
    interval = section.get("interval")
    if isinstance(interval, (int, float)) and not isinstance(interval, bool) and interval > 0:
        return float(interval)
    spacings = [spacing for spacing in (forecast_spacing(points) for points in series.values()) if spacing]
    return min(spacings) if spacings else 3600.0
