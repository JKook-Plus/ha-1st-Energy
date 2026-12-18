"""Polling, and the statistics import, for accounts on the EL Retail platform.

Readings don't arrive on this portal a day at a time. They can be weeks
behind and then catch up all at once, so re-reading a fixed number of recent
days would miss some. Each poll instead asks for the portal's own totals and
compares them with what is stored: by day for this month and last, and by
month before that. Only a day that is missing or has changed is then fetched
in full.

Nor can every day be relied on to be readable. One that isn't is passed over
and asked for again later, less often each time, so that it holds up neither
the days after it nor the portal.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Iterable, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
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
    UPDATE_INTERVAL,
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

# Days fetched between writes, which is also how much a restart can lose. A
# write has to move the running total of every later hour already stored, so
# many small ones cost far more than a few large ones.
CHUNK_DAYS = 31

# How far a stored total may sit from the portal's before the day is imported
# again. Energy is reported to the watt-hour. Each interval's cost is rounded
# to a hundredth of a cent, so a day of them can differ from the day's own
# total by a cent or so. A month over its tolerance only has its days checked.
ENERGY_TOLERANCE_KWH = 0.005
COST_TOLERANCE_AUD = 0.02
MONTH_COST_TOLERANCE_AUD = 0.1

# Before asking a second time for something that failed.
RETRY_DELAY_SECONDS = 15

# After this many unreadable days in a row, check whether the portal can still
# give a day it has given before. See `_async_fetch`.
UNREADABLE_IN_A_ROW = 3

# An unreadable day is asked for again at the next poll, then after twice as
# long each time, up to this.
MAX_REVISIT_WAIT = timedelta(days=7)


@dataclass(slots=True)
class ElrData:
    """What the EL Retail sensors read. Statistics go to the recorder, not here."""

    account: ElrAccount
    service: ElrService
    financials: ElrFinancials
    invoices: tuple[Invoice, ...] = ()
    last_read_date: date | None = None
    last_full_month: MonthlyUsage | None = None

    @property
    def next_invoice(self) -> Invoice | None:
        return next_unpaid(self.invoices)


def last_full_month(
    months: Iterable[MonthlyUsage], days: Sequence[DayTotals]
) -> MonthlyUsage | None:
    """The latest month with readings to its last day.

    Not simply last month: readings can be weeks behind, and a month they
    stop part way through shows a total that is short. `days` are the days
    with readings in the latest months, oldest first; a month before all of
    them is taken to be full.
    """
    if not days:
        return None
    read = {d.day for d in days}
    full = [m for m in months
            if m.has_data and (m.last_day in read or m.last_day < days[0].day)]
    return max(full, key=lambda m: m.month) if full else None


@dataclass(frozen=True, slots=True)
class _Stored:
    """What is stored for each day, with costs before GST."""

    energy: dict[date, float]
    feed_in: dict[date, float]
    cost: dict[date, float]

    def has_day(self, day: DayTotals) -> bool:
        """Whether the day is stored, and is what the portal says it is."""
        return (
            day.day in self.energy
            and abs(self.energy[day.day] - day.consumption_kwh) <= ENERGY_TOLERANCE_KWH
            and abs(self.feed_in.get(day.day, 0.0) - day.feed_in_kwh) <= ENERGY_TOLERANCE_KWH
            and abs(self.cost.get(day.day, 0.0) - day.cost_aud) <= COST_TOLERANCE_AUD
        )

    def has_month(self, month: MonthlyUsage) -> bool:
        """The same for a month, from its totals alone."""
        def total(stored: dict[date, float]) -> float:
            return sum(v for d, v in stored.items() if month.month <= d <= month.last_day)

        return (
            abs(total(self.energy) - month.consumption_kwh) <= ENERGY_TOLERANCE_KWH
            and abs(total(self.feed_in) - (month.feed_in_kwh or 0.0)) <= ENERGY_TOLERANCE_KWH
            and abs(total(self.cost) - month.cost_aud) <= MONTH_COST_TOLERANCE_AUD
        )


@dataclass(frozen=True, slots=True)
class _Visit:
    """When a day was last fetched in full, and what its totals were then.

    `wait` is how long to leave it before asking again. It is None if the
    day's intervals were all there, so only a change in its totals matters.
    """

    totals: DayTotals
    at: datetime
    wait: timedelta | None = None

    def is_over(self, now: datetime) -> bool:
        return self.wait is not None and now >= self.at + self.wait


def _is_refusal(err: FirstEnergyError) -> bool:
    """Whether the portal says there is no such thing, not that it has a fault."""
    return isinstance(err, ApiError) and err.status in (400, 404)


def _adds_up(intervals: IntervalDay, day: DayTotals) -> bool:
    """Whether a day's intervals come to its totals, within rounding."""
    return (
        abs(intervals.consumption_kwh - day.consumption_kwh) <= ENERGY_TOLERANCE_KWH
        and abs(intervals.feed_in_kwh - day.feed_in_kwh) <= ENERGY_TOLERANCE_KWH
        and abs(intervals.cost_aud - day.cost_aud) <= COST_TOLERANCE_AUD
    )


