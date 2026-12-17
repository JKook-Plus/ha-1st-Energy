"""Polling coordinator for accounts on the EL Retail platform.

The EL Retail API reports usage by month only, so there is nothing yet to
import into the Energy dashboard's hourly statistics. This coordinator feeds
sensors: the balance, the bills, and the latest month's usage.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryError
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator
from homeassistant.util import dt as dt_util

from .api import ElrClient
from .const import DOMAIN, PORTAL_EL_RETAIL, UPDATE_INTERVAL
from .coordinator import async_call_api, next_unpaid
from .domain import ElrAccount, ElrFinancials, ElrService, Invoice, MonthlyUsage

_LOGGER = logging.getLogger(__name__)


@dataclass(slots=True)
class ElrData:
    """What the EL Retail sensors read."""

    account: ElrAccount
    service: ElrService
    financials: ElrFinancials
    invoices: tuple[Invoice, ...] = ()
    months: tuple[MonthlyUsage, ...] = ()

    @property
    def next_invoice(self) -> Invoice | None:
        return next_unpaid(self.invoices)

    @property
    def latest_month(self) -> MonthlyUsage | None:
        """The most recent month with usage in it.

        Not simply last month: the chart shows a month as zero until it is
        billed, around ten days after it ends, and reporting that as no
        usage at all would be wrong.
        """
        with_data = [m for m in self.months if m.has_data]
        return max(with_data, key=lambda m: m.month) if with_data else None


class ElrCoordinator(DataUpdateCoordinator[ElrData]):
    """Polls the balance, bills and monthly usage of one EL Retail account."""

    config_entry: ConfigEntry

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        client: ElrClient,
        account: ElrAccount,
    ) -> None:
        super().__init__(
            hass,
            _LOGGER,
            name=f"{DOMAIN} {PORTAL_EL_RETAIL} {account.account_number}",
            update_interval=UPDATE_INTERVAL,
            config_entry=entry,
        )
        self.client = client
        self.account = account
        self._service: ElrService | None = None

    @property
    def unique_id_prefix(self) -> str:
        """Keeps these ids apart from an original-portal account's."""
        return f"{PORTAL_EL_RETAIL}_{self.account.account_number}"

    async def _async_setup(self) -> None:
        electricity = self.account.electricity
        if not electricity:
            # Permanent: retrying setup would only fail the same way.
            raise ConfigEntryError(
                f"Account {self.account.account_number} has no electricity connection")
        if len(electricity) > 1:
            _LOGGER.warning(
                "Account %s has %d electricity connections; only the first (%s) is used",
                self.account.account_number, len(electricity), electricity[0].nmi,
            )
        self._service = electricity[0]

    async def _async_update_data(self) -> ElrData:
        service = self._service
        assert service is not None  # _async_setup guarantees this
        number = self.account.account_number

        financials = await async_call_api(self.client.async_get_financials(number))
        invoices = await async_call_api(self.client.async_get_invoices(number))

        year = dt_util.now().year
        months = await async_call_api(
            self.client.async_get_monthly_usage(service.utility_account_id, year))
        if not any(m.has_data for m in months):
            # Early in January nothing this year is billed yet, and the
            # latest month with usage is last December.
            months = await async_call_api(
                self.client.async_get_monthly_usage(service.utility_account_id, year - 1)
            ) + months

        return ElrData(
            account=self.account,
            service=service,
            financials=financials,
            invoices=invoices,
            months=months,
        )
