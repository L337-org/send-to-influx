"""Tests for johomu/locations.py: the packaged default paths and running as the state's owner."""

import json
import os
import pwd
import sys
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from johomu.exceptions import ConfigError
from johomu.locations import (
    PACKAGED_PATHS_FILE,
    SERVICE_CREDENTIALS_DROPIN,
    apply_locations,
    check_under_systemd_argv,
    packaged_paths,
    run_as_state_owner,
    service_credentials,
)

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


class TestServiceCredentials:
    """When a hand check needs the service's credentials, and which they are."""

    DROPIN = (
        "[Service]\n"
        "LoadCredentialEncrypted=influx-password:/etc/johomu/credstore.encrypted/influx-password.cred\n"
        "LoadCredentialEncrypted=hue-user2:/etc/johomu/credstore.encrypted/hue-user2.cred\n"
    )

    def _dropin(self, tmp_path, text=DROPIN):
        path = tmp_path / "50-credentials.conf"
        path.write_text(text, encoding="utf8")
        return str(path)

    def _lookup(self, tmp_path, monkeypatch, *, euid=0, settings="/etc/johomu/settings.yaml", dropin=None):
        monkeypatch.delenv("CREDENTIALS_DIRECTORY", raising=False)
        with patch("johomu.locations.os.geteuid", return_value=euid):
            return service_credentials(settings, dropin_path=dropin or self._dropin(tmp_path), prefix=_venv(tmp_path))

    def test_root_checking_the_package_s_settings_gets_the_service_s_credentials(self, tmp_path, monkeypatch):
        assert self._lookup(tmp_path, monkeypatch) == [
            "influx-password:/etc/johomu/credstore.encrypted/influx-password.cred",
            "hue-user2:/etc/johomu/credstore.encrypted/hue-user2.cred",
        ]

    def test_not_root_cannot_have_them_decrypted_so_checks_as_it_is(self, tmp_path, monkeypatch):
        assert self._lookup(tmp_path, monkeypatch, euid=1000) == []

    def test_a_settings_file_elsewhere_is_not_the_service_s(self, tmp_path, monkeypatch):
        assert self._lookup(tmp_path, monkeypatch, settings=str(tmp_path / "settings.yaml")) == []

    def test_inside_the_service_or_the_systemd_run_they_are_already_there(self, tmp_path, monkeypatch):
        # Also what stops the check run under systemd coming back here.
        monkeypatch.setenv("CREDENTIALS_DIRECTORY", str(tmp_path))
        with patch("johomu.locations.os.geteuid", return_value=0):
            assert service_credentials("/etc/johomu/settings.yaml", self._dropin(tmp_path), _venv(tmp_path)) == []

    def test_none_stored_means_none_needed(self, tmp_path, monkeypatch):
        assert self._lookup(tmp_path, monkeypatch, dropin=str(tmp_path / "absent.conf")) == []
        assert self._lookup(tmp_path, monkeypatch, dropin=self._dropin(tmp_path, "[Service]\n")) == []

    def test_an_unreadable_drop_in_is_an_error_rather_than_none(self, tmp_path, monkeypatch):
        with pytest.raises(ConfigError, match="could not read the service's credentials"):
            self._lookup(tmp_path, monkeypatch, dropin=str(tmp_path))

    def test_the_drop_in_is_where_the_credential_command_writes_it(self):
        from johomu.credential_cli import DROPIN_PATH

        assert SERVICE_CREDENTIALS_DROPIN == DROPIN_PATH


class TestCheckUnderSystemdArgv:
    def test_it_runs_the_check_as_the_state_s_owner_with_each_credential(self, tmp_path):
        argv = check_under_systemd_argv(
            "/etc/johomu/settings.yaml",
            str(tmp_path),
            ["influx-password:/c/influx-password.cred", "hue-user:/c/h.cred"],
        )
        user = pwd.getpwuid(os.stat(tmp_path).st_uid).pw_name
        assert argv[:5] == ["systemd-run", "--pipe", "--wait", "--collect", "--quiet"]
        assert ["--property", f"User={user}"] == argv[5:7]
        assert argv[7:11] == [
            "--property",
            "LoadCredentialEncrypted=influx-password:/c/influx-password.cred",
            "--property",
            "LoadCredentialEncrypted=hue-user:/c/h.cred",
        ]
        assert argv[11:] == [
            sys.executable,
            "-m",
            "johomu",
            "--check-config",
            "--settings",
            "/etc/johomu/settings.yaml",
            "--state-dir",
            str(tmp_path),
        ]

    def test_a_missing_state_directory_is_an_error(self, tmp_path):
        with pytest.raises(ConfigError, match="could not find who owns the state directory"):
            check_under_systemd_argv("/etc/johomu/settings.yaml", str(tmp_path / "absent"), [])
