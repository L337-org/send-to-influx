"""One control, as a process: gather, decide, command, wait.

The loop a control runs, assembled from the pieces the earlier slices built. It reads its
declared inputs, asks the gate whether it should be acting at all, decides a level - the
first step of its plan where it has one and a plan can be made, otherwise its PID's demand -
splits the cycle window between two rungs of the stage ladder, and commands the devices.

**The order is the argument.** Nothing touches the PID until every value it would be fed
has been read and found finite, because one non-finite reading poisons the integral
permanently. Nothing reads a sensor until the gate has said the control is running at all,
because a control switched off or outside its window should not pay for a read to be told
so. And nothing is commanded that the ladder does not declare.

**A failed cycle is not a failed control.** A reading that could not be obtained, one too
old to act on, or a rule that could not be evaluated fails *this* cycle: the control applies
its safe state, says why, and tries again next time. Only a configuration fault stops the
process, because no retry fixes one.
"""

__author__ = "Gavin Lucas"
__copyright__ = "Copyright (C) 2026 Gavin Lucas"
__license__ = "MIT"

import datetime
import logging
import math
import os
import re
import time

import requests

from johomu.control_record import ACTIVE, FAIL_SAFE, ControlRecord, record_destination
from johomu.controller import Controller, bias_fingerprint, document_digest, finite
from johomu.controls import (
    DEFAULT_CYCLE_SECONDS,
    control_path,
    device_identity,
    held_by_minimum,
    holdable_value,
    is_clock_input,
    load_control_moves,
    rule_constants,
    section,
    validate_control,
)
from johomu.exceptions import (
    ConfigError,
    InternalError,
    NeverWrittenError,
    SourceConnectionError,
    ToolParamError,
)
from johomu.gating import DeviceGuard, Gate, commands_for, static_full_scale
from johomu.general import (
    RepeatingProblem,
    enabled_sources,
    load_settings,
    render_external,
    render_values,
    source_class,
    without_moving_detail,
)
from johomu.inputs import input_max_age, read_input, source_handler
from johomu.lookahead import PLAN_KEY, Lookahead, input_forecasts, is_look_ahead, stored_forecasts
from johomu.lookup import PUBLISHED_LEAD, value_at
from johomu.planner import PlanningError, PlanningTimeout, drift_of
from johomu.plant_model import BiasEstimate, StateEstimate, bias_bound, bias_hours
from johomu.rules import RuleEvaluationError
from johomu.schedule import clock_reading, control_zone
from johomu.staging import build_ladder, delivered_level, device_windows, pinned_plan
from johomu.transitions import TransitionLog
from johomu import logs, writer

#: How many cycles old a stored loop memory may be and still describe the present. Five,
#: because a restart to pick up an edit or a new build takes seconds and this covers it
#: generously, while a machine that has been down long enough for the room to change looks at
#: the room instead. Erring short costs only the settling time a restart already costs today.
RESUMABLE_CYCLES = 5

#: The exit status of a control process whose devices could not be put in their starting
#: state, so that it never started: a connection problem a later attempt may not have, which
#: its supervisor names and retries after a delay.  Its own number because 2 already means a
#: usage error, from argparse and from --control with --print.
STARTING_STATE_EXIT = 3

#: The share of a cycle reading the forecasts and making a plan may take. Both happen before the
#: window's first command and delay it; a quarter of a cycle keeps the delay well inside the
#: window, give or take one forecast read's request timeout, since a read under way cannot be
#: stopped. ``tests/test_planner.py::TestTiming`` prints what planning a day ahead takes.
PLANNING_SHARE = 0.25

#: How much of its allowance a plan may take before the log says it is close to running out:
#: early enough that a growing horizon or a slowing machine is seen before a plan is lost.
PLANNING_WARNING_SHARE = 0.75

#: How far from when it was predicted for a reading may be and still be compared with the
#: prediction, as a share of a cycle. A cycle late by more than this is not the one predicted.
PREDICTION_TOLERANCE = 0.5

#: The parts of the planner's own reasons that move from one cycle to the next: a step's
#: position in the plan, how many steps were scored, and how far the stored forecasts reach.
#: Named one by one, as ``general.without_moving_detail`` names addresses, durations and
#: timestamps (which covers a step's time), because every other number - a status code, a
#: digit in an input's name - may be the reason itself.
_PLAN_MOVING = re.compile(r"\d+ of \d+ steps|reach \d+ minutes|step \d+")


def gather(document, settings, session, settings_file=None, now=None, fallbacks=None, forecast=None):  # noqa: DOC503
    """Return name -> value for everything a control's rules may read.

    Parameters first, then inputs, so a parameter can never quietly shadow a reading: the
    store refuses a name declared as both, and this ordering means a future relaxation of
    that fails loudly here rather than silently preferring the constant.

    **An input with a ``fallback`` never fails the cycle for want of a reading.** Too old, no
    point, a source that cannot be reached, a difference short of two points, a value that is
    not finite: each would otherwise send the devices to their safe state, so every input a
    control adds would be another way to stop it. The author's value is used instead, chosen
    to err safe for their devices. A configuration fault is never covered, and nor is a field
    its measurement has never held (``NeverWrittenError``), which is most likely misspelt: a
    fallback would hide that for ever. The store refuses a fallback on anything ``controls``
    reads.

    Args:
        document (dict): the control document
        settings (dict): the whole parsed settings document
        session (requests.Session): the session to read through; the caller owns it
        settings_file (str or None): the settings path the process was started with
        now (float or None): the clock, for tests
        fallbacks (dict or None): filled with input name -> the failure its fallback stood in
            for, so the caller can report it; left alone where None
        forecast (dict or None): filled with input name -> the :class:`~johomu.lookup.Value`
            a stored forecast gave for now where its reading was too old, so the caller can
            report it; left alone where None

    Returns:
        dict: name -> value, every reading finite. The controller checks the finished rule
        too, but that is not enough on its own and was relied on as though it were: a nan
        reaching `max(target, dew + 5)` comes out of it as a plausible number, because every
        comparison against nan is False, so the check at the far end sees nothing wrong.
        Refused here as well, where the input has a name to report it by

    Raises:
        RuleEvaluationError: where a reading with no fallback is too old to act on, or is not
            finite. This cycle has failed, not this control: the collector may be a minute
            behind, and the next cycle with fresh data works.
        SourceConnectionError: where a reading with no fallback could not be obtained at all
        ConfigError: where an input declaration or a source section is unusable
    """
    bindings = rule_constants(document)
    # One moment for the whole cycle, so two clock inputs cannot straddle a minute boundary.
    moment = time.time() if now is None else now
    for name, spec in (document.get("inputs") or {}).items():
        if is_clock_input(spec):
            # Read here rather than through read_input: nothing is stored or fetched, and it
            # cannot be stale, so none of what follows applies to it.
            bindings[name] = clock_reading(spec.get("field"), moment, control_zone(document))
            continue
        try:
            bindings[name] = _usable_reading(name, spec, settings, session, settings_file, moment, forecast)
        except NeverWrittenError:
            # A field never written is most likely misspelt; a fallback would hide that.
            raise
        except (RuleEvaluationError, SourceConnectionError) as exc:
            if "fallback" not in spec:
                raise
            bindings[name] = float(spec["fallback"])
            if fallbacks is not None:
                fallbacks[name] = exc
    return bindings


def _usable_reading(name, spec, settings, session, settings_file, now, forecast=None):  # noqa: DOC503
    """Return one input's value, or raise saying why it cannot be acted on.

    **The value :func:`johomu.lookup.value_at` gives for now**, as a plan's step gives it for
    the step: the reading where it is young enough, otherwise the freshest stored forecast
    covering now. A field that names a lead (``temperature_2m_forecast_4h``) is a look-ahead,
    so it is the freshest forecast covering that long from now.

    Args:
        name (str): the input's name in the document, for messages
        spec (dict): its declaration
        settings (dict): the whole parsed settings document
        session (requests.Session): the session to read through
        settings_file (str or None): the settings path the process was started with
        now (float): the cycle's moment
        forecast (dict or None): filled with name -> the Value a forecast gave in place of a
            reading too old to use

    Returns:
        float: the value, finite and young enough

    Raises:
        RuleEvaluationError: where the reading is too old or not finite
        SourceConnectionError: where no reading could be obtained
        ConfigError: where the declaration or its source section is unusable
    """
    reading = read_input(session, settings, spec, settings_file=settings_file, now=now)
    limit = input_max_age(spec, settings)
    found = None
    if spec.get("difference") is not True and (reading.age > limit or is_look_ahead(spec, settings)):
        found = _forecast_for_now(name, spec, settings, session, settings_file, now, reading, limit)
    # A value is None only where nothing covered the moment, so this is the found test too.
    if found is not None and found.value is not None:
        # A forecast covering the moment, which its slot makes current however long ago it
        # was made: the freshest data there is for it, so the reading's age no longer applies.
        if reading.age > limit and forecast is not None:
            forecast[name] = found
        value = found.value
    elif reading.age > limit:
        # Raised rather than returned, and as a cycle failure rather than a config
        # fault: acting on a value that stopped being true an hour ago is the failure
        # this bound exists to prevent, and the source may well be back next cycle.
        raise RuleEvaluationError(
            f"input {name!r} is {reading.age:.0f}s old, past the {limit:.0f}s it may be "
            f"acted on: reading {spec.get('field')!r} from {spec.get('source')!r}, and no stored forecast covers now"
        )
    else:
        value = reading.value
    if not math.isfinite(value):
        # Same shape as the staleness check above, and the same answer: this cycle has
        # failed, not this control. A nan or an infinity in the stored series is a bad
        # point rather than a bad document, and the next one written may be fine.
        #
        # Here rather than only at the controller because a nan does not survive as a nan:
        # `max` and `clamp` compare, every comparison against nan is False, and the
        # worked example's own `max(target, dew + 5)` hands back the target as though
        # nothing had happened. By the time the controller looks, there is nothing to see.
        raise RuleEvaluationError(
            f"input {name!r} read {value!r} from {spec.get('field')!r} of "
            f"{spec.get('source')!r}, which is not a value a control can act on"
        )
    return value


