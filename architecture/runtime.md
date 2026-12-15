<!-- Architecture note: implementation detail for contributors and assistants.
     Not user documentation - see README.md for that. -->

# Runtime: entry point, settings and validation

Deep detail behind the entry-point and settings summaries in [../AGENTS.md](../AGENTS.md).
Read this before changing `johomu/cli.py` or `johomu/general.py`.

## Entry point (`johomu/cli.py`)

**Settle the locations before anything is read or written** (`johomu/locations.py`).  The state
directory goes into `STATE_DIRECTORY`, which everything that keeps state reads and control
processes inherit: `--state-dir`, else the unit's own, else the package's default from
`johomu-paths.json` in the venv, which applies only with the package's own settings file.  A
hand run on a packaged install therefore checks and writes the service's files, and
`--check-config` names each file it checks, so checking the wrong place cannot read as a pass.
Run as root, the process becomes the state directory's owner first, so no file it writes is left
owned by root where the service cannot use it.  Root running `--check-config` on the package's
own settings, with credentials listed in the credentials drop-in and none decrypted, re-runs the
check in a transient unit (`systemd-run`) given those credentials: systemd decrypts them only for
a unit, and decrypting them here would put the secrets where the service never puts them.

**Expand source names into work units through `expand_sources()`** (`johomu/general.py`) and
key everything off the unit, never the source name. A unit is `(source, instance)`, the same
shape as `DataHandler.worker_key`. Most sources expand to one `(name, None)`; a source in
`INSTANCED_SOURCES` (only `hue`) expands to one unit per configured bridge, so each bridge gets
its own thread and backoff and an unreachable bridge delays only itself.

One function serves `--source`, the supervisor and `--dump`, so they cannot disagree about what
runs. Restart, stall and stopped bookkeeping is keyed by unit, so two workers on one source name
stay distinguishable. `run_workers()` staggers across the expanded list.

`_requested_sources()` resolves what was asked for: `--source` wins, otherwise the `sources:`
list, otherwise nothing. There is no `default_source` fallback.

**Exit rather than idle when nothing will collect.** `_exit_if_nothing_to_collect()` stops the
process when every requested source expands to nothing (Hue with no usable bridge) or nothing
was requested at all. Log those two causes distinctly - the journal must tell "nothing
configured" from "configured but unusable". Both exit 1, the code a fatal `ConfigError` uses,
and `packaging/johomu.service` marks it `RestartPreventExitStatus` so the packaged
service is not respawned for any of them.

Log the startup INFO line - `Starting johomu vX (workers=...)` - *before* that check, so
even an immediate exit is preceded by the banner, with `workers=none` when nothing was
requested. It says `workers=`, not `sources=`, because with an instanced source the two differ.

Modes:

- **Single-source** (`--source <name>` with one unit): `run_one_worker()`, a continuous loop
  on the main thread. Retry `SourceConnectionError` with exponential backoff, base 5 s and max
  300 s; never retry a `ConfigError` - exit 1 immediately. Not reloadable: the command line
  chose what runs.
- **The pool** (everything else, even one unit): `WorkerPool`, one daemon thread per unit,
  started with a `stagger_seconds` stagger (default 10) across the expanded list. Restart a
  dead thread *unless* it stopped on a `ConfigError`, which is logged and left stopped; every
  other worker keeps running, including other bridges of the same source. Once every worker has
  stopped that way the process exits 1, as `run_one_worker()` does - unless the MCP server is
  running (`WorkerPool.stay_up`), which is how the fault is read and fixed; exiting would take
  that away, so the pool says so once at ERROR and waits for a reload.  For the same reason,
  with the MCP server running for `sources:`, nothing to collect at startup is a WARNING and an
  empty pool rather than exit 1 (`_mcp_keeps_service_up()`), and a reload may empty the pool;
  no workers is not "every worker stopped".  On the way out the pool asks
  every worker to stop and waits up to `WORKER_STOP_SECONDS`, so a stream disconnects from its
  broker.  A single unit from `sources:` goes to the pool rather than the main thread because
  the pool can take on a second when the list changes.

### Reloading the collector settings

`WorkerPool.request_reload()` asks the pool to read the settings again; it applies them on its
own thread within a second, through `reload()`, and the request's `outcome` says what happened.

- **Only the workers whose settings changed are touched.** An unchanged worker keeps running,
  timer and all. A changed one is rebuilt and keeps its schedule: its next collection is counted
  from its last one with the new interval and time of day, but never earlier than now
  (`_rescheduled()`), because a schedule left in the past is caught up in a burst of
  back-to-back collections. A slot already passed is taken now, once. A source that left the
  list stops; one that joined starts after the stagger. A worker stopped by a `ConfigError`
  starts again on any applied reload, changed or not: the settings just read are usable, and
  the fault may have been a broken file since put back exactly as it was. A retired worker
  never marks its unit stopped.
- **"Changed" is compared wide** (`_unit_settings()`): everything but the other sources'
  sections and the pool's own keys. A needless rebuild costs a handler and keeps the schedule;
  a missed one leaves a worker on old settings.
- **A refused reload changes nothing**: settings that fail `load_settings()`, or (without the
  MCP server) under which nothing would be collecting, are reported in the outcome and logged once, at ERROR, and every worker
  carries on. `load_settings(report=False)` keeps its startup CRITICAL lines out of it.
- **Workers wait on their `WorkerControl.wake`, never `time.sleep`** (`_pause()`), or a stop or
  rebuild would wait out an interval of hours. A collection under way finishes on the settings
  it started with.
- The control supervisor needs nothing: it reads the settings afresh for every control it
  starts.
- **A listed source with no usable target is named** (`_report_not_collected()`), with the
  configuration warnings that say why, once at startup and once per applied reload, and in the
  outcome's `not_collected`. Validation keeps its warnings back from every handler construction,
  so without this such a source was simply missing from the startup line.
- **What else must follow a reload subscribes to it** (`WorkerPool.subscribe()`), and is told on
  the pool's thread once one is applied; a note it returns reaches whoever asked, in the outcome's
  `notes`. A listener that fails is logged and passed over, since the workers have already moved.
  The MCP server is a listener (see mcp-server.md), so `main()` makes the pool before it starts
  the server. Sources named on the command line override `sources:`, so their run offers no
  reload at all.

**A polled source's `at` setting picks the local time it collects at** once its interval has
passed (`general.next_collection_time()`); both worker loops schedule through `_next_update()`.

- Without `at`, or with `"*"`, the schedule is `next_update += interval`, kept from the last
  scheduled time so a slow collection does not drift it. Every install without `at` runs this path.
- With one, the interval counts from when the collection *started*, in real seconds, while the slot
  is local time: so the interval must fall short of the period by more than a late start plus the
  23-hour spring day. The interval advice in the README's "Collecting at a time of day" is walked
  through a year by `tests/test_general.py::TestNextCollectionTime::test_the_readme_s_intervals_keep_their_day`.
- Only the first collection after startup waits for the slot. A retry keeps its backoff rather
  than losing a whole slot to a transient failure.
- The worker stamps the watchdog with the slot it is waiting for, so the wait is progress and a
  collection that hangs is still flagged one threshold after its slot.
- A streaming source refuses `at` at validation (`general.streams()`, the predicate the worker
  branches on too): its interval paces only a health probe.
- **Daylight saving follows Debian cron, deliberately unlike a control's active period**
  (`schedule.py`). A period is a state - "is it inside now" - so a skipped time is rightly never
  inside. A collection is an event: a skipped `HH:MM` runs in the first minute after the change,
  and a repeated one runs once, because losing a day's reading is worse than an hour's shift.
  `*:MM` gets neither, as a cron wildcard does not.
- Local time is read per minute considered, never captured, for the reason `schedule.py` gives:
  a captured zone is a fixed offset, an hour wrong for half the year.

Flags:

- `--dump`: one-time raw JSON to stdout, then exit (single source only). Emits an object keyed
  by instance whenever the source is instanced, even with one bridge, so nothing reading the
  output depends on the operator's bridge count. Exits 2 if any bridge failed.
- `--print`: parsed data to stdout instead of InfluxDB.
- `--settings <path>`: a settings file elsewhere than `settings.yaml` in the project root, e.g.
  `/etc/johomu/settings.yaml`. Threaded through `johomu.get_class()`/`load_settings()`.
- `--version`: prints `__version__` and exits, parsed before settings load so it works with
  no `settings.yaml` present.
