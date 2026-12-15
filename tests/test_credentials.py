"""Unit tests for johomu.credentials (systemd-creds substitution) and the
load_settings()-integrated permission check / sentinel clearing in johomu.general.
"""

import copy
import os
import re
import stat
import tempfile
from pathlib import Path
import pytest
from johomu.credentials import (
    CREDENTIAL_FIELDS,
    apply_credential_substitution,
    credential_field,
    credential_name_for,
    known_credential_field,
    is_credential_field,
    is_credential_name,
    PLACEHOLDER_VALUES,
    placeholder_for,
    sentinel_for,
    slot_credential_names,
)
from johomu.exceptions import InternalError
from johomu.general import _restricting_advice, load_settings, readable_beyond_the_service
from johomu.exceptions import ConfigError
from tests.harness.settings_files import write_settings


class TestApplyCredentialSubstitution:
    """Tests for apply_credential_substitution."""

    def test_noop_when_credentials_directory_unset(self, sample_settings, monkeypatch):
        """No substitution happens when CREDENTIALS_DIRECTORY is unset."""
        monkeypatch.delenv("CREDENTIALS_DIRECTORY", raising=False)
        before = copy.deepcopy(sample_settings)
        result = apply_credential_substitution(sample_settings)
        assert result == before

    def test_noop_ignores_stray_matching_file_when_env_unset(self, sample_settings, monkeypatch, tmp_path):
        """Even if a file matching a credential name exists elsewhere, nothing happens
        without CREDENTIALS_DIRECTORY pointing at it."""
        monkeypatch.delenv("CREDENTIALS_DIRECTORY", raising=False)
        (tmp_path / "influx-token").write_text("should-not-be-used")
        before = copy.deepcopy(sample_settings)
        result = apply_credential_substitution(sample_settings)
        assert result == before

    def test_substitutes_each_known_credential(self, sample_settings, monkeypatch, tmp_path):
        """Every known credential name present as a file gets overlaid into settings."""
        for name in CREDENTIAL_FIELDS:
            (tmp_path / name).write_text(f"value-for-{name}\n")
        monkeypatch.setenv("CREDENTIALS_DIRECTORY", str(tmp_path))
        result = apply_credential_substitution(sample_settings)
        assert result["influx"]["token"] == "value-for-influx-token"
        assert result["influx"]["user"] == "value-for-influx-user"
        assert result["influx"]["password"] == "value-for-influx-password"
        assert result["hue"]["user"] == "value-for-hue-user"
        assert result["myenergi"]["apikey"] == "value-for-myenergi-apikey"
        assert result["octopus"]["api_key"] == "value-for-octopus-api-key"

    def test_strips_only_trailing_newlines_not_meaningful_whitespace(self, sample_settings, monkeypatch, tmp_path):
        """Only a trailing line ending is stripped - a password can legitimately
        start/end with spaces, and blindly stripping all whitespace would silently
        corrupt one instead of preserving it exactly as encrypted."""
        (tmp_path / "hue-user").write_text("  secret-value  \n\n")
        monkeypatch.setenv("CREDENTIALS_DIRECTORY", str(tmp_path))
        result = apply_credential_substitution(sample_settings)
        assert result["hue"]["user"] == "  secret-value  "

    def test_non_utf8_credential_file_does_not_crash(self, sample_settings, monkeypatch, tmp_path, caplog):
        """systemd credentials are arbitrary bytes with no guarantee of being
        valid UTF-8 - a bad one must be logged and skipped, not crash
        load_settings() with an unhandled UnicodeDecodeError."""
        (tmp_path / "hue-user").write_bytes(b"\xff\xfe not valid utf-8")
        monkeypatch.setenv("CREDENTIALS_DIRECTORY", str(tmp_path))
        original = sample_settings["hue"]["user"]
        with caplog.at_level("WARNING"):
            result = apply_credential_substitution(sample_settings)
        assert result["hue"]["user"] == original  # left alone, not substituted
        assert any("Could not read credential" in r.message for r in caplog.records)

    def test_ignores_unrelated_files_in_directory(self, sample_settings, monkeypatch, tmp_path):
        """Extra, unrelated files in CREDENTIALS_DIRECTORY don't cause errors or changes."""
        (tmp_path / "some-other-credential").write_text("irrelevant")
        monkeypatch.setenv("CREDENTIALS_DIRECTORY", str(tmp_path))
        before = copy.deepcopy(sample_settings)
        result = apply_credential_substitution(sample_settings)
        assert result == before

    def test_leaves_field_alone_when_file_absent(self, sample_settings, monkeypatch, tmp_path):
        """A credential name with no corresponding file leaves that field untouched."""
        monkeypatch.setenv("CREDENTIALS_DIRECTORY", str(tmp_path))
        result = apply_credential_substitution(sample_settings)
        assert result["influx"].get("token") is None

    def test_creates_missing_top_level_block(self, sample_settings, monkeypatch, tmp_path):
        """A credential for a block absent from settings.yaml creates that block."""
        del sample_settings["hue"]
        (tmp_path / "hue-user").write_text("secret-value")
        monkeypatch.setenv("CREDENTIALS_DIRECTORY", str(tmp_path))
        result = apply_credential_substitution(sample_settings)
        assert result["hue"]["user"] == "secret-value"

    def test_non_mapping_top_level_key_does_not_crash(self, sample_settings, monkeypatch, tmp_path, caplog):
        """A malformed settings.yaml (e.g. `hue: "oops"` instead of a mapping) must
        not crash substitution with a TypeError - that would happen before
        validate_settings() gets a chance to report it as a proper ConfigError."""
        sample_settings["hue"] = "oops"
        (tmp_path / "hue-user").write_text("secret-value")
        monkeypatch.setenv("CREDENTIALS_DIRECTORY", str(tmp_path))
        with caplog.at_level("WARNING"):
            result = apply_credential_substitution(sample_settings)
        assert result["hue"] == "oops"  # left alone for validate_settings() to catch
        assert any("is not a mapping" in r.message for r in caplog.records)

    def test_non_mapping_list_top_level_key_does_not_crash(self, sample_settings, monkeypatch, tmp_path):
        sample_settings["influx"] = []
        (tmp_path / "influx-token").write_text("secret-value")
        monkeypatch.setenv("CREDENTIALS_DIRECTORY", str(tmp_path))
        result = apply_credential_substitution(sample_settings)  # does not raise
        assert result["influx"] == []


