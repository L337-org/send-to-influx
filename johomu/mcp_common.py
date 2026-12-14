"""Shared plumbing for the MCP server's tool modules.

The read tools (:mod:`johomu.mcp_read`), write tools
(:mod:`johomu.mcp_write`), and the resource/prompt modules all follow the same
per-call handler lifecycle: construct a :class:`~johomu.influx.DataHandler` for
a source from the *current* settings, use it, then close its ``requests.Session``.
That lifecycle - source resolution, handler construction, best-effort session
close - lives here so the tool modules import it from one shared place rather than
from each other.
"""

__author__ = "Gavin Lucas"
__copyright__ = "Copyright (C) 2026 Gavin Lucas"
__license__ = "MIT"

import functools
import inspect

from mcp.server.mcpserver.exceptions import ToolError

from johomu.control_record import PLAN_SOURCE, RECORD_SOURCE, ControlRecord, PlanRecord, record_destination
from johomu.exceptions import ConfigError, InternalError, JohomuError, ToolParamError
from johomu.general import (
    FORECAST_SOURCE_SUFFIX,
    INSTANCED_SOURCES,
    close_session,
    expand_sources,
    get_class,
    listed_sources,
    render_external,
    render_values,
    side_sources,
    source_class,
)
from johomu.influx import DataHandler, forecast_field_name

# Every failure this project raises deliberately inherits JohomuError, and that base is what the
# translation catches. It was a tuple of two types, and a tuple is a list that goes stale: ConfigError
# was never in it, so an unconfigured device answered "Error executing tool list_fields" and nothing
# else - exactly the failure the translation exists to prevent, left live by the enumeration.
# Anything that is not a JohomuError is a bug in this server, and its text stays in the log;
# InternalError is how this project raises one on purpose.

# Set on every wrapper translate_failures() builds, so the surface guard in
# tests/test_mcp_surface.py can ask the built server - rather than the source of the
# two modules that happen to register things today - whether every advertised tool and
# resource actually carries the translation.
TRANSLATES_FAILURES = "johomu_translates_failures"


def register_tool(server, **kwargs):
    """Register a tool whose advertised description is its dedented docstring.

    The one registration entry point for every MCP tool, read or write, and the
    reason it exists is a version difference that would otherwise ship silently.
    CPython 3.13 strips a docstring's leading indentation at compile time; 3.11-3.12
    do not, and the SDK advertises ``fn.__doc__`` verbatim (``func_doc = description
    or fn.__doc__ or ""``). So on the older half of the supported range - which the
    packaged ``.deb`` explicitly allows, ``Depends: python3 (>= 3.11)`` - every
    continuation line of every tool description reached the model with eight leading
    spaces on it: measured at 1,272 bytes of pure whitespace across the surface,
    paid for on every session that loads it, and invisible to anyone developing on
    3.13+.

    Dedenting here rather than per tool means a new tool cannot forget it, and
    ``tests/test_mcp_surface.py`` asserts that nothing bypasses this function.

    Args:
        server (MCPServer): the server to register the tool on
        **kwargs (object): passed to ``server.tool()`` (title, annotations, ...) - heterogeneous,
            so no single type; a ``description`` given explicitly wins, as it does in the SDK

    Returns:
        collections.abc.Callable: a decorator registering the function it wraps as a tool
    """

    def decorator(fn):
        kwargs.setdefault("description", inspect.cleandoc(fn.__doc__ or ""))
        return server.tool(**kwargs)(translate_failures(fn, ToolError))

    return decorator


