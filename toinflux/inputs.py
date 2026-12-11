"""Reading a control's inputs: InfluxDB first, a live fetch only when it must.

A control loop needs a recent value for each of its declared inputs. It reads them from
InfluxDB rather than from the device, because the collector is already writing them there
and because several controls sharing an input must not each go to the device for it.

A live fetch happens only when the newest stored point is older than **both** that input's
``max_age`` and the source's minimum interval, whichever is larger - so a control cannot
reach a device more often than the source allows by asking for fresher data. When it does
fetch, the value is written back. That write-back is what makes the database the shared
state: the next control to ask reads what this one just stored, so no other coordination is
needed for the ordinary case.

This module deliberately imports nothing from the MCP layer. A control runs with the MCP
server absent entirely, and importing ``toinflux.mcp_read`` would pull an HTTP server stack
into every control process to ask what the last temperature reading was.

The minimum interval's settings key is ``general.MINIMUM_INTERVAL_KEY``, declared there because
``--check-config`` validates it and this module imports ``influx``, which imports
``general``: owning the name here and importing it back would be a cycle.
"""

__author__ = "Gavin Lucas"
__copyright__ = "Copyright (C) 2025 Gavin Lucas"
__license__ = "MIT"

import fcntl
import logging
import math
import os
import random
import re
import stat
import time
from contextlib import contextmanager
from dataclasses import dataclass, replace

from toinflux.exceptions import ConfigError, NeverWrittenError, SourceConnectionError, ToolParamError
from toinflux.general import (
    MAX_AGE_KEY,
    MINIMUM_INTERVAL_KEY,
    RepeatingProblem,
    render_external,
    close_session,
    disabled_source_problem,
    enabled_sources,
    get_class,
    known_sources,
    render_values,
    resolve_state_dir,
    source_class,
)
from toinflux.influx import (
    InfluxWriteError,
    rfc3339,
    discover_measurement_keys,
    forecast_field_parts,
    build_latest_query,
    build_range_query,
    resolve_db,
    run_query,
    single_series,
)

#: A live read happens once per cycle per control that names the input, so a source that
#: stays down would otherwise repeat its warning for as long as the service runs. Module
#: level because `_live_reading` is a function with nothing to hang state on, and the set of
#: keys is bounded by the inputs an installation declares.
_LIVE_READ_PROBLEMS = RepeatingProblem()


def resolve_minimum_interval(source, settings):
    """Return the minimum seconds between live fetches of a source.

    Three answers in order: the operator's ``minimum_interval`` for that source, then the
    source class's own ``MINIMUM_INTERVAL``, then its collection ``interval``.

    The class's value is the real one, and it belongs there because it describes what the
    far end tolerates rather than how often this operator wants data. Someone collecting
    Open-Meteo every six hours has said nothing about how often its API may be asked, so
    reading the floor off ``interval`` would be hours wrong in either direction. The
    operator override exists because only they know their own estate: a Hue bridge on a
    congested network may want more room than the class assumes.

    The floor is per source rather than per control on purpose. Controls are separate
    processes, so a number written in one control's file cannot bind another's behaviour:
    two controls each honouring sixty seconds still reach the device at thirty combined.

    Args:
        source (str): the source name in any case, which must have a settings section
        settings (dict): the whole parsed settings document

    Returns:
        float: the floor in seconds, never negative

    Raises:
        ConfigError: where the source has no settings section, or neither key is usable
    """
    # A source name is case-insensitive across this project - get_class() says so and
    # lowercases before constructing - while settings sections are canonically lowercase,
    # because validate_settings() matches them against known_sources(). Normalising here
    # rather than at one call site keeps every caller on the same convention.
    source = source.lower()
    known = known_sources()
    if source not in known:
        # Checked before the settings section, because a misspelled source is the likelier
        # fault and "add a huee section" sends the reader off to write configuration for
        # something that can never collect - validate_settings would refuse it too.
        raise ConfigError(
            f"control input names {source!r}, which is not a known source (known: {render_values(known)})"
        )
    source_cfg = (settings or {}).get(source)
    if not isinstance(source_cfg, dict):
        raise ConfigError(
            f"cannot resolve the minimum interval for source {source!r}: it has no settings "
            f"section. Add one, with at least an 'interval'; "
            f"{f'{source}.{MINIMUM_INTERVAL_KEY}'!r} is optional and overrides the built-in "
            f"minimum for that source"
        )
    if MINIMUM_INTERVAL_KEY in source_cfg:
        return _as_seconds(source_cfg[MINIMUM_INTERVAL_KEY], f"{source}.{MINIMUM_INTERVAL_KEY}")
    declared = source_class(source).MINIMUM_INTERVAL
    if declared is not None:
        return _as_seconds(declared, f"{source}'s built-in minimum interval")
    # Nothing declared, which no shipped source does. The collection interval is a safe
    # answer rather than a good one: it is the operator's cadence, not what the far end
    # tolerates, so it can be hours out in either direction.
    return _as_seconds(source_cfg.get("interval"), f"{source}.interval")


def _as_seconds(value, setting):
    """Return a settings value as a non-negative number of seconds.

    A bool is refused rather than accepted as 1 or 0. ``bool`` subclasses ``int``, so
    ``minimum_interval: true`` would otherwise validate and then behave as a one-second floor,
    which is not what anyone typing ``true`` meant.

    Args:
        value (object): the raw value from the settings document
        setting (str): what to call it in a message. Every duration this module reads comes
            through here - the floor, an input's max_age, the lock budget - so the caller
            names the one it is checking and the messages stay true for all three.

    Returns:
        float: the value in seconds

    Raises:
        ConfigError: where the value is missing, not a number, or negative
    """
    # Quoted because the setting name is built from a source name, and that arrives from a
    # control document an MCP client writes. general.py's validator interpolates the same
    # names bare, matching every message around it, where they come from the operator's own
    # sources: list instead - a different provenance rather than an inconsistency.
    if value is None:
        raise ConfigError(f"{setting!r} is required, and is missing")
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ConfigError(f"{setting!r} must be a number of seconds (got {value!r})")
    # YAML .nan and .inf parse to floats and survive every check above. Neither fails
    # loudly later, which is the problem: a nan floor compares False against any age, so
    # the floor never holds and every cycle goes live; an inf floor compares True, so it
    # never does. A nan used as a wait budget is worse - see fetch_lock, where the deadline
    # comparison is False forever and the loop cannot exit.
    if not math.isfinite(value):
        raise ConfigError(f"{setting!r} must be a finite number of seconds (got {value!r})")
    if value < 0:
        raise ConfigError(f"{setting!r} must not be negative (got {value!r})")
    return float(value)


