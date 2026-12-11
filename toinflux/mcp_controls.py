"""The control loops over MCP: what this installation controls, whether it is, and editing it.

Two tiers behind two switches. ``controls.enabled`` registers the read tools -
``list_controls`` for what is stored and what is running, ``get_control`` for one document as
held on disk, and ``get_control_schema`` for the format itself. ``controls.mcp_write`` then
adds ``save_control``, ``set_control_enabled`` and ``delete_control``. Neither switch implies
the other: running the loops an operator wrote is not the same act as handing a model
authorship of them, and an authored control actuates devices unattended for as long as it
exists.

Both tiers are registered only where their switch is on, because a capability that is
switched off should be absent from the advertised surface rather than present and refusing -
a tool a model can see is a tool it will try, and a refusal costs a round trip to learn what
the tool list could have said for free.

**Absence cannot explain itself, so something else has to.** With the write tools
unregistered, a model has no way to tell "this installation has not enabled writing" from
"this build cannot write controls", and the two call for completely different answers to the
user. ``get_control_schema`` therefore reports the write state and names the setting - see
:func:`_writing_availability`. It is the tool a model must call before composing a control
anyway, so the fact arrives exactly when it is needed and costs nothing when it is not.

**The schema is here rather than behind the write flag**, even though its reason for
existing is to serve writing. An installation where nothing may write controls can still be
asked for a document to paste in by hand, or to explain one already written - and the format
is not a secret in any case.

**Reading is not behind the write flag.** A control document holds no secrets: it says
what is held at what, and which devices move. Being able to ask "what is this install
controlling, and is it actually running" is most of the value, and gating it behind the
same switch that permits a model to *change* a heating loop would mean nobody could look
without also granting that.

**The supervisor is passed in rather than looked up.** It lives in a thread of this same
process, so this is an ordinary method call and not an RPC - but the MCP server can also
run with no supervisor at all (controls switched off, or every stored control unusable),
and that is a third answer rather than "not running". A caller told a control is stopped
when in truth nothing was asked would go looking for a crash that never happened.
"""

__author__ = "Gavin Lucas"
__copyright__ = "Copyright (C) 2026 Gavin Lucas"
__license__ = "MIT"

import datetime
import logging
import time
import threading


from toinflux.controls import (
    control_warnings,
    CLOCK_FIELDS,
    CLOCK_SOURCE,
    CONTROL_EXAMPLES,
    TUNING_NOTES,
    actuators_owned,
    enabled_owner_of,
    CONTROL_KEY_HELP,
    CONTROL_RULE_SLOTS,
    SETPOINT_NAME,
    STARTING_OUTPUT_NOTES,
    BUILT_IN_SAFE_STATES,
    REQUIRED_CONTROL_KEYS,
    control_dir,
    device_identity,
    held_by_minimum,
    parameter_devices,
    control_writes_enabled,
    controls_enabled,
    load_control,
    load_control_moves,
    load_stored_control,
    require_valid_control_name,
    section,
    upgrade_layout,
    validate_control,
)

# Aliased on import: each of these shares a name with the tool that wraps it, and the tool
# has to keep that name because it is the advertised surface.
from toinflux.control_record import RECORD_SOURCE, record_destination
from toinflux.controls import delete_control as remove_stored_control
from toinflux.controls import list_controls as stored_control_names
from toinflux.controls import save_control as store_control
from toinflux.exceptions import ConfigError, ToolParamError
from toinflux.general import load_settings, render_external
from toinflux.mcp_common import configured_sources, register_tool

# One writer at a time across the control-write tools. Each of them is a read-modify-write -
# `set_control_enabled` most obviously, but `save_control` also reads the stored document to
# report what changed - and the MCP SDK runs them on anyio worker threads, so two calls can
# interleave. Without this, a `set_control_enabled` that loaded before a `save_control` stored
# would write its stale copy afterwards and silently undo the edit, breaking the narrow tool's
# one promise: that it changes `enabled` and nothing else.
#
# A plain lock rather than per-control, because the set is tiny, the operations are
# sub-millisecond file writes, and a lock per name is a map that has to be reaped. It does not
# reach a hand-edit made outside the process; `save_control`'s atomic rename is what keeps a
# reader from seeing a half-written file there.
_WRITE_LOCK = threading.Lock()


def _supervision_by_name(supervisor):
    """Return name -> the supervisor's account of that control, or None where there is none.

    Args:
        supervisor (Supervisor or None): the running supervisor, where there is one

    Returns:
        dict or None: name to :class:`~toinflux.supervision.ControlStatus`, or None where
        nothing is supervising - which is a different answer from an empty mapping, and
        the reason this does not simply return ``{}``
    """
    if supervisor is None:
        return None
    return {status.name: status for status in supervisor.status()}


def _describe(name, settings_file, supervision, settings=None):
    """Return one control's entry for the list, including why it cannot be used.

    A control that cannot be read, or that reads and is the wrong shape, is reported rather
    than omitted. Left out, it would read as "no such control" to a caller that had just
    been told the name by somebody else, and the next question would be about the wrong
    thing entirely.

    **The shaped fields are only read once the document has been validated.** A document
    that parses as YAML can still be any shape at all - ``output`` a string, ``devices`` a
    number - and the store guarantees only that it is a mapping. Reaching into one of those
    raises an AttributeError or a TypeError, which here would take out the whole listing
    for every *other* control as well: one bad document becoming everybody's outage, which
    is the failure this subsystem is organised against.

    **Supervision is reported whatever the document says.** A control whose file was edited
    into nonsense a minute ago is still running the document it started with, and "this is
    unusable" and "this is currently actuating your heaters" are both true and the second
    is the more urgent.

    Args:
        name (str): the control's name
        settings_file (str or None): the settings path the process was started with
        supervision (dict or None): name to status, or None where nothing is supervising
        settings (dict or None): the parsed settings, read once by the caller for the whole
            listing rather than once per control

    Returns:
        dict: the control's entry
    """
    entry: dict = {"name": name}
    entry.update(_supervision_of(name, supervision))
    try:
        document = load_control(name, settings_file)
    except ConfigError as exc:
        entry["readable"] = False
        entry["error"] = repr(exc)
        return entry
    entry["readable"] = True
    errors = validate_control(name, document, settings)
    entry["valid"] = not errors
    if errors:
        entry["errors"] = errors
        return entry
    entry["enabled"] = document.get("enabled", True)
    entry["devices"] = sorted(section(document, "devices"))
    entry["cycle_seconds"] = section(document, "output").get("cycle_seconds")
    return entry


def _supervision_of(name, supervision):
    """Return what the supervisor has to say about one control, in its own right.

    Separated from reading the document because the two are independent: a control can be
    running from a document that has since been edited into nonsense, and the answer to
    "is it actuating" does not depend on the answer to "can this file be used".

    Args:
        name (str): the control's name
        supervision (dict or None): name to status, or None where nothing is supervising

    Returns:
        dict: the supervision fields for this control's entry
    """
    if supervision is None:
        # Not false: nothing is watching, so nothing knows. See the module docstring.
        return {"running": None}
    status = supervision.get(name)
    if status is None:
        # Stored but not supervised, which is what a control added since the collector
        # started looks like where no reload has reached the supervisor yet, and what an
        # unusable one looks like because the supervisor skipped it.
        return {"running": False, "supervised": False}
    fields = {
        "supervised": True,
        "running": status.running,
        "pid": status.pid,
        "failures": status.failures,
    }
    if status.silent_for is not None:
        fields["silent_for_seconds"] = round(status.silent_for, 1)
    if status.restart_in is not None:
        fields["restart_in_seconds"] = round(status.restart_in, 1)
    return fields