def translate_failures(fn, error_cls):
    """Wrap a tool or resource so an anticipated failure keeps its own message.

    mcp 2.1.0 stopped putting a non-``ToolError`` exception's text on the wire: the
    SDK now treats anything else a tool raises as a crash, so the model receives only
    ``Error executing tool <name>`` and the server logs a traceback at ERROR
    (``mcp/server/mcpserver/tools/base.py``, whose docstring puts it as "a crash does
    not, so nothing from an unexpected exception reaches the client"). Under 2.0.0
    every exception was re-raised as ``ToolError(f"Error executing tool {name}: {e}")``,
    so ``ToolParamError``'s "unknown field 'evil' for source 'zappi'; choose one of..."
    - the entire point of raising it - travelled with it. Without this wrapper the
    upgrade silently emptied every one of those messages, and logged 46 raise sites'
    worth of ordinary caller mistakes as server crashes.

    The resource half of the rule is the same shape with ``ResourceError``, and was
    never a regression but a gap: 2.0.0 flattened even a deliberately raised
    ``ResourceError`` to ``Error reading resource <uri>``, so a resource could not
    explain itself at all until 2.1.0 made it possible.

    Translating here rather than per tool is the same argument as the dedent above: a
    new tool cannot forget it, because nothing registers a tool any other way. One
    implementation for both halves so the marker, and the decision about which
    failures are anticipated, exist once.

    Only ``JohomuError`` is translated. Anything else *is* a crash - the bare
    ``AttributeError`` that ``build_query`` used to raise, say - and the SDK withholding its text
    from the client is right, so it is deliberately left alone. Catching the base rather than a list
    of subclasses is deliberate: a new project exception is covered by inheriting, where a list has
    to be remembered, and the one time it was not, a whole class of failures went silent.

    Args:
        fn (collections.abc.Callable): the tool or resource function, sync or async
        error_cls (type): the SDK error to re-raise as - ``ToolError`` for a tool,
            ``ResourceError`` for a resource; these are the only two types the SDK reads as
            deliberate rather than as a crash

    Returns:
        collections.abc.Callable: a wrapper of the same sync/async-ness and signature, which
            the SDK needs to build the tool's schema and to
            decide whether to await it, carrying ``TRANSLATES_FAILURES`` so the surface guard can see it
    """
    if inspect.iscoroutinefunction(fn):

        @functools.wraps(fn)
        async def async_wrapper(*args, **kwargs):
            try:
                return await fn(*args, **kwargs)
            except JohomuError as exc:
                raise error_cls(render_external(exc)) from exc

        # After functools.wraps, which copies the wrapped function's __dict__ over the
        # wrapper's and would otherwise drop this.
        setattr(async_wrapper, TRANSLATES_FAILURES, True)
        return async_wrapper

    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except JohomuError as exc:
            raise error_cls(render_external(exc)) from exc

    setattr(wrapper, TRANSLATES_FAILURES, True)
    return wrapper


def configured_sources(settings):
    """Return the lowercased source names the MCP tools expose.

    The same ``sources:`` list the collectors run, read by the same function, so the two
    cannot drift. Empty when nothing is configured.

    Args:
        settings (dict): parsed settings dict

    Returns:
        list: lowercased source names
    """
    return listed_sources(settings)


def readable_sources(settings):
    """Return the lowercased source names the MCP *read* tools expose.

    The collected sources, plus the controls' own history and their plans where the history is
    configured. Those are written by the control processes rather than collected, so they are
    not in ``sources:`` and must not be: a collector named for one has nothing to poll. Kept
    apart from :func:`configured_sources` for that reason - the write tools and the control
    tools answer about what is collected, and neither is writable nor a control input.

    Args:
        settings (dict): parsed settings dict

    Returns:
        list: lowercased source names
    """
    sources = configured_sources(settings)
    if record_destination(settings):
        sources += [name for name in (RECORD_SOURCE, PLAN_SOURCE) if name not in sources]
    for name in forecast_sources(settings) + side_source_names(settings):
        if name not in sources:
            sources.append(name)
    return sources


def side_source_names(settings):
    """Return the read-only source names side measurements are read through, where switched on.

    ``<source>_<key>`` for each side measurement of a configured source whose switch is on.
    Read like the forecasts and for the same reason: a collector writes them under measurements
    of their own, so there is nothing to collect under these names.

    Args:
        settings (dict): parsed settings dict

    Returns:
        list: lowercased source names
    """
    names = []
    for source in configured_sources(settings):
        try:
            cls = source_class(source)
        except ConfigError:
            continue
        names += [f"{source}_{side.key}" for side in cls.side_measurements_for(settings.get(source))]
    return names


