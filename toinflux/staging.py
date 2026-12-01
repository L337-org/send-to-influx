"""Turning a control's demand into device states over one cycle window.

A control's actuators are switches, not dials: two heaters on smart plugs give a ladder of
discrete levels. The PID asks for a number somewhere between two rungs, and this decides
what the devices actually do about it.

**Stage selection plus time-proportioning between adjacent stages.** Find the two rungs
bracketing the demand and split the window between them, so a demand of 1237 against rungs
at 750 and 1500 spends 65% of the window at 1500 and 35% at 750.

Neither half works alone. Selecting a single rung quantises the demand onto 750, which
winds the integral up until it jumps to 1500, overshoots, and oscillates. Time-proportioning
one element between off and full switches far more often for the same average.

Nothing here reads a clock or touches a device. It answers "what should happen during the
next window", and the loop that owns the clock carries it out - which is what lets the
awkward cases (a two-hour hold, a daylight-saving boundary) be tested against an injected
time rather than waited for.
"""

__author__ = "Gavin Lucas"
__copyright__ = "Copyright (C) 2025 Gavin Lucas"
__license__ = "MIT"

import math
from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType

from toinflux.exceptions import ConfigError
from toinflux.rules import RuleEvaluationError


@dataclass(frozen=True)
class Stage:
    """One rung of the ladder: a level, and what every device does to reach it.

    Attributes:
        level (float): the magnitude on the operator's chosen scale, not in watts.
        declared (int): the stage's position in the document, which breaks ties between
            equal levels - the operator writes the one that should do the steady-state work
            first.
        states (Mapping): device name -> the state to command, covering every device the
            control owns. A read-only view: ``frozen=True`` stops the attribute being
            rebound and does nothing about the dict behind it, so without this one cycle's
            plan could be edited by another's.
    """

    level: float
    declared: int
    states: Mapping


def build_ladder(stages):
    """Return a control's stages ordered as a ladder.

    Sorted by declared level, because "the next stage up" is a question about magnitude and
    the document's order is the operator's, not the controller's.

    Equal levels are kept in declaration order rather than merged or refused. Two rungs can
    genuinely reach the same level by different means - "far heater on" and "near heater on"
    are both 750 - and they are not interchangeable: one sits next to the temperature sensor.
    Declaring the far one first is how the operator says which should do the steady-state
    work, so that order is preserved and used.

    Args:
        stages (list): the ``output.stages`` list, already structurally validated by the
            control store: every entry has a numeric ``level`` and a ``set`` covering every
            device.

    Returns:
        tuple: Stage, ordered by level then declaration

    Raises:
        ConfigError: where the ladder is empty
    """
    if not stages:
        raise ConfigError("a control's output.stages is empty: there is no ladder to work with")
    rungs = [
        Stage(
            level=_finite_level(stage["level"], index),
            declared=index,
            states=MappingProxyType(dict(stage["set"])),
        )
        for index, stage in enumerate(stages)
    ]
    return tuple(sorted(rungs, key=lambda rung: (rung.level, rung.declared)))


def _finite_level(level, index):
    """Return a stage's level as a float, refusing one that cannot be ordered.

    The control store rejects a non-finite level too, so this is the second line rather than
    the first. It is here because the consequence is silent: nan compares False against
    everything, so a ladder containing one is not sorted and a demand does not bracket
    within it - the control simply picks the wrong rung, for ever, with nothing logged.

    Args:
        level (object): the level as the document gave it
        index (int): the stage's position, for the message

    Returns:
        float: the level

    Raises:
        ConfigError: where the level is not a finite number
    """
    if isinstance(level, bool) or not isinstance(level, (int, float)) or not math.isfinite(level):
        raise ConfigError(f"output.stages[{index}].level must be a finite number (got {level!r})")
    return float(level)


