#!/usr/bin/env python3
r"""Replay a planned control's estimator and planner offline, against its records or a simulated plant.

A diagnostic tool, run by hand from a source checkout. It drives the package's own
``Lookahead``, ``BiasEstimate`` and ``StateEstimate`` - not a reimplementation of them - so
what it shows is what the running control would have decided from the same numbers.

  fetch      Save a control's records from InfluxDB's ``control`` measurement to a file.
  estimator  Replay the bias and state estimate over recorded cycles, beside what was recorded.
  plans      Replay the plan recorded cycles made, from their recorded estimate, bias and
             backoff, and print each one's choice, intended reading, shortfall and cost beside
             the ones recorded.
  simulate   Run a night closed-loop against a simulated room that differs from the model by a
             constant offset, responds late, and reads with noise.

The control document is a JSON file: ``get_control``'s answer, or the document by itself, in
either layout: one stored before 7.1 is read as the control reads it.

Inputs are read as the control reads them, through ``toinflux.lookup.value_at``, from the
readings and stored forecasts ``fetch --document`` saves beside the records: each cycle sees
only the forecasts that existed at its own time. ``--input name=value`` holds an input at a
value instead, and is the only source for one whose data was not saved. An input with no value
from either takes its ``fallback``, as the control's does. A ``difference`` input reads, as the
control reads it, the change between its two newest readings at the present step, and its
``fallback`` at later ones. The clock is read as the control reads it.

How this differs from the running control, so a result is read for what it is:

  * ``Lookahead.horizon``, ``_future_bindings`` and ``_step`` are overridden in a subclass, and
    ``_cycle_seconds``, ``_option`` and ``ladder`` are read, to plan over ``plan.horizon_hours``
    from the saved data. A change to any of them breaks this script, not the service;
    ``tests/test_replay_planned_control.py`` runs every command so it shows in CI.
  * A stored forecast slot counts as existing at a cycle where it could have been written by
    then, which is at most one slot generous, and holds the last value written to it, which may
    be a later forecast than the cycle saw. Readings and forecasts are read without an input's
    ``instance``, and published values (a tariff's rates) are not saved: give those with
    ``--input``. A reading's ``max_age`` is the input's own, or any age where it sets none.
    A ``difference`` input whose field is forecast must be given with ``--input``: the control
    takes the forecast's change over the source's collection interval, which is in the
    settings rather than the document.
  * ``estimator`` replays every recorded cycle that read a value, planned or not, from the
    first record's bias, and learns only across a cycle that began when the last prediction
    was due, as the control does. The filtered estimate starts at the first reading, where the
    control's carries on from before the night. A recorded level between two stages is the
    mix of them that delivers it.
  * ``plans`` gives the planner no device commitments: each cycle starts with the devices as
    the previous record's level left them and nothing held by a minimum transition, so a first
    step can choose a move the control could not have offered then. The records do not hold
    what would tell.
  * ``simulate`` runs one cycle as: filter the reading, plan, apply the first step's option
    for the whole cycle. A mix is applied as the output it averages to, not time-shared within
    the cycle, and devices' minimum transitions are not enforced. The devices start, and stay
    through ``--delay``, with every output at 0. ``tests/test_closed_loop.py`` runs the real
    ``ControlProcess`` against a simulated plant and is the authority on what the control
    does; this is for asking what-if questions quickly.
  * ``--limits-only-while-acting`` is a hypothetical planner change, not a setting: limits are
    dropped on steps where the control may not act, whether it leaves its devices in a state or
    leaves them unchanged.

``fetch`` takes where to read from the installation's settings file, ``--settings``, by default
``settings.yaml`` in the project root as ``sendtoinflux.py`` does: InfluxDB's URL, the database the
control records go to (the ``controls`` section) and each source's database, read as the service
reads them. ``--url``, ``--database`` and ``--source-database`` override the file, and are needed
only for what it does not say. The InfluxDB user and password are taken from the file where they
are real values; on a packaged install they are in systemd-creds, which only the service can
read, so ``fetch`` asks for what the file does not hold. Only InfluxDB 1.x is spoken: a settings
file with an InfluxDB 2.x token is refused.

  replay-planned-control.py fetch --control conservatory_heating \\
      --from 2026-12-04T23:00:00Z --to 2026-12-05T07:00:00Z --document doc.json --output night.json
  replay-planned-control.py fetch --settings /etc/send-to-influx/settings.yaml --control ...
  replay-planned-control.py estimator doc.json night.json
  replay-planned-control.py plans doc.json night.json --input car_charging=0 --at 02:01
  replay-planned-control.py simulate doc.json --start 2026-12-04T23:30:00Z --offset -0.8 \\
      --delay 12 --sensor-sd 0.15 --input outside=10.2 ...
"""

__author__ = "Gavin Lucas"
__copyright__ = "Copyright (C) 2026 Gavin Lucas"
__license__ = "MIT"

