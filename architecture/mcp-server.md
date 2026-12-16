<!-- Architecture note: implementation detail for contributors and assistants.
     Not user documentation - see README.md for that. -->

# MCP server internals

Deep detail behind the MCP server summary in [../AGENTS.md](../AGENTS.md). Read this before
changing anything under `johomu/mcp*.py` or `johomu/mcpserver.py`.

## What it is (`johomu/mcpserver.py`)

The optional remote MCP server (5.0) is not a `DataHandler`. It is this project's first
inbound-network-facing component: a Streamable-HTTP server on the official `mcp` SDK's `MCPServer`
(`FastMCP` before the SDK's 2.0 rename) with a built-in OAuth 2.1 authorization server, run in its
own daemon thread with `anyio` inside it. Nothing else in the synchronous codebase changes.
`johomu/cli.py`'s `maybe_start_mcp_server()` starts it, skipped in `--print`/`--dump`.

It is enabled iff both `mcp.user` and `mcp.password` are set - credentials-present is the
enablement mechanism, and one without the other is a `ConfigError`, via
`mcp_block_errors()`/`mcp_enabled()` in `johomu/general.py`.

`mcp.disabled: true` forces it off and skips the coherence check entirely. That override exists
because blanking the YAML fields cannot reach a coherent disabled state once the password has
migrated to systemd-creds - the stored credential is substituted at load time regardless of what
settings.yaml says - and it doubles as a credential-independent kill switch for troubleshooting.

## Bind address and public URL

Bind `mcp.bind_address` (default `127.0.0.1:8420`) in plain HTTP. `validate_settings()` refuses the
any-interface wildcards (`0.0.0.0`/`::`) *and* any globally-routable public IP literal outright,
with no override: plain-HTTP OAuth on a public interface is never valid, and TLS termination
belongs to the user's reverse proxy. Loopback and private addresses are allowed, since the proxy
may run on another host; a non-IP hostname cannot be classified without a DNS lookup, so it is
allowed with a WARNING.

Build the OAuth issuer and discovery metadata and the login-page redirects from `mcp.public_url` -
required when enabled, and must be `https://` - never from the bind address. The SDK's
DNS-rebinding protection stays enabled with the public hostname allowlisted, because a
reverse-proxied request carries the public Host header and the SDK's localhost-only default would
reject it.

## Tokens are bound to this server's resource (RFC 8707)

Every access token is stamped with `resource_server_url`, and the SDK's bearer middleware refuses
one issued for anything else - so a token obtained here cannot be replayed against another
resource, and one obtained elsewhere cannot be presented here.

**Compute that URL once** in `build_mcp_server()` and hand it to both the provider and
`AuthSettings`. Two spellings of the same URL, a trailing slash apart, would mean nobody could
connect and nothing would say why.

The check was off by omission until the mcp 2.2.0 bump warned about it. 2.2.0 also makes it the
default in 3.0 wherever `resource_server_url` is set, at which point a server that had not stamped
its tokens would refuse every token it had itself issued - so stamping and enabling are one change,
not two.

*Accepted limitation:* a client asking for a different resource is not refused at the authorization
endpoint, it is issued a token for this one. This server protects exactly one resource and can
honestly assert no other, and keeping the URL comparison in a single place - the SDK's middleware -
is worth more than refusing earlier with a second copy of the matching rules that could disagree.

## OAuth storage and login

`JohomuOAuthProvider` + `OAuthStateStore` persist dynamic client registrations and refresh
tokens across restarts in `mcp.state_file` (default `mcp-oauth-state.json` beside settings.yaml,
the one path the packaged service's sandbox guarantees writable), written atomically at 0600, with
refresh tokens stored as SHA-256 hashes only. postinst restarts the service on every upgrade, so
in-memory-only state would break the Claude connector on every unattended upgrade.

Access tokens are in-memory with a 1 h TTL; a restart invalidates them and the client recovers
silently via refresh. The SDK's token endpoint does PKCE, expiry and client-binding verification
itself - the provider only stores, loads and issues.

The login page (`/login`, via `MCPServer.custom_route`) is the resource-owner step, gated on
`mcp.user`/`mcp.password` with a constant-time comparison and single-use unguessable transaction
ids minted by `authorize()`. `LoginThrottle` gives an address a 300 s lockout after 5 failures, WARNING
logged. Behind a reverse proxy every request carries the proxy's address, so the lockout is
effectively global - intended behaviour for a single-user login page, not a limitation.

## Derive transport options from one builder

`app_options()`/`run_options()` are per-*run*, not per-server. mcp 1.x took
`host`/`port`/`streamable_http_path`/`transport_security` on the server constructor, so every app
derived from a built server inherited the DNS-rebinding allowlist. 2.x takes them on
`run()`/`streamable_http_app()`, which means a call site that forgets `transport_security=` silently
gets the SDK's localhost-only default and rejects every reverse-proxied request.

So every call site including the tests derives from one canonical builder, and
`TestTransportOptions` asserts the two builders stay in step and that every key they emit is
accepted by the SDK's signatures. A renamed SDK keyword would otherwise surface as a `TypeError` at
service start rather than in CI.

## Dependencies and credentials

`mcp-password` is in `CREDENTIAL_FIELDS` like every other secret. Its `PLACEHOLDER_VALUES` entry is
deliberately the empty string, because empty-means-disabled is the block's enablement mechanism and
`--remove` reverting to `""` is exactly the disabled state.

Import the `mcp` SDK only inside `johomu/mcpserver.py`, lazily and gated on `mcp_enabled()`, like
`paho-mqtt` in the MQTT transport. Unlike paho it is **not** pure Python: its chain needs
`pydantic_core`, `rpds-py`, `cffi` and `cryptography`, all compiled with no fallback, which is what
the packaging section's compiled-wheel matrix exists for; the build fails loudly if a locked
version lacks a wheel for a supported minor or architecture.

## Write tools (`johomu/mcp_write.py`, `register_write_tools()`)

The server is read-only by default. A source becomes controllable only when it is both
`MCP_WRITABLE` - a class flag, Hue and Speedtest today - *and* the operator opts in with
`<source>.mcp_read_write: true`. `DataHandler.mcp_write_enabled()` tests `is True` strictly, and
`validate_settings()` rejects a non-bool, so a mistyped `"true"` fails loudly instead of silently
staying off.

- **Register nothing when no source is write-enabled.** No write tool appears on the advertised
  surface at all, rather than present-and-refusing, so the capability cannot be probed or bypassed
  when it is off.
- **Per collector, not generic.** Writes are heterogeneous - a Hue light takes
  on/brightness/colour, a Speedtest run takes nothing - so each writable source gets its own
  bespoke, well-described tools, wired by a per-source registrar in `_WRITE_TOOL_REGISTRARS` keyed
  by source name and gated per source. A write-enabled source with no registrar is logged and
  skipped, never a crash. Vendor logic lives on the source class as the read domain knowledge does;
  `mcp_write.py` only wires it up and owns the per-call handler lifecycle. This supersedes the
  earlier single generic `set_device_state`.
- Per-call handler and session lifecycle, and the `ToolParamError`-vs-`SourceConnectionError`
  split, match the read tools. The shared plumbing - `resolve_handler`, `close_session`,
  `configured_sources` - lives in `johomu/mcp_common.py`, which every tool module imports from
  rather than from each other. Log every applied write at INFO.
- This is the project's first device-control capability and gets a dedicated `/security-review`
  before the feature branch merges to `main`.

### Hue (`johomu/philipshue.py`): `hue_list_devices` and `hue_set_light`

`mcp_set_device_state()` resolves the target against the live device list from
`mcp_list_writable_devices()`, the write allowlist, which also reports each light's capabilities.
An unknown or ambiguous name is refused, never guessed, because actuating the wrong light is not
recoverable.

It is **capability-aware per capability**. Brightness, colour temperature and colour are
independent, since a Hue install spans white-only, colour-temperature and full-RGB tiers, and
asking a light for one it lacks is a `ToolParamError` naming the device rather than a silent no-op.

- Brightness 0-100% maps to the bridge's 1-254 `bri`. 0% is min-on, not off; off is `on=False`.
- `color_temp_k` converts to `ct` mireds and clamps to the light's reported range.
- `color` takes an `#rrggbb` hex or a known name and converts to CIE `xy`. `ct` and `xy` are
  mutually exclusive, so asking for both is rejected.
- Setting brightness, temperature or colour auto-adds `on=True`, because the bridge ignores them on
  an off light, unless `on` is explicitly false.

It `PUT`s to `/api/{user}/lights/{id}/state` over the collector's own session, auth and
`hue.insecure` TLS policy. The CLIP API returns 200 with a per-key success/error list, so a
bridge-reported error surfaces as `SourceConnectionError`.

### Multi-bridge Hue reads

`get_current_state` reports each bridge separately under `instances`, keyed by bridge host, because
two bridges can carry the same field name - a "Kitchen" per floor - and one flat map would silently
lose one. It is keyed whenever the source is instanced, even with a single bridge, so nothing
reading the payload depends on the bridge count; a single-*target* source keeps the historical flat
`fields`/`as_of` shape.

One failing bridge gets an `error` entry while the others still report `fields` - a partial answer
*with* its failure status. Only when every bridge fails is `SourceConnectionError` raised, since
then there is nothing useful to return.

**Scope a history read through the shared instance mechanism, never a Hue-specific path.** Hue sets
`MCP_INSTANCE_TAG = "host"`, so `query_history`'s `instance` scopes to one bridge exactly as it
scopes Speedtest to one collecting host: the handler is resolved *unscoped* and the filter applied
at the query. This replaced the older route, where `resolve_schema(instance=...)` added the tag through
`Hue.mcp_tag_filters()`. That override still exists and is still load-bearing - it is what forces
`Hue.bridge()` to resolve, so `resolve_handler` refuses an unconfigured bridge - but the read tools
no longer depend on it for scoping.

- **An unscoped Hue query reports per bridge rather than merging**, a deliberate reversal of the
  earlier span-everything default: two bridges can each hold a "Kitchen", so a merged series is a
  wrong answer rather than an estate-wide one.
- **The instance allowlist is the union of values present in the data and targets currently
  configured.** Discovered values alone would refuse a bridge configured but not yet collecting and
  would leave `query_history` disagreeing with `get_current_state`, which reads live from whatever
  is configured. Neither half suffices: a decommissioned bridge still has history worth querying, a
  new one has config but no data. `configured_instances()` supplies the configured half via
  `expand_sources()`, the same function the collectors use. The refusal message therefore says
  *accepted* values, never *recorded*: the union includes targets that have recorded nothing, and
  calling them recorded would state something untrue about the value offered as the alternative.

### Do not add a deprecation window to a tool parameter by reflex

`bridge` was removed outright rather than deprecated, and the reasoning generalises to any
model-facing parameter.

The compatibility rule about accepting a renamed key for a release exists for interfaces whose
*caller* persists across an upgrade - a settings key, a library signature, an emitted metric name.
An MCP tool schema is the opposite: the client fetches it with `tools/list` at session start, so
after an upgrade the next session already uses the new name and there is no stored caller to break.
An alias would have cost context on every session - which a tool description is explicitly a budget
for - to cover a window shorter than one conversation. It was never a documented parameter in the
README either.

Ask first whether the caller persists.

### Multi-bridge Hue writes

Both write tools cover every configured bridge via `resolve_handlers()` in
`johomu/mcp_common.py` - one handler per bridge, built from the same `expand_sources()` the
collectors use, so the MCP surface and the collectors cannot disagree about which bridges exist.

`hue_list_devices` labels each device with its `bridge` and reports an unreachable bridge under
`unreachable` rather than omitting it: a short list must not read as "no such light" when it means
"could not ask".

`hue_set_light` gains an optional `bridge`, and `_resolve_hue_target()` does the cross-bridge
arbitration. A device matching exactly one light across the estate acts without a bridge; a device
matching several is **refused** with every match named, since light ids repeat on every bridge - so
a bare id is ambiguous by nature - and names often repeat too.

Arbitration lives in `mcp_write.py` rather than on the class because it is about the *tool's*
parameters: each handler already resolves a device within its own bridge, and this only decides
which handler to ask. The write opt-in stays per *source* (`hue.mcp_read_write`), not per bridge -
one estate, one settings block, one switch.

### Speedtest (`johomu/speedtest.py`): `speedtest_run`

No arguments, via `mcp_trigger_run()`. It runs a test on the local host only - separate hosts run
separate processes with no listener, so cross-host triggering is not possible and this is kept
deliberately simple - and records it to InfluxDB best-effort, a failed write flagging
`recorded: false` rather than being fatal.

A class-level `_run_lock` in `get_data()` enforces one run at a time per host, shared between the
collector worker and the trigger, so a triggered run overlapping the scheduled cycle raises
`SourceConnectionError` rather than starting a second, mutually-skewing test.

Unlike Hue this controls no external device. `MCP_LIVE_STATE=False` still keeps the *read* path from
ever running a test.

## Keep the OAuth state in the systemd `StateDirectory`, not `/etc`

The service runs as `johomu` while `postinst` leaves `/etc/johomu` root-owned 755,
so `save()` can create neither the state file nor the `.tmp` its atomic write needs beside it.
Persistence then degrades to nothing with only a logged `PermissionError`, and because access tokens
are in-memory anyway the sole symptom is a connected MCP client re-authorising after **every**
restart.

That failure is invisible to both suites: a unit test asserting the resolved *path* and a packaging
test asserting the server *bound* both pass, and `save()` is deliberately non-fatal so nothing
raises.

`resolve_state_path()` prefers `$STATE_DIRECTORY`, the same shape as
`apply_credential_substitution()`'s `$CREDENTIALS_DIRECTORY`: set by systemd only for a unit that
declares the directory, so a source checkout or screen session - equally first-class here - finds it
unset and keeps the historical location beside `settings.yaml`. It is colon-separated when several
are declared, so only the first is taken. An explicit `mcp.state_file` still wins.

**Move the state rather than opening up `/etc`.** Giving the service user write access to the
directory holding `settings.yaml` and the credential store is the wrong trade. The packaging suite
asserts `/etc/johomu` stayed root-owned as well as that the service user *can* write the
state directory, probed as that user since root could write either way. `postrm` removes the
directory on purge, because systemd only does so on `systemctl clean`.

## Packaging (debconf + systemd)

The `mcp:` block is the third shared-infrastructure block after `influx:` and `mqtt:`, but gated on
its own `mcp-enable` boolean - asked at priority `high`, default no - rather than a source
selection, because the MCP server is an interface over all sources rather than a source.

When enabled, debconf collects `mcp-public-url`/`mcp-user`/`mcp-password`; `bind_address` is a
defaulted tuning field and is never prompted. `postinst` back-fills the `mcp:` section with
`--ensure-section`, since settings.yaml is never rewritten by an upgrade and the section is absent
on installs predating the feature, and requires public_url, user and a password - typed or already
in systemd-creds - all present before enabling. A partial `mcp:` block makes `load_settings()` raise
a fatal `ConfigError` that stops **every** collector, not just the server.

`public_url` and `user` are required strings that persist and pre-fill on reconfigure, like
`mqtt-broker-host`/`hue-host`; only the secret `mcp-password` is cleared after use, so password-only
rotation works - leave the pre-filled url and user and type just the new password.

The service is only (re)started at the very end of `postinst`, so only the final settings state
matters. On a failed password store: if no credential existed yet, a fresh enable, revert the
username, so enable-then-revert leaves a coherent disabled block; if one already existed, a
reconfigure, keep the previously-stored password and leave the working install enabled. Never
disable a running server out from under itself.

`hue.mcp_read_write` stays hand-edited, a tuning toggle that is never prompted.

The MCP server made this the first inbound-network-facing service, so the unit gained a conservative
hardening set: `ProtectKernel*`, `RestrictAddressFamilies=AF_UNIX AF_INET AF_INET6`, an empty
`CapabilityBoundingSet`, `SystemCallFilter=@system-service` and the rest.
`MemoryDenyWriteExecute` and a hand-rolled narrower syscall filter are deliberately omitted as
Python-fragile.

The OAuth state file lives in `StateDirectory=johomu` (`/var/lib/johomu`, 0700,
service-owned) and there is deliberately **no** `ReadWritePaths` at all: the daemon writes nothing
under `/etc`, so `ProtectSystem=strict` leaves the whole of it read-only to the service.

`test-packaging.sh` seeds the MCP answers in the fresh-install scenario, asserting public_url and
user land in settings.yaml and the password in the credstore and not in plaintext, and where real
systemd is present asserts the server actually binds `127.0.0.1:8420` under the full hardened
sandbox - the real test that the hardening and `LoadCredentialEncrypted` do not break the
network-facing server.

## Control tools (`johomu/mcp_controls.py`, `register_control_tools()`)

The tools come in two tiers behind two switches.

**`controls.enabled` registers the read tier**: `list_controls` for what is stored and what is
running, `get_control` for one document as held on disk, `get_control_state` for what a running
control has since worked out, `get_control_devices` for each device's share of a period,
`fit_control_model` for a model of the plant fitted from the recorded history, and
`get_control_schema` for the document format itself. **`controls.mcp_write` then adds the write tier**: `save_control`,
`set_control_enabled` and `delete_control`.

**Neither switch implies the other, and `control_writes_enabled()` requires both.** Running the loops
an operator wrote is not the same act as handing a model authorship of them, and an authored control
actuates devices unattended for as long as it exists - a larger grant than a collector's
`mcp_read_write`, which permits an action now where this permits a standing rule that keeps acting.
Both are read with a strict `is True`. The predicate checks both rather than only its own key: one
that half-answers its own question is one a later call site gets wrong, in the direction of granting
a capability.

**`get_control_state` points at the record rather than repeating it.** Its `history` field
names the `controls` source and the control as its instance where `controls.db` is set, and the
setting where it is not. The record is written by the control processes, not collected, so it is
absent from `sources:` and nothing else in a control's result would lead a caller to it; reading
it is `query_history`'s job, which already carries the field meanings, so a second reader here
would only be a second thing to keep in step. **Its `plan` is the exception**: why a plan is not
being made reaches no record, only the service log, so the control process keeps its planner's
last report in its own state file for this tool to read (see runtime.md). **A tool that may not
be registered is named in a result, not a description**: `history` names `fit_control_model`
only where `controls.db` registers it, and the fit's `apply_with` names `save_control` only
where `controls.mcp_write` does, since a description is fixed whatever the settings.

**`get_control_devices` is registered only where `controls.db` is set**, since without the
record every call could only refuse; the refusal stays for a settings file edited after
startup. **It summarises in InfluxDB rather than returning a series.** A day of
one-minute cycles is 1,440 points a device, and what tuning the ladder needs from them is a few
figures each, so two aggregate queries grouped by `device` and `parameter` do the work: one of
totals, and one counting held cycles, because InfluxQL cannot aggregate a boolean and a filter on
it can. Grouping by `parameter` keeps a device an edit moved to another scale from being averaged
across both. The device measurement is not a source of its own for `query_history`: its instance
axis would be two tags, and the read layer has one. Both queries are run against real InfluxDB 1.8
and 2.7 servers in `tests/integration/test_control_devices_influxdb.py`, which is the only evidence that the
InfluxQL is accepted - the unit tests answer from a list.

**`fit_control_model` is registered only where `controls.db` is set**, for the same reason, and
does its work in `johomu/plant_model.py`, which imports nothing from the MCP layer so a
control process can step the same model; read the plant model section of
[runtime.md](runtime.md) before changing either. It reads the cycles, the device points and each
input's history itself rather than through `query_history`, because it needs every point of
several series aligned step by step, not a page of one.

**Register each tier only where its switch is true.** A capability that is switched off should be
absent from the advertised surface rather than present and refusing, because a tool a model can see
is a tool it will try.

Reading is deliberately not behind the write flag. A control document holds no secrets, and gating
"what is this install controlling, and is it running" behind the switch that permits changing a
heating loop would mean nobody could look without also granting that. The same applies to
`get_control_schema` despite its reason for existing being to serve writing: an installation where
nothing may write controls can still be asked for a document to paste in by hand.

**Absence cannot explain itself, so `get_control_schema` reports the write state.** With the write
tools unregistered a model cannot tell "this installation has not enabled writing" from "this build
cannot write controls" - the tool list is identical and the likely guess is wrong. So the schema
result names `controls.mcp_write`, the settings file in effect and the directory a document would go
in by hand, and that advice is conditional on a supervisor existing, because there is none when
nothing was supervisable at startup - which is exactly the state an install with no controls yet is
in, and exactly the person being told how to write their first one.

**`save_control` is not idempotent, deliberately.** A second save with the same document requests
another reload, and a reload stops a running control, makes its devices safe and starts it again -
so repeating the call moves heaters. `set_control_enabled` is idempotent for the opposite reason: it
returns early when nothing would change. Validation lives in the tool layer rather than in the store,
which writes what it is given on purpose, and a rejected save writes nothing - so the control that
was there keeps running the document it already had. Replacing a control reports which sections
changed and which of those decide which devices are commanded and when, because a whole-document tool
cannot otherwise tell a caller it rewrote a stage ladder it meant to leave alone.

**Pass the supervisor in to `build_mcp_server()` rather than looking it up.** It runs in a thread of
this same process, so reading it is an ordinary method call - but it is read from the MCP server's
thread while the supervisor's own thread mutates it. `Supervisor.status()` therefore returns an
immutable snapshot under a lock rather than a view of the live `Child` objects. The lock covers the
children mapping gaining or losing a key and nothing else: a status reader seeing a counter a moment
late is reading a report, while a mapping resized underneath it is a `RuntimeError`.

`None` for the supervisor is a **third answer**, not "not running". The server can run with controls
switched off, or with every stored control unusable, and `list_controls` reports `running: null`
there - a caller told a control is stopped when nothing was ever asked would go looking for a crash
that never happened.

`get_control_schema` builds every part from the constant that governs it: `CONTROL_KEYS` and
`CONTROL_KEY_HELP`, `REQUIRED_CONTROL_KEYS`, `CONTROL_RULE_SLOTS`, `BUILT_IN_SAFE_STATES`, and the
parser's own `FUNCTION_ARITY`, `KEYWORDS`, `OPERATORS` and bounds. A description of a format
maintained separately from the format is wrong the first time somebody changes the format and does
not think to look - and this one is handed to a client that then writes a document from it.

Sources offered there come from `configured_sources()`, the same list the collectors run, because an
input is read from stored data: a source nothing collects has nothing to read, and offering it
describes a different installation.

## Collector-settings tools (`johomu/mcp_collectors.py`, `register_collector_tools()`)

`get_collector_settings` is always registered; `update_collector_settings` only where
`collectors.mcp_write` is exactly `true`. The opt-in is a section of its own in `settings.yaml`,
and `settings_split` classifies the `collectors` section as fixed because it does not know it,
which is the direction it fails in.

**The boundary is the storage, not the tool.** The service writes only `collectors.yaml`, and
everything a credential travels to, and every opt-in, is in `/etc`. The tool refuses a change
naming a fixed setting (`misplaced(changes, COLLECTOR)`) so the caller hears why, but a file it
wrote with one would be refused at startup anyway. Reading is bounded the same way: the read tool
returns `split(stored)[1]`, so a fixed setting pasted into `collectors.yaml` by hand is named and
its value never returned. Do not return the merged settings from either tool: they hold the
credentials after substitution.

**A change is a merge patch (RFC 7396) on the stored file**, checked whole before it is written:
`load_settings(collectors=candidate)` runs every startup check on the merged result, then nothing
left to collect is refused, then the stored controls are validated against it. A control already
invalid under the settings in use does not block every change: the problems are compared one by
one (`stored_control_problems()`), and only one the change adds refuses it. The
write is a temporary file renamed into place, under a lock, since two changes checked against the
same file could each pass and the second would undo the first.

**Applying it is the pool's job.** The tool asks `WorkerPool.request_reload()` and waits up to
`RELOAD_WAIT_SECONDS`; `in_effect` reports the outcome. If the pool refuses, the old file is put
back, so the stored settings never describe something that is not running. Without a pool (sources named
with `-s`, which override `sources:`) the change waits for a restart, and the result says so. Comments in the
file are lost on the first write, an accepted limitation: PyYAML does not keep them, a
round-tripping YAML library is a dependency for one file, and the header points at
`example_collectors.yaml`, which documents every setting.

**The MCP server follows a reload rather than restarting with it.** Registration happens once,
so the tools read settings through a `LiveSettings` mapping that `McpServerRunner.on_reload()`
swaps a whole generation at a time; a call reading several keys takes `snapshot()` first.
Every reload builds a candidate server, because what is offered follows more than `sources:`:
`readable_sources()` adds a forecast's source through `forecast_hours` and the side sources
through `charging_slots`, and a shortcut naming the settings that matter goes stale when one
more does. What the build logs is held back (`_HeldLogs`) and logged only if the candidate is
used. Its `advertised_surface()` is compared with the running server's, or with a replacement
already waiting, and only a difference replaces it: the runner tells uvicorn to stop after `REBUILD_DELAY_SECONDS`,
so the reply to the call that caused it goes out first, and the next `serve_once()` serves the
candidate. Sessions drop and clients list the tools again on reconnecting. Removing a resource
in place is not possible: the SDK's resource manager has no removal, and per-session list-changed
notifications would leave the other sessions stale.

**The OAuth provider carries over**, so access tokens, login transactions and the login throttle
survive a rebuild, and a reconnecting client needs no new login.
`tests/test_mcpserver.py::TestARealServerIsReplaced` checks this on a real port. Uvicorn is run
directly, as `MCPServer.run()` runs it, so the runner holds the server it must stop, with
`timeout_graceful_shutdown` so open event streams cannot hold a rebuild up.

## Read tools (`johomu/mcp_read.py`, `register_read_tools()`)

`list_sources`, `list_fields`, `query_history`, `get_current_state`, `get_data_range` and
`get_documentation` expose each configured collector's live and historical state, domain-aware
rather than as a raw passthrough. `read_logs` reads the service's own recent log; how it is kept is
in [runtime.md](runtime.md), "Each process's recent log".

Keep the read mechanics in `mcp_read.py` and the per-source domain knowledge on the `DataHandler`
subclasses as class attributes - `MCP_MEASUREMENT`, `MCP_TAG_FILTERS`, `MCP_INSTANCE_TAG`,
`MCP_FIELD_METADATA`, `MCP_DESCRIPTION` and `MCP_LIVE_STATE` - so there is no parallel schema to keep
in step. `ReadSchema`/`build_schema()` combine those with a live field set.

### The controls' history is read like a source, without being one

`readable_sources()` in `mcp_common.py` is `configured_sources()` plus `controls` where
`controls.db` is set, and it is what the read tools, the resources and
`resolve_handler(s)` check a name against. `_construct()` builds a `ControlRecord` for that name,
since `get_class()` knows only collectors. The write tools and `get_control_schema` keep
`configured_sources()`: the history is neither writable nor a control input.

The record's instance axis is its `control` tag, discovered rather than configured, which is the
Speedtest shape rather than Hue's: `controls` is not in `INSTANCED_SOURCES`, so
`resolve_handler(instance=...)` refuses it and `query_history` scopes with a query predicate.
`MCP_LIVE_STATE` is False, so `get_current_state` reads each control's last point.

All of that is exercised against real InfluxDB 1.8 and 2.7 servers in
`tests/integration/test_controls_history_mcp.py`, through the MCP server as built: the history
listed as a source, its fields and their meanings discovered from what the record wrote, a read
scoped to one control, each control's latest cycle, and every panel query `suggest_dashboard_panels`
suggests run on the server with Grafana's two macros substituted, one series per control. The unit
tests reach none of it, because field and tag discovery need a server that answers `SHOW` queries.

### So are the controls' plans

`readable_sources()` adds `controls_plan` beside `controls`, under the same `controls.db`, and
`_construct()` builds a `PlanRecord` for it (in `control_record.py`, beside the `ControlRecord`
that writes the plans). It reads `control_plan` with `control` as its instance axis, as the history
does. Its newest points are a plan's last steps, hours ahead, so it carries `MCP_FORECAST` and
`register_resources()` gives it a schema resource and no state one, exactly as a forecast;
`MCP_FORECAST_KIND` and `MCP_FORECAST_BESIDE` let the refusal say what it holds and what to compare
it with. Which sources have no state resource is decided by that same `MCP_FORECAST`, through
`handler_class()`, so the resource and the refusal cannot disagree. The `input_<name>` fields differ
per control, so `mcp_field_metadata()` reads the measurement's field keys, best effort as Hue's
does, and **describes each by its exact key**: `metadata_for()` falls back to the longest `_`
suffix, and an input named `price` would otherwise be described as the step's price.
`get_documentation` reads the class attribute, and lists the fixed fields only. Exercised against
real servers in `tests/integration/test_control_plan_influxdb.py`.

### Forecasts are read the same way

`forecast_sources()` names `<source>_forecast` for each configured source whose class has a
`FORECAST_HEADER` and whose section switches something ahead on (`collects_ahead_for()`: lead
times with `forecast_hours`, or published values with the class's `PUBLISHED_SETTING`, Octopus's
`rates_ahead`), and `readable_sources()` adds them.
`_construct()` builds a `ForecastRecord` on the collector's own section, so it reads the database
the collector wrote to; its measurement comes from the header, and its field metadata is built
from the configured fields and lead times, or from the published fields under their own names,
with each base field's unit from the collector's
`MCP_FIELD_METADATA` or `FORECAST_UNITS`. Being instance attributes, they reach
`get_documentation` too, which reads `MCP_FIELD_METADATA` without a round trip.

`MCP_FORECAST` is True on it, and `current_state_result()` refuses it through
`_refuse_a_forecast()`: the latest point is the furthest ahead the forecast reaches. For the same
reason `register_resources()` gives it a `schema://` resource and no `state://` one. `query_history`
reads past forecasts beside the actuals unchanged; a future range needs an explicit ISO end, since
relative ranges only look back. A control does not name `<source>_forecast`, which is not in
`configured_sources()`: it names the forecast field on the forecasting source itself, and
`johomu/inputs.py` reads it from the forecast measurement, where `validate_control_sources()`
has checked it is collected. See `CONTROLS.md`, "Reading a forecast".

### So are side measurements

A class's `SIDE_MEASUREMENTS` (Octopus's dispatches) are offered as `<source>_<key>` by
`side_source_names()`, where the switch each names is on. `side_record_class()` makes one
`SideRecord` subclass per side measurement, because `handler_class()` callers read class
attributes without building a handler, and `MCP_FORECAST` differs between them: True for the
current plan and its revisions, whose newest points are in the future, False for the completed
dispatches. A control names the field on the source itself, and `validate_control_sources()`
names the source to use where one is named as MCP names it (`_forecast_source_hint()`).

**The revisions are not an instance axis.** Each revision is its own series under an `issued`
tag, and `MCP_INSTANCE_TAG` would list every issue time as an instance in the schema, growing
without bound. Every revision point carries `issued_at` as a field instead, so rows of different
revisions read back by `query_history` can be told apart.

### A tag is either a constant to pin or an axis to enumerate

They are different attributes and confusing them gives wrong answers.

`MCP_TAG_FILTERS` pins a tag to one value to disambiguate a source within a shared measurement. It
is a class constant and so cannot vary per instance, which is why MyEnergi no longer uses it: see
`mcp_tag_filters()` below. `MCP_INSTANCE_TAG` names the tag separating *producers* within one source's
measurement - something to enumerate, scope by, and report per value.

Having only the first is what made a two-host Speedtest install give wrong answers: both hosts'
points came back interleaved in one unlabelled series and `aggregation="mean"` averaged across them.
Grafana honoured the dimension all along; the MCP layer flattened it. It is set on `Speedtest`
(`host`), and deliberately per source rather than as one global "collector" tag, because the axis
means different things - a collecting host, a bridge, a lock, a device - and most sources genuinely
have one producer.

- **`discover_tag_values()` is the exact analogue of `discover_measurement_keys()`.** `SHOW TAG VALUES`
  gives the live half of the allowlist an `instance` argument is validated against, so a value that
  is neither written nor configured is refused rather than answered confidently with nothing.
  **Discovered *and* configured, and for a shared measurement configured only** - see the union rule
  above: a host that started reporting yesterday is queryable today with no config change, while a
  configured target that has not reported yet is queryable too, and for the MyEnergi trio discovery
  is skipped entirely because a discovered `device` label cannot be attributed to one of the three.
  Verified identical on real InfluxDB 1.8 and 2.7's v1-compatibility endpoint - worth checking,
  since that same endpoint reports bucket retention as `0s`.
- **Payload shape depends on the source, never on how many producers it happens to have.** Scoped,
  or a source with no axis, returns flat `points` as before; unscoped on a source with an axis
  returns `instances` keyed by value, keyed even for a single producer - the same reasoning as Hue's
  per-bridge map. Never merged: two hosts' ping in one unlabelled list is a wrong answer, not a
  partial one.
- **`LIMIT` applies per series once a query groups by a tag.** Verified: `LIMIT 2` across two hosts
  returned two rows each, not two in total. Left alone, N producers would multiply
  `MAX_RESULT_POINTS` and the response cap would stop capping anything, so the limit is divided
  across the known producers and reported as `limit_per_instance`, not `limit` - a caller comparing
  it with the figure they passed would otherwise be misled.
- **The axis is not `INSTANCED_SOURCES`.** That names a collector *work unit* - a Hue bridge with its
  own credentials and worker - and would reject Speedtest, whose hosts are separate processes: the
  axis exists in the data without the collector having any notion of instances. `query_history`
  therefore carried both `bridge` and `instance` until the shared parameter unified them.
- **The `collector_status` heartbeat takes its extra tags from the source**, via
  `DataHandler.heartbeat_tags()`. An instanced source tags its bridge; `Speedtest` tags the
  collecting machine through `Speedtest.collector_host()`, which is also what its data uses so the
  two cannot drift. Until this existed every Speedtest host wrote `collector_status,source=speedtest`
  and overwrote the others at second precision, so a dead collector was indistinguishable from a
  healthy estate.

### History versus current state

`query_history` answers when X changed and what the trend is. `get_current_state(source)` answers
what X is *now* - is the door locked, which lights are on.

For a live source it calls the source's own `get_data()`, a cheap API or MQTT read, and decodes it
through the *same* `MCP_FIELD_METADATA` as history, so a coded value reads back as its label
("locked") rather than a bare number.

`MCP_LIVE_STATE` defaults to `True` on the base and is `False` on Speedtest, whose `get_data()` runs
a full speed test and must never fire on a read, and on Octopus, which is around 24 h delayed and so
no fresher than InfluxDB. For those, current state reads the latest recorded point from InfluxDB via
`build_latest_query`/`_latest_recorded`, and the result's `state` field says which -
`live` or `last_recorded`. `MCP_LATEST_POINTS` is how many of the newest points that read looks
through for each field: 1 except on Octopus, whose unit rate is for now and whose meter readings
are a day or two behind it. A field found in an older point carries an `as_of` of its own, so it is never passed
off as being as recent as the newest.

`get_documentation()` synthesises a static, InfluxDB-free Markdown reference of every source's
`MCP_DESCRIPTION` plus field units and codes. It is generated rather than shipped as a file, so it
cannot drift from what the tools expose. `list_sources` carries each source's `MCP_DESCRIPTION` too.

### The log is read from files, and every line is external text

`read_logs`/`_read_logs_result` read `<state directory>/logs/` through `johomu.logs.read_entries`,
then cap and render. A log line can carry a device or lock name, so each message and detail line
goes through `render_external()`; a line break has already split the line by then, so what that
catches is a terminal escape or other control character inside one. The caps are the entry count
(`MAX_LOG_ENTRIES`) and the text (`MAX_LOG_BYTES`), both, because one traceback can run to
kilobytes. The text cap holds for the first entry too: one over it alone is cut and marked
`cut`. `process` is matched against the files present, never joined into a path.

### Data range and retention are two answers, not one

`get_data_range`/`data_range_result` report the oldest and newest points actually present *and* what
InfluxDB is configured to keep. Both, because they differ - a three-year-old install with 30-day
retention holds 30 days of data - and neither alone answers how far back this goes.

`build_edge_time_query` gives either edge by `ORDER BY time ASC|DESC` and shares
`_build_single_point_query` with `build_latest_query`, so the injection defence cannot drift between
them.

**It selects `*` rather than enumerating fields**, unlike `build_latest_query`, because only the
`time` column is read. The query travels in a GET parameter, and measured against a real InfluxDB a
120-field measurement produced a **3.4 KB** query string when enumerated, against 46 characters now.
A measurement grows with device count - Hue writes a field per sensor and per light - so a wide
enough estate would exceed a reverse proxy's request-line limit on a read with no need of the width. Tag columns in the
returned row are harmless when no value is read from it; `build_latest_query` still enumerates,
because it does read values and must exclude them.

**Read retention differently per version, and this is the load-bearing part.** v1 uses
`SHOW RETENTION POLICIES` over the existing `/query` path, preferring the `default` policy since that
is where writes with no explicit policy land. v2 uses the `/api/v2/buckets` management API *even
though the same InfluxQL succeeds on v2's v1-compatibility endpoint with the same credential*.

Verified against InfluxDB 2.7: for a bucket with 720h retention and a 24h shard group, that endpoint
answers `duration=0s` and `shardGroupDuration=168h0m0s`. It reports the virtual DBRP mapping's
policy, not the bucket's, and `0s` means keep-forever - so it would report unlimited retention for
data that expires in 30 days.

No broader credential is needed for the management API: querying a v2 bucket already requires
`read:buckets` on it, confirmed with a token scoped to read exactly one bucket. A retention read
that fails degrades to `retention.known: false` with a reason and keeps the range.

Report a failed retention read rather than omitting it: an absent retention key reads as "nothing
expires", the same misleading direction as the `0s`. The range is the primary answer and is kept
either way. Durations render in v1's own `720h0m0s` style on both versions, so answers are
comparable without knowing which version produced them.

### Query construction

- **A measurement is not always the source name.** `openmeteo` writes to `weather`, and the three
  MyEnergi devices share the `myenergi` measurement distinguished by a `device` tag, so their classes
  set `MCP_MEASUREMENT` or a query for one device would return all three. The discrimination itself
  comes from `mcp_tag_filters()` per instance rather than from `MCP_TAG_FILTERS`, which is empty on
  the shared parent and set by none of the three: once `device` carries the operator's own label, a
  class constant cannot name it. Every other source owns its measurement, leaving `MCP_MEASUREMENT`
  as `None`.
- **Injection defence is layered**, because InfluxQL has no identifier parameter binding. The
  measurement and tags come from the source class's static schema, never model input. A requested
  field must exactly match a key discovered live via `SHOW FIELD KEYS` - the field set *is* the
  allowlist, and it handles collectors with dynamic field names such as Hue sensors and per-lock
  Nuki prefixes. Every identifier is charset-validated and double-quoted with escaping. Time bounds
  are parsed in Python and re-emitted as RFC3339, so the model's raw string never reaches the query.
  Aggregation is a fixed name-to-function map, and any GROUP BY interval matches a duration grammar.
  Result size is capped by `MAX_RESULT_POINTS`.
- **One query path serves v1 and v2**, mirroring `_build_write_request()`'s branch: `GET /query` with
  a `Token` header on v2 or HTTP basic auth on v1, `epoch=s`. v2's v1-compatibility `/query` endpoint
  needs no extra provisioning in the default case, since virtual DBRP mappings are keyed by bucket
  name from InfluxDB 2.9. Verified against real v1 and v2 containers.
- **`SHOW FIELD KEYS` is per-measurement, not per-tag**, so for the three shared-measurement MyEnergi
  devices `list_fields` shows the others' fields too. A query for a cross-device field is safe and
  returns no points, since the tag filter excludes it. Accepted limitation.

### Field metadata

`MCP_FIELD_METADATA` maps a field key - or a `_`-delimited suffix, for dynamically-prefixed fields
like Nuki's `Front_Door_stateValue` - to any of `unit`, `codes` (`{int: str}`), `kind` and
`description`. `annotate_rows()` attaches units and decodes coded values to labels, passing an
undocumented code through with a null label to match the collector's raw-passthrough rule. Sourced
from UNITS.md.

**`list_fields` answers the whole question a dashboard asks, in one call**: `database` (previously
only reachable through `get_data_range`, which also does retention work, so a query cost a second
call for one short string), `measurement`, `tag_keys` - every dimension to group by, which a
MyEnergi `device` or a Nuki lock was in the data and in no payload unless the source happened to
declare it as its instance axis - and per field its `type`, `unit`, `codes` and `kind`. Omit a key
rather than nulling it, so "no unit" and "unit unknown" are told apart the only honest way there is.

**`kind` is the one field-level fact that cannot be recovered from the value**, which is why it is
declared rather than derived: taking the mean of a cumulative counter produces a plausible chart
that means nothing, and no unit, type or coded value distinguishes those fields from an
instantaneous reading. `FIELD_KINDS` has four values: `gauge`, `interval`, `counter`, `state`.

A numeric field with nothing declared reports **no kind at all**, deliberately. Defaulting to
`gauge` would say "averaging this is fine" about a counter, which is the exact failure the field
exists to prevent, and saying nothing is recoverable where saying that is not. A string or boolean
field does get `state` from its InfluxDB type without being declared, which is what makes an
untabulatable field key answerable at all.

### Describe Hue's fields from a companion measurement

Hue's field keys are the operator's own device names, so nothing declared in advance can say that
`Conservatory_Temperature_Sensor` is a temperature in °C.

The bridge reports each device's type on every poll and the collector used to discard it. It now
writes it to `hue_devices` - one point per device, tagged `host`/`device`, with one string field
`class` - and `mcp_field_metadata()` reads it back. `HUE_DEVICE_CLASSES` maps a class to a unit and
a kind.

- **Write only the varying fact.** Which class a device is goes to InfluxDB; the class-to-unit/kind
  mapping stays declared in `philipshue.py`, because writing the unit into every point would
  duplicate the table and give it somewhere to drift. `documented_as` names the UNITS.md row each
  class corresponds to, which is what lets Hue join the metadata drift test - that file's Hue table
  is keyed by *device class*, which is precisely why Hue was excluded before.
- **Three alternatives were rejected for the same reason: they answer differently on different
  runs.** An in-process cache is empty until the first poll and after every restart. A git-excluded
  state file survives restarts but goes stale - swap a plug for a dimmable bulb under the same name
  and it reports the old unit until something refreshes it - and is private to this process. Reading
  the bridge from the read tools would make a schema listing depend on a device being awake, so the
  same field would have a unit on one call and none on the next; it would also let a model generate
  device traffic by calling `list_fields`, crossing the line `MCP_LIVE_STATE` exists to draw, since
  every other schema tool touches InfluxDB and nothing else.

  Writing it to InfluxDB adds no dependency the schema path did not already have, is rewritten every
  cycle so it self-corrects, and is visible to everything else reading the database rather than only
  to us.
- **A separate measurement is transparent to existing queries.** A query names its measurement, so
  nothing selecting from `hue` can see it. Same pattern and same fire-and-forget write as the
  `collector_status` heartbeat, and it expires under the same retention as the data.
- **The description can never fail a collection.** The readings are written first and their
  `InfluxWriteError` contract is untouched; the description follows, and a failure is logged and
  swallowed. In the other direction `mcp_field_metadata()` degrades to the static table if InfluxDB
  cannot be read, so a live current-state read never fails because an annotation could not be
  resolved.
- **`build_documentation` deliberately does not use the hook.** The generated reference promises no
  InfluxDB round trip - `get_documentation`'s own description says so - so it keeps reading the class
  attribute, and a source with only per-install metadata is absent from it. That is the honest
  trade; `list_fields` is where those fields are described. `test_the_reference_uses_the_class_attribute_and_never_the_hook`
  asserts the hook is not called at all, because wiring it up breaks the promise with nothing
  failing.
- **A field key is not unique across bridges**, so the lookup groups by `host` as well as `device`:
  two bridges with a device of the same name write the *same* field key under different host tags.
  Where they are the same class it is described once; where they disagree it is described not at all,
  because no unit is correct for a key that means two things and the data cannot separate them
  either. Grouping by `device` alone would let InfluxDB merge the bridges and `last()` pick a winner
  silently, so the query text is asserted.

### Descriptions

`description` sits behind `detail=False` and is the only optional part, because it is the only bulky
one - every other addition is a handful of bytes and always present. It exists to decode an unobvious
key (MyEnergi's `ectp1`, `che`) or to carry semantics the name cannot: cumulative, forecast rather
than actual, accumulated over an interval.

**A description that restates the name is worse than none**, costing context on every detailed call
and conveying nothing, so self-describing fields (`temperature_2m`, `download`) have none.
`tests/test_field_metadata.py` fails one whose words are all derivable from its field key.

### Discover field keys and tag keys in one request

`discover_measurement_keys()` replaced `discover_fields()`. InfluxQL takes semicolon-separated
statements and answers with a result per statement, so `SHOW TAG KEYS` costs no round trip on a call
already making one. Verified on real 1.8 and 2.7's v1-compatibility endpoint: identical responses,
`statement_id` present on both with position as the fallback, and `fieldType` giving
`float`/`integer`/`string`/`boolean`.

**The per-statement error check is load-bearing here in a way it was not before.** An unusable
database answers with statement 0 carrying `"error": "not executed"` and *no result at all* for the
statements after it, so a caller ignoring the error would read the missing statement as "this
measurement has no tags" rather than as a failure.

### `tests/test_field_metadata.py` is the coverage ratchet

It replaces prose asking someone to remember. Every declared entry must say something - a unit,
coded values *or* a description, not all three, since a flag, a label and a status code genuinely
have no unit and demanding one invites a made-up one - and must declare a valid `kind`. UNITS.md must
agree about every unit string and every coded value.

**The UNITS.md check is one-way**: metadata implies a UNITS.md row, never the reverse, because that
file legitimately documents things that are not field keys - Hue's rows are by device class, and
carbon intensity's `gen_<fuel>` is a pattern.

It compares units and coded values only, **never prose**. The MCP `description` and the Notes column
serve different readers - a model choosing a field, versus a maintainer reading caveats and
disagreements with vendor documentation - so neither is derived from the other, and comparing them
would force them to converge on whichever reader was served worse.

### The four MyEnergi day/hour fields are hourly, not daily

`get_data()` calls `dayhour_results(..., now.hour)`, and the
matching-hour branch *assigns* that hour's value and breaks rather than accumulating, so
`Charge`/`Import`/`Export`/`Genera` hold the current hour's energy and reset on the hour.

Where the current hour's entry is absent from the response - MyEnergi omits all-zero entries, so this
happened at any hour the API had no entry for - the loop fell through to summing every bucket and the
value silently became the day so far. The hour is now selected and totalled, and an hour with no
entry reads 0. UNITS.md's "Daily totals" was corrected, and the hourly reset is what the descriptions
state, since it governs how to aggregate them either way. The meaning flipping between hourly and
daily is a separate defect, not fixed here.

### Threading and error types

Blocking InfluxDB HTTP runs in a worker thread via `anyio.to_thread.run_sync`, so a query does not
stall the server's async event loop.

`ToolParamError` - a bad field, time, aggregation or device, shared by the read and write tools and
defined in `johomu/exceptions.py` - is a non-retryable caller mistake and surfaces to the model as
a tool error. `SourceConnectionError` is a transient transport failure the collector loop would
retry. Keep the two distinct.

## Dashboard panels (`johomu/mcp_dashboards.py`, `register_dashboard_tools()`)

One tool, `suggest_dashboard_panels`, turning a source's schema into what a Grafana panel needs: per
field an InfluxQL query, a panel type, the aggregation to use, the aggregations to avoid, a Grafana
unit, value mappings decoding a coded field, and a series alias.

- **A tool rather than a prompt, decided deliberately.** A prompt would have cost no permanent
  surface, but it is not in the model's tool list, so nothing would tell a model this data can be
  charted - which was the entire problem. Clients also vary in whether they surface prompts at all.
  And a tool is the only form that can be *tested*: "never take the mean of a counter" is a hope in
  prose and an assertion in CI. The cross-server workflow prose lives in README.md, where a human
  reads it and it costs no context.
- **Its own module, and that boundary is the design.** Every Grafana-specific fact this project knows
  lives here: the panel type names, `GRAFANA_UNITS`, the value-mapping shape. `MCP_FIELD_METADATA`
  and `list_fields` stay vendor-neutral, a deliberate exclusion - encoding another product's
  vocabulary into the schema would undo the separation the schema depends on. `mcp_read` does not
  import this module, so the leak is structurally impossible rather than merely avoided.
- **It emits panel parts, never dashboard JSON.** Measured against a real Grafana 13.2, a saved
  dashboard came back verbatim with nothing added and **no `schemaVersion` at all** - its
  `meta.apiVersion` is `v0alpha1` - where older Grafana carries that field and more defaults. A
  template for a product we do not control and cannot assert against in CI would rot silently, so the
  caller assembles the envelope by copying one of its own dashboards.
- **`build_panel_query()` lives in `mcp_read.py`, not here**, so the injection defence cannot drift:
  measurement, field and tag keys go through the same charset validation, quoting and live-allowlist
  check as every other query. It is deliberately not a flag on `build_query()` - that one resolves
  concrete RFC3339 bounds and applies a LIMIT because it executes here, where a panel query carries
  `$timeFilter` and `time($__interval)` and no LIMIT, which would fight the panel's `maxDataPoints`.
- **`avoid_aggregations` is the load-bearing field**, not `aggregation`. A caller composing its own
  query needs to recognise the mistake rather than copy the suggestion, and the mistake is invisible:
  the mean of a resetting counter is a plausible line with no referent.
- **An undeclared numeric field gets no `kind` and is suggested `last`**, the one aggregation that
  cannot be wrong for any kind. Suggesting `mean` would say averaging is safe about a field that may
  be a counter.
- **A tag the schema already pins is not grouped by** (`series_tags()` subtracts
  `schema.tag_filters` from `schema.tag_keys`): a Zappi pins `device` to its own label - through
  `mcp_tag_filters()`, not the class constant - so grouping by it would add a series dimension with
  one member. Hue's `host` and Nuki's `device` are real axes and are grouped.
- **Alias every panel, including single-series ones.** Without an alias Grafana names the series
  after the query - a Zappi energy panel came back as `myenergi.last` on a real Grafana - so a grouped
  panel gets `$tag_<key>` and an ungrouped one the bare field name, a literal alias verified to pass
  through unchanged. Two or more tags is the space-joined form and is **untested**: no source ships
  more than one unpinned tag, so it is documented as such rather than left looking verified.

### `interval` exists because one vocabulary could not serve two facts

`gauge` warns against `sum`, which is right for a temperature or a power in watts and *wrong* for a
quantity accumulated over a reporting period. Octopus's `consumption_kwh` and `gas_consumption` are
the energy used during one interval and Open-Meteo's `precipitation` is what fell during one, so
summing them is not merely allowed - it is how a daily total is obtained.

Declaring those three as gauges steers callers away from the correct aggregation, and the
contradiction is invisible to every behaviour test - it took a suppressed review comment to surface.
Dropping `sum` from gauge's list would make the warning useless for every real gauge; keeping it
keeps the wrong advice. Neither statement is true of one class, hence the split: `gauge` warns
against `sum` soundly, and `interval` recommends it.

**The interval's duration is deliberately not in the schema.** A sum is correct whatever it is, so
the aggregation guidance does not need it; it is observable anyway, since Octopus stamps each point
at its own `interval_start` and consecutive timestamps are spaced by it; and it is not uniformly
knowable - gas granularity follows the meter type, the same dependence its unit has, and
Open-Meteo's is the model's own (900 s observed live, an hour in the documented hourly series), which
this project discards. A field populated for one of three cases would be worse than none.

Two tests hold the split in place. `test_an_interval_quantity_is_a_kind_of_its_own` fails if one of
the three moves back to `gauge`; `test_no_declared_gauge_is_really_an_interval_quantity` fails if any
*other* field describes itself as per-interval while calling itself a gauge. It exempts a description saying "average", since an average over
an interval is still a reading and summing averages means nothing.

**That second test is a keyword heuristic, not a proof.** It matches "during one", "accumulated" and
"preceding interval". A per-interval field phrased another way - "per half-hour" - passes it while
still being wrong, so the word list is a floor to extend when a new phrasing appears.

### An unmappable unit is omitted, and that decision is open

The reason first recorded here was wrong, so this is unsettled rather than decided.

Grafana accepts any string as a unit id server-side, and `getValueFormat()` in grafana-data's
`valueFormats.ts` falls through to `toFixedUnit(id)` for an id with no recognised `key:` prefix,
returning `{text, suffix: " " + id}`. So a bare `W/m²` renders as `123 W/m²`, correctly, rather than
as nothing. Their own test pins the explicit form: `suffix:d` on 1532.82 gives `1533 d`.

Emitting the four unmapped units as `suffix:` forms would therefore work - `suffix:` rather than a
bare string, because a bare one would silently adopt Grafana's formatter, possibly one that rescales,
if a real id of that name were ever added.

Treat the previous entry here as unsound rather than as a decision: it claimed an unknown id renders
as *no* unit, on an inconclusive grep of Grafana's minified bundle that was recorded as settled.
`GRAFANA_UNITS` still covers only ids read out of a running Grafana's bundle,
and W/m², gCO2/kWh, pence/kWh and "kWh or m³" still get no `unit` key - now because nobody has
decided to add them rather than because it would not work.

### Establish Grafana facts by execution

Everything Grafana-side was established against Grafana 13.2.0 and InfluxDB 1.8: the target field
names (`query`/`rawQuery`/`resultFormat`/`alias`), that `$timeFilter` and `$__interval` both resolve
and return data, the value-mapping shape, and every unit id. The panels this tool suggests were
assembled into a real dashboard, saved, and re-executed through `/api/ds/query` to confirm each
returns rows.

## Resources (`johomu/mcp_resources.py`, `register_resources()`)

The addressable and listable view of the same read data. The design rule is **anything exposed as a
resource is also a tool**, because MCP clients use resources in limited ways and the tools stay the
workhorses.

Three kinds, all built from the read builders in `mcp_read.py` so there is no second implementation:
`docs://reference` (the `get_documentation` Markdown), and per configured source `schema://<source>`
(its `list_fields` payload) and `state://<source>` (its `get_current_state` payload).

Register per-source resources **concretely**, one per source via a factory so each closure binds its
own source name, rather than as one URI template - so a client's `resources/list` enumerates each
source's snapshot and schema directly. `current_state_result` and `list_fields_result` are public in
`mcp_read` for exactly this reason: the resources module imports them rather than reaching into
privates.

## Prompts (`johomu/mcp_prompts.py`, `register_prompts()`)

Parameterised task templates the user invokes from the client. They add no capability, only orient
the model on how to combine the tools.

Keep them generic - a free-text focus, question or request, never hard-coded devices. There are
three: `home_status` (summarise current state, optional focus area), `usage_trends` (historical
analysis and cross-source comparison), and `control_device` (the check-state-then-act flow).

Register `control_device` **only** when a source has writes enabled, via `writable_enabled_sources`,
the same gate as the write tools: a read-only install offers no control prompt, so nothing
advertises a capability that is not there. `home_status` and `usage_trends` are always registered.

`build_mcp_server()` computes the write-enabled list once and passes it into both
`register_prompts()` and `register_write_tools()` - each accepts an `enabled_sources=` override and
falls back to computing it when called standalone - so the per-source handler construction that
computation costs is not done twice at startup.

## The advertised surface

Every tool, prompt and resource description, plus their titles, is held to the AI-consumer standard
rather than to ordinary documentation standards: a model reads it to choose what to call, and every
byte is paid for on each session that loads it.

`tests/test_mcp_surface.py` guards the prose half across every registration module - it builds the
surface from every registrar, so a tool that registers nowhere in that fixture is measured by
nothing. It enforces:

- a description and a distinct title on everything registered;
- a `SIBLINGS` table naming every registered tool, so a new tool fails until someone has decided
  which neighbours it must be told apart from;
- that no description names a tool which does not exist, since a rename otherwise leaves an
  authoritative pointer to nothing;
- that every tool says how it fails and whether it changes anything;
- a recorded byte budget.

Line wrapping is normalised away before matching: a docstring keeps its newlines, so
`changes nothing` split across a break would fail a guard the description satisfies.

The fixture registers everything an install can advertise: two sources, both write-enabled, and both
control switches on and `collectors.mcp_write` on, so every registrar contributes. **Read the ceilings in
`tests/test_mcp_surface.py` for the current figures rather than trusting a number written here** -
they are asserted on every run, and a number in prose is only right on the day it is typed.

What the prose pass itself cost, as a historical record: the surface went from 10,162 bytes to 13,296
- tools 9,937 to 11,252, prompts 225 to 523, resources 0 to 1,521. It has grown well beyond that
since, mostly through the control tools. The growth in that pass was where the surface was *silent*
rather than merely terse:

- The three resources carried no description at all from 5.0 to 5.3, so a client enumerating
  `resources/list` saw a URI and a name and nothing about what it held, what reading it cost, or
  which tool covered the same data.
- `get_current_state` and `get_data_range` documented neither the per-producer `instances` grouping
  they return nor the partial-failure reporting, both of which shipped in earlier releases without
  their descriptions following.
- `list_sources` claimed to be "the only one needing no arguments", which `get_documentation`
  disproves; the false claim was itself the sibling-discrimination failure.
- `hue_list_devices` named only `hue_set_light`, so nothing ruled out the reading that it lists
  devices for every collector. It now names `get_current_state`, the source-agnostic tool a caller
  would otherwise reach for.

`query_history`, the largest single description, *shrank* by 301 bytes: its behaviour kept, the
justifications for that behaviour dropped. A caller needs to know what a tool does, not why it was
designed that way - the reasoning belongs here, where a person loads it, not on every session.

## Register every tool through `register_tool()`

`register_tool()` in `johomu/mcp_common.py` exists for a version trap the budget guard caught on
its first CI run.

CPython 3.13 strips a docstring's leading indentation at compile time; 3.11-3.12 do not, and the SDK
advertises `fn.__doc__` verbatim (`func_doc = description or fn.__doc__ or ""`). So on the older half
of the supported range - which the `.deb` explicitly allows with `Depends: python3 (>= 3.11)` -
every continuation line of every tool description reached the model carrying eight leading spaces.
Measured on the surface as it stood when this was found: **14,569 bytes advertised on 3.12 against
13,297 on 3.14**, the 1,272-byte difference being pure whitespace, paid for on every session and
invisible to anyone developing on 3.13+. The surface has grown since, so those two totals date the
defect rather than describe the artefact - what carries forward is the per-session cost of the bug,
not the figures.

`register_tool()` passes `description=inspect.cleandoc(fn.__doc__)`, so every supported version
advertises the same bytes. Two guards, because one cannot do it: the *effect* is asserted - no
advertised description carries an indented line - which is real on 3.11-3.12 and trivially true on
3.13+; and the *source* is asserted - `@server.tool(` appears in no `johomu/mcp*.py` module, discovered
by glob rather than named, because a hand-kept list is one somebody forgets to extend - which is the
only check that fails on the machine where the mistake is made.

Verified by simulation as well as by CI at the time: re-indenting each 3.14 description the way
3.11-3.12 present it and pushing it back through `cleandoc` reproduced `query_history` at exactly the
2,209 bytes CI reported, and returned every tool description to byte-identical. That description is
shorter now, so the figure will not reproduce - the method is the point, and it is what the guards
above run on every version.

### Translate anticipated failures, and never with a bare `except Exception`

`register_tool()` translates the two anticipated failures into the SDK's `ToolError`, and
`_register_resource()` in `johomu/mcp_resources.py` does the same with `ResourceError`.

Since 2.1.0 the SDK decides what a failure tells the caller purely by its type. A `ToolError` or
`ResourceError` keeps its message and is logged at INFO; anything else is treated as a crash, the
caller getting `Error executing tool <name>` or `Error reading resource <uri>` and nothing more,
with a traceback logged at ERROR. `ToolParamError` is a `ValueError` and `SourceConnectionError` a
plain `Exception`, so without the translation every deliberate message this server raises is
withheld and every ordinary caller mistake is logged as a crash. Both registrars share one
`translate_failures()`, so which failures count as anticipated is decided once.

**Catch the one base class, `JohomuError`**, never a list of subclasses: the base is what makes a
new project exception covered by inheriting, and a list goes stale silently - every failure of the
omitted type reaches the model with its message withheld.

Equally, never widen it to `except Exception`. Dressing a bug up as a deliberate failure loses what
the SDK's rule protects: a bare `AttributeError` would reach the model as though it were an
instruction to the caller, with no traceback logged.  For the same reason `InternalError`, which
the code raises where it catches its own bug, is not a `JohomuError`.

The wrapper matches the tool's own sync/async-ness, because the SDK decides whether to await by
asking `is_async_callable(fn)`. An async wrapper around a sync tool would run its body on the event
loop - the stall `anyio.to_thread.run_sync` exists to avoid - and would still return the right
answer while doing it.

**The resource half is why the floor is 2.1.** mcp 2.0.0 flattened even a deliberately raised
`ResourceError` to the same generic string, on the grounds that "we should not leak the exception to
the client", so a resource could not explain itself at all. Lowering the pin again silently reverts
every resource to answering an unusable source, an unreachable InfluxDB and a bug in this server
identically.

### The guard reads the built server, not the source

`tests/test_mcp_surface.py` walks every registered tool and resource and fails on any whose callable
lacks the `TRANSLATES_FAILURES` mark - which reaches a registration in a module that does not exist
yet.

It has to be mechanical: a directly-registered tool or resource returns the right payload and passes
every behaviour test, going quiet only when something breaks, so no payload assertion can see the
mistake. A third assertion checks the guard is enumerating a full surface, since "no bad entries
found" is also what an empty list says, and a check that has silently stopped looking is
indistinguishable from one that passed.

### Two things deliberately left out

Both are context that buys nothing.

A *registration* precondition - "requires `hue.mcp_read_write: true`" - is guaranteed true whenever
the model can see the tool at all, since a disabled capability is not registered.

A `title` on a *prompt* stays a short display name, with the model-facing instructions in the
returned message rather than in the advertised list.

### What the published criteria actually require

Checked rather than recalled, 2026-08-21.

The authority on the fields is the MCP specification, revision **2026-07-28**, whose data types make
`title`, `description` and `annotations` all *optional* on Tool, and `title`/`description` optional
on Prompt and Resource - so nothing but a test stops a registration shipping without them. It also
tells clients they **MUST** treat tool annotations as untrusted unless the server is trusted, which
is why preconditions, side effects and error behaviour go in prose rather than only in
`readOnlyHint`/`destructiveHint`.

The official registry at `registry.modelcontextprotocol.io` imposes **nothing** on per-tool
description prose. Its moderation policy is explicitly permissive - "we only remove illegal content,
malware, spam, and completely broken servers", and it "does not make guarantees about moderation" -
removing low-quality servers only where they are spam, for which one named example is "a description
stuffed with marketing copy".

Its one hard description rule is on the *server-level* `description` in `server.json`: `minLength`
1, `maxLength` **100**, "should focus on capabilities, not implementation details". This project
publishes no `server.json` and is not registry-listed, so that limit does not bind - worth knowing
before ever listing it, since the constraint is far tighter than a tool description's. The real
per-tool review is done by downstream directories, not the official registry.
