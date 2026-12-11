"""Tests for one control's closed loop.

Run against a simulated plant rather than a room, so convergence, overshoot and the effect
of a cap are observable in milliseconds. The plant is deliberately crude - a room is not
first-order - which is enough to show the loop working and to make a regression that
introduces oscillation visible.
"""

__author__ = "Gavin Lucas"
__copyright__ = "Copyright (C) 2025 Gavin Lucas"
__license__ = "MIT"

import copy
import math

import pytest

from toinflux.controls import DEFAULT_CYCLE_SECONDS
from toinflux.controller import (
    RESUMABLE_HOLD_SECONDS,
    Controller,
    bias_fingerprint,
    document_digest,
    first_order_plant,
    simulate,
)
from toinflux.exceptions import ConfigError
from toinflux.rules import RuleEvaluationError

CYCLE = 900

STAGES = [
    {"level": 0, "set": {"far": False, "near": False}},
    {"level": 750, "set": {"far": True, "near": False}},
    {"level": 1500, "set": {"far": True, "near": True}},
]


def _document(**overrides):
    """A conservatory control, with the tunings that converge against the plant below."""
    document = {
        "controls": "inside",
        "inputs": {"inside": {"source": "hue", "field": "temperature_conservatory"}},
        "parameters": {"target": 18.0},
        "pid": {"setpoint": "target", "kp": 60.0, "ki": 0.02, "kd": 0.0},
        # min_transition_seconds is omitted rather than set to 0: the store requires it to
        # be positive when present, so a fixture carrying 0 would be a document
        # validate_control refuses - and a test built on one proves less than it looks.
        "output": {"cycle_seconds": CYCLE, "stages": STAGES},
        "devices": {
            "far": {"source": "hue", "device": "Conservatory heater far"},
            "near": {"source": "hue", "device": "Conservatory heater near"},
        },
    }
    for key, value in overrides.items():
        if isinstance(value, dict) and isinstance(document.get(key), dict):
            document[key] = {**document[key], **value}
        else:
            document[key] = value
    return document


def _with_rule(slot, text, **overrides):
    """Return the fixture with one of the two rules the loop steps on replaced.

    Args:
        slot (str): ``pid.setpoint`` or ``controls``, as a message names it
        text (str): the rule
        **overrides: as for :func:`_document`

    Returns:
        dict: the document
    """
    if slot == "controls":
        return _document(controls=text, **overrides)
    return _document(pid={"setpoint": text}, **overrides)


def _plant(start=10.0):
    return first_order_plant(start=start, gain=0.004, loss=0.06, ambient=8.0)


def _run(controller, cycles, target=18.0, plant=None):
    return simulate(
        controller,
        plant or _plant(),
        cycles,
        lambda pv: {"inside": pv, "target": target},
        dt=CYCLE,
    )


class TestTheLoopControls:
    def test_it_converges_on_the_setpoint(self):
        trace = _run(Controller(_document()), 60)
        settled = [pv for pv, _ in trace[-10:]]
        assert settled[-1] == pytest.approx(18.0, abs=0.05)
        assert max(settled) - min(settled) < 0.1, f"still moving: {settled}"

    def test_a_window_delivers_the_average_of_its_dwells(self):
        """Which is the point of time-proportioning: the room sees one level for the window,
        not a burst at 1500 followed by nothing. The first window from cold averages a level
        that is on no rung of the ladder, which is only possible because it is split.
        """
        trace = _run(Controller(_document()), 1)
        level = trace[0][1]
        assert level not in (0.0, 750.0, 1500.0), f"{level} landed on a rung, so nothing was proportioned"
        assert 0.0 < level < 1500.0

    def test_the_setpoint_is_a_rule_evaluated_every_cycle(self):
        """It is not a constant: the motivating case is max(target, dew + 5), where the
        dew point moves under the control while it runs."""
        controller = Controller(
            _document(pid={"setpoint": "max(target, dew + 5)"}, inputs={"dew": {"source": "openmeteo", "field": "dew"}})
        )
        plant = _plant()
        hot = simulate(controller, plant, 20, lambda pv: {"inside": pv, "target": 18.0, "dew": 30.0}, dt=CYCLE)
        assert hot[-1][0] > 18.5, "a dew point of 30 should have lifted the setpoint well above target"


class TestAntiWindup:
    def test_an_unreachable_setpoint_does_not_accumulate_an_unpayable_demand(self):
        """simple-pid clamps the integral to output_limits, and those are the ladder's own
        range - which is what makes it anti-windup rather than decoration.

        The setpoint has to be genuinely out of reach. Written first against 60 degrees,
        which this plant reaches at full power (its equilibrium is about 108), so the error
        went negative, the integral unwound on its own and the test passed with the limits
        removed. 300 degrees cannot be reached at any level.

        Measured with the limits removed, the failure is not subtle: the integral reaches
        165,166, the recovery sits at full for every one of sixty cycles, and the room runs
        to 107 degrees. That is hours of heaters full on because of arithmetic from a period
        when they were already doing everything they could.
        """
        controller = Controller(_document())
        plant = _plant()
        _run(controller, 40, target=300.0, plant=plant)
        recovery = _run(controller, 60, target=12.0, plant=plant)
        assert recovery[0][1] == 0.0, "should let go immediately, not work off a backlog"
        at_full = [level for _, level in recovery if level == 1500.0]
        assert not at_full, f"spent {len(at_full)} cycles at full working off the integral"
        # The room is legitimately hot at the start of recovery - it was being heated at full
        # for forty cycles - so the signal is what the loop *asks for* from here, and where
        # it ends up. Asserting on peak temperature instead fails either way.
        assert recovery[-1][0] == pytest.approx(12.0, abs=1.0), "never came back down"

    def test_the_limits_are_the_ladder_not_a_guess(self):
        controller = Controller(_document())
        assert controller.pid.output_limits == (0.0, 1500.0)