@dataclass(frozen=True)
class InputReading:
    """One input's current value, and how it was obtained.

    The age travels with the value because the caller decides what to do about it. A
    control tolerates its own ``max_age`` and falls to its safe state past that, so a
    reading this module could not refresh is still the most useful thing it can return:
    the alternative is raising, and then the loop cannot tell "too old to act on" from
    "InfluxDB is unreachable", which call for different responses.

    Attributes:
        value (float): the field's value, always a number. A boolean field converts to 1.0
            or 0.0; a field holding anything else is refused when it is read, because there
            is no PID over a string.
        timestamp (float): unix seconds the point was written at, as InfluxDB reports it.
        age (float): seconds between that timestamp and the moment of the read.
        live (bool): whether a live fetch produced it, rather than the stored point.
    """

    value: float
    timestamp: float
    age: float
    live: bool


@contextmanager
def source_handler(source, enabled, settings_file=None, instance=None):  # noqa: DOC403 - a generator, but unannotated
    """Yield a handler for a source and close the session it opened.

    ``DataHandler.__init__`` opens a ``requests.Session`` whether or not anything uses it,
    and nothing closes it. A collector builds one handler for the life of the process, so
    that never mattered; a control loop reads its inputs every cycle, and one unclosed
    session per read is a socket and a file descriptor per read.

    Whoever opens a handler closes it. The alternative - letting each function build its
    own and hoping - is how the leak got here in the first place.

    **Every handler a control uses is built here, and never for a disabled source.** A source
    left out of ``sources:`` is switched off even where its section, credentials and all, is
    still in the file, and it is refused before anything is built. That this is the only place
    a control builds one is held by a test rather than by convention - see
    ``TestADisabledSourceIsNeverBuilt`` in the tests for this module.

    Args:
        source (str): the source to build a handler for
        enabled (frozenset): the sources enabled when the caller started, from
            ``general.enabled_sources``. The caller's, not the file's now: a control keeps the
            sources it started with until it stops, which is what lets it make its devices safe
            on the way out of a restart that disables their source
        settings_file (str or None): the settings path, so the handler reads the same document
        instance (str or None): which producer, for a source that has several

    Yields:
        DataHandler: the handler, valid for the duration of the block

    Raises:
        ConfigError: where the source is disabled, or is not a known one, from get_class
    """
    # The handler still reads its own section afresh, so a credential rotated in that section
    # reaches a running control; only which sources are enabled is fixed at start.
    problem = disabled_source_problem(source, enabled)
    if problem:
        raise ConfigError(problem)
    # Keywords at every call site. This module's functions do not agree on the order of
    # these two - stored_reading takes instance first, this takes settings_file first - and
    # transposing them here would drop settings_file into instance, which is the bug already
    # fixed once in this module: the handler reading a different settings document from the
    # caller, invisible until someone runs with -s.
    handler = get_class(source, settings_file=settings_file, instance=instance)
    try:
        yield handler
    finally:
        opened = getattr(handler, "session", None)
        if opened is not None:
            # Through the shared helper, not a bare close. An exception raised here would
            # replace whatever was propagating out of the `try` - a SourceConnectionError
            # from a failed read reported as whatever went wrong tidying up after it.
            close_session(opened)


def stored_reading(session, settings, source, field, instance=None, settings_file=None, now=None):  # noqa: DOC502
    """Return the newest point InfluxDB holds for one field, or None.

    Reads are ``epoch=s``, so the time column is already unix seconds and there is no
    timestamp format to parse or timezone to get wrong.

    Args:
        session (requests.Session): the session to query through; the caller owns its lifetime
        settings (dict): the whole parsed settings document
        source (str): the source that writes the field
        field (str): the field key to read
        instance (str or None): which producer, for a source that has several
        settings_file (str or None): the settings path the caller was started with, so the
            handler this builds reads the same document the ``settings`` argument came from
        now (float or None): the clock, for tests; defaults to time.time()

    Returns:
        InputReading or None: the newest point, or None where the measurement holds none

    Raises:
        SourceConnectionError: on a transport or parse failure
        ConfigError: where the source has no usable settings section
    """
    # Before the handler, not after. Building one loads the settings document, and a field
    # name this can never read is wrong whatever the settings say - checking second meant a
    # missing settings.yaml masked the real complaint, which is how CI found this.
    _refuse_reserved_field(field)
    with source_handler(source, enabled_sources(settings), settings_file=settings_file, instance=instance) as handler:
        return handler_reading(session, settings, handler, field, now)


def resolve_max_age(source, settings):  # noqa: DOC502
    """Return how long a source's readings stay worth acting on.

    Three answers in order, the same shape as :func:`resolve_minimum_interval`: the
    operator's ``max_age`` for that source, then the source class's ``DEFAULT_MAX_AGE``,
    then zero. An individual control input overrides all of it with its own ``max_age``.

    The operator override exists because staleness is partly a property of the estate. A
    class can say how fast dew point moves; it cannot know that one bridge is on a flaky
    link, and nobody should have to edit every control document to say so.

    Every shipped source declares a class value and a hygiene test says so, so the zero is
    for a source under development: acting on data of unknown age is the failure this bound
    exists to prevent, and zero means nothing is ever fresh enough.

    Args:
        source (str): the source name, in any case
        settings (dict): the whole parsed settings document

    Returns:
        float: seconds

    Raises:
        ConfigError: where the source is unknown, or its override is not a usable duration
    """
    source_cfg = (settings or {}).get(source.lower())
    if isinstance(source_cfg, dict) and MAX_AGE_KEY in source_cfg:
        return _as_seconds(source_cfg[MAX_AGE_KEY], f"{source.lower()}.{MAX_AGE_KEY}")
    declared = source_class(source).DEFAULT_MAX_AGE
    if declared is None:
        return 0.0
    return float(declared)


def _required(spec, key):
    """Return one key of an input declaration, or say which is missing.

    The control store validates a document at --check-config, so a spec reaching here is
    normally complete. This keeps the promise in the docstring true anyway: everything
    wrong with a declaration arrives as a ConfigError rather than as a KeyError traceback
    from somewhere further in.

    Args:
        spec (dict): one input declaration
        key (str): the key wanted

    Returns:
        object: the value

    Raises:
        ConfigError: where the key is absent
    """
    if key not in spec:
        raise ConfigError(f"control input declaration is missing {key!r}")
    return spec[key]


