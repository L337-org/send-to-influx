"""Planning a control's output ahead: which rung each future step should run, and what follows.

Given a fitted :class:`~toinflux.plant_model.PlantModel`, the reading now, and a list of future
steps - each with the inputs expected over it, the limits the reading must stay within, the
price of drawing power, and the rungs the control may run - :func:`make_plan` finds the
sequence of rungs that keeps the predicted reading within the limits wherever the plant can,
and among the sequences that do equally well at that, the cheapest. With it comes the plan's
target, the reading a control should aim for: see :func:`_target`.

**Within the limits first, then cost.** The two are compared in that order rather than added
with a weight, because no weight is right for every plant: a price in pence and an excursion in
degree-hours have no common scale, and a weight small enough to let cost matter is large enough
for some price to buy an excursion. A step's excursion is how far its end reading lies outside
the limits, times the step's length in hours.

**Solved by dynamic programming over a grid of readings**, one grid per step spanning every
reading the plant can reach by then, in pure Python, because a compiled solver would cost the
``.deb`` its single architecture-independent build. The grid only scores what follows a step;
the trajectory itself is stepped through the model exactly, so the predicted readings are the
model's own and not rounded to the grid.

**Whether the limits can be kept is worked out exactly, not on the grid.** A score read between
two grid readings is interpolated, and near the edge of what keeps a limit that blurs a plan
that holds it with one that misses it by a fraction of the grid's spacing; compared on the grid,
that blur outweighs any price, and a dearer plan wins. So the planner first works backward the
exact set of readings, at each step, from which every later step can end within its limits -
a union of intervals, because the model is affine in the reading and the limits are intervals -
and where a step can keep the limits it chooses among the options that do by cost alone. The
grid then only interpolates the cost still to come. That is a step function of the reading, so
where the cheapest plan turns on a threshold between two grid readings a plan can come out
dearer by about one step's cost, deep in the horizon; only the first step is ever run before
the plan is made again, and ``tests/test_planner.py::TestAgainstEveryPossiblePlan`` holds the
bound against exhaustive search.

Nothing here reads InfluxDB, evaluates a rule or knows what a device is: the caller works out
each step's inputs, limits, price and rungs, so everything here can be tested on a synthetic
plant. Also here, because they are the planner's own rules about forecasts:
:func:`forecast_value` (which stored forecast a future step takes) and :func:`forecast_reach`
(how far ahead a field's forecasts go), and :func:`draw` (what a device draws in a state).

Deliberately imports nothing from the MCP layer, like the model it steps.
"""

__author__ = "Gavin Lucas"
__copyright__ = "Copyright (C) 2026 Gavin Lucas"
__license__ = "MIT"

import bisect
import dataclasses
import functools
import math
import time
from dataclasses import dataclass

from toinflux.exceptions import ToInfluxError
from toinflux.plant_model import SECONDS_PER_HOUR

#: Readings in each step's grid: resolution against planning time, which grows in proportion.
#: It decides only how accurately the cost still to come is scored; whether the limits can be
#: kept is worked out exactly, so this need not be fine.
GRID_POINTS = 121

#: Two excursions closer than this, in reading-hours, are the same excursion, and cost decides.
#: Compared only where no option can keep the limits, between plans that cannot; only rounding.
EXCURSION_TOLERANCE = 1e-9

#: How much dearer, as a share of the plan's own cost still to come, a reading may leave what
#: follows and still count as giving up nothing, for :func:`_target`. Only rounding: the scores it
#: compares are read off one grid, so two readings that truly tie score alike.
TARGET_COST_TOLERANCE = 1e-9


#: The most consecutive slots a forecast series may be missing and still be read across: a fetch
#: or two the collector missed. Beyond it the gap is an outage, and is left to another lead or to
#: no plan, rather than filled with a straight line recorded as a forecast.
MAX_GAP_SLOTS = 2


class PlanningError(ToInfluxError):
    """No plan could be made, and why.

    Not a configuration fault and not a failed cycle: no plan is a reason to fall back on
    something that needs none, and the reason this carries is what a caller should record.
    """


@dataclass(frozen=True)
class Option:
    """One thing a control may do over a step.

    Attributes:
        rung (int or None): the rung's position in the ladder, or None for the state the
            devices are left in while the control may not act
        outputs (dict): device name -> output, as :meth:`PlantModel.rate` takes it
        power (float): what the devices draw in it, in the author's own unit
    """

    rung: object
    outputs: dict
    power: float


