"""Polling, and the statistics import, for accounts on the EL Retail platform.

Readings don't arrive on this portal a day at a time. They can be weeks
behind and then catch up all at once, so re-reading a fixed number of recent
days would miss some. Each poll instead asks for the portal's own totals and
compares them with what is stored: by day for this month and last, and by
month before that. Only a day that is missing or has changed is then fetched
in full.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import date, timedelta
from itertools import batched

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryError
from homeassistant.util import dt as dt_util

from .api import ApiError, AuthenticationError, ElrClient, FirstEnergyError, ParseError
from .api.client import BACKFILL_DELAY_SECONDS
from .base_coordinator import PortalCoordinator, async_call_api, next_unpaid
from .const import (
    CONF_BACKFILL_DONE,
    DOMAIN,
    GST_MULTIPLIER,
    MAX_BACKFILL_DAYS,
    PORTAL_EL_RETAIL,
    ROLLING_WINDOW_DAYS,
    STAT_COST,
    STAT_ENERGY,
    STAT_RETURN,
    statistic_id,
)
from .domain import (
    DayTotals,
    ElrAccount,
    ElrFinancials,
    ElrService,
    IntervalDay,
    Invoice,
    MonthlyUsage,
    next_month,
    previous_month,
)
from .services.el_retail import hourly_feed_in, hourly_usage
from .services.statistics import scale_costs
from .statistics import async_import_buckets, async_import_feed_in, async_stored_days

_LOGGER = logging.getLogger(__name__)

# Days fetched between writes, which is also how much a failure can lose. A
# write has to move the running total of every later hour already stored, so
# many small ones cost far more than a few large ones.
CHUNK_DAYS = 31

# How far a day's stored total may sit from the portal's before the day is
# imported again. Energy is reported to the watt-hour. Each interval's cost is
# rounded to a hundredth of a cent, so a day of them can differ from the day's
# own total by a cent or so.
ENERGY_TOLERANCE_KWH = 0.005
COST_TOLERANCE_AUD = 0.02


@dataclass(slots=True)
class ElrData:
    """What the EL Retail sensors read. Statistics go to the recorder, not here."""

    account: ElrAccount
    service: ElrService
    financials: ElrFinancials
    invoices: tuple[Invoice, ...] = ()
    months: tuple[MonthlyUsage, ...] = ()
    last_read_date: date | None = None

    @property
    def next_invoice(self) -> Invoice | None:
        return next_unpaid(self.invoices)

    @property
    def last_full_month(self) -> MonthlyUsage | None:
        """The most recent month the portal has readings to the end of.

        Not simply last month: readings can be weeks behind, and a month they
        stop part way through shows a total that is short.
        """
        if self.last_read_date is None:
            return None
        full = [m for m in self.months if m.has_data and m.last_day <= self.last_read_date]
        return max(full, key=lambda m: m.month) if full else None


class ElrCoordinator(PortalCoordinator[ElrData]):
    """Polls one EL Retail account and keeps the Energy dashboard fed."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        client: ElrClient,
        account: ElrAccount,
    ) -> None:
        super().__init__(
            hass, entry, f"{DOMAIN} {PORTAL_EL_RETAIL} {account.account_number}")
        self.client = client
        self.account = account
        self._service: ElrService | None = None
        # The chart's times are the meter's local time and the API doesn't
        # say which that is. Home Assistant is nearly always in the same
        # place as the meter it is reading.
        self._tz = dt_util.get_default_time_zone()
        # One task does the recent days and then the history, so two imports
        # never read and write the same running totals at once.
        self._import_task: asyncio.Task[None] | None = None
        # The portal's totals for each day imported, and each older month
        # checked, since startup. One whose intervals don't add up to its
        # total would otherwise look changed, and be fetched again, on
        # every poll.
        self._imported: dict[date, DayTotals] = {}
        self._checked: dict[date, MonthlyUsage] = {}

    @property
    def unique_id_prefix(self) -> str:
        """Keeps these ids apart from an original-portal account's."""
        return f"{PORTAL_EL_RETAIL}_{self.account.account_number}"

    @property
    def service(self) -> ElrService:
        assert self._service is not None  # _async_setup guarantees this
        return self._service

    @property
    def meter_id(self) -> str:
        """What the statistics are keyed on: the NMI, as for the other portal."""
        return self.service.nmi or self.service.utility_account_id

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

    async def _async_poll(self) -> ElrData:
        number = self.account.account_number
        financials = await async_call_api(self.client.async_get_financials(number))
        invoices = await async_call_api(self.client.async_get_invoices(number))

        today = dt_util.now().date()
        # Last year as well: early in this one, the last full month is there.
        months = await async_call_api(self._async_past_year(today.year - 1)) + await async_call_api(
            self.client.async_get_monthly_usage(
                self.service.utility_account_id, today.year))
        window_start = previous_month(today)
        days = await self._async_recent_days(months, window_start)

        self._maybe_start_import(
            [d for d in days if d.day >= window_start],
            [m for m in months if m.has_data and m.month < window_start],
            today,
        )

        return ElrData(
            account=self.account,
            service=self.service,
            financials=financials,
            invoices=invoices,
            months=months,
            last_read_date=days[-1].day if days else None,
        )

    async def _async_past_year(self, year: int) -> tuple[MonthlyUsage, ...]:
        """A past year by month, or nothing if the portal has no chart for it.

        How it answers for a year before the account existed isn't known. A
        refusal of the request is read as that, not as a failure.
        """
        try:
            return await self.client.async_get_monthly_usage(
                self.service.utility_account_id, year)
        except AuthenticationError:
            raise
        except ApiError as err:
            if err.status not in (400, 404):
                raise
            _LOGGER.debug("No usage chart for %s: HTTP %s", year, err.status)
            return ()

    async def _async_recent_days(
        self, months: Iterable[MonthlyUsage], window_start: date
    ) -> list[DayTotals]:
        """Days with readings, oldest first, for the months worth checking.

        Those are the months from `window_start` on, and always the latest
        one with any readings, whose last day is how far the meter data goes.
        """
        with_data = [m.month for m in months if m.has_data]
        wanted = [m for m in with_data if m >= window_start] or with_data[-1:]
        days: list[DayTotals] = []
        for month in wanted:
            totals = await async_call_api(self.client.async_get_daily_totals(
                self.service.utility_account_id, month))
            days.extend(d for d in totals if d.has_data)
        return days

    # --------------------------------------------------------------- import

    def _maybe_start_import(
        self,
        recent: Sequence[DayTotals],
        older: Sequence[MonthlyUsage],
        today: date,
    ) -> None:
        """Import in the background, unless the last import is still going.

        Never inside the poll: setup waits for the first one, and catching up
        on weeks of late readings is two requests for every day.
        """
        if self._import_task is not None and not self._import_task.done():
            _LOGGER.debug("Still importing usage for %s", self.meter_id)
            return
        self._import_task = self.config_entry.async_create_background_task(
            self.hass, self._async_import_usage(recent, older, today),
            f"{DOMAIN}_import")

    async def _async_import_usage(
        self,
        recent: Sequence[DayTotals],
        older: Sequence[MonthlyUsage],
        today: date,
    ) -> None:
        """Bring stored days up to date, then import any history not yet walked.

        Until the history has been walked, only the last few days are done
        here. They give the dashboard something to show straight away, and
        the walk covers the rest in order.
        """
        if not self.config_entry.data.get(CONF_BACKFILL_DONE):
            recent, older = recent[-ROLLING_WINDOW_DAYS:], ()
        try:
            await self._async_import_days(await self._async_outdated(recent, older))
        except AuthenticationError:
            _LOGGER.warning("Importing usage for %s needs the password again", self.meter_id)
            self.config_entry.async_start_reauth(self.hass)
            return
        except FirstEnergyError as err:
            _LOGGER.warning(
                "Could not import recent usage for %s, trying again at the next poll: %s",
                self.meter_id, err)
            return
        except Exception:
            # Nothing waits on this task, so it has to report its own faults.
            _LOGGER.exception("Unexpected error importing usage for %s", self.meter_id)
            return
        self._checked.update({m.month: m for m in older})

        if self._backfill_due():
            await self._async_run_backfill(
                self.meter_id, lambda: self._async_walk_history(today))

    async def _async_outdated(
        self, recent: Sequence[DayTotals], older: Sequence[MonthlyUsage]
    ) -> list[DayTotals]:
        """The days whose stored totals aren't the portal's, oldest first."""
        older = [m for m in older if self._checked.get(m.month) != m]
        since = min([*(m.month for m in older), *(d.day for d in recent)], default=None)
        if since is None:
            return []
        energy, feed_in, cost = [
            await async_stored_days(
                self.hass, statistic_id(self.meter_id, kind), since, self._tz)
            for kind in (STAT_ENERGY, STAT_RETURN, STAT_COST)
        ]
        gst = float(GST_MULTIPLIER) if self.include_gst else 1.0

        def month_matches(month: MonthlyUsage) -> bool:
            def total(stored: dict[date, float]) -> float:
                return sum(v for d, v in stored.items() if month.month <= d <= month.last_day)

            return (
                abs(total(energy) - month.consumption_kwh) <= ENERGY_TOLERANCE_KWH
                and abs(total(feed_in) - (month.feed_in_kwh or 0.0)) <= ENERGY_TOLERANCE_KWH
            )

        def matches(day: DayTotals) -> bool:
            return (
                day.day in energy
                and abs(energy[day.day] - day.consumption_kwh) <= ENERGY_TOLERANCE_KWH
                and abs(feed_in.get(day.day, 0.0) - day.feed_in_kwh) <= ENERGY_TOLERANCE_KWH
                and abs(cost.get(day.day, 0.0) / gst - day.cost_aud) <= COST_TOLERANCE_AUD
            )

        days: list[DayTotals] = []
        for month in older:
            if not month_matches(month):
                _LOGGER.debug("Usage for %s has changed, checking its days", month.month)
                days.extend(d for d in await self.client.async_get_daily_totals(
                    self.service.utility_account_id, month.month) if d.has_data)
        days.extend(recent)
        return [d for d in days if self._imported.get(d.day) != d and not matches(d)]

    async def _async_import_days(self, days: Sequence[DayTotals]) -> int:
        """Fetch and write each day, a few at a time. Returns the hours written."""
        hours = 0
        for number, chunk in enumerate(batched(days, CHUNK_DAYS, strict=False)):
            fetched = await self._async_fetch(chunk, pause_first=number > 0)
            hours += await self._async_write(fetched)
            self._imported.update({d.day: d for d in chunk if d.day in fetched})
        return hours

    async def _async_fetch(
        self, days: Sequence[DayTotals], *, pause_first: bool
    ) -> dict[date, IntervalDay]:
        """Each day's intervals, leaving out any that can't be used.

        One odd day must not hold up every day after it, so it is skipped
        with a warning. If none of several can be read it is the API that has
        changed, and the import stops instead of passing over the history.
        """
        fetched: dict[date, IntervalDay] = {}
        error: ParseError | None = None
        for i, day in enumerate(days):
            if i or pause_first:
                await asyncio.sleep(BACKFILL_DELAY_SECONDS)
            try:
                intervals = await self.client.async_get_interval_day(
                    self.service.utility_account_id, day.day)
            except ParseError as err:
                _LOGGER.warning("Skipping %s for %s: %s", day.day, self.meter_id, err)
                error = err
                continue
            if not (intervals.consumption_kwh or intervals.feed_in_kwh):
                # Writing it would replace good hours with zeros.
                _LOGGER.debug("No intervals yet for %s, which has a total", day.day)
                continue
            fetched[day.day] = intervals
        if error is not None and not fetched and len(days) > 1:
            raise error
        return fetched

    async def _async_write(self, days: dict[date, IntervalDay]) -> int:
        """Write the days' usage, cost, solar export and feed-in credit."""
        usage = [b for day in days.values() for b in hourly_usage(day, self._tz)]
        feed_in = [b for day in days.values() for b in hourly_feed_in(day, self._tz)]
        if self.include_gst:
            # Only what is charged. A household isn't paid GST for feed-in.
            usage = list(scale_costs(usage, float(GST_MULTIPLIER)))
        name = f"1st Energy {self.meter_id}"
        await async_import_feed_in(self.hass, self.meter_id, feed_in, display_name=name)
        return await async_import_buckets(self.hass, self.meter_id, usage, display_name=name)

    # -------------------------------------------------------------- history

    async def _async_walk_history(self, today: date) -> int:
        """Import every day with readings, oldest first."""
        start = self._backfill_cursor or await self._async_first_month(today)
        if start is None:
            return 0
        _LOGGER.info("Importing history for NMI %s from %s", self.meter_id, start)

        hours = 0
        month = start.replace(day=1)
        while month <= today:
            totals = await self.client.async_get_daily_totals(
                self.service.utility_account_id, month)
            hours += await self._async_import_days(
                [d for d in totals
                 if d.has_data and d.day >= start and self._imported.get(d.day) != d])
            month = next_month(month)
            self._save_backfill_cursor(month - timedelta(days=1))
            await asyncio.sleep(BACKFILL_DELAY_SECONDS)
        return hours

    async def _async_first_month(self, today: date) -> date | None:
        """The earliest month with readings.

        The API doesn't say when the account started, so step back a year at
        a time until one has nothing in it.
        """
        first: date | None = None
        oldest_year = (today - timedelta(days=MAX_BACKFILL_DAYS)).year
        for year in range(today.year, oldest_year - 1, -1):
            months = await self._async_past_year(year)
            with_data = [m.month for m in months if m.has_data]
            if with_data:
                first = with_data[0]
            elif year < today.year:
                break
        return first
