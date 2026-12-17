"""EL Retail usage into real statistics, through a real recorder.

Only the HTTP GET is replaced; see `fake_el_retail_portal.py`.
"""

from __future__ import annotations

import logging
from datetime import UTC, date, datetime, timedelta
from itertools import pairwise
from unittest.mock import patch

import pytest
from fake_el_retail_portal import FEED_IN, SLOTS, Portal, feed_in_rate, portal_client
from homeassistant.components.recorder.statistics import statistics_during_period
from homeassistant.const import CONF_PASSWORD, CONF_USERNAME
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry
from pytest_homeassistant_custom_component.components.recorder.common import (
    async_wait_recording_done,
)

from custom_components.first_energy.api.exceptions import ApiError, AuthenticationError
from custom_components.first_energy.config_flow import FirstEnergyConfigFlow
from custom_components.first_energy.const import (
    CONF_ACCOUNT_ID,
    CONF_BACKFILL_CURSOR,
    CONF_BACKFILL_DONE,
    CONF_INCLUDE_GST,
    CONF_PORTAL,
    DOMAIN,
    PORTAL_EL_RETAIL,
    STAT_COMPENSATION,
    STAT_COST,
    STAT_ENERGY,
    STAT_RETURN,
    band_statistic_id,
    statistic_id,
)

NMI = "4000000001"
NUMBER = "9100001"
FIRST = date(2026, 10, 28)
LAST = date(2026, 12, 14)


@pytest.fixture(autouse=True)
async def brisbane(recorder_mock, hass: HomeAssistant, freezer, caplog):
    # The test harness logs every SQL statement, and these imports run to
    # hundreds of thousands of them.
    caplog.set_level(logging.WARNING, logger="sqlalchemy.engine")
    await hass.config.async_set_time_zone("Australia/Brisbane")
    freezer.move_to("2026-12-16 10:00:00+10:00")
    with patch(
        "custom_components.first_energy.el_retail_coordinator.BACKFILL_DELAY_SECONDS", 0
    ):
        yield


@pytest.fixture
def portal() -> Portal:
    portal = Portal()
    portal.fill(FIRST, LAST)
    return portal


async def start(hass: HomeAssistant, portal: Portal, **options) -> MockConfigEntry:
    entry = MockConfigEntry(
        domain=DOMAIN, version=1, minor_version=FirstEnergyConfigFlow.MINOR_VERSION,
        unique_id=f"{PORTAL_EL_RETAIL}_{NUMBER}", options=options,
        data={CONF_USERNAME: "user@example.com", CONF_PASSWORD: "hunter2",
              CONF_PORTAL: PORTAL_EL_RETAIL, CONF_ACCOUNT_ID: NUMBER},
    )
    entry.add_to_hass(hass)
    with patch("custom_components.first_energy.ElrClient", portal_client(portal)):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await settle(hass)
    return entry


async def settle(hass: HomeAssistant) -> None:
    await hass.async_block_till_done(wait_background_tasks=True)
    await async_wait_recording_done(hass)