def register_control_tools(server, settings, settings_file=None, supervisor=None):
    """Register the read-only control tools, where the control subsystem is switched on.

    Args:
        server (MCPServer): the MCPServer instance
        settings (dict): the parsed settings document
        settings_file (str or None): the settings path the process was started with
        supervisor (Supervisor or None): the running supervisor, where there is one

    Returns:
        MCPServer: the same server, for chaining
    """
    from mcp.types import ToolAnnotations

    import anyio

    if not controls_enabled(settings):
        # Absent rather than refusing: see the module docstring.
        return server
    # Deliberately not "(read-only)": the write tools may be registered a few lines below,
    # and an operator reading the journal should not be told read-only and then told
    # otherwise. What is read-only is this half, and the next line says what the other is.
    logging.info("MCP control read tools enabled")

    @register_tool(
        server,
        title="List Control Loops",
        annotations=ToolAnnotations(read_only_hint=True, open_world_hint=False),
    )
    async def list_controls() -> dict:  # noqa: DOC201
        """List this installation's control loops: each one's name, whether it is enabled,
        the devices it actuates, its cycle length, and whether its process is running right
        now.

        A control is a closed loop that holds something at a target by switching devices -
        a room at a temperature, say. This describes the loops themselves; to read what a
        device is doing at this moment use `get_current_state`, and for a control's full
        stored document including its rules and gains use `get_control`.

        `running` has three values, and the third is not a failure: `true` and `false` mean
        the supervisor knows, while `null` means nothing is supervising and so nothing can
        say - which happens when the subsystem is on but no control could be started.
        `supervised: false` on a control that is stored means the supervisor has not taken
        it on yet.

        A control that cannot be used is listed rather than omitted, so a name you were
        given does not simply vanish: `readable: false` with the reason where the file will
        not parse, or `valid: false` with `errors` where it parses and is the wrong shape.
        Either way its supervision fields are still reported, because a control whose file
        was edited into nonsense is still running the document it started with. Reads
        stored files and changes nothing.
        """
        return await anyio.to_thread.run_sync(_list_controls_result, settings_file, supervisor)

    @register_tool(
        server,
        title="Get Control Loop State",
        annotations=ToolAnnotations(read_only_hint=True, open_world_hint=False),
    )
    async def get_control_state(name: str) -> dict:  # noqa: DOC101,DOC103,DOC108,DOC201
        """Report what a running control has worked out: its PID's integral, and what each
        device was last commanded to and when.

        Read it before concluding a demand is misbehaving: an output falling while the input
        is off target is usually the integral, invisible from outside.

        `matches_document` is false once the control has been edited; `started_from` is what
        the integral began from. `held_by_minimum` names devices inside their
        `min_transition_seconds`, so commanded what they already have.

        `history` names where its cycles are recorded, for `query_history`.

        `plan` (null without one): `planning`, and where false the `reason`, otherwise only
        logged; since when, when it last planned and how far ahead, as epoch seconds.
        Written each cycle it acts. `model_bias`: model error per hour.

        Fails where there is no such control. Reads stored files and changes nothing. See
        `get_control` for the document and `list_controls` for what is running.
        """
        return await anyio.to_thread.run_sync(_control_state_result, name, settings_file, supervisor)

    _register_device_summary(server, settings, settings_file)
    _register_model_fit(server, settings, settings_file)

    @register_tool(
        server,
        title="Get Control Loop",
        annotations=ToolAnnotations(read_only_hint=True, open_world_hint=False),
    )
    async def get_control(name: str) -> dict:  # noqa: DOC101,DOC103,DOC108,DOC201
        """Return one control loop's stored document exactly as held on disk: its inputs,
        its PID gains, its setpoint and gating rules, its stage ladder and its devices.

        Get the name from `list_controls` first, which also says whether the control is
        running. This is the configuration rather than the live state; for what the devices
        are doing now use `get_current_state`.

        An unknown name, or one the store will not accept as a filename, is an error naming
        the control asked for. So is a document that is present but will not parse - which
        `list_controls` reports as `readable: false` rather than failing, so list first if
        you are not sure the name exists. This is what the control was told to do; for what it
        has since worked out - its integral, and what each device was last set to - use
        `get_control_state`. Reads a stored file and changes nothing.
        """
        return await anyio.to_thread.run_sync(_get_control_result, name, settings_file)

    @register_tool(
        server,
        title="Get Control Loop Format",
        annotations=ToolAnnotations(read_only_hint=True, open_world_hint=False),
    )
    async def get_control_schema() -> dict:  # noqa: DOC201
        """Return the format of a control loop document: every permitted key with what it
        means, which keys are required, every slot that holds a rule, the language a slot may
        use, the safe states, which of this installation's sources can be read as inputs and
        which can switch devices, and a complete worked example that is known to be valid.

        Read this before composing a control. The rule language is small and deliberate -
        arithmetic over numbers, a fixed table of functions, no strings and no attribute
        access - and a rule naming an input the document does not declare is refused rather
        than ignored, so guessing the format costs a round trip per mistake.

        The example is the one the project tests itself against, so it is valid by
        construction rather than by having been checked once. Use `list_controls` for what
        this installation already has and `get_control` for one of those documents.

        Reads settings and constants, contacts no device, and changes nothing. It cannot
        fail on a control, because it describes the format rather than any stored document.
        """
        return await anyio.to_thread.run_sync(_control_schema_result, settings, settings_file, supervisor)

    if not control_writes_enabled(settings):
        # Absent rather than refusing, as above - and get_control_schema says so, because
        # absence alone cannot tell a model which of the two reasons it is looking at.
        return server
    # INFO, not WARNING. This is the configuration the operator asked for, and a warning
    # about a deliberate setting is noise that teaches people to skim warnings. The
    # neighbouring grant says the same thing the same way: `mcp_write.py` logs "MCP
    # device-write tools enabled for: ..." at INFO, and that one lets a model switch a real
    # heater on this second. WARNING is kept for a configuration that will not do what was
    # asked - `mcp_write.py` uses it for a source that is write-enabled with no tools wired.
    logging.info(
        "MCP control-write tools enabled: a client may create, change and delete control loops (controls.mcp_write)"
    )

    @register_tool(
        server,
        title="Save Control Loop",
        # Not idempotent, though the file would end up identical: a second save requests
        # another reload, and a reload stops a running control, makes its devices safe and
        # starts it again. Repeating the call moves heaters. `set_control_enabled` below is
        # idempotent for the opposite reason - it returns early when nothing would change.
        annotations=ToolAnnotations(
            read_only_hint=False, destructive_hint=True, idempotent_hint=False, open_world_hint=False
        ),
    )
    async def save_control(name: str, document: dict) -> dict:  # noqa: DOC101,DOC103,DOC108,DOC201
        """Store a control loop document under `name`, replacing any control of that name,
        and put it into effect at once.

        Call `get_control_schema` first: the whole document is checked before anything is
        written. An invalid one is refused and changes nothing, and every problem comes back
        at once.

        An enabled control actuates devices from its next cycle, without a restart. To store
        one without running it, save it with `enabled: false` and turn it on later with
        `set_control_enabled`.

        Replacing a running control stops it, makes its devices safe and starts the new
        document: an edit is a restart, not a change applied mid-cycle.

        To change one thing about a control that exists, read it with `get_control`, alter
        that key and send the whole document back. Composing a replacement from memory is
        what silently rewrites a stage ladder. Replacing one returns a `changed` object:
        `sections` is everything that differs, `device_plan` the subset deciding which
        devices are commanded and when. An unexpected entry there means you changed more
        than you meant to. `warnings` says what is valid but likely unintended.

        A document in the 7.0 layout is stored in the current one, meaning the same, and
        `warnings` lists each key moved: saving back what `get_control` returned converts it.
        """
        return await anyio.to_thread.run_sync(_save_control_result, name, document, settings_file, supervisor)

    @register_tool(
        server,
        title="Enable Or Disable Control Loop",
        annotations=ToolAnnotations(
            read_only_hint=False, destructive_hint=True, idempotent_hint=True, open_world_hint=False
        ),
    )
    async def set_control_enabled(name: str, enabled: bool) -> dict:  # noqa: DOC101,DOC103,DOC108,DOC201
        """Turn one stored control loop on or off, leaving the rest of its document alone.

        Enabling starts the control on its next cycle; disabling stops it and makes its
        devices safe rather than leaving them wherever the last cycle put them. Both take
        effect without restarting the service. An unknown control is an error.

        Unlike `save_control` it cannot change what a control does, only whether it does
        it: use it to park a loop, or to commission one saved with `enabled: false`. A
        document in the 7.0 layout is stored in the current one, as `warnings` says.

        Already in the requested state is success, not an error, and says so. Use
        `list_controls` for the names and which are on.
        """
        return await anyio.to_thread.run_sync(_set_enabled_result, name, enabled, settings_file, supervisor)

    @register_tool(
        server,
        title="Delete Control Loop",
        annotations=ToolAnnotations(
            read_only_hint=False, destructive_hint=True, idempotent_hint=False, open_world_hint=False
        ),
    )
    async def delete_control(name: str) -> dict:  # noqa: DOC101,DOC103,DOC108,DOC201
        """Delete one stored control loop by name, permanently, and stop it if it is running.

        The document is removed from disk and cannot be recovered from here. Its process is
        stopped and it makes its devices safe rather than leaving them wherever the last
        cycle put them.

        `name` is required and there is no default: this deletes exactly the control named
        and never "the current one". Deleting a control that does not exist is an error
        rather than a silent success, so a mistyped name is reported rather than appearing
        to have worked.

        To stop a control without losing it, use `set_control_enabled` instead. Read it with
        `get_control` first if you may want to recreate it.
        """
        return await anyio.to_thread.run_sync(_delete_control_result, name, settings_file, supervisor)

    return server


