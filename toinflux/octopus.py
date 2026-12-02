"""Functions to get Octopus Energy data ready to send to InfluxDB."""

__author__ = "Gavin Lucas"
__copyright__ = "Copyright (C) 2025 Gavin Lucas"
__license__ = "MIT"

import math
import time
import requests
from datetime import datetime, timezone
from toinflux.influx import DataHandler
from toinflux.exceptions import SourceConnectionError
from toinflux.general import render_external, render_values

OCTOPUS_BASE_URL = "https://api.octopus.energy/v1"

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
        MCP_DESCRIPTION (str): what this source advertises to an MCP client.
        MCP_LIVE_STATE (bool): False - readings arrive up to 24 h late, so a live API call is
            no fresher than InfluxDB and current-state reads the latest recorded point instead.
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

    MCP_DESCRIPTION = "Octopus Energy smart meter: latest electricity/gas consumption and unit rate."
    # ~24 h delayed, so a live API read is no fresher than InfluxDB - current-state
    # reads the latest recorded point instead of calling get_data() (see DataHandler).
    MCP_LIVE_STATE = False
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
    def _parse_interval_start(interval_start):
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

    def get_data(self):
        """Get the latest electricity/gas consumption and optionally current unit rate from Octopus Energy.

        Consumption is returned as the most recent half-hourly reading (smart meter data
        typically arrives with a delay of up to 24 hours). Gas consumption is only collected
        if ``gas_mprn`` and ``gas_meter_serial`` are configured in settings; its unit depends
        on the meter type (kWh for SMETS1 Secure meters, m3 for SMETS2 meters), so it is sent
        unconverted as ``gas_consumption``. If ``product_code`` and ``tariff_code`` are
        configured in settings, the current electricity unit rate for that tariff is also collected.

        Also sets ``self.timestamp`` to the reading's own interval start, so that re-reading the
        same latest reading overwrites its point rather than adding a duplicate.

        Returns:
            dict: ``consumption_kwh`` for the most recent half hour, plus ``gas_consumption``
                and ``unit_rate_p_per_kwh`` when the settings for each are present. A field the
                API had no result for is absent rather than None.

        Raises:
            SourceConnectionError: propagated from ``_get`` when the API could not be reached,
                or answered with an error
            ValueError: propagated from ``_parse_interval_start`` when the API returned an
                ``interval_start`` that is not an ISO-8601 timestamp
        """
        self.influx_header = "octopus,source=octopus_energy "
        self.data = {}
        self.timestamp = None

        # Get most recent electricity consumption reading
        mpan = self.source_settings["mpan"]
        serial = self.source_settings["meter_serial"]
        result = self._get(
            f"electricity-meter-points/{mpan}/meters/{serial}/consumption/" "?page_size=1&order_by=-period"
        )
        if result.get("results"):
            reading = result["results"][0]
            self.data["consumption_kwh"] = reading["consumption"]
            # Write the point at the reading's own interval start rather than "now" - readings
            # arrive up to 24h late, and Octopus keeps re-serving the same latest reading for
            # ~30 min before the next one lands, so a fixed timestamp makes repeat writes of the
            # same reading idempotent (overwrite) instead of creating duplicate points.
            self.timestamp = self._parse_interval_start(reading.get("interval_start"))

        # Get most recent gas consumption reading, if a gas meter is configured
        gas_mprn = self.source_settings.get("gas_mprn")
        gas_meter_serial = self.source_settings.get("gas_meter_serial")
        if gas_mprn and gas_meter_serial:
            result = self._get(
                f"gas-meter-points/{gas_mprn}/meters/{gas_meter_serial}/consumption/" "?page_size=1&order_by=-period"
            )
            if result.get("results"):
                self.data["gas_consumption"] = result["results"][0]["consumption"]

        # Get current unit rate if tariff is configured (useful for time-of-use tariffs)
        product_code = self.source_settings.get("product_code")
        tariff_code = self.source_settings.get("tariff_code")
        if product_code and tariff_code:
            now = datetime.now(timezone.utc)
            slot_min = (now.minute // 30) * 30
            slot_start = now.replace(minute=slot_min, second=0, microsecond=0)
            period_from = slot_start.strftime("%Y-%m-%dT%H:%M:%SZ")
            result = self._get(
                f"products/{product_code}/electricity-tariffs/{tariff_code}/"
                f"standard-unit-rates/?period_from={period_from}&page_size=1"
            )
            if result.get("results"):
                self.data["unit_rate_p_per_kwh"] = result["results"][0]["value_inc_vat"]

        return self.data

    @classmethod
    def settings_problems(cls, source, source_settings):
        """Return problems with ``rates_ahead``, which needs the tariff to read rates for.

        The type is checked for every source with a published setting by ``validate_settings()``;
        this adds what only Octopus knows: the rates are a tariff's, so switching them on without
        ``product_code`` and ``tariff_code`` would collect nothing and say nothing.

        Args:
            source (str): the source name, for the message
            source_settings (dict): the ``octopus`` section

        Returns:
            list: error strings, empty when ``rates_ahead`` is off or usable
        """
        if source_settings.get(RATES_AHEAD_KEY) is not True:
            return []
        missing = [key for key in ("product_code", "tariff_code") if not source_settings.get(key)]
        if missing:
            return [
                f"{source}.{RATES_AHEAD_KEY} needs {render_values(missing)} set, to say which tariff's rates to collect"
            ]
        return []

    def get_forecast(self):
        """Get the tariff's published unit rates ahead, one point per half-hour.

        From the public ``standard-unit-rates`` endpoint, from the start of the current
        half-hour to ``RATES_AHEAD_HOURS`` ahead. Every period is written as the half-hours it
        covers, each stamped at its own start: a fixed-window tariff publishes periods of six
        and eighteen hours, and a series a plan reads must be evenly spaced for each step to
        find the value covering it. A period with no end, as a flat tariff has, runs to the
        bound. Knows nothing of any tariff's rules: whatever Octopus publishes is stored.

        Returns:
            list: ``(timestamp, {"unit_rate_p_per_kwh": pence})`` pairs, ascending, each stamped
                at a half-hour's start. Empty when ``rates_ahead`` is off, or Octopus has
                published nothing for the window.

        Raises:
            SourceConnectionError: the API could not be reached or answered with an error, or
                answered with something that is not a list of rates: more than one page, a
                period without a usable start or price, or two periods giving the same
                half-hour different prices
        """
        if not self.published_fields_for(self.source_settings):
            return []
        product_code = self.source_settings["product_code"]
        tariff_code = self.source_settings["tariff_code"]
        start = int(time.time() // RATE_SLOT_SECONDS) * RATE_SLOT_SECONDS
        end = start + RATES_AHEAD_HOURS * 3600
        where = f"the unit rates ahead for tariff {tariff_code!r} of product {product_code!r}"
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
            # A 200 whose body is only errors: seen on 2 December 2026 for VAR-22-11-01, whose
            # rates Octopus said had moved to another address. Its words are what says why.
            raise SourceConnectionError(f"Octopus refused {where}: {render_external(result['errors'])}")
        if not isinstance(periods, list):
            raise SourceConnectionError(f"Octopus answered {where} without a list of rates (got {result!r:.200})")
        if result.get("next"):
            # Raised rather than the first page stored as if it were all: a truncated answer
            # would leave half-hours that are published looking unpublished.
            raise SourceConnectionError(
                f"Octopus answered {where} with more than one page of {RATES_PAGE_SIZE} periods, "
                f"more than {RATES_AHEAD_HOURS} hours of half-hours can need"
            )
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


def _utc(seconds):
    """Format unix seconds as the UTC timestamp Octopus's ``period_from`` takes.

    Args:
        seconds (float): unix seconds

    Returns:
        str: such as ``2026-12-02T11:00:00Z``
    """
    return datetime.fromtimestamp(seconds, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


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
