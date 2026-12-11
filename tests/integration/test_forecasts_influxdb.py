"""Forecasts written to a real InfluxDB, and read back through the MCP read tools.

The unit tests show which slot a forecast lands on and what line is spooled for it. Nothing else
showed what the server does with those lines: that a slot written twice holds one value, the later
(the documented "union of the old field set and the new field set, where any ties go to the new
field set"), on both versions; that a past slot's forecast is read beside the actual at the same
time; and that a future-stamped forecast never surfaces as the live source's newest point.

Runs against each real InfluxDB ``conftest.py`` finds - 1.8 and, where one is set up, 2.7 - and a
server that is not there is a skip rather than a failure. Excluded from the default run with the
other integration tests (``pytest -m integration``).
"""

import datetime
import json
import time

import anyio
import pytest
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import CallToolResult, TextContent

from tests.harness.installation import Installation
from toinflux.general import load_settings
from toinflux.mcpserver import build_mcp_server
from toinflux.octopus import Octopus
from toinflux.openmeteo import OpenMeteo

pytestmark = pytest.mark.integration

HOUR = 3600


@pytest.fixture
def forecasting(tmp_path, influx_server, influx_database):
    """Yield an installation with Open-Meteo forecasting into a fresh database.

    Yields:
        tuple: (settings file, the server, database name, a past hour, a future hour)
    """
    installation = Installation(tmp_path, sources=["openmeteo"])
    installation.set_settings("influx", **influx_server.settings)
    installation.set_settings("openmeteo", db=influx_database, forecast_hours=[3])
    # The server refuses to build without an MCP block; nothing here listens on it.
    installation.set_settings(
        "mcp",
        disabled=False,
        bind_address="127.0.0.1:8420",
        public_url="https://mcp.example.org",
        user="it",
        password="it",
    )
    now = int(time.time())
    past = now - now % HOUR - HOUR
    future = past + 5 * HOUR
    yield installation.settings_file, influx_server, influx_database, past, future


def _handler(settings_file):
    return OpenMeteo("openmeteo", settings_file=settings_file)


def _call(settings_file, tool, **arguments):
    """Call one tool through the MCP server as built, and return its result as data.

    Returns:
        dict: the tool's result

    Raises:
        ToolError: the tool refused the call
    """
    server = build_mcp_server(load_settings(settings_file), settings_file)
    result = anyio.run(server.call_tool, tool, arguments)
    assert isinstance(result, CallToolResult), result
    blocks = [block for block in result.content if isinstance(block, TextContent)]
    assert blocks == result.content, result.content
    return json.loads("".join(block.text for block in blocks))


def test_a_slot_written_twice_holds_one_value_the_later(forecasting):
    settings_file, server, database, _, future = forecasting
    handler = _handler(settings_file)
    try:
        handler.send_forecast([(future, {"temperature_2m_forecast_3h": 8.0})])
        handler.send_forecast([(future, {"temperature_2m_forecast_3h": 9.0})])
    finally:
        handler.session.close()
    result = server.query(database, 'SELECT * FROM "weather_forecast"')
    (series,) = result["series"]
    rows = [dict(zip(series["columns"], row)) for row in series["values"]]
    assert rows == [{"time": future, "source": "open-meteo", "temperature_2m_forecast_3h": 9.0}]


def test_a_past_forecast_is_read_beside_the_actual_over_mcp(forecasting):
    settings_file, _, _, past, future = forecasting
    handler = _handler(settings_file)
    try:
        handler.influx_header = "weather,source=open-meteo "
        handler.send_data(data={"temperature_2m": 7.5}, timestamp=past)
        handler.send_forecast(
            [(past, {"temperature_2m_forecast_3h": 7.1}), (future, {"temperature_2m_forecast_3h": 4.0})]
        )
    finally:
        handler.session.close()

    sources = _call(settings_file, "list_sources")["sources"]
    assert "openmeteo_forecast" in [entry["source"] for entry in sources]

    forecast = _call(
        settings_file, "query_history", source="openmeteo_forecast", field="temperature_2m_forecast_3h", start="-3h"
    )
    assert [(point["time"], point["value"]) for point in forecast["points"]] == [(past, 7.1)]

    actual = _call(settings_file, "query_history", source="openmeteo", field="temperature_2m", start="-3h")
    assert [(point["time"], point["value"]) for point in actual["points"]] == [(past, 7.5)]

    fields = {
        entry["field"]: entry for entry in _call(settings_file, "list_fields", source="openmeteo_forecast")["fields"]
    }
    assert fields["temperature_2m_forecast_3h"]["unit"] == "°C"