- `--check-config`: validates via `load_settings()`, through `_check_config_and_exit()` (split
  out of `main()` to keep its cyclomatic complexity within the lint limit). Prints
  `Configuration OK` and exits 0 only if validation passes **and** `_requested_sources()` is
  non-empty - "OK" must not mean "nothing will happen"; a config that validates and configures
  nothing prints the same failure a real run would. With `--source`, that source's block is
  validated even if it is not in `sources:` (`validate_settings(settings, source=...)`).
- `-v`/`--verbose`: forces `DEBUG`, overriding the `loglevel` key.

Parse CLI arguments before calling `load_settings()`, so `--version`/`--help` need no config
file. SIGINT and SIGTERM shut down gracefully.

After each cycle `maybe_send_heartbeat()` writes a `collector_status,source=<name>` point
(fields `ok`, `consecutive_failures`) via `send_heartbeat()`, reusing the source's own
`DataHandler.send_data()` with a swapped-in header. Skipped in `--print` mode.

## Factory / settings

`johomu/general.py` holds:

- `load_settings(settings_file=None)` - raises `ConfigError` on missing or invalid YAML;
  defaults to `settings.yaml` in the project root.
- `get_class(source, settings_file=None, instance=None)` - case-insensitive factory returning a
  constructed handler, threading `settings_file` through to the handler's own `load_settings()`.
  `source_class()` returns the class uninstantiated. Both raise `ConfigError` for an unknown
  source, including the abstract `DataHandler` and `MyEnergi` bases.
- `listed_sources()` - the one reading of what the `sources:` list enables, used by the
  collectors (`_requested_sources()`), the MCP tools (`configured_sources()`) and controls.
  `validate_settings()` reads the list separately and more strictly, to report bad entries.
  `enabled_sources()` is the same as a set, and `disabled_source_problem()` is the message for
  a control that names a source not in it. See "Control configuration" below.
- `flatten_dict()` - used by Speedtest to flatten nested JSON.
- `configure_logging(logfile=None, loglevel="INFO", log_max_bytes=..., log_backup_count=...)` -
  stderr logging plus an optional `RotatingFileHandler`. Raises `ConfigError` rather
  than a raw `OSError` when `logfile` cannot be opened.

Call it through `_configure_logging_or_exit()` in `main()`, after settings load and after
`--check-config` has short-circuited. That catches the `ConfigError`, logs it and exits 1; the
stderr handler is attached by then, so it reaches the journal as a formatted line rather than a
traceback. Log messages use the format `YYYY-MM-DD HH:MM:SS LEVEL message`, except on the stderr
handler when `$JOURNAL_STREAM` is set - systemd sets it for a unit whose output goes to the
journal, which stamps every line itself, as does the rsyslog rule copying it to a file. There the
format is `LEVEL message`. Not a tty check: stderr redirected to a file by hand has nothing else
stamping it, which is the case a tty check would get backwards. The `RotatingFileHandler` always
keeps the timestamp, for the same reason.

**Put diagnostics on stderr and the program's data on stdout.** Every log level,
`--check-config`'s `Configuration error:` and the credential CLI's errors go to stderr;
`--dump`/`--print` JSON, `Configuration OK` and the credential CLI's success messages go to
stdout. That is what makes `--dump | jq` reliable, since a partially-successful dump reports a
failure *and* emits a payload. Move every level, not just errors: splitting diagnostics by
severity across two streams interleaves them unpredictably for anyone capturing either.

The unit pins neither `StandardOutput` nor `StandardError`, so both already reach the journal,
and the rsyslog rule matches on `programname` rather than a stream - asserted against a real
install by `test-packaging.sh`. Records emitted before `configure_logging()` runs reach stderr
via Python's `lastResort` handler; their format differs (`CRITICAL:root:...`), which is cosmetic
and left alone.

Effective log level: `-v`/`--verbose` (forces `DEBUG`) > the `loglevel` settings.yaml key >
`INFO` default.

Config file: `settings.yaml` (copy `example_settings.yaml`) or a path via `--settings`. Required
at runtime, not committed. An optional `logfile` key adds a rotating file log, with
`log_max_bytes`/`log_backup_count` controlling rotation (10 MiB / 3 backups by default). Some
fields can come from `systemd-creds` on a packaged install - see "Credential storage
(`systemd-creds`)" below, and "Rejected: environment-variable secrets" for what was refused.

### Catch configuration faults at validation, not at first collection

`_unusable_source_block()` makes both of these terminal:

- **A source section that is not a mapping.** `"interval" not in source_cfg` is a containment
  test, so a section set to null or a scalar raised a raw `TypeError` out of validation. The
  null case is the one reached by accident - commenting out every field under a section leaves
  the bare key, which YAML parses as `None` - so it gets its own message rather than "got
  NoneType". Return immediately rather than collecting further errors: "interval is required"
  about a section with no fields buries the cause under its consequences. `enumerate_bridges()`
  keeps its own type guard because `Hue.bridge()` calls it at runtime where no validation has
  run; `_validate_hue_block()` defers to the shared check so the sentence is not printed twice.
- **A source name nothing can collect.** `get_class()` refused an unknown name only once a
  worker tried to construct a handler, so `--check-config` said "Configuration OK" and the
  worker loop retried forever. Validation refuses the name up front and lists what is accepted,
  which also catches a typo with a matching section.

**Register only collectable sources.** The `MyEnergi` parent was registered alongside
Zappi/Eddi/Harvi and filtered back out by `known_sources()`, so the name validated, constructed,
then died with `AttributeError: 'MyEnergi' object has no attribute 'get_data'` every cycle. It
is absent now, like `DataHandler`, and `known_sources()` needs no filter.
`measurement_for()`/`shares_measurement()` iterate `known_sources()` and are unaffected.

## Running an external command (`johomu/process.py`)

`run_command()` is the only place this project starts a process. Read this before adding a call
site: `tests/test_repo_hygiene.py::test_only_the_process_helper_starts_a_process` fails a module
under `johomu/` that imports `subprocess`.

What it guarantees, and why the caller does not get to choose:

- **No shell, ever.** Arguments are passed as a list, so a value reaching argv cannot become a
  second command.
- **An allow-listed environment.** `INHERITED_ENV_KEYS` names what passes.
  `CREDENTIALS_DIRECTORY` and `STATE_DIRECTORY` are on it because a control process reads its
  secrets and its configuration from them; dropping either produces a child reporting a missing
  file or a permissions error a long way from the cause.

  `JOURNAL_STREAM` is passed too, but by `spawn` rather than by the list, and only where the
  child keeps our stderr. The list is shared with `run_command`, which pipes both streams, and
  a child told the journal is stamping its lines while it writes into a pipe would drop its own
  timestamp and get nothing in return. Control processes are spawned with stderr inherited, so
  they get it; without this the supervisor's lines lost the duplicate timestamp and every
  control it started kept one.

  Be generous with benign variables and strict about one category: a missing variable surfaces
  as what looks like a permissions bug, while a spare one a child never reads costs nothing. So
  identity, locale, timezone and `TMPDIR` all pass. What never passes is anything changing *what
  code the child runs* - `PYTHONPATH`, `PYTHONHOME`, `LD_PRELOAD`, `LD_LIBRARY_PATH` - guarded
  by `tests/test_process.py::TestEnvironmentAllowList::test_execution_altering_variables_never_reach_the_child`.
- **argv[0] resolved before the spawn**, by `shutil.which()` against the *child's* PATH so lookup
  and execution cannot disagree, or used as given when it is a path - a console script inside the
  packaged venv is on nobody's PATH. Failure is `ConfigError`, which no amount of retrying fixes.
- **A mandatory timeout**, with no default: none fits both a version banner and a TPM-backed
  decrypt. Overrunning raises `ProcessError` after killing the child.
- **A cap on what is kept** from each stream, while draining continues past the limit. A reader
  that stopped would leave the child blocked writing into a full pipe, turning a large output
  into a hang.
- **Standard error only in the timeout message.** Stdout is the data channel:
  `systemd-creds decrypt` writes the plaintext credential there, so a decrypt that hung after
  emitting part of it would put the secret into an exception message and into the journal.

Return a command that ran and exited non-zero; raise only for one that never finished. Its
output is usually the only explanation of a failure and some callers legitimately ignore the
status - check `CommandResult.ok`. A command that never finished has no exit status, and
returning partial output invites a caller to treat it as complete.

`_pump()` returns a bool whose polarity reads backwards from instinct: **True means it went
wrong** and the caller must kill the child. False means the pump finished on its own terms,
which happens only once the child has exited - that post-condition is what makes the following
`wait()` safe without a timeout of its own.