class TestABadCycleDoesNotPoisonTheLoop:
    """One non-finite reading permanently ruins a PID, which is why this is checked before
    the value reaches it rather than after.

    Measured on simple-pid directly: feed one nan, and the integral is nan from then on -
    three clean readings afterwards all return nan. A control that fails safe for ever
    because of one bad rule evaluation is worse than one that skips a cycle.
    """

    @pytest.mark.parametrize("slot", ["pid.setpoint", "controls"])
    def test_a_non_finite_rule_value_is_refused(self, slot):
        """The rule language produces these from finite inputs: 1e400 is inf, and
        1e400 - 1e400 is nan, so nothing upstream has to be wrong."""
        controller = Controller(_with_rule(slot, "1e400 - 1e400"))
        with pytest.raises(RuleEvaluationError, match=slot):
            controller.step({"inside": 17.0, "target": 18.0}, dt=CYCLE)

    @pytest.mark.parametrize(
        "slot,good",
        [pytest.param("pid.setpoint", "target", id="setpoint"), pytest.param("controls", "inside", id="controls")],
    )
    def test_the_loop_still_works_on_the_next_good_cycle(self, slot, good):
        """The property the ordering exists for, rather than the check itself. A controller
        that raised but had already handed the value to the PID would be dead for ever."""
        controller = Controller(
            _with_rule(
                slot,
                f"if(poison > 0, 1e400 - 1e400, {good})",
                inputs={"poison": {"source": "hue", "field": "poison"}},
            )
        )
        with pytest.raises(RuleEvaluationError):
            controller.step({"inside": 17.0, "target": 18.0, "poison": 1.0}, dt=CYCLE)
        plan = controller.step({"inside": 17.0, "target": 18.0, "poison": 0.0}, dt=CYCLE)
        level = sum(d.stage.level * d.seconds for d in plan) / sum(d.seconds for d in plan)
        assert math.isfinite(level), "the loop never recovered"
        assert level > 0, "a degree below target should still ask for heat"

    @pytest.mark.parametrize("bad", [float("nan"), float("inf"), 0, -900, "900", True])
    def test_an_unusable_interval_is_refused_before_the_pid_sees_it(self, bad):
        """dt reaches the PID too, so the check that everything is validated first has to
        include it or the comment saying so is not true.

        A nan poisons the PID exactly as a nan reading does - measured, and the next healthy
        cycle still returns nan - while zero or a negative raises simple-pid's own
        ValueError, a bare built-in crossing this module's boundary.
        """
        controller = Controller(_document())
        with pytest.raises(RuleEvaluationError, match="interval since the last cycle"):
            controller.step({"inside": 17.0, "target": 18.0}, dt=bad)

    def test_the_loop_survives_an_unusable_interval(self):
        """The property, again: refusing is only useful if the next good cycle works."""
        controller = Controller(_document())
        controller.step({"inside": 17.0, "target": 18.0}, dt=CYCLE)
        with pytest.raises(RuleEvaluationError):
            controller.step({"inside": 17.0, "target": 18.0}, dt=float("nan"))
        plan = controller.step({"inside": 17.0, "target": 18.0}, dt=CYCLE)
        level = sum(d.stage.level * d.seconds for d in plan) / sum(d.seconds for d in plan)
        assert math.isfinite(level) and level > 0, "the loop never recovered"

    def test_a_cap_that_cannot_be_evaluated_is_this_cycle_not_this_control(self):
        """RuleEvaluationError rather than ConfigError, so the fail-safe covers the cycle
        and the control is still there next time."""
        controller = Controller(_document(output={"max_level": "1e400 - 1e400"}))
        with pytest.raises(RuleEvaluationError, match="not a level to cap at"):
            controller.step({"inside": 17.0, "target": 18.0}, dt=CYCLE)

    def test_the_setpoint_is_not_left_changed_by_a_refused_cycle(self):
        """Nothing is mutated before everything is checked, so a cycle that cannot run
        leaves the controller exactly as it was."""
        controller = Controller(
            _document(
                controls="if(poison > 0, 1e400 - 1e400, inside)",
                inputs={"poison": {"source": "hue", "field": "poison"}},
            )
        )
        controller.step({"inside": 17.0, "target": 18.0, "poison": 0.0}, dt=CYCLE)
        before = controller.pid.setpoint
        with pytest.raises(RuleEvaluationError):
            controller.step({"inside": 17.0, "target": 99.0, "poison": 1.0}, dt=CYCLE)
        assert controller.pid.setpoint == before, "a refused cycle moved the setpoint"


class TestTheCap:
    def test_a_cap_holds_the_control_to_the_rungs_below_it(self):
        """The motivating case: grid carbon is high, so one heater rather than two.

        Started from freezing so the demand genuinely wants more than the cap. Written first
        from a ten-degree start, where the loop never asked for more than 624 anyway - the
        assertion passed without the cap doing anything, which the contrast below now
        catches.
        """
        controller = Controller(
            _document(
                output={"max_level": "if(grid_co2 > 300, 750, 1500)"},
                inputs={"grid_co2": {"source": "openmeteo", "field": "grid_co2"}},
            )
        )
        trace = simulate(
            controller,
            _plant(start=0.0),
            30,
            lambda pv: {"inside": pv, "target": 18.0, "grid_co2": 400.0},
            dt=CYCLE,
        )
        capped = max(level for _, level in trace)
        assert capped <= 750.0, f"a window averaged {capped}, above the cap"

        uncapped = simulate(
            Controller(_document()),
            _plant(start=0.0),
            30,
            lambda pv: {"inside": pv, "target": 18.0},
            dt=CYCLE,
        )
        assert max(level for _, level in uncapped) > 750.0, "the run never wanted more than the cap anyway"

    def test_the_limits_follow_the_cap(self):
        """Left at the full ladder's range, the integral would keep accumulating towards a
        level the cap has just forbidden, and every capped cycle would be paid back as
        overshoot the moment it lifted."""
        controller = Controller(
            _document(output={"max_level": "cap"}, inputs={"cap": {"source": "openmeteo", "field": "cap"}})
        )
        controller.step({"inside": 10.0, "target": 18.0, "cap": 750.0}, dt=CYCLE)
        assert controller.pid.output_limits == (0.0, 750.0)
        controller.step({"inside": 10.0, "target": 18.0, "cap": 1500.0}, dt=CYCLE)
        assert controller.pid.output_limits == (0.0, 1500.0)

    def test_lifting_a_cap_does_not_produce_a_backlog(self):
        """The behaviour the moving limits exist for, rather than the mechanism."""
        controller = Controller(
            _document(output={"max_level": "cap"}, inputs={"cap": {"source": "openmeteo", "field": "cap"}})
        )
        plant = _plant()
        capped = simulate(controller, plant, 30, lambda pv: {"inside": pv, "target": 18.0, "cap": 750.0}, dt=CYCLE)
        assert max(level for _, level in capped) <= 750.0
        lifted = simulate(controller, plant, 30, lambda pv: {"inside": pv, "target": 18.0, "cap": 1500.0}, dt=CYCLE)
        assert lifted[-1][0] == pytest.approx(18.0, abs=0.5), "should settle, not overshoot off a backlog"
        assert max(pv for pv, _ in lifted) < 19.5, "overshot, which is what a cap backlog looks like"


