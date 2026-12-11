"""Unit tests for toinflux.general (load_settings, get_class)."""

import calendar
import logging
import math
import re
from logging.handlers import RotatingFileHandler
import io
import os
import tempfile
import datetime
import subprocess
import sys
import textwrap
import time
import zoneinfo
from pathlib import Path
from unittest.mock import patch
import pytest
import yaml
from toinflux.general import (
    IndentedFormatter,
    RepeatingProblem,
    configure_logging,
    disabled_source_problem,
    enabled_sources,
    listed_sources,
    MCP_DEFAULT_BIND_ADDRESS,
    expand_sources,
    flatten_dict,
    get_class,
    load_settings,
    mcp_block_errors,
    mcp_enabled,
    next_collection_time,
    parse_collect_at,
    parse_mcp_bind_address,
    render_external,
    render_values,
    validate_settings,
)
from toinflux.exceptions import ConfigError


class TestLoadSettings:
    """Tests for load_settings function."""

    def test_returns_parsed_yaml(self, sample_settings):
        """load_settings returns the parsed YAML dictionary."""
        with tempfile.NamedTemporaryFile(mode="w", suffix=".yml", delete=False) as f:
            yaml.dump(sample_settings, f)
            path = f.name
        try:
            result = load_settings(settings_file=path)
            assert result == sample_settings
        finally:
            Path(path).unlink(missing_ok=True)

    def test_returns_correct_values(self, sample_settings):
        """load_settings returns dictionary with expected keys and values."""
        with tempfile.NamedTemporaryFile(mode="w", suffix=".yml", delete=False) as f:
            yaml.dump(sample_settings, f)
            path = f.name
        try:
            result = load_settings(settings_file=path)
            assert result["sources"] == ["hue", "zappi", "speedtest"]
        finally:
            Path(path).unlink(missing_ok=True)

    def test_file_not_found_raises_config_error(self):
        """load_settings raises ConfigError when file is missing."""
        with tempfile.TemporaryDirectory() as tmp:
            missing = os.path.join(tmp, "missing.yml")
            with pytest.raises(ConfigError):
                load_settings(settings_file=missing)

    def test_invalid_yaml_raises_config_error(self):
        """load_settings raises ConfigError on YAML error."""
        with tempfile.NamedTemporaryFile(mode="w", suffix=".yml", delete=False) as f:
            f.write("invalid: yaml: [[[")
            path = f.name
        try:
            with pytest.raises(ConfigError):
                load_settings(settings_file=path)
        finally:
            Path(path).unlink(missing_ok=True)

    def test_empty_yaml_raises_config_error(self):
        """load_settings raises ConfigError on empty YAML file."""
        with tempfile.NamedTemporaryFile(mode="w", suffix=".yml", delete=False) as f:
            f.write("")
            path = f.name
        try:
            with pytest.raises(ConfigError):
                load_settings(settings_file=path)
        finally:
            Path(path).unlink(missing_ok=True)

    def test_loads_from_yaml_extension(self, sample_settings):
        """load_settings reads a file with the .yaml extension."""
        with tempfile.NamedTemporaryFile(mode="w", suffix=".yaml", delete=False) as f:
            yaml.dump(sample_settings, f)
            path = f.name
        try:
            result = load_settings(settings_file=path)
            assert result == sample_settings
        finally:
            Path(path).unlink(missing_ok=True)

    def test_falls_back_to_yml_when_yaml_missing(self, sample_settings):
        """load_settings falls back to .yml when the .yaml file does not exist."""
        with tempfile.TemporaryDirectory() as tmp:
            yml_path = os.path.join(tmp, "settings.yml")
            yaml_path = os.path.join(tmp, "settings.yaml")
            with open(yml_path, "w", encoding="utf8") as f:
                yaml.dump(sample_settings, f)
            result = load_settings(settings_file=yaml_path)
            assert result == sample_settings

    def test_no_fallback_when_yaml_exists(self, sample_settings):
        """load_settings uses .yaml and does not fall back when .yaml exists."""
        import copy

        yaml_settings = copy.deepcopy(sample_settings)
        yaml_settings["stagger_seconds"] = 999
        with tempfile.TemporaryDirectory() as tmp:
            yml_path = os.path.join(tmp, "settings.yml")
            yaml_path = os.path.join(tmp, "settings.yaml")
            with open(yml_path, "w", encoding="utf8") as f:
                yaml.dump(sample_settings, f)
            with open(yaml_path, "w", encoding="utf8") as f:
                yaml.dump(yaml_settings, f)
            result = load_settings(settings_file=yaml_path)
            assert result["stagger_seconds"] == 999

    def test_validation_error_log_uses_the_actual_resolved_path(self, sample_settings, caplog):
        """load_settings labels validation error logs with the real resolved path, not 'settings.yaml'."""
        del sample_settings["influx"]["url"]
        with tempfile.NamedTemporaryFile(mode="w", suffix=".yml", delete=False) as f:
            yaml.dump(sample_settings, f)
            path = f.name
        try:
            with caplog.at_level("CRITICAL"):
                with pytest.raises(ConfigError):
                    load_settings(settings_file=path)
            assert any(f"{path}: influx.url is required" in r.message for r in caplog.records)
        finally:
            Path(path).unlink(missing_ok=True)

    def test_defaults_to_settings_yaml_when_omitted(self):
        """load_settings() with no argument resolves to settings.yaml in the project root."""
        with patch("toinflux.general.open", side_effect=FileNotFoundError):
            with pytest.raises(ConfigError):
                load_settings()


