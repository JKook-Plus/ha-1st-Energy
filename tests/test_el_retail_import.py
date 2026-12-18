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
from homeassistant.const import CONF_PASSWORD, CONF_USERNAME, EVENT_HOMEASSISTANT_STARTED
from homeassistant.core import CoreState, HomeAssistant
from homeassistant.helpers import issue_registry as ir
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
    UPDATE_INTERVAL,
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
    with (
        patch("custom_components.first_energy.el_retail_coordinator.BACKFILL_DELAY_SECONDS", 0),
        patch("custom_components.first_energy.el_retail_coordinator.RETRY_DELAY_SECONDS", 0),
    ):
        yield


@pytest.fixture
def portal() -> Portal:
    """Readings in three months, with a gap to keep the tests quick."""
    portal = Portal()
    portal.fill(FIRST, date(2026, 11, 12))
    portal.fill(date(2026, 12, 1), LAST)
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


async def poll(hass: HomeAssistant, entry: MockConfigEntry, freezer=None, times: int = 1) -> None:
    """Poll now or, given `freezer`, when the next poll is due."""
    for _ in range(times):
        if freezer is not None:
            freezer.tick(UPDATE_INTERVAL + timedelta(seconds=5))
        await entry.runtime_data.async_refresh()
        await settle(hass)


def issue(hass: HomeAssistant, entry: MockConfigEntry) -> ir.IssueEntry | None:
    return ir.async_get(hass).async_get_issue(DOMAIN, f"backfill_failing_{entry.entry_id}")


async def stored_days(hass: HomeAssistant) -> set[date]:
    return set(await by_day(hass, statistic_id(NMI, STAT_ENERGY)))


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
        years = [d.year for view, d in portal.asked if view == "year"]
        assert list(dict.fromkeys(years[-6:])) == [2026, 2025, 2024]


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
        await assert_matches(hass, portal)

    async def test_new_rates_for_a_past_month_rewrite_only_its_days(
        self, recorder_mock, enable_custom_integrations, hass: HomeAssistant, portal
    ):
        entry = await start(hass, portal)
        portal.rate_changes = {date(2026, 10, 30): 1.2, date(2026, 11, 1): 1.0}
        portal.asked.clear()
        await poll(hass, entry)
        assert portal.asked_days() == [date(2026, 10, 30), date(2026, 10, 31)]
        await assert_matches(hass, portal)

    @pytest.mark.parametrize("day", [date(2026, 10, 30), date(2026, 12, 1)])
    async def test_a_change_to_the_solar_export_alone(
        self, recorder_mock, enable_custom_integrations, hass: HomeAssistant, portal, day
    ):
        entry = await start(hass, portal)
        portal.solar_share[day] = 0.8
        portal.asked.clear()
        await poll(hass, entry)
        assert portal.asked_days() == [day]
        await assert_matches(hass, portal)


