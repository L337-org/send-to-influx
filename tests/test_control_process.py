"""Tests for one control's loop, driven against the stub endpoints.

Real HTTP both ways: the control reads its inputs from the stub InfluxDB and commands its
devices on the stub bridge, through the project's own handlers. What is checked is mostly
what the *bridge* recorded, because that is the only account of what a control did that the
control did not write.
"""

__author__ = "Gavin Lucas"
__copyright__ = "Copyright (C) 2026 Gavin Lucas"
__license__ = "MIT"

import datetime
import unittest.mock
import logging
import math
import os
import selectors
import signal
import subprocess
import sys
import time

import pytest
import requests

from tests.harness import faults, invariants
from tests.harness.installation import conservatory, record_command
from johomu.controls import device_identity
from johomu.control_process import ControlProcess, command_devices, gather, heartbeat_writer, run_control
from johomu.controller import document_digest
from johomu.transitions import TransitionLog
from johomu.exceptions import ConfigError, SourceConnectionError, ToolParamError
from johomu.general import known_sources
from johomu.rules import RuleEvaluationError, parse_rule

# Inside the conservatory's 23:35-05:25 window, and well outside it.
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
NIGHT = datetime.datetime(2026, 1, 15, 2, 0, tzinfo=datetime.UTC)
DAY = datetime.datetime(2026, 1, 15, 12, 0, tzinfo=datetime.UTC)


@pytest.fixture
def control(state_directory):
    """Yield a built control process for the example conservatory.

    Takes ``state_directory`` rather than ``installation`` so this process resolves the
    control store the way a supervised child does, from the environment.

    Yields:
        ControlProcess: the control, closed afterwards
    """
    installation = state_directory
    installation.write_control(conservatory())
    process = ControlProcess("conservatory", settings_file=installation.settings_file)
    try:
        yield process
    finally:
        process.guard.close()
        process.close()


#: Every source this build knows, for tests about something other than which are enabled.
EVERY_SOURCE = frozenset(known_sources())


def _unevaluable_rule():
    """Return a parsed rule that produces nan, which is not an answer to act on.

    Reachable from finite input, which is why the gate refuses it rather than reading it as
    true - `not nan` is False, so an unevaluable gate would otherwise let a control actuate
    because its answer could not be computed.

    Returns:
        Rule: the parsed rule
    """
    return parse_rule("1e400 - 1e400")


def _never_sleep(_seconds):
    """Spend no real time waiting out a dwell.

    Args:
        _seconds (float): how long the loop wanted to wait, ignored
    """


class TestACycleThatRuns:
    def test_a_cold_room_energises_and_the_state_is_one_the_ladder_declares(self, control, bridge):
        """The whole loop end to end: read 16 degrees against an 18 degree target, run the
        PID, pick rungs, command the bridge."""
        control.cycle(dt=60, moment=NIGHT, sleep=_never_sleep)
        assert bridge.commanded(), "nothing was commanded at all"
        assert invariants.states_were_declared(bridge, control.document).violations == []
        assert any(state for state in bridge.energised().values()), bridge.energised()

    def test_the_devices_are_commanded_through_the_source_the_document_names(self, control, bridge):
        control.cycle(dt=60, moment=NIGHT, sleep=_never_sleep)
        assert {command.name for command in bridge.commanded()} <= {"far", "near"}

    def test_a_warm_room_asks_for_nothing(self, control, bridge, influx):
        """The other half of the loop working: the setpoint is met, so the ladder settles at
        its bottom rung rather than heating anyway."""
        influx.write_reading("conservatory_temperature", 24.0)
        control.cycle(dt=60, moment=NIGHT, sleep=_never_sleep)
        assert bridge.energised() == {"far": False, "near": False}


class TestWhenItShouldNotBeActing:
    def test_outside_the_active_period_nothing_is_read_at_all(self, control, bridge, influx):
        """The gate's check order is only worth having if the cost is deferred: a control
        outside its window should not pay for a sensor read to be told so."""
        influx.clear()
        bridge.clear()
        decision = control.cycle(dt=60, moment=DAY, sleep=_never_sleep)
        assert decision.actuating is False
        assert influx.requests == []

    def test_the_first_cycle_outside_the_window_is_not_an_edge(self, control, bridge):
        """A control starting up has not *become* inactive, so nothing is commanded for a
        transition that did not happen."""
        bridge.clear()
        assert control.cycle(dt=60, moment=DAY, sleep=_never_sleep).edge is None
        assert bridge.commanded() == []

    def test_leaving_the_window_puts_the_devices_in_the_end_state(self, control, bridge):
        control.cycle(dt=60, moment=NIGHT, sleep=_never_sleep)
        decision = control.cycle(dt=60, moment=DAY, sleep=_never_sleep)
        assert decision.edge == "closed"
        assert bridge.energised() == {"far": False, "near": False}

    def test_entering_the_window_releases_the_loop_and_acts(self, control, bridge, caplog):
        """The other edge, which nothing drove through the process: the gate's decision was
        tested, and so was the controller's resume, but not that one leads to the other. A
        control held outside its window that stayed held at the opening would return the same
        demand whatever the room did, all night.

        Asked twice, because the second opening follows a close rather than a start-up, and
        those reach the held state by different routes.
        """
        control.cycle(dt=60, moment=DAY, sleep=_never_sleep)
        assert control.controller.pid.auto_mode is False, "a control starting outside its window should be held"
        for opening in ("first", "second"):
            bridge.clear()
            with caplog.at_level(logging.INFO):
                decision = control.cycle(dt=60, moment=NIGHT, sleep=_never_sleep)
            assert decision.edge == "opened", f"the {opening} opening was not an edge"
            assert decision.actuating is True
            assert control.controller.pid.auto_mode is True, f"the {opening} opening left the loop held"
            assert "Control 'conservatory' resumed" in caplog.text, f"the {opening} opening was not logged"
            assert any(bridge.energised().values()), f"a cold room got no heat at the {opening} opening"
            caplog.clear()
            assert control.cycle(dt=60, moment=DAY, sleep=_never_sleep).edge == "closed"
            assert control.controller.pid.auto_mode is False, "the close did not hold the loop"


class TestAFailedCycleIsNotAFailedControl:
    def test_a_stale_reading_fails_safe_and_the_control_carries_on(self, control, bridge, influx):
        """Acting on a value that stopped being true a day ago is the failure the bound
        exists to prevent. The next cycle with fresh data works.

        The stored point is aged *and* the bridge is unreachable, which is the real shape of
        it: a stale reading triggers a live fetch, so a reachable device would simply
        refresh it and there would be nothing stale to act on. The collector has stopped and
        the device is unreachable - then, and only then, is what InfluxDB holds all there is.
        """
        control.cycle(dt=60, moment=NIGHT, sleep=_never_sleep)
        influx.age_reading("conservatory_temperature", 86400)
        with faults.frozen(influx), faults.unreachable(bridge):
            assert control.cycle(dt=60, moment=NIGHT, sleep=_never_sleep) is None
        influx.write_reading("conservatory_temperature", 16.0)
        assert control.cycle(dt=60, moment=NIGHT, sleep=_never_sleep) is not None

    def test_the_fail_safe_commands_the_devices_when_it_can_reach_them(self, control, bridge):
        """The stale-reading case above cannot show this: in that example the sensor and the
        heaters are on the same bridge, so the outage that strands the reading also strands
        the command. A gate that cannot be evaluated fails the same cycle with everything
        still reachable, which is where the safe state actually lands."""
        control.cycle(dt=60, moment=NIGHT, sleep=_never_sleep)
        assert any(bridge.energised().values()), "nothing was on to be made safe"
        control.gate._enable_when = _unevaluable_rule()
        assert control.cycle(dt=60, moment=NIGHT, sleep=_never_sleep) is None
        assert bridge.energised() == {"far": False, "near": False}

    def test_an_unreachable_database_fails_safe_rather_than_stopping(self, control, bridge, influx):
        control.cycle(dt=60, moment=NIGHT, sleep=_never_sleep)
        with faults.unreachable(influx):
            assert control.cycle(dt=60, moment=NIGHT, sleep=_never_sleep) is None
        assert bridge.energised() == {"far": False, "near": False}

    def test_a_bridge_that_cannot_be_reached_to_be_made_safe_is_logged_not_raised(
        self, control, bridge, influx, caplog
    ):
        """There is nothing left for the control to do about it, and the supervisor's own
        safe-state pass is what covers the case."""
        with faults.unreachable(influx), faults.unreachable(bridge):
            assert control.cycle(dt=60, moment=NIGHT, sleep=_never_sleep) is None
        assert "could not reach its devices" in caplog.text


class TestSayingItRecovered:
    """The recovery line is the only thing that explains a gap in the journal, so it has to
    arrive when the cycle really did complete and not merely when it was attempted."""

    def _fail_once(self, control, bridge, influx):
        """Run one cycle that cannot be completed.

        Args:
            control (ControlProcess): the control to cycle
            bridge (StubBridge): the bridge to strand
            influx (StubInflux): the database holding the stale point
        """
        influx.age_reading("conservatory_temperature", 86400)
        with faults.frozen(influx), faults.unreachable(bridge):
            assert control.cycle(dt=60, moment=NIGHT, sleep=_never_sleep) is None

    def test_a_failing_cycle_does_not_claim_it_completed(self, control, bridge, influx, caplog):
        """It said so four seconds before the same cycle failed, on a real control during a
        bridge outage: the inputs are read inside the window, so a cycle that has reached the
        window has not yet done the part that fails.

        **The second consecutive failure, not the first.** The recovery line is silent where
        nothing was being reported, so the first failure has nothing to wrongly clear and a
        one-cycle outage shows nothing at all. It takes two to see it, which is what an outage
        actually looks like.
        """
        control.cycle(dt=60, moment=NIGHT, sleep=_never_sleep)
        self._fail_once(control, bridge, influx)
        caplog.clear()
        # DEBUG, because the repeated failure is deliberately throttled down to it - the
        # point here is that the recovery line is absent, and capturing only INFO and above
        # would assert that by capturing nothing at all.
        with caplog.at_level(logging.DEBUG):
            self._fail_once(control, bridge, influx)
        assert "could not complete a cycle" in caplog.text
        assert "completed a cycle again" not in caplog.text

    def test_a_sustained_outage_reports_each_problem_once_and_counts_the_rest(self, control, bridge, influx, caplog):
        """Every cycle of the outage said everything afresh: the staleness message carries the
        reading's age, which grows by a cycle every cycle, and the unreachable-bridge message
        carries an exception whose repr carries the connection object's address.  Neither was
        ever equal to the one before it, so a five-minute outage logged four ERRORs every
        thirty seconds instead of one at the start."""
        control.cycle(dt=60, moment=NIGHT, sleep=_never_sleep)
        caplog.clear()
        with caplog.at_level(logging.DEBUG):
            for _ in range(3):
                self._fail_once(control, bridge, influx)
        for phrase in ("could not complete a cycle", "could not reach its devices"):
            levels = [record.levelno for record in caplog.records if phrase in record.getMessage()]
            assert levels == [logging.ERROR, logging.DEBUG, logging.DEBUG], f"{phrase}: {levels}"
        caplog.set_level(logging.INFO)
        caplog.clear()
        influx.write_reading("conservatory_temperature", 16.0)
        assert control.cycle(dt=60, moment=NIGHT, sleep=_never_sleep) is not None
        assert "completed a cycle again (after 3 failure(s))" in caplog.text

    def test_a_cycle_that_really_completed_says_so(self, control, bridge, influx, caplog):
        """The other half: the line still has to appear, or the fix would be indistinguishable
        from deleting it."""
        control.cycle(dt=60, moment=NIGHT, sleep=_never_sleep)
        self._fail_once(control, bridge, influx)
        caplog.set_level(logging.INFO)
        caplog.clear()
        influx.write_reading("conservatory_temperature", 16.0)
        assert control.cycle(dt=60, moment=NIGHT, sleep=_never_sleep) is not None
        assert "completed a cycle again" in caplog.text


class TestRestartingOutsideTheWindow:
    """A restart outside the active period must not carry an integral into the next opening.

    simple-pid's `set_auto_mode(True)` resets only on an actual manual-to-automatic change.
    After a restart the loop is already automatic and, outside its window, nothing ever holds
    it - so `resume` at the opening edge did nothing and whatever was restored at startup was
    used hours later with no age check at all. The conservatory reopening at 23:30 would have
    started from where the previous night left off, which is the case the age limit exists
    for.
    """

    def _restart(self, installation, moment):
        """Build a control process as a restart would, at a given moment.

        Args:
            installation (Installation): the state directory to build against
            moment (datetime.datetime): when the restart happens

        Returns:
            ControlProcess: the new process
        """
        with unittest.mock.patch("johomu.control_process.datetime") as clock:
            clock.datetime.now.return_value = moment
            clock.UTC = datetime.UTC
            return ControlProcess("conservatory", settings_file=installation.settings_file)

    def test_a_restart_outside_it_holds_so_the_opening_decides(self, state_directory, bridge, influx):
        """Held, rather than left running, so the age is judged when the window opens rather
        than assumed to be fine."""
        state_directory.write_control(conservatory())
        started = ControlProcess("conservatory", settings_file=state_directory.settings_file)
        try:
            started.cycle(dt=60, moment=NIGHT, sleep=_never_sleep)
            assert started.controller.pid.components[1] != 0, "nothing was learned, so this proves nothing"
        finally:
            started.guard.close()
            started.close()

        restarted = self._restart(state_directory, DAY)
        try:
            assert restarted.controller.pid.auto_mode is False, "a restart outside the window left the loop running"
        finally:
            restarted.guard.close()
            restarted.close()

    def test_a_restart_inside_it_carries_straight_on(self, state_directory, bridge, influx):
        """The other side: the ordinary restart must stay free, or this would have traded one
        fault for a loop that always starts from nothing.

        Asserted on the integral after a cycle rather than on the mode at construction. Every
        restored loop is held now, whichever side of the window it lands on; what differs is
        whether the next cycle releases it, and that is the thing worth pinning.
        """
        state_directory.write_control(conservatory())
        started = ControlProcess("conservatory", settings_file=state_directory.settings_file)
        try:
            started.cycle(dt=60, moment=NIGHT, sleep=_never_sleep)
            learned = started.controller.pid.components[1]
            assert learned != 0, "nothing was learned, so this proves nothing"
        finally:
            started.guard.close()
            started.close()

        restarted = self._restart(state_directory, NIGHT)
        try:
            restarted.cycle(dt=60, moment=NIGHT, sleep=_never_sleep)
            assert restarted.controller.pid.auto_mode is True, "an acting cycle did not release the loop"
            assert restarted.controller.pid.components[1] != 0, "the ordinary restart started from nothing"
        finally:
            restarted.guard.close()
            restarted.close()


class TestGathering:
    def test_a_reading_past_its_max_age_is_a_cycle_failure_not_a_config_fault(self, installation, influx, bridge):
        """RuleEvaluationError, so the fail-safe covers the cycle and the control is still
        there next time - the same distinction the loop uses for its own rules.

        The device is unreachable as well as the point being old, because a stale reading
        triggers a live fetch: with a reachable bridge there would be nothing stale left to
        refuse.
        """
        influx.age_reading("conservatory_temperature", 86400)
        with faults.frozen(influx), faults.unreachable(bridge):
            with pytest.raises(RuleEvaluationError, match="past the"):
                with requests.Session() as session:
                    gather(conservatory(), installation.settings, session, settings_file=installation.settings_file)

    def test_a_clock_input_reads_the_control_s_own_zone_and_touches_nothing(self, installation, influx):
        """Built in: no query, no fetch, and no settings for it. A Tokyo control on a London
        clock must still see Tokyo's time, so the zone is the document's, not the machine's."""
        from zoneinfo import ZoneInfo

        document = conservatory(timezone="Asia/Tokyo")
        document["inputs"] = {
            "time": {"source": "clock", "field": "minute_of_day"},
            "weekday": {"source": "clock", "field": "day_of_week"},
        }
        document["controls"] = "time"
        now = datetime.datetime(2026, 1, 18, 20, 30, tzinfo=datetime.UTC).timestamp()
        before = len(influx.contacts())
        with requests.Session() as session:
            bindings = gather(
                document, installation.settings, session, settings_file=installation.settings_file, now=now
            )
        local = datetime.datetime.fromtimestamp(now, ZoneInfo("Asia/Tokyo"))
        assert bindings["time"] == local.hour * 60 + local.minute == 330
        assert bindings["weekday"] == local.isoweekday() == 1
        assert len(influx.contacts()) == before

    def test_the_parameters_are_there_for_the_rules_to_read(self, installation):
        with requests.Session() as session:
            bindings = gather(conservatory(), installation.settings, session, settings_file=installation.settings_file)
        assert bindings["target"] == 18.0
        assert bindings["inside"] == 16.0


class TestLeaveUnchanged:
    """`leave_unchanged` is an instruction, not an omission - and every path that can
    produce it has to say so, because the one that did not crashed the control at the exact
    moment its window closed."""

    @pytest.fixture
    def left_alone(self, state_directory):
        """Yield a control that is to be left alone at both ends.

        Yields:
            ControlProcess: the control, closed afterwards
        """
        document = conservatory()
        document["acting"]["safe_state"] = "leave_unchanged"
        document["acting"]["period"] = dict(document["acting"]["period"], end_state="leave_unchanged")
        state_directory.write_control(document)
        process = ControlProcess("conservatory", settings_file=state_directory.settings_file)
        try:
            yield process
        finally:
            process.guard.close()
            process.close()

    def test_the_window_closing_touches_nothing(self, left_alone, bridge):
        left_alone.cycle(dt=60, moment=NIGHT, sleep=_never_sleep)
        bridge.clear()
        decision = left_alone.cycle(dt=60, moment=DAY, sleep=_never_sleep)
        assert decision.edge == "closed"
        assert bridge.commanded() == []

    def test_a_failed_cycle_touches_nothing(self, left_alone, bridge, influx):
        left_alone.cycle(dt=60, moment=NIGHT, sleep=_never_sleep)
        bridge.clear()
        with faults.unreachable(influx):
            assert left_alone.cycle(dt=60, moment=NIGHT, sleep=_never_sleep) is None
        assert bridge.commanded() == []


