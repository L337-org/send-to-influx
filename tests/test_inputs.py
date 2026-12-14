"""Tests for reading a control's inputs.

The live-fetch floor is the part with a decision behind it rather than a mechanism: it is
per source rather than per control, and it defaults to the source's own collection
interval. Both of those are properties a later change could quietly undo, so they are
asserted here rather than left to the design note.
"""

__author__ = "Gavin Lucas"
__copyright__ = "Copyright (C) 2025 Gavin Lucas"
__license__ = "MIT"

import ast
import logging
import os
import random
import signal

# Spawning a real holder is the point of these tests: the properties are the kernel's. The
# hygiene guard that routes process execution through johomu.process scopes itself to
# product code, so this import is within the rule rather than an exception to it.
import subprocess
import sys
import textwrap
import time

from contextlib import contextmanager
from unittest.mock import MagicMock

import pytest

from johomu.exceptions import ConfigError, SourceConnectionError, ToolParamError
from johomu.influx import InfluxWriteError
from johomu.inputs import (
    _usable_age,
    MAX_LOCK_BACKOFF,
    MIN_LOCK_BACKOFF,
    InputReading,
    _as_reading_value,
    _read_filters,
    fetch_lock,
    fetch_lock_path,
    handler_points,
    handler_reading,
    read_input,
    history_points,
    input_max_age,
    resolve_max_age,
    resolve_minimum_interval,
    source_handler,
    stored_reading,
)


class _EveryField(dict):
    """A field-type map that has every field: the ordinary case, where a field has been written."""

    def __contains__(self, key):
        return True


@pytest.fixture(autouse=True)
def _fields_have_been_written(monkeypatch):
    """Let a read that finds no point see its field as one that exists, unless a test says not.

    The never-written check asks InfluxDB, which these tests do not run; most of them are
    about something else and want the original "no point" failure.
    """
    from johomu.influx import MeasurementKeys

    monkeypatch.setattr(
        "johomu.inputs.discover_measurement_keys",
        lambda *a, **k: MeasurementKeys(field_types=_EveryField(), tag_keys=frozenset()),
    )


def _listed(reading):
    """Return a stored read as ``handler_points`` gives it: newest first, empty for none."""
    return [] if reading is None else [reading]


@contextmanager
def _never_held():
    """Stand in for a fetch lock another process is holding for longer than the budget."""
    yield False


def _holder_script(hold_seconds):
    """Return a script that takes the fetch lock, says so, and holds it.

    A real process rather than a thread: the properties being tested are the kernel's, and
    a thread in this interpreter would share the descriptor and prove nothing.
    """
    return textwrap.dedent(f"""
        import sys, time
        sys.path.insert(0, {os.path.dirname(os.path.dirname(os.path.abspath(__file__)))!r})
        from johomu.inputs import fetch_lock
        with fetch_lock("probe", budget=5) as held:
            print("held" if held else "gave-up", flush=True)
            time.sleep({hold_seconds})
        """)


def _start_holder(state_dir, hold_seconds):
    """Start a holder and return it once it reports the lock is taken.

    The child finds the lock through STATE_DIRECTORY in its environment, which is what a
    real control process does, so state_dir is passed as that rather than as an argument.
    """
    child = subprocess.Popen(
        [sys.executable, "-c", _holder_script(hold_seconds)],
        stdout=subprocess.PIPE,
        text=True,
        env={**os.environ, "STATE_DIRECTORY": str(state_dir), "PYTHONPATH": ""},
    )
    assert child.stdout is not None
    assert child.stdout.readline().strip() == "held"
    return child


class TestResolveMinimumInterval:
    def test_an_explicit_floor_wins(self):
        assert resolve_minimum_interval("hue", {"hue": {"interval": 300, "minimum_interval": 60}}) == 60.0

    def test_the_source_class_value_beats_the_collection_interval(self):
        """The class value describes what the far end tolerates; the interval describes how
        often this operator wants data. Reading the floor off the interval would be hours
        wrong in either direction - openmeteo ships at 900 and the API tolerates 600."""
        assert resolve_minimum_interval("openmeteo", {"openmeteo": {"interval": 21600}}) == 600.0

    def test_an_operator_override_beats_the_source_class(self):
        """Only the operator knows their own estate: a bridge on a congested network may
        want more room than the class assumes."""
        assert resolve_minimum_interval("hue", {"hue": {"interval": 300, "minimum_interval": 45}}) == 45.0

    def test_a_source_that_declares_nothing_falls_back_to_the_interval(self, monkeypatch):
        """No shipped source does - a hygiene test says so - but the fallback has to work
        for one under development, and it must not be silently zero."""
        handler = MagicMock()
        handler.MINIMUM_INTERVAL = None
        monkeypatch.setattr("johomu.inputs.source_class", lambda source: handler)
        assert resolve_minimum_interval("hue", {"hue": {"interval": 300}}) == 300.0

    def test_zero_is_a_floor_rather_than_a_missing_value(self):
        """Zero means "ask whenever a control wants it", which is right for a source that is
        cheap to read. A falsy check would silently substitute the interval instead."""
        assert resolve_minimum_interval("hue", {"hue": {"interval": 300, "minimum_interval": 0}}) == 0.0

    def test_the_floor_is_read_per_source(self):
        """The floor binds every control sharing a source, so it cannot come from one
        control's document: two controls each honouring 60 s still reach the device at 30 s
        combined. This test is the structural half of that - one settings document, two
        sources, two different answers."""
        settings = {"hue": {"interval": 300}, "openmeteo": {"interval": 1800, "minimum_interval": 1200}}
        assert resolve_minimum_interval("hue", settings) == 10.0
        assert resolve_minimum_interval("openmeteo", settings) == 1200.0

    def test_an_unknown_source_says_so_rather_than_asking_for_a_section(self):
        """A misspelled source is the likelier fault, and "add a 'huee' section" sends the
        reader off to write configuration for something that can never collect -
        validate_settings would refuse it too. Checked before the settings section for that
        reason."""
        with pytest.raises(ConfigError, match="not a known source"):
            resolve_minimum_interval("huee", {"huee": {"interval": 300}})

    def test_the_source_name_is_case_insensitive(self):
        """get_class() accepts any case and lowercases, and settings sections are
        canonically lowercase because validate_settings matches them against
        known_sources(). A control spec saying "Hue" must land on the same floor."""
        assert resolve_minimum_interval("Hue", {"hue": {"interval": 300, "minimum_interval": 60}}) == 60.0

    @pytest.mark.parametrize("settings", [{}, {"hue": None}, {"hue": "300"}, {"hue": []}])
    def test_a_source_without_a_usable_section_is_a_config_error(self, settings):
        """Including a section present but empty, which is what commenting out every field
        leaves behind and parses as null."""
        with pytest.raises(ConfigError, match="cannot resolve the minimum interval"):
            resolve_minimum_interval("hue", settings)

    def test_a_section_with_nothing_usable_names_the_setting_to_add(self, monkeypatch):
        """Only reachable for a source declaring no class value, since otherwise that
        answers first. The message still has to say what to write, because the reader is an
        operator looking at a journal line rather than at this code."""
        handler = MagicMock()
        handler.MINIMUM_INTERVAL = None
        monkeypatch.setattr("johomu.inputs.source_class", lambda source: handler)
        with pytest.raises(ConfigError, match="'hue.interval' is required"):
            resolve_minimum_interval("hue", {"hue": {"db": "x"}})

    @pytest.mark.parametrize("bad", [True, False, "60", None, [60]])
    def test_a_non_numeric_floor_is_refused(self, bad):
        """A bool included: `bool` subclasses `int`, so `minimum_interval: true` would otherwise
        behave as a one-second floor, which is not what typing `true` meant."""
        with pytest.raises(ConfigError, match="must be a number of seconds|is required"):
            resolve_minimum_interval("hue", {"hue": {"interval": 300, "minimum_interval": bad}})

    @pytest.mark.parametrize("bad", [float("nan"), float("inf"), float("-inf")])
    def test_a_non_finite_floor_is_refused(self, bad):
        """YAML .nan and .inf are floats, so type and sign checks both pass them, and
        neither fails loudly later - which is the problem. A nan floor compares False
        against any age, so the floor never holds and every cycle goes live; an inf floor
        compares True, so nothing ever does."""
        with pytest.raises(ConfigError, match="must be a finite number of seconds"):
            resolve_minimum_interval("hue", {"hue": {"interval": 300, "minimum_interval": bad}})

    def test_a_negative_floor_is_refused(self):
        with pytest.raises(ConfigError, match="must not be negative"):
            resolve_minimum_interval("hue", {"hue": {"interval": 300, "minimum_interval": -5}})

    def test_a_bad_interval_is_refused_when_it_is_the_fallback(self, monkeypatch):
        """The fallback path validates too. An unusable interval reaching a control as a
        floor of None would fail much later, somewhere less obvious."""
        handler = MagicMock()
        handler.MINIMUM_INTERVAL = None
        monkeypatch.setattr("johomu.inputs.source_class", lambda source: handler)
        with pytest.raises(ConfigError, match="'hue.interval' must be a number of seconds"):
            resolve_minimum_interval("hue", {"hue": {"interval": "300"}})


class TestAStoredReadIsScopedToItsInstance:
    """A control asking for one lock must not get the newest point across every lock.

    Hue and myenergi scope themselves through mcp_tag_filters and know their tag values
    better than this does - Hue's instance names a configured bridge, which is not the same
    string as the `host` tag its points carry. Nuki and Speedtest have an instance tag and
    no such override, so nothing scoped their reads at all.
    """

    def _filters(self, instance_tag, instance, own_filters):
        handler = MagicMock()
        handler.MCP_INSTANCE_TAG = instance_tag
        handler.instance = instance
        handler.mcp_tag_filters.return_value = own_filters
        return _read_filters(handler)

    def test_an_instance_tag_with_no_override_is_filled_in(self):
        assert self._filters("device", "Front_Door", {}) == {"device": "Front_Door"}

    def test_a_handler_that_scopes_itself_is_left_alone(self):
        """Hue's own filter is the resolved host; overwriting it with the instance name
        would query for a bridge identifier that no point carries."""
        assert self._filters("host", "bridge1", {"host": "a.example.com"}) == {"host": "a.example.com"}

    def test_a_handler_serving_no_instance_stays_unscoped(self):
        """Deliberately: an unqualified read still returns the whole estate."""
        assert self._filters("device", None, {}) == {}

    def test_a_source_with_no_instance_tag_is_untouched(self):
        assert self._filters(None, None, {"kind": "weather"}) == {"kind": "weather"}

    def test_the_filter_reaches_the_query(self, monkeypatch):
        """Through handler_reading, because the unit test above passes whether or not the
        helper is wired in - which is the shape of decorative test this branch keeps
        producing."""
        seen = {}

        def fake_build(measurement, filters, fields, limit=1, before=None):
            seen.update(filters=dict(filters))
            return "SELECT 1"

        handler = MagicMock()
        handler.MCP_MEASUREMENT = None
        handler.source = "nuki"
        handler.MCP_INSTANCE_TAG = "device"
        handler.instance = "Front_Door"
        handler.mcp_tag_filters.return_value = {}
        handler.source_settings = {"db": "x"}
        monkeypatch.setattr("johomu.inputs.build_latest_query", fake_build)
        monkeypatch.setattr("johomu.inputs.resolve_db", lambda *a: "db")
        monkeypatch.setattr("johomu.inputs.run_query", lambda *a: [])
        monkeypatch.setattr("johomu.inputs.single_series", lambda series: ([], []))
        handler_reading(None, SETTINGS, handler, "stateValue")
        assert seen["filters"] == {"device": "Front_Door"}