**Captured output is bytes.** `stdout_text`/`stderr_text` decode with replacement for a message
or log line. A caller needing exactly what the command emitted decodes strictly itself:
`_decrypt_credential()` does, and treats invalid UTF-8 as the failure it is, which decoding
centrally with replacement would turn into replacement characters that still look like a
password.

**Never log captured output here.** A command's stdout can be a decrypted secret, and whether
any of it is safe to log is a question only the caller can answer.

### Keep the pump single-threaded

`_pump()` feeds standard input and drains both outputs from the calling thread, using a selector
over non-blocking pipes. Do not reintroduce a reader thread per pipe:

- A grandchild that inherits a pipe holds its write end open, so the read never reaches EOF
  however long the wait. The direct child can have exited long before.
- A blocked reader thread cannot be cleaned up from outside. Closing the stream from another
  thread waits on the same lock the blocked read holds rather than interrupting it - measured,
  not assumed: a `close()` took as long as the reader stayed blocked.

Threads could therefore only leak a reader per call or block the caller past its own timeout,
and a supervisor launching control processes on a loop would do both.

Once the child has exited, draining continues for `_DRAIN_GRACE_SECONDS` and stops; whatever
still holds that pipe is not going to close it. Output produced before that point is returned.

## Logging (`johomu/general.py`)

Format every record through `IndentedFormatter`, which indents each line after the first. Do not
replace it with `logging.Formatter`.

Entries start with a timestamp and rsyslog writes them to `/var/log/johomu.log`, a
line-oriented file, so an un-indented continuation line can pose as a genuine entry. Records
carry text from outside - an exception's message, a device name, a document a YAML parser quotes
back - and `!r` covers only values this project interpolates itself, never a traceback, whose
last line is the message at column zero.

- Split with `splitlines()`, not `"\n"`: a carriage return, form feed, next-line character and
  the unicode separators all break a line for some readers.
- Indent rather than strip the newlines. A stack trace is the diagnostic the supervisor's broad
  catch exists to preserve.
- When testing a formatter, assert on the handlers `configure_logging` installs. A test that
  builds the formatter itself passes against a project that never uses it.
- **`urllib3` is held at INFO or above, whatever `loglevel` says.** It logs each request's URL at
  DEBUG, and a Hue URL carries the application key in its path. Every other credential goes in a
  header or a body, which urllib3 never logs. A source that ever puts a secret in a URL is covered
  by the same cap; one that puts it in a log message of ours needs its own redaction, as Hue's
  `_redact()` is. No HTTP retries are configured anywhere, because with retries left urllib3 logs
  the URL at WARNING, past the cap. Guarded by
  `tests/test_general.py::TestNoCredentialReachesALogLine`.

### Each process's recent log (`johomu/logs.py`)

Each long-running process also writes its lines to `<state directory>/logs/<process>.log`, so the
MCP `read_logs` tool can read them back. `<process>` is `main` for the service and
`control-<name>` for a control, the names the spool uses.

- **Why not the journal or `/var/log/johomu.log`:** the service user can read neither, and
  reading the journal would need `systemd-journal` membership, which grants every unit's log. A
  file per process in the state directory needs no new access at all.
- **Only this project's own records**, through `OwnRecordsOnly`: the root logger and anything
  under `johomu`. A library logs what it was handed, and at DEBUG urllib3 logs each request's
  path, which for Hue carries the application key. Our own messages pass through `Hue._redact()`;
  a library's never do, and this file reaches an MCP client. Guarded by
  `tests/test_logs.py::TestOnlyOurOwnRecords`.
- **One file per process, held by a lock.** `RotatingFileHandler` is not safe across processes, and
  control processes are separate processes. `<process>.lock` is taken as the spool's is, so a
  second process of the same name (a manual run beside the service) keeps no recent log and says
  so, rather than rotating the first one's files away.
- **Attached only by the service and each control process.** Not by `--dump`, `--print` or
  `--check-config`, which are run by hand, possibly as root, and would leave a file the service
  cannot rotate.
- **Bounded by size, not time:** `RECENT_LOG_MAX_BYTES` a file and `RECENT_LOG_BACKUP_COUNT`
  uncompressed backups. How far back it reaches depends on how much is logged, so the reader
  reports `oldest` per process rather than promising a period. Per process because each rotates
  on its own: one earliest time across all of them would claim a busy control's log reaches as far
  back as a quiet service's.
- **The reader holds one file's entries and the newest `limit` matches at a time**, never every
  process's whole log, because it runs inside the collector service.
- **The format is fixed because it is parsed back:** UTC RFC 3339 with milliseconds, the level, the
  message, through `IndentedFormatter` so a continuation line cannot pose as an entry. The reader
  compares times as strings, which is exact only because both sides use this one form.
- **Best-effort:** a log that cannot be opened is a WARNING and the process carries on. A file that
  cannot be read is listed in `unreadable` beside the entries that could, rather than failing the
  read.
- **Accepted limitation:** a control deleted leaves its log files, as it leaves its spool, and they
  stay listed under `processes` until removed by hand.

## Control configuration (`johomu/controls.py`)

A control is a closed loop holding something at a target by actuating a device: one YAML
document per control, under the installation's **state directory** rather than `/etc`. They are
written by the running service and by an MCP client on its behalf, and `/etc/johomu` is
root-owned while the service runs as `johomu`.

`resolve_state_dir()` (`johomu/general.py`) is the single answer to where runtime state lives:
systemd's `$STATE_DIRECTORY` when there is one, otherwise beside the settings file. The MCP
layer's `resolve_state_path()` is built on it, so the OAuth state file and the control store
cannot disagree about the location. It lives in `general.py` so a control process can ask
without importing the MCP SDK.

- **Refuse a name outside `CONTROL_NAME_PATTERN`; never sanitise one.** A control's name is its
  filename and an MCP client chooses it. Rewriting a name makes the control the caller asked for
  and the control that exists two different things, and mapping two requested names onto one
  file is worse than an error. This is the boundary that stops a caller picking which file gets
  written.
- **Write atomically**: a temporary file in the same directory, flushed and fsynced, then
  renamed into place, so a control process reading the document at the moment it changes sees
  the old one or the new one and never half of either. A failed write removes its temporary file
  rather than leaving a dot-file behind per attempt.
- **Collect every problem rather than raising on the first.** An operator writing a document by
  hand would otherwise fix a single typo per run.
- **Every stage must assign every device the control owns.** A stage that says nothing about a
  device is not a stage turning it off, and an operator reading the ladder would assume it was.
  This is how a heater silently stays on.
- **A `bool` is not a number.** `bool` subclasses `int`, so `level: true` would validate and then
  sort as 1, quietly inserting a rung into the ladder.

`validate_control()` is the wrapper and the call to make. It runs `validate_control_structure()`
for the shape the store requires, `validate_control_rules()` for what the parser accepts, and
`validate_control_sources()` for whether the sources named exist and can do what is asked of
them. Each half reports only its own faults, so one document does not name a single mistake
twice.

`--check-config` validates every stored control: they are configuration even though they do not
live in `settings.yaml`, and that mode answers whether this installation would start cleanly.

- **The 7.0 layout is read in one place**: `upgrade_layout()`, which `load_control()` and
  `save_control`'s MCP path call, so everything past them sees the current layout and no reader
  falls back to an old location by itself. Digests are taken over that converted form, so
  converting a document keeps its memory; memory stored by 7.0 does not match, so each control
  starts afresh once at the upgrade to 7.1. Accepted: a projection back to the 7.0 form would
  have kept it, at the cost of a second mapping kept in step for a one-time event.

### A control never uses a disabled source

A source left out of `sources:` is switched off for controls as for collection, whatever its
section still holds. Two layers, the second covering what the first cannot:

1. **Validation refuses it.** `validate_control_sources()` reports a disabled source before
   judging its section, so the message names `sources:` rather than sending the operator to
   configure something they switched off. That covers `--check-config`, saving over MCP, the
   supervisor deciding what to start, and a control process starting.
2. **`inputs.source_handler()` is the only way a control gets a handler**, and it refuses a
   disabled source before building anything - which is what stops a path that never went
   through validation. `tests/test_inputs.py::TestADisabledSourceIsNeverBuilt::test_no_control_module_builds_a_handler_any_other_way`
   holds that: across the control modules, worked out from what `control_process` and
   `supervision` import, it fails any reference to `get_class()` or the MCP handler helpers,
   any collector class or import from a collector's module, and any construction from
   `source_class()`, outside `source_handler`. It catches the shapes found so far; it is not a
   proof there are no others.

