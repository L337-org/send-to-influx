"""Functions to get Octopus Energy data ready to send to InfluxDB."""

__author__ = "Gavin Lucas"
__copyright__ = "Copyright (C) 2025 Gavin Lucas"
__license__ = "MIT"

import logging
import math
import time
import requests
from datetime import datetime, UTC
from johomu.influx import DataHandler, SideMeasurement, escape_key_or_tag_value, rfc3339
from johomu.exceptions import NotPublishedError, SourceConnectionError
from johomu.general import STANDING_REPEAT_SECONDS, RepeatingProblem, render_external, render_values

#: Octopus moved its API here: api.octopus.energy answers some requests with "This API address
#: has changed", naming this host.
OCTOPUS_BASE_URL = "https://api.oegb-kraken.energy/v1"
GRAPHQL_URL = f"{OCTOPUS_BASE_URL}/graphql/"

#: How long a tariff found from the account is used before it is looked up again, in seconds.
#: A switch of tariff takes effect while the service runs, so it is not looked up only once.
TARIFF_REFRESH_SECONDS = 6 * 3600

#: The account's agreements, and each tariff's codes. ``tariff`` is a union, and every member
#: carries both codes, so each is asked for them by name.
_AGREEMENTS_QUERY = """query($number: String!) { account(accountNumber: $number) {
  electricityAgreements(active: true) { validFrom validTo meterPoint { mpan direction } tariff {
    ... on StandardTariff { productCode tariffCode } ... on HalfHourlyTariff { productCode tariffCode }
    ... on DayNightTariff { productCode tariffCode } ... on ThreeRateTariff { productCode tariffCode }
    ... on FourRateEvTariff { productCode tariffCode } ... on PrepayTariff { productCode tariffCode } } } } }"""

#: How many of the newest half-hourly readings each collection asks for, per meter: seven days.
#: Octopus publishes a day's readings together, hours after the day ends, so the newest alone is
#: one half-hour in forty-eight. A week covers a late publication and a collector that was down.
CONSUMPTION_READINGS = 7 * 48

#: The rate field, live and ahead.
RATE_FIELD = "unit_rate_p_per_kwh"

#: The settings key that switches collecting the published rates ahead on.
RATES_AHEAD_KEY = "rates_ahead"

#: Seconds in one stored step of the rates ahead: Octopus bills by the half-hour.
RATE_SLOT_SECONDS = 1800

#: How far ahead the rates are asked for and stored, in hours. Agile publishes the next day by
#: about 16:00 UK time, so at most about 32 hours ahead; a fixed-window tariff answers with
#: its periods to the next morning, or with one period that has no end. The bound is what
#: keeps an open-ended period from being stored without limit.
RATES_AHEAD_HOURS = 48

#: The settings key that switches collecting the smart-charging dispatches on.
DISPATCHES_KEY = "charging_slots"

#: How far ahead each collection writes the current plan, in hours. A plan runs to the ready
#: time, the next morning, so this covers one with room to spare; a slot past it extends that
#: collection's write to cover it.
PLAN_AHEAD_HOURS = 24

#: How old a control's reading of the current plan may be, in seconds, where its input says
#: nothing: Octopus revises the plan about every half-hour, so two missed collections at the
#: default interval leave it stale, where the source's own default suits consumption a day behind.
PLAN_MAX_AGE = 7200

#: How long a Kraken token is used where its payload carries no ``exp``, in seconds. The schema
#: describes the payload only as the token's JWT body, so ``exp`` is used where present and this
#: otherwise; a token refused before then is dropped and a new one fetched at the next use.
TOKEN_FALLBACK_SECONDS = 30 * 60

#: Seconds before a token's ``exp`` that it stops being used, so a request is not sent with one
#: about to expire in flight.
TOKEN_MARGIN_SECONDS = 300

#: Seconds to wait before each retry of a dispatch read Octopus refused as unable to fetch
#: (KT-CT-4340, KT-CT-4341). It refuses plan reads often and briefly, and answers a refusal at
#: once, so retrying with a growing pause writes the plan on time instead of a collection later.
DISPATCH_RETRY_SECONDS = (5, 10, 20)

#: How many of those pauses a read that failed any other way gets: a timeout or an unreachable
#: API costs a whole timeout per attempt and is seldom over within seconds, and the next
#: collection retries it anyway. An answer that cannot be used is retried too, deliberately: it
#: cannot be told apart from one cut short in transit, and a second request costs little.
DISPATCH_OTHER_RETRIES = 1

#: The GraphQL error codes Octopus answers when it could not fetch dispatches, as recorded from its
#: answers: a failure of its own, not of the token, so a token refused only with these is kept.
_UNFETCHABLE_CODES = frozenset({"KT-CT-4340", "KT-CT-4341"})

#: Each worker's record of the problems it is reporting, kept beside the class rather than on a
#: handler: a worker builds a new handler after every failed collection, and a record on the
#: handler forgot what had been said, so an outage reset "said once a day" to "said again now".
_TARIFF_PROBLEMS: dict[tuple, RepeatingProblem] = {}
_DISPATCH_PROBLEMS: dict[tuple, RepeatingProblem] = {}

PLANNED_HEADER = "octopus_planned_dispatches,source=octopus_energy "
REVISIONS_MEASUREMENT = "octopus_planned_dispatch_revisions"
COMPLETED_HEADER = "octopus_completed_dispatches,source=octopus_energy "

#: Fields, with Octopus's own names and signs.
PLANNED_ENERGY_FIELD = "energy_added_kwh"
PLANNED_COUNT_FIELD = "dispatches"
COMPLETED_ENERGY_FIELD = "delta_kwh"

_PLANNED_QUERY = "query($d: String!) { flexPlannedDispatches(deviceId: $d) { start end type energyAddedKwh } }"
_COMPLETED_QUERY = "query($a: String!) { completedDispatches(accountNumber: $a) { start end delta } }"
_DEVICES_QUERY = "query($a: String!) { devices(accountNumber: $a) { id } }"

