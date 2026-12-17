"""Turning a day of clock-labelled intervals into UTC hours."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from fake_el_retail_portal import Portal

from custom_components.first_energy.api.el_retail_parsers import parse_interval_day
from custom_components.first_energy.domain import IntervalDay
from custom_components.first_energy.services.el_retail import hourly_feed_in, hourly_usage

BRISBANE = ZoneInfo("Australia/Brisbane")
SYDNEY = ZoneInfo("Australia/Sydney")
ADELAIDE = ZoneInfo("Australia/Adelaide")
DAY = date(2026, 12, 3)


def portal_day(day: date, *, priced: bool = True, solar: bool = True) -> IntervalDay:
    portal = Portal()
    portal.fill(day, day)
    portal.priced, portal.solar = priced, solar
    return parse_interval_day(portal.day_chart(day, "USAGE"), portal.day_chart(day, "COST"), day)


def local_midnight(day: date, tz: ZoneInfo) -> datetime:
    return datetime(day.year, day.month, day.day, tzinfo=tz).astimezone(UTC)


class TestUsage:
    def test_an_ordinary_day(self):
        buckets = hourly_usage(portal_day(DAY), BRISBANE)
        assert len(buckets) == 24
        assert buckets[0].start == datetime(2026, 12, 2, 14, tzinfo=UTC)
        assert all(b.energy_kwh == pytest.approx(1.2) for b in buckets)
        four_pm = buckets[16]
        assert four_pm.energy_by_tou == {"Peak": pytest.approx(1.2)}
        assert four_pm.cost_aud == pytest.approx(1.2 * 0.34)

    def test_bands_listed_as_zero_overnight_add_nothing(self):
        midnight = hourly_usage(portal_day(DAY), BRISBANE)[0]
        assert midnight.energy_by_tou == {
            "Peak": 0.0, "Shoulder": pytest.approx(1.2), "Off Peak": 0.0}
        assert midnight.energy_kwh == pytest.approx(1.2)

    def test_an_unpriced_day_has_no_cost_rather_than_a_free_one(self):
        buckets = hourly_usage(portal_day(DAY, priced=False), BRISBANE)
        assert all(b.cost_aud is None and not b.cost_by_tou for b in buckets)

    @pytest.mark.parametrize("day", [
        date(2026, 10, 4),  # forward: 2am to 3am doesn't exist
        date(2027, 4, 4),   # back: 2am to 3am happens twice
    ])
    @pytest.mark.parametrize("tz", [SYDNEY, ADELAIDE])
    def test_288_intervals_on_a_changeover_day_stay_inside_it(self, day, tz):
        """Whatever the portal draws, nothing is lost or lands in the next day."""
        buckets = hourly_usage(portal_day(day), tz)
        assert sum(b.energy_kwh for b in buckets) == pytest.approx(28.8)
        assert len({b.start for b in buckets}) == len(buckets)
        assert buckets[0].start >= local_midnight(day, tz)
        assert buckets[-1].start < local_midnight(day + timedelta(days=1), tz)

    def test_a_repeated_hour_is_kept_as_two(self):
        day = date(2027, 4, 4)
        hours = [0, 1, 2, 2, *range(3, 24)]
        points = tuple((h * 60 + m, 0.1) for h in hours for m in range(0, 60, 5))
        # The second 2am follows the first one whole, as the clock does.
        buckets = hourly_usage(IntervalDay(day=day, energy={"Anytime": points}), SYDNEY)
        assert len(buckets) == 25
        assert all(b.energy_kwh == pytest.approx(1.2) for b in buckets)

    def test_south_australian_days_never_share_an_hour(self):
        first = hourly_usage(portal_day(DAY), ADELAIDE)
        second = hourly_usage(portal_day(DAY + timedelta(days=1)), ADELAIDE)
        assert len(first) == len(second) == 24
        assert first[-1].start + timedelta(hours=1) == second[0].start
        assert second[0].start > local_midnight(DAY + timedelta(days=1), ADELAIDE)


class TestFeedIn:
    def test_export_and_its_credit(self):
        buckets = hourly_feed_in(portal_day(DAY), BRISBANE)
        assert len(buckets) == 24
        assert buckets[0].energy_kwh == 0.0
        assert buckets[9].energy_kwh == pytest.approx(0.6)
        assert buckets[9].cost_aud == pytest.approx(0.6 * 0.035, abs=1e-3)
        assert buckets[16].cost_aud == pytest.approx(0.6 * 0.1, abs=1e-3)

    def test_no_solar_is_no_series(self):
        assert hourly_feed_in(portal_day(DAY, solar=False), BRISBANE) == ()