class TestASourceWhoseLiveReadCoversEveryInstance:
    """Nuki: every lock arrives over one MQTT subscription, so get_data returns
    {instance: {field: value}} rather than a flat mapping.

    Read as a flat mapping, every field looked absent - so a Nuki live read reported "no such
    field" and fell back to the stored value every time, silently, for the one source whose
    live read costs nothing on the wire.
    """

    def _nuki(self, monkeypatch, tmp_path, data, instance):
        monkeypatch.setenv("STATE_DIRECTORY", str(tmp_path))
        handler = _handler(data=data, instance_tag="device", covers_all=True)
        monkeypatch.setattr("johomu.inputs.handler_points", lambda *a, **k: _listed(None))
        monkeypatch.setattr("johomu.inputs.get_class", lambda *a, **k: handler)
        spec = {"source": "nuki", "field": "stateValue", "max_age": 900}
        if instance is not None:
            spec["instance"] = instance
        settings = {**SETTINGS, "nuki": {"interval": 300, "db": "x"}}
        return handler, settings, spec

    def test_the_named_instance_is_read_from_the_per_instance_payload(self, monkeypatch, tmp_path):
        data = {"Front_Door": {"stateValue": 1.0}, "Back_Door": {"stateValue": 3.0}}
        _, settings, spec = self._nuki(monkeypatch, tmp_path, data, "Back_Door")
        assert read_input(None, settings, spec, now=9600.0).value == 3.0

    def test_reading_one_without_an_instance_is_a_config_error(self, monkeypatch, tmp_path):
        """One live read covers every lock, so there is no single answer to give."""
        data = {"Front_Door": {"stateValue": 1.0}}
        _, settings, spec = self._nuki(monkeypatch, tmp_path, data, None)
        with pytest.raises(ConfigError, match="must name an instance"):
            read_input(None, settings, spec)

    def test_an_instance_that_has_not_reported_falls_back_rather_than_failing(self, monkeypatch, tmp_path):
        """Not a configuration fault - the lock may simply not have said anything yet - so
        it reads as no fields and takes the stored value, or raises if there is none."""
        data = {"Front_Door": {"stateValue": 1.0}}
        _, settings, spec = self._nuki(monkeypatch, tmp_path, data, "Side_Door")
        with pytest.raises(SourceConnectionError, match="no such field"):
            read_input(None, settings, spec)


class TestTheValueIsAlwaysANumber:
    """InputReading.value is annotated float, so it has to be one.

    InfluxDB fields can hold strings and booleans as well as numbers, and both the stored
    and live paths previously passed through whatever arrived - so the annotation was a
    claim rather than a contract.
    """

    @pytest.mark.parametrize(
        "raw,expected",
        [
            pytest.param(19.5, 19.5, id="float"),
            pytest.param(19, 19.0, id="int-becomes-float"),
            pytest.param(True, 1.0, id="bool-is-data-from-influx-meaning-one"),
            pytest.param(False, 0.0, id="bool-false-is-zero-not-missing"),
        ],
    )
    def test_a_number_or_a_boolean_reads_as_a_number(self, raw, expected):
        """A bool converts rather than being refused: InfluxDB has a boolean field type and
        a Hue plug's on/off state arrives through it, meaning exactly 1 or 0.

        That is the opposite of how a bool is treated in a stage's level:, where it is an
        operator typo. Same type, read differently, because the two arrive from different
        places - and that inconsistency is deliberate enough to be worth a test either side.
        """
        assert _as_reading_value(raw, "hue", "temperature") == expected

    @pytest.mark.parametrize("raw", ["19.5", None, [19.5], {"value": 19.5}])
    def test_anything_else_is_refused_rather_than_passed_on(self, raw):
        """There is no PID over a string. Handing the loop something it will fail on later,
        somewhere less obvious, is worse than refusing it here - and no retry fixes a field
        whose type is wrong, so it is a configuration fault."""
        with pytest.raises(ConfigError, match="which a control cannot act on"):
            _as_reading_value(raw, "hue", "temperature")

    def test_the_message_names_the_field_and_source(self):
        """The reader is an operator with a journal line, not this code."""
        with pytest.raises(ConfigError, match="field 'status' of source 'hue'"):
            _as_reading_value("locked", "hue", "status")

    def test_the_stored_path_enforces_it(self, monkeypatch):
        """Through handler_reading rather than the helper directly.

        The helper's own tests pass whether or not either read path calls it, so on their
        own they say nothing about the contract holding - which I checked by removing the
        call and watching them stay green.
        """
        monkeypatch.setattr("johomu.inputs.get_class", _reading_handler)
        monkeypatch.setattr("johomu.inputs.resolve_db", lambda *a: "db")
        monkeypatch.setattr("johomu.inputs.run_query", lambda *a: [])
        monkeypatch.setattr(
            "johomu.inputs.single_series",
            lambda series: (["time", "status"], [[1000, "locked"]]),
        )
        with pytest.raises(ConfigError, match="which a control cannot act on"):
            stored_reading(None, SETTINGS, "hue", "status")

    def test_the_live_path_enforces_it(self, monkeypatch, tmp_path):
        """And through read_input, because the live read is a second way in."""
        monkeypatch.setenv("STATE_DIRECTORY", str(tmp_path))
        handler = _handler(data={"status": "locked"})
        monkeypatch.setattr("johomu.inputs.handler_points", lambda *a, **k: _listed(None))
        monkeypatch.setattr("johomu.inputs.get_class", lambda *a, **k: handler)
        with pytest.raises(ConfigError, match="which a control cannot act on"):
            read_input(None, SETTINGS, {"source": "hue", "field": "status", "max_age": 900})


class TestTheDefaultMaxAge:
    """How long a source's readings stay worth acting on, per source.

    Separate from MINIMUM_INTERVAL on purpose: how often a source may be asked and how long
    its answer stays true are unrelated, and deriving one from the other is wrong at both
    ends of the range.
    """

    @pytest.mark.parametrize(
        "source,expected",
        [
            pytest.param("nuki", 900.0, id="event-driven-state-stays-true-until-something-happens"),
            pytest.param("hue", 900.0, id="liveness-of-the-bridge-rather-than-the-value-moving"),
            pytest.param("zappi", 300.0, id="live-power-where-a-stale-value-is-worse-than-none"),
            pytest.param("openmeteo", 3600.0, id="outdoor-conditions-move-slowly"),
            pytest.param("carbonintensity", 3600.0, id="half-hourly-settlement-periods"),
            pytest.param("speedtest", 86400.0, id="a-run-every-six-hours-still-describes-the-line"),
            pytest.param("octopus", 172800.0, id="data-is-a-day-behind-by-nature"),
        ],
    )
    def test_each_source_declares_its_own(self, source, expected):
        assert resolve_max_age(source, {}) == expected

    def test_an_operator_override_beats_the_source_default(self):
        """Staleness is partly a property of the estate: a class can say how fast dew point
        moves, but not that one bridge is on a flaky link. Without this an operator would
        have to edit every control document that reads the source."""
        assert resolve_max_age("hue", {"hue": {"interval": 300, "max_age": 120}}) == 120.0

    def test_an_input_declaring_its_own_max_age_beats_both(self, monkeypatch):
        """Three levels, most specific winning: the input, then the settings override, then
        the class."""
        stored = InputReading(value=1.0, timestamp=0.0, age=200.0, live=False)
        handler = _handler()
        monkeypatch.setattr("johomu.inputs.handler_points", lambda *a, **k: _listed(stored))
        monkeypatch.setattr("johomu.inputs.get_class", lambda *a, **k: handler)
        settings = {**SETTINGS, "carbonintensity": {"interval": 1800, "db": "x", "max_age": 100}}
        spec = {"source": "carbonintensity", "field": "intensity_actual", "max_age": 5000}
        # The input says 5000 and wins over the settings' 100, so 200s old is still fresh.
        assert read_input(None, settings, spec) is stored
        handler.get_data.assert_not_called()

    @pytest.mark.parametrize("bad", [float("nan"), "900", True, -1])
    def test_an_unusable_override_is_refused(self, bad):
        with pytest.raises(ConfigError, match="hue.max_age"):
            resolve_max_age("hue", {"hue": {"interval": 300, "max_age": bad}})

    def test_it_is_not_a_multiple_of_the_minimum_interval(self):
        """The property, not the numbers. Nuki may be asked as often as you like and its
        state stays true for hours; Octopus must not be asked often and its data is a day
        behind. Any formula relating the two gets at least one of them badly wrong."""
        assert resolve_minimum_interval("nuki", {"nuki": {"interval": 300}}) == 0.0
        assert resolve_max_age("nuki", {}) > 0, "a zero rate limit must not mean zero tolerance"
        assert resolve_max_age("octopus", {}) > 24 * 3600, "a day-behind feed must not read as stale"


