"""Tests for toinflux/planner.py: planning a control's output ahead.

Every plant here is synthetic, and of a different kind, because the planner must assume
nothing about which way a device pushes or which side of the reading a limit is on: a heater
against a lower limit, a cooler against an upper one, a band with both, and prices that vary
through the horizon, including below zero.
"""

import dataclasses
import itertools
import math
import random
import sys
import time
from collections.abc import Callable, Iterable

import pytest

from toinflux import planner
from toinflux.plant_model import PlantModel
from toinflux.planner import (
    Commitment,
    Option,
    PlanningError,
    Step,
    draw,
    forecast_reach,
    forecast_value,
    make_plan,
)

QUARTER = 900.0

OFF = Option(rung=0, outputs={"unit": 0.0}, power=0.0)
ON = Option(rung=1, outputs={"unit": 1.0}, power=1.0)


def steps(
    count,
    prices: Callable[[int], float] | float,
    lower=None,
    upper=None,
    inputs=None,
    options: Iterable[Option] | Callable[[int], Iterable[Option]] = (OFF, ON),
    seconds=QUARTER,
):
    """Return a horizon of equal steps.

    Args:
        count (int): how many
        prices (callable or float): step index -> price, or one price throughout
        lower (float or None): the lower limit throughout
        upper (float or None): the upper limit throughout
        inputs (dict or None): every step's inputs
        options (tuple or callable): every step's options, or step index -> its options
        seconds (float): each step's length

    Returns:
        list: Steps
    """
    price = prices if callable(prices) else (lambda _: prices)
    offered = options if callable(options) else (lambda _: options)
    return [
        Step(
            start=index * seconds,
            seconds=seconds,
            inputs=dict(inputs or {}),
            lower=lower,
            upper=upper,
            price=price(index),
            options=tuple(offered(index)),
        )
        for index in range(count)
    ]


def heater():
    """A room losing heat toward 0 degrees with a time constant of 4 hours, and a heater able to
    hold it 8 degrees above that."""
    return PlantModel(constant=0.0, self_rate=-0.25, devices={"unit": 2.0}, inputs={})


def cooler():
    """A store warming toward 25 degrees with a time constant of 5 hours, and a cooler able to
    hold it at 2.5 degrees."""
    return PlantModel(constant=5.0, self_rate=-0.2, devices={"unit": -4.5}, inputs={})


def runs(plan):
    """Return which steps a plan runs the device in.

    Args:
        plan (Plan): the plan

    Returns:
        list: one bool per step
    """
    return [planned.option is ON for planned in plan.steps]


class TestAHeaterAgainstALowerLimit:
    def test_it_heats_only_as_much_as_the_limit_needs(self):
        plan = make_plan(heater(), 6.0, steps(32, 10.0, lower=5.0))
        assert plan.excursion == pytest.approx(0.0, abs=1e-6)
        assert min(planned.reading for planned in plan.steps) >= 5.0 - 0.05
        # Holding 5 above 0 needs five eighths of the heater's 8 degrees of lift on average, so
        # the plan runs it about that share of the time, not all of it.
        assert 0.5 < sum(runs(plan)) / len(plan.steps) < 0.75

    def test_it_heats_in_the_cheap_steps_ahead_of_the_dear_ones(self):
        """Cheap for the first two hours, dear for the next six: the room is warmed while it is
        cheap so that it can coast through as much of the dear stretch as the limit allows."""
        prices = lambda index: 1.0 if index < 8 else 30.0  # noqa: E731
        plan = make_plan(heater(), 6.0, steps(32, prices, lower=5.0))
        assert plan.excursion == pytest.approx(0.0, abs=1e-6)
        on = runs(plan)
        assert all(on[:8]), "it should heat throughout the cheap stretch"
        assert sum(on[8:]) < sum(make_plan_runs_flat()[8:])

    def test_it_runs_nothing_where_the_limit_holds_without_it(self):
        plan = make_plan(heater(), 20.0, steps(8, 10.0, lower=5.0))
        assert not any(runs(plan))
        assert plan.cost == 0.0

    def test_where_the_limit_cannot_be_held_it_comes_as_close_as_it_can(self):
        """Ten degrees above zero is past what the heater can hold, so the plan runs it
        throughout: the least excursion beats any saving."""
        plan = make_plan(heater(), 6.0, steps(16, 50.0, lower=10.0))
        assert all(runs(plan))
        assert plan.excursion > 0.0


def make_plan_runs_flat():
    """Return which steps the heater runs in at a flat price, for comparison.

    Returns:
        list: one bool per step
    """
    return runs(make_plan(heater(), 6.0, steps(32, 10.0, lower=5.0)))


class TestACoolerAgainstAnUpperLimit:
    def test_it_keeps_the_reading_down_with_a_device_that_lowers_it(self):
        plan = make_plan(cooler(), 6.0, steps(32, 10.0, upper=8.0))
        assert plan.excursion == pytest.approx(0.0, abs=1e-6)
        assert max(planned.reading for planned in plan.steps) <= 8.0 + 0.05
        assert any(runs(plan)) and not all(runs(plan))

    def test_it_cools_ahead_of_a_dear_stretch(self):
        prices = lambda index: 1.0 if index < 8 else 30.0  # noqa: E731
        plan = make_plan(cooler(), 7.0, steps(32, prices, upper=8.0))
        assert plan.excursion == pytest.approx(0.0, abs=1e-6)
        assert all(runs(plan)[:8])


class TestABandWithBothLimits:
    def test_it_keeps_the_reading_between_them(self):
        plan = make_plan(heater(), 3.0, steps(32, 10.0, lower=4.0, upper=6.0))
        # Starting below the band: the first steps cannot help being outside it.
        settled = [planned.reading for planned in plan.steps[4:]]
        assert min(settled) >= 4.0 - 0.05
        assert max(settled) <= 6.0 + 0.05

    def test_power_that_pays_is_used_up_to_the_upper_limit_and_no_further(self):
        """A negative price is power better used than not, such as an export that would
        otherwise be wasted. The plan runs the heater through it, but not past the band."""
        prices = lambda index: -5.0 if 4 <= index < 12 else 10.0  # noqa: E731
        plan = make_plan(heater(), 5.0, steps(24, prices, lower=4.0, upper=7.0))
        assert plan.excursion == pytest.approx(0.0, abs=1e-6)
        on = runs(plan)
        assert sum(on[4:12]) >= 4, "it should run while running pays"
        assert max(planned.reading for planned in plan.steps) <= 7.0 + 0.05
        assert plan.cost < make_plan(heater(), 5.0, steps(24, 10.0, lower=4.0, upper=7.0)).cost


class TestWhenTwoPlansBothKeepTheLimits:
    def test_the_cheaper_one_is_chosen(self):
        """Either step would do; the plan picks the cheap one."""
        prices = lambda index: 20.0 if index == 0 else 2.0  # noqa: E731
        plan = make_plan(heater(), 5.6, steps(4, prices, lower=5.0))
        assert runs(plan)[0] is False
        assert plan.excursion == pytest.approx(0.0, abs=1e-6)

    def test_a_cheaper_rung_is_chosen_over_a_dearer_one_that_does_the_same_job(self):
        frugal = Option(rung=1, outputs={"unit": 1.0}, power=1.0)
        wasteful = Option(rung=2, outputs={"unit": 1.0}, power=3.0)
        plan = make_plan(heater(), 4.0, steps(4, 10.0, lower=5.0, options=(OFF, frugal, wasteful)))
        assert all(planned.option is not wasteful for planned in plan.steps)


def exhaustive(model, reading, horizon):
    """Return the best (excursion, cost) over every sequence of options, by trying them all.

    Args:
        model (PlantModel): the plant
        reading (float): the reading now
        horizon (list): the Steps

    Returns:
        tuple: (excursion, cost)
    """
    best = None
    for sequence in itertools.product(*(step.options for step in horizon)):
        current, excursion, cost, open_ = reading, 0.0, 0.0, True
        for index, (step, option) in enumerate(zip(horizon, sequence)):
            if step.holds and option is not sequence[index - 1]:
                open_ = False
                break
            if step.allowed is not None and not step.allowed(current, option):
                open_ = False
                break
            cost += step.price_at(current) * option.power * step.seconds / 3600.0
            current = model.step(current, option.outputs, step.inputs, step.seconds)
            lower = -math.inf if step.lower is None else step.lower
            upper = math.inf if step.upper is None else step.upper
            excursion += max(0.0, lower - current) + max(0.0, current - upper)
        if not open_:
            continue
        excursion *= QUARTER / 3600.0
        if best is None or excursion < best[0] - 1e-9 or (abs(excursion - best[0]) <= 1e-9 and cost < best[1]):
            best = (excursion, cost)
    assert best is not None, "no sequence of options was open"
    return best


