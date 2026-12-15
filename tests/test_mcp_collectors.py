"""The collector-settings tools: what they show, what they refuse, and that a change takes effect.

The files are real throughout, because what decides whether a setting can be read or changed is
which file it is stored in, and a test that mocked the files would be testing the mock.
"""

__author__ = "Gavin Lucas"
__copyright__ = "Copyright (C) 2026 Gavin Lucas"
__license__ = "MIT"

import copy
import logging
import os
import stat
import threading
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import anyio
import pytest
import yaml
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import CallToolResult

from johomu import cli
from johomu.exceptions import ConfigError, ToolParamError
from johomu.general import load_settings, validate_settings
from johomu.mcp_collectors import _get_result, _merge_patch, _update_result, register_collector_tools
from tests.harness.settings_files import write_settings

DOCUMENT = {
    "enforce_permissions": False,
    "influx": {"url": "http://influx.example:8086", "user": "u", "password": "influx-password"},
    "collectors": {"mcp_write": True},
    "sources": ["openmeteo", "carbonintensity"],
    "openmeteo": {"db": "weather", "interval": 900, "latitude": 51.5, "longitude": -0.1},
    "carbonintensity": {"db": "grid", "interval": 1800},
}


class Installation(SimpleNamespace):
    """A settings file, its collector settings, and the merged settings read from them."""

    def stored(self):
        """Return what ``collectors.yaml`` holds now.

        Returns:
            dict: its parsed contents
        """
        with open(self.collectors, encoding="utf8") as handle:
            return yaml.safe_load(handle)

    def text(self):
        """Return ``collectors.yaml`` as written.

        Returns:
            str: its contents
        """
        with open(self.collectors, encoding="utf8") as handle:
            return handle.read()


@pytest.fixture
def installation(tmp_path, monkeypatch):
    """An installation with two collectors and changes allowed."""
    monkeypatch.delenv("STATE_DIRECTORY", raising=False)
    settings_file = str(tmp_path / "settings.yaml")
    collectors = write_settings(settings_file, copy.deepcopy(DOCUMENT))
    return Installation(
        settings_file=settings_file, collectors=collectors, settings=load_settings(settings_file, report=False)
    )


class FakePool:
    """A pool that answers a reload request at once, as the caller says it should."""

    def __init__(self, outcome=None, answers=True):
        self.outcome = outcome or {"applied": True, "started": [], "rebuilt": [], "stopped": [], "notes": []}
        self.answers = answers
        self.requests = 0

    def request_reload(self):
        self.requests += 1
        request = cli.ReloadRequest()
        if self.answers:
            request.finish(self.outcome)
        return request


