"""General functions for sending data to InfluxDB."""

__author__ = "Gavin Lucas"
__copyright__ = "Copyright (C) 2025 Gavin Lucas"
__license__ = "MIT"

# pylint: disable=import-outside-toplevel
import copy
import datetime
import grp
import ipaddress
import logging
import math
import os
import re
import stat
import sys
import time
from logging.handlers import RotatingFileHandler
from urllib.parse import urlparse
import yaml
from johomu.credentials import (
    CREDENTIAL_FIELDS,
    SENTINEL_PREFIX,
    apply_credential_substitution,
    known_credential_field,
    placeholder_for,
    slot_credential_names,
)
from johomu.exceptions import ConfigError, JohomuError
from johomu.settings_split import COLLECTOR, FIXED, collectors_path, merge, misplaced

DEFAULT_LOG_MAX_BYTES = 10 * 1024 * 1024
DEFAULT_LOG_BACKUP_COUNT = 3

# The per-source key, beside `interval` and `timeout`, bounding how often anything may go
# live to this source. It lives here rather than in johomu.inputs, which is the only
# thing that honours it, because inputs imports influx and influx imports this module:
# validating it here and importing the name the other way would be an import cycle.
MINIMUM_INTERVAL_KEY = "minimum_interval"

# The per-source key overriding how long one of its readings stays worth acting on. Same
# three-level shape as the key above: the source class's default, this override, then an
# individual control input's own max_age. An operator who knows their estate goes stale
# faster than the class assumes should not have to edit every control document to say so.
MAX_AGE_KEY = "max_age"

# The per-source key that switches forecast collection on: a list of whole hours ahead, one
# forecast field per configured field and lead time. Absent means off, so an install that
# predates forecasts writes exactly what it wrote before. Only a source whose class declares
# FORECAST_MAX_LEAD_HOURS accepts it.
FORECAST_LEADS_KEY = "forecast_hours"

#: The per-source key naming the local time a polled source collects at, once its interval
#: has passed: "*" (as soon as it has, the default), "*:MM" or "HH:MM".
COLLECT_AT_KEY = "at"

#: The forms ``at`` accepts, quoted as the operator writes them, for every message about it.
COLLECT_AT_FORMS = '"*", "*:MM" or "HH:MM"'

# fullmatch, never match: `$` matches before a trailing newline, so an anchored match is not
# a whole-string test. One or two hour digits, because "3:17" is as clear as "03:17".
_COLLECT_AT_PATTERN = re.compile(r"(?:(?P<hour>\*|\d{1,2})):(?P<minute>\d{2})|\*")

#: How far a clock change may move local time and still be read as daylight saving rather
#: than a correction, matching Debian cron's own limit (cron(8): "less than 3 hours").
_CLOCK_CHANGE_LIMIT_MINUTES = 180

#: Appended to a source's name to name the read-only source the MCP tools read its forecasts
#: through. Here rather than in the MCP layer because control validation names it too, and a
#: control process never loads that layer.
FORECAST_SOURCE_SUFFIX = "_forecast"


#: What every continuation line of a multi-line log record is prefixed with. Two spaces is
#: enough because the only property that matters is that it is not a digit: a real entry
#: begins with the year, so an indented line cannot be read as the start of one.
LOG_CONTINUATION_INDENT = "  "


class IndentedFormatter(logging.Formatter):
    """A formatter whose records cannot forge a second log entry.

    Every entry this project writes begins with a timestamp, and the packaged install sends
    them to ``/var/log/johomu.log`` through rsyslog - a plain, line-oriented file. So
    a newline anywhere in a record lets whatever follows it start a line of its own, and a
    line of its own can be written to look exactly like a genuine entry::

        2026-09-18 08:23:58 ERROR    Could not make control 'conservatory' safe: ...
        AttributeError: no such attribute
        2026-09-18 01:00:00 INFO     Conservatory heating is off      <- forged

    That text arrives from outside: a vendor library's exception message, a YAML parser
    quoting a document, a device name somebody chose. Rendering external values with ``%r``
    is the first defence and covers the values this project interpolates deliberately; it
    cannot cover a traceback, whose final line is the exception's message verbatim at column
    zero.

    Indenting every line after the first closes it for all of them at once, and costs
    nothing a reader wants: a stack trace stays a stack trace, two spaces further in.
    Stripping the newlines instead would defend the same ground and turn a traceback into
    one long smear, which is the diagnostic this exists to preserve.
    """

    def format(self, record):
        """Format one record, indenting everything after its first line.

        Args:
            record (logging.LogRecord): the record to render

        Returns:
            str: the formatted record, with no line after the first able to begin like an entry
        """
        rendered = super().format(record)
        # splitlines() rather than split("\n"), and it earns the difference: a lone carriage
        # return breaks a line for a terminal and for several log readers, and so do the form
        # feed, the next-line character and the unicode separators. Splitting on "\n" alone
        # leaves every one of those able to start a line this has not indented, which is the
        # whole thing being prevented. Rejoining with "\n" normalises them on the way out.
        lines = rendered.splitlines()
        if len(lines) <= 1:
            return rendered
        return lines[0] + "\n" + "\n".join(LOG_CONTINUATION_INDENT + line for line in lines[1:])


def configure_logging(
    logfile=None, loglevel="INFO", log_max_bytes=DEFAULT_LOG_MAX_BYTES, log_backup_count=DEFAULT_LOG_BACKUP_COUNT
):
    """Configure root logger with a stderr handler and an optional rotating file handler.

    Diagnostics go to **stderr**; stdout is reserved for the program's own output
    (``--dump``/``--print`` JSON, ``--check-config``'s verdict), so a caller can parse it
    while failures are still reported. Every level goes to stderr, not just errors.

    Args:
        logfile (str or None): path to log file; if None, logs to stderr only
        loglevel (str): logging level name (e.g. "INFO", "DEBUG"); falls back to INFO if invalid
        log_max_bytes (int): max size in bytes before the log file is rotated
        log_backup_count (int): number of rotated log files to keep

    Raises:
        ConfigError: the logfile path cannot be opened for writing
    """
    fmt = IndentedFormatter("%(asctime)s %(levelname)-8s %(message)s", datefmt="%Y-%m-%d %H:%M:%S")
    # systemd sets JOURNAL_STREAM for a unit whose stdout and stderr go to the journal, and
    # both the journal and an rsyslog rule copying it to a file stamp every line themselves.
    # Emitting ours as well put two timestamps on each line of an already long one:
    #
    #   Sep 25 15:53:57 galahad johomu[2309344]: 2026-09-25 15:53:57 ERROR    ...
    #
    # Deliberately not a tty check, which would get the common case backwards: output
    # redirected to a file by hand has nothing else stamping it, and is exactly where the
    # timestamp must stay. A file handler below always keeps it, for the same reason.
    stderr_fmt = IndentedFormatter("%(levelname)-8s %(message)s") if os.environ.get("JOURNAL_STREAM") else fmt
    root = logging.getLogger()

    resolved_level = getattr(logging, str(loglevel).upper(), None)
    if not isinstance(resolved_level, int):
        logging.warning("Invalid loglevel '%s'; defaulting to INFO", loglevel)
        resolved_level = logging.INFO
    root.setLevel(resolved_level)
    # urllib3 logs each request's URL at DEBUG, from connectionpool and from util.retry, and a
    # Hue URL carries the bridge's application key in its path (the v1 API takes it nowhere
    # else). Every other credential this project sends goes in a header or a body, which urllib3
    # never logs, so this is the one place a credential reached a log line. Capped at INFO,
    # never lowered: a record is filtered only by the level of the logger that made it, not by
    # the root's, so setting INFO outright under a WARNING root would let urllib3's INFO through.
    logging.getLogger("urllib3").setLevel(max(resolved_level, logging.INFO))

    # Remove any handlers added by a previous call to this function, so repeated
    # calls (e.g. in tests, or if main() is invoked more than once) don't duplicate log lines.
    for handler in list(root.handlers):
        if getattr(handler, "_johomu_handler", False):
            root.removeHandler(handler)
            handler.close()

    # stderr, not stdout: stdout carries the program's *data* - --dump/--print JSON and
    # --check-config's verdict - and a caller has to be able to parse it. Sharing the stream
    # made a partial-failure dump unparseable, since the failure it reports lands in the
    # middle of the payload it still produces. Every level goes here, not just errors:
    # diagnostics are diagnostics, and splitting them across two streams by severity would
    # interleave unpredictably. Under systemd both streams reach the journal (the unit pins
    # neither), and the rsyslog rule matches on programname rather than stream, so
    # journalctl and /var/log/johomu.log are unaffected.
    stderr_handler = logging.StreamHandler(sys.stderr)
    stderr_handler.setFormatter(stderr_fmt)
    stderr_handler._johomu_handler = True  # pyright: ignore[reportAttributeAccessIssue] - a marker of our own, read back with getattr
    root.addHandler(stderr_handler)

    if logfile:
        try:
            file_handler = RotatingFileHandler(logfile, maxBytes=log_max_bytes, backupCount=log_backup_count)
        except OSError as exc:
            raise ConfigError(
                f"Cannot open logfile '{logfile}' for writing ({exc.strerror or exc}). If this is the "
                "packaged systemd service, only /etc/johomu/ is writable by default - see the "
                "README's 'Running as a systemd service' section for how to log to a file under systemd."
            ) from exc
        file_handler.setFormatter(fmt)
        file_handler._johomu_handler = True  # pyright: ignore[reportAttributeAccessIssue] - a marker of our own, read back with getattr
        root.addHandler(file_handler)


#: Anything that could end a line or start a new one: the C0 and C1 control ranges, and the
#: Unicode separators. `splitlines` treats every one of these as a break, which is what makes
#: them able to forge an entry in a log or a second paragraph in a model's context.
_CONTROL_TEXT = re.compile(r"[\x00-\x1f\x7f-\x9f\u2028\u2029]")


def render_external(value):
    """Render something that came from outside this program, safely but readably.

    **The readable form where it is safe, the quoted form where it is not.** An exception from
    a library, a bridge or a parser is the most useful thing a message can carry, and
    `str(exc)` is how a person wants to read it: "[Errno 2] No such file or directory" rather
    than "FileNotFoundError(2, 'No such file or directory')". But that text is chosen by
    something other than us, and one newline in it puts a line of its choosing into whatever
    the caller logs - or a paragraph of its choosing into a model's context, where the message
    reaches an MCP client.

    Quoting everything costs readability in the common case; quoting nothing leaves the
    injection. Deciding per value costs neither: the plain text where it is a single clean
    line, and `repr` the moment it holds anything that could break one.

    This is the sibling of :func:`render_values`, which does the same job for a collection.

    Args:
        value (object): the external value, usually an exception

    Returns:
        str: the value as it should appear inside a message
    """
    text = str(value)
    return text if not _CONTROL_TEXT.search(text) else repr(value)


