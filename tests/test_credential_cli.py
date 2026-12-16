"""Unit tests for johomu.credential_cli (johomu-set-credential)."""

import argparse
from pathlib import Path
from unittest.mock import MagicMock, patch
from types import SimpleNamespace

import logging

import pytest
import requests
import yaml
from johomu import credential_cli
from johomu.credentials import CREDENTIAL_FIELDS, placeholder_for, sentinel_for
from johomu.credential_cli import (
    CredentialCliError,
    _atomic_write,
    _cmd_enable_source,
    _cmd_ensure_influx_storage,
    _cmd_list,
    _cmd_remove,
    _cmd_set,
    _cmd_set_field,
    _decrypt_credential,
    _detect_influx_version,
    _encrypt_credential,
    _parse_systemd_creds_version,
    _read_secret_value,
    _regenerate_dropin,
    _require_systemd_creds,
    _rewrite_settings_field,
    _validate_secret_value,
    _validate_storage_name,
    main,
)
from johomu.exceptions import ConfigError
from johomu.process import CommandResult, ProcessError


def command_result(stdout=b"", stderr=b"", returncode=0):
    """Build a real run_command result rather than a stand-in for one.

    A MagicMock would answer ``ok`` truthily whatever the exit status, so a test
    asserting the failure path would pass against code that never checks it. This is
    the actual dataclass, so a change to its shape breaks these tests rather than
    letting them agree with an interface that no longer exists.

    Args:
        stdout (bytes): captured standard output
        stderr (bytes): captured standard error
        returncode (int): the exit status

    Returns:
        CommandResult: a result shaped exactly as run_command returns one
    """
    return CommandResult(
        argv=["/usr/bin/systemd-creds"],
        returncode=returncode,
        stdout=stdout,
        stderr=stderr,
    )


# --------------------------------------------------------------------------- #
# systemd-creds version check
# --------------------------------------------------------------------------- #


class TestParseSystemdCredsVersion:
    def test_parses_leading_version_number(self):
        assert _parse_systemd_creds_version("systemd 255 (255.4-1ubuntu8.4)\n+PAM +AUDIT\n") == 255

    def test_returns_none_for_unrecognised_output(self):
        assert _parse_systemd_creds_version("garbage") is None


class TestRequireSystemdCreds:
    def test_raises_specific_message_when_binary_missing(self):
        with patch("johomu.credential_cli.run_command", side_effect=ConfigError("not found on PATH")):
            with pytest.raises(CredentialCliError, match="systemd-creds not found"):
                _require_systemd_creds()

    def test_raises_specific_message_when_version_too_old(self):
        result = command_result(stdout=b"systemd 249 (249.11-0ubuntu3.20)\n")
        with patch("johomu.credential_cli.run_command", return_value=result):
            with pytest.raises(CredentialCliError, match="requires systemd >= 250"):
                _require_systemd_creds()

    def test_passes_when_version_new_enough(self):
        result = command_result(stdout=b"systemd 257 (257.13-1~deb13u1)\n")
        with patch("johomu.credential_cli.run_command", return_value=result):
            _require_systemd_creds()  # does not raise


# --------------------------------------------------------------------------- #
# Secret input
# --------------------------------------------------------------------------- #


class TestReadSecretValue:
    def test_interactive_preserves_leading_and_trailing_whitespace(self, monkeypatch):
        """getpass.getpass() already excludes the terminal's own trailing
        newline - whatever was typed must come back exactly as-is, since a
        password can legitimately contain meaningful leading/trailing spaces."""
        monkeypatch.setattr(credential_cli.sys.stdin, "isatty", lambda: True)
        monkeypatch.setattr(credential_cli.getpass, "getpass", lambda prompt: "  spaced-secret  ")
        assert _read_secret_value("influx-token") == "  spaced-secret  "

    def test_piped_strips_only_the_trailing_newline(self, monkeypatch):
        """`echo "secret" | ...` appends exactly one trailing newline - that
        must be removed, but leading/trailing spaces that are actually part of
        the value must not be."""
        monkeypatch.setattr(credential_cli.sys.stdin, "isatty", lambda: False)
        monkeypatch.setattr(credential_cli.sys.stdin, "read", lambda: "  spaced-secret  \n")
        assert _read_secret_value("influx-token") == "  spaced-secret  "


# --------------------------------------------------------------------------- #
# Secret validation
# --------------------------------------------------------------------------- #


class TestValidateSecretValue:
    def test_rejects_empty(self):
        with pytest.raises(CredentialCliError):
            _validate_secret_value("influx-token", "")

    def test_rejects_whitespace_only(self):
        with pytest.raises(CredentialCliError):
            _validate_secret_value("influx-token", "   ")

    def test_rejects_placeholder(self):
        with pytest.raises(CredentialCliError):
            _validate_secret_value("influx-token", "your_influx_token")

    def test_rejects_embedded_newline(self):
        with pytest.raises(CredentialCliError):
            _validate_secret_value("influx-token", "line1\nline2")

    def test_accepts_real_value(self):
        _validate_secret_value("influx-token", "a-real-token-value")  # does not raise


class TestValidateStorageName:
    def test_accepts_hardcoded_postinst_names(self):
        for name in ("hue_db", "zappi_db", "myenergi_db", "octopus_db", "weather_db", "grid_db", "speedtest_db"):
            _validate_storage_name(name)  # does not raise

    def test_accepts_hyphenated_name(self):
        _validate_storage_name("my-bucket")  # does not raise

    def test_rejects_embedded_quote(self):
        """name is interpolated directly into CREATE DATABASE "{name}" - a quote
        could break out of the InfluxQL string and change what gets executed."""
        with pytest.raises(CredentialCliError, match="not a valid database/bucket name"):
            _validate_storage_name('foo" ; DROP DATABASE "bar')

    def test_rejects_whitespace(self):
        with pytest.raises(CredentialCliError, match="not a valid database/bucket name"):
            _validate_storage_name("has space")

    def test_rejects_empty(self):
        with pytest.raises(CredentialCliError, match="not a valid database/bucket name"):
            _validate_storage_name("")

    def test_rejects_a_non_string_as_a_refusal_rather_than_a_traceback(self):
        """re.fullmatch raises TypeError on a non-string, so the refusal this tool exists to
        explain would arrive as a stack trace instead."""
        with pytest.raises(CredentialCliError, match="not a valid database/bucket name"):
            _validate_storage_name(None)

    def test_the_message_quotes_the_name_it_refuses(self):
        """Hand quotes around an interpolated value do not escape a control character, and
        this message carries a value straight from the command line."""
        with pytest.raises(CredentialCliError) as raised:
            _validate_storage_name("hue_db\nWARNING  created")
        assert "\n" not in str(raised.value)


# --------------------------------------------------------------------------- #
# _encrypt_credential
# --------------------------------------------------------------------------- #


class TestEncryptCredential:
    def test_creates_missing_credstore_dir_at_0700(self, tmp_path):
        """os.makedirs() alone creates a missing dir at the process umask's default
        (commonly 0755) - credstore_dir must always end up 0700 regardless, since
        postinst normally pre-creates it that way and this is the fallback for
        whenever the CLI runs standalone without that having happened."""
        import os
        import stat as stat_module

        credstore_dir = tmp_path / "credstore.encrypted"  # deliberately not pre-created
        assert not credstore_dir.exists()

        def fake_run(cmd, **kwargs):
            with open(cmd[-1], "w", encoding="utf8") as f:
                f.write("ciphertext")
            return command_result()

        with patch("johomu.credential_cli.run_command", side_effect=fake_run):
            _encrypt_credential("influx-token", "a-real-secret", credstore_dir=str(credstore_dir))

        mode = stat_module.S_IMODE(os.stat(credstore_dir).st_mode)
        assert mode == stat_module.S_IRWXU

    def test_reasserts_0700_on_already_existing_credstore_dir(self, tmp_path):
        """Self-healing: even if credstore_dir already exists with looser
        permissions (e.g. a prior interrupted run, or manual tampering), a
        subsequent _encrypt_credential call fixes it rather than trusting it."""
        import os
        import stat as stat_module

        credstore_dir = tmp_path / "credstore.encrypted"
        credstore_dir.mkdir()
        os.chmod(credstore_dir, 0o755)  # noqa: S103 - mkdir(mode=...) is subject to umask; be explicit

        def fake_run(cmd, **kwargs):
            with open(cmd[-1], "w", encoding="utf8") as f:
                f.write("ciphertext")
            return command_result()

        with patch("johomu.credential_cli.run_command", side_effect=fake_run):
            _encrypt_credential("influx-token", "a-real-secret", credstore_dir=str(credstore_dir))

        mode = stat_module.S_IMODE(os.stat(credstore_dir).st_mode)
        assert mode == stat_module.S_IRWXU

    def test_credstore_dir_creation_failure_raises_credential_cli_error(self, tmp_path):
        """os.makedirs()/os.chmod() on credstore_dir must surface as CredentialCliError
        - the type main()'s exception handler actually catches - not a raw OSError
        escaping as an unhandled traceback (e.g. a permissions problem or a
        read-only filesystem)."""
        blocker = tmp_path / "not_a_dir"
        blocker.write_text("a file, not a directory")
        credstore_dir = blocker / "credstore.encrypted"  # parent is a file: NotADirectoryError

        with pytest.raises(CredentialCliError, match="could not create/secure"):
            _encrypt_credential("influx-token", "a-real-secret", credstore_dir=str(credstore_dir))


class TestDecryptCredential:
    def test_preserves_leading_and_trailing_whitespace(self, tmp_path):
        """Only a trailing line ending is stripped from systemd-creds decrypt's
        stdout - a password can legitimately start/end with spaces, and
        _encrypt_credential() never appends a newline, but strip defensively in
        case anything else in the pipeline did."""
        credstore = tmp_path / "credstore"
        credstore.mkdir()
        (credstore / "influx-token.cred").write_text("ciphertext")

        with patch("johomu.credential_cli.run_command", return_value=command_result(stdout=b"  spaced-secret  \n")):
            assert _decrypt_credential("influx-token", credstore_dir=str(credstore)) == "  spaced-secret  "

    def test_raises_when_credential_missing(self, tmp_path):
        credstore = tmp_path / "credstore"
        credstore.mkdir()
        with pytest.raises(CredentialCliError, match="No stored credential"):
            _decrypt_credential("influx-token", credstore_dir=str(credstore))

    def test_passes_name_explicitly(self, tmp_path):
        """decrypt must pass --name=<name> explicitly, mirroring encrypt.
        Without it, systemd-creds derives the expected name from the input
        filename, and only systemd >= 254 strips the ".cred" suffix while
        doing so - on 252/253 (Debian/Raspberry Pi OS bookworm) the derived
        "influx-token.cred" mismatches the embedded "influx-token" and decrypt
        refuses. Regression test for a real-world dpkg-reconfigure failure on
        a bookworm Raspberry Pi."""
        credstore = tmp_path / "credstore"
        credstore.mkdir()
        (credstore / "influx-token.cred").write_text("ciphertext")

        with patch("johomu.credential_cli.run_command", return_value=command_result(stdout=b"secret")) as run:
            _decrypt_credential("influx-token", credstore_dir=str(credstore))
        assert run.call_args[0][0] == [
            "systemd-creds",
            "decrypt",
            "--name=influx-token",
            str(credstore / "influx-token.cred"),
            "-",
        ]

    def test_non_utf8_output_raises_credential_cli_error_not_unicode_error(self, tmp_path):
        """systemd-creds decrypt's stdout must surface a decode failure as
        CredentialCliError - the type main()'s exception handler actually
        catches - not a raw UnicodeDecodeError escaping as an unhandled
        traceback."""
        credstore = tmp_path / "credstore"
        credstore.mkdir()
        (credstore / "influx-token.cred").write_text("ciphertext")

        with patch(
            "johomu.credential_cli.run_command", return_value=command_result(stdout=b"\xff\xfe not valid utf-8")
        ):
            with pytest.raises(CredentialCliError, match="not valid UTF-8"):
                _decrypt_credential("influx-token", credstore_dir=str(credstore))