def _as_reading_value(value, source, field):
    """Return a field's value as the number a control can act on.

    A control's process variable is a number by construction - there is no PID over a
    string - so a field that is not one cannot be an input, and saying so beats handing the
    loop something it will fail on later in a less obvious place. No retry fixes it either:
    the control named a field whose type is wrong, which is a configuration fault.

    A bool converts rather than being refused. InfluxDB has a boolean field type and a Hue
    plug's on/off state arrives through it, where the value genuinely means exactly 1 or 0.
    That is the opposite of the treatment a bool gets in a stage's ``level:``, where it is
    an operator typo - the same type, read differently, because the two arrive from
    different places.

    Args:
        value (object): the raw value from InfluxDB or a live read
        source (str): the source it came from, for the message
        field (str): the field it came from, for the message

    Returns:
        float: the value

    Raises:
        ConfigError: where the field does not hold a number
    """
    if isinstance(value, bool):
        return float(value)
    if isinstance(value, (int, float)):
        return float(value)
    raise ConfigError(
        f"field {field!r} of source {source!r} holds {type(value).__name__}, which a control "
        f"cannot act on: an input must be a number, or a boolean meaning one and zero"
    )


def _refuse_reserved_field(field):
    """Refuse a field name that cannot be told apart from the timestamp column.

    A result carries its timestamp in a column called ``time``, so a field of the same name
    gives two columns with one name and nothing in the response to say which is which.
    Reading the wrong one produces an age rather than an error, and a wrong age is the one
    thing a control must not be handed quietly.

    Whether InfluxDB will store such a field is not a question this checkout can answer,
    and it does not change the answer: unreachable if it cannot, unreadable here if it can.

    Args:
        field (str): the field key a control asked for

    Raises:
        ConfigError: where the name is the timestamp column's
    """
    if field == TIME_COLUMN:
        raise ConfigError(
            f"control input cannot read a field named {TIME_COLUMN!r}: a result's timestamp "
            f"column has that name too, so the two cannot be told apart"
        )


def handler_reading(session, settings, handler, field, now=None):  # noqa: DOC502
    """Return the newest stored point for a field, using a handler the caller owns.

    Split from :func:`stored_reading` so a caller reading the same source twice - which
    ``read_input`` does either side of the fetch lock - builds one handler rather than one
    per read.

    Args:
        session (requests.Session): the session to query through
        settings (dict): the whole parsed settings document
        handler (DataHandler): the source's handler, already scoped to the instance
        field (str): the field key to read
        now (float or None): the clock, for tests; defaults to time.time()

    Returns:
        InputReading or None: the newest point, or None where the measurement holds none

    Raises:
        SourceConnectionError: on a transport or parse failure
        ConfigError: where the field name cannot go into a query, or collides with the
            timestamp column
    """
    points = handler_points(session, settings, handler, field, now)
    return points[0] if points else None


def handler_points(session, settings, handler, field, now=None, limit=1, lead_hours=None):  # noqa: DOC503
    """Return the newest stored points for a field, newest first.

    A forecast field is read from the source's forecast measurement, and its age judged
    against the time it was forecast for: see :func:`forecast_lead_hours`. A field of a side
    measurement written ahead (``SideMeasurement.ahead_hours``) is read at or before now, and
    its age judged by how far the newest point written falls short of the horizon, since the
    point for now was written before now and its timestamp does not say when.

    Args:
        session (requests.Session): the session to query through
        settings (dict): the whole parsed settings document
        handler (DataHandler): the source's handler, already scoped to the instance
        field (str): the field key to read
        now (float or None): the clock, for tests; defaults to time.time()
        limit (int): how many of the newest points to ask for. Two where the caller reports
            a difference, one otherwise
        lead_hours (int or None): the lead time of a forecast field, from
            :func:`forecast_lead_hours`; None for an ordinary one

    Returns:
        list: up to ``limit`` InputReadings, newest first. A row that is not a reading - no
        time, no value, or a time that cannot be believed - is left out rather than
        returned with a substituted age, so the list can be shorter than InfluxDB's answer

    Raises:
        SourceConnectionError: on a transport or parse failure
        ConfigError: where the field name cannot go into a query, or collides with the
            timestamp column
    """
    _refuse_reserved_field(field)
    side = handler.side_input_of(field, handler.source_settings)
    ahead = side is not None and side.ahead_hours is not None
    measurement = _measurement(handler, lead_hours, field)
    moment = time.time() if now is None else now
    try:
        query = build_latest_query(
            measurement, _read_filters(handler), {field}, limit=limit, before=rfc3339(moment) if ahead else None
        )
    except ToolParamError as exc:
        # Quoted, like every other exception this module reports: the message carries the
        # field name straight from a control document, so a newline in it would otherwise
        # write its own line into the journal. influx.py does the same with !r.
        #
        # The identifier check refuses a field name carrying a control character, and says so
        # as ToolParamError because its other caller is an MCP tool taking a model's argument.
        # Here the name came from a control document, so it is a configuration fault: the
        # control must not start, and no retry helps. Re-typed rather than documented as-is,
        # because a caller catching ConfigError to mean "stop" would otherwise miss it.
        raise ConfigError(f"control input names an unusable field: {render_external(exc)}") from exc
    db = resolve_db(handler.source_settings, settings["influx"])
    columns, values = single_series(run_query(session, settings["influx"], db, query))
    index = {name: position for position, name in enumerate(columns)}
    written = _written_ahead_age(session, settings, handler, db, measurement, field, side, moment) if ahead else None
    # A forecast is stamped at the time it is for. The newest one should be for about now
    # plus its lead time, so that is the moment its age is measured from: one collected two
    # hours ago is for two hours short of the lead, and reads as two hours old. One stamped
    # past that moment is simply fresh - a slot starts at or after it - so a forecast is not
    # refused for being ahead, only for a timestamp that is not a time at all.
    forecast = lead_hours is not None
    target = moment + lead_hours * 3600 if forecast else moment
    points = []
    for row in values[:limit]:
        stamp, value = _cell(row, index, TIME_COLUMN), _cell(row, index, field)
        if stamp is None or value is None:
            # A row that carries no time, or no value for the field asked for, is not a
            # reading. Returning it with a substituted age would make a point that does not
            # exist look like a fresh one.
            continue
        age = _usable_age(float(stamp), target, handler.source, field, future_ok=forecast)
        if age is None:
            continue
        if ahead:
            if written is None:
                # Nothing at all written ahead, which cannot be judged: not a reading.
                continue
            age = max(age, written)
        points.append(
            InputReading(
                value=_as_reading_value(value, handler.source, field),
                timestamp=float(stamp),
                age=age,
                live=False,
            )
        )
    return points