def bracket(ladder, demand):
    """Return the two rungs a demand sits between.

    Both are the same rung where the demand is at or beyond an end of the ladder, which is
    the honest answer: a demand of 2000 against a ladder topping out at 1500 cannot be met,
    and the caller spends the whole window at 1500 rather than pretending otherwise.

    Where several rungs share the level being landed on, the earliest declared wins, which is
    what ``build_ladder`` ordered them for - at the top of the ladder too, so the stage a level
    lands on does not change when a cap makes its level the top.

    Args:
        ladder (tuple): Stage in ladder order
        demand (float): the level the controller is asking for

    Returns:
        tuple: ``(lower, upper)`` Stage, equal at either end of the ladder
    """
    if demand <= ladder[0].level:
        return ladder[0], ladder[0]
    if demand >= ladder[-1].level:
        top = next(rung for rung in ladder if rung.level == ladder[-1].level)
        return top, top
    lower = ladder[0]
    for rung in ladder:
        # An exact landing collapses, like either end of the ladder does. Returning the next
        # rung up with a zero share happens to work, because a dwell of no length is dropped
        # downstream - but then this function is only correct while that filter exists, and
        # a caller reading "the rungs a demand sits between" gets two rungs for a demand
        # that sits on one.
        if rung.level == demand:
            return rung, rung
        if rung.level > demand:
            return lower, rung
        # Only advance past a level once it is genuinely below the demand, so the first of
        # several equal-level rungs is the one a demand lands on.
        if rung.level > lower.level:
            lower = rung
    return lower, ladder[-1]


def cap_ladder(ladder, max_level):
    """Return the ladder with every rung above a cap removed.

    The cap applies to the **ladder**, not to the demand, and the difference is the point of
    having it. Capping the demand at 1000 would still time-proportion between rungs at 750
    and 1500, so the actuator would spend part of every window at 1500 and average 1000 -
    fine if the cap expresses a preference, wrong if it expresses a limit. It expresses a
    limit: the rule behind it is house load or grid carbon, and neither is satisfied by
    breaching the figure briefly and often.

    Where no rung is at or below the cap, the lowest is kept. An empty ladder has nothing to
    command, and the lowest rung is the least the control can do rather than a breach.

    Args:
        ladder (tuple): Stage in ladder order
        max_level (float or None): the cap, or None for no cap

    Returns:
        tuple: Stage, never empty

    Raises:
        RuleEvaluationError: where the cap is not a finite number, which is a cycle that
            cannot produce a plan rather than a document that must be fixed
    """
    if max_level is None:
        return ladder
    # A cap comes from evaluating a rule, and the rule language can produce a non-finite
    # number: `1e400` is inf and `1e400 - 1e400` is nan. A nan compares False against every
    # rung, so it would silently collapse the ladder to its lowest - fail-safe by accident,
    # and indistinguishable from a cap that genuinely forbids everything.
    if isinstance(max_level, bool) or not isinstance(max_level, (int, float)) or not math.isfinite(max_level):
        # RuleEvaluationError, not ConfigError: this is a cap that came out of evaluating a
        # rule, so it is this cycle that failed rather than the document. The same rule may
        # well produce a usable number next cycle, and a control that stopped for ever over
        # one evaluation would be the wrong answer - the distinction this work set for
        # RuleSyntaxError against RuleEvaluationError, applied to the value rather than the
        # expression.
        raise RuleEvaluationError(f"output.max_level evaluated to {max_level!r}, which is not a level to cap at")
    allowed = tuple(rung for rung in ladder if rung.level <= max_level)
    return allowed or ladder[:1]


@dataclass(frozen=True)
class Dwell:
    """One stretch of a cycle window spent at one rung.

    Attributes:
        stage (Stage): what the devices do for this stretch.
        seconds (float): how long it lasts.
        level (float or None): the level this stretch stands for, as planned: the rung's own
            where the window is time-proportioned between rungs, and where driven devices carry
            the level, the one their values were read off the curve at. None for a dwell built
            without a plan, whose level is then read back from its states.
    """

    stage: Stage
    seconds: float
    level: "float | None" = None