class ElrCoordinator(PortalCoordinator[ElrData]):
    """Polls one EL Retail account and keeps the Energy dashboard fed."""

    failing_issue = "import_failing"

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
        self._polled_at = dt_util.utcnow()
        # Past years' usage by month, as last fetched.
        self._past_years: dict[int, tuple[MonthlyUsage, ...]] = {}
        # What has been looked into since startup: each day fetched, and each
        # older month whose days were compared. Without these, one whose
        # figures never quite agree would be fetched again on every poll.
        self._visits: dict[date, _Visit] = {}
        self._checked: dict[date, MonthlyUsage] = {}
        # Days the portal has given in full, now or in an earlier import.
        self._readable: set[date] = set()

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
        self._polled_at = dt_util.utcnow()
        number = self.account.account_number
        financials = await async_call_api(self.client.async_get_financials(number))
        invoices = await async_call_api(self.client.async_get_invoices(number))

        today = dt_util.now().date()
        months = await async_call_api(self._async_months(today))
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
            last_read_date=days[-1].day if days else None,
            last_full_month=last_full_month(months, days),
        )

    async def _async_months(self, today: date) -> tuple[MonthlyUsage, ...]:
        """Last year and this one by month. Early in a year, both are needed.

        How the portal answers for a year with nothing in it isn't known:
        either the one before the account was opened, or a new one before
        its first reading. An error there must not stop the rest working.
        """
        last_year = today.year - 1
        try:
            self._past_years[last_year] = await self._async_year(last_year)
        except AuthenticationError:
            raise
        except FirstEnergyError as err:
            _LOGGER.info("Could not get usage for %s: %s", last_year, err)
        past = self._past_years.get(last_year, ())
        try:
            return past + await self._async_year(today.year)
        except FirstEnergyError as err:
            if not _is_refusal(err) or not any(m.has_data for m in past):
                raise
            _LOGGER.debug("No usage chart for %s yet: %s", today.year, err)
            return past

    async def _async_year(self, year: int) -> tuple[MonthlyUsage, ...]:
        return await self.client.async_get_monthly_usage(
            self.service.utility_account_id, year)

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
        history_done = bool(self.config_entry.data.get(CONF_BACKFILL_DONE))
        if not history_done:
            recent, older = recent[-ROLLING_WINDOW_DAYS:], ()
        try:
            await self._async_catch_up(recent, older)
        except AuthenticationError:
            _LOGGER.warning("Importing usage for %s needs the password again", self.meter_id)
            self.config_entry.async_start_reauth(self.hass)
            return
        except Exception as err:
            # Nothing waits on this task, so it has to report its own faults.
            _LOGGER.warning(
                "Could not import recent usage for %s, trying again at the next poll: %s",
                self.meter_id, err,
                exc_info=None if isinstance(err, FirstEnergyError) else err)
            if history_done:
                self._import_failed(self.meter_id, err)
        else:
            if history_done:
                self._import_worked()

        # Even if the recent days couldn't be read, older ones may be. If not,
        # the history import counts the failure.
        if not history_done and self._backfill_due():
            await self._async_run_backfill(
                self.meter_id, lambda: self._async_walk_history(today))

    async def _async_catch_up(
        self, recent: Sequence[DayTotals], older: Sequence[MonthlyUsage]
    ) -> None:
        """Import the days that are missing or aren't what the portal says."""
        older = [m for m in older if self._should_check(m)]
        since = min([*(m.month for m in older), *(d.day for d in recent)], default=None)
        if since is None:
            return
        stored = await self._async_stored(since)

        days: list[DayTotals] = []
        failure: FirstEnergyError | None = None
        checked: list[MonthlyUsage] = []
        for month in older:
            if not stored.has_month(month):
                _LOGGER.debug("Usage for %s has changed, checking its days", month.month)
                try:
                    days.extend(await self._async_month(month.month))
                except AuthenticationError:
                    raise
                except FirstEnergyError as err:
                    # Reported once everything else has been imported.
                    _LOGGER.warning("Could not check %s for %s: %s",
                                    month.month, self.meter_id, err)
                    failure = err
                    continue
            checked.append(month)
        days.extend(recent)

        outdated = [d for d in days if not stored.has_day(d)]
        self._readable |= stored.energy.keys() - {d.day for d in outdated}
        await self._async_import_days([d for d in outdated if self._should_fetch(d)])
        self._checked.update({m.month: m for m in checked})
        if failure is not None:
            raise failure

    def _should_check(self, month: MonthlyUsage) -> bool:
        """Whether to compare an older month: not if nothing can have changed."""
        return self._checked.get(month.month) != month or any(
            visit.is_over(self._polled_at) for day, visit in self._visits.items()
            if month.month <= day <= month.last_day)

    def _should_fetch(self, day: DayTotals) -> bool:
        """Whether to fetch a day: not if that was done, or is to wait."""
        visit = self._visits.get(day.day)
        return visit is None or visit.totals != day or visit.is_over(self._polled_at)

    async def _async_stored(self, since: date) -> _Stored:
        energy, feed_in, cost = [
            await async_stored_days(
                self.hass, statistic_id(self.meter_id, kind), since, self._tz)
            for kind in (STAT_ENERGY, STAT_RETURN, STAT_COST)
        ]
        if self.include_gst:
            cost = {day: aud / float(GST_MULTIPLIER) for day, aud in cost.items()}
        return _Stored(energy, feed_in, cost)

    async def _async_import_days(self, days: Sequence[DayTotals]) -> int:
        """Fetch and write each day, a few at a time. Returns the hours written."""
        hours = 0
        for chunk in batched(days, CHUNK_DAYS, strict=False):
            fetched, error = await self._async_fetch(chunk)
            hours += await self._async_write(fetched)
            for day in chunk:
                if day.day not in fetched:
                    continue
                if _adds_up(fetched[day.day], day):
                    self._visits[day.day] = _Visit(day, self._polled_at)
                else:
                    _LOGGER.debug("The intervals for %s don't add up to its total", day.day)
                    self._revisit(day)
            if error is not None:
                raise error
        return hours

    def _revisit(self, day: DayTotals) -> None:
        """Note to fetch a day again, waiting longer each time it comes to nothing."""
        visit = self._visits.get(day.day)
        wait = UPDATE_INTERVAL
        if visit is not None and visit.wait is not None and visit.totals == day:
            wait = min(visit.wait * 2, MAX_REVISIT_WAIT)
        self._visits[day.day] = _Visit(day, self._polled_at, wait)

    async def _async_fetch(
        self, days: Sequence[DayTotals]
    ) -> tuple[dict[date, IntervalDay], FirstEnergyError | None]:
        """Each day's intervals, and what stopped it if it didn't reach the end.

        One odd day must not hold up every day after it, so it is passed over
        with a warning. But if the portal is down, or the API has changed,
        passing over days would lose them. So unreadable days are only passed
        over once another day has been read after them: the next one that can
        be, or else one that was readable before.
        """
        fetched: dict[date, IntervalDay] = {}
        unreadable: dict[date, tuple[DayTotals, FirstEnergyError]] = {}

        def pass_over() -> None:
            for day, error in unreadable.values():
                _LOGGER.warning("Skipping %s for %s: %s", day.day, self.meter_id, error)
                self._revisit(day)
            unreadable.clear()

        for day in days:
            try:
                fetched[day.day] = await self._async_fetch_day(day.day)
            except AuthenticationError as err:
                return fetched, err
            except FirstEnergyError as err:
                self._readable.discard(day.day)
                unreadable[day.day] = day, err
                if len(unreadable) < UNREADABLE_IN_A_ROW:
                    continue
                if not await self._async_portal_works():
                    return fetched, err
            else:
                self._readable.add(day.day)
            pass_over()

        if unreadable and not await self._async_portal_works():
            return fetched, next(iter(unreadable.values()))[1]
        pass_over()
        return fetched, None

    async def _async_fetch_day(self, day: date) -> IntervalDay:
        """One day's intervals, which must hold something.

        Writing a day of zeros for one that has a total could replace good
        hours, so a day without intervals counts as one that can't be read.
        """
        await asyncio.sleep(BACKFILL_DELAY_SECONDS)
        intervals = await self._async_ask_twice(
            self.client.async_get_interval_day, self.service.utility_account_id, day)
        if not (intervals.consumption_kwh or intervals.feed_in_kwh):
            raise ParseError(f"no readings for {day}, which has a total")
        return intervals

    async def _async_ask_twice[**P, T](
        self, request: Callable[P, Awaitable[T]], *args: P.args, **kwargs: P.kwargs
    ) -> T:
        """Make a request again if it fails in a way that may have passed."""
        try:
            return await request(*args, **kwargs)
        except (AuthenticationError, ParseError):
            raise
        except FirstEnergyError as err:
            if _is_refusal(err):
                raise
            _LOGGER.debug("Asking again in %d seconds: %s", RETRY_DELAY_SECONDS, err)
        await asyncio.sleep(RETRY_DELAY_SECONDS)
        return await request(*args, **kwargs)

    async def _async_portal_works(self) -> bool:
        """Whether the portal can still give a day that it has given before."""
        day = max(self._readable, default=None)
        if day is None:
            return False
        try:
            await self._async_fetch_day(day)
        except FirstEnergyError as err:
            _LOGGER.debug("The portal can't give %s any more either: %s", day, err)
            return False
        return True

    async def _async_write(self, days: dict[date, IntervalDay]) -> int:
        """Write the days' usage, cost, solar export and feed-in credit."""
        usage = [b for day in days.values() for b in hourly_usage(day, self._tz)]
        feed_in = [b for day in days.values() for b in hourly_feed_in(day, self._tz)]
        if self.include_gst:
            # Only what is charged. A household isn't paid GST for feed-in.
            usage = list(scale_costs(usage, float(GST_MULTIPLIER)))
        name = f"1st Energy {self.meter_id}"
        # Feed-in first: a day counts as stored once its usage is.
        await async_import_feed_in(self.hass, self.meter_id, feed_in, display_name=name)
        return await async_import_buckets(self.hass, self.meter_id, usage, display_name=name)

    async def _async_month(self, month: date) -> list[DayTotals]:
        """The days with readings in a month."""
        totals = await self._async_ask_twice(
            self.client.async_get_daily_totals, self.service.utility_account_id, month)
        return [d for d in totals if d.has_data]

    # -------------------------------------------------------------- history

    async def _async_walk_history(self, today: date) -> int:
        """Import every day with readings, oldest first.

        Every day, stored or not: this is also how stored costs are rewritten
        with or without GST.
        """
        start = self._backfill_cursor or await self._async_first_month(today)
        if start is None:
            return 0
        _LOGGER.info("Importing history for NMI %s from %s", self.meter_id, start)

        hours = 0
        failure: FirstEnergyError | None = None
        month = start.replace(day=1)
        while month <= today:
            days: list[DayTotals] = []
            try:
                days = [d for d in await self._async_month(month)
                        if d.day >= start and self._should_fetch(d)]
                hours += await self._async_import_days(days)
            except FirstEnergyError as err:
                stopped_at = next((d.day for d in days if self._should_fetch(d)), month)
                if failure is None and stopped_at > start:
                    self._save_backfill_cursor(stopped_at - timedelta(days=1))
                if days or isinstance(err, AuthenticationError) or (
                    not await self._async_portal_works()
                ):
                    raise
                # Only this month's list of days can't be had. Import the rest
                # and come back for it: the cursor stays here until it works.
                _LOGGER.warning("Leaving %s for %s until later: %s", month, self.meter_id, err)
                failure = err
            month = next_month(month)
            if failure is None:
                self._save_backfill_cursor(month - timedelta(days=1))
            await asyncio.sleep(BACKFILL_DELAY_SECONDS)

        # Days passed over get one more try. After this only those since the
        # start of last year are compared with the portal.
        hours += await self._async_import_days(
            [v.totals for _, v in sorted(self._visits.items()) if v.wait is not None])
        if failure is not None:
            raise failure
        return hours

    async def _async_first_month(self, today: date) -> date | None:
        """The earliest month with readings.

        The API doesn't say when the account started, so step back a year at
        a time until one has nothing in it.
        """
        first: date | None = None
        oldest_year = (today - timedelta(days=MAX_BACKFILL_DAYS)).year
        for year in range(today.year, oldest_year - 1, -1):
            try:
                months = await self._async_ask_twice(self._async_year, year)
            except AuthenticationError:
                raise
            except FirstEnergyError as err:
                if not _is_refusal(err) and not self._starts_at(first):
                    raise
                _LOGGER.info("No usage chart for %s: %s", year, err)
                months = ()
            with_data = [m.month for m in months if m.has_data]
            if with_data:
                first = with_data[0]
            elif year < today.year:
                break
        return first

    def _starts_at(self, first: date | None) -> bool:
        """Whether to take `first` for the start of the history.

        Asked when the year before it only gives an error, which may be how
        the portal answers for a year before the account was opened. If the
        readings start part way through a year, it is. If they start in
        January it can't be told from a fault until it has kept happening.
        """
        return first is not None and (first.month > 1 or self._backfill_failures >= 2)
