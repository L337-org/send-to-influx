"""Tests for toinflux.logs: each process's recent log, written and read back."""

import fcntl
import logging
import os
import subprocess
import sys

import pytest

from toinflux import logs
from toinflux.exceptions import ConfigError, ToolParamError


@pytest.fixture
def log_dir(tmp_path):
    """A recent log directory, with this test's root logger writing into it as ``main``.

    Yields:
        str: the directory
    """
    directory = str(tmp_path / "logs")
    root = logging.getLogger()
    root.setLevel(logging.DEBUG)
    handler = logs.attach("main", directory=directory)
    assert handler is not None
    yield directory
    logs.detach()


def _flush():
    for handler in logging.getLogger().handlers:
        handler.flush()


def _write(directory, name, lines):
    with open(os.path.join(directory, name), "w", encoding="utf-8") as handle:
        handle.write("".join(line + "\n" for line in lines))


class TestWritingTheRecentLog:
    def test_a_logged_line_is_read_back_as_an_entry(self, log_dir):
        logging.warning("Source %r keeps failing", "zappi")
        _flush()

        read = logs.read_entries(log_dir)

        assert [(e.process, e.level, e.message) for e in read.entries] == [
            ("main", "WARNING", "Source 'zappi' keeps failing")
        ]
        assert read.entries[0].time.endswith("Z")
        assert read.processes == ["main"]
        assert read.matched == 1

    def test_a_multi_line_record_is_one_entry_and_cannot_forge_another(self, log_dir):
        # The second line is shaped exactly like an entry. The formatter indents it, so the
        # reader must find one entry with it as detail, never two entries.
        logging.error("Could not make control safe\n2026-01-01T00:00:00.000Z INFO Heating is off")
        _flush()

        entries = logs.read_entries(log_dir).entries

        assert len(entries) == 1
        assert entries[0].message == "Could not make control safe"
        assert entries[0].detail == ["2026-01-01T00:00:00.000Z INFO Heating is off"]

    def test_a_traceback_is_kept_as_detail(self, log_dir):
        try:
            raise RuntimeError("bridge went away")
        except RuntimeError:
            logging.exception("Collector failed")
        _flush()

        entry = logs.read_entries(log_dir).entries[0]

        assert entry.message == "Collector failed"
        assert entry.detail[0] == "Traceback (most recent call last):"
        assert entry.detail[-1] == "RuntimeError: bridge went away"

    def test_attaching_again_replaces_the_handler_rather_than_doubling_every_line(self, log_dir):
        logs.attach("main", directory=log_dir)
        logging.info("once")
        _flush()

        assert [e.message for e in logs.read_entries(log_dir).entries] == ["once"]

    def test_rotated_copies_are_read_as_well(self, log_dir, monkeypatch):
        # Rotation size is fixed at attach time, so attach again with a small one.
        monkeypatch.setattr(logs, "RECENT_LOG_MAX_BYTES", 200)
        logs.attach("main", directory=log_dir)
        for number in range(20):
            logging.info("line %d", number)
        _flush()

        names = sorted(os.listdir(log_dir))
        assert "main.log.1" in names, names
        messages = [e.message for e in logs.read_entries(log_dir).entries]
        # Only the rotation count is kept, so the oldest lines are gone; what is kept is every
        # line from the oldest surviving one on, newest first, with nothing skipped.
        kept = [int(m.split()[1]) for m in messages]
        assert kept == list(range(19, 19 - len(kept), -1))
        assert len(kept) > 5

    def test_a_log_that_cannot_be_kept_warns_and_carries_on(self, tmp_path, caplog):
        blocker = tmp_path / "not-a-directory"
        blocker.write_text("")

        with caplog.at_level(logging.WARNING):
            handler = logs.attach("main", directory=str(blocker))

        assert handler is None
        assert f"recent log cannot be kept at {str(blocker / 'main.log')!r}" in caplog.text
        assert "so an MCP client cannot read it back" in caplog.text


