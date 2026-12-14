"""Tests for johomu/migrate_settings.py: splitting an old single-file configuration on upgrade."""

import os

import yaml

from johomu.credentials import sentinel_for
from johomu.migrate_settings import main, migrate
from johomu.settings_split import COLLECTOR, FIXED, merge, misplaced

OLD = {
    "enforce_permissions": True,
    "sources": ["hue", "octopus"],
    "stagger_seconds": 10,
    "influx": {
        "url": "https://influx.example",
        "token": "<stored in systemd-creds - run 'send-to-influx-set-credential influx-token' to modify>",
        "org": "o",
    },
    "mcp": {"user": "me", "state_file": "/var/lib/send-to-influx/mcp-oauth-state.json"},
    "logfile": "/var/log/send-to-influx.log",
    "hue": {"host": "h", "user": "u", "insecure": True, "interval": 300, "sensors": {"a": "b"}},
    "octopus": {"api_key": "k", "mpan": "m", "interval": 1800},
    "controls": {"enabled": True, "mcp_write": False, "db": "control_db"},
}


def _paths(tmp_path):
    old = tmp_path / "old.yaml"
    old.write_text(yaml.safe_dump(OLD, sort_keys=False), encoding="utf8")
    return str(old), str(tmp_path / "settings.yaml"), str(tmp_path / "collectors.yaml")


def _load(path):
    with open(path, encoding="utf8") as handle:
        return yaml.safe_load(handle)


class TestMigrate:
    def test_every_setting_lands_in_its_own_file_and_none_is_lost(self, tmp_path):
        old, settings, collectors = _paths(tmp_path)
        migrate(old, settings, collectors)
        fixed, collector = _load(settings), _load(collectors)
        assert misplaced(fixed, FIXED) == []
        assert misplaced(collector, COLLECTOR) == []
        merged = merge(fixed, collector)
        # Everything but the values the migration deliberately rewrites is unchanged.
        for section in ("enforce_permissions", "sources", "stagger_seconds", "hue", "octopus", "controls"):
            assert merged[section] == OLD[section]
        assert merged["influx"]["url"] == OLD["influx"]["url"]
        assert set(merged) == set(OLD)

    def test_the_old_file_is_not_touched(self, tmp_path):
        old, settings, collectors = _paths(tmp_path)
        before = open(old, encoding="utf8").read()
        stat_before = os.stat(old)
        migrate(old, settings, collectors)
        assert open(old, encoding="utf8").read() == before
        assert os.stat(old).st_mtime_ns == stat_before.st_mtime_ns

    def test_paths_into_the_old_directories_move_and_are_reported(self, tmp_path):
        old, settings, collectors = _paths(tmp_path)
        changes = migrate(old, settings, collectors)
        fixed = _load(settings)
        assert fixed["mcp"]["state_file"] == "/var/lib/johomu/mcp-oauth-state.json"
        assert fixed["logfile"] == "/var/log/johomu.log"
        assert any("mcp.state_file" in change for change in changes)
        assert any(change.startswith("logfile:") for change in changes)

    def test_a_stored_credentials_note_names_the_current_command(self, tmp_path):
        old, settings, collectors = _paths(tmp_path)
        migrate(old, settings, collectors)
        assert _load(settings)["influx"]["token"] == sentinel_for("influx-token")

    def test_each_file_says_where_it_came_from(self, tmp_path):
        old, settings, collectors = _paths(tmp_path)
        migrate(old, settings, collectors)
        for path in (settings, collectors):
            assert f"split from {old}" in open(path, encoding="utf8").read()


class TestMain:
    def test_success(self, tmp_path, capsys):
        old, settings, collectors = _paths(tmp_path)
        assert main([old, settings, collectors]) == 0
        assert "mcp.state_file" in capsys.readouterr().out

    def test_an_unreadable_old_file_fails_and_writes_nothing(self, tmp_path, capsys):
        settings, collectors = tmp_path / "settings.yaml", tmp_path / "collectors.yaml"
        assert main([str(tmp_path / "missing.yaml"), str(settings), str(collectors)]) == 1
        assert "could not read" in capsys.readouterr().err
        assert not settings.exists() and not collectors.exists()

    def test_a_file_that_is_not_a_mapping_fails(self, tmp_path, capsys):
        old = tmp_path / "old.yaml"
        old.write_text("- a\n- b\n", encoding="utf8")
        assert main([str(old), str(tmp_path / "s"), str(tmp_path / "c")]) == 1
        assert "does not hold a mapping" in capsys.readouterr().err

    def test_usage(self, capsys):
        assert main(["one"]) == 2
        assert "usage" in capsys.readouterr().err