def _forecast_for_now(name, spec, settings, session, settings_file, now, reading, limit):
    """Return what the lookup gives an input for now, or None where its field is not forecast.

    Args:
        name (str): the input's name, for messages
        spec (dict): its declaration
        settings (dict): the whole parsed settings document
        session (requests.Session): the session to read through
        settings_file (str or None): the settings path the process was started with
        now (float): the cycle's moment
        reading (InputReading): what :func:`read_input` returned
        limit (float): the input's max_age

    Returns:
        Value or None: from :func:`johomu.lookup.value_at`
    """
    with source_handler(
        spec["source"], enabled_sources(settings), settings_file=settings_file, instance=spec.get("instance")
    ) as handler:
        try:
            read = input_forecasts(session, settings, handler, name, spec, now)
        except PlanningError as exc:
            # A series too long to read is no forecast for now; the reading is judged as it is.
            logging.warning("Control input %r: its stored forecasts could not be read: %s", name, render_external(exc))
            return None
    if read is None:
        return None
    offset, series = read
    own = None if offset else (reading.timestamp, reading.value)
    return value_at(now + offset * 3600.0, now, reading=own, max_age=limit, forecasts=series)


def command_devices(name, document, commands, settings_file=None, transitions=None, forced=False, *, enabled) -> None:  # noqa: DOC503
    """Put a control's devices into the states given, and note which of them moved.

    Grouped by source and instance so one handler serves every device on the same bridge,
    and closed on the way out: a handler opens a session whether or not anything uses it,
    and a control commanding two heaters every cycle would otherwise leak two sockets a
    cycle.

    **The transition log is written here and nowhere else.** Both the control process and
    the supervisor command devices, and ``min_transition_seconds`` is only kept if every one
    of those is recorded - so the record is taken at the single point they share rather than
    at each of them, where a path added later would simply not have it. That is also why the
    control's name is the first argument and not optional: there is no such thing as
    commanding a control's devices without knowing whose they are.

    Recorded after the command, so a device the far end refused is not written down as having
    moved. A partial failure across two bridges therefore records the bridge that answered
    and not the one that did not, which is the truth about what happened.

    Args:
        name (str): the control whose devices these are
        document (dict): the control document
        commands (dict): the control's own device names, to the state each should take
        settings_file (str or None): the settings path the process was started with
        transitions (TransitionLog or None): the log to write to; one is opened for this
            control when None, which is what a caller with no loop of its own wants
        forced (bool): True where this is a safe state rather than a decision the ladder
            made. A safe state overrides ``min_transition_seconds`` going in, and must not
            then hold the control off going out: a heater forced off by a transient fault
            would otherwise sit there for a whole minimum after the fault had cleared
        enabled (frozenset): the sources enabled when the caller started, from
            ``general.enabled_sources``. Required and keyword-only, because every caller has
            to decide it: the supervisor's is the service's, a control process's its own

    Raises:
        ConfigError: where a device names a source that cannot actuate anything, or one
            that is disabled
        SourceConnectionError: where the far end refused or could not be reached
    """
    declared = document.get("devices") or {}
    commanded: dict = {}
    targets: dict = {}
    # Opened before a single device moves, for two reasons. It is what lets the record below
    # run in a `finally` without the risk of raising there and masking the failure that got
    # us there. And an unusable name or state directory is then found before the heaters are
    # touched rather than after, which is the right order for a fault that stops us writing
    # down what we did.
    log = TransitionLog(name, settings_file) if transitions is None else transitions
    # `device_key` rather than `name`, which is the control's: this loop used to call its
    # variable `name` and shadowed the parameter added above it, so the transition log was
    # written under the last device's key instead of the control's. Caught by a test rather
    # than by review, and only because the test asked for the log by the control's name.
    for device_key, state in commands.items():
        spec = declared.get(device_key)
        if not isinstance(spec, dict):
            raise ConfigError(f"control device {device_key!r} is not declared in this control's devices section")
        missing = [field for field in ("source", "device") if not spec.get(field)]
        if missing:
            # ConfigError rather than the KeyError a bare lookup gives: the supervisor calls
            # this to make a dead control's devices safe and handles the project's own
            # types, so a KeyError from one corrupt document would escape that handler and
            # stop every other control being supervised.
            raise ConfigError(f"control device {device_key!r} declares no {render_values(missing)}")
        # The control's own key travels with the bridge-side name, because it is the one an
        # operator can act on: a fault with this declaration is fixed by editing the entry
        # they wrote, not the device name the far end knows it by.
        # The parameter travels with the target: the commanding runs in its own function so a
        # partial failure can still be recorded, and that function has no view of the document.
        state = _within_scale(name, device_key, spec.get("parameter"), state)
        targets.setdefault((spec["source"], spec.get("instance")), []).append(
            (device_key, spec["device"], state, spec.get("parameter"))
        )
    try:
        _command_each(targets, commanded, settings_file, enabled)
    finally:
        # **In a finally, because a partial failure is the dangerous case.** Two heaters on
        # two bridges, the first commanded and the second unreachable: the exception used to
        # carry past the record, so the first had moved and nothing knew when. The next cycle
        # or the next restart would then switch it again inside its minimum - the one thing
        # this log exists to prevent, arriving exactly when the far end is already misbehaving.
        if commanded:
            # The parameter each device was driven by travels with the state, because the
            # state only means anything alongside it: 2700 is a colour temperature and 40 is a
            # percentage, and a log that records the number without the scale invites the next
            # reader to use one as the other.
            log.record(
                commanded,
                forced=forced,
                # One identity rather than a field per thing that makes the value meaningful.
                # That list grew twice under review - the scale, then the actuator - and
                # `device_identity` is now whatever the declaration says, so it cannot grow
                # again without being covered.
                identities={key: device_identity(declared.get(key)) for key in commanded},
            )


#: Keyed per control and device, because two devices out of range are two problems.
_SCALE_PROBLEMS = RepeatingProblem()


def _within_scale(control, device, parameter, state):
    """Return a value the device can take, clamping it to a bound a name settles.

    **Coping rather than refusing, because there is nobody to tell.** Validation catches a
    percentage past 100 while the caller is still listening; this is the path where one
    arrives anyway - out of a transition log written under a different document, or through
    a route added later - and at that moment the alternatives are a light at its brightest or
    a control that stops for good. `mcp_set_device_state` rightly refuses the same value when
    a *model* asks for it, because there the caller can pick another.

    Said at WARNING, which is what the level is for: the device did something, and it was not
    quite what the document asked. The colour-temperature path has always clamped to the
    bulb's own range; it says so now too.

    Args:
        control (str): the control's name, for the message
        device (str): the control's key for the device, because that is what gets edited
        parameter (str or None): what the device is driven by, or None if switched
        state (object): the value about to be commanded

    Returns:
        object: the value to command, clamped where it was out of range
    """
    full = static_full_scale(parameter)
    if full is None or isinstance(state, bool) or not isinstance(state, (int, float)):
        return state
    clamped = max(0, min(state, full))
    if clamped != state:
        # Through the reporter for the same reason as the bridge's own clamp: a control
        # commands its driven devices every cycle, so a document asking for a value out of
        # range would say so once per cycle for ever. Copilot caught the bridge's copy of this
        # and not ours, which is the same fault in the same shape one file away.
        _SCALE_PROBLEMS.report(
            # The control as well as the device, because a device key is only unique within
            # the document that declares it.
            (control, device),
            logging.WARNING,
            "Control %r asked for %r on device %r, which %r tops out at %g, so it was set to %g instead",
            control,
            state,
            device,
            parameter,
            full,
            clamped,
        )
    return clamped


