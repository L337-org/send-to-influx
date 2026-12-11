"""Planning a control's output ahead: which rung each future step should run, and what follows.

Given a fitted :class:`~toinflux.plant_model.PlantModel`, the reading now, and a list of future
steps - each with the inputs expected over it, the limits the reading must stay within, the
price of drawing power, any penalty on the reading, and the rungs the control may run -
:func:`make_plan` finds the sequence of rungs that keeps the predicted reading within the limits
wherever the plant can, and among the sequences that do equally well at that, the cheapest.

**Within the limits first, then cost.** The two are compared in that order rather than added
with a weight, because no weight is right for every plant: a price in pence and an excursion in
degree-hours have no common scale, and a weight small enough to let cost matter is large enough
for some price to buy an excursion. A step's excursion is how far its end reading lies outside
the limits, times the step's length in hours. **A penalty is part of the cost**: a price per
hour on the reading itself, which the caller's own rule sets, so an exchange rate between a
state and its price is the author's to write and never the planner's to invent.

**Solved by dynamic programming, exactly where the limits can be kept**, in pure Python,
because a compiled solver would cost the ``.deb`` its single architecture-independent build.
The model is affine in the reading with a slope no output or input changes, so the least cost
still to come from each reading is a linear term plus a piecewise constant, worked backward
over intervals of readings (:class:`_CostToGo`); a reading in no interval cannot keep the
limits. The plan is then stepped forward through the model exactly from the reading now.
``tests/test_planner.py::TestAgainstEveryPossiblePlan`` holds it equal to exhaustive search.

**The horizon's end is valued** at what it would cost to put a unit of reading back
(:func:`_terminal`), so a plan does not let the reading sag over its last steps; **ties go to
the plan that ends furthest the way the devices push**, which is how the more effective of two
equally priced devices is preferred; and **across the leading one-cycle steps the plan knows
how long a switch commits each device** (:class:`Commitment`).

**Where the limits cannot be kept from the reading now, or a cost or penalty reads the reading,
the plan is made on a grid of readings** (:func:`_grid_plan`): what follows a step is scored at each
grid reading and interpolated between them, to within about one step's cost. Whether the limits
can be kept is still worked out exactly there (:func:`_keepable`), so the grid's blur never
makes a plan that holds look like one that misses.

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
import heapq
import math
import time
from collections.abc import Callable
from dataclasses import dataclass

from toinflux.exceptions import ToInfluxError
from toinflux.plant_model import SECONDS_PER_HOUR

#: Readings in each step's grid, where the grid is used: resolution against planning time, which
#: grows in proportion. It decides only how accurately the cost still to come is scored; whether
#: the limits can be kept is worked out exactly, so this need not be fine.
GRID_POINTS = 121

#: Two excursions closer than this, in reading-hours, are the same excursion, and cost decides.
#: Compared only where no option can keep the limits, between plans that cannot; only rounding.
EXCURSION_TOLERANCE = 1e-9


#: The most consecutive slots a forecast series may be missing and still be read across: a fetch
#: or two the collector missed. Beyond it the gap is an outage, and is left to another lead or to
#: no plan, rather than filled with a straight line recorded as a forecast.
MAX_GAP_SLOTS = 2


class PlanningError(ToInfluxError):
    """No plan could be made, and why.

    Not a configuration fault and not a failed cycle: no plan is a reason to fall back on
    something that needs none, and the reason this carries is what a caller should record.
    """


class PlanningTimeout(PlanningError):
    """Planning ran past its allowance, reads included.

    Apart from the other reasons because it is the one an operator acts on by changing the
    plan's size, and is reported louder: a plan that cannot finish never runs.
    """


@dataclass(frozen=True)
class Option:
    """One thing a control may do over a step.

    Attributes:
        rung (int or None): the rung's position in the ladder, or None for the state the
            devices are left in while the control may not act
        outputs (dict): device name -> output, as :meth:`PlantModel.rate` takes it: over the
            step as a whole, a mix's being its dwells' weighted sum
        power (float): what the devices draw in it, in the author's own unit
        dwells (tuple): for an option on a step one cycle long, how the window runs it:
            ``(share, outputs)`` pairs in the order they run, the shares summing to one. The
            reading must keep the step's limits at the end of each, since a mix's lower rung
            runs first and the reading can cross a limit before the upper one brings it back.
            Empty where the option runs as one dwell of ``outputs``, which is what a longer
            step's mix is taken to do: time-shared over many cycles, it averages
    """

    rung: object
    outputs: dict
    power: float
    dwells: tuple = ()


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
        penalty (callable or None): ``reading -> cost per hour`` of the reading at the step's
            end, whatever the devices draw; None where the plan has no penalty
        holds (bool): True for a step where the control may not act and leaves its devices as
            they are, so it runs whatever the step before it ran; that step then chooses for both
        limits (tuple or None): (lower, upper) as the plan's rules give them, before any back-off
            moved ``lower`` and ``upper`` in; None where they are ``lower`` and ``upper``
    """

    start: float
    seconds: float
    inputs: dict
    lower: float | None
    upper: float | None
    price: float
    options: tuple
    allowed: Callable[[float, Option], bool] | None = None
    pricing: Callable[[float], float] | None = None
    penalty: Callable[[float], float] | None = None
    holds: bool = False
    limits: tuple | None = None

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

    def penalty_over(self, reading):
        """Return the penalty for ending the step at a reading, over the step's length.

        Args:
            reading (float): the reading at the step's end

        Returns:
            float: the penalty per hour times the step's hours; zero where there is no penalty

        Raises:
            PlanningError: where the penalty is not a finite number
        """
        if self.penalty is None:
            return 0.0
        per_hour = self.penalty(reading)
        if not math.isfinite(per_hour):
            raise PlanningError(
                f"the penalty at a reading of {reading:g} is {per_hour!r}, which is not a finite number"
            )
        return per_hour * self.seconds / SECONDS_PER_HOUR


@dataclass(frozen=True)
class PlannedStep:
    """One step of a plan.

    Attributes:
        step (Step): the step as it was planned from
        option (Option): what the plan runs over it
        reading (float): the predicted reading at its end
        excursion (float): how far that lies outside the limits, times the step's hours
        cost (float): price x power x hours
        penalty (float): the step's penalty on that reading, times its hours
    """

    step: Step
    option: Option
    reading: float
    excursion: float
    cost: float
    penalty: float = 0.0