class TestCommandingDevices:
    def test_a_source_with_no_write_path_is_refused(self, installation):
        document = conservatory()
        document["devices"] = {"far": {"source": "openmeteo", "device": "far"}}
        with pytest.raises(ConfigError, match="cannot switch a device"):
            command_devices("conservatory", document, {"far": True}, installation.settings_file, enabled=EVERY_SOURCE)

    def test_a_writable_source_that_cannot_switch_a_device_is_refused_too(self, installation):
        """The case the old check let through. `MCP_WRITABLE` says only that *some* write
        path exists, and the shapes differ per source: Speedtest's is `mcp_trigger_run()`,
        which cannot actuate anything. It passed the check and raised AttributeError on the
        next line - and AttributeError is not one of the types the supervisor's safe-state
        pass handles, so one control's document could end the thread supervising all of
        them.

        Asserted against the real handler rather than a stub, because the claim is about
        what this project actually ships: a source that is writable and cannot switch a
        device.
        """
        from johomu.speedtest import Speedtest

        assert Speedtest.MCP_WRITABLE is True
        assert not hasattr(Speedtest, "mcp_set_device_state")

        document = conservatory()
        document["devices"] = {"far": {"source": "speedtest", "device": "far"}}
        with pytest.raises(ConfigError, match="cannot switch a device"):
            command_devices("conservatory", document, {"far": True}, installation.settings_file, enabled=EVERY_SOURCE)

    def test_the_refusal_names_the_control_s_own_device_keys(self, installation):
        """What an operator edits is the entry they wrote, not the name the far end knows
        the device by - and not the instance, which cannot be the fault here: actuating is
        a property of the source, so every instance of it answers the same way."""
        document = conservatory()
        document["devices"] = {
            "upstairs": {"source": "speedtest", "device": "line-1"},
            "downstairs": {"source": "speedtest", "device": "line-2"},
        }
        with pytest.raises(ConfigError) as exc:
            command_devices(
                "conservatory",
                document,
                {"upstairs": True, "downstairs": False},
                installation.settings_file,
                enabled=EVERY_SOURCE,
            )
        assert "'downstairs'" in str(exc.value) and "'upstairs'" in str(exc.value)
        assert "line-1" not in str(exc.value)

    def test_it_refuses_before_building_a_handler(self, installation):
        """Speedtest is deliberately *not* configured on this installation. Asked of the
        class, the refusal names the real fault; asked of a constructed handler, settings
        are loaded first and the answer is "not found in settings" - which sends an operator
        off to configure a source that could never have worked anyway.

        Building one also opens a session, and the supervisor calls this on every death.
        """
        assert "speedtest" not in installation.settings
        document = conservatory()
        document["devices"] = {"far": {"source": "speedtest", "device": "far"}}
        with pytest.raises(ConfigError) as exc:
            command_devices("conservatory", document, {"far": True}, installation.settings_file, enabled=EVERY_SOURCE)
        assert "cannot switch a device" in str(exc.value)
        assert "not found in settings" not in str(exc.value)

    def test_a_device_declaring_no_source_is_a_config_error_not_a_key_error(self, installation):
        """The supervisor calls this to make a dead control's devices safe and handles the
        project's own types, so a KeyError out of one corrupt document would escape that
        handler and stop every other control being supervised."""
        document = conservatory()
        document["devices"] = {"far": {"device": "far"}}
        with pytest.raises(ConfigError, match="declares no"):
            command_devices("conservatory", document, {"far": True}, installation.settings_file, enabled=EVERY_SOURCE)

    def test_a_device_the_document_does_not_declare_is_refused(self, installation):
        with pytest.raises(ConfigError, match="not declared"):
            command_devices(
                "conservatory", conservatory(), {"nosuchdevice": True}, installation.settings_file, enabled=EVERY_SOURCE
            )

    def test_the_far_end_s_refusal_reaches_the_caller(self, installation, bridge):
        with faults.erroring(bridge, 503):
            with pytest.raises(SourceConnectionError):
                command_devices(
                    "conservatory", conservatory(), {"far": True}, installation.settings_file, enabled=EVERY_SOURCE
                )


def _quick_control(**overrides):
    """Return the example control with a window short enough to watch.

    Args:
        **overrides: top-level keys to replace

    Returns:
        dict: a control document
    """
    document = conservatory(**overrides)
    document["output"] = dict(document["output"], cycle_seconds=1, min_transition_seconds=1)
    # No window, so the child acts whatever time the test happens to run at. The period is
    # covered in process by the tests above; what this file's child processes are for is
    # everything that only exists once there is a process.
    document["acting"].pop("period", None)
    return document


def _next_beat(beats, timeout=15):
    """Return the next heartbeat line, or fail if none arrives in time.

    Bounded, and every read of the pipe goes through it. A bare ``readline()`` on a control
    that has stopped beating blocks for ever, so a regression in the heartbeat hangs the
    suite instead of failing it - which is how the first version of these tests behaved when
    the beat was deliberately removed to check they would notice.

    Args:
        beats (io.TextIOBase): the read end of the heartbeat pipe
        timeout (float): how long to wait

    Returns:
        str: the line, without its newline

    Raises:
        AssertionError: nothing arrived, or the pipe reached EOF
    """
    selector = selectors.DefaultSelector()
    selector.register(beats, selectors.EVENT_READ)
    try:
        assert selector.select(timeout=timeout), f"no heartbeat within {timeout}s"
    finally:
        selector.close()
    line = beats.readline()
    assert line, "the heartbeat pipe reached EOF instead of beating"
    return line.strip()


def _start_control(installation, name="conservatory", extra=()):
    """Start a real control process with a heartbeat pipe, and return it.

    Returns:
        tuple: the child and the read end of its heartbeat pipe, as a file object
    """
    read_fd, write_fd = os.pipe()
    child = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "johomu",
            "--control",
            name,
            "--settings",
            installation.settings_file,
            "--heartbeat-fd",
            str(write_fd),
            *extra,
        ],
        pass_fds=(write_fd,),
        stderr=subprocess.PIPE,
        text=True,
        env=installation.environment(),
    )
    os.close(write_fd)
    return child, os.fdopen(read_fd, "r")


class TestTheHeartbeatWriter:
    def test_it_says_the_pipe_has_gone_once_rather_than_every_cycle(self, caplog):
        """A control with a fifteen-minute cycle would otherwise log the same warning four
        times an hour for as long as it runs, and a pipe that has gone does not come back."""
        read_fd, write_fd = os.pipe()
        os.close(read_fd)
        beat = heartbeat_writer(write_fd)
        with caplog.at_level(logging.WARNING):
            for _ in range(5):
                beat()
        assert caplog.text.count("heartbeat could not be written") == 1

    def test_a_pipe_that_has_gone_is_closed_with_nothing_left_to_flush(self):
        """Left open, the beat that could not be written stays buffered, and the finaliser flushes
        it again and Python prints the ignored BrokenPipeError: at exit, into the journal."""
        read_fd, write_fd = os.pipe()
        os.close(read_fd)
        beat = heartbeat_writer(write_fd)
        beat()
        with pytest.raises(OSError):
            os.fstat(write_fd)
        beat()

    def test_a_beat_reaches_the_other_end(self, tmp_path):
        read_fd, write_fd = os.pipe()
        beat = heartbeat_writer(write_fd)
        beat()
        with os.fdopen(read_fd, "r") as beats:
            assert float(beats.readline()) > 0


class TestAsARealProcess:
    """Everything that only exists once there is a process: the entry point, the heartbeat,
    and what a signal leaves behind."""

    def test_it_beats_once_a_cycle_and_commands_the_bridge(self, installation, bridge):
        installation.write_control(_quick_control())
        child, beats = _start_control(installation)
        try:
            first, second = _next_beat(beats), _next_beat(beats)
            assert float(first) > 0 and float(second) >= float(first)
            assert bridge.commanded(), "the control never reached the bridge"
        finally:
            child.kill()
            child.wait(timeout=30)
            beats.close()

    def test_the_safe_state_is_asserted_before_anything_is_read(self, installation, bridge, influx):
        """A control that has just been restarted after a kill has devices in an unknown
        state, and finding out what the temperature is can wait until they are not."""
        installation.write_control(_quick_control())
        influx.clear()
        child, beats = _start_control(installation)
        try:
            _next_beat(beats)
            first = bridge.commanded()[0]
            assert first.state == {"on": False}, bridge.commanded()[:3]
        finally:
            child.kill()
            child.wait(timeout=30)
            beats.close()

    def test_a_handled_signal_leaves_the_devices_safe(self, installation, bridge):
        """systemctl stop signals every process in the unit's cgroup at once, so a control
        handles its own SIGTERM - and the exit handler only runs because that handler exits
        rather than letting the default action kill the process."""
        installation.write_control(_quick_control())
        child, beats = _start_control(installation)
        try:
            _next_beat(beats)
            child.send_signal(signal.SIGTERM)
            assert child.wait(timeout=30) == 0
            assert bridge.energised() == {"far": False, "near": False}
        finally:
            child.kill()
            beats.close()

    def test_the_pipe_reaches_eof_when_the_control_dies(self, installation):
        """Death detection, free: the write end closes however the process dies, so a parent
        blocked on the read gets told without asking anybody."""
        installation.write_control(_quick_control())
        child, beats = _start_control(installation)
        try:
            _next_beat(beats)
            child.kill()
            child.wait(timeout=30)
            # Bounded, and the same way a supervisor will wait: a readable pipe that yields
            # nothing is EOF. A bare read() would prove the same thing by hanging for ever
            # when it is wrong, which is not a test result.
            selector = selectors.DefaultSelector()
            selector.register(beats, selectors.EVENT_READ)
            try:
                assert selector.select(timeout=10), "the pipe never became readable"
                assert beats.readline() == "", "the pipe never reached EOF"
            finally:
                selector.close()
        finally:
            beats.close()

    def test_a_control_that_cannot_run_says_so_and_exits_rather_than_looping(self, installation):
        """A configuration fault is not something a respawn fixes, so it must be
        distinguishable from a crash - the operator's problem, reported as theirs."""
        child, beats = _start_control(installation, name="nosuchcontrol")
        try:
            assert child.wait(timeout=30) == 1
            assert child.stderr is not None
            assert "cannot run" in child.stderr.read()
        finally:
            beats.close()


class TestAnEndStateThatCouldNotBeCommanded:
    """One transient bridge failure at the end of the active period used to strand the
    devices for the whole day.

    The closing edge was recorded as spent before its command had been run, so the failure
    left nothing to retry: the next cycle saw no change, so no edge and no actuation, and
    the loop slept with the heaters still on until the window reopened. Nothing else covered
    it - the fail-safe applies `safe_state` rather than the `end_state` that just failed, and
    the supervisor only makes devices safe when a control dies or is stopped.
    """

    def test_the_devices_are_commanded_again_on_the_next_cycle(self, control, bridge):
        """The retry, and the whole point of the fix."""
        control.cycle(dt=60, moment=NIGHT, sleep=_never_sleep)
        assert bridge.energised()["far"] is True, "the control should have been heating"
        with faults.unreachable(bridge):
            control.cycle(dt=60, moment=DAY, sleep=_never_sleep)
        decision = control.cycle(dt=60, moment=DAY, sleep=_never_sleep)
        assert decision.edge == "closed", "the failed edge was not re-delivered, so nothing retries it"
        assert bridge.energised() == {"far": False, "near": False}

    def test_a_successful_close_is_not_repeated(self, control, bridge):
        """The converse, because a retry that never stops is its own defect: edge-triggering
        exists so a control does not re-command devices already in place every cycle."""
        control.cycle(dt=60, moment=NIGHT, sleep=_never_sleep)
        assert control.cycle(dt=60, moment=DAY, sleep=_never_sleep).edge == "closed"
        bridge.clear()
        assert control.cycle(dt=60, moment=DAY, sleep=_never_sleep).edge is None
        assert bridge.commanded() == []


class TestRecoveringFromAFailedCycle:
    """A transient failure must not cost the control its ability to respond.

    `_fail_safe` holds the controller, so the loop does not integrate an error it never acted
    on. Nothing released that hold: the gate had not closed, so no `opened` edge followed, so
    the `resume` on that branch never ran. The PID stayed in manual mode and simple-pid
    returns the last demand unchanged while it is there - measured at 642 whether the room
    was 5 degrees or 25, which is a heater stuck on and a control that has stopped being one.

    The existing coverage asserted the next cycle returned a decision rather than None, which
    is true of a wholly unresponsive loop.
    """

    def test_the_controller_is_automatic_again_on_the_next_cycle(self, control, bridge):
        control.cycle(dt=60, moment=NIGHT, sleep=_never_sleep)
        control._fail_safe(SourceConnectionError("a transient failure"))
        assert control.controller.pid.auto_mode is False, "the fail-safe should have held it"
        control.cycle(dt=60, moment=NIGHT, sleep=_never_sleep)
        assert control.controller.pid.auto_mode is True, "nothing ever let go of the hold"

    def test_the_demand_responds_to_the_room_again(self, control, influx, bridge):
        """The property the mode is only a proxy for: a held loop answers the same whatever
        it is told, so asserting on the mode alone would miss a different way of freezing."""
        control.cycle(dt=60, moment=NIGHT, sleep=_never_sleep)
        control._fail_safe(SourceConnectionError("a transient failure"))

        def demand_at(temperature):
            """Run one cycle with the room at that temperature and return what was commanded.

            Args:
                temperature (float): the conservatory temperature to report

            Returns:
                list: the device states commanded during the cycle
            """
            influx.write_reading("temperature_conservatory", temperature)
            bridge.clear()
            control.cycle(dt=60, moment=NIGHT, sleep=_never_sleep)
            return bridge.commanded()

        cold = demand_at(5.0)
        warm = demand_at(25.0)
        assert cold != warm, f"the loop answered the same for 5 and 25 degrees: {cold} then {warm}"

    def test_an_ordinary_cycle_is_unaffected(self, control, bridge):
        """`set_auto_mode(True)` only resets when the mode actually changes, which is what
        lets the cycle call it unconditionally. A loop already running must not be reset
        every cycle - that would discard the integral continuously and never converge."""
        control.cycle(dt=60, moment=NIGHT, sleep=_never_sleep)
        integral = control.controller.pid.components[1]
        control.cycle(dt=60, moment=NIGHT, sleep=_never_sleep)
        assert control.controller.pid.components[1] != integral, "the integral stopped moving, so it is being reset"


class TestADeviceTheBridgeDoesNotHave:
    """The name came from a stored document, so no retry fixes it.

    `mcp_set_device_state` raises `ToolParamError` for a device it cannot resolve, which is
    right when a model asked - the model can pick another. Here it escaped the child's own
    handler, which catches `ConfigError`, so the control died with a traceback and the
    supervisor restarted it with backoff for ever against a name that will never resolve.
    """

    @pytest.fixture
    def misnamed(self, state_directory):
        """Write a control naming a device the stub bridge does not have.

        Returns:
            Installation: the installation holding it
        """
        document = conservatory()
        document["devices"] = {"far": {"source": "hue", "device": "no-such-light"}}
        document["output"]["stages"] = [
            {"level": 0, "set": {"far": False}},
            {"level": 1500, "set": {"far": True}},
        ]
        state_directory.write_control(document)
        return state_directory

    def test_it_is_a_config_error_the_child_can_report(self, misnamed, bridge, influx):
        control = ControlProcess("conservatory", settings_file=misnamed.settings_file)
        try:
            with pytest.raises(ConfigError):
                control.cycle(dt=60, moment=NIGHT, sleep=_never_sleep)
        finally:
            control.guard.close()
            control.close()

    def test_the_message_names_the_control_s_own_key_and_what_the_bridge_has(self, misnamed, bridge, influx):
        """The document is what has to be edited, and the handler only knows the bridge's
        name for the device - so both halves are needed to act on it."""
        control = ControlProcess("conservatory", settings_file=misnamed.settings_file)
        try:
            with pytest.raises(ConfigError) as raised:
                control.cycle(dt=60, moment=NIGHT, sleep=_never_sleep)
        finally:
            control.guard.close()
            control.close()
        assert "'far'" in str(raised.value), "the control's own device key is missing"
        assert "no-such-light" in str(raised.value)
        assert "available devices" in str(raised.value), "the bridge's own list is what makes it actionable"

    def test_the_original_is_kept_as_the_cause(self, misnamed, bridge, influx):
        """Wrapping must not discard what was raised."""
        control = ControlProcess("conservatory", settings_file=misnamed.settings_file)
        try:
            with pytest.raises(ConfigError) as raised:
                control.cycle(dt=60, moment=NIGHT, sleep=_never_sleep)
        finally:
            control.guard.close()
            control.close()
        assert isinstance(raised.value.__cause__, ToolParamError)


class TestANonFiniteReadingIsRefusedWhereItHasAName:
    """The other half of the nan defence, at the layer that knows which input it was.

    `gather`'s docstring used to say the controller checked finiteness "because that is where
    a nan does its damage". It is not where a nan does its damage: a nan reaching
    `max(target, dew + 5)` comes out finite, so the check at the far end sees nothing wrong.
    Refused here too, where the input has a name to report it by.
    """

    @staticmethod
    def _gathering(value, installation, monkeypatch):
        """Run gather with one input reading `value`.

        Args:
            value (float): what the reading holds
            installation (Installation): the installation
            monkeypatch (pytest.MonkeyPatch): to stub the read

        Returns:
            dict: the bindings
        """
        from types import SimpleNamespace

        from tests.harness.installation import conservatory

        document = conservatory()
        document["inputs"] = {"inside": {"source": "hue", "field": "temperature_conservatory"}}
        document["parameters"] = {"target": 18.0}
        monkeypatch.setattr(
            "johomu.control_process.read_input",
            lambda *a, **k: SimpleNamespace(value=value, timestamp=0.0, age=0.0, live=False),
        )
        monkeypatch.setattr("johomu.control_process.input_max_age", lambda *a, **k: 900.0)
        return gather(document, installation.settings, None, settings_file=installation.settings_file)

    @pytest.mark.parametrize("value", [float("nan"), float("inf"), float("-inf")])
    def test_it_fails_the_cycle_rather_than_reaching_the_rules(self, value, installation, monkeypatch):
        with pytest.raises(RuleEvaluationError) as raised:
            self._gathering(value, installation, monkeypatch)
        assert "inside" in str(raised.value), "the message must name the input"

    def test_a_number_still_arrives(self, installation, monkeypatch):
        assert self._gathering(16.5, installation, monkeypatch)["inside"] == 16.5

    def test_it_is_this_cycle_and_not_this_control(self, installation, monkeypatch):
        """RuleEvaluationError rather than ConfigError: a bad point is not a bad document,
        and the next point written may be fine. The loop catches this one and fails safe."""
        with pytest.raises(RuleEvaluationError):
            self._gathering(float("nan"), installation, monkeypatch)