def _command_each(targets, commanded, settings_file, enabled) -> None:  # noqa: DOC503
    """Command every device, noting in `commanded` each one that the far end accepted.

    Split out so the caller can record what succeeded whether this returns or raises. The
    mapping is filled in place rather than returned for the same reason: a return value is
    lost when an exception is on its way out, and what was already commanded is exactly what
    must not be.

    Args:
        targets (dict): (source, instance) -> [(control's key, far-end name, state)]
        commanded (dict): filled in with the control's key -> state, for each device the far
            end accepted
        settings_file (str or None): the settings path the process was started with
        enabled (frozenset): the sources enabled when the caller started

    Raises:
        ConfigError: where a device names a source that cannot actuate anything or is
            disabled, or the far end cannot resolve the device the document names
        SourceConnectionError: where the far end refused or could not be reached
    """
    for (source, instance), devices in sorted(targets.items(), key=lambda item: str(item[0])):
        # Asked of the class, before a handler is built. Building one loads settings and
        # opens a session, so refusing afterwards costs a socket for a source that is about
        # to be rejected - and, worse, reports the wrong fault first: a source that cannot
        # actuate and is also not configured answers "not found in settings", which sends an
        # operator off to configure it before they find out it could never have worked.
        if not getattr(source_class(source), "MCP_ACTUATES_DEVICES", False):
            # Not MCP_WRITABLE, which says only that *some* write path exists and is
            # satisfied by a source whose write path triggers a speed test. That check
            # passed and the call below then raised AttributeError - which is not one of
            # the types the supervisor's safe-state pass handles, so one control's
            # document could end the thread supervising all of them.
            #
            # Named by the control's own device keys rather than by the instance. The
            # instance is what the grouping is keyed on, but it cannot be the fault
            # here: actuating is a property of the source, so every instance of it
            # answers the same way, and naming one would point at the wrong thing.
            raise ConfigError(
                f"control device {render_values(sorted(key for key, _device, _state, _parameter in devices))} "
                f"names source {source!r}, which cannot switch a device on and off. Name a "
                f"source that can, or remove the device from this control"
            )
        with source_handler(source, enabled, settings_file=settings_file, instance=instance) as handler:
            for key, device, state, parameter in devices:
                # A device that names a parameter is *set* rather than switched, so the value
                # travels on that keyword. The handler turns a light on implicitly when it is
                # given a brightness, and a zero is an explicit "off" rather than a dimmest
                # setting, which is what makes `unenergised` mean the same thing for both
                # kinds of device.
                if parameter and state:
                    setting = {parameter: state}
                elif parameter:
                    setting = {"on": False}
                else:
                    setting = {"on": bool(state)}
                try:
                    handler.mcp_set_device_state(device, **setting)
                except ToolParamError as exc:
                    # **A stored document is not a caller mistake.** `mcp_set_device_state`
                    # raises this for a device it cannot resolve, which is right when a model
                    # asked - the model can pick another. Here the name came from a control
                    # document, so no retry fixes it and the loop must stop: ToolParamError is
                    # not a ConfigError, so it escaped the child's own handler and arrived as
                    # a traceback, and the supervisor restarted the control with backoff for
                    # ever against a name that will never resolve.
                    #
                    # The control's own key is added because the document is what has to be
                    # edited, and the handler only knows the bridge's name for the device.
                    raise ConfigError(
                        f"control device {key!r} cannot be commanded: {render_external(exc)}",
                    ) from exc
                # As commanded, not coerced: a dimmer's 40 must be recorded as 40, or the
                # log cannot tell it from the same lamp at 5 and its minimum means nothing.
                commanded[key] = state


def _timings(began, read, ended, allowance):
    """Return where a cycle's planning time went, for a log line.

    Args:
        began (float): when planning began, on the monotonic clock
        read (float or None): when the forecast reads finished; None where they did not
        ended (float): when planning finished or stopped
        allowance (float): the seconds planning may take

    Returns:
        str: the reads' and the planning's seconds against the allowance, and what to look at:
        InfluxDB where the reads took most of it, since they cover every lead the source
        collects whatever the plan's size, and the plan's size where the planning did
    """
    reads = (ended if read is None else read) - began
    planning = ended - began - reads
    if reads > planning:
        remedy = "most of it was the reads, so look at how loaded InfluxDB is or the connection to it"
    else:
        remedy = (
            "most of it was the planning, and a shorter plan.horizon_hours or a longer plan.step_minutes plans faster"
        )
    return (
        f" (reading the stored forecasts from InfluxDB took {reads:.1f} s and planning {planning:.1f} s, of"
        f" {allowance:.0f} s allowed; {remedy})"
    )


class StartingStateError(SourceConnectionError):
    """A control could not put its devices in their starting state, so it has not started."""