@dataclass(frozen=True)
class Plan:
    """A plan, from now to the end of its horizon.

    Attributes:
        start (float): the reading it was planned from
        steps (tuple): PlannedSteps, in order
    """

    start: float
    steps: tuple

    @property
    def cost(self):
        """Return the plan's total cost of power, its penalty apart.

        Returns:
            float: the sum of its steps' costs
        """
        return sum(planned.cost for planned in self.steps)

    @property
    def penalty(self):
        """Return the plan's total penalty on the reading.

        Returns:
            float: the sum of its steps' penalties, zero where there is no penalty
        """
        return sum(planned.penalty for planned in self.steps)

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

    @property
    def shortfall_at(self):
        """Return when the plan first expects the reading to be outside its limits.

        Returns:
            float or None: unix seconds at the end of the first step whose reading lies outside
            them, or None where the plan expects to stay within them throughout
        """
        for planned in self.steps:
            if planned.excursion > EXCURSION_TOLERANCE:
                return planned.step.start + planned.step.seconds
        return None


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


def _dwells(step, option):
    """Return how an option runs over a step: ``(seconds, outputs)`` per dwell, in order.

    Args:
        step (Step): the step
        option (Option): the option

    Returns:
        list: the dwells; one, of the option's own outputs, where it names none
    """
    if not option.dwells:
        return [(step.seconds, option.outputs)]
    return [(step.seconds * share, outputs) for share, outputs in option.dwells]


def _maps(model, step, option):
    """Return each of an option's dwells over a step as ``slope * reading + offset``, which the model is.

    Args:
        model (PlantModel): the plant
        step (Step): the step
        option (Option): the option

    Returns:
        list: ``(slope, offset)`` per dwell, in order
    """
    maps = []
    for seconds, outputs in _dwells(step, option):
        offset = model.step(0.0, outputs, step.inputs, seconds)
        maps.append((model.step(1.0, outputs, step.inputs, seconds) - offset, offset))
    return maps


def _advance(model, reading, step, option):
    """Return the reading at the end of each of an option's dwells over a step.

    Args:
        model (PlantModel): the plant
        reading (float): the reading at the step's start
        step (Step): the step
        option (Option): the option

    Returns:
        list: the readings, the last being the step's end
    """
    readings = []
    for seconds, outputs in _dwells(step, option):
        reading = model.step(reading, outputs, step.inputs, seconds)
        readings.append(reading)
    return readings


def _within(reading, step):
    """Return whether a reading lies within a step's limits, to rounding.

    Args:
        reading (float): the reading
        step (Step): the step

    Returns:
        bool: True where it does
    """
    low, high = _limits(step)
    return low - _ROUNDING <= reading <= high + _ROUNDING


def _back_through(model, step, option, region):
    """Return the readings at a step's start from which an option ends it in a set, within its limits throughout.

    The limits are applied at the end of every dwell, the step's own end included.

    Args:
        model (PlantModel): the plant
        step (Step): the step
        option (Option): the option
        region (list): sorted disjoint ``(low, high)`` pairs at the step's end

    Returns:
        list: sorted disjoint pairs
    """
    for slope, offset in reversed(_maps(model, step, option)):
        region = _union(_preimage(_intersect(region, *_limits(step)), slope, offset))
    return region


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