@dataclass(frozen=True)
class Step:
    """One future step, as the caller expects it to be.

    Attributes:
        start (float): unix seconds the step begins
        seconds (float): its length
        inputs (dict): input name -> its value over the step, as :meth:`PlantModel.rate` takes
            them
        lower (float or None): the reading must stay at or above this at the step's end; None
            where there is no lower limit
        upper (float or None): and at or below this; None where there is no upper limit
        price (float): the cost of drawing one unit of power for an hour over this step. May be
            negative, for power that is better used than not
        options (tuple): every Option that may be open over the step: the rungs and the mixes
            between them where the control may act, and the state it is left in where it may not
        allowed (callable or None): ``(reading, option) -> bool``, whether an option is open from
            a reading at the step's start, for a step whose gate or cap reads the controlled
            reading; None where every option in ``options`` is open whatever the reading
        pricing (callable or None): ``reading -> price``, for a step whose cost reads the
            controlled reading; None where ``price`` holds whatever the reading
        holds (bool): True for a step where the control may not act and leaves its devices as
            they are, so it runs whatever the step before it ran; that step then chooses for both
    """

    start: float
    seconds: float
    inputs: dict
    lower: object
    upper: object
    price: float
    options: tuple
    allowed: object = None
    pricing: object = None
    holds: bool = False

    def open_from(self, reading):
        """Return the options open from a reading at the step's start.

        Args:
            reading (float): the reading

        Returns:
            list: Options

        Raises:
            PlanningError: where none is
        """
        if self.allowed is None:
            return list(self.options)
        found = [option for option in self.options if self.allowed(reading, option)]
        if not found:
            raise PlanningError(f"no option is open from a reading of {reading:g} at a step")
        return found

    def price_at(self, reading):
        """Return the price of power over the step from a reading at its start.

        Args:
            reading (float): the reading

        Returns:
            float: the price

        Raises:
            PlanningError: where it is not a finite number
        """
        if self.pricing is None:
            return self.price
        price = self.pricing(reading)
        if not math.isfinite(price):
            raise PlanningError(f"the price from a reading of {reading:g} is {price!r}, which is not a finite number")
        return price


@dataclass(frozen=True)
class PlannedStep:
    """One step of a plan.

    Attributes:
        step (Step): the step as it was planned from
        option (Option): what the plan runs over it
        reading (float): the predicted reading at its end
        excursion (float): how far that lies outside the limits, times the step's hours
        cost (float): price x power x hours
    """

    step: Step
    option: Option
    reading: float
    excursion: float
    cost: float


@dataclass(frozen=True)
class Plan:
    """A plan, from now to the end of its horizon.

    Attributes:
        start (float): the reading it was planned from
        steps (tuple): PlannedSteps, in order
        target (float or None): the reading to aim for by the end of the first block, the steps
            the first choice runs for: the furthest the reading may go the way the plant drifts
            without its devices and still give up nothing - every later limit kept, at no more
            cost still to come than the plan's own reading there. See :func:`_target`. None only
            for a plan built by hand
    """

    start: float
    steps: tuple
    target: object = None

    @property
    def cost(self):
        """Return the plan's total cost.

        Returns:
            float: the sum of its steps' costs
        """
        return sum(planned.cost for planned in self.steps)

    @property
    def excursion(self):
        """Return how far the plan expects to go outside its limits in total.

        Returns:
            float: reading-hours outside the limits, zero where it stays within them
        """
        return sum(planned.excursion for planned in self.steps)

    @property
    def next_reading(self):
        """Return the reading the plan expects at the end of its first step.

        Returns:
            float: the predicted reading
        """
        return self.steps[0].reading


def _excursion(reading, step):
    """Return how far a reading at a step's end lies outside its limits, times its hours.

    Args:
        reading (float): the reading
        step (Step): the step

    Returns:
        float: zero within the limits
    """
    outside = 0.0
    if step.lower is not None and reading < step.lower:
        outside += step.lower - reading
    if step.upper is not None and reading > step.upper:
        outside += reading - step.upper
    return outside * step.seconds / SECONDS_PER_HOUR


def _better(excursion, cost, best_excursion, best_cost):
    """Return whether one outcome beats another: less excursion, then less cost.

    Args:
        excursion (float): the candidate's excursion
        cost (float): the candidate's cost
        best_excursion (float): the best so far's excursion
        best_cost (float): the best so far's cost

    Returns:
        bool: True where the candidate is better
    """
    if excursion < best_excursion - EXCURSION_TOLERANCE:
        return True
    if excursion > best_excursion + EXCURSION_TOLERANCE:
        return False
    return cost < best_cost


