<!-- Architecture note: implementation detail for contributors and assistants.
     Not user documentation - see README.md for that. -->

# Collector internals

Deep detail behind the class hierarchy in [../AGENTS.md](../AGENTS.md): writing to InfluxDB,
Hue bridge slots, the Nuki device-tag migration, MQTT streaming, and MyEnergi device
selection. Read this before changing anything under `johomu/` other than the MCP modules.

## Class hierarchy

```
DataHandler      (johomu/influx.py)          - base; owns send_data() -> InfluxDB HTTP POST
├── CarbonIntensity(johomu/carbonintensity.py)
├── Hue            (johomu/philipshue.py)
├── OpenMeteo      (johomu/openmeteo.py)
├── Octopus        (johomu/octopus.py)
├── Speedtest      (johomu/speedtest.py)
├── MqttDataHandler(johomu/mqtt.py)        - intermediate parent for MQTT transport
│   └── Nuki       (johomu/nuki.py)
└── MyEnergi       (johomu/myenergi.py)     - intermediate parent for MyEnergi API auth
    ├── Zappi      (johomu/myenergi.py)
    ├── Eddi       (johomu/myenergi.py)
    └── Harvi      (johomu/myenergi.py)
```

Implement `get_data()` in each subclass to populate `self.data` and `self.influx_header`;
`send_data()` in the base takes it from there. Points carry an explicit unix-epoch-seconds
timestamp: `self.timestamp` when `get_data()` set one - Octopus uses the reading's own
`interval_start`, so re-writing a reading overwrites rather than duplicates - otherwise the time
`send_data()` is called. Field keys are escaped per line protocol rules (commas, `=`, spaces).

## A handler reports a failure by raising, and only by raising

Do not log a failure and then raise it. Every caller reports it already, and at the level its own
situation deserves: the worker loop warns and backs off, a control's input read warns and falls
back to its stored value, an MCP tool hands the message to the client. A handler that also logged
put an ERROR in front of each of those, saying the same words at a severity none of them agreed
with - during a five-minute Hue outage one control produced four ERRORs a cycle, half of them from
the handler. Where the log line said something the exception did not - which light a write was
rejected for, whether a malformed body came back from a read or a write - that detail belongs in
the exception message, which is now the only report.

`tests/test_repo_hygiene.py::test_no_handler_logs_a_failure_and_then_raises_it` fails CI on a log
call followed by a `raise` in the same block. `general.py` is the one exemption, recorded beside
the allow-list: `load_settings` and `validate_settings` run before `configure_logging`, and
`main()` catches their `ConfigError` with a bare `sys.exit(1)`, so the log line there is the only
account a misconfigured service gives of why it stopped.

## Writing to InfluxDB

**Nothing that collects or controls waits on InfluxDB.** `DataHandler.send_data()` builds the
line and hands it to the process's `InfluxWriter` (`johomu/writer.py`), which appends it to a
spool on disk, syncs, and returns. The point is committed at that moment. The writer's own thread
posts it. The design record, with its rejected alternatives, is in the project wiki.

This replaced a synchronous post with an in-memory buffer, and the reason is the thing to keep in
mind: the post raised on failure, and the worker's broad `except` treated that exactly like a
device it could not reach. A collector on a 60-second interval backed off to one reading every
five minutes for the length of an outage, and a control's next cycle started late by the write's
timeout. The buffer kept the points that were collected; it could not stop fewer being collected.

- **`send_data()` raises only for a point that cannot be written at all** - a key or tag value
  containing a newline, which would split it in two. An outage, a refusal or a slow server is the
  writer's, and never reaches the caller.
- **One spool per process**: `<state directory>/spool/<process>/`, where the process is `main`
  for the service and `control-<name>` for each control process. Configured by
  `writer.configure()` in `main()` and `run_control()`; a process that writes without calling it
  gets `main` on first use. The directory is locked with `flock`, so a second process on the same
  state directory - a manual `--source` run beside the service - holds its points in memory
  rather than deleting the first one's segments. Directory 0700, files 0600, measurements only.
- **JSON Lines in fixed 128 KiB segments.** Appends always go to a new segment for the life of a
  process, so a line a power cut interrupted stays the last line of a read-only file and is
  skipped on the next start. Sent segments are deleted whole. How far sending has got is a
  `pointer.json` rewritten by atomic rename after every successful post and **deliberately not
  synced**: losing it costs at most one chunk (`CHUNK_POINTS`, 100) sent twice, and InfluxDB
  overwrites a point with the same series, fields and timestamp.
- **A segment number is never reused.** The next is always above every number in use, including
  the one a stored pointer names, and the pointer is rewritten whenever a segment is retired or
  set aside. Numbering once restarted at 1 when a run found the spool empty, and a pointer left
  naming a segment that had gone was then trusted against the new file of that number - found in
  review, and it skipped committed points for good. A pointer naming an offset past the end of its
  segment resumes from the segment's start instead.
- **Bounded by `influx.buffer_mb`**, default 100, range 0-1024, per process, validated by
  `buffer_mb_problem()`. When the spool is full the oldest segments are dropped first, said once.
  `0`, a disk that cannot be written, and a spool another process holds all fall back to memory:
  `MEMORY_POINTS_PER_WORKER` (500) per worker, lost on exit. The caller is not told which mode it
  got, because nothing it could do would differ; the operator is told, once. When the disk comes
  back, memory is spooled first so no worker's points go out of order.
- **The destination is resolved when a point is sent.** Every `send_data()` refreshes its
  source's destination from the settings its handler was built with, and a starting writer seeds
  them from the settings, so a backlog left by a previous run can be sent before its source's
  handler exists. A rebuilt or renamed database, or a move between InfluxDB versions, receives
  the backlog as well as new points. A point whose source has no database any more is dropped,
  said once per source.
- **Dedup on append** against the same worker's last line, for a source that re-serves one
  reading, timestamp and all. After a restart the first repeat is spooled once more, which
  InfluxDB absorbs. It cannot help a source that writes several points a collection: Octopus
  remembers what it has written itself (see below).