class TestWhatRunControlAssertsBeforeItsFirstCycle:
    """Driving `run_control` itself, which nothing did - every test of it patched it out.

    That gap is why this matters: `Gate.starting_state` can be entirely correct and simply
    never be called, and the whole suite stays green. Removing the call from `run_control`
    was caught by no test until this one.
    """

    @staticmethod
    def _store(installation, safe_state, period):
        """Write a single-heater control and return its name.

        Args:
            installation (Installation): the installation to write into
            safe_state (str): the control's acting.safe_state
            period (dict or None): its acting.period, or None for no window

        Returns:
            str: the control's name
        """
        from tests.harness.installation import conservatory

        document = conservatory(name="pump")
        document["acting"] = {"safe_state": safe_state}
        if period is not None:
            document["acting"]["period"] = period
        document["devices"] = {"pump": {"source": "hue", "device": "far"}}
        document["output"] = dict(
            document["output"],
            cycle_seconds=1,
            min_transition_seconds=1,
            stages=[{"level": 0, "set": {"pump": False}}, {"level": 1500, "set": {"pump": True}}],
        )
        document["output"].pop("max_level", None)
        installation.write_control(document, name="pump")
        return "pump"

    def _first_and_last(self, state_directory, safe_state, period):
        """Run a control for no cycles and return what it commanded, first and last.

        Args:
            state_directory (Installation): the installation
            safe_state (str): the control's acting.safe_state
            period (dict or None): its acting.period

        Returns:
            tuple: (the first commanded on-state, the last)
        """
        name = self._store(state_directory, safe_state, period)
        state_directory.bridge.clear()
        run_control(name, settings_file=state_directory.settings_file, cycles=0, sleep=lambda _seconds: None)
        commands = state_directory.bridge.commanded("far")
        assert commands, "the control commanded nothing at all"
        return commands[0].state.get("on"), commands[-1].state.get("on")

    @staticmethod
    def _window(starts_in_hours, ends_in_hours):
        """Return an active period placed relative to now in the control's zone.

        Fixed windows such as 00:00-23:59 are outside "now" for the minute either side of
        midnight, so a suite run then failed. A window built around the moment the test runs
        holds whatever the clock says, and one that wraps midnight is a valid window.

        Args:
            starts_in_hours (int): hours from now to the window's start, negative for past
            ends_in_hours (int): hours from now to its end

        Returns:
            dict: the acting.period
        """
        from zoneinfo import ZoneInfo

        now = datetime.datetime.now(ZoneInfo("Europe/London"))

        def at(hours):
            return (now + datetime.timedelta(hours=hours)).strftime("%H:%M")

        return {"from": at(starts_in_hours), "to": at(ends_in_hours), "end_state": "unenergised"}

    def test_outside_its_window_it_starts_in_the_end_state(self, state_directory, bridge):
        """The defect: a pump with `safe_state: energised` restarted outside its window used
        to run in its failure state through normal scheduled downtime."""
        first, _last = self._first_and_last(state_directory, "energised", self._window(2, 4))
        assert first is False, "it started in its safe state rather than its end state"

    def test_inside_its_window_it_starts_in_the_safe_state(self, state_directory, bridge):
        first, _last = self._first_and_last(state_directory, "energised", self._window(-2, 2))
        assert first is True, "it started in its end state while inside its window"

    def test_with_no_window_the_safe_state_is_the_only_answer(self, state_directory, bridge):
        first, _last = self._first_and_last(state_directory, "energised", None)
        assert first is True

    def test_and_the_exit_half_still_applies_the_safe_state(self, state_directory, bridge):
        """Whatever the clock said on the way in. A process that is ending leaves nothing
        supervising the devices, which is what a safe state is for."""
        first, last = self._first_and_last(state_directory, "energised", self._window(2, 4))
        assert (first, last) == (False, True)


class TestCommandingADeviceSetToAValue:
    """The value travels on the parameter's own keyword, not on `on`."""

    @staticmethod
    def _document(parameter="brightness_pct"):
        """Return a control owning one driven device.

        Args:
            parameter (str): the parameter it is driven by

        Returns:
            dict: the control document
        """
        from tests.harness.installation import conservatory

        document = conservatory(name="lamp")
        document["devices"] = {"lamp": {"source": "hue", "device": "far", "parameter": parameter}}
        return document

    def test_a_value_reaches_the_far_end_on_its_own_keyword(self, installation, monkeypatch):
        seen = []
        monkeypatch.setattr(
            "johomu.philipshue.Hue.mcp_set_device_state",
            lambda self, device, **kwargs: seen.append((device, kwargs)),
        )
        command_devices("lamp", self._document(), {"lamp": 40}, installation.settings_file, enabled=EVERY_SOURCE)
        assert seen == [("far", {"brightness_pct": 40})]

    def test_zero_is_an_explicit_off_rather_than_the_dimmest_setting(self, installation, monkeypatch):
        """Which is what makes `unenergised` mean the same thing to both kinds of device."""
        seen = []
        monkeypatch.setattr(
            "johomu.philipshue.Hue.mcp_set_device_state",
            lambda self, device, **kwargs: seen.append((device, kwargs)),
        )
        command_devices("lamp", self._document(), {"lamp": 0}, installation.settings_file, enabled=EVERY_SOURCE)
        assert seen == [("far", {"on": False})]

    def test_a_switched_device_is_unchanged(self, installation, monkeypatch):
        seen = []
        monkeypatch.setattr(
            "johomu.philipshue.Hue.mcp_set_device_state",
            lambda self, device, **kwargs: seen.append((device, kwargs)),
        )
        document = self._document()
        document["devices"]["lamp"].pop("parameter")
        command_devices("lamp", document, {"lamp": True}, installation.settings_file, enabled=EVERY_SOURCE)
        assert seen == [("far", {"on": True})]

    def test_the_value_is_what_gets_recorded(self, installation, monkeypatch):
        from johomu.transitions import TransitionLog

        monkeypatch.setattr("johomu.philipshue.Hue.mcp_set_device_state", lambda self, device, **kwargs: None)
        command_devices("lamp", self._document(), {"lamp": 40}, installation.settings_file, enabled=EVERY_SOURCE)
        assert TransitionLog("lamp", installation.settings_file).states() == {"lamp": 40}


class TestAControlResumesItsLoopOnStart:
    """The wiring, which is the half that can be right and never reached. `Controller.resume_from`
    and `TransitionLog.loop_state` both have their own tests; neither says the control calls them.
    """

    @staticmethod
    def _store(installation):
        """Write a slow lamp control and return its name.

        Args:
            installation (Installation): the installation to write into

        Returns:
            str: the control's name
        """
        from tests.harness.bridge import bulb
        from tests.harness.installation import conservatory
        from johomu.controls import save_control

        installation.bridge.lights["9"] = bulb("office-lamp")
        document = conservatory(name="lamp")
        document["acting"].pop("period", None)
        document["acting"].pop("when", None)
        document["parameters"] = {"target": 1000}
        document["inputs"] = {"lux": {"source": "hue", "field": "L", "max_age": 60}}
        document["controls"] = "lux"
        document["pid"] = {"setpoint": "target", "kp": 0.05, "ki": 0.0007, "kd": 0}
        document["devices"] = {"lamp": {"source": "hue", "device": "office-lamp", "parameter": "brightness_pct"}}
        document["output"] = {
            "cycle_seconds": 60,
            "min_transition_seconds": 15,
            "stages": [{"level": 0, "set": {"lamp": 0}}, {"level": 100, "set": {"lamp": 100}}],
        }
        save_control("lamp", document, installation.settings_file)
        return "lamp"

    @staticmethod
    def _spend(control, cycles):
        """Step a control and store what it learned, as a running loop does.

        Args:
            control (ControlProcess): the control
            cycles (int): how many cycles to run

        Returns:
            list: the brightness commanded each cycle
        """
        seen = []
        # As the cycle does: a restored loop comes back held, and stepping it before it is
        # released is a caller fault the controller now names.
        control.controller.resume()
        for _ in range(cycles):
            plan = control.controller.step({"lux": 300.0, "target": 1000}, dt=60)
            seen.append(plan[0].stage.states["lamp"])
            control.transitions.record_loop(control.controller.capture(), control.controller.fingerprint)
        return seen

    def test_the_second_run_starts_where_the_first_left_off(self, state_directory, bridge, caplog):
        from johomu.control_process import ControlProcess

        name = self._store(state_directory)
        first = ControlProcess(name, settings_file=state_directory.settings_file)
        try:
            climb = self._spend(first, 5)
        finally:
            first.guard.stop("done")
            first.close()
        with caplog.at_level(logging.INFO):
            second = ControlProcess(name, settings_file=state_directory.settings_file)
        try:
            resumed = self._spend(second, 5)
        finally:
            second.guard.stop("done")
            second.close()
        assert climb[0] < climb[-1], "the first run did not have to climb, so this proves nothing"
        assert resumed[0] == pytest.approx(climb[-1], abs=1), "the second run started from nothing"
        assert "resumed the loop" in caplog.text

    def test_an_edited_document_starts_afresh(self, state_directory, bridge, caplog):
        """The commonest restart there is, and the one where the memory means something else:
        an integral is in the output's units."""
        from johomu.control_process import ControlProcess
        from johomu.controls import load_control, save_control

        name = self._store(state_directory)
        first = ControlProcess(name, settings_file=state_directory.settings_file)
        try:
            self._spend(first, 5)
        finally:
            first.guard.stop("done")
            first.close()
        document = load_control(name, state_directory.settings_file)
        document["pid"]["kp"] = 0.2
        save_control(name, document, state_directory.settings_file)
        with caplog.at_level(logging.INFO):
            second = ControlProcess(name, settings_file=state_directory.settings_file)
        try:
            assert "resumed the loop" not in caplog.text
        finally:
            second.guard.stop("done")
            second.close()

    def test_a_control_that_has_never_run_starts_afresh_quietly(self, state_directory, bridge, caplog):
        from johomu.control_process import ControlProcess

        name = self._store(state_directory)
        with caplog.at_level(logging.INFO):
            control = ControlProcess(name, settings_file=state_directory.settings_file)
        try:
            assert "resumed the loop" not in caplog.text
        finally:
            control.guard.stop("done")
            control.close()


class TestAStateLeftOverFromAnOlderDocument:
    """The transition log outlives a document edit, so it can describe a device that no
    longer exists in the shape it records.

    A device changed from on/off to a driven parameter keeps a `true` or `false` in the log.
    While its minimum has not elapsed the loop pins it to that stored value, which used to
    send `brightness_pct=True`: the Hue handler refuses it as a caller mistake, and
    `command_devices` turns that into the ConfigError that stops a control for good. A
    control halted by its own history with a perfectly valid document, and no retry fixes it.
    """

    @staticmethod
    def _store_driven(installation, parameter, top):
        """Write a lamp control driven by one parameter.

        Args:
            installation (Installation): the state directory to write into
            parameter (str): the device parameter
            top (float): what the top rung sets it to

        Returns:
            dict: the stored document
        """
        from johomu.controls import save_control

        document = conservatory(name="lamp")
        document["acting"].pop("period", None)
        document["acting"].pop("when", None)
        document["parameters"] = {"target": 1000}
        document["inputs"] = {"lux": {"source": "hue", "field": "L", "max_age": 60}}
        document["controls"] = "lux"
        document["pid"] = {"setpoint": "target", "kp": 0.05, "ki": 0.0007, "kd": 0}
        document["devices"] = {"lamp": {"source": "hue", "device": "office-lamp", "parameter": parameter}}
        document["output"] = {
            "cycle_seconds": 60,
            "min_transition_seconds": 600,
            "stages": [{"level": 0, "set": {"lamp": 0}}, {"level": 100, "set": {"lamp": top}}],
        }
        save_control("lamp", document, installation.settings_file)
        return document

    def test_a_value_past_its_parameter_s_scale_is_clamped_and_said(self, state_directory, bridge, influx, caplog):
        """Validation refuses a percentage past 100 while the caller is still listening. This
        is the path where one arrives anyway, and at that moment the choice is a light at its
        brightest or a control that stops for good.

        WARNING, because the device did something and it was not quite what was asked.
        """
        from tests.harness.bridge import bulb

        bridge.lights["9"] = bulb("office-lamp")
        document = self._store_driven(state_directory, "brightness_pct", 100)
        with caplog.at_level(logging.WARNING):
            command_devices("lamp", document, {"lamp": 150}, state_directory.settings_file, enabled=EVERY_SOURCE)
        commanded = bridge.commanded("office-lamp")
        assert commanded, "nothing was commanded"
        # 254 is the bridge's own full scale, which is what 100 percent maps onto.
        assert commanded[-1].state["bri"] == 254, commanded[-1].state
        assert "tops out" in caplog.text and "150" in caplog.text, caplog.text

    def test_a_value_within_the_scale_is_left_alone(self, state_directory, bridge, influx, caplog):
        """The other side, or the clamp could be rewriting every command it sees."""
        from tests.harness.bridge import bulb

        bridge.lights["9"] = bulb("office-lamp")
        document = self._store_driven(state_directory, "brightness_pct", 100)
        with caplog.at_level(logging.WARNING):
            command_devices("lamp", document, {"lamp": 40}, state_directory.settings_file, enabled=EVERY_SOURCE)
        assert "tops out" not in caplog.text, caplog.text

    def test_a_number_from_a_different_parameter_is_not_pinned_either(self, state_directory, bridge, influx):
        """The same fault with a number instead of a boolean, and the worse of the two.

        A device moved from `color_temp_k` to `brightness_pct` leaves 2700 in the log, which
        arrives as a brightness and is refused. Going the other way leaves 80, which is a
        legal colour temperature, gets clamped, and is silently wrong - so the test cannot be
        "is it a number" but "is it on the scale this device is on now".
        """
        from tests.harness.bridge import bulb
        from johomu.transitions import TransitionLog

        bridge.lights["9"] = bulb("office-lamp")
        self._store_driven(state_directory, "brightness_pct", 100)
        # What the previous, colour-temperature, version of this document left behind.
        record_command(
            TransitionLog("lamp", state_directory.settings_file),
            {"devices": {"lamp": {"source": "hue", "device": "office-lamp", "parameter": "color_temp_k"}}},
            {"lamp": 2700},
        )

        control = ControlProcess("lamp", settings_file=state_directory.settings_file)
        try:
            influx.write_reading("L", 300.0)
            control.cycle(dt=60, moment=NIGHT, sleep=_never_sleep)
        finally:
            control.guard.close()
            control.close()
        commanded = [command.state for command in bridge.commanded("office-lamp")]
        assert commanded, "the lamp was never commanded at all, so this proves nothing"
        assert all("bri" in state for state in commanded), commanded

    def test_a_state_sent_to_another_actuator_is_not_pinned(self, state_directory, bridge, influx):
        """A control key is a name in a document, and what it points at can be changed
        underneath it. The recorded state belongs to whatever was there at the time, so
        pinning it commands the new actuator a value it has never been given - and under
        `leave_unchanged` it would suppress that actuator's first command entirely."""
        from tests.harness.bridge import bulb
        from johomu.transitions import TransitionLog

        bridge.lights["9"] = bulb("office-lamp")
        self._store_driven(state_directory, "brightness_pct", 100)
        # The same key, the same scale, a different bulb.
        record_command(
            TransitionLog("lamp", state_directory.settings_file),
            {"devices": {"lamp": {"source": "hue", "device": "a-different-lamp", "parameter": "brightness_pct"}}},
            {"lamp": 35},
        )
        control = ControlProcess("lamp", settings_file=state_directory.settings_file)
        try:
            # The same call `_spend_window` makes, identities and all: the question moved
            # there so that switched and driven devices are judged by one rule, and asking it
            # without them is asking a question the loop no longer asks.
            declared = control.document["devices"]
            held = control.transitions.frozen(
                control.controller.min_transition_for,
                ("lamp",),
                identities={name: device_identity(spec) for name, spec in declared.items()},
            )
        finally:
            control.guard.close()
            control.close()
        assert held == frozenset(), "a state recorded against another bulb still held the new one"

    def test_a_value_on_the_same_parameter_is_still_pinned(self, state_directory, bridge, influx):
        """The other side: the minimum must still hold a device that has not changed shape, or
        this would have turned `min_transition_seconds` off for every driven device."""
        from tests.harness.bridge import bulb
        from johomu.transitions import TransitionLog

        bridge.lights["9"] = bulb("office-lamp")
        document = self._store_driven(state_directory, "brightness_pct", 100)
        log = TransitionLog("lamp", state_directory.settings_file)
        record_command(log, document, {"lamp": 35})

        control = ControlProcess("lamp", settings_file=state_directory.settings_file)
        try:
            held = control.transitions.frozen(control.controller.min_transition_for, ("lamp",))
            assert held == frozenset({"lamp"}), "a 600s minimum did not hold a lamp moved a moment ago"
            control.controller.resume()
            plan = control._hold(
                control.controller.step({"lux": 300.0, "target": 1000}, dt=60),
                held & set(control.controller.driven),
            )
        finally:
            control.guard.close()
            control.close()
        assert {dwell.stage.states["lamp"] for dwell in plan} == {35}

    def test_a_boolean_is_not_pinned_onto_a_device_that_now_takes_a_value(self, state_directory, bridge, influx):
        from tests.harness.bridge import bulb
        from johomu.controls import save_control
        from johomu.transitions import TransitionLog

        bridge.lights["9"] = bulb("office-lamp")
        document = conservatory(name="lamp")
        document["acting"].pop("period", None)
        document["acting"].pop("when", None)
        document["parameters"] = {"target": 1000}
        document["inputs"] = {"lux": {"source": "hue", "field": "L", "max_age": 60}}
        document["controls"] = "lux"
        document["pid"] = {"setpoint": "target", "kp": 0.05, "ki": 0.0007, "kd": 0}
        document["devices"] = {"lamp": {"source": "hue", "device": "office-lamp", "parameter": "brightness_pct"}}
        document["output"] = {
            "cycle_seconds": 60,
            "min_transition_seconds": 600,
            "stages": [{"level": 0, "set": {"lamp": 0}}, {"level": 100, "set": {"lamp": 100}}],
        }
        save_control("lamp", document, state_directory.settings_file)
        # What the previous, switched, version of this document left behind. A long minimum so
        # the device is certainly still inside it, which is when the pinning happens at all.
        TransitionLog("lamp", state_directory.settings_file).record({"lamp": False}, forced=False)

        control = ControlProcess("lamp", settings_file=state_directory.settings_file)
        try:
            influx.write_reading("L", 300.0)
            control.cycle(dt=60, moment=NIGHT, sleep=_never_sleep)
        finally:
            control.guard.close()
            control.close()
        # The cycle completing at all is half the claim: under the fault it raised ConfigError
        # out of `cycle`, which catches only a failed read.
        commanded = [command.state for command in bridge.commanded("office-lamp")]
        assert commanded, "the lamp was never commanded at all, so this proves nothing"
        # `bri`, the brightness the plan asked for. Asserted rather than the absence of a
        # boolean, because the CLIP wire format carries `on` alongside `bri` and that one is
        # a boolean by rights - the first version of this test read the protocol and called
        # it the bug.
        assert all("bri" in state for state in commanded), commanded


