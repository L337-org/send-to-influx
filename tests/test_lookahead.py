"""Tests for toinflux/lookahead.py: what a control expects over the steps ahead.

The documents here are synthetic and stripped to what planning reads. Forecasts are handed in
as :func:`stored_forecasts` returns them, except in ``TestStoredForecasts``, which answers the
range reads from a stand-in handler and canned series.
"""

import contextlib
import copy
import dataclasses
import datetime
import math
import types
from collections.abc import Callable

import pytest

from toinflux import lookahead
from toinflux.carbonintensity import CarbonIntensity
from toinflux.exceptions import ConfigError
from toinflux.general import known_sources, source_class
from toinflux.lookahead import (
    FROM_CLOCK,
    FROM_FALLBACK,
    FROM_PUBLISHED,
    FROM_READING,
    MAX_FORECAST_POINTS,
    PUBLISHED_LEAD,
    Lookahead,
    stored_forecasts,
)
from toinflux.octopus import Octopus
from toinflux.openmeteo import OpenMeteo
from toinflux import planner as planner_module
from toinflux.planner import PlanningError
from toinflux.staging import bracket, cap_ladder

HOUR = 3600.0

#: 20:00 in London on a Tuesday in December, which is 20:00 UTC.
NOW = datetime.datetime(2026, 12, 1, 20, 0, tzinfo=datetime.UTC).timestamp()


def heating(**changes):
    """Return a heating control that plans.

    A room losing heat toward the outside with a time constant of about an hour, a ladder of
    two heaters, and a lower limit of 8.

    Args:
        **changes: top-level keys to replace

    Returns:
        dict: the document
    """
    document = {
        "timezone": "Europe/London",
        "controls": "inside",
        "parameters": {"floor": 8.0},
        "model": {"constant": 0.0, "self": -0.9, "devices": {"far": 1.2, "near": 1.7}, "inputs": {"outside": 0.9}},
        "inputs": {
            "inside": {"source": "hue", "field": "temperature_room", "max_age": 300},
            "outside": {"source": "openmeteo", "field": "temperature_2m", "max_age": 10800},
            "time": {"source": "clock", "field": "minute_of_day"},
        },
        "pid": {"setpoint": "floor", "kp": 500.0, "ki": 0.1, "kd": 0.0},
        "output": {
            "cycle_seconds": 300,
            "stages": [
                {"level": 0, "set": {"far": False, "near": False}},
                {"level": 1, "set": {"far": True, "near": False}},
                {"level": 2, "set": {"far": True, "near": True}},
            ],
        },
        "devices": {
            "far": {"source": "hue", "device": "Heater far", "power": 1.0},
            "near": {"source": "hue", "device": "Heater near", "power": 1.5},
        },
        "plan": {"lower": "floor", "cost": "if(time >= 1410 or time < 330, 6.6, 36.3)"},
    }
    document.update(copy.deepcopy(changes))
    return document


