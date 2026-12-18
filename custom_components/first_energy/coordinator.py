"""Polling coordinator and historical backfill."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Sequence
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryError
from homeassistant.helpers.start import async_at_started
from homeassistant.util import dt as dt_util

from .api import FirstEnergyClient
from .base_coordinator import PortalCoordinator, async_call_api, next_unpaid
from .const import DOMAIN, GST_MULTIPLIER, MAX_BACKFILL_DAYS, ROLLING_WINDOW_DAYS
from .domain import Account, Invoice, Plan, ServicePoint, UsageDay, plan_on
from .services.statistics import (
    add_daily_charge,
    bucket_hourly,
    combine_registers,
    scale_costs,
)
from .statistics import async_import_buckets

_LOGGER = logging.getLogger(__name__)


@dataclass(slots=True)
class FirstEnergyData:
    """What the sensors read. Statistics go to the recorder, not here.

    The plans are not here: they outlive a failed poll, so the coordinator
    holds them itself. See `FirstEnergyCoordinator.plans`.
    """

    account: Account
    service_point: ServicePoint
    balance: Decimal | None = None
    invoices: tuple[Invoice, ...] = ()
    last_read_date: date | None = None
    hours_imported: int = 0

    @property
    def next_invoice(self) -> Invoice | None:
        return next_unpaid(self.invoices)


class FirstEnergyCoordinator(PortalCoordinator[FirstEnergyData]):
    """Polls a rolling window and keeps the Energy dashboard fed."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        client: FirstEnergyClient,
        account: Account,
    ) -> None:
        super().__init__(hass, entry, f"{DOMAIN} {account.account_number}")
        self.client = client
        self.account = account
        self._service_point: ServicePoint | None = None
        self._plans: tuple[Plan, ...] = ()
        self._backfill_task: asyncio.Task[None] | None = None
        # The rolling poll and the background backfill both write the same
        # statistics, and each write reads the stored total it continues
        # from. Interleaved, one would read a total the other is about to
        # rewrite.
        self._import_lock = asyncio.Lock()

    @property
    def plans(self) -> tuple[Plan, ...]:
        """The plans as last fetched, kept through polls that fail.

        The tariff sensors work out the price from these and the clock, and
        imports read the supply charge from them. Neither needs 1st Energy
        to be reachable, only to have answered once.

        There is no age limit. A plan carries its own dates, and nothing is
        priced from it after it ends. Within them it is what 1st Energy last
        said, which is almost always still right, since rates change rarely
        and with notice. A limit would only swap that price for no price,
        and no price is worse for anything costing energy by it: Home
        Assistant's energy cost sensors charge the whole gap at the price in
        force when it returns. The plans are held in memory only, so a reload
        or restart fetches them again.
        """
        return self._plans

    async def _async_setup(self) -> None:
        """One-off discovery, run before the first refresh."""
        if not self.account.service_point_ids:
            # Permanent: retrying setup would only fail the same way.
            raise ConfigEntryError(
                f"Account {self.account.account_number} has no electricity connection")
        if len(self.account.service_point_ids) > 1:
            _LOGGER.warning(
                "Account %s has %d electricity connections; only the first (%s) is "
                "imported",
                self.account.account_number,
                len(self.account.service_point_ids),
                self.account.service_point_ids[0],
            )
        self._service_point = await self._call(
            self.client.async_get_service_point(self.account.service_point_ids[0])
        )
        _LOGGER.debug(
            "Discovered NMI %s in %s (%s)",
            self._service_point.nmi,
            self._service_point.jurisdiction_code,
            self._service_point.timezone_name,
        )

    async def _async_poll(self) -> FirstEnergyData:
        service_point = self._service_point
        assert service_point is not None  # _async_setup guarantees this

        # Fetched first and kept even if a later request fails, so the
        # tariff sensors get a new plan as soon as 1st Energy publishes it.
        self._plans = await self._call(self.client.async_get_plans(self.account.account_id))
        balance = await self._call(self.client.async_get_balance(self.account.account_id))
        invoices = await self._call(self.client.async_get_invoices(self.account.account_id))

        # Meter data lags about a day, so "today" is never available. Ask for a
        # rolling window rather than a single day: re-importing hours we already
        # hold is free, and it silently repairs anything a failed poll missed.
        newest = dt_util.now().date() - timedelta(days=1)
        oldest = newest - timedelta(days=ROLLING_WINDOW_DAYS - 1)
        days = await self._call(
            self.client.async_get_usage(service_point.service_point_id, oldest, newest)
        )

        if self.hass.is_running:
            async with self._import_lock:
                hours = await self._async_import(service_point, days)
        else:
            self._import_after_start(service_point, days)
            hours = 0

        self._maybe_start_backfill(service_point)

        return FirstEnergyData(
            account=self.account,
            service_point=service_point,
            balance=balance,
            invoices=invoices,
            last_read_date=days[-1].read_date if days else None,
            hours_imported=hours,
        )

    def _import_after_start(
        self, service_point: ServicePoint, days: Sequence[UsageDay]
    ) -> None:
        """Import once Home Assistant has started, not during setup.

        The recorder holds its queue until startup finishes, and an import
        waits for the recorder to commit. Run from setup, that wait lasts
        until Home Assistant gives up on the integration and cancels it.
        """
        async def _import(_hass: HomeAssistant) -> None:
            async with self._import_lock:
                await self._async_import(service_point, days)

        self.config_entry.async_on_unload(async_at_started(self.hass, _import))

    async def _async_import(
        self, service_point: ServicePoint, days: Sequence[UsageDay]
    ) -> int:
        """Bucket the consumption registers, sum them per hour, and write.

        A removed register can still report reads for the period it was
        live, a meter can carry a controlled-load register beside the
        general one, and a smart meter also reports reactive energy. Only
        CURRENT import registers count, and they are summed into the
        meter's single series. The plan's daily supply charge is added to
        the cost, which the reads leave out, and GST if the option is on.
        """
        if not days:
            return 0
        tz = ZoneInfo(service_point.timezone_name)
        active = {r.register_id for r in service_point.consumption_registers}
        if not active:
            # Nothing to filter on, rather than a meter with no live
            # register: dropping every read would empty the dashboard.
            _LOGGER.warning(
                "No CURRENT consumption register listed for NMI %s; "
                "importing every register",
                service_point.nmi,
            )
        result = bucket_hourly(days, tz, registers=active or None)
        for warning in result.warnings:
            _LOGGER.info("Interval count anomaly: %s", warning)
        buckets = add_daily_charge(
            combine_registers(result.buckets), tz, self._supply_charge)
        if self.include_gst:
            buckets = scale_costs(buckets, float(GST_MULTIPLIER))
        return await async_import_buckets(
            self.hass,
            service_point.nmi,
            buckets,
            display_name=f"1st Energy {service_point.nmi}",
        )

    def _supply_charge(self, day: date) -> float | None:
        """The daily supply charge in force on `day`, if a plan covers it."""
        plan = plan_on(self._plans, day)
        charge = plan.daily_supply_charge(day) if plan else None
        return float(charge) if charge is not None else None

    def _maybe_start_backfill(self, service_point: ServicePoint) -> None:
        """Start the history backfill unless it is done, running or backing off."""
        if self._backfill_task is not None and not self._backfill_task.done():
            return
        if not self._backfill_due():
            return
        self._backfill_task = self.config_entry.async_create_background_task(
            self.hass, self._async_backfill(service_point), f"{DOMAIN}_backfill"
        )

    def _history_start(self, newest: date) -> date:
        """First day worth asking for: the account's creation, within the cap."""
        floor = newest - timedelta(days=MAX_BACKFILL_DAYS)
        created = self.account.creation_date
        return max(created, floor) if created else floor

    async def _async_backfill(self, service_point: ServicePoint) -> None:
        """Import the history once, in the background. See `_async_run_backfill`."""
        await self._async_run_backfill(
            service_point.nmi, lambda: self._async_walk_history(service_point))

    async def _async_walk_history(self, service_point: ServicePoint) -> int:
        """Import history oldest first, each chunk as it arrives."""
        newest = dt_util.now().date() - timedelta(days=1)
        oldest = self._history_start(newest)
        if cursor := self._backfill_cursor:
            oldest = max(oldest, cursor)
        _LOGGER.info(
            "Backfilling history for NMI %s from %s", service_point.nmi, oldest
        )

        hours = 0
        async for _, window_end, days in self.client.async_iter_usage_range(
            service_point.service_point_id, oldest, newest
        ):
            async with self._import_lock:
                hours += await self._async_import(service_point, days)
            self._save_backfill_cursor(window_end)
        return hours

    async def _call[T](self, awaitable: Awaitable[T]) -> T:
        return await async_call_api(awaitable)