class TestOneBadDay:
    """It holds up neither the days after it nor, for long, itself."""

    @pytest.mark.parametrize("bad", [date(2026, 11, 9), LAST - timedelta(days=2)])
    @pytest.mark.parametrize("fault", ["refused", "unreadable", "empty"])
    async def test_is_passed_over_and_imported_once_it_can_be(
        self, recorder_mock, enable_custom_integrations, hass: HomeAssistant, freezer, portal,
        caplog, bad, fault
    ):
        if fault == "refused":
            portal.errors["day", bad] = ApiError(500, "can't")
        else:
            getattr(portal, f"{fault}_days").add(bad)
        entry = await start(hass, portal)
        assert entry.data[CONF_BACKFILL_DONE] is True
        assert f"Skipping {bad}" in caplog.text
        assert set(portal.usage) - await stored_days(hass) == {bad}

        # Later days still arrive.
        portal.fill(LAST, LAST + timedelta(days=2))
        await poll(hass, entry, freezer)
        assert set(portal.usage) - await stored_days(hass) == {bad}

        portal.errors.clear()
        portal.unreadable_days.clear()
        portal.empty_days.clear()
        await poll(hass, entry, freezer, times=5)
        await assert_matches(hass, portal)
        assert issue(hass, entry) is None

    async def test_is_asked_for_less_and_less_often(
        self, recorder_mock, enable_custom_integrations, hass: HomeAssistant, freezer, portal
    ):
        bad = LAST - timedelta(days=2)
        portal.empty_days.add(bad)
        entry = await start(hass, portal)
        portal.asked.clear()
        fetches = []
        for _ in range(40):
            await poll(hass, entry, freezer)
            fetches.append(portal.asked.count(("day", bad)) // 2)
            portal.asked.clear()
        assert max(fetches) == 1
        assert sum(fetches) <= 6

    async def test_a_passing_error_costs_nothing(
        self, recorder_mock, enable_custom_integrations, hass: HomeAssistant, portal, caplog
    ):
        """The second time of asking works."""
        blip = date(2026, 11, 9)
        real = portal.answer

        def answer(path):
            if path.endswith("day=9&productType=POWER&viewInterval=day&viewMode=USAGE") and (
                not portal.asked.count(("day", blip))
            ):
                portal.asked.append(("day", blip))
                raise ApiError(503, "busy")
            return real(path)

        with patch.object(portal, "answer", answer):
            entry = await start(hass, portal)
        await assert_matches(hass, portal)
        assert entry.data[CONF_BACKFILL_DONE] is True
        assert "Skipping" not in caplog.text

    async def test_many_together_are_passed_over_too(
        self, recorder_mock, enable_custom_integrations, hass: HomeAssistant, portal
    ):
        """The portal still gives other days, so it isn't down."""
        bad = {date(2026, 11, 1) + timedelta(days=i) for i in range(8)}
        portal.empty_days |= bad
        entry = await start(hass, portal)
        assert entry.data[CONF_BACKFILL_DONE] is True
        assert set(portal.usage) - await stored_days(hass) == bad

    async def test_the_newest_days_do_not_hold_up_the_history(
        self, recorder_mock, enable_custom_integrations, hass: HomeAssistant, portal
    ):
        """At first there is no earlier day to tell that the portal works."""
        bad = {LAST - timedelta(days=i) for i in range(7)}
        portal.empty_days |= bad
        entry = await start(hass, portal)
        assert entry.data[CONF_BACKFILL_DONE] is True
        assert set(portal.usage) - await stored_days(hass) == bad

    async def test_after_a_restart_is_not_taken_for_an_outage(
        self, recorder_mock, enable_custom_integrations, hass: HomeAssistant, freezer, portal
    ):
        """No day has been read since, but the ones stored once could be."""
        entry = await start(hass, portal)
        new = LAST + timedelta(days=1)
        portal.fill(new, new)
        portal.empty_days.add(new)
        await restart(hass, entry, portal)
        assert entry.runtime_data._backfill_failures == 0
        assert set(portal.usage) - await stored_days(hass) == {new}

    async def test_a_day_without_intervals_keeps_the_hours_stored(
        self, recorder_mock, enable_custom_integrations, hass: HomeAssistant, freezer, portal
    ):
        """Writing its zeros would wipe good ones."""
        entry = await start(hass, portal)
        before = await by_day(hass, statistic_id(NMI, STAT_ENERGY))
        portal.usage[LAST] = 0.2
        portal.empty_days.add(LAST)
        await poll(hass, entry, freezer)
        assert await by_day(hass, statistic_id(NMI, STAT_ENERGY)) == before

        portal.empty_days.clear()
        await poll(hass, entry, freezer)
        await assert_matches(hass, portal)

    async def test_a_day_short_of_its_total_is_fetched_again(
        self, recorder_mock, enable_custom_integrations, hass: HomeAssistant, freezer, portal
    ):
        portal.half_days.add(LAST)
        entry = await start(hass, portal)
        energy = await by_day(hass, statistic_id(NMI, STAT_ENERGY))
        assert energy[LAST] == pytest.approx(portal.consumption(LAST, LAST) / 2)

        # The total doesn't change when the afternoon turns up.
        portal.half_days.clear()
        await poll(hass, entry, freezer, times=3)
        await assert_matches(hass, portal)


class TestOutages:
    async def test_history_resumes_where_it_stopped(
        self, recorder_mock, enable_custom_integrations, hass: HomeAssistant, freezer, portal
    ):
        portal.answers_left = 60
        entry = await start(hass, portal)
        assert CONF_BACKFILL_DONE not in entry.data
        stopped_at = date.fromisoformat(entry.data[CONF_BACKFILL_CURSOR])
        # What had been fetched is kept, up to there.
        recent = {LAST - timedelta(days=i) for i in range(6)}
        assert await stored_days(hass) == recent | {
            d for d in portal.usage if d < stopped_at}
        assert FIRST < stopped_at < min(recent)

        portal.answers_left = None
        portal.asked.clear()
        await poll(hass, entry, freezer, times=2)
        assert portal.asked_days()[0] == stopped_at
        assert not recent & set(portal.asked_days())
        await assert_matches(hass, portal)
        assert entry.data[CONF_BACKFILL_DONE] is True

    async def test_attempts_that_get_further_are_not_failures_in_a_row(
        self, recorder_mock, enable_custom_integrations, hass: HomeAssistant, freezer, portal
    ):
        portal.answers_left = 40
        entry = await start(hass, portal)
        for _ in range(12):
            if entry.data.get(CONF_BACKFILL_DONE):
                break
            portal.answers_left = 40
            await poll(hass, entry, freezer)
            assert entry.runtime_data._backfill_failures <= 1
        await assert_matches(hass, portal)
        assert entry.data[CONF_BACKFILL_DONE] is True

    async def test_a_refused_login_asks_for_the_password(
        self, recorder_mock, enable_custom_integrations, hass: HomeAssistant, portal
    ):
        portal.errors["day", date(2026, 11, 1)] = AuthenticationError(401, "no")
        entry = await start(hass, portal)
        assert [f["context"]["source"] for f in hass.config_entries.flow.async_progress()] == [
            "reauth"]
        assert CONF_BACKFILL_DONE not in entry.data
        assert entry.data[CONF_BACKFILL_CURSOR] == "2026-11-01"

    @pytest.mark.parametrize("fault", ["unreadable", "empty"])
    async def test_an_api_that_gives_no_days_raises_a_repair(
        self, recorder_mock, enable_custom_integrations, hass: HomeAssistant, freezer, portal,
        fault
    ):
        """It is not taken for a history of bad days, nor asked for all of them."""
        getattr(portal, f"{fault}_days").update(portal.usage)
        entry = await start(hass, portal)
        for _ in range(20):
            if issue(hass, entry):
                break
            portal.asked.clear()
            await poll(hass, entry, freezer)
            assert len(portal.asked_days()) <= 6
        assert CONF_BACKFILL_DONE not in entry.data
        assert issue(hass, entry).translation_key == "import_failing"

        getattr(portal, f"{fault}_days").clear()
        await poll(hass, entry, freezer, times=5)
        await assert_matches(hass, portal)
        assert issue(hass, entry) is None

    async def test_one_that_starts_after_the_history_is_done_does_too(
        self, recorder_mock, enable_custom_integrations, hass: HomeAssistant, freezer, portal
    ):
        entry = await start(hass, portal)
        portal.fill(LAST, LAST + timedelta(days=2))
        portal.unreadable_days.update(portal.usage)
        await poll(hass, entry, freezer, times=4)
        assert issue(hass, entry) is None
        await poll(hass, entry, freezer)
        assert issue(hass, entry).translation_placeholders["attempts"] == "5"

        portal.unreadable_days.clear()
        await poll(hass, entry, freezer)
        assert issue(hass, entry) is None
        await assert_matches(hass, portal)

    async def test_one_month_that_cannot_be_listed_does_not_hold_up_the_rest(
        self, recorder_mock, enable_custom_integrations, hass: HomeAssistant, freezer, portal
    ):
        october = date(2026, 10, 1)
        portal.errors["month", october] = ApiError(500, "can't")
        entry = await start(hass, portal)
        assert set(portal.usage) - await stored_days(hass) == {
            d for d in portal.usage if d.month == 10}
        assert CONF_BACKFILL_DONE not in entry.data

        portal.errors.clear()
        await poll(hass, entry, freezer, times=2)
        await assert_matches(hass, portal)
        assert entry.data[CONF_BACKFILL_DONE] is True

    async def test_nor_does_one_that_changed_and_cannot_be_listed(
        self, recorder_mock, enable_custom_integrations, hass: HomeAssistant, freezer, portal
    ):
        entry = await start(hass, portal)
        portal.usage[date(2026, 10, 30)] = 0.3
        portal.usage[LAST] = 0.3
        portal.errors["month", date(2026, 10, 1)] = ApiError(500, "can't")
        portal.asked.clear()
        await poll(hass, entry, freezer)
        assert portal.asked_days() == [LAST]

        portal.errors.clear()
        await poll(hass, entry, freezer)
        await assert_matches(hass, portal)

    async def test_an_interrupted_write_is_finished_later(
        self, recorder_mock, enable_custom_integrations, hass: HomeAssistant, freezer, portal
    ):
        """The bands are written before the totals that say a day is stored."""
        entry = await start(hass, portal)
        portal.fill(LAST, LAST + timedelta(days=1))
        with patch(
            "custom_components.first_energy.statistics._async_write_bands",
            side_effect=RuntimeError("stopped"),
        ):
            await poll(hass, entry, freezer)
        await poll(hass, entry, freezer)
        await assert_matches(hass, portal)
        total = (await rows(hass, statistic_id(NMI, STAT_ENERGY)))[-1]["sum"]
        bands = [(await rows(hass, band_statistic_id(NMI, STAT_ENERGY, b)))[-1]["sum"]
                 for b in ("Peak", "Shoulder", "Off Peak")]
        assert sum(bands) == pytest.approx(total)


class TestYearsWithoutAChart:
    """How the portal answers for one isn't known."""

    @pytest.mark.parametrize("status", [400, 403, 404, 500])
    async def test_before_the_account_was_opened(
        self, recorder_mock, enable_custom_integrations, hass: HomeAssistant, portal, status
    ):
        portal.errors["year", date(2025, 1, 1)] = ApiError(status, "no")
        entry = await start(hass, portal)
        await assert_matches(hass, portal)
        assert entry.data[CONF_BACKFILL_DONE] is True

    async def test_a_fault_is_not_taken_for_the_start_of_the_history(
        self, recorder_mock, enable_custom_integrations, hass: HomeAssistant, freezer
    ):
        """With readings from 1 January, there may well be more before them."""
        portal = Portal()
        portal.fill(date(2025, 12, 28), date(2026, 1, 4))
        portal.fill(date(2026, 12, 10), LAST)
        portal.errors["year", date(2025, 1, 1)] = ApiError(500, "down")
        entry = await start(hass, portal)
        assert CONF_BACKFILL_DONE not in entry.data
        portal.errors.clear()
        await poll(hass, entry, freezer, times=2)
        await assert_matches(hass, portal)

    async def test_unless_it_never_clears(
        self, recorder_mock, enable_custom_integrations, hass: HomeAssistant, freezer
    ):
        portal = Portal()
        portal.fill(date(2026, 1, 1), date(2026, 1, 4))
        portal.fill(date(2026, 12, 10), LAST)
        portal.errors["year", date(2025, 1, 1)] = ApiError(500, "no such year")
        entry = await start(hass, portal)
        await poll(hass, entry, freezer, times=5)
        await assert_matches(hass, portal)
        assert entry.data[CONF_BACKFILL_DONE] is True
        assert issue(hass, entry) is None

    async def test_a_new_year_before_its_first_reading(
        self, recorder_mock, enable_custom_integrations, hass: HomeAssistant, freezer, portal
    ):
        freezer.move_to("2027-01-05 10:00:00+10:00")
        portal.errors["year", date(2027, 1, 1)] = ApiError(404, "no")
        await start(hass, portal)
        await assert_matches(hass, portal)

    async def test_no_chart_for_either_year_is_a_failed_poll(
        self, recorder_mock, enable_custom_integrations, hass: HomeAssistant, portal
    ):
        entry = await start(hass, portal)
        portal.errors.update({("year", date(y, 1, 1)): ApiError(404, "no") for y in (2025, 2026)})
        await poll(hass, entry)
        assert not entry.runtime_data.last_update_success


async def test_an_older_month_that_never_quite_agrees_is_checked_once(
    recorder_mock, enable_custom_integrations, hass: HomeAssistant, freezer, portal
):
    entry = await start(hass, portal)
    real = portal.year_chart

    def off(year, mode):
        chart = real(year, mode)
        chart["series"][0]["data"][9]["value"] += 0.5
        return chart

    with patch.object(portal, "year_chart", off):
        portal.asked.clear()
        await poll(hass, entry, freezer, times=3)
    assert portal.asked.count(("month", date(2026, 10, 1))) == 2  # usage and cost
    assert portal.asked_days() == []


async def test_a_day_whose_cost_never_quite_agrees_is_rarely_fetched_again(
    recorder_mock, enable_custom_integrations, hass: HomeAssistant, freezer, portal
):
    entry = await start(hass, portal)
    real = portal.month_chart

    def off(month, mode):
        chart = real(month, mode)
        if mode == "COST" and month == date(2026, 12, 1):
            chart["series"][0]["data"][4]["value"] += 0.05
        return chart

    with patch.object(portal, "month_chart", off):
        portal.asked.clear()
        await poll(hass, entry, freezer, times=10)
    assert set(portal.asked_days()) == {date(2026, 12, 5)}
    assert portal.asked.count(("day", date(2026, 12, 5))) // 2 <= 4
    await assert_matches(hass, portal)


async def test_before_home_assistant_has_started(
    recorder_mock, enable_custom_integrations, hass: HomeAssistant, portal
):
    """Setup doesn't wait for the import, which the recorder may hold up until then."""
    hass.set_state(CoreState.starting)
    await start(hass, portal)
    hass.bus.async_fire(EVENT_HOMEASSISTANT_STARTED)
    hass.set_state(CoreState.running)
    await settle(hass)
    await assert_matches(hass, portal)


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
