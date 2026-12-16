"""Parent class for data handlers, and the InfluxDB write and read primitives.

``DataHandler`` is the base every collector subclasses. It owns the write side: line
protocol encoding, the write request, and the per-source buffering that keeps points
alive across an outage rather than dropping them. The polling that drives it lives in
johomu/cli.py's worker rather than here.

The module also owns reading back - the query builders, the live field and tag
discovery, and the identifier validation and quoting they rest on - so that code with
no interest in the MCP server can ask what is in the database without importing one.
The "Reading back" banner below says why that half lives here and what must never be
routed around.
"""

__author__ = "Gavin Lucas"
__copyright__ = "Copyright (C) 2025 Gavin Lucas"
__license__ = "MIT"

import re
import time
import logging
import warnings
import urllib3
import requests
from dataclasses import dataclass
from datetime import datetime, UTC
from johomu.exceptions import ConfigError, InternalError, SourceConnectionError, JohomuError, ToolParamError
from johomu.general import FORECAST_LEADS_KEY, load_settings, render_external


class InfluxWriteError(JohomuError):
    """Raised when a point cannot be written at all - a key or tag value containing a newline.

    Not for an outage: the writer (johomu/writer.py) takes those, and ``send_data()`` never
    raises for one. This is the caller's bug, raised where the caller can see it.
    """


# Getting a point into InfluxDB - the spool, the retries, the reporting - belongs to the writer.
# The rejection limit is named here too because collectors' tests and docs refer to it.
from johomu.writer import MAX_POINT_REJECTIONS, build_write_request, writer_for  # noqa: E402,F401


def _format_field_value(value):
    """Format a value as an InfluxDB line protocol field value.

    Booleans become ``true``/``false`` and strings are quoted with internal
    backslashes/quotes escaped. Numbers (including ints) are left as bare,
    unsuffixed values so they're always written as InfluxDB's float field
    type - deliberately not using the ``i`` integer suffix, since a field's
    type is fixed by its first write and existing databases already have
    these fields established as float.

    Args:
        value (bool, str, int or float): field value to format

    Returns:
        str: line protocol representation of the value
    """
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, str):
        escaped = value.replace("\\", "\\\\").replace('"', '\\"')
        return f'"{escaped}"'
    return str(value)


def escape_key_or_tag_value(value):
    r"""Escape a value for use as an InfluxDB line protocol key or tag value.

    Per the line protocol spec, commas, equals signs and spaces must be
    backslash-escaped in measurement/tag/field keys and tag values (field
    *values* follow different quoting rules, handled by _format_field_value).

    **A newline cannot be escaped** - the line protocol has no escape for one, because a
    newline is what separates points. A tag value containing one therefore terminates the
    point early and turns the remainder into a *second* point, which reached InfluxDB as
    data the operator never configured. Demonstrated with a Hue host or MyEnergi label of
    ``"Garage\nmyenergi,device=Injected fake=1"``.

    So this refuses rather than escapes. Callers should reject such a value at the
    configuration boundary, where the error can name the settings key at fault - this is the
    backstop that makes it impossible to reach a write by any route, present and future.

    Args:
        value (str): key or tag value to escape

    Returns:
        str: escaped line protocol representation

    Raises:
        InfluxWriteError: the value contains a character that cannot appear in a tag
    """
    value = str(value)
    if any(char in value for char in "\n\r"):
        raise InfluxWriteError(
            f"a line protocol key or tag value cannot contain a newline (got {value!r}); "
            f"it would split the point in two"
        )
    return value.replace("\\", "\\\\").replace(",", "\\,").replace("=", "\\=").replace(" ", "\\ ")


#: The shape of a forecast field key, ``<field>_forecast_<hours>h``. Read with ``fullmatch``.
FORECAST_FIELD_RE = re.compile(r"(?P<field>.+)_forecast_(?P<hours>[1-9][0-9]*)h")


def forecast_field_name(field, lead_hours):
    """Return the field key a forecast of ``field`` made ``lead_hours`` ahead is written under.

    One place builds it so the collectors, the MCP read layer's descriptions and the controls
    guard cannot disagree about the shape.

    Args:
        field (str): the field the forecast is of, such as ``temperature_2m``
        lead_hours (int): how far ahead the forecast was made, in whole hours

    Returns:
        str: the forecast field key, such as ``temperature_2m_forecast_3h``
    """
    return f"{field}_forecast_{lead_hours}h"