# --------------------------------------------------------------------------- #
# _atomic_write
# --------------------------------------------------------------------------- #


class TestAtomicWrite:
    def test_writes_through_a_symlink_without_replacing_it(self, tmp_path):
        """os.replace() operates on the given path as a directory entry, not
        through it - writing straight to a symlink's own path would silently
        detach it (replace the symlink with a plain file) rather than updating
        the real file it points to. Some admins manage settings.yaml as a
        symlink into a separately-managed config source, so this must write
        through to the resolved target and leave the symlink itself intact."""
        import os

        real_target = tmp_path / "real-settings.yaml"
        real_target.write_text("original content\n")
        symlink_path = tmp_path / "settings.yaml"
        symlink_path.symlink_to(real_target)

        _atomic_write(str(symlink_path), "new content\n")

        assert symlink_path.is_symlink()
        assert os.readlink(symlink_path) == str(real_target)
        assert real_target.read_text() == "new content\n"

    def test_non_symlink_path_is_unaffected(self, tmp_path):
        path = tmp_path / "settings.yaml"
        path.write_text("original content\n")
        _atomic_write(str(path), "new content\n")
        assert not path.is_symlink()
        assert path.read_text() == "new content\n"


# --------------------------------------------------------------------------- #
# _rewrite_settings_field
# --------------------------------------------------------------------------- #


class TestRewriteSettingsField:
    def _write(self, tmp_path, content):
        path = tmp_path / "settings.yaml"
        path.write_text(content)
        return str(path)

    def test_replaces_value_preserving_comments(self, tmp_path):
        content = '# a comment\ninflux:\n  # the token\n  token: "old_value"\n  org: "myorg"\n'
        path = self._write(tmp_path, content)
        _rewrite_settings_field(path, "influx", "token", "new_value")
        result = open(path, encoding="utf8").read()
        assert "# the token" in result
        assert "# a comment" in result
        assert 'token: "new_value"' in result
        assert 'org: "myorg"' in result

    def test_writes_only_the_target_line(self, tmp_path):
        content = 'influx:\n  token: "old_value"\n  org: "myorg"\nhue:\n  user: "someone"\n'
        path = self._write(tmp_path, content)
        _rewrite_settings_field(path, "influx", "token", "new_value")
        result = open(path, encoding="utf8").read()
        expected = content.replace('token: "old_value"', 'token: "new_value"')
        assert result == expected

    def test_preserves_trailing_inline_comment(self, tmp_path):
        content = 'influx:\n  token: "old_value"  # rotate this monthly\n  org: "myorg"\n'
        path = self._write(tmp_path, content)
        _rewrite_settings_field(path, "influx", "token", "new_value")
        result = open(path, encoding="utf8").read()
        assert '  token: "new_value"  # rotate this monthly\n' in result

    def test_escapes_embedded_newline_and_carriage_return(self, tmp_path):
        """A value containing a literal newline/CR must not split the quoted
        scalar across lines (which would be invalid YAML) - it's escaped into
        the \\n/\\r sequence instead, which YAML double-quoted scalars support."""
        content = 'influx:\n  token: "old_value"\n'
        path = self._write(tmp_path, content)
        _rewrite_settings_field(path, "influx", "token", "line1\nline2\r\n")
        result_text = open(path, encoding="utf8").read()
        assert result_text.count("\n") == content.count("\n")  # no new physical lines
        assert '  token: "line1\\nline2\\r\\n"\n' in result_text
        # and it round-trips back to the real value when parsed
        assert yaml.safe_load(result_text)["influx"]["token"] == "line1\nline2\r\n"

    def test_raises_when_section_missing(self, tmp_path):
        content = 'hue:\n  user: "someone"\n'
        path = self._write(tmp_path, content)
        with pytest.raises(CredentialCliError, match="no 'influx:' section"):
            _rewrite_settings_field(path, "influx", "token", "new_value")

    def test_raises_on_block_scalar_value(self, tmp_path):
        content = "influx:\n  token: |\n    multi\n    line\n"
        path = self._write(tmp_path, content)
        with pytest.raises(CredentialCliError, match="could not safely rewrite"):
            _rewrite_settings_field(path, "influx", "token", "new_value")

    def test_raises_on_flow_style_section_without_corrupting_file(self, tmp_path):
        """A flow-style section (`influx: {token: "old", org: "x"}`) puts other
        keys/braces on the same line as the target scalar - the naive
        indent+field+value reconstruction would silently drop everything before
        the field name (including the top_key: { prefix), producing invalid
        YAML. Must refuse instead, leaving the file untouched."""
        content = 'influx: {token: "old_value", org: "myorg"}\n'
        path = self._write(tmp_path, content)
        with pytest.raises(CredentialCliError, match="could not safely rewrite"):
            _rewrite_settings_field(path, "influx", "token", "new_value")
        assert open(path, encoding="utf8").read() == content
        yaml.safe_load(content)  # sanity: the untouched original is still valid YAML

    def test_accepts_whitespace_before_colon(self, tmp_path):
        """`field : value` (whitespace before the colon) is unusual but still
        valid, plain single-line block-style YAML - the flow-style safety check
        must not reject it just because it doesn't match `field:` exactly."""
        content = 'influx:\n  token : "old_value"\n  org: "myorg"\n'
        path = self._write(tmp_path, content)
        _rewrite_settings_field(path, "influx", "token", "new_value")
        result = open(path, encoding="utf8").read()
        assert 'token : "new_value"' in result
        assert yaml.safe_load(result)["influx"]["token"] == "new_value"

    def test_preserves_file_permissions(self, tmp_path):
        import os
        import stat

        content = 'influx:\n  token: "old_value"\n'
        path = self._write(tmp_path, content)
        os.chmod(path, stat.S_IRUSR | stat.S_IWUSR)
        _rewrite_settings_field(path, "influx", "token", "new_value")
        mode = stat.S_IMODE(os.stat(path).st_mode)
        assert mode == (stat.S_IRUSR | stat.S_IWUSR)

    def test_settings_path_as_symlink_is_preserved(self, tmp_path):
        """settings_path may itself be a symlink (e.g. into a separately-managed
        config source) - the rewrite must land on the real target, not replace
        the symlink with a plain file."""
        import os

        real_target = tmp_path / "real-settings.yaml"
        real_target.write_text('influx:\n  token: "old_value"\n')
        symlink_path = tmp_path / "settings.yaml"
        symlink_path.symlink_to(real_target)

        _rewrite_settings_field(str(symlink_path), "influx", "token", "new_value")

        assert symlink_path.is_symlink()
        assert os.readlink(symlink_path) == str(real_target)
        assert 'token: "new_value"' in real_target.read_text()

    def test_missing_file_raises_credential_cli_error_not_oserror(self, tmp_path):
        """A missing/unreadable settings_path must surface as CredentialCliError -
        the type main()'s exception handler actually catches - not a raw OSError
        escaping as an unhandled traceback."""
        missing_path = tmp_path / "does-not-exist.yaml"
        with pytest.raises(CredentialCliError, match="could not read"):
            _rewrite_settings_field(str(missing_path), "influx", "token", "new_value")

    def test_write_failure_raises_credential_cli_error_not_oserror(self, tmp_path):
        content = 'influx:\n  token: "old_value"\n'
        path = self._write(tmp_path, content)
        with patch("johomu.credential_cli._atomic_write", side_effect=OSError("disk full")):
            with pytest.raises(CredentialCliError, match="could not write"):
                _rewrite_settings_field(path, "influx", "token", "new_value")


# --------------------------------------------------------------------------- #
# _regenerate_dropin
# --------------------------------------------------------------------------- #


class TestRegenerateDropin:
    def test_includes_only_existing_cred_files(self, tmp_path):
        credstore = tmp_path / "credstore"
        credstore.mkdir()
        (credstore / "influx-token.cred").write_text("ciphertext")
        dropin = tmp_path / "dropin.conf"
        _regenerate_dropin(credstore_dir=str(credstore), dropin_path=str(dropin))
        content = dropin.read_text()
        assert "LoadCredentialEncrypted=influx-token:" in content
        assert "hue-user" not in content

    def test_includes_every_stored_slot_credential(self, tmp_path):
        # A second and a tenth bridge: left out, the service never sees their keys.
        credstore = tmp_path / "credstore"
        credstore.mkdir()
        for name in ("hue-user", "hue-user2", "hue-user10"):
            (credstore / f"{name}.cred").write_text("ciphertext")
        dropin = tmp_path / "dropin.conf"
        _regenerate_dropin(credstore_dir=str(credstore), dropin_path=str(dropin))
        loaded = [line.split("=", 1)[1].split(":", 1)[0] for line in dropin.read_text().splitlines()[1:]]
        assert sorted(loaded) == ["hue-user", "hue-user10", "hue-user2"]

    def test_ignores_files_that_are_not_credentials_it_manages(self, tmp_path):
        credstore = tmp_path / "credstore"
        credstore.mkdir()
        for entry in ("influx-token.cred", "someone-else.cred", "hue-user1.cred", "hue-user02.cred", "notes.txt"):
            (credstore / entry).write_text("ciphertext")
        dropin = tmp_path / "dropin.conf"
        _regenerate_dropin(credstore_dir=str(credstore), dropin_path=str(dropin))
        assert dropin.read_text() == f"[Service]\nLoadCredentialEncrypted=influx-token:{credstore}/influx-token.cred\n"

    def test_an_unreadable_store_raises_rather_than_removing_the_dropin(self, tmp_path):
        credstore = tmp_path / "credstore"
        credstore.write_text("a file, not a directory")  # listdir raises NotADirectoryError
        dropin = tmp_path / "dropin.conf"
        dropin.write_text("[Service]\nLoadCredentialEncrypted=influx-token:/x\n")
        with pytest.raises(CredentialCliError, match="could not list the credentials"):
            _regenerate_dropin(credstore_dir=str(credstore), dropin_path=str(dropin))
        assert dropin.exists()

    def test_excludes_name_even_if_file_still_present(self, tmp_path):
        """Simulates the _cmd_remove ordering: the drop-in must exclude a name even
        while its .cred file still exists on disk, since it's about to be deleted."""
        credstore = tmp_path / "credstore"
        credstore.mkdir()
        (credstore / "influx-token.cred").write_text("ciphertext")
        dropin = tmp_path / "dropin.conf"
        _regenerate_dropin(credstore_dir=str(credstore), dropin_path=str(dropin), exclude="influx-token")
        assert not dropin.exists()

    def test_removes_dropin_entirely_when_nothing_configured(self, tmp_path):
        credstore = tmp_path / "credstore"
        credstore.mkdir()
        dropin = tmp_path / "dropin.conf"
        dropin.write_text("[Service]\nLoadCredentialEncrypted=stale:whatever\n")
        _regenerate_dropin(credstore_dir=str(credstore), dropin_path=str(dropin))
        assert not dropin.exists()

    def test_write_failure_raises_credential_cli_error_not_oserror(self, tmp_path):
        """os.makedirs()/_atomic_write() on the drop-in path must surface as
        CredentialCliError - the type main()'s exception handler actually
        catches - not a raw OSError escaping as an unhandled traceback."""
        credstore = tmp_path / "credstore"
        credstore.mkdir()
        (credstore / "influx-token.cred").write_text("ciphertext")
        blocker = tmp_path / "not_a_dir"
        blocker.write_text("a file, not a directory")
        dropin = blocker / "dropin.conf"  # parent is a file: NotADirectoryError

        with pytest.raises(CredentialCliError, match="could not update"):
            _regenerate_dropin(credstore_dir=str(credstore), dropin_path=str(dropin))

    def test_removal_failure_raises_credential_cli_error_not_oserror(self, tmp_path):
        """Same, for the 'nothing configured, remove the stale drop-in' branch."""
        credstore = tmp_path / "credstore"
        credstore.mkdir()  # no .cred files - takes the removal branch
        dropin = tmp_path / "dropin.conf"
        dropin.mkdir()  # a directory, not a file - os.remove() raises IsADirectoryError

        with pytest.raises(CredentialCliError, match="could not update"):
            _regenerate_dropin(credstore_dir=str(credstore), dropin_path=str(dropin))


