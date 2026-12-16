# AGENTS.md

The shared instruction file for this repository. Every assistant reads this one; `CLAUDE.md` and
`.github/copilot-instructions.md` are pointers to it.

**johomu** collects metrics from smart home and energy devices and writes them to InfluxDB
using the line protocol, and optionally exposes that data, and control of the devices that support
it, to an AI client over MCP. Both InfluxDB v1 (user/password) and v2 (token/org/bucket) are
supported.

## Review priorities

In order. The first two are where real defects in this codebase have come from.

1. **Emitted-data changes.** A measurement, tag key or field key is an interface nothing type-checks.
   A rename silently breaks Grafana panels and stored queries.
2. **Silent-failure invariants**, listed below. Each one has already caused a defect that logged
   nothing useful or nothing at all.
3. Correctness, then error handling, then tests, then documentation.

## Read these before changing the matching area

Each file carries constraints whose violation breaks the product silently. These are not optional
background.

| Before changing | Read |
|---|---|
| `johomu/mcp*.py`, `johomu/mcpserver.py` | [architecture/mcp-server.md](architecture/mcp-server.md) |
| any collector under `johomu/` (not the MCP modules) | [architecture/collectors.md](architecture/collectors.md) |
| writing to InfluxDB: `johomu/writer.py`, or `DataHandler.send_data()` | [architecture/collectors.md](architecture/collectors.md), "Writing to InfluxDB" |
| reading from InfluxDB, or any query construction | `johomu/influx.py`'s read half, and [architecture/collectors.md](architecture/collectors.md) |
| `johomu/cli.py`, `johomu/__main__.py`, `johomu/general.py`, `johomu/process.py`, `johomu/controls.py`, `johomu/rules.py`, `johomu/logs.py` | [architecture/runtime.md](architecture/runtime.md) |
| the control loop: `johomu/supervision.py`, `control_process.py`, `controller.py`, `gating.py`, `schedule.py`, `staging.py`, `transitions.py`, `inputs.py`, `control_record.py`, `plant_model.py`, `planner.py`, `lookahead.py`, `lookup.py` | [CONTROLS.md](CONTROLS.md) for the document format, [architecture/runtime.md](architecture/runtime.md) for how it runs |
| running an external command from anywhere | `johomu.process.run_command`, and [architecture/runtime.md](architecture/runtime.md) |
| `packaging/`, `johomu/credentials.py`, `johomu/credential_cli.py`, `johomu/settings_split.py`, `johomu/migrate_settings.py`, `johomu/locations.py`, or adding a settings section | [architecture/packaging.md](architecture/packaging.md) |
| adding a data source | the checklist in [CONTRIBUTING.md](CONTRIBUTING.md) |
| adding a module under `johomu/` | the checklist in [CONTRIBUTING.md](CONTRIBUTING.md) |

## Commands

All Python tooling must use the repo-local virtual environment (`.venv`, which `uv sync` creates), not system Python.

```bash
# Setup (uv.lock pins every dependency)
uv sync
uv lock                              # after changing a dependency or the version; commit uv.lock too

# Tests
.venv/bin/pytest -v                  # all tests
.venv/bin/pytest -v -n auto          # all tests, across every core, as CI runs it
.venv/bin/pytest -v tests/test_hue.py::TestClass::test_name  # single test

# Lint / format / type-check
.venv/bin/ruff check .
.venv/bin/ruff format .              # auto-format; CI runs `ruff format --check .`
.venv/bin/pydoclint johomu scripts packaging
.venv/bin/pyright                    # type-check, as [tool.pyright] configures it
```

