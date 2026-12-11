"""A control's plan against a real InfluxDB: written stamped ahead, and overwritten each cycle.

The unit tests read back what the stub InfluxDB was sent. Here the points go through the record
and the writer to a real server, and what is checked is what that server then holds: that two
cycles' plans, whose steps start on the same boundaries, leave one point per step holding the
later plan rather than two, and that nothing lands in the ``control`` measurement.

Runs against each real InfluxDB ``conftest.py`` finds - 1.8 and, where one is set up, 2.7 - and a
server that is not there is a skip rather than a failure. Excluded from the default run with the
other integration tests (``pytest -m integration``).
"""

import json

import anyio
import pytest
import requests
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import CallToolResult, TextContent

from tests.harness.installation import Installation
from toinflux.control_record import ControlRecord
from toinflux.general import load_settings
from toinflux.influx import run_query
from toinflux.lookahead import Outlook
from toinflux.mcpserver import build_mcp_server
from toinflux.plant_model import PlantModel
from toinflux.planner import Option, Plan, Step, make_plan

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
    # The server refuses to build without an MCP block; nothing here listens on it.
    built.set_settings(
        "mcp",
        disabled=False,
        bind_address="127.0.0.1:8420",
        public_url="https://mcp.example.org",
        user="it",
        password="it",
    )
    yield built


def _outlook(reading, price, penalty=None):
    """Return a four-step plan from a reading, each step at one price, on quarter-hour boundaries.

    Args:
        reading (float): the reading planned from
        price (float): every step's price
        penalty (callable or None): every step's penalty on the reading, or none

    Returns:
        Outlook: the plan, with an input `outside` read ahead from a forecast
    """
    model = PlantModel(constant=0.0, self_rate=-1.0, devices={"heater": 10.0}, inputs={})
    options = (Option(0, {"heater": 0.0}, 0.0), Option(1, {"heater": 1.0}, 2.0))
    steps = [Step(FIRST + index * 900.0, 900.0, {}, 5.0, None, price, options, penalty=penalty) for index in range(4)]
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
    assert {row["from_outside"] for row in rows} == {"forecast 3h"}
    assert all(row["control"] == "conservatory" for row in rows)
    assert live == [] or all(not series.values for series in live)


def test_a_penalised_plan_writes_the_penalty_at_each_step_and_the_read_tools_describe_it(installation, influx_database):
    record = ControlRecord(installation.settings_file, instance="conservatory")
    try:
        outlook = _outlook(4.0, 10.0, penalty=lambda reading: max(8.0 - reading, 0.0) * 3.0)
        record.write_plan(outlook, ["outside"])
    finally:
        record.session.close()

    settings = load_settings(installation.settings_file)
    with requests.Session() as session:
        (series,) = run_query(session, settings["influx"], influx_database, "SELECT * FROM control_plan")
    rows = [dict(zip(series.columns, row)) for row in series.values]
    assert isinstance(outlook.plan, Plan), outlook.plan
    expected = [max(8.0 - planned.reading, 0.0) * 3.0 for planned in outlook.plan.steps[:-1]]
    assert [row["penalty"] for row in rows] == pytest.approx(expected)

    listed = _call(installation.settings_file, "list_fields", source="controls_plan", detail=True)
    fields = {entry["field"]: entry for entry in listed["fields"]}
    assert "plan.penalty" in fields["penalty"]["description"]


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


def test_the_read_tools_see_the_plan_and_refuse_its_present(installation):
    record = ControlRecord(installation.settings_file, instance="conservatory")
    try:
        record.write_plan(_outlook(4.0, 10.0), ["outside"])
    finally:
        record.session.close()
    settings_file = installation.settings_file

    listed = _call(settings_file, "list_fields", source="controls_plan", detail=True)
    fields = {entry["field"]: entry for entry in listed["fields"]}
    assert {"reading", "price", "rung", "input_outside", "from_outside"} <= set(fields)
    assert fields["reading"]["kind"] == "gauge"
    assert "'outside'" in fields["input_outside"]["description"]
    assert fields["from_outside"]["kind"] == "state"

    history = _call(
        settings_file,
        "query_history",
        source="controls_plan",
        field="price",
        instance="conservatory",
        start="2023-11-14T22:00:00Z",
        end="2023-11-15T00:00:00Z",
    )
    assert sorted(point["time"] for point in history["points"]) == [FIRST + index * 900 for index in range(1, 4)]

    with pytest.raises(ToolError, match="holds each control's plan.*query_history"):
        _call(settings_file, "get_current_state", source="controls_plan")