class TestADisabledSource:
    """A source left out of ``sources:`` is switched off, even with its section in place."""

    def test_a_device_on_it_is_refused_before_a_handler_is_built(self, installation, monkeypatch):
        built = []
        monkeypatch.setattr("johomu.inputs.get_class", lambda *args, **kwargs: built.append(args))
        with pytest.raises(ConfigError, match=r"source 'hue' is disabled: it is not in the 'sources:' list"):
            command_devices(
                "conservatory",
                conservatory(),
                {"far": True},
                installation.settings_file,
                enabled=frozenset({"openmeteo"}),
            )
        assert built == []

    def test_a_process_started_with_it_disabled_refuses_to_start(self, state_directory, bridge):
        """Refused before the start-up safe state, so the disabled bridge is never asked."""
        state_directory.write_control(conservatory())
        state_directory.set_sources("openmeteo", "carbonintensity")
        bridge.clear()
        with pytest.raises(ConfigError, match="source 'hue' is disabled"):
            ControlProcess("conservatory", settings_file=state_directory.settings_file)
        assert bridge.commanded() == []

    def test_a_stopping_process_keeps_the_sources_it_started_with(self, control, state_directory, bridge):
        """The restart that disables a source: the process on its way out reads the edited
        file, and must still turn off what it had switched on, because the one coming up
        will refuse the control and nothing else would."""
        state_directory.set_sources("openmeteo", "carbonintensity")
        for device in ("far", "near"):
            bridge.lights[bridge.id_of(device)]["state"]["on"] = True
        bridge.clear()
        control.guard.stop("the control is stopping")
        assert sorted(command.name for command in bridge.commanded()) == ["far", "near"]
        assert not any(bridge.energised()[device] for device in ("far", "near"))

    def test_a_credential_rotated_in_the_source_s_section_reaches_a_running_control(
        self, control, state_directory, bridge
    ):
        """Only which sources are enabled is fixed at start. A bridge user replaced in the
        settings must reach the next command, or rotating one would silently cut a running
        control off from its devices until somebody restarted it."""
        bridge.user = "rotated-user"
        state_directory.set_settings("hue", user="rotated-user")
        bridge.clear()
        control.guard.stop("the control is stopping")
        assert sorted(command.name for command in bridge.commanded()) == ["far", "near"]

    def test_a_running_control_s_inputs_keep_the_sources_it_started_with(self, control, state_directory, bridge):
        """Inputs as well as devices. Reads take the settings the process loaded at start, so a
        source disabled in the file since reaches the next cycle only through a restart - the
        rule that also lets the process make its devices safe on the way out of one."""
        state_directory.set_sources("openmeteo", "carbonintensity")
        control.cycle(dt=60, moment=NIGHT, sleep=_never_sleep)
        assert any(state for state in bridge.energised().values()), "the cycle read nothing and did not heat"


@pytest.fixture
def recorded(state_directory):
    """Yield the example conservatory with its history recorded, and no active period.

    No period, so every cycle is one the record covers unless a test gates it off; the
    period's own edges are exercised by `recorded_overnight`.

    Yields:
        ControlProcess: the control, closed afterwards
    """
    installation = state_directory
    installation.set_settings("controls", db="control_db")
    document = conservatory()
    document["acting"].pop("period")
    installation.write_control(document)
    process = ControlProcess("conservatory", settings_file=installation.settings_file)
    try:
        yield process
    finally:
        process.guard.close()
        process.close()


@pytest.fixture
def recorded_overnight(state_directory):
    """Yield the example conservatory, active period and all, with its history recorded.

    Yields:
        ControlProcess: the control, closed afterwards
    """
    installation = state_directory
    installation.set_settings("controls", db="control_db")
    installation.write_control(conservatory())
    process = ControlProcess("conservatory", settings_file=installation.settings_file)
    try:
        yield process
    finally:
        process.guard.close()
        process.close()


def _recorded_points(influx):
    """Return every point written to the ``control`` measurement, as its lines.

    Args:
        influx (StubInflux): the database the control wrote to

    Returns:
        list: one line-protocol string per point
    """
    lines = []
    for body in influx.writes:
        text = body.decode() if isinstance(body, bytes) else body
        lines.extend(line for line in text.splitlines() if line.startswith("control,"))
    return lines


def _fields(line):
    """Return a line-protocol point's fields, values left as written.

    Args:
        line (str): one point

    Returns:
        dict: field key to its written value
    """
    _series, fields, _stamp = line.rsplit(" ", 2)
    return dict(pair.split("=", 1) for pair in fields.split(","))


class TestTheRecordOfEachCycle:
    """One point per cycle the loop runs, carrying what a tuning argument is had in.

    Checked against what the stub InfluxDB received, which the control does not write, and
    against the controller's own terms rather than against numbers worked out here.
    """

    def test_a_cycle_that_runs_writes_one_point_with_every_term(self, recorded, influx):
        recorded.cycle(dt=60, moment=NIGHT, sleep=_never_sleep)
        (point,) = _recorded_points(influx)
        assert point.startswith("control,control=conservatory ")
        fields = _fields(point)
        assert set(fields) == {
            "input",
            "setpoint",
            "demand",
            "p",
            "i",
            "d",
            "kp",
            "ki",
            "kd",
            "delivered",
            "state",
        }
        assert fields["state"] == '"active"'
        terms = recorded.controller.last_step
        assert float(fields["demand"]) == pytest.approx(terms.demand)
        assert float(fields["i"]) == pytest.approx(terms.i)
        assert (float(fields["kp"]), float(fields["ki"])) == (200.0, 0.5)

    def test_it_is_stamped_with_the_cycle_s_start(self, recorded, influx):
        recorded.cycle(dt=60, moment=NIGHT, sleep=_never_sleep)
        (point,) = _recorded_points(influx)
        assert point.rsplit(" ", 1)[1] == str(int(NIGHT.timestamp()))

    def test_delivered_is_what_the_plan_commanded_not_what_was_asked(self, recorded, influx, bridge):
        """The first cycle asks for 460. Splitting a 60s window between 0 and 750 for that
        leaves 23s at 0, under the 30s minimum, so the window collapses onto 750 - and the
        record says 750 was delivered against a demand of 460. That gap is what the field is
        for: without it the history shows a loop asking for less than it got, and no reason."""
        recorded.cycle(dt=60, moment=NIGHT, sleep=_never_sleep)
        fields = _fields(_recorded_points(influx)[0])
        assert float(fields["demand"]) == pytest.approx(460.0)
        assert float(fields["delivered"]) == pytest.approx(750.0)
        assert bridge.energised() == {"far": True, "near": False}

    def test_every_cycle_writes_its_own_point(self, recorded, influx):
        for _ in range(3):
            recorded.cycle(dt=60, moment=NIGHT, sleep=_never_sleep)
        assert len(_recorded_points(influx)) == 3

    def test_a_fail_safe_cycle_writes_its_state_and_nothing_else(self, recorded, influx):
        """Recorded because it explains a dip in the history that would otherwise read as the
        loop misbehaving; and with no terms, because none were computed."""
        recorded.gate._enable_when = _unevaluable_rule()
        assert recorded.cycle(dt=60, moment=NIGHT, sleep=_never_sleep) is None
        (point,) = _recorded_points(influx)
        assert _fields(point) == {"state": '"fail_safe"'}

    def test_an_unreadable_input_is_a_fail_safe_point_too(self, recorded, influx, bridge):
        recorded.cycle(dt=60, moment=NIGHT, sleep=_never_sleep)
        influx.age_reading("conservatory_temperature", 86400)
        with faults.frozen(influx), faults.unreachable(bridge):
            assert recorded.cycle(dt=60, moment=NIGHT, sleep=_never_sleep) is None
        assert [_fields(point)["state"] for point in _recorded_points(influx)] == ['"active"', '"fail_safe"']


def _device_points(influx):
    """Return every point written to the ``control_device`` measurement, by device.

    Args:
        influx (StubInflux): the database the control wrote to

    Returns:
        list: ``(device, fields)`` per point, in the order written
    """
    points = []
    for body in influx.writes:
        text = body.decode() if isinstance(body, bytes) else body
        for line in text.splitlines():
            if line.startswith("control_device,"):
                tags = dict(pair.split("=", 1) for pair in line.rsplit(" ", 2)[0].split(",")[1:])
                points.append((tags["device"], _fields(line)))
    return points


class TestTheRecordOfEachDevice:
    """One point per device per cycle, for tuning the ladder: which device did the work, how
    often each changed, and whether its minimum kept it where it was."""

    def test_each_device_says_what_it_was_commanded(self, recorded, influx, bridge):
        """The first cycle collapses onto 750, the far heater alone, for the whole window."""
        recorded.cycle(dt=60, moment=NIGHT, sleep=_never_sleep)
        points = dict(_device_points(influx))
        assert set(points) == {"far", "near"}
        assert float(points["far"]["on_seconds"]) == pytest.approx(float(points["far"]["seconds"]))
        assert float(points["near"]["on_seconds"]) == 0.0
        assert points["far"]["changes"] == "1", "never commanded before, so its first command is a change"
        assert (points["far"]["held"], points["near"]["held"]) == ("false", "false")
        assert bridge.energised() == {"far": True, "near": False}

    def test_a_device_its_minimum_kept_still_is_held(self, recorded, influx):
        """The second cycle comes at once, inside both heaters' 30s minimum."""
        recorded.cycle(dt=60, moment=NIGHT, sleep=_never_sleep)
        recorded.cycle(dt=60, moment=NIGHT, sleep=_never_sleep)
        second = dict(_device_points(influx)[2:])
        assert (second["far"]["held"], second["near"]["held"]) == ("true", "true")
        assert (second["far"]["changes"], second["near"]["changes"]) == ("0", "0")

    def test_a_frozen_device_the_ladder_could_not_keep_still_is_held_and_moved(self, recorded, influx):
        """Near on and far off is a combination no rung describes, so there is no keeping them
        where they are: the whole ladder is used and both move. Held says the minimum was
        running, and the changes beside it say it was overridden - which is what an agent
        tuning the ladder needs to see, rather than a cycle that looks unconstrained."""
        record_command(recorded.transitions, recorded.document, {"far": False, "near": True})
        frozen = recorded.transitions.frozen(recorded.controller.min_transition_for, ("far", "near"))
        assert frozen == {"far", "near"}, "the case this exists for has changed shape"
        recorded.cycle(dt=60, moment=NIGHT, sleep=_never_sleep)
        points = dict(_device_points(influx))
        assert (points["far"]["changes"], points["near"]["changes"]) == ("1", "1")
        assert (points["far"]["held"], points["near"]["held"]) == ("true", "true")

    def test_they_share_the_cycle_s_timestamp(self, recorded, influx):
        """So a device's point and the loop's point for one cycle line up on one time axis."""
        recorded.cycle(dt=60, moment=NIGHT, sleep=_never_sleep)
        stamps = {line.rsplit(" ", 1)[1] for body in influx.writes for line in _text(body).splitlines()}
        assert stamps == {str(int(NIGHT.timestamp()))}

    def test_a_fail_safe_cycle_writes_none(self, recorded, influx):
        """The devices went to their safe state rather than to a plan, and the loop's own
        point says so."""
        recorded.gate._enable_when = _unevaluable_rule()
        recorded.cycle(dt=60, moment=NIGHT, sleep=_never_sleep)
        assert _device_points(influx) == []

    def test_a_disabled_control_writes_none(self, recorded, influx):
        recorded.gate.enabled = False
        recorded.cycle(dt=60, moment=NIGHT, sleep=_never_sleep)
        assert _device_points(influx) == []


def _text(body):
    return body.decode() if isinstance(body, bytes) else body


class TestNothingIsRecordedWhileOff:
    def test_outside_the_active_period_nothing_is_written(self, recorded_overnight, influx):
        recorded_overnight.cycle(dt=60, moment=DAY, sleep=_never_sleep)
        assert _recorded_points(influx) == []

    def test_the_cycle_the_window_closes_on_writes_nothing(self, recorded_overnight, influx):
        recorded_overnight.cycle(dt=60, moment=NIGHT, sleep=_never_sleep)
        recorded_overnight.cycle(dt=60, moment=DAY, sleep=_never_sleep)
        assert len(_recorded_points(influx)) == 1

    def test_nor_where_the_closing_command_itself_failed(self, recorded_overnight, influx, bridge):
        """That failure takes the fail-safe path, and it happens on the first cycle outside
        the window: a `fail_safe` point there would claim a cycle the record does not cover."""
        recorded_overnight.cycle(dt=60, moment=NIGHT, sleep=_never_sleep)
        with faults.unreachable(bridge):
            assert recorded_overnight.cycle(dt=60, moment=DAY, sleep=_never_sleep) is None
        assert len(_recorded_points(influx)) == 1

    def test_a_disabled_control_writes_nothing(self, recorded, influx):
        recorded.gate.enabled = False
        recorded.cycle(dt=60, moment=NIGHT, sleep=_never_sleep)
        assert _recorded_points(influx) == []

    def test_gated_off_by_acting_when_writes_nothing(self, recorded, influx):
        recorded.gate._enable_when = parse_rule("1 > 2")
        recorded.cycle(dt=60, moment=NIGHT, sleep=_never_sleep)
        assert _recorded_points(influx) == []


class TestWithNoRecordConfigured:
    def test_nothing_is_written(self, control, influx):
        control.cycle(dt=60, moment=NIGHT, sleep=_never_sleep)
        assert control.record is None
        assert _recorded_points(influx) == []


class TestARecordThatCannotBeWritten:
    """The history is for tuning, and the cycle is for the devices. Nothing about InfluxDB -
    down, refusing, or slow - reaches the cycle, and an outage is not said every cycle."""

    @pytest.fixture
    def refusing(self, recorded, monkeypatch):
        """Make every write fail while the control's reads still work.

        The writer's own session only, so the fault is the history's alone: a real outage
        fails the reads as well, and that is the fail-safe tested above.

        The refusal is `requests.exceptions.ConnectionError`, what requests raises for a
        refused connection. Checked against a real InfluxDB 1.8 paused mid-run, which failed
        the same path with `ReadTimeout` and delivered every spooled point once it resumed.

        Returns:
            callable: the patched post; set its ``down`` to False to let writes through
        """
        from johomu import writer

        current = writer.current()
        assert current is not None
        real = current._session.post

        class Refusal:
            down = True

            def __call__(self, url, data=None, **kwargs):
                if self.down:
                    raise requests.exceptions.ConnectionError("connection refused")
                return real(url, data=data, **kwargs)

        refuse = Refusal()
        monkeypatch.setattr(current._session, "post", refuse)
        return refuse

    def test_the_cycle_still_runs_and_commands_the_devices(self, recorded, refusing, bridge):
        decision = recorded.cycle(dt=60, moment=NIGHT, sleep=_never_sleep)
        assert decision is not None and decision.actuating
        assert any(bridge.energised().values())

    def test_the_outage_is_said_once(self, recorded, refusing, caplog):
        with caplog.at_level(logging.DEBUG):
            for _ in range(3):
                recorded.cycle(dt=60, moment=NIGHT, sleep=_never_sleep)
        levels = [r.levelno for r in caplog.records if "is not taking points" in r.getMessage()]
        assert levels and levels[0] == logging.ERROR
        assert logging.ERROR not in levels[1:], levels

    def test_the_points_arrive_once_it_recovers(self, recorded, refusing, influx):
        from johomu import writer

        for _ in range(2):
            recorded.cycle(dt=60, moment=NIGHT, sleep=_never_sleep)
        assert _recorded_points(influx) == []
        refusing.down = False
        current = writer.current()
        assert current is not None
        current.run_until_idle()
        assert len(_recorded_points(influx)) == 2


class TestASlowInfluxDBDoesNotDelayTheNextCycle:
    """The guarantee the writer exists for, with its real thread running: a control whose
    InfluxDB takes its whole timeout to answer a write starts its next cycle on time."""

    def test_the_cycle_does_not_wait_for_the_write(self, recorded, state_directory, monkeypatch):
        import threading
        import time

        from johomu import writer

        threaded = writer.configure("control-conservatory", recorded.settings, state_directory.settings_file)
        release = threading.Event()
        real = threaded._session.post

        def hanging(url, data=None, **kwargs):
            release.wait(10)
            return real(url, data=data, **kwargs)

        monkeypatch.setattr(threaded._session, "post", hanging)
        try:
            started = time.monotonic()
            recorded.cycle(dt=60, moment=NIGHT, sleep=_never_sleep)
            recorded.cycle(dt=60, moment=NIGHT, sleep=_never_sleep)
            assert time.monotonic() - started < 3, "a cycle waited on its InfluxDB write"
        finally:
            release.set()
            threaded.close(2)


class TestTheExitHandlersRunInTheRightOrder:
    def test_the_guard_s_handler_runs_before_the_writer_s(self, state_directory, monkeypatch):
        """Found in review. atexit runs handlers last-registered-first, and the writer used to be
        configured after the control was built - so its handler, which may spend seconds posting,
        ran before the guard's, which makes the devices safe. The guard's must be registered
        last."""
        import atexit

        registered = []
        real = atexit.register

        def recording(function, *args, **kwargs):
            registered.append(getattr(function, "__qualname__", repr(function)))
            return real(function, *args, **kwargs)

        monkeypatch.setattr(atexit, "register", recording)
        state_directory.write_control(conservatory())
        run_control("conservatory", settings_file=state_directory.settings_file, cycles=0, sleep=_never_sleep)
        writer_at = registered.index("InfluxWriter.close")
        guard_at = registered.index("DeviceGuard._at_exit")
        assert guard_at > writer_at, f"registered in the order {registered}"


class TestAControlWhoseDevicesCannotBeReachedAsItStarts:
    def test_it_raises_saying_it_has_not_started_and_still_stops(self, state_directory, monkeypatch):
        """A bridge down as the service starts is ordinary: the control says so and goes,
        rather than dying with a traceback, and its exit path still tries the safe state."""
        from johomu.control_process import StartingStateError
        from johomu.gating import DeviceGuard

        stopped = []
        real_stop = DeviceGuard.stop
        monkeypatch.setattr(
            DeviceGuard,
            "assert_starting_state",
            lambda self, state=None: (_ for _ in ()).throw(SourceConnectionError("bridge unreachable")),
        )
        monkeypatch.setattr(DeviceGuard, "stop", lambda self, reason: (stopped.append(reason), real_stop(self, reason)))
        state_directory.write_control(conservatory())
        with pytest.raises(StartingStateError) as raised:
            run_control("conservatory", settings_file=state_directory.settings_file, cycles=None, sleep=_never_sleep)
        assert str(raised.value) == "its devices could not be put in their starting state: bridge unreachable"
        assert stopped, "the exit path did not try the safe state"


class TestWhatStartingSays:
    def test_a_control_names_the_file_it_started_from(self, state_directory, caplog):
        """The file is what an operator edits, and a state directory that is not the one they
        expect is otherwise invisible until they go looking."""
        from johomu.controls import control_path

        state_directory.write_control(conservatory())
        with caplog.at_level(logging.INFO):
            run_control("conservatory", settings_file=state_directory.settings_file, cycles=0, sleep=_never_sleep)
        expected = control_path("conservatory", state_directory.settings_file)
        assert f"Control 'conservatory' started from {expected!r}" in caplog.text

    def test_its_writer_says_where_it_buffers(self, state_directory, caplog):
        """Its own spool, named for the control, in the installation's state directory."""
        import os

        state_directory.write_control(conservatory())
        with caplog.at_level(logging.INFO):
            run_control("conservatory", settings_file=state_directory.settings_file, cycles=0, sleep=_never_sleep)
        spool = os.path.join(state_directory.state_dir, "spool", "control-conservatory")
        assert f"InfluxDB points for control-conservatory are buffered on disk in {spool!r}" in caplog.text

    def test_its_lines_are_kept_in_a_recent_log_of_its_own(self, state_directory, caplog):
        """Named for the control, so an MCP client can read one control's lines by process."""
        from johomu import logs

        state_directory.write_control(conservatory())
        with caplog.at_level(logging.INFO):
            run_control("conservatory", settings_file=state_directory.settings_file, cycles=0, sleep=_never_sleep)
        logs.detach()
        read = logs.read_entries(logs.recent_log_dir(state_directory.settings_file), process="control-conservatory")
        assert any(entry.message.startswith("Control 'conservatory' started from ") for entry in read.entries)