def hourly(start, end, value: float | Callable[[float], float]):
    """Return an hourly forecast series.

    Args:
        start (float): the first slot
        end (float): where the last slot ends
        value (callable or float): slot time -> value, or one value throughout

    Returns:
        list: ``(unix seconds, value)`` oldest first
    """
    compute = value if callable(value) else (lambda _: value)
    count = int((end - start) // HOUR)
    return [(start + index * HOUR, compute(start + index * HOUR)) for index in range(count)]


def outside_forecast(reach_hours=24, leads=(3, 24), value: float | Callable[[float], float] = 4.0):
    """Return stored forecasts of ``outside``: each lead reaching that far, the longest to
    ``reach_hours``.

    Returns:
        dict: as stored_forecasts returns
    """
    series = {}
    for lead in leads:
        series[lead] = hourly(NOW - HOUR, NOW + min(lead, reach_hours) * HOUR, value)
    return {"outside": (0, series)}


#: What a control with the three-rung ladder in `heating` may run where it acts over a step
#: longer than a cycle: each rung, and three mixes between each neighbouring pair.
ACTING = 3 + 2 * 3

#: The same over a step one cycle long, where the mixes come in twentieths.
CYCLE_ACTING = 3 + 2 * 19

#: The first boundary after ``NOW``, where the steps stop taking this cycle's readings.
AHEAD = NOW + 15 * 60


def at(outlook, moment):
    """Return the index of the step that starts at a moment."""
    return next(index for index, planned in enumerate(outlook.plan.steps) if planned.step.start == moment)


def choosing(outlook):
    """Return the index of the step that chooses what a stretch the devices are left in runs."""
    steps = outlook.plan.steps
    return next(index for index in range(len(steps) - 1) if steps[index + 1].step.holds and not steps[index].step.holds)


def whole(options):
    """Return the whole rungs among a step's options, leaving out the mixes and the end state."""
    return [option for option in options if option.rung is not None and option.rung == int(option.rung)]


BINDINGS = {"floor": 8.0, "inside": 9.0, "outside": 5.0, "time": 1200.0}

#: The controlled reading these bindings give, ``controls`` being ``inside``.
READING = 9.0


class TestTheHorizon:
    def test_it_is_as_far_as_the_stored_forecasts_reach(self):
        planning = Lookahead(heating())
        assert planning.horizon(outside_forecast(reach_hours=24), NOW) == NOW + 24 * HOUR

    def test_it_is_the_soonest_end_among_the_forecast_inputs(self):
        document = heating()
        document["inputs"]["dew"] = {"source": "openmeteo", "field": "dew_point_2m"}
        document["plan"]["lower"] = "dew + 3"
        forecasts = {**outside_forecast(reach_hours=24), "dew": (0, {8: hourly(NOW - HOUR, NOW + 8 * HOUR, 3.0)})}
        assert Lookahead(document).horizon(forecasts, NOW) == NOW + 8 * HOUR

    def test_horizon_hours_caps_it(self):
        document = heating(plan={"lower": "floor", "horizon_hours": 6})
        assert Lookahead(document).horizon(outside_forecast(reach_hours=24), NOW) == NOW + 6 * HOUR

    def test_without_any_forecast_horizon_hours_is_the_only_bound(self):
        document = heating(plan={"lower": "floor"})
        document["inputs"]["outside"]["fallback"] = 5.0
        with pytest.raises(PlanningError, match="horizon_hours"):
            Lookahead(document).horizon({}, NOW)

    def test_an_input_naming_a_forecast_field_reaches_its_own_lead_less_far(self):
        """An input reading the 4-hour-ahead forecast means, at each step, the forecast four
        hours past that step, so its series runs out four hours sooner."""
        assert Lookahead(heating()).horizon({"outside": (4, {24: hourly(NOW, NOW + 24 * HOUR, 1)})}, NOW) == (
            NOW + 20 * HOUR
        )

    def test_a_forecast_too_short_to_tell_how_far_it_reaches_is_no_plan(self):
        with pytest.raises(PlanningError, match="two stored points"):
            Lookahead(heating()).horizon({"outside": (0, {24: [(NOW + 10 * HOUR, 1.0)]})}, NOW)

    def test_a_forecast_that_ends_before_now_is_no_plan(self):
        """A collector that stopped hours ago leaves a series that ends in the past."""
        with pytest.raises(PlanningError, match="end at 2026-12-01T19:00:00Z, before now"):
            Lookahead(heating()).horizon({"outside": (0, {24: [(NOW - 3 * HOUR, 1.0), (NOW - 2 * HOUR, 1.0)]})}, NOW)


class TestTheStepsLandOnFixedBoundaries:
    """The steps begin a cycle each, from now to the first boundary at least a whole step away,
    so each choice is committed for as long as it really is; after that they run on fixed
    boundaries. Each cycle's plan is recorded at the steps on boundaries, so those must land on
    the same timestamps cycle after cycle for one cycle's plan to overwrite the last."""

    def starts(self, now):
        outlook = Lookahead(heating()).outlook(READING, BINDINGS, now, outside_forecast())
        return [(planned.step.start, planned.step.seconds) for planned in outlook.plan.steps]

    def test_off_a_boundary_the_steps_run_a_cycle_each_to_the_boundary_a_whole_step_away(self):
        """At 20:07 the next boundary, 20:15, is less than a step away, so the cycles run to 20:30."""
        starts = self.starts(NOW + 7 * 60)
        assert starts[:5] == [(NOW + minute * 60, 300) for minute in (7, 12, 17, 22)] + [(NOW + 27 * 60, 180)]
        assert starts[5:8] == [(NOW + minute * 60, 15 * 60) for minute in (30, 45, 60)]

    def test_two_cycles_five_minutes_apart_share_every_step_on_a_boundary(self):
        first, second = self.starts(NOW + 2 * 60), self.starts(NOW + 7 * 60)
        on_boundaries = [[start for start in starts if start[0] % 900 == 0] for starts in (first, second)]
        assert on_boundaries[1] and on_boundaries[0][: len(on_boundaries[1])] == on_boundaries[1]

    def test_on_a_boundary_the_cycles_run_to_the_next_one(self):
        starts = self.starts(NOW)
        assert starts[:4] == [(NOW, 300), (NOW + 300, 300), (NOW + 600, 300), (NOW + 900, 900)]

    def test_the_level_commanded_is_the_first_step_s_rung(self):
        """A mix's level lies between its two stages', as for the level left in place."""
        lookahead = Lookahead(heating())
        outlook = lookahead.outlook(READING, BINDINGS, NOW, outside_forecast())
        assert lookahead.first_level(outlook) == lookahead._level_of(outlook.plan.steps[0].option.rung)


class TestWhereEachStepsValuesComeFrom:
    def outlook(self, document=None, forecasts=None, fallen_back=()):
        planning = Lookahead(document or heating())
        return planning.outlook(READING, BINDINGS, NOW, forecasts or outside_forecast(), fallen_back=fallen_back)

    def test_the_first_step_is_this_cycles_readings(self):
        outlook = self.outlook()
        assert outlook.sources[0] == {"inside": FROM_READING, "outside": FROM_READING, "time": FROM_CLOCK}
        assert outlook.plan.steps[0].step.inputs == {"outside": 5.0}

    def test_an_input_this_cycle_used_its_fallback_for_says_so(self):
        assert self.outlook(fallen_back={"outside"}).sources[0]["outside"] == FROM_FALLBACK

    def test_later_steps_take_the_shortest_lead_time_that_reaches_them(self):
        forecasts = {
            "outside": (0, {3: hourly(NOW - HOUR, NOW + 3 * HOUR, 1.0), 24: hourly(NOW - HOUR, NOW + 24 * HOUR, 2.0)})
        }
        outlook = self.outlook(forecasts=forecasts)
        by_time = {
            planned.step.start: (planned.step.inputs["outside"], source)
            for planned, source in zip(outlook.plan.steps, outlook.sources)
        }
        assert by_time[NOW + HOUR] == (1.0, {"outside": "forecast 3h", "time": FROM_CLOCK})
        assert by_time[NOW + 5 * HOUR] == (2.0, {"outside": "forecast 24h", "time": FROM_CLOCK})

    def test_an_input_naming_a_forecast_field_takes_that_far_past_each_step(self):
        """An input reading the 3-hour-ahead forecast is, at each step, the forecast for three
        hours past that step: what the same input will read when the step arrives."""
        by_hour = lambda moment: (moment - NOW) / HOUR  # noqa: E731
        forecasts = {"outside": (3, {24: hourly(NOW - HOUR, NOW + 24 * HOUR, by_hour)})}
        outlook = self.outlook(forecasts=forecasts)
        hour = at(outlook, NOW + HOUR)
        assert outlook.plan.steps[hour].step.inputs["outside"] == 4.0  # +1h, and +3h on from it is +4h
        assert outlook.sources[hour]["outside"] == "forecast 24h"

    def test_the_clock_takes_its_exact_value_at_each_step(self):
        planning = Lookahead(heating(plan={"lower": "floor", "cost": "time"}))
        outlook = planning.outlook(READING, BINDINGS, NOW, outside_forecast())
        # 20:00 now; the step four hours on is 00:00, and its cost is its minute of the day.
        assert outlook.plan.steps[at(outlook, NOW + 4 * HOUR)].step.price == 0.0
        assert outlook.plan.steps[at(outlook, AHEAD)].step.price == 20 * 60 + 15

    def test_an_input_with_no_forecast_takes_its_fallback_after_now(self):
        document = heating()
        document["inputs"]["charging"] = {"source": "myenergi", "field": "che", "difference": True, "fallback": 0}
        document["plan"]["cost"] = "if(charging > 0, 6.6, 36.3)"
        outlook = Lookahead(document).outlook(READING, {**BINDINGS, "charging": 2.0}, NOW, outside_forecast())
        ahead = at(outlook, AHEAD)
        # Seen now, it counts to the first boundary, as it did for one step running to it.
        assert all(planned.step.price == 6.6 for planned in outlook.plan.steps[:ahead])
        assert outlook.sources[ahead]["charging"] == FROM_FALLBACK
        assert all(planned.step.price == 36.3 for planned in outlook.plan.steps[ahead:])

    def test_an_input_with_neither_is_no_plan(self):
        document = heating()
        document["inputs"]["charging"] = {"source": "myenergi", "field": "che", "difference": True}
        document["plan"]["cost"] = "charging"
        with pytest.raises(PlanningError, match="'charging' has no collected forecast and no fallback"):
            Lookahead(document).outlook(READING, {**BINDINGS, "charging": 2.0}, NOW, outside_forecast())

    def test_an_input_the_plan_does_not_read_needs_neither(self):
        document = heating()
        document["inputs"]["unused"] = {"source": "myenergi", "field": "che"}
        outlook = Lookahead(document).outlook(READING, {**BINDINGS, "unused": 1.0}, NOW, outside_forecast())
        assert "unused" not in outlook.sources[at(outlook, AHEAD)]


class TestWhatTheDevicesAreCommittedTo:
    def test_a_switched_device_with_a_minimum_longer_than_a_cycle_is_committed_and_held(self):
        """Near may switch only every 15 minutes, three cycles, and has 400 seconds left to hold;
        far has no minimum, and nothing commits it."""
        document = heating()
        document["devices"]["near"]["min_transition_seconds"] = 900
        commitment = Lookahead(document)._commitment({"far": True, "near": True}, {"near": 400.0})
        assert commitment.cycles == {"near": 3}
        assert commitment.remaining == {"near": 2}
        assert commitment.rung == 2.0
        assert commitment.cycle_seconds == 300.0

    def test_devices_in_a_state_the_ladder_does_not_describe_commit_no_rung(self):
        document = heating()
        document["devices"]["near"]["min_transition_seconds"] = 900
        document["output"]["stages"] = document["output"]["stages"][:2]
        assert Lookahead(document)._commitment({"far": True, "near": True}, {}).rung is None

    def test_a_driven_device_between_stages_does_not_hide_what_a_switch_committed(self):
        """After a mix between stages that differ in a dimmer, the dimmer sits at a value no stage
        sets; the heater the plan switched on must still hold, and the plan must know it."""
        document = heating()
        document["devices"]["far"]["min_transition_seconds"] = 900
        document["devices"]["near"].update({"parameter": "brightness_pct", "power": {"0": 0.0, "100": 1.5}})
        for stage, value in zip(document["output"]["stages"], (0, 0, 100)):
            stage["set"]["near"] = value
        commitment = Lookahead(document)._commitment({"far": True, "near": 40.0}, {"far": 400.0})
        assert commitment.rung is not None
        assert commitment.remaining == {"far": 2}

    def test_a_steps_clock_is_its_own_even_before_the_first_boundary(self):
        """Up to the first boundary the steps take this cycle's readings, but a rule on the clock
        binds when the step does, not at the minute the cycle began."""
        planning = Lookahead(heating(plan={"lower": "floor", "cost": "time"}))
        outlook = planning.outlook(READING, BINDINGS, NOW + 7 * 60, outside_forecast())
        assert outlook.plan.steps[1].step.start == NOW + 12 * 60
        assert outlook.plan.steps[1].step.price == 20 * 60 + 12
        assert outlook.sources[1]["outside"] == FROM_READING

    def test_a_backoff_wider_than_half_a_band_meets_in_the_middle_rather_than_crossing(self):
        """Crossed, the limits would leave every reading between them equally far outside both,
        and the cheapest would be below the floor."""
        document = heating(plan={"lower": "floor", "upper": "floor + 0.2", "cost": "1"})
        outlook = Lookahead(document).outlook(
            8.1, {**BINDINGS, "inside": 8.1}, NOW, outside_forecast(value=5.0), backoff=0.3
        )
        assert {(planned.step.lower, planned.step.upper) for planned in outlook.plan.steps} == {(8.1, 8.1)}
        assert min(planned.reading for planned in outlook.plan.steps) > 8.0

    def test_the_backoff_moves_the_limits_in(self):
        document = heating(plan={"lower": "floor", "upper": "floor + 4"})
        outlook = Lookahead(document).outlook(READING, BINDINGS, NOW, outside_forecast(), backoff=0.3)
        assert {(planned.step.lower, planned.step.upper) for planned in outlook.plan.steps} == {(8.3, 11.7)}
        # While the limits the rules gave stay as they gave them, for the record of the plan.
        assert {planned.step.limits for planned in outlook.plan.steps} == {(8.0, 12.0)}


class TestTheGate:
    def test_steps_outside_the_active_period_offer_only_the_end_state(self):
        document = heating(acting={"period": {"from": "23:30", "to": "05:30", "end_state": "unenergised"}})
        outlook = Lookahead(document).outlook(READING, BINDINGS, NOW, outside_forecast())
        for planned in outlook.plan.steps:
            local = datetime.datetime.fromtimestamp(planned.step.start, datetime.UTC)
            inside = local.time() >= datetime.time(23, 30) or local.time() < datetime.time(5, 30)
            assert (len(planned.step.options) == ACTING) is inside
            if not inside:
                assert planned.step.options[0].rung is None and planned.step.options[0].power == 0.0

    def test_the_plan_heats_inside_the_window_to_carry_the_room_past_its_end(self):
        """The room may only be heated until 05:30 and must stay at 6 or above from 00:30 to 06:30;
        after the window it falls toward the outside's 5 degrees with nothing to stop it. The
        plan holds the floor through the night and raises the room before the window closes,
        rather than holding it high all night or letting it fall below the floor after."""
        document = heating(acting={"period": {"from": "23:30", "to": "05:30", "end_state": "unenergised"}})
        document["parameters"]["floor"] = 6.0
        document["plan"] = {"lower": "if(time >= 30 and time < 390, floor, 0)", "cost": "1"}
        outlook = Lookahead(document).outlook(READING, {**BINDINGS, "floor": 6.0}, NOW, outside_forecast(value=5.0))
        by_time = {planned.step.start: planned.reading for planned in outlook.plan.steps}
        assert outlook.plan.excursion == pytest.approx(0.0, abs=1e-6)
        assert by_time[NOW + 6 * HOUR] < 6.6
        assert by_time[NOW + 9.25 * HOUR] > 6.6
        # The floor is held at every moment the rule says, 00:30 up to 06:30, and not after.
        ends = {planned.step.start + planned.step.seconds: planned.reading for planned in outlook.plan.steps}
        held = [moment for moment in ends if NOW + 4.5 * HOUR <= moment < NOW + 10.5 * HOUR]
        assert len(held) == 24 and all(ends[moment] >= 6.0 - 1e-6 for moment in held)
        assert ends[NOW + 10.5 * HOUR] < 6.0, "held at 06:30, a step past the rule's end"

    def test_an_end_state_left_on_is_costed(self):
        document = heating(acting={"period": {"from": "23:30", "to": "05:30", "end_state": "energised"}})
        outlook = Lookahead(document).outlook(READING, BINDINGS, NOW, outside_forecast())
        assert outlook.plan.steps[0].option.rung is None
        assert outlook.plan.steps[0].option.power == 2.5

    def test_devices_left_unchanged_hold_what_the_plan_left_them_at(self):
        """Outside the window the devices stay as the last step inside it set them, and the
        plan, knowing that, chooses what to leave them at: here enough heat to hold the floor
        through the stretch where it may not act."""
        document = heating(acting={"period": {"from": "20:00", "to": "22:00", "end_state": "leave_unchanged"}})
        document["plan"] = {"lower": "floor", "cost": "1"}
        outlook = Lookahead(document).outlook(9.0, {**BINDINGS, "floor": 6.0}, NOW, outside_forecast(value=5.0))
        steps, last = outlook.plan.steps, choosing(outlook)
        assert steps[last + 1].step.start == NOW + 2 * HOUR
        assert all(planned.option is steps[last].option for planned in steps[last + 1 :])
        assert steps[last].option.rung > 0, "left off, the room would fall through the floor"
        assert outlook.plan.excursion == pytest.approx(0.0, abs=1e-6)

    @pytest.mark.parametrize("floor", [5.5, 6.0, 7.0, 7.5])
    def test_devices_that_switch_are_left_at_a_whole_rung_never_a_mix(self, floor):
        """A mix of two stages that switch a heater is time-shared within each cycle, so once the
        control stops acting the heater is on or off, never three quarters of the time."""
        document = heating(acting={"period": {"from": "20:00", "to": "22:00", "end_state": "leave_unchanged"}})
        document["plan"] = {"lower": "floor", "cost": "1"}
        outlook = Lookahead(document).outlook(9.0, {**BINDINGS, "floor": floor}, NOW, outside_forecast(value=5.0))
        steps, last = outlook.plan.steps, choosing(outlook)
        assert all(option.rung == int(option.rung) for option in steps[last].step.options)
        assert steps[last + 1].option.rung == int(steps[last + 1].option.rung)
        assert outlook.plan.excursion == pytest.approx(0.0, abs=1e-6)

    def test_the_level_to_leave_is_commanded_only_where_the_next_step_holds(self):
        """At 21:55 the cycle to 22:00 chooses for the stretch from 22:00, so its rung is commanded
        now; at 20:00 the next step is still one the control acts in."""
        document = heating(acting={"period": {"from": "20:00", "to": "22:00", "end_state": "leave_unchanged"}})
        document["plan"] = {"lower": "floor", "cost": "1"}
        lookahead = Lookahead(document)
        bindings = {**BINDINGS, "floor": 6.0}
        early = lookahead.outlook(9.0, bindings, NOW, outside_forecast(value=5.0))
        assert lookahead.level_to_leave(early) is None
        late = lookahead.outlook(9.0, bindings, NOW + 115 * 60, outside_forecast(value=5.0))
        assert late.plan.steps[1].step.holds
        rung = late.plan.steps[0].option.rung
        assert rung > 0
        assert lookahead.level_to_leave(late) == lookahead.ladder[int(rung)].level

    def test_a_period_ending_between_step_boundaries_is_commanded_on_its_last_cycle(self):
        """Ending at 21:47, the period holds from the cycle at 21:47: the steps up to the boundary
        run a cycle each, so the gate is asked at each cycle and the cycle at 21:42 is the one
        that chooses, and commands its rung."""
        document = heating(acting={"period": {"from": "20:00", "to": "21:47", "end_state": "leave_unchanged"}})
        document["plan"] = {"lower": "floor", "cost": "1"}
        lookahead = Lookahead(document)
        bindings = {**BINDINGS, "floor": 6.0}
        now = NOW + 102 * 60
        outlook = lookahead.outlook(9.0, bindings, now, outside_forecast(value=5.0))
        steps = outlook.plan.steps
        assert not steps[0].step.holds and steps[1].step.holds and steps[1].step.start == now + 300
        assert lookahead.closes_before(bindings, now + 300)
        assert not lookahead.closes_before(bindings, now)
        rung = steps[0].option.rung
        assert rung > 0
        assert lookahead.level_to_leave(outlook) == lookahead._level_of(rung)

    @pytest.mark.parametrize(
        "gate",
        [
            {"acting": {"period": {"from": "20:00", "to": "21:47", "end_state": "leave_unchanged"}}},
            {
                "acting": {
                    "period": {"from": "20:00", "to": "23:00", "end_state": "leave_unchanged"},
                    "when": "time < 1307",
                },
            },
        ],
        ids=["active-period", "clock-in-acting-when"],
    )
    def test_a_window_on_the_clock_is_known_to_close(self, gate):
        """A window written as a rule on the clock closes when it says, as the period does: the
        plan takes the clock at each step, so the last cycle must take it at the next one."""
        document = heating(**gate)
        document["inputs"]["time"] = {"source": "clock", "field": "minute_of_day"}
        document["plan"] = {"lower": "floor", "cost": "1"}
        lookahead = Lookahead(document)
        now = NOW + 102 * 60
        bindings = {**BINDINGS, "floor": 6.0, "time": 1302.0}
        outlook = lookahead.outlook(9.0, bindings, now, outside_forecast(value=5.0))
        assert [planned.step.holds for planned in outlook.plan.steps[:3]] == [False, True, True]
        assert lookahead.closes_before(bindings, now + 300)
        level = lookahead.level_to_leave(outlook, closing=now + 300)
        assert level == lookahead._level_of(outlook.plan.steps[0].option.rung)

    @pytest.mark.parametrize("cycle", [60, 300, 900])
    @pytest.mark.parametrize("offset", range(15))
    def test_the_last_cycle_before_any_close_commands_the_plan_s_rung(self, offset, cycle):
        """Wherever in a step the period ends, and however long the cycle, the last cycle that
        acts commands the rung the plan chose for the stretch the devices are then left in."""
        to = 21 * 60 + 30 + offset
        document = heating(
            acting={"period": {"from": "20:00", "to": f"{to // 60:02d}:{to % 60:02d}", "end_state": "leave_unchanged"}}
        )
        document["output"]["cycle_seconds"] = cycle
        document["plan"] = {"lower": "floor", "cost": "1"}
        lookahead = Lookahead(document)
        bindings = {**BINDINGS, "floor": 6.0}
        last = NOW + (to - 20 * 60) * 60 - cycle
        assert not lookahead.closes_before(bindings, last) and lookahead.closes_before(bindings, last + cycle)
        outlook = lookahead.outlook(9.0, bindings, last, outside_forecast(value=5.0))
        steps = outlook.plan.steps
        choosing = next(index for index in range(len(steps) - 1) if steps[index + 1].step.holds)
        assert lookahead.level_to_leave(outlook, closing=last + cycle) == lookahead._level_of(
            steps[choosing].option.rung
        )

    def test_the_level_of_a_mix_lies_between_its_stages(self):
        document = heating(acting={"period": {"from": "20:00", "to": "22:00", "end_state": "leave_unchanged"}})
        document["output"]["stages"][1]["level"] = 10
        document["output"]["stages"][2]["level"] = 30
        lookahead = Lookahead(document)
        plan = types.SimpleNamespace(
            steps=(
                types.SimpleNamespace(
                    option=types.SimpleNamespace(rung=1.25), step=types.SimpleNamespace(holds=False, start=NOW)
                ),
                types.SimpleNamespace(step=types.SimpleNamespace(holds=True)),
            )
        )
        assert lookahead.level_to_leave(types.SimpleNamespace(plan=plan)) == pytest.approx(15.0)

    def test_devices_put_in_an_end_state_are_not_commanded_a_level(self):
        document = heating(acting={"period": {"from": "20:00", "to": "22:00", "end_state": "unenergised"}})
        document["plan"] = {"lower": "floor", "cost": "1"}
        lookahead = Lookahead(document)
        late = lookahead.outlook(9.0, {**BINDINGS, "floor": 6.0}, NOW + 105 * 60, outside_forecast(value=5.0))
        assert lookahead.level_to_leave(late) is None

    def test_of_stages_sharing_a_level_only_the_one_a_level_reaches_can_be_left(self):
        """Far and near both at level 1: a level of 1 lands on the earliest declared, far, so near
        cannot be commanded and is not offered for the stretch."""
        document = heating(acting={"period": {"from": "20:00", "to": "22:00", "end_state": "leave_unchanged"}})
        document["plan"] = {"lower": "floor", "cost": "1"}
        document["output"]["stages"] = [
            {"level": 0, "set": {"far": False, "near": False}},
            {"level": 1, "set": {"far": True, "near": False}},
            {"level": 1, "set": {"far": False, "near": True}},
        ]
        lookahead = Lookahead(document)
        late = lookahead.outlook(9.0, {**BINDINGS, "floor": 6.0}, NOW + 115 * 60, outside_forecast(value=5.0))
        offered = {option.rung for option in late.plan.steps[0].step.options}
        assert offered == {0.0, 1.0}
        assert late.plan.steps[0].option.rung == 1.0
        assert lookahead.level_to_leave(late) == 1.0

    def test_a_plan_never_runs_a_stage_no_level_reaches(self):
        """Near shares far's level and is declared after it, so no level runs it: the plan, which
        would otherwise choose it for its lower draw, runs far, and mixes from far up to both, the
        mix a level between 1 and 2 actually runs."""
        document = heating()
        document["plan"] = {"lower": "floor", "cost": "1"}
        document["output"]["stages"] = [
            {"level": 0, "set": {"far": False, "near": False}},
            {"level": 1, "set": {"far": True, "near": False}},
            {"level": 1, "set": {"far": False, "near": True}},
            {"level": 2, "set": {"far": True, "near": True}},
        ]
        document["devices"]["far"]["power"] = 2.0
        document["devices"]["near"]["power"] = 1.0
        lookahead = Lookahead(document)
        outlook = lookahead.outlook(9.0, {**BINDINGS, "floor": 12.0}, NOW, outside_forecast(value=5.0))
        assert [dict(stage.states) for stage in lookahead.ladder] == [
            {"far": False, "near": False},
            {"far": True, "near": False},
            {"far": True, "near": True},
        ]
        offered = {option.rung for option in outlook.plan.steps[0].step.options}
        assert {1.0, 1.5, 2.0} <= offered and max(offered) == 2.0
        for planned in outlook.plan.steps:
            stage = lookahead.ladder[int(planned.option.rung)]
            assert bracket(lookahead.ladder, lookahead._level_of(planned.option.rung))[0] is stage

    def test_the_stage_left_is_the_one_commanded_where_a_cap_makes_its_level_the_top(self):
        """A cap of 1.5 makes level 1 the top of the capped ladder. The controller commands the
        level on that ladder, so the stage the plan chose must be the one it lands on there."""
        document = heating(acting={"period": {"from": "20:00", "to": "22:00", "end_state": "leave_unchanged"}})
        document["plan"] = {"lower": "floor", "cost": "1"}
        document["output"]["max_level"] = "1.5"
        document["output"]["stages"] = [
            {"level": 0, "set": {"far": False, "near": False}},
            {"level": 1, "set": {"far": True, "near": False}},
            {"level": 1, "set": {"far": False, "near": True}},
            {"level": 2, "set": {"far": True, "near": True}},
        ]
        lookahead = Lookahead(document)
        late = lookahead.outlook(9.0, {**BINDINGS, "floor": 6.0}, NOW + 115 * 60, outside_forecast(value=5.0))
        chosen = lookahead.ladder[int(late.plan.steps[0].option.rung)]
        level = lookahead.level_to_leave(late)
        lower, upper = bracket(cap_ladder(lookahead.ladder, 1.5), level)
        assert lower is upper is chosen
        assert dict(chosen.states) == {"far": True, "near": False}

    def test_a_model_term_for_the_controlled_input_is_no_plan(self):
        document = heating()
        document["model"]["inputs"]["inside"] = 0.1
        with pytest.raises(PlanningError, match="model.inputs.inside is a term for the input controls names"):
            Lookahead(document).outlook(READING, BINDINGS, NOW, outside_forecast())

    def test_a_horizon_shorter_than_a_step_is_no_plan(self):
        """A 12-minute horizon reaches less than one whole 15-minute step, and the message names
        the setting that bounds it."""
        document = heating(plan={"lower": "floor", "horizon_hours": 0.2})
        with pytest.raises(PlanningError, match="plan.horizon_hours reaches 12 minutes ahead, less than one whole"):
            Lookahead(document).outlook(READING, BINDINGS, NOW + 600, outside_forecast())

    def test_a_mix_that_differs_only_in_a_driven_device_can_be_left(self):
        """A driven device holds one interpolated value across the window, so a mix between two
        stages that differ only in it is a state the devices can be left in; one that switches
        a heater is not."""
        document = heating(acting={"period": {"from": "20:00", "to": "22:00", "end_state": "leave_unchanged"}})
        document["plan"] = {"lower": "floor", "cost": "1"}
        document["devices"]["near"] = {
            "source": "hue",
            "device": "Lamp",
            "parameter": "brightness_pct",
            "power": {0: 0, 100: 0.04},
        }
        for stage, value in zip(document["output"]["stages"], (0, 50, 100)):
            stage["set"]["near"] = value
        outlook = Lookahead(document).outlook(9.0, {**BINDINGS, "floor": 6.0}, NOW, outside_forecast(value=5.0))
        rungs = sorted(option.rung for option in outlook.plan.steps[choosing(outlook)].step.options)
        assert rungs == [0.0, 1.0, 1.25, 1.5, 1.75, 2.0]

    def test_a_mix_of_a_driven_device_draws_what_its_table_gives_at_the_value_it_runs(self):
        """A dimmer mixed between 0 and 100 runs at one value between them for the window, so a
        quarter of the way up it draws the table's figure at 25, 0.009, not a quarter of 0.04; a
        switched heater mixed the same way is time-shared, so it does draw a quarter."""
        document = heating()
        document["devices"]["near"] = {
            "source": "hue",
            "device": "Lamp",
            "parameter": "brightness_pct",
            "power": {0: 0, 50: 0.018, 100: 0.04},
        }
        document["output"]["stages"] = [
            {"level": 0, "set": {"far": False, "near": 0}},
            {"level": 1, "set": {"far": True, "near": 100}},
        ]
        options = {option.rung: option for option in Lookahead(document)._rungs()}
        far = document["devices"]["far"]["power"]
        assert options[0.25].power == pytest.approx(0.25 * far + 0.009)
        assert options[0.75].power == pytest.approx(0.75 * far + 0.029)

    def test_devices_left_unchanged_by_a_gate_on_the_reading_cannot_be_planned(self):
        document = heating(acting={"when": "inside < 25", "safe_state": "leave_unchanged"})
        with pytest.raises(PlanningError, match="left unchanged"):
            Lookahead(document).outlook(9.0, {**BINDINGS, "inside": 9.0}, NOW, outside_forecast())

    def test_devices_left_unchanged_by_also_when_on_the_reading_cannot_be_planned(self):
        document = heating(
            acting={
                "period": {"from": "20:00", "to": "22:00", "also_when": "inside < 5", "end_state": "leave_unchanged"}
            }
        )
        with pytest.raises(PlanningError, match="left unchanged"):
            Lookahead(document).outlook(9.0, {**BINDINGS, "inside": 9.0}, NOW, outside_forecast())

    def test_acting_when_is_read_with_each_steps_values(self):
        document = heating(acting={"when": "outside < 10"})
        forecasts = outside_forecast(value=lambda moment: 5.0 if moment < NOW + 6 * HOUR else 15.0)
        outlook = Lookahead(document).outlook(READING, BINDINGS, NOW, forecasts)
        assert len(outlook.plan.steps[4].step.options) == ACTING
        assert len(outlook.plan.steps[30].step.options) == 1

    def test_an_input_only_acting_when_reads_is_given_values_ahead(self):
        document = heating(acting={"when": "door < 1"})
        document["inputs"]["door"] = {"source": "nuki", "field": "door_state", "fallback": 0}
        outlook = Lookahead(document).outlook(READING, {**BINDINGS, "door": 1.0}, NOW, outside_forecast())
        ahead = at(outlook, AHEAD)
        assert len(outlook.plan.steps[0].step.options) == 1
        assert outlook.sources[ahead]["door"] == FROM_FALLBACK
        assert len(outlook.plan.steps[ahead].step.options) == ACTING

    def test_an_input_only_also_when_reads_is_given_values_ahead(self):
        document = heating(acting={"period": {"from": "23:30", "to": "05:30", "also_when": "boost > 0"}})
        document["inputs"]["boost"] = {"source": "myenergi", "field": "che", "fallback": 0}
        outlook = Lookahead(document).outlook(READING, {**BINDINGS, "boost": 1.0}, NOW, outside_forecast())
        ahead = at(outlook, AHEAD)
        assert len(outlook.plan.steps[0].step.options) == CYCLE_ACTING
        assert outlook.sources[ahead]["boost"] == FROM_FALLBACK
        assert len(outlook.plan.steps[ahead].step.options) == 1


class TestTheRungs:
    def test_mixes_of_neighbouring_rungs_are_offered_with_their_weighted_draw(self):
        outlook = Lookahead(heating()).outlook(READING, BINDINGS, NOW, outside_forecast())
        by_rung = {option.rung: option for option in outlook.plan.steps[at(outlook, AHEAD)].step.options}
        assert sorted(by_rung) == [0.0, 0.25, 0.5, 0.75, 1.0, 1.25, 1.5, 1.75, 2.0]
        assert by_rung[1.5].outputs == {"far": 1.0, "near": 0.5}
        assert by_rung[1.5].power == pytest.approx(1.75)
        assert by_rung[1.5].dwells == (), "time-shared over many cycles, a longer step's mix averages"

    def test_over_a_cycle_the_mixes_come_in_twentieths_with_the_dwells_the_window_runs(self):
        """Lower stage first, then the upper, as `staging.plan_window` commands them."""
        options = Lookahead(heating()).outlook(READING, BINDINGS, NOW, outside_forecast()).plan.steps[0].step.options
        by_rung = {round(option.rung, 9): option for option in options}
        assert len(by_rung) == CYCLE_ACTING
        mix = by_rung[1.35]
        assert mix.outputs == pytest.approx({"far": 1.0, "near": 0.35})
        assert mix.dwells == (
            (pytest.approx(0.65), {"far": 1.0, "near": 0.0}),
            (pytest.approx(0.35), {"far": 1.0, "near": 1.0}),
        )

    def test_over_a_cycle_a_share_shorter_than_a_device_s_minimum_is_not_offered(self):
        """Near may not switch inside 120 seconds, so of the 300-second cycle no mix spends less than
        that either side of the switch: shares from 0.4 to 0.6."""
        document = heating()
        document["devices"]["near"]["min_transition_seconds"] = 120
        options = Lookahead(document).outlook(READING, BINDINGS, NOW, outside_forecast()).plan.steps[0].step.options
        above = sorted(round(option.rung - 1, 9) for option in options if 1 < option.rung < 2)
        assert above == [0.4, 0.45, 0.5, 0.55, 0.6]

    def test_the_cap_is_applied_at_each_step_with_that_step_s_values(self):
        """A cap on grid carbon, read from its stored forecast: where the grid is dirty the
        top rung, and every mix that spends time on it, is not offered."""
        document = heating()
        document["inputs"]["grid"] = {"source": "carbonintensity", "field": "intensity_actual"}
        document["output"]["max_level"] = "if(grid > 300, 1, 2)"
        forecasts = {
            **outside_forecast(),
            "grid": (
                0,
                {24: hourly(NOW - HOUR, NOW + 24 * HOUR, lambda moment: 400 if moment < NOW + 4 * HOUR else 100)},
            ),
        }
        planning = Lookahead(document)
        assert "grid" in planning.reads
        steps = planning.outlook(READING, {**BINDINGS, "grid": 400.0}, NOW, forecasts).plan.steps
        assert max(option.rung for option in steps[0].step.options) == 1.0
        assert max(option.rung for option in steps[20].step.options) == 2.0

    def test_a_cap_below_the_lowest_rung_leaves_the_lowest_as_the_ladder_does(self):
        """`staging.cap_ladder` keeps the lowest rung under any cap, so the plan must too, or it
        offers nothing to run."""
        document = heating()
        document["output"]["max_level"] = "-1"
        outlook = Lookahead(document).outlook(READING, BINDINGS, NOW, outside_forecast())
        assert [option.rung for option in outlook.plan.steps[0].step.options] == [0.0]

    def test_a_cap_on_the_controlled_reading_is_worked_out_at_the_reading_predicted(self):
        """A cut-out on the room itself: open below 9, closed from it. The plan offers the rungs
        and decides at each reading it considers whether they are open."""
        document = heating()
        document["output"]["max_level"] = "if(inside >= 9, 0, 2)"
        planning = Lookahead(document)
        assert "inside" not in planning.reads, "predicted, not read"
        step = planning.outlook(8.0, {**BINDINGS, "inside": 8.0}, NOW, outside_forecast()).plan.steps[2].step
        top = max(step.options, key=lambda option: option.rung)
        assert step.allowed(8.5, top) and not step.allowed(9.5, top)
        assert step.allowed(9.5, min(step.options, key=lambda option: option.rung))

    def test_a_gate_on_the_controlled_reading_closes_to_the_end_state_where_it_says_so(self):
        document = heating(acting={"when": "inside < 9"})
        outlook = Lookahead(document).outlook(8.0, {**BINDINGS, "inside": 8.0}, NOW, outside_forecast())
        step = outlook.plan.steps[at(outlook, AHEAD)].step
        left = [option for option in step.options if option.rung is None]
        assert len(left) == 1 and len(step.options) == ACTING + 1
        assert step.allowed(9.5, left[0]) and not step.allowed(8.5, left[0])
        assert not step.allowed(9.5, whole(step.options)[-1])

    def test_a_cost_on_the_controlled_reading_is_priced_at_the_reading_predicted(self):
        document = heating()
        document["plan"]["cost"] = "inside * 2"
        step = Lookahead(document).outlook(8.0, {**BINDINGS, "inside": 8.0}, NOW, outside_forecast()).plan.steps[1].step
        assert step.price_at(7.0) == 14.0 and step.price_at(9.0) == 18.0

    def test_a_penalty_is_worked_out_at_the_reading_predicted_with_the_steps_inputs(self):
        document = heating()
        document["plan"]["penalty"] = "max(floor + outside - inside, 0) * 10"
        outlook = Lookahead(document).outlook(8.0, {**BINDINGS, "inside": 8.0}, NOW, outside_forecast(value=4.0))
        step = outlook.plan.steps[at(outlook, AHEAD)].step
        # floor 8 plus outside 4 is 12: 10 an hour per degree below it, over a quarter hour.
        assert step.penalty(11.0) == 10.0 and step.penalty(13.0) == 0.0
        assert step.penalty_over(11.0) == pytest.approx(2.5)
        assert outlook.plan.penalty > 0.0

    def test_without_a_penalty_no_step_has_one(self):
        outlook = Lookahead(heating()).outlook(READING, BINDINGS, NOW, outside_forecast())
        assert all(planned.step.penalty is None for planned in outlook.plan.steps)

    def test_a_penalty_that_cannot_be_evaluated_is_no_plan_naming_the_step(self):
        document = heating()
        document["plan"]["penalty"] = "inside / (outside - 4)"
        with pytest.raises(PlanningError, match=r"at 2026-12-0\dT\d\d:\d\d:00Z: division by zero"):
            Lookahead(document).outlook(8.0, {**BINDINGS, "inside": 8.0}, NOW, outside_forecast(value=4.0))

    def test_a_rungs_power_is_the_sum_of_its_devices(self):
        outlook = Lookahead(heating()).outlook(READING, BINDINGS, NOW, outside_forecast())
        assert [option.power for option in whole(outlook.plan.steps[0].step.options)] == [0.0, 1.0, 2.5]

    def test_a_driven_device_is_costed_from_its_table(self):
        document = heating()
        document["devices"]["near"] = {
            "source": "hue",
            "device": "Lamp",
            "parameter": "brightness_pct",
            "power": {0: 0, 100: 0.04},
        }
        for stage, value in zip(document["output"]["stages"], (0, 50, 100)):
            stage["set"]["near"] = value
        document["model"]["devices"]["near"] = 0.01
        outlook = Lookahead(document).outlook(READING, BINDINGS, NOW, outside_forecast())
        options = whole(outlook.plan.steps[0].step.options)
        assert [option.power for option in options] == pytest.approx([0.0, 1.02, 1.04])

    def test_without_a_cost_it_keeps_the_limits_drawing_least(self):
        """Outside at 7, the floor of 8 needs three quarters of the far heater. With no cost the
        plan that keeps the floor drawing least wins: the 0.75 mix, not whole rung 1, which keeps
        it too but draws more."""
        document = heating(plan={"lower": "floor"})
        outlook = Lookahead(document).outlook(READING, BINDINGS, NOW, outside_forecast(value=7.0))
        assert outlook.plan.excursion == pytest.approx(0.0, abs=1e-6)
        assert {planned.option.rung for planned in outlook.plan.steps[at(outlook, NOW + HOUR) :]} == {0.75}
        priced = heating(plan={"lower": "floor", "cost": "1"})
        same = Lookahead(priced).outlook(READING, BINDINGS, NOW, outside_forecast(value=7.0))
        assert [p.option.rung for p in outlook.plan.steps] == [p.option.rung for p in same.plan.steps]

    def test_a_device_with_no_power_is_no_plan(self):
        document = heating()
        del document["devices"]["near"]["power"]
        with pytest.raises(PlanningError, match="'near' declares no power"):
            Lookahead(document).outlook(READING, BINDINGS, NOW, outside_forecast())


class TestWhenThereIsNoPlan:
    def test_a_model_without_its_own_term(self):
        document = heating()
        del document["model"]["self"]
        with pytest.raises(PlanningError, match="no usable model"):
            Lookahead(document).outlook(READING, BINDINGS, NOW, outside_forecast())

    def test_forecasts_reaching_less_than_one_step(self):
        """With a horizon that reaches further, the message blames the forecasts, not the horizon."""
        forecasts = {"outside": (0, {3: [(NOW - 0.05 * HOUR, 1.0), (NOW + 0.05 * HOUR, 1.0)]})}
        document = heating(plan={"lower": "floor", "horizon_hours": 12})
        with pytest.raises(PlanningError, match="the stored forecasts reach .* less than one whole"):
            Lookahead(document).outlook(READING, BINDINGS, NOW, forecasts)

    def test_a_rule_that_cannot_be_evaluated_at_a_step(self):
        document = heating()
        document["plan"]["cost"] = "1 / (outside - 4)"
        with pytest.raises(PlanningError, match="2026-12-01T20:15:00Z"):
            Lookahead(document).outlook(READING, BINDINGS, NOW, outside_forecast(value=4.0))

    def test_a_rule_that_does_not_parse_is_a_configuration_fault(self):
        with pytest.raises(ConfigError, match="plan.lower"):
            Lookahead(heating(plan={"lower": "floor +"}))

    @pytest.mark.parametrize("key", ["step_minutes", "horizon_hours"])
    @pytest.mark.parametrize("value", [0, -15, "15m", True, float("inf")])
    def test_a_step_or_horizon_that_is_not_a_positive_number_is_a_configuration_fault(self, key, value):
        with pytest.raises(ConfigError, match=f"plan.{key} must be a positive number"):
            Lookahead(heating(plan={"lower": "floor", key: value}))


def real_handler(source_class, section):
    """Return a real source class's handler for a settings section, without a settings file.

    The real class rather than a stand-in, because what a source says it forecasts, and whether
    that depends on forecasting being switched on, is the class's own behaviour.

    Args:
        source_class (type): the source's class
        section (dict): its settings section

    Returns:
        DataHandler: the handler, holding only its section
    """
    handler = source_class.__new__(source_class)
    handler.source = source_class.__name__.lower()
    handler.source_settings = section
    return handler


class TestStoredForecasts:
    SECTIONS = {
        "openmeteo": (OpenMeteo, {"latitude": 1, "longitude": 1, "forecast_hours": [24, 3]}),
        "carbonintensity": (CarbonIntensity, {"forecast_hours": [4]}),
    }

    class Asked(list):
        """The range reads made, oldest first, and the sections the stand-in handlers hold."""

        ahead: list
        sections: dict

    @pytest.fixture
    def reads(self, monkeypatch):
        asked = self.Asked()
        asked.ahead = []
        sections = dict(self.SECTIONS)

        @contextlib.contextmanager
        def handler(source, enabled, settings_file=None, instance=None):
            source_class, section = sections[source]
            yield real_handler(source_class, section)

        def history(session, settings, handler, field, start, end, limit, ahead=False):
            asked.append((field, start, end, limit))
            asked.ahead.append(ahead)
            return hourly(NOW - HOUR, NOW + 3 * HOUR, 1.0)

        monkeypatch.setattr(lookahead, "source_handler", handler)
        monkeypatch.setattr(lookahead, "history_points", history)
        asked.sections = sections
        return asked

    def found(self, document):
        return stored_forecasts(None, {}, Lookahead(document), NOW, frozenset())

    def test_each_collected_lead_time_is_read_from_before_now_to_as_far_as_it_reaches(self, reads):
        found = self.found(heating())
        assert sorted(found["outside"][1]) == [3, 24]
        assert found["outside"][0] == 0
        assert [(field, start, end) for field, start, end, _ in reads] == [
            ("temperature_2m_forecast_3h", "2026-12-01T17:00:00Z", "2026-12-02T00:00:00Z"),
            ("temperature_2m_forecast_24h", "2026-12-01T17:00:00Z", "2026-12-02T21:00:00Z"),
        ]

    def test_with_forecasting_switched_off_an_input_takes_its_fallback(self, reads):
        """The source still says which fields it would forecast; that is not a forecast."""
        reads.sections["openmeteo"] = (OpenMeteo, {"latitude": 1, "longitude": 1})
        document = heating(plan={"lower": "floor", "horizon_hours": 6})
        document["inputs"]["outside"]["fallback"] = 5.0
        assert self.found(document) == {}
        assert reads == []
        outlook = Lookahead(document).outlook(READING, BINDINGS, NOW, {})
        assert outlook.sources[at(outlook, AHEAD)]["outside"] == FROM_FALLBACK

    def test_an_input_whose_field_is_not_forecast_is_left_out(self, reads):
        reads.sections["openmeteo"] = (
            OpenMeteo,
            {"latitude": 1, "longitude": 1, "fields": ["dew_point_2m"], "forecast_hours": [3]},
        )
        assert self.found(heating()) == {}
        assert reads == []

    def test_an_input_reporting_a_difference_takes_the_forecast_s_change(self, reads, monkeypatch):
        """Over the source's collection interval: a temperature forecast to rise by a degree an
        hour, collected every 15 minutes, reads as a quarter of a degree."""
        reads.sections["openmeteo"] = (
            OpenMeteo,
            {"latitude": 1, "longitude": 1, "interval": 900, "forecast_hours": [24]},
        )
        monkeypatch.setattr(
            lookahead,
            "history_points",
            lambda *args, **kwargs: hourly(NOW - HOUR, NOW + 24 * HOUR, lambda moment: (moment - NOW) / HOUR),
        )
        document = heating()
        document["inputs"]["rising"] = {"source": "openmeteo", "field": "temperature_2m", "difference": True}
        document["plan"]["cost"] = "if(rising > 0, 6.6, 36.3)"
        found = self.found(document)
        assert found["rising"][2] == 900.0
        outlook = Lookahead(document).outlook(READING, {**BINDINGS, "rising": -0.5}, NOW, found)
        ahead = at(outlook, AHEAD)
        assert outlook.plan.steps[0].step.price == 36.3, "now, the reading: falling"
        assert outlook.values[ahead]["rising"] == pytest.approx(0.25)
        assert outlook.sources[ahead]["rising"] == "forecast 24h"
        assert outlook.plan.steps[ahead].step.price == 6.6

    RATES = {"product_code": "AGILE-24-10-01", "tariff_code": "E-1R-AGILE-24-10-01-C", "rates_ahead": True}

    def priced(self):
        document = heating()
        document["inputs"]["price"] = {"source": "octopus", "field": "unit_rate_p_per_kwh"}
        document["plan"]["cost"] = "price"
        return document

    def test_a_published_field_is_read_once_from_the_forecast_measurement(self, reads):
        """Under the live field's own name, with no lead time, and far enough ahead to reach
        whatever the source stored: a published price is the same however far ahead it was read."""
        reads.sections["octopus"] = (Octopus, dict(self.RATES))
        found = self.found(self.priced())
        assert list(found["price"][1]) == [PUBLISHED_LEAD]
        assert found["price"][0] == 0
        published = [(read, ahead) for read, ahead in zip(reads, reads.ahead) if read[0] == "unit_rate_p_per_kwh"]
        assert [(field, start, end) for (field, start, end, _), _ in published] == [
            ("unit_rate_p_per_kwh", "2026-12-01T17:00:00Z", "2026-12-08T20:00:00Z")
        ]
        assert [ahead for _, ahead in published] == [True]
        assert not any(ahead for read, ahead in zip(reads, reads.ahead) if read[0] != "unit_rate_p_per_kwh")

    def test_a_plan_takes_a_published_value_ahead_and_says_so(self, reads, monkeypatch):
        reads.sections["octopus"] = (Octopus, dict(self.RATES))
        found = self.found(self.priced())
        found["price"] = (
            0,
            {PUBLISHED_LEAD: hourly(NOW - HOUR, NOW + 3 * HOUR, lambda moment: 10.0 + (moment - NOW) / HOUR)},
        )
        outlook = Lookahead(self.priced()).outlook(READING, {**BINDINGS, "price": 99.0}, NOW, found)
        ahead = at(outlook, AHEAD)
        assert outlook.sources[ahead]["price"] == FROM_PUBLISHED
        assert outlook.values[ahead]["price"] == pytest.approx(
            10.0 + (outlook.plan.steps[ahead].step.start - NOW) // HOUR
        )

    def test_with_published_values_switched_off_a_priced_input_takes_its_fallback(self, reads):
        reads.sections["octopus"] = (Octopus, {**self.RATES, "rates_ahead": False})
        document = self.priced()
        document["inputs"]["price"]["fallback"] = 30.0
        found = self.found(document)
        assert "price" not in found
        assert "unit_rate_p_per_kwh" not in [field for field, *_ in reads]

    def test_an_input_naming_a_forecast_field_reads_the_base_fields_forecasts(self, reads):
        document = heating()
        document["inputs"]["outside"]["field"] = "temperature_2m_forecast_3h"
        found = self.found(document)
        assert found["outside"][0] == 3
        assert reads[0][0] == "temperature_2m_forecast_3h"

    def test_carbon_intensitys_measured_field_takes_the_intensity_forecast(self, reads):
        """The forecast is stored as ``intensity``, which is not a live field; the source says
        the measured ``intensity_actual`` is what it forecasts."""
        document = heating()
        document["inputs"]["grid"] = {"source": "carbonintensity", "field": "intensity_actual"}
        document["plan"]["cost"] = "grid"
        found = self.found(document)
        assert sorted(found["grid"][1]) == [4]
        assert ("intensity_forecast_4h",) == tuple(field for field, *_ in reads if field.startswith("intensity"))

    def test_carbon_intensitys_forecast_of_the_current_half_hour_is_not_a_forecast_ahead(self, reads):
        document = heating()
        document["inputs"]["grid"] = {"source": "carbonintensity", "field": "intensity_forecast", "fallback": 200}
        document["plan"]["cost"] = "grid"
        assert "grid" not in self.found(document)

    def test_a_series_too_long_to_be_one_plans_is_refused_rather_than_buffered(self, reads, monkeypatch):
        monkeypatch.setattr(
            lookahead,
            "history_points",
            lambda *args, **kwargs: [(NOW + index, 1.0) for index in range(MAX_FORECAST_POINTS + 1)],
        )
        with pytest.raises(PlanningError, match="more than"):
            self.found(heating())

    def test_the_bound_holds_the_longest_lead_any_source_allows(self):
        """Every registered source that forecasts, so one added later is counted. Quarter-hour
        slots are the finest any of them stores."""
        leads = [source_class(name).FORECAST_MAX_LEAD_HOURS for name in known_sources()]
        longest = max(lead for lead in leads if lead is not None)
        assert MAX_FORECAST_POINTS > (longest + 1) * 4 + lookahead._LOOKBACK_SECONDS / 900

    def test_reads_stop_once_the_deadline_has_passed(self, reads):
        """Each read delays the window's first command; once the allowance is spent, no more."""
        ticks = iter([0.0, 10.0, 20.0])
        with pytest.raises(planner_module.PlanningTimeout, match="took longer than planning may take"):
            stored_forecasts(None, {}, Lookahead(heating()), NOW, frozenset(), deadline=5.0, clock=lambda: next(ticks))
        assert len(reads) == 1

    def test_a_deadline_without_a_clock_is_measured_on_the_monotonic_clock(self, reads):
        """The clock defaults as the planner's does, rather than being called as None."""
        with pytest.raises(planner_module.PlanningTimeout, match="took longer than planning may take"):
            stored_forecasts(None, {}, Lookahead(heating()), NOW, frozenset(), deadline=0.0)

    def test_the_clock_is_never_read(self, reads):
        document = heating()
        document["plan"]["cost"] = "time"
        self.found(document)
        assert all("minute" not in field for field, *_ in reads)

    SLOTS = {"product_code": "AGILE-24-10-01", "tariff_code": "E-1R-AGILE-24-10-01-C", "charging_slots": True}

    def slotted(self, field="dispatches"):
        document = heating()
        document["inputs"]["slot"] = {"source": "octopus", "field": field, "fallback": 0}
        document["plan"]["cost"] = "if(slot > 0, 6.6, 30)"
        return document

    def test_the_current_plan_of_dispatches_is_read_ahead_as_published_values_are(self, reads):
        reads.sections["octopus"] = (Octopus, dict(self.SLOTS))
        found = self.found(self.slotted())
        assert list(found["slot"][1]) == [PUBLISHED_LEAD]
        assert [(read, ahead) for read, ahead in zip(reads, reads.ahead) if read[0] == "dispatches"] == [
            (("dispatches", "2026-12-01T17:00:00Z", "2026-12-08T20:00:00Z", MAX_FORECAST_POINTS + 1), True)
        ]

    def test_a_completed_dispatch_has_nothing_ahead_and_takes_its_fallback(self, reads):
        reads.sections["octopus"] = (Octopus, dict(self.SLOTS))
        found = self.found(self.slotted("delta_kwh"))
        assert "slot" not in found
        assert "delta_kwh" not in [field for field, *_ in reads]

    def test_with_the_switch_off_the_plan_takes_its_fallback(self, reads):
        reads.sections["octopus"] = (Octopus, {**self.SLOTS, "charging_slots": False})
        assert "slot" not in self.found(self.slotted())


class TestTheModuleStandsAlone:
    def test_importing_it_loads_nothing_from_the_mcp_layer(self):
        """A control process plans with the MCP SDK absent. Imported in a fresh interpreter,
        because this one has the MCP modules loaded by other tests already."""
        import subprocess
        import sys

        script = (
            "import sys, toinflux.lookahead\n"
            "print(sorted(m for m in sys.modules if m == 'mcp' or m.startswith(('mcp.', 'toinflux.mcp'))))"
        )
        result = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, timeout=60)
        assert result.returncode == 0, result.stderr
        assert result.stdout.strip() == "[]"


