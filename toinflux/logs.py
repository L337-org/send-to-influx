"""Each long-running process's recent log, kept where the MCP server can read it back.

The service and each control process already log to stderr, which the journal captures. That
is out of reach of an MCP client: the journal needs a group the service user is not in, and the
packaged rsyslog copy is ``root:adm``. So each process also writes its own lines to
``<state directory>/logs/<process>.log``, where ``<process>`` is ``main`` for the service and
``control-<name>`` for a control - the same names the spool uses, for the same reason: no two
processes ever write one file, so rotation never races.

Bounded by rotation at a fixed size: ``RECENT_LOG_MAX_BYTES`` a file and
``RECENT_LOG_BACKUP_COUNT`` uncompressed backups, so a reader sees every rotated copy without
decompressing anything. How far back it reaches depends on how much a process logs; the reader
reports the oldest entry it found rather than promising a period.

The format is fixed rather than following the stderr one, because it is parsed back: a UTC
RFC 3339 timestamp with milliseconds, the level name, and the message, with every continuation
line indented by :class:`~toinflux.general.IndentedFormatter` so an entry cannot forge another.

Imports nothing from the MCP layer, because a control process attaches its log here and never
loads the SDK.
"""

__author__ = "Gavin Lucas"
__copyright__ = "Copyright (C) 2026 Gavin Lucas"
__license__ = "MIT"

import logging
import os
import re
import time
from dataclasses import dataclass, field as dataclass_field
from logging.handlers import RotatingFileHandler

from toinflux.exceptions import ConfigError, ToolParamError
from toinflux.general import (
    LOG_CONTINUATION_INDENT,
    IndentedFormatter,
    render_external,
    render_values,
    resolve_state_dir,
)

#: Where every process's recent log lives, under the state directory.
LOG_DIR_NAME = "logs"

#: The size one file rotates at, and how many rotated copies are kept: 5 MiB a process at most.
RECENT_LOG_MAX_BYTES = 1024 * 1024
RECENT_LOG_BACKUP_COUNT = 4

#: The most a reader takes from one file. A file this module wrote never exceeds its rotation
#: size by more than one record, so only a file written by something else reaches this, and its
#: newest part is what is kept.
READ_CAP_BYTES = 2 * RECENT_LOG_MAX_BYTES

#: A log file's name: the process, then ``.log``, then a rotation number where it is a backup.
_FILE_RE = re.compile(r"(?P<process>.+)\.log(?:\.(?P<backup>\d+))?")

#: Every level name this project logs at, to its number. Its own table rather than
#: ``logging.getLevelName``, whose name-to-number direction is deprecated, and rather than
#: ``logging.getLevelNamesMapping``, which 3.10 lacks.
LEVELS = {
    "DEBUG": logging.DEBUG,
    "INFO": logging.INFO,
    "WARNING": logging.WARNING,
    "ERROR": logging.ERROR,
    "CRITICAL": logging.CRITICAL,
}

#: The start of an entry, as :class:`RecentLogFormatter` writes it.
_ENTRY_RE = re.compile(r"(?P<time>\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z) (?P<level>[A-Z]+) (?P<message>.*)")


class RecentLogFormatter(IndentedFormatter):
    """The recent log's line format: UTC RFC 3339 with milliseconds, level, message."""

    def formatTime(self, record, datefmt=None):  # noqa: N802 - overrides logging's own name
        """Render the record's time as UTC RFC 3339 with milliseconds.

        Args:
            record (logging.LogRecord): the record being formatted
            datefmt (str or None): ignored; the format is fixed because it is parsed back

        Returns:
            str: the timestamp, e.g. ``2026-12-02T13:25:00.123Z``
        """
        return time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(record.created)) + f".{int(record.msecs):03d}Z"


