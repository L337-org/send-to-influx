"""Tests for johomu/settings_split.py: which settings are fixed, and the two files they live in."""

import os

import pytest
import yaml

from johomu.credentials import CREDENTIAL_FIELDS
from johomu.settings_split import (
    COLLECTOR,
    COLLECTORS_FILE,
    FIXED,
    classify,
    collectors_path,
    merge,
    misplaced,
    split,
)

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))


def _example(name):
    """Return a shipped example file, parsed.

    Args:
        name (str): the file name in the repository root

    Returns:
        dict: its contents
    """
    with open(os.path.join(REPO_ROOT, name), encoding="utf8") as handle:
        return yaml.safe_load(handle)


class TestTheRule:
    """A setting a credential travels to, or that enables a write capability, is fixed."""

    @pytest.mark.parametrize("credential", sorted(CREDENTIAL_FIELDS))
    def test_every_credential_is_fixed(self, credential):
        section, field = CREDENTIAL_FIELDS[credential]
        assert classify(section, field) == FIXED

    @pytest.mark.parametrize("field", ["host", "user", "host2", "user2", "host17", "user17"])
    def test_every_hue_bridge_and_its_token_are_fixed(self, field):
        assert classify("hue", field) == FIXED

    @pytest.mark.parametrize(
        ("section", "field"),
        [
            ("controls", "enabled"),
            ("controls", "mcp_write"),
            ("hue", "mcp_read_write"),
            ("speedtest", "mcp_read_write"),
        ],
    )
    def test_every_write_capability_is_fixed(self, section, field):
        assert classify(section, field) == FIXED

    @pytest.mark.parametrize(
        ("section", "field"),
        [
            ("myenergi", "eddi_url"),
            ("myenergi", "zappi_url"),
            ("myenergi", "harvi_url"),
            ("myenergi", "dayhour_url"),
            ("myenergi", "auth_serial"),
            ("hue", "insecure"),
        ],
    )
    def test_where_and_how_a_credential_is_sent_is_fixed(self, section, field):
        assert classify(section, field) == FIXED

    @pytest.mark.parametrize("section", ["influx", "mqtt", "mcp", "enforce_permissions", "logfile", "loglevel"])
    def test_connection_and_installation_sections_are_fixed_whole(self, section):
        assert classify(section) == FIXED
        assert classify(section, "anything") == FIXED

    def test_an_unknown_key_is_fixed(self):
        # Fails closed: a field added without classifying it stays out of the writable file.
        assert classify("hue", "a_new_field") == FIXED
        assert classify("a_new_section") == FIXED

    @pytest.mark.parametrize(
        ("section", "field"),
        [
            ("sources", None),
            ("stagger_seconds", None),
            ("hue", "interval"),
            ("hue", "sensors"),
            ("speedtest", "at"),
            ("octopus", "mpan"),
            ("zappi", "serial"),
            ("zappi", "devices"),
            ("controls", "db"),
        ],
    )
    def test_collector_settings(self, section, field):
        assert classify(section, field) == COLLECTOR


class TestTheShippedExamples:
    """The two example files hold only their own kind, and together the whole configuration."""

    def test_example_settings_holds_only_fixed_settings(self):
        assert misplaced(_example("example_settings.yaml"), FIXED) == []

    def test_example_collectors_holds_only_collector_settings(self):
        assert misplaced(_example("example_collectors.yaml"), COLLECTOR) == []

    def test_every_collector_setting_is_documented_in_the_example(self):
        # The example is where a user finds a setting, so one the tables accept but the
        # example never mentions, even commented out, is undocumented.
        with open(os.path.join(REPO_ROOT, "example_collectors.yaml"), encoding="utf8") as handle:
            text = handle.read()
        from johomu.settings_split import _COLLECTOR_KEYS, _SCHEDULE

        missing = [
            f"{section}.{key}"
            for section, keys in _COLLECTOR_KEYS.items()
            for key in sorted(keys - _SCHEDULE)
            if not _documented(text, section, key)
        ]
        assert missing == []

    def test_every_key_all_sources_share_is_documented_somewhere(self):
        # These are described once, on the first source that uses them, rather than per source.
        from johomu.settings_split import _SCHEDULE

        text = ""
        for name in ("example_settings.yaml", "example_collectors.yaml"):
            with open(os.path.join(REPO_ROOT, name), encoding="utf8") as handle:
                text += handle.read()
        assert [key for key in sorted(_SCHEDULE) if f"{key}:" not in text] == []


