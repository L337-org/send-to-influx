"""The static scenarios: two real controls, one scripted fault each, invariants after.

Everything here runs real processes against the stub endpoints, and every assertion reads
either the bridge's own record of what it was commanded or the operating system's account
of what is running. Nothing asks the supervisor how it thinks it behaved.
"""

__author__ = "Gavin Lucas"
__copyright__ = "Copyright (C) 2026 Gavin Lucas"
__license__ = "MIT"

import dataclasses
import logging
import os
import signal
import sys
import threading
import time
from unittest.mock import patch
from collections import deque
from types import SimpleNamespace

import pytest
import yaml

from tests.harness import census, faults, invariants
from tests.harness.bridge import plug
from tests.harness.installation import conservatory
from johomu.exceptions import ConfigError
from johomu.general import enabled_sources
from johomu.transitions import transition_path
from johomu.supervision import (
    KILL_GRACE_SECONDS,
    SAFE_STATE_GRACE_SECONDS,
    Supervisor,
    _snapshot,
    stall_seconds,
)

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _enabled(installation):
    """Return the sources an installation's settings enable, as the service would pass them.

    Args:
        installation (Installation): the installation

    Returns:
        frozenset: the enabled source names
    """
    return enabled_sources(installation.settings)


def _refuse_to_spawn(*_args, **_kwargs):
    """Fail the way an unresolvable binary does.

    Args:
        *_args: ignored
        **_kwargs: ignored

    Raises:
        ConfigError: always
    """
    raise ConfigError("could not start 'johomu': no such file")


def _quick(name, devices, **overrides):
    """Return a control with a short window, its own devices, and no active period.

    Args:
        name (str): the control's name
        devices (dict): its devices section
        **overrides: further top-level keys

    Returns:
        dict: a control document
    """
    document = conservatory(name=name, **overrides)
    document["acting"] = {key: value for key, value in document["acting"].items() if key != "period"}
    document["devices"] = devices
    document["output"] = dict(
        document["output"],
        cycle_seconds=1,
        min_transition_seconds=1,
        stages=[
            {"level": 0, "set": {key: False for key in devices}},
            {"level": 1500, "set": {key: True for key in devices}},
        ],
    )
    return document


def _bend(installation, name) -> None:
    """Overwrite one control's document with something that will not parse.

    Args:
        installation (Installation): the installation holding the control store
        name (str): the control whose document to break
    """
    path = os.path.join(installation.state_dir, "controls", f"{name}.yaml")
    with open(path, "w", encoding="utf-8") as handle:
        handle.write("output: [not a control\n")


def _two_controls(installation):
    """Write two controls that share a bridge but no devices.

    Args:
        installation (Installation): the installation to write into

    Returns:
        tuple: the two control names
    """
    installation.bridge.lights["9"] = plug("porch-heater")
    installation.write_control(_quick("conservatory", {"far": {"source": "hue", "device": "far"}}))
    installation.write_control(_quick("porch", {"porch": {"source": "hue", "device": "porch-heater"}}))
    return "conservatory", "porch"


@pytest.fixture
def supervisor(state_directory):
    """Yield a supervisor over two real controls, stopped afterwards.

    Yields:
        Supervisor: with both controls written but not yet started
    """
    installation = state_directory
    names = _two_controls(installation)

    def argv_for(name):
        """Start a control from this checkout rather than the installed console script.

        Args:
            name (str): the control to start

        Returns:
            list: the command
        """
        return [
            sys.executable,
            "-m",
            "johomu",
            "--control",
            name,
            "--settings",
            installation.settings_file,
        ]

    running = Supervisor(
        names,
        settings_file=installation.settings_file,
        enabled=_enabled(installation),
        argv_for=argv_for,
        # A real backoff would make every test a minute long; what matters is that it grows,
        # which has its own test against the real one.
        backoff=lambda failures: 0.05 * failures,
    )
    try:
        yield running
    finally:
        running.stop_all()


def _wait_for(supervisor, kind, name=None, seconds=30):
    """Poll until an event of this kind arrives, or fail.

    Args:
        supervisor (Supervisor): the supervisor to poll
        kind (str): the event kind to wait for
        name (str or None): the control it must concern, or any
        seconds (float): how long to wait

    Returns:
        Event: the matching event

    Raises:
        AssertionError: it never arrived
    """
    # Events left over from a previous wait, kept on the supervisor so consecutive waits
    # read one stream rather than each starting fresh. One poll can produce several events -
    # a death and the restart that follows it land in the same pass whenever the backoff is
    # shorter than the safe-state command takes - and a helper that returned on the first
    # match and discarded the rest would leave the next wait looking for something that had
    # already happened. That is exactly what failed in CI and passed here: locally the safe
    # state is applied in under the 0.05s backoff, and under coverage on a CI runner a TLS
    # handshake is not.
    pending = getattr(supervisor, "_pending_events", None)
    if pending is None:
        pending = supervisor._pending_events = deque()
    deadline = time.monotonic() + seconds
    seen = []
    while time.monotonic() < deadline:
        pending.extend(supervisor.poll(timeout=0.2))
        while pending:
            event = pending.popleft()
            seen.append(f"{event.kind}:{event.name}")
            if event.kind == kind and (name is None or event.name == name):
                return event
    # The state of every child, not just the timeout. A supervisor that stopped restarting
    # says nothing about why from the outside, and a thirty-second timeout in CI with no
    # further detail is a message that has to be reproduced before it can be read - which
    # for a timing-dependent failure on somebody else's machine is the expensive case.
    now = time.monotonic()
    state = "; ".join(
        f"{child.name}: running={child.running} failures={child.failures} "
        f"restart_in={'-' if child.restart_at is None else f'{child.restart_at - now:.2f}s'} "
        f"silent_for={now - child.last_beat:.1f}s"
        for child in supervisor.children.values()
    )
    raise AssertionError(
        f"no {kind!r} event for {name or 'any control'} within {seconds}s. Saw: {seen or 'nothing'}. Children: {state}"
    )


class TestStartingAndWatching:
    def test_each_control_gets_its_own_process_and_beats(self, supervisor):
        supervisor.start_all()
        assert {child.process.pid for child in supervisor.children.values()} != {None}
        _wait_for(supervisor, "beat", "conservatory")
        _wait_for(supervisor, "beat", "porch")

    def test_a_stall_threshold_comes_from_the_control_s_own_window(self):
        """A control says nothing while it is spending a cycle, so a flat threshold shorter
        than the window would flag every slow control on every cycle."""
        assert stall_seconds({"output": {"cycle_seconds": 900}}) == 2700
        assert stall_seconds({"output": {"cycle_seconds": 1}}) == 30.0


