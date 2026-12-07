"""Tests for the value of a field at a moment.

The stored forecasts are built the way the collector stores them, through
:func:`toinflux.influx.forecast_slots`, from collections every half hour: each value says which
lead wrote it and for which slot, so a test can tell which one the lookup took.
"""

__author__ = "Gavin Lucas"
__copyright__ = "Copyright (C) 2026 Gavin Lucas"
__license__ = "MIT"

import pytest

from toinflux.influx import forecast_slots
from toinflux.lookup import FORECAST, MISSING, PUBLISHED_LEAD, READING, Value, value_at

HOUR = 3600.0
SLOT = 1800.0
#: Noon: a whole slot, so the arithmetic below reads in hours.
NOW = 1796644800.0
LEADS = [4, 8, 24]


def _stored(now=NOW, leads=LEADS, since_hours=30):
    """Return what the collector has stored by ``now``: lead -> slots, oldest first.

    Each collection, every half hour, writes each lead's value to the slot that
    ``forecast_slots`` chooses for it, overwriting what an earlier collection wrote there. The
    value is ``lead * 1000 + hours from NOW to the slot``, so it names both.
    """
    stored = {lead: {} for lead in leads}
    collected = now - since_hours * HOUR
    while collected <= now:
        slots = [collected + SLOT * index for index in range(0, 2 * 48)]
        for lead, slot in forecast_slots(slots, collected, leads).items():
            stored[lead][slot] = lead * 1000 + (slot - NOW) / HOUR
        collected += SLOT
    return {lead: sorted(points.items()) for lead, points in stored.items()}


def _lead_and_hours(value):
    return int(value // 1000), value % 1000


class TestAReading:
    def test_a_fresh_reading_covers_now(self):
        found = value_at(NOW, NOW, reading=(NOW - 60, 9.5), max_age=600, forecasts=_stored())
        assert found == Value(READING, 9.5, issued=NOW - 60)

    def test_a_reading_covers_a_past_moment_it_is_fresh_for(self):
        found = value_at(NOW - 300, NOW, reading=(NOW - 600, 9.5), max_age=600)
        assert found.status == READING and found.value == 9.5

    def test_a_reading_never_covers_a_moment_after_now(self):
        found = value_at(NOW + 60, NOW, reading=(NOW - 10, 9.5), max_age=600, forecasts=_stored())
        assert found.status == FORECAST

    def test_a_reading_after_the_moment_does_not_cover_it(self):
        found = value_at(NOW - 600, NOW, reading=(NOW - 60, 9.5), max_age=3600)
        assert found.status == MISSING

    def test_a_stale_reading_gives_way_to_the_forecast_for_now(self):
        found = value_at(NOW, NOW, reading=(NOW - 7200, 9.5), max_age=600, forecasts=_stored())
        assert found.status == FORECAST
        assert _lead_and_hours(found.value) == (4, 0.0)


class TestAForecast:
    @pytest.mark.parametrize(
        "ahead, lead",
        # Noon's collection writes each lead to the slot exactly that far ahead, so a lead covers
        # its own last half hour.
        [(0.0, 4), (3.5, 4), (4.0, 4), (4.5, 8), (6.0, 8), (8.0, 8), (8.5, 24), (20.0, 24)],
    )
    def test_the_shortest_lead_that_covers_the_moment(self, ahead, lead):
        found = value_at(NOW + ahead * HOUR, NOW, forecasts=_stored())
        assert found.status == FORECAST and found.lead == lead
        assert _lead_and_hours(found.value) == (lead, ahead)

    def test_it_says_when_the_forecast_was_made_at_the_latest(self):
        found = value_at(NOW + 6 * HOUR, NOW, forecasts=_stored())
        # The 8-hour lead's slot for 18:00 was written at 10:00 at the latest.
        assert found.issued == NOW - 2 * HOUR

    def test_beyond_every_lead_it_is_missing_and_says_how_far_the_data_reaches(self):
        found = value_at(NOW + 30 * HOUR, NOW, forecasts=_stored())
        assert found.status == MISSING and found.value is None
        assert found.reaches == NOW + 24 * HOUR + SLOT

    def test_with_no_data_at_all_it_is_missing_and_reaches_nowhere(self):
        found = value_at(NOW, NOW)
        assert found == Value(MISSING)
        assert not found.found


class TestAPastNow:
    """Asked at a past moment, as the replay asks, only what was stored by then counts."""

    def test_a_slot_written_after_now_is_not_used(self):
        then = NOW - 6 * HOUR
        found = value_at(then + 6 * HOUR, then, forecasts=_stored())
        # By 06:00 only the 8-hour lead had written the slot for noon; the 4-hour one wrote it at 08:00.
        assert _lead_and_hours(found.value) == (8, 0.0)

    def test_it_agrees_with_asking_at_the_time_with_what_was_stored_then(self):
        then = NOW - 6 * HOUR
        everything = _stored()
        stored_then = _stored(now=then, since_hours=24)
        for hours in (0.0, 1.0, 3.5, 5.0, 7.5, 12.0):
            moment = then + hours * HOUR
            assert (
                value_at(moment, then, forecasts=everything).value
                == value_at(moment, then, forecasts=stored_then).value
            ), hours


class TestAPublishedSeries:
    def test_it_is_taken_before_any_forecast_and_has_no_making_time(self):
        published = [(NOW + SLOT * index, 20.0 + index) for index in range(10)]
        found = value_at(NOW + 2 * HOUR, NOW, forecasts={PUBLISHED_LEAD: published, **_stored()})
        assert found == Value(FORECAST, 24.0, issued=None, lead=PUBLISHED_LEAD)