class TestTheFetchLockSerialisesLiveFetches:
    """The lock exists so two controls crossing max_age together do not both go live.

    Every test here runs a real second process. A thread in this interpreter shares the
    file descriptor, and flock is per descriptor, so a threaded version of these tests
    would pass against code that locks nothing.
    """

    def test_an_uncontended_control_is_not_delayed(self, tmp_path, monkeypatch):
        """The holder proceeds immediately. A design that made everyone wait a little would
        put a delay on the common path to fix the rare one.

        Asserted as "never sleeps" rather than "took under 0.1s": the property is that the
        backoff path is not entered at all, and a wall-clock threshold would test how busy
        the machine is as much as what the code does.
        """
        monkeypatch.setenv("STATE_DIRECTORY", str(tmp_path))
        slept = []
        with fetch_lock("probe", budget=5, sleep=slept.append) as held:
            assert held
        assert slept == [], f"waited on an uncontended lock: {slept}"

    def test_a_second_process_waits_for_the_holder(self, tmp_path, monkeypatch):
        monkeypatch.setenv("STATE_DIRECTORY", str(tmp_path))
        holder = _start_holder(tmp_path, hold_seconds=0.75)
        try:
            started = time.monotonic()
            with fetch_lock("probe", budget=5) as held:
                waited = time.monotonic() - started
            assert held, "the waiter never got the lock the holder released"
            assert waited > 0.25, f"acquired after only {waited:.3f}s, so nothing was actually locked"
        finally:
            holder.wait(timeout=10)

    def test_the_kernel_releases_the_lock_when_the_holder_is_killed(self, tmp_path, monkeypatch):
        """The reason flock was chosen over a lock file carrying a PID.

        This subsystem is about processes being killed. A lock needing manual cleanup after
        a SIGKILL would be worse than the problem it solves, and no atexit handler runs
        here, so nothing in this project's own code releases it.
        """
        monkeypatch.setenv("STATE_DIRECTORY", str(tmp_path))
        holder = _start_holder(tmp_path, hold_seconds=30)
        # Both halves, or this passes against a lock that locks nothing: first prove the
        # holder really excludes us, and only then that killing it lets us straight in.
        with fetch_lock("probe", budget=0.2) as held:
            assert held is False, "the holder was not actually excluding anyone"
        holder.send_signal(signal.SIGKILL)
        holder.wait(timeout=10)
        started = time.monotonic()
        with fetch_lock("probe", budget=5) as held:
            assert held, "the lock outlived the process holding it"
        assert time.monotonic() - started < 1.0

    def test_a_control_gives_up_rather_than_waiting_for_a_wedged_fetch(self, tmp_path, monkeypatch):
        """Yields False instead of raising, because this is an ordinary outcome with a
        defined response: use the stored value, and fall to the safe state only if it is too
        old. One wedged fetch must not stall every control sharing the source."""
        monkeypatch.setenv("STATE_DIRECTORY", str(tmp_path))
        holder = _start_holder(tmp_path, hold_seconds=30)
        try:
            started = time.monotonic()
            with fetch_lock("probe", budget=0.5) as held:
                assert held is False
            assert time.monotonic() - started < 5
        finally:
            holder.send_signal(signal.SIGKILL)
            holder.wait(timeout=10)

    def test_each_wait_is_randomised_and_bounded(self, tmp_path, monkeypatch):
        """Randomised because the release is itself a synchronising event: a fixed interval
        would wake every waiter together and re-collide, which is what the lock is for.

        Driven through injected sleep and clock rather than by timing a real run, so the
        assertion is about the interval chosen rather than about how busy the machine is.
        """
        monkeypatch.setenv("STATE_DIRECTORY", str(tmp_path))
        holder = _start_holder(tmp_path, hold_seconds=30)
        slept = []
        elapsed = [0.0]

        def fake_sleep(seconds):
            slept.append(seconds)
            elapsed[0] += seconds

        try:
            with fetch_lock(
                "probe",
                budget=3,
                rng=random.Random(1),
                sleep=fake_sleep,
                monotonic=lambda: elapsed[0],
            ) as held:
                assert held is False
            assert len(slept) > 1, "gave up without retrying"
            assert len(set(slept)) > 1, "every wait was identical, so waiters would re-collide"
            assert all(wait <= MAX_LOCK_BACKOFF for wait in slept), slept
            # Every wait but the last sits in the band. The last is truncated to whatever
            # is left of the budget, so it can be shorter or zero: the budget is the
            # promise to the caller, and overshooting it to honour a minimum would break
            # the one that matters.
            assert all(wait >= MIN_LOCK_BACKOFF for wait in slept[:-1]), slept
            assert sum(slept) <= 3, "waited past the budget"
        finally:
            holder.send_signal(signal.SIGKILL)
            holder.wait(timeout=10)

    def test_locks_live_in_their_own_directory(self, tmp_path, monkeypatch):
        """Not loose in the state directory. Off systemd that directory is wherever
        settings.yaml is, which for a source checkout is the repository root, and a loose
        fetch-<source>.lock there is easy to commit by accident - one already was."""
        monkeypatch.setenv("STATE_DIRECTORY", str(tmp_path))
        path = fetch_lock_path("hue")
        assert os.path.dirname(path) == str(tmp_path / "locks")
        with fetch_lock("hue", budget=1) as held:
            assert held
        assert os.path.isdir(tmp_path / "locks"), "the lock directory was not created"
        assert not list(tmp_path.glob("fetch-*.lock")), "a lock file landed in the state directory itself"

    def test_the_lock_name_is_case_insensitive(self, tmp_path, monkeypatch):
        """Otherwise two controls naming the same source in different cases take two
        different locks and both go live, which is the one thing the lock exists to stop -
        and it fails silently, since each control sees a lock it always wins."""
        monkeypatch.setenv("STATE_DIRECTORY", str(tmp_path))
        assert fetch_lock_path("Hue") == fetch_lock_path("hue")

    def test_an_unopenable_lock_file_is_a_config_error_not_an_oserror(self, tmp_path, monkeypatch):
        """A bare OSError crossing this boundary breaks the documented contract and reaches
        an operator as a traceback instead of a message naming the file."""
        monkeypatch.setenv("STATE_DIRECTORY", str(tmp_path))
        # A directory where the lock file should be: open() cannot open it for writing.
        os.makedirs(os.path.join(tmp_path, "locks", "fetch-hue.lock"))
        with pytest.raises(ConfigError, match="cannot open the fetch lock"):
            with fetch_lock("hue", budget=1):
                pass

    def test_a_lock_that_cannot_work_is_reported_not_retried(self, tmp_path, monkeypatch):
        """Contention is EAGAIN, which arrives as BlockingIOError. Any other OSError means
        the lock is not working - a filesystem without flock support, a bad descriptor.

        Retried as if it were contention, that failure is indistinguishable from a busy
        lock: every control waits its whole budget, reports "busy", and carries on with
        serialisation silently off. A lock that appears to work and guarantees nothing is
        worse than one that says it cannot.
        """
        monkeypatch.setenv("STATE_DIRECTORY", str(tmp_path))
        monkeypatch.setattr("fcntl.flock", MagicMock(side_effect=OSError(45, "Operation not supported")))
        with pytest.raises(ConfigError, match="cannot lock .* to serialise live fetches of 'hue'"):
            with fetch_lock("hue", budget=5):
                pass

    @pytest.mark.parametrize(
        "name",
        [
            "../../../evil",
            "../../../../../../tmp/pwned",
            "a/b",
            "",
            ".",
            "-leading",
            "with space",
            "hue\n",
            "hue\nrm -rf",
        ],
    )
    def test_a_name_that_cannot_safely_be_a_filename_is_refused(self, name, tmp_path, monkeypatch):
        """A source name becomes part of a filename here, which is the same situation
        controls.py answers with an allow-list for a control name.

        Enough `..` segments escape the state directory entirely - the "fetch-" prefix
        absorbs one, so six reach /tmp from a default install, which I measured rather than
        assumed. read_input rejects an unknown source long before this, but these are public
        helpers and the tests call them with names that are not sources at all.
        """
        monkeypatch.setenv("STATE_DIRECTORY", str(tmp_path))
        with pytest.raises(ConfigError, match="becomes part of a filename"):
            fetch_lock_path(name)

    def test_a_lock_path_stays_inside_the_lock_directory(self, tmp_path, monkeypatch):
        """The property behind the allow-list, asserted rather than inferred from it."""
        monkeypatch.setenv("STATE_DIRECTORY", str(tmp_path))
        locks = os.path.normpath(os.path.join(tmp_path, "locks"))
        for name in ("hue", "probe", "carbonintensity"):
            assert os.path.normpath(fetch_lock_path(name)).startswith(locks + os.sep)

    def test_each_source_has_its_own_lock(self, tmp_path, monkeypatch):
        """Two controls reading different sources have no reason to wait for each other."""
        monkeypatch.setenv("STATE_DIRECTORY", str(tmp_path))
        assert fetch_lock_path("hue") != fetch_lock_path("openmeteo")
        holder = _start_holder(tmp_path, hold_seconds=30)
        try:
            with fetch_lock("openmeteo", budget=0.5) as held:
                assert held, "a lock on one source blocked a fetch of another"
        finally:
            holder.send_signal(signal.SIGKILL)
            holder.wait(timeout=10)


def _reading_handler(source, settings_file=None, instance=None):
    """A stand-in handler carrying only what a stored read asks of one.

    Every attribute the code reads is set explicitly, for the reason given on _handler: a
    MagicMock invents truthy values for anything unset, so an unset MCP_INSTANCE_TAG became
    a Mock used as a tag name and the query builder rejected it. That was this stub's turn
    to be caught by it, one round after the other one was.
    """
    handler = MagicMock()
    handler.MCP_MEASUREMENT = None
    handler.source = source
    handler.MCP_INSTANCE_TAG = None
    handler.instance = instance
    handler.mcp_tag_filters.return_value = {}
    handler.side_input_of.return_value = None
    handler.source_settings = {"db": "x"}
    return handler


def _recording_handler(seen=None):
    """Return a get_class stand-in that records what it was called with.

    One stub for every stored-read test. There were three inline copies, and when
    _read_filters started reading MCP_INSTANCE_TAG only two of them had been taught to set
    it - the third failed with a MagicMock used as a tag name, which is the same trap for
    the third time on this branch.

    Args:
        seen (dict or None): updated with the call's arguments, when given

    Returns:
        callable: a get_class replacement
    """

    def get_class(source, settings_file=None, instance=None):
        if seen is not None:
            seen.update(source=source, settings_file=settings_file, instance=instance)
        return _reading_handler(source, settings_file, instance)

    return get_class


def _handler(live=True, timeout: float = 5, data=None, fails=None, timestamp=None, instance_tag=None, covers_all=False):
    """A stand-in source handler for the live-fetch path.

    Every attribute the code reads is set explicitly. A MagicMock invents truthy values for
    anything it is not given, so leaving MCP_INSTANCE_TAG and
    MCP_LIVE_STATE_COVERS_ALL_INSTANCES unset silently put every test down the per-instance
    branch - which is how eight of them started failing at once when that branch was added.
    """
    handler = MagicMock()
    handler.MCP_LIVE_STATE = live
    handler.MCP_INSTANCE_TAG = instance_tag
    handler.MCP_LIVE_STATE_COVERS_ALL_INSTANCES = covers_all
    handler.FORECAST_HEADER = None
    handler.side_input_of.return_value = None
    handler.source_settings = {"timeout": timeout}
    handler.timestamp = timestamp
    if fails is not None:
        handler.get_data.side_effect = fails
    else:
        handler.get_data.return_value = data or {}
    return handler


SETTINGS = {
    # Every source the tests below read from, because a control refuses a source that is not
    # in this list - see TestADisabledSourceIsNeverBuilt.
    "sources": ["hue", "nuki", "carbonintensity"],
    "hue": {"interval": 300, "db": "x"},
    "influx": {"url": "http://x", "user": "u", "password": "p"},
}
SPEC = {"source": "hue", "field": "temperature", "max_age": 900}