class TestWhenOneDies:
    def test_the_parent_makes_the_devices_safe_itself(self, supervisor, bridge):
        """The child applies its own safe state on the way out, and a killed one did not get
        to. Commanding a device off twice is free; assuming somebody else did it is how a
        heater stays on."""
        supervisor.start_all()
        _wait_for(supervisor, "beat", "conservatory")
        bridge.lights[bridge.id_of("far")]["state"]["on"] = True
        supervisor.children["conservatory"].process.kill()
        _wait_for(supervisor, "died", "conservatory")
        assert bridge.energised()["far"] is False

    def test_it_comes_back(self, supervisor):
        supervisor.start_all()
        _wait_for(supervisor, "beat", "conservatory")
        first = supervisor.children["conservatory"].process.pid
        supervisor.children["conservatory"].process.kill()
        _wait_for(supervisor, "died", "conservatory")
        _wait_for(supervisor, "started", "conservatory")
        assert supervisor.children["conservatory"].process.pid != first

    def test_killing_one_leaves_the_other_controlling(self, supervisor, bridge):
        """Isolation, stated as what can actually be observed. The survivor keeps beating
        and keeps commanding its own device, and every state it settles into is one its own
        ladder declares.

        Not `untouched_since`: a *running* control commands its device every cycle, so
        "nobody touched it" is true only of a bystander that is idle. That invariant is for
        the idle case and this scenario is not it - the first version of this test asserted
        it anyway, passed alone and failed in a full run, which is the honest outcome for an
        assertion that was never true.

        What this cannot see is the parent making the *wrong* control safe, because
        everything-off is a rung of the survivor's ladder too. `make_safe` is tested
        directly for that below, where the question has a definite answer.
        """
        supervisor.start_all()
        _wait_for(supervisor, "beat", "conservatory")
        _wait_for(supervisor, "beat", "porch")
        supervisor.children["conservatory"].process.kill()
        _wait_for(supervisor, "died", "conservatory")
        _wait_for(supervisor, "beat", "porch")
        porch = {"porch": {"source": "hue", "device": "porch-heater"}}
        report = invariants.states_were_declared(bridge, _quick("porch", porch), settle=0.5)
        assert report.violations == [], report.violations

    def test_making_one_control_safe_touches_only_its_own_devices(self, supervisor, bridge):
        """The question the scenario above cannot answer: a parent that made every control
        safe after any death would be invisible at the bridge, because everything-off is a
        rung of every ladder."""
        bridge.lights[bridge.id_of("far")]["state"]["on"] = True
        bridge.lights[bridge.id_of("porch-heater")]["state"]["on"] = True
        bridge.clear()
        supervisor.make_safe("conservatory")
        assert [command.name for command in bridge.commanded()] == ["far"]
        assert bridge.energised()["porch-heater"] is True

    def test_a_control_that_stops_beating_is_killed_and_restarted(self, supervisor):
        """SIGSTOP: alive by every cheap test, holding its file descriptors, saying nothing.
        The case a heartbeat exists for."""
        supervisor.start_all()
        _wait_for(supervisor, "beat", "conservatory")
        child = supervisor.children["conservatory"]
        child.stall_seconds = 0.5
        with faults.stopped(child.process):
            event = _wait_for(supervisor, "stalled", "conservatory")
        assert "no heartbeat" in event.detail
        _wait_for(supervisor, "started", "conservatory")

    def test_one_that_ignores_the_stop_signal_is_killed_and_still_made_safe(self, supervisor, bridge, monkeypatch):
        """Shutdown asks politely first and must not rely on the answer.

        A stopped process cannot act on SIGTERM, so `stop_all` waits out its grace, kills it,
        and then makes its devices safe itself - the child's own guard never ran.
        """
        supervisor.start_all()
        _wait_for(supervisor, "beat", "conservatory")
        # Kept here because `stop_all` releases the child, which clears its process.
        process = supervisor.children["conservatory"].process
        bridge.lights[bridge.id_of("far")]["state"]["on"] = True
        monkeypatch.setattr("johomu.supervision.KILL_GRACE_SECONDS", 0.5)
        with faults.stopped(process):
            supervisor.stop_all()
        assert process.returncode == -signal.SIGKILL, "it was not killed, so this proves nothing"
        assert bridge.energised()["far"] is False, "a control killed at shutdown left its heater on"


class TestLettingGoOfAControlThatIsNotRunning:
    """A control can be disabled or deleted while it has no process: it died and its restart
    is waiting out a backoff. There is nothing to stop, so the supervisor makes its devices
    safe itself - and nothing tested that it does, because every disable and delete test acted
    on a control that was running."""

    @staticmethod
    def _dead_and_waiting(supervisor, bridge, monkeypatch):
        """Leave the conservatory control dead, with its restart refused, and its heater on.

        Args:
            supervisor (Supervisor): the supervisor over the two controls
            bridge (StubBridge): the stub bridge
            monkeypatch: to refuse the restart

        Returns:
            Child: the control, not running
        """
        supervisor.start_all()
        _wait_for(supervisor, "beat", "conservatory")
        monkeypatch.setattr(supervisor, "start", _refuse_to_spawn)
        supervisor.children["conservatory"].process.kill()
        _wait_for(supervisor, "died", "conservatory")
        child = supervisor.children["conservatory"]
        assert not child.running, "the control is still running, so this proves nothing"
        # On again after the parent made it safe for the death - somebody switched it back on
        # by hand, say - so the only thing that can turn it off now is the path under test.
        bridge.lights[bridge.id_of("far")]["state"]["on"] = True
        bridge.clear()
        return child

    def test_disabling_it_still_makes_its_devices_safe(self, supervisor, state_directory, bridge, monkeypatch):
        self._dead_and_waiting(supervisor, bridge, monkeypatch)
        state_directory.write_control(
            _quick("conservatory", {"far": {"source": "hue", "device": "far"}}, enabled=False)
        )
        supervisor.request_reload("conservatory")
        _wait_for(supervisor, "disabled", "conservatory")
        assert "conservatory" not in supervisor.children
        assert bridge.energised()["far"] is False, "a disabled control in backoff kept its heater on"
        assert "far" in [command.name for command in bridge.commanded()]

    def test_deleting_it_still_makes_its_devices_safe(self, supervisor, state_directory, bridge, monkeypatch):
        """Deleted, so the stored document is gone too and only the copy the process was
        started with says which devices it owned."""
        self._dead_and_waiting(supervisor, bridge, monkeypatch)
        os.remove(os.path.join(state_directory.state_dir, "controls", "conservatory.yaml"))
        supervisor.request_reload("conservatory")
        _wait_for(supervisor, "dropped", "conservatory")
        assert "conservatory" not in supervisor.children
        assert bridge.energised()["far"] is False, "a deleted control in backoff kept its heater on"
        assert "far" in [command.name for command in bridge.commanded()]