class TestItSaysWhatTheLoopStartedFrom:
    """Which start a stretch of control used decides how its first hour goes, and is otherwise
    visible only as an `i` that did or did not begin at zero - so it is said once, by name."""

    def test_a_fresh_start_says_so_once(self, control, bridge, caplog):
        with caplog.at_level(logging.INFO):
            control.cycle(dt=60, moment=NIGHT, sleep=_never_sleep)
            control.cycle(dt=60, moment=NIGHT, sleep=_never_sleep)
        lines = [r.getMessage() for r in caplog.records if "had no integral to resume" in r.getMessage()]
        assert lines == ["Control 'conservatory' had no integral to resume, so it started from zero (integral 0)"]

    def test_a_configured_start_is_named(self, state_directory, bridge, caplog):
        document = conservatory()
        document["pid"]["starting_output"] = 600
        state_directory.write_control(document)
        process = ControlProcess("conservatory", settings_file=state_directory.settings_file)
        try:
            with caplog.at_level(logging.INFO):
                process.cycle(dt=60, moment=NIGHT, sleep=_never_sleep)
        finally:
            process.guard.close()
            process.close()
        assert "started from pid.starting_output (integral 600)" in caplog.text
        assert process.transitions.loop["started_from"] == "starting_output"


class TestAFallback:
    """An input with a `fallback` gives the rules that number instead of failing the cycle.

    A solar surplus and a car-charging signal rather than a temperature: the inputs a fallback
    is for are the ones that enable cheap running, where "unknown" has an obvious safe answer.
    """

    @staticmethod
    def _gathering(installation, monkeypatch, outcome, spec_extra=None, max_age=900.0):
        """Run gather with `surplus` reading as `outcome` - a value or an exception to raise.

        Returns:
            tuple: (bindings, the fallbacks gather reported)
        """
        from types import SimpleNamespace

        document = conservatory()
        document["inputs"] = {
            "inside": {"source": "hue", "field": "conservatory_temperature"},
            "surplus": {"source": "hue", "field": "solar_surplus", "fallback": 0, **(spec_extra or {})},
        }

        def read(session, settings, spec, **kwargs):
            if spec["field"] != "solar_surplus":
                return SimpleNamespace(value=16.0, timestamp=0.0, age=0.0, live=False)
            if isinstance(outcome, Exception):
                raise outcome
            return outcome

        monkeypatch.setattr("johomu.control_process.read_input", read)
        monkeypatch.setattr("johomu.control_process.input_max_age", lambda *a, **k: max_age)
        fallbacks = {}
        bindings = gather(
            document, installation.settings, None, settings_file=installation.settings_file, fallbacks=fallbacks
        )
        return bindings, fallbacks

    @pytest.mark.parametrize(
        "outcome, why",
        [
            (SourceConnectionError("no value available for 'solar_surplus': InfluxDB holds no point"), "no point"),
            (SourceConnectionError("no value available: the live read failed (bridge unreachable)"), "unreachable"),
            (SourceConnectionError("no difference available for 'solar_surplus'"), "difference"),
        ],
        ids=["no-point", "unreachable", "one-point-difference"],
    )
    def test_an_unreadable_input_takes_its_fallback(self, installation, monkeypatch, outcome, why):
        bindings, fallbacks = self._gathering(installation, monkeypatch, outcome)
        assert bindings["surplus"] == 0.0 and bindings["inside"] == 16.0
        assert fallbacks == {"surplus": outcome}

    def test_a_stale_input_takes_its_fallback(self, installation, monkeypatch):
        from types import SimpleNamespace

        stale = SimpleNamespace(value=2500.0, timestamp=0.0, age=7200.0, live=False)
        bindings, fallbacks = self._gathering(installation, monkeypatch, stale)
        assert bindings["surplus"] == 0.0
        assert "is 7200s old" in str(fallbacks["surplus"])

    def test_a_non_finite_input_takes_its_fallback(self, installation, monkeypatch):
        from types import SimpleNamespace

        bad = SimpleNamespace(value=float("nan"), timestamp=0.0, age=0.0, live=False)
        bindings, fallbacks = self._gathering(installation, monkeypatch, bad)
        assert bindings["surplus"] == 0.0 and "not a value a control can act on" in str(fallbacks["surplus"])

    def test_a_usable_reading_is_used_and_reports_nothing(self, installation, monkeypatch):
        from types import SimpleNamespace

        good = SimpleNamespace(value=1200.0, timestamp=0.0, age=10.0, live=False)
        bindings, fallbacks = self._gathering(installation, monkeypatch, good)
        assert bindings["surplus"] == 1200.0 and fallbacks == {}

    def test_a_configuration_fault_is_never_covered(self, installation, monkeypatch):
        """A misspelt field given a fallback would be hidden for ever."""
        with pytest.raises(ConfigError, match="unusable field"):
            self._gathering(installation, monkeypatch, ConfigError("control input names an unusable field"))

    def test_without_one_the_cycle_still_fails(self, installation, monkeypatch):
        document = conservatory()
        document["inputs"]["outside"]["field"] = "nowhere"
        monkeypatch.setattr(
            "johomu.control_process.read_input",
            unittest.mock.MagicMock(side_effect=SourceConnectionError("no value available")),
        )
        with pytest.raises(SourceConnectionError):
            gather(document, installation.settings, None, settings_file=installation.settings_file)


@pytest.fixture
def with_a_surplus(state_directory, influx, monkeypatch):
    """Yield a recorded control reading a solar surplus whose collector has stopped, with a fallback.

    The surplus was written once, an hour ago, so the field exists and its reading is stale.
    The stub bridge answers commands but models no sensor read, so the live read that follows
    a stale stored read is made to fail the way an unreachable bridge's does.

    Yields:
        ControlProcess: the control, closed afterwards
    """
    from johomu.philipshue import Hue

    def unreachable(self):
        raise SourceConnectionError("Hue bridge unreachable")

    monkeypatch.setattr(Hue, "get_data", unreachable)
    influx.write_reading("solar_surplus", 1500.0, at=time.time() - 3600)
    influx.frozen = True
    installation = state_directory
    installation.set_settings("controls", db="control_db")
    document = conservatory()
    document["inputs"]["surplus"] = {"source": "hue", "field": "solar_surplus", "fallback": 0, "max_age": 600}
    document["acting"]["when"] = "surplus >= 0"
    installation.write_control(document)
    process = ControlProcess("conservatory", settings_file=installation.settings_file)
    try:
        yield process
    finally:
        process.guard.close()
        process.close()


class TestAFallbackInACycle:
    def test_the_cycle_runs_and_is_recorded_as_active(self, with_a_surplus, influx, bridge):
        """Against the stub bridge and InfluxDB: `solar_surplus` is an hour old, so the read
        fails for real, and the cycle acts on the fallback instead of going safe."""
        decision = with_a_surplus.cycle(dt=60, moment=NIGHT, sleep=_never_sleep)
        assert decision is not None and decision.actuating
        (point,) = _recorded_points(influx)
        fields = _fields(point)
        assert fields["state"] == '"active"'
        assert "inputs_on_fallback" not in fields, "the log says it; the history does not carry it"

    def test_it_is_said_once_when_it_starts_and_once_when_it_ends(self, with_a_surplus, influx, bridge, caplog):
        with caplog.at_level(logging.DEBUG):
            for _ in range(3):
                with_a_surplus.cycle(dt=60, moment=NIGHT, sleep=_never_sleep)
        started = [r for r in caplog.records if r.levelno == logging.WARNING and "fallback" in r.getMessage()]
        assert len(started) == 1, [r.getMessage() for r in started]
        message = started[0].getMessage()
        assert "'conservatory'" in message and "'surplus'" in message and "fallback 0" in message
        assert "solar_surplus" in message, "the reason must say what could not be read"
        caplog.clear()
        influx.write_reading("solar_surplus", 850.0)
        with caplog.at_level(logging.INFO):
            for _ in range(2):
                with_a_surplus.cycle(dt=60, moment=NIGHT, sleep=_never_sleep)
        recovered = [
            r.getMessage() for r in caplog.records if "usable reading for input 'surplus' again" in r.getMessage()
        ]
        assert len(recovered) == 1, recovered


@pytest.fixture
def widened(state_directory):
    """Yield the conservatory, also acting outside its window while it is mild outside.

    Yields:
        ControlProcess: the control, closed afterwards
    """
    installation = state_directory
    installation.set_settings("controls", db="control_db")
    document = conservatory()
    document["acting"]["period"]["also_when"] = "outside > 5"
    installation.write_control(document)
    process = ControlProcess("conservatory", settings_file=installation.settings_file)
    try:
        yield process
    finally:
        process.guard.close()
        process.close()


class TestActingOutsideTheActivePeriod:
    def test_it_acts_by_day_while_the_rule_holds_and_stops_when_it_does_not(self, widened, bridge, influx, caplog):
        """Against the stub bridge and InfluxDB, through the real cycle: the edge opens outside
        the window, the loop runs and is recorded, and when the rule stops holding the devices
        go to the end state, as they would when the window closed."""
        with caplog.at_level(logging.INFO):
            decision = widened.cycle(dt=60, moment=DAY, sleep=_never_sleep)
        assert decision.actuating is True
        assert any(bridge.energised().values()), "a cold room got no heat while the rule held"
        assert "outside its active period, because acting.period.also_when holds" in caplog.text
        assert _fields(_recorded_points(influx)[-1])["state"] == '"active"'

        influx.write_reading("temperature_2m", 4.0)
        recorded = len(_recorded_points(influx))
        decision = widened.cycle(dt=60, moment=DAY, sleep=_never_sleep)
        assert (decision.edge, decision.actuating) == ("closed", False)
        assert bridge.energised() == {"far": False, "near": False}
        assert len(_recorded_points(influx)) == recorded, "nothing is recorded while not acting"

    def test_without_it_the_same_cycle_reads_nothing(self, control, influx):
        """The cost the rule brings: outside the window it has to read its inputs."""
        influx.clear()
        control.cycle(dt=60, moment=DAY, sleep=_never_sleep)
        assert influx.requests == []


@pytest.fixture
def pump(state_directory):
    """Yield a control whose safe state is on and whose end state is off, widened by a rule.

    The case `Gate.starting_state()` was written for: a pump that must not be left running in
    its failure state through normal scheduled downtime.

    Yields:
        ControlProcess: the control, closed afterwards
    """
    installation = state_directory
    document = conservatory()
    document["acting"]["safe_state"] = "energised"
    document["acting"]["period"]["also_when"] = "outside > 30"
    installation.write_control(document)
    process = ControlProcess("conservatory", settings_file=installation.settings_file)
    try:
        yield process
    finally:
        process.guard.close()
        process.close()


class TestAFailedCycleIsFollowedByTheStateItShouldBeIn:
    """After a fail-safe, the next cycle that is not acting must apply the closing state.

    The failure put the devices in `safe_state`; the gate still believed it was not acting,
    so the next not-acting cycle was no edge, and the devices stayed in their failure state
    until the window next opened and closed.
    """

    def test_outside_the_window_a_failure_then_not_acting_returns_to_the_end_state(self, pump, bridge, monkeypatch):
        assert pump.cycle(dt=60, moment=DAY, sleep=_never_sleep).actuating is False
        assert bridge.energised() == {"far": False, "near": False}
        real = pump._gather
        monkeypatch.setattr(pump, "_gather", unittest.mock.MagicMock(side_effect=SourceConnectionError("gone")))
        assert pump.cycle(dt=60, moment=DAY, sleep=_never_sleep) is None
        assert bridge.energised() == {"far": True, "near": True}, "the failure applies the safe state"
        monkeypatch.setattr(pump, "_gather", real)
        decision = pump.cycle(dt=60, moment=DAY, sleep=_never_sleep)
        assert (decision.actuating, decision.edge) == (False, "closed")
        assert bridge.energised() == {"far": False, "near": False}

    def test_inside_the_window_a_failure_then_gated_off_applies_the_end_state(
        self, state_directory, bridge, monkeypatch
    ):
        """The same gap existed before `also_when`, inside the window with `acting.when`."""
        document = conservatory()
        document["acting"].update(safe_state="energised", when="outside < 0")
        state_directory.write_control(document)
        process = ControlProcess("conservatory", settings_file=state_directory.settings_file)
        try:
            real = process._gather
            monkeypatch.setattr(process, "_gather", unittest.mock.MagicMock(side_effect=SourceConnectionError("gone")))
            assert process.cycle(dt=60, moment=NIGHT, sleep=_never_sleep) is None
            assert bridge.energised() == {"far": True, "near": True}
            monkeypatch.setattr(process, "_gather", real)
            decision = process.cycle(dt=60, moment=NIGHT, sleep=_never_sleep)
            assert (decision.actuating, decision.edge) == (False, "closed")
            assert bridge.energised() == {"far": False, "near": False}
        finally:
            process.guard.close()
            process.close()


class TestAFieldNeverWritten:
    """A field its measurement has never held is most likely misspelt, so no fallback covers it."""

    def test_the_cycle_fails_safe_instead_of_running_on_the_fallback(
        self, state_directory, influx, bridge, caplog, monkeypatch
    ):
        from johomu.philipshue import Hue

        def no_such_field(self):
            # What a reachable bridge answers: its readings, none of them the misspelt one.
            # The header is what the real get_data sets before the write-back uses it.
            self.influx_header = "hue,host=stub "
            return {"conservatory_temperature": 16.0}

        monkeypatch.setattr(Hue, "get_data", no_such_field)
        document = conservatory()
        document["acting"]["safe_state"] = "unenergised"
        document["inputs"]["surplus"] = {"source": "hue", "field": "solar_surplas", "fallback": 0}
        document["acting"]["when"] = "surplus >= 0"
        state_directory.write_control(document)
        process = ControlProcess("conservatory", settings_file=state_directory.settings_file)
        try:
            with caplog.at_level(logging.ERROR):
                assert process.cycle(dt=60, moment=NIGHT, sleep=_never_sleep) is None
        finally:
            process.guard.close()
            process.close()
        assert "NeverWrittenError" in caplog.text and "'solar_surplas' has never been written" in caplog.text
        assert bridge.energised() == {"far": False, "near": False}


def _planning(**plan):
    """Return the example conservatory with a plan, a model and each heater's draw.

    No active period, so every cycle is one the plan runs in; no input read ahead, so nothing
    needs a forecast and `horizon_hours` bounds the plan. The model holds a room losing heat
    toward zero with a time constant of an hour, each heater able to lift it ten degrees.

    Args:
        **plan: keys to set in the plan section

    Returns:
        dict: the document
    """
    document = conservatory()
    document["acting"].pop("period")
    document["model"] = {"constant": 0.0, "self": -1.0, "devices": {"far": 10.0, "near": 10.0}}
    document["devices"]["far"]["power"] = 1.0
    document["devices"]["near"]["power"] = 1.0
    document["plan"] = {"lower": "target", "cost": "10", "horizon_hours": 2, **plan}
    return document


@pytest.fixture
def planning(state_directory):
    """Yield a control with a plan and its history recorded.

    Yields:
        ControlProcess: the control, closed afterwards
    """
    state_directory.set_settings("controls", db="control_db")
    state_directory.write_control(_planning())
    process = ControlProcess("conservatory", settings_file=state_directory.settings_file)
    try:
        yield process
    finally:
        process.guard.close()
        process.close()


def _plan_points(influx):
    """Return every point written to the ``control_plan`` measurement, as its lines.

    Args:
        influx (StubInflux): the database the control wrote to

    Returns:
        list: one line-protocol string per point
    """
    lines = []
    for body in influx.writes:
        text = body.decode() if isinstance(body, bytes) else body
        lines.extend(line for line in text.splitlines() if line.startswith("control_plan,"))
    return lines