class ControlProcess:
    """One control's loop, and everything it owns for the life of the process.

    Built once and stepped repeatedly. The PID, the gate and the device guard all carry
    state between cycles - an integral, whether it was acting last time, whether the safe
    state has been applied - so rebuilding any of them per cycle would quietly reset it.

    Carries ``document`` (the validated control), ``gate``, ``controller`` and ``ladder``,
    and ``guard`` (the startup assertion and the exit handler).
    """

    def __init__(self, name, settings_file=None, session=None):
        """Build a control from its stored document.

        Args:
            name (str): the control to run
            settings_file (str or None): the settings path the process was started with
            session (requests.Session or None): the session to read through; one is made
                and owned here when None

        Raises:
            ConfigError: where the control is missing, structurally invalid, or names
                something unusable
        """
        self.name = name
        self.settings_file = settings_file
        self.document, moves = load_control_moves(name, settings_file)
        # Once per start, at WARNING: the document runs as it is, and this is what tells whoever
        # next edits it which keys to move. A start is the only time this process reads it.
        for move in moves:
            logging.warning("Control %r: %s", name, move.at_load())
        self.settings = load_settings(settings_file)
        # Decided once, here, and kept until the process stops. Read per command instead, an
        # edit disabling a source followed by a restart would have the stopping process refuse
        # its own safe state, and leave a heater on with nothing left to turn it off.
        self.enabled = enabled_sources(self.settings)
        errors = validate_control(name, self.document, self.settings)
        if errors:
            raise ConfigError(f"control {name!r} is not valid:\n  " + "\n  ".join(errors))
        # Opened once and carried, not read per command: it is this process's own record of
        # what it has done, and re-reading it every cycle would cost a file read to learn
        # what it already knows.
        self.transitions = TransitionLog(name, settings_file)
        # Carried for the life of the process, because that is the span over which a fault
        # repeats: rebuilt per cycle it would report every cycle, which is the thing it is for.
        self._problems = RepeatingProblem()
        self.gate = Gate(self.document)
        self.controller = Controller(self.document)
        self.ladder = build_ladder(self.document["output"]["stages"])
        self._resume_the_loop()
        self._session = session or requests.Session()
        self._owns_session = session is None
        # Built once, like the transition log, because it carries the write buffer an outage
        # fills: rebuilt per cycle, a backlog would be discarded with each one.
        self.record = ControlRecord(settings_file, instance=name) if record_destination(self.settings) else None
        self._bindings = None
        # The inputs this cycle used a fallback for, which a plan records as such.
        self._fallen_back = frozenset()
        # Built once: it parses the plan's rules, so a fault in one stops the control here.
        self.lookahead = Lookahead(self.document, self.controller) if self.document.get(PLAN_KEY) is not None else None
        # What the model expects the reading to be at the next cycle, given what the devices were
        # actually told to do over this one, when for, and over how long: (reading, unix seconds,
        # seconds).
        self._expected = None
        # The same for the filtered reading the plan starts from, and where the reading truly is
        # this cycle as best known: the two the filter works from.
        self._prior = None
        self._estimate = None
        # How far the model is off the plant, which a planned control plans and predicts with.
        self.bias = None
        self.state_estimate = None
        self._bias_fingerprint = None
        if self.lookahead is not None and self.lookahead.model is not None:
            model = self.lookahead.model
            stages = (self.document.get("output") or {}).get("stages") or []
            self.bias = BiasEstimate(
                hours=bias_hours(model, self.lookahead.bias_hours),
                bound=bias_bound(model, stages, self.controller.driven),
            )
            self.state_estimate = StateEstimate(noise=model.noise)
            self._bias_fingerprint = bias_fingerprint(self.document)
            self._resume_the_bias(self.bias, self.state_estimate)
        #: The planner's last report, in memory, so ``since`` carries from one cycle to the next.
        self._plan_report = None
        #: Whether the last cycle's plan expected the reading outside its limits, so the log says
        #: when that starts and stops rather than every cycle it holds.
        self._shortfall_expected = False
        # Whether the last cycle acted only because `acting.period.also_when` held.
        self._extended = False
        self.guard = DeviceGuard(
            name,
            section(self.document, "acting").get("safe_state", "unenergised"),
            self.document.get("devices") or {},
            self._apply_safe,
        )

    @property
    def cycle_seconds(self):
        """Return how long one window lasts.

        Returns:
            float: seconds
        """
        return float((self.document.get("output") or {}).get("cycle_seconds", DEFAULT_CYCLE_SECONDS))

    def _apply(self, commands, forced=False) -> None:
        """Command the devices, for the guard and the fail-safe alike.

        None is an instruction rather than an omission: it is what ``commands_for`` returns
        for ``leave_unchanged``, and it means "do not touch these devices". Handled here
        because every path that can produce it comes through here - the closing edge passed
        it straight to the commander before, so a control configured to be left alone
        crashed at the exact moment its window closed.

        Args:
            commands (dict or None): device name to the state it should take, or None to
                touch nothing at all
            forced (bool): True where this is a safe state rather than a decision the ladder
                made, so ``min_transition_seconds`` governs neither this move nor the next
        """
        if commands is None:
            return
        command_devices(
            self.name,
            self.document,
            commands,
            self.settings_file,
            self.transitions,
            forced=forced,
            enabled=self.enabled,
        )

    def _apply_safe(self, commands) -> None:
        """Command the devices into a safe state.

        Separate from :meth:`_apply` because it is what the device guard is handed, and the
        guard has no opinion about transition minimums to pass along - every command that
        reaches it is a safe state by construction. Keeping the distinction in the method
        rather than in an argument the guard would have to carry means a future caller picks
        it by choosing which one to call.

        Args:
            commands (dict or None): device name to the state it should take, or None
        """
        self._apply(commands, forced=True)

    def _gather(self):
        """Return this cycle's bindings, reading them at most once.

        The gate may ask for them and the loop needs the same values afterwards; reading
        twice would cost two round trips and could return two different answers.

        Returns:
            dict: name -> value
        """
        if self._bindings is None:
            fallbacks, forecast = {}, {}
            self._bindings = gather(
                self.document,
                self.settings,
                self._session,
                settings_file=self.settings_file,
                fallbacks=fallbacks,
                forecast=forecast,
            )
            self._fallen_back = frozenset(fallbacks)
            self._report_fallbacks(fallbacks, forecast)
            self._report_forecasts(forecast, fallbacks)
        return self._bindings

    def _report_fallbacks(self, fallbacks, forecast=None) -> None:
        """Say once when an input starts using its fallback, and once when it stops.

        Keyed per input, and identified by the input alone rather than by the rendered
        reason: a staleness message carries an age that grows every cycle, and would make
        each cycle look like a new problem. A reason that changes kind - stale, then
        unreachable - is still the same input on the same fallback.

        Only inputs this cycle actually read are cleared, which is all of them, because
        gather either reads every input or raises and never reaches here.

        Where a stored forecast replaced the fallback, the end says so rather than that the
        reading is usable: the reading is still too old.

        Args:
            fallbacks (dict): input name -> the failure its fallback stood in for
            forecast (dict or None): input name -> the forecast standing in this cycle
        """
        for name, spec in (self.document.get("inputs") or {}).items():
            if not (isinstance(spec, dict) and "fallback" in spec):
                continue
            problem = ("fallback", name)
            if name in fallbacks:
                self._problems.report(
                    problem,
                    logging.WARNING,
                    "Control %r is using the fallback %r for input %r, which has no usable reading: %s",
                    self.name,
                    spec["fallback"],
                    name,
                    render_external(fallbacks[name]),
                    identity=name,
                )
            elif name in (forecast or {}):
                self._problems.cleared(
                    problem, "Control %r has a stored forecast for input %r in place of its fallback", self.name, name
                )
            else:
                self._problems.cleared(problem, "Control %r has a usable reading for input %r again", self.name, name)

    def _report_forecasts(self, forecast, fallbacks=None) -> None:
        """Say once when an input's reading is too old and a stored forecast stands in, and once when it stops.

        Keyed per input, as the fallbacks are, so the forecast's changing value does not make
        each cycle look like a new problem. Where the fallback replaced the forecast, the end
        says so rather than that the reading is young enough: it is still too old.

        Args:
            forecast (dict): input name -> the Value the forecast gave
            fallbacks (dict or None): input name -> the failure its fallback stood in for this cycle
        """
        for name, spec in (self.document.get("inputs") or {}).items():
            if not isinstance(spec, dict):
                continue
            problem = ("forecast", name)
            if name in forecast:
                found = forecast[name]
                self._problems.report(
                    problem,
                    logging.WARNING,
                    "Control %r is using the %s for now for input %r, because its reading of %r is older than its "
                    "max_age",
                    self.name,
                    "published value" if found.lead == PUBLISHED_LEAD else f"{found.lead}h forecast",
                    name,
                    spec.get("field"),
                    identity=name,
                )
            elif name in (fallbacks or {}):
                self._problems.cleared(
                    problem, "Control %r has no stored forecast covering now for input %r any more", self.name, name
                )
            else:
                self._problems.cleared(
                    problem, "Control %r has a reading young enough for input %r again", self.name, name
                )

    def cycle(self, dt=None, moment=None, sleep=time.sleep):  # noqa: DOC502
        """Run one cycle window to its end, and return what was decided.

        The window is *spent* here rather than planned and handed back, because
        time-proportioning is the loop: a demand between two rungs means commanding the
        lower one, waiting, commanding the upper one, and waiting again. A caller that
        received a plan would have to reimplement that, and the two would drift.

        Args:
            dt (float or None): seconds since the previous cycle, for tests; None lets the
                PID measure it from the clock
            moment (datetime.datetime or None): the moment to judge the active period at;
                now, in UTC, when None
            sleep (callable): how to wait out a dwell, injectable so a fifteen-minute
                window is a test rather than a wait

        Returns:
            Decision or None: what the gate decided, so a caller can see the edges - and
            **None where the cycle failed and the control fell to its safe state**, which
            is not an edge and not a decision the gate ever made

        Raises:
            ConfigError: where the control cannot run at all - no retry fixes one
        """
        self._bindings = None
        moment = moment or datetime.datetime.now(datetime.UTC)
        # Whether this cycle is one the record covers. Unknown until the gate answers, and a
        # gate that raises has already found the control enabled, and either inside its active
        # period (where `acting.when` raised) or outside it deciding whether to act anyway
        # (where `acting.period.also_when` raised). Both are cycles the control might have
        # acted in, so a raise is recorded as `fail_safe`.
        operating = None
        try:
            decision = self.gate.decide(self._gather, moment)
            operating = decision.actuating
            if decision.edge == "closed":
                # Held, not merely stopped: an error measured against a setpoint nobody is
                # chasing is not information, and integrating it means resuming with a
                # demand built from a window the actuators were deliberately idle through.
                self.controller.hold()
                if decision.apply:
                    self._apply_safe(commands_for(decision.apply, self.document.get("devices") or {}))
                # Only now is the edge spent. If the command above raised, this is not
                # reached, the gate still believes it is acting, and the next cycle delivers
                # the same closing edge again - which is the retry.
                self.gate.closed()
                logging.info("Control %r stopped acting: %s", self.name, decision.reason)
            elif decision.edge == "opened":
                self.controller.resume()
                logging.info("Control %r resumed", self.name)
            extended = decision.actuating and self.gate.extended
            if extended and not self._extended:
                # Said when it begins rather than on the opening edge, which a process
                # starting into an extended cycle never sees: a heater on at noon should not
                # need the document read to explain it.
                logging.info(
                    "Control %r is acting outside its active period, because acting.period.also_when holds", self.name
                )
            self._extended = extended
            if decision.actuating:
                # **Let go of any hold before stepping.** `_fail_safe` holds the controller so
                # a failed cycle does not integrate an error the loop never acted on, and
                # nothing else ever released it: the gate had not closed, so no `opened` edge
                # followed, so `resume` above never ran. One transient failure therefore left
                # the PID in manual mode returning its last demand for ever - measured at 642
                # whether the room was 5 degrees or 25, which is a heater stuck on.
                # `set_auto_mode(True)` is a no-op while already automatic, so this costs
                # nothing on the ordinary path.
                self.controller.resume()
                self._spend_window(dt, sleep, moment)
            else:
                # **Not acting means held, as an invariant rather than as a list of edges.**
                # The closing edge above holds, and `_fail_safe` holds, and between them they
                # covered every way a *running* control stops acting - but not a control that
                # restarted into a cycle where it was already not acting. `acting.when` false
                # at startup was the second way in, after the active period, and enumerating
                # them is how there came to be a second. Cheap and idempotent since a repeated
                # hold no longer restamps its own clock.
                self.controller.hold()
                sleep(self.cycle_seconds)
            # **After the window, not before it.** The gate resolves this control's inputs
            # only where `acting.when` needs them, so a control without one arrives here
            # having read nothing at all: the inputs are gathered inside `_spend_window`, and
            # a stale or unreachable one fails there. Saying it beforehand announced
            # "completed a cycle again" four seconds before that same cycle failed, and
            # cleared the reporter on the way, so every failing cycle of an outage logged its
            # ERROR afresh instead of once.
            # Said only where something was being reported, so an ordinary cycle is silent.
            self._problems.cleared("cycle", "Control %r completed a cycle again", self.name)
            return decision
        except (RuleEvaluationError, SourceConnectionError) as exc:
            # This cycle, not this control. The far end may be back next time, the
            # collector may be a minute behind, and a control that stopped for ever after
            # one bad cycle is worse than one that skips it - so the devices go safe, the
            # reason is logged once here where it is handled, and the loop carries on.
            self._fail_safe(exc)
            self.gate.failed()
            self._extended = False
            # Not where the failure was the closing edge's own command: that cycle is the first
            # one outside the active period, and nothing is recorded there.
            if operating is not False:
                self._record(FAIL_SAFE, moment)
            sleep(self.cycle_seconds)
            return None

    def _spend_window(self, dt, sleep, moment=None) -> None:  # noqa: DOC502
        """Command each rung of this window's plan in turn, waiting out its dwell.

        Args:
            dt (float or None): seconds since the previous cycle
            sleep (callable): how to wait
            moment (datetime.datetime or None): when the cycle began, which the record of it
                is timestamped with

        Raises:
            ConfigError: where the window or the cap is unusable
        """
        bindings = self._gather()
        # Asked before the step, so the plan is built from what this window may actually do
        # rather than built and then contradicted. A device still inside its minimum keeps
        # the state it is in, and the demand is met as closely as the rungs that remain allow.
        declared_now = self.document.get("devices") or {}
        frozen = self.transitions.frozen(
            self.controller.min_transition_for,
            tuple(declared_now),
            # Both kinds of device are filtered here rather than only the driven ones further
            # down: a switched device's recorded state decides which rungs `reachable_ladder`
            # leaves standing, so a record written against another switch pins the new one to
            # a state it never had.
            identities={name: device_identity(spec) for name, spec in declared_now.items()},
        )
        # The two kinds of device are held still by different means, because "do not change"
        # means different things to them. A switched one is kept where it is by planning the
        # window only from the rungs that leave it there. A driven one has no rung to be kept
        # on - it holds a number - so its minimum is honoured by commanding the value it
        # already has, which is what `min_transition_seconds` means for a device that is
        # adjusted rather than switched: how often the adjustment is made.
        driven = self.controller.driven
        # Read once, before anything is commanded: the step plans from it, and the record counts
        # this window's changes against it.
        before = self.transitions.states()
        switched_frozen = frozenset(frozen - set(driven))
        # How long each held switch must still hold, which the plan's first cycles are bound by.
        remaining = {
            device: self.controller.min_transition_for(device) - (self.transitions.elapsed(device) or 0.0)
            for device in switched_frozen
        }
        setpoint, plan_fields, outlook, level = self._plan(
            bindings, moment, frozen=switched_frozen, states=before, remaining=remaining
        )
        if level is not None:
            demand = self.controller.follow(bindings, level, setpoint, frozen=switched_frozen, states=before)
        else:
            demand = self.controller.step(bindings, dt, frozen=switched_frozen, states=before)
        if self.controller.started_now:
            # Once per stretch of PID control, because it decides how the first hour goes and is
            # otherwise visible only as an `i` that did or did not begin at zero.
            if self.controller.started_from == "plan":
                logging.info(
                    "Control %r took over from its plan with its PID, starting from the level the plan last "
                    "commanded (integral %.3g)",
                    self.name,
                    self.controller.starting_integral,
                )
            else:
                logging.info(
                    "Control %r had no integral to resume, so it started from %s (integral %.3g)",
                    self.name,
                    "pid.starting_output" if self.controller.started_from == "starting_output" else "zero",
                    self.controller.starting_integral,
                )
        demand = self._hold(demand, frozen & set(driven))
        # Worked out before the window rather than after it: the dwells are already decided, and
        # stored with the loop's state below a restart mid-window still learns from the next
        # cycle's error. A window that fails part way clears it in `_fail_safe`, since the
        # devices did not then do what it was stepped from.
        self._expect_next(self._last_terms.input, bindings, moment, demand, before, driven)
        # After the step, so what is stored is what the loop actually knows now. Written every
        # cycle: the file is a few hundred bytes and the alternative is a memory that is
        # always one cycle out of date, which is the cycle a restart is most likely to land in.
        #
        # **Before the commands, and deliberately.** Writing it after the window instead would
        # leave a process killed mid-window recording nothing at all, and the window is most of
        # `cycle_seconds` - so the ordinary case, a kill or a package upgrade partway through,
        # would lose a whole cycle. What writing first costs is that a failing `_apply` leaves
        # one cycle of integration stored for a cycle no actuator acted on, and that is bounded
        # at exactly one: `_fail_safe` calls `hold`, which puts simple-pid in manual, and it
        # returns the last output without integrating until `resume`. Every later cycle of the
        # outage therefore stores the same figure rather than a growing one. One cycle of
        # ki x error x dt is the cheaper of the two losses.
        if self.bias is not None:
            # Carried by the loop's own write just below, rather than rewriting the file twice.
            unabsorbed = None
            if self.state_estimate is not None:
                unabsorbed = (self.state_estimate.unabsorbed, self.state_estimate.count)
            self.transitions.note_bias(
                self.bias.value,
                self._bias_fingerprint,
                expected=self._expected,
                prior=self._prior,
                unabsorbed=unabsorbed,
            )
        self.transitions.record_loop(self.controller.capture(), self.controller.fingerprint)
        for dwell in demand:
            # Per rung rather than per cycle, and the states in full: "level 750" does not
            # say which heater that turned on, and the question being asked of this log is
            # always about a particular device.
            logging.debug(
                "Control %r commanding level %g for %.0fs: %s",
                self.name,
                dwell.stage.level,
                dwell.seconds,
                # !r on the key: a device name comes from the control document, an MCP client
                # can write one, and nothing constrains its characters - so an unquoted one
                # containing a newline writes its own line into the journal. The same reason
                # `_render_names` exists two modules away.
                # A driven device holds a number, and rendering it as on/off threw the value
                # away entirely: a lamp at 56% and the same lamp at 5% both logged as "on",
                # which is the one thing this line exists to tell you. The rung's own level
                # can also read low for a driven control - the window collapses onto the
                # lower rung and the value is carried in the states - so the states are the
                # answer and the controller's own line above carries the demand.
                ", ".join(
                    f"{device!r}={('on' if state else 'off') if isinstance(state, bool) else state}"
                    for device, state in sorted(dwell.stage.states.items())
                ),
            )
            self._apply(dict(dwell.stage.states))
            sleep(dwell.seconds)
        # **After the window, and stamped with its start.** Written first, an InfluxDB that
        # takes its whole timeout to refuse would hold the devices' first command back by that
        # long, every cycle of an outage; the start is the moment the terms describe. A window
        # that failed part way is recorded by the fail-safe instead, which is what it became.
        #
        # From the plan as commanded, after `_hold`, so a device pinned by its minimum shows
        # as what it was told rather than what the loop wanted.
        terms = self._last_terms
        self._record(ACTIVE, moment, terms, delivered_level(demand, terms.curve, driven), plan_fields)
        if self.record is not None and outlook is not None:
            self.record.write_plan(outlook, self._planning.reads)
        if self.record is not None:
            windows = device_windows(demand, before, driven)
            self.record.write_devices(
                windows, held_by_minimum(frozen, driven, before), driven, timestamp=self._stamp(moment)
            )

    @property
    def _planning(self):
        """The control's look-ahead, for the code reached only on a control that plans.

        Returns:
            Lookahead: the look-ahead

        Raises:
            InternalError: where the control has no plan, which is a fault in this module
        """
        if self.lookahead is None:
            raise InternalError(f"control {self.name!r} reached code for a plan, but it has none")
        return self.lookahead

    @property
    def _last_terms(self):
        """The terms of the controller's last step, for the code reached only after one.

        Returns:
            StepTerms: the terms

        Raises:
            InternalError: where the controller has not stepped, which is a fault in this module
        """
        terms = self.controller.last_step
        if terms is None:
            raise InternalError(f"control {self.name!r} reached code for a step, but has not stepped")
        return terms

    def _planned_level(self, outlook, bindings, moment):
        """Return the level this cycle's plan commands, or None where it has none to command.

        **The plan drives.** Its first step's level is commanded, unless this is the cycle that
        chooses what the devices are left at for a stretch they are left unchanged, in which case
        it is that stretch's choice.

        Args:
            outlook (Outlook): this cycle's plan
            bindings (dict): this cycle's bindings
            moment (datetime.datetime): when the cycle began

        Returns:
            float or None: the level; None where the first step runs the state the devices are
            put in while the control may not act, which is no level on the ladder
        """
        level = None
        if self._planning.leaves_unchanged:
            following = moment.timestamp() + self.cycle_seconds
            closing = following if self._planning.closes_before(bindings, following) else None
            level = self._planning.level_to_leave(outlook, closing=closing)
        if level is None:
            level = self._planning.first_level(outlook)
        return level

    def _resume_the_loop(self) -> None:
        """Put back the integral this control had built before it was last restarted.

        **A slow plant spends a long time earning its integral**, and a restart threw it away:
        the loop began again from nothing and took as long as it had the first time, which on
        a room is an hour of sitting below target. The supervisor restarts a control on every
        document edit, so that was the ordinary cost of changing a setpoint by one degree.

        Declined rather than risked where the stored memory may not describe the present - see
        `TransitionLog.loop_state` for the two guards. Starting fresh is exactly today's
        behaviour, so the worse outcome of the two is the one that is already normal.
        """
        state = self.transitions.loop_state(self.controller.fingerprint, self.cycle_seconds * RESUMABLE_CYCLES)
        if state:
            self.controller.resume_from(state, age=self.transitions.loop_age() or 0.0)
            logging.info(
                "Control %r resumed the loop it had built before it stopped, so it does not have to "
                "earn it again (integral %.3g)",
                self.name,
                state.get("integral", 0.0),
            )

    def _resume_the_bias(self, bias, state_estimate) -> None:
        """Put back the bias estimate this control had learned, where it is about this plant.

        Kept however long ago it was written, unlike the loop's integral: see
        `TransitionLog.bias_state`. Clamped to the bound on the way in, as the integral is to
        its limits, because a file is a file.

        Args:
            bias (BiasEstimate): the control's bias estimate, put back into
            state_estimate (StateEstimate): the control's filter, whose unabsorbed error is put back
        """
        self._expected = self.transitions.expected_state(self._bias_fingerprint)
        self._prior = self.transitions.prior_state(self._bias_fingerprint)
        kept = self.transitions.unabsorbed_state(self._bias_fingerprint)
        if kept is not None:
            state_estimate.unabsorbed, state_estimate.count = kept
        stored = self.transitions.bias_state(self._bias_fingerprint)
        if stored is None:
            if self.transitions.bias:
                logging.info(
                    "Control %r did not resume its model's bias estimate, because its model, devices, the inputs "
                    "the model reads, controls or ladder have changed since it was learned, so it starts from zero",
                    self.name,
                )
            return
        bias.value = max(-bias.bound, min(bias.bound, stored))
        logging.info(
            "Control %r resumed its model's bias estimate, so it does not have to learn it again (%.3g per hour)",
            self.name,
            bias.value,
        )

    def _planning_model(self):
        """Return the model to plan and predict with: the document's, corrected by the bias estimate.

        Returns:
            PlantModel or None: the model, or None where the control has none
        """
        model = None if self.lookahead is None else self.lookahead.model
        if model is None or self.bias is None:
            return model
        return self.bias.applied_to(model)

    def _hold(self, plan, held):
        """Return the plan with each held device pinned to the value it already has.

        Args:
            plan (tuple): Dwell, as planned
            held (set): devices whose minimum has not elapsed, and which are driven

        Returns:
            tuple: Dwell, with those devices unchanged from their last command
        """
        if not held:
            return plan
        known = self.transitions.states()
        # **Only a value that still means what it meant when it was written.** The log
        # survives a document edit - a device plan change is logged, not erased - so it can
        # describe a device in a shape the document no longer uses, and pinning that sends the
        # far end something it rightly refuses. `command_devices` turns that refusal into the
        # ConfigError that stops a control for good: halted by its own history, with a
        # document that is perfectly valid and no retry that helps.
        #
        # Two ways in, and only the first was closed before. Switched to driven leaves a
        # `true` behind, which arrives as `brightness_pct=True`. One parameter to another
        # leaves a number, and 2700 arrives as a brightness or 80 as a colour temperature -
        # the first refused, the second quietly clamped and wrong, which is worse. So the test
        # is the parameter rather than the type: the value is only usable if the scale it was
        # recorded on is the scale the device is on now.
        #
        # The identity is settled upstream, where `frozen` is decided, so that switched and
        # driven devices are judged by the same rule: a device reaches this point only where
        # its record carries an identity matching the declaration it has now.
        #
        # What is left here is the value itself: a driven device holds a number, and a boolean
        # left over from when it was switched is a record of something that never happened.
        pinned = {device: known[device] for device in held if holdable_value(known.get(device))}
        return pinned_plan(plan, pinned, self._last_terms.curve, self.controller.driven)

    def _record(self, state, moment, terms=None, delivered=None, plan=None) -> None:
        """Write this cycle to the control's history, where there is one.

        Args:
            state (str): ``active`` or ``fail_safe``
            moment (datetime.datetime or None): when the cycle began; now when None
            terms (StepTerms or None): the step's terms, for an active cycle
            delivered (float or None): the level the plan delivered, for an active cycle
            plan (dict or None): what the plan contributes to the point, for a control with one
        """
        if self.record is None:
            return
        self.record.write(state, terms, delivered, timestamp=self._stamp(moment), plan=plan)

    def _expect_next(self, reading, bindings, moment, demand, before, driven) -> None:
        """Keep what the model expects the reading to be when the next cycle begins.

        **From what the devices were actually told to do over this window**, not from what the
        plan chose: the PID's demand is not the plan's rung, so an expectation from the plan
        would make ``prediction_error`` measure the loop not following the plan as well as the
        model being wrong, and refitting would not remove that part. Stepped from this cycle's
        reading and inputs over the window's own length, so the error is the model's alone.

        Args:
            reading (float): this cycle's reading
            bindings (dict): this cycle's bindings
            moment (datetime.datetime): when the cycle began
            demand (tuple): the window's dwells, as commanded
            before (dict): each device's state before the window
            driven (dict): device name -> parameter, for the devices set to a value
        """
        model = self._planning_model()
        seconds = sum(dwell.seconds for dwell in demand)
        self._prior = None
        if model is None or seconds <= 0:
            return
        outputs = {}
        for name, window in device_windows(demand, before, driven).items():
            if window.seconds > 0:
                outputs[name] = window.value if name in driven else window.on_seconds / window.seconds
        try:
            expected = model.step(reading, outputs, {name: bindings[name] for name in model.inputs}, seconds)
        except KeyError:
            # A device or input the model has a term for and this window did not give: no
            # expectation rather than a wrong one, and no error recorded next cycle.
            return
        if math.isfinite(expected):
            self._expected = (expected, moment.timestamp() + seconds, seconds)
        if self._estimate is not None:
            # The filtered reading stepped the same way: what the filter weighs the next reading
            # against. The two are equal where there is no noise to filter.
            prior = model.step(self._estimate, outputs, {name: bindings[name] for name in model.inputs}, seconds)
            if math.isfinite(prior):
                self._prior = (prior, moment.timestamp() + seconds, seconds)

    def _plan(self, bindings, moment, frozen=frozenset(), states=None, remaining=None):  # noqa: DOC502
        """Plan this cycle, where the control has a plan, and learn from how the last one went.

        **No plan never means no control.** Where one cannot be made - no usable model, no
        stored forecast reaching far enough, InfluxDB unreachable for the forecasts, or planning
        not finishing within :data:`PLANNING_SHARE` of the cycle - the PID drives the devices on
        its ``pid.setpoint`` rule exactly as for a control without a plan, ``planned`` is
        recorded false, and the reason is said once, when it changes, and once when planning
        resumes.

        **The prediction error is learned from before planning.** It is this cycle's reading
        against what :meth:`_expect_next` worked out after the last window, and it moves the
        bias estimate, so the plan made now is made with the model corrected by it.

        **The setpoint recorded for a planned cycle is where the plan wants the reading**
        (``Lookahead._setpoint``): the target the devices running now work toward, as
        ``pid.setpoint`` is the PID's. **``predicted`` is the reading the plan intends by the end
        of this cycle**: its predicted reading at the end of its first step, which is a cycle
        long, so the next cycle's ``input`` can be read against it. Beside them go what the plan
        expects over its whole horizon: ``plan_cost``; ``plan_penalty`` where the plan has a
        penalty; and where it has a ``lower`` or ``upper``, ``shortfall``, the reading-hours
        outside them, ``shortfall_in``, how long until that first happens, and ``backoff``.

        Args:
            bindings (dict): this cycle's bindings
            moment (datetime.datetime): when the cycle began
            frozen (frozenset): switched devices still inside their minimum, which the plan's
                first step may not move
            states (dict or None): device name -> the state it is in now
            remaining (dict or None): each of those devices -> seconds it must still hold

        Returns:
            tuple: (the setpoint, as above, or None, the fields for
            the cycle's point or None, the Outlook or None, the level the plan commands or None).
            Every element but the fields is None where the PID decides this cycle

        Raises:
            RuleEvaluationError: where ``controls`` cannot be evaluated, which fails the cycle
                whether or not there is a plan
        """
        if self.lookahead is None:
            return None, None, None, None
        now = moment.timestamp()
        reading = self.controller.reading(bindings)
        fields = {}
        if self._expected is not None:
            expected, due, seconds = self._expected
            if abs(now - due) <= self.cycle_seconds * PREDICTION_TOLERANCE:
                error = reading - expected
                fields["prediction_error"] = error
                if self.state_estimate is not None:
                    self.state_estimate.note_error(error)
        self._expected = None
        estimate = self._filter(reading, now)
        if self.bias is not None:
            fields["model_bias"] = self.bias.value
        # Set before the reads, which delay the window's first command as planning does, and
        # checked before each read and through the planning. A read under way cannot be stopped,
        # so the delay can exceed the allowance by at most one read's request timeout.
        allowance = self.cycle_seconds * PLANNING_SHARE
        began = time.monotonic()
        deadline = began + allowance
        read = None
        try:
            forecasts = stored_forecasts(
                self._session,
                self.settings,
                self.lookahead,
                now,
                self.enabled,
                settings_file=self.settings_file,
                deadline=deadline,
                clock=time.monotonic,
            )
            read = time.monotonic()
            backoff = self._backoff()
            outlook = self.lookahead.outlook(
                estimate,
                bindings,
                now,
                forecasts,
                fallen_back=self._fallen_back,
                deadline=deadline,
                clock=time.monotonic,
                model=self._planning_model(),
                frozen=frozen,
                states=states,
                remaining=remaining,
                backoff=backoff,
            )
        except (PlanningError, SourceConnectionError) as exc:
            # Out of time is the one reason said with where the time went, and louder.
            late = isinstance(exc, PlanningTimeout)
            return self._cannot_plan(
                now, fields, render_external(exc), _timings(began, read, time.monotonic(), allowance) if late else ""
            )
        level = self._planned_level(outlook, bindings, moment)
        if level is None:
            # Only a gate that reads the reading can lead here while this cycle acts: the plan
            # expects the control not to be acting over its first step, so has nothing on the
            # ladder for it to run. Said as a reason like any other, so the log, the point and
            # `get_control_state` all say the PID decided and why.
            return self._cannot_plan(
                now,
                fields,
                "its first step leaves the devices as the control leaves them while it may not act, "
                "so it has no level to command",
            )
        self._problems.cleared("plan", "Control %r is planning again, so its plan drives the devices", self.name)
        fields["planned"] = True
        fields["estimate"] = estimate
        self._record_plan(fields, outlook.plan, backoff)
        self._note_planning_time(began, read, time.monotonic(), allowance)
        rule = self._rule_setpoint(bindings)
        if rule is not None:
            fields["rule_setpoint"] = rule
        self._report_plan(now, reaches=outlook.horizon)
        fields["predicted"] = outlook.plan.next_reading
        self._note_unbounded(outlook)
        return outlook.setpoint, fields, outlook, level

    def _note_planning_time(self, began, read, ended, allowance) -> None:
        """Say once, while it lasts, that planning is close to running out of its allowance.

        Only said, not recorded: the time is of use only to someone acting on it, by planning
        less or finding what is slow, and that someone is told here.

        Args:
            began (float): when planning began, on the monotonic clock
            read (float or None): when the forecast reads finished
            ended (float): when planning finished
            allowance (float): the seconds planning may take
        """
        if allowance > 0 and ended - began >= allowance * PLANNING_WARNING_SHARE:
            self._problems.report(
                "planning_time",
                logging.WARNING,
                "Control %r is close to running out of time to plan, and will fall back to its PID if it does%s",
                self.name,
                _timings(began, read, ended, allowance),
                identity="close",
            )
        else:
            self._problems.cleared("planning_time", "Control %r plans well within its allowance again", self.name)

    def _note_unbounded(self, outlook) -> None:
        """Say once, while it lasts, that the plan's cost falls without end, so its setpoint is not a cheapest reading.

        Only a penalty or price that keeps rewarding a reading further and further out, with no
        limit on that side, does this; the setpoint is then where the search stopped.

        Args:
            outlook (Outlook): this cycle's outlook
        """
        if outlook.setpoint_unbounded:
            self._problems.report(
                "setpoint_unbounded",
                logging.WARNING,
                "Control %r has no cheapest reading to aim for: its plan's cost keeps falling as the reading moves "
                "away, with no limit on that side, so its setpoint %.6g is only where the search stopped. Add the "
                "limit, or a plan.penalty that rises beyond it",
                self.name,
                outlook.setpoint,
                identity="unbounded",
            )
        else:
            self._problems.cleared(
                "setpoint_unbounded", "Control %r has a cheapest reading to aim for again", self.name
            )

    def _record_plan(self, fields, plan, backoff) -> None:
        """Add what the plan expects over its horizon to the cycle's fields, and log a change in it.

        Args:
            fields (dict): the fields for this cycle's point, added to in place
            plan (Plan): this cycle's plan
            backoff (float): how far this cycle moved the plan's limits in
        """
        # Both say something only about limits, so a plan priced by a penalty alone leaves them
        # out rather than writing a 0 and a distance that moves nothing.
        if self._planning.lower is not None or self._planning.upper is not None:
            fields["backoff"] = backoff
            fields["shortfall"] = plan.excursion
        fields["plan_cost"] = plan.cost
        if any(planned.step.penalty is not None for planned in plan.steps):
            fields["plan_penalty"] = plan.penalty
        if plan.shortfall_at is not None:
            fields["shortfall_in"] = float(plan.shortfall_at - plan.steps[0].step.start)
        self._note_shortfall(plan)

    def _note_shortfall(self, plan) -> None:
        """Log when the plan starts or stops expecting the reading outside its limits.

        Said when it changes rather than every cycle: an expected shortfall is what makes a plan
        spend to protect a limit, often one hours ahead or outside the hours the control may act,
        and nothing else the control records says so as it happens.

        Args:
            plan (Plan): this cycle's plan
        """
        expected = plan.shortfall_at is not None
        if expected and not self._shortfall_expected:
            logging.info(
                "Control %r expects its reading outside its limits from %s, %.4g reading-hours over its plan, "
                "and plans for that at a cost of %.6g",
                self.name,
                datetime.datetime.fromtimestamp(plan.shortfall_at, datetime.UTC).isoformat(timespec="minutes"),
                plan.excursion,
                plan.cost,
            )
        elif self._shortfall_expected and not expected:
            logging.info("Control %r no longer expects its reading outside its limits", self.name)
        self._shortfall_expected = expected

    def _backoff(self):
        """Return how far to move the plan's limits in this cycle, for what is still uncertain.

        Returns:
            float: the distance, in the reading's units; zero without a model
        """
        if self.state_estimate is None:
            return 0.0
        return self.state_estimate.backoff(self._planning_model(), self.cycle_seconds, drift_of(self._planning.model))

    def _filter(self, reading, now):
        """Return where the reading truly is as best known, learning the bias from how it was missed.

        **The prediction is corrected toward the reading by the filter's gain**
        (:class:`~johomu.plant_model.StateEstimate`): last cycle's estimate stepped through the
        corrected model, against this cycle's reading. Without a noise figure the gain is one and
        the estimate is the reading, as it is for a cycle with no prediction to weigh it against.

        **The bias learns from what the prediction missed by**, the standard offset-free observer.
        Learning from the raw reading's error instead, a filter that leans on the model trusts a
        wrong one for as long as the bias takes to learn. Without a noise figure the two errors
        are the same.

        Args:
            reading (float): this cycle's reading
            now (float): unix seconds, the start of this cycle

        Returns:
            float: the estimate
        """
        estimate = reading
        if self._prior is not None:
            predicted, due, seconds = self._prior
            if abs(now - due) <= self.cycle_seconds * PREDICTION_TOLERANCE:
                if self.bias is not None:
                    # Over the window the prediction was stepped across, which is what the miss
                    # accumulated over, not over however long the cycle happened to take.
                    self.bias.learn(self._planning.model, reading - predicted, seconds)
                if self.state_estimate is not None:
                    estimate = self.state_estimate.correct(self._planning.model, seconds, predicted, reading)
        self._prior = None
        self._estimate = estimate
        return estimate

    def _cannot_plan(self, now, fields, reason, timings=""):
        """Say that this cycle has no plan to drive the devices, and return what `_plan` returns.

        Tolerated, and said once per reason rather than every cycle: the PID carries on under its
        setpoint rule, which is what the control did before it had a plan.

        Args:
            now (float): unix seconds, the start of this cycle
            fields (dict): the plan's fields so far for this cycle's point
            reason (str): why, for the log and `get_control_state`
            timings (str): where the time went, for a plan that ran out of it, which is said at
                ERROR rather than WARNING: it never runs however good it would have been. Not
                part of what makes the reason the same one

        Returns:
            tuple: (None, the fields, None, None)
        """
        self._problems.report(
            "plan",
            logging.ERROR if timings else logging.WARNING,
            "Control %r cannot plan, so its PID drives the devices towards pid.setpoint: %s%s",
            self.name,
            reason,
            timings,
            # The reason without what moves every cycle - addresses, durations and timestamps, as
            # for every repeating problem, and the planner's own step counts - so a reason that
            # persists is said once, and a different one is said again.
            identity=without_moving_detail(_PLAN_MOVING.sub("#", reason)),
        )
        fields["planned"] = False
        self._report_plan(now, reason=reason)
        return None, fields, None, None

    def _rule_setpoint(self, bindings):
        """Return what ``pid.setpoint`` gives this cycle, to record beside the plan's setpoint.

        Recorded only while the plan decides, so the two can be compared; where it does not,
        ``setpoint`` is already the rule's. A rule that cannot be evaluated here is no reason to
        fail a cycle the plan decides, so the field is left out and the reason said, once while
        it persists: it is the setpoint the PID falls back to.

        Args:
            bindings (dict): this cycle's bindings

        Returns:
            float or None: the rule's value, or None where it has none
        """
        try:
            value = finite(self.controller.setpoint_rule.evaluate(bindings), "pid.setpoint")
        except RuleEvaluationError as exc:
            reason = render_external(exc)
            self._problems.report(
                "rule_setpoint",
                logging.WARNING,
                "Control %r cannot evaluate pid.setpoint, the setpoint it falls back to without a plan, so "
                "rule_setpoint is not recorded: %s",
                self.name,
                reason,
                identity=without_moving_detail(reason),
            )
            return None
        self._problems.cleared("rule_setpoint", "Control %r can evaluate pid.setpoint again", self.name)
        return float(value)

    def _report_plan(self, now, reason=None, reaches=None) -> None:
        """Note whether the plan set this cycle's setpoint, and why not, where `get_control_state` reads it.

        ``since`` is when the planner last started or stopped planning, or its reason for not
        planning changed, while this process ran; a restart, which every edit to the document
        causes, starts it again.

        Args:
            now (float): unix seconds, the start of this cycle
            reason (str or None): why there is no plan, or None where there is one
            reaches (float or None): unix seconds the plan reaches to, where there is one
        """
        planning = reason is None
        identity = None if planning else without_moving_detail(_PLAN_MOVING.sub("#", reason))
        previous = self._plan_report
        if previous is None or (previous["planning"], previous["identity"]) != (planning, identity):
            since = now
        else:
            since = previous["since"]
        last = now if planning else (previous or {}).get("last_planned_at")
        self._plan_report = {"planning": planning, "identity": identity, "since": since, "last_planned_at": last}
        self.transitions.note_plan(
            {
                "planning": planning,
                "reason": reason,
                "since": since,
                "last_planned_at": last,
                "reaches": reaches,
                "document": document_digest(self.document),
            },
            now=now,
        )

    @staticmethod
    def _stamp(moment) -> int:
        """Return the epoch second a cycle's points are written at.

        Args:
            moment (datetime.datetime or None): when the cycle began; now when None

        Returns:
            int: epoch seconds
        """
        return int((moment or datetime.datetime.now(datetime.UTC)).timestamp())

    def _fail_safe(self, reason) -> None:
        """Put the devices somewhere safe after a cycle that could not be completed.

        Args:
            reason (Exception): what went wrong, for the log line
        """
        # Logged here, where it is handled, rather than where it was raised: one report per
        # failure, carrying the type as well as the message because a connection failure
        # worth retrying reads identically to a permanent one without it.
        # Through the reporter rather than straight to logging: a source that stays
        # unreachable fails every cycle, and the identical ERROR every `cycle_seconds` for
        # ever says nothing after the first and buries everything else. The same file's
        # heartbeat writer already says its own failure once for exactly this reason.
        self._problems.report(
            "cycle",
            logging.ERROR,
            "Control %r could not complete a cycle, going to its safe state: %r",
            self.name,
            reason,
        )
        self.controller.hold()
        # What the model expected assumed the window ran as planned; it did not. On disk too,
        # since it was written before the window ran. The filter's prediction assumed the same.
        self._expected = None
        self._prior = None
        self.transitions.forget_expectation()
        try:
            self._apply_safe(commands_for(self.guard.safe_state, self.document.get("devices") or {}))
        except (SourceConnectionError, ConfigError) as exc:
            # The one place a broad-ish catch is right: the cycle has already failed, and a
            # device that cannot be reached to be made safe is exactly what the supervisor's
            # own safe-state pass exists for.
            #
            # Through the reporter, and keyed apart from the cycle failure above: where the
            # devices are on the far end of whatever just broke - a Hue bridge is both the
            # sensor and the actuator - this fails every cycle for as long as the cycle does,
            # and it used to go straight to logging.error and say so every time. Its own key
            # because the two are different problems: sharing one would make each cycle look
            # like a changed fault to the other and report both afresh.
            self._problems.report(
                "safe",
                logging.ERROR,
                "Control %r could not reach its devices to make them safe: %r",
                self.name,
                exc,
            )
        else:
            # Only where a safe-state command was actually attempted and got through, which
            # is the only evidence this key's problem has passed. Said here rather than on
            # any completed cycle because a control outside its active period commands
            # nothing, and clearing it there would claim a reachability nothing had tested.
            self._problems.cleared("safe", "Control %r reached its devices to make them safe again", self.name)

    def close(self) -> None:
        """Release what this process opened."""
        if self._owns_session:
            self._session.close()
        if self.record is not None:
            self.record.session.close()


