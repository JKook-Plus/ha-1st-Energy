"""EL Retail accounts in a real Home Assistant: the config flow and the sensors.

The client is replaced at the point the integration constructs it, and
answers from the fixtures. Everything above it, the flow, the coordinator
and the entities, is the real code. Fixture order is load-bearing, as in
`test_config_flow.py`: `recorder_mock` before `hass`.
"""

from __future__ import annotations

from datetime import date
from unittest.mock import AsyncMock, patch

import pytest
from conftest import load
from fake_el_retail_portal import Portal, portal_client
from homeassistant import config_entries
from homeassistant.const import CONF_PASSWORD, CONF_USERNAME
from homeassistant.core import HomeAssistant, State
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.first_energy.api.el_retail_parsers import parse_accounts
from custom_components.first_energy.api.exceptions import ApiError, AuthenticationError
from custom_components.first_energy.config_flow import FirstEnergyConfigFlow
from custom_components.first_energy.const import (
    CONF_ACCOUNT_ID,
    CONF_BACKFILL_DONE,
    CONF_PORTAL,
    DOMAIN,
    PORTAL_EL_RETAIL,
)

NUMBER = "9100001"
UNIQUE_ID = f"{PORTAL_EL_RETAIL}_{NUMBER}"
CREDENTIALS = {CONF_USERNAME: "user@example.com", CONF_PASSWORD: "hunter2"}


@pytest.fixture
def portal() -> Portal:
    """Readings from October to part way through December 2026."""
    portal = Portal()
    portal.fill(date(2026, 10, 1), date(2026, 12, 14))
    return portal


@pytest.fixture(autouse=True)
def no_import():
    """These tests are about the sensors; `test_el_retail_import.py` has the import."""
    with patch(
        "custom_components.first_energy.el_retail_coordinator.ElrCoordinator"
        "._maybe_start_import"
    ):
        yield


async def setup_entry(hass: HomeAssistant, portal: Portal) -> MockConfigEntry:
    entry = MockConfigEntry(
        domain=DOMAIN, version=1, minor_version=FirstEnergyConfigFlow.MINOR_VERSION,
        unique_id=UNIQUE_ID,
        data={**CREDENTIALS, CONF_PORTAL: PORTAL_EL_RETAIL, CONF_ACCOUNT_ID: NUMBER,
              CONF_BACKFILL_DONE: True},
    )
    entry.add_to_hass(hass)
    with patch("custom_components.first_energy.ElrClient", portal_client(portal)):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    return entry


def state(hass: HomeAssistant, key: str) -> State:
    entity_id = er.async_get(hass).async_get_entity_id("sensor", DOMAIN, f"{UNIQUE_ID}_{key}")
    assert entity_id is not None, key
    found = hass.states.get(entity_id)
    assert found is not None, entity_id
    return found


class TestSensors:
    async def test_balance_and_next_bill(
        self, recorder_mock, enable_custom_integrations, hass: HomeAssistant, freezer, portal
    ):
        freezer.move_to("2026-12-16 10:00:00+11:00")
        await setup_entry(hass, portal)

        assert state(hass, "balance").state == "212.34"
        assert state(hass, "balance").attributes["unit_of_measurement"] == "AUD"
        assert state(hass, "overdue_amount").state == "0.0"
        assert state(hass, "next_invoice_amount").state == "212.34"
        assert state(hass, "next_invoice_due").state == "2026-12-24"
        assert state(hass, "nmi").state == "4000000001"

    async def test_a_month_still_being_read_is_not_the_last_full_one(
        self, recorder_mock, enable_custom_integrations, hass: HomeAssistant, freezer, portal
    ):
        freezer.move_to("2026-12-16 10:00:00+11:00")
        await setup_entry(hass, portal)

        usage = state(hass, "latest_month_usage")
        assert usage.attributes["month"] == "2026-11"
        assert set(usage.attributes["bands"]) == {"Peak", "Shoulder", "Off Peak"}
        assert float(usage.state) == pytest.approx(
            portal.consumption(date(2026, 11, 1), date(2026, 11, 30)), abs=0.01)
        assert usage.attributes["unit_of_measurement"] == "kWh"
        assert state(hass, "latest_month_feed_in").attributes["month"] == "2026-11"
        assert state(hass, "last_read_date").state == "2026-12-14"

    async def test_readings_that_stop_part_way_through_last_month(
        self, recorder_mock, enable_custom_integrations, hass: HomeAssistant, freezer
    ):
        """What the first capture showed: 16 December, with readings to late November."""
        portal = Portal()
        portal.fill(date(2026, 10, 1), date(2026, 11, 26))
        freezer.move_to("2026-12-16 10:00:00+11:00")
        await setup_entry(hass, portal)

        assert state(hass, "latest_month_usage").attributes["month"] == "2026-10"
        assert state(hass, "last_read_date").state == "2026-11-26"

    async def test_a_month_with_its_end_missing_is_not_full(
        self, recorder_mock, enable_custom_integrations, hass: HomeAssistant, freezer
    ):
        """Readings stopped on 3 November and came back on 1 December."""
        portal = Portal()
        portal.fill(date(2026, 10, 1), date(2026, 11, 3))
        portal.fill(date(2026, 12, 1), date(2026, 12, 14))
        freezer.move_to("2026-12-16 10:00:00+11:00")
        await setup_entry(hass, portal)

        assert state(hass, "latest_month_usage").attributes["month"] == "2026-10"
        assert state(hass, "last_read_date").state == "2026-12-14"

    async def test_early_january_shows_december(
        self, recorder_mock, enable_custom_integrations, hass: HomeAssistant, freezer
    ):
        portal = Portal()
        portal.fill(date(2026, 10, 1), date(2027, 1, 3))
        freezer.move_to("2027-01-05 10:00:00+11:00")
        await setup_entry(hass, portal)

        assert state(hass, "latest_month_usage").attributes["month"] == "2026-12"
        assert state(hass, "last_read_date").state == "2027-01-03"

    async def test_readings_older_than_last_month_still_give_the_last_day(
        self, recorder_mock, enable_custom_integrations, hass: HomeAssistant, freezer
    ):
        portal = Portal()
        portal.fill(date(2026, 8, 1), date(2026, 9, 10))
        freezer.move_to("2026-12-16 10:00:00+11:00")
        await setup_entry(hass, portal)
        assert state(hass, "last_read_date").state == "2026-09-10"
        assert state(hass, "latest_month_usage").attributes["month"] == "2026-08"

    async def test_an_account_with_no_readings_yet(
        self, recorder_mock, enable_custom_integrations, hass: HomeAssistant
    ):
        await setup_entry(hass, Portal())
        assert state(hass, "last_read_date").state == "unknown"
        assert state(hass, "latest_month_usage").state == "unknown"
        assert state(hass, "balance").state == "212.34"

    async def test_a_refused_request_for_last_year_means_no_readings_then(
        self, recorder_mock, enable_custom_integrations, hass: HomeAssistant, freezer, portal
    ):
        freezer.move_to("2026-12-16 10:00:00+11:00")
        portal.errors["year", date(2025, 1, 1)] = ApiError(400, "no such year")
        await setup_entry(hass, portal)
        assert state(hass, "latest_month_usage").attributes["month"] == "2026-11"

    async def test_no_original_portal_sensors_are_created(
        self, recorder_mock, enable_custom_integrations, hass: HomeAssistant, portal
    ):
        entry = await setup_entry(hass, portal)
        keys = {
            e.unique_id.removeprefix(f"{UNIQUE_ID}_")
            for e in er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id)
        }
        assert keys == {
            "balance", "overdue_amount", "next_invoice_amount", "next_invoice_due",
            "last_read_date", "latest_month_usage", "latest_month_feed_in", "nmi",
        }

    async def test_has_the_gst_option(
        self, recorder_mock, enable_custom_integrations, hass: HomeAssistant, portal
    ):
        entry = await setup_entry(hass, portal)
        assert FirstEnergyConfigFlow.async_supports_options_flow(entry)

    async def test_the_nmi_survives_a_failed_poll(
        self, recorder_mock, enable_custom_integrations, hass: HomeAssistant, freezer, portal
    ):
        freezer.move_to("2026-12-16 10:00:00+11:00")
        entry = await setup_entry(hass, portal)
        portal.errors["year", date(2026, 1, 1)] = ApiError(503, "down")
        await entry.runtime_data.async_refresh()
        await hass.async_block_till_done()
        assert state(hass, "balance").state == "unavailable"
        assert state(hass, "nmi").state == "4000000001"