class TestStoredReading:
    def test_an_unusable_field_name_is_a_config_error_not_a_tool_error(self, monkeypatch):
        """The identifier check refuses a control character and says ToolParamError, because
        its other caller is an MCP tool taking a model's argument. Here the name came from a
        control document, so it is a configuration fault: stop, and no retry helps. A caller
        catching ConfigError to mean "stop" would otherwise miss it entirely.
        """
        monkeypatch.setattr("johomu.inputs.get_class", _recording_handler())
        with pytest.raises(ConfigError, match="unusable field"):
            stored_reading(None, SETTINGS, "hue", "temp\nDROP MEASUREMENT hue")

    def test_a_field_named_time_is_refused_rather_than_guessed(self):
        """A result carries its timestamp in a column called "time", so a field of that name
        gives two columns with one name and nothing to tell them apart. Reading the wrong
        one yields an age rather than an error, and a wrong age is the single thing a
        control must not be handed quietly.

        The project already assumes this cannot happen - annotate_rows lands on the field
        column by its fallback rather than by choosing it - so this makes the assumption
        loud instead of leaving it implicit.
        """
        with pytest.raises(ConfigError, match="cannot read a field named 'time'"):
            stored_reading(None, SETTINGS, "hue", "time")

    def test_the_wrapper_escapes_even_if_the_inner_message_stops_doing_so(self, monkeypatch):
        """What the outer !r is actually for, which is not what it first looks like.

        Today the field name is escaped before it reaches this wrapper: _validate_identifier
        quotes it, so a newline never arrives raw. Writing this test the obvious way - pass
        a field containing a newline, assert the message has none - therefore passes with or
        without the outer quoting and proves nothing. It did exactly that, which is why it
        is written this way instead.

        The outer quoting guards against the inner message format changing, so the test has
        to supply an inner exception whose text is genuinely raw.
        """
        monkeypatch.setattr("johomu.inputs.get_class", _recording_handler())
        monkeypatch.setattr(
            "johomu.inputs.build_latest_query",
            MagicMock(side_effect=ToolParamError("invalid field name: temp\nDROP MEASUREMENT hue")),
        )
        with pytest.raises(ConfigError) as raised:
            stored_reading(None, SETTINGS, "hue", "temperature")
        assert "\n" not in str(raised.value), str(raised.value)

    def test_the_settings_file_reaches_the_handler(self, monkeypatch):
        """Otherwise the handler loads the default settings.yaml while the caller passes a
        different document, and the two disagree about which database to read - invisible
        until someone runs with -s, and then wrong rather than broken."""
        seen = {}

        monkeypatch.setattr("johomu.inputs.get_class", _recording_handler(seen))
        monkeypatch.setattr("johomu.inputs.resolve_db", lambda *a: "db")
        monkeypatch.setattr("johomu.inputs.run_query", lambda *a: [])
        monkeypatch.setattr("johomu.inputs.single_series", lambda series: ([], []))
        stored_reading(None, SETTINGS, "hue", "temperature", "bridge1", "/etc/other.yaml")
        assert seen == {"source": "hue", "settings_file": "/etc/other.yaml", "instance": "bridge1"}


class TestReadInput:
    """InfluxDB first, and the device only when the stored value is too old to use."""

    def test_a_fresh_stored_value_never_touches_the_device(self, monkeypatch):
        stored = InputReading(value=19.5, timestamp=1000.0, age=100.0, live=False)
        handler = _handler()
        monkeypatch.setattr("johomu.inputs.handler_points", lambda *a, **k: _listed(stored))
        monkeypatch.setattr("johomu.inputs.get_class", lambda *a, **k: handler)
        assert read_input(None, SETTINGS, SPEC) is stored
        handler.get_data.assert_not_called()

    def test_a_stale_stored_value_is_refreshed_and_written_back(self, monkeypatch, tmp_path):
        """The write-back is what makes the database the shared state: without it the next
        control to ask would go to the device too, and the floor would bind nothing."""
        monkeypatch.setenv("STATE_DIRECTORY", str(tmp_path))
        stored = InputReading(value=19.5, timestamp=0.0, age=5000.0, live=False)
        handler = _handler(data={"temperature": 21.0, "humidity": 55.0})
        monkeypatch.setattr("johomu.inputs.handler_points", lambda *a, **k: _listed(stored))
        monkeypatch.setattr("johomu.inputs.get_class", lambda *a, **k: handler)
        reading = read_input(None, SETTINGS, SPEC, now=9999.0)
        # Age 0 because this handler set no timestamp of its own; see the two tests below.
        assert (reading.value, reading.live, reading.age) == (21.0, True, 0.0)
        handler.send_data.assert_called_once_with({"temperature": 21.0, "humidity": 55.0}, timestamp=int(9999.0))

    def test_the_minimum_interval_beats_a_shorter_max_age(self, monkeypatch):
        """A control wanting fresher data than the source's floor allows gets the stored
        value anyway. Deciding otherwise would let one control's document set the rate at
        which every other control's source is polled."""
        stored = InputReading(value=19.5, timestamp=0.0, age=120.0, live=False)
        handler = _handler()
        monkeypatch.setattr("johomu.inputs.handler_points", lambda *a, **k: _listed(stored))
        monkeypatch.setattr("johomu.inputs.get_class", lambda *a, **k: handler)
        # 120s old and the control wants 60s, but carbonintensity's floor is 900: the grid
        # publishes half-hourly, so asking sooner spends someone else's capacity for nothing.
        settings = {**SETTINGS, "carbonintensity": {"interval": 1800, "db": "x"}}
        spec = {"source": "carbonintensity", "field": "intensity_actual", "max_age": 60}
        assert read_input(None, settings, spec) is stored
        handler.get_data.assert_not_called()

    def test_the_recheck_after_the_lock_avoids_touching_the_device(self, monkeypatch, tmp_path):
        """Whoever held the lock has almost certainly just written the value. Re-reading
        before fetching is what turns a queue of waiters into one device read."""
        monkeypatch.setenv("STATE_DIRECTORY", str(tmp_path))
        stale = InputReading(value=19.5, timestamp=0.0, age=5000.0, live=False)
        fresh = InputReading(value=21.0, timestamp=9990.0, age=9.0, live=False)
        handler = _handler()
        readings = iter([stale, fresh])
        monkeypatch.setattr("johomu.inputs.handler_points", lambda *a, **k: _listed(next(readings)))
        monkeypatch.setattr("johomu.inputs.get_class", lambda *a, **k: handler)
        assert read_input(None, SETTINGS, SPEC) is fresh
        handler.get_data.assert_not_called()

    def test_a_busy_lock_falls_back_to_the_stored_value(self, monkeypatch, tmp_path, caplog):
        """One wedged fetch must not stall every control sharing the source. The value
        comes back stale and the control decides; the log says why it is stale."""
        monkeypatch.setenv("STATE_DIRECTORY", str(tmp_path))
        stored = InputReading(value=19.5, timestamp=0.0, age=5000.0, live=False)
        handler = _handler()
        monkeypatch.setattr("johomu.inputs.handler_points", lambda *a, **k: _listed(stored))
        monkeypatch.setattr("johomu.inputs.get_class", lambda *a, **k: handler)
        monkeypatch.setattr("johomu.inputs.fetch_lock", lambda *a, **k: _never_held())
        with caplog.at_level("WARNING"):
            assert read_input(None, SETTINGS, SPEC) is stored
        handler.get_data.assert_not_called()
        assert "fetch lock" in caplog.text

    def test_a_source_with_no_live_read_is_never_fetched(self, monkeypatch):
        """Octopus is a day behind and Speedtest is expensive: going live would cost
        something and return nothing fresher."""
        stored = InputReading(value=19.5, timestamp=0.0, age=5000.0, live=False)
        handler = _handler(live=False)
        monkeypatch.setattr("johomu.inputs.handler_points", lambda *a, **k: _listed(stored))
        monkeypatch.setattr("johomu.inputs.get_class", lambda *a, **k: handler)
        assert read_input(None, SETTINGS, SPEC) is stored
        handler.get_data.assert_not_called()

    def test_a_failed_live_read_degrades_to_the_stored_value(self, monkeypatch, tmp_path, caplog):
        """An unreachable device and a stale-but-readable one get the same response from
        the control, so they must not differ in whether this raises."""
        monkeypatch.setenv("STATE_DIRECTORY", str(tmp_path))
        stored = InputReading(value=19.5, timestamp=0.0, age=5000.0, live=False)
        handler = _handler(fails=SourceConnectionError("bridge unreachable"))
        monkeypatch.setattr("johomu.inputs.handler_points", lambda *a, **k: _listed(stored))
        monkeypatch.setattr("johomu.inputs.get_class", lambda *a, **k: handler)
        with caplog.at_level("WARNING"):
            assert read_input(None, SETTINGS, SPEC) is stored
        assert "Live read" in caplog.text

    def test_no_stored_point_and_a_failed_fetch_raises(self, monkeypatch, tmp_path):
        """Nothing to return and nothing to fall back to. Returning None here would make
        "no reading" indistinguishable from a reading of zero at the call site."""
        monkeypatch.setenv("STATE_DIRECTORY", str(tmp_path))
        handler = _handler(fails=SourceConnectionError("bridge unreachable"))
        monkeypatch.setattr("johomu.inputs.handler_points", lambda *a, **k: _listed(None))
        monkeypatch.setattr("johomu.inputs.get_class", lambda *a, **k: handler)
        with pytest.raises(SourceConnectionError, match="no value available for 'temperature'"):
            read_input(None, SETTINGS, SPEC)

    def test_a_live_reading_carries_the_point_s_own_time_not_the_time_we_asked(self, monkeypatch, tmp_path):
        """get_data() sets handler.timestamp where the reading is older than the request -
        Nuki does, Octopus does - and send_data writes the point at that same value.

        Reporting age 0 would disagree with what InfluxDB then holds, and would tell a
        control that an hour-old reading was brand new. Freshly fetched is not the same
        thing as fresh.
        """
        monkeypatch.setenv("STATE_DIRECTORY", str(tmp_path))
        handler = _handler(data={"temperature": 21.0}, timestamp=6000)
        monkeypatch.setattr("johomu.inputs.handler_points", lambda *a, **k: _listed(None))
        monkeypatch.setattr("johomu.inputs.get_class", lambda *a, **k: handler)
        reading = read_input(None, SETTINGS, SPEC, now=9600.0)
        assert (reading.timestamp, reading.age, reading.live) == (6000.0, 3600.0, True)

    def test_the_stored_point_and_the_returned_reading_share_one_timestamp(self, monkeypatch, tmp_path):
        """send_data's own fallback is int(time.time()), evaluated later and separately, so
        leaving it to decide meant the point in InfluxDB and the reading returned here could
        carry different times and a freshness check could straddle them.

        The clock is also read after the fetch rather than before: get_data can take seconds
        against a slow API, and a moment captured beforehand dates the point earlier than it
        is.
        """
        monkeypatch.setenv("STATE_DIRECTORY", str(tmp_path))
        handler = _handler(data={"temperature": 21.0})
        monkeypatch.setattr("johomu.inputs.handler_points", lambda *a, **k: _listed(None))
        monkeypatch.setattr("johomu.inputs.get_class", lambda *a, **k: handler)
        reading = read_input(None, SETTINGS, SPEC, now=9600.5)
        written_at = handler.send_data.call_args.kwargs["timestamp"]
        assert written_at == 9600, "the point should be written at the moment it was read"
        assert reading.timestamp == float(written_at), "the reading must match what was stored"

    def test_a_live_reading_with_no_handler_timestamp_is_now(self, monkeypatch, tmp_path):
        """The ordinary case: the handler read the device and the point is the moment."""
        monkeypatch.setenv("STATE_DIRECTORY", str(tmp_path))
        handler = _handler(data={"temperature": 21.0}, timestamp=None)
        monkeypatch.setattr("johomu.inputs.handler_points", lambda *a, **k: _listed(None))
        monkeypatch.setattr("johomu.inputs.get_class", lambda *a, **k: handler)
        reading = read_input(None, SETTINGS, SPEC, now=9600.0)
        assert (reading.timestamp, reading.age) == (9600.0, 0.0)

    def test_a_non_finite_timeout_cannot_hang_the_wait_loop(self, monkeypatch, tmp_path):
        """The worst of the non-finite cases, and the reason the timeout goes through the
        same validation as the floor. fetch_lock's deadline comparison is False forever
        against a nan, so a contended control would wait for ever - a hang, in the
        subsystem whose entire design is about processes not hanging.
        """
        monkeypatch.setenv("STATE_DIRECTORY", str(tmp_path))
        stored = InputReading(value=19.5, timestamp=0.0, age=5000.0, live=False)
        handler = _handler(timeout=float("nan"))
        monkeypatch.setattr("johomu.inputs.handler_points", lambda *a, **k: _listed(stored))
        monkeypatch.setattr("johomu.inputs.get_class", lambda *a, **k: handler)
        with pytest.raises(ConfigError, match="'hue.timeout' must be a finite number"):
            read_input(None, SETTINGS, SPEC)

    def test_a_failed_write_back_still_returns_the_reading(self, monkeypatch, tmp_path, caplog):
        """The value in hand is good; only the record of it failed.

        An outage never raises here - the writer holds those points - so what reaches this is a
        point that cannot be written at all. Raising would still throw away a fresh reading, and
        the caller's response to a failed read is the safe state, so the heating would go off
        while the temperature it was holding was perfectly well known. It goes in the log.
        """
        monkeypatch.setenv("STATE_DIRECTORY", str(tmp_path))
        handler = _handler(data={"temperature": 21.0})
        handler.send_data.side_effect = InfluxWriteError("cannot contain a newline")
        monkeypatch.setattr("johomu.inputs.handler_points", lambda *a, **k: _listed(None))
        monkeypatch.setattr("johomu.inputs.get_class", lambda *a, **k: handler)
        with caplog.at_level("WARNING"):
            reading = read_input(None, SETTINGS, SPEC, now=9600.0)
        assert (reading.value, reading.live) == (21.0, True)
        assert "write back" in caplog.text

    def test_an_absent_max_age_takes_the_source_default_not_a_multiple_of_its_rate_limit(self, monkeypatch):
        """Nuki is the case that killed the first attempt.

        Its minimum interval is 0, because reading an MQTT subscription sends nothing. Any
        multiple of that is 0, so every stored reading was instantly too old: the control
        would have live-fetched every cycle and, once max_age drives the fail-safe, sat in
        it for ever. A lock unchanged for a hundred seconds is not stale.
        """
        stored = InputReading(value=1.0, timestamp=0.0, age=100.0, live=False)
        handler = _handler()
        monkeypatch.setattr("johomu.inputs.handler_points", lambda *a, **k: _listed(stored))
        monkeypatch.setattr("johomu.inputs.get_class", lambda *a, **k: handler)
        settings = {**SETTINGS, "nuki": {"interval": 300, "db": "x"}}
        assert read_input(None, settings, {"source": "nuki", "field": "Front_Door_stateValue"}) is stored
        handler.get_data.assert_not_called()

    def test_an_input_without_a_max_age_falls_back_to_the_source_floor(self, monkeypatch):
        """max_age is optional in a control document, so requiring it here would make
        --check-config pass a control that then failed at runtime. An input declaring no
        tolerance of its own gets the source's floor, which is as fresh as anything can ask
        for."""
        stored = InputReading(value=19.5, timestamp=0.0, age=120.0, live=False)
        handler = _handler()
        monkeypatch.setattr("johomu.inputs.handler_points", lambda *a, **k: _listed(stored))
        monkeypatch.setattr("johomu.inputs.get_class", lambda *a, **k: handler)
        # 120s old against carbonintensity's 900s floor: inside it, so no live read.
        settings = {**SETTINGS, "carbonintensity": {"interval": 1800, "db": "x"}}
        spec = {"source": "carbonintensity", "field": "intensity_actual"}
        assert read_input(None, settings, spec) is stored
        handler.get_data.assert_not_called()

    @pytest.mark.parametrize("bad", [float("inf"), float("nan"), True, "900"])
    def test_a_non_finite_max_age_cannot_make_an_input_permanently_fresh(self, monkeypatch, bad):
        """The third duration in the same expression, and the one left bare. An .inf max_age
        makes the trigger infinite, so the input reads as perpetually fresh and is never
        refreshed however old it actually gets - the failure mode being that the control
        goes on acting on days-old data without ever falling to its safe state."""
        handler = _handler()
        monkeypatch.setattr("johomu.inputs.handler_points", lambda *a, **k: _listed(None))
        monkeypatch.setattr("johomu.inputs.get_class", lambda *a, **k: handler)
        with pytest.raises(ConfigError, match="max_age for input .temperature."):
            read_input(None, SETTINGS, {**SPEC, "max_age": bad})

    @pytest.mark.parametrize("missing", ["source", "field"])
    def test_an_incomplete_declaration_says_which_key_is_missing(self, missing):
        """A KeyError traceback from somewhere further in is not a report about a control
        document. The store validates one at --check-config, so this is the backstop."""
        spec = {key: value for key, value in SPEC.items() if key != missing}
        with pytest.raises(ConfigError, match=f"missing '{missing}'"):
            read_input(None, SETTINGS, spec)

    def test_a_misconfigured_source_is_not_degraded_into_a_transient_failure(self, monkeypatch, tmp_path):
        """ConfigError means stop; SourceConnectionError means fail safe and carry on.

        ConfigError is a JohomuError, so catching that broadly swallowed it - and Hue's
        bridge() and MyEnergi's device() both raise it. A misconfigured bridge would have
        read as a device that kept being unreachable, for as long as nobody looked.
        """
        monkeypatch.setenv("STATE_DIRECTORY", str(tmp_path))
        stored = InputReading(value=19.5, timestamp=0.0, age=5000.0, live=False)
        handler = _handler(fails=ConfigError("no such bridge 'bridge9'"))
        monkeypatch.setattr("johomu.inputs.handler_points", lambda *a, **k: _listed(stored))
        monkeypatch.setattr("johomu.inputs.get_class", lambda *a, **k: handler)
        with pytest.raises(ConfigError, match="bridge9"):
            read_input(None, SETTINGS, SPEC)

    @pytest.mark.parametrize(
        "age,live,fails",
        [
            pytest.param(1.0, True, None, id="fresh-enough-to-return-before-the-lock"),
            pytest.param(5000.0, False, None, id="source-has-no-live-read"),
            pytest.param(5000.0, True, None, id="fetches-and-writes-back"),
            pytest.param(5000.0, True, SourceConnectionError("unreachable"), id="fetch-failed"),
        ],
    )
    def test_the_handler_session_is_closed_on_every_path(self, monkeypatch, tmp_path, age, live, fails):
        """DataHandler.__init__ opens a requests.Session whether or not anything uses it,
        and nothing in this project closes one. A collector builds a handler per process so
        that never mattered; a control loop reads its inputs every cycle.

        Every path, because the leak is worst on the ones that build a handler and then
        never fetch - which is also where it is easiest to forget.
        """
        monkeypatch.setenv("STATE_DIRECTORY", str(tmp_path))
        reading = InputReading(value=19.5, timestamp=0.0, age=age, live=False)
        handler = _handler(live=live, data={"temperature": 21.0}, fails=fails)
        monkeypatch.setattr("johomu.inputs.handler_points", lambda *a, **k: _listed(reading))
        monkeypatch.setattr("johomu.inputs.get_class", lambda *a, **k: handler)
        read_input(None, SETTINGS, SPEC)
        handler.session.close.assert_called_once()

    def test_a_live_read_missing_the_field_raises_rather_than_inventing_one(self, monkeypatch, tmp_path):
        monkeypatch.setenv("STATE_DIRECTORY", str(tmp_path))
        handler = _handler(data={"humidity": 55.0})
        monkeypatch.setattr("johomu.inputs.handler_points", lambda *a, **k: _listed(None))
        monkeypatch.setattr("johomu.inputs.get_class", lambda *a, **k: handler)
        with pytest.raises(SourceConnectionError, match="no such field"):
            read_input(None, SETTINGS, SPEC)