class TestHoldingAndResuming:
    def test_holding_stops_the_integral_moving(self):
        """A control outside its active period is not controlling anything, so an error
        measured against a setpoint nobody is chasing is not information."""
        controller = Controller(_document())
        _run(controller, 5)
        controller.hold()
        before = controller.pid.components
        for _ in range(20):
            controller.pid(5.0, dt=CYCLE)
        assert controller.pid.components == before

    def test_resuming_starts_from_where_it_is_told_rather_than_zero(self):
        """Which is what stops a heater slamming on at the start of every active period."""
        controller = Controller(_document())
        controller.hold()
        controller.resume(last_output=600.0)
        plan = controller.step({"inside": 18.0, "target": 18.0}, dt=CYCLE)
        level = sum(d.stage.level * d.seconds for d in plan) / sum(d.seconds for d in plan)
        assert level == pytest.approx(600.0, abs=1.0)


class TestMinimumTransition:
    def test_a_device_override_beats_the_control_default(self):
        """The constraint belongs to the hardware: one heater on a contactor may need
        minutes where a smart plug beside it does not care."""
        controller = Controller(
            _document(
                output={"min_transition_seconds": 300},
                devices={
                    "far": {"source": "hue", "device": "far", "min_transition_seconds": 900},
                    "near": {"source": "hue", "device": "near"},
                },
            )
        )
        assert controller.min_transition_for("far") == 900.0
        assert controller.min_transition_for("near") == 300.0

    def test_an_unknown_device_takes_the_default(self):
        """Rather than raising: the store has already refused a stage naming a device the
        control does not own, so reaching here with one is a programming error, and failing
        the cycle over it would be worse than being cautious."""
        assert Controller(_document(output={"min_transition_seconds": 42})).min_transition_for("nope") == 42.0

    def test_the_fixture_is_a_document_the_store_would_accept(self):
        """Otherwise these tests describe a control that could never exist."""
        from toinflux.controls import validate_control

        document = {"enabled": True, **_document(), "acting": {"safe_state": "unenergised"}}
        assert validate_control("conservatory", document) == []


class TestBuildingOne:
    def test_a_missing_setpoint_rule_is_a_config_error(self):
        document = _document()
        del document["pid"]["setpoint"]
        with pytest.raises(ConfigError, match="pid.setpoint"):
            Controller(document)

    def test_a_missing_controlled_reading_rule_is_a_config_error(self):
        document = _document()
        del document["controls"]
        with pytest.raises(ConfigError, match="controls"):
            Controller(document)

    def test_max_level_is_optional(self):
        assert Controller(_document())._max_level_rule is None

    def test_a_cap_reading_the_setpoint_is_refused_at_build_time(self):
        """A cap that moved with the setpoint would be no cap, and a plan would move its own limit."""
        with pytest.raises(ConfigError, match="setpoint"):
            Controller(_document(output={"max_level": "if(inside > setpoint + 2, 0, 1500)"}))

    def test_a_rule_naming_an_undeclared_input_is_refused_at_build_time(self):
        """Not at three in the morning. The parser resolves names against what the control
        declared, so this is a --check-config failure rather than a runtime surprise."""
        with pytest.raises(ConfigError):
            Controller(_document(pid={"setpoint": "nosuchthing + 1"}))

    def test_every_call_is_honoured(self):
        """simple-pid's default sample_time returns the previous output for a call arriving
        too soon. For a loop running every fifteen minutes that would mean discarding a
        reading rather than acting on it, so there is no sample time."""
        assert Controller(_document()).pid.sample_time is None


class TestThePlant:
    def test_it_rises_with_applied_level_and_falls_towards_ambient(self):
        plant = first_order_plant(start=10.0, gain=0.004, loss=0.06, ambient=8.0)
        assert plant(None) == 10.0
        assert plant(1500) > 10.0
        cooling = first_order_plant(start=20.0, gain=0.004, loss=0.06, ambient=8.0)
        assert cooling(0) < 20.0

    def test_it_refuses_to_be_driven_with_a_non_finite_level(self):
        """A nan reaching the plant would make every later assertion about the trace
        meaningless, and nan comparisons are all False so nothing downstream would notice."""
        plant = first_order_plant(start=10.0, gain=0.004, loss=0.06, ambient=8.0)
        with pytest.raises(ValueError):
            plant(float("nan"))


class TestAnOmittedCycleWindow:
    """`cycle_seconds` is optional and three readers need it - the loop, the process and the
    supervisor's stall threshold. Two defaulted to 900 and this one left it None, so a
    document that passed `--check-config` raised ConfigError on its first cycle - and a
    ConfigError is how a control says no retry will help, so it died permanently on a
    document it had just been told was fine."""

    def test_a_document_without_one_still_runs_a_cycle(self):
        document = _document()
        del document["output"]["cycle_seconds"]
        plan = Controller(document).step({"inside": 17.0, "target": 18.0}, dt=CYCLE)
        assert plan, "the first cycle produced no plan"

    def test_it_takes_the_same_default_as_everything_else(self):
        document = _document()
        del document["output"]["cycle_seconds"]
        assert Controller(document).cycle_seconds == DEFAULT_CYCLE_SECONDS

    def test_the_three_readers_agree(self):
        """Read from the one definition rather than compared to a literal, so this cannot
        pass while two of them drift apart."""
        from toinflux.control_process import DEFAULT_CYCLE_SECONDS as from_process
        from toinflux.supervision import stall_seconds

        document = _document()
        del document["output"]["cycle_seconds"]
        assert Controller(document).cycle_seconds == from_process
        assert stall_seconds(document) == from_process * 3


class TestHoldTakesNoLastOutput:
    """`hold` used to accept `last_output` and pass it to `set_auto_mode(False, ...)`,
    copying `resume`'s wording. simple-pid reads that argument only in the branch that
    *enables* the controller, so disabling with one discarded it silently - a caller
    trusting the docstring would have got an unannounced actuation level."""

    def test_it_is_not_in_the_signature(self):
        import inspect

        from toinflux.controller import Controller

        assert "last_output" not in inspect.signature(Controller.hold).parameters

    def test_the_library_still_only_reads_it_when_enabling(self):
        """Pinned against the installed version rather than assumed, because the whole point
        is that the docstring and the library had drifted apart."""
        import inspect

        from simple_pid import PID

        source = inspect.getsource(PID.set_auto_mode)
        enabling = source.index("if enabled and not self._auto_mode")
        assert source.index("last_output if") > enabling, "simple-pid now reads last_output when disabling too"

    def test_resume_still_takes_one(self):
        """It is a real option there, which is where the library reads it."""
        import inspect

        from toinflux.controller import Controller

        assert "last_output" in inspect.signature(Controller.resume).parameters


