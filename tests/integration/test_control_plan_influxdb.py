"""A control's plan against a real InfluxDB: written stamped ahead, and overwritten each cycle.

The unit tests read back what the stub InfluxDB was sent. Here the points go through the record
and the writer to a real server, and what is checked is what that server then holds: that two
cycles' plans, whose steps start on the same boundaries, leave one point per step holding the
later plan rather than two, and that nothing lands in the ``control`` measurement.

Runs against each real InfluxDB ``conftest.py`` finds - 1.8 and, where one is set up, 2.7 - and a
server that is not there is a skip rather than a failure. Excluded from the default run with the
other integration tests (``pytest -m integration``).
"""

import pytest
import requests

from tests.harness.installation import Installation
from toinflux.control_record import ControlRecord
from toinflux.general import load_settings
from toinflux.influx import run_query
from toinflux.lookahead import Outlook
from toinflux.plant_model import PlantModel
from toinflux.planner import Option, Step, make_plan

pytestmark = pytest.mark.integration

#: 2023-11-14T22:15:00Z, a quarter-hour boundary.
FIRST = 1700000100


@pytest.fixture
def installation(tmp_path, influx_server, influx_database):
    """Yield an installation recording to a fresh database on each real InfluxDB.

    Yields:
        Installation: with ``controls.db`` set
    """
    built = Installation(tmp_path, sources=["openmeteo", "carbonintensity"])
    built.set_settings("influx", **influx_server.settings)
    built.set_settings("controls", enabled=True, db=influx_database)
    yield built


def _outlook(reading, price):
    """Return a four-step plan from a reading, each step at one price, on quarter-hour boundaries.

    Args:
        reading (float): the reading planned from
        price (float): every step's price

    Returns:
        Outlook: the plan, with an input `outside` read ahead from a forecast
    """
    model = PlantModel(constant=0.0, self_rate=-1.0, devices={"heater": 10.0}, inputs={})
    options = (Option(0, {"heater": 0.0}, 0.0), Option(1, {"heater": 1.0}, 2.0))
    steps = [Step(FIRST + index * 900.0, 900.0, {}, 5.0, None, price, options) for index in range(4)]
    plan = make_plan(model, reading, steps)
    sources = tuple({"outside": "forecast 3h"} for _ in steps)
    values = tuple({"outside": 4.0} for _ in steps)
    return Outlook(plan=plan, sources=sources, values=values, horizon=FIRST + 3600.0)


def test_a_later_plan_overwrites_the_earlier_one_at_the_same_times(installation, influx_database):
    record = ControlRecord(installation.settings_file, instance="conservatory")
    try:
        record.write_plan(_outlook(4.0, 10.0), ["outside"])
        record.write_plan(_outlook(6.0, 20.0), ["outside"])
    finally:
        record.session.close()

    settings = load_settings(installation.settings_file)
    with requests.Session() as session:
        (series,) = run_query(session, settings["influx"], influx_database, "SELECT * FROM control_plan")
        live = run_query(session, settings["influx"], influx_database, 'SELECT * FROM "control"')
    rows = [dict(zip(series.columns, row)) for row in series.values]
    assert [row["time"] for row in rows] == [FIRST + index * 900 for index in range(1, 4)]
    assert {row["price"] for row in rows} == {20.0}, "the later plan, once per step"
    assert {row["input_outside_from"] for row in rows} == {"forecast 3h"}
    assert all(row["control"] == "conservatory" for row in rows)
    assert live == [] or all(not series.values for series in live)