def interpolated(lower, upper, demand, driven):
    """Return the value each driven device takes for a demand between two rungs.

    A switched device has no middle setting, which is why the window is time-proportioned:
    the average over the window comes out at the demand. A driven one *does* have a middle
    setting, so proportioning it would be flicker rather than control - it takes the value
    the ladder describes at that demand, and holds it for the whole window.

    So the ladder is a transfer curve for these devices rather than a set of rungs to
    alternate between, and one control can hold both kinds: each device is driven by the
    method its own hardware supports, off the same demand.

    Args:
        lower (Stage): the rung below, or the landing rung where the demand sits on one
        upper (Stage): the rung above, equal to ``lower`` at either end of the ladder
        demand (float): the level the controller is asking for
        driven (dict): device name -> its parameter, for devices set to a value

    Returns:
        dict: device name -> the value to command, empty where nothing is driven
    """
    if not driven:
        return {}
    span = upper.level - lower.level
    # Landing exactly on a rung, or beyond either end: no interpolation to do, and a zero
    # span would divide by nothing.
    share = 0.0 if span == 0 else (demand - lower.level) / span
    values = {}
    for device in driven:
        low = lower.states.get(device)
        high = upper.states.get(device)
        if not isinstance(low, (int, float)) or not isinstance(high, (int, float)):
            # Reported by the validator, which refuses a rung that omits a device or gives
            # it the wrong type. Guessing a value here would command a lamp off the strength
            # of a document already known to be wrong.
            continue
        values[device] = low + (high - low) * share
    return values


def first_at_each_level(ladder):
    """Return the ladder with only the earliest declared stage at each level.

    The stages a level commands, as :func:`bracket` lands on them, which a planner choosing
    among levels must work from: offered a later stage at a shared level, it would cost and
    predict one no level runs, and a mix with it would hide the mix a level between the levels
    either side does run. The exception is a cycle in which the earliest would switch a device
    still inside its minimum, where :func:`reachable_ladder` drops it and a later one at that
    level runs instead; a plan steps whole steps ahead of that and cannot know it.

    Args:
        ladder (tuple): Stage, from :func:`build_ladder`

    Returns:
        tuple: Stage, in ladder order
    """
    return tuple(stage for index, stage in enumerate(ladder) if index == 0 or stage.level != ladder[index - 1].level)


def reachable_ladder(ladder, frozen, states):
    """Return the rungs a control may move to while some devices must not change.

    A frozen device pins every rung that would move it: if the far heater may not switch
    yet, the only rungs available are the ones that leave it where it is. The demand is then
    bracketed within what is left, so the control does the best it can rather than switching
    a device it has promised not to.

    **Where no rung matches, the whole ladder is returned.** That happens when the devices
    are in a combination the ladder does not describe - after a safe state, on a document
    with no all-off rung - and there is then no such thing as "keeping them where they are".
    The minimum is a promise about wear, not a safety interlock; the safe state is the safety
    mechanism, and refusing to actuate at all here would turn a wear heuristic into an outage.

    Args:
        ladder (tuple): Stage in ladder order
        frozen (frozenset): device names that must keep the state they are in
        states (dict): device name to the state it is currently in

    Returns:
        tuple: the rungs that may be commanded, in ladder order
    """
    if not frozen:
        return ladder
    available = tuple(
        rung
        for rung in ladder
        # `in states` rather than a default: a frozen device nobody has a state for cannot
        # pin anything, and treating it as False would pin every rung that switches it on.
        if all(rung.states.get(device) == states[device] for device in frozen if device in states)
    )
    return available or ladder


def _holding(stage, values):
    """Return a rung with the driven devices set to the values they hold all window.

    Args:
        stage (Stage): the rung as declared
        values (dict): device name -> the value to hold

    Returns:
        Stage: the rung as it should be commanded
    """
    if not values:
        return stage
    return Stage(level=stage.level, declared=stage.declared, states=MappingProxyType({**stage.states, **values}))