class TestADocumentThatChanged:
    """A control edited while it is running. The parent stops it with the signal the child
    already handles, and starts it again from the new document - so every assertion here is
    about a *deliberate* stop: what the bridge was commanded afterwards, and that nothing
    treated the exit as a failure."""

    def test_the_new_document_is_what_comes_back(self, supervisor, state_directory, bridge):
        """A second device, which the document it was started with could not name at all.
        Asserting on the pid alone would pass for a supervisor that restarted the control
        from the old document, which is the bug worth catching."""
        supervisor.start_all()
        _wait_for(supervisor, "beat", "conservatory")
        first = supervisor.children["conservatory"].process.pid
        bridge.lights["10"] = plug("spare-heater")
        state_directory.write_control(
            _quick(
                "conservatory",
                {"far": {"source": "hue", "device": "far"}, "spare": {"source": "hue", "device": "spare-heater"}},
            )
        )
        bridge.clear()
        supervisor.request_reload("conservatory")
        _wait_for(supervisor, "reloaded", "conservatory")
        _wait_for(supervisor, "beat", "conservatory")
        assert supervisor.children["conservatory"].process.pid != first
        assert "spare-heater" in {command.name for command in bridge.commanded()}
        # The operating system's account rather than the supervisor's. A reload that started
        # the new process without stopping the old one would satisfy every assertion above
        # and leave two controls commanding the same heater from different documents, which
        # is the one outcome worse than the edit not taking effect at all.
        with pytest.raises(ProcessLookupError):
            os.kill(first, 0)

    def test_it_is_not_counted_against_the_control(self, supervisor, caplog):
        """The whole point of a deliberate stop. Left to the ordinary death path, the exit
        would be an ERROR in the journal, a failure on the child, and a new document that
        waits out a backoff earned by the old one."""
        supervisor.start_all()
        _wait_for(supervisor, "beat", "conservatory")
        supervisor.children["conservatory"].failures = 4
        with caplog.at_level(logging.ERROR, logger="root"):
            supervisor.request_reload("conservatory")
            _wait_for(supervisor, "started", "conservatory")
        assert supervisor.children["conservatory"].failures == 0
        assert "conservatory" not in caplog.text

    def test_a_death_is_still_a_death(self, supervisor):
        """The other half of the same claim: the deliberate path must not have made every
        exit free. A control that is killed still counts a failure and still backs off."""
        supervisor.start_all()
        _wait_for(supervisor, "beat", "conservatory")
        supervisor.children["conservatory"].process.kill()
        _wait_for(supervisor, "died", "conservatory")
        assert supervisor.children["conservatory"].failures == 1

    def test_a_run_of_saves_restarts_it_once(self, supervisor):
        """A client saving three edits in a row should not stop and start a heater three
        times, and the document on disk now is the only one any of them was asking for."""
        supervisor.start_all()
        _wait_for(supervisor, "beat", "conservatory")
        for _ in range(3):
            supervisor.request_reload("conservatory")
        events = supervisor.poll(timeout=0.2)
        assert [event.kind for event in events].count("reloaded") == 1

    def test_a_newly_stored_control_is_taken_on(self, supervisor, state_directory, bridge):
        """Without this a control saved while the collector is running does nothing at all
        until somebody restarts the service, which is the surprise the restart-on-edit
        design exists to avoid."""
        bridge.lights["11"] = plug("study-heater")
        state_directory.write_control(_quick("study", {"study": {"source": "hue", "device": "study-heater"}}))
        assert "study" not in supervisor.children
        supervisor.request_reload("study")
        _wait_for(supervisor, "beat", "study")
        assert supervisor.children["study"].running

    def test_a_deleted_document_stops_the_control_and_forgets_it(self, supervisor, state_directory, bridge):
        """Forgets it *including its transition log*, which the name always claimed and the
        assertions did not check.

        A control asserts its safe state on the way out and that assertion records a
        transition, so a log removed when the document went was written straight back by the
        process being deleted - found on a real installation, where the file outlived the
        control by hours.  A later control taking the name reads it and holds devices frozen
        on the strength of what a different control did.
        """
        supervisor.start_all()
        _wait_for(supervisor, "beat", "conservatory")
        log = transition_path("conservatory", state_directory.settings_file)
        # Guarded, because a control that never recorded anything would make the assertion
        # below pass without the fix and without the bug.
        assert os.path.exists(log), "the control recorded no transition, so this proves nothing"
        os.remove(os.path.join(state_directory.state_dir, "controls", "conservatory.yaml"))
        supervisor.request_reload("conservatory")
        _wait_for(supervisor, "dropped", "conservatory")
        assert "conservatory" not in supervisor.children
        assert not os.path.exists(log), "the deleted control's transition log outlived it"
        _wait_for(supervisor, "beat", "porch")

    def test_a_deleted_document_still_makes_its_devices_safe(self, supervisor, state_directory, bridge):
        """The case the started-from copy exists for. The process is killed, so its own
        guard never ran, and the document is gone, so there is nothing on disk to read - the
        only description of which devices this control owned is the one the parent kept."""
        supervisor.start_all()
        _wait_for(supervisor, "beat", "conservatory")
        bridge.lights[bridge.id_of("far")]["state"]["on"] = True
        supervisor.children["conservatory"].process.kill()
        os.remove(os.path.join(state_directory.state_dir, "controls", "conservatory.yaml"))
        bridge.clear()
        supervisor.request_reload("conservatory")
        _wait_for(supervisor, "dropped", "conservatory")
        assert bridge.energised()["far"] is False
        # Not an exhaustive list: the other control is still running and commanding its own
        # device throughout. That `far` was commanded at all is the claim, because the only
        # thing that could have done it is the parent working from its kept copy.
        assert "far" in [command.name for command in bridge.commanded()]

    def test_a_document_that_will_not_read_leaves_the_control_running(self, supervisor, state_directory, caplog):
        """A half-finished hand edit is not a reason to stop a control that is holding a
        room at temperature. The next reload gets another go.

        Said at WARNING, not ERROR: nothing failed - refusing to kill a working control over
        a half-written file is the design working - but the operator's edit did not take
        effect, which is what wants their attention. The same situation at start-up says so
        at the same level, and the two disagreeing made one look worse than the other for no
        reason.
        """
        supervisor.start_all()
        _wait_for(supervisor, "beat", "conservatory")
        running = supervisor.children["conservatory"].process.pid
        _bend(state_directory, "conservatory")
        with caplog.at_level(logging.WARNING):
            supervisor.request_reload("conservatory")
            event = _wait_for(supervisor, "reload-failed", "conservatory")
        assert supervisor.children["conservatory"].process.pid == running
        assert "not valid YAML" in event.detail
        assert "still running the document it started with" in caplog.text
        assert not [r for r in caplog.records if r.levelno >= logging.ERROR], (
            "a control that kept working is not an error"
        )
        _wait_for(supervisor, "beat", "conservatory")

    def test_a_reload_that_fails_for_a_control_that_never_started_is_an_error(self, state_directory, caplog):
        """The other half of the case above, and the one an operator actually meets. A
        document that was already invalid when the supervisor started is skipped, so nothing
        is running; the operator then edits it to fix it and asks for a reload. Where the
        edit is still wrong, saying the control "is still running the document it started
        with" describes a process that does not exist and reads as though the loop is safely
        carrying on - so it says at ERROR that the control is still not running.

        Found on a real install: a control refused at start-up for a transition minimum
        longer than its cycle window, where every subsequent attempt to fix it would have
        been reported as a working control declining an edit.
        """
        installation = state_directory
        names = _two_controls(installation)
        _bend(installation, "conservatory")
        running = Supervisor(
            names,
            settings_file=installation.settings_file,
            enabled=_enabled(installation),
            argv_for=lambda name: [sys.executable, "-c", "pass"],
        )
        try:
            assert "conservatory" not in running.children, "an unreadable document is skipped at construction"
            with caplog.at_level(logging.DEBUG):
                running.request_reload("conservatory")
                event = _wait_for(running, "reload-failed", "conservatory")
            assert "not valid YAML" in event.detail
            assert "is still not running" in caplog.text
            assert "still running the document it started with" not in caplog.text
            assert [r for r in caplog.records if r.levelno >= logging.ERROR], "nothing is running, so this is an error"
        finally:
            running.stop_all()

    def test_an_ordinary_restart_picks_up_an_edit_nobody_announced(self, supervisor, state_directory):
        """A control can be edited by hand and then die on its own, with no reload asked for.
        The child re-reads its own document on the way up either way, so a parent still
        working from the copy it read at construction would hold a stall threshold computed
        from a cycle window that no longer exists - and kill the control for silence it is
        entitled to."""
        supervisor.start_all()
        _wait_for(supervisor, "beat", "conservatory")
        assert supervisor.children["conservatory"].stall_seconds == 30.0
        edited = _quick("conservatory", {"far": {"source": "hue", "device": "far"}})
        edited["output"]["cycle_seconds"] = 20
        state_directory.write_control(edited)
        supervisor.children["conservatory"].process.kill()
        _wait_for(supervisor, "died", "conservatory")
        _wait_for(supervisor, "started", "conservatory")
        assert supervisor.children["conservatory"].stall_seconds == 60.0

    def test_an_ordinary_restart_lets_go_of_a_device_the_control_gave_up(self, supervisor, state_directory, bridge):
        """The same staleness at the bridge rather than in an attribute. Making a control
        safe commands the devices its process was started with as well as the ones the file
        names now, so a parent holding a copy from before the edit would keep switching off
        a device this control no longer owns - and would do it to whichever control owns it
        next."""
        supervisor.start_all()
        _wait_for(supervisor, "beat", "conservatory")
        bridge.lights["13"] = plug("annexe-heater")
        state_directory.write_control(_quick("conservatory", {"annexe": {"source": "hue", "device": "annexe-heater"}}))
        supervisor.children["conservatory"].process.kill()
        _wait_for(supervisor, "died", "conservatory")
        _wait_for(supervisor, "started", "conservatory")
        _wait_for(supervisor, "beat", "conservatory")
        bridge.clear()
        supervisor.make_safe("conservatory")
        # Membership rather than an exact list: the other control is running throughout and
        # commands its own device on its own cycle. `far` is the claim - a parent still
        # holding the copy from before the edit would switch off a device this control has
        # given up, and would do it to whichever control owns it next.
        commanded = {command.name for command in bridge.commanded()}
        assert "annexe-heater" in commanded
        assert "far" not in commanded

    def test_a_start_that_cannot_re_read_keeps_the_copy_it_has_and_says_so(self, supervisor, state_directory, caplog):
        """A document that will not read does not stop the control being started: the child
        reads the same file and fails on it in its own process, where the restart path
        already handles it."""
        _bend(state_directory, "conservatory")
        with caplog.at_level(logging.WARNING):
            supervisor.start("conservatory")
        assert supervisor.children["conservatory"].running
        assert "still working from the document it last read" in caplog.text

    def test_a_start_that_cannot_re_read_and_has_no_copy_says_that_instead(self, supervisor, state_directory, caplog):
        """The same failure with nothing to fall back on, which is the case an operator
        actually needs woken up for: the parent has no description of this control's devices
        and cannot make them safe. Reachable because a control taken on by a reload is built
        with no document and its file was readable only a moment earlier.

        `document` is cleared by hand because that is the state `_reload` builds. Racing the
        window between its read and the start would be a race rather than a test.
        """
        _bend(state_directory, "conservatory")
        supervisor.children["conservatory"].document = None
        with caplog.at_level(logging.WARNING):
            supervisor.start("conservatory")
        assert "no description of this control at all" in caplog.text
        assert "still working from the document it last read" not in caplog.text

    def test_a_reload_asked_for_while_stopping_is_refused_and_says_so(
        self, supervisor, state_directory, bridge, caplog
    ):
        """The request arrives from another thread, so it can arrive during shutdown. It is
        refused rather than queued, because a control started after stop_all would outlive
        the supervisor with nothing watching it - and refused audibly, because a save that
        appears to have been accepted and was not is the worse failure.

        Asserted on the log rather than on a later poll: stop_all closes the selector, so
        there is no later poll to make. That is the shape of the real shutdown too, where
        the loop's own finally calls it and the loop has already ended.
        """
        supervisor.start_all()
        _wait_for(supervisor, "beat", "conservatory")
        supervisor.stop_all()
        bridge.lights["12"] = plug("late-heater")
        state_directory.write_control(_quick("late", {"late": {"source": "hue", "device": "late-heater"}}))
        with caplog.at_level(logging.DEBUG):
            supervisor.request_reload("late")
        assert "the supervisor is stopping" in caplog.text
        assert "late" not in supervisor.children