def _keepable(model, steps, bounds):
    """Return, per step boundary, the readings from which every later step can end within its limits.

    Worked backward exactly rather than on the grid: the model is affine in the reading and the
    limits are intervals, so each such set is a union of intervals. Knowing it exactly is what
    keeps the grid's blur out of the question the planner answers first.

    **A step whose options depend on the reading** - a gate or a cap that reads it - opens each
    option only from the readings where it is allowed, found by :func:`_where`, and the set from
    which that step keeps the limits is each option's preimage within its own. **A block** - a
    step that chooses and the steps that hold its choice - is worked back step by step with the
    one option, the limits applied at the end of each dwell of each step.

    Args:
        model (PlantModel): the plant
        steps (list): every Step
        bounds (list): from :func:`_envelope`, the readings reachable at each boundary; read
            where a step's options depend on the reading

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
            region = sets[last + 1]
            for index in range(last, first - 1, -1):
                region = _back_through(model, steps[index], option, region)
            if step.allowed is not None:
                low, high = bounds[first]
                where = _where(functools.partial(_allows, step.allowed, option), low, high)
                region = [piece for one in region for piece in _intersect(where, one[0], one[1])]
            pieces += region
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
        ends = [_advance(model, end, step, option)[-1] for option in step.options for end in (low, high)]
        # Each one, because min and max pass over a nan anywhere but first.
        if not all(math.isfinite(end) for end in ends):
            raise PlanningError("the model predicts a reading that is not a finite number within the horizon")
        bounds.append((min(ends), max(ends)))
    return bounds


def _grid_plan(model, reading, steps, bounds, points, deadline, clock):  # noqa: DOC503
    """Return the plan made on a grid of readings: unkeepable limits, a cost on the reading, or a penalty.

    The planner before the exact cost still to come, kept for the cases that cannot use it:
    a plan that cannot keep the limits from the reading now scores how far outside them it goes,
    which is not a piecewise constant, and neither is a cost or a penalty that reads the reading.
    It knows the devices' minimums only for the first step's options, and values the horizon's
    end at nothing.

    Raises rather than returning an empty or partial plan: a plan cut short scores its last
    steps as though nothing followed them, so it is not a cheaper version of the full one but
    a different and worse answer, and a caller is better off with something that needs no plan.

    Args:
        model (PlantModel): the plant
        reading (float): the reading now
        steps (list): the Steps
        bounds (list): from :func:`_bounds`
        points (int): readings in each step's grid
        deadline (float or None): as :func:`make_plan` takes it
        clock (callable): what ``deadline`` is measured on

    Returns:
        Plan: the plan

    Raises:
        PlanningError: as :func:`make_plan` says
    """
    blocks = _blocks(steps)
    keepable = _keepable(model, steps, bounds)
    grids = [_Grid(low, high, points) for low, high in bounds]
    affine = _Affine(model)
    # Backward, a block at a time: each grid reading's best outcome from there to the end. The
    # last boundary has nothing after it, so its scores stay zero; the boundaries inside a block
    # are never chosen at, so their grids stay unscored.
    for first, last in reversed(blocks):
        if deadline is not None and clock() > deadline:
            raise PlanningTimeout(
                f"planning did not finish in time: {len(steps) - 1 - last} of {len(steps)} steps scored"
            )
        here = grids[first]
        for position in range(here.count):
            best = _choose(affine, here.reading(position), steps[first : last + 1], grids[last + 1], keepable[last + 1])
            here.excursion[position], here.cost[position] = best.excursion, best.cost
    # Forward: from the actual reading, through the same affine maps the scores used, which agree
    # with stepping the model to rounding.
    planned, current = [], reading
    for first, last in blocks:
        best = _choose(affine, current, steps[first : last + 1], grids[last + 1], keepable[last + 1])
        for offset, step in enumerate(steps[first : last + 1]):
            planned.append(
                PlannedStep(
                    step=step,
                    option=best.option,
                    reading=best.ends[offset],
                    excursion=best.excursions[offset],
                    cost=best.costs[offset],
                    penalty=best.penalties[offset],
                )
            )
        current = best.end
    return Plan(start=reading, steps=tuple(planned))


def drift_of(model):
    """Return which way the plant's devices push the reading, so which way it drifts without them.

    Args:
        model (PlantModel): the plant

    Returns:
        int: 1 where every device with a term raises the reading, -1 where every one lowers it,
        and 0 where they push both ways or there are none, so no one way is "without them"
    """
    signs = {math.copysign(1, coefficient) for coefficient in model.devices.values() if coefficient}
    return int(signs.pop()) if len(signs) == 1 else 0


def _hull(points):
    """Return the lower convex hull of ``(place, power)`` points, left to right.

    Args:
        points (list): ``(place, power)`` pairs

    Returns:
        list: the hull's vertices, by place; one where every point has the same place
    """
    hull = []
    for point in sorted(points):
        if hull and point[0] - hull[-1][0] <= 1e-12 * max(1.0, abs(point[0])):
            # The same place: only the cheaper holds it, and sorting put that first.
            continue
        while len(hull) >= 2:
            (x1, y1), (x2, y2) = hull[-2], hull[-1]
            if (x2 - x1) * (point[1] - y1) - (point[0] - x1) * (y2 - y1) > 0:
                break
            hull.pop()
        hull.append(point)
    return hull


def _beyond(hull, place):
    """Return the least power at a place on a hull, carried on past its ends.

    Within the hull, the hull. Past an end the devices cannot reach, so the power is what more
    of the same would take: the end segment's slope carried on, where that asks for more power
    than the end. Where carrying it on would ask for less, the end is the least the devices draw,
    and less than that is not to be had, so the end's power holds.

    Args:
        hull (list): from :func:`_hull`
        place (float): the place

    Returns:
        tuple: (power, the nearest place on the hull, its power)
    """
    if len(hull) == 1:
        return hull[0][1], hull[0][0], hull[0][1]
    if place <= hull[0][0]:
        (x1, y1), (x2, y2) = hull[0], hull[1]
        end = (x1, y1)
    elif place >= hull[-1][0]:
        (x1, y1), (x2, y2) = hull[-2], hull[-1]
        end = (x2, y2)
    else:
        position = min(max(bisect.bisect_left([x for x, _ in hull], place), 1), len(hull) - 1)
        (x1, y1), (x2, y2) = hull[position - 1], hull[position]
        power = y1 + (y2 - y1) * (place - x1) / (x2 - x1)
        return power, place, power
    carried = y1 + (y2 - y1) * (place - x1) / (x2 - x1)
    return max(carried, end[1]), end[0], end[1]


def _outside(reading, step):
    """Return how far a reading lies outside a step's limits.

    Args:
        reading (float): the reading
        step (Step): the step

    Returns:
        float: the distance, zero inside them
    """
    distance = 0.0
    if step.lower is not None:
        distance += max(0.0, step.lower - reading)
    if step.upper is not None:
        distance += max(0.0, reading - step.upper)
    return distance


#: How many times the setpoint's search may widen, each time fourfold, before it stops and says
#: the cost is still falling at its edge.
HOLD_WIDENINGS = 12

#: The most times the setpoint's search halves the gap around the edge of the readings that cost
#: the least: enough to take the widest gap :data:`HOLD_WIDENINGS` allows down to rounding.
EDGE_HALVINGS = 100


@dataclass(frozen=True)
class Target:
    """The reading the control aims for, from :func:`cheapest_hold`.

    Attributes:
        reading (float): the reading
        unbounded (bool): True where the cost was still falling at the edge of the widest search,
            so there is no cheapest reading and ``reading`` is only where the search stopped
    """

    reading: float
    unbounded: bool = False


class _Holding:
    """What holding each reading over a step would cost, for :func:`cheapest_hold`.

    ``failures`` collects the PlanningErrors met costing readings, so that where none could be
    costed the last says why.
    """

    def __init__(self, model, step, reading):
        """Work out each option's drive once.

        Args:
            model (PlantModel): the plant
            step (Step): the step
            reading (float): the reading now, which ties go to the nearest of

        Raises:
            PlanningError: where the model has a term the step gives no value
        """
        self.step, self.reading = step, reading
        self.settles = model.self_rate != 0.0
        self.places = {}
        for option in step.options:
            try:
                drive = model.rate(0.0, option.outputs, step.inputs)
            except KeyError as exc:
                raise PlanningError(f"the model has a term for {exc.args[0]!r}, which the step gives no value") from exc
            # Where it settles the reading, or for a plant that does not settle, its drive.
            self.places[id(option)] = -drive / model.self_rate if self.settles else drive
        self.hull = _hull([(self.places[id(option)], option.power) for option in step.options])
        self.failures = []

    def key(self, reading):
        """Return how far outside the limits a reading is, and what holding it would cost an hour.

        The price is never cheaper beyond what the devices can hold than at its edge, so a price
        below zero does not send the target off past them.

        Args:
            reading (float): the reading

        Returns:
            tuple or None: (distance outside the limits, cost per hour); None where costing it
            failed, which is noted in ``failures``
        """
        step = self.step
        try:
            power, _, edge = _beyond(self.hull, reading if self.settles else 0.0)
            price = step.price_at(reading)
            cost = max(price * power, price * edge) + step.penalty_over(reading) * SECONDS_PER_HOUR / step.seconds
        except PlanningError as exc:
            self.failures.append(exc)
            return None
        return _outside(reading, step), cost

    def best(self, candidates):
        """Return the candidate keeping the limits best, then cheapest, then nearest the reading now.

        Args:
            candidates (collections.abc.Iterable): readings

        Returns:
            float or None: the reading; None where none could be costed
        """
        keyed = [(found, candidate) for candidate in candidates if (found := self.key(candidate)) is not None]
        if not keyed:
            return None
        least_outside = min(outside for (outside, _), _ in keyed)
        kept = [(cost, x) for (outside, cost), x in keyed if outside <= least_outside + EXCURSION_TOLERANCE]
        least_cost = min(cost for cost, _ in kept)
        tolerance = 1e-9 * max(1.0, abs(least_cost))
        return min((x for cost, x in kept if cost <= least_cost + tolerance), key=lambda x: abs(x - self.reading))

    def _ties(self, reading, best):
        """Return whether a reading keeps the limits and costs as little as the best does.

        Args:
            reading (float): the reading
            best (tuple): the best reading's key

        Returns:
            bool: True where it does; False where it could not be costed
        """
        found = self.key(reading)
        if found is None:
            return False
        # Tighter than `best`'s: the edge is found by halving, and a looser tie would let it
        # stop that much past a limit or a penalty's kink.
        tolerance = 1e-12 * max(1.0, abs(best[1]))
        return found[0] <= best[0] and found[1] <= best[1] + tolerance

    def edge(self, found, grid, drift):
        """Return the edge, on the side the devices push from, of the readings as cheap as one.

        Readings that all cost the least, such as every one a heater need not heat that carries no
        penalty, are one choice to the plan, and the edge it would let the reading fall to is the
        target. **Where the ties run to the end of the grid, the search carries on past it**,
        each reading tried fourfold further out, up to :data:`HOLD_WIDENINGS` times, since a
        penalty's kink may lie further below where the room settles than the grid reached. Only
        where they still tie there does nothing bound that side, and ``found`` stands.

        Args:
            found (float): the best reading found
            grid (list): the readings searched, lowest first
            drift (int): which way the devices push, 1 or -1

        Returns:
            float: the edge, or ``found`` where nothing bounds that side
        """
        best = self.key(found)
        if best is None:
            return found
        bracket = self._bracket(found, best, grid, drift)
        return found if bracket is None else self._halve(*bracket, best)

    def _bracket(self, found, best, grid, drift):
        """Return the last reading that ties with the best and the first past it that does not.

        Args:
            found (float): the best reading found
            best (tuple): its key
            grid (list): the readings searched, lowest first
            drift (int): which way the devices push, 1 or -1

        Returns:
            tuple or None: (tied, beyond); None where every reading tried ties
        """
        tied = found
        for candidate in sorted((x for x in grid if drift * (found - x) > 0), key=lambda x: drift * (found - x)):
            if not self._ties(candidate, best):
                return tied, candidate
            tied = candidate
        reach = (grid[-1] - grid[0]) or max(1.0, abs(found))
        for _ in range(HOLD_WIDENINGS):
            candidate = tied - drift * reach
            if not self._ties(candidate, best):
                return tied, candidate
            tied, reach = candidate, reach * 4
        return None

    def _halve(self, tied, beyond, best):
        """Return where the readings that tie with the best end, between one that does and one that does not.

        Halved until the gap is rounding: a penalty's kink, such as a margin below the dew point,
        lies there. A limit or a place an option settles the reading there is the edge exactly,
        rather than the last halving short of it.

        Args:
            tied (float): a reading that ties
            beyond (float): one past it that does not
            best (tuple): the best reading's key

        Returns:
            float: the edge
        """
        for _ in range(EDGE_HALVINGS):
            if abs(beyond - tied) <= 1e-12 * max(1.0, abs(tied)):
                break
            middle = (tied + beyond) / 2
            if self._ties(middle, best):
                tied = middle
            else:
                beyond = middle
        marks = [limit for limit in (self.step.lower, self.step.upper) if limit is not None]
        if self.settles:
            marks.extend(self.places.values())
        for mark in marks:
            if abs(mark - tied) <= abs(beyond - tied) + 1e-9 and self._ties(mark, best):
                return mark
        return tied


def _spread(low, high, points=GRID_POINTS):
    """Return readings spread evenly over a range, both ends included.

    Args:
        low (float): the lowest
        high (float): the highest
        points (int): how many

    Returns:
        list: the readings, lowest first
    """
    return [low + (high - low) * index / (points - 1) for index in range(points)]


def cheapest_hold(model, step, reading, drift=0):
    """Return the reading the control aims for: the one cheapest to hold, keeping the limits first.

    **The target, as ``pid.setpoint`` is the PID's: where the control would like the reading to
    be, whether or not the devices can take it there now.** That the plan cannot get there is
    what its ``shortfall`` says, and where it will get is its predicted reading.

    **What holding a reading costs** is the step's penalty on it plus its price times the least
    power that holds it there. The model is linear in the devices' outputs, so a share of time
    between options drives the reading at the shares' drive for the shares' power, and the least
    power at any drive is the lower convex hull of each option's ``(drive, power)``. For a plant
    that settles (``model_self`` not zero), holding a reading takes the drive that settles it
    there; for one that does not, it takes no drive at all, so every reading costs the same and
    the limits and penalty alone choose. **Every option counts**, whatever a gate or cap allows
    now: the target is where the control wants the reading, not where it may take it, and a gate
    that kept a heater off would otherwise make the readings it cannot reach look free. **Past
    what the devices can hold**, a reading costs
    what more of the same would: the hull's end carried on where that asks for more power, and
    the end's own power where it would ask for less, since the devices draw no less than that.
    Nor does a reading past them cost less than the edge they reach, so a price below zero holds
    the target at that edge rather than sending it off past it.

    Of all readings, those keeping the step's limits come first, then the cheapest. **Among
    readings that cost the same, the edge on the side the devices push from** (``drift``): the
    lowest a heater need not heat, so a room warm enough sits above its target rather than the
    target following the room. Where nothing bounds that side, or the devices push both ways, the
    one nearest the reading now. A reading whose price or penalty cannot be evaluated is passed
    over, as the plan never aims for it.

    The penalty is arbitrary, so it is read on :data:`GRID_POINTS` readings across a span
    holding the reading now, the limits and where each option settles, and the span is widened
    fourfold while the cheapest lies at its edge, up to :data:`HOLD_WIDENINGS` times; then twice
    more, as many readings again between those either side of the cheapest. A cost still falling at the edge of
    the widest span has no cheapest reading, which the Target says.

    Args:
        model (PlantModel): the plant, as planned with
        step (Step): the first step: its inputs, limits, price and penalty, and every option the
            ladder has
        reading (float): the reading now
        drift (int): which way the devices push, from :func:`drift_of`

    Returns:
        Target: the reading, and whether the search found a cheapest one

    Raises:
        PlanningError: where the model has a term the step gives no value, or no reading could be
            costed, saying why the last could not
    """
    holding = _Holding(model, step, reading)
    fixed = {reading} | {limit for limit in (step.lower, step.upper) if limit is not None}
    if holding.settles:
        fixed.update(holding.places.values())
    low, high = min(fixed), max(fixed)
    span = (high - low) or max(1.0, abs(reading))
    # A while rather than a for over the widenings, so the grid and what it found are bound on
    # every path out of it, not only when the loop body ran.
    widenings = 0
    while True:
        grid = _spread(low - span, high + span)
        found = holding.best(fixed | set(grid))
        if found is None:
            failure = holding.failures[-1]
            raise PlanningError(f"no reading the control could aim for can be costed: {failure}") from failure
        at_edge = found <= grid[0] or found >= grid[-1]
        if not at_edge or widenings == HOLD_WIDENINGS:
            break
        span *= 4
        widenings += 1
    # Finer, between the readings either side of the best, twice: a kink in the penalty falls
    # between the readings tried, and the setpoint would otherwise stop up to one short of it.
    spacing = (grid[-1] - grid[0]) / (GRID_POINTS - 1)
    for _ in range(2):
        # The set always holds the reading found above, which was costed, so a best exists.
        refined = holding.best(set(_spread(found - spacing, found + spacing)) | {found})
        if refined is not None:
            found = refined
        spacing *= 2 / (GRID_POINTS - 1)
    if drift and not at_edge:
        found = holding.edge(found, grid, drift)
    return Target(reading=found, unbounded=at_edge)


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
        costs (tuple): each step's own cost of power
        penalties (tuple): each step's own penalty
        excursion (float): the block's excursion plus the best still to come
        cost (float): the block's cost and penalty plus the best still to come
        inside (bool): whether every dwell within the block's steps, before each step's end,
            ended within that step's limits
    """

    option: Option
    ends: tuple
    excursions: tuple
    costs: tuple
    penalties: tuple
    excursion: float
    cost: float
    inside: bool = True

    @property
    def end(self):
        """Return the reading at the block's end.

        Returns:
            float: the reading
        """
        return self.ends[-1]