def _written_ahead_age(session, settings, handler, db, measurement, field, side, moment):  # noqa: DOC502
    """Return how long ago a side measurement written ahead was last written, or None.

    Each collection writes it to ``side.ahead_hours`` ahead, so the newest point falls that far
    short of the horizon by about the time since. Overstated by less than one step, the gap
    between the horizon and the last point written at or before it; understated, to as little
    as 0, while a plan reaching past the horizon was written beyond it (see the accepted
    limitations in architecture/collectors.md).

    Args:
        session (requests.Session): the session to query through
        settings (dict): the whole parsed settings document
        handler (DataHandler): the source's handler
        db (str): the database
        measurement (str): the side measurement
        field (str): the field the input names
        side (SideMeasurement): the side measurement's declaration
        moment (float): now, unix seconds

    Returns:
        float or None: seconds, never negative, or None where it holds no usable point at all

    Raises:
        SourceConnectionError: on a transport or parse failure
    """
    query = build_latest_query(measurement, _read_filters(handler), {field})
    columns, values = single_series(run_query(session, settings["influx"], db, query))
    index = {name: position for position, name in enumerate(columns)}
    stamp = _cell(values[0], index, TIME_COLUMN) if values else None
    if stamp is None:
        return None
    return _usable_age(float(stamp), moment + side.ahead_hours * 3600, handler.source, field, future_ok=True)


def history_points(session, settings, handler, field, start, end, limit, ahead=False):  # noqa: DOC503
    """Return every stored point of an input's field between two times, oldest first.

    Read from the same measurement and with the same producer filters as a control's own read
    of that field, so a history read and a cycle's read cannot disagree about which series an
    input means: a forecast field from the source's forecast measurement, an instanced source's
    field from its one producer.

    Args:
        session (requests.Session): the session to query through
        settings (dict): the whole parsed settings document
        handler (DataHandler): the source's handler, already scoped to the instance
        field (str): the field key to read
        start (str): the first time to include, RFC3339
        end (str): the last time to include, RFC3339
        limit (int): the most points to return
        ahead (bool): read a live field's published values ahead, from the forecast measurement,
            rather than its history from the live one. A side measurement's field is read from
            that measurement either way

    Returns:
        list: ``(unix seconds, value)`` tuples, oldest first. A row with no time or no value is
        left out, so the list can be shorter than InfluxDB's answer

    Raises:
        SourceConnectionError: on a transport or parse failure
        ConfigError: where the field name cannot go into a query, collides with the timestamp
            column, or holds something other than a number
    """
    _refuse_reserved_field(field)
    forecast = forecast_field_parts(handler, field)
    if ahead and handler.side_input_of(field, handler.source_settings) is None:
        # Published values are stored under the live field's name, beside the forecasts.
        measurement = handler.FORECAST_HEADER.split(",", 1)[0]
    else:
        measurement = _measurement(handler, None if forecast is None else forecast[1], field)
    try:
        query = build_range_query(measurement, _read_filters(handler), {field}, start, end, limit)
    except ToolParamError as exc:
        # The field came from a control document, as in handler_points.
        raise ConfigError(f"control input names an unusable field: {render_external(exc)}") from exc
    db = resolve_db(handler.source_settings, settings["influx"])
    columns, values = single_series(run_query(session, settings["influx"], db, query))
    index = {name: position for position, name in enumerate(columns)}
    points = []
    for row in values:
        stamp, value = _cell(row, index, TIME_COLUMN), _cell(row, index, field)
        if stamp is None or value is None or not math.isfinite(float(stamp)):
            continue
        points.append((float(stamp), _as_reading_value(value, handler.source, field)))
    return points


def _measurement(handler, lead_hours, field=None):
    """Return the measurement an input's field is read from.

    Args:
        handler (DataHandler): the source's handler
        lead_hours (int or None): a forecast field's lead time, or None for a live one
        field (str or None): the field, which a side measurement switched on may hold

    Returns:
        str: the measurement name
    """
    side = handler.side_input_of(field, handler.source_settings)
    if side is not None:
        return side.measurement
    if lead_hours is None:
        return handler.MCP_MEASUREMENT or handler.source
    # The forecast measurement, never the live one: see DataHandler.FORECAST_HEADER.
    return handler.FORECAST_HEADER.split(",", 1)[0]


#: Fields known to have been written, as (database, measurement, field). Only the positive
#: answer is kept: it cannot become untrue while the process runs in any way that matters,
#: whereas "never written" stops being true the moment a new source's first point lands.
_WRITTEN_FIELDS: set = set()


def _refuse_never_written(session, settings, handler, field, lead_hours, failure) -> None:
    """Raise where a field with no point at all has never been written to its measurement.

    Asked only once a read has found no point and nothing else gave a value, so an ordinary
    cycle never pays for it. Distinguishes a misspelt field from a source that is merely down:
    InfluxDB keeps a measurement's field keys whether or not a recent point exists.

    Args:
        session (requests.Session): the session to query through
        settings (dict): the whole parsed settings document
        handler (DataHandler): the source's handler
        field (str): the field the input names
        lead_hours (int or None): a forecast field's lead time, or None
        failure (SourceConnectionError): why no value was available, kept as the cause

    Raises:
        NeverWrittenError: where the measurement has never held the field

    Note:
        Where the field keys cannot be read, that is logged and this returns, so the caller
        re-raises ``failure`` - why the read itself had no value - rather than the lookup's
        error, and the input is treated as unreadable, as it would have been without this.
    """
    measurement = _measurement(handler, lead_hours, field)
    db = resolve_db(handler.source_settings, settings["influx"])
    if (db, measurement, field) in _WRITTEN_FIELDS:
        return
    try:
        keys = discover_measurement_keys(session, settings["influx"], db, measurement)
    except SourceConnectionError as exc:
        # Tolerated: not knowing is not evidence of a misspelling, and the read's own failure
        # is the one to report. Said here because nothing else will say it.
        logging.warning(
            "Could not check whether %r has ever been written to %r in %r: %s",
            field,
            measurement,
            db,
            render_external(exc),
        )
        return
    if field in keys.field_types:
        _WRITTEN_FIELDS.add((db, measurement, field))
        return
    raise NeverWrittenError(
        f"control input field {field!r} has never been written to {measurement!r} in {db!r}, so it "
        f"is probably misspelt - or {handler.source!r} has not yet collected it. A fallback does not "
        f"cover this; the cycle is retried, and works once a point arrives"
    ) from failure


# How far ahead of now a stored point may be stamped and still be believed. Clock skew
# between the collector and InfluxDB is ordinarily sub-second on an NTP-synced estate; a
# minute is generous for that and far below the smallest per-source staleness bound, which is
# 300 seconds, so this cannot mask a genuinely stale reading.
FUTURE_TOLERANCE_SECONDS = 60.0