class TestNothingOneControlDoesUnsupervisesTheRest:
    """The floor under every specific fix. `make_safe` runs on the supervisor's own thread,
    inside its poll loop, and calls into a per-source handler and whatever library that
    handler uses. Anything unexpected from there used to escape make_safe, then _reap, then
    poll, and end the thread - leaving every other control with no heartbeat checking, no
    restart and no safe state on death."""

    def test_an_unexpected_failure_making_one_safe_does_not_end_the_loop(self, supervisor, monkeypatch, caplog):
        """A handler raising something that is neither of the two types the supervisor
        expects. AttributeError is the one that actually happened, from a capability that
        turned out not to be there."""
        supervisor.start_all()
        _wait_for(supervisor, "beat", "conservatory")

        def explode(*_args, **_kwargs):
            """Fail the way a handler with a missing capability did.

            Args:
                *_args: ignored
                **_kwargs: ignored

            Raises:
                AttributeError: always
            """
            raise AttributeError("'Speedtest' object has no attribute 'mcp_set_device_state'")

        monkeypatch.setattr("johomu.supervision.command_devices", explode)
        with caplog.at_level(logging.ERROR):
            supervisor.children["conservatory"].process.kill()
            _wait_for(supervisor, "died", "conservatory")

        assert "was unexpected" in caplog.text
        # The claim: the loop is still running and still supervising the other control.
        monkeypatch.undo()
        _wait_for(supervisor, "beat", "porch")
        _wait_for(supervisor, "started", "conservatory")

    def test_the_expected_failures_keep_their_own_message(self, supervisor, state_directory, bridge, caplog):
        """The broad catch must not swallow the two cases that have a precise thing to say.
        A bridge that cannot be reached is one the next restart will try again, and saying
        "unexpected" about it would send an operator looking for a defect."""
        supervisor.start_all()
        _wait_for(supervisor, "beat", "conservatory")
        with faults.unreachable(bridge):
            with caplog.at_level(logging.ERROR):
                supervisor.make_safe("conservatory")
        assert "Could not make control" in caplog.text
        assert "was unexpected" not in caplog.text


class TestTheRunAsAWhole:
    def test_nothing_leaks_across_a_kill_and_restart(self, supervisor):
        """A supervisor that leaked a descriptor or a zombie per restart would report itself
        healthy throughout, and the only place the truth exists is the kernel's accounting."""
        supervisor.start_all()
        _wait_for(supervisor, "beat", "conservatory")
        # Settled on both sides. A census taken while the stub bridge is still winding down
        # the connection that made a control's devices safe counts that thread and its
        # socket, and reports a handshake as a leak - which is what this test did in CI
        # while passing here, where descriptors are not counted at all.
        before = census.take(os.getpid())
        for _ in range(3):
            supervisor.children["conservatory"].process.kill()
            _wait_for(supervisor, "died", "conservatory")
            _wait_for(supervisor, "started", "conservatory")
            _wait_for(supervisor, "beat", "conservatory")
        invariants.check(invariants.nothing_leaked(before, census.quiet_after(before, os.getpid())))

    def test_stopping_leaves_nothing_running_and_nothing_energised(self, supervisor, bridge):
        supervisor.start_all()
        _wait_for(supervisor, "beat", "conservatory")
        _wait_for(supervisor, "beat", "porch")
        supervisor.stop_all()
        assert all(child.process is None for child in supervisor.children.values())
        invariants.check(invariants.devices_unenergised(bridge, ["far", "porch-heater"]))


class TestAControlThatExitsAsTheServiceStops:
    """``systemctl stop`` signals every process in the cgroup at once, so a control commonly exits
    inside the supervisor's pass that is already running when its stop event is set. That exit
    is the stop: no ERROR, nothing counted, no restart, and the devices still made safe."""

    def test_its_exit_is_not_a_death(self, supervisor, bridge, caplog):
        supervisor.start_all()
        _wait_for(supervisor, "beat", "conservatory")
        stop = threading.Event()
        supervisor._stop_event = stop
        stop.set()
        child = supervisor.children["conservatory"]
        bridge.lights[bridge.id_of("far")]["state"]["on"] = True
        caplog.set_level(logging.INFO)
        child.process.send_signal(signal.SIGTERM)
        deadline = time.monotonic() + 30
        while child.running and time.monotonic() < deadline:
            supervisor.poll(timeout=0.2)
        assert not child.running
        assert child.failures == 0 and child.restart_at is None
        assert not [record for record in caplog.records if record.levelno >= logging.ERROR]
        assert any("as the service stopped" in record.getMessage() for record in caplog.records)
        assert bridge.energised()["far"] is False
        # Well past any backoff: still not started again.
        for _ in range(5):
            supervisor.poll(timeout=0.1)
        assert not child.running

    def test_a_stop_signalled_to_every_process_at_once_logs_no_error_and_starts_nothing(
        self, supervisor, bridge, caplog
    ):
        """As systemd does it: the stop event set and every control sent SIGTERM together."""
        caplog.set_level(logging.INFO)
        stop = threading.Event()
        thread = threading.Thread(target=supervisor.run, args=(stop,), daemon=True)
        thread.start()
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline and not (
            supervisor.children and all(child.running for child in supervisor.children.values())
        ):
            time.sleep(0.1)
        time.sleep(1.0)
        started = []
        real_start = supervisor.start
        supervisor.start = lambda name: started.append(name) or real_start(name)
        pids = [child.process.pid for child in supervisor.children.values()]
        stop.set()
        for pid in pids:
            os.kill(pid, signal.SIGTERM)
        thread.join(timeout=60)
        assert not thread.is_alive()
        assert not [record for record in caplog.records if record.levelno >= logging.ERROR]
        assert started == []
        invariants.check(invariants.devices_unenergised(bridge, ["far", "porch-heater"]))


class TestTheBackoffItself:
    def test_it_grows_and_never_collapses(self):
        """Measured against the real backoff rather than the fast one the scenarios inject,
        because the property being claimed is about the real one."""
        from johomu.supervision import _default_backoff

        starts, moment = [], 0.0
        for failures in range(1, 6):
            moment += _default_backoff(failures)
            starts.append(moment)
        invariants.check(invariants.backoff_grew(starts, minimum=5))


