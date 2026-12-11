"""One control's closed loop: inputs and rules in, a window plan out.

Holds the PID between cycles, because that is where the integral lives. Everything else a
cycle needs - the current input values, the clock - is passed in, so a two-hour hold or a
daylight-saving boundary is a sequence of calls rather than a wait.

The loop itself is deliberately small. Reading inputs is :mod:`toinflux.inputs`, turning a
demand into device states is :mod:`toinflux.staging`, and deciding whether to actuate at all
is the supervisor's. What is here is the part that has to remember something.
"""

__author__ = "Gavin Lucas"
__copyright__ = "Copyright (C) 2025 Gavin Lucas"
__license__ = "MIT"

import hashlib
import json
import logging

import math
import re
import time
from dataclasses import dataclass

from simple_pid import PID

from toinflux.exceptions import ConfigError
from toinflux.general import render_values
from toinflux.controls import (
    CONTROLLED_KEY,
    DEFAULT_CYCLE_SECONDS,
    RESUMABLE_HOLD_SECONDS,
    SETPOINT_NAME,
    parameter_devices,
    rule_names,
)
from toinflux.rules import RuleEvaluationError, parse_rule
from toinflux.staging import build_ladder, cap_ladder, plan_window, reachable_ladder


@dataclass(frozen=True)
class StepTerms:
    """What one step of the loop worked from and arrived at, for the record of it.

    **The PID's terms only where the PID decided.** A planned cycle commands its plan's level and
    does not step the PID, so its terms and gains are None there: a shadow PID's numbers beside a
    level it did not choose would mislead anybody tuning it.

    Attributes:
        input (float): the evaluated input rule
        setpoint (float): the setpoint in force: on a planned cycle where the plan wants
            the reading; otherwise the evaluated setpoint rule
        demand (float): the level asked of the ladder: the plan's first step on a planned cycle,
            otherwise what the PID asked for
        p (float or None): the proportional term's contribution to the demand
        i (float or None): the integral, which is the integral term's contribution
        d (float or None): the derivative term's contribution
        kp (float or None): the proportional gain in effect
        ki (float or None): the integral gain in effect
        kd (float or None): the derivative gain in effect
        curve (tuple): Stage, the ladder as capped for this step, which a driven device's
            value was read off and which ``delivered`` is read back against
    """

    input: float
    setpoint: float
    demand: float
    p: "float | None"
    i: "float | None"
    d: "float | None"
    kp: "float | None"
    ki: "float | None"
    kd: "float | None"
    curve: tuple


#: What a control document says that does *not* change what the loop's memory means. The
#: fingerprint is everything else, so a key added to the format is covered without anybody
#: remembering to add it - which is the mistake this list exists to stop repeating.
#:
#: `name` and `enabled` are bookkeeping. `timezone` and `acting.period` say when a control
#: acts, `acting.when` says whether, and `acting.safe_state` says what happens when it does
#: not - none of which changes the units or the range of an error accumulated while it was
#: acting, so the whole of `acting` is left out.
_LOOP_IRRELEVANT_KEYS = frozenset({"name", "enabled", "timezone", "acting"})

#: The same, at the positions the format puts them. `max_age` decides how fresh a reading must
#: be rather than what it measures, `fallback` what to assume when there is none, and a
#: transition minimum is a promise about wear rather than about scale; all three are edited in
#: ordinary tuning, and discarding a hard-won integral for any of them would be the
#: over-reaction this digest is deliberately narrow to avoid.
#:
#: **By position, not by name.** Stripping every key so called, wherever it appeared, also
#: stripped a device or a parameter the operator had *named* `max_age` - removing that
#: binding or that value from the digest entirely, which is the opposite of what the exclusion
#: is for. A control's own names share a namespace with nothing.
_LOOP_IRRELEVANT_AT = (("inputs", "max_age"), ("inputs", "fallback"), ("devices", "min_transition_seconds"))