#: The most separate intervals a set of readings that can still keep the limits may break into
#: before planning gives up. Each step can multiply the pieces by the number of rungs, so without
#: a bound a plant whose rungs move the reading far further than its band is wide could make the
#: sets, and the time to work them out, grow without limit.
MAX_INTERVALS = 256

#: How far outside an interval a reading may be and still be in it: only rounding, from stepping
#: the model one way and inverting it the other.
_ROUNDING = 1e-9


def _union(intervals):
    """Return a set of readings as sorted, disjoint closed intervals.

    Args:
        intervals (list): ``(low, high)`` pairs, in any order, possibly overlapping

    Returns:
        list: the same set, merged
    """
    merged = []
    for low, high in sorted(interval for interval in intervals if interval[0] <= interval[1]):
        if merged and low <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], high))
        else:
            merged.append((low, high))
    return merged


def _intersect(intervals, low, high):
    """Return a set of readings cut to a range.

    Args:
        intervals (list): sorted disjoint ``(low, high)`` pairs
        low (float): the range's low end, or -inf
        high (float): its high end, or inf

    Returns:
        list: sorted disjoint pairs
    """
    return [(max(a, low), min(b, high)) for a, b in intervals if max(a, low) <= min(b, high)]


def _contains(intervals, reading):
    """Return whether a reading lies in a set of readings, to rounding.

    Args:
        intervals (list): sorted disjoint ``(low, high)`` pairs
        reading (float): the reading

    Returns:
        bool: True where it does
    """
    at = bisect.bisect_right(intervals, (reading, math.inf)) - 1
    candidates = intervals[max(at, 0) : at + 2]
    return any(low - _ROUNDING <= reading <= high + _ROUNDING for low, high in candidates)


def _affine(model, step, option):
    """Return an option's step as ``slope * reading + offset``, which the model is.

    Args:
        model (PlantModel): the plant
        step (Step): the step
        option (Option): the option

    Returns:
        tuple: (slope, offset)
    """
    offset = model.step(0.0, option.outputs, step.inputs, step.seconds)
    return model.step(1.0, option.outputs, step.inputs, step.seconds) - offset, offset


def _preimage(intervals, slope, offset):
    """Return the readings an affine step takes into a set.

    Args:
        intervals (list): sorted disjoint ``(low, high)`` pairs
        slope (float): the step's slope
        offset (float): its offset

    Returns:
        list: ``(low, high)`` pairs, unmerged
    """
    if slope == 0.0:
        return [(-math.inf, math.inf)] if _contains(intervals, offset) else []
    pairs = [((low - offset) / slope, (high - offset) / slope) for low, high in intervals]
    return [(min(pair), max(pair)) for pair in pairs]


#: Readings a rule that reads the controlled reading is sampled at, across the readings the plant
#: can reach at a step, before each change in its answer is refined by bisection. A region
#: narrower than the spacing between two samples can be missed; the refinement then places each
#: boundary to :data:`_ROUNDING`.
REGION_SAMPLES = 64


def _where(holds, low, high):
    """Return the readings between two ends at which a predicate holds, as intervals.

    The ends are extended to infinity, since no reading beyond them can be reached.

    Args:
        holds (callable): ``reading -> bool``
        low (float): the lowest reading reachable
        high (float): the highest

    Returns:
        list: sorted disjoint ``(low, high)`` pairs
    """
    if high <= low:
        return [(-math.inf, math.inf)] if holds(low) else []
    readings = [low + (high - low) * index / (REGION_SAMPLES - 1) for index in range(REGION_SAMPLES)]
    answers = [holds(reading) for reading in readings]
    intervals, opened = [], -math.inf if answers[0] else None
    for index in range(1, REGION_SAMPLES):
        if answers[index] == answers[index - 1]:
            continue
        edge = _edge(holds, readings[index - 1], readings[index], answers[index - 1])
        if answers[index]:
            opened = edge
        else:
            intervals.append((opened, edge))
            opened = None
    if opened is not None:
        intervals.append((opened, math.inf))
    return intervals


def _edge(holds, inside, outside, answer):
    """Return where a predicate's answer changes between two readings, by bisection.

    Args:
        holds (callable): ``reading -> bool``
        inside (float): a reading where it gives ``answer``
        outside (float): a reading where it does not
        answer (bool): its answer at ``inside``

    Returns:
        float: the reading it changes at, to within rounding
    """
    while abs(outside - inside) > _ROUNDING * max(1.0, abs(inside)):
        middle = (inside + outside) / 2
        if holds(middle) == answer:
            inside = middle
        else:
            outside = middle
    return (inside + outside) / 2