class TestReadableBeyondTheService:
    """Which group read the permission check accepts as the service's own.

    Tested on a status built for the purpose, because a test cannot make a file root owns.
    """

    SERVICE_GID = 4321

    @staticmethod
    def _status(mode, uid, gid):
        return os.stat_result((stat.S_IFREG | mode, 0, 0, 1, uid, gid, 0, 0, 0, 0))

    @pytest.mark.parametrize(
        ("mode", "uid", "gid", "readable"),
        [
            pytest.param(0o640, 0, SERVICE_GID, False, id="root-owned-read-through-the-service-group"),
            pytest.param(0o600, 1000, 1000, False, id="owner-only"),
            pytest.param(0o644, 0, SERVICE_GID, True, id="everyone-can-read"),
            pytest.param(0o640, 0, 5555, True, id="another-group"),
            pytest.param(0o640, 1000, SERVICE_GID, True, id="service-group-but-not-root-owned"),
            pytest.param(0o604, 0, SERVICE_GID, True, id="others-but-not-the-group"),
        ],
    )
    def test_only_a_root_owned_file_read_through_the_service_group_is_the_service_s_own(self, mode, uid, gid, readable):
        assert readable_beyond_the_service(self._status(mode, uid, gid), self.SERVICE_GID) is readable

    @pytest.mark.skipif(os.geteuid() == 0, reason="the advice differs when the service runs as root")
    def test_the_advice_for_a_root_owned_file_keeps_the_service_able_to_read_it(self):
        """chmod 600 on a file root owns would lock out a service that is not root."""
        advice = _restricting_advice(self._status(0o644, 0, 0), "/etc/x/settings.yaml")
        assert advice.startswith("chown root:")
        assert advice.endswith("chmod 640 /etc/x/settings.yaml")

    def test_the_advice_for_a_file_the_service_owns_is_owner_only(self):
        advice = _restricting_advice(self._status(0o644, os.geteuid() or 1000, 0), "/srv/settings.yaml")
        assert advice == "chmod 600 /srv/settings.yaml"