class TestReadingTheCollectorSettings:
    def test_only_the_collector_settings_are_returned(self, installation):
        result = _get_result(installation.settings, installation.settings_file)
        assert result["settings"] == {key: DOCUMENT[key] for key in ("sources", "openmeteo", "carbonintensity")}
        assert "influx-password" not in str(result)
        assert result["file"] == installation.collectors

    def test_a_fixed_setting_pasted_into_the_file_is_named_and_never_shown(self, installation):
        document = installation.stored()
        document["influx"] = {"password": "pasted-secret"}
        document["openmeteo"]["mcp_read_write"] = True
        with open(installation.collectors, "w", encoding="utf8") as handle:
            yaml.safe_dump(document, handle)
        result = _get_result(installation.settings, installation.settings_file)
        assert "pasted-secret" not in str(result)
        assert "influx" not in result["settings"]
        assert "mcp_read_write" not in result["settings"]["openmeteo"]
        assert sorted(result["fixed_settings_in_file"]) == ["influx", "openmeteo.mcp_read_write"]

    def test_an_empty_section_is_kept_through_a_change(self, installation):
        """The example ships controls: with every key commented out, which reads as None."""
        with open(installation.collectors, "a", encoding="utf8") as handle:
            handle.write("controls:\n")
        assert _get_result(installation.settings, installation.settings_file)["settings"]["controls"] is None
        _update_result({"openmeteo": {"interval": 300}}, installation.settings, installation.settings_file, FakePool())
        assert "controls" in installation.stored() and installation.stored()["controls"] is None

    def test_a_section_holding_only_fixed_settings_is_not_reported_as_empty(self, installation):
        with open(installation.collectors, "a", encoding="utf8") as handle:
            handle.write("hue:\n  host: pasted.example\n")
        result = _get_result(installation.settings, installation.settings_file)
        assert "hue" not in result["settings"]
        assert result["fixed_settings_in_file"] == ["hue.host"]

    def test_the_settings_in_use_are_reported_in_effect(self, installation):
        assert _get_result(installation.settings, installation.settings_file)["in_effect"] is True

    def test_a_file_changed_since_it_was_applied_is_reported_not_in_effect(self, installation):
        document = installation.stored()
        document["openmeteo"]["interval"] = 60
        with open(installation.collectors, "w", encoding="utf8") as handle:
            yaml.safe_dump(document, handle)
        result = _get_result(installation.settings, installation.settings_file)
        assert result["in_effect"] is False
        assert "next restart" in result["reason"]

    def test_a_file_that_would_be_refused_says_why(self, installation):
        document = installation.stored()
        document["openmeteo"]["interval"] = "often"
        with open(installation.collectors, "w", encoding="utf8") as handle:
            yaml.safe_dump(document, handle)
        result = _get_result(installation.settings, installation.settings_file)
        assert result["in_effect"] is False
        assert "openmeteo.interval" in result["reason"]

    def test_whether_changes_are_allowed_is_reported_with_the_setting(self, installation):
        assert _get_result(installation.settings, installation.settings_file)["writable"] is True
        settings = {**installation.settings, "collectors": {}}
        result = _get_result(settings, installation.settings_file)
        assert result["writable"] is False
        assert "collectors.mcp_write: true" in result["to_allow_changes"]
        assert installation.settings_file in result["to_allow_changes"]

    def test_what_can_be_changed_is_listed(self, installation):
        changeable = _get_result(installation.settings, installation.settings_file)["changeable"]
        assert "sources" in changeable["top_level"]
        assert "interval" in changeable["sections"]["openmeteo"]
        assert "user" not in changeable["sections"]["hue"]


class TestAChangeThatIsAccepted:
    def test_the_change_is_stored_applied_and_reported(self, installation):
        pool = FakePool({"applied": True, "started": [], "rebuilt": ["openmeteo"], "stopped": [], "notes": []})
        result = _update_result(
            {"openmeteo": {"interval": 300}}, installation.settings, installation.settings_file, pool
        )
        assert result == {
            "changed": [{"setting": "openmeteo.interval", "from": 900, "to": 300}],
            "in_effect": True,
            "started": [],
            "restarted": ["openmeteo"],
            "stopped": [],
        }
        assert installation.stored()["openmeteo"]["interval"] == 300
        assert pool.requests == 1

    def test_each_changed_setting_is_logged_with_its_old_and_new_value(self, installation, caplog):
        caplog.set_level(logging.INFO)
        _update_result(
            {"openmeteo": {"interval": 300, "timeout": 20}, "carbonintensity": {"interval": 600}},
            installation.settings,
            installation.settings_file,
            FakePool(),
        )
        lines = [r.getMessage() for r in caplog.records if "changed collector setting" in r.getMessage()]
        assert lines == [
            "MCP client changed collector setting carbonintensity.interval from 1800 to 600",
            "MCP client changed collector setting openmeteo.interval from 900 to 300",
            "MCP client changed collector setting openmeteo.timeout from None to 20",
        ]

    def test_null_removes_a_setting_and_a_list_is_replaced_whole(self, installation):
        _update_result(
            {"sources": ["openmeteo"], "carbonintensity": None},
            installation.settings,
            installation.settings_file,
            FakePool(),
        )
        stored = installation.stored()
        assert stored["sources"] == ["openmeteo"]
        assert "carbonintensity" not in stored

    def test_the_rest_of_a_section_is_left_alone(self, installation):
        _update_result({"openmeteo": {"interval": 300}}, installation.settings, installation.settings_file, FakePool())
        assert installation.stored()["openmeteo"] == {**DOCUMENT["openmeteo"], "interval": 300}

    def test_the_file_keeps_its_permissions_and_gains_a_header(self, installation):
        os.chmod(installation.collectors, 0o640)
        _update_result({"openmeteo": {"interval": 300}}, installation.settings, installation.settings_file, FakePool())
        assert stat.S_IMODE(os.stat(installation.collectors).st_mode) == 0o640
        assert installation.text().startswith("# Collector settings, last written by an MCP client.")
        assert "example_collectors.yaml" in installation.text()
        leftovers = [name for name in os.listdir(os.path.dirname(installation.collectors)) if name.startswith(".")]
        assert leftovers == []

    def test_changing_nothing_writes_nothing_and_asks_for_no_reload(self, installation):
        before = os.stat(installation.collectors).st_mtime_ns
        pool = FakePool()
        result = _update_result(
            {"openmeteo": {"interval": 900}}, installation.settings, installation.settings_file, pool
        )
        assert result == {"changed": [], "in_effect": True}
        assert os.stat(installation.collectors).st_mtime_ns == before
        assert pool.requests == 0

    def test_a_note_from_the_mcp_server_is_passed_on(self, installation):
        note = "what the MCP server offers changes"
        pool = FakePool(
            {"applied": True, "started": [], "rebuilt": [], "stopped": ["carbonintensity"], "notes": [note]}
        )
        result = _update_result({"sources": ["openmeteo"]}, installation.settings, installation.settings_file, pool)
        assert result["notes"] == [note]


