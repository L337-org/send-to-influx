"""Unit tests for johomu.cli (signal_handler, main, helper functions)."""

import argparse
import calendar
import contextlib
import itertools
import json
import logging
import os
import signal
import sys
import threading
import time
import zoneinfo
from types import MethodType, SimpleNamespace
from unittest.mock import ANY, MagicMock, call, patch
import pytest
import requests
from johomu import cli
import johomu.logs
import johomu.writer
from johomu.controls import controls_enabled
from johomu.exceptions import ConfigError, SourceConnectionError
from johomu.general import next_collection_time
from johomu.speedtest import Speedtest
from johomu.influx import DataHandler, InfluxWriteError
from johomu.writer import InfluxWriter
from tests.harness.settings_files import write_settings_text


class TestSignalHandler:
    """Tests for signal_handler."""

    def test_signal_handler_exits_with_zero(self):
        """signal_handler prints message and exits with 0."""
        with patch("johomu.cli.sys.exit") as mock_exit:
            cli.signal_handler(2, None)
            mock_exit.assert_called_once_with(0)

    def test_signal_handler_accepts_frame(self):
        """signal_handler accepts frame argument (no crash)."""
        with patch("johomu.cli.sys.exit"):
            cli.signal_handler(2, object())


class TestRegisterThreadDumpHandler:
    """Tests for register_thread_dump_handler."""

    def test_registers_on_a_platform_with_sigusr1(self):
        with patch("johomu.cli.faulthandler.register") as mock_register:
            cli.register_thread_dump_handler()

        mock_register.assert_called_once_with(signal.SIGUSR1, all_threads=True)

    def test_skips_registration_when_sigusr1_is_unavailable(self):
        """Windows (and any other platform without SIGUSR1) must not raise
        AttributeError here - that would take down startup entirely, including
        plain --version/--help runs, since this is called unconditionally near
        the top of main()."""

        class _SignalModuleWithoutSigusr1:
            """A stand-in for the signal module with SIGUSR1 deleted."""

        with (
            patch("johomu.cli.signal", _SignalModuleWithoutSigusr1()),
            patch("johomu.cli.faulthandler.register") as mock_register,
        ):
            cli.register_thread_dump_handler()  # must not raise

        mock_register.assert_not_called()

    def test_degrades_to_a_warning_when_register_itself_fails(self):
        """e.g. stderr has no real file descriptor (observed under pytest's
        captured output) - an optional diagnostic must not crash the process."""
        with patch("johomu.cli.faulthandler.register", side_effect=OSError("no fileno")):
            cli.register_thread_dump_handler()  # must not raise


class TestMain:
    """Tests for main."""

    def test_main_dump_mode_prints_json_and_exits(self, mock_main_deps):
        """main with -d/--dump gets data, prints JSON, and exits 0."""
        mock_handler, _ = mock_main_deps
        mock_handler.get_data.return_value = {"temp": 21}
        with (
            patch("johomu.cli.print") as mock_print,
            patch("johomu.cli.sys.argv", ["johomu", "-d"]),
            patch("johomu.cli.sys.exit", side_effect=SystemExit(0)) as mock_exit,
        ):
            with pytest.raises(SystemExit):
                cli.main()
            mock_exit.assert_called_once_with(0)
            mock_handler.get_data.assert_called_once()
            mock_print.assert_called_once()
            call_arg = mock_print.call_args[0][0]
            assert "temp" in call_arg

    def test_a_one_shot_run_keeps_no_recent_log(self, mock_main_deps, tmp_path, monkeypatch):
        """--dump may run as root, and a root-owned log in the state directory would be one the
        service could then not rotate."""
        monkeypatch.setenv("STATE_DIRECTORY", str(tmp_path / "state"))
        with (
            patch("johomu.cli.print"),
            patch("johomu.cli.sys.argv", ["johomu", "-d"]),
            patch("johomu.cli.sys.exit", side_effect=SystemExit(0)),
        ):
            with pytest.raises(SystemExit):
                cli.main()
        assert not (tmp_path / "state" / "logs").exists()

    def test_a_control_process_does_not_open_the_services_recent_log(self, mock_main_deps, tmp_path, monkeypatch):
        """It keeps one of its own, and two processes rotating one file corrupt it."""
        monkeypatch.setenv("STATE_DIRECTORY", str(tmp_path / "state"))
        with (
            patch("johomu.cli._run_control_and_exit", side_effect=SystemExit(0)),
            patch("johomu.cli.sys.argv", ["johomu", "--control", "conservatory"]),
        ):
            with pytest.raises(SystemExit):
                cli.main()
        assert not (tmp_path / "state" / "logs" / "main.log").exists()

    def test_the_service_keeps_a_recent_log_as_main(self, mock_main_deps, tmp_path, monkeypatch):
        monkeypatch.setenv("STATE_DIRECTORY", str(tmp_path / "state"))
        with (
            patch("johomu.cli.run_workers"),
            patch("johomu.cli.sys.argv", ["johomu"]),
        ):
            cli.main()
        logging.warning("a collector said something")
        for handler in logging.getLogger().handlers:
            handler.flush()
        read = johomu.logs.read_entries(str(tmp_path / "state" / "logs"))
        assert read.processes == ["main"]
        assert read.entries[0].message == "a collector said something"

    def test_main_dump_mode_exits_two_on_source_connection_error(self, mock_main_deps):
        """main with -d/--dump exits 2 (not an unhandled traceback) on a SourceConnectionError."""
        mock_handler, _ = mock_main_deps
        mock_handler.get_data.side_effect = SourceConnectionError("401 Unauthorized")
        with (
            patch("johomu.cli.sys.argv", ["johomu", "-d"]),
            patch("johomu.cli.sys.exit", side_effect=SystemExit(2)) as mock_exit,
        ):
            with pytest.raises(SystemExit):
                cli.main()
            mock_exit.assert_called_once_with(2)

    def test_main_print_mode_one_iteration(self, mock_main_deps):
        """main with --print runs one loop iteration then we break via sleep."""
        mock_handler, _ = mock_main_deps
        mock_handler.get_data.return_value = {"x": 1}
        with (
            patch("johomu.cli.time.time", return_value=1000.0),
            patch("johomu.cli.time.strftime", return_value="Thu, 01 Jan 1970 00:00:00 UTC"),
            patch("johomu.cli.time.sleep", side_effect=SystemExit(0)),
            patch("johomu.cli.sys.argv", ["johomu", "-p", "-s", "hue"]),
        ):
            with pytest.raises(SystemExit):
                cli.main()
            assert mock_handler.get_data.called

    def test_main_send_mode_one_iteration(self, mock_main_deps):
        """main without --print sends data once then we break via sleep."""
        mock_handler, _ = mock_main_deps
        mock_handler.get_data.return_value = {"x": 1}
        with (
            patch("johomu.cli.time.time", return_value=1000.0),
            patch("johomu.cli.time.sleep", side_effect=SystemExit(0)),
            patch("johomu.cli.sys.argv", ["johomu", "-s", "hue"]),
        ):
            with pytest.raises(SystemExit):
                cli.main()
            mock_handler.send_data.assert_called()

    def test_main_uses_source_arg(self, mock_main_deps):
        """main with -s source passes source to get_class."""
        _, mock_get_class = mock_main_deps
        with (
            patch("johomu.cli.time.sleep", side_effect=SystemExit(0)),
            patch("johomu.cli.sys.argv", ["johomu", "-s", "zappi"]),
        ):
            with pytest.raises(SystemExit):
                cli.main()
            mock_get_class.assert_called_once_with("zappi", None, instance="zappi")

    def test_main_uses_settings_arg(self, mock_main_deps):
        """main with --settings passes the path through to load_settings and get_class."""
        _, mock_get_class = mock_main_deps
        with (
            patch("johomu.cli.time.sleep", side_effect=SystemExit(0)),
            patch(
                "johomu.cli.sys.argv",
                ["johomu", "-s", "zappi", "--settings", "/etc/johomu/settings.yaml"],
            ),
        ):
            with pytest.raises(SystemExit):
                cli.main()
            mock_get_class.assert_called_once_with("zappi", "/etc/johomu/settings.yaml", instance="zappi")

    def test_main_registers_sigterm_handler(self, mock_main_deps):
        """main registers signal_handler for both SIGINT and SIGTERM."""
        with (
            patch("johomu.cli.signal.signal") as mock_signal,
            patch("johomu.cli.time.sleep", side_effect=SystemExit(0)),
            patch("johomu.cli.sys.argv", ["johomu"]),
        ):
            with pytest.raises(SystemExit):
                cli.main()
            registered = [c[0][0] for c in mock_signal.call_args_list]
            assert signal.SIGINT in registered
            assert signal.SIGTERM in registered

    def test_main_without_source_runs_configured_sources(self):
        """main without --source starts multi-source mode using settings sources list."""
        with (
            patch("johomu.cli.signal.signal"),
            patch("johomu.cli.johomu.load_settings") as mock_load_settings,
            patch("johomu.cli.run_workers") as mock_run_workers,
            patch("johomu.cli.sys.argv", ["johomu"]),
        ):
            mock_load_settings.return_value = {
                "sources": ["hue", "zappi", "speedtest"],
                "stagger_seconds": 3,
                # A real bridge: hue expands to one worker per *configured* bridge, so a
                # hue with no block at all would correctly expand to no worker and drop
                # out of the list these tests are checking. zappi is instanced the same way
                # now - one worker per configured device - so it needs a real device here for
                # the same reason.
                "hue": {"db": "hue_db", "interval": 60, "host": "hue.example.com", "user": "tok"},
                "zappi": {"db": "zappi_db", "interval": 60, "serial": "12345"},
            }
            cli.main()
            mock_run_workers.assert_called_once()
            call_args = mock_run_workers.call_args[0]
            # zappi carries its device label, which for a legacy single-device block defaults
            # to the source name; speedtest has no instances at all and stays None.
            assert call_args[0] == [("hue", "hue.example.com"), ("zappi", "zappi"), ("speedtest", None)]
            assert call_args[2] == 3

    def test_main_logs_sources_on_multi_source_startup(self, caplog):
        """main logs the configured sources list when starting in multi-source mode."""
        with (
            patch("johomu.cli.signal.signal"),
            patch("johomu.cli.johomu.load_settings") as mock_load_settings,
            patch("johomu.cli.run_workers"),
            patch("johomu.cli.sys.argv", ["johomu"]),
            caplog.at_level("INFO"),
        ):
            mock_load_settings.return_value = {
                "sources": ["hue", "zappi", "speedtest"],
                "stagger_seconds": 3,
                # A real bridge: hue expands to one worker per *configured* bridge, so a
                # hue with no block at all would correctly expand to no worker and drop
                # out of the list these tests are checking. zappi is instanced the same way
                # now - one worker per configured device - so it needs a real device here for
                # the same reason.
                "hue": {"db": "hue_db", "interval": 60, "host": "hue.example.com", "user": "tok"},
                "zappi": {"db": "zappi_db", "interval": 60, "serial": "12345"},
            }
            cli.main()
            assert any("workers=hue@hue.example.com, zappi, speedtest" in record.message for record in caplog.records)

    def test_main_logs_source_on_single_source_startup(self, mock_main_deps, caplog):
        """main logs the source name when started with -s/--source."""
        with (
            patch("johomu.cli.time.sleep", side_effect=SystemExit(0)),
            patch("johomu.cli.sys.argv", ["johomu", "-s", "zappi"]),
            caplog.at_level("INFO"),
        ):
            with pytest.raises(SystemExit):
                cli.main()
            assert any("workers=zappi" in record.message for record in caplog.records)

    def test_main_exits_when_nothing_configured(self, caplog):
        """main with no --source and no (or empty) sources: list logs plainly that
        nothing is configured and exits 1, rather than falling back to any default -
        default_source was removed rather than deprecated (see architecture/runtime.md)."""
        with (
            patch("johomu.cli.signal.signal"),
            patch("johomu.cli.johomu.load_settings") as mock_load_settings,
            patch("johomu.cli.sys.argv", ["johomu"]),
            patch("johomu.cli.sys.exit", side_effect=SystemExit(1)) as mock_exit,
            caplog.at_level("INFO"),
        ):
            mock_load_settings.return_value = {}
            with pytest.raises(SystemExit):
                cli.main()
            mock_exit.assert_called_once_with(1)
            messages = [record.message for record in caplog.records]
            # The normal startup banner still appears - even for an exit, so the
            # journal always shows the version before anything else.
            assert any("workers=none" in message for message in messages)
            assert any("No sources are configured" in message for message in messages)

    def test_main_keeps_running_with_nothing_to_collect_while_the_mcp_server_runs(self, caplog):
        """The MCP server is how a first collector is added, so exiting would take that away."""
        settings = {"sources": [], "mcp": {"user": "u", "password": "p"}}
        with (
            patch("johomu.cli.signal.signal"),
            patch("johomu.cli.johomu.load_settings", return_value=settings),
            patch("johomu.cli.johomu.writer.configure"),
            patch("johomu.cli.maybe_start_mcp_server", return_value=MagicMock()) as start,
            patch("johomu.cli.run_workers") as run,
            patch("johomu.cli.sys.argv", ["johomu"]),
            caplog.at_level("INFO"),
        ):
            cli.main()
        pool = run.call_args.kwargs["pool"]
        assert start.call_args.kwargs["pool"] is pool and pool.stay_up is True and pool.units == []
        assert "Nothing to collect yet.  The service keeps running for the MCP server" in caplog.text
        assert "No sources are configured" not in caplog.text

    def test_main_still_exits_with_nothing_to_collect_for_named_sources_with_the_mcp_server(self):
        """Named sources override sources:, so no reload could bring a collector."""
        with (
            patch("johomu.cli.signal.signal"),
            patch("johomu.cli.johomu.load_settings", return_value={"mcp": {"user": "u", "password": "p"}}),
            patch("johomu.cli.johomu.expand_sources", return_value=[]),
            patch("johomu.cli.sys.argv", ["johomu", "-s", "hue"]),
            patch("johomu.cli.sys.exit", side_effect=SystemExit(1)),
            pytest.raises(SystemExit),
        ):
            cli.main()

    def test_main_exits_when_sources_list_is_explicitly_empty(self, caplog):
        """An explicit `sources: []` behaves the same as the key being absent."""
        with (
            patch("johomu.cli.signal.signal"),
            patch("johomu.cli.johomu.load_settings") as mock_load_settings,
            patch("johomu.cli.sys.argv", ["johomu"]),
            patch("johomu.cli.sys.exit", side_effect=SystemExit(1)) as mock_exit,
            caplog.at_level("INFO"),
        ):
            mock_load_settings.return_value = {"sources": []}
            with pytest.raises(SystemExit):
                cli.main()
            mock_exit.assert_called_once_with(1)
            assert any("No sources are configured" in record.message for record in caplog.records)

    def test_main_version_flag_prints_version_and_exits_zero(self, capsys):
        """main with --version prints the version string and exits 0, without needing settings."""
        with patch("johomu.cli.sys.argv", ["johomu", "--version"]):
            with pytest.raises(SystemExit) as exc_info:
                cli.main()
            assert exc_info.value.code == 0
        captured = capsys.readouterr()
        assert cli.__version__ in captured.out

    def test_main_check_config_prints_ok_and_exits_zero(self):
        """main with --check-config validates settings, prints a success message, and exits 0."""
        with (
            patch("johomu.cli.signal.signal"),
            patch("johomu.cli.johomu.load_settings") as mock_load_settings,
            patch("johomu.cli.johomu.validate_settings") as mock_validate_settings,
            patch("johomu.cli.print") as mock_print,
            patch("johomu.cli.sys.argv", ["johomu", "--check-config"]),
            patch("johomu.cli.sys.exit", side_effect=SystemExit(0)) as mock_exit,
        ):
            mock_load_settings.return_value = {"sources": ["hue"]}
            with pytest.raises(SystemExit):
                cli.main()
            mock_exit.assert_called_once_with(0)
            # warn=True: --check-config is the one mode whose job is reporting on the
            # configuration, so non-fatal findings belong in its output. Everywhere else
            # validate_settings() runs via load_settings() on every handler construction.
            mock_validate_settings.assert_called_once_with(
                {"sources": ["hue"]}, source=None, settings_path="settings.yaml", warn=True
            )
            # The verdict is the only thing on stdout; which files were checked goes to stderr.
            assert [c for c in mock_print.call_args_list if "file" not in c.kwargs] == [call("Configuration OK")]

    def test_main_check_config_with_no_sources_passes_with_a_note_where_the_mcp_server_runs(self):
        """The service starts and waits for collectors to be added through MCP, so the check
        must not call that a configuration error; without the server it still is."""
        for mcp, expected_exit in (({"user": "u", "password": "p"}, 0), ({}, 1)):
            with (
                patch("johomu.cli.signal.signal"),
                patch("johomu.cli.johomu.load_settings", return_value={"sources": [], "mcp": mcp}),
                patch("johomu.cli.johomu.validate_settings"),
                patch("johomu.cli.print") as mock_print,
                patch("johomu.cli.sys.argv", ["johomu", "--check-config"]),
                patch("johomu.cli.sys.exit", side_effect=SystemExit) as mock_exit,
            ):
                with pytest.raises(SystemExit):
                    cli.main()
            mock_exit.assert_called_once_with(expected_exit)
            said = " ".join(str(c.args[0]) for c in mock_print.call_args_list)
            assert ("Note: no sources are configured" in said) is (expected_exit == 0)

    def test_main_check_config_rejects_a_broken_stored_control(self, tmp_path, monkeypatch, capsys):
        """--check-config fails when a stored control is structurally wrong.

        Controls are configuration even though they do not live in settings.yaml. An
        operator running this is asking whether the installation would start cleanly, and
        a stage that forgets a device would otherwise surface at the moment a control
        process was meant to start actuating a heater.
        """
        from johomu.controls import save_control

        monkeypatch.setenv("STATE_DIRECTORY", str(tmp_path))
        save_control("conservatory", {"inputs": {}, "pid": {}, "output": {}, "devices": {}, "enabled": "yes"})

        with (
            patch("johomu.cli.signal.signal"),
            patch("johomu.cli.johomu.load_settings") as mock_load_settings,
            patch("johomu.cli.johomu.validate_settings"),
            patch("johomu.cli.sys.argv", ["johomu", "--check-config"]),
        ):
            mock_load_settings.return_value = {"sources": ["hue"]}
            with pytest.raises(SystemExit) as exc_info:
                cli.main()
        assert exc_info.value.code == 1
        captured = capsys.readouterr()
        assert "conservatory" in captured.err
        # The verdict goes to stderr and stdout stays clean, the same split every other
        # diagnostic here follows.
        assert "conservatory" not in captured.out

    def test_main_check_config_refuses_a_control_naming_an_unconfigured_source(self, tmp_path, monkeypatch):
        """The wiring, not the check: `validate_stored_controls` is what knows the rule, and
        it only applies it when --check-config hands it the settings. Dropping that argument
        leaves every other test here green while the check silently stops running."""
        from tests.test_controls import a_valid_control
        from johomu.controls import save_control

        monkeypatch.setenv("STATE_DIRECTORY", str(tmp_path))
        save_control("conservatory", a_valid_control())

        with (
            patch("johomu.cli.signal.signal"),
            patch("johomu.cli.johomu.load_settings") as mock_load_settings,
            patch("johomu.cli.johomu.validate_settings"),
            patch("johomu.cli.sys.argv", ["johomu", "--check-config"]),
        ):
            mock_load_settings.return_value = {
                "sources": ["hue"],
                "openmeteo": {"db": "weather", "interval": 900},
                "carbonintensity": {"db": "grid", "interval": 1800},
            }
            with pytest.raises(SystemExit) as exc_info:
                cli.main()
        assert exc_info.value.code == 1

    def test_main_check_config_passes_with_a_sound_stored_control(self, tmp_path, monkeypatch):
        """A well-formed control does not stop --check-config reporting OK."""
        from tests.test_controls import a_valid_control
        from johomu.controls import save_control

        monkeypatch.setenv("STATE_DIRECTORY", str(tmp_path))
        save_control("conservatory", a_valid_control())

        with (
            patch("johomu.cli.signal.signal"),
            patch("johomu.cli.johomu.load_settings") as mock_load_settings,
            patch("johomu.cli.johomu.validate_settings"),
            patch("johomu.cli.print") as mock_print,
            patch("johomu.cli.sys.argv", ["johomu", "--check-config"]),
            patch("johomu.cli.sys.exit", side_effect=SystemExit(0)),
        ):
            # Every source the example control names needs a section here, and to be listed
            # in `sources:`, because both are now part of what makes a stored control valid -
            # a control naming `hue` on a machine with no `hue` block used to pass this check
            # and then die on its first command, and one naming a disabled source used it.
            mock_load_settings.return_value = {
                "sources": ["hue", "openmeteo", "carbonintensity"],
                "hue": {"db": "hue_db", "interval": 300},
                "openmeteo": {"db": "weather", "interval": 900},
                "carbonintensity": {"db": "grid", "interval": 1800},
            }
            with pytest.raises(SystemExit):
                cli.main()
            printed = [call.args[0] for call in mock_print.call_args_list]
            assert "Configuration OK" in printed
            # The settings here carry no `controls:` block while a control is stored, so the
            # note about it fires too. That is the point of the note: "Configuration OK" on
            # its own is exactly the answer that sends somebody looking elsewhere when their
            # control is not running.
            assert any("controls.enabled is not true" in line for line in printed)

    def test_main_check_config_validates_explicit_source_argument(self, tmp_path):
        """--check-config also validates the source named by --source, even if it isn't in sources:.

        Uses a real settings file and the real validate_settings() (not mocked), since
        that's exactly the code path a fully-mocked test can't catch a gap in.
        """
        settings_path = tmp_path / "settings.yaml"
        write_settings_text(
            settings_path,
            """
sources:
  - "hue"
influx:
  url: "http://influx.example.com:8086"
  user: "u"
  password: "p"
hue:
  db: hue_db
  interval: 300
octopus:
  db: octopus_db
""",
        )
        with (
            patch("johomu.cli.signal.signal"),
            patch("johomu.cli.print") as mock_print,
            patch(
                "johomu.cli.sys.argv",
                ["johomu", "--check-config", "--source", "octopus", "--settings", str(settings_path)],
            ),
            patch("johomu.cli.sys.exit", side_effect=SystemExit(1)) as mock_exit,
        ):
            with pytest.raises(SystemExit):
                cli.main()
            mock_exit.assert_called_once_with(1)
            call_arg = mock_print.call_args[0][0]
            assert "octopus.interval is required" in call_arg

    def test_main_check_config_prints_error_and_exits_one_when_invalid(self):
        """main with --check-config prints the error and exits 1 when settings are invalid."""
        with (
            patch("johomu.cli.signal.signal"),
            patch("johomu.cli.johomu.load_settings", side_effect=ConfigError("influx.url is required")),
            patch("johomu.cli.print") as mock_print,
            patch("johomu.cli.sys.argv", ["johomu", "--check-config"]),
            patch("johomu.cli.sys.exit", side_effect=SystemExit(1)) as mock_exit,
        ):
            with pytest.raises(SystemExit):
                cli.main()
            mock_exit.assert_called_once_with(1)
            # On stderr, so --check-config's stdout carries only its verdict.
            mock_print.assert_called_with("Configuration error: influx.url is required", file=sys.stderr)
            assert not [c for c in mock_print.call_args_list if "file" not in c.kwargs]

    def test_main_verbose_flag_forces_debug_loglevel(self, mock_main_deps):
        """main with -v/--verbose overrides the configured loglevel with DEBUG."""
        with (
            patch("johomu.cli.time.sleep", side_effect=SystemExit(0)),
            patch("johomu.cli.sys.argv", ["johomu", "-v"]),
            patch("johomu.cli.johomu.configure_logging") as mock_configure_logging,
        ):
            with pytest.raises(SystemExit):
                cli.main()
            assert mock_configure_logging.call_args.kwargs["loglevel"] == "DEBUG"

    def test_main_uses_settings_loglevel_when_not_verbose(self, mock_main_deps):
        """main uses the 'loglevel' settings.yaml key when -v is not passed."""
        with (
            patch("johomu.cli.johomu.load_settings") as mock_load_settings,
            patch("johomu.cli.time.sleep", side_effect=SystemExit(0)),
            patch("johomu.cli.sys.argv", ["johomu"]),
            patch("johomu.cli.johomu.configure_logging") as mock_configure_logging,
        ):
            mock_load_settings.return_value = {"loglevel": "WARNING"}
            with pytest.raises(SystemExit):
                cli.main()
            assert mock_configure_logging.call_args.kwargs["loglevel"] == "WARNING"

    def test_main_passes_log_rotation_settings_through(self, mock_main_deps):
        """main forwards log_max_bytes/log_backup_count settings keys to configure_logging."""
        with (
            patch("johomu.cli.johomu.load_settings") as mock_load_settings,
            patch("johomu.cli.time.sleep", side_effect=SystemExit(0)),
            patch("johomu.cli.sys.argv", ["johomu"]),
            patch("johomu.cli.johomu.configure_logging") as mock_configure_logging,
        ):
            mock_load_settings.return_value = {
                "logfile": "/tmp/johomu-test.log",
                "log_max_bytes": 123,
                "log_backup_count": 7,
            }
            with pytest.raises(SystemExit):
                cli.main()
            kwargs = mock_configure_logging.call_args.kwargs
            assert kwargs["log_max_bytes"] == 123
            assert kwargs["log_backup_count"] == 7

    def test_main_logs_and_exits_one_when_configure_logging_raises_config_error(self, mock_main_deps):
        """main catches ConfigError from configure_logging (e.g. an unwritable logfile) and exits 1 cleanly."""
        with (
            patch("johomu.cli.sys.argv", ["johomu"]),
            patch("johomu.cli.johomu.configure_logging", side_effect=ConfigError("Cannot open logfile 'x'")),
            patch("johomu.cli.logging.critical") as mock_critical,
            patch("johomu.cli.sys.exit", side_effect=SystemExit(1)) as mock_exit,
        ):
            with pytest.raises(SystemExit):
                cli.main()
            mock_exit.assert_called_once_with(1)
            mock_critical.assert_called_once_with("%s", ANY)
            assert "Cannot open logfile" in str(mock_critical.call_args[0][1])

    def test_main_multi_source_dump_requires_source(self):
        """main in multi-source mode exits when --dump is used without --source."""
        with (
            patch("johomu.cli.signal.signal"),
            patch("johomu.cli.johomu.load_settings") as mock_load_settings,
            patch("johomu.cli.sys.argv", ["johomu", "--dump"]),
            patch("johomu.cli.sys.exit", side_effect=SystemExit(1)) as mock_exit,
        ):
            mock_load_settings.return_value = {
                "sources": ["hue", "zappi"],
            }
            with pytest.raises(SystemExit):
                cli.main()
            mock_exit.assert_called_once_with(1)


