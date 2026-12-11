"""Whether a control acts this cycle, and what its devices do when it stops.

Three conditions, one answer. A control actuates when it is ``enabled``, **and** inside its
active period, **and** its ``acting.when`` rule holds. They are separate settings because
they answer different questions - keep a ruleset without running it, run it only at night,
run it only when it is cold - and one combined condition because a device does not care
which of them closed.

The active period is the one condition that can be widened: ``acting.period.also_when`` is a
rule under which the control also acts outside its window - while there is spare solar power,
say. It widens the window and nothing else, so ``acting.when`` still applies, and when it stops
holding the control stops acting exactly as it does when the window closes.

**Every falling edge applies a state and holds.** That is the whole point of unifying them:
one edge handler rather than three, so "what happens when this stops" has a single answer
and a single place to be wrong.

The safe state is separate from the end state, and the distinction is not fussiness. A
control that wants to be left alone when something breaks may well want to be switched off
at dawn: one is about failure, the other about a schedule, and a device wired to a
contactor can reasonably want opposite things from them.

**The same safe state also governs the two ends of the process**, through
:class:`DeviceGuard`: asserted before the first cycle and applied again on the way out.
The startup half is the one that has to exist, because the exit half cannot run after a
SIGKILL, an OOM kill or a power cut.
"""

__author__ = "Gavin Lucas"
__copyright__ = "Copyright (C) 2025 Gavin Lucas"
__license__ = "MIT"

import atexit
import logging
import math
from dataclasses import dataclass

from toinflux.controls import (
    parameter_devices,
    BUILT_IN_SAFE_STATES,
    safe_state_problem,
    SAFE_STATE_ENERGISED,
    SAFE_STATE_LEAVE_UNCHANGED,
    SAFE_STATE_UNENERGISED,
)
from toinflux.exceptions import ConfigError
from toinflux.general import render_external, render_values
from toinflux.controls import rule_names, section
from toinflux.rules import RuleEvaluationError, parse_rule
from toinflux.schedule import is_inside, parse_active_period, require_aware

#: What a falling edge or a failure does to the devices, when the answer is not "nothing".
UNENERGISED = SAFE_STATE_UNENERGISED
ENERGISED = SAFE_STATE_ENERGISED
LEAVE_UNCHANGED = SAFE_STATE_LEAVE_UNCHANGED


@dataclass(frozen=True)
class Decision:
    """What a control should do this cycle.

    Attributes:
        actuating (bool): whether the loop should run and command a stage.
        reason (str or None): why not, when not - named so an operator reading the journal
            knows which of the three conditions closed rather than only that one did.
        edge (str or None): ``"opened"`` or ``"closed"`` where this cycle changed the
            answer, None where it did not. A control spends almost every cycle unchanged,
            so acting on the level rather than the edge would re-command the devices
            continuously.
        apply (str or None): the state to put the devices in, set only on a closing edge.
    """

    actuating: bool
    reason: "str | None" = None
    edge: "str | None" = None
    apply: "str | None" = None


