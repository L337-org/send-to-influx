"""Tests for toinflux/lookahead.py: what a control expects over the steps ahead.

The documents here are synthetic and stripped to what planning reads. Forecasts are handed in
as :func:`stored_forecasts` returns them, except in ``TestStoredForecasts``, which answers the
range reads from a stand-in handler and canned series.
"""

import contextlib
import copy
import datetime

import pytest

from toinflux import lookahead
from toinflux.exceptions import ConfigError
from toinflux.lookahead import FROM_CLOCK, FROM_FALLBACK, FROM_READING, MAX_FORECAST_POINTS, Lookahead, stored_forecasts
from toinflux.planner import PlanningError

HOUR = 3600.0

#: 20:00 in London on a Tuesday in December, which is 20:00 UTC.
NOW = datetime.datetime(2026, 12, 1, 20, 0, tzinfo=datetime.timezone.utc).timestamp()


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
        "parameters": {
            "floor": 8.0,
            "model_constant": 0.0,
            "model_self": -0.9,
            "model_device_far": 1.2,
            "model_device_near": 1.7,
            "model_input_outside": 0.9,
        },
        "inputs": {
            "inside": {"source": "hue", "field": "temperature_room", "max_age": 300},
            "outside": {"source": "openmeteo", "field": "temperature_2m", "max_age": 10800},
            "time": {"source": "clock", "field": "minute_of_day"},
        },
        "pid": {"input": "inside", "setpoint": "floor", "kp": 500.0, "ki": 0.1, "kd": 0.0},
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


def hourly(start, end, value):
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


def outside_forecast(reach_hours=24, leads=(3, 24), value=4.0):
    """Return stored forecasts of ``outside``: each lead reaching that far, the longest to
    ``reach_hours``.

    Returns:
        dict: as stored_forecasts returns
    """
    series = {}
    for lead in leads:
        series[lead] = hourly(NOW - HOUR, NOW + min(lead, reach_hours) * HOUR, value)
    return {"outside": (0, series)}


BINDINGS = {"floor": 8.0, "inside": 9.0, "outside": 5.0, "time": 1200.0}


class TestTheHorizon:
    def test_it_is_as_far_as_the_stored_forecasts_reach(self):
        planning = Lookahead(heating())
        assert planning.horizon(outside_forecast(reach_hours=24), NOW) == NOW + 24 * HOUR

    def test_it_is_the_soonest_end_among_the_forecast_inputs(self):
        document = heating()
        document["inputs"]["grid"] = {"source": "carbonintensity", "field": "intensity_forecast"}
        document["plan"]["cost"] = "grid"
        forecasts = {**outside_forecast(reach_hours=24), "grid": (0, {47: hourly(NOW - HOUR, NOW + 10 * HOUR, 200)})}
        assert Lookahead(document).horizon(forecasts, NOW) == NOW + 10 * HOUR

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

    def test_a_forecast_stored_no_further_than_now_is_no_plan(self):
        with pytest.raises(PlanningError, match="none is stored ahead"):
            Lookahead(heating()).horizon({"outside": (0, {24: [(NOW, 1.0)]})}, NOW)


class TestWhereEachStepsValuesComeFrom:
    def outlook(self, document=None, forecasts=None, fallen_back=()):
        planning = Lookahead(document or heating())
        return planning.outlook(BINDINGS, NOW, forecasts or outside_forecast(), fallen_back=fallen_back)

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
        assert outlook.plan.steps[4].step.inputs["outside"] == 4.0  # step 4 begins at +1h; +3h on is +4h
        assert outlook.sources[4]["outside"] == "forecast 24h"

    def test_the_clock_takes_its_exact_value_at_each_step(self):
        planning = Lookahead(heating(plan={"lower": "floor", "cost": "time"}))
        outlook = planning.outlook(BINDINGS, NOW, outside_forecast())
        # 20:00 now; the step four hours on is 00:00, and its cost is its minute of the day.
        assert [planned.step.price for planned in outlook.plan.steps][16] == 0.0
        assert outlook.plan.steps[1].step.price == 20 * 60 + 15

    def test_an_input_with_no_forecast_takes_its_fallback_after_now(self):
        document = heating()
        document["inputs"]["charging"] = {"source": "myenergi", "field": "che", "difference": True, "fallback": 0}
        document["plan"]["cost"] = "if(charging > 0, 6.6, 36.3)"
        outlook = Lookahead(document).outlook({**BINDINGS, "charging": 2.0}, NOW, outside_forecast())
        assert outlook.plan.steps[0].step.price == 6.6
        assert outlook.sources[1]["charging"] == FROM_FALLBACK
        assert all(planned.step.price == 36.3 for planned in outlook.plan.steps[1:])

    def test_an_input_with_neither_is_no_plan(self):
        document = heating()
        document["inputs"]["charging"] = {"source": "myenergi", "field": "che", "difference": True}
        document["plan"]["cost"] = "charging"
        with pytest.raises(PlanningError, match="'charging' has no collected forecast and no fallback"):
            Lookahead(document).outlook({**BINDINGS, "charging": 2.0}, NOW, outside_forecast())

    def test_an_input_the_plan_does_not_read_needs_neither(self):
        document = heating()
        document["inputs"]["unused"] = {"source": "myenergi", "field": "che"}
        outlook = Lookahead(document).outlook({**BINDINGS, "unused": 1.0}, NOW, outside_forecast())
        assert "unused" not in outlook.sources[1]