class TestSettingsFilePermissionCheck:
    """Integration tests for _enforce_settings_file_permissions via load_settings()."""

    def _write_settings(self, settings, mode):
        with tempfile.NamedTemporaryFile(mode="w", suffix=".yml", delete=False) as f:
            path = f.name
        write_settings(path, settings)
        os.chmod(path, mode)
        return path

    def test_0600_with_real_secret_loads_clean(self, sample_settings, caplog):
        """A 0600 file with a real secret loads with no warning, regardless of enforce_permissions."""
        sample_settings["enforce_permissions"] = True
        path = self._write_settings(sample_settings, stat.S_IRUSR | stat.S_IWUSR)
        try:
            with caplog.at_level("WARNING"):
                result = load_settings(settings_file=path)
            assert result["influx"]["user"] == "influx_user"
            assert not any("readable by group/other" in r.message for r in caplog.records)
        finally:
            Path(path).unlink(missing_ok=True)

    def test_0644_warns_when_the_only_real_secret_is_in_a_bridge_slot(self, sample_settings, caplog):
        """A token hand-written into hue.user2 makes the file secret-bearing.

        The permission check sweeps the static credential table plus whatever slots the
        settings actually declare; if it swept only the table, a file whose sole real
        secret lives in a numbered slot would read as placeholder-only and 0644 would be
        passed as safe.
        """
        for block, field in (("influx", "user"), ("influx", "password"), ("myenergi", "apikey")):
            sample_settings[block][field] = placeholder_for(f"{block}-{field}")
        sample_settings["hue"]["user"] = placeholder_for("hue-user")
        sample_settings["hue"]["host2"] = "bridge2.example.com"
        sample_settings["hue"]["user2"] = "a-real-looking-token"
        path = self._write_settings(sample_settings, stat.S_IRUSR | stat.S_IWUSR | stat.S_IRGRP)
        try:
            with caplog.at_level("WARNING"):
                load_settings(settings_file=path)
            assert "readable by group/other" in caplog.text
        finally:
            Path(path).unlink(missing_ok=True)

    def test_0644_with_only_placeholders_loads_clean(self, sample_settings, caplog):
        """A 0644 file containing only placeholder/sentinel values doesn't warn - this
        is what makes 644 safe as the fresh-install default mode."""
        sample_settings["hue"]["user"] = "your_hue_user"
        sample_settings["influx"]["user"] = "your_influx_user"
        sample_settings["influx"]["password"] = "your_influx_password"
        sample_settings["myenergi"]["apikey"] = "your_api_key"
        path = self._write_settings(sample_settings, 0o644)
        try:
            with caplog.at_level("WARNING"):
                load_settings(settings_file=path)
            assert not any("readable by group/other" in r.message for r in caplog.records)
        finally:
            Path(path).unlink(missing_ok=True)

    def test_0644_with_sentinel_values_does_not_warn_on_permissions(self, sample_settings, caplog):
        """A 0644 file whose credential fields hold systemd-creds sentinels doesn't
        trigger the permission warning - the sentinel-clearing step (tested
        separately below) then correctly fails validation afterward since, with
        CREDENTIALS_DIRECTORY unset in this test, nothing actually substitutes real
        values back in; that's a validation concern, not a permissions one, and this
        test only asserts the permissions side stayed quiet."""
        sample_settings["hue"]["user"] = sentinel_for("hue-user")
        sample_settings["influx"]["user"] = sentinel_for("influx-user")
        sample_settings["influx"]["password"] = sentinel_for("influx-password")
        sample_settings["myenergi"]["apikey"] = sentinel_for("myenergi-apikey")
        path = self._write_settings(sample_settings, 0o644)
        try:
            with caplog.at_level("WARNING"):
                with pytest.raises(ConfigError):
                    load_settings(settings_file=path)
            assert not any("readable by group/other" in r.message for r in caplog.records)
        finally:
            Path(path).unlink(missing_ok=True)

    def test_0644_with_real_secret_warns_but_loads(self, sample_settings, caplog):
        """A 0644 file with a real-looking secret and enforce_permissions unset (or
        false) logs a warning but still loads."""
        path = self._write_settings(sample_settings, 0o644)
        try:
            with caplog.at_level("WARNING"):
                result = load_settings(settings_file=path)
            assert result["influx"]["user"] == "influx_user"
            assert any("readable by group/other" in r.message for r in caplog.records)
        finally:
            Path(path).unlink(missing_ok=True)

    def test_0644_with_a_different_fields_placeholder_still_warns(self, sample_settings, caplog):
        """A real secret that happens to equal a *different* credential field's
        placeholder text (e.g. influx.user == myenergi.apikey's placeholder) must
        still be treated as a real secret - _contains_real_secret() must compare
        against each field's own placeholder, not the placeholder set as a whole.
        Every *other* credential field is set to its own genuine placeholder, so
        only the one deliberately-mismatched field under test can trigger this."""
        sample_settings["hue"]["user"] = "your_hue_user"
        sample_settings["influx"]["password"] = "your_influx_password"
        sample_settings["myenergi"]["apikey"] = "your_api_key"
        sample_settings["influx"]["user"] = "your_api_key"  # myenergi-apikey's placeholder, not influx-user's
        path = self._write_settings(sample_settings, 0o644)
        try:
            with caplog.at_level("WARNING"):
                load_settings(settings_file=path)
            assert any("readable by group/other" in r.message for r in caplog.records)
        finally:
            Path(path).unlink(missing_ok=True)

    def test_0644_with_falsy_but_real_value_still_warns(self, sample_settings, caplog):
        """A credential field holding a falsy-but-real value (e.g. an unquoted `0`
        in YAML, parsed as an int) must still be treated as a real secret - `not
        value` would incorrectly treat it the same as a genuinely absent value.
        Every *other* credential field is set to its own genuine placeholder, so
        only the deliberately-falsy field under test can trigger this."""
        sample_settings["influx"]["user"] = "your_influx_user"
        sample_settings["influx"]["password"] = "your_influx_password"
        sample_settings["myenergi"]["apikey"] = "your_api_key"
        sample_settings["hue"]["user"] = 0
        path = self._write_settings(sample_settings, 0o644)
        try:
            with caplog.at_level("WARNING"):
                load_settings(settings_file=path)
            assert any("readable by group/other" in r.message for r in caplog.records)
        finally:
            Path(path).unlink(missing_ok=True)

    def test_0644_with_real_secret_and_enforce_true_raises(self, sample_settings, caplog):
        """A 0644 file with a real secret and enforce_permissions: true refuses to load."""
        sample_settings["enforce_permissions"] = True
        path = self._write_settings(sample_settings, 0o644)
        try:
            with caplog.at_level("WARNING"):
                with pytest.raises(ConfigError):
                    load_settings(settings_file=path)
            assert any("readable by group/other" in r.message for r in caplog.records)
        finally:
            Path(path).unlink(missing_ok=True)

    def test_0644_with_real_secret_and_quoted_false_string_does_not_raise(self, sample_settings, caplog):
        """A mistakenly-quoted enforce_permissions: "false" (a truthy Python string,
        despite reading as "false") must not be treated as enforcement being enabled -
        only the real YAML boolean True should trigger a refusal to start."""
        sample_settings["enforce_permissions"] = "false"
        path = self._write_settings(sample_settings, 0o644)
        try:
            with caplog.at_level("WARNING"):
                result = load_settings(settings_file=path)
            assert result["influx"]["user"] == "influx_user"
            assert any("readable by group/other" in r.message for r in caplog.records)
        finally:
            Path(path).unlink(missing_ok=True)