class Gate:
    """Tracks whether a control is acting, and reports the moments that change.

    Holds one bit of state between cycles - whether it was acting last time - because an
    edge cannot be computed from the present alone.
    """

    def __init__(self, document):
        """Build a gate from a validated control document.

        Args:
            document (dict): the control document

        Raises:
            ConfigError: where the period, the safe states, or the ``acting.when`` or
                ``acting.period.also_when`` rule are unusable
        """
        self.enabled = document.get("enabled", True)
        if not isinstance(self.enabled, bool):
            raise ConfigError(f"enabled must be true or false, got {self.enabled!r}")
        self.period = parse_active_period(document)
        acting = section(document, "acting")
        self.safe_state = acting.get("safe_state", UNENERGISED)
        # The validator's own rule, not a second copy of it: a number is a state a driven
        # device can be left in, and this used to refuse one that `validate_control` had
        # just accepted.
        problem = safe_state_problem("acting.safe_state", self.safe_state)
        if problem:
            raise ConfigError(problem)
        names = rule_names(document)
        text = acting.get("when")
        self._enable_when = None if text is None else parse_rule(str(text), allowed_names=names)
        # Inside the active period because it widens that window, so a control with no period
        # has none: the store refuses `acting.period` without `from` and `to`.
        widen = section(acting, "period").get("also_when")
        self._also_when = None if widen is None else parse_rule(str(widen), allowed_names=names)
        #: Whether the last assessment found the control acting only because `also_when` held,
        #: so the loop can say why it started acting outside its window.
        self.extended = False
        # None rather than False, so the first cycle is not read as an edge. A control
        # starting up has not *become* inactive, and commanding the safe state because of a
        # transition that did not happen would be indistinguishable from one that did.
        self._acting = None

    def decide(self, bindings, moment):  # noqa: DOC502
        """Return what this cycle should do, and whether that is a change.

        Args:
            bindings (dict or callable): name -> value for the rules, or a callable
                returning one. A callable is resolved only if the rule is reached, which is
                what makes the check order pay: gathering a control's inputs means reading
                InfluxDB and possibly the device itself, and a control that is switched off
                or outside its window should not pay for a sensor read to be told so.
            moment (datetime.datetime): an aware moment, for the active period

        Returns:
            Decision: the answer for this cycle

        Raises:
            RuleEvaluationError: where ``acting.when``, or ``acting.period.also_when`` outside
                the window, could not be evaluated this cycle, or produced something that is
                not an answer
            ConfigError: where the moment is naive
        """
        # Checked here rather than only inside `is_inside`, which is where it used to live:
        # that is reached only for a control that is enabled *and* declares an active period,
        # so a disabled control or one without a period accepted a naive moment and the
        # docstring above promised otherwise without qualification. A contract that holds
        # only on some paths is worse than one that is not claimed, because the caller who
        # relies on it is the one who does not test it.
        require_aware(moment)
        acting, reason = self._assess(bindings, moment)
        was = self._acting
        if was is None or was == acting:
            self._acting = acting
            return Decision(actuating=acting, reason=reason)
        if acting:
            self._acting = acting
            return Decision(actuating=True, edge="opened")
        # **A closing edge is not consumed here.** It carries a command, and the caller has
        # not run it yet. Recording the edge as spent before it has been applied meant a
        # command that raised was never retried: the next cycle saw no change, so no edge
        # and no actuation, and the loop slept with the devices still energised until the
        # window reopened - eighteen hours for the motivating case. The fail-safe does not
        # cover it either, because it applies `safe_state` rather than the `end_state` that
        # just failed, and the supervisor's own safe-state pass only runs on death or stop,
        # never for a control that is alive and beating.
        return Decision(actuating=False, reason=reason, edge="closed", apply=self.closing_state())

    def closed(self) -> None:
        """Record that a closing edge's command has been applied.

        Called by the loop once the devices are in their end state, so that a failure to
        put them there re-delivers the edge on the next cycle instead of stranding them.
        Idempotent: a second call while already closed changes nothing.
        """
        self._acting = False

    def failed(self) -> None:
        """Record that a cycle failed and the devices were put in their safe state.

        The devices are no longer in whatever state the gate last decided, so the gate is
        marked as acting: the next cycle that is not acting is then a closing edge, and
        applies the closing state rather than leaving the devices in their safe state through
        time the control should be idle. A next cycle that is acting needs nothing further:
        the loop commands the devices itself.
        """
        self._acting = True

    def _assess(self, bindings, moment):
        """Return whether the three conditions all hold, and which one did not.

        Checked in the order an operator would: a control switched off is not asked about
        the clock, and a control outside its window is not asked about the weather, so the
        reason names the outermost reason rather than an inner one that happens to be true
        as well.

        Args:
            bindings (dict or callable): name -> value for the rules, or a callable
                returning one, resolved only if the rule is reached
            moment (datetime.datetime): an aware moment

        Returns:
            tuple: ``(acting, reason)``, the reason None when acting
        """
        self.extended = False
        if not self.enabled:
            return False, "the control is disabled"
        if not is_inside(self.period, moment):
            # Read only here, outside the window: inside it the answer would change nothing, and
            # a control should not pay for a sensor read to be told what the clock already says.
            if self._also_when is None or not _holds(self._also_when, _resolve(bindings), "acting.period.also_when"):
                return False, "outside the active period"
            self.extended = True
        if self._enable_when is not None and not _holds(self._enable_when, _resolve(bindings)):
            # Quoted: the rule text is whatever the control document says, and this reason
            # reaches a log line and an operator's screen.
            return False, f"acting.when is false: {self._enable_when.source!r}"
        return True, None

    def would_act(self, bindings, moment):  # noqa: DOC502
        """Return whether the control would act at a moment, remembering nothing.

        For a planner asking about moments ahead: no edge is reported or consumed, and
        :attr:`extended` is left as the last real cycle set it.

        Args:
            bindings (dict): name -> value for the rules, as they are expected to be then
            moment (datetime.datetime): an aware moment, for the active period

        Returns:
            bool: whether it would act

        Raises:
            RuleEvaluationError: where ``acting.when`` or ``acting.period.also_when`` could
                not be evaluated with those bindings
            ConfigError: where the moment is naive
        """
        require_aware(moment)
        extended = self.extended
        try:
            return self._assess(bindings, moment)[0]
        finally:
            self.extended = extended

    def starting_state(self, moment):  # noqa: DOC502
        """Return the state this control's devices should be in as it starts.

        Normally ``safe_state``: a process that has just started has devices in an unknown
        condition, and the point of asserting anything at all is to clear whatever a crash
        or a power cut left behind before reading a single sensor.

        **Except where the control is already outside its active period**, which is a
        different situation wearing the same clothes. ``safe_state`` answers "something is
        wrong, or nothing is known yet"; ``end_state`` answers "the control is deliberately
        not acting", and the operator has declared it for exactly this. A control that starts
        outside its window is the second.

        It mattered not at all while ``unenergised`` was the only state either could hold -
        off and off - and it matters immediately now that ``energised`` exists: a pump with
        ``acting.safe_state: energised`` and a window of 23:30 to 05:25, restarted at noon, ran all
        afternoon in the failure state during what was normal scheduled downtime, and nothing
        would have corrected it until the window opened that night and closed the next
        morning. The gate does not report a closing edge for it either, and correctly so: the
        control did not *become* inactive, it started that way.

        ``acting.when`` and ``acting.period.also_when`` deliberately do not participate, so a
        control restarted outside its window starts in its end state even where ``also_when``
        holds, and acts from its first cycle once that rule is read. Answering either needs a
        sensor read, and the whole point of the startup assertion is that it happens before
        anything is read; the active period needs only the clock, so it costs nothing to get
        right.

        Args:
            moment (datetime.datetime): an aware moment, for the active period

        Returns:
            str or float: one of the built-in safe states, or the value to set - a driven
            device may be left at a number, so this is not always a name

        Raises:
            ConfigError: where the moment is naive
        """
        require_aware(moment)
        if self.period is not None and not is_inside(self.period, moment):
            return self.period.end_state
        return self.safe_state

    def closing_state(self):
        """Return the state the devices take when the control stops acting.

        The active period's ``end_state`` where there is a period, and ``safe_state``
        otherwise. A control with no period has no "end of the window", so a falling edge
        from ``acting.when`` is the nearest thing it has to failing.

        Returns:
            str: one of the built-in safe states
        """
        return self.period.end_state if self.period is not None else self.safe_state


