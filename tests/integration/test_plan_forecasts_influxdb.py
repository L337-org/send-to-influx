"""A plan made from forecasts a collector stored in a real InfluxDB, read back the way a control does.

The unit tests hand the lookahead its forecasts, or answer its range reads from canned series. Here
Open-Meteo's own writer stores forecasts at two lead times, and the control's reads find them by
measurement, field name and producer on a real server; a mistake in any of those would leave every
real plan falling back to ``pid.setpoint`` with nothing failing.

Runs against each real InfluxDB ``conftest.py`` finds - 1.8 and, where one is set up, 2.7 - and a
server that is not there is a skip rather than a failure. Excluded from the default run with the
other integration tests (``pytest -m integration``).
"""

import time

import pytest
import requests

from tests.harness.installation import Installation
from toinflux.general import enabled_sources, load_settings
from toinflux.lookahead import Lookahead, stored_forecasts
from toinflux.openmeteo import OpenMeteo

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
        "parameters": {
            "floor": 8.0,
            "model_constant": 0.0,
            "model_self": -1.0,
            "model_device_heater": 10.0,
            "model_input_outside": 1.0,
        },
        "inputs": {
            "inside": {"source": "hue", "field": "temperature_room"},
            "outside": {"source": "openmeteo", "field": "temperature_2m"},
        },
        "pid": {"input": "inside", "setpoint": "floor", "kp": 1.0, "ki": 0.0, "kd": 0.0},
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
    by_start = {
        planned.step.start: (planned.step.inputs["outside"], source["outside"])
        for planned, source in zip(outlook.plan.steps, outlook.sources)
    }
    assert by_start[hour + 1 * HOUR] == (11.0, "forecast 3h")
    assert by_start[hour + 2 * HOUR] == (12.0, "forecast 3h")
    assert by_start[hour + 3 * HOUR] == (23.0, "forecast 8h"), "past the 3-hour series' reach, the 8-hour one"
    assert by_start[hour + 7 * HOUR] == (27.0, "forecast 8h")


def test_a_plan_finds_nothing_where_forecasting_is_off(forecasting, tmp_path):
    settings_file, hour = forecasting
    _store(settings_file, hour)
    installation = Installation(tmp_path / "off", sources=["openmeteo"])
    settings = load_settings(settings_file)
    installation.set_settings("influx", **settings["influx"])
    installation.set_settings("openmeteo", db=settings["openmeteo"]["db"], fields=["temperature_2m"])
    off = load_settings(installation.settings_file)
    with requests.Session() as session:
        found = stored_forecasts(
            session, off, Lookahead(_heating()), hour, enabled_sources(off), installation.settings_file
        )
    assert found == {}