- **Live signals are never spooled, and take the same path as everything else.**
  `use_buffer=False` - the `collector_status` heartbeat and Hue's device-class annotations -
  makes an entry marked live, in a short queue of its own. The send path takes that queue first,
  so a heartbeat never waits behind a backlog and arrives describing the past, and drops a live
  entry wherever it would keep another: a failed post, a refusal, or the outage timer running.
  The timer, the outage report and the reset on success are the one set of code for both, so a
  failed heartbeat shows an outage and a successful one clears it. They were two paths at first,
  and the live one ignored the timer until a copy of its handling was added, which took the
  failure half and not the success half (found in review).
- **Failures are said once for the outage** through a `RepeatingProblem`: once when InfluxDB
  stops taking points, naming the URL without its query string; once when it takes them again;
  and separately for points dropped. After a failure the thread waits a retry timer (5 s doubling
  to 60 s) rather than trying on every new point. **The timer is for an outage** - no answer, or
  a 5xx - not for a refusal: see below.
- **A segment's file and its recorded size always agree.** A failed write or sync is cut back off
  the file (segments are opened unbuffered so a close cannot flush it back) and appends move to a
  fresh segment. A failed sync once left its bytes uncounted, the reader ran ahead of the size, and
  a point appended afterwards could be retired with its segment unsent - found in review.
- **The writer's thread outlives its own bugs.** An unexpected exception is logged at ERROR with
  its traceback, once while it repeats, and the thread carries on after the retry delay;
  `_ensure_thread()` also starts again a thread that has died. Either alone would have kept every
  later point waiting on disk until the process restarted, which is what happened before.
- **A chunk goes out as one post per database, not one per consecutive run.** Every collector
  writes to its own database through the one spool, so their points interleave; split on runs,
  nearly every post carried a single point and a backlog drained at one point per round trip
  (found by the stress run). Grouping means what was sent need not be a start of the chunk, so
  only the start sent in full is consumed and the rest is sent again, which InfluxDB absorbs.
- **A pass that removes nothing stops.** If consuming ever fails to remove what was dealt with,
  the loop would repost one chunk for ever; it is logged as a bug and retried on the timer.
- **Tested beyond the unit tests** by `tests/chaos/test_writer_stress.py` - threads submitting
  under random outages, 20 seconds per pull request and fifteen minutes nightly in the chaos
  workflow - and `tests/integration/test_writer_influxdb.py`, against real InfluxDB 1.8 and 2.7
  servers behind a proxy that takes them away, and with a database that does not exist.
- **Every process says at startup where it buffers and how much**, and whether it is resuming a
  backlog, so a spool in the wrong place - a checkout rather than `/var/lib` - is visible the
  first time rather than when somebody goes looking.
- **Stopping gives the thread `CLOSE_SECONDS` to post what is waiting**; the rest stays spooled.

### Do not treat a status code as a verdict

Carried over unchanged from the in-memory buffer. `is_point_rejection()` counts only a
non-transient 4xx: `TRANSIENT_CLIENT_ERRORS` excludes 408 and 429, because rate-limiting and
timeouts say nothing about the point, and connection failures and 5xx never count either - so an
arbitrarily long outage cannot age points out, and a middlebox transiently answering 4xx for a
down InfluxDB cannot mass-discard a backlog. What is given up on, after `MAX_POINT_REJECTIONS`
(5) separate refusals, is a point the server itself keeps refusing: malformed (400), outside the
retention window (422 on InfluxDB 2), oversized (413).

A refused chunk falls back to posting point by point to isolate the offender. **A refused point
waits for its own next attempt in `retry.jsonl`**, beside the segments, with when it is due: 5,
10, 20 and 40 seconds apart. It is written there, synced, before the spool's pointer moves past it,
so a kill costs at most one attempt too many; when due it is appended to the spool again. A
separate file because the spool is read strictly in order, and a point there not yet due would
hold up everything behind it. The file holds only the points currently waiting, so it is
rewritten whole by atomic rename, and removed when empty. Due times are stored as wall-clock
time, which survives a restart where the monotonic clock does not.

**A refusal does not start the shared retry timer.** It did at first, so that the same pass
could not read the refused point straight back and spend its five attempts in a moment. But the
timer is shared, and a refusal means InfluxDB answered and took the rest: a source whose database
is missing, refused every write, held the timer at 60 s, and every heartbeat arriving while it ran
was dropped - 1 in 60 reached InfluxDB in a reproduction, and the stress run with such a source
lost 10,904 of 24,584 points (found in review). The retry file is what stops the straight-back
read now. **A pass refused in its entirety still backs off**, because that looks like something in
front of InfluxDB refusing everything, and carrying on would send the whole backlog to wait and
spend its attempts in minutes; the timer holds that to a chunk a period. It is marked as a
refusal rather than an outage, so heartbeats are still posted while it runs. A chunk of heartbeats
alone never counts as everything refused: the missing database's own heartbeat is refused on every
collection, and in a live run backing off for it held the next data behind it. Held by
`TestRefusals` in `tests/test_writer.py`, and by the stress run's always-refusing source.
`validate_settings()` still rejects duplicate `sources:` entries, since two workers for one name
would be one worker's identity twice.

## Forecasts (Open-Meteo and carbon intensity)

Switched on per source by `forecast_hours`, a list of whole hours ahead, validated by
`_validate_forecast_leads()` against the class's `FORECAST_MAX_LEAD_HOURS`; a source whose class
sets none refuses the key. User-facing description in UNITS.md, "Forecasts".

- **`get_forecast()` is separate from `get_data()`.** `get_data()` is also the live read for a
  control's input and for the MCP current-state tool, and neither should pay for a second request.
  The collection loop calls `collect_forecast()` after the reading has been written.
- **A forecast failure is never the source's failure.** `collect_forecast()` catches
  `SourceConnectionError` and reports it through a `RepeatingProblem`, once per outage at WARNING:
  no backoff, no `ok=0` heartbeat, because the reading the collector exists for was written. A
  `NotPublishedError` - the far end answered and publishes nothing, such as a tariff with no
  public rates - is a standing state, not an outage, so it is said again daily
  (`STANDING_REPEAT_SECONDS`) rather than hourly: often enough that its ending is seen.
  Open-Meteo's forecast is a request of its own for the same reason: a configured field it has no
  hourly forecast of fails the whole request with a 400, and in the current-conditions request that
  would have cost the reading.