def recent_log_dir(settings_file=None):
    """Return the directory every process's recent log lives in.

    Args:
        settings_file (str or None): the settings path, which decides the state directory

    Returns:
        str: ``<state directory>/logs``
    """
    return os.path.join(resolve_state_dir(settings_file), LOG_DIR_NAME)


def attach(process, settings_file=None, directory=None):
    """Start keeping this process's recent log, replacing any handler a previous call attached.

    Best-effort: a log that cannot be kept is reported once at WARNING and the process carries
    on, because nothing it collects or controls depends on it.

    Args:
        process (str): which process this is - ``main``, or ``control-<name>``
        settings_file (str or None): the settings path, which decides the state directory
        directory (str or None): where the log goes; :func:`recent_log_dir` when None

    Returns:
        logging.Handler or None: the handler attached, or None where the log cannot be kept
    """
    directory = directory or recent_log_dir(settings_file)
    path = os.path.join(directory, f"{process}.log")
    detach()
    try:
        os.makedirs(directory, mode=0o700, exist_ok=True)
        handler = RotatingFileHandler(
            path, maxBytes=RECENT_LOG_MAX_BYTES, backupCount=RECENT_LOG_BACKUP_COUNT, encoding="utf-8"
        )
    except OSError as exc:
        logging.warning(
            "This process's recent log cannot be kept at %r, so an MCP client cannot read it back: %s",
            path,
            render_external(exc),
        )
        return None
    handler.setFormatter(RecentLogFormatter("%(asctime)s %(levelname)s %(message)s"))
    handler._recent_log_handler = True
    # Also tagged as configure_logging's own, so a later reconfiguration removes it with the
    # rest rather than leaving it writing beside a fresh set.
    handler._send_to_influx_handler = True
    logging.getLogger().addHandler(handler)
    return handler


def detach() -> None:
    """Stop keeping this process's recent log, where :func:`attach` started it."""
    root = logging.getLogger()
    for handler in list(root.handlers):
        if getattr(handler, "_recent_log_handler", False):
            root.removeHandler(handler)
            handler.close()


@dataclass
class Entry:
    """One parsed log entry.

    Attributes:
        time (str): when it was logged, UTC RFC 3339 with milliseconds
        process (str): which process logged it
        level (str): its level name
        message (str): its first line, as written
        detail (list): every continuation line, its indentation removed
    """

    time: str
    process: str
    level: str
    message: str
    detail: list = dataclass_field(default_factory=list)


@dataclass
class LogRead:
    """What reading the recent log found, failures included.

    Attributes:
        entries (list): the matching entries, newest first
        processes (list): every process with a log, whether or not it was read
        unreadable (dict): file name to the reason it could not be read
        trimmed (list): files larger than :data:`READ_CAP_BYTES`, of which only the newest part was read
        oldest (str or None): the oldest entry in the files read, matching or not
    """

    entries: list
    processes: list
    unreadable: dict
    trimmed: list
    oldest: object = None


def _files_by_process(directory):
    """Return every log file in the directory, grouped by process.

    Args:
        directory (str): the recent log directory

    Returns:
        dict: process name to a list of file names, oldest backup first

    Raises:
        ConfigError: where the directory does not exist or cannot be listed
    """
    try:
        names = os.listdir(directory)
    except OSError as exc:
        raise ConfigError(
            f"No recent log can be read from {directory!r} ({render_external(exc)}). Each process "
            "creates it at startup and logs a warning where it cannot; check the service's journal "
            "for that warning."
        ) from exc
    grouped = {}
    for name in names:
        match = _FILE_RE.fullmatch(name)
        if match:
            grouped.setdefault(match["process"], []).append((-int(match["backup"] or 0), name))
    return {process: [name for _, name in sorted(files)] for process, files in grouped.items()}