def _allows(allowed, option, reading):
    """Return whether an option is open from a reading, for :func:`_where`.

    Args:
        allowed (callable): the step's ``allowed``
        option (Option): the option
        reading (float): the reading

    Returns:
        bool: whether it is open
    """
    return bool(allowed(reading, option))


def _blocks(steps):
    """Return the steps grouped as each step that chooses and the steps that hold its choice.

    Args:
        steps (list): every Step

    Returns:
        list: ``(first, last)`` index pairs, in order

    Raises:
        PlanningError: where the first step holds, with nothing before it to hold
    """
    if steps and steps[0].holds:
        raise PlanningError("the first step holds the step before it, and there is none")
    blocks, first = [], 0
    while first < len(steps):
        last = first
        while last + 1 < len(steps) and steps[last + 1].holds:
            last += 1
        blocks.append((first, last))
        first = last + 1
    return blocks


def _limits(step):
    """Return a step's limits as a range, open where it has none.

    Args:
        step (Step): the step

    Returns:
        tuple: (low, high)
    """
    return (-math.inf if step.lower is None else step.lower, math.inf if step.upper is None else step.upper)


def _keepable(model, steps, bounds=None):
    """Return, per step boundary, the readings from which every later step can end within its limits.

    Worked backward exactly rather than on the grid: the model is affine in the reading and the
    limits are intervals, so each such set is a union of intervals. Knowing it exactly is what
    keeps the grid's blur out of the question the planner answers first.

    **A step whose options depend on the reading** - a gate or a cap that reads it - opens each
    option only from the readings where it is allowed, found by :func:`_where`, and the set from
    which that step keeps the limits is each option's preimage within its own. **A block** - a
    step that chooses and the steps that hold its choice - is worked back step by step with the
    one option, the limits applied at each step's end.

    Args:
        model (PlantModel): the plant
        steps (list): every Step
        bounds (list or None): from :func:`_envelope`, the readings reachable at each boundary;
            needed where a step's options depend on the reading

    Returns:
        list: per boundary, the readings from which the limits can be kept from there on; set
        only at the start of each block and at the end

    Raises:
        PlanningError: where a set breaks into more than :data:`MAX_INTERVALS` intervals
    """
    sets = [None] * len(steps) + [[(-math.inf, math.inf)]]
    for first, last in reversed(_blocks(steps)):
        step = steps[first]
        pieces = []
        for option in step.options:
            region = _intersect(sets[last + 1], *_limits(steps[last]))
            for index in range(last, first, -1):
                region = _union(_preimage(region, *_affine(model, steps[index], option)))
                region = _intersect(region, *_limits(steps[index - 1]))
            reached = _preimage(region, *_affine(model, step, option))
            if step.allowed is not None:
                low, high = bounds[first]
                where = _where(functools.partial(_allows, step.allowed, option), low, high)
                reached = [piece for one in _union(reached) for piece in _intersect(where, one[0], one[1])]
            pieces += reached
        sets[first] = _union(pieces)
        if len(sets[first]) > MAX_INTERVALS:
            raise PlanningError(
                f"the readings that can keep the limits break into more than {MAX_INTERVALS} pieces at step {first}"
            )
    return sets


class _Grid:
    """The readings one boundary's outcomes are scored at, and the scores themselves."""

    def __init__(self, low, high, points):
        """Lay out the readings.

        Args:
            low (float): the lowest reading the plant can be at by this boundary
            high (float): the highest
            points (int): how many readings, where low and high differ
        """
        self.low = low
        self.count = 1 if high <= low else points
        self.spacing = (high - low) / (self.count - 1) if self.count > 1 else 0.0
        self.excursion = [0.0] * self.count
        self.cost = [0.0] * self.count

    def reading(self, index):
        """Return the reading at a grid position.

        Args:
            index (int): the position

        Returns:
            float: the reading
        """
        return self.low + index * self.spacing

    def score(self, reading):
        """Return the best (excursion, cost) still to come from a reading, interpolated.

        A reading off the grid's ends is scored at the nearest end; the grid spans every reading
        the plant can reach, so that is only rounding.

        Args:
            reading (float): the reading

        Returns:
            tuple: (excursion, cost)
        """
        if self.count == 1:
            return self.excursion[0], self.cost[0]
        position = min(max((reading - self.low) / self.spacing, 0.0), self.count - 1.0)
        below = min(int(position), self.count - 2)
        share = position - below
        return (
            self.excursion[below] + share * (self.excursion[below + 1] - self.excursion[below]),
            self.cost[below] + share * (self.cost[below + 1] - self.cost[below]),
        )