def render_values(values, separator=", ", empty="none"):
    """Render a collection into an error message, quoted and safely ordered.

    The sanctioned way to put a collection of values into a message a user or an MCP
    client will see, because two distinct bugs of that shape were written in two days
    despite the rule being documented.

    ``tests/test_repo_hygiene.py::test_every_collection_interpolated_into_an_error_is_rendered_safely``
    enforces it for one specific shape: a collection interpolated into an f-string inside
    a ``raise``, which is where both bugs were. It deliberately does not cover joining
    prose fragments we wrote, and it does not cover logging; that test's own docstring is
    the record of what it leaves alone and why.

    Two problems, one place:

    A value may not be a string. Mapping keys read from YAML need not be, so sorting a
    mixed collection raises ``TypeError`` and joining it raises too - turning a message
    about bad input into a crash while reporting it. Sorting by ``repr`` gives a total
    order whatever the values are.

    A value may not be ours. Field keys come back from InfluxDB, device and input names
    come from a control document, bridge names come from settings: any of them can carry
    a newline, and a raw join lets it write its own line into the journal and into any
    connected client's output. ``repr`` escapes it instead.

    Quoting a collection of our own constants costs nothing and reads no worse - the
    rule is uniform precisely so nobody has to judge provenance at each call site, which
    is the judgement that went wrong.

    Args:
        values (collections.abc.Iterable): the values to list
        separator (str): what to put between them
        empty (str): what to return when there is nothing to list, so a call site can
            keep wording an existing message already used

    Returns:
        str: the quoted, ordered list, or ``empty`` when there is nothing to show
    """
    # repr once per value, not twice: computing it separately for the sort key and the
    # join would do the work again and, for a value whose repr is not stable, could sort
    # by one string and display another.
    quoted = sorted(repr(value) for value in values)
    return separator.join(quoted) or empty


def resolve_state_dir(settings_file=None):
    """Return the directory this installation keeps runtime state in.

    Runtime state is what the service writes as it runs - OAuth client registrations,
    control configurations - as distinct from configuration, which an admin writes. The
    two have different homes because they have different owners: ``/etc/johomu``
    is root-owned and the service runs as ``johomu``, so nothing there is
    writable by it.

    Under systemd this is the unit's ``StateDirectory``, read from the environment rather
    than hardcoded so that a source checkout or a screen session - which this project
    treats as equally first class - finds it unset and keeps the historical location
    beside the settings file, writable by whoever is running the process.

    Args:
        settings_file (str or None): the settings path the process was started with, used
            to anchor the off-systemd default; None means the project-root default

    Returns:
        str: the directory runtime state lives in
    """
    # Colon-separated when a unit declares several; take the first, so adding a second
    # StateDirectory= later cannot silently move everything that lives here.
    state_dir = os.environ.get("STATE_DIRECTORY", "").split(os.pathsep)[0].strip()
    if state_dir:
        return state_dir
    base_dir = os.path.abspath(os.path.dirname(__file__) + "/..")
    return os.path.dirname(os.path.join(base_dir, settings_file or "settings.yaml"))


def flatten_dict(data, parent_key="", sep="_"):
    """Flatten a nested dictionary into a single-level dictionary.

    Nested keys are joined with ``sep``. Non-dictionary values are copied
    directly to the flattened output.

    Args:
        data (dict): dictionary to flatten
        parent_key (str): prefix used during recursion
        sep (str): separator for nested keys

    Returns:
        dict: flattened dictionary
    """
    flattened = {}

    for key, value in data.items():
        new_key = f"{parent_key}{sep}{key}" if parent_key else str(key)
        if isinstance(value, dict):
            flattened.update(flatten_dict(value, parent_key=new_key, sep=sep))
        else:
            flattened[new_key] = value

    return flattened


def get_class(source, settings_file=None, instance=None):  # noqa: DOC502
    """Construct and return a DataHandler for the given data source name.

    Returns an *instance*, not the class - ``source_class()`` is the one that returns the
    type, without constructing it. The wording here said "class object" long after this
    became a factory, which is actively misleading now that both functions exist side by
    side, and costs whoever believes it an ``AttributeError`` on the first attribute they
    reach for.

    The source name is matched case-insensitively, so it can be given in any case.

    A new data source is registered in ``_source_classes()``, not here.

    Args:
        source (str): data source name
        settings_file (str or None): path to the settings file (default: settings.yaml in the project root)
        instance (str or None): which instance of the source this handler serves, for a source
            that can have several targets behind one settings block - Hue, whose instance is a
            bridge host, and each MyEnergi type, whose instance is a device label. ``None`` -
            the default, and what every caller that does not care about instances passes -
            means the source's single target, or the first configured bridge or device, which
            is what keeps single-target installs and the MCP tools behaving exactly as they did
            before instances existed.

    Returns:
        DataHandler: a constructed handler for the source

    Raises:
        ConfigError: the name is not a known source
    """
    return source_class(source)(source.lower(), settings_file=settings_file, instance=instance)


def source_class(source):
    """Return the DataHandler subclass for a source name, without constructing it.

    Separated from ``get_class()`` so a caller that only needs the class's static domain
    knowledge - the MCP read layer asking which measurement a source writes to - can get it
    without building a handler, which loads and validates settings and opens a session. One
    mapping serves both, so the two cannot disagree about which class a name means.

    Imports live inside the function for the same reason they do in ``get_class()``: these
    modules import ``influx``, which imports this one, so a module-level import is circular.

    Args:
        source (str): data source name, any case

    Returns:
        type: the DataHandler subclass

    Raises:
        ConfigError: the name is not a known source
    """
    classes = _source_classes()
    class_name = next((k for k in classes if k.lower() == source.lower()), source)
    try:
        return classes[class_name]
    except KeyError:
        raise ConfigError(f"Source {class_name} not found") from None


def _source_classes():
    """Return the source-name to class mapping - the single registration point.

    Every caller that needs to know what sources exist, or which class one means, reads it
    from here: ``get_class()``, ``source_class()`` and ``known_sources()``. A second copy of
    the names would drift the moment a source was added, which is precisely why the mapping
    *is* the registration rather than being accompanied by a list.

    Imports live inside the function because these modules import ``influx``, which imports
    this one, so a module-level import is circular.

    Returns:
        dict: class name to class
    """
    from johomu.carbonintensity import CarbonIntensity
    from johomu.myenergi import Zappi, Eddi, Harvi
    from johomu.nuki import Nuki
    from johomu.octopus import Octopus
    from johomu.openmeteo import OpenMeteo
    from johomu.philipshue import Hue
    from johomu.speedtest import Speedtest

    return {
        "CarbonIntensity": CarbonIntensity,
        "Eddi": Eddi,
        "Harvi": Harvi,
        "Hue": Hue,
        # The MyEnergi parent is deliberately absent. It holds the shared API auth for
        # Zappi/Eddi/Harvi and defines no get_data(), so it is not collectable - but while
        # it was registered, `--source myenergi` passed validation, reported
        # "Configuration OK", and then failed at the first collection with
        # `AttributeError: 'MyEnergi' object has no attribute 'get_data'` - which the worker
        # loop's broad handler retried forever without ever naming the cause. Registering
        # only collectable sources makes it an ordinary unknown-source ConfigError instead,
        # caught by --check-config. Same reasoning as DataHandler, which is likewise absent.
        "Nuki": Nuki,
        "Octopus": Octopus,
        "OpenMeteo": OpenMeteo,
        "Speedtest": Speedtest,
        "Zappi": Zappi,
    }


def measurement_for(source):  # noqa: DOC502
    """Return the InfluxDB measurement a source writes to, from its class alone.

    ``MCP_MEASUREMENT`` when the class overrides it, else the source name - the same rule
    ``build_schema()`` applies, kept here so a caller that has no handler can ask.

    Args:
        source (str): data source name, any case

    Returns:
        str: the measurement name

    Raises:
        ConfigError: the name is not a known source
    """
    return source_class(source).MCP_MEASUREMENT or source.lower()


def side_sources():
    """Return every source's side measurements, with the source each belongs to.

    What the MCP read layer offers as ``<source>_<key>`` and what the controls check names it
    from, in one place.

    Returns:
        list: ``(lowercased source name, SideMeasurement)`` pairs
    """
    return [(name.lower(), side) for name, cls in _source_classes().items() for side in cls.SIDE_MEASUREMENTS]


def known_sources():
    """Return every source name this build knows about, lowercased.

    Read from the one class mapping, so it cannot drift from what ``get_class()`` accepts.

    Returns:
        list: sorted source names
    """
    # Read from the one mapping, never a second list - see _source_classes(). No filtering
    # here any more: the mapping holds only collectable sources, so anything it accepts is
    # something that can actually run. Filtering afterwards was what let get_class() and
    # known_sources() disagree about whether the MyEnergi parent was a source.
    return sorted(name.lower() for name in _source_classes())


def listed_sources(settings):
    """Return the ``sources:`` list as lowercased names, in the order written.

    The one reading of what that setting enables. The collectors run what it names, the MCP
    tools expose it and a control may use only what it enables, and three readings of it had
    been written that each lowercased, dropped a non-string entry and treated a non-list as
    empty - which is three chances to disagree. ``validate_settings`` reads the list separately
    and more strictly, because its job is to report those entries rather than skip them.

    Args:
        settings (dict): the parsed settings document

    Returns:
        list: lowercased source names; empty where the list is absent or not a list, which
        validation reports separately
    """
    raw = settings.get("sources")
    if not isinstance(raw, list):
        return []
    return [source.lower() for source in raw if isinstance(source, str)]


def enabled_sources(settings):
    """Return the sources the ``sources:`` list enables, for deciding what a control may use.

    Leaving a source out of that list is how an operator switches it off, and a section left
    in place for it - credentials and all - is not a request to use it. The collectors normally
    run the same list; ``--source`` overrides it for collection only, and a control still
    decides from the list.

    Args:
        settings (dict): the parsed settings document

    Returns:
        frozenset: lowercased source names; empty where the list is absent or not a list
    """
    return frozenset(listed_sources(settings))


def disabled_source_problem(source, enabled):
    """Return why a control may not use this source, or None where it may.

    Args:
        source (str): the source name, any case
        enabled (frozenset): the lowercased source names enabled, from :func:`enabled_sources`

    Returns:
        str or None: the problem, naming the source and the setting that enables it
    """
    if source.lower() in enabled:
        return None
    return (
        f"source {source!r} is disabled: it is not in the 'sources:' list in the collector settings "
        f"(collectors.yaml). Add it there to use it in a control"
    )


def shares_measurement(source):
    """Return True when any *other* known source writes to the same measurement.

    Derived from the classes rather than declared on them, and deliberately from every
    *known* source rather than the currently configured ones. Sharing is a property of the
    software, not of one install: a database can still hold eddi history after eddi is
    removed from ``sources:``, so deciding by what happens to be configured today would let
    a tag value discovered in the data be attributed to the wrong type tomorrow. Found by
    testing exactly that case.

    The read layer uses this to know when a discovered tag value cannot be attributed to a
    single source, and must therefore trust the configuration instead. A class flag would
    have said the same thing but could fall out of step; this covers a future shared
    measurement without anyone remembering to mark it.

    Args:
        source (str): the source in question

    Returns:
        bool: True when the measurement is shared with another known source
    """
    try:
        measurement = measurement_for(source)
    except ConfigError:
        return False
    for other in known_sources():
        if other == source.lower():
            continue
        try:
            if measurement_for(other) == measurement:
                return True
        except ConfigError:
            continue
    return False


