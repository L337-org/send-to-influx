"""The collector settings over MCP: reading them, and changing them where the operator allows it.

``get_collector_settings`` is registered wherever the MCP server is, and returns
``collectors.yaml`` and nothing else.  ``update_collector_settings`` is added only where
``collectors.mcp_write`` is exactly true in ``settings.yaml``.

**What may be changed is decided by where a setting is stored, not by this module.**  The
service can write the state directory, where ``collectors.yaml`` lives, and cannot write
``/etc``, where everything else does; :mod:`johomu.settings_split` decides which is which.  A
change naming a fixed setting is refused here, but if it were not, startup would refuse the
file it produced: nothing written here can reach a credential, a host a credential travels to,
or a write opt-in.  Reading is bounded the same way: the read tool returns only the collector
half of the stored file, so a fixed setting pasted into it by hand is named, never shown.

**A change is checked whole before anything is written**, by the same checks startup runs on
the merged result, plus two startup makes elsewhere: that something is left to collect, and
that no stored control is left naming a source that is gone.  A refused change writes nothing,
so the collectors carry on with the settings they have.

**An accepted change is applied by the collectors' pool**, which rebuilds only the collectors
whose settings changed (see the reload section of ``architecture/runtime.md``), and the tool
waits to say whether it has taken effect.  Where the pool refuses it, the file is put back, so
the stored settings never describe something that is not running.
"""

__author__ = "Gavin Lucas"
__copyright__ = "Copyright (C) 2026 Gavin Lucas"
__license__ = "MIT"

import logging
import os
import stat
import tempfile
import threading

import yaml

from johomu.controls import controls_enabled, stored_control_problems
from johomu.exceptions import ConfigError, ToolParamError
from johomu.general import (
    collector_writes_enabled,
    expand_sources,
    listed_sources,
    load_settings,
    read_collectors_file,
    render_external,
    render_values,
    resolve_state_dir,
    settings_path_for,
)
from johomu.mcp_common import register_tool
from johomu.settings_split import COLLECTOR, collector_keys, collectors_path, misplaced, split

# How long a change waits for the pool to apply it.  The pool takes requests once a second and a
# reload starts and stops threads without waiting for them, so this is a ceiling for a pool that
# is busy or wedged rather than a time a reload is expected to take.
RELOAD_WAIT_SECONDS = 15.0

# Written above the settings, since writing them through PyYAML drops any comments the file had.
_HEADER = (
    "# Collector settings, last written by an MCP client.  What each setting means is in\n"
    "# example_collectors.yaml, beside example_settings.yaml: /usr/share/johomu on the packaged\n"
    "# install.  Comments written here are kept until the next change from an MCP client.\n"
)

# One change at a time: each is checked against the file as it stands, so two at once could each
# pass and the second write would undo the first.
_WRITE_LOCK = threading.Lock()


def register_collector_tools(server, settings, settings_file=None, pool=None):
    """Register the collector-settings tools.

    Args:
        server (MCPServer): the MCPServer instance
        settings (collections.abc.Mapping): the merged settings, as they are now
        settings_file (str or None): the settings path the process was started with
        pool (WorkerPool or None): the collectors' pool, where they run in one

    Returns:
        MCPServer: the same server, for chaining
    """
    from mcp.types import ToolAnnotations

    import anyio

    @register_tool(
        server,
        title="Get Collector Settings",
        annotations=ToolAnnotations(read_only_hint=True, open_world_hint=False),
    )
    async def get_collector_settings() -> dict:  # noqa: DOC201
        """Return the collector settings as stored: the `sources` list, the stagger, and each
        source's schedule and what it fetches - intervals, timeouts, fields.

        `in_effect` says whether the collectors are running these, and `writable` whether
        `update_collector_settings` may change them. `changeable` lists every setting that
        can be; anything else - credentials, hosts, the database - is fixed and not shown.

        For collected data use `get_current_state`. Reads a file and changes nothing; fails
        only where the file cannot be read.
        """
        return await anyio.to_thread.run_sync(_get_result, _snapshot(settings), settings_file)

    if not collector_writes_enabled(settings):
        # Absent rather than refusing: get_collector_settings says why, as `writable`.
        return server
    logging.info(
        "MCP collector-settings tool enabled: a client may change the collector settings (collectors.mcp_write)"
    )

    @register_tool(
        server,
        title="Update Collector Settings",
        # Destructive: `null` removes settings, a `sources` change stops collectors, the file's
        # comments are lost on the first write, and a change can end every client's session.
        annotations=ToolAnnotations(
            read_only_hint=False, destructive_hint=True, idempotent_hint=True, open_world_hint=False
        ),
    )
    async def update_collector_settings(changes: dict) -> dict:  # noqa: DOC101,DOC103,DOC108,DOC201
        """Change collector settings and apply them without a restart.

        `changes` is a merge patch on what `get_collector_settings` returns: a mapping
        changes only the keys it names, `null` removes one, a list such as `sources` is
        replaced whole. Refused, writing nothing, if it names a fixed setting, fails the
        startup checks, leaves nothing to collect or strands a control's input.

        It restarts the collectors whose settings changed, keeping their schedule. `changed`
        lists old and new values; `in_effect` whether it is running. Where `sources` changes
        the tools, `notes` says the MCP server restarts: reconnect. Changing nothing writes
        nothing.
        """
        return await anyio.to_thread.run_sync(_update_result, changes, _snapshot(settings), settings_file, pool)

    return server