def static_full_scale(parameter):
    """Return what "all of it" is for a parameter, where that is knowable without asking.

    A percentage is bounded by its own name: `brightness_pct` runs 0 to 100 wherever it is
    implemented, and nothing has to be reachable to know it. A colour temperature is not -
    its range is a property of the bulb - so this answers None and the bound stays where it
    belongs, at the far end.

    The same split the device checks already make: whether a source drives brightness at all
    is a fact about the code, while whether a particular lamp is dimmable is a question for
    the bridge.

    Args:
        parameter (str or None): the parameter a device is driven by, or None if switched

    Returns:
        float or None: the top of the range, or None where only the device knows
    """
    return 100 if isinstance(parameter, str) and parameter.endswith("_pct") else None


def _full(device, parameter):
    """Return what ``energised`` means for a device driven by ``parameter``.

    Full scale, which is only a thing a percentage has. A colour temperature has no "all of
    it" - 100 kelvin is not a bright light, it is a nonsense - so rather than send something
    plausible-looking this refuses and says to give the value outright. The percentage case is
    the one the option was asked for, and the other is reachable by writing the number.

    Args:
        device (str): the control's name for it, for the message
        parameter (str): the parameter it is driven by

    Returns:
        float: the value meaning fully on

    Raises:
        ConfigError: where the parameter has no full scale
    """
    full = static_full_scale(parameter)
    if full is not None:
        return full
    raise ConfigError(
        f"{ENERGISED!r} has no meaning for device {device!r}, which is driven by {parameter!r} "
        f"rather than a percentage - give the value to set instead"
    )