# Sources that collect over MQTT and therefore need the shared top-level mqtt block.
# When adding a new MQTT-based source (a MqttDataHandler child), add its name here so
# validate_settings()/--check-config can catch a missing broker config up front rather
# than letting the collector fail at runtime.
MQTT_SOURCES = frozenset({"nuki"})


def _hue_bridge_hosts(settings):
    """Return the host of every usable configured Hue bridge - one per worker.

    Imported inside the function, like ``get_class()`` does: ``philipshue`` imports
    ``influx``, which imports this module, so a module-level import would be circular.

    Errors and warnings from enumeration are deliberately dropped: ``validate_settings()``
    has already reported them (fatally, for the errors), and this function's only job is to
    say what will actually run. A bridge whose token is missing yields no host, so it is
    simply not collected - which is exactly the warning validation already emitted.

    Args:
        settings (dict): parsed settings dictionary

    Returns:
        list: bridge hosts, empty when none is usable
    """
    from johomu.philipshue import enumerate_bridges

    bridges, _, _ = enumerate_bridges(settings.get("hue"))
    return [bridge.host for bridge in bridges]


# Sources that can have more than one target behind a single settings block, and so run one
# worker per target rather than one per source - mapped to the function that enumerates
# those targets. Hue runs one worker per bridge and each MyEnergi type one per configured
# device, so that one unreachable target cannot stop the others.
#
# The mapping *is* the registration: membership and expansion behaviour are the same
# structure, so a source cannot be listed as instanced while still being expanded as a
# single unit. Add a source by adding its enumerator here, and nothing else can be
# forgotten.
def _myenergi_device_labels(source):
    """Return an enumerator giving the labels of every configured device for one MyEnergi source.

    One worker per device, so a second zappi collects on its own schedule with its own
    backoff and write buffer, and one unreachable device delays only itself.

    Imported inside the returned function for the same circular-import reason as
    ``_hue_bridge_hosts``. Enumeration errors are dropped here exactly as they are there:
    ``validate_settings()`` has already reported them fatally, and this function's only job
    is to say what will actually run.

    Args:
        source (str): the source name this enumerator serves

    Returns:
        callable: a function taking settings and returning device labels
    """

    def enumerate_labels(settings):
        from johomu.myenergi import enumerate_devices

        devices, _, _ = enumerate_devices(source, settings.get(source))
        return [device.label for device in devices]

    return enumerate_labels


_INSTANCE_ENUMERATORS = {
    "hue": _hue_bridge_hosts,
    "zappi": _myenergi_device_labels("zappi"),
    "eddi": _myenergi_device_labels("eddi"),
    "harvi": _myenergi_device_labels("harvi"),
}

# Derived, never hand-maintained - see above.
INSTANCED_SOURCES = frozenset(_INSTANCE_ENUMERATORS)


def _source_instances(source, settings):
    """Return the instance values a single source expands to.

    ``[None]`` for an ordinary single-target source. For an instanced source, one entry per
    configured target - and an **empty** list when it has none, which means the source is
    simply not collected rather than collected against a broken target.

    Args:
        source (str): source name, already lowercased
        settings (dict): parsed settings dictionary

    Returns:
        list: instance values for this source
    """
    enumerator = _INSTANCE_ENUMERATORS.get(source)
    return enumerator(settings) if enumerator is not None else [None]


def expand_sources(sources, settings):
    """Expand configured source names into the work units the runtime actually runs.

    A work unit is ``(source, instance)`` - the same shape as
    ``DataHandler.worker_key`` - and each one becomes exactly one worker. Most sources
    yield a single ``(name, None)`` unit; Hue yields one per configured bridge, so that a
    bridge that is unreachable backs off on its own without stopping the others.

    The single source of truth for "what runs", used by the multi-source supervisor, the
    single-source path and the one-shot CLI modes alike. If any of those enumerated
    instances for themselves they would eventually disagree with each other and with
    ``validate_settings()`` about what is actually configured.

    A source that expands to nothing (Hue with no usable bridge) is absent from the
    result: it is not collected, validation has already warned why, and every other
    source is unaffected. An empty ``sources`` list expands to no work units at all -
    a valid "nothing configured" state, not an error.

    Args:
        sources (list): configured source names, already lowercased
        settings (dict): parsed settings dictionary

    Returns:
        list: ``[(source, instance), ...]``, one entry per worker
    """
    units = []
    for source in sources:
        units.extend((source, instance) for instance in _source_instances(source, settings))
    return units


def mqtt_block_errors(settings, context=""):
    """Return a list of error strings for the shared ``mqtt`` settings block itself.

    Covers its own type, ``broker_host`` presence and type, ``username`` and ``password``
    types, and ``broker_port`` type and range, independent of which sources happen to
    need it. The type checks matter because YAML coerces silently (``broker_host: 10.0``
    is a float, ``broker_host: yes`` is a bool) and a non-string reaches paho as a
    raw TypeError that the transport's connection-error handling can't catch.

    Shared by ``validate_settings()`` (config-check time) and
    ``MqttDataHandler.collect_mqtt_messages()`` (runtime), deliberately: those are two
    genuinely different entry points, since ``load_settings()`` only validates the
    *configured* sources - a one-off ``--source nuki`` on an install where nuki isn't
    in ``sources:`` reaches the transport without this block ever having been checked.
    Keeping one copy of the rules means the two can't drift.

    Args:
        settings (dict): parsed settings dictionary
        context (str): optional suffix for the broker_host message (e.g. which sources required the block), used by
            validate_settings()

    Returns:
        list: error strings, empty when the block is usable
    """
    mqtt = settings.get("mqtt")
    if mqtt is None:
        mqtt = {}
    if not isinstance(mqtt, dict):
        return [f"mqtt must be a mapping of broker settings (got {type(mqtt).__name__})"]
    errors = []
    host = mqtt.get("broker_host")
    # "Absent" is None or a blank string only - a falsy *non*-string (broker_host: no
    # is False in YAML, broker_host: 0 is an int) is something the user did write, and
    # deserves the type error rather than being misreported as missing.
    if host is None or (isinstance(host, str) and not host.strip()):
        errors.append(f"mqtt.broker_host is required for MQTT-based sources{context}")
    elif not isinstance(host, str):
        # YAML coerces more than you'd expect - `broker_host: 10.0` is a float and
        # `broker_host: yes` is a bool - and a non-string reaches paho as a raw
        # TypeError the transport's OSError/ValueError handling doesn't catch.
        errors.append(f"mqtt.broker_host must be a string (got {host!r})")
    for field in ("username", "password"):
        value = mqtt.get(field)
        if value is not None and not isinstance(value, str):
            # Same coercion trap: a numeric-looking broker username is plausible,
            # and paho would fail on .encode() rather than anything catchable.
            errors.append(f"mqtt.{field} must be a string (got {value!r})")
    port = mqtt.get("broker_port", 1883)
    # bool is an int subclass, so broker_port: true would otherwise pass as 1
    if isinstance(port, bool) or not isinstance(port, int) or not 1 <= port <= 65535:
        errors.append(f"mqtt.broker_port must be an integer between 1 and 65535 (got {port!r})")
    return errors


def _validate_hue_bridges(settings, sources):
    """Return ``(errors, warnings)`` for the ``hue`` block's bridge slots.

    Checked only when hue is among the sources being validated.

    Delegates to ``johomu.philipshue.enumerate_bridges()`` rather than re-deriving the
    slot rules here: the runtime enumerates bridges with that same function, and two
    separate implementations would eventually disagree about what is configured.

    Imported inside the function, like ``get_class()`` does: ``philipshue`` imports
    ``influx``, which imports this module, so a module-level import would be circular.

    Only self-contradictory configuration is an error. An unusable bridge - no host, or a
    host with a placeholder/blank token - is a warning instead, because
    ``example_settings.yaml``'s ``hue:`` block still ships the placeholder host/token
    pair, so enabling ``hue`` in ``sources:`` without also filling those in is exactly
    that state: raising would stop every other collector along with the unconfigured
    one.
    Returns ``(errors, warnings)``; the caller decides whether to surface the warnings,
    because ``validate_settings()`` runs inside ``load_settings()`` and therefore on
    every ``DataHandler`` construction - logging from here would repeat the same line per
    source at startup and again on every failure-triggered rebuild.

    Args:
        settings (dict): the whole parsed settings document
        sources (list): the source names being validated; the hue block is checked only if
            hue is among them

    Returns:
        tuple: ``(errors, warnings)`` - errors are self-contradictory configuration, warnings
            an unusable bridge the caller may choose not to surface
    """
    # Absent section: _validate_source_block already reports "no configuration section
    # found for source 'hue'", which is both accurate and sufficient. Enumerating a
    # missing block would add a second error saying it "must be a mapping (got NoneType)",
    # which is true but misleading - the problem is that it isn't there, not that it's the
    # wrong type. One cause, one message.
    if "hue" not in sources or "hue" not in settings:
        return ([], [])
    # Same rule for a section that is present but not a mapping: the shared per-source
    # check reports the type, so enumerating would only say it again in the same words.
    # enumerate_bridges keeps its own guard regardless - Hue.bridge() calls it at runtime,
    # where no validation has run.
    if not isinstance(settings.get("hue"), dict):
        return ([], [])
    from johomu.philipshue import enumerate_bridges

    _, errors, bridge_warnings = enumerate_bridges(settings.get("hue"))
    return (errors, bridge_warnings)


def _validate_mqtt_block(settings, sources):
    """Return a list of error strings for the shared mqtt block.

    The block is required if, and only if, an MQTT-based source is among the sources
    being validated.

    Args:
        settings (dict): the whole parsed settings document
        sources (list): the source names being validated; the block is required if and only if
            an MQTT-based source is among them

    Returns:
        list: error strings, empty when the block is usable
    """
    mqtt_sources = sorted(str(src) for src in sources if src in MQTT_SOURCES)
    if not mqtt_sources:
        return []
    return mqtt_block_errors(settings, f" ({', '.join(mqtt_sources)})")


# The MCP server only ever binds a private interface - TLS termination and the
# internet-facing side belong to the deploying user's reverse proxy, so a public
# bind would serve plain-HTTP OAuth (credentials included) to the network. This is
# a refusal, not a warning, and deliberately has no override: there is no valid
# configuration in which johomu itself should listen publicly.
MCP_DISALLOWED_BIND_HOSTS = frozenset({"0.0.0.0", "::", "[::]"})  # noqa: S104 - the addresses refused, not bound
MCP_DEFAULT_BIND_ADDRESS = "127.0.0.1:8420"


def mcp_enabled(settings):
    """Return True when the MCP server is enabled.

    Both ``mcp.user`` and ``mcp.password`` must be set to non-blank strings, and
    ``mcp.disabled`` must not be set to ``true``. Credentials-present is the primary
    enablement mechanism;
    ``mcp.disabled`` is a forced-off override on top of it (see
    ``mcp_block_errors()``) for a source whose password was migrated to
    systemd-creds - blanking the YAML fields alone doesn't disable it there,
    since the credential still gets substituted in at load time, so a plain
    kill switch that doesn't depend on credential state is needed too.

    Args:
        settings (dict): parsed settings dictionary (after credential substitution)

    Returns:
        bool: True when the MCP server is configured and enabled
    """
    mcp = settings.get("mcp")
    if not isinstance(mcp, dict):
        return False
    if mcp.get("disabled") is True:
        return False
    user = mcp.get("user")
    password = mcp.get("password")
    return bool(isinstance(user, str) and user.strip() and isinstance(password, str) and password.strip())