def plan_window(ladder, demand, cycle_seconds, min_transition_for, driven=None, curve=None):
    """Return how a cycle window is split between rungs to average out at a demand.

    One dwell where the demand sits on a rung or beyond an end of the ladder; two where it
    falls between, in the proportion that makes the window average the demand.

    **A dwell shorter than a transitioning device can honour collapses the window onto one
    rung.** Commanding a heater on for forty seconds when it needs five minutes between
    changes is not a shorter burst of heat - it is a command the device ignores, or obeys at
    a cost the operator asked it not to pay. The nearer rung is chosen, so the error is the
    smaller one available.

    The minimum consulted is the longest among the devices that actually *change* between
    the two rungs. A device holding the same state across both is not transitioning, so its
    own minimum has nothing to say about this window - which is the same rule as "a stage
    change that leaves one heater untouched must not restart that heater's clock", applied
    a window earlier.

    Args:
        ladder (tuple): Stage in ladder order, already capped
        demand (float): the level the controller is asking for
        cycle_seconds (float): the window to fill
        min_transition_for (callable): device name -> its minimum transition in seconds
        driven (dict or None): device name -> its parameter, for devices set to a value
            rather than switched. Those take the ladder's value *at* the demand and hold it
            for the whole window, so they neither proportion the window nor constrain how it
            is split - a dimmer has a middle setting, which is the whole reason it does not
            need one made out of time.
        curve (tuple or None): the ladder a driven device's value is read off, before any
            freeze narrowed it. The ladder itself when None

    Returns:
        tuple: Dwell, in the order they should be commanded, lower rung first

    Raises:
        ConfigError: where the cycle window is not a positive number of seconds
        RuleEvaluationError: where the demand is not a finite number, which is a cycle that
            cannot produce a plan rather than a control that must stop
    """
    if (
        not isinstance(cycle_seconds, (int, float))
        or isinstance(cycle_seconds, bool)
        # isfinite before the comparison: nan <= 0 is False, so a nan window would pass a
        # bare sign check and then divide a window that is not a length. Same trap the
        # durations in toinflux.inputs had.
        or not math.isfinite(cycle_seconds)
        or cycle_seconds <= 0
    ):
        raise ConfigError(f"output.cycle_seconds must be a positive number of seconds (got {cycle_seconds!r})")
    if isinstance(demand, bool) or not isinstance(demand, (int, float)) or not math.isfinite(demand):
        # Not a plan this cycle, so the caller falls safe rather than acting. A nan reaching
        # here did not do nothing: every comparison against it is False, so it fell through
        # bracket() to the top of the ladder and commanded a full window at maximum - the
        # heaters full on because of arithmetic nobody could see.
        raise RuleEvaluationError(f"a control's demand came out as {demand!r}, which is not a level to hold")
    lower, upper = bracket(ladder, demand)
    # **The driven value comes off the whole curve, not the reachable part of it.** Freezing a
    # device says which rungs may be *switched to*; it says nothing about the number a driven
    # device should hold, because that device is not the one being protected. Interpolating on
    # the censored ladder let one device's transition minimum drag another to an end of its
    # range - a heater frozen off pinned the lamp to 0 and frozen on pinned it to 100, when at
    # half demand it should have been at half brightness either way.
    #
    # A cap is different and is already folded into `curve` by the caller: that is a standing
    # instruction about how hard the control may drive, so it does bound the driven value.
    lower_curve, upper_curve = bracket(curve, demand) if curve else (lower, upper)
    held = interpolated(lower_curve, upper_curve, demand, driven or {})
    # **What each dwell stands for is decided here, where it is known.** Recovering it later
    # from the states alone meant searching the whole curve for a stretch they fit, and a curve
    # that doubles back - a lamp that brightens and then dims, two lamps crossfading - fits in
    # more than one place: a crossfade asked for 1043 recorded 181.
    if lower is upper:
        stage = _holding(lower, held)
        return (
            Dwell(stage=stage, seconds=float(cycle_seconds), level=dwell_level(stage, curve or ladder, driven, demand)),
        )
    share = (demand - lower.level) / (upper.level - lower.level)
    upper_seconds = float(cycle_seconds) * share
    lower_seconds = float(cycle_seconds) - upper_seconds
    minimum = _minimum_transition(lower, upper, min_transition_for, driven or {})
    if lower_seconds < minimum or upper_seconds < minimum:
        nearer = upper if share >= 0.5 else lower
        # The rung, not the demand: the switched devices are what this collapse gives up, and
        # the gap between the two is how the record shows it.
        return (Dwell(stage=_holding(nearer, held), seconds=float(cycle_seconds), level=nearer.level),)
    # Both stretches have length: bracket() collapses an exact landing, so the demand is
    # strictly between these two rungs and the share is strictly between 0 and 1. A zero
    # dwell would be a state change that immediately reverses.
    at_lower, at_upper = _holding(lower, held), _holding(upper, held)
    # **Both rungs commanding the same thing is one rung.** It happens whenever every device
    # that differs between them is driven rather than switched: the driven ones hold one
    # interpolated value across the window, so splitting it issues the identical command
    # twice, logs it twice, and buys nothing. A lamp on its own is exactly that case.
    if dict(at_lower.states) == dict(at_upper.states):
        return (
            Dwell(
                stage=at_lower,
                seconds=float(cycle_seconds),
                level=dwell_level(at_lower, curve or ladder, driven, demand),
            ),
        )
    return (
        Dwell(stage=at_lower, seconds=lower_seconds, level=lower.level),
        Dwell(stage=at_upper, seconds=upper_seconds, level=upper.level),
    )