class TestHelpers:
    """Tests for helper functions used by multi-source mode."""

    def test_get_backoff_delay_caps_at_max(self):
        """get_backoff_delay caps large failure counts at configured maximum."""
        delay = cli.get_backoff_delay(10_000, backoff_base_seconds=5, backoff_max_seconds=300)
        assert delay == 300

    def test_collect_source_data_uses_existing_handler(self):
        """collect_source_data uses the supplied handler instead of reloading one."""
        handler = MagicMock(STREAMING=False, instance=None)
        handler.get_data.return_value = {"x": 1}
        handler.source_settings = {"interval": 123}
        args = SimpleNamespace(print=False, dump=False, settings=None)

        interval = cli.collect_source_data("hue", args, handler)

        assert interval == 123
        handler.get_data.assert_called_once()
        handler.send_data.assert_called_once()

    def test_an_influxdb_outage_does_not_cost_a_collector_its_interval(
        self, sample_settings, influx_posts, monkeypatch
    ):
        """The failure this whole write path was rebuilt for. A write that could not reach
        InfluxDB used to raise out of collect_source_data, and the worker treated it like a
        device that could not be reached: it backed off from its interval to as long as 300s,
        and the readings in between were never taken. Now the point is spooled and collection
        returns the interval as though nothing had happened - which, for the collector, is
        true."""
        from johomu.influx import DataHandler

        with patch("johomu.influx.load_settings", return_value=sample_settings):
            handler = DataHandler(source="hue")
        handler.influx_header = "hue "
        # The base class has no get_data of its own; a collector supplies one.
        monkeypatch.setattr(handler, "get_data", MagicMock(return_value={"x": 1}), raising=False)
        handler.data = {"x": 1}
        influx_posts.side_effect = requests.exceptions.ConnectionError("down")
        args = SimpleNamespace(print=False, dump=False, settings=None)

        assert cli.collect_source_data("hue", args, handler) == sample_settings["hue"]["interval"]
        writer = johomu.writer.current()
        assert writer is not None
        assert writer.pending()

    def test_run_workers_coerces_invalid_stagger_to_zero(self):
        """run_workers falls back to zero stagger when value is invalid."""
        args = SimpleNamespace(print=False, dump=False, settings=None)
        fake_thread = MagicMock()
        fake_thread.is_alive.return_value = True

        with (
            patch("johomu.cli.create_source_worker") as mock_create_source_worker,
            patch("johomu.cli.spawn_source_thread", return_value=fake_thread),
            patch("johomu.cli.time.sleep", side_effect=SystemExit(0)),
        ):
            with pytest.raises(SystemExit):
                cli.run_workers([("hue", None), ("zappi", None)], args, "not-an-int")

        delays = {call.args[0]: call.args[1] for call in mock_create_source_worker.call_args_list}
        assert delays == {("hue", None): 0, ("zappi", None): 0}

    def test_create_source_worker_stops_permanently_on_config_error(self):
        """create_source_worker adds the source to stopped_sources and returns (no retry) on ConfigError."""
        handler = MagicMock(STREAMING=False, instance=None)
        handler.source_settings = {"interval": 60}
        handler.get_data.side_effect = ConfigError("bad config")
        args = SimpleNamespace(print=False, dump=False, settings=None)
        stopped_sources = set()

        with (
            patch("johomu.cli.johomu.get_class", return_value=handler),
            patch("johomu.cli.time.time", return_value=1000.0),
            patch("johomu.cli._pause"),
        ):
            worker = cli.create_source_worker(("hue", None), 0, args, stopped_sources)
            worker()  # should return normally, not raise or loop forever

        assert stopped_sources == {("hue", None)}
        handler.get_data.assert_called_once()

    def test_run_workers_does_not_restart_stopped_source(self):
        """run_workers does not restart a thread whose source gave up with a ConfigError."""
        args = SimpleNamespace(print=False, dump=False, settings=None)

        def make_dead_thread():
            thread = MagicMock()
            thread.is_alive.return_value = False
            return thread

        with (
            patch("johomu.cli.create_source_worker") as mock_create_source_worker,
            patch("johomu.cli.spawn_source_thread", side_effect=lambda worker: make_dead_thread()) as mock_spawn,
            patch("johomu.cli.time.sleep", side_effect=SystemExit(0)),
        ):
            # simulate "zappi" having already stopped permanently by the time the
            # supervisor loop runs its first check
            def fake_create_source_worker(unit, delay, worker_args, stopped_sources, last_activity, control):
                source, _ = unit
                if source == "zappi":
                    stopped_sources.add(("zappi", None))
                return MagicMock()

            mock_create_source_worker.side_effect = fake_create_source_worker

            with pytest.raises(SystemExit):
                cli.run_workers([("hue", None), ("zappi", None)], args, 0)

        # both threads report dead (2 initial spawns), but only "hue" (not in
        # stopped_sources) should have triggered a respawn attempt (3rd spawn)
        assert mock_spawn.call_count == 3


class TestStallDetection:
    """Tests for create_source_worker's last_activity stamping and
    check_for_stalled_sources - the watchdog for a thread that's alive but has
    stopped making any progress (the failure mode a plain thread.is_alive() check
    can't see, since a hung thread never dies)."""

    @staticmethod
    def _stop_after_one_full_iteration():
        """_pause side_effect: let the first call through (the scheduling
        sleep at the top of the loop) and raise on the second (the top of the
        *next* iteration), so the worker completes exactly one full cycle."""
        calls = {"n": 0}

        def fake_sleep(_control, _seconds):
            calls["n"] += 1
            if calls["n"] >= 2:
                raise SystemExit(0)

        return fake_sleep

    def test_initial_stamp_uses_the_scheduled_start_not_thread_creation_time(self):
        """A large source_start_delay (a big stagger_seconds, or many sources) can
        itself exceed the stall threshold - the initial stamp must reflect the
        scheduled first-run time (next_update), not the moment the thread was
        created, or the watchdog would flag a source as stalled while it's still
        in its intentional initial delay, before it's ever had a chance to run."""
        handler = MagicMock(STREAMING=False, instance=None)
        handler.source_settings = {"interval": 60}
        last_activity = {}
        large_start_delay = cli.STALL_WARNING_SECONDS * 2
        with (
            patch("johomu.cli.johomu.get_class", return_value=handler),
            patch("johomu.cli.time.time", return_value=1000.0),
            patch("johomu.cli._pause", side_effect=SystemExit(0)),
        ):
            args = SimpleNamespace(print=False, dump=False, settings=None)
            worker = cli.create_source_worker(("speedtest", None), large_start_delay, args, set(), last_activity)
            with pytest.raises(SystemExit):
                worker()

        assert last_activity[("speedtest", None)] == 1000.0 + large_start_delay

        # Confirm the watchdog agrees: right after thread creation, a source with
        # a delay this large must not be flagged, even though the delay itself
        # exceeds STALL_WARNING_SECONDS.
        stalled_sources = set()
        with patch("johomu.cli.time.time", return_value=1000.0 + cli.STALL_WARNING_SECONDS + 1):
            cli.check_for_stalled_sources([("speedtest", None)], set(), last_activity, stalled_sources)
        assert stalled_sources == set()

    def test_successful_cycle_stamps_last_activity_again(self):
        """The thread-start stamp alone isn't the interesting case - a completed
        cycle must advance it further, so a thread that's actually looping (not
        just recently started) keeps proving it's alive. A monotonically
        increasing fake clock avoids hardcoding exactly how many time.time()
        calls happen per iteration - only their relative order matters: the
        pre-loop stamp is the second call ever made (1001.0), so any later
        stamp proves the success branch, not just startup, wrote it."""
        handler = MagicMock(STREAMING=False, instance=None)
        handler.source_settings = {"interval": 60}
        last_activity = {}
        clock = itertools.count(1000.0, 1.0)
        with (
            patch("johomu.cli.johomu.get_class", return_value=handler),
            patch("johomu.cli.time.time", side_effect=lambda: next(clock)),
            patch("johomu.cli._pause", side_effect=self._stop_after_one_full_iteration()),
        ):
            args = SimpleNamespace(print=False, dump=False, settings=None)
            worker = cli.create_source_worker(("hue", None), 0, args, set(), last_activity)
            with pytest.raises(SystemExit):
                worker()

        assert last_activity[("hue", None)] > 1001.0

    def test_failed_cycle_also_stamps_last_activity(self):
        """A retried failure is already visible via its own WARNING - stamping it too
        means the watchdog only fires for a source that's stopped producing *either*
        signal, not one that's actively (and visibly) retrying. Uses a plain retryable
        exception (not ConfigError, which stops the worker permanently and is excluded
        from stall-checking entirely via stopped_sources)."""
        handler = MagicMock(STREAMING=False, instance=None)
        handler.source_settings = {"interval": 60}
        handler.get_data.side_effect = SourceConnectionError("connection reset")
        last_activity = {}
        clock = itertools.count(1000.0, 1.0)
        with (
            patch("johomu.cli.johomu.get_class", return_value=handler),
            patch("johomu.cli.time.time", side_effect=lambda: next(clock)),
            patch("johomu.cli._pause", side_effect=self._stop_after_one_full_iteration()),
        ):
            args = SimpleNamespace(print=False, dump=False, settings=None)
            worker = cli.create_source_worker(("hue", None), 0, args, set(), last_activity)
            with pytest.raises(SystemExit):
                worker()

        assert last_activity[("hue", None)] > 1001.0

    def test_last_activity_none_disables_stamping(self):
        """The default (no last_activity dict) is a no-op - existing callers that
        don't care about stall detection (e.g. other tests exercising retry logic
        in isolation) are unaffected."""
        handler = MagicMock(STREAMING=False, instance=None)
        handler.source_settings = {"interval": 60}
        handler.get_data.side_effect = ConfigError("bad config")
        with (
            patch("johomu.cli.johomu.get_class", return_value=handler),
            patch("johomu.cli.time.time", return_value=3000.0),
            patch("johomu.cli._pause"),
        ):
            args = SimpleNamespace(print=False, dump=False, settings=None)
            worker = cli.create_source_worker(("hue", None), 0, args, set())
            worker()  # should not raise despite no last_activity dict provided

    def test_stalled_source_logs_critical_once(self, caplog):
        now = 1000.0 + cli.STALL_WARNING_SECONDS + 1
        # Both keys must be work-unit tuples: keyed by a bare string, zappi would look
        # like it had never reported activity at all, so this test would pass while
        # silently not exercising the healthy-worker branch.
        last_activity = {("hue", None): 0.0, ("zappi", None): now - 1}
        stalled_sources = set()
        with (
            caplog.at_level("CRITICAL"),
            patch("johomu.cli.time.time", return_value=now),
        ):
            cli.check_for_stalled_sources([("hue", None), ("zappi", None)], set(), last_activity, stalled_sources)
            cli.check_for_stalled_sources([("hue", None), ("zappi", None)], set(), last_activity, stalled_sources)

        assert stalled_sources == {("hue", None)}
        critical_records = [r for r in caplog.records if r.levelname == "CRITICAL"]
        assert len(critical_records) == 1
        assert "hue" in critical_records[0].message
        assert "SIGUSR1" in critical_records[0].message

    def test_recovered_source_clears_the_stalled_flag(self):
        last_activity = {("hue", None): 0.0}
        stalled_sources = {("hue", None)}
        with patch("johomu.cli.time.time", return_value=1.0):
            cli.check_for_stalled_sources([("hue", None)], set(), last_activity, stalled_sources)

        assert stalled_sources == set()

    def test_stopped_sources_are_never_flagged(self):
        last_activity = {("hue", None): 0.0}
        stalled_sources = set()
        with patch("johomu.cli.time.time", return_value=1_000_000.0):
            cli.check_for_stalled_sources([("hue", None)], {("hue", None)}, last_activity, stalled_sources)

        assert stalled_sources == set()

    def test_source_with_no_recorded_activity_is_skipped(self):
        """A source that hasn't completed even its first stagger delay yet has no
        last_activity entry - shouldn't be flagged before it's had a chance to run."""
        stalled_sources = set()
        with patch("johomu.cli.time.time", return_value=1_000_000.0):
            cli.check_for_stalled_sources([("hue", None)], set(), {}, stalled_sources)

        assert stalled_sources == set()

    def test_long_interval_source_is_not_flagged_after_the_flat_threshold(self):
        """A source that legitimately sleeps for its own configured interval between
        cycles (e.g. speedtest's 6-hour default) must not be flagged as stalled just
        because that interval exceeds STALL_WARNING_SECONDS - it would otherwise fire
        on every single cycle of every long-interval source."""
        settings = {"speedtest": {"interval": 21600}}
        last_activity = {("speedtest", None): 0.0}
        stalled_sources = set()

        # Well past STALL_WARNING_SECONDS (900s), but well within one configured
        # interval - a perfectly healthy source sitting in its normal sleep.
        with patch("johomu.cli.time.time", return_value=3600.0):
            cli.check_for_stalled_sources([("speedtest", None)], set(), last_activity, stalled_sources, settings)

        assert stalled_sources == set()

    def test_long_interval_source_is_flagged_after_several_missed_intervals(self):
        """The threshold still fires eventually - after STALL_INTERVAL_MULTIPLIER
        missed cycles - so a genuinely stuck long-interval source is still caught,
        just not on every ordinary sleep."""
        settings = {"speedtest": {"interval": 21600}}
        last_activity = {("speedtest", None): 0.0}
        stalled_sources = set()
        past_threshold = 21600 * cli.STALL_INTERVAL_MULTIPLIER + 1

        with patch("johomu.cli.time.time", return_value=past_threshold):
            cli.check_for_stalled_sources([("speedtest", None)], set(), last_activity, stalled_sources, settings)

        assert stalled_sources == {("speedtest", None)}

    def test_short_interval_source_keeps_the_flat_floor(self):
        """A short-interval source (e.g. 300s) should still use the flat
        STALL_WARNING_SECONDS floor, not a tiny multiple of its own interval -
        STALL_INTERVAL_MULTIPLIER * 300 (900s) happens to equal the floor exactly,
        but this pins the behaviour rather than relying on that coincidence."""
        settings = {"hue": {"interval": 60}}
        last_activity = {("hue", None): 0.0}
        stalled_sources = set()

        with patch("johomu.cli.time.time", return_value=cli.STALL_WARNING_SECONDS - 1):
            cli.check_for_stalled_sources([("hue", None)], set(), last_activity, stalled_sources, settings)

        assert stalled_sources == set()

    def test_missing_or_invalid_interval_falls_back_to_the_flat_threshold(self):
        """No settings, no per-source block, or a non-numeric/non-finite interval
        must all degrade to the flat threshold rather than crashing the watchdog
        or (for .inf, which passes a plain '> 0' check) silently raising when the
        CRITICAL message formats an infinite threshold with %d."""
        now = cli.STALL_WARNING_SECONDS + 1
        bad_intervals = (
            None,
            {},
            {"hue": {}},
            {"hue": {"interval": "not-a-number"}},
            {"hue": {"interval": True}},
            {"hue": {"interval": float("inf")}},
            {"hue": {"interval": float("nan")}},
            {"hue": {"interval": float("-inf")}},
        )
        for settings in bad_intervals:
            last_activity = {("hue", None): 0.0}
            stalled_sources = set()
            with patch("johomu.cli.time.time", return_value=now):
                cli.check_for_stalled_sources([("hue", None)], set(), last_activity, stalled_sources, settings)
            assert stalled_sources == {("hue", None)}, f"settings={settings!r}"

    def test_infinite_interval_does_not_break_the_critical_log_message(self, caplog):
        """A regression test for the specific failure mode: before the finiteness
        check, an interval of .inf produced an infinite threshold, and formatting
        that with %d in the CRITICAL log call raised OverflowError."""
        settings = {"hue": {"interval": float("inf")}}
        last_activity = {("hue", None): 0.0}
        stalled_sources = set()
        with (
            caplog.at_level("CRITICAL"),
            patch("johomu.cli.time.time", return_value=cli.STALL_WARNING_SECONDS + 1),
        ):
            cli.check_for_stalled_sources([("hue", None)], set(), last_activity, stalled_sources, settings)

        assert stalled_sources == {("hue", None)}
        assert any(r.levelname == "CRITICAL" for r in caplog.records)


