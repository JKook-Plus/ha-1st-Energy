"""Models for accounts on the EL Retail platform.

Energy Locals Retail customers kept their own portal, at
myaccount.elr.1stenergy.com.au, when the business became 1st Energy. It runs
a different API from the original portal, shaped around what its pages show:
a balance, a list of bills and payments, and usage by month.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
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
    """One month of electricity, as the portal's usage chart draws it.

    `bands` holds consumption by time-of-use band, named as the API names
    them ("Peak", "Off Peak"). Feed-in is kept apart, because it is energy
    sent to the grid rather than drawn from it.
    """

    month: date
    bands: tuple[tuple[str, float], ...]
    feed_in_kwh: float | None

    @property
    def consumption_kwh(self) -> float:
        return sum(kwh for _, kwh in self.bands)

    @property
    def has_data(self) -> bool:
        """False for a month the chart shows as zero because it isn't billed yet."""
        return self.consumption_kwh > 0 or bool(self.feed_in_kwh)