@dataclass(frozen=True)
class DeviceWindow:
    """What one device was commanded to over a cycle window.

    Attributes:
        seconds (float): the window's length.
        on_seconds (float or None): for a switched device, how long it was commanded on;
            None for a driven one.
        value (float or None): for a driven device, the value it was commanded to, averaged
            over the window; None for a switched one.
        changes (int): commands in the window that changed its state from the one before,
            counting the first against what it was last commanded to.
    """

    seconds: float
    on_seconds: "float | None"
    value: "float | None"
    changes: int


def device_windows(plan, before, driven):
    """Return what each device was commanded to over a window, device by device.

    **The detail `delivered` folds away.** One level says how much the ladder gave; tuning the
    ladder is a question about which device gave it - the heater beside the sensor or the one
    across the room - how often each switched, and whether a minimum kept one where it was.

    Args:
        plan (tuple): Dwell, as commanded
        before (dict): device name -> the state it was last commanded to, before this window
        driven (dict): device name -> its parameter, for devices set to a value

    Returns:
        dict: device name -> DeviceWindow, for every device the plan commands a usable state
    """
    total = float(sum(dwell.seconds for dwell in plan))
    devices = sorted({device for dwell in plan for device in dwell.stage.states})
    windows = {}
    for device in devices:
        states = [(dwell.stage.states.get(device), dwell.seconds) for dwell in plan]
        if device in driven:
            usable = all(isinstance(state, (int, float)) and not isinstance(state, bool) for state, _ in states)
        else:
            usable = all(isinstance(state, bool) for state, _ in states)
        if not usable or not total:
            # A state the validator refuses - a rung omitting the device, a number for a switch.
            # Nothing true can be said about it, and the plan's own log line shows it.
            continue
        changes, previous = 0, before.get(device)
        for state, _seconds in states:
            if previous is None or not _same_state(state, previous):
                changes += 1
            previous = state
        if device in driven:
            windows[device] = DeviceWindow(
                total, None, sum(float(state) * seconds for state, seconds in states) / total, changes
            )
        else:
            windows[device] = DeviceWindow(
                total, float(sum(seconds for state, seconds in states if state)), None, changes
            )
    return windows


def pinned_plan(plan, pinned, curve, driven):
    """Return a plan with some driven devices pinned to values they already hold.

    **What a dwell stands for moves with the pin only where the driven values carried it.**
    Where the window collapsed onto one rung and the lamp's value is what places it on the
    curve, a lamp held at 70% while the loop asks for 400 stands for 700, and the gap is how a
    hold shows. Where the window is time-proportioned between rungs, the switched devices place
    each dwell and the driven values are not on the curve at either rung anyway, so the rung's
    level stands: a hold there is not visible in one number.

    Args:
        plan (tuple): Dwell, as planned
        pinned (dict): device name -> the value it keeps
        curve (tuple): Stage in ladder order, capped, that driven values were read off
        driven (dict): device name -> its parameter, for devices set to a value

    Returns:
        tuple: Dwell, with those devices pinned
    """
    if not pinned:
        return plan
    result = []
    for dwell in plan:
        stage = Stage(
            level=dwell.stage.level,
            declared=dwell.stage.declared,
            states=MappingProxyType({**dwell.stage.states, **pinned}),
        )
        level = dwell.level
        if level is not None and _carried(dwell.stage, curve, driven, level):
            level = dwell_level(stage, curve, driven, level)
        result.append(Dwell(stage=stage, seconds=dwell.seconds, level=level))
    return tuple(result)