class TestATimestampThatCannotBeBelieved:
    """Every freshness check in this subsystem is an upper bound, so a reading whose age is
    not a positive number slips past all of them and is acted on for ever."""

    @pytest.mark.parametrize(
        "offset,label",
        [
            pytest.param(-120.0, "ordinary", id="two-minutes-old"),
            pytest.param(2.0, "skew", id="a-couple-of-seconds-ahead"),
        ],
    )
    def test_a_believable_timestamp_is_kept(self, offset, label):
        now = 1_000_000.0
        assert _usable_age(now + offset, now, "hue", "temperature") is not None

    def test_a_far_future_point_is_refused(self):
        """A negative age is less than every bound, so a live refresh is suppressed until the
        clock catches up - indefinitely, for a point a year out."""
        now = 1_000_000.0
        assert _usable_age(now + 86400, now, "hue", "temperature") is None

    @pytest.mark.parametrize("stamp", [float("nan"), float("inf"), float("-inf")])
    def test_a_non_finite_timestamp_is_refused(self, stamp):
        """The worse of the two: `nan > limit` is False, so it reads as fresh permanently and
        the fail-safe never fires on data it cannot date."""
        assert _usable_age(stamp, 1_000_000.0, "hue", "temperature") is None

    def test_a_small_skew_is_clamped_rather_than_refused(self):
        """Refusing it would make an estate with a second of drift fail safe every cycle."""
        now = 1_000_000.0
        assert _usable_age(now + 2, now, "hue", "temperature") == 0.0

    def test_the_refusal_says_which_field_and_why(self, caplog):
        with caplog.at_level(logging.WARNING):
            _usable_age(float("nan"), 1_000_000.0, "hue", "temperature")
        assert "temperature" in caplog.text and "hue" in caplog.text