#: What a control reads, and what the MCP layer describes. The plan's revisions are not
#: readable by a control: each is a series of its own, under its ``issued`` tag.
DISPATCH_MEASUREMENTS = (
    SideMeasurement(
        key="planned_dispatches",
        header=PLANNED_HEADER,
        setting=DISPATCHES_KEY,
        description=(
            "Octopus's latest plan of smart-charging dispatches (car, battery or other device "
            "Octopus controls), one point per half-hour from the half-hour collected in to "
            f"{PLAN_AHEAD_HOURS} hours ahead, 0 where nothing is planned. Rewritten on every "
            "collection, so a past half-hour holds the last plan seen during it, and the newest "
            "points are in the future. A plan is not a promise: compare with "
            "octopus_completed_dispatches. A control input names source 'octopus' with the field."
        ),
        fields={
            PLANNED_ENERGY_FIELD: {
                "unit": "kWh",
                "kind": "interval",
                "description": (
                    "Energy the latest plan has drawn in this half-hour, summed over devices, with "
                    "Octopus's sign: import is negative, so a planned charge reads below 0. Each "
                    "dispatch's energyAddedKwh is split equally across the half-hours it touches."
                ),
            },
            PLANNED_COUNT_FIELD: {
                "kind": "gauge",
                "description": "Planned dispatches touching this half-hour, over all devices; 0 means none planned.",
            },
        },
        inputs=(PLANNED_ENERGY_FIELD, PLANNED_COUNT_FIELD),
        ahead_hours=PLAN_AHEAD_HOURS,
        future=True,
        max_age=PLAN_MAX_AGE,
    ),
    SideMeasurement(
        key="planned_dispatch_revisions",
        header=f"{REVISIONS_MEASUREMENT},source=octopus_energy ",
        setting=DISPATCHES_KEY,
        description=(
            "Every revision of each device's plan of smart-charging dispatches, written when a "
            "collection first sees it, each under an `issued` tag so revisions do not replace "
            "each other. One point per half-hour a planned dispatch touches, stamped at its start, "
            "and one at the issue time counting the dispatches. Every point carries issued_at, "
            "so rows from different revisions of the same half-hour can be told apart."
        ),
        fields={
            PLANNED_ENERGY_FIELD: {
                "unit": "kWh",
                "kind": "interval",
                "description": (
                    "The dispatch's energyAddedKwh split equally across the half-hours it touches; "
                    "import is negative, as Octopus gives it."
                ),
            },
            "type": {"kind": "state", "description": "Octopus's type of the dispatch: SMART, BOOST or TEST."},
            "slots": {
                "kind": "gauge",
                "description": "On the point at the issue time: how many dispatches the revision plans; 0 for none.",
            },
            "issued_at": {
                "unit": "s",
                "kind": "state",
                "description": "Unix time the revision was first seen, the same as its issued tag.",
            },
        },
        future=True,
    ),
    SideMeasurement(
        key="completed_dispatches",
        header=COMPLETED_HEADER,
        setting=DISPATCHES_KEY,
        description=(
            "Smart-charging dispatches Octopus completed, as it reports them: one point per "
            "dispatch, stamped at its start, rewritten while Octopus revises it, so it holds the "
            "latest value seen. Octopus lists one about an hour after it ends and drops it about "
            "12 hours later, so a collection gap longer than that loses it. A control input names "
            "source 'octopus' with the field."
        ),
        fields={
            COMPLETED_ENERGY_FIELD: {
                "unit": "kWh",
                "kind": "interval",
                "description": "Energy over the dispatch, as Octopus's delta: import is negative.",
            },
            "duration_s": {"unit": "s", "kind": "gauge", "description": "From the dispatch's start to its end."},
        },
        inputs=(COMPLETED_ENERGY_FIELD, "duration_s"),
    ),
)

#: The most periods one request may return. Octopus pages its answer; a full 48 hours of
#: half-hours is 96, so a second page means an answer this does not understand.
RATES_PAGE_SIZE = 1500