**Which sources are enabled is decided once, at start, and kept until the process stops**:
`ControlProcess.enabled` for a control, `Supervisor.enabled` for the service. Decided per
command instead, an edit disabling a source followed by a restart has the stopping process
read the edited file and refuse its own safe state, leaving a heater on with nothing left to
turn it off. `command_devices()` and `Supervisor` take it as a required keyword, so every
caller decides it.

**The supervisor makes a control safe with the union of two sets**: its own, and the one the
child was started with (`Child.enabled`, read in `start()` just before the spawn). The first
covers a source disabled since the service started. The second covers one enabled since - a
control saved over MCP then starts on it without a restart, and the service's set alone would
refuse to turn that control's devices off after it died. `Child.enabled` is the parent's read
just before the spawn; the child reads the file again a moment later, and a source enabled in
that fraction of a second is in neither set. Accepted.

A control that exits while the supervisor is stopping (`Supervisor.stopping`) is made safe but
not counted, logged as a death or restarted.

Two consequences worth knowing when reading a journal:

- **A source disabled without a restart is still used to make devices safe.** A control on it
  that then crashes is refused on each restart attempt, and each refusal ends with the
  supervisor commanding its devices off through that source - once per backoff, for as long as
  the control stays down. Turning a device off is never the thing to refuse.
- **A source enabled after the service started and then disabled again** is in neither set
  once a restart attempt has read the edited file, so each attempt after that logs `Could not
  make control ... safe` at ERROR, although the refused child never energised anything.

A handler still reads its own source's section afresh, so a credential rotated there reaches a
running control. The control's InfluxDB settings do not: `ControlProcess` reads the settings
once at start and queries through that copy, so a changed `influx` block needs the control
restarted.

## The controls' PID history (`johomu/control_record.py`)

Each control writes one point per cycle to the `control` measurement, tagged `control=<name>`,
where `controls.db` is set. CONTROLS.md has the fields and what they mean;
this is how it is wired and what must not change.

- **`ControlRecord` subclasses `DataHandler` to reuse `send_data()`, and is not a
  collector.** It is not in `_source_classes()`, because a `sources:` entry naming it would pass
  validation and then fail at its first collection, as the MyEnergi parent once did. Its
  settings section is `controls`, so `resolve_db()` and `build_write_request()` find `db` or
  `bucket` there unchanged. It is exempt from the handler-build guard in
  `tests/test_inputs.py` (listed in `FACTORY_MODULES`, with the reason): it names no source, so
  there is no `sources:` entry for the refusal to consult.
- **Stamped with the cycle's start, and handed to the writer after the window.** The control
  process has its own writer and spool (`control-<name>`, configured in `run_control()`), so
  recording a cycle never waits on InfluxDB and a slow or absent one cannot delay the next cycle.
  `TestASlowInfluxDBDoesNotDelayTheNextCycle` holds that with the writer's real thread running.
- **`delivered` is computed from the plan as commanded**, after `_hold` pins held driven devices,
  by `staging.delivered_level()` against the capped ladder the controller kept in
  `last_step.curve`. **Rung levels alone are wrong for driven devices**, and that was the design's
  first reading: a lamp on a 0 to 1000 ladder at demand 400 is planned as one dwell *at level
  0* with the lamp at 40%, so the rung says 0. **What each dwell stands for is set by
  `plan_window()`, where it is known**, as `Dwell.level`: the rung's own for a window split
  between rungs, and for a lone dwell the level its driven values sit at, found by
  `dwell_level()` nearest the demand. Recovering it afterwards from the states alone was the
  first implementation, and generated ladders in `TestDeliveredOverGeneratedLadders` showed it
  wrong wherever a curve doubles back - a lamp that brightens then dims, two lamps crossfading -
  because the states then fit in more than one place: a crossfade asked for 1043 recorded 181.
  **`pinned_plan()` re-reads a dwell only where its driven values placed it**, which is where a
  hold is visible in one number; a dwell placed by switched devices keeps its rung, so a hold
  there does not show - accepted, and said in CONTROLS.md. Two driven devices held at values
  that disagree about where the window is are averaged, and only where no stretch has them
  agreeing - accepted.
- **Each device's share goes to `control_device`, one point per device**, written by
  `ControlRecord.write_devices()` from `staging.device_windows()` over the same plan as
  commanded, with the cycle's timestamp. `changes` counts against the states read once before the
  step, so the first command of a window compares with what the device was last set to. **`held`
  is whether the device was allowed to change, not whether it did**, decided by
  `controls.held_by_minimum()`, the same function behind `get_control_state`'s
  `held_by_minimum`. Where no rung matches the states a frozen device is in,
  `reachable_ladder()` hands back the whole ladder and the device may move: it is then held with
  `changes` above 0, which is how an overridden minimum shows. A device key
  with a line break is skipped and said once per process, because the store does not constrain
  device keys and a tag cannot hold one.
- **Which cycles are recorded is decided in `ControlProcess.cycle()`**: `active` after a window
  was spent, `fail_safe` where the cycle failed while the gate had it operating. A gate that
  raises counts as operating, because its rules are only evaluated once the control is enabled:
  `acting.when` inside its period, and `acting.period.also_when` outside it, where the answer
  decides whether it acts. A failure of the *closing edge's* command also takes the fail-safe
  path, and is not recorded: that cycle is the first outside the period. Which inputs used a
  `fallback` is logged, from what `gather()` reports through its `fallbacks` argument, and not
  recorded.
- **A write failure never reaches the cycle**, because the writer owns it: see
  "Writing to InfluxDB" in `architecture/collectors.md`. The writer's exit handler runs after the
  guard's, so posting what it can on the way out never stands between the devices and their safe
  state. **That depends on the order `run_control()` sets them up in**: `atexit` runs handlers
  last-registered-first and the guard registers its own as the control is built, so the writer is
  configured before the control. It was configured after at first, and so ran first -
  `TestTheExitHandlersRunInTheRightOrder` now holds it.
- **`i` is simple-pid's integral term**, in levels, not the accumulated error. That is what makes
  it usable later as a starting output, and `TestTheTermsOfTheLastStep` holds it.
- **A control with a plan writes it to `control_plan`**, by `ControlRecord.write_plan()`, one
  point per step stamped at the step's start, which is in the future. **Its own measurement, never
  `control`**, for the reason forecasts have theirs: a future-stamped point in `control` would be
  its newest, and every read of the present would take it for now. Only the steps that start on a
  boundary are written, so each cycle overwrites the last cycle's points. **A rewrite keeps any
  field the new point leaves out** (InfluxDB merges points at one series and time), so every
  field a plan always has is always written, `rung` as -1 where the control may not act, or the
  rung held where its devices are left unchanged, with `acting` false either way; a limit
  or input the document stops having survives at slots already written. Each input the plan
  read ahead is a pair of fields, `input_<name>` and `from_<name>`, prefixed so an input named
  `price` cannot overwrite the step's own, and by two prefixes rather than a suffix so no two
  inputs can make the same field; every such name is an identifier, because a rule or the model
  reads it. **Only the steps on the plan's fixed boundaries are written**, so the one-cycle
  steps, whose starts move every cycle, add nothing. The `control` point carries `planned`,
  `rule_setpoint`, `model_bias`, `estimate`, `backoff` and
  `prediction_error`, from the plan fields
  `ControlProcess._plan()` returns; the setpoint the plan set is `setpoint`.

## The plant model (`johomu/plant_model.py`)

A first-order linear model of how a control's reading responds to its devices and inputs,
`PlantModel`, and its fit from the control's own history. CONTROLS.md, "Fitting a model of the
plant", has the formula and what each value means; the MCP tool is `fit_control_model` in
`johomu/mcp_controls.py`. This is what must not change and why.

- **One model for the fit and for a planner.** `PlantModel.rate()`, `step()`, `parameters()`,
  `from_parameters()` and `document_section()` are the whole contract. A document holds the model
  as its `model` section (`constant`, `self`, `devices`, `inputs`, and `noise`, the sensor's
  noise variance the plan filters the reading by); `controls.model_parameters()` names each as a
  rule reads it (`model_constant`, `model_device_<device>` and so on), which is the form
  `from_parameters()` takes. A planner steps the same class a fit produced, so the two cannot disagree about what a
  number means. `TestTheParametersRoundTrip` in `tests/test_plant_model.py` holds the names.