- **A field Open-Meteo refuses costs only itself.** The 400's reason names the first field it could
  not parse, so `get_forecast()` drops every field the reason names and asks again until it is
  answered: k refused fields cost at most k + 1 requests. A field counts as named wherever it
  appears as a whole name, with no letter, digit or underscore either side, so a change of wording
  around it still finds it, and a refused `precipitation_probability` does not take `precipitation`
  with it. Each is logged at WARNING with the reason, then left out of the request for
  `FORECAST_REFUSAL_RETRY` (a day) rather than for good, because nothing says why it was refused.
  Only a 400 drops a field: a 429 or a 5xx is about when, not what. A reason naming none of the
  fields asked for, or every one of several, stops the loop and raises as any other refusal, to be
  asked again at the next interval - the second is what the list echoed back looks like, which
  Open-Meteo did when the commas were sent encoded, and holding every field back a day for it would
  turn one odd answer into a day's outage. Every field refused raises rather than returning an empty
  forecast, which `collect_forecast()` would count as collected. The field list is sent with literal
  commas, encoded by the collector: requests would send them as `%2C`, which Open-Meteo answers
  correctly when every field is valid but refuses naming the whole list, so no field could be
  dropped.
- **Stamped at the time the forecast is for, at the first slot at or after `now + lead`**
  (`forecast_slots()` in `influx.py`). A slot is rewritten on every collection while it is at least
  the lead away and left alone after, so a past slot holds the last forecast made at least that far
  ahead. Rejected: stamping at fetch time, which a control could read as an ordinary input, but
  which needs a different time shift per lead time to compare with the actual; and keeping only the
  latest issued forecast per slot, because Open-Meteo returns every hour since the start of the
  current hour on each fetch, so a past slot would end up holding a forecast made minutes ahead.
- **One field per base field and lead time**, `<field>_forecast_<N>h` (`forecast_field_name()`),
  so lead times are separate series and the read layer can describe each.
- **Their own measurement** (`FORECAST_HEADER`: `weather_forecast`, `carbonintensity_forecast`),
  written by `send_forecast()` through `send_data()` with the header swapped and restored, the
  heartbeat's idiom. Future-stamped points cannot share the live measurement: the MCP
  current-state read selects a source's fields `ORDER BY time DESC LIMIT 1`, and the data-range
  read selects `*` the same way, so either would report a forecast as the present.
- **A refresh replaces, it does not duplicate.** InfluxDB 1.x and 2.x both document that a point
  is identified by measurement, tag set and timestamp, and that a rewrite takes "the union of the
  old field set and the new field set, where any ties go to the new field set". So a slot rewritten
  by a later fetch holds the later value. The union also means a field the API stops returning
  keeps its last stored value at that slot rather than disappearing.
- **Published values ahead are not forecasts** (`PUBLISHED_FIELDS`, `PUBLISHED_SETTING`,
  `published_fields_for()`). Octopus's `rates_ahead` stores each published unit rate under the live
  field's own name in `octopus_rates`, with no lead time: a published price is the same however far
  ahead it was read, so one field per lead would store it several times. A class with a
  `FORECAST_HEADER` but no `FORECAST_MAX_LEAD_HOURS` is a published-only source, and
  `forecast_field_parts()` treats no field there as a lead-time forecast. **Every published period
  is written as the half-hours it covers**: the planner takes a series' slot width from its
  smallest gap (`forecast_spacing()`), so Intelligent Octopus Go's six- and eighteen-hour periods
  stamped only at their starts would read as six-hourly slots that leave most of the long period
  uncovered. Rejected: a point per period with the planner taught each period's end, which keeps
  the data closer to the API but changes the control loop for one source's shape. Two prices for
  one half-hour (Octopus's per-payment-method answers) are refused rather than one chosen, and so
  is a second page, rather than storing the first as if it were all. The request is sent without
  the account key, because the rates are public and a wrong key would have them refused (401,
  observed).
- **Open-Meteo is asked with `timeformat=unixtime`**, so slot times are UTC epoch seconds and need
  no offset applied, and with the API's own `forecast_hours` parameter (not our setting of the same
  name) at the longest lead plus two, because the series starts at
  the current hour.

## Octopus

- **The API is `api.oegb-kraken.energy`** (`OCTOPUS_BASE_URL`). Octopus moved it from
  `api.octopus.energy`, which answers some requests with "This API address has changed" naming
  this host, GraphQL with a 410 and REST with a 200 whose body is only errors.
- **Every collection reads the newest `CONSUMPTION_READINGS` of each meter, not the newest one.**
  Octopus publishes a day's readings together: read on 16 December 2026 at 09:00Z, the newest was
  15 December 00:00Z with every half-hour before it present. Asking for one (`page_size=1`, as it
  first did) therefore stored one half-hour a day, always midnight's, and logged nothing.
- **Each reading is stamped at its own start, the two meters' separately.** In the same answers the
  newest gas reading was a half-hour behind the newest electricity one, so writing gas at the
  electricity reading's time put it in the wrong half-hour. `get_data()` returns the newest of each;
  `send_data()`, called with neither data nor a timestamp, writes the points.
- **Only new or revised readings are written.** The handler remembers what it has written, because the
  writer's dedup compares one line and a week is 336. A new handler writes the week again.
- **The current rate is asked for with both ends of the half-hour, and stamped at its start.** The
  answer is newest first, so `period_from` alone with `page_size=1` gave the furthest price ahead:
  at 09:18Z on 16 December 2026, Agile's for 22:30Z, and Intelligent Octopus Go's night rate. It was
  also stamped at the newest reading's time, a day before it applied.
- **The newest point usually lacks the readings**, which are a day or two behind the rate, so
  `MCP_LATEST_POINTS` has a current-state read look back over a week of points for each field, and
  report an older one with an `as_of` of its own.
- **The tariff is looked up from the account** (`tariff()`, `_discover_tariff()`): a token from
  the account key (`obtainKrakenToken`), the accounts it can see (`viewer`), then each account's
  active electricity agreements, taking the one import tariff in force now for the configured
  `mpan`. `tariff` is a union whose every member carries `productCode` and `tariffCode`; the
  schema's introspection says whether that still holds. Looked up on every collection that is due
  a refresh, `TARIFF_REFRESH_SECONDS`, because a tariff switch happens while the service runs; a
  failed lookup is not cached, so the next collection asks again. **A tariff found from the
  account outlives a failed refresh**: the settings may be stale, and their prices written over
  the account's would be wrong data rather than missing data. **`product_code` and `tariff_code`
  are only a fallback** until the account has answered once, and a warning names both where they
  differ from the account's. They matter only where the REST API accepts the key and the lookup
  fails: a key REST refuses fails the consumption read first, so nothing is collected at all.