def test_a_future_forecast_never_reads_as_the_present(forecasting):
    settings_file, _, _, past, future = forecasting
    handler = _handler(settings_file)
    try:
        handler.influx_header = "weather,source=open-meteo "
        handler.send_data(data={"temperature_2m": 7.5}, timestamp=past)
        handler.send_forecast([(future, {"temperature_2m_forecast_3h": 4.0})])
    finally:
        handler.session.close()

    assert _call(settings_file, "get_data_range", source="openmeteo")["latest"] == past

    with pytest.raises(ToolError, match="holds forecasts.*query_history"):
        _call(settings_file, "get_current_state", source="openmeteo_forecast")


@pytest.fixture
def pricing(tmp_path, influx_server, influx_database):
    """Yield an installation collecting Octopus's published rates ahead into a fresh database.

    Yields:
        tuple: (settings file, the server, database name, a past half-hour, a future half-hour)
    """
    installation = Installation(tmp_path, sources=["octopus"])
    installation.set_settings("influx", **influx_server.settings)
    installation.set_settings(
        "octopus",
        db=influx_database,
        interval=1800,
        api_key="placeholder",
        mpan="0",
        meter_serial="0",
        product_code="AGILE-24-10-01",
        tariff_code="E-1R-AGILE-24-10-01-C",
        rates_ahead=True,
    )
    installation.set_settings(
        "mcp",
        disabled=False,
        bind_address="127.0.0.1:8420",
        public_url="https://mcp.example.org",
        user="it",
        password="it",
    )
    now = int(time.time())
    past = now - now % 1800 - 1800
    yield installation.settings_file, influx_server, influx_database, past, past + 4 * 1800


def _iso(seconds):
    """Return unix seconds as an ISO 8601 time, which is how a read reaches past now."""
    return datetime.datetime.fromtimestamp(seconds, datetime.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def test_a_revised_rate_is_stored_once_with_the_new_value(pricing):
    settings_file, server, database, _, future = pricing
    handler = Octopus("octopus", settings_file=settings_file)
    try:
        handler.send_forecast([(future, {"unit_rate_p_per_kwh": 24.0})])
        handler.send_forecast([(future, {"unit_rate_p_per_kwh": 26.5})])
    finally:
        handler.session.close()
    result = server.query(database, 'SELECT * FROM "octopus_rates"')
    (series,) = result["series"]
    rows = [dict(zip(series["columns"], row)) for row in series["values"]]
    assert rows == [{"time": future, "source": "octopus_energy", "unit_rate_p_per_kwh": 26.5}]


def test_published_rates_are_read_over_mcp_and_never_as_the_present(pricing):
    settings_file, _, _, past, future = pricing
    handler = Octopus("octopus", settings_file=settings_file)
    try:
        handler.influx_header = "octopus,source=octopus_energy "
        handler.send_data(data={"unit_rate_p_per_kwh": 30.0}, timestamp=past)
        handler.send_forecast([(past, {"unit_rate_p_per_kwh": 30.0}), (future, {"unit_rate_p_per_kwh": 12.5})])
    finally:
        handler.session.close()

    assert "octopus_forecast" in [entry["source"] for entry in _call(settings_file, "list_sources")["sources"]]
    ahead = _call(
        settings_file,
        "query_history",
        source="octopus_forecast",
        field="unit_rate_p_per_kwh",
        start="-1h",
        end=_iso(future + 1800),
    )
    assert sorted((point["time"], point["value"]) for point in ahead["points"]) == [(past, 30.0), (future, 12.5)]
    assert _call(settings_file, "get_data_range", source="octopus")["latest"] == past
    with pytest.raises(ToolError, match="holds forecasts.*query_history"):
        _call(settings_file, "get_current_state", source="octopus_forecast")