class TestTheGate:
    def test_steps_outside_the_active_period_offer_only_the_end_state(self):
        document = heating(active_period={"from": "23:30", "to": "05:30", "end_state": "unenergised"})
        outlook = Lookahead(document).outlook(BINDINGS, NOW, outside_forecast())
        for planned in outlook.plan.steps:
            local = datetime.datetime.fromtimestamp(planned.step.start, datetime.timezone.utc)
            inside = local.time() >= datetime.time(23, 30) or local.time() < datetime.time(5, 30)
            assert (len(planned.step.options) == 3) is inside
            if not inside:
                assert planned.step.options[0].rung is None and planned.step.options[0].power == 0.0

    def test_the_plan_heats_inside_the_window_to_carry_the_room_past_its_end(self):
        """The room may only be heated until 05:30 and must stay at 6 or above from 00:30 to 06:30;
        after the window it falls toward the outside's 5 degrees with nothing to stop it. The
        plan holds the floor through the night and raises the room before the window closes,
        rather than holding it high all night or letting it fall below the floor after."""
        document = heating(active_period={"from": "23:30", "to": "05:30", "end_state": "unenergised"})
        document["parameters"]["floor"] = 6.0
        document["plan"] = {"lower": "if(time >= 30 and time < 390, floor, 0)", "cost": "1"}
        outlook = Lookahead(document).outlook({**BINDINGS, "floor": 6.0}, NOW, outside_forecast(value=5.0))
        by_time = {planned.step.start: planned.reading for planned in outlook.plan.steps}
        assert outlook.plan.excursion == pytest.approx(0.0, abs=1e-6)
        assert by_time[NOW + 6 * HOUR] < 6.6
        assert by_time[NOW + 9.25 * HOUR] > 7.4

    def test_an_end_state_left_on_is_costed(self):
        document = heating(active_period={"from": "23:30", "to": "05:30", "end_state": "energised"})
        outlook = Lookahead(document).outlook(BINDINGS, NOW, outside_forecast())
        assert outlook.plan.steps[0].option.rung is None
        assert outlook.plan.steps[0].option.power == 2.5

    def test_devices_left_unchanged_cannot_be_planned(self):
        document = heating(active_period={"from": "23:30", "to": "05:30", "end_state": "leave_unchanged"})
        with pytest.raises(PlanningError, match="left unchanged"):
            Lookahead(document).outlook(BINDINGS, NOW, outside_forecast())

    def test_enable_when_is_read_with_each_steps_values(self):
        document = heating(enable_when="outside < 10")
        forecasts = outside_forecast(value=lambda moment: 5.0 if moment < NOW + 6 * HOUR else 15.0)
        outlook = Lookahead(document).outlook(BINDINGS, NOW, forecasts)
        assert len(outlook.plan.steps[4].step.options) == 3
        assert len(outlook.plan.steps[30].step.options) == 1


class TestTheRungs:
    def test_the_cap_removes_rungs_above_it_at_each_step(self):
        document = heating()
        document["output"]["max_level"] = "if(time >= 1410 or time < 330, 2, 1)"
        document["plan"]["cost"] = "1"
        outlook = Lookahead(document).outlook(BINDINGS, NOW, outside_forecast())
        assert len(outlook.plan.steps[0].step.options) == 2
        assert len(outlook.plan.steps[16].step.options) == 3

    def test_a_cap_reading_the_setpoint_reads_it_as_the_setpoint_rule_gives_it_then(self):
        document = heating()
        document["output"]["max_level"] = "if(setpoint > 7, 1, 2)"
        assert len(Lookahead(document).outlook(BINDINGS, NOW, outside_forecast()).plan.steps[3].step.options) == 2

    def test_a_rungs_power_is_the_sum_of_its_devices(self):
        outlook = Lookahead(heating()).outlook(BINDINGS, NOW, outside_forecast())
        assert [option.power for option in outlook.plan.steps[0].step.options] == [0.0, 1.0, 2.5]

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
        document["parameters"]["model_device_near"] = 0.01
        outlook = Lookahead(document).outlook(BINDINGS, NOW, outside_forecast())
        assert [option.power for option in outlook.plan.steps[0].step.options] == pytest.approx([0.0, 1.02, 1.04])

    def test_a_device_with_no_power_is_no_plan(self):
        document = heating()
        del document["devices"]["near"]["power"]
        with pytest.raises(PlanningError, match="'near' declares no power"):
            Lookahead(document).outlook(BINDINGS, NOW, outside_forecast())