- **Only one tariff is collected.** A second, to compare what another tariff would cost, would
  need a tag on the rate's series, which changes the series identity of every existing install.
- **GraphQL failures arrive as HTTP 200** with an `errors` list, so `_graphql()` raises on that
  list as well as on the status, describing each by its `KT-CT-` code, message and description.
  The variables are never put in a message, because one holds the account key.
- **The rate is optional; the consumption is not.** A failed current-rate request, or a tariff
  with no published rate, costs the rate alone: the consumption already read is still written.
  A failed request is said hourly while it lasts; no published rate, a standing state of the
  tariff, daily (`STANDING_REPEAT_SECONDS`). With `rates_ahead` on, nothing is written ahead for
  such a tariff.
- **Nothing is made up.** A tariff can publish no rates on the public endpoint at all. The
  account's `applicableRates` gives its prices but no times, and the agreement's
  `timeOfUseScheme` gives the times but no prices, so pairing them would be a tariff rule in code.

## Side measurements and Octopus's dispatches

**A side measurement** (`SideMeasurement` in `influx.py`, listed in a class's `SIDE_MEASUREMENTS`) is
data a source writes beside its live measurement that is neither its reading nor a forecast of it,
switched on by a boolean key of its own, validated strictly by `_validate_side_switches()`.
`get_side_points()` fetches it after the reading and the forecast, `collect_side_points()` in
`johomu/cli.py` tolerates its failure as `collect_forecast()` does, and `send_side_points()` writes
each point under the header it names, the heartbeat's idiom. Adding one to a source: declare it,
return its points from `get_side_points()`, and document its fields in UNITS.md under a heading
naming `<source>_<key>`; `tests/test_field_metadata.py` holds the fields to the same standard as a
source's, and MCP, validation and the control reads follow from the declaration.

Octopus's `charging_slots` collects three, through the GraphQL API with the token the tariff lookup
uses, cached (`_kraken_token()`: until the payload's `exp` less `TOKEN_MARGIN_SECONDS`, or
`TOKEN_FALLBACK_SECONDS` where it carries none, since the schema calls the payload only the JWT's
body) and dropped after any failed request made with it, except one Octopus refuses only with
`KT-CT-4340` or `KT-CT-4341` ("unable to fetch" dispatches), a failure of its own rather than of
the token.

- **The account** is the one holding the MPAN's agreement, or the only one the key sees, found by
  `_discover_tariff()` and kept apart from the tariff, so a tariff that cannot be settled does not
  cost the dispatches. Several accounts and none holding the MPAN is refused, never guessed. **Once
  found it is kept**, and refreshed only by the tariff's own lookup, so the dispatches never add an
  account lookup of their own: an account whose tariff cannot be settled would otherwise repeat the
  lookup on every request.
- **A failed dispatch read is retried within the cycle.** A refusal as unable to fetch
  (`_Unfetchable`) is retried after each of `DISPATCH_RETRY_SECONDS`: Octopus refuses plan reads
  often and briefly and answers at once, so the retries write the plan on time. Any other failure
  gets `DISPATCH_OTHER_RETRIES`: a timeout costs a whole timeout per attempt, and the next
  collection retries it anyway; an unusable answer is retried the same way. Each attempt reads the
  clock afresh, since the plan is written from the half-hour holding it. Only the last failure is
  said, at WARNING, with the number of attempts; the earlier ones are DEBUG.
- **A worker's problem records outlive its handler** (`_TARIFF_PROBLEMS`, `_DISPATCH_PROBLEMS`,
  keyed by `worker_key`): the worker builds a new handler after every failed collection, and a
  record on the handler forgot what had been said, so an outage made a daily warning new again.
- **The plan and the completed dispatches fail separately** (`_dispatch_problems`), each once per
  outage, because a completed dispatch leaves the API about 12 hours after it ends and a failing
  plan must not lose it. Octopus fails plan requests often and transiently. **Every device's plan
  is read before anything is written**, so a device that fails leaves the current plan unwritten
  rather than written without it.
- **The current plan** (`octopus_planned_dispatches`) is summed over devices, one point per
  half-hour from the current one to `PLAN_AHEAD_HOURS`, **every half-hour written, 0 where none is
  planned**, so a dispatch a revision drops is overwritten, and as far as the last plan was written
  (`_plan_written_to`), so a shorter plan overwrites what a longer one planned past its end. A
  dispatch's energy is split equally over the half-hours it touches, because a planned dispatch
  starts on a half-hour and its energy is per half-hour covered, so an equal split gives each
  half-hour what Octopus planned for it. **Energies keep Octopus's sign**, import negative, on the
  plan as on the completed dispatches, and arrive as strings, the `Decimal` scalar's
  serialisation. `dispatches` counts
  the dispatches, so a dispatch with no energy still reads as planned, and is the field to test.
- **Revisions** (`octopus_planned_dispatch_revisions`) are written only when a device's plan differs
  from the last one this process saw, each under `device` and `issued` tags so none replaces
  another. A restart writes the first plan again, as a revision. An empty plan is a revision too:
  one point, at the issue time, `slots=0`.
- **Completed dispatches** (`octopus_completed_dispatches`) are one point per dispatch at its start,
  not per half-hour: nothing reads them ahead, and a point per dispatch is what keeps one value per
  dispatch as Octopus revises it.
- **`Decimal` fields are taken as a number or a numeric string**, because the schema does not say
  which Octopus sends.

**Rejected:**

- Keeping only the latest plan: a plan that is revised, or not followed, would leave no trace, and
  a car can charge off-plan even 30 minutes ahead.
- Teaching the control's reads to pick the latest revision out of the revisions, so the plan is
  stored once: new query logic in the control loop for one source's data. The current plan is
  stored a second time instead, and read as a published series is.
- Writing a revision on every poll rather than when it changes: about 288 series a day each
  identical to the one before, for nothing a reader could not get from the first.
- The revisions' `issued` tag as MCP's instance axis: see `architecture/mcp-server.md`.
- The deprecated `plannedDispatches`; and
  `applicableRates` as a source of slots, which answered the account's rates for the window asked,
  not a half-hourly schedule.