class TestAFixedSettingIsRefused:
    @pytest.mark.parametrize(
        "changes",
        [
            {"influx": {"url": "http://attacker.example"}},
            {"influx": None},
            {"hue": {"host": "attacker.example"}},
            {"openmeteo": {"mcp_read_write": True}},
            {"collectors": {"mcp_write": False}},
            {"mcp": {"public_url": "https://attacker.example"}},
            {"enforce_permissions": True},
            {"openmeteo": 5},
        ],
    )
    def test_nothing_is_written_and_no_reload_is_asked_for(self, installation, changes):
        before = installation.text()
        pool = FakePool()
        with pytest.raises(ToolParamError, match="fixed and cannot be changed from here"):
            _update_result(changes, installation.settings, installation.settings_file, pool)
        assert installation.text() == before
        assert pool.requests == 0

    def test_a_file_already_holding_a_fixed_setting_is_not_rewritten(self, installation):
        document = installation.stored()
        document["influx"] = {"password": "pasted-secret"}
        with open(installation.collectors, "w", encoding="utf8") as handle:
            yaml.safe_dump(document, handle)
        before = installation.text()
        with pytest.raises(ToolParamError, match="holds fixed settings") as caught:
            _update_result({"openmeteo": {"interval": 300}}, installation.settings, installation.settings_file, None)
        assert "pasted-secret" not in str(caught.value)
        assert installation.text() == before