def _split_bind_address(value, original):
    """Split a bind-address string into ``(host, port_text)``.

    Handles both ``host:port`` and bracketed IPv6 ``[addr]:port``.

    Args:
        value (str): the bind address to split
        original (str): the value as the operator wrote it, quoted back in the error so the
            message names what they typed rather than a normalised form

    Returns:
        tuple: ``(host, port_text)``, both unvalidated strings

    Raises:
        ConfigError: if the shape is not one of those two forms
    """
    if value.startswith("["):
        closing = value.find("]")
        if closing == -1 or not value[closing + 1 :].startswith(":"):
            raise ConfigError(f"mcp.bind_address must be host:port or [ipv6]:port (got {original!r})")
        return value[1:closing], value[closing + 2 :]
    host, sep, port_text = value.rpartition(":")
    if not sep:
        raise ConfigError(f"mcp.bind_address must be host:port (got {original!r})")
    if ":" in host:
        # A colon still in the host portion means an unbracketed IPv6 literal:
        # rpartition would have split "2001:db8::1" into host "2001:db8:", port
        # "1" (a surprising bind), and "::1:8420" would slip through as a host.
        # IPv6 must be bracketed so host and port are unambiguous.
        raise ConfigError(f"mcp.bind_address IPv6 literals must be bracketed as [ipv6]:port (got {original!r})")
    return host, port_text


def parse_mcp_bind_address(bind_address):
    """Split an ``mcp.bind_address`` value into ``(host, port)``.

    Accepts ``host:port`` and bracketed IPv6 ``[addr]:port``. Raises ConfigError
    rather than returning a partial result - shared by ``mcp_block_errors()``
    (config-check time) and the server startup path (runtime), so the two cannot
    disagree about what parses.

    Args:
        bind_address (str or None): the configured value, or None/"" for the default

    Returns:
        tuple: (host, port) tuple

    Raises:
        ConfigError: if the value is not a usable host:port pair
    """
    if bind_address is None or (isinstance(bind_address, str) and not bind_address.strip()):
        bind_address = MCP_DEFAULT_BIND_ADDRESS
    if not isinstance(bind_address, str):
        raise ConfigError(f"mcp.bind_address must be a string (got {bind_address!r})")
    host, port_text = _split_bind_address(bind_address.strip(), bind_address)
    try:
        port = int(port_text)
    except ValueError:
        raise ConfigError(f"mcp.bind_address port must be an integer (got {bind_address!r})") from None
    if not 1 <= port <= 65535:
        raise ConfigError(f"mcp.bind_address port must be between 1 and 65535 (got {bind_address!r})")
    if not host:
        raise ConfigError(f"mcp.bind_address host must not be empty (got {bind_address!r})")
    _reject_public_bind_host(host, bind_address)
    return host, port


def _reject_public_bind_host(host, bind_address) -> None:
    """Refuse a bind host that would expose the plain-HTTP MCP server publicly.

    Refuses the any-interface wildcards (0.0.0.0/::) and any globally-routable IP
    literal - binding plain-HTTP OAuth/login there would put it on the network in
    cleartext. Loopback and private/LAN addresses are allowed (a reverse proxy on
    another host legitimately reaches the app on a private IP). A non-IP hostname
    can't be classified without a DNS lookup (fragile, and it may resolve
    differently at bind time), so it is allowed with a warning.

    Args:
        host (str): the host part of the bind address, already split out
        bind_address (str): the whole configured value, for the error message

    Raises:
        ConfigError: for an any-interface or globally-routable bind host
    """
    if host in MCP_DISALLOWED_BIND_HOSTS:
        raise ConfigError(
            f"mcp.bind_address must not bind a public interface (got {bind_address!r}) - the MCP "
            "server speaks plain HTTP and is meant to sit behind your own TLS-terminating reverse "
            "proxy; bind a loopback or private address instead"
        )
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        logging.warning(
            "mcp.bind_address host %r is not an IP literal and can't be checked for public "
            "exposure; make sure it resolves to a loopback or private address - the MCP server "
            "speaks plain HTTP and must sit behind your own TLS-terminating reverse proxy",
            host,
        )
        return
    if ip.is_global:
        raise ConfigError(
            f"mcp.bind_address must not bind a public interface (got {bind_address!r}): {host} is "
            "globally routable and the MCP server speaks plain HTTP. Bind a loopback or private "
            "address and put your own TLS-terminating reverse proxy in front of it instead"
        )


def mcp_block_errors(settings):
    """Return a list of error strings for the optional ``mcp`` settings block.

    An absent block, or one with both ``user`` and ``password`` blank, is a valid
    disabled state. Set together they enable the server, which then requires a
    ``public_url`` (the external HTTPS address the reverse proxy serves - OAuth
    discovery metadata must advertise it, so there is no default to fall back to).
    One of the pair set without the other is incoherent and reported, mirroring
    the MQTT username-without-password check - *unless* ``mcp.disabled`` is
    explicitly ``true``, checked first and short-circuiting every other check:
    a forced-off override for a source whose password lives in systemd-creds,
    where blanking the YAML fields alone can't reach a coherent disabled state
    without also removing the stored credential. This also doubles as a quick
    kill switch during troubleshooting, independent of credential state.

    Args:
        settings (dict): parsed settings dictionary (after credential substitution)

    Returns:
        list: error strings, empty when the block is valid
    """
    mcp = settings.get("mcp")
    if mcp is None:
        return []
    if not isinstance(mcp, dict):
        return [f"mcp must be a mapping of MCP server settings (got {type(mcp).__name__})"]
    disabled = mcp.get("disabled")
    if disabled is not None and not isinstance(disabled, bool):
        return [f"mcp.disabled must be true or false (got {disabled!r})"]
    if disabled is True:
        return []
    errors = []
    for field in ("user", "password", "public_url", "bind_address", "state_file"):
        value = mcp.get(field)
        if value is not None and not isinstance(value, str):
            # Same YAML-coercion trap as the mqtt block: an unquoted numeric or
            # yes/no value arrives as int/float/bool, not the string the code needs.
            errors.append(f"mcp.{field} must be a string (got {value!r})")
    user = mcp.get("user")
    password = mcp.get("password")
    user_set = isinstance(user, str) and user.strip()
    password_set = isinstance(password, str) and password.strip()
    if bool(user_set) != bool(password_set):
        errors.append(
            "mcp.user and mcp.password must be set together to enable the MCP server "
            "(one without the other is never valid). If the password was migrated to "
            "systemd-creds, check 'johomu-set-credential --list' - a missing "
            "credential file leaves the password blank here. Alternatively, set "
            "mcp.disabled: true to force the server off regardless of credential state."
        )
    if user_set and password_set:
        errors.extend(_mcp_enabled_block_errors(mcp))
    return errors


def _mcp_enabled_block_errors(mcp):
    """Return the error strings that only apply once the MCP server is enabled.

    A usable public_url, and a parseable, non-public bind_address.

    Args:
        mcp (dict): the ``mcp`` settings block

    Returns:
        list: error strings, empty when the block is usable
    """
    errors = []
    public_url = mcp.get("public_url")
    if not (isinstance(public_url, str) and public_url.strip()):
        errors.append(
            "mcp.public_url is required when the MCP server is enabled - the external "
            "https:// URL your reverse proxy serves, e.g. https://mcp.example.org"
        )
    elif not public_url.strip().startswith("https://"):
        errors.append(
            f"mcp.public_url must be an https:// URL (got {public_url!r}) - the public side "
            "of the MCP server is always TLS, terminated by your reverse proxy"
        )
    else:
        # More than scheme + host[:port] silently breaks things downstream: the
        # OAuth routes are mounted at the root of this address, so a path would
        # advertise endpoints that 404, and userinfo/query/fragment would leak
        # into the issuer and the Host/Origin allowlists. Reject at config time.
        parsed = urlparse(public_url.strip())
        if (
            not parsed.hostname
            or parsed.username is not None
            or parsed.path.rstrip("/")
            or parsed.params
            or parsed.query
            or parsed.fragment
        ):
            errors.append(
                f"mcp.public_url must be just https://host[:port] with no path, credentials, "
                f"query or fragment (got {public_url!r}) - the OAuth endpoints are served at "
                "the root of that address"
            )
    try:
        parse_mcp_bind_address(mcp.get("bind_address"))
    except ConfigError as exc:
        errors.append(str(exc))
    return errors


def _validate_influx_block(influx):
    """Return a list of error strings for the influx configuration block.

    Args:
        influx (dict): the ``influx`` settings block

    Returns:
        list: error strings, empty when the block is usable
    """
    errors = []
    if not influx.get("url"):
        errors.append("influx.url is required")
    if influx.get("token"):
        if not influx.get("org"):
            errors.append("influx.org is required when using token authentication (v2)")
    elif not (influx.get("user") and influx.get("password")):
        errors.append("influx requires either token+org (v2) or user+password (v1)")
    # Here rather than at the top: the writer imports this module.
    from johomu.writer import buffer_mb_problem

    problem = buffer_mb_problem(influx)
    if problem:
        errors.append(problem)
    return errors


def source_block_problem(source, settings):
    """Return the one error that stops a source section being validated at all, or None.

    Split from the field checks below both to keep them within the complexity limit and
    because these four faults are terminal: none of the field checks can run, and reporting
    them anyway would bury the real cause under "interval is required" for a section that
    has no fields.

    Public because a control document names sources too, and needs the same question
    answered before it is accepted: see :func:`johomu.controls.validate_control_sources`.
    One definition of "this source is not configured" rather than two that can drift.

    Args:
        source (str): source name, already lowercased
        settings (dict): parsed settings dictionary

    Returns:
        str or None: the error message, or None when the section can be validated
    """
    # The name first: a source nothing can collect is the primary fault, and reporting a
    # missing section for it would send the reader off to write configuration for something
    # that will never run. get_class() raises the same way at runtime, but only once a
    # worker tries to collect - so without this, --check-config reported "Configuration OK"
    # for a source that then failed on every cycle forever.
    # Once, not twice: the membership test and the message must describe the same set, and
    # each call rebuilds the registry.
    collectable = known_sources()
    if source not in collectable:
        return f"'{source}' is not a known source (known: {', '.join(collectable)})"
    if source not in settings:
        return f"no configuration section found for source '{source}'"
    source_cfg = settings[source]
    # Guard the type before anything indexes or searches it. `"interval" not in source_cfg`
    # is a containment test, and Python refuses that against a non-container, so a section
    # set to null or a scalar raised a raw TypeError out of validation - a traceback where
    # --check-config exists to give a clear message, and the same traceback in the journal
    # on startup under systemd.
    if source_cfg is None:
        return (
            f"{source} has no settings: the section is present but empty. A key with nothing "
            f"under it parses as null, which is what commenting out every field leaves behind"
        )
    if not isinstance(source_cfg, dict):
        return f"{source} must be a mapping of settings (got {type(source_cfg).__name__})"
    return None