- Working out in code whether a half-hour was billed cheap: that is a tariff rule Octopus changes,
  left to a control's rules.

**Accepted limitations:**

- **Each revision adds a series and an `issued` tag value, without bound.** InfluxDB 1.x refuses
  writes to a tag past `max-values-per-tag`, 100,000 by default, so an install revising its plan
  48 times a day would reach it after nearly six years, as rejected revision writes; the current
  plan and the completed dispatches are unaffected. A retention policy on the database, or
  deleting old revisions, keeps it below.
- On an account with several devices, two devices revised at the same poll share an `issued` value,
  so their revisions are told apart by the `device` tag only, which MCP does not group by.
- A plan reaching past `PLAN_AHEAD_HOURS` is written to its end, and until a later plan overwrites
  that point its newest point lies past the horizon, so the age a control reads is understated
  while it does. Plans run to the next morning, well inside a day.

## Hue

**Build every bridge request URL through `Hue._api_base()`** (`https://<host>/api/<user>`), shared
by the read path (`get_data_from_hue_bridge`) and the MCP write path (`_put_light_state`). The bug
this prevents existed in *two* copies of the same f-string, which is exactly how one path silently
keeps it.

The host passes through `_url_host()`, which brackets a bare IPv6 literal:
`https://2001:db8::1/...` is ambiguous because everything from the first colon parses as a port.
Hostnames, IPv4 literals and already-bracketed values are returned unchanged, so it is idempotent.
Bracketing is a URL-construction concern only - `get_data()` tags the point with
`self.settings['hue']['host']` verbatim, because normalising the tag would change series identity
for anyone already running an IPv6 bridge.

### Bridge slots

`enumerate_bridges()` (`johomu/philipshue.py`) is the single source of truth for which bridges
are configured, shared by `validate_settings()`, the worker spawner and the CLI modes.

Slot 1 is the unnumbered `host`/`user` pair; further bridges are `hostN`/`userN`, uncapped. **Slot
numbers carry no ordering, need not be contiguous, and nothing renumbers.** The slot number *is*
the binding between a host and its token, so a vacated slot stays vacant rather than shifting the
ones above it onto the wrong credentials - which fails silently, the surviving bridge presenting
as a bad token rather than a config error. `bridge_field_names()` is the only place that knows the
numbering; never build `f"host{n}"` at a call site.

The severity split is load-bearing:

- **Fatal `ConfigError`** for self-contradictory config: a non-canonical slot field (`host1` is
  canonical, `host02` is not), a non-string host, or two slots addressing the same bridge -
  compared via `_comparable_host()`, which normalises IPv6 spelling and hostname case *for
  comparison only*.
- **Warning** for "not usable yet": no host, or a host whose token is blank, a placeholder or an
  unsubstituted sentinel. `example_settings.yaml` ships `hue` in `sources:` beside a placeholder
  token, so a fresh install is exactly that state; raising would stop every collector and break
  the packaging suite's invariant that the example's placeholders pass validation while workers
  merely retry.
- **DEBUG** for a leftover `userN` with no `hostN`, the resting state after `--remove`, which
  blanks the token and leaves clearing the host as a separate step.

Warnings are opt-in via `validate_settings(..., warn=True)` and used only by `--check-config`.
`validate_settings()` runs inside `load_settings()`, so unconditional logging would repeat per
source at startup and again on every failure-triggered handler rebuild.

### Which bridge a handler collects from

`Hue.bridge()` resolves `self.instance` against `enumerate_bridges()`. `instance=None` means the
first configured bridge, which keeps a single-bridge install - and every caller constructing a
handler without an instance, notably the MCP tools - behaving as it did before slots existed.
`_api_base()` and `get_data()` both build from the resolved bridge, so a worker uses its own
bridge's host and token rather than slot 1's.

An instance matching no configured bridge, a malformed block, or no usable bridge raises
`ConfigError`, not `SourceConnectionError`, so a worker whose bridge has gone stops instead of
authenticating in a loop forever. That is where acceptance criterion 6's intent lands: per worker,
rather than fatally at load time.

The `host` tag is passed through `escape_key_or_tag_value()` and **never normalised**.
`send_data()` escapes field keys and takes the header verbatim, so a host containing a comma,
equals sign or space would end the tag set early and silently write a corrupt point - while
rewriting the value would change the series identity of an install already running IPv6.

### Redact the token from every Hue message

The token sits in the URL path, and `requests` puts the request URL into its exception messages -
both `Max retries exceeded with url: /api/<token>` and
`503 Server Error ... for url: https://host/api/<token>/...`, confirmed by reproduction. So pass
every Hue error through `Hue._redact()` before raising it. Without it one unreachable
bridge wrote the token to the journal and `/var/log/johomu.log` via the worker loop's
`Source '%s' failed` line, and handed it to any connected MCP client, since a
`SourceConnectionError` from a tool is returned to the caller.

Only the token is replaced, with `<redacted>`; host, status and underlying cause survive verbatim
so a failure stays diagnosable from the log alone. An absent, blank or non-string token
short-circuits the replacement, because `"".replace()` splices the marker between every character.
The wrapped cause (`raise ... from e`) deliberately keeps the unredacted text: the cause chain must
be preserved and is only exposed by printing a traceback, which no path does for these errors.

Hue is the only source needing this - every other passes credentials via an auth tuple, digest auth
or a header. Pre-5.2 logs still contain the token; see SECURITY.md for the revoke advice.

`_redact()` covers *every* configured bridge's token, not just the resolved one, so it is safe to
call from an exception handler and cannot miss a token from an unexpected slot.

### The systemd-creds caveat

A credential migrated to systemd-creds reads as unset when `--check-config` runs by hand, because
systemd mounts `$CREDENTIALS_DIRECTORY` only for the service. `_credstore_caveat()` appends the
explanation **to the unset-token warning itself**, and only when `CREDENTIALS_DIRECTORY` is unset -
under the service the value really was substituted, so an unset token is genuinely unset and the
note would misdirect.

Attach it to the finding it explains rather than reporting it once per run. Emitted per run it also
landed beside "no Hue bridge is configured", an absent host with no credential involved, sending
the reader to the credential store for something that was never missing. It reaches the runtime
`ConfigError` from `Hue.bridge()` for free, since that reuses the same warning text.

## Speedtest