def _usable_sources(settings):
    """Return which configured sources a control may read from, and which it may switch.

    Read from the handler classes without constructing one: building a handler loads and
    validates settings and opens a session, and this answers a question about the class.

    **What this installation collects, not what this build knows how to collect.** An input
    is read from stored data, so a source nothing collects has nothing to read - offering it
    would be describing a different installation. ``configured_sources`` is the same list the
    collectors run and the other MCP tools expose, reused rather than reimplemented: it
    lowercases, drops a non-string entry, and answers "nothing" for an absent ``sources:``,
    and a second reading of that setting here would eventually disagree with it.

    A configured source this build does not know is skipped rather than reported - it cannot
    be used either way, and ``--check-config`` is where an operator is told about it.

    Args:
        settings (dict): the parsed settings document

    Returns:
        dict: the source names readable as inputs, those able to actuate a device, and the
        built-in input sources with their fields
    """
    from toinflux.exceptions import ConfigError as _ConfigError
    from toinflux.general import source_class

    readable, actuating = [], []
    for name in sorted(configured_sources(settings)):
        try:
            handler = source_class(name)
        except _ConfigError:
            continue
        readable.append(name)
        if getattr(handler, "MCP_ACTUATES_DEVICES", False):
            actuating.append(name)
    # Built in rather than collected, so not in the list above, which is what this
    # installation stores; offered on every installation, with what each field means.
    return {
        "readable_as_inputs": readable,
        "can_switch_devices": actuating,
        "built_in_inputs": {CLOCK_SOURCE: dict(CLOCK_FIELDS)},
    }


def _control_state_result(name, settings_file=None, supervisor=None):
    """Assemble what a running control currently knows, off the event loop.

    **Read from the file the control writes rather than asked of the control itself.** The
    PID lives in a child process and the MCP server does not, so the alternative would be
    inventing a channel between them - and the child already writes this down every cycle so
    that a restart does not lose it. The state is therefore at most one cycle old, which is
    the same freshness anything else here reports.

    Args:
        name (str): the control to describe
        settings_file (str or None): the settings path the process was started with
        supervisor (Supervisor or None): the running supervisor, where there is one

    Returns:
        dict: the tool's result

    Raises:
        ToolParamError: there is no such control
    """
    from toinflux.controller import Controller
    from toinflux.transitions import TransitionLog, usable_number

    try:
        document = load_control(name, settings_file)
    except ConfigError as exc:
        raise ToolParamError(f"control {name!r} cannot be read: {render_external(exc)}") from exc
    log = TransitionLog(name, settings_file)
    now = time.time()
    entry: dict = {"control": name, **_supervision_of(name, _supervision_by_name(supervisor))}

    fingerprint = None
    if not validate_control(name, document):
        fingerprint = Controller(document).fingerprint
    stored = log.loop
    if stored.get("integral") is not None:
        entry["loop"] = {
            "integral": stored["integral"],
            "recorded_at": stored.get("at"),
            # Through the log's own reader, which refuses a moment it cannot measure against.
            # Fed raw, a hand-edited `pid.at` holding a list raised TypeError here and turned
            # a documented result into an internal error.
            "age_seconds": log.loop_age(now=now),
            # The question a reader actually has: would a restart keep this, or start over?
            "matches_document": fingerprint is not None and stored.get("fingerprint") == fingerprint,
            # How the integral began the current stretch of control, and from what. Passed
            # through only where it is one of the values the controller writes, because this
            # is a hand-editable file and the value reaches a model.
            "started_from": (
                stored.get("started_from")
                if stored.get("started_from") in ("resumed", "plan", "starting_output", "zero")
                else None
            ),
            "starting_integral": (
                stored["starting_integral"] if usable_number(stored.get("starting_integral")) else None
            ),
        }
    else:
        entry["loop"] = None

    minimum_for = Controller(document).min_transition_for if fingerprint is not None else None
    # Coerced, not trusted: this tool reads a document that may have been hand-edited, and
    # it validates only to decide whether a fingerprint is meaningful. A `devices:` holding a
    # list would otherwise reach `parameter_devices` and come back as an AttributeError,
    # which is an internal error where the tool documents a ToolParamError.
    declared = document.get("devices")
    declared = declared if isinstance(declared, dict) else {}
    devices = tuple(declared)
    entry["devices"] = {
        device: {
            "state": record.get("state"),
            # **The scale the state is on, because the number means nothing without it.** A
            # driven device's 40 is forty percent or forty kelvin depending on this, and a
            # client reading the state has no other way to tell.
            #
            # The scale it was *recorded* against, not the document's current one: after an
            # edit those differ, and it is the recorded value a client is trying to read.
            # Taken from the identity, which is the declaration as it stood at the time.
            "parameter": dict(record.get("for") or ()).get("parameter"),
            "changed_at": record.get("at"),
            "age_seconds": _age(record.get("at"), now),
            # A safe state overrides min_transition_seconds in both directions, so a device
            # marked this way is free to move whatever its clock says.
            "forced": bool(record.get("forced")),
        }
        for device, record in sorted(log.entries.items())
    }
    # **The same test the loop applies, not just the clock.** `_hold` refuses to pin a device
    # whose recorded parameter is not the one the document now drives it by, because the value
    # is on a scale that no longer means anything - so after such an edit the next cycle will
    # move that device whatever its timer says. Reporting it as held would describe a restraint
    # that is not going to happen.
    # The same call the loop makes, identities and all, so this cannot report a restraint the
    # next cycle will not honour. It used to ask the question separately, which is how the two
    # came to disagree.
    held = (
        log.frozen(
            minimum_for,
            devices,
            now=now,
            identities={name: device_identity(spec) for name, spec in declared.items()},
        )
        if minimum_for is not None
        else set()
    )
    driven = parameter_devices(declared)
    entry["held_by_minimum"] = sorted(held_by_minimum(held, driven, log.states()))
    entry["plan"] = _plan_status(document, log.plan, now, valid=fingerprint is not None)
    if entry["plan"] is not None:
        entry["plan"]["model_bias"] = _bias_status(document, log.bias, now, valid=fingerprint is not None)
    entry["history"] = _history_of(name, settings_file)
    return entry