def _validate_source_block(source, settings, is_v2):
    """Return a list of error strings for a single source configuration section.

    Args:
        source (str): the source name whose section is being validated.
        settings (dict): the whole parsed settings document, for the section and any shared blocks
            it depends on.
        is_v2 (bool): whether the influx block is configured for v2 (token) auth - v2's send_data() accepts either db or
            bucket (falling back from bucket to db), but v1's send_data() reads source_settings["db"] directly with no
            fallback, so a v1 config needs db specifically, not just "db or bucket"

    Returns:
        list: error strings for that section, empty when it is usable
    """
    if not source:
        return []
    unusable = source_block_problem(source, settings)
    if unusable:
        return [unusable]
    errors = []
    source_cfg = settings[source]
    errors.extend(_validate_interval(source, source_cfg))
    errors.extend(_validate_collect_at(source, source_cfg))
    if is_v2:
        if "db" not in source_cfg and "bucket" not in source_cfg:
            errors.append(f"{source}.db (or {source}.bucket for InfluxDB v2) is required")
    elif "db" not in source_cfg:
        errors.append(f"{source}.db is required when using InfluxDB v1 (user/password) authentication")
    # mcp_read_write gates the MCP device-write tools and is checked with a strict
    # `is True`, so a mistyped `mcp_read_write: "true"` (string) would silently
    # leave writes off. Fail loud instead - a user who set it meant to enable it.
    if "mcp_read_write" in source_cfg and not isinstance(source_cfg["mcp_read_write"], bool):
        errors.append(f"{source}.mcp_read_write must be true or false (got {source_cfg['mcp_read_write']!r})")
    errors.extend(_validate_duration(source, source_cfg, MINIMUM_INTERVAL_KEY))
    errors.extend(_validate_duration(source, source_cfg, MAX_AGE_KEY))
    errors.extend(_validate_forecast_leads(source, source_cfg))
    errors.extend(_validate_published(source, source_cfg))
    errors.extend(_validate_side_switches(source, source_cfg))
    try:
        errors.extend(source_class(source).settings_problems(source, source_cfg))
    except ConfigError:
        # An unknown source is reported by the sources check; nothing more to say here.
        pass
    return errors


def _validate_side_switches(source, source_cfg):
    """Return errors for the switches that collect a source's side measurements.

    Read with a strict ``is True``, as ``_validate_published()``'s is, and refused here for the
    same reason: a quoted ``"true"`` would otherwise leave it off without a word.

    Args:
        source (str): the source name, for the message
        source_cfg (dict): that source's settings section

    Returns:
        list: error strings, empty when each switch is absent or a bool
    """
    try:
        sides = source_class(source).SIDE_MEASUREMENTS
    except ConfigError:
        # An unknown source is reported by the sources check; nothing more to say here.
        return []
    keys = sorted({side.setting for side in sides})
    return [
        f"{source}.{key} must be true or false (got {source_cfg[key]!r})"
        for key in keys
        if key in source_cfg and not isinstance(source_cfg[key], bool)
    ]


def _validate_published(source, source_cfg):
    """Return errors for the switch that collects a source's published values ahead.

    Read with a strict ``is True``, so a quoted ``"true"`` would leave it off without a word;
    refused here instead, as ``mcp_read_write`` is.

    Args:
        source (str): the source name, for the message
        source_cfg (dict): that source's settings section

    Returns:
        list: error strings, empty when the key is absent, not this source's, or a bool
    """
    try:
        key = source_class(source).PUBLISHED_SETTING
    except ConfigError:
        # An unknown source is reported by the sources check; nothing more to say here.
        return []
    if key is None or key not in source_cfg or isinstance(source_cfg[key], bool):
        return []
    return [f"{source}.{key} must be true or false (got {source_cfg[key]!r})"]


def _validate_forecast_leads(source, source_cfg):
    """Return errors for a source's ``forecast_hours`` list.

    Checked here rather than when the forecast is fetched, because a bad list found then
    would only ever be a warning in the log every collection, while the collector carried on
    writing current conditions as though nothing were wrong.

    Whole hours only, and each one once. A bool is refused for the reason it is refused in a
    duration: ``True`` is an ``int`` and would quietly mean one hour. The upper bound is the
    source's own: how far ahead its far end forecasts, less the slack needed to find the
    first forecast slot at or after the lead.

    Args:
        source (str): the source name, for the message
        source_cfg (dict): that source's settings section

    Returns:
        list: error strings, empty when the key is absent or usable
    """
    if FORECAST_LEADS_KEY not in source_cfg:
        return []
    where = f"{source}.{FORECAST_LEADS_KEY}"
    try:
        limit = source_class(source).FORECAST_MAX_LEAD_HOURS
    except ConfigError:
        # An unknown source is reported by the sources check; nothing more to say here.
        return []
    if limit is None:
        return [f"{where} is not supported: {source} has no forecast to collect"]
    value = source_cfg[FORECAST_LEADS_KEY]
    if not isinstance(value, list) or not value:
        return [f"{where} must be a non-empty list of whole hours ahead, such as [3, 6, 12, 24] (got {value!r})"]
    bad = [lead for lead in value if isinstance(lead, bool) or not isinstance(lead, int) or not 1 <= lead <= limit]
    if bad:
        return [f"{where} entries must be whole hours from 1 to {limit} (got {render_values(bad)})"]
    if len(set(value)) != len(value):
        return [f"{where} must not repeat a lead time (got {value!r})"]
    return []


def _validate_interval(source, source_cfg):
    """Return errors for a source's collection interval.

    Previously checked only for presence, so `interval: .nan` passed --check-config and then
    reached a worker's `time.sleep`, which raises. The same is true of a string, a bool or a
    negative number, all of which a YAML file can hold and none of which `sleep` accepts.

    The accepted shape is the one `_stall_threshold_seconds` in johomu/cli.py already
    requires before it will use the value: a real number, finite, and greater than zero.

    Args:
        source (str): the source name, for the message
        source_cfg (dict): that source's settings section

    Returns:
        list: error strings, empty when the interval is usable
    """
    if "interval" not in source_cfg:
        return [f"{source}.interval is required"]
    value = source_cfg["interval"]
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return [f"{source}.interval must be a number of seconds (got {value!r})"]
    if not math.isfinite(value):
        return [f"{source}.interval must be a finite number of seconds (got {value!r})"]
    if value <= 0:
        return [f"{source}.interval must be greater than zero (got {value!r})"]
    return []


def streams(handler):
    """Whether a source is collected by holding a stream open rather than by polling.

    True only for a ``STREAMING`` transport that a concrete source has given a topic filter.
    ``MqttDataHandler`` sets ``STREAMING`` for the whole transport, but its
    ``STREAM_TOPIC_FILTER`` stays None until a subclass wires up its per-message decode, and
    a source without one keeps polling. One definition, because the worker branches on it and
    validation refuses a polling-only setting on it, and the two must agree.

    Args:
        handler (DataHandler or type): a source's handler, or its class

    Returns:
        bool: True when the source streams
    """
    return bool(handler.STREAMING) and getattr(handler, "STREAM_TOPIC_FILTER", None) is not None


def parse_collect_at(value):
    """Parse a source's ``at`` setting into the hour and minute it names.

    Raises rather than returning a sentinel, because a value that does not parse has no
    usable meaning: validation turns the error into a ``--check-config`` message.

    Args:
        value (str or None): the setting as read from YAML, or None when it is absent

    Returns:
        tuple or None: ``(hour, minute)``, with hour None for ``*:MM``; None for ``*`` or an
            absent setting, which both mean "as soon as the interval has passed"

    Raises:
        ConfigError: the value is not one of the accepted forms
    """
    if value is None:
        return None
    if not isinstance(value, str):
        # YAML reads an unquoted 23:59 as the base-60 integer 1439, so the likeliest cause of
        # a number here is a time written without quotes. 03:17 survives as a string only
        # because of its leading zero, which makes the trap easy to miss.
        raise ConfigError(
            f"must be quoted, as one of {COLLECT_AT_FORMS} in local time (got {value!r}); "
            f"YAML reads an unquoted time such as 23:59 as a number"
        )
    match = _COLLECT_AT_PATTERN.fullmatch(value)
    if match is None:
        raise ConfigError(f"must be one of {COLLECT_AT_FORMS} in local time (got {value!r})")
    if match["minute"] is None:
        return None
    minute = int(match["minute"])
    hour = None if match["hour"] == "*" else int(match["hour"])
    if minute > 59 or (hour is not None and hour > 23):
        raise ConfigError(
            f"must be one of {COLLECT_AT_FORMS} in local time, with HH from 00 to 23 and MM from 00 to 59 "
            f"(got {value!r})"
        )
    return hour, minute


def _validate_collect_at(source, source_cfg):
    """Return errors for a source's ``at`` setting.

    A streaming source is refused it: its ``interval`` paces only a health probe, and its
    points are written as messages arrive, so a time of day would schedule nothing a user
    could see.

    Args:
        source (str): the source name, for the message
        source_cfg (dict): that source's settings section

    Returns:
        list: error strings, empty when the key is absent or usable
    """
    if COLLECT_AT_KEY not in source_cfg:
        return []
    where = f"{source}.{COLLECT_AT_KEY}"
    try:
        parse_collect_at(source_cfg[COLLECT_AT_KEY])
    except ConfigError as exc:
        return [f"{where} {exc}"]
    try:
        handler_class = source_class(source)
    except ConfigError:
        # An unknown source is reported by the sources check; nothing more to say here.
        return []
    if streams(handler_class):
        return [
            f"{where} is not supported: {source} streams its readings over MQTT as they arrive rather than "
            f"collecting on a timer, so there is no collection to schedule. Remove the setting"
        ]
    return []


def next_collection_time(earliest, at, zone=None):
    """Return when a polled source next collects, once its interval has passed.

    With ``at`` naming a time, that is the first local minute at or after ``earliest`` that
    matches it. Daylight saving is handled as Debian's cron handles a fixed-time job
    (cron(8)): an ``HH:MM`` the clocks go forward over is collected in the first minute after
    the change, and one they go back over is collected only the first time it happens.
    ``*:MM`` names no hour, so like a cron wildcard it gets neither: an hour that does not
    happen has no ``:MM`` in it, and in an hour that happens twice the interval decides.

    With no ``zone`` the machine's own is asked about every minute considered, never
    captured once, so a process that runs across a clock change sees it.

    Args:
        earliest (float): the epoch time the interval has passed at
        at (str or None): the source's ``at`` setting, already validated
        zone (datetime.tzinfo or None): the zone to read local time in; None for the machine's

    Returns:
        float: the epoch time to collect at; ``earliest`` itself for ``*`` or no setting

    Raises:
        JohomuError: no matching minute in two days, which a valid setting cannot produce
    """
    slot = parse_collect_at(at)
    if slot is None:
        return earliest
    hour, minute = slot
    # Every zone in use offsets UTC by whole minutes, so local minutes start on epoch minutes.
    candidate = math.ceil(earliest / 60) * 60
    for _ in range(_COLLECT_AT_SEARCH_MINUTES):
        if _collects_at(candidate, hour, minute, zone):
            return candidate
        candidate += 60
    raise JohomuError(f"Found no local time matching at={at!r} in the two days after {earliest!r}")