class TestClosingAHandlerCannotMaskTheRealFailure:
    """`source_handler` closed its session with a bare `opened.close()` in a `finally`.

    An exception there replaces whatever was propagating out of the `try`, so a
    SourceConnectionError from a failed read would have arrived as whatever went wrong
    tidying up after it. The MCP layer has had a helper for exactly this for a long time;
    `inputs.py` could not reach it, because it deliberately does not import that stack. The
    helper now lives in the leaf module both of them already import.
    """

    def test_a_close_that_raises_does_not_replace_the_real_exception(self, installation, monkeypatch):
        from johomu.exceptions import SourceConnectionError

        class _Angry:
            def close(self):
                """Fail while being tidied up.

                Raises:
                    OSError: always
                """
                raise OSError("the socket had already gone")

        from johomu.general import get_class as real

        def with_an_angry_session(*args, **kwargs):
            """Return a handler whose session refuses to close.

            Args:
                *args: passed through
                **kwargs: passed through

            Returns:
                DataHandler: the handler
            """
            handler = real(*args, **kwargs)
            handler.session = _Angry()
            return handler

        monkeypatch.setattr("johomu.inputs.get_class", with_an_angry_session)
        with pytest.raises(SourceConnectionError, match="the real failure"):
            with source_handler("hue", frozenset({"hue"}), settings_file=installation.settings_file):
                raise SourceConnectionError("the real failure")

    def test_and_the_session_is_still_closed_on_the_ordinary_path(self, installation, monkeypatch):

        closed = []
        from johomu.general import get_class as real

        def recording(*args, **kwargs):
            """Return a handler whose close is recorded.

            Args:
                *args: passed through
                **kwargs: passed through

            Returns:
                DataHandler: the handler
            """
            handler = real(*args, **kwargs)
            original = handler.session.close

            def close():
                """Record the close and do it."""
                closed.append(True)
                original()

            handler.session.close = close
            return handler

        monkeypatch.setattr("johomu.inputs.get_class", recording)
        with source_handler("hue", frozenset({"hue"}), settings_file=installation.settings_file):
            pass
        assert closed == [True]


#: Names that build a handler wherever they are reached: the factory and the MCP layer's two
#: helpers over it. Referenced at all, rather than called in a particular shape, because
#: `make = get_class` is as much a second door as `get_class(...)`.
HANDLER_BUILDERS = frozenset({"get_class", "resolve_handler", "resolve_handlers"})

#: The modules that hold nothing but the handler machinery itself, where building one is the
#: point, so the search for control modules does not follow imports into them.
#:
#: ``control_record`` is here because it subclasses ``DataHandler`` to reuse the buffered
#: writer, and names no source: its handler is bound to the ``controls`` section by
#: construction, so there is no ``sources:`` entry for the refusal to consult. Referencing the
#: base class is what the search reports, and building one of these is not a second door.
FACTORY_MODULES = frozenset({"general", "influx", "exceptions", "process", "mcp_common", "control_record"})

#: The command line, which starts the supervisor and so imports the control subsystem, but whose
#: own job is collecting: it builds a handler per configured source, as it must. Walking into it
#: would also pull in everything it starts, the MCP layer included, through that one import.
ENTRY_POINT_MODULES = frozenset({"cli", "__main__"})


def _handler_classes():
    """Return every collector class's name and the module it lives in.

    Returns:
        tuple: (class names, module names), both frozensets
    """
    from johomu.general import known_sources, source_class

    classes = {source_class(name) for name in known_sources()}
    names = {cls.__name__ for cls in classes} | {"DataHandler"}
    modules = {cls.__module__.rsplit(".", 1)[-1] for cls in classes}
    return frozenset(names), frozenset(modules)


def _johomu_imports(text):
    """Return the ``johomu`` modules a module imports, by short name.

    Args:
        text (str): a module's source

    Returns:
        set: module names under ``johomu``
    """
    found = set()
    for node in ast.walk(ast.parse(text)):
        if isinstance(node, ast.ImportFrom) and node.module and node.module.startswith("johomu."):
            found.add(node.module.split(".")[1])
        elif isinstance(node, ast.Import):
            found.update(alias.name.split(".")[1] for alias in node.names if alias.name.startswith("johomu."))
    return found


def _control_modules():
    """Return the control subsystem's modules, worked out rather than listed.

    Everything the two processes that run controls import, followed through ``johomu``, plus
    every module that imports one of those - which is how the MCP layer's control tools come
    in. Derived so that a module added to the subsystem is searched without anybody
    remembering to add it here.

    Returns:
        dict: module name to its source text
    """
    root = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "johomu")
    texts = {}
    for entry in sorted(os.listdir(root)):
        if entry.endswith(".py") and entry != "__init__.py":
            with open(os.path.join(root, entry), encoding="utf-8") as handle:
                texts[entry[:-3]] = handle.read()
    _names, collectors = _handler_classes()
    excluded = FACTORY_MODULES | collectors | ENTRY_POINT_MODULES
    imports = {name: _johomu_imports(text) & set(texts) for name, text in texts.items()}
    found, pending = set(), ["control_process", "supervision"]
    while pending:
        name = pending.pop()
        if name in found or name in excluded:
            continue
        found.add(name)
        pending.extend(imports[name])
    found |= {name for name, uses in imports.items() if uses & found and name not in excluded}
    return {name: texts[name] for name in sorted(found)}


def _handler_builds_outside_source_handler(text, module=None):
    """Return the line of every way to a handler anywhere but inside ``inputs.source_handler``.

    The shapes, each found by review in a version that looked for fewer:

    * any reference to a builder in ``HANDLER_BUILDERS``, called or not, and any import that
      renames one;
    * any reference to a collector class, an import that renames one, or an import from a
      collector's module;
    * a call on the result of ``source_class``, which constructs the class it returns;
    * a call on a name bound from ``source_class`` by plain assignment, the same thing in two
      steps.

    Asking ``source_class`` about the class - ``getattr(source_class(x), ...)``, or binding it
    and reading attributes, as validation does - is not a build and is not reported.

    **Known limits, accepted:** a ``source_class`` result bound any other way - ``:=``, an
    attribute target, a module-level name used in a function - and then called is not seen.
    None of those is used in the control modules, and each would read as an obvious second
    door in review.

    Args:
        text (str): a module's source
        module (str or None): the module's short name. Only ``inputs`` has its top-level
            ``source_handler`` exempted; a function of that name anywhere else is searched
            like any other

    Returns:
        list: line numbers of what was found
    """
    classes, collectors = _handler_classes()
    found = []

    def visit(node, inside, bound):
        for child in ast.iter_child_nodes(node):
            here = inside or (
                module == "inputs"
                and isinstance(node, ast.Module)
                and isinstance(child, ast.FunctionDef)
                and child.name == "source_handler"
            )
            scope = set() if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)) else bound
            if isinstance(child, ast.Assign) and isinstance(child.value, ast.Call):
                if _called(child.value.func) == "source_class":
                    scope.update(target.id for target in child.targets if isinstance(target, ast.Name))
            if not here and _is_a_way_to_a_handler(child, classes, collectors, scope):
                assert isinstance(child, (ast.expr, ast.stmt)), child
                found.append(child.lineno)
            visit(child, here, scope)

    visit(ast.parse(text), False, set())
    return found


def _called(func):
    """Return the name a call is made through, or None.

    Args:
        func (ast.expr): the call's function expression

    Returns:
        str or None: the bare or attribute name
    """
    if isinstance(func, ast.Name):
        return func.id
    if isinstance(func, ast.Attribute):
        return func.attr
    return None


def _is_a_way_to_a_handler(node, classes, collectors, bound):
    """Whether one node is one of the shapes ``_handler_builds_outside_source_handler`` reports.

    Args:
        node (ast.AST): the node
        classes (frozenset): collector class names
        collectors (frozenset): collector module names
        bound (set): names bound from ``source_class`` in the enclosing scope

    Returns:
        bool: True where it reaches a handler
    """
    name = node.id if isinstance(node, ast.Name) else node.attr if isinstance(node, ast.Attribute) else None
    if name in HANDLER_BUILDERS or name in classes:
        return True
    if isinstance(node, ast.ImportFrom):
        renamed = any(alias.asname and alias.name in HANDLER_BUILDERS | classes for alias in node.names)
        return renamed or (node.module or "").split(".")[-1] in collectors
    if isinstance(node, ast.Call):
        if isinstance(node.func, ast.Call) and _called(node.func.func) == "source_class":
            return True
        return isinstance(node.func, ast.Name) and node.func.id in bound
    return False


class TestADisabledSourceIsNeverBuilt:
    """A control never builds a handler for a source left out of ``sources:``.

    Leaving a source out of that list is how an operator switches it off, and they should not
    also have to comment out its section, credentials and all. A control used the section
    anyway: it read inputs through, and switched devices on, a source nothing was collecting.
    """

    def test_source_handler_refuses_before_building_anything(self, monkeypatch):
        built = []
        monkeypatch.setattr("johomu.inputs.get_class", lambda *args, **kwargs: built.append(args))
        with pytest.raises(ConfigError) as raised:
            with source_handler("Hue", frozenset({"openmeteo"})):
                pass
        assert str(raised.value) == (
            "source 'Hue' is disabled: it is not in the 'sources:' list in the collector settings (collectors.yaml). "
            "Add it there to use it in a control"
        )
        assert built == []

    def test_a_read_uses_the_sources_its_caller_started_with(self, monkeypatch):
        """A read decides from the settings it is given, not from a fresh read of the file, so a
        source not listed in them is refused. A control passes the ones it loaded at start,
        which ``test_a_running_control_s_inputs_keep_the_sources_it_started_with`` holds."""
        monkeypatch.setattr("johomu.inputs.get_class", _recording_handler())
        with pytest.raises(ConfigError, match="source 'hue' is disabled"):
            stored_reading(None, {**SETTINGS, "sources": ["nuki"]}, "hue", "temperature")

    def test_no_control_module_builds_a_handler_any_other_way(self):
        """The guard that keeps ``source_handler`` the only door. A handler built anywhere
        else in the control subsystem skips the refusal, which is how the disabled source was
        reached in the first place."""
        modules = _control_modules()
        # A search that found nothing to search reads exactly like a clean tree.
        expected = {"control_process", "supervision", "inputs", "controls", "gating", "mcp_controls"}
        assert expected <= set(modules), f"module discovery is broken: found {sorted(modules)}"
        offenders = {
            name: lines
            for name, text in modules.items()
            if (lines := _handler_builds_outside_source_handler(text, name))
        }
        assert not offenders, f"handlers reachable outside inputs.source_handler: {offenders}"

    @pytest.mark.parametrize(
        "text",
        [
            "get_class('hue')",
            "general.get_class('hue')",
            "def f():\n    return johomu.general.get_class('hue')\n",
            "make = get_class\nmake('hue')",
            "resolve_handler('hue', settings, None)",
            "source_class('hue')('hue')",
            "def f(source):\n    cls = source_class(source)\n    return cls(source)\n",
            "Hue('hue')",
            "from johomu.philipshue import Hue",
            "from johomu.general import get_class as build\nbuild('hue')",
            "def g():\n    def source_handler(s):\n        return get_class(s)\n",
        ],
    )
    def test_the_guard_sees_each_shape_review_has_found(self, text):
        """A guard with a known bypass reads as enforcement and provides none. These are the
        shapes found so far; the guard is not a proof that there are no others."""
        assert _handler_builds_outside_source_handler(text), f"not detected: {text!r}"

    def test_the_guard_does_not_fire_where_it_should_not(self):
        """Guards the guard: firing on everything would report every module as an offender,
        and firing on nothing would pass the check above whatever the tree held."""
        allowed = (
            "def source_handler(source, enabled):\n    return get_class(source)\n"
            "getattr(source_class('hue'), 'MCP_ACTUATES_DEVICES', False)\n"
            "def check(source):\n    handler = source_class(source)\n    return handler.MCP_ACTUATES_DEVICES\n"
        )
        assert _handler_builds_outside_source_handler(allowed, "inputs") == []

    def test_only_the_inputs_module_s_own_source_handler_is_exempt(self):
        """A function borrowing the name elsewhere is searched like any other."""
        text = "def source_handler(source, enabled):\n    return get_class(source)\n"
        assert _handler_builds_outside_source_handler(text, "inputs") == []
        assert _handler_builds_outside_source_handler(text, "supervision") == [2]