class SideRecord(DataHandler):
    """Reads one side measurement of a source, as a source of its own.

    Never built directly: :func:`side_record_class` makes one subclass per side measurement,
    so the class attributes the read layer consults without building a handler - whether the
    source has a present, above all - answer for that measurement.

    Attributes:
        PARENT (str or None): the source that writes it
        SIDE (SideMeasurement or None): its declaration
        MCP_LIVE_STATE (bool): False - it has no live read; it is what was stored.
        MCP_FORECAST_KIND (str): what it holds, for the refusal of its current state where its
            newest points are in the future.
    """

    PARENT: "str | None" = None
    SIDE = None
    MCP_LIVE_STATE = False
    MCP_FORECAST_KIND = "values stamped at the time they apply"

    def __init__(self, settings_file=None):  # noqa: DOC503
        """Build the reader on its source's own settings section, so it reads that database.

        Args:
            settings_file (str or None): settings path, threaded to the handler's own load

        Raises:
            ConfigError: the source has no usable section
            InternalError: the class has no side measurement, which is a fault in this module
        """
        side = self.SIDE
        if side is None:
            raise InternalError(
                "building a side measurement's reader: the class was built directly, not by side_record_class"
            )
        super().__init__(self.PARENT, settings_file=settings_file)
        self.source = f"{self.PARENT}_{side.key}"
        self.MCP_MEASUREMENT = side.measurement
        self.MCP_DESCRIPTION = side.description
        self.MCP_FIELD_METADATA = dict(side.fields)


@functools.cache
def side_record_class(name):
    """Return the reader class for a side measurement's source name, or None.

    Args:
        name (str): the source name, lowercased

    Returns:
        type or None: a ``SideRecord`` subclass, the same one for every call with the name
    """
    for parent, side in side_sources():
        if name == f"{parent}_{side.key}":
            return type(
                "SideRecord",
                (SideRecord,),
                {"PARENT": parent, "SIDE": side, "MCP_FORECAST": side.future, "MCP_FORECAST_BESIDE": repr(parent)},
            )
    return None


def forecast_sources(settings):
    """Return the read-only source names forecasts are read through, one per forecasting source.

    ``<source>_forecast`` for each configured source whose class has a forecast and whose
    section switches it on, with ``forecast_hours`` or the source's switch for the values it
    publishes ahead. Read like the controls' history and
    for the same reason: the points are written by a collector under a measurement of their
    own, so there is nothing to collect under this name and it must not be in ``sources:``.
    Not offered where forecasting is off, so a name that would answer with nothing is never
    listed.

    Args:
        settings (dict): parsed settings dict

    Returns:
        list: lowercased source names
    """
    names = []
    for source in configured_sources(settings):
        try:
            cls = source_class(source)
        except ConfigError:
            continue
        section = settings.get(source)
        if cls.collects_ahead_for(section):
            names.append(source + FORECAST_SOURCE_SUFFIX)
    return names


