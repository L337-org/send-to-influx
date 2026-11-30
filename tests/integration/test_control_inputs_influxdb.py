"""A control's inputs read from a real InfluxDB.

The unit tests show what ``read_input`` does with the rows it is given. These show that the
query it builds gets those rows from the server: the newest point and the one before it, newest
first, on both versions.

Runs against each real InfluxDB ``conftest.py`` finds, and a server that is not there is a skip
rather than a failure. Excluded from the default run with the
other integration tests (``pytest -m integration``).
"""

import time

import pytest
import requests

from tests.harness.installation import Installation
from toinflux.exceptions import SourceConnectionError
from toinflux.general import load_settings
from toinflux.inputs import read_input
from toinflux.openmeteo import OpenMeteo

pytestmark = pytest.mark.integration

#: Long enough that the stored points are always fresh, so nothing here goes to Open-Meteo.
FRESH = 86400


@pytest.fixture
def weather(tmp_path, influx_server, influx_database):
    """Yield an installation whose Open-Meteo section points at a fresh database.

    Yields:
        tuple: (settings file, the parsed settings)
    """
    installation = Installation(tmp_path, sources=["openmeteo"])
    installation.set_settings("influx", **influx_server.settings)
    installation.set_settings("openmeteo", db=influx_database, forecast_hours=[4])
    yield installation.settings_file, load_settings(installation.settings_file)


def _write(settings_file, points):
    handler = OpenMeteo("openmeteo", settings_file=settings_file)
    try:
        # get_data() sets this, and these points are written without asking Open-Meteo.
        handler.influx_header = "weather,source=open-meteo "
        for timestamp, fields in points:
            handler.send_data(data=fields, timestamp=timestamp)
    finally:
        handler.session.close()


def _read(settings_file, settings, spec):
    with requests.Session() as session:
        return read_input(session, settings, spec, settings_file=settings_file)


def test_a_difference_is_the_newest_point_less_the_one_before(weather):
    """Three points, so a query that took the oldest two, or ordered ascending, would differ."""
    settings_file, settings = weather
    now = int(time.time())
    _write(settings_file, [(now - 120, {"rain": 1.0}), (now - 60, {"rain": 1.5}), (now - 30, {"rain": 1.25})])
    spec = {"source": "openmeteo", "field": "rain", "max_age": FRESH, "difference": True}
    reading = _read(settings_file, settings, spec)
    assert (reading.value, reading.timestamp, reading.live) == (-0.25, now - 30, False)


def test_a_single_point_has_no_difference(weather):
    settings_file, settings = weather
    _write(settings_file, [(int(time.time()) - 30, {"rain": 1.25})])
    spec = {"source": "openmeteo", "field": "rain", "max_age": FRESH, "difference": True}
    with pytest.raises(SourceConnectionError, match="no difference available for 'rain'"):
        _read(settings_file, settings, spec)


def _forecast(settings_file, points):
    handler = OpenMeteo("openmeteo", settings_file=settings_file)
    try:
        handler.send_forecast(points)
    finally:
        handler.session.close()


def test_a_forecast_is_read_from_the_forecast_measurement_dated_by_its_lead(weather):
    """The newest four-hour forecast, collected now, is for the first hour after four hours
    from now; an older one beside it in the live measurement must not be what is read."""
    settings_file, settings = weather
    now = int(time.time())
    slot = now - now % 3600 + 5 * 3600
    _forecast(
        settings_file, [(slot - 3600, {"temperature_2m_forecast_4h": 3.0}), (slot, {"temperature_2m_forecast_4h": 4.5})]
    )
    _write(settings_file, [(now - 30, {"temperature_2m": 9.0})])
    reading = _read(settings_file, settings, {"source": "openmeteo", "field": "temperature_2m_forecast_4h"})
    assert (reading.value, reading.timestamp, reading.age, reading.live) == (4.5, slot, 0.0, False)


def test_a_forecast_collected_hours_ago_reads_as_that_old(weather):
    settings_file, settings = weather
    now = int(time.time())
    # Collected about three hours ago: its newest slot is about an hour from now.
    slot = now - now % 3600 + 3600
    _forecast(settings_file, [(slot, {"temperature_2m_forecast_4h": 4.5})])
    reading = _read(settings_file, settings, {"source": "openmeteo", "field": "temperature_2m_forecast_4h"})
    assert reading.age == pytest.approx(now + 4 * 3600 - slot, abs=5)
    assert reading.age > 2 * 3600


def test_a_field_never_written_is_told_apart_from_one_with_no_recent_point(weather, monkeypatch):
    """Key discovery against the real server: a field written once, long ago, exists; a
    misspelling of it does not, and only that one is refused as probably misspelt."""
    from toinflux.exceptions import NeverWrittenError

    def unreachable(self):
        raise SourceConnectionError("Open-Meteo unreachable")

    # With no stored point the read goes live first; this suite never reaches the real API.
    monkeypatch.setattr(OpenMeteo, "get_data", unreachable)
    settings_file, settings = weather
    _write(settings_file, [(int(time.time()) - 30 * 86400, {"rain": 1.0})])
    with pytest.raises(NeverWrittenError, match="'rian' has never been written to 'weather'"):
        _read(settings_file, settings, {"source": "openmeteo", "field": "rian", "max_age": FRESH})
    reading = _read(settings_file, settings, {"source": "openmeteo", "field": "rain", "max_age": 999999999})
    assert reading.value == 1.0