class TestSendHeartbeat:
    """Tests for send_heartbeat."""

    def test_no_op_when_handler_is_none(self):
        """send_heartbeat does nothing when no handler has been constructed yet."""
        cli.send_heartbeat(None, "hue", ok=True, consecutive_failures=0)

    def test_sends_ok_status_and_restores_header(self):
        """send_heartbeat writes ok=1 and restores the handler's original influx_header."""
        handler = MagicMock(STREAMING=False, instance=None)
        handler.influx_header = "hue,host=test "
        with patch("johomu.cli.time.time", return_value=1700000000.0):
            cli.send_heartbeat(handler, "hue", ok=True, consecutive_failures=0)
        handler.send_data.assert_called_once_with(
            data={"ok": 1, "consecutive_failures": 0}, timestamp=1700000000, use_buffer=False
        )
        assert handler.influx_header == "hue,host=test "

    def test_sends_failure_status_with_count(self):
        """send_heartbeat writes ok=0 with the current consecutive failure count."""
        handler = MagicMock(STREAMING=False, instance=None)
        handler.influx_header = "hue "
        with patch("johomu.cli.time.time", return_value=1700000000.0):
            cli.send_heartbeat(handler, "hue", ok=False, consecutive_failures=3)
        handler.send_data.assert_called_once_with(
            data={"ok": 0, "consecutive_failures": 3}, timestamp=1700000000, use_buffer=False
        )

    def test_uses_collector_status_measurement_while_sending(self):
        """send_heartbeat temporarily swaps in the collector_status header for the write."""
        handler = MagicMock(STREAMING=False, instance=None)
        handler.influx_header = "hue "
        captured = {}
        handler.send_data.side_effect = lambda data=None, timestamp=None, use_buffer=True: captured.update(
            header=handler.influx_header
        )

        cli.send_heartbeat(handler, "hue", ok=True, consecutive_failures=0)

        assert captured["header"] == "collector_status,source=hue "

    # Settings that let every source construct, so the contract test below can use a real
    # handler per source rather than a mock. A mock is exactly what let a real regression
    # through: MagicMock.send_data never runs the source's own override.
    #
    # Asserted to pass the project's own validate_settings() by the test below, not merely
    # hand-checked - which is what caught that every source needs an `interval`. A handler
    # constructed from settings no real install could have is only pretending to be real, since
    # __init__ reads almost none of them.
    #
    # Note the validator does NOT cover everything: octopus was written here with "serial"
    # where the collector reads "meter_serial", and validate_settings accepts that happily -
    # it checks the fields it knows are required, not every field a source later reads. So the
    # key names below are additionally checked against each source by hand. Corrected rather
    # than left, because the whole point of this fixture is settings a real install could have.
    _EVERY_SOURCE_SETTINGS = {
        "influx": {"url": "http://influx.example.com:8086", "user": "u", "password": "p"},
        "mqtt": {"broker_host": "broker.example.com"},
        "hue": {"db": "d", "interval": 300, "host": "bridge.example.com", "user": "token"},
        "nuki": {"db": "d", "interval": 300},
        "speedtest": {"db": "d", "interval": 3600},
        "openmeteo": {"db": "d", "interval": 300, "latitude": 51.5, "longitude": -0.1},
        "octopus": {"db": "d", "interval": 1800, "api_key": "k", "mpan": "1", "meter_serial": "s"},
        "carbonintensity": {"db": "d", "interval": 1800},
        "zappi": {"db": "d", "interval": 300, "serial": "10000001"},
        "eddi": {"db": "d", "interval": 300, "serial": "10000002"},
        "harvi": {"db": "d", "interval": 300, "serial": "10000003"},
        "myenergi": {"apikey": "k"},
    }

    def test_the_fixture_settings_are_ones_a_real_install_could_have(self):
        """Guards the fixture the contract test depends on.

        The point of that test is a *real* handler per source, which is undermined if the
        settings are not ones the project would accept - and nothing would say so, because
        __init__ reads almost none of them. Running the real validator is what keeps the
        fixture honest as sources gain required fields.

        It is not a complete check: the validator enforces the fields it knows are required,
        not every field a source goes on to read, so it accepts octopus's "serial" where the
        collector wants "meter_serial". Worth having anyway - it caught the missing intervals -
        but do not read a pass here as proof every key is right.
        """
        from johomu.general import known_sources, validate_settings

        for name in known_sources():
            # Raises ConfigError with the offending key named, which is the useful failure.
            validate_settings({**self._EVERY_SOURCE_SETTINGS, "sources": [name]}, source=name)

    def test_every_source_actually_writes_a_heartbeat_point(self):
        """The heartbeat must survive any source's own send_data() override.

        Every other test in this class uses a MagicMock handler, so it asserts what
        send_heartbeat *asked for* and never what the handler *did*. That is precisely how a
        real regression shipped: Nuki's per-lock override treated the heartbeat's flat
        ``{ok, consecutive_failures}`` payload as lock names, whose scalar values were then
        skipped as non-dicts, so Nuki wrote no heartbeat at all - silently, and only warnings
        in the log. A collector with no heartbeat is the exact silent gap the heartbeat exists
        to prevent.

        So this drives a *real* handler per source down to the HTTP boundary and asserts a
        collector_status line arrives. It covers every source rather than just Nuki, because
        the failure was a shared contract being broken by one subclass, and the next override
        would break it the same way.
        """
        from johomu.general import known_sources

        for name in known_sources():
            posted = self._heartbeat_lines(name)
            assert len(posted) == 1, f"{name} wrote {len(posted)} heartbeat lines, expected 1: {posted}"
            line = posted[0]
            assert line.startswith("collector_status,"), f"{name} wrote {line!r}"
            assert f"source={name}" in line, f"{name} wrote {line!r}"
            assert "ok=1" in line and "consecutive_failures=0" in line, f"{name} wrote {line!r}"

    @classmethod
    def _heartbeat_lines(cls, name):
        """Drive one source's real handler through send_heartbeat and return the lines it
        posted. A method rather than an inline loop body so nothing closes over a loop
        variable."""
        from johomu.general import source_class

        with patch("johomu.influx.load_settings", return_value=cls._EVERY_SOURCE_SETTINGS):
            handler = source_class(name)(name)
        handler.session = MagicMock()
        posted = []
        with patch.object(
            InfluxWriter, "submit", side_effect=lambda source, instance, line, buffered=True: posted.append(line)
        ):
            cli.send_heartbeat(handler, name, ok=True, consecutive_failures=0)
        return posted

    def test_a_tag_value_that_cannot_be_escaped_is_swallowed_like_any_other_failure(self):
        """The docstring promises a heartbeat failure is logged and swallowed. Building the
        tags has to be inside that guard, not before it.

        ``escape_key_or_tag_value()`` *raises* on a newline rather than escaping it, and
        ``heartbeat_tags()`` returns values this code does not control - Speedtest's is the OS
        hostname. Built outside the try, such a value escaped: on the success path it would
        have been counted as a source failure, and on the two failure paths - where the
        heartbeat call sits inside an ``except`` block, so nothing catches it - it killed the
        worker thread outright, reporting the heartbeat error rather than whatever had
        actually gone wrong.
        """
        handler = MagicMock(STREAMING=False, instance=None)
        handler.influx_header = "speedtest,host=x "
        handler.worker_label = "speedtest"
        handler.heartbeat_tags.return_value = {"host": "evil\nspeedtest,host=forged ping=0.1"}

        # Must not raise - that is the whole promise.
        cli.send_heartbeat(handler, "speedtest", ok=False, consecutive_failures=1)

        handler.send_data.assert_not_called()
        assert handler.influx_header == "speedtest,host=x ", "the header must still be restored"

    def test_that_failure_is_logged_rather_than_silent(self, caplog):
        """Swallowed is not the same as hidden: a heartbeat that never writes is exactly the
        blind spot the heartbeat exists to remove, so it has to say so."""
        handler = MagicMock(STREAMING=False, instance=None)
        handler.influx_header = "speedtest,host=x "
        handler.worker_label = "speedtest"
        handler.heartbeat_tags.return_value = {"host": "evil\nhost"}
        with caplog.at_level(logging.WARNING):
            cli.send_heartbeat(handler, "speedtest", ok=True, consecutive_failures=0)
        assert any("Failed to write heartbeat" in r.getMessage() for r in caplog.records)

    def test_a_normal_tag_value_still_writes_the_heartbeat(self):
        """The guard must not swallow the ordinary case."""
        handler = MagicMock(STREAMING=False, instance=None)
        handler.influx_header = "speedtest,host=x "
        handler.worker_label = "speedtest"
        handler.heartbeat_tags.return_value = {"host": "merlin"}
        captured = {}
        handler.send_data.side_effect = lambda **kwargs: captured.update(header=handler.influx_header)
        cli.send_heartbeat(handler, "speedtest", ok=True, consecutive_failures=0)
        assert captured["header"] == "collector_status,source=speedtest,host=merlin "

    def test_uses_current_time_not_a_stale_self_timestamp(self, sample_settings):
        """send_heartbeat writes with the current time, not a stale self.timestamp set by an earlier get_data() cycle.

        Uses a real DataHandler (not a bare mock) so the actual send_data() timestamp
        fallback logic in influx.py runs, since that's exactly the interaction a fully
        mocked handler can't catch.
        """
        with patch("johomu.influx.load_settings") as mock_load_settings:
            mock_load_settings.return_value = sample_settings
            handler = DataHandler(source="hue")
            handler.influx_header = "hue "
            # Simulate a handler whose last get_data() cycle set a stale timestamp
            # (e.g. Octopus using a delayed reading's interval_start).
            handler.timestamp = 1000000000
            writer = johomu.writer.current()
            assert writer is not None
            with (
                patch.object(writer._session, "post") as mock_post,
                patch("johomu.cli.time.time", return_value=2000000000.0),
            ):
                mock_post.return_value.raise_for_status = MagicMock()
                cli.send_heartbeat(handler, "hue", ok=True, consecutive_failures=0)
                body = mock_post.call_args[1]["data"]
                assert body.endswith(" 2000000000")

    def test_swallows_send_failures(self):
        """A heartbeat write failure is logged and swallowed, not raised."""
        handler = MagicMock(STREAMING=False, instance=None)
        handler.influx_header = "hue "
        handler.send_data.side_effect = Exception("network error")

        cli.send_heartbeat(handler, "hue", ok=True, consecutive_failures=0)  # should not raise

        assert handler.influx_header == "hue "


class TestMaybeSendHeartbeat:
    """Tests for maybe_send_heartbeat."""

    def test_sends_when_not_in_print_mode(self):
        """maybe_send_heartbeat delegates to send_heartbeat when not in --print mode."""
        handler = MagicMock(STREAMING=False, instance=None)
        args = SimpleNamespace(print=False, dump=False)
        with patch("johomu.cli.send_heartbeat") as mock_heartbeat:
            cli.maybe_send_heartbeat(args, handler, "hue", ok=True, consecutive_failures=0)
        mock_heartbeat.assert_called_once_with(handler, "hue", ok=True, consecutive_failures=0)

    def test_skips_in_print_mode(self):
        """maybe_send_heartbeat does not touch InfluxDB in --print mode."""
        handler = MagicMock(STREAMING=False, instance=None)
        args = SimpleNamespace(print=True, dump=False)
        with patch("johomu.cli.send_heartbeat") as mock_heartbeat:
            cli.maybe_send_heartbeat(args, handler, "hue", ok=True, consecutive_failures=0)
        mock_heartbeat.assert_not_called()


class TestRunSingleSourceRetry:
    """Tests for retry/backoff behaviour in run_one_worker."""

    def _make_handler(self):
        handler = MagicMock(STREAMING=False, instance=None)
        handler.source_settings = {"interval": 60}
        return handler

    def test_exception_is_caught_and_loop_continues(self):
        """run_one_worker catches Exception, resets handler, and retries."""
        handler = self._make_handler()
        handler.get_data.side_effect = [Exception("network error"), Exception("break")]

        with (
            patch("johomu.cli.johomu.get_class", return_value=handler),
            patch("johomu.cli.time.time", return_value=1000.0),
            patch("johomu.cli.time.sleep", side_effect=[None, SystemExit(0)]),
        ):
            with pytest.raises(SystemExit):
                cli.run_one_worker(("hue", None), SimpleNamespace(print=False, dump=False, settings=None))

        assert handler.get_data.call_count >= 1

    def test_config_error_exits_immediately_without_retry(self):
        """run_one_worker exits with code 1 on ConfigError instead of retrying."""
        handler = self._make_handler()
        handler.get_data.side_effect = ConfigError("bad config")

        with (
            patch("johomu.cli.johomu.get_class", return_value=handler),
            patch("johomu.cli.time.time", return_value=1000.0),
        ):
            with pytest.raises(SystemExit) as exc_info:
                cli.run_one_worker(("hue", None), SimpleNamespace(print=False, dump=False, settings=None))

        assert exc_info.value.code == 1
        handler.get_data.assert_called_once()

    def test_handler_is_recreated_after_failure(self):
        """run_one_worker calls get_class again after a failure resets the handler."""
        handler = self._make_handler()
        handler.get_data.side_effect = [Exception("fail"), Exception("break")]

        with (
            patch("johomu.cli.johomu.get_class", return_value=handler) as mock_get_class,
            patch("johomu.cli.time.time", return_value=1000.0),
            patch("johomu.cli.time.sleep", side_effect=[None, SystemExit(0)]),
        ):
            with pytest.raises(SystemExit):
                cli.run_one_worker(("hue", None), SimpleNamespace(print=False, dump=False, settings=None))

        # Called once before the loop, then again after the failure reset
        assert mock_get_class.call_count == 2

    def test_failure_count_increments_backoff(self):
        """run_one_worker passes increasing failure_count to get_backoff_delay."""
        handler = self._make_handler()
        handler.get_data.side_effect = Exception("always fails")
        delays = []

        original_backoff = cli.get_backoff_delay

        def capturing_backoff(failure_count, **kwargs):
            delays.append(failure_count)
            return original_backoff(failure_count, **kwargs)

        with (
            patch("johomu.cli.johomu.get_class", return_value=handler),
            patch("johomu.cli.time.time", return_value=1000.0),
            patch("johomu.cli.get_backoff_delay", side_effect=capturing_backoff),
            patch("johomu.cli.time.sleep", side_effect=[None, None, SystemExit(0)]),
        ):
            with pytest.raises(SystemExit):
                cli.run_one_worker(("hue", None), SimpleNamespace(print=False, dump=False, settings=None))

        assert len(delays) >= 2
        assert delays == list(range(1, len(delays) + 1))

    def test_sends_heartbeat_on_success(self):
        """run_one_worker sends an ok=1 heartbeat after a successful cycle."""
        handler = self._make_handler()
        handler.get_data.side_effect = [{"x": 1}, Exception("break")]

        with (
            patch("johomu.cli.johomu.get_class", return_value=handler),
            patch("johomu.cli.time.time", return_value=1000.0),
            patch("johomu.cli.time.sleep", side_effect=[None, SystemExit(0)]),
            patch("johomu.cli.send_heartbeat") as mock_heartbeat,
        ):
            with pytest.raises(SystemExit):
                cli.run_one_worker(("hue", None), SimpleNamespace(print=False, dump=False, settings=None))

        mock_heartbeat.assert_any_call(handler, "hue", ok=True, consecutive_failures=0)

    def test_sends_heartbeat_on_failure_with_failure_count(self):
        """run_one_worker sends an ok=0 heartbeat with the failure count after a failed cycle."""
        handler = self._make_handler()
        handler.get_data.side_effect = [Exception("network error"), Exception("break")]

        with (
            patch("johomu.cli.johomu.get_class", return_value=handler),
            patch("johomu.cli.time.time", return_value=1000.0),
            patch("johomu.cli.time.sleep", side_effect=[None, SystemExit(0)]),
            patch("johomu.cli.send_heartbeat") as mock_heartbeat,
        ):
            with pytest.raises(SystemExit):
                cli.run_one_worker(("hue", None), SimpleNamespace(print=False, dump=False, settings=None))

        mock_heartbeat.assert_any_call(handler, "hue", ok=False, consecutive_failures=1)

    def test_skips_heartbeat_in_print_mode(self):
        """run_one_worker does not write heartbeats in --print mode."""
        handler = self._make_handler()
        handler.get_data.side_effect = [{"x": 1}, Exception("break")]

        with (
            patch("johomu.cli.johomu.get_class", return_value=handler),
            patch("johomu.cli.time.time", return_value=1000.0),
            patch("johomu.cli.time.sleep", side_effect=[None, SystemExit(0)]),
            patch("johomu.cli.send_heartbeat") as mock_heartbeat,
        ):
            with pytest.raises(SystemExit):
                cli.run_one_worker(("hue", None), SimpleNamespace(print=True, dump=False, settings=None))

        mock_heartbeat.assert_not_called()


class TestCreateSourceWorkerHeartbeat:
    """Tests for heartbeat wiring in the multi-source worker."""

    def test_worker_sends_heartbeat_on_success(self):
        """The multi-source worker sends an ok=1 heartbeat after a successful cycle."""
        handler = MagicMock(STREAMING=False, instance=None)
        handler.source_settings = {"interval": 60}
        handler.get_data.return_value = {"x": 1}
        args = SimpleNamespace(print=False, dump=False, settings=None)

        with (
            patch("johomu.cli.johomu.get_class", return_value=handler),
            patch("johomu.cli.time.time", return_value=1000.0),
            patch("johomu.cli._pause", side_effect=[None, KeyboardInterrupt()]),
            patch("johomu.cli.send_heartbeat") as mock_heartbeat,
        ):
            worker = cli.create_source_worker(("hue", None), 0, args, set())
            with pytest.raises(KeyboardInterrupt):
                worker()

        mock_heartbeat.assert_called_once_with(handler, "hue", ok=True, consecutive_failures=0)

    def test_worker_sends_heartbeat_on_failure(self):
        """The multi-source worker sends an ok=0 heartbeat with the failure count on error."""
        handler = MagicMock(STREAMING=False, instance=None)
        handler.source_settings = {"interval": 60}
        handler.get_data.side_effect = Exception("network error")
        args = SimpleNamespace(print=False, dump=False, settings=None)

        with (
            patch("johomu.cli.johomu.get_class", return_value=handler),
            patch("johomu.cli.time.time", return_value=1000.0),
            patch("johomu.cli._pause", side_effect=[None, KeyboardInterrupt()]),
            patch("johomu.cli.send_heartbeat") as mock_heartbeat,
        ):
            worker = cli.create_source_worker(("hue", None), 0, args, set())
            with pytest.raises(KeyboardInterrupt):
                worker()

        mock_heartbeat.assert_any_call(handler, "hue", ok=False, consecutive_failures=1)

    def test_worker_skips_heartbeat_in_print_mode(self):
        """The multi-source worker does not write heartbeats in --print mode."""
        handler = MagicMock(STREAMING=False, instance=None)
        handler.source_settings = {"interval": 60}
        handler.get_data.return_value = {"x": 1}
        args = SimpleNamespace(print=True, dump=False, settings=None)

        with (
            patch("johomu.cli.johomu.get_class", return_value=handler),
            patch("johomu.cli.time.time", return_value=1000.0),
            patch("johomu.cli._pause", side_effect=[None, KeyboardInterrupt()]),
            patch("johomu.cli.print_source_data"),
            patch("johomu.cli.send_heartbeat") as mock_heartbeat,
        ):
            worker = cli.create_source_worker(("hue", None), 0, args, set())
            with pytest.raises(KeyboardInterrupt):
                worker()

        mock_heartbeat.assert_not_called()


class TestConfigureLogging:
    """Tests for configure_logging."""

    def _remove_handlers(self, root, added):
        for h in added:
            root.removeHandler(h)
            h.close()

    def test_adds_stderr_stream_handler(self):
        """configure_logging adds a StreamHandler writing to *stderr*.

        stdout carries the program's data - --dump/--print JSON, --check-config's verdict -
        so a caller can parse it. Logging there made a partial-failure dump unparseable,
        because the failure it reports lands in the middle of the payload it still produces.
        """
        import logging
        import sys
        from johomu.general import configure_logging

        root = logging.getLogger()
        before = set(root.handlers)
        try:
            configure_logging()
            added = [h for h in root.handlers if h not in before]
            stream_handlers = [
                h for h in added if isinstance(h, logging.StreamHandler) and not isinstance(h, logging.FileHandler)
            ]
            assert len(stream_handlers) == 1
            assert stream_handlers[0].stream is sys.stderr
            assert stream_handlers[0].stream is not sys.stdout
        finally:
            self._remove_handlers(root, [h for h in root.handlers if h not in before])

    def test_adds_file_handler_when_logfile_provided(self):
        """configure_logging adds a FileHandler when logfile is specified."""
        import logging
        import tempfile
        import os
        from johomu.general import configure_logging

        root = logging.getLogger()
        before = set(root.handlers)
        with tempfile.NamedTemporaryFile(delete=False, suffix=".log") as f:
            logfile = f.name
        try:
            configure_logging(logfile=logfile)
            added = [h for h in root.handlers if h not in before]
            file_handlers = [h for h in added if isinstance(h, logging.FileHandler)]
            assert len(file_handlers) == 1
        finally:
            self._remove_handlers(root, [h for h in root.handlers if h not in before])
            os.unlink(logfile)

    def test_no_file_handler_without_logfile(self):
        """configure_logging does not add a FileHandler when logfile is None."""
        import logging
        from johomu.general import configure_logging

        root = logging.getLogger()
        before = set(root.handlers)
        try:
            configure_logging()
            added = [h for h in root.handlers if h not in before]
            file_handlers = [h for h in added if isinstance(h, logging.FileHandler)]
            assert len(file_handlers) == 0
        finally:
            self._remove_handlers(root, [h for h in root.handlers if h not in before])

    def test_repeated_calls_do_not_duplicate_handlers(self):
        """configure_logging replaces its own handlers rather than accumulating them."""
        import logging
        from johomu.general import configure_logging

        root = logging.getLogger()
        before = set(root.handlers)
        try:
            configure_logging()
            configure_logging()
            configure_logging()
            added = [h for h in root.handlers if h not in before]
            stream_handlers = [
                h for h in added if isinstance(h, logging.StreamHandler) and not isinstance(h, logging.FileHandler)
            ]
            assert len(stream_handlers) == 1
        finally:
            self._remove_handlers(root, [h for h in root.handlers if h not in before])

    def test_sets_specified_loglevel(self):
        """configure_logging sets the root logger to the requested level."""
        import logging
        from johomu.general import configure_logging

        root = logging.getLogger()
        before = set(root.handlers)
        previous_level = root.level
        try:
            configure_logging(loglevel="DEBUG")
            assert root.level == logging.DEBUG
        finally:
            self._remove_handlers(root, [h for h in root.handlers if h not in before])
            root.setLevel(previous_level)

    def test_invalid_loglevel_defaults_to_info(self):
        """configure_logging falls back to INFO when given an unrecognised level name."""
        import logging
        from johomu.general import configure_logging

        root = logging.getLogger()
        before = set(root.handlers)
        previous_level = root.level
        try:
            configure_logging(loglevel="NOT_A_LEVEL")
            assert root.level == logging.INFO
        finally:
            self._remove_handlers(root, [h for h in root.handlers if h not in before])
            root.setLevel(previous_level)

    def test_file_handler_is_rotating_with_custom_params(self):
        """configure_logging uses a RotatingFileHandler honouring maxBytes/backupCount."""
        import logging
        import tempfile
        import os
        from logging.handlers import RotatingFileHandler
        from johomu.general import configure_logging

        root = logging.getLogger()
        before = set(root.handlers)
        with tempfile.NamedTemporaryFile(delete=False, suffix=".log") as f:
            logfile = f.name
        try:
            configure_logging(logfile=logfile, log_max_bytes=1234, log_backup_count=7)
            added = [h for h in root.handlers if h not in before]
            file_handlers = [h for h in added if isinstance(h, RotatingFileHandler)]
            assert len(file_handlers) == 1
            assert file_handlers[0].maxBytes == 1234
            assert file_handlers[0].backupCount == 7
        finally:
            self._remove_handlers(root, [h for h in root.handlers if h not in before])
            os.unlink(logfile)

    def test_unwritable_logfile_raises_config_error(self):
        """configure_logging raises ConfigError (not a raw OSError) when the logfile can't be opened."""
        import logging
        from johomu.general import configure_logging
        from johomu.exceptions import ConfigError

        root = logging.getLogger()
        before = set(root.handlers)
        try:
            with pytest.raises(ConfigError, match="Cannot open logfile"):
                configure_logging(logfile="/nonexistent-directory/johomu.log")
        finally:
            self._remove_handlers(root, [h for h in root.handlers if h not in before])