def best_keeping(model, reading, horizon):
    """Return the best plan that keeps every limit, by trying every sequence of options.

    Judged as the planner judges: what it costs within the horizon plus what the reading it
    ends at is worth (``planner._terminal``), and among equally good, the one that ends
    furthest the way the devices push.

    Args:
        model (PlantModel): the plant
        reading (float): the reading now
        horizon (list): the Steps

    Returns:
        tuple or None: (what it costs, valued as the planner values it, where it ends); None
        where no sequence keeps every limit
    """
    drift = planner.drift_of(model)
    worth = planner._terminal(model, horizon, drift).slope
    best = None
    for sequence in itertools.product(*(step.options for step in horizon)):
        current, cost, kept = reading, 0.0, True
        for index, (step, option) in enumerate(zip(horizon, sequence)):
            if step.holds and option is not sequence[index - 1]:
                kept = False
                break
            if step.allowed is not None and not step.allowed(current, option):
                kept = False
                break
            cost += step.price_at(current) * option.power * step.seconds / 3600.0
            current = model.step(current, option.outputs, step.inputs, step.seconds)
            lower = -math.inf if step.lower is None else step.lower
            upper = math.inf if step.upper is None else step.upper
            if not lower - 1e-9 <= current <= upper + 1e-9:
                kept = False
                break
        if not kept:
            continue
        total = cost + worth * current
        if (
            best is None
            or total < best[0] - 1e-9
            or (abs(total - best[0]) <= 1e-9 and drift * current > drift * best[1])
        ):
            best = (total, current)
    return best


def is_best(model, reading, horizon, plan):
    """Return whether a plan is the best that keeps every limit, as :func:`best_keeping` judges.

    Args:
        model (PlantModel): the plant
        reading (float): the reading now
        horizon (list): the Steps
        plan (Plan): the planner's plan

    Returns:
        bool: True where it is
    """
    best = best_keeping(model, reading, horizon)
    assert best is not None, "no sequence keeps every limit, so there is no best to be"
    drift = planner.drift_of(model)
    end = plan.steps[-1].reading
    total = plan.cost + planner._terminal(model, horizon, drift).slope * end
    tolerance = 1e-9 * max(1.0, abs(best[0]))
    return total <= best[0] + tolerance and (total < best[0] - tolerance or drift * end >= drift * best[1] - 1e-9)


class TestAgainstEveryPossiblePlan:
    """The planner against exhaustive search over every sequence of rungs, on short horizons.

    **It never goes further outside the limits than the best plan does**, because whether a
    plan can keep them is worked out exactly. **Where the limits can be kept it is the best
    plan**, judged as the planner judges, since the cost still to come is worked out exactly too.
    """

    KINDS = ("lower", "upper", "band")

    def cases(self, kind, count=60, seed=7):
        """Yield random plants of one kind, each able to hold its limit with the unit on.

        The plant settles three degrees on the wrong side of the limit with the unit off, and
        a random distance past it on the right side with the unit on.
        """
        rng = random.Random(seed)
        for _ in range(count):
            rate = rng.uniform(0.1, 1.0)
            middle = rng.uniform(3.0, 7.0)
            toward = -1.0 if kind == "upper" else 1.0
            settles_off = middle - 3.0 * toward
            model = PlantModel(
                constant=rate * settles_off,
                self_rate=-rate,
                devices={"unit": toward * rate * rng.uniform(3.5, 8.0)},
                inputs={},
            )
            lower = middle if kind in ("lower", "band") else None
            upper = {"lower": None, "upper": middle, "band": middle + 1.5}[kind]
            prices = [rng.choice([1.0, 5.0, 30.0, -2.0]) for _ in range(8)]
            horizon = [
                Step(index * QUARTER, QUARTER, {}, lower, upper, price, (OFF, ON)) for index, price in enumerate(prices)
            ]
            yield model, middle + toward * rng.uniform(-0.5, 1.5), horizon

    @pytest.mark.parametrize("kind", KINDS)
    def test_it_never_breaches_more_and_is_the_best_where_the_limits_can_be_kept(self, kind):
        holding = 0
        for model, reading, horizon in self.cases(kind):
            plan = make_plan(model, reading, horizon)
            excursion, _ = exhaustive(model, reading, horizon)
            assert plan.excursion <= excursion + 1e-9
            if excursion <= 1e-9:
                holding += 1
                assert is_best(model, reading, horizon, plan)
        assert holding >= 30, "too few cases can hold the limits to show anything"

    def test_it_switches_off_where_that_keeps_the_limit_and_saves_cost(self):
        """Off in the second step keeps the limit, narrowly, and is the cheapest plan that does.
        Compared on the grid's interpolated excursion, the heater ran in every step."""
        model = PlantModel(0.0, -0.31588402467712884, {"unit": 1.766155823549104}, {})
        prices = [1, 30, 1, 5, 5, 5, 1, 30, 5, 1, 30, 5]
        horizon = [
            Step(index * QUARTER, QUARTER, {}, 5.77651133393328, None, price, (OFF, ON))
            for index, price in enumerate(prices)
        ]
        plan = make_plan(model, 6.669057778893201, horizon)
        assert plan.excursion == 0.0
        assert plan.cost == pytest.approx(22.25)


class TestWhatThePlanExpects:
    """What a plan says about its limits, which a planned cycle records: how far outside them it
    expects to go, and from when. The reading it intends, recorded as the setpoint, is held by
    the control process's tests."""

    def test_a_plan_that_keeps_its_limits_expects_no_shortfall(self):
        plan = make_plan(heater(), 20.0, steps(8, 10.0, lower=5.0))
        assert plan.excursion == 0.0
        assert plan.shortfall_at is None

    def test_a_plan_that_cannot_keep_them_says_from_when_it_expects_to_miss(self):
        """The first step whose predicted reading lies outside the limits, at that step's end."""
        horizon = steps(16, 50.0, lower=10.0)
        plan = make_plan(heater(), 6.0, horizon)
        assert plan.excursion > 0.0
        first = next(planned for planned in plan.steps if planned.excursion > 0.0)
        assert plan.shortfall_at == first.step.start + first.step.seconds
        assert plan.steps[0].reading < 10.0, "the case should miss from the first step"
        assert plan.shortfall_at == horizon[0].start + horizon[0].seconds

    def test_a_miss_later_in_the_horizon_is_dated_where_it_happens(self):
        """A floor the heater cannot hold only from the fourth quarter on, so the miss is dated
        there and not at the start."""
        horizon = [
            dataclasses.replace(step, lower=4.0 if index < 3 else 50.0)
            for index, step in enumerate(steps(8, 10.0, lower=4.0))
        ]
        plan = make_plan(heater(), 20.0, horizon)
        assert plan.excursion > 0.0
        assert plan.shortfall_at == horizon[3].start + horizon[3].seconds