def run_control(name, settings_file=None, heartbeat=None, cycles=None, sleep=time.sleep) -> None:  # noqa: DOC502,DOC503
    """Run one control until it is stopped, or for a fixed number of cycles.

    The process entry point. It asserts the safe state before the first cycle, beats once
    per cycle so the supervisor can tell a slow control from a dead one, and leaves the
    devices safe on the way out.

    The order at startup is deliberate: the guard is built and the safe state asserted
    *before* anything is read. A control that has just been restarted after a kill is a
    control whose devices are in an unknown state, and finding out what the temperature is
    can wait until they are not.

    Args:
        name (str): the control to run
        settings_file (str or None): the settings path the process was started with
        heartbeat (callable or None): called with no arguments after each cycle
        cycles (int or None): stop after this many cycles; None runs until signalled
        sleep (callable): how to wait out a dwell, injectable for tests

    Raises:
        ConfigError: where the control cannot run at all
        StartingStateError: where its devices could not be reached to put them in their
            starting state, before anything else was done
    """
    # This process's own spool, named for the control, so no two processes ever share one.
    # **Configured before the control is built, and that order is the point.** Its exit
    # handler posts what it can and leaves the rest spooled, and must run after the device
    # guard's so it never stands between the devices and their safe state; atexit runs
    # handlers last-registered-first, and the guard registers its own as the control is built.
    # Configured afterwards, as it first was, the writer's ran first.
    writer.configure(f"control-{name}", load_settings(settings_file), settings_file)
    logs.attach(f"control-{name}", settings_file)
    control = ControlProcess(name, settings_file=settings_file)
    try:
        # The gate picks it, because only the gate knows whether this control is inside its
        # active period - and a control starting outside its window belongs in its end state
        # rather than its safe state. Clock only: nothing is read from a sensor before the
        # devices are in a known condition.
        try:
            control.guard.assert_starting_state(control.gate.starting_state(datetime.datetime.now(datetime.UTC)))
        except SourceConnectionError as exc:
            # Nothing has been read or decided yet, so this is a failed start rather than a
            # failed cycle, and the cycle's own handling never sees it.
            raise StartingStateError(
                f"its devices could not be put in their starting state: {render_external(exc)}"
            ) from exc
        # The file as well as the name: it is what an operator edits, and a state directory
        # that is not the one they expect is otherwise invisible until they go looking.
        logging.info(
            "Control %r started from %r, cycling every %.0fs",
            name,
            control_path(name, settings_file),
            control.cycle_seconds,
        )
        completed = 0
        while cycles is None or completed < cycles:
            control.cycle(sleep=sleep)
            completed += 1
            if heartbeat is not None:
                heartbeat()
    finally:
        # The guard's own exit handler covers a signal; this covers the ordinary return and
        # anything that escaped the loop, and is once-only either way.
        control.guard.stop("the control is stopping")
        control.close()