def _read_tail(path):
    """Read a file's text, or its newest :data:`READ_CAP_BYTES` where it is larger.

    Args:
        path (str): the file

    Returns:
        tuple: (text, trimmed), where trimmed says only the newest part was read

    Raises:
        OSError: where the file cannot be opened or read
    """
    with open(path, "rb") as handle:
        size = os.fstat(handle.fileno()).st_size
        trimmed = size > READ_CAP_BYTES
        if trimmed:
            handle.seek(size - READ_CAP_BYTES)
        data = handle.read(READ_CAP_BYTES)
    return data.decode("utf-8", errors="replace"), trimmed


def parse(text, process):
    """Parse one file's text into entries, in the order they were written.

    A line that is neither an entry nor indented belongs to the entry before it, because the
    formatter indents every continuation line - so only a file trimmed mid-entry, or one written
    by something else, has such a line, and a line before the first entry is dropped.

    Args:
        text (str): the file's contents
        process (str): which process wrote it

    Returns:
        list: the :class:`Entry` values found
    """
    entries = []
    for line in text.splitlines():
        match = _ENTRY_RE.fullmatch(line)
        if match:
            entries.append(Entry(match["time"], process, match["level"], match["message"]))
        elif entries:
            entries[-1].detail.append(line.removeprefix(LOG_CONTINUATION_INDENT))
    return entries


def read_entries(directory, process=None, since=None, until=None, min_level=None, contains=None):
    """Read and filter the recent log, every rotated copy included.

    Returns rather than raises for a file it cannot read, because the other files' entries are
    still worth having: the failure is in ``unreadable``. Raises only where nothing at all can
    be read.

    Args:
        directory (str): the recent log directory
        process (str or None): only this process's entries; every process's when None
        since (str or None): only entries at or after this UTC RFC 3339 time
        until (str or None): only entries at or before this UTC RFC 3339 time
        min_level (int or None): only entries at this ``logging`` level or above
        contains (str or None): only entries whose text contains this, ignoring case

    Returns:
        LogRead: the matching entries newest first, and what could not be read

    Raises:
        ConfigError: where the directory does not exist or cannot be listed
        ToolParamError: where ``process`` names a process with no log
    """
    files = _files_by_process(directory)
    if process is not None and process not in files:
        raise ToolParamError(f"no process {process!r} has a recent log; choose one of: {render_values(sorted(files))}")
    needle = contains.casefold() if contains else None
    unreadable, trimmed, matched, oldest = {}, [], [], None
    for name in sorted(files) if process is None else [process]:
        for file_name in files[name]:
            try:
                text, was_trimmed = _read_tail(os.path.join(directory, file_name))
            except OSError as exc:
                unreadable[file_name] = render_external(exc)
                continue
            if was_trimmed:
                trimmed.append(file_name)
            for entry in parse(text, name):
                if oldest is None or entry.time < oldest:
                    oldest = entry.time
                if _matches(entry, since, until, min_level, needle):
                    matched.append(entry)
    # Stable, and each file was read oldest first, so entries logged in the same millisecond keep
    # the order they were written in before the whole list is reversed.
    matched.sort(key=lambda entry: entry.time)
    matched.reverse()
    return LogRead(matched, sorted(files), unreadable, trimmed, oldest)


def _matches(entry, since, until, min_level, needle):
    """Say whether one entry passes every filter.

    The time bounds compare as strings, which is exact because both sides are UTC RFC 3339 with
    milliseconds. A level name not in :data:`LEVELS` passes a level filter rather than being
    hidden by it.

    Args:
        entry (Entry): the entry
        since (str or None): the earliest time accepted
        until (str or None): the latest time accepted
        min_level (int or None): the lowest level accepted
        needle (str or None): text the entry must contain, already casefolded

    Returns:
        bool: whether it passes
    """
    if since is not None and entry.time < since:
        return False
    if until is not None and entry.time > until:
        return False
    if min_level is not None:
        level = LEVELS.get(entry.level)
        if level is not None and level < min_level:
            return False
    if needle is not None:
        text = "\n".join([entry.message, *entry.detail]).casefold()
        if needle not in text:
            return False
    return True
