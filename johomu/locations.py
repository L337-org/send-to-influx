"""Where an installation's settings and state are, and running as the user who owns them.

A packaged install keeps its fixed settings in ``/etc/johomu/settings.yaml`` and everything else,
the collector settings, the controls, the spool and the MCP sign-ins, in ``/var/lib/johomu``.
Under systemd the unit says so; run by hand, the program would otherwise look beside the
settings file, which is right for a source checkout and wrong for a packaged install.  The
package records its own paths in a small file in the venv, so a hand run finds them too.
"""

__author__ = "Gavin Lucas"
__copyright__ = "Copyright (C) 2026 Gavin Lucas"
__license__ = "MIT"

import json
import os
import pwd
import sys

from johomu.exceptions import ConfigError
from johomu.general import render_external

#: Written by the package build into the venv; absent from a source checkout's venv.
PACKAGED_PATHS_FILE = "johomu-paths.json"


def packaged_paths(prefix=None):
    """Return the default paths the package recorded, or an empty dict outside a package.

    Args:
        prefix (str or None): the venv to look in; None is the running interpreter's

    Returns:
        dict: ``settings`` and ``state_dir`` where the package set them; empty when the file
        is absent, as it is in a source checkout

    Raises:
        ConfigError: the file is there but unreadable or not what the build writes, so the
            defaults cannot be trusted
    """
    path = os.path.join(prefix if prefix is not None else sys.prefix, PACKAGED_PATHS_FILE)
    try:
        with open(path, encoding="utf8") as handle:
            document = json.load(handle)
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as exc:
        raise ConfigError(f"could not read the packaged default paths in {path}: {render_external(exc)}") from exc
    if not isinstance(document, dict) or not all(
        isinstance(document.get(key), str) and os.path.isabs(document[key]) for key in ("settings", "state_dir")
    ):
        raise ConfigError(f"{path} does not hold absolute 'settings' and 'state_dir' paths; reinstall the package")
    return {"settings": document["settings"], "state_dir": document["state_dir"]}


def apply_locations(settings_arg, state_dir_arg, prefix=None):
    """Settle where the settings and the state are, and return the settings path to use.

    The state directory goes into ``STATE_DIRECTORY``, the variable systemd sets for the unit,
    because everything that keeps state reads it there, and so do the control processes this
    one starts, which inherit it.  In order of precedence: ``--state-dir``, then
    ``STATE_DIRECTORY`` already set (the unit), then the package's default, which applies only
    with the package's own settings file: a settings file somewhere else is somebody's own
    layout, and its state is beside it.  With none of them it stays unset and the state is kept
    beside the settings file, as in a source checkout.
    Unreadable packaged defaults raise ConfigError, from :func:`packaged_paths`.

    Args:
        settings_arg (str or None): ``--settings`` as given
        state_dir_arg (str or None): ``--state-dir`` as given
        prefix (str or None): the venv to read the packaged defaults from; None is the running one

    Returns:
        str or None: the settings path to use; None means the project-root default
    """
    defaults = packaged_paths(prefix)
    settings = settings_arg or defaults.get("settings")
    packaged_settings = bool(defaults) and settings is not None and os.path.abspath(settings) == defaults["settings"]
    if state_dir_arg:
        os.environ["STATE_DIRECTORY"] = os.path.abspath(state_dir_arg)
    elif not os.environ.get("STATE_DIRECTORY", "").strip() and packaged_settings:
        os.environ["STATE_DIRECTORY"] = defaults["state_dir"]
    return settings


def run_as_state_owner(state_dir):
    """When running as root, become the user who owns the state directory.

    Everything this program writes goes under the state directory, and the service runs as that
    directory's owner.  Run by hand as root, it would otherwise leave files owned by root there,
    which the service could not then read or replace.  Becoming the owner before anything is
    read or written makes every file come out as the service would have made it.  Nothing
    changes when not root, when the directory is root's own, or when it does not exist yet.

    Args:
        state_dir (str): the state directory in effect

    Returns:
        str or None: the user switched to, or None when nothing changed

    Raises:
        ConfigError: the directory's owner has no account, or the switch fails
    """
    if os.geteuid() != 0:
        return None
    try:
        owner = os.stat(state_dir).st_uid
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise ConfigError(f"could not see who owns the state directory {state_dir}: {render_external(exc)}") from exc
    if owner == 0:
        return None
    try:
        account = pwd.getpwuid(owner)
    except KeyError as exc:
        raise ConfigError(
            f"the state directory {state_dir} is owned by uid {owner}, which has no account; "
            "running as root would leave files there its owner cannot use"
        ) from exc
    try:
        os.initgroups(account.pw_name, account.pw_gid)
        os.setgid(account.pw_gid)
        os.setuid(account.pw_uid)
    except OSError as exc:
        raise ConfigError(
            f"could not switch to {account.pw_name!r}, who owns {state_dir}: {render_external(exc)}"
        ) from exc
    return account.pw_name