class TestABriefHoldDoesNotCostTheLoopWhatItLearned:
    """A cycle that cannot read its input calls `hold` through the fail-safe, and the next
    healthy cycle used to call `resume` - which resets simple-pid and zeroes the integral.

    Measured on a real install: a control holding a lamp at full output dropped to 64% on a
    single flaky read, with the error unchanged and large. The loop then spent minutes
    earning back what it already knew, and the drop looked from outside like a hidden
    anti-windup mechanism rather than lost state.
    """

    @staticmethod
    def _mixed(max_level=None):
        """Return a controller owning one switched device and one driven by a percentage.

        Args:
            max_level (str or None): a cap rule, where the test wants one

        Returns:
            Controller: built from a two-rung ladder moving both devices
        """
        output = {
            "cycle_seconds": 60,
            "min_transition_seconds": 10,
            "stages": [
                {"level": 0, "set": {"lamp": 0, "heater": False}},
                {"level": 1000, "set": {"lamp": 100, "heater": True}},
            ],
        }
        if max_level:
            output["max_level"] = max_level
        return Controller(
            {
                "controls": "lux",
                "parameters": {"target": 1000},
                "inputs": {"lux": {"source": "hue", "field": "L"}},
                "pid": {"setpoint": "target", "kp": 1.0, "ki": 0.0, "kd": 0.0},
                "output": output,
                "devices": {
                    "lamp": {"source": "hue", "device": "Lamp", "parameter": "brightness_pct"},
                    "heater": {"source": "hue", "device": "Heater"},
                },
            }
        )

    @staticmethod
    def _settled(clock):
        """Return a controller with an integral already built.

        Args:
            clock (list): a one-element list holding the current time

        Returns:
            Controller: settled against a steady error
        """
        controller = Controller(
            {
                "controls": "lux",
                "parameters": {"target": 1000},
                "inputs": {"lux": {"source": "hue", "field": "L"}},
                "pid": {"setpoint": "target", "kp": 0.05, "ki": 0.0007, "kd": 0},
                "output": {
                    "cycle_seconds": 60,
                    "min_transition_seconds": 15,
                    "stages": [{"level": 0, "set": {"lamp": 0}}, {"level": 100, "set": {"lamp": 100}}],
                },
                "devices": {"lamp": {"source": "hue", "device": "L", "parameter": "brightness_pct"}},
            },
            time_fn=lambda: clock[0],
        )
        for _ in range(4):
            clock[0] += 60
            controller.step({"lux": 300.0, "target": 1000}, dt=60)
        return controller

    def test_a_one_cycle_fail_safe_keeps_the_integral(self):
        clock = [0.0]
        controller = self._settled(clock)
        before = controller.pid._integral  # pyright: ignore[reportAttributeAccessIssue] - simple_pid's stub omits the private state read here
        assert before > 0, "nothing was learned, so this proves nothing"
        controller.hold()
        clock[0] += 60
        controller.resume()
        assert controller.pid._integral == pytest.approx(before)  # pyright: ignore[reportAttributeAccessIssue] - simple_pid's stub omits the private state read here

    def test_and_the_output_does_not_drop(self):
        clock = [0.0]
        controller = self._settled(clock)
        before = controller.step({"lux": 300.0, "target": 1000}, dt=60)[0].stage.states["lamp"]
        controller.hold()
        clock[0] += 60
        controller.resume()
        after = controller.step({"lux": 300.0, "target": 1000}, dt=60)[0].stage.states["lamp"]
        assert after == pytest.approx(before), f"output fell from {before} to {after} on an unchanged input"

    def test_a_brief_hold_also_keeps_what_the_derivative_measures_from(self):
        """The integral survived a brief hold but the derivative's own memory did not.

        `capture` saves the last input and `resume_from` puts it back, both documented as making
        the derivative term continuous across a restart - but simple-pid's manual-to-automatic
        switch calls `reset`, which clears `_last_input`, so the restored value was wiped a
        moment later and the D term always began again from nothing.  It changes no shipped
        control, every one of which runs kd at zero, and it makes the promise true for the first
        one that does not.
        """
        clock = [0.0]
        controller = self._settled(clock)
        before = controller.pid._last_input  # pyright: ignore[reportAttributeAccessIssue] - simple_pid's stub omits the private state read here
        assert before is not None, "nothing was measured, so this proves nothing"
        controller.hold()
        clock[0] += 60
        controller.resume()
        assert controller.pid._last_input == pytest.approx(before), "the derivative restarted from nothing"  # pyright: ignore[reportAttributeAccessIssue] - simple_pid's stub omits the private state read here

    def test_a_restart_also_keeps_what_the_derivative_measures_from(self):
        """The path the finding was actually about, which the first test for it did not take.

        `resume_from` is how a restart puts back what was saved, and it leaves the loop held, so
        the wipe happens at the `resume` that follows rather than at the restore.  Covering only
        hold-then-resume tested the same line by a different route and left this one to be
        inferred.  Both captured values are checked, because `reset` clears the last error as
        well and `capture` saves it.
        """
        clock = [0.0]
        controller = self._settled(clock)
        state = controller.capture()
        assert state.get("last_input") is not None, "nothing was captured, so this proves nothing"
        fresh = self._settled([0.0])
        fresh.resume_from(state, age=0.0)
        fresh.resume()
        assert fresh.pid._last_input == pytest.approx(state["last_input"]), "a restart lost the derivative"  # pyright: ignore[reportAttributeAccessIssue] - simple_pid's stub omits the private state read here
        if state.get("last_error") is not None:
            assert fresh.pid._last_error == pytest.approx(state["last_error"]), "the last error was dropped"  # pyright: ignore[reportAttributeAccessIssue] - simple_pid's stub omits the private state read here

    def test_an_integral_of_exactly_zero_is_still_a_loop_being_continued(self):
        """Nought is a value the loop holds, not an absence of one.

        Whether the derivative's memory is carried is decided by whether the integral is being
        carried, and that question is asked as `is not None` rather than for truth.  A loop
        sitting at zero because it has arrived is being continued exactly as one sitting at
        five is, so reading the gate as truthiness would throw away the last input in the one
        case where the loop is doing best.  Nothing distinguishes the two outcomes in any other
        test, so the boundary is pinned here.
        """
        clock = [0.0]
        controller = self._settled(clock)
        before = controller.pid._last_input  # pyright: ignore[reportAttributeAccessIssue] - simple_pid's stub omits the private state read here
        controller.hold()
        assert controller._held is not None
        controller._held["integral"] = 0.0
        clock[0] += 60
        controller.resume()
        assert controller.pid._integral == 0.0, "the held value itself did not survive"  # pyright: ignore[reportAttributeAccessIssue] - simple_pid's stub omits the private state read here
        assert controller.pid._last_input == pytest.approx(before), "a held zero was read as nothing held"  # pyright: ignore[reportAttributeAccessIssue] - simple_pid's stub omits the private state read here

    @pytest.mark.parametrize("integral", [float("nan"), float("inf"), None, "x"], ids=["nan", "inf", "none", "string"])
    def test_a_loop_with_nothing_worth_keeping_captures_nothing(self, integral):
        """`capture` promises plain numbers a file can hold, so a loop whose integral is not one
        hands back nothing rather than writing it out - a nan reaching the file would come back
        as a resumable state and return nan for every cycle after."""
        clock = [0.0]
        controller = self._settled(clock)
        controller.pid._integral = integral  # pyright: ignore[reportAttributeAccessIssue] - simple_pid's stub omits the private state read here
        assert controller.capture() == {}, "an unusable integral was written down as loop state"

    def test_an_explicit_demand_does_not_buy_a_stale_reading(self):
        """The gate asks the hold, not the argument, and the two part company here.

        Carrying was decided by whether `last_output` was set, which is the same question as
        whether the integral survived right up until a caller passes a demand of their own.
        `resume(last_output=3.0)` after a six-hour hold says where to start the I-term and says
        nothing about the last input, which is as stale as it would have been anyway.  Only the
        public API can reach this; no cycle passes a demand.
        """
        clock = [0.0]
        controller = self._settled(clock)
        controller.hold()
        clock[0] += RESUMABLE_HOLD_SECONDS + 60
        controller.resume(last_output=3.0)
        assert controller.pid._last_input is None, "an explicit demand carried a reading from before the gap"  # pyright: ignore[reportAttributeAccessIssue] - simple_pid's stub omits the private state read here

    def test_a_long_hold_drops_it_with_the_integral(self):
        """The other half: a stale reading must not be differentiated against.

        A hold long enough to drop the integral has made the last input just as stale, and
        carrying it would answer the first cycle back with a step the plant never made.
        """
        clock = [0.0]
        controller = self._settled(clock)
        controller.hold()
        clock[0] += RESUMABLE_HOLD_SECONDS + 60
        controller.resume()
        assert controller.pid._last_input is None, "a reading from before the gap was carried over"  # pyright: ignore[reportAttributeAccessIssue] - simple_pid's stub omits the private state read here

    def test_a_long_hold_still_starts_afresh(self):
        """An active period lasts eighteen hours, and what the room was doing last night says
        nothing about this evening."""
        clock = [0.0]
        controller = self._settled(clock)
        controller.hold()
        clock[0] += RESUMABLE_HOLD_SECONDS + 1
        controller.resume()
        assert controller.pid._integral == 0  # pyright: ignore[reportAttributeAccessIssue] - simple_pid's stub omits the private state read here

    def test_a_long_outage_holding_every_cycle_still_starts_afresh(self):
        """The test above holds once, which is not what an outage looks like.

        The fail-safe holds on *every* failing cycle, and each call used to restamp the
        clock - so the age measured the gap since the last failure, about one cycle, however
        long the outage ran. Six hours of failing cycles then handed back a six-hour-old
        integral, which is the one thing RESUMABLE_HOLD_SECONDS exists to refuse.
        """
        clock = [0.0]
        controller = self._settled(clock)
        assert controller.pid._integral > 0, "nothing was learned, so this proves nothing"  # pyright: ignore[reportAttributeAccessIssue] - simple_pid's stub omits the private state read here
        for _ in range(int(6 * 3600 / 30)):
            controller.hold()
            clock[0] += 30
        controller.resume()
        assert controller.pid._integral == 0  # pyright: ignore[reportAttributeAccessIssue] - simple_pid's stub omits the private state read here

    def test_a_short_outage_holding_every_cycle_still_carries_on(self):
        """The other side of it: repeated holds must not make a brief outage look long
        either, or the fix would be a different bug."""
        clock = [0.0]
        controller = self._settled(clock)
        before = controller.pid._integral  # pyright: ignore[reportAttributeAccessIssue] - simple_pid's stub omits the private state read here
        for _ in range(10):
            controller.hold()
            clock[0] += 30
        controller.resume()
        assert controller.pid._integral == pytest.approx(before)  # pyright: ignore[reportAttributeAccessIssue] - simple_pid's stub omits the private state read here

    def test_a_restored_loop_starts_held_so_the_release_decides(self):
        """A restart that lands while the control is not acting is held by nothing, and
        simple-pid only resets on a real manual-to-automatic change - so `resume` at the next
        opening did nothing and the restored integral was used hours later unchecked.

        Reached through `acting.when` rather than the clock, which is the second way in after
        the active period, and the reason the hold is no longer conditional on either.
        """
        clock = [0.0]
        controller = self._settled(clock)
        controller.resume_from({"integral": 90.0}, age=0.0)
        assert controller.pid.auto_mode is False, "a restored loop was left running"
        clock[0] += 6 * 3600
        controller.resume()
        assert controller.pid._integral == 0  # pyright: ignore[reportAttributeAccessIssue] - simple_pid's stub omits the private state read here

    def test_a_restored_loop_is_dated_from_when_it_was_written(self):
        """`loop_state` hands back state up to RESUMABLE_CYCLES cycles old, which outlasts
        RESUMABLE_HOLD_SECONDS once the cycle passes six minutes. Without backdating, a
        restart bought a fresh lease on an integral a running process would have dropped."""
        clock = [0.0]
        controller = self._settled(clock)
        controller.resume_from({"integral": 90.0}, age=RESUMABLE_HOLD_SECONDS + 1)
        controller.resume()
        assert controller.pid._integral == 0, "a restart bought more leniency than staying up would"  # pyright: ignore[reportAttributeAccessIssue] - simple_pid's stub omits the private state read here

    def test_an_unusable_age_spends_the_whole_lease(self):
        """A clock that went backwards must not buy extra time."""
        controller = self._settled([0.0])
        controller.resume_from({"integral": 90.0}, age=float("nan"))
        controller.resume()
        assert controller.pid._integral == 0  # pyright: ignore[reportAttributeAccessIssue] - simple_pid's stub omits the private state read here

    def test_stepping_while_held_says_so(self):
        """simple-pid answers with its last output while manual, which is None where it has
        never produced one - and that reached `plan_window` as a demand it could not place,
        so the complaint arrived from staging and named the rungs."""
        controller = self._settled([0.0])
        controller.hold()
        controller.pid._last_output = None  # pyright: ignore[reportAttributeAccessIssue] - simple_pid's stub omits the private state read here
        with pytest.raises(ConfigError, match="held"):
            controller.step({"lux": 300.0, "target": 1000}, dt=60)

    def test_a_frozen_switched_device_does_not_move_a_driven_one(self):
        """Freezing says which rungs may be *switched to*. It says nothing about the number a
        driven device should hold, because that device is not the one being protected.

        Interpolating on the censored ladder let one device's transition minimum drag another
        to an end of its range: a heater frozen off pinned the lamp to 0 and frozen on pinned
        it to 100, when at half demand it belongs at half brightness either way.
        """
        controller = self._mixed()
        for state in (False, True):
            plan = controller.step(
                {"lux": 500.0, "target": 1000},
                dt=60,
                frozen=frozenset({"heater"}),
                states={"heater": state, "lamp": 50},
            )
            lamps = {dwell.stage.states["lamp"] for dwell in plan}
            assert lamps == {50.0}, f"heater frozen {state}: lamp at {lamps}"
            # The heater is still protected: only the rung it is already on was commanded.
            assert {dwell.stage.states["heater"] for dwell in plan} == {state}

    def test_a_cap_does_still_bound_a_driven_device(self):
        """The other side, and the reason this is not simply "ignore the narrowed ladder": a
        cap is a standing instruction about how hard the control may drive, so it bounds the
        driven value where a freeze does not."""
        controller = self._mixed(max_level="0")
        plan = controller.step({"lux": 500.0, "target": 1000}, dt=60)
        assert {dwell.stage.states["lamp"] for dwell in plan} == {0.0}

    def test_an_explicit_last_output_still_wins(self):
        clock = [0.0]
        controller = self._settled(clock)
        controller.hold()
        clock[0] += 60
        controller.resume(last_output=12.0)
        assert controller.pid._integral == pytest.approx(12.0)  # pyright: ignore[reportAttributeAccessIssue] - simple_pid's stub omits the private state read here

    def test_resuming_without_a_hold_changes_nothing(self):
        """The cycle calls `resume` unconditionally, so it must be a no-op while already
        running - which is what makes the ordinary path free."""
        clock = [0.0]
        controller = self._settled(clock)
        before = controller.pid._integral  # pyright: ignore[reportAttributeAccessIssue] - simple_pid's stub omits the private state read here
        controller.resume()
        assert controller.pid._integral == pytest.approx(before)  # pyright: ignore[reportAttributeAccessIssue] - simple_pid's stub omits the private state read here