#: A counter rather than a temperature: what a difference is for. Hue is only the transport.
COUNTER = {"source": "hue", "field": "litres_pumped", "max_age": 900, "difference": True}


def _point(value, timestamp, now=10000.0):
    return InputReading(value=value, timestamp=timestamp, age=now - timestamp, live=False)


class TestADifference:
    """`difference: true` reports the newest value minus the one before it, sign kept."""

    def _stored(self, monkeypatch, points, handler=None):
        asked = []

        def fake_points(*args, **kwargs):
            asked.append(kwargs.get("limit", args[5] if len(args) > 5 else 1))
            return list(points)

        monkeypatch.setattr("johomu.inputs.handler_points", fake_points)
        monkeypatch.setattr("johomu.inputs.get_class", lambda *a, **k: handler or _handler())
        return asked

    def test_a_rising_counter_reads_its_rise(self, monkeypatch):
        asked = self._stored(monkeypatch, [_point(130.0, 9900.0), _point(100.0, 9600.0)])
        reading = read_input(None, SETTINGS, COUNTER, now=10000.0)
        assert reading.value == 30.0
        # The newest point's age and time, because that is what max_age judges.
        assert (reading.timestamp, reading.age, reading.live) == (9900.0, 100.0, False)
        assert asked == [2], "both points come from one read"

    def test_the_sign_is_kept(self, monkeypatch):
        """A counter that restarted reads negative for one cycle, which `> 0` treats as not
        rising; a level that falls reads negative too, which is information. InfluxQL's
        difference(), not non_negative_difference()."""
        self._stored(monkeypatch, [_point(2.0, 9900.0), _point(5000.0, 9600.0)])
        assert read_input(None, SETTINGS, COUNTER, now=10000.0).value == -4998.0

    def test_the_previous_point_is_used_however_old(self, monkeypatch):
        """Only the newest is subject to max_age: a pump that ran last week and again now has
        a rise, and refusing the older point would make every first run unreadable."""
        self._stored(monkeypatch, [_point(130.0, 9900.0), _point(100.0, 10000.0 - 7 * 86400)])
        assert read_input(None, SETTINGS, COUNTER, now=10000.0).value == 30.0

    @pytest.mark.parametrize("points", [[], [_point(130.0, 9900.0)]], ids=["no-point", "one-point"])
    def test_fewer_than_two_points_is_unreadable(self, monkeypatch, points):
        self._stored(monkeypatch, points, handler=_handler(live=False))
        with pytest.raises(SourceConnectionError) as raised:
            read_input(None, SETTINGS, COUNTER, now=10000.0)
        message = str(raised.value)
        assert "'litres_pumped'" in message and "'hue'" in message
        if points:
            assert "no difference available" in message and "a point before the newest" in message

    def test_after_a_live_fetch_it_is_the_live_value_less_the_newest_stored(self, monkeypatch, tmp_path):
        """The stored point is too old, so the device is read: the change is from the last
        thing stored to what the device says now, not between two stored points."""
        monkeypatch.setenv("STATE_DIRECTORY", str(tmp_path))
        handler = _handler(data={"litres_pumped": 145.0})
        self._stored(monkeypatch, [_point(130.0, 5000.0), _point(100.0, 4000.0)], handler=handler)
        reading = read_input(None, SETTINGS, COUNTER, now=10000.0)
        assert (reading.value, reading.live, reading.timestamp) == (15.0, True, 10000.0)

    def test_without_it_the_value_is_the_raw_reading(self, monkeypatch):
        asked = self._stored(monkeypatch, [_point(130.0, 9900.0)])
        spec = {key: value for key, value in COUNTER.items() if key != "difference"}
        assert read_input(None, SETTINGS, spec, now=10000.0).value == 130.0
        assert asked == [1], "no second point is asked for when none is needed"


class TestReadingSeveralStoredPoints:
    """`handler_points` is what asks InfluxDB for the point before the newest."""

    def _rows(self, monkeypatch, rows):
        seen = {}

        def fake_build(measurement, filters, fields, limit=1, before=None):
            seen["limit"] = limit
            return "SELECT 1"

        monkeypatch.setattr("johomu.inputs.build_latest_query", fake_build)
        monkeypatch.setattr("johomu.inputs.resolve_db", lambda *a: "db")
        monkeypatch.setattr("johomu.inputs.run_query", lambda *a: [])
        monkeypatch.setattr("johomu.inputs.single_series", lambda series: (["time", "litres_pumped"], rows))
        handler = _handler()
        handler.MCP_MEASUREMENT = None
        handler.source = "hue"
        handler.mcp_tag_filters.return_value = {}
        return seen, handler

    def test_two_rows_come_back_newest_first(self, monkeypatch):
        seen, handler = self._rows(monkeypatch, [[9900, 130.0], [9600, 100.0]])
        points = handler_points(None, SETTINGS | {"influx": {}}, handler, "litres_pumped", now=10000.0, limit=2)
        assert [(p.value, p.timestamp) for p in points] == [(130.0, 9900.0), (100.0, 9600.0)]
        assert seen["limit"] == 2

    def test_a_row_that_is_not_a_reading_is_left_out(self, monkeypatch):
        """The same rule the single read follows: no time, no value or an unbelievable time
        is not a point, rather than a point with an invented age."""
        _seen, handler = self._rows(monkeypatch, [[9900, None], [9600, 100.0], [float("nan"), 1.0]])
        points = handler_points(None, SETTINGS | {"influx": {}}, handler, "litres_pumped", now=10000.0, limit=3)
        assert [p.value for p in points] == [100.0]


#: Four hours ahead, the shape `forecast_field_name` builds; a pump planner's view of the sky.
FORECAST = {"source": "hue", "field": "solar_forecast_4h", "max_age": 3600}


class TestAForecastInput:
    """A forecast is read from the forecast measurement and dated by the time it is for."""

    def _stored(self, monkeypatch, stamp, now=100_000.0):
        seen = {}

        def fake_build(measurement, filters, fields, limit=1, before=None):
            seen["measurement"] = measurement
            return "SELECT 1"

        handler = _handler(data={"solar_forecast_4h": 999.0})
        handler.FORECAST_HEADER = "sky_forecast,source=somewhere "
        handler.MCP_MEASUREMENT = "sky"
        handler.source = "hue"
        handler.mcp_tag_filters.return_value = {}
        handler.source_settings = {"db": "x", "timeout": 5}
        rows = [] if stamp is None else [[stamp, 420.0]]
        monkeypatch.setattr("johomu.inputs.get_class", lambda *a, **k: handler)
        monkeypatch.setattr("johomu.inputs.build_latest_query", fake_build)
        monkeypatch.setattr("johomu.inputs.resolve_db", lambda *a: "db")
        monkeypatch.setattr("johomu.inputs.run_query", lambda *a: [])
        monkeypatch.setattr("johomu.inputs.single_series", lambda series: (["time", "solar_forecast_4h"], rows))
        return seen, handler

    def test_a_fresh_forecast_is_read_from_the_forecast_measurement(self, monkeypatch):
        """Stamped half an hour past now plus four hours, as a slot after the lead is: fresh."""
        now = 100_000.0
        seen, handler = self._stored(monkeypatch, now + 4 * 3600 + 1800, now)
        reading = read_input(None, SETTINGS, FORECAST, now=now)
        assert (reading.value, reading.age, reading.live) == (420.0, 0.0, False)
        assert seen["measurement"] == "sky_forecast"
        handler.get_data.assert_not_called()

    def test_one_short_of_its_lead_is_as_old_as_the_shortfall(self, monkeypatch):
        """Collected three hours ago, the newest four-hour forecast is for one hour from now:
        three hours short of the lead, so three hours old, and gather will refuse it."""
        now = 100_000.0
        _seen, handler = self._stored(monkeypatch, now + 3600, now)
        reading = read_input(None, SETTINGS, FORECAST, now=now)
        assert reading.age == 3 * 3600
        handler.get_data.assert_not_called()

    def test_a_stale_forecast_is_never_fetched_live(self, monkeypatch, tmp_path):
        """A control acts only on what is collected, so the history holds everything it used."""
        monkeypatch.setenv("STATE_DIRECTORY", str(tmp_path))
        now = 100_000.0
        _seen, handler = self._stored(monkeypatch, now - 86400, now)
        reading = read_input(None, SETTINGS, FORECAST, now=now)
        assert reading.value == 420.0 and reading.age > 86400
        handler.get_data.assert_not_called()

    def test_no_forecast_point_is_unreadable(self, monkeypatch):
        _seen, handler = self._stored(monkeypatch, None)
        with pytest.raises(
            SourceConnectionError, match="no value available for 'solar_forecast_4h'.*no forecast point"
        ):
            read_input(None, SETTINGS, FORECAST, now=100_000.0)
        handler.get_data.assert_not_called()

    def test_one_stamped_further_ahead_is_simply_fresh(self, monkeypatch):
        """No limit on how far ahead: the newest forecast is read whatever slot it landed on."""
        now = 100_000.0
        self._stored(monkeypatch, now + 4 * 3600 + 3 * 3600, now)
        assert read_input(None, SETTINGS, FORECAST, now=now).age == 0.0

    def test_one_whose_time_is_not_a_time_is_still_refused(self, monkeypatch):
        self._stored(monkeypatch, float("nan"))
        with pytest.raises(SourceConnectionError, match="no forecast point"):
            read_input(None, SETTINGS, FORECAST, now=100_000.0)