class TestValidateSettings:
    """Tests for validate_settings function."""

    def test_valid_v1_settings_passes(self, sample_settings):
        """validate_settings does not exit for valid v1 settings."""
        validate_settings(sample_settings)

    def test_valid_v2_settings_passes(self, sample_settings):
        """validate_settings does not exit for valid v2 settings."""
        sample_settings["influx"] = {"url": "http://influx.example.com:8086", "token": "tok", "org": "myorg"}
        sample_settings["hue"]["bucket"] = "hue_bucket"
        del sample_settings["hue"]["db"]
        validate_settings(sample_settings)

    def test_missing_influx_url_raises_config_error(self, sample_settings):
        """validate_settings raises ConfigError when influx.url is missing."""
        del sample_settings["influx"]["url"]
        with pytest.raises(ConfigError):
            validate_settings(sample_settings)

    def test_missing_influx_credentials_raises_config_error(self, sample_settings):
        """validate_settings raises ConfigError when neither v1 nor v2 credentials are present."""
        del sample_settings["influx"]["user"]
        del sample_settings["influx"]["password"]
        with pytest.raises(ConfigError):
            validate_settings(sample_settings)

    def test_v2_token_without_org_raises_config_error(self, sample_settings):
        """validate_settings raises ConfigError when token is present but org is missing."""
        sample_settings["influx"]["token"] = "mytoken"
        with pytest.raises(ConfigError):
            validate_settings(sample_settings)

    def test_duplicate_sources_raise_config_error(self, sample_settings):
        """validate_settings raises ConfigError when the sources list repeats an entry -
        two workers for one source name would share (and race on) one write buffer."""
        sample_settings["sources"] = ["hue", "hue", "zappi"]
        with pytest.raises(ConfigError, match="duplicate"):
            validate_settings(sample_settings)

    def test_missing_source_section_raises_config_error(self, sample_settings):
        """validate_settings raises ConfigError when a configured source has no settings section."""
        sample_settings["sources"] = ["hue", "nosuchsource"]
        with pytest.raises(ConfigError):
            validate_settings(sample_settings)

    def test_missing_interval_raises_config_error(self, sample_settings):
        """validate_settings raises ConfigError when a source is missing interval."""
        del sample_settings["hue"]["interval"]
        with pytest.raises(ConfigError):
            validate_settings(sample_settings)

    def test_scalar_sources_raises_config_error(self, sample_settings):
        """A scalar sources value (sources: hue) reports a clear ConfigError instead of
        being iterated character-by-character."""
        sample_settings["sources"] = "hue"
        with pytest.raises(ConfigError, match="sources must be a list"):
            validate_settings(sample_settings)

    def test_mapping_sources_raises_config_error(self, sample_settings):
        """A mapping sources value (sources: {hue: true}) is likewise a clear ConfigError."""
        sample_settings["sources"] = {"hue": True}
        with pytest.raises(ConfigError, match="sources must be a list"):
            validate_settings(sample_settings)

    def test_missing_db_and_bucket_raises_config_error(self, sample_settings):
        """validate_settings raises ConfigError when a source has neither db nor bucket."""
        del sample_settings["hue"]["db"]
        with pytest.raises(ConfigError):
            validate_settings(sample_settings)

    def test_non_bool_mcp_read_write_raises_config_error(self, sample_settings):
        """validate_settings rejects a non-bool <source>.mcp_read_write (e.g. the
        string 'true'), so a mistyped device-control opt-in fails loud at config
        time rather than silently leaving control off (mcp_write_enabled is strict
        `is True`). Covers the general per-source validation, not just Hue."""
        sample_settings["hue"]["mcp_read_write"] = "true"
        with pytest.raises(ConfigError, match="mcp_read_write must be true or false"):
            validate_settings(sample_settings)

    def test_bool_mcp_read_write_is_accepted(self, sample_settings):
        """A real boolean mcp_read_write passes validation."""
        sample_settings["hue"]["mcp_read_write"] = True
        validate_settings(sample_settings)

    @pytest.mark.parametrize(
        "bad,expected",
        [
            (float("nan"), "interval must be a finite number"),
            (float("inf"), "interval must be a finite number"),
            ("300", "interval must be a number of seconds"),
            (True, "interval must be a number of seconds"),
            (0, "interval must be greater than zero"),
            (-5, "interval must be greater than zero"),
        ],
    )
    def test_an_unusable_interval_raises_config_error(self, sample_settings, bad, expected):
        """Presence was the only check, so `interval: .nan` passed --check-config and then
        reached a worker's time.sleep, which raises. The same is true of a string, a bool
        and anything at or below zero, none of which sleep accepts and all of which a YAML
        file can hold.

        The accepted shape is the one _stall_threshold_seconds already requires before it
        will use the value.
        """
        sample_settings["hue"]["interval"] = bad
        with pytest.raises(ConfigError, match=expected):
            validate_settings(sample_settings)

    def test_a_usable_interval_is_accepted(self, sample_settings):
        for value in (1, 300, 12.5):
            sample_settings["hue"]["interval"] = value
            validate_settings(sample_settings)

    def test_non_numeric_minimum_interval_raises_config_error(self, sample_settings):
        """The live-fetch floor is reported at --check-config, not at a control's startup.

        A control process resolves it hours later and in the journal, which is the wrong
        place to find out that a number was typed as a string.
        """
        sample_settings["hue"]["minimum_interval"] = "60"
        with pytest.raises(ConfigError, match="minimum_interval must be a number of seconds"):
            validate_settings(sample_settings)

    def test_bool_minimum_interval_raises_config_error(self, sample_settings):
        """`bool` subclasses `int`, so `minimum_interval: true` would validate and then act as a
        one-second floor - the same trap a control's stage level refuses a bool for."""
        sample_settings["hue"]["minimum_interval"] = True
        with pytest.raises(ConfigError, match="minimum_interval must be a number of seconds"):
            validate_settings(sample_settings)

    @pytest.mark.parametrize("bad", [float("nan"), float("inf")])
    def test_non_finite_minimum_interval_raises_config_error(self, sample_settings, bad):
        """.nan and .inf are floats to YAML and to isinstance, and neither fails loudly at
        runtime: a nan floor never holds so every cycle goes live, an inf one always holds
        so nothing ever does."""
        sample_settings["hue"]["minimum_interval"] = bad
        with pytest.raises(ConfigError, match="minimum_interval must be a finite number"):
            validate_settings(sample_settings)

    def test_negative_minimum_interval_raises_config_error(self, sample_settings):
        sample_settings["hue"]["minimum_interval"] = -1
        with pytest.raises(ConfigError, match="minimum_interval must not be negative"):
            validate_settings(sample_settings)

    @pytest.mark.parametrize(
        "bad,expected", [("900", "must be a number"), (float("nan"), "must be a finite"), (-1, "must not be negative")]
    )
    def test_an_unusable_max_age_raises_config_error(self, sample_settings, bad, expected):
        """The same three checks as minimum_interval, through the shared validator: the two
        keys differ in meaning and not at all in what a usable value looks like."""
        sample_settings["hue"]["max_age"] = bad
        with pytest.raises(ConfigError, match=f"max_age {expected}"):
            validate_settings(sample_settings)

    def test_a_usable_max_age_is_accepted(self, sample_settings):
        for value in (0, 120, 900.5):
            sample_settings["hue"]["max_age"] = value
            validate_settings(sample_settings)

    def test_numeric_minimum_interval_is_accepted(self, sample_settings):
        """Zero is a legitimate floor: it means this source may be asked whenever a control
        wants it, which is the right setting for something cheap to read."""
        for value in (0, 60, 12.5):
            sample_settings["hue"]["minimum_interval"] = value
            validate_settings(sample_settings)

    def test_absent_minimum_interval_is_accepted(self, sample_settings):
        """The key is optional; the source's own interval is the default floor."""
        sample_settings["hue"].pop("minimum_interval", None)
        validate_settings(sample_settings)

    def test_empty_token_falls_back_to_v1_validation(self, sample_settings):
        """validate_settings treats an empty token as absent and validates v1 user/password instead."""
        sample_settings["influx"]["token"] = ""
        validate_settings(sample_settings)

    def test_bucket_accepted_in_place_of_db_for_v2(self, sample_settings):
        """validate_settings accepts bucket as an alternative to db, for v2 (token) auth."""
        sample_settings["influx"] = {"url": "http://influx.example.com:8086", "token": "tok", "org": "myorg"}
        del sample_settings["hue"]["db"]
        sample_settings["hue"]["bucket"] = "hue_bucket"
        validate_settings(sample_settings)

    def test_bucket_without_db_raises_config_error_for_v1(self, sample_settings):
        """validate_settings rejects bucket-only source config under v1 (user/password) auth.

        v1's send_data() reads source_settings["db"] directly with no bucket fallback
        (unlike v2, which falls back from bucket to db) - a source configured with only
        bucket under v1 auth would otherwise pass validation and then KeyError at runtime.
        """
        del sample_settings["hue"]["db"]
        sample_settings["hue"]["bucket"] = "hue_bucket"
        with pytest.raises(ConfigError):
            validate_settings(sample_settings)

    def test_explicit_source_validated_even_if_not_in_sources_list(self, sample_settings):
        """validate_settings(source=...) also validates a source outside sources:.

        Without the source= kwarg, a broken block for a source that isn't part of
        sources: is never checked - passing it explicitly (as --check-config
        --source <x> now does) is what surfaces it.
        """
        sample_settings["octopus"] = {"db": "octopus_db"}  # missing interval; not in sources:
        validate_settings(sample_settings)  # passes: octopus isn't checked without source=
        with pytest.raises(ConfigError):
            validate_settings(sample_settings, source="octopus")

    def test_explicit_source_not_double_reported_if_already_in_sources_list(self, sample_settings):
        """validate_settings(source=...) doesn't duplicate a source already covered by sources:."""
        # "hue" is already in sample_settings["sources"]; passing it explicitly shouldn't
        # cause it to be validated (and thus reported) twice.
        validate_settings(sample_settings, source="hue")

    def test_explicit_source_validated_case_insensitively(self, sample_settings):
        """validate_settings(source=...) matches the runtime path's case-insensitivity:
        --check-config --source Hue must not fail while --source Hue runs fine."""
        validate_settings(sample_settings, source="Hue")

    def test_duplicate_sources_detected_across_case_variants(self, sample_settings):
        """['Hue', 'hue'] is the same source twice - the duplicate check must see it."""
        sample_settings["sources"] = ["Hue", "hue"]
        with pytest.raises(ConfigError, match="duplicate"):
            validate_settings(sample_settings)

    def test_mqtt_source_requires_mqtt_block(self, sample_settings):
        """An enabled MQTT-based source without the shared mqtt block fails --check-config
        up front, instead of reporting OK and letting the collector ConfigError at runtime."""
        sample_settings["nuki"] = {"db": "nuki_db", "interval": 300}
        with pytest.raises(ConfigError, match="mqtt.broker_host"):
            validate_settings(sample_settings, source="nuki")

    def test_mqtt_source_passes_with_broker_host_configured(self, sample_settings):
        """The same config validates once mqtt.broker_host is present."""
        sample_settings["nuki"] = {"db": "nuki_db", "interval": 300}
        sample_settings["mqtt"] = {"broker_host": "mqtt.example.com"}
        validate_settings(sample_settings, source="nuki")

    def test_mqtt_block_not_required_without_mqtt_sources(self, sample_settings):
        """Installs with no MQTT-based source configured don't need an mqtt block at all."""
        validate_settings(sample_settings)  # sample_settings has no nuki and no mqtt block

    def test_error_log_uses_given_settings_path_not_hardcoded_settings_yaml(self, sample_settings, caplog):
        """validate_settings labels log messages with settings_path, not a hard-coded 'settings.yaml'.

        Settings can come from a location other than settings.yaml (--settings, or the .yml
        fallback), so the log output shouldn't claim it's always settings.yaml.
        """
        del sample_settings["influx"]["url"]
        with caplog.at_level("CRITICAL"):
            with pytest.raises(ConfigError):
                validate_settings(sample_settings, settings_path="/etc/send-to-influx/settings.yaml")
        assert any("/etc/send-to-influx/settings.yaml: influx.url is required" in r.message for r in caplog.records)
        assert not any("settings.yaml: influx.url is required" == r.message for r in caplog.records)

    def test_invalid_mqtt_broker_port_raises_config_error(self, sample_settings):
        """A non-integer or out-of-range broker_port fails --check-config up front."""
        sample_settings["nuki"] = {"db": "nuki_db", "interval": 300}
        sample_settings["mqtt"] = {"broker_host": "mqtt.example.com", "broker_port": "1883"}
        with pytest.raises(ConfigError, match="broker_port"):
            validate_settings(sample_settings, source="nuki")
        sample_settings["mqtt"]["broker_port"] = 70000
        with pytest.raises(ConfigError, match="broker_port"):
            validate_settings(sample_settings, source="nuki")

    def test_non_string_sources_entry_raises_config_error_not_typeerror(self, sample_settings):
        """A malformed sources list (e.g. a YAML mapping entry) reports a clear
        ConfigError instead of raising a raw TypeError from membership tests."""
        sample_settings["sources"] = ["hue", {"oops": "mapping"}]
        with pytest.raises(ConfigError, match="must be strings"):
            validate_settings(sample_settings)

    def test_non_mapping_mqtt_block_raises_config_error(self, sample_settings):
        """mqtt configured as a bare scalar reports a ConfigError, not AttributeError."""
        sample_settings["nuki"] = {"db": "nuki_db", "interval": 300}
        sample_settings["mqtt"] = "mqtt.example.com"
        with pytest.raises(ConfigError, match="mqtt must be a mapping"):
            validate_settings(sample_settings, source="nuki")
        # A falsy non-mapping (e.g. an empty list) must hit the same type error, not
        # be collapsed to {} and misreported as a missing broker_host
        sample_settings["mqtt"] = []
        with pytest.raises(ConfigError, match="mqtt must be a mapping"):
            validate_settings(sample_settings, source="nuki")

    def test_non_string_mqtt_host_or_credentials_raise_config_error(self, sample_settings):
        """YAML coerces `broker_host: 10.0` to a float and `yes` to a bool; a non-string
        host or credential reaches paho as an uncatchable TypeError, so it must fail
        validation instead."""
        sample_settings["nuki"] = {"db": "nuki_db", "interval": 300}
        sample_settings["mqtt"] = {"broker_host": 10.0}
        with pytest.raises(ConfigError, match="broker_host must be a string"):
            validate_settings(sample_settings, source="nuki")
        sample_settings["mqtt"] = {"broker_host": "mqtt.example.com", "username": 12345}
        with pytest.raises(ConfigError, match="username must be a string"):
            validate_settings(sample_settings, source="nuki")

    def test_falsy_non_string_mqtt_host_reports_type_not_missing(self, sample_settings):
        """`broker_host: no` is False in YAML and `broker_host: 0` is an int - the user
        did write something, so the message must say what's wrong with it rather than
        claiming the field is missing. A blank string still counts as missing."""
        sample_settings["nuki"] = {"db": "nuki_db", "interval": 300}
        for falsy in (False, 0):
            sample_settings["mqtt"] = {"broker_host": falsy}
            with pytest.raises(ConfigError, match="broker_host must be a string"):
                validate_settings(sample_settings, source="nuki")
        sample_settings["mqtt"] = {"broker_host": "   "}
        with pytest.raises(ConfigError, match="broker_host is required"):
            validate_settings(sample_settings, source="nuki")

    def test_absent_or_empty_sources_validates_cleanly(self, sample_settings):
        """An absent or empty sources: list is a valid "nothing configured" state -
        there is nothing to validate, so this must not raise. sendtoinflux.py's
        _exit_if_nothing_to_collect() is what stops the process for this state, not
        validation - default_source/DEFAULT_SOURCE were removed outright rather than
        deprecated, so there is no fallback left to check here."""
        del sample_settings["sources"]
        validate_settings(sample_settings)  # no sources: key at all
        sample_settings["sources"] = []
        validate_settings(sample_settings)  # explicit empty list

    def test_leftover_default_source_key_is_inert(self, sample_settings):
        """default_source was removed with no deprecation window, so a settings.yaml
        left over from before this change may still have the key set - it must be
        silently ignored rather than influencing what's validated or run."""
        sample_settings["default_source"] = "octopus"  # not configured, and not in sources:
        validate_settings(sample_settings)  # unaffected - only "sources" is consulted

    def test_explicit_null_entry_in_sources_is_rejected(self, sample_settings):
        """A null entry is a malformed list entry, not an absent default - it must be
        reported rather than silently skipped."""
        sample_settings["sources"] = ["hue", None]
        with pytest.raises(ConfigError, match="must be strings"):
            validate_settings(sample_settings)

    @pytest.mark.parametrize("blank", ["", "   "])
    def test_blank_entry_in_sources_is_rejected(self, sample_settings, blank):
        """A blank string is a valid non-None, non-empty-list entry that would
        otherwise pass _validate_source_block()'s early return for a falsy source
        name, then expand into a real work unit at runtime with an empty name -
        must be caught here instead, not silently accepted."""
        sample_settings["sources"] = ["hue", blank]
        with pytest.raises(ConfigError, match="must not be blank"):
            validate_settings(sample_settings)