# --------------------------------------------------------------------------- #
# _cmd_set / _cmd_remove happy paths
# --------------------------------------------------------------------------- #


class TestCmdSet:
    def test_secret_passed_via_stdin_not_argv(self, tmp_path, monkeypatch):
        settings_path = tmp_path / "settings.yaml"
        settings_path.write_text('influx:\n  token: "your_influx_token"\n')
        credstore = tmp_path / "credstore"
        dropin = tmp_path / "dropin.conf"

        monkeypatch.setattr(credential_cli, "CREDSTORE_DIR", str(credstore))
        monkeypatch.setattr(credential_cli, "DROPIN_PATH", str(dropin))
        monkeypatch.setattr(credential_cli.sys.stdin, "isatty", lambda: False)
        monkeypatch.setattr(credential_cli.sys.stdin, "read", lambda: "real-secret-value\n")

        version_result = command_result(stdout=b"systemd 257\n")
        encrypt_calls = []

        def fake_run(cmd, **kwargs):
            if cmd[:2] == ["systemd-creds", "--version"]:
                return version_result
            if cmd[:2] == ["systemd-creds", "encrypt"]:
                encrypt_calls.append((cmd, kwargs))
                (credstore / "influx-token.cred").parent.mkdir(parents=True, exist_ok=True)
                (credstore / "influx-token.cred").write_text("ciphertext")
                return command_result()
            return command_result()

        with patch("johomu.credential_cli.run_command", side_effect=fake_run):
            _cmd_set("influx-token", str(settings_path))

        assert len(encrypt_calls) == 1
        cmd, kwargs = encrypt_calls[0]
        assert "real-secret-value" not in cmd  # never in argv
        assert kwargs["stdin_bytes"] == b"real-secret-value"

        result_yaml = yaml.safe_load(settings_path.read_text())
        assert "stored in systemd-creds" in result_yaml["influx"]["token"]

    def test_stores_a_slot_credential_and_creates_its_field(self, tmp_path, monkeypatch):
        """The whole "add a bridge" command, end to end.

        _cmd_set indexed CREDENTIAL_FIELDS directly, so `johomu-set-credential
        hue-user2` raised KeyError - the primary documented command for adding a bridge could
        not run. It also has to *create* hue.user2, since a config written from the shipped
        example has no such key.
        """
        settings_path = tmp_path / "settings.yaml"
        settings_path.write_text(
            'hue:\n  # a comment that must survive\n  host: "a.example.com"\n  user: "t1"\n  host2: "b.example.com"\n'
        )
        credstore = tmp_path / "credstore"
        monkeypatch.setattr(credential_cli, "CREDSTORE_DIR", str(credstore))
        monkeypatch.setattr(credential_cli, "DROPIN_PATH", str(tmp_path / "dropin.conf"))
        monkeypatch.setattr(credential_cli.sys.stdin, "isatty", lambda: False)
        monkeypatch.setattr(credential_cli.sys.stdin, "read", lambda: "UPSTAIRS_TOKEN\n")

        def fake_run(cmd, **kwargs):
            if cmd[:2] == ["systemd-creds", "--version"]:
                return command_result(stdout=b"systemd 257\n")
            if cmd[:2] == ["systemd-creds", "encrypt"]:
                credstore.mkdir(parents=True, exist_ok=True)
                (credstore / "hue-user2.cred").write_text("ciphertext")
                return command_result()
            return command_result()

        with patch("johomu.credential_cli.run_command", side_effect=fake_run):
            _cmd_set("hue-user2", str(settings_path))

        text = settings_path.read_text()
        assert "# a comment that must survive" in text
        result = yaml.safe_load(text)
        assert "stored in systemd-creds" in result["hue"]["user2"]
        assert result["hue"]["user"] == "t1"  # the other bridge untouched
        assert (credstore / "hue-user2.cred").exists()

    def test_settings_diff_is_only_the_one_line(self, tmp_path, monkeypatch):
        original = 'influx:\n  # a comment that must survive\n  token: "your_influx_token"\n  org: "myorg"\n'
        settings_path = tmp_path / "settings.yaml"
        settings_path.write_text(original)
        credstore = tmp_path / "credstore"
        dropin = tmp_path / "dropin.conf"

        monkeypatch.setattr(credential_cli, "CREDSTORE_DIR", str(credstore))
        monkeypatch.setattr(credential_cli, "DROPIN_PATH", str(dropin))
        monkeypatch.setattr(credential_cli.sys.stdin, "isatty", lambda: False)
        monkeypatch.setattr(credential_cli.sys.stdin, "read", lambda: "real-secret-value")

        def fake_run(cmd, **kwargs):
            if cmd[:2] == ["systemd-creds", "--version"]:
                return command_result(stdout=b"systemd 257\n")
            if cmd[:2] == ["systemd-creds", "encrypt"]:
                credstore.mkdir(parents=True, exist_ok=True)
                (credstore / "influx-token.cred").write_text("ciphertext")
            return command_result()

        with patch("johomu.credential_cli.run_command", side_effect=fake_run):
            _cmd_set("influx-token", str(settings_path))

        result_lines = settings_path.read_text().splitlines()
        original_lines = original.splitlines()
        diffs = [i for i, (a, b) in enumerate(zip(original_lines, result_lines)) if a != b]
        assert diffs == [2]  # only the token: line changed
        assert "  # a comment that must survive" in result_lines
        assert '  org: "myorg"' in result_lines

    def test_settings_rewrite_failure_after_successful_encrypt_says_so(self, tmp_path, monkeypatch):
        """If settings.yaml can't be rewritten (e.g. a flow-style section) after the
        secret has already been successfully encrypted into systemd-creds, don't
        silently leave the user in a half-migrated state with only the generic
        _rewrite_settings_field error - say explicitly that the secret is safely
        stored and only the settings.yaml side needs manual attention."""
        original = 'influx: {token: "your_influx_token", org: "myorg"}\n'
        settings_path = tmp_path / "settings.yaml"
        settings_path.write_text(original)
        credstore = tmp_path / "credstore"
        dropin = tmp_path / "dropin.conf"

        monkeypatch.setattr(credential_cli, "CREDSTORE_DIR", str(credstore))
        monkeypatch.setattr(credential_cli, "DROPIN_PATH", str(dropin))
        monkeypatch.setattr(credential_cli.sys.stdin, "isatty", lambda: False)
        monkeypatch.setattr(credential_cli.sys.stdin, "read", lambda: "real-secret-value")

        def fake_run(cmd, **kwargs):
            if cmd[:2] == ["systemd-creds", "--version"]:
                return command_result(stdout=b"systemd 257\n")
            if cmd[:2] == ["systemd-creds", "encrypt"]:
                credstore.mkdir(parents=True, exist_ok=True)
                (credstore / "influx-token.cred").write_text("ciphertext")
            return command_result()

        with patch("johomu.credential_cli.run_command", side_effect=fake_run):
            with pytest.raises(CredentialCliError, match="was encrypted and stored in systemd-creds"):
                _cmd_set("influx-token", str(settings_path))

        # the secret really was stored - not rolled back
        assert (credstore / "influx-token.cred").exists()
        # settings.yaml is untouched, not corrupted
        assert settings_path.read_text() == original


class TestCmdRemove:
    def test_removes_cred_file_and_reverts_settings(self, tmp_path, monkeypatch):
        settings_path = tmp_path / "settings.yaml"
        settings_path.write_text('influx:\n  token: "<stored in systemd-creds - x>"\n')
        credstore = tmp_path / "credstore"
        credstore.mkdir()
        (credstore / "influx-token.cred").write_text("ciphertext")
        dropin = tmp_path / "dropin.conf"
        dropin.parent.mkdir(parents=True, exist_ok=True)

        monkeypatch.setattr(credential_cli, "CREDSTORE_DIR", str(credstore))
        monkeypatch.setattr(credential_cli, "DROPIN_PATH", str(dropin))

        with patch("johomu.credential_cli.run_command", return_value=command_result()):
            _cmd_remove("influx-token", str(settings_path))

        assert not (credstore / "influx-token.cred").exists()
        result_yaml = yaml.safe_load(settings_path.read_text())
        assert result_yaml["influx"]["token"] == "your_influx_token"

    def test_removes_a_slot_credential(self, tmp_path, monkeypatch):
        """The command entry point, not just the plumbing under it.

        _cmd_remove indexed CREDENTIAL_FIELDS directly, so `johomu-set-credential
        hue-user2 --remove` raised KeyError - the command for removing a bridge could not
        remove one. My tests exercised _rewrite_settings_field and _cmd_set_field and passed
        throughout, which is exactly why this goes through _cmd_remove instead.
        """
        settings_path = tmp_path / "settings.yaml"
        settings_path.write_text(
            'hue:\n  host: "a.example.com"\n  user: "t1"\n'
            '  host2: "b.example.com"\n  user2: "<stored in systemd-creds - x>"\n'
        )
        credstore = tmp_path / "credstore"
        credstore.mkdir()
        (credstore / "hue-user2.cred").write_text("ciphertext")
        monkeypatch.setattr(credential_cli, "CREDSTORE_DIR", str(credstore))
        monkeypatch.setattr(credential_cli, "DROPIN_PATH", str(tmp_path / "dropin.conf"))

        with patch("johomu.credential_cli.run_command", return_value=command_result()):
            _cmd_remove("hue-user2", str(settings_path))

        assert not (credstore / "hue-user2.cred").exists()
        result = yaml.safe_load(settings_path.read_text())
        assert result["hue"]["user2"] == "your_hue_user"
        # The other bridge is untouched - removing one must not disturb another's credential.
        assert result["hue"]["user"] == "t1"

    def test_cred_file_removal_failure_raises_credential_cli_error(self, tmp_path, monkeypatch):
        """os.remove() on the .cred file must surface as CredentialCliError, not a
        raw OSError - simulated by making credstore_dir unwritable (os.remove()
        needs write access to the *directory*, not the file itself)."""
        import os

        settings_path = tmp_path / "settings.yaml"
        settings_path.write_text('influx:\n  token: "<stored in systemd-creds - x>"\n')
        credstore = tmp_path / "credstore"
        credstore.mkdir()
        (credstore / "influx-token.cred").write_text("ciphertext")
        dropin = tmp_path / "dropin.conf"

        monkeypatch.setattr(credential_cli, "CREDSTORE_DIR", str(credstore))
        monkeypatch.setattr(credential_cli, "DROPIN_PATH", str(dropin))

        os.chmod(credstore, 0o500)  # read+execute only, no write
        try:
            with patch("johomu.credential_cli.run_command", return_value=command_result()):
                with pytest.raises(CredentialCliError, match="could not remove"):
                    _cmd_remove("influx-token", str(settings_path))
        finally:
            os.chmod(credstore, 0o700)  # restore so tmp_path cleanup can remove it

    def test_noop_remove_says_it_was_not_stored(self, tmp_path, monkeypatch, capsys):
        """Removing a credential that was never migrated (no .cred file) still
        reverts settings.yaml to the placeholder - which is one-sided, useful
        behaviour worth keeping - but must say so plainly rather than claiming
        to have 'Removed ... from systemd-creds' when there was never anything
        there to remove."""
        settings_path = tmp_path / "settings.yaml"
        settings_path.write_text('influx:\n  token: "some_hand_typed_value"\n')
        credstore = tmp_path / "credstore"
        credstore.mkdir()
        dropin = tmp_path / "dropin.conf"

        monkeypatch.setattr(credential_cli, "CREDSTORE_DIR", str(credstore))
        monkeypatch.setattr(credential_cli, "DROPIN_PATH", str(dropin))

        with patch("johomu.credential_cli.run_command", return_value=command_result()):
            _cmd_remove("influx-token", str(settings_path))

        out = capsys.readouterr().out
        assert "was not stored in systemd-creds" in out
        assert "Removed 'influx-token' from systemd-creds" not in out

    def test_settings_rewrite_failure_leaves_credential_untouched(self, tmp_path, monkeypatch):
        """settings.yaml must be rewritten *before* the drop-in is regenerated or
        the .cred file is deleted. If the rewrite fails (e.g. a flow-style
        section), nothing else should have happened - the credential must still
        be fully intact and usable, not silently removed out from under a
        settings.yaml that still references it via the old sentinel (which
        would otherwise get blanked by _clear_unsubstituted_credential_sentinels
        on the next load_settings(), breaking the service for what should have
        been a clean, reversible failure)."""
        settings_path = tmp_path / "settings.yaml"
        settings_path.write_text('influx: {token: "<stored in systemd-creds - x>", org: "myorg"}\n')
        credstore = tmp_path / "credstore"
        credstore.mkdir()
        (credstore / "influx-token.cred").write_text("ciphertext")
        dropin = tmp_path / "dropin.conf"

        monkeypatch.setattr(credential_cli, "CREDSTORE_DIR", str(credstore))
        monkeypatch.setattr(credential_cli, "DROPIN_PATH", str(dropin))

        with patch("johomu.credential_cli.run_command") as run:
            with pytest.raises(CredentialCliError, match="could not safely rewrite"):
                _cmd_remove("influx-token", str(settings_path))
            run.assert_not_called()  # never reached _regenerate_dropin/_reload_systemd

        assert (credstore / "influx-token.cred").exists()
        assert not dropin.exists()


