"""Unit tests for johomu.octopus (Octopus)."""

from datetime import datetime, UTC
from unittest.mock import MagicMock, patch
import time

import pytest
import requests
from johomu.octopus import Octopus
from johomu.exceptions import NotPublishedError, SourceConnectionError
from johomu.influx import InfluxWriteError


@pytest.fixture(autouse=True)
def pauses(monkeypatch):
    """Record the retry's pauses instead of sleeping through them."""
    taken = []
    monkeypatch.setattr("johomu.octopus._pause", taken.append)
    return taken


def _octopus_settings(base):
    """Build minimal settings dict for Octopus tests."""
    settings = {**base}
    settings["octopus"] = {
        "db": "octopus_db",
        "interval": 1800,
        "api_key": "test_api_key",
        "mpan": "1234567890123",
        "meter_serial": "E1A1234567",
    }
    return settings


def _mock_get(responses):
    """Return a side_effect function that yields successive mock responses."""
    responses_iter = iter(responses)

    def side_effect(*args, **kwargs):
        resp = MagicMock()
        resp.json.return_value = next(responses_iter)
        return resp

    return side_effect


@pytest.fixture(autouse=True)
def no_account(monkeypatch):
    """Answer every GraphQL request as unreachable, unless a test answers it itself.

    The tariff is looked up from the account on every collection, so without this each test
    would try to reach Octopus. Patched on the class, so a test patching its handler's own
    session answers instead.
    """
    monkeypatch.setattr(
        requests.Session, "post", MagicMock(side_effect=requests.exceptions.ConnectionError("no account in this test"))
    )


class TestOctopus:
    """Tests for Octopus class."""

    def test_get_data_returns_consumption_and_sets_influx_header(self, sample_settings):
        """get_data returns consumption_kwh from latest reading and sets influx_header."""
        settings = _octopus_settings(sample_settings)
        consumption_response = {"results": [{"consumption": 0.123}]}
        with patch("johomu.influx.load_settings") as mock_load_settings:
            mock_load_settings.return_value = settings
            handler = Octopus(source="octopus")
            with patch.object(handler.session, "get", side_effect=_mock_get([consumption_response])):
                result = handler.get_data()
                assert result["consumption_kwh"] == 0.123
                assert handler.influx_header == "octopus,source=octopus_energy "
                assert handler.data == result

    def test_get_data_sets_timestamp_from_interval_start(self, sample_settings):
        """get_data sets self.timestamp from the reading's interval_start, not the current time.

        Octopus publishes half-hourly readings hours late and revises them, so the same interval
        arrives more than once. Stamping with collection time would write each arrival as a new
        point; stamping with the interval's own start makes a re-write overwrite the previous
        one, because InfluxDB keys a point by its series and timestamp."""
        settings = _octopus_settings(sample_settings)
        consumption_response = {"results": [{"consumption": 0.123, "interval_start": "2026-07-06T10:00:00+01:00"}]}
        with patch("johomu.influx.load_settings") as mock_load_settings:
            mock_load_settings.return_value = settings
            handler = Octopus(source="octopus")
            with patch.object(handler.session, "get", side_effect=_mock_get([consumption_response])):
                handler.get_data()
                # 2026-07-06T10:00:00+01:00 == 2026-07-06T09:00:00Z
                assert handler.timestamp == 1783328400

    def test_get_data_leaves_timestamp_none_without_interval_start(self, sample_settings):
        """get_data leaves self.timestamp as None when the API omits interval_start (send_data then defaults to now)."""
        settings = _octopus_settings(sample_settings)
        consumption_response = {"results": [{"consumption": 0.123}]}
        with patch("johomu.influx.load_settings") as mock_load_settings:
            mock_load_settings.return_value = settings
            handler = Octopus(source="octopus")
            with patch.object(handler.session, "get", side_effect=_mock_get([consumption_response])):
                handler.get_data()
                assert handler.timestamp is None

    def test_get_data_resets_timestamp_when_no_consumption_results(self, sample_settings):
        """get_data resets self.timestamp to None on a cycle with no consumption results."""
        settings = _octopus_settings(sample_settings)
        with patch("johomu.influx.load_settings") as mock_load_settings:
            mock_load_settings.return_value = settings
            handler = Octopus(source="octopus")
            handler.timestamp = 1234567890
            with patch.object(handler.session, "get", side_effect=_mock_get([{"results": []}])):
                handler.get_data()
                assert handler.timestamp is None

    def test_get_data_includes_gas_consumption_when_gas_meter_configured(self, sample_settings):
        """get_data adds gas_consumption when gas_mprn and gas_meter_serial are set."""
        settings = _octopus_settings(sample_settings)
        settings["octopus"]["gas_mprn"] = "9876543210"
        settings["octopus"]["gas_meter_serial"] = "G4F1234567"
        elec_response = {"results": [{"consumption": 0.123}]}
        gas_response = {"results": [{"consumption": 1.5}]}
        with patch("johomu.influx.load_settings") as mock_load_settings:
            mock_load_settings.return_value = settings
            handler = Octopus(source="octopus")
            with patch.object(handler.session, "get", side_effect=_mock_get([elec_response, gas_response])) as mock_get:
                result = handler.get_data()
                assert result["consumption_kwh"] == 0.123
                assert result["gas_consumption"] == 1.5
                gas_url = mock_get.call_args_list[1][0][0]
                assert "gas-meter-points/9876543210/meters/G4F1234567/consumption/" in gas_url

    def test_get_data_skips_gas_consumption_when_not_configured(self, sample_settings):
        """get_data omits gas_consumption when gas_mprn/gas_meter_serial are absent."""
        settings = _octopus_settings(sample_settings)
        consumption_response = {"results": [{"consumption": 0.123}]}
        with patch("johomu.influx.load_settings") as mock_load_settings:
            mock_load_settings.return_value = settings
            handler = Octopus(source="octopus")
            with patch.object(handler.session, "get", side_effect=_mock_get([consumption_response])) as mock_get:
                result = handler.get_data()
                assert "gas_consumption" not in result
                assert mock_get.call_count == 1

    def test_get_data_handles_empty_gas_consumption_results(self, sample_settings):
        """get_data omits gas_consumption when the API returns no results for the gas meter."""
        settings = _octopus_settings(sample_settings)
        settings["octopus"]["gas_mprn"] = "9876543210"
        settings["octopus"]["gas_meter_serial"] = "G4F1234567"
        elec_response = {"results": [{"consumption": 0.123}]}
        with patch("johomu.influx.load_settings") as mock_load_settings:
            mock_load_settings.return_value = settings
            handler = Octopus(source="octopus")
            with patch.object(handler.session, "get", side_effect=_mock_get([elec_response, {"results": []}])):
                result = handler.get_data()
                assert "gas_consumption" not in result

    def test_get_data_includes_unit_rate_when_tariff_configured(self, sample_settings):
        """get_data adds unit_rate_p_per_kwh when product_code and tariff_code are set."""
        settings = _octopus_settings(sample_settings)
        settings["octopus"]["product_code"] = "AGILE-FLEX-22-11-25"
        settings["octopus"]["tariff_code"] = "E-1R-AGILE-FLEX-22-11-25-C"
        consumption_response = {"results": [{"consumption": 0.25}]}
        rate_response = {"results": [{"value_inc_vat": 18.5}]}
        with patch("johomu.influx.load_settings") as mock_load_settings:
            mock_load_settings.return_value = settings
            handler = Octopus(source="octopus")
            with patch.object(handler.session, "get", side_effect=_mock_get([consumption_response, rate_response])):
                result = handler.get_data()
                assert result["consumption_kwh"] == 0.25
                assert result["unit_rate_p_per_kwh"] == 18.5

    def test_get_data_skips_unit_rate_when_no_tariff_configured(self, sample_settings):
        """get_data omits unit_rate_p_per_kwh when product_code or tariff_code is absent."""
        settings = _octopus_settings(sample_settings)
        consumption_response = {"results": [{"consumption": 0.1}]}
        with patch("johomu.influx.load_settings") as mock_load_settings:
            mock_load_settings.return_value = settings
            handler = Octopus(source="octopus")
            with patch.object(handler.session, "get", side_effect=_mock_get([consumption_response])):
                result = handler.get_data()
                assert "unit_rate_p_per_kwh" not in result

    def test_get_data_handles_empty_consumption_results(self, sample_settings):
        """get_data returns empty dict when API returns no consumption results."""
        settings = _octopus_settings(sample_settings)
        with patch("johomu.influx.load_settings") as mock_load_settings:
            mock_load_settings.return_value = settings
            handler = Octopus(source="octopus")
            with patch.object(handler.session, "get", side_effect=_mock_get([{"results": []}])):
                result = handler.get_data()
                assert result == {}

    def test_get_data_raises_source_connection_error_on_request_exception(self, sample_settings):
        """get_data raises SourceConnectionError when the HTTP request fails."""
        settings = _octopus_settings(sample_settings)
        with patch("johomu.influx.load_settings") as mock_load_settings:
            mock_load_settings.return_value = settings
            handler = Octopus(source="octopus")
            with patch.object(
                handler.session,
                "get",
                side_effect=requests.exceptions.ConnectionError("refused"),
            ):
                with pytest.raises(SourceConnectionError):
                    handler.get_data()

    def test_get_data_uses_api_key_for_auth(self, sample_settings):
        """get_data authenticates with api_key as basic auth username."""
        settings = _octopus_settings(sample_settings)
        consumption_response = {"results": [{"consumption": 0.5}]}
        with patch("johomu.influx.load_settings") as mock_load_settings:
            mock_load_settings.return_value = settings
            handler = Octopus(source="octopus")
            with patch.object(handler.session, "get", side_effect=_mock_get([consumption_response])) as mock_get:
                handler.get_data()
                auth_used = mock_get.call_args[1]["auth"]
                assert auth_used == ("test_api_key", "")