def _usable_age(stamp, moment, source, field, future_ok=False):
    """Return how old a stored point is, or None where its timestamp cannot be believed.

    **Every freshness check in this subsystem is an upper bound**, so a reading whose age is
    not a positive number slips past all of them and is acted on for ever. Two shapes do it:

    * A point stamped in the future gives a negative age, which is less than any bound, so a
      live refresh is suppressed until the clock catches up - indefinitely, for a point a year
      out.
    * A non-finite timestamp gives a nan age, and ``nan > limit`` is ``False``, so it is
      treated as fresh permanently. This is the worse of the two, because the fail-safe exists
      precisely to stop a control acting on data it cannot date, and nan defeats it silently.

    Neither is returned as a reading. The caller's response to no reading is a live fetch, and
    failing that the safe state, which is the right answer for a point that cannot be dated.

    A small future offset is clock skew rather than corruption and is clamped to zero, because
    refusing it would make an estate with a second of drift fail safe every cycle.

    Args:
        stamp (float): the point's timestamp, unix seconds
        moment (float): now, unix seconds
        source (str): the source, for the log line
        field (str): the field, for the log line
        future_ok (bool): True for a forecast, which is stamped ahead by design and is fresh
            while it is; the non-finite check still applies

    Returns:
        float or None: the age in seconds, or None where the timestamp is unusable
    """
    age = moment - stamp
    if not math.isfinite(stamp) or not math.isfinite(age):
        logging.warning(
            "Ignoring the stored point for %r on %r: its timestamp is %r, which is not a time",
            field,
            source,
            stamp,
        )
        return None
    if not future_ok and age < -FUTURE_TOLERANCE_SECONDS:
        logging.warning(
            "Ignoring the stored point for %r on %r: it is stamped %.0fs in the future, so its "
            "age cannot be judged and every freshness check would accept it",
            field,
            source,
            -age,
        )
        return None
    return max(age, 0.0)


def _read_filters(handler):
    """Return the tag filters scoping a stored read to one producer.

    A handler's own ``mcp_tag_filters`` where it scopes itself: Hue resolves its bridge's
    host through ``bridge()`` and myenergi its device, and both know the tag value better
    than this does - Hue's instance identifies a configured bridge, which is not the same
    string as the ``host`` tag its points carry.

    Where a source has an instance tag and no such override - Nuki and Speedtest - the
    filter is added here. Without it, a control asking for one lock read the newest point
    across every lock, which is not an error at any point in the chain and is simply the
    wrong value.

    Args:
        handler (DataHandler): the source's handler, built for a particular instance or not

    Returns:
        dict: tag filters for the query
    """
    filters = dict(handler.mcp_tag_filters())
    tag = handler.MCP_INSTANCE_TAG
    if tag and handler.instance is not None and tag not in filters:
        filters[tag] = handler.instance
    return filters


def _cell(row, index, name):
    """Return a named column's value from a result row, or None.

    Nothing guarantees a row is as long as its column list, and a bare index would raise
    IndexError out of a read whose caller is written to expect a missing reading.

    Args:
        row (list): one row from the result series
        index (dict): column name -> position
        name (str): the column wanted

    Returns:
        object or None: the value, or None when the column is absent or the row is short
    """
    position = index.get(name)
    if position is None or position >= len(row):
        return None
    return row[position]


# Bounds on how long a control blocked on a source's fetch lock waits before looking again.
# Randomised because the release is itself a synchronising event: a fixed interval would
# wake every waiter together and re-collide, which is the behaviour the lock exists to stop.
MIN_LOCK_BACKOFF = 0.05
MAX_LOCK_BACKOFF = 0.5


# Locks live in their own directory under the state directory, as control documents do.
# Off systemd the state directory is wherever settings.yaml is, which for a source checkout
# is the repository root, and loose fetch-<source>.lock files landing there are easy to
# commit by accident. One directory also makes one ignore rule enough.
LOCK_DIR_NAME = "locks"

# A source name becomes part of a filename here, so it is checked against an allow-list
# before it is joined into a path - the same answer controls.py gives for a control name,
# and for the same reason. Enough `..` segments escape the state directory entirely: the
# "fetch-" prefix absorbs one, so six reach /tmp from a default install. read_input rejects
# an unknown source before this is ever called, but these are public helpers and the tests
# call them with names that are not sources at all.
LOCK_NAME_PATTERN = r"^[a-z0-9][a-z0-9_-]{0,62}$"
_LOCK_NAME_RE = re.compile(LOCK_NAME_PATTERN)

# The column InfluxDB returns a point's timestamp in. Named because a field key equal to it
# is ambiguous rather than merely awkward, and handler_reading refuses one.
TIME_COLUMN = "time"


def fetch_lock_path(source, settings_file=None):
    """Return the lock file serialising live fetches of one source.

    One file per source. Per source because that is what the floor binds: two controls
    reading different sources have no reason to wait for each other.

    Args:
        source (str): the source name, in any case
        settings_file (str or None): the settings path the caller was started with, which
            anchors the state directory when not running under systemd

    Returns:
        str: the lock file's path, which may not exist yet

    Raises:
        ConfigError: where the name could not safely become part of a filename
    """
    # Lowercased for the same reason resolve_minimum_interval() does it, and here it is the
    # difference between serialising and not: two controls naming the same source in
    # different cases would otherwise take two different locks and both go live.
    name = source.lower()
    # fullmatch, not match: `$` matches before a trailing newline, so anchors alone do not
    # make match() a whole-string test. Exactly the trap fixed in the group_by validator
    # earlier in this work, and I put it straight back into a new allow-list.
    if not _LOCK_NAME_RE.fullmatch(name):
        raise ConfigError(
            f"cannot make a lock file for {source!r}: a source name becomes part of a "
            f"filename here, so it must match {LOCK_NAME_PATTERN!r}"
        )
    return os.path.join(resolve_state_dir(settings_file), LOCK_DIR_NAME, f"fetch-{name}.lock")