class TestTheRestartDecisionItself:
    """The restart logic on its own, with no processes and a clock the test owns.

    The scenarios above prove the whole thing works; this proves *why*, deterministically,
    and is where a restart that quietly never fires shows up as a failure rather than as a
    thirty-second timeout in CI.
    """

    class _Clock:
        """A monotonic clock the test advances by hand."""

        def __init__(self):
            self.now = 1000.0

        def __call__(self):
            """Return the current reading.

            Returns:
                float: the reading
            """
            return self.now

    def _supervisor(self, state_directory, clock):
        """Return a supervisor over one control that will never really be started.

        Args:
            state_directory (Installation): the installation to read controls from
            clock (callable): the clock to use

        Returns:
            Supervisor: ready to have its children driven by hand
        """
        _two_controls(state_directory)
        return Supervisor(
            ["conservatory"],
            settings_file=state_directory.settings_file,
            enabled=_enabled(state_directory),
            argv_for=lambda name: ["/bin/true"],
            clock=clock,
            backoff=lambda failures: 10.0 * failures,
        )

    def test_a_control_whose_devices_were_unreachable_as_it_started_is_said_so_and_restarted(
        self, state_directory, caplog
    ):
        """Its exit status says why it went, where the pipe closing says only that it did."""
        from johomu.control_process import STARTING_STATE_EXIT

        clock = self._Clock()
        _two_controls(state_directory)
        supervisor = Supervisor(
            ["conservatory"],
            settings_file=state_directory.settings_file,
            enabled=_enabled(state_directory),
            argv_for=lambda name: ["/bin/sh", "-c", f"exit {STARTING_STATE_EXIT}"],
            clock=clock,
            backoff=lambda failures: 10.0 * failures,
        )
        child = supervisor.children["conservatory"]
        with patch.object(supervisor, "make_safe"), caplog.at_level(logging.ERROR):
            supervisor.start("conservatory")
            for _ in range(50):
                supervisor.poll(timeout=0.1)
                if child.process is None:
                    break
        assert child.process is None, "the control never exited"
        assert (
            "exited 3: its devices could not be reached to put them in their starting state. Restarting in 10s"
            in caplog.text
        )
        assert child.restart_at == clock.now + 10

    def test_a_control_is_restarted_once_its_backoff_has_passed(self, state_directory, monkeypatch):
        clock = self._Clock()
        supervisor = self._supervisor(state_directory, clock)
        child = supervisor.children["conservatory"]
        child.restart_at = clock.now + 10
        started = []
        monkeypatch.setattr(supervisor, "start", lambda name: started.append(name))

        supervisor.poll(timeout=0)
        assert started == [], "restarted before its backoff had passed"
        clock.now += 10
        supervisor.poll(timeout=0)
        assert started == ["conservatory"]

    def test_nothing_is_restarted_once_the_service_is_stopping(self, state_directory, monkeypatch):
        """A control whose exit was taken for a death just before the stop event was set has a
        restart due; once the event is set it is not started, however long the pass took."""
        clock = self._Clock()
        supervisor = self._supervisor(state_directory, clock)
        supervisor.children["conservatory"].restart_at = clock.now + 10
        started = []
        monkeypatch.setattr(supervisor, "start", lambda name: started.append(name))
        stop = threading.Event()
        supervisor._stop_event = stop
        stop.set()
        clock.now += 60
        supervisor.poll(timeout=0)
        assert started == []

    def test_a_stall_is_not_judged_once_the_service_is_stopping(self, state_directory, monkeypatch):
        """The stop ends every control that is left; killed here, a stall would be reported as
        the stop."""
        clock = self._Clock()
        supervisor = self._supervisor(state_directory, clock)
        child = supervisor.children["conservatory"]
        child.process = SimpleNamespace()
        child.last_beat = clock.now - 10 * child.stall_seconds
        killed = []
        monkeypatch.setattr(supervisor, "_kill", lambda stalled, reason: killed.append(stalled.name))
        stop = threading.Event()
        supervisor._stop_event = stop
        stop.set()
        supervisor.poll(timeout=0)
        assert killed == []
        stop.clear()
        supervisor.poll(timeout=0)
        assert killed == ["conservatory"], "the same stall is judged while the service runs"
        child.process = None

    def test_a_control_that_will_not_start_does_not_take_the_others_down(self, state_directory, monkeypatch):
        """One control that cannot be started is one control's problem. Letting the failure
        out of poll() would end the loop and with it every other control's supervision -
        one unstartable control taking the heating down with it."""
        clock = self._Clock()
        supervisor = self._supervisor(state_directory, clock)
        child = supervisor.children["conservatory"]
        child.restart_at = clock.now

        def refuse(name):
            """Fail to start, as an unresolvable binary would.

            Args:
                name (str): the control being started

            Raises:
                ConfigError: always
            """
            raise ConfigError("could not start 'johomu': no such file")

        monkeypatch.setattr(supervisor, "start", refuse)
        events = supervisor.poll(timeout=0)
        assert [event.kind for event in events] == ["start-failed"]
        # And it backs off rather than spinning on the failure every pass.
        assert child.restart_at > clock.now
        assert supervisor.poll(timeout=0) == []

    def test_a_failed_start_leaks_no_descriptor(self, state_directory, monkeypatch):
        """A restart that keeps failing would otherwise leak one descriptor per attempt, and
        a supervisor out of descriptors stops being able to start anything - the failure
        arriving long after the control that caused it."""
        supervisor = self._supervisor(state_directory, self._Clock())
        handed_out = []
        real_pipe = os.pipe

        def watched_pipe():
            """Hand out a pipe and remember both ends.

            Returns:
                tuple: the read and write descriptors
            """
            pair = real_pipe()
            handed_out.append(pair)
            return pair

        monkeypatch.setattr("johomu.supervision.os.pipe", watched_pipe)
        monkeypatch.setattr("johomu.supervision.spawn", _refuse_to_spawn)
        with pytest.raises(ConfigError):
            supervisor.start("conservatory")
        assert handed_out, "the test did not observe a pipe being made"
        for descriptor in handed_out[0]:
            with pytest.raises(OSError):
                os.fstat(descriptor)

    def test_running_out_of_descriptors_is_that_control_s_failure(self, state_directory, monkeypatch):
        """An OSError from os.pipe would go straight past the restart path, which handles
        this project's own types - one control's exhaustion becoming every control's
        outage. It arrives as a ConfigError, so the restart logic isolates it."""
        supervisor = self._supervisor(state_directory, self._Clock())

        def refuse():
            """Fail the way a process out of descriptors does.

            Raises:
                OSError: always
            """
            raise OSError(24, "Too many open files")

        monkeypatch.setattr("johomu.supervision.os.pipe", refuse)
        with pytest.raises(ConfigError, match="heartbeat pipe"):
            supervisor.start("conservatory")

    def test_a_control_with_no_restart_due_is_left_alone(self, state_directory, monkeypatch):
        clock = self._Clock()
        supervisor = self._supervisor(state_directory, clock)
        started = []
        monkeypatch.setattr(supervisor, "start", lambda name: started.append(name))
        clock.now += 10_000
        supervisor.poll(timeout=0)
        assert started == [], "started a control that had not been running"


class TestOneBadControlDocument:
    """A corrupt stored document is that control's problem. The supervisor is built inside
    the collector's own main process, so anything that escapes here takes the collection
    down with it - over a file nobody is using."""

    @pytest.mark.parametrize(
        "cycle",
        [
            pytest.param("soon", id="not-a-number"),
            pytest.param(True, id="a-bool-is-not-one-second"),
            pytest.param(float("nan"), id="nan"),
            pytest.param(float("inf"), id="inf"),
            pytest.param(0, id="zero"),
            pytest.param(-5, id="negative"),
        ],
    )
    def test_an_unusable_cycle_window_is_a_config_error_not_a_crash(self, cycle):
        with pytest.raises(ConfigError, match="cycle_seconds"):
            stall_seconds({"output": {"cycle_seconds": cycle}})

    def test_a_control_that_cannot_be_read_is_skipped_rather_than_fatal(self, state_directory, caplog):
        _two_controls(state_directory)
        with caplog.at_level(logging.ERROR):
            supervisor = Supervisor(
                ["conservatory", "nosuchcontrol"],
                settings_file=state_directory.settings_file,
                enabled=_enabled(state_directory),
            )
        assert list(supervisor.children) == ["conservatory"]
        assert "nosuchcontrol" in caplog.text and "skipped" in caplog.text


class TestADocumentThatIsNotTheRightShape:
    """A stored document parses as YAML and can still be any shape at all. Each wrong shape
    produces its own AttributeError or TypeError somewhere downstream, in a process that is
    also running the collector - so the check belongs where the document is read."""

    @pytest.mark.parametrize(
        "broken",
        [
            pytest.param({"output": "soon"}, id="output-is-a-string"),
            pytest.param({"devices": ["far"]}, id="devices-is-a-list"),
            pytest.param({"inputs": 7}, id="inputs-is-a-number"),
        ],
    )
    def test_it_is_skipped_rather_than_crashing_the_supervisor(self, state_directory, caplog, broken):
        _two_controls(state_directory)
        document = dict(conservatory(), **broken)
        path = os.path.join(state_directory.state_dir, "controls", "bent.yaml")
        with open(path, "w", encoding="utf-8") as handle:
            yaml.safe_dump(document, handle)
        with caplog.at_level(logging.ERROR):
            supervisor = Supervisor(
                ["conservatory", "bent"], settings_file=state_directory.settings_file, enabled=_enabled(state_directory)
            )
        assert list(supervisor.children) == ["conservatory"]
        assert "bent" in caplog.text

    def test_a_bent_document_falls_back_to_the_one_the_process_was_started_with(self, state_directory, bridge, caplog):
        """The path that runs when something has already gone wrong, and the file has been
        rewritten since the supervisor read it. Reading the file is how the parent learns
        about a device that has just been *added*; the copy the process was started with is
        how it still knows about the ones that were there all along. A bent file leaves only
        the second, and a heater is not left on because a YAML document lost its shape."""
        _two_controls(state_directory)
        supervisor = Supervisor(
            ["conservatory"], settings_file=state_directory.settings_file, enabled=_enabled(state_directory)
        )
        path = os.path.join(state_directory.state_dir, "controls", "conservatory.yaml")
        with open(path, "w", encoding="utf-8") as handle:
            yaml.safe_dump(dict(conservatory(), devices=["far"]), handle)
        bridge.lights[bridge.id_of("far")]["state"]["on"] = True
        bridge.clear()
        with caplog.at_level(logging.WARNING):
            supervisor.make_safe("conservatory")
        assert bridge.energised()["far"] is False
        assert [command.name for command in bridge.commanded()] == ["far"]
        assert "made safe from the document it was started with" in caplog.text

    def test_a_bent_document_with_nothing_to_fall_back_on_says_so_rather_than_raising(self, state_directory, caplog):
        """No supervised child means no started-from copy, so the file is the only
        description there was and there is now nothing to command."""
        _two_controls(state_directory)
        supervisor = Supervisor([], settings_file=state_directory.settings_file, enabled=_enabled(state_directory))
        path = os.path.join(state_directory.state_dir, "controls", "conservatory.yaml")
        with open(path, "w", encoding="utf-8") as handle:
            yaml.safe_dump(dict(conservatory(), devices=["far"]), handle)
        with caplog.at_level(logging.ERROR):
            supervisor.make_safe("conservatory")
        assert "made safe from nothing at all" in caplog.text