def _with_text_keys(value):
    """Return a value with every mapping's keys as text, so a digest can sort them.

    A ``power`` table may key its points by number or by text that reads as one, and YAML gives
    either (``1e3`` loads as text), so one table can hold both; ``json.dumps(sort_keys=True)``
    cannot order an int beside a str and raised, stopping a valid control at every start.

    Args:
        value (object): part of a control document

    Returns:
        object: the same, with ``str()`` of every key
    """
    if isinstance(value, dict):
        return {str(key): _with_text_keys(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_with_text_keys(item) for item in value]
    return value


def document_digest(document):
    """Return a short digest of a whole control document.

    Unlike :attr:`Controller.fingerprint`, nothing is left out: it answers "is this still the
    document that was running", for a report a control wrote about itself.

    Args:
        document (dict): the control document, in the current layout

    Returns:
        str: a short digest, stable across processes and Python versions
    """
    material = json.dumps(_with_text_keys(document), sort_keys=True, default=str)
    return hashlib.sha256(material.encode()).hexdigest()[:16]


def _loop_material(document):
    """Return the document reduced to what the loop's memory is meaningful against.

    Taken over the current layout, which a 7.0 document is converted to on load, so converting
    a document keeps its memory. Memory stored by 7.0 does not match, so each control starts
    afresh once at the upgrade to 7.1.

    Args:
        document (dict): the control document, in the current layout

    Returns:
        dict: the same document without the parts that do not bear on the memory
    """
    material = {key: value for key, value in document.items() if key not in _LOOP_IRRELEVANT_KEYS}
    for section, setting in _LOOP_IRRELEVANT_AT:
        entries = material.get(section)
        if isinstance(entries, dict):
            material[section] = {
                name: {k: v for k, v in entry.items() if k != setting} if isinstance(entry, dict) else entry
                for name, entry in entries.items()
            }
    output = material.get("output")
    if isinstance(output, dict):
        material["output"] = {k: v for k, v in output.items() if k != "min_transition_seconds"}
    # **What to start from when there is nothing to resume is not what a memory means.** It is
    # read only where no integral survived, so a stored one is unaffected by it - and leaving it
    # in would make editing it discard the very integral it exists to stand in for.
    pid = material.get("pid")
    if isinstance(pid, dict):
        material["pid"] = {k: v for k, v in pid.items() if k != "starting_output"}
    return material


#: Settings the bias is not meaningful against, beyond what the loop's memory already drops.
#: A device's ``power`` prices its energy; ``max_level`` caps what is asked of the ladder and
#: ``cycle_seconds`` how often, and the bias is a rate, so none of them changes how far the
#: model is off the plant.
_BIAS_IRRELEVANT_AT = (("devices", "power"),)
_BIAS_IRRELEVANT_OUTPUT = frozenset({"max_level", "cycle_seconds"})

#: A name a rule could read, for keeping the parameters the controlled reading is built from.
_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


def bias_fingerprint(document):
    """Return what a planned control's bias estimate is only meaningful against.

    **The loop's own fingerprint, less what cannot change how far the model is off the plant.**
    Built the same way, everything less a named few, for the reason :attr:`Controller.fingerprint`
    gives: a missed exclusion costs some re-learning, a missed inclusion resumes from an
    estimate about another plant. Its few are the loop's, and:

    - the plan's own section and the PID's: gains, a setpoint rule, limits, cost, step,
      horizon and the bias's own time constant change what is chased or how quickly, not what
      the model gets wrong;
    - the parameters, except any the controlled reading is built from: editing the floor a
      limit reads keeps the bias as editing the limit itself does. A parameter is kept where
      its name merely appears in ``controls``, which errs towards keeping it;
    - a device's ``power``, and ``output.max_level`` and ``output.cycle_seconds``;
    - every input except those the model reads and those the controlled reading is built from:
      an input read only by a limit, the gate or a cap changes what is chased or when, not
      what the model gets wrong, so adding, removing or editing one keeps the bias.

    The model, the devices and their ladder, what the model's inputs read and the controlled
    reading are all still in it.

    Args:
        document (dict): the control document, in the current layout

    Returns:
        str: a short digest, stable across processes and Python versions
    """
    material = {key: value for key, value in _loop_material(document).items() if key not in ("plan", "pid")}
    read = set(_NAME.findall(str(document.get(CONTROLLED_KEY) or "")))
    parameters = material.get("parameters")
    if isinstance(parameters, dict):
        material["parameters"] = {name: value for name, value in parameters.items() if name in read}
    inputs = material.get("inputs")
    if isinstance(inputs, dict):
        model = document.get("model") if isinstance(document.get("model"), dict) else {}
        terms = model.get("inputs") if isinstance(model.get("inputs"), dict) else {}
        material["inputs"] = {name: spec for name, spec in inputs.items() if name in read or name in terms}
    for section, setting in _BIAS_IRRELEVANT_AT:
        entries = material.get(section)
        if isinstance(entries, dict):
            material[section] = {
                name: {k: v for k, v in entry.items() if k != setting} if isinstance(entry, dict) else entry
                for name, entry in entries.items()
            }
    output = material.get("output")
    if isinstance(output, dict):
        material["output"] = {k: v for k, v in output.items() if k not in _BIAS_IRRELEVANT_OUTPUT}
    encoded = json.dumps(_with_text_keys(material), sort_keys=True, default=str)
    return hashlib.sha256(encoded.encode()).hexdigest()[:16]


class Controller:
    """The PID and ladder for one control, stepped once per cycle window.

    Carries ``ladder`` (the stages in ladder order, uncapped) and ``pid`` (the controller
    itself, held across cycles because that is where the integral lives).
    """

    def __init__(self, document, time_fn=None):  # noqa: DOC502
        """Build a controller from a validated control document.

        Args:
            document (dict): the control document, already structurally validated by the
                store and with its rules known to parse
            time_fn (callable or None): the clock simple-pid measures intervals with, and
                which this measures a hold against, injectable so a two-hour hold is a test
                rather than a wait

        Raises:
            ConfigError: where a rule does not parse, or the document names no stages
        """
        output = document.get("output") or {}
        self.ladder = build_ladder(output.get("stages") or [])
        self.devices = document.get("devices") or {}
        # Kept whole for the fingerprint, which is the document less a named few rather than a
        # list of whatever somebody remembered mattered. See `fingerprint`.
        self._document = document
        # The same default as `ControlProcess.cycle_seconds` and `stall_seconds`, because
        # `cycle_seconds` is optional and three readers must not disagree about what an
        # omitted one means. Left as None here, a document that passed --check-config raised
        # ConfigError on its first cycle - and a ConfigError is how a control says "no retry
        # will help", so it died permanently on a document it had just been told was fine.
        self.cycle_seconds = output.get("cycle_seconds", DEFAULT_CYCLE_SECONDS)
        self._default_transition = output.get("min_transition_seconds", 0)
        # Worked out once: which devices are set to a value rather than switched. The planner
        # needs it every cycle and the answer cannot change without a new document.
        self.driven = parameter_devices(self.devices)
        # What the loop knew when it was last held, so a momentary fail-safe does not cost it.
        # Monotonic, and the same clock simple-pid is given where a test supplies one: this
        # measures a gap inside one process, where a wall clock could step and a restart is
        # somebody else's problem - `TransitionLog` covers that, in epoch seconds, on disk.
        self._clock = time_fn or time.monotonic
        self._held: dict | None = None
        #: The terms of the last step that produced a plan, or None before the first. Kept so
        #: the loop can record them without this module knowing anything is recorded.
        self.last_step: StepTerms | None = None
        names = rule_names(document)
        # Only the starting output may read the setpoint - see `CONTROL_RULE_SLOTS`.
        tunings = document.get("pid") or {}
        self._setpoint_rule = _rule(tunings.get("setpoint"), names, "pid.setpoint")
        self._input_rule = _rule(document.get(CONTROLLED_KEY), names, CONTROLLED_KEY)
        self._starting_rule = _optional_rule(tunings.get("starting_output"), names + (SETPOINT_NAME,))
        self._max_level_rule = _optional_rule(output.get("max_level"), names)
        #: Whether the next step must decide what the integral starts from, because nothing
        #: was carried into it: true for a new controller, and after a hold too long to resume.
        self._start_pending = True
        #: How the integral began the current stretch of control: ``resumed`` (a stored
        #: integral that passed its tests), ``plan`` (the level a plan commanded the cycle
        #: before, on a planned control), ``starting_output`` or ``zero``. None before the
        #: first step. Reported by `get_control_state`, because which one happened is
        #: otherwise invisible and is the first question when a loop opens high or low.
        self.started_from: str | None = None
        #: The integral that stretch began from, alongside `started_from`.
        self.starting_integral: float | None = None
        #: Whether the step just taken was the one that decided the start, so the process,
        #: which knows the control's name, can say so once.
        self.started_now = False
        #: Whether the PID has just been handed the output by a plan, so the next PID step
        #: says so: see :meth:`resume`.
        self._handed_over = False
        self.pid = PID(
            Kp=float(tunings.get("kp", 0.0)),
            Ki=float(tunings.get("ki", 0.0)),
            Kd=float(tunings.get("kd", 0.0)),
            # Bounded by what the ladder can actually deliver, which is what makes this
            # anti-windup rather than decoration: simple-pid clamps the integral to
            # output_limits, so an unreachable setpoint cannot accumulate a demand the
            # actuators were never going to satisfy and then overshoot working it off.
            output_limits=(self.ladder[0].level, self.ladder[-1].level),
            # Every call is a cycle boundary and must be honoured. simple-pid's default
            # sample_time silently returns the previous output for a call that arrives too
            # soon, which for a loop that runs every fifteen minutes would mean discarding a
            # reading rather than acting on it.
            sample_time=None,
            time_fn=time_fn,
        )

    @property
    def setpoint_rule(self):
        """Return the parsed ``pid.setpoint`` rule, which a planned cycle records beside its own setpoint.

        Returns:
            Rule: the rule
        """
        return self._setpoint_rule

    @property
    def max_level_rule(self):
        """Return the parsed ``output.max_level`` rule, or None, for a planner applying it ahead.

        Returns:
            Rule or None: the rule
        """
        return self._max_level_rule

    def reading(self, bindings):  # noqa: DOC502
        """Return the controlled reading, ``controls`` evaluated with this cycle's bindings.

        For a caller that needs it before stepping, such as a planner planning from it.

        Args:
            bindings (dict): name -> value for every input and parameter the rules read

        Returns:
            float: the reading

        Raises:
            RuleEvaluationError: where it could not be evaluated, or is not a finite number
        """
        return finite(self._input_rule.evaluate(bindings), CONTROLLED_KEY)

    def step(self, bindings, dt=None, frozen=frozenset(), states=None):
        """Run one cycle and return how the window should be spent.

        Args:
            bindings (dict): name -> value for every input and parameter the rules read
            dt (float or None): seconds since the previous cycle, for tests; None lets
                simple-pid measure it from the clock. Must be a positive finite number.
            frozen (frozenset): devices whose ``min_transition_seconds`` has not elapsed, so
                the window may only use rungs that leave them where they are
            states (dict or None): device name to the state it is currently in, which is what
                "leave them where they are" is measured against

        Returns:
            tuple: Dwell, filling one cycle window

        Raises:
            RuleEvaluationError: where a rule could not produce a usable value this cycle.
                The controller is left untouched, so the next cycle with good data works.
            ConfigError: where the cycle window or the cap is unusable
        """
        # dt first, because it reaches the PID too. A nan poisons it exactly as a nan reading
        # does - measured, and the next healthy cycle still returns nan - while zero or a
        # negative raises simple-pid's own ValueError, a bare built-in crossing this module's
        # boundary. In production dt is measured from the clock, so an unusable one means the
        # clock moved oddly: this cycle, not this control, is what has failed.
        if dt is not None:
            finite(dt, "the interval since the last cycle")
            if dt <= 0:
                raise RuleEvaluationError(f"the interval since the last cycle came out as {dt!r} seconds")
        # Everything else is evaluated and checked before the PID is touched at all, because one
        # non-finite reading poisons it permanently: simple-pid folds the value into the
        # integral, the integral is nan from then on, and every later cycle returns nan
        # however good the data becomes. A control that fails safe for ever after one bad
        # rule evaluation is worse than one that skips a cycle.
        setpoint = finite(self._setpoint_rule.evaluate(bindings), "pid.setpoint")
        process_variable = finite(self._input_rule.evaluate(bindings), CONTROLLED_KEY)
        # The setpoint as a name, for the starting output. Its value rather than its text, so a
        # rule reading it cannot drift from the setpoint actually in force.
        later = {**bindings, SETPOINT_NAME: setpoint}
        starting = None
        if self._start_pending and self._starting_rule is not None:
            starting = finite(self._starting_rule.evaluate(later), "pid.starting_output")
        # Said by the first PID step after a plan handed over, as a start this step decided is.
        self.started_now, self._handed_over = self._handed_over, False
        ladder, curve = self._ladders(bindings, frozen, states)
        self.pid.setpoint = setpoint
        if self._start_pending:
            self._start(starting)
        demand = self.pid(process_variable, dt=dt)
        if demand is None:
            # Held, and stepped anyway. simple-pid answers with its last output while manual,
            # which is None where it has never produced one - and that reaches `plan_window`
            # as a demand it cannot place on a ladder, so the complaint arrived from staging
            # and named the rungs. It is a caller fault rather than a data one: `resume_from`
            # restores into a hold and the cycle releases it before stepping, so anything
            # reaching here has skipped that.
            raise ConfigError(
                "the controller was stepped while it was held, so it has no demand to give - "
                "call resume() before step() after a hold or a resume_from()"
            )
        plan = plan_window(ladder, demand, self.cycle_seconds, self.min_transition_for, self.driven, curve=curve)
        # After the plan, so a step that raised leaves the previous terms rather than terms for
        # a demand nothing acted on.
        self.last_step = StepTerms(
            process_variable,
            setpoint,
            demand,
            *self.pid.components,
            *self.pid.tunings,
            curve=curve,
        )
        # **What the loop decided, once per cycle, at DEBUG.** Nothing in this subsystem said
        # anything during a healthy cycle: a control holding the wrong temperature produced a
        # temperature curve and no record of what it was thinking, so tuning it meant guessing
        # at kp from the outside. The terms are the ones a tuning argument is actually had in -
        # what it read, what it was chasing, what it asked for, and what the ladder could give
        # it - and the rungs are named because a demand that cannot be reached looks identical
        # to one that was met until you can see which rung was chosen.
        if logging.getLogger().isEnabledFor(logging.DEBUG):
            logging.debug(
                "input=%.3f setpoint=%.3f demand=%.1f (p=%.1f i=%.1f d=%.1f) plan=%s%s",
                process_variable,
                setpoint,
                demand,
                *self.pid.components,
                ", ".join(f"level {dwell.stage.level:g} for {dwell.seconds:.0f}s" for dwell in plan),
                f", held={render_values(sorted(frozen))}" if frozen else "",
            )
        return plan

    def _ladders(self, bindings, frozen, states):  # noqa: DOC502
        """Return this cycle's ladder to choose rungs from, and the curve to read values off.

        Moves the PID's output limits to follow any cap, so the integral, whoever sets it,
        stays within what the ladder may deliver this cycle.

        Args:
            bindings (dict): this cycle's bindings
            frozen (frozenset): switched devices that may not change this cycle
            states (dict or None): device name -> the state it is in now

        Returns:
            tuple: (the reachable ladder, the capped curve), Stage each

        Raises:
            RuleEvaluationError: where the cap cannot be evaluated
        """
        ladder = self.ladder
        if self._max_level_rule is not None:
            cap = self._max_level_rule.evaluate(bindings)
            ladder = cap_ladder(self.ladder, cap)
            # The limits follow the cap. Left at the full ladder's range, the integral would
            # keep accumulating towards a level the cap has just forbidden, and every cycle
            # spent capped would be paid back as overshoot the moment it lifted.
            self.pid.output_limits = (ladder[0].level, ladder[-1].level)
        # After the cap and deliberately *not* reflected in the limits above. A cap is a
        # standing instruction and the integral should stop winding towards what it forbids;
        # a frozen device is a wait of a window or two, and narrowing the limits for it would
        # have the PID forget the demand it is part way through building and pay it back as
        # overshoot the moment the device came free.
        # Kept before the freeze narrows it: `plan_window` picks rungs from the reachable
        # ladder and reads a driven device's value off this one, because a frozen device
        # constrains what may be switched rather than what another device should hold.
        return reachable_ladder(ladder, frozen, states or {}), ladder

    def follow(self, bindings, level, setpoint, frozen=frozenset(), states=None):  # noqa: DOC502
        """Run one planned cycle: command the level the plan's first step runs, not the PID's.

        **The plan drives; the PID waits to take over.** It is not stepped, so nothing it would
        integrate against a target it is not chasing accumulates, and it is left held at the
        level commanded: where the next cycle cannot plan, :meth:`resume` hands it that level
        as its integral, so the device output carries on from where the plan had it rather
        than from zero or a rule's estimate. The level goes through the same window as a demand,
        so a cap or a device held by its minimum constrains it exactly as it would the PID.

        Args:
            bindings (dict): name -> value for every input and parameter the rules read
            level (float): the level the plan's first step runs
            setpoint (float): the plan's setpoint, where it wants the reading, recorded as
                the setpoint
            frozen (frozenset): devices whose ``min_transition_seconds`` has not elapsed
            states (dict or None): device name to the state it is currently in

        Returns:
            tuple: Dwell, filling one cycle window

        Raises:
            RuleEvaluationError: where the reading, the cap, the level or the setpoint is not a
                finite number. The controller is left untouched
            ConfigError: where the cycle window or the cap is unusable
        """
        level = finite(level, "the planned level")
        setpoint = finite(setpoint, "the plan's setpoint")
        process_variable = finite(self._input_rule.evaluate(bindings), CONTROLLED_KEY)
        ladder, curve = self._ladders(bindings, frozen, states)
        plan = plan_window(ladder, level, self.cycle_seconds, self.min_transition_for, self.driven, curve=curve)
        low, high = self.pid.output_limits
        handover = min(high, level) if high is not None else level
        handover = max(low, handover) if low is not None else handover
        self.pid.set_auto_mode(False)
        self.pid._integral = handover  # pyright: ignore[reportAttributeAccessIssue] - simple-pid has no public setter for its state, and its stub leaves the private attribute out
        # **The derivative's memory moves with the reading, not with the last PID step.**
        # `resume` carries `_last_input` across a brief hold, and a planned cycle is one, so the
        # first PID step after hours of planning would otherwise differentiate against the reading
        # from before them. The last error is cleared rather than set: it is taken against the
        # PID's setpoint, which a planned cycle does not evaluate, and a cleared one only means
        # the first step back has no derivative on error, where a stale one would have a kick.
        self.pid._last_input = process_variable  # pyright: ignore[reportAttributeAccessIssue] - simple-pid has no public setter for its state, and its stub leaves the private attribute out
        self.pid._last_error = None  # pyright: ignore[reportAttributeAccessIssue] - simple-pid has no public setter for its state, and its stub leaves the private attribute out
        # Fresh every planned cycle, so the hand-over is judged by how long ago the plan last
        # commanded, as any hold is, and a plan that stopped hours ago hands over nothing.
        self._held = {"integral": handover, "at": self._clock(), "plan": True}
        self._start_pending = False
        self.started_now = self._handed_over = False
        self.started_from, self.starting_integral = "plan", handover
        self.last_step = StepTerms(process_variable, setpoint, level, None, None, None, None, None, None, curve=curve)
        if logging.getLogger().isEnabledFor(logging.DEBUG):
            logging.debug(
                "input=%.3f setpoint=%.3f planned level=%g plan=%s%s",
                process_variable,
                setpoint,
                level,
                ", ".join(f"level {dwell.stage.level:g} for {dwell.seconds:.0f}s" for dwell in plan),
                f", held={render_values(sorted(frozen))}" if frozen else "",
            )
        return plan

    def _start(self, starting) -> None:
        """Set the integral a stretch of control begins from, where nothing was carried in.

        **Set directly rather than through simple-pid's own `starting_output`**, which is read
        only when the controller is built - and the case this exists for is the opposite one: a
        controller that has been running all day and is resuming after its window was closed,
        where `set_auto_mode(True)` has just reset the integral to zero.

        Clamped to the limits in force, after any cap, as a resumed integral is: a starting
        point above what the ladder may deliver this cycle would be paid back as overshoot.

        Args:
            starting (float or None): the evaluated `pid.starting_output`, or None where the
                document has none
        """
        if starting is None:
            self.started_from, self.starting_integral = "zero", float(getattr(self.pid, "_integral", 0.0) or 0.0)
        else:
            low, high = self.pid.output_limits
            if low is not None:
                starting = max(low, starting)
            if high is not None:
                starting = min(high, starting)
            self.pid._integral = starting  # pyright: ignore[reportAttributeAccessIssue] - simple-pid has no public setter for its state, and its stub leaves the private attribute out
            self.started_from, self.starting_integral = "starting_output", starting
        self._start_pending = False
        self.started_now = True

    def min_transition_for(self, device):
        """Return a device's minimum transition time in seconds.

        The control's own ``output.min_transition_seconds`` unless that device overrides it,
        because the constraint belongs to the hardware: one heater on a contactor may need
        minutes where a smart plug beside it does not care.

        Args:
            device (str): the device name

        Returns:
            float: seconds
        """
        declared = (self.devices.get(device) or {}).get("min_transition_seconds")
        return float(self._default_transition if declared is None else declared)

    @property
    def fingerprint(self):
        """Return what this controller's memory is only meaningful against.

        **Everything the document says, less a named few.** This used to list what mattered,
        and that list was wrong eight times: the ladder's scale, then the cap, then the input
        and setpoint rules, then what those inputs read, then the adjustable parameters, then
        which actuator each device is. Each was found by somebody noticing one more thing an
        integral is measured against, which is not a process that ends.

        Inverted, the failure mode inverts with it. Forgetting to exclude something costs a
        control its settling time after a harmless edit, which is visible and recoverable.
        Forgetting to include something commands hardware from a memory that is no longer
        about it, which is neither. `_LOOP_IRRELEVANT` is the whole of what is left out, and
        each entry says why.

        The gains, the ladder, the window, what each device is driven by, and the cap. An
        integral is in the output's units and is bounded by the ladder's range, so the same
        number means one thing under one tuning and something else under another - and the
        commonest restart a control sees is the one the supervisor performs because its
        document was edited.

        **The adjustable parameters belong here too**, and are the easiest to overlook: a
        setpoint rule reading `target` is unchanged text when `target` moves from 1000 to 800,
        while the integral it earned is the accumulated error against the old number - and
        editing a target is the commonest change anybody makes to a control.

        **The device bindings and the cap belong here for the same reason the ladder does**,
        and were missing. Two lamps take the same `brightness_pct` ladder and are different
        plants, so what a device *points at* matters as much as what it is driven by - the
        same argument as for the inputs, which is where it was first applied and then not
        carried across. A device moved from `brightness_pct` to `color_temp_k` keeps its rung
        numbers while every one of them comes to mean something else, and a changed
        `max_level` changes the range the integral is clamped into - both left this digest
        identical, so a loop earned against one scale was handed back for another.

        Deliberately not the whole document: a changed `acting.when`, safe state or input
        max_age does not make the accumulated error wrong, and discarding it for those would
        throw away the settling time this exists to save.

        Returns:
            str: a short digest, stable across processes and Python versions
        """
        material = json.dumps(_with_text_keys(_loop_material(self._document)), sort_keys=True, default=str)
        # sha256 rather than hash(): the built-in is salted per process, so a fingerprint
        # written by one control would never match the one that read it back.
        return hashlib.sha256(material.encode()).hexdigest()[:16]

    def capture(self):
        """Return the loop's own memory, as plain values a file can hold.

        The integral is the whole point: it is what takes a slow plant an hour to rebuild and
        the only part a restart genuinely loses. The last input and error come with it so a
        derivative term is continuous too, though every shipped example runs kd at zero.

        Returns:
            dict: the state, or empty where the PID has nothing worth keeping
        """
        integral = getattr(self.pid, "_integral", None)
        if not isinstance(integral, (int, float)) or not math.isfinite(integral):
            return {}
        state: dict[str, float | str | None] = {"integral": float(integral)}
        for name in ("_last_input", "_last_error"):
            value = getattr(self.pid, name, None)
            if isinstance(value, (int, float)) and math.isfinite(value):
                state[name.lstrip("_")] = float(value)
        # Not read back by `resume_from`: a restart that keeps this integral has resumed, and
        # one that does not decides afresh. Written so `get_control_state` can report it.
        if self.started_from is not None:
            state["started_from"] = self.started_from
            state["starting_integral"] = self.starting_integral
        return state

    def resume_from(self, state, age=0.0) -> None:
        """Put back a memory this loop saved before it was restarted.

        The integral is clamped to the output limits on the way in, because the ladder it was
        earned against is the ladder it is being restored into - the fingerprint says so - but
        a file is a file and a number that escaped the range would command past the top rung.

        ``_last_time`` is deliberately not restored. It belongs to this process's clock, and a
        timestamp from a previous one would make the first interval either enormous or
        negative depending on which way the clock had moved.

        **Restored into a hold, not into a running loop**, and dated from when the state was
        written rather than from now. Two things follow from that, both of them faults this
        had:

        A restart that lands while the control is not acting - outside its window, or with
        `acting.when` false - is never held by anything, and simple-pid only resets on a real
        manual-to-automatic change, so `resume` at the next opening did nothing and this
        integral was used hours later with no age check at all.

        And the age it is then judged against has already been running. `loop_state` will hand
        back state up to `RESUMABLE_CYCLES` cycles old, which is longer than
        `RESUMABLE_HOLD_SECONDS` once the cycle passes six minutes - so a restart could carry
        an integral that a process running the whole time would have dropped. Backdating the
        hold by the age closes that: a restart buys no more leniency than staying up would.

        The age is passed in rather than read from the state, because the two clocks are not
        the same one and must not be compared. The log is written with epoch time, so that it
        survives a restart at all; a hold is measured with a monotonic clock, so that it is
        not confused by one. Only the elapsed seconds carry across.

        Args:
            state (dict): what :meth:`capture` produced
            age (float): how long ago it was written, in seconds
        """
        integral = state.get("integral")
        if not isinstance(integral, (int, float)) or not math.isfinite(integral):
            return
        low, high = self.pid.output_limits
        if low is not None:
            integral = max(low, integral)
        if high is not None:
            integral = min(high, integral)
        self.pid._integral = float(integral)  # pyright: ignore[reportAttributeAccessIssue] - simple-pid has no public setter for its state, and its stub leaves the private attribute out
        for name in ("last_input", "last_error"):
            value = state.get(name)
            if isinstance(value, (int, float)) and math.isfinite(value):
                setattr(self.pid, f"_{name}", float(value))
        if not isinstance(age, (int, float)) or not math.isfinite(age) or age < 0:
            # An unusable age means an unusable lease, and the safe reading of that is that it
            # has all been spent: a clock that went backwards must not buy extra time.
            age = RESUMABLE_HOLD_SECONDS + 1
        self._held = {"integral": float(integral), "at": self._clock() - age, "restored": True}
        self.pid.set_auto_mode(False)

    def hold(self) -> None:
        """Stop the integral accumulating while the control is not actuating.

        A control outside its active period, or gated off by ``acting.when``, is not
        controlling anything - so an error term measured against a setpoint nobody is
        chasing is not information, and integrating it means resuming with a demand built
        from a period when the actuators were deliberately idle.

        **No ``last_output`` here, deliberately.** This used to take one and pass it to
        ``set_auto_mode(False, last_output=...)``, copying :meth:`resume`'s wording - but
        simple-pid reads that argument only in the branch that *enables* the controller
        (verified against 2.0.1's ``set_auto_mode``), so disabling with one silently
        discarded it. A caller that passed a demand expecting the next ``resume`` to pick up
        from it would have got an unannounced actuation level instead, with nothing logged.
        The value belongs to :meth:`resume`, which is where the library reads it.

        **What the loop knew is remembered as it goes.** `resume` decides whether to give it
        back, and cannot do so if nothing kept it: `set_auto_mode(False)` leaves the integral
        in place but `set_auto_mode(True)` resets it, so by the time anybody wants it, it has
        gone.
        """
        # **Only the first hold of a run records anything.** `_fail_safe` calls this on every
        # failing cycle, so recording each time made the age in `_held_integral` measure the
        # gap since the *last* failure rather than how long the loop has been held - always
        # about one cycle, however long the outage. A six-hour outage would have handed back
        # a six-hour-old integral, which is exactly what `RESUMABLE_HOLD_SECONDS` exists to
        # refuse. `resume` clears this, so the next hold after one starts the clock again.
        if self._held is None:
            self._held = {"integral": getattr(self.pid, "_integral", 0.0), "at": self._clock()}
        # Outside the guard, and idempotent while already manual: the mode is the thing that
        # must be true after every call, whether or not this one was the first.
        self.pid.set_auto_mode(False)

    def resume(self, last_output=None) -> None:
        """Start controlling again, keeping what was learned if the pause was brief.

        simple-pid's ``set_auto_mode(True)`` resets the controller, so resuming used to start
        the integral at zero however short the gap. That is right for an active period, where
        eighteen hours have passed and what the room was doing last night says nothing about
        this evening. It is wrong for the case that actually happens: one cycle that could not
        read its input calls ``hold`` through the fail-safe, and the next healthy cycle
        undid everything the loop had learned. A control holding a lamp at full output dropped
        to 64% on a single flaky read, with the error unchanged.

        So the gap decides, the same way it decides whether a restart may resume - see
        `RESUMABLE_HOLD_SECONDS`. Brief means carry on; long means the world has moved and the
        loop should look at it rather than at what it remembered.

        Idempotent while already automatic: ``set_auto_mode`` only resets when the mode
        actually changes, which is what lets the cycle call this unconditionally.

        Args:
            last_output (float or None): the demand to resume from, overriding what was held.
                None means use what was held, or zero where the hold was too long ago - and
                then the next step starts from `pid.starting_output` where the document has one
        """
        # Only a real manual-to-automatic change starts a stretch: this is called every cycle,
        # and simple-pid ignores the call while already automatic.
        starting = not self.pid.auto_mode
        explicit = last_output is not None
        if last_output is None:
            last_output = self._held_integral()
        # **The derivative's memory has to be carried by hand across this call.** simple-pid
        # resets on the manual-to-automatic change, and its `reset` clears `_last_input` - so
        # the value `capture` saves and `resume_from` puts back was wiped again a moment later
        # and the D term always restarted from nothing, against a docstring promising it was
        # continuous. Inert while every shipped example runs kd at zero, and wrong the day one
        # does not.
        #
        # Carried only where the hold was brief enough to keep an integral, asked of the hold
        # itself rather than of `last_output`. Those are the same question until a caller passes
        # a demand explicitly, and then they are not: `resume(last_output=3.0)` after a six-hour
        # hold says what to start the I-term from and says nothing about whether a reading from
        # before the gap is still worth differentiating against. It is not, and answering the
        # first cycle back with a step the plant never made is exactly what this guards against.
        # No production caller passes one, so only the public API could reach it.
        #
        # Both of the values `capture` saves, not only the one in use. `reset` clears the last
        # error too, and while `differential_on_measurement` keeps its default the derivative is
        # taken from the input alone and the error is never read - but `capture` writes it down
        # and `resume_from` puts it back, so restoring one and dropping the other would leave
        # that pair doing work this method silently undid.
        brief = self._held_integral() is not None
        carried = {name: getattr(self.pid, name, None) for name in ("_last_input", "_last_error")} if brief else {}
        restored = brief and bool((self._held or {}).get("restored"))
        self.pid.set_auto_mode(True, last_output=last_output)
        for name, value in carried.items():
            if value is not None:
                setattr(self.pid, name, value)
        handed = brief and bool((self._held or {}).get("plan")) and not restored
        if starting:
            if handed:
                # A plan commanded this level a moment ago, and a cycle that cannot plan carries on
                # from it. Said by the next PID step, since a planned cycle sets this every time.
                self._start_pending = False
                self.started_from, self.starting_integral = "plan", float(last_output)  # pyright: ignore[reportArgumentType] - set: handed and restored both need a brief hold, which held an integral
                self._handed_over = True
            elif restored or explicit:
                # A stored integral put back by `resume_from`, or a caller's own value: the
                # start is decided, and `pid.starting_output` must not overwrite it.
                self._start_pending = False
                if restored:
                    self.started_from, self.starting_integral = "resumed", float(last_output)  # pyright: ignore[reportArgumentType] - set: handed and restored both need a brief hold, which held an integral
            elif last_output is None:
                # Nothing carried in, which is the case `pid.starting_output` is for.
                self._start_pending = True
            # Otherwise a brief hold within this run, which continues the stretch it
            # interrupted: whatever began that stretch still stands, and a start still
            # pending - a first cycle that failed - is still pending.
        self._held = None

    def _held_integral(self):
        """Return the integral worth carrying across a brief hold, or None.

        Returns:
            float or None: what to resume the I-term from, or None where nothing is carried,
                which the next step starts from `pid.starting_output` or zero
        """
        held = self._held
        if not held:
            return None
        elapsed = self._clock() - held["at"]
        if not 0 <= elapsed <= RESUMABLE_HOLD_SECONDS:
            return None
        integral = held["integral"]
        return float(integral) if isinstance(integral, (int, float)) and math.isfinite(integral) else None


def finite(value, where):
    """Return a rule's value, refusing one the PID cannot survive.

    The rule language produces non-finite numbers from finite inputs - ``1e400`` is inf and
    ``1e400 - 1e400`` is nan - so this is reachable without anything upstream being wrong.

    Checked before the PID sees it because the damage is permanent rather than momentary:
    simple-pid folds the value into the integral, and a nan integral returns nan for every
    later cycle however good the data becomes. Measured - one nan reading, then three clean
    ones, all nan.

    Args:
        value (object): whatever the rule evaluated to
        where (str): the rule slot, for the message

    Returns:
        float: the value

    Raises:
        RuleEvaluationError: where the value is not a finite number
    """
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise RuleEvaluationError(f"{where} evaluated to {value!r}, which the loop cannot use this cycle")
    return float(value)


def _rule(text, names, where):
    """Parse one of a control's required rule slots.

    Args:
        text (str or None): the expression
        names (tuple): the input and parameter names a rule may reference
        where (str): the slot, for the message

    Returns:
        Rule: the parsed rule

    Raises:
        ConfigError: where the slot is missing, or the expression does not parse
    """
    if text is None:
        raise ConfigError(f"a control document needs {where}")
    return parse_rule(str(text), allowed_names=names)


def _optional_rule(text, names):  # noqa: DOC502
    """Parse one of a control's optional rule slots.

    Args:
        text (str or None): the expression
        names (tuple): the input and parameter names a rule may reference

    Returns:
        Rule or None: the parsed rule, None for an absent slot

    Raises:
        ConfigError: where the expression does not parse
    """
    return None if text is None else parse_rule(str(text), allowed_names=names)


def simulate(controller, plant, cycles, bindings_for, dt):
    """Run a controller against a plant for a number of cycles, returning the trace.

    A plant is anything that accepts the level a window averaged and returns the process
    variable that resulted. That is enough to exercise the loop's actual behaviour -
    convergence, overshoot, what a cap does to it - without a room, a heater or two hours.

    Args:
        controller (Controller): the loop under test
        plant (callable): level applied -> the resulting process variable
        cycles (int): how many windows to run
        bindings_for (callable): process variable -> the bindings for that cycle
        dt (float): seconds per cycle, handed to the PID rather than measured

    Returns:
        list: one ``(process_variable, level)`` pair per cycle
    """
    trace = []
    process_variable = plant(None)
    for _ in range(cycles):
        plan = controller.step(bindings_for(process_variable), dt=dt)
        # What the window actually delivers is its time-weighted average level, which is the
        # point of time-proportioning: the plant sees 1237, not an hour of 750 followed by
        # an hour of 1500.
        total = sum(dwell.seconds for dwell in plan)
        level = sum(dwell.stage.level * dwell.seconds for dwell in plan) / total if total else 0.0
        trace.append((process_variable, level))
        process_variable = plant(level)
    return trace


def first_order_plant(start, gain, loss, ambient):
    """Return a plant whose value rises with applied level and falls towards ambient.

    Deliberately crude: a room is not first-order and this is not trying to be one. It is
    enough to show the loop converging, and to make overshoot and oscillation visible if a
    change introduces them.

    Args:
        start (float): the initial process variable
        gain (float): units of process variable per unit of level per cycle
        loss (float): the fraction of the gap to ambient lost each cycle
        ambient (float): what it decays towards

    Returns:
        callable: level applied -> the resulting process variable, None to read it
    """
    state = {"value": float(start)}

    def plant(level):
        if level is None:
            return state["value"]
        if not math.isfinite(level):
            raise ValueError(f"a plant cannot be driven with {level!r}")
        state["value"] += level * gain - (state["value"] - ambient) * loss
        return state["value"]

    return plant
