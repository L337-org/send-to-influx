"""Each long-running process's recent log, kept where the MCP server can read it back.

The service and each control process already log to stderr, which the journal captures. That
is out of reach of an MCP client, because the service user can read neither the journal nor the
packaged rsyslog copy. So each process also writes its own lines to
``<state directory>/logs/<process>.log``, where ``<process>`` is ``main`` for the service and
``control-<name>`` for a control - the same names the spool uses, for the same reason: no two
processes may write one file. As with the spool, a lock holds that: a second process with the
same name keeps no recent log rather than rotating the first one's files from under it.

**Only this project's own records are kept**, never a library's. A library logs what it was
handed, and at DEBUG urllib3 logs every request's path - which for Hue carries the bridge's
application key. This project's own messages pass through its redaction; a library's do not, and
this file is read back by an MCP client.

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

import fcntl
import heapq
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

#: The size one file rotates at, and how many rotated copies are kept.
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
#: ``logging.getLevelNamesMapping``, which adds aliases (``WARN``, ``FATAL``) and ``NOTSET``
#: that ``read_logs`` would then offer a caller as levels it can filter on.
LEVELS = {
    "DEBUG": logging.DEBUG,
    "INFO": logging.INFO,
    "WARNING": logging.WARNING,
    "ERROR": logging.ERROR,
    "CRITICAL": logging.CRITICAL,
}

#: The start of an entry, as :class:`RecentLogFormatter` writes it.
_ENTRY_RE = re.compile(r"(?P<time>\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z) (?P<level>[A-Z]+) (?P<message>.*)")


#: The lock file held by the process writing a recent log, open for as long as it does.
_LOCK = None


class OwnRecordsOnly(logging.Filter):
    """Pass only records this project logged itself, refusing every library's.

    This project logs through the root logger, and a module that ever takes a named logger takes
    one under ``toinflux``; both pass. Anything else is a library, whose messages carry what it
    was handed, URLs with credentials in them included, and never went through our redaction.
    """

    def filter(self, record):
        """Say whether a record is this project's own.

        Args:
            record (logging.LogRecord): the record

        Returns:
            bool: whether it is kept
        """
        return record.name == "root" or record.name == "toinflux" or record.name.startswith("toinflux.")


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

    Best-effort: a log that cannot be kept, including one another process is already keeping
    under the same name, is reported once at WARNING and the process carries on, because nothing
    it collects or controls depends on it.

    Args:
        process (str): which process this is - ``main``, or ``control-<name>``
        settings_file (str or None): the settings path, which decides the state directory
        directory (str or None): where the log goes; :func:`recent_log_dir` when None

    Returns:
        logging.Handler or None: the handler attached, or None where the log cannot be kept
    """
    directory = directory or recent_log_dir(settings_file)
    path = os.path.join(directory, f"{process}.log")
    global _LOCK
    detach()
    lock = None
    try:
        os.makedirs(directory, mode=0o700, exist_ok=True)
        lock = open(os.path.join(directory, f"{process}.lock"), "a", encoding="utf-8")
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        handler = RotatingFileHandler(
            path, maxBytes=RECENT_LOG_MAX_BYTES, backupCount=RECENT_LOG_BACKUP_COUNT, encoding="utf-8"
        )
    except BlockingIOError:
        # A manual run beside the service, say. Two handlers on one file rotate each other's
        # copies away, so the first keeps it and this one keeps none.
        if lock is not None:
            lock.close()
        logging.warning("This process keeps no recent log, because another process is already keeping %r", path)
        return None
    except OSError as exc:
        if lock is not None:
            lock.close()
        logging.warning(
            "This process's recent log cannot be kept at %r, so an MCP client cannot read it back: %s",
            path,
            render_external(exc),
        )
        return None
    _LOCK = lock
    handler.addFilter(OwnRecordsOnly())
    handler.setFormatter(RecentLogFormatter("%(asctime)s %(levelname)s %(message)s"))
    handler._recent_log_handler = True  # pyright: ignore[reportAttributeAccessIssue] - a marker of our own, read back with getattr
    # Also tagged as configure_logging's own, so a later reconfiguration removes it with the
    # rest rather than leaving it writing beside a fresh set.
    handler._send_to_influx_handler = True  # pyright: ignore[reportAttributeAccessIssue] - a marker of our own, read back with getattr
    logging.getLogger().addHandler(handler)
    return handler