def _envelope(model, reading, steps):
    """Return the lowest and highest reading the plant can be at after each step.

    The model is affine in the reading, so over a range of readings each option's extremes
    are at the range's ends, and the extremes over every option bound the next range.

    Args:
        model (PlantModel): the plant
        reading (float): the reading now
        steps (list): the Steps

    Returns:
        list: (low, high) per step boundary, the first being the reading now

    Raises:
        PlanningError: where the model predicts a reading that is not a finite number
    """
    bounds = [(reading, reading)]
    for step in steps:
        low, high = bounds[-1]
        ends = [
            model.step(end, option.outputs, step.inputs, step.seconds) for option in step.options for end in (low, high)
        ]
        # Each one, because min and max pass over a nan anywhere but first.
        if not all(math.isfinite(end) for end in ends):
            raise PlanningError("the model predicts a reading that is not a finite number within the horizon")
        bounds.append((min(ends), max(ends)))
    return bounds


def make_plan(model, reading, steps, points=GRID_POINTS, deadline=None, clock=time.monotonic):
    """Return the plan that keeps the reading within its limits wherever it can, most cheaply.

    Raises rather than returning an empty or partial plan: a plan cut short scores its last
    steps as though nothing followed them, so it is not a cheaper version of the full one but
    a different and worse answer, and a caller is better off with something that needs no plan.

    Args:
        model (PlantModel): the plant, with a term for every input and device any step names
            (and none it does not)
        reading (float): the reading now
        steps (list): the Steps, in order, each beginning where the last ends
        points (int): readings in each step's grid
        deadline (float or None): the ``clock()`` value by which planning must finish, or None
            for no limit
        clock (callable): what ``deadline`` is measured on, injectable for tests

    Returns:
        Plan: the plan

    Raises:
        PlanningError: where there are no steps, a step offers nothing to do, the model cannot
            step one of them, it predicts a reading that is not a number, a value a step carries
            is not a number, the readings that can keep the limits break into more than
            :data:`MAX_INTERVALS` pieces, or the deadline passes
    """
    steps = list(steps)
    bounds = _bounds(model, reading, steps)
    blocks = _blocks(steps)
    keepable = _keepable(model, steps, bounds)
    grids = [_Grid(low, high, points) for low, high in bounds]
    # Backward, a block at a time: each grid reading's best outcome from there to the end. The
    # last boundary has nothing after it, so its scores stay zero; the boundaries inside a block
    # are never chosen at, so their grids stay unscored.
    for first, last in reversed(blocks):
        if deadline is not None and clock() > deadline:
            raise PlanningError(
                f"planning did not finish in time: {len(steps) - 1 - last} of {len(steps)} steps scored"
            )
        here = grids[first]
        for position in range(here.count):
            best = _choose(model, here.reading(position), steps[first : last + 1], grids[last + 1], keepable[last + 1])
            here.excursion[position], here.cost[position] = best.excursion, best.cost
    # Forward: from the actual reading, stepping the model exactly.
    planned, current = [], reading
    for first, last in blocks:
        best = _choose(model, current, steps[first : last + 1], grids[last + 1], keepable[last + 1])
        for offset, step in enumerate(steps[first : last + 1]):
            planned.append(
                PlannedStep(
                    step=step,
                    option=best.option,
                    reading=best.ends[offset],
                    excursion=best.excursions[offset],
                    cost=best.costs[offset],
                )
            )
        current = best.end
    boundary = blocks[0][1] + 1
    target = _target(model, steps, boundary, planned[boundary - 1].reading, grids[boundary], keepable[boundary], bounds)
    return Plan(start=reading, steps=tuple(planned), target=target)


def _drift(model):
    """Return which way the plant's devices push the reading, so which way it drifts without them.

    Args:
        model (PlantModel): the plant

    Returns:
        int: 1 where every device with a term raises the reading, -1 where every one lowers it,
        and 0 where they push both ways or there are none, so no one way is "without them"
    """
    signs = {math.copysign(1, coefficient) for coefficient in model.devices.values() if coefficient}
    return int(signs.pop()) if len(signs) == 1 else 0


