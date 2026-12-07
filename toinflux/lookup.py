"""The value of a field at a moment, from the freshest data that covers it.

**One decision, made the same way for every caller**: a live cycle reading now, the planner
reading a future step, and the replay script reading a past night. Each reads its data its own
way, because a cycle needs one point and a plan needs a whole night of forecasts in one query,
and hands it to :func:`value_at`, which decides what the moment takes:

- **a reading**, where the moment is not after now and the newest reading at or before it is no
  older than the input allows;
- **otherwise a forecast**, from the shortest lead time with a slot covering the moment, among
  the forecasts that existed at ``now`` (:func:`forecast_value` decides which slot);
- **otherwise missing**, saying how far the data that does exist reaches.

A missing value is returned, not raised: "nothing covers that moment, but data reaches to X" is
still an answer a caller can use, and it carries a status no caller can take for a number.

**A lead-specific forecast field is a look-ahead**: ``temperature_2m_forecast_4h`` at a moment is
``temperature_2m`` four hours after it, so its callers ask this for that later moment. A document
wanting the value at the moment itself names ``temperature_2m``.

Nothing here reads InfluxDB; :func:`toinflux.inputs.read_input` and
:func:`toinflux.lookahead.stored_forecasts` do, and raise their own errors.
"""

__author__ = "Gavin Lucas"
__copyright__ = "Copyright (C) 2026 Gavin Lucas"
__license__ = "MIT"

from dataclasses import dataclass

from toinflux.planner import forecast_reach, forecast_spacing, forecast_value

#: The moment was covered by a reading.
READING = "reading"

#: The moment was covered by a stored forecast.
FORECAST = "forecast"

#: Nothing covers the moment.
MISSING = "missing"

#: The lead a published series is held under among a field's forecasts: values the far end
#: publishes ahead, such as a tariff's rates. They are not forecasts and have no lead time; zero
#: sorts first, so a published value is taken before any forecast. Their making is not
#: recorded, so they count as known whenever they are stored.
PUBLISHED_LEAD = 0


@dataclass(frozen=True)
class Value:
    """What a field holds at a moment, and where that came from.

    Attributes:
        status (str): :data:`READING`, :data:`FORECAST` or :data:`MISSING`
        value (float or None): the value; None only where the status is :data:`MISSING`
        issued (float or None): unix seconds the data was produced: a reading's own timestamp,
            or the latest a forecast can have been made, its slot's start less its lead. A
            forecast is made at most one slot before that. None for a published value, whose
            making is not recorded, and for a missing one
        lead (int or None): the forecast's lead in hours, :data:`PUBLISHED_LEAD` for a published
            value; None for a reading or a missing one
        reaches (float or None): unix seconds the data that exists covers up to, for a missing
            value; None where there is none at all, and for a value that is not missing
    """

    status: str
    value: float | None = None
    issued: float | None = None
    lead: int | None = None
    reaches: float | None = None

    @property
    def found(self):
        """Return whether the moment was covered.

        Returns:
            bool: True for a reading or a forecast
        """
        return self.status != MISSING


def value_at(moment, now, reading=None, max_age=None, forecasts=None):
    """Return what a field holds at a moment, from the freshest data that covers it.

    Returns a missing value rather than raising, because how far the data reaches is still
    worth knowing: a caller tells the two apart by ``status``.

    Args:
        moment (float): unix seconds the value is wanted for
        now (float): unix seconds the question is asked at: only data that existed then counts
        reading (tuple or None): the field's newest reading at or before ``now``, as
            ``(unix seconds, value)``; None where there is none
        max_age (float or None): the oldest a reading may be at ``moment`` and still cover it,
            in seconds; None where any reading does
        forecasts (dict or None): lead hours -> ``(unix seconds, value)`` slots, oldest first,
            as :func:`toinflux.lookahead.stored_forecasts` reads them, with
            :data:`PUBLISHED_LEAD` for published values

    Returns:
        Value: the value and its provenance, or a missing one
    """
    series = _known(forecasts or {}, now)
    if reading is not None and moment <= now and _covers(reading, moment, max_age):
        return Value(READING, float(reading[1]), issued=float(reading[0]))
    found = forecast_value(series, moment) if series else None
    if found is not None:
        value, chosen = found
        return Value(FORECAST, float(value), issued=_issued(series[chosen], moment, chosen), lead=chosen)
    return Value(MISSING, reaches=_reaches(reading, max_age, now, series))


def _covers(reading, moment, max_age):
    stamp = float(reading[0])
    return stamp <= moment and (max_age is None or moment - stamp <= max_age)


def _known(forecasts, now):
    """Return the forecast slots that existed at ``now``, by lead.

    A slot ``s`` of lead ``L`` is written by a collection at ``c``, the first slot at or after
    ``c + L`` (:func:`toinflux.influx.forecast_slots`), so ``c`` lies within one slot before
    ``s - L``. A slot counts as known where it could have been written by ``now``: every slot a
    live read finds, and in a replay at most one slot more than was. Published values count as
    known whenever they are stored.

    Args:
        forecasts (dict): lead hours -> slots, oldest first
        now (float): unix seconds

    Returns:
        dict: lead hours -> the known slots, a lead with none left out
    """
    known = {}
    for lead, points in forecasts.items():
        if lead == PUBLISHED_LEAD:
            kept = list(points)
        else:
            spacing = forecast_spacing(points) or 0.0
            kept = [(stamp, value) for stamp, value in points if stamp - lead * 3600.0 - spacing < now]
        if kept:
            known[lead] = kept
    return known


def _issued(points, moment, lead):
    if lead == PUBLISHED_LEAD:
        return None
    # The slot read is the last one starting at or before the moment, which a short gap
    # read across also starts from.
    starts = [stamp for stamp, _ in points if stamp <= moment]
    return (starts[-1] if starts else points[0][0]) - lead * 3600.0


def _reaches(reading, max_age, now, series):
    ends = []
    if reading is not None:
        stamp = float(reading[0])
        ends.append(now if max_age is None else min(now, stamp + max_age))
    for points in series.values():
        end = forecast_reach(points)
        ends.append(points[-1][0] if end is None else end)
    return max(ends) if ends else None