- **`PlantModel.step()` is the exact solution over the step**, the reading relaxing exponentially
  toward where the rate is zero with the outputs and inputs held. Rejected: one straight-line
  (forward-Euler) step from the starting rate, which overshoots once a step is long beside the
  time constant and oscillates or diverges past twice it - a plan step is the user's choice, and
  nothing bounded it against `model_self`. The fit still measures the rate between two cycles as
  their difference over the gap, which over a cycle short beside the time constant is the same.
- **A term per device, not per rung or per level.** A rung's level is on the author's own scale,
  not proportional to effect (a 500/750/1000 ladder of two unequal heaters), and a term per rung
  is unidentifiable where the recorded output is a time-weighted mix of two rungs. A device's
  output is its share of the cycle on (switched) or its value (driven), read from
  `control_device`; a rung's effect is the sum of its devices' terms. Rejected: one term on
  `delivered`, which is right only where level is proportional to effect.
- **A rung's `suggested_level` (`plant_model._rungs()`) is where its rate falls between the lowest
  and highest rungs', on their declared levels**, so the author's scale keeps its ends. The ends are
  the earliest declared of each extreme, the rungs a level command lands on. Given only where every
  device on the rung, and on both ends, has `evidence`: a scale pinned to a coefficient
  indistinguishable from zero says nothing. **And only where the ends' rates differ by more than two
  standard errors**, from the coefficients' covariance (`_sum_error()`), not their separate errors,
  since they are correlated: two ends of different devices that do much the same each pass
  `evidence`, and dividing by the noise between them suggests levels anywhere. Information only;
  nothing applies it. Rejected: leaving the arithmetic to each client, which would each have to
  rediscover the scaling and the evidence rule; and a field in InfluxDB, since a fit is asked for,
  not run. **Every pair of rungs is tested the same way** (`indistinguishable_from`), with the
  difference of their outputs as the weights, and a pair it cannot tell apart is exempt from
  `order_differs`: otherwise two identical heaters at different levels are reported out of order
  about half the time, whichever way the noise fell.
- **Least squares by Householder QR in pure Python.** The reading and the constant are nearly
  collinear on a plant held near its setpoint, and the normal equations square the condition
  number that makes them so. No numpy: it is a compiled dependency, and the `.deb` is one
  architecture-independent build. That rests on the problem staying small: rows bounded by
  `MAX_HISTORY_POINTS`, and a handful of terms, which an author picks by hand.
- **The rate is per hour and measured over the actual gap between the two cycles**, so a model
  does not depend on `cycle_seconds`, and a late cycle is a longer step rather than a wrong one.
  A gap over `GAP_TOLERANCE` times the window is a missed cycle and breaks the step.
- **Each input is aligned to a step by the point at or before the step's start**, within the
  input's `max_age`, from the same measurement and producer a cycle reads
  (`inputs.history_points()` shares `_measurement()` and `_read_filters()` with the cycle's read).
  For an ordinary field that is the value the cycle saw. **For a forecast field it is not:** a
  cycle reads the newest forecast, stamped a lead time ahead, while the fit reads the forecast
  stamped for the step itself - the conditions the model is being asked to explain, as forecast
  that lead time before. That is deliberate: it is the value a plan uses for that step. It also
  means `max_age` is judged against how far the step is into its forecast slot, so a forecast
  input whose `max_age` is shorter than the slot spacing loses steps in a fit that the control
  would not lose. Accepted.
- **The held-out part is the end of the period, not a random sample.** Adjacent steps are nearly
  identical, so a random split measures the fit on data it has effectively seen. The free-run
  error is reported beside the one-step error because a one-step error is small on any slow plant
  whatever the model.
- **It refuses rather than fits** where the history cannot say what it is asked: too few steps
  for the terms, a term that never varied or is collinear with earlier ones (named, from the QR
  pivot), a device in the record that the document no longer has, or a device recorded on another
  `parameter` from the one the document gives it now, or on two (`_refuse_another_scale()`). A fit
  across a document edit attributes one ladder's effect to another, and returns plausible numbers
  that are wrong. **A refusal for too few steps carries `skipped`'s reasons**, because the advice
  to choose a longer period is wrong where the steps were lost to an input too sparse for its
  `max_age` or a run of fail-safes. **The minimum it quotes is found by `minimum_samples()`
  asking `fit()`'s own question**, not by a formula beside it.
- **An extra input is checked by the store's own `controls.input_problems()`**, so a tool
  argument is held to exactly what a declared input is.
- **Nothing from the MCP layer is imported**, so a control process can step the model without
  the SDK: `tests/test_plant_model.py::TestTheModuleStandsAlone`.
- **Every series read is bounded** at `MAX_HISTORY_POINTS`, asking for one more and refusing
  where it arrives, because an InfluxDB read here has no size cap of its own.

## The planner (`johomu/planner.py`)

Plans which rung each future step runs, from a `PlantModel`, the reading now, and the steps
ahead: each `Step` carries its inputs, its limits, the price of power over it and the `Option`s
open to it. Pure: it reads nothing, evaluates no rule and knows no device, so every case is
tested on a synthetic plant in `tests/test_planner.py`. This is what must not change and why.

- **Within the limits first, then cost, compared in that order rather than weighted.** A step's
  excursion is how far its end reading lies outside the limits, times its hours. No single
  weight between an excursion and a price suits every plant and tariff, and one small enough to
  let cost matter is large enough for some price to buy an excursion.
- **A penalty is part of the cost, not a weight on excursion** (`Step.penalty`, `plan.penalty`):
  the author's own rule prices the reading at each step's end, so the exchange rate between a
  state and its price is written by the author and never invented by the planner. Limits are still
  kept first. Added because a limit kept at any cost bought hours of full power to shave a small,
  distant miss; **rejected: a single symmetric `shortfall_cost`**, which could not say a floor
  matters more than a ceiling, or only at some hours.
- **Where the limits can be kept, the cost still to come is exact** (`_CostToGo`): the model's
  slope depends on no output or input, so it is `slope * reading` plus a piecewise constant over
  intervals, cut to the readings reachable at each boundary (`_reach()`, else thousands of
  pieces). `TestAgainstEveryPossiblePlan` holds it to exhaustive search. **Rejected: a finer
  grid**, still an approximation, and slow.
- **The horizon's end is valued** (`_terminal()`) at what the cheapest option would charge to put
  a unit of reading back, else a plan lets the reading sag over its last steps. **Ties go to the
  plan ending furthest the devices' way** (`_ahead_of()`), which picks the more effective device.
- **Limits hold at every dwell's end** (`Option.dwells`): a one-cycle mix runs its lower rung first.
- **Across the leading one-cycle steps the plan carries what is committed** (`Commitment`), keyed
  by the long-minimum devices' states and locks, not the rung, which multiplied the states past
  the planning allowance.
- **The grid remains for what is not piecewise constant** (`_grid_plan()`): a reading the limits
  cannot be kept from, a cost that reads the reading, and a penalty. It scores the horizon's end
  at zero, so it has no `_terminal()` and its last steps can sag. Each option's effect on each
  step is worked out once as `slope * reading + offset` (`_Affine`), since every option is scored
  from every grid reading and the model is affine in it.
- **The options are whatever the caller offers**; the planner knows no ladder.
- **A step's options and price may depend on the reading at its start** (`Step.allowed`,
  `Step.pricing`), for a gate, cap or cost that reads the controlled reading. The exact limit
  check then opens each option only from the readings where it is allowed, found by `_where()`:
  sampled at `REGION_SAMPLES` readings across what the plant can reach, each change of answer
  refined by bisection. A region narrower than the sampling spacing can be missed; a rule that is
  a single comparison has one boundary and is exact.
- **Steps where the control may not act offer one option**, the state its devices are left in,
  costed like any other. That is how a plan learns to act before a window closes rather than
  planning output it will never be allowed to deliver.
- **No plan rather than part of one.** `make_plan()` raises `PlanningError` on no steps, a step
  with no options, a model term no step gives a value, a price, limit or predicted reading that is
  not finite (checked one by one, because `min` and `max` pass over a nan), more than
  `MAX_INTERVALS` or `MAX_PIECES` pieces, or a deadline passed. A plan
  cut short scores its last steps as though nothing followed, so it is a different and worse
  answer, not a cheaper version of the right one; a caller should fall back on something that
  needs no plan.