#: The longest planner reason passed on. The process writes its own, but the file is
#: hand-editable and what is read from it reaches a model.
_MAX_PLAN_REASON = 1000


def _plan_status(document, stored, now, valid):
    """Return what a control's planner last reported, for a control with a plan.

    Each value is passed on only where it has the type the process writes, because the file is
    hand-editable and the result reaches a model. A reason longer than :data:`_MAX_PLAN_REASON`
    is cut and says so.

    Args:
        document (dict): the control document
        stored (dict): the log's ``plan`` section, as written
        now (float): epoch seconds now
        valid (bool): whether the document validates; only then is it digested, since a
            hand-edited one can hold what the digest cannot serialise, and no process can be
            running it to have written a matching report

    Returns:
        dict or None: the report, None for a control without a plan section
    """
    from toinflux.controller import document_digest
    from toinflux.lookahead import PLAN_KEY
    from toinflux.transitions import usable_number

    if document.get(PLAN_KEY) is None:
        return None

    def moment(key):
        value = stored.get(key)
        return float(value) if usable_number(value) else None

    planning = stored.get("planning")
    reason = stored.get("reason")
    if isinstance(reason, str) and len(reason) > _MAX_PLAN_REASON:
        # Said, so a model does not read the start of a reason as the whole of it.
        reason = f"{reason[:_MAX_PLAN_REASON]}... (cut short: {len(reason)} characters in all)"
    return {
        "planning": planning if isinstance(planning, bool) else None,
        "reason": reason if isinstance(reason, str) else None,
        "since": moment("since"),
        "last_planned_at": moment("last_planned_at"),
        "reaches": moment("reaches"),
        "reported_at": moment("at"),
        "age_seconds": _age(stored.get("at"), now),
        "matches_document": valid and stored.get("document") == document_digest(document),
    }


def _bias_status(document, stored, now, valid):
    """Return a planned control's stored estimate of how far its model is off its plant.

    Kept in the state file and otherwise seen only on the ``control`` points, so a control
    recording nowhere would have no way to show it.

    Args:
        document (dict): the control document
        stored (dict): the log's ``bias`` section, as written
        now (float): epoch seconds now
        valid (bool): whether the document validates; only then is it fingerprinted

    Returns:
        dict or None: the estimate, None where none is stored or it is not a number
    """
    from toinflux.controller import bias_fingerprint
    from toinflux.transitions import usable_number

    if not usable_number(stored.get("value")):
        return None
    at = stored.get("at")
    return {
        "per_hour": float(stored["value"]),
        "recorded_at": float(at) if usable_number(at) else None,
        "age_seconds": _age(at, now),
        # Not judged for age: the control resumes it after any gap, so only the document decides.
        "matches_document": valid and stored.get("fingerprint") == bias_fingerprint(document),
    }


def _register_device_summary(server, settings, settings_file):
    """Register the tool that summarises a control's devices from its recorded history.

    Apart from the rest of the read tier to keep ``register_control_tools`` within the
    project's complexity limit. Registered under the same switch, and only where
    ``controls.db`` is set.

    Args:
        server (MCPServer): the MCPServer instance
        settings (dict): the parsed settings document
        settings_file (str or None): the settings path the process was started with
    """
    from mcp.types import ToolAnnotations

    import anyio

    # Only where there is a history to summarise: offered without one, every call would refuse.
    if record_destination(settings):

        @register_tool(
            server,
            title="Summarise Control Devices",
            annotations=ToolAnnotations(read_only_hint=True, open_world_hint=False),
        )
        async def get_control_devices(  # noqa: DOC101,DOC103,DOC108,DOC201
            name: str, start: str = "-24h", end: str = "now"
        ) -> dict:
            """Summarise what each of a control's devices was commanded to over a period: for a
            switched device the share of active time it was on, for a driven one the mean, lowest
            and highest value it was set to, and for every device how often it changed and how
            often `min_transition_seconds` held it - did not allow it to change. Changes while held
            mean no rung kept it still, so it was moved anyway.

            For tuning the ladder rather than the gains: which device does the work, whether one
            switches too often, whether a value sits at the end of its range. The loop's terms over
            time are `query_history`, at the `history` that `get_control_state` names; what a
            device is doing now is `get_current_state`.

            `start` and `end` take `now`, an offset such as `-7d`, or an ISO 8601 time. Only cycles
            the control acted in are counted. Fails where the name is invalid, `controls.db` is not
            set, or InfluxDB cannot be reached. Reads InfluxDB and changes nothing.
            """
            return await anyio.to_thread.run_sync(_control_devices_result, name, start, end, settings_file)


def _register_model_fit(server, settings, settings_file):
    """Register the tool that fits a model of a control's plant from its recorded history.

    Registered under the read switch, and only where ``controls.db`` is set: the fit reads
    nothing else, so without the record every call could only refuse.

    Args:
        server (MCPServer): the MCPServer instance
        settings (dict): the parsed settings document
        settings_file (str or None): the settings path the process was started with
    """
    from mcp.types import ToolAnnotations

    import anyio

    if record_destination(settings):

        @register_tool(
            server,
            title="Fit Control Plant Model",
            annotations=ToolAnnotations(read_only_hint=True, open_world_hint=False),
        )
        async def fit_control_model(  # noqa: DOC101,DOC103,DOC108,DOC201
            name: str,
            start: str = "-14d",
            end: str = "now",
            fields: list[str] | None = None,
            extra_inputs: dict[str, dict] | None = None,
        ) -> dict:
            """Fit a model of how a control's reading responds to its devices and inputs, from
            its recorded cycles, and measure how well it predicts.

            Per hour: rate = constant + self * reading + sum(devices[device] * output) +
            sum(inputs[input] * value). Output is a switched device's share of the cycle on (0
            to 1), or a driven one's value. A positive device coefficient raises the reading, a
            negative one lowers it; `rungs` gives each rung's rate and the level it suggests.
            `model` is the control's `model` section as it should be saved.

            `fields`: declared input names to fit against; default every input except the
            clock and what `controls` reads. `extra_inputs`: name -> input declaration, for an
            undeclared field. `start`/`end`: `now`, an offset such as `-14d`, or ISO 8601.

            The last quarter is held out: `prediction` gives the one-step and free-run error
            there, in the reading's units, beside a no-change baseline a useful model beats.
            `evidence: false` in `terms` marks a term to drop.

            Refuses, saying what is missing: `controls.db` unset, too few cycles that ran the
            loop, a device or input that never varied or moved in step with another, an input
            with no history. Raw cycles: `query_history`; device shares: `get_control_devices`.
            Reads InfluxDB and changes nothing.
            """
            return await anyio.to_thread.run_sync(
                _fit_model_result, name, start, end, fields, extra_inputs, settings_file
            )