class TestACycleWithAPlan:
    def test_where_the_plan_heats_its_level_is_commanded_and_its_target_and_intended_reading_recorded(
        self, planning, influx, bridge
    ):
        """16 degrees against a floor of 18: the plan heats, and its first step's level is what
        the devices are commanded to, from the first cycle. The setpoint recorded is the reading
        cheapest to hold, which for a heater with no penalty is its floor moved in by the
        backoff; predicted is the reading it intends by the end of the cycle, where its heating
        takes the room, above 16 and no further than 18. The room starts below its floor, so the
        plan expects a shortfall from its first step, and spends to make it as small as it can.
        The PID was not stepped, so none of its terms is written, and it waits at the plan's level
        to take over."""
        planning.cycle(dt=60, moment=NIGHT, sleep=_never_sleep)
        fields = _fields(_recorded_points(influx)[0])
        assert fields["planned"] == "true"
        assert float(fields["demand"]) == 1500.0
        assert bridge.energised() == {"far": True, "near": True}
        assert float(fields["setpoint"]) == pytest.approx(18.0 + float(fields["backoff"]))
        assert 16.0 < float(fields["predicted"]) <= 18.0 + 1e-6
        assert float(fields["shortfall"]) > 0.0
        assert float(fields["shortfall_in"]) == pytest.approx(60.0)
        assert float(fields["plan_cost"]) > 0.0
        assert not {"prediction_error", "p", "i", "d", "kp", "ki", "kd"} & set(fields)
        assert float(fields["model_bias"]) == 0.0
        # How long planning took is logged where it matters, not recorded every cycle.
        assert "planning_share" not in fields
        assert (planning.controller.started_from, planning.controller.starting_integral) == ("plan", 1500.0)

    def test_an_expected_shortfall_is_logged_when_it_starts_and_when_it_ends_not_every_cycle(
        self, planning, influx, caplog
    ):
        """A plan spending to protect a limit hours ahead looks, from outside, like a control
        heating a room that is already warm enough; the log says when that starts and stops."""
        started = "expects its reading outside its limits from"
        ended = "no longer expects its reading outside its limits"
        with caplog.at_level(logging.INFO):
            planning.cycle(dt=60, moment=NIGHT, sleep=_never_sleep)
            planning.cycle(dt=60, moment=NIGHT + datetime.timedelta(seconds=60), sleep=_never_sleep)
        assert caplog.text.count(started) == 1
        assert ended not in caplog.text
        assert "reading-hours over its plan" in caplog.text
        caplog.clear()
        plan = unittest.mock.Mock(shortfall_at=None, excursion=0.0, cost=0.0)
        with caplog.at_level(logging.INFO):
            planning._note_shortfall(plan)
            planning._note_shortfall(plan)
        assert caplog.text.count(ended) == 1

    @pytest.mark.parametrize("inside", [24.0, 22.0])
    def test_where_the_plan_runs_nothing_the_setpoint_is_the_floor_below_the_room_and_nothing_runs(
        self, state_directory, influx, bridge, inside
    ):
        """A room that settles at 20 with nothing on, against a floor of 10: the plan runs
        nothing all night, so nothing runs, however high a pid.starting_output would have started
        the PID. Every reading from the floor to where the room settles costs nothing to hold, and
        the setpoint recorded is the lowest of them, the floor, below the room as nothing on says;
        predicted is where the room is expected to drift by the end of the cycle, between where it
        is and where it settles."""
        document = _planning(lower="10")
        document["model"]["constant"] = 20.0
        document["pid"]["starting_output"] = "1500"
        influx.write_reading("conservatory_temperature", inside)
        state_directory.set_settings("controls", db="control_db")
        state_directory.write_control(document)
        process = ControlProcess("conservatory", settings_file=state_directory.settings_file)
        try:
            process.cycle(dt=60, moment=NIGHT, sleep=_never_sleep)
            assert (process.controller.started_from, process.controller.starting_integral) == ("plan", 0.0)
        finally:
            process.guard.close()
            process.close()
        fields = _fields(_recorded_points(influx)[0])
        assert fields["planned"] == "true"
        assert float(fields["setpoint"]) == pytest.approx(10.0 + float(fields["backoff"]))
        assert 20.0 < float(fields["predicted"]) < inside
        assert float(fields["shortfall"]) == 0.0
        assert "shortfall_in" not in fields
        assert float(fields["plan_cost"]) == 0.0
        assert bridge.energised() == {"far": False, "near": False}

    def test_a_cost_that_falls_for_ever_is_said_once_and_its_end_said_too(self, state_directory, influx, caplog):
        """A penalty rewarding every degree warmer by more than heating costs, with no ceiling:
        there is no cheapest reading to aim for. The cycle still runs and records where the search
        stopped; the warning names the fix and comes once while it lasts, and its end is said when
        there is a cheapest reading again."""
        document = _planning()
        document["plan"]["penalty"] = "-100 * inside"
        state_directory.set_settings("controls", db="control_db")
        state_directory.write_control(document)
        process = ControlProcess("conservatory", settings_file=state_directory.settings_file)
        try:
            with caplog.at_level(logging.INFO):
                for cycle in range(2):
                    assert process.cycle(dt=60, moment=NIGHT + datetime.timedelta(minutes=cycle), sleep=_never_sleep)
                warnings = [r.getMessage() for r in caplog.records if "no cheapest reading" in r.getMessage()]
                assert len(warnings) == 1
                assert "Add the limit, or a plan.penalty that rises beyond it" in warnings[0]
                assert all(
                    r.levelno == logging.WARNING for r in caplog.records if "no cheapest reading" in r.getMessage()
                )
                process._note_unbounded(unittest.mock.Mock(setpoint_unbounded=False))
                assert "has a cheapest reading to aim for again" in caplog.text
        finally:
            process.guard.close()
            process.close()
        fields = _fields(_recorded_points(influx)[0])
        assert fields["planned"] == "true" and float(fields["setpoint"]) > 1e6

    def test_a_plan_with_a_penalty_heats_to_avoid_it_and_records_what_it_expects(self, state_directory, influx, bridge):
        """No limit, only a penalty of 1000 an hour per degree below 18, which outweighs heating at
        10: the plan heats from 16, and records the penalty it expects beside its cost, and the
        penalty at each step of its plan."""
        document = _planning()
        del document["plan"]["lower"]
        document["plan"]["penalty"] = f"max(18 - {document['controls']}, 0) * 1000"
        influx.write_reading("conservatory_temperature", 16.0)
        state_directory.set_settings("controls", db="control_db")
        state_directory.write_control(document)
        process = ControlProcess("conservatory", settings_file=state_directory.settings_file)
        try:
            process.cycle(dt=60, moment=NIGHT, sleep=_never_sleep)
        finally:
            process.guard.close()
            process.close()
        fields = _fields(_recorded_points(influx)[0])
        assert fields["planned"] == "true"
        assert bridge.energised() == {"far": True, "near": True}
        assert float(fields["plan_penalty"]) > 0.0 and float(fields["plan_cost"]) > 0.0
        # Heating from 16 for 18: the setpoint stands above the room, as a heater on says.
        assert float(fields["setpoint"]) == pytest.approx(18.0)
        # With no limit there is nothing to fall short of or move in.
        assert "shortfall" not in fields and "backoff" not in fields and "shortfall_in" not in fields
        steps = [_fields(line) for line in _plan_points(influx)]
        assert steps and all("penalty" in step for step in steps)

    def test_without_a_penalty_none_is_recorded(self, planning, influx):
        planning.cycle(dt=60, moment=NIGHT, sleep=_never_sleep)
        assert "plan_penalty" not in _fields(_recorded_points(influx)[0])
        assert not any("penalty" in _fields(line) for line in _plan_points(influx))

    def test_where_no_plan_can_be_made_the_integral_starts_from_pid_starting_output(self, state_directory, influx):
        """With the model gone the control runs on its pid section, and starts as it would without
        a plan."""
        document = _planning()
        del document["model"]["self"]
        document["pid"]["starting_output"] = "750"
        state_directory.set_settings("controls", db="control_db")
        state_directory.write_control(document)
        process = ControlProcess("conservatory", settings_file=state_directory.settings_file)
        try:
            process.cycle(dt=60, moment=NIGHT, sleep=_never_sleep)
            assert (process.controller.started_from, process.controller.starting_integral) == (
                "starting_output",
                750.0,
            )
        finally:
            process.guard.close()
            process.close()
        assert _fields(_recorded_points(influx)[0])["planned"] == "false"

    def test_the_rule_s_setpoint_is_recorded_beside_the_plan_s(self, state_directory, influx):
        """So the two can be compared: setpoint is the plan's, rule_setpoint what pid.setpoint gave."""
        state_directory.set_settings("controls", db="control_db")
        state_directory.write_control(_planning(lower="15"))
        process = ControlProcess("conservatory", settings_file=state_directory.settings_file)
        try:
            process.cycle(dt=60, moment=NIGHT, sleep=_never_sleep)
        finally:
            process.guard.close()
            process.close()
        fields = _fields(_recorded_points(influx)[0])
        assert float(fields["rule_setpoint"]) == 18.0
        assert float(fields["setpoint"]) == pytest.approx(15.0 + float(fields["backoff"]))

    def test_a_setpoint_rule_that_is_not_finite_is_left_out(self, state_directory, influx, caplog):
        document = _planning()
        document["pid"]["setpoint"] = "target * 1e400"
        state_directory.set_settings("controls", db="control_db")
        state_directory.write_control(document)
        process = ControlProcess("conservatory", settings_file=state_directory.settings_file)
        try:
            with caplog.at_level(logging.WARNING):
                assert process.cycle(dt=60, moment=NIGHT, sleep=_never_sleep)
        finally:
            process.guard.close()
            process.close()
        fields = _fields(_recorded_points(influx)[0])
        assert fields["planned"] == "true" and "rule_setpoint" not in fields
        assert any("rule_setpoint is not recorded" in record.getMessage() for record in caplog.records)

    def test_a_setpoint_rule_that_fails_is_left_out_and_said_once(self, state_directory, influx, caplog):
        """The plan has a setpoint, so the cycle runs; the rule is what the control falls back to,
        so its failing is worth a warning, but only once while it persists, and its mending is
        said too."""
        document = _planning()
        document["pid"]["setpoint"] = "1 / (target - 18)"
        state_directory.set_settings("controls", db="control_db")
        state_directory.write_control(document)
        process = ControlProcess("conservatory", settings_file=state_directory.settings_file)
        try:
            with caplog.at_level(logging.INFO):
                for index in range(2):
                    assert process.cycle(
                        dt=60, moment=NIGHT + datetime.timedelta(seconds=60 * index), sleep=_never_sleep
                    )
                # Mended in place, as an input coming back would mend a rule that reads it.
                process.controller._setpoint_rule = parse_rule("target", allowed_names=("target",))
                assert process.cycle(dt=60, moment=NIGHT + datetime.timedelta(seconds=120), sleep=_never_sleep)
        finally:
            process.guard.close()
            process.close()
        points = [_fields(point) for point in _recorded_points(influx)]
        assert [fields["planned"] for fields in points] == ["true"] * 3
        assert [float(fields["rule_setpoint"]) if "rule_setpoint" in fields else None for fields in points] == [
            None,
            None,
            18.0,
        ]
        messages = [record.getMessage() for record in caplog.records]
        assert sum("rule_setpoint is not recorded" in message for message in messages) == 1
        assert sum("can evaluate pid.setpoint again" in message for message in messages) == 1

    def test_what_the_planner_did_is_kept_for_get_control_state(self, planning, influx):
        """Read back through the tool too, so the digest the process wrote is shown to be the one
        the tool computes from the stored document: were the two ever to differ, every report
        would read as written under another document."""
        from johomu.mcp_controls import _control_state_result

        planning.cycle(dt=60, moment=NIGHT, sleep=_never_sleep)
        assert _control_state_result("conservatory", planning.settings_file)["plan"]["matches_document"] is True
        report = TransitionLog("conservatory", planning.settings_file).plan
        now = NIGHT.timestamp()
        assert report["planning"] is True and report["reason"] is None
        assert report["since"] == report["last_planned_at"] == report["at"] == now
        assert report["reaches"] == now + 2 * 3600
        assert report["document"] == document_digest(planning.document)

    def test_the_next_cycle_records_how_far_the_model_missed(self, state_directory, influx):
        """Against what the model expected from what the heaters were actually told to do, read
        here from the recorded device shares: the model in `_planning` loses toward zero with a
        time constant of an hour and each heater lifts it ten degrees an hour at full. A gain high
        enough that the heaters run in the first window, so what they did matters."""
        document = _planning()
        document["pid"]["kp"] = 100000.0
        state_directory.set_settings("controls", db="control_db")
        state_directory.write_control(document)
        process = ControlProcess("conservatory", settings_file=state_directory.settings_file)
        try:
            process.cycle(dt=60, moment=NIGHT, sleep=_never_sleep)
            shares = {
                device: float(fields["on_seconds"]) / float(fields["seconds"])
                for device, fields in _device_points(influx)
            }
            assert sum(shares.values()) > 0, "the heaters must run for this to show anything"
            reading = float(_fields(_recorded_points(influx)[0])["input"])
            # model.self -1: the reading relaxes toward the heaters' drive over the minute, exactly.
            drive = 10.0 * shares["far"] + 10.0 * shares["near"]
            expected = drive + (reading - drive) * math.exp(-60 / 3600)
            process.cycle(dt=60, moment=NIGHT + datetime.timedelta(seconds=60), sleep=_never_sleep)
        finally:
            process.guard.close()
            process.close()
        second = _fields(_recorded_points(influx)[1])
        assert float(second["prediction_error"]) == pytest.approx(float(second["input"]) - expected)

    @pytest.mark.parametrize(
        "end_state, to, cycle",
        [
            ("leave_unchanged", "05:25", 60),
            ("unenergised", "05:25", 60),
            ("leave_unchanged", "05:32", 300),
        ],
        ids=["left", "switched-off", "left-closing-between-boundaries"],
    )
    def test_before_the_window_closes_the_plan_s_rung_is_commanded(
        self, state_directory, influx, bridge, end_state, to, cycle
    ):
        """On the last cycle before the window closes, with a PID that would ask for nothing: the
        plan decides, so the devices are put at the rung it chose, which against a floor of 18
        from 16 is both heaters, whether they are then left as they are or switched off. Closing
        at 05:32 with five-minute cycles, the cycle at 05:28 is the last: the step after its own,
        05:30, does not hold, but the next cycle would not act, so this is still the one to
        command the stretch's choice."""
        document = _planning()
        document["pid"].update({"kp": 0.0, "ki": 0.0})
        document["acting"]["period"] = {"from": "23:35", "to": to, "end_state": end_state}
        document["output"]["cycle_seconds"] = cycle
        state_directory.set_settings("controls", db="control_db")
        state_directory.write_control(document)
        process = ControlProcess("conservatory", settings_file=state_directory.settings_file)
        process.controller._start_pending = False
        try:
            minute = 20 if cycle == 60 else 28
            process.cycle(dt=cycle, moment=NIGHT.replace(hour=5, minute=minute), sleep=_never_sleep)
        finally:
            process.guard.close()
            process.close()
        assert _fields(_recorded_points(influx)[0])["planned"] == "true"
        assert bridge.energised() == {"far": True, "near": True}

    def test_the_model_s_error_is_recorded_on_cycles_without_a_plan_too(self, state_directory, influx, monkeypatch):
        """Whether the model describes the plant does not depend on planning succeeding."""

        def unreachable(*args, **kwargs):
            raise SourceConnectionError("InfluxDB refused the connection")

        monkeypatch.setattr("johomu.control_process.stored_forecasts", unreachable)
        state_directory.set_settings("controls", db="control_db")
        state_directory.write_control(_planning())
        process = ControlProcess("conservatory", settings_file=state_directory.settings_file)
        try:
            process.cycle(dt=60, moment=NIGHT, sleep=_never_sleep)
            process.cycle(dt=60, moment=NIGHT + datetime.timedelta(seconds=60), sleep=_never_sleep)
        finally:
            process.guard.close()
            process.close()
        second = _fields(_recorded_points(influx)[1])
        assert second["planned"] == "false" and "prediction_error" in second

    def test_a_late_cycle_is_not_compared_with_a_prediction_for_another_time(self, planning, influx):
        planning.cycle(dt=60, moment=NIGHT, sleep=_never_sleep)
        planning.cycle(dt=60, moment=NIGHT + datetime.timedelta(seconds=600), sleep=_never_sleep)
        assert "prediction_error" not in _fields(_recorded_points(influx)[1])

    def test_the_plan_is_recorded_at_the_times_its_steps_are_for(self, planning, influx):
        """02:00 is a boundary, so the first step is whole and the rest follow every quarter
        hour: two hours ahead is eight steps, of which all but the first are recorded."""
        planning.cycle(dt=60, moment=NIGHT, sleep=_never_sleep)
        points = _plan_points(influx)
        stamps = [int(point.rsplit(" ", 1)[1]) for point in points]
        start = int(NIGHT.timestamp())
        assert stamps == [start + index * 900 for index in range(1, 8)]
        assert all(point.startswith("control_plan,control=conservatory ") for point in points)
        fields = _fields(points[0])
        assert set(fields) == {"reading", "price", "power", "acting", "rung", "lower"}
        assert fields["acting"] == "true" and float(fields["lower"]) == 18.0 and float(fields["price"]) == 10.0

    def test_a_step_where_the_control_may_not_act_writes_its_rung_as_minus_one(self, state_directory, influx):
        """Written rather than left out, because a rewrite keeps a field the new point leaves
        out, and a rung from an earlier plan would survive at a slot no longer acting."""
        document = _planning()
        document["acting"]["period"] = {"from": "01:00", "to": "02:30", "end_state": "unenergised"}
        state_directory.set_settings("controls", db="control_db")
        state_directory.write_control(document)
        process = ControlProcess("conservatory", settings_file=state_directory.settings_file)
        try:
            process.cycle(dt=60, moment=NIGHT, sleep=_never_sleep)
        finally:
            process.guard.close()
            process.close()
        rungs = {_fields(point)["acting"]: set() for point in _plan_points(influx)}
        for point in _plan_points(influx):
            rungs[_fields(point)["acting"]].add(_fields(point)["rung"])
        assert rungs["false"] == {"-1"}
        assert "-1" not in rungs["true"]

    def test_a_second_cycle_rewrites_the_same_times(self, planning, influx):
        planning.cycle(dt=60, moment=NIGHT, sleep=_never_sleep)
        planning.cycle(dt=60, moment=NIGHT + datetime.timedelta(seconds=60), sleep=_never_sleep)
        stamps = [int(point.rsplit(" ", 1)[1]) for point in _plan_points(influx)]
        assert len(set(stamps)) == 7 and len(stamps) == 14

    def test_an_input_read_ahead_is_recorded_with_where_it_came_from(self, state_directory, influx):
        document = _planning(lower="if(outside < 0, target + 1, target)")
        document["inputs"]["outside"]["fallback"] = 5.0
        state_directory.set_settings("controls", db="control_db")
        state_directory.write_control(document)
        process = ControlProcess("conservatory", settings_file=state_directory.settings_file)
        try:
            process.cycle(dt=60, moment=NIGHT, sleep=_never_sleep)
        finally:
            process.guard.close()
            process.close()
        fields = _fields(_plan_points(influx)[0])
        assert float(fields["input_outside"]) == 5.0
        assert fields["from_outside"] == '"fallback"'


