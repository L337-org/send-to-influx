"""The command line: collect from every configured source, run the controls and serve MCP."""

__author__ = "Gavin Lucas"
__copyright__ = "Copyright (C) 2025 Gavin Lucas"
__license__ = "MIT"

import sys
import time
import json
import atexit
import math
import queue
import signal
import logging
import argparse
import threading
import faulthandler
from importlib.metadata import version, PackageNotFoundError
import johomu
import johomu.logs
import johomu.writer
from johomu.general import (
    COLLECT_AT_KEY,
    STANDING_REPEAT_SECONDS,
    RepeatingProblem,
    close_session,
    enabled_sources,
    known_sources,
    listed_sources,
    next_collection_time,
    render_values,
    resolve_state_dir,
    settings_path_for,
    streams,
)
from johomu.settings_split import collectors_path
from johomu.locations import (
    CHECK_UNDER_SYSTEMD_TIMEOUT,
    apply_locations,
    check_under_systemd_argv,
    run_as_state_owner,
    service_credentials,
)
from johomu.process import ProcessError, run_command
from johomu.influx import InfluxWriteError, escape_key_or_tag_value, worker_label
from johomu.exceptions import ConfigError, NotPublishedError, SourceConnectionError
from johomu.control_record import log_record_destination
from johomu.controls import control_dir, controls_enabled, list_controls, validate_stored_controls
from johomu.control_process import STARTING_STATE_EXIT, StartingStateError, heartbeat_writer, run_control
from johomu.supervision import DEFAULT_POLL_SECONDS, Supervisor

try:
    __version__ = version("johomu")
except PackageNotFoundError:
    # Running from a source checkout without the package installed (e.g. `python -m johomu`
    # in a checkout with no `uv sync`) - pyproject.toml's [project] version is the single source of truth otherwise.
    __version__ = "0.0.0-dev"

DEFAULT_STAGGER_SECONDS = 10
BACKOFF_BASE_SECONDS = 5
BACKOFF_MAX_SECONDS = 300

# If a source's worker thread hasn't logged a successful cycle *or* a retried
# failure (both already visible) in this long, it isn't merely slow - it's stuck.
# A hung thread never reaches either branch, so this is the only signal a silent
# stall produces; see WorkerPool.supervise(). The actual threshold
# used is the larger of this and STALL_INTERVAL_MULTIPLIER times the source's own
# configured interval (see _stall_threshold_seconds) - a source legitimately
# sleeps for its full interval between cycles, so a flat threshold shorter than
# that would flag every long-interval source (e.g. speedtest's 6-hour default)
# as stalled on every single cycle.
STALL_WARNING_SECONDS = 900
STALL_INTERVAL_MULTIPLIER = 3

# Set by the signal handler to ask the control supervisor, and a streaming source run on the
# main thread by run_one_worker, to stop. A worker in the pool stops on its own WorkerControl
# instead, which the pool sets for every worker as the SystemExit the handler raises unwinds
# through WorkerPool.run; see signal_handler.
SHUTDOWN = threading.Event()

# The fixed part of how long to wait for the supervisor to stop: one poll interval to notice
# the event, and a margin. The rest is per control and comes from `Supervisor.teardown_seconds`,
# because stop_all terminates and waits for each child in turn - this used to be the whole
# bound, so an installation with two slow devices gave up part way through its own teardown.
SUPERVISOR_JOIN_MARGIN_SECONDS = DEFAULT_POLL_SECONDS + 2.0

# How long the pool waits, all told, for its workers to stop when the process does: long enough
# for a streaming source to leave its network loop, which checks for a stop every
# johomu.mqtt.LOOP_INTERVAL, and disconnect from the broker, rather than leaving the broker to
# reap the session.
WORKER_STOP_SECONDS = 5.0


def print_source_data(source, data):
    """Print data from a source in a consistent JSON envelope.

    Args:
        source (str): the source name, used as the envelope's key
        data (dict or list): the collected point, or a forecast's list of stamped points, to print
    """
    blob = {
        "source": source,
        "time": time.strftime("%a, %d %b %Y, %H:%M:%S %Z", time.localtime()),
        "data": data,
    }
    print(json.dumps(blob, indent=4))