def _carried(stage, curve, driven, level):
    """Return whether a dwell's states are exactly what the curve gives at its level.

    Args:
        stage (Stage): the rung as planned
        curve (tuple): Stage in ladder order
        driven (dict): device name -> its parameter
        level (float): the level the dwell was planned to stand for

    Returns:
        bool: True where the states sit on the curve at that level
    """
    exact, _approximate = _fits(stage, curve, driven)
    return any(math.isclose(fit, level, rel_tol=1e-9, abs_tol=_ON_CURVE) for fit in exact)


def _minimum_transition(lower, upper, min_transition_for, driven):
    """Return the longest minimum transition among the devices changing between two rungs.

    Driven devices are excluded: they hold one interpolated value across both dwells, so
    nothing about them changes when the window is split, and letting their minimum constrain
    the split would stop a dimmer's own rate limit from doing what it is for while also
    preventing a switched device beside it from proportioning.

    Args:
        lower (Stage): the rung below
        upper (Stage): the rung above
        min_transition_for (callable): device name -> its minimum transition in seconds
        driven (dict): device name -> parameter, for devices set to a value

    Returns:
        float: seconds, zero where no device changes
    """
    changing = [name for name, state in upper.states.items() if name not in driven and lower.states.get(name) != state]
    return max((float(min_transition_for(name)) for name in changing), default=0.0)


#: How far a driven device's value may sit outside a stretch of the curve and still be read as
#: lying on it. Commanded values are interpolated in floating point, so a value exactly at a
#: rung can come back a rounding error beyond it.
_ON_CURVE = 1e-9

#: How far apart two driven devices' positions along a stretch may be and still be read as one
#: position. Well above floating-point noise and well below any disagreement that matters.
_SHARES_AGREE = 1e-6


def delivered_level(plan, curve, driven=None):
    """Return the level a window's plan actually delivers, averaged over the window.

    **What the devices were told to do, read back as a level.** For a switched device that
    is the rung's own level, weighted by how long it is held, so ``level 0 for 140s, level
    750 for 160s`` delivers 400. A driven device is different: it holds one value for the
    whole window on a rung whose level says nothing about it - a lamp on a 0 to 1000 ladder
    asked for 400 is planned as one dwell *at level 0* with the lamp at 40% - so a dwell
    carrying driven devices is read off the curve at the level its values correspond to.

    That also makes a device held by ``min_transition_seconds`` visible. Its held value is
    what is read back, so a lamp pinned at 70% while the loop asks for 400 delivers 700, and
    the gap between the two is the hold.

    What was **commanded**, not what happened: whether a device obeyed is its own
    collector's to say.

    Args:
        plan (tuple): Dwell, as it is about to be commanded
        curve (tuple): Stage in ladder order, capped, that driven values were read off
        driven (dict or None): device name -> its parameter, for devices set to a value

    Returns:
        float or None: the time-weighted mean level, or None for a plan with no length
    """
    total = sum(dwell.seconds for dwell in plan)
    if not total:
        return None
    return (
        sum(
            (dwell.level if dwell.level is not None else dwell_level(dwell.stage, curve, driven)) * dwell.seconds
            for dwell in plan
        )
        / total
    )