class TestOptionsThatDependOnTheReading:
    """A gate or cap that reads the controlled reading: which options are open at a step depends
    on the reading the plan predicts there, and the planner works that out at every reading it
    considers, and in its exact check of the limits."""

    @staticmethod
    def cut_out(at):
        """Return an ``allowed`` that closes the heater from a reading of ``at`` up."""
        return lambda reading, option: option is OFF or reading < at

    @staticmethod
    def respects(plan, reading):
        """Assert every planned option was open from the reading it was planned from."""
        for planned in plan.steps:
            assert planned.step.allowed is None or planned.step.allowed(reading, planned.option), (
                f"{planned.option} planned from {reading} where it is not open"
            )
            reading = planned.reading

    def test_a_floor_above_the_cut_out_is_missed_by_as_little_as_the_cut_out_allows(self):
        """Heating past the cut-out would reach the late floor of 6.5; the cut-out at 6 forbids
        it, so the plan has to miss the floor, and by no more than the best plan that respects
        the cut-out does."""
        floors = [5.0] * 6 + [6.5, 6.5]
        horizon = [
            Step(**{**vars(step), "lower": floor, "allowed": self.cut_out(6.0)})
            for step, floor in zip(steps(8, 1.0), floors)
        ]
        plan = make_plan(heater(), 5.5, horizon)
        self.respects(plan, 5.5)
        best = exhaustive(heater(), 5.5, horizon)
        assert best[0] > 0.0, "the floor above the cut-out cannot be held"
        # Where a limit cannot be kept, the shortfall is minimised on the grid rather than
        # exactly, so within a small share of the best rather than equal to it.
        assert best[0] <= plan.excursion <= best[0] * 1.1

    def test_a_cut_out_holds_the_heater_off_above_it_and_the_plan_knows_it(self):
        """The floor is 5 from the third step; heating is cut out from 5.5. So the plan cannot
        heat late from high up, and has to time it from below the cut-out."""
        horizon = [Step(**{**vars(step), "allowed": self.cut_out(5.5)}) for step in steps(8, 1.0, lower=5.0)]
        plan = make_plan(heater(), 6.0, horizon)
        self.respects(plan, 6.0)
        assert plan.excursion == pytest.approx(exhaustive(heater(), 6.0, horizon)[0], abs=1e-9)

    def test_a_heater_open_only_while_warm_is_used_before_it_closes(self):
        """The heater may run only above 5.5, and the floor is 5. Left off, the room falls below
        5.5 and the heater closes for good, so the floor is lost; the plan knows that only by
        keeping out of readings it cannot recover from, so it heats in time however much that
        costs."""
        horizon = [
            Step(**{**vars(step), "allowed": lambda reading, option: option is OFF or reading > 5.5})
            for step in steps(16, 10.0, lower=5.0)
        ]
        plan = make_plan(heater(), 6.0, horizon)
        self.respects(plan, 6.0)
        assert plan.excursion == pytest.approx(0.0, abs=1e-9)
        assert exhaustive(heater(), 6.0, horizon)[0] == pytest.approx(0.0, abs=1e-9)

    def test_a_cost_that_reads_the_reading_is_charged_at_the_reading_predicted(self):
        horizon = [Step(**{**vars(step), "pricing": lambda reading: 10.0 * reading}) for step in steps(2, 0.0)]
        plan = make_plan(heater(), 6.0, horizon)
        assert plan.cost == 0.0, "heating costs, and with no limit nothing calls for it"
        forced = [Step(**{**vars(step), "options": (ON,)}) for step in horizon]
        expected = sum(10.0 * before * 0.25 for before in [6.0, make_plan(heater(), 6.0, forced).steps[0].reading])
        assert make_plan(heater(), 6.0, forced).cost == pytest.approx(expected)

    @pytest.mark.parametrize("seed", [1, 2, 3])
    def test_against_every_possible_plan_with_a_cut_out(self, seed):
        holding = 0
        for model, reading, horizon in TestAgainstEveryPossiblePlan().cases("lower", count=40, seed=seed):
            cut = (horizon[0].lower or 0.0) + random.Random(seed).uniform(0.3, 2.0)
            horizon = [Step(**{**vars(step), "allowed": self.cut_out(cut)}) for step in horizon]
            plan = make_plan(model, reading, horizon)
            self.respects(plan, reading)
            excursion, _ = exhaustive(model, reading, horizon)
            assert plan.excursion <= excursion + 1e-6
            if excursion <= 1e-9:
                holding += 1
                assert is_best(model, reading, horizon, plan)
        assert holding >= 10


def penalised(horizon, penalty):
    """Return a horizon with a penalty on the reading at every step's end."""
    return [dataclasses.replace(step, penalty=penalty) for step in horizon]


def below(floor, per_hour):
    """Return a penalty of ``per_hour`` for each degree below ``floor``."""
    return lambda reading: max(floor - reading, 0.0) * per_hour


def best_total(model, reading, horizon):
    """Return the least cost plus penalty over every sequence of options, keeping the limits first.

    Args:
        model (PlantModel): the plant
        reading (float): the reading now
        horizon (list): the Steps

    Returns:
        tuple: (excursion, cost plus penalty) of the best
    """
    best = None
    for sequence in itertools.product(*(step.options for step in horizon)):
        current, excursion, total = reading, 0.0, 0.0
        for step, option in zip(horizon, sequence):
            total += step.price_at(current) * option.power * step.seconds / 3600.0
            current = model.step(current, option.outputs, step.inputs, step.seconds)
            total += step.penalty_over(current)
            lower = -math.inf if step.lower is None else step.lower
            excursion += max(0.0, lower - current) * step.seconds / 3600.0
        if best is None or excursion < best[0] - 1e-9 or (abs(excursion - best[0]) <= 1e-9 and total < best[1]):
            best = (excursion, total)
    assert best is not None, "the horizon has no sequence of options"
    return best


class TestAPenaltyOnTheReading:
    """``plan.penalty``: a price per hour on the reading itself, weighed against what heating
    costs, where a limit is kept at any cost."""

    def test_a_small_penalty_is_not_worth_heating_for_and_a_large_one_is(self):
        """The room is at 6 and settles towards 0 with the heater off. A floor of 5 as a limit
        is kept whatever it costs; as a penalty it is kept only where missing it costs more than
        the heating would."""
        cheap_miss = make_plan(heater(), 6.0, penalised(steps(16, 50.0), below(5.0, 1.0)))
        assert not any(runs(cheap_miss)), "a miss costing 1 an hour a degree is not worth power at 50"
        assert cheap_miss.penalty > 0.0
        dear_miss = make_plan(heater(), 6.0, penalised(steps(16, 50.0), below(5.0, 1000.0)))
        assert any(runs(dear_miss))
        assert min(planned.reading for planned in dear_miss.steps) > 4.5

    def test_it_heats_where_power_is_cheap_rather_than_where_it_is_dear(self):
        """Dear for the first two hours, cheap for the last two: the same penalty buys heat late."""
        prices = lambda index: 100.0 if index < 8 else 1.0  # noqa: E731
        plan = make_plan(heater(), 5.0, penalised(steps(16, prices), below(5.0, 40.0)))
        on = runs(plan)
        assert sum(on[8:]) > sum(on[:8])

    def test_a_limit_is_still_kept_first(self):
        """A penalty that prices warmth works against the floor; the floor wins."""
        horizon = penalised(steps(16, 1.0, lower=5.0), lambda reading: 1000.0 * reading)
        plan = make_plan(heater(), 6.0, horizon)
        assert plan.excursion == pytest.approx(0.0, abs=1e-6)

    def test_the_plan_says_what_it_expects_the_penalty_to_come_to(self):
        plan = make_plan(heater(), 6.0, penalised(steps(8, 50.0), below(5.0, 2.0)))
        expected = sum(max(5.0 - planned.reading, 0.0) * 2.0 * 0.25 for planned in plan.steps)
        assert plan.penalty == pytest.approx(expected)
        assert [planned.penalty for planned in plan.steps] == pytest.approx(
            [max(5.0 - planned.reading, 0.0) * 2.0 * 0.25 for planned in plan.steps]
        )
        assert plan.cost == pytest.approx(sum(planned.cost for planned in plan.steps)), "the penalty is apart"

    def test_without_a_penalty_there_is_none(self):
        assert make_plan(heater(), 6.0, steps(8, 1.0, lower=5.0)).penalty == 0.0

    @pytest.mark.parametrize("seed", [1, 2, 3, 4])
    def test_against_every_possible_plan(self, seed):
        """Random heaters, floors, rates and prices, on horizons short enough to search: the plan
        costs no more, penalty included, than the best by more than the grid's blur."""
        rng = random.Random(seed)
        for _ in range(15):
            model = PlantModel(
                constant=0.0,
                self_rate=-rng.uniform(0.1, 0.5),
                devices={"unit": rng.uniform(1.0, 4.0)},
                inputs={},
            )
            floor, rate = rng.uniform(3.0, 6.0), rng.choice([1.0, 10.0, 100.0])
            prices = [rng.choice([1.0, 5.0, 20.0]) for _ in range(6)]
            horizon = penalised(steps(6, lambda index: prices[index]), below(floor, rate))  # noqa: B023
            reading = floor + rng.uniform(-1.0, 1.5)
            plan = make_plan(model, reading, horizon)
            _, best = best_total(model, reading, horizon)
            # One step's dearest heating, the grid's resolution in cost.
            blur = max(prices) * 0.25
            assert plan.cost + plan.penalty <= best + blur

    def test_a_penalty_that_is_not_a_number(self):
        with pytest.raises(PlanningError, match="penalty .* not a finite number"):
            make_plan(heater(), 6.0, penalised(steps(4, 1.0), lambda reading: math.nan))