class TestWhenNoPlanCanBeMade:
    """The control runs on its setpoint rule, exactly as one without a plan, and says so."""

    def _run(self, state_directory, document, monkeypatch=None, cycles=1):
        state_directory.set_settings("controls", db="control_db")
        state_directory.write_control(document)
        process = ControlProcess("conservatory", settings_file=state_directory.settings_file)
        try:
            for index in range(cycles):
                assert process.cycle(dt=60, moment=NIGHT + datetime.timedelta(seconds=60 * index), sleep=_never_sleep)
        finally:
            process.guard.close()
            process.close()

    def _assert_on_the_rule(self, influx):
        for point in _recorded_points(influx):
            fields = _fields(point)
            assert fields["state"] == '"active"'
            assert fields["planned"] == "false"
            assert float(fields["setpoint"]) == 18.0
            assert "predicted" not in fields and "rule_setpoint" not in fields
        assert _plan_points(influx) == []

    def test_a_document_with_no_usable_model(self, state_directory, influx, caplog):
        document = _planning()
        del document["model"]["self"]
        with caplog.at_level(logging.WARNING):
            self._run(state_directory, document, cycles=3)
        self._assert_on_the_rule(influx)
        said = [record for record in caplog.records if "cannot plan" in record.getMessage()]
        assert len(said) == 1, "said once, not every cycle"
        assert "no usable model" in said[0].getMessage()

    def test_planning_that_does_not_finish_in_time(self, state_directory, influx, monkeypatch):
        monkeypatch.setattr("johomu.control_process.PLANNING_SHARE", -1.0)
        self._run(state_directory, _planning())
        self._assert_on_the_rule(influx)

    def test_forecasts_that_cannot_be_read(self, state_directory, influx, monkeypatch):
        def unreachable(*args, **kwargs):
            raise SourceConnectionError("InfluxDB refused the connection")

        monkeypatch.setattr("johomu.control_process.stored_forecasts", unreachable)
        self._run(state_directory, _planning())
        self._assert_on_the_rule(influx)

    def test_a_forecast_that_is_not_stored(self, state_directory, influx, monkeypatch):
        """A forecast the installation collects but holds nothing ahead of now for."""
        document = _planning(lower="if(outside < 0, target + 1, target)")
        document["inputs"]["outside"]["fallback"] = 5.0
        monkeypatch.setattr("johomu.control_process.stored_forecasts", lambda *a, **k: {"outside": (0, {3: []})})
        self._run(state_directory, document)
        self._assert_on_the_rule(influx)

    def test_a_reason_whose_numbers_move_each_cycle_is_said_once(self, state_directory, influx, monkeypatch, caplog):
        """A plan out of time names how many steps it scored and how long it took, which differ
        every cycle."""
        import johomu.control_process as control_process
        from johomu.planner import PlanningTimeout

        clock = {"now": 1000.0}
        monkeypatch.setattr(control_process.time, "monotonic", lambda: clock["now"])
        counts = iter(range(1, 10))

        def slow(*args, **kwargs):
            clock["now"] += 60 * control_process.PLANNING_SHARE + next(counts)
            raise PlanningTimeout(f"planning did not finish in time: {next(counts)} of 96 steps scored")

        monkeypatch.setattr("johomu.control_process.stored_forecasts", slow)
        with caplog.at_level(logging.WARNING):
            self._run(state_directory, _planning(), cycles=3)
        said = [record for record in caplog.records if "cannot plan" in record.getMessage()]
        assert len(said) == 1 and said[0].levelno == logging.ERROR

    def test_a_timeout_whose_address_moves_each_cycle_is_said_once(self, state_directory, influx, monkeypatch, caplog):
        """A connect timeout names the connection object's address, which differs every time."""
        addresses = iter(["0x10f2a3b4d", "0x10f2a9c1e", "0x10f2b0f02"])

        def unreachable(*args, **kwargs):
            raise SourceConnectionError(
                "InfluxDB read failed: ConnectTimeoutError(<HTTPConnection(host='influx', port=8086) "
                f"at {next(addresses)}>)"
            )

        monkeypatch.setattr("johomu.control_process.stored_forecasts", unreachable)
        with caplog.at_level(logging.WARNING):
            self._run(state_directory, _planning(), cycles=3)
        assert sum("cannot plan" in record.getMessage() for record in caplog.records) == 1

    def test_a_reason_naming_a_step_by_its_position_is_said_once(self, state_directory, influx, monkeypatch, caplog):
        """A step's position moves as the plan's start moves against the data."""
        from johomu.planner import PlanningError

        positions = iter([12, 11, 10])

        def unpriced(*args, **kwargs):
            raise PlanningError(f"step {next(positions)}'s price is nan, which is not a finite number")

        monkeypatch.setattr("johomu.control_process.stored_forecasts", unpriced)
        with caplog.at_level(logging.WARNING):
            self._run(state_directory, _planning(), cycles=3)
        assert sum("cannot plan" in record.getMessage() for record in caplog.records) == 1

    def test_a_reason_naming_another_input_is_said_again(self, state_directory, influx, monkeypatch, caplog):
        """Digits in an input's name are part of the reason, not detail that moves."""
        from johomu.planner import PlanningError

        names = iter(["zone1", "zone2", "zone2"])

        def missing(*args, **kwargs):
            raise PlanningError(f"input {next(names)!r} has no stored forecast for 2026-12-01T03:00:00Z")

        monkeypatch.setattr("johomu.control_process.stored_forecasts", missing)
        with caplog.at_level(logging.WARNING):
            self._run(state_directory, _planning(), cycles=3)
        assert sum("cannot plan" in record.getMessage() for record in caplog.records) == 2

    def test_reading_the_forecasts_counts_against_the_time_planning_may_take(
        self, state_directory, influx, monkeypatch
    ):
        """The reads delay the window's first command as planning does; reads that use the whole
        allowance leave no plan rather than a late one."""
        import johomu.control_process as control_process

        clock = {"now": 1000.0}
        monkeypatch.setattr(control_process.time, "monotonic", lambda: clock["now"])

        def slow_reads(*args, **kwargs):
            clock["now"] += 60 * control_process.PLANNING_SHARE + 1
            return {}

        monkeypatch.setattr("johomu.control_process.stored_forecasts", slow_reads)
        self._run(state_directory, _planning())
        self._assert_on_the_rule(influx)

    def test_a_plan_out_of_time_is_an_error_saying_where_the_time_went(
        self, state_directory, influx, monkeypatch, caplog
    ):
        """Reads that take 16 of the 15 seconds a one-minute cycle allows: no plan, said at ERROR
        once while it lasts, with the reads' and the planning's seconds and what to change."""
        import johomu.control_process as control_process

        clock = {"now": 1000.0}
        monkeypatch.setattr(control_process.time, "monotonic", lambda: clock["now"])

        def slow_reads(*args, **kwargs):
            clock["now"] += 60 * control_process.PLANNING_SHARE + 1
            return {}

        monkeypatch.setattr("johomu.control_process.stored_forecasts", slow_reads)
        with caplog.at_level(logging.WARNING):
            self._run(state_directory, _planning(), cycles=3)
        self._assert_on_the_rule(influx)
        said = [record for record in caplog.records if "cannot plan" in record.getMessage()]
        assert len(said) == 1 and said[0].levelno == logging.ERROR
        message = said[0].getMessage()
        assert "did not finish in time" in message
        assert "reading the stored forecasts from InfluxDB took 16.0 s and planning 0.0 s, of 15 s allowed" in message
        assert "most of it was the reads, so look at how loaded InfluxDB is" in message
        assert "plan.horizon_hours" not in message

    def test_a_plan_that_cannot_be_made_for_another_reason_stays_a_warning(
        self, state_directory, influx, monkeypatch, caplog
    ):
        def unreachable(*args, **kwargs):
            raise SourceConnectionError("InfluxDB refused the connection")

        monkeypatch.setattr("johomu.control_process.stored_forecasts", unreachable)
        with caplog.at_level(logging.WARNING):
            self._run(state_directory, _planning())
        (said,) = [record for record in caplog.records if "cannot plan" in record.getMessage()]
        assert said.levelno == logging.WARNING and "allowed" not in said.getMessage()

    def test_a_plan_close_to_its_allowance_is_warned_of_once_and_its_end_said(
        self, state_directory, influx, monkeypatch, caplog
    ):
        """Reads taking three tenths of the allowance and planning half, for two cycles, and
        nothing the third: the plans run, the warning comes once with where the time went and
        the plan's size to change, and its end is said."""
        import johomu.control_process as control_process
        from johomu.lookahead import Lookahead

        clock = {"now": 1000.0}
        monkeypatch.setattr(control_process.time, "monotonic", lambda: clock["now"])
        shares = iter([(0.3, 0.5), (0.3, 0.5), (0.0, 0.0)])
        allowance = 60 * control_process.PLANNING_SHARE
        planning = {}

        def reads(*args, **kwargs):
            reading, planning["share"] = next(shares)
            clock["now"] += allowance * reading
            return {}

        outlook = Lookahead.outlook

        def slow_outlook(self, *args, **kwargs):
            clock["now"] += allowance * planning["share"]
            return outlook(self, *args, **kwargs)

        monkeypatch.setattr("johomu.control_process.stored_forecasts", reads)
        monkeypatch.setattr(Lookahead, "outlook", slow_outlook)
        with caplog.at_level(logging.INFO):
            self._run(state_directory, _planning(), cycles=3)
        points = [_fields(point) for point in _recorded_points(influx)]
        assert [point["planned"] for point in points] == ["true"] * 3
        close = [record for record in caplog.records if "close to running out of time" in record.getMessage()]
        assert len(close) == 1 and close[0].levelno == logging.WARNING
        message = close[0].getMessage()
        assert "reading the stored forecasts from InfluxDB took 4.5 s and planning 7.5 s, of 15 s allowed" in message
        assert "most of it was the planning, and a shorter plan.horizon_hours or a longer plan.step_minutes" in message
        assert any("plans well within its allowance again" in record.getMessage() for record in caplog.records)

    def test_planning_again_is_said_once(self, state_directory, influx, monkeypatch, caplog):
        outcomes = iter([SourceConnectionError("down"), {}, {}])

        def flaky(*args, **kwargs):
            outcome = next(outcomes)
            if isinstance(outcome, Exception):
                raise outcome
            return outcome

        monkeypatch.setattr("johomu.control_process.stored_forecasts", flaky)
        with caplog.at_level(logging.INFO):
            self._run(state_directory, _planning(), cycles=3)
        assert [_fields(point)["planned"] for point in _recorded_points(influx)] == ["false", "true", "true"]
        assert sum("is planning again" in record.getMessage() for record in caplog.records) == 1

    def test_the_report_says_why_and_since_when(self, state_directory, influx, monkeypatch):
        """Down twice, down for another reason, planning, then down again: `since` moves when the
        state or the reason changes and not otherwise, and `last_planned_at` survives a failure."""
        outcomes = iter(
            [
                SourceConnectionError("down"),
                SourceConnectionError("down"),
                SourceConnectionError("other"),
                {},
                SourceConnectionError("down"),
            ]
        )
        reports = []

        def flaky(*args, **kwargs):
            outcome = next(outcomes)
            if isinstance(outcome, Exception):
                raise outcome
            return outcome

        monkeypatch.setattr("johomu.control_process.stored_forecasts", flaky)
        original = TransitionLog.note_plan

        def kept(log, report, now=None):
            reports.append(dict(report))
            original(log, report, now=now)

        monkeypatch.setattr(TransitionLog, "note_plan", kept)
        self._run(state_directory, _planning(), cycles=5)
        at = [NIGHT.timestamp() + 60 * index for index in range(5)]
        assert [report["planning"] for report in reports] == [False, False, False, True, False]
        assert [report["reason"] for report in reports] == ["down", "down", "other", None, "down"]
        assert [report["since"] for report in reports] == [at[0], at[0], at[2], at[3], at[4]]
        assert [report["last_planned_at"] for report in reports] == [None, None, None, at[3], at[3]]
        assert [report["reaches"] is None for report in reports] == [True, True, True, False, True]


class TestThePlanHandsOverToThePID:
    """A planned cycle commands the plan's level; a cycle that cannot plan hands the output to the PID,
    which carries on from where the plan had it rather than from nothing."""

    def _run(self, state_directory, document, plans, monkeypatch, caplog=None):
        """Run one cycle per entry of ``plans``, planning where it is True and failing where False."""
        import johomu.control_process as control_process

        real = control_process.stored_forecasts
        outcomes = iter(plans)

        def forecasts(*args, **kwargs):
            if not next(outcomes):
                raise SourceConnectionError("InfluxDB refused the connection")
            return real(*args, **kwargs)

        monkeypatch.setattr("johomu.control_process.stored_forecasts", forecasts)
        state_directory.set_settings("controls", db="control_db")
        state_directory.write_control(document)
        process = ControlProcess("conservatory", settings_file=state_directory.settings_file)
        try:
            for index in range(len(plans)):
                process.cycle(dt=60, moment=NIGHT + datetime.timedelta(seconds=60 * index), sleep=_never_sleep)
        finally:
            process.guard.close()
            process.close()
        return process

    def test_a_plan_with_no_level_to_command_hands_over_and_says_why(
        self, state_directory, influx, bridge, monkeypatch, caplog
    ):
        """A plan made, whose first step is the state the devices are left in: nothing on the
        ladder to command, so the PID decides, and the log, the point and the plan's report all
        say so rather than claiming the plan drove."""
        monkeypatch.setattr("johomu.lookahead.Lookahead.first_level", lambda self, outlook: None)
        with caplog.at_level(logging.INFO):
            process = self._run(state_directory, _planning(), [True], monkeypatch)
        (point,) = (_fields(point) for point in _recorded_points(influx))
        assert point["planned"] == "false" and "p" in point
        assert process.transitions.plan["planning"] is False
        assert "no level to command" in process.transitions.plan["reason"]
        assert any("no level to command" in record.getMessage() for record in caplog.records)
        assert not any("is planning again" in record.getMessage() for record in caplog.records)

    def test_the_pid_takes_over_from_the_level_the_plan_last_commanded(
        self, state_directory, influx, bridge, monkeypatch, caplog
    ):
        """Planned at both heaters, then planning fails: the PID starts its integral at 1500, the
        plan's level, so the heaters stay on rather than starting from pid.starting_output's 0,
        and the log says it took over from the plan."""
        document = _planning()
        document["pid"].update({"kp": 0.0, "ki": 0.0, "starting_output": "0"})
        with caplog.at_level(logging.INFO):
            process = self._run(state_directory, document, [True, False], monkeypatch)
        first, second = (_fields(point) for point in _recorded_points(influx))
        assert (first["planned"], second["planned"]) == ("true", "false")
        assert float(second["i"]) == 1500.0 and float(second["demand"]) == 1500.0
        assert bridge.energised() == {"far": True, "near": True}
        assert (process.controller.started_from, process.controller.starting_integral) == ("plan", 1500.0)
        took = [record for record in caplog.records if "took over from its plan" in record.getMessage()]
        assert len(took) == 1

    def test_a_planned_cycle_does_not_announce_a_start(self, state_directory, influx, monkeypatch, caplog):
        """The PID is held at the plan's level every planned cycle, so nothing starts there."""
        with caplog.at_level(logging.INFO):
            self._run(state_directory, _planning(), [True, True, True], monkeypatch)
        assert not [record for record in caplog.records if "started from" in record.getMessage()]
        assert not [record for record in caplog.records if "took over" in record.getMessage()]

    @staticmethod
    def _free(document):
        document["output"].pop("min_transition_seconds", None)
        for spec in document["devices"].values():
            spec.pop("min_transition_seconds", None)
        return document

    def test_the_plan_takes_the_output_back_when_it_can_plan_again(self, state_directory, influx, monkeypatch):
        document = self._free(_planning())
        document["pid"].update({"kp": 0.0, "ki": 0.0, "starting_output": "0"})
        self._run(state_directory, document, [False, True], monkeypatch)
        first, second = (_fields(point) for point in _recorded_points(influx))
        assert (first["planned"], float(first["demand"])) == ("false", 0.0)
        assert (second["planned"], float(second["demand"])) == ("true", 1500.0)

    def test_the_plan_does_not_move_a_device_still_inside_its_minimum(
        self, state_directory, influx, bridge, monkeypatch
    ):
        """The PID has just switched both heaters off, and they may not switch again for a while:
        the plan's first step may only run what leaves them off, so it plans and commands that
        rather than a level the window would refuse."""
        document = _planning()
        document["output"]["min_transition_seconds"] = 600
        document["pid"].update({"kp": 0.0, "ki": 0.0, "starting_output": "0"})
        self._run(state_directory, document, [False, True], monkeypatch)
        second = _fields(_recorded_points(influx)[1])
        assert (second["planned"], float(second["demand"])) == ("true", 0.0)
        assert bridge.energised() == {"far": False, "near": False}


class TestTheModelSBias:
    """How far the model is off the plant, learned from each prediction error and planned with."""

    def _process(self, state_directory, document=None):
        state_directory.set_settings("controls", db="control_db")
        state_directory.write_control(document or _planning())
        return ControlProcess("conservatory", settings_file=state_directory.settings_file)

    def _cycles(self, process, influx, readings, start=NIGHT):
        try:
            for index, reading in enumerate(readings):
                influx.write_reading("conservatory_temperature", reading)
                process.cycle(dt=60, moment=start + datetime.timedelta(seconds=60 * index), sleep=_never_sleep)
        finally:
            process.guard.close()
            process.close()

    def test_a_room_colder_than_expected_moves_the_bias_down_and_is_recorded(self, state_directory, influx):
        """Both heaters on from 16 the model says lifts the room, and the room stays at 16: the
        error is negative every cycle, so the bias falls, and the next point records it."""
        process = self._process(state_directory)
        self._cycles(process, influx, [16.0, 16.0, 16.0])
        biases = [float(_fields(point)["model_bias"]) for point in _recorded_points(influx)]
        assert biases[0] == 0.0
        assert biases[2] < biases[1] < 0.0
        assert process.bias is not None
        assert process.bias.value == pytest.approx(biases[2])

    def test_the_bias_never_passes_what_the_devices_can_answer(self, state_directory, influx):
        """A room falling far faster than both heaters at full could ever answer: the estimate
        stops at what they can, rather than following the readings down."""
        process = self._process(state_directory)
        assert process.bias is not None
        bound = process.bias.bound
        self._cycles(process, influx, [16.0, -60.0, -140.0, -220.0])
        assert process.bias.value == pytest.approx(-bound)

    def test_it_survives_a_restart_however_long_ago_it_was_learned(self, state_directory, influx):
        """Kept through any idle gap, so a restart in one must keep it too: a day later, restored."""
        first = self._process(state_directory)
        self._cycles(first, influx, [16.0, 16.0, 16.0])
        assert first.bias is not None
        learned = first.bias.value
        assert learned < 0
        second = self._process(state_directory)
        second.transitions._clock = lambda: NIGHT.timestamp() + 86400
        try:
            assert second.bias is not None
            assert second.bias.value == pytest.approx(learned)
        finally:
            second.guard.close()
            second.close()

    def test_a_planned_cycle_records_where_it_took_the_reading_to_be_and_its_backoff(self, state_directory, influx):
        """Without model_noise there is nothing to filter by: the estimate is the reading."""
        process = self._process(state_directory)
        self._cycles(process, influx, [16.0, 16.2])
        points = [_fields(point) for point in _recorded_points(influx)]
        assert [float(point["estimate"]) for point in points] == [16.0, 16.2]
        assert all(float(point["backoff"]) >= 0.0 for point in points)

    def test_with_model_noise_the_plan_starts_from_the_filtered_reading(self, state_directory, influx):
        """A reading that jumps from one cycle to the next is weighed against what the model
        predicted: the plan starts between the two, nearer the prediction, and backs off."""
        document = _planning()
        document["model"]["noise"] = 0.01
        process = self._process(state_directory, document)
        self._cycles(process, influx, [16.0, 16.0, 16.6])
        points = [_fields(point) for point in _recorded_points(influx)]
        estimate = float(points[2]["estimate"])
        assert 16.0 < estimate < 16.3
        assert float(points[2]["backoff"]) > 0.0

    def test_the_filter_s_prediction_survives_a_restart(self, state_directory, influx):
        document = _planning()
        document["model"]["noise"] = 0.01
        first = self._process(state_directory, document)
        self._cycles(first, influx, [16.0, 16.0])
        second = self._process(state_directory, document)
        try:
            assert second._prior is not None
            assert second._prior[1] == pytest.approx(NIGHT.timestamp() + 120, abs=1)
        finally:
            second.guard.close()
            second.close()

    def test_a_failed_window_s_expectation_does_not_survive_a_restart(self, state_directory, influx):
        """The expectation reaches the file before its window runs; a window that then fails did
        not run as it assumed, so a restart must not learn from it."""
        first = self._process(state_directory)
        influx.write_reading("conservatory_temperature", 16.0)
        first.cycle(dt=60, moment=NIGHT, sleep=_never_sleep)
        kept = self._process(state_directory)
        assert kept._expected is not None
        kept.guard.close()
        kept.close()
        first._fail_safe(SourceConnectionError("the bridge went away mid-window"))
        first.guard.close()
        first.close()
        second = self._process(state_directory)
        try:
            assert second._expected is None
        finally:
            second.guard.close()
            second.close()

    def test_an_edit_that_cannot_change_it_keeps_it(self, state_directory, influx):
        """New gains, a new setpoint rule and new limits change what is chased, not the plant."""
        first = self._process(state_directory)
        self._cycles(first, influx, [16.0, 16.0, 16.0])
        assert first.bias is not None
        learned = first.bias.value
        edited = _planning(lower="19", cost="5", bias_hours=2)
        edited["pid"].update({"kp": 3.0, "ki": 0.1, "setpoint": "target + 1"})
        second = self._process(state_directory, edited)
        try:
            assert second.bias is not None
            assert second.bias.value == pytest.approx(learned)
        finally:
            second.guard.close()
            second.close()

    @pytest.mark.parametrize(
        "edit",
        [
            lambda document: document["model"]["devices"].update({"far": 8.0}),
            lambda document: document["devices"]["far"].update({"device": "another lamp"}),
            lambda document: document.update({"controls": "inside + 0"}),
        ],
        ids=["model", "device", "reading"],
    )
    def test_an_edit_to_the_model_or_the_plant_starts_it_afresh(self, state_directory, influx, caplog, edit):
        first = self._process(state_directory)
        self._cycles(first, influx, [16.0, 16.0, 16.0])
        assert first.bias is not None
        assert first.bias.value < 0
        document = _planning()
        edit(document)
        with caplog.at_level(logging.INFO):
            second = self._process(state_directory, document)
        try:
            assert second.bias is not None
            assert second.bias.value == 0.0
            assert "did not resume its model's bias" in caplog.text
        finally:
            second.guard.close()
            second.close()

    def test_it_is_learned_on_a_cycle_the_pid_decides_too(self, state_directory, influx, monkeypatch):
        """Whether the model describes the plant does not depend on planning succeeding."""

        def unreachable(*args, **kwargs):
            raise SourceConnectionError("InfluxDB refused the connection")

        process = self._process(state_directory)
        monkeypatch.setattr("johomu.control_process.stored_forecasts", unreachable)
        self._cycles(process, influx, [16.0, 16.0, 16.0])
        fields = [_fields(point) for point in _recorded_points(influx)]
        assert [point["planned"] for point in fields] == ["false"] * 3
        assert float(fields[2]["model_bias"]) != 0.0