#: How far ahead ``next_collection_time`` looks: a day, the longest a matching minute can be
#: away, with a day's margin for a zone that skips a whole calendar day.
_COLLECT_AT_SEARCH_MINUTES = 2 * 24 * 60

_MINUTES_PER_DAY = 24 * 60


def _local(when, zone):
    """Return an epoch time's local minute of the day and UTC offset.

    Args:
        when (float): seconds since the epoch
        zone (datetime.tzinfo or None): the zone, or None for the machine's own

    Returns:
        tuple: ``(minute_of_day, offset_seconds)``
    """
    # astimezone() with no argument gives the machine's offset at that instant, not a fixed one.
    moment = datetime.datetime.fromtimestamp(when, zone) if zone else datetime.datetime.fromtimestamp(when).astimezone()
    offset = moment.utcoffset()
    return moment.hour * 60 + moment.minute, offset.total_seconds()  # pyright: ignore[reportOptionalMemberAccess] - aware on both paths above, so never None


def _collects_at(when, hour, minute, zone):
    """Whether a source with ``at`` set to ``hour:minute`` collects at this minute.

    Args:
        when (int): an epoch time on a minute boundary
        hour (int or None): the hour named, or None for ``*:MM``
        minute (int): the minute named
        zone (datetime.tzinfo or None): the zone, or None for the machine's own

    Returns:
        bool: True when this minute is a collection
    """
    wall, offset = _local(when, zone)
    if hour is None:
        return wall % 60 == minute
    slot = hour * 60 + minute
    if wall == slot:
        return not _happened_already(when, wall, offset, zone)
    return _skipped_over(when, wall, slot, zone)


def _skipped_over(when, wall, slot, zone):
    """Whether the clocks went forward over ``slot`` in the minute before ``when``.

    Args:
        when (int): an epoch time on a minute boundary
        wall (int): ``when``'s local minute of the day
        slot (int): the minute of the day the source collects at
        zone (datetime.tzinfo or None): the zone, or None for the machine's own

    Returns:
        bool: True when ``slot`` was skipped by a change of less than the clock-change limit
    """
    before, _ = _local(when - 60, zone)
    advance = (wall - before) % _MINUTES_PER_DAY
    if not 1 < advance <= _CLOCK_CHANGE_LIMIT_MINUTES + 1:
        return False
    return 0 < (slot - before) % _MINUTES_PER_DAY < advance


def _happened_already(when, wall, offset, zone):
    """Whether this local time already happened shortly before, the clocks having gone back.

    Args:
        when (int): an epoch time on a minute boundary
        wall (int): ``when``'s local minute of the day
        offset (float): ``when``'s UTC offset in seconds
        zone (datetime.tzinfo or None): the zone, or None for the machine's own

    Returns:
        bool: True when ``when`` is the second occurrence of its local time
    """
    _, earlier_offset = _local(when - _CLOCK_CHANGE_LIMIT_MINUTES * 60, zone)
    back = earlier_offset - offset
    if back <= 0:
        return False
    first, _ = _local(when - back, zone)
    return first == wall


def _validate_duration(source, source_cfg, key):
    """Return errors for one of a source's optional duration overrides.

    Shared by ``minimum_interval`` and ``max_age``, which differ in meaning and not at all
    in what a usable value looks like.

    Checked here rather than where it is read because a control process resolves these at
    startup, long after --check-config is the place anyone is looking for a clear message.

    A bool is refused for the reason it is refused in a control's stage levels: `bool`
    subclasses `int`, so `minimum_interval: true` would validate and then act as a one
    second bound, which is not what typing `true` meant. `.nan` and `.inf` are refused
    because neither fails loudly later - a nan bound never holds and an inf one always
    does, so the setting silently means its own opposite.

    Zero is allowed, unlike the collection ``interval``, which would spin a worker. It means
    different things for the two keys and is meaningful for both.

    ``minimum_interval: 0`` says the source may be read live whenever a control wants it,
    which is right for one that costs nothing to ask - Nuki's state has already arrived over
    an open subscription.

    ``max_age: 0`` says the input tolerates no staleness of its own. It does **not** mean a
    live read every cycle: the trigger is the larger of this and the source's minimum
    interval, so with a minimum of 900 a stored point is still used until it is 900 seconds
    old. What it does is hand the decision entirely to the source, and - once the control
    loop exists - leave nothing fresh enough to act on, so the safe state applies.

    Args:
        source (str): the source name, for the message
        source_cfg (dict): that source's settings section
        key (str): which duration key to check

    Returns:
        list: error strings, empty when the key is absent or usable
    """
    if key not in source_cfg:
        return []
    value = source_cfg[key]
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return [f"{source}.{key} must be a number of seconds (got {value!r})"]
    if not math.isfinite(value):
        return [f"{source}.{key} must be a finite number of seconds (got {value!r})"]
    if value < 0:
        return [f"{source}.{key} must not be negative (got {value!r})"]
    return []


def _log_config_warnings(warnings_found, settings_path, warn) -> None:
    """Log non-fatal configuration warnings, but only when the caller asked for them.

    Opt-in because ``validate_settings()`` runs inside ``load_settings()`` and therefore
    on every ``DataHandler`` construction: logging unconditionally would repeat the same
    line once per source at startup and again on every failure-triggered rebuild, which
    the logging policy's bounded-volume rule rules out. ``--check-config`` opts in, since
    reporting on the configuration is its entire job; at collection time the effective
    bridge list is reported once by the worker spawner instead.

    Args:
        warnings_found (list): warning messages collected during validation
        settings_path (str): settings file path, used to label the message
        warn (bool): whether to emit them at all
    """
    if not warn or not warnings_found:
        return
    for warning in warnings_found:
        logging.warning("%s: %s", settings_path, warning)


def _validate_myenergi_devices(settings, sources):
    """Validate the configured MyEnergi devices for every selected device source.

    Same severity split as the Hue bridges: self-contradictory configuration is fatal (a
    devices entry with no label, a duplicate label or serial, a non-list devices key), while
    "nothing configured yet" is only a warning, because ``example_settings.yaml`` ships the
    blocks with placeholder serials and a fresh install is exactly that state.

    Label uniqueness is checked across all three blocks whenever *any* of them is selected,
    not per block: the label is the shared ``device`` tag, so a zappi and an eddi agreeing on
    one would merge into a single series carrying both devices' fields. Checking it per block
    would miss precisely the collision that matters.

    Args:
        settings (dict): parsed settings dictionary
        sources (list): the configured (lowercased) source names

    Returns:
        tuple: (errors, warnings)
    """
    from johomu.myenergi import DEVICE_SOURCES, duplicate_label_errors, enumerate_devices

    selected = [source for source in DEVICE_SOURCES if source in sources]
    if not selected:
        return [], []
    errors, warnings = [], []
    for source in selected:
        _, source_errors, source_warnings = enumerate_devices(source, settings.get(source))
        errors.extend(source_errors)
        warnings.extend(source_warnings)
    errors.extend(duplicate_label_errors(settings))
    return errors, warnings


def validate_settings(settings, source=None, settings_path="settings.yaml", warn=False, report=True):
    """Validate required keys in a parsed settings dictionary.

    Args:
        settings (dict): parsed settings dictionary
        source (str or None): an additional specific source to validate (e.g. the --source CLI argument), even if it
            isn't in the configured sources list - without this, --check-config --source <x> could report success while
            <x>'s own block is broken, if <x> isn't part of sources:
        settings_path (str): path to the settings file, used only to label log messages - settings can come from a
            location other than settings.yaml (--settings, or the .yml fallback), so this shouldn't be hard-coded in the
            log output
        warn (bool): whether to log non-fatal configuration warnings (e.g. a Hue bridge whose token isn't set, so it
            won't be collected). Off by default because this function runs inside ``load_settings()``, which every
            ``DataHandler`` construction calls - only ``--check-config`` opts in, so the same line isn't repeated per
            source and per retry
        report (bool): whether to log each error at CRITICAL before raising, as startup needs; a
            caller that carries on after a refusal and reports it itself passes False

    Raises:
        ConfigError: if any required settings are missing or invalid
    """
    influx = settings.get("influx", {})
    errors = _validate_influx_block(influx)
    is_v2 = bool(influx.get("token"))
    # Normalise case to match the runtime path: get_class()/--source are explicitly
    # case-insensitive (source_name is lowercased before instantiation), so validation
    # must be too - otherwise --check-config --source Hue fails while --source Hue
    # runs fine. Also makes the duplicate check catch case variants (['Hue', 'hue']).
    raw_sources = settings.get("sources")
    if raw_sources is not None and not isinstance(raw_sources, list):
        # A scalar (sources: hue) or mapping would otherwise be iterated by
        # character/key below - report it as the ConfigError it is, then treat it as
        # absent so the rest of validation still runs sensibly.
        errors.append(f"sources must be a list (got {type(raw_sources).__name__})")
        raw_sources = None
    # An absent or empty sources list is a valid "nothing configured" state - there is
    # nothing to validate here; johomu/cli.py logs it plainly and exits rather than
    # starting a worker (see _exit_if_nothing_to_collect()).
    sources = raw_sources or []
    # A non-string entry (e.g. a YAML mapping, or an explicit null, from a malformed
    # sources list) would raise a raw TypeError from the dict/set membership tests
    # below - report it as the ConfigError it really is, and validate the remaining
    # string entries.
    invalid = [src for src in sources if not isinstance(src, str)]
    if invalid:
        errors.append("sources entries must be strings (got: " + ", ".join(repr(s) for s in invalid) + ")")
    # A blank/whitespace-only entry (e.g. sources: [""]) is a string, so it survives
    # the check above, but _validate_source_block() returns early for a falsy source
    # name - meaning it would otherwise validate cleanly and then expand into a real
    # work unit at runtime with an empty name (a confusing "workers=" startup log and
    # an eventual "unknown source" failure from get_class(), rather than a clear
    # config-time error). Reject it the same way as a non-string entry.
    blank = [src for src in sources if isinstance(src, str) and not src.strip()]
    if blank:
        errors.append(f"sources entries must not be blank (got {len(blank)} blank entry/entries)")
    sources = [src.lower() for src in sources if isinstance(src, str) and src.strip()]
    if source:
        source = source.lower()
    duplicates = sorted({str(src) for src in sources if sources.count(src) > 1})
    if duplicates:
        # A duplicated entry would spawn two worker threads sharing one source name -
        # and, since the write buffer is keyed by source name, sharing one buffer
        # without a lock. There's never a reason to list a source twice (both entries
        # would read the same settings block), so fail fast rather than race.
        errors.append(f"sources contains duplicate entries: {render_values(duplicates)}")
    if source and source not in sources:
        sources = [*sources, source]
    for src in sources:
        errors.extend(_validate_source_block(src, settings, is_v2))
    hue_errors, hue_warnings = _validate_hue_bridges(settings, sources)
    errors.extend(hue_errors)
    myenergi_errors, myenergi_warnings = _validate_myenergi_devices(settings, sources)
    errors.extend(myenergi_errors)
    hue_warnings.extend(myenergi_warnings)
    errors.extend(_validate_mqtt_block(settings, sources))
    errors.extend(mcp_block_errors(settings))
    errors.extend(_validate_controls_block(settings))
    errors.extend(_validate_collectors_block(settings))
    _log_config_warnings(hue_warnings, settings_path, warn)
    if errors:
        for error in errors if report else ():
            logging.critical("%s: %s", settings_path, error)
        raise ConfigError("; ".join(errors))