class TestConfigWarningCaveat:
    """A migrated credential is invisible outside the service, and the warning says so."""

    SETTINGS = {
        "influx": {"url": "http://x", "token": "t", "org": "o"},
        "sources": ["hue"],
        "hue": {"db": "hue_db", "interval": 300, "host": "a.example.com", "user": ""},
    }

    def test_outside_the_service_the_caveat_is_added(self, monkeypatch, caplog):
        """Run by hand, systemd-creds is not mounted, so a stored credential reads as unset -
        alarming and wrong-sounding without an explanation. This check did not exist before
        multi-bridge support, so the confusion is new and worth heading off."""
        monkeypatch.delenv("CREDENTIALS_DIRECTORY", raising=False)
        with caplog.at_level("WARNING"):
            validate_settings(dict(self.SETTINGS), warn=True)
        assert "not visible outside the service" in caplog.text

    def test_under_the_service_the_caveat_is_omitted(self, monkeypatch, caplog):
        """With the directory present the value was substituted, so a warning really does
        mean unset - saying otherwise would be misdirection."""
        monkeypatch.setenv("CREDENTIALS_DIRECTORY", "/run/credentials/send-to-influx.service")
        with caplog.at_level("WARNING"):
            validate_settings(dict(self.SETTINGS), warn=True)
        assert "not visible outside the service" not in caplog.text

    def test_no_caveat_when_there_is_nothing_to_explain(self, monkeypatch, caplog):
        """A clean config must not carry a note about credentials it does not need."""
        monkeypatch.delenv("CREDENTIALS_DIRECTORY", raising=False)
        settings = {
            **self.SETTINGS,
            "hue": {**self.SETTINGS["hue"], "user": "a-real-token"},
        }
        with caplog.at_level("WARNING"):
            validate_settings(settings, warn=True)
        assert "not visible outside the service" not in caplog.text

    def test_a_warning_about_something_else_does_not_get_the_caveat(self, monkeypatch, caplog):
        """An absent *host* is not a credential problem, so the caveat must stay away.

        Review finding: the caveat was originally emitted once per run, alongside whatever
        warnings there were, gated only on CREDENTIALS_DIRECTORY. So "no Hue bridge is
        configured" - a missing host, with no credential involved anywhere - came with a
        note about the credential store, sending the reader to look for something that was
        never missing. It is now attached to the unset-token warning itself, which is what
        makes this case structurally impossible rather than merely handled.
        """
        monkeypatch.delenv("CREDENTIALS_DIRECTORY", raising=False)
        settings = {**self.SETTINGS, "hue": {**self.SETTINGS["hue"], "host": "", "user": ""}}
        with caplog.at_level("WARNING"):
            validate_settings(settings, warn=True)
        assert "no Hue bridge is configured" in caplog.text
        assert "not visible outside the service" not in caplog.text


class TestSourceExpansion:
    """expand_sources is the one place that decides what actually runs."""

    def test_instanced_sources_is_derived_from_the_registry(self):
        """The set and the expansion behaviour must be the same structure.

        Regression guard: INSTANCED_SOURCES was originally a hand-maintained frozenset
        while _source_instances() hard-coded the source name, so listing a source as
        instanced would not have expanded it - the set could silently drift from what the
        code does. It is now derived from the enumerator registry.
        """
        from toinflux.general import INSTANCED_SOURCES, _INSTANCE_ENUMERATORS

        assert INSTANCED_SOURCES == frozenset(_INSTANCE_ENUMERATORS)
        for source in INSTANCED_SOURCES:
            assert callable(_INSTANCE_ENUMERATORS[source]), f"{source} is listed but has no enumerator"

    def test_ordinary_source_expands_to_one_unit(self, sample_settings):
        """A single-target source yields exactly one (name, None) unit."""
        assert expand_sources(["speedtest"], sample_settings) == [("speedtest", None)]

    def test_instanced_source_expands_per_target(self, sample_settings):
        """Hue yields one unit per configured bridge, in slot order."""
        settings = {
            **sample_settings,
            "hue": {
                **sample_settings["hue"],
                "host": "a.example.com",
                "user": "t1",
                "host2": "b.example.com",
                "user2": "t2",
            },
        }
        assert expand_sources(["hue"], settings) == [("hue", "a.example.com"), ("hue", "b.example.com")]

    def test_instanced_source_with_no_target_yields_no_unit(self, sample_settings):
        """An unusable Hue is not collected, and must not stop the other sources."""
        settings = {
            **sample_settings,
            "hue": {**sample_settings["hue"], "host": "a.example.com", "user": "your_hue_user"},
        }
        assert expand_sources(["hue", "speedtest"], settings) == [("speedtest", None)]


class TestGetClass:
    """Tests for get_class function."""

    def test_get_class_returns_hue_for_lowercase(self, sample_settings):
        """get_class('hue') returns Hue instance with source 'hue'."""
        with patch("toinflux.influx.load_settings") as mock_load_settings:
            mock_load_settings.return_value = sample_settings
            with patch("toinflux.philipshue.Hue") as mock_hue:
                result = get_class("hue")
                mock_hue.assert_called_once_with("hue", settings_file=None, instance=None)
                assert result is mock_hue.return_value

    def test_get_class_returns_hue_for_uppercase(self, sample_settings):
        """get_class('Hue') uses capitalised class name and lower source."""
        with patch("toinflux.influx.load_settings") as mock_load_settings:
            mock_load_settings.return_value = sample_settings
            with patch("toinflux.philipshue.Hue") as mock_hue:
                result = get_class("Hue")
                mock_hue.assert_called_once_with("hue", settings_file=None, instance=None)
                assert result is mock_hue.return_value

    def test_get_class_returns_zappi_for_lowercase(self, sample_settings):
        """get_class('zappi') returns Zappi instance."""
        with patch("toinflux.influx.load_settings") as mock_load_settings:
            mock_load_settings.return_value = sample_settings
            with patch("toinflux.myenergi.Zappi") as mock_zappi:
                result = get_class("zappi")
                mock_zappi.assert_called_once_with("zappi", settings_file=None, instance=None)
                assert result is mock_zappi.return_value

    def test_get_class_returns_speedtest_for_lowercase(self, sample_settings):
        """get_class('speedtest') returns Speedtest instance."""
        with patch("toinflux.influx.load_settings") as mock_load_settings:
            mock_load_settings.return_value = sample_settings
            with patch("toinflux.speedtest.Speedtest") as mock_speedtest:
                result = get_class("speedtest")
                mock_speedtest.assert_called_once_with("speedtest", settings_file=None, instance=None)
                assert result is mock_speedtest.return_value

    def test_get_class_returns_speedtest_for_uppercase(self, sample_settings):
        """get_class('Speedtest') uses capitalised class name and lower source."""
        with patch("toinflux.influx.load_settings") as mock_load_settings:
            mock_load_settings.return_value = sample_settings
            with patch("toinflux.speedtest.Speedtest") as mock_speedtest:
                result = get_class("Speedtest")
                mock_speedtest.assert_called_once_with("speedtest", settings_file=None, instance=None)
                assert result is mock_speedtest.return_value

    def test_get_class_returns_nuki_for_lowercase(self, sample_settings):
        """get_class('nuki') returns Nuki instance with source 'nuki'."""
        with patch("toinflux.influx.load_settings") as mock_load_settings:
            mock_load_settings.return_value = sample_settings
            with patch("toinflux.nuki.Nuki") as mock_nuki:
                result = get_class("nuki")
                mock_nuki.assert_called_once_with("nuki", settings_file=None, instance=None)
                assert result is mock_nuki.return_value

    def test_get_class_mqtt_data_handler_is_not_selectable(self):
        """MqttDataHandler is an intermediate transport parent, not a source - it is
        exported for reuse but must never resolve via --source, same as DataHandler."""
        with pytest.raises(ConfigError):
            get_class("MqttDataHandler")

    def test_get_class_unknown_source_raises_config_error(self):
        """get_class with unknown source raises ConfigError."""
        with pytest.raises(ConfigError):
            get_class("nosuchsource")

    def test_get_class_threads_settings_file_through(self, sample_settings):
        """get_class passes an explicit settings_file through to the handler constructor."""
        with patch("toinflux.influx.load_settings") as mock_load_settings:
            mock_load_settings.return_value = sample_settings
            with patch("toinflux.philipshue.Hue") as mock_hue:
                get_class("hue", settings_file="/etc/send-to-influx/settings.yaml")
                mock_hue.assert_called_once_with(
                    "hue", settings_file="/etc/send-to-influx/settings.yaml", instance=None
                )

    def test_get_class_datahandler_is_not_selectable(self):
        """get_class('DataHandler') raises ConfigError - it's the abstract base, not a real source."""
        with pytest.raises(ConfigError):
            get_class("DataHandler")


class TestFlattenDict:
    """Tests for flatten_dict function."""

    def test_flat_dict_is_unchanged(self):
        """flatten_dict keeps flat dictionaries unchanged."""
        data = {"a": 1, "b": 2}
        assert flatten_dict(data) == {"a": 1, "b": 2}

    def test_nested_dict_is_flattened_with_default_separator(self):
        """flatten_dict flattens nested dictionaries using the default separator."""
        data = {"a": {"b": {"c": 1}}, "d": 2}
        assert flatten_dict(data) == {"a_b_c": 1, "d": 2}

    def test_nested_dict_with_custom_separator(self):
        """flatten_dict supports a custom key separator."""
        data = {"a": {"b": 1}}
        assert flatten_dict(data, sep=".") == {"a.b": 1}

    def test_mixed_values_are_preserved(self):
        """flatten_dict preserves non-dict values in nested structures."""
        data = {"a": {"b": [1, 2]}, "c": None, "d": {"e": True}}
        assert flatten_dict(data) == {"a_b": [1, 2], "c": None, "d_e": True}

    def test_empty_dict_returns_empty_dict(self):
        """flatten_dict returns empty dict for empty input."""
        assert not flatten_dict({})