class TestFindingTheConsoleScript:
    """Where the supervisor looks for the thing it starts. On the packaged install the
    console script is not on the PATH at all - it lives in /opt/johomu/venv/bin and
    only johomu-set-credential is symlinked into /usr/sbin, while the unit sets no
    Environment=PATH. Resolving by name alone means no control ever starts there, and every
    test in this file passes anyway because a checkout has it on the PATH."""

    def test_it_looks_beside_the_running_interpreter_first(self, state_directory, tmp_path, monkeypatch):
        interpreter = tmp_path / "bin" / "python3"
        interpreter.parent.mkdir(parents=True)
        interpreter.touch()
        script = tmp_path / "bin" / "johomu"
        script.touch()
        monkeypatch.setattr("johomu.supervision.sys.executable", str(interpreter))
        _two_controls(state_directory)
        supervisor = Supervisor(
            ["conservatory"], settings_file=state_directory.settings_file, enabled=_enabled(state_directory)
        )
        assert supervisor._default_argv("conservatory")[0] == str(script)

    def test_it_falls_back_to_the_path_where_there_is_no_such_script(self, state_directory, tmp_path, monkeypatch):
        """A layout this does not know about is not a reason to refuse: the PATH is still
        where a console script usually is."""
        interpreter = tmp_path / "elsewhere" / "python3"
        interpreter.parent.mkdir(parents=True)
        interpreter.touch()
        monkeypatch.setattr("johomu.supervision.sys.executable", str(interpreter))
        _two_controls(state_directory)
        supervisor = Supervisor(
            ["conservatory"], settings_file=state_directory.settings_file, enabled=_enabled(state_directory)
        )
        assert supervisor._default_argv("conservatory")[0] == "johomu"


class TestStoppingTwice:
    """Two callers reach `stop_all` in an ordinary shutdown: the supervisor's own loop when
    SHUTDOWN is set, and the atexit handler covering a signal. It was idempotent by accident
    of the selector implementations rather than by anything in this code."""

    def test_the_second_call_closes_nothing_a_second_time(self, supervisor, bridge, monkeypatch):
        """Counted at the selector, because that is the only thing the second call would
        otherwise touch: every child is already stopped, so asserting no devices were
        commanded passes with or without the guard - which is what the first version of this
        test did.
        """
        supervisor.start_all()
        _wait_for(supervisor, "beat", "conservatory")
        closes = []
        real_close = supervisor._selector.close
        monkeypatch.setattr(supervisor._selector, "close", lambda: (closes.append(True), real_close())[1])

        supervisor.stop_all()
        supervisor.stop_all()
        assert len(closes) == 1, f"the selector was closed {len(closes)} times"
        assert all(child.process is None for child in supervisor.children.values())


class TestTheStatusSnapshot:
    def test_it_reports_a_control_that_has_never_started(self, state_directory):
        """`silent_for` is None rather than the age of the process: a control that has not
        started has not been silent, it has not been asked."""
        _two_controls(state_directory)
        supervisor = Supervisor(
            ["conservatory"], settings_file=state_directory.settings_file, enabled=_enabled(state_directory)
        )
        (status,) = supervisor.status()
        assert status.name == "conservatory"
        assert status.running is False
        assert status.pid is None
        assert status.silent_for is None

    def test_it_is_a_snapshot_rather_than_a_view(self, state_directory):
        """Frozen, and taken by value. A reader assembling a report out of the live child
        would describe a moment that never existed, because the supervisor's own thread
        rewrites it between one attribute read and the next."""
        _two_controls(state_directory)
        supervisor = Supervisor(
            ["conservatory"], settings_file=state_directory.settings_file, enabled=_enabled(state_directory)
        )
        (status,) = supervisor.status()
        supervisor.children["conservatory"].failures = 7
        assert status.failures == 0
        with pytest.raises(dataclasses.FrozenInstanceError):
            status.failures = 1  # pyright: ignore[reportAttributeAccessIssue] - the refusal at run time is what this asserts

    def test_an_unusable_control_is_absent_because_it_is_not_supervised(self, state_directory):
        """It was skipped at construction, so the supervisor has nothing to say about it.
        `list_controls` still lists it, from the store, which is the division of labour."""
        path = os.path.join(state_directory.state_dir, "controls", "bent.yaml")
        with open(path, "w", encoding="utf-8") as handle:
            yaml.safe_dump({"name": "bent"}, handle)
        supervisor = Supervisor(
            ["bent"], settings_file=state_directory.settings_file, enabled=_enabled(state_directory)
        )
        assert supervisor.status() == ()

    def test_every_field_is_read_once(self):
        """The supervisor's own thread clears `process` and `restart_at` as a control dies
        and starts again. A ternary that tests an attribute and then reads it again tests
        one value and uses another - `process` passing the None check and being None by the
        time `.pid` is asked for is an AttributeError on the MCP thread, which is one
        control's restart breaking every caller's listing.

        A child whose attributes change on every access, so a second read cannot be
        mistaken for the first.
        """

        class Flipping:
            """A child that answers differently each time it is asked."""

            name = "flip"

            def __init__(self):
                self.reads = {"process": 0, "restart_at": 0, "started_at": 0, "last_beat": 0, "failures": 0}

            @property
            def process(self):
                """Return a process the first time and None afterwards.

                Returns:
                    object or None: the stand-in process, then None
                """
                self.reads["process"] += 1
                return SimpleNamespace(pid=99) if self.reads["process"] == 1 else None

            @property
            def restart_at(self):
                """Return a deadline the first time and None afterwards.

                Returns:
                    float or None: the deadline, then None
                """
                self.reads["restart_at"] += 1
                return 12.0 if self.reads["restart_at"] == 1 else None

            @property
            def started_at(self):
                """Report a started control the first time and a never-started one after.

                Returns:
                    float: the start reading, then zero
                """
                self.reads["started_at"] += 1
                return 1.0 if self.reads["started_at"] == 1 else 0.0

            @property
            def last_beat(self):
                """Return a beat time the first time and something absurd afterwards.

                Returns:
                    float: the beat reading, then a value from the future
                """
                self.reads["last_beat"] += 1
                return 4.0 if self.reads["last_beat"] == 1 else 1e9

            @property
            def failures(self):
                """Return a count the first time and a different one afterwards.

                Returns:
                    int: the count, then a different count
                """
                self.reads["failures"] += 1
                return 2 if self.reads["failures"] == 1 else 99

        child = Flipping()
        status = _snapshot(child, now=10.0)
        assert child.reads == {"process": 1, "restart_at": 1, "started_at": 1, "last_beat": 1, "failures": 1}
        # Consistent with each other, because they came from the same read.
        assert status.running is True
        assert status.pid == 99
        assert status.restart_in == 2.0
        # `started_at` decided the branch and `last_beat` supplied the value, and the two
        # have to be from the same moment or the control is simultaneously never started
        # and beating.
        assert status.silent_for == 6.0
        assert status.failures == 2


class TestAnInstallationWithNoControlsYet:
    """The first control somebody creates has to start like any other.

    An empty store used to mean no supervisor at all - "a thread and a banner about nothing",
    which was true until the MCP write tools existed. After that it meant the create-and-run
    path could not work even once: the tool wrote the document, had nothing to send the
    reload to, and reported that a restart was needed. The first control is exactly the one
    an operator is watching, so it is the worst one to make them restart for.
    """

    @pytest.fixture
    def empty(self, state_directory):
        """Yield a supervisor started over a store with nothing in it.

        Yields:
            tuple: (the supervisor, the installation)
        """
        installation = state_directory

        def argv_for(name):
            """Start a control from this checkout rather than the installed console script.

            Args:
                name (str): the control to start

            Returns:
                list: the command
            """
            return [
                sys.executable,
                "-m",
                "johomu",
                "--control",
                name,
                "--settings",
                installation.settings_file,
            ]

        running = Supervisor(
            [],
            settings_file=installation.settings_file,
            enabled=_enabled(installation),
            argv_for=argv_for,
            backoff=lambda failures: 0.05 * failures,
        )
        try:
            yield running, installation
        finally:
            running.stop_all()

    def test_it_supervises_nothing_without_complaint(self, empty):
        supervisor, _installation = empty
        assert dict(supervisor.children) == {}
        assert supervisor.poll(timeout=0.1) == []

    def test_the_first_control_created_starts_without_a_restart(self, empty, bridge):
        """The whole point. A control written into an empty store and announced is taken on,
        started, and beats - with nothing restarted in between."""
        supervisor, installation = empty
        bridge.lights["12"] = plug("study-heater")
        installation.write_control(_quick("study", {"study": {"source": "hue", "device": "study-heater"}}))
        supervisor.request_reload("study")
        _wait_for(supervisor, "beat", "study")
        assert supervisor.children["study"].process is not None