def _fit_model_result(name, start, end, fields=None, extra_inputs=None, settings_file=None):  # noqa: DOC503
    """Fit a control's plant model over a period, off the event loop.

    Args:
        name (str): the control
        start (str): the period's start, as ``parse_time_bound`` reads it
        end (str): the period's end
        fields (list or None): declared input names to fit against, or None for the default
        extra_inputs (dict or None): name -> input declaration for undeclared fields
        settings_file (str or None): the settings path the process was started with

    Returns:
        dict: the fit, with the control and the period it covers

    Raises:
        ToolParamError: the name or period is invalid, or the history cannot support a fit
        ConfigError: the control does not exist or its document cannot be read
    """
    from toinflux.mcp_read import _rfc3339, parse_time_bound
    from toinflux.plant_model import fit_control_model

    try:
        require_valid_control_name(name)
    except ConfigError as exc:
        raise ToolParamError(render_external(exc)) from exc
    settings = load_settings(settings_file)
    if not record_destination(settings):
        # Also refused at registration; this is for a settings file edited since startup.
        raise ToolParamError(f"no control's history is recorded: set {RECORD_SOURCE}.db in the settings to keep it")
    if extra_inputs is not None and not isinstance(extra_inputs, dict):
        raise ToolParamError(f"extra_inputs must map a name to an input declaration, got {extra_inputs!r}")
    document = load_control(name, settings_file)
    now = datetime.datetime.now(datetime.timezone.utc)
    start_at, end_at = parse_time_bound(start, now=now), parse_time_bound(end, now=now)
    if start_at >= end_at:
        raise ToolParamError(f"start ({_rfc3339(start_at)}) must be before end ({_rfc3339(end_at)})")
    result = fit_control_model(
        name, document, settings, settings_file, start_at.timestamp(), end_at.timestamp(), fields, extra_inputs
    )
    result = {"control": name, "start": _rfc3339(start_at), "end": _rfc3339(end_at), **result}
    if control_writes_enabled(settings):
        # Named in the result rather than the description, because it is registered only with
        # controls.mcp_write.
        result["apply_with"] = "save_control"
    return result


def _control_devices_result(name, start, end, settings_file=None):
    """Summarise a control's device points over a period, off the event loop.

    **Aggregated in InfluxDB, and summarised rather than listed.** A day of one-minute cycles is
    1,440 points a device; what a caller tuning the ladder needs from them is a handful of
    figures each, and a series that size would crowd out the reasoning it was fetched for.
    Grouped by ``parameter`` as well as ``device`` so a device whose document moved it to
    another scale is reported once per scale rather than averaged across both.

    Args:
        name (str): the control
        start (str): the period's start, as ``parse_time_bound`` reads it
        end (str): the period's end
        settings_file (str or None): the settings path the process was started with

    Returns:
        dict: the tool's result

    Raises:
        ToolParamError: the name is invalid, the period is, or nothing is recorded
    """
    from toinflux.control_record import DEVICE_MEASUREMENT, DEVICE_TAG, PARAMETER_TAG, RECORD_TAG, ControlRecord
    from toinflux.influx import _quote_identifier, _quote_string_literal, run_query
    from toinflux.mcp_common import close_session
    from toinflux.mcp_read import _rfc3339, parse_time_bound

    try:
        require_valid_control_name(name)
    except ConfigError as exc:
        raise ToolParamError(render_external(exc)) from exc
    database = record_destination(load_settings(settings_file))
    # Also refused at registration, where the tool is not offered without the record; this is
    # for a settings file edited since the server started.
    if not database:
        raise ToolParamError(f"no control's devices are recorded: set {RECORD_SOURCE}.db in the settings to keep them")
    now = datetime.datetime.now(datetime.timezone.utc)
    start_at, end_at = parse_time_bound(start, now=now), parse_time_bound(end, now=now)
    if start_at >= end_at:
        raise ToolParamError(f"start ({_rfc3339(start_at)}) must be before end ({_rfc3339(end_at)})")
    where = (
        f"time >= {_quote_string_literal(_rfc3339(start_at))} AND time <= {_quote_string_literal(_rfc3339(end_at))} "
        f"AND {_quote_identifier(RECORD_TAG)} = {_quote_string_literal(name)}"
    )
    source = f"FROM {_quote_identifier(DEVICE_MEASUREMENT)} WHERE {where}"
    group = f"GROUP BY {_quote_identifier(DEVICE_TAG)}, {_quote_identifier(PARAMETER_TAG)}"
    handler = ControlRecord(settings_file)
    try:
        influx = handler.settings["influx"]
        totals = run_query(
            handler.session,
            influx,
            database,
            'SELECT count("seconds") AS cycles, sum("seconds") AS seconds, sum("on_seconds") AS on_seconds, '
            'mean("value") AS mean, min("value") AS min, max("value") AS max, sum("changes") AS changes '
            f"{source} {group}",
        )
        # A second query because InfluxQL cannot aggregate a boolean: counting the held cycles
        # is a filter on the field rather than a function of it. The changes inside it are the
        # minimum overridden, which the totals cannot separate from ordinary changes.
        held = run_query(
            handler.session,
            influx,
            database,
            f'SELECT count("seconds") AS held, sum("changes") AS changes {source} AND "held" = true {group}',
        )
    finally:
        close_session(handler.session)
    held_by = {_series_key(series): _first_row(series) for series in held}
    devices = [_device_summary(series, held_by.get(_series_key(series), {})) for series in totals]
    result = {
        "control": name,
        "start": _rfc3339(start_at),
        "end": _rfc3339(end_at),
        "devices": sorted(devices, key=lambda entry: (entry["device"], entry.get("parameter") or "")),
    }
    if not devices:
        # Empty is an answer here, not a failure: a control that was off all period acted in no
        # cycle. Said, because it reads the same as a control that has never recorded devices.
        result["note"] = (
            "no device points in this period: the control did not act in it, or its history "
            "predates per-device recording"
        )
    return result


def _series_key(series):
    """Return the (device, parameter) a summary series belongs to.

    Args:
        series (QuerySeries): one series of a query grouped by device and parameter

    Returns:
        tuple: device name and parameter, the parameter empty for a switched device
    """
    return series.tags.get("device", ""), series.tags.get("parameter", "")


def _first_row(series):
    """Return an aggregate series' only row as a column -> value mapping.

    Args:
        series (QuerySeries): a series from an aggregate query without a time grouping

    Returns:
        dict: column name -> value, empty where the series has no rows
    """
    if not series.values:
        return {}
    return dict(zip(series.columns, series.values[0]))


def _device_summary(series, held):
    """Shape one device's aggregates into what a caller tuning the ladder reads.

    Args:
        series (QuerySeries): the device's row of totals
        held (dict): ``held``, its cycles its minimum held, and ``changes``, the changes made
            in them; empty where it was never held

    Returns:
        dict: the device's summary
    """
    device, parameter = _series_key(series)
    row = _first_row(series)
    cycles = row.get("cycles") or 0
    seconds = row.get("seconds") or 0.0
    changes = row.get("changes") or 0
    entry: dict = {"device": device, "cycles": cycles, "active_seconds": seconds}
    if parameter:
        entry.update(
            kind="driven",
            parameter=parameter,
            value={"mean": row.get("mean"), "min": row.get("min"), "max": row.get("max")},
        )
    else:
        entry.update(kind="switched", on_share=_ratio(row.get("on_seconds"), seconds))
    entry["changes"] = changes
    entry["changes_per_active_hour"] = _ratio(changes * 3600, seconds)
    entry["held_share"] = _ratio(held.get("held") or 0, cycles)
    # Changes made while the minimum said not to: the ladder had no rung that kept it still.
    entry["changes_while_held"] = held.get("changes") or 0
    return entry


def _ratio(part, whole):
    """Return part over whole to four places, or None where there is no whole.

    Args:
        part (float or None): the numerator
        whole (float or None): the denominator

    Returns:
        float or None: the ratio
    """
    if part is None or not whole:
        return None
    return round(part / whole, 4)


def _history_of(name, settings_file):
    """Say where a control's cycles can be read back, or that they are not being recorded.

    **The pointer, rather than the history itself.** `query_history` already reads a source
    over a window with its field meanings attached, so repeating that here would be a second
    reader of the same data. What a caller lacks is the knowledge that the control's past is
    queryable at all, and under which source and instance - the source is not in `sources:`,
    so nothing else in this result would lead there.

    Args:
        name (str): the control, which is the record's instance
        settings_file (str or None): the settings path the process was started with

    Returns:
        dict: ``source`` and ``instance`` where recorded, with the tools that read the loop's
        history, summarise each device and fit a model, else ``recorded: false`` and the setting
        that would turn it on
    """
    if record_destination(load_settings(settings_file)):
        # The tools named rather than left to be found: the loop's terms, each device's share and
        # the plant's model are separate questions, answered by separate tools. Named here rather
        # than in a description, because each is registered only where the history is recorded.
        return {
            "source": RECORD_SOURCE,
            "instance": name,
            "loop": "query_history",
            "devices": "get_control_devices",
            "model": "fit_control_model",
        }
    return {"recorded": False, "setting": f"{RECORD_SOURCE}.db"}