class TestWhenThereIsNoPlan:
    def test_parameters_that_hold_no_model(self):
        document = heating()
        del document["parameters"]["model_self"]
        with pytest.raises(PlanningError, match="no usable model"):
            Lookahead(document).outlook(BINDINGS, NOW, outside_forecast())

    def test_forecasts_reaching_less_than_one_step(self):
        forecasts = {"outside": (0, {3: [(NOW - HOUR, 1.0), (NOW - 0.9 * HOUR, 1.0)]})}
        with pytest.raises(PlanningError, match="less than one"):
            Lookahead(heating()).outlook(BINDINGS, NOW, forecasts)

    def test_a_rule_that_cannot_be_evaluated_at_a_step(self):
        document = heating()
        document["plan"]["cost"] = "1 / (outside - 4)"
        with pytest.raises(PlanningError, match="2026-12-01T20:15:00Z"):
            Lookahead(document).outlook(BINDINGS, NOW, outside_forecast(value=4.0))

    def test_a_rule_that_does_not_parse_is_a_configuration_fault(self):
        with pytest.raises(ConfigError, match="plan.lower"):
            Lookahead(heating(plan={"lower": "floor +"}))


class _Forecasting:
    """Stands in for a forecasting source's handler."""

    FORECAST_HEADER = "weather_forecast,source=open-meteo "
    source = "openmeteo"

    @staticmethod
    def forecast_fields_for(section):
        return list(section.get("fields", []))

    @staticmethod
    def forecast_lead_hours_for(section):
        return sorted(section.get("forecast_hours", []))


class TestStoredForecasts:
    @pytest.fixture
    def reads(self, monkeypatch):
        asked = []

        @contextlib.contextmanager
        def handler(source, enabled, settings_file=None, instance=None):
            yield _Forecasting()

        def history(session, settings, handler, field, start, end, limit):
            asked.append((field, start, end, limit))
            return hourly(NOW - HOUR, NOW + 3 * HOUR, 1.0)

        monkeypatch.setattr(lookahead, "source_handler", handler)
        monkeypatch.setattr(lookahead, "history_points", history)
        return asked

    def settings(self, fields=("temperature_2m",)):
        return {"openmeteo": {"fields": list(fields), "forecast_hours": [24, 3]}}

    def test_each_collected_lead_time_is_read_from_before_now_to_as_far_as_it_reaches(self, reads):
        found = stored_forecasts(None, self.settings(), Lookahead(heating()), NOW, frozenset({"openmeteo"}))
        assert sorted(found["outside"][1]) == [3, 24]
        assert found["outside"][0] == 0
        assert [(field, start, end) for field, start, end, _ in reads] == [
            ("temperature_2m_forecast_3h", "2026-12-01T17:00:00Z", "2026-12-02T00:00:00Z"),
            ("temperature_2m_forecast_24h", "2026-12-01T17:00:00Z", "2026-12-02T21:00:00Z"),
        ]

    def test_an_input_whose_field_is_not_forecast_is_left_out(self, reads):
        found = stored_forecasts(None, self.settings(fields=("dew_point_2m",)), Lookahead(heating()), NOW, frozenset())
        assert found == {}
        assert reads == []

    def test_an_input_naming_a_forecast_field_reads_the_base_fields_forecasts(self, reads):
        document = heating()
        document["inputs"]["outside"]["field"] = "temperature_2m_forecast_3h"
        found = stored_forecasts(None, self.settings(), Lookahead(document), NOW, frozenset())
        assert found["outside"][0] == 3
        assert reads[0][0] == "temperature_2m_forecast_3h"

    def test_a_series_too_long_to_be_one_plans_is_refused_rather_than_buffered(self, reads, monkeypatch):
        monkeypatch.setattr(
            lookahead, "history_points", lambda *args: [(NOW + index, 1.0) for index in range(MAX_FORECAST_POINTS + 1)]
        )
        with pytest.raises(PlanningError, match="more than"):
            stored_forecasts(None, self.settings(), Lookahead(heating()), NOW, frozenset())

    def test_the_clock_is_never_read(self, reads):
        document = heating()
        document["plan"]["cost"] = "time"
        stored_forecasts(None, self.settings(), Lookahead(document), NOW, frozenset())
        assert all("minute" not in field for field, *_ in reads)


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
