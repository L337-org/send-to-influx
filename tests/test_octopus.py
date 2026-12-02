"""Unit tests for toinflux.octopus (Octopus)."""

from unittest.mock import MagicMock, patch
import pytest
import requests
from toinflux.octopus import Octopus
from toinflux.exceptions import SourceConnectionError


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


class TestOctopus:
    """Tests for Octopus class."""

    def test_get_data_returns_consumption_and_sets_influx_header(self, sample_settings):
        """get_data returns consumption_kwh from latest reading and sets influx_header."""
        settings = _octopus_settings(sample_settings)
        consumption_response = {"results": [{"consumption": 0.123}]}
        with patch("toinflux.influx.load_settings") as mock_load_settings:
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
        with patch("toinflux.influx.load_settings") as mock_load_settings:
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
        with patch("toinflux.influx.load_settings") as mock_load_settings:
            mock_load_settings.return_value = settings
            handler = Octopus(source="octopus")
            with patch.object(handler.session, "get", side_effect=_mock_get([consumption_response])):
                handler.get_data()
                assert handler.timestamp is None

    def test_get_data_resets_timestamp_when_no_consumption_results(self, sample_settings):
        """get_data resets self.timestamp to None on a cycle with no consumption results."""
        settings = _octopus_settings(sample_settings)
        with patch("toinflux.influx.load_settings") as mock_load_settings:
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
        with patch("toinflux.influx.load_settings") as mock_load_settings:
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
        with patch("toinflux.influx.load_settings") as mock_load_settings:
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
        with patch("toinflux.influx.load_settings") as mock_load_settings:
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
        with patch("toinflux.influx.load_settings") as mock_load_settings:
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
        with patch("toinflux.influx.load_settings") as mock_load_settings:
            mock_load_settings.return_value = settings
            handler = Octopus(source="octopus")
            with patch.object(handler.session, "get", side_effect=_mock_get([consumption_response])):
                result = handler.get_data()
                assert "unit_rate_p_per_kwh" not in result

    def test_get_data_handles_empty_consumption_results(self, sample_settings):
        """get_data returns empty dict when API returns no consumption results."""
        settings = _octopus_settings(sample_settings)
        with patch("toinflux.influx.load_settings") as mock_load_settings:
            mock_load_settings.return_value = settings
            handler = Octopus(source="octopus")
            with patch.object(handler.session, "get", side_effect=_mock_get([{"results": []}])):
                result = handler.get_data()
                assert result == {}

    def test_get_data_raises_source_connection_error_on_request_exception(self, sample_settings):
        """get_data raises SourceConnectionError when the HTTP request fails."""
        settings = _octopus_settings(sample_settings)
        with patch("toinflux.influx.load_settings") as mock_load_settings:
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
        with patch("toinflux.influx.load_settings") as mock_load_settings:
            mock_load_settings.return_value = settings
            handler = Octopus(source="octopus")
            with patch.object(handler.session, "get", side_effect=_mock_get([consumption_response])) as mock_get:
                handler.get_data()
                auth_used = mock_get.call_args[1]["auth"]
                assert auth_used == ("test_api_key", "")


# Recorded from the live API on 2 December 2026, region C. Agile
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
    with patch("toinflux.influx.load_settings", return_value=settings):
        return Octopus(source="octopus")


def _fetch(handler, *answers):
    get = MagicMock(side_effect=_mock_get(list(answers)))
    with patch.object(handler.session, "get", get), patch("toinflux.octopus.time.time", return_value=NOW):
        return handler.get_forecast(), get


class TestRatesAhead:
    """The tariff's published unit rates ahead, as a series a plan can read."""

    def test_the_constants_are_the_moment_they_name(self):
        from datetime import datetime, timezone

        assert datetime.fromtimestamp(SLOT, timezone.utc).isoformat() == "2026-12-02T21:00:00+00:00"

    def test_off_by_default_asks_nothing(self, sample_settings):
        settings = _octopus_settings(sample_settings)
        settings["octopus"].update({"product_code": "P", "tariff_code": "T"})
        with patch("toinflux.influx.load_settings", return_value=settings):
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
            "https://api.octopus.energy/v1/products/AGILE-24-10-01/electricity-tariffs/E-1R-AGILE-24-10-01-C/"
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
        paged = dict(AGILE_RATES, next="https://api.octopus.energy/v1/products/...&page=2")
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
        with patch.object(handler.session, "get", failing), patch("toinflux.octopus.time.time", return_value=NOW):
            with pytest.raises(SourceConnectionError) as caught:
                handler.get_forecast()
        message = str(caught.value)
        assert "Could not fetch the unit rates ahead for tariff 'E-1R-AGILE-24-10-01-C'" in message
        assert "Connection refused" in message

    def test_switched_on_without_a_tariff_is_refused_at_validation(self):
        problems = Octopus.settings_problems("octopus", {"rates_ahead": True, "product_code": "P"})
        assert problems == ["octopus.rates_ahead needs 'tariff_code' set, to say which tariff's rates to collect"]
        assert Octopus.settings_problems("octopus", {"rates_ahead": False}) == []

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
        from toinflux.influx import forecast_field_parts

        assert forecast_field_parts(Octopus, "unit_rate_p_per_kwh_forecast_3h") is None
        assert Octopus.forecast_lead_hours_for({"forecast_hours": [3]}) == []