- **A future step takes the shortest collected lead time whose series reaches it**
  (`forecast_value()`): each lead's series holds, per slot, the last forecast made at least that
  far ahead, so the shortest that covers a moment is the freshest. A slot covers from its stamp
  to where the next would begin, by the series' smallest gap (`forecast_spacing()`), so a slot
  the collector missed is a gap rather than a coarser series. A series of one point has no
  spacing and is passed over. **A slot covering the moment at any lead comes before reading
  across a gap**: a longer lead's real forecast is better than a line drawn across a shorter
  lead's gap. Where no lead covers it, the shortest series with slots either side of a gap of at
  most `MAX_GAP_SLOTS` is read across it, because one failed fetch leaves a slot unwritten in
  every lead time, which no later fetch fills, and otherwise a gap near the longest reach leaves
  no lead at all. A longer gap is an outage, left to no plan rather than filled with a straight
  line recorded as a forecast.
- **A published series is lead `PUBLISHED_LEAD` (0)** among an input's series: `forecast_of()`
  returns it for a live field the source publishes ahead and the installation collects, and
  `stored_forecasts()` reads it under the live field's name from the forecast measurement
  (`history_points(..., ahead=True)`), up to `_PUBLISHED_READ_HOURS` ahead. Zero sorts first, so
  it is taken before any forecast, and the step records `published` rather than `forecast 0h`.
  **A field of a side measurement written ahead** (`SideMeasurement.ahead_hours`, Octopus's
  current plan of dispatches) is read the same way, from its own measurement: `forecast_of()` and
  `history_points()` both ask `side_input_of()`.
- **A side measurement written ahead is read for now at or before now** (`handler_points()`,
  `build_latest_query(..., before=)`), never as its newest point, which is a day ahead. **Its age is
  how far its newest point falls short of the horizon** (`_written_ahead_age()`), because each
  collection writes it to `ahead_hours` ahead and the point for now was written before now: its
  own timestamp says nothing about when. Overstated by less than one step, and understated while a
  plan reaching past the horizon was written beyond it (an accepted limitation in
  `architecture/collectors.md`). Never fetched live, as a forecast is not. Where the input names
  no `max_age`, the section's `max_age` still comes first, then `SideMeasurement.max_age`, then
  the class's `DEFAULT_MAX_AGE` (`input_max_age()`).
- **A driven device's draw is read off its own table, never extrapolated** (`draw()`): a value
  outside the table is a `PlanningError`, because a guessed draw would be a guessed cost.
- **With no `plan.cost` every step is priced at `NO_COST_PRICE` rather than 0** (`Lookahead._step()`),
  so of the plans that keep the limits the one that draws least wins. At 0 they all tie, and the
  first option tried wins: the lowest whole rung that suffices, even where a mix below it does the
  same job for less. `test_without_a_cost_it_keeps_the_limits_drawing_least` holds it. `power`
  stays required, because it is what is minimised. **Rejected: the rung level as the draw where
  there is no `power`.** A level measures effect, not draw, so it misprices any device whose
  efficiency varies, and the objective would change silently when `power` was added.
- **Pure Python, as the fit is**, for the same reason: no compiled dependency for the `.deb`.
  `TestTiming` holds a day of quarter-hours over four rungs as a regression bound on CI.
- **Nothing from the MCP layer is imported**, so a control process can plan without the SDK:
  `tests/test_planner.py::TestTheModuleStandsAlone`.

## The value at a moment (`johomu/lookup.py`)

`value_at()` is the one decision, for a live cycle, a plan step and the replay script alike, of
what a field holds at a moment: a reading where the moment is not after now and the reading is
young enough, else the shortest lead's slot covering it, else missing. Each caller reads its own
data, because a cycle needs one point and a plan a night of forecasts in one query.

- **Missing is returned, not raised**, with how far the data reaches: still an answer a caller
  reports, and a status nothing can take for a number.
- **Only slots known at `now` count**: a slot of lead L at `s` was written by a collection within
  one slot before `s - L` (`influx.forecast_slots()`), so live this is exact and in a replay at
  most one slot generous.
- **A lead field is a look-ahead** (`lookahead.is_look_ahead()`): its callers ask for the moment
  L hours later, over all of the base field's leads. **Rejected:** reading it as that lead's
  forecast of the moment itself; a document wanting the moment names the base field, and
  existing documents use lead fields to look ahead.
- **A stale live reading falls back to the forecast for now** (`ControlProcess._usable_reading()`
  and `_forecast_for_now()`); `difference` inputs are excluded, since a forecast is not a
  change. `_report_forecasts()` reports the start and end once each through `RepeatingProblem`.

## The steps ahead (`johomu/lookahead.py`)

Builds the `Step` list `make_plan()` plans over from a control document, this cycle's bindings
and the stored forecasts, and records where each future value came from. `ControlProcess` builds
one `Lookahead` per process from the document, reads with `stored_forecasts()` each cycle, and
plans with `outlook()`, passing the controlled reading it has already evaluated. The lookahead
parses only the plan's own rule slots, which
`test_the_rule_slot_table_describes_every_slot_the_runtime_parses` counts.

- **Three sources for an input at a future step, and no others.** A collected forecast of the
  input's field, through `lookup.value_at()`; the clock, exactly, through
  `schedule.clock_reading()`; or the input's `fallback`. The steps before the first boundary are
  the present and take this cycle's bindings as gathered, as one step running to the boundary
  did, so a reactive signal counts that far and no further. An input the plan reads with none of the three is a `PlanningError` naming it.
- **Whether an input has a forecast is `forecast_of()`, one answer shared by the reads and by
  validation** (`controls._check_plan_inputs()`). Only where its source both forecasts its field
  and has forecasting switched on: a source reports which fields it would forecast whether or
  not `forecast_hours` is set, so both lists are asked, the lead times first. A live field may
  be forecast under another name, which the source declares in `FORECAST_OF`: carbon
  intensity's measured `intensity_actual` is forecast as `intensity`. `TestStoredForecasts`
  drives the real source classes rather than a stand-in, because that behaviour is the
  classes' own.
- **A `difference` input whose field is forecast takes the forecast's change** over the source's
  collection `interval` (`planner.forecast_change()`: the slope between the slot covering the
  moment and its neighbour, times the span), because its own points are written that far apart.
- **Only inputs the plan reads are asked for future values** (`inputs_read()`, shared with
  validation): the model's input terms, and every input read by `plan.lower`, `plan.upper`,
  `plan.cost`, `plan.penalty`, `acting.when`, `acting.period.also_when` and `output.max_level` - less the input
  `controls` names, which the plan predicts rather than reads. An input nothing there reads neither
  shortens the horizon nor needs a fallback. Which names a rule reads is asked of the parser, by
  `plant_model.rule_reads()`, shared with the fit.
- **The gate and `output.max_level` are honoured at every step.** Rules that read nothing of the
  controlled reading are worked out once per step; one that reads the input `controls` names is
  worked out at each reading the plan considers, through the Step's `allowed` and `pricing`, with
  the answer shared by every option at that reading. The cap is applied as `staging.cap_ladder()`
  reads one: a rung above it is removed, and so is any mix that spends time on one. `max_level`
  is the controller's parsed rule, handed to the lookahead, so the slot is not parsed twice; the
  lookahead does not use `pid.setpoint`, which the process reads from the controller for
  `rule_setpoint`. **Rejected:** leaving `max_level` out of the plan as a guard in the present. A
  rule reading the controlled reading does have a value ahead, the predicted reading, and a plan
  that ignored the cap could not plan around one on grid carbon.
- **The steps run a cycle each up to the first boundary at least a whole step away**, then on
  fixed boundaries (`Lookahead._starts()`), so what runs now is committed only for as long as it
  runs. Only steps on boundaries are recorded, so each cycle's plan overwrites the last's.
  `Lookahead._commitment()` hands the planner what each long-minimum device must still hold.
- **An input naming a forecast field reads the base field's forecasts that lead time past each
  step**: what it will read when the step arrives. Its series therefore reaches that much less
  far, and the horizon accounts for it.
- **The horizon is the soonest end among the forecast inputs the plan reads**, from what is
  stored rather than what is configured, so a collector that has missed runs shortens it, and
  one that stopped long enough ago that every series ends before now is a `PlanningError`.
  `plan.horizon_hours` caps it, and is the only bound where the plan reads no forecast.