def _resolve(bindings):
    """Return the bindings, calling for them where the caller deferred the cost.

    Args:
        bindings (dict or callable): the bindings, or something that produces them

    Returns:
        dict: name -> value
    """
    return bindings() if callable(bindings) else bindings


def _holds(rule, bindings, where="acting.when"):
    """Whether a gate rule is true this cycle.

    The value has to be checked before it is read as a truth, and the direction of the
    failure is why. `not nan` is False, so a gate evaluating to nan would read as **true**
    and let the control actuate - a safety gate answering "yes" because its answer could not
    be computed. The rule language produces nan from finite input, so this is reachable.

    Raised rather than treated as false, because "the gate says no" and "the gate could not
    be evaluated" want different responses from the caller: one is a normal closing edge,
    the other is a cycle that failed.

    Args:
        rule (Rule): the parsed gate rule
        bindings (dict): name -> value
        where (str): the rule's slot, for the message

    Returns:
        bool: whether the gate is open

    Raises:
        RuleEvaluationError: where the rule produced something that is not a finite number
    """
    try:
        value = rule.evaluate(bindings)
    except RuleEvaluationError as exc:
        # Named, because the evaluator's own message says where in the rule and not which
        # rule: "division by zero at offset 8" leaves a control with two gates ambiguous.
        raise RuleEvaluationError(f"{where} could not be evaluated: {render_external(exc)}") from exc
    if isinstance(value, bool):
        return value
    if not isinstance(value, (int, float)) or not math.isfinite(value):
        raise RuleEvaluationError(f"{where} evaluated to {value!r}, which is not an answer to act on")
    return bool(value)