class TestTheTermsOfTheLastStep:
    """What the record of a cycle is built from. Kept on the controller because the terms only
    exist inside the PID, and read by the loop after the plan so the record describes a step
    that actually produced one."""

    def test_they_are_the_pid_s_own_terms_and_gains(self):
        controller = Controller(_document())
        controller.step({"inside": 16.0, "target": 18.0}, dt=CYCLE)
        terms = controller.last_step
        assert terms is not None
        assert (terms.input, terms.setpoint) == (16.0, 18.0)
        assert (terms.p, terms.i, terms.d) == controller.pid.components
        assert terms.p is not None and terms.i is not None and terms.d is not None
        assert (terms.kp, terms.ki, terms.kd) == (60.0, 0.02, 0.0)
        assert terms.demand == pytest.approx(terms.p + terms.i + terms.d)

    def test_the_integral_is_on_the_level_scale(self):
        """What a later starting output would be read from: `i` has to be the integral term's
        contribution to the demand, not the raw accumulated error, or it could not be set as
        a level."""
        controller = Controller(_document())
        for _ in range(3):
            controller.step({"inside": 16.0, "target": 18.0}, dt=CYCLE)
        assert controller.last_step is not None
        assert controller.last_step.i == pytest.approx(0.02 * 2.0 * CYCLE * 3)

    def test_the_curve_is_the_capped_ladder(self):
        controller = Controller(_document(output={"max_level": "750"}))
        controller.step({"inside": 10.0, "target": 18.0}, dt=CYCLE)
        assert controller.last_step is not None
        assert [rung.level for rung in controller.last_step.curve] == [0.0, 750.0]

    def test_a_step_that_raised_leaves_the_previous_terms(self):
        controller = Controller(_document())
        controller.step({"inside": 16.0, "target": 18.0}, dt=CYCLE)
        before = controller.last_step
        with pytest.raises(RuleEvaluationError):
            controller.step({"inside": math.nan, "target": 18.0}, dt=CYCLE)
        assert controller.last_step is before


