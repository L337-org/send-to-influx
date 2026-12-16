# Upgrading johomu

Version-specific steps needed when moving between releases. Anything not listed here upgrades
with no action: `settings.yaml` is never rewritten by an upgrade, and new configuration is
optional with a safe default.

## 7.2 to 8.0.0

### Releases are numbered MAJOR.MINOR.PATCH and tagged with a v

The release after 7.2 is 8.0.0, and its tag is `v8.0.0`.  Releases up to 7.2 were tagged with
the bare two-part version, such as `7.2`.  Nothing on an installed system needs to change: the
APT repository serves the new release as usual, and Debian orders `8.0.0` after `7.2`.  Update
anything of your own that names a release by its tag, such as a download URL or a script that
picks the newest tag by its shape.

### The package, the service and its files are renamed to johomu

The `.deb` package is now `johomu`, and so are the service, its user, and its directories.  An
ordinary `sudo apt upgrade` moves an existing install across with nothing to do: it upgrades
`send-to-influx` to an empty package that brings in `johomu`, and johomu's first install copies
everything the old one had and asks no questions.

`sudo apt-get upgrade` does not do this: it never installs a package that is not installed
already, so it reports `send-to-influx` as "kept back" and leaves the old release running.  Use
`sudo apt upgrade`, `sudo apt-get dist-upgrade`, or `sudo apt install johomu`.  unattended-upgrades
does the hand-over itself, if it is allowed the repository's origin.  Afterwards apt may report
`send-to-influx` as no longer required and offer to autoremove it: that removes only the empty
package, and the old files stay until you purge it.  The hand-over prints where everything now lives:

| What | Was | Is now |
|---|---|---|
| Fixed settings | `/etc/send-to-influx/settings.yaml` | `/etc/johomu/settings.yaml` |
| Collector settings | (in `settings.yaml`) | `/var/lib/johomu/collectors.yaml` |
| Credentials | `/etc/send-to-influx/credstore.encrypted` | `/etc/johomu/credstore.encrypted` |
| State: spool, controls, MCP sign-ins | `/var/lib/send-to-influx` | `/var/lib/johomu` |
| Service | `send-to-influx` | `johomu` |
| Log | `/var/log/send-to-influx.log` | `/var/log/johomu.log` |
| Credential command | `send-to-influx-set-credential` | `johomu-set-credential` |
| Reconfigure | `dpkg-reconfigure send-to-influx` | `dpkg-reconfigure johomu` |
| Service user and group | `send-to-influx` | `johomu` |

The service runs as a new `johomu` user and group; the old ones are left for 7.2 to use if you go
back, and removed when you purge `send-to-influx`.  Anything you granted the old user or group,
such as a person's membership of the group or a permission on a file outside these paths, has to
be granted to `johomu` again.  `/etc/johomu/settings.yaml` is owned by root and readable by the
`johomu` group (mode 640), so the service can read its fixed settings but not change them.

The old service is stopped and disabled.  The new one is enabled if the old one was, and started if
it was running, so nothing buffered is lost and a connected MCP client does not sign in again.  The
encrypted credentials are copied as they are, without being decrypted.  The answers given when the
old package was installed are copied too, so `dpkg-reconfigure johomu` offers them as
`dpkg-reconfigure send-to-influx` did; secrets were never kept, and are still left blank.

If you have more than one Hue bridge and stored the second bridge's key (`hue-user2`, and so on)
with the credential command, 7.2 never passed it to the service, so that bridge was not
collected.  johomu passes every stored key, so the bridge is collected from the first start.

The settings file is split in two as it is copied: see the next section.  The copies are written
from the settings as read, so **they do not keep the old file's comments**; the original keeps
them.  A path in the old settings that pointed into an old directory, such as `mcp.state_file`
or `logfile`, is changed to the matching new one, and each change is listed.

Check anything of your own that names the old service, user, paths or log, such as monitoring, a
sudoers rule, a backup, or a reverse proxy reading the log.

#### Going back to send-to-influx

Everything is copied, never moved: the old configuration, credentials and state stay exactly where
they were.  To go back to 7.2:

    sudo systemctl disable --now johomu
    sudo apt install send-to-influx=7.2
    sudo systemctl enable --now send-to-influx

