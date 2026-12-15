"""Guards on the per-field metadata every read tool, resource and generated document
is built from - ``MCP_FIELD_METADATA`` on each ``DataHandler`` subclass.

Coverage of it used to rest on prose in UNITS.md asking whoever added a source to keep
the two in step. That is the shape of thing this module replaces: a field with no
metadata is absent from ``get_documentation`` entirely and appears in ``list_fields``
with no unit and no kind, which is a silently incomplete answer rather than a visible
gap, and nobody notices until a chart is already wrong.

What is checked, and why each is a guard rather than a preference:

* Every declared entry says something - a unit, coded values, or a description. Not all
  three, and deliberately not "a unit" alone: a diagnostic flag, a text label and a
  status code genuinely have no unit, so demanding one would invite a made-up unit, and
  demanding prose everywhere would invite filler written to satisfy CI. Saying *nothing*
  is the only failure here.
* Every declared entry says how it may be aggregated. This is the one fact that cannot
  be recovered from the value: taking the mean of a cumulative counter produces a
  plausible chart that means nothing, and no unit, type or coded value distinguishes
  those fields from an instantaneous reading.
* No description merely restates its field name. One that does costs context on every
  detailed call and conveys nothing, so a self-describing field
  (``temperature_2m``, ``download``) is expected to carry none at all.
* UNITS.md and the metadata agree about every unit and every coded value.

The UNITS.md check is deliberately **one-way** - metadata implies a UNITS.md entry,
never the reverse. That file legitimately carries rows with no field-keyed counterpart:
Hue's rows are by device class, because its field keys are the operator's own device
names, and carbon intensity's ``gen_<fuel>`` is a pattern rather than a key. A reverse
check would fail on both, and the exclusion list that fixed it would be the thing
nobody maintained.

It compares units and coded values only, **never prose**. The MCP ``description`` and
UNITS.md's Notes column are written for different readers and are deliberately not the
same text: Notes carry caveats, conditional-collection rules and disagreements with
vendor documentation for a human maintainer, where a description exists solely to let a
model pick the right field. Neither is derived from the other, so comparing them would
only force them to converge on whichever reader was served worse.
"""

import pathlib
import re

import pytest

from johomu.control_record import PLAN_SOURCE, RECORD_SOURCE, ControlRecord, PlanRecord
from johomu.general import known_sources, side_sources, source_class
from johomu.mcp_read import FIELD_KINDS
from johomu.philipshue import (
    HUE_DEFAULT_TEMPERATURE_UNIT,
    HUE_DEVICE_CLASSES,
    HUE_TEMPERATURE_UNITS,
)

UNITS_MD = pathlib.Path(__file__).resolve().parent.parent / "UNITS.md"

# A section heading naming its source in backticks, e.g. "## MyEnergi Zappi (`zappi`)".
_HEADING_RE = re.compile(r"^## .*\(`([^`]+)`\)\s*$")

# A backticked token inside a table cell - how UNITS.md writes a field key.
_BACKTICKED_RE = re.compile(r"`([^`]+)`")

# A table row's separator line, which carries no content.
_SEPARATOR_RE = re.compile(r"^\|[\s:|-]+\|$")


def _sections():
    """Split UNITS.md into ``{source name: [lines]}`` by its ``## `` headings.

    Returns:
        dict: source name to the lines under its heading
    """
    sections = {}
    current = None
    for line in UNITS_MD.read_text(encoding="utf-8").splitlines():
        heading = _HEADING_RE.match(line)
        if heading:
            current = heading.group(1)
            sections[current] = []
        elif current is not None:
            sections[current].append(line)
    return sections


def _rows(lines):
    """Yield each table row in a section as its list of stripped cells.

    Separator rows are skipped; a header row is not, since it is indistinguishable from
    a content row by shape alone and matching "Field"/"Unit" as a key would simply never
    happen.

    Args:
        lines: the section's lines

    Returns:
        collections.abc.Iterator: one list of stripped cells per row
    """
    for line in lines:
        stripped = line.strip()
        if not stripped.startswith("|") or _SEPARATOR_RE.match(stripped):
            continue
        yield [cell.strip() for cell in stripped.strip("|").split("|")]


def _unit_cells(lines):
    """Map each documented field key to the unit cells of the rows naming it.

    A row may name several keys sharing one unit (``` `ectp1`, `ectp2`, `ectp3` ```), and
    a key may appear in more than one row, so the value is a list.

    Args:
        lines: the section's lines

    Returns:
        dict: ``{field key: [unit cell text]}``
    """
    out = {}
    for cells in _rows(lines):
        unit = cells[1] if len(cells) > 1 else ""
        for key in _BACKTICKED_RE.findall(cells[0]):
            out.setdefault(key, []).append(unit)
    return out


