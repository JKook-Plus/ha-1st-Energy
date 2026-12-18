"""Models for accounts on the EL Retail platform.

Energy Locals Retail customers kept their own portal, at
myaccount.elr.1stenergy.com.au, when the business became 1st Energy. It runs
a different API from the original portal, shaped around what its pages show:
a balance, a list of bills and payments, and a usage chart that can be opened
on a year, a month or a day.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import Decimal

from .account import Account

# The product type of an electricity service. Gas is the other one seen.
POWER = "POWER"


@dataclass(frozen=True, slots=True)
class ElrService:
    """One utility service at a property: an electricity or gas connection.

    `utility_account_id` is what the usage endpoints are keyed on, and
    `nmi` is the site identifier the API reports beside it.
    """

    utility_account_id: str
    nmi: str
    product_type: str
    is_open: bool

    @property
    def is_electricity(self) -> bool:
        return self.product_type.upper() == POWER


@dataclass(frozen=True, slots=True)
class ElrAccount:
    """A billing account and the services at its properties."""

    account_number: str
    status: str
    is_open: bool
    services: tuple[ElrService, ...]

    @property
    def electricity(self) -> tuple[ElrService, ...]:
        """Electricity services, open ones first."""
        power = [s for s in self.services if s.is_electricity]
        return tuple(sorted(power, key=lambda s: not s.is_open))

    def as_account(self) -> Account:
        """The account as the config flow lists it, for either portal.

        The API addresses accounts by their number, so it is the id as well.
        """
        return Account(
            account_id=self.account_number,
            account_number=self.account_number,
            open_status=self.status,
            creation_date=None,
            plan_name=None,
            service_point_ids=tuple(s.utility_account_id for s in self.electricity),
        )


@dataclass(frozen=True, slots=True)
class ElrFinancials:
    """The account summary behind the portal's balance panel."""

    balance: Decimal | None
    overdue_amount: Decimal | None
    overdue_invoices: int
    upcoming_invoices: int


@dataclass(frozen=True, slots=True)
class MonthlyUsage:
    """One month of electricity, from the usage chart's year view.

    `bands` holds consumption by time-of-use band, named as the API names
    them ("Peak", "Off Peak"). Feed-in is kept apart, because it is energy
    sent to the grid rather than drawn from it. `cost_aud` is as for a day;
    see `DayTotals`.

    The portal adds a month up from the days it has readings for, so a month
    it is still receiving readings for shows a part total.
    """

    month: date
    bands: tuple[tuple[str, float], ...]
    feed_in_kwh: float | None
    cost_aud: float = 0.0

    @property
    def consumption_kwh(self) -> float:
        return sum(kwh for _, kwh in self.bands)

    @property
    def has_data(self) -> bool:
        """False for a month the portal has no readings for, shown as zero."""
        return self.consumption_kwh > 0 or bool(self.feed_in_kwh)

    @property
    def last_day(self) -> date:
        return next_month(self.month) - timedelta(days=1)


@dataclass(frozen=True, slots=True)
class DayTotals:
    """One day's totals, from the usage chart's month view.

    `cost_aud` is the price of the electricity used, before GST and without
    the daily supply charge. The month view also prices feed-in, but at one
    flat rate that disagrees with the day view for a feed-in tariff that
    varies through the day, so it isn't kept.
    """

    day: date
    consumption_kwh: float
    feed_in_kwh: float
    cost_aud: float

    @property
    def has_data(self) -> bool:
        """False for a day the portal has no readings for yet, shown as zero."""
        return self.consumption_kwh > 0 or self.feed_in_kwh > 0


# Values against the clock minute each interval starts at, in chart order. On
# the day the clocks go back a minute can appear twice.
type Intervals = tuple[tuple[int, float], ...]


@dataclass(frozen=True, slots=True)
class IntervalDay:
    """One day at the meter's own resolution, from the chart's day view.

    Energy and cost are split by time-of-use band. Costs are before GST.
    `feed_in_credit` is what the retailer pays for `feed_in`, as a positive
    amount.
    """

    day: date
    energy: Mapping[str, Intervals]
    cost: Mapping[str, Intervals] = field(default_factory=dict)
    feed_in: Intervals = ()
    feed_in_credit: Intervals = ()

    @property
    def consumption_kwh(self) -> float:
        return sum(kwh for band in self.energy.values() for _, kwh in band)

    @property
    def feed_in_kwh(self) -> float:
        return sum(kwh for _, kwh in self.feed_in)

    @property
    def cost_aud(self) -> float:
        return sum(aud for band in self.cost.values() for _, aud in band)


def next_month(month: date) -> date:
    """The first of the month after the one `month` falls in."""
    return (month.replace(day=1) + timedelta(days=32)).replace(day=1)


def previous_month(month: date) -> date:
    """The first of the month before the one `month` falls in."""
    return (month.replace(day=1) - timedelta(days=1)).replace(day=1)