def _target(model, steps, boundary, planned, after, keepable, bounds):
    """Return the reading the control should aim for by a boundary: the one that gives up nothing.

    **Not the plan's own predicted reading.** That is where the plan's choice takes the reading
    from where it is now, so a setpoint made of it follows the reading: where the plan runs
    nothing it sits just short of the reading, and the PID holds the reading there with
    whatever integral it has. The target is instead the reading furthest the way the plant
    drifts without its devices - lowest for a plant they heat, highest for one they cool - from
    which every later limit can still be kept (exactly, as ``keepable`` says) and what follows
    costs no more than it does from the plan's own reading. So it never lies past the plan's
    reading the way the devices push: where the plan is spending to get somewhere, or will
    have to spend later for every bit lower it lets the reading go, the two are the same.

    **What follows is scored in two ways.** Within the readings the plant can reach by the
    boundary, off the plan's own grid. Beyond them, where the plan draws nothing from the
    boundary on, exactly: the readings from which the devices' free options alone - those that
    draw nothing - keep every later limit, worked back as ``keepable`` is. That is the case a
    plan that coasts is in, and the one whose target lies out of reach by the boundary: a room
    at 11 degrees with a floor of 7 aims at about 7, not at wherever 30 minutes of cooling takes
    it.

    Args:
        model (PlantModel): the plant
        steps (list): every Step
        boundary (int): the boundary to aim for: the end of the first block
        planned (float): the plan's predicted reading there
        after (_Grid): the scores at that boundary
        keepable (list): the readings there from which every later limit can be kept
        bounds (list): the readings reachable at each boundary, from :func:`_envelope`

    Returns:
        float: the target; the plan's own reading where the plant's devices push both ways, or
        where the plan cannot keep the limits from there and has only its own best effort to offer

    Raises:
        PlanningError: where the free options' readings break into more than
            :data:`MAX_INTERVALS` pieces
    """
    drift = _drift(model)
    low, high = _limits(steps[boundary - 1])
    allowed = _intersect(keepable, low, high)
    if drift == 0 or not _contains(allowed, planned):
        return planned
    reference = after.score(planned)[1]
    ceiling = reference + TARGET_COST_TOLERANCE * max(1.0, abs(reference))
    target = planned
    # Off the grid: the reading furthest the way of the drift that gives up nothing. Grid
    # readings run low to high, so the drift's side is scanned from its end inward.
    positions = range(after.count) if drift > 0 else range(after.count - 1, -1, -1)
    for position in positions:
        reading = after.reading(position)
        if (reading - target) * drift >= 0:
            break
        if after.cost[position] <= ceiling and _contains(allowed, reading):
            target = reading
            break
    # Beyond the reachable readings, only where drawing nothing from here on gives up nothing.
    if ceiling >= 0.0 and boundary < len(steps):
        free = _free_steps(steps[boundary:])
        if free is not None:
            region = _intersect(_union(_keepable(model, free, bounds[boundary:])[0]), low, high)
            piece = next(((a, b) for a, b in region if a - _ROUNDING <= target <= b + _ROUNDING), None)
            if piece is not None:
                end = piece[0] if drift > 0 else piece[1]
                if math.isfinite(end) and (end - target) * drift < 0:
                    target = end
    return target


def _free_steps(steps):
    """Return the steps with only the options that draw nothing, or None where a choice has none.

    A step that holds keeps the block's choice, so only the steps that choose are filtered.

    Args:
        steps (list): Steps

    Returns:
        list or None: the filtered steps
    """
    free = []
    for step in steps:
        if not step.holds:
            options = tuple(option for option in step.options if option.power == 0)
            if not options:
                return None
            step = dataclasses.replace(step, options=options)
        free.append(step)
    return free


def _bounds(model, reading, steps):
    """Return the readings reachable at each step boundary, after checking the steps can be planned.

    Args:
        model (PlantModel): the plant
        reading (float): the reading now
        steps (list): the Steps

    Returns:
        list: (low, high) per step boundary, the first being the reading now

    Raises:
        PlanningError: as :func:`make_plan` says, for everything but the deadline
    """
    if not steps:
        raise PlanningError("there are no steps to plan: the horizon is shorter than one step")
    for position, step in enumerate(steps):
        if not step.options:
            raise PlanningError(f"step {position} offers nothing to run")
        for what, value in (("price", step.price), ("lower limit", step.lower), ("upper limit", step.upper)):
            if value is not None and not math.isfinite(value):
                raise PlanningError(f"step {position}'s {what} is {value!r}, which is not a finite number")
    try:
        return _envelope(model, reading, steps)
    except KeyError as exc:
        raise PlanningError(f"the model has a term for {exc.args[0]!r}, which no step gives a value") from exc