class ForecastRecord(DataHandler):
    """Reads one source's forecasts, as a source of their own.

    Built on the forecasting source's own settings section, so it reads the same database
    the collector wrote to. Its measurement, description and field meanings come from that
    source's class and settings, which is why they are set per handler rather than as class
    attributes: one class serves every forecasting source.

    Attributes:
        MCP_LIVE_STATE (bool): False - a forecast has no live read; it is what was stored.
        MCP_FORECAST (bool): True - the newest point is in the future, so the current-state
            read refuses this source rather than reporting a forecast as the present.
    """

    MCP_LIVE_STATE = False
    MCP_FORECAST = True

    def __init__(self, parent, settings_file=None):
        """Build the reader for one forecasting source.

        Args:
            parent (str): the forecasting source, such as ``openmeteo``
            settings_file (str or None): settings path, threaded to the handler's own load

        Raises:
            ConfigError: the source is unknown, has no section, or does not forecast
        """
        super().__init__(parent, settings_file=settings_file)
        parent_class = source_class(parent)
        if parent_class.FORECAST_HEADER is None:
            raise ConfigError(f"Source {parent!r} has no forecast to read")
        self.source = parent + FORECAST_SOURCE_SUFFIX
        live = parent_class.MCP_MEASUREMENT or parent
        self.MCP_MEASUREMENT = parent_class.FORECAST_HEADER.split(",", 1)[0]
        published = parent_class.published_fields_for(self.source_settings)
        if parent_class.FORECAST_MAX_LEAD_HOURS is None:
            held = (
                f"Values {parent} publishes ahead, under their own field names: the value that will "
                f"apply from the time each point is stamped at, as published when last collected"
            )
            names = "the field"
        else:
            held = (
                f"Forecasts collected by {parent}, one field per forecast field and lead time: "
                f"<field>_forecast_<N>h is the last forecast made at least N hours before the time it is "
                f"stamped at"
            )
            names = "the forecast field"
        self.MCP_DESCRIPTION = (
            f"{held}. Stamped at the time it is for, so it lines up with the actual in "
            f"{live!r} at the same time, and the newest points are in the future. A control input "
            f"names source {parent!r} with {names}: {self.source!r} is only how these tools "
            f"offer them."
        )
        self.MCP_FIELD_METADATA = {}
        for field in published:
            meaning = {
                "kind": "gauge",
                "description": f"{field} as published ahead, for the time it is stamped at.",
            }
            unit = parent_class.MCP_FIELD_METADATA.get(field, {}).get("unit")
            if unit:
                meaning["unit"] = unit
            self.MCP_FIELD_METADATA[field] = meaning
        for field in parent_class.forecast_fields_for(self.source_settings):
            unit = parent_class.MCP_FIELD_METADATA.get(field, {}).get("unit") or parent_class.FORECAST_UNITS.get(field)
            for lead in parent_class.forecast_lead_hours_for(self.source_settings):
                meaning = {
                    "kind": "gauge",
                    "description": f"Forecast of {field}, made at least {lead} hours before the time it is stamped at.",
                }
                if unit:
                    meaning["unit"] = unit
                self.MCP_FIELD_METADATA[forecast_field_name(field, lead)] = meaning


def handler_class(source):  # noqa: DOC502
    """Return the class a readable source name is read through, without building it.

    The same dispatch as :func:`_construct`, for a caller that needs only the class's
    attributes - whether a source has a present to report, say - and not a handler.

    Args:
        source (str): the source name, any case

    Returns:
        type: the handler class

    Raises:
        ConfigError: the name is unknown
    """
    name = source.lower()
    if name == RECORD_SOURCE:
        return ControlRecord
    if name == PLAN_SOURCE:
        return PlanRecord
    if name.endswith(FORECAST_SOURCE_SUFFIX):
        return ForecastRecord
    return side_record_class(name) or source_class(name)


def _construct(source, settings_file, instance=None):  # noqa: DOC502
    """Build the handler a source name means, for the read and write tools alike.

    Args:
        source (str): the source name, any case
        settings_file (str or None): settings path, threaded to the handler's own load
        instance (str or None): which instance of the source to construct for

    Returns:
        DataHandler: the constructed handler

    Raises:
        ConfigError: the name is unknown or its settings are unusable
    """
    if source.lower() == RECORD_SOURCE:
        # Not through get_class, which knows only what can be collected - see readable_sources.
        return ControlRecord(settings_file)
    if source.lower() == PLAN_SOURCE:
        return PlanRecord(settings_file)
    if source.lower().endswith(FORECAST_SOURCE_SUFFIX):
        # Likewise: a forecast is read under its own name, from its collector's section.
        return ForecastRecord(source.lower()[: -len(FORECAST_SOURCE_SUFFIX)], settings_file)
    side = side_record_class(source.lower())
    if side is not None:
        return side(settings_file)
    return get_class(source, settings_file, instance=instance)


def _require_available(source, settings) -> None:
    """Refuse a source name the tools do not expose.

    Args:
        source (object): the source name from a tool argument
        settings (dict): parsed settings dict

    Raises:
        ToolParamError: the name is missing, not a string, or not exposed
    """
    if not isinstance(source, str) or not source.strip():
        raise ToolParamError(f"source must be a non-empty string (got {source!r})")
    available = readable_sources(settings)
    if source.lower() not in available:
        raise ToolParamError(
            f"unknown source {source!r}; available sources: {render_values(available, empty='(none)')}"
        )