class TestMcpBlockValidation:
    """Tests for the optional mcp settings block (mcp_block_errors, mcp_enabled,
    parse_mcp_bind_address)."""

    ENABLED_BLOCK = {
        "bind_address": "127.0.0.1:8420",
        "public_url": "https://mcp.example.org",
        "user": "gavin",
        "password": "hunter22",
    }

    def test_absent_block_is_valid_and_disabled(self):
        assert mcp_block_errors({}) == []
        assert mcp_enabled({}) is False

    def test_blank_credentials_mean_disabled(self):
        settings = {"mcp": {"bind_address": "127.0.0.1:8420", "user": "", "password": ""}}
        assert mcp_block_errors(settings) == []
        assert mcp_enabled(settings) is False

    def test_valid_enabled_block(self):
        settings = {"mcp": dict(self.ENABLED_BLOCK)}
        assert mcp_block_errors(settings) == []
        assert mcp_enabled(settings) is True

    def test_non_mapping_block_is_an_error(self):
        errors = mcp_block_errors({"mcp": "oops"})
        assert errors and "must be a mapping" in errors[0]

    @pytest.mark.parametrize("present,absent", [("user", "password"), ("password", "user")])
    def test_one_credential_without_the_other_is_incoherent(self, present, absent):
        settings = {"mcp": {present: "value", absent: ""}}
        errors = mcp_block_errors(settings)
        assert any("must be set together" in error for error in errors)
        assert mcp_enabled(settings) is False

    def test_disabled_true_forces_off_even_with_valid_credentials(self):
        block = dict(self.ENABLED_BLOCK, disabled=True)
        assert mcp_block_errors({"mcp": block}) == []
        assert mcp_enabled({"mcp": block}) is False

    @pytest.mark.parametrize("present,absent", [("user", "password"), ("password", "user")])
    def test_disabled_true_skips_the_incoherent_credential_check(self, present, absent):
        """The kill switch must work even when credential state alone would be invalid -
        e.g. a password left behind in systemd-creds after the YAML fields are blanked."""
        settings = {"mcp": {present: "value", absent: "", "disabled": True}}
        assert mcp_block_errors(settings) == []
        assert mcp_enabled(settings) is False

    def test_disabled_false_preserves_existing_behaviour(self):
        block = dict(self.ENABLED_BLOCK, disabled=False)
        assert mcp_block_errors({"mcp": block}) == []
        assert mcp_enabled({"mcp": block}) is True

    def test_disabled_non_bool_is_an_error(self):
        errors = mcp_block_errors({"mcp": {"disabled": "true"}})
        assert any("mcp.disabled must be true or false" in error for error in errors)

    def test_enabled_requires_public_url(self):
        block = dict(self.ENABLED_BLOCK)
        block["public_url"] = ""
        errors = mcp_block_errors({"mcp": block})
        assert any("public_url is required" in error for error in errors)

    def test_public_url_must_be_https(self):
        block = dict(self.ENABLED_BLOCK)
        block["public_url"] = "http://mcp.example.org"
        errors = mcp_block_errors({"mcp": block})
        assert any("must be an https:// URL" in error for error in errors)

    @pytest.mark.parametrize(
        "url",
        [
            "https://mcp.example.org/some/path",
            "https://user:pass@mcp.example.org",
            "https://mcp.example.org?x=1",
            "https://mcp.example.org#frag",
            "https://",
        ],
    )
    def test_public_url_must_be_bare_origin(self, url):
        """A path, embedded credentials, query or fragment would break endpoint
        mounting and the Host/Origin allowlists - rejected at config time."""
        block = dict(self.ENABLED_BLOCK)
        block["public_url"] = url
        assert mcp_block_errors({"mcp": block})

    @pytest.mark.parametrize("url", ["https://mcp.example.org:8443", "https://mcp.example.org/"])
    def test_public_url_port_and_bare_trailing_slash_are_fine(self, url):
        block = dict(self.ENABLED_BLOCK)
        block["public_url"] = url
        assert mcp_block_errors({"mcp": block}) == []

    @pytest.mark.parametrize("bind", ["0.0.0.0:8420", "[::]:8420"])
    def test_public_binds_are_refused(self, bind):
        # The any-interface literals in bracketed/host form. The unbracketed
        # "::" (":::8420") is rejected earlier for not being bracketed - see
        # test_parse_bind_address_rejects_unbracketed_ipv6.
        block = dict(self.ENABLED_BLOCK)
        block["bind_address"] = bind
        errors = mcp_block_errors({"mcp": block})
        assert any("must not bind a public interface" in error for error in errors)

    @pytest.mark.parametrize("bind", ["nonsense", "host:notaport", "host:99999", ":8420", 8420])
    def test_malformed_bind_addresses_are_errors(self, bind):
        block = dict(self.ENABLED_BLOCK)
        block["bind_address"] = bind
        assert mcp_block_errors({"mcp": block})

    def test_yaml_coerced_field_types_are_reported(self):
        settings = {"mcp": {"user": True, "password": 5, "public_url": 1.0}}
        errors = mcp_block_errors(settings)
        assert len([error for error in errors if "must be a string" in error]) == 3

    def test_parse_bind_address_default(self):
        assert parse_mcp_bind_address(None) == ("127.0.0.1", 8420)
        assert parse_mcp_bind_address("") == ("127.0.0.1", 8420)
        assert MCP_DEFAULT_BIND_ADDRESS == "127.0.0.1:8420"

    def test_parse_bind_address_ipv6(self):
        assert parse_mcp_bind_address("[::1]:9000") == ("::1", 9000)

    def test_parse_bind_address_rejects_public_host(self):
        with pytest.raises(ConfigError, match="public interface"):
            parse_mcp_bind_address("0.0.0.0:8420")

    @pytest.mark.parametrize("bind", ["8.8.8.8:8420", "1.1.1.1:8420", "[2606:4700:4700::1111]:8420"])
    def test_parse_bind_address_rejects_globally_routable_ip(self, bind):
        # Refusing only the 0.0.0.0/:: wildcards isn't enough: an explicit public IP
        # would still expose plain-HTTP OAuth/login on the network.
        with pytest.raises(ConfigError, match="globally routable"):
            parse_mcp_bind_address(bind)

    @pytest.mark.parametrize("bind", ["127.0.0.1:8420", "192.168.1.5:8420", "10.0.0.3:8420", "[fd00::1]:8420"])
    def test_parse_bind_address_allows_loopback_and_private(self, bind):
        # A reverse proxy on another host legitimately reaches the app on a private
        # LAN address, so loopback/private must not be refused.
        _host, port = parse_mcp_bind_address(bind)
        assert port == 8420

    def test_parse_bind_address_hostname_allowed_with_warning(self, caplog):
        # A non-IP hostname can't be classified without a DNS lookup, so it's allowed
        # but warned about - only IP literals are checked for public exposure.
        with caplog.at_level(logging.WARNING):
            result = parse_mcp_bind_address("myhost.example:8420")
        assert result == ("myhost.example", 8420)
        assert any("not an IP literal" in r.getMessage() for r in caplog.records)

    @pytest.mark.parametrize("bind", ["::1:8420", "2001:db8::1:8420", "2001:db8::1"])
    def test_parse_bind_address_rejects_unbracketed_ipv6(self, bind):
        """An unbracketed IPv6 literal is ambiguous - rpartition would silently
        mis-split it (e.g. 2001:db8::1 -> host 2001:db8::, port 1) - so brackets
        are required."""
        with pytest.raises(ConfigError, match="IPv6 literals must be bracketed"):
            parse_mcp_bind_address(bind)

    def test_validate_settings_rejects_bad_mcp_block(self, sample_settings):
        settings = dict(sample_settings)
        settings["mcp"] = {"user": "gavin", "password": ""}
        with pytest.raises(ConfigError, match="must be set together"):
            validate_settings(settings)

    def test_validate_settings_accepts_enabled_mcp_block(self, sample_settings):
        settings = dict(sample_settings)
        settings["mcp"] = dict(self.ENABLED_BLOCK)
        validate_settings(settings)


class TestNonMappingSourceSection:
    """A configured source section that is not a mapping.

    Before this, ``"interval" not in source_cfg`` was reached with whatever the section
    parsed to, and Python refuses a containment test against a non-container - so a section
    set to null or a scalar came out of validation as a raw ``TypeError``. That is a
    traceback where ``--check-config`` exists to give a clear message, and the same
    traceback in the journal on startup under systemd.

    The null case is the one to reach by accident: commenting out every field under a
    section leaves the bare key behind, and YAML parses that as ``None``.
    """

    BASE = {"influx": {"url": "http://influx.example.com:8086", "user": "u", "password": "p"}}

    @pytest.mark.parametrize("source", ["hue", "octopus"])
    @pytest.mark.parametrize(
        "block,expected",
        [
            (None, "has no settings"),
            (5, "must be a mapping of settings (got int)"),
            (True, "must be a mapping of settings (got bool)"),
            ("oops", "must be a mapping of settings (got str)"),
            ([], "must be a mapping of settings (got list)"),
        ],
    )
    def test_a_non_mapping_section_is_a_config_error_not_a_crash(self, source, block, expected):
        """Across two sources, because the check lives in the shared per-source path and a
        Hue-only fix would have looked identical from the Hue tests alone."""
        settings = {**self.BASE, "sources": [source], source: block}
        with pytest.raises(ConfigError) as caught:
            validate_settings(settings, source=source)
        assert source in str(caught.value)
        assert expected in str(caught.value)

    @pytest.mark.parametrize(
        "source,block",
        [
            ("hue", {"db": "d", "interval": 300, "host": "bridge.example.com", "user": "token"}),
            ("octopus", {"db": "d", "interval": 1800, "api_key": "k", "mpan": "1", "meter_serial": "s"}),
        ],
    )
    def test_a_valid_mapping_still_passes(self, source, block):
        """The guard must not reject the shape it exists to protect."""
        validate_settings({**self.BASE, "sources": [source], source: block}, source=source)

    def test_the_report_names_only_the_real_fault(self):
        """No "interval is required" alongside it: the section has no fields at all, so
        listing the fields it is missing buries the cause under its consequences."""
        settings = {**self.BASE, "sources": ["hue"], "hue": None}
        with pytest.raises(ConfigError) as caught:
            validate_settings(settings, source="hue")
        message = str(caught.value)
        assert "interval is required" not in message
        assert "db is required" not in message

    def test_hue_does_not_report_the_type_twice(self):
        """Hue enumerates its bridges separately, and that enumerator guards its own type -
        it has to, since Hue.bridge() calls it at runtime where no validation has run. It
        must not repeat what the shared check already said, in the same words."""
        settings = {**self.BASE, "sources": ["hue"], "hue": 5}
        with pytest.raises(ConfigError) as caught:
            validate_settings(settings, source="hue")
        assert str(caught.value).count("must be a mapping") == 1