# --------------------------------------------------------------------------- #
# --set-field
# --------------------------------------------------------------------------- #


class TestCmdSetField:
    def test_writes_non_secret_field(self, tmp_path):
        settings_path = tmp_path / "settings.yaml"
        settings_path.write_text('hue:\n  host: "old.example.com"\n')
        _cmd_set_field("hue.host", "new.example.com", str(settings_path))
        result_yaml = yaml.safe_load(settings_path.read_text())
        assert result_yaml["hue"]["host"] == "new.example.com"

    def test_rejects_malformed_path(self, tmp_path):
        settings_path = tmp_path / "settings.yaml"
        settings_path.write_text('hue:\n  host: "old.example.com"\n')
        with pytest.raises(CredentialCliError, match=r"<section>"):
            _cmd_set_field("nofield", "value", str(settings_path))

    def test_rejects_credential_field_without_touching_the_file(self, tmp_path):
        """--set-field only writes plain, non-secret values - allowing it to also
        target a credential field (e.g. influx.password) would be an easy way to
        put a secret back into settings.yaml in plaintext, defeating the whole
        point of systemd-creds storage."""
        settings_path = tmp_path / "settings.yaml"
        original = 'influx:\n  password: "your_influx_password"\n'
        settings_path.write_text(original)
        with pytest.raises(CredentialCliError, match="johomu-set-credential influx-password"):
            _cmd_set_field("influx.password", "a-real-secret", str(settings_path))
        assert settings_path.read_text() == original

    def test_rejects_every_known_credential_field(self, tmp_path):
        settings_path = tmp_path / "settings.yaml"
        settings_path.write_text("influx: {}\nhue: {}\nmyenergi: {}\noctopus: {}\n")
        for name, (top_key, field) in CREDENTIAL_FIELDS.items():
            with pytest.raises(CredentialCliError, match=f"johomu-set-credential {name}"):
                _cmd_set_field(f"{top_key}.{field}", "value", str(settings_path))


# --------------------------------------------------------------------------- #
# example_settings.yaml must support a fresh debconf v2 install
# --------------------------------------------------------------------------- #


class TestExampleSettingsSupportsV2Install:
    """The packaged .deb ships example_settings.yaml verbatim as the fresh-install
    settings.yaml (see packaging/payload.sh). postinst's debconf-driven v2 path calls
    set_field influx.org then _rewrite_settings_field for influx.token - both need
    real (if empty) keys to exist, or a fresh v2 install silently can't be
    configured at all. This guards against that shape regressing."""

    EXAMPLE_SETTINGS_PATH = Path(__file__).resolve().parent.parent / "example_settings.yaml"

    def test_org_and_token_are_real_empty_keys_not_comments(self):
        with open(self.EXAMPLE_SETTINGS_PATH, encoding="utf8") as f:
            settings = yaml.safe_load(f)
        assert settings["influx"]["org"] == ""
        assert settings["influx"]["token"] == ""

    def test_fresh_install_is_v2_false_until_token_is_set(self):
        """Empty token must stay falsy - otherwise a fresh v1-only install (which
        never touches influx.token) would be misclassified as v2 by
        is_v2 = bool(influx.get("token")), both in validate_settings() and in the
        real runtime auth dispatch in johomu/influx.py."""
        with open(self.EXAMPLE_SETTINGS_PATH, encoding="utf8") as f:
            settings = yaml.safe_load(f)
        assert bool(settings["influx"]["token"]) is False

    def test_debconf_v2_write_path_succeeds_against_the_real_file(self, tmp_path):
        """Simulates exactly what postinst does for a fresh v2 install: set_field
        influx.org, then migrate influx.token via the same surgical rewrite
        _cmd_set uses. Both must succeed against the file as actually shipped."""
        settings_path = tmp_path / "settings.yaml"
        settings_path.write_text(self.EXAMPLE_SETTINGS_PATH.read_text(encoding="utf8"))

        _cmd_set_field("influx.org", "myorg", str(settings_path))
        _rewrite_settings_field(str(settings_path), "influx", "token", sentinel_for("influx-token"))

        result = yaml.safe_load(settings_path.read_text())
        assert result["influx"]["org"] == "myorg"
        assert result["influx"]["token"].startswith("<stored in systemd-creds")
        assert bool(result["influx"]["token"]) is True  # is_v2 now correctly True


# --------------------------------------------------------------------------- #
# _enable_source / --enable-source
# --------------------------------------------------------------------------- #


class TestEnableSource:
    def test_appends_new_source_preserving_comments(self, tmp_path):
        content = 'sources:\n  - "hue"\n  - "speedtest"\n  # - "octopus"\nstagger_seconds: 10\n'
        settings_path = tmp_path / "settings.yaml"
        settings_path.write_text(content)
        _cmd_enable_source("octopus", str(settings_path))
        result_text = settings_path.read_text()
        result_yaml = yaml.safe_load(result_text)
        assert result_yaml["sources"] == ["hue", "speedtest", "octopus"]
        assert '  # - "octopus"' in result_text  # the pre-existing comment survives
        assert "stagger_seconds: 10" in result_text

    def test_idempotent_when_already_present(self, tmp_path):
        content = 'sources:\n  - "hue"\n  - "octopus"\n'
        settings_path = tmp_path / "settings.yaml"
        settings_path.write_text(content)
        _cmd_enable_source("octopus", str(settings_path))
        result_yaml = yaml.safe_load(settings_path.read_text())
        assert result_yaml["sources"] == ["hue", "octopus"]  # not duplicated

    def test_creates_first_entry_from_bare_sources_key(self, tmp_path):
        """A bare `sources:` with nothing after it parses as `sources: null` (a
        scalar), not a sequence - this is the shipped example_settings.yaml default
        (nothing configured), so --enable-source must be able to turn it into a
        populated block sequence, or every fresh debconf-seeded install would fail
        to auto-enable whatever the admin selected."""
        settings_path = tmp_path / "settings.yaml"
        settings_path.write_text("sources:\nstagger_seconds: 10\n")
        _cmd_enable_source("hue", str(settings_path))
        result_text = settings_path.read_text()
        assert yaml.safe_load(result_text)["sources"] == ["hue"]
        assert "stagger_seconds: 10" in result_text

    def test_creates_first_entry_from_explicit_empty_sequence(self, tmp_path):
        """`sources: []` is the other shape the shipped default can take - same
        "no anchor to append after" situation as the bare-key case above, just
        spelled differently, and must be handled the same way."""
        settings_path = tmp_path / "settings.yaml"
        settings_path.write_text("sources: []\nstagger_seconds: 10\n")
        _cmd_enable_source("octopus", str(settings_path))
        result_text = settings_path.read_text()
        assert yaml.safe_load(result_text)["sources"] == ["octopus"]
        assert "stagger_seconds: 10" in result_text

    def test_raises_on_empty_sources_with_trailing_comment(self, tmp_path):
        """An inline comment on the empty `sources:` line would be silently dropped
        by the line-replace this uses for the bare/`[]` cases - refuse rather than
        lose it."""
        settings_path = tmp_path / "settings.yaml"
        settings_path.write_text("sources: []  # nothing enabled yet\n")
        with pytest.raises(CredentialCliError, match="edit it by hand"):
            _cmd_enable_source("hue", str(settings_path))

    @pytest.mark.parametrize("spelling", ["sources:  []", "sources: [ ]"])
    def test_creates_first_entry_from_unusual_empty_sequence_spacing(self, tmp_path, spelling):
        """`sources:  []`/`sources: [ ]`/etc. are just as valid and just as safe to
        rewrite as the canonical `sources: []` - the empty-line check must not
        require an exact spelling, only that nothing else trails the line.
        (`sources:[]` with no space at all is excluded: verified it isn't reliably
        valid YAML in the first place once a following key is present - pyyaml
        raises "mapping values are not allowed here" - so there's nothing to fix
        for that spelling; it already fails at the parse step with a clear error.)"""
        settings_path = tmp_path / "settings.yaml"
        settings_path.write_text(f"{spelling}\nstagger_seconds: 10\n")
        _cmd_enable_source("hue", str(settings_path))
        result_text = settings_path.read_text()
        assert yaml.safe_load(result_text)["sources"] == ["hue"]
        assert "stagger_seconds: 10" in result_text

    @pytest.mark.parametrize("spelling", ["sources: ~", "sources: null", "sources: Null", "sources: NULL"])
    def test_creates_first_entry_from_explicit_null_spellings(self, tmp_path, spelling):
        """`~`/`null`/`Null`/`NULL` all compose to YAML's null tag just like a bare
        `sources:` key, but with different raw text (`.value` is `'~'`, `'null'`,
        etc., not `''`) - checking the resolved tag rather than raw-text emptiness
        is what catches all of them, not just the bare-key spelling."""
        settings_path = tmp_path / "settings.yaml"
        settings_path.write_text(f"{spelling}\nstagger_seconds: 10\n")
        _cmd_enable_source("hue", str(settings_path))
        result_text = settings_path.read_text()
        assert yaml.safe_load(result_text)["sources"] == ["hue"]
        assert "stagger_seconds: 10" in result_text

    def test_raises_on_populated_flow_style_sequence(self, tmp_path):
        """`sources: ["hue", "zappi"]` on one line - inserting a new block-style
        `  - "name"` line after it would leave a dangling sequence item with no
        key of its own, invalid YAML. Must be rejected, not silently corrupted."""
        settings_path = tmp_path / "settings.yaml"
        settings_path.write_text('sources: ["hue", "zappi"]\n')
        with pytest.raises(CredentialCliError, match="flow style"):
            _cmd_enable_source("octopus", str(settings_path))
        # and the file must be untouched
        assert settings_path.read_text() == 'sources: ["hue", "zappi"]\n'

    def test_escapes_source_name(self, tmp_path):
        """Defensive escaping even though `name` only ever comes from the fixed
        set of known source names in practice - cheap to get right regardless."""
        content = 'sources:\n  - "hue"\n'
        settings_path = tmp_path / "settings.yaml"
        settings_path.write_text(content)
        _cmd_enable_source('weird"name\\here', str(settings_path))
        result_yaml = yaml.safe_load(settings_path.read_text())
        assert result_yaml["sources"] == ["hue", 'weird"name\\here']

    def test_reports_idempotent_no_op_distinctly(self, tmp_path, capsys):
        settings_path = tmp_path / "settings.yaml"
        settings_path.write_text('sources:\n  - "hue"\n')
        _cmd_enable_source("hue", str(settings_path))
        out = capsys.readouterr().out
        assert "already enabled" in out
        assert "Enabled" not in out

    def test_raises_when_sources_key_missing(self, tmp_path):
        settings_path = tmp_path / "settings.yaml"
        settings_path.write_text("stagger_seconds: 10\n")
        with pytest.raises(CredentialCliError, match="no 'sources:'"):
            _cmd_enable_source("hue", str(settings_path))

    def test_raises_cleanly_on_empty_file(self, tmp_path):
        """An empty file composes to None (yaml.compose has nothing to parse), not a
        MappingNode - a clean CredentialCliError, not a raw AttributeError from
        iterating None.value."""
        settings_path = tmp_path / "settings.yaml"
        settings_path.write_text("")
        with pytest.raises(CredentialCliError, match="top-level mapping"):
            _cmd_enable_source("hue", str(settings_path))

    def test_raises_cleanly_on_non_mapping_top_level_document(self, tmp_path):
        """A settings.yaml that's just a bare sequence at the top level is valid YAML
        but not a valid settings file - a clean CredentialCliError, not a raw
        TypeError from unpacking non-tuple sequence items as (key, value) pairs."""
        settings_path = tmp_path / "settings.yaml"
        settings_path.write_text("- a\n- b\n")
        with pytest.raises(CredentialCliError, match="top-level mapping"):
            _cmd_enable_source("hue", str(settings_path))