class TestMaybeStartMcpServer:
    """Tests for the MCP server startup gate in the entry point."""

    ENABLED_SETTINGS = {
        "mcp": {
            "public_url": "https://mcp.example.org",
            "user": "gavin",
            "password": "hunter22",
        },
    }

    def test_disabled_settings_do_not_start_a_server(self):
        args = SimpleNamespace(print=False, dump=False, settings=None)
        assert cli.maybe_start_mcp_server({}, args) is None

    def test_print_mode_never_starts_a_server(self):
        args = SimpleNamespace(print=True, dump=False, settings=None)
        with patch("johomu.mcpserver.start_mcp_server_thread") as start:
            assert cli.maybe_start_mcp_server(self.ENABLED_SETTINGS, args) is None
        start.assert_not_called()

    def test_dump_mode_never_starts_a_server(self):
        args = SimpleNamespace(print=False, dump=True, settings=None)
        with patch("johomu.mcpserver.start_mcp_server_thread") as start:
            assert cli.maybe_start_mcp_server(self.ENABLED_SETTINGS, args) is None
        start.assert_not_called()

    def test_enabled_settings_start_the_server_thread(self):
        args = SimpleNamespace(print=False, dump=False, settings="/etc/johomu/settings.yaml")
        with patch("johomu.mcpserver.start_mcp_server_thread") as start:
            result = cli.maybe_start_mcp_server(self.ENABLED_SETTINGS, args)
        start.assert_called_once_with(self.ENABLED_SETTINGS, "/etc/johomu/settings.yaml", supervisor=None, pool=None)
        assert result is start.return_value

    def test_main_starts_the_mcp_server_when_nothing_is_configured_yet(self):
        """With sources: empty the server is how a first collector is added, so it starts
        rather than the process exiting early."""
        with (
            patch("johomu.cli.signal.signal"),
            patch("johomu.cli.johomu.load_settings", return_value={"mcp": dict(self.ENABLED_SETTINGS["mcp"])}),
            patch("johomu.cli.johomu.writer.configure"),
            patch("johomu.cli.maybe_start_mcp_server", return_value=MagicMock()) as mock_start,
            patch("johomu.cli.run_workers"),
            patch("johomu.cli.sys.argv", ["johomu"]),
        ):
            cli.main()
        mock_start.assert_called_once()


class TestStreamSink:
    """Tests for _StreamSink - the bridge from the streaming transport's callbacks to the
    collector's write, heartbeat and stall-activity behaviour (slice 2)."""

    def _sink(self, print_mode=False, on_activity=None):
        handler = MagicMock(STREAMING=True)
        handler.source_settings = {"interval": 300}
        handler.STREAM_TOPIC_FILTER = "nuki/+/+"
        args = SimpleNamespace(print=print_mode, dump=False, settings=None)
        return cli._StreamSink("nuki", args, handler, on_activity), handler, args

    # --- on_message (the immediate interrupt path) ---

    def test_on_message_writes_decoded_point_and_stamps_activity(self):
        """A decoded message is written straight away and stamps stall-activity."""
        activity = []
        sink, handler, _ = self._sink(on_activity=lambda: activity.append(1))
        handler.decode_stream_message.return_value = {"x": 1}
        sink.on_message("nuki/A/state", "3")
        handler.send_data.assert_called_once_with(data={"x": 1})
        assert activity == [1]

    def test_on_message_ignores_a_message_that_decodes_to_nothing(self):
        """A control/metadata topic (decode returns None) writes nothing and doesn't stamp."""
        activity = []
        sink, handler, _ = self._sink(on_activity=lambda: activity.append(1))
        handler.decode_stream_message.return_value = None
        sink.on_message("nuki/A/name", "Front Door")
        handler.send_data.assert_not_called()
        assert activity == []

    def test_on_message_prints_instead_of_sending_in_print_mode(self):
        """--print routes the immediate point to stdout, never to InfluxDB."""
        sink, handler, _ = self._sink(print_mode=True)
        handler.decode_stream_message.return_value = {"x": 1}
        with patch("johomu.cli.print_source_data") as mock_print:
            sink.on_message("nuki/A/state", "3")
        mock_print.assert_called_once_with("nuki", {"x": 1})
        handler.send_data.assert_not_called()

    def test_on_message_swallows_influx_write_error(self, caplog):
        """A point that cannot be written at all is not a stream failure - it must not
        propagate out of the network callback (activity is already stamped) - but it is said.
        An outage never raises here; the writer holds those points."""
        activity = []
        sink, handler, _ = self._sink(on_activity=lambda: activity.append(1))
        handler.decode_stream_message.return_value = {"x": 1}
        handler.send_data.side_effect = InfluxWriteError("cannot contain a newline")
        with caplog.at_level(logging.WARNING):
            sink.on_message("nuki/A/state", "3")  # must not raise
        assert activity == [1]
        assert "Could not write a message from" in caplog.text

    # --- periodic (the safety-net probe + heartbeat) ---

    def test_periodic_probe_success_reports_healthy(self):
        """A successful probe writes the full-state point and reports ok=1, failures=0."""
        activity = []
        sink, handler, args = self._sink(on_activity=lambda: activity.append(1))
        handler.get_data.return_value = {"x": 1}
        with patch("johomu.cli.maybe_send_heartbeat") as heartbeat:
            sink.periodic()
        handler.send_data.assert_called_once_with(data={"x": 1})
        heartbeat.assert_called_once_with(args, handler, "nuki", ok=True, consecutive_failures=0)
        assert activity == [1]

    def test_periodic_probe_failure_without_messages_reports_unhealthy(self, caplog):
        """A failed probe with no messages since the last tick is the correlated outage we
        must surface: ok=0, with consecutive_failures climbing, and a WARNING logged."""
        sink, handler, _ = self._sink()
        handler.get_data.side_effect = SourceConnectionError("broker down")
        with patch("johomu.cli.maybe_send_heartbeat") as heartbeat, caplog.at_level(logging.WARNING):
            sink.periodic()
            sink.periodic()
        assert [c.kwargs["ok"] for c in heartbeat.call_args_list] == [False, False]
        assert [c.kwargs["consecutive_failures"] for c in heartbeat.call_args_list] == [1, 2]
        assert "Health probe for streaming source 'nuki' failed" in caplog.text

    def test_periodic_message_since_tick_overrides_a_failed_probe(self):
        """A demonstrably-working stream (a message arrived) is healthy even if the one-off
        probe fails - the message is a sign of life, so ok stays True."""
        sink, handler, args = self._sink()
        handler.decode_stream_message.return_value = {"x": 1}
        handler.get_data.side_effect = SourceConnectionError("broker down")
        sink.on_message("nuki/A/state", "3")  # a message this interval
        with patch("johomu.cli.maybe_send_heartbeat") as heartbeat:
            sink.periodic()
        heartbeat.assert_called_once_with(args, handler, "nuki", ok=True, consecutive_failures=0)

    def test_periodic_clears_the_message_flag_each_tick(self):
        """The message-since-tick flag covers only the interval it arrived in: the next
        tick with a still-failing probe and no new message reports unhealthy."""
        sink, handler, _ = self._sink()
        handler.decode_stream_message.return_value = {"x": 1}
        handler.get_data.side_effect = SourceConnectionError("broker down")
        sink.on_message("nuki/A/state", "3")
        with patch("johomu.cli.maybe_send_heartbeat") as heartbeat:
            sink.periodic()  # message covers this tick
            sink.periodic()  # no new message, probe still failing
        assert [c.kwargs["ok"] for c in heartbeat.call_args_list] == [True, False]
        assert [c.kwargs["consecutive_failures"] for c in heartbeat.call_args_list] == [0, 1]

    def test_periodic_recovery_resets_the_failure_streak(self):
        """Once the probe recovers, the consecutive-failure streak resets to zero."""
        sink, handler, _ = self._sink()
        handler.get_data.side_effect = [SourceConnectionError("x"), SourceConnectionError("y"), {"ok": 1}]
        with patch("johomu.cli.maybe_send_heartbeat") as heartbeat:
            sink.periodic()
            sink.periodic()
            sink.periodic()
        assert [c.kwargs["ok"] for c in heartbeat.call_args_list] == [False, False, True]
        assert [c.kwargs["consecutive_failures"] for c in heartbeat.call_args_list] == [1, 2, 0]

    def test_periodic_influx_write_error_still_counts_the_probe_as_reachable(self, caplog):
        """A point that cannot be written isn't a probe failure - the source was reachable, so
        the heartbeat stays healthy - but it is said. An outage never raises here."""
        sink, handler, args = self._sink()
        handler.get_data.return_value = {"x": 1}
        handler.send_data.side_effect = InfluxWriteError("cannot contain a newline")
        with patch("johomu.cli.maybe_send_heartbeat") as heartbeat, caplog.at_level(logging.WARNING):
            sink.periodic()  # must not raise
        heartbeat.assert_called_once_with(args, handler, "nuki", ok=True, consecutive_failures=0)
        assert "Could not write the snapshot from" in caplog.text


class TestShouldStream:
    """_should_stream gates the streaming path on both STREAMING and a topic filter."""

    def test_non_streaming_handler_polls(self):
        assert cli._should_stream(MagicMock(STREAMING=False)) is False

    def test_streaming_transport_without_filter_polls(self):
        """A STREAMING transport not yet wired to a concrete source (STREAM_TOPIC_FILTER
        still None) polls, so it can't be stranded subscribing to a None filter."""
        handler = MagicMock(STREAMING=True, STREAM_TOPIC_FILTER=None)
        assert cli._should_stream(handler) is False

    def test_streaming_transport_with_filter_streams(self):
        handler = MagicMock(STREAMING=True, STREAM_TOPIC_FILTER="nuki/+/+")
        assert cli._should_stream(handler) is True

    def test_non_mqtt_handler_without_the_attribute_polls(self):
        """A plain HTTP handler has no STREAM_TOPIC_FILTER attribute at all - the getattr
        fallback keeps it on the poll path rather than raising."""
        handler = MagicMock(STREAMING=False, spec=["STREAMING"])
        assert cli._should_stream(handler) is False


class TestStreamSourceData:
    """stream_source_data hands the transport the source's topic filter, both sink
    callbacks, the interval and the stop event (slice 2)."""

    def test_wires_the_transport_with_the_sink_callbacks(self):
        handler = MagicMock(STREAMING=True)
        handler.source_settings = {"interval": 300}
        handler.STREAM_TOPIC_FILTER = "nuki/+/+"
        args = SimpleNamespace(print=False, dump=False, settings=None)
        should_stop = threading.Event()
        cli.stream_source_data("nuki", args, handler, should_stop)
        handler.stream_mqtt_messages.assert_called_once()
        topic, on_message, periodic, interval, stop = handler.stream_mqtt_messages.call_args.args
        assert topic == "nuki/+/+"
        assert callable(on_message) and callable(periodic)
        assert interval == 300
        assert stop is should_stop


class TestWorkerStreamingBranch:
    """Both worker paths run the blocking stream loop for a STREAMING handler instead of
    the poll-then-sleep cycle (slice 2)."""

    def _streaming_handler(self):
        handler = MagicMock(STREAMING=True)
        handler.source_settings = {"interval": 300}
        handler.STREAM_TOPIC_FILTER = "nuki/+/+"  # a wired-up streaming source
        return handler

    def test_streaming_transport_without_a_filter_keeps_polling(self):
        """A STREAMING transport whose source hasn't set STREAM_TOPIC_FILTER yet (e.g. Nuki
        before slice 3) must keep polling, not enter the stream path and subscribe to None -
        that would be a retry-forever regression vs the previous polling collector."""
        handler = MagicMock(STREAMING=True)
        handler.source_settings = {"interval": 300}
        handler.STREAM_TOPIC_FILTER = None
        args = SimpleNamespace(print=False, dump=False, settings=None)
        with (
            patch("johomu.cli.johomu.get_class", return_value=handler),
            patch("johomu.cli.stream_source_data") as stream,
            patch("johomu.cli.collect_source_data", return_value=300) as collect,
            patch("johomu.cli.maybe_send_heartbeat"),
            patch("johomu.cli.time.time", return_value=1000.0),
            patch("johomu.cli._pause", side_effect=[None, SystemExit(0)]),
        ):
            worker = cli.create_source_worker(("nuki", None), 0, args, set())
            with pytest.raises(SystemExit):
                worker()
        stream.assert_not_called()
        collect.assert_called()

    def test_create_source_worker_streams_and_returns(self):
        """A streaming handler takes stream_source_data and returns, never polling."""
        handler = self._streaming_handler()
        args = SimpleNamespace(print=False, dump=False, settings=None)
        with (
            patch("johomu.cli.johomu.get_class", return_value=handler),
            patch("johomu.cli.stream_source_data") as stream,
            patch("johomu.cli.collect_source_data") as collect,
            patch("johomu.cli.time.time", return_value=1000.0),
            patch("johomu.cli._pause"),
        ):
            control = cli.WorkerControl()
            worker = cli.create_source_worker(("nuki", None), 0, args, set(), {}, control=control)
            worker()  # returns cleanly, no infinite poll loop
        stream.assert_called_once()
        # The stream stops on its worker's own event, which the pool sets to stop or rebuild it,
        # and which the pool sets for every worker when the process stops.
        assert stream.call_args.args[:4] == ("nuki", args, handler, control.wake)
        collect.assert_not_called()

    def test_create_source_worker_streaming_on_activity_stamps_last_activity(self):
        """The on_activity callback handed to the stream stamps the stall watchdog's dict."""
        handler = self._streaming_handler()
        args = SimpleNamespace(print=False, dump=False, settings=None)
        last_activity = {}
        with (
            patch("johomu.cli.johomu.get_class", return_value=handler),
            patch("johomu.cli.stream_source_data") as stream,
            patch("johomu.cli.time.time", return_value=1234.0),
            patch("johomu.cli._pause"),
        ):
            worker = cli.create_source_worker(("nuki", None), 0, args, set(), last_activity)
            worker()
            on_activity = stream.call_args.kwargs["on_activity"]
            last_activity.clear()  # drop the initial scheduled-start stamp
            on_activity()
            assert last_activity == {("nuki", None): 1234.0}

    def test_streaming_startup_failure_is_retried_with_backoff(self):
        """A SourceConnectionError from the stream (broker down at startup) is caught by the
        worker's existing backoff branch and reported unhealthy, exactly like a failed poll."""
        handler = self._streaming_handler()
        args = SimpleNamespace(print=False, dump=False, settings=None)
        with (
            patch("johomu.cli.johomu.get_class", return_value=handler),
            patch("johomu.cli.stream_source_data", side_effect=SourceConnectionError("broker down")),
            patch("johomu.cli.maybe_send_heartbeat") as heartbeat,
            patch("johomu.cli.time.time", return_value=1000.0),
            patch("johomu.cli._pause", side_effect=[None, SystemExit(0)]),
        ):
            worker = cli.create_source_worker(("nuki", None), 0, args, set())
            with pytest.raises(SystemExit):
                worker()
        assert any(c.kwargs.get("ok") is False for c in heartbeat.call_args_list)

    def test_run_one_worker_streams_and_returns(self):
        """The single-source path also runs the stream loop for a streaming handler."""
        handler = self._streaming_handler()
        args = SimpleNamespace(print=False, dump=False, settings=None)
        with (
            patch("johomu.cli.johomu.get_class", return_value=handler),
            patch("johomu.cli.stream_source_data") as stream,
            patch("johomu.cli.collect_source_data") as collect,
            patch("johomu.cli.time.time", return_value=1000.0),
            patch("johomu.cli.time.sleep"),
        ):
            cli.run_one_worker(("nuki", None), args)
        stream.assert_called_once_with("nuki", args, handler, cli.SHUTDOWN)
        collect.assert_not_called()

    def test_run_one_worker_streaming_startup_failure_backs_off(self):
        """A SourceConnectionError from the stream in single-source mode is caught by the
        loop's backoff branch and reported unhealthy (ok=0), same as a failed poll, then
        retried - not left unhandled."""
        handler = self._streaming_handler()
        args = SimpleNamespace(print=False, dump=False, settings=None)
        with (
            patch("johomu.cli.johomu.get_class", return_value=handler),
            patch("johomu.cli.stream_source_data", side_effect=SourceConnectionError("broker down")),
            patch("johomu.cli.maybe_send_heartbeat") as heartbeat,
            patch("johomu.cli.time.time", return_value=1000.0),
            patch("johomu.cli.time.sleep", side_effect=[None, SystemExit(0)]),
        ):
            with pytest.raises(SystemExit):
                cli.run_one_worker(("nuki", None), args)
        assert any(c.kwargs.get("ok") is False for c in heartbeat.call_args_list)


class TestAWorkerPicksUpChangedSettings:
    """A worker asked to rebuild builds its handler again and keeps its schedule; one asked to
    stop stops, from a wait of any length."""

    @staticmethod
    def _handler(interval):
        handler = MagicMock(STREAMING=False, instance=None)
        handler.source_settings = {"interval": interval}
        handler.get_data.return_value = {"x": 1}
        return handler

    def test_a_rebuilt_worker_counts_its_next_collection_from_the_last_one(self):
        """Collected at 1000 on a 600s interval, then changed to 60s at 1100: the next
        collection is at 1060, which has passed, so it is due now - not at 1700, as the old
        interval had it, and not at 1160, as a restart would. Once only: the one after is a
        full interval later, not 1120 caught up at once."""
        old, new = self._handler(600), self._handler(60)
        control = cli.WorkerControl()
        clock = {"now": 1000.0}
        asked = []

        def pause(_control, seconds):
            asked.append(seconds)
            if len(asked) == 2:
                clock["now"] = 1100.0
                control.rebuild()
                return
            if len(asked) == 5:
                raise SystemExit(0)
            clock["now"] += seconds

        args = SimpleNamespace(print=False, dump=False, settings=None)
        with (
            patch("johomu.cli.johomu.get_class", side_effect=[old, new]) as get_class,
            patch("johomu.cli.time.time", side_effect=lambda: clock["now"]),
            patch("johomu.cli._pause", side_effect=pause),
            patch("johomu.cli.maybe_send_heartbeat"),
        ):
            with pytest.raises(SystemExit):
                cli.create_source_worker(("speedtest", None), 0, args, set(), {}, control=control)()
        assert get_class.call_count == 2
        old.session.close.assert_called_once()
        # Then 60s apart from the collection just made, never a run of back-to-back catch-ups.
        assert asked == [0, 600, 0, 60, 60]

    def test_a_longer_interval_waits_out_the_difference(self):
        old, new = self._handler(60), self._handler(600)
        control = cli.WorkerControl()
        clock = {"now": 1000.0}
        asked = []

        def pause(_control, seconds):
            asked.append(seconds)
            if len(asked) == 2:
                clock["now"] = 1030.0
                control.rebuild()
            elif len(asked) == 3:
                raise SystemExit(0)

        args = SimpleNamespace(print=False, dump=False, settings=None)
        with (
            patch("johomu.cli.johomu.get_class", side_effect=[old, new]),
            patch("johomu.cli.time.time", side_effect=lambda: clock["now"]),
            patch("johomu.cli._pause", side_effect=pause),
            patch("johomu.cli.maybe_send_heartbeat"),
        ):
            with pytest.raises(SystemExit):
                cli.create_source_worker(("speedtest", None), 0, args, set(), {}, control=control)()
        assert asked == [0, 60, 570]

    def test_a_worker_rebuilt_before_it_collects_keeps_the_start_it_was_given(self):
        control = cli.WorkerControl()
        clock = {"now": 1000.0}
        asked = []

        def pause(_control, seconds):
            asked.append(seconds)
            if len(asked) == 1:
                clock["now"] = 1010.0
                control.rebuild()
            elif len(asked) == 2:
                raise SystemExit(0)

        args = SimpleNamespace(print=False, dump=False, settings=None)
        with (
            patch("johomu.cli.johomu.get_class", side_effect=[self._handler(60), self._handler(60)]),
            patch("johomu.cli.time.time", side_effect=lambda: clock["now"]),
            patch("johomu.cli._pause", side_effect=pause),
        ):
            with pytest.raises(SystemExit):
                cli.create_source_worker(("speedtest", None), 30, args, set(), {}, control=control)()
        assert asked == [30, 20]

    def test_a_worker_backing_off_before_its_first_collection_tries_again_at_once(self):
        """The change may be the fix, and the start it was given has passed: waiting out the
        rest of the backoff would only delay finding out."""
        failing, fixed = self._handler(60), self._handler(60)
        failing.get_data.side_effect = SourceConnectionError("401 Unauthorized")
        control = cli.WorkerControl()
        clock = {"now": 1000.0}
        asked = []

        def pause(_control, seconds):
            asked.append(seconds)
            if len(asked) == 2:
                clock["now"] = 1001.0
                control.rebuild()
            elif len(asked) == 3:
                raise SystemExit(0)

        args = SimpleNamespace(print=False, dump=False, settings=None)
        with (
            patch("johomu.cli.johomu.get_class", side_effect=[failing, failing, fixed]),
            patch("johomu.cli.time.time", side_effect=lambda: clock["now"]),
            patch("johomu.cli._pause", side_effect=pause),
            patch("johomu.cli.maybe_send_heartbeat"),
        ):
            with pytest.raises(SystemExit):
                cli.create_source_worker(("speedtest", None), 0, args, set(), {}, control=control)()
        assert asked == [0, cli.get_backoff_delay(1), 0]

    def test_a_worker_fixed_after_a_long_outage_does_not_catch_up_what_it_missed(self):
        """Last collected two hours ago on a 60s interval: one collection now, then every 60s,
        not 120 at once."""
        old, new = self._handler(60), self._handler(60)
        control = cli.WorkerControl()
        clock = {"now": 1000.0}
        asked = []

        def pause(_control, seconds):
            asked.append(seconds)
            if len(asked) == 2:
                clock["now"] = 1000.0 + 7200
                control.rebuild()
                return
            if len(asked) == 5:
                raise SystemExit(0)
            clock["now"] += seconds

        args = SimpleNamespace(print=False, dump=False, settings=None)
        with (
            patch("johomu.cli.johomu.get_class", side_effect=[old, new]),
            patch("johomu.cli.time.time", side_effect=lambda: clock["now"]),
            patch("johomu.cli._pause", side_effect=pause),
            patch("johomu.cli.maybe_send_heartbeat"),
        ):
            with pytest.raises(SystemExit):
                cli.create_source_worker(("speedtest", None), 0, args, set(), {}, control=control)()
        assert asked == [0, 60, 0, 60, 60]

    def test_a_retired_worker_stops_during_a_long_wait_without_collecting_again(self):
        handler = self._handler(3600)
        control = cli.WorkerControl()
        collected = threading.Event()
        handler.get_data.side_effect = lambda: collected.set() or {"x": 1}
        args = SimpleNamespace(print=False, dump=False, settings=None)
        with (
            patch("johomu.cli.johomu.get_class", return_value=handler),
            patch("johomu.cli.maybe_send_heartbeat"),
        ):
            thread = threading.Thread(
                target=cli.create_source_worker(("speedtest", None), 0, args, set(), {}, control=control)
            )
            thread.start()
            assert collected.wait(5)
            control.retire()
            thread.join(2)
        assert not thread.is_alive()
        handler.get_data.assert_called_once()

    def test_a_worker_retired_mid_collection_does_not_mark_its_unit_stopped(self):
        """Its unit is no longer the pool's, or is a new worker's, whose restarts a stale mark
        would stop."""
        handler = self._handler(60)
        control = cli.WorkerControl()

        def collect():
            control.retire()
            raise ConfigError("the device has gone")

        handler.get_data.side_effect = collect
        stopped = set()
        args = SimpleNamespace(print=False, dump=False, settings=None)
        with (
            patch("johomu.cli.johomu.get_class", return_value=handler),
            patch("johomu.cli._pause"),
            patch("johomu.cli.maybe_send_heartbeat"),
        ):
            cli.create_source_worker(("speedtest", None), 0, args, stopped, {}, control=control)()
        assert stopped == set()

    def test_a_streaming_worker_reconnects_with_its_new_settings(self):
        old, new = MagicMock(STREAMING=True), MagicMock(STREAMING=True)
        for handler in (old, new):
            handler.source_settings = {"interval": 300}
            handler.STREAM_TOPIC_FILTER = "nuki/+/+"
        control = cli.WorkerControl()
        streams = []

        def stream(_source, _args, handler, should_stop, on_activity=None):
            streams.append(handler)
            if handler is old:
                control.rebuild()
                assert should_stop.is_set()

        args = SimpleNamespace(print=False, dump=False, settings=None)
        with (
            patch("johomu.cli.johomu.get_class", side_effect=[old, new]),
            patch("johomu.cli.stream_source_data", side_effect=stream),
            patch("johomu.cli._pause"),
        ):
            cli.create_source_worker(("nuki", None), 0, args, set(), {}, control=control)()
        assert streams == [old, new]
        old.session.close.assert_called_once()