class Octopus(DataHandler):
    """Child class of DataHandler to get data from Octopus Energy.

    Attributes:
        MINIMUM_INTERVAL (int): 1800 - read on every control input, but unable to cause a
            device read while MCP_LIVE_STATE is False.
        DEFAULT_MAX_AGE (int): 172800 - the data is around a day behind by nature, so a
            tighter bound would put a healthy feed permanently in the fail-safe.
        FORECAST_HEADER (str): the rates ahead go to ``octopus_rates``, beside ``octopus``.
        PUBLISHED_FIELDS (tuple): the unit rate, which Octopus publishes ahead.
        PUBLISHED_SETTING (str): ``rates_ahead`` switches collecting it on.
        SIDE_MEASUREMENTS (tuple): the smart-charging dispatches, switched on by
            ``charging_slots``: the current plan, its revisions, and the completed dispatches.
        MCP_DESCRIPTION (str): what this source advertises to an MCP client.
        MCP_LIVE_STATE (bool): False - readings arrive up to 24 h late, so a live API call is
            no fresher than InfluxDB and current-state reads the latest recorded point instead.
        MCP_LATEST_POINTS (int): as ``CONSUMPTION_READINGS`` - the unit rate is for now and the
            readings a day or two behind it, so each field is looked for over a week of points.
        MCP_FIELD_METADATA (dict): units and aggregation kinds for the three fields; both
            consumption fields are per-interval rather than meter totals.
    """

    # Read on every control input, and it can never cause a device read: MCP_LIVE_STATE is
    # False because the data is around a day behind, so nothing goes live to this source.
    #
    # Declared anyway rather than left to the interval fallback, so the number is a decision
    # rather than an accident if a live read is ever added.
    #
    # Deliberately says nothing about how it compares with DEFAULT_MAX_AGE. Two attempts at
    # that were wrong - "never consulted", then "always dominated" - because the trigger is
    # max(max_age, minimum) and an input may declare its own max_age, so which one decides
    # depends on the control. The arithmetic is in read_input; repeating it here only
    # created something to get wrong.
    MINIMUM_INTERVAL = 1800
    # Consumption data is around a day behind by nature, so any bound near the collection
    # cadence would put a healthy feed permanently in the fail-safe. Forty-eight hours is
    # long enough to tolerate the normal delay and a late publication, and short enough that
    # a genuinely dead feed is still noticed.
    DEFAULT_MAX_AGE = 172800

    # The rates ahead in a measurement of their own, beside "octopus": see
    # DataHandler.FORECAST_HEADER. Published prices rather than forecasts, so there are no lead
    # times and FORECAST_MAX_LEAD_HOURS stays None, which also refuses forecast_hours here.
    FORECAST_HEADER = "octopus_rates,source=octopus_energy "
    PUBLISHED_FIELDS = (RATE_FIELD,)
    PUBLISHED_SETTING = RATES_AHEAD_KEY
    SIDE_MEASUREMENTS = DISPATCH_MEASUREMENTS

    MCP_DESCRIPTION = "Octopus Energy smart meter: half-hourly electricity/gas consumption and unit rate."
    # ~24 h delayed, so a live API read is no fresher than InfluxDB - current-state
    # reads the latest recorded point instead of calling get_data() (see DataHandler).
    MCP_LIVE_STATE = False
    MCP_LATEST_POINTS = CONSUMPTION_READINGS
    MCP_FIELD_METADATA = {
        # Per interval, not cumulative: summing over a range gives the total for it,
        # and a mean is the average half hour. Both are wrong to read as a meter
        # reading, which is what "consumption" suggests on its own. The point is written
        # at the reading's own interval start (see get_data), so the spacing between
        # consecutive points is the interval - which is why the period is not declared.
        "consumption_kwh": {
            "unit": "kWh",
            "kind": "interval",
            "description": "Electricity used during one half-hour interval, not a running meter total.",
        },
        # The interval is the meter's own granularity, which for gas is not always the
        # half hour electricity uses - the same meter-type dependence the unit has.
        "gas_consumption": {
            "unit": "kWh or m³",
            "kind": "interval",
            "description": "Gas used during one interval, in whichever unit the meter reports; never converted.",
        },
        "unit_rate_p_per_kwh": {"unit": "pence/kWh (inc. VAT)", "kind": "gauge"},
    }

    def __init__(self, *args, **kwargs):
        """Build the handler, with no tariff looked up yet.

        Args:
            *args (object): as ``DataHandler``
            **kwargs (object): as ``DataHandler``
        """
        super().__init__(*args, **kwargs)
        self._tariff = None
        self._tariff_origin = None
        self._tariff_found_at = None
        self._tariff_problems = _TARIFF_PROBLEMS.setdefault(self.worker_key, RepeatingProblem())
        self._token = None
        self._token_until = 0.0
        self._account = None
        self._dispatch_problems = _DISPATCH_PROBLEMS.setdefault(self.worker_key, RepeatingProblem())
        # Each device's plan as last written, so an unchanged plan is not written again; and
        # how far ahead the current plan was last written, so a revision that ends sooner
        # overwrites the half-hours the previous one planned past its end.
        self._plans = {}
        self._plan_written_to = None
        # The last collection's points by timestamp, and the points already handed to the writer,
        # so a collection writes the readings that are new or revised rather than the whole week.
        self._points = {}
        self._written = {}

    def tariff(self):
        """Return the electricity tariff to read rates for, looking it up from the account.

        Looked up with the account key on first use and every ``TARIFF_REFRESH_SECONDS``
        after; a failed lookup is tried again at the next call. A tariff found from the account
        is kept through a failed refresh. ``product_code`` and ``tariff_code`` in the settings
        are used only while the account has never answered. The tariff in use is
        logged at INFO when it is first found and whenever it changes, and settings naming a
        different tariff from the account's are logged at WARNING. A failed lookup is logged
        at WARNING once while it repeats, and does not fail the caller: it only costs the rate.

        Returns:
            tuple or None: ``(product code, tariff code)``, or None where the account lookup
                failed and the settings name no tariff
        """
        now = time.monotonic()
        if self._tariff_found_at is not None and now - self._tariff_found_at < TARIFF_REFRESH_SECONDS:
            return self._tariff
        label = self.worker_label
        configured = self._configured_tariff()
        try:
            found = self._discover_tariff()
        except SourceConnectionError as e:
            # The origin is set only with a tariff; tested too, so the type checker sees it.
            if self._tariff is not None and self._tariff_origin == "the account":
                fallback = f"still using tariff {self._tariff[1]!r} found from it earlier"
            elif configured:
                fallback = f"using tariff {configured[1]!r} from the settings"
            else:
                fallback = "and the settings name no tariff, so no unit rate is collected"
            self._tariff_problems.report(
                "lookup",
                logging.WARNING,
                "Could not look up the Octopus tariff for '%s' from the account: %s; %s",
                label,
                e,
                fallback,
                # The fallback, not the error: an error's text can move on its own, and a change
                # of fallback is news worth saying again.
                identity=("lookup", fallback),
            )
            # A tariff already found from the account outlives a failed refresh: the settings may
            # be stale, and their prices written over the account's would be wrong data rather
            # than missing data. They stand in only until the account has answered once.
            if self._tariff_origin == "the account":
                chosen, origin = self._tariff, "the account"
            else:
                chosen, origin = configured, "the settings"
        else:
            self._tariff_problems.cleared("lookup", "Looking up the Octopus tariff for '%s' again", label)
            self._tariff_found_at = now
            chosen, origin = found, "the account"
            if configured and configured != found:
                logging.warning(
                    "The settings for '%s' name tariff %r of product %r, but the account's is %r of product %r; "
                    "using the account's. Remove product_code and tariff_code to stop this warning",
                    label,
                    configured[1],
                    configured[0],
                    found[1],
                    found[0],
                )
        if chosen is not None and chosen != self._tariff:
            logging.info("Octopus tariff for '%s', from %s: %r of product %r", label, origin, chosen[1], chosen[0])
        self._tariff, self._tariff_origin = chosen, origin if chosen is not None else None
        return chosen

    def _configured_tariff(self):
        """Return the tariff the settings name, or None where they name none.

        Returns:
            tuple or None: ``(product code, tariff code)``
        """
        product_code = self.source_settings.get("product_code")
        tariff_code = self.source_settings.get("tariff_code")
        return (product_code, tariff_code) if product_code and tariff_code else None

    def _discover_tariff(self):
        """Look up the active import tariff of the configured MPAN from the account.

        Through the GraphQL API: a token from the account key, the account numbers it can see,
        then each account's active electricity agreements. Neither the key nor the token is
        ever put in a message.

        Returns:
            tuple: ``(product code, tariff code)``

        Raises:
            SourceConnectionError: the API could not be reached or refused, or no account holds
                exactly one active import tariff for the MPAN now
        """
        token = self._kraken_token()
        viewer = self._graphql("{ viewer { accounts { number } } }", {}, "listing the accounts", token)["viewer"]
        mpan = str(self.source_settings["mpan"])
        now = time.time()
        found = set()
        holding = set()
        for account in viewer["accounts"]:
            agreements = self._graphql(
                _AGREEMENTS_QUERY, {"number": account["number"]}, "reading the account's agreements", token
            )["account"]["electricityAgreements"]
            for agreement in agreements:
                point = agreement.get("meterPoint") or {}
                tariff = agreement.get("tariff") or {}
                if str(point.get("mpan")) != mpan or point.get("direction") not in (None, "IMPORT"):
                    continue
                holding.add(account["number"])
                if not _covers(agreement, now) or not tariff.get("productCode") or not tariff.get("tariffCode"):
                    continue
                found.add((tariff["productCode"], tariff["tariffCode"]))
        # The account the dispatches are read from: the one holding the MPAN, or the only one.
        # Kept apart from the tariff, so a tariff that cannot be settled does not cost them.
        accounts = holding or {account["number"] for account in viewer["accounts"]}
        self._account = accounts.pop() if len(accounts) == 1 else None
        if len(found) != 1:
            raise SourceConnectionError(
                f"the account has {len(found)} active import tariffs for the configured MPAN, not one"
                + (f": {render_values(sorted(code for _, code in found))}" if found else "")
            )
        return found.pop()

    def _kraken_token(self):  # noqa: DOC502
        """Return a Kraken token for the account key, fetching one where none is held or it is due to expire.

        Neither the key nor the token is ever put in a message.

        Returns:
            str: the token, for the ``Authorization`` header

        Raises:
            SourceConnectionError: the token could not be had
        """
        if self._token is not None and time.time() < self._token_until:
            return self._token
        answer = self._graphql(
            "mutation($key: String!) { obtainKrakenToken(input: {APIKey: $key}) { token payload } }",
            {"key": self.source_settings["api_key"]},
            "getting a token from the account key",
        )["obtainKrakenToken"]
        expires = (answer.get("payload") or {}).get("exp") if isinstance(answer.get("payload"), dict) else None
        if isinstance(expires, (int, float)) and not isinstance(expires, bool) and math.isfinite(expires):
            until = expires - TOKEN_MARGIN_SECONDS
        else:
            until = time.time() + TOKEN_FALLBACK_SECONDS
        self._token, self._token_until = answer["token"], until
        return self._token

    def _graphql(self, query, variables, doing, token=None):  # noqa: DOC503
        """Run one GraphQL query and return its ``data``.

        Args:
            query (str): the query
            variables (dict): its variables. Never put in a message: one holds the account key
            doing (str): what the query is for, for the message
            token (str or None): the Kraken token, sent as the ``Authorization`` header

        Returns:
            dict: the answer's ``data``

        Raises:
            SourceConnectionError: the API could not be reached, answered with an HTTP error or
                something that is not JSON, or answered with GraphQL errors, which Octopus
                sends with a 200
        """
        try:
            response = self.session.post(
                GRAPHQL_URL,
                json={"query": query, "variables": variables},
                headers={"Authorization": token} if token else None,
                timeout=self.source_settings.get("timeout", 10),
            )
            response.raise_for_status()
            answer = response.json()
        except (requests.exceptions.RequestException, ValueError) as e:
            if token is not None:
                # A refused token looks like any other failure, so none is trusted after one.
                self._token = None
            raise SourceConnectionError(f"{doing} failed: {render_external(e)}") from e
        errors = answer.get("errors") if isinstance(answer, dict) else None
        data = answer.get("data") if isinstance(answer, dict) else None
        if errors or not isinstance(data, dict):
            if token is not None and not _unfetchable(errors):
                self._token = None
            described = [_graphql_error(error) for error in errors] if isinstance(errors, list) else errors
            failure = _Unfetchable if _unfetchable(errors) else SourceConnectionError
            raise failure(f"{doing} failed: Octopus answered {render_external(described or answer)}")
        return data

    def _get(self, path, authenticated=True):
        """Make a GET request to the Octopus Energy API, authenticated unless told otherwise.

        Args:
            path (str): API path relative to the base URL (without leading slash)
            authenticated (bool): send the account key. False for a public endpoint, where it
                is not needed and a wrong key would still have it refused

        Returns:
            dict: parsed JSON response

        Raises:
            SourceConnectionError: the API could not be reached, or answered with an error
        """
        url = f"{OCTOPUS_BASE_URL}/{path}"
        try:
            response = self.session.get(
                url,
                auth=(self.source_settings["api_key"], "") if authenticated else None,
                timeout=self.source_settings.get("timeout", 10),
            )
            response.raise_for_status()
        except requests.exceptions.RequestException as e:
            # Raised, not logged as well: every caller reports a failed read itself, and at
            # the level its own situation deserves. See the note in philipshue.py.
            raise SourceConnectionError(render_external(e)) from e
        return response.json()

    @staticmethod
    def _parse_interval_start(interval_start):  # noqa: DOC502
        """Convert an Octopus API ISO-8601 ``interval_start`` string to unix epoch seconds.

        Args:
            interval_start (str or None): ISO-8601 timestamp, e.g. "2026-07-06T10:00:00+01:00", or None

        Returns:
            int or None: unix epoch seconds, or None if interval_start was not provided

        Raises:
            ValueError: ``interval_start`` was given but is not an ISO-8601 timestamp
        """
        if not interval_start:
            return None
        return int(datetime.fromisoformat(interval_start.replace("Z", "+00:00")).timestamp())

    def get_data(self):  # noqa: DOC502
        """Get recent electricity/gas consumption and optionally the current unit rate from Octopus Energy.

        Reads the newest ``CONSUMPTION_READINGS`` half-hours of each meter, because Octopus
        publishes a whole day's readings together, typically up to a day late. Every one is kept
        for ``send_data()`` to write at its own interval start; what is returned, and held in
        ``self.data``, is the newest reading of each. Gas consumption is only collected
        if ``gas_mprn`` and ``gas_meter_serial`` are configured in settings; its unit depends
        on the meter type (kWh for SMETS1 Secure meters, m3 for SMETS2 meters), so it is sent
        unconverted as ``gas_consumption``. The current electricity unit rate is also collected
        for the tariff ``tariff()`` finds: the account's, or the settings' where the lookup fails.
        It is kept at the start of the current half-hour, the time it is the price for, and so in
        a later point than any reading.

        Also sets ``self.timestamp`` to the newest electricity reading's own interval start.

        Returns:
            dict: ``consumption_kwh`` for the most recent half hour, plus ``gas_consumption``
                where a gas meter is configured and ``unit_rate_p_per_kwh`` where a tariff is
                known. A field the API had no result for is absent rather than None.

        Raises:
            SourceConnectionError: propagated from ``_get`` when the API could not be reached,
                or answered with an error
            ValueError: propagated from ``_parse_interval_start`` when the API returned an
                ``interval_start`` that is not an ISO-8601 timestamp
        """
        self.influx_header = "octopus,source=octopus_energy "
        self.data = {}
        self.timestamp = None
        self._points = {}
        now = datetime.now(UTC)

        # Get the recent electricity consumption readings
        mpan = self.source_settings["mpan"]
        serial = self.source_settings["meter_serial"]
        newest = self._read_consumption(f"electricity-meter-points/{mpan}/meters/{serial}", "consumption_kwh", now)
        if newest is not None:
            self.data["consumption_kwh"], self.timestamp = newest

        # Get the recent gas consumption readings, if a gas meter is configured
        gas_mprn = self.source_settings.get("gas_mprn")
        gas_meter_serial = self.source_settings.get("gas_meter_serial")
        if gas_mprn and gas_meter_serial:
            newest = self._read_consumption(
                f"gas-meter-points/{gas_mprn}/meters/{gas_meter_serial}", "gas_consumption", now
            )
            if newest is not None:
                self.data["gas_consumption"], _ = newest

        # The current unit rate, for the tariff found from the account or named in the settings.
        # Looked up on every collection, so the tariff in use is logged when the collector starts.
        tariff = self.tariff()
        if tariff is not None:
            product_code, tariff_code = tariff
            slot = int(time.time() // RATE_SLOT_SECONDS) * RATE_SLOT_SECONDS
            try:
                # Bounded at both ends: the answer is newest first, so without an end the one
                # rate asked for is the furthest ahead Octopus has published, not the current one.
                result = self._get(
                    f"products/{product_code}/electricity-tariffs/{tariff_code}/standard-unit-rates/"
                    f"?period_from={_utc(slot)}&period_to={_utc(slot + RATE_SLOT_SECONDS)}&page_size=1"
                )
            except SourceConnectionError as e:
                # Tolerated: the rate is optional and the consumption already read is not, so a
                # failed rate request costs the rate alone, said once while it lasts.
                result = {}
                self._tariff_problems.report(
                    "rate",
                    logging.WARNING,
                    "Could not fetch the current unit rate for tariff %r of product %r, so '%s' collects none: %s",
                    tariff_code,
                    product_code,
                    self.worker_label,
                    e,
                    identity=("rate request", tariff),
                )
            else:
                if not result.get("results"):
                    # Left out rather than made up, and said daily while it lasts: a tariff can
                    # publish no rates on the public endpoint, and a rate that is silently absent
                    # looks collected. Daily, not hourly, because it is the tariff's standing
                    # state rather than an outage; often enough that its ending is noticed.
                    self._tariff_problems.report(
                        "rate",
                        logging.WARNING,
                        "Octopus publishes no current unit rate for tariff %r of product %r, so '%s' collects none",
                        tariff_code,
                        product_code,
                        self.worker_label,
                        repeat_after=STANDING_REPEAT_SECONDS,
                    )
            if result.get("results"):
                rate = result["results"][0]["value_inc_vat"]
                self.data[RATE_FIELD] = rate
                self._points.setdefault(slot, {})[RATE_FIELD] = rate
                self._tariff_problems.cleared(
                    "rate", "Octopus publishes the unit rate for '%s' again", self.worker_label
                )

        return self.data

    def _read_consumption(self, meter, field, now):  # noqa: DOC502
        """Read one meter's recent readings into ``self._points``, and return its newest.

        Each reading is kept at its own interval start, so the two meters share a point only
        where both have that half-hour, and reading one again overwrites its point rather than
        adding a duplicate.

        Args:
            meter (str): the meter's API path
            field (str): the field its readings are written to
            now (datetime): when this collection began, for a reading that carries no start

        Returns:
            tuple or None: the newest reading's ``(consumption, interval start)``, the start in
                unix seconds or None where it carries none; None where there is no reading

        Raises:
            SourceConnectionError: propagated from ``_get``
            ValueError: propagated from ``_parse_interval_start``
        """
        result = self._get(f"{meter}/consumption/?page_size={CONSUMPTION_READINGS}&order_by=-period")
        readings = result.get("results")
        if not readings:
            return None
        # Newest first as asked for, so taken in reverse: the last one read is the newest.
        newest = None
        for reading in reversed(readings):
            start = self._parse_interval_start(reading.get("interval_start"))
            newest = reading["consumption"], start
            self._points.setdefault(start if start is not None else int(now.timestamp()), {})[field] = newest[0]
        return newest

    def send_data(self, data=None, timestamp=None, use_buffer=True) -> None:  # noqa: DOC502
        """Write every reading of the last collection that is new or revised, oldest first.

        Only a call naming neither ``data`` nor ``timestamp`` means the collection. Any other is a
        caller's own point - the heartbeat, the rates ahead, the dispatches - and goes to the base
        as it is, as does a collection that found nothing, so that is reported as for any source.

        What has been written is remembered by this handler alone: a new one, after a restart or
        a failed collection, writes the week again, which InfluxDB absorbs.

        Args:
            data (dict or None): a caller's own point, or None for the last collection
            timestamp (int or None): unix epoch seconds for a caller's own point
            use_buffer (bool): as the base implementation

        Raises:
            InfluxWriteError: a point cannot be written at all - see the base implementation
        """
        if data is not None or timestamp is not None or not self._points:
            super().send_data(data=data, timestamp=timestamp, use_buffer=use_buffer)
            return
        for stamp, fields in sorted(self._points.items()):
            if self._written.get(stamp) != fields:
                super().send_data(data=fields, timestamp=stamp, use_buffer=use_buffer)
        # Replaced rather than added to, so it holds one collection's readings and cannot grow.
        self._written = self._points

    @classmethod
    def settings_problems(cls, source, source_settings):
        """Return problems with ``product_code`` and ``tariff_code``, which go together.

        Both are optional, because the tariff is looked up from the account; but one without
        the other names no tariff, and would be ignored without a word if the lookup failed.

        Args:
            source (str): the source name, for the message
            source_settings (dict): the ``octopus`` section

        Returns:
            list: error strings, empty when both or neither are set
        """
        given = [key for key in ("product_code", "tariff_code") if source_settings.get(key)]
        if len(given) == 1:
            missing = "tariff_code" if given == ["product_code"] else "product_code"
            return [f"{source}.{given[0]} is set without {source}.{missing}; set both, or neither"]
        return []

    def get_forecast(self):
        """Get the tariff's published unit rates ahead, one point per half-hour.

        For the tariff ``tariff()`` finds, from the public ``standard-unit-rates`` endpoint,
        from the start of the current
        half-hour to ``RATES_AHEAD_HOURS`` ahead. Every period is written as the half-hours it
        covers, each stamped at its own start: a fixed-window tariff publishes periods of six
        and eighteen hours, and a series a plan reads must be evenly spaced for each step to
        find the value covering it. A period with no end, as a flat tariff has, runs to the
        bound. Knows nothing of any tariff's rules: whatever Octopus publishes is stored.

        Returns:
            list: ``(timestamp, {"unit_rate_p_per_kwh": pence})`` pairs, ascending, each stamped
                at a half-hour's start. Empty when ``rates_ahead`` is off.

        Raises:
            NotPublishedError: Octopus publishes no rates for the tariff in the window, a
                standing state rather than an outage
            SourceConnectionError: there is no tariff to read rates for, the API could not be
                reached or answered with an error, or it answered with something that is not a
                list of rates: more than one page,
                a period without a usable start or price, or two periods giving the same
                half-hour different prices. Raised rather than returning nothing, so the
                collection loop logs it once per outage; nothing is written either way
        """
        if not self.published_fields_for(self.source_settings):
            return []
        tariff = self.tariff()
        if tariff is None:
            raise SourceConnectionError(
                "there is no tariff to collect the unit rates ahead for: the account lookup failed, and "
                "product_code and tariff_code are not set"
            )
        product_code, tariff_code = tariff
        start = int(time.time() // RATE_SLOT_SECONDS) * RATE_SLOT_SECONDS
        end = start + RATES_AHEAD_HOURS * 3600
        asked = f"unit rates ahead for tariff {tariff_code!r} of product {product_code!r}"
        where = f"the {asked}"
        try:
            result = self._get(
                f"products/{product_code}/electricity-tariffs/{tariff_code}/standard-unit-rates/"
                f"?period_from={_utc(start)}&period_to={_utc(end)}&page_size={RATES_PAGE_SIZE}",
                # A tariff's rates are public: the account key is not sent where it is not needed.
                authenticated=False,
            )
        except SourceConnectionError as e:
            raise SourceConnectionError(f"Could not fetch {where}: {render_external(e)}") from e
        periods = result.get("results") if isinstance(result, dict) else None
        if not isinstance(periods, list) and isinstance(result, dict) and result.get("errors"):
            # A 200 whose body is only errors, as the old host gave for a product it had moved.
            # Octopus's words are what says why.
            raise SourceConnectionError(f"Octopus refused {where}: {render_external(result['errors'])}")
        if not isinstance(periods, list):
            raise SourceConnectionError(
                f"Octopus answered {where} without a list of rates (got {render_external(result):.200})"
            )
        if result.get("next"):
            # Raised rather than the first page stored as if it were all: a truncated answer
            # would leave half-hours that are published looking unpublished.
            raise SourceConnectionError(
                f"Octopus answered {where} with more than one page of {RATES_PAGE_SIZE} periods, "
                f"more than {RATES_AHEAD_HOURS} hours of half-hours can need"
            )
        if not periods:
            # Nothing invented in its place: a tariff can have no rates on the public endpoint.
            raise NotPublishedError(f"Octopus publishes no {asked} from {_utc(start)}")
        return _half_hours(periods, start, end, where)

    def get_side_points(self):
        """Get the smart-charging dispatches: the plan, its revisions, and the completed ones.

        Read through the account's GraphQL API with the token the tariff lookup uses, from the
        account the lookup found. The plan and the completed dispatches are separate requests
        and fail separately. Each is retried after a growing pause if it fails, which recovers
        Octopus's frequent brief refusals within the cycle; a part whose retries all fail is
        logged once per outage at WARNING and costs only its own points, so the completed
        dispatches, which leave the API about 12 hours after they end, are not lost to a
        failing plan. Knows nothing of any tariff's rules: what Octopus gives is stored.

        Returns:
            list: ``(header, timestamp, fields)`` triples for whichever succeeded. Empty when
                ``charging_slots`` is off
        """
        if not self.side_measurements_for(self.source_settings):
            return []
        points = []
        try:
            account = self._dispatch_account()
        except SourceConnectionError as e:
            # Tolerated as each part's failure is below; both parts need the account, so it is
            # said once, as itself.
            self._dispatch_problems.report(
                "account", logging.WARNING, "Could not collect the dispatches for '%s': %s", self.worker_label, e
            )
            return []
        self._dispatch_problems.cleared("account", "Found the account for '%s' again", self.worker_label)
        for key, what, fetch in (
            ("plan", "the planned dispatches", self._plan_points),
            ("completed", "the completed dispatches", self._completed_points),
        ):
            try:
                points += self._read_with_retries(fetch, account, what)
            except SourceConnectionError as e:
                # Tolerated by design - see the docstring - so it is logged rather than raised.
                self._dispatch_problems.report(
                    key,
                    logging.WARNING,
                    "Could not collect %s for '%s': %s",
                    what,
                    self.worker_label,
                    e,
                    # The error's text can carry a moving detail; the failing part is the problem.
                    identity=key,
                )
            else:
                self._dispatch_problems.cleared(key, "Collecting %s for '%s' again", what, self.worker_label)
        return points

    def _read_with_retries(self, fetch, account, what):
        """Read one part of the dispatches, retrying after a growing pause if it fails.

        A refusal as unable to fetch is retried after each of ``DISPATCH_RETRY_SECONDS``; any
        other failure only after the first ``DISPATCH_OTHER_RETRIES`` of them.

        Args:
            fetch (callable): :meth:`_plan_points` or :meth:`_completed_points`
            account (str): the account number
            what (str): the part, for the log line

        Returns:
            list: the part's ``(header, timestamp, fields)`` triples

        Raises:
            SourceConnectionError: the last attempt failed too, naming how many were made
        """
        attempt = 0
        while True:
            try:
                # The time of this attempt, not of the first: the plan is written from the
                # half-hour holding it, and a retry past a half-hour boundary would otherwise
                # rewrite the half-hour just ended from an answer that no longer plans it.
                return fetch(account, time.time())
            except SourceConnectionError as e:
                pauses = DISPATCH_RETRY_SECONDS
                if not isinstance(e, _Unfetchable):
                    pauses = pauses[:DISPATCH_OTHER_RETRIES]
                if attempt >= len(pauses):
                    raise SourceConnectionError(f"{render_external(e)} ({attempt + 1} attempt(s))") from e
                # At DEBUG: a failure a retry recovers is Octopus's routine, and the one that
                # matters, the last, is said by the caller.
                logging.debug(
                    "Could not collect %s for '%s', trying again in %s seconds: %r",
                    what,
                    self.worker_label,
                    pauses[attempt],
                    e,
                )
                _pause(pauses[attempt])
                attempt += 1

    def _dispatch_account(self):
        """Return the account the dispatches are read from.

        Kept once found, and refreshed only by the tariff's own lookup at its own interval, so
        an account whose tariff cannot be settled, which fails that lookup every time it runs,
        does not repeat the lookup here as well. Looked up only while no account is known.

        Returns:
            str: the account number

        Raises:
            SourceConnectionError: the account lookup has not found one account for the MPAN
        """
        if self._account is None:
            self.tariff()
        if self._account is None:
            raise SourceConnectionError(
                "the account to read dispatches from is not known: looking up the accounts failed, or "
                "found none or several holding the configured MPAN"
            )
        return self._account

    def _plan_points(self, account, now):
        """Read every device's planned dispatches, and return the current plan and any revision.

        Every device's plan is read before anything is returned, so a device that fails leaves
        the current plan unwritten rather than written without it.

        Args:
            account (str): the account number, from :meth:`_dispatch_account`
            now (float): unix seconds

        Returns:
            list: ``(header, timestamp, fields)`` triples

        Raises:
            SourceConnectionError: a request failed, or a dispatch is not one this understands
        """
        token = self._kraken_token()
        devices = self._graphql(_DEVICES_QUERY, {"a": account}, "listing the account's devices", token)["devices"]
        if not isinstance(devices, list):
            raise SourceConnectionError(f"Octopus answered the devices without a list: {render_external(devices):.200}")
        plans = {}
        for device in devices:
            device_id = device.get("id") if isinstance(device, dict) else None
            if not isinstance(device_id, str) or not device_id:
                raise SourceConnectionError(f"Octopus answered a device with no id: {render_external(device):.200}")
            answer = self._graphql(
                _PLANNED_QUERY, {"d": device_id}, f"reading the planned dispatches of device {device_id!r}", token
            )["flexPlannedDispatches"]
            plans[device_id] = _planned(answer, device_id)
        points = []
        issued = int(now)
        for device_id, plan in plans.items():
            if self._plans.get(device_id) != plan:
                points += _revision_points(device_id, plan, issued)
        current, end = self._current_plan(plans, now)
        points += current
        # Only once every point is built, so a failure above leaves both to be tried again.
        self._plans = plans
        self._plan_written_to = end
        return points

    def _current_plan(self, plans, now):
        """Write every device's plan as one series, from the current half-hour to the horizon.

        Every half-hour is written, 0 where nothing is planned, so a dispatch a revision drops
        is overwritten rather than left standing; and as far as the last plan was written, so
        one that ends sooner overwrites the half-hours the previous one planned past its end.

        Args:
            plans (dict): device -> plan, from :func:`_planned`
            now (float): unix seconds

        Returns:
            tuple: ``(points, the last half-hour written)``
        """
        start = int(now // RATE_SLOT_SECONDS) * RATE_SLOT_SECONDS
        end = int((now + PLAN_AHEAD_HOURS * 3600) // RATE_SLOT_SECONDS) * RATE_SLOT_SECONDS
        dispatches = [dispatch for plan in plans.values() for dispatch in plan]
        for _, ends, _, _ in dispatches:
            end = max(end, _slot_after(ends) - RATE_SLOT_SECONDS)
        if self._plan_written_to is not None:
            end = max(end, self._plan_written_to)
        current = {
            slot: {PLANNED_ENERGY_FIELD: 0.0, PLANNED_COUNT_FIELD: 0}
            for slot in range(start, end + 1, RATE_SLOT_SECONDS)
        }
        for begins, ends, _, energy in dispatches:
            for slot, share in _shares(begins, ends, energy):
                if slot in current:
                    current[slot][PLANNED_COUNT_FIELD] += 1
                    current[slot][PLANNED_ENERGY_FIELD] += share or 0.0
        return [(PLANNED_HEADER, slot, fields) for slot, fields in sorted(current.items())], end

    def _completed_points(self, account, now):
        """Read the completed dispatches, one point per dispatch at its start.

        Args:
            account (str): the account number, from :meth:`_dispatch_account`
            now (float): unix seconds, unused: each point is stamped at its dispatch's start

        Returns:
            list: ``(header, timestamp, fields)`` triples

        Raises:
            SourceConnectionError: the request failed, or a dispatch is not one this understands
        """
        answer = self._graphql(
            _COMPLETED_QUERY, {"a": account}, "reading the completed dispatches", self._kraken_token()
        )["completedDispatches"]
        if not isinstance(answer, list):
            raise SourceConnectionError(
                f"Octopus answered the completed dispatches without a list: {render_external(answer):.200}"
            )
        points = []
        for dispatch in answer:
            begins, ends = _dispatch_times(dispatch, "a completed dispatch")
            fields: dict[str, float] = {"duration_s": ends - begins}
            delta = _kwh(dispatch.get("delta"), "a completed dispatch's delta", dispatch)
            if delta is not None:
                fields[COMPLETED_ENERGY_FIELD] = delta
            points.append((COMPLETED_HEADER, begins, fields))
        return points


def _planned(answer, device_id):
    """Read one device's planned dispatches into a comparable plan.

    Args:
        answer (object): the answer's ``flexPlannedDispatches``
        device_id (str): the device, for the message

    Returns:
        tuple: ``(start, end, type, energy or None)`` per dispatch, sorted, so two answers
            planning the same dispatches compare equal however Octopus orders them

    Raises:
        SourceConnectionError: the answer is not a list of dispatches this understands
    """
    if not isinstance(answer, list):
        raise SourceConnectionError(
            f"Octopus answered the planned dispatches of device {device_id!r} without a list: "
            f"{render_external(answer):.200}"
        )
    plan = []
    for dispatch in answer:
        begins, ends = _dispatch_times(dispatch, f"a planned dispatch of device {device_id!r}")
        kind = dispatch.get("type")
        if not isinstance(kind, str):
            raise SourceConnectionError(
                f"Octopus answered a planned dispatch of device {device_id!r} with no type: "
                f"{render_external(dispatch):.200}"
            )
        energy = _kwh(dispatch.get("energyAddedKwh"), f"a planned dispatch of device {device_id!r}", dispatch)
        plan.append((begins, ends, kind, energy))
    return tuple(sorted(plan, key=lambda one: (one[0], one[1], one[2], -1 if one[3] is None else one[3])))


def _revision_points(device_id, plan, issued):
    """Write one revision of a device's plan, under its own ``issued`` tag.

    Args:
        device_id (str): the device, its ``device`` tag
        plan (tuple): from :func:`_planned`
        issued (int): unix seconds the revision was first seen

    Returns:
        list: ``(header, timestamp, fields)`` triples: one at the issue time counting the
            dispatches, and one per half-hour a dispatch touches
    """
    header = (
        f"{REVISIONS_MEASUREMENT},source=octopus_energy,device={escape_key_or_tag_value(device_id)},"
        f"issued={escape_key_or_tag_value(rfc3339(issued))} "
    )
    slots = {}
    for begins, ends, kind, energy in plan:
        for slot, share in _shares(begins, ends, energy):
            held = slots.setdefault(slot, {"types": set(), "energy": None})
            held["types"].add(kind)
            if share is not None:
                held["energy"] = (held["energy"] or 0.0) + share
    points = [(header, issued, {"slots": len(plan), "issued_at": issued})]
    for slot, held in sorted(slots.items()):
        # Two dispatches in one half-hour keep both
        # types rather than one chosen.
        fields = {"type": ",".join(sorted(held["types"])), "issued_at": issued}
        if held["energy"] is not None:
            fields[PLANNED_ENERGY_FIELD] = held["energy"]
        points.append((header, slot, fields))
    return points


def _slot_after(seconds):
    """Return the first half-hour boundary at or after a moment.

    Args:
        seconds (int): unix seconds

    Returns:
        int: unix seconds
    """
    return -(-seconds // RATE_SLOT_SECONDS) * RATE_SLOT_SECONDS


def _shares(begins, ends, energy):
    """Split a dispatch's energy equally across the half-hours it touches.

    Equally rather than by overlap: a planned dispatch starts on a half-hour and its energy is
    per half-hour covered, so an equal split gives each half-hour what Octopus planned for it.

    Args:
        begins (int): the dispatch's start, unix seconds
        ends (int): its end, unix seconds
        energy (float or None): its energy, or None where Octopus gave none

    Returns:
        list: ``(half-hour start, share or None)`` pairs
    """
    first = begins // RATE_SLOT_SECONDS * RATE_SLOT_SECONDS
    slots = list(range(first, max(_slot_after(ends), first + RATE_SLOT_SECONDS), RATE_SLOT_SECONDS))
    return [(slot, None if energy is None else energy / len(slots)) for slot in slots]


def _dispatch_times(dispatch, what):
    """Read a dispatch's start and end.

    Args:
        dispatch (object): one dispatch from an answer
        what (str): what it is, for the message

    Returns:
        tuple: ``(start, end)``, unix seconds, the end after the start

    Raises:
        SourceConnectionError: it is not an object with ISO-8601 times, the end after the start
    """
    if not isinstance(dispatch, dict):
        raise SourceConnectionError(f"Octopus answered {what} that is not an object: {render_external(dispatch):.200}")
    try:
        begins = Octopus._parse_interval_start(dispatch.get("start"))
        ends = Octopus._parse_interval_start(dispatch.get("end"))
    except (TypeError, ValueError, AttributeError) as e:
        raise SourceConnectionError(
            f"Octopus answered {what} whose times are not ISO-8601: {render_external(dispatch):.200}"
        ) from e
    if begins is None or ends is None or ends <= begins:
        raise SourceConnectionError(
            f"Octopus answered {what} without a start before its end: {render_external(dispatch):.200}"
        )
    return begins, ends


def _kwh(value, what, dispatch):  # noqa: DOC503
    """Read an energy Octopus gives as a GraphQL ``Decimal``.

    Args:
        value (object): the value, a number or a numeric string, or None
        what (str): what it is, for the message
        dispatch (dict): the dispatch it came from, for the message

    Returns:
        float or None: the energy, or None where Octopus gave none

    Raises:
        SourceConnectionError: it is neither None nor a finite number
    """
    if value is None:
        return None
    try:
        if isinstance(value, bool) or not isinstance(value, (int, float, str)):
            raise ValueError(value)
        energy = float(value)
    except ValueError as e:
        raise SourceConnectionError(
            f"Octopus answered {what} whose energy is not a number: {render_external(dispatch):.200}"
        ) from e
    if not math.isfinite(energy):
        raise SourceConnectionError(
            f"Octopus answered {what} whose energy is not a number: {render_external(dispatch):.200}"
        )
    return energy


def _half_hours(periods, start, end, where):
    """Write published periods as the half-hours they cover, from ``start`` up to ``end``.

    Args:
        periods (list): the answer's ``results``
        start (int): the first half-hour to write, unix seconds
        end (int): where to stop, unix seconds; also where a period with no end stops
        where (str): what was asked for, for the message

    Returns:
        list: ``(timestamp, {"unit_rate_p_per_kwh": pence})`` pairs, ascending

    Raises:
        SourceConnectionError: a period is unusable, or two give one half-hour different prices
    """
    points = {}
    for period in periods:
        begins, ends, price = _rate_period(period, where)
        first = max(begins, start)
        # Up to the next half-hour boundary, so a period that does not start on one still
        # gives the half-hours it wholly covers.
        first = -(-first // RATE_SLOT_SECONDS) * RATE_SLOT_SECONDS
        last = end if ends is None else min(ends, end)
        for slot in range(first, last, RATE_SLOT_SECONDS):
            held = points.get(slot)
            if held is not None and held[RATE_FIELD] != price:
                # Octopus answers some tariffs with one rate per payment method for the
                # same period. Which applies cannot be told from the answer, so neither is
                # stored rather than one picked silently.
                raise SourceConnectionError(
                    f"Octopus answered {where} with two prices for the half-hour from {_utc(slot)}: "
                    f"{held[RATE_FIELD]!r} and {price!r}"
                )
            points[slot] = {RATE_FIELD: price}
    return sorted(points.items())


def _covers(agreement, now):
    """Return whether an agreement is in force at a moment.

    Args:
        agreement (dict): an agreement, with ISO-8601 ``validFrom`` and ``validTo``, either null
        now (float): unix seconds

    Returns:
        bool: whether it began at or before now and has not ended

    Raises:
        SourceConnectionError: a time is not ISO-8601
    """
    try:
        begins = Octopus._parse_interval_start(agreement.get("validFrom"))
        ends = Octopus._parse_interval_start(agreement.get("validTo"))
    except (TypeError, ValueError) as e:
        raise SourceConnectionError(
            f"Octopus answered an agreement whose times are not ISO-8601: "
            f"{render_external([agreement.get('validFrom'), agreement.get('validTo')])}"
        ) from e
    return (begins is None or begins <= now) and (ends is None or now < ends)


class _Unfetchable(SourceConnectionError):
    """Octopus answered that it could not fetch the dispatches: its own brief fault, retried."""


def _pause(seconds) -> None:
    """Wait before a retry. Its own function so a test can skip the wait without patching ``time``.

    Args:
        seconds (float): how long
    """
    time.sleep(seconds)


def _unfetchable(errors):
    """Whether every GraphQL error says only that Octopus could not fetch dispatches.

    Args:
        errors (object): the answer's ``errors``

    Returns:
        bool: True when there is at least one error and each carries an unfetchable code
    """
    if not isinstance(errors, list) or not errors:
        return False
    for error in errors:
        extensions = error.get("extensions") if isinstance(error, dict) else None
        if not isinstance(extensions, dict) or extensions.get("errorCode") not in _UNFETCHABLE_CODES:
            return False
    return True


def _graphql_error(error):
    """Describe one GraphQL error by its code, message and description.

    Args:
        error (object): one entry of the answer's ``errors``

    Returns:
        str: such as ``KT-CT-1139: Invalid data. (Authentication failed.)``, or the entry as given
    """
    if not isinstance(error, dict):
        return repr(error)
    extensions = error.get("extensions")
    if not isinstance(extensions, dict):
        extensions = {}
    code = extensions.get("errorCode")
    description = extensions.get("errorDescription")
    return f"{code + ': ' if code else ''}{error.get('message')}{f' ({description})' if description else ''}"


def _utc(seconds):
    """Format unix seconds as the UTC timestamp Octopus's ``period_from`` takes.

    Args:
        seconds (float): unix seconds

    Returns:
        str: such as ``2026-12-02T11:00:00Z``
    """
    return datetime.fromtimestamp(seconds, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _rate_period(period, where):
    """Read one published period: when it starts and ends, and its price including VAT.

    Args:
        period (object): one entry of the answer's ``results``
        where (str): what was asked for, for the message

    Returns:
        tuple: (start, end or None where the period has no end, both unix seconds; the price)

    Raises:
        SourceConnectionError: the entry is not a period with a start and a finite price, or
            its times are not ISO-8601
    """
    if not isinstance(period, dict):
        raise SourceConnectionError(f"Octopus answered {where} with a period that is not an object: {period!r:.200}")
    price = period.get("value_inc_vat")
    if isinstance(price, bool) or not isinstance(price, (int, float)) or not math.isfinite(price):
        raise SourceConnectionError(
            f"Octopus answered {where} with a period whose price is not a number: {period!r:.200}"
        )
    try:
        begins = Octopus._parse_interval_start(period.get("valid_from"))
        ends = Octopus._parse_interval_start(period.get("valid_to"))
    except (TypeError, ValueError) as e:
        raise SourceConnectionError(
            f"Octopus answered {where} with a period whose times are not ISO-8601: {period!r:.200}"
        ) from e
    if begins is None:
        raise SourceConnectionError(f"Octopus answered {where} with a period that has no start: {period!r:.200}")
    return begins, ends, price