class TestClearUnsubstitutedCredentialSentinels:
    """Integration tests via load_settings(): a sentinel left in place without a
    matching systemd credential file must not pass validation as if it were real."""

    def test_bridge_slot_sentinel_is_blanked_too(self, sample_settings, monkeypatch):
        """A slot sentinel with no credential behind it is blanked like a static one.

        Left in place it is a non-empty string, so it satisfies every truthiness check
        downstream and the bridge is treated as configured - then fails authentication on
        every cycle instead of being reported as unset once.
        """
        monkeypatch.delenv("CREDENTIALS_DIRECTORY", raising=False)
        sample_settings["hue"]["host2"] = "bridge2.example.com"
        sample_settings["hue"]["user2"] = sentinel_for("hue-user2")
        with tempfile.NamedTemporaryFile(mode="w", suffix=".yml", delete=False) as f:
            path = f.name
        write_settings(path, sample_settings)
        os.chmod(path, stat.S_IRUSR | stat.S_IWUSR)
        try:
            result = load_settings(settings_file=path)
        finally:
            Path(path).unlink(missing_ok=True)
        assert result["hue"]["user2"] == ""

    def test_sentinel_without_substitution_fails_validation(self, sample_settings, monkeypatch):
        """A sentinel-valued required field, with CREDENTIALS_DIRECTORY unset (so it's
        never replaced), is blanked before validate_settings() runs and so is
        correctly reported as missing rather than accepted as real."""
        monkeypatch.delenv("CREDENTIALS_DIRECTORY", raising=False)
        sample_settings["influx"]["user"] = sentinel_for("influx-user")
        sample_settings["influx"]["password"] = sentinel_for("influx-password")
        with tempfile.NamedTemporaryFile(mode="w", suffix=".yml", delete=False) as f:
            path = f.name
        write_settings(path, sample_settings)
        os.chmod(path, stat.S_IRUSR | stat.S_IWUSR)
        try:
            with pytest.raises(ConfigError):
                load_settings(settings_file=path)
        finally:
            Path(path).unlink(missing_ok=True)

    def test_influx_token_sentinel_raises_specific_error_not_misclassified_as_v1(self, sample_settings, monkeypatch):
        """influx.token specifically must not be silently blanked like the other
        sentinel fields - doing so would flip validate_settings()'s
        is_v2 = bool(token) check to False, misclassifying a broken v2 config as
        v1 and producing a confusing "<source>.db is required for v1" error for a
        source that only defines bucket (valid v2 shorthand) and was never using
        v1 authentication at all."""
        monkeypatch.delenv("CREDENTIALS_DIRECTORY", raising=False)
        sample_settings["influx"] = {
            "url": "https://influx.example.com:8086",
            "org": "myorg",
            "token": sentinel_for("influx-token"),
        }
        sample_settings["sources"] = ["zappi"]
        sample_settings["zappi"] = {"interval": 300, "bucket": "zappi_bucket", "serial": "12345"}
        with tempfile.NamedTemporaryFile(mode="w", suffix=".yml", delete=False) as f:
            path = f.name
        write_settings(path, sample_settings)
        os.chmod(path, stat.S_IRUSR | stat.S_IWUSR)
        try:
            with pytest.raises(ConfigError, match="migrated to systemd-creds but could not be loaded"):
                load_settings(settings_file=path)
        finally:
            Path(path).unlink(missing_ok=True)