A security finding (ruff's `S` rules) is fixed, or marked `# noqa: S608 - <why it is safe>`;
a pyright finding is fixed, or marked `# pyright: ignore[ruleName] - <why it is safe>`.
`tests/test_repo_hygiene.py` fails either marker with no reason.

## Architecture

**johomu** collects metrics from smart home / energy devices and writes them to InfluxDB using
the [line protocol](https://docs.influxdata.com/influxdb/v1/write_protocols/line_protocol_tutorial/).
Both InfluxDB v1 (user/password) and v2 (token/org/bucket) are supported.

### Class hierarchy

```
DataHandler      (johomu/influx.py)        - base; owns send_data() -> the process's writer
├── CarbonIntensity(johomu/carbonintensity.py)
├── Hue            (johomu/philipshue.py)
├── OpenMeteo      (johomu/openmeteo.py)
├── Octopus        (johomu/octopus.py)
├── Speedtest      (johomu/speedtest.py)
├── MqttDataHandler(johomu/mqtt.py)      - intermediate parent for MQTT transport
│   └── Nuki       (johomu/nuki.py)
└── MyEnergi       (johomu/myenergi.py)   - intermediate parent for MyEnergi API auth
    ├── Zappi      (johomu/myenergi.py)
    ├── Eddi       (johomu/myenergi.py)
    └── Harvi      (johomu/myenergi.py)
```

Each subclass implements `get_data()`, which populates `self.data` (dict) and `self.influx_header`
(measurement/tag string); `send_data()` in the base takes it from there. `MyEnergi` and `DataHandler`
are abstract and are **not** registered as selectable sources.

Full detail: [architecture/collectors.md](architecture/collectors.md).

### Collector invariants

Break one of these and the failure is silent or data-destroying.

- **A tag value is never normalised**, only escaped - rewriting one changes the series identity of an
  existing install.
- **Nothing that collects or controls posts to InfluxDB itself.** `send_data()` hands the point to
  the process's `InfluxWriter` (`johomu/writer.py`), which spools it to disk, syncs, and returns;
  the writer's own thread posts it. A write path that posts from the caller brings back the outage
  behaviour the writer removed: a collector backing off from its `interval`, a control's next cycle
  starting late. `send_data()` raises only for a point that cannot be written at all.
- **One spool per process, owned by that process alone.** The service is `main`, each control
  process `control-<name>`, and the directory is locked, so a second process on the same state
  directory falls back to memory rather than deleting the first one's segments. Only the writer's
  thread posts, and it never holds the lock while it does.
- **A spooled point's destination is resolved when it is sent**, from the latest settings a handler
  for its source was built with, never pinned when it was queued.
- `worker_key` (the `(source, instance)` tuple) is the worker's identity; `worker_label` is
  display-only and never a key or a tag value.
- **Every Hue bridge URL goes through `Hue._api_base()`**, and hosts through `_url_host()`, which
  brackets a bare IPv6 literal. The bug existed in two copies of one f-string, which is exactly how a
  second copy would reintroduce it.
- **Every Hue error message passes through `Hue._redact()` before being logged *or* raised.** The
  token sits in the URL path and `requests` puts the URL in its exception messages, so without this it
  reaches the journal, the logfile, and any connected MCP client. Hue is the only source needing this.
- **Bridge slot numbers are the binding between a host and its token. Never renumber, never assume
  contiguity.** `enumerate_bridges()` is the single source of which bridges exist;
  `bridge_field_names()` is the only place that knows the numbering, so never build `f"host{n}"`.
- **The severity split is load-bearing:** self-contradictory config is a fatal `ConfigError`; "not
  usable yet" (no host, or a placeholder token) is only a **warning**, because the shipped example is
  exactly that state and raising would stop every collector.
- **Name external values with `!r` in every message.** A lock name comes from MQTT and one containing
  a newline forges a journal line and reaches MCP clients. A *collection* goes through
  `general.render_values()` rather than a bare join - same reason, plus a value that is not a
  string would otherwise raise while reporting the bad input. Joining prose fragments we wrote
  is a different thing and stays a bare join. Guarded, so not a review item.
- **A forecast never goes in a live measurement.** It is stamped at the time it is for, so in the
  live measurement it would be the newest point, and the current-state and data-range reads would
  report it as the present. `FORECAST_HEADER` names a measurement of its own, and
  `tests/integration/test_forecasts_influxdb.py` fails if a forecast reaches the live one.
  **A control's plan is the same**: `control_plan` is its own measurement, never `control`, and
  `tests/test_control_process.py::TestACycleWithAPlan` holds which lines each goes to. **So is a
  side measurement** (`SIDE_MEASUREMENTS`, Octopus's dispatches): its own measurement, and a field
  of one written ahead is read for now at or before now, never as its newest point.
- **A forecast failure is never the source's failure.** `get_forecast()` is separate from
  `get_data()`, which is also the live read for controls and MCP, and `collect_forecast()` logs a
  failure once per outage without backing off or marking the source unhealthy.
- **Changing a measurement, tag set or field key means sweeping `tests/integration/` too.** Those
  tests are deselected by default and `pytest -m integration` without a broker skips cleanly, so a
  green local run proves nothing about them. Grep for the old names, run the suite against a real
  broker and both real InfluxDB servers (1.8 and 2.7; the variables that point at them are in
  `tests/integration/conftest.py`), then mutate the product back and confirm the test fails.

**Guarded, so not review items** - `tests/test_repo_hygiene.py::test_every_named_guard_exists`
keeps these names honest, and each guard's docstring carries the reasoning.

- `tests/test_influx.py::TestDataHandler::test_send_data_appends_explicit_timestamp`, and its two
  siblings for `self.timestamp` and the default
- `tests/test_influx.py::TestDataHandler::test_send_data_escapes_field_keys`
- `tests/test_octopus.py::TestOctopus::test_get_data_sets_timestamp_from_interval_start`
- `tests/test_repo_hygiene.py::test_every_dynamic_tag_value_in_a_header_is_escaped`
- `tests/test_writer.py::TestRefusals::test_a_refusal_is_charged_once_per_attempt_however_many_points_arrive`
  - five locks' points arriving during a refusal must not spend a waiting point's five attempts at once
- `tests/test_writer.py::TestNobodyWaits::test_a_caller_returns_while_influxdb_hangs`
- `tests/test_control_process.py::TestASlowInfluxDBDoesNotDelayTheNextCycle::test_the_cycle_does_not_wait_for_the_write`
- `tests/test_nuki.py::TestPerLockPoints::test_the_shape_discriminator` - `_is_per_device()` keys on
  every value being a mapping
- `tests/test_mqtt.py::TestStreamMqttMessages::test_resubscribes_on_every_connect`
- `tests/test_mqtt.py::TestStreamMqttMessages::test_message_callback_runs_off_the_network_thread`
- `tests/test_speedtest.py::TestSpeedtest::test_get_data_raises_source_connection_error_on_implausible_ping`
  - the ceiling is 5000 ms
- `tests/test_repo_hygiene.py::test_every_collection_interpolated_into_an_error_is_rendered_safely`
  - a collection interpolated into an error goes through `general.render_values()`. Joining
  *prose fragments* we wrote is a different thing and is left alone; see the guard's docstring
- `tests/test_repo_hygiene.py::test_only_the_process_helper_starts_a_process` - every external
  command goes through `johomu.process.run_command`
- `tests/test_repo_hygiene.py::test_no_module_binds_a_top_level_name_twice` - a second definition
  silently replaces the first, and both read correctly in isolation, so review cannot see it
- `tests/test_controls.py::TestControlNames::test_refuses_anything_that_could_choose_a_different_file`
  - a control name becomes a filename and arrives from an MCP client
- `tests/test_controls.py::TestTheStageLadder::test_a_stage_that_forgets_a_device_is_refused`
- `tests/test_inputs.py::TestADisabledSourceIsNeverBuilt::test_no_control_module_builds_a_handler_any_other_way`
  - every handler a control uses comes from `inputs.source_handler`, which refuses a source
  left out of `sources:`
- `tests/test_plant_model.py::TestTheModuleStandsAlone` - the plant model imports nothing from
  the MCP layer, so a control process can step the model a fit produced
- `tests/test_planner.py::TestTheModuleStandsAlone` - nor does the planner, which a control
  process runs every cycle
- `tests/test_lookahead.py::TestTheModuleStandsAlone` - nor does what builds the planner's steps
- `tests/test_logs.py::TestTheModuleStandsAlone` - nor does the recent log, which every control
  process attaches at startup
- `tests/test_general.py::TestNoCredentialReachesALogLine` - urllib3 is held at INFO or above,
  because at DEBUG it logs each request's URL and Hue's carries the application key
- `tests/test_logs.py::TestOnlyOurOwnRecords` - a library's record never reaches the recent log,
  which an MCP client reads: urllib3 logs Hue's token in a request path at DEBUG
- `tests/test_rules.py::TestTheLanguageHasNoWayOut` - a rule cannot reach an attribute, a
  string, an import or any call outside `FUNCTION_ARITY`

### MCP server

Optional, off unless both `mcp.user` and `mcp.password` are set (or forced off by `mcp.disabled:
true`). A Streamable-HTTP server on the `mcp` SDK with built-in OAuth 2.1, in its own daemon thread.
Read-only by default: the read tools, the dashboard tool, resources and prompts. A source becomes
writable only when it is `MCP_WRITABLE` *and* the operator sets `<source>.mcp_read_write: true`. A
disabled capability is not registered at all rather than registered-and-refusing:
`tests/test_mcp_write.py::TestWriteToolRegistration::test_no_write_tools_when_nothing_enabled`.
`update_collector_settings` needs `collectors.mcp_write: true` and can change only what
`collectors.yaml` holds; never return the merged settings from it, since they carry the
credentials. A reload that changes what the server offers rebuilds the server
(`McpServerRunner`), keeping the OAuth provider.

- **Per-source domain knowledge lives on the `DataHandler` subclass** as class attributes
  (`MCP_MEASUREMENT`, `MCP_TAG_FILTERS`, `MCP_INSTANCE_TAG`, `MCP_FIELD_METADATA`, `MCP_DESCRIPTION`,
  `MCP_LIVE_STATE`), never as a parallel schema in the MCP modules.
- **A source whose field keys are per-install describes them through `mcp_field_metadata()`**, the
  hook the read layer calls instead of reading `MCP_FIELD_METADATA` directly. Hue is the only one:
  its keys are the operator's device names, so the collector records each device's class to the
  `hue_devices` measurement and the hook reads it back. An override must be best-effort and never
  raise - metadata is an annotation, and a field with none is a smaller failure than a schema call
  that errors. Read [architecture/mcp-server.md](architecture/mcp-server.md) before changing it.
- **Register every tool through `register_tool()`** (`johomu/mcp_common.py`) and every resource
  through `_register_resource()` (`johomu/mcp_resources.py`), never `@server.tool()`/
  `@server.resource()` directly. Both re-raise a `JohomuError` as the SDK's
  `ToolError`/`ResourceError`; without that the SDK treats it as a crash and the caller is told only
  `Error executing tool <name>` or `Error reading resource <uri>`. `register_tool()` additionally
  dedents the docstring - 3.13+ strips indentation at compile time and 3.11-3.12 do not, so a direct
  registration advertises ~1.2 KB of leading whitespace on the older half of the supported range.
  `_register_resource()` does not dedent, because every resource passes `description=` explicitly;
  a resource that ever relies on its docstring instead needs the same `cleandoc` treatment.
- **Never widen the catch to `Exception`** - a real bug must stay a crash, logged with its traceback
  and its text withheld. A bug the code catches itself, such as a value it relies on being None,
  raises `InternalError` (`johomu/exceptions.py`), which is deliberately not a `JohomuError`.
  The translation catches `JohomuError` rather than a list of subclasses precisely so that
  inheriting is enough: when it was a list, `ConfigError` was missing from it and every
  unconfigured-device failure reached the model saying nothing. Inheritance is swept for by
  `tests/test_mcp_common.py::TestEveryDeliberateFailureIsTranslated::test_every_project_exception_is_a_johomu_error`;
  the widening is not, so that half is yours to check.
- **A new tool or resource needs a test for what it says when it fails**, not only for what it
  returns when it works. `tests/test_mcp_surface.py` fails any registration that bypasses the
  registrars, because a bypass returns the right payload and passes every behaviour test.
- **The controls' PID history is readable and is not a source.** `readable_sources()` adds
  `controls` to `configured_sources()` for the read tools only, and `_construct()` builds its
  `ControlRecord`; it is not in `_source_classes()`, so nothing can collect it. Its `control`
  measurement and field keys are emitted data like any other. **Forecasts are read the same way**,
  through `<source>_forecast` and a `ForecastRecord`, offered only where `forecast_hours`, or a
  source's switch for values it publishes ahead (Octopus's `rates_ahead`), is set, and refused by
  the current-state read (`MCP_FORECAST`), whose newest point would be in the future.
  **So are the controls' plans**, through `controls_plan` and a `PlanRecord`, offered with the history.
  **And side measurements**, through `<source>_<key>` and a `SideRecord`, offered where switched on.
- **`read_logs` reads files, not the journal.** Each long-running process keeps its own recent log
  under `<state directory>/logs/`, named as its spool is, because the service user cannot read the
  journal or the packaged rsyslog file. It keeps this project's own records only, never a
  library's, because urllib3 logs Hue's token in a request path at DEBUG. Every line it returns
  goes through `render_external()`.
- **Grafana vocabulary stays in `johomu/mcp_dashboards.py`.** `mcp_read` does not import it, so the
  leak is structurally impossible rather than merely avoided.
- **The injection defence is split, and the split is the thing to get right.** Query construction
  is in `johomu/influx.py`: measurement and tags come from the static schema, a field must match
  a live-discovered key, and every identifier is charset-validated and quoted. What a tool
  *accepts* stays here: `parse_time_bound` re-emits times as RFC3339, aggregations come from a
  fixed map, and `group_by` is `fullmatch`ed against a duration pattern. That last one is the
  only accepted value interpolated into a query as written rather than rebuilt, so it is checked
  whole: `match()` accepts a prefix, and `$` matches before a trailing newline, so anchors alone
  do not make it a whole-string test. Never add a query path that bypasses either half. Construction moved out of
  `mcp_read` so a control process can read from InfluxDB without importing the MCP SDK.
- **The advertised surface is held to the AI-consumer standard** in full by
  `tests/test_mcp_surface.py` - descriptions, titles, siblings, dangling references, byte budget.
  Read it, not this file, before changing a description: all of it fails CI on its own.

Full detail: [architecture/mcp-server.md](architecture/mcp-server.md).

### Entry point and settings

`johomu/cli.py` expands requested sources into `(source, instance)` work units via
`expand_sources()` and runs one worker per unit - single-source mode on the main thread, otherwise one
daemon thread each with a startup stagger. `SourceConnectionError` is retried with exponential backoff
(5 s base, 300 s max); `ConfigError` is never retried.

- **`expand_sources()` serves `--source`, the supervisor and `--dump` alike**, so they cannot disagree
  about what runs. All restart and stall bookkeeping is keyed by work unit, not source name.
- **Changed collector settings are applied without a restart** by `WorkerPool.reload()`: only the
  workers whose settings changed are rebuilt, and a rebuilt worker keeps its schedule. A worker
  waits on its `WorkerControl`, never `time.sleep`, or a change would wait out its interval.
- **Configuration faults are caught at validation, not at first collection.** A non-mapping source
  section and an uncollectable source name are both terminal errors from validation.
- **`--check-config` prints OK only if validation passes *and* something is actually requested.** "OK"
  must not mean "nothing will happen".
- **Diagnostics go to stderr; stdout carries the program's data**, so `--dump | jq` stays reliable
  when a dump partially fails. Guarded end to end by `tests/test_cli.py::TestOutputStreams`:
  `test_every_level_goes_to_stderr`, `test_check_config_verdict_on_stdout_failure_on_stderr` and
  `test_a_partially_failing_dump_leaves_stdout_parseable`.

Full detail: [architecture/runtime.md](architecture/runtime.md).

### Packaging

`packaging/payload.sh` assembles the files every format installs: a venv under `/opt/johomu`, a
systemd unit and the examples. `packaging/deb/build-deb.sh` makes an `Architecture: all` `.deb` of
them with debconf-driven configuration, and `packaging/rpm/build-rpm.sh` a `noarch` `.rpm` that asks
nothing. Secrets can optionally move into `systemd-creds`. The points below are the `.deb`'s except
where they name a path both share.

- **A change to `payload.sh` reaches both packages; one to a maintainer script reaches one.** What an
  install, upgrade or removal has to do is written twice, in `packaging/deb/postinst` and its
  siblings and in `packaging/rpm/johomu.spec`, because the two package managers run scripts in
  different orders. Change both, or say why not.

- **`/etc/johomu/settings.yaml` is deliberately not a dpkg conffile** - maintainer scripts
  write to it, and Debian Policy 10.7.3 forbids the combination. The example ships to
  `/usr/share/johomu/` and is copied in only if absent. Upgrades never touch the live file.
- **A new settings section must be `--ensure-section`ed by `postinst` before any field is written or
  the source enabled.** `settings.yaml` is written once at install time, so a section added by a later
  release does not exist on existing installs: `--set-field` fails, the source still gets enabled, and
  `load_settings()` then raises a fatal `ConfigError` that stops **every** collector.
- **`preinst` deletes the whole bundled venv, and the `DEBCONF_RECONFIGURE=1` early exit at the top is
  essential.** `dpkg-reconfigure` also runs `preinst` as `upgrade <version>`, indistinguishable by
  arguments alone, but with no unpack following - so without the guard a reconfigure destroys the
  installation. It stops a running service before the deletion and leaves
  `/run/johomu.restart-after-upgrade` for `postinst`, which starts the service again from that
  marker rather than from the service's state at the time.
- **Clear a consumed debconf password with `db_set <question> ""`, never `db_unregister`** - the latter
  deletes the seen flag and causes blank re-prompts on every upgrade.
- **Auto-enable a source only when every required field actually resolved.** "Was it ticked" is not
  enough.
- **The OAuth state file lives in the systemd `StateDirectory`, not `/etc`.** `/etc/johomu`
  stays root-owned; the service user must never get write access to the directory holding
  `settings.yaml` and the credential store.
- **The collector settings, `collectors.yaml`, live in the `StateDirectory` too, and root never
  writes there by path**: the directory is the service's, so a path in it may be a symlink it
  planted.  A maintainer script writes as the service user (`runuser -u johomu`); the credential
  CLI, which root runs, writes through `_atomic_write`, which refuses a symlink in a directory it
  does not trust and gives the file back to its owner.  Which file a setting belongs in is
  `johomu/settings_split.py`.
- **An install made under the old name, `send-to-influx`, is copied across, never moved.**  The
  empty `send-to-influx` package built beside johomu brings johomu in on an ordinary upgrade;
  johomu's `postinst` copies the old configuration (split by `johomu/migrate_settings.py`),
  credentials and state, so going back to 7.2 finds them untouched.  Anything a future release
  adds under the old paths has to be added to that copy and to the old package's purge.

Full detail, including the debconf flow and the credential CLI:
[architecture/packaging.md](architecture/packaging.md).

### Exceptions (`johomu/exceptions.py`)

- `ConfigError`: fatal, non-retryable (missing/invalid settings, unknown source). Exits the process.
- `SourceConnectionError`: transient problem talking to a source's API. Retried with backoff.
- `ToolParamError`: a non-retryable caller/model mistake on an MCP tool. Surfaced to the model.
- `NeverWrittenError`: a `SourceConnectionError` for a control input whose field its measurement
  has never held. Retried like its parent, but a control input's `fallback` never covers it.
- `NotPublishedError`: a `SourceConnectionError` for a far end that answered and publishes nothing,
  such as a tariff with no public rates. Tolerated like its parent, but said again daily
  (`STANDING_REPEAT_SECONDS`) rather than hourly, since it is a standing state, not an outage.

**Swapping `ConfigError` for `SourceConnectionError` is a real defect, not a style choice**: one stops
a worker that can never succeed, the other retries forever. Both directions are mutation-tested.

### Exit codes

| Code | Meaning |
|------|---------|
| 0 | Normal exit |
| 1 | A condition needing manual intervention that never resolves by waiting: fatal `ConfigError`, or "nothing to collect" or every collector stopped, unless the MCP server runs for the `sources:` list (it keeps the service up so collectors can be added or fixed). `packaging/johomu.service` marks this `RestartPreventExitStatus`, so the packaged service is not respawned instead of crash-looping. |
| 2 | `SourceConnectionError` in `--dump` mode only - there is no worker loop to retry a one-shot dump. Continuous mode always retries with backoff instead of exiting. |
| 3 | A `--control` process whose devices could not be put in their starting state (`StartingStateError`); the supervisor names it and restarts it with backoff. |

### Testing conventions

- Mock `load_settings`, HTTP calls, and file I/O so tests run without real config or network.
- Shared fixtures live in `tests/conftest.py`.
- **`tests/test_field_metadata.py` is the coverage ratchet** for MCP field metadata: every entry must
  say something and declare a valid `kind`, and UNITS.md must agree about every unit and coded value.
  The UNITS.md check is deliberately one-way and compares units and codes only, never prose.

## Rejected designs

Do not re-propose these. The reasoning is recorded with the decision.

- **Environment-variable secrets** (`INFLUX_TOKEN` etc. via an `EnvironmentFile=`). Removed: it was an
  organisational boundary, not a security one, and added `/proc/<pid>/environ` exposure without
  removing any existing path. `systemd-creds` was implemented instead, and does create a real
  boundary. See [architecture/packaging.md](architecture/packaging.md).
- **A deprecation window on an MCP tool parameter.** A client fetches the schema at session start, so
  there is no stored caller to break and an alias costs context on every session to cover a window
  shorter than one conversation. Ask whether the caller persists before adding one anywhere.

## Deliberate: do not flag these

Each has been raised before and declined with reasons recorded.

- `settings.yaml` is not a dpkg conffile (above).
- The Hue `host` tag is escaped but not normalised, and an IPv6 bridge keeps its original spelling.
- `SHOW FIELD KEYS` is per-measurement, so `list_fields` shows sibling MyEnergi devices' fields. A query
  for a cross-device field returns no points. Accepted limitation.
- The UNITS.md consistency check is one-way (metadata implies a row, not the reverse) and compares units
  and codes only, never prose.
- `sno` is written as a field on any install with no `fields` list configured.
- `LIMIT` applies per series once a query groups by a tag; the read layer divides it and reports
  `limit_per_instance`.
- A spooled backlog is sent to whatever destination the current settings name, not the one it was
  queued for: a rebuilt or renamed database receives it as well as new points.
- A control deleted with unsent points leaves its spool (`spool/control-<name>`) until a control of
  that name runs again.

## Docstrings

**Google style**, with the type in each `Args:` and `Returns:` entry, because this code carries
no annotations. The convention and its exemptions live in `pyproject.toml`. No Sphinx `:param:` form.

- A procedure needs `-> None` on its signature, not `Returns: None`. A bare `return` counts as
  returning something to pydoclint; the annotation is what stops it asking.
- **Tool docstrings are exempt and must stay exempt** (CS.6.14): the docstring is the advertised
  description and the schema beside it already carries the types. That takes two mechanisms -
  `ignore-decorators` for the `D` codes, a per-tool `# noqa` for the `DOC` codes - because
  pydoclint has no decorator exemption. `tests/test_repo_hygiene.py` asserts both; do not remove
  a marker to make a run green.
- Prompts and resources are **not** exempt: both pass `description=` at registration, so their
  docstrings reach no client.
- Tests are exempt: a test's name is its documentation.
- `Raises:` documents what a caller can catch, including what callees raise. pydoclint only sees
  literal raises in the body, so such a function carries `# noqa: DOC502` or `DOC503` on its
  `def` line; `tests/test_repo_hygiene.py` fails a marker that suppresses nothing.

pydoclint is needed beside ruff because D417 only checks the parameters of a section a
docstring already has, so a function documenting none of them passes pydocstyle clean.

<!-- BEGIN GENERATED -->
## Read these when they apply

- Read `.agents/policy/review-context.md` always - these apply to every activity.
- Read `.agents/policy/testing.md` when writing or running tests, or adding behaviour that needs them.
- Read `.agents/policy/architecture.md` when changing module structure, public surface, docstrings, generated files, deprecation, or log levels.

<!-- END GENERATED -->
