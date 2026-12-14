"""Split an install's single settings file into the fixed and collector files, for the upgrade.

Run by the package's postinst, once, when it finds an install made under the project's
previous name: ``python -m johomu.migrate_settings OLD NEW_SETTINGS NEW_COLLECTORS``.  It reads
the old file and writes the two new ones; the old file is left exactly as it was, so going
back to the old package finds it untouched.  Not on ``PATH`` and not a command: nothing but the
upgrade has a reason to run it.

Comments do not survive the split, because the new files are written from the parsed settings
rather than edited line by line.  Each new file says so at the top and names the original,
which still holds every comment, and the shipped examples, which document every setting.
"""

__author__ = "Gavin Lucas"
__copyright__ = "Copyright (C) 2026 Gavin Lucas"
__license__ = "MIT"

import os
import stat
import sys

import yaml

from johomu.credentials import SENTINEL_PREFIX, credential_name_for, sentinel_for
from johomu.exceptions import ConfigError
from johomu.general import render_external
from johomu.settings_split import split

#: Where the previous name kept things, and where they are now.  A path setting pointing into
#: an old directory would point the renamed service somewhere it cannot write.
_MOVED_PREFIXES = (
    ("/etc/send-to-influx/", "/etc/johomu/"),
    ("/var/lib/send-to-influx/", "/var/lib/johomu/"),
    ("/var/log/send-to-influx", "/var/log/johomu"),
)

#: The settings that hold a path the service writes.
_PATH_SETTINGS = (("mcp", "state_file"), (None, "logfile"))

_HEADER = """\
# {what} for johomu, split from {source} when send-to-influx became johomu.
# Comments did not survive the split: the original still has them, untouched, and
# {example} (in /usr/share/johomu on a packaged install) documents every
# setting.  See the README's "Settings files" section for which settings live in which file.

"""


class MigrationError(ConfigError):
    """The old settings could not be read or the new files could not be written.

    A configuration problem like any other: retrying will not help, and the operator has to look
    at the file named in the message.
    """


def migrate(old_path, settings_path, collectors_path):
    """Write the fixed and collector parts of an old single-file configuration.

    Args:
        old_path (str): the old ``settings.yaml``, read and never changed
        settings_path (str): where to write the fixed settings
        collectors_path (str): where to write the collector settings

    Returns:
        list: one line per setting whose value was changed on the way, saying what and why

    Raises:
        MigrationError: the old file is unreadable or not a mapping, or a new file cannot be
            written; nothing is half-written by a failure to read
    """
    try:
        with open(old_path, encoding="utf8") as handle:
            document = yaml.safe_load(handle)
            mode = stat.S_IMODE(os.fstat(handle.fileno()).st_mode)
    except (OSError, yaml.YAMLError) as exc:
        raise MigrationError(f"could not read {old_path}: {render_external(exc)}") from exc
    if document is None:
        # Empty, or comments only: nothing was configured, and nothing is carried across.
        document = {}
    if not isinstance(document, dict):
        raise MigrationError(f"{old_path} does not hold a mapping of settings (got {type(document).__name__})")
    changes = _rename_paths(document)
    _refresh_sentinels(document)
    fixed, collector = split(document)
    _write(settings_path, "Fixed settings", old_path, "example_settings.yaml", fixed, mode)
    _write(collectors_path, "Collector settings", old_path, "example_collectors.yaml", collector, mode)
    return changes


def _rename_paths(document):
    """Point path settings that named an old directory at the new one, in place.

    Args:
        document (dict): the parsed settings, changed in place

    Returns:
        list: a line for each setting changed
    """
    changes = []
    for section, key in _PATH_SETTINGS:
        holder = document if section is None else document.get(section)
        if not isinstance(holder, dict) or not isinstance(holder.get(key), str):
            continue
        for old, new in _MOVED_PREFIXES:
            if holder[key].startswith(old):
                name = key if section is None else f"{section}.{key}"
                renamed = new + holder[key][len(old) :]
                changes.append(f"{name}: {holder[key]!r} is now {renamed!r}")
                holder[key] = renamed
                break
    return changes


def _refresh_sentinels(document) -> None:
    """Rewrite the note left in place of a stored credential so it names the current command.

    The note is cosmetic: the value comes from the encrypted credential, and the note only
    tells a reader where it went.  Left alone it would name a command the upgrade removes.

    Args:
        document (dict): the parsed settings, changed in place
    """
    for section, block in document.items():
        if not isinstance(block, dict):
            continue
        for field, value in block.items():
            name = credential_name_for(str(section), str(field))
            if name and isinstance(value, str) and value.startswith(SENTINEL_PREFIX):
                block[field] = sentinel_for(name)


def _write(path, what, source, example, document, mode):
    """Write one of the two new files, readable by no one the old file was not.

    The old file may hold a credential in plain text, and its owner may have restricted it
    for that reason, so each new file gets its permission bits rather than the umask's.

    Args:
        path (str): where to write it
        what (str): which part it is, for its header
        source (str): the file it was split from, for its header
        example (str): the shipped example documenting its settings, for its header
        document (dict): its settings
        mode (int): the permission bits to give it

    Raises:
        MigrationError: the file cannot be written
    """
    body = yaml.safe_dump(document, sort_keys=False, allow_unicode=True) if document else ""
    try:
        # Created with no access and then given the mode, so it is never readable more widely
        # than intended, not even between the open and the chmod, and an existing file is
        # narrowed too.
        with open(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w", encoding="utf8") as handle:
            os.fchmod(handle.fileno(), mode)
            handle.write(_HEADER.format(what=what, source=source, example=example) + body)
    except OSError as exc:
        raise MigrationError(f"could not write {path}: {render_external(exc)}") from exc


def main(argv=None):
    """Run the migration from the command line.

    Args:
        argv (list or None): the arguments, ``OLD NEW_SETTINGS NEW_COLLECTORS``; None reads
            ``sys.argv``

    Returns:
        int: 0 on success, 1 on failure, 2 on a usage error
    """
    args = sys.argv[1:] if argv is None else argv
    if len(args) != 3:
        print("usage: python -m johomu.migrate_settings OLD NEW_SETTINGS NEW_COLLECTORS", file=sys.stderr)
        return 2
    try:
        changes = migrate(*args)
    except MigrationError as exc:
        print(f"johomu: could not split the old settings: {exc}", file=sys.stderr)
        return 1
    for change in changes:
        print(f"johomu: {change}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