class TestReloadingThePool:
    """WorkerPool.reload brings the workers into line with the settings as they now are."""

    SETTINGS = {
        "influx": {"url": "http://x", "token": "t", "org": "o"},
        "sources": ["speedtest", "openmeteo"],
        "speedtest": {"db": "s", "interval": 600},
        "openmeteo": {"db": "o", "interval": 900, "latitude": 51.5, "longitude": -0.1},
        "carbonintensity": {"db": "c", "interval": 1800},
    }

    @staticmethod
    def _pool(settings, stagger=10):
        args = SimpleNamespace(print=False, dump=False, settings=None, source=None)
        with (
            patch("johomu.cli.create_source_worker", return_value=MagicMock()),
            patch("johomu.cli.spawn_source_thread", side_effect=lambda worker: MagicMock()),
        ):
            pool = cli.WorkerPool(cli.johomu.expand_sources(settings["sources"], settings), args, stagger, settings)
            pool.start()
        return pool

    def _reload(self, pool, settings):
        with (
            patch("johomu.cli.johomu.load_settings", return_value=settings),
            patch("johomu.cli.create_source_worker", return_value=MagicMock()) as create,
            patch("johomu.cli.spawn_source_thread", side_effect=lambda worker: MagicMock()),
        ):
            outcome = pool.reload()
        return outcome, create

    def test_only_the_worker_whose_settings_changed_is_rebuilt(self):
        pool = self._pool(self.SETTINGS)
        controls = {unit: entry[0] for unit, entry in pool._workers.items()}
        changed = {**self.SETTINGS, "speedtest": {"db": "s", "interval": 300}}
        outcome, create = self._reload(pool, changed)
        assert outcome == {
            "applied": True,
            "started": [],
            "rebuilt": ["speedtest"],
            "stopped": [],
            "not_collected": [],
            "notes": [],
        }
        assert controls[("speedtest", None)].take_rebuild()
        assert not controls[("openmeteo", None)].take_rebuild()
        assert not controls[("openmeteo", None)].wake.is_set()
        create.assert_not_called()
        assert pool.settings is changed

    def test_a_source_added_starts_and_one_removed_stops(self):
        pool = self._pool(self.SETTINGS, stagger=7)
        removed = pool._workers[("openmeteo", None)][0]
        pool.last_activity[("openmeteo", None)] = 1.0
        changed = {**self.SETTINGS, "sources": ["speedtest", "carbonintensity"], "stagger_seconds": 7}
        outcome, create = self._reload(pool, changed)
        assert outcome == {
            "applied": True,
            "started": ["carbonintensity"],
            "rebuilt": [],
            "stopped": ["openmeteo"],
            "not_collected": [],
            "notes": [],
        }
        assert removed.retired
        assert set(pool._workers) == {("speedtest", None), ("carbonintensity", None)}
        assert ("openmeteo", None) not in pool.last_activity
        assert create.call_args.args[:2] == (("carbonintensity", None), 0)
        assert pool.units == [("speedtest", None), ("carbonintensity", None)]

    def test_a_worker_stopped_by_its_configuration_is_started_again_once_that_changes(self):
        pool = self._pool(self.SETTINGS)
        pool.stopped_units.add(("speedtest", None))
        changed = {**self.SETTINGS, "speedtest": {"db": "s", "interval": 300}}
        outcome, create = self._reload(pool, changed)
        assert outcome["rebuilt"] == ["speedtest"]
        assert ("speedtest", None) not in pool.stopped_units
        assert create.call_args.args[:2] == (("speedtest", None), 0)

    def test_unchanged_settings_change_nothing(self):
        pool = self._pool(self.SETTINGS)
        outcome, create = self._reload(pool, dict(self.SETTINGS))
        assert outcome == {
            "applied": True,
            "started": [],
            "rebuilt": [],
            "stopped": [],
            "not_collected": [],
            "notes": [],
        }
        assert not any(entry[0].wake.is_set() for entry in pool._workers.values())
        create.assert_not_called()

    def test_a_change_to_another_source_s_section_rebuilds_nothing(self):
        pool = self._pool(self.SETTINGS)
        changed = {**self.SETTINGS, "carbonintensity": {"db": "c", "interval": 60}}
        outcome, _ = self._reload(pool, changed)
        assert outcome["rebuilt"] == []

    def test_settings_that_cannot_be_used_are_refused_and_change_nothing(self, caplog):
        pool = self._pool(self.SETTINGS)
        before = dict(pool._workers)
        with patch("johomu.cli.johomu.load_settings", side_effect=ConfigError("interval must be a number")):
            outcome = pool.reload()
        assert outcome == {"applied": False, "error": "the settings cannot be used: interval must be a number"}
        assert pool._workers == before
        assert pool.settings is self.SETTINGS
        assert not any(entry[0].wake.is_set() for entry in pool._workers.values())
        assert "were not reloaded" in caplog.text

    def test_a_stopped_worker_is_restarted_by_any_applied_reload_even_unchanged(self):
        """A hand edit that broke the file stops every worker as it next builds its handler;
        putting the file back exactly as it was must start them again, though nothing in their
        own sections differs from the settings the pool last applied."""
        pool = self._pool(self.SETTINGS)
        pool.stopped_units.update({("openmeteo", None), ("speedtest", None)})
        outcome, _ = self._reload(pool, dict(self.SETTINGS))
        assert outcome["applied"]
        assert sorted(outcome["rebuilt"]) == ["openmeteo", "speedtest"]
        assert pool.stopped_units == set()

    def test_a_listed_source_with_no_usable_target_is_reported(self, caplog):
        """A Hue bridge still on the example's placeholder token expands to no worker; the
        reload says so, with the configuration warning that explains it."""
        pool = self._pool(self.SETTINGS)
        changed = {
            **self.SETTINGS,
            "sources": ["speedtest", "openmeteo", "hue"],
            "hue": {"db": "h", "interval": 60, "host": "hue.example.com"},
        }
        with caplog.at_level(logging.WARNING):
            outcome, _ = self._reload(pool, changed)
        assert outcome["not_collected"] == ["hue"]
        assert "Listed but not collected, as no target is usable: 'hue'" in caplog.text
        assert "hue.user is not set" in caplog.text

    def test_a_stopped_worker_left_out_of_the_list_is_not_restarted(self):
        pool = self._pool(self.SETTINGS)
        pool.stopped_units.add(("openmeteo", None))
        outcome, _ = self._reload(pool, {**self.SETTINGS, "sources": ["speedtest"]})
        assert outcome["stopped"] == ["openmeteo"] and outcome["rebuilt"] == []

    def test_a_stopped_worker_whose_settings_change_may_be_all_that_is_left(self):
        pool = self._pool(self.SETTINGS)
        pool.stopped_units.add(("openmeteo", None))
        fixed = {**self.SETTINGS, "sources": ["openmeteo"], "openmeteo": {**self.SETTINGS["openmeteo"], "interval": 60}}
        outcome, _ = self._reload(pool, fixed)
        assert outcome["applied"] and outcome["rebuilt"] == ["openmeteo"]

    def test_a_refusal_is_logged_once_and_not_at_critical(self, caplog, tmp_path, monkeypatch):
        """load_settings logs a refusal at CRITICAL for startup, which exits on it; a reload
        carries on, so the pool reads quietly and says it once."""
        monkeypatch.delenv("STATE_DIRECTORY", raising=False)
        settings_file = tmp_path / "settings.yaml"
        write_settings_text(
            settings_file,
            "influx: {url: 'http://x', token: t, org: o}\nsources: [speedtest]\nspeedtest: {db: s, interval: x}\n",
        )
        pool = self._pool(self.SETTINGS)
        pool.args.settings = str(settings_file)
        with caplog.at_level(logging.INFO):
            outcome = pool.reload()
        assert not outcome["applied"]
        assert [record.levelname for record in caplog.records if "interval" in record.getMessage()] == ["ERROR"]

    def test_settings_with_nothing_to_collect_are_refused_without_the_mcp_server(self):
        pool = self._pool(self.SETTINGS)
        outcome, _ = self._reload(pool, {**self.SETTINGS, "sources": []})
        assert outcome == {"applied": False, "error": "nothing would be collected"}
        assert len(pool._workers) == 2

    def test_with_the_mcp_server_up_every_collector_can_be_removed_and_one_added_again(self, caplog):
        pool = self._pool(self.SETTINGS)
        pool.stay_up = True
        outcome, _ = self._reload(pool, {**self.SETTINGS, "sources": []})
        assert outcome["applied"] and sorted(outcome["stopped"]) == ["openmeteo", "speedtest"]
        assert pool._workers == {}
        with caplog.at_level(logging.ERROR):
            pool.supervise()  # no workers is not every worker stopped
        assert "has stopped" not in caplog.text
        outcome, _ = self._reload(pool, {**self.SETTINGS, "sources": ["speedtest"]})
        assert outcome["started"] == ["speedtest"]

    def test_requests_waiting_together_are_applied_by_one_reload(self):
        pool = self._pool(self.SETTINGS)
        first, second = pool.request_reload(), pool.request_reload()
        with patch.object(pool, "reload", return_value={"applied": True}) as reload:
            pool._apply_reload_requests()
        reload.assert_called_once()
        assert first.done.is_set() and second.done.is_set()
        assert first.outcome == second.outcome == {"applied": True}

    def test_stopping_the_pool_stops_every_worker(self):
        pool = self._pool(self.SETTINGS)
        pool.stop()
        assert all(entry[0].retired for entry in pool._workers.values())

    def test_stopping_the_pool_waits_for_its_workers_to_finish(self):
        """What lets a stream on a daemon thread disconnect from its broker: the pool does not
        return until each worker has left, within WORKER_STOP_SECONDS all told."""
        pool = self._pool(self.SETTINGS)
        finished = []
        for unit, entry in pool._workers.items():
            control = entry[0]

            def worker(control=control, unit=unit):
                control.wake.wait()
                time.sleep(0.2)
                finished.append(unit)

            entry[2] = threading.Thread(target=worker, daemon=True)
            entry[2].start()
        pool.stop()
        assert sorted(finished) == sorted(pool._workers)

    def test_a_dead_worker_is_restarted_but_a_retired_one_is_not(self):
        pool = self._pool(self.SETTINGS)
        for entry in pool._workers.values():
            entry[2].is_alive.return_value = False
        pool._workers[("openmeteo", None)][0].retire()
        with patch("johomu.cli.spawn_source_thread", return_value=MagicMock()) as spawn:
            pool.supervise()
        spawn.assert_called_once_with(pool._workers[("speedtest", None)][1])

    def test_the_only_worker_stopping_on_its_configuration_exits_one(self):
        """Nothing is collecting, and waiting changes nothing."""
        pool = self._pool({**self.SETTINGS, "sources": ["speedtest"]})
        pool.stopped_units.add(("speedtest", None))
        pool._workers[("speedtest", None)][2].is_alive.return_value = False
        with pytest.raises(SystemExit) as exited:
            pool.supervise()
        assert exited.value.code == 1

    def test_every_worker_stopping_exits_one_not_only_a_lone_one(self, caplog):
        """Two of two stopped used to leave the process idling, collecting nothing for ever."""
        pool = self._pool(self.SETTINGS)
        for unit, entry in pool._workers.items():
            pool.stopped_units.add(unit)
            entry[2].is_alive.return_value = False
        with pytest.raises(SystemExit) as exited:
            pool.supervise()
        assert exited.value.code == 1
        assert "Every collector has stopped on a configuration problem, so the service is exiting" in caplog.text

    def test_one_of_two_stopping_carries_on(self):
        pool = self._pool(self.SETTINGS)
        pool.stopped_units.add(("speedtest", None))
        pool._workers[("speedtest", None)][2].is_alive.return_value = False
        pool.supervise()

    def test_with_the_mcp_server_up_every_worker_stopping_keeps_the_process_and_says_so_once(self, caplog):
        """The MCP server is how the fault is read and fixed, so exiting would take the fix away."""
        pool = self._pool(self.SETTINGS)
        pool.stay_up = True
        for unit, entry in pool._workers.items():
            pool.stopped_units.add(unit)
            entry[2].is_alive.return_value = False
        with caplog.at_level(logging.ERROR):
            for _ in range(3):
                pool.supervise()
        assert caplog.text.count("The service keeps running for the MCP server") == 1
        assert "update_collector_settings" in caplog.text

    def test_it_says_so_again_if_every_worker_stops_a_second_time(self, caplog):
        pool = self._pool(self.SETTINGS)
        pool.stay_up = True
        for entry in pool._workers.values():
            entry[2].is_alive.return_value = False
        with caplog.at_level(logging.ERROR):
            pool.stopped_units.update(pool._workers)
            pool.supervise()
            pool.stopped_units.clear()  # a reload restarted them
            with patch("johomu.cli.spawn_source_thread", return_value=MagicMock()):
                pool.supervise()
            pool.stopped_units.update(pool._workers)
            pool.supervise()
        assert caplog.text.count("The service keeps running for the MCP server") == 2

    def test_main_keeps_the_pool_up_only_while_the_mcp_server_runs(self):
        settings = {**self.SETTINGS, "sources": ["speedtest", "openmeteo"]}
        for server, expected in ((MagicMock(), True), (None, False)):
            with (
                patch("johomu.cli.signal.signal"),
                patch("johomu.cli.johomu.load_settings", return_value=settings),
                patch("johomu.cli.run_workers") as run,
                patch("johomu.cli.maybe_start_mcp_server", return_value=server),
                patch("johomu.cli.sys.argv", ["johomu"]),
            ):
                cli.main()
            assert run.call_args.kwargs["pool"].stay_up is expected