The hand-over disabled the old service, and reinstalling 7.2 does not start a stopped service, so
the last step is needed.  7.2 finds its own files as it left them.  Anything changed under johomu
since the upgrade is not carried back, and that includes MCP sign-ins: a client's refresh token
changes each time it is used, so a client used under johomu has to sign in again under 7.2.

Once you are happy with johomu, `sudo apt purge send-to-influx` removes everything left under the
old name: `/etc/send-to-influx`, `/var/lib/send-to-influx`, the old log, the old service user and
its debconf answers.  johomu keeps its copies.  After that, going back is a fresh 7.2 install.

The empty `send-to-influx` package depends on johomu, so while it is installed, removing or
purging johomu removes or purges it as well, and apt lists both before it starts: purging johomu
then also deletes the old configuration and state.

#### A source checkout must re-sync and use the new command

The Python package and its commands are renamed to `johomu` and `johomu-set-credential`.  The
venv also keeps `send-to-influx` and `send-to-influx-set-credential`, which run the same code.

A source checkout does need a step.  `sendtoinflux.py` no longer exists, and a virtual
environment not re-synced since the update still holds a `send-to-influx` command that imports
it, so whatever starts the checkout fails at once.  After updating, run `uv sync`, then start it
as `.venv/bin/johomu` (or `.venv/bin/python -m johomu`) with the same options as before.

### The settings are in two files

The settings are now in two files: the fixed settings in `settings.yaml`, and the collector
settings in `collectors.yaml`, which on a packaged install is `/var/lib/johomu/collectors.yaml`
and in a source checkout sits beside `settings.yaml`.  The collector settings are which sources
run (`sources:`), how often and into which database each collects, which fields and devices it
reads, and the device and meter identifiers.  Everything else, including the credentials, the
devices' addresses and anything that allows a change rather than only a read, stays in
`settings.yaml`.  The README's [Settings files](README.md#settings-files) section has the rule.

A packaged install that came across from send-to-influx is split for you.  In a source checkout,
startup and `--check-config` refuse the single file, listing each setting that is in the wrong
file, until you split it with the same step the package uses.  From the checkout, after `uv sync`:

    mv settings.yaml settings.7.2.yaml
    .venv/bin/python -m johomu.migrate_settings settings.7.2.yaml settings.yaml collectors.yaml
    .venv/bin/johomu --check-config

Both new files get the old file's permissions.  Like the package's copies, they do not keep the
old file's comments, which stay in `settings.7.2.yaml`.  A path that pointed into an old
directory, such as `/var/lib/send-to-influx/...`, is changed to the matching `johomu` one, and
each change is listed.  If your checkout's settings are somewhere else, give their paths instead;
`collectors.yaml` must be beside the new `settings.yaml`, or in the directory you give with
`--state-dir`.

`johomu` is now on the `PATH` of a packaged install, and run by hand it uses the service's own
files: `sudo johomu --check-config` checks the fixed settings, the collector settings and the
stored controls, and says which files it checked.  With stored credentials it runs the check
through `systemd-run`, so that systemd decrypts them for it as it does for the service.

### The startup log line names `johomu`

The line logged when the service starts reads `Starting johomu v8.0.0 (workers=...)` where it
read `Starting send-to-influx v7.2 (workers=...)`.  If your own monitoring matches that line, match the
new text, and the new service name and journal identifier, `johomu`.

### The MCP server gives its name as `johomu`

The server's name, which it sends a client when it connects (`serverInfo.name`), is now
`johomu`.  A connector you added keeps working with no action: its address, the login and the
credential are unchanged.