`get_data()` rejects an implausible `ping` of 5000 ms or more as a `SourceConnectionError` rather
than writing it.

speedtest-cli's `get_best_server()` times each of the 3 latency probes per candidate server with a
hardcoded 10-second connection timeout, baked into `SpeedtestHTTPConnection`/
`SpeedtestHTTPSConnection`'s constructor default and never overridden, so it applies regardless of
the `timeout` passed to `speedtest.Speedtest()`. A probe that does not complete raises
`socket.timeout`, which is penalised with a hardcoded `3600` seconds instead of a real sample. The
3 samples are summed, divided by a fixed 6 and converted to milliseconds, so a genuine measurement
cannot exceed `(3 * 10 / 6) * 1000 = 5000` ms. When every probe to a server fails - observed during
a transient network blip - the reported `ping` is around 1,800,000 ms and would otherwise be
written as though real.

## Nuki and MQTT

`MqttDataHandler` (`johomu/mqtt.py`) owns the transport: connect, subscribe from inside
`on_connect` - a subscription issued before the CONNACK completes can be silently lost - collect
for a fixed window, disconnect. Broker config comes from the shared top-level `mqtt:` block,
mirroring `influx:`, because the broker and its `mqtt-password` credential are per-install
infrastructure rather than per-source.

The per-interval snapshot works over MQTT only because Nuki publishes every state topic with the
retain flag set, so a short subscribe window receives the last-known state of every provisioned
lock - equivalent to an HTTP GET.

Map failures strictly. Bad credentials arrive asynchronously as a failed CONNACK, never as an
exception from `connect()`, and a broker that accepts TCP but never completes the handshake raises
`SourceConnectionError` rather than returning an empty result. Either would otherwise masquerade as
"no data".

`Nuki` (`johomu/nuki.py`) holds vendor logic only: filtering to known state topics (command and
event topics are ignored), grouping by device ID, labelling each lock with its Nuki-app name, and
renaming `state`/`doorsensorState` to `stateValue`/`doorsensorStateValue`. Grafana visualises
numeric fields far better than text, so these are always written as their raw numeric code, and a
code with no documented meaning is written through unchanged. See UNITS.md for what each means.

`paho-mqtt` is a source-specific runtime dependency like `speedtest-cli`, pure Python so the
`.deb`'s `Architecture: all` design holds, and is imported only in `johomu/mqtt.py`.

### One point per lock (5.3)

`parse_nuki_data()`/`decode_stream_message()` return `{device: {field: value}}`, and
`Nuki.send_data()` writes one point per lock tagged `device=<lock>` with bare field keys,
delegating each to the base implementation with the header swapped in - the same idiom
`send_heartbeat()` uses, so spooling and the `InfluxWriteError` contract are the base's rather
than reimplemented.

- **Every lock in one cycle shares a timestamp.** Letting each call default independently would
  scatter one snapshot across a second or two, so "what was the state at time T" could see one lock
  and not another.
- **A failure on one lock does not stop the rest.** Each is attempted and one error raised at the
  end. The failure is a lock name that cannot be written - a newline in it - since an outage never
  raises: the writer holds those points.
- `MCP_INSTANCE_TAG = "device"`, and `MCP_LIVE_STATE_COVERS_ALL_INSTANCES = True` because Nuki is
  the only source whose one live read covers every producer - a single retained-state subscription
  returns all locks, unlike Hue where each bridge needs its own handler.

The broker `host` tag was dropped in the same change rather than as a separate series break: every
lock arrives through one broker, so it identified nothing, and moving broker should not start a new
series.

**This was a breaking change to emitted data, and the field-key prefix was the original mistake.**
Before 5.3 every lock's fields were flattened into one shared point with the lock's name built into
each field key (`Front_Door_Lock_stateValue`), which is why the lock could not be queried as a
dimension. Existing history keeps working but sits in different series from new points.

### Discriminate on the payload's shape, not on whether data was given

`send_heartbeat()` sets its own `collector_status` header and passes a flat `{field: value}` dict
through the *same* `send_data()`, and the streaming path passes per-device data explicitly. So
"was `data` given?" cannot tell them apart. `_is_per_device()` decides on every value being a
mapping, since a lock always carries a dict of fields and a field never does.

Getting this wrong treated `ok`/`consecutive_failures` as lock names whose scalar values were then
skipped, so **Nuki wrote no heartbeat at all**, silently, with only warnings - the exact gap the
heartbeat exists to prevent.

**A `MagicMock` handler cannot catch this**, because its `send_data` never runs the source's own
override - such a test asserts what `send_heartbeat` *asked for*, never what the handler *did*.
`test_every_source_actually_writes_a_heartbeat_point` drives a real handler per source down to the
HTTP boundary, across every source, because the break is one subclass violating a shared contract.

### Name external values with `!r` in every message

A lock name comes from the retained MQTT `name` topic, and one containing a newline turned a
per-lock failure message into *two* journal lines: the worker logs `Source '%s' failed: %s`, so a
forged entry with its own timestamp and ERROR level appeared as though the daemon wrote it, and the
same text reaches an MCP client as a tool error.

`escape_key_or_tag_value`'s own message was already safe; the prefix wrapped around it was not.
Sweep rather than patching the reported line - the same shape existed in `mcp_write`'s
unreachable-bridge list and `mcp_read`'s all-instances-failed message, both of which reach a
client. Report the name still, just escaped: a failure has to stay diagnosable from its output.

### A refusal is charged once per attempt, not once per lock

With the in-memory buffer, calling the base `send_data()` per lock flushed the backlog per lock,
charging a waiting point one refusal each time: a five-lock install spent all of
`MAX_POINT_REJECTIONS` in one cycle. `send_data()` took a `flush=` for Nuki to pass for its first
lock only. The writer posts from its own thread on its own timer, so writing a point no longer
posts anything and `flush=` is gone; the property it protected is now the writer's retry file,
held by `test_a_refusal_is_charged_once_per_attempt_however_many_points_arrive`.

## The Nuki device-tag migration

`scripts/migrate-nuki-device-tag.py`, shipped to `/usr/share/johomu/` and documented in
`UPGRADING.md`. Points that cost real debugging:

- **It cannot be InfluxQL.** There is no UPDATE; `SELECT ... INTO` preserves existing tags via
  `GROUP BY *` but has no syntax to set a tag to a new literal, which is the entire job; and the
  lock name lives in the field *key*, which InfluxQL has no expression to operate on.