def _snapshot(settings):
    """Return one generation of the settings, which a reload cannot change part-way through a call.

    Args:
        settings (collections.abc.Mapping): the live settings, or a plain dict

    Returns:
        dict: the merged settings as they are now
    """
    snapshot = getattr(settings, "snapshot", None)
    return snapshot() if snapshot is not None else dict(settings)


def _collectors_file(settings_file):
    """Return where the collector settings are stored.

    Args:
        settings_file (str or None): the settings path the process was started with

    Returns:
        str: the path of ``collectors.yaml``
    """
    return collectors_path(resolve_state_dir(settings_file))


def _stored(collectors_file):
    """Return the stored collector settings, and the fixed settings found among them.

    Args:
        collectors_file (str): the path of ``collectors.yaml``

    Returns:
        tuple: ``(collector, misplaced)``, the collector settings and the dotted names of any
        fixed setting the file holds, whose values are never returned

    Raises:
        ConfigError: the file cannot be read, does not parse, or is not a mapping
    """
    document = read_collectors_file(collectors_file, report=False)
    if document is None:
        return {}, []
    if not isinstance(document, dict):
        raise ConfigError(f"{collectors_file} must hold a mapping of settings (got {type(document).__name__})")
    collector, wrong = split(document)[1], misplaced(document, COLLECTOR)
    # A section left empty, as the example ships controls: with its keys commented out, belongs to
    # neither part for split() but is allowed here; kept, so a change does not quietly drop it.
    kept = {
        key: collector.get(key)
        for key in document
        if key in collector or (document[key] is None and str(key) not in wrong)
    }
    return kept, wrong


def _in_effect(settings, settings_file):
    """Say whether the stored collector settings are the ones running.

    Args:
        settings (dict): the merged settings in use, as one generation
        settings_file (str or None): the settings path the process was started with

    Returns:
        dict: ``in_effect`` (bool) and, where false, ``reason``
    """
    try:
        stored = load_settings(settings_file, report=False)
    except ConfigError as exc:
        return {"in_effect": False, "reason": f"the stored settings would be refused: {render_external(exc)}"}
    if split(stored)[1] == split(settings)[1]:
        return {"in_effect": True}
    return {
        "in_effect": False,
        "reason": "the settings files have changed since they were last applied; they apply at the next restart",
    }


def _get_result(settings, settings_file):  # noqa: DOC502 - ConfigError propagates from _stored
    """Build what ``get_collector_settings`` returns.

    Args:
        settings (dict): the merged settings in use, as one generation
        settings_file (str or None): the settings path the process was started with

    Returns:
        dict: the stored collector settings and their state

    Raises:
        ConfigError: the file cannot be read, does not parse, or is not a mapping
    """
    collectors_file = _collectors_file(settings_file)
    stored, fixed_found = _stored(collectors_file)
    result = {"file": collectors_file, "settings": stored, **_in_effect(settings, settings_file)}
    if fixed_found:
        result["fixed_settings_in_file"] = fixed_found
    if collector_writes_enabled(settings):
        result["writable"] = True
    else:
        result["writable"] = False
        result["to_allow_changes"] = (
            f"set collectors.mcp_write: true in {settings_path_for(settings_file)} and restart the service"
        )
    result["changeable"] = collector_keys()
    return result