async def poll(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    await entry.runtime_data.async_refresh()
    await settle(hass)


async def restart(hass: HomeAssistant, entry: MockConfigEntry, portal: Portal) -> None:
    """Reload the entry: a new coordinator, remembering only what is stored."""
    with patch("custom_components.first_energy.ElrClient", portal_client(portal)):
        assert await hass.config_entries.async_reload(entry.entry_id)
        await settle(hass)


async def rows(hass: HomeAssistant, stat_id: str) -> list[dict]:
    found = await hass.async_add_executor_job(
        statistics_during_period, hass, datetime(2000, 1, 1, tzinfo=UTC), None,
        {stat_id}, "hour", None, {"state", "sum"})
    return found.get(stat_id, [])


async def by_day(hass: HomeAssistant, stat_id: str) -> dict[date, float]:
    """Each local day's value, as the Energy dashboard works it out: from the sums."""
    out: dict[date, float] = {}
    previous = 0.0
    for row in await rows(hass, stat_id):
        day = dt_util.as_local(dt_util.utc_from_timestamp(row["start"])).date()
        out[day] = out.get(day, 0.0) + row["sum"] - previous
        previous = row["sum"]
    return out


async def assert_matches(hass: HomeAssistant, portal: Portal, *, gst: float = 1.0) -> None:
    """Every day stored is the portal's, for all four series, and no other day is."""
    energy = await by_day(hass, statistic_id(NMI, STAT_ENERGY))
    cost = await by_day(hass, statistic_id(NMI, STAT_COST))
    exported = await by_day(hass, statistic_id(NMI, STAT_RETURN))
    credit = await by_day(hass, statistic_id(NMI, STAT_COMPENSATION))
    assert set(energy) == set(portal.usage)
    for day in portal.usage:
        assert energy[day] == pytest.approx(portal.consumption(day, day)), day
        assert cost[day] == pytest.approx(portal.cost(day, day) * gst, abs=0.03), day
        assert exported[day] == pytest.approx(portal.day_total(day, FEED_IN, "USAGE")), day
        paid = sum(portal._export(day, m) * feed_in_rate(m // 60) for m in SLOTS)
        assert credit[day] == pytest.approx(paid, abs=0.03), day


class TestFirstImport:
    async def test_everything_is_imported(
        self, recorder_mock, enable_custom_integrations, hass: HomeAssistant, portal
    ):
        entry = await start(hass, portal)
        await assert_matches(hass, portal)
        assert entry.data[CONF_BACKFILL_DONE] is True
        assert CONF_BACKFILL_CURSOR not in entry.data
        # Each day was fetched once, recent or not.
        assert sorted(d for view, d in portal.asked if view == "day") == sorted(
            [*portal.usage, *portal.usage])

    async def test_recent_days_come_first(
        self, recorder_mock, enable_custom_integrations, hass: HomeAssistant, portal
    ):
        """Then the rest, oldest first."""
        await start(hass, portal)
        asked = portal.asked_days()
        assert asked[:7] == [*(LAST - timedelta(days=i) for i in range(5, -1, -1)), FIRST]

    async def test_bands_add_up_to_the_total(
        self, recorder_mock, enable_custom_integrations, hass: HomeAssistant, portal
    ):
        await start(hass, portal)
        for kind in (STAT_ENERGY, STAT_COST):
            total = (await rows(hass, statistic_id(NMI, kind)))[-1]["sum"]
            parts = [(await rows(hass, band_statistic_id(NMI, kind, band)))[-1]["sum"]
                     for band in ("Peak", "Shoulder", "Off Peak")]
            assert sum(parts) == pytest.approx(total)
            assert all(parts)

    async def test_without_solar_no_export_series_is_made(
        self, recorder_mock, enable_custom_integrations, hass: HomeAssistant, portal
    ):
        portal.solar = False
        await start(hass, portal)
        assert await rows(hass, statistic_id(NMI, STAT_ENERGY))
        assert not await rows(hass, statistic_id(NMI, STAT_RETURN))

    async def test_history_spans_years_and_stops_at_an_empty_one(
        self, recorder_mock, enable_custom_integrations, hass: HomeAssistant
    ):
        portal = Portal()
        portal.fill(date(2025, 12, 28), date(2026, 1, 4))
        portal.fill(date(2026, 12, 10), LAST)
        await start(hass, portal)
        await assert_matches(hass, portal)
        assert [d.year for view, d in portal.asked if view == "year"][-3:] == [2026, 2025, 2024]


class TestLaterPolls:
    async def test_nothing_new_fetches_no_days(
        self, recorder_mock, enable_custom_integrations, hass: HomeAssistant, portal
    ):
        entry = await start(hass, portal)
        portal.asked.clear()
        await poll(hass, entry)
        await restart(hass, entry, portal)
        assert portal.asked_days() == []

    async def test_weeks_of_late_readings_are_all_imported(
        self, recorder_mock, enable_custom_integrations, hass: HomeAssistant, freezer
    ):
        """The jump between the two captures: late November to mid December in a day."""
        portal = Portal()
        portal.fill(FIRST, date(2026, 11, 26))
        entry = await start(hass, portal)
        portal.fill(date(2026, 11, 27), date(2026, 12, 16))
        portal.asked.clear()
        freezer.move_to("2026-12-17 22:00:00+10:00")
        await poll(hass, entry)
        await assert_matches(hass, portal)
        assert portal.asked_days() == [
            date(2026, 11, 27) + timedelta(days=i) for i in range(20)]

    async def test_a_day_that_fills_in_or_is_corrected_is_imported_again(
        self, recorder_mock, enable_custom_integrations, hass: HomeAssistant, portal
    ):
        """Two separate days, with stored days between and after them."""
        entry = await start(hass, portal)
        portal.usage[date(2026, 11, 10)] = 0.3
        portal.usage[date(2026, 12, 1)] = 0.02
        portal.asked.clear()
        await poll(hass, entry)
        assert portal.asked_days() == [date(2026, 11, 10), date(2026, 12, 1)]
        await assert_matches(hass, portal)

    async def test_a_gap_filled_in_months_later(
        self, recorder_mock, enable_custom_integrations, hass: HomeAssistant, portal
    ):
        missing = date(2026, 10, 30)
        kwh = portal.usage.pop(missing)
        entry = await start(hass, portal)
        await assert_matches(hass, portal)

        portal.usage[missing] = kwh
        portal.asked.clear()
        await poll(hass, entry)
        assert portal.asked_days() == [missing]
        await assert_matches(hass, portal)

    async def test_months_away_are_caught_up(
        self, recorder_mock, enable_custom_integrations, hass: HomeAssistant, freezer, portal
    ):
        entry = await start(hass, portal)
        portal.fill(LAST + timedelta(days=1), date(2027, 2, 9))
        freezer.move_to("2027-02-10 10:00:00+10:00")
        await restart(hass, entry, portal)
        await assert_matches(hass, portal)

    async def test_a_day_priced_later_gets_its_cost(
        self, recorder_mock, enable_custom_integrations, hass: HomeAssistant, portal
    ):
        portal.priced = False
        entry = await start(hass, portal)
        assert not await rows(hass, statistic_id(NMI, STAT_COST))
        portal.priced = True
        await poll(hass, entry)
        cost = await by_day(hass, statistic_id(NMI, STAT_COST))
        assert cost[LAST] == pytest.approx(portal.cost(LAST, LAST), abs=0.02)


class TestFailures:
    async def test_history_resumes_where_it_stopped(
        self, recorder_mock, enable_custom_integrations, hass: HomeAssistant, portal
    ):
        broken = date(2026, 11, 20)
        portal.errors["day", broken] = ApiError(503, "down")
        entry = await start(hass, portal)
        assert CONF_BACKFILL_DONE not in entry.data
        stopped_at = date.fromisoformat(entry.data[CONF_BACKFILL_CURSOR])
        assert FIRST < stopped_at <= broken

        portal.errors.clear()
        portal.asked.clear()
        await restart(hass, entry, portal)
        assert portal.asked_days()[0] == stopped_at
        await assert_matches(hass, portal)
        assert entry.data[CONF_BACKFILL_DONE] is True

    async def test_one_unreadable_day_is_skipped(
        self, recorder_mock, enable_custom_integrations, hass: HomeAssistant, portal, caplog
    ):
        bad = date(2026, 10, 30)
        portal.unreadable_days.add(bad)
        entry = await start(hass, portal)
        assert entry.data[CONF_BACKFILL_DONE] is True
        assert f"Skipping {bad}" in caplog.text
        energy = await by_day(hass, statistic_id(NMI, STAT_ENERGY))
        assert set(portal.usage) - set(energy) == {bad}

    async def test_a_changed_api_stops_the_import_instead_of_passing_over_history(
        self, recorder_mock, enable_custom_integrations, hass: HomeAssistant, portal
    ):
        portal.unreadable_days.update(portal.usage)
        entry = await start(hass, portal)
        assert CONF_BACKFILL_DONE not in entry.data

    async def test_a_day_with_a_total_but_no_intervals_is_left_alone(
        self, recorder_mock, enable_custom_integrations, hass: HomeAssistant, portal
    ):
        """Writing its zeros would wipe good hours."""
        entry = await start(hass, portal)
        real = portal.day_chart

        def empty(day, mode):
            portal_usage, portal.usage = portal.usage, {}
            try:
                return real(day, mode)
            finally:
                portal.usage = portal_usage

        before = await by_day(hass, statistic_id(NMI, STAT_ENERGY))
        portal.usage[LAST] = 0.2
        with patch.object(portal, "day_chart", empty):
            await poll(hass, entry)
        assert await by_day(hass, statistic_id(NMI, STAT_ENERGY)) == before
        await poll(hass, entry)
        await assert_matches(hass, portal)

    async def test_a_refused_login_asks_for_the_password(
        self, recorder_mock, enable_custom_integrations, hass: HomeAssistant, portal
    ):
        portal.errors["day", date(2026, 11, 1)] = AuthenticationError(401, "no")
        entry = await start(hass, portal)
        assert [f["context"]["source"] for f in hass.config_entries.flow.async_progress()] == [
            "reauth"]
        assert CONF_BACKFILL_DONE not in entry.data


class TestGst:
    async def test_is_added_to_costs_but_not_to_the_feed_in_credit(
        self, recorder_mock, enable_custom_integrations, hass: HomeAssistant, portal
    ):
        await start(hass, portal, **{CONF_INCLUDE_GST: True})
        await assert_matches(hass, portal, gst=1.1)

    async def test_turning_it_on_rewrites_every_day(
        self, recorder_mock, enable_custom_integrations, hass: HomeAssistant, portal
    ):
        entry = await start(hass, portal)
        result = await hass.config_entries.options.async_init(entry.entry_id)
        with patch("custom_components.first_energy.ElrClient", portal_client(portal)):
            await hass.config_entries.options.async_configure(
                result["flow_id"], {CONF_INCLUDE_GST: True})
            await settle(hass)
        await assert_matches(hass, portal, gst=1.1)

    async def test_with_it_on_nothing_new_still_fetches_no_days(
        self, recorder_mock, enable_custom_integrations, hass: HomeAssistant, portal
    ):
        entry = await start(hass, portal, **{CONF_INCLUDE_GST: True})
        portal.asked.clear()
        await restart(hass, entry, portal)
        assert portal.asked_days() == []


async def test_running_totals_never_fall(
    recorder_mock, enable_custom_integrations, hass: HomeAssistant, portal
):
    entry = await start(hass, portal)
    portal.usage[date(2026, 11, 10)] = 0.3
    await poll(hass, entry)
    for kind in (STAT_ENERGY, STAT_COST, STAT_RETURN, STAT_COMPENSATION):
        sums = [r["sum"] for r in await rows(hass, statistic_id(NMI, kind))]
        assert all(b >= a - 1e-9 for a, b in pairwise(sums)), kind