def _code_key(cell):
    """Return a code table's first cell as the key the metadata uses, or None for a header.

    A whole number, negative included, is a numeric code; a backticked token is a text code,
    such as the zappi's ``pst``. Anything else, such as the ``Value`` header, is not a code.

    Args:
        cell: the row's first cell, stripped

    Returns:
        int, str or None: the code, or None where the row is not one
    """
    if re.fullmatch(r"-?\d+", cell):
        return int(cell)
    backticked = re.fullmatch(r"`([^`]+)`", cell)
    return backticked.group(1) if backticked else None


def _code_table(lines, field):
    """Parse the code table documenting one field's values.

    Found by the line introducing it - the one naming the field in backticks alongside
    the word "codes" - and read as the *first* table after it. Anchored on that line
    rather than on position, so an edit that adds a paragraph between the two does not
    silently start reading the wrong table.

    Stopping at the end of that one table is load-bearing, and was found by this check
    failing: Nuki documents ``stateValue`` and ``doorsensorStateValue`` in consecutive
    tables, and reading to the end of the section merged them - so ``stateValue``'s code
    1 came back as the door sensor's "deactivated" and every shared code was reported as
    a disagreement that did not exist.

    Args:
        lines: the section's lines
        field: the field key whose codes are wanted

    Returns:
        dict: ``{code: label}``, empty when no such table is documented
    """
    marker = f"`{field}` codes"
    start = next((i for i, line in enumerate(lines) if marker in line), None)
    if start is None:
        return {}
    codes = {}
    for line in lines[start + 1 :]:
        stripped = line.strip()
        if not stripped.startswith("|"):
            # Blank lines before the table are skipped; anything else after it ends it.
            if codes:
                break
            continue
        cells = next(_rows([line]), None)
        if cells and len(cells) > 1:
            key = _code_key(cells[0])
            if key is not None:
                codes[key] = cells[1]
    return codes


def _declared():
    """Every declared field metadata entry, as ``(source, field, meta)`` triples.

    Returns:
        list: ``(source, field, meta)`` triples, sorted for a stable failure order
    """
    out = []
    classes = [(source, source_class(source)) for source in known_sources()]
    # The controls' history is read like a source and is not one, so known_sources() leaves it out.
    classes.append((RECORD_SOURCE, ControlRecord))
    classes.append((PLAN_SOURCE, PlanRecord))
    for source, cls in classes:
        for field, meta in sorted(cls.MCP_FIELD_METADATA.items()):
            out.append((source, field, meta))
    # Side measurements are read as sources of their own, under their own names, so each is
    # held to the same standard as one.
    for source, side in side_sources():
        for field, meta in sorted(side.fields.items()):
            out.append((f"{source}_{side.key}", field, meta))
    return out


DECLARED = _declared()
SECTIONS = _sections()

# Every source that declares any metadata at all, so a source shipping a table with no
# UNITS.md section behind it fails once rather than once per field.
DECLARING_SOURCES = sorted({source for source, _, _ in DECLARED})


def _ids(triples):
    """pytest ids of the form "zappi.che", so a failure names the field directly."""
    return [f"{source}.{field}" for source, field, _ in triples]


class TestEveryEntrySaysSomething:
    """An entry that carries no unit, no coded values and no description is a field key
    with a metadata entry that tells a caller nothing it did not already have."""

    @pytest.mark.parametrize("source,field,meta", DECLARED, ids=_ids(DECLARED))
    def test_entry_carries_a_unit_codes_or_a_description(self, source, field, meta):
        assert meta.get("unit") or meta.get("codes") or meta.get("description"), (
            f"{source}.{field} declares metadata that says nothing - give it a unit, a codes "
            f"map, or a description, or remove the entry"
        )

    @pytest.mark.parametrize("source,field,meta", DECLARED, ids=_ids(DECLARED))
    def test_entry_says_how_it_may_be_aggregated(self, source, field, meta):
        # Not derivable from the value, and the failure it prevents is invisible: a mean
        # of a cumulative counter is a number, drawn on a chart, that means nothing.
        assert meta.get("kind") in FIELD_KINDS, (
            f"{source}.{field} declares kind {meta.get('kind')!r}; it must be one of {sorted(FIELD_KINDS)}"
        )

    def test_the_declared_surface_has_not_silently_shrunk(self):
        # A ratchet, not a target. Deleting entries to make the checks above pass is the
        # one way to satisfy them while making the answer worse, and it would otherwise
        # leave no trace.
        assert len(DECLARED) >= 65, f"only {len(DECLARED)} field metadata entries declared, down from 65"