class TestWhatTheModelExpectsNext:
    """`_expect_next` on its own, against a stand-in process holding only a model, so each kind
    of device and the missing-term case are pinned without a bridge to drive them."""

    @staticmethod
    def _expect(model, demand, before, driven, bindings=None):
        from types import SimpleNamespace

        process = SimpleNamespace(_planning_model=lambda: model, _expected=None, _estimate=None, _prior=None)
        ControlProcess._expect_next(process, 10.0, bindings or {}, NIGHT, demand, before, driven)  # pyright: ignore[reportArgumentType] - a stand-in holding only what _expect_next reads
        return process._expected

    def test_the_filtered_reading_is_stepped_the_same_way(self):
        """What the filter weighs the next reading against: its own estimate, not the reading."""
        from types import SimpleNamespace

        from johomu.plant_model import PlantModel

        model = PlantModel(constant=0.0, self_rate=0.0, devices={"heater": 2.0}, inputs={})
        demand = (self._dwell({"heater": True}, 900.0), self._dwell({"heater": False}, 2700.0))
        process = SimpleNamespace(_planning_model=lambda: model, _expected=None, _estimate=9.5, _prior=None)
        ControlProcess._expect_next(process, 10.0, {}, NIGHT, demand, {"heater": False}, {})  # pyright: ignore[reportArgumentType] - a stand-in holding only what _expect_next reads
        assert process._expected[0] == pytest.approx(10.5)
        assert process._prior == (pytest.approx(10.0), NIGHT.timestamp() + 3600, 3600)

    @staticmethod
    def _dwell(states, seconds):
        from types import MappingProxyType

        from johomu.staging import Dwell, Stage

        return Dwell(Stage(level=0.0, declared=0, states=MappingProxyType(states)), seconds)

    def test_a_driven_device_counts_at_the_value_it_was_set_to(self):
        from johomu.plant_model import PlantModel

        model = PlantModel(constant=0.0, self_rate=0.0, devices={"lamp": 0.1}, inputs={})
        demand = (self._dwell({"lamp": 40}, 1800.0), self._dwell({"lamp": 80}, 1800.0))
        expected, due, seconds = self._expect(model, demand, {"lamp": 40}, {"lamp": "brightness_pct"})
        # The value averaged over the hour is 60, and 0.1 an hour per unit lifts it 6.
        assert expected == pytest.approx(16.0)
        assert due == NIGHT.timestamp() + 3600
        assert seconds == 3600

    def test_a_switched_device_counts_at_its_share_of_the_window(self):
        from johomu.plant_model import PlantModel

        model = PlantModel(constant=0.0, self_rate=0.0, devices={"heater": 2.0}, inputs={})
        demand = (self._dwell({"heater": True}, 900.0), self._dwell({"heater": False}, 2700.0))
        expected, _due, _seconds = self._expect(model, demand, {"heater": False}, {})
        assert expected == pytest.approx(10.5)

    def test_a_term_the_window_does_not_give_leaves_no_expectation(self):
        """An input the model reads that this cycle did not bind: no expectation, so no error
        next cycle, rather than one worked out from a missing value."""
        from johomu.plant_model import PlantModel

        model = PlantModel(constant=0.0, self_rate=0.0, devices={"heater": 2.0}, inputs={"outside": 0.5})
        demand = (self._dwell({"heater": True}, 3600.0),)
        assert self._expect(model, demand, {"heater": False}, {}) is None


def _in_the_7_0_layout(document):
    """Return a current-layout document as 7.0 wrote it, moved key by key by hand.

    Written out here rather than taken from the product's own conversion, so a test comparing
    the two layouts does not check the conversion against itself.

    Args:
        document (dict): a document holding `controls`, `model` with device terms, and `acting`
            with a period, a rule and a safe state

    Returns:
        dict: the same control in the 7.0 layout
    """
    import copy

    old = {key: value for key, value in copy.deepcopy(document).items() if key not in ("controls", "acting", "model")}
    old["pid"]["input"] = document["controls"]
    model = document["model"]
    old["parameters"].update({"model_constant": model["constant"], "model_self": model["self"]})
    old["parameters"].update({f"model_device_{name}": value for name, value in model["devices"].items()})
    acting = document["acting"]
    old["active_period"] = copy.deepcopy(acting["period"])
    old["enable_when"] = acting["when"]
    old["safe_state"] = acting["safe_state"]
    return old


def _store_as_is(installation, name, document) -> None:
    """Write a control file without the harness's validation, which only accepts the current layout.

    Args:
        installation (Installation): the installation to write into
        name (str): the control's name
        document (dict): the document, written exactly as given
    """
    import yaml

    from johomu.controls import control_path

    with open(control_path(name, installation.settings_file), "w", encoding="utf-8") as handle:
        yaml.safe_dump(document, handle, sort_keys=False)


class TestADocumentInThe7_0Layout:
    """A 7.0 document runs unchanged, says which keys to move, and keeps its memory when moved."""

    @staticmethod
    def _planned():
        """Return a planned control using every moved key: a model, a window, a rule and a safe state.

        Returns:
            dict: the document, in the current layout
        """
        document = _planning()
        document["acting"] = {
            "period": {"from": "23:35", "to": "05:25", "end_state": "unenergised"},
            "when": "target > 0",
            "safe_state": "unenergised",
        }
        return document

    @staticmethod
    def _one_cycle(installation, bridge, influx):
        """Run one cycle of the stored control and return what it did.

        Args:
            installation (Installation): the installation holding the control
            bridge (StubBridge): the bridge it commands
            influx (StubInflux): the database it records to

        Returns:
            tuple: (every command each heater was sent, the cycle's recorded fields, its plan lines)
        """
        bridge.clear()
        before_points, before_plan = len(_recorded_points(influx)), len(_plan_points(influx))
        process = ControlProcess("conservatory", settings_file=installation.settings_file)
        try:
            assert process.cycle(dt=60, moment=NIGHT, sleep=_never_sleep)
        finally:
            process.guard.close()
            process.close()
        commands = {name: [command.state for command in bridge.commanded(name)] for name in ("far", "near")}
        (point,) = _recorded_points(influx)[before_points:]
        return commands, _fields(point), _plan_points(influx)[before_plan:]

    def test_it_runs_a_cycle_exactly_as_the_same_control_in_the_current_layout(
        self, state_directory, bridge, influx, caplog
    ):
        from johomu.controls import delete_control

        state_directory.set_settings("controls", db="control_db")
        current = self._planned()
        state_directory.write_control(current)
        with caplog.at_level(logging.WARNING):
            expected = self._one_cycle(state_directory, bridge, influx)
        assert "7.0" not in caplog.text, "a document in the current layout has nothing to move"
        assert expected[1]["planned"] == "true", "the cycle did not plan, so the model was never read"
        # Forgotten between the two, so the second starts as the first did rather than resuming it.
        delete_control("conservatory", state_directory.settings_file)
        _store_as_is(state_directory, "conservatory", _in_the_7_0_layout(current))
        caplog.clear()
        with caplog.at_level(logging.WARNING):
            assert self._one_cycle(state_directory, bridge, influx) == expected
        moved = [
            record.getMessage()
            for record in caplog.records
            if record.levelno == logging.WARNING and "7.0" in record.getMessage()
        ]
        expected_moves = [
            ("pid.input", "controls"),
            ("parameters.model_constant", "model.constant"),
            ("parameters.model_self", "model.self"),
            ("parameters.model_device_far", "model.devices.far"),
            ("parameters.model_device_near", "model.devices.near"),
            ("active_period", "acting.period"),
            ("enable_when", "acting.when"),
            ("safe_state", "acting.safe_state"),
        ]
        for old, new in expected_moves:
            said = [message for message in moved if f" {old} was read" in message]
            assert len(said) == 1, f"{old} must be reported exactly once, got {said}"
            assert "'conservatory'" in said[0] and f"move it to {new}" in said[0]
        assert len(moved) == len(expected_moves), moved

    def test_its_loop_memory_is_resumed_once_the_document_is_moved_to_the_current_layout(
        self, state_directory, bridge, caplog
    ):
        """Memory learned while the 7.0 file ran, then the file rewritten in the current layout
        as `save_control` over MCP would: the fingerprint is the same, so the loop resumes."""
        import yaml

        from johomu.controls import control_path, load_control, load_stored_control, save_control

        name = TestAControlResumesItsLoopOnStart._store(state_directory)
        current = load_stored_control(name, state_directory.settings_file)
        old = {key: value for key, value in current.items() if key not in ("controls", "acting")}
        old["pid"] = {"input": current["controls"], **current["pid"]}
        old["safe_state"] = current["acting"]["safe_state"]
        _store_as_is(state_directory, name, old)
        first = ControlProcess(name, settings_file=state_directory.settings_file)
        try:
            climb = TestAControlResumesItsLoopOnStart._spend(first, 5)
        finally:
            first.guard.stop("done")
            first.close()
        save_control(name, load_control(name, state_directory.settings_file), state_directory.settings_file)
        with open(control_path(name, state_directory.settings_file), encoding="utf-8") as handle:
            stored = yaml.safe_load(handle)
        assert "controls" in stored and "input" not in stored["pid"], "the file was not moved to the current layout"
        with caplog.at_level(logging.INFO):
            second = ControlProcess(name, settings_file=state_directory.settings_file)
        try:
            resumed = TestAControlResumesItsLoopOnStart._spend(second, 5)
        finally:
            second.guard.stop("done")
            second.close()
        assert climb[0] < climb[-1], "the first run did not have to climb, so this proves nothing"
        assert "resumed the loop" in caplog.text
        assert resumed[0] == pytest.approx(climb[-1], abs=1), "the moved document started from nothing"


class TestAValueForNow:
    """A cycle takes each input's value for now through the same lookup a plan's step uses:
    the reading where it is young enough, otherwise the freshest stored forecast covering now,
    and for a field naming a lead, the freshest forecast covering that long from now.

    The forecasts are the real OpenMeteo declarations with only InfluxDB's answers stubbed, and
    are built the way the collector stores them (``tests/test_lookup.py``).
    """

    # OpenMeteo forecasts the fields it collects, which are only temperature_2m unless listed.
    SECTION = {
        "latitude": 1,
        "longitude": 1,
        "fields": ["temperature_2m", "dew_point_2m"],
        "forecast_hours": [4, 8, 24],
    }

    @pytest.fixture
    def reading(self, installation, monkeypatch):
        """Return a function gathering with the reading and stored forecasts given."""
        import contextlib
        from types import SimpleNamespace

        from tests.test_lookahead import real_handler
        from tests.test_lookup import NOW, _stored
        from johomu import lookahead
        from johomu.openmeteo import OpenMeteo

        stored = _stored()
        asked = []

        @contextlib.contextmanager
        def handler(source, enabled, settings_file=None, instance=None):
            yield real_handler(OpenMeteo, self.SECTION)

        def history(session, settings, handler, field, start, end, limit, ahead=False):
            asked.append(field)
            lead = int(field.rsplit("_", 1)[1][:-1])
            return stored[lead]

        monkeypatch.setattr("johomu.control_process.source_handler", handler)
        monkeypatch.setattr(lookahead, "history_points", history)
        monkeypatch.setattr("johomu.control_process.input_max_age", lambda spec, settings: spec.get("max_age", 600))

        def gathered(field, age, max_age=600, fallback=None):
            document = conservatory()
            spec = {"source": "openmeteo", "field": field, "max_age": max_age}
            if fallback is not None:
                spec["fallback"] = fallback
            document["inputs"]["dew"] = spec

            def read(session, settings, spec, **kwargs):
                if spec["field"] == "conservatory_temperature":
                    return SimpleNamespace(value=16.0, timestamp=NOW, age=0.0, live=False)
                return SimpleNamespace(value=9.5, timestamp=NOW - age, age=age, live=False)

            monkeypatch.setattr("johomu.control_process.read_input", read)
            settings = {**installation.settings, "openmeteo": self.SECTION}
            forecast, fallbacks = {}, {}
            bindings = gather(
                document,
                settings,
                None,
                settings_file=installation.settings_file,
                now=NOW,
                fallbacks=fallbacks,
                forecast=forecast,
            )
            return bindings["dew"], forecast, fallbacks, asked

        return gathered

    def test_a_young_reading_is_used_and_no_forecast_is_read(self, reading):
        value, forecast, _, asked = reading("dew_point_2m", age=60)
        assert value == 9.5 and forecast == {} and asked == []

    def test_a_reading_past_its_max_age_gives_way_to_the_forecast_for_now(self, reading):
        value, forecast, fallbacks, _ = reading("dew_point_2m", age=3600, fallback=0)
        # The 4-hour lead's forecast for noon, which tests/test_lookup.py's values name.
        assert value == 4000.0 and fallbacks == {}
        assert forecast["dew"].lead == 4

    def test_a_look_ahead_field_is_the_freshest_forecast_that_long_from_now(self, reading):
        value, forecast, _, _ = reading("dew_point_2m_forecast_8h", age=0, max_age=10800)
        assert value == 8008.0 and forecast == {}

    def test_with_no_forecast_covering_now_a_stale_reading_still_fails_the_cycle_saying_so(self, reading, monkeypatch):
        from johomu import lookahead

        monkeypatch.setattr(lookahead, "history_points", lambda *args, **kwargs: [])
        with pytest.raises(RuleEvaluationError, match="past the 600s .* and no stored forecast covers now"):
            reading("dew_point_2m", age=3600)


def _reporting_control():
    from johomu.general import RepeatingProblem

    control = ControlProcess.__new__(ControlProcess)
    control.name = "room"
    control.document = {"inputs": {"dew": {"source": "openmeteo", "field": "dew_point_2m", "fallback": 0}}}
    control._problems = RepeatingProblem()
    return control


def _report_cycle(control, fallbacks, forecast):
    control._report_fallbacks(fallbacks, forecast)
    control._report_forecasts(forecast, fallbacks)


def test_a_forecast_giving_way_to_the_fallback_does_not_say_the_reading_returned(state_directory, caplog):
    from johomu.lookup import FORECAST, Value

    control = _reporting_control()
    caplog.set_level(logging.DEBUG)
    _report_cycle(control, {}, {"dew": Value(FORECAST, 9.0, lead=4)})
    caplog.clear()
    _report_cycle(control, {"dew": RuleEvaluationError("stale, and no stored forecast covers now")}, {})
    said = [record.getMessage() for record in caplog.records if record.levelno >= logging.INFO]
    assert said[0].startswith("Control 'room' is using the fallback 0 for input 'dew'")
    assert said[1:] == [
        "Control 'room' has no stored forecast covering now for input 'dew' any more (after 1 failure(s))"
    ]
    assert not any("again" in line for line in said)


def test_the_fallback_giving_way_to_a_forecast_does_not_say_the_reading_is_usable(state_directory, caplog):
    from johomu.lookup import FORECAST, Value

    control = _reporting_control()
    caplog.set_level(logging.DEBUG)
    _report_cycle(control, {"dew": RuleEvaluationError("stale, and no stored forecast covers now")}, {})
    caplog.clear()
    _report_cycle(control, {}, {"dew": Value(FORECAST, 9.0, lead=4)})
    said = [record.getMessage() for record in caplog.records if record.levelno >= logging.INFO]
    assert (
        said[0] == "Control 'room' has a stored forecast for input 'dew' in place of its fallback (after 1 failure(s))"
    )
    assert said[1].startswith("Control 'room' is using the 4h forecast for now for input 'dew'")
    assert len(said) == 2


def test_a_forecast_standing_in_for_a_stale_reading_is_reported_once_and_its_end_once(state_directory, caplog):
    from johomu.lookup import FORECAST, Value

    control = ControlProcess.__new__(ControlProcess)
    control.name = "room"
    control.document = {"inputs": {"dew": {"source": "openmeteo", "field": "dew_point_2m"}}}
    from johomu.general import RepeatingProblem

    control._problems = RepeatingProblem()
    caplog.set_level(logging.DEBUG)
    found = Value(FORECAST, 9.0, lead=4)
    control._report_forecasts({"dew": found})
    control._report_forecasts({"dew": found})
    control._report_forecasts({})
    control._report_forecasts({})
    said = [record for record in caplog.records if record.levelno >= logging.INFO]
    assert [record.getMessage() for record in said] == [
        "Control 'room' is using the 4h forecast for now for input 'dew', because its reading of 'dew_point_2m' is "
        "older than its max_age",
        "Control 'room' has a reading young enough for input 'dew' again (after 2 failure(s))",
    ]