class TestSlotCredentials:
    """Numbered Hue bridge usernames are credentials like any other.

    Before this, every consumer asked "is it in CREDENTIAL_FIELDS?" - a static table that
    cannot express an unbounded number of slots. The two security-relevant consequences were
    that `--set-field hue.user2 <token>` would write a real token into settings.yaml in
    plaintext, and that the settings-file permissions check could not see it.
    """

    @pytest.mark.parametrize(
        "name, expected",
        [
            ("influx-token", ("influx", "token")),
            ("hue-user", ("hue", "user")),
            ("hue-user2", ("hue", "user2")),
            ("hue-user10", ("hue", "user10")),
            ("hue-user99", ("hue", "user99")),
        ],
    )
    def test_recognised_names_map_to_their_field(self, name, expected):
        assert credential_field(name) == expected
        assert is_credential_name(name)

    @pytest.mark.parametrize("name", ["hue-user1", "hue-user0", "hue-user02", "hue-userX", "hue-host2", "nope"])
    def test_non_canonical_or_unknown_names_are_not_credentials(self, name):
        """hue-user1 would be a second way to spell slot 1, hue-user02 a second way to spell
        slot 2, and hue-host2 is not a secret at all."""
        assert credential_field(name) is None
        assert not is_credential_name(name)

    @pytest.mark.parametrize("name, expected", [("influx-token", ("influx", "token")), ("hue-user3", ("hue", "user3"))])
    def test_a_known_name_maps_as_the_lookup_does(self, name, expected):
        assert known_credential_field(name) == expected

    @pytest.mark.parametrize("name", ["hue-user1", "nope"])
    def test_a_name_that_is_no_credential_is_a_fault_named_as_such(self, name):
        """A caller asking for a name it believes is a credential has a bug, which stays a crash."""
        with pytest.raises(InternalError, match=f"credential {name!r} is kept: no credential is called that"):
            known_credential_field(name)

    @pytest.mark.parametrize(
        "section, field, expected",
        [
            ("hue", "user", "hue-user"),
            ("hue", "user3", "hue-user3"),
            ("influx", "token", "influx-token"),
            ("hue", "user1", None),
            ("hue", "host2", None),
            ("speedtest", "user2", None),
        ],
    )
    def test_settings_paths_map_back_to_their_credential(self, section, field, expected):
        """The inverse direction is what lets --set-field refuse a secret field and name the
        right command in the refusal."""
        assert credential_name_for(section, field) == expected
        assert is_credential_field(section, field) is (expected is not None)

    def test_a_slot_shares_slot_ones_placeholder(self):
        """Every Hue username field carries the same example text, and --remove needs a
        placeholder for a slot - it used to index PLACEHOLDER_VALUES directly and would have
        died with a KeyError."""
        assert placeholder_for("hue-user2") == placeholder_for("hue-user")
        assert placeholder_for("nope") is None

    def test_slots_are_discovered_from_settings_in_slot_order(self):
        """Discovered, not enumerated - which is what removes the cap. Numeric order, so
        user10 comes after user2 rather than sorting before it as a string."""
        settings = {"hue": {"host": "a", "user": "t", "user2": "t2", "user10": "t10", "host3": "c"}}
        assert slot_credential_names(settings) == ["hue-user2", "hue-user10"]

    @pytest.mark.parametrize("settings", [{}, {"hue": None}, {"hue": "oops"}, {"hue": {}}, None])
    def test_slot_discovery_survives_a_malformed_block(self, settings):
        assert slot_credential_names(settings) == []

    def test_substitution_applies_a_slot_credential(self, monkeypatch, tmp_path):
        """The directory listing drives substitution now, so an unbounded slot works where
        iterating the static table could not reach it."""
        creds = tmp_path / "creds"
        creds.mkdir()
        (creds / "hue-user2").write_text("UPSTAIRS_TOKEN", encoding="utf8")
        (creds / "hue-user99").write_text("FAR_TOKEN", encoding="utf8")
        (creds / "not-ours").write_text("ignored", encoding="utf8")
        monkeypatch.setenv("CREDENTIALS_DIRECTORY", str(creds))
        settings = {"hue": {"host": "a", "user": "t1", "host2": "b", "user2": "placeholder"}}
        apply_credential_substitution(settings)
        assert settings["hue"]["user2"] == "UPSTAIRS_TOKEN"
        assert settings["hue"]["user99"] == "FAR_TOKEN"
        assert "not-ours" not in settings["hue"]

    def test_substitution_ignores_a_non_credential_filename(self, monkeypatch, tmp_path):
        """LoadCredentialEncrypted= is not exclusive to this tool, so an unrelated credential
        in the directory must not be written anywhere."""
        creds = tmp_path / "creds"
        creds.mkdir()
        (creds / "hue-user1").write_text("non-canonical", encoding="utf8")
        monkeypatch.setenv("CREDENTIALS_DIRECTORY", str(creds))
        settings = {"hue": {"host": "a", "user": "t1"}}
        apply_credential_substitution(settings)
        assert "user1" not in settings["hue"]

    def test_unreadable_credentials_directory_does_not_crash(self, monkeypatch, tmp_path):
        """A missing directory must leave load_settings() working, not raise."""
        monkeypatch.setenv("CREDENTIALS_DIRECTORY", str(tmp_path / "nope"))
        settings = {"hue": {"host": "a", "user": "t1"}}
        assert apply_credential_substitution(settings) is settings