def _merge_patch(target, patch):
    """Apply a JSON merge patch (RFC 7396) to a document, returning a new one.

    Args:
        target (object): the document
        patch (object): the patch

    Returns:
        object: the patched document; ``target`` is unchanged
    """
    if not isinstance(patch, dict):
        return patch
    result = dict(target) if isinstance(target, dict) else {}
    for key, value in patch.items():
        if value is None:
            result.pop(key, None)
        else:
            result[key] = _merge_patch(result.get(key), value)
    return result


def _flatten(document, prefix=""):
    """Return a document's settings by dotted name, a list or scalar being one setting.

    Args:
        document (dict): the document
        prefix (str): the dotted name of the mapping being walked

    Returns:
        dict: dotted name to value
    """
    flat = {}
    for key, value in document.items():
        name = f"{prefix}{key}"
        if isinstance(value, dict) and value:
            flat.update(_flatten(value, f"{name}."))
        else:
            flat[name] = value
    return flat


def _differences(before, after):
    """List each setting a change alters.

    Args:
        before (dict): the stored settings
        after (dict): the settings as changed

    Returns:
        list: dicts of ``setting``, ``from`` and ``to``, a missing side as None, by name
    """
    old, new = _flatten(before), _flatten(after)
    return [
        {"setting": name, "from": old.get(name), "to": new.get(name)}
        for name in sorted(set(old) | set(new))
        if old.get(name, _flatten) != new.get(name, _flatten)
    ]


def _check(candidate, settings, settings_file):
    """Run every check startup would on the collector settings as changed.

    Args:
        candidate (dict): the collector settings as changed
        settings (dict): the merged settings in use, as one generation
        settings_file (str or None): the settings path the process was started with

    Raises:
        ToolParamError: the change would be refused at startup, leaves nothing to collect, or
            leaves a stored control unable to start
    """
    try:
        merged = load_settings(settings_file, report=False, collectors=candidate)
    except ConfigError as exc:
        raise ToolParamError(f"the change was refused and nothing was written: {render_external(exc)}") from exc
    if not expand_sources(listed_sources(merged), merged):
        raise ToolParamError("the change was refused and nothing was written: it would leave nothing to collect")
    if controls_enabled(merged):
        _check_controls(merged, settings, settings_file)


def _check_controls(merged, current, settings_file):
    """Refuse a change that leaves a stored control unable to start where it could before.

    Compared problem by problem, so a change that mends one broken control while another stays
    broken is not refused for the one it left alone.

    Args:
        merged (dict): the merged settings as changed
        current (dict): the merged settings in use
        settings_file (str or None): the settings path the process was started with

    Raises:
        ToolParamError: the change gives a stored control a problem it did not have
    """
    after, _ = stored_control_problems(settings_file, merged)
    before = set(stored_control_problems(settings_file, current)[0]) if after else set()
    added = [problem for problem in after if problem not in before]
    if added:
        raise ToolParamError(
            "the change was refused and nothing was written, as it leaves a stored control unable to start: "
            + "; ".join(render_external(problem) for problem in added)
        )
    if after:
        # Already true of the settings in use, so not this change's doing: refusing would stop
        # every collector change until a control is mended.
        logging.info(
            "Collector settings change accepted with stored controls already invalid: %s",
            "; ".join(render_external(problem) for problem in after),
        )


def _write(collectors_file, document):
    """Replace the collector settings file atomically.

    Written to a temporary file beside it and renamed into place, so the service never reads a
    half-written file, with the existing file's permission bits, or owner-only where there is none.

    Args:
        collectors_file (str): the path of ``collectors.yaml``
        document (dict): the collector settings

    Raises:
        ConfigError: the file could not be written
    """
    directory = os.path.dirname(collectors_file) or "."
    body = yaml.safe_dump(document, sort_keys=False, allow_unicode=True) if document else ""
    temporary = None
    try:
        try:
            mode = stat.S_IMODE(os.stat(collectors_file).st_mode)
        except FileNotFoundError:
            mode = stat.S_IRUSR | stat.S_IWUSR
        descriptor, temporary = tempfile.mkstemp(dir=directory, prefix=".collectors.", suffix=".yaml")
        with os.fdopen(descriptor, "w", encoding="utf8") as handle:
            os.fchmod(handle.fileno(), mode)
            handle.write(_HEADER + body)
            handle.flush()
            # The rename is only atomic for what reached the disk.
            os.fsync(handle.fileno())
        os.replace(temporary, collectors_file)
        temporary = None
    except OSError as exc:
        raise ConfigError(
            f"could not write the collector settings to {collectors_file!r}: {render_external(exc)}"
        ) from exc
    finally:
        if temporary is not None and os.path.exists(temporary):
            os.unlink(temporary)