@dataclass(frozen=True)
class _Choice:
    """The best option from one reading over one block, and what it leads to.

    Attributes:
        option (Option): the option, run for the whole block
        ends (tuple): the reading at each of the block's steps' ends
        excursions (tuple): each step's own excursion
        costs (tuple): each step's own cost
        excursion (float): the block's excursion plus the best still to come
        cost (float): the block's cost plus the best still to come
    """

    option: Option
    ends: tuple
    excursions: tuple
    costs: tuple
    excursion: float
    cost: float

    @property
    def end(self):
        """Return the reading at the block's end.

        Returns:
            float: the reading
        """
        return self.ends[-1]


def _score(model, start, block, after, option):
    """Return one option from a reading over a block, scoring what follows from a grid.

    Args:
        model (PlantModel): the plant
        start (float): the reading at the block's start
        block (list): the block's Steps: one that chooses, and any that hold its choice
        after (_Grid): the scores of the boundary at the block's end
        option (Option): the option

    Returns:
        _Choice: the option and its scores

    Raises:
        PlanningError: where the model predicts a reading that is not a finite number
    """
    reading, ends, excursions, costs = start, [], [], []
    for step in block:
        price = step.price_at(reading)
        reading = model.step(reading, option.outputs, step.inputs, step.seconds)
        if not math.isfinite(reading):
            raise PlanningError("the model predicts a reading that is not a finite number within the horizon")
        ends.append(reading)
        excursions.append(_excursion(reading, step))
        costs.append(price * option.power * step.seconds / SECONDS_PER_HOUR)
    rest_excursion, rest_cost = after.score(reading)
    return _Choice(
        option, tuple(ends), tuple(excursions), tuple(costs), sum(excursions) + rest_excursion, sum(costs) + rest_cost
    )


def _keeps(choice, block, keepable):
    """Return whether an option kept every limit across a block and can keep them from its end.

    Args:
        choice (_Choice): the option's outcome
        block (list): the block's Steps
        keepable (list): the readings from which the limits can be kept after the block

    Returns:
        bool: True where it does
    """
    for end, step in zip(choice.ends, block):
        low, high = _limits(step)
        if not low - _ROUNDING <= end <= high + _ROUNDING:
            return False
    return _contains(keepable, choice.end)


def _choose(model, start, block, after, keepable):
    """Return the best option from a reading over a block.

    **Where some option keeps the limits from here on, the cheapest of those**, decided by
    whether it keeps them across the block and ends in the exact set that can keep them after
    (``keepable``) rather than by the grid's interpolated excursion, so the grid's blur cannot
    make a plan that holds look like one that breaches. Otherwise the least excursion the scores
    show, then the least cost.

    Args:
        model (PlantModel): the plant
        start (float): the reading at the block's start
        block (list): the block's Steps
        after (_Grid): the scores of the boundary at the block's end
        keepable (list): the readings from which the limits can be kept after the block

    Returns:
        _Choice: the best option
    """
    scored = [_score(model, start, block, after, option) for option in block[0].open_from(start)]
    keeping = [choice for choice in scored if _keeps(choice, block, keepable)]
    if keeping:
        best = min(keeping, key=lambda each: each.cost)
        return _Choice(best.option, best.ends, (0.0,) * len(block), best.costs, 0.0, best.cost)
    best = scored[0]
    for choice in scored[1:]:
        if _better(choice.excursion, choice.cost, best.excursion, best.cost):
            best = choice
    return best


def forecast_spacing(points):
    """Return how far apart a forecast series' slots are.

    The smallest gap between consecutive points, so a slot missed by the collector reads as
    a gap rather than as a coarser series.

    Args:
        points (list): ``(unix seconds, value)`` tuples, oldest first

    Returns:
        float or None: seconds, or None where there are fewer than two points to tell from
    """
    gaps = [later[0] - earlier[0] for earlier, later in zip(points, points[1:]) if later[0] > earlier[0]]
    return min(gaps) if gaps else None


def forecast_reach(points):
    """Return when a forecast series' last slot ends.

    Args:
        points (list): ``(unix seconds, value)`` tuples, oldest first

    Returns:
        float or None: unix seconds, or None where the spacing cannot be told
    """
    spacing = forecast_spacing(points)
    return None if spacing is None else points[-1][0] + spacing