def hold(model, reading=4.0, lower=None, upper=None, price=1.0, penalty=None, options=(OFF, ON), inputs=None, **kw):
    """Return the reading cheapest to hold over a quarter-hour step with these terms, ties going
    the way the control's own would, by which way the model's devices push."""
    step = steps(1, price, lower=lower, upper=upper, inputs=inputs, options=options)[0]
    step = dataclasses.replace(step, penalty=penalty, **kw)
    target = planner.cheapest_hold(model, step, reading, planner.drift_of(model))
    assert not target.unbounded
    return target.reading


def drifting(constant):
    """A store with nothing pulling it anywhere, drifting at ``constant`` an hour, which its unit
    adds 2 an hour to."""
    return PlantModel(constant=constant, self_rate=0.0, devices={"unit": 2.0}, inputs={})


class TestTheReadingCheapestToHold:
    """``cheapest_hold``, the setpoint a planned cycle records: the reading the control aims for,
    whether or not it can get there now, as the PID's setpoint is. The heater settles at 0 off and
    8 on, the cooler at 25 off and 2.5 on."""

    def test_a_heater_s_is_its_floor_without_a_penalty(self):
        """Every degree held costs power, so the least that keeps the floor: exactly, wherever
        the floor falls between the readings tried."""
        assert hold(heater(), lower=5.0) == pytest.approx(5.0)
        assert hold(heater(), lower=5.0123) == 5.0123

    def test_a_floor_below_where_the_room_settles_unheated_is_still_the_target(self):
        """Nothing below 0 can be held, but nothing down to the floor costs anything either, and
        of readings that cost the same a heater's target is the lowest: the room above its target
        says it is warm enough, where a target at 0 would say it is exactly where it should be."""
        assert hold(heater(), lower=-3.0) == -3.0
        assert hold(heater(), lower=-3.0, reading=-1.0) == -3.0

    def test_without_the_push_direction_it_stays_nearest_the_reading(self):
        """Devices pushing both ways have no side to fall to, so the nearest of the readings that
        cost the same, which within reach of none of the options is where the room settles."""
        step = steps(1, 1.0, lower=-3.0, options=(OFF, ON))[0]
        assert planner.cheapest_hold(heater(), step, 4.0).reading == pytest.approx(0.0)

    def test_a_penalty_s_kink_between_the_readings_first_tried_is_found(self):
        """A penalty from 6.0123 down, worth heating against: the first readings tried are a
        fifteenth of a degree apart, and the setpoint is the kink to well within that."""
        assert hold(heater(), penalty=below(6.0123, 1.0)) == pytest.approx(6.0123, abs=1e-3)

    def test_a_cooler_s_is_its_ceiling(self):
        assert hold(cooler(), upper=8.0) == pytest.approx(8.0)

    def test_a_penalty_worth_more_than_heating_takes_it_above_the_floor(self):
        """In a band of 5 to 7 with a penalty below 6: each degree held costs an eighth of the
        price an hour, so a penalty of more than that per degree is worth heating against, and
        one of less is not."""
        assert hold(heater(), lower=5.0, upper=7.0, penalty=below(6.0, 0.2)) == pytest.approx(6.0)
        assert hold(heater(), lower=5.0, upper=7.0, penalty=below(6.0, 0.1)) == pytest.approx(5.0)

    def test_the_least_power_holding_a_reading_comes_from_the_cheapest_mix_of_options(self):
        """A half-output option drawing 0.2 holds 4 for far less than half the heater's 1: up
        to 4 each degree costs 0.05 an hour, beyond it 0.2. A penalty of 0.1 per degree below 6 is
        worth heating against to 4 and no further. Read off a straight line from off to on, at
        0.125 a degree, it would not be worth heating against at all."""
        low = Option(rung=0.5, outputs={"unit": 0.5}, power=0.2)
        assert hold(heater(), options=(OFF, low, ON), penalty=below(6.0, 0.1)) == pytest.approx(4.0)

    def test_a_limit_the_devices_cannot_reach_is_still_aimed_for(self):
        """Where it would like to be, not where it can get: the shortfall says it cannot."""
        assert hold(heater(), lower=10.0) == pytest.approx(10.0)
        assert hold(cooler(), upper=1.0) == pytest.approx(1.0)

    def test_past_full_power_a_reading_costs_what_more_of_the_same_would(self):
        """Holding 10 would take a quarter more than the heater has, at 0.125 a degree: worth it
        against a penalty of 0.2 a degree below 10, not against one of 0.11, which costs 1.1 an
        hour unheated against 1.25 to hold 10. Were holding past full power costed as full power
        alone, 10 would look cheaper, at 1."""
        assert hold(heater(), penalty=below(10.0, 0.2)) == pytest.approx(10.0)
        assert hold(heater(), penalty=below(10.0, 0.11)) == pytest.approx(0.0)

    def test_below_where_it_settles_unheated_costs_no_less_and_no_more_than_nothing_on(self):
        """Power better used than not, under a ceiling below where the room settles unheated:
        nothing the heater does takes it lower, so every reading under the ceiling costs what
        nothing on does, and the nearest wins."""
        assert hold(heater(), reading=-5.0, price=-1.0, upper=-2.0) == pytest.approx(-5.0)

    def test_of_readings_that_cost_the_same_a_heater_s_is_the_lowest(self):
        """Free power and no penalty: everything within the band ties, and a heater's target is
        the edge it would let the reading fall to, wherever the reading is."""
        assert hold(heater(), reading=3.0, lower=2.0, upper=7.0, price=0.0) == 2.0
        assert hold(heater(), reading=30.0, lower=2.0, upper=7.0, price=0.0) == 2.0

    def test_of_readings_that_cost_the_same_a_cooler_s_is_the_highest(self):
        assert hold(cooler(), reading=3.0, lower=2.0, upper=7.0, price=0.0) == 7.0

    def test_a_penalty_s_kink_bounds_the_readings_that_cost_nothing(self):
        """Warmer than a margin needs, and the heater not worth running: the target is the margin,
        found to well within the readings first tried, and not the reading the room is at."""
        assert hold(heater(), reading=0.0, penalty=below(-2.0123, 1.0)) == pytest.approx(-2.0123, abs=1e-9)

    @pytest.mark.parametrize("kink", [-9.0, -12.0, -30.0, -1e6])
    def test_a_penalty_s_kink_beyond_the_readings_first_tried_still_bounds_them(self, kink):
        """The first readings tried reach 8 below where the room settles; a margin further below
        than that is still found, rather than the ties taken to run without end."""
        assert hold(heater(), reading=0.0, penalty=below(kink, 1.0)) == pytest.approx(kink, rel=1e-9)

    def test_where_nothing_bounds_the_side_it_falls_to_it_stays_nearest_the_reading(self):
        """No floor and no penalty: every reading from where the room settles down costs nothing,
        without end, so the nearest of them."""
        assert hold(heater(), reading=-2.0, upper=7.0) == pytest.approx(-2.0)

    def test_power_better_used_than_not_holds_the_highest_reading_the_limits_allow(self):
        """And with no ceiling, the highest the devices can hold: a reading past them is no
        cheaper, so the target does not run off past them."""
        assert hold(heater(), price=-1.0) == pytest.approx(8.0)
        assert hold(heater(), price=-1.0, upper=6.0) == pytest.approx(6.0)

    def test_the_inputs_move_where_the_room_settles(self):
        """Losing heat toward the outside, at 5: unheated it settles at 5, and anything above
        that costs heat; with no floor nothing bounds the readings below, so from 8 the nearest
        free one, where it settles."""
        model = PlantModel(constant=0.0, self_rate=-0.25, devices={"unit": 2.0}, inputs={"outside": 0.25})
        assert hold(model, reading=8.0, inputs={"outside": 5.0}) == pytest.approx(5.0)
        assert hold(model, reading=8.0, inputs={"outside": 7.0}) == pytest.approx(7.0)

    def test_below_where_it_settles_unheated_every_reading_is_free_so_it_stays_where_it_is(self):
        """Colder than it settles at with nothing on, nothing it could do would cost less, so no
        reading there is preferred and the nearest wins."""
        assert hold(heater(), reading=-2.0) == pytest.approx(-2.0)

    def test_a_cost_that_reads_the_reading_is_priced_at_each(self):
        """Heating dear below 5 and free above: the cheapest reading to hold within 2 to 7 is 5 or
        above, and of those the nearest to 4 is 5."""
        pricing = lambda reading: 10.0 if reading < 5.0 else 0.0  # noqa: E731
        assert hold(heater(), lower=2.0, upper=7.0, pricing=pricing) == pytest.approx(5.0)

    def test_a_reading_whose_penalty_cannot_be_worked_out_is_passed_over(self):
        """Power better used than not would hold 8, but the penalty fails above 6, which the plan
        would never aim for either."""
        penalty = lambda reading: math.nan if reading > 6.0 else 0.0  # noqa: E731
        assert hold(heater(), price=-1.0, penalty=penalty) == pytest.approx(6.0, abs=1e-3)

    def test_where_no_reading_it_can_hold_can_be_costed_it_says_why(self):
        with pytest.raises(PlanningError, match="no reading the control could aim for can be costed: .*not a finite"):
            hold(heater(), penalty=lambda reading: math.nan)