def _age(at, now):
    """Return how long ago something was recorded, or None where it was not.

    Args:
        at (float or None): epoch seconds it happened, or anything a hand-edited cache held
        now (float): epoch seconds now

    Returns:
        float or None: seconds, never negative, or None where there is no moment
    """
    from toinflux.transitions import usable_number

    if not usable_number(at):
        return None
    return round(max(0.0, now - float(at)), 1)


def _control_schema_result(settings, settings_file=None, supervisor=None):
    """Assemble the control document format off the event loop.

    Every part is read from the constant that governs it rather than written out again
    here. A description of a format that is maintained separately from the format is one
    that is wrong the first time somebody changes the format and does not think to look -
    and this one is handed to a client that will then write a document from it.

    Args:
        settings (dict): the parsed settings document
        settings_file (str or None): the settings path the process was started with
        supervisor (Supervisor or None): the running supervisor, where there is one

    Returns:
        dict: the tool's result
    """
    from toinflux.rules import FUNCTION_ARITY, KEYWORDS, MAX_NESTING_DEPTH, MAX_RULE_LENGTH, OPERATORS

    return {
        "document": {
            "required_keys": list(REQUIRED_CONTROL_KEYS),
            "keys": dict(sorted(CONTROL_KEY_HELP.items())),
        },
        "rules": {
            "slots": [
                {"where": where, "required": not optional, "reads_setpoint": reads}
                for _path, where, optional, reads in CONTROL_RULE_SLOTS
            ],
            "names": (
                "a rule may read the keys of `inputs` and `parameters`, and the model as model_constant, "
                "model_self, model_noise, model_device_<device> and model_input_<input>, and nothing else; "
                "an undeclared name is refused when the document is validated. A slot marked "
                f"`reads_setpoint` may also read `{SETPOINT_NAME}`, the setpoint as evaluated "
                f"this cycle, and no input or parameter may be called `{SETPOINT_NAME}`"
            ),
            "functions": {name: _arity(low, high) for name, (low, high) in sorted(FUNCTION_ARITY.items())},
            "operators": list(OPERATORS),
            "keywords": sorted(KEYWORDS),
            "max_length": MAX_RULE_LENGTH,
            "max_nesting_depth": MAX_NESTING_DEPTH,
            "notes": [
                "everything is a number: a comparison is 1 or 0, and a gate acts while its rule is non-zero",
                "`and`, `or` and `if` short-circuit, so a rule can guard its own arithmetic",
                "comparisons do not chain: write `a < b and b < c` rather than `a < b < c`",
                "precedence is Python's: or, and, not, comparison, + -, * /, unary minus",
                "a number may not run straight into a name, so write `1 and 2` rather than `1and 2`",
            ],
        },
        "safe_states": list(BUILT_IN_SAFE_STATES),
        # Beside the examples, because the examples are what get copied: the numbers in them
        # are the one part of a control document that cannot be right in the abstract, and
        # every word explaining that used to live in comments this payload does not carry.
        "tuning": TUNING_NOTES,
        # The one setting whose value is read off the control's own history, so how to read it
        # has to travel with the format rather than be guessed.
        "starting_output": STARTING_OUTPUT_NOTES,
        "sources": _usable_sources(settings),
        "examples": CONTROL_EXAMPLES,
        "writing": _writing_availability(settings, settings_file, supervisor),
    }


def _writing_availability(settings, settings_file, supervisor=None):
    """Describe whether this installation lets a model change controls, and what to do if not.

    **This is the whole nudge, and it is here because it cannot be anywhere better.** A
    disabled tool is not registered, so there is no ``save_control`` to answer the question
    by refusing - the model simply does not see one and has no way to tell "this install
    will not let me" from "this build cannot". Both produce the same empty tool list and the
    likely guess is the wrong one. So the fact is published by the tool a model must call
    before composing a control anyway, which is registered whenever controls are on.

    Off is a working state rather than an error, and the wording says so: the model can
    still compose a document and hand it over, which is a use the operator may well prefer.
    What it must not do is present that as the only possibility, leaving somebody to wonder
    why the assistant keeps producing YAML instead of saving it.

    Naming the directory matters as much as naming the setting. "Ask your operator to enable
    writes" is a dead end if neither party knows where the file would go.

    **Whether a new document is picked up depends on the supervisor existing**, which is why
    one is taken. It does not exist when nothing was supervisable at startup, and the
    commonest way to be in that state is to have no controls stored at all - which is
    precisely the person being told here how to write their first one by hand. Promising
    them a pickup that cannot happen is the worst place to be wrong, so the advice is
    conditional on what is actually running. :func:`_reload_outcome` makes the same
    distinction for a write that goes through the tools.

    Args:
        settings (dict): the parsed settings document
        settings_file (str or None): the settings path the process was started with
        supervisor (Supervisor or None): the running supervisor, where there is one

    Returns:
        dict: what the client may do about controls, and how to change it
    """
    # **Two different answers, because the two paths are not the same.** A control written by
    # a tool is announced to the supervisor, so it starts without a restart. A control written
    # by hand is not: nothing watches the control directory, and a reload is queued only by
    # the write tools. Saying "the service picks it up" to somebody being told to save a file
    # themselves is the one place that wording does real harm, since they are the only reader
    # for whom it is false.
    if supervisor is None:
        pickup = (
            "this service is not currently supervising any control, so a newly stored one "
            "will not start until the service is restarted - which is the normal state when "
            "no control is stored yet"
        )
    else:
        pickup = "the service picks up a control written through these tools without a restart"
    by_hand = (
        "the service does not watch this directory, so restart it after saving, or have "
        "somebody enable controls.mcp_write and ask again"
    )
    if control_writes_enabled(settings):
        return {
            "available": True,
            "tools": ["save_control", "set_control_enabled", "delete_control"],
            "takes_effect": (
                "a saved or deleted control is reconciled with the supervisor rather than "
                "waiting for a restart, so an enabled control starts actuating on its next "
                f"cycle - but note that {pickup}"
            ),
        }
    return {
        "available": False,
        "why": (
            "this installation has not opted in to letting an MCP client create, change or "
            "delete controls, so the tools that would do it are not registered"
        ),
        "setting": "controls.mcp_write",
        "set_it_to": True,
        "in_file": settings_file or "the settings file this service was started with",
        "note": (
            "controls.enabled switches the subsystem on; controls.mcp_write is a separate "
            "opt-in and neither implies the other"
        ),
        "meanwhile": (
            "compose the document and give it to the operator to save as "
            f"{control_dir(settings_file)}/<name>.yaml - it is the same format described "
            f"here. Note that {by_hand}"
        ),
    }


def _reload_outcome(supervisor, name):
    """Ask the supervisor to reconcile one control, and say whether anyone was listening.

    Every write goes through here rather than calling ``request_reload`` directly, so that
    "the file changed" and "something will act on it" stay separate answers. They come
    apart in a real installation: the MCP server runs with no supervisor when the subsystem
    is on but no control could be started, and a client told its save took effect would then
    wait for a heater that nothing is going to start.

    Args:
        supervisor (Supervisor or None): the running supervisor, where there is one
        name (str): the control whose document changed

    Returns:
        dict: what happens next, in terms the caller can act on
    """
    if supervisor is None:
        return {
            "in_effect": False,
            "detail": (
                "the document is stored, but nothing is supervising controls in this "
                "process, so it will not start until the service is restarted"
            ),
        }
    supervisor.request_reload(name)
    return {
        "in_effect": True,
        "detail": "the supervisor has been asked to reconcile it; the change applies on its next pass",
    }