class TestAFieldNeverWritten:
    """No point at all is either a source that is down or a field that does not exist; the
    measurement's field keys tell them apart, and only the first is covered by a fallback."""

    def _reading_with_keys(self, monkeypatch, keys, calls=None):
        from johomu.influx import MeasurementKeys

        def discover(session, influx, db, measurement):
            if calls is not None:
                calls.append((db, measurement))
            if isinstance(keys, Exception):
                raise keys
            return MeasurementKeys(field_types={key: "float" for key in keys}, tag_keys=frozenset())

        handler = _handler(live=False)
        handler.MCP_MEASUREMENT = None
        handler.source = "hue"
        handler.source_settings = {"db": "hue_db", "timeout": 5}
        monkeypatch.setattr("johomu.inputs.discover_measurement_keys", discover)
        monkeypatch.setattr("johomu.inputs.handler_points", lambda *a, **k: [])
        monkeypatch.setattr("johomu.inputs.get_class", lambda *a, **k: handler)
        return {"source": "hue", "field": "solar_surplas", "max_age": 900}

    def test_one_the_measurement_never_held_is_refused_as_probably_misspelt(self, monkeypatch):
        from johomu.exceptions import NeverWrittenError

        spec = self._reading_with_keys(monkeypatch, ["solar_surplus"])
        with pytest.raises(NeverWrittenError) as raised:
            read_input(None, SETTINGS, spec)
        message = str(raised.value)
        assert "'solar_surplas' has never been written to 'hue' in 'hue_db'" in message
        assert "probably misspelt" in message and "A fallback does not cover this" in message
        assert isinstance(raised.value.__cause__, SourceConnectionError), "why there was no value is kept"

    def test_one_that_exists_keeps_the_ordinary_failure(self, monkeypatch):
        from johomu.exceptions import NeverWrittenError

        spec = self._reading_with_keys(monkeypatch, ["solar_surplas"])
        with pytest.raises(SourceConnectionError) as raised:
            read_input(None, SETTINGS, spec)
        assert not isinstance(raised.value, NeverWrittenError)
        assert "no value available for 'solar_surplas'" in str(raised.value)

    def test_a_field_known_to_exist_is_not_asked_about_again(self, monkeypatch):
        calls = []
        spec = self._reading_with_keys(monkeypatch, ["solar_surplas"], calls)
        for _ in range(3):
            with pytest.raises(SourceConnectionError):
                read_input(None, SETTINGS, spec)
        assert calls == [("hue_db", "hue")]

    def test_keys_that_cannot_be_read_leave_the_input_unreadable_not_misspelt(self, monkeypatch, caplog):
        """An InfluxDB outage is not evidence of a misspelling, and the read's own failure is
        the one reported."""
        from johomu.exceptions import NeverWrittenError

        spec = self._reading_with_keys(monkeypatch, SourceConnectionError("InfluxDB unreachable"))
        with caplog.at_level(logging.WARNING), pytest.raises(SourceConnectionError) as raised:
            read_input(None, SETTINGS, spec)
        assert not isinstance(raised.value, NeverWrittenError)
        assert "no value available for 'solar_surplas'" in str(raised.value)
        assert "Could not check whether 'solar_surplas' has ever been written" in caplog.text

    def test_a_stale_point_is_never_asked_about(self, monkeypatch):
        """A point exists, so the field exists: the check costs an ordinary cycle nothing."""
        calls = []
        spec = self._reading_with_keys(monkeypatch, [], calls)
        old = InputReading(value=1.0, timestamp=0.0, age=99999.0, live=False)
        monkeypatch.setattr("johomu.inputs.handler_points", lambda *a, **k: [old])
        assert read_input(None, SETTINGS, spec) is old
        assert calls == []


class TestHistoryPoints:
    """An input's history is read from where a cycle reads it: the same measurement and producer."""

    def _read(self, monkeypatch, rows, field="temperature", forecast=False, columns=None):
        from johomu.inputs import history_points

        seen = {}

        def fake_build(measurement, filters, fields, start, end, limit, group_by_tags=()):
            seen.update(measurement=measurement, filters=filters, fields=fields, start=start, end=end, limit=limit)
            return "SELECT 1"

        handler = _handler(instance_tag="host")
        handler.source = "hue"
        handler.instance = "bridge1"
        handler.MCP_MEASUREMENT = "sky"
        handler.FORECAST_HEADER = "sky_forecast,source=somewhere " if forecast else None
        handler.mcp_tag_filters.return_value = {}
        handler.source_settings = {"db": "x"}
        monkeypatch.setattr("johomu.inputs.build_range_query", fake_build)
        monkeypatch.setattr("johomu.inputs.resolve_db", lambda *a: "db")
        monkeypatch.setattr("johomu.inputs.run_query", lambda *a: [])
        monkeypatch.setattr("johomu.inputs.single_series", lambda series: (columns or ["time", field], rows))
        return history_points(None, SETTINGS, handler, field, "A", "B", 7), seen

    def test_points_come_back_oldest_first_as_numbers(self, monkeypatch):
        points, seen = self._read(monkeypatch, [[100, 1], [200, True]])
        assert points == [(100.0, 1.0), (200.0, 1.0)]
        assert seen == {
            "measurement": "sky",
            "filters": {"host": "bridge1"},
            "fields": {"temperature"},
            "start": "A",
            "end": "B",
            "limit": 7,
        }

    def test_a_forecast_field_is_read_from_the_forecast_measurement(self, monkeypatch):
        _, seen = self._read(monkeypatch, [], field="solar_forecast_4h", forecast=True)
        assert seen["measurement"] == "sky_forecast"

    def test_a_row_with_no_time_or_no_value_is_left_out(self, monkeypatch):
        points, _ = self._read(monkeypatch, [[None, 1.0], [100, None], [float("nan"), 2.0], [200, 3.0]])
        assert points == [(200.0, 3.0)]

    def test_a_field_holding_a_string_is_a_configuration_fault(self, monkeypatch):
        with pytest.raises(ConfigError, match="'temperature' of source 'hue' holds str"):
            self._read(monkeypatch, [[100, "warm"]])

    def test_a_field_named_time_is_refused_before_any_query(self, monkeypatch):
        with pytest.raises(ConfigError, match="named 'time'"):
            self._read(monkeypatch, [], field="time")


class TestASideMeasurementInput:
    """A field of a side measurement is read from that measurement; one written ahead, for now."""

    NOW = 1_796_000_000.0

    def _handler(self, section=None):
        from johomu.octopus import Octopus

        handler = _handler()
        handler.source = "octopus"
        handler.MCP_MEASUREMENT = "octopus"
        handler.mcp_tag_filters.return_value = {}
        handler.source_settings = {"db": "x", "charging_slots": True} if section is None else section
        handler.side_input_of.side_effect = Octopus.side_input_of
        return handler

    def _read(self, monkeypatch, handler, field, newest, at_now):
        """Answer the latest-point queries: ``at_now`` for one bounded at now, ``newest`` otherwise."""
        asked = []

        def build(measurement, filters, fields, limit=1, before=None):
            asked.append((measurement, before))
            return "now" if before else "newest"

        monkeypatch.setattr("johomu.inputs.build_latest_query", build)
        monkeypatch.setattr("johomu.inputs.resolve_db", lambda *a: "db")
        monkeypatch.setattr("johomu.inputs.run_query", lambda session, influx, db, query: query)
        monkeypatch.setattr(
            "johomu.inputs.single_series",
            lambda which: (
                ["time", field],
                [] if (at_now if which == "now" else newest) is None else [[at_now if which == "now" else newest, 1.0]],
            ),
        )
        points = handler_points(None, SETTINGS, handler, field, now=self.NOW)
        return points, asked

    def test_the_plan_is_read_for_now_and_dated_by_how_far_short_of_its_horizon_it_was_written(self, monkeypatch):
        """The point for now was written up to a day before; its own timestamp says nothing of when."""
        newest = self.NOW + 24 * 3600 - 600
        (point,), asked = self._read(monkeypatch, self._handler(), "dispatches", newest, self.NOW - 100)
        assert asked == [
            ("octopus_planned_dispatches", "2026-11-30T00:53:20Z"),
            ("octopus_planned_dispatches", None),
        ]
        assert point.timestamp == self.NOW - 100
        assert point.age == 600

    def test_a_plan_no_longer_collected_reads_as_old_as_the_gap(self, monkeypatch):
        newest = self.NOW + 24 * 3600 - 3 * 3600
        (point,), _ = self._read(monkeypatch, self._handler(), "dispatches", newest, self.NOW - 100)
        assert point.age == 3 * 3600

    def test_a_plan_with_nothing_for_now_is_no_reading(self, monkeypatch):
        points, _ = self._read(monkeypatch, self._handler(), "dispatches", self.NOW + 3600, None)
        assert points == []

    def test_a_completed_dispatch_is_read_from_its_own_measurement_with_no_bound(self, monkeypatch):
        (point,), asked = self._read(monkeypatch, self._handler(), "delta_kwh", self.NOW - 7200, None)
        assert asked == [("octopus_completed_dispatches", None)]
        assert point.age == 7200

    def test_with_the_switch_off_the_field_is_looked_for_in_the_live_measurement(self, monkeypatch):
        """Where validation refuses it, so a control never reaches this; nothing is invented either way."""
        _, asked = self._read(monkeypatch, self._handler({"db": "x"}), "dispatches", None, None)
        assert asked == [("octopus", None)]

    def test_the_plan_s_max_age_is_two_hours_unless_the_input_says_otherwise(self):
        settings = {"octopus": {"charging_slots": True}}
        assert input_max_age({"source": "octopus", "field": "dispatches"}, settings) == 7200
        assert input_max_age({"source": "octopus", "field": "dispatches", "max_age": 60}, settings) == 60
        assert input_max_age({"source": "octopus", "field": "delta_kwh"}, settings) == 172800
        assert input_max_age({"source": "octopus", "field": "consumption_kwh"}, settings) == 172800

    def test_the_operator_s_section_max_age_still_comes_before_the_plan_s_own(self):
        """It knows the estate, as resolve_max_age says; the plan's default replaces only the class's."""
        settings = {"octopus": {"charging_slots": True, "max_age": 21600}}
        assert input_max_age({"source": "octopus", "field": "dispatches"}, settings) == 21600
        assert input_max_age({"source": "octopus", "field": "dispatches", "max_age": 60}, settings) == 60

    def test_the_plan_ahead_is_read_from_its_own_measurement(self, monkeypatch):
        seen = {}

        def build(measurement, filters, fields, start, end, limit, group_by_tags=()):
            seen["measurement"] = measurement
            return "SELECT 1"

        handler = self._handler()
        handler.FORECAST_HEADER = "octopus_rates,source=octopus_energy "
        monkeypatch.setattr("johomu.inputs.build_range_query", build)
        monkeypatch.setattr("johomu.inputs.resolve_db", lambda *a: "db")
        monkeypatch.setattr("johomu.inputs.run_query", lambda *a: [])
        monkeypatch.setattr("johomu.inputs.single_series", lambda series: (["time", "dispatches"], []))
        history_points(None, SETTINGS, handler, "dispatches", "A", "B", 7, ahead=True)
        assert seen["measurement"] == "octopus_planned_dispatches", "not the rates beside it"

    def test_it_is_never_fetched_live(self, monkeypatch, tmp_path):
        monkeypatch.setenv("STATE_DIRECTORY", str(tmp_path))
        handler = self._handler()
        handler.MCP_LIVE_STATE = True
        monkeypatch.setattr("johomu.inputs.get_class", lambda *a, **k: handler)
        monkeypatch.setattr("johomu.inputs.handler_points", lambda *a, **k: [])
        monkeypatch.setattr("johomu.inputs._refuse_never_written", lambda *a, **k: None)
        settings = {
            **SETTINGS,
            "sources": [*SETTINGS["sources"], "octopus"],
            "octopus": {"interval": 300, "db": "x", "charging_slots": True},
        }
        with pytest.raises(
            SourceConnectionError, match="InfluxDB holds no point in 'octopus_planned_dispatches' for it"
        ):
            read_input(None, settings, {"source": "octopus", "field": "dispatches"})
        handler.get_data.assert_not_called()