class TestTwoEnabledControlsClaimingOneActuator:
    """The last line of the one-enabled-control-per-actuator rule.

    The MCP tools refuse to create or enable a second one and `--check-config` reports a
    pair, but neither runs when somebody edits two files by hand and restarts the service.
    This is the only place left before two loops start fighting over a heater.
    """

    @staticmethod
    def _install(state_directory, second_enabled=True):
        """Write two controls that both command the same device.

        Args:
            state_directory (Installation): the installation to write into
            second_enabled (bool): whether the second one is enabled

        Returns:
            Installation: the installation
        """
        shared = {"far": {"source": "hue", "device": "far"}}
        state_directory.write_control(_quick("aaa", dict(shared)))
        state_directory.write_control(_quick("bbb", dict(shared), enabled=second_enabled))
        return state_directory

    def test_only_one_is_supervised(self, state_directory, caplog):
        installation = self._install(state_directory)
        with caplog.at_level(logging.ERROR):
            supervisor = Supervisor(
                ["bbb", "aaa"], settings_file=installation.settings_file, enabled=_enabled(installation)
            )
        assert sorted(supervisor.children) == ["aaa"]
        assert "is not being started" in caplog.text
        assert supervisor.faulty == ["bbb"]

    def test_the_message_names_the_control_that_holds_it(self, state_directory, caplog):
        installation = self._install(state_directory)
        with caplog.at_level(logging.ERROR):
            Supervisor(["bbb", "aaa"], settings_file=installation.settings_file, enabled=_enabled(installation))
        assert "'aaa' is already enabled" in caplog.text

    def test_which_one_wins_does_not_depend_on_listing_order(self, state_directory):
        """An operator watching a heater needs the answer to hold still while they fix it."""
        installation = self._install(state_directory)
        forwards = Supervisor(["aaa", "bbb"], settings_file=installation.settings_file, enabled=_enabled(installation))
        backwards = Supervisor(["bbb", "aaa"], settings_file=installation.settings_file, enabled=_enabled(installation))
        assert sorted(forwards.children) == sorted(backwards.children) == ["aaa"]

    def test_a_disabled_duplicate_is_not_started_at_all(self, state_directory):
        """This test used to assert the opposite, on the reasoning that "the gate stops it
        actuating". The gate does not get the chance: a control process asserts its safe
        state before its first cycle, and the gate that reads `enabled` runs after that.

        So starting a disabled document commanded its devices off - and `save_control`
        deliberately stores a document clashing with a running control *disabled* rather
        than refusing it, which made a disabled replacement switch off the live control's
        heater the moment it arrived.
        """
        installation = self._install(state_directory, second_enabled=False)
        supervisor = Supervisor(
            ["aaa", "bbb"], settings_file=installation.settings_file, enabled=_enabled(installation)
        )
        assert sorted(supervisor.children) == ["aaa"]
        # Disabled is a choice, not a fault, so the service does not report it as one.
        assert supervisor.faulty == []

    def test_a_disabled_control_commands_nothing_at_all(self, state_directory):
        """The regression itself, at the bridge rather than at the children mapping.

        Its own device rather than the shared one, because two controls commanding one
        heater cannot be told apart at the far end - and the live control switching its own
        heater off is the loop working, which is exactly what an earlier version of this test
        mistook for the bug.
        """
        state_directory.bridge.lights["9"] = plug("porch-heater")
        state_directory.write_control(_quick("aaa", {"far": {"source": "hue", "device": "far"}}))
        state_directory.write_control(
            _quick("bbb", {"porch": {"source": "hue", "device": "porch-heater"}}, enabled=False)
        )
        supervisor = Supervisor(
            ["aaa", "bbb"], settings_file=state_directory.settings_file, enabled=_enabled(state_directory)
        )
        try:
            state_directory.bridge.clear()
            supervisor.start_all()
            _wait_for(supervisor, "beat", "aaa")
            commanded = [command.name for command in state_directory.bridge.commanded()]
            assert "porch-heater" not in commanded, f"the disabled control commanded its devices: {commanded}"
            assert "far" in commanded, "the enabled control did not run, so this proves nothing"
        finally:
            supervisor.stop_all()

    def test_enabling_it_starts_it_without_a_restart(self, state_directory):
        """What not starting it costs, and it costs nothing: enabling asks for a reload, and
        the reload path already takes on a control that was not a child before."""
        installation = self._install(state_directory, second_enabled=False)
        state_directory.write_control(_quick("bbb", {"porch": {"source": "hue", "device": "porch-heater"}}))
        state_directory.bridge.lights["9"] = plug("porch-heater")
        supervisor = Supervisor(["aaa"], settings_file=installation.settings_file, enabled=_enabled(installation))
        try:
            supervisor.start_all()
            supervisor.request_reload("bbb")
            _wait_for(supervisor, "reloaded", "bbb")
            assert "bbb" in supervisor.children
        finally:
            supervisor.stop_all()

    def test_disabling_a_running_control_stops_it_and_releases_its_devices(self, state_directory):
        """The other half. Disabling one is what it means to let go of the heaters, so a
        control disabled while it is running must not leave one on."""
        installation = self._install(state_directory, second_enabled=False)
        supervisor = Supervisor(["aaa"], settings_file=installation.settings_file, enabled=_enabled(installation))
        try:
            supervisor.start_all()
            _wait_for(supervisor, "beat", "aaa")
            installation.bridge.lights[installation.bridge.id_of("far")]["state"]["on"] = True
            installation.bridge.clear()
            state_directory.write_control(_quick("aaa", {"far": {"source": "hue", "device": "far"}}, enabled=False))
            supervisor.request_reload("aaa")
            _wait_for(supervisor, "disabled", "aaa")
            assert "aaa" not in supervisor.children
            assert installation.bridge.energised()["far"] is False, "a disabled control kept its heater on"
        finally:
            supervisor.stop_all()

    def test_controls_on_different_actuators_are_both_supervised(self, state_directory):
        state_directory.bridge.lights["9"] = plug("porch-heater")
        state_directory.write_control(_quick("aaa", {"far": {"source": "hue", "device": "far"}}))
        state_directory.write_control(_quick("bbb", {"porch": {"source": "hue", "device": "porch-heater"}}))
        supervisor = Supervisor(
            ["aaa", "bbb"], settings_file=state_directory.settings_file, enabled=_enabled(state_directory)
        )
        assert sorted(supervisor.children) == ["aaa", "bbb"]


class TestOneControlThatWillNotStart:
    """`start` raises where a pipe or a spawn fails, and `start_all` runs before `run`'s own
    try block - so a failure on one control propagated out of the supervisor thread and
    killed it, leaving any already-started controls spawned, actuating, and watched by
    nothing: no heartbeat read, no restart, no safe state on death. The collector carried on,
    so from the outside it looked like a working install."""

    def test_the_others_still_start(self, supervisor, monkeypatch):
        real = supervisor.start
        failed = []

        def refuse_the_first(name):
            """Fail the alphabetically first control and start the rest.

            Args:
                name (str): the control to start

            Raises:
                ConfigError: for the chosen control
            """
            if name == "conservatory" and not failed:
                failed.append(name)
                raise ConfigError("could not make a heartbeat pipe")
            return real(name)

        monkeypatch.setattr(supervisor, "start", refuse_the_first)
        supervisor.start_all()
        assert failed == ["conservatory"], "the failure never happened, so this proves nothing"
        assert supervisor.children["porch"].running, "one control's failure stopped another starting"

    def test_the_failure_is_counted_and_backed_off(self, supervisor, monkeypatch):
        """Handled as `_restart` already handles it, so a repeatedly unstartable control does
        not become a respawn loop."""
        monkeypatch.setattr(supervisor, "start", _refuse_to_spawn)
        supervisor.start_all()
        conservatory = supervisor.children["conservatory"]
        assert conservatory.failures == 1
        assert conservatory.restart_at is not None

    def test_it_does_not_escape_to_the_caller(self, supervisor, monkeypatch):
        """The whole point: this runs on the supervisor's own thread, outside any try block
        that would survive it."""
        monkeypatch.setattr(supervisor, "start", _refuse_to_spawn)
        supervisor.start_all()