import argparse
import base64
import dataclasses
import datetime
import getpass
import json
import math
import os
import random
import sys
import urllib.parse
import urllib.request

import yaml

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), os.pardir))

from toinflux.control_process import PREDICTION_TOLERANCE  # noqa: E402
from toinflux.control_record import RECORD_SOURCE, record_destination  # noqa: E402
from toinflux.controls import (  # noqa: E402
    is_clock_input,
    parameter_devices,
    rule_constants,
    section,
    upgrade_layout,
)
from toinflux.exceptions import ConfigError  # noqa: E402
from toinflux.general import source_class  # noqa: E402
from toinflux.credentials import PLACEHOLDER_VALUES, SENTINEL_PREFIX  # noqa: E402
from toinflux.influx import FORECAST_FIELD_RE, _quote_identifier, _quote_string_literal, resolve_db  # noqa: E402
from toinflux.lookahead import Lookahead  # noqa: E402
from toinflux.lookup import value_at  # noqa: E402
from toinflux.planner import drift_of  # noqa: E402
from toinflux.plant_model import BiasEstimate, StateEstimate, bias_bound, bias_hours  # noqa: E402
from toinflux.schedule import clock_reading  # noqa: E402

#: The settings file fetch reads where --settings names none, as ``sendtoinflux.py`` defaults.
DEFAULT_SETTINGS = os.path.join(os.path.dirname(os.path.abspath(__file__)), os.pardir, "settings.yaml")

#: How long the InfluxDB query may take, in seconds.
QUERY_TIMEOUT = 60

#: The most of InfluxDB's answer fetch keeps, in bytes, so a range asked for by mistake cannot
#: exhaust memory.
MAX_ANSWER_BYTES = 256 * 1024 * 1024

#: How far before the night fetch reads inputs from, so a reading or forecast slot covering its
#: first cycle is included.
LOOKBACK_SECONDS = 3 * 3600

#: How far past what a plan made at the night's last cycle reads that fetch reads forecasts to:
#: one slot of the longest a source writes, the half hour.
AHEAD_SLACK_SECONDS = 1800