class TestUnknownSourceName:
    """A source name nothing can collect.

    ``get_class()`` has always refused an unknown name, but only when a worker got as far as
    constructing a handler - so ``--check-config`` reported "Configuration OK" for a source
    that then failed on every collection cycle, forever, via the worker loop's broad
    handler. Validation is where that belongs.
    """

    BASE = {"influx": {"url": "http://influx.example.com:8086", "user": "u", "password": "p"}}

    def test_the_abstract_myenergi_parent_is_not_a_source(self):
        """It holds the shared API auth for Zappi/Eddi/Harvi and defines no get_data(), so
        it is not collectable. While it was registered, a settings file naming it validated
        cleanly and then died with AttributeError: 'MyEnergi' object has no attribute
        'get_data' on every cycle."""
        settings = {**self.BASE, "sources": ["myenergi"], "myenergi": {"apikey": "k", "db": "d", "interval": 300}}
        with pytest.raises(ConfigError, match="not a known source"):
            validate_settings(settings)

    def test_it_is_refused_via_the_source_argument_too(self):
        settings = {**self.BASE, "myenergi": {"apikey": "k", "db": "d", "interval": 300}}
        with pytest.raises(ConfigError, match="not a known source"):
            validate_settings({**settings, "sources": []}, source="myenergi")

    def test_a_plain_typo_is_refused_the_same_way(self):
        """The same guard catches an ordinary mistake, which is the everyday value of it -
        a typo with a matching section would otherwise validate and fail at runtime."""
        settings = {**self.BASE, "sources": ["speedtst"], "speedtst": {"db": "d", "interval": 60}}
        with pytest.raises(ConfigError, match="not a known source"):
            validate_settings(settings)

    def test_the_message_lists_what_is_accepted(self):
        """An error that says only "no" costs the reader a trip to the documentation."""
        settings = {**self.BASE, "sources": ["myenergi"], "myenergi": {"apikey": "k", "db": "d", "interval": 300}}
        with pytest.raises(ConfigError) as caught:
            validate_settings(settings)
        for name in ("zappi", "eddi", "harvi", "speedtest"):
            assert name in str(caught.value)

    def test_get_class_refuses_it_as_well(self):
        """The registry and validation must agree: filtering the parent out after the fact
        was what let them disagree about whether it was a source."""
        with pytest.raises(ConfigError):
            get_class("myenergi")

    def test_known_sources_holds_only_collectable_sources(self):
        from toinflux.general import known_sources

        assert "myenergi" not in known_sources()
        assert {"zappi", "eddi", "harvi"} <= set(known_sources())

    @pytest.mark.parametrize("source", ["zappi", "eddi", "harvi"])
    def test_the_three_device_types_still_share_the_myenergi_measurement(self, source):
        """The parent's removal must not change how the real types resolve their shared
        measurement - the read layer decides whether a discovered tag value can be trusted
        from exactly this."""
        from toinflux.general import measurement_for, shares_measurement

        assert measurement_for(source) == "myenergi"
        assert shares_measurement(source) is True


class TestFactoryVersusClassLookup:
    """`get_class()` constructs; `source_class()` does not.

    Two functions one word apart, and the docstring on the first said "class object" long
    after it became a factory - which is exactly the sort of thing that costs someone an
    AttributeError on the first attribute they reach for. Pinning the distinction so a later
    tidy-up cannot quietly turn one into the other.
    """

    SETTINGS = {
        "influx": {"url": "http://influx.example.com:8086", "user": "u", "password": "p"},
        "speedtest": {"db": "sdb", "interval": 3600},
    }

    def test_get_class_returns_a_constructed_handler(self):
        from toinflux.speedtest import Speedtest

        with patch("toinflux.influx.load_settings", return_value=self.SETTINGS):
            handler = get_class("speedtest")
        assert isinstance(handler, Speedtest)
        assert not isinstance(handler, type), "get_class must construct, not return the class"

    def test_source_class_returns_the_class_without_constructing_it(self):
        from toinflux.general import source_class
        from toinflux.speedtest import Speedtest

        # No load_settings patch: this must not touch configuration at all, which is the
        # reason it exists - callers with no handler need the class's own metadata.
        assert source_class("speedtest") is Speedtest

    def test_both_match_the_name_case_insensitively(self):
        from toinflux.general import source_class
        from toinflux.speedtest import Speedtest

        assert source_class("SpeedTest") is Speedtest
        with patch("toinflux.influx.load_settings", return_value=self.SETTINGS):
            assert isinstance(get_class("SpeedTest"), Speedtest)


class TestRenderValues:
    """The one sanctioned way to put a collection into an error message.

    Enforced by ``tests/test_repo_hygiene.py::test_every_collection_interpolated_into_an_error_is_rendered_safely``,
    which exists because the rule it enforces was documented and broken twice anyway.
    """

    def test_values_are_quoted(self):
        assert render_values(["b", "a"]) == "'a', 'b'"

    def test_a_newline_cannot_forge_a_second_line(self):
        # Field keys come back from InfluxDB, device names from a control document,
        # bridge names from settings. Any of them can carry a newline, and a raw join
        # lets it write its own line into the journal and into a connected client.
        rendered = render_values(["bad\nWARNING forged"])
        assert "\n" not in rendered
        assert "\\n" in rendered

    def test_a_mixed_collection_sorts_instead_of_raising(self):
        # YAML mapping keys need not be strings, and sorting a mixed set has no total
        # order in Python 3 - so a plain sorted() turns a message about bad input into a
        # TypeError while reporting it.
        assert render_values({1, "x"}) == "'x', 1"

    def test_the_order_is_stable(self):
        assert render_values({"b", "a", "c"}) == render_values({"c", "a", "b"})

    def test_an_empty_collection_says_none_by_default(self):
        assert render_values([]) == "none"

    def test_the_empty_text_can_match_an_existing_message(self):
        # Several messages already said "(none)" before this helper existed; a safety fix
        # should not quietly reword what a user sees.
        assert render_values([], empty="(none)") == "(none)"

    def test_the_separator_can_be_chosen(self):
        assert render_values(["a", "b"], separator="; ") == "'a'; 'b'"


class TestLogRecordsCannotForgeAnEntry:
    """Every entry begins with a timestamp, and the packaged install sends them to
    `/var/log/send-to-influx.log` through rsyslog - a plain, line-oriented file. A newline
    anywhere in a record therefore lets whatever follows start a line of its own, and that
    line can be written to look exactly like a genuine entry.

    `%r` on an external value is the first defence and covers what the project interpolates
    deliberately. It cannot cover a traceback, whose last line is the exception's message
    verbatim at column zero - which is how this was found.
    """

    FORMAT = "%(asctime)s %(levelname)-8s %(message)s"

    def _render(self, call):
        """Log through the project's formatter and return the lines it produced.

        Args:
            call (callable): given a logger, emits the record under test

        Returns:
            list: the rendered lines
        """
        stream = io.StringIO()
        handler = logging.StreamHandler(stream)
        handler.setFormatter(IndentedFormatter(self.FORMAT, datefmt="%Y-%m-%d %H:%M:%S"))
        logger = logging.getLogger(f"forge-{id(call)}")
        logger.handlers = [handler]
        logger.setLevel(logging.DEBUG)
        logger.propagate = False
        call(logger)
        return stream.getvalue().splitlines()

    @staticmethod
    def _starts_like_an_entry(line):
        """Whether a line could be read as the beginning of a log entry.

        Args:
            line (str): one rendered line

        Returns:
            bool: True where it opens with a four-digit year, as every real entry does
        """
        return len(line) >= 4 and line[:4].isdigit()

    def test_a_newline_in_an_exception_message_cannot_start_a_line(self):
        """The case review found. The forged text is still in the log - suppressing it would
        lose the diagnostic - but it cannot pass itself off as an entry of its own."""
        forged = "2026-09-18 01:00:00 INFO     Conservatory heating is off"

        def emit(logger):
            try:
                raise AttributeError(f"no such attribute\n{forged}")
            except AttributeError as exc:
                logger.exception("Could not make control %r safe: %r", "conservatory", exc)

        lines = self._render(emit)
        assert any(forged in line for line in lines), "the message was lost, not just made safe"
        assert [line for line in lines if self._starts_like_an_entry(line)] == [lines[0]]

    def test_a_newline_in_an_interpolated_value_cannot_start_a_line(self):
        """Not only tracebacks. Any message carrying external text has the same exposure,
        which is why this lives in the formatter rather than at one call site."""
        lines = self._render(
            lambda logger: logger.error("Device %s reported", "kitchen\n2026-09-18 01:00:00 INFO     all off")
        )
        assert [line for line in lines if self._starts_like_an_entry(line)] == [lines[0]]

    @pytest.mark.parametrize(
        "separator",
        [
            pytest.param("\n", id="newline"),
            pytest.param("\r", id="carriage-return"),
            pytest.param("\r\n", id="crlf"),
            pytest.param("\x85", id="next-line"),
            pytest.param("\u2028", id="line-separator"),
            pytest.param("\f", id="form-feed"),
        ],
    )
    def test_every_character_that_breaks_a_line_is_caught(self, separator):
        """Splitting on "\\n" alone was the first attempt and leaves all of the others able to
        start a line this has not indented, which is the whole thing being prevented. A lone
        carriage return breaks a line for a terminal and for several log readers, and so do
        the form feed, the next-line character and the unicode separators."""
        lines = self._render(
            lambda logger: logger.error("Device %s reported", f"kitchen{separator}2026-01-01 00:00:00 INFO forged")
        )
        assert [line for line in lines if self._starts_like_an_entry(line)] == [lines[0]]

    def test_configure_logging_actually_installs_it(self, tmp_path):
        """The tests above build the formatter directly, so every one of them passes against
        a project that defines it and never uses it - which is what happened when this was
        first written. Asserted on the handlers configure_logging leaves behind, which is the
        only thing that decides what reaches the log."""
        configure_logging(logfile=str(tmp_path / "out.log"))
        installed = [h for h in logging.getLogger().handlers if getattr(h, "_send_to_influx_handler", False)]
        assert installed, "configure_logging attached no handler of its own"
        assert all(isinstance(h.formatter, IndentedFormatter) for h in installed), [
            type(h.formatter).__name__ for h in installed
        ]

    def test_a_single_line_record_is_left_exactly_as_it_was(self):
        """The common case pays nothing: no trailing newline, no indent, no change."""
        (line,) = self._render(lambda logger: logger.info("Control %r started", "conservatory"))
        assert line.endswith("Control 'conservatory' started")

    def test_the_traceback_is_still_readable(self):
        """Indenting rather than stripping, because the stack is the diagnostic this exists
        to preserve - stripping newlines would defend the same ground and leave a smear."""

        def emit(logger):
            try:
                raise ValueError("boom")
            except ValueError:
                logger.exception("failed")

        lines = self._render(emit)
        assert lines[1] == "  Traceback (most recent call last):"
        assert lines[-1] == "  ValueError: boom"


class TestControlsBlockValidation:
    """Both control switches are read with a strict `is True`, so a mistyped one is silently
    off rather than wrong. That is the worst shape for an operator: the subsystem does not
    run, or the assistant will not write, and nothing anywhere says why."""

    @pytest.mark.parametrize("key", ["enabled", "mcp_write"])
    @pytest.mark.parametrize("value", ["true", "yes", 1, 0, None])
    def test_a_non_boolean_switch_fails_loud(self, sample_settings, key, value):
        """A quoted YAML boolean is the likely mistake and the silent one."""
        sample_settings["controls"] = {key: value}
        with pytest.raises(ConfigError, match=f"controls.{key} must be true or false"):
            validate_settings(sample_settings)

    @pytest.mark.parametrize("value", [True, False])
    def test_real_booleans_are_accepted(self, sample_settings, value):
        sample_settings["controls"] = {"enabled": value, "mcp_write": value}
        validate_settings(sample_settings)

    def test_no_controls_block_is_fine(self, sample_settings):
        """Controls are opt-in; most installations never write the block at all."""
        sample_settings.pop("controls", None)
        validate_settings(sample_settings)

    def test_a_controls_block_that_is_not_a_mapping_is_named(self, sample_settings):
        sample_settings["controls"] = "yes please"
        with pytest.raises(ConfigError, match="controls must be a mapping"):
            validate_settings(sample_settings)

    def test_an_unknown_key_is_not_rejected(self, sample_settings):
        """Deliberately permissive: the controls block is where later work adds settings, and
        a strict allow-list here would fail an install whose settings file is newer than its
        package. The two switches are checked because they are silently ignorable."""
        sample_settings["controls"] = {"enabled": True, "something_later": 3}
        validate_settings(sample_settings)


