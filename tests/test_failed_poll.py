"""A poll that fails: the tariff sensors carry on, and the poll is retried sooner.

1st Energy's servers sometimes fail for hours, or days. The price needs
none of them: it is worked out from the plan and the clock. It still went
unavailable with every other sensor until a poll worked again, so anything
costing energy by it froze, and then charged the whole gap at the rate in
force when the price came back.
"""

from __future__ import annotations

import functools
from dataclasses import replace
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from typing import Any
from unittest.mock import AsyncMock, patch
from zoneinfo import ZoneInfo

import pytest
from conftest import load
from fake_api import unreachable_url
from fake_client import ACCOUNT_ID, async_setup_integration, sensor_state
from homeassistant.config_entries import SOURCE_REAUTH, ConfigEntryState
from homeassistant.const import STATE_UNAVAILABLE
from homeassistant.core import HomeAssistant
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed,
)

from custom_components.first_energy.api import (
    AuthenticationError,
    FirstEnergyClient,
    FirstEnergyError,
)
from custom_components.first_energy.api.parsers import parse_plans
from custom_components.first_energy.const import (
    CONF_ACCOUNT_ID,
    CONF_BACKFILL_DONE,
    DOMAIN,
    RETRY_INTERVAL,
    UPDATE_INTERVAL,
)
from custom_components.first_energy.coordinator import FirstEnergyCoordinator
from custom_components.first_energy.domain import Plan
from custom_components.first_energy.sensor import DIAGNOSTIC_SENSORS, SENSORS

SYDNEY = ZoneInfo("Australia/Sydney")
# A Wednesday inside the fixture plan, whose shoulder rate (0.30) runs until
# 16:00, then peak (0.55) until 20:00, then shoulder again until 22:00.
DAY = date(2026, 8, 12)

# Every call a poll makes, which all fail when 1st Energy is down.
POLL_CALLS = ("async_get_plans", "async_get_balance", "async_get_invoices", "async_get_usage")
# What the client now raises for the fault of 16/12/2026, when 1st Energy's
# portal served the wrong certificate and signing in failed.
OUTAGE = FirstEnergyError(
    "sign-in failed: Cannot connect to host myaccount.1stenergy.com.au:443 "
    "ssl:True [SSLCertVerificationError: Hostname mismatch]"
)


def at(clock: str) -> datetime:
    return datetime.combine(DAY, time.fromisoformat(clock), tzinfo=SYDNEY)


def repriced(band: str, price: str) -> tuple[Plan, ...]:
    """The fixture's plans with one band's rate changed, as on a price rise."""
    plan = parse_plans(load("account_detail"))[0]
    periods = tuple(
        replace(period, rates=tuple(
            replace(rate, unit_price=Decimal(price)) if rate.band == band else rate
            for rate in period.rates))
        for period in plan.periods
    )
    return (replace(plan, periods=periods),)


@pytest.fixture
async def entry(recorder_mock, enable_custom_integrations, hass: HomeAssistant, freezer):
    freezer.move_to(at("15:59:00"))
    return await async_setup_integration(hass)


def coordinator_of(entry: MockConfigEntry) -> FirstEnergyCoordinator:
    coordinator: FirstEnergyCoordinator = entry.runtime_data
    return coordinator


def fail(entry: MockConfigEntry, *calls: str, error: Exception = OUTAGE) -> None:
    """Make these calls on the entry's fake client raise until `mend`."""
    client = coordinator_of(entry).client
    for name in calls:
        setattr(client, name, AsyncMock(side_effect=error))


def mend(entry: MockConfigEntry, *calls: str) -> None:
    client = coordinator_of(entry).client
    for name in calls:
        vars(client).pop(name, None)