def _validated_document(name, document, settings_file=None, moves=()):
    """Return a document fit to store, or raise with everything wrong with it.

    **Validation is here and not in** :func:`toinflux.controls.save_control`, which writes
    whatever it is given. That split is deliberate: the supervisor's own reload path writes
    no documents, and a control process reads one that was already checked, so the store
    stays a store. This is the door an unchecked document actually arrives at.

    Every problem is returned at once. A model fixing one fault per round trip against a
    document with four of them is four exchanges the operator pays for, and the errors are
    independent, so there is nothing to be gained by stopping at the first.

    Args:
        name (str): the control's name, which some checks depend on
        document (dict): the document as the client sent it
        settings_file (str or None): the settings path the process was started with, so a
            source can be checked against this installation and not only against the build
        moves (collections.abc.Iterable): what converting it from the 7.0 layout moved, so a
            refusal naming a key's new location also says where it was sent

    Returns:
        dict: the same document, once it is known to be valid

    Raises:
        ToolParamError: the document is not a mapping, or is not a valid control
    """
    if not isinstance(document, dict):
        raise ToolParamError(
            f"document must be a control document (a mapping of keys), got {type(document).__name__} - "
            "call get_control_schema for the format"
        )
    errors = validate_control(name, document, load_settings(settings_file))
    if errors:
        moved = [move for move in moves if not move.ignored]
        layout = (
            " The document is in the 7.0 layout and was checked as converted, so problems name "
            "where each key now belongs: " + "; ".join(f"{move.old} is now {move.new}" for move in moved) + "."
            if moved
            else ""
        )
        raise ToolParamError(
            f"control {name!r} is not valid and nothing has been written; "
            f"call get_control_schema for the format. Problems: " + "; ".join(errors) + layout
        )
    return document


def _enabled_owner_elsewhere(name, document, settings_file):
    """Return the enabled control already commanding one of this document's actuators.

    **One enabled control per actuator.** Two loops sharing a heater each run their own PID
    against their own setpoint and each apply their own safe state, so whichever commanded
    last wins until the other's next cycle - and neither can detect it. Nothing inside a
    single document can see the clash, which is why this reads the others.

    A document that will not parse is skipped rather than guessed at: what it owns is exactly
    what cannot be determined, and refusing a new control over a broken old one would leave
    somebody unable to proceed without first fixing a file they may not have written.

    Args:
        name (str): the control being written, excluded from its own check
        document (dict): the document being written
        settings_file (str or None): the settings path the process was started with

    Returns:
        tuple or None: ``(owner name, actuator)``, or None where nothing else claims them
    """
    stored = {}
    for other in stored_control_names(settings_file):
        if other == name:
            continue
        try:
            stored[other] = load_control(other, settings_file)
        except ConfigError:
            continue
    return enabled_owner_of(actuators_owned(document), stored, excluding=name)


def _describe_actuator(identity):
    """Render an actuator identity for a message.

    Args:
        identity (tuple): ``(source, instance, device)``

    Returns:
        str: a phrase naming it
    """
    source, instance, device = identity
    return f"{device!r} on {source!r}" + (f" ({instance!r})" if instance else "")


def _save_control_result(name, document, settings_file, supervisor):  # noqa: DOC502
    """Validate, store and apply one control document.

    Nothing is written until the document is known to be good, so a rejected save leaves
    whatever was there running untouched - which matters because the thing it was running
    may be holding a room at temperature.

    Args:
        name (str): the control's name
        document (dict): the document to store
        settings_file (str or None): the settings path the process was started with
        supervisor (Supervisor or None): the running supervisor, where there is one

    **A document in the 7.0 layout is stored in the current one**, with each key it moved
    named in the result's ``warnings``: the meaning is unchanged, and storing something other
    than what was sent is acceptable only where the result says so.

    Returns:
        dict: the tool's result

    Raises:
        ToolParamError: the document is not valid
    """
    document, moves = upgrade_layout(document)
    document = _validated_document(name, document, settings_file, moves)
    with _WRITE_LOCK:
        return _save_validated(name, document, settings_file, supervisor, moves)


def _save_validated(name, document, settings_file, supervisor, moves=()):
    """Store a document already known to be valid, under the write lock.

    Args:
        name (str): the control's name
        document (dict): the document to store, already validated and in the current layout
        settings_file (str or None): the settings path the process was started with
        supervisor (Supervisor or None): the running supervisor, where there is one
        moves (collections.abc.Iterable): :class:`toinflux.controls.LayoutMove`, what
            converting the document as sent to the current layout moved

    Returns:
        dict: the tool's result
    """
    # **Stored disabled rather than refused, where an enabled control already owns one of
    # these actuators.** Refusing throws away a document somebody has just composed and makes
    # them ask again with one key changed; storing it enabled puts two loops on one heater,
    # each running its own PID and each applying its own safe state, with neither able to
    # detect the other. Disabling keeps the work, keeps the invariant, and leaves one obvious
    # next step - which the result states plainly, because returning a document different
    # from the one it was given is only acceptable if it says so.
    withheld = None
    if document.get("enabled", True) is True:
        clash = _enabled_owner_elsewhere(name, document, settings_file)
        if clash is not None:
            owner, actuator = clash
            document = dict(document, enabled=False)
            withheld = {
                "enabled": False,
                "because": (
                    f"control {owner!r} is enabled and already commands "
                    f"{_describe_actuator(actuator)}; two enabled controls must not share one"
                ),
                "to_enable_this_one": f"disable {owner!r} with set_control_enabled, then enable {name!r}",
            }
            logging.warning(
                "Control %r was stored disabled: %r is enabled and already commands %s",
                name,
                owner,
                _describe_actuator(actuator),
            )
    replaced = name in set(stored_control_names(settings_file))
    changes = _changes_against_stored(name, document, settings_file) if replaced else None
    store_control(name, document, settings_file)
    logging.info("Control %r was %s over MCP", name, "replaced" if replaced else "created")
    if changes and changes["device_plan"]:
        # At WARNING because this is the line an operator wants to find after a heater did
        # something they did not ask for. Naming the sections rather than diffing them: the
        # document is on disk either way, and a rendered diff in the journal is unreadable.
        logging.warning(
            "Control %r was rewritten over MCP, changing which devices it commands and when: %s",
            name,
            ", ".join(changes["device_plan"]),
        )
    result = {
        "saved": name,
        "replaced_existing": replaced,
        # `get(..., True)`, matching `Gate` and `_describe`: an omitted key means enabled.
        # `is True` reported a document with no `enabled` key as disabled while the
        # supervisor started actuating it, which is the one direction this must not be
        # wrong in - a caller told a control is off does not go and turn it off.
        "enabled": document.get("enabled", True) is True,
        "reload": _reload_outcome(supervisor, name),
    }
    if changes is not None:
        result["changed"] = changes
    if withheld is not None:
        result["stored_disabled"] = withheld
    # What `--check-config` would say of it: valid, but likely not what was meant - a plan with
    # no model yet, a limit that holds round the clock. Here because the client composing the
    # document is the one who can act on it, and it never sees `--check-config`.
    warnings = [move.on_save() for move in moves] + control_warnings(document, load_settings(settings_file))
    if moves:
        logging.info(
            "Control %r was sent in the 7.0 layout and stored in the current one: %s",
            name,
            "; ".join(move.on_save() for move in moves),
        )
    if warnings:
        result["warnings"] = warnings
    return result


# The sections that decide **which devices are commanded and when** - the ladder, the device
# list, the gating, the safe state. Deliberately not every section that changes behaviour:
# `parameters` and `pid` change what the loop *aims at*, which is what an operator adjusts on
# purpose, and flagging those would warn on every ordinary edit until nobody read the warning.
# The split is "did you change the machinery" against "did you change the target", because the
# first is the one somebody does by accident while meaning to do the second.
DEVICE_PLAN_SECTIONS = ("output", "devices", "acting", "enabled")