class TestDescriptionsEarnTheirBytes:
    """A description is loaded on every detailed call, so one that restates the field
    name is worse than none: it costs context and conveys nothing."""

    DESCRIBED = [(s, f, m) for s, f, m in DECLARED if m.get("description")]

    @pytest.mark.parametrize("source,field,meta", DESCRIBED, ids=_ids(DESCRIBED))
    def test_description_says_more_than_the_field_name(self, source, field, meta):
        words = set(re.findall(r"[a-z0-9]+", meta["description"].lower()))
        from_name = set(re.findall(r"[a-z0-9]+", field.lower()))
        # Splitting a camelCase or snake_case key into its own words first, so
        # "doorsensorStateValue" cannot be "described" as "door sensor state value".
        from_name |= set(re.findall(r"[a-z0-9]+", re.sub(r"(?<!^)(?=[A-Z])", " ", field).lower()))
        assert words - from_name, (
            f"{source}.{field}'s description only restates its name; say what the name cannot, or drop the description"
        )

    @pytest.mark.parametrize("source,field,meta", DESCRIBED, ids=_ids(DESCRIBED))
    def test_description_is_a_sentence(self, source, field, meta):
        # One voice across the advertised surface: every description a model reads is a
        # capitalised sentence ending in a full stop, so the generated reference and the
        # tool payload do not mix styles.
        description = meta["description"]
        assert description[0].isupper(), f"{source}.{field}'s description should start with a capital"
        assert description.endswith("."), f"{source}.{field}'s description should end with a full stop"


class TestHueClassTableAgrees:
    """Hue is the exception the one-way rule was written for, and it need not be.

    Its field keys are the operator's device names, so they can never be tabulated - but
    UNITS.md's Hue table is written by *device class*, and so is
    ``HUE_DEVICE_CLASSES``. Keying the check on the class rather than the field name is
    what lets the one source the drift test could not cover be covered after all.
    """

    HUE_SECTION = SECTIONS.get("hue", [])
    CLASSES = sorted(HUE_DEVICE_CLASSES.items())

    @pytest.mark.parametrize("device_class,declared", CLASSES, ids=[c for c, _ in CLASSES])
    def test_each_class_names_a_row_that_exists(self, device_class, declared):
        rows = {cells[0] for cells in _rows(self.HUE_SECTION)}
        assert declared["documented_as"] in rows, (
            f"{device_class} says it is documented as {declared['documented_as']!r}, which is not a "
            f"row in UNITS.md's Hue table"
        )

    @pytest.mark.parametrize("device_class,declared", CLASSES, ids=[c for c, _ in CLASSES])
    def test_a_declared_unit_appears_in_that_row(self, device_class, declared):
        if not declared.get("unit"):
            # A flag declares no unit on purpose; UNITS.md says "boolean (0/1)", which is a
            # representation rather than a unit, so there is nothing to agree about.
            pytest.skip("no unit declared")
        cells = {cells[0]: cells[1] for cells in _rows(self.HUE_SECTION) if len(cells) > 1}
        cell = cells.get(declared["documented_as"], "")
        assert declared["unit"] in cell, (
            f"{device_class} declares unit {declared['unit']!r}, absent from its UNITS.md row "
            f"{declared['documented_as']!r} ({cell!r})"
        )

    def test_every_temperature_unit_is_documented(
        self,
    ):
        # The one class whose unit is an operator setting, so all three possible values
        # have to appear in the row rather than just the default.
        cells = {cells[0]: cells[1] for cells in _rows(self.HUE_SECTION) if len(cells) > 1}
        cell = cells.get("Temperature sensors", "")
        for unit in [HUE_DEFAULT_TEMPERATURE_UNIT, *HUE_TEMPERATURE_UNITS.values()]:
            assert unit in cell, f"temperature unit {unit!r} is absent from UNITS.md's row ({cell!r})"

    def test_every_declared_kind_is_valid(
        self,
    ):
        for device_class, declared in HUE_DEVICE_CLASSES.items():
            assert declared["kind"] in FIELD_KINDS, f"{device_class} declares kind {declared['kind']!r}"


