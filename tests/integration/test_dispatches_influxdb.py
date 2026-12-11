"""Octopus's smart-charging dispatches written to a real InfluxDB, and read back as a control and MCP do.

The unit tests show which points the collector builds. Nothing else showed what the server does
with them: that the current plan's half-hours are replaced by a later plan, a dropped dispatch
included; that revisions under their own ``issued`` tag are kept side by side at the same
timestamp rather than replacing one another; that a revised completed dispatch holds one value,
the later; and that a control reads the plan for now, not its furthest point ahead, from the
measurement it was written to.

Octopus's GraphQL answers are the unit tests' recorded shapes, from ``tests/test_octopus.py``;
only InfluxDB is real. Runs against each real InfluxDB ``conftest.py`` finds, and a server that
is not there is a skip rather than a failure. Excluded from the default run with the other
integration tests (``pytest -m integration``).
"""

import datetime
import json
import time
from unittest.mock import patch

import anyio
import pytest
import requests
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import CallToolResult, TextContent

from tests.harness.installation import Installation
from tests.test_octopus import DEVICE, MPAN, _completed, _dispatch, _kraken, _planned
from toinflux.general import load_settings
from toinflux.inputs import history_points, read_input
from toinflux.mcpserver import build_mcp_server
from toinflux.octopus import Octopus

pytestmark = pytest.mark.integration

HALF = 1800


@pytest.fixture
def dispatching(tmp_path, influx_server, influx_database):
    """Yield an installation collecting Octopus's dispatches into a fresh database.

    Yields:
        tuple: (settings file, the server, database name, the start of the current half-hour)
    """
    installation = Installation(tmp_path, sources=["octopus"])
    installation.set_settings("influx", **influx_server.settings)
    installation.set_settings(
        "octopus",
        db=influx_database,
        interval=300,
        api_key="placeholder",
        mpan=MPAN,
        meter_serial="0",
        charging_slots=True,
    )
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
    yield installation.settings_file, influx_server, influx_database, now - now % HALF


def _iso(seconds):
    return datetime.datetime.fromtimestamp(seconds, datetime.UTC).strftime("%Y-%m-%dT%H:%M:%S+00:00")


def _collect(settings_file, planned, completed, now=None):
    """Collect once, as the collection loop does, with Octopus answering as given."""
    handler = Octopus("octopus", settings_file=settings_file)
    post, _ = _kraken(planned, completed)
    try:
        with patch.object(handler.session, "post", post):
            if now is None:
                handler.send_side_points(handler.get_side_points())
            else:
                with patch("toinflux.octopus.time.time", return_value=now):
                    handler.send_side_points(handler.get_side_points())
    finally:
        handler.session.close()
    return handler


def _rows(server, database, statement):
    result = server.query(database, statement)
    return [
        {**series.get("tags", {}), **dict(zip(series["columns"], row))}
        for series in result.get("series", [])
        for row in series["values"]
    ]


def _call(settings_file, tool, **arguments):
    server = build_mcp_server(load_settings(settings_file), settings_file)
    result = anyio.run(server.call_tool, tool, arguments)
    assert isinstance(result, CallToolResult), result
    blocks = [block for block in result.content if isinstance(block, TextContent)]
    assert blocks == result.content, result.content
    return json.loads("".join(block.text for block in blocks))


def test_a_dispatch_a_later_plan_drops_reads_back_as_none_planned(dispatching):
    settings_file, server, database, half = dispatching
    soon = _planned(_dispatch(_iso(half + HALF), _iso(half + 2 * HALF)))
    handler = Octopus("octopus", settings_file=settings_file)
    post, _ = _kraken([soon, _planned()], [_completed()] * 2)
    try:
        with patch.object(handler.session, "post", post):
            handler.send_side_points(handler.get_side_points())
            handler.send_side_points(handler.get_side_points())
    finally:
        handler.session.close()
    rows = _rows(
        server,
        database,
        'SELECT "dispatches", "energy_added_kwh" FROM "octopus_planned_dispatches" '
        f"WHERE time = {(half + HALF) * 10**9}",
    )
    assert rows == [{"time": half + HALF, "dispatches": 0.0, "energy_added_kwh": 0.0}]