def resolve_handlers(source, settings, settings_file):
    """Construct one handler per *instance* of a configured source.

    Most sources have a single target and yield one handler with ``instance=None`` -
    identical to ``resolve_handler()``. An instanced source (a Hue install with more than
    one bridge) yields one handler per bridge, so a tool can report on or act against all
    of them rather than silently seeing only the first.

    Uses ``expand_sources()``, the same function the collectors use to decide what runs, so
    the MCP surface and the collectors cannot disagree about which bridges exist.

    The caller owns every returned handler's session and must close them all (see
    :func:`close_session`) - typically in a ``finally``, since a partial failure part-way
    through the list still leaves earlier sessions open.

    Args:
        source (str): source name from a tool argument
        settings (dict): parsed settings dict
        settings_file (str or None): settings path, threaded to each handler's own load

    Returns:
        list: ``(instance, handler)`` pairs, instance None for a single-target source

    Raises:
        ToolParamError: source is missing/non-string, unknown, unusable, or - for an instanced source - has no usable
            target at all (a Hue install whose bridges have no tokens), which would otherwise return an empty result
            that looks like "no devices" rather than "not configured"
    """
    _require_available(source, settings)
    # The record is one handler reading every control, and expand_sources knows only collectors.
    if source.lower() in (RECORD_SOURCE, PLAN_SOURCE) or source.lower() in forecast_sources(
        settings
    ) + side_source_names(settings):
        units = [(source.lower(), None)]
    else:
        units = expand_sources([source.lower()], settings)
    if not units:
        raise ToolParamError(
            f"source {source!r} has no usable target configured - nothing to report on. "
            f"Run 'send-to-influx --check-config' (from a source checkout, 'johomu --check-config') for the details"
        )
    handlers = []
    try:
        for _, instance in units:
            handlers.append((instance, _construct(source, settings_file, instance=instance)))
    except ConfigError as exc:
        for _, handler in handlers:
            close_session(handler.session)
        raise ToolParamError(f"source {source!r} is not usable: {render_external(exc)}") from exc
    return handlers


def resolve_handler(source, settings, settings_file, instance=None):
    """Construct the DataHandler for a configured source.

    Raises ``ToolParamError`` if the name is not one the MCP tools expose.
    Case-insensitive, matching the collector factory. The caller owns the returned
    handler's session and must close it (see :func:`close_session`).

    Args:
        source (str): source name from a tool argument
        settings (dict): parsed settings dict
        settings_file (str or None): settings path, threaded to the handler's own load
        instance (str or None): which instance of the source to construct for - a Hue bridge
            host, or None for a single-target source (and, for Hue, the first configured bridge)

    Returns:
        DataHandler: a constructed subclass instance for that source

    Raises:
        ToolParamError: source is missing/non-string, unknown, unusable, or named an instance that is not configured
    """
    _require_available(source, settings)
    if instance is not None and source.lower() not in INSTANCED_SOURCES:
        # A single-target source ignores its instance entirely - mcp_tag_filters() does not
        # consult it - so without this the value is accepted, the read runs *unscoped*, and
        # the caller is left believing it was narrowed. Refusing here rather than in each
        # tool is what makes it safe by default: this is the one function every read and
        # write tool constructs through, so a future tool that grows an instance-ish
        # parameter inherits the check instead of having to remember it.
        raise ToolParamError(
            f"source {source!r} has a single target, so it cannot be scoped to {instance!r}. "
            f"Sources with separate targets: {render_values(INSTANCED_SOURCES, empty='(none)')}"
        )
    try:
        handler = _construct(source, settings_file, instance=instance)
    except ConfigError as exc:
        raise ToolParamError(f"source {source!r} is not usable: {render_external(exc)}") from exc

    if instance is not None:
        # Force the instance to resolve now. Construction does not touch it, so an
        # unconfigured one would otherwise be accepted here and surface much later - as a
        # raw ConfigError from deep inside schema building, bypassing the ToolParamError
        # wrapping the MCP layer relies on to distinguish a caller mistake from a transport
        # failure, and leaking this handler's session because the caller never receives it.
        # mcp_tag_filters() is the resolution point (Hue looks its bridge up there), so
        # calling it is what turns "wrong bridge" into an immediate, clean refusal.
        try:
            handler.mcp_tag_filters()
        except ConfigError as exc:
            close_session(handler.session)
            raise ToolParamError(f"source {source!r} is not usable: {render_external(exc)}") from exc
    return handler