def _validate_controls_block(settings):
    """Return errors for the ``controls`` block's own switches.

    Both switches are read with a strict ``is True`` - see
    :func:`johomu.controls.controls_enabled` for why - which means a mistyped
    ``enabled: "true"`` is silently off rather than wrong. That is the worst shape for an
    operator: the subsystem simply does not run, and nothing says why. Checking the type
    here turns it into a ``--check-config`` error at the moment it is written.

    The two switches, and where the controls' history is written. The controls themselves
    are separate documents under the state directory with their own validation
    (:func:`johomu.controls.validate_stored_controls`), which needs the store rather than
    this dict.

    Args:
        settings (dict): the parsed settings document

    Returns:
        list: error strings for the controls block, empty when it is usable
    """
    block = settings.get("controls")
    if block is None:
        return []
    if not isinstance(block, dict):
        return [f"controls must be a mapping of settings (got {type(block).__name__})"]
    # Here rather than at the top: control_record imports influx, which imports this module.
    from johomu.control_record import record_settings_errors

    return [
        f"controls.{key} must be true or false (got {block[key]!r})"
        for key in ("enabled", "mcp_write")
        if key in block and not isinstance(block[key], bool)
    ] + record_settings_errors(settings)


def _validate_collectors_block(settings):
    """Return errors for the ``collectors`` block, which holds the opt-in to edit them over MCP.

    A fixed setting, in ``settings.yaml``, so nothing the service can write grants it.  Read
    with a strict ``is True`` for the reason :func:`_validate_controls_block` gives, so a
    quoted ``"true"`` is an error here rather than silently off.

    Args:
        settings (dict): the parsed settings document

    Returns:
        list: error strings for the block, empty when it is usable
    """
    block = settings.get("collectors")
    if block is None:
        return []
    if not isinstance(block, dict):
        return [f"collectors must be a mapping of settings (got {type(block).__name__})"]
    errors = []
    if "mcp_write" in block and not isinstance(block["mcp_write"], bool):
        errors.append(f"collectors.mcp_write must be true or false (got {block['mcp_write']!r})")
    unknown = sorted(str(key) for key in block if key != "mcp_write")
    if unknown:
        errors.append(f"collectors holds settings it does not accept: {render_values(unknown)}")
    return errors


def collector_writes_enabled(settings):
    """Whether an MCP client may change the collector settings here.

    Exactly ``true`` and nothing else, as for ``controls.mcp_write``.

    Args:
        settings (dict): the merged settings

    Returns:
        bool: True where ``collectors.mcp_write`` is exactly true
    """
    block = settings.get("collectors")
    return isinstance(block, dict) and block.get("mcp_write") is True


def _contains_real_secret(settings):
    """Return True if any known credential field looks like a real, user-entered secret.

    That means not empty, not a placeholder, and not a systemd-creds sentinel.

    Args:
        settings (dict): settings dictionary to inspect

    Returns:
        bool: True when the settings hold a credential rather than only placeholders
    """
    # Slot credentials are included, not just the static table: a real token hand-written
    # into hue.user2 must count, or the group/other-readable check below would pass a file
    # that does contain a secret.
    for name in [*CREDENTIAL_FIELDS, *slot_credential_names(settings)]:
        top_key, field = known_credential_field(name)
        block = settings.get(top_key)
        if not isinstance(block, dict):
            continue
        value = block.get(field)
        # `not value` would also skip a falsy-but-real value (e.g. an unquoted `0`
        # in YAML) - check emptiness explicitly instead, so anything that isn't
        # genuinely absent is treated as a potential real secret.
        if value is None or value == "":
            continue
        # Compare against *this* field's own placeholder, not any placeholder in
        # the whole set - otherwise a real secret that happens to equal a
        # *different* field's placeholder text (e.g. influx.user == "your_api_key")
        # would be wrongly treated as empty/placeholder and skip the warning.
        if value == placeholder_for(name):
            continue
        if isinstance(value, str) and value.startswith(SENTINEL_PREFIX):
            continue
        return True
    return False


def readable_beyond_the_service(st, service_gid):
    """Whether a settings file can be read by anyone but its owner and the service itself.

    Group read is the service's own when root owns the file and its group is the one the
    service runs as: that is how a packaged install holds ``settings.yaml``, so the service can
    read it and cannot change it.  Any other group may have members of its own.

    Args:
        st (os.stat_result): the file's status
        service_gid (int): the group the service runs as

    Returns:
        bool: true if a group or everyone else can read it
    """
    if st.st_mode & stat.S_IROTH:
        return True
    if not st.st_mode & stat.S_IRGRP:
        return False
    return not (st.st_uid == 0 and st.st_gid == service_gid)


def _enforce_settings_file_permissions(settings_path, raw_settings) -> None:
    """Warn, and optionally refuse, on a world-readable settings file holding a secret.

    Warns always; refuses when enforce_permissions is true. Applies when settings_path is
    readable by anyone but its owner and the service (see :func:`readable_beyond_the_service`)
    and actually contains a real credential.

    Takes an explicit snapshot of the raw, pre-substitution settings dict as a
    parameter rather than depending on being called before
    apply_credential_substitution() (which mutates its input in place) - this is what
    makes the function genuinely callable independently/at any time, not just
    correct-by-accident from sitting earlier in one particular call sequence.
    Checking the raw on-disk content (not whatever ends up injected in-memory from
    the properly-protected /run/credentials/... tmpfs) matters because that
    substituted value would make a file that's actually clean (sentinel only) look
    like it contains a real secret, if this were ever run against the mutated dict.

    Args:
        settings_path (str): path to the settings file, used only for the log/error message
        raw_settings (dict): settings dict as parsed from YAML, before any substitution

    Raises:
        ConfigError: if the file is group/other readable, contains a real credential, and enforce_permissions is true
    """
    try:
        st = os.stat(settings_path)
    except OSError:
        return
    mode = st.st_mode
    if not readable_beyond_the_service(st, os.getegid()):
        return
    if not _contains_real_secret(raw_settings):
        return
    # Strict `is True` rather than truthiness: enforce_permissions gates a refusal to
    # start, so a mistakenly-quoted "false" string (truthy in Python, but clearly not
    # what the user meant) must not be treated as enforcement being enabled.
    enforce = raw_settings.get("enforce_permissions", False) is True
    advice = _restricting_advice(st, settings_path)
    logging.warning(
        "%s is readable by group/other (mode %s) and contains what looks like a real credential. "
        "Run '%s' to restrict access.%s",
        settings_path,
        oct(mode & 0o777),
        advice,
        " Refusing to start because enforce_permissions: true is set." if enforce else "",
    )
    if enforce:
        raise ConfigError(
            f"{settings_path} is group/other readable and contains a credential, and "
            f"enforce_permissions is true; refusing to start. Run: {advice}"
        )


def _restricting_advice(st, settings_path):
    """The command that restricts a settings file without locking the service out of it.

    ``chmod 600`` is right when the service runs as the file's owner.  When root owns it and
    the service does not run as root, as on a packaged install, it would leave the service
    unable to read its own settings, so the file is given to the service's group instead.

    Args:
        st (os.stat_result): the file's status
        settings_path (str): the file, for the command

    Returns:
        str: a shell command to run
    """
    if st.st_uid == 0 and os.geteuid() != 0:
        try:
            group = grp.getgrgid(os.getegid()).gr_name
        except KeyError:
            group = str(os.getegid())
        return f"chown root:{group} {settings_path} && chmod 640 {settings_path}"
    return f"chmod 600 {settings_path}"


def _clear_unsubstituted_credential_sentinels(settings):
    """Blank any credential field still holding the sentinel text after substitution ran.

    That state means settings.yaml was migrated to systemd-creds but the matching
    credential file was not found - drop-in removed, service run outside systemd, and so
    on. Left unhandled, a non-empty sentinel string
    passes validate_settings()'s existing truthiness checks, and the daemon starts
    "successfully" then fails auth forever as a retried SourceConnectionError instead
    of failing fast as the ConfigError it actually is - this reuses
    validate_settings()'s existing required-field logic for free, for every
    credential field except influx-token (raised directly instead - see below).

    Args:
        settings (dict): settings dict, mutated in place and returned

    Returns:
        dict: the same dict

    Raises:
        ConfigError: if influx-token specifically is still a sentinel - see the note below on why this one field can't
            just be blanked like the others
    """
    # Slot credentials included for the same reason as the static ones: a hue.user3 left
    # holding sentinel text with no credential behind it would otherwise pass validation's
    # truthiness checks and then fail authentication forever.
    for name in [*CREDENTIAL_FIELDS, *slot_credential_names(settings)]:
        top_key, field = known_credential_field(name)
        block = settings.get(top_key)
        if not isinstance(block, dict):
            continue
        value = block.get(field)
        if not (isinstance(value, str) and value.startswith(SENTINEL_PREFIX)):
            continue
        if name == "influx-token":
            # Blanking this one specifically (unlike every other credential field)
            # would corrupt a *different* check downstream: validate_settings()'s
            # is_v2 = bool(influx.get("token")) would then see an empty string and
            # misclassify a broken v2 config as v1 - producing a confusing
            # "<source>.db is required when using InfluxDB v1" error (or a bucket-
            # only source rejected) instead of the real problem, for a source that
            # was never using v1 at all. Raise directly here, before that
            # misclassification can happen, with a message that actually points at
            # the credential.
            raise ConfigError(
                "influx.token was migrated to systemd-creds but could not be loaded in "
                "this execution context (drop-in removed? not running under systemd?) - "
                "run 'johomu-set-credential --list' to check its status, or run "
                "this under the packaged systemd service."
            )
        block[field] = ""
    return settings


def settings_path_for(settings_file=None):
    """Return the file :func:`load_settings` reads for a given ``--settings`` value.

    Args:
        settings_file (str or None): as for :func:`load_settings`

    Returns:
        str: the absolute path; the ``.yml`` spelling where only that exists
    """
    base_dir = os.path.abspath(os.path.dirname(__file__) + "/..")
    settings_path = os.path.join(base_dir, settings_file or "settings.yaml")
    if not os.path.exists(settings_path) and settings_path.endswith(".yaml"):
        fallback_path = settings_path[:-5] + ".yml"
        if os.path.exists(fallback_path):
            settings_path = fallback_path
    return settings_path