def commands_for(state, devices):
    """Return what to command each device to reach a safe or end state.

    **The devices section, not a list of names**, because what a state means depends on how
    each device is driven: `unenergised` is False for a switch and 0 for a dimmer, and a
    number is that value for a dimmer and "on above zero" for a switch. A caller holding only
    names cannot tell them apart.

    ``unenergised`` and ``energised`` name every device explicitly rather than meaning
    "stage 0" or "the top stage". A control whose lowest stage was mis-declared - or which
    has no zero stage at all - would otherwise energise something while trying to make
    itself safe, and the failure would be invisible until the day it mattered.

    ``energised`` exists because the device is not necessarily a heater: for a pump whose
    stopping lets a boiler overheat, or a valve held open by power, off is the dangerous
    state. It stays opt-in, and ``unenergised`` stays the default.

    ``leave_unchanged`` returns None rather than an empty mapping. Those are different
    instructions, and a caller that treated an empty mapping as "nothing to do" would be
    right by accident: this says "do not touch these devices", which is also what the
    startup assertion must not override.

    A number is a state too, in the driven device's own units - 40 for a lamp is 40% - and
    for a switched device in the same control it means on above zero and off at zero.

    Args:
        state (str or float): one of the built-in safe states, or a value to set
        devices (dict or iterable): the control's devices section; a bare iterable of names
            is read as every device being switched

    Returns:
        dict or None: device -> the state to command, or None to touch nothing

    Raises:
        ConfigError: where the state is not one of the built-in names or a usable value
    """
    if state == LEAVE_UNCHANGED:
        return None
    driven = parameter_devices(devices) if isinstance(devices, dict) else {}
    names = tuple(devices)
    if isinstance(state, (int, float)) and not isinstance(state, bool):
        if not math.isfinite(state) or state < 0:
            raise ConfigError(f"a safe state given as a value must be a finite number of at least zero, got {state!r}")
        return {name: state if name in driven else state > 0 for name in names}
    if state not in (UNENERGISED, ENERGISED):
        raise ConfigError(
            f"{state!r} is not a safe state this knows: expected one of "
            f"{render_values(BUILT_IN_SAFE_STATES)}, or a value to set"
        )
    if state == UNENERGISED:
        # Zero reaches the far end as an explicit "off" rather than a dimmest setting, so
        # unenergised means the same thing to both kinds of device.
        return {name: 0 if name in driven else False for name in names}
    return {name: _full(name, driven[name]) if name in driven else True for name in names}