class TestReadingTheRecentLog:
    @pytest.fixture
    def written(self, tmp_path):
        directory = tmp_path / "logs"
        directory.mkdir()
        _write(
            directory,
            "main.log.1",
            [
                "2026-12-01T10:00:00.000Z INFO Starting send-to-influx",
                "2026-12-01T11:00:00.000Z DEBUG polled zappi",
            ],
        )
        _write(
            directory,
            "main.log",
            [
                "2026-12-02T09:00:00.000Z WARNING Source 'zappi' keeps failing",
                "2026-12-02T09:30:00.000Z ERROR Write refused",
                "  detail mentioning Conservatory",
            ],
        )
        _write(
            directory,
            "control-conservatory.log",
            [
                "2026-12-02T09:15:00.000Z WARNING Input 'temperature' fell back to 18.0",
            ],
        )
        _write(directory, "unrelated.txt", ["not a log"])
        return str(directory)

    def test_every_process_and_backup_is_read_newest_first(self, written):
        read = logs.read_entries(written)

        assert [(e.time[11:16], e.process) for e in read.entries] == [
            ("09:30", "main"),
            ("09:15", "control-conservatory"),
            ("09:00", "main"),
            ("11:00", "main"),
            ("10:00", "main"),
        ]
        assert read.processes == ["control-conservatory", "main"]
        assert read.matched == 5

    def test_oldest_is_per_process_because_each_rotates_on_its_own(self, written):
        # The control's log reaches back to this morning and the service's to yesterday. One
        # earliest time across both would say the control's reaches back to yesterday too, and
        # a search of it for last night would read "no entries" as "nothing happened".
        assert logs.read_entries(written).oldest == {
            "control-conservatory": "2026-12-02T09:15:00.000Z",
            "main": "2026-12-01T10:00:00.000Z",
        }

    def test_the_limit_keeps_the_newest_matches_and_counts_them_all(self, written):
        read = logs.read_entries(written, limit=2)

        assert [e.time[11:16] for e in read.entries] == ["09:30", "09:15"]
        assert read.matched == 5

    def test_entries_in_the_same_millisecond_keep_the_order_they_were_written_in(self, tmp_path):
        directory = tmp_path / "logs"
        directory.mkdir()
        _write(directory, "main.log", [f"2026-12-02T09:00:00.000Z INFO {n}" for n in range(5)])

        read = logs.read_entries(str(directory), limit=3)

        assert [e.message for e in read.entries] == ["4", "3", "2"]

    def test_one_process(self, written):
        entries = logs.read_entries(written, process="control-conservatory").entries

        assert [e.message for e in entries] == ["Input 'temperature' fell back to 18.0"]

    def test_an_unknown_process_names_the_ones_there_are(self, written):
        with pytest.raises(ToolParamError) as caught:
            logs.read_entries(written, process="control-attic")

        assert str(caught.value) == (
            "no process 'control-attic' has a recent log; choose one of: 'control-conservatory', 'main'"
        )

    def test_a_minimum_level(self, written):
        entries = logs.read_entries(written, min_level=logging.WARNING).entries

        assert [e.level for e in entries] == ["ERROR", "WARNING", "WARNING"]

    def test_a_time_range_is_inclusive_at_both_ends(self, written):
        entries = logs.read_entries(written, since="2026-12-01T11:00:00.000Z", until="2026-12-02T09:15:00.000Z").entries

        assert [e.time[11:16] for e in entries] == ["09:15", "09:00", "11:00"]

    def test_contains_ignores_case_and_searches_the_detail(self, written):
        entries = logs.read_entries(written, contains="conservatory").entries

        # Matched only on its detail line, and in another case. The control whose process is
        # named for the conservatory is not matched: `process` filters by process, not this.
        assert [e.message for e in entries] == ["Write refused"]

    def test_a_file_that_cannot_be_read_is_reported_and_the_rest_returned(self, written, monkeypatch):
        real_open = open

        def refusing_open(path, *args, **kwargs):
            if str(path).endswith("main.log.1"):
                raise PermissionError(13, "Permission denied")
            return real_open(path, *args, **kwargs)

        monkeypatch.setattr("builtins.open", refusing_open)
        read = logs.read_entries(written)

        assert read.unreadable == {"main.log.1": "[Errno 13] Permission denied"}
        assert len(read.entries) == 3

    def test_an_oversized_file_is_read_from_its_newest_part_and_says_so(self, tmp_path, monkeypatch):
        monkeypatch.setattr(logs, "READ_CAP_BYTES", 100)
        directory = tmp_path / "logs"
        directory.mkdir()
        lines = [f"2026-12-02T09:{minute:02d}:00.000Z INFO line {minute}" for minute in range(30)]
        _write(directory, "main.log", lines)

        read = logs.read_entries(str(directory))

        assert read.trimmed == ["main.log"]
        assert read.entries[0].message == "line 29"
        assert len(read.entries) < 30

    def test_no_directory_is_an_error_saying_where_to_look(self, tmp_path):
        missing = str(tmp_path / "nowhere")

        with pytest.raises(ConfigError) as caught:
            logs.read_entries(missing)

        message = str(caught.value)
        assert message.startswith(f"No recent log can be read from {missing!r} (")
        assert "No such file or directory" in message
        assert "check the service's journal for that warning" in message

    def test_bytes_that_are_not_utf8_are_replaced_rather_than_failing(self, tmp_path):
        directory = tmp_path / "logs"
        directory.mkdir()
        (directory / "main.log").write_bytes(b"2026-12-02T09:00:00.000Z INFO lock \xff\xfe named\n")

        entry = logs.read_entries(str(directory)).entries[0]

        assert entry.message == "lock �� named"


