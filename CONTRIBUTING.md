# Contributing to johomu

Contributions are welcome. By participating, you're expected to uphold the
[Code of Conduct](CODE_OF_CONDUCT.md).

## Before you start

`johomu` collects data from various smart home / energy monitoring devices and APIs and
writes it to InfluxDB using the [line protocol](https://docs.influxdata.com/influxdb/v1/write_protocols/line_protocol_tutorial/),
for visualisation in Grafana. Each data source is a small, mostly-independent Python class; the
practical mental model for finding your way around is a parent/child class hierarchy with one
module per source.

The `architecture/` directory is the deep implementation reference, one file per area. This file
(`CONTRIBUTING.md`) covers the practical day-to-day: project layout, the checklist for adding a new
source, testing, and submitting changes. `AGENTS.md` is the shared instruction file that briefs
both Claude Code and GitHub Copilot, and carries the same rules in condensed form. If something
isn't covered here, look in `architecture/`.

## Project layout

```
.
├── johomu/                 # the package
│   ├── __init__.py         # re-exports the public factory/settings functions and all source classes
│   ├── cli.py              # entry point - CLI parsing, worker loop and reloadable pool, retry/backoff
│   ├── __main__.py         # `python -m johomu`, the same as the `johomu` command
│   ├── general.py          # load_settings(), validate_settings(), get_class() (factory), configure_logging()
│   ├── exceptions.py       # ConfigError (fatal) / SourceConnectionError (retryable) / ToolParamError
│   ├── process.py          # run_command() - the only place this project starts a process
│   ├── controls.py         # control documents: where they live, reading/writing, structural validation
│   ├── rules.py            # the control rule language: tokenise(), parse_rule(), Rule.evaluate()
│   ├── supervision.py      # the parent side: starts one child per control, watchdog, backoff, safe state
│   ├── control_process.py  # the child side: one control's cycle - gather, decide, command, fail safe
│   ├── controller.py       # the PID itself, on simple-pid, and the checks that keep it out of nan
│   ├── gating.py           # whether a control may act this cycle (enabled, acting.period, acting.when), DeviceGuard
│   ├── schedule.py         # the active period in the control's own zone, across daylight saving
│   ├── staging.py          # the stage ladder and time-proportioning between adjacent rungs
│   ├── transitions.py      # when each device last moved and what the loop had learned, so
│   │                       # min_transition_seconds and the PID integral survive a restart
│   ├── inputs.py           # reading a control's inputs: InfluxDB first, live fetch past max_age
│   ├── control_record.py   # each control's PID history, one point per cycle, and how readers see it
│   ├── plant_model.py      # the model of a control's plant: fitted from its history, stepped by a planner
│   ├── planner.py          # planning a control's output ahead from the model, its limits and a cost
│   ├── lookahead.py        # the steps a planner plans over: stored forecasts, the clock, fallbacks, the gate
│   ├── lookup.py           # a field's value at a moment: a fresh reading, else the freshest forecast covering it
│   ├── credentials.py      # systemd-creds substitution into loaded settings
│   ├── credential_cli.py   # johomu-set-credential
│   ├── settings_split.py   # which settings are fixed and which are collector settings, and the two files
│   ├── migrate_settings.py # splitting an install's old single settings file, run once by postinst
│   ├── locations.py        # where the settings and state are run by hand, and running as their owner when root
│   ├── influx.py           # DataHandler base class - owns send_data() (line protocol, handed to the writer)
│   ├── writer.py           # the disk spool and the thread that posts it - the only thing that writes to InfluxDB
│   ├── logs.py             # each process's recent log in the state directory, and reading it back for MCP
│   ├── mcpserver.py        # MCP server lifecycle, OAuth state, bind address
│   ├── mcp_*.py            # the MCP surface: common registrars, read, write, resources, prompts, dashboards, controls, collector settings
│   ├── mqtt.py             # MqttDataHandler - MQTT transport for interrupt-driven sources
│   ├── philipshue.py       # Hue
│   ├── myenergi.py         # MyEnergi (shared auth) + Zappi / Eddi / Harvi
│   ├── nuki.py             # Nuki
│   ├── carbonintensity.py  # CarbonIntensity
│   ├── openmeteo.py        # OpenMeteo
│   ├── octopus.py          # Octopus
│   └── speedtest.py        # Speedtest
├── tests/                  # pytest suite, mirrors johomu/ one-to-one
│   └── conftest.py         # shared fixtures (e.g. sample_settings)
├── packaging/              # .deb + systemd packaging (see architecture/packaging.md)
├── architecture/           # deep implementation reference, one file per area
├── example_settings.yaml   # template settings file - copy to settings.yaml to run
└── UNITS.md                # field-by-field reference of what each source collects and its units
```

Every subclass inherits `DataHandler` (`johomu/influx.py`) and implements `get_data()`, which
populates `self.data` (dict) and `self.influx_header` (InfluxDB measurement/tag string);
`send_data()` in the base class takes it from there - formatting, escaping, timestamping, and
POSTing to InfluxDB are all handled once, in one place.

## Conventions

- Line length is 120 characters (enforced by `ruff`).
- Security findings (ruff's `S` rules) are fixed, or marked on the line with the reason it is
  safe: `# noqa: S608 - every value quoted above`. A marker without a reason is not accepted.
- Docstrings are Google style, with a type in each `Args:` and `Returns:` entry, because this
  code carries no annotations. The convention and its exemptions live in `pyproject.toml`, and
  `ruff` and `pydoclint` enforce them. The Sphinx `:param:`/`:rtype:` form is rejected.
- Raise `SourceConnectionError` for a transient problem talking to a source's API (network error,
  bad auth, bad response) - the worker loop retries these with backoff. Raise `ConfigError` for a
  fatal, non-retryable problem (missing/invalid settings, unknown source) - these stop that
  source's worker without retrying, and exit 1 where it was the only worker running.
  Don't call `sys.exit()` directly from library code (`johomu/`) - only `johomu/cli.py` itself
  should ever call `sys.exit()`.
- Mock `load_settings`, HTTP calls, and file I/O in tests so they run without real config or
  network access - see "Testing conventions" below.

## Testing conventions

Unit tests mock the settings loader and HTTP calls rather than hitting a real device/API. A
minimal example, from `tests/test_octopus.py`:

```python
from unittest.mock import patch
from johomu.octopus import Octopus


def test_get_data_sets_timestamp_from_interval_start(sample_settings):
    with patch("johomu.influx.load_settings") as mock_load_settings:
        mock_load_settings.return_value = sample_settings
        handler = Octopus(source="octopus")
        with patch.object(handler.session, "get", side_effect=_mock_get([consumption_response])):
            handler.get_data()
            assert handler.timestamp == 1783328400
```

Shared fixtures (e.g. `sample_settings`, a minimal valid settings dict) live in
`tests/conftest.py` - reuse them rather than building settings dicts from scratch in each test
file. No real configuration or network access is required to run the suite; the same tests run
in CI on every push and pull request.

## Checklist when adding a new data source

This is the canonical checklist. Every step is a convention something already depends on, so work
through it rather than inferring the shape from an existing source.

### The collector

1. **`johomu/newsource.py`** - a class inheriting `DataHandler`, implementing `get_data()`, which
   populates `self.data` and `self.influx_header`. If it is a new device from a manufacturer that
   already has a module (another MyEnergi device, say), add a subclass to the existing file instead of
   a new one. For an MQTT-based source inherit `MqttDataHandler` instead, and add the source's name to
   `MQTT_SOURCES` in `johomu/general.py` so `--check-config` validates the shared `mqtt:` block for
   it.
2. **`johomu/general.py`** - register the class in `get_class()`'s factory map. Only collectable
   sources belong there: an abstract parent that is registered will validate, construct, and then die
   with `AttributeError` on every cycle.
3. **`johomu/__init__.py`** - add the import and re-export.
4. **`johomu/settings_split.py`** - list the source's collector settings in `_COLLECTOR_KEYS`.
   Anything left out is fixed, so a credential, a host or URL it is sent to, or a switch that lets
   the service change something stays out of the list.
5. **`example_collectors.yaml`** and **`example_settings.yaml`** - add the section, commented out,
   showing the required and optional keys: its collector settings in the first, anything fixed in
   the second. `tests/test_settings_split.py` fails on a key in the wrong example, and on a collector
   setting the example does not mention. Any credential field also needs an entry in
   `CREDENTIAL_FIELDS` and `PLACEHOLDER_VALUES` (`johomu/credentials.py`); that alone makes
   `johomu-set-credential <name>` work, because the machinery is fully table-driven.
6. **`tests/test_newsource.py`** - unit tests using mocks, no real config or network, reusing the
   fixtures in `tests/conftest.py`.

### MCP metadata

Needed for the read tools, the resources and `suggest_dashboard_panels`, which all derive from it.

7. **`MCP_FIELD_METADATA`** on the class, from the UNITS.md entry: `unit` where the field has one,
   `codes` for any numeric-coded field, a `kind` on **every** entry (`gauge`, `interval`, `counter`
   or `state` - `interval` for a quantity accumulated over its reporting period, which is summed
   rather than averaged),
   and a `description` **only** where the name, unit and coded values do not already say what the
   field is. Add the UNITS.md row in the same change: `tests/test_field_metadata.py` fails on an entry
   with no kind, one saying nothing at all, a description whose every word comes from the field key,
   or a unit or code that disagrees with UNITS.md.
8. **`MCP_DESCRIPTION`** - one line on what the source reports, surfaced by `list_sources`, the
   documentation tool and the per-source resources.
7a. **Only if the source's field keys are not knowable in advance** - because they are the operator's
   own device names, say - override `mcp_field_metadata()` instead of declaring a static table, and
   have the collector record whatever the keys mean as it collects. Hue is the worked example: it
   writes each device's class to a companion measurement and reads it back. Two rules for such an
   override: read InfluxDB, never the device (every schema tool touches InfluxDB and nothing else,
   and a device read answers differently between calls); and never raise, since metadata is an
   annotation and must degrade rather than fail the call.
9. **`MCP_MEASUREMENT` and `MCP_TAG_FILTERS`** - only if the InfluxDB measurement is not the source's
   own name, or it shares a measurement with others.
10. **`MCP_INSTANCE_TAG`** - only if several *producers* write to one measurement and a tag tells them
   apart (Speedtest's collecting `host`). That makes the read tools enumerate it, accept `instance`,
   and report per producer instead of merging. Leave it `None` otherwise, which keeps the flat payload
   shape. A source setting it should also override `heartbeat_tags()`, or its `collector_status` points
   are attributable to no single writer and overwrite each other.
11. **`MCP_LIVE_STATE`** - leave at its `True` default unless `get_data()` is expensive or pointless to
    call live (a full Speedtest run, or Octopus's ~24 h delayed data). Set `False` and current-state
    reads the latest InfluxDB point instead. Where such a source stamps its fields at times of their
    own, raise `MCP_LATEST_POINTS` so that a field missing from the newest point is still found.
12. **`settings_problems()`** - only if the section has a key only this source understands, such as
    a choice from a fixed list. `validate_settings()` calls it, so `--check-config` refuses a value
    the collector would otherwise misread at its first collection.
13. **Forecasts**, only if the far end publishes one: set `FORECAST_MAX_LEAD_HOURS` and
    `FORECAST_HEADER` (a measurement of its own, never the live one), implement
    `forecast_fields_for()` and `get_forecast()`, and give a forecast base name that is not a live
    field its unit in `FORECAST_UNITS`. Where a live field is forecast under another name, say so in
    `FORECAST_OF`, or a control's plan cannot read that field ahead and takes its fallback instead.
    `forecast_hours` validation, collection, writing and the
    read-only `<source>_forecast` MCP source then follow from the class. See
    `architecture/collectors.md`, "Forecasts".
14. **`GRAFANA_UNITS`** (`johomu/mcp_dashboards.py`) - map the unit to a real Grafana identifier,
    read out of a running Grafana rather than guessed. Where Grafana has none, use its custom-suffix
    form (`suffix:W/m²`) rather than leaving the panel unitless: an unrecognised id is *not* dropped,
    it renders as a literal suffix, so a typo appears on the axis rather than vanishing. Prefer
    `suffix:` to a bare string, since a bare one would silently adopt Grafana's own formatter -
    possibly one that rescales - if an identifier of that name were ever added. A test fails if a
    unit is neither mapped nor listed as having no honest label.

### Write support

Only if the source can be *controlled* or *actioned* and its vendor API has a documented write path.
Most sources are read-only and skip this.

15. Set **`MCP_WRITABLE = True`** and implement the vendor write logic as methods on the class, keeping
    the name-to-id, parameter and capability mapping there (see `Hue.mcp_set_device_state` or
    `Speedtest.mcp_trigger_run`).
16. Add a per-source registrar to **`_WRITE_TOOL_REGISTRARS`** in `johomu/mcp_write.py`. A
    write-enabled source with no registrar is logged and skipped, not silently controllable.
17. Every tool needs a **`title=`** distinct from its own name and an **`annotations=ToolAnnotations(...)`**
    with `read_only_hint` set explicitly, plus `destructive_hint` when `read_only_hint=False`. A
    client's auto-permission logic and a registry review read these fields, never the description.
18. Add **`<source>.mcp_read_write`** (bool, default false) to `example_settings.yaml`. The tools
    appear once the operator opts in.

### The debconf install flow

Mechanical, not a judgment call: every rule below is an existing tested convention.

19. Add the source's name to the `sources-to-configure` multiselect `Choices` in
    `packaging/deb/johomu.templates`, **appending at the end**. The question-visibility
    scenario in `test-packaging.sh` selects sources by position number, so inserting mid-list silently
    retargets those tests.
20. Credential, identity and connection fields get conditional questions (templates plus a
    `case "$SOURCES"` block in `packaging/deb/config`), all at priority `high`. Debconf's default
    threshold is `high`, so anything lower is silently skipped on a normal install. Tuning fields
    (`interval`, `db`, `timeout`, `fields` lists) are **never** prompted for.
21. Secrets are `Type: password` templates. `postinst` migrates them via
    `johomu-set-credential` and clears the stored answer with `db_set ""` immediately after
    `db_get` - never `db_unregister`, which deletes the seen flag and causes blank re-prompts on every
    upgrade. Add every credential-bearing answer to the final unconditional sweep loop too.
22. A *shared* infrastructure block (like `mqtt:`) is asked once, gated on any source needing it being
    selected - not per source, and not unconditionally, which is InfluxDB's special status only. A
    credential already in systemd-creds satisfies a blank secret prompt on reconfigure, and non-secret
    fields provided alongside a blank secret are still applied.
23. If the source introduces a **new settings section**, `postinst` must `--ensure-section` it before
    writing fields or enabling the source. `settings.yaml` is written once at install time and never
    rewritten by an upgrade, so a section added by a later release simply does not exist on existing
    installs: `--set-field` fails, `--enable-source` then writes the source into `sources:` with no
    block behind it, and `load_settings()` raises a fatal `ConfigError` that stops the **whole
    service**.
24. Auto-enable with `--enable-source` only when every required field actually resolved and
    `INFLUX_OK=1`. "Was it ticked" is not enough; otherwise print a specific "not fully configured"
    warning and leave it opt-in.
25. Extend `packaging/deb/test-packaging.sh`: seed the new source's answers in the seeded-install
    scenario (asserting fields land in `settings.yaml`, credentials in the credstore, and the
    plaintext secret is absent from both `settings.yaml` and debconf's own database), and extend the
    question-visibility scenario.

### Documentation

26. Update **README.md** (a short section on the source and any setup steps such as getting an API
    key) and **UNITS.md** (the fields it collects and their units).
27. Update **AGENTS.md** and the relevant file under
    **`architecture/`**. `AGENTS.md` is the only instruction file to update: `CLAUDE.md` and
    `.github/copilot-instructions.md` are pointers to it and carry no rules of their own.

If you are only adding a field or fixing a bug in an *existing* source, steps 2, 3 and 19-25 do not
apply, but the rest still do wherever relevant.

## Checklist when adding a module under `johomu/`

Most new functionality belongs in the module that already owns that area; a new file is for a
genuinely new one. When it is, do all of these in the same change:

1. Give it the licence header block (`__author__`, `__copyright__`, `__license__`) above the first
   import, and a module docstring saying what it owns.
2. Add `tests/test_<module>.py`. The suite mirrors `johomu/` one-to-one, so a missing test module
   is visible at a glance.
3. Export from `johomu/__init__.py` only what callers outside the package use. Anything internal
   stays reachable by its module path, and private helpers keep a leading underscore.
4. Add it to the layout tree above.
5. Add a routing row to **AGENTS.md** pointing at the architecture file that carries its detail,
   and put the detail there rather than in `AGENTS.md` itself. Every path the router names must
   exist, and every file in `architecture/` must be reachable from it.
6. Where the module establishes an invariant that can be checked mechanically, write the test that
   fails CI and name it in AGENTS.md's guarded list rather than describing the invariant in prose.
7. Update **README.md** only if the module changes something a user does.

## Local development

Where a dependency publishes no wheel for your platform, uv builds it from source. If that build
fails for want of Rust or OpenSSL, install them first (on macOS: `brew install rust openssl@3`).

```bash
# Setup (creates .venv, installs the locked runtime + dev deps, editable-installs the package
# itself so __version__ resolves to something other than "0.0.0-dev")
uv sync

# After changing a dependency range or the version in pyproject.toml - commit uv.lock with it
uv lock

# Run the app
.venv/bin/johomu --source hue --print   # print parsed data instead of sending it
.venv/bin/johomu --check-config          # validate both settings files and the controls, and exit

# Tests
.venv/bin/pytest -v
.venv/bin/pytest -v -n auto                                    # across every core, as CI runs it
.venv/bin/pytest -v tests/test_hue.py::TestClass::test_name   # single test

# Lint / format / type-check
.venv/bin/ruff check .
.venv/bin/ruff format .
.venv/bin/pydoclint johomu scripts packaging
.venv/bin/pyright
```

## Submitting your change

CI (`.github/workflows/premerge.yaml`) runs on every push and pull request, and must pass before
merging:

- `pytest` (with coverage), matrixed across Python 3.11-3.14.
- `ruff check` and `ruff format --check` - the rules and limits in `pyproject.toml`'s
  `[tool.ruff]`, and formatting.
- `pydoclint` - docstrings agree with their signatures.
- `pyright` - type checking, configured in `pyproject.toml`'s `[tool.pyright]`.  A finding is
  fixed, or suppressed on its line as `# pyright: ignore[ruleName] - <why it is safe>`;
  `tests/test_repo_hygiene.py` fails a suppression with no rule or no reason.

Run them all locally before pushing (see "Local development" above) to avoid CI failures.

### Shared workflows

Workflows from `L337-org/github-workflows` are named at its major-version tag; every other action
is pinned by full commit SHA, which the pin check enforces.

### The chaos run

`.github/workflows/chaos.yaml` drives several real control processes against stub endpoints under
randomly injected faults - controls killed and stalled, the bridge and the database going away -
and checks at the end that no device was left energised by a dead control, that nothing leaked and
that the supervisor never stalled. The same job runs the writer under load: several threads
submitting data and heartbeats while InfluxDB fails and recovers at random, checking that every
point arrives, no heartbeat is posted late, the backlog drains in batches and the writer's thread
never dies (`tests/chaos/test_writer_stress.py`). It runs at two lengths:

- **On every pull request, 300 ticks and 20 seconds of writer stress**, a minute or two. It is not a
  required check, but a failure is a real finding rather than noise: read it before merging.
- **Nightly on `main`, 3000 ticks and fifteen minutes of writer stress**, about half an hour,
  because some interactions only turn up in a long run.  A failed nightly run is posted to Slack
  (below).

Every run prints its seed as `chaos seed: <n>`, whether it passed or failed. To repeat a run, use the
same seed and tick count:

```bash
CHAOS_SEED=<n> CHAOS_TICKS=300 WRITER_STRESS_SECONDS=20 .venv/bin/pytest -m chaos -s
```

The writer stress run prints its own seed as `writer stress seed: <n>`.

or run the workflow by hand from the Actions tab, giving it the seed. Once a failure is understood,
add its seed to `SEEDS_THAT_FAILED` in `tests/harness/chaos.py`, which runs it with the ordinary suite
from then on.

The nightly run also simulates the planned controls' nights in `tests/test_closed_loop.py` at six
hours, long enough for a learned bias to settle and a tariff's whole night to show; the ordinary
suite runs them shorter to stay quick. To run the long ones locally:

```bash
CLOSED_LOOP_HOURS=6 .venv/bin/pytest tests/test_closed_loop.py -n auto
```

To explain a real night rather than a simulated one, `scripts/replay-planned-control.py` replays a
planned control's estimator and plans from its recorded cycles, and runs what-if nights against a
room that differs from the model. Its docstring lists how it differs from the running control.

### Slack notifications

A failed run is otherwise one red entry in a list nobody opens, so a failure started by a
schedule, a push to `main`, a release or a pull request is posted to Slack by
`.github/workflows/report-failures.yaml`, through the shared reporter from
`L337-org/github-workflows`, whose README says what it posts and when.  Pull requests are
announced by `.github/workflows/announce-pull-requests.yaml`, through the shared announcer from
the same repository, whose README says which ones it posts.

Both post to the channel in their `channel:` input using the `SLACK_BOT_TOKEN` secret, which
must also be a Dependabot secret or Dependabot's pull requests are not announced.

To add a workflow that runs on a schedule, a push, a release or a pull request:

1. Give it a `name:`, and give every job a `timeout-minutes:`, except a job that calls a shared
   reusable workflow, which cannot take one: that workflow's own jobs carry it.
2. Add its `name:` to the `workflows:` list in `report-failures.yaml`, exactly as written, since
   GitHub matches on it.  The repository hygiene check in `premerge.yaml` fails on such a
   workflow missing from the list, and on a listed name no workflow has, so a rename that leaves
   the list behind fails too.

A run started by hand, or a review asked for by comment, is not posted, because whoever started
it is watching.

Per repo convention, update `README.md`, the relevant file under `architecture/` and `AGENTS.md`
alongside any behaviour change, before committing - see the "Checklist when adding a new data
source" above for the common case, but the same applies to any change to CLI flags, settings
keys, or exit-code/retry behaviour.

Keep PRs focused - one logical change per PR is easier to review than a bundle of unrelated
fixes. For anything beyond a small, self-contained fix, consider opening an issue first (see
"Reporting issues" below) so the approach can be discussed before you invest time in an
implementation.

## Reporting issues

Bug reports and feature requests have templates that you can choose when you
[create an issue](https://github.com/L337-org/johomu/issues/new/choose). Please select
the correct issue type and follow the template. For security issues, see
[SECURITY.md](SECURITY.md) instead of filing a public issue.