def _readings(*pairs):
    """Build a consumption answer, newest first, in the shape the live API gave on 2026-12-16.

    Recorded from ``.../consumption/?page_size=336&order_by=-period`` for an electricity and a gas
    meter: these keys, a float ``consumption``, UTC times ending in Z, and every half-hour present.
    """
    return {
        "count": len(pairs),
        "next": None,
        "previous": None,
        "results": [
            {"consumption": value, "interval_start": _z(start), "interval_end": _z(start + 1800)}
            for start, value in sorted(pairs, reverse=True)
        ],
    }


def _z(seconds):
    return datetime.fromtimestamp(seconds, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


#: 2026-12-15T00:00:00Z, the newest electricity reading in that answer. The newest gas reading was
#: the half-hour before it.
MIDNIGHT = 1797292800


class _Collector:
    """Collects and sends once per call, giving the points the writer was handed."""

    def __init__(self, handler, settings):
        self.handler = handler
        self.settings = settings
        self.urls = []

    def __call__(self, *answers):
        writer = MagicMock()
        with (
            patch.object(self.handler.session, "get", side_effect=_mock_get(list(answers))) as get,
            patch("johomu.influx.writer_for", return_value=writer),
        ):
            self.handler.get_data()
            self.handler.send_data()
        self.urls = [call[0][0] for call in get.call_args_list]
        return [call[0][2] for call in writer.submit.call_args_list]


class TestEveryHalfHourIsWritten:
    """Octopus publishes a day at once, so writing only the newest reading stored one in forty-eight."""

    @pytest.fixture
    def collect(self, sample_settings):
        """Return a collector over one handler with both meters configured."""
        settings = _octopus_settings(sample_settings)
        settings["octopus"].update({"gas_mprn": "9876543210", "gas_meter_serial": "G4F1234567"})
        with patch("johomu.influx.load_settings", return_value=settings):
            return _Collector(Octopus(source="octopus"), settings)

    def test_each_reading_is_written_at_its_own_start(self, collect):
        lines = collect(
            _readings((MIDNIGHT - 3600, 0.3), (MIDNIGHT - 1800, 0.205), (MIDNIGHT, 0.137)),
            _readings((MIDNIGHT - 3600, 1.5), (MIDNIGHT - 1800, 0.5)),
        )
        assert lines == [
            f"octopus,source=octopus_energy consumption_kwh=0.3,gas_consumption=1.5 {MIDNIGHT - 3600}",
            f"octopus,source=octopus_energy consumption_kwh=0.205,gas_consumption=0.5 {MIDNIGHT - 1800}",
            f"octopus,source=octopus_energy consumption_kwh=0.137 {MIDNIGHT}",
        ]
        assert collect.handler.data == {"consumption_kwh": 0.137, "gas_consumption": 0.5}
        assert collect.handler.timestamp == MIDNIGHT

    def test_a_week_of_each_meter_is_asked_for_newest_first(self, collect):
        collect(_readings((MIDNIGHT, 0.1)), _readings((MIDNIGHT, 0.2)))
        assert len(collect.urls) == 2
        assert all(url.endswith("/consumption/?page_size=336&order_by=-period") for url in collect.urls)

    def test_only_new_and_revised_readings_are_written_again(self, collect):
        gas = _readings()
        collect(_readings((MIDNIGHT - 1800, 0.2), (MIDNIGHT, 0.1)), gas)
        assert collect(_readings((MIDNIGHT - 1800, 0.2), (MIDNIGHT, 0.1)), gas) == []
        assert collect(_readings((MIDNIGHT - 1800, 0.25), (MIDNIGHT, 0.1), (MIDNIGHT + 1800, 0.4)), gas) == [
            f"octopus,source=octopus_energy consumption_kwh=0.25 {MIDNIGHT - 1800}",
            f"octopus,source=octopus_energy consumption_kwh=0.4 {MIDNIGHT + 1800}",
        ]

    def test_readings_whose_write_failed_are_written_next_time(self, collect):
        answers = (_readings((MIDNIGHT, 0.1)), _readings())
        with patch("johomu.influx.DataHandler.send_data", side_effect=InfluxWriteError("refused")):
            with pytest.raises(InfluxWriteError, match="refused"):
                collect(*answers)
        assert collect(*answers) == [f"octopus,source=octopus_energy consumption_kwh=0.1 {MIDNIGHT}"]

    def test_gas_is_written_where_there_is_no_electricity_reading(self, collect):
        assert collect(_readings(), _readings((MIDNIGHT, 0.5))) == [
            f"octopus,source=octopus_energy gas_consumption=0.5 {MIDNIGHT}"
        ]

    def test_the_rate_is_written_at_the_half_hour_it_is_the_price_for(self, collect):
        """It was written at the newest reading's time, a day or more before it applied."""
        collect.settings["octopus"].update({"product_code": "P", "tariff_code": "T"})
        with patch("johomu.octopus.time.time", return_value=MIDNIGHT + 33 * 3600 + 1099):
            lines = collect(_readings((MIDNIGHT, 0.1)), _readings(), {"results": [{"value_inc_vat": 25.85}]})
        assert lines == [
            f"octopus,source=octopus_energy consumption_kwh=0.1 {MIDNIGHT}",
            f"octopus,source=octopus_energy unit_rate_p_per_kwh=25.85 {MIDNIGHT + 33 * 3600}",
        ]

    def test_only_the_current_half_hour_s_rate_is_asked_for(self, collect):
        """Octopus answers newest first. Read live at 09:18Z on 2026-12-16 with no period_to, Agile
        region C gave the 22:30Z price, 23.4, and with it the 09:00Z price, 25.85."""
        collect.settings["octopus"].update({"product_code": "P", "tariff_code": "T"})
        with patch("johomu.octopus.time.time", return_value=MIDNIGHT + 33 * 3600 + 1099):
            collect(_readings(), _readings(), {"results": [{"value_inc_vat": 25.85}]})
        assert collect.urls[2].endswith(
            "/products/P/electricity-tariffs/T/standard-unit-rates/"
            "?period_from=2026-12-16T09:00:00Z&period_to=2026-12-16T09:30:00Z&page_size=1"
        )

    def test_the_rate_is_written_once_a_half_hour(self, collect):
        collect.settings["octopus"].update({"product_code": "P", "tariff_code": "T"})
        answers = (_readings((MIDNIGHT, 0.1)), _readings(), {"results": [{"value_inc_vat": 18.5}]})
        written = []
        for later in (0, 300, 1800):
            with patch("johomu.octopus.time.time", return_value=MIDNIGHT + 33 * 3600 + later):
                written.append(collect(*answers))
        assert [len(lines) for lines in written] == [2, 0, 1]

    def test_a_callers_own_point_is_written_as_it_is(self, collect):
        """The heartbeat and the dispatches go through send_data() too, with data of their own."""
        collect(_readings((MIDNIGHT, 0.1)), _readings())
        writer = MagicMock()
        with patch("johomu.influx.writer_for", return_value=writer):
            collect.handler.send_side_points([("other,source=x ", 1700000000, {"n": 1})])
        assert [call[0][2] for call in writer.submit.call_args_list] == ["other,source=x n=1 1700000000"]

    def test_a_collection_that_finds_nothing_says_so(self, collect, caplog):
        with patch("johomu.influx.writer_for") as writer_for:
            writer_for.return_value.pending.return_value = False
            collect.handler.data = {}
            collect.handler.send_data()
        assert "No data to send to InfluxDB" in caplog.text


# Recorded from the live API, region C. Agile
# (AGILE-24-10-01/E-1R-AGILE-24-10-01-C, period 21:00Z-23:00Z): half-hour periods, newest first.
AGILE_RATES = {
    "count": 4,
    "next": None,
    "previous": None,
    "results": [
        {
            "value_exc_vat": 34.8,
            "value_inc_vat": 34.8,
            "valid_from": "2026-12-02T22:30:00Z",
            "valid_to": "2026-12-02T23:00:00Z",
            "payment_method": None,
        },
        {
            "value_exc_vat": 37.72,
            "value_inc_vat": 37.72,
            "valid_from": "2026-12-02T22:00:00Z",
            "valid_to": "2026-12-02T22:30:00Z",
            "payment_method": None,
        },
        {
            "value_exc_vat": 38.72,
            "value_inc_vat": 38.72,
            "valid_from": "2026-12-02T21:30:00Z",
            "valid_to": "2026-12-02T22:00:00Z",
            "payment_method": None,
        },
        {
            "value_exc_vat": 41.87,
            "value_inc_vat": 41.87,
            "valid_from": "2026-12-02T21:00:00Z",
            "valid_to": "2026-12-02T21:30:00Z",
            "payment_method": None,
        },
    ],
}

# Intelligent Octopus Go (INTELLI-VAR-24-10-29/E-1R-INTELLI-VAR-24-10-29-C), the same day: two
# fixed periods a day, six and eighteen hours long.
IOG_RATES = {
    "count": 3,
    "next": None,
    "previous": None,
    "results": [
        {
            "value_exc_vat": 6.6,
            "value_inc_vat": 6.6,
            "valid_from": "2026-12-02T23:30:00Z",
            "valid_to": "2026-12-03T05:30:00Z",
            "payment_method": None,
        },
        {
            "value_exc_vat": 36.12,
            "value_inc_vat": 36.12,
            "valid_from": "2026-12-02T05:30:00Z",
            "valid_to": "2026-12-02T23:30:00Z",
            "payment_method": None,
        },
        {
            "value_exc_vat": 6.6,
            "value_inc_vat": 6.6,
            "valid_from": "2026-12-01T23:30:00Z",
            "valid_to": "2026-12-02T05:30:00Z",
            "payment_method": None,
        },
    ],
}

# VAR-22-11-01 the same day: a 200 whose body is only errors. Trimmed to one message.
MOVED = {
    "errors": [
        {
            "message": "This API address has changed. Please use https://api.oegb-kraken.energy/v1/products/...",
            "extensions": {"errorType": "DOMAIN_MIGRATED"},
        }
    ]
}

#: 21:10Z on 2 December 2026, inside the 21:00Z half-hour.
NOW = 1796245200 + 600
#: 21:00Z, the start of the half-hour NOW is in.
SLOT = 1796245200


def _rates_handler(sample_settings, **section):
    settings = _octopus_settings(sample_settings)
    settings["octopus"].update(
        {"product_code": "AGILE-24-10-01", "tariff_code": "E-1R-AGILE-24-10-01-C", "rates_ahead": True, **section}
    )
    with patch("johomu.influx.load_settings", return_value=settings):
        return Octopus(source="octopus")


def _fetch(handler, *answers):
    get = MagicMock(side_effect=_mock_get(list(answers)))
    with patch.object(handler.session, "get", get), patch("johomu.octopus.time.time", return_value=NOW):
        return handler.get_forecast(), get


class TestRatesAhead:
    """The tariff's published unit rates ahead, as a series a plan can read."""

    def test_the_constants_are_the_moment_they_name(self):
        from datetime import datetime

        assert datetime.fromtimestamp(SLOT, UTC).isoformat() == "2026-12-02T21:00:00+00:00"

    def test_off_by_default_asks_nothing(self, sample_settings):
        settings = _octopus_settings(sample_settings)
        settings["octopus"].update({"product_code": "P", "tariff_code": "T"})
        with patch("johomu.influx.load_settings", return_value=settings):
            handler = Octopus(source="octopus")
        points, get = _fetch(handler)
        assert points == []
        get.assert_not_called()

    def test_off_when_not_exactly_true(self, sample_settings):
        handler = _rates_handler(sample_settings, rates_ahead="true")
        points, get = _fetch(handler)
        assert points == []
        get.assert_not_called()

    def test_agile_half_hours_are_stamped_at_their_own_starts(self, sample_settings):
        points, get = _fetch(_rates_handler(sample_settings), AGILE_RATES)
        assert points == [
            (SLOT, {"unit_rate_p_per_kwh": 41.87}),
            (SLOT + 1800, {"unit_rate_p_per_kwh": 38.72}),
            (SLOT + 3600, {"unit_rate_p_per_kwh": 37.72}),
            (SLOT + 5400, {"unit_rate_p_per_kwh": 34.8}),
        ]

    def test_the_request_asks_from_the_current_half_hour_to_the_bound_in_one_page(self, sample_settings):
        _, get = _fetch(_rates_handler(sample_settings), AGILE_RATES)
        url = get.call_args.args[0]
        assert url == (
            "https://api.oegb-kraken.energy/v1/products/AGILE-24-10-01/electricity-tariffs/E-1R-AGILE-24-10-01-C/"
            "standard-unit-rates/?period_from=2026-12-02T21:00:00Z&period_to=2026-12-04T21:00:00Z&page_size=1500"
        )
        assert get.call_args.kwargs["timeout"] == 10
        assert get.call_args.kwargs["auth"] is None, "public rates: the account key is not sent"

    def test_long_periods_are_written_as_every_half_hour_they_cover(self, sample_settings):
        """A plan finds the value covering a step by the series' spacing, so six- and
        eighteen-hour periods have to arrive as half-hours. The period that began before now is
        written from the current half-hour, not from its own start."""
        points, _ = _fetch(_rates_handler(sample_settings), IOG_RATES)
        stamps = [stamp for stamp, _ in points]
        assert stamps == list(range(SLOT, SLOT + 17 * 1800, 1800)), "21:00Z to 05:00Z inclusive"
        assert points[0][1] == {"unit_rate_p_per_kwh": 36.12}, "21:00Z, inside 05:30Z-23:30Z"
        assert points[4][1] == {"unit_rate_p_per_kwh": 36.12}, "23:00Z"
        assert points[5] == (SLOT + 5 * 1800, {"unit_rate_p_per_kwh": 6.6}), "23:30Z"
        assert points[-1] == (SLOT + 16 * 1800, {"unit_rate_p_per_kwh": 6.6}), "05:00Z, the last before 05:30Z"

    def test_a_period_with_no_end_runs_to_the_bound(self, sample_settings):
        flat = {
            "next": None,
            "results": [{"value_inc_vat": 24.5, "valid_from": "2026-04-01T00:00:00Z", "valid_to": None}],
        }
        points, _ = _fetch(_rates_handler(sample_settings), flat)
        assert len(points) == 96
        assert points[0][0] == SLOT and points[-1][0] == SLOT + 95 * 1800
        assert {fields["unit_rate_p_per_kwh"] for _, fields in points} == {24.5}

    def test_a_revised_rate_is_stamped_where_the_first_was(self, sample_settings):
        """InfluxDB keeps one value per series and timestamp, so the same stamp is what makes
        the revision replace the rate rather than sit beside it. Confirmed against real servers
        by tests/integration/test_forecasts_influxdb.py."""
        handler = _rates_handler(sample_settings)
        revised = {
            "next": None,
            "results": [dict(AGILE_RATES["results"][-1], value_inc_vat=40.0)],
        }
        first, _ = _fetch(handler, AGILE_RATES)
        second, _ = _fetch(handler, revised)
        assert second == [(SLOT, {"unit_rate_p_per_kwh": 40.0})]
        assert first[0][0] == second[0][0]

    def test_two_prices_for_one_half_hour_are_refused_not_chosen_between(self, sample_settings):
        both = {
            "next": None,
            "results": [
                {
                    "value_inc_vat": 30.0,
                    "valid_from": "2026-12-02T21:00:00Z",
                    "valid_to": "2026-12-02T21:30:00Z",
                    "payment_method": "DIRECT_DEBIT",
                },
                {
                    "value_inc_vat": 31.5,
                    "valid_from": "2026-12-02T21:00:00Z",
                    "valid_to": "2026-12-02T21:30:00Z",
                    "payment_method": "NON_DIRECT_DEBIT",
                },
            ],
        }
        with pytest.raises(
            SourceConnectionError, match=r"two prices for the half-hour from 2026-12-02T21:00:00Z: 30.0 and 31.5"
        ):
            _fetch(_rates_handler(sample_settings), both)

    def test_a_second_page_is_refused_rather_than_stored_as_all(self, sample_settings):
        paged = dict(AGILE_RATES, next="https://api.oegb-kraken.energy/v1/products/...&page=2")
        with pytest.raises(SourceConnectionError, match="more than one page of 1500 periods"):
            _fetch(_rates_handler(sample_settings), paged)

    def test_an_answer_that_is_only_errors_says_what_octopus_said(self, sample_settings):
        with pytest.raises(SourceConnectionError) as caught:
            _fetch(_rates_handler(sample_settings), MOVED)
        message = str(caught.value)
        assert "Octopus refused the unit rates ahead for tariff 'E-1R-AGILE-24-10-01-C'" in message
        assert "This API address has changed" in message

    @pytest.mark.parametrize(
        "answer, said",
        [
            ({"detail": "Not found."}, "without a list of rates"),
            ({"next": None, "results": ["21:00"]}, "a period that is not an object"),
            (
                {"next": None, "results": [{"valid_from": "2026-12-02T21:00:00Z", "value_inc_vat": None}]},
                "price is not a number",
            ),
            (
                {"next": None, "results": [{"valid_from": "2026-12-02T21:00:00Z", "value_inc_vat": True}]},
                "price is not a number",
            ),
            ({"next": None, "results": [{"valid_from": "tomorrow", "value_inc_vat": 1.0}]}, "not ISO-8601"),
            ({"next": None, "results": [{"value_inc_vat": 1.0}]}, "has no start"),
        ],
    )
    def test_an_answer_that_is_not_rates_is_refused_saying_why(self, sample_settings, answer, said):
        with pytest.raises(SourceConnectionError, match=said):
            _fetch(_rates_handler(sample_settings), answer)

    def test_an_unreachable_api_names_the_tariff(self, sample_settings):
        handler = _rates_handler(sample_settings)
        failing = MagicMock(side_effect=requests.exceptions.ConnectionError("Connection refused"))
        with patch.object(handler.session, "get", failing), patch("johomu.octopus.time.time", return_value=NOW):
            with pytest.raises(SourceConnectionError) as caught:
                handler.get_forecast()
        message = str(caught.value)
        assert "Could not fetch the unit rates ahead for tariff 'E-1R-AGILE-24-10-01-C'" in message
        assert "Connection refused" in message

    def test_half_a_tariff_is_refused_at_validation(self):
        """Both codes are optional, the account naming the tariff, but one alone names nothing."""
        problems = Octopus.settings_problems("octopus", {"rates_ahead": True, "product_code": "P"})
        assert problems == ["octopus.product_code is set without octopus.tariff_code; set both, or neither"]
        assert Octopus.settings_problems("octopus", {"rates_ahead": True}) == []
        assert Octopus.settings_problems("octopus", {"product_code": "P", "tariff_code": "T"}) == []

    def test_no_tariff_at_all_is_said_and_nothing_is_written(self, sample_settings):
        """The account unreachable and no codes in the settings: no rates, and a reason."""
        handler = _rates_handler(sample_settings, product_code=None, tariff_code=None)
        with pytest.raises(SourceConnectionError, match="no tariff to collect the unit rates ahead for"):
            _fetch(handler)

    def test_a_tariff_that_publishes_nothing_is_said_and_nothing_is_written(self, sample_settings):
        """Recorded for IOG-SMB-VAR-24-10-29 region L: no public rates at all.
        Nothing is invented in their place."""
        empty = {"count": 0, "next": None, "previous": None, "results": []}
        with pytest.raises(NotPublishedError, match="Octopus publishes no unit rates ahead for tariff"):
            _fetch(_rates_handler(sample_settings), empty)

    def test_the_collector_logs_no_rates_once_and_writes_nothing(self, sample_settings, caplog):
        import logging
        import types

        from johomu.cli import collect_forecast

        handler = _rates_handler(sample_settings)
        empty = {"count": 0, "next": None, "previous": None, "results": []}
        with patch.object(handler, "send_forecast") as sent, patch("johomu.octopus.time.time", return_value=NOW):
            with patch.object(handler.session, "get", side_effect=_mock_get([empty, empty])):
                with caplog.at_level(logging.WARNING):
                    collect_forecast(types.SimpleNamespace(print=False), handler)
                    collect_forecast(types.SimpleNamespace(print=False), handler)
        sent.assert_not_called()
        said = [record.getMessage() for record in caplog.records if "publishes no unit rates" in record.getMessage()]
        assert len(said) == 1

    def test_the_points_go_to_their_own_measurement(self, sample_settings):
        handler = _rates_handler(sample_settings)
        sent = []
        with patch.object(
            handler,
            "send_data",
            side_effect=lambda data, timestamp: sent.append((handler.influx_header, data, timestamp)),
        ):
            handler.send_forecast([(SLOT, {"unit_rate_p_per_kwh": 41.87})])
        assert sent == [("octopus_rates,source=octopus_energy ", {"unit_rate_p_per_kwh": 41.87}, SLOT)]

    def test_lead_time_forecasts_stay_refused(self):
        from johomu.influx import forecast_field_parts

        assert forecast_field_parts(Octopus, "unit_rate_p_per_kwh_forecast_3h") is None
        assert Octopus.forecast_lead_hours_for({"forecast_hours": [3]}) == []


# The account's answers, recorded from the GraphQL API with the account number, MPAN and token
# replaced. The error is the real answer to a wrong key.
TOKEN = {"data": {"obtainKrakenToken": {"token": "eyJ-recorded-token-replaced"}}}
VIEWER = {"data": {"viewer": {"accounts": [{"number": "A-00000000"}]}}}
WRONG_KEY = {
    "errors": [
        {
            "message": "Invalid data.",
            "locations": [{"line": 1, "column": 25}],
            "path": ["obtainKrakenToken"],
            "extensions": {
                "errorType": "VALIDATION",
                "errorCode": "KT-CT-1139",
                "errorDescription": "Authentication failed.",
                "errorClass": "VALIDATION",
                "validationErrors": [{"message": "Authentication failed.", "inputPath": ["input", "apiKey"]}],
            },
        }
    ],
    "data": {"obtainKrakenToken": None},
}
MPAN = "1234567890123"


def _agreement(product, tariff, mpan=MPAN, direction="IMPORT", valid_from="2026-07-16T23:00:00+00:00", valid_to=None):
    return {
        "validFrom": valid_from,
        "validTo": valid_to,
        "meterPoint": {"mpan": mpan, "direction": direction},
        "tariff": {"productCode": product, "tariffCode": tariff},
    }


IOG = ("IOG-SMB-VAR-24-10-29", "E-1R-IOG-SMB-VAR-24-10-29-L")


def _agreements(*agreements):
    return {"data": {"account": {"electricityAgreements": list(agreements)}}}


def _account(*answers):
    """Return a stand-in for session.post answering each GraphQL request in turn, and its calls."""
    calls = []
    queue = list(answers)

    def post(url, json=None, headers=None, timeout=None):
        calls.append({"url": url, "json": json, "headers": headers, "timeout": timeout})
        answer = queue.pop(0)
        if isinstance(answer, Exception):
            raise answer
        response = MagicMock()
        response.json.return_value = answer
        return response

    return post, calls


def _handler(sample_settings, **section):
    settings = _octopus_settings(sample_settings)
    settings["octopus"].update({"api_key": "sk_live_distinctive_key_value", **section})
    with patch("johomu.influx.load_settings", return_value=settings):
        return Octopus(source="octopus")


class TestTariffDiscovery:
    """The tariff is looked up from the account with the key, and logged; settings are a fallback."""

    def test_the_account_s_tariff_is_found_and_logged(self, sample_settings, caplog):
        import logging

        handler = _handler(sample_settings)
        post, calls = _account(TOKEN, VIEWER, _agreements(_agreement(*IOG)))
        with patch.object(handler.session, "post", post), caplog.at_level(logging.INFO):
            assert handler.tariff() == IOG
        assert [call["url"] for call in calls] == ["https://api.oegb-kraken.energy/v1/graphql/"] * 3
        assert calls[0]["headers"] is None and calls[1]["headers"] == {"Authorization": "eyJ-recorded-token-replaced"}
        assert calls[2]["json"]["variables"] == {"number": "A-00000000"}
        assert all(call["timeout"] == 10 for call in calls)
        assert (
            "Octopus tariff for 'octopus', from the account: 'E-1R-IOG-SMB-VAR-24-10-29-L' of product "
            "'IOG-SMB-VAR-24-10-29'" in caplog.text
        )

    def test_it_is_looked_up_on_every_collection_and_read_for_the_rate(self, sample_settings):
        """get_data looks it up even with rates_ahead off, so the tariff is logged at start."""
        handler = _handler(sample_settings)
        post, _ = _account(TOKEN, VIEWER, _agreements(_agreement(*IOG)))
        get = MagicMock(
            side_effect=_mock_get([{"results": [{"consumption": 0.1}]}, {"results": [{"value_inc_vat": 6.6}]}])
        )
        with patch.object(handler.session, "post", post), patch.object(handler.session, "get", get):
            data = handler.get_data()
        assert data["unit_rate_p_per_kwh"] == 6.6
        assert (
            get.call_args_list[1]
            .args[0]
            .startswith(
                "https://api.oegb-kraken.energy/v1/products/IOG-SMB-VAR-24-10-29/electricity-tariffs/"
                "E-1R-IOG-SMB-VAR-24-10-29-L/standard-unit-rates/"
            )
        )

    def test_a_found_tariff_is_kept_until_the_refresh(self, sample_settings):
        handler = _handler(sample_settings)
        post, calls = _account(
            TOKEN,
            VIEWER,
            _agreements(_agreement(*IOG)),
            TOKEN,
            VIEWER,
            _agreements(_agreement("AGILE-24-10-01", "E-1R-AGILE-24-10-01-L")),
        )
        # Six hours on by both clocks: the refresh is due, and the token, which the recorded
        # answer gives no expiry for, has outlived TOKEN_FALLBACK_SECONDS, so a new one is asked for.
        now = time.time()
        with (
            patch.object(handler.session, "post", post),
            patch("johomu.octopus.time.monotonic", return_value=1000.0),
            patch("johomu.octopus.time.time", return_value=now),
        ):
            handler.tariff()
            assert handler.tariff() == IOG
        assert len(calls) == 3
        with (
            patch.object(handler.session, "post", post),
            patch("johomu.octopus.time.monotonic", return_value=1000.0 + 6 * 3600),
            patch("johomu.octopus.time.time", return_value=now + 6 * 3600),
        ):
            assert handler.tariff() == ("AGILE-24-10-01", "E-1R-AGILE-24-10-01-L"), "a switch of tariff is seen"

    def test_settings_naming_another_tariff_are_warned_about_and_the_account_s_used(self, sample_settings, caplog):
        import logging

        handler = _handler(sample_settings, product_code="AGILE-24-10-01", tariff_code="E-1R-AGILE-24-10-01-L")
        post, _ = _account(TOKEN, VIEWER, _agreements(_agreement(*IOG)))
        with patch.object(handler.session, "post", post), caplog.at_level(logging.WARNING):
            assert handler.tariff() == IOG
        assert "name tariff 'E-1R-AGILE-24-10-01-L' of product 'AGILE-24-10-01', but the account's is" in caplog.text

    def test_a_failed_lookup_falls_back_to_the_settings_warns_once_and_tries_again(self, sample_settings, caplog):
        import logging

        handler = _handler(sample_settings, product_code="AGILE-24-10-01", tariff_code="E-1R-AGILE-24-10-01-C")
        post, calls = _account(WRONG_KEY, WRONG_KEY)
        with patch.object(handler.session, "post", post), caplog.at_level(logging.WARNING):
            assert handler.tariff() == ("AGILE-24-10-01", "E-1R-AGILE-24-10-01-C")
            assert handler.tariff() == ("AGILE-24-10-01", "E-1R-AGILE-24-10-01-C")
        assert len(calls) == 2, "a failure is not kept: the next collection asks again"
        warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
        assert len(warnings) == 1
        assert (
            "Could not look up the Octopus tariff for 'octopus' from the account: getting a token from the account "
            "key failed: Octopus answered ['KT-CT-1139: Invalid data. (Authentication failed.)']; using tariff "
            "'E-1R-AGILE-24-10-01-C' from the settings" in warnings[0]
        )

    def test_the_key_never_reaches_a_message(self, sample_settings, caplog):
        import logging

        handler = _handler(sample_settings)
        post, _ = _account(WRONG_KEY)
        with patch.object(handler.session, "post", post), caplog.at_level(logging.DEBUG):
            handler.tariff()
        assert "sk_live_distinctive_key_value" not in caplog.text

    def test_with_no_fallback_the_warning_says_no_rate_is_collected(self, sample_settings, caplog):
        import logging

        handler = _handler(sample_settings)
        post, _ = _account(requests.exceptions.ConnectionError("Name or service not known"))
        with patch.object(handler.session, "post", post), caplog.at_level(logging.WARNING):
            assert handler.tariff() is None
        assert "getting a token from the account key failed: Name or service not known" in caplog.text
        assert "the settings name no tariff, so no unit rate is collected" in caplog.text

    @pytest.mark.parametrize(
        "agreements, said",
        [
            ([], "has 0 active import tariffs for the configured MPAN"),
            ([_agreement(*IOG, mpan="9999999999999")], "has 0 active import tariffs"),
            ([_agreement(*IOG, direction="EXPORT")], "has 0 active import tariffs"),
            ([_agreement(*IOG, valid_from="2027-01-01T00:00:00+00:00")], "has 0 active import tariffs"),
            (
                [_agreement(*IOG), _agreement("AGILE-24-10-01", "E-1R-AGILE-24-10-01-L")],
                "has 2 active import tariffs for the configured MPAN, not one: 'E-1R-AGILE-24-10-01-L', 'E-1R-IOG",
            ),
        ],
    )
    def test_only_one_import_tariff_in_force_now_for_the_mpan_is_taken(self, sample_settings, caplog, agreements, said):
        import logging

        handler = _handler(sample_settings)
        post, _ = _account(TOKEN, VIEWER, _agreements(*agreements))
        with patch.object(handler.session, "post", post), caplog.at_level(logging.WARNING):
            assert handler.tariff() is None
        assert said in caplog.text

    def test_an_answer_that_is_not_json_is_a_failed_lookup(self, sample_settings, caplog):
        import logging

        handler = _handler(sample_settings)
        response = MagicMock()
        response.json.side_effect = ValueError("Expecting value: line 1 column 1 (char 0)")
        with patch.object(handler.session, "post", return_value=response), caplog.at_level(logging.WARNING):
            assert handler.tariff() is None
        assert "getting a token from the account key failed: Expecting value" in caplog.text


def test_a_tariff_with_no_current_rate_is_warned_about_once(sample_settings, caplog):
    """Recorded: IOG-SMB-VAR-24-10-29 region L publishes no rates at all."""
    import logging

    handler = _handler(sample_settings)
    post, _ = _account(TOKEN, VIEWER, _agreements(_agreement(*IOG)))
    reading = {"results": [{"consumption": 0.1}]}
    empty = {"count": 0, "next": None, "previous": None, "results": []}
    get = MagicMock(side_effect=_mock_get([reading, empty, reading, empty]))
    with patch.object(handler.session, "post", post), patch.object(handler.session, "get", get):
        with caplog.at_level(logging.WARNING):
            first = handler.get_data()
            second = handler.get_data()
    assert "unit_rate_p_per_kwh" not in first and "unit_rate_p_per_kwh" not in second
    said = [r.getMessage() for r in caplog.records if "publishes no current unit rate" in r.getMessage()]
    assert said == [
        "Octopus publishes no current unit rate for tariff 'E-1R-IOG-SMB-VAR-24-10-29-L' of product "
        "'IOG-SMB-VAR-24-10-29', so 'octopus' collects none"
    ]


def test_a_rebuilt_handler_remembers_what_was_said(sample_settings, caplog):
    """A worker builds a new handler after every failed collection; the daily line stays daily."""
    import logging

    reading = {"results": [{"consumption": 0.1}]}
    empty = {"count": 0, "next": None, "previous": None, "results": []}
    with caplog.at_level(logging.WARNING):
        for _ in range(2):
            handler = _handler(sample_settings)
            post, _ = _account(TOKEN, VIEWER, _agreements(_agreement(*IOG)))
            get = MagicMock(side_effect=_mock_get([reading, empty]))
            with patch.object(handler.session, "post", post), patch.object(handler.session, "get", get):
                handler.get_data()
    said = [r.getMessage() for r in caplog.records if "publishes no current unit rate" in r.getMessage()]
    assert len(said) == 1


def test_a_tariff_with_no_current_rate_is_said_again_daily_not_hourly(sample_settings, caplog):
    """A standing state of the tariff, said often enough that its ending is noticed."""
    import logging

    from johomu.general import RepeatingProblem

    handler = _handler(sample_settings)
    now = [0.0]
    handler._tariff_problems = RepeatingProblem(clock=lambda: now[0])
    post, _ = _account(TOKEN, VIEWER, _agreements(_agreement(*IOG)))
    reading = {"results": [{"consumption": 0.1}]}
    empty = {"count": 0, "next": None, "previous": None, "results": []}
    get = MagicMock(side_effect=_mock_get([reading, empty] * 3))
    with patch.object(handler.session, "post", post), patch.object(handler.session, "get", get):
        with caplog.at_level(logging.WARNING):
            handler.get_data()
            now[0] += 2 * 3600
            handler.get_data()
            now[0] += 23 * 3600
            handler.get_data()
    said = [r.getMessage() for r in caplog.records if "publishes no current unit rate" in r.getMessage()]
    assert len(said) == 2 and said[1].endswith("(still, after 2 more)")


class TestAFailedRefresh:
    """A tariff found from the account outlives a failed refresh: the settings may be stale, and
    their prices written over the account's would be wrong data rather than missing data."""

    def _found_then_failed(self, handler):
        post, calls = _account(
            TOKEN, VIEWER, _agreements(_agreement(*IOG)), requests.exceptions.ConnectionError("refresh refused")
        )
        with patch.object(handler.session, "post", post):
            with patch("johomu.octopus.time.monotonic", return_value=1000.0):
                first = handler.tariff()
            with patch("johomu.octopus.time.monotonic", return_value=1000.0 + 6 * 3600):
                second = handler.tariff()
        return first, second, calls

    def test_keeps_the_account_s_tariff_over_stale_settings(self, sample_settings, caplog):
        import logging

        handler = _handler(sample_settings, product_code="AGILE-24-10-01", tariff_code="E-1R-AGILE-24-10-01-L")
        with caplog.at_level(logging.INFO):
            first, second, calls = self._found_then_failed(handler)
        assert first == second == IOG
        assert len(calls) == 4, "the refresh was attempted"
        assert "still using tariff 'E-1R-IOG-SMB-VAR-24-10-29-L' found from it earlier" in caplog.text
        assert "from the settings" not in caplog.text

    def test_keeps_the_account_s_tariff_with_no_settings(self, sample_settings):
        first, second, _ = self._found_then_failed(_handler(sample_settings))
        assert first == second == IOG

    def test_and_asks_again_at_the_next_collection(self, sample_settings):
        handler = _handler(sample_settings)
        self._found_then_failed(handler)
        post, calls = _account(TOKEN, VIEWER, _agreements(_agreement("AGILE-24-10-01", "E-1R-AGILE-24-10-01-L")))
        with (
            patch.object(handler.session, "post", post),
            patch("johomu.octopus.time.monotonic", return_value=1000.0 + 6 * 3600 + 1800),
        ):
            assert handler.tariff() == ("AGILE-24-10-01", "E-1R-AGILE-24-10-01-L")
        assert len(calls) == 3


def test_a_failed_rate_request_costs_the_rate_not_the_consumption(sample_settings, caplog):
    """The rate is optional and the consumption is not: a failed rate request costs the rate alone,
    said once while it lasts."""
    import logging

    handler = _handler(sample_settings)
    post, _ = _account(TOKEN, VIEWER, _agreements(_agreement(*IOG)))
    reading = MagicMock()
    reading.json.return_value = {"results": [{"consumption": 0.1}]}
    refused = MagicMock()
    refused.raise_for_status.side_effect = requests.exceptions.HTTPError("500 Server Error: Internal Server Error")
    get = MagicMock(side_effect=[reading, refused, reading, refused])
    with patch.object(handler.session, "post", post), patch.object(handler.session, "get", get):
        with caplog.at_level(logging.WARNING):
            first = handler.get_data()
            second = handler.get_data()
    assert first == second == {"consumption_kwh": 0.1}
    said = [r.getMessage() for r in caplog.records if "Could not fetch the current unit rate" in r.getMessage()]
    assert said == [
        "Could not fetch the current unit rate for tariff 'E-1R-IOG-SMB-VAR-24-10-29-L' of product "
        "'IOG-SMB-VAR-24-10-29', so 'octopus' collects none: 500 Server Error: Internal Server Error"
    ]


# Smart-charging dispatches, from the answers a logger recorded every 5 minutes from 25 to 30
# November 2026 on a real account (1,428 polls, two charging nights), with the device ID
# replaced. Every energy arrived as a string, the GraphQL Decimal's serialisation, and negative:
# import, on the plan as on the completed dispatches. A plan's dispatch started on a half-hour,
# and one longer than a half-hour carried -3.889 kWh per half-hour (-15.556 over two hours).
# The shapes agree with the schema's introspection. The errors are the recorded answers, which
# every one cleared by the next poll.
DEVICE = "00000000-0000-4000-8000-000000000001"
DEVICES = {"data": {"devices": [{"id": DEVICE}]}}
NIGHT = int(datetime(2026, 11, 27, 22, 10, tzinfo=UTC).timestamp())
HALF = int(datetime(2026, 11, 27, 22, 0, tzinfo=UTC).timestamp())


def _at(hour, minute=0, day=27):
    return int(datetime(2026, 11, day, hour, minute, tzinfo=UTC).timestamp())


def _planned(*dispatches):
    return {"data": {"flexPlannedDispatches": list(dispatches)}}


def _dispatch(start, end, energy: "str | float | None" = "-3.889", kind="SMART"):
    return {"start": start, "end": end, "type": kind, "energyAddedKwh": energy}


def _completed(*dispatches):
    return {"data": {"completedDispatches": list(dispatches)}}


PLANNED_ERROR = {
    "errors": [
        {
            "message": "Unable to fetch planned dispatches.",
            "locations": [{"line": 1, "column": 19}],
            "path": ["flexPlannedDispatches"],
            "extensions": {
                "errorType": "APPLICATION",
                "errorCode": "KT-CT-4340",
                "errorDescription": "Unable to fetch planned dispatches.",
            },
        }
    ],
    "data": {"flexPlannedDispatches": None},
}

# The code, message and description as logged from a live answer; the rest of its shape follows
# PLANNED_ERROR, the refusal recorded whole.
COMPLETED_ERROR = {
    "errors": [
        {
            "message": "Unable to fetch completed dispatches.",
            "locations": [{"line": 1, "column": 19}],
            "path": ["completedDispatches"],
            "extensions": {
                "errorType": "APPLICATION",
                "errorCode": "KT-CT-4341",
                "errorDescription": "Unable to fetch completed dispatches.",
            },
        }
    ],
    "data": {"completedDispatches": None},
}


def _kraken(planned, completed, token=None):
    """Return a stand-in for session.post answering by query, and its calls.

    ``planned`` and ``completed`` are the answers to successive plan and completed requests.
    """
    calls = []
    plans, done = list(planned), list(completed)

    def post(url, json=None, headers=None, timeout=None):
        calls.append({"url": url, "json": json, "headers": headers, "timeout": timeout})
        assert json is not None, "every Kraken request is a GraphQL body"
        query = json["query"]
        if "obtainKrakenToken" in query:
            answer = token or TOKEN
        elif "viewer" in query:
            answer = VIEWER
        elif "electricityAgreements" in query:
            answer = _agreements(_agreement(*IOG))
        elif "devices" in query:
            answer = DEVICES
        elif "flexPlannedDispatches" in query:
            answer = plans.pop(0)
        else:
            answer = done.pop(0)
        if isinstance(answer, Exception):
            raise answer
        response = MagicMock()
        response.json.return_value = answer
        return response

    return post, calls


def _dispatch_handler(sample_settings, **section):
    return _handler(sample_settings, charging_slots=True, **section)


def _collect(handler, post, now=NIGHT):
    with patch.object(handler.session, "post", post), patch("johomu.octopus.time.time", return_value=now):
        return handler.get_side_points()


def _measurement(points, name):
    return [(header, stamp, fields) for header, stamp, fields in points if header.split(",", 1)[0] == name]


def _current(points):
    return {stamp: fields for _, stamp, fields in _measurement(points, "octopus_planned_dispatches")}


class TestDispatchesOff:
    def test_nothing_is_asked_or_written(self, sample_settings):
        handler = _handler(sample_settings)
        post, calls = _kraken([], [])
        assert _collect(handler, post) == []
        assert calls == []

    def test_a_quoted_true_leaves_it_off(self, sample_settings):
        handler = _handler(sample_settings, charging_slots="true")
        post, calls = _kraken([], [])
        assert _collect(handler, post) == []
        assert calls == []


class TestThePlan:
    def test_every_half_hour_to_the_horizon_is_written_with_0_where_none_is_planned(self, sample_settings):
        handler = _dispatch_handler(sample_settings)
        post, _ = _kraken(
            [_planned(_dispatch("2026-11-27T23:30:00+00:00", "2026-11-28T00:30:00+00:00", "-7.778"))], [_completed()]
        )
        current = _current(_collect(handler, post))
        assert min(current) == HALF, "from the half-hour collected in"
        assert max(current) == HALF + 24 * 3600, "to the horizon"
        assert len(current) == 49
        assert current[_at(23, 30)] == {"energy_added_kwh": -3.889, "dispatches": 1}
        assert current[_at(0, 0, day=28)] == {"energy_added_kwh": -3.889, "dispatches": 1}
        assert current[_at(23, 0)] == {"energy_added_kwh": 0.0, "dispatches": 0}

    def test_a_recorded_two_hour_dispatch_is_minus_3_889_in_each_half_hour(self, sample_settings):
        handler = _dispatch_handler(sample_settings)
        post, _ = _kraken(
            [_planned(_dispatch("2026-11-28T03:30:00+00:00", "2026-11-28T05:30:00+00:00", "-15.556"))], [_completed()]
        )
        current = _current(_collect(handler, post))
        assert [current[_at(hour, minute, day=28)] for hour, minute in ((3, 30), (4, 0), (4, 30), (5, 0))] == [
            {"energy_added_kwh": -3.889, "dispatches": 1}
        ] * 4
        assert current[_at(5, 30, day=28)] == {"energy_added_kwh": 0.0, "dispatches": 0}

    def test_a_dispatch_part_of_a_half_hour_counts_the_whole_half_hour(self, sample_settings):
        """Never seen in a recorded plan, which always started on a half-hour; split equally all the same."""
        handler = _dispatch_handler(sample_settings)
        post, _ = _kraken(
            [_planned(_dispatch("2026-11-28T01:15:00+00:00", "2026-11-28T02:00:00+00:00", -7.778))], [_completed()]
        )
        current = _current(_collect(handler, post))
        assert current[_at(1, 0, day=28)] == {"energy_added_kwh": -3.889, "dispatches": 1}
        assert current[_at(1, 30, day=28)] == {"energy_added_kwh": -3.889, "dispatches": 1}

    def test_each_revision_is_written_once_under_its_own_issued_tag(self, sample_settings):
        handler = _dispatch_handler(sample_settings)
        first = _planned(_dispatch("2026-11-27T23:30:00+00:00", "2026-11-28T00:00:00+00:00"))
        moved = _planned(_dispatch("2026-11-28T01:00:00+00:00", "2026-11-28T01:30:00+00:00"))
        post, _ = _kraken([first, first, moved], [_completed()] * 3)
        one = _measurement(_collect(handler, post, NIGHT), "octopus_planned_dispatch_revisions")
        same = _measurement(_collect(handler, post, NIGHT + 300), "octopus_planned_dispatch_revisions")
        two = _measurement(_collect(handler, post, NIGHT + 600), "octopus_planned_dispatch_revisions")
        header = (
            f"octopus_planned_dispatch_revisions,source=octopus_energy,device={DEVICE},issued=2026-11-27T22:10:00Z "
        )
        assert one == [
            (header, NIGHT, {"slots": 1, "issued_at": NIGHT}),
            (header, _at(23, 30), {"type": "SMART", "issued_at": NIGHT, "energy_added_kwh": -3.889}),
        ]
        assert same == [], "an unchanged plan is not written again"
        assert {h for h, _, _ in two} == {header.replace("22:10:00Z", "22:20:00Z")}, "a revision gets its own series"
        assert [stamp for _, stamp, _ in two] == [NIGHT + 600, _at(1, 0, day=28)]

    def test_a_revision_that_drops_a_dispatch_overwrites_it_with_0(self, sample_settings):
        handler = _dispatch_handler(sample_settings)
        first = _planned(_dispatch("2026-11-27T23:30:00+00:00", "2026-11-28T00:00:00+00:00"))
        post, _ = _kraken([first, _planned()], [_completed()] * 2)
        _collect(handler, post, NIGHT)
        points = _collect(handler, post, NIGHT + 300)
        assert _current(points)[_at(23, 30)] == {"energy_added_kwh": 0.0, "dispatches": 0}
        revisions = _measurement(points, "octopus_planned_dispatch_revisions")
        assert [fields for _, _, fields in revisions] == [{"slots": 0, "issued_at": NIGHT + 300}], (
            "an empty plan is a revision"
        )

    def test_a_plan_past_the_horizon_is_written_to_its_end_and_overwritten_there_later(self, sample_settings):
        handler = _dispatch_handler(sample_settings)
        far = _planned(_dispatch("2026-11-28T23:00:00+00:00", "2026-11-28T23:30:00+00:00"))
        post, _ = _kraken([far, _planned()], [_completed()] * 2)
        assert max(_current(_collect(handler, post, NIGHT))) == _at(23, 0, day=28)
        later = _current(_collect(handler, post, NIGHT + 300))
        assert later[_at(23, 0, day=28)] == {"energy_added_kwh": 0.0, "dispatches": 0}

    def test_an_energy_given_as_a_number_is_taken_too(self, sample_settings):
        handler = _dispatch_handler(sample_settings)
        post, _ = _kraken(
            [_planned(_dispatch("2026-11-27T23:30:00+00:00", "2026-11-28T00:00:00+00:00", -3.889))], [_completed()]
        )
        assert _current(_collect(handler, post))[_at(23, 30)]["energy_added_kwh"] == -3.889

    def test_a_dispatch_with_no_energy_still_counts(self, sample_settings):
        handler = _dispatch_handler(sample_settings)
        post, _ = _kraken(
            [_planned(_dispatch("2026-11-27T23:30:00+00:00", "2026-11-28T00:00:00+00:00", None))], [_completed()]
        )
        points = _collect(handler, post)
        assert _current(points)[_at(23, 30)] == {"energy_added_kwh": 0.0, "dispatches": 1}
        revision = _measurement(points, "octopus_planned_dispatch_revisions")[1]
        assert revision[2] == {"type": "SMART", "issued_at": NIGHT}

    def test_the_token_is_kept_between_collections(self, sample_settings):
        handler = _dispatch_handler(sample_settings)
        expiring = {
            "data": {"obtainKrakenToken": {"token": "eyJ-recorded-token-replaced", "payload": {"exp": NIGHT + 3600}}}
        }
        post, calls = _kraken([_planned()] * 2, [_completed()] * 2, token=expiring)
        _collect(handler, post, NIGHT)
        _collect(handler, post, NIGHT + 1800)
        assert sum("obtainKrakenToken" in call["json"]["query"] for call in calls) == 1
        # Inside TOKEN_MARGIN_SECONDS of its exp, so a new one is asked for, and kept.
        renewed = {"data": {"obtainKrakenToken": {"token": "eyJ-renewed", "payload": {"exp": NIGHT + 7200}}}}
        post, calls = _kraken([_planned()], [_completed()], token=renewed)
        _collect(handler, post, NIGHT + 3600 - 299)
        assert sum("obtainKrakenToken" in call["json"]["query"] for call in calls) == 1


class TestCompletedDispatches:
    def test_each_is_written_at_its_start_with_the_latest_delta_seen(self, sample_settings):
        handler = _dispatch_handler(sample_settings)
        one = {"start": "2026-11-28T04:30:00+00:00", "end": "2026-11-28T05:00:00+00:00", "delta": "-0.26"}
        revised = {**one, "delta": "-1.75"}
        post, _ = _kraken([_planned()] * 2, [_completed(one), _completed(revised)])
        first = _measurement(_collect(handler, post), "octopus_completed_dispatches")
        later = _measurement(_collect(handler, post, NIGHT + 7 * 3600), "octopus_completed_dispatches")
        header = "octopus_completed_dispatches,source=octopus_energy "
        assert first == [(header, _at(4, 30, day=28), {"duration_s": 1800, "delta_kwh": -0.26})]
        assert later == [(header, _at(4, 30, day=28), {"duration_s": 1800, "delta_kwh": -1.75})], (
            "same point, so it replaces"
        )


class TestAFailedPoll:
    def test_a_failed_plan_keeps_the_completed_dispatches_and_is_said_once(self, sample_settings, caplog):
        import logging

        handler = _dispatch_handler(sample_settings)
        done = {"start": "2026-11-28T04:30:00+00:00", "end": "2026-11-28T05:00:00+00:00", "delta": "-1.75"}
        post, _ = _kraken([PLANNED_ERROR] * 8 + [_planned()], [_completed(done)] * 3)
        with caplog.at_level(logging.INFO):
            first = _collect(handler, post, NIGHT)
            _collect(handler, post, NIGHT + 300)
            recovered = _collect(handler, post, NIGHT + 600)
        assert [h.split(",")[0] for h, _, _ in first] == ["octopus_completed_dispatches"]
        said = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
        assert said == [
            f"Could not collect the planned dispatches for 'octopus': reading the planned dispatches of device "
            f"{DEVICE!r} failed: Octopus answered ['KT-CT-4340: Unable to fetch planned dispatches. "
            "(Unable to fetch planned dispatches.)'] (4 attempt(s))"
        ]
        assert "Collecting the planned dispatches for 'octopus' again (after 2 failure(s))" in caplog.text
        assert _current(recovered), "and the plan is written again once it answers"

    def test_a_failed_plan_writes_no_revision_and_the_next_answer_is_one(self, sample_settings):
        handler = _dispatch_handler(sample_settings)
        plan = _planned(_dispatch("2026-11-27T23:30:00+00:00", "2026-11-28T00:00:00+00:00"))
        post, _ = _kraken([plan] + [PLANNED_ERROR] * 4 + [plan], [_completed()] * 3)
        _collect(handler, post, NIGHT)
        assert _collect(handler, post, NIGHT + 300) == []
        assert _measurement(_collect(handler, post, NIGHT + 600), "octopus_planned_dispatch_revisions") == []

    def test_a_refused_token_is_not_used_again(self, sample_settings):
        handler = _dispatch_handler(sample_settings)
        refused = {"errors": [{"message": "Invalid data.", "extensions": {"errorCode": "KT-CT-1139"}}]}
        post, calls = _kraken([refused, _planned()], [_completed()])
        _collect(handler, post, NIGHT)
        assert sum("obtainKrakenToken" in call["json"]["query"] for call in calls) == 2

    def test_a_token_is_kept_when_octopus_could_not_fetch_the_plan(self, sample_settings):
        handler = _dispatch_handler(sample_settings)
        post, calls = _kraken([PLANNED_ERROR, _planned()], [_completed()])
        _collect(handler, post, NIGHT)
        assert sum("obtainKrakenToken" in call["json"]["query"] for call in calls) == 1

    def test_one_refusal_is_retried_within_the_cycle_and_not_warned_about(self, sample_settings, caplog, pauses):
        import logging

        handler = _dispatch_handler(sample_settings)
        plan = _planned(_dispatch("2026-11-27T23:30:00+00:00", "2026-11-28T00:00:00+00:00"))
        post, _ = _kraken([PLANNED_ERROR, plan], [_completed()])
        with caplog.at_level(logging.DEBUG):
            points = _collect(handler, post)
        assert _current(points), "the plan is written in the cycle that was refused"
        assert pauses == [5]
        assert not [r for r in caplog.records if r.levelno >= logging.INFO and "dispatches" in r.getMessage()]
        assert "trying again in 5 seconds" in caplog.text

    def test_refusals_are_retried_with_a_growing_pause(self, sample_settings, pauses):
        handler = _dispatch_handler(sample_settings)
        post, calls = _kraken([PLANNED_ERROR] * 2 + [_planned()], [_completed()])
        _collect(handler, post)
        assert pauses == [5, 10]
        assert sum("flexPlannedDispatches" in call["json"]["query"] for call in calls) == 3

    def test_refusals_stop_after_three_retries(self, sample_settings, pauses):
        handler = _dispatch_handler(sample_settings)
        post, calls = _kraken([PLANNED_ERROR] * 4, [_completed()])
        _collect(handler, post)
        assert pauses == [5, 10, 20]
        assert sum("flexPlannedDispatches" in call["json"]["query"] for call in calls) == 4

    def test_a_completed_refusal_is_retried_and_keeps_the_token(self, sample_settings, pauses):
        handler = _dispatch_handler(sample_settings)
        post, calls = _kraken([_planned()], [COMPLETED_ERROR, COMPLETED_ERROR, _completed()])
        _collect(handler, post)
        assert pauses == [5, 10]
        assert sum("obtainKrakenToken" in call["json"]["query"] for call in calls) == 1

    def test_a_refusal_mixed_with_another_error_is_not_octopus_s_own(self, sample_settings, pauses):
        handler = _dispatch_handler(sample_settings)
        refused = {"message": "Invalid data.", "extensions": {"errorCode": "KT-CT-1139"}}
        mixed = {"errors": PLANNED_ERROR["errors"] + [refused], "data": {"flexPlannedDispatches": None}}
        post, calls = _kraken([mixed, mixed], [_completed()])
        _collect(handler, post)
        assert pauses == [5], "retried once, as any other failure"
        # A token for each plan attempt, both dropped, and a third for the completed dispatches.
        assert sum("obtainKrakenToken" in call["json"]["query"] for call in calls) == 3, "and the token dropped"

    def test_each_attempt_writes_the_plan_from_its_own_time(self, sample_settings, monkeypatch):
        handler = _dispatch_handler(sample_settings)
        post, _ = _kraken([PLANNED_ERROR, _planned()], [_completed()])
        boundary = NIGHT // 1800 * 1800 + 1800
        clock = [boundary - 10]
        # The retry's pause carries the clock over the half-hour boundary.
        monkeypatch.setattr("johomu.octopus._pause", lambda seconds: clock.__setitem__(0, boundary + 25))
        with (
            patch.object(handler.session, "post", post),
            patch("johomu.octopus.time.time", side_effect=lambda: clock[0]),
        ):
            points = handler.get_side_points()
        assert min(_current(points)) == boundary

    def test_a_timeout_is_retried_only_once(self, sample_settings, caplog, pauses):
        import logging

        handler = _dispatch_handler(sample_settings)
        slow = requests.exceptions.ReadTimeout("slow")
        post, calls = _kraken([_planned()], [slow, slow])
        with caplog.at_level(logging.WARNING):
            _collect(handler, post)
        assert pauses == [5]
        assert sum("completedDispatches" in call["json"]["query"] for call in calls) == 2
        assert "(2 attempt(s))" in caplog.text

    def test_a_completed_read_is_retried_too(self, sample_settings, caplog):
        import logging

        handler = _dispatch_handler(sample_settings)
        done = {"start": "2026-11-28T04:30:00+00:00", "end": "2026-11-28T05:00:00+00:00", "delta": "-1.75"}
        post, _ = _kraken([_planned()], [requests.exceptions.ReadTimeout("slow"), _completed(done)])
        with caplog.at_level(logging.WARNING):
            points = _collect(handler, post)
        assert _measurement(points, "octopus_completed_dispatches")
        assert "completed dispatches" not in caplog.text

    def test_a_rebuilt_handler_does_not_repeat_a_dispatch_warning(self, sample_settings, caplog):
        import logging

        with caplog.at_level(logging.WARNING):
            for _ in range(2):
                post, _ = _kraken([PLANNED_ERROR] * 4, [_completed()])
                _collect(_dispatch_handler(sample_settings), post)
        assert len([r for r in caplog.records if "planned dispatches" in r.getMessage()]) == 1

    def test_an_unreadable_energy_is_refused_naming_the_dispatch(self, sample_settings, caplog):
        import logging

        handler = _dispatch_handler(sample_settings)
        post, _ = _kraken(
            [_planned(_dispatch("2026-11-27T23:30:00+00:00", "2026-11-28T00:00:00+00:00", "lots"))] * 2, [_completed()]
        )
        with caplog.at_level(logging.WARNING):
            assert _collect(handler, post) == []
        assert "whose energy is not a number" in caplog.text and "'lots'" in caplog.text

    def test_a_dispatch_ending_before_it_starts_is_refused(self, sample_settings, caplog):
        import logging

        handler = _dispatch_handler(sample_settings)
        backwards = {"start": "2026-11-28T05:00:00+00:00", "end": "2026-11-28T04:30:00+00:00", "delta": "-1"}
        post, _ = _kraken([_planned()], [_completed(backwards)] * 2)
        with caplog.at_level(logging.WARNING):
            points = _collect(handler, post)
        assert _measurement(points, "octopus_completed_dispatches") == []
        assert "without a start before its end" in caplog.text

    def test_no_account_is_said_rather_than_guessed(self, sample_settings, caplog):
        import logging

        handler = _dispatch_handler(sample_settings)
        two = {"data": {"viewer": {"accounts": [{"number": "A-00000000"}, {"number": "A-11111111"}]}}}
        post, calls = _account(TOKEN, two, _agreements(), _agreements())
        with caplog.at_level(logging.WARNING), patch.object(handler.session, "post", post):
            assert handler.get_side_points() == []
        assert len(calls) == 4, "one lookup for both parts, not one each"
        said = [r.getMessage() for r in caplog.records if "dispatches for" in r.getMessage()]
        assert said == [
            "Could not collect the dispatches for 'octopus': the account to read dispatches from is not known: "
            "looking up the accounts failed, or found none or several holding the configured MPAN"
        ]


class TestTheAccount:
    """The dispatches are read from the account holding the MPAN, found once and kept."""

    TWO = {"data": {"viewer": {"accounts": [{"number": "A-00000000"}, {"number": "A-11111111"}]}}}

    def _router(self, agreements):
        """Answer by query: the agreements by account number, everything else as _kraken does."""
        calls = []

        def post(url, json=None, headers=None, timeout=None):
            calls.append(json)
            assert json is not None, "every Kraken request is a GraphQL body"
            query = json["query"]
            if "obtainKrakenToken" in query:
                answer = TOKEN
            elif "viewer" in query:
                answer = self.TWO
            elif "electricityAgreements" in query:
                answer = agreements[json["variables"]["number"]]
            elif "devices" in query:
                answer = DEVICES
            elif "flexPlannedDispatches" in query:
                answer = _planned()
            else:
                answer = _completed()
            response = MagicMock()
            response.json.return_value = answer
            return response

        return post, calls

    def _sent_to(self, calls):
        return {call["variables"].get("a") for call in calls if "a" in call["variables"]}

    def test_of_several_accounts_the_one_holding_the_mpan_is_read(self, sample_settings):
        handler = _dispatch_handler(sample_settings)
        post, calls = self._router(
            {
                "A-00000000": _agreements(_agreement(*IOG, mpan="9999999999999")),
                "A-11111111": _agreements(_agreement(*IOG)),
            }
        )
        _collect(handler, post)
        assert self._sent_to(calls) == {"A-11111111"}, "both the devices and the completed dispatches"

    def test_a_tariff_that_cannot_be_settled_does_not_cost_the_dispatches(self, sample_settings):
        handler = _dispatch_handler(sample_settings)
        both = _agreements(_agreement(*IOG), _agreement("AGILE-24-10-01", "E-1R-AGILE-24-10-01-L"))
        post, calls = self._router({"A-00000000": _agreements(), "A-11111111": both})
        points = _collect(handler, post)
        assert _current(points), "the plan is written"
        assert self._sent_to(calls) == {"A-11111111"}

    def test_once_found_the_account_is_not_looked_up_again_while_the_tariff_fails(self, sample_settings):
        handler = _dispatch_handler(sample_settings)
        both = _agreements(_agreement(*IOG), _agreement("AGILE-24-10-01", "E-1R-AGILE-24-10-01-L"))
        post, calls = self._router({"A-00000000": _agreements(), "A-11111111": both})
        _collect(handler, post, NIGHT)
        _collect(handler, post, NIGHT + 300)
        assert sum("viewer" in call["query"] for call in calls) == 1

    def test_the_key_and_the_token_never_reach_a_message(self, sample_settings, caplog):
        import logging

        handler = _dispatch_handler(sample_settings)
        post, _ = _kraken([PLANNED_ERROR] * 4, [requests.exceptions.ConnectionError("refused")] * 2)
        with caplog.at_level(logging.DEBUG):
            _collect(handler, post)
        assert "sk_live_distinctive_key_value" not in caplog.text
        assert "eyJ-recorded-token-replaced" not in caplog.text