def _apply(pool):
    """Have the pool apply the stored settings, and wait to hear how it went.

    Args:
        pool (WorkerPool or None): the collectors' pool

    Returns:
        dict: the pool's outcome, or None where it did not answer in time
    """
    request = pool.request_reload()
    if not request.done.wait(RELOAD_WAIT_SECONDS):
        return None
    return request.outcome


def _update_result(changes, settings, settings_file, pool):  # noqa: DOC503 - ConfigError propagates from the file helpers
    """Check, store and apply a change to the collector settings.

    Args:
        changes (dict): the merge patch
        settings (dict): the merged settings in use, as one generation
        settings_file (str or None): the settings path the process was started with
        pool (WorkerPool or None): the collectors' pool

    Returns:
        dict: ``changed``, ``in_effect``, and what the pool did or why it did not

    Raises:
        ToolParamError: the change is malformed, names a fixed setting, or fails a check
        ConfigError: the stored file cannot be read or written
    """
    if not isinstance(changes, dict) or not changes:
        raise ToolParamError("changes must be a mapping naming at least one collector setting")
    fixed = misplaced(changes, COLLECTOR)
    if fixed:
        raise ToolParamError(
            f"these settings are fixed and cannot be changed from here: {render_values(fixed)}.  "
            "Nothing was written.  Use get_collector_settings for the settings that can be"
        )
    collectors_file = _collectors_file(settings_file)
    with _WRITE_LOCK:
        stored, fixed_found = _stored(collectors_file)
        if fixed_found:
            raise ToolParamError(
                f"{collectors_file} holds fixed settings, which belong in {settings_path_for(settings_file)}: "
                f"{render_values(fixed_found)}.  Nothing was written; move them by hand first"
            )
        candidate = _merge_patch(stored, changes)
        changed = _differences(stored, candidate)
        if not changed:
            return {"changed": [], **_in_effect(settings, settings_file)}
        _check(candidate, settings, settings_file)
        _write(collectors_file, candidate)
        for change in changed:
            logging.info(
                "MCP client changed collector setting %s from %r to %r",
                change["setting"],
                change["from"],
                change["to"],
            )
        return {"changed": changed, **_applied(pool, collectors_file, stored)}


def _applied(pool, collectors_file, stored):
    """Apply a stored change and report whether it took effect, putting it back if refused.

    Args:
        pool (WorkerPool or None): the collectors' pool
        collectors_file (str): the path of ``collectors.yaml``
        stored (dict): the collector settings before the change

    Returns:
        dict: ``in_effect``, and what the pool did or why it did not
    """
    if pool is None:
        return {
            "in_effect": False,
            "reason": "the collectors were started for sources named on the command line, which "
            "override the sources: list, so the change applies at the next restart without them",
        }
    outcome = _apply(pool)
    if outcome is None:
        return {
            "in_effect": False,
            "reason": f"the collectors did not confirm the change within {RELOAD_WAIT_SECONDS:.0f}s; "
            "it is stored and applies when they do. get_collector_settings says when",
        }
    if not outcome["applied"]:
        _write(collectors_file, stored)
        logging.info("Collector settings put back as they were, since they could not be applied")
        return {
            "in_effect": False,
            "reason": f"the change was put back, as it could not be applied: {outcome['error']}",
        }
    result = {
        "in_effect": True,
        "started": outcome["started"],
        "restarted": outcome["rebuilt"],
        "stopped": outcome["stopped"],
    }
    if outcome.get("not_collected"):
        result["not_collected"] = outcome["not_collected"]
    if outcome.get("notes"):
        result["notes"] = outcome["notes"]
    return result