class _Affine:
    """Each option's dwells over each step as ``slope * reading + offset``, worked out once.

    The grid scores every option from every grid reading, and the model is affine in the
    reading, so each option's effect on a step is worked out once and applied to each reading:
    the same prediction, to rounding, as :func:`_advance`.
    """

    def __init__(self, model):
        """Hold the plant, and nothing worked out yet.

        Args:
            model (PlantModel): the plant
        """
        self.model = model
        # Keyed by identity: an Option holds a dict, so it cannot be hashed, and the steps and
        # options are the caller's own objects, alive for the whole plan.
        self._maps = {}

    def advance(self, reading, step, option):
        """Return the reading at the end of each of an option's dwells over a step.

        Args:
            reading (float): the reading at the step's start
            step (Step): the step
            option (Option): the option

        Returns:
            list: the readings, the last being the step's end
        """
        key = (id(step), id(option))
        maps = self._maps.get(key)
        if maps is None:
            maps = self._maps[key] = _maps(self.model, step, option)
        readings = []
        for slope, offset in maps:
            reading = slope * reading + offset
            readings.append(reading)
        return readings


def _score(affine, start, block, after, option):
    """Return one option from a reading over a block, scoring what follows from a grid.

    Args:
        affine (_Affine): the plant, as each option moves the reading over each step
        start (float): the reading at the block's start
        block (list): the block's Steps: one that chooses, and any that hold its choice
        after (_Grid): the scores of the boundary at the block's end
        option (Option): the option

    Returns:
        _Choice: the option and its scores

    Raises:
        PlanningError: where the model predicts a reading that is not a finite number
    """
    reading, ends, excursions, costs, penalties, inside = start, [], [], [], [], True
    for step in block:
        price = step.price_at(reading)
        readings = affine.advance(reading, step, option)
        reading = readings[-1]
        if not math.isfinite(reading):
            raise PlanningError("the model predicts a reading that is not a finite number within the horizon")
        inside = inside and all(_within(each, step) for each in readings[:-1])
        ends.append(reading)
        excursions.append(_excursion(reading, step))
        costs.append(price * option.power * step.seconds / SECONDS_PER_HOUR)
        penalties.append(step.penalty_over(reading))
    rest_excursion, rest_cost = after.score(reading)
    return _Choice(
        option,
        tuple(ends),
        tuple(excursions),
        tuple(costs),
        tuple(penalties),
        sum(excursions) + rest_excursion,
        sum(costs) + sum(penalties) + rest_cost,
        inside,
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
    if not choice.inside or not all(_within(end, step) for end, step in zip(choice.ends, block)):
        return False
    return _contains(keepable, choice.end)


def _choose(affine, start, block, after, keepable):
    """Return the best option from a reading over a block.

    **Where some option keeps the limits from here on, the cheapest of those**, decided by
    whether it keeps them across the block and ends in the exact set that can keep them after
    (``keepable``) rather than by the grid's interpolated excursion, so the grid's blur cannot
    make a plan that holds look like one that breaches. Otherwise the least excursion the scores
    show, then the least cost.

    Args:
        affine (_Affine): the plant, as each option moves the reading over each step
        start (float): the reading at the block's start
        block (list): the block's Steps
        after (_Grid): the scores of the boundary at the block's end
        keepable (list): the readings from which the limits can be kept after the block

    Returns:
        _Choice: the best option
    """
    scored = [_score(affine, start, block, after, option) for option in block[0].open_from(start)]
    keeping = [choice for choice in scored if _keeps(choice, block, keepable)]
    if keeping:
        best = min(keeping, key=lambda each: each.cost)
        return _Choice(best.option, best.ends, (0.0,) * len(block), best.costs, best.penalties, 0.0, best.cost)
    best = scored[0]
    for choice in scored[1:]:
        if _better(choice.excursion, choice.cost, best.excursion, best.cost):
            best = choice
    return best


@dataclass(frozen=True)
class Commitment:
    """How long a switch commits each device, across the one-cycle steps a plan starts with.

    A plan's leading steps are one cycle each, so each choice is committed for as long as it
    really is. A device whose ``min_transition_seconds`` is longer than a cycle commits the
    devices for longer than that once it switches, and a choice that would move it sooner is not
    one the devices can make: the plan carries, across those steps, which rung is in force and
    how many cycles each such device must still hold.

    Attributes:
        cycle_seconds (float): the control's cycle; the leading steps no longer than it are the
            ones planned with what is committed
        cycles (dict): device name -> the whole cycles a switch commits it to, for each switched
            device whose minimum is longer than a cycle
        rung (object): a rung that sets each device in ``cycles`` as it is now, as an Option's
            ``rung``; None where no rung does, which commits nothing
        remaining (dict): device name -> the whole cycles it must still hold from now
    """

    cycle_seconds: float
    cycles: dict
    rung: object = None
    remaining: dict = dataclasses.field(default_factory=dict)


#: Two costs closer than this, as a share of the larger, are the same cost: only rounding, from
#: costs summed along different paths. Ties are then broken by where the horizon ends.
COST_TOLERANCE = 1e-9

#: The most pieces one step's cost still to come may break into before planning gives up: far
#: beyond what the reachable readings need, something is wrong, and a plan that ran on would run late.
MAX_PIECES = 5000


def _same(one, other):
    """Return whether two costs are the same, to rounding.

    Args:
        one (float): a cost
        other (float): another

    Returns:
        bool: True where they are
    """
    return abs(one - other) <= COST_TOLERANCE * max(1.0, abs(one), abs(other))


class _CostToGo:
    """The least cost still to come from each reading at one boundary that can keep every later limit.

    **Exact, not interpolated.** The model is affine in the reading with a slope that depends on
    neither the outputs nor the inputs, and a cost that does not read the reading is a constant
    per option, so the cost still to come is ``slope * reading`` plus a piecewise constant: each
    option maps intervals of readings to intervals, and the least of piecewise constants is
    piecewise constant. ``slope`` is nonzero only where the horizon's end is given a value
    (:func:`_terminal`), and is the same whatever is chosen.

    Each piece is ``(low, high, cost, ahead)``: the readings it covers, the constant part of
    the cost, and where the plan from there ends the horizon, as ``gain * reading + ahead``. A
    reading in no piece cannot keep the limits.

    Attributes:
        pieces (list): the pieces, sorted and disjoint
        slope (float): the linear part of the cost
        gain (float): how the horizon's end moves with the reading here
        drift (int): which way the devices push, from :func:`drift_of`; ties in cost go to the plan
            that ends the horizon furthest that way
    """

    pieces: list
    slope: float
    gain: float
    drift: int

    def __init__(self, pieces, slope, gain, drift):
        """Hold one boundary's costs.

        Args:
            pieces (list): sorted disjoint pieces
            slope (float): the linear part of the cost
            gain (float): how the horizon's end moves with the reading
            drift (int): which way the devices push

        Raises:
            PlanningError: where there are more than :data:`MAX_PIECES` pieces
        """
        if len(pieces) > MAX_PIECES:
            raise PlanningError(f"the cost still to come breaks into more than {MAX_PIECES} pieces")
        self.pieces = pieces
        self.slope = slope
        self.gain = gain
        self.drift = drift
        self._lows = [piece[0] for piece in pieces]

    def _piece(self, reading):
        """Return the best piece covering a reading, to rounding, or None.

        Args:
            reading (float): the reading

        Returns:
            tuple or None: the piece
        """
        at = bisect.bisect_right(self._lows, reading) - 1
        best = None
        for piece in self.pieces[max(at - 1, 0) : at + 2]:
            if piece[0] - _ROUNDING <= reading <= piece[1] + _ROUNDING and (
                best is None or _ahead_of(piece, best, self.drift)
            ):
                best = piece
        return best

    def key(self, reading):
        """Return how good a reading is to be at: lower is better, or None where it cannot keep the limits.

        Args:
            reading (float): the reading

        Returns:
            tuple or None: (cost still to come, how far short of the furthest end it is, as a tie-break)
        """
        piece = self._piece(reading)
        if piece is None:
            return None
        return piece[2] + self.slope * reading, -self.drift * (self.gain * reading + piece[3])

    def back(self, slope, offset, cost, low, high):
        """Return these pieces as the readings a dwell earlier that reach them within a range.

        Args:
            slope (float): the dwell's slope
            offset (float): its offset
            cost (float): what the dwell costs
            low (float): the range's low end, which the dwell's end must keep
            high (float): its high end

        Returns:
            list: sorted disjoint pieces
        """
        pieces = []
        for start, end, total, ahead in self.pieces:
            start, end = max(start, low), min(end, high)
            if start > end:
                continue
            total += cost + self.slope * offset
            ahead += self.gain * offset
            if slope == 0.0:
                # A dwell long beside the plant's time constant forgets where it began.
                if start - _ROUNDING <= offset <= end + _ROUNDING:
                    return [(-math.inf, math.inf, total, ahead)]
                continue
            pieces.append(((start - offset) / slope, (end - offset) / slope, total, ahead))
        return pieces if slope > 0 else pieces[::-1]


def _ahead_of(piece, other, drift):
    """Return whether a piece beats another over the same readings.

    Cheaper wins. **Among equally cheap, the one that ends the horizon furthest the way the
    devices push**: the cost within a horizon is often the same whichever of two heaters runs,
    or whether a cycle's heat comes now or later, and the difference only shows beyond it.
    Further that way is more of the more effective heater, and heat put in later rather than
    lost on the way.

    Args:
        piece (tuple): a piece
        other (tuple): another
        drift (int): which way the devices push

    Returns:
        bool: True where it does
    """
    if not _same(piece[2], other[2]):
        return piece[2] < other[2]
    return drift * piece[3] > drift * other[3] + _ROUNDING


def _better_key(key, other):
    """Return whether one :meth:`_CostToGo.key` beats another.

    Args:
        key (tuple): (cost, tie-break)
        other (tuple): the same

    Returns:
        bool: True where it does
    """
    if not _same(key[0], other[0]):
        return key[0] < other[0]
    return key[1] < other[1] - _ROUNDING


def _lowest(lists, drift):
    """Return the best of several sets of pieces at each reading, as one sorted disjoint set.

    **Swept once, with the pieces covering the stretch so far in a heap**, best first: a piece
    joins at its low end, and one whose high end has passed is dropped when it reaches the top.
    Comparing every option at every edge instead was most of a plan's time. Best is cheapest,
    costs within :data:`COST_TOLERANCE` of each other counting as equal, then furthest the devices' way to
    rounding, then the earlier option, as :func:`_ahead_of` decides. Both are compared rounded, so
    a tie can split at a rounding boundary, which only costs the tie-break.

    Args:
        lists (list): sorted disjoint pieces per option
        drift (int): which way the devices push

    Returns:
        list: the pieces
    """
    pieces = sorted(((piece, index) for index, each in enumerate(lists) for piece in each), key=lambda one: one[0][0])
    edges = sorted({edge for piece, _ in pieces for edge in piece[:2]})
    heap, found, joined, previous = [], [], 0, None
    for left, right in zip(edges, edges[1:]):
        while joined < len(pieces) and pieces[joined][0][0] <= left:
            piece, index = pieces[joined]
            cost = round(piece[2] / COST_TOLERANCE)
            ahead = round(-drift * piece[3] / _ROUNDING)
            heapq.heappush(heap, (cost, ahead, index, piece))
            joined += 1
        while heap and heap[0][3][1] < right:
            heapq.heappop(heap)
        if not heap:
            continue
        best = heap[0][3]
        last = found[-1] if found else None
        # The same piece as the stretch before, which it usually is, extends it without comparing.
        if last and last[1] == left and (best is previous or all(_same(a, b) for a, b in zip(last[2:], best[2:]))):
            found[-1] = (last[0], right) + last[2:]
        else:
            found.append((left, right) + best[2:])
        previous = best
    return found


def _clip(pieces, intervals):
    """Return pieces cut to a set of readings.

    Args:
        pieces (list): sorted disjoint pieces
        intervals (list): sorted disjoint ``(low, high)`` pairs

    Returns:
        list: sorted disjoint pieces
    """
    return [(a, b) + piece[2:] for piece in pieces for a, b in _intersect(intervals, piece[0], piece[1])]


def _reach(pieces, bounds):
    """Return pieces cut to the readings the plant can be at by a boundary.

    No plan is ever made from anywhere else, and each step back stretches the pieces further
    out, so uncut most of them would describe readings that cannot happen.

    Args:
        pieces (list): sorted disjoint pieces
        bounds (tuple): (low, high), from :func:`_envelope`

    Returns:
        list: sorted disjoint pieces
    """
    low, high = bounds
    margin = _ROUNDING * max(1.0, abs(low), abs(high))
    low, high = low - margin, high + margin
    cut = []
    for piece in pieces:
        start, end = max(piece[0], low), min(piece[1], high)
        if start <= end:
            cut.append((start, end) + piece[2:])
    return cut


def _option_back(model, after, block, option, bounds):
    """Return the readings at a block's start from which an option keeps its limits, with their costs.

    Args:
        model (PlantModel): the plant
        after (_CostToGo): the costs at the block's end
        block (list): the block's Steps
        option (Option): the option, run for the whole block
        bounds (tuple): the readings reachable at the block's start

    Returns:
        list: sorted disjoint pieces at the block's start
    """
    costs = after
    for step in reversed(block):
        maps = _maps(model, step, option)
        spent = step.price * option.power * step.seconds / SECONDS_PER_HOUR
        for position in range(len(maps) - 1, -1, -1):
            slope, offset = maps[position]
            pieces = costs.back(slope, offset, spent if position == 0 else 0.0, *_limits(step))
            costs = _CostToGo(pieces, costs.slope * slope, costs.gain * slope, costs.drift)
    pieces = costs.pieces
    if block[0].allowed is not None:
        pieces = _clip(pieces, _where(functools.partial(_allows, block[0].allowed, option), *bounds))
    return _reach(pieces, bounds)


def _carried(model, steps, blocks, end):
    """Return the slope and gain of the cost still to come at each block's start.

    Neither depends on what is chosen: each is the end's times every dwell's slope since, and a
    dwell's slope is the model's over its length whatever runs.

    Args:
        model (PlantModel): the plant
        steps (list): every Step
        blocks (list): from :func:`_blocks`
        end (_CostToGo): the costs at the horizon's end

    Returns:
        dict: boundary -> (slope, gain)
    """
    carried = {len(steps): (end.slope, end.gain)}
    for first, last in reversed(blocks):
        slope, gain = carried[last + 1]
        for step in steps[first : last + 1]:
            for factor, _ in _maps(model, step, step.options[0]):
                slope, gain = slope * factor, gain * factor
        carried[first] = (slope, gain)
    return carried


def _on_time(deadline, clock, steps, last) -> None:  # noqa: DOC503
    """Raise where planning has run past its deadline.

    Args:
        deadline (float or None): as :func:`make_plan` takes it
        clock (callable): what it is measured on
        steps (list): every Step
        last (int): the last step scored so far, counting back from the end

    Raises:
        PlanningError: where the deadline has passed
    """
    if deadline is not None and clock() > deadline:
        raise PlanningTimeout(f"planning did not finish in time: {len(steps) - 1 - last} of {len(steps)} steps scored")


def _terminal(model, steps, drift):
    """Return the value of the reading the horizon ends at: what it would cost to put back.

    **Without one, the end is gamed.** Nothing after the horizon is planned, so a plan that lets
    the reading sag over its last steps saves their cost and leaves the next plan to pay it.

    **Where the devices' free options cannot hold the limit they push away from** - the floor,
    for a plant they heat - every unit of reading the horizon ends above it saves running them
    later, and every unit below costs it. That is valued at the cheapest any option delivers a
    unit at that limit, at the last step's price and inputs: the rate it adds over the free
    option's, against what it draws. Where the free options hold the limit, nothing need be
    spent later and the end is worth nothing; so too where the devices push both ways, the
    last step has no such limit or its price is not positive, or no option draws nothing.

    Args:
        model (PlantModel): the plant
        steps (list): every Step
        drift (int): which way the devices push

    Returns:
        _CostToGo: the costs at the horizon's end
    """
    last = steps[-1]
    limit = {1: last.lower, -1: last.upper}.get(drift)
    unit = 0.0
    options = next(step for step in reversed(steps) if not step.holds).options
    free = [option for option in options if option.power == 0]
    if limit is not None and last.price > 0 and free:
        base = max(drift * model.rate(limit, option.outputs, last.inputs) for option in free)
        if base < 0:
            prices = []
            for option in options:
                lift = drift * model.rate(limit, option.outputs, last.inputs) - base
                if option.power > 0 and lift > 0:
                    prices.append(last.price * option.power / lift)
            unit = min(prices, default=0.0)
    return _CostToGo([(-math.inf, math.inf, 0.0, 0.0)], -drift * unit, 1.0, drift)


class _Commitments:
    """The states a plan's one-cycle steps can be in: each long device's state and lock.

    **Keyed by what a move commits, not by the rung.** Two rungs that leave every device whose
    minimum is longer than a cycle as it is lead to the same choices from then on, so the state
    is those devices' outputs and how many cycles each must still hold. With one such device it
    is four states whatever the ladder, where keying by rung multiplied them by every rung and
    mix a cycle offers. Where no device's minimum is longer than a cycle there is one state.
    """

    def __init__(self, steps, commitment):
        """Work out how many leading steps are one cycle, and what each move commits.

        Args:
            steps (list): every Step
            commitment (Commitment or None): what is committed now; None plans every step alike
        """
        self.fine = 0
        if commitment is not None:
            limit = commitment.cycle_seconds * (1 + 1e-9)
            while self.fine < len(steps) and steps[self.fine].seconds <= limit:
                self.fine += 1
        self.devices = sorted(commitment.cycles) if commitment is not None else []
        self.cycles = dict(commitment.cycles) if commitment is not None else {}
        now = None
        if commitment is not None and commitment.rung is not None:
            for step in steps[: self.fine]:
                now = next((option for option in step.options if option.rung == commitment.rung), None)
                if now is not None:
                    break
        remaining = commitment.remaining if commitment is not None else {}
        self.start = (
            None if now is None else self._held(now),
            tuple(max(0, int(remaining.get(device, 0))) for device in self.devices),
        )

    def _held(self, option):
        """Return what an option sets each long device to.

        Args:
            option (Option): the option

        Returns:
            tuple: one output per long device
        """
        return tuple(option.outputs.get(device) for device in self.devices)

    def reachable(self, steps, blocks):
        """Return the states the plan can be in at the start of each block within the one-cycle steps.

        Args:
            steps (list): every Step
            blocks (list): from :func:`_blocks`

        Returns:
            dict: block's first step -> set of states
        """
        found, current = {}, {self.start}
        for first, last in blocks:
            if first >= self.fine:
                break
            found[first] = current
            current = {
                after for state in current for _, after in self.moves(state, steps[first].options, last - first + 1)
            }
        return found

    def moves(self, state, options, length):
        """Return the options open from a state, and the state each leaves after a block.

        A switch to or from the state the devices are left in while the control may not act is
        forced, as it is in the present, so it commits nothing.

        Args:
            state (tuple): (the long devices' outputs, or None where they are not known; locks)
            options (list): the Options the block's first step offers
            length (int): how many one-cycle steps the block runs for

        Returns:
            list: (Option, state after) pairs
        """
        current, locks = state
        found = []
        free = (0,) * len(self.devices)
        for option in options:
            held = self._held(option)
            if current is None or option.rung is None:
                found.append((option, (held, free)))
                continue
            changing = [was != now for was, now in zip(current, held)]
            if any(lock > 0 and change for lock, change in zip(locks, changing)):
                continue
            after = tuple(
                max(0, (self.cycles[device] if change else lock) - length)
                for device, change, lock in zip(self.devices, changing, locks)
            )
            found.append((option, (held, after)))
        return found


def _costs_to_go(model, steps, bounds, commitments, drift, deadline, clock):  # noqa: DOC502
    """Return the cost still to come at every boundary, backward from the horizon's end.

    Within the one-cycle steps there is one set per state the plan can be in there.

    Args:
        model (PlantModel): the plant
        steps (list): every Step
        bounds (list): from :func:`_bounds`
        commitments (_Commitments): the states of the one-cycle steps
        drift (int): which way the devices push
        deadline (float or None): as :func:`make_plan` takes it
        clock (callable): what ``deadline`` is measured on

    Returns:
        tuple: (boundary -> _CostToGo after the one-cycle steps, (boundary, state) -> _CostToGo
        within them, the blocks)

    Raises:
        PlanningError: where the deadline passes, or a set breaks into too many pieces
    """
    blocks = _blocks(steps)
    end = _terminal(model, steps, drift)
    if end is None or end.slope == 0.0:
        end = _CostToGo([(-math.inf, math.inf, 0.0, 0.0)], 0.0, 1.0, drift)
    later, within = {len(steps): end}, {}
    states = commitments.reachable(steps, blocks)
    carried = _carried(model, steps, blocks, end)

    def after(boundary, state):
        return within.get((boundary, state)) or later[boundary]

    for first, last in reversed(blocks):
        _on_time(deadline, clock, steps, last)
        block = steps[first : last + 1]
        if first in states:
            choices = {
                state: [
                    (option, after(last + 1, moved))
                    for option, moved in commitments.moves(state, block[0].options, len(block))
                ]
                for state in states[first]
            }
        else:
            choices = {None: [(option, later[last + 1]) for option in block[0].options]}
        for state, pairs in choices.items():
            pieces = _lowest(
                [_option_back(model, costs, block, option, bounds[first]) for option, costs in pairs], drift
            )
            costs = _CostToGo(pieces, *carried[first], drift)
            if state is None:
                later[first] = costs
            else:
                within[(first, state)] = costs
    return later, within, blocks


def make_plan(model, reading, steps, points=GRID_POINTS, deadline=None, clock=time.monotonic, commitment=None):  # noqa: DOC502
    """Return the plan that keeps the reading within its limits wherever it can, most cheaply.

    **Where the limits can be kept from the reading now, exactly**: the cost still to come at
    every boundary is worked backward as :class:`_CostToGo`, the horizon's end valued by
    :func:`_terminal`, and the plan follows it forward from the reading, stepping the model
    exactly. Each choice is the cheapest that keeps every limit at the end of every dwell and
    leaves the reading where the rest can; ties go to the plan that ends the horizon furthest
    the way the devices push. Across the leading one-cycle steps the plan knows which rung is in
    force and how long each device a switch commits must still hold (``commitment``).

    **Otherwise on a grid** (:func:`_grid_plan`): where the limits cannot be kept from the
    reading now, as close as the plant can come, and where a cost reads the reading or there is
    a penalty.

    Raises rather than returning an empty or partial plan: a plan cut short scores its last
    steps as though nothing followed them, so it is not a cheaper version of the full one but
    a different and worse answer, and a caller is better off with something that needs no plan.

    Args:
        model (PlantModel): the plant, with a term for every input and device any step names
            (and none it does not)
        reading (float): the reading now
        steps (list): the Steps, in order, each beginning where the last ends
        points (int): readings in each step's grid, where the grid is used
        deadline (float or None): the ``clock()`` value by which planning must finish, or None
            for no limit
        clock (callable): what ``deadline`` is measured on, injectable for tests
        commitment (Commitment or None): what the devices are committed to now; None plans
            every step without the devices' minimums

    Returns:
        Plan: the plan

    Raises:
        PlanningError: where there are no steps, a step offers nothing to do, the model cannot
            step one of them, it predicts a reading that is not a number, a value a step carries
            is not a number, the readings that can keep the limits break into more than
            :data:`MAX_INTERVALS` pieces or their costs into more than :data:`MAX_PIECES`, or
            the deadline passes
    """
    steps = list(steps)
    bounds = _bounds(model, reading, steps)
    if any(step.pricing is not None or step.penalty is not None for step in steps):
        return _grid_plan(model, reading, steps, bounds, points, deadline, clock)
    drift = drift_of(model)
    commitments = _Commitments(steps, commitment)
    later, within, blocks = _costs_to_go(model, steps, bounds, commitments, drift, deadline, clock)
    try:
        planned = _follow(model, reading, steps, blocks, commitments, later, within)
    except _Unkept:
        return _grid_plan(model, reading, steps, bounds, points, deadline, clock)
    return Plan(start=reading, steps=tuple(planned))


class _Unkept(PlanningError):
    """No option keeps the limits from where the plan has reached: for :func:`make_plan` to plan on the grid.

    Caught where it is raised from and never seen beyond it; a PlanningError only so that any
    caller that did see it would treat it as no plan.
    """


def _follow(model, reading, steps, blocks, commitments, later, within):
    """Return the plan stepped forward from the reading, each block's choice the best the costs show.

    Args:
        model (PlantModel): the plant
        reading (float): the reading now
        steps (list): every Step
        blocks (list): from :func:`_blocks`
        commitments (_Commitments): the states of the one-cycle steps
        later (dict): from :func:`_costs_to_go`
        within (dict): from :func:`_costs_to_go`

    Returns:
        list: the PlannedSteps

    Raises:
        _Unkept: where no option keeps the limits, which only the readings' rounding can lead
            to, since the plan starts in a set it can keep them from
    """
    if (within.get((0, commitments.start)) or later[0]).key(reading) is None:
        raise _Unkept()
    planned, current, state = [], reading, commitments.start
    for first, last in blocks:
        block = steps[first : last + 1]
        open_ = block[0].open_from(current)
        moves = commitments.moves(state, open_, len(block)) if first < commitments.fine else [(o, state) for o in open_]
        best = None
        for option, moved in moves:
            ends, kept = [], True
            for step in block:
                readings = _advance(model, ends[-1] if ends else current, step, option)
                kept = kept and all(_within(each, step) for each in readings)
                ends.append(readings[-1])
            rest = (within.get((last + 1, moved)) or later[last + 1]).key(ends[-1]) if kept else None
            if rest is None:
                continue
            costs = [step.price * option.power * step.seconds / SECONDS_PER_HOUR for step in block]
            key = (sum(costs) + rest[0], rest[1])
            if best is None or _better_key(key, best[0]):
                best = (key, option, moved, ends, costs)
        if best is None:
            raise _Unkept()
        _, option, state, ends, costs = best
        planned += [
            PlannedStep(step=step, option=option, reading=end, excursion=0.0, cost=cost)
            for step, end, cost in zip(block, ends, costs)
        ]
        current = ends[-1]
    return planned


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