class TestAChangeThatFailsTheChecks:
    def _refused(self, installation, changes, match):
        before = installation.text()
        pool = FakePool()
        with pytest.raises(ToolParamError, match=match):
            _update_result(changes, installation.settings, installation.settings_file, pool)
        assert installation.text() == before
        assert pool.requests == 0

    def test_an_invalid_value_is_refused_saying_what_is_wrong(self, installation):
        self._refused(installation, {"openmeteo": {"interval": "often"}}, "openmeteo.interval")

    def test_a_source_with_its_required_settings_missing_is_refused(self, installation):
        self._refused(installation, {"sources": ["openmeteo", "speedtest"]}, "speedtest")

    def test_leaving_nothing_to_collect_is_accepted(self, installation):
        """The MCP server keeps the service up with no collectors, so one can be added again."""
        pool = FakePool()
        _update_result({"sources": []}, installation.settings, installation.settings_file, pool)
        assert yaml.safe_load(installation.text())["sources"] == []
        assert pool.requests == 1

    def test_a_change_that_is_not_a_mapping_is_refused(self, installation):
        self._refused(installation, {}, "at least one collector setting")

    def test_stranding_a_stored_control_is_refused(self, installation):
        settings = {**installation.settings, "controls": {"enabled": True}}

        def controls_check(_settings_file, merged):
            if "carbonintensity" not in merged["sources"]:
                return ["control 'x': reads carbonintensity"], []
            return [], []

        with (
            patch("johomu.mcp_collectors.controls_enabled", return_value=True),
            patch("johomu.mcp_collectors.stored_control_problems", side_effect=controls_check),
        ):
            before = installation.text()
            with pytest.raises(ToolParamError, match="stored control unable to start"):
                _update_result({"sources": ["openmeteo"]}, settings, installation.settings_file, FakePool())
            assert installation.text() == before

    def test_a_control_already_broken_does_not_block_every_change(self, installation):
        def controls_check(_settings_file, _merged):
            return ["control 'x': is broken anyway"], []

        with (
            patch("johomu.mcp_collectors.controls_enabled", return_value=True),
            patch("johomu.mcp_collectors.stored_control_problems", side_effect=controls_check),
        ):
            result = _update_result(
                {"openmeteo": {"interval": 300}}, installation.settings, installation.settings_file, FakePool()
            )
        assert result["in_effect"] is True

    def test_mending_one_broken_control_is_not_refused_for_another_left_broken(self, installation):
        def controls_check(_settings_file, merged):
            problems = ["control 'b': is broken anyway"]
            if merged["openmeteo"]["interval"] != 300:
                problems.insert(0, "control 'a': needs openmeteo every 300 seconds")
            return problems, []

        with (
            patch("johomu.mcp_collectors.controls_enabled", return_value=True),
            patch("johomu.mcp_collectors.stored_control_problems", side_effect=controls_check),
        ):
            result = _update_result(
                {"openmeteo": {"interval": 300}}, installation.settings, installation.settings_file, FakePool()
            )
        assert result["in_effect"] is True

    def test_only_the_problem_the_change_adds_is_named(self, installation):
        def controls_check(_settings_file, merged):
            problems = ["control 'b': is broken anyway"]
            if "carbonintensity" not in merged["sources"]:
                problems.append("control 'a': reads carbonintensity")
            return problems, []

        with (
            patch("johomu.mcp_collectors.controls_enabled", return_value=True),
            patch("johomu.mcp_collectors.stored_control_problems", side_effect=controls_check),
        ):
            with pytest.raises(ToolParamError, match="reads carbonintensity") as caught:
                _update_result(
                    {"sources": ["openmeteo"]}, installation.settings, installation.settings_file, FakePool()
                )
        assert "broken anyway" not in str(caught.value)

    def test_a_reload_part_way_through_a_call_cannot_mix_two_generations(self, installation):
        from johomu.mcpserver import LiveSettings

        live = LiveSettings(installation.settings)
        snapshot = live.snapshot()
        live.replace({"sources": []})
        assert snapshot["sources"] == ["openmeteo", "carbonintensity"]


class TestWhenTheChangeCannotBeApplied:
    def test_a_refusal_by_the_pool_puts_the_file_back(self, installation):
        before = installation.stored()
        pool = FakePool({"applied": False, "error": "the settings cannot be used: something changed underneath"})
        result = _update_result(
            {"openmeteo": {"interval": 300}}, installation.settings, installation.settings_file, pool
        )
        assert result["in_effect"] is False
        assert "put back" in result["reason"]
        assert "something changed underneath" in result["reason"]
        assert installation.stored() == before

    def test_a_pool_that_does_not_answer_is_reported_as_not_yet_in_effect(self, installation):
        with patch("johomu.mcp_collectors.RELOAD_WAIT_SECONDS", 0.01):
            result = _update_result(
                {"openmeteo": {"interval": 300}},
                installation.settings,
                installation.settings_file,
                FakePool(answers=False),
            )
        assert result["in_effect"] is False
        assert "did not confirm" in result["reason"]
        assert installation.stored()["openmeteo"]["interval"] == 300

    def test_without_a_pool_the_change_applies_at_the_next_restart(self, installation):
        result = _update_result(
            {"openmeteo": {"interval": 300}}, installation.settings, installation.settings_file, None
        )
        assert result["in_effect"] is False
        assert "next restart" in result["reason"]


class TestARealPoolAppliesTheChange:
    def test_only_the_changed_collector_is_restarted_and_the_change_is_in_effect(self, installation):
        args = SimpleNamespace(print=False, dump=False, settings=installation.settings_file, source=None)
        settings = installation.settings
        with (
            patch("johomu.cli.create_source_worker", return_value=MagicMock()),
            patch("johomu.cli.spawn_source_thread", side_effect=lambda worker: MagicMock()),
        ):
            pool = cli.WorkerPool(cli.johomu.expand_sources(settings["sources"], settings), args, 10, settings)
            pool.start()
            stop = threading.Event()

            def run_pool():
                while not stop.is_set():
                    pool._apply_reload_requests()
                    stop.wait(0.01)

            runner = threading.Thread(target=run_pool, daemon=True)
            runner.start()
            try:
                result = _update_result(
                    {"openmeteo": {"interval": 300}}, pool.settings, installation.settings_file, pool
                )
            finally:
                stop.set()
                runner.join(5)
        assert result["in_effect"] is True
        assert result["restarted"] == ["openmeteo"]
        assert pool.settings is not None
        assert pool.settings["openmeteo"]["interval"] == 300
        assert _get_result(pool.settings, installation.settings_file)["in_effect"] is True