@contextmanager
def fetch_lock(  # noqa: DOC403 - a generator, but unannotated
    source, budget, settings_file=None, rng=None, sleep=None, monotonic=None
):
    """Hold a source's fetch lock, or give up after ``budget`` seconds.

    Yields True where the lock was taken and False where it was not, rather than raising,
    because failing to get it is an ordinary outcome with a defined response: use the
    stored value, and fall to the safe state only if that is too old. One wedged fetch must
    not stall every control sharing the source.

    ``flock`` rather than a lock file with a PID in it, because **the kernel releases it
    when the holder dies**. This subsystem is about processes being killed, and a lock
    needing manual cleanup after a SIGKILL would be worse than the problem it solves.

    The first attempt is non-blocking, so an uncontended control sees no delay at all.

    Args:
        source (str): the source whose lock to take
        budget (float): seconds to keep trying before giving up
        settings_file (str or None): the settings path the caller was started with, which
            anchors the state directory when not running under systemd
        rng (random.Random or None): the randomness, injectable for tests
        sleep (callable or None): the sleep, injectable for tests
        monotonic (callable or None): the clock, injectable for tests

    Yields:
        bool: True where the lock is held for the duration of the block

    Raises:
        ConfigError: where the budget is not a finite number of seconds, or the lock
            directory cannot be created
    """
    # Validated here as well as by read_input, because this is a public helper and the
    # failure it prevents is a hang: a non-finite budget makes the deadline non-finite, and
    # monotonic() >= nan is False for ever, so the wait loop can never exit.
    budget = _as_seconds(budget, "fetch lock budget")
    rng = random.Random() if rng is None else rng  # noqa: S311 - retry jitter, not a secret
    sleep = time.sleep if sleep is None else sleep
    monotonic = time.monotonic if monotonic is None else monotonic
    path = fetch_lock_path(source, settings_file)
    directory = os.path.dirname(path)
    try:
        os.makedirs(directory, exist_ok=True)
        # 0700 for the same reason the control directory sets it: systemd already creates
        # the state directory that way, but a source checkout puts this beside settings.yaml
        # where the default is whatever the umask allows.
        os.chmod(directory, stat.S_IRWXU)
    except OSError as exc:
        raise ConfigError(f"cannot create the fetch lock directory {directory!r}: {render_external(exc)}") from exc
    deadline = monotonic() + budget
    # Opened once and kept open: the lock is on the descriptor, so reopening per attempt
    # would drop it. "a" rather than "w" so a waiter cannot truncate the holder's file.
    try:
        # Wrapped for the same reason the makedirs above is: an OSError crossing this
        # boundary breaks the documented contract and reaches an operator as a traceback
        # rather than as a message naming the file it could not open.
        handle = open(path, "a", encoding="utf-8")  # noqa: SIM115 - closed by the with below
    except OSError as exc:
        raise ConfigError(f"cannot open the fetch lock {path!r}: {render_external(exc)}") from exc
    with handle:
        held = _acquire(handle, path, source, deadline, rng, sleep, monotonic)
        try:
            yield held
        finally:
            if held:
                fcntl.flock(handle, fcntl.LOCK_UN)


def _acquire(handle, path, source, deadline, rng, sleep, monotonic):
    """Try for the lock until the deadline, and say whether it was taken.

    Split out of :func:`fetch_lock` only to keep that function within the project's
    cyclomatic complexity limit, as ``_send_buffered`` is split out of ``send_data``.

    Args:
        handle (io.TextIOWrapper): the open lock file; the lock is on this descriptor
        path (str): the lock file's path, for the message
        source (str): the source being locked, for the message
        deadline (float): the monotonic time to give up at
        rng (random.Random): the randomness for the backoff
        sleep (callable): the sleep
        monotonic (callable): the clock

    Returns:
        bool: True where the lock is now held

    Raises:
        ConfigError: where locking cannot work here at all
    """
    while True:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except BlockingIOError:
            # Contention, and only contention. LOCK_NB reports a lock someone else holds as
            # EAGAIN, which Python raises as BlockingIOError - measured, not assumed.
            if monotonic() >= deadline:
                return False
            sleep(min(rng.uniform(MIN_LOCK_BACKOFF, MAX_LOCK_BACKOFF), max(deadline - monotonic(), 0)))
        except OSError as exc:
            # Anything else is the lock not working rather than being held: a filesystem
            # that does not support flock, a bad descriptor. Retried as contention it would
            # look identical to a busy lock, so every control would wait its whole budget,
            # report "busy", and carry on with serialisation silently switched off - a lock
            # that appears to work and guarantees nothing.
            raise ConfigError(
                f"cannot lock {path!r} to serialise live fetches of {source!r}: {render_external(exc)}"
            ) from exc


def input_max_age(spec, settings):  # noqa: DOC502
    """Return how old one control input's reading may be before it stops being usable.

    The input's own ``max_age`` where it names one; otherwise the source section's
    ``max_age`` where the settings set one; otherwise, for a field of a side measurement that
    declares one, ``SideMeasurement.max_age``; otherwise the source's ``DEFAULT_MAX_AGE``.
    Here rather than at each call site because two of them need the
    same answer for different reasons - this module decides whether to refresh, and the
    control loop decides whether to act - and a staleness rule that disagreed with itself
    would refresh a reading it then refused.

    Args:
        spec (dict): one input declaration
        settings (dict): the whole parsed settings document

    Returns:
        float: seconds

    Raises:
        ConfigError: where the source is unknown or a declared duration is unusable
    """
    source, field = _required(spec, "source"), _required(spec, "field")
    # max_age through the same door as the floor and the timeout. It is the third duration
    # in this expression and the one I left bare: an .inf max_age makes the trigger
    # infinite, so the input reads as perpetually fresh and is never refreshed however old
    # it gets.
    #
    # max_age is optional in a control document and stays that way: it arrived late enough
    # that requiring it would break documents people already have. An absent one takes the
    # source's own DEFAULT_MAX_AGE, which is how long that source's readings stay worth
    # acting on.
    #
    # Not a multiple of the minimum interval, which was the first attempt and is wrong in
    # both directions. Nuki's minimum interval is 0, so any multiple of it is 0 and every
    # reading would be instantly too old; Octopus data is a day behind by nature, so any
    # multiple of its rate limit would put a healthy feed permanently in the fail-safe. How
    # often a source may be asked and how long its answer stays true are unrelated.
    # Quoted: the field name comes from a control document an MCP client can write, and this
    # label reaches an error message. Required rather than fetched with .get, because an
    # input with no field is a declaration this cannot act on at all - and reporting the
    # staleness rule for input `None` would send the reader looking for the wrong fault.
    # Not `spec.get("max_age", resolve_max_age(...))`: a default expression is evaluated
    # whether or not it is used, so an input that states its own max_age would still be
    # refused when the *source's* default is unusable - and would pay for a class lookup it
    # had no need of.
    declared = spec.get("max_age")
    section = (settings or {}).get(source.lower())
    if declared is None and not (isinstance(section, dict) and MAX_AGE_KEY in section):
        # A side measurement can say how old its readings stay usable where its source's
        # class default does not fit it: Octopus's suits consumption a day behind, not a plan
        # revised every half-hour. Below the operator's section max_age, which knows the
        # estate, as resolve_max_age's docstring says, and above the class default.
        side = source_class(source).side_input_of(field, section)
        declared = side.max_age if side is not None else None
    if declared is None:
        declared = resolve_max_age(source, settings)
    return _as_seconds(declared, f"max_age for input {field!r}")