class TestStartingOutput:
    """`pid.starting_output` is the integral a stretch of control begins from where nothing
    was carried into it, so a heater whose window opens on a cold room does not spend an hour
    earning back the output it needs every night.

    ki is zero throughout, so the integral after a step is exactly what it started from.
    """

    @staticmethod
    def _controller(clock, starting_output=None, max_level=None, **pid):
        tunings = {"setpoint": "target", "kp": 0.0, "ki": 0.0, "kd": 0.0, **pid}
        if starting_output is not None:
            tunings["starting_output"] = starting_output
        output = {"cycle_seconds": CYCLE, "stages": STAGES}
        if max_level is not None:
            output["max_level"] = max_level
        document = _document(
            inputs={"outside": {"source": "openmeteo", "field": "temperature_2m"}},
            pid=tunings,
            output=output,
        )
        return Controller(document, time_fn=lambda: clock[0])

    @staticmethod
    def _step(controller, clock, outside=5.0):
        clock[0] += CYCLE
        return controller.step({"inside": 15.0, "outside": outside, "target": 18.0}, dt=CYCLE)

    def test_a_fresh_controller_starts_from_it(self):
        clock = [0.0]
        controller = self._controller(clock, starting_output=600)
        self._step(controller, clock)
        assert controller.pid._integral == pytest.approx(600)  # pyright: ignore[reportAttributeAccessIssue] - simple_pid's stub omits the private state read here
        assert (controller.started_from, controller.starting_integral) == ("starting_output", 600)
        assert controller.started_now

    def test_a_number_and_a_rule_reading_the_setpoint_both_work(self):
        clock = [0.0]
        controller = self._controller(clock, starting_output="50 * (setpoint - outside)")
        self._step(controller, clock, outside=6.0)
        # setpoint 18, outside 6: 50 x 12
        assert controller.pid._integral == pytest.approx(600)  # pyright: ignore[reportAttributeAccessIssue] - simple_pid's stub omits the private state read here

    def test_it_is_clamped_to_the_ladder_and_to_the_cap(self):
        clock = [0.0]
        controller = self._controller(clock, starting_output=99999)
        self._step(controller, clock)
        assert controller.pid._integral == pytest.approx(1500)  # pyright: ignore[reportAttributeAccessIssue] - simple_pid's stub omits the private state read here
        # simple-pid clamps the integral on its own, so the report is what this pins down.
        assert controller.starting_integral == pytest.approx(1500)
        capped = self._controller(clock, starting_output=99999, max_level="900")
        self._step(capped, clock)
        # 900 caps the ladder at its 750 rung
        assert capped.pid._integral == pytest.approx(750)  # pyright: ignore[reportAttributeAccessIssue] - simple_pid's stub omits the private state read here
        # The report, because simple-pid would clamp the integral to the cap on its own.
        assert capped.starting_integral == pytest.approx(750)

    def test_it_is_used_once_not_every_cycle(self):
        clock = [0.0]
        controller = self._controller(clock, starting_output=600, ki=0.01)
        self._step(controller, clock)
        after_first = controller.pid._integral  # pyright: ignore[reportAttributeAccessIssue] - simple_pid's stub omits the private state read here
        self._step(controller, clock)
        assert controller.pid._integral > after_first, "the integral was put back to the start"  # pyright: ignore[reportAttributeAccessIssue] - simple_pid's stub omits the private state read here
        assert not controller.started_now

    def test_without_it_the_loop_starts_from_zero_as_it_always_did(self):
        clock = [0.0]
        controller = self._controller(clock)
        self._step(controller, clock)
        assert controller.pid._integral == 0  # pyright: ignore[reportAttributeAccessIssue] - simple_pid's stub omits the private state read here
        assert controller.started_from == "zero"

    def test_a_stored_integral_that_passes_its_tests_wins(self):
        clock = [0.0]
        controller = self._controller(clock, starting_output=600)
        controller.resume_from({"integral": 300.0}, age=0.0)
        controller.resume()
        self._step(controller, clock)
        assert controller.pid._integral == pytest.approx(300)  # pyright: ignore[reportAttributeAccessIssue] - simple_pid's stub omits the private state read here
        assert (controller.started_from, controller.starting_integral) == ("resumed", 300)

    def test_a_stored_integral_too_old_to_resume_gives_way_to_it(self):
        clock = [0.0]
        controller = self._controller(clock, starting_output=600)
        controller.resume_from({"integral": 300.0}, age=RESUMABLE_HOLD_SECONDS + 1)
        controller.resume()
        self._step(controller, clock)
        assert controller.pid._integral == pytest.approx(600)  # pyright: ignore[reportAttributeAccessIssue] - simple_pid's stub omits the private state read here
        assert controller.started_from == "starting_output"

    def test_a_long_hold_starts_from_it_again(self):
        clock = [0.0]
        controller = self._controller(clock, starting_output=600, ki=0.01)
        for _ in range(3):
            self._step(controller, clock)
        assert controller.pid._integral != pytest.approx(600), "nothing moved, so this proves nothing"  # pyright: ignore[reportAttributeAccessIssue] - simple_pid's stub omits the private state read here
        controller.hold()
        clock[0] += RESUMABLE_HOLD_SECONDS + 1
        controller.resume()
        clock[0] += CYCLE
        controller.step({"inside": 18.0, "outside": 5.0, "target": 18.0}, dt=CYCLE)
        # On the setpoint, so nothing is integrated on top of the start.
        assert controller.pid._integral == pytest.approx(600)  # pyright: ignore[reportAttributeAccessIssue] - simple_pid's stub omits the private state read here
        assert controller.started_now

    def test_a_brief_hold_keeps_what_was_learned(self):
        clock = [0.0]
        controller = self._controller(clock, starting_output=600, ki=0.01)
        for _ in range(3):
            self._step(controller, clock)
        learned = controller.pid._integral  # pyright: ignore[reportAttributeAccessIssue] - simple_pid's stub omits the private state read here
        controller.hold()
        clock[0] += 60
        controller.resume()
        clock[0] += CYCLE
        controller.step({"inside": 18.0, "outside": 5.0, "target": 18.0}, dt=CYCLE)
        assert controller.pid._integral == pytest.approx(learned)  # pyright: ignore[reportAttributeAccessIssue] - simple_pid's stub omits the private state read here
        assert not controller.started_now

    def test_a_first_cycle_that_failed_is_still_started_after_a_brief_hold(self):
        clock = [0.0]
        controller = self._controller(clock, starting_output=600)
        controller.hold()
        clock[0] += 60
        controller.resume()
        self._step(controller, clock)
        assert controller.pid._integral == pytest.approx(600)  # pyright: ignore[reportAttributeAccessIssue] - simple_pid's stub omits the private state read here

    def test_a_value_it_cannot_use_leaves_the_start_for_the_next_cycle(self):
        clock = [0.0]
        controller = self._controller(clock, starting_output="outside / (setpoint - 18)")
        with pytest.raises(RuleEvaluationError):
            self._step(controller, clock)
        assert controller.started_from is None
        controller._starting_rule = None
        self._step(controller, clock)
        assert controller.started_from == "zero"

    def test_capture_carries_the_start_for_the_state_tool(self):
        clock = [0.0]
        controller = self._controller(clock, starting_output=600)
        self._step(controller, clock)
        state = controller.capture()
        assert (state["started_from"], state["starting_integral"]) == ("starting_output", 600)

    def test_editing_it_does_not_discard_a_stored_integral(self):
        clock = [0.0]
        assert (
            self._controller(clock, starting_output=600).fingerprint
            == self._controller(clock, starting_output="setpoint - outside").fingerprint
            == self._controller(clock).fingerprint
        )