# --------------------------------------------------------------------------- #
# --detect-influx-version
# --------------------------------------------------------------------------- #


class TestDetectInfluxVersion:
    def test_v2_from_health_endpoint(self):
        health_resp = MagicMock(status_code=200)
        health_resp.json.return_value = {"version": "2.7.1"}
        with patch("requests.get", return_value=health_resp):
            assert _detect_influx_version("http://localhost:8086") == "v2"

    def test_always_skips_tls_verification(self):
        """No credential is ever sent by this probe, and its result only routes
        which prompt fields get used - not a trust decision a MITM'd response
        could meaningfully downgrade. Unlike _ensure_influx_storage(), this must
        skip verification unconditionally, since influx.insecure isn't
        necessarily known yet when postinst calls this during install."""
        health_resp = MagicMock(status_code=200)
        health_resp.json.return_value = {"version": "2.7.1"}
        with patch("requests.get", return_value=health_resp) as get:
            _detect_influx_version("https://localhost:8086")
        _, kwargs = get.call_args
        assert kwargs["verify"] is False

    def test_v1_from_ping_header_when_health_absent(self):
        def fake_get(url, **kwargs):
            if url.endswith("/health"):
                return MagicMock(status_code=404)
            return MagicMock(status_code=204, headers={"X-Influxdb-Version": "1.8.10"})

        with patch("requests.get", side_effect=fake_get):
            assert _detect_influx_version("http://localhost:8086") == "v1"

    def test_unknown_when_unreachable(self):
        import requests

        with patch("requests.get", side_effect=requests.exceptions.ConnectionError):
            assert _detect_influx_version("http://unreachable.example.com") == "unknown"

    def test_unknown_when_health_returns_non_json(self):
        health_resp = MagicMock(status_code=200)
        health_resp.json.side_effect = ValueError
        ping_resp = MagicMock(status_code=404, headers={})

        def fake_get(url, **kwargs):
            return health_resp if url.endswith("/health") else ping_resp

        with patch("requests.get", side_effect=fake_get):
            assert _detect_influx_version("http://localhost:8086") == "unknown"


# --------------------------------------------------------------------------- #
# --ensure-influx-storage
# --------------------------------------------------------------------------- #


class TestEnsureInfluxStorage:
    def test_cmd_rejects_bad_name_before_any_network_call(self, tmp_path):
        """_cmd_ensure_influx_storage must validate name before calling into
        _ensure_influx_storage() at all - that function's contract is
        best-effort/never-raises, which would otherwise silently swallow a bad
        name as a logged warning instead of giving the admin an immediate,
        actionable error."""
        settings_path = tmp_path / "settings.yaml"
        settings_path.write_text('influx:\n  url: "http://localhost:8086"\n  token: "tok"\n')
        with patch("requests.get") as get, patch("requests.post") as post:
            with pytest.raises(CredentialCliError, match="not a valid database/bucket name"):
                _cmd_ensure_influx_storage('bad" name', str(settings_path))
        get.assert_not_called()
        post.assert_not_called()

    def test_v1_migrated_credentials_are_decrypted(self, tmp_path, monkeypatch):
        """influx.user/password both migrated to systemd-creds (settings.yaml holds
        the sentinel text, real values are in credstore.encrypted) - both must be
        decrypted, not read as their literal (sentinel) settings.yaml text. This is
        exactly the postinst v1 flow: identity and secret both go through
        johomu-set-credential."""
        settings_path = tmp_path / "settings.yaml"
        settings_path.write_text(
            "influx:\n"
            f'  url: "http://localhost:8086"\n'
            f'  user: "{sentinel_for("influx-user")}"\n'
            f'  password: "{sentinel_for("influx-password")}"\n'
        )
        credstore = tmp_path / "credstore"
        credstore.mkdir()
        (credstore / "influx-user.cred").write_text("ciphertext")
        (credstore / "influx-password.cred").write_text("ciphertext")
        monkeypatch.setattr(credential_cli, "CREDSTORE_DIR", str(credstore))

        def fake_run(cmd, **kwargs):
            if cmd[:2] == ["systemd-creds", "decrypt"]:
                if cmd[2:4] == ["--name=influx-user", str(credstore / "influx-user.cred")]:
                    return command_result(stdout=b"real-admin\n")
                if cmd[2:4] == ["--name=influx-password", str(credstore / "influx-password.cred")]:
                    return command_result(stdout=b"real-password\n")
            raise AssertionError(f"unexpected subprocess call: {cmd}")

        post_result = MagicMock(status_code=200)
        post_result.raise_for_status.return_value = None

        with (
            patch("johomu.credential_cli.run_command", side_effect=fake_run),
            patch("requests.post", return_value=post_result) as post,
        ):
            _cmd_ensure_influx_storage("speedtest_db", str(settings_path))

        _, kwargs = post.call_args
        assert kwargs["auth"] == ("real-admin", "real-password")
        assert kwargs["params"]["q"] == 'CREATE DATABASE "speedtest_db"'

    def test_v1_plain_never_migrated_credentials_are_used_directly(self, tmp_path, monkeypatch):
        """A user who never touched systemd-creds at all (plain-YAML path, same as
        source-checkout installs) must still work - user/password are the real
        values already, nothing to decrypt, and no .cred files exist at all."""
        settings_path = tmp_path / "settings.yaml"
        settings_path.write_text('influx:\n  url: "http://localhost:8086"\n  user: "admin"\n  password: "plainpass"\n')
        credstore = tmp_path / "credstore"
        credstore.mkdir()  # empty - nothing migrated
        monkeypatch.setattr(credential_cli, "CREDSTORE_DIR", str(credstore))

        post_result = MagicMock(status_code=200)
        post_result.raise_for_status.return_value = None

        with (
            patch("johomu.credential_cli.run_command") as run,
            patch("requests.post", return_value=post_result) as post,
        ):
            _cmd_ensure_influx_storage("speedtest_db", str(settings_path))

        run.assert_not_called()  # nothing to decrypt
        _, kwargs = post.call_args
        assert kwargs["auth"] == ("admin", "plainpass")

    def test_v1_mixed_migration_is_handled_field_by_field(self, tmp_path, monkeypatch):
        """Migration is opt-in and per-field - password migrated, user left plain."""
        settings_path = tmp_path / "settings.yaml"
        settings_path.write_text(
            "influx:\n"
            f'  url: "http://localhost:8086"\n  user: "admin"\n  password: "{sentinel_for("influx-password")}"\n'
        )
        credstore = tmp_path / "credstore"
        credstore.mkdir()
        (credstore / "influx-password.cred").write_text("ciphertext")
        monkeypatch.setattr(credential_cli, "CREDSTORE_DIR", str(credstore))

        post_result = MagicMock(status_code=200)
        post_result.raise_for_status.return_value = None

        with patch("johomu.credential_cli.run_command", return_value=command_result(stdout=b"real-password\n")):
            with patch("requests.post", return_value=post_result) as post:
                _cmd_ensure_influx_storage("speedtest_db", str(settings_path))

        _, kwargs = post.call_args
        assert kwargs["auth"] == ("admin", "real-password")

    def test_v1_failure_does_not_raise(self, tmp_path, monkeypatch):
        import requests

        settings_path = tmp_path / "settings.yaml"
        settings_path.write_text('influx:\n  url: "http://localhost:8086"\n  user: "admin"\n  password: "plainpass"\n')
        credstore = tmp_path / "credstore"
        credstore.mkdir()
        monkeypatch.setattr(credential_cli, "CREDSTORE_DIR", str(credstore))

        with patch("requests.post", side_effect=requests.exceptions.ConnectionError):
            _cmd_ensure_influx_storage("speedtest_db", str(settings_path))  # does not raise

    def test_missing_settings_file_does_not_raise(self, tmp_path):
        """A settings_path that doesn't exist (or isn't readable) must not crash the
        install/auto-enable flow that calls this - it's best-effort by contract."""
        missing_path = tmp_path / "does-not-exist.yaml"
        _cmd_ensure_influx_storage("speedtest_db", str(missing_path))  # does not raise

    def test_empty_settings_file_does_not_raise(self, tmp_path):
        """yaml.safe_load() on an empty/comment-only file returns None, not a dict -
        must not crash with AttributeError on the subsequent .get() calls."""
        settings_path = tmp_path / "settings.yaml"
        settings_path.write_text("# nothing here yet\n")
        _cmd_ensure_influx_storage("speedtest_db", str(settings_path))  # does not raise

    def test_malformed_yaml_does_not_raise(self, tmp_path):
        settings_path = tmp_path / "settings.yaml"
        settings_path.write_text("influx: [unterminated\n")
        _cmd_ensure_influx_storage("speedtest_db", str(settings_path))  # does not raise

    def test_v2_lists_before_creating_and_skips_if_present(self, tmp_path, monkeypatch):
        settings_path = tmp_path / "settings.yaml"
        settings_path.write_text(
            f'influx:\n  url: "http://localhost:8086"\n  org: "myorg"\n  token: "{sentinel_for("influx-token")}"\n'
        )
        credstore = tmp_path / "credstore"
        credstore.mkdir()
        (credstore / "influx-token.cred").write_text("ciphertext")
        monkeypatch.setattr(credential_cli, "CREDSTORE_DIR", str(credstore))

        list_resp = MagicMock(status_code=200)
        list_resp.raise_for_status.return_value = None
        list_resp.json.return_value = {"buckets": [{"name": "speedtest_db"}]}

        with patch("johomu.credential_cli.run_command", return_value=command_result(stdout=b"real-token\n")):
            with patch("requests.get", return_value=list_resp) as get, patch("requests.post") as post:
                _cmd_ensure_influx_storage("speedtest_db", str(settings_path))

        assert get.called
        post.assert_not_called()

    def test_v2_detected_correctly_even_when_token_never_migrated(self, tmp_path, monkeypatch):
        """is_v2 must be derived from the token's presence in settings.yaml (plain
        or sentinel, both truthy) - not from whether a .cred file happens to exist,
        which gets this wrong for a v2 install that never used systemd-creds."""
        settings_path = tmp_path / "settings.yaml"
        settings_path.write_text('influx:\n  url: "http://localhost:8086"\n  org: "myorg"\n  token: "plaintoken"\n')
        credstore = tmp_path / "credstore"
        credstore.mkdir()  # no influx-token.cred - never migrated
        monkeypatch.setattr(credential_cli, "CREDSTORE_DIR", str(credstore))

        def fake_get(url, **kwargs):
            resp = MagicMock(status_code=200)
            resp.raise_for_status.return_value = None
            if url.endswith("/api/v2/buckets"):
                resp.json.return_value = {"buckets": []}
            elif url.endswith("/api/v2/orgs"):
                resp.json.return_value = {"orgs": [{"id": "org-id-123"}]}
            return resp

        create_resp = MagicMock(status_code=200)
        create_resp.raise_for_status.return_value = None

        with patch("johomu.credential_cli.run_command") as run:
            with patch("requests.get", side_effect=fake_get), patch("requests.post", return_value=create_resp) as post:
                _cmd_ensure_influx_storage("speedtest_db", str(settings_path))

        run.assert_not_called()  # nothing to decrypt
        _, kwargs = post.call_args
        assert kwargs["headers"]["Authorization"] == "Token plaintoken"

    def test_v1_insecure_true_disables_tls_verification(self, tmp_path, monkeypatch):
        """influx.insecure must be honoured here exactly like johomu/influx.py's
        own sender does (verify=not insecure) - otherwise auto-creation fails
        against precisely the self-signed setups insecure: true exists for, even
        though the normal write path works fine."""
        settings_path = tmp_path / "settings.yaml"
        settings_path.write_text(
            'influx:\n  url: "https://localhost:8086"\n  user: "admin"\n  password: "plainpass"\n  insecure: true\n'
        )
        credstore = tmp_path / "credstore"
        credstore.mkdir()
        monkeypatch.setattr(credential_cli, "CREDSTORE_DIR", str(credstore))

        post_result = MagicMock(status_code=200)
        post_result.raise_for_status.return_value = None

        with patch("johomu.credential_cli.run_command"), patch("requests.post", return_value=post_result) as post:
            _cmd_ensure_influx_storage("speedtest_db", str(settings_path))

        _, kwargs = post.call_args
        assert kwargs["verify"] is False

    def test_v1_insecure_absent_keeps_tls_verification_on(self, tmp_path, monkeypatch):
        settings_path = tmp_path / "settings.yaml"
        settings_path.write_text('influx:\n  url: "https://localhost:8086"\n  user: "admin"\n  password: "p"\n')
        credstore = tmp_path / "credstore"
        credstore.mkdir()
        monkeypatch.setattr(credential_cli, "CREDSTORE_DIR", str(credstore))

        post_result = MagicMock(status_code=200)
        post_result.raise_for_status.return_value = None

        with patch("johomu.credential_cli.run_command"), patch("requests.post", return_value=post_result) as post:
            _cmd_ensure_influx_storage("speedtest_db", str(settings_path))

        _, kwargs = post.call_args
        assert kwargs["verify"] is True

    def test_v2_insecure_true_disables_tls_verification_everywhere(self, tmp_path, monkeypatch):
        """All three v2 requests - bucket list, org-id lookup, and bucket create -
        must honour insecure: true, not just the first one."""
        settings_path = tmp_path / "settings.yaml"
        settings_path.write_text(
            'influx:\n  url: "https://localhost:8086"\n  org: "myorg"\n  token: "tok"\n  insecure: true\n'
        )
        credstore = tmp_path / "credstore"
        credstore.mkdir()
        monkeypatch.setattr(credential_cli, "CREDSTORE_DIR", str(credstore))

        def fake_get(url, **kwargs):
            resp = MagicMock(status_code=200)
            resp.raise_for_status.return_value = None
            if url.endswith("/api/v2/buckets"):
                resp.json.return_value = {"buckets": []}
            elif url.endswith("/api/v2/orgs"):
                resp.json.return_value = {"orgs": [{"id": "org-id-123"}]}
            return resp

        create_resp = MagicMock(status_code=200)
        create_resp.raise_for_status.return_value = None

        with patch("johomu.credential_cli.run_command"):
            with (
                patch("requests.get", side_effect=fake_get) as get,
                patch("requests.post", return_value=create_resp) as post,
            ):
                _cmd_ensure_influx_storage("speedtest_db", str(settings_path))

        assert all(kwargs["verify"] is False for _, kwargs in get.call_args_list)
        _, post_kwargs = post.call_args
        assert post_kwargs["verify"] is False