- **The gate is asked about every step** through `Gate.would_act()`, on a `Gate` of the
  lookahead's own, which reports and consumes no edge and leaves `extended` as it was: asked of
  the running gate, it would report edges that never happened. A step where the control would
  not act offers one option, its closing state (`commands_for(gate.closing_state())`), costed
  from what the devices draw there. **A closing state of `leave_unchanged` holds the last
  choice**: those steps are `Step(holds=True)`, and the planner treats a choosing step and the
  holding steps after it as one block (`planner._blocks()`), scoring and keeping the limits
  across the whole block, so the rung chosen before the control stops acting is the one that
  runs through the stretch. That choosing step is offered only what can be left in place
  (`Lookahead._can_be_left()`): whole rungs, and mixes whose stages differ only in driven
  devices, and of either only those a level lands on through `staging.bracket()`, since the
  choice is commanded as a level and of stages sharing one a level reaches only one. Which steps hold must be known before choosing, so where the gate
  reads the controlled reading it is a `PlanningError` (`Lookahead._open_by_reading()`), and
  `controls._check_plan_knows_what_is_held()` refuses that document first; both ask
  `lookahead.gate_reads_reading()`, so they cannot disagree. A plan whose
  first step holds has no choice to hold, and is a `PlanningError` too.
- **A rung's draw is the sum of its devices'** `power`, through `planner.draw()`; a driven
  device's value outside its table is a `PlanningError` naming the device.
- **Nothing is fetched.** Forecasts come from `inputs.history_points()`, the read the fit uses,
  one range query per input and collected lead time from three hours before now, bounded at
  `MAX_FORECAST_POINTS` and refused past it rather than truncated.
- **Nothing from the MCP layer is imported:** `tests/test_lookahead.py::TestTheModuleStandsAlone`.

## A control's plan in its cycle (`johomu/control_process.py`)

Where a control has a `plan`, `ControlProcess._plan()` runs in `_spend_window()` after the inputs
are gathered, and on every cycle it is made the plan decides the level the devices are commanded
to. This is what must not change and why.

- **The plan drives; the PID is the fallback.** A planned cycle commands the level of the plan's
  first step (`Lookahead.first_level()`) through `Controller.follow()`, which builds the window
  with the same `plan_window()`, cap and reachable ladder as a PID's demand and does not step the
  PID. The PID runs, through `Controller.step()`, only on a cycle no plan was made, towards
  `pid.setpoint`. **Rejected, in three attempts, keeping the PID in the loop under a planned
  setpoint.** 7.0 set the setpoint to the reading the plan expected a cycle ahead, stepped from
  the reading now, so wherever the plan ran nothing the PID held the reading where it was with
  whatever integral `pid.starting_output` gave it: a night of heating a plan had chosen not to do.
  Setting the plan's target instead, and seeding the integral from the plan's first step, still
  ran the heaters through a coast on an integral built while pre-heating; capping the integral
  while the plan coasted then left it at zero when the plan began to heat, building at `ki`, so
  the room sat below its floor for hours on a cold night (measured in closed-loop simulation).
  Each fix copied more of what the plan knows - how hard to drive the devices - into the PID's
  integral, which is two controllers making one decision. **Rejected: feed-forward plus a PID
  trim** (demand = plan level + PID), which brings back a setpoint anchored to the reading now
  and two loops reacting to one error.
- **The plan starts from the reading filtered by `model.noise`** (`plant_model.StateEstimate`, a
  steady-state Kalman filter; the reading itself without it), and its limits move in by
  `StateEstimate.backoff()`. Both are stored with the bias across a restart. **Rejected: learning
  the noise at run time**: a night of a slow plant's cycles is too few, so the fit measures it.
- **Integral action comes from a bias estimate**, not a PID: offset-free model predictive
  control. Each cycle's miss against the filtered prediction is turned into the constant rate
  that would have explained it (`plant_model.rate_offset()`, the inverse of what a change to `model.constant`
  does to `PlantModel.step()`), and folded into `plant_model.BiasEstimate` with a weight of the
  cycle's share of the time constant. The process plans and predicts with the model corrected by
  it (`_planning_model()`), so what it integrates is what is still unexplained and it settles
  where the corrected model predicts the plant. Learned wherever there is an error to learn from,
  planned cycle or not. **From the filtered miss, not the raw error**, or a filter that leans on the
  model trusts a wrong one until the bias learns. The time constant is `plan.bias_hours`, else the model's own,
  `1 / |model.self|` (`bias_hours()`), so a fast plant corrects in minutes and a slow one over
  hours with nothing set; one hour where the model has no time constant. Bounded by what every
  device at full output could move the reading by (`bias_bound()`), not by `model.constant`,
  which may be near zero in a model carrying its drift on an input.
- **The bias is kept, unlike the PID's integral.** An integral is a demand, right for the stretch
  it was earned in, and a stale one drives the devices directly, so a hold longer than
  `RESUMABLE_HOLD_SECONDS` drops it and a restart resumes it only within `RESUMABLE_CYCLES`. The
  bias is how far the model is off this plant, which mostly holds from one night to the next, and
  a stale one only nudges a plan that still starts from the measured reading and still keeps its
  limits. So it is held through any idle gap - `acting.period.also_when` can bring a control in at
  any moment - and resumed after a restart however old (`TransitionLog.bias_state()`, its own
  `bias` section, written with the loop state each cycle), judged only by its fingerprint,
  `controller.bias_fingerprint()`: the loop's own fingerprint less the PID section, less the
  plan section, since gains, setpoint, limits, cost, step, horizon and
  `bias_hours` change what is chased or how fast, not what the model gets wrong, and less every
  parameter but those `controls` names, every input but those the model and `controls` read, a
  device's `power`, and `output.max_level` and `output.cycle_seconds`. Limits are usually written as a parameter (a
  `floor` that `plan.lower` reads), so keeping every parameter made the commonest tuning edit
  discard the bias. Exclusion rather than inclusion, for the reason `Controller.fingerprint`
  gives. Not learned while idle: the
  error is measured only between consecutive acting cycles, and an idle control's devices may be
  in a state it did not choose. The model's pending expectation is stored with it, so a restart
  between two cycles still learns from the next one's error.
- **The plan offers only what the devices can do.** A mix is time-shared within each cycle, so
  `Lookahead._rungs()` drops a mix whose shorter share of a cycle is less than the
  `staging.minimum_transition()` of the switched devices changing between its rungs - the rule
  `plan_window()` collapses it by - and the first step offers only rungs that leave each device
  still inside its minimum where it is (`Lookahead._leaves()`, from the same `frozen` and states
  the window is planned from), all rungs where none does, as `reachable_ladder()` returns.
  Without this, the plan chose levels the window then refused, and planned the rest of the night
  from a level that never ran.
- **The PID takes over from the plan's last level.** `follow()` holds the PID at the level it
  commanded, its `_held` stamped now and marked as the plan's, so the next `resume()` hands that
  level back as the integral where the plan stopped recently (`started_from` `plan`, said once
  at INFO by the first PID step), and the PID starts as it would without a plan where the plan
  stopped longer ago than a hold may be resumed from. `capture()` stores it as the integral, so
  a restart hands over too.
- **No plan never means no control.** A `PlanningError` (no model, forecasts too short or ending
  before now, the deadline passed) or a `SourceConnectionError` reading the forecasts leaves the
  cycle to the PID on `pid.setpoint`, exactly as a control without a plan, and records `planned`
  false. A `RuleEvaluationError` from `controls` still fails the cycle, as it would without a
  plan, and a `ConfigError` still stops the control. A first step that runs the state the
  devices are left in, which only a gate reading the reading can produce while the cycle acts,
  has no level to command, so the PID decides that cycle.
- **Said through the process's `RepeatingProblem`**, under one key: once when planning stops,
  again when the reason changes, once when it resumes. Rejected: a text field holding the
  reason in the record, which would be a log kept in InfluxDB.
- **And kept for `get_control_state`** by `_report_plan()`, every cycle the planner runs, in the
  `plan` section of the control's `TransitionLog` file, written with the loop state that follows
  (so a cycle that fails between the two leaves the last report, its age showing it): `planning`, `reason`, `since` (when the state
  or its reason last changed, by the same identity the log line uses), `last_planned_at`,
  `reaches` and the `document_digest()` it was written under. Nothing in the control reads it
  back. The MCP tool passes each value on only where it has the type written, and cuts a long
  reason and says so, because the file is hand-editable and the result reaches a model; it
  digests only a document that validates, since a hand-edited one can hold mixed key types the
  digest cannot sort. The bias half is passed on beside it as `plan.model_bias`, judged against
  `bias_fingerprint()` as the control judges it.