def dwell_level(stage, curve, driven=None, near=None):
    """Return the level one dwell's states stand for on the curve.

    The rung's own level unless a driven device is involved. Then every rung and every
    stretch between two adjacent rungs is a candidate: it fits where each switched device
    is in the state the dwell gives it at both ends, and the driven devices' values place
    the dwell along it. Of the levels that fit, the one nearest ``near`` wins. A curve that
    doubles back fits in more than one place, which is why the planner passes the demand it
    read the values at rather than leaving this to guess; along a flat stretch - two rungs
    commanding the same thing - any level is as true as another.

    **Several driven devices held at values that disagree** have no one level that
    describes them, because each would put the dwell somewhere different along the curve.
    A stretch where they agree is preferred wherever there is one; only where there is none
    is the mean of their positions taken. Accepted: the case needs two dimmers on one
    control, each held by its own minimum, at once.

    Args:
        stage (Stage): the rung as it is about to be commanded
        curve (tuple): Stage in ladder order
        driven (dict or None): device name -> its parameter
        near (float or None): the level to prefer among several that fit, the rung's own
            where None

    Returns:
        float: the level
    """
    if not driven or not any(device in driven for device in stage.states):
        return stage.level
    exact, approximate = _fits(stage, curve, driven)
    fits = exact or approximate
    if not fits:
        # The states match nothing the curve describes - a document edited under a held
        # value, say. The rung it was planned on is the only honest answer left.
        return stage.level
    reference = stage.level if near is None else near
    return min(fits, key=lambda level: abs(level - reference))


def _fits(stage, curve, driven):
    """Return the levels on a curve that a dwell's states stand for.

    Args:
        stage (Stage): the rung as it is about to be commanded
        curve (tuple): Stage in ladder order
        driven (dict): device name -> its parameter

    Returns:
        tuple: ``(exact, approximate)`` lists of levels - exact where every driven device
        agrees on the position, approximate where they disagree and their mean is taken
    """
    exact, approximate = [], []
    for rung in curve:
        if all(_same_state(state, rung.states.get(device)) for device, state in stage.states.items()):
            exact.append(rung.level)
    for lower, upper in zip(curve, curve[1:]):
        along = _level_along(stage, lower, upper, driven)
        if along is not None:
            level, agreed = along
            (exact if agreed else approximate).append(level)
    return exact, approximate


def _same_state(commanded, declared):
    """Return whether a commanded state is the one a rung declares.

    Args:
        commanded (object): the state in the dwell
        declared (object): the state the rung gives the same device

    Returns:
        bool: True where they are the same, numbers compared to within rounding
    """
    if isinstance(commanded, bool) or isinstance(declared, bool):
        return commanded == declared
    if isinstance(commanded, (int, float)) and isinstance(declared, (int, float)):
        return math.isclose(commanded, declared, rel_tol=0.0, abs_tol=_ON_CURVE)
    return commanded == declared


def _level_along(stage, lower, upper, driven):
    """Return where a dwell sits between two adjacent rungs, or None where it does not fit.

    Args:
        stage (Stage): the rung as it is about to be commanded
        lower (Stage): the rung below
        upper (Stage): the rung above
        driven (dict): device name -> its parameter

    Returns:
        tuple or None: ``(level, agreed)``, agreed False where the driven devices would place
        the dwell at different points and the level is their mean; None where a switched
        device rules this stretch out or no driven device moves along it
    """
    shares = []
    for device, state in stage.states.items():
        low, high = lower.states.get(device), upper.states.get(device)
        if device not in driven:
            if not (_same_state(state, low) and _same_state(state, high)):
                return None
            continue
        numeric = all(isinstance(value, (int, float)) and not isinstance(value, bool) for value in (state, low, high))
        if not numeric:
            continue
        if high == low:
            # Constant along this stretch, so it places the dwell nowhere on it - but it can
            # still rule it out. Skipped outright, two dimmers ramped one after the other fitted
            # the first one's stretch too, and the tie went to the planned rung: B at 50% on a
            # 0/500/1000 ladder read as 500 rather than 750.
            if not _same_state(state, low):
                return None
            continue
        share = (state - low) / (high - low)
        if not -_ON_CURVE <= share <= 1 + _ON_CURVE:
            return None
        shares.append(min(max(share, 0.0), 1.0))
    if not shares or upper.level == lower.level:
        return None
    agreed = max(shares) - min(shares) <= _SHARES_AGREE
    return lower.level + (upper.level - lower.level) * sum(shares) / len(shares), agreed