async def poll(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    await coordinator_of(entry).async_refresh()
    await hass.async_block_till_done()


def price(hass: HomeAssistant) -> float:
    return float(sensor_state(hass, "current_price").state)


class TestTheTariffSensorsCarryOn:
    async def test_a_failed_poll_leaves_them_as_they_were(
        self, entry, hass: HomeAssistant
    ):
        fail(entry, *POLL_CALLS)
        await poll(hass, entry)

        assert not coordinator_of(entry).last_update_success
        # The failure did take effect: what the poll fetches is unavailable.
        assert sensor_state(hass, "balance").state == STATE_UNAVAILABLE
        assert price(hass) == pytest.approx(0.30)
        assert sensor_state(hass, "current_period").state == "shoulder"
        assert sensor_state(hass, "plan_end").state == "2027-06-25"

    async def test_they_still_change_with_the_period(
        self, entry, hass: HomeAssistant, freezer
    ):
        fail(entry, *POLL_CALLS)
        await poll(hass, entry)

        for clock, expected, band in (("16:00:00", 0.55, "peak"),
                                      ("20:00:00", 0.30, "shoulder"),
                                      ("22:00:00", 0.22, "off_peak")):
            freezer.move_to(at(clock))
            async_fire_time_changed(hass, at(clock))
            await hass.async_block_till_done()

            assert price(hass) == pytest.approx(expected), clock
            assert sensor_state(hass, "current_period").state == band, clock
        # Still down throughout: the retries in between failed too.
        assert sensor_state(hass, "balance").state == STATE_UNAVAILABLE

    async def test_everything_recovers_with_the_next_good_poll(
        self, entry, hass: HomeAssistant, freezer
    ):
        fail(entry, *POLL_CALLS)
        await poll(hass, entry)
        freezer.move_to(at("16:05:00"))
        mend(entry, *POLL_CALLS)
        await poll(hass, entry)

        assert coordinator_of(entry).last_update_success
        assert float(sensor_state(hass, "balance").state) == 0
        assert price(hass) == pytest.approx(0.55)
        assert sensor_state(hass, "current_period").state == "peak"

    async def test_a_new_plan_is_used_even_if_a_later_call_fails(
        self, entry, hass: HomeAssistant
    ):
        coordinator_of(entry).client.async_get_plans = AsyncMock(
            return_value=repriced("shoulder", "0.32"))
        fail(entry, "async_get_balance")
        await poll(hass, entry)

        assert not coordinator_of(entry).last_update_success
        assert price(hass) == pytest.approx(0.32)

    async def test_the_diagnostic_sensors_stay_available(
        self, entry, hass: HomeAssistant
    ):
        fail(entry, *POLL_CALLS)
        await poll(hass, entry)

        for description in DIAGNOSTIC_SENSORS:
            assert sensor_state(hass, description.key).state != STATE_UNAVAILABLE
        for description in SENSORS:
            assert sensor_state(hass, description.key).state == STATE_UNAVAILABLE

    async def test_a_rejected_password_still_asks_for_it_again(
        self, entry, hass: HomeAssistant
    ):
        fail(entry, *POLL_CALLS, error=AuthenticationError(401, "Unauthorized"))
        await poll(hass, entry)

        assert list(entry.async_get_active_flows(hass, {SOURCE_REAUTH}))
        # Home Assistant stops polling until then, so there is no retry.
        assert coordinator_of(entry).update_interval == UPDATE_INTERVAL
        assert price(hass) == pytest.approx(0.30)


class TestRetry:
    async def test_a_failed_poll_is_tried_again_after_the_retry_interval(
        self, entry, hass: HomeAssistant, freezer
    ):
        fail(entry, *POLL_CALLS)
        plans = coordinator_of(entry).client.async_get_plans
        await poll(hass, entry)
        assert plans.await_count == 1

        freezer.tick(RETRY_INTERVAL - timedelta(seconds=5))
        async_fire_time_changed(hass)
        await hass.async_block_till_done()
        assert plans.await_count == 1

        freezer.tick(timedelta(seconds=10))
        async_fire_time_changed(hass)
        await hass.async_block_till_done()
        assert plans.await_count == 2

    async def test_the_wait_doubles_up_to_the_poll_interval(
        self, entry, hass: HomeAssistant
    ):
        fail(entry, *POLL_CALLS)
        waits = []
        for _ in range(7):
            await poll(hass, entry)
            waits.append(coordinator_of(entry).update_interval)

        assert waits == [
            timedelta(minutes=15), timedelta(minutes=30), timedelta(hours=1),
            timedelta(hours=2), timedelta(hours=4), UPDATE_INTERVAL, UPDATE_INTERVAL,
        ]

    async def test_a_good_poll_starts_the_wait_again(
        self, entry, hass: HomeAssistant
    ):
        fail(entry, *POLL_CALLS)
        for _ in range(3):
            await poll(hass, entry)
        mend(entry, *POLL_CALLS)
        await poll(hass, entry)
        assert coordinator_of(entry).update_interval == UPDATE_INTERVAL

        fail(entry, *POLL_CALLS)
        await poll(hass, entry)
        assert coordinator_of(entry).update_interval == RETRY_INTERVAL


class TestSetupDuringAnOutage:
    async def test_it_is_retried_rather_than_failing_for_good(
        self, recorder_mock, enable_custom_integrations, hass: HomeAssistant,
        socket_enabled,
    ):
        """The real client this time, unable to connect to sign in.

        Its connection error used to escape as aiohttp's own, which Home
        Assistant treats as a broken integration and never retries.
        """
        url = unreachable_url()
        client: Any = functools.partial(FirstEnergyClient, api_base=url, portal_base=url)
        entry = MockConfigEntry(
            domain=DOMAIN, version=1, minor_version=6, unique_id=ACCOUNT_ID,
            data={"username": "user@example.com", "password": "hunter2",
                  CONF_ACCOUNT_ID: ACCOUNT_ID, CONF_BACKFILL_DONE: True},
        )
        entry.add_to_hass(hass)
        with patch("custom_components.first_energy.FirstEnergyClient", client):
            await hass.config_entries.async_setup(entry.entry_id)
            await hass.async_block_till_done()

        assert entry.state is ConfigEntryState.SETUP_RETRY