class TestUnitsDocumentationAgrees:
    """UNITS.md is what a human reads and the metadata is what the model reads. They are
    written for different readers, so they cannot be generated from one another - but
    they must not disagree about a fact."""

    @pytest.mark.parametrize("source", DECLARING_SOURCES)
    def test_every_declaring_source_has_a_units_section(self, source):
        assert source in SECTIONS, f"{source} declares field metadata but UNITS.md has no `{source}` section"

    @pytest.mark.parametrize("source,field,meta", DECLARED, ids=_ids(DECLARED))
    def test_declared_field_is_documented(self, source, field, meta):
        documented = _unit_cells(SECTIONS.get(source, []))
        assert field in documented, f"{source}.{field} is declared in MCP_FIELD_METADATA but absent from UNITS.md"

    @pytest.mark.parametrize("source,field,meta", DECLARED, ids=_ids(DECLARED))
    def test_declared_unit_appears_in_the_documented_unit_cell(self, source, field, meta):
        unit = meta.get("unit")
        if not unit:
            # No unit declared is not a disagreement: UNITS.md says "numeric status code"
            # or "bool" for exactly these fields, which is prose, not a unit.
            pytest.skip("no unit declared")
        cells = _unit_cells(SECTIONS.get(source, [])).get(field, [])
        assert any(unit in cell for cell in cells), (
            f"{source}.{field} declares unit {unit!r}, which appears in none of its UNITS.md unit cells {cells}"
        )

    CODED = [(s, f, m) for s, f, m in DECLARED if m.get("codes")]

    @pytest.mark.parametrize("source,field,meta", CODED, ids=_ids(CODED))
    def test_every_declared_code_is_documented_with_the_same_label(self, source, field, meta):
        documented = _code_table(SECTIONS.get(source, []), field)
        assert documented, f"{source}.{field} declares coded values but UNITS.md documents no `{field}` codes table"
        mismatched = {
            code: (label, documented.get(code))
            for code, label in meta["codes"].items()
            if documented.get(code) != label
        }
        assert not mismatched, (
            f"{source}.{field}: UNITS.md and MCP_FIELD_METADATA disagree about these codes "
            f"(declared, documented): {mismatched}"
        )


class TestWhatTheExampleShips:
    """The other direction from the checks above: those ask whether a declared field is
    documented, and this asks whether a *shipped* field is declared. A field added to the
    example settings without metadata reaches a new install's InfluxDB with no unit anywhere,
    and nothing else notices."""

    @staticmethod
    def _example_settings():
        """Return the shipped example collector settings, which hold every source's fields.

        Returns:
            dict: the parsed document
        """
        import yaml

        with open(UNITS_MD.parent / "example_collectors.yaml", encoding="utf-8") as handle:
            return yaml.safe_load(handle)

    @classmethod
    def _example_fields(cls, source):
        """Return the fields the shipped example collects for one source.

        Args:
            source (str): the settings section to read

        Returns:
            list: the field names
        """
        return list((cls._example_settings().get(source) or {}).get("fields") or [])

    @classmethod
    def _sections_with_fields(cls):
        """Return every settings section the example gives a fields list.

        Found rather than listed, so a source added to the example is covered without
        anybody remembering to add it here.

        Returns:
            list: section names, sorted
        """
        settings = cls._example_settings()
        return sorted(
            name
            for name, block in settings.items()
            if isinstance(block, dict) and isinstance(block.get("fields"), list)
        )

    def test_the_search_finds_more_than_one_section(self):
        """A guard that searched nothing would look exactly like a clean tree - and the
        first version of this checked only openmeteo, which is the same hole one section
        wide.

        Two, not the five the example ships today. The claim being made is that discovery is
        not one section wide; asserting the current count would additionally assert a fact
        about the example file that is none of this test's business, and would fail on a
        legitimate edit that dropped a source from it.
        """
        found = self._sections_with_fields()
        assert len(found) >= 2, f"discovery found {found}, which cannot show it is not one section wide"

    def test_every_field_the_example_collects_carries_metadata(self):
        missing = []
        for source in self._sections_with_fields():
            declared = {field for declared_source, field, _meta in DECLARED if declared_source == source}
            missing += [f"{source}.{field}" for field in self._example_fields(source) if field not in declared]
        assert not missing, f"shipped without units or a kind: {missing}"

    def test_the_dew_point_is_collected_by_default(self):
        """The condensation floor the control loops are for. A conservatory held just above
        the dew point does not stream, and a control cannot read a field nobody collects -
        so this is shipped rather than left for each install to discover."""
        assert "dew_point_2m" in self._example_fields("openmeteo")