class TestThePlanOffersOnlyWhatTheDevicesCanDo:
    """A mix is time-shared within each cycle, so one shorter than a changing device's minimum is
    never run, and a device still inside its minimum keeps its state for this cycle."""

    @staticmethod
    def mixes(lookahead):
        return sorted(option.rung for option in lookahead._rungs() if option.rung != int(option.rung))

    def test_with_no_minimum_every_mix_is_offered(self):
        assert self.mixes(Lookahead(heating())) == [0.25, 0.5, 0.75, 1.25, 1.5, 1.75]

    def test_a_mix_whose_share_the_minimum_would_collapse_is_not_offered(self):
        """Five-minute cycles: a quarter is 75 s and a half 150 s. A 100 s minimum on the near
        heater leaves only the half between the rungs that switch it, and the far heater's
        mixes alone."""
        document = heating()
        document["devices"]["near"]["min_transition_seconds"] = 100
        assert self.mixes(Lookahead(document)) == [0.25, 0.5, 0.75, 1.5]

    def test_a_minimum_longer_than_half_a_cycle_leaves_only_whole_rungs_for_that_device(self):
        document = heating()
        document["output"]["min_transition_seconds"] = 600
        assert self.mixes(Lookahead(document)) == []

    def test_a_driven_device_s_minimum_does_not_constrain_a_mix(self):
        """A dimmer holds one value across the window rather than switching within it."""
        document = heating()
        document["devices"]["near"].update({"parameter": "brightness_pct", "power": {"0": 0.0, "100": 1.5}})
        document["devices"]["near"]["min_transition_seconds"] = 600
        for stage, value in zip(document["output"]["stages"], (0, 0, 100)):
            stage["set"]["near"] = value
        assert 1.5 in self.mixes(Lookahead(document))

    def outlook(self, frozen, states, reading=6.0):
        lookahead = Lookahead(heating())
        bindings = {**BINDINGS, "inside": reading}
        return lookahead.outlook(reading, bindings, NOW, outside_forecast(), frozen=frozen, states=states)

    def test_a_device_still_inside_its_minimum_is_not_moved_by_the_first_step(self):
        """Below the floor, so the plan would heat at once; the far heater may not switch on yet,
        so the first step runs only what leaves it off - nothing, on this ladder - and the
        steps after it are free."""
        free = self.outlook(frozenset(), {"far": False, "near": False})
        held = self.outlook(frozenset({"far"}), {"far": False, "near": False})
        assert free.plan.steps[0].option.rung > 0
        assert held.plan.steps[0].option.rung == 0
        assert any(planned.option.rung > 0 for planned in held.plan.steps[1:])

    def test_a_device_held_where_it_already_is_constrains_nothing_it_would_not(self):
        """Held on, below the floor: the plan heats anyway, and every rung it can use keeps it on."""
        held = self.outlook(frozenset({"far"}), {"far": True, "near": False})
        assert held.plan.steps[0].option.rung >= 1

    def test_devices_in_a_state_the_ladder_does_not_describe_are_not_held(self):
        """Near on and far off is on no rung, so nothing can keep them there: as the window does,
        the plan is left free rather than left with nothing."""
        free = self.outlook(frozenset(), {"far": False, "near": True})
        held = self.outlook(frozenset({"far", "near"}), {"far": False, "near": True})
        assert held.plan.steps[0].option.rung == free.plan.steps[0].option.rung

    def test_the_model_planned_with_can_be_corrected(self):
        """A bias that says the room loses heat faster is what the plan predicts with."""
        lookahead = Lookahead(heating())
        assert lookahead.model is not None
        corrected = dataclasses.replace(lookahead.model, constant=lookahead.model.constant - 0.5)
        plain = lookahead.outlook(READING, BINDINGS, NOW, outside_forecast())
        colder = lookahead.outlook(READING, BINDINGS, NOW, outside_forecast(), model=corrected)
        assert plain.plan.steps[0].option == colder.plan.steps[0].option
        assert colder.plan.steps[0].reading < plain.plan.steps[0].reading