- **Two phases, separately invoked.** Phase 1 is non-destructive by construction - the new format is
  a different series - so old and new coexist and backing out means not running phase 2. Phase 2 is
  driven by a manifest phase 1 writes and scoped by the old `host` tag, so it can only drop what
  phase 1 confirmed it carried across. An earlier version did an unscoped `DROP SERIES FROM "nuki"`,
  which would have destroyed the migration's own output.
- **It reads no credentials on any install type.** A fallback to `settings.yaml` where it happens to
  be readable would make the safeguard depend on how you installed. It needs `requests`, which the
  package keeps in its venv, so the documented invocation is `/opt/johomu/venv/bin/python3` -
  a bare `python3` fails where `python3-requests` is absent.
- **Its value formatter duplicates `_format_field_value()` and must stay identical.** It emitted the
  `i` integer suffix at first; a field's type is fixed by its first write, so that established these
  fields as integer and every subsequent *collector* write failed with a 400 type conflict - the
  migration would have broken the running collector. Only writing both outputs to one real InfluxDB
  surfaces it, and a test pins the equivalence for every value shape. It is deliberately stricter in
  one respect: a numeric value on a text field is still quoted.
- **Its field list is a superset of the collector's, and was hand-copied wrongly.** Listing a real
  database's field keys found `stateName`/`doorsensorStateName` - text state names an earlier release
  wrote before the numeric rename - still holding years of points and absent from the copy, so the
  migration halted on the very data it exists to rescue. Without the halt, phase 2 would have deleted
  them. Test a migration against real data from the previous release, not a fixture matched to its own
  assumptions.
- **The split is longest-known-suffix, and the underscore in the comparison is load-bearing**: a key
  merely *ending* in a field name is not ours and must halt. Longest-match itself is unreachable
  today - two known fields could only both match if one ended with `_<the other>`, and none contains
  an underscore - so no test kills it. Documented as the guard for a future underscored field rather
  than left looking tested.
- **Halt, never skip.** An unrecognised field key stops the run with nothing written: a skipped key is
  data silently left behind that phase 2 would then delete, and it would look like success.
- **Statements travel in a POST body, never the URL.** The rewrite phase names every old field key in
  one `SELECT`, one per lock per field, so a ten-lock estate is kilobytes of statement, and in a
  request line a reverse proxy can refuse it - failing the migration on a statement InfluxDB would
  have accepted. The same shape the read layer hit, which is why `build_edge_time_query` selects `*`.
  POST verified equivalent to GET on real 1.8 and 2.7 for every statement this script issues.
- **v2 has no `DROP SERIES`, so phase 2 differs by version.** Its v1-compatibility endpoint answers
  HTTP *200* carrying `{"error": "not implemented: DROP SERIES"}`, verified on 2.7, so the error check
  catches it rather than mistaking it for success - but it can never succeed. Phase 1 works fully on
  v2, so the operator would be left with migrated data and no way to finish; phase 2 translates that
  one rejection into the `/api/v2/delete` request that does work, built with `json.dumps` because the
  predicate's own value contains double quotes and hand-assembly produced invalid JSON. The emitted
  command was run verbatim against a real 2.7 (204, old `host=` series gone, migrated `device=` kept).
  It is deliberately not run automatically: it needs the organisation, which the script cannot know and
  must not guess for a delete that cannot be undone. Only "not implemented" is translated; any other
  failure surfaces as itself.

## Sweep `tests/integration/` when emitted data changes

Integration tests are deselected from the default `pytest` run because they need a broker, so a green
local run says nothing about them - and `pytest -m integration` *without* a broker skips cleanly, so it
proves nothing either.

When a change alters a measurement, tag set or field key: grep `tests/integration/` for the old names;
run that suite against a real broker (`MQTT_TEST_BROKER_HOST`/`MQTT_TEST_BROKER_PORT` point it
anywhere, so a throwaway `eclipse-mosquitto:2` container is enough); then mutate the product back and
confirm the test fails, since an assertion surviving the old behaviour was never testing the new one.

## Streaming (5.1)

MQTT sources are event-driven rather than timer-polled. `MqttDataHandler` sets `STREAMING = True` and
`stream_mqtt_messages()` holds the subscription open, so a state change is written the instant its
retained message arrives.

**The paho network thread only enqueues.** It puts decoded messages onto a bounded `queue.Queue`, and a
single worker thread (`_run_stream_loop`) drains it and does all InfluxDB I/O - both the immediate
per-message write and the periodic snapshot. A slow write must never stall paho's keepalives, which
would drop the connection and lose exactly the transient events streaming exists to capture. On
overflow the oldest queued message is dropped: freshest state wins, and the snapshot resyncs anyway.

`general.streams()`, which `_should_stream()` in `johomu/cli.py` calls, gates the stream path on
`STREAMING` *and* a non-`None` `STREAM_TOPIC_FILTER`, so an MQTT transport with no concrete source wired
yet keeps polling rather than subscribing to `None` forever. Validation asks the same predicate before
refusing a polling-only setting such as `at`, so the two cannot disagree. When eligible, the worker runs a blocking
`stream_source_data()`/`_StreamSink` instead of the poll-then-sleep cycle.

The per-`interval` poll stays as a full-state safety-net snapshot **and** an active health probe. It
hits the same broker as the live stream, so its failure correlates with the stream being down and it
drives the heartbeat's `ok`/`consecutive_failures` - unless a message arrived since the last tick. A
healthy-but-idle lock sends nothing for hours, so the probe proves it live; a live stream with a flaky
one-off probe stays healthy on the message. A failing probe never tears the stream down, since paho
reconnects genuine drops and re-subscribes to redelivered retained state. Shutdown disconnects cleanly
on the main thread (`run_one_worker()`) and in the pool, which waits up to `WORKER_STOP_SECONDS` for its
workers on the way out; a reload that changes a streaming source's settings disconnects and reconnects it.

Emitted data is unchanged, so this is a behaviour change and not a breaking one, and there is no new
config - streaming is a property of the transport, not an option.