class TestDigestingADocument:
    def test_a_power_table_keyed_by_numbers_and_text_together_can_be_digested(self):
        """A table may key its points by number or by text that reads as one, and YAML gives
        either, so one table can hold both; sorting an int beside a str raised, which stopped a
        valid control at every start."""
        document = _document()
        document["devices"] = {
            name: {**spec, "power": {0: 0, "100": 2.0}} for name, spec in (document.get("devices") or {}).items()
        } or {"heater": {"power": {0: 0, "100": 2.0}}}
        assert Controller(document).fingerprint == Controller(document).fingerprint
        assert document_digest(document) == document_digest(document)


class TestAPlannedCycle:
    """The plan's level is commanded and the PID is not stepped; it waits at that level to take over."""

    BINDINGS = {"inside": 15.0, "target": 18.0}

    def _controller(self, clock, **overrides):
        return Controller(_document(**overrides), time_fn=lambda: clock[0])

    def test_the_plan_s_level_is_what_the_window_runs(self):
        controller = self._controller([0.0])
        plan = controller.follow(self.BINDINGS, 1125.0, 16.5)
        assert [(dwell.stage.level, dwell.seconds) for dwell in plan] == [(750, CYCLE / 2), (1500, CYCLE / 2)]
        terms = controller.last_step
        assert terms is not None
        assert (terms.input, terms.setpoint, terms.demand) == (15.0, 16.5, 1125.0)
        assert (terms.p, terms.i, terms.d, terms.kp, terms.ki, terms.kd) == (None,) * 6

    def test_the_pid_integrates_nothing_on_a_planned_cycle(self):
        """Fifty cycles a long way below target: a stepped PID would have wound its integral up."""
        controller = self._controller([0.0])
        for _ in range(50):
            controller.resume()
            controller.follow(self.BINDINGS, 0.0, 16.5)
        assert controller.pid._integral == 0.0  # pyright: ignore[reportAttributeAccessIssue] - simple_pid's stub omits the private state read here

    def test_a_cap_bounds_the_level_it_waits_at(self):
        controller = self._controller([0.0], output={"max_level": "750"})
        controller.follow(self.BINDINGS, 1500.0, 16.5)
        assert controller.pid._integral == 750.0  # pyright: ignore[reportAttributeAccessIssue] - simple_pid's stub omits the private state read here

    def test_the_next_pid_step_carries_on_from_the_plan_s_level(self):
        clock = [0.0]
        controller = self._controller(clock, pid={"kp": 0.0, "ki": 0.0, "starting_output": "0"})
        controller.resume()
        controller.follow(self.BINDINGS, 1125.0, 16.5)
        clock[0] += CYCLE
        controller.resume()
        controller.step(self.BINDINGS, dt=CYCLE)
        assert controller.last_step is not None
        assert controller.last_step.i == 1125.0
        assert (controller.started_from, controller.starting_integral, controller.started_now) == (
            "plan",
            1125.0,
            True,
        )

    def test_the_derivative_after_a_plan_is_taken_against_the_last_planned_reading(self):
        """A PID step, then a stretch of planned cycles with the reading falling, then the PID
        again: its derivative answers the last cycle's fall, not the whole stretch's."""
        clock = [0.0]
        controller = self._controller(clock, pid={"kp": 0.0, "ki": 0.0, "kd": 100.0, "starting_output": "0"})
        controller.resume()
        controller.step({**self.BINDINGS, "inside": 10.0}, dt=CYCLE)
        for reading in (9.0, 8.0, 7.6):
            clock[0] += CYCLE
            controller.resume()
            controller.follow({**self.BINDINGS, "inside": reading}, 0.0, 16.5)
        clock[0] += CYCLE
        controller.resume()
        controller.step({**self.BINDINGS, "inside": 7.5}, dt=CYCLE)
        assert controller.last_step is not None
        assert controller.last_step.d == pytest.approx(-100.0 * (7.5 - 7.6) / CYCLE)

    def test_a_plan_that_stopped_long_ago_hands_over_nothing(self):
        """Held through a closed window longer than a hold may be resumed from: the PID starts as
        it would with no plan, from pid.starting_output."""
        clock = [0.0]
        controller = self._controller(clock, pid={"kp": 0.0, "ki": 0.0, "starting_output": "300"})
        controller.resume()
        controller.follow(self.BINDINGS, 1125.0, 16.5)
        controller.hold()
        clock[0] += RESUMABLE_HOLD_SECONDS + 1
        controller.resume()
        controller.step(self.BINDINGS, dt=CYCLE)
        assert controller.last_step is not None
        assert (controller.started_from, controller.last_step.i) == ("starting_output", 300.0)

    def test_a_level_that_is_not_a_number_fails_the_cycle_and_changes_nothing(self):
        controller = self._controller([0.0])
        with pytest.raises(RuleEvaluationError):
            controller.follow(self.BINDINGS, math.nan, 16.5)
        assert controller.last_step is None