class TestRegistration:
    @staticmethod
    def _tools(settings):
        server = MCPServer(name="collectors-test")
        register_collector_tools(server, settings, None)
        return {tool.name for tool in anyio.run(server.list_tools)}

    def test_the_read_tool_is_always_registered(self):
        assert self._tools({"sources": []}) == {"get_collector_settings"}

    def test_the_update_tool_needs_the_opt_in(self):
        assert self._tools({"collectors": {"mcp_write": True}}) == {
            "get_collector_settings",
            "update_collector_settings",
        }

    @pytest.mark.parametrize("value", ["true", 1, None, False])
    def test_only_exactly_true_opts_in(self, value):
        assert "update_collector_settings" not in self._tools({"collectors": {"mcp_write": value}})

    def test_the_update_tool_is_marked_destructive(self):
        server = MCPServer(name="collectors-hints")
        register_collector_tools(server, {"collectors": {"mcp_write": True}}, None)
        tool = next(t for t in anyio.run(server.list_tools) if t.name == "update_collector_settings")
        assert tool.annotations is not None and tool.annotations.destructive_hint is True

    def test_the_opt_in_is_a_fixed_setting(self):
        from johomu.settings_split import FIXED, classify

        assert classify("collectors", "mcp_write") == FIXED

    def test_each_tool_reaches_its_own_worker(self, installation):
        server = MCPServer(name="collectors-wiring")
        register_collector_tools(server, installation.settings, installation.settings_file, pool=FakePool())
        read = anyio.run(server.call_tool, "get_collector_settings", {})
        assert isinstance(read, CallToolResult)
        assert "weather" in str(read.content)
        changed = anyio.run(
            server.call_tool, "update_collector_settings", {"changes": {"openmeteo": {"interval": 300}}}
        )
        assert isinstance(changed, CallToolResult)
        assert "openmeteo.interval" in str(changed.content)
        assert installation.stored()["openmeteo"]["interval"] == 300

    def test_a_refusal_reaches_the_client_with_its_message(self, installation):
        server = MCPServer(name="collectors-refusal")
        register_collector_tools(server, installation.settings, installation.settings_file, pool=FakePool())
        with pytest.raises(ToolError, match="fixed and cannot be changed from here"):
            anyio.run(server.call_tool, "update_collector_settings", {"changes": {"influx": {"url": "x"}}})


class TestTheOptInIsValidated:
    BASE = {"influx": {"url": "http://x", "user": "u", "password": "p"}, "sources": []}

    def test_a_quoted_true_is_an_error(self):
        with pytest.raises(ConfigError, match="collectors.mcp_write must be true or false"):
            validate_settings({**self.BASE, "collectors": {"mcp_write": "true"}}, report=False)

    def test_an_unknown_key_is_an_error(self):
        with pytest.raises(ConfigError, match="collectors holds settings it does not accept"):
            validate_settings({**self.BASE, "collectors": {"mcp_writes": True}}, report=False)


class TestMergePatch:
    def test_rfc_7396_examples(self):
        # From the RFC's appendix, the cases a settings document can meet.
        assert _merge_patch({"a": "b"}, {"a": "c"}) == {"a": "c"}
        assert _merge_patch({"a": "b"}, {"b": "c"}) == {"a": "b", "b": "c"}
        assert _merge_patch({"a": "b"}, {"a": None}) == {}
        assert _merge_patch({"a": ["b"]}, {"a": "c"}) == {"a": "c"}
        assert _merge_patch({"a": "c"}, {"a": ["b"]}) == {"a": ["b"]}
        assert _merge_patch({"a": {"b": "c"}}, {"a": {"b": "d", "c": None}}) == {"a": {"b": "d"}}
        assert _merge_patch({"a": [{"b": "c"}]}, {"a": [1]}) == {"a": [1]}
        assert _merge_patch({}, {"a": {"bb": {"ccc": None}}}) == {"a": {"bb": {}}}

    def test_the_target_is_not_changed(self):
        target = {"a": {"b": 1}}
        _merge_patch(target, {"a": {"b": 2}})
        assert target == {"a": {"b": 1}}