class TestTheReadingCheapestToHoldWhereThePlantDoesNotSettle:
    """``model_self`` zero: no pull toward anything, so every reading takes the same to hold and
    the limits and penalty alone choose, however far the reading would have to go."""

    def test_holding_costs_the_same_everywhere_so_it_holds_where_it_is(self):
        assert hold(drifting(-1.0)) == pytest.approx(4.0)

    def test_inside_its_limits(self):
        assert hold(drifting(-1.0), lower=5.0) == pytest.approx(5.0)
        assert hold(drifting(-1.0), upper=3.0) == pytest.approx(3.0)

    def test_out_of_its_penalty_however_far_that_is(self):
        """The penalty below 60 is escaped at 60, the nearest reading free of it, though a
        quarter-hour lifts it a quarter of a degree at most."""
        assert hold(drifting(-1.0), penalty=below(60.0, 1.0)) == pytest.approx(60.0, abs=1e-3)

    def test_where_nothing_stops_the_drift_it_still_aims_to_stay_where_it_is(self):
        """Rising whatever runs: staying put is what it would like, inside its limits."""
        assert hold(drifting(1.0), upper=10.0) == pytest.approx(4.0)
        assert hold(drifting(1.0), lower=5.0) == pytest.approx(5.0)


class TestATargetWithNoCheapestReading:
    def test_a_cost_that_falls_for_ever_says_so(self):
        """A penalty rewarding every degree higher, with no ceiling: there is no cheapest reading."""
        step = steps(1, 1.0)[0]
        step = dataclasses.replace(step, penalty=lambda reading: -reading)
        target = planner.cheapest_hold(heater(), step, 4.0)
        assert target.unbounded and target.reading > 1e6

    def test_a_ceiling_bounds_it(self):
        step = dataclasses.replace(steps(1, 1.0, upper=20.0)[0], penalty=lambda reading: -reading)
        assert planner.cheapest_hold(heater(), step, 4.0) == planner.Target(reading=20.0)


class TestStepsThatHoldTheLastChoice:
    """Where the control may not act and leaves its devices as they are, the last step it acts
    in chooses for the whole stretch after it, knowing it will be held."""

    @staticmethod
    def window(acting, count, **limits):
        """Return steps acting for the first ``acting`` and holding after."""
        horizon = steps(count, 10.0, **limits)
        return [Step(**{**vars(step), "holds": index >= acting}) for index, step in enumerate(horizon)]

    def test_the_last_acting_step_chooses_what_the_stretch_after_it_runs(self):
        horizon = self.window(4, 8, lower=6.0)
        plan = make_plan(heater(), 6.5, horizon)
        assert all(planned.option is plan.steps[3].option for planned in plan.steps[4:])
        assert plan.steps[3].option is ON, "only heating left on keeps the floor through the stretch"
        assert plan.excursion == pytest.approx(0.0, abs=1e-6)

    def test_it_leaves_the_device_off_where_off_keeps_the_limits_more_cheaply(self):
        horizon = self.window(4, 8, lower=2.0)
        plan = make_plan(heater(), 9.0, horizon)
        assert all(planned.option is OFF for planned in plan.steps[3:])

    def test_a_limit_part_way_through_the_stretch_is_kept(self):
        """A floor at the stretch's middle step only, none at its end: leaving the heater off is
        cheaper and ends unconstrained, but falls through the floor on the way."""
        horizon = self.window(4, 8)
        horizon[5] = Step(**{**vars(horizon[5]), "lower": 6.0})
        plan = make_plan(heater(), 6.5, horizon)
        assert plan.steps[3].option is ON
        assert plan.excursion == pytest.approx(0.0, abs=1e-6)
        assert plan.excursion == pytest.approx(exhaustive(heater(), 6.5, horizon)[0], abs=1e-6)

    def test_the_first_step_cannot_hold(self):
        with pytest.raises(PlanningError, match="first step holds"):
            make_plan(heater(), 5.0, [Step(**{**vars(step), "holds": True}) for step in steps(2, 1.0)])

    @pytest.mark.parametrize("seed", [4, 5])
    def test_against_every_possible_plan(self, seed):
        rng = random.Random(seed)
        holding = 0
        for model, reading, horizon in TestAgainstEveryPossiblePlan().cases("band", count=40, seed=seed):
            start = rng.randrange(2, 6)
            length = rng.randrange(1, 4)
            horizon = [
                Step(**{**vars(step), "holds": start <= index < start + length}) for index, step in enumerate(horizon)
            ]
            plan = make_plan(model, reading, horizon)
            for index, (step, planned) in enumerate(zip(horizon, plan.steps)):
                if step.holds:
                    assert planned.option is plan.steps[index - 1].option
            excursion, _ = exhaustive(model, reading, horizon)
            # Exact where the limits can be kept; where they cannot, the shortfall is minimised
            # on the grid, so within a small share of the best.
            assert plan.excursion <= excursion * 1.1 + 1e-6
            if excursion <= 1e-9:
                holding += 1
                assert plan.excursion <= 1e-6
                assert is_best(model, reading, horizon, plan)
        assert holding >= 10


class TestStepsWhereTheControlMayNotAct:
    def test_it_heats_beforehand_where_it_will_be_unable_to_later(self):
        """The control may act only for the first two hours; after that its devices are left
        off. With the limit to hold for two hours after, the plan heats before the window
        closes, enough to carry the room through."""
        window = lambda index: (OFF, ON) if index < 8 else (OFF,)  # noqa: E731
        plan = make_plan(heater(), 5.0, steps(16, 10.0, lower=3.5, options=window))
        assert plan.excursion == pytest.approx(0.0, abs=1e-6)
        assert any(runs(plan)[:8])
        assert not any(runs(plan)[8:])

    def test_the_state_left_behind_is_costed_like_any_other(self):
        left_on = Option(rung=None, outputs={"unit": 1.0}, power=1.0)
        plan = make_plan(heater(), 5.0, steps(4, 3.0, options=(left_on,)))
        assert plan.cost == pytest.approx(4 * 3.0 * 0.25)


class TestInputs:
    def test_each_step_is_stepped_with_its_own_inputs(self):
        model = PlantModel(constant=0.0, self_rate=-0.25, devices={"unit": 2.0}, inputs={"outside": 0.25})
        horizon = steps(8, 10.0, inputs={"outside": 0.0}, options=(OFF,))
        warm = [Step(**{**vars(step), "inputs": {"outside": 10.0}}) for step in horizon]
        assert make_plan(model, 5.0, warm).steps[-1].reading > make_plan(model, 5.0, horizon).steps[-1].reading

    def test_a_model_term_with_no_value_is_no_plan(self):
        model = PlantModel(constant=0.0, self_rate=-0.25, devices={"unit": 2.0}, inputs={"outside": 0.25})
        with pytest.raises(PlanningError, match="'outside'"):
            make_plan(model, 5.0, steps(4, 10.0))