def load_settings(settings_file=None, report=True, collectors=None):
    """Load settings from a YAML file and return as a dictionary.

    When the resolved path does not exist and ends with ``.yaml``, the function
    falls back to the ``.yml`` equivalent for backwards compatibility.

    Args:
        settings_file (str or None): path to the settings file (absolute, or relative to the project root); defaults to
            ``settings.yaml`` in the project root when omitted
        report (bool): whether to log a refusal at CRITICAL before raising it.  Startup needs
            that, since the service exits on it before its own logging is set up; a caller that
            carries on after a refusal, and reports it once itself, passes False
        collectors (dict or None): collector settings to use in place of ``collectors.yaml``,
            to check a change before it is written; None reads the file

    Returns:
        dict: parsed settings dictionary

    Raises:
        ConfigError: the file is missing, unparseable, or does not hold a non-empty mapping
    """
    settings_path = settings_path_for(settings_file)

    try:
        with open(settings_path, encoding="utf8") as f:
            settings = yaml.safe_load(f)

        if not isinstance(settings, dict) or not settings:
            if report:
                logging.critical("Invalid or empty configuration in %s. Please check %s.", settings_path, settings_path)
            raise ConfigError(f"Invalid or empty configuration in {settings_path}")

        raw_settings_snapshot = copy.deepcopy(settings)
        _enforce_settings_file_permissions(settings_path, raw_settings_snapshot)
        settings = _with_collector_settings(settings, settings_path, settings_file, report, collectors)
        settings = apply_credential_substitution(settings)
        settings = _clear_unsubstituted_credential_sentinels(settings)

        validate_settings(settings, settings_path=settings_path, report=report)
        return settings
    except FileNotFoundError:
        if report:
            logging.critical(
                "%s not found. Make sure you copy example_settings.yaml to %s and edit it.",
                settings_path,
                settings_path,
            )
        raise ConfigError(f"{settings_path} not found") from None
    except yaml.YAMLError as e:
        if report:
            logging.critical("Error in %s - %s", settings_path, e)
        raise ConfigError(f"Error in {settings_path} - {render_external(e)}") from e


def _with_collector_settings(settings, settings_path, settings_file, report=True, collectors=None):  # noqa: DOC503
    """Return the fixed settings combined with the collector settings beside them.

    The collector settings live in their own file in the state directory, which the service can
    write and ``/etc`` is not; see :mod:`johomu.settings_split`.  A missing file means no
    collector settings yet, which validates as "nothing configured" rather than failing, so a
    fresh install starts the same way it always has.

    Args:
        settings (dict): the parsed fixed settings
        settings_path (str): where they were read from, for messages
        settings_file (str or None): the settings path the process was started with, which
            anchors the state directory off systemd
        report (bool): whether to log a refusal before raising it; see :func:`load_settings`
        collectors (dict or None): collector settings to use in place of the file

    Returns:
        dict: the merged settings

    Raises:
        ConfigError: the collector file is unparseable or not a mapping, or either file holds a
            setting that belongs in the other
    """
    collectors_file = collectors_path(resolve_state_dir(settings_file))
    if collectors is None:
        collectors = read_collectors_file(collectors_file, report)
    if collectors is None:
        collectors = {}
    if not isinstance(collectors, dict):
        raise _refused(f"{collectors_file} must hold a mapping of settings (got {type(collectors).__name__})", report)
    errors = []
    in_fixed = misplaced(settings, FIXED)
    if in_fixed:
        errors.append(
            f"{settings_path} holds collector settings, which belong in {collectors_file}: {render_values(in_fixed)}"
        )
    in_collector = misplaced(collectors, COLLECTOR)
    if in_collector:
        errors.append(
            f"{collectors_file} holds fixed settings, which belong in {settings_path}: {render_values(in_collector)}"
        )
    if errors:
        raise _refused(
            "; ".join(errors) + '.  See the README\'s "Settings files" section for which settings go where.', report
        )
    return merge(settings, collectors)


def read_collectors_file(collectors_file, report=True):  # noqa: DOC503
    """Return the parsed collector settings file, or None where there is none yet.

    Args:
        collectors_file (str): its path
        report (bool): whether to log a refusal before raising it; see :func:`load_settings`

    Returns:
        object: what the file holds, or None

    Raises:
        ConfigError: the file is unparseable or cannot be read
    """
    try:
        with open(collectors_file, encoding="utf8") as f:
            return yaml.safe_load(f)
    except FileNotFoundError:
        return None
    except yaml.YAMLError as e:
        raise _refused(f"Error in {collectors_file} - {render_external(e)}", report) from e
    except OSError as e:
        # Most often a hand run by a user who cannot enter the service's state directory.
        raise _refused(
            f"could not read the collector settings in {collectors_file}: {render_external(e)}.  "
            "Run it as root or as the service's user, or name another directory with --state-dir",
            report,
        ) from e


def _refused(message, report=True):
    """Log a refusal of the collector settings and return the error to raise.

    Logged as well as raised, as every other refusal in :func:`load_settings` is: the service
    exits on it before its own logging is set up, and without this line the journal of a unit
    that will not start says nothing at all.

    Args:
        message (str): what is wrong, naming the file
        report (bool): whether to log it; see :func:`load_settings`

    Returns:
        ConfigError: the error to raise
    """
    if report:
        logging.critical("%s", message)
    return ConfigError(message)


#: The two things in a failure message that move while the failure does not: an object's
#: address in its repr, which a fresh connection object supplies anew on every attempt, and a
#: duration, which counts up for as long as the fault lasts. Each was enough on its own to
#: defeat the throttle entirely.
_MOVING = re.compile(
    r"0x[0-9a-fA-F]+|\b\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:Z|[+-]\d{2}:?\d{2})?|\b\d+(?:\.\d+)?s\b"
)

#: Seconds before a standing absence - a far end that publishes nothing for what was asked,
#: rather than one that failed - is said again while it lasts: often enough that its ending
#: is noticed, rarely enough that it does not fill the log.
STANDING_REPEAT_SECONDS = 24 * 3600


def without_moving_detail(rendered):
    """Return a message with the parts that change on their own flattened.

    **Addresses, durations and timestamps, and nothing else.** Two earlier attempts were both too broad.
    Using the exception's type collapsed every `RuleEvaluationError` for one control into a
    single problem. Normalising every digit then collapsed an HTTP 404 into an HTTP 500, and
    two different numeric rule failures into each other - breaking the same promise from the
    other direction, because there the number *is* the reason.

    A duration, an address and an ISO 8601 timestamp are the ones that are reliably not
    reasons: "31s old" becoming "71s old" is one fault reported twice, as is "no rates from
    08:00" becoming "no rates from 08:30", while 404 becoming 500 is two faults. A status code
    is not followed by a unit, which is what keeps them apart.

    Args:
        rendered (str): the message as it will be logged

    Returns:
        str: the same message with addresses, durations and timestamps replaced
    """

    def flattened(match):
        found = match.group()
        if found.startswith("0x"):
            return "0x#"
        return "#s" if found.endswith("s") else "<time>"

    return _MOVING.sub(flattened, rendered)


class RepeatingProblem:
    """Report a failure that recurs every cycle without saying it every cycle.

    A control cycles for as long as the service runs, so a fault that does not clear - a
    bridge that stays unreachable, an input whose source stopped publishing - produces the
    identical line every ``cycle_seconds`` for ever. At a one-minute cycle that is 1,440
    copies a day of a message that said everything it had to say the first time, and it
    buries whatever else the journal was going to tell you.

    The shape here is the one ``heartbeat_writer`` already uses in the control process: say
    it once, then stay quiet, and say something when it changes. Repeats are kept at DEBUG
    rather than dropped, so ``-v`` still shows every occurrence when somebody is actually
    watching, and the recovery line carries the count so the gap in the journal is explained
    rather than merely absent.

    Keyed, because one control has several inputs and two of them failing for different
    reasons are two problems: a shared key would report the first and hide the second.
    """

    def __init__(self, repeat_after=3600.0, clock=time.monotonic):
        """Prepare an empty record of what is currently failing.

        Args:
            repeat_after (float): seconds before an unchanged problem is reported again, so a
                fault lasting days leaves periodic evidence rather than one line in week-old
                logs
            clock (callable): the monotonic clock, injectable for tests
        """
        self._repeat_after = repeat_after
        self._clock = clock
        self._seen: dict = {}

    def report(self, key, level, message, *args, identity=None, repeat_after=None) -> None:
        """Log a problem, at ``level`` the first time and at DEBUG while it is unchanged.

        Args:
            key (object): what this problem is about - a control, an input, a device
            level (int): the level to use for a new or changed problem
            message (str): a %-style format string
            *args: its arguments, which also decide whether the problem has changed
            identity (object or None): what counts as *the same problem*, where the rendered
                message is not a fair test of that. The full message is still logged; only
                the comparison changes
            repeat_after (float or None): seconds before this problem, unchanged, is said
                again at ``level``; None for the instance's own
        """
        # The rendered message is the identity by default, so a failure whose *reason*
        # changes is reported again at full level: "unreachable" becoming "authentication
        # failed" is news, and a key alone would have swallowed it.
        #
        # **It is a fair test only where nothing in the message moves on its own**, and a
        # caller that interpolates an exception or a measurement usually breaks that without
        # meaning to. Two did: a staleness message carries the reading's age, which grows by
        # a cycle every cycle, and a urllib3 error's repr carries the object's address, which
        # is different on every attempt. Each rendered a string no previous one could equal,
        # so nothing was ever a repeat and a five-minute Hue outage logged an ERROR every
        # thirty seconds - the exact flood this class exists to stop, defeated silently and
        # with every test still passing. Those callers pass an identity naming the fault
        # rather than the numbers describing it.
        rendered = message % args if args else message
        same = without_moving_detail(rendered) if identity is None else identity
        now = self._clock()
        seen = self._seen.get(key)
        quiet_for = self._repeat_after if repeat_after is None else repeat_after
        if seen is not None and seen[0] == same and now - seen[1] < quiet_for:
            self._seen[key] = (same, seen[1], seen[2] + 1)
            logging.debug("%s (still, %s times)", rendered, seen[2] + 1)
            return
        if seen is not None and seen[0] == same:
            logging.log(level, "%s (still, after %s more)", rendered, seen[2])
        else:
            logging.log(level, "%s", rendered)
        self._seen[key] = (same, now, 1)

    def cleared(self, key, message, *args) -> None:
        """Note that a problem has stopped, where one was being reported.

        Silent where nothing was wrong, so an ordinary cycle says nothing.

        Args:
            key (object): what was failing
            message (str): a %-style format string for the recovery line
            *args: its arguments
        """
        seen = self._seen.pop(key, None)
        if seen is None:
            return
        logging.info("%s (after %s failure(s))", message % args if args else message, seen[2])


def close_session(session) -> None:
    """Close a handler's ``requests.Session``, swallowing any error.

    **In a leaf module rather than in the MCP layer**, which is where it used to live and
    where ``inputs.py`` could not reach it - that module deliberately does not import the MCP
    stack, so it closed its handler with a bare ``opened.close()`` inside a ``finally``. An
    exception there replaces whatever was propagating out of the ``try``, so a
    ``SourceConnectionError`` from a failed read would have been reported as whatever went
    wrong while tidying up after it.

    Args:
        session (requests.Session): the handler's session
    """
    try:
        session.close()
    except Exception:  # pragma: no cover - close() should not raise; cleanup must never mask a result
        logging.debug("Ignoring error closing a handler session", exc_info=True)