class TestTheReadingCheapestToHold:
    """The outlook's setpoint, which a planned cycle records: worked out by
    :func:`~toinflux.planner.cheapest_hold` from each step's terms with every rung on the
    ladder, whatever the control may run now, over the steps the devices running now are for."""

    def outlook(self, frozen=frozenset(), states=None, reading=6.0, **kwargs):
        planning = Lookahead(heating())
        bindings = {**BINDINGS, "inside": reading}
        return planning.outlook(reading, bindings, NOW, outside_forecast(), frozen=frozen, states=states, **kwargs)

    def test_it_is_worked_out_and_kept_with_the_plan(self):
        outlook = self.outlook()
        assert outlook.setpoint is not None and math.isfinite(outlook.setpoint)

    def test_a_device_held_by_its_minimum_moves_no_step_s_target(self, monkeypatch):
        """Each step's target is worked out with every rung on the ladder, so a heater that must
        stay off for a few minutes more gives each step it is asked about the same target, though
        the plan's first step changes."""

        def targets(*args, **kwargs):
            seen = {}

            def recording(model, step, reading, drift):
                seen[step.start] = planner_module.cheapest_hold(model, step, reading, drift)
                return seen[step.start]

            monkeypatch.setattr(lookahead, "cheapest_hold", recording)
            return self.outlook(*args, **kwargs), seen

        free, free_targets = targets(states={"far": False, "near": False})
        held, held_targets = targets(frozenset({"far"}), {"far": False, "near": False})
        assert held.plan.steps[0].option != free.plan.steps[0].option
        assert held_targets
        for start, target in held_targets.items():
            assert target == free_targets[start]

    def test_a_device_held_by_its_minimum_can_stop_the_heat_now_and_so_the_target_ahead(self):
        """At 10 at 20:00, a floor of 12 from 21:00 needs heat from now, and the setpoint is 12.
        With the heater the first rung runs held off by its minimum, nothing can run this cycle,
        so the setpoint is this half-hour's floor of 8: what runs now chooses the targets."""
        raised = self.raised(1260, 1320)
        bindings = {**BINDINGS, "inside": 10.0}
        free = raised.outlook(10.0, bindings, NOW, outside_forecast(), states={"far": False, "near": False})
        held = raised.outlook(
            10.0, bindings, NOW, outside_forecast(), frozen=frozenset({"far"}), states={"far": False, "near": False}
        )
        assert free.plan.steps[0].option.rung > 0 and held.plan.steps[0].option.rung == 0
        assert free.setpoint == pytest.approx(12.0)
        assert held.setpoint == pytest.approx(8.0)

    def test_it_is_worked_out_with_the_model_planned_with(self, monkeypatch):
        """The bias-corrected model, as the plan is, and the first step's limits moved in by the
        backoff."""
        seen = []

        def recording(model, step, reading, drift):
            seen.append((model, step, drift))
            return planner_module.Target(reading=1.0)

        monkeypatch.setattr(lookahead, "cheapest_hold", recording)
        plain = Lookahead(heating()).model
        assert plain is not None
        corrected = dataclasses.replace(plain, constant=plain.constant - 0.5)
        outlook = self.outlook(model=corrected, backoff=0.25)
        assert outlook.setpoint == 1.0
        assert seen
        for model, step, drift in seen:
            assert model is corrected
            assert drift == 1
            assert step.lower == pytest.approx(step.limits[0] + 0.25)

    @pytest.mark.parametrize(
        "changes",
        [
            {"acting": {"when": "inside < 5"}},
            {"output_max_level": "if(inside > 5, 0, 2)"},
            {"output_max_level": "1"},
        ],
        ids=["a gate on the reading", "a cap on the reading", "a fixed cap"],
    )
    def test_what_the_control_may_do_now_does_not_move_it(self, monkeypatch, changes):
        """Where the control wants the reading, not where it may take it: every rung on the ladder,
        with nothing closed off by a gate or cap, so a heater the gate keeps off does not make the
        readings it cannot reach look free to hold."""
        seen = []

        def recording(model, step, reading, drift):
            seen.append(step)
            return planner_module.Target(reading=1.0)

        monkeypatch.setattr(lookahead, "cheapest_hold", recording)
        document = heating()
        if "acting" in changes:
            document["acting"] = changes["acting"]
        else:
            document["output"]["max_level"] = changes["output_max_level"]
        planning = Lookahead(document)
        planning.outlook(6.0, {**BINDINGS, "inside": 6.0}, NOW, outside_forecast())
        assert seen
        for step in seen:
            assert step.allowed is None
            assert step.options == planning._rungs(cycle=True)

    @staticmethod
    def raised(start, end):
        """A room that settles at 10 unheated, with a floor of 8 except 12 from ``start`` to
        ``end`` minutes into the day: heat is dear all evening, and full heat settles it at 13.2."""
        document = heating()
        document["model"]["constant"] = 5.4
        document["plan"]["lower"] = f"if(time >= {start} and time < {end}, 12, floor)"
        return Lookahead(document)

    def test_while_the_plan_heats_for_a_colder_hour_ahead_the_setpoint_is_that_hour_s(self):
        """At 10 at 20:00, a floor of 12 from 21:00 needs heat from now: this half-hour's own
        target is its floor of 8, below the room, but the heat running now is for 12, and that
        is the setpoint, above the room as a heater on says."""
        outlook = self.raised(1260, 1320).outlook(10.0, {**BINDINGS, "inside": 10.0}, NOW, outside_forecast())
        assert outlook.plan.steps[0].option.rung > 0
        assert outlook.setpoint == pytest.approx(12.0)

    def test_while_the_plan_runs_nothing_the_setpoint_is_this_step_s(self):
        """The same floor of 12 at 23:00, too far off to heat for yet: nothing runs now, so the
        setpoint is now's floor, below the room, though the plan will heat for 12 later."""
        outlook = self.raised(1380, 1440).outlook(10.0, {**BINDINGS, "inside": 10.0}, NOW, outside_forecast())
        assert outlook.plan.steps[0].option.rung == 0
        assert any(planned.option.rung > 0 for planned in outlook.plan.steps)
        assert outlook.setpoint == pytest.approx(8.0)

    def test_heat_bought_now_for_an_hour_it_coasts_through_is_for_that_hour(self):
        """Heat cheap only until 20:15 and a floor of 12 at 20:45, in a room a little below it:
        the plan heats now and coasts through 20:45, so the heat running now is for 12, though
        no step it runs over has that floor."""
        document = heating()
        document["model"]["constant"] = 6.75
        document["plan"]["lower"] = "if(time >= 1245 and time < 1260, 12, floor)"
        document["plan"]["cost"] = "if(time < 1215, 1, 100)"
        outlook = Lookahead(document).outlook(11.5, {**BINDINGS, "inside": 11.5}, NOW, outside_forecast())
        rungs = [planned.option.rung for planned in outlook.plan.steps]
        assert rungs[0] > 0
        first_off = rungs.index(0)
        assert all(rung == 0 for rung in rungs[first_off:])
        starts = [planned.step.start for planned in outlook.plan.steps]
        assert starts[first_off] < NOW + 3600
        assert outlook.setpoint == pytest.approx(12.0)

    def test_heat_running_now_is_not_for_a_hour_after_the_plan_next_heats(self):
        """Heating now for 12 at 21:00, and a floor of 13 at 03:00 the plan heats again for in
        the cheap hours: that later heat is bought then, so the setpoint now is 12, not 13."""
        document = heating()
        document["model"]["constant"] = 5.4
        document["plan"]["lower"] = "if(time >= 1260 and time < 1320, 12, if(time >= 180 and time < 240, 13, floor))"
        outlook = Lookahead(document).outlook(10.0, {**BINDINGS, "inside": 10.0}, NOW, outside_forecast())
        rungs = [planned.option.rung for planned in outlook.plan.steps]
        assert rungs[0] > 0
        first_off = rungs.index(0)
        assert any(rung > 0 for rung in rungs[first_off:])
        assert outlook.setpoint == pytest.approx(12.0)