def test_revisions_of_the_same_half_hour_are_kept_side_by_side(dispatching):
    settings_file, server, database, half = dispatching
    now = time.time()
    first = _planned(_dispatch(_iso(half + HALF), _iso(half + 2 * HALF), "-3.889"))
    second = _planned(_dispatch(_iso(half + HALF), _iso(half + 2 * HALF), "-2.5"))
    handler = Octopus("octopus", settings_file=settings_file)
    post, _ = _kraken([first, second], [_completed()] * 2)
    try:
        with patch.object(handler.session, "post", post):
            with patch("toinflux.octopus.time.time", return_value=now):
                handler.send_side_points(handler.get_side_points())
            with patch("toinflux.octopus.time.time", return_value=now + 300):
                handler.send_side_points(handler.get_side_points())
    finally:
        handler.session.close()
    rows = _rows(
        server,
        database,
        f'SELECT "energy_added_kwh", "type", "issued_at" FROM "octopus_planned_dispatch_revisions" '
        f'WHERE time = {(half + HALF) * 10**9} GROUP BY "issued", "device"',
    )
    assert sorted((row["issued_at"], row["energy_added_kwh"]) for row in rows) == [
        (int(now), -3.889),
        (int(now) + 300, -2.5),
    ]
    assert {row["device"] for row in rows} == {DEVICE}
    assert {row["type"] for row in rows} == {"SMART"}


def test_a_revised_completed_dispatch_holds_the_later_value(dispatching):
    settings_file, server, database, half = dispatching
    one = {"start": _iso(half - 4 * HALF), "end": _iso(half - 3 * HALF), "delta": "-0.26"}
    _collect(settings_file, [_planned()], [_completed(one)])
    _collect(settings_file, [_planned()], [_completed({**one, "delta": "-1.75"})])
    rows = _rows(server, database, 'SELECT * FROM "octopus_completed_dispatches"')
    assert rows == [{"time": half - 4 * HALF, "source": "octopus_energy", "delta_kwh": -1.75, "duration_s": 1800.0}]


def test_a_control_reads_the_plan_for_now_and_the_planner_reads_it_ahead(dispatching):
    settings_file, _, _, half = dispatching
    now_and_next = _planned(_dispatch(_iso(half), _iso(half + HALF), "-3.889"))
    _collect(settings_file, [now_and_next], [_completed()])
    settings = load_settings(settings_file)
    with requests.Session() as session:
        reading = read_input(session, settings, {"source": "octopus", "field": "dispatches"}, settings_file)
        assert reading.value == 1.0, "the half-hour now, not the furthest one written"
        assert reading.timestamp == half
        assert reading.age < HALF + 60, "dated by when the plan was written, not by the half-hour it is for"
        handler = Octopus("octopus", settings_file=settings_file)
        try:
            ahead = history_points(
                session,
                settings,
                handler,
                "dispatches",
                _iso(half)[:19] + "Z",
                _iso(half + 3 * HALF)[:19] + "Z",
                10,
                ahead=True,
            )
        finally:
            handler.session.close()
    assert ahead == [(half, 1.0), (half + HALF, 0.0), (half + 2 * HALF, 0.0), (half + 3 * HALF, 0.0)]


def test_mcp_reads_each_and_refuses_the_plan_s_present(dispatching):
    settings_file, _, _, half = dispatching
    done = {"start": _iso(half - 4 * HALF), "end": _iso(half - 3 * HALF), "delta": "-1.75"}
    _collect(settings_file, [_planned(_dispatch(_iso(half + HALF), _iso(half + 2 * HALF)))], [_completed(done)])
    sources = [entry["source"] for entry in _call(settings_file, "list_sources")["sources"]]
    assert {"octopus_planned_dispatches", "octopus_planned_dispatch_revisions", "octopus_completed_dispatches"} <= set(
        sources
    )
    with pytest.raises(ToolError, match="has no current state"):
        _call(settings_file, "get_current_state", source="octopus_planned_dispatches")
    state = _call(settings_file, "get_current_state", source="octopus_completed_dispatches")
    assert json.dumps(state).count("-1.75") == 1
    revisions = _call(
        settings_file,
        "query_history",
        source="octopus_planned_dispatch_revisions",
        field="issued_at",
        start="-1h",
        end=_iso(half + 3 * HALF)[:19] + "Z",
    )
    assert revisions["points"], "the revision's points are readable, each carrying its issue time"
