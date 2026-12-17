"""EL Retail accounts in a real Home Assistant: the config flow and the sensors.

The client is replaced at the point the integration constructs it, and
answers from the fixtures. Everything above it, the flow, the coordinator
and the entities, is the real code. Fixture order is load-bearing, as in
`test_config_flow.py`: `recorder_mock` before `hass`.
"""

from __future__ import annotations

from typing import Any, ClassVar
from unittest.mock import AsyncMock, patch

from conftest import load
from homeassistant import config_entries
from homeassistant.const import CONF_PASSWORD, CONF_USERNAME
from homeassistant.core import HomeAssistant, State
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.first_energy.api.el_retail_parsers import (
    parse_accounts,
    parse_financials,
    parse_invoices,
    parse_usage_chart,
)
from custom_components.first_energy.api.exceptions import AuthenticationError
from custom_components.first_energy.config_flow import FirstEnergyConfigFlow
from custom_components.first_energy.const import (
    CONF_ACCOUNT_ID,
    CONF_PORTAL,
    DOMAIN,
    PORTAL_EL_RETAIL,
)

NUMBER = "9100001"
UNIQUE_ID = f"{PORTAL_EL_RETAIL}_{NUMBER}"
CREDENTIALS = {CONF_USERNAME: "user@example.com", CONF_PASSWORD: "hunter2"}


class FakeElrClient:
    """Enough of `ElrClient` for a full setup, answering from the fixtures."""

    # Years asked for, in order, across every instance.
    years: ClassVar[list[int]] = []
    # Which year's chart has billed months; any other year is unbilled.
    billed_year: ClassVar[int] = 2026

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        pass

    async def async_validate_credentials(self) -> None:
        return None

    async def async_get_elr_accounts(self):
        return parse_accounts(load("elr_accounts"))

    async def async_get_accounts(self):
        return tuple(a.as_account() for a in await self.async_get_elr_accounts())

    async def async_get_financials(self, account_number):
        return parse_financials(load("elr_financials"))

    async def async_get_invoices(self, account_number):
        return parse_invoices(load("elr_transactions"))

    async def async_get_monthly_usage(self, utility_account_id, year):
        self.years.append(year)
        name = "elr_usage_chart" if year == self.billed_year else "elr_usage_chart_unbilled"
        return parse_usage_chart(load(name), year)


async def setup_entry(hass: HomeAssistant) -> MockConfigEntry:
    entry = MockConfigEntry(
        domain=DOMAIN, version=1, minor_version=FirstEnergyConfigFlow.MINOR_VERSION,
        unique_id=UNIQUE_ID,
        data={**CREDENTIALS, CONF_PORTAL: PORTAL_EL_RETAIL, CONF_ACCOUNT_ID: NUMBER},
    )
    entry.add_to_hass(hass)
    with patch("custom_components.first_energy.ElrClient", FakeElrClient):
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
        self, recorder_mock, enable_custom_integrations, hass: HomeAssistant, freezer
    ):
        freezer.move_to("2026-12-16 10:00:00+11:00")
        await setup_entry(hass)

        assert state(hass, "balance").state == "212.34"
        assert state(hass, "balance").attributes["unit_of_measurement"] == "AUD"
        assert state(hass, "overdue_amount").state == "0.0"
        assert state(hass, "next_invoice_amount").state == "212.34"
        assert state(hass, "next_invoice_due").state == "2026-12-24"
        assert state(hass, "nmi").state == "4000000001"

    async def test_latest_month_is_the_latest_billed_one(
        self, recorder_mock, enable_custom_integrations, hass: HomeAssistant, freezer
    ):
        """December shows as zero until it is billed, so November is the latest."""
        freezer.move_to("2026-12-16 10:00:00+11:00")
        FakeElrClient.years.clear()
        await setup_entry(hass)

        usage = state(hass, "latest_month_usage")
        assert usage.attributes["month"] == "2026-11"
        assert set(usage.attributes["bands"]) == {"Peak", "Shoulder", "Off Peak"}
        assert float(usage.state) == round(sum(usage.attributes["bands"].values()), 3)
        assert usage.attributes["unit_of_measurement"] == "kWh"
        assert state(hass, "latest_month_feed_in").attributes["month"] == "2026-11"
        assert FakeElrClient.years == [2026]

    async def test_early_january_falls_back_to_last_year(
        self, recorder_mock, enable_custom_integrations, hass: HomeAssistant, freezer
    ):
        freezer.move_to("2027-01-05 10:00:00+11:00")
        FakeElrClient.years.clear()
        await setup_entry(hass)

        assert state(hass, "latest_month_usage").attributes["month"] == "2026-11"
        assert FakeElrClient.years == [2027, 2026]

    async def test_no_original_portal_sensors_are_created(
        self, recorder_mock, enable_custom_integrations, hass: HomeAssistant
    ):
        entry = await setup_entry(hass)
        keys = {
            e.unique_id.removeprefix(f"{UNIQUE_ID}_")
            for e in er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id)
        }
        assert keys == {
            "balance", "overdue_amount", "next_invoice_amount", "next_invoice_due",
            "latest_month_usage", "latest_month_feed_in", "nmi",
        }

    async def test_has_no_options(
        self, recorder_mock, enable_custom_integrations, hass: HomeAssistant
    ):
        """The GST option changes imported costs, and EL Retail imports none."""
        entry = await setup_entry(hass)
        assert not FirstEnergyConfigFlow.async_supports_options_flow(entry)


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