# --------------------------------------------------------------------------- #
# _cmd_list
# --------------------------------------------------------------------------- #


class TestCmdList:
    def test_respects_monkeypatched_credstore_dir(self, tmp_path, monkeypatch, capsys):
        """_cmd_list's credstore_dir must resolve from the module global at call time,
        not freeze in the value CREDSTORE_DIR had at import time - otherwise patching
        credential_cli.CREDSTORE_DIR (as tests, and nothing else in this module, do)
        would silently have no effect here specifically."""
        credstore = tmp_path / "credstore"
        credstore.mkdir()
        (credstore / "influx-token.cred").write_text("ciphertext")
        monkeypatch.setattr(credential_cli, "CREDSTORE_DIR", str(credstore))

        _cmd_list()

        out = capsys.readouterr().out
        assert "influx-token: configured" in out
        assert "hue-user: not set" in out


# --------------------------------------------------------------------------- #
# main() - root check, --list, arg wiring
# --------------------------------------------------------------------------- #


class TestMain:
    def test_non_root_set_exits_without_touching_any_file(self, tmp_path, monkeypatch):
        settings_path = tmp_path / "settings.yaml"
        settings_path.write_text('influx:\n  token: "your_influx_token"\n')
        original = settings_path.read_text()

        monkeypatch.setattr("os.geteuid", lambda: 1000)
        with patch("johomu.credential_cli.run_command") as run:
            code = main(["influx-token", "--settings", str(settings_path)])

        assert code == 1
        assert settings_path.read_text() == original
        run.assert_not_called()

    def test_list_requires_root(self, monkeypatch):
        """credstore_dir is 0700 root:root, so a non-root caller wouldn't get a
        clean error from _cmd_list() - os.path.isfile() just silently reports
        every credential as absent. Require root up front instead, so --list
        fails loudly rather than reporting misleading status."""
        monkeypatch.setattr("os.geteuid", lambda: 1000)
        code = main(["--list"])
        assert code == 1

    def test_list_as_root_succeeds(self, monkeypatch, capsys):
        monkeypatch.setattr("os.geteuid", lambda: 0)
        code = main(["--list"])
        assert code == 0
        out = capsys.readouterr().out
        assert "influx-token" in out

    def test_detect_influx_version_does_not_require_root(self, monkeypatch, capsys):
        monkeypatch.setattr("os.geteuid", lambda: 1000)
        with patch("requests.get", side_effect=requests.RequestException):
            code = main(["--detect-influx-version", "http://example.com:8086"])
        assert code == 0
        assert "unknown" in capsys.readouterr().out

    def test_non_root_set_field_exits_without_touching_any_file(self, tmp_path, monkeypatch):
        settings_path = tmp_path / "settings.yaml"
        settings_path.write_text('hue:\n  host: "old.example.com"\n')
        original = settings_path.read_text()

        monkeypatch.setattr("os.geteuid", lambda: 1000)
        code = main(["--set-field", "hue.host", "new.example.com", "--settings", str(settings_path)])

        assert code == 1
        assert settings_path.read_text() == original

    def test_non_root_enable_source_exits_without_touching_any_file(self, tmp_path, monkeypatch):
        settings_path = tmp_path / "settings.yaml"
        settings_path.write_text("sources:\n  - hue\n")
        original = settings_path.read_text()

        monkeypatch.setattr("os.geteuid", lambda: 1000)
        code = main(["--enable-source", "zappi", "--settings", str(settings_path)])

        assert code == 1
        assert settings_path.read_text() == original

    def test_non_root_ensure_influx_storage_does_not_run(self, tmp_path, monkeypatch):
        monkeypatch.setattr("os.geteuid", lambda: 1000)
        with patch("johomu.credential_cli.run_command") as run:
            code = main(["--ensure-influx-storage", "hue_db"])
        assert code == 1
        run.assert_not_called()