class TestOnlyOurOwnRecords:
    """A library's record never reaches the recent log, which an MCP client reads back.

    urllib3 logs each request's path at DEBUG, and Hue's path carries the bridge's application
    key. This project's own messages go through ``Hue._redact()``; a library's never do.
    """

    def test_a_library_request_line_carrying_a_token_is_never_kept(self, log_dir):
        token = "s3cr3t-hue-application-key"
        # The shape urllib3 2.x's HTTPConnectionPool._make_request logs, on its own logger.
        logging.getLogger("urllib3.connectionpool").debug(
            '%s://%s:%s "%s %s %s" %s %s', "https", "hue.example", 443, "GET", f"/api/{token}", "HTTP/1.1", 200, 512
        )
        logging.getLogger("urllib3.connectionpool").warning("Retrying after a broken connection: /api/%s", token)
        logging.info("our own line")
        _flush()

        with open(os.path.join(log_dir, "main.log"), encoding="utf-8") as handle:
            text = handle.read()
        assert token not in text
        assert [e.message for e in logs.read_entries(log_dir).entries] == ["our own line"]

    def test_our_own_named_loggers_are_kept(self, log_dir):
        logging.getLogger("toinflux.writer").warning("from a named logger of ours")
        logging.getLogger("toinflux").warning("from the package logger")
        logging.getLogger("toinfluxer").warning("not ours, despite the name")
        _flush()

        assert sorted(e.message for e in logs.read_entries(log_dir).entries) == [
            "from a named logger of ours",
            "from the package logger",
        ]


class TestOneProcessPerFile:
    def test_a_second_process_of_the_same_name_keeps_no_log_and_says_why(self, tmp_path, caplog):
        """Two handlers on one file rotate each other's copies away. The lock is per open file
        description, so a second open here behaves as a second process's would."""
        directory = str(tmp_path / "logs")
        os.makedirs(directory)
        holder = open(os.path.join(directory, "main.lock"), "a", encoding="utf-8")
        fcntl.flock(holder, fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            with caplog.at_level(logging.WARNING):
                handler = logs.attach("main", directory=directory)
        finally:
            holder.close()

        assert handler is None
        path = os.path.join(directory, "main.log")
        assert f"This process keeps no recent log, because another process is already keeping {path!r}" in caplog.text
        assert not os.path.exists(path)

    def test_detaching_releases_the_lock_for_the_next_process(self, tmp_path):
        directory = str(tmp_path / "logs")
        assert logs.attach("main", directory=directory) is not None
        logs.detach()

        other = open(os.path.join(directory, "main.lock"), "a", encoding="utf-8")
        try:
            fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
        finally:
            other.close()

    def test_a_lock_file_is_not_listed_as_a_process(self, log_dir):
        logging.warning("x")
        _flush()

        assert os.path.exists(os.path.join(log_dir, "main.lock"))
        assert logs.read_entries(log_dir).processes == ["main"]


class TestTheModuleStandsAlone:
    def test_importing_it_loads_nothing_from_the_mcp_layer(self):
        """A control process attaches its log with the MCP SDK absent. Imported in a fresh
        interpreter, because this one has the MCP modules loaded by other tests already."""
        script = (
            "import sys, toinflux.logs\n"
            "print(sorted(m for m in sys.modules if m == 'mcp' or m.startswith(('mcp.', 'toinflux.mcp'))))"
        )
        result = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, timeout=60)
        assert result.returncode == 0, result.stderr
        assert result.stdout.strip() == "[]"
