"""Tests for johomu/locations.py: the packaged default paths and running as the state's owner."""

import json
import os
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from johomu.exceptions import ConfigError
from johomu.locations import PACKAGED_PATHS_FILE, apply_locations, packaged_paths, run_as_state_owner

PACKAGED = {"settings": "/etc/johomu/settings.yaml", "state_dir": "/var/lib/johomu"}


def _venv(tmp_path, document=PACKAGED):
    (tmp_path / PACKAGED_PATHS_FILE).write_text(
        document if isinstance(document, str) else json.dumps(document), encoding="utf8"
    )
    return str(tmp_path)


class TestPackagedPaths:
    def test_a_source_checkout_has_none(self, tmp_path):
        assert packaged_paths(str(tmp_path)) == {}

    def test_the_package_s_paths_are_read(self, tmp_path):
        assert packaged_paths(_venv(tmp_path)) == PACKAGED

    @pytest.mark.parametrize(
        "document",
        [
            "{not json",
            json.dumps(["a"]),
            json.dumps({"settings": "/etc/johomu/settings.yaml"}),
            json.dumps({"settings": "settings.yaml", "state_dir": "/var/lib/johomu"}),
        ],
    )
    def test_a_damaged_file_is_an_error_rather_than_no_defaults(self, tmp_path, document):
        # Silently falling back would check, or run against, the wrong files.
        with pytest.raises(ConfigError, match=PACKAGED_PATHS_FILE):
            packaged_paths(_venv(tmp_path, document))


class TestApplyLocations:
    @pytest.fixture(autouse=True)
    def _no_state_directory(self, monkeypatch):
        monkeypatch.delenv("STATE_DIRECTORY", raising=False)

    def test_the_option_wins_over_everything(self, tmp_path, monkeypatch):
        monkeypatch.setenv("STATE_DIRECTORY", "/from/the/unit")
        apply_locations(None, "given", prefix=_venv(tmp_path))
        assert os.environ["STATE_DIRECTORY"] == os.path.abspath("given")

    def test_the_unit_s_directory_wins_over_the_package_default(self, tmp_path, monkeypatch):
        monkeypatch.setenv("STATE_DIRECTORY", "/from/the/unit")
        apply_locations(None, None, prefix=_venv(tmp_path))
        assert os.environ["STATE_DIRECTORY"] == "/from/the/unit"

    def test_a_hand_run_on_a_packaged_install_finds_the_package_s_files(self, tmp_path):
        settings = apply_locations(None, None, prefix=_venv(tmp_path))
        assert settings == PACKAGED["settings"]
        assert os.environ["STATE_DIRECTORY"] == PACKAGED["state_dir"]

    def test_a_settings_file_elsewhere_keeps_its_state_beside_it(self, tmp_path):
        assert apply_locations("/elsewhere/settings.yaml", None, prefix=_venv(tmp_path)) == "/elsewhere/settings.yaml"
        assert "STATE_DIRECTORY" not in os.environ

    def test_the_package_s_settings_named_explicitly_still_find_the_package_s_state(self, tmp_path):
        apply_locations(PACKAGED["settings"], None, prefix=_venv(tmp_path))
        assert os.environ["STATE_DIRECTORY"] == PACKAGED["state_dir"]

    def test_a_source_checkout_keeps_its_state_beside_the_settings(self, tmp_path):
        assert apply_locations(None, None, prefix=str(tmp_path)) is None
        assert "STATE_DIRECTORY" not in os.environ


class TestRunAsStateOwner:
    def _owned_by(self, uid):
        return SimpleNamespace(st_uid=uid)

    def test_nothing_changes_when_not_root(self, tmp_path):
        with patch("johomu.locations.os.geteuid", return_value=1000), patch("johomu.locations.os.setuid") as setuid:
            assert run_as_state_owner(str(tmp_path)) is None
        setuid.assert_not_called()

    def test_nothing_changes_for_a_directory_root_owns(self, tmp_path):
        with (
            patch("johomu.locations.os.geteuid", return_value=0),
            patch("johomu.locations.os.stat", return_value=self._owned_by(0)),
            patch("johomu.locations.os.setuid") as setuid,
        ):
            assert run_as_state_owner(str(tmp_path)) is None
        setuid.assert_not_called()

    def test_nothing_changes_for_a_directory_not_made_yet(self, tmp_path):
        with patch("johomu.locations.os.geteuid", return_value=0), patch("johomu.locations.os.setuid") as setuid:
            assert run_as_state_owner(str(tmp_path / "absent")) is None
        setuid.assert_not_called()

    def test_root_becomes_the_owner_groups_first(self, tmp_path):
        account = SimpleNamespace(pw_name="johomu", pw_uid=990, pw_gid=991)
        order = []
        with (
            patch("johomu.locations.os.geteuid", return_value=0),
            patch("johomu.locations.os.stat", return_value=self._owned_by(990)),
            patch("johomu.locations.pwd.getpwuid", return_value=account),
            patch("johomu.locations.os.initgroups", side_effect=lambda *a: order.append(("initgroups", a))),
            patch("johomu.locations.os.setgid", side_effect=lambda *a: order.append(("setgid", a))),
            patch("johomu.locations.os.setuid", side_effect=lambda *a: order.append(("setuid", a))),
        ):
            assert run_as_state_owner(str(tmp_path)) == "johomu"
        # The user last: once it is dropped, the groups can no longer be changed.
        assert order == [("initgroups", ("johomu", 991)), ("setgid", (991,)), ("setuid", (990,))]

    def test_an_owner_with_no_account_is_refused(self, tmp_path):
        with (
            patch("johomu.locations.os.geteuid", return_value=0),
            patch("johomu.locations.os.stat", return_value=self._owned_by(4242)),
            patch("johomu.locations.pwd.getpwuid", side_effect=KeyError(4242)),
            pytest.raises(ConfigError, match="uid 4242"),
        ):
            run_as_state_owner(str(tmp_path))

    def test_a_failed_switch_is_refused_rather_than_carrying_on_as_root(self, tmp_path):
        account = SimpleNamespace(pw_name="johomu", pw_uid=990, pw_gid=991)
        with (
            patch("johomu.locations.os.geteuid", return_value=0),
            patch("johomu.locations.os.stat", return_value=self._owned_by(990)),
            patch("johomu.locations.pwd.getpwuid", return_value=account),
            patch("johomu.locations.os.initgroups"),
            patch("johomu.locations.os.setgid"),
            patch("johomu.locations.os.setuid", side_effect=PermissionError(1, "Operation not permitted")),
            pytest.raises(ConfigError, match="could not switch to 'johomu'"),
        ):
            run_as_state_owner(str(tmp_path))