class TestWhatItRefuses:
    def test_no_steps(self):
        with pytest.raises(PlanningError, match="no steps"):
            make_plan(heater(), 5.0, [])

    def test_a_step_with_nothing_to_run(self):
        with pytest.raises(PlanningError, match="step 2"):
            make_plan(heater(), 5.0, steps(4, 1.0, options=lambda index: () if index == 2 else (OFF,)))

    def test_a_reading_that_is_not_a_number(self):
        with pytest.raises(PlanningError, match="finite"):
            make_plan(heater(), math.nan, steps(4, 1.0))

    def test_a_deadline_that_passes_says_how_far_it_got(self):
        with pytest.raises(planner.PlanningTimeout, match="did not finish in time: 0 of 4 steps scored"):
            make_plan(heater(), 5.0, steps(4, 1.0), deadline=-1, clock=lambda: 0)
        ticks = iter(range(100))
        with pytest.raises(planner.PlanningTimeout, match="did not finish in time: 3 of 16 steps scored"):
            make_plan(heater(), 5.0, steps(16, 1.0), deadline=2, clock=lambda: next(ticks))

    def test_a_plan_with_a_penalty_that_runs_out_of_time_is_a_timeout(self):
        """A penalty plans on the grid, which has its own deadline check."""
        horizon = [dataclasses.replace(step, penalty=lambda reading: 0.0) for step in steps(4, 1.0)]
        with pytest.raises(planner.PlanningTimeout, match="did not finish in time: 0 of 4 steps scored"):
            make_plan(heater(), 5.0, horizon, deadline=-1, clock=lambda: 0)

    def test_a_price_or_a_limit_that_is_not_a_number(self):
        for field in ("price", "lower", "upper"):
            horizon = [Step(**{**vars(step), field: math.nan}) for step in steps(4, 1.0, lower=1.0, upper=9.0)]
            with pytest.raises(PlanningError, match="not a finite number"):
                make_plan(heater(), 5.0, horizon)

    @staticmethod
    def splintering():
        """A narrow band at the end, and rungs that each move the reading much further than it is
        wide, by amounts that do not line up: each rung keeps the band only from its own narrow
        range of readings, so each step back multiplies the pieces by the rungs."""
        model = PlantModel(constant=0.0, self_rate=0.0, devices={"unit": 40.0}, inputs={})
        rungs = tuple(Option(rung=index, outputs={"unit": share}, power=1.0) for index, share in enumerate((0, 0.3, 1)))
        horizon = steps(3, 1.0, options=rungs)
        horizon[-1] = Step(**{**vars(horizon[-1]), "lower": 0.0, "upper": 0.1})
        return model, horizon

    def test_a_cost_still_to_come_broken_into_too_many_pieces(self, monkeypatch):
        """Five rungs and prices that vary every quarter: three dozen pieces by the start."""
        monkeypatch.setattr(planner, "MAX_PIECES", 8)
        rungs = tuple(
            Option(rung=index, outputs={"unit": share}, power=share)
            for index, share in enumerate((0, 0.25, 0.5, 0.75, 1))
        )
        horizon = steps(12, lambda index: [1.0, 5.0, 30.0, 2.0][index % 4], lower=5.0, options=rungs)
        with pytest.raises(PlanningError, match="cost still to come breaks into more than 8 pieces"):
            make_plan(heater(), 6.0, horizon)

    def test_readings_that_can_keep_the_limits_broken_into_too_many_pieces(self, monkeypatch):
        """On the grid, where a cost that reads the reading sends the plan."""
        monkeypatch.setattr(planner, "MAX_INTERVALS", 8)
        model, horizon = self.splintering()
        horizon = [Step(**{**vars(step), "pricing": lambda reading: 1.0}) for step in horizon]
        with pytest.raises(PlanningError, match="keep the limits break into more than 8 pieces"):
            make_plan(model, 0.0, horizon)

    @pytest.mark.parametrize("first", [True, False])
    def test_an_output_that_is_not_a_number_whichever_option_it_is(self, first):
        broken = Option(rung=2, outputs={"unit": math.nan}, power=1.0)
        options = (broken, OFF) if first else (OFF, broken)
        with pytest.raises(PlanningError, match="not a finite number"):
            make_plan(heater(), 5.0, steps(4, 1.0, options=options))


class TestTiming:
    def test_a_day_of_quarter_hours_over_four_rungs_plans_quickly(self):
        """A day ahead in fifteen-minute steps over a four-rung ladder and its mixes, the first
        half hour in five-minute cycles with twentieths and a heater that may switch only every
        ten minutes, as the lookahead lays it out. Measured here as a regression bound on CI; the
        figure for the hardware the service runs on is measured there."""
        model = PlantModel(constant=0.0, self_rate=-0.9, devices={"a": 1.2, "b": 1.7}, inputs={"outside": 0.9})
        rungs = [
            Option(rung=float(index), outputs={"a": a, "b": b}, power=a * 1.0 + b * 1.5)
            for index, (a, b) in enumerate([(0, 0), (1, 0), (0, 1), (1, 1)])
        ]

        def mixes(shares, dwelt):
            found = list(rungs)
            for below, above in ((rungs[0], rungs[1]), (rungs[2], rungs[3])):
                for share in shares:
                    outputs = {name: below.outputs[name] * (1 - share) + above.outputs[name] * share for name in "ab"}
                    dwells = ((1 - share, below.outputs), (share, above.outputs)) if dwelt else ()
                    power = below.power * (1 - share) + above.power * share
                    found.append(Option(rung=below.rung + share, outputs=outputs, power=power, dwells=dwells))
            return tuple(found)

        cycle = mixes([index / 20 for index in range(4, 17)], True)
        later = mixes((0.25, 0.5, 0.75), False)
        price = lambda index: 6.6 if index % 96 < 24 else 36.3  # noqa: E731
        horizon = [Step(index * 300.0, 300.0, {"outside": 4.0}, 8.0, None, 6.6, cycle) for index in range(6)]
        horizon += [
            Step(1800.0 + index * QUARTER, QUARTER, {"outside": 4.0}, 8.0, None, price(index), later)
            for index in range(94)
        ]
        commitment = Commitment(cycle_seconds=300.0, cycles={"b": 2}, rung=0.0, remaining={})
        started = time.perf_counter()
        plan = make_plan(model, 9.0, horizon, commitment=commitment)
        elapsed = time.perf_counter() - started
        print(f"planned {len(horizon)} steps in {elapsed:.3f}s", file=sys.stderr)
        assert len(plan.steps) == 100
        assert elapsed < 10.0


class TestForecastValue:
    HOUR = 3600.0

    def series(self, start, count, value):
        return [(start + index * self.HOUR, value + index) for index in range(count)]

    def test_the_shortest_lead_that_reaches_the_moment_is_used(self):
        stored = {4: self.series(0, 5, 100.0), 24: self.series(0, 25, 200.0)}
        assert forecast_value(stored, 2.5 * self.HOUR) == (102.0, 4)

    def test_past_the_shortest_leads_reach_a_longer_one_is_used(self):
        stored = {4: self.series(0, 5, 100.0), 24: self.series(0, 25, 200.0)}
        assert forecast_value(stored, 10.2 * self.HOUR) == (210.0, 24)

    def test_the_last_slot_covers_up_to_where_the_next_would_begin(self):
        stored = {4: self.series(0, 5, 100.0)}
        assert forecast_value(stored, 4.99 * self.HOUR) == (104.0, 4)
        assert forecast_value(stored, 5.0 * self.HOUR) is None

    def test_a_moment_before_every_series_begins_is_not_reached(self):
        assert forecast_value({4: self.series(self.HOUR, 5, 100.0)}, 0.0) is None

    def test_a_series_too_short_to_tell_its_spacing_is_passed_over(self):
        stored = {4: [(0.0, 1.0)], 24: self.series(0, 25, 200.0)}
        assert forecast_value(stored, 0.5 * self.HOUR) == (200.0, 24)

    def test_a_missed_slot_is_a_gap_rather_than_a_coarser_series(self):
        """Read across between its neighbours, not as the slot before it stretched to two."""
        points = [(0.0, 1.0), (self.HOUR, 2.0), (3 * self.HOUR, 4.0)]
        assert forecast_value({4: points}, 2.5 * self.HOUR) == (pytest.approx(3.5), 4)

    def test_reach_is_the_end_of_the_last_slot(self):
        assert forecast_reach(self.series(0, 5, 0.0)) == 5 * self.HOUR
        assert forecast_reach([(0.0, 1.0)]) is None