class Replay(Lookahead):
    """A Lookahead that plans with fixed inputs and the document's horizon, not stored forecasts."""

    def __init__(self, document, fixed, limits_only_while_acting=False, stored=None):
        """Read the document, and keep the values to plan with.

        Args:
            document (dict): the control document
            fixed (dict): input name -> the value it holds throughout
            limits_only_while_acting (bool): drop limits on steps where the control may not act
            stored (dict or None): input name -> (lead hours its field names or 0, readings,
                lead hours -> forecast slots), from :func:`_stored_inputs`
        """
        super().__init__(document)
        self.fixed = fixed
        self.stored = stored or {}
        self.limits_only_while_acting = limits_only_while_acting
        model = self.model
        if model is None:
            sys.exit(f"the document's model cannot be used: {self.model_problem}")
        #: The model, which a replay always has: ``model`` as its type cannot say so.
        self.plant = model
        if self.horizon_seconds is None:
            sys.exit("the document has no plan.horizon_hours, which a replay needs in place of stored forecasts")

    def values_at(self, moment, needed=None, now=None):
        """Return the bindings at a moment: the rule constants, the saved inputs, the fixed ones and the clock.

        Args:
            moment (float): unix seconds the values are for
            needed (collections.abc.Iterable or None): the inputs that must have a value; the
                plan's, where None
            now (float or None): unix seconds the question is asked at, the cycle being
                replayed; the moment itself where None

        Returns:
            dict: name -> value
        """
        now = moment if now is None else now
        values = rule_constants(self.document)
        wanted = {}
        for name, (offset, readings, series) in self.stored.items():
            wanted[name] = moment + offset * 3600.0
            earlier = [point for point in readings if point[0] <= now]
            if self.inputs[name].get("difference") is True:
                change = self._difference_at(name, moment, now, earlier, series)
                if change is not None:
                    values[name] = change
                continue
            found = value_at(
                moment + offset * 3600.0,
                now,
                reading=None if offset or not earlier else earlier[-1],
                max_age=self.inputs[name].get("max_age"),
                forecasts=series,
            )
            if found.found:
                values[name] = found.value
        values.update(self.fixed)
        for name, spec in self.inputs.items():
            if is_clock_input(spec):
                values[name] = clock_reading(spec.get("field"), moment, self.zone)
            elif name not in values and "fallback" in spec:
                values[name] = float(spec["fallback"])
        needed = self.reads if needed is None else needed
        missing = sorted(name for name in needed if name not in values and name != self.controlled)
        if missing:
            # A look-ahead input needs data for later than the moment, so each says which time.
            which = ", ".join(f"{name!r} for {_clock(wanted.get(name, moment))}" for name in missing)
            sys.exit(
                f"no value from what fetch saved, asked at {_clock(now)}: {which}; save a longer range, or give "
                f"each one with --input name=value"
            )
        return values

    def _difference_at(self, name, moment, now, earlier, series):
        """Return a ``difference`` input's value at a moment, as the control takes it, or None.

        At the present, the change between the two newest readings, where the newest is young
        enough; later, nothing, so the fallback stands in, as it does live for a field with no
        forecast.

        Args:
            name (str): the input
            moment (float): unix seconds the value is for
            now (float): unix seconds the cycle being replayed ran at
            earlier (list): the input's saved readings at or before ``now``, oldest first
            series (dict): its saved forecasts, lead hours -> slots

        Returns:
            float or None: the change, or None where there is none to take
        """
        if moment > now:
            if series:
                sys.exit(
                    f"input {name!r} is a difference whose field is forecast; the control takes the forecast's "
                    f"change over the source's collection interval, which the document does not hold: give it "
                    f"with --input {name}=value"
                )
            return None
        max_age = self.inputs[name].get("max_age")
        if len(earlier) < 2 or (max_age is not None and moment - earlier[-1][0] > max_age):
            return None
        return float(earlier[-1][1]) - float(earlier[-2][1])

    def horizon(self, forecasts, now):
        """Return the end of the document's horizon, which a replay plans to in place of forecasts.

        Args:
            forecasts (dict): unused: a replay has none
            now (float): unix seconds

        Returns:
            float: unix seconds
        """
        return now + self.horizon_seconds

    def _future_bindings(self, start, forecasts, now):
        return self.values_at(start, now=now), {name: "replay" for name in self.reads if name != self.controlled}

    def _step(self, start, seconds, values, backoff=0.0):
        step = super()._step(start, seconds, values, backoff)
        not_acting = step.holds or (step.options and all(o.rung is None for o in step.options))
        if self.limits_only_while_acting and not_acting:
            step = dataclasses.replace(step, lower=None, upper=None, limits=(None, None))
        return step

    def plan(self, estimate, now, model, backoff, states):
        """Return the plan a cycle would make.

        Args:
            estimate (float): the filtered reading
            now (float): unix seconds, the start of the cycle
            model (PlantModel): the model with the bias applied
            backoff (float): how far the limits are moved in
            states (dict): device name -> whether it is on as the cycle starts

        Returns:
            Plan: the plan
        """
        bindings = self.values_at(now)
        bindings[self.controlled] = estimate
        return self.outlook(estimate, bindings, now, {}, model=model, backoff=backoff, states=states).plan

    def outputs(self, rung):
        """Return the outputs the model takes for a ladder position, a mix's weighted as the planner's are.

        Args:
            rung (float): a ladder position, fractional for a mix

        Returns:
            dict: device name -> output
        """
        position = int(rung)
        lower = self._option(float(position), self.ladder[position].states).outputs
        if rung == position:
            return dict(lower)
        upper = self._option(float(position + 1), self.ladder[position + 1].states).outputs
        share = rung - position
        return {name: lower[name] * (1 - share) + upper[name] * share for name in lower}

    def rung_of_level(self, level):
        """Return the ladder position a recorded delivered level ran, a mix's between two stages.

        ``delivered`` is the level averaged over the cycle, so one that lies between two stages'
        levels was a mix of them; this is :meth:`Lookahead._level_of` the other way.

        Args:
            level (float): the level

        Returns:
            float: the position, the lowest or highest stage's for a level beyond the ladder
        """
        levels = [float(stage.level) for stage in self.ladder]
        if level <= levels[0]:
            return 0.0
        for position in range(len(levels) - 1):
            low, high = levels[position], levels[position + 1]
            if low <= level <= high:
                return position + (0.0 if high == low else (level - low) / (high - low))
        return float(len(levels) - 1)

    def states_of_level(self, level):
        """Return which devices a recorded level had on, for the planner's starting states.

        Args:
            level (float): the level

        Returns:
            dict: device name -> bool
        """
        return {name: output > 0 for name, output in self.outputs(self.rung_of_level(level)).items()}

    def estimators(self):
        """Return a fresh bias and state estimate, as the control builds them.

        Returns:
            tuple: (BiasEstimate, StateEstimate or None)
        """
        stages = section(self.document, "output").get("stages") or []
        bias = BiasEstimate(
            hours=bias_hours(self.plant, self.bias_hours),
            bound=bias_bound(self.plant, stages, parameter_devices(self.devices)),
        )
        return bias, (StateEstimate(noise=self.plant.noise) if self.plant.noise else None)


def _clock(moment):
    return datetime.datetime.fromtimestamp(moment, datetime.UTC).strftime("%H:%M")