- **Each controller's terms are recorded only on the cycles it decides.** A planned cycle has no
  PID terms or gains (`StepTerms` carries None, and `ControlRecord.write()` leaves them out),
  since a shadow PID's numbers beside a level it did not choose would mislead anyone tuning it. It
  records `model_bias`, `estimate` and `backoff` (with a limit), and `rule_setpoint`, what the
  PID would aim for. How long planning took is logged, not recorded: a plan that runs out of its
  allowance at ERROR, one past `PLANNING_WARNING_SHARE` of it at WARNING, each once while it
  lasts with the reads' and the planning's seconds, since only someone acting on it needs it. A rule that
  cannot be evaluated leaves `rule_setpoint` out and is said once, rather than failing a cycle the
  plan decides.
- **A planned cycle's setpoint is where the plan wants the reading, whatever it can do now**
  (`planner.cheapest_hold()`), as `pid.setpoint` is: the reading cheapest to hold, limits first,
  costed with every rung so no gate, cap or held device moves it; ties go to the edge the devices
  push from, so a warm-enough room sits above it. While the plan pushes, the most demanding
  step target until it next pushes (`Lookahead._setpoint()`), so the setpoint rises above the
  reading when heat is bought for an hour ahead. `shortfall` says it is out of reach;
  `predicted` (`Plan.next_reading`) is where the reading will get to. Neither is chased: the plan
  commands a level. **Rejected:** only readings the devices can hold, which recorded an
  unreachable floor as full power's reach; no setpoint where there is no answer, which reads as
  unchanged; `predicted` in its place, two meanings in one field; 7.1's target, a permission on
  some cycles and a prediction on others; the first step's target alone, which sat below the room
  while heating for a clearer hour; ties to the nearest reading, which followed the room all day;
  a per-step target in `control_plan`, which shows the aim only beside a graph of the future.
  With them go `shortfall`, `shortfall_in` (a lead, since InfluxQL cannot subtract `time`),
  `plan_cost`, `plan_penalty` and a log line when a shortfall starts or stops; `shortfall` and
  `backoff` only with a limit. Only `pid.starting_output` reads `setpoint`; `output.max_level`
  may not.
- **Before a stretch the devices are left unchanged through, the plan's rung for it is
  commanded.** `Lookahead.level_to_leave()` gives the level of the rung the step before the first
  holding one chose, where that is the present step, or where the next cycle will not act
  (`Lookahead.closes_before()`, with this cycle's bindings and every clock input at that moment,
  as a plan step takes them) and that step has begun by then; otherwise the first step's level.
  The second case exists because the gate is asked only at each step's start: a period ending
  between two of the plan's fixed boundaries, beyond its one-cycle steps, holds from the next
  boundary, so the last cycle that acts may come before the step that chooses.
- **`prediction_error` is against the corrected model, from what was commanded.** Before each
  window `_expect_next()` steps the corrected model from that cycle's reading and inputs with what
  the devices are told to do over it (`staging.device_windows()`), and the next cycle records its
  reading minus that, only where it lands within `PREDICTION_TOLERANCE` of a cycle of the time
  expected. A window that fails part way clears it, since the devices did not then do what it was
  stepped from. **Rejected: measuring against the plan's own expectation**, which 7.0 recorded as
  `predicted`: that measured the window not following the plan as well as the model being wrong.
  Recorded on cycles without a plan too, wherever there is a model.
- **A restart is as transparent as it is for the PID.** The plan carries nothing between cycles;
  the bias, the model's pending expectation, the filter's prediction and unabsorbed error, and the
  level last commanded are stored as above. As
  for every control, the process asserts its starting state before the first cycle, which mid
  period is the safe state, so a restart switches the devices to it once; a device's minimum then
  holds it there as it would after any switch.
- **Planning has `PLANNING_SHARE` of a cycle, the forecast reads included**, because both run
  before the window's first command and delay it by as long as they take. The deadline is set
  before the reads and checked before each read and through the planning, all on the process's
  own clock, so reads or planning that use the allowance leave no plan rather than a late one. A
  read under way cannot be stopped, so the delay can exceed the allowance by one read's request
  timeout at most. Planning time grows with the number of steps and the pieces each carries;
  `tests/test_planner.py::TestTiming` prints the figure for a day of quarter-hours.
- **A planning failure's reason is said once while it lasts**, identified without what moves every
  cycle: addresses, durations and timestamps, as for every repeating problem
  (`without_moving_detail()`), and
  the planner's own step times, step counts and reach (`_PLAN_MOVING`). Named one by one, because
  any other number - a status code, a digit in an input's name - may be the reason itself.

## The control rule language (`johomu/rules.py`)

A control's setpoint, cap and gate are expressions - hold the conservatory at the greater of the
user's target or dew point plus five, cap the heaters when grid carbon is high, run only while
it is cold outside - and they arrive from a file an MCP client can write.

**Parse them; never evaluate them as code.** The grammar is arithmetic over numbers and nothing
else: no strings, no attribute access, no indexing, no assignment, and no calls beyond a fixed
table of five. There is no path from a rule to an object, an import or the filesystem because
the language cannot express one, which is a stronger position than a deny-list somebody has to
keep complete. `simpleeval` and `asteval` were rejected for that reason: both evaluate a subset
of the Python AST, a far larger surface to defend.

Precedence is Python's - `or` < `and` < `not` < comparison < `+ -` < `* /` < unary minus -
because anyone writing a rule already has that order in their fingers, and a language that
looked like Python but bound differently would be worse than one that looked nothing like it.

- **Truth is a number.** A comparison yields 1.0 or 0.0, `if` treats non-zero as true, and a gate
  is true when it evaluates non-zero. `and`/`or` return 1.0 or 0.0 rather than one of their
  operands as Python's do, so a non-truth value cannot leak out of a gate into a sum.
- **`and`, `or` and `if` short-circuit**, so a rule can guard its own arithmetic:
  `divisor != 0 and total / divisor > 5` never divides by zero. (`not` is unary, so there is
  nothing for it to skip.)
- **Length and nesting depth are bounded.** Recursive descent makes nesting depth stack depth:
  unbounded, a few thousand opening brackets exhaust the interpreter and raise `RecursionError`,
  which is not a `RuleSyntaxError` and so escapes as a crash rather than a report about a bad
  rule. `MAX_NESTING_DEPTH` is measured rather than picked - about ten frames per level against
  a default limit of 1000 - and
  `tests/test_rules.py::TestBounds::test_a_rule_at_the_nesting_limit_still_parses` holds it, so
  a future interpreter spending more frames per level fails CI rather than a control process.
- **Comparisons do not chain.** Python reads `a < b < c` as a chain and C reads it as
  `(a < b) < c`; both are defensible and they disagree, so it is refused with a message naming
  the `and` form to write instead.
- **Names resolve when the rule is parsed**, against what the control declared, so an undeclared
  name is a `--check-config` failure rather than a surprise at three in the morning. A rule does
  **not** decide what gets fetched: `gather()` reads every input the document declares, whether a
  rule mentions it or not, so an input no rule reads is still fetched and a stale one fails the
  whole cycle - unless it has a `fallback`, which `gather()` substitutes for a
  `RuleEvaluationError` or `SourceConnectionError` and never for a `ConfigError` or a
  `NeverWrittenError`. The second is raised by `inputs.read_input()` where a read found no point
  at all and the measurement's field keys do not include the field - most likely a misspelling,
  so a fallback must not hide it. It subclasses `SourceConnectionError`, so the cycle fails and
  is retried rather than the control stopping. A `clock` input
  is answered in `gather()` from `schedule.clock_reading()`; a forecast field and a `difference`
  are read in `inputs.read_input()`, the forecast never live. A `Rule.referenced` set existed
  for a while and nothing ever read it; it was removed rather than left looking load-bearing.
- **A planner binds a rule to a step's inputs once** (`Rule.bind()`), folding every part that
  does not read the reading into its value, since it evaluates a penalty or price many
  times per step. A part that fails to fold is kept to fail where and if the rule reaches it, so
  the bound rule gives exactly the unbound one's value or error; `TestABoundRule` checks that
  over generated rules. **Rejected:** compiling the folded tree to closures, a second
  implementation of every operator's semantics to keep in step.

Keep `RuleSyntaxError` and `RuleEvaluationError` distinct. `RuleSyntaxError` is a `ConfigError`:
the rule is wrong and waiting will not fix it. `RuleEvaluationError` is not: the rule is fine and
*this evaluation* could not produce a value, which the control's fail-safe handles.