class TestDraw:
    def test_a_switched_device_draws_its_power_when_on_and_nothing_when_off(self):
        assert draw(1.2, True) == 1.2
        assert draw(1.2, False) == 0.0

    def test_a_driven_device_is_read_off_its_table(self):
        table = {0: 0.0, 50: 0.018, 100: 0.04}
        assert draw(table, 50) == pytest.approx(0.018)
        assert draw(table, 75) == pytest.approx(0.029)
        assert draw(table, 0) == 0.0

    def test_a_value_outside_the_table_is_refused_rather_than_guessed(self):
        with pytest.raises(PlanningError, match="outside the power table"):
            draw({10: 0.1, 100: 0.04}, 5)


class TestTheModuleStandsAlone:
    def test_importing_it_loads_nothing_from_the_mcp_layer(self):
        """A control process plans with the MCP SDK absent. Imported in a fresh interpreter,
        because this one has the MCP modules loaded by other tests already."""
        import subprocess

        script = (
            "import sys, toinflux.planner\n"
            "print(sorted(m for m in sys.modules if m == 'mcp' or m.startswith(('mcp.', 'toinflux.mcp'))))"
        )
        result = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, timeout=60)
        assert result.returncode == 0, result.stderr
        assert result.stdout.strip() == "[]"


class TestASlotTheCollectorMissed:
    """One failed fetch leaves a slot unwritten in every lead time, and no later fetch fills it."""

    HOUR = 3600.0

    def test_a_series_that_reaches_past_the_gap_is_read_across_it(self):
        points = [(index * self.HOUR, float(index)) for index in range(25) if index != 20]
        assert forecast_value({24: points}, 20.5 * self.HOUR) == (pytest.approx(20.5), 24)

    def test_a_shorter_lead_still_wins_where_it_reaches(self):
        short = [(index * self.HOUR, 100.0 + index) for index in range(4)]
        long = [(index * self.HOUR, float(index)) for index in range(25) if index != 2]
        assert forecast_value({3: short, 24: long}, 2.5 * self.HOUR) == (102.0, 3)

    def test_a_longer_lead_s_real_slot_beats_reading_across_a_shorter_lead_s_gap(self):
        """One fetch missed: the 6-hour series lacks the slot, the 24-hour one holds a forecast for it."""
        short = [(index * self.HOUR, 100.0 + index) for index in range(7) if index != 3]
        long = [(index * self.HOUR, float(index)) for index in range(25)]
        assert forecast_value({6: short, 24: long}, 3.5 * self.HOUR) == (3.0, 24)

    def test_a_gap_longer_than_a_missed_fetch_or_two_is_not_read_across(self):
        """An outage: a straight line across it would be a guess recorded as a forecast."""
        points = [(0.0, 0.0)] + [(index * self.HOUR, float(index)) for index in range(10, 25)]
        assert forecast_value({24: points}, 5 * self.HOUR) is None

    def test_a_series_that_ends_before_the_moment_does_not_reach_it(self):
        assert forecast_value({3: [(0.0, 1.0), (self.HOUR, 2.0)]}, 5 * self.HOUR) is None


def best_committed(model, reading, horizon, cycles, held):
    """Return the best plan that keeps every limit at every dwell's end and every device's minimum.

    Every sequence of options is tried. Each device in ``cycles`` that changes commits it for
    that many steps; ``held`` is how many steps each must still hold at the start, and the
    devices start at the first option's outputs. Judged as the planner judges.

    Args:
        model (PlantModel): the plant
        reading (float): the reading now
        horizon (list): the Steps, each one cycle
        cycles (dict): device -> steps a change commits it for
        held (dict): device -> steps it must still hold now

    Returns:
        tuple or None: (what it costs, valued as the planner values it, where it ends), or None
    """
    drift = planner.drift_of(model)
    worth = planner._terminal(model, horizon, drift).slope
    best = None
    for sequence in itertools.product(*(step.options for step in horizon)):
        current, cost, locks, state = reading, 0.0, dict(held), dict(horizon[0].options[0].outputs)
        kept = True
        for step, option in zip(horizon, sequence):
            changing = [device for device in cycles if option.outputs[device] != state[device]]
            if any(locks.get(device, 0) > 0 for device in changing):
                kept = False
                break
            locks = {device: (cycles[device] if device in changing else locks.get(device, 0)) - 1 for device in cycles}
            state = dict(option.outputs)
            cost += step.price * option.power * step.seconds / 3600.0
            for share, outputs in option.dwells or ((1.0, option.outputs),):
                current = model.step(current, outputs, step.inputs, step.seconds * share)
                if current < step.lower - 1e-9:
                    kept = False
            if not kept:
                break
        if not kept:
            continue
        total = cost + worth * current
        if (
            best is None
            or total < best[0] - 1e-9
            or (abs(total - best[0]) <= 1e-9 and drift * current > drift * best[1])
        ):
            best = (total, current)
    return best


class TestWhatASwitchCommits:
    """Over steps a cycle long the plan knows how long a switch commits a device whose minimum is
    longer than a cycle, and how long each must still hold now."""

    MODEL = PlantModel(constant=0.0, self_rate=-0.5, devices={"slow": 3.0, "quick": 2.0}, inputs={})
    WHOLE = (
        Option(rung=0.0, outputs={"slow": 0.0, "quick": 0.0}, power=0.0),
        Option(rung=1.0, outputs={"slow": 0.0, "quick": 1.0}, power=1.0),
        Option(rung=2.0, outputs={"slow": 1.0, "quick": 0.0}, power=1.0),
    )

    def horizon(self, count, lower, options=WHOLE):
        return [Step(index * 300.0, 300.0, {}, lower, None, 1.0, options) for index in range(count)]

    def test_a_device_inside_its_minimum_is_not_switched(self):
        """The slow heater was switched on two cycles ago and must hold a third: off is not offered
        for it, though off would be cheaper, until the third has passed."""
        horizon = self.horizon(4, 0.0)
        held = Commitment(cycle_seconds=300.0, cycles={"slow": 3}, rung=2.0, remaining={"slow": 1})
        plan = make_plan(self.MODEL, 6.0, horizon, commitment=held)
        assert plan.steps[0].option.outputs["slow"] == 1.0
        assert plan.steps[1].option.outputs["slow"] == 0.0
        free = make_plan(self.MODEL, 6.0, horizon, commitment=dataclasses.replace(held, remaining={}))
        assert free.steps[0].option.outputs["slow"] == 0.0

    def test_switching_on_commits_the_device_for_its_minimum(self):
        """A floor the slow heater could hold alone, briefly, but a minimum of three cycles: the plan
        weighs the cycles it commits to, so it is the best of every sequence that keeps them."""
        horizon = self.horizon(5, 5.0)
        cycles = {"slow": 3}
        plan = make_plan(self.MODEL, 5.2, horizon, commitment=Commitment(300.0, cycles, 0.0, {}))
        best = best_committed(self.MODEL, 5.2, horizon, cycles, {})
        assert best is not None
        end = plan.steps[-1].reading
        total = plan.cost + planner._terminal(self.MODEL, horizon, 1).slope * end
        assert total == pytest.approx(best[0], abs=1e-9)
        runs_slow = [planned.option.outputs["slow"] for planned in plan.steps]
        for index in range(1, len(runs_slow)):
            if runs_slow[index] != runs_slow[index - 1]:
                assert all(value == runs_slow[index] for value in runs_slow[index : index + 3])

    @pytest.mark.parametrize("seed", range(6))
    def test_against_every_possible_plan_with_mixes_and_minimums(self, seed):
        rng = random.Random(seed)
        model = PlantModel(
            constant=rng.uniform(-1.0, 0.5),
            self_rate=-rng.uniform(0.3, 2.0),
            devices={"slow": 3.0, "quick": 2.0},
            inputs={},
        )
        mixed = []
        for share in (0.3, 0.6):
            below, above = self.WHOLE[0], self.WHOLE[1]
            mixed.append(
                Option(
                    rung=share,
                    outputs={"slow": 0.0, "quick": share},
                    power=share,
                    dwells=((1 - share, below.outputs), (share, above.outputs)),
                )
            )
        options = self.WHOLE + tuple(mixed)
        lower = rng.uniform(1.0, 3.0)
        horizon = self.horizon(5, lower, options)
        cycles, held = {"slow": rng.choice([2, 3])}, {"slow": rng.choice([0, 1])}
        reading = lower + rng.uniform(0.0, 1.5)
        best = best_committed(model, reading, horizon, cycles, held)
        commitment = Commitment(300.0, cycles, 0.0, held)
        plan = make_plan(model, reading, horizon, commitment=commitment)
        if best is None:
            assert plan.excursion >= 0.0
            return
        end = plan.steps[-1].reading
        total = plan.cost + planner._terminal(model, horizon, 1).slope * end
        assert total == pytest.approx(best[0], abs=1e-9)
        assert end >= best[1] - 1e-9


