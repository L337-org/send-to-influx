"""Fitting a control's plant model from a real InfluxDB: written by the record, read by the fit.

The unit tests in ``tests/test_plant_model.py`` answer the fit's queries from lists, so they show
the alignment and the arithmetic and none of the InfluxQL. Here a known plant's cycles, its
devices' shares and the weather go through the record's and the collector's own writers to a real
server, and the fit reads them back with its own queries: a range read grouped by two tags, a
fail-safe point that carries ``state`` alone, and an input read from its source's database.

Runs against each real InfluxDB ``conftest.py`` finds - 1.8 and, where one is set up, 2.7 - and a
server that is not there is a skip rather than a failure. Excluded from the default run with the
other integration tests (``pytest -m integration``).
"""

import math
import random
from types import SimpleNamespace

import pytest

from tests.harness.installation import Installation, conservatory
from toinflux.control_record import ACTIVE, FAIL_SAFE, ControlRecord
from toinflux.controls import model_parameters
from toinflux.mcp_controls import _fit_model_result
from toinflux.openmeteo import OpenMeteo
from toinflux.plant_model import PlantModel
from toinflux.staging import DeviceWindow

pytestmark = pytest.mark.integration

#: 2023-11-14T22:13:20Z, and every cycle after it.
FIRST = 1700000000
CYCLE = 300
STEPS = 160
TRUTH = PlantModel(constant=0.0, self_rate=-0.2, devices={"far": 1.0, "near": 2.0}, inputs={"outside": 0.2})


@pytest.fixture
def installation(tmp_path, influx_server, influx_database, monkeypatch):
    """Yield an installation recording to, and collecting weather into, a fresh database.

    Yields:
        Installation: with ``controls.db`` set and the conservatory stored
    """
    built = Installation(tmp_path, sources=["openmeteo", "carbonintensity"])
    built.set_settings("influx", **influx_server.settings)
    built.set_settings("controls", enabled=True, db=influx_database)
    built.set_settings("openmeteo", db=influx_database)
    document = conservatory()
    document["inputs"]["outside"]["max_age"] = 1800
    built.write_control(document)
    monkeypatch.setenv("STATE_DIRECTORY", built.state_dir)
    yield built


def _record_history(settings_file):
    """Write the plant's cycles, device shares and weather, as the product would.

    Returns:
        int: the index of the one fail-safe cycle
    """
    rng = random.Random(4)
    record = ControlRecord(settings_file, instance="conservatory")
    weather = OpenMeteo("openmeteo", settings_file=settings_file)
    weather.influx_header = "weather,source=open-meteo "
    reading, outside, failed = 10.0, 5.0, STEPS // 2
    try:
        for k in range(STEPS):
            stamp = FIRST + k * CYCLE
            if k % 2 == 0:
                outside = 5 + 4 * math.sin(k / 20) + rng.gauss(0, 0.3)
                weather.send_data(data={"temperature_2m": outside}, timestamp=stamp)
            if k == failed:
                record.write(FAIL_SAFE, timestamp=stamp)
                continue
            shares = {"far": rng.random(), "near": float(rng.random() < 0.5)}
            terms = SimpleNamespace(input=reading, setpoint=18, demand=0, p=0, i=0, d=0, kp=1, ki=0, kd=0)
            record.write(ACTIVE, terms=terms, delivered=0, timestamp=stamp)
            windows = {name: DeviceWindow(float(CYCLE), share * CYCLE, None, 0) for name, share in shares.items()}
            record.write_devices(windows, set(), {}, timestamp=stamp)
            reading = TRUTH.step(reading, shares, {"outside": outside}, CYCLE) + rng.gauss(0, 0.005)
    finally:
        record.session.close()
        weather.session.close()
    return failed


def test_a_recorded_plant_is_fitted_from_what_the_server_returns(installation):
    _record_history(installation.settings_file)
    result = _fit_model_result(
        "conservatory", "2023-11-14T00:00:00Z", "2023-11-16T00:00:00Z", ["outside"], None, installation.settings_file
    )
    fitted = model_parameters({"model": result["model"]})
    for name, value in TRUTH.parameters().items():
        if value:
            assert fitted[name] == pytest.approx(value, rel=0.1), name
    # The fail-safe cycle carries `state` alone, and breaks the step into it and the one out.
    assert result["skipped"] == {"not_acting": 2, "gap": 0, "no_device_point": 0, "inputs": {}}
    assert result["samples"]["fitted"] + result["samples"]["held_out"] == STEPS - 3


def test_another_control_s_cycles_are_not_read(installation):
    _record_history(installation.settings_file)
    other = ControlRecord(installation.settings_file, instance="office")
    try:
        terms = SimpleNamespace(input=99.0, setpoint=18, demand=0, p=0, i=0, d=0, kp=1, ki=0, kd=0)
        other.write(ACTIVE, terms=terms, delivered=0, timestamp=FIRST + 150)
        other.write_devices({"lamp": DeviceWindow(60.0, 60.0, None, 1)}, set(), {}, timestamp=FIRST + 150)
    finally:
        other.session.close()
    # A stray device from another control would be refused as one the document no longer has.
    result = _fit_model_result(
        "conservatory", "2023-11-14T00:00:00Z", "2023-11-16T00:00:00Z", ["outside"], None, installation.settings_file
    )
    assert result["skipped"]["not_acting"] == 2