def patch_flow_client(*, validate_error: Exception | None = None):
    """Patch the EL Retail client the flow builds, keeping the flow itself real."""
    return patch.multiple(
        "custom_components.first_energy.config_flow.ElrClient",
        async_validate_credentials=AsyncMock(side_effect=validate_error),
        async_get_accounts=AsyncMock(return_value=tuple(
            a.as_account() for a in parse_accounts(load("elr_accounts")))),
    )


class TestConfigFlow:
    async def test_el_retail_account_is_added(
        self, recorder_mock, enable_custom_integrations, hass: HomeAssistant
    ):
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": config_entries.SOURCE_USER})
        with patch_flow_client(), patch(
            "custom_components.first_energy.async_setup_entry", return_value=True
        ), patch("custom_components.first_energy.config_flow.FirstEnergyClient") as original:
            result = await hass.config_entries.flow.async_configure(
                result["flow_id"], {**CREDENTIALS, CONF_PORTAL: PORTAL_EL_RETAIL})

        assert result["type"] is FlowResultType.CREATE_ENTRY
        assert result["title"] == f"1st Energy {NUMBER}"
        assert result["data"][CONF_PORTAL] == PORTAL_EL_RETAIL
        assert result["data"][CONF_ACCOUNT_ID] == NUMBER
        assert result["result"].unique_id == UNIQUE_ID
        # The password never goes to the other portal.
        original.assert_not_called()

    async def test_wrong_password(
        self, recorder_mock, enable_custom_integrations, hass: HomeAssistant
    ):
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": config_entries.SOURCE_USER})
        with patch_flow_client(validate_error=AuthenticationError(401, "nope")):
            result = await hass.config_entries.flow.async_configure(
                result["flow_id"], {**CREDENTIALS, CONF_PORTAL: PORTAL_EL_RETAIL})
        assert result["type"] is FlowResultType.FORM
        assert result["errors"] == {"base": "invalid_auth"}

    async def test_reauth_signs_in_at_the_same_portal(
        self, recorder_mock, enable_custom_integrations, hass: HomeAssistant
    ):
        entry = MockConfigEntry(
            domain=DOMAIN, unique_id=UNIQUE_ID,
            data={**CREDENTIALS, CONF_PORTAL: PORTAL_EL_RETAIL, CONF_ACCOUNT_ID: NUMBER},
        )
        entry.add_to_hass(hass)
        result = await entry.start_reauth_flow(hass)

        with patch_flow_client(), patch(
            "custom_components.first_energy.async_setup_entry", return_value=True
        ), patch("custom_components.first_energy.config_flow.FirstEnergyClient") as original:
            result = await hass.config_entries.flow.async_configure(
                result["flow_id"], {CONF_PASSWORD: "new-password"})

        assert result["reason"] == "reauth_successful"
        assert entry.data[CONF_PASSWORD] == "new-password"
        original.assert_not_called()