def read_input(session, settings, spec, settings_file=None, now=None):  # noqa: DOC503
    """Return the current value of one declared control input.

    InfluxDB first. A live fetch happens only when the stored point is older than this
    input can use, and it writes its result back, which is what lets the next control read
    it rather than going to the device itself.

    **The source's minimum interval takes precedence over the input's own max_age.** The
    trigger is whichever is larger, and that is the same thing as "do not fetch if the newest
    point is younger than the minimum interval" precisely because a live fetch writes back: a
    control asking sooner reads the value the previous one stored. Wanting fresher data than
    the source allows is not an error, it just does not get it - and if the value is then too
    stale to act on, that is the control's fail-safe rather than this function's problem.

    A source that declares ``MCP_LIVE_STATE = False`` is never fetched live. Octopus is a
    day behind and Speedtest is expensive, so going to the device would cost something and
    return nothing fresher.

    Args:
        session (requests.Session): the session to read through; the caller owns its lifetime
        settings (dict): the whole parsed settings document
        spec (dict): one input declaration. ``source`` and ``field`` are required;
            ``max_age`` and ``instance`` are optional, matching what the control store
            validates. An absent ``max_age`` takes the source's ``DEFAULT_MAX_AGE``, which
            the trigger then combines with the minimum interval as above.
        settings_file (str or None): the settings path the caller was started with. Used for
            the state directory *and* passed to the handler, so it reads the same document
            the ``settings`` argument came from. Omitting it where the caller is not on the
            default settings.yaml leaves the handler on a different one from the queries.
        now (float or None): the clock, for tests; defaults to time.time()

    Returns:
        InputReading: the newest value available, whose ``age`` the caller must judge

    Raises:
        SourceConnectionError: where no value could be obtained at all
        ConfigError: for anything about the configuration that no retry would fix - an
            incomplete declaration, an unusable source section or duration, a field this
            cannot read, a field holding something other than a number, or a lock that
            cannot be taken
    """
    source, field = _required(spec, "source"), _required(spec, "field")
    minimum = resolve_minimum_interval(source, settings)
    max_age = input_max_age(spec, settings)
    trigger = max(max_age, minimum)
    difference = spec.get("difference") is True
    # One handler for the whole call, closed on the way out. Every path here needs one -
    # even the stored read, for the measurement, tags and database - and each build opens a
    # session nothing closes.
    with source_handler(
        source, enabled_sources(settings), settings_file=settings_file, instance=spec.get("instance")
    ) as handler:
        # Two points where a difference is wanted, in the same round trip as the newest: the
        # previous one is needed whether or not the newest turns out fresh enough.
        depth = 2 if difference else 1
        forecast = forecast_field_parts(handler, field)
        lead = None if forecast is None else forecast[1]
        seen = handler_points(session, settings, handler, field, now, depth, lead)
        side = handler.side_input_of(field, handler.source_settings)
        try:
            if lead is None and side is None:
                reading = _current_reading(session, settings, handler, spec, seen, trigger, settings_file, now, depth)
            else:
                # **Never fetched live.** A control acts only on what the installation
                # collects, so everything it acted on is in the history and can be read back;
                # a stale forecast is the caller's to judge from its age, like any other.
                what = "forecast point" if side is None else f"point in {side.measurement!r}"
                reading = _require(seen[0] if seen else None, source, field, f"InfluxDB holds no {what} for it")
        except SourceConnectionError as exc:
            if not seen:
                # No point at all: a source that is down, or a field that does not exist.
                _refuse_never_written(session, settings, handler, field, lead, exc)
            raise
    return _difference(reading, seen, source, field) if difference else reading


def _current_reading(session, settings, handler, spec, seen, trigger, settings_file, now, depth):  # noqa: DOC502
    """Return the newest value of an input: the stored one where it will do, otherwise live.

    The body of :func:`read_input`, apart so the difference can be taken from whatever this
    settles on without every return below having to know about it.

    Args:
        session (requests.Session): the session to read through
        settings (dict): the whole parsed settings document
        handler (DataHandler): the source's handler, already scoped to the instance
        spec (dict): the input declaration
        seen (list): the stored points already read, newest first; any read again here is
            added, so the caller can find the point before whichever one this returns
        trigger (float): the age past which a live fetch is wanted
        settings_file (str or None): the settings path the caller was started with
        now (float or None): the clock, for tests
        depth (int): how many stored points each read asks for

    Returns:
        InputReading: the newest value available, whose ``age`` the caller must judge

    Raises:
        SourceConnectionError: where no value could be obtained at all
        ConfigError: for anything about the configuration that no retry would fix
    """
    source, field = spec["source"], spec["field"]
    stored = seen[0] if seen else None
    if stored is not None and stored.age <= trigger:
        return stored
    if not handler.MCP_LIVE_STATE:
        # Nothing to gain: this source's live read is no fresher than what is stored.
        return _require(stored, source, field, "it has no live read and InfluxDB holds no point for it")
    # Through the same door as the floor, so one piece of code decides what a duration
    # is. A non-finite budget stops fetch_lock's wait loop ever reaching its deadline.
    budget = _as_seconds(handler.source_settings.get("timeout", 5), f"{source}.timeout")
    with fetch_lock(source, budget, settings_file) as held:
        if not held:
            logging.warning(
                "Gave up waiting %.1fs for the %r fetch lock reading %r; falling back to "
                "the stored value if there is one",
                budget,
                source,
                field,
            )
            return _require(stored, source, field, "the fetch lock was busy and InfluxDB holds no point for it")
        # The holder we were waiting behind has almost certainly just written the value,
        # so look again before touching the device. The lock is held across the
        # write-back for this to be true.
        again = handler_points(session, settings, handler, field, now, depth)
        seen.extend(again)
        fresh = again[0] if again else None
        if fresh is not None and fresh.age <= trigger:
            return fresh
        return _live_reading(handler, source, field, spec.get("instance"), stored, now)


def _difference(reading, seen, source, field):
    """Return a reading whose value is its change from the point before it, sign kept.

    InfluxQL's ``difference()`` rather than ``non_negative_difference()``: a counter that
    restarts reads negative for one cycle, which a rule testing ``> 0`` takes as not rising,
    and a value that is not a counter reads negative while it falls, which is information.

    The previous point is the newest stored one older than ``reading``, however old: only
    the newest is subject to ``max_age``, and the caller judges that from the age carried
    here. Where ``reading`` was fetched live, that is the newest stored point.

    Args:
        reading (InputReading): the newest value, stored or live
        seen (list): every stored point read on the way to it
        source (str): the source, for the message
        field (str): the field, for the message

    Returns:
        InputReading: ``reading`` with its value replaced by the difference

    Raises:
        SourceConnectionError: where there is no earlier point to take it from, which makes
            the input as unreadable as one with no point at all
    """
    earlier = [point for point in seen if point.timestamp < reading.timestamp]
    if not earlier:
        raise SourceConnectionError(
            f"no difference available for {field!r} from source {source!r}: it needs a point "
            f"before the newest, and InfluxDB holds none"
        )
    previous = max(earlier, key=lambda point: point.timestamp)
    return replace(reading, value=reading.value - previous.value)