class TestRenderingSomethingExternal:
    """The readable form where it is safe, the quoted form where it is not.

    Quoting everything costs readability in the common case, and quoting nothing leaves the
    injection: a raised message is the only report of a failure once its duplicate log is
    gone, and the text inside it was chosen by a library, a bridge or a parser.
    """

    def test_an_ordinary_message_is_left_readable(self):
        """`repr` on an OSError gives "FileNotFoundError(2, 'No such file...')", which is not
        what somebody at a terminal wants to read."""
        assert render_external(OSError(2, "No such file or directory")) == "[Errno 2] No such file or directory"

    @pytest.mark.parametrize(
        "text",
        [
            "bad\nERROR forged entry",
            "carriage\rreturn",
            "unicode\u2028separator",
            "next\u0085line",
            "vertical\x0btab",
        ],
        ids=["newline", "carriage-return", "line-separator", "next-line", "vertical-tab"],
    )
    def test_anything_that_could_break_a_line_is_quoted(self, text):
        """Every one of these is a break to `splitlines`, which is what makes them able to
        forge an entry in a log or a paragraph in a model's context."""
        rendered = render_external(ValueError(text))
        assert "\n" not in rendered and "\r" not in rendered
        assert rendered.startswith("ValueError("), rendered

    def test_the_detail_survives_being_quoted(self):
        """Made safe rather than thrown away: the text is still there to read."""
        assert "forged" in render_external(ValueError("bad\nforged"))


def _format_of(handler):
    """Return the format string a handler's formatter was built with.

    Args:
        handler (logging.Handler): a handler that ``configure_logging`` installed

    Returns:
        str: the format
    """
    assert handler.formatter is not None and handler.formatter._fmt is not None, handler
    return handler.formatter._fmt


class TestWhoStampsTheTimestamp:
    """Under systemd the journal stamps every line, and an rsyslog rule copying it to a file
    stamps it again, so ours was the second timestamp on an already long line."""

    def test_under_systemd_the_stderr_handler_leaves_the_timestamp_to_the_journal(self, tmp_path, monkeypatch):
        """The journal and the rsyslog rule copying it to a file both stamp every line, so
        ours was the second timestamp on an already long one.  The file handler keeps its
        own, because nothing else is stamping that."""
        monkeypatch.setenv("JOURNAL_STREAM", "8:123456")
        configure_logging(logfile=str(tmp_path / "out.log"))
        installed = [h for h in logging.getLogger().handlers if getattr(h, "_send_to_influx_handler", False)]
        streams = [h for h in installed if not isinstance(h, RotatingFileHandler)]
        files = [h for h in installed if isinstance(h, RotatingFileHandler)]
        assert streams and files, [type(h).__name__ for h in installed]
        assert all("asctime" not in _format_of(h) for h in streams), [_format_of(h) for h in streams]
        assert all("asctime" in _format_of(h) for h in files), [_format_of(h) for h in files]

    def test_run_by_hand_the_timestamp_stays(self, monkeypatch):
        """Deliberately not a tty check: output redirected to a file from a shell has nothing
        else stamping it, and is exactly the case a tty check would strip it from."""
        monkeypatch.delenv("JOURNAL_STREAM", raising=False)
        configure_logging()
        installed = [h for h in logging.getLogger().handlers if getattr(h, "_send_to_influx_handler", False)]
        assert installed
        assert all("asctime" in _format_of(h) for h in installed), [_format_of(h) for h in installed]


class TestNoCredentialReachesALogLine:
    """urllib3 logs each request's URL at DEBUG, and Hue's carries the application key in its
    path. A real request against a local server, so the lines asserted on are the ones the
    installed urllib3 actually emits rather than a copy of their format."""

    @pytest.fixture(autouse=True)
    def _restore_urllib3_level(self):
        logger = logging.getLogger("urllib3")
        level = logger.level
        yield
        logger.setLevel(level)

    @pytest.fixture
    def bridge(self):
        """A local HTTP server answering every GET with ``{}``.

        Yields:
            str: its base URL
        """
        import http.server
        import threading

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):  # noqa: N802 - http.server's own name
                self.send_response(200)
                self.send_header("Content-Length", "2")
                self.end_headers()
                self.wfile.write(b"{}")

            def log_message(self, format, *args):
                pass

        server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        yield f"http://127.0.0.1:{server.server_address[1]}"
        server.shutdown()
        server.server_close()

    def test_debug_never_logs_a_hue_token_in_a_request_path(self, bridge, tmp_path, capfd):
        import requests

        token = "s3cr3t-hue-application-key"
        logfile = tmp_path / "out.log"
        configure_logging(logfile=str(logfile), loglevel="DEBUG")
        with requests.Session() as session:
            session.get(f"{bridge}/api/{token}/sensors", timeout=5)
        logging.debug("our own debug line still arrives")
        for handler in logging.getLogger().handlers:
            handler.flush()

        written = logfile.read_text(encoding="utf-8") + capfd.readouterr().err
        assert token not in written
        assert "our own debug line still arrives" in written

    def test_the_request_line_is_what_would_have_carried_it(self, bridge, caplog):
        """The guard above would pass against a urllib3 that stopped logging URLs, so this
        shows the installed one does, once the cap is lifted."""
        import requests

        configure_logging(loglevel="DEBUG")
        logging.getLogger("urllib3").setLevel(logging.DEBUG)
        with caplog.at_level(logging.DEBUG, logger="urllib3"), requests.Session() as session:
            session.get(f"{bridge}/api/visible-token/sensors", timeout=5)

        assert "/api/visible-token/sensors" in caplog.text

    def test_a_quieter_root_is_not_made_noisier(self):
        """A record is filtered by the level of the logger that made it, not the root's, so a
        cap set to INFO outright under a WARNING root would let urllib3's INFO lines through."""
        configure_logging(loglevel="WARNING")

        assert logging.getLogger("urllib3").getEffectiveLevel() == logging.WARNING

    def test_nothing_configures_http_retries(self):
        """With retries left, urllib3 logs "Retrying ... <url>" at WARNING, which the cap does not
        reach, and a Hue URL carries the application key. requests retries nothing by default,
        so that line never fires; this fails the moment anything opts in. Redact first if one
        has to."""
        import re

        root = Path(__file__).resolve().parent.parent
        sources = [root / "sendtoinflux.py", *sorted((root / "toinflux").glob("*.py"))]
        pattern = re.compile(r"\bRetry\(|max_retries|HTTPAdapter")
        found = [
            f"{path.name}:{number}"
            for path in sources
            for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1)
            if pattern.search(line)
        ]
        assert not found, f"HTTP retries configured at {found}; urllib3 would log a Hue URL at WARNING"


class TestRepeatingProblem:
    """A fault that does not clear repeats every cycle for as long as the service runs, and
    the identical line each time says nothing after the first."""

    @staticmethod
    def _reporter(repeat_after=100.0):
        """Return a reporter and the clock driving it.

        Args:
            repeat_after (float): seconds before an unchanged problem is said again

        Returns:
            tuple: (RepeatingProblem, a one-element list holding the time)
        """
        now = [0.0]
        return RepeatingProblem(repeat_after=repeat_after, clock=lambda: now[0]), now

    def test_the_first_occurrence_is_reported_at_its_own_level(self, caplog):
        problem, _now = self._reporter()
        with caplog.at_level(logging.DEBUG):
            problem.report("cycle", logging.ERROR, "it broke")
        assert [record.levelno for record in caplog.records] == [logging.ERROR]

    def test_the_same_problem_again_drops_to_debug(self, caplog):
        problem, now = self._reporter()
        with caplog.at_level(logging.DEBUG):
            for _ in range(5):
                problem.report("cycle", logging.ERROR, "it broke")
                now[0] += 1
        levels = [record.levelno for record in caplog.records]
        assert levels == [logging.ERROR] + [logging.DEBUG] * 4, levels

    def test_a_different_reason_is_news_again(self, caplog):
        """Unreachable becoming authentication-failed is a different fault, and a key alone
        would have hidden the second one behind the first."""
        problem, _now = self._reporter()
        with caplog.at_level(logging.DEBUG):
            problem.report("cycle", logging.ERROR, "unreachable")
            problem.report("cycle", logging.ERROR, "authentication failed")
        assert [record.levelno for record in caplog.records] == [logging.ERROR, logging.ERROR]

    def test_a_long_running_fault_is_said_again_eventually(self, caplog):
        """One line in week-old logs is not evidence that something is still broken."""
        problem, now = self._reporter(repeat_after=100.0)
        with caplog.at_level(logging.DEBUG):
            problem.report("cycle", logging.ERROR, "it broke")
            now[0] += 150
            problem.report("cycle", logging.ERROR, "it broke")
        assert [record.levelno for record in caplog.records] == [logging.ERROR, logging.ERROR]
        assert "still" in caplog.records[1].getMessage()

    def test_a_problem_can_wait_longer_before_it_is_said_again(self, caplog):
        """A standing state says itself less often than the instance's faults do."""
        problem, now = self._reporter(repeat_after=100.0)
        with caplog.at_level(logging.WARNING):
            problem.report("rates", logging.WARNING, "none published", repeat_after=1000.0)
            now[0] += 150
            problem.report("rates", logging.WARNING, "none published", repeat_after=1000.0)
            now[0] += 900
            problem.report("rates", logging.WARNING, "none published", repeat_after=1000.0)
        assert len(caplog.records) == 2 and "still, after 2 more" in caplog.records[1].getMessage()

    def test_a_timestamp_is_not_a_new_problem(self, caplog):
        """A message naming the half-hour it asked from moves every half-hour, as a duration
        moves, and is the same fault each time."""
        problem, _now = self._reporter()
        with caplog.at_level(logging.WARNING):
            for start in ("2026-12-10T08:00:00Z", "2026-12-10T08:30:00Z", "2026-12-10T09:00:00+00:00"):
                problem.report("rates", logging.WARNING, "no rates from %s", start)
        assert len(caplog.records) == 1

    def test_an_identity_decides_what_counts_as_the_same_problem(self, caplog):
        """A message carrying something that moves on its own - a reading's age, the address
        in an exception's repr - renders differently every time, so nothing is ever a repeat
        and the throttle is defeated while every test still passes."""
        problem, now = self._reporter()
        with caplog.at_level(logging.DEBUG):
            for age in (31, 71, 111):
                problem.report("cycle", logging.ERROR, "the reading is %ss old", age, identity="stale")
                now[0] += 1
        levels = [record.levelno for record in caplog.records]
        assert levels == [logging.ERROR, logging.DEBUG, logging.DEBUG], levels
        assert "111s old" in caplog.records[-1].getMessage(), "the throttled repeat lost the detail"

    def test_a_number_that_is_the_reason_is_still_news(self, caplog):
        """The correction to the correction. Keying on the exception's type collapsed every
        failure of a kind into one; normalising every digit then collapsed an HTTP 404 into an
        HTTP 500. A duration and an address are reliably not reasons - a status code is, and
        it is not followed by a unit, which is what keeps them apart."""
        problem, _now = self._reporter()
        with caplog.at_level(logging.DEBUG):
            problem.report("cycle", logging.ERROR, "the API answered %s", 404)
            problem.report("cycle", logging.ERROR, "the API answered %s", 500)
        assert [record.levelno for record in caplog.records] == [logging.ERROR, logging.ERROR]

    def test_a_duration_counting_up_is_the_same_fault(self, caplog):
        problem, now = self._reporter()
        with caplog.at_level(logging.DEBUG):
            for age in (31, 71, 111):
                problem.report("cycle", logging.ERROR, "the reading is %ss old", age)
                now[0] += 1
        levels = [record.levelno for record in caplog.records]
        assert levels == [logging.ERROR, logging.DEBUG, logging.DEBUG], levels
        assert "111s old" in caplog.records[-1].getMessage(), "the throttled repeat lost the detail"

    def test_an_address_that_moves_is_the_same_fault(self, caplog):
        """A fresh connection object supplies a new one on every attempt."""
        problem, now = self._reporter()
        with caplog.at_level(logging.DEBUG):
            for address in ("0x7fcf376ae710", "0x7fcf376aee90"):
                problem.report("cycle", logging.WARNING, "conn at %s timed out", address)
                now[0] += 1
        assert [record.levelno for record in caplog.records] == [logging.WARNING, logging.DEBUG]

    def test_an_identity_that_changes_is_still_news(self, caplog):
        """The default behaviour has to survive being made explicit, or a fault that turned
        into a different fault would be hidden by the thing that stops it repeating."""
        problem, _now = self._reporter()
        with caplog.at_level(logging.DEBUG):
            problem.report("cycle", logging.ERROR, "the reading is 31s old", identity="stale")
            problem.report("cycle", logging.ERROR, "the bridge is unreachable", identity="unreachable")
        assert [record.levelno for record in caplog.records] == [logging.ERROR, logging.ERROR]

    def test_two_problems_do_not_hide_each_other(self, caplog):
        problem, _now = self._reporter()
        with caplog.at_level(logging.DEBUG):
            problem.report("inside", logging.WARNING, "inside is unreadable")
            problem.report("outside", logging.WARNING, "outside is unreadable")
        assert [record.levelno for record in caplog.records] == [logging.WARNING, logging.WARNING]

    def test_recovery_is_reported_with_the_count(self, caplog):
        """The gap in the journal is explained rather than merely absent."""
        problem, now = self._reporter()
        with caplog.at_level(logging.DEBUG):
            for _ in range(3):
                problem.report("cycle", logging.ERROR, "it broke")
                now[0] += 1
            caplog.clear()
            problem.cleared("cycle", "it works again")
        assert "it works again" in caplog.text
        assert "3" in caplog.text

    def test_an_ordinary_cycle_says_nothing(self, caplog):
        """`cleared` is called every successful cycle, so it must be silent when nothing was
        wrong - otherwise the throttle would have swapped one repeated line for another."""
        problem, _now = self._reporter()
        with caplog.at_level(logging.DEBUG):
            problem.cleared("cycle", "it works again")
        assert caplog.text == ""