def detach() -> None:
    """Stop keeping this process's recent log, where :func:`attach` started it."""
    global _LOCK
    root = logging.getLogger()
    for handler in list(root.handlers):
        if getattr(handler, "_recent_log_handler", False):
            root.removeHandler(handler)
            handler.close()
    if _LOCK is not None:
        _LOCK.close()
        _LOCK = None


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
        entries (list): the newest matching entries, newest first, at most the limit asked for
        matched (int): how many entries matched, of which ``entries`` is the newest
        processes (list): every process with a log, whether or not it was read
        unreadable (dict): file name to the reason it could not be read
        trimmed (list): files larger than :data:`READ_CAP_BYTES`, of which only the newest part was read
        oldest (dict): each process read to its oldest entry, matching or not. Per process,
            because each rotates on its own: a busy control's log reaches back hours where a
            quiet service's reaches back days
    """

    entries: list
    matched: int
    processes: list
    unreadable: dict
    trimmed: list
    oldest: dict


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


def _read_tail(path):  # noqa: DOC502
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


def read_entries(directory, process=None, since=None, until=None, min_level=None, contains=None, limit=None):  # noqa: DOC503
    """Read and filter the recent log, every rotated copy included.

    Returns rather than raises for a file it cannot read, because the other files' entries are
    still worth having: the failure is in ``unreadable``. Raises only where nothing at all can
    be read.

    Holds one file's entries and the newest ``limit`` matches at a time, never every process's
    whole log, because this runs inside the collector service.

    Args:
        directory (str): the recent log directory
        process (str or None): only this process's entries; every process's when None
        since (str or None): only entries at or after this UTC RFC 3339 time
        until (str or None): only entries at or before this UTC RFC 3339 time
        min_level (int or None): only entries at this ``logging`` level or above
        contains (str or None): only entries whose text contains this, ignoring case
        limit (int or None): the most entries kept; every match when None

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
    unreadable, trimmed, oldest = {}, [], {}
    # A min-heap of the newest matches so far, keyed by time and then by the order read, so entries
    # logged in the same millisecond keep the order they were written in.
    newest, matched, order = [], 0, 0
    for name in sorted(files) if process is None else [process]:
        for file_name in files[name]:
            for entry in _read_file(directory, file_name, name, unreadable, trimmed):
                if name not in oldest or entry.time < oldest[name]:
                    oldest[name] = entry.time
                if _matches(entry, since, until, min_level, needle):
                    matched += 1
                    order += 1
                    _keep_newest(newest, (entry.time, order, entry), limit)
    entries = [entry for _, _, entry in sorted(newest, key=lambda item: item[:2], reverse=True)]
    return LogRead(entries, matched, sorted(files), unreadable, trimmed, oldest)


def _read_file(directory, file_name, process, unreadable, trimmed):
    """Parse one file, recording rather than raising a failure to read it.

    Args:
        directory (str): the recent log directory
        file_name (str): the file
        process (str): which process wrote it
        unreadable (dict): where a file that cannot be read is recorded, with why
        trimmed (list): where a file read only in part is recorded

    Returns:
        list: its entries, or none where it could not be read
    """
    try:
        text, was_trimmed = _read_tail(os.path.join(directory, file_name))
    except OSError as exc:
        unreadable[file_name] = render_external(exc)
        return []
    if was_trimmed:
        trimmed.append(file_name)
    return parse(text, process)


def _keep_newest(newest, item, limit) -> None:
    """Add one match to a min-heap holding the newest ``limit`` of them.

    Args:
        newest (list): the heap of ``(time, order, entry)``
        item (tuple): the match, as ``(time, order, entry)``
        limit (int or None): the most kept; every match when None
    """
    if limit is None or len(newest) < limit:
        heapq.heappush(newest, item)
    elif item[:2] > newest[0][:2]:
        heapq.heapreplace(newest, item)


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
