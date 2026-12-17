"""Turn a day of EL Retail intervals into the hours Home Assistant stores.

No Home Assistant imports, like `services.statistics`.

The original portal's reads count elapsed time from midnight. This portal's
chart labels each interval with a clock time instead, so the hours come from
the labels: whatever the portal puts on the day the clocks change, every
kilowatt-hour stays inside its own day and none is counted twice.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Mapping
from datetime import UTC, date, datetime, timedelta, tzinfo

from ..domain import IntervalDay, Intervals
from .statistics import HourlyBucket


def _hour_of(day: date, minute: int, occurrence: int, tz: tzinfo) -> datetime:
    """The UTC hour that the local clock hour holding `minute` is stored in.

    `occurrence` is 1 the second time a clock time comes round, on the day
    the clocks go back. A time skipped when they go forward lands in the
    hour after it.

    South Australia is half an hour off UTC's hours. Its local hours are
    moved to the next UTC hour whole, not split over two, because half an
    hour before midnight would otherwise share a row with half an hour after
    it, and importing either day would overwrite the other's half. Moving
    them forward keeps all of a day's hours inside that day.
    """
    local = datetime(day.year, day.month, day.day, minute // 60,
                     tzinfo=tz, fold=min(occurrence, 1))
    start = local.astimezone(UTC)
    floor = start.replace(minute=0, second=0, microsecond=0)
    return floor if floor == start else floor + timedelta(hours=1)


def _by_hour(day: date, points: Intervals, tz: tzinfo) -> dict[datetime, float]:
    seen: Counter[int] = Counter()
    hours: dict[datetime, float] = {}
    for minute, value in points:
        hour = _hour_of(day, minute, seen[minute], tz)
        seen[minute] += 1
        hours[hour] = hours.get(hour, 0.0) + value
    return hours


def _split(
    day: date, bands: Mapping[str, Intervals], tz: tzinfo
) -> dict[datetime, dict[str, float]]:
    """Each hour's values by band."""
    out: dict[datetime, dict[str, float]] = {}
    for band, points in bands.items():
        for hour, value in _by_hour(day, points, tz).items():
            out.setdefault(hour, {})[band] = round(value, 6)
    return out


def hourly_usage(day: IntervalDay, tz: tzinfo) -> tuple[HourlyBucket, ...]:
    """The day's electricity and cost by hour, oldest first.

    A day with usage but no cost at all hasn't been priced yet. Its hours
    are left without a cost, which is not the same as costing nothing.
    """
    energy = _split(day.day, day.energy, tz)
    cost = _split(day.day, day.cost, tz)
    priced = any(any(split.values()) for split in cost.values())
    return tuple(
        HourlyBucket(
            start=hour,
            register_id="",
            energy_kwh=round(sum(energy[hour].values()), 6),
            cost_aud=round(sum(cost.get(hour, {}).values()), 6) if priced else None,
            energy_by_tou=energy[hour],
            cost_by_tou=cost.get(hour, {}) if priced else {},
        )
        for hour in sorted(energy)
    )


def hourly_feed_in(day: IntervalDay, tz: tzinfo) -> tuple[HourlyBucket, ...]:
    """The day's solar export by hour, with the credit for it as its cost.

    Empty for a connection without solar, whose chart has no feed-in.
    """
    exported = _by_hour(day.day, day.feed_in, tz)
    credit = _by_hour(day.day, day.feed_in_credit, tz)
    priced = any(credit.values())
    return tuple(
        HourlyBucket(
            start=hour,
            register_id="",
            energy_kwh=round(exported[hour], 6),
            cost_aud=round(credit.get(hour, 0.0), 6) if priced else None,
        )
        for hour in sorted(exported)
    )