class TestWhichSourcesAreEnabled:
    """The ``sources:`` list decides, for a control as for the collectors."""

    def test_the_list_is_lowercased(self):
        assert enabled_sources({"sources": ["Hue", "openmeteo"]}) == frozenset({"hue", "openmeteo"})

    @pytest.mark.parametrize("settings", [{}, {"sources": None}, {"sources": "hue"}, {"sources": {"hue": 1}}])
    def test_no_list_enables_nothing(self, settings):
        """A scalar is not a list of one: validation reports it, and nothing here may read
        ``"hue"`` character by character into a set of single letters."""
        assert enabled_sources(settings) == frozenset()

    def test_an_entry_that_is_not_a_name_is_skipped(self):
        assert enabled_sources({"sources": ["hue", None, 7, {"x": 1}]}) == frozenset({"hue"})

    def test_the_list_keeps_the_order_it_was_written_in(self):
        """The collectors start in this order, staggered, so it is not the set's to decide."""
        assert listed_sources({"sources": ["openmeteo", "Hue", 7, "zappi"]}) == ["openmeteo", "hue", "zappi"]

    def test_every_reader_of_the_list_agrees(self):
        """The MCP tools and the collectors import the same function a control reads it
        through, and give the same answer."""
        import sendtoinflux
        import toinflux.mcp_common
        from sendtoinflux import _requested_sources
        from toinflux.mcp_common import configured_sources

        assert sendtoinflux.listed_sources is toinflux.mcp_common.listed_sources is listed_sources

        settings = {"sources": ["Hue", None, "openmeteo"]}
        args = type("Args", (), {"source": None})()
        assert configured_sources(settings) == _requested_sources(settings, args) == listed_sources(settings)
        assert enabled_sources(settings) == frozenset(listed_sources(settings))

    def test_the_problem_names_the_source_and_the_setting(self):
        assert disabled_source_problem("hue", frozenset({"hue"})) is None
        assert disabled_source_problem("Hue", frozenset({"hue"})) is None
        assert disabled_source_problem("hue", frozenset()) == (
            "source 'hue' is disabled: it is not in the 'sources:' list in the settings file. "
            "Add it there to use it in a control"
        )


class TestForecastLeadHours:
    """forecast_hours switches forecasting on; a bad list is caught by --check-config,
    not left to warn in the log every collection while current conditions carry on."""

    @staticmethod
    def _with(sample_settings, value, source="openmeteo"):
        sample_settings["sources"] = [source]
        sample_settings["openmeteo"] = {"db": "w", "interval": 900, "latitude": 1, "longitude": 2}
        sample_settings["carbonintensity"] = {"db": "g", "interval": 1800}
        sample_settings[source]["forecast_hours"] = value
        return sample_settings

    def test_absent_is_off_and_valid(self, sample_settings):
        sample_settings["sources"] = ["openmeteo"]
        sample_settings["openmeteo"] = {"db": "w", "interval": 900, "latitude": 1, "longitude": 2}
        validate_settings(sample_settings)

    @pytest.mark.parametrize(
        "source,value", [("openmeteo", [3, 6, 12, 24]), ("openmeteo", [382]), ("carbonintensity", [1, 47])]
    )
    def test_a_usable_list_is_accepted(self, sample_settings, source, value):
        validate_settings(self._with(sample_settings, value, source))

    @pytest.mark.parametrize(
        "value,expected",
        [
            (3, "must be a non-empty list"),
            ([], "must be a non-empty list"),
            ([True], "entries must be whole hours from 1 to 382"),
            ([0], "entries must be whole hours from 1 to 382"),
            ([1.5], "entries must be whole hours from 1 to 382"),
            ([383], "entries must be whole hours from 1 to 382"),
            ([3, 3], "must not repeat a lead time"),
        ],
    )
    def test_an_unusable_list_is_refused(self, sample_settings, value, expected):
        with pytest.raises(ConfigError, match=f"openmeteo.forecast_hours {expected}"):
            validate_settings(self._with(sample_settings, value))

    def test_carbon_intensity_reaches_47_hours(self, sample_settings):
        with pytest.raises(ConfigError, match="whole hours from 1 to 47"):
            validate_settings(self._with(sample_settings, [48], "carbonintensity"))

    def test_a_source_with_no_forecast_refuses_it(self, sample_settings):
        sample_settings["hue"]["forecast_hours"] = [3]
        with pytest.raises(ConfigError, match="hue.forecast_hours is not supported: hue has no forecast"):
            validate_settings(sample_settings)


class TestPublishedValuesAhead:
    """The switch for values a source publishes ahead, Octopus's ``rates_ahead``."""

    def _with(self, sample_settings, **section):
        sample_settings["sources"] = [*sample_settings.get("sources", []), "octopus"]
        sample_settings["octopus"] = {
            "db": "energy",
            "interval": 1800,
            "api_key": "k",
            "mpan": "0",
            "meter_serial": "0",
            "product_code": "AGILE-24-10-01",
            "tariff_code": "E-1R-AGILE-24-10-01-C",
            **section,
        }
        return sample_settings

    @pytest.mark.parametrize("value", [True, False])
    def test_a_bool_is_accepted(self, sample_settings, value):
        validate_settings(self._with(sample_settings, rates_ahead=value))

    @pytest.mark.parametrize("value", ["true", 1, None])
    def test_anything_else_is_refused_rather_than_read_as_off(self, sample_settings, value):
        with pytest.raises(ConfigError, match=f"octopus.rates_ahead must be true or false \\(got {value!r}\\)"):
            validate_settings(self._with(sample_settings, rates_ahead=value))

    def test_switched_on_without_a_tariff_is_accepted_because_the_account_names_it(self, sample_settings):
        settings = self._with(sample_settings, rates_ahead=True)
        del settings["octopus"]["product_code"], settings["octopus"]["tariff_code"]
        validate_settings(settings)

    def test_half_a_tariff_is_refused(self, sample_settings):
        settings = self._with(sample_settings)
        del settings["octopus"]["product_code"]
        with pytest.raises(ConfigError, match="octopus.tariff_code is set without octopus.product_code"):
            validate_settings(settings)

    def test_forecast_hours_stays_refused(self, sample_settings):
        with pytest.raises(ConfigError, match="octopus.forecast_hours is not supported"):
            validate_settings(self._with(sample_settings, forecast_hours=[3]))


class TestASourceCanRefuseItsOwnSettings:
    """validate_settings() asks each enabled source about the keys only it understands."""

    def test_a_mistyped_carbon_intensity_field_is_refused(self, sample_settings):
        sample_settings["sources"] = ["carbonintensity"]
        sample_settings["carbonintensity"] = {"db": "g", "interval": 1800, "fields": ["intensity_actaul"]}
        with pytest.raises(ConfigError, match="carbonintensity.fields may only name"):
            validate_settings(sample_settings)

    def test_the_base_has_nothing_to_say(self, sample_settings):
        from toinflux.influx import DataHandler

        assert DataHandler.settings_problems("hue", sample_settings["hue"]) == []
        validate_settings(sample_settings)


class TestSideMeasurementSwitches:
    """The switch for Octopus's dispatches, ``charging_slots``, read with a strict ``is True``."""

    def _with(self, sample_settings, **section):
        sample_settings["sources"] = [*sample_settings.get("sources", []), "octopus"]
        sample_settings["octopus"] = {
            "db": "energy",
            "interval": 300,
            "api_key": "k",
            "mpan": "0",
            "meter_serial": "0",
            **section,
        }
        return sample_settings

    @pytest.mark.parametrize("value", [True, False])
    def test_a_bool_is_accepted(self, sample_settings, value):
        validate_settings(self._with(sample_settings, charging_slots=value))

    @pytest.mark.parametrize("value", ["true", 1, None])
    def test_anything_else_is_refused_rather_than_read_as_off(self, sample_settings, value):
        with pytest.raises(ConfigError, match=f"octopus.charging_slots must be true or false \\(got {value!r}\\)"):
            validate_settings(self._with(sample_settings, charging_slots=value))

    def test_every_side_measurement_is_listed_with_its_source(self):
        from toinflux.general import side_sources

        assert [(source, side.key) for source, side in side_sources()] == [
            ("octopus", "planned_dispatches"),
            ("octopus", "planned_dispatch_revisions"),
            ("octopus", "completed_dispatches"),
        ]