class TestMultiBridgeWorkers:
    """A source with several instances runs one worker per instance."""

    HUE = {
        "db": "hue_db",
        "interval": 300,
        "host": "a.example.com",
        "user": "tok-a",
        "host3": "b.example.com",
        "user3": "tok-b",
    }

    def _settings(self, **extra):
        return {"influx": {"url": "http://x", "token": "t", "org": "o"}, "hue": dict(self.HUE), **extra}

    def test_each_bridge_gets_its_own_worker_staggered(self):
        """One thread per bridge, and the stagger runs across the expanded list - so two
        bridges are spread apart just as two separate sources are, rather than both
        hitting their bridges at the same instant."""
        settings = self._settings(
            sources=["hue", "speedtest"], speedtest={"db": "s", "interval": 60}, stagger_seconds=5
        )
        with (
            patch("johomu.cli.signal.signal"),
            patch("johomu.cli.johomu.load_settings", return_value=settings),
            patch("johomu.cli.create_source_worker") as mock_worker,
            patch("johomu.cli.spawn_source_thread"),
            patch("johomu.cli.time.sleep", side_effect=SystemExit(0)),
            patch("johomu.cli.sys.argv", ["johomu"]),
        ):
            with pytest.raises(SystemExit):
                cli.main()
        units_and_delays = [(c[0][0], c[0][1]) for c in mock_worker.call_args_list]
        assert units_and_delays == [
            (("hue", "a.example.com"), 0),
            (("hue", "b.example.com"), 5),
            (("speedtest", None), 10),
        ]

    def test_a_single_bridge_named_on_the_command_line_runs_on_the_main_thread(self):
        """One worker for --source keeps the main-thread path, which is what lets a streaming
        source shut down cleanly on a signal."""
        settings = self._settings(
            sources=["hue"], hue={"db": "d", "interval": 300, "host": "only.example.com", "user": "tok"}
        )
        with (
            patch("johomu.cli.signal.signal"),
            patch("johomu.cli.johomu.load_settings", return_value=settings),
            patch("johomu.cli.run_one_worker") as mock_one,
            patch("johomu.cli.run_workers") as mock_many,
            patch("johomu.cli.sys.argv", ["johomu", "-s", "hue"]),
        ):
            cli.main()
        mock_one.assert_called_once()
        assert mock_one.call_args[0][0] == ("hue", "only.example.com")
        mock_many.assert_not_called()

    def test_a_single_worker_from_the_sources_list_runs_in_the_pool(self):
        """The pool is what can take on a second worker when the list changes, so one worker
        from the sources: list goes there too rather than onto the main thread."""
        settings = self._settings(
            sources=["hue"], hue={"db": "d", "interval": 300, "host": "only.example.com", "user": "tok"}
        )
        with (
            patch("johomu.cli.signal.signal"),
            patch("johomu.cli.johomu.load_settings", return_value=settings),
            patch("johomu.cli.run_one_worker") as mock_one,
            patch("johomu.cli.run_workers") as mock_many,
            patch("johomu.cli.sys.argv", ["johomu"]),
        ):
            cli.main()
        mock_one.assert_not_called()
        assert mock_many.call_args[0][0] == [("hue", "only.example.com")]
        assert mock_many.call_args.kwargs["pool"] is not None

    def test_sources_named_on_the_command_line_offer_no_reload(self):
        """Named sources override sources:, so the MCP server is given no pool to reload, even
        where several bridges mean several workers."""
        settings = self._settings(sources=["hue", "speedtest"])
        with (
            patch("johomu.cli.signal.signal"),
            patch("johomu.cli.johomu.load_settings", return_value=settings),
            patch("johomu.cli.run_workers") as mock_many,
            patch("johomu.cli.maybe_start_mcp_server") as start,
            patch("johomu.cli.sys.argv", ["johomu", "-s", "hue"]),
        ):
            cli.main()
        assert start.call_args.kwargs["pool"] is None
        # Their own pool still knows the MCP server is up, so it stays up with every one stopped.
        assert mock_many.call_args.kwargs["pool"].stay_up is True

    def test_source_flag_collects_every_bridge(self):
        """--source hue must collect all bridges, not just the first."""
        settings = self._settings(sources=["hue"])
        with (
            patch("johomu.cli.signal.signal"),
            patch("johomu.cli.johomu.load_settings", return_value=settings),
            patch("johomu.cli.run_workers") as mock_many,
            patch("johomu.cli.sys.argv", ["johomu", "-s", "hue"]),
        ):
            cli.main()
        assert mock_many.call_args[0][0] == [("hue", "a.example.com"), ("hue", "b.example.com")]

    def test_nothing_to_collect_exits_rather_than_idling(self):
        """Every requested source expanding to nothing must say so and stop - not spin a
        supervisor over an empty list, and not look healthy while collecting nothing."""
        settings = self._settings(
            sources=["hue"], hue={"db": "d", "interval": 300, "host": "a.example.com", "user": "your_hue_user"}
        )
        with (
            patch("johomu.cli.signal.signal"),
            patch("johomu.cli.johomu.load_settings", return_value=settings),
            patch("johomu.cli.sys.argv", ["johomu"]),
            patch("johomu.cli.sys.exit", side_effect=SystemExit(1)) as mock_exit,
        ):
            with pytest.raises(SystemExit):
                cli.main()
        mock_exit.assert_called_once_with(1)

    def test_source_flag_explains_via_warnings_with_no_sources_list(self, caplog):
        """--source hue with no sources: list configured must still get the slot/host/
        token explanatory warning when hue expands to no bridges. validate_settings()
        only reads settings["sources"] by itself - a bare `--source X` run (X never
        in sources:) needs source=X passed explicitly, or the warning this whole
        re-validation exists to surface is silently skipped. Confirmed by direct
        reproduction before fixing: without source=, no warning was logged at all."""
        settings = self._settings(hue={"db": "d", "interval": 300, "host": "a.example.com", "user": "your_hue_user"})
        with (
            patch("johomu.cli.signal.signal"),
            patch("johomu.cli.johomu.load_settings", return_value=settings),
            patch("johomu.cli.sys.argv", ["johomu", "-s", "hue"]),
            patch("johomu.cli.sys.exit", side_effect=SystemExit(1)),
            caplog.at_level("WARNING"),
        ):
            with pytest.raises(SystemExit):
                cli.main()
        assert any("hue.user is not set" in record.message for record in caplog.records)

    def test_heartbeat_identifies_the_bridge(self):
        """Per-bridge health, rather than several workers overwriting one another's
        ok/consecutive_failures on the same series at second precision."""
        captured = {}
        handler = MagicMock(STREAMING=False, instance="b.example.com")
        # Bind the real base implementation rather than letting the mock invent a
        # return value: the point of the test is that DataHandler decides the tag, and
        # a canned mock answer would pass even if that logic were removed.
        handler.heartbeat_tags = MethodType(DataHandler.heartbeat_tags, handler)
        handler.influx_header = "hue,host=b.example.com "
        handler.send_data.side_effect = lambda **kw: captured.update(header=handler.influx_header)
        cli.send_heartbeat(handler, "hue", ok=True, consecutive_failures=0)
        assert captured["header"] == "collector_status,source=hue,host=b.example.com "

    def test_heartbeat_escapes_the_instance(self):
        """The heartbeat header is written verbatim, so an instance carrying a
        line-protocol special must be escaped or the point is silently corrupt."""
        captured = {}
        handler = MagicMock(STREAMING=False, instance="odd host,x")
        handler.heartbeat_tags = MethodType(DataHandler.heartbeat_tags, handler)
        handler.influx_header = "hue "
        handler.send_data.side_effect = lambda **kw: captured.update(header=handler.influx_header)
        cli.send_heartbeat(handler, "hue", ok=True, consecutive_failures=0)
        assert captured["header"] == "collector_status,source=hue,host=odd\\ host\\,x "

    def test_heartbeat_distinguishes_speedtest_collectors_by_host(self):
        """Acceptance question 4. Two hosts running Speedtest into one database shared
        `collector_status,source=speedtest` and overwrote one another at second
        precision, so a dead collector was indistinguishable from a healthy estate.

        Speedtest's writers are separate processes rather than separate targets, so
        `instance` is None and the base implementation contributes nothing - the source
        has to name the machine itself. The real override is exercised here, not a mock
        value, and the tag must match what its own data carries."""
        captured = {}
        handler = MagicMock(STREAMING=False, instance=None)
        handler.collector_host = Speedtest.collector_host
        handler.heartbeat_tags = MethodType(Speedtest.heartbeat_tags, handler)
        handler.influx_header = "speedtest "
        handler.send_data.side_effect = lambda **kw: captured.update(header=handler.influx_header)
        with patch("johomu.speedtest.gethostname", return_value="pi4.lan"):
            cli.send_heartbeat(handler, "speedtest", ok=True, consecutive_failures=0)
        assert captured["header"] == "collector_status,source=speedtest,host=pi4 "

    def test_speedtest_data_and_heartbeat_agree_on_the_host_tag(self):
        """The two must not drift: a health series tagged differently from the
        measurement it reports on would make per-host health unjoinable to per-host
        data. One implementation serves both, and this is what fails if that changes."""
        with patch("johomu.speedtest.gethostname", return_value="nas.local"):
            assert Speedtest.collector_host() == "nas"
            handler = MagicMock(instance=None)
            handler.collector_host = Speedtest.collector_host
            assert MethodType(Speedtest.heartbeat_tags, handler)() == {"host": "nas"}

    def test_heartbeat_escapes_the_tag_key_as_well_as_the_value(self):
        """heartbeat_tags() is an extension point any source can override, and the header
        is written verbatim - an unescaped key carrying a comma, equals or space would end
        the tag set early and silently corrupt the point. Every key today is a bare word,
        which is precisely why an unescaped one would go unnoticed."""
        captured = {}
        handler = MagicMock(STREAMING=False, instance=None)
        handler.heartbeat_tags = lambda: {"odd key,x": "v=1"}
        handler.influx_header = "speedtest "
        handler.send_data.side_effect = lambda **kw: captured.update(header=handler.influx_header)
        cli.send_heartbeat(handler, "speedtest", ok=True, consecutive_failures=0)
        assert captured["header"] == "collector_status,source=speedtest,odd\\ key\\,x=v\\=1 "

    def test_dump_emits_every_bridge_keyed_by_host(self):
        """--dump covers all bridges, keyed by host even for one bridge, so nothing
        reading the output depends on the operator's bridge count."""
        settings = self._settings(sources=["hue"])
        handlers = {}

        def fake_get_class(source, settings_file=None, instance=None):
            handler = MagicMock(STREAMING=False, instance=instance)
            handler.get_data.return_value = {"lamp": 1 if instance == "a.example.com" else 2}
            handlers[instance] = handler
            return handler

        with (
            patch("johomu.cli.signal.signal"),
            patch("johomu.cli.johomu.load_settings", return_value=settings),
            patch("johomu.cli.johomu.get_class", side_effect=fake_get_class),
            patch("johomu.cli.print") as mock_print,
            patch("johomu.cli.sys.argv", ["johomu", "-s", "hue", "-d"]),
            patch("johomu.cli.sys.exit", side_effect=SystemExit(0)),
        ):
            with pytest.raises(SystemExit):
                cli.main()
        dumped = json.loads(mock_print.call_args[0][0])
        assert dumped == {"a.example.com": {"lamp": 1}, "b.example.com": {"lamp": 2}}

    def test_dump_reports_a_failing_bridge_but_still_emits_the_others(self):
        """A partial result WITH its failure status, rather than silence - exit 2."""
        settings = self._settings(sources=["hue"])

        def fake_get_class(source, settings_file=None, instance=None):
            handler = MagicMock(STREAMING=False, instance=instance)
            if instance == "b.example.com":
                handler.get_data.side_effect = SourceConnectionError("bridge down")
            else:
                handler.get_data.return_value = {"lamp": 1}
            return handler

        with (
            patch("johomu.cli.signal.signal"),
            patch("johomu.cli.johomu.load_settings", return_value=settings),
            patch("johomu.cli.johomu.get_class", side_effect=fake_get_class),
            patch("johomu.cli.print") as mock_print,
            patch("johomu.cli.sys.argv", ["johomu", "-s", "hue", "-d"]),
            patch("johomu.cli.sys.exit", side_effect=SystemExit(2)) as mock_exit,
        ):
            with pytest.raises(SystemExit):
                cli.main()
        assert json.loads(mock_print.call_args[0][0]) == {"a.example.com": {"lamp": 1}}
        mock_exit.assert_called_once_with(2)

    def test_stall_watchdog_names_the_stalled_bridge(self):
        """Two workers on one source name must be distinguishable when one stalls."""
        stalled = set()
        last_activity = {("hue", "a.example.com"): 0.0, ("hue", "b.example.com"): time.time()}
        units = [("hue", "a.example.com"), ("hue", "b.example.com")]
        with patch("johomu.cli.logging.critical") as mock_critical:
            cli.check_for_stalled_sources(units, set(), last_activity, stalled, self._settings())
        assert stalled == {("hue", "a.example.com")}
        assert mock_critical.call_args[0][1] == "hue@a.example.com"


class TestOutputStreams:
    """Which stream carries what.

    stdout is the program's *data* - --dump/--print JSON and --check-config's verdict - and a
    caller has to be able to parse it. Diagnostics go to stderr. Before this split, a dump
    that partially succeeded was unparseable: the failure it reported landed in the middle of
    the payload it still produced, so `--dump | jq` failed exactly when the output mattered.
    """

    @staticmethod
    def _settings(sources):
        return {
            "sources": sources,
            "influx": {"url": "http://x", "user": "u", "password": "p"},
            "hue": {
                "db": "hue_db",
                "interval": 300,
                "host": "a.example.com",
                "user": "t1",
                "host2": "b.example.com",
                "user2": "t2",
            },
        }

    @pytest.mark.parametrize("level", ["debug", "info", "warning", "error", "critical"])
    def test_every_level_goes_to_stderr(self, level, capsys):
        """Every level, not just errors - splitting diagnostics across two streams by
        severity would interleave them unpredictably for anyone capturing either."""
        from johomu.general import configure_logging

        configure_logging(loglevel="DEBUG")
        getattr(logging, level)("marker-%s", level)
        captured = capsys.readouterr()
        assert f"marker-{level}" in captured.err
        assert f"marker-{level}" not in captured.out

    @pytest.mark.parametrize(
        ("returncode", "verdict", "code"),
        [pytest.param(0, "Configuration OK\n", 0, id="passes"), pytest.param(1, "", 1, id="fails")],
    )
    def test_a_check_needing_the_service_s_credentials_runs_under_systemd(
        self, capsys, tmp_path, monkeypatch, returncode, verdict, code
    ):
        """Root checking the package's settings with credentials stored: the verdict and the exit
        status are the run under systemd's, and nothing is checked here without them."""
        from johomu.process import CommandResult

        monkeypatch.delenv("STATE_DIRECTORY", raising=False)
        result = CommandResult(argv=["systemd-run"], returncode=returncode, stdout=verdict.encode(), stderr=b"why\n")
        with (
            patch("johomu.cli.service_credentials", return_value=["influx-password:/c/p.cred"]),
            patch("johomu.cli.check_under_systemd_argv", return_value=["systemd-run", "x"]) as build,
            patch("johomu.cli.run_command", return_value=result) as run,
            patch("johomu.load_settings") as load,
            patch("johomu.cli.sys.argv", ["johomu", "--check-config", "--settings", str(tmp_path / "s.yaml")]),
            pytest.raises(SystemExit) as excinfo,
        ):
            cli.main()
        captured = capsys.readouterr()
        assert excinfo.value.code == code
        assert captured.out == verdict
        assert "checking under systemd as the service runs, so that its 1 stored credential(s)" in captured.err
        assert "why" in captured.err
        assert build.call_args.args[2] == ["influx-password:/c/p.cred"]
        assert run.call_args.args[0] == ["systemd-run", "x"]
        load.assert_not_called()
        assert ("exited with status" in captured.err) is (code == 1)

    def test_a_check_that_cannot_reach_systemd_says_so(self, capsys, tmp_path, monkeypatch):
        from johomu.process import ProcessError

        monkeypatch.delenv("STATE_DIRECTORY", raising=False)
        with (
            patch("johomu.cli.service_credentials", return_value=["a:/c/a.cred"]),
            patch("johomu.cli.check_under_systemd_argv", return_value=["systemd-run"]),
            patch("johomu.cli.run_command", side_effect=ProcessError("took too long")),
            patch("johomu.cli.sys.argv", ["johomu", "--check-config", "--settings", str(tmp_path / "s.yaml")]),
            pytest.raises(SystemExit) as excinfo,
        ):
            cli.main()
        assert excinfo.value.code == 1
        assert "could not run the check under systemd: took too long" in capsys.readouterr().err

    def test_check_config_reads_the_state_directory_it_is_given_and_says_so(self, capsys, tmp_path, monkeypatch):
        """Laid out as a packaged install: the settings in one place, the collector settings
        and the controls in another.  Without --state-dir the check would look beside the
        settings, find no collector settings, and see none of the controls."""
        monkeypatch.delenv("STATE_DIRECTORY", raising=False)
        etc, state = tmp_path / "etc", tmp_path / "state"
        etc.mkdir()
        state.mkdir()
        write_settings_text(
            etc / "settings.yaml",
            "sources: [hue]\n"
            "influx: {url: 'http://x', db: home, user: u, password: p}\n"
            "hue: {host: h, user: t, interval: 5, db: home}\n",
            state_dir=str(state),
        )
        argv = ["johomu", "--check-config", "--settings", str(etc / "settings.yaml"), "--state-dir", str(state)]
        with patch("johomu.cli.sys.argv", argv), pytest.raises(SystemExit) as excinfo:
            cli.main()
        captured = capsys.readouterr()
        assert excinfo.value.code == 0, captured.err
        assert captured.out.strip() == "Configuration OK"
        assert f"Checking the fixed settings in {etc / 'settings.yaml'}" in captured.err
        assert f"Checking the collector settings in {state / 'collectors.yaml'}" in captured.err
        assert f"Checking the controls stored in {state}" in captured.err
        assert "Checked 0 stored controls" in captured.err

    @pytest.mark.parametrize(
        ("fixed", "collectors", "expected"),
        [
            pytest.param(
                "sources: [speedtest]\n",
                None,
                "holds collector settings, which belong in",
                id="a-collector-setting-in-the-fixed-file",
            ),
            pytest.param("", "sources: [speedtest\n", "Error in", id="collector-settings-that-do-not-parse"),
            pytest.param("", "- speedtest\n", "must hold a mapping of settings", id="collector-settings-not-a-mapping"),
            pytest.param(
                "", "influx: {db: home}\n", "holds fixed settings, which belong in", id="a-fixed-setting-moved"
            ),
        ],
    )
    def test_the_service_says_why_it_refuses_the_collector_settings(
        self, caplog, tmp_path, monkeypatch, fixed, collectors, expected
    ):
        """Started as the service, not as a check: the refusal reaches the journal.  The
        service exits on it before its own logging is set up, and a unit that will not start
        with an empty journal is the failure this guards against."""
        monkeypatch.delenv("STATE_DIRECTORY", raising=False)
        settings = tmp_path / "settings.yaml"
        settings.write_text("influx: {url: 'http://x', db: home, user: u, password: p}\n" + fixed, encoding="utf-8")
        settings.chmod(0o600)
        if collectors is not None:
            (tmp_path / "collectors.yaml").write_text(collectors, encoding="utf-8")
        with (
            caplog.at_level(logging.CRITICAL),
            patch("johomu.cli.sys.argv", ["johomu", "--settings", str(settings)]),
            pytest.raises(SystemExit) as excinfo,
        ):
            cli.main()
        assert excinfo.value.code == 1
        refusals = [r.getMessage() for r in caplog.records if r.levelno == logging.CRITICAL]
        assert any(expected in message for message in refusals), refusals

    @pytest.mark.skipif(hasattr(os, "geteuid") and os.geteuid() == 0, reason="root reads a mode 000 file")
    def test_unreadable_collector_settings_are_a_configuration_error(self, capsys, tmp_path, monkeypatch):
        """What a user who cannot enter the service's state directory sees from a hand check:
        the file and what to do, not a traceback."""
        monkeypatch.delenv("STATE_DIRECTORY", raising=False)
        settings = tmp_path / "settings.yaml"
        settings.write_text("influx: {url: 'http://x', db: home, user: u, password: p}\n", encoding="utf-8")
        settings.chmod(0o600)
        collectors = tmp_path / "collectors.yaml"
        collectors.write_text("sources: [speedtest]\n", encoding="utf-8")
        collectors.chmod(0)
        try:
            with (
                patch("johomu.cli.sys.argv", ["johomu", "--check-config", "--settings", str(settings)]),
                pytest.raises(SystemExit) as excinfo,
            ):
                cli.main()
        finally:
            collectors.chmod(0o600)
        captured = capsys.readouterr()
        assert excinfo.value.code == 1
        assert f"could not read the collector settings in {collectors}" in captured.err
        assert "Traceback" not in captured.err

    def test_check_config_verdict_on_stdout_failure_on_stderr(self, capsys, tmp_path):
        """The verdict answers the question asked, so it belongs on stdout; the failure is
        diagnostics. Exit codes unchanged either way."""
        good = tmp_path / "good.yaml"
        write_settings_text(
            good,
            "sources: [hue]\n"
            "influx: {url: 'http://x', db: home, user: u, password: p}\n"
            "hue: {host: h, user: t, interval: 5, db: home}\n",
        )
        with patch("johomu.cli.sys.argv", ["johomu", "--check-config", "--settings", str(good)]):
            with pytest.raises(SystemExit) as excinfo:
                cli.main()
        assert excinfo.value.code == 0
        captured = capsys.readouterr()
        assert captured.out.strip() == "Configuration OK"

        bad = tmp_path / "bad.yaml"
        bad.write_text(
            "sources: [hue]\ninflux: {db: home, user: u, password: p}\nhue: {host: h, user: t, interval: 5, db: home}\n"
        )
        bad.chmod(0o600)
        with patch("johomu.cli.sys.argv", ["johomu", "--check-config", "--settings", str(bad)]):
            with pytest.raises(SystemExit) as excinfo:
                cli.main()
        assert excinfo.value.code == 1
        captured = capsys.readouterr()
        assert "Configuration error" in captured.err
        assert captured.out.strip() == ""

    def test_a_partially_failing_dump_leaves_stdout_parseable(self, capsys):
        """The regression this split exists for.

        One bridge answers, one does not: the payload is still emitted, the failure is still
        reported, the exit code is still 2 - and stdout on its own is valid JSON, so
        `--dump | jq` works. Deliberately does *not* patch print or logging: the whole point
        is which real stream each one reaches.
        """
        settings = self._settings(["hue"])

        def fake_get_class(source, settings_file=None, instance=None):
            handler = MagicMock(STREAMING=False, instance=instance)
            if instance == "b.example.com":
                handler.get_data.side_effect = SourceConnectionError("bridge down")
            else:
                handler.get_data.return_value = {"lamp": 1}
            return handler

        with (
            patch("johomu.cli.signal.signal"),
            patch("johomu.cli.johomu.load_settings", return_value=settings),
            patch("johomu.cli.johomu.get_class", side_effect=fake_get_class),
            patch("johomu.cli.sys.argv", ["johomu", "-s", "hue", "-d"]),
        ):
            with pytest.raises(SystemExit) as excinfo:
                cli.main()
        assert excinfo.value.code == 2
        captured = capsys.readouterr()
        # stdout parses on its own - the assertion that fails if diagnostics return to it.
        assert json.loads(captured.out) == {"a.example.com": {"lamp": 1}}
        # ...and the failure was still reported, just elsewhere.
        assert "bridge down" in captured.err


class TestTheControlSubsystemOptIn:
    """Controls actuate devices unattended, so an installation that has not said it wants
    that does not get it. Deliberately not the collector's mcp_read_write flag: wanting a
    heating loop is not the same as granting a model device-write access."""

    @staticmethod
    @contextlib.contextmanager
    def _supervising(settings):
        """Start the real supervisor thread with no controls stored, and stop it as the service does.

        Stopped through `_stop_supervising` rather than `stop_all`. `stop_all` called from the
        test's thread closes the selector while the supervisor thread is still waiting on it,
        which is the race `_stop_supervising` exists to prevent: it surfaced as an unhandled
        `OSError: [Errno 9] Bad file descriptor` in that thread whenever the suite ran under
        load. The exit handler is captured rather than registered, so the test process does not
        collect one per test and run them all against stopped supervisors when it exits.

        Args:
            settings (dict): the settings `_start_control_supervisor` is given

        Yields:
            Supervisor: the running supervisor
        """
        args = argparse.Namespace(settings=None, print=False, dump=False)
        cli.SHUTDOWN.clear()
        with (
            patch("johomu.cli.list_controls", return_value=[]),
            patch("johomu.cli.atexit.register") as register,
        ):
            supervisor = cli._start_control_supervisor(settings, args)
        assert supervisor is not None, "with nothing supervising, a control created later cannot start"
        handler, *handler_args = register.call_args.args
        try:
            yield supervisor
        finally:
            try:
                handler(*handler_args)
            finally:
                cli.SHUTDOWN.clear()

    @pytest.mark.parametrize(
        "settings,enabled",
        [
            pytest.param({"controls": {"enabled": True}}, True, id="switched-on"),
            pytest.param({}, False, id="nothing-said"),
            pytest.param({"controls": {}}, False, id="a-block-that-says-nothing"),
            pytest.param({"controls": {"enabled": False}}, False, id="switched-off"),
            pytest.param({"controls": {"enabled": "true"}}, False, id="a-string-is-not-true"),
            pytest.param({"controls": True}, False, id="not-a-block-at-all"),
        ],
    )
    def test_only_an_explicit_true_switches_it_on(self, settings, enabled):
        """`enabled: "true"` is a string and truthy, so a loose check would start unattended
        actuation for somebody who quoted a YAML boolean."""
        assert controls_enabled(settings) is enabled

    def test_nothing_starts_when_it_is_switched_off(self):
        args = argparse.Namespace(settings=None, print=False, dump=False)
        assert cli._start_control_supervisor({}, args) is None

    def test_being_switched_on_with_no_controls_still_supervises(self, caplog):
        """An empty store is supervised anyway, which is what lets the first control start.

        Said at INFO, because switching the subsystem on before writing any control is the
        ordinary first state - and where `controls.mcp_write` is on, writing them over MCP is
        the intended route, so there is nothing the operator should have done differently.
        The line names the directory, which makes it useful to somebody part-way through
        setting up rather than a reprimand for being there.
        """
        with caplog.at_level(logging.INFO), self._supervising({"controls": {"enabled": True}}):
            assert "none are stored yet" in caplog.text
            assert "controls" in caplog.text, "the line should say where they go"
            assert not [r for r in caplog.records if r.levelno >= logging.WARNING], (
                "an empty control store is not a fault, so it must not be logged as one"
            )

    def test_startup_says_once_that_nothing_is_recorded(self, caplog):
        """The call site of `log_record_destination`, which was tested only as a function: an
        installation running controls with no `controls.db` is told once, at INFO, that the PID
        history is not being kept, and which setting would keep it."""
        with caplog.at_level(logging.INFO), self._supervising({"controls": {"enabled": True}}):
            said = [r for r in caplog.records if "not recording their PID history" in r.getMessage()]
            assert len(said) == 1
            assert said[0].levelno == logging.INFO
            assert "controls.db" in said[0].getMessage()

    def test_startup_names_where_the_record_goes(self, caplog):
        settings = {"controls": {"enabled": True, "db": "control_db"}, "influx": {"url": "http://influx"}}
        with caplog.at_level(logging.INFO), self._supervising(settings):
            assert "recording their PID history to 'control_db'" in caplog.text
            assert "not recording" not in caplog.text

    @pytest.mark.parametrize(
        "settings, flags",
        [
            pytest.param({}, {}, id="controls-off"),
            pytest.param({"controls": {"enabled": True}}, {"print": True}, id="print-mode"),
        ],
    )
    def test_nothing_is_said_about_the_record_where_no_control_runs(self, caplog, settings, flags):
        args = argparse.Namespace(settings=None, print=False, dump=False)
        for flag, value in flags.items():
            setattr(args, flag, value)
        with patch("johomu.cli.list_controls", return_value=[]):
            with caplog.at_level(logging.INFO):
                assert cli._start_control_supervisor(settings, args) is None
        assert "PID history" not in caplog.text

    def test_it_supervises_every_stored_control(self):
        """A stand-in rather than a mock: a MagicMock invents a truthy value for any
        attribute, which is how a test ends up asserting against something it made up."""
        started = {}

        class _Supervisor:
            def __init__(self, names, settings_file=None, enabled=None):
                started["names"] = list(names)
                started["settings_file"] = settings_file
                started["enabled"] = enabled
                # What the supervisor actually took on, which is what the banner counts.
                self.children = {name: object() for name in names}

            def run(self, stop, poll_seconds=0.5):
                """Record that the thread ran, and return.

                Args:
                    stop (threading.Event): unused here
                    poll_seconds (float): unused here
                """
                started["ran"] = True

            def stop_all(self):
                """Record that the exit handler was registered against this."""
                started["stopped"] = True

        args = argparse.Namespace(settings="/tmp/settings.yaml", print=False, dump=False)
        with (
            patch("johomu.cli.Supervisor", _Supervisor),
            patch("johomu.cli.list_controls", return_value=["conservatory", "porch"]),
            patch("johomu.cli.atexit.register") as register,
        ):
            supervisor = cli._start_control_supervisor(
                {"controls": {"enabled": True}, "sources": ["Hue", "openmeteo"]}, args
            )
        assert started["names"] == ["conservatory", "porch"]
        assert started["settings_file"] == "/tmp/settings.yaml"
        # The service's own list, decided here once: the supervisor keeps it for making devices
        # safe after a restart that disables a source.
        assert started["enabled"] == frozenset({"hue", "openmeteo"})
        # Registered, because a signal exits through sys.exit and the daemon thread simply
        # stops - so the last word on leaving devices safe has to run either way. It is
        # `_stop_supervising` rather than `stop_all` itself: the thread has to be brought
        # down before the children are, or the exit handler and the still-running poll walk
        # the same children at once.
        register.assert_called_once()
        handler, *handler_args = register.call_args.args
        assert handler is cli._stop_supervising
        assert handler_args[0] is supervisor