def heartbeat_writer(descriptor):
    """Return a callable that beats once down an inherited pipe.

    A line per cycle, flushed, carrying the time it was written. The parent needs only that
    something arrived, but a timestamp makes a journal of them readable afterwards, and a
    line rather than a byte means a partial write cannot be mistaken for a beat.

    Death detection comes free from the same pipe: the write end closes when the process
    dies however it dies, and the parent's read reaches EOF. That is why this is a pipe the
    parent passed rather than stdout - **stdout is inherited by every grandchild**, so a
    child that had spawned anything would hold the pipe open after its own death and the
    parent would wait for an EOF that never came.

    Args:
        descriptor (int): the write end of the pipe, already inherited

    Returns:
        callable: beats once per call, and a no-op once the pipe has gone - which it says
        once rather than on every cycle for the life of the process
    """
    stream = os.fdopen(descriptor, "w", buffering=1)
    # A list rather than a nonlocal, so the closure can say it has given up without the
    # ceremony. Once is once: a control with a fifteen-minute cycle would otherwise log the
    # same warning four times an hour for as long as it runs.
    stopped = []

    def beat() -> None:
        """Write one beat, unless the pipe has already gone."""
        if stopped:
            return
        try:
            stream.write(f"{time.time():.3f}\n")
            stream.flush()
        except (ValueError, OSError) as exc:
            # The parent has gone or closed its end. Not fatal to the control: a control
            # with no supervisor is still holding a room at temperature, and exiting here
            # would turn "the watchdog went away" into "the heating stopped". Said once,
            # then never again - a pipe that has gone does not come back.
            stopped.append(True)
            logging.warning("Control heartbeat could not be written, carrying on without it: %r", exc)
            # Closed now, dropping the beat still buffered: no flush can deliver it, and left to
            # the finaliser it is tried again and its BrokenPipeError printed as the process exits.
            try:
                stream.close()
            except OSError:
                pass

    return beat