class TestTheBiasFingerprint:
    """The bias is about the model and the plant, so only an edit to those starts it afresh."""

    @staticmethod
    def _planned(**overrides):
        document = _document(**overrides)
        document["model"] = {"constant": 1.0, "self": -1.0, "devices": {"far": 5.0}}
        document.setdefault("plan", {"lower": "target", "horizon_hours": 2})
        return document

    @pytest.mark.parametrize(
        "edit",
        [
            lambda document: document["pid"].update({"kp": 1.0, "ki": 0.5, "setpoint": "target + 1"}),
            lambda document: document["pid"].update({"starting_output": "100"}),
            lambda document: document["plan"].update({"lower": "19", "cost": "3", "bias_hours": 4}),
            lambda document: document.update({"acting": {"when": "inside < 30", "safe_state": "leave_unchanged"}}),
            lambda document: document["devices"]["far"].update({"min_transition_seconds": 600}),
            lambda document: document["parameters"].update({"target": 21.0}),
            lambda document: document["devices"]["far"].update({"power": 2.5}),
            lambda document: document["output"].update({"max_level": "750", "cycle_seconds": 120}),
        ],
        ids=[
            "gains-and-setpoint",
            "starting-output",
            "plan",
            "gating",
            "minimum",
            "limit-parameter",
            "power",
            "cap-and-cycle",
        ],
    )
    def test_an_edit_that_cannot_change_the_model_s_error_keeps_it(self, edit):
        document = self._planned()
        edited = self._planned()
        edit(edited)
        assert bias_fingerprint(edited) == bias_fingerprint(document)

    @pytest.mark.parametrize(
        "edit",
        [
            lambda document: document["model"].update({"self": -0.5}),
            lambda document: document["devices"]["far"].update({"device": "Another heater"}),
            lambda document: document["inputs"]["inside"].update({"field": "temperature_hall"}),
            lambda document: document.update({"controls": "inside + 1"}),
            lambda document: document["output"].update({"stages": STAGES[:2]}),
        ],
        ids=["model", "device", "input", "reading", "ladder"],
    )
    def test_an_edit_to_the_model_or_the_plant_changes_it(self, edit):
        document = self._planned()
        edited = self._planned()
        edit(edited)
        assert bias_fingerprint(edited) != bias_fingerprint(document)

    @pytest.mark.parametrize(
        "edit",
        [
            lambda document: document["inputs"].update({"cloud": {"source": "openmeteo", "field": "cloud_cover"}}),
            lambda document: document["inputs"].pop("dew"),
            lambda document: document["inputs"]["dew"].update({"field": "dew_point_2m_forecast_8h"}),
        ],
        ids=["added", "removed", "edited"],
    )
    def test_an_input_the_model_does_not_read_keeps_it(self, edit):
        """Changing what a limit reads changes what is chased, not what the model gets wrong."""
        document = self._with_inputs()
        edited = self._with_inputs()
        edit(edited)
        assert bias_fingerprint(edited) == bias_fingerprint(document)

    def test_an_input_the_model_reads_changes_it(self):
        document = self._with_inputs()
        edited = self._with_inputs()
        edited["inputs"]["outside"]["field"] = "apparent_temperature"
        assert bias_fingerprint(edited) != bias_fingerprint(document)

    def _with_inputs(self):
        document = self._planned()
        document["inputs"]["outside"] = {"source": "openmeteo", "field": "temperature_2m"}
        document["inputs"]["dew"] = {"source": "openmeteo", "field": "dew_point_2m"}
        document["model"]["inputs"] = {"outside": 0.5}
        document["plan"]["lower"] = "dew + 2"
        return document

    def test_a_parameter_the_controlled_reading_is_built_from_is_kept(self):
        """A calibration offset on the reading changes what the model was fitted against."""
        document = self._planned(controls="inside + offset")
        document["parameters"]["offset"] = 0.0
        edited = copy.deepcopy(document)
        edited["parameters"]["offset"] = 0.5
        assert bias_fingerprint(edited) != bias_fingerprint(document)
