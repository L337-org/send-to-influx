"""A plan made from forecasts a collector stored in a real InfluxDB, read back the way a control does.

The unit tests hand the lookahead its forecasts, or answer its range reads from canned series. Here
Open-Meteo's own writer stores forecasts at two lead times, and the control's reads find them by
measurement, field name and producer on a real server; a mistake in any of those would leave every
real plan falling back to ``pid.setpoint`` with nothing failing.

Runs against each real InfluxDB ``conftest.py`` finds, and a server that is not there is a skip
rather than a failure. Excluded from the default run with the
other integration tests (``pytest -m integration``).
"""

import time

import pytest
import requests

from tests.harness.installation import Installation
from toinflux.general import enabled_sources, load_settings
from toinflux.lookahead import Lookahead, stored_forecasts
from toinflux.octopus import Octopus
from toinflux.openmeteo import OpenMeteo
from toinflux.planner import Plan

pytestmark = pytest.mark.integration

HOUR = 3600


@pytest.fixture
def forecasting(tmp_path, influx_server, influx_database):
    """Yield an installation with Open-Meteo forecasting temperature at 3 and 8 hours ahead.

    Yields:
        tuple: (settings file, the start of the current hour)
    """
    installation = Installation(tmp_path, sources=["openmeteo"])
    installation.set_settings("influx", **influx_server.settings)
    installation.set_settings("openmeteo", db=influx_database, fields=["temperature_2m"], forecast_hours=[3, 8])
    now = int(time.time())
    yield installation.settings_file, now - now % HOUR


def _store(settings_file, hour):
    """Store forecasts as the collector does: each lead time's series from an hour back to its reach.

    The 3-hour series reads 10 plus the hour's offset from now, the 8-hour series 20 plus it, so
    a value read back says which lead it came from and which slot.
    """
    handler = OpenMeteo("openmeteo", settings_file=settings_file)
    try:
        for lead, base in ((3, 10.0), (8, 20.0)):
            handler.send_forecast(
                [
                    (hour + offset * HOUR, {f"temperature_2m_forecast_{lead}h": base + offset})
                    for offset in range(-1, lead)
                ]
            )
    finally:
        handler.session.close()


def _heating():
    """Return a heating control whose plan reads the outside temperature ahead."""
    return {
        "timezone": "UTC",
        "controls": "inside",
        "parameters": {"floor": 8.0},
        "model": {"constant": 0.0, "self": -1.0, "devices": {"heater": 10.0}, "inputs": {"outside": 1.0}},
        "inputs": {
            "inside": {"source": "hue", "field": "temperature_room"},
            "outside": {"source": "openmeteo", "field": "temperature_2m"},
        },
        "pid": {"setpoint": "floor", "kp": 1.0, "ki": 0.0, "kd": 0.0},
        "output": {
            "cycle_seconds": 300,
            "stages": [{"level": 0, "set": {"heater": False}}, {"level": 1, "set": {"heater": True}}],
        },
        "devices": {"heater": {"source": "hue", "device": "Heater", "power": 1.0}},
        "plan": {"lower": "floor", "cost": "1", "step_minutes": 60},
    }


def test_a_plan_reads_each_lead_time_back_and_takes_the_shortest_that_reaches_each_step(forecasting):
    settings_file, hour = forecasting
    _store(settings_file, hour)
    settings = load_settings(settings_file)
    lookahead = Lookahead(_heating())
    with requests.Session() as session:
        forecasts = stored_forecasts(session, settings, lookahead, hour, enabled_sources(settings), settings_file)

    offset, series = forecasts["outside"]
    assert offset == 0 and sorted(series) == [3, 8]
    assert [value for _, value in series[3]] == [9.0, 10.0, 11.0, 12.0]
    assert len(series[8]) == 9

    outlook = lookahead.outlook(9.0, {"floor": 8.0, "inside": 9.0, "outside": 10.0}, hour, forecasts)
    assert outlook.horizon == hour + 8 * HOUR, "as far as the longest lead's stored series reaches"
    assert isinstance(outlook.plan, Plan), outlook.plan
    by_start = {
        planned.step.start: (planned.step.inputs["outside"], source["outside"])
        for planned, source in zip(outlook.plan.steps, outlook.sources)
    }
    assert by_start[hour + 1 * HOUR] == (11.0, "forecast 3h")
    assert by_start[hour + 2 * HOUR] == (12.0, "forecast 3h")
    assert by_start[hour + 3 * HOUR] == (23.0, "forecast 8h"), "past the 3-hour series' reach, the 8-hour one"
    assert by_start[hour + 7 * HOUR] == (27.0, "forecast 8h")


def test_a_plan_reads_published_rates_back_as_one_series(tmp_path, influx_server, influx_database):
    """Octopus's writer stores each half-hour's rate under the live field's name in octopus_rates;
    the control's read has to find it there, not in the live octopus measurement."""
    installation = Installation(tmp_path, sources=["octopus", "openmeteo"])
    installation.set_settings("influx", **influx_server.settings)
    installation.set_settings("openmeteo", db=influx_database, fields=["temperature_2m"])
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
    now = int(time.time())
    slot = now - now % 1800
    handler = Octopus("octopus", settings_file=installation.settings_file)
    try:
        # A live point at a different price, so a read of the wrong measurement shows.
        handler.influx_header = "octopus,source=octopus_energy "
        handler.send_data(data={"unit_rate_p_per_kwh": 99.0}, timestamp=slot)
        handler.send_forecast([(slot + index * 1800, {"unit_rate_p_per_kwh": 10.0 + index}) for index in range(-1, 12)])
    finally:
        handler.session.close()
    document = _heating()
    document["inputs"]["outside"]["fallback"] = 5.0
    document["inputs"]["price"] = {"source": "octopus", "field": "unit_rate_p_per_kwh"}
    document["plan"].update({"cost": "price", "step_minutes": 30})
    settings = load_settings(installation.settings_file)
    lookahead = Lookahead(document)
    with requests.Session() as session:
        forecasts = stored_forecasts(
            session, settings, lookahead, slot, enabled_sources(settings), installation.settings_file
        )

    offset, series = forecasts["price"]
    assert offset == 0 and list(series) == [0]
    assert [value for _, value in series[0]] == [10.0 + index for index in range(-1, 12)]
    outlook = lookahead.outlook(9.0, {"floor": 8.0, "inside": 9.0, "outside": 5.0, "price": 99.0}, slot, forecasts)
    assert outlook.horizon == slot + 12 * 1800, "as far as the published rates reach"
    assert isinstance(outlook.plan, Plan), outlook.plan
    by_start = {
        planned.step.start: (values["price"], source["price"])
        for planned, values, source in zip(outlook.plan.steps, outlook.values, outlook.sources)
    }
    assert by_start[slot + 1800] == (11.0, "published")
    assert by_start[slot + 11 * 1800] == (21.0, "published")