class TestExamplePlaceholdersAreRecognised:
    """Every placeholder-looking value shipped in example_settings.yaml must actually be a
    placeholder the code recognises.

    Regression guard for a real defect: the commented multi-bridge example offered
    ``user2: "your_second_hue_user"``, which is not in PLACEHOLDER_VALUES. Uncommenting it
    as-is made slot 2 enumerate as a *usable* bridge holding a fake token - so a worker
    started and authenticated in a loop forever - and made the group/other-readable check
    report a real secret that was not one. Prose telling the next person to reuse the
    existing placeholder text would not fail CI; this does.
    """

    def test_every_credential_placeholder_in_the_example_is_a_known_placeholder(self):
        example = Path(__file__).resolve().parent.parent / "example_settings.yaml"
        # Credential-bearing field names, from the table itself - plus numbered bridge slots,
        # which are credentials too. Identity fields (an MPAN, a device serial) are excluded
        # deliberately: they are not secrets and nothing treats their values as placeholders.
        credential_fields = {field for _, field in CREDENTIAL_FIELDS.values()}
        offenders = []
        for line in example.read_text().splitlines():
            # Commented lines included on purpose: the commented slot example is exactly
            # where this went wrong, and it is copy-paste-ready by design.
            match = re.match(r'\s*#?\s*([a-z0-9_]+):\s*"([^"]*)"\s*$', line)
            if not match:
                continue
            key, value = match.group(1), match.group(2)
            is_slot = re.fullmatch(r"user\d+", key)
            if (key in credential_fields or is_slot) and value not in PLACEHOLDER_VALUES.values():
                offenders.append(f"{key}: {value!r}")
        assert not offenders, (
            f"example_settings.yaml gives credential field(s) a value the code does not treat as a "
            f"placeholder: {offenders}. Reuse one of {sorted(v for v in PLACEHOLDER_VALUES.values() if v)} "
            f"- otherwise it is read as a real credential the moment anyone uncomments it, which starts a "
            f"worker that authenticates in a loop and trips the real-secret permissions check."
        )


class TestASlotSuffixIsWholeString:
    """`$` matches before a trailing newline, so an anchored pattern checked with match() is
    not a whole-string test - and this one decides which bridge slot a credential overlays."""

    @pytest.mark.parametrize("suffix", ["2\n", "2\nrm -rf", "2 "])
    def test_a_suffix_with_trailing_text_is_not_canonical(self, suffix):
        from johomu.credentials import _slot_suffix

        assert _slot_suffix(f"hue_host{suffix}", "hue_host") is None

    @pytest.mark.parametrize("suffix", ["2", "3", "17"])
    def test_a_plain_suffix_still_is(self, suffix):
        from johomu.credentials import _slot_suffix

        assert _slot_suffix(f"hue_host{suffix}", "hue_host") == suffix