def rfc3339(seconds):
    """Format unix seconds as the RFC3339 UTC time InfluxQL takes as a string literal.

    Args:
        seconds (float): unix seconds

    Returns:
        str: such as ``2026-12-02T11:00:00Z``, to the whole second
    """
    return datetime.fromtimestamp(seconds, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def forecast_field_parts(handler, field):
    """Return what a forecast field is a forecast of, and how far ahead, or None.

    The one test of whether a control input names a forecast, shared by the validator and
    the read so they cannot disagree. A field is a forecast only where its source forecasts at
    lead times *and* the name has the forecast shape: a live field that happened to end in
    ``_forecast_3h`` on a source with no such forecasts is just a field. A source that stores
    only values it publishes ahead (``PUBLISHED_FIELDS``) has a forecast measurement but no
    lead times, so the shape means nothing there either.

    Args:
        handler (DataHandler or type): the source's handler, or its class
        field (object): the field name from the control document

    Returns:
        tuple or None: ``(base field, lead hours)``, or None where it is not a forecast
    """
    if getattr(handler, "FORECAST_MAX_LEAD_HOURS", None) is None or not isinstance(field, str):
        return None
    match = FORECAST_FIELD_RE.fullmatch(field)
    if match is None:
        return None
    return match.group("field"), int(match.group("hours"))


def forecast_slots(slot_times, now, lead_hours):
    """Choose, for each lead time, the forecast slot its value is stamped at.

    The slot for lead ``L`` is the first one starting at or after ``now + L`` hours. Each
    fetch therefore rewrites a slot only while it is still at least ``L`` hours away, so
    once a slot is in the past it holds the last forecast made at least ``L`` hours before
    it - which is what comparing a forecast with what happened needs. A slot that is merely
    the latest issued would end up holding a forecast made minutes ahead.

    Args:
        slot_times (list): the start of each forecast slot, in epoch seconds, ascending
        now (float): the current time, in epoch seconds
        lead_hours (list): the configured lead times, in hours

    Returns:
        dict: lead time to the chosen slot's start, omitting a lead time the forecast does not
            reach
    """
    chosen = {}
    for lead in lead_hours:
        target = now + lead * 3600
        slot = next((start for start in slot_times if start >= target), None)
        if slot is not None:
            chosen[lead] = slot
    return chosen


@dataclass(frozen=True)
class SideMeasurement:
    """A measurement a source writes beside its live one that is neither its reading nor a forecast.

    Declared by a source class in ``SIDE_MEASUREMENTS``, switched on by a boolean key of its own in
    the source's section, and written by ``get_side_points()``. Each is read over MCP as a
    read-only source, ``<source>_<key>``, and the fields in ``inputs`` can be named by a control
    input as fields of the source itself.

    Attributes:
        key (str): its short name; MCP offers it as ``<source>_<key>``
        header (str): the line-protocol header its points are written under
        setting (str): the boolean key in the source's section that switches it on
        description (str): what it holds, for an MCP client
        fields (dict): field key -> metadata, as ``MCP_FIELD_METADATA``
        inputs (tuple): the fields a control input may name. Empty where its series cannot be
            read as one, as a measurement keeping every revision under a tag cannot
        ahead_hours (int or None): set where values are stamped at the time they apply and every
            collection writes them from the current half-hour to this many hours ahead. A
            control reads the value for now as the newest point at or before now, and judges its
            age by how far the newest point falls short of this horizon, because the point for
            now was written ahead and its own timestamp says nothing about when. A plan reads it
            ahead as it reads published values
        future (bool): whether its newest points can be in the future, so the MCP current-state
            read refuses it
        max_age (int or None): how old, in seconds, an input's reading of it may be where the
            input names none, in place of the source's ``DEFAULT_MAX_AGE``
    """

    key: str
    header: str
    setting: str
    description: str
    fields: dict
    inputs: tuple = ()
    ahead_hours: "int | None" = None
    future: bool = False
    max_age: "int | None" = None

    @property
    def measurement(self):
        """Return the measurement its points are written to.

        Returns:
            str: the header's measurement name
        """
        return self.header.split(",", 1)[0]


def worker_label(source, instance=None):
    """Format a worker's identity for log messages: ``source`` or ``source@instance``.

    Display only - never parsed, never a dict key (that is ``DataHandler.worker_key``),
    and never an emitted tag value. Lives at module level as well as on the handler
    because the supervisor in ``johomu/cli.py`` must label a worker before its handler
    has been constructed - two separate formatters would eventually disagree.

    Tests ``is not None`` rather than truthiness on purpose: only ``None`` means
    "single-target source, no instance". A blank-but-present instance is a
    misconfiguration, and rendering it as a bare source name would both hide that and
    disagree with ``worker_key``, which keeps the value verbatim - so the label shows it
    (as ``source@``) instead of silently swallowing it.

    An instance equal to the source name collapses to the bare source, because that is what
    a MyEnergi device's label defaults to on a legacy single-device install: without this
    every log line for such an install would read ``zappi@zappi``, changing the output an
    operator greps for no reason. ``worker_key`` is unaffected and keeps the instance, since
    it is an identity rather than a label.

    Args:
        source (str): source name
        instance (str or None): the worker's instance, or None for a single-target source

    Returns:
        str: this handler's label for log output
    """
    if instance is None or instance == source:
        return f"{source}"
    return f"{source}@{instance}"


class DataHandler:
    """Class to send data to InfluxDB.

    The base every collector subclasses. Each attribute below is a default a subclass
    overrides only where it differs; the comment beside each declaration says why it exists,
    and these entries say what it means and what the default is.

    Attributes:
        STREAMING (bool): False - whether this source is event-driven over a held-open
            connection rather than polled on a timer. A property of the transport.
        MCP_MEASUREMENT (str or None): None, meaning the measurement is the source's own
            name. Set where they differ, or where sources share one measurement.
        MCP_TAG_FILTERS (dict): empty - tag key/value filters that pick this source out of a
            measurement several sources write to.
        MCP_FIELD_METADATA (dict): empty - per-field unit, coded values, aggregation kind and
            description for the read tools. See the comment below for the accepted keys.
        MCP_DESCRIPTION (str): empty - the one-line description this source advertises to an
            MCP client.
        MCP_LIVE_STATE (bool): True - whether a current-state read may call ``get_data()``
            live. False where a live read is expensive or no fresher than InfluxDB.
        MCP_LATEST_POINTS (int): 1 - how many of the newest recorded points a current-state read
            looks through for each field, where MCP_LIVE_STATE is False. More than one only
            where fields are stamped at times of their own, so the newest point can lack some.
        MINIMUM_INTERVAL (int or None): None on the base - the shortest interval, in
            seconds, at which anything may go live to this source. Every shipped source
            names one; None falls back to the operator's collection ``interval``.
        DEFAULT_MAX_AGE (int or None): None on the base - how long a reading stays worth
            acting on, and the default for a control input that declares no ``max_age``.
            Not derived from MINIMUM_INTERVAL: how often a source may be asked and how
            long its answer stays true are unrelated.
        MCP_WRITABLE (bool): False - whether this source offers a write action at all. The
            operator still has to opt in per source; see ``mcp_write_enabled()``.
        MCP_ACTUATES_DEVICES (bool): False - whether this source can switch a named device
            on and off, which is narrower than ``MCP_WRITABLE`` and is what a control's
            devices section requires.
        MCP_DEVICE_PARAMETERS (tuple): empty - the continuous settings a control may drive on
            this source's devices, by the keyword ``mcp_set_device_state`` takes for each.
            Empty means on/off only. Whether a *particular* device has one is a question for
            the far end and stays there; this is what the source understands at all, which is
            what ``--check-config`` can answer without touching a bridge.
        MCP_INSTANCE_TAG (str or None): None for a single-target source - the tag naming which
            instance produced a point, where one source has several.
        MCP_LIVE_STATE_COVERS_ALL_INSTANCES (bool): False - whether one live read returns every
            instance, rather than needing one read per instance.
        FORECAST_MAX_LEAD_HOURS (int or None): None - how far ahead this source can forecast,
            in hours, and so the longest lead ``forecast_hours`` accepts. None means no
            forecast, and the setting is refused.
        FORECAST_HEADER (str or None): None - the line-protocol header forecast points are
            written under, a measurement of their own.
        FORECAST_UNITS (dict): empty - units for forecast base names that are not live fields.
        FORECAST_OF (dict): empty - live field to the name its forecast is stored under, where
            they differ, so a plan reading the live field ahead takes that forecast.
        PUBLISHED_FIELDS (tuple): empty - live fields whose values ahead the far end publishes
            as fact rather than forecasts, stored under their live names in the forecast
            measurement. Needs ``FORECAST_HEADER``.
        PUBLISHED_SETTING (str or None): None - the boolean key in the source's section that
            switches collecting ``PUBLISHED_FIELDS`` on.
        SIDE_MEASUREMENTS (tuple): empty - the ``SideMeasurement`` s this source can write beside
            its live measurement, each switched on by a setting of its own.
        MCP_FORECAST (bool): False - whether this source holds forecasts stamped at the time
            they are for. True only on the MCP layer's read-only forecast sources.
        MCP_FORECAST_KIND (str): "forecasts, stamped at the time they are for" - what such a
            source holds, for the refusal of its current state.
        MCP_FORECAST_BESIDE (str): "the live source" - what to compare it with, for the same.
    """

    # Whether this source is event-driven over a held-open connection rather than
    # polled on a timer. False for every HTTP/API source (they have no persistent
    # connection to hold); set True by MqttDataHandler, whose broker subscription
    # lets it write a point the instant a message arrives. johomu/cli.py's worker
    # branches on this: a streaming source runs its blocking stream loop
    # (stream_source_data) instead of the poll-then-sleep cycle. A property of the
    # transport, not a config option.
    STREAMING = False

    # --- MCP read schema (domain knowledge for the read-query tool) ---
    # The InfluxDB measurement this source writes to; None means "same as the
    # source name" (true for most sources - hue, speedtest, octopus, ...).
    # Overridden where they differ (openmeteo -> weather) or where several
    # sources share one measurement distinguished by a tag (the myenergi trio).
    MCP_MEASUREMENT: "str | None" = None
    # Tag key/value filters that disambiguate this source within a shared
    # measurement (e.g. {"device": "zappi"}); empty for a source that owns its
    # measurement outright.
    MCP_TAG_FILTERS: dict = {}
    # Field annotation for the read tools: maps a field key - or a _-delimited
    # suffix, which matches the device-prefixed keys Nuki wrote before 5.3 and no
    # collector writes today - to any of:
    #   "unit"        display unit, e.g. "W", "kWh", "°C". Omitted where a field
    #                 genuinely has none (a flag, a text label, a status code).
    #   "codes"       {int: str} meanings for a numeric-coded field, so a state
    #                 reads back as its label rather than a bare number; {str: str}
    #                 for a field written as a text code, such as the zappi's pst.
    #   "kind"        how the value may be aggregated - one of mcp_read's
    #                 FIELD_KINDS ("gauge"/"interval"/"counter"/"state"). The one
    #                 that is not derivable from the value: nothing else
    #                 distinguishes a cumulative total, whose mean is a
    #                 plausible-looking number that means nothing, from an
    #                 instantaneous reading.
    #   "description" what the field is, *only* where its name, unit and coded
    #                 values do not already say. One that restates the name costs
    #                 context on every detailed call and conveys nothing, so a
    #                 self-describing field (openmeteo's temperature_2m,
    #                 speedtest's download) deliberately has none.
    # Every declared entry carries at least one of unit/codes/description, and a
    # kind; tests/test_field_metadata.py enforces both, and that the units and
    # coded values agree with UNITS.md. Kept here rather than in a parallel schema
    # so the read tools, the generated reference and the resources cannot drift.
    MCP_FIELD_METADATA: dict = {}
    # A short human description of what this source reports, surfaced by the MCP
    # read tools/resources (list_sources, the documentation tool, the per-source
    # resources) so the model knows what a source *is*, not just its name. Empty
    # on the base; every concrete source sets it.
    MCP_DESCRIPTION = ""
    # Whether the MCP current-state read may call this source's get_data() live
    # (a cheap API/MQTT read for most sources). False where a live read is
    # expensive or pointless: Speedtest (get_data() runs a full download/upload)
    # and Octopus (data is ~24 h delayed, so the API is no fresher than InfluxDB)
    # - for those, current-state reads the latest recorded point from InfluxDB
    # instead of ever calling get_data().
    MCP_LIVE_STATE = True
    # How many of the newest recorded points a current-state read looks through for each field,
    # where MCP_LIVE_STATE is False. One, because a source normally writes every field in one
    # point and a field missing from the newest is no longer reported; raised by a source whose
    # fields arrive at times of their own.
    MCP_LATEST_POINTS = 1
    # The shortest interval, in seconds, at which anything may go live to this source -
    # the bound a control loop honours when its input is stale. It belongs to the source
    # rather than to the operator's collection cadence, because it describes what the far
    # end tolerates: an operator polling Open-Meteo every six hours has said nothing about
    # how often the API may be asked. An operator can still override it per source in
    # settings.yaml, and None means fall back to that source's `interval`, which is a safe
    # answer rather than a good one - every shipped source names a number, and
    # tests/test_repo_hygiene.py::test_every_source_declares_a_minimum_interval says so.
    MINIMUM_INTERVAL: "int | None" = None
    # How long a reading from this source stays worth acting on, in seconds - the default a
    # control input takes when it declares no max_age of its own, and the age past which a
    # control stops acting and applies its safe state.
    #
    # Deliberately NOT derived from MINIMUM_INTERVAL, which answers a different question.
    # That one is how often the far end may be asked; this is how long what it said stays
    # true, and the two are unrelated. Nuki may be asked as often as you like (0) and its
    # state stays true for hours; Octopus must not be asked often and its data is a day
    # behind by nature, so any bound derived from a rate limit would fail-safe for ever.
    DEFAULT_MAX_AGE: "int | None" = None
    # Whether this source implements a write/control path the MCP server can
    # expose. A subclass with MCP_WRITABLE = True provides its own vendor write
    # method(s) - the shape is per source, e.g. Hue's mcp_set_device_state()/
    # mcp_list_writable_devices() or Speedtest's mcp_trigger_run() - and is wired
    # to its own bespoke tool(s) by a per-source registrar in
    # _WRITE_TOOL_REGISTRARS (johomu/mcp_write.py). Even for a writable source,
    # the write tools are only registered when the operator also opts in per
    # source via `<source>.mcp_read_write: true` - see mcp_write_enabled(). A
    # disabled capability isn't registered at all (least privilege), never
    # registered-and-refusing.
    MCP_WRITABLE = False
    # Whether this source can switch a named device on and off - which is a narrower
    # claim than MCP_WRITABLE above, and the distinction is load-bearing. MCP_WRITABLE
    # says only that *some* write path exists, and the shapes differ per source:
    # Speedtest's is mcp_trigger_run(), which cannot actuate anything. A control's
    # devices section needs this one, and testing MCP_WRITABLE instead let a control
    # naming Speedtest as a device source past the check and into an AttributeError.
    # tests/test_repo_hygiene.py fails any source declaring this without the method.
    MCP_ACTUATES_DEVICES = False
    MCP_DEVICE_PARAMETERS: tuple = ()
    # The tag key that distinguishes *producers* within this source's measurement,
    # or None when the measurement has only one. This is the tag as an **axis** -
    # something to enumerate and scope by - as opposed to MCP_TAG_FILTERS above,
    # which pins a tag to one constant value. The distinction is the whole point:
    # Speedtest deliberately tags every point with the collecting host, and Grafana
    # separates them, but the MCP read tools used to flatten every host into one
    # unlabelled series - so a two-host install got answers that silently mixed
    # them. Naming the axis is what lets a read enumerate it, scope to one value,
    # and report per value.
    #
    # It is deliberately per source rather than one global "collector" tag: the axis
    # means different things (Speedtest's collecting host, a Hue bridge, a Nuki
    # lock, a MyEnergi device), and most sources genuinely have only one producer.
    MCP_INSTANCE_TAG: "str | None" = None
    # Whether one live get_data() covers *every* producer of this source, or only the one
    # this handler serves. Three shapes exist and they are genuinely different: Speedtest
    # reads live but can only speak for the local host; Hue reads live per bridge, each
    # bridge having its own handler; Nuki reads every lock over one MQTT subscription, so a
    # single handler's live read covers them all. Only the third can report per instance
    # from a live read, which is what this distinguishes.
    MCP_LIVE_STATE_COVERS_ALL_INSTANCES = False
    # How many hours ahead this source can forecast, and so the largest lead time its
    # `forecast_hours` setting accepts. None means the source has no forecast to collect,
    # and the setting is refused for it. Set on the sources whose far end publishes one.
    FORECAST_MAX_LEAD_HOURS: "int | None" = None
    # The line-protocol header forecast points are written under: a measurement of their own,
    # never the live one. A forecast is stamped at the time it is *for*, which is in the
    # future when it is written, and the read paths that take a measurement's newest point -
    # current state, the data range - would otherwise report a forecast as the present.
    FORECAST_HEADER: "str | None" = None
    # Units for forecast fields whose base name is not a live field with a unit of its own -
    # carbon intensity forecasts "intensity", which the live measurement splits into
    # intensity_actual and intensity_forecast. A base name that is a live field takes that
    # field's unit from MCP_FIELD_METADATA instead.
    FORECAST_UNITS: dict = {}
    # Live field -> the name its forecast is stored under, where they differ. A control input on
    # the live field takes that forecast at future steps of a plan.
    FORECAST_OF: dict = {}
    # Live fields whose values ahead the far end publishes rather than forecasts - a tariff's
    # unit rates. Not lead-time forecasts: a published value is the same however far ahead it
    # was read, so it is stored once, under the live field's own name, in FORECAST_HEADER's
    # measurement, and a revision overwrites it. A control input on the live field takes it at
    # future steps of a plan.
    PUBLISHED_FIELDS: tuple = ()
    # The boolean key in the source's section that switches PUBLISHED_FIELDS on. Off when absent.
    PUBLISHED_SETTING: "str | None" = None
    # Measurements written beside the live one that are neither the reading nor a forecast of
    # it, each switched on by its own key: Octopus's dispatches. See SideMeasurement.
    SIDE_MEASUREMENTS: tuple = ()
    # Whether this source holds forecasts, stamped at the time they are for. True only on the
    # MCP layer's read-only forecast sources: their newest point is in the future, so the
    # current-state read refuses them rather than reporting a forecast as the present.
    MCP_FORECAST = False
    MCP_FORECAST_KIND = "forecasts, stamped at the time they are for"
    MCP_FORECAST_BESIDE = "the live source"

    @classmethod
    def settings_problems(cls, source, source_settings):
        """Return problems with settings only this source understands.

        Called by ``validate_settings()`` for each enabled source, after the checks every
        source shares, so ``--check-config`` reports a key the source would misread rather
        than the collector meeting it at its first collection. The base has none.

        Args:
            source (str): the source name, for the message
            source_settings (dict): the source's settings section

        Returns:
            list: error strings, empty when the section is usable
        """
        return []

    @classmethod
    def forecast_fields_for(cls, source_settings):
        """Return the fields this source forecasts, by the base name each forecast field extends.

        A class method taking the section, so the MCP layer can describe a source's forecast
        fields without building a collector. The base has no forecast and returns an empty
        list.

        Args:
            source_settings (dict): the source's settings section

        Returns:
            list: field names, each written as ``<field>_forecast_<hours>h`` per lead time
        """
        return []

    @classmethod
    def forecast_lead_hours_for(cls, source_settings):
        """Return the configured forecast lead times, in hours, or an empty list when off.

        Validated by ``validate_settings()`` before any handler exists, so this only reads.

        Args:
            source_settings (dict): the source's settings section

        Returns:
            list: the lead times in hours, ascending; empty when forecasting is not switched on
        """
        if cls.FORECAST_MAX_LEAD_HOURS is None:
            return []
        return sorted(source_settings.get(FORECAST_LEADS_KEY) or [])

    @classmethod
    def published_fields_for(cls, source_settings):
        """Return the fields whose published values ahead this installation collects.

        ``PUBLISHED_FIELDS`` where ``PUBLISHED_SETTING`` is ``True`` in the section, tested with
        ``is True`` as ``mcp_read_write`` is; otherwise empty. A class method for the same reason
        as ``forecast_fields_for()``.

        Args:
            source_settings (dict): the source's settings section

        Returns:
            list: field names, each stored under its own name in the forecast measurement
        """
        if cls.PUBLISHED_SETTING is None or not isinstance(source_settings, dict):
            return []
        return list(cls.PUBLISHED_FIELDS) if source_settings.get(cls.PUBLISHED_SETTING) is True else []

    @classmethod
    def side_measurements_for(cls, source_settings):
        """Return the side measurements this installation collects for this source.

        Each one whose setting is ``True`` in the section, tested with ``is True`` as
        ``published_fields_for()`` tests its own.

        Args:
            source_settings (dict): the source's settings section

        Returns:
            list: ``SideMeasurement`` s, in the order the class declares them
        """
        if not isinstance(source_settings, dict):
            return []
        return [side for side in cls.SIDE_MEASUREMENTS if source_settings.get(side.setting) is True]

    @classmethod
    def side_input_of(cls, field, source_settings=None):
        """Return the side measurement a control input's field is read from, or None.

        The one answer to "which side measurement holds this input", shared by the reads, the
        planner and validation so they cannot disagree.

        Args:
            field (object): the field name from the control document
            source_settings (dict or None): the source's settings section, to find only one that
                is switched on; None to find it whether or not it is

        Returns:
            SideMeasurement or None: the one whose ``inputs`` name the field
        """
        if not isinstance(field, str):
            return None
        sides = cls.SIDE_MEASUREMENTS if source_settings is None else cls.side_measurements_for(source_settings)
        return next((side for side in sides if field in side.inputs), None)

    @classmethod
    def collects_ahead_for(cls, source_settings):
        """Return whether this installation stores anything ahead for this source.

        True where lead-time forecasts or published values are switched on: what decides
        whether the source's forecast measurement is offered for reading at all.

        Args:
            source_settings (dict): the source's settings section

        Returns:
            bool: whether forecasts or published values are collected
        """
        if cls.FORECAST_HEADER is None or not isinstance(source_settings, dict):
            return False
        return bool(cls.forecast_lead_hours_for(source_settings) or cls.published_fields_for(source_settings))

    def forecast_fields(self):
        """Return the fields this handler's source forecasts. See ``forecast_fields_for()``.

        Returns:
            list: field names
        """
        return self.forecast_fields_for(self.source_settings)

    def forecast_lead_hours(self):
        """Return this handler's forecast lead times. See ``forecast_lead_hours_for()``.

        Returns:
            list: the lead times in hours, ascending; empty when forecasting is off
        """
        return self.forecast_lead_hours_for(self.source_settings)

    def get_forecast(self):  # noqa: DOC502
        """Fetch this source's forecast for its configured lead times, or its published values ahead.

        Separate from ``get_data()`` on purpose. ``get_data()`` is also what a control's live
        input read and the MCP current-state read call, and neither wants a second request to
        the far end; and a forecast that cannot be fetched must not cost the collector its
        current reading. The collection loop calls this after the reading is written, and
        logs a failure here without counting it against the source.

        The base has no forecast and returns an empty list.

        Returns:
            list: ``(timestamp, {field: value})`` pairs, each stamped at the time the forecast
                or published value is for. Empty when the source has none or neither is
                switched on.

        Raises:
            SourceConnectionError: the forecast could not be fetched or was not understood
        """
        return []

    def get_side_points(self):  # noqa: DOC502
        """Fetch the points this source writes to its side measurements that are switched on.

        Separate from ``get_data()`` and ``get_forecast()`` for the same reasons the forecast
        is: the live reads must not pay for it, and its failure must not cost the reading. A
        source whose side measurements come from separate requests reports a failed one itself,
        once per outage, and returns what the others gave, so one failing cannot lose another's
        points. The base has none and returns an empty list.

        Returns:
            list: ``(header, timestamp, {field: value})`` triples, each header one of
                ``SIDE_MEASUREMENTS``. Empty when none is switched on.

        Raises:
            SourceConnectionError: nothing could be fetched at all, for the collection loop to
                report once per outage
        """
        return []

    def mcp_tag_filters(self):
        """Return the tag filters that scope this handler's reads.

        The class's static ``MCP_TAG_FILTERS`` by default (never model input). A subclass
        with instances overrides this to add a per-instance tag, so a read can be scoped to
        one target instead of merging them - Hue adds its bridge's ``host``, matching the
        tag its own writes carry.

        A method rather than the bare class attribute because the answer depends on *which*
        instance this handler serves, which a class attribute cannot express.

        Returns:
            dict: tag key/value filters for this handler's reads
        """
        return dict(self.MCP_TAG_FILTERS)

    def mcp_field_metadata(self):
        """Return this source's field metadata, keyed by field key.

        The declared ``MCP_FIELD_METADATA`` for every source but one. It is a method
        rather than a bare attribute read so a source whose field keys cannot be
        tabulated in advance can resolve them per install - Hue's are the operator's
        own device names, so no static table can cover them.

        **An override must be best-effort and must never raise.** Callers treat metadata
        as an annotation: a field with none is listed with no unit, which is a smaller
        failure than a schema call that errors. Hue's override therefore degrades to the
        static table if its lookup fails.

        Called by the read layer's schema path (``build_schema``), not by
        ``build_documentation`` - the generated reference promises to need no InfluxDB
        round trip, so it keeps reading the class attribute directly and a source with
        only per-install metadata is simply absent from it.

        Returns:
            dict: {field key: {"unit"/"codes"/"kind"/"description"}}
        """
        return dict(self.MCP_FIELD_METADATA)

    def heartbeat_tags(self):
        """Return extra tags for this handler's ``collector_status`` heartbeat.

        The heartbeat must be distinguishable per *writer*, or several writers overwrite
        one another's ok/consecutive_failures at second precision and a dead one is
        invisible - which is exactly what happened with two Speedtest hosts sharing
        ``collector_status,source=speedtest``.

        The base answer covers an instanced source, tagging its own instance (a Hue
        bridge). A source whose producers are separate *processes* rather than separate
        targets has ``instance`` None and overrides this instead - see Speedtest, which
        tags the collecting machine. Either way the tag has to match what the source's own
        data carries, or the health series and the measurement disagree about who wrote
        what.

        Returns:
            dict: extra tag key/value pairs, empty for a single-writer source
        """
        if self.instance is not None:
            return {"host": self.instance}
        return {}

    def mcp_write_enabled(self):
        """Return True only when this source is writable and the operator has opted in.

        Opting in means ``<source>.mcp_read_write: true``, tested with a strict ``is
        True`` so a stray truthy string like ``"true"`` does not silently enable device
        control. The default is off - writes are opt-in per source.

        Returns:
            bool: True when this source is writable and the operator has opted in
        """
        return self.MCP_WRITABLE and self.source_settings.get("mcp_read_write", False) is True

    def __init__(self, source=None, settings_file=None, instance=None):
        """Build a handler for one source, and optionally one instance of it.

        Args:
            source (str or None): The source name, or None for the base handler.
            settings_file (str or None): Path to settings.yaml, or None for the default location.
            instance (str or None): Which instance of the source this serves, where a source can have
                more than one - a Hue bridge host, say. None for a single-target source.

        Raises:
            ConfigError: ``source`` names no section in the loaded settings
        """
        self.settings = load_settings(settings_file)
        # Kept for the writer, which a process's first write creates and which finds its
        # state directory from the settings path.
        self.settings_file = settings_file
        self.source = source
        # Which instance of the source this handler serves, for a source that can have
        # more than one target behind a single settings block (currently only Hue, whose
        # instance is a bridge host). None for every single-target source, which keeps
        # their worker_key/worker_label - and therefore their spooled points, heartbeat and
        # log output - exactly as they were before instances existed. Deliberately
        # separate from self.source rather than folded into it: self.source is also the
        # settings-block key, the get_class() lookup name, the heartbeat's `source` tag
        # and the MCP measurement fallback, none of which vary per instance.
        self.instance = instance
        self.influx_header: str | None = None
        self.data: dict | None = None
        self.timestamp: int | None = None
        self.session = requests.Session()

        if self.source and self.source in self.settings:
            self.source_settings = self.settings[self.source]
        else:
            raise ConfigError(f"Source {self.source} not found in settings")

    @property
    def worker_key(self):
        """Identity of the worker this handler belongs to, as ``(source, instance)``.

        Used to key anything that is per *worker* rather than per source: the write
        buffer here, and the supervisor's activity/stopped/stalled bookkeeping in
        ``johomu/cli.py``. A tuple rather than a joined string on purpose - an
        instance may be an IPv6 literal, so any ``source@host`` form would be
        ambiguous to a later split on ``:``, and callers that need the settings-block
        name (e.g. reading ``settings[source]["interval"]``) must be able to take it
        back out without re-parsing.

        Returns:
            tuple: (source name, instance or None)
        """
        return (self.source, self.instance)

    @property
    def worker_label(self):
        """Human-readable identity for log messages: ``source`` or ``source@instance``.

        Display only - never parsed, and never used as a dict key or an emitted tag
        value (see ``worker_key``). Delegates to the module-level ``worker_label()`` so
        that the supervisor in ``johomu/cli.py``, which has to label a worker before its
        handler exists, formats it identically.

        Returns:
            str: this worker's label for log output
        """
        return worker_label(self.source, self.instance)

    def send_data(self, data=None, timestamp=None, use_buffer=True) -> None:  # noqa: DOC503
        """Hand one point to this process's writer, which commits it and sends it.

        **Returns without waiting on InfluxDB, and never raises for an outage.** The point is
        appended to the writer's spool on disk and synced before this returns, and the writer's
        own thread posts it - so a collector keeps its ``interval`` and a control its cycle
        however InfluxDB is doing. Where the spool is not available the point is held in
        memory instead; the caller is not told, because nothing it could do would differ. See
        ``johomu/writer.py``.

        Args:
            data (dict or None): data to send to InfluxDB; ``self.data`` when None
            timestamp (int or None): unix epoch seconds to write the point at (matching the ``precision=s`` write
                parameter). Defaults to ``self.timestamp`` (set by some handlers' ``get_data()`` to the time of
                collection, e.g. a reading's own interval start) and falls back to the current time.
            use_buffer (bool): when False, the point is a live signal with no replay value - the
                ``collector_status`` heartbeat - posted once if it can be and otherwise dropped, rather than kept
                taking space from real measurements and backfilled, stale, on recovery.

        Raises:
            InfluxWriteError: the point cannot be written at all - a key or tag value containing a newline, which
                would split it in two. The caller's bug rather than an outage, so it is said to the caller
            InternalError: the handler has not set its measurement header, which is a fault in this program
        """
        if data is None:
            data = self.data

        if not data or not isinstance(data, dict):
            self._log_missing_data(data)
            return
        if timestamp is None:
            timestamp = self.timestamp if self.timestamp is not None else int(time.time())
        if self.influx_header is None:
            # A handler that sends before building its header is this program's fault, and said
            # so rather than surfacing as a TypeError on None.
            raise InternalError(f"writing a point for {self.source!r}: the handler has not set its measurement header")
        line = (
            self.influx_header
            + ",".join(f"{escape_key_or_tag_value(key)}={_format_field_value(value)}" for key, value in data.items())
            + f" {timestamp}"
        )
        writer = writer_for(self.settings, self.settings_file)
        # Every write refreshes where this source's points go, so the writer always posts to the
        # destination the latest-built handler's settings name - backlog included.
        writer.set_destination(self.source, *self._build_write_request(self.settings["influx"]))
        writer.submit(self.source, self.instance, line, buffered=use_buffer)

    def send_forecast(self, points) -> None:  # noqa: DOC502
        """Hand forecast points to the writer under this source's forecast measurement.

        Reuses ``send_data()`` with the forecast header swapped in, the idiom the heartbeat
        and Nuki's per-lock points use, so spooling and the ``InfluxWriteError`` contract stay
        the base's rather than being written twice. The header is put back however the write
        ends, so a failure here cannot leave the next reading under the forecast measurement.

        Args:
            points (list): ``(timestamp, {field: value})`` pairs from ``get_forecast()``

        Raises:
            InfluxWriteError: a point cannot be written at all - see ``send_data()``
        """
        if self.FORECAST_HEADER is None:
            return
        self.send_side_points([(self.FORECAST_HEADER, timestamp, fields) for timestamp, fields in points])

    def send_side_points(self, points) -> None:  # noqa: DOC502
        """Hand points to the writer, each under the header it names.

        The idiom of ``send_forecast()``, which uses it: ``send_data()`` with the header swapped
        in and put back however the write ends, so a failure cannot leave the next reading under
        another measurement.

        Args:
            points (list): ``(header, timestamp, {field: value})`` triples

        Raises:
            InfluxWriteError: a point cannot be written at all - see ``send_data()``
        """
        if not points:
            return
        original_header = self.influx_header
        try:
            for header, timestamp, fields in points:
                self.influx_header = header
                self.send_data(data=fields, timestamp=timestamp)
        finally:
            self.influx_header = original_header

    def _log_missing_data(self, data) -> None:
        """Say that a send_data() call had no usable data of its own.

        A truthy non-dict is not an empty reading but a handler bug, so it gets its own
        warning. An empty reading is only worth a warning where nothing else is on its way to
        InfluxDB; with a backlog draining, the cycle is not the one that matters.

        Args:
            data (object): whatever the caller supplied, or ``self.data`` resolved to
        """
        if data and not isinstance(data, dict):
            logging.warning("Ignoring non-dict data (%s) from worker '%s'", type(data).__name__, self.worker_label)
            return
        writer = writer_for(self.settings, self.settings_file)
        if writer.pending():
            logging.debug("No new data for worker '%s'; the writer is still sending its backlog", self.worker_label)
        else:
            logging.warning("No data to send to InfluxDB")

    def _build_write_request(self, influx_settings):
        """Return the URL and request arguments for posting this source's points.

        Args:
            influx_settings (dict): the ``influx`` settings block

        Returns:
            tuple: (url, kwargs for requests.Session.post())
        """
        return build_write_request(self.source_settings, influx_settings)


# --------------------------------------------------------------------------- #
# Reading back
#
# Everything below answers "what is in the database", as distinct from the write
# path above. It lived in johomu/mcp_read.py until the control work needed it:
# a control process reads its inputs from InfluxDB and is meant to run with the
# MCP server absent entirely, so importing that module would have pulled the MCP
# SDK - mcp, anyio, pydantic, starlette and uvicorn - into every control just to
# ask what the last temperature reading was.
#
# Reading from InfluxDB was never an MCP concern; it was simply needed there
# first. Its tests came with it in name only: they are still in
# tests/test_mcp_read.py, not tests/test_influx.py where the write path's are.
#
# The injection defence is split, and knowing which half is here matters. What
# lives here: a measurement and its tags come from static schema, a field must
# match a live-discovered key, and every identifier is charset-validated and
# quoted before it reaches a query string. What did not move: time bounds are
# parsed and re-emitted as RFC3339 by mcp_read.parse_time_bound, and the
# aggregation map is there too, because both describe what the MCP tools accept
# rather than how a query is built.
#
# Never add a query path that goes around the half that is here.
# --------------------------------------------------------------------------- #

# An identifier (measurement/field/tag key) is rejected only if it is empty or
# contains an ASCII control character (which could corrupt query formatting or a
# log line). The charset is otherwise unrestricted on purpose: field keys can
# legitimately contain punctuation - line protocol escapes only comma/equals/
# space/backslash, and collectors like Hue merely replace spaces with underscores
# (a light "Kitchen (main)" becomes the field key "Kitchen_(main)"), so a stricter
# charset would make real fields discoverable via SHOW FIELD KEYS yet unqueryable.
# Injection safety rests on the allowlist (a queried field must be a key that
# discovery actually returned) plus double-quote escaping in _quote_identifier,
# not on this gate.
_CONTROL_CHAR_RE = re.compile(r"[\x00-\x1f\x7f]")


def resolve_db(source_settings, influx_settings):
    """Return the database or bucket name the collector actually writes to.

    Matches ``DataHandler._build_write_request()`` exactly: v2 (``influx.token`` set) uses
    ``bucket`` falling back to ``db``; v1 uses ``db`` only, ignoring ``bucket``.

    Mirroring the write path matters because a config can carry both keys - e.g.
    a stale ``bucket`` left after switching v2->v1 - and picking ``bucket`` in v1
    mode would send reads to a different database than the collectors write to.

    Args:
        source_settings (dict): the source's own settings block
        influx_settings (dict): the ``influx`` block (its ``token`` selects the mode)

    Returns:
        str or None: the db or bucket name, or None when neither is set
    """
    if influx_settings.get("token"):
        return source_settings.get("bucket", source_settings.get("db"))
    return source_settings.get("db")


def _validate_identifier(value, kind):
    """Return ``value`` if it is a safe InfluxDB identifier, else raise.

    Args:
        value (str): candidate identifier
        kind (str): what it is, for the error message (e.g. "field")

    Returns:
        str: the same value, once accepted

    Raises:
        ToolParamError: if the value isn't a safe identifier
    """
    if not isinstance(value, str) or not value or _CONTROL_CHAR_RE.search(value):
        raise ToolParamError(f"invalid {kind} name: {value!r}")
    return value


def _quote_identifier(value):
    """Double-quote an InfluxDB identifier, escaping backslashes and quotes.

    Args:
        value (str): the identifier to quote

    Returns:
        str: the value, double-quoted and escaped for InfluxQL
    """
    escaped = value.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def _quote_string_literal(value):
    """Single-quote an InfluxQL string literal (used for tag values).

    Args:
        value (str): the literal to quote

    Returns:
        str: the value, single-quoted and escaped for InfluxQL
    """
    escaped = value.replace("\\", "\\\\").replace("'", "\\'")
    return f"'{escaped}'"


def _build_single_point_query(measurement, tag_filters, fields, order, group_by_tag=None, limit=1, before=None):
    """Build an InfluxQL SELECT for one point at either end of a measurement, or a few.

    Shared by :func:`build_latest_query` and :func:`build_edge_time_query` - kept as one
    implementation so the measurement/tag validation and quoting below cannot drift between
    the value read and the timestamp-only reads.

    Selects each field explicitly (not ``*``) so tag columns are excluded, and applies the
    source's static tag filters. ``fields=None`` selects ``*`` instead, for a caller that
    reads only the timestamp - excluding tag columns protects a *value* read, and no value
    is read there. Measurement, field and tag keys are charset-validated and
    double-quoted, tag values quoted string literals - the same layered defence as
    build_query. Fields come from key discovery (the live allowlist), never model input.

    Args:
        measurement (str): the InfluxDB measurement name
        tag_filters (dict): static tag key/value filters (may be empty)
        fields (set or None): the field keys to select, or None to select ``*`` for a
            timestamp-only read. Sorted here, so the iteration order of the caller's
            collection does not reach the query.
        order (str): ``"DESC"`` for the newest point, ``"ASC"`` for the oldest
        group_by_tag (str or None): a tag key to return one point per value of, or None for a
            single point across the whole measurement
        limit (int): how many points to return, per series once grouped; one unless the
            caller needs the points before the newest too
        before (str or None): an RFC3339 time to read at or before, or None for no bound; a
            quoted string literal like the tag values

    Returns:
        str: the InfluxQL query

    Raises:
        ValueError: ``order`` is neither ``"ASC"`` nor ``"DESC"``, or ``limit`` is not a
            positive integer
    """
    if order not in ("ASC", "DESC"):
        raise ValueError(f"order must be ASC or DESC, got {order!r}")
    # Interpolated into the query as written, so checked whole like every other such value.
    if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
        raise ValueError(f"limit must be a positive integer, got {limit!r}")
    _validate_identifier(measurement, "measurement")
    if fields is None:
        # Only for callers that read the timestamp and nothing else - see
        # build_edge_time_query. Enumerating fields is what keeps tag columns out of a
        # *value* read, which does not apply when no value is read.
        select = "*"
    else:
        select = ", ".join(_quote_identifier(_validate_identifier(f, "field")) for f in sorted(fields))
    query = f"SELECT {select} FROM {_quote_identifier(measurement)}"  # noqa: S608 - every value quoted or validated above
    conditions = []
    for tag_key, tag_value in sorted(tag_filters.items()):
        _validate_identifier(tag_key, "tag")
        conditions.append(f"{_quote_identifier(tag_key)} = {_quote_string_literal(tag_value)}")
    if before is not None:
        conditions.append(f"time <= {_quote_string_literal(before)}")
    if conditions:
        query += f" WHERE {' AND '.join(conditions)}"
    if group_by_tag:
        # LIMIT 1 becomes one row *per series* once grouped, which is exactly what a
        # per-producer "latest" or "oldest" needs - verified against a real InfluxDB
        # 1.8, where this returned the newest point for each host in one round trip.
        _validate_identifier(group_by_tag, "tag")
        query += f" GROUP BY {_quote_identifier(group_by_tag)}"
    return query + f" ORDER BY time {order} LIMIT {limit}"


def build_latest_query(measurement, tag_filters, fields, group_by_tag=None, limit=1, before=None):
    """Build an InfluxQL SELECT for the most recent point of a measurement, newest first.

    The current-state read for a non-live source (see MCP_LIVE_STATE), and a control input's
    stored read, which asks for two points where it reports a difference.

    Args:
        measurement (str): the InfluxDB measurement name
        tag_filters (dict): static tag key/value filters (may be empty)
        fields (set): the field keys to select, non-empty
        group_by_tag (str or None): a tag key to return one point per value of, or None for a
            single point across the whole measurement
        limit (int): how many of the newest points to return
        before (str or None): an RFC3339 time; the newest points at or before it rather than
            the newest of all, for a series written ahead of the present

    Returns:
        str: the InfluxQL query
    """
    return _build_single_point_query(measurement, tag_filters, fields, "DESC", group_by_tag, limit, before)


def build_range_query(measurement, tag_filters, fields, start, end, limit, group_by_tags=()):  # noqa: DOC503
    """Build an InfluxQL SELECT for every point of some fields between two times, oldest first.

    For reading a stretch of history rather than one end of it, as fitting a model of a
    control's plant does. The same validation and quoting as the single-point reads: the
    measurement, fields and tag keys are charset-checked and double-quoted, tag values and the
    two times are quoted string literals.

    Args:
        measurement (str): the InfluxDB measurement name
        tag_filters (dict): tag key/value filters (may be empty)
        fields (set): the field keys to select, non-empty. Sorted here, so the caller's
            iteration order does not reach the query
        start (str): the first time to include, RFC3339
        end (str): the last time to include, RFC3339
        limit (int): the most points to return; a caller wanting to know whether there were
            more asks for one beyond what it will accept
        group_by_tags (tuple): tag keys to split the result into one series per value of

    Returns:
        str: the InfluxQL query

    Raises:
        ValueError: ``limit`` is not a positive integer
        ToolParamError: an identifier is not one InfluxQL can be given
    """
    if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
        raise ValueError(f"limit must be a positive integer, got {limit!r}")
    _validate_identifier(measurement, "measurement")
    select = ", ".join(_quote_identifier(_validate_identifier(f, "field")) for f in sorted(fields))
    conditions = [f"time >= {_quote_string_literal(start)}", f"time <= {_quote_string_literal(end)}"]
    for tag_key, tag_value in sorted(tag_filters.items()):
        _validate_identifier(tag_key, "tag")
        conditions.append(f"{_quote_identifier(tag_key)} = {_quote_string_literal(tag_value)}")
    query = f"SELECT {select} FROM {_quote_identifier(measurement)} WHERE {' AND '.join(conditions)}"  # noqa: S608 - every value quoted or validated above
    if group_by_tags:
        query += " GROUP BY " + ", ".join(_quote_identifier(_validate_identifier(t, "tag")) for t in group_by_tags)
    return query + f" ORDER BY time ASC LIMIT {limit}"


def build_edge_time_query(measurement, tag_filters, order, group_by_tag=None):
    """Build an InfluxQL SELECT for the timestamp at one end of a measurement's data.

    ``ORDER BY time ASC`` answers "when did collection start, or where has older data aged
    out" - the oldest surviving point is the floor of what any history query can return,
    whatever retention permits in principle. ``DESC`` gives the newest.

    Selects ``*`` rather than enumerating fields, unlike :func:`build_latest_query`, because
    the caller reads only the ``time`` column. Enumerating them here would put every field
    key in the query string, and that string travels in a GET parameter: measured against a
    real InfluxDB with a 120-field measurement, the enumerated form was a 3.4 KB query, and a
    measurement grows with device count (Hue writes a field per sensor and per light). A wide
    enough estate would exceed a reverse proxy's request-line limit, failing a read that has
    no need of the width. Tag columns coming back in the row are harmless when no value is
    read from it.

    Args:
        measurement (str): the InfluxDB measurement name
        tag_filters (dict): static tag key/value filters (may be empty)
        order (str): ``"ASC"`` for the oldest point, ``"DESC"`` for the newest
        group_by_tag (str or None): a tag key to return one point per value of, or None for a
            single point across the whole measurement

    Returns:
        str: the InfluxQL query
    """
    return _build_single_point_query(measurement, tag_filters, None, order, group_by_tag)


def _influx_read_request(influx_settings, db, query):
    """Build (url, kwargs) for a GET /query.

    Mirrors _build_write_request's v1/v2 branch: token and org via the v2 /query
    compatibility endpoint (Token header), else v1 /query with HTTP basic auth.
    ``epoch=s`` returns numeric unix timestamps rather than RFC3339 strings.

    Args:
        influx_settings (dict): the ``influx`` settings block
        db (str): the database/bucket name to query
        query (str): the InfluxQL query string

    Returns:
        tuple: ``(url, requests kwargs)``
    """
    timeout = influx_settings.get("timeout", 5)
    params = {"db": db, "q": query, "epoch": "s"}
    url = f"{influx_settings['url']}/query"
    if influx_settings.get("token"):
        # The v1-compatibility /query endpoint resolves the bucket via its DBRP
        # mapping (keyed by db) and the token is already org-scoped, so org isn't
        # strictly required - but pass it when set, mirroring the v2 write path
        # and disambiguating a token with access to more than one org.
        if influx_settings.get("org"):
            params["org"] = influx_settings["org"]
        kwargs = {"headers": {"Authorization": f"Token {influx_settings['token']}"}, "params": params}
    else:
        kwargs = {"auth": (influx_settings["user"], influx_settings["password"]), "params": params}
    kwargs["verify"] = not influx_settings.get("insecure", False)
    kwargs["timeout"] = timeout
    return url, kwargs


def _get(session, url, kwargs, description):
    """Issue a GET and return parsed JSON.

    Maps failures to SourceConnectionError with a message naming what was attempted.

    Args:
        session (requests.Session): the handler's session
        url (str): the read endpoint to call
        kwargs (dict): extra requests kwargs (auth, headers, verify, timeout)
        description (str): what was being read, for the error message

    Returns:
        dict: the parsed JSON response

    Raises:
        SourceConnectionError: the InfluxDB query could not be issued or returned unusable JSON
    """
    try:
        with warnings.catch_warnings():
            if not kwargs.get("verify", True):
                warnings.simplefilter("ignore", urllib3.exceptions.InsecureRequestWarning)
            response = session.get(url, **kwargs)
        response.raise_for_status()
        return response.json()
    except ValueError as exc:
        # response.json() on a non-JSON body raises requests' JSONDecodeError, which
        # is BOTH a ValueError and a RequestException - catch it before the
        # RequestException handler so a parse failure isn't misreported as a
        # transport read failure. raise_for_status()'s HTTPError is a
        # RequestException but not a ValueError, so it still classifies as transport.
        raise SourceConnectionError(
            f"InfluxDB read returned an unparseable response ({description}): {render_external(exc)}"
        ) from exc
    except requests.exceptions.RequestException as exc:
        raise SourceConnectionError(f"InfluxDB read failed ({description}): {render_external(exc)}") from exc


@dataclass(frozen=True)
class MeasurementKeys:
    """What a measurement currently holds.

    Its field keys with their InfluxDB types, and its tag keys.

    ``field_types`` maps a field key to ``"float"``/``"integer"``/``"string"``/
    ``"boolean"`` as ``SHOW FIELD KEYS`` reports it, **or to None** where the
    response carried no ``fieldType`` column to read: the field is still listed,
    because dropping it would remove it from the query allowlist, but nothing
    honest can be said about its type. Every discovered key is therefore present;
    its value may be None, so treat None as "unknown" and never as a type. The type
    is not a nicety: it is what tells a caller that a text or coded field wants a
    state-timeline rendering rather than a line, and it arrives in the same response
    as the key names, so keeping it costs nothing where discarding it cost a guess.

    ``tag_keys`` is every dimension the measurement can be grouped by. Only the
    one tag a source declares as its instance axis was reachable before; the rest
    (a MyEnergi ``device``, a Nuki lock) existed in the data and nowhere in the
    schema a caller could see.

    Attributes:
        field_types (dict): field key to InfluxDB type, as reported by SHOW FIELD KEYS.
        tag_keys (frozenset): the measurement's tag keys.
    """

    field_types: dict
    tag_keys: frozenset

    @property
    def field_names(self):
        """The field keys as a set - the injection allowlist."""
        return set(self.field_types)


def _statement_results(payload, description):
    """Split a multi-statement InfluxQL response into ``{statement_id: [series]}``.

    A per-result error (wrong db, auth, a rejected statement) arrives inside a 200
    body, so it is raised here rather than left to look like an empty answer - the
    same reasoning as :func:`run_query`, and it matters more with several statements
    in flight: verified against InfluxDB 1.8 and 2.7's v1-compatibility endpoint that
    an unusable database answers with statement 0 carrying ``"error": "not
    executed"`` and *no result at all* for the statements after it, so a caller that
    ignored the error would read the missing statement as "this measurement has no
    tags".

    ``statement_id`` is present on both versions; positional order is the fallback
    so a response without it degrades to the same reading rather than to nothing.

    Args:
        payload (dict): the parsed response body
        description (str): what was being discovered, for the error message

    Returns:
        dict: statement id to its list of series dicts

    Raises:
        SourceConnectionError: if any statement reported an error
    """
    out = {}
    for index, result in enumerate(payload.get("results", [])):
        if result.get("error"):
            raise SourceConnectionError(f"InfluxDB rejected the {description}: {result['error']!r}")
        out[result.get("statement_id", index)] = result.get("series", [])
    return out


def _key_column(all_series, column):  # noqa: DOC403 - a generator, but unannotated
    """Yield each row's value from a named column across a statement's series.

    Skips a series that has no such column, with a warning, rather than falling
    back to a positional guess: a wrong key list would put fields in the tag list
    or invent dimensions that cannot be grouped by, and both read as authoritative.

    Args:
        all_series (list): the series list for one statement
        column (str): the column name to read (e.g. "fieldKey")

    Yields:
        tuple: (series, row, value) triples, the value always a string, so a caller can read a second column of the
            same row
    """
    for series in all_series:
        columns = series.get("columns", [])
        if column not in columns:
            logging.warning("Key discovery returned a series with no %r column (%s); ignoring it", column, columns)
            continue
        index = columns.index(column)
        for row in series.get("values", []):
            if len(row) > index and isinstance(row[index], str):
                yield series, row, row[index]


def discover_measurement_keys(session, influx_settings, db, measurement):  # noqa: DOC502
    """Return a measurement's field keys (with their types) and tag keys.

    One request carrying two statements, not two requests: InfluxQL accepts
    semicolon-separated statements and returns a result per statement, so the tag
    keys cost no extra round trip on a call that was already making one. Verified
    against InfluxDB 1.8 and 2.7's v1-compatibility endpoint, whose responses here
    are byte-identical.

    The field set this returns is the live allowlist a queried field is checked
    against. The measurement is charset-validated (it comes from the source class's
    static schema, but validating is cheap) before interpolation.

    Args:
        session (requests.Session): the handler's session
        influx_settings (dict): the shared ``influx`` settings block
        db (str): the database or bucket to query
        measurement (str): the measurement whose keys are wanted

    Returns:
        MeasurementKeys: the field types and tag keys, either half possibly empty

    Raises:
        SourceConnectionError: on a transport/parse failure, or a statement the server rejected
    """
    _validate_identifier(measurement, "measurement")
    quoted = _quote_identifier(measurement)
    query = f"SHOW FIELD KEYS FROM {quoted}; SHOW TAG KEYS FROM {quoted}"
    url, kwargs = _influx_read_request(influx_settings, db, query)
    payload = _get(session, url, kwargs, f"discover keys for {measurement}")
    results = _statement_results(payload, f"key discovery for {measurement}")
    field_types = {}
    for series, row, name in _key_column(results.get(0, []), "fieldKey"):
        columns = series.get("columns", [])
        type_index = columns.index("fieldType") if "fieldType" in columns else None
        # No fieldType column means no honest answer about the type, so the field is
        # still listed and simply carries none.
        field_types[name] = row[type_index] if type_index is not None and len(row) > type_index else None
    tag_keys = {name for _, _, name in _key_column(results.get(1, []), "tagKey")}
    return MeasurementKeys(field_types=field_types, tag_keys=frozenset(tag_keys))


@dataclass(frozen=True)
class QuerySeries:
    """One series from an InfluxQL result: its tag set, columns and rows.

    ``tags`` is empty for an ungrouped query. A ``GROUP BY`` on a tag returns one
    of these per tag value, which is what makes a per-instance answer possible.

    Attributes:
        tags (dict): the tag values identifying this series, empty when not grouped.
        columns (list): the column names, in the order the values use.
        values (list): one list per row.
    """

    tags: dict
    columns: list
    values: list


def discover_tag_values(session, influx_settings, db, measurement, tag):
    """Return the set of values a tag actually holds in a measurement.

    The exact analogue of :func:`discover_measurement_keys`, and it carries the same role: the
    live allowlist an ``instance`` argument is validated against, so a value that was
    never written is refused rather than producing a confidently empty answer. Being
    discovered rather than configured also means a collector host that started
    reporting yesterday is queryable today with no config change.

    Verified against real InfluxDB 1.8 and 2.7 (the latter through its
    v1-compatibility ``/query`` endpoint, whose response is identical): one series
    with ``columns: ["key", "value"]`` and one row per value. Worth having checked
    rather than assumed - that same endpoint reports a bucket's retention as ``0s``,
    so its answers are not interchangeable with v1's by default.

    Args:
        session (requests.Session): the requests session to query through; the caller owns its lifetime.
        influx_settings (dict): the parsed ``influx:`` block, for the URL and credentials.
        db (str): the database or bucket to query.
        measurement (str): the measurement whose tag values to enumerate.
        tag (str): the tag key to enumerate (from the source class, never model input)

    Returns:
        set: the tag-value strings, possibly empty

    Raises:
        SourceConnectionError: on a transport/parse failure
    """
    _validate_identifier(measurement, "measurement")
    _validate_identifier(tag, "tag")
    query = f"SHOW TAG VALUES FROM {_quote_identifier(measurement)} WITH KEY = {_quote_identifier(tag)}"
    url, kwargs = _influx_read_request(influx_settings, db, query)
    payload = _get(session, url, kwargs, f"discover {tag} values for {measurement}")
    values = set()
    for result in payload.get("results", []):
        # Same reasoning as discover_measurement_keys: a per-result error arrives in a 200 body,
        # and swallowing it would make a broken query look like "no instances".
        if result.get("error"):
            raise SourceConnectionError(f"InfluxDB rejected the tag-value discovery: {result['error']!r}")
        for series in result.get("series", []):
            columns = series.get("columns", [])
            if "value" not in columns:
                # A -1 fallback would read each row's *last* cell, which happens to be the
                # right one for today's ["key", "value"] shape and would silently invent
                # tag values if that ever changed. Skipping is the honest answer: a wrong
                # allowlist would refuse real producers and accept ones that do not exist.
                logging.warning(
                    "Tag-value discovery for %s returned a series with no 'value' column (%s); ignoring it",
                    measurement,
                    columns,
                )
                continue
            index = columns.index("value")
            for row in series.get("values", []):
                # Same guard as _key_column: nothing guarantees a row is as long as the
                # column list, and a bare row[index] turns a malformed response into an
                # IndexError escaping a read the callers expect to raise SourceConnectionError.
                if len(row) > index and isinstance(row[index], str):
                    values.add(row[index])
    return values


def run_query(session, influx_settings, db, query):
    """Execute an InfluxQL query and return **every** series it produced.

    A ``GROUP BY`` on a tag yields one series per tag value, each carrying its own
    ``tags`` map (verified against InfluxDB 1.8 and 2.7's v1-compatibility
    endpoint, whose responses are identical here). An earlier version returned only
    the first series, which silently discarded every producer but one - invisible
    while every query happened to be ungrouped, and wrong the moment one is not.
    Callers that genuinely cannot produce more than one series use
    :func:`single_series` to say so explicitly.

    Args:
        session (requests.Session): the handler's session
        influx_settings (dict): the shared ``influx`` settings block
        db (str): the database or bucket to query
        query (str): the InfluxQL to run

    Returns:
        list: QuerySeries, empty when the query matched nothing

    Raises:
        SourceConnectionError: on a transport/parse failure
    """
    url, kwargs = _influx_read_request(influx_settings, db, query)
    payload = _get(session, url, kwargs, "query")
    found = []
    for result in payload.get("results", []):
        if result.get("error"):
            raise SourceConnectionError(f"InfluxDB rejected the query: {result['error']!r}")
        for series in result.get("series", []):
            found.append(
                QuerySeries(
                    tags=dict(series.get("tags") or {}),
                    columns=series.get("columns", []),
                    values=series.get("values", []),
                )
            )
    return found


def single_series(series):
    """Flatten a :func:`run_query` result that must hold at most one series.

    For queries that cannot produce more than one - no ``GROUP BY`` on a tag, so
    InfluxQL merges every tag value into a single series - this restores the plain
    ``(columns, values)`` shape.

    **Raises rather than truncating if the assumption is violated.** Silently
    keeping the first series is the exact defect this module was just fixed for, so
    re-introducing it behind a helper would defeat the change: a later edit adding a
    tag ``GROUP BY`` without updating its consumer would go back to losing data
    invisibly. Failing loudly turns that into an immediate, obvious error instead.

    The condition is unreachable today - verified against a real InfluxDB 1.8 that
    every current caller's query returns exactly one series, including the
    aggregation path's ``GROUP BY time(...)``, which splits rows rather than series.
    So the guard costs nothing now and only fires on a genuine programming error.
    ``ValueError`` matches ``_build_single_point_query``'s existing internal-guard
    idiom; it is not a caller- or transport-level failure and must not be mapped to
    ToolParamError or SourceConnectionError.

    Args:
        series (list): list of QuerySeries from run_query

    Returns:
        tuple: ``(columns, values)``, or ``([], [])`` when there is no series

    Raises:
        ValueError: if given more than one series
    """
    if not series:
        return [], []
    if len(series) > 1:
        raise ValueError(
            f"single_series() got {len(series)} series, expected at most one - the query "
            f"grouped by a tag, so its consumer must handle every series (tag sets: "
            f"{[s.tags for s in series]})"
        )
    return series[0].columns, series[0].values
