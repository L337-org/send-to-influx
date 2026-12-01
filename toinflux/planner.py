"""Planning a control's output ahead: which rung each future step should run, and what follows.

Given a fitted :class:`~toinflux.plant_model.PlantModel`, the reading now, and a list of future
steps - each with the inputs expected over it, the limits the reading must stay within, the
price of drawing power, and the rungs the control may run - :func:`make_plan` finds the
sequence of rungs that keeps the predicted reading within the limits wherever the plant can,
and among the sequences that do equally well at that, the cheapest.

**Within the limits first, then cost.** The two are compared in that order rather than added
with a weight, because no weight is right for every plant: a price in pence and an excursion in
degree-hours have no common scale, and a weight small enough to let cost matter is large enough
for some price to buy an excursion. A step's excursion is how far its end reading lies outside
the limits, times the step's length in hours.

**Solved by dynamic programming over a grid of readings**, one grid per step spanning every
reading the plant can reach by then, in pure Python: the problem is a few hundred readings by a
handful of rungs by a hundred or so steps, and a compiled solver would cost the ``.deb`` its
single architecture-independent build. The grid only scores what follows a step; the trajectory
itself is stepped through the model exactly, so the predicted readings are the model's own and
not rounded to the grid.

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
import math
import time
from dataclasses import dataclass

from toinflux.exceptions import ToInfluxError
from toinflux.plant_model import SECONDS_PER_HOUR

#: Readings in each step's grid. Enough that the spacing is a small fraction of any band an
#: author would write, few enough that a day of fifteen-minute steps plans in well under a
#: second; measured, not guessed, by ``tests/test_planner.py::TestTiming``.
GRID_POINTS = 121

#: Two excursions closer than this, in reading-hours, are the same excursion, and cost decides.
#: Interpolating the grid leaves noise of about this size in a total that should be zero.
EXCURSION_TOLERANCE = 1e-6


class PlanningError(ToInfluxError):
    """No plan could be made, and why.

    Not a configuration fault and not a failed cycle: the caller runs the control on its
    ordinary setpoint rule instead, and records the reason this carries.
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
        options (tuple): the Options open over the step: every rung the control may run, or
            only the state it is left in where it may not act
    """

    start: float
    seconds: float
    inputs: dict
    lower: object
    upper: object
    price: float
    options: tuple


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
    """

    start: float
    steps: tuple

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


class _Grid:
    """The readings one step's outcomes are scored at, and the scores themselves."""

    def __init__(self, low, high, points):
        """Lay out the readings.

        Args:
            low (float): the lowest reading the plant can be at by this step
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

        A reading off the grid's ends is scored at the nearest end; the grid spans every
        reading the plant can reach, so that is only rounding.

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
    """
    bounds = [(reading, reading)]
    for step in steps:
        low, high = bounds[-1]
        ends = [
            model.step(end, option.outputs, step.inputs, step.seconds) for option in step.options for end in (low, high)
        ]
        bounds.append((min(ends), max(ends)))
    return bounds


def make_plan(model, reading, steps, points=GRID_POINTS, deadline=None, clock=time.monotonic):
    """Return the plan that keeps the reading within its limits wherever it can, most cheaply.

    Raises rather than returning an empty or partial plan: a plan cut short scores its last
    steps as though nothing followed them, so it is not a cheaper version of the full one but
    a different and worse answer, and the caller is better off on its ordinary setpoint rule.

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
            step one of them, it predicts a reading that is not a number, or the deadline passes
    """
    steps = list(steps)
    grids = _grids(model, reading, steps, points)
    # Backward: each grid reading's best outcome from there to the end. The last boundary has
    # nothing after it, so its scores stay zero.
    for index in reversed(range(len(steps))):
        if deadline is not None and clock() > deadline:
            raise PlanningError(f"planning did not finish in time: {len(steps) - index} of {len(steps)} steps scored")
        here = grids[index]
        for position in range(here.count):
            best = _best_option(model, here.reading(position), steps[index], grids[index + 1])
            here.excursion[position], here.cost[position] = best.excursion, best.cost
    # Forward: from the actual reading, stepping the model exactly, choosing each step's option
    # by the scores of what follows it.
    planned, current = [], reading
    for index, step in enumerate(steps):
        best = _best_option(model, current, step, grids[index + 1])
        planned.append(
            PlannedStep(
                step=step, option=best.option, reading=best.end, excursion=best.own_excursion, cost=best.own_cost
            )
        )
        current = best.end
    return Plan(start=reading, steps=tuple(planned))


def _grids(model, reading, steps, points):
    """Return the grid for each step boundary, after checking the steps can be planned at all.

    Args:
        model (PlantModel): the plant
        reading (float): the reading now
        steps (list): the Steps
        points (int): readings in each grid

    Returns:
        list: one _Grid per step boundary, the first being the reading now

    Raises:
        PlanningError: as :func:`make_plan` says, for everything but the deadline
    """
    if not steps:
        raise PlanningError("there are no steps to plan: the horizon is shorter than one step")
    for position, step in enumerate(steps):
        if not step.options:
            raise PlanningError(f"step {position} offers nothing to run")
    try:
        bounds = _envelope(model, reading, steps)
    except KeyError as exc:
        raise PlanningError(f"the model has a term for {exc.args[0]!r}, which no step gives a value") from exc
    if not all(math.isfinite(value) for pair in bounds for value in pair):
        raise PlanningError("the model predicts a reading that is not a finite number within the horizon")
    return [_Grid(low, high, points) for low, high in bounds]


@dataclass(frozen=True)
class _Choice:
    """The best option from one reading over one step, and what it leads to.

    Attributes:
        option (Option): the option
        end (float): the reading at the step's end
        own_excursion (float): the step's own excursion
        own_cost (float): the step's own cost
        excursion (float): the step's excursion plus the best still to come
        cost (float): the step's cost plus the best still to come
    """

    option: Option
    end: float
    own_excursion: float
    own_cost: float
    excursion: float
    cost: float


def _best_option(model, start, step, after):
    """Return the best option from a reading over a step, scoring what follows from a grid.

    Args:
        model (PlantModel): the plant
        start (float): the reading at the step's start
        step (Step): the step
        after (_Grid): the scores of the boundary at the step's end

    Returns:
        _Choice: the best option
    """
    hours = step.seconds / SECONDS_PER_HOUR
    best = None
    for option in step.options:
        end = model.step(start, option.outputs, step.inputs, step.seconds)
        rest_excursion, rest_cost = after.score(end)
        own_excursion, own_cost = _excursion(end, step), step.price * option.power * hours
        excursion, cost = own_excursion + rest_excursion, own_cost + rest_cost
        if best is None or _better(excursion, cost, best.excursion, best.cost):
            best = _Choice(option, end, own_excursion, own_cost, excursion, cost)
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
    moment where it begins at or before it and the next slot would begin after it.

    Args:
        series (dict): lead hours -> ``(unix seconds, value)`` tuples, oldest first
        moment (float): unix seconds

    Returns:
        tuple or None: ``(value, lead hours)``, or None where no lead time reaches the moment
    """
    for lead in sorted(series):
        points = series[lead]
        spacing = forecast_spacing(points)
        if spacing is None:
            continue
        stamps = [stamp for stamp, _ in points]
        at = bisect.bisect_right(stamps, moment) - 1
        if at < 0:
            continue
        stamp, value = points[at]
        if moment < stamp + spacing:
            return value, lead
    return None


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