#: Clocks go forward at 01:00 UTC on 29 March 2026 and back at 01:00 UTC on 25 October.
LONDON = zoneinfo.ZoneInfo("Europe/London")


def _utc(text):
    """Return the epoch time of a UTC ``YYYY-MM-DD HH:MM``.

    Args:
        text (str): the UTC time

    Returns:
        int: seconds since the epoch
    """
    return calendar.timegm(time.strptime(text, "%Y-%m-%d %H:%M"))


def _london(when):
    """Return an epoch time as London ``YYYY-MM-DD HH:MM ZONE``, which is what a failure shows.

    Args:
        when (float): seconds since the epoch

    Returns:
        str: the local time and zone abbreviation
    """
    return datetime.datetime.fromtimestamp(when, LONDON).strftime("%Y-%m-%d %H:%M %Z")


def _next(earliest, at):
    """Return ``next_collection_time`` in London, as London time.

    Args:
        earliest (float): the epoch time the interval has passed at
        at (str): the ``at`` setting

    Returns:
        str: the collection's London time
    """
    return _london(next_collection_time(earliest, at, LONDON))


class TestParsingAt:
    @pytest.mark.parametrize(
        "value,expected",
        [
            (None, None),
            ("*", None),
            ("*:05", (None, 5)),
            ("*:00", (None, 0)),
            ("03:17", (3, 17)),
            ("3:17", (3, 17)),
            ("00:00", (0, 0)),
            ("23:59", (23, 59)),
        ],
    )
    def test_every_accepted_form(self, value, expected):
        assert parse_collect_at(value) == expected

    @pytest.mark.parametrize(
        "value", ["24:00", "03:60", "*:60", "3:7", "03:17:00", "03-17", "**", "", " 03:17", "03:17\n"]
    )
    def test_anything_else_is_refused_naming_the_accepted_forms(self, value):
        with pytest.raises(ConfigError) as caught:
            parse_collect_at(value)
        assert '"*", "*:MM" or "HH:MM"' in str(caught.value)
        assert repr(value) in str(caught.value)

    def test_an_unquoted_time_is_refused_with_the_reason(self):
        """PyYAML reads an unquoted 23:59 as the base-60 integer 1439, and 03:17 as a string
        only because of its leading zero, so the number is what a forgotten quote produces."""
        value = yaml.safe_load("at: 23:59")["at"]
        assert value == 1439
        with pytest.raises(ConfigError, match="must be quoted.*got 1439.*unquoted time such as 23:59"):
            parse_collect_at(value)


class TestValidatingAt:
    def test_a_bad_value_fails_validation_naming_the_setting(self, sample_settings):
        sample_settings["speedtest"]["at"] = "25:00"
        with pytest.raises(ConfigError, match=r"speedtest\.at must be one of \"\*\", \"\*:MM\" or \"HH:MM\""):
            validate_settings(sample_settings)

    def test_every_good_value_passes(self, sample_settings):
        for value in ("*", "*:05", "03:17"):
            sample_settings["speedtest"]["at"] = value
            validate_settings(sample_settings)

    def test_a_streaming_source_is_refused_it(self, sample_settings):
        """A streaming source's points are written as messages arrive; its interval paces
        only a health probe, so a time of day would schedule nothing anybody could see."""
        sample_settings["nuki"] = {"db": "nuki_db", "interval": 300, "at": "03:17"}
        sample_settings["mqtt"] = {"broker_host": "mqtt.example.com"}
        with pytest.raises(ConfigError, match=r"nuki\.at is not supported: nuki streams its readings over MQTT"):
            validate_settings(sample_settings, source="nuki")

    def test_a_streaming_source_may_say_star(self, sample_settings):
        """Refused for the same reason, since a source that never collects on a timer cannot
        be scheduled whichever value is written."""
        sample_settings["nuki"] = {"db": "nuki_db", "interval": 300, "at": "*"}
        sample_settings["mqtt"] = {"broker_host": "mqtt.example.com"}
        with pytest.raises(ConfigError, match=r"nuki\.at is not supported"):
            validate_settings(sample_settings, source="nuki")


class TestNextCollectionTime:
    @pytest.mark.parametrize("at", [None, "*"])
    def test_without_a_time_of_day_it_is_when_the_interval_passes(self, at):
        assert next_collection_time(1234.5, at) == 1234.5

    def test_the_next_matching_time_of_day(self):
        assert _next(_utc("2026-06-01 11:00"), "03:17") == "2026-06-02 03:17 BST"

    def test_a_matching_minute_counts_from_its_start(self):
        assert _next(_utc("2026-06-01 02:17"), "03:17") == "2026-06-01 03:17 BST"

    def test_a_moment_after_the_slot_waits_a_day(self):
        """Why a daily collection wants an interval a little under 24 hours: armed from when the
        last one started, an interval of exactly a day arms it just after the slot."""
        started = _utc("2026-06-01 02:17") + 0.25
        assert _next(started + 86400, "03:17") == "2026-06-03 03:17 BST"
        assert _next(started + 82800, "03:17") == "2026-06-02 03:17 BST"

    def test_minutes_past_every_hour(self):
        assert _next(_utc("2026-06-01 11:06"), "*:05") == "2026-06-01 13:05 BST"
        assert _next(_utc("2026-06-01 11:04"), "*:05") == "2026-06-01 12:05 BST"

    def test_a_time_the_clocks_go_forward_over_is_collected_straight_after(self):
        """Debian cron's behaviour for a fixed-time job (cron(8)): run soon after the change."""
        before = _utc("2026-03-28 12:00")
        assert _next(before, "01:30") == "2026-03-29 02:00 BST"
        assert _next(before, "01:00") == "2026-03-29 02:00 BST"
        assert _next(before, "00:59") == "2026-03-29 00:59 GMT"
        assert _next(before, "02:00") == "2026-03-29 02:00 BST"

    def test_the_day_after_the_clocks_go_forward_is_ordinary(self):
        assert _next(_utc("2026-03-29 01:01"), "01:30") == "2026-03-30 01:30 BST"

    def test_minutes_past_the_hour_have_no_catch_up(self):
        """A wildcard hour, as in cron: the hour that does not happen has no :30 in it."""
        assert _next(_utc("2026-03-29 00:31"), "*:30") == "2026-03-29 02:30 BST"

    def test_a_time_the_clocks_go_back_over_is_collected_once(self):
        first = next_collection_time(_utc("2026-10-24 12:00"), "01:30", LONDON)
        assert _london(first) == "2026-10-25 01:30 BST"
        assert _next(first + 600, "01:30") == "2026-10-26 01:30 GMT"

    def test_minutes_past_the_hour_happen_again_in_a_repeated_hour(self):
        first = next_collection_time(_utc("2026-10-25 00:00"), "*:30", LONDON)
        assert _london(first) == "2026-10-25 01:30 BST"
        assert next_collection_time(first + 600, "*:30", LONDON) == first + 3600
        assert _london(first + 3600) == "2026-10-25 01:30 GMT"

    @pytest.mark.parametrize("at,most", [("03:17", 25 * 3600), ("01:30", 25 * 3600), ("*:05", 2 * 3600)])
    def test_a_year_of_collections_skips_and_repeats_nothing(self, at, most):
        """Walk 2026 a collection at a time, each armed a minute after the last: no wait is
        ever longer than a day (or two hours, for *:MM), and an HH:MM collects on every one
        of the year's days exactly once, the two clock changes included."""
        when = _utc("2026-01-01 00:00")
        collections = []
        while when < _utc("2027-01-01 00:00"):
            following = next_collection_time(when + 60, at, LONDON)
            assert 0 < following - when <= most, (_london(when), _london(following))
            collections.append(_london(following))
            when = following
        if not at.startswith("*"):
            days = [moment[:10] for moment in collections if moment.startswith("2026")]
            assert len(days) == len(set(days)) == 365

    @staticmethod
    def _readme_intervals():
        """Return the intervals the README's "Collecting at a time of day" section recommends.

        Returns:
            set: the recommended intervals in seconds
        """
        readme = (Path(__file__).resolve().parents[1] / "README.md").read_text(encoding="utf-8")
        section = readme.split("### Collecting at a time of day", 1)[1].split("\n#", 1)[0]
        return {int(value) for value in re.findall(r"`(\d+)` for|interval: (\d+)", section) for value in value if value}

    @pytest.mark.parametrize("at", ["03:17", "01:30", "00:30"])
    def test_the_readme_s_intervals_keep_their_day(self, at):
        """Each interval the README recommends keeps its period through 2026 in London, both clock
        changes included, with every collection starting an hour late. A margin of one hour
        is not enough: the day the clocks go forward is 23 hours long, so 82800 loses it."""
        intervals = self._readme_intervals()
        assert {72000, 158400, 590400} <= intervals
        for interval in intervals:
            days = math.ceil(interval / 86400)
            slot = next_collection_time(_utc("2026-01-01 00:00"), at, LONDON)
            while slot < _utc("2027-01-01 00:00"):
                following = next_collection_time(slot + 3600 + interval, at, LONDON)
                gap = datetime.date.fromisoformat(_london(following)[:10]) - datetime.date.fromisoformat(
                    _london(slot)[:10]
                )
                assert gap.days == days, (interval, _london(slot), _london(following))
                slot = following

    def test_an_interval_an_hour_short_loses_the_spring_day(self):
        """Why the README asks for a few hours: the day the clocks go forward has 23 of them."""
        saturday = next_collection_time(_utc("2026-03-28 00:00"), "03:17", LONDON)
        assert _next(saturday + 0.25 + 82800, "03:17") == "2026-03-30 03:17 BST"

    def test_with_no_zone_it_reads_the_machine_s_own(self):
        """The default path, in a child process so the zone is this test's to choose: Python
        has no tzset on every platform. The machine's zone must follow daylight saving rather
        than be captured as a fixed offset, so the same 03:17 is 02:17 UTC in summer."""
        script = textwrap.dedent(f"""
            import sys
            sys.path.insert(0, {str(Path(__file__).resolve().parents[1])!r})
            from toinflux.general import next_collection_time
            print(next_collection_time({_utc("2026-01-15 12:00")}, "03:17"),
                  next_collection_time({_utc("2026-07-15 12:00")}, "03:17"))
            """)
        result = subprocess.run(
            [sys.executable, "-c", script],
            capture_output=True,
            text=True,
            timeout=60,
            env={**os.environ, "TZ": "Europe/London", "PYTHONPATH": ""},
            check=True,
        )
        winter, summer = (float(value) for value in result.stdout.split())
        assert winter == _utc("2026-01-16 03:17")
        assert summer == _utc("2026-07-16 02:17")