`Nuki.decode_stream_message()` (with `STREAM_TOPIC_FILTER = "nuki/+/+"`) is the per-message vendor
decode, the event-driven counterpart to `parse_nuki_data`, reusing `_decode_field` and remembering each
device's retained `name` as its **device label** - the `device` tag value, not a field-key prefix, since
5.3 made field keys bare - and warning on a duplicate-name collision as the snapshot path does. The snapshot path is untouched, so existing Grafana panels keep working, just denser.

## MyEnergi multiple devices

Each of `zappi`/`eddi`/`harvi` collects one worker per configured device, registered through
`_INSTANCE_ENUMERATORS` like Hue's bridges. `enumerate_devices()` (`johomu/myenergi.py`) is the single
source of which devices are configured, shared by validation, the worker spawner and the handler's own
`device()` resolution, returning `(devices, errors, warnings)` so both instanced sources report problems
alike.

- **Two config shapes, and both may appear together.** A `serial` at the top of the block is the legacy
  single-device form; its `label` is optional and defaults to the source name, which keeps such an
  install writing `device=zappi` as before and is why this needed no data migration. A `devices:` list
  adds more, each naming its `label` explicitly - there is no sensible default for a second device, and
  deriving one from the serial would give exactly the unreadable tag values that tagging by label avoids.
  `fields` resolves device-first, then block-level, then everything the API returns.
- **Labels are the emitted `device` tag and must be unique across all three blocks.** The types share the
  `myenergi` measurement, so a zappi and an eddi agreeing on a label would merge into one series carrying
  both devices' fields. Check whenever any of the three is selected, never per block, because per-block
  checking misses precisely the collision that matters.
- **`MCP_TAG_FILTERS` on the three subclasses is gone.** `mcp_tag_filters()` supplies
  `{"device": <this device's label>}` per instance, and carries the type discrimination the old static
  filter provided: without a device filter, a read of the `myenergi` measurement returns all three types.
- **`shares_measurement()` decides whether discovered tag values can be trusted.** Once `device` carries
  an arbitrary label, a value found in the data cannot be attributed to a type - so for a shared
  measurement the *configured* devices are the allowlist and `discover_tag_values()` is not called at all.
  A source owning its measurement still unions discovered with configured. Reported series are filtered to
  the allowlist either way. Consequence: a decommissioned MyEnergi device's history stops being reachable
  by label, where a Hue bridge's does not.
- **`heartbeat_tags()` is overridden** to tag `device` rather than the base's `host`: a MyEnergi instance
  is a device label, and a health series tagged differently from the measurement it reports on cannot be
  joined to it. This adds a tag to a legacy install's heartbeat where there was none - a deliberate
  emitted-data change on a liveness signal, noted in UNITS.md.
- **`worker_label()` collapses an instance equal to the source name**, or every log line for a legacy
  install would read `zappi@zappi`. `worker_key` keeps the instance, being an identity rather than a label.
- **`myenergi.auth_serial` optionally overrides the digest username**, defaulting to the device's own
  serial as every install already sends. The credential is account-scoped - the real zappi serial
  authenticates against all three endpoints, verified live - but that is evidenced rather than proven for
  a second device of one type, since the test account has one zappi. The override exists so discovering
  otherwise needs no config change.

## MyEnergi device selection (`johomu/myenergi.py`)

The status endpoints are per device **type** (`cgi-jstatus-Z`/`-E`/`-H`) and each returns every device of
that type on the account, so the configured `serial` picks one out in `_select_device()`. It used to take
index 0, with two consequences on one line: a second device of the same type was never collected whichever
serial was configured, and an account owning none of that type raised `IndexError`, which the worker
loop's broad handler caught and retried forever logging only "list index out of range".

- **`sno` is the serial field**, confirmed against the live API as the only key whose value equals the
  configured serial. `deviceClass` and `productCode` are also present if type identification is wanted.
- **Compare both sides as strings.** An all-digit serial in `settings.yaml` is an `int` unless quoted, so
  a raw comparison would never match and would present as a wrong serial rather than a type mismatch.
- **The two failure modes take different exception types**, because one is worth retrying and the other
  never is. No device of that type is a `SourceConnectionError` - a device can legitimately be
  mid-provisioning, and an absent response key is not distinguishable here from a temporary API oddity.
  Devices present but none matching the serial is a `ConfigError`: the account is reachable and the type
  exists, so the serial is simply wrong, and that worker should stop rather than back off forever.
  Swapping either type is mutation-tested.
- **The `ConfigError` names the serials the account does report**, which is the difference between a
  message the operator can act on and one that only says no. A missing response key is treated as an empty
  list rather than allowed to raise `KeyError`, which would escape the same exception contract the
  `IndexError` escaped.
- `sno` is written as a field on any install with no `fields` list configured, since the whole device dict
  is returned then. Long-standing behaviour, worth knowing before adding a `fields` list changes what a
  dashboard sees.

## Reading back (`johomu/influx.py`)

`influx.py` owns both directions: `DataHandler.send_data()` writes, and the second half answers what is in
the database - `resolve_db`, `run_query`, the query builders, `discover_measurement_keys`,
`discover_tag_values`, and the identifier validation and quoting they rest on.

The read half lived in `johomu/mcp_read.py` until the control work needed it. A control process reads
its inputs from InfluxDB and is meant to run with the MCP server absent entirely, so importing that module
would have pulled `mcp`, `anyio`, `pydantic`, `starlette` and `uvicorn` into every control process just to
ask what the last temperature reading was.

**Half the injection defence is here, and which half matters.** What moved is the *primitives* every
query path is built from - `_validate_identifier`, `_quote_identifier`, `_quote_string_literal`,
`resolve_db`, `run_query`, the discovery calls and the single-point builders (`build_latest_query`,
`build_edge_time_query`). A measurement and its tags come from the static schema, a field must match a
live-discovered key, and every identifier is charset-validated and quoted before it reaches a query
string. Never add a query path that goes around them - a second way to quote an identifier is how the
first one stops being the only one.

The larger builders stayed in `mcp_read.py` and import those primitives from here: `build_query`,
`_select_and_group` and `build_panel_query` are still there, as `architecture/mcp-server.md` says. So
is what a tool *accepts*, which describes the MCP surface rather than how InfluxDB is talked to:
`parse_time_bound`, which re-emits a time as RFC3339, the aggregation map, and the schema objects that
describe a source to a model. The dependency test the move was for still holds - `johomu.influx`
imports no HTTP-server stack, so a control process reads InfluxDB without loading one.