def _live_reading(handler, source, field, instance, stored, now):  # noqa: DOC502
    """Fetch from the source, write it back, and return it.

    A failed fetch degrades to the stored value rather than propagating. The device being
    unreachable is what the control's fail-safe is for, and raising here would make a
    reachable-but-stale input and an unreachable one behave differently when the control
    responds to both the same way.

    Args:
        handler (DataHandler): the source's handler, already built and scoped to the instance
        source (str): the source being read, for messages
        field (str): the field wanted
        instance (str or None): which producer, for a source whose live read covers them all
        stored (InputReading or None): what InfluxDB held, to fall back to
        now (float or None): the clock, for tests

    Returns:
        InputReading: the live value, or the stored one where the fetch failed

    Raises:
        SourceConnectionError: where the fetch failed and nothing was stored either
        ConfigError: where the source is misconfigured, which no amount of retrying fixes

    Note:
        A failed write-back is logged rather than raised: the reading is still returned.
    """
    try:
        data = handler.get_data()
    except SourceConnectionError as exc:
        # SourceConnectionError only, not ToInfluxError. ConfigError is a ToInfluxError too
        # - Hue's bridge() and MyEnergi's device() raise it - and it means stop rather than
        # retry: degrading it here would hide a misconfigured bridge as a device that keeps
        # being unreachable, for as long as nobody looked. Same for ToolParamError.
        #
        # Logged rather than swallowed: this is the difference between a control acting on
        # old data and one that cannot see its input at all, and only the log says which.
        # Through the reporter: a source that stays unreachable is read every cycle of every
        # control that names it, and the identical WARNING each time says nothing after the
        # first. Keyed per source and field, because two inputs failing for two reasons are
        # two problems and a shared key would hide the second.
        _LIVE_READ_PROBLEMS.report(
            (source, field),
            logging.WARNING,
            "Live read of %r for %r failed (%r); falling back to the stored value if there is one",
            source,
            field,
            exc,
        )
        return _require(stored, source, field, f"the live read failed ({exc!r}) and InfluxDB holds no point for it")
    # The clock is read after the fetch, not before. get_data can take seconds against a
    # slow API, and a moment captured beforehand would date the point earlier than it is.
    moment = time.time() if now is None else now
    # The point's own time where the handler set one - get_data does that when the reading
    # is older than the request, as Nuki's and Octopus's do - and otherwise this moment.
    #
    # Passed to send_data rather than left to it. Its own fallback is int(time.time()),
    # evaluated later and separately, so the stored point and the reading returned here
    # would carry different timestamps and a freshness check could straddle them.
    written_at = int(moment) if handler.timestamp is None else handler.timestamp
    # **A handler's own timestamp is checked before it is written, not after.** Nuki and
    # Octopus report readings older than the request, which is why `handler.timestamp` wins
    # here at all - but nothing made it a *believable* time. A non-finite or far-future one
    # was written to InfluxDB and handed back with an age every upper-bound freshness check
    # accepts, so the bad value outlived this cycle: it is what the next control reads too.
    # Refused here rather than clamped, because the reading is the handler's to date and a
    # substituted time would be this module inventing one.
    if _usable_age(float(written_at), moment, source, field) is None:
        return _require(stored, source, field, "the live read carried a timestamp that is not a usable time")
    # Write back every field the fetch returned, not just the one asked for: the round trip
    # has already been paid for, and another control reading a different field of this
    # source is the case the minimum interval exists to serve.
    # Handed to the writer, which commits it and sends it without the cycle waiting. Until it
    # lands - immediately, unless InfluxDB is down - another control reading this field does
    # not see it and fetches its own, so the floor binds a moment late rather than not at all.
    try:
        handler.send_data(data, timestamp=written_at)
    except InfluxWriteError as exc:
        # Not an outage, which never reaches here, but a point that cannot be written at all.
        # The value in hand is still good, and the caller's response to a failed read is the
        # safe state, so raising would switch the heating off over a record that could not
        # be kept while the temperature it was holding was perfectly well known.
        logging.warning("Could not write back the live read of %r for %r: %r", source, field, exc)
    fields = _live_fields(handler, data, source, instance)
    if field not in fields:
        return _require(stored, source, field, "the live read returned no such field")
    stamp = float(written_at)
    return InputReading(
        value=_as_reading_value(fields[field], source, field),
        timestamp=stamp,
        age=_usable_age(stamp, moment, source, field),
        live=True,
    )


def _live_fields(handler, data, source, instance):
    """Return the flat ``{field: value}`` mapping for the instance being read.

    Most sources' ``get_data()`` returns that shape already. A source whose single live read
    covers every producer returns ``{instance: {field: value}}`` instead - Nuki, whose locks
    all arrive over one MQTT subscription - so the instance has to be picked out.

    Without this the per-instance shape made every field look absent: a Nuki live read
    reported "no such field" and fell back to the stored value every time, silently, for the
    one source whose live read costs nothing.

    Args:
        handler (DataHandler): the source's handler
        data (dict): whatever get_data returned
        source (str): the source, for messages
        instance (str or None): which producer the control asked for

    Returns:
        dict: the field mapping to read from, empty where the instance is absent

    Raises:
        ConfigError: where such a source was read without naming an instance
    """
    if not (handler.MCP_INSTANCE_TAG and handler.MCP_LIVE_STATE_COVERS_ALL_INSTANCES):
        return data
    if instance is None:
        # No retry fixes this: the control has to say which lock it means.
        raise ConfigError(
            f"a control input on source {source!r} must name an instance: one live read "
            f"covers every {handler.MCP_INSTANCE_TAG} and there is no single answer"
        )
    # A missing instance is not a configuration fault - the lock may simply not have
    # reported yet - so it reads as "no fields", which falls back to the stored value.
    return data.get(instance) or {}


def _require(reading, source, field, why):
    """Return a reading, or raise saying why there is none.

    Args:
        reading (InputReading or None): the candidate
        source (str): the source, for the message
        field (str): the field, for the message
        why (str): what was tried, phrased to follow the field name

    Returns:
        InputReading: the reading, when there is one

    Raises:
        SourceConnectionError: when there is not
    """
    if reading is None:
        raise SourceConnectionError(f"no value available for {field!r} from source {source!r}: {why}")
    return reading
