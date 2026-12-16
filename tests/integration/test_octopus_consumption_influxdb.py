"""Octopus's half-hourly readings written to a real InfluxDB, and read back as an MCP client does.

The unit tests show which lines the collector hands over. Nothing else showed what the server makes
of them: that every half-hour is there to be summed; that the two meters' readings for one
half-hour share a point; that a revised reading, and a gas reading an older version stamped at the
electricity reading's time, are replaced rather than kept beside the right one; and that current
state still finds each meter's newest reading behind the unit rate, which is for now.

The answers have the recorded shape in ``tests/test_octopus.py``; only InfluxDB is real. Excluded
from the default run with the other integration tests (``pytest -m integration``).
"""

import time
from unittest.mock import patch

import pytest

from tests.harness.installation import Installation
from tests.test_octopus import _mock_get, _readings
from johomu.general import load_settings
from johomu.mcp_read import current_state_result
from johomu.octopus import Octopus

pytestmark = pytest.mark.integration

HALF = 1800


@pytest.fixture
def metered(tmp_path, influx_server, influx_database):
    """Yield an installation collecting both meters into a fresh database."""
    installation = Installation(tmp_path, sources=["octopus"])
    installation.set_settings("influx", **influx_server.settings)
    installation.set_settings(
        "octopus",
        db=influx_database,
        interval=300,
        api_key="placeholder",
        mpan="1",
        meter_serial="2",
        gas_mprn="3",
        gas_meter_serial="4",
    )
    return installation.settings_file, influx_server, influx_database


def _collect(settings_file, electricity, gas, rate=None):
    handler = Octopus("octopus", settings_file=settings_file)
    try:
        with (
            patch.object(
                handler.session,
                "get",
                side_effect=_mock_get(
                    [_readings(*electricity), _readings(*gas), {"results": [{"value_inc_vat": rate}]}],
                ),
            ),
            patch.object(handler, "tariff", return_value=None if rate is None else ("P", "T")),
        ):
            handler.get_data()
            handler.send_data()
    finally:
        handler.session.close()


def test_every_half_hour_reads_back_and_gas_is_found_behind_electricity(metered):
    settings_file, server, database = metered
    newest = int(time.time()) // HALF * HALF - 48 * HALF
    starts = [newest - n * HALF for n in range(48)]

    # What the version before this one wrote: the newest electricity reading, with gas at its time.
    old = Octopus("octopus", settings_file=settings_file)
    old.influx_header = "octopus,source=octopus_energy "
    old.send_data(data={"consumption_kwh": 9.0, "gas_consumption": 9.0}, timestamp=newest - HALF)
    old.session.close()

    _collect(settings_file, [(s, 0.25) for s in starts], [(s, 0.5) for s in starts[1:]])
    _collect(settings_file, [(s, 0.25) for s in starts[:-1]] + [(starts[-1], 1.25)], [(s, 0.5) for s in starts[1:]])

    totals = server.query(
        database,
        'SELECT count("consumption_kwh"), sum("consumption_kwh"), count("gas_consumption"), '
        'sum("gas_consumption") FROM "octopus"',
    )
    assert totals["series"][0]["values"][0][1:] == [48, 13.0, 47, 23.5]

    state = current_state_result("octopus", load_settings(settings_file), settings_file)
    assert state["as_of"] == newest
    assert state["fields"] == {
        "consumption_kwh": {"value": 0.25, "unit": "kWh"},
        "gas_consumption": {"value": 0.5, "unit": "kWh or m³", "as_of": newest - HALF},
    }


def test_a_meter_silent_for_over_a_week_is_still_reported_with_the_time_it_last_spoke(metered):
    """Found in review: a lookback of a week of points held only rates by then, and dropped it."""
    settings_file, _, _ = metered
    now = int(time.time()) // HALF * HALF
    newest = now - 400 * HALF
    for slot in range(newest + HALF, now + HALF, HALF):
        with patch("johomu.octopus.time.time", return_value=slot + 60):
            _collect(settings_file, [(newest, 0.25)], [(newest - HALF, 0.5)], rate=18.5)

    state = current_state_result("octopus", load_settings(settings_file), settings_file)
    assert state["as_of"] == now
    assert state["fields"] == {
        "consumption_kwh": {"value": 0.25, "unit": "kWh", "as_of": newest},
        "gas_consumption": {"value": 0.5, "unit": "kWh or m³", "as_of": newest - HALF},
        "unit_rate_p_per_kwh": {"value": 18.5, "unit": "pence/kWh (inc. VAT)"},
    }