def forecast_value(series, moment):
    """Return the stored forecast a future moment takes, and which lead time it came from.

    **The shortest lead time that reaches the moment.** Each lead time's series holds, for
    each slot, the last forecast made at least that long before it, so the shortest lead that
    has a slot covering the moment holds the freshest forecast for it. A slot covers the
    moment where it begins at or before it and the next slot would begin after it. **Where no
    lead has a slot covering it** - one missed fetch leaves a slot unwritten in every lead, and
    near the longest reach no other lead covers it - the shortest series with slots either side
    of a short gap is read across it; see :func:`_across_a_gap`.

    Args:
        series (dict): lead hours -> ``(unix seconds, value)`` tuples, oldest first
        moment (float): unix seconds

    Returns:
        tuple or None: ``(value, lead hours)``, or None where no lead time reaches the moment
    """
    # A slot that covers the moment, at any lead, before reading across a gap at all: a longer
    # lead's real forecast is better than a shorter lead's line between two others.
    for lead in sorted(series):
        found = _slot_covering(series[lead], moment)
        if found is not None:
            return found[0], lead
    for lead in sorted(series):
        found = _across_a_gap(series[lead], moment)
        if found is not None:
            return found, lead
    return None


def forecast_change(series, moment, seconds):
    """Return how much the stored forecast changes over a span ending at a moment, and its lead.

    For an input that reports a difference, whose future value is the forecast's change over the
    span its own points are apart. Taken from the lead :func:`forecast_value` would use, as the
    slope between the slot covering the moment and its neighbour, times the span, so a span
    shorter than a slot still shows which way the forecast is going.

    Args:
        series (dict): lead hours -> ``(unix seconds, value)`` tuples, oldest first
        moment (float): unix seconds
        seconds (float): the span

    Returns:
        tuple or None: ``(change, lead hours)``, or None where no lead reaches the moment
    """
    found = forecast_value(series, moment)
    if found is None:
        return None
    points = series[found[1]]
    stamps = [stamp for stamp, _ in points]
    at = max(0, min(bisect.bisect_right(stamps, moment) - 1, len(points) - 2))
    (first, before), (second, after) = points[at], points[at + 1]
    return (after - before) / (second - first) * seconds, found[1]


def _slot_covering(points, moment):
    """Return the value of the slot in a series that covers a moment, or None.

    Args:
        points (list): ``(unix seconds, value)`` tuples, oldest first
        moment (float): unix seconds

    Returns:
        tuple or None: ``(value,)``, or None where no slot covers it
    """
    spacing = forecast_spacing(points)
    if spacing is None:
        return None
    at = bisect.bisect_right([stamp for stamp, _ in points], moment) - 1
    if at < 0:
        return None
    stamp, value = points[at]
    return (value,) if moment < stamp + spacing else None


def _across_a_gap(points, moment):
    """Return a value read across a short gap in a series around a moment, or None.

    Only across at most :data:`MAX_GAP_SLOTS` missing slots: a fetch or two the collector missed.
    A longer gap is an outage, and a line drawn across it would be a guess recorded as a forecast.

    Args:
        points (list): ``(unix seconds, value)`` tuples, oldest first
        moment (float): unix seconds

    Returns:
        float or None: the value, or None where the moment is not in a short gap
    """
    spacing = forecast_spacing(points)
    if spacing is None:
        return None
    at = bisect.bisect_right([stamp for stamp, _ in points], moment) - 1
    if at < 0 or at + 1 >= len(points):
        return None
    (stamp, value), (later, after) = points[at], points[at + 1]
    if later - stamp > (MAX_GAP_SLOTS + 1) * spacing:
        return None
    return value + (after - value) * (moment - stamp) / (later - stamp)


def draw(power, state):
    """Return what a device draws in a state.

    Args:
        power (float or dict): a switched device's draw when on, or a driven device's table of
            value -> draw
        state (bool or float): on or off for a switched device, the value for a driven one

    Returns:
        float: the draw, in the author's unit

    Raises:
        PlanningError: where a driven device's value lies outside its table, which would mean
            guessing what it draws there
    """
    if not isinstance(power, dict):
        return float(power) if state else 0.0
    table = sorted((float(value), float(drawn)) for value, drawn in power.items())
    values = [value for value, _ in table]
    if not values[0] <= state <= values[-1]:
        raise PlanningError(
            f"the value {state!r} lies outside the power table, which runs {values[0]:g} to {values[-1]:g}"
        )
    at = bisect.bisect_left(values, state)
    if values[at] == state:
        return table[at][1]
    (low, low_draw), (high, high_draw) = table[at - 1], table[at]
    return low_draw + (state - low) * (high_draw - low_draw) / (high - low)