def get_backoff_delay(
    failure_count, backoff_base_seconds=BACKOFF_BASE_SECONDS, backoff_max_seconds=BACKOFF_MAX_SECONDS
):
    """Return the bounded exponential backoff delay in seconds.

    Args:
        failure_count (int): consecutive failures so far, which sets the exponent
        backoff_base_seconds (int or float): the delay after the first failure
        backoff_max_seconds (int or float): the ceiling the delay is clamped to

    Returns:
        int or float: the delay to wait before the next attempt
    """
    exponent = max(0, failure_count - 1)
    if backoff_base_seconds <= 0:
        return 0
    ratio = max(1, backoff_max_seconds // backoff_base_seconds)
    max_exponent = ratio.bit_length()
    exponent = min(exponent, max_exponent)
    delay = backoff_base_seconds * (2**exponent)
    return min(delay, backoff_max_seconds)


def collect_source_data(source, args, data_handler):
    """Collect one data point for a source and either print or send it.

    Printed output is labelled with the handler's ``worker_label`` rather than the bare
    source name, so a source running several workers (a multi-bridge Hue install) says
    which one each block came from.

    Args:
        source (str): the source name being collected
        args (argparse.Namespace): the parsed command line, for the print and dump switches
        data_handler (DataHandler): the handler to collect through

    Returns:
        int or float: the source's configured interval, so the caller knows how long to sleep
    """
    data = data_handler.get_data()
    if args.print:
        print_source_data(data_handler.worker_label, data)
    else:
        data_handler.send_data()
    collect_forecast(args, data_handler)
    collect_side_points(args, data_handler)
    return data_handler.source_settings["interval"]


#: Forecast failures, said once per outage rather than once per collection. Shared by every
#: worker thread; keyed by worker, so two sources failing are two problems.
_FORECAST_PROBLEMS = RepeatingProblem()


def collect_forecast(args, data_handler) -> None:
    """Fetch and write a source's forecast, after its reading has been written.

    **A forecast failure never becomes the source's failure.** It is logged here - once while
    it repeats, at WARNING - and the collector carries on at its interval, with no backoff and
    no unhealthy heartbeat, because the reading it exists to collect was written. Counting a
    forecast outage against the source would have stalled current conditions behind a
    feature most installs do not switch on.

    Args:
        args (argparse.Namespace): the parsed command line, for the print switch
        data_handler (DataHandler): the handler whose forecast to collect
    """
    label = data_handler.worker_label
    try:
        points = data_handler.get_forecast()
    except SourceConnectionError as exc:
        # Tolerated by design - see the docstring - so it is logged rather than raised.
        # A far end that publishes nothing is a standing state, said daily so its end is seen.
        _FORECAST_PROBLEMS.report(
            label,
            logging.WARNING,
            "Could not collect the forecast for '%s': %s",
            label,
            exc,
            repeat_after=STANDING_REPEAT_SECONDS if isinstance(exc, NotPublishedError) else None,
        )
        return
    _FORECAST_PROBLEMS.cleared(label, "Collecting the forecast for '%s' again", label)
    if not points:
        return
    if args.print:
        print_source_data(f"{label} forecast", [{"time": timestamp, "data": fields} for timestamp, fields in points])
    else:
        data_handler.send_forecast(points)


def collect_side_points(args, data_handler) -> None:
    """Fetch and write a source's side measurements, after its reading and forecast.

    Tolerated as a forecast failure is, and for the same reason: see ``collect_forecast()``. A
    source whose side measurements fail in parts reports each itself and returns the rest, so a
    failure reaching here is one that cost everything.

    Args:
        args (argparse.Namespace): the parsed command line, for the print switch
        data_handler (DataHandler): the handler whose side measurements to collect
    """
    label = data_handler.worker_label
    try:
        points = data_handler.get_side_points()
    except SourceConnectionError as exc:
        # Tolerated by design - see the docstring - so it is logged rather than raised.
        _SIDE_PROBLEMS.report(
            label, logging.WARNING, "Could not collect the side measurements for '%s': %s", label, exc
        )
        return
    _SIDE_PROBLEMS.cleared(label, "Collecting the side measurements for '%s' again", label)
    if not points:
        return
    if args.print:
        print_source_data(
            f"{label} side measurements",
            [
                {"measurement": header.split(",", 1)[0], "time": timestamp, "data": fields}
                for header, timestamp, fields in points
            ],
        )
    else:
        data_handler.send_side_points(points)


#: Side-measurement failures that cost everything, said once per outage, as forecast ones are.
_SIDE_PROBLEMS = RepeatingProblem()


def stream_source_data(source, args, data_handler, should_stop, on_activity=None):
    """Run a streaming (event-driven) source, blocking until ``should_stop`` is set.

    Streaming sources (MQTT - see ``MqttDataHandler``) hold their subscription open
    instead of polling on a timer, so a state change is written the instant it arrives
    rather than only being caught if a poll happens to land on it. Two write paths run
    concurrently, serialised by the transport:

    - **Immediate:** each arriving message is decoded (``decode_stream_message``) and
      its point handed to the writer straight away. ``send_data`` does not wait on InfluxDB
      and raises only for a point that cannot be written at all, which is swallowed here:
      one bad message must not tear the stream down.
    - **Periodic (the timer-based safety net + health probe):** once every ``interval``
      the source's normal full-state poll still runs, exactly as it did before streaming,
      so a missed message is caught up from retained state and the heartbeat keeps ticking
      on an idle source. That poll doubles as an active health probe (see ``periodic``): it
      hits the same broker as the live stream, so its failure correlates with the stream
      being down, and drives the heartbeat's ``ok``. A failing poll never tears down the
      stream (paho reconnects genuine drops); it's folded into the heartbeat instead.

    Only returns on a clean stop; a broker failure at startup raises
    ``SourceConnectionError`` and a config-shape problem raises ``ConfigError``, both left
    to the caller's existing retry/stop handling (identical to the polling path).

    Args:
        source (str): source name
        args (argparse.Namespace): parsed CLI arguments (``args.print`` routes writes to stdout)
        data_handler (johomu.mqtt.MqttDataHandler): the source's streaming DataHandler instance
        should_stop (threading.Event): set to end the stream and return
        on_activity (collections.abc.Callable or None): optional no-arg callback stamped on each write/tick, so the
            pool's stall watchdog sees a live stream making progress
    """
    sink = _StreamSink(source, args, data_handler, on_activity)
    data_handler.stream_mqtt_messages(
        data_handler.STREAM_TOPIC_FILTER,
        sink.on_message,
        sink.periodic,
        data_handler.source_settings["interval"],
        should_stop,
    )


class _StreamSink:
    """Bridges a streaming source's transport callbacks to the collector.

    Covers the write, heartbeat and stall-activity behaviour.

    Holds the per-run context (source, args, handler, activity callback) so the transport's
    ``on_message``/``periodic`` callbacks are plain bound methods rather than closures. See
    ``stream_source_data`` for the two write paths and their failure handling.
    """

    def __init__(self, source, args, data_handler, on_activity):
        """Hold the per-run context the transport callbacks need.

        Args:
            source (str): the source name, for the printed envelope and the heartbeat tag.
            args (argparse.Namespace): the parsed command line; ``--print`` diverts writes.
            data_handler (DataHandler): the handler points are written through.
            on_activity (callable or None): called on each write to stamp the stall watchdog,
                or None when stall detection is off.
        """
        self.source = source
        self.args = args
        self.data_handler = data_handler
        self.on_activity = on_activity
        # Health state for the periodic heartbeat. Both are only touched from the single
        # queue-drain thread (on_message and periodic run there, not paho's network
        # thread), so no lock is needed. _message_since_tick lets a demonstrably-working
        # stream override a flaky one-off probe; _consecutive_probe_failures carries the
        # streak so alerting can tolerate transients.
        self._message_since_tick = False
        self._consecutive_probe_failures = 0

    def _write(self, data):
        """Write one point, or print it in ``--print`` mode.

        Args:
            data (dict): the point to write.
        """
        if self.args.print:
            print_source_data(self.source, data)
        else:
            self.data_handler.send_data(data=data)

    def _stamp_activity(self):
        if self.on_activity is not None:
            self.on_activity()

    def on_message(self, topic, payload) -> None:
        """Write the point for one arriving message immediately.

        This is the interrupt path. It also notes that the stream showed life this
        interval, so the next heartbeat counts it healthy even if the periodic probe
        happens to fail.

        Args:
            topic (str): the MQTT topic the message arrived on
            payload (str): the message body, already UTF-8 decoded by the transport
        """
        data = self.data_handler.decode_stream_message(topic, payload)
        if not data:
            return
        self._message_since_tick = True
        self._stamp_activity()
        try:
            self._write(data)
        except InfluxWriteError as exc:
            # Not an outage - send_data hands those to the writer and returns - but a point
            # that cannot be written at all, such as a lock name carrying a newline. One bad
            # message is not a stream failure, so it is said and the stream carries on.
            logging.warning("Could not write a message from '%s': %r", self.source, exc)

    def periodic(self):
        """Run the periodic tick once per interval.

        An active full-state probe of the source (its normal poll), the heartbeat, and a
        stall-activity stamp.

        The probe doubles as the streaming source's health signal. It hits the same broker
        as the live stream, so its failure correlates with the stream being down - exactly
        the silent outage (stream dead, no messages arriving) the heartbeat exists to
        surface. So ``ok`` reflects *any sign of life since the last tick*: the probe
        succeeded, or a message arrived. A demonstrably-working stream mustn't be marked
        down by a flaky one-off probe, and an idle-but-healthy source sends no messages for
        hours so the probe is what proves it alive - only when both go dark is ``ok=0``
        reported, with ``consecutive_failures`` carrying the streak so alerting tolerates
        transients (identical meaning to the polling heartbeat).

        A failing probe never tears down the stream (paho reconnects genuine drops); it's
        logged and folded into the heartbeat. ``last_activity`` is stamped every tick
        regardless - an unreachable source whose thread is still ticking is not *stuck*, the
        separate condition the stall watchdog detects.
        """
        probe_ok = True
        try:
            data = self.data_handler.get_data()
        except SourceConnectionError as exc:
            probe_ok = False
            logging.warning("Health probe for streaming source '%s' failed: %r", self.source, exc)
        else:
            try:
                self._write(data)
            except InfluxWriteError as exc:
                # A point that cannot be written at all; the source itself was reachable, so
                # the probe succeeded. An InfluxDB outage never reaches here: the writer has it.
                logging.warning("Could not write the snapshot from '%s': %r", self.source, exc)
        ok = probe_ok or self._message_since_tick
        self._consecutive_probe_failures = 0 if ok else self._consecutive_probe_failures + 1
        maybe_send_heartbeat(
            self.args, self.data_handler, self.source, ok=ok, consecutive_failures=self._consecutive_probe_failures
        )
        self._message_since_tick = False
        self._stamp_activity()


def send_heartbeat(data_handler, source, ok, consecutive_failures) -> None:
    """Write a ``collector_status`` point via the source's own DataHandler.

    A dead collector then shows up as ``ok=0`` in Grafana instead of a silent gap.

    Reuses send_data() by temporarily swapping in a heartbeat measurement header -
    it doesn't care what measurement/fields it's sending. Passes an explicit
    ``timestamp`` of "now": some handlers (e.g. Octopus) set ``self.timestamp`` to
    something other than the current time for their own writes, which send_data()
    would otherwise fall back to, making the heartbeat reflect a stale time rather
    than when the collector was actually last checked. A heartbeat that cannot be
    built is logged and swallowed rather than counted as a source failure. Passes
    ``use_buffer=False``: a heartbeat is a live signal with no replay value, so the
    writer posts it once if it can and otherwise drops it - spooled, it would take
    space from real measurement points during an outage, and recovery would
    backfill status lines about the past.

    Args:
        data_handler (DataHandler or None): the source's DataHandler instance, or None if it hasn't been constructed yet
            (e.g. a config error) - in which case there's no handler to send a heartbeat through, so this is a no-op
        source (str): source name, used as the ``source`` tag
        ok (bool): whether the most recent collection cycle succeeded
        consecutive_failures (int): current failure streak for this source

    """
    if data_handler is None:
        return
    original_header = data_handler.influx_header
    # Extra tags come from the source itself (DataHandler.heartbeat_tags), because what
    # distinguishes one writer from another differs by source: an instanced source tags
    # its bridge, while Speedtest tags the collecting machine, since its writers are
    # separate processes on separate hosts rather than separate targets. Without this the
    # writers share one series and overwrite each other's ok/consecutive_failures at
    # second precision, so a dead collector is indistinguishable from a healthy one.
    # Adding a tag to an existing series is a deliberate emitted-data change: pre-change
    # heartbeat points sit in an untagged series, and `GROUP BY source` now returns one
    # series per writer. Accepted for a liveness signal whose old data was already wrong.
    # Everything from here is inside the try, including building the tags. escape_key_or_tag_value()
    # *raises* on a newline rather than escaping it, and heartbeat_tags() returns values this code
    # does not control - Speedtest's is the OS hostname. Built outside the try, one such value
    # escaped the guard that exists to swallow heartbeat failures: on the success path it would
    # have been counted as a source failure, and on the failure paths - where the call sits inside
    # an `except` block, so nothing catches it - it killed the worker thread outright, reporting
    # the heartbeat error rather than whatever had actually gone wrong.
    try:
        tags = f"source={source}"
        for key, value in sorted(data_handler.heartbeat_tags().items()):
            # Both halves escaped, not just the value: this is an extension point any
            # source can override, and the header is written verbatim, so a key carrying a
            # comma, equals or space would end the tag set early and silently corrupt the
            # point. Every key today is a bare word, which is exactly why an unescaped one
            # would go unnoticed until some future source returned something else.
            tags += f",{escape_key_or_tag_value(key)}={escape_key_or_tag_value(value)}"
        data_handler.influx_header = f"collector_status,{tags} "
        data_handler.send_data(
            data={"ok": 1 if ok else 0, "consecutive_failures": consecutive_failures},
            timestamp=int(time.time()),
            use_buffer=False,
        )
    except Exception as exc:  # pylint: disable=broad-exception-caught
        logging.warning("Failed to write heartbeat for '%s': %r", data_handler.worker_label, exc)
    finally:
        data_handler.influx_header = original_header


def maybe_send_heartbeat(args, data_handler, source, ok, consecutive_failures):
    """Send a heartbeat unless running in --print mode, which never touches InfluxDB.

    Args:
        args (argparse.Namespace): the parsed command line; --print suppresses the write
        data_handler (DataHandler): the handler whose InfluxDB target the point goes to
        source (str): the source name to tag the point with
        ok (bool): whether the cycle succeeded
        consecutive_failures (int): how many cycles have failed in a row
    """
    if not args.print:
        send_heartbeat(data_handler, source, ok=ok, consecutive_failures=consecutive_failures)


def _stamp_activity(last_activity, unit, until=None):
    """Stamp ``last_activity[unit]`` for the stall watchdog with the time it last made progress.

    Does nothing when stall detection is not in use, which is when ``last_activity`` is
    None.

    Keyed by work unit, not source name: a source running several workers needs the
    watchdog to tell which one stopped making progress.

    Args:
        last_activity (dict or None): the shared stamp map, or None when stall detection is off
        unit (tuple): the ``(source, instance)`` work unit to stamp
        until (float or None): a later time to stamp instead, when the worker is waiting for
            a time of day: waiting is progress, so the watchdog counts from the end of the wait
    """
    if last_activity is not None:
        last_activity[unit] = time.time() if until is None else max(time.time(), until)


def _collect_at(data_handler):
    """Return a source's ``at`` setting, or None when it collects as soon as its interval passes.

    ``*`` is returned as None too, so a caller tests one value for "no time of day".

    Args:
        data_handler (DataHandler): the source's handler, whose settings name it

    Returns:
        str or None: the setting, such as ``"03:17"`` or ``"*:05"``
    """
    at = data_handler.source_settings.get(COLLECT_AT_KEY)
    return None if at == "*" else at


def _next_update(data_handler, next_update, started, interval):
    """Return when a polled source collects next, after a collection that succeeded.

    Without a time of day this is ``next_update + interval``: the schedule is kept from the
    last scheduled time, so a slow collection does not drift it.
    With one, the interval is counted from when the collection started, and the source then
    waits for the next matching local time.

    Args:
        data_handler (DataHandler): the source's handler, whose settings name the time of day
        next_update (float): when the collection just made was scheduled
        started (float): when it actually started
        interval (int or float): the source's interval

    Returns:
        float: the epoch time of the next collection
    """
    at = _collect_at(data_handler)
    if at is None:
        return next_update + interval
    following = next_collection_time(started + interval, at)
    logging.debug("'%s' next collects at %s", data_handler.worker_label, _local_time(following))
    return following


def _rescheduled(data_handler, scheduled_at, started_at):
    """Return when a rebuilt worker collects next, from its last collection and its new settings.

    The new interval counted from the last collection, as though it had been in force all
    along, but **never earlier than now**: a schedule left in the past would be caught up one
    collection after another with no wait between them, a burst of exactly the off-schedule
    collections a reload exists to avoid.  So a slot already passed is taken now, once, and a
    time of day is the first one from now.

    Args:
        data_handler (DataHandler): the rebuilt handler, whose settings name the interval and
            time of day
        scheduled_at (float): when the last successful collection was scheduled
        started_at (float): when it actually started

    Returns:
        float: the epoch time of the next collection
    """
    interval = data_handler.source_settings["interval"]
    now = time.time()
    at = _collect_at(data_handler)
    if at is None:
        return max(scheduled_at + interval, now)
    return next_collection_time(max(started_at + interval, now), at)


def _first_collection(label, data_handler, earliest):
    """Return when a source with a time of day collects first, and say so in the log.

    At INFO, because the wait can be most of a day and otherwise looks exactly like a hang:
    the journal is the only place an operator restarting the service, or one who took ``at``
    for UTC, can see when the collection will come.

    Args:
        label (str): the worker's display label
        data_handler (DataHandler): the source's handler, whose settings name the time of day
        earliest (float): when the worker could first collect, after its stagger

    Returns:
        float: the epoch time of the first collection
    """
    at = _collect_at(data_handler)
    when = next_collection_time(earliest, at)
    logging.info("'%s' collects at %r local time; the first collection is at %s", label, at, _local_time(when))
    return when


def _local_time(when):
    """Return an epoch time as local ``YYYY-MM-DD HH:MM:SS ZONE`` for a log line.

    Args:
        when (float): seconds since the epoch

    Returns:
        str: the local time
    """
    return time.strftime("%Y-%m-%d %H:%M:%S %Z", time.localtime(when))


def _should_stream(data_handler):
    """Whether to run the event-driven stream loop for this handler rather than polling.

    True only when it's a ``STREAMING`` transport *and* a concrete source has actually
    given it a topic filter to subscribe to. ``MqttDataHandler`` sets ``STREAMING = True``
    for the whole transport, but its ``STREAM_TOPIC_FILTER`` defaults to ``None`` until a
    subclass wires up the per-message decode (the filter and ``decode_stream_message``
    land together, per source). Gating on the filter means enabling the transport before a
    source is wired can't strand that source in the stream path subscribing to ``None`` and
    retrying forever - it keeps polling, exactly as it did before streaming existed.

    Args:
        data_handler (johomu.influx.DataHandler): the source's DataHandler instance

    Returns:
        bool: True to take the streaming path, False to poll on the timer
    """
    return streams(data_handler)


class WorkerControl:
    """How a :class:`WorkerPool` tells one worker to pick up changed settings, or to stop.

    One per worker, and shared with it.  The worker waits on :attr:`wake` rather than sleeping,
    so either request reaches it during a wait of hours rather than at the end of one; a
    collection already under way finishes first, on the settings it started with.
    """

    def __init__(self):
        """Create a control with nothing requested."""
        self._lock = threading.Lock()
        self.wake = threading.Event()
        self._rebuild = False
        self._retired = False

    def rebuild(self) -> None:
        """Ask the worker to build its handler again from the settings as they now are."""
        with self._lock:
            self._rebuild = True
            self.wake.set()

    def retire(self) -> None:
        """Ask the worker to stop for good."""
        with self._lock:
            self._retired = True
            self.wake.set()

    @property
    def retired(self):
        """bool: whether the worker has been asked to stop."""
        return self._retired

    def mark_stopped(self, stopped, unit) -> None:
        """Add the worker's unit to the pool's stopped set, unless the worker has been retired.

        Under the lock :meth:`retire` takes, so the pool's retire-then-discard cannot fall
        between the check and the add and leave a stale mark for a later worker of that unit.

        Args:
            stopped (set): the pool's stopped units
            unit (tuple): the worker's unit
        """
        with self._lock:
            if not self._retired:
                stopped.add(unit)

    def take_rebuild(self):
        """Return whether a rebuild was asked for, and clear the request.

        Clears :attr:`wake` too, so the worker's next wait waits, unless it has been retired,
        which nothing clears.

        Returns:
            bool: True where the worker should build its handler again
        """
        with self._lock:
            if self._retired:
                return False
            requested = self._rebuild
            self._rebuild = False
            self.wake.clear()
            return requested


def _pause(control, seconds) -> None:
    """Wait until a worker's next collection, or until its pool asks something of it.

    Args:
        control (WorkerControl): the worker's control
        seconds (float): how long to wait at most
    """
    if seconds > 0:
        control.wake.wait(seconds)


def create_source_worker(unit, source_start_delay, args, stopped_sources, last_activity=None, control=None):
    """Create a worker function for continuous collection of one work unit, with retries.

    **A rebuilt worker keeps its schedule.**  Its next collection is worked out from the last
    one it made, with the new settings' interval and time of day, as though those had been in
    force all along: a change is not a reason to collect off schedule, nor to lose the wait
    already served.  One that has not collected yet keeps the start it was given.

    Args:
        unit (tuple): the ``(source, instance)`` work unit this worker serves - the same shape as
            ``DataHandler.worker_key``.
        source_start_delay (int or float): seconds to wait before the first cycle, so a bank of
            workers starting together does not hit every API at once.
        args (argparse.Namespace): the parsed command line, for the settings path and the print
            and dump switches.
        stopped_sources (set): shared set that the worker adds its ``unit`` to when it gives up permanently (a
            ConfigError), so the supervisor loop knows not to restart it. Holds work units, not source names, so one
            bridge giving up does not stop the others being restarted.
        last_activity (dict or None): shared dict the worker stamps with ``unit: time.time()`` on every successful or
            failed cycle - keyed by work unit, so two workers on one source name stay distinguishable to the watchdog -
            so the supervisor loop can tell a source that's merely retrying (already visible via its own WARNING lines)
            from one that's stopped making any progress at all - a thread stuck mid-instruction never reaches either
            branch, so this is the only signal a silent stall produces. None (the default) skips this bookkeeping - used
            by callers that don't need stall detection (e.g. tests exercising retry logic in isolation).
        control (WorkerControl or None): how the pool asks this worker to rebuild or stop; None
            gives it one of its own that nothing else holds

    Returns:
        callable: the worker function, ready to run on its own thread
    """
    return _SourceWorker(unit, source_start_delay, args, stopped_sources, last_activity, control)


class _SourceWorker:
    """One work unit's collection loop; see :func:`create_source_worker`.

    Called to run, and every call starts from the beginning: the pool calls it again on a new
    thread when the last one died, and whatever state that one held is not to be trusted.
    """

    def __init__(self, unit, source_start_delay, args, stopped_sources, last_activity, control):
        """Hold what the loop needs; see :func:`create_source_worker` for each.

        Args:
            unit (tuple): the work unit
            source_start_delay (int or float): seconds before the first cycle
            args (argparse.Namespace): the parsed command line
            stopped_sources (set): where to record giving up on a configuration problem
            last_activity (dict or None): the watchdog's stamps, or None
            control (WorkerControl or None): the pool's handle on this worker, or None
        """
        self.unit = unit
        self.source, self.instance = unit
        self.label = worker_label(*unit)
        self.start_delay = source_start_delay
        self.args = args
        self.stopped_sources = stopped_sources
        self.last_activity = last_activity
        self.control = control if control is not None else WorkerControl()
        self.handler = None
        self.next_update = self.earliest = 0.0
        self.failure_count = 0
        # When the last successful collection was scheduled and when it started, which is what a
        # rebuild schedules the next one from.
        self.last_collection = None
        self.scheduled = self.rebuilt = False

    def __call__(self) -> None:
        """Collect until retired, or until a configuration problem means it never can."""
        self.handler = None
        self.failure_count = 0
        self.last_collection = None
        self.scheduled = self.rebuilt = False
        self.next_update = self.earliest = time.time() + self.start_delay
        if self.last_activity is not None:
            # Stamp with the scheduled first-run time, not now: a large
            # stagger_seconds (or many workers) can make source_start_delay
            # itself exceed the stall threshold, which would otherwise flag a
            # worker as stalled while it's still in its intentional initial
            # delay, before it's ever had a chance to run.
            self.last_activity[self.unit] = self.next_update
        while not self.control.retired:
            try:
                if self.handler is None:
                    self._build()
                _pause(self.control, max(0, self.next_update - time.time()))
                if self.control.retired:
                    break
                if self.control.take_rebuild():
                    self._drop_for_rebuild()
                elif _should_stream(self.handler):
                    if not self._stream():
                        return
                else:
                    self._collect()
            except ConfigError as exc:
                self._give_up(exc)
                return
            except Exception as exc:  # pylint: disable=broad-exception-caught
                self._back_off(exc)

    def _give_up(self, exc) -> None:
        """Report a configuration problem, which no retry fixes, and mark the unit stopped.

        Args:
            exc (ConfigError): what is wrong
        """
        logging.critical("'%s' has a configuration problem and will not be retried: %r", self.label, exc)
        maybe_send_heartbeat(
            self.args, self.handler, self.source, ok=False, consecutive_failures=self.failure_count + 1
        )
        # Not where it has been retired: its unit belongs to the pool no longer, or to a new
        # worker, whose state this must not decide.
        self.control.mark_stopped(self.stopped_sources, self.unit)

    def _build(self) -> None:
        """Build the handler from the settings as they now are, and schedule from them."""
        self.handler = johomu.get_class(self.source, self.args.settings, instance=self.instance)
        if self.rebuilt and self.last_collection is not None:
            self.next_update = _rescheduled(self.handler, *self.last_collection)
            _stamp_activity(self.last_activity, self.unit, until=self.next_update)
        elif not self.scheduled and _collect_at(self.handler) is not None:
            # The first collection waits for the time of day, not only the stagger:
            # a restart is not a reason to collect off schedule. Once only, because a
            # retry after a failure keeps its backoff rather than losing a whole slot.
            self.next_update = _first_collection(self.label, self.handler, self.next_update)
            _stamp_activity(self.last_activity, self.unit, until=self.next_update)
        self.scheduled = True
        self.rebuilt = False

    def _drop_for_rebuild(self) -> None:
        """Let the handler go, so the next pass builds one from the changed settings."""
        self._release_handler()
        self.rebuilt = True
        if self.last_collection is None:
            # Not collected yet: back to the start it was given, and its first collection
            # worked out again, in case the change gave it a time of day or took one away.
            self.next_update = self.earliest
            self.scheduled = False

    def _stream(self):
        """Stream until the pool asks something of this worker or the process stops.

        Streams points as they arrive and runs the interval snapshot/heartbeat itself. A
        broker failure at startup raises and is handled by the backoff branch exactly like a
        failed poll.

        Returns:
            bool: True where the worker should carry on, with a handler built afresh
        """
        stream_source_data(
            self.source,
            self.args,
            self.handler,
            self.control.wake,
            on_activity=lambda: _stamp_activity(self.last_activity, self.unit),
        )
        if self.control.retired or not self.control.take_rebuild():
            return False
        self._release_handler()
        return True

    def _release_handler(self) -> None:
        """Close the handler's session and drop it."""
        if self.handler is not None:
            close_session(self.handler.session)
        self.handler = None

    def _collect(self) -> None:
        """Collect once, and schedule the next."""
        started = time.time()
        interval = collect_source_data(self.source, self.args, self.handler)
        self.last_collection = (self.next_update, started)
        self.next_update = _next_update(self.handler, self.next_update, started, interval)
        self.failure_count = 0
        maybe_send_heartbeat(self.args, self.handler, self.source, ok=True, consecutive_failures=0)
        _stamp_activity(
            self.last_activity, self.unit, until=None if _collect_at(self.handler) is None else self.next_update
        )

    def _back_off(self, exc) -> None:
        """Report a failed cycle and wait longer before the next, building the handler afresh.

        Args:
            exc (Exception): what went wrong
        """
        self.failure_count += 1
        restart_delay = get_backoff_delay(self.failure_count)
        logging.warning(
            "'%s' failed: %r. Restarting in %s seconds (attempt %s).",
            self.label,
            exc,
            restart_delay,
            self.failure_count,
        )
        maybe_send_heartbeat(self.args, self.handler, self.source, ok=False, consecutive_failures=self.failure_count)
        self.handler = None
        self.next_update = time.time() + restart_delay
        _stamp_activity(self.last_activity, self.unit)


def spawn_source_thread(worker):
    """Create and start a daemon thread for a source worker.

    Args:
        worker (callable): the worker function the thread runs

    Returns:
        threading.Thread: the started daemon thread
    """
    source_thread = threading.Thread(target=worker, daemon=True)
    source_thread.start()
    return source_thread


def signal_handler(sig, _frame):
    """Signal handler to exit gracefully.

    Args:
        sig (int): the signal number received
        _frame (types.FrameType or None): the interrupted stack frame, unused
    """
    logging.info("Exiting on signal %s", sig)
    # Ask any streaming source to break out of its network loop and disconnect. Under
    # run_one_worker the loop runs on this (the main) thread, so the SystemExit raised below
    # unwinds through stream_mqtt_messages' finally and disconnects cleanly. Under the pool it
    # unwinds through WorkerPool.run, which asks every worker to stop and waits up to
    # WORKER_STOP_SECONDS for them, so a stream on a daemon thread disconnects too, rather
    # than leaving the broker's keepalive to reap the session.
    SHUTDOWN.set()
    sys.exit(0)


def maybe_start_mcp_server(settings, args, supervisor=None, pool=None):
    """Start the embedded MCP server thread when enabled and in a collection mode.

    ``--print`` and ``--dump`` are interactive debugging modes that never touch
    InfluxDB, so they don't start a network server either. The import is lazy
    (and gated on ``mcp_enabled``): ``johomu.mcpserver`` pulls in the ``mcp``
    SDK, which the disabled path must not require - same pattern as paho-mqtt
    only being imported by the MQTT transport.

    Args:
        settings (dict): loaded settings dict
        args (argparse.Namespace): parsed CLI arguments
        supervisor (Supervisor or None): the running control supervisor, where there is
            one, so the control tools can report whether a control's process is up
        pool (WorkerPool or None): the collectors' pool, where they run in one, so a change to
            the collector settings can be applied and the server can follow it

    Returns:
        threading.Thread or None: the server thread, or None when not started
    """
    if args.print or args.dump:
        return None
    if not johomu.mcp_enabled(settings):
        return None
    from johomu.mcpserver import start_mcp_server_thread

    return start_mcp_server_thread(settings, args.settings, supervisor=supervisor, pool=pool)


def _configure_logging_or_exit(settings, args):
    """Configure logging from settings/args, exiting 1 with a clean message on failure.

    The service also keeps its recent log here, as ``main``; see :mod:`johomu.logs`.

    Args:
        settings (dict): loaded settings dict
        args (argparse.Namespace): parsed CLI arguments
    """
    loglevel = "DEBUG" if args.verbose else settings.get("loglevel", "INFO")
    try:
        johomu.configure_logging(
            settings.get("logfile"),
            loglevel=loglevel,
            log_max_bytes=settings.get("log_max_bytes", johomu.DEFAULT_LOG_MAX_BYTES),
            log_backup_count=settings.get("log_backup_count", johomu.DEFAULT_LOG_BACKUP_COUNT),
        )
    except ConfigError as exc:
        # configure_logging() already attached the stdout handler before hitting this
        # error (see its implementation), so this still lands as a normal formatted
        # log line - not a raw traceback - and reaches the systemd journal.
        logging.critical("%s", exc)
        sys.exit(1)
    # Here, before the startup banner, so the log an MCP client reads back begins where the run
    # does. Only for the service: --dump and --print are run by hand, possibly as root, and must
    # not leave a file in the state directory that the service then cannot rotate; a control
    # process attaches its own, since two processes rotating one file corrupt it.
    if not (args.print or args.dump or args.control is not None):
        johomu.logs.attach("main", args.settings)


def register_thread_dump_handler() -> None:
    """Register a SIGUSR1 handler that dumps every thread's live stack trace.

    Written to stderr, which the journal captures under systemd.

    A hang produces no exception and therefore no log line of its own, so this
    is the only way to see what every thread is actually blocked on without
    attaching a debugger. SIGUSR1 doesn't exist on every platform (e.g.
    Windows) - skip registration there rather than letting an AttributeError
    take down startup, including plain --version/--help runs. register() also
    needs a real file descriptor for stderr, which isn't guaranteed in every
    embedding context (e.g. a captured/wrapped stream, as under pytest) -
    degrade to a warning rather than taking the whole process down over an
    optional diagnostic.
    """
    if not hasattr(signal, "SIGUSR1"):
        logging.debug("SIGUSR1 is not available on this platform; skipping thread-dump handler registration")
        return
    try:
        faulthandler.register(signal.SIGUSR1, all_threads=True)
    except (ValueError, OSError) as exc:
        logging.warning("Could not register SIGUSR1 thread-dump handler: %r", exc)


def _collectors_file(args):
    """Return the collector settings file this run reads, for messages that point at it.

    Named in full because where it lives depends on how the process was started: the state
    directory under systemd, beside the settings file otherwise.  An operator checking a
    packaged install by hand is the one who needs to see which file was read.

    Args:
        args (argparse.Namespace): parsed CLI arguments

    Returns:
        str: the path
    """
    return collectors_path(resolve_state_dir(args.settings))


def _exit_if_nothing_to_collect(units, requested, settings, args) -> None:
    """Stop with a clear message when there is nothing to collect, unless the MCP server keeps it up.

    Where the MCP server will run for the ``sources:`` list, this warns and returns instead:
    the server is how a first collector is added.

    Two distinct causes land here, logged distinctly so the journal makes clear which one
    happened: nothing was requested at all (``sources:`` empty/absent and no ``--source`` -
    a deliberate "nothing configured" state), or something was requested but every instance
    of it turned out unusable (a Hue-only install whose bridges have no tokens). Spinning a
    supervisor over an empty list would look healthy while collecting nothing, which is the
    worst of the available outcomes - and neither cause resolves itself by waiting, so this
    exits (code 1, the same as a fatal ``ConfigError`` - see the exit-codes table in
    AGENTS.md/README.md) rather than retrying. ``packaging/johomu.service`` marks
    that code ``RestartPreventExitStatus``, so the packaged service is not respawned for
    either cause.

    Re-runs validation with warnings enabled purely to *explain* the second cause: those
    warnings name the slot, the host and what to set, which "nothing to collect" on its own
    does not. There is nothing to validate for the first cause (an empty ``sources:`` list
    has no source blocks to check). Deliberately only on this path - validating an explicit
    ``--source`` on every run would reject configurations that work today, because
    ``--dump`` needs neither ``interval`` nor ``db`` while ``validate_settings()`` requires
    both. Any error it raises has already been logged by validate_settings itself, so it is
    swallowed here rather than replacing the message above.

    Args:
        units (list): work units from ``expand_sources()``
        requested (list): the source names that were asked for
        settings (dict): parsed settings dictionary
        args (argparse.Namespace): parsed CLI arguments, for the settings path used in log labels
    """
    if units:
        return
    if _mcp_keeps_service_up(settings, args):
        # The MCP server is how collectors are added (update_collector_settings) and the log
        # read, and the pool takes on the first one when a reload brings it.
        logging.warning(
            "Nothing to collect yet.  The service keeps running for the MCP server, through "
            "which collectors can be added (update_collector_settings, where collectors.mcp_write "
            "is on); otherwise enable a source in the 'sources:' list in %s and restart the service",
            _collectors_file(args),
        )
        return
    if not requested:
        logging.critical(
            "No sources are configured - nothing to collect. Enable at least one source in "
            "the 'sources:' list in %s (see example_collectors.yaml).",
            _collectors_file(args),
        )
    else:
        logging.critical("Nothing to collect: no worker could be started for %s.", ", ".join(requested))
        # source= is only a single extra name, not a list - but it only needs to be one:
        # when requested has more than one entry, every one of them came from the
        # sources: list (the only other way to reach this branch) and validate_settings()
        # already reads that itself. It's requested==[X] from --source X that needs it
        # explicitly - X isn't necessarily in sources: at all, and without this the Hue
        # slot/host/token warnings this whole re-run exists to surface never fire for a
        # one-off --source run, silently defeating the "explain via warnings" purpose above.
        explain_source = requested[0] if len(requested) == 1 else None
        try:
            johomu.validate_settings(
                settings, source=explain_source, settings_path=args.settings or "settings.yaml", warn=True
            )
        except ConfigError:
            pass
    sys.exit(1)


def _mcp_keeps_service_up(settings, args):
    """Say whether the MCP server will run beside the reloadable pool, keeping the service up.

    Args:
        settings (dict): the settings in use
        args (argparse.Namespace): the parsed command line

    Returns:
        bool: True where the server will start and can reload the ``sources:`` list
    """
    return not (args.print or args.dump or args.source) and johomu.mcp_enabled(settings)


def _report_not_collected(settings, args, units):
    """Say which listed sources will not be collected, and the configuration warnings saying why.

    Once per start and per applied reload, which is the bound the warnings were kept back from
    every handler construction for (see ``general._log_config_warnings``): without it a source
    listed with no usable target, such as a Hue bridge still on the example's placeholder token,
    was missing from the startup line with nothing saying why.

    Args:
        settings (dict): the settings in use
        args (argparse.Namespace): the parsed command line
        units (list): the work units that will run

    Returns:
        list: the listed sources with no work unit, by name
    """
    running = {unit[0] for unit in units}
    missing = [name for name in _requested_sources(settings, args) if name not in running]
    if missing:
        try:
            johomu.validate_settings(settings, settings_path=settings_path_for(args.settings), warn=True, report=False)
        except ConfigError:
            # Already validated to get here; a refusal now would be a second report of nothing new.
            pass
        logging.warning(
            "Listed but not collected, as no target is usable: %s.  The warnings above say why, as "
            "does 'johomu --check-config'",
            render_values(missing),
        )
    return missing


def _requested_sources(settings, args):
    """Return the lowercased source names requested for this run.

    ``--source`` wins; otherwise the ``sources:`` list; otherwise nothing is requested -
    an empty or absent ``sources:`` list is a valid "nothing configured" state, not a
    fallback trigger (see ``_exit_if_nothing_to_collect()``).

    These are *source names*, not work units - ``expand_sources()`` turns them into
    workers, and is the one place that knows a source may have several instances.

    Args:
        settings (dict): parsed settings dictionary
        args (argparse.Namespace): parsed CLI arguments

    Returns:
        list: lowercased source names requested for this run, empty if none
    """
    if args.source:
        return [args.source.lower()]
    return listed_sources(settings)


def _check_config_and_exit(settings, args):
    """Handle ``--check-config``: validate, report, and exit.

    Exits 0 if valid and something is configured, 1 otherwise.

    Args:
        settings (dict): parsed settings dictionary
        args (argparse.Namespace): parsed CLI arguments

    """
    # load_settings() already validated the configured sources above; also validate
    # args.source specifically, since a user checking config for a particular
    # --source shouldn't get a false "OK" if that source isn't part of sources:.
    #
    # warn=True only here: this is the one mode whose whole job is reporting on the
    # configuration, so non-fatal findings (a Hue bridge with no token, say) belong in
    # its output. Everywhere else validate_settings() runs via load_settings() on every
    # DataHandler construction, where the same warning would repeat per source and per
    # retry.
    try:
        johomu.validate_settings(
            settings, source=args.source, settings_path=args.settings or "settings.yaml", warn=True
        )
    except ConfigError as exc:
        print(f"Configuration error: {exc}", file=sys.stderr)
        sys.exit(1)
    # Stored controls are checked here too, because they are configuration even though
    # they do not live in settings.yaml. An operator running --check-config is asking
    # whether this installation would start cleanly, and a control with a stage that
    # forgets a device would otherwise be discovered by the control process at the
    # moment it was meant to start actuating a heater.
    try:
        control_notes = validate_stored_controls(args.settings, settings)
    except ConfigError as exc:
        print(f"Configuration error: {exc}", file=sys.stderr)
        sys.exit(1)
    stored = list_controls(args.settings)
    print(f"Checked {len(stored)} stored control{'' if len(stored) == 1 else 's'}", file=sys.stderr)
    for note in control_notes:
        # A warning rather than an error: the control runs, and for a slow plant against a
        # slow input this may be exactly what its operator meant. Said here because
        # --check-config is where somebody looks before concluding that a loop which
        # oscillates needs less gain.
        print(f"Warning: {note}", file=sys.stderr)
    # A config that validates cleanly but configures nothing to collect isn't "OK" -
    # it's the same "nothing to collect" state _exit_if_nothing_to_collect() stops a
    # real run for, so --check-config must not report success on it either.
    if not _requested_sources(settings, args):
        if not _mcp_keeps_service_up(settings, args):
            print(
                "Configuration error: no sources are configured - nothing would be collected. "
                f"Enable at least one source in the 'sources:' list in {_collectors_file(args)}.",
                file=sys.stderr,
            )
            sys.exit(1)
        # Not an error: the service starts and waits for collectors to be added through MCP.
        print(
            "Note: no sources are configured, so nothing is collected until one is added in the "
            f"'sources:' list in {_collectors_file(args)} or through the MCP server.",
            file=sys.stderr,
        )
    if not controls_enabled(settings) and stored:
        # Said here too, because this is where somebody checks when a control is not running
        # and "Configuration OK" is exactly the answer that sends them looking elsewhere.
        print(
            f"Note: control documents are stored in {control_dir(args.settings)} but "
            f"controls.enabled is not true, so none will run.",
            file=sys.stderr,
        )
    print("Configuration OK")
    sys.exit(0)


def _start_control_supervisor(settings, args):
    """Start the control supervisor in its own thread, or return None.

    Returns None only where the subsystem is switched off, so the ordinary collector
    install starts nothing. An enabled installation with an empty store still gets a
    supervisor, because that is what lets the first control created over MCP run.

    **Nothing is started under --print or --dump**, for the same reason those modes start
    no MCP server, and with more at stake: they are interactive debugging commands that
    print a reading and exit, and starting the supervisor made them spawn a child per
    control and actuate real devices. --dump was the worse half - the atexit handler then
    commanded every device to its safe state on the way out, so asking what a source
    currently reports switched the operator's heating off.

    Args:
        settings (dict): the parsed settings document
        args (argparse.Namespace): the parsed command line

    Returns:
        Supervisor or None: the running supervisor, already started
    """
    if args.print or args.dump:
        return None
    if not controls_enabled(settings):
        # **Silence here is what made "my control is not running" undiagnosable.** The
        # subsystem is off unless switched on, and returning quietly is right for the
        # installations that never use it - but somebody who has written a control document
        # and is watching the journal for it got nothing at all: no error, no mention of
        # controls, and a service collecting normally. The documents are only read to say so,
        # which costs one directory listing on a path that then does nothing else.
        stored = list_controls(args.settings)
        if stored:
            logging.warning(
                "%s control document(s) are stored in %s but controls.enabled is not true, so none will run: %s",
                len(stored),
                control_dir(args.settings),
                render_values(stored),
            )
        return None
    # Once, here, rather than in each control's process: the setting is the installation's,
    # and a line per control saying the same thing would be the noise that hides it.
    log_record_destination(settings)
    names = list_controls(args.settings)
    supervisor = Supervisor(names, settings_file=args.settings, enabled=enabled_sources(settings))
    supervised = list(supervisor.children)
    # **Started even with nothing to supervise**, which it did not used to be. An empty
    # supervisor looked like a thread and a banner about nothing, and that was true until
    # the MCP write tools existed - now it is the thing that lets the *first* control an
    # operator creates actually start. Without it, an install that enables controls and then
    # creates one over MCP has nowhere to send the reload request, and the control sits on
    # disk until the service is restarted, which is exactly the restart this subsystem exists
    # to avoid. The same applies when every stored control was unusable and one is then
    # fixed. One idle selector loop is a small price for the create-and-run path working.
    if not names:
        logging.info(
            "Controls are enabled and none are stored yet. They live in %s, one YAML document "
            "each, and one created from here will start without a restart",
            control_dir(args.settings),
        )
    elif not supervised and supervisor.faulty:
        # Every stored control was disabled or unusable, and each unusable one said why.
        logging.error("No stored control could be supervised, so none are running")
    elif not supervised:
        # Every stored control is disabled, which is a choice rather than a fault; each said so.
        logging.info("No stored control is enabled, so none are running")
    thread = threading.Thread(target=supervisor.run, args=(SHUTDOWN,), name="control-supervisor", daemon=True)
    thread.start()
    atexit.register(_stop_supervising, supervisor, thread)
    if supervised:
        # From what is actually being supervised rather than from what was found on disk: a
        # control skipped for being unreadable said so on its own line, and a banner counting
        # it too would have an operator looking for a process that was never started. Absent
        # entirely where nothing is supervised, because the lines above already said why and
        # "Supervising 0 control(s): none" adds a second way of saying it.
        logging.info("Supervising %s control(s): %s", len(supervised), render_values(supervised))
    return supervisor


def _stop_supervising(supervisor, thread) -> None:
    """Bring the supervisor's thread down, then make sure every device is safe.

    **The thread is stopped before the devices are, which it was not.** ``stop_all`` used to
    be registered directly, and a signal exits through ``sys.exit`` - which runs atexit
    handlers while a daemon thread is still going. So the main thread walked the children,
    terminating and releasing each one, while the supervisor thread was inside ``poll()``
    doing the same thing to the same children: ``_release`` closes a descriptor, unregisters
    it from the selector and clears the fields, none of it guarded, so the second one through
    met a ``None`` process or a closed descriptor and raised. An exception there aborts the
    atexit handler, and every control after it in the walk keeps its devices energised.

    Not an exotic race. ``systemctl stop`` signals every process in the cgroup at once, so
    every control reaches EOF at exactly the moment this runs.

    Joining first makes the ordinary path single-threaded: the loop sees the event, leaves,
    and runs its own ``stop_all`` from the ``finally``, after which this one returns
    immediately because it is once-only. The join is bounded because a wedged supervisor must
    not stop the process exiting, and the fallback on a timeout is to make the devices safe
    from here anyway - the race is then back, but only in the case where the alternative is
    leaving heaters on with certainty rather than by chance.

    Args:
        supervisor (Supervisor): the supervisor to stop
        thread (threading.Thread): the thread running it
    """
    SHUTDOWN.set()
    # One poll interval to notice, its own teardown to run, and a margin. **Scaled by the
    # number of controls**, because the teardown terminates and waits for each child in turn:
    # a fixed timeout gave up part way through the walk on any installation with more than one
    # slow device, which is precisely when it matters that it finishes.
    deadline = SUPERVISOR_JOIN_MARGIN_SECONDS + supervisor.teardown_seconds()
    thread.join(timeout=deadline)
    if not thread.is_alive():
        # Its own `finally` has already run the teardown; this is once-only and returns.
        supervisor.stop_all()
        return
    if supervisor.teardown == "running":
        # **Wait for it rather than walking the same children behind it.** A second walk is
        # the race the join exists to avoid - two threads releasing one descriptor - but
        # giving up here would leave whatever it had not reached yet energised, which is the
        # outcome the whole handler exists to prevent.
        #
        # Waiting is safe because a teardown that has *started* is not wedged: every step in
        # it is bounded, a kill cannot be ignored, and each safe-state command carries its
        # source's own timeout. So this grants one more full teardown budget, which bounds
        # the wait at twice the estimate rather than leaving it open.
        logging.warning(
            "The control supervisor is still stopping after %.0fs, so this is waiting another %.0fs "
            "for it to finish rather than commanding the same devices from here",
            deadline,
            deadline,
        )
        thread.join(timeout=deadline)
        if supervisor.teardown == "finished":
            return
        # Out of patience rather than out of options: say which controls were left, because
        # that is the list somebody has to go and look at.
        logging.error(
            "The control supervisor did not finish stopping within %.0fs, so these controls may "
            "have devices still energised: %s. They are commanded safe again at the next start",
            deadline * 2,
            render_values(sorted(supervisor.children)),
        )
        return
    logging.warning(
        "The control supervisor did not stop within %.0fs, so its devices are being made safe "
        "from the exit handler while it is still running",
        deadline,
    )
    supervisor.stop_all()


def _run_control_and_exit(args):
    """Run one control as this process, and exit with what it did.

    **Refuses `--print` and `--dump`.** Those promise to start nothing and actuate nothing,
    and this path runs before the guards that keep that promise for the supervisor and the
    MCP server - so `--control NAME --print` started a real control loop commanding real
    devices, the loudest possible breach of the quietest flag. Refused rather than ignored:
    somebody who typed both wanted one of them, and guessing which is worse than saying so.
    The check lives here rather than at the call site so it cannot be walked past by a second
    caller.

    Args:
        args (argparse.Namespace): the parsed command line
    """
    if args.print or args.dump:
        logging.critical("--control cannot be combined with --print or --dump: those start nothing by design")
        sys.exit(2)
    beat = heartbeat_writer(args.heartbeat_fd) if args.heartbeat_fd is not None else None
    try:
        run_control(args.control, settings_file=args.settings, heartbeat=beat)
    except StartingStateError as exc:
        # Said once, as an error and not a traceback: a bridge that is down as the service
        # starts is an ordinary event, and its supervisor starts this control again later.
        logging.error("Control %r has not started: %r", args.control, exc)
        sys.exit(STARTING_STATE_EXIT)
    except ConfigError as exc:
        # A configuration fault, so no retry helps until somebody has changed something.
        # Reported as the operator's problem rather than as a traceback.  The supervisor
        # restarts every exit with a growing delay, this one included.
        logging.critical("Control %r cannot run: %r", args.control, exc)
        sys.exit(1)
    sys.exit(0)


def _check_config_under_systemd_and_exit(args, credentials) -> None:
    """Run ``--check-config`` as systemd runs the service, then exit with its verdict.

    The service's stored credentials are decrypted by systemd for the service alone, so a check
    by hand would find them missing and fail a configuration that works.  Run in a transient
    unit given the same credentials, the check sees what the service sees.

    Args:
        args (argparse.Namespace): parsed CLI arguments, with ``settings`` settled
        credentials (list): the service's ``name:path`` credentials, from
            :func:`johomu.locations.service_credentials`
    """
    print(
        f"johomu: checking under systemd as the service runs, so that its {len(credentials)} stored "
        "credential(s) are decrypted for the check",
        file=sys.stderr,
    )
    try:
        argv = check_under_systemd_argv(settings_path_for(args.settings), resolve_state_dir(args.settings), credentials)
        result = run_command(argv, timeout=CHECK_UNDER_SYSTEMD_TIMEOUT)
    except (ConfigError, ProcessError) as exc:
        print(f"Configuration error: could not run the check under systemd: {exc}", file=sys.stderr)
        sys.exit(1)
    sys.stdout.write(result.stdout_text)
    sys.stderr.write(result.stderr_text)
    if not result.ok:
        # systemd-run's own failures (no running systemd, say) come back on its stderr, above;
        # this says what was being attempted, which its message does not.
        print(f"johomu: the check under systemd exited with status {result.returncode}", file=sys.stderr)
    sys.exit(0 if result.ok else 1)


def _settle_locations_or_exit(args) -> None:
    """Settle where the settings and the state are, and become their owner when run as root.

    Before anything is read, so the settings come from the packaged default where none was
    given, and before anything is written, so no file is left owned by root.  For
    ``--check-config``, says which files it is about to check.

    Args:
        args (argparse.Namespace): parsed CLI arguments; ``settings`` is replaced by the path
            to use
    """
    try:
        args.settings = apply_locations(args.settings, args.state_dir)
        credentials = service_credentials(args.settings) if args.check_config else []
        if credentials:
            _check_config_under_systemd_and_exit(args, credentials)
        switched_to = run_as_state_owner(resolve_state_dir(args.settings))
    except ConfigError as exc:
        print(f"Configuration error: {exc}", file=sys.stderr)
        sys.exit(1)
    if switched_to:
        print(
            f"johomu: running as {switched_to!r} rather than root, since that user owns "
            f"{resolve_state_dir(args.settings)}: anything written there stays usable by the service",
            file=sys.stderr,
        )
    if args.check_config:
        # Said first, so that whatever follows, an error included, is read against the files it
        # is about: checking the wrong place must never look like a clean pass.
        print(f"Checking the fixed settings in {settings_path_for(args.settings)}", file=sys.stderr)
        print(f"Checking the collector settings in {_collectors_file(args)}", file=sys.stderr)
        print(f"Checking the controls stored in {control_dir(args.settings)}", file=sys.stderr)


def main() -> None:
    """Run the collector until it is asked to stop.

    Most paths end in ``sys.exit`` - a configuration error, ``--check-config``, ``--version``,
    or a signal - but a single-worker run returns normally when its worker stops, and the
    module entrypoint calls this directly rather than wrapping it in ``sys.exit``.
    """
    # register the signal handler for ctrl-c and termination
    signal.signal(signal.SIGINT, signal_handler)
    signal.signal(signal.SIGTERM, signal_handler)
    register_thread_dump_handler()

    # parse the command line arguments first so --version/--help/--check-config work without a
    # settings.yaml present
    arg_parse = argparse.ArgumentParser(
        description="Collect from smart-home and energy devices into InfluxDB, run control loops and serve MCP"
    )
    arg_parse.add_argument(
        "--version",
        action="version",
        version=f"%(prog)s {__version__}",
    )
    arg_parse.add_argument(
        "--settings",
        dest="settings",
        type=str,
        default=None,
        help=(
            "path to the fixed settings file (default: /etc/johomu/settings.yaml on a packaged "
            "install, otherwise settings.yaml in the project root)"
        ),
    )
    arg_parse.add_argument(
        "--state-dir",
        dest="state_dir",
        type=str,
        default=None,
        help=(
            "directory holding collectors.yaml, the controls and everything the service writes "
            "(default: the unit's StateDirectory under systemd, /var/lib/johomu with a packaged "
            "install's own settings file, otherwise the directory the settings file is in)"
        ),
    )
    arg_parse.add_argument(
        "--check-config",
        required=False,
        action="store_true",
        help=(
            "validate the fixed settings, the collector settings and the stored controls, "
            "say which files were checked, and exit (0 if valid, 1 if invalid)"
        ),
    )
    arg_parse.add_argument(
        "-v",
        "--verbose",
        required=False,
        action="store_true",
        help="enable DEBUG-level logging (overrides the 'loglevel' settings.yaml key)",
    )
    arg_parse.add_argument(
        "-d",
        "--dump",
        required=False,
        action="store_true",
        help=("dump the data to the console one time and exit. This requires a source to be specified"),
    )
    arg_parse.add_argument(
        "-p",
        "--print",
        required=False,
        action="store_true",
        help="print the raw data rather than sending it to InfluxDB",
    )
    arg_parse.add_argument(
        "-s",
        "--source",
        required=False,
        dest="source",
        type=str,
        help=(
            "the source of the data to send to InfluxDB (hue, zappi, etc.). "
            "If this parameter is omitted, all sources in the settings file 'sources' list are started. "
            "If no sources are configured, the process logs that plainly and exits, unless the MCP "
            "server is enabled, which keeps it running so they can be added."
        ),
    )
    arg_parse.add_argument(
        "--control",
        required=False,
        dest="control",
        type=str,
        help=(
            "run one stored control as this process, rather than collecting. "
            "One process per control; the supervisor starts these, and an operator rarely does"
        ),
    )
    arg_parse.add_argument(
        "--heartbeat-fd",
        required=False,
        dest="heartbeat_fd",
        type=int,
        help=(
            "an inherited pipe to beat down once per cycle, so a supervisor can tell a slow "
            "control from a dead one. Set by the supervisor when it starts a control"
        ),
    )
    args = arg_parse.parse_args()

    _settle_locations_or_exit(args)

    # load settings once for defaults and configured source list
    try:
        settings = johomu.load_settings(args.settings)
    except ConfigError as exc:
        if args.check_config:
            print(f"Configuration error: {exc}", file=sys.stderr)
        sys.exit(1)

    if args.check_config:
        _check_config_and_exit(settings, args)

    _configure_logging_or_exit(settings, args)

    if args.control is not None:
        # `is not None` rather than truthiness: `--control ""` is a name somebody meant to
        # pass, and treating it as absent would start the collector instead of saying the
        # name is unusable. An empty name fails in the store, which is where it should.
        #
        # Before the collector's own setup, and it never returns to it: a control process
        # collects nothing, serves no MCP, and starting a worker here would put two things
        # in one process that the supervisor expects to kill independently.
        _run_control_and_exit(args)

    requested = _requested_sources(settings, args)
    units = johomu.expand_sources(requested, settings)

    # "workers=", not "sources=": with an instanced source the two differ, and the useful
    # thing to see at startup is what will actually run - one entry per bridge, labelled.
    # Logged before the nothing-to-collect check below, so even that exit is preceded by
    # the normal version/intent banner rather than only the critical line.
    logging.info(
        "Starting johomu v%s (workers=%s)",
        __version__,
        ", ".join(worker_label(*unit) for unit in units) or "none",
    )

    # After the nothing-to-collect check, not before. For the supervisor that is the
    # stronger requirement of the two: it spawns children that command real devices, and
    # started any earlier it would actuate heaters and then have them killed when an
    # unusable source configuration exits the process a moment later. Startup validation
    # finishes before anything is switched on.
    #
    # Still before the MCP server, so a client connecting immediately is told what is
    # running rather than that nothing is.
    #
    _exit_if_nothing_to_collect(units, requested, settings, args)
    _report_not_collected(settings, args, units)
    if not (args.print or args.dump):
        # Before anything can write: the collectors and the MCP server share this process's
        # spool. --print and --dump never write, so they take no spool and leave none.
        johomu.writer.configure("main", settings, args.settings)
    stagger = settings.get("stagger_seconds", DEFAULT_STAGGER_SECONDS)
    # Made before the MCP server, which applies collector settings through it.
    pool = None if args.dump or (args.source and len(units) == 1) else WorkerPool(units, args, stagger, settings)
    supervisor = _start_control_supervisor(settings, args)
    # Not for sources named on the command line: they override sources:, so a reload could
    # not follow the list.
    server = maybe_start_mcp_server(settings, args, supervisor=supervisor, pool=None if args.source else pool)
    if pool is not None:
        pool.stay_up = server is not None
    if args.dump:
        if len(requested) > 1:
            logging.error("The --dump option requires --source when running in multi-source mode.")
            sys.exit(1)
        _dump_source_and_exit(units, args)

    if args.source and len(units) == 1:
        # A source named on the command line runs on this thread, so that a signal unwinds
        # through a streaming source's finally and it disconnects. Everything from the sources:
        # list goes to the reloadable pool, even one worker, because that is what can take on a
        # second when the list changes; several named instances get a pool nothing reloads.
        run_one_worker(units[0], args)
        return
    run_workers(units, args, stagger, settings, pool=pool)


def _dump_source_and_exit(units, args):
    """Collect one reading per work unit, print it as JSON, and exit - the ``--dump`` mode.

    A one-shot manual/debugging run has no worker loop to retry it with backoff, so a
    connection failure exits with a distinct code (2) rather than an unhandled traceback,
    and a config problem exits 1.

    A source with several instances (a multi-bridge Hue install) dumps every one, as a
    JSON object keyed by instance. That shape is used whenever the source is instanced -
    including when it has only one bridge - rather than switching between a bare object and
    a keyed one depending on how many are configured, which would make anything reading the
    output depend on the operator's bridge count.

    One unreachable instance does not suppress the others: what succeeded is still printed,
    the failure is reported, and the exit code is 2 - a partial result *with* its failure
    status, rather than silence.

    Args:
        units (list): the ``(source, instance)`` work units to dump
        args (argparse.Namespace): parsed CLI arguments

    """
    instanced = any(instance is not None for _, instance in units)
    collected, failed = {}, []
    for source, instance in units:
        try:
            data_handler = johomu.get_class(source, args.settings, instance=instance)
            collected[instance] = data_handler.get_data()
        except ConfigError as exc:
            logging.critical("'%s' has a configuration problem: %r", worker_label(source, instance), exc)
            sys.exit(1)
        except SourceConnectionError as exc:
            logging.error("'%s' failed: %r", worker_label(source, instance), exc)
            failed.append(instance)

    if instanced:
        print(json.dumps(collected, indent=4))
    elif collected:
        # A single-target source keeps its historical bare-object output.
        print(json.dumps(next(iter(collected.values())), indent=4))
    sys.exit(2 if failed else 0)


def run_one_worker(unit, args) -> None:
    """Run a single work unit on this thread, in either print or send mode.

    Used for a source named with ``--source`` that has one worker: a signal raises SystemExit
    on this thread and unwinds through the MQTT transport's ``finally`` to disconnect.  Not
    reloadable, since the command line chose what runs.  Everything else goes to
    ``run_workers()``; only a run from the ``sources:`` list gives its pool to the MCP server to
    reload.

    Args:
        unit (tuple): the ``(source, instance)`` work unit to run
        args (argparse.Namespace): parsed CLI arguments
    """
    source, instance = unit
    label = worker_label(source, instance)
    data_handler = None

    failure_count = 0
    next_update = time.time()
    scheduled = False
    while True:
        try:
            if data_handler is None:
                data_handler = johomu.get_class(source, args.settings, instance=instance)
                if not scheduled and _collect_at(data_handler) is not None:
                    # As in the pool's workers: the first collection waits for the time of
                    # day, and only the first, so a retry keeps its backoff.
                    next_update = _first_collection(label, data_handler, next_update)
                    time.sleep(max(0, next_update - time.time()))
                scheduled = True
            if _should_stream(data_handler):
                # Blocks until shutdown, streaming points as they arrive. On a signal the
                # handler sets SHUTDOWN and raises SystemExit on this thread, which unwinds
                # through stream_mqtt_messages' finally to disconnect cleanly; a broker
                # failure at startup raises and is handled by the backoff branch below.
                stream_source_data(source, args, data_handler, SHUTDOWN)
                return
            started = time.time()
            interval = collect_source_data(source, args, data_handler)
            next_update = _next_update(data_handler, next_update, started, interval)

            failure_count = 0
            maybe_send_heartbeat(args, data_handler, source, ok=True, consecutive_failures=0)
        except ConfigError as exc:
            logging.critical("'%s' has a configuration problem and will not be retried: %r", label, exc)
            maybe_send_heartbeat(args, data_handler, source, ok=False, consecutive_failures=failure_count + 1)
            sys.exit(1)
        except Exception as exc:  # pylint: disable=broad-exception-caught
            failure_count += 1
            restart_delay = get_backoff_delay(failure_count)
            logging.warning(
                "'%s' failed: %r. Restarting in %s seconds (attempt %s).",
                label,
                exc,
                restart_delay,
                failure_count,
            )
            maybe_send_heartbeat(args, data_handler, source, ok=False, consecutive_failures=failure_count)
            data_handler = None
            next_update = time.time() + restart_delay

        sleep_time = max(0, next_update - time.time())
        time.sleep(sleep_time)


def run_workers(units, args, stagger_seconds, settings=None, pool=None):
    """Run every work unit concurrently, with staggered start offsets.

    One thread per unit, so a source with several instances (a multi-bridge Hue install)
    gets one worker per bridge, each with its own backoff - an unreachable bridge delays
    only itself. The stagger runs across the *expanded* list, so bridges are spread out
    exactly as separate sources are, rather than all hitting their bridges at once.

    Args:
        units (list): ``[(source, instance), ...]`` from ``expand_sources()``
        args (argparse.Namespace): parsed CLI arguments
        stagger_seconds (int): delay between worker start offsets (coerced to int)
        settings (dict or None): parsed settings dict, used to read each source's own ``interval`` for the stall
            watchdog's threshold; None (the default) falls back to STALL_WARNING_SECONDS for every worker
        pool (WorkerPool or None): a pool already made for these units, where something else
            was given it before the workers start; None makes one
    """
    if pool is None:
        pool = WorkerPool(units, args, stagger_seconds, settings)
    pool.start()
    pool.run()


def _stagger_step(stagger_seconds):
    """Return the delay between workers' starts, from the ``stagger_seconds`` setting.

    Args:
        stagger_seconds (object): the setting as written

    Returns:
        int: seconds, never negative; 0 for a value that is not a whole number, with a warning
    """
    try:
        stagger_value = int(stagger_seconds)
    except (TypeError, ValueError):
        logging.warning("Invalid 'stagger_seconds' value '%s' in configuration; defaulting to 0.", stagger_seconds)
        stagger_value = 0
    return max(0, stagger_value)


#: Top-level settings only the pool reads, so a change to them rebuilds no worker.
_POOL_SETTINGS = frozenset({"sources", "stagger_seconds"})


def _unit_settings(settings, source):
    """Return the part of the settings a source's worker could depend on.

    Everything except the other sources' sections and what only the pool reads.  Wider than
    any one handler reads, deliberately: rebuilding a worker that did not need it costs a new
    handler and keeps its schedule, where missing one that did leaves it on old settings.

    Args:
        settings (dict or None): the merged settings, or None where they are not known
        source (str): the worker's source

    Returns:
        dict or None: the settings to compare, or None where they are not known
    """
    if settings is None:
        return None
    others = set(known_sources()) - {source}
    return {key: value for key, value in settings.items() if key not in others and key not in _POOL_SETTINGS}


class ReloadRequest:
    """A request for a :class:`WorkerPool` to apply the settings as they now are, and its outcome."""

    def __init__(self):
        """Create a request that has not been applied yet."""
        self.done = threading.Event()
        self.outcome = None

    def finish(self, outcome) -> None:
        """Record what the reload did, and wake anyone waiting for it.

        Args:
            outcome (dict): see :meth:`WorkerPool.reload`
        """
        self.outcome = outcome
        self.done.set()


class WorkerPool:
    """Run one worker per work unit, restart those that die, and apply changed settings.

    One thread per unit, so a source with several instances (a multi-bridge Hue install)
    gets one worker per bridge, each with its own backoff - an unreachable bridge delays
    only itself. The stagger runs across the *expanded* list, so bridges are spread out
    exactly as separate sources are, rather than all hitting their bridges at once.

    **Changed settings are applied without restarting the process**, by :meth:`reload`, which
    runs on the pool's own thread when :meth:`request_reload` asks for it.  A worker whose
    settings did not change is left alone, timer and all; one whose did is rebuilt and keeps
    its schedule; one whose source left the list stops, and one that joined it starts.
    """

    def __init__(self, units, args, stagger_seconds, settings=None):
        """Create a pool for the given units without starting anything.

        Args:
            units (list): ``[(source, instance), ...]`` from ``expand_sources()``
            args (argparse.Namespace): parsed CLI arguments
            stagger_seconds (object): delay between worker start offsets, as the setting holds it
            settings (dict or None): the merged settings the units came from, used for each
                source's stall threshold and to tell which workers a reload changes; None falls
                back to STALL_WARNING_SECONDS and treats every worker as changed
        """
        self.args = args
        self.settings = settings
        self.units = list(units)
        self.stagger = _stagger_step(stagger_seconds)
        self.stopped_units = set()
        self.last_activity = {}
        self.stalled_units = set()
        # unit -> [control, worker function, thread]
        self._workers = {}
        self._requests = queue.SimpleQueue()
        self._listeners = []
        # Whether to keep running once every collector has stopped on a configuration problem:
        # true while the MCP server is up, through which the fault can be read and fixed.
        self.stay_up = False
        self._said_all_stopped = False

    def subscribe(self, listener) -> None:
        """Have something told whenever a reload is applied, on the pool's own thread.

        Args:
            listener (collections.abc.Callable): called with the settings before and after;
                may return a note for whoever asked for the reload, or None
        """
        self._listeners.append(listener)

    def start(self) -> None:
        """Start every unit's worker, staggered."""
        for index, unit in enumerate(self.units):
            self._start(unit, self.stagger * index)

    def _start(self, unit, delay) -> None:
        """Start one unit's worker.

        Args:
            unit (tuple): the work unit
            delay (float): seconds before its first collection
        """
        control = WorkerControl()
        worker = create_source_worker(unit, delay, self.args, self.stopped_units, self.last_activity, control=control)
        self._workers[unit] = [control, worker, spawn_source_thread(worker)]

    def run(self) -> None:
        """Supervise the workers until the process stops, then ask them all to stop."""
        try:
            while True:
                self._apply_reload_requests()
                self.supervise()
                time.sleep(1)
        finally:
            self.stop()

    def supervise(self) -> None:
        """Restart a worker that died, and warn about one that stopped making progress.

        A worker that gave up on a configuration problem is left stopped.  Once every worker
        has, nothing is collecting and waiting changes nothing, so the process exits 1 - unless
        :attr:`stay_up` is set, because the MCP server is running: through it the log can be
        read and the collector settings fixed, and the reload that follows starts the workers
        again.  A pool with no workers at all - nothing listed yet, or every one removed while
        the MCP server is up - is not "every worker stopped", and is left waiting for a reload.
        """
        for unit, entry in self._workers.items():
            control, worker, thread = entry
            if not thread.is_alive() and unit not in self.stopped_units and not control.retired:
                logging.warning("'%s' worker stopped unexpectedly. Restarting worker thread.", worker_label(*unit))
                entry[2] = spawn_source_thread(worker)
        self._check_all_stopped()
        check_for_stalled_sources(self.units, self.stopped_units, self.last_activity, self.stalled_units, self.settings)

    def _check_all_stopped(self) -> None:  # noqa: DOC502 - SystemExit comes from sys.exit
        """Exit 1 once every worker has stopped on a configuration problem, or say why not.

        Raises:
            SystemExit: every worker has stopped and nothing could fix that without a restart
        """
        if not self._workers or not set(self._workers) <= self.stopped_units:
            self._said_all_stopped = False
            return
        if not self.stay_up:
            logging.error("Every collector has stopped on a configuration problem, so the service is exiting")
            sys.exit(1)
        if not self._said_all_stopped:
            # Once per occurrence, not once a second: the reason for each is already logged.
            logging.error(
                "Every collector has stopped on a configuration problem.  The service keeps running "
                "for the MCP server, through which the log can be read (read_logs) and the collector "
                "settings fixed (update_collector_settings, where collectors.mcp_write is on); "
                "otherwise fix %s and restart the service",
                collectors_path(resolve_state_dir(self.args.settings)),
            )
            self._said_all_stopped = True

    def request_reload(self):
        """Ask the pool to apply the settings as they now are, on its next pass.

        Safe from any thread.  The pool reads the settings itself, so a request carries
        nothing, and several made before it gets to them are applied as one.

        Returns:
            ReloadRequest: the request, whose ``done`` is set once it has been applied or
            refused, with its ``outcome`` set to what :meth:`reload` returned
        """
        request = ReloadRequest()
        self._requests.put(request)
        return request

    def _apply_reload_requests(self) -> None:
        """Apply every waiting request with one reload."""
        waiting = []
        while True:
            try:
                waiting.append(self._requests.get_nowait())
            except queue.Empty:
                break
        if not waiting:
            return
        outcome = self.reload()
        for request in waiting:
            request.finish(outcome)

    def reload(self):
        """Read the settings again and bring the workers into line with them.

        Returns rather than raises: a reload that cannot be applied leaves every worker as it
        was, and the caller is told why in the result.

        Returns:
            dict: ``applied`` (bool); where applied, the labels of the workers ``started``,
            ``rebuilt`` and ``stopped``, the listed sources ``not_collected`` for want of a
            usable target, and the ``notes`` listeners returned; where not, ``error``, saying why
        """
        try:
            # Quietly: load_settings logs a refusal at CRITICAL for startup, which exits on it,
            # where here the service carries on and _refuse reports it once.
            settings = johomu.load_settings(self.args.settings, report=False)
        except ConfigError as exc:
            return self._refuse(f"the settings cannot be used: {exc}")
        units = johomu.expand_sources(_requested_sources(settings, self.args), settings)
        if not units and not self.stay_up:
            # Unreachable from the MCP server, which sets stay_up; kept for any other caller,
            # since a pool with nothing to run and nothing to reload it would idle for ever.
            return self._refuse("nothing would be collected")
        stopped, rebuilt, started = self._changes(settings, units)
        for unit in stopped:
            self._workers.pop(unit)[0].retire()
            self.stopped_units.discard(unit)
            self.stalled_units.discard(unit)
            self.last_activity.pop(unit, None)
        for unit in rebuilt:
            if unit in self.stopped_units:
                # It gave up on a configuration problem, which these settings may be the fix for.
                self.stopped_units.discard(unit)
                self._workers[unit][0].retire()
                self._start(unit, 0)
            else:
                self._workers[unit][0].rebuild()
        self.stagger = _stagger_step(settings.get("stagger_seconds", DEFAULT_STAGGER_SECONDS))
        for index, unit in enumerate(started):
            self._start(unit, self.stagger * index)
        self.units = units
        previous, self.settings = self.settings, settings
        outcome = {
            "applied": True,
            "started": [worker_label(*unit) for unit in started],
            "rebuilt": [worker_label(*unit) for unit in rebuilt],
            "stopped": [worker_label(*unit) for unit in stopped],
            "not_collected": _report_not_collected(settings, self.args, units),
            "notes": self._tell_listeners(previous, settings),
        }
        logging.info(
            "Collector settings reloaded: started %s; rebuilt %s; stopped %s",
            render_values(outcome["started"]),
            render_values(outcome["rebuilt"]),
            render_values(outcome["stopped"]),
        )
        return outcome

    def _changes(self, settings, units):
        """Return which workers new settings stop, rebuild and start, without changing any.

        A worker stopped by a configuration problem is rebuilt whenever it is kept, changed or
        not: the settings just read are usable, which the ones it stopped on may not have been -
        a hand edit that broke the file and was then put back leaves its own section as it was.
        One whose problem remains stops again, and says why again.

        Args:
            settings (dict): the settings just read
            units (list): the work units they expand to

        Returns:
            tuple: ``(stopped, rebuilt, started)``, three lists of work units
        """
        wanted = set(units)
        stopped = [unit for unit in self._workers if unit not in wanted]
        started = [unit for unit in units if unit not in self._workers]
        rebuilt = [
            unit
            for unit in units
            if unit in self._workers
            and (
                unit in self.stopped_units
                or _unit_settings(settings, unit[0]) != _unit_settings(self.settings, unit[0])
            )
        ]
        return stopped, rebuilt, started

    def _tell_listeners(self, previous, settings):
        """Tell each listener about an applied reload, and collect what they have to say.

        A listener that fails is logged and passed over: the reload has been applied, and the
        collectors must not stop supervising because something else could not keep up.

        Args:
            previous (dict or None): the settings before
            settings (dict): the settings now

        Returns:
            list: the notes listeners returned
        """
        notes = []
        for listener in self._listeners:
            try:
                note = listener(previous, settings)
            except Exception:  # pylint: disable=broad-exception-caught
                logging.exception("Something told of the reload of the collector settings could not act on it")
                continue
            if note:
                notes.append(note)
        return notes

    @staticmethod
    def _refuse(reason):
        """Log that a reload was refused, and return its outcome.

        Args:
            reason (str): why

        Returns:
            dict: the refused outcome
        """
        logging.error("The collector settings were not reloaded, so every collector carries on as it was: %s", reason)
        return {"applied": False, "error": reason}

    def stop(self) -> None:
        """Ask every worker to stop, and give a streaming one a moment to disconnect cleanly."""
        for control, _, _ in self._workers.values():
            control.retire()
        deadline = time.monotonic() + WORKER_STOP_SECONDS
        for _, _, thread in self._workers.values():
            thread.join(timeout=max(0, deadline - time.monotonic()))


def _stall_threshold_seconds(source, settings):
    """Return how long a source may go without activity before it is flagged as stalled.

    STALL_WARNING_SECONDS, or STALL_INTERVAL_MULTIPLIER times the source's own configured
    ``interval`` if that is larger - a source legitimately sleeps for its full interval
    between cycles, so a flat threshold shorter than that would flag every long-interval
    source (e.g. speedtest's 6-hour default) as stalled on every single cycle. Falls back
    to the flat threshold if
    ``settings``/the source's ``interval`` isn't available or isn't a finite positive
    number. ``.inf`` is valid YAML and passes a plain ``> 0`` check, so without the
    explicit finiteness check it would produce an infinite threshold - which raises
    when the CRITICAL log message formats it with ``%d``. (``.nan`` was already
    harmless here: NaN comparisons are always False, so ``interval > 0`` alone
    already rejected it - this check is kept for both anyway, since relying on
    that comparison quirk for NaN specifically would be a fragile thing to depend on.)

    Args:
        source (str): source name
        settings (dict or None): parsed settings dict, or None

    Returns:
        int or float: how long a worker may go without progress before it is reported stalled
    """
    interval = ((settings or {}).get(source) or {}).get("interval")
    if (
        isinstance(interval, (int, float))
        and not isinstance(interval, bool)
        and math.isfinite(interval)
        and interval > 0
    ):
        return max(STALL_WARNING_SECONDS, interval * STALL_INTERVAL_MULTIPLIER)
    return STALL_WARNING_SECONDS


def check_for_stalled_sources(units, stopped_units, last_activity, stalled_units, settings=None):
    """Warn about a worker whose thread is alive but has stopped making progress.

    Fires when a worker has made no progress, success or failure, for longer than its
    stall threshold (see ``_stall_threshold_seconds``). The thread-is_alive() check above
    cannot catch this, since a thread stuck mid-instruction - such as the
    GIL-starvation-shaped hang this was added to diagnose - never dies, it just stops
    making progress silently. Logs once per stall (tracked via ``stalled_units``)
    rather than every supervisor tick, and clears the flag once activity
    resumes so a later recurrence warns again.

    Everything here is keyed by **work unit**, not source name: a source running several
    workers (a multi-bridge Hue install) needs the watchdog to say *which* one stopped, and
    to keep one stalled bridge from being mistaken for the whole source. The threshold is
    still per source, since the interval is a property of the settings block.

    Args:
        units (list): the work units being supervised, ``[(source, instance), ...]``
        stopped_units (set): units that gave up permanently (ConfigError) - excluded
        last_activity (dict): shared dict from create_source_worker(), unit -> last successful-or-failed cycle's
            time.time()
        stalled_units (set): units already warned about the current stall - mutated in place so the caller's loop sees
            updates
        settings (dict or None): parsed settings dict, for per-source interval-aware thresholds; None falls back to
            STALL_WARNING_SECONDS for every worker
    """
    now = time.time()
    for unit in units:
        if unit in stopped_units:
            continue
        last = last_activity.get(unit)
        if last is None:
            continue
        source, _ = unit
        threshold = _stall_threshold_seconds(source, settings)
        if now - last > threshold:
            if unit not in stalled_units:
                logging.critical(
                    "'%s' has not completed a cycle (success or failure) in over %d "
                    "seconds - its worker thread is likely stuck rather than merely slow. Send "
                    "SIGUSR1 to this process (e.g. 'systemctl kill -s SIGUSR1 johomu') to "
                    "dump every thread's stack trace to the log, and raise this as an issue.",
                    worker_label(*unit),
                    threshold,
                )
                stalled_units.add(unit)
        else:
            stalled_units.discard(unit)


if __name__ == "__main__":
    main()