class TestAnOmittedInstanceStillCounts:
    """`None` means "the first configured target", so a control omitting `instance` and one
    naming that bridge explicitly are the same actuator. A set intersection treated them as
    two, which let both start - the bypass this rule exists to prevent, spelled differently."""

    def test_only_one_of_the_two_spellings_starts(self, state_directory, caplog):
        state_directory.write_control(_quick("aaa", {"far": {"source": "hue", "device": "far"}}))
        state_directory.write_control(
            _quick("bbb", {"far": {"source": "hue", "device": "far", "instance": state_directory.bridge.host}})
        )
        with caplog.at_level(logging.ERROR):
            supervisor = Supervisor(
                ["aaa", "bbb"], settings_file=state_directory.settings_file, enabled=_enabled(state_directory)
            )
        assert sorted(supervisor.children) == ["aaa"]
        assert "is not being started" in caplog.text


class TestStoppingIsOnceOnlyUnderConcurrency:
    """Two threads can reach `stop_all`: the supervisor's own `finally` and the collector's
    exit handler. The handler joins the thread first, so ordinarily only one arrives - but
    that join is bounded, and on a wedged supervisor both would pass an unguarded
    `if not self._stopped` before either set it, then walk the same children terminating and
    releasing each one twice."""

    def test_deciding_to_stop_waits_on_the_lock(self, supervisor):
        """Proven by holding the lock and watching a caller block on it, rather than by
        racing two threads and hoping the interleaving shows up.

        The lock guards the decision and not the walk, deliberately: once a thread has won it
        is the only one doing the work, and holding it across the terminate would make a
        second caller wait on a child that may be wedged rather than return at once.
        """
        started, finished = threading.Event(), threading.Event()

        def stop():
            """Call stop_all from another thread."""
            started.set()
            supervisor.stop_all()
            finished.set()

        supervisor._stop_lock.acquire()
        caller = threading.Thread(target=stop, daemon=True)
        caller.start()
        try:
            assert started.wait(timeout=5), "the thread never ran"
            assert not finished.wait(timeout=0.3), "stop_all decided without taking the lock"
        finally:
            supervisor._stop_lock.release()
        assert finished.wait(timeout=10), "stop_all never completed once the lock was free"
        caller.join(timeout=5)

    def test_a_second_call_still_does_nothing(self, supervisor):
        """The behaviour the lock protects, which must survive the locking."""
        supervisor.stop_all()
        supervisor.stop_all()


class TestHowLongATeardownIsAllowed:
    """What the exit handler sizes its wait from.

    Two mistakes here have already cost a heater staying on. A fixed bound gave up part way
    through a sequential walk as soon as there was more than one control; then a bound
    counting only the kill grace was still short, because the walk also commands each
    control's safe state, which is a request to a bridge and the slower half of the pair.
    """

    def test_it_grows_with_the_number_of_controls(self, state_directory):
        state_directory.bridge.lights["9"] = plug("porch-heater")
        state_directory.write_control(_quick("aaa", {"far": {"source": "hue", "device": "far"}}))
        one = Supervisor(["aaa"], settings_file=state_directory.settings_file, enabled=_enabled(state_directory))
        state_directory.write_control(_quick("bbb", {"porch": {"source": "hue", "device": "porch-heater"}}))
        two = Supervisor(["aaa", "bbb"], settings_file=state_directory.settings_file, enabled=_enabled(state_directory))
        assert two.teardown_seconds() == 2 * one.teardown_seconds()

    def test_it_budgets_the_safe_state_command_and_not_only_the_kill(self, state_directory):
        """The walk kills the child *and then* commands its devices safe. Counting only the
        kill made this an underestimate on exactly the installations it was added for."""
        state_directory.write_control(_quick("aaa", {"far": {"source": "hue", "device": "far"}}))
        supervisor = Supervisor(["aaa"], settings_file=state_directory.settings_file, enabled=_enabled(state_directory))
        assert supervisor.teardown_seconds() > KILL_GRACE_SECONDS, "the safe-state command is not budgeted for"
        assert supervisor.teardown_seconds() == KILL_GRACE_SECONDS + SAFE_STATE_GRACE_SECONDS

    def test_an_empty_supervisor_still_gets_a_sensible_bound(self, state_directory):
        """A join of zero would report every shutdown as a timeout."""
        assert (
            Supervisor(
                [], settings_file=state_directory.settings_file, enabled=_enabled(state_directory)
            ).teardown_seconds()
            > 0
        )


class TestADisabledSource:
    """A source left out of ``sources:`` is switched off, even with its section in place."""

    def test_a_control_naming_one_is_not_started_and_the_others_are(self, state_directory, caplog):
        installation = state_directory
        names = _two_controls(installation)
        grid = _quick("grid", {"lamp": {"source": "hue", "device": "near"}})
        grid["inputs"]["grid_co2"] = {"source": "carbonintensity", "field": "intensity_actual"}
        installation.write_control(grid)
        installation.set_sources("hue", "openmeteo")
        with caplog.at_level(logging.ERROR):
            running = Supervisor(
                [*names, "grid"], settings_file=installation.settings_file, enabled=_enabled(installation)
            )
        assert sorted(running.children) == ["conservatory", "porch"]
        assert "Control 'grid' cannot be supervised" in caplog.text
        assert "source 'carbonintensity' is disabled" in caplog.text

    def test_a_restart_that_disables_it_still_makes_the_devices_safe(self, supervisor, state_directory, bridge):
        """The supervisor keeps the sources the service started with. Deciding afresh, it
        would refuse the safe state of the control it is stopping, and a heater switched on
        before the edit would stay on with no control left to turn it off."""
        state_directory.set_sources("openmeteo", "carbonintensity")
        bridge.lights[bridge.id_of("far")]["state"]["on"] = True
        bridge.clear()
        supervisor.make_safe("conservatory")
        assert [command.name for command in bridge.commanded()] == ["far"]
        assert bridge.energised()["far"] is False

    def test_a_source_enabled_since_the_service_started_is_still_made_safe(self, state_directory, bridge):
        """The other direction. Enabling a source needs no restart for a control saved over
        MCP to start on it, so the service's own set, taken before the edit, would refuse to
        make that control's devices safe once it died - leaving a heater on after a crash."""
        installation = state_directory
        installation.set_sources("openmeteo", "carbonintensity")
        running = Supervisor(
            [],
            settings_file=installation.settings_file,
            enabled=_enabled(installation),
            argv_for=lambda name: [sys.executable, "-c", "import time; time.sleep(30)"],
        )
        try:
            installation.set_sources("hue", "openmeteo", "carbonintensity")
            installation.write_control(_quick("conservatory", {"far": {"source": "hue", "device": "far"}}))
            running.request_reload("conservatory")
            _wait_for(running, "started", "conservatory")
            bridge.lights[bridge.id_of("far")]["state"]["on"] = True
            bridge.clear()
            running.make_safe("conservatory")
            assert [command.name for command in bridge.commanded()] == ["far"]
            assert bridge.energised()["far"] is False
        finally:
            running.stop_all()

    def test_settings_that_cannot_be_read_stop_the_start_with_one_clear_reason(
        self, supervisor, state_directory, caplog
    ):
        """Refused before the spawn, and said once: not a warning about re-reading a document
        followed by a start that never happens."""
        with open(state_directory.settings_file, "w", encoding="utf-8") as handle:
            handle.write("sources: [unclosed\n")
        with caplog.at_level(logging.WARNING):
            supervisor.start_all()
        assert {event.kind for event in supervisor.events} == {"start-failed"}
        assert all(child.process is None for child in supervisor.children.values())
        assert "was not started because its settings cannot be read" in caplog.text
        assert "could not be re-read before starting it" not in caplog.text

    def test_unreadable_settings_at_construction_are_said_once(self, state_directory, caplog):
        installation = state_directory
        names = _two_controls(installation)
        enabled = _enabled(installation)
        with open(installation.settings_file, "w", encoding="utf-8") as handle:
            handle.write("sources: [unclosed\n")
        with caplog.at_level(logging.ERROR):
            running = Supervisor(names, settings_file=installation.settings_file, enabled=enabled)
        assert running.children == {}
        assert caplog.text.count("No control can be supervised, because the settings cannot be read") == 1
        assert running.faulty == sorted(names)

    def test_the_service_s_own_list_is_the_one_used(self, state_directory, bridge):
        """Passed in by the service rather than read here, and honoured when it is."""
        installation = state_directory
        names = _two_controls(installation)
        running = Supervisor(names, settings_file=installation.settings_file, enabled=frozenset({"openmeteo"}))
        bridge.lights[bridge.id_of("far")]["state"]["on"] = True
        bridge.clear()
        running.make_safe("conservatory")
        assert bridge.commanded() == []