def _changes_against_stored(name, document, settings_file):
    """Say which sections this save alters, against the document already stored.

    **Why a whole-document tool reports this.** ``save_control`` replaces the document, so a
    client that re-composes one from memory rather than reading it, changing a key and
    writing it back can produce something that validates and is not what was there - a stage
    ladder with different rungs is legal, so nothing else would catch it. Naming what moved
    turns that from silent into visible, in the result the client sees and in the journal the
    operator reads, without a second narrow tool to keep in step.

    An unreadable stored document is reported as every section changing rather than as no
    change, because "it was broken and now it is not" is a change and the opposite reading
    would be reassuring and wrong.

    Args:
        name (str): the control's name
        document (dict): the document about to be written
        settings_file (str or None): the settings path the process was started with

    Returns:
        dict: ``sections`` (every top-level key that differs) and ``device_plan`` (those of
        them in :data:`DEVICE_PLAN_SECTIONS`, which decide which devices are commanded and
        when), both sorted. ``device_plan`` is a subset and not a "behaviour changed" flag:
        a ``parameters`` or ``pid`` edit changes what the loop aims at, and appears in
        ``sections`` only. ``sections`` is the complete answer.
    """
    try:
        previous = load_control(name, settings_file)
    except ConfigError:
        previous = None
    if not isinstance(previous, dict):
        sections = sorted(document)
    else:
        sections = sorted(key for key in set(previous) | set(document) if previous.get(key) != document.get(key))
    return {
        "sections": sections,
        "device_plan": [key for key in sections if key in DEVICE_PLAN_SECTIONS],
    }


def _set_enabled_result(name, enabled, settings_file, supervisor):
    """Turn one stored control on or off without touching the rest of its document.

    Read-modify-write rather than a targeted edit, because the store holds whole documents
    and a control's file is small. The document is re-validated on the way out: a file that
    was hand-edited into an invalid state between being written and being switched on would
    otherwise be started by this, and fail on its first cycle instead of here.

    Args:
        name (str): the control's name
        enabled (bool): the state to put it in
        settings_file (str or None): the settings path the process was started with
        supervisor (Supervisor or None): the running supervisor, where there is one

    Returns:
        dict: the tool's result

    Raises:
        ToolParamError: enabled is not a boolean, or the stored document is not valid
    """
    if not isinstance(enabled, bool):
        raise ToolParamError(f"enabled must be true or false (got {enabled!r})")
    with _WRITE_LOCK:
        return _set_enabled_locked(name, enabled, settings_file, supervisor)


def _set_enabled_locked(name, enabled, settings_file, supervisor):
    """Flip one control's enabled flag, under the write lock.

    Separate so the whole read-modify-write is inside the lock rather than only the store:
    the load, the edit and the save have to be one step, or a `save_control` landing between
    them is silently undone by this stale copy.

    Args:
        name (str): the control's name
        enabled (bool): the state to put it in
        settings_file (str or None): the settings path the process was started with
        supervisor (Supervisor or None): the running supervisor, where there is one

    Returns:
        dict: the tool's result

    Raises:
        ToolParamError: the stored document is not valid
    """
    document, moves = load_control_moves(name, settings_file)
    # `get(..., True)` for the same reason as the save result: an omitted key is enabled,
    # so `is True` made enabling an already-enabled control look like a change and rewrite
    # the document for nothing.
    was = document.get("enabled", True) is True
    if was == enabled:
        return {
            "control": name,
            "enabled": enabled,
            "changed": False,
            "detail": f"control {name!r} was already {'enabled' if enabled else 'disabled'}; nothing was written",
        }
    if enabled:
        # Refused rather than stored, because unlike a save there is nothing to preserve:
        # the document already exists and the caller asked for exactly one thing, so the
        # honest answer is that it cannot have it and which control is in the way.
        clash = _enabled_owner_elsewhere(name, document, settings_file)
        if clash is not None:
            owner, actuator = clash
            raise ToolParamError(
                f"control {name!r} was not enabled: {owner!r} is enabled and already commands "
                f"{_describe_actuator(actuator)}, and two enabled controls must not share one. "
                f"Disable {owner!r} first, then enable {name!r}"
            )
    document["enabled"] = enabled
    _validated_document(name, document, settings_file, moves)
    store_control(name, document, settings_file)
    logging.info("Control %r was %s over MCP", name, "enabled" if enabled else "disabled")
    result = {
        "control": name,
        "enabled": enabled,
        "changed": True,
        "reload": _reload_outcome(supervisor, name),
    }
    if moves:
        # Written back in the current layout, as any save over MCP is, and said so.
        result["warnings"] = [move.on_save() for move in moves]
    return result


def _delete_control_result(name, settings_file, supervisor):
    """Remove one control document and stop what it was running.

    The reload request is made *after* the file is gone, because that is what tells the
    supervisor this is a deletion: it decides from the document on disk, and a request
    raised while the file still existed would be read as a restart.

    Args:
        name (str): the control's name
        settings_file (str or None): the settings path the process was started with
        supervisor (Supervisor or None): the running supervisor, where there is one

    Returns:
        dict: the tool's result
    """
    with _WRITE_LOCK:
        remove_stored_control(name, settings_file)
    logging.info("Control %r was deleted over MCP", name)
    return {
        "deleted": name,
        "reload": _reload_outcome(supervisor, name),
    }


def _arity(low, high):
    """Describe how many arguments one rule function takes.

    Args:
        low (int): the fewest it accepts
        high (int or None): the most, or None where it is unbounded

    Returns:
        str: a phrase naming the count
    """
    if high is None:
        return f"{low} or more arguments"
    if high == low:
        return f"{low} argument" if low == 1 else f"{low} arguments"
    return f"{low} to {high} arguments"


def _list_controls_result(settings_file, supervisor):
    """Assemble the list off the event loop.

    Args:
        settings_file (str or None): the settings path the process was started with
        supervisor (Supervisor or None): the running supervisor, where there is one

    Returns:
        dict: the tool's result
    """
    supervision = _supervision_by_name(supervisor)
    names = stored_control_names(settings_file)
    # Read once for the whole listing rather than once per control.
    settings = load_settings(settings_file)
    result = {
        "controls": [_describe(name, settings_file, supervision, settings) for name in names],
        "supervisor_running": supervision is not None,
    }
    if supervision is None:
        # **A bare `false` said nothing about what it meant**, and a client shown only
        # `supervisor_running: false` reported to its operator that the supervisor was not
        # running, which sounds like something crashed. It once meant "no control is stored,
        # so none is needed", which was the common case and not a fault at all; a supervisor
        # now runs whenever controls are enabled, so this branch is the genuinely odd one and
        # says so. Absence cannot explain itself either way.
        result["supervisor_state"] = (
            "nothing is supervising controls in this process, so a control stored now will "
            "not start until the service is restarted. An installation with controls enabled "
            "supervises them whether or not any are stored, so this is unusual: the service "
            "log says why it did not start"
        )
    return result


def _get_control_result(name, settings_file):  # noqa: DOC502
    """Read one document off the event loop.

    Args:
        name (str): the control's name
        settings_file (str or None): the settings path the process was started with

    Returns:
        dict: the tool's result: the document as stored, and ``warnings`` where it is in the 7.0
        layout, saying which keys to move and that saving it back unchanged moves them

    Raises:
        ConfigError: the name is unusable, the control does not exist, or its document
            cannot be parsed
    """
    stored = load_stored_control(name, settings_file)
    result = {"name": name, "document": stored}
    _current, moves = upgrade_layout(stored)
    if moves:
        result["warnings"] = [move.at_load() for move in moves] + [
            "this document is in the 7.0 layout, and runs as it is; save it back unchanged with "
            "save_control to store it in the current one"
        ]
    return result