Moving the server to a new address, such as a johomu hostname, is optional.  If you do, set
`mcp.public_url` to the new address, have the reverse proxy serve it (see the example in
[Remote MCP server](README.md#remote-mcp-server)), and point the connector at the new URL.  The client
signs in there with the same `mcp.user` and `mcp.password`.

### Octopus records every half-hour, not one a day

Octopus publishes a day's meter readings together, and only the newest of them was recorded, so
`consumption_kwh` and `gas_consumption` held about one half-hour a day.  Every half-hour is now
recorded, and the first collection fills in the last seven days as far as Octopus holds them.
Earlier days stay as they were, so a total over them is still far too low.

Gas was also recorded at the electricity reading's time, which could be the wrong half-hour.  Each
meter's reading is now recorded at its own time.

`unit_rate_p_per_kwh` was recorded at the electricity reading's time as well, a day or more before
the price applied, and on a tariff whose price changes through the day it was the price furthest
ahead that Octopus had published rather than the current one.  It is now the current half-hour's
price, recorded at that half-hour.  Rates recorded before the upgrade are not corrected, so do not
cost past usage with them.

The newest point may now hold only some of the fields: a panel or query that takes the last *row*
should take the last value of each field instead.

## 7.1 to 7.2

### Python 3.10 is no longer supported

**Who this affects:** anyone running send-to-influx on Python 3.10, which includes the `.deb` on
Ubuntu 22.04 (jammy), whose `python3` is 3.10.

The package now needs `python3 (>= 3.11)`, and a source checkout needs Python 3.11 or later. The
MCP server already could not start on 3.10 from the 7.1 package, because libraries it needs had
moved to 3.11; the collectors still ran.

**What happens if you do nothing:** on Ubuntu 22.04, apt keeps 7.1 installed and offers no newer
version, so the service keeps running 7.1.

**What to do:** to keep receiving updates, move to a release with Python 3.11 or later, such as
Ubuntu 24.04 or Debian 12, and install the package there.

### The zappi's plug status is explained, and a control's rule can read it

**Who this affects:** anyone with a zappi. Nothing needs doing for anything to keep working.

`example_settings.yaml` now collects the zappi's `pst`, the only field that says a car is
plugged in. Wherever `pst` is collected, a numeric `plug_state` is written beside it, so a
control's rule can test `plug_state > 0`. Over MCP and in UNITS.md, both say what each code means.

**What happens if you do nothing:** an installation whose zappi `fields` list leaves out `pst`
collects neither field.

**What to do:** to collect them, add `"pst"` to the zappi's `fields` in your settings.

### A plan's bias estimate is re-learned once, then kept across edits to inputs the model does not read

**Who this affects:** anyone with a control that has a `plan` and an input its model does not
read, such as one only `plan.lower` or `acting` reads. Nothing needs doing.

A plan's bias estimate now starts again from zero only when the model, its devices, the inputs
the model reads, `controls` or the ladder change. Adding, removing or editing an input only a
limit, the gate or a cap reads keeps it, where 7.1 started it again. What the estimate is matched
against changed shape to do this, so an estimate stored by 7.1 does not match.

**What happens if you do nothing:** on the first start after the upgrade, such a control logs
that it did not resume its model's bias estimate, and re-learns it over its next hours of acting,
as at the upgrade to 7.1. Its plan keeps its limits meanwhile.

**What to do:** nothing.

### A stale reading gives way to the forecast for now, and a look-ahead in a plan is warned about

**Who this affects:** anyone with a control input on a field the installation forecasts, such as
Open-Meteo's `dew_point_2m` with `forecast_hours` set, and anyone whose plan reads a forecast
field such as `dew_point_2m_forecast_8h`. Nothing needs doing for a control to keep working.

An input whose reading is older than its `max_age` now takes the freshest stored forecast
covering now, where there is one, rather than failing the cycle or taking its `fallback`; the
journal says so once at WARNING when that starts, and once when a young enough reading returns.
A forecast field (`<field>_forecast_<N>h`) is read as a look-ahead everywhere, from the freshest
forecast covering that far ahead: in a live cycle as before, and at each plan step N hours past
the step. A document whose plan reads one is now warned about when it is saved or checked,
because at each step it holds the plan to a value N hours later.

**What happens if you do nothing:** a control whose weather reading has gone stale keeps running
on the forecast instead of falling back or failing safe, and the warning appears on saving.

**What to do:** where the plan wants the value at each step, read the base field (`dew_point_2m`)
instead of the look-ahead; the plan takes its forecasts for each step itself. Keep a look-ahead
where the value hours ahead is the point, as in a PID rule starting a pump before a frost.
`scripts/replay-planned-control.py fetch --document` now saves the inputs a document reads, so a
night can be replayed through the same choice as the control made.

### A planned cycle's `setpoint` is where the plan wants the reading, `predicted` is back, and the plan says what it expects

**Who this affects:** anyone with a control that has a `plan`, and a Grafana panel or stored
query on its `setpoint`. Nothing needs doing for a control to keep working.

On a planned cycle, `setpoint` is now where the plan wants the reading, whether or not it can get
there: the reading that would cost least to hold, its `penalty` plus its `cost` price times the
power that would hold it, keeping the plan's limits first and, of readings that cost the same, the
lowest for a heater. While the plan runs its devices it is the most demanding of those targets
until it next starts them, so it usually stands above the room while a heater runs and below it
while none does; `CONTROLS.md` describes when it does not. It is the plan's target, as
`pid.setpoint` is the PID's, and the same kind of figure every cycle. In 7.1 it was the lowest the
plan was content to let the reading go on some cycles and where it intended to hold it on others,
so nothing said which. `predicted`, removed in 7.1, is written again on planned cycles: the
reading the plan intends by the end of the cycle, as in 7.0, which the next cycle's `input` can be
read against. New fields on planned cycles say what the plan expects over its horizon:
`shortfall`, how far outside its limits in reading-hours, `shortfall_in`, how long until then, and
`plan_cost`. `shortfall` and `backoff` are written only for a plan with a `lower` or `upper`,
since without one they say nothing. The log says when a plan starts or stops expecting a
shortfall.

**What happens if you do nothing:** a panel on `setpoint` for a planned control shows where the
plan wants the reading from the upgrade on: for a heater against a floor with no penalty, the
floor plus `backoff`, reachable or not.

**What to do:** add `predicted` to a panel beside `input` to see how well the plan's
expectation held, and `shortfall` to see when the plan is spending to protect a limit. A planned
control's limits are still in `control_plan`'s `lower` and `upper`.

## 7.0 to 7.1

### A control document groups its keys by what they belong to

**Who this affects:** anyone with a control document. Nothing needs doing for one to keep
working.

Three things moved, so that a document reads as what both controllers share, then the plant
model, the plan and the PID:

| 7.0 location | 7.1 location |
| --- | --- |
| `pid.input` | `controls` |
| `parameters.model_constant` | `model.constant` |
| `parameters.model_self` | `model.self` |
| `parameters.model_noise` | `model.noise` |
| `parameters.model_device_<device>` | `model.devices.<device>` |
| `parameters.model_input_<input>` | `model.inputs.<input>` |
| `active_period` | `acting.period` |
| `enable_when` | `acting.when` |
| `safe_state` | `acting.safe_state` |

**A 7.0 document keeps working as it is**, and the control runs exactly as before. Each moved key
is read from its new location where it is there, and otherwise from its old one. Rules that read
`model_constant` and the rest still work unchanged. Once, at the upgrade, each control starts its
integral afresh, as after an edit to its gains (one with a `pid.starting_output` starts close to
where it was), re-learns its plan's bias estimate, and reports its plan as not matching the
document until its first planned cycle. Converting a document later keeps them.

**What happens if you do nothing:** each key still at its 7.0 location is reported once each time
the control starts, at WARNING, and by `--check-config`, naming where it now belongs. A key at
both locations takes the new one, and the old is reported as ignored.

**A document saved over MCP is stored in the 7.1 layout**, whatever layout it was sent in, by
`save_control` and `set_control_enabled` alike. Its meaning is unchanged, and the result's
`warnings` lists each key that was moved. `fit_control_model` now returns a `model` section in
place of `parameters`.

**What to do:** convert each document when you next edit it. Over MCP, read it with
`get_control` and save it back unchanged with `save_control`. By hand, move each key using the
table; CONTROLS.md, "Updating from the 7.0 layout", shows a document before and after.

### A control with a plan drives its devices from the plan

**Who this affects:** anyone running a control with a `plan` section. If none has one, skip
this section.

In 7.0 a plan set the PID's setpoint to the reading it expected a cycle ahead, which started from
the reading now, so wherever the plan chose to run nothing the PID held the reading roughly where
it was, with whatever integral `pid.starting_output` gave it. From 7.1 the plan drives the
devices itself: each cycle commands the level of its first step, and it corrects a model that is
consistently off with a bias estimate. The PID runs only on a cycle no plan can be made, and
takes over from the level the plan last commanded. See "How a plan drives the devices" in
CONTROLS.md. No document needs changing; the new `plan.bias_hours` is optional.

The plan also chooses a cycle at a time for its first steps, knowing how long each device's
`min_transition_seconds` commits it, and works out what each choice costs exactly rather than on
a grid, so it supplies less on a plant that moves within a step. Where the model has the new
`model.noise`, which `fit_control_model` now measures, it filters the reading by it and moves its
limits in by what is still uncertain. A model without `noise` is planned from the reading as it
comes, as before; refit to get one.

What a planned control records changes:

* On a planned cycle, `setpoint` is the plan's target, the reading that gives up nothing, and
  `demand` is the plan's first step's level. `p`, `i`, `d`, `kp`, `ki` and `kd` are written only
  on cycles the PID decides.
* New fields: `model_bias`, how far the model is off the plant, and `planning_share`, how much of
  its time allowance planning took; and on planned cycles `estimate`, where the plan took the
  reading to be, and `backoff`, how far it moves its limits in.
* `prediction_error` is now measured against the model corrected by `model_bias`, so it hovers
  around zero; a consistent miss shows in `model_bias` instead.
* `control_plan` is still written on the plan's step boundaries only, though the plan's first
  steps are now a cycle each.
* `predicted` is no longer written (it is again from 7.2). The plan's expected path is still in
  `control_plan`'s `reading`. `setpoint` is not a replacement for it: in 7.0 the two were the
  same figure, the reading the plan expected a cycle ahead, and from 7.1 `setpoint` is the plan's
  target instead.

**What happens if you do nothing:** a planned control draws less wherever its plan ran nothing,
and keeps its limits where its model is somewhat off. A Grafana panel or stored query on
`predicted`, or on the PID's terms during planned cycles, shows no new data after the upgrade.

**What to do:** point any panel on `predicted` at `control_plan`'s `reading`, and add
`model_bias` to a panel for the model's fit. Refit the model with `fit_control_model` and save
the `model` it returns, `noise` included, so a noisy sensor is filtered. A planned control's gains tune only its
fallback, so retuning them is rarely needed.

## 6.3 to 7.0

### `output.max_level` can no longer read `setpoint`

**Who this affects:** anyone running controls whose `output.max_level` rule reads `setpoint`.
If none does, skip this section.

From 6.2 a cap could read `setpoint`. A cap that moves with the setpoint is no cap, because the
setpoint can rise to any value, and a control that plans ahead chooses its own setpoint, so it
would be moving its own limit. From 7.0 only `pid.starting_output` can read `setpoint`.

**What happens if you do nothing:** `--check-config` reports the control as invalid
(`output.max_level: reads 'setpoint', which only pid.starting_output can read ...`), and the
service does not start that control. Everything else starts and runs as before.

**What to do:** write the cap against a parameter rather than the setpoint, for example
`if(inside >= max_temp, 0, 3)` with `max_temp` in `parameters`, then restart the service.

### Of two stages at the top level, the first declared now runs

**Who this affects:** anyone whose ladder has two or more stages sharing its highest `level`
(say "far heater on" and "near heater on", both at the top). If no two stages share the top
level, skip this section.

Of stages sharing a level, the earliest declared is the one a demand at that level runs, so you
can choose which does the steady work - except that at the very top of the ladder 6.3 ran the
last declared instead. From 7.0 the top follows the same rule as everywhere else, so where a cap
or the ladder's end puts the demand at a shared top level, the first declared of those stages
runs where the last did before.

**What happens if you do nothing:** at full demand the control switches the first declared of
those stages rather than the last. Nothing fails.

**What to do:** if the last declared is the one you want running, move it before the others in
`output.stages`.

## 6.1 to 6.2

### `setpoint` is a reserved name in a control

**Who this affects:** anyone running controls where an input or parameter is called
`setpoint`. If none is, skip this section.

From 6.2 a rule in `pid.starting_output` or `output.max_level` can read `setpoint`, which is
the value `pid.setpoint` produced that cycle (7.0 withdrew it from `output.max_level`; see
above). A declared name spelt the same would make the
one word mean two things, so it is refused.

**What happens if you do nothing:** `--check-config` reports the control as invalid
(`parameters: 'setpoint' is reserved ...`), and the service does not start that control.
Everything else starts and runs as before.

**What to do:** rename the input or parameter, and every rule that reads it, then restart the
service. A rule that wanted the evaluated setpoint can now read `setpoint` directly instead.

## 6.0 to 6.1

### A control no longer uses a source that is not in `sources:`

**Who this affects:** anyone running controls (`controls.enabled: true`) where a control reads
an input from, or switches a device through, a source that has a settings section but is not
listed in `sources:`. If every source your controls name is in that list, skip this section.

In 6.0 a control used any source with a settings section, whether or not it was enabled. From
6.1 a source left out of `sources:` is switched off for controls too, as it always was for
collection.

**What happens if you do nothing:** `--check-config` reports the control as invalid, naming
the source (`source 'hue' is disabled: it is not in the 'sources:' list in the settings file`),
and the service does not start that control. Everything else starts and runs as before. A
control that was running when you upgrade still puts its devices into their safe state as the
old version stops.

**What to do:** add the source to `sources:` and restart the service. That also starts
collecting from it, which is what makes the devices a control switches visible in Grafana.

## 5.2 to 5.3

Two changes affect data already in InfluxDB. Only the Nuki one needs anything done, and only
if you collect from Nuki locks.

### Nuki locks: the lock moves from the field key to a tag

**Who this affects:** anyone with `nuki` in `sources:`. If you do not collect from Nuki, skip
this section entirely.

Before 5.3, every lock's state was written as one point per collection cycle, with the lock's
name built into each field key:

```
nuki,host=mqtt.example.com Front_Door_Lock_stateValue=1,Front_Door_Lock_batteryChargeState=51 ...
```

That made the lock impossible to query as a dimension. You could chart one lock by naming its
field keys, but you could not ask "which locks are unlocked" without knowing every lock's name
in advance and parsing it back out of the key.

From 5.3 each lock is its own point, tagged with the lock's name, and the field keys are bare:

```
nuki,device=Front_Door_Lock stateValue=1,batteryChargeState=51 ...
```

The broker `host` tag is gone. All locks arrive through one broker, so it identified nothing
useful, and changing broker should not change the data.

**What happens if you do nothing:** the collector starts writing the new shape immediately and
keeps working. Your existing history stays exactly where it is, in the old shape. Nothing is
lost and nothing breaks - but the old and new data are in different series, so a Grafana panel
built on `Front_Door_Lock_stateValue` stops gaining new points, and a panel built on the new
shape shows no history. The migration below joins them back together.

#### Before you start

- **Take a backup.** The rewrite phase adds data and removes nothing, so it is safe on its own,
  but the delete phase is irreversible. If your InfluxDB is not backed up, back it up first.
- **Find the script.** On a packaged install it is at
  `/usr/share/johomu/migrate-nuki-device-tag.py`. In a source checkout it is at
  `scripts/migrate-nuki-device-tag.py`.
- **Run it with the interpreter that has `requests`.** The script needs `requests`, and the
  package deliberately bundles its dependencies in its own virtualenv rather than depending on
  system Python packages - so run it with `/opt/johomu/venv/bin/python3`, as the
  examples below do. A bare `python3` works only if that machine happens to have
  `python3-requests` installed. In a source checkout, use that checkout's `.venv/bin/python`.
- **Know your InfluxDB details.** You need the URL, the database (v1) or bucket (v2) holding
  the `nuki` measurement, and a credential that can both read and write it. Both versions are
  supported, with one difference at the very last step: see the note under "Phase 2" about v2
  having no `DROP SERIES`. The script asks for
  the credential every time and never reads it from `settings.yaml` or systemd-creds - see
  "Why it asks for the credential" below.
- **You can leave the collector running.** The migration writes to different series from the
  ones it reads, and re-writing a point that already exists is an overwrite, so a collection
  cycle landing mid-migration is harmless.
- **Run it once, from one host.** If several machines collect into the same database, the
  migration only needs running once against that database, not once per machine.

The credential is supplied either interactively or on stdin. For InfluxDB v1 it is
`username:password`; for v2 it is a token:

```bash
# interactive, masked prompt
/opt/johomu/venv/bin/python3 \
    /usr/share/johomu/migrate-nuki-device-tag.py rewrite \
    --url http://influx.example.com:8086 --database home --dry-run

# or piped, if you keep it in a password manager
pass influx/token | /opt/johomu/venv/bin/python3 \
    /usr/share/johomu/migrate-nuki-device-tag.py rewrite \
    --url http://influx.example.com:8086 --database home --dry-run
```

Add `--insecure` if your InfluxDB uses a certificate the host does not trust, and `--no-auth`
if it needs no credential at all.

#### Phase 1: rewrite

Always dry-run first. It reads and reports, and writes nothing:

```bash
/opt/johomu/venv/bin/python3 \
    /usr/share/johomu/migrate-nuki-device-tag.py rewrite \
    --url http://influx.example.com:8086 --database home --dry-run
```

You should see a line per lock, and a sample of what would be written:

```
Found 17 pre-5.3 field key(s).
Read 8034 old point(s), producing 16068 new point(s):
  1A2B3C4D: 8034 point(s) from 2 field key(s)
  Front_Door_Lock: 8034 point(s) from 15 field key(s)
```

Check the lock names are the ones you expect. A lock that never published its name to the
broker appears under its Nuki device ID instead - that is normal, and it is the name your old
field keys already used.

If the run stops with `cannot split field key ...`, **it has written nothing.** It found a
field key it cannot attribute to a lock, and it refuses to continue rather than skip it and
report success - a skipped key would be data silently left behind, which the delete phase
would then remove. Report the key name rather than working around it.

Then run it for real, naming a manifest file to write:

```bash
/opt/johomu/venv/bin/python3 \
    /usr/share/johomu/migrate-nuki-device-tag.py rewrite \
    --url http://influx.example.com:8086 --database home \
    --manifest ~/nuki-migration-manifest.json
```

**Keep that manifest.** The delete phase is driven by it, and will not run without it.

#### Verify before deleting anything

This is the point of the two phases: the old data is still there, so you can compare. There
is no time limit - phase 2 can wait as long as you like.

In Grafana or via the MCP tools, check that:

- Each lock now appears as a `device` tag value on the `nuki` measurement.
- A lock's history goes as far back as it used to. Chart `stateValue` grouped by `device` over
  the longest range you have data for, and confirm it does not start at the moment you ran the
  migration.
- The new points and the old ones agree where they overlap. `stateValue` for a lock should read
  the same whether you chart the new `stateValue` grouped by `device` or the old
  `Front_Door_Lock_stateValue`.
- Text fields are still text. `firmware` should read `3.10.7`, not a number.

The MCP tools will do this too, if you have the server enabled:

```
list_fields("nuki")                 -> bare field names, no lock prefixes
get_current_state("nuki")           -> one entry per lock, keyed by lock name
query_history("nuki", "stateValue") -> per-lock results
```

**If something looks wrong, stop here.** Do not run phase 2. The old data is untouched, so you
can delete the migration's own output instead and be exactly where you started.

On InfluxDB v1:

```
DROP SERIES FROM "nuki" WHERE "device" != ''
```

On InfluxDB v2, which has no `DROP SERIES`, delete by predicate instead - substituting your
organisation, bucket and token. This removes the series carrying a `device` tag, which is
exactly what the migration wrote, and leaves your original `host`-tagged history alone:

```bash
curl -X POST 'https://influx.example.com/api/v2/delete?org=YOUR_ORG&bucket=YOUR_BUCKET' \
    -H 'Authorization: Token YOUR_TOKEN' \
    -H 'Content-Type: application/json' \
    -d '{"start": "1970-01-01T00:00:00Z", "stop": "2100-01-01T00:00:00Z",
         "predicate": "_measurement=\"nuki\" AND device!=\"\""}'
```

#### Phase 2: delete the old series

Only once you are satisfied. This is irreversible.

```bash
/opt/johomu/venv/bin/python3 \
    /usr/share/johomu/migrate-nuki-device-tag.py delete \
    --url http://influx.example.com:8086 --database home \
    --manifest ~/nuki-migration-manifest.json
```

It prints what it is about to drop, then asks you to type `delete` to confirm. `--dry-run`
shows the same summary and drops nothing; `--yes` skips the prompt, for a scripted run.

**On InfluxDB v2 this last step is done by hand.** v2 has no `DROP SERIES` - its
v1-compatibility endpoint answers "not implemented" - so the script stops without deleting
anything and prints the `/api/v2/delete` request that does work, one per host, ready to run
once you substitute your organisation and token. It does not run that for you because it needs
your organisation, which the script cannot know and must not guess for a delete that cannot be
undone. Everything before this point, including the rewrite and the manifest, works on v2
exactly as on v1.

It drops only the series the manifest recorded, identified by the old broker `host` tag. The
migrated points carry a `device` tag instead, so they are in different series and are not
touched. It is never a blanket delete of the measurement - that would destroy the migration's
own output along with the history.

Afterwards, update any Grafana panel still referring to a prefixed field key such as
`Front_Door_Lock_stateValue`: use `stateValue` with a `device` tag filter, or group by `device`.

#### Why it asks for the credential

The script reads no configuration and no credentials of its own, on any install type, and this
is deliberate rather than a limitation. On a packaged install the credentials live in
systemd-creds and are only materialised for the service, so a hand-run script would not see
them anyway - but falling back to reading `settings.yaml` where it happens to be readable would
mean the safeguard existed on packaged installs and not in a source checkout. Supplying the
credential each time makes "someone consciously authorised this rewrite" a property of the tool
rather than of how you installed it.

For the same reason it is not on `$PATH` and is never run by the package or the service.
`postinst` runs unattended during unattended-upgrades, which is the worst possible trigger for
rewriting data; several collector hosts can share one database, so an upgrade-triggered run
would fire once per host and race on the same measurement; and the service may not own the
database at all.

### The MCP server's OAuth state moves to /var/lib

**Who this affects:** anyone running the MCP server on the packaged install. No action is
needed, and if you have been re-authorising the connector after upgrades, this is why.

The OAuth state file holds the client registration and a hashed refresh token, so a restart
should be invisible to a connected client: the access token expires after an hour, but the
refresh token lasts 90 days and the client renews silently.

That never worked on the packaged install. The service runs as `send-to-influx`, while
`/etc/send-to-influx` is owned by root - so creating the state file there, and the temporary
file its atomic write needs beside it, failed with a permission error on every save. The
failure was logged and the server carried on without persistence, so the only visible symptom
was having to re-authorise the client after every restart. In practice that means after every
upgrade, since that is when the service restarts.

The file now lives in `/var/lib/send-to-influx`, created by systemd from the unit's
`StateDirectory=`, owned by the service user and mode 0700 because it holds tokens. `/etc`
stays root-owned: the fix moves the state out rather than opening the configuration directory
up to the service.

If you already had a working state file - possible on an install old enough to predate a
change that stopped `postinst` taking ownership of the whole directory - `postinst` moves it
across for you, so you will not be asked to re-authorise.

Running the script by hand is unchanged. `STATE_DIRECTORY` is set only by systemd for a unit
that declares it, so a source checkout or a screen session still keeps the file next to
`settings.yaml`, where whoever started the process can write it. An explicit `mcp.state_file`
still overrides both.

**You will need to re-authorise the connector once**, on the upgrade that first gives the
server somewhere writable - there is no earlier state to carry across.

### Speedtest heartbeats gain a host tag

**Who this affects:** anyone running `speedtest` collectors on more than one machine into the
same database. No action is needed.

Before 5.3 every host wrote its heartbeat as `collector_status,source=speedtest` with nothing
to tell them apart, so two collectors overwrote each other and one dying looked exactly like a
healthy estate. From 5.3 the heartbeat carries the same `host` tag the speedtest data itself
has always carried.

Heartbeat points written before the upgrade sit in an untagged series and are not migrated.
That is deliberate: a heartbeat is a liveness signal with no analytical value, and the old
points were already wrong, since the hosts were overwriting one another. If you have a Grafana
alert on `collector_status` for speedtest, add `host` to its grouping so it alerts per machine.