class TestEnsureSection:
    """Tests for --ensure-section, which back-fills a settings.yaml section from the
    shipped example. Needed because settings.yaml is written once at install time and
    never rewritten by an upgrade, so a section added by a later release is missing on
    exactly the installs that have been running longest."""

    def _example(self, tmp_path):
        example = tmp_path / "example.yaml"
        example.write_text(
            "# InfluxDB settings\ninflux:\n  url: 'http://x'\n\n"
            "# Shared MQTT broker settings\n# second comment line\n"
            'mqtt:\n  broker_host: "mqtt.example.com"\n  username: ""\n\n'
            "# Nuki settings\nnuki:\n  db: 'nuki_db'\n  interval: 300\n",
            encoding="utf8",
        )
        return str(example)

    def test_adds_missing_section_with_its_comments(self, tmp_path):
        """The section is copied verbatim, including the comment block above it - the
        comments are the documentation the user needs to edit it."""
        settings = tmp_path / "settings.yaml"
        settings.write_text("# InfluxDB settings\ninflux:\n  url: 'http://x'\n", encoding="utf8")
        assert credential_cli._ensure_section(str(settings), "mqtt", self._example(tmp_path)) is True
        text = settings.read_text(encoding="utf8")
        assert "# Shared MQTT broker settings" in text
        assert "# second comment line" in text
        assert yaml.safe_load(text)["mqtt"]["broker_host"] == "mqtt.example.com"

    def test_preserves_existing_content_including_hand_edits(self, tmp_path):
        """Appending must not disturb a single existing byte - users hand-edit this file."""
        settings = tmp_path / "settings.yaml"
        original = "# InfluxDB settings\ninflux:\n  url: 'http://mine'  # hand-edited\n"
        settings.write_text(original, encoding="utf8")
        credential_cli._ensure_section(str(settings), "nuki", self._example(tmp_path))
        assert settings.read_text(encoding="utf8").startswith(original)

    def test_is_a_no_op_when_the_section_already_exists(self, tmp_path):
        """Idempotent: re-running (e.g. every dpkg-reconfigure) must not duplicate it."""
        settings = tmp_path / "settings.yaml"
        settings.write_text('mqtt:\n  broker_host: "already.here"\n', encoding="utf8")
        assert credential_cli._ensure_section(str(settings), "mqtt", self._example(tmp_path)) is False
        assert settings.read_text(encoding="utf8").count("mqtt:") == 1

    def test_set_field_works_on_a_freshly_added_section(self, tmp_path):
        """The whole point: --set-field previously failed with "no 'mqtt:' section
        found" on an upgraded install; after ensuring the section it must succeed."""
        settings = tmp_path / "settings.yaml"
        settings.write_text("influx:\n  url: 'http://x'\n", encoding="utf8")
        credential_cli._ensure_section(str(settings), "mqtt", self._example(tmp_path))
        credential_cli._rewrite_settings_field(str(settings), "mqtt", "broker_host", "mqtt.gavin.lan")
        assert yaml.safe_load(settings.read_text(encoding="utf8"))["mqtt"]["broker_host"] == "mqtt.gavin.lan"

    def test_non_mapping_settings_file_is_refused(self, tmp_path):
        """Appending a section to a scalar or list document produces a file that is
        not valid YAML at all - turning a merely-wrong settings file into one the
        service cannot load. Refuse instead, leaving the damage where it was."""
        for content in ("just a string\n", "- a\n- b\n"):
            settings = tmp_path / "settings.yaml"
            settings.write_text(content, encoding="utf8")
            with pytest.raises(credential_cli.CredentialCliError, match="not a mapping"):
                credential_cli._ensure_section(str(settings), "mqtt", self._example(tmp_path))
            assert settings.read_text(encoding="utf8") == content  # untouched

    def test_empty_settings_file_still_accepts_a_section(self, tmp_path):
        """The empty-document case must keep working - the appended section simply
        becomes the whole file."""
        settings = tmp_path / "settings.yaml"
        settings.write_text("", encoding="utf8")
        assert credential_cli._ensure_section(str(settings), "mqtt", self._example(tmp_path)) is True
        assert yaml.safe_load(settings.read_text(encoding="utf8"))["mqtt"]["broker_host"] == "mqtt.example.com"

    def test_unknown_section_raises(self, tmp_path):
        """A section the example doesn't have is an error, not a silent no-op."""
        settings = tmp_path / "settings.yaml"
        settings.write_text("influx:\n  url: 'http://x'\n", encoding="utf8")
        with pytest.raises(credential_cli.CredentialCliError, match="no 'nosuch:' section"):
            credential_cli._ensure_section(str(settings), "nosuch", self._example(tmp_path))


class TestSlotFieldCreation:
    """A bridge is added without hand-editing settings.yaml (acceptance criterion 12)."""

    def _example(self, tmp_path):
        target = tmp_path / "settings.yaml"
        target.write_text(Path("example_settings.yaml").read_text(encoding="utf8"), encoding="utf8")
        return str(target)

    def test_a_slot_host_is_created_when_absent(self, tmp_path):
        """settings.yaml is written once at install time from an example that has no host2,
        so creating the key is the difference between the documented procedure working and
        requiring a hand edit."""
        path = self._example(tmp_path)
        credential_cli._cmd_set_field("hue.host2", "upstairs.example.com", path)
        assert yaml.safe_load(Path(path).read_text(encoding="utf8"))["hue"]["host2"] == "upstairs.example.com"

    def test_creation_preserves_every_existing_byte(self, tmp_path):
        """The same property that makes _ensure_section safe: appending never rewrites what
        is already there. Comments and ordering are the whole point of the surgical editor."""
        path = self._example(tmp_path)
        before = Path(path).read_text(encoding="utf8").split("\n")
        credential_cli._cmd_set_field("hue.host2", "upstairs.example.com", path)
        after = Path(path).read_text(encoding="utf8").split("\n")
        assert [line for line in before if line not in after] == []
        assert [line for line in after if line not in before] == ['  host2: "upstairs.example.com"']

    def test_creation_lands_inside_the_section_not_under_the_next_ones_comment(self, tmp_path):
        """A block mapping's end mark sits at the *next token*, which in this comment-dense
        file is past the blank line and the following section's leading comment. Inserting
        there would put the field under the wrong section."""
        path = self._example(tmp_path)
        credential_cli._cmd_set_field("hue.host2", "upstairs.example.com", path)
        lines = Path(path).read_text(encoding="utf8").split("\n")
        inserted = next(i for i, line in enumerate(lines) if line.strip().startswith("host2:"))
        next_section = next(i for i, line in enumerate(lines) if i > inserted and line and not line[0].isspace())
        assert next_section > inserted
        assert lines[inserted].startswith("  ")  # still indented inside hue:

    def test_created_values_are_quoted_and_escaped(self, tmp_path):
        """Written as a double-quoted scalar, exactly as the replace path writes a value.
        Unquoted would parse for a hostname and then break on a value containing '#'."""
        path = self._example(tmp_path)
        credential_cli._rewrite_settings_field(path, "hue", "user2", 'tok#with"quote')
        text = Path(path).read_text(encoding="utf8")
        assert '  user2: "tok#with\\"quote"' in text
        assert yaml.safe_load(text)["hue"]["user2"] == 'tok#with"quote'

    @pytest.mark.parametrize("field", ["hsot2", "host1", "host02", "hostX", "nonsense"])
    def test_an_unrecognised_field_is_still_refused(self, tmp_path, field):
        """The refusal is what catches a typo. Creating any field on request would leave a
        mistyped key nothing reads, and a bridge uncollected with nothing complaining."""
        path = self._example(tmp_path)
        with pytest.raises(credential_cli.CredentialCliError, match="could not safely rewrite"):
            credential_cli._cmd_set_field(f"hue.{field}", "x", path)

    def test_a_slot_username_is_still_refused_as_a_plaintext_write(self, tmp_path):
        """Creatable does not mean writable in plaintext: hue.user2 is a secret, so
        --set-field must refuse it and name the credential command instead."""
        path = self._example(tmp_path)
        with pytest.raises(credential_cli.CredentialCliError) as excinfo:
            credential_cli._cmd_set_field("hue.user2", "TOKEN", path)
        assert "hue-user2" in str(excinfo.value)

    def test_a_slot_credential_is_accepted_by_the_name_argument(self):
        """A fixed choices= list could not express unbounded slots; the validator still
        refuses a typo."""
        assert credential_cli._credential_name_arg("hue-user2") == "hue-user2"
        assert credential_cli._credential_name_arg("influx-token") == "influx-token"
        with pytest.raises(argparse.ArgumentTypeError, match="unknown credential"):
            credential_cli._credential_name_arg("hue-user1")
        with pytest.raises(argparse.ArgumentTypeError):
            credential_cli._credential_name_arg("hue-usr2")

    def test_remove_reverts_a_slot_to_the_placeholder(self, tmp_path):
        """--remove indexed PLACEHOLDER_VALUES directly and would have died with a KeyError
        on a slot."""
        path = self._example(tmp_path)
        credential_cli._rewrite_settings_field(path, "hue", "user2", "REALTOKEN")
        credential_cli._rewrite_settings_field(path, "hue", "user2", placeholder_for("hue-user2"))
        assert yaml.safe_load(Path(path).read_text(encoding="utf8"))["hue"]["user2"] == "your_hue_user"

    def test_list_reports_slots_from_settings_and_flags_an_orphan(self, tmp_path, capsys):
        """Slots cannot be enumerated - there is no cap - so they are discovered from
        settings, and a credential with no matching field is surfaced rather than hidden."""
        path = self._example(tmp_path)
        credential_cli._rewrite_settings_field(path, "hue", "user2", "tok")
        credstore = tmp_path / "credstore"
        credstore.mkdir()
        (credstore / "hue-user2.cred").write_text("x", encoding="utf8")
        (credstore / "hue-user7.cred").write_text("x", encoding="utf8")
        credential_cli._cmd_list(credstore_dir=str(credstore), settings_path=path)
        out = capsys.readouterr().out
        assert "hue-user2: configured" in out
        assert "hue-user7: configured, but no matching field" in out
        assert "influx-token: not set" in out


class TestEveryFailureArrivesAsCredentialCliError:
    """main() catches CredentialCliError and nothing else.

    run_command raises ProcessError when a command has to be killed, so a hung
    systemd-creds would otherwise reach the operator as a traceback with no indication
    of what to do about it, and with an exit status nothing chose.
    """

    def test_a_hung_version_check_is_reported_not_raised_raw(self):
        with patch("johomu.credential_cli.run_command", side_effect=ProcessError("killed after 10s")):
            with pytest.raises(CredentialCliError, match="systemd-creds version"):
                _require_systemd_creds()

    def test_a_hung_encrypt_is_reported_not_raised_raw(self, tmp_path):
        with patch("johomu.credential_cli.run_command", side_effect=ProcessError("killed after 30s")):
            with pytest.raises(CredentialCliError, match="influx-token"):
                _encrypt_credential("influx-token", "a-secret", credstore_dir=str(tmp_path / "credstore"))

    def test_a_hung_decrypt_is_reported_not_raised_raw(self, tmp_path):
        credstore = tmp_path / "credstore"
        credstore.mkdir()
        (credstore / "influx-token.cred").write_text("ciphertext")
        with patch("johomu.credential_cli.run_command", side_effect=ProcessError("killed after 30s")):
            with pytest.raises(CredentialCliError, match="influx-token"):
                _decrypt_credential("influx-token", credstore_dir=str(credstore))

    def test_a_truncated_credential_is_refused_rather_than_returned_short(self, tmp_path):
        # Returning the first megabyte of an over-long value would authenticate against
        # nothing and give no clue why, which is the silent-partial-result failure the
        # capture cap is required to report rather than hide.
        credstore = tmp_path / "credstore"
        credstore.mkdir()
        (credstore / "influx-token.cred").write_text("ciphertext")
        truncated = CommandResult(
            argv=["/usr/bin/systemd-creds"], returncode=0, stdout=b"partial", stderr=b"", stdout_truncated=True
        )
        with patch("johomu.credential_cli.run_command", return_value=truncated):
            with pytest.raises(CredentialCliError, match="truncated"):
                _decrypt_credential("influx-token", credstore_dir=str(credstore))


class TestSpawnFailuresAlsoArriveAsCredentialCliError:
    """run_command raises ConfigError when systemd-creds cannot be executed at all.

    _require_systemd_creds() checks for it up front, but that check and the encrypt or
    decrypt that follows are separate moments: a package removed, a permission changed,
    or a caller reaching these helpers directly all land here instead.
    """

    def test_an_unexecutable_systemd_creds_is_reported_on_encrypt(self, tmp_path):
        with patch("johomu.credential_cli.run_command", side_effect=ConfigError("not found on PATH")):
            with pytest.raises(CredentialCliError, match="influx-token"):
                _encrypt_credential("influx-token", "a-secret", credstore_dir=str(tmp_path / "credstore"))

    def test_an_unexecutable_systemd_creds_is_reported_on_decrypt(self, tmp_path):
        credstore = tmp_path / "credstore"
        credstore.mkdir()
        (credstore / "influx-token.cred").write_text("ciphertext")
        with patch("johomu.credential_cli.run_command", side_effect=ConfigError("not found on PATH")):
            with pytest.raises(CredentialCliError, match="influx-token"):
                _decrypt_credential("influx-token", credstore_dir=str(credstore))