def _rfc3339(moment):
    return datetime.datetime.fromtimestamp(moment, datetime.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _unix(text):
    return datetime.datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp()


def _load(path):
    with open(path, encoding="utf-8") as handle:
        return json.load(handle)


# In the current layout, as the control reads it: get_control returns a document as stored.
def _document(path):
    with open(path, encoding="utf-8") as handle:
        loaded = json.load(handle)
    return upgrade_layout(loaded.get("document", loaded))[0]


def _records(path, planned_only):
    """Return the recorded cycles that read a value, oldest first.

    Args:
        path (str): the file fetch saved
        planned_only (bool): only the cycles a plan decided

    Returns:
        list: dict per cycle, field name -> value
    """
    loaded = _load(path)
    rows = []
    for result in loaded.get("results", []):
        for series in result.get("series", []):
            rows.extend(dict(zip(series["columns"], values)) for values in series["values"])
    rows = [row for row in rows if row.get("input") is not None and (row.get("planned") or not planned_only)]
    if not rows:
        sys.exit(f"{path!r} holds no {'planned ' if planned_only else ''}cycles that read a value")
    return sorted(rows, key=lambda row: row["time"])


def fetch(args):
    """Save a control's records, and with ``--document`` its inputs' readings and stored forecasts.

    Args:
        args (argparse.Namespace): the parsed command line
    """
    settings = _settings(args)
    influx = settings.get("influx")
    influx = influx if isinstance(influx, dict) else {}
    if _real(influx.get("token"), "influx-token"):
        sys.exit(
            f"fetch: {args.settings_used!r} sets influx.token, so the installation writes to InfluxDB 2.x, "
            "and fetch speaks only the 1.x query API"
        )
    url = args.url or influx.get("url")
    database = args.database or record_destination(settings)
    _require(url, "InfluxDB's URL", "influx.url", "--url", args)
    # Before anything is asked for, a password included, and before urlopen, which would
    # otherwise open a file: URL as readily as an http: one.
    if urllib.parse.urlsplit(url).scheme not in ("http", "https"):
        where = "give --url" if args.url else f"set influx.url in {args.settings_used!r}, or give --url"
        sys.exit(f"fetch: InfluxDB's URL {url!r} is not http or https; {where} as http:// or https://")
    _require(database, "the control records' database", f"{RECORD_SOURCE}.db", "--database", args)
    measurements = _input_measurements(_document(args.document)) if args.document else {}
    databases = {}
    for source in sorted(measurements):
        section = settings.get(source) if isinstance(settings.get(source), dict) else {}
        databases[source] = dict(args.source_database).get(source) or resolve_db(section, influx)
    unnamed = [source for source, name in databases.items() if not name]
    if unnamed:
        # Each source writes to a database of its own; asking the control's database would find
        # nothing and save it as though the night had no readings.
        sys.exit(
            "fetch --document: no database found for "
            + ", ".join(repr(source) for source in unnamed)
            + f" in {_described(args)}; set the section's db, or name each with --source-database SOURCE=DB"
        )
    credential = _credential(influx)
    # Every value through the same quoting the server's own queries use: escaping the quote
    # alone lets a trailing backslash escape the escape.
    control, start, end = (_quote_string_literal(value) for value in (args.control, args.from_, args.to))
    saved = _query(
        url,
        database,
        credential,
        f"SELECT * FROM control WHERE control={control} AND time >= {start} AND time <= {end}",  # noqa: S608 - quoted
        f"control {args.control!r}",
    )
    if args.document:
        start = _rfc3339(_unix(args.from_) - LOOKBACK_SECONDS)
        live_end, ahead_end = args.to, _rfc3339(_unix(args.to) + _reach_seconds(_document(args.document)))
        saved["inputs"] = {"live": {}, "forecast": {}}
        for source, (live, forecast) in sorted(measurements.items()):
            reads = [("live", live, live_end, "readings")]
            if forecast is not None:
                reads.append(("forecast", forecast, ahead_end, "forecasts"))
            for kind, measurement, end, what in reads:
                answer = _query(
                    url,
                    databases[source],
                    credential,
                    _range_query(measurement, start, end),
                    f"{source!r} {what} in {measurement!r}",
                )
                if not _columns(answer):
                    print(
                        f"no {what} found for {source!r} in {measurement!r} of database {databases[source]!r} "
                        f"from {start} to {end}; check the source's db setting or --source-database",
                        file=sys.stderr,
                    )
                saved["inputs"][kind][source] = answer
    with open(args.output, "w", encoding="utf-8") as handle:
        json.dump(saved, handle)
    print(f"saved to {args.output}")


def _reach_seconds(document):
    """Return how far past a cycle a plan made at it reads: its horizon and its longest look-ahead.

    Replayed plans run to ``plan.horizon_hours``, and an input naming a lead reads that much
    further on, so this, not a fixed figure, is what fetch must save past the night.

    Args:
        document (dict): the control document

    Returns:
        float: seconds
    """
    plan = document.get("plan") if isinstance(document.get("plan"), dict) else {}
    hours = plan.get("horizon_hours")
    horizon = float(hours) if isinstance(hours, (int, float)) else 0.0
    leads = [0]
    for spec in (document.get("inputs") or {}).values():
        named = FORECAST_FIELD_RE.fullmatch(str(spec.get("field", ""))) if isinstance(spec, dict) else None
        if named:
            leads.append(int(named.group("hours")))
    return (horizon + max(leads)) * 3600.0 + AHEAD_SLACK_SECONDS


def _settings(args):
    """Return the parsed settings file fetch reads, or an empty one where there is none.

    The default file is optional, so a copy of the data can be fetched from anywhere by naming
    everything on the command line; a file named with ``--settings`` must exist.

    Args:
        args (argparse.Namespace): the parsed command line; ``settings_used`` is set to the
            file read, or None

    Returns:
        dict: the settings, empty where no file was read
    """
    path = args.settings or DEFAULT_SETTINGS
    args.settings_used = None
    if not args.settings and not os.path.exists(path):
        return {}
    try:
        with open(path, encoding="utf-8") as handle:
            loaded = yaml.safe_load(handle)
    except (OSError, yaml.YAMLError) as exc:
        sys.exit(f"fetch: reading the settings file {path!r} failed: {exc}")
    if not isinstance(loaded, dict):
        sys.exit(f"fetch: the settings file {path!r} is not a mapping of settings")
    args.settings_used = os.path.normpath(path)
    print(f"settings from {args.settings_used}", file=sys.stderr)
    return loaded


def _described(args):
    return f"the settings file {args.settings_used!r}" if args.settings_used else "no settings file"


def _require(value, what, setting, flag, args):
    if value:
        return
    if args.settings_used:
        sys.exit(f"fetch: {what} is not known: {args.settings_used!r} sets no {setting}; set it there, or give {flag}")
    sys.exit(f"fetch: {what} is not known: no settings file was read; give {flag}")


def _real(value, name):
    """Return whether a settings value is a real one, not empty, the example's or systemd-creds' placeholder.

    Args:
        value (object): the value from the settings file
        name (str): the credential's systemd-creds name, such as ``influx-password``

    Returns:
        bool: True where the value can be sent
    """
    return (
        isinstance(value, str)
        and bool(value)
        and value != PLACEHOLDER_VALUES.get(name)
        and not value.startswith(SENTINEL_PREFIX)
    )


def _credential(influx):
    """Return ``user:password`` for InfluxDB, from the settings where real, otherwise asked for.

    Args:
        influx (dict): the settings' ``influx`` section, empty where there is none

    Returns:
        str: the credential; never printed
    """
    user = influx.get("user") if _real(influx.get("user"), "influx-user") else None
    password = influx.get("password") if _real(influx.get("password"), "influx-password") else None
    if user and password:
        return f"{user}:{password}"
    if user:
        return f"{user}:" + getpass.getpass(f"InfluxDB password for {user!r}: ")
    return getpass.getpass("InfluxDB credential (user:password): ").strip()


def _query(server, database, credential, query, what):
    """Return InfluxDB's answer to one query, refusing one that is an error.

    Args:
        server (str): InfluxDB's URL
        database (str): the database to ask
        credential (str): ``user:password``
        query (str): the InfluxQL
        what (str): what is being read, for messages

    Returns:
        dict: the parsed answer
    """
    attempt = f"querying {server!r} database {database!r} for {what}"
    # fetch() refuses this first, with the setting to correct; checked here as well so that
    # urlopen never sees a file: URL whichever caller reached it.
    if urllib.parse.urlsplit(server).scheme not in ("http", "https"):
        sys.exit(f"{attempt}: the URL is not http or https")
    url = server.rstrip("/") + "/query?" + urllib.parse.urlencode({"db": database, "q": query, "epoch": "s"})
    request = urllib.request.Request(url)  # noqa: S310 - scheme checked above
    request.add_header("Authorization", "Basic " + base64.b64encode(credential.encode()).decode())
    try:
        with urllib.request.urlopen(request, timeout=QUERY_TIMEOUT) as response:  # noqa: S310 - scheme checked above
            raw = response.read(MAX_ANSWER_BYTES + 1)
    except OSError as exc:
        sys.exit(f"{attempt} failed: {exc}")
    if len(raw) > MAX_ANSWER_BYTES:
        sys.exit(f"{attempt}: the answer is over {MAX_ANSWER_BYTES} bytes; ask for a shorter time range")
    body = raw.decode("utf-8", "replace")
    try:
        answer = json.loads(body)
    except ValueError as exc:
        sys.exit(f"{attempt}: the answer is not JSON ({exc}); it begins {body[:200]!r}")
    # InfluxDB 1.x answers a query it could not run, such as one naming a missing database,
    # with HTTP 200 and the error in the body.
    errors = [answer.get("error")] + [result.get("error") for result in answer.get("results") or []]
    errors = [error for error in errors if error]
    if errors:
        sys.exit(f"{attempt} failed: InfluxDB answered {errors[0]!r}")
    return answer


def _range_query(measurement, start, end):
    start, end = _quote_string_literal(start), _quote_string_literal(end)
    return f"SELECT * FROM {_quote_identifier(measurement)} WHERE time >= {start} AND time <= {end}"  # noqa: S608 - quoted


def _input_measurements(document):
    """Return, for each source the document's inputs read, its live and forecast measurements.

    Args:
        document (dict): the control document

    Returns:
        dict: source -> (live measurement, forecast measurement or None)
    """
    found = {}
    for name, spec in (document.get("inputs") or {}).items():
        # The controlled input's readings are in the control's own records.
        if name == document.get("controls") or not isinstance(spec, dict) or is_clock_input(spec):
            continue
        if not isinstance(spec.get("source"), str):
            continue
        source = spec["source"].lower()
        try:
            handler = source_class(source)
        except ConfigError:
            continue
        forecast = handler.FORECAST_HEADER.split(",", 1)[0] if handler.FORECAST_HEADER else None
        found[source] = (handler.MCP_MEASUREMENT or source, forecast)
    return found


def _stored_inputs(loaded, document):
    """Return each input's saved readings and forecasts, as :class:`Replay` reads them.

    Args:
        loaded (dict): the file fetch saved
        document (dict): the control document

    Returns:
        dict: input name -> (lead hours its field names or 0, readings oldest first, lead hours ->
        forecast slots oldest first), for each input with any saved
    """
    saved = loaded.get("inputs") or {}
    controlled = document.get("controls")
    found = {}
    for name, spec in (document.get("inputs") or {}).items():
        if name == controlled or not isinstance(spec, dict) or is_clock_input(spec):
            continue
        source, field = str(spec.get("source", "")).lower(), str(spec.get("field", ""))
        try:
            handler = source_class(source)
        except ConfigError:
            continue
        named = FORECAST_FIELD_RE.fullmatch(field)
        if named:
            base, offset = named.group("field"), int(named.group("hours"))
        else:
            base, offset = handler.FORECAST_OF.get(field, field), 0
        readings = [] if named else _columns(saved.get("live", {}).get(source)).get(field, [])
        series = {}
        for column, points in _columns(saved.get("forecast", {}).get(source)).items():
            lead = FORECAST_FIELD_RE.fullmatch(column)
            if lead and lead.group("field") == base:
                series[int(lead.group("hours"))] = points
        if readings or series:
            found[name] = (offset, readings, series)
    return found


def _columns(answer):
    """Return each field's points in an InfluxDB answer, oldest first, nulls left out.

    Args:
        answer (dict or None): InfluxDB's v1 query answer

    Returns:
        dict: field -> list of (unix seconds, value)
    """
    columns = {}
    for result in (answer or {}).get("results", []):
        for series in result.get("series", []) or []:
            names = series["columns"]
            for values in series["values"]:
                row = dict(zip(names, values))
                for field, value in row.items():
                    if field != "time" and isinstance(value, (int, float)) and not isinstance(value, bool):
                        columns.setdefault(field, []).append((float(row["time"]), float(value)))
    return {field: sorted(points) for field, points in columns.items()}


def estimator(args):
    """Replay the estimator over recorded cycles, beside what was recorded.

    Args:
        args (argparse.Namespace): the parsed command line
    """
    document = _document(args.document)
    replay = Replay(document, dict(args.input), stored=_stored_inputs(_load(args.records), document))
    rows = _records(args.records, planned_only=False)
    base = replay.plant
    cycle = replay._cycle_seconds
    replay.values_at(rows[0]["time"], base.inputs)  # refuse missing inputs before printing anything
    bias, state = replay.estimators()
    # The control resumes its bias from before the night; the first record holds what it was.
    bias.value = rows[0].get("model_bias") or 0.0
    if state is not None:
        gain, _ = state.settled(base, cycle)
        print(f"filter gain {gain:.3f}; bias time constant {bias.hours:.3f} h, bound {bias.bound:.3f}")
    print("time   reading  estimate (recorded, replayed)  bias (recorded, replayed)  level")
    prior = None
    for row in rows:
        now, reading = row["time"], row["input"]
        estimate = reading
        # As the control does: learn only where this cycle began when the prediction was due,
        # so a restart or a missed cycle is not learned across.
        if prior is not None and abs(now - prior[1]) <= cycle * PREDICTION_TOLERANCE:
            predicted = prior[0]
            bias.learn(base, reading - predicted, cycle)
            if state is not None:
                estimate = state.correct(base, cycle, predicted, reading)
        print(
            f"{_clock(now)}  {reading:7.2f}  {_number(row.get('estimate'), 2, 9)} {estimate:9.2f}"
            f"           {row.get('model_bias') or 0:+9.2f} {bias.value:+9.2f}      {row.get('delivered') or 0:g}"
        )
        outputs = replay.outputs(replay.rung_of_level(row.get("delivered") or 0))
        inputs = {name: replay.values_at(now, base.inputs)[name] for name in base.inputs}
        prior = (bias.applied_to(base).step(estimate, outputs, inputs, cycle), now + cycle)


def plans(args):
    """Replay the plan each recorded cycle made, from its recorded estimate, bias and backoff.

    Args:
        args (argparse.Namespace): the parsed command line
    """
    document = _document(args.document)
    stored = _stored_inputs(_load(args.records), document)
    replay = Replay(document, dict(args.input), args.limits_only_while_acting, stored)
    rows = _records(args.records, planned_only=True)
    unestimated = [row for row in rows if row.get("estimate") is None]
    if unestimated:
        # 7.0 recorded a planned cycle without the estimate a plan starts from.
        print(f"skipped {len(unestimated)} planned cycles that recorded no estimate to plan from", file=sys.stderr)
        rows = [row for row in rows if row.get("estimate") is not None]
        if not rows:
            sys.exit(f"{args.records!r} holds no planned cycles that recorded an estimate")
    wanted = set(args.at or ())
    previous = 0.0
    for row in rows:
        now = row["time"]
        states = replay.states_of_level(previous)
        previous = row.get("delivered") or 0
        if wanted and _clock(now) not in wanted:
            continue
        model = dataclasses.replace(replay.plant, constant=replay.plant.constant + (row.get("model_bias") or 0))
        plan = replay.plan(row["estimate"], now, model, row.get("backoff") or 0.0, states)
        lead = None if plan.shortfall_at is None else plan.shortfall_at - plan.steps[0].step.start
        # Only for a plan with a penalty, so a replay of one without reads as it always has.
        penalised = any(step.step.penalty is not None for step in plan.steps)
        print(
            f"{_clock(now)} recorded: level {row.get('delivered') or 0:g} intends {_number(row.get('predicted'))}"
            f" shortfall {_number(row.get('shortfall'), 3)} in {_minutes(row.get('shortfall_in'))}"
            f" cost {_number(row.get('plan_cost'), 0)}"
            + (f" penalty {_number(row.get('plan_penalty'), 0)}" if penalised else "")
            + f" | replayed: rung {_rung(plan.steps[0].option.rung)} intends {plan.next_reading:.2f}"
            f" shortfall {plan.excursion:.3f} in {_minutes(lead)} cost {plan.cost:.0f}"
            + (f" penalty {plan.penalty:.0f}" if penalised else "")
            + f"  (estimate {row['estimate']:.2f} bias {row.get('model_bias') or 0:+.2f})"
        )
        if wanted:
            for step in plan.steps:
                print(
                    f"    {_clock(step.step.start)} {step.step.seconds / 60:4.0f} min  rung {_rung(step.option.rung)}"
                    f"  ends {step.reading:6.2f}  lower {step.step.lower}  shortfall {step.excursion:.3f}"
                )


def simulate(args):
    """Run a night closed-loop against a simulated room.

    Args:
        args (argparse.Namespace): the parsed command line
    """
    document = _document(args.document)
    if args.noise is not None:
        document = json.loads(json.dumps(document))
        section(document, "model")["noise"] = args.noise
    replay = Replay(document, dict(args.input), args.limits_only_while_acting)
    base = replay.plant
    room = dataclasses.replace(base, constant=base.constant + args.offset)
    cycle = replay._cycle_seconds
    tick, delay = _ticks(cycle, args.delay)
    idle = {name: 0.0 for name in base.devices}
    generator = random.Random(args.seed)  # noqa: S311 - a reproducible simulation, not a secret
    bias, state = replay.estimators()
    if not args.learn_bias:
        bias = None
    start = _unix(args.start)
    truth = args.start_reading
    applied = []  # the room's outputs tick by tick, for the delay
    states, prior, expected, energy = {name: False for name in base.devices}, None, None, 0.0
    history = []
    for index in range(int(args.hours * 3600 / cycle)):
        now = start + index * cycle
        reading = round(truth + generator.gauss(0, args.sensor_sd), 2)
        inputs = {name: replay.values_at(now)[name] for name in base.inputs}
        if expected is not None and state is not None:
            state.note_error(reading - expected)
        estimate = reading
        if prior is not None:
            if bias is not None:
                bias.learn(base, reading - prior, cycle)
            if state is not None:
                estimate = state.correct(base, cycle, prior, reading)
        model = bias.applied_to(base) if bias is not None else base
        backoff = state.backoff(model, cycle, drift_of(base)) if state is not None else 0.0
        plan = replay.plan(estimate, now, model, backoff, states)
        # The option the planner built, which carries its outputs and draw: a mix's, or the
        # state the devices are left in, as well as a whole rung's.
        option = plan.steps[0].option
        rung, outputs = option.rung, option.outputs
        states = {name: output > 0 for name, output in outputs.items()}
        energy += option.power * cycle / 3600
        prior = model.step(estimate, outputs, inputs, cycle)
        expected = model.step(reading, outputs, inputs, cycle)
        for _ in range(int(cycle) // tick):
            applied.append(outputs)
            late = applied[-1 - delay] if len(applied) > delay else idle
            truth = room.step(truth, late, inputs, tick)
        history.append((now, reading, estimate, bias.value if bias is not None else 0.0, rung, plan.next_reading))
        if args.trace:
            print(
                f"{_clock(now)} reading {reading:6.2f} estimate {estimate:6.2f} bias {history[-1][3]:+5.2f}"
                f" rung {_rung(rung)} intends {plan.next_reading:.2f}"
            )
    _summary(history, energy)


def _ticks(cycle, delay_minutes):
    """Return the tick the room is stepped in, and the delay in ticks.

    A tick divides both the cycle and a minute, so ``--delay`` in minutes and a cycle of any
    whole number of seconds both land on one.

    Args:
        cycle (float): the cycle, in seconds
        delay_minutes (int): the delay

    Returns:
        tuple: (seconds, ticks)
    """
    if cycle != int(cycle):
        sys.exit(f"output.cycle_seconds {cycle:g} is not a whole number of seconds, which simulate steps the room in")
    tick = math.gcd(int(cycle), 60)
    return tick, delay_minutes * 60 // tick


def _summary(history, energy):
    readings = [entry[1] for entry in history]
    rungs = [_rung(entry[4]) for entry in history]
    biases = [entry[3] for entry in history]
    print(
        f"room {min(readings):.2f}-{max(readings):.2f}  switches {sum(a != b for a, b in zip(rungs, rungs[1:]))}"
        f"  energy {energy:.4g} (power x hours, in the devices' power units)"
        f"  bias {min(biases):+.2f}..{max(biases):+.2f}  rungs used {sorted(set(rungs))}"
    )


# A record older than a field, or a plan expecting no miss, has no value: shown as '-'.
def _number(value, places=2, width=0):
    return f"{'-' if value is None else f'{value:.{places}f}':>{width}}"


# The state the devices are left in has no place on the ladder.
def _rung(rung):
    return "left" if rung is None else f"{rung:g}"


def _minutes(seconds):
    return "-" if seconds is None else f"{seconds / 60:.0f}m"


def _pair(text):
    name, separator, value = text.partition("=")
    if not separator:
        raise argparse.ArgumentTypeError(f"{text!r} is not name=value")
    return name, float(value)


def _pair_text(text):
    name, separator, value = text.partition("=")
    if not separator or not name or not value:
        raise argparse.ArgumentTypeError(f"{text!r} is not SOURCE=DB")
    return name.lower(), value


def main(argv=None):
    """Run the command the command line names.

    Args:
        argv (list or None): the arguments, or None for the process's own
    """
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n", 1)[0])
    commands = parser.add_subparsers(dest="command", required=True)

    command = commands.add_parser("fetch", help=(fetch.__doc__ or "").split("\n", 1)[0])
    command.add_argument(
        "--settings",
        help="the installation's settings file (default: settings.yaml in the project root, if there is one)",
    )
    command.add_argument("--url", help="InfluxDB's URL, in place of the settings' influx.url")
    command.add_argument("--database", help="the control records' database, in place of the settings' controls.db")
    command.add_argument("--control", required=True)
    command.add_argument("--from", dest="from_", required=True, help="RFC 3339")
    command.add_argument("--to", required=True, help="RFC 3339")
    command.add_argument("--output", required=True)
    command.add_argument("--document", help="the control document: also save its inputs' readings and stored forecasts")
    command.add_argument(
        "--source-database",
        type=_pair_text,
        action="append",
        default=[],
        metavar="SOURCE=DB",
        help="with --document, the database a source writes to, in place of its section's db setting",
    )
    command.set_defaults(run=fetch)

    for name, run in (("estimator", estimator), ("plans", plans), ("simulate", simulate)):
        command = commands.add_parser(name, help=(run.__doc__ or "").split("\n", 1)[0])
        command.add_argument("document", help="the control document, as JSON")
        if name != "simulate":
            command.add_argument("records", help="the control's records, as fetch saves them")
        command.add_argument("--input", type=_pair, action="append", default=[], help="name=value, held throughout")
        if name != "estimator":
            command.add_argument("--limits-only-while-acting", action="store_true")
        command.set_defaults(run=run)
        if name == "plans":
            command.add_argument("--at", action="append", help="HH:MM UTC: only these cycles, with every step")
        if name == "simulate":
            command.add_argument("--start", required=True, help="RFC 3339, the first cycle")
            command.add_argument("--hours", type=float, default=6.0)
            command.add_argument("--start-reading", type=float, required=True)
            command.add_argument(
                "--offset", type=float, default=0.0, help="the room's rate beyond the model's, per hour"
            )
            command.add_argument(
                "--delay", type=int, default=0, help="minutes before a device's output reaches the room"
            )
            command.add_argument("--sensor-sd", type=float, default=0.0, help="the reading's noise, standard deviation")
            command.add_argument("--noise", type=float, help="the model's noise figure, in place of the document's")
            command.add_argument("--no-bias", dest="learn_bias", action="store_false")
            command.add_argument("--seed", type=int, default=1)
            command.add_argument("--trace", action="store_true", help="print every cycle")

    args = parser.parse_args(argv)
    args.run(args)


if __name__ == "__main__":
    main()