def _documented(text, section, key):
    """Return whether a key appears, set or commented out, inside a section of an example.

    Args:
        text (str): the example file
        section (str): the top-level section
        key (str): the key inside it

    Returns:
        bool: True when the section sets the key, has it commented out, or names it in prose
    """
    lines = text.splitlines()
    try:
        start = lines.index(f"{section}:")
    except ValueError:
        return False
    for line in lines[start + 1 :]:
        if line and not line.startswith((" ", "#")):
            return False
        # Set, commented out, or named in the prose as `key:`.
        if line.lstrip(" #").startswith(f"{key}:") or f"`{key}:`" in line:
            return True
    return False


class TestMisplaced:
    """Each file is checked for settings that belong in the other."""

    def test_names_collector_settings_in_the_fixed_file(self):
        document = {"influx": {"url": "x"}, "sources": ["hue"], "hue": {"host": "h", "interval": 300}}
        assert misplaced(document, FIXED) == ["sources", "hue.interval"]

    def test_names_fixed_settings_in_the_collector_file(self):
        document = {"hue": {"interval": 300, "host": "attacker.example"}, "influx": {"url": "x"}}
        assert misplaced(document, COLLECTOR) == ["hue.host", "influx"]

    def test_refuses_a_split_section_that_is_not_a_mapping_in_the_collector_file(self):
        # It could not be checked key by key, and would replace the fixed half on merge.
        assert misplaced({"hue": ["host"]}, COLLECTOR) == ["hue"]

    def test_an_all_commented_split_section_is_empty(self):
        assert misplaced({"controls": None}, COLLECTOR) == []


class TestSplitAndMerge:
    """Splitting a single-file configuration and merging the parts give back the original."""

    def test_round_trip(self):
        document = {
            "enforce_permissions": True,
            "sources": ["hue", "octopus"],
            "influx": {"url": "https://influx.example", "token": "t"},
            "hue": {"host": "h", "user": "u", "insecure": True, "interval": 300, "sensors": {"a": "b"}},
            "octopus": {"api_key": "k", "mpan": "m", "interval": 1800},
            "controls": {"enabled": True, "db": "control_db"},
        }
        fixed, collector = split(document)
        assert misplaced(fixed, FIXED) == []
        assert misplaced(collector, COLLECTOR) == []
        assert merge(fixed, collector) == document
        assert collector == {
            "sources": ["hue", "octopus"],
            "hue": {"interval": 300, "sensors": {"a": "b"}},
            "octopus": {"mpan": "m", "interval": 1800},
            "controls": {"db": "control_db"},
        }

    def test_a_split_section_with_one_kind_appears_in_one_part(self):
        fixed, collector = split({"myenergi": {"apikey": "k", "eddi_url": "u"}})
        assert fixed == {"myenergi": {"apikey": "k", "eddi_url": "u"}}
        assert collector == {}

    def test_an_all_commented_section_does_not_blank_the_fixed_half(self):
        assert merge({"controls": {"enabled": True}}, {"controls": None}) == {"controls": {"enabled": True}}

    def test_merge_does_not_change_its_inputs(self):
        fixed = {"hue": {"host": "h"}}
        collector = {"hue": {"interval": 300}}
        merge(fixed, collector)
        assert fixed == {"hue": {"host": "h"}}
        assert collector == {"hue": {"interval": 300}}


def test_collectors_path_is_in_the_state_directory(tmp_path):
    assert collectors_path(str(tmp_path)) == os.path.join(str(tmp_path), COLLECTORS_FILE)