class TestWhichFieldsMayBeCreated:
    """Creating a field on request would destroy the refusal that catches a typo, so the
    allow-list is the only thing standing between `--set-field hue.hsot2 <address>` and a
    key nothing reads."""

    @pytest.mark.parametrize(
        "field,creatable",
        [
            pytest.param("host2", True, id="a-second-bridge"),
            pytest.param("user10", True, id="a-tenth-one"),
            pytest.param("host1", False, id="slot-1-is-not-a-slot-to-add"),
            pytest.param("hsot2", False, id="a-typo"),
            pytest.param("host2\n", False, id="a-trailing-newline"),
        ],
    )
    def test_only_a_real_bridge_slot_qualifies(self, field, creatable):
        """The last case is the anchored-match trap: `$` matches before a trailing newline,
        so "host2\\n" was a creatable field until this read the pattern with fullmatch."""
        assert credential_cli._is_creatable_field("hue", field) is creatable

    def test_no_other_section_has_creatable_fields(self):
        assert credential_cli._is_creatable_field("influx", "host2") is False


class TestReloadingSystemdReportsFailureSafely:
    """`_reload_systemd` tolerates a failure deliberately - the drop-in is already written and
    systemd picks it up at the next reload or boot - but it has to say so, and what it says
    includes systemctl's own stderr.

    This CLI configures no logging of its own, so the collector's indenting formatter is not
    on this path: an un-indented continuation line would read as its own log entry.
    """

    @staticmethod
    def _reload_with(stderr_text, caplog):
        """Run the reload against a failing systemctl and return what was logged.

        Args:
            stderr_text (str): what systemctl wrote to stderr
            caplog (pytest.LogCaptureFixture): the log capture

        Returns:
            list: the emitted records
        """
        result = SimpleNamespace(ok=False, returncode=1, stderr_text=stderr_text, stdout_text="")
        with patch("johomu.credential_cli.os.path.isdir", return_value=True):
            with patch("johomu.credential_cli.run_command", return_value=result):
                with caplog.at_level(logging.WARNING):
                    credential_cli._reload_systemd()
        return caplog.records

    def test_a_failure_is_reported(self, caplog):
        records = self._reload_with("Failed to connect to bus", caplog)
        assert records, "a failed daemon-reload said nothing at all"
        assert "takes effect later" in records[0].getMessage()

    def test_a_newline_in_the_output_cannot_forge_a_second_entry(self, caplog):
        """The whole reason it is rendered with %r rather than %s."""
        forged = "Failed\n2026-01-01 00:00:00 ERROR    this line was not written by the service"
        records = self._reload_with(forged, caplog)
        message = records[0].getMessage()
        assert "\n" not in message, f"the output reached the log as {message.count(chr(10)) + 1} lines"
        assert "\\n" in message, "the newline should survive as an escape rather than vanish"

    def test_the_output_is_still_readable(self, caplog):
        """Escaping must not cost the diagnostic - the point is to keep what systemctl said."""
        records = self._reload_with("Failed to connect to bus: No such file", caplog)
        assert "No such file" in records[0].getMessage()


class TestSystemdCredsOutputCannotForgeADiagnostic:
    """The same rule for systemd-creds' stderr, which reaches the operator by a different
    route: these are raised as CredentialCliError and main() prints the message straight to
    stderr, so an embedded newline puts a second line there that nothing wrote.

    Three call sites - the version probe, encrypt and decrypt - because a rule applied at
    one of them is a rule that silently stops holding at the other two.
    """

    # A marker that appears in no OSError text. An earlier version of this test used the
    # word "denied" and passed against a message that never reached the line under test,
    # because _encrypt_credential had failed on the real credential store first and
    # "Permission denied" satisfied the assertion.
    FORGED = "cyclotron-8811 failed\n2026-01-01 00:00:00 ERROR    this line was not written by the tool"

    @staticmethod
    def _failing(stderr_text):
        """Return a run_command result that failed with this stderr.

        Args:
            stderr_text (str): what the command wrote to stderr

        Returns:
            SimpleNamespace: a failed result
        """
        return SimpleNamespace(ok=False, returncode=1, stderr_text=stderr_text, stdout_text="", stdout_truncated=False)

    @pytest.mark.parametrize(
        "call",
        [
            pytest.param(lambda store: credential_cli._require_systemd_creds(), id="version"),
            pytest.param(
                lambda store: credential_cli._encrypt_credential("mcp_password", "s3cret", credstore_dir=store),
                id="encrypt",
            ),
            pytest.param(
                lambda store: credential_cli._decrypt_credential("mcp_password", credstore_dir=store), id="decrypt"
            ),
        ],
    )
    def test_a_newline_in_the_output_cannot_forge_a_second_line(self, call, tmp_path):
        store = tmp_path / "credstore"
        store.mkdir()
        (store / "mcp_password.cred").write_bytes(b"")
        store = str(store)
        with patch("johomu.credential_cli.run_command", return_value=self._failing(self.FORGED)):
            with pytest.raises(credential_cli.CredentialCliError) as raised:
                call(store)
        message = str(raised.value)
        assert "\n" not in message, f"the output reached the operator as {message.count(chr(10)) + 1} lines"
        assert "cyclotron-8811" in message, "escaping must not cost the diagnostic, and this must be the right failure"


class TestUsageNamesTheCommandAsInvoked:
    """Usage names whichever command was run, not one fixed name: both are installed."""

    @pytest.mark.parametrize("argv0", ["/usr/sbin/johomu-set-credential", "/opt/x/venv/bin/johomu-set-credential"])
    def test_usage_names_the_command_it_was_run_as(self, monkeypatch, argv0):
        import sys

        monkeypatch.setattr(sys, "argv", [argv0])
        assert credential_cli._build_parser().format_usage().startswith(f"usage: {Path(argv0).name} ")


class TestCollectorSettingsFile:
    """Collector settings are written to collectors.yaml, in a directory the service owns."""

    def test_set_field_writes_a_collector_setting_to_the_collector_file(self, tmp_path):
        settings_path = tmp_path / "settings.yaml"
        settings_path.write_text("openmeteo:\n  insecure: false\n")
        collectors = tmp_path / "collectors.yaml"
        collectors.write_text("openmeteo:\n  latitude: 0\n")
        _cmd_set_field("openmeteo.latitude", "51.5", str(settings_path), str(collectors))
        assert yaml.safe_load(collectors.read_text())["openmeteo"]["latitude"] == "51.5"
        assert settings_path.read_text() == "openmeteo:\n  insecure: false\n"

    def test_set_field_writes_a_fixed_setting_to_the_settings_file(self, tmp_path):
        settings_path = tmp_path / "settings.yaml"
        settings_path.write_text('hue:\n  host: "old.example.com"\n')
        collectors = tmp_path / "collectors.yaml"
        collectors.write_text("hue:\n  interval: 300\n")
        _cmd_set_field("hue.host", "new.example.com", str(settings_path), str(collectors))
        assert yaml.safe_load(settings_path.read_text())["hue"]["host"] == "new.example.com"
        assert collectors.read_text() == "hue:\n  interval: 300\n"

    def test_enable_source_writes_the_collector_file(self, tmp_path, monkeypatch):
        settings_path = tmp_path / "settings.yaml"
        settings_path.write_text("influx:\n  url: x\n")
        collectors = tmp_path / "collectors.yaml"
        collectors.write_text("sources:\n")
        monkeypatch.setattr("os.geteuid", lambda: 0)
        code = main(["--enable-source", "zappi", "--settings", str(settings_path), "--collectors", str(collectors)])
        assert code == 0
        assert yaml.safe_load(collectors.read_text())["sources"] == ["zappi"]
        assert settings_path.read_text() == "influx:\n  url: x\n"

    def test_ensure_section_adds_each_half_from_its_own_example(self, tmp_path):
        examples = tmp_path / "share"
        examples.mkdir()
        (examples / "example_settings.yaml").write_text("# Hue\nhue:\n  host: 'h'\n  user: 'u'\n")
        (examples / "example_collectors.yaml").write_text("# Hue\nhue:\n  interval: 300\n")
        settings_path = tmp_path / "settings.yaml"
        settings_path.write_text("influx:\n  url: x\n")
        collectors = tmp_path / "collectors.yaml"
        collectors.write_text("sources:\n")
        credential_cli._cmd_ensure_section(
            "hue", str(settings_path), str(examples / "example_settings.yaml"), str(collectors)
        )
        assert yaml.safe_load(settings_path.read_text())["hue"] == {"host": "h", "user": "u"}
        assert yaml.safe_load(collectors.read_text())["hue"] == {"interval": 300}

    def test_ensure_section_refuses_a_section_neither_example_has(self, tmp_path):
        examples = tmp_path / "share"
        examples.mkdir()
        (examples / "example_settings.yaml").write_text("influx:\n  url: x\n")
        (examples / "example_collectors.yaml").write_text("sources:\n")
        with pytest.raises(CredentialCliError, match="no 'nosuch:' section"):
            credential_cli._cmd_ensure_section(
                "nosuch", str(tmp_path / "settings.yaml"), str(examples / "example_settings.yaml"), str(tmp_path / "c")
            )


class TestUntrustedDirectory:
    """A symlink in a directory the service controls is never followed by this tool as root.

    Root's own directories, and the caller's, are trusted: the existing behaviour of writing
    through a symlinked settings.yaml is kept there.
    """

    def _untrusted(self, monkeypatch):
        monkeypatch.setattr(credential_cli, "_in_trusted_directory", lambda path: False)

    def test_reading_a_planted_symlink_is_refused(self, tmp_path, monkeypatch):
        target = tmp_path / "target.yaml"
        target.write_text("sources:\n  - hue\n")
        link = tmp_path / "collectors.yaml"
        link.symlink_to(target)
        self._untrusted(monkeypatch)
        with pytest.raises(CredentialCliError, match="could not read"):
            _cmd_enable_source("zappi", str(link))
        assert target.read_text() == "sources:\n  - hue\n"

    def test_writing_over_a_planted_symlink_is_refused_and_touches_neither(self, tmp_path, monkeypatch):
        target = tmp_path / "target.yaml"
        target.write_text("precious\n")
        link = tmp_path / "collectors.yaml"
        link.symlink_to(target)
        self._untrusted(monkeypatch)
        with pytest.raises(OSError, match="refusing to replace a symlink"):
            credential_cli._atomic_write(str(link), "sources:\n")
        assert target.read_text() == "precious\n"
        assert link.is_symlink()
        assert [p.name for p in tmp_path.iterdir() if p.name.startswith("tmp")] == []  # no temporary file left

    def test_ownership_is_set_through_the_file_not_its_name(self, tmp_path, monkeypatch):
        # A path-based chown of the temporary file could be steered by swapping its name.
        settings = tmp_path / "collectors.yaml"
        settings.write_text("sources:\n")
        self._untrusted(monkeypatch)
        with (
            patch("johomu.credential_cli.os.chown") as chown,
            patch("johomu.credential_cli.os.chmod") as chmod,
            patch("johomu.credential_cli.os.fchown") as fchown,
        ):
            credential_cli._atomic_write(str(settings), "sources:\n  - hue\n")
        chown.assert_not_called()
        chmod.assert_not_called()
        fchown.assert_called_once()
        assert settings.read_text() == "sources:\n  - hue\n"

    def test_a_directory_others_can_write_is_untrusted(self, tmp_path):
        shared = tmp_path / "shared"
        shared.mkdir()
        shared.chmod(0o777)
        assert credential_cli._in_trusted_directory(str(shared / "collectors.yaml")) is False

    def test_the_callers_own_directory_is_trusted(self, tmp_path):
        tmp_path.chmod(0o700)
        assert credential_cli._in_trusted_directory(str(tmp_path / "settings.yaml")) is True