class TestAnEmptyControlName:
    def test_it_is_a_control_run_rather_than_a_collector_run(self):
        """`--control ""` is a name somebody meant to pass. Treating it as absent would
        start collecting instead of saying the name is unusable."""
        with (
            patch("johomu.cli.signal.signal"),
            patch("johomu.cli.register_thread_dump_handler"),
            patch("johomu.cli.johomu.load_settings", return_value={"sources": []}),
            patch("johomu.cli._configure_logging_or_exit"),
            patch("johomu.cli.sys.argv", ["johomu", "--control", ""]),
            patch("johomu.cli.run_control", side_effect=ConfigError("invalid control name ''")) as run,
        ):
            with pytest.raises(SystemExit) as exited:
                cli.main()
        assert exited.value.code == 1
        run.assert_called_once()


class TestTheSupervisorBanner:
    """A control skipped for being unreadable says so on its own line. A banner counting it
    as well would have an operator looking for a process that was never started."""

    def test_it_counts_what_is_supervised_rather_than_what_was_found(self, caplog):
        class _Supervisor:
            children = {"conservatory": object()}

            def __init__(self, names, settings_file=None, enabled=None):
                """Accept the names and supervise only some of them.

                Args:
                    names (iterable): what was found on disk
                    settings_file (str or None): unused here
                """

            def run(self, stop, poll_seconds=0.5):
                """Do nothing, as a stand-in.

                Args:
                    stop (threading.Event): unused
                    poll_seconds (float): unused
                """

            def stop_all(self):
                """Do nothing, as a stand-in."""

        args = argparse.Namespace(settings=None, print=False, dump=False)
        with (
            patch("johomu.cli.Supervisor", _Supervisor),
            patch("johomu.cli.list_controls", return_value=["conservatory", "bent"]),
            patch("johomu.cli.atexit.register"),
        ):
            with caplog.at_level(logging.INFO):
                cli._start_control_supervisor({"controls": {"enabled": True}}, args)
        assert "Supervising 1 control(s)" in caplog.text
        assert "bent" not in caplog.text

    def test_it_says_so_when_no_control_survives_and_still_supervises(self, caplog):
        """The failure is reported, and the supervisor starts anyway.

        It used to return None here, which meant an operator who fixed the broken document
        over MCP had nothing to send the reload to and had to restart the service. The same
        reasoning as the empty store: what makes a repair take effect is something being
        there to hear about it.
        """

        class _Supervisor:
            children = {}
            faulty = ["bent"]

            def __init__(self, names, settings_file=None, enabled=None):
                """Supervise nothing at all.

                Args:
                    names (iterable): what was found on disk
                    settings_file (str or None): unused here
                """

            def run(self, stop, poll_seconds=0.5):
                """Do nothing, as a stand-in.

                Args:
                    stop (threading.Event): unused
                    poll_seconds (float): unused
                """

            def stop_all(self):
                """Do nothing, as a stand-in."""

        args = argparse.Namespace(settings=None, print=False, dump=False)
        with (
            patch("johomu.cli.Supervisor", _Supervisor),
            patch("johomu.cli.list_controls", return_value=["bent"]),
            patch("johomu.cli.atexit.register") as register,
        ):
            with caplog.at_level(logging.ERROR):
                assert cli._start_control_supervisor({"controls": {"enabled": True}}, args) is not None
        assert "No stored control could be supervised" in caplog.text
        register.assert_called_once()

    def test_a_store_of_disabled_controls_is_not_an_error(self, caplog):
        """Every stored control disabled is a choice, so it is said at INFO, not as a fault.

        Seen on a packaged install whose one control was saved disabled: the journal carried an
        ERROR for a configuration that was exactly what was asked for.
        """

        class _Supervisor:
            children = {}
            faulty = []

            def __init__(self, names, settings_file=None, enabled=None):
                """Supervise nothing at all.

                Args:
                    names (iterable): what was found on disk
                    settings_file (str or None): unused here
                """

            def run(self, stop, poll_seconds=0.5):
                """Do nothing, as a stand-in.

                Args:
                    stop (threading.Event): unused
                    poll_seconds (float): unused
                """

            def stop_all(self):
                """Do nothing, as a stand-in."""

        args = argparse.Namespace(settings=None, print=False, dump=False)
        with (
            patch("johomu.cli.Supervisor", _Supervisor),
            patch("johomu.cli.list_controls", return_value=["parked"]),
            patch("johomu.cli.atexit.register") as register,
        ):
            with caplog.at_level(logging.INFO):
                assert cli._start_control_supervisor({"controls": {"enabled": True}}, args) is not None
        assert "No stored control is enabled, so none are running" in caplog.text
        assert not [r for r in caplog.records if r.levelno >= logging.ERROR]
        register.assert_called_once()

    def test_no_banner_where_nothing_is_supervised(self, caplog):
        """ "Supervising 0 control(s): none" is a second way of saying what the line above
        already said."""

        class _Supervisor:
            children = {}

            def __init__(self, names, settings_file=None, enabled=None):
                """Supervise nothing at all.

                Args:
                    names (iterable): what was found on disk
                    settings_file (str or None): unused here
                """

            def run(self, stop, poll_seconds=0.5):
                """Do nothing, as a stand-in.

                Args:
                    stop (threading.Event): unused
                    poll_seconds (float): unused
                """

            def stop_all(self):
                """Do nothing, as a stand-in."""

        args = argparse.Namespace(settings=None, print=False, dump=False)
        with (
            patch("johomu.cli.Supervisor", _Supervisor),
            patch("johomu.cli.list_controls", return_value=[]),
            patch("johomu.cli.atexit.register"),
        ):
            with caplog.at_level(logging.INFO):
                cli._start_control_supervisor({"controls": {"enabled": True}}, args)
        assert "Supervising" not in caplog.text


class TestTheDebuggingModesStartNothing:
    """`--print` and `--dump` print a reading and exit. Starting the supervisor made them
    spawn a child per control and actuate real devices, and `--dump` was worse: the atexit
    handler then commanded everything to its safe state on the way out, so asking what a
    source currently reports switched the operator's heating off.

    The MCP server has had this guard since it was written, with the reasoning in its
    docstring; the supervisor was added later and did not get it.
    """

    @pytest.mark.parametrize(
        "flags",
        [
            pytest.param({"print": True, "dump": False}, id="print"),
            pytest.param({"print": False, "dump": True}, id="dump"),
            pytest.param({"print": True, "dump": True}, id="both"),
        ],
    )
    def test_no_supervisor_is_started(self, flags):
        args = argparse.Namespace(settings=None, **flags)
        with patch("johomu.cli.list_controls") as listed:
            assert cli._start_control_supervisor({"controls": {"enabled": True}}, args) is None
        assert not listed.called, "the control store was read, so the guard is downstream of the work"

    def test_an_ordinary_run_still_starts_one(self):
        """The guard must be the debugging modes and nothing else."""
        args = argparse.Namespace(settings=None, print=False, dump=False)
        with patch("johomu.cli.list_controls", return_value=[]):
            cli._start_control_supervisor({"controls": {"enabled": True}}, args)


class TestControlCannotBeCombinedWithTheDebuggingModes:
    """`--print` and `--dump` promise to start nothing and actuate nothing. The `--control`
    branch runs before the guards that keep that promise for the supervisor and the MCP
    server, so `--control NAME --print` started a real control loop commanding real devices -
    the loudest possible breach of the quietest flag."""

    @pytest.mark.parametrize(
        "flags",
        [
            pytest.param({"print": True, "dump": False}, id="print"),
            pytest.param({"print": False, "dump": True}, id="dump"),
            pytest.param({"print": True, "dump": True}, id="both"),
        ],
    )
    def test_the_combination_is_refused_before_anything_starts(self, flags, caplog):
        args = argparse.Namespace(settings=None, control="conservatory", heartbeat_fd=None, **flags)
        with patch("johomu.cli.run_control") as ran:
            with caplog.at_level(logging.CRITICAL):
                with pytest.raises(SystemExit) as exit_code:
                    cli._run_control_and_exit(args)
        assert exit_code.value.code == 2
        assert not ran.called, "the control loop was entered despite the refusal"
        assert "--control cannot be combined" in caplog.text

    def test_devices_unreachable_as_it_starts_exits_three_with_one_error_and_no_traceback(self, caplog):
        from johomu.control_process import StartingStateError

        args = argparse.Namespace(settings=None, control="conservatory", heartbeat_fd=None, print=False, dump=False)
        failure = StartingStateError("its devices could not be put in their starting state: bridge unreachable")
        with patch("johomu.cli.run_control", side_effect=failure), caplog.at_level(logging.INFO):
            with pytest.raises(SystemExit) as exit_code:
                cli._run_control_and_exit(args)
        assert exit_code.value.code == 3
        assert [(r.levelname, r.getMessage()) for r in caplog.records] == [
            ("ERROR", f"Control 'conservatory' has not started: {failure!r}")
        ]
        assert not any(r.exc_info for r in caplog.records)

    def test_an_ordinary_control_run_is_unaffected(self):
        """The guard must be the two debugging flags and nothing else."""
        args = argparse.Namespace(settings=None, control="conservatory", heartbeat_fd=None, print=False, dump=False)
        with patch("johomu.cli.run_control") as ran:
            with pytest.raises(SystemExit) as exit_code:
                cli._run_control_and_exit(args)
        assert exit_code.value.code == 0
        assert ran.called


class TestNothingActuatesBeforeStartupValidation:
    """The supervisor spawns children that command real devices. Started before the fatal
    nothing-to-collect check, it actuated heaters and then had them killed a moment later
    when an unusable source configuration exited the process.

    Ordering is asserted directly because nothing else in the suite can see it: both calls
    succeed in isolation, and the defect is only which came first.
    """

    @staticmethod
    def _order_of_startup():
        """Run main far enough to record the order of the three startup steps.

        Returns:
            list: the steps in the order they ran
        """
        order = []
        with (
            patch("johomu.cli.sys.argv", ["johomu"]),
            patch("johomu.cli.johomu.load_settings", return_value={"sources": ["hue"]}),
            patch("johomu.cli._configure_logging_or_exit"),
            patch("johomu.cli._requested_sources", return_value=["hue"]),
            patch("johomu.cli.johomu.expand_sources", return_value=[("hue", None)]),
            patch("johomu.cli._exit_if_nothing_to_collect", side_effect=lambda *a, **k: order.append("validated")),
            patch("johomu.cli._start_control_supervisor", side_effect=lambda *a, **k: order.append("supervisor")),
            patch("johomu.cli.maybe_start_mcp_server", side_effect=lambda *a, **k: order.append("mcp")),
            patch("johomu.cli.run_workers", side_effect=SystemExit(0)),
        ):
            with pytest.raises(SystemExit):
                cli.main()
        return order

    def test_the_supervisor_starts_after_the_nothing_to_collect_check(self):
        order = self._order_of_startup()
        assert order[:2] == ["validated", "supervisor"], f"the supervisor started too early: {order}"

    def test_the_supervisor_still_starts_before_the_mcp_server(self):
        """A client connecting immediately should be told what is running rather than that
        nothing is, so the move must not have pushed it past the server."""
        order = self._order_of_startup()
        assert order.index("supervisor") < order.index("mcp"), f"wrong order: {order}"


class TestShutdownStopsTheThreadBeforeTheDevices:
    """`stop_all` used to be registered with atexit directly, and a signal exits through
    `sys.exit` - which runs atexit handlers while a daemon thread is still going. The main
    thread then walked the children terminating and releasing each one while the supervisor
    thread did the same in `poll()`, and `_release` guards none of it."""

    def test_the_event_is_set_and_the_thread_joined_before_devices_are_made_safe(self):
        """Ordering asserted directly: all three succeed in isolation and only the sequence
        is the defect."""
        order = []

        class _Thread:
            def join(self, timeout=None):
                """Record the join.

                Args:
                    timeout (float or None): ignored
                """
                order.append(f"joined({timeout})")

            def is_alive(self):
                """Report the thread as stopped.

                Returns:
                    bool: False
                """
                return False

        class _Supervisor:
            teardown = "none"

            def teardown_seconds(self):
                """Return a teardown bound for one control.

                Returns:
                    float: seconds
                """
                return 5.0

            def stop_all(self):
                """Record the safe-state pass."""
                order.append("stop_all")

        cli.SHUTDOWN.clear()
        try:
            cli._stop_supervising(_Supervisor(), _Thread())
        finally:
            cli.SHUTDOWN.clear()
        expected = cli.SUPERVISOR_JOIN_MARGIN_SECONDS + 5.0
        assert order == [f"joined({expected})", "stop_all"], order

    def test_the_shutdown_event_is_set_first(self):
        """Joining without asking it to stop would wait out the whole bound every time."""
        seen = []

        class _Thread:
            def join(self, timeout=None):
                """Record whether the event was set by the time the join happened.

                Args:
                    timeout (float or None): ignored
                """
                seen.append(cli.SHUTDOWN.is_set())

            def is_alive(self):
                """Report the thread as stopped.

                Returns:
                    bool: False
                """
                return False

        class _Supervisor:
            teardown = "none"

            def teardown_seconds(self):
                """Return a teardown bound.

                Returns:
                    float: seconds
                """
                return 5.0

            def stop_all(self):
                """Do nothing."""

        cli.SHUTDOWN.clear()
        try:
            cli._stop_supervising(_Supervisor(), _Thread())
        finally:
            cli.SHUTDOWN.clear()
        assert seen == [True], "the thread was joined before it was asked to stop"

    def test_a_wedged_supervisor_still_gets_its_devices_made_safe(self, caplog):
        """The bound exists so a wedged supervisor cannot stop the process exiting, and the
        fallback is to make the devices safe from here anyway - the race is back, but only
        where the alternative is leaving heaters on with certainty rather than by chance."""
        stopped = []

        class _Thread:
            def join(self, timeout=None):
                """Do nothing, as a thread that will not stop.

                Args:
                    timeout (float or None): ignored
                """

            def is_alive(self):
                """Report the thread as still running.

                Returns:
                    bool: True
                """
                return True

        class _Supervisor:
            teardown = "none"

            def teardown_seconds(self):
                """Return a teardown bound.

                Returns:
                    float: seconds
                """
                return 5.0

            def stop_all(self):
                """Record that the safe-state pass ran anyway."""
                stopped.append(True)

        cli.SHUTDOWN.clear()
        try:
            with caplog.at_level(logging.WARNING):
                cli._stop_supervising(_Supervisor(), _Thread())
        finally:
            cli.SHUTDOWN.clear()
        assert stopped == [True]
        assert "did not stop within" in caplog.text

    def test_a_teardown_that_finishes_in_the_extra_wait_is_simply_waited_for(self, caplog):
        """The ordinary slow shutdown: the first deadline was an underestimate, the teardown
        is making progress, and waiting is both safe and correct. Every step of a teardown
        that has started is bounded - a kill cannot be ignored, and each safe-state command
        carries its source's own timeout - so this cannot wait for ever."""
        joins = []

        class _Supervisor:
            def __init__(self):
                """Start out mid-teardown."""
                self.teardown = "running"
                self.children = {"aaa": None}

            def teardown_seconds(self):
                """Return a teardown bound.

                Returns:
                    float: seconds
                """
                return 5.0

            def stop_all(self):
                """Record a walk, which must not happen here."""
                joins.append("stop_all")

        supervisor = _Supervisor()

        class _Thread:
            def join(self, timeout=None):
                """Finish the teardown during the second wait.

                Args:
                    timeout (float or None): ignored
                """
                joins.append(f"join({timeout})")
                if len(joins) > 1:
                    supervisor.teardown = "finished"

            def is_alive(self):
                """Report the thread as still running.

                Returns:
                    bool: True
                """
                return True

        cli.SHUTDOWN.clear()
        try:
            with caplog.at_level(logging.WARNING):
                cli._stop_supervising(supervisor, _Thread())
        finally:
            cli.SHUTDOWN.clear()
        assert "stop_all" not in joins, "the children were walked while the first walk was running"
        assert len(joins) == 2, f"it did not wait a second time: {joins}"
        assert not [record for record in caplog.records if record.levelno >= logging.ERROR]

    def test_a_teardown_that_never_finishes_names_the_controls_it_left(self, caplog):
        """Out of patience rather than out of options. Somebody has to go and look at those
        heaters, so the log has to say which ones."""

        class _Supervisor:
            teardown = "running"
            children = {"conservatory": None, "porch": None}

            def teardown_seconds(self):
                """Return a teardown bound.

                Returns:
                    float: seconds
                """
                return 5.0

            def stop_all(self):
                """Do nothing."""

        class _Thread:
            def join(self, timeout=None):
                """Never finish.

                Args:
                    timeout (float or None): ignored
                """

            def is_alive(self):
                """Report the thread as still running.

                Returns:
                    bool: True
                """
                return True

        cli.SHUTDOWN.clear()
        try:
            with caplog.at_level(logging.WARNING):
                cli._stop_supervising(_Supervisor(), _Thread())
        finally:
            cli.SHUTDOWN.clear()
        assert "'conservatory'" in caplog.text and "'porch'" in caplog.text
        assert [record for record in caplog.records if record.levelno >= logging.ERROR], "this is an error, not a note"

    def test_a_teardown_already_under_way_is_not_walked_a_second_time(self, caplog):
        """The case the fallback used to read as done in. `stop_all` marks itself started
        before it walks the children, and it walks them one at a time with a kill grace each -
        so on any installation with more than one slow device the join expires while the other
        thread is still inside it. Calling `stop_all` again there did nothing at all, under a
        warning saying the devices were being made safe.

        Two threads releasing the same descriptors is the race the join exists to avoid, so
        the answer is to say so rather than to do it twice."""
        stopped = []

        class _Thread:
            def join(self, timeout=None):
                """Do nothing, as a thread still tearing down.

                Args:
                    timeout (float or None): ignored
                """

            def is_alive(self):
                """Report the thread as still running.

                Returns:
                    bool: True
                """
                return True

        class _Supervisor:
            teardown = "running"
            children = {"aaa": None}

            def teardown_seconds(self):
                """Return a teardown bound.

                Returns:
                    float: seconds
                """
                return 5.0

            def stop_all(self):
                """Record a second walk, which must not happen."""
                stopped.append(True)

        cli.SHUTDOWN.clear()
        try:
            with caplog.at_level(logging.WARNING):
                cli._stop_supervising(_Supervisor(), _Thread())
        finally:
            cli.SHUTDOWN.clear()
        assert stopped == [], "the children were walked a second time while the first walk was running"
        assert "still stopping" in caplog.text
        assert "waiting another" in caplog.text, "it must wait for the teardown rather than abandon it"

    def test_the_wait_is_scaled_by_how_many_controls_there_are(self):
        """A fixed bound gave up part way through the teardown it was waiting for, because
        `stop_all` spends up to a kill grace per child in turn."""
        joins = []

        class _Thread:
            def join(self, timeout=None):
                """Record the bound.

                Args:
                    timeout (float or None): ignored
                """
                joins.append(timeout)

            def is_alive(self):
                """Report the thread as stopped.

                Returns:
                    bool: False
                """
                return False

        class _Supervisor:
            teardown = "none"

            def __init__(self, controls):
                """Hold how many controls to bill for.

                Args:
                    controls (int): how many children
                """
                self.controls = controls

            def teardown_seconds(self):
                """Return the bound for that many children.

                Returns:
                    float: seconds
                """
                return 5.0 * self.controls

            def stop_all(self):
                """Do nothing."""

        cli.SHUTDOWN.clear()
        try:
            for controls in (1, 4):
                cli._stop_supervising(_Supervisor(controls), _Thread())
        finally:
            cli.SHUTDOWN.clear()
        assert joins[1] > joins[0], f"four controls got no longer than one: {joins}"
        assert joins[1] - joins[0] == 15.0, joins


class TestControlsStoredButSwitchedOff:
    """The subsystem is off unless switched on, and returning quietly is right for the
    installations that never use it. But somebody who has written a control document and is
    watching for it got nothing at all - no error, no mention of controls, and a service
    collecting normally. Three silent paths, and `--check-config` printing "Configuration OK"
    was the one that sent them looking elsewhere."""

    def test_startup_says_the_documents_will_not_run(self, caplog):
        args = argparse.Namespace(settings=None, print=False, dump=False)
        with patch("johomu.cli.list_controls", return_value=["conservatory_heating"]):
            with caplog.at_level(logging.WARNING):
                assert cli._start_control_supervisor({}, args) is None
        assert "controls.enabled is not true" in caplog.text
        assert "conservatory_heating" in caplog.text, "the operator needs to know which"

    def test_it_says_where_they_are(self, caplog):
        """So the answer is not "somewhere on disk"."""
        args = argparse.Namespace(settings=None, print=False, dump=False)
        with patch("johomu.cli.list_controls", return_value=["conservatory_heating"]):
            with caplog.at_level(logging.WARNING):
                cli._start_control_supervisor({}, args)
        assert "controls" in caplog.text

    def test_an_installation_with_no_controls_stays_quiet(self):
        """The ordinary case, which must not gain a warning it can do nothing about."""
        args = argparse.Namespace(settings=None, print=False, dump=False)
        with patch("johomu.cli.list_controls", return_value=[]):
            with patch("johomu.cli.logging.warning") as warned:
                assert cli._start_control_supervisor({}, args) is None
        assert not warned.called

    def test_the_debugging_modes_stay_quiet_too(self):
        """They promise to start nothing and say nothing about it."""
        args = argparse.Namespace(settings=None, print=True, dump=False)
        with patch("johomu.cli.list_controls", return_value=["conservatory_heating"]) as listed:
            with patch("johomu.cli.logging.warning") as warned:
                assert cli._start_control_supervisor({}, args) is None
        assert not warned.called
        assert not listed.called, "the store was read on a path that does nothing"