class TestADwellWithinACycle:
    def test_the_limit_is_kept_where_the_lower_rung_ends_not_only_at_the_cycle_s_end(self):
        """Half off then half on ends the cycle above the floor, but dips below it at the half:
        not offered as keeping it, so the plan runs the heater whole."""
        model = PlantModel(constant=0.0, self_rate=-1.2, devices={"unit": 120.0}, inputs={})
        off = Option(rung=0.0, outputs={"unit": 0.0}, power=0.0)
        on = Option(rung=1.0, outputs={"unit": 1.0}, power=1.0)
        half = Option(rung=0.5, outputs={"unit": 0.5}, power=0.5, dwells=((0.5, off.outputs), (0.5, on.outputs)))
        horizon = [Step(0.0, 300.0, {}, 18.0, None, 1.0, (off, half, on))]
        ends_above = model.step(model.step(18.05, off.outputs, {}, 150.0), on.outputs, {}, 150.0)
        assert ends_above > 18.0 and model.step(18.05, off.outputs, {}, 150.0) < 18.0
        assert make_plan(model, 18.05, horizon).steps[0].option is on

    @pytest.mark.parametrize("seed", range(12))
    def test_against_every_possible_plan_on_a_plant_fast_enough_to_dip_within_a_cycle(self, seed):
        """What follows is worked out keeping the limits at every dwell's end too: judged at the
        cycle's end alone, a mix later on would look able to keep them from readings it cannot."""
        rng = random.Random(seed)
        model = PlantModel(constant=0.0, self_rate=-rng.uniform(1.0, 3.0), devices={"unit": 120.0}, inputs={})
        off = Option(rung=0.0, outputs={"unit": 0.0}, power=0.0)
        on = Option(rung=1.0, outputs={"unit": 1.0}, power=1.0)
        mixes = tuple(
            Option(
                rung=share, outputs={"unit": share}, power=share, dwells=((1 - share, off.outputs), (share, on.outputs))
            )
            for share in (0.25, 0.5, 0.75)
        )
        floor = rng.uniform(15.0, 25.0)
        horizon = [
            Step(index * 300.0, 300.0, {}, floor, None, rng.choice([1.0, 3.0]), (off,) + mixes + (on,))
            for index in range(4)
        ]
        reading = floor + rng.uniform(0.0, 1.0)
        best = best_committed(model, reading, horizon, {}, {})
        plan = make_plan(model, reading, horizon)
        if best is None:
            return
        end = plan.steps[-1].reading
        total = plan.cost + planner._terminal(model, horizon, 1).slope * end
        assert total == pytest.approx(best[0], abs=1e-9)


class TestTheHorizonsEnd:
    def test_the_reading_is_not_let_sag_over_the_last_steps(self):
        """With the end worth nothing, a plan would let the room fall to the floor just as the
        horizon ends; valued at what heat costs to put back, it ends no lower than it would hold."""
        plan = make_plan(heater(), 6.0, steps(8, 10.0, lower=5.0))
        worth = planner._terminal(heater(), steps(8, 10.0, lower=5.0), 1).slope
        assert worth < 0, "a unit of reading above the floor saves heat later"
        assert worth == pytest.approx(-10.0 * 1.0 / 2.0), "a degree costs a step's price over the heater's lift"
        assert plan.excursion == pytest.approx(0.0, abs=1e-9)

    def test_where_the_plant_holds_its_limit_by_itself_the_end_is_worth_nothing(self):
        model = PlantModel(constant=2.5, self_rate=-0.25, devices={"unit": 2.0}, inputs={})
        assert planner._terminal(model, steps(4, 10.0, lower=5.0), 1).slope == 0.0

    def test_of_two_plans_that_cost_the_same_the_one_ending_further_the_devices_way_wins(self):
        """Two heaters that draw alike, one lifting more: within one step they cost the same, and
        the plan runs the stronger, which leaves the room warmer."""
        model = PlantModel(constant=0.0, self_rate=-0.25, devices={"weak": 2.0, "strong": 2.2}, inputs={})
        weak = Option(rung=1.0, outputs={"weak": 1.0, "strong": 0.0}, power=1.0)
        strong = Option(rung=2.0, outputs={"weak": 0.0, "strong": 1.0}, power=1.0)
        off = Option(rung=0.0, outputs={"weak": 0.0, "strong": 0.0}, power=0.0)
        # The floor binds at the first step's end only, so the horizon's end is worth nothing and
        # the two tie within it.
        horizon = [Step(0.0, QUARTER, {}, 5.0, None, 1.0, (off, weak, strong))]
        horizon.append(Step(QUARTER, QUARTER, {}, None, None, 1.0, (off, weak, strong)))
        assert planner._terminal(model, horizon, 1).slope == 0.0
        plan = make_plan(model, 5.0, horizon)
        assert plan.steps[0].option is strong


class TestTheCostStillToCome:
    """The backward pass on its own: the forward pass checks each choice again, so a fault here
    shows only as a plan made on the grid instead, which small cases cannot tell apart."""

    def test_where_two_options_cost_the_same_the_one_ending_further_the_devices_way_is_kept(self):
        cheap_cold = [(-1.0, 1.0, 5.0, 2.0)]
        cheap_warm = [(-1.0, 1.0, 5.0, 3.0)]
        assert planner._lowest([cheap_cold, cheap_warm], 1) == cheap_warm
        assert planner._lowest([cheap_warm, cheap_cold], 1) == cheap_warm
        assert planner._lowest([cheap_cold, cheap_warm], -1) == cheap_cold
        dearer_warm = [(-1.0, 1.0, 6.0, 9.0)]
        assert planner._lowest([cheap_cold, dearer_warm], 1) == cheap_cold

    def test_a_mix_is_not_counted_as_keeping_a_limit_it_crosses_part_way_through_a_cycle(self):
        model = PlantModel(constant=0.0, self_rate=-1.2, devices={"unit": 120.0}, inputs={})
        off = Option(rung=0.0, outputs={"unit": 0.0}, power=0.0)
        on = Option(rung=1.0, outputs={"unit": 1.0}, power=1.0)
        half = Option(rung=0.5, outputs={"unit": 0.5}, power=0.5, dwells=((0.5, off.outputs), (0.5, on.outputs)))
        step = Step(0.0, 300.0, {}, 18.0, None, 1.0, (off, half, on))
        after = planner._CostToGo([(-math.inf, math.inf, 0.0, 0.0)], 0.0, 1.0, 1)
        pieces = planner._option_back(model, after, [step], half, (0.0, 40.0))
        lowest = min(piece[0] for piece in pieces)
        # The lower rung's half must end at or above 18, which takes starting at 18 e^(1.2/24).
        assert lowest == pytest.approx(18.0 * math.exp(1.2 * 150 / 3600), rel=1e-9)