class DeviceGuard:
    """Puts a control's devices in a known state when its process starts and when it ends.

    Two halves of one promise, and the startup half is the one that has to exist. The
    exit half is best effort: an atexit handler does not run on SIGKILL, an OOM kill or a
    power cut, so a control that only tidied up on the way out would leave heaters running
    after any of those until somebody noticed. Asserting the safe state on the way *in*
    closes all three at once, because a process that died without cleaning up is a process
    that is about to be restarted.

    ``leave_unchanged`` opts out of both halves, which is the point of it being opt-in: it
    means "this device's state is not mine to reset", and a control that said so at 03:00
    did not mean something different at startup.
    """

    def __init__(self, name, safe_state, devices, command):  # noqa: DOC502
        """Prepare a guard and register its exit handler.

        Registered here rather than after a successful start, so that a failure between
        construction and the first cycle still reaches the safe state on the way out.

        Args:
            name (str): the control's name, for the log lines
            safe_state (str or float): one of the built-in safe states, or the value to leave
                the devices at - a driven device has more than two states to be left in
            devices (dict or iterable): the control's `devices` section, device name to its
                declaration. An iterable of names still works and is what a caller with no
                driven devices may have, but only the section says which devices are driven
                by a parameter, and `commands_for` needs that to know what a state means for
                each of them
            command (callable): applied to a device -> state mapping; whatever it raises
                is what the caller sees

        Raises:
            ConfigError: where the safe state is neither a built-in name nor a usable value
        """
        self.name = name
        self.safe_state = safe_state
        # Kept as the section rather than a list of names: `commands_for` needs to know which
        # devices are driven by a parameter, and names alone cannot say.
        self.devices = devices if isinstance(devices, dict) else tuple(devices)
        self._command = command
        # Computed now rather than at exit: an unknown state should stop the control
        # starting, not surface as a failure on the one path that cannot do anything
        # about it.
        self._commands = commands_for(safe_state, self.devices)
        self._stopped = False
        atexit.register(self._at_exit)

    def assert_starting_state(self, state=None) -> None:  # noqa: DOC502
        """Command the devices into the state this control starts in, before the loop runs.

        The state is the caller's to choose because only the gate knows whether the control
        is inside its active period - see :meth:`Gate.starting_state`. The exit half is not
        parameterised and stays on ``safe_state``: a process that is ending leaves nothing
        behind to supervise the devices, which is what a safe state is for, whatever the
        clock happens to say as it goes.

        Args:
            state (str or float or None): the state to assert - a built-in name, or the value
                to set, since a driven device may be left at a number. None means this
                guard's own safe state

        Raises:
            Exception: whatever ``command`` raises, unwrapped - a device that is missing
                and a bridge that is unreachable want different responses, and the caller
                is the one that can tell them apart.
            ConfigError: where the state is not one of the built-in names
        """
        chosen = self.safe_state if state is None else state
        commands = commands_for(chosen, self.devices)
        if commands is None:
            # INFO, not WARNING. `leave_unchanged` is what the operator asked for, and for
            # the case it exists to serve - a light that should not go out because a server
            # rebooted - there is no safety question at all. The consequence is real and
            # belongs where somebody reads it while choosing, which is CONTROLS.md at the
            # point the option is configured; shouting it at every service start for the
            # lifetime of a correct configuration is the noise that teaches people to skim
            # warnings, and buys a one-time mistake only if they happen to be watching.
            logging.info(
                "Control %r starts with %r, so its devices keep whatever state they "
                "were left in, including after a crash or a power cut",
                self.name,
                chosen,
            )
            return
        logging.info("Control %r asserting %r on %s", self.name, chosen, self._device_list())
        self._command(commands)

    def stop(self, reason) -> None:
        """Put the devices in the safe state on the way out, once.

        Once, because a second command after the normal shutdown path has already run
        would fail against a torn-down connection and log as though the safe state had not
        been applied, which is the opposite of what happened.

        Args:
            reason (str): why the control is stopping, for the log line
        """
        if self._stopped:
            return
        self._stopped = True
        # Nothing left for the exit handler to do, and an entry that has already run is an
        # entry that outlives its guard: a control reloaded in a long-lived process would
        # otherwise leave one registered per document it has ever had.
        atexit.unregister(self._at_exit)
        if self._commands is None:
            return
        logging.info("Control %r applying %r on %s: %r", self.name, self.safe_state, self._device_list(), reason)
        try:
            self._command(self._commands)
        except Exception as exc:  # noqa: BLE001 - nothing above this can handle it
            # Caught rather than raised because this is the last thing the process does:
            # an exception here becomes a traceback printed by atexit and nothing else.
            # Logged with the underlying error because a device left energised after a
            # shutdown is exactly the failure somebody will be looking for.
            #
            # %r rather than %s, unlike a raised message: nothing carries the exception's
            # class here. A raise has `from exc` and the chain says what type it was, so
            # repeating it in the text is noise; a swallowed one has only this line, and
            # "the bridge did not answer" reads identically whether it was a connection
            # failure worth retrying or a configuration fault that will never come right.
            logging.error("Control %r could not apply %r on exit: %r", self.name, self.safe_state, exc)

    def _device_list(self):
        """Return the device names for a log line, each quoted.

        Quoted per name rather than joined raw: a device name comes from a control document
        an MCP client can write, and nothing constrains it to a single line. A name carrying
        a newline would otherwise write its own entry in the journal, which is how a log
        stops being evidence.

        Returns:
            str: the quoted names, comma-separated, or a word for the empty case
        """
        return ", ".join(repr(device) for device in self.devices) or "nothing"

    def close(self) -> None:
        """Drop the exit handler without applying anything.

        For a guard that has been replaced rather than stopped: the devices are now some
        other guard's business, and an abandoned one would still command them at exit.
        """
        self._stopped = True
        atexit.unregister(self._at_exit)

    def _at_exit(self) -> None:
        """Apply the safe state if nothing else already has."""
        self.stop("the process is exiting")