class TestCheckConfigWarnsAboutStaleFeedback:
    """The printing, not the rule. The rule has its own tests in tests/test_controls.py, and
    it can be entirely correct while nothing puts it in front of anybody - which is what a
    mutation run found here, against a test named for --check-config that never called it.
    """

    @staticmethod
    def _stored(tmp_path, max_age):
        """Write one control whose feedback outlives its cycle by the given amount.

        Args:
            tmp_path (pathlib.Path): the state directory
            max_age (float): the PID input's max_age

        Returns:
            dict: settings for the stubbed loader
        """
        from tests.test_controls import a_valid_control
        from johomu.controls import save_control

        document = a_valid_control()
        document["output"]["cycle_seconds"] = 60
        document["inputs"][document["controls"]]["max_age"] = max_age
        save_control("conservatory", document)
        return {
            "sources": ["hue", "openmeteo", "carbonintensity"],
            "hue": {"db": "hue_db", "interval": 300},
            "openmeteo": {"db": "weather", "interval": 900},
            "carbonintensity": {"db": "grid", "interval": 1800},
        }

    def _run(self, tmp_path, monkeypatch, capsys, max_age):
        """Run --check-config over that control and return what it printed.

        Args:
            tmp_path (pathlib.Path): the state directory
            monkeypatch (pytest.MonkeyPatch): to point the state directory
            capsys (pytest.CaptureFixture): to read stderr
            max_age (float): the PID input's max_age

        Returns:
            str: everything written to stderr
        """
        monkeypatch.setenv("STATE_DIRECTORY", str(tmp_path))
        settings = self._stored(tmp_path, max_age)
        with (
            patch("johomu.cli.signal.signal"),
            patch("johomu.cli.johomu.load_settings", return_value=settings),
            patch("johomu.cli.johomu.validate_settings"),
            patch("johomu.cli.sys.argv", ["johomu", "--check-config"]),
        ):
            with pytest.raises(SystemExit) as exit_code:
                cli.main()
        assert exit_code.value.code == 0, "a warning must not fail the check"
        return capsys.readouterr().err

    def test_it_reaches_stderr(self, tmp_path, monkeypatch, capsys):
        printed = self._run(tmp_path, monkeypatch, capsys, 900)
        assert "Warning:" in printed
        assert "conservatory" in printed and "max_age" in printed

    def test_and_says_nothing_when_the_feedback_keeps_up(self, tmp_path, monkeypatch, capsys):
        printed = self._run(tmp_path, monkeypatch, capsys, 60)
        assert "Warning:" not in printed


class TestCheckConfigNamesWhatIsInThe70Layout:
    """A document in the 7.0 layout still passes --check-config, and the check says, once per key
    at its old location, where that key now belongs: the hand editor's only guide to converting
    it."""

    def test_each_moved_key_is_named_once_and_the_check_passes(self, tmp_path, monkeypatch, capsys):
        from tests.test_controls import a_valid_control
        from johomu.controls import save_control

        monkeypatch.setenv("STATE_DIRECTORY", str(tmp_path))
        current = a_valid_control()
        old = {key: value for key, value in current.items() if key not in ("controls", "acting")}
        old["pid"] = {"input": current["controls"], **current["pid"]}
        old["enable_when"] = current["acting"]["when"]
        old["safe_state"] = current["acting"]["safe_state"]
        old["active_period"] = current["acting"]["period"]
        save_control("conservatory", old)
        settings = {
            "sources": ["hue", "openmeteo", "carbonintensity"],
            "hue": {"db": "hue_db", "interval": 300},
            "openmeteo": {"db": "weather", "interval": 900},
            "carbonintensity": {"db": "grid", "interval": 1800},
        }
        with (
            patch("johomu.cli.signal.signal"),
            patch("johomu.cli.johomu.load_settings", return_value=settings),
            patch("johomu.cli.johomu.validate_settings"),
            patch("johomu.cli.sys.argv", ["johomu", "--check-config"]),
        ):
            with pytest.raises(SystemExit) as exit_code:
                cli.main()
        assert exit_code.value.code == 0, "a document in the 7.0 layout runs, so it must not fail the check"
        printed = capsys.readouterr().err
        for old_key, new_key in (
            ("pid.input", "controls"),
            ("enable_when", "acting.when"),
            ("safe_state", "acting.safe_state"),
            ("active_period", "acting.period"),
        ):
            line = f"{old_key} was read from where a 7.0 document put it; move it to {new_key}"
            assert printed.count(line) == 1, (line, printed)


class TestCollectingAForecast:
    """A forecast failure must never become the source's failure: the reading it exists to
    collect has been written, so no backoff, no unhealthy heartbeat, one log line."""

    @staticmethod
    def _handler(forecast):
        handler = MagicMock(STREAMING=False, instance=None, worker_label="openmeteo")
        handler.get_data.return_value = {"temperature_2m": 9.4}
        handler.source_settings = {"interval": 900}
        if isinstance(forecast, Exception):
            handler.get_forecast.side_effect = forecast
        else:
            handler.get_forecast.return_value = forecast
        return handler

    @pytest.fixture(autouse=True)
    def _fresh_problems(self, monkeypatch):
        monkeypatch.setattr(cli, "_FORECAST_PROBLEMS", cli.RepeatingProblem())

    def test_points_are_sent_after_the_reading(self):
        handler = self._handler([(1795546800, {"temperature_2m_forecast_3h": 8.4})])
        args = SimpleNamespace(print=False, dump=False, settings=None)
        assert cli.collect_source_data("openmeteo", args, handler) == 900
        assert [call[0] for call in handler.method_calls if call[0] in ("send_data", "send_forecast")] == [
            "send_data",
            "send_forecast",
        ]
        handler.send_forecast.assert_called_once_with([(1795546800, {"temperature_2m_forecast_3h": 8.4})])

    def test_a_failed_forecast_keeps_the_interval_and_is_said_once(self, caplog):
        handler = self._handler(SourceConnectionError("Could not fetch the Open-Meteo forecast: no route"))
        args = SimpleNamespace(print=False, dump=False, settings=None)
        with caplog.at_level(logging.DEBUG):
            for _ in range(3):
                assert cli.collect_source_data("openmeteo", args, handler) == 900
        warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
        assert [r.getMessage() for r in warnings] == [
            "Could not collect the forecast for 'openmeteo': Could not fetch the Open-Meteo forecast: no route"
        ]
        assert handler.send_data.call_count == 3
        handler.send_forecast.assert_not_called()

    def test_a_forecast_not_published_is_said_once_a_day(self, caplog, monkeypatch):
        """A standing state, not an outage: said again daily rather than hourly, so its
        ending is noticed without it filling the log."""
        from johomu.exceptions import NotPublishedError

        now = [0.0]
        monkeypatch.setattr(cli, "_FORECAST_PROBLEMS", cli.RepeatingProblem(clock=lambda: now[0]))
        handler = self._handler(NotPublishedError("Octopus publishes no unit rates ahead from 2026-12-10T08:00:00Z"))
        args = SimpleNamespace(print=False, dump=False, settings=None)
        with caplog.at_level(logging.WARNING):
            for _ in range(48):
                cli.collect_source_data("openmeteo", args, handler)
                now[0] += 1800
        assert len(caplog.records) == 1
        now[0] += 1
        with caplog.at_level(logging.WARNING):
            cli.collect_source_data("openmeteo", args, handler)
        assert len(caplog.records) == 2

    def test_any_other_forecast_failure_is_still_said_again_hourly(self, caplog, monkeypatch):
        """Only a standing state waits a day: an outage is said again after the hour."""
        now = [0.0]
        monkeypatch.setattr(cli, "_FORECAST_PROBLEMS", cli.RepeatingProblem(clock=lambda: now[0]))
        handler = self._handler(SourceConnectionError("Could not fetch the Open-Meteo forecast: no route"))
        args = SimpleNamespace(print=False, dump=False, settings=None)
        with caplog.at_level(logging.WARNING):
            cli.collect_source_data("openmeteo", args, handler)
            now[0] += 3601
            cli.collect_source_data("openmeteo", args, handler)
        assert len(caplog.records) == 2

    def test_recovery_is_said(self, caplog):
        handler = self._handler(SourceConnectionError("down"))
        args = SimpleNamespace(print=False, dump=False, settings=None)
        cli.collect_source_data("openmeteo", args, handler)
        handler.get_forecast.side_effect = None
        handler.get_forecast.return_value = []
        with caplog.at_level(logging.INFO):
            cli.collect_source_data("openmeteo", args, handler)
        assert any("Collecting the forecast for 'openmeteo' again" in r.getMessage() for r in caplog.records)

    def test_print_mode_prints_the_forecast_rather_than_sending_it(self, capsys):
        handler = self._handler([(1795546800, {"temperature_2m_forecast_3h": 8.4})])
        args = SimpleNamespace(print=True, dump=False, settings=None)
        cli.collect_source_data("openmeteo", args, handler)
        blobs = [json.loads(chunk) for chunk in capsys.readouterr().out.replace("}\n{", "}\x00{").split("\x00")]
        assert blobs[1]["source"] == "openmeteo forecast"
        assert blobs[1]["data"] == [{"time": 1795546800, "data": {"temperature_2m_forecast_3h": 8.4}}]
        handler.send_forecast.assert_not_called()


class TestCollectingSidePoints:
    """Side measurements are written after the reading, and a failure of them is never the source's."""

    def _handler(self, points=None, fails=None):
        handler = MagicMock()
        handler.worker_label = "octopus"
        if fails is not None:
            handler.get_side_points.side_effect = fails
        else:
            handler.get_side_points.return_value = points or []
        return handler

    def test_points_are_handed_to_the_writer(self):
        points = [("octopus_completed_dispatches,source=octopus_energy ", 1, {"delta_kwh": -1.0})]
        handler = self._handler(points)
        cli.collect_side_points(SimpleNamespace(print=False), handler)
        handler.send_side_points.assert_called_once_with(points)

    def test_printed_with_each_point_s_measurement(self, capsys):
        handler = self._handler([("octopus_completed_dispatches,source=octopus_energy ", 1, {"delta_kwh": -1.0})])
        cli.collect_side_points(SimpleNamespace(print=True), handler)
        printed = json.loads(capsys.readouterr().out)
        assert printed["source"] == "octopus side measurements"
        assert printed["data"] == [
            {"measurement": "octopus_completed_dispatches", "time": 1, "data": {"delta_kwh": -1.0}}
        ]
        handler.send_side_points.assert_not_called()

    def test_a_failure_is_said_once_and_not_raised(self, caplog):
        from johomu.exceptions import SourceConnectionError

        handler = self._handler(fails=SourceConnectionError("Octopus is down"))
        with caplog.at_level(logging.WARNING):
            cli.collect_side_points(SimpleNamespace(print=False), handler)
            cli.collect_side_points(SimpleNamespace(print=False), handler)
        said = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
        assert said == ["Could not collect the side measurements for 'octopus': Octopus is down"]
        handler.send_side_points.assert_not_called()
        cli._SIDE_PROBLEMS.cleared("octopus", "reset")

    def test_collecting_a_source_collects_them_after_the_reading(self):
        handler = self._handler()
        handler.source_settings = {"interval": 300}
        order = []
        handler.send_data.side_effect = lambda *a, **k: order.append("reading")
        handler.get_side_points.side_effect = lambda: order.append("side") or []
        handler.get_forecast.return_value = []
        cli.collect_source_data("octopus", SimpleNamespace(print=False), handler)
        assert order == ["reading", "side"]


#: A summer Monday at 11:00 UTC, which is 12:00 in London.
_JUNE_NOON = calendar.timegm((2026, 6, 1, 11, 0, 0))

#: 03:17 BST the next morning, and the morning after: 02:17 UTC.
_NEXT_0317 = calendar.timegm((2026, 6, 2, 2, 17, 0))
_FOLLOWING_0317 = calendar.timegm((2026, 6, 3, 2, 17, 0))


def _in_london(earliest, at):
    """Return ``next_collection_time`` in London, so a test does not depend on the CI zone.

    Args:
        earliest (float): the epoch time the interval has passed at
        at (str or None): the ``at`` setting

    Returns:
        float: the epoch time to collect at
    """
    return next_collection_time(earliest, at, zoneinfo.ZoneInfo("Europe/London"))


def _scheduled_handler(at, interval=82800):
    """Return a polled handler whose settings name a time of day.

    Args:
        at (str or None): the ``at`` setting, or None to leave it out
        interval (int): the interval

    Returns:
        MagicMock: the handler
    """
    handler = MagicMock(STREAMING=False, instance=None)
    handler.source_settings = {"interval": interval} if at is None else {"interval": interval, "at": at}
    handler.get_data.return_value = {"download": 1}
    return handler


class TestCollectingAtATimeOfDay:
    """A polled source with ``at`` waits for that local time once its interval has passed."""

    ARGS = SimpleNamespace(print=False, dump=False, settings=None)

    def _run_worker(self, handler, sleeps, last_activity=None, start_delay=0):
        """Run the multi-source worker until the sleeps run out, recording each sleep.

        Args:
            handler (MagicMock): the handler get_class returns
            sleeps (int): how many sleeps to allow before stopping the worker
            last_activity (dict or None): the watchdog's stamp map
            start_delay (int): the worker's stagger

        Returns:
            list: what each sleep was asked for, in order
        """
        asked = []

        def sleep(_control, seconds):
            asked.append(seconds)
            if len(asked) > sleeps:
                raise KeyboardInterrupt

        with (
            patch("johomu.cli.johomu.get_class", return_value=handler),
            patch("johomu.cli.time.time", return_value=_JUNE_NOON),
            patch("johomu.cli._pause", side_effect=sleep),
            patch("johomu.cli.next_collection_time", side_effect=_in_london),
            patch("johomu.cli.send_heartbeat"),
        ):
            worker = cli.create_source_worker(("speedtest", None), start_delay, self.ARGS, set(), last_activity)
            with pytest.raises(KeyboardInterrupt):
                worker()
        return asked

    def test_startup_waits_for_the_time_of_day(self):
        handler = _scheduled_handler("03:17")
        asked = self._run_worker(handler, sleeps=0)
        assert asked == [_NEXT_0317 - _JUNE_NOON]
        handler.get_data.assert_not_called()

    def test_the_wait_for_the_first_collection_is_logged(self, caplog):
        """A wait of most of a day otherwise looks exactly like a hang."""
        handler = _scheduled_handler("03:17")
        handler.worker_label = "speedtest"
        with caplog.at_level("INFO"):
            self._run_worker(handler, sleeps=0)
        assert (
            f"'speedtest' collects at '03:17' local time; the first collection is at {cli._local_time(_NEXT_0317)}"
        ) in caplog.text

    def test_minutes_past_the_hour_wait_for_that_minute(self):
        asked = self._run_worker(_scheduled_handler("*:05", interval=3000), sleeps=0)
        assert asked == [5 * 60]

    def test_the_next_collection_is_the_next_slot_once_the_interval_has_passed(self):
        """Collected at the slot, then armed interval seconds after it started: 82800 seconds
        after 03:17 is 02:17, so the next is 03:17 the following morning."""
        handler = _scheduled_handler("03:17")
        # Noon when the worker schedules its first collection, the slot from then on.
        times = iter([_JUNE_NOON])
        asked = []

        def sleep(_control, seconds):
            asked.append(seconds)
            if len(asked) > 1:
                raise KeyboardInterrupt

        with (
            patch("johomu.cli.johomu.get_class", return_value=handler),
            patch("johomu.cli.time.time", side_effect=lambda: next(times, _NEXT_0317)),
            patch("johomu.cli._pause", side_effect=sleep),
            patch("johomu.cli.next_collection_time", side_effect=_in_london),
            patch("johomu.cli.send_heartbeat"),
        ):
            worker = cli.create_source_worker(("speedtest", None), 0, self.ARGS, set())
            with pytest.raises(KeyboardInterrupt):
                worker()
        handler.get_data.assert_called_once()
        assert asked[1] == _FOLLOWING_0317 - _NEXT_0317

    @pytest.mark.parametrize("interval,expected", [(86400, 2 * 86400), (82800, 86400)])
    def test_the_interval_counts_from_when_the_collection_started(self, interval, expected):
        """A collection starts a moment after its slot, so an interval of exactly a day arms
        the next one just after the following slot, and it collects every other day."""
        handler = _scheduled_handler("03:17", interval=interval)
        times = iter([_JUNE_NOON])
        asked = []

        def sleep(_control, seconds):
            asked.append(seconds)
            if len(asked) > 1:
                raise KeyboardInterrupt

        with (
            patch("johomu.cli.johomu.get_class", return_value=handler),
            patch("johomu.cli.time.time", side_effect=lambda: next(times, _NEXT_0317 + 1)),
            patch("johomu.cli._pause", side_effect=sleep),
            patch("johomu.cli.next_collection_time", side_effect=_in_london),
            patch("johomu.cli.send_heartbeat"),
        ):
            worker = cli.create_source_worker(("speedtest", None), 0, self.ARGS, set())
            with pytest.raises(KeyboardInterrupt):
                worker()
        assert asked[1] == _NEXT_0317 + expected - (_NEXT_0317 + 1)

    def test_the_watchdog_counts_from_the_next_slot_after_a_collection(self):
        handler = _scheduled_handler("03:17")
        last_activity = {}
        times = iter([_JUNE_NOON])
        asked = []

        def sleep(_control, seconds):
            asked.append(seconds)
            if len(asked) > 1:
                raise KeyboardInterrupt

        with (
            patch("johomu.cli.johomu.get_class", return_value=handler),
            patch("johomu.cli.time.time", side_effect=lambda: next(times, _NEXT_0317)),
            patch("johomu.cli._pause", side_effect=sleep),
            patch("johomu.cli.next_collection_time", side_effect=_in_london),
            patch("johomu.cli.send_heartbeat"),
        ):
            worker = cli.create_source_worker(("speedtest", None), 0, self.ARGS, set(), last_activity)
            with pytest.raises(KeyboardInterrupt):
                worker()
        assert last_activity[("speedtest", None)] == _FOLLOWING_0317

    def test_a_failure_is_retried_with_backoff_not_at_the_next_slot(self):
        handler = _scheduled_handler("03:17")
        handler.get_data.side_effect = SourceConnectionError("speedtest server unreachable")
        asked = self._run_worker(handler, sleeps=2)
        assert asked[0] == _NEXT_0317 - _JUNE_NOON
        assert asked[1:] == [cli.get_backoff_delay(1), cli.get_backoff_delay(2)]

    @pytest.mark.parametrize("at", [None, "*"])
    def test_without_a_time_of_day_collection_is_as_it_always_was(self, at):
        """At startup, after the stagger, and then every interval from the last scheduled time."""
        handler = _scheduled_handler(at, interval=300)
        asked = self._run_worker(handler, sleeps=1, start_delay=20)
        assert asked == [20, 320]
        handler.get_data.assert_called_once()

    def test_the_watchdog_counts_a_wait_for_the_slot_as_progress(self):
        last_activity = {}
        self._run_worker(_scheduled_handler("03:17"), sleeps=0, last_activity=last_activity)
        assert last_activity[("speedtest", None)] == _NEXT_0317
        settings = {"speedtest": {"interval": 82800, "at": "03:17"}}
        stalled = set()
        with patch("johomu.cli.time.time", return_value=_NEXT_0317 - 60):
            cli.check_for_stalled_sources([("speedtest", None)], set(), last_activity, stalled, settings)
        assert stalled == set()

    def test_the_watchdog_still_flags_a_collection_that_hangs(self, caplog):
        last_activity = {}
        self._run_worker(_scheduled_handler("03:17"), sleeps=0, last_activity=last_activity)
        threshold = 82800 * cli.STALL_INTERVAL_MULTIPLIER
        settings = {"speedtest": {"interval": 82800, "at": "03:17"}}
        stalled = set()
        with caplog.at_level("CRITICAL"), patch("johomu.cli.time.time", return_value=_NEXT_0317 + threshold + 1):
            cli.check_for_stalled_sources([("speedtest", None)], set(), last_activity, stalled, settings)
        assert stalled == {("speedtest", None)}
        assert "'speedtest' has not completed a cycle" in caplog.text

    def test_the_single_worker_waits_for_the_time_of_day_too(self):
        handler = _scheduled_handler("03:17")
        handler.get_data.side_effect = KeyboardInterrupt
        asked = []
        with (
            patch("johomu.cli.johomu.get_class", return_value=handler),
            patch("johomu.cli.time.time", return_value=_JUNE_NOON),
            patch("johomu.cli.time.sleep", side_effect=asked.append),
            patch("johomu.cli.next_collection_time", side_effect=_in_london),
        ):
            with pytest.raises(KeyboardInterrupt):
                cli.run_one_worker(("speedtest", None), self.ARGS)
        assert asked == [_NEXT_0317 - _JUNE_NOON]

    def test_check_config_refuses_a_malformed_time(self, tmp_path, capsys):
        """End to end through the real validation, as an operator meets it."""
        settings_path = tmp_path / "settings.yaml"
        write_settings_text(
            settings_path,
            """
sources:
  - "speedtest"
influx:
  url: "http://influx.example.com:8086"
  user: "u"
  password: "p"
speedtest:
  db: speedtest_db
  interval: 82800
  at: 23:59
""",
        )
        with (
            patch("johomu.cli.signal.signal"),
            patch("johomu.cli.sys.argv", ["johomu", "--check-config", "--settings", str(settings_path)]),
        ):
            with pytest.raises(SystemExit) as caught:
                cli.main()
        assert caught.value.code == 1
        assert 'speedtest.at must be quoted, as one of "*", "*:MM" or "HH:MM" in local time (got 1439)' in (
            capsys.readouterr().err
        )
